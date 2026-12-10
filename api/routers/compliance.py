from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, BackgroundTasks
import os, json, re, uuid, shutil, base64, threading, time
from datetime import datetime
from dateutil.relativedelta import relativedelta
import concurrent.futures
from typing import Optional, Any, Callable
from pydantic import BaseModel, field_validator
import auth
from fastapi.concurrency import run_in_threadpool
from services import pg_service, rate_limit, rbac_policy, prompt_guard
from services import favorability
from services.llm_client import call_fast_llm as call_llm, extract_json

# M3 migration note: SQLite (legal_metadata.db) and ChromaDB are replaced by
# PostgreSQL + pgvector. Regulation metadata lives in `regulations`; chunks +
# embeddings live in the unified `chunks` table (schema owned by migrations/,
# document text ordered by seq).

router = APIRouter(prefix="/api", tags=["compliance"])
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PDFS_DIR = os.path.join(BASE_DIR, "data", "pdfs")

class AnalyzeRequest(BaseModel):
    reg_id: Optional[str] = None
    nomor: str
    judul: str
    filename: Optional[str] = None

    @field_validator('reg_id', 'nomor', 'judul', mode='before')
    @classmethod
    def coerce_to_str(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        return str(v)

@router.post("/upload")
async def upload_document(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...), 
    doc_type: str = Form("regulations"),
    klasifikasi: str = Form("Umum"),
    current_user: dict = Depends(auth.require_role("manajer"))
):
    fname_lower = (file.filename or "").lower()
    if not (fname_lower.endswith('.pdf') or fname_lower.endswith('.docx')):
        raise HTTPException(status_code=400, detail="Only PDF and DOCX files are supported.")
        
    MAX_FILE_SIZE = 50 * 1024 * 1024  # 50 MB
    # check file size without reading into memory completely if possible
    file.file.seek(0, 2)
    file_size = file.file.tell()
    file.file.seek(0)
    
    if file_size > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail="File too large (max 50MB)")
        
    clean_filename = os.path.basename(file.filename)
    if not clean_filename or clean_filename in ('.', '..'):
        raise HTTPException(status_code=400, detail="Nama file tidak valid.")

    # Setup directories
    pdfs_dir = os.path.join(BASE_DIR, "data", "pdfs")
    os.makedirs(pdfs_dir, exist_ok=True)
    
    unique_prefix = str(uuid.uuid4())[:8]
    stored_filename = f"{unique_prefix}_{clean_filename}"
    file_path = os.path.join(pdfs_dir, stored_filename)
    
    # Save physical file
    with open(file_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)
        
    try:
        # â”€â”€ Proceed with Saving Metadata (schema owned by migrations/) â”€â”€â”€â”€â”€â”€â”€
                      
        # Generate ID and Metadata
        doc_id = unique_prefix
        judul = re.sub(r'\.(pdf|docx)$', '', clean_filename, flags=re.IGNORECASE)
        nomor = f"CUSTOM-{doc_id}"
        
        if doc_type == "internal":
            jenis = "Dokumen Internal"
            sektor = "Dokumen Internal"
        else:
            jenis = "Regulasi Custom"
            sektor = "Upload Manual"
        
        status = "Memproses" # Initialize with processing status
        
        # detail_url stays NULL (not ""): regulations.detail_url is UNIQUE and
        # an empty string would collide across custom uploads (legacy bug:
        # the second custom upload always failed). NULL never violates UNIQUE.
        rows = pg_service.execute_returning(
            '''INSERT INTO regulations 
               (judul, download_url, nomor, jenis, sektor, status, detail_url, local_path, klasifikasi, domain) 
               VALUES (%s, %s, %s, %s, %s, %s, NULL, %s, %s, %s)
               RETURNING id''',
            (judul, "", nomor, jenis, sektor, status, file_path, klasifikasi, "Custom"))
        # Get the actual generated ID
        doc_id = str(rows[0]["id"])
        
        # Upload-history intake (2026-09-30, migration 006): durable trail row
        # for the Riwayat Unggahan tab; pipeline transitions in repository.py
        # update it (awaiting_approval / auto_approved / failed_* / ...).
        from services.db_service import log_upload_intake
        log_upload_intake(doc_id, clean_filename, judul, current_user)
        
        # Launch async background task for actual text extraction and chunking
        from routers.repository import process_document_background
        from services import task_queue
        task_queue.enqueue(doc_id, "parse", f"Parsing (AI Review): {clean_filename}", clean_filename,
                           (file_path, doc_id, clean_filename, nomor, jenis, sektor, status, klasifikasi),
                           uploader=current_user.get("username"))
        background_tasks.add_task(process_document_background, file_path, doc_id, clean_filename, nomor, jenis, sektor, status, klasifikasi)
        
        return {"status": "success", "message": "Dokumen berhasil diunggah dan sedang diproses di latar belakang."}
        
    except Exception as e:
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
            except Exception:
                pass
        print(f"Upload error: {e}")
        raise HTTPException(status_code=500, detail="Terjadi kesalahan saat memproses dokumen.")

def _sibling_chunk_doc_id(reg_id):
    """doc_id of a duplicate sibling holding chunks, or None.

    Primary match key = chunks.filename (the local_path basename serve_pdf
    also resolves on) + domain: duplicate registrations of one regulation
    share the same source file (reg 2 resolves to its chunk-holding sibling
    reg 1 -- both POJK_Perbankan_9.pdf). Nomor/judul columns alone are not
    reliable across duplicate registrations, and some legacy chunks carry
    NULL filename, so a nomor + judul-prefix pass runs as second fallback.
    """
    row = pg_service.query_one(
        "SELECT domain, local_path, nomor, judul FROM regulations "
        "WHERE id::text = %s",
        (reg_id,))
    if not row:
        return None
    basename = os.path.basename(
        str(row["local_path"] or "").replace("\\", "/"))
    if basename:
        sib = pg_service.query_one(
            "SELECT c.doc_id FROM chunks c "
            "JOIN regulations s ON s.id::text = c.doc_id "
            "WHERE c.filename = %s AND s.domain = %s AND c.doc_id <> %s "
            "GROUP BY c.doc_id ORDER BY c.doc_id LIMIT 1",
            (basename, row["domain"], reg_id))
        if sib:
            return sib["doc_id"]
    # Second pass: nomor + judul-prefix match, for siblings whose chunks
    # carry NULL/mismatched filename metadata (163 of doc 462's chunks have
    # no filename at all).
    sib = pg_service.query_one(
        "SELECT s.id::text AS doc_id FROM regulations r "
        "JOIN regulations s ON s.domain = r.domain AND s.nomor = r.nomor "
        "  AND LEFT(s.judul, 60) = LEFT(r.judul, 60) AND s.id <> r.id "
        "WHERE r.id::text = %s "
        "  AND EXISTS (SELECT 1 FROM chunks c WHERE c.doc_id = s.id::text) "
        "ORDER BY s.id LIMIT 1",
        (reg_id,))
    return sib["doc_id"] if sib else None


def _fetch_doc_chunks(reg_id, nomor):
    """Chunks for a regulation by reg_id, with duplicate-sibling fallback.

    The corpus carries duplicate registrations of the same regulation (e.g.
    PG ids 1 and 2 for POJK 9/2024 -- reg 1 holds the chunks) where only one
    row carries the legacy chunk ingest; the chunk-less duplicate used to
    render an empty drawer
    ("belum memiliki data di knowledge base"). Per user decision 2026-10-07
    (non-destructive sibling fallback; corpus dedup deferred), a reg_id
    lookup that finds nothing resolves via _sibling_chunk_doc_id. The nomor
    path already matches across rows via chunks.nomor and needs no fallback.
    """
    if not reg_id:
        return pg_service.query(
            "SELECT text FROM chunks WHERE nomor = %s ORDER BY seq", (nomor,))
    rows = pg_service.query(
        "SELECT text FROM chunks WHERE doc_id = %s ORDER BY seq", (reg_id,))
    if rows:
        return rows
    sib = _sibling_chunk_doc_id(reg_id)
    if not sib:
        return []
    return pg_service.query(
        "SELECT text FROM chunks WHERE doc_id = %s ORDER BY seq", (sib,))


# Auth hardening (2026-10-14, D2/P7): these LLM endpoints used to be open to the
# internet. /analyze and /analyze-pasals need a logged-in user (any role, incl.
# insinyur ti: the engineer monitoring drawer calls them) plus a per-user rate limit.
def _enforce_reg_rbac(current_user: dict, reg_id: Optional[str], nomor: Optional[str]) -> None:
    """Fail-closed RBAC check for /analyze and /analyze-pasals (Case 20)."""
    if rbac_policy.is_admin_blocked(current_user):
        raise HTTPException(status_code=403, detail="Admin sistem tidak memiliki kewenangan mengakses konten dokumen.")
    rows = []
    try:
        if reg_id:
            rows = pg_service.query(
                "SELECT id, klasifikasi, status FROM regulations WHERE id::text = %s",
                (str(reg_id),),
            )
        elif nomor:
            rows = pg_service.query(
                "SELECT id, klasifikasi, status FROM regulations WHERE nomor = %s",
                (str(nomor),),
            )
    except Exception:
        raise HTTPException(status_code=403, detail="Anda tidak memiliki akses ke dokumen ini.")
    if rows and not any(rbac_policy.can_access_regulation(current_user, r, require_full_grant=True) for r in rows):
        raise HTTPException(status_code=403, detail="Anda tidak memiliki akses ke dokumen ini.")


@router.post("/analyze")
async def analyze_document(
    req: AnalyzeRequest,
    current_user: dict = Depends(auth.get_current_user),
    _rl: dict = Depends(rate_limit.llm_rate_limit("analyze")),
):
    """Analyzes a document from regulation chunks + LLM for overview and status."""
    _enforce_reg_rbac(current_user, req.reg_id, req.nomor)
    
    # Step 1: Fetch all chunks for this specific document
    # Prefer reg_id (unique) but fall back to nomor if not available
    try:
        rows = _fetch_doc_chunks(req.reg_id, req.nomor)
        chunks = [r["text"] for r in rows]
    except Exception as e:
        print(f"Chunks fetch error: {e}")
        chunks = []
    
    if not chunks:
        return {
            "total_pasal": 0,
            "overview": "Dokumen ini belum memiliki data di knowledge base.",
            "status": {"dicabut": [], "diubah_dengan": []},
            "outline": []
        }
    
    # Step 2: Build outline + find max Pasal number (more accurate than chunk count)
    import re
    outline = []
    seen = set()
    max_pasal_num = 0
    
    for chunk in chunks:
        lines = chunk.strip().split('\n')
        first_line = lines[0].strip() if lines else ""
        
        # Detect BAB headers
        if re.match(r'^BAB\s+[IVXLC\d]+', first_line, re.IGNORECASE):
            entry = first_line[:80]
            if entry not in seen:
                outline.append({"type": "bab", "text": entry})
                seen.add(entry)
        
        # Detect Pasal headers â€” track the max number found
        pasal_match = re.search(r'Pasal\s+(\d+)', chunk, re.IGNORECASE)
        if pasal_match:
            num = int(pasal_match.group(1))
            if num > max_pasal_num:
                max_pasal_num = num
            
            entry = first_line[:60]
            if re.match(r'^Pasal\s+\d+', first_line, re.IGNORECASE) and entry not in seen:
                outline.append({"type": "pasal", "text": entry})
                seen.add(entry)

    # Step 3: Take sample text for LLM (first 6 chunks ≈ 3500 chars)
    sample_text = "\n---\n".join(chunks[:6])[:3500]
    inj_hits = prompt_guard.detect_injection(sample_text)
    if inj_hits:
        prompt_guard.audit_injection_attempt(current_user.get("id"), inj_hits, f"analyze:{req.reg_id or req.nomor}")
    wrapped_sample = prompt_guard.wrap_untrusted_data(sample_text, f"regulation:{req.nomor}")

    system_prompt = (
        prompt_guard.ANTI_INJECTION_DIRECTIVE + "\n\n"
        "Anda adalah analis hukum OJK Indonesia. Berikan analisis singkat dan akurat dalam format JSON yang ketat. "
        "Jangan menambahkan teks di luar JSON."
    )

    user_prompt = (
        f"Analisis dokumen hukum berikut:\n"
        f"Judul: {req.judul}\nNomor: {req.nomor}\n\n"
        f"TEKS DOKUMEN:\n{wrapped_sample}\n\n"
        f"Kembalikan HANYA JSON berikut (tanpa markdown, tanpa kode blok):\n"
        '{"overview": "ringkasan 2-3 kalimat", '
        '"dicabut": ["nama peraturan yang dicabut jika ada, atau array kosong"], '
        '"diubah_dengan": ["nama peraturan pengubah jika ada, atau array kosong"]}'
    )
    
    messages_llm = [
        {"role": "system", "content": system_prompt},
        {"role": "user",   "content": user_prompt}
    ]
    
    overview = "Tidak dapat mengambil ringkasan dari dokumen ini."
    dicabut = []
    diubah_dengan = []
    
    llm_usage: dict = {}
    try:
        from services.llm_client import track_llm_usage
        from services.qa_audit_service import record_qa_audit
        with track_llm_usage() as llm_usage:
            raw_content = await run_in_threadpool(call_llm, messages_llm, temperature=0.1, timeout=60)
        parsed = extract_json(raw_content)
        overview = parsed.get("overview", overview)
        dicabut = parsed.get("dicabut", [])
        diubah_dengan = parsed.get("diubah_dengan", [])
    except HTTPException:
        raise
    except Exception as e:
        print(f"LLM analysis error: {e}")

    from services.qa_audit_service import record_qa_audit
    audit_id = await run_in_threadpool(
        record_qa_audit,
        user=current_user,
        flow_type="analyze",
        doc_id=req.reg_id or req.nomor,
        question_text=f"Analyze regulation: {req.nomor} - {req.judul}".strip(),
        answer_text=json.dumps({"overview": overview, "dicabut": dicabut, "diubah_dengan": diubah_dengan}, ensure_ascii=False),
        model_name=llm_usage.get("model_name"),
        tokens_used=llm_usage.get("tokens_used") or None,
        latency_ms=llm_usage.get("latency_ms") or None,
    )

    return {
        "total_pasal": max_pasal_num,
        "overview": overview,
        "status": {"dicabut": dicabut, "diubah_dengan": diubah_dengan},
        "outline": outline,
        "audit_id": audit_id,
    }

