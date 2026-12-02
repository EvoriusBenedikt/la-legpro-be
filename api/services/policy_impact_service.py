"""Corpus-wide regulatory change impact analysis service (Case 17).

Implements:
- Regulatory obligation decomposition from regulation text/ID/query
- Corpus-wide per-document evidence retrieval (no global 5-chunk cutoff)
- Direct vs indirect impact classification & revision priority (tinggi/sedang/rendah)
- Anti-hallucination evidence verification gate (verify_impact_evidence)
"""
from __future__ import annotations

import json
import re
from typing import Any

from services import pg_service, rag_service
from services.llm_client import call_llm, extract_json

_STOPWORDS = {
    "yang", "dan", "atau", "di", "ke", "dari", "untuk", "pada", "dengan", "dalam",
    "oleh", "sebagai", "adalah", "akan", "dapat", "harus", "wajib", "tidak", "jika",
    "apabila", "bagi", "atas", "serta", "setiap", "seluruh", "semua", "bahwa", "ini",
    "itu", "tersebut", "secara", "melalui", "berdasarkan", "sesuai", "peraturan",
    "kebijakan", "sop", "dokumen", "the", "and", "or", "of", "to", "in", "for",
}

_PRIORITY_ORDER = {"tinggi": 0, "sedang": 1, "rendah": 2}
_IMPACT_ORDER = {"direct": 0, "indirect": 1}


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower()).strip()


def _tokens(text: str) -> set[str]:
    return {
        t for t in re.findall(r"[a-z0-9]+", _normalize(text))
        if len(t) >= 3 and t not in _STOPWORDS
    }


_OBLIGATION_SYSTEM_PROMPT = """Anda adalah analis regulasi kepatuhan.
Ekstrak kewajiban/perubahan pengaturan utama dari teks regulasi yang diberikan.
Kembalikan HANYA JSON valid:
{
  "obligations": [
    {
      "obligation_id": "OBL-1",
      "topic": "ringkasan topik",
      "requirement": "kewajiban spesifik dalam regulasi",
      "keywords": ["kata", "kunci", "pencarian"],
      "regulatory_basis": "Nama Regulasi, Nomor/Tahun, Pasal/Ayat"
    }
  ]
}"""


