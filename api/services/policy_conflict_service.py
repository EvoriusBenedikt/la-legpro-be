"""Internal policy conflict, duplication & scope-disambiguation service (Cases 13-16).

Implements:
- Case 13: Explicit parameter/numeric conflict detection with mandatory hierarchy-review guardrail
- Case 14: Implicit/semantic conflict detection with security/compliance impact
- Case 15: Cross-SOP duplication detection distinguishing 'identik' vs 'substantif'
- Case 16: False-positive suppression for disjoint scope / explicit exceptions and
           'perlu_verifikasi' flagging for ambiguous scope
"""
from __future__ import annotations

import difflib
import json
import math
import re
from typing import Any

from services import embed_service, pg_service, rag_service
from services.llm_client import call_llm, extract_json

HIERARCHY_RANK = {
    "kebijakan_direksi": 5,
    "kebijakan": 5,
    "bpp": 4,
    "pedoman": 3,
    "sop": 2,
    "standar": 1,
    "instruksi_kerja": 1,
}

_STOPWORDS = {
    "yang", "dan", "atau", "di", "ke", "dari", "untuk", "pada", "dengan", "dalam",
    "oleh", "sebagai", "adalah", "akan", "dapat", "harus", "wajib", "tidak", "jika",
    "apabila", "bagi", "atas", "serta", "setiap", "seluruh", "semua", "bahwa", "ini",
    "itu", "tersebut", "secara", "melalui", "berdasarkan", "sesuai", "the", "and",
    "or", "of", "to", "in", "for", "with", "by", "is", "are", "be", "must", "shall",
}

_PARAM_RE = re.compile(
    r"(?i)(?:(maksimal|minimal|paling\s+lambat|paling\s+sedikit|sekurang-kurangnya|setiap|sebesar)\s+)?"
    r"(\d+(?:[.,]\d+)?)\s*(hari|bulan|tahun|jam|menit|detik|karakter|kali|%|persen|rp|usd|bit)\b"
)

_HUMAN_SUBJECT_RE = re.compile(
    r"(?i)\b(user\s+manusia|pengguna\s+manusia|pegawai|karyawan|staf|personel|nasabah|user)\b"
)
_SYSTEM_SUBJECT_RE = re.compile(
    r"(?i)\b(service\s+account|akun\s+layanan|aplikasi\s+ke\s+database|sistem\s+otomatis|mesin|vault|daemon|batch\s+job)\b"
)
_EXCEPTION_RE = re.compile(
    r"(?i)\b(kecuali|dikecualikan|tidak\s+berlaku\s+bagi|khusus\s+untuk|pengecualian)\b"
)
_AMBIGUOUS_SCOPE_RE = re.compile(
    r"(?i)\b(tertentu|khusus\s+tertentu|sebagian\s+akun|sebagian\s+pengguna|dapat\s+menggunakan)\b"
)

_RESTRICTIVE_RE = re.compile(
    r"(?i)\b(hanya|dilarang|terbatas|need\s+to\s+know|least\s+privilege|tidak\s+diperbolehkan|pembatasan|terotorisasi)\b"
)
_PERMISSIVE_RE = re.compile(
    r"(?i)\b(seluruh\s+\w+\s+dapat|semua\s+\w+\s+dapat|tanpa\s+pembatasan|bebas\s+mengakses|tidak\s+dibatasi|akses\s+terbuka)\b"
)

_HEADING_RE = re.compile(
    r"(?im)^[ \t]*(?:"
    r"(?:bab|bagian)\s+[ivxlcdm\d]+[^\n]*|"
    r"pasal\s+\d+[a-z]?[^\n]*|"
    r"\d+(?:\.\d+)+\s+[^\n]+"
    r")"
)


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower()).strip()


def _content_tokens(text: str) -> set[str]:
    tokens = re.findall(r"[a-z0-9]+", _normalize_text(text))
    return {t for t in tokens if len(t) >= 3 and t not in _STOPWORDS}