@router.post("/analyze-pasals")
async def analyze_pasals(
    req: AnalyzeRequest,
    current_user: dict = Depends(auth.get_current_user),
    _rl: dict = Depends(rate_limit.llm_rate_limit("analyze_pasals")),
):
    """
    Deep analysis: uses LLM to analyze each Pasal individually,
    producing status, perbandingan (comparison), and hubungan (hierarchy).
    """
    _enforce_reg_rbac(current_user, req.reg_id, req.nomor)
    try:
        rows = _fetch_doc_chunks(req.reg_id, req.nomor)
        chunks = [r["text"] for r in rows]
    except Exception as e:
        print(f"Chunks fetch error: {e}")
        chunks = []

    if not chunks:
        return {"pasals": [], "error": "Tidak ada data untuk dokumen ini."}

    # â”€â”€ Build pasal map: {pasal_num (int): text (str)} â”€â”€
    pasal_texts: dict[int, str] = {}
    for chunk in chunks:
        m = re.search(r'Pasal\s+(\d+)', chunk, re.IGNORECASE)
        if m:
            num = int(m.group(1))
            if num not in pasal_texts:
                pasal_texts[num] = chunk[:500]

    sorted_pasals = sorted(pasal_texts.items())[:15]   # limit to 15 most relevant pasals

    if not sorted_pasals:
        return {"pasals": [], "error": "Tidak dapat mengekstrak Pasal dari dokumen ini."}

    # â”€â”€ Build LLM prompt â”€â”€
    doc_text = ""
    for num, text in sorted_pasals:
        doc_text += f"\nPasal {num}:\n{text[:380]}\n---\n"

    system_prompt = (
        prompt_guard.ANTI_INJECTION_DIRECTIVE + "\n\n"
        "Anda adalah analis regulasi di Indonesia yang sangat teliti dan akurat. "
        "Selalu jawab dalam Bahasa Indonesia. Jangan menambahkan teks di luar JSON."
    )
    wrapped_doc_text = prompt_guard.wrap_untrusted_data(doc_text, f"regulation:{req.nomor}")
    user_prompt = (
        f"Analisis regulasi berikut secara mendalam:\n"
        f"Judul: {req.judul}\nNomor: {req.nomor}\n\n"
        f"TEKS REGULASI:\n{wrapped_doc_text}\n\n"
        f"Untuk SETIAP Pasal di atas, berikan analisis dalam format JSON strict berikut "
        f"(kembalikan HANYA array JSON, tanpa teks tambahan):\n"
        '[{"pasal":"Pasal 1","status":"Tidak Berubah",'
        '"isi":"ringkasan isi pasal dalam 1-2 kalimat",'
        '"perbandingan":"perbandingan konten pasal ini dengan regulasi sebelumnya yang dicabut atau diubah",'
        '"hubungan":"hubungan dengan Undang-Undang atau Peraturan Pemerintah yang lebih tinggi"},'
        '{"pasal":"Pasal 2",...}]'
        '\n\nNilai status yang valid: "Tidak Berubah", "Diubah", "Baru", "Dicabut".'
    )

    try:
        from services.llm_client import track_llm_usage
        from services.qa_audit_service import record_qa_audit
        # Same event-loop protection as /analyze: the deep per-pasal call is
        # the longest LLM round trip in the drawer (timeout=180, plus the
        # retry chain) and must not freeze other users' requests.
        with track_llm_usage() as llm_usage:
            raw = await run_in_threadpool(
                call_llm,
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user",   "content": user_prompt},
                ],
                temperature=0.1,
                timeout=180,
            )

        # The LLM might return an object {"pasals":[...]} OR a bare array [...]
        # (M4: extract_json also survives prose around the JSON body)
        parsed = extract_json(raw)
        if isinstance(parsed, dict):
            items = parsed.get("pasals", parsed.get("data", []))
        elif isinstance(parsed, list):
            items = parsed
        else:
            items = []

        # Attach the actual extracted pasal text for the frontend to display
        pasal_map = {num: text for num, text in sorted_pasals}
        for item in items:
            m = re.search(r'\d+', item.get("pasal", ""))
            if m:
                item["isi_teks"] = pasal_map.get(int(m.group()), "")[:350]

        audit_id = await run_in_threadpool(
            record_qa_audit,
            user=current_user,
            flow_type="analyze_pasals",
            doc_id=req.reg_id or req.nomor,
            question_text=f"Analyze pasals: {req.nomor} - {req.judul}".strip(),
            answer_text=json.dumps({"pasals_count": len(items), "pasals": items}, ensure_ascii=False),
            model_name=llm_usage.get("model_name"),
            tokens_used=llm_usage.get("tokens_used") or None,
            latency_ms=llm_usage.get("latency_ms") or None,
        )

        return {"pasals": items, "audit_id": audit_id}

    except json.JSONDecodeError as e:
        print(f"JSON parse error in analyze-pasals: {e}\nRaw: {raw[:300]}")
        return {"pasals": [], "error": "LLM memberikan respons yang tidak valid. Coba lagi."}
    except Exception as e:
        print(f"Deep analysis error: {e}")
        return {"pasals": [], "error": str(e)}


_FTS_STOPWORDS = frozenset({
    "yang", "dan", "atau", "dengan", "untuk", "dalam", "pada", "dari", "oleh",
    "para", "pihak", "pertama", "kedua", "perjanjian", "kontrak", "pasal", "ayat",
    "sebagai", "sebagaimana", "dimaksud", "tersebut", "adalah", "akan", "dapat",
    "wajib", "harus", "tidak", "jika", "apabila", "bahwa", "secara", "atas",
    "bagi", "sesuai", "ketentuan", "berlaku", "lain", "lainnya", "serta", "maupun",
    "this", "that", "with", "from", "shall", "will", "have", "been", "party",
    "parties", "agreement", "contract", "clause", "article", "section",
})


def _build_fts_or_query(text: str, max_terms: int = 12) -> str:
    """Build a clean PostgreSQL websearch_to_tsquery OR string from clause text."""
    tokens = re.findall(r"[A-Za-z0-9]{3,}", text or "")
    seen: set[str] = set()
    kept: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if low in _FTS_STOPWORDS or low in seen:
            continue
        seen.add(low)
        kept.append(low)
        if len(kept) >= max_terms:
            break
    return " OR ".join(kept)


def _rerank_candidate_regulations(
    desc: str,
    candidates: list[dict],
    min_score: Optional[float] = None,
    max_keep: int = 3,
) -> list[dict]:
    """Rank regulation candidates using the CrossEncoder reranker and keep top-K.

    Uses rank-only Top-K by default (letting the LLM verifier filter out
    non-governing regulations) unless RERANKER_MIN_SCORE is explicitly set.
    Falls back to distance-sorted top-3 candidates if the reranker is unavailable.
    """
    if not candidates:
        return []
    if min_score is None:
        env_min = os.environ.get("RERANKER_MIN_SCORE", "").strip()
        min_score = float(env_min) if env_min else None
    try:
        from services.rag_service import get_reranker
        reranker = get_reranker()
        pairs = [[desc[:500], c["text"][:500]] for c in candidates]
        scores = reranker.predict(pairs)
        scored = sorted(
            zip(candidates, scores),
            key=lambda item: float(item[1]),
            reverse=True,
        )
        kept = []
        for c, score in scored:
            if min_score is None or float(score) >= min_score:
                c["rerank_score"] = float(score)
                kept.append(c)
                if len(kept) >= max_keep:
                    break
        return kept
    except Exception as e:
        print(f"  [Reranker] Falling back to cosine order: {e}")
        return sorted(candidates, key=lambda c: float(c["row"]["dist"]))[:max_keep]


_HS_CODE_RE = re.compile(r"\b\d{4}\.\d{2}\.\d{2}\b")


def _is_non_contractual_chunk(chunk_text: str, clause_text: str) -> bool:
    """Autonomously filter out non-contractual reference noise (customs HS-code
    tariff tables, bank liquidation procedures, government tax-collector
    thresholds) unless the contract clause itself is about that topic."""
    ct = (chunk_text or "").lower()
    cl = (clause_text or "").lower()

    # 1. Customs / Import HS-Code tariff tables (e.g. 8704.42.21, G.V.W. tables)
    if (_HS_CODE_RE.search(chunk_text or "") or "g.v.w." in ct) and not any(
        k in cl for k in ("impor", "ekspor", "kepabeanan", "bea masuk", "hs code", "tarif bea")
    ):
        return True

    # 2. Bank / IKNB liquidation procedures (Tim Likuidasi)
    if ("tim likuidasi" in ct or "pembubaran dan likuidasi" in ct) and not any(
        k in cl for k in ("likuidasi", "pembubaran bank", "pailit")
    ):
        return True

    # 3. Government tax-collector Rp10jt threshold (PMK pemungut pajak)
    if ("pemungut pajak" in ct and "sepuluh juta rupiah" in ct) and not any(
        k in cl for k in ("pemungut pajak", "pph pasal 22", "bendahara pemerintah")
    ):
        return True

    return False


def _fetch_clause_candidates(
    c: dict,
    doc_type: str,
    sektor: str,
    COSINE_THRESHOLD: float,
    uid: str,
    excluded: set,
    report_id: Optional[str],
    contract_categories=None,
    precomputed_vec=None,
) -> Optional[dict]:
    """Fetch hybrid (dense vector + sparse FTS RRF) candidates with soft category fallback."""
    pasal_label = c.get("pasal", "Pasal")
    desc = c.get("deskripsi", "")
    if not desc or len(desc) < 10:
        return None

    doc_cat = "NDA" if "NDA" in str(doc_type).upper() or "NON-DISCLOSURE" in str(doc_type).upper() else "PKS"

    if precomputed_vec is not None:
        query_vec = precomputed_vec
    else:
        search_query = f"[{doc_type}] [{sektor}] {desc[:400]}"
        from services.embed_service import embed_query
        query_vec = embed_query(search_query)
    cat_filter = list(contract_categories) if contract_categories else None
    fts_query = _build_fts_or_query(desc)

    with pg_service.get_conn() as conn:
        conn.execute("SET LOCAL hnsw.ef_search = 100")
        conn.execute("SET LOCAL hnsw.iterative_scan = strict_order")
        if cat_filter:
            pub_cur = conn.execute(
                "SELECT c.id, c.doc_id, c.text, c.jenis, c.nomor, c.sektor, "
                "c.embedding <=> %s::halfvec AS dist, "
                "r.id AS regulation_id, r.legal_status, r.status_note, r.last_verified_at, r.detail_url "
                "FROM chunks c "
                "LEFT JOIN regulations r ON r.id::text = c.doc_id "
                "WHERE c.embedding IS NOT NULL "
                "AND COALESCE(c.is_active_law, TRUE) = TRUE "
                "AND COALESCE(c.visibility, 'public') = 'public' "
                "AND (c.doc_id IS NULL OR COALESCE(r.legal_status, 'berlaku') IN ('berlaku', 'diubah', 'dicabut_sebagian')) "
                "AND (c.doc_category IS NULL OR c.doc_category = ANY(%s)) AND c.category_code = ANY(%s) "
                "ORDER BY c.embedding <=> %s::halfvec LIMIT 8",
                (query_vec, [doc_cat, "UMUM", "regulations"], cat_filter, query_vec))
            pub_rows = pub_cur.fetchall()
            # Soft category filter: if fewer than 3 rows pass COSINE_THRESHOLD,
            # fall back to an unfiltered vector search so cross-cutting laws aren't missed.
            within_cat = [r for r in pub_rows if float(r["dist"]) < COSINE_THRESHOLD]
            if len(within_cat) < 3:
                fallback_cur = conn.execute(
                    "SELECT c.id, c.doc_id, c.text, c.jenis, c.nomor, c.sektor, "
                    "c.embedding <=> %s::halfvec AS dist, "
                    "r.id AS regulation_id, r.legal_status, r.status_note, r.last_verified_at, r.detail_url "
                    "FROM chunks c "
                    "LEFT JOIN regulations r ON r.id::text = c.doc_id "
                    "WHERE c.embedding IS NOT NULL "
                    "AND COALESCE(c.is_active_law, TRUE) = TRUE "
                    "AND COALESCE(c.visibility, 'public') = 'public' "
                    "AND (c.doc_id IS NULL OR COALESCE(r.legal_status, 'berlaku') IN ('berlaku', 'diubah', 'dicabut_sebagian')) "
                    "AND (c.doc_category IS NULL OR c.doc_category = ANY(%s)) "
                    "ORDER BY c.embedding <=> %s::halfvec LIMIT 8",
                    (query_vec, [doc_cat, "UMUM", "regulations"], query_vec))
                seen_pub = {r["id"] for r in pub_rows}
                for r in fallback_cur.fetchall():
                    if r["id"] not in seen_pub:
                        seen_pub.add(r["id"])
                        pub_rows.append(r)
        else:
            pub_cur = conn.execute(
                "SELECT c.id, c.doc_id, c.text, c.jenis, c.nomor, c.sektor, "
                "c.embedding <=> %s::halfvec AS dist, "
                "r.id AS regulation_id, r.legal_status, r.status_note, r.last_verified_at, r.detail_url "
                "FROM chunks c "
                "LEFT JOIN regulations r ON r.id::text = c.doc_id "
                "WHERE c.embedding IS NOT NULL "
                "AND COALESCE(c.is_active_law, TRUE) = TRUE "
                "AND COALESCE(c.visibility, 'public') = 'public' "
                "AND (c.doc_id IS NULL OR COALESCE(r.legal_status, 'berlaku') IN ('berlaku', 'diubah', 'dicabut_sebagian')) "
                "AND (c.doc_category IS NULL OR c.doc_category = ANY(%s)) "
                "ORDER BY c.embedding <=> %s::halfvec LIMIT 8",
                (query_vec, [doc_cat, "UMUM", "regulations"], query_vec))
            pub_rows = pub_cur.fetchall()

        # Sparse FTS retrieval on chunks.content_tsv for exact legal terms
        fts_rows = []
        if fts_query:
            try:
                fts_cur = conn.execute(
                    "SELECT c.id, c.doc_id, c.text, c.jenis, c.nomor, c.sektor, "
                    "COALESCE(c.embedding <=> %s::halfvec, 0.50) AS dist, "
                    "r.id AS regulation_id, r.legal_status, r.status_note, r.last_verified_at, r.detail_url "
                    "FROM chunks c "
                    "LEFT JOIN regulations r ON r.id::text = c.doc_id "
                    "WHERE c.content_tsv @@ websearch_to_tsquery('simple', %s) "
                    "AND COALESCE(c.is_active_law, TRUE) = TRUE "
                    "AND COALESCE(c.visibility, 'public') = 'public' "
                    "AND (c.doc_id IS NULL OR COALESCE(r.legal_status, 'berlaku') IN ('berlaku', 'diubah', 'dicabut_sebagian')) "
                    "AND (c.doc_category IS NULL OR c.doc_category = ANY(%s)) "
                    "ORDER BY ts_rank_cd(c.content_tsv, websearch_to_tsquery('simple', %s)) DESC "
                    "LIMIT 6",
                    (query_vec, fts_query, [doc_cat, "UMUM", "regulations"], fts_query))
                fts_rows = fts_cur.fetchall()
            except Exception as _fts_err:
                print(f"  [Compliance FTS] Skipped sparse retrieval: {_fts_err}")

        int_cur = conn.execute(
            "SELECT c.id, c.doc_id, c.text, c.jenis, c.nomor, c.sektor, "
            "c.embedding <=> %s::halfvec AS dist, "
            "NULL::integer AS regulation_id, 'berlaku' AS legal_status, "
            "NULL::text AS status_note, NULL::timestamptz AS last_verified_at, NULL::text AS detail_url "
            "FROM chunks c "
            "WHERE c.embedding IS NOT NULL "
            "AND c.visibility = 'private' AND c.user_id = %s::text "
            "AND c.doc_id IS NULL AND c.id LIKE 'internal\\_%%' "
            "AND (c.report_id IS NULL OR c.report_id = %s) "
            "ORDER BY c.embedding <=> %s::halfvec LIMIT 5",
            (query_vec, uid, report_id, query_vec))
        int_rows = int_cur.fetchall()

    from services.rag_service import chunk_source_ref

    # Reciprocal Rank Fusion (RRF) across dense (internal + public) and sparse FTS hits
    rrf_scores: dict[Any, float] = {}
    row_by_id: dict[Any, dict] = {}
    fts_ids: set[Any] = set()

    dense_list = int_rows + pub_rows
    for rank, r in enumerate(dense_list, start=1):
        if chunk_source_ref(r["doc_id"], r["id"]) in excluded:
            continue
        cid = r["id"]
        if cid not in row_by_id:
            row_by_id[cid] = r
        rrf_scores[cid] = rrf_scores.get(cid, 0.0) + (1.0 / (60.0 + rank))

    for rank, r in enumerate(fts_rows, start=1):
        if chunk_source_ref(r["doc_id"], r["id"]) in excluded:
            continue
        cid = r["id"]
        fts_ids.add(cid)
        if cid not in row_by_id:
            row_by_id[cid] = r
        rrf_scores[cid] = rrf_scores.get(cid, 0.0) + (1.0 / (60.0 + rank))

    # Keep dense hits within COSINE_THRESHOLD plus top-4 FTS hits (exact legal terms)
    within_thresh = []
    fts_kept = 0
    for cid in sorted(row_by_id.keys(), key=lambda k: rrf_scores.get(k, 0.0), reverse=True):
        row = row_by_id[cid]
        if row.get("doc_id") is not None and _is_non_contractual_chunk(row.get("text") or "", desc):
            continue
        dist_val = float(row["dist"])
        in_dense_thresh = dist_val < COSINE_THRESHOLD
        in_fts_budget = (cid in fts_ids) and (fts_kept < 4)
        if in_dense_thresh or in_fts_budget:
            if not in_dense_thresh and in_fts_budget:
                fts_kept += 1
            within_thresh.append({
                "row": row,
                "text": row["text"],
                "reg_name": f"{row['jenis'] or 'Aturan'} Nomor {row['nomor'] or 'N/A'}",
            })

    auto_keep = [cand for cand in within_thresh if float(cand["row"]["dist"]) < 0.20]
    need_check = [cand for cand in within_thresh if float(cand["row"]["dist"]) >= 0.20]
    return {
        "pasal_label": pasal_label,
        "desc": desc,
        "auto_keep": auto_keep,
        "need_check": need_check,
    }


