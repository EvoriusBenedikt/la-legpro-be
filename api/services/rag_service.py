"""RAG core: pgvector retrieval, cross-encoder reranking, hybrid retrieval,
and the document text-extraction / understanding pipeline.

Moved from api/main.py during the Phase 2 refactor. LLM calls go through
services.llm_client. Migration M3 (cutover): dense retrieval targets the PG
`chunks` table (pgvector HNSW, cosine) instead of the ChromaDB
'ojk_regulations' collection, and the sparse half uses PG full-text search
on chunks.content_tsv instead of SQLite FTS5 chunks_fts.
"""
import os
import re
import json
import threading
from typing import List
from datetime import datetime
import auth
from services import pg_service
from services import grant_policy
from services import rbac_policy
from services.embed_service import embed_query
from services.llm_client import call_llm, call_llm_vision, vlm_extract_page_image, VLM_PAGE_PROMPT, extract_json

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Migration M3: get_chroma_collection() removed -- the vector store is the
# PG `chunks` table now. Former callers (repository.py, knowledge_graph.py,
# and retrieve_contexts below) query PG directly via services.pg_service.

_cross_encoder = None
_reranker_lock = threading.Lock()

# Guardrail (2026-09-29 RAG audit): chunk rows are not size-bounded -- the
# corpus contains a single 8.8 MB "chunk" (doc 653) and ~140 chunks >25k
# chars. Uncapped text reaching retrieval output would be fed verbatim to the
# cross-encoder tokenizer, the LLM prompt (chat.py concatenates every source
# text) and the FE snippet field. Contexts are grounding passages, not whole
# documents, so they are capped at the single point where the hybrid path
# builds source text. The CAG early-return has its own documented 25k
# whole-document budget and is intentionally left alone.
MAX_CONTEXT_CHARS = 6000


def _cap_context_text(text):
    """Truncate oversized chunk text used as LLM/reranker/UI context."""
    if text and len(text) > MAX_CONTEXT_CHARS:
        return text[:MAX_CONTEXT_CHARS] + " [â€¦]"
    return text


# â”€â”€ B2 reference-base exclusion set â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# Per-user DESELECTED sources (migration 015). Purely subtractive: a ref in the
# set only removes a candidate from retrieval, never adds or surfaces one, so an
# empty set reproduces current behavior byte-for-byte.
def get_user_exclusions(user_id) -> set:
    try:
        return {r["source_ref"] for r in pg_service.query(
            "SELECT source_ref FROM rag_source_exclusions WHERE user_id = %s",
            (str(user_id),))}
    except Exception as e:
        print(f"Error fetching rag exclusions: {e}")
        return set()   # fail-open: subtractive-only, so this can only fail to
                       # exclude a deselected source, never leak an unauthorized one.


def chunk_source_ref(doc_id, chunk_id) -> str | None:
    """Map a chunks row to its exclusion source_ref, or None (never excluded).

    Public law: 'reg:<doc_id>' (doc_id is already regulations.id::text).
    Internal upload: 'internal:<upload_id>' from the internal_<upload_id>_<i>
    chunk-id shape in internal_docs.py â€” split('_')[1] MUST match the
    /rag-sources/list split_part(id,'_',2) derivation. The startswith guard
    makes the split index-safe (an internal_ id always contains a '_').
    """
    if doc_id:
        return f"reg:{doc_id}"
    if chunk_id and chunk_id.startswith("internal_"):
        return f"internal:{chunk_id.split('_')[1]}"
    return None


_PAGE_MARKER_RE = re.compile(r"---\s*Halaman\s+(\d+)\s*---")


def extract_page_range(text: str, running_page: int | None = None) -> tuple[int | None, int | None, int | None]:
    """Infer (page_start, page_end, next_running_page) from '--- Halaman N ---' markers."""
    pages = [int(m.group(1)) for m in _PAGE_MARKER_RE.finditer(text or "")]
    if pages:
        return min(pages), max(pages), pages[-1]
    if running_page is not None:
        return running_page, running_page, running_page
    return None, None, None


def get_reranker():
    # Double-checked locking (2026-09-29 RAG audit): the startup warm thread
    # and a concurrent first query must not load the model twice.
    global _cross_encoder
    if _cross_encoder is None:
        with _reranker_lock:
            if _cross_encoder is None:
                import os
                if os.environ.get("RERANKER_ENABLED", "false").strip().lower() not in ("1", "true", "yes"):
                    raise RuntimeError("Reranker disabled (RERANKER_ENABLED is not true)")
                from sentence_transformers import CrossEncoder
                model_name = os.environ.get("RERANKER_MODEL_NAME", "cross-encoder/ms-marco-MiniLM-L-6-v2")
                local_only = os.environ.get("RERANKER_LOCAL_ONLY", "true").strip().lower() not in ("0", "false", "no")
                print(f"Initializing CrossEncoder reranker: {model_name} (local_only={local_only})")
                _cross_encoder = CrossEncoder(model_name, max_length=512, local_files_only=local_only)
    return _cross_encoder

def _normalize_clause_label(raw_label: str) -> str:
    cleaned = raw_label.strip()

    # If first_line has a clean title with separator like "Lampiran 1: Service Level Agreement" or "Pasal 1: Definisi"
    if any(sep in cleaned for sep in [":", " - ", " â€“ "]) and len(cleaned) <= 80:
        return cleaned

    # Normalize OCR-corrupted Pasal numbers: e.g. 2I -> 21, T3 -> 13, IO -> 10, PASAI,6 -> Pasal 6
    m = re.match(r'^(?:pasal|pasa[il1]|article)[,\s]+([0-9a-z]+)', cleaned, re.I)
    if m:
        num = m.group(1).upper()
        if re.match(r'^[IVXLCDM]+$', num):
            return f"Pasal {num}"
        num_clean = (
            num.replace('O', '0')
               .replace('I', '1')
               .replace('L', '1')
               .replace('T', '1')
               .replace('S', '5')
               .replace('B', '8')
        )
        if num_clean.isdigit():
            return f"Pasal {num_clean}"
        return f"Pasal {num}"

    # Normalize OCR-corrupted Lampiran headers: e.g. I.AM?IRAN I -> Lampiran I, I/TMPIRAN tr -> Lampiran II
    m_lamp = re.match(
        r'^(?:lampiran|l[a\.\/\?]+m[p\?]+iran|i[\.\/]?[a\.\/\?]*t?m[p\?]+iran|annex|appendix)(?:\s+([0-9a-z]+))?',
        cleaned,
        re.I
    )
    if m_lamp:
        suffix = (m_lamp.group(1) or "").upper()
        if suffix in ["TR"]:
            suffix = "II"
        if suffix:
            return f"Lampiran {suffix}"
        return "Lampiran"

    # Procedural flowchart / problem reporting
    if re.search(r'problem\s+reportin[gq]|prosedur|procedure', cleaned, re.I):
        return "Prosedur: Pelaporan & Eskalasi"

    # Tables & Matrices
    if re.match(r'^tabel\b', cleaned, re.I):
        return cleaned[:50].strip().title()
    if re.match(r'^matri[kx]s?\b', cleaned, re.I):
        return cleaned[:50].strip().title()
    if re.search(r'service\s+(?:level|lrvel|ievel)\s+agreement', cleaned, re.I):
        return "Lampiran: Service Level Agreement (SLA)"
    if re.match(r'^(?:formulir|form)\b', cleaned, re.I):
        return cleaned[:50].strip().title()

    return cleaned[:60].strip().title()


_PROSE_WORDS_RE = re.compile(
    r'\b(?:yang\s+ditandatangani|sebagaimana|merupakan|adalah|tersebut|dimaksud|berdasarkan|apabila|dalam\s+hal|ayat\s*\(\d+\)|ayat\s+\d+|tidak\s+terpisahkan|kitab\s+undang|kuh\s*perdata|kuhper|kuhp|yang\s+menyatakan|undang[-\s]?undang\s+nomor|uu\s+no\.?|pp\s+no\.?|pojk|seojk|permen)\b',
    re.I
)
_PREV_PREPOSITION_RE = re.compile(
    r'\b(?:dalam|pada|pads|sesuai|menurut|berdasarkan|antara|dengan|dari|terhadap|lihat|sebagaimana|oleh)\s*$',
    re.I
)


def _is_valid_pasal_num(tok: str) -> bool:
    if not tok or len(tok) > 4:
        return False
    m_num = re.match(r'^(\d+)[A-Za-z]?$', tok)
    if m_num:
        return 1 <= int(m_num.group(1)) <= 250
    if re.match(r'^[IVXLCDM]+$', tok, re.I):
        return True
    if len(tok) <= 3 and all(c in '0123456789OIlLTSB' for c in tok.upper()):
        return True
    return False