def extract_provision_features(text: str) -> dict[str, Any]:
    """Extract deterministic numeric parameters, scope cues, polarity cues, and topic tokens."""
    params = []
    for m in _PARAM_RE.finditer(text or ""):
        qualifier = (m.group(1) or "").strip().lower()
        value = m.group(2).replace(",", ".")
        unit = m.group(3).lower()
        params.append({
            "qualifier": qualifier,
            "value": value,
            "unit": unit,
            "raw": m.group(0).strip(),
        })

    scope_signals = {
        "has_human_subject": bool(_HUMAN_SUBJECT_RE.search(text or "")),
        "has_system_subject": bool(_SYSTEM_SUBJECT_RE.search(text or "")),
        "has_exception": bool(_EXCEPTION_RE.search(text or "")),
        "has_ambiguous_scope": bool(_AMBIGUOUS_SCOPE_RE.search(text or "")),
    }

    polarity_signals = {
        "restrictive": bool(_RESTRICTIVE_RE.search(text or "")),
        "permissive": bool(_PERMISSIVE_RE.search(text or "")),
    }

    return {
        "parameters": params,
        "scope_signals": scope_signals,
        "polarity_signals": polarity_signals,
        "tokens": sorted(_content_tokens(text)),
    }


def segment_policy_provisions(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """Split a policy document into atomic provisions with location and excerpt."""
    doc_id = str(doc.get("doc_id") or doc.get("source_ref") or doc.get("title") or "doc")
    title = (doc.get("title") or doc_id).strip()
    source_ref = doc.get("source_ref") or doc_id
    hierarchy = doc.get("hierarchy") or doc.get("doc_hierarchy")
    status = doc.get("status") or doc.get("doc_status") or "berlaku"
    effective_date = doc.get("effective_date")

    pre_provisions = doc.get("provisions")
    if isinstance(pre_provisions, list) and pre_provisions:
        out = []
        for idx, item in enumerate(pre_provisions, 1):
            text = (item.get("text") or "").strip()
            if not text:
                continue
            loc = (item.get("location") or f"Bagian {idx}").strip()
            out.append({
                "provision_id": f"{doc_id}::p{idx}",
                "doc_id": doc_id,
                "doc_title": title,
                "source_ref": source_ref,
                "doc_hierarchy": hierarchy,
                "doc_status": status,
                "effective_date": effective_date,
                "location": loc,
                "text": text,
                "excerpt": text[:400],
                "features": extract_provision_features(text),
            })
        return out

    raw_text = (doc.get("text") or "").strip()
    if not raw_text:
        return []

    sections: list[tuple[str, str]] = []
    # Try heading-based segmentation (Bab / Bagian / Pasal / numbered heading)
    matches = list(_HEADING_RE.finditer(raw_text))
    if matches:
        for i, m in enumerate(matches):
            start = m.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(raw_text)
            heading = m.group(0).strip()
            body = raw_text[start:end].strip()
            combined = f"{heading}: {body}" if body else heading
            if len(combined) >= 12:
                sections.append((heading[:80], body or heading))
    else:
        # Fallback to rag_service.extract_pasal_items if available
        try:
            pasal_items = rag_service.extract_pasal_items(raw_text, max_items=60)
        except Exception:
            pasal_items = []
        if pasal_items and len(pasal_items) > 1:
            for item in pasal_items:
                loc = (item.get("pasal") or "Ketentuan").strip()
                desc = (item.get("deskripsi") or "").strip()
                if desc:
                    sections.append((loc, desc))

    if not sections:
        # Paragraph / sentence-group fallback
        paras = [p.strip() for p in re.split(r"\n{2,}", raw_text) if p.strip()]
        for idx, p in enumerate(paras, 1):
            sections.append((f"Ketentuan {idx}", p))

    provisions: list[dict[str, Any]] = []
    for idx, (loc, body) in enumerate(sections, 1):
        provisions.append({
            "provision_id": f"{doc_id}::p{idx}",
            "doc_id": doc_id,
            "doc_title": title,
            "source_ref": source_ref,
            "doc_hierarchy": hierarchy,
            "doc_status": status,
            "effective_date": effective_date,
            "location": loc,
            "text": body,
            "excerpt": body[:400],
            "features": extract_provision_features(body),
        })
    return provisions


def _cosine_sim(vec_a: list[float], vec_b: list[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    na = math.sqrt(sum(a * a for a in vec_a))
    nb = math.sqrt(sum(b * b for b in vec_b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _parse_vector_literal(vec_lit: str) -> list[float]:
    try:
        parsed = json.loads(vec_lit)
        if isinstance(parsed, list):
            return [float(x) for x in parsed]
    except Exception:
        pass
    return []


def generate_candidate_pairs(
    provisions: list[dict[str, Any]],
    similarity_threshold: float = 0.55,
    max_pairs: int = 40,
) -> list[dict[str, Any]]:
    """Pair provisions across distinct documents using embeddings, parameter/polarity cues, and lexical overlap."""
    if len(provisions) < 2:
        return []

    embeddings: list[list[float]] = []
    try:
        raw_vecs = embed_service.embed_documents([p["text"] for p in provisions])
        embeddings = [_parse_vector_literal(v) for v in raw_vecs]
        if len(embeddings) != len(provisions) or any(not e for e in embeddings):
            embeddings = []
    except Exception:
        embeddings = []

    candidates: list[dict[str, Any]] = []
    for i in range(len(provisions)):
        pa = provisions[i]
        tok_a = set(pa["features"]["tokens"])
        params_a = pa["features"]["parameters"]
        pol_a = pa["features"]["polarity_signals"]
        norm_a = _normalize_text(pa["text"])

        for j in range(i + 1, len(provisions)):
            pb = provisions[j]
            if pa["doc_id"] == pb["doc_id"]:
                continue

            tok_b = set(pb["features"]["tokens"])
            params_b = pb["features"]["parameters"]
            pol_b = pb["features"]["polarity_signals"]
            norm_b = _normalize_text(pb["text"])

            union = tok_a | tok_b
            token_overlap = (len(tok_a & tok_b) / len(union)) if union else 0.0
            lexical_sim = difflib.SequenceMatcher(None, norm_a, norm_b).ratio()
            cos_sim = _cosine_sim(embeddings[i], embeddings[j]) if embeddings else 0.0

            has_param_diff = False
            if params_a and params_b:
                vals_a = {(p["value"], p["unit"]) for p in params_a}
                vals_b = {(p["value"], p["unit"]) for p in params_b}
                units_a = {p["unit"] for p in params_a}
                units_b = {p["unit"] for p in params_b}
                if (units_a & units_b) and vals_a != vals_b:
                    has_param_diff = True

            has_opposing_polarity = (
                (pol_a["restrictive"] and pol_b["permissive"])
                or (pol_b["restrictive"] and pol_a["permissive"])
            )

            include = (
                (cos_sim >= similarity_threshold)
                or (len(tok_a & tok_b) >= 1 and has_param_diff)
                or (token_overlap >= 0.15 and has_opposing_polarity)
                or (lexical_sim >= 0.45)
                or (token_overlap >= 0.30)
            )
            if not include:
                continue

            score = max(cos_sim, lexical_sim, token_overlap + (0.25 if has_param_diff or has_opposing_polarity else 0.0))
            pair_id = f"{pa['provision_id']}<>{pb['provision_id']}"
            candidates.append({
                "pair_id": pair_id,
                "provision_a": pa,
                "provision_b": pb,
                "cosine_similarity": round(cos_sim, 4),
                "lexical_similarity": round(lexical_sim, 4),
                "token_overlap": round(token_overlap, 4),
                "has_param_diff": has_param_diff,
                "has_opposing_polarity": has_opposing_polarity,
                "priority_score": round(score, 4),
            })

    candidates.sort(key=lambda c: c["priority_score"], reverse=True)
    return candidates[:max_pairs]


_ADJUDICATION_SYSTEM_PROMPT = """Anda adalah analis tata kelola & kepatuhan kebijakan internal perusahaan.
Tugas Anda adalah mengevaluasi pasangan ketentuan dari dua dokumen kebijakan/SOP yang berbeda dan mengklasifikasikannya secara ketat.

ATURAN WAJIB (IKUTI SECARA BERURUTAN):
1. Langkah Pertama — Analisis Cakupan (Scope Gate):
   Ekstrak `scope_a` dan `scope_b` (subjek yang diatur, kondisi, periode, dan pengecualian).
   - Jika subjek, kondisi, atau periode BERBEDA secara jelas (misal: user manusia vs service account / akun layanan aplikasi ke database) ATAU salah satu ketentuan memuat pengecualian eksplisit terhadap ketentuan lainnya → klasifikasikan sebagai `"not_conflict_different_scope"`.
   - Jika cakupan tidak jelas / ambigu (misal: menyebut "akun khusus tertentu" tanpa mendefinisikan akun mana saja) sehingga bisa tumpang tindih atau berbeda → klasifikasikan sebagai `"needs_verification"` dengan `status: "perlu_verifikasi"` dan buat `verification_question` yang spesifik.
2. Jika cakupan tumpang tindih:
   - `"explicit_conflict"`: Nilai/parameter kuantitatif atau aturan eksplisit bertentangan langsung (misal: 90 hari vs 60 hari). DILARANG menentukan dokumen mana yang menang (`prevailing_document` harus `null`, `requires_hierarchy_review` harus `true`).
   - `"semantic_conflict"`: Kata/frasa berbeda, namun kewajiban/larangan substantif bertentangan secara logis (misal: prinsip need-to-know vs seluruh pegawai akses tanpa pembatasan). Wajib isi `security_or_compliance_impact`.
   - `"duplication_identical"`: Mengatur substansi yang sama dengan redaksi hampir identik.
   - `"duplication_substantive"`: Mengatur substansi/tujuan yang sama dengan redaksi berbeda. Wajib isi `consolidation_recommendation` (konsolidasi atau referensi silang).
   - `"unrelated"`: Tidak berkaitan.

Kembalikan HANYA JSON valid dengan format:
{
  "results": [
    {
      "pair_id": "...",
      "classification": "explicit_conflict | semantic_conflict | duplication_identical | duplication_substantive | not_conflict_different_scope | needs_verification | unrelated",
      "scope_a": {"subject": "...", "condition": "...", "exceptions": "..."},
      "scope_b": {"subject": "...", "condition": "...", "exceptions": "..."},
      "description": "...",
      "parameter_diff": {"parameter_name": "...", "value_a": "...", "value_b": "...", "unit": "..."},
      "security_or_compliance_impact": "...",
      "harmonization_recommendation": "...",
      "hierarchy_guidance": "...",
      "prevailing_document": null,
      "requires_hierarchy_review": true,
      "substance_summary": "...",
      "consolidation_recommendation": "...",
      "scope_difference_reason": "...",
      "verification_question": "..."
    }
  ]
}"""


def adjudicate_pairs_batch(pairs: list[dict[str, Any]], batch_size: int = 8) -> list[dict[str, Any]]:
    """Call LLM in batches to adjudicate candidate pairs."""
    if not pairs:
        return []

    results: list[dict[str, Any]] = []
    for start in range(0, len(pairs), batch_size):
        batch = pairs[start : start + batch_size]
        items_payload = []
        for c in batch:
            pa, pb = c["provision_a"], c["provision_b"]
            items_payload.append({
                "pair_id": c["pair_id"],
                "lexical_similarity": c["lexical_similarity"],
                "doc_a": {
                    "title": pa["doc_title"],
                    "location": pa["location"],
                    "hierarchy": pa.get("doc_hierarchy"),
                    "status": pa.get("doc_status"),
                    "text": pa["text"],
                },
                "doc_b": {
                    "title": pb["doc_title"],
                    "location": pb["location"],
                    "hierarchy": pb.get("doc_hierarchy"),
                    "status": pb.get("doc_status"),
                    "text": pb["text"],
                },
            })

        user_prompt = (
            "Evaluasi pasangan ketentuan berikut dan kembalikan JSON sesuai skema:\n"
            + json.dumps(items_payload, ensure_ascii=False, indent=2)
        )
        raw = call_llm(
            messages=[
                {"role": "system", "content": _ADJUDICATION_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.0,
        )
        parsed = extract_json(raw)
        batch_items = parsed.get("results", []) if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
        for item in batch_items:
            if isinstance(item, dict) and item.get("pair_id"):
                results.append(item)

    return results


def _build_clause_ref(prov: dict[str, Any]) -> dict[str, Any]:
    return {
        "doc_id": prov["doc_id"],
        "document_title": prov["doc_title"],
        "source_ref": prov["source_ref"],
        "location": prov["location"],
        "excerpt": prov["excerpt"],
        "doc_hierarchy": prov.get("doc_hierarchy"),
        "doc_status": prov.get("doc_status"),
        "effective_date": prov.get("effective_date"),
    }


def apply_conflict_guardrails(
    adjudicated: list[dict[str, Any]],
    pairs: list[dict[str, Any]],
    documents: list[dict[str, Any]],
    total_provisions: int,
) -> dict[str, Any]:
    """Enforce deterministic guardrails for Cases 13-16 and group structured output."""
    pair_map = {c["pair_id"]: c for c in pairs}

    explicit_conflicts: list[dict[str, Any]] = []
    semantic_conflicts: list[dict[str, Any]] = []
    duplications: list[dict[str, Any]] = []
    needs_verification: list[dict[str, Any]] = []
    suppressed_false_positives: list[dict[str, Any]] = []

    for item in adjudicated:
        pair_id = item.get("pair_id")
        cand = pair_map.get(pair_id)
        if not cand:
            continue
        pa = cand["provision_a"]
        pb = cand["provision_b"]
        cls = (item.get("classification") or "unrelated").strip().lower()

        base = {
            "pair_id": pair_id,
            "clause_a": _build_clause_ref(pa),
            "clause_b": _build_clause_ref(pb),
            "scope_a": item.get("scope_a") or {},
            "scope_b": item.get("scope_b") or {},
        }

        if cls == "explicit_conflict":
            param_diff = item.get("parameter_diff")
            if not isinstance(param_diff, dict) or not (param_diff.get("value_a") and param_diff.get("value_b")):
                params_a = pa["features"]["parameters"]
                params_b = pb["features"]["parameters"]
                if params_a and params_b:
                    param_diff = {
                        "parameter_name": "nilai_ketentuan",
                        "value_a": params_a[0]["raw"],
                        "value_b": params_b[0]["raw"],
                        "unit": params_a[0]["unit"],
                    }
                else:
                    param_diff = {"parameter_name": "ketentuan", "value_a": pa["excerpt"][:80], "value_b": pb["excerpt"][:80], "unit": ""}

            # Case 13 Guardrail: NEVER unilaterally pick a prevailing document without verified hierarchy & status
            hierarchy_guidance = (item.get("hierarchy_guidance") or "").strip()
            if not hierarchy_guidance:
                hierarchy_guidance = (
                    "Perlu verifikasi hierarki dokumen (misalnya Kebijakan Direksi > BPP > SOP), "
                    "status keberlakuan dokumen (berlaku vs rancangan/dicabut), dan tanggal efektif terbaru sebelum menentukan acuan yang berlaku."
                )

            explicit_conflicts.append({
                **base,
                "classification": "explicit_conflict",
                "description": (item.get("description") or "Terdapat perbedaan nilai parameter eksplisit pada cakupan yang sama.").strip(),
                "parameter_diff": param_diff,
                "harmonization_recommendation": (
                    item.get("harmonization_recommendation")
                    or "Selaraskan nilai parameter pada kedua dokumen setelah konfirmasi hierarki dan status dokumen."
                ).strip(),
                "prevailing_document": None,
                "requires_hierarchy_review": True,
                "hierarchy_guidance": hierarchy_guidance,
            })

        elif cls == "semantic_conflict":
            sec_impact = (item.get("security_or_compliance_impact") or "").strip()
            if not sec_impact:
                sec_impact = (
                    "Berisiko melemahkan pengendalian pengamanan data/akses serta menimbulkan ketidaksesuaian terhadap prinsip kepatuhan internal."
                )
            semantic_conflicts.append({
                **base,
                "classification": "semantic_conflict",
                "conflict_description": (
                    item.get("description")
                    or "Kedua ketentuan memiliki norma kewajiban/larangan yang saling bertentangan meskipun menggunakan redaksi berbeda."
                ).strip(),
                "security_or_compliance_impact": sec_impact,
                "harmonization_recommendation": (
                    item.get("harmonization_recommendation")
                    or "Lakukan harmonisasi norma agar SOP operasional selaras dengan kebijakan pengamanan data."
                ).strip(),
            })

        elif cls in ("duplication_identical", "duplication_substantive"):
            lex_sim = cand["lexical_similarity"]
            if lex_sim >= 0.85 or (cls == "duplication_identical" and lex_sim >= 0.75):
                dup_kind = "identik"
            else:
                dup_kind = "substantif"

            consolidation = (item.get("consolidation_recommendation") or "").strip()
            if not consolidation:
                consolidation = (
                    "Pertimbangkan konsolidasi ketentuan ke dalam satu dokumen induk atau gunakan mekanisme referensi silang untuk mencegah inkonsistensi di masa depan."
                )
            duplications.append({
                **base,
                "classification": cls,
                "duplication_kind": dup_kind,
                "lexical_similarity": lex_sim,
                "substance_summary": (
                    item.get("substance_summary")
                    or item.get("description")
                    or "Kedua dokumen mengatur substansi kebijakan yang sama."
                ).strip(),
                "consolidation_recommendation": consolidation,
            })

        elif cls == "not_conflict_different_scope":
            suppressed_false_positives.append({
                **base,
                "classification": "not_conflict_different_scope",
                "scope_difference_reason": (
                    item.get("scope_difference_reason")
                    or item.get("description")
                    or "Subjek, kondisi, atau pengecualian berbeda sehingga tidak saling bertentangan."
                ).strip(),
            })

        elif cls == "needs_verification":
            needs_verification.append({
                **base,
                "classification": "needs_verification",
                "status": "perlu_verifikasi",
                "description": (
                    item.get("description")
                    or "Cakupan subjek atau pengecualian belum didefinisikan secara tegas."
                ).strip(),
                "verification_question": (
                    item.get("verification_question")
                    or "Mohon konfirmasi cakupan subjek/akun yang dimaksud pada kedua ketentuan untuk memastikan apakah keduanya tumpang tindih."
                ).strip(),
            })

    return {
        "explicit_conflicts": explicit_conflicts,
        "semantic_conflicts": semantic_conflicts,
        "duplications": duplications,
        "needs_verification": needs_verification,
        "suppressed_false_positives": suppressed_false_positives,
        "summary": {
            "documents_analyzed": len(documents),
            "provisions_extracted": total_provisions,
            "candidate_pairs_evaluated": len(pairs),
            "explicit_conflicts_count": len(explicit_conflicts),
            "semantic_conflicts_count": len(semantic_conflicts),
            "duplications_count": len(duplications),
            "needs_verification_count": len(needs_verification),
            "suppressed_false_positives_count": len(suppressed_false_positives),
        },
        "documents": [
            {
                "doc_id": str(d.get("doc_id") or d.get("source_ref") or d.get("title")),
                "title": d.get("title") or d.get("doc_id"),
                "source_ref": d.get("source_ref") or d.get("doc_id"),
                "doc_hierarchy": d.get("hierarchy") or d.get("doc_hierarchy"),
                "doc_status": d.get("status") or d.get("doc_status") or "berlaku",
                "effective_date": d.get("effective_date"),
            }
            for d in documents
        ],
    }


def _load_documents_from_db(
    source_refs: list[str] | None,
    user_id: str | None,
    report_id: str | None,
) -> list[dict[str, Any]]:
    """Load internal policy documents from PG chunks/workspace_references."""
    if not user_id:
        return []

    # Prefer rag_service.fetch_document_provisions once wired in Wave 2
    if source_refs and hasattr(rag_service, "fetch_document_provisions"):
        docs = []
        for ref in source_refs:
            provs = rag_service.fetch_document_provisions(user_id, ref, report_id=report_id)
            if provs:
                first = provs[0]
                docs.append({
                    "doc_id": ref,
                    "source_ref": ref,
                    "title": first.get("judul") or ref,
                    "doc_hierarchy": first.get("doc_hierarchy"),
                    "doc_status": first.get("doc_status") or "berlaku",
                    "effective_date": first.get("effective_date"),
                    "provisions": [
                        {
                            "location": (
                                f"Pasal {p['pasal_number']}" if p.get("pasal_number")
                                else (f"Hal. {p['page_start']}" if p.get("page_start") else f"Bagian {idx}")
                            ),
                            "text": p.get("text") or "",
                        }
                        for idx, p in enumerate(provs, 1)
                    ],
                })
        return docs

    # Direct PG query fallback (safe in Wave 1 before rag_service.py is wired)
    excluded = rag_service.get_user_exclusions(user_id)
    docs_map: dict[str, dict[str, Any]] = {}
    if source_refs:
        for ref in source_refs:
            if ref in excluded:
                continue
            if ref.startswith("internal:"):
                upload_id = ref.split(":", 1)[1]
                rows = pg_service.query(
                    "SELECT id, text, judul, pasal_number, page_start, page_end "
                    "FROM chunks "
                    "WHERE visibility = 'private' AND user_id = %s::text "
                    "AND id LIKE %s "
                    "ORDER BY page_start NULLS LAST, id",
                    (str(user_id), f"internal_{upload_id}_%%"),
                )
                if rows:
                    meta = pg_service.query_one(
                        "SELECT doc_hierarchy, doc_status, effective_date::text AS effective_date "
                        "FROM workspace_references WHERE upload_id = %s AND user_id = %s::text LIMIT 1",
                        (upload_id, str(user_id)),
                    ) or {}
                    docs_map[ref] = {
                        "doc_id": ref,
                        "source_ref": ref,
                        "title": rows[0].get("judul") or ref,
                        "doc_hierarchy": meta.get("doc_hierarchy"),
                        "doc_status": meta.get("doc_status") or "berlaku",
                        "effective_date": meta.get("effective_date"),
                        "provisions": [
                            {
                                "location": (
                                    f"Pasal {r['pasal_number']}" if r.get("pasal_number")
                                    else (f"Hal. {r['page_start']}" if r.get("page_start") else f"Bagian {idx}")
                                ),
                                "text": r.get("text") or "",
                            }
                            for idx, r in enumerate(rows, 1)
                        ],
                    }
    elif report_id:
        rows = pg_service.query(
            "SELECT id, split_part(id, '_', 2) AS upload_id, text, judul, pasal_number, page_start "
            "FROM chunks "
            "WHERE visibility = 'private' AND user_id = %s::text AND report_id = %s "
            "AND id LIKE 'internal_%%' "
            "ORDER BY split_part(id, '_', 2), page_start NULLS LAST, id",
            (str(user_id), report_id),
        )
        for r in rows:
            uid = r.get("upload_id")
            ref = f"internal:{uid}"
            if ref in excluded:
                continue
            if ref not in docs_map:
                docs_map[ref] = {
                    "doc_id": ref,
                    "source_ref": ref,
                    "title": r.get("judul") or ref,
                    "doc_status": "berlaku",
                    "provisions": [],
                }
            idx = len(docs_map[ref]["provisions"]) + 1
            docs_map[ref]["provisions"].append({
                "location": (
                    f"Pasal {r['pasal_number']}" if r.get("pasal_number")
                    else (f"Hal. {r['page_start']}" if r.get("page_start") else f"Bagian {idx}")
                ),
                "text": r.get("text") or "",
            })

    return list(docs_map.values())


def analyze_policies(
    documents: list[dict[str, Any]] | None = None,
    source_refs: list[str] | None = None,
    user_id: str | None = None,
    report_id: str | None = None,
    similarity_threshold: float = 0.55,
) -> dict[str, Any]:
    """Run full Cases 13-16 conflict, duplication & scope-disambiguation pipeline."""
    resolved_docs = documents if documents is not None else _load_documents_from_db(source_refs, user_id, report_id)
    if len(resolved_docs) < 2:
        return apply_conflict_guardrails([], [], resolved_docs, 0)

    all_provisions: list[dict[str, Any]] = []
    for doc in resolved_docs:
        all_provisions.extend(segment_policy_provisions(doc))

    pairs = generate_candidate_pairs(all_provisions, similarity_threshold=similarity_threshold)
    if not pairs:
        return apply_conflict_guardrails([], [], resolved_docs, len(all_provisions))

    adjudicated = adjudicate_pairs_batch(pairs)
    return apply_conflict_guardrails(adjudicated, pairs, resolved_docs, len(all_provisions))