def _compute_reg_confidence(row: dict, rerank_score: Optional[float] = None) -> tuple[int, int]:
    """Return (confidence_pct, similarity_pct) in 0..100 for a matched regulation."""
    import math
    dist = float(row.get("dist", 0.35))
    sim = max(0.0, min(1.0, 1.0 - dist))
    sim_pct = int(round(sim * 100))
    if rerank_score is not None:
        try:
            rr_prob = 1.0 / (1.0 + math.exp(-max(-10.0, min(10.0, float(rerank_score)))))
            conf_pct = int(round(((sim + rr_prob) / 2.0) * 100))
            return max(0, min(100, conf_pct)), sim_pct
        except Exception:
            pass
    return sim_pct, sim_pct


def _finalize_clause_context(
    pasal_label: str,
    desc: str,
    kept_candidates: list[dict],
    amendment_map: dict,
) -> dict:
    supporting_regulations = []
    relevant_refs = []
    for cand in kept_candidates:
        row = cand["row"]
        reg_id = row.get("regulation_id")
        legal_status = row.get("legal_status") or "berlaku"
        amended_by = amendment_map.get(reg_id, []) if reg_id is not None else []
        lv_at = row.get("last_verified_at")
        rr_score = cand.get("rerank_score")
        conf_pct, sim_pct = _compute_reg_confidence(row, rr_score)
        supporting_regulations.append({
            "regulation_id": reg_id,
            "jenis": row['jenis'] or 'Aturan',
            "nomor": row['nomor'] or 'N/A',
            "sektor": row['sektor'] or 'Umum',
            "teks": cand["text"],
            "legal_status": legal_status,
            "status_note": row.get("status_note"),
            "last_verified_at": lv_at.isoformat() if hasattr(lv_at, "isoformat") else lv_at,
            "detail_url": row.get("detail_url"),
            "amended_by": amended_by,
            "confidence_pct": conf_pct,
            "similarity_pct": sim_pct,
            "rerank_score": round(float(rr_score), 2) if rr_score is not None else None,
        })
        amend_note = ""
        if amended_by:
            labels = ", ".join(a.get("canonical_key") or "" for a in amended_by if a.get("canonical_key"))
            amend_note = f"\n[Catatan Perubahan: {legal_status.upper()} oleh {labels}]"
        relevant_refs.append(f"--- {cand['reg_name']} ({legal_status}) ---{amend_note}\n{cand['text'][:450]}")

    return {
        "pasal_label": pasal_label,
        "desc": desc,
        "supporting_regulations": supporting_regulations,
        "relevant_refs": relevant_refs,
    }