def extract_regulatory_obligations(
    prompt_query: str = "",
    regulation_text: str | None = None,
    regulation_title: str | None = None,
    regulation_id: int | str | None = None,
    user_id: str | None = None,
) -> list[dict[str, Any]]:
    """Decompose regulatory changes into structured obligations with exact regulatory_basis."""
    source_text = (regulation_text or "").strip()
    basis_hint = (regulation_title or "").strip()

    if not source_text and regulation_id is not None:
        rows = pg_service.query(
            "SELECT text, jenis, nomor, tahun, judul, pasal_number "
            "FROM chunks WHERE doc_id = %s::text AND visibility = 'public' "
            "ORDER BY id LIMIT 20",
            (str(regulation_id),),
        )
        if rows:
            first = rows[0]
            if not basis_hint:
                basis_hint = f"{first.get('jenis') or ''} {first.get('nomor') or ''} {first.get('judul') or ''}".strip()
            source_text = "\n\n".join(
                f"[{'Pasal ' + str(r['pasal_number']) if r.get('pasal_number') else 'Ketentuan'}] {r.get('text') or ''}"
                for r in rows
            )

    if not source_text and prompt_query and user_id:
        try:
            ctx = rag_service.retrieve_contexts(
                prompt_query,
                {"id": user_id, "role": "pengguna"},
                n_results=8,
            )
            pub_chunks = [c for c in ctx if not str(c.get("id") or "").startswith("internal_")]
            if pub_chunks:
                source_text = "\n\n".join(
                    f"[{c.get('judul') or ''} {c.get('pasal_number') or ''}] {c.get('text') or ''}"
                    for c in pub_chunks
                )
        except Exception:
            pass

    if not source_text:
        source_text = prompt_query

    user_prompt = (
        f"Judul/Referensi Regulasi: {basis_hint or 'Tidak disebutkan'}\n"
        f"Pertanyaan/Konteks Analisis: {prompt_query or '-'}\n\n"
        f"Teks Regulasi:\n{source_text[:12000]}"
    )
    raw = call_llm(
        messages=[
            {"role": "system", "content": _OBLIGATION_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.0,
    )
    parsed = extract_json(raw)
    obligations = parsed.get("obligations", []) if isinstance(parsed, dict) else []
    if not obligations and prompt_query:
        obligations = [{
            "obligation_id": "OBL-1",
            "topic": basis_hint or "Perubahan Regulasi",
            "requirement": prompt_query,
            "keywords": sorted(_tokens(prompt_query))[:10],
            "regulatory_basis": basis_hint or "Regulasi Terkait",
        }]
    return obligations


def _split_inline_doc_chunks(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize an inline internal document into chunk dicts with location & text."""
    title = (doc.get("title") or doc.get("doc_id") or "Dokumen Internal").strip()
    source_ref = doc.get("source_ref") or doc.get("doc_id") or title
    chunks = doc.get("chunks")
    if isinstance(chunks, list) and chunks:
        out = []
        for idx, ch in enumerate(chunks, 1):
            text = (ch.get("text") or "").strip()
            if not text:
                continue
            loc = (
                ch.get("location")
                or (f"Pasal {ch['pasal_number']}" if ch.get("pasal_number") else None)
                or (f"Hal. {ch['page_start']}" if ch.get("page_start") else f"Bagian {idx}")
            )
            out.append({
                "document_title": title,
                "source_ref": source_ref,
                "location": loc,
                "text": text,
            })
        return out

    raw_text = (doc.get("text") or "").strip()
    if not raw_text:
        return []
    paras = [p.strip() for p in re.split(r"\n{2,}", raw_text) if p.strip()]
    return [
        {
            "document_title": title,
            "source_ref": source_ref,
            "location": f"Bagian {idx}",
            "text": p,
        }
        for idx, p in enumerate(paras, 1)
    ]


def _score_chunk_against_obligations(chunk_text: str, query_tokens: set[str], keywords: set[str]) -> float:
    ctokens = _tokens(chunk_text)
    if not ctokens:
        return 0.0
    kw_hits = len(ctokens & keywords)
    q_hits = len(ctokens & query_tokens)
    denom = max(1, min(len(query_tokens | keywords), 12))
    return (2.0 * kw_hits + q_hits) / denom


def _retrieve_candidate_docs_and_chunks(
    obligations: list[dict[str, Any]],
    prompt_query: str,
    user_id: str | None = None,
    report_id: str | None = None,
    internal_docs: list[dict[str, Any]] | None = None,
    per_doc_top_k: int = 4,
    min_score: float = 0.12,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Return (candidates_by_ref, unaffected_documents) across all accessible internal SOPs."""
    query_tokens = _tokens(prompt_query)
    keywords: set[str] = set()
    for ob in obligations:
        query_tokens |= _tokens(ob.get("topic") or "") | _tokens(ob.get("requirement") or "")
        for kw in ob.get("keywords") or []:
            keywords |= _tokens(str(kw))
    if not keywords:
        keywords = query_tokens

    candidates: dict[str, dict[str, Any]] = {}
    unaffected: list[dict[str, Any]] = []

    if internal_docs is not None:
        for doc in internal_docs:
            title = (doc.get("title") or doc.get("doc_id") or "Dokumen Internal").strip()
            source_ref = str(doc.get("source_ref") or doc.get("doc_id") or title)
            chunks = _split_inline_doc_chunks(doc)
            scored = []
            for ch in chunks:
                sc = _score_chunk_against_obligations(ch["text"], query_tokens, keywords)
                if sc >= min_score:
                    scored.append({**ch, "score": round(sc, 4)})
            scored.sort(key=lambda x: x["score"], reverse=True)
            if scored:
                candidates[source_ref] = {
                    "document_title": title,
                    "source_ref": source_ref,
                    "chunks": scored[:per_doc_top_k],
                }
            else:
                unaffected.append({
                    "document_title": title,
                    "source_ref": source_ref,
                    "reason": "Tidak ditemukan ketentuan terkait kewajiban regulasi pada dokumen ini.",
                })
        return candidates, unaffected

    if not user_id:
        return {}, []

    # Use Wave 2 rag_service helpers if available
    if hasattr(rag_service, "list_internal_policy_docs") and hasattr(rag_service, "retrieve_internal_chunks_by_document"):
        all_docs = rag_service.list_internal_policy_docs(user_id, report_id=report_id)
        queries = [prompt_query] + [
            f"{ob.get('topic', '')} {ob.get('requirement', '')}".strip()
            for ob in obligations
        ]
        grouped = rag_service.retrieve_internal_chunks_by_document(
            [q for q in queries if q],
            user_id=user_id,
            report_id=report_id,
            per_doc_top_k=per_doc_top_k,
            min_score=min_score,
        )
        for doc in all_docs:
            ref = doc["source_ref"]
            hits = grouped.get(ref, [])
            if hits:
                candidates[ref] = {
                    "document_title": doc["title"],
                    "source_ref": ref,
                    "chunks": [
                        {
                            "document_title": doc["title"],
                            "source_ref": ref,
                            "location": (
                                f"Pasal {h['pasal_number']}" if h.get("pasal_number")
                                else (f"Hal. {h['page_start']}" if h.get("page_start") else "Bagian Terkait")
                            ),
                            "text": h.get("text") or "",
                        }
                        for h in hits
                    ],
                }
            else:
                unaffected.append({
                    "document_title": doc["title"],
                    "source_ref": ref,
                    "reason": "Tidak ditemukan ketentuan terkait kewajiban regulasi pada dokumen ini.",
                })
        return candidates, unaffected

    # Wave 1 DB fallback: query private internal_* chunks grouped by upload_id
    excluded = rag_service.get_user_exclusions(user_id)
    sql = (
        "SELECT id, split_part(id, '_', 2) AS upload_id, text, judul, pasal_number, page_start "
        "FROM chunks WHERE visibility = 'private' AND user_id = %s::text AND id LIKE 'internal_%%' "
    )
    params: list[Any] = [str(user_id)]
    if report_id:
        sql += "AND report_id = %s "
        params.append(report_id)
    sql += "ORDER BY split_part(id, '_', 2), page_start NULLS LAST, id"
    rows = pg_service.query(sql, tuple(params))

    by_ref: dict[str, dict[str, Any]] = {}
    for r in rows:
        uid = r.get("upload_id")
        ref = f"internal:{uid}"
        if ref in excluded:
            continue
        title = (r.get("judul") or ref).strip()
        if ref not in by_ref:
            by_ref[ref] = {"document_title": title, "source_ref": ref, "chunks": []}
        by_ref[ref]["chunks"].append({
            "document_title": title,
            "source_ref": ref,
            "location": (
                f"Pasal {r['pasal_number']}" if r.get("pasal_number")
                else (f"Hal. {r['page_start']}" if r.get("page_start") else "Bagian Terkait")
            ),
            "text": r.get("text") or "",
        })

    for ref, doc_entry in by_ref.items():
        scored = []
        for ch in doc_entry["chunks"]:
            sc = _score_chunk_against_obligations(ch["text"], query_tokens, keywords)
            if sc >= min_score:
                scored.append({**ch, "score": round(sc, 4)})
        scored.sort(key=lambda x: x["score"], reverse=True)
        if scored:
            candidates[ref] = {
                "document_title": doc_entry["document_title"],
                "source_ref": ref,
                "chunks": scored[:per_doc_top_k],
            }
        else:
            unaffected.append({
                "document_title": doc_entry["document_title"],
                "source_ref": ref,
                "reason": "Tidak ditemukan ketentuan terkait kewajiban regulasi pada dokumen ini.",
            })
    return candidates, unaffected


_IMPACT_ASSESS_SYSTEM_PROMPT = """Anda adalah analis kepatuhan kebijakan internal.
Evaluasi apakah dokumen SOP/BPP internal berikut TERDAMPAK oleh kewajiban regulasi baru.

ATURAN KETAT (ANTI-HALUSINASI):
1. Hanya nyatakan `impacted: true` jika potongan teks SOP yang diberikan benar-benar menunjukkan keterkaitan langsung (`direct`) atau tidak langsung (`indirect`).
2. `direct`: SOP secara langsung mengatur objek/proses yang diubah oleh regulasi (misal: inventarisasi/klasifikasi aset atau secure disposal yang belum sesuai).
3. `indirect`: SOP tidak mengatur aturan inti secara langsung, namun bergantung pada/menyinggung proses terkait (misal: serah terima aset, decommissioning, pengadaan/vendor hardware).
4. WAJIB kutip `evidence_excerpt` secara verbatim dari teks SOP yang diberikan. JANGAN mengarang kutipan atau mengklaim dampak tanpa bukti teks.
5. Tentukan `revision_priority`: `"tinggi"` | `"sedang"` | `"rendah"`.

Kembalikan HANYA JSON valid:
{
  "impacted": true,
  "impact_type": "direct | indirect",
  "internal_section": "Bab/Pasal/Halaman",
  "current_condition": "ringkasan kondisi saat ini di SOP",
  "evidence_excerpt": "kutipan verbatim dari teks SOP",
  "required_changes": "perubahan spesifik yang diperlukan",
  "revision_priority": "tinggi | sedang | rendah",
  "priority_rationale": "alasan penetapan prioritas",
  "regulatory_basis": "Nama Regulasi & Pasal"
}"""


def assess_sop_impacts(
    obligations: list[dict[str, Any]],
    candidates: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Assess each candidate SOP against regulatory obligations using grounded chunks."""
    assessments: list[dict[str, Any]] = []
    obligations_json = json.dumps(obligations, ensure_ascii=False, indent=2)

    for ref, entry in candidates.items():
        chunks_text = "\n\n".join(
            f"[{ch['location']}]\n{ch['text']}"
            for ch in entry["chunks"]
        )
        user_prompt = (
            f"Kewajiban Regulasi:\n{obligations_json}\n\n"
            f"Dokumen Internal: {entry['document_title']} (source_ref: {ref})\n"
            f"Potongan Teks SOP:\n{chunks_text}"
        )
        raw = call_llm(
            messages=[
                {"role": "system", "content": _IMPACT_ASSESS_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.0,
        )
        parsed = extract_json(raw)
        if not isinstance(parsed, dict) or not parsed.get("impacted"):
            continue

        impact_type = (parsed.get("impact_type") or "indirect").strip().lower()
        if impact_type not in ("direct", "indirect"):
            impact_type = "indirect"
        priority = (parsed.get("revision_priority") or "sedang").strip().lower()
        if priority not in ("tinggi", "sedang", "rendah"):
            priority = "sedang"

        assessments.append({
            "document_title": parsed.get("document_title") or entry["document_title"],
            "source_ref": parsed.get("source_ref") or ref,
            "impact_type": impact_type,
            "internal_section": (parsed.get("internal_section") or entry["chunks"][0]["location"]).strip(),
            "current_condition": (parsed.get("current_condition") or "").strip(),
            "evidence_excerpt": (parsed.get("evidence_excerpt") or "").strip(),
            "required_changes": (parsed.get("required_changes") or "").strip(),
            "revision_priority": priority,
            "priority_rationale": (parsed.get("priority_rationale") or "").strip(),
            "regulatory_basis": (
                parsed.get("regulatory_basis")
                or (obligations[0].get("regulatory_basis") if obligations else "Regulasi Terkait")
            ).strip(),
        })

    return assessments


def verify_impact_evidence(
    assessments: list[dict[str, Any]],
    candidates: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Anti-hallucination gate: verify every impacted SOP & excerpt against retrieved chunks."""
    by_title = {
        _normalize(v["document_title"]): k
        for k, v in candidates.items()
    }

    verified: list[dict[str, Any]] = []
    dropped = 0

    for item in assessments:
        ref = item.get("source_ref")
        if ref not in candidates:
            ref = by_title.get(_normalize(item.get("document_title") or ""))
        if not ref or ref not in candidates:
            dropped += 1
            continue

        excerpt = _normalize(item.get("evidence_excerpt") or "")
        if not excerpt or len(excerpt) < 8:
            dropped += 1
            continue

        chunks = candidates[ref]["chunks"]
        excerpt_toks = _tokens(excerpt)
        matched = False
        for ch in chunks:
            norm_chunk = _normalize(ch["text"])
            if excerpt in norm_chunk:
                matched = True
                break
            chunk_toks = _tokens(norm_chunk)
            if excerpt_toks:
                overlap = len(excerpt_toks & chunk_toks) / len(excerpt_toks)
                if overlap >= 0.50:
                    matched = True
                    break

        if not matched:
            dropped += 1
            continue

        verified.append({
            **item,
            "source_ref": ref,
            "document_title": candidates[ref]["document_title"],
        })

    verified.sort(
        key=lambda x: (
            _PRIORITY_ORDER.get(x.get("revision_priority", "sedang"), 1),
            _IMPACT_ORDER.get(x.get("impact_type", "indirect"), 1),
            x.get("document_title", ""),
        )
    )
    return verified, dropped


def run_impact_analysis(
    prompt_query: str = "",
    regulation_id: int | str | None = None,
    regulation_text: str | None = None,
    regulation_title: str | None = None,
    user_id: str | None = None,
    report_id: str | None = None,
    internal_docs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run full Case 17 corpus-wide regulatory impact analysis."""
    obligations = extract_regulatory_obligations(
        prompt_query=prompt_query,
        regulation_text=regulation_text,
        regulation_title=regulation_title,
        regulation_id=regulation_id,
        user_id=user_id,
    )
    candidates, unaffected = _retrieve_candidate_docs_and_chunks(
        obligations=obligations,
        prompt_query=prompt_query,
        user_id=user_id,
        report_id=report_id,
        internal_docs=internal_docs,
    )
    raw_assessments = assess_sop_impacts(obligations, candidates)
    impacted, dropped_count = verify_impact_evidence(raw_assessments, candidates)

    # Any candidate that was evaluated and deemed not impacted belongs in unaffected_documents
    impacted_refs = {item["source_ref"] for item in impacted}
    for ref, entry in candidates.items():
        if ref not in impacted_refs:
            unaffected.append({
                "document_title": entry["document_title"],
                "source_ref": ref,
                "reason": "Tidak terdapat dampak substantif terhadap kewajiban regulasi baru.",
            })

    total_docs = len(impacted) + len(unaffected)
    return {
        "obligations": obligations,
        "impacted_documents": impacted,
        "unaffected_documents": unaffected,
        "dropped_unverified_count": dropped_count,
        "summary": {
            "total_internal_documents": total_docs,
            "candidate_documents_evaluated": len(candidates),
            "impacted_count": len(impacted),
            "direct_impact_count": sum(1 for d in impacted if d["impact_type"] == "direct"),
            "indirect_impact_count": sum(1 for d in impacted if d["impact_type"] == "indirect"),
            "high_priority_count": sum(1 for d in impacted if d["revision_priority"] == "tinggi"),
            "medium_priority_count": sum(1 for d in impacted if d["revision_priority"] == "sedang"),
            "low_priority_count": sum(1 for d in impacted if d["revision_priority"] == "rendah"),
            "unaffected_count": len(unaffected),
            "dropped_unverified_count": dropped_count,
        },
    }