def extract_pasal_items(text: str, max_items: int = 80, max_chars_per_pasal: int = 4000) -> List[dict]:
    """
    Primary: regex-based Pasal & Lampiran extractor (fast, zero API cost).
    Extracts Pasal, Lampiran, Ketentuan Tambahan/Penutup, Tables, Matrices, and Procedures.
    Handles scanned OCR character substitutions robustly across all document pages while
    preventing mid-sentence splits on inline clause/annex references.
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = re.sub(r'[ \t]+\n', '\n', normalized)
    normalized = re.sub(r'\n{3,}', '\n\n', normalized)

    _SEG_PREFIX_RE = re.compile(r'^\[seg_\d+\][ \t]*')

    SECTION_START_RE = re.compile(
        r'(?im)^[ \t]*(?:\[seg_\d+\][ \t]*)?(?:'
        r'(?:pasal|pasa[il1]|article)[,\s]+([0-9a-z]{1,4})\b|'
        r'(?:lampiran|l[a\.\/\?]+m[p\?]+iran|i[\.\/]?[a\.\/\?]*t?m[p\?]+iran|annex|appendix)(?:[ \t]+([0-9a-z]{1,4}))?\b|'
        r'(ketentuan[ \t]+(?:tambahan|penutup|lain[-\s]?lain|peralihan))\b|'
        r'(tabel[ \t]+[^\n]{3,50})|'
        r'(matri[kx]s?[\!\s]+[^\n]{3,50})|'
        r'((?:production[ \t]+)?problem[ \t]+reportin[gq][^\n]{0,50})|'
        r'((?:service|s[ce]nice)[ \t]+(?:level|lrvel|ievel)[ \t]+agreement[^\n]{0,50})|'
        r'(formulir[ \t]+[^\n]{3,50})|'
        r'(addendum|adendum(?:[ \t]+(?:\d+|[ivxlcdm]+|[a-z]))?)\b|'
        r'(skedul|schedule(?:[ \t]+(?:\d+|[ivxlcdm]+|[a-z]))?)\b'
        r')'
    )

    raw_matches = list(SECTION_START_RE.finditer(normalized))
    matches = []
    for m in raw_matches:
        line_start = normalized.rfind('\n', 0, m.start()) + 1
        line_end = normalized.find('\n', m.start())
        if line_end == -1:
            line_end = len(normalized)
        full_line = normalized[line_start:line_end].strip()
        line_body = _SEG_PREFIX_RE.sub('', full_line)
        matched_body = _SEG_PREFIX_RE.sub('', m.group(0).strip())

        if len(line_body) > 95:
            continue
        if _PROSE_WORDS_RE.search(line_body):
            continue

        prev_text = normalized[max(0, line_start - 45):line_start].strip()
        if prev_text and _PREV_PREPOSITION_RE.search(prev_text):
            continue

        pasal_tok = m.group(1)
        lamp_tok = m.group(2)

        if pasal_tok is not None:
            if not _is_valid_pasal_num(pasal_tok):
                continue
            after_pasal = full_line[m.end() - line_start:].strip()
            if after_pasal and not after_pasal.startswith((':', '-', 'â€“', '.')):
                alpha_after = [c for c in after_pasal if c.isalpha()]
                upper_ratio = sum(1 for c in alpha_after if c.isupper()) / max(len(alpha_after), 1)
                if upper_ratio < 0.6:
                    continue
        elif matched_body.lower().startswith(('lampiran', 'l.', 'l/', 'i.', 'i/', 'annex', 'appendix')):
            if lamp_tok is not None and not (_is_valid_pasal_num(lamp_tok) or lamp_tok.upper() in ('TR', 'A', 'B', 'C')):
                continue
            after_lamp = full_line[m.end() - line_start:].strip()
            if after_lamp and not after_lamp.startswith((':', '-', 'â€“', '.')):
                alpha_line = [c for c in line_body if c.isalpha()]
                upper_ratio = sum(1 for c in alpha_line if c.isupper()) / max(len(alpha_line), 1)
                if upper_ratio < 0.65:
                    continue

        matches.append(m)

    if not matches:
        SECTION_FALLBACK_RE = re.compile(
            r'(?i)\b(?:'
            r'(?:pasal|pasa[il1]|article)[,\s]+(\d+|[ivxlcdm]+)\b|'
            r'(?:lampiran|annex|appendix)(?:\s+(\d+|[ivxlcdm]+))?\b'
            r')'
        )
        for fb_m in SECTION_FALLBACK_RE.finditer(normalized):
            if fb_m.group(1) and not _is_valid_pasal_num(fb_m.group(1)):
                continue
            prev_ctx = normalized[max(0, fb_m.start() - 45):fb_m.start()].strip()
            if prev_ctx and _PREV_PREPOSITION_RE.search(prev_ctx):
                continue
            ls = normalized.rfind('\n', 0, fb_m.start()) + 1
            le = normalized.find('\n', fb_m.start())
            if le == -1:
                le = len(normalized)
            fb_line = normalized[ls:le].strip()
            if _PROSE_WORDS_RE.search(fb_line):
                continue
            matches.append(fb_m)

    if len(matches) < 2:
        UPPER_HEADING_RE = re.compile(
            r'(?m)^[ \t]*(?:\[seg_\d+\][ \t]*)?(?:'
            r'(?:BAGIAN|BAB)\s+(?:[IVXLCDM]+|\d+)\b[^\n]{0,65}|'
            r'(?:[A-Z0-9]{1,3}[\.\)]\s+)?(?:'
            r'RINGKASAN\s+EKSEKUTIF|IDENTITAS\s+PARA\s+PIHAK|PARA\s+PIHAK|'
            r'RUANG\s+LINGKUP|LINGKUP\s+PEKERJAAN|OBJEK\s+KERJA\s+SAMA|'
            r'SPESIFIKASI\s+(?:ARMADA|TEKNIS|LAYANAN)|ALOKASI\s+ANGGARAN|'
            r'NILAI\s+(?:KONTRAK|PERJANJIAN|PEKERJAAN)|STRUKTUR\s+(?:BIAYA|PEMBIAYAAN)|'
            r'METODE\s+PEMBAYARAN|TATA\s+CARA\s+PEMBAYARAN|HAK\s+DAN\s+KEWAJIBAN|'
            r'JANGKA\s+WAKTU|MASA\s+BERLAKU|TINGKAT\s+LAYANAN|KOMITMEN\s+LEVEL\s+LAYANAN|'
            r'SANKSI\s+DAN\s+DENDA|DENDA\s+KETERLAMBATAN|KERAHASIAAN|'
            r'KEADAAN\s+KAHAR|FORCE\s+MAJEURE|KEKAYAAN\s+INTELEKTUAL|'
            r'KETENTUAN\s+(?:HUKUM|LAIN|PENUTUP)|PENYELESAIAN\s+SENGKETA|'
            r'PENGAKHIRAN\s+PERJANJIAN|HASIL\s+INSPEKSI|REKOMENDASI\s+TINDAK\s+LANJUT'
            r')[^\n]{0,65}'
            r')[ \t]*$'
        )
        upper_matches = [
            m for m in UPPER_HEADING_RE.finditer(normalized)
            if len(_SEG_PREFIX_RE.sub('', m.group(0).strip())) <= 90 and not _PROSE_WORDS_RE.search(m.group(0))
        ]
        if len(upper_matches) >= 2:
            matches = upper_matches

    pasal_items = []
    seen_labels = set()
    for idx, match in enumerate(matches):
        raw_matched = _SEG_PREFIX_RE.sub('', match.group(0).strip())
        lines = [l.strip() for l in normalized[match.start():match.start() + 140].splitlines() if l.strip()]
        first_line = _SEG_PREFIX_RE.sub('', lines[0]) if lines else raw_matched
        clean_heading = first_line if len(first_line) <= 85 else raw_matched
        pasal_label = _normalize_clause_label(clean_heading)

        if pasal_label in seen_labels and "form" in pasal_label.lower():
            continue

        start_idx = match.start()
        end_idx = matches[idx + 1].start() if idx + 1 < len(matches) else len(normalized)
        section_text = normalized[start_idx:end_idx].strip()
        if len(section_text) >= 15:
            seen_labels.add(pasal_label)
            pasal_items.append({
                "pasal": pasal_label,
                "deskripsi": section_text[:max_chars_per_pasal]
            })
        if len(pasal_items) >= max_items:
            break

    return pasal_items


def llm_extract_pasal_items(full_text: str, max_items: int = 80) -> List[dict]:
    """
    Fallback LLM-based clause extractor for documents where regex fails
    (bilingual contracts, non-standard headings, Article X format, etc.).
    """
    snippet = full_text[:40000]
    prompt = (
        "Dokumen hukum berikut adalah perjanjian/kontrak atau lampiran. "
        "Ekstrak SETIAP klausul, pasal, atau bagian sebagai daftar JSON. "
        "PENTING: Salin teks lengkap setiap klausul/bagian secara utuh sesuai aslinya tanpa dipotong atau diringkas. "
        "Format: [{\"pasal\": \"Pasal 1\" (atau judul bagian), \"deskripsi\": \"teks lengkap klausul/bagian secara utuh...\"}]. "
        "Jika tidak ada heading Pasal, gunakan judul bagian atau nomor urut klausul. "
        "Kembalikan HANYA JSON array, tanpa teks lain.\n\n"
        f"DOKUMEN:\n{snippet}"
    )
    try:
        raw = call_llm([{"role": "user", "content": prompt}], temperature=0.0, timeout=60)
        items = extract_json(raw)
        if isinstance(items, list):
            return [{"pasal": str(i.get("pasal", f"Klausul {n+1}")),
                     "deskripsi": str(i.get("deskripsi", ""))[:4000]}
                    for n, i in enumerate(items[:max_items])
                    if i.get("deskripsi")]
    except Exception as e:
        print(f"[LLM Pasal Extractor] Failed: {e}")
    return []


def _regex_extract_date_duration(text: str) -> dict:
    """
    Regex + keyword fallback to extract document creation date and duration
    when the LLM misses them. Handles common Indonesian legal phrasings.
    """
    import re as _re
    result = {"tanggal_pembuatan": None, "durasi_perjanjian_bulan": None}

    # â”€â”€ 1. Written-number month map â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
    BULAN_MAP = {
        "januari": 1, "februari": 2, "maret": 3, "april": 4,
        "mei": 5, "juni": 6, "juli": 7, "agustus": 8,
        "september": 9, "oktober": 10, "november": 11, "desember": 12,
    }
    ANGKA_MAP = {
        "satu": 1, "dua": 2, "tiga": 3, "empat": 4, "lima": 5,
        "enam": 6, "tujuh": 7, "delapan": 8, "sembilan": 9, "sepuluh": 10,
        "sebelas": 11, "dua belas": 12, "dua puluh empat": 24,
        "tiga puluh enam": 36, "empat puluh delapan": 48, "enam puluh": 60,
    }

    lowered = text.lower()

    # â”€â”€ 2. Creation date: "hari ini [weekday] tanggal [X] [bulan] [tahun]" â”€â”€
    # Handles both digit and written day
    date_patterns = [
        # "tanggal delapan belas bulan februari tahun dua ribu dua puluh satu"
        r"tanggal\s+([\w\s]+?)\s+bulan\s+(januari|februari|maret|april|mei|juni|juli|agustus|september|oktober|november|desember)\s+tahun\s+([\w\s]+)",
        # "tanggal 18 februari 2021"
        r"tanggal\s+(\d{1,2})\s+(januari|februari|maret|april|mei|juni|juli|agustus|september|oktober|november|desember)\s+(\d{4})",
        # "dibuat di ... pada tanggal 18-02-2021"
        r"(?:dibuat|ditandatangani|berlaku)\s+(?:pada\s+)?tanggal\s+(\d{1,2})[/\-\.](\d{1,2})[/\-\.](\d{4})",
        # "Jakarta, 18 Februari 2021"
        r"(?:jakarta|bandung|surabaya|medan|makassar|semarang|depok|bogor|bekasi|tangerang)[,\s]+(\d{1,2})\s+(januari|februari|maret|april|mei|juni|juli|agustus|september|oktober|november|desember)\s+(\d{4})",
    ]

    WRITTEN_NUMS_DAY = {
        "satu": 1, "dua": 2, "tiga": 3, "empat": 4, "lima": 5,
        "enam": 6, "tujuh": 7, "delapan": 8, "sembilan": 9, "sepuluh": 10,
        "sebelas": 11, "dua belas": 12, "tiga belas": 13, "empat belas": 14,
        "lima belas": 15, "enam belas": 16, "tujuh belas": 17, "delapan belas": 18,
        "sembilan belas": 19, "dua puluh": 20, "dua puluh satu": 21,
        "dua puluh dua": 22, "dua puluh tiga": 23, "dua puluh empat": 24,
        "dua puluh lima": 25, "dua puluh enam": 26, "dua puluh tujuh": 27,
        "dua puluh delapan": 28, "dua puluh sembilan": 29, "tiga puluh": 30,
        "tiga puluh satu": 31,
    }
    WRITTEN_YEARS = {
        "dua ribu dua puluh": 2020, "dua ribu dua puluh satu": 2021,
        "dua ribu dua puluh dua": 2022, "dua ribu dua puluh tiga": 2023,
        "dua ribu dua puluh empat": 2024, "dua ribu dua puluh lima": 2025,
        "dua ribu dua puluh enam": 2026, "dua ribu sembilan belas": 2019,
        "dua ribu delapan belas": 2018, "dua ribu tujuh belas": 2017,
    }

    for pat in date_patterns:
        m = _re.search(pat, lowered)
        if m:
            groups = m.groups()
            try:
                if len(groups) == 3:
                    g0, g1, g2 = [g.strip() for g in groups]
                    # Resolve day
                    day = int(g0) if g0.isdigit() else WRITTEN_NUMS_DAY.get(g0, None)
                    # Resolve month
                    month_str = g1.lower()
                    month = BULAN_MAP.get(month_str, None)
                    if month is None and g1.isdigit():
                        month = int(g1)
                    # Resolve year
                    year = int(g2) if g2.isdigit() else WRITTEN_YEARS.get(g2.strip(), None)
                    if day and month and year and 2000 <= year <= 2035:
                        from datetime import date
                        result["tanggal_pembuatan"] = date(year, month, day).strftime("%Y-%m-%d")
                        break
            except Exception:
                continue

    # â”€â”€ 3. Duration: look inside JANGKA WAKTU section first, then globally â”€â”€
    # First, try to extract just the text of the "Jangka Waktu" clause/section
    jw_section = ""
    jw_match = _re.search(
        r'(?:pasal\s*\d+\s*)?jangka\s+waktu[\w\s]*?\n(.{0,800})',
        lowered, _re.DOTALL
    )
    if jw_match:
        jw_section = jw_match.group(0)

    search_texts = [jw_section, lowered] if jw_section else [lowered]

    dur_patterns = [
        # "minimal selama 3 (tiga) tahun"  â† from your PKS example
        r"(?:minimal|paling\s+sedikit)?\s*selama\s+(\d+)\s*(?:\([\w\s]+\))?\s*(tahun|bulan)",
        # "adalah minimal selama 3 (tiga) tahun"
        r"adalah\s+(?:minimal\s+)?selama\s+(\d+)\s*(?:\([\w\s]+\))?\s*(tahun|bulan)",
        # "berlaku selama 2 (dua) tahun"
        r"(?:berlaku|berlangsung)\s+selama\s+(\d+)\s*(?:\([\w\s]+\))?\s*(tahun|bulan)",
        # "jangka waktu ... adalah/selama 12 (dua belas) bulan"
        r"jangka\s+waktu\s+[\w\s]{0,40}?(?:adalah|selama|yaitu|:)?\s*(\d+)\s*(?:\([\w\s]+\))?\s*(tahun|bulan)",
        # "selama dua tahun" (written number)
        r"selama\s+(satu|dua|tiga|empat|lima|enam|tujuh|delapan|sembilan|sepuluh|sebelas|dua belas|dua puluh empat|tiga puluh enam)\s*(tahun|bulan)",
        # "masa berlaku ... 1 (satu) tahun"
        r"masa\s+berlaku\s+[\w\s,]{0,60}?(\d+)\s*(?:\([\w\s]+\))?\s*(tahun|bulan)",
        # "perjanjian ini berlangsung selama 24 bulan"
        r"perjanjian\s+ini\s+(?:akan\s+)?berlangsung\s+selama\s+(\d+)\s*(?:\([\w\s]+\))?\s*(tahun|bulan)",
    ]

    for search_text in search_texts:
        if result["durasi_perjanjian_bulan"]:
            break
        for pat in dur_patterns:
            m = _re.search(pat, search_text)
            if m:
                val_str, unit = m.group(1).strip(), m.group(2).strip()
                try:
                    val = int(val_str) if val_str.isdigit() else ANGKA_MAP.get(val_str, None)
                    if val:
                        result["durasi_perjanjian_bulan"] = val * 12 if unit == "tahun" else val
                        break
                except Exception:
                    continue

    return result


def extract_document_metadata_combined(text: str) -> tuple[dict, str | None, int | None, str | None]:
    """Combined Pass 0A/0B/0C/0D in a single LLM call + deterministic regex fallbacks.

    Returns ``(doc_ctx, tanggal_pembuatan, durasi_bulan, explicit_end_date)``.
    Replaces 3-4 separate Pass 0 LLM round-trips with one compact prompt over the
    preamble, JANGKA WAKTU section (if present), and signature block.
    """
    preamble = text[:4500]
    sig_block = text[-1500:] if len(text) > 4500 else ""

    jw_pattern = re.compile(
        r'(?:pasal\s*\d+\s*[\n\r]+)?'
        r'jangka\s+waktu[\w\s]*?[\n\r]'
        r'(.{100,1500}?)'
        r'(?=pasal\s*\d+|\Z)',
        re.IGNORECASE | re.DOTALL,
    )
    jw_match = jw_pattern.search(text)
    jw_section = jw_match.group(0)[:1500] if jw_match else ""

    parts = [f"BAGIAN AWAL DOKUMEN:\n{preamble}"]
    if jw_section:
        parts.append(f"BAGIAN JANGKA WAKTU:\n{jw_section}")
    if sig_block:
        parts.append(f"BAGIAN AKHIR / TANDA TANGAN:\n{sig_block}")
    combined_snippet = "\n\n---\n\n".join(parts)

    prompt = (
        "Baca cuplikan dokumen hukum Indonesia berikut dan ekstrak metadata kontrak. "
        "Konversi semua tanggal ke format YYYY-MM-DD (angka boleh berupa kata, mis. "
        "'delapan belas februari dua ribu dua puluh satu' = '2021-02-18') dan konversi "
        "durasi ke BULAN integer (1 tahun = 12, 2 tahun = 24, dst.).\n"
        "Kembalikan HANYA JSON tanpa teks tambahan:\n"
        '{\n'
        '  "jenis_dokumen": "PKS / NDA / Perjanjian Kerja / Kontrak Layanan / dll",\n'
        '  "archetype": "PKS" | "NDA" | "DSA" | "MSA" | "EMPLOYMENT" | "PROCUREMENT" | "LEASE" | "GENERAL",\n'
        '  "pihak_pertama": "nama lengkap perusahaan/entitas pihak pertama",\n'
        '  "pihak_kedua": "nama lengkap perusahaan/entitas pihak kedua",\n'
        '  "peran_pihak_pertama": "peran pihak pertama (Penyedia / Pelanggan / Pemberi Kerja / Penerima Kerja / Pengungkap / Mitra, atau null)",\n'
        '  "peran_pihak_kedua": "peran pihak kedua (Penyedia / Pelanggan / Pemberi Kerja / Penerima Kerja / Penerima / Mitra, atau null)",\n'
        '  "sektor_bisnis": "teknologi / keuangan / ketenagakerjaan / perbankan / dll",\n'
        '  "pokok_perjanjian": "deskripsi singkat isi perjanjian dalam 1 kalimat",\n'
        '  "tanggal_pembuatan": "YYYY-MM-DD atau null",\n'
        '  "durasi_bulan": 12,\n'
        '  "tanggal_berakhir": "YYYY-MM-DD atau null (jika tanggal berakhir disebut eksplisit)"\n'
        '}\n\n'
        f"{combined_snippet}"
    )

    doc_ctx = {
        "jenis_dokumen": "Kontrak",
        "archetype": "GENERAL",
        "pihak_pertama": "Pihak Pertama",
        "pihak_kedua": "Pihak Kedua",
        "sektor_bisnis": "umum",
        "pokok_perjanjian": "tidak teridentifikasi",
    }
    tanggal_pembuatan: str | None = None
    durasi_bulan: int | None = None
    explicit_end_date: str | None = None

    try:
        raw = call_llm(
            [{"role": "user", "content": prompt}],
            temperature=0.0,
            timeout=35,
            max_attempts=2,
        )
        parsed = extract_json(raw)
        if isinstance(parsed, dict):
            for k in doc_ctx:
                if parsed.get(k):
                    doc_ctx[k] = parsed[k]

            raw_start = parsed.get("tanggal_pembuatan")
            if raw_start and isinstance(raw_start, str):
                try:
                    datetime.strptime(raw_start.strip(), "%Y-%m-%d")
                    tanggal_pembuatan = raw_start.strip()
                except ValueError:
                    pass

            raw_dur = parsed.get("durasi_bulan")
            if raw_dur is not None and isinstance(raw_dur, (int, float)) and 1 <= int(raw_dur) <= 600:
                durasi_bulan = int(raw_dur)

            raw_end = parsed.get("tanggal_berakhir")
            if raw_end and isinstance(raw_end, str):
                try:
                    datetime.strptime(raw_end.strip(), "%Y-%m-%d")
                    explicit_end_date = raw_end.strip()
                except ValueError:
                    pass
            print(f"[DocContext] Combined metadata: {doc_ctx} | start={tanggal_pembuatan} dur={durasi_bulan} end={explicit_end_date}")
    except Exception as e:
        print(f"[DocContext] Combined metadata LLM failed: {e}")

    # Deterministic regex fallbacks (zero latency) for any missing date/duration
    if not tanggal_pembuatan or not durasi_bulan:
        regex_src = (jw_section + "\n" if jw_section else "") + preamble + "\n" + sig_block
        regex_res = _regex_extract_date_duration(regex_src[:30000])
        if not tanggal_pembuatan and regex_res.get("tanggal_pembuatan"):
            tanggal_pembuatan = regex_res["tanggal_pembuatan"]
        if not durasi_bulan and regex_res.get("durasi_perjanjian_bulan"):
            durasi_bulan = regex_res["durasi_perjanjian_bulan"]

    if not explicit_end_date:
        lowered = (jw_section or text[:20000]).lower()
        end_date_patterns = [
            r"(?:sampai\s+dengan|berakhir\s+pada)(?:\s+tanggal)?\s+(\d{1,2})\s+(januari|februari|maret|april|mei|juni|juli|agustus|september|oktober|november|desember)\s+(\d{4})",
            r"(?:sampai\s+dengan|berakhir\s+pada)(?:\s+tanggal)?\s+(\d{1,2})[/\-\.](\d{1,2})[/\-\.](\d{4})",
        ]
        BULAN_MAP = {
            "januari": 1, "februari": 2, "maret": 3, "april": 4,
            "mei": 5, "juni": 6, "juli": 7, "agustus": 8,
            "september": 9, "oktober": 10, "november": 11, "desember": 12,
        }
        for pat in end_date_patterns:
            m = re.search(pat, lowered)
            if m:
                try:
                    day = int(m.group(1))
                    month = BULAN_MAP.get(m.group(2), None) or int(m.group(2))
                    year = int(m.group(3))
                    explicit_end_date = f"{year:04d}-{month:02d}-{day:02d}"
                    datetime.strptime(explicit_end_date, "%Y-%m-%d")
                    break
                except Exception:
                    explicit_end_date = None

    return doc_ctx, tanggal_pembuatan, durasi_bulan, explicit_end_date


def understand_document(text: str) -> dict:
    """
    Pass 0A â€” Document Metadata Understanding.
    Focused ONLY on: doc type, parties, sector, subject.
    Date and duration are extracted by dedicated functions below.
    Uses only the preamble (first 6000 chars) for speed and accuracy.
    """
    snippet = text[:6000]
    prompt = (
        "Baca bagian awal dokumen hukum Indonesia ini dan identifikasi informasi berikut. "
        "Kembalikan HANYA JSON tanpa teks tambahan:\n"
        '{\n'
        '  "jenis_dokumen": "PKS / NDA / Perjanjian Kerja / Kontrak Layanan / dll",\n'
        '  "archetype": "PKS" | "NDA" | "DSA" | "MSA" | "EMPLOYMENT" | "PROCUREMENT" | "LEASE" | "GENERAL",\n'
        '  "pihak_pertama": "nama lengkap perusahaan/entitas pihak pertama",\n'
        '  "pihak_kedua": "nama lengkap perusahaan/entitas pihak kedua",\n'
        '  "peran_pihak_pertama": "peran pihak pertama (Penyedia / Pelanggan / Pemberi Kerja / Penerima Kerja / Pengungkap / Mitra, atau null)",\n'
        '  "peran_pihak_kedua": "peran pihak kedua (Penyedia / Pelanggan / Pemberi Kerja / Penerima Kerja / Penerima / Mitra, atau null)",\n'
        '  "sektor_bisnis": "teknologi / keuangan / ketenagakerjaan / perbankan / dll",\n'
        '  "pokok_perjanjian": "deskripsi singkat isi perjanjian dalam 1 kalimat"\n'
        '}\n\n'
        f"DOKUMEN (BAGIAN AWAL):\n{snippet}"
    )
    try:
        raw = call_llm([{"role": "user", "content": prompt}], temperature=0.0, timeout=30)
        result = extract_json(raw)
        print(f"[DocContext] Metadata: {result}")
        return result
    except Exception as e:
        print(f"[DocContext] Metadata LLM failed: {e}")
        return {
            "jenis_dokumen": "Kontrak",
            "archetype": "GENERAL",
            "pihak_pertama": "Pihak Pertama",
            "pihak_kedua": "Pihak Kedua",
            "sektor_bisnis": "umum",
            "pokok_perjanjian": "tidak teridentifikasi",
        }


def classify_document_vlm(pdf_path: str, full_text: str) -> dict:
    """Confidence-gated document classification (2026-09-30).

    One VLM pass over the rendered first page (image) plus the hybrid-
    extracted text, asking for strict JSON:
      {"klasifikasi": "Umum|Rahasia|Terbatas",
       "jenis": <active document_taxonomy name>,
       "confidence": 0-100,
       "reasoning": "<short Indonesian justification>"}

    Returns a dict with those keys plus 'kind' ('ok' | 'error'). Any failure
    (VLM unreachable, unparseable JSON, off-vocabulary labels) yields
    confidence 0 so the caller routes the doc to human pending review â€”
    an errored classifier can never auto-approve.
    """
    result = {"klasifikasi": "Umum", "jenis": None, "confidence": 0,
              "reasoning": "", "kind": "ok"}
    # Active taxonomy vocabulary â€” the same list the pending approver sees.
    try:
        tax_rows = pg_service.query(
            "SELECT name FROM document_taxonomy WHERE is_active = TRUE ORDER BY name ASC")
    except Exception as tax_err:
        tax_rows = []
        print(f"[classify] taxonomy query failed: {tax_err}")
    allowed_jenis = [r["name"] for r in tax_rows]
    if not allowed_jenis:
        result.update(reasoning="Taksonomi dokumen tidak tersedia; klasifikasi otomatis dilewati.",
                      kind="error")
        return result
    try:
        import fitz
        doc = fitz.open(pdf_path)
        try:
            image_b64 = vlm_extract_page_image(doc[0])
        finally:
            doc.close()
        prompt = (
            "Anda adalah analis regulasi korporat. Klasifikasikan dokumen hukum Indonesia "
            "pada gambar halaman pertama ini (teks hasil ekstraksi disertakan di bawah).\n"
            "Balas HANYA dengan objek JSON valid tanpa teks lain, berbentuk:\n"
            '{"klasifikasi": "Umum" | "Rahasia" | "Terbatas", '
            '"jenis": "<salah satu nama taksonomi di bawah>", '
            '"confidence": <integer 0-100>, '
            '"reasoning": "<1-2 kalimat bahasa Indonesia>"}\n\n'
            f"Nama taksonomi yang diperbolehkan untuk 'jenis': {', '.join(allowed_jenis)}.\n"
            "Definisi klasifikasi kerahasiaan: 'Umum' = dokumen publik/terbuka untuk semua "
            "pegawai; 'Rahasia' = berisi informasi sensitif organisasi (mis. perjanjian, "
            "data internal); 'Terbatas' = peredaran terbatas pada pihak/jabatan tertentu.\n"
            "confidence = seberapa yakin Anda pada KEDUA label sekaligus (0-100); berikan "
            "nilai rendah bila halaman pertama tidak cukup menentukan.\n\n"
            f"TEKS HASIL EKSTRAKSI (awal dokumen):\n{(full_text or '')[:2500]}"
        )
        raw = call_llm_vision(image_b64, prompt, timeout=90)
        data = extract_json(raw)
        if not isinstance(data, dict):
            raise ValueError("classifier JSON bukan objek")
        klas = str(data.get("klasifikasi", "")).strip().title()
        jenis = str(data.get("jenis", "")).strip()
        conf = int(float(data.get("confidence", 0)))
        reasoning = str(data.get("reasoning", "")).strip()[:500]
        jenis_match = next((n for n in allowed_jenis if n.lower() == jenis.lower()), None)
        if klas not in ("Umum", "Rahasia", "Terbatas"):
            result.update(reasoning=reasoning or "Label klasifikasi dari AI tidak valid.",
                          kind="error")
            return result
        if jenis_match is None:
            # Keep the secrecy recommendation for the approver, but force the
            # pending path: an off-taxonomy jenis is a failed classification.
            result.update(klasifikasi=klas, confidence=0,
                          reasoning=(f"{reasoning} Label jenis tidak ada dalam taksonomi.").strip()[:500],
                          kind="error")
            return result
        result.update(klasifikasi=klas, jenis=jenis_match,
                      confidence=max(0, min(100, conf)), reasoning=reasoning)
        print(f"[classify] {os.path.basename(pdf_path)}: {klas}/{jenis_match} conf={result['confidence']}")
        return result
    except Exception as e:
        print(f"[classify] VLM classification failed for {pdf_path}: {e}")
        result.update(reasoning=f"Klasifikasi otomatis gagal ({type(e).__name__}); diperlukan persetujuan manual.",
                      kind="error")
        return result


def extract_signing_date(text: str) -> str | None:
    """
    Pass 0B â€” Dedicated signing date extraction.
    Strategy:
      1. Scan preamble (first 3000 chars) where opening date is stated
      2. Scan signature block (last 2000 chars) where city+date appears
      3. Regex fallback across both windows
    """
    preamble   = text[:3000]
    sig_block  = text[-2000:]
    combined   = preamble + "\n\n[...BAGIAN AKHIR DOKUMEN...]\n\n" + sig_block

    prompt = (
        "Dari teks dokumen hukum Indonesia berikut (bagian AWAL dan AKHIR dokumen), "
        "temukan tanggal penandatanganan atau pembuatan perjanjian ini.\n"
        "Tanggal ini biasanya muncul dalam bentuk:\n"
        "- 'dibuat/ditandatangani pada hari ... tanggal [X] bulan [Y] tahun [Z]'\n"
        "- '[Kota], [tanggal] [bulan] [tahun]' (contoh: 'Jakarta, 18 Februari 2021')\n"
        "- 'tanggal delapan belas bulan februari tahun dua ribu dua puluh satu'\n"
        "Angka boleh berupa kata (delapan belas = 18, dua ribu dua puluh satu = 2021).\n"
        "Kembalikan HANYA JSON: {\"tanggal\": \"YYYY-MM-DD\"} atau {\"tanggal\": null} jika tidak ditemukan.\n\n"
        f"TEKS:\n{combined}"
    )
    llm_date = None
    try:
        raw = call_llm([{"role": "user", "content": prompt}], temperature=0.0, timeout=25)
        parsed = extract_json(raw)
        llm_date = parsed.get("tanggal")
        if llm_date:
            # Validate format
            datetime.strptime(llm_date, "%Y-%m-%d")
            print(f"[SigningDate] LLM found: {llm_date}")
    except Exception as e:
        print(f"[SigningDate] LLM failed or invalid date: {e}")
        llm_date = None

    if llm_date:
        return llm_date

    # Regex fallback on preamble + sig block
    regex_result = _regex_extract_date_duration(preamble + sig_block)
    if regex_result.get("tanggal_pembuatan"):
        print(f"[SigningDate] Regex fallback: {regex_result['tanggal_pembuatan']}")
        return regex_result["tanggal_pembuatan"]

    return None


def extract_duration_months(text: str) -> int | None:
    """
    Pass 0C â€” Dedicated duration extraction.
    Strategy:
      1. Isolate the 'JANGKA WAKTU' section using regex on section headers
      2. Feed ONLY that section (+ small buffer) to the LLM
      3. If no section found, fall back to scanning full text with LLM
      4. Regex fallback on the JANGKA WAKTU section or full text
    """

    # â”€â”€ Step 1: Find and isolate the JANGKA WAKTU section â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
    # Matches: PASAL N\nJANGKA WAKTU... or just JANGKA WAKTU PELAKSANAAN...
    jw_pattern = re.compile(
        r'(?:pasal\s*\d+\s*[\n\r]+)?'
        r'jangka\s+waktu[\w\s]*?[\n\r]'
        r'(.{100,1500}?)'
        r'(?=pasal\s*\d+|\Z)',
        re.IGNORECASE | re.DOTALL
    )
    jw_match = jw_pattern.search(text)
    jw_section = jw_match.group(0) if jw_match else ""

    if jw_section:
        print(f"[Duration] Found JANGKA WAKTU section ({len(jw_section)} chars)")
        context_for_llm = jw_section[:1500]
    else:
        print("[Duration] No JANGKA WAKTU section found, using full text")
        context_for_llm = text[:20000]

    prompt = (
        "Dari teks berikut (diambil dari klausul JANGKA WAKTU perjanjian), "
        "temukan durasi/jangka waktu berlakunya perjanjian ini.\n"
        "Durasi biasanya dinyatakan dalam bentuk:\n"
        "- 'berlaku selama X tahun/bulan'\n"
        "- 'minimal selama X (Y) tahun'\n"
        "- 'jangka waktu ... adalah X bulan'\n"
        "- 'masa berlaku X tahun'\n"
        "PENTING: Konversi semua ke BULAN (1 tahun = 12 bulan, 2 tahun = 24, 3 tahun = 36).\n"
        "Kembalikan HANYA JSON: {\"durasi_bulan\": <integer>} atau {\"durasi_bulan\": null} jika tidak ditemukan.\n\n"
        f"TEKS:\n{context_for_llm}"
    )
    llm_duration = None
    try:
        raw = call_llm([{"role": "user", "content": prompt}], temperature=0.0, timeout=25)
        parsed = extract_json(raw)
        val = parsed.get("durasi_bulan")
        if val and isinstance(val, (int, float)) and 1 <= int(val) <= 600:
            llm_duration = int(val)
            print(f"[Duration] LLM found: {llm_duration} bulan")
    except Exception as e:
        print(f"[Duration] LLM failed: {e}")
        llm_duration = None

    if llm_duration:
        return llm_duration

    # Regex fallback â€” try JANGKA WAKTU section first, then full text
    for search_src in ([jw_section, text] if jw_section else [text]):
        regex_result = _regex_extract_date_duration(search_src[:30000])
        if regex_result.get("durasi_perjanjian_bulan"):
            dur = regex_result["durasi_perjanjian_bulan"]
            print(f"[Duration] Regex fallback: {dur} bulan")
            return dur

    return None

def extract_explicit_end_date(text: str) -> str | None:
    """
    Pass 0D â€” Extracts an explicit end date from the JANGKA WAKTU section.
    Used as a fallback when 'start_date + duration_months' fails.
    Looks for 'sampai dengan tanggal X', 'berakhir pada Y'.
    """
    jw_pattern = re.compile(
        r'(?:pasal\s*\d+\s*[\n\r]+)?'
        r'jangka\s+waktu[\w\s]*?[\n\r]'
        r'(.{100,1500}?)'
        r'(?=pasal\s*\d+|\Z)',
        re.IGNORECASE | re.DOTALL
    )
    jw_match = jw_pattern.search(text)
    context_for_llm = jw_match.group(0)[:1500] if jw_match else text[:20000]

    prompt = (
        "Dari teks berikut, temukan TANGGAL BERAKHIR (kedaluwarsa) perjanjian secara eksplisit.\n"
        "Cari frasa seperti:\n"
        "- 'berlaku ... sampai dengan tanggal [X] bulan [Y] tahun [Z]'\n"
        "- 'berakhir pada tanggal [tanggal]'\n"
        "Konversi ke format YYYY-MM-DD. Angka boleh berupa huruf (dua ribu dua puluh empat = 2024).\n"
        "Kembalikan HANYA JSON: {\"tanggal_berakhir\": \"YYYY-MM-DD\"} atau {\"tanggal_berakhir\": null} jika tidak disebutkan secara spesifik.\n\n"
        f"TEKS:\n{context_for_llm}"
    )
    try:
        raw = call_llm([{"role": "user", "content": prompt}], temperature=0.0, timeout=25)
        parsed = extract_json(raw)
        end_date = parsed.get("tanggal_berakhir")
        if end_date:
            datetime.strptime(end_date, "%Y-%m-%d")
            print(f"[ExplicitEndDate] LLM found: {end_date}")
            return end_date
    except Exception as e:
        print(f"[ExplicitEndDate] LLM failed: {e}")
        
    # Regex fallback for explicit end dates
    lowered = context_for_llm.lower()
    end_date_patterns = [
        r"(?:sampai\s+dengan|berakhir\s+pada)(?:\s+tanggal)?\s+(\d{1,2})\s+(januari|februari|maret|april|mei|juni|juli|agustus|september|oktober|november|desember)\s+(\d{4})",
        r"(?:sampai\s+dengan|berakhir\s+pada)(?:\s+tanggal)?\s+(\d{1,2})[/\-\.](\d{1,2})[/\-\.](\d{4})"
    ]
    
    BULAN_MAP = {
        "januari": 1, "februari": 2, "maret": 3, "april": 4,
        "mei": 5, "juni": 6, "juli": 7, "agustus": 8,
        "september": 9, "oktober": 10, "november": 11, "desember": 12,
    }
    
    for pat in end_date_patterns:
        m = re.search(pat, lowered)
        if m:
            groups = m.groups()
            try:
                if len(groups) == 3:
                    day = int(groups[0])
                    month_str = groups[1].lower()
                    month = BULAN_MAP.get(month_str) if not month_str.isdigit() else int(month_str)
                    year = int(groups[2])
                    if day and month and year and 2000 <= year <= 2050:
                        from datetime import date
                        res = date(year, month, day).strftime("%Y-%m-%d")
                        print(f"[ExplicitEndDate] Regex fallback found: {res}")
                        return res
            except Exception:
                continue

    return None



def is_regulation_relevant(pasal_text: str, reg_text: str, reg_name: str) -> bool:
    """
    Relevance confirmation micro-call.
    Fast Yes/No check: does this regulation actually apply to this clause?
    Prevents wrong-domain regulations from being cited confidently.
    """
    prompt = (
        f"Apakah regulasi '{reg_name}' berikut SECARA LANGSUNG relevan untuk mengevaluasi "
        f"klausul kontrak berikut? Jawab hanya 'YA' atau 'TIDAK'.\n\n"
        f"KLAUSUL:\n{pasal_text[:400]}\n\n"
        f"REGULASI:\n{reg_text[:600]}"
    )
    try:
        ans = call_llm([{"role": "user", "content": prompt}], temperature=0.0, timeout=8, max_attempts=1)
        return "YA" in ans.upper()
    except Exception:
        return True  # default: assume relevant if check fails


def filter_relevant_regulations_batch(pasal_text: str, candidates: list[dict]) -> list[int]:
    """
    Single batched relevance check for up to 3 candidate regulations on a clause.
    Returns the list of 0-based indices that are directly relevant.
    """
    if not candidates:
        return []
    if len(candidates) == 1:
        c = candidates[0]
        return [0] if is_regulation_relevant(pasal_text, c["text"], c["reg_name"]) else []

    cand_block = "\n\n".join(
        f"[{i}] {c['reg_name']}:\n{c['text'][:450]}"
        for i, c in enumerate(candidates)
    )
    prompt = (
        "Pilih nomor kandidat regulasi di bawah ini yang SECARA LANGSUNG relevan untuk mengevaluasi "
        "klausul kontrak berikut. Kembalikan HANYA daftar angka dipisahkan koma (misal: 0,2), atau 'NONE' jika tidak ada.\n\n"
        f"KLAUSUL:\n{pasal_text[:400]}\n\n"
        f"KANDIDAT REGULASI:\n{cand_block}"
    )
    try:
        ans = call_llm([{"role": "user", "content": prompt}], temperature=0.0, timeout=10, max_attempts=1)
        up = ans.upper().strip()
        if "NONE" in up or "TIDAK" in up:
            return []
        idxs = [int(x) for x in re.findall(r"\b(\d+)\b", up)]
        return [i for i in dict.fromkeys(idxs) if 0 <= i < len(candidates)]
    except Exception:
        return list(range(len(candidates)))


_ROMAN_NUM_RE = re.compile(r'^[IVXLCDM]+$', re.I)
_COMMON_ABBR_SET = {
    'dll', 'dst', 'dkk', 'hlm', 'tgl', 'bln', 'thn', 'sdr', 'bpk', 'ny',
    'sh', 'mh', 'kn', 'spn', 'se', 'mm', 'msc', 'phd', 'drs', 'dra', 'ir',
    'rp', 'no', 'pasal', 'ayat', 'bab', 'pt', 'cv', 'ud', 'tbk', 'persero',
}
_DIGRAPH_RE = re.compile(r'(?:ng|ny|sy|kh)', re.I)
_MID_WORD_NOISE_RE = re.compile(r'[A-Za-z][*";:,\'?!{}~^\\`â‚¬&<>]+[A-Za-z]|^[?*~^â‚¬]+|[{}~^\\â‚¬]')
_WEIRD_CASE_RE = re.compile(r'^[a-z]+[A-Z]+[a-z]+')


def is_text_garbled(text: str) -> bool:
    """
    Detect font-encoding or scanner OCR corruption in extracted text.
    Calibrated for Indonesian & English legal text (collapsing digraphs ng/ny/sy/kh
    and ignoring short uppercase acronyms and Roman numerals so clean contracts
    are never falsely flagged).
    """
    if not text or len(text) < 30:
        return False

    words = text.split()
    if not words:
        return False

    VOWELS     = set("aeiouAEIOU")
    CONSONANTS = set("bcdfghjklmnpqrstvwxyzBCDFGHJKLMNPQRSTVWXYZ")

    cluster_words      = 0
    no_vowel_words     = 0
    glued_words        = 0
    symbol_heavy_words = 0

    for w in words:
        alpha_str = "".join(c for c in w if c.isalpha())
        if len(alpha_str) >= 35:
            glued_words += 1

        if _MID_WORD_NOISE_RE.search(w) or _WEIRD_CASE_RE.search(w):
            symbol_heavy_words += 1

        if len(alpha_str) < 3:
            continue

        if (
            (alpha_str.isupper() and len(alpha_str) <= 5)
            or _ROMAN_NUM_RE.match(alpha_str)
            or alpha_str.lower() in _COMMON_ABBR_SET
        ):
            continue

        if not any(c in VOWELS for c in alpha_str):
            no_vowel_words += 1

        collapsed = _DIGRAPH_RE.sub('n', alpha_str)
        run = max_run = 0
        for c in collapsed:
            run = run + 1 if c in CONSONANTS else 0
            if run > max_run:
                max_run = run
        if max_run >= 4:
            cluster_words += 1

    total_words    = max(len(words), 1)
    cluster_ratio  = cluster_words  / total_words
    no_vowel_ratio = no_vowel_words / total_words
    symbol_ratio   = symbol_heavy_words / total_words

    alpha_chars = [c for c in text if c.isalpha()]
    vowel_ratio = (sum(1 for c in alpha_chars if c in VOWELS) / len(alpha_chars)
                   if alpha_chars else 0.0)

    reasons = []
    if no_vowel_ratio > 0.05:  reasons.append(f"no-vowel-words={no_vowel_ratio:.2f}")
    if cluster_ratio  > 0.06:  reasons.append(f"cluster_ratio={cluster_ratio:.2f}")
    if vowel_ratio    < 0.22:  reasons.append(f"vowel_ratio={vowel_ratio:.2f}")
    if glued_words    >= 2:     reasons.append(f"glued_words={glued_words}")
    if symbol_ratio   > 0.015: reasons.append(f"symbol_ratio={symbol_ratio:.2f}")

    garbled = bool(reasons)
    if garbled:
        print(f"  [QC] Garbled text detected: {', '.join(reasons)}")
    return garbled


def is_text_readable_llm(text: str) -> bool:
    """
    Fast LLM check to see if PyMuPDF text is readable Indonesian or garbled.
    """
    if len(text) < 50:
        return True # Too short, assume readable or handled by length check
    
    snippet = text[:500]
    prompt = (
        "Apakah teks berikut merupakan teks bahasa Indonesia/Inggris yang dapat dibaca, "
        "ataukah teks tersebut rusak/acak (garbled) karena kesalahan font encoding? "
        "Jawab HANYA dengan 'BISA DIBACA' atau 'RUSAK'.\n\n"
        f"TEKS:\n{snippet}"
    )
    try:
        ans = call_llm([{"role": "user", "content": prompt}], temperature=0.0, timeout=8, max_attempts=1)
        return "BISA DIBACA" in ans.upper()
    except Exception:
        return True # Default to readable if check fails


def _extract_digital_page_with_tables(page) -> str:
    """Extract digital PDF page text with inline GitHub-flavored Markdown tables.

    Uses PyMuPDF ``page.find_tables()`` (when available) so tabular cells are
    rendered as ``| col1 | col2 |`` in reading order instead of flattened lines,
    and excludes text blocks inside table bounding boxes to avoid duplication.
    """
    raw_text = (page.get_text("text") or "").strip()
    if not hasattr(page, "find_tables"):
        return raw_text
    try:
        finder = page.find_tables()
        tables = list(getattr(finder, "tables", None) or [])
    except Exception:
        return raw_text

    if not tables:
        return raw_text

    table_items: list[tuple[float, tuple[float, float, float, float], str]] = []
    for tbl in tables:
        try:
            rows = tbl.extract() or []
        except Exception:
            continue
        cleaned_rows: list[list[str]] = []
        for r in rows:
            cells = [re.sub(r"\s+", " ", (c or "")).strip().replace("|", "\\|") for c in (r or [])]
            if any(cells):
                cleaned_rows.append(cells)
        if not cleaned_rows:
            continue
        col_count = max(len(r) for r in cleaned_rows)
        norm_rows = [r + [""] * (col_count - len(r)) for r in cleaned_rows]
        md_lines = [
            "| " + " | ".join(norm_rows[0]) + " |",
            "| " + " | ".join(["---"] * col_count) + " |",
        ]
        for r in norm_rows[1:]:
            md_lines.append("| " + " | ".join(r) + " |")
        bbox = tuple(tbl.bbox) if getattr(tbl, "bbox", None) else (0.0, 0.0, 0.0, 0.0)
        table_items.append((float(bbox[1]), bbox, "\n".join(md_lines)))

    if not table_items:
        return raw_text

    def _inside_any_table(b: tuple[float, float, float, float]) -> bool:
        cx = (b[0] + b[2]) * 0.5
        cy = (b[1] + b[3]) * 0.5
        for _, tb, _ in table_items:
            if tb[0] - 2 <= cx <= tb[2] + 2 and tb[1] - 2 <= cy <= tb[3] + 2:
                return True
        return False

    ordered_blocks: list[tuple[float, float, str]] = []
    try:
        for blk in page.get_text("blocks") or []:
            if len(blk) < 5:
                continue
            bx0, by0, bx1, by1, btext = blk[:5]
            btype = blk[6] if len(blk) > 6 else 0
            if btype != 0 or not isinstance(btext, str) or not btext.strip():
                continue
            if _inside_any_table((bx0, by0, bx1, by1)):
                continue
            cleaned_blk = re.sub(r"([^\n])\n([^\n])", r"\1 \2", btext.strip())
            ordered_blocks.append((float(by0), float(bx0), cleaned_blk))
    except Exception:
        return raw_text

    for ty0, tb, md_tbl in table_items:
        ordered_blocks.append((ty0, float(tb[0]), md_tbl))

    ordered_blocks.sort(key=lambda item: (round(item[0], 1), round(item[1], 1)))
    return "\n\n".join(item[2] for item in ordered_blocks if item[2]).strip()


def extract_text_hybrid(pdf_path: str, digital_threshold: int = 80,
                        force_vlm: bool = False) -> str:
    """
    Hybrid PDF text extractor:
    - force_vlm=True : ALWAYS sends every page through VLM (used by compliance checker
                       for maximum accuracy regardless of PDF type).
    - force_vlm=False: Smart routing â€” clean digital pages use PyMuPDF, scanned/
                       font-corrupted pages use VLM (used by ingestion pipeline).
    """
    import fitz
    doc = fitz.open(pdf_path)
    full_text_parts = []
    vlm_pages = 0
    digital_pages = 0

    import concurrent.futures

    page_tasks = []
    for page_num in range(len(doc)):
        page = doc.load_page(page_num)
        raw_digital = page.get_text("text").strip()
        digital_text = raw_digital

        use_vlm = False
        reason = ""

        if force_vlm:
            use_vlm = True
            reason = "force_vlm=True (explicit override)"
        elif len(raw_digital) < digital_threshold:
            if page.get_images(full=False):
                use_vlm = True
                reason = f"scanned/empty ({len(raw_digital)} chars)"
        elif is_text_garbled(raw_digital):
            use_vlm = True
            reason = "font encoding corruption detected"

        if not use_vlm:
            digital_text = _extract_digital_page_with_tables(page)

        img_b64 = vlm_extract_page_image(page) if use_vlm else None
        page_tasks.append((page_num, img_b64, digital_text, reason, use_vlm))

    doc.close()

    def _process_page_task(task):
        page_num, img_b64, digital_text, reason, use_vlm = task
        if not use_vlm:
            # Preserve Markdown table newlines while joining wrapped prose lines
            lines = digital_text.splitlines()
            out_lines: list[str] = []
            for ln in lines:
                s = ln.strip()
                if s.startswith("|") or (out_lines and out_lines[-1].strip().startswith("|")) or not s:
                    out_lines.append(ln)
                elif out_lines and out_lines[-1].strip():
                    out_lines[-1] = out_lines[-1].rstrip() + " " + s
                else:
                    out_lines.append(ln)
            cleaned = "\n".join(out_lines).strip()
            if cleaned:
                return page_num, f"--- Halaman {page_num + 1} ---\n{cleaned}", False
            return page_num, "", False

        print(f"  [VLM] Page {page_num + 1} -> {reason}")
        try:
            vlm_timeout = max(30, int(os.environ.get("VLM_PAGE_TIMEOUT", "180")))
            vlm_text = call_llm_vision(img_b64, VLM_PAGE_PROMPT, timeout=vlm_timeout)
            if vlm_text and vlm_text.strip():
                return page_num, f"--- Halaman {page_num + 1} ---\n{vlm_text.strip()}", True
            else:
                print(f"  [VLM] Page {page_num + 1} returned empty â€” keeping original.")
                return page_num, digital_text, False
        except Exception as e:
            print(f"  [VLM] Page {page_num + 1} vision error: {e} â€” keeping original.")
            return page_num, digital_text, False

    has_vlm = any(t[4] for t in page_tasks)
    vlm_cap = max(1, int(os.environ.get("VLM_MAX_WORKERS", "16")))
    max_workers = min(vlm_cap, len(page_tasks)) if has_vlm else 1
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        results = list(pool.map(_process_page_task, page_tasks))

    results.sort(key=lambda r: r[0])
    full_text_parts = []
    vlm_pages = 0
    digital_pages = 0
    for _, text, was_vlm in results:
        if text.strip():
            full_text_parts.append(text.strip())
        if was_vlm:
            vlm_pages += 1
        else:
            digital_pages += 1

    print(f"  [Hybrid] Done: {digital_pages} direct + {vlm_pages} VLM pages")
    return "\n\n".join(full_text_parts)


def _attach_regulation_metadata(contexts: List[dict]) -> None:
    """Batch-attach PDF filename and regulation status/date/link metadata per context."""
    doc_ids = sorted({str(c["doc_id"]) for c in contexts if c.get("doc_id")})
    if not doc_ids:
        return
    try:
        from services.scraper.canonicalizer import resolve_effective_status

        rows = pg_service.query(
            "SELECT id::text AS doc_id, local_path, legal_status, tahun, "
            "promulgation_date, effective_date, status_note, detail_url, canonical_key "
            "FROM regulations WHERE id::text = ANY(%s::text[])",
            (doc_ids,),
        )
        meta_map: dict[str, dict] = {}
        for r in rows:
            lp = r.get("local_path") or ""
            fname = os.path.basename(lp.replace("\\", "/")) if lp else ""
            eff = r.get("effective_date")
            prom = r.get("promulgation_date")
            eff_str = eff.isoformat()[:10] if hasattr(eff, "isoformat") else (str(eff)[:10] if eff else None)
            prom_str = prom.isoformat()[:10] if hasattr(prom, "isoformat") else (str(prom)[:10] if prom else None)
            meta_map[r["doc_id"]] = {
                "filename": fname or None,
                "legal_status": resolve_effective_status(r.get("legal_status"), eff) if r.get("legal_status") is not None or eff is not None else None,
                "tahun": r.get("tahun"),
                "promulgation_date": prom_str,
                "effective_date": eff_str,
                "status_note": r.get("status_note"),
                "detail_url": r.get("detail_url"),
                "canonical_key": r.get("canonical_key"),
            }
        for c in contexts:
            m = meta_map.get(str(c.get("doc_id") or ""))
            if not m:
                c["filename"] = None
                continue
            c["filename"] = m["filename"]
            if m["legal_status"] is not None:
                c["legal_status"] = m["legal_status"]
            if m["tahun"] is not None:
                c["tahun"] = m["tahun"]
            if m["promulgation_date"] is not None:
                c["promulgation_date"] = m["promulgation_date"]
            if m["effective_date"] is not None and not c.get("effective_date"):
                c["effective_date"] = m["effective_date"]
            if m["status_note"] is not None:
                c["status_note"] = m["status_note"]
            if m["detail_url"] is not None:
                c["detail_url"] = m["detail_url"]
            if m["canonical_key"] is not None:
                c["canonical_key"] = m["canonical_key"]
    except Exception as e:
        print(f"Regulation metadata lookup for chat sources failed: {e}")


_SYNTHETIC_REG_CODE_RE = re.compile(r"^[A-Z]{2,10}-[0-9a-f]{6,12}$", re.IGNORECASE)


def normalize_regulation_nomor(nomor: str, judul: str = "", jenis: str = "") -> str:
    """Replace synthetic scraper hash codes (e.g. POJK-2d58b47b) with the real regulation number & title."""
    raw_nomor = (nomor or "").strip()
    raw_judul = (judul or "").strip()
    raw_jenis = (jenis or "").strip()

    if raw_nomor and not _SYNTHETIC_REG_CODE_RE.match(raw_nomor):
        if raw_judul and raw_nomor.lower() not in raw_judul.lower():
            tentang_match = re.search(r"\btentang\b.*", raw_judul, re.IGNORECASE)
            if tentang_match:
                tentang_part = tentang_match.group(0).strip()
                if len(tentang_part) > 100:
                    tentang_part = tentang_part[:97].rstrip() + "..."
                return f"{raw_nomor} {tentang_part}"
        return raw_nomor

    if raw_judul:
        clean_title = re.sub(r"\s+", " ", raw_judul).strip()
        if len(clean_title) > 120:
            clean_title = clean_title[:117].rstrip() + "..."
        return clean_title

    if raw_jenis:
        return raw_jenis
    return raw_nomor


def _attach_filenames(contexts: List[dict]) -> None:
    """Backwards-compatible wrapper for _attach_regulation_metadata."""
    _attach_regulation_metadata(contexts)


def _resolve_workspace_report_ids(report_id: str | None) -> list[str]:
    """Return [report_id] plus its parent notebook_id (if any) so internal
    reference docs uploaded at the notebook level are visible in every
    document workspace belonging to that notebook."""
    if not report_id:
        return []
    ids = [report_id]
    try:
        row = pg_service.query_one(
            "SELECT notebook_id FROM compliance_history WHERE id = %s",
            (report_id,),
        )
        nb_id = row.get("notebook_id") if row else None
        if nb_id and nb_id not in ids:
            ids.append(nb_id)
    except Exception as e:
        print(f"Workspace notebook lookup failed: {e}")
    return ids


def list_workspace_reference_details(
    user_id, report_id: str | None, excluded: set | None = None
) -> list[dict]:
    """Return active (non-excluded) internal reference metadata & view/download links."""
    workspace_ids = _resolve_workspace_report_ids(report_id)
    if not workspace_ids:
        return []
    if excluded is None:
        excluded = get_user_exclusions(user_id)
    try:
        rows = pg_service.query(
            "SELECT split_part(id, '_', 2) AS upload_id, min(id) AS sample_id, "
            "min(doc_id) AS doc_id, min(judul) AS judul, min(nomor) AS nomor, "
            "min(jenis) AS jenis, max(page_end) AS page_max "
            "FROM chunks "
            "WHERE visibility = 'private' AND user_id = %s::text "
            "AND report_id = ANY(%s) "
            "GROUP BY split_part(id, '_', 2) "
            "ORDER BY min(judul)",
            (str(user_id), workspace_ids),
        )
    except Exception as e:
        print(f"Workspace reference details failed: {e}")
        return []

    seen: set[str] = set()
    items: list[dict] = []
    for row in rows:
        sample_id = row.get("sample_id") or ""
        if chunk_source_ref(row.get("doc_id"), sample_id) in excluded:
            continue
        name = (row.get("judul") or row.get("nomor") or "Dokumen Internal").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        upload_id = row.get("upload_id") if str(sample_id).startswith("internal_") else None
        url = (
            f"/api/workspaces/{report_id}/references/{upload_id}/file"
            if report_id and upload_id
            else None
        )
        items.append({
            "upload_id": upload_id,
            "judul": name,
            "jenis": (row.get("jenis") or "Dokumen Internal").strip(),
            "page_max": row.get("page_max"),
            "url": url,
        })
    return items


def list_workspace_references(
    user_id, report_id: str | None, excluded: set | None = None
) -> list[str]:
    """Return active (non-excluded) internal reference filenames for this workspace."""
    return [item["judul"] for item in list_workspace_reference_details(user_id, report_id, excluded)]


def _retrieve_workspace_references(
    query_vec, user_id, workspace_ids: list[str], excluded: set, limit: int = 12,
    query_text: str | None = None,
) -> List[dict]:
    """Fetch top-matching active private reference chunks scoped to this workspace.

    Uses hybrid Dense + Sparse (PG FTS) + RRF + CrossEncoder reranking with
    per-document diversity capping so multi-document queries surface chunks
    from multiple relevant internal SOPs/policies.
    """
    if not workspace_ids:
        return []

    dense_rows = []
    try:
        dense_rows = pg_service.query(
            "SELECT id, doc_id, text, window_context, jenis, nomor, sektor, judul, "
            "pasal_number, page_start, page_end "
            "FROM chunks "
            "WHERE visibility = 'private' AND user_id = %s::text "
            "AND report_id = ANY(%s) AND embedding IS NOT NULL "
            "ORDER BY embedding <=> %s::halfvec "
            "LIMIT 30",
            (user_id, workspace_ids, query_vec),
        )
    except Exception as e:
        print(f"Workspace reference dense retrieval failed: {e}")

    sparse_rows = []
    if query_text:
        safe_q = query_text.replace('"', '').replace("'", "")
        safe_q = " OR ".join([w for w in safe_q.split() if len(w) > 2])
        if safe_q:
            try:
                sparse_rows = pg_service.query(
                    "SELECT id, doc_id, text, window_context, jenis, nomor, sektor, judul, "
                    "pasal_number, page_start, page_end "
                    "FROM chunks "
                    "WHERE visibility = 'private' AND user_id = %s::text "
                    "AND report_id = ANY(%s) "
                    "AND content_tsv @@ websearch_to_tsquery('simple', %s) "
                    "ORDER BY ts_rank_cd(content_tsv, websearch_to_tsquery('simple', %s)) DESC "
                    "LIMIT 30",
                    (user_id, workspace_ids, safe_q, safe_q),
                )
            except Exception as e:
                print(f"Workspace reference sparse retrieval failed: {e}")

    chunk_map: dict[str, dict] = {}
    dense_ranks: dict[str, int] = {}
    sparse_ranks: dict[str, int] = {}

    def _to_ref(row: dict) -> dict | None:
        src_ref = chunk_source_ref(row.get("doc_id"), row["id"])
        if src_ref in excluded:
            return None
        upload_id = row["id"].split("_")[1] if str(row["id"]).startswith("internal_") else None
        return {
            "id": row["id"],
            "doc_id": row.get("doc_id"),
            "upload_id": upload_id,
            "source_ref": src_ref,
            "text": _cap_context_text(row.get("window_context") or row.get("text") or ""),
            "jenis": row.get("jenis") or "Dokumen Internal",
            "nomor": row.get("nomor") or "",
            "sektor": row.get("sektor") or "Internal",
            "judul": row.get("judul") or "",
            "pasal_number": row.get("pasal_number"),
            "page_start": row.get("page_start"),
            "page_end": row.get("page_end"),
            "is_workspace_ref": True,
        }

    rank = 1
    for row in dense_rows:
        ref = _to_ref(row)
        if not ref:
            continue
        cid = ref["id"]
        dense_ranks[cid] = rank
        chunk_map[cid] = ref
        rank += 1

    rank = 1
    for row in sparse_rows:
        ref = _to_ref(row)
        if not ref:
            continue
        cid = ref["id"]
        sparse_ranks[cid] = rank
        if cid not in chunk_map:
            chunk_map[cid] = ref
        rank += 1

    if not chunk_map:
        return []

    k = 60
    rrf_scores = {
        cid: (1.0 / (k + dense_ranks[cid]) if cid in dense_ranks else 0.0)
        + (1.0 / (k + sparse_ranks[cid]) if cid in sparse_ranks else 0.0)
        for cid in chunk_map
    }
    top_ids = [cid for cid, _ in sorted(rrf_scores.items(), key=lambda x: x[1], reverse=True)[:20]]
    candidates = [chunk_map[cid] for cid in top_ids]

    if query_text and candidates:
        try:
            reranker = get_reranker()
            pairs = [[query_text, c["text"]] for c in candidates]
            scores = reranker.predict(pairs)
            for idx, sc in enumerate(scores):
                candidates[idx]["rerank_score"] = float(sc)
            candidates = sorted(candidates, key=lambda x: x.get("rerank_score", 0.0), reverse=True)
        except Exception as e:
            print(f"Workspace reference reranking failed, keeping RRF order: {e}")

    distinct_docs = {c.get("upload_id") or c.get("judul") for c in candidates}
    if len(distinct_docs) < 2:
        return candidates[:limit]

    # Diversity pass: cap at 2 chunks per document when >=3 docs match (3 when 2 docs)
    per_doc_cap = 2 if len(distinct_docs) >= 3 else 3
    selected: List[dict] = []
    selected_ids: set[str] = set()
    doc_counts: dict[str, int] = {}
    for c in candidates:
        dkey = c.get("upload_id") or c.get("judul") or c["id"]
        if doc_counts.get(dkey, 0) < per_doc_cap:
            selected.append(c)
            selected_ids.add(c["id"])
            doc_counts[dkey] = doc_counts.get(dkey, 0) + 1
            if len(selected) >= limit:
                return selected
    for c in candidates:
        if c["id"] not in selected_ids:
            selected.append(c)
            if len(selected) >= limit:
                break
    return selected


def _merge_workspace_refs(ws_refs: List[dict], contexts: List[dict]) -> List[dict]:
    """Prepend workspace reference contexts and deduplicate by chunk/doc id."""
    if not ws_refs:
        return contexts
    merged = list(ws_refs)
    seen_ids = {c["id"] for c in merged}
    for c in contexts:
        if c["id"] not in seen_ids:
            merged.append(c)
            seen_ids.add(c["id"])
    return merged


def retrieve_contexts(
    query: str,
    current_user: dict,
    n_results=5,
    doc_category=None,
    hybrid_cag=True,
    report_id=None,
    categories=None,
    include_historical: bool = False,
    include_inactive: bool = False,
    per_doc_cap: int | None = None,
) -> List[dict]:
    """Searches Vector DB and returns structured raw dictionaries.
       If hybrid_cag=True, uses RAG to find the best document, then CAG to inject the full text.
       Enforces FR-17 / Case 20 fail-closed RBAC and Case 19 version/approval-status isolation.
       B3: report_id narrows the caller's PRIVATE internal chunks to the current
       workspace; None (no workspace) => only public law + the user's
       NULL-report_id legacy private rows, i.e. pre-B3 behavior.
    """
    if rbac_policy.is_admin_blocked(current_user):
        return []

    report_id = report_id or None   # '' => None (no narrowing); bound as a param below
    user_id = current_user.get("id")
    role = current_user.get("role", "pengguna")

    # 1. Build Base Allowed Classifications via centralized rbac_policy
    allowed_klasifikasi = rbac_policy.allowed_db_classifications(role)

    # 2. Fetch Explicit Access Grants & Document Classification/Version Map
    # Fail CLOSED on DB errors: never default unknown/errored rows to "Umum".
    granted_doc_ids = set()
    doc_klasifikasi_map: dict[str, str | None] = {}
    doc_version_map: dict[str, dict] = {}
    excluded = get_user_exclusions(user_id)
    try:
        # Migration 012: only active grants count, and only 'full' grants feed
        # AI retrieval ('read' grants open the PDF but add no RAG context).
        for row in pg_service.query(
                "SELECT doc_id, permission FROM access_grants "
                "WHERE granted_to = %s::text "
                "AND " + grant_policy.active_grant_sql(),
                (user_id,)):
            if row["permission"] == "full":
                granted_doc_ids.add(str(row["doc_id"]))

        for row in pg_service.query(
                "SELECT id, klasifikasi, version_label, approval_status, effective_date FROM regulations"):
            rid = str(row["id"])
            doc_klasifikasi_map[rid] = row.get("klasifikasi")
            eff = row.get("effective_date")
            doc_version_map[rid] = {
                "version_label": row.get("version_label") or "v1.0",
                "approval_status": row.get("approval_status") or "disahkan",
                "effective_date": eff.isoformat() if hasattr(eff, "isoformat") else eff,
            }
    except Exception as e:
        print(f"Error fetching access grants/classifications (failing closed): {e}")
        return []

    def is_allowed(reg_id: str | None, visibility: str | None = None) -> bool:
        if not reg_id:
            # Private internal chunks (doc_id IS NULL) are already scoped to user_id in SQL
            return True
        rid = str(reg_id)
        if rid in granted_doc_ids:
            return True
        doc_klas = doc_klasifikasi_map.get(rid)
        if not doc_klas:
            return False  # Fail closed on missing/NULL klasifikasi
        return doc_klas in allowed_klasifikasi

    def _touch_grant_only(ctxs):
        """Record last access for docs reachable ONLY through a grant."""
        grant_only = {
            str(c.get("doc_id")) for c in ctxs
            if c.get("doc_id") and str(c.get("doc_id")) in granted_doc_ids
            and doc_klasifikasi_map.get(str(c.get("doc_id"))) not in allowed_klasifikasi}
        if grant_only:
            grant_policy.touch_grants(user_id, grant_only)

    def _tag_version_text(text_val: str, ver_label: str, app_status: str) -> str:
        if not include_historical:
            return text_val
        tag = "[ARSIP / VERSI LAMA" if app_status in ("tidak_berlaku", "dicabut") else "[BERLAKU"
        return f"{tag} - {ver_label}]\n{text_val}"

    # Over-fetch for Post-Retrieval Filtering
    overfetch_n = 50
    # (Migration M3: the Chroma `where` dict becomes a SQL fragment --
    # visibility / user_id / doc_category are columns on chunks now. NULL
    # columns never match, exactly like absent Chroma metadata keys did.)
    # B3: private (internal) chunks are workspace-scoped. A NULL report_id is
    # unscoped-legacy (pre-B3) and stays visible to its owner everywhere; a
    # non-NULL report_id is narrowed to the current workspace. report_id=None
    # (no workspace) => only public + the user's NULL-report_id legacy private rows.
    workspace_ids = _resolve_workspace_report_ids(report_id)
    if workspace_ids:
        where_sql = ("(visibility = 'public' OR (user_id = %s::text "
                     "AND (report_id IS NULL OR report_id = ANY(%s))))")
        where_params = [user_id, workspace_ids]
    else:
        where_sql = ("(visibility = 'public' OR (user_id = %s::text "
                     "AND report_id IS NULL))")
        where_params = [user_id]
    if doc_category:
        where_sql += " AND doc_category = ANY(%s)"
        where_params.append([doc_category, "UMUM"])
    if include_historical:
        where_sql += " AND COALESCE(approval_status, 'disahkan') IN ('disahkan', 'tidak_berlaku', 'dicabut')"
    elif include_inactive:
        where_sql += " AND COALESCE(approval_status, 'disahkan') = 'disahkan'"
    else:
        where_sql += " AND COALESCE(is_active_law, TRUE) = TRUE AND COALESCE(approval_status, 'disahkan') = 'disahkan'"
    if categories:
        cat_list = list(categories)
        if "CIVIL_CONTRACT" not in cat_list:
            cat_list.append("CIVIL_CONTRACT")
        where_sql += " AND (visibility = 'private' OR category_code = ANY(%s))"
        where_params.append(cat_list)
        
    contexts = []
    query_vec = embed_query(query)
    ws_refs = _retrieve_workspace_references(query_vec, user_id, workspace_ids, excluded, query_text=query)

    if hybrid_cag:
        # 1. RAG Discovery: Find the single most relevant chunk
        # (Migration M3: pgvector cosine `<=>` with the M2-verified HNSW
        # search width.)
        with pg_service.get_conn() as conn:
            conn.execute("SET LOCAL hnsw.ef_search = 100")
            # (2026-09-29 RAG audit: with the global hnsw.iterative_scan=off,
            # the filtered ANN scan exhausted its ef candidates before the
            # LIMIT -- a LIMIT 50 returned only 41 rows. strict_order keeps
            # exact distance ordering while continuing the index scan until
            # the LIMIT is met. Requires pgvector >= 0.8; stack is 0.8.6.)
            conn.execute("SET LOCAL hnsw.iterative_scan = strict_order")
            cur = conn.execute(
                "SELECT id, doc_id, jenis, nomor, sektor, judul "
                "FROM chunks "
                f"WHERE embedding IS NOT NULL AND {where_sql} "
                "ORDER BY embedding <=> %s::halfvec "
                "LIMIT %s",
                tuple(where_params) + (query_vec, overfetch_n))
            discovery_rows = cur.fetchall()
        
        best_reg_id = None
        best_top_meta = None
        
        if discovery_rows:
            # Post-Filter to find the top AUTHORIZED document
            for meta in discovery_rows:
                reg_id = meta["doc_id"]
                
                # B2: an excluded source is skipped like an unauthorized one, so
                # the CAG whole-document winner can never be a deselected doc.
                if is_allowed(reg_id) and chunk_source_ref(reg_id, meta["id"]) not in excluded:
                    best_reg_id = reg_id
                    best_top_meta = meta
                    break # Found the highest ranked authorized document
            
            if best_reg_id:
                # 2. CAG Injection: Fetch all chunks for this specific document
                # (Migration M3: ORDER BY seq reproduces the legacy Chroma
                # insertion order -- 004_chunks_seq.sql assigned seq in the
                # original collection order.)
                # (2026-09-29 RAG audit: SUM-guard in SQL -- pulling
                # multi-megabyte docs (the corpus holds an 8.8 MB single
                # chunk) into Python just to discover they exceed the CAG
                # budget wasted serious work whenever such a doc won
                # discovery. Over-budget docs now return zero rows and fall
                # through; the exact len(full_text) check below remains the
                # authoritative gate.)
                doc_results = pg_service.query(
                    "SELECT text FROM chunks WHERE doc_id = %s "
                    "AND (SELECT COALESCE(SUM(LENGTH(text)), 0) FROM chunks "
                    "     WHERE doc_id = %s) <= 25000 "
                    "ORDER BY seq",
                    (best_reg_id, best_reg_id))
                
                if doc_results:
                    # Reconstruct full text
                    vmeta = doc_version_map.get(str(best_reg_id), {})
                    v_label = vmeta.get("version_label") or "v1.0"
                    app_status = vmeta.get("approval_status") or "disahkan"
                    full_text = "\n".join(r["text"] for r in doc_results)

                    # Safeguard: Limit to ~25,000 characters to avoid exceeding context window
                    if len(full_text) <= 25000:
                        contexts.append({
                            "id": best_reg_id,
                            "doc_id": best_reg_id,
                            "text": _tag_version_text(full_text, v_label, app_status),
                            "jenis": best_top_meta["jenis"] or '',
                            "nomor": normalize_regulation_nomor(best_top_meta["nomor"] or '', best_top_meta["judul"] or '', best_top_meta["jenis"] or ''),
                            "sektor": best_top_meta["sektor"] or '',
                            "judul": best_top_meta["judul"] or '',
                            "version_label": v_label,
                            "approval_status": app_status,
                            "effective_date": vmeta.get("effective_date"),
                        })
                        contexts = _merge_workspace_refs(ws_refs, contexts)
                        _attach_filenames(contexts)
                        _touch_grant_only(contexts)
                        return contexts
                    # If it exceeds 25,000 chars, we DO NOT return contexts here. 
                    # We let it fall through to the standard chunk-based RAG below so the LLM gets the most relevant snippets instead of just the first 25k chars.
    # Fallback to Hybrid Retrieval (Dense + BM25 Sparse) & RRF
    chunk_data = {}
    dense_ranks = {}
    sparse_ranks = {}
    
    # --- 1. Dense Retrieval (pgvector HNSW, cosine `<=>`) ---
    with pg_service.get_conn() as conn:
        conn.execute("SET LOCAL hnsw.ef_search = 100")
        conn.execute("SET LOCAL hnsw.iterative_scan = strict_order")  # see discovery pass above
        cur = conn.execute(
            "SELECT id, doc_id, text, window_context, jenis, nomor, sektor, judul, "
            "pasal_number, page_start, page_end, section_path, version_label, approval_status "
            "FROM chunks "
            f"WHERE embedding IS NOT NULL AND {where_sql} "
            "ORDER BY embedding <=> %s::halfvec "
            "LIMIT %s",
            tuple(where_params) + (query_vec, overfetch_n))
        dense_rows = cur.fetchall()
    
    dense_rank = 1
    if dense_rows:
        for meta in dense_rows:
            reg_id = meta["doc_id"]
            
            if not is_allowed(reg_id):
                continue
            src_ref = chunk_source_ref(reg_id, meta["id"])
            if src_ref in excluded:  # B2
                continue
                
            chunk_id = meta["id"]
            vmeta = doc_version_map.get(str(reg_id), {}) if reg_id else {}
            v_label = meta.get("version_label") or vmeta.get("version_label") or "v1.0"
            app_status = meta.get("approval_status") or vmeta.get("approval_status") or "disahkan"
            window_doc = _cap_context_text(meta["window_context"] if meta["window_context"] else meta["text"])
            window_doc = _tag_version_text(window_doc, v_label, app_status)
            upload_id = chunk_id.split("_")[1] if str(chunk_id).startswith("internal_") else None
            
            dense_ranks[chunk_id] = dense_rank
            chunk_data[chunk_id] = {
                "id": chunk_id,
                "doc_id": meta["doc_id"],
                "upload_id": upload_id,
                "source_ref": src_ref,
                "text": window_doc,
                "jenis": meta["jenis"] or '',
                "nomor": normalize_regulation_nomor(meta["nomor"] or '', meta["judul"] or '', meta["jenis"] or ''),
                "sektor": meta["sektor"] or '',
                "judul": meta["judul"] or '',
                "pasal_number": meta.get("pasal_number"),
                "page_start": meta.get("page_start"),
                "page_end": meta.get("page_end"),
                "section_path": meta.get("section_path"),
                "version_label": v_label,
                "approval_status": app_status,
                "effective_date": vmeta.get("effective_date"),
            }
            dense_rank += 1

    # --- 2. Sparse Retrieval (PG tsvector, full corpus) ---
    # (Migration M3: replaces SQLite FTS5 BM25 on chunks_fts. The " OR "-joined
    # word string feeds websearch_to_tsquery, which parses the OR operator
    # exactly like the old MATCH syntax and never raises on stray punctuation.
    # 2026-09-29 RAG audit: the sparse_legacy=TRUE gate is gone. It confined
    # BM25 to the 1,269-row migrated FTS corpus (2% of chunks) even though
    # content_tsv is populated on 100% of rows, so the "hybrid" half was
    # effectively dead weight and its hits were the small legacy docs. On
    # Indonesian legal text the lexical side is exactly what catches precise
    # terms (nomor, pasal, istilah) that the English-centric MiniLM embedder
    # misses. sparse_legacy remains as a lineage marker only.)
    # Clean query for FTS syntax to avoid errors
    safe_query = query.replace('"', '').replace("'", "")
    safe_query = " OR ".join([word for word in safe_query.split() if len(word) > 2])
    
    try:
        # Enforce active-law, approval-status, and RBAC SQL filters on sparse FTS too (Cases 19 & 20)
        granted_list = list(granted_doc_ids)
        if include_historical:
            sparse_status_sql = "COALESCE(c.approval_status, 'disahkan') IN ('disahkan', 'tidak_berlaku', 'dicabut')"
        elif include_inactive:
            sparse_status_sql = "COALESCE(c.approval_status, 'disahkan') = 'disahkan'"
        else:
            sparse_status_sql = "COALESCE(c.is_active_law, TRUE) = TRUE AND COALESCE(c.approval_status, 'disahkan') = 'disahkan'"

        sparse_sql = (
            "SELECT c.id, c.doc_id, c.text, c.window_context, c.pasal_number, c.page_start, c.page_end, "
            "c.section_path, c.version_label, c.approval_status, "
            "r.judul, r.nomor, r.jenis, r.sektor, r.effective_date "
            "FROM chunks c "
            "JOIN regulations r ON r.id::text = c.doc_id "
            "WHERE c.content_tsv @@ websearch_to_tsquery('simple', %s) "
            "AND c.visibility = 'public' "
            f"AND {sparse_status_sql} "
            "AND (r.klasifikasi = ANY(%s) OR r.id::text = ANY(%s)) "
            "ORDER BY ts_rank_cd(c.content_tsv, websearch_to_tsquery('simple', %s)) DESC "
            "LIMIT %s"
        )
        sparse_rows = pg_service.query(
            sparse_sql,
            (safe_query, allowed_klasifikasi, granted_list, safe_query, overfetch_n * 2),
        )

        sparse_rank = 1
        for row in sparse_rows:
            chunk_id, doc_id = row["id"], row["doc_id"]
            if not is_allowed(doc_id):
                continue
            src_ref = chunk_source_ref(doc_id, chunk_id)
            if src_ref in excluded:  # B2
                continue

            sparse_ranks[chunk_id] = sparse_rank

            if chunk_id not in chunk_data:
                vmeta = doc_version_map.get(str(doc_id), {}) if doc_id else {}
                v_label = row.get("version_label") or vmeta.get("version_label") or "v1.0"
                app_status = row.get("approval_status") or vmeta.get("approval_status") or "disahkan"
                eff = row.get("effective_date") or vmeta.get("effective_date")
                upload_id = chunk_id.split("_")[1] if str(chunk_id).startswith("internal_") else None
                txt = _cap_context_text(row["window_context"] or row["text"])
                chunk_data[chunk_id] = {
                    "id": chunk_id,
                    "doc_id": doc_id,
                    "upload_id": upload_id,
                    "source_ref": src_ref,
                    "text": _tag_version_text(txt, v_label, app_status),
                    "jenis": row["jenis"] or '',
                    "nomor": normalize_regulation_nomor(row["nomor"] or '', row["judul"] or '', row["jenis"] or ''),
                    "sektor": row["sektor"] or '',
                    "judul": row["judul"] or '',
                    "pasal_number": row.get("pasal_number"),
                    "page_start": row.get("page_start"),
                    "page_end": row.get("page_end"),
                    "section_path": row.get("section_path"),
                    "version_label": v_label,
                    "approval_status": app_status,
                    "effective_date": eff.isoformat() if hasattr(eff, "isoformat") else eff,
                }
            sparse_rank += 1
    except Exception as e:
        print(f"Sparse Retrieval Error: {e}")

    # --- 3. Reciprocal Rank Fusion (RRF) ---
    k = 60
    rrf_scores = {}
    
    unique_chunk_ids = set(dense_ranks.keys()).union(set(sparse_ranks.keys()))
    for cid in unique_chunk_ids:
        score = 0.0
        if cid in dense_ranks:
            score += 1.0 / (k + dense_ranks[cid])
        if cid in sparse_ranks:
            score += 1.0 / (k + sparse_ranks[cid])
        rrf_scores[cid] = score
        
    # Sort by descending RRF score, take top 15 for Reranking
    ranked_chunks = sorted(rrf_scores.items(), key=lambda x: x[1], reverse=True)[:15]
    
    # Extract candidate dictionaries
    candidates = []
    for cid, score in ranked_chunks:
        if cid in chunk_data:
            candidates.append(chunk_data[cid])
            
    # --- 4. Cross-Encoder Reranking ---
    if candidates:
        try:
            reranker = get_reranker()
            # Prepare pairs: (query, text)
            # Use the base text or window_context for scoring
            pairs = [[query, cand["text"]] for cand in candidates]
            
            # Predict scores
            scores = reranker.predict(pairs)
            
            # Attach scores to candidates
            for idx, score in enumerate(scores):
                candidates[idx]["rerank_score"] = float(score)
                
            # Sort candidates by rerank_score descending
            candidates = sorted(candidates, key=lambda x: x.get("rerank_score", 0), reverse=True)
        except Exception as e:
            print(f"Reranking failed, falling back to RRF sort: {e}")
            
    # Build final context list (with optional per-document diversity cap)
    distinct_docs = {c.get("doc_id") or c.get("judul") for c in candidates if c.get("doc_id") or c.get("judul")}
    if per_doc_cap and len(distinct_docs) >= 2:
        selected_ids: set[str] = set()
        doc_counts: dict[str, int] = {}
        for cand in candidates:
            dkey = str(cand.get("doc_id") or cand.get("judul") or cand["id"])
            if doc_counts.get(dkey, 0) < per_doc_cap:
                contexts.append(cand)
                selected_ids.add(cand["id"])
                doc_counts[dkey] = doc_counts.get(dkey, 0) + 1
                if len(contexts) >= n_results:
                    break
        if len(contexts) < n_results:
            for cand in candidates:
                if cand["id"] not in selected_ids:
                    contexts.append(cand)
                    if len(contexts) >= n_results:
                        break
    else:
        for cand in candidates[:n_results]:
            contexts.append(cand)

    contexts = _merge_workspace_refs(ws_refs, contexts)
    _attach_filenames(contexts)
    _touch_grant_only(contexts)
    return contexts


def list_internal_policy_docs(
    user_id,
    report_id: str | None = None,
    include_global_internal: bool = True,
    current_user: dict | None = None,
) -> list[dict]:
    """List accessible internal SOP/BPP documents for policy conflict & impact analysis."""
    if current_user is not None and rbac_policy.is_admin_blocked(current_user):
        return []
    excluded = get_user_exclusions(user_id)
    sql = (
        "SELECT split_part(id, '_', 2) AS upload_id, min(judul) AS judul, "
        "max(page_end) AS page_max "
        "FROM chunks "
        "WHERE visibility = 'private' AND user_id = %s::text AND id LIKE 'internal_%%' "
    )
    params: list = [str(user_id)]
    if report_id and not include_global_internal:
        sql += "AND report_id = %s "
        params.append(report_id)
    elif report_id and include_global_internal:
        sql += "AND (report_id = %s OR report_id IS NULL) "
        params.append(report_id)
    sql += "GROUP BY split_part(id, '_', 2) ORDER BY min(judul)"

    try:
        rows = pg_service.query(sql, tuple(params))
    except Exception as exc:
        print(f"[RAG] list_internal_policy_docs failed: {exc}")
        return []

    docs: list[dict] = []
    for row in rows:
        uid = row.get("upload_id")
        if not uid:
            continue
        ref = f"internal:{uid}"
        if ref in excluded:
            continue
        meta = {}
        try:
            meta = pg_service.query_one(
                "SELECT doc_hierarchy, doc_status, effective_date::text AS effective_date "
                "FROM workspace_references WHERE upload_id = %s AND user_id = %s::text LIMIT 1",
                (uid, str(user_id)),
            ) or {}
        except Exception:
            pass
        docs.append({
            "source_ref": ref,
            "upload_id": uid,
            "title": (row.get("judul") or ref).strip(),
            "doc_hierarchy": meta.get("doc_hierarchy"),
            "doc_status": meta.get("doc_status") or "berlaku",
            "effective_date": meta.get("effective_date"),
            "page_max": row.get("page_max"),
        })
    return docs


def fetch_document_provisions(
    user_id,
    source_ref: str,
    report_id: str | None = None,
    current_user: dict | None = None,
) -> list[dict]:
    """Load ordered chunks/provisions for an internal or public source_ref."""
    if current_user is not None and rbac_policy.is_admin_blocked(current_user):
        return []
    excluded = get_user_exclusions(user_id)
    if source_ref in excluded:
        return []

    if source_ref.startswith("internal:"):
        uid = source_ref.split(":", 1)[1]
        sql = (
            "SELECT id, text, judul, pasal_number, page_start, page_end, section_path "
            "FROM chunks WHERE visibility = 'private' AND user_id = %s::text AND id LIKE %s "
        )
        params: list = [str(user_id), f"internal_{uid}_%%"]
        if report_id:
            sql += "AND (report_id = %s OR report_id IS NULL) "
            params.append(report_id)
        sql += "ORDER BY page_start NULLS LAST, id"
        rows = pg_service.query(sql, tuple(params))
        meta = {}
        try:
            meta = pg_service.query_one(
                "SELECT doc_hierarchy, doc_status, effective_date::text AS effective_date "
                "FROM workspace_references WHERE upload_id = %s AND user_id = %s::text LIMIT 1",
                (uid, str(user_id)),
            ) or {}
        except Exception:
            pass
        for r in rows:
            r["doc_hierarchy"] = meta.get("doc_hierarchy")
            r["doc_status"] = meta.get("doc_status") or "berlaku"
            r["effective_date"] = meta.get("effective_date")
        return rows

    if source_ref.startswith("reg:"):
        doc_id = source_ref.split(":", 1)[1]
        return pg_service.query(
            "SELECT id, text, judul, pasal_number, page_start, page_end, section_path "
            "FROM chunks WHERE doc_id = %s AND visibility = 'public' ORDER BY seq, id",
            (doc_id,),
        )
    return []


def retrieve_internal_chunks_by_document(
    query_texts: list[str],
    user_id,
    report_id: str | None = None,
    per_doc_top_k: int = 3,
    min_score: float = 0.12,
    current_user: dict | None = None,
) -> dict[str, list[dict]]:
    """Retrieve top-k matching chunks per internal policy document without a global cutoff."""
    if current_user is not None and rbac_policy.is_admin_blocked(current_user):
        return {}
    docs = list_internal_policy_docs(user_id, report_id=report_id, current_user=current_user)
    if not docs:
        return {}

    q_tokens = {
        tok
        for q in query_texts
        for tok in re.findall(r"[a-z0-9]+", (q or "").lower())
        if len(tok) >= 3
    }
    grouped: dict[str, list[dict]] = {}
    for doc in docs:
        ref = doc["source_ref"]
        provs = fetch_document_provisions(user_id, ref, report_id=report_id, current_user=current_user)
        scored = []
        for p in provs:
            ctoks = set(re.findall(r"[a-z0-9]+", (p.get("text") or "").lower()))
            hits = len(ctoks & q_tokens)
            score = hits / max(1, min(len(q_tokens), 12))
            if score >= min_score:
                scored.append({**p, "score": round(score, 4)})
        scored.sort(key=lambda x: x["score"], reverse=True)
        if scored:
            grouped[ref] = scored[:per_doc_top_k]
    return grouped