def _batch_retrieve_clause_contexts(
    clauses_to_check: list[dict],
    clause_vecs: list,
    doc_type: str,
    sektor: str,
    COSINE_THRESHOLD: float,
    uid: str,
    excluded: set,
    report_id: Optional[str],
    contract_categories=None,
    min_score: Optional[float] = None,
    max_keep: int = 3,
) -> list[tuple[int, Optional[dict]]]:
    """Retrieve contexts for all clauses with:
    1. Parallel PG vector queries (max_workers=8)
    2. One batched CrossEncoder.predict() forward pass across all borderline pairs
    3. One deduplicated PG amendment-chain lookup across all matched regulation IDs
    """
    if not clauses_to_check:
        return []

    if min_score is None:
        env_min = os.environ.get("RERANKER_MIN_SCORE", "").strip()
        min_score = float(env_min) if env_min else None

    def _fetch_worker(args):
        idx, (c, vec) = args
        cand_info = _fetch_clause_candidates(
            c, doc_type, sektor, COSINE_THRESHOLD, uid, excluded, report_id,
            contract_categories=contract_categories,
            precomputed_vec=vec,
        )
        return idx, cand_info

    fetched: list[tuple[int, Optional[dict]]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        for item in executor.map(_fetch_worker, enumerate(zip(clauses_to_check, clause_vecs))):
            fetched.append(item)

    # ── Batched CrossEncoder rerank across all clauses in ONE forward pass ───
    # Cap candidates per clause to top 4 by cosine distance and 320 chars each
    # so CPU CrossEncoder inference stays under ~12s instead of 60-75s.
    all_pairs: list[list[str]] = []
    pair_slices: dict[int, tuple[int, int]] = {}
    for idx, info in fetched:
        if not info or not info["need_check"]:
            continue
        info["need_check"] = sorted(info["need_check"], key=lambda c: float(c["row"]["dist"]))[:4]
        start = len(all_pairs)
        desc_prefix = info["desc"][:320]
        for cand in info["need_check"]:
            all_pairs.append([desc_prefix, cand["text"][:320]])
        pair_slices[idx] = (start, len(all_pairs))

    all_scores: Optional[list[float]] = None
    if all_pairs:
        try:
            from services.rag_service import get_reranker
            reranker = get_reranker()
            all_scores = list(reranker.predict(all_pairs))
        except Exception as e:
            print(f"  [Reranker] Batched predict failed, falling back to cosine order: {e}")
            all_scores = None

    kept_by_idx: dict[int, list[dict]] = {}
    all_reg_ids: set[int] = set()
    for idx, info in fetched:
        if info is None:
            continue
        need_check = info["need_check"]
        if not need_check:
            kept_checked = []
        elif all_scores is not None and idx in pair_slices:
            s0, s1 = pair_slices[idx]
            scores_slice = all_scores[s0:s1]
            scored = sorted(
                zip(need_check, scores_slice),
                key=lambda item: float(item[1]),
                reverse=True,
            )
            kept_checked = []
            for c, score in scored:
                if min_score is None or float(score) >= min_score:
                    c["rerank_score"] = float(score)
                    kept_checked.append(c)
                    if len(kept_checked) >= max_keep:
                        break
        else:
            kept_checked = sorted(need_check, key=lambda c: float(c["row"]["dist"]))[:3]

        kept = info["auto_keep"] + kept_checked
        kept_by_idx[idx] = kept
        for cand in kept:
            reg_id = cand["row"].get("regulation_id")
            if reg_id is not None:
                all_reg_ids.add(reg_id)

    # â”€â”€ Single deduplicated amendment-chain lookup â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
    amendment_map: dict = {}
    if all_reg_ids:
        from services.freshness.live_verifier import get_amendment_chain
        with pg_service.get_conn() as conn:
            amendment_map = get_amendment_chain(conn, list(all_reg_ids))

    out: list[tuple[int, Optional[dict]]] = []
    for idx, info in fetched:
        if info is None:
            out.append((idx, None))
            continue
        out.append((
            idx,
            _finalize_clause_context(
                info["pasal_label"], info["desc"], kept_by_idx[idx], amendment_map
            ),
        ))
    return out


def _retrieve_clause_context(
    c: dict,
    doc_type: str,
    sektor: str,
    COSINE_THRESHOLD: float,
    uid: str,
    excluded: set,
    report_id: Optional[str],
    contract_categories=None,
    precomputed_vec=None,
) -> Optional[dict]:
    """Retrieve and cross-encoder-rerank supporting regulations for one clause."""
    pasal_label = c.get("pasal", "Pasal")
    desc = c.get("deskripsi", "")
    if not desc or len(desc) < 10:
        return None

    doc_cat = "NDA" if "NDA" in str(doc_type).upper() or "NON-DISCLOSURE" in str(doc_type).upper() else "PKS"

    if precomputed_vec is not None:
        query_vec = precomputed_vec
    else:
        search_query = f"[{doc_type}] [{sektor}] {desc[:400]}"
        from services.embed_service import embed_query
        query_vec = embed_query(search_query)
    cat_filter = list(contract_categories) if contract_categories else None
    with pg_service.get_conn() as conn:
        conn.execute("SET LOCAL hnsw.ef_search = 100")
        conn.execute("SET LOCAL hnsw.iterative_scan = strict_order")
        if cat_filter:
            pub_cur = conn.execute(
                "SELECT c.id, c.doc_id, c.text, c.jenis, c.nomor, c.sektor, "
                "c.embedding <=> %s::halfvec AS dist, "
                "r.id AS regulation_id, r.legal_status, r.status_note, r.last_verified_at, r.detail_url "
                "FROM chunks c "
                "LEFT JOIN regulations r ON r.id::text = c.doc_id "
                "WHERE c.embedding IS NOT NULL "
                "AND COALESCE(c.is_active_law, TRUE) = TRUE "
                "AND COALESCE(c.visibility, 'public') = 'public' "
                "AND (c.doc_id IS NULL OR COALESCE(r.legal_status, 'berlaku') IN ('berlaku', 'diubah', 'dicabut_sebagian')) "
                "AND (c.doc_category IS NULL OR c.doc_category = ANY(%s)) AND c.category_code = ANY(%s) "
                "ORDER BY c.embedding <=> %s::halfvec LIMIT 8",
                (query_vec, [doc_cat, "UMUM", "regulations"], cat_filter, query_vec))
        else:
            pub_cur = conn.execute(
                "SELECT c.id, c.doc_id, c.text, c.jenis, c.nomor, c.sektor, "
                "c.embedding <=> %s::halfvec AS dist, "
                "r.id AS regulation_id, r.legal_status, r.status_note, r.last_verified_at, r.detail_url "
                "FROM chunks c "
                "LEFT JOIN regulations r ON r.id::text = c.doc_id "
                "WHERE c.embedding IS NOT NULL "
                "AND COALESCE(c.is_active_law, TRUE) = TRUE "
                "AND COALESCE(c.visibility, 'public') = 'public' "
                "AND (c.doc_id IS NULL OR COALESCE(r.legal_status, 'berlaku') IN ('berlaku', 'diubah', 'dicabut_sebagian')) "
                "AND (c.doc_category IS NULL OR c.doc_category = ANY(%s)) "
                "ORDER BY c.embedding <=> %s::halfvec LIMIT 8",
                (query_vec, [doc_cat, "UMUM", "regulations"], query_vec))
        pub_rows = pub_cur.fetchall()

        int_cur = conn.execute(
            "SELECT c.id, c.doc_id, c.text, c.jenis, c.nomor, c.sektor, "
            "c.embedding <=> %s::halfvec AS dist, "
            "NULL::integer AS regulation_id, 'berlaku' AS legal_status, "
            "NULL::text AS status_note, NULL::timestamptz AS last_verified_at, NULL::text AS detail_url "
            "FROM chunks c "
            "WHERE c.embedding IS NOT NULL "
            "AND c.visibility = 'private' AND c.user_id = %s::text "
            "AND c.doc_id IS NULL AND c.id LIKE 'internal\\_%%' "
            "AND (c.report_id IS NULL OR c.report_id = %s) "
            "ORDER BY c.embedding <=> %s::halfvec LIMIT 5",
            (query_vec, uid, report_id, query_vec))
        int_rows = int_cur.fetchall()

        seen_ids = set()
        sr_rows = []
        for r in int_rows + pub_rows:
            if r["id"] not in seen_ids:
                seen_ids.add(r["id"])
                sr_rows.append(r)

    from services.rag_service import chunk_source_ref
    sr_rows = [r for r in sr_rows
               if chunk_source_ref(r["doc_id"], r["id"]) not in excluded]

    supporting_regulations = []
    relevant_refs = []

    if sr_rows:
        within_thresh = []
        for row in sr_rows:
            if float(row["dist"]) < COSINE_THRESHOLD:
                within_thresh.append({
                    "row": row,
                    "text": row["text"],
                    "reg_name": f"{row['jenis'] or 'Aturan'} Nomor {row['nomor'] or 'N/A'}",
                })
        if within_thresh:
            # High-confidence matches (< 0.20) are kept directly; borderline
            # matches (0.20..COSINE_THRESHOLD) are scored by the CrossEncoder reranker.
            need_check = [cand for cand in within_thresh if float(cand["row"]["dist"]) >= 0.20]
            auto_keep = [cand for cand in within_thresh if float(cand["row"]["dist"]) < 0.20]
            kept_checked = _rerank_candidate_regulations(desc, need_check) if need_check else []

            matched_reg_ids = [
                cand["row"]["regulation_id"] for cand in (auto_keep + kept_checked)
                if cand["row"].get("regulation_id") is not None
            ]
            amendment_map = {}
            if matched_reg_ids:
                from services.freshness.live_verifier import get_amendment_chain
                with pg_service.get_conn() as conn:
                    amendment_map = get_amendment_chain(conn, matched_reg_ids)

            for cand in auto_keep + kept_checked:
                row = cand["row"]
                reg_id = row.get("regulation_id")
                legal_status = row.get("legal_status") or "berlaku"
                amended_by = amendment_map.get(reg_id, []) if reg_id is not None else []
                lv_at = row.get("last_verified_at")
                rr_score = cand.get("rerank_score")
                conf_pct, sim_pct = _compute_reg_confidence(row, rr_score)
                supporting_regulations.append({
                    "regulation_id": reg_id,
                    "jenis": row['jenis'] or 'Aturan',
                    "nomor": row['nomor'] or 'N/A',
                    "sektor": row['sektor'] or 'Umum',
                    "teks": cand["text"],
                    "legal_status": legal_status,
                    "status_note": row.get("status_note"),
                    "last_verified_at": lv_at.isoformat() if hasattr(lv_at, "isoformat") else lv_at,
                    "detail_url": row.get("detail_url"),
                    "amended_by": amended_by,
                    "confidence_pct": conf_pct,
                    "similarity_pct": sim_pct,
                    "rerank_score": round(float(rr_score), 2) if rr_score is not None else None,
                })
                amend_note = ""
                if amended_by:
                    labels = ", ".join(a.get("canonical_key") or "" for a in amended_by if a.get("canonical_key"))
                    amend_note = f"\n[Catatan Perubahan: {legal_status.upper()} oleh {labels}]"
                relevant_refs.append(f"--- {cand['reg_name']} ({legal_status}) ---{amend_note}\n{cand['text'][:450]}")

    return {
        "pasal_label": pasal_label,
        "desc": desc,
        "supporting_regulations": supporting_regulations,
        "relevant_refs": relevant_refs,
    }


def _unregulated_clause_result(ctx: dict) -> dict:
    """Return the standard result when no supporting regulation matched a clause."""
    return {
        "pasal": ctx["pasal_label"],
        "isi_pasal": ctx["desc"],
        "status": "TIDAK DIATUR",
        "penjelasan": "Tidak ditemukan regulasi yang secara langsung relevan dengan klausul ini dalam database saat ini.",
        "rekomendasi": "Pastikan klausul ini wajar secara keperdataan dan tidak bertentangan dengan KUH Perdata.",
        "ai_analysis": "",
        "supporting_regulations": ctx["supporting_regulations"],
        **favorability.empty_position(),
    }


def _build_clause_result(ctx: dict, ans: dict) -> dict:
    """Normalize a parsed LLM compliance verdict dict into the report row shape."""
    status_raw = str(ans.get("status", "BERESIKO")).upper()
    if "SESUAI" in status_raw:
        status_final = "SESUAI"
    elif "FATAL" in status_raw:
        status_final = "FATAL"
    elif "TIDAK DIATUR" in status_raw:
        status_final = "TIDAK DIATUR"
    else:
        status_final = "BERESIKO"

    has_internal_ref = any(
        (r.get("jenis") or "").strip().lower() == "dokumen internal"
        for r in (ctx.get("supporting_regulations") or [])
    )
    matched_rules_ctx = ctx.get("matched_custom_rules") or []
    has_custom_rules = bool(matched_rules_ctx)

    raw_sources = ans.get("violation_sources")
    violation_sources: list[str] = []
    if isinstance(raw_sources, list):
        for s in raw_sources:
            sl = str(s).strip().lower()
            if sl == "internal_policy" and not (has_internal_ref or has_custom_rules):
                continue
            if sl in ("internal_policy", "external_regulation") and sl not in violation_sources:
                violation_sources.append(sl)

    raw_violated_rules = ans.get("violated_rules")
    violated_rules = (
        [str(r).strip() for r in raw_violated_rules if str(r).strip()]
        if has_custom_rules and isinstance(raw_violated_rules, list)
        else []
    )
    if violated_rules and "internal_policy" not in violation_sources:
        violation_sources.append("internal_policy")

    if not violation_sources and status_final in ("FATAL", "BERESIKO"):
        violation_sources = ["internal_policy"] if has_internal_ref and not any(
            (r.get("jenis") or "").strip().lower() != "dokumen internal"
            for r in (ctx.get("supporting_regulations") or [])
        ) else ["external_regulation"]

    violated_rule_categories: list[str] = []
    if "internal_policy" in violation_sources and matched_rules_ctx:
        vr_lower = [v.lower() for v in violated_rules]
        for r in matched_rules_ctx:
            r_title = (r.get("title") or "").strip().lower()
            r_cat = (r.get("category") or "General").strip()
            if vr_lower and r_title and any(r_title in v or v in r_title for v in vr_lower):
                if r_cat not in violated_rule_categories:
                    violated_rule_categories.append(r_cat)
        if not violated_rule_categories:
            for r in matched_rules_ctx:
                r_cat = (r.get("category") or "General").strip()
                if r_cat not in violated_rule_categories:
                    violated_rule_categories.append(r_cat)

    return favorability.apply_position({
        "pasal": ctx["pasal_label"],
        "isi_pasal": ctx["desc"],
        "status": status_final,
        "pasal_regulasi_terkait": "" if status_final == "TIDAK DIATUR" else ans.get("pasal_regulasi_terkait", ""),
        "penjelasan": ans.get("penjelasan", "Gagal diverifikasi"),
        "rekomendasi": ans.get("rekomendasi", ""),
        "ai_analysis": ans.get("ai_analysis", ""),
        "supporting_regulations": [] if status_final == "TIDAK DIATUR" else ctx["supporting_regulations"],
        "violation_sources": violation_sources,
        "violated_rules": violated_rules,
        "violated_rule_categories": violated_rule_categories,
    }, ans)


def _verify_single_clause(
    ctx: dict,
    doc_type: str,
    pihak_1: str,
    pihak_2: str,
    sektor: str,
    pokok: str,
    pihak_kita_nama: str = "",
    peran_kita: Optional[str] = None,
) -> dict:
    """Run single-clause LLM compliance verification given retrieved context."""
    pasal_label = ctx["pasal_label"]
    desc = ctx["desc"]
    supporting_regulations = ctx["supporting_regulations"]
    relevant_refs = ctx["relevant_refs"]

    from services import custom_rules as _custom_rules
    try:
        if ctx.get("matched_custom_rules") is not None:
            _selected_rules = ctx["matched_custom_rules"]
        else:
            _all_rules = _custom_rules.get_effective_rules(
                workspace_id=ctx.get("workspace_id"),
                report_id=ctx.get("report_id"),
            )
            _selected_rules = _custom_rules.select_relevant_rules(
                _all_rules, clause_text=desc, category_hint=pasal_label
            )
        _rules_block = _custom_rules.format_rules_for_prompt(_selected_rules, include_fallback=True)
    except Exception:
        _rules_block = ""

    if not relevant_refs and not _rules_block:
        return _unregulated_clause_result(ctx)

    has_internal_ref = any(
        (r.get("jenis") or "").strip().lower() == "dokumen internal"
        for r in (supporting_regulations or [])
    )
    sources_hint = (
        '["external_regulation" dan/atau "internal_policy" — kosongkan [] jika SESUAI]'
        if (has_internal_ref or _rules_block)
        else '["external_regulation" — kosongkan [] jika SESUAI; JANGAN gunakan "internal_policy" karena tidak ada dokumen internal]'
    )
    combined_regs = "\n\n".join(relevant_refs)
    prompt_verify = (
        "Anda adalah auditor kepatuhan hukum senior Indonesia yang sangat teliti. "
        "Analisis klausul kontrak berikut secara mendalam menggunakan regulasi yang tersedia.\n\n"

        f"KONTEKS DOKUMEN:\n"
        f"- Jenis: {doc_type}\n"
        f"- Pihak Pertama: {pihak_1}\n"
        f"- Pihak Kedua: {pihak_2}\n"
        f"- Sektor: {sektor}\n"
        f"- Pokok Perjanjian: {pokok}\n\n"

        f"KLAUSUL YANG DIANALISIS ({pasal_label}):\n{desc}\n\n"

        f"REGULASI YANG BERLAKU:\n{combined_regs}\n\n"
        + (
            f"ATURAN INTERNAL / PLAYBOOK TIM LEGAL:\n{_rules_block}\n\n"
            "CATATAN ATURAN INTERNAL: Periksa klausul ini juga terhadap ATURAN INTERNAL / PLAYBOOK TIM LEGAL di atas. "
            "Jika melanggar aturan internal berstatus FATAL, naikkan status klausul menjadi FATAL. "
            "Jika terdapat Preferred Fallback Wording, jadikan acuan utama untuk rekomendasi perbaikan.\n\n"
            if _rules_block else ""
        )
        + "ATURAN KELAYAKAN REGULASI (WAJIB — APPLICABILITY GATE):\n"
        "- Sebelum menandai BERESIKO atau FATAL, pastikan regulasi yang dikutip BENAR-BENAR berlaku secara hukum untuk PARA PIHAK dan SEKTOR pada KONTEKS DOKUMEN di atas.\n"
        "- JANGAN memaksakan pelanggaran dari regulasi sektor lain yang tidak relevan (misal: aturan Bank/BPRS atau Likuidasi pada kontrak logistik/IT non-bank, tabel tarif bea masuk/HS Code pada sewa armada domestik, atau aturan pemungut pajak bendahara pada kontrak B2B swasta).\n"
        "- Jika tidak ada regulasi di atas yang relevan secara sektor/subjek hukum dengan kontrak ini, abaikan regulasi yang tidak relevan tersebut dan berikan status TIDAK DIATUR (atau SESUAI jika klausul wajar secara komersial).\n\n"
        + "INSTRUKSI ANALISIS (ikuti urutan ini):\n"
        "1. Identifikasi: Apa topik hukum utama klausul ini? (pembayaran, kerahasiaan, PHK, dll)\n"
        "2. Kesesuaian: Apakah klausul ini SECARA EKSPLISIT diatur, dilarang, atau diwajibkan oleh satu atau lebih regulasi / dokumen internal di atas?\n"
        "   Jika melanggar atau terkait dengan LEBIH DARI SATU regulasi atau dokumen internal, sebutkan SEMUANYA secara eksplisit (pisahkan dengan '; ').\n"
        "3. Risiko: Identifikasi seluruh risiko hukum & ketidaksesuaian prosedur internal secara konkret.\n"
        "4. Verdict: Berikan satu dari empat status:\n"
        "   - SESUAI: klausul patuh terhadap regulasi yang relevan dan tidak berisiko\n"
        "   - BERESIKO: klausul perlu perbaikan atau klarifikasi terhadap regulasi\n"
        "   - FATAL: klausul melanggar ketentuan wajib regulasi\n"
        "   - TIDAK DIATUR: TIDAK ADA regulasi di atas yang benar-benar mengatur topik klausul ini\n\n"

        + favorability.position_prompt_block(pihak_kita_nama or pihak_1, peran_kita) +

        "Kembalikan HANYA JSON berikut (tanpa markdown, tanpa teks lain):\n"
        '{\n'
        '  "status": "SESUAI" | "BERESIKO" | "FATAL" | "TIDAK DIATUR",\n'
        f'  "violation_sources": {sources_hint},\n'
        + ('  "violated_rules": ["judul aturan internal yang dilanggar jika ada, atau []"],\n' if _rules_block else '')
        + '  "pasal_regulasi_terkait": "misal: Pasal 15 ayat (3) PP 45/2015",\n'
        '  "penjelasan": "penjelasan spesifik 1-2 kalimat merujuk regulasi",\n'
        '  "rekomendasi": "saran perbaikan konkret (kosongkan jika SESUAI)",\n'
        '  "ai_analysis": "dampak bisnis jangka panjang (isi hanya jika BERESIKO atau FATAL)",\n'
        '  "kelebihan": [{"poin": "...", "alasan": "...", "dasar": "hukum"}],\n'
        '  "kekurangan": [{"poin": "...", "alasan": "...", "dasar": "komersial"}],\n'
        '  "posisi_perusahaan": "MENGUNTUNGKAN" | "NETRAL" | "MERUGIKAN",\n'
        '  "catatan_posisi": "satu kalimat",\n'
        '  "tindakan_disarankan": "PERTAHANKAN" | "TINJAU_REVISI" | "PERTIMBANGKAN_HAPUS (isi jika status TIDAK DIATUR, atau jika SESUAI & MERUGIKAN)",\n'
        '  "saran_tindakan": "1-2 kalimat saran pertimbangan untuk tim legal (isi jika status TIDAK DIATUR, atau jika SESUAI & MERUGIKAN)"\n'
        '}'
    )

    try:
        raw_v = call_llm(
            [{"role": "user", "content": prompt_verify}],
            temperature=0.1,
            timeout=45,
            max_attempts=2,
            thinking=False,
        )
        ans = extract_json(raw_v)
        return _build_clause_result(ctx, ans)

    except HTTPException as e:
        print(f"[Compliance] Verification HTTP error: {e.detail}")
        return {
            "pasal": pasal_label, "isi_pasal": desc, "status": "ERROR",
            "pasal_regulasi_terkait": "",
            "penjelasan": "Layanan AI sedang mengalami gangguan koneksi sementara. Silakan coba lagi dalam beberapa saat.",
            "rekomendasi": "Coba ulang analisis.",
            "ai_analysis": "", "supporting_regulations": supporting_regulations,
            **favorability.empty_position(),
        }
    except Exception as e:
        print(f"[Compliance] Parsing error for {pasal_label}: {e}")
        return {
            "pasal": pasal_label, "isi_pasal": desc, "status": "ERROR",
            "pasal_regulasi_terkait": "",
            "penjelasan": "Format respons LLM tidak valid.",
            "rekomendasi": "-",
            "ai_analysis": "", "supporting_regulations": supporting_regulations,
            **favorability.empty_position(),
        }


def verify_clauses_batch(
    batch_contexts: list[dict],
    doc_type: str,
    pihak_1: str,
    pihak_2: str,
    sektor: str,
    pokok: str,
    pihak_kita_nama: str = "",
    peran_kita: Optional[str] = None,
) -> list[dict]:
    """Verify a small batch of clauses (e.g. 3-5) in one LLM call, falling back
    to single-clause verification for any missing or unparseable item."""
    if not batch_contexts:
        return []
    if len(batch_contexts) == 1:
        return [
            _verify_single_clause(
                batch_contexts[0], doc_type, pihak_1, pihak_2, sektor, pokok,
                pihak_kita_nama, peran_kita,
            )
        ]

    from services import custom_rules as _custom_rules

    any_has_rules = False
    any_has_internal = False
    clause_blocks = []
    for idx, ctx in enumerate(batch_contexts):
        combined_regs = "\n\n".join(ctx["relevant_refs"])
        item_rules = ctx.get("matched_custom_rules") or []
        if item_rules:
            any_has_rules = True
        if any((r.get("jenis") or "").strip().lower() == "dokumen internal" for r in (ctx.get("supporting_regulations") or [])):
            any_has_internal = True
        rules_block = _custom_rules.format_rules_for_prompt(item_rules, include_fallback=True)
        rules_section = f"\n\nATURAN INTERNAL / PLAYBOOK ITEM {idx} (WAJIB DIPATUHI):\n{rules_block}" if rules_block else ""
        regs_section = f"REGULASI TERKAIT ITEM {idx}:\n{combined_regs}" if combined_regs else f"REGULASI TERKAIT ITEM {idx}: (Tidak ada regulasi eksternal langsung)"
        clause_blocks.append(
            f"=== ITEM {idx} ({ctx['pasal_label']}) ===\n"
            f"KLAUSUL:\n{ctx['desc']}\n\n"
            f"{regs_section}{rules_section}"
        )

    batch_sources_hint = (
        '["external_regulation" dan/atau "internal_policy" — kosongkan [] jika SESUAI]'
        if (any_has_internal or any_has_rules)
        else '["external_regulation" — kosongkan [] jika SESUAI; JANGAN gunakan "internal_policy" karena tidak ada dokumen internal]'
    )
    items_text = "\n\n".join(clause_blocks)
    prompt_batch = (
        "Anda adalah auditor kepatuhan hukum senior Indonesia yang sangat teliti. "
        "Analisis setiap item klausul kontrak di bawah ini secara terpisah dan mendalam menggunakan regulasi yang menyertainya.\n\n"

        f"KONTEKS DOKUMEN:\n"
        f"- Jenis: {doc_type}\n"
        f"- Pihak Pertama: {pihak_1}\n"
        f"- Pihak Kedua: {pihak_2}\n"
        f"- Sektor: {sektor}\n"
        f"- Pokok Perjanjian: {pokok}\n\n"

        f"{items_text}\n\n"

        "ATURAN KELAYAKAN REGULASI (WAJIB — APPLICABILITY GATE):\n"
        "- Sebelum menandai BERESIKO atau FATAL, pastikan regulasi yang dikutip BENAR-BENAR berlaku secara hukum untuk PARA PIHAK dan SEKTOR pada KONTEKS DOKUMEN di atas.\n"
        "- JANGAN memaksakan pelanggaran dari regulasi sektor lain yang tidak relevan (misal: aturan Bank/BPRS atau Likuidasi pada kontrak logistik/IT non-bank, tabel tarif bea masuk/HS Code pada sewa armada domestik, atau aturan pemungut pajak bendahara pada kontrak B2B swasta).\n"
        "- Jika tidak ada regulasi pada item tersebut yang relevan secara sektor/subjek hukum dengan kontrak ini, abaikan regulasi yang tidak relevan tersebut dan berikan status TIDAK DIATUR (atau SESUAI jika klausul wajar secara komersial).\n\n"

        "INSTRUKSI ANALISIS UNTUK SETIAP ITEM (ikuti urutan ini):\n"
        "1. Identifikasi: Apa topik hukum utama klausul item tersebut? (pembayaran, kerahasiaan, PHK, dll)\n"
        "2. Kesesuaian: Apakah klausul item tersebut SECARA EKSPLISIT diatur, dilarang, atau diwajibkan oleh satu atau lebih regulasi / dokumen internal pada item tersebut?\n"
        "   Jika melanggar atau terkait dengan LEBIH DARI SATU regulasi atau dokumen internal, sebutkan SEMUANYA secara eksplisit (pisahkan dengan '; ').\n"
        "3. Risiko: Identifikasi seluruh risiko hukum & ketidaksesuaian prosedur internal secara konkret.\n"
        "4. Verdict: Berikan satu dari empat status:\n"
        "   - SESUAI: klausul patuh terhadap regulasi yang relevan dan tidak berisiko\n"
        "   - BERESIKO: klausul perlu perbaikan atau klarifikasi terhadap regulasi\n"
        "   - FATAL: klausul melanggar ketentuan wajib regulasi\n"
        "   - TIDAK DIATUR: TIDAK ADA regulasi pada item tersebut yang benar-benar mengatur topik klausul ini\n\n"

        + favorability.position_prompt_block(pihak_kita_nama or pihak_1, peran_kita) +

        f"Kembalikan HANYA JSON objek dengan key \"results\" berisi array tepat {len(batch_contexts)} objek (satu untuk setiap id 0..{len(batch_contexts) - 1}, tanpa markdown, tanpa teks lain):\n"
        '{\n'
        '  "results": [\n'
        '    {\n'
        '      "id": 0,\n'
        '      "status": "SESUAI" | "BERESIKO" | "FATAL" | "TIDAK DIATUR",\n'
        f'      "violation_sources": {batch_sources_hint},\n'
        + ('      "violated_rules": ["judul aturan internal/playbook yang dilanggar, kosongkan [] jika tidak ada"],\n' if any_has_rules else '')
        + '      "pasal_regulasi_terkait": "misal: Pasal 15 ayat (3) PP 45/2015",\n'
        '      "penjelasan": "penjelasan spesifik 1-2 kalimat merujuk regulasi",\n'
        '      "rekomendasi": "saran perbaikan konkret (kosongkan jika SESUAI)",\n'
        '      "ai_analysis": "dampak bisnis jangka panjang (isi hanya jika BERESIKO atau FATAL)",\n'
        '      "kelebihan": [{"poin": "...", "alasan": "...", "dasar": "hukum"}],\n'
        '      "kekurangan": [{"poin": "...", "alasan": "...", "dasar": "komersial"}],\n'
        '      "posisi_perusahaan": "MENGUNTUNGKAN" | "NETRAL" | "MERUGIKAN",\n'
        '      "catatan_posisi": "satu kalimat"\n'
        '    }\n'
        '  ]\n'
        '}'
    )

    by_id: dict[int, dict] = {}
    label_to_ids: dict[str, list[int]] = {}
    for idx, ctx in enumerate(batch_contexts):
        label_to_ids.setdefault(favorability.label_key(ctx.get("pasal_label")), []).append(idx)

    try:
        raw_v = call_llm(
            [{"role": "user", "content": prompt_batch}],
            temperature=0.1,
            timeout=60,
            max_attempts=2,
            thinking=False,
        )
        parsed = extract_json(raw_v)
        items = parsed.get("results") if isinstance(parsed, dict) else parsed
        if isinstance(items, list):
            for pos, item in enumerate(items):
                if not isinstance(item, dict):
                    continue
                item_id: Optional[int] = None
                if "id" in item and item.get("id") is not None:
                    try:
                        cand_id = int(item.get("id"))
                        if 0 <= cand_id < len(batch_contexts) and cand_id not in by_id:
                            item_id = cand_id
                    except (TypeError, ValueError):
                        item_id = None
                if item_id is None and item.get("pasal"):
                    bucket = label_to_ids.get(favorability.label_key(item.get("pasal")))
                    if bucket:
                        for cand_id in bucket:
                            if cand_id not in by_id:
                                item_id = cand_id
                                break
                if item_id is None and pos < len(batch_contexts) and pos not in by_id:
                    item_id = pos
                if item_id is not None:
                    by_id[item_id] = item
    except Exception as e:
        print(f"[Compliance] Batch verify fallback triggered ({len(batch_contexts)} clauses): {e}")

    out: list[dict] = []
    for idx, ctx in enumerate(batch_contexts):
        if idx in by_id:
            out.append(_build_clause_result(ctx, by_id[idx]))
        else:
            out.append(
                _verify_single_clause(
                    ctx, doc_type, pihak_1, pihak_2, sektor, pokok,
                    pihak_kita_nama, peran_kita,
                )
            )
    return out


def process_single_pasal(c, doc_type, pihak_1, pihak_2, sektor, pokok, COSINE_THRESHOLD, uid, excluded, report_id,
                         pihak_kita_nama="", peran_kita=None, contract_categories=None, precomputed_vec=None):
    ctx = _retrieve_clause_context(
        c, doc_type, sektor, COSINE_THRESHOLD, uid, excluded, report_id,
        contract_categories=contract_categories,
        precomputed_vec=precomputed_vec,
    )
    if ctx is None:
        return None
    return _verify_single_clause(
        ctx, doc_type, pihak_1, pihak_2, sektor, pokok,
        pihak_kita_nama, peran_kita,
    )

def extract_docx_content(file_path: str, filename: str, use_ocr: bool = False) -> str:
    """
    Extracts text from DOCX documents with robust multi-layer handling:
    1. Standard paragraphs, table cells, Content Controls (w:sdt), floating textboxes (w:txbxContent),
       headers/footers, and DrawingML shapes in natural document order.
    2. Scanned pages / embedded images in word/media/:
       If extracted text < 100 chars (scanned document / image-heavy docx),
       extracts page images in document sequence, normalizes them via Pillow (supporting PNG, JPEG,
       single/multi-page TIFF, BMP, GIF, WEBP), and passes them through VLM in parallel.
    3. Fallback to PyMuPDF rendering if images are vector metafiles (EMF/WMF) or non-standard DOCX.
    """
    import io
    import re
    import docx
    import zipfile
    import xml.etree.ElementTree as ET
    from PIL import Image
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    from services.llm_client import call_llm_vision, VLM_PAGE_PROMPT, vlm_extract_page_image
    from services.rag_service import extract_text_hybrid

    try:
        fsize = os.path.getsize(file_path)
    except Exception:
        fsize = -1
    print(f"  [DOCX] Inspecting {filename} ({fsize} bytes, use_ocr={use_ocr})")

    # If a PDF was renamed to .docx, route to hybrid PDF extractor
    try:
        with open(file_path, "rb") as fh:
            magic = fh.read(5)
        if magic == b"%PDF-":
            print(f"  [DOCX] File {filename} has %PDF- header; routing to extract_text_hybrid")
            return extract_text_hybrid(file_path, force_vlm=use_ocr)
    except Exception:
        pass

    full_text = []
    seen_snippets = set()

    def _add_line(txt: str):
        cleaned = txt.strip()
        if cleaned:
            full_text.append(cleaned)
            seen_snippets.add(cleaned)

    # 1. Standard paragraphs and tables in natural document body order
    try:
        doc = docx.Document(file_path)
        for child in doc.element.body:
            tag = child.tag.split('}')[-1]
            if tag == 'p':
                p = Paragraph(child, doc)
                _add_line(p.text)
            elif tag == 'tbl':
                tbl = Table(child, doc)
                for row in tbl.rows:
                    seen_tc: set[int] = set()
                    row_data: list[str] = []
                    for cell in row.cells:
                        tc_id = id(cell._tc)
                        if tc_id in seen_tc:
                            continue
                        seen_tc.add(tc_id)
                        cell_txt = cell.text.strip().replace('\n', ' ')
                        if cell_txt:
                            row_data.append(cell_txt)
                    if row_data:
                        _add_line(" | ".join(row_data))

        # Walk any remaining w:p in body (captures w:sdt, w:txbxContent, v:textbox)
        try:
            for p_elem in doc.element.xpath('.//w:p'):
                txt = "".join(p_elem.xpath('.//w:t/text()')).strip()
                if txt and txt not in seen_snippets:
                    _add_line(txt)
        except Exception as xe:
            print(f"  [DOCX] w:p xpath scan warning: {xe}")

        # DrawingML shapes text (a:p / a:t)
        try:
            for p_elem in doc.element.xpath('.//a:p'):
                txt = "".join(p_elem.xpath('.//a:t/text()')).strip()
                if txt and txt not in seen_snippets:
                    _add_line(txt)
        except Exception:
            pass

        # Headers & footers
        try:
            for section in doc.sections:
                for hf in (section.header, section.footer):
                    if hf:
                        for p in hf.paragraphs:
                            if p.text.strip() and p.text.strip() not in seen_snippets:
                                _add_line(p.text)
        except Exception:
            pass
    except Exception as e:
        print(f"  [DOCX] Standard text parser error for {filename}: {e}")

    extracted_text = "\n".join(full_text).strip()
    print(f"  [DOCX] Native XML text extracted: {len(extracted_text)} chars")

    # Native digital DOCX with substantial XML text is already lossless â€” return directly
    if len(extracted_text) >= 100:
        return extracted_text

    # 2. Embedded image extraction (scanned DOCX fallback or forced OCR)
    try:
        if zipfile.is_zipfile(file_path):
            with zipfile.ZipFile(file_path, 'r') as z:
                rels_map = {}
                if 'word/_rels/document.xml.rels' in z.namelist():
                    rels_root = ET.fromstring(z.read('word/_rels/document.xml.rels'))
                    for rel in rels_root:
                        rid = rel.get('Id')
                        target = rel.get('Target', '')
                        if 'media/' in target:
                            if not target.startswith('word/'):
                                target = 'word/' + target.lstrip('/')
                            rels_map[rid] = target

                ordered_images = []
                if 'word/document.xml' in z.namelist():
                    doc_root = ET.fromstring(z.read('word/document.xml'))
                    for elem in doc_root.iter():
                        for attr_val in elem.attrib.values():
                            if attr_val in rels_map:
                                img_path = rels_map[attr_val]
                                if img_path in z.namelist() and img_path not in ordered_images:
                                    ordered_images.append(img_path)

                all_media = [
                    f for f in z.namelist()
                    if f.startswith('word/media/')
                ]
                def natural_sort_key(s):
                    return [int(t) if t.isdigit() else t.lower() for t in re.split(r'(\d+)', s)]
                all_media.sort(key=natural_sort_key)

                for img in all_media:
                    if img not in ordered_images:
                        ordered_images.append(img)

                media_summary = [(m, z.getinfo(m).file_size) for m in ordered_images]
                print(f"  [DOCX] Found {len(ordered_images)} media item(s) in archive: {media_summary[:15]}")

                # Filter out tiny decorative icons (< 10KB)
                candidate_images = [img for img in ordered_images if z.getinfo(img).file_size > 10000]

                # Convert candidate images (including multi-frame TIFFs) into normalized PNG base64 pages
                page_b64_list: list[str] = []
                for img_name in candidate_images:
                    if len(page_b64_list) >= 30:
                        break
                    try:
                        raw_bytes = z.read(img_name)
                        with Image.open(io.BytesIO(raw_bytes)) as pil_img:
                            n_frames = getattr(pil_img, "n_frames", 1)
                            for frame_idx in range(min(n_frames, 30 - len(page_b64_list))):
                                if n_frames > 1:
                                    pil_img.seek(frame_idx)
                                rgb_img = pil_img.convert("RGB")
                                # Skip decorative logos, letterheads, and thin banners
                                if rgb_img.width < 300 or rgb_img.height < 300:
                                    continue
                                aspect = max(rgb_img.width / rgb_img.height, rgb_img.height / rgb_img.width)
                                if aspect > 4.0:
                                    continue
                                rgb_img.thumbnail((2200, 2200), Image.Resampling.LANCZOS)
                                out_buf = io.BytesIO()
                                rgb_img.save(out_buf, format="PNG", optimize=True)
                                page_b64_list.append(base64.b64encode(out_buf.getvalue()).decode("utf-8"))
                    except Exception as img_err:
                        print(f"  [DOCX] Pillow could not decode {img_name}: {img_err}")

                if page_b64_list:
                    print(f"  [DOCX->VLM] Submitting {len(page_b64_list)} normalized page image(s) to VLM...")
                    def _ocr_page(args: tuple[int, str]) -> tuple[int, str]:
                        idx, b64_data = args
                        try:
                            txt = call_llm_vision(b64_data, VLM_PAGE_PROMPT, timeout=75)
                            if txt and txt.strip():
                                print(f"    [DOCX->VLM] Page {idx}/{len(page_b64_list)} extracted ({len(txt.strip())} chars)")
                                return idx, f"--- Halaman {idx} ---\n{txt.strip()}"
                        except Exception as ve:
                            print(f"    [DOCX->VLM] Page {idx} error: {ve}")
                        return idx, ""

                    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                        results = list(pool.map(_ocr_page, enumerate(page_b64_list, start=1)))

                    results.sort(key=lambda x: x[0])
                    vlm_pages_text = [text for _, text in results if text]
                    if vlm_pages_text:
                        combined_vlm = "\n\n".join(vlm_pages_text)
                        if extracted_text:
                            return f"{extracted_text}\n\n{combined_vlm}"
                        return combined_vlm
    except Exception as ze:
        print(f"  [DOCX] Embedded image extraction error for {filename}: {ze}")

    # 3. Final fallback: PyMuPDF direct document page rendering (handles EMF/WMF or complex layouts)
    try:
        import fitz
        fitz_doc = fitz.open(file_path)
        if len(fitz_doc) > 0:
            print(f"  [DOCX->PyMuPDF] Rendering {len(fitz_doc)} page(s) via PyMuPDF fallback...")
            vlm_pages = []
            for pno in range(min(len(fitz_doc), 25)):
                page = fitz_doc.load_page(pno)
                p_txt = page.get_text("text").strip()
                if len(p_txt) >= 80:
                    vlm_pages.append(p_txt)
                elif page.get_images(full=False):
                    b64_img = vlm_extract_page_image(page)
                    ocr_txt = call_llm_vision(b64_img, VLM_PAGE_PROMPT, timeout=75)
                    if ocr_txt and ocr_txt.strip():
                        vlm_pages.append(f"--- Halaman {pno + 1} ---\n{ocr_txt.strip()}")
            fitz_doc.close()
            if vlm_pages:
                return "\n\n".join(vlm_pages)
    except Exception as fe:
        print(f"  [DOCX->PyMuPDF] Fallback error: {fe}")

    return extracted_text


def extract_text_multi_format(file_path: str, filename: str, use_ocr: bool = False) -> str:
    from services.rag_service import extract_text_hybrid
    from services.llm_client import call_llm_vision, VLM_PAGE_PROMPT
    """
    Extracts text from various file formats: PDF, DOCX, XLSX, PPTX, JPG, PNG, TXT.
    Routes to the appropriate extractor based on the file extension.
    """
    ext = filename.lower().split('.')[-1]
    
    if ext == 'pdf':
        # Smart per-page routing: clean digital pages use PyMuPDF (<0.2s),
        # while scanned/image-only or garbled pages automatically route to VLM.
        return extract_text_hybrid(file_path, force_vlm=False)
        
    elif ext == 'txt':
        with open(file_path, 'r', encoding='utf-8') as f:
            return f.read()
            
    elif ext in ['jpg', 'jpeg', 'png']:
        # (R1 bugfix: the traditional-OCR image path was dead in every shipped
        # image -- parser.ocr was always None, so use_ocr=true returned
        # "[OCR GAGAL INISIALISASI]". Both toggle states now use the VLM path.)
        print(f"  [VLM] Image extraction for {filename}")
        with open(file_path, "rb") as f:
            img_b64 = base64.b64encode(f.read()).decode('utf-8')
        mime = f"image/{'png' if ext == 'png' else 'jpeg'}"
        vlm_text = call_llm_vision(img_b64, VLM_PAGE_PROMPT, timeout=60, mime_type=mime)
        return vlm_text.strip()
        
    elif ext == 'docx':
        return extract_docx_content(file_path, filename, use_ocr=use_ocr)
            
    elif ext == 'pptx':
        try:
            from pptx import Presentation
            prs = Presentation(file_path)
            full_text = []
            for slide in prs.slides:
                for shape in slide.shapes:
                    if hasattr(shape, "text") and shape.text.strip():
                        full_text.append(shape.text.strip())
            return "\n".join(full_text)
        except Exception as e:
            print(f"Error parsing PPTX: {e}")
            return ""
            
    elif ext == 'xlsx':
        try:
            import openpyxl
            wb = openpyxl.load_workbook(file_path, data_only=True)
            ws = wb.active
            full_text = []
            for row in ws.iter_rows(values_only=True):
                row_data = [str(cell).strip() for cell in row if cell is not None and str(cell).strip()]
                if row_data:
                    full_text.append(" | ".join(row_data))
            return "\n".join(full_text)
        except Exception as e:
            print(f"Error parsing XLSX: {e}")
            return ""
            
    else:
        return ""


# require_role("pengguna") blocks insinyur ti (business feature) and is declared
# before the limiter so a 403 never consumes rate-limit budget.
class _ComplianceCancelled(Exception):
    """Raised internally when a background compliance job is cancelled by the user."""


_COMPLIANCE_JOBS_LOCK = threading.Lock()
_COMPLIANCE_JOBS: dict[str, dict[str, Any]] = {}
_JOB_TTL_SECONDS = 3600
_EXTRACT_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="cmp-extract")
_ANALYZE_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=3, thread_name_prefix="cmp-analyze")


def _cleanup_temp_path(path: str | None) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except Exception:
            pass


def _prune_old_compliance_jobs() -> None:
    now = time.time()
    stale: list[tuple[str, str | None]] = []
    for jid, job in _COMPLIANCE_JOBS.items():
        finished_at = job.get("finished_at")
        created_at = job.get("created_at", now)
        if (finished_at and (now - finished_at) > _JOB_TTL_SECONDS) or ((now - created_at) > _JOB_TTL_SECONDS):
            stale.append((jid, job.get("temp_path")))
    for jid, temp_path in stale:
        _COMPLIANCE_JOBS.pop(jid, None)
        _cleanup_temp_path(temp_path)


def _save_compliance_upload(file: UploadFile) -> tuple[str, str]:
    """Validate and persist an uploaded contract file to a temporary path."""
    allowed_exts = ['.pdf', '.docx', '.xlsx', '.pptx', '.jpg', '.jpeg', '.png', '.txt']
    ext = os.path.splitext((file.filename or "").lower())[1]

    if ext not in allowed_exts:
        raise HTTPException(
            status_code=400,
            detail="Format file tidak didukung. Harap unggah PDF, DOCX, XLSX, PPTX, JPG, PNG, atau TXT.",
        )

    max_file_size = 50 * 1024 * 1024  # 50 MB
    file.file.seek(0, 2)
    file_size = file.file.tell()
    file.file.seek(0)

    if file_size > max_file_size:
        raise HTTPException(status_code=413, detail="File too large (max 50MB)")

    upload_id = str(uuid.uuid4())[:8]
    clean_filename = os.path.basename(file.filename or "")
    if not clean_filename or clean_filename in ('.', '..'):
        raise HTTPException(status_code=400, detail="Nama file tidak valid.")
    temp_path = os.path.join(PDFS_DIR, f"temp_check_{upload_id}_{clean_filename}")

    with open(temp_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)
    return temp_path, clean_filename


def _run_extract_pass(
    temp_path: str,
    clean_filename: str,
    use_ocr: str,
    pihak_kita: str,
    peran_kita: str | None,
    progress_cb: Callable[[str, int, str, str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict:
    """Run Pass 0 (text + metadata) and Pass 1 (clause extraction)."""
    from services.rag_service import (
        extract_document_metadata_combined, extract_pasal_items,
        llm_extract_pasal_items,
    )

    def _emit(stage: str, pct: int, label: str, state: str = "active") -> None:
        if progress_cb:
            progress_cb(stage, pct, label, state)

    def _check_cancel() -> None:
        if cancel_check and cancel_check():
            raise _ComplianceCancelled()

    _check_cancel()
    _emit("extract", 10, "Mengekstrak teks dokumen...")

    print(f"[Compliance] Starting extraction for: {clean_filename}")
    is_ocr = use_ocr.lower() == "true"
    bilingual_meta = None
    if not is_ocr:
        try:
            from services import bilingual_extractor
            fname_lower = clean_filename.lower()
            if fname_lower.endswith(".pdf"):
                bilingual_meta = bilingual_extractor.extract_bilingual_from_pdf(temp_path)
            elif fname_lower.endswith(".docx"):
                bilingual_meta = bilingual_extractor.extract_bilingual_from_docx(temp_path)
        except Exception as be:
            print(f"[Compliance] Bilingual pre-scan skipped: {be}")
            bilingual_meta = None

    if bilingual_meta and bilingual_meta.get("is_bilingual") and bilingual_meta.get("segments"):
        from services import bilingual_extractor
        gov_lang = bilingual_meta.get("governing_language") or "id"
        full_text = bilingual_extractor.build_governing_text(bilingual_meta["segments"], gov_lang)
        if len(full_text.strip()) < 100:
            full_text = extract_text_multi_format(temp_path, clean_filename, use_ocr=is_ocr)
    else:
        full_text = extract_text_multi_format(temp_path, clean_filename, use_ocr=is_ocr)
    text_snippet = full_text[:250000]

    if len(text_snippet.strip()) < 100:
        raise HTTPException(
            status_code=400,
            detail="Dokumen tidak dapat dibaca atau teks kurang dari 100 karakter. Jika dokumen berupa pindaian (scan) atau gambar dalam DOCX/PDF, pastikan gambar terbaca jelas atau aktifkan opsi OCR."
        )

    _check_cancel()
    _emit("extract", 55, "Mengekstrak metadata & tanggal...")

    print("[Compliance] Pass 0: Extracting metadata, signing date, duration & expiry...")
    doc_ctx, tanggal_pembuatan, durasi_bulan, explicit_end_date = (
        extract_document_metadata_combined(full_text)
    )

    doc_type = doc_ctx.get("jenis_dokumen", "Kontrak")
    pihak_1  = doc_ctx.get("pihak_pertama", "Pihak Pertama")
    pihak_2  = doc_ctx.get("pihak_kedua", "Pihak Kedua")
    sektor   = doc_ctx.get("sektor_bisnis", "umum")
    pokok    = doc_ctx.get("pokok_perjanjian", "")

    posisi_raw = (pihak_kita or "pertama").strip().lower()
    pihak_kita_key = "kedua" if posisi_raw == "kedua" else "pertama"
    pihak_kita_nama = pihak_2 if pihak_kita_key == "kedua" else pihak_1
    raw_peran = peran_kita
    if not raw_peran:
        raw_peran = (
            doc_ctx.get("peran_pihak_kedua")
            if pihak_kita_key == "kedua"
            else doc_ctx.get("peran_pihak_pertama")
        )
    peran_kita_clean = favorability.normalize_peran(raw_peran) or (
        str(raw_peran).strip() if raw_peran and str(raw_peran).strip().lower() not in {"null", "none"} else None
    )
    print(f"[Compliance] Scoring position for: {pihak_kita_nama} ({peran_kita_clean or 'peran tidak ditentukan'})")

    tanggal_berakhir = None
    if tanggal_pembuatan and durasi_bulan:
        try:
            start_date = datetime.strptime(tanggal_pembuatan, "%Y-%m-%d")
            end_date = start_date + relativedelta(months=int(durasi_bulan))
            tanggal_berakhir = end_date.strftime("%Y-%m-%d")
            print(f"[Compliance] Expiry computed: {tanggal_pembuatan} + {durasi_bulan}mo = {tanggal_berakhir}")
        except Exception as e:
            print(f"[Compliance] Failed to compute expiry: {e}")

    if not tanggal_berakhir and explicit_end_date:
        tanggal_berakhir = explicit_end_date
        print(f"[Compliance] Using explicit end date: {tanggal_berakhir}")

    _check_cancel()
    _emit("extract", 80, "Mengekstrak daftar pasal...")

    print("[Compliance] Pass 1: Extracting clauses & sections...")
    pasal_items = extract_pasal_items(text_snippet, max_items=80, max_chars_per_pasal=4000)

    if len(pasal_items) < 2:
        print("[Compliance] Regex found <2 clauses, falling back to LLM extractor...")
        pasal_items = llm_extract_pasal_items(full_text, max_items=80)

    if not pasal_items:
        pasal_items = [{"pasal": "Dokumen Keseluruhan", "deskripsi": text_snippet[:1200]}]

    _emit("extract", 100, "Ekstraksi selesai", "done")
    return {
        "clean_filename": clean_filename,
        "text_snippet": text_snippet,
        "bilingual_meta": bilingual_meta,
        "doc_ctx": doc_ctx,
        "doc_type": doc_type,
        "pihak_1": pihak_1,
        "pihak_2": pihak_2,
        "sektor": sektor,
        "pokok": pokok,
        "pihak_kita_nama": pihak_kita_nama,
        "peran_kita_clean": peran_kita_clean,
        "tanggal_berakhir": tanggal_berakhir,
        "pasal_items": pasal_items,
    }


def _run_analyze_pass(
    extracted: dict,
    report_id: str | None,
    current_user: dict,
    progress_cb: Callable[[str, int, str, str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    workspace_id: str | None = None,
    playbook_categories: list[str] | None = None,
) -> dict:
    """Run Pass 2 (RAG + verification), Pass 3 (favorability), Pass 3B (gaps), and Pass 4 (summary)."""
    from services.rag_service import get_user_exclusions

    def _emit(stage: str, pct: int, label: str, state: str = "active") -> None:
        if progress_cb:
            progress_cb(stage, pct, label, state)

    def _check_cancel() -> None:
        if cancel_check and cancel_check():
            raise _ComplianceCancelled()

    clean_filename = extracted["clean_filename"]
    text_snippet = extracted["text_snippet"]
    bilingual_meta = extracted["bilingual_meta"]
    doc_ctx = extracted["doc_ctx"]
    doc_type = extracted["doc_type"]
    pihak_1 = extracted["pihak_1"]
    pihak_2 = extracted["pihak_2"]
    sektor = extracted["sektor"]
    pokok = extracted["pokok"]
    pihak_kita_nama = extracted["pihak_kita_nama"]
    peran_kita_clean = extracted["peran_kita_clean"]
    tanggal_berakhir = extracted["tanggal_berakhir"]
    pasal_items = extracted["pasal_items"]

    _check_cancel()
    _emit("analyze", 10, "Menyiapkan analisis regulasi...")
    print(f"[Compliance] Found {len(pasal_items)} clauses. Running analysis...")

    detected_contract_type = doc_ctx.get("archetype") or "GENERAL"
    missing_clauses: list = []

    def _run_pass3b():
        nonlocal detected_contract_type, missing_clauses
        try:
            from services import gap_detector
            is_bilingual_doc = bool(bilingual_meta and bilingual_meta.get("is_bilingual"))
            detected_contract_type, missing_clauses = gap_detector.detect_missing_clauses(
                pasal_items=pasal_items,
                contract_type=detected_contract_type,
                doc_type=doc_type,
                pihak_kita=pihak_kita_nama,
                peran_kita=peran_kita_clean,
                is_bilingual=is_bilingual_doc,
                full_text=text_snippet,
                filename=clean_filename,
            )
            print(f"[Compliance] Gap detector ({detected_contract_type}): {len(missing_clauses)} gap(s) found")
        except Exception as e:
            print(f"[Compliance] Gap detector skipped: {e}")

    gap_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    f3b = gap_pool.submit(_run_pass3b)

    try:
        COSINE_THRESHOLD = float(os.environ.get("COMPLIANCE_COSINE_THRESHOLD", "0.50"))
        uid = str(current_user["id"])
        excluded = get_user_exclusions(current_user["id"])
        rid = report_id if report_id else None

        from services.scraper.category_classifier import classify_contract_categories
        contract_categories = classify_contract_categories(
            f"{doc_type}\n{sektor}\n{pokok}\n{text_snippet[:6000]}"
        )
        print(f"[Compliance] Category routing: {contract_categories}")

        _check_cancel()
        _emit("analyze", 25, "Mengambil referensi regulasi...")

        clauses_to_check = pasal_items[:80]
        from services.embed_service import embed_documents
        clause_queries = [
            f"[{doc_type}] [{sektor}] {(c.get('deskripsi') or '')[:400]}"
            for c in clauses_to_check
        ]
        clause_vecs = embed_documents(clause_queries) if clause_queries else []

        retrieved = _batch_retrieve_clause_contexts(
            clauses_to_check, clause_vecs, doc_type, sektor, COSINE_THRESHOLD,
            uid, excluded, rid, contract_categories=contract_categories,
        )

        from services import custom_rules as _custom_rules
        try:
            _eff_rules = _custom_rules.get_effective_rules(
                workspace_id=workspace_id,
                report_id=rid,
            )
            _eff_rules = _custom_rules.filter_rules_by_categories(_eff_rules, playbook_categories)
            _routed_cats_map = _custom_rules.route_clauses_to_categories(clauses_to_check, _eff_rules) if _eff_rules else {}
        except Exception as _re:
            print(f"[Compliance] Custom rules routing skipped: {_re}")
            _eff_rules = []
            _routed_cats_map = {}

        # Part 1 (Regulatory Compliance) compares clauses strictly against Internal & External Regulations.
        # Part 2 (Legal Playbook Check) runs as a separate dedicated pass below.
        ordered_results: dict[int, dict] = {}
        unregulated_rows: list[dict] = []
        regulated_items: list[tuple[int, dict]] = []
        for idx, ctx in retrieved:
            if ctx is None:
                continue
            ctx["matched_custom_rules"] = []
            ctx["workspace_id"] = workspace_id
            ctx["report_id"] = rid
            if not ctx["relevant_refs"]:
                unreg_row = _unregulated_clause_result(ctx)
                ordered_results[idx] = unreg_row
                unregulated_rows.append(unreg_row)
            else:
                regulated_items.append((idx, ctx))

        playbook_results: list[dict] = []

        def _run_playbook_pass() -> None:
            nonlocal playbook_results
            if not _eff_rules:
                return
            try:
                playbook_results = _custom_rules.evaluate_clauses_against_playbook(
                    clauses_to_check, _eff_rules, _routed_cats_map, doc_type=doc_type
                )
                print(f"[Compliance] Playbook pass evaluated {len(playbook_results)} clause(s)")
            except Exception as _pe:
                print(f"[Compliance] Playbook pass skipped: {_pe}")

        def _run_pass3_sweep() -> None:
            if not unregulated_rows:
                return
            try:
                filled = favorability.sweep(
                    unregulated_rows, doc_type, pihak_kita_nama, peran_kita_clean
                )
                print(f"[Compliance] Position sweep filled {filled} clause(s)")
            except Exception as e:
                print(f"[Compliance] Position sweep skipped: {e}")

        sweep_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        f_sweep = sweep_pool.submit(_run_pass3_sweep)
        f_playbook = sweep_pool.submit(_run_playbook_pass) if _eff_rules else None

        batch_size = max(1, int(os.environ.get("COMPLIANCE_CLAUSE_BATCH_SIZE", "8")))
        verify_workers = max(1, int(os.environ.get("COMPLIANCE_VERIFY_WORKERS", "6")))
        batches = [
            regulated_items[i:i + batch_size]
            for i in range(0, len(regulated_items), batch_size)
        ]

        def _verify_batch_worker(batch: list[tuple[int, dict]]) -> list[tuple[int, dict]]:
            _check_cancel()
            batch_ctxs = [ctx for _, ctx in batch]
            verified = verify_clauses_batch(
                batch_ctxs, doc_type, pihak_1, pihak_2, sektor, pokok,
                pihak_kita_nama, peran_kita_clean,
            )
            return [(idx, res) for (idx, _), res in zip(batch, verified)]

        _check_cancel()
        _emit("analyze", 40, "Memvalidasi pasal terhadap regulasi...")

        try:
            if batches:
                total_batches = len(batches)
                done_batches = 0
                with concurrent.futures.ThreadPoolExecutor(max_workers=verify_workers) as executor:
                    for batch_out in executor.map(_verify_batch_worker, batches):
                        _check_cancel()
                        done_batches += 1
                        pct = 40 + int((done_batches / total_batches) * 40)
                        _emit("analyze", pct, f"Validasi regulasi ({done_batches}/{total_batches})...")
                        for idx, res in batch_out:
                            ordered_results[idx] = res

            _emit("analyze", 85, "Menyelesaikan Playbook & analisis tambahan...")
            f_sweep.result()
            if f_playbook is not None:
                f_playbook.result()
        finally:
            sweep_pool.shutdown(wait=True)

        results = [ordered_results[i] for i in sorted(ordered_results)]

        f3b.result()
    finally:
        gap_pool.shutdown(wait=True)

    _check_cancel()
    _emit("analyze", 95, "Menyusun ringkasan kepatuhan...")

    fatal_count        = sum(1 for r in results if r["status"] == "FATAL")
    beresiko_count     = sum(1 for r in results if r["status"] == "BERESIKO")
    sesuai_count       = sum(1 for r in results if r["status"] == "SESUAI")
    tidak_diatur_count = sum(1 for r in results if r["status"] == "TIDAK DIATUR")
    error_count        = sum(1 for r in results if r["status"] == "ERROR")

    if error_count > 0 and (fatal_count + beresiko_count + sesuai_count) == 0:
        raise HTTPException(
            status_code=503,
            detail="Layanan AI sedang mengalami gangguan koneksi sementara (server LLM tidak merespons). Silakan coba lagi dalam beberapa saat.",
        )

    regulated_count = len(results) - tidak_diatur_count - error_count
    playbook_violated_count = sum(1 for pr in playbook_results if pr.get("status") == "FATAL")
    playbook_compliant_count = sum(1 for pr in playbook_results if pr.get("status") != "FATAL")
    total_scored_checks = regulated_count + len(playbook_results)
    total_passed_checks = sesuai_count + playbook_compliant_count
    is_unverified = total_scored_checks == 0
    skor = round((total_passed_checks / max(total_scored_checks, 1)) * 100) if total_scored_checks > 0 else None

    menguntungkan_count = sum(1 for r in results if r.get("posisi_perusahaan") == "MENGUNTUNGKAN")
    merugikan_count     = sum(1 for r in results if r.get("posisi_perusahaan") == "MERUGIKAN")
    netral_count        = len(results) - menguntungkan_count - merugikan_count
    skor_posisi = round(((menguntungkan_count - merugikan_count) / max(len(results), 1)) * 100)

    summary = {
        "filename": clean_filename,
        "jenis_dokumen": doc_type,
        "pihak_pertama": pihak_1,
        "pihak_kedua": pihak_2,
        "sektor_bisnis": sektor,
        "pokok_perjanjian": pokok,
        "tanggal_berakhir": tanggal_berakhir,
        "total_klausul": len(results),
        "sesuai": sesuai_count,
        "beresiko": beresiko_count,
        "fatal": fatal_count,
        "tidak_diatur": tidak_diatur_count,
        "skor_kepatuhan": skor,
        "unverified": is_unverified,
        "pihak_kita": pihak_kita_nama,
        "peran_kita": peran_kita_clean,
        "klausul_menguntungkan": menguntungkan_count,
        "klausul_merugikan": merugikan_count,
        "klausul_netral": netral_count,
        "skor_posisi": skor_posisi,
        "detected_contract_type": detected_contract_type,
        "missing_clauses_count": len(missing_clauses),
        "playbook_violated": playbook_violated_count,
        "playbook_compliant": playbook_compliant_count,
    }

    score_label = f"{summary['skor_kepatuhan']}%" if summary["skor_kepatuhan"] is not None else "N/A (unverified)"
    print(f"[Compliance] Done. Score: {score_label} | "
          f"SESUAI={sesuai_count} BERESIKO={beresiko_count} FATAL={fatal_count} TIDAK_DIATUR={tidak_diatur_count} | "
          f"playbook: violated={playbook_violated_count} compliant={playbook_compliant_count} | "
          f"posisi: +{menguntungkan_count} / -{merugikan_count} / ={netral_count}")

    out_payload = {
        "report": results,
        "summary": summary,
        "detected_contract_type": detected_contract_type,
        "missing_clauses": missing_clauses,
        "playbook_results": playbook_results,
    }
    if bilingual_meta and bilingual_meta.get("is_bilingual"):
        from services import bilingual_extractor, bilingual_glossary
        segs = bilingual_meta.get("segments", [])
        out_payload["layout_mode"] = bilingual_meta.get("layout_mode", "bilingual_parallel")
        out_payload["column_order"] = bilingual_meta.get("column_order")
        out_payload["governing_language"] = bilingual_meta.get("governing_language", "id")
        out_payload["segments"] = segs
        out_payload["translation_discrepancies"] = bilingual_extractor.find_translation_discrepancies(segs)
        glossary = bilingual_glossary.extract_bilingual_glossary(segs, allow_llm_fallback=True)
        out_payload["bilingual_glossary"] = glossary
        out_payload["terminology_mismatches"] = bilingual_glossary.check_terminology_consistency(segs, glossary)
    _emit("analyze", 100, "Analisis selesai", "done")
    try:
        from services.qa_audit_service import record_qa_audit
        from services.llm_client import LLM_MODEL
        audit_id = record_qa_audit(
            user=current_user,
            flow_type="check_compliance",
            workspace_id=workspace_id,
            report_id=report_id,
            doc_id=summary.get("history_id") or clean_filename,
            question_text=(
                f"Compliance check: {clean_filename} "
                f"(type={detected_contract_type}, pihak_kita={summary.get('pihak_kita', '')})"
            ),
            answer_text=json.dumps(
                {
                    "summary": summary,
                    "detected_contract_type": detected_contract_type,
                    "missing_clauses_count": len(missing_clauses or []),
                    "clauses_count": len(results or []),
                },
                ensure_ascii=False,
            ),
            model_name=LLM_MODEL,
        )
        out_payload["audit_id"] = audit_id
    except Exception as e:
        print(f"[Compliance] QA audit record skipped: {e}")
    return out_payload


def _record_matched_regulations(out_payload: dict, background_tasks: BackgroundTasks | None = None) -> None:
    matched_ids = {
        sr["regulation_id"]
        for clause in out_payload.get("report") or []
        for sr in clause.get("supporting_regulations") or []
        if sr.get("regulation_id") is not None
    }
    if not matched_ids:
        return
    from services.freshness.live_verifier import (
        record_regulation_matches,
        refresh_stale_regulations_background,
    )
    with pg_service.get_conn() as conn:
        stale_ids = record_regulation_matches(conn, matched_ids)
    if stale_ids:
        if background_tasks is not None:
            background_tasks.add_task(refresh_stale_regulations_background, stale_ids)
        else:
            threading.Thread(
                target=refresh_stale_regulations_background,
                args=(stale_ids,),
                daemon=True,
            ).start()


def _execute_compliance_pipeline(
    temp_path: str,
    clean_filename: str,
    use_ocr: str,
    report_id: str | None,
    pihak_kita: str,
    peran_kita: str | None,
    current_user: dict,
    progress_cb: Callable[[str, int, str, str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict:
    """Run the full extraction + analysis pipeline synchronously."""
    extracted = _run_extract_pass(
        temp_path, clean_filename, use_ocr, pihak_kita, peran_kita,
        progress_cb=progress_cb, cancel_check=cancel_check,
    )
    return _run_analyze_pass(
        extracted, report_id, current_user,
        progress_cb=progress_cb, cancel_check=cancel_check,
    )


@router.post("/check-compliance/start")
async def start_check_compliance(
    file: UploadFile = File(...),
    use_ocr: str = Form("false"),
    report_id: str | None = Form(None),
    pihak_kita: str = Form("pertama"),
    peran_kita: str | None = Form(None),
    workspace_id: str | None = Form(None),
    playbook_categories: str | None = Form(None),
    current_user: dict = Depends(auth.require_role("pengguna")),
    _rl: dict = Depends(rate_limit.llm_rate_limit("check_compliance")),
):
    """Accept a contract upload, store it, and return a job_id immediately."""
    from services.metering_service import check_quota_or_raise
    check_quota_or_raise(current_user.get("company_id"), metric="docs_analyzed")
    temp_path, clean_filename = _save_compliance_upload(file)
    job_id = f"cmp-{uuid.uuid4().hex[:12]}"

    parsed_playbook_cats: list[str] | None = None
    if playbook_categories is not None and playbook_categories.strip():
        try:
            loaded = json.loads(playbook_categories)
            if isinstance(loaded, list):
                parsed_playbook_cats = [str(c).strip() for c in loaded if str(c).strip()]
        except Exception:
            parsed_playbook_cats = [c.strip() for c in playbook_categories.split(",") if c.strip()]

    with _COMPLIANCE_JOBS_LOCK:
        _prune_old_compliance_jobs()
        _COMPLIANCE_JOBS[job_id] = {
            "job_id": job_id,
            "user_id": str(current_user["id"]),
            "status": "uploaded",
            "cancelled": False,
            "created_at": time.time(),
            "temp_path": temp_path,
            "clean_filename": clean_filename,
            "use_ocr": use_ocr,
            "report_id": report_id,
            "workspace_id": workspace_id,
            "playbook_categories": parsed_playbook_cats,
            "pihak_kita": pihak_kita,
            "peran_kita": peran_kita,
            "current_user": current_user,
            "extracted": None,
            "stages": {
                "extract": {"progress": 0, "label": "Menunggu ekstraksi...", "status": "idle"},
                "analyze": {"progress": 0, "label": "Menunggu analisis...", "status": "idle"},
            },
            "result": None,
            "error": None,
            "finished_at": None,
        }

    return {"job_id": job_id}


def _make_job_callbacks(job_id: str):
    def _progress_cb(stage: str, pct: int, label: str, state: str) -> None:
        with _COMPLIANCE_JOBS_LOCK:
            job = _COMPLIANCE_JOBS.get(job_id)
            if not job or job["cancelled"]:
                return
            job["stages"][stage] = {"progress": pct, "label": label, "status": state}

    def _cancel_check() -> bool:
        with _COMPLIANCE_JOBS_LOCK:
            job = _COMPLIANCE_JOBS.get(job_id)
            return bool(job and job["cancelled"])

    return _progress_cb, _cancel_check


@router.post("/check-compliance/extract/{job_id}")
async def start_extract_compliance(
    job_id: str,
    current_user: dict = Depends(auth.require_role("pengguna")),
):
    """Start the Extract stage (Pass 0-1) in background for an uploaded job."""
    with _COMPLIANCE_JOBS_LOCK:
        job = _COMPLIANCE_JOBS.get(job_id)
        if not job or job["user_id"] != str(current_user["id"]):
            raise HTTPException(status_code=404, detail="Job tidak ditemukan.")
        if job["cancelled"]:
            return {"job_id": job_id, "status": "cancelled"}
        if job["status"] in ("extracting", "extracted", "analyzing", "completed"):
            return {"job_id": job_id, "status": job["status"]}
        job["status"] = "extracting"
        temp_path = job["temp_path"]
        clean_filename = job["clean_filename"]
        use_ocr = job["use_ocr"]
        pihak_kita = job["pihak_kita"]
        peran_kita = job["peran_kita"]

    _progress_cb, _cancel_check = _make_job_callbacks(job_id)

    def _worker() -> None:
        try:
            from services.llm_client import track_llm_usage
            from services.metering_service import record_usage_event
            with track_llm_usage() as llm_usage:
                extracted = _run_extract_pass(
                    temp_path, clean_filename, use_ocr, pihak_kita, peran_kita,
                    progress_cb=_progress_cb, cancel_check=_cancel_check,
                )
            text_val = (extracted or {}).get("text") or ""
            ocr_pages = text_val.count("--- Halaman ") if (str(use_ocr).lower() == "true" or llm_usage.get("tokens_used", 0) > 0) else 0
            if ocr_pages == 0 and str(use_ocr).lower() == "true" and text_val:
                ocr_pages = 1
            record_usage_event(
                company_id=current_user.get("company_id"),
                user_id=current_user.get("id"),
                event_type="ocr_extract",
                model_name=llm_usage.get("model_name"),
                ocr_pages=ocr_pages,
                input_tokens=llm_usage.get("input_tokens", 0),
                output_tokens=llm_usage.get("output_tokens", 0),
                total_tokens=llm_usage.get("tokens_used", 0),
            )
            with _COMPLIANCE_JOBS_LOCK:
                j = _COMPLIANCE_JOBS.get(job_id)
                if j and not j["cancelled"]:
                    j["extracted"] = extracted
                    j["status"] = "extracted"
        except _ComplianceCancelled:
            with _COMPLIANCE_JOBS_LOCK:
                j = _COMPLIANCE_JOBS.get(job_id)
                if j:
                    j["status"] = "cancelled"
                    j["finished_at"] = time.time()
        except HTTPException as he:
            with _COMPLIANCE_JOBS_LOCK:
                j = _COMPLIANCE_JOBS.get(job_id)
                if j:
                    j["status"] = "failed"
                    j["error"] = he.detail
                    j["finished_at"] = time.time()
        except Exception as e:
            print(f"Compliance extract error: {e}")
            with _COMPLIANCE_JOBS_LOCK:
                j = _COMPLIANCE_JOBS.get(job_id)
                if j:
                    j["status"] = "failed"
                    j["error"] = "Terjadi kesalahan saat mengekstrak dokumen."
                    j["finished_at"] = time.time()
        finally:
            with _COMPLIANCE_JOBS_LOCK:
                j = _COMPLIANCE_JOBS.get(job_id)
                if j:
                    j["temp_path"] = None
            _cleanup_temp_path(temp_path)

    _EXTRACT_POOL.submit(_worker)
    return {"job_id": job_id, "status": "extracting"}


@router.post("/check-compliance/analyze/{job_id}")
async def start_analyze_compliance(
    job_id: str,
    current_user: dict = Depends(auth.require_role("pengguna")),
):
    """Start the Analyze stage (Pass 2-4) in background for an extracted job."""
    with _COMPLIANCE_JOBS_LOCK:
        job = _COMPLIANCE_JOBS.get(job_id)
        if not job or job["user_id"] != str(current_user["id"]):
            raise HTTPException(status_code=404, detail="Job tidak ditemukan.")
        if job["cancelled"]:
            return {"job_id": job_id, "status": "cancelled"}
        if job["status"] in ("analyzing", "completed"):
            return {"job_id": job_id, "status": job["status"]}
        if not job.get("extracted"):
            raise HTTPException(status_code=409, detail="Dokumen belum selesai diekstrak.")
        job["status"] = "analyzing"
        extracted = job["extracted"]
        report_id = job["report_id"]
        job_user = job["current_user"]
        job_workspace_id = job.get("workspace_id")
        job_playbook_categories = job.get("playbook_categories")

    _progress_cb, _cancel_check = _make_job_callbacks(job_id)

    def _worker() -> None:
        try:
            from services.llm_client import track_llm_usage
            from services.metering_service import record_usage_event
            with track_llm_usage() as llm_usage:
                out_payload = _run_analyze_pass(
                    extracted, report_id, job_user,
                    progress_cb=_progress_cb, cancel_check=_cancel_check,
                    workspace_id=job_workspace_id,
                    playbook_categories=job_playbook_categories,
                )
            record_usage_event(
                company_id=(job_user or {}).get("company_id"),
                user_id=(job_user or {}).get("id"),
                event_type="compliance_analyze",
                model_name=llm_usage.get("model_name"),
                docs_count=1,
                input_tokens=llm_usage.get("input_tokens", 0),
                output_tokens=llm_usage.get("output_tokens", 0),
                total_tokens=llm_usage.get("tokens_used", 0),
            )
            try:
                _record_matched_regulations(out_payload)
            except Exception as e:
                print(f"[Compliance] Freshness match record skipped: {e}")

            with _COMPLIANCE_JOBS_LOCK:
                j = _COMPLIANCE_JOBS.get(job_id)
                if j and not j["cancelled"]:
                    j["status"] = "completed"
                    j["result"] = out_payload
                    j["extracted"] = None
                    j["finished_at"] = time.time()
        except _ComplianceCancelled:
            with _COMPLIANCE_JOBS_LOCK:
                j = _COMPLIANCE_JOBS.get(job_id)
                if j:
                    j["status"] = "cancelled"
                    j["finished_at"] = time.time()
        except HTTPException as he:
            with _COMPLIANCE_JOBS_LOCK:
                j = _COMPLIANCE_JOBS.get(job_id)
                if j:
                    j["status"] = "failed"
                    j["error"] = he.detail
                    j["finished_at"] = time.time()
        except Exception as e:
            print(f"Compliance analyze error: {e}")
            with _COMPLIANCE_JOBS_LOCK:
                j = _COMPLIANCE_JOBS.get(job_id)
                if j:
                    j["status"] = "failed"
                    j["error"] = "Terjadi kesalahan internal saat menganalisis dokumen."
                    j["finished_at"] = time.time()

    _ANALYZE_POOL.submit(_worker)
    return {"job_id": job_id, "status": "analyzing"}


@router.get("/check-compliance/status/{job_id}")
async def get_check_compliance_status(
    job_id: str,
    current_user: dict = Depends(auth.require_role("pengguna")),
):
    """Return live per-stage progress and final payload for a compliance job."""
    with _COMPLIANCE_JOBS_LOCK:
        job = _COMPLIANCE_JOBS.get(job_id)
        if not job or job["user_id"] != str(current_user["id"]):
            raise HTTPException(status_code=404, detail="Job tidak ditemukan.")
        return {
            "job_id": job["job_id"],
            "status": job["status"],
            "stages": {k: dict(v) for k, v in job["stages"].items()},
            "result": job["result"],
            "error": job["error"],
        }


@router.post("/check-compliance/cancel/{job_id}")
async def cancel_check_compliance(
    job_id: str,
    current_user: dict = Depends(auth.require_role("pengguna")),
):
    """Mark an in-flight compliance job as cancelled."""
    temp_to_clean = None
    with _COMPLIANCE_JOBS_LOCK:
        job = _COMPLIANCE_JOBS.get(job_id)
        if not job or job["user_id"] != str(current_user["id"]):
            raise HTTPException(status_code=404, detail="Job tidak ditemukan.")
        job["cancelled"] = True
        if job["status"] == "uploaded":
            temp_to_clean = job.get("temp_path")
            job["temp_path"] = None
        if job["status"] in ("uploaded", "extracting", "extracted", "analyzing"):
            job["status"] = "cancelled"
            job["finished_at"] = time.time()
        status = job["status"]
    _cleanup_temp_path(temp_to_clean)
    return {"job_id": job_id, "status": status}


@router.post("/check-compliance")
async def check_compliance(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    use_ocr: str = Form("false"),
    report_id: str | None = Form(None),   # B3: current workspace; None => no narrowing
    pihak_kita: str = Form("pertama"),    # "pertama" | "kedua" â€” whose side we score
    peran_kita: str | None = Form(None),  # Penyedia | Pelanggan | Pemberi Kerja | Penerima Kerja
    current_user: dict = Depends(auth.require_role("pengguna")),
    _rl: dict = Depends(rate_limit.llm_rate_limit("check_compliance")),
):
    """
    Accepts a document upload (PDF, DOCX, XLSX, PPTX, JPG, PNG, TXT), extracts text,
    and uses a multi-step LLM pipeline to cross-check clauses against the OJK repository.
    """
    from services.metering_service import check_quota_or_raise, record_usage_event
    from services.llm_client import track_llm_usage
    check_quota_or_raise(current_user.get("company_id"), metric="docs_analyzed")
    temp_path, clean_filename = _save_compliance_upload(file)
    try:
        with track_llm_usage() as llm_usage:
            out_payload = await run_in_threadpool(
                _execute_compliance_pipeline,
                temp_path, clean_filename, use_ocr, report_id,
                pihak_kita, peran_kita, current_user,
            )
        record_usage_event(
            company_id=current_user.get("company_id"),
            user_id=current_user.get("id"),
            event_type="compliance_analyze",
            model_name=llm_usage.get("model_name"),
            docs_count=1,
            input_tokens=llm_usage.get("input_tokens", 0),
            output_tokens=llm_usage.get("output_tokens", 0),
            total_tokens=llm_usage.get("tokens_used", 0),
        )
        _record_matched_regulations(out_payload, background_tasks)
        return out_payload
    except HTTPException:
        raise
    except Exception as e:
        print(f"Compliance checker unexpected error: {e}")
        raise HTTPException(status_code=500, detail="Terjadi kesalahan internal saat memproses dokumen.")
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except Exception:
                pass

