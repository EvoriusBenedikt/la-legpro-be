"""External regulation analysis, quote verification, cross-reference expansion, and anti-hallucination guards (Cases 1-7)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import difflib
import re
from typing import Any, Optional

from services import pg_service
from services.scraper.canonicalizer import (
    build_canonical_key,
    normalize_jenis,
    normalize_nomor_tahun,
    resolve_effective_status,
)

# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class ArticleRef:
    jenis: Optional[str] = None
    nomor: Optional[str] = None
    tahun: Optional[int] = None
    pasal: Optional[str] = None
    ayat: Optional[str] = None
    raw_text: str = ""


@dataclass
class RegQueryPlan:
    intents: set[str] = field(default_factory=set)
    article_refs: list[ArticleRef] = field(default_factory=list)
    quoted_text: Optional[str] = None
    retrieval_opts: dict[str, Any] = field(default_factory=dict)


@dataclass
class QuoteDiffResult:
    verdict: str  # "SESUAI" | "TIDAK_SESUAI" | "TIDAK_DITEMUKAN"
    match_ratio: float
    claimed_ref: Optional[str] = None
    matched_ref: Optional[str] = None
    original_text: Optional[str] = None
    differences: list[str] = field(default_factory=list)
    source_chunk: Optional[dict[str, Any]] = None


@dataclass
class MissingArticleCheck:
    requested_ref: str
    found: bool
    doc_found: bool
    available_pasal: list[str] = field(default_factory=list)
    related_chunks: list[dict[str, Any]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Regex patterns for intent & reference extraction
# ---------------------------------------------------------------------------

_INTENT_PATTERNS: dict[str, re.Pattern[str]] = {
    "topic_search": re.compile(
        r"\b(carikan\s+seluruh|seluruh\s+ketentuan|daftar\s+regulasi|"
        r"peraturan\b.*\bberkaitan|ketentuan\s+regulator)\b",
        re.IGNORECASE,
    ),
    "verbatim_quote": re.compile(
        r"\b(kutipan\s+asli|kutipan\s+persis|bunyi\s+pasal|teks\s+asli|"
        r"verbatim|salinan\s+pasal)\b",
        re.IGNORECASE,
    ),
    "quote_verification": re.compile(
        r"\b(apakah|cek|periksa|verifikasi)\b.*\b(kutipan|bunyi|sesuai\s+dengan\s+regulasi)\b",
        re.IGNORECASE | re.DOTALL,
    ),
    "exception_interpretation": re.compile(
        r"\b(pengecualian|tanpa\s+pengecualian|dikecualikan|"
        r"berlaku\s+untuk\s+seluruh|syarat\b.*\bketentuan|keterkaitan\s+antar.?pasal)\b",
        re.IGNORECASE,
    ),
    "version_comparison": re.compile(
        r"\b(versi\s+lama|versi\s+baru|perubahan\s+ketentuan|"
        r"perbedaan\s+antara\b.*\bregulasi|sebelum\s+dan\s+sesudah)\b|"
        r"\b(bandingkan|perbandingan)\b.*\b(regulasi|peraturan|pojk|pbi|padk|padg|uu|pp|perpres|seojk|ketentuan|versi)\b",
        re.IGNORECASE,
    ),
    "cross_regulation": re.compile(
        r"\b(gabungkan\s+seluruh|lintas\s+regulasi|konsolidasi\b.*\bkewajiban|"
        r"beberapa\s+regulasi|lebih\s+dari\s+satu\s+regulasi)\b",
        re.IGNORECASE,
    ),
}

_VERIFY_QUESTION_RE = re.compile(
    r"\b(apakah|cek|periksa|verifikasi|benar|sesuai|tepat|salah|akurat)\b",
    re.IGNORECASE,
)

_REG_MENTION_RE = re.compile(
    r"\b(PADK|PADG|POJK|SEOJK|PBI|SEBI|UU|PP|PERPRES|PERPPU|KEPPRES|INPRES|"
    r"PMK|KMK|PERMA|PLPS|PERMEN\w*)\s+"
    r"(?:Nomor|No\.?)?\s*(\d+[A-Za-z0-9./-]*)\s*"
    r"(?:Tahun|/)\s*((?:19|20)\d{2})\b",
    re.IGNORECASE,
)

_PASAL_AYAT_RE = re.compile(
    r"\bPasal\s+(\d+[A-Za-z]?)(?:\s+Ayat\s*\(?(\d+)\)?)?",
    re.IGNORECASE,
)

_CROSS_REF_PASAL_RE = re.compile(
    r"(?:sebagaimana\s+dimaksud\s+(?:pada|dalam)|dikecualikan\s+.*?\bpada|\bPasal)\s+(\d+[A-Za-z]?)",
    re.IGNORECASE,
)

_MODALITY_KEYWORDS = (
    "paling lambat",
    "paling sedikit",
    "wajib",
    "harus",
    "dilarang",
    "dapat",
    "kecuali",
    "tidak",
)


def _extract_quoted_text(query: str) -> Optional[str]:
    if not query:
        return None
    # 1. Double or smart quotes
    m_quote = re.search(r'["“]([^"”]{12,})["”]', query, re.DOTALL)
    if m_quote:
        return m_quote.group(1).strip()
    # 2. Markdown blockquote lines (> ...)
    bq_lines = [
        line.lstrip("> ").strip()
        for line in query.splitlines()
        if line.strip().startswith(">")
    ]
    bq_text = " ".join(l for l in bq_lines if l)
    if len(bq_text) >= 12:
        return bq_text
    # 3. Explicit "kutipan:" prefix
    m_prefix = re.search(r"\bkutipan\s*:\s*(.+)$", query, re.IGNORECASE | re.DOTALL)
    if m_prefix:
        candidate = m_prefix.group(1).strip().strip('"“”')
        if len(candidate) >= 12:
            return candidate
    return None


def _extract_article_refs(query: str) -> list[ArticleRef]:
    if not query:
        return []
    reg_matches = list(_REG_MENTION_RE.finditer(query))
    pasal_matches = list(_PASAL_AYAT_RE.finditer(query))

    refs: list[ArticleRef] = []
    used_regs: set[int] = set()

    for pm in pasal_matches:
        pasal_num = pm.group(1)
        ayat_num = pm.group(2)
        best_reg_idx: Optional[int] = None
        best_dist = 10**9
        for idx, rm in enumerate(reg_matches):
            # Measure character distance between Pasal mention and regulation mention
            dist = min(abs(pm.start() - rm.end()), abs(rm.start() - pm.end()))
            if dist < best_dist:
                best_dist = dist
                best_reg_idx = idx

        if best_reg_idx is not None and best_dist <= 120:
            rm = reg_matches[best_reg_idx]
            used_regs.add(best_reg_idx)
            norm_j = normalize_jenis(rm.group(1))
            norm_n, norm_t = normalize_nomor_tahun(rm.group(2), int(rm.group(3)))
            refs.append(
                ArticleRef(
                    jenis=norm_j,
                    nomor=norm_n,
                    tahun=norm_t,
                    pasal=pasal_num,
                    ayat=ayat_num,
                    raw_text=f"Pasal {pasal_num}"
                    + (f" Ayat ({ayat_num})" if ayat_num else "")
                    + f" {norm_j} {norm_n} Tahun {norm_t}",
                )
            )
        else:
            refs.append(
                ArticleRef(
                    pasal=pasal_num,
                    ayat=ayat_num,
                    raw_text=pm.group(0).strip(),
                )
            )

    for idx, rm in enumerate(reg_matches):
        if idx in used_regs:
            continue
        norm_j = normalize_jenis(rm.group(1))
        norm_n, norm_t = normalize_nomor_tahun(rm.group(2), int(rm.group(3)))
        refs.append(
            ArticleRef(
                jenis=norm_j,
                nomor=norm_n,
                tahun=norm_t,
                raw_text=rm.group(0).strip(),
            )
        )
    return refs


def analyze_regulation_query(query: str) -> RegQueryPlan:
    """Classify external regulation query intents, extract references/quotes, and compute retrieval options."""
    q = (query or "").strip()
    intents: set[str] = set()

    for name, pattern in _INTENT_PATTERNS.items():
        if pattern.search(q):
            intents.add(name)

    quoted_text = _extract_quoted_text(q)
    if quoted_text and len(quoted_text) >= 25 and _VERIFY_QUESTION_RE.search(q):
        intents.add("quote_verification")

    article_refs = _extract_article_refs(q)

    retrieval_opts: dict[str, Any] = {}
    if "topic_search" in intents or "cross_regulation" in intents:
        retrieval_opts.update({"hybrid_cag": False, "n_results": 12, "per_doc_cap": 3})
    if "exception_interpretation" in intents:
        retrieval_opts.setdefault("hybrid_cag", False)
        retrieval_opts["n_results"] = max(retrieval_opts.get("n_results", 0), 10)
        retrieval_opts.setdefault("per_doc_cap", 5)
    if (
        "verbatim_quote" in intents
        or "quote_verification" in intents
        or any(r.pasal for r in article_refs)
    ):
        retrieval_opts["hybrid_cag"] = False
        retrieval_opts["n_results"] = max(retrieval_opts.get("n_results", 0), 8)
        retrieval_opts["include_inactive"] = True
    if "version_comparison" in intents:
        retrieval_opts["hybrid_cag"] = False
        retrieval_opts["n_results"] = max(retrieval_opts.get("n_results", 0), 12)
        retrieval_opts.setdefault("per_doc_cap", 4)
        retrieval_opts["include_inactive"] = True

    return RegQueryPlan(
        intents=intents,
        article_refs=article_refs,
        quoted_text=quoted_text,
        retrieval_opts=retrieval_opts,
    )


# ---------------------------------------------------------------------------
# Deterministic Quote Verification (Case 3)
# ---------------------------------------------------------------------------


def _normalize_for_diff(text: str) -> str:
    txt = (text or "").lower()
    txt = re.sub(r"[^\w\s]", " ", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt


def _extract_modality_counts(norm_text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    padded = f" {norm_text} "
    for kw in _MODALITY_KEYWORDS:
        counts[kw] = len(re.findall(rf"(?<!\w){re.escape(kw)}(?!\w)", padded))
    return counts


def _extract_numbers(norm_text: str) -> list[str]:
    return re.findall(r"\b\d+(?:[.,]\d+)?\b", norm_text)


def _chunk_matches_pasal(chunk: dict[str, Any], pasal: str) -> bool:
    p_clean = str(pasal).strip().lower()
    chunk_pasal = str(chunk.get("pasal_number") or "").strip().lower()
    if chunk_pasal == p_clean or re.search(rf"\b{re.escape(p_clean)}\b", chunk_pasal):
        return True
    txt = str(chunk.get("text") or "")
    return bool(re.search(rf"\bPasal\s+{re.escape(pasal)}\b", txt, re.IGNORECASE))


def _chunk_matches_ayat(chunk: dict[str, Any], ayat: str) -> bool:
    txt = str(chunk.get("text") or "")
    return bool(
        re.search(
            rf"(?:^|\n|\s)\({re.escape(str(ayat))}\)\s|ayat\s*\(?{re.escape(str(ayat))}\)?",
            txt,
            re.IGNORECASE,
        )
    )


def verify_user_quote(
    quoted_text: str,
    candidates: list[dict[str, Any]],
    claimed_pasal: Optional[str] = None,
    claimed_ayat: Optional[str] = None,
) -> QuoteDiffResult:
    """Deterministically compare a user-supplied quote against retrieved canonical regulation chunks."""
    claimed_ref = None
    if claimed_pasal:
        claimed_ref = f"Pasal {claimed_pasal}" + (f" Ayat ({claimed_ayat})" if claimed_ayat else "")

    norm_quote = _normalize_for_diff(quoted_text)
    if not norm_quote or not candidates:
        return QuoteDiffResult(
            verdict="TIDAK_DITEMUKAN",
            match_ratio=0.0,
            claimed_ref=claimed_ref,
            differences=["Tidak ada naskah sumber yang cocok untuk memverifikasi kutipan."],
        )

    best_chunk: Optional[dict[str, Any]] = None
    best_ratio = 0.0
    best_norm_src = ""

    # Score every candidate chunk; give slight tie-breaker preference to matching claimed_pasal
    for ch in candidates:
        raw_src = str(ch.get("text") or ch.get("window_context") or "")
        norm_src = _normalize_for_diff(raw_src)
        if not norm_src:
            continue
        # Compare against full normalized source and also best sliding window if source is longer
        ratio = difflib.SequenceMatcher(None, norm_quote, norm_src).ratio()
        if len(norm_src) > len(norm_quote) * 1.3:
            q_words = norm_quote.split()
            s_words = norm_src.split()
            win = max(len(q_words), 1)
            step = max(1, win // 4)
            for start in range(0, max(1, len(s_words) - win + 1), step):
                sub = " ".join(s_words[start : start + win + 4])
                r = difflib.SequenceMatcher(None, norm_quote, sub).ratio()
                if r > ratio:
                    ratio = r

        bonus = 0.02 if (claimed_pasal and _chunk_matches_pasal(ch, claimed_pasal)) else 0.0
        if (ratio + bonus) > best_ratio or best_chunk is None:
            best_ratio = min(1.0, ratio)
            best_chunk = ch
            best_norm_src = norm_src

    if best_chunk is None or best_ratio < 0.35:
        return QuoteDiffResult(
            verdict="TIDAK_DITEMUKAN",
            match_ratio=round(best_ratio, 4),
            claimed_ref=claimed_ref,
            differences=["Kutipan tidak ditemukan atau terlalu berbeda dari teks regulasi yang tersedia."],
        )

    matched_pasal = str(best_chunk.get("pasal_number") or "").strip()
    if not matched_pasal:
        m_p = re.search(r"\bPasal\s+(\d+[A-Za-z]?)\b", str(best_chunk.get("text") or ""), re.IGNORECASE)
        if m_p:
            matched_pasal = m_p.group(1)
    matched_ref = f"Pasal {matched_pasal}" if matched_pasal else None

    differences: list[str] = []

    # 1. Check Pasal / Ayat mismatch
    if claimed_pasal and not _chunk_matches_pasal(best_chunk, claimed_pasal):
        differences.append(
            f"Nomor Pasal tidak sesuai: kutipan mengklaim Pasal {claimed_pasal}, "
            f"sedangkan teks asli berada pada {matched_ref or 'pasal lain'}."
        )
    if claimed_ayat and not _chunk_matches_ayat(best_chunk, claimed_ayat):
        differences.append(
            f"Nomor Ayat ({claimed_ayat}) tidak ditemukan pada naskah sumber yang cocok."
        )

    # 2. Compare against canonical source (stripping leading "Pasal X (Y)" header if quote omits it)
    compared_src = best_norm_src
    if not norm_quote.startswith("pasal "):
        compared_src = re.sub(r"^pasal\s+\d+[a-z]?(?:\s+\d+)?\s+", "", compared_src)

    compared_ratio = difflib.SequenceMatcher(None, norm_quote, compared_src).ratio()
    is_exact = norm_quote == compared_src or compared_ratio >= 0.98

    if not is_exact:
        q_mods = _extract_modality_counts(norm_quote)
        s_mods = _extract_modality_counts(compared_src)
        for kw in _MODALITY_KEYWORDS:
            if q_mods[kw] != s_mods[kw]:
                differences.append(
                    f"Perubahan kata kunci kewajiban/modalitas '{kw}': "
                    f"kutipan={q_mods[kw]}x, naskah asli={s_mods[kw]}x."
                )

        q_nums = _extract_numbers(norm_quote)
        s_nums = _extract_numbers(compared_src)
        if q_nums != s_nums and (set(q_nums) != set(s_nums)):
            differences.append(
                f"Perbedaan angka/durasi: kutipan={q_nums or ['(kosong)']}, naskah asli={s_nums or ['(kosong)']}."
            )

        q_words = norm_quote.split()
        s_words = compared_src.split()
        sm = difflib.SequenceMatcher(None, s_words, q_words)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                continue
            orig_frag = " ".join(s_words[i1:i2])
            user_frag = " ".join(q_words[j1:j2])
            if tag == "replace":
                differences.append(f"Penggantian frasa: asli '{orig_frag}' -> kutipan '{user_frag}'.")
            elif tag == "delete":
                differences.append(f"Frasa dihilangkan dari naskah asli: '{orig_frag}'.")
            elif tag == "insert":
                differences.append(f"Frasa tambahan tidak ada di naskah asli: '{user_frag}'.")

    # Exact match requires high similarity AND zero structural/modality/pasal diffs
    final_ratio = max(best_ratio, compared_ratio)
    if is_exact and not differences:
        verdict = "SESUAI"
    else:
        verdict = "TIDAK_SESUAI"
        if not differences:
            differences.append(
                f"Teks kutipan berbeda secara redaksional (rasio kemiripan {final_ratio:.2%})."
            )

    return QuoteDiffResult(
        verdict=verdict,
        match_ratio=round(final_ratio, 4),
        claimed_ref=claimed_ref,
        matched_ref=matched_ref,
        original_text=str(best_chunk.get("text") or ""),
        differences=differences,
        source_chunk=best_chunk,
    )


# ---------------------------------------------------------------------------
# DB Enrichment: Exact Article Lookup, Cross-Refs, Version Pairs (Cases 2,4,5,7)
# ---------------------------------------------------------------------------


def _resolve_doc_rows(ref: ArticleRef, excluded: set[str]) -> list[dict[str, Any]]:
    if not (ref.jenis and ref.nomor):
        return []
    canon_key = build_canonical_key(ref.jenis, ref.nomor, ref.tahun)
    try:
        rows = pg_service.query(
            "SELECT id, jenis, nomor, tahun, judul, local_path, legal_status, "
            "effective_date, promulgation_date, status_note, detail_url, canonical_key "
            "FROM regulations "
            "WHERE canonical_key = %s "
            "   OR (UPPER(jenis) = UPPER(%s) AND nomor ILIKE %s "
            "       AND (%s::int IS NULL OR tahun = %s)) "
            "LIMIT 5",
            (canon_key, ref.jenis, f"%{ref.nomor}%", ref.tahun, ref.tahun),
        )
    except Exception:
        return []
    return [r for r in rows if f"reg:{r['id']}" not in excluded]


def _format_chunk_row(row: dict[str, Any], reg_meta: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    out = dict(row)
    if reg_meta:
        out.setdefault("jenis", reg_meta.get("jenis"))
        out.setdefault("nomor", reg_meta.get("nomor"))
        out.setdefault("judul", reg_meta.get("judul"))
        out["legal_status"] = resolve_effective_status(
            reg_meta.get("legal_status"),
            reg_meta.get("effective_date"),
        )
        out["effective_date"] = (
            str(reg_meta["effective_date"])[:10] if reg_meta.get("effective_date") else None
        )
        out["promulgation_date"] = (
            str(reg_meta["promulgation_date"])[:10] if reg_meta.get("promulgation_date") else None
        )
        out["status_note"] = reg_meta.get("status_note")
        out["detail_url"] = reg_meta.get("detail_url")
        out["canonical_key"] = reg_meta.get("canonical_key")
        if reg_meta.get("local_path") and not out.get("filename"):
            import os
            out["filename"] = os.path.basename(str(reg_meta["local_path"]))
    return out


def expand_intra_doc_cross_references(
    contexts: list[dict[str, Any]],
    current_user: Optional[dict[str, Any]] = None,
    excluded: Optional[set[str]] = None,
    max_added: int = 6,
) -> list[dict[str, Any]]:
    """Fetch referenced Pasal and exception/scope clauses from the same doc_id (Case 4)."""
    if not contexts:
        return contexts

    excl = excluded or set()
    existing_ids = {str(c.get("id")) for c in contexts if c.get("id") is not None}
    added: list[dict[str, Any]] = []

    top_docs: dict[str, list[str]] = {}
    for ch in contexts[:3]:
        doc_id = ch.get("doc_id")
        if not doc_id:
            continue
        doc_key = str(doc_id)
        if f"reg:{doc_key}" in excl:
            continue
        refs = _CROSS_REF_PASAL_RE.findall(str(ch.get("text") or ch.get("window_context") or ""))
        top_docs.setdefault(doc_key, [])
        for r in refs:
            if r not in top_docs[doc_key]:
                top_docs[doc_key].append(r)

    for doc_key, ref_pasals in top_docs.items():
        if len(added) >= max_added:
            break
        try:
            # Fetch referenced pasal chunks + exception/scope clauses in same doc_id
            pasal_patterns = [rf"\mPasal\s+{re.escape(p)}\M" for p in ref_pasals[:5]]
            rows = pg_service.query(
                "SELECT id, doc_id, text, window_context, jenis, nomor, sektor, judul, "
                "pasal_number, page_start, page_end "
                "FROM chunks "
                "WHERE doc_id = %s::text "
                "  AND ("
                "    pasal_number = ANY(%s::text[]) "
                "    OR text ~* '(dikecualikan|kecuali|tidak berlaku bagi|ruang lingkup)' "
                "    OR (%s::text <> '' AND text ~* %s)"
                "  ) "
                "LIMIT %s",
                (
                    doc_key,
                    ref_pasals[:5],
                    "|".join(pasal_patterns),
                    "|".join(pasal_patterns) if pasal_patterns else "$^",
                    max_added - len(added) + 3,
                ),
            )
        except Exception:
            rows = []

        for r in rows:
            rid = str(r.get("id"))
            if rid in existing_ids:
                continue
            existing_ids.add(rid)
            ch_dict = dict(r)
            ch_dict["cross_ref_expanded"] = True
            added.append(ch_dict)
            if len(added) >= max_added:
                break

    return list(contexts) + added


def expand_version_pairs(
    contexts: list[dict[str, Any]],
    article_refs: list[ArticleRef],
    current_user: Optional[dict[str, Any]] = None,
    excluded: Optional[set[str]] = None,
    query: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Query regulation_relations to pair amended/repealed versions (Case 5)."""
    excl = excluded or set()
    doc_ids: list[int] = []
    seen_str_ids: set[str] = set()

    for ch in contexts:
        did = str(ch.get("doc_id") or "").strip()
        if did.isdigit() and did not in seen_str_ids:
            seen_str_ids.add(did)
            doc_ids.append(int(did))

    for ref in article_refs:
        for reg_row in _resolve_doc_rows(ref, excl):
            did = str(reg_row["id"])
            if did.isdigit() and did not in seen_str_ids:
                seen_str_ids.add(did)
                doc_ids.append(int(did))

    if not doc_ids:
        return contexts, []

    try:
        relations = pg_service.query(
            "SELECT source_regulation_id, source_canonical_key, "
            "       target_regulation_id, target_canonical_key, relation_type, note "
            "FROM regulation_relations "
            "WHERE source_regulation_id = ANY(%s::int[]) "
            "   OR target_regulation_id = ANY(%s::int[])",
            (doc_ids, doc_ids),
        )
    except Exception:
        relations = []

    missing_ids: list[int] = []
    for rel in relations:
        for col in ("source_regulation_id", "target_regulation_id"):
            val = rel.get(col)
            if val is not None and str(val) not in seen_str_ids and f"reg:{val}" not in excl:
                seen_str_ids.add(str(val))
                missing_ids.append(int(val))

    existing_chunk_ids = {str(c.get("id")) for c in contexts if c.get("id") is not None}
    added_chunks: list[dict[str, Any]] = []

    if missing_ids:
        try:
            reg_rows = pg_service.query(
                "SELECT id, jenis, nomor, tahun, judul, local_path, legal_status, "
                "effective_date, promulgation_date, status_note, detail_url, canonical_key "
                "FROM regulations WHERE id = ANY(%s::int[])",
                (missing_ids,),
            )
            reg_map = {str(r["id"]): r for r in reg_rows}
            chunk_rows = pg_service.query(
                "SELECT id, doc_id, text, window_context, jenis, nomor, sektor, judul, "
                "pasal_number, page_start, page_end "
                "FROM chunks WHERE doc_id = ANY(%s::text[]) "
                "LIMIT 6",
                ([str(mid) for mid in missing_ids],),
            )
            for cr in chunk_rows:
                cid = str(cr.get("id"))
                if cid in existing_chunk_ids:
                    continue
                existing_chunk_ids.add(cid)
                added_chunks.append(_format_chunk_row(cr, reg_map.get(str(cr.get("doc_id")))))
        except Exception:
            pass

    return list(contexts) + added_chunks, [dict(r) for r in relations]


def enrich_contexts_for_plan(
    plan: RegQueryPlan,
    contexts: list[dict[str, Any]],
    current_user: Optional[dict[str, Any]] = None,
    excluded: Optional[set[str]] = None,
    query: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run deterministic enrichment steps for Cases 1-7 and return (contexts, analysis_meta)."""
    excl = excluded or set()
    working_contexts = list(contexts)
    existing_ids = {str(c.get("id")) for c in working_contexts if c.get("id") is not None}

    missing_checks: list[MissingArticleCheck] = []
    exact_matches: list[str] = []

    # 1. Exact article lookup & missing-article guard (Cases 2, 3, 7)
    for ref in plan.article_refs:
        if not ref.pasal:
            continue

        reg_rows = _resolve_doc_rows(ref, excl) if (ref.jenis and ref.nomor) else []
        doc_found = bool(reg_rows)
        found_chunks: list[dict[str, Any]] = []
        available_pasal: list[str] = []

        if reg_rows:
            reg_map = {str(r["id"]): r for r in reg_rows}
            doc_id_strs = list(reg_map.keys())
            try:
                rows = pg_service.query(
                    "SELECT id, doc_id, text, window_context, jenis, nomor, sektor, judul, "
                    "pasal_number, page_start, page_end "
                    "FROM chunks "
                    "WHERE doc_id = ANY(%s::text[]) "
                    "  AND (pasal_number ILIKE %s OR text ~* %s) "
                    "LIMIT 5",
                    (doc_id_strs, ref.pasal, rf"\mPasal\s+{re.escape(ref.pasal)}\M"),
                )
            except Exception:
                rows = []

            for r in rows:
                formatted = _format_chunk_row(r, reg_map.get(str(r.get("doc_id"))))
                if ref.ayat and not _chunk_matches_ayat(formatted, ref.ayat):
                    continue
                found_chunks.append(formatted)

            if not found_chunks:
                try:
                    avail_rows = pg_service.query(
                        "SELECT DISTINCT pasal_number FROM chunks "
                        "WHERE doc_id = ANY(%s::text[]) AND pasal_number IS NOT NULL "
                        "LIMIT 20",
                        (doc_id_strs,),
                    )
                    available_pasal = [
                        str(ar["pasal_number"]) for ar in avail_rows if ar.get("pasal_number")
                    ]
                except Exception:
                    available_pasal = []
        else:
            # Check in-memory retrieved contexts when no DB regulation row matched
            for ch in working_contexts:
                if _chunk_matches_pasal(ch, ref.pasal):
                    if not ref.ayat or _chunk_matches_ayat(ch, ref.ayat):
                        found_chunks.append(ch)

        if found_chunks:
            exact_matches.append(ref.raw_text)
            for fc in reversed(found_chunks):
                if "verbatim_quote" in plan.intents and fc.get("text"):
                    fc = dict(fc)
                    fc["window_context"] = fc["text"]
                    fc["verbatim_exact"] = True
                fid = str(fc.get("id"))
                if fid not in existing_ids:
                    existing_ids.add(fid)
                    working_contexts.insert(0, fc)
        else:
            related = [
                c
                for c in working_contexts
                if (not reg_rows or str(c.get("doc_id")) in {str(r["id"]) for r in reg_rows})
            ][:3]
            missing_checks.append(
                MissingArticleCheck(
                    requested_ref=ref.raw_text,
                    found=False,
                    doc_found=doc_found,
                    available_pasal=available_pasal,
                    related_chunks=related,
                )
            )

    # 2. Deterministic Quote Diff (Case 3)
    quote_diff: Optional[QuoteDiffResult] = None
    if "quote_verification" in plan.intents and plan.quoted_text:
        claimed_pasal = next((r.pasal for r in plan.article_refs if r.pasal), None)
        claimed_ayat = next((r.ayat for r in plan.article_refs if r.ayat), None)
        quote_diff = verify_user_quote(
            plan.quoted_text,
            working_contexts,
            claimed_pasal=claimed_pasal,
            claimed_ayat=claimed_ayat,
        )

    # 3. Intra-document cross-reference & exception expansion (Case 4)
    has_cross_ref_marker = any(
        _CROSS_REF_PASAL_RE.search(str(c.get("text") or ""))
        for c in working_contexts[:2]
    )
    if "exception_interpretation" in plan.intents or has_cross_ref_marker:
        working_contexts = expand_intra_doc_cross_references(
            working_contexts, current_user=current_user, excluded=excl
        )

    # 4. Version pair expansion (Case 5)
    relations: list[dict[str, Any]] = []
    if "version_comparison" in plan.intents:
        working_contexts, relations = expand_version_pairs(
            working_contexts,
            plan.article_refs,
            current_user=current_user,
            excluded=excl,
            query=query,
        )

    analysis_meta = {
        "intents": sorted(plan.intents),
        "exact_matches": exact_matches,
        "missing_checks": [
            {
                "requested_ref": mc.requested_ref,
                "found": mc.found,
                "doc_found": mc.doc_found,
                "available_pasal": mc.available_pasal,
            }
            for mc in missing_checks
        ],
        "quote_diff": (
            {
                "verdict": quote_diff.verdict,
                "match_ratio": quote_diff.match_ratio,
                "claimed_ref": quote_diff.claimed_ref,
                "matched_ref": quote_diff.matched_ref,
                "differences": quote_diff.differences,
            }
            if quote_diff
            else None
        ),
        "relations": relations,
    }
    return working_contexts, analysis_meta


# ---------------------------------------------------------------------------
# Prompt Addendum Builder (Cases 1-7)
# ---------------------------------------------------------------------------


def build_regulation_prompt_addendum(
    plan: RegQueryPlan, analysis_meta: Optional[dict[str, Any]] = None
) -> str:
    """Build strict, intent-specific prompt instructions for external regulation analysis."""
    meta = analysis_meta or {}
    sections: list[str] = []

    if "topic_search" in plan.intents:
        sections.append(
            "INSTRUKSI PENCARIAN KETENTUAN REGULASI (CASE 1):\n"
            "- Daftarkan SETIAP regulasi relevan yang ditemukan pada SUMBER [n] secara terstruktur.\n"
            "- Untuk setiap regulasi, wajib cantumkan: Nomor & Judul Regulasi, Pasal/Ayat terkait, "
            "Ringkasan Kewajiban/Ketentuan, dan Status Keberlakuan (sesuai metadata Status di SUMBER [n])."
        )

    if "verbatim_quote" in plan.intents:
        sections.append(
            "INSTRUKSI KUTIPAN ASLI / VERBATIM (CASE 2):\n"
            "- Pisahkan jawaban menjadi DUA bagian tegas:\n"
            "  ### Kutipan Asli (Verbatim)\n"
            "  Salin teks regulasi secara PERSIS kata demi kata di dalam blockquote (`> ...`), "
            "TANPA parafrase atau ringkasan AI sedikit pun, sertakan rujukan Pasal/Ayat/Halaman dan tautan sumber.\n"
            "  ### Catatan / Interpretasi AI\n"
            "  Berikan penjelasan atau konteks tambahan HANYA di luar blockquote pada bagian ini."
        )

    quote_diff = meta.get("quote_diff")
    if quote_diff:
        diffs_txt = "\n".join(f"  - {d}" for d in (quote_diff.get("differences") or []))
        verdict = quote_diff.get("verdict")
        sections.append(
            "HASIL VERIFIKASI KUTIPAN DETERMINISTIK (CASE 3):\n"
            f"- Verdict: {verdict} (kemiripan: {quote_diff.get('match_ratio', 0):.2%})\n"
            f"- Rujukan diklaim: {quote_diff.get('claimed_ref') or '-'} | "
            f"Rujukan cocok: {quote_diff.get('matched_ref') or '-'}\n"
            f"- Perbedaan terdeteksi:\n{diffs_txt or '  - Tidak ada perbedaan.'}\n"
            "- ATURAN KETAT: Jika verdict != 'SESUAI', DILARANG menyatakan kutipan sesuai/valid. "
            "Jabarkan setiap perbedaan kata/modalitas/angka/pasal secara eksplisit dan tampilkan teks asli dari SUMBER."
        )

    if "exception_interpretation" in plan.intents:
        sections.append(
            "INSTRUKSI INTERPRETASI & PENGECUALIAN (CASE 4):\n"
            "- Wajib uraikan 4 elemen secara eksplisit:\n"
            "  1. Ruang Lingkup Kewajiban\n"
            "  2. Kondisi Penerapan\n"
            "  3. Pengecualian (pasal/ayat yang mengecualikan atau membatasi)\n"
            "  4. Keterkaitan Antar-Pasal\n"
            "- DILARANG menjawab hanya dari satu kalimat terpisah apabila terdapat pasal pengecualian atau rujukan silang di SUMBER."
        )

    if "version_comparison" in plan.intents:
        sections.append(
            "INSTRUKSI PERBANDINGAN VERSI REGULASI (CASE 5):\n"
            "- Sajikan perbandingan dalam tabel Markdown dengan kolom:\n"
            "  | Aspek / Ketentuan | Ketentuan Lama & Rujukan | Ketentuan Baru & Rujukan | Jenis Perubahan | Dampak | Tanggal Berlaku & Status |\n"
            "- Bedakan secara tegas status: `Berlaku`, `Belum Berlaku` (tanggal efektif di masa depan), dan `Dicabut`."
        )

    if "cross_regulation" in plan.intents:
        sections.append(
            "INSTRUKSI ANALISIS LINTAS REGULASI (CASE 6):\n"
            "- Konsolidasikan dan deduplikasi kewajiban yang sama dari berbagai regulasi, "
            "dengan tetap mempertahankan seluruh sitasi `[n]` untuk setiap kewajiban.\n"
            "- Tambahkan bagian `### Perbedaan Pengaturan Antar-Regulasi` untuk menyoroti ketidaksamaan atau tumpang tindih "
            "TANPA mengklaim hierarki/prioritas hukum kecuali dinyatakan secara eksplisit di dalam SUMBER."
        )

    missing_checks = meta.get("missing_checks") or []
    if missing_checks:
        missing_refs = ", ".join(mc["requested_ref"] for mc in missing_checks)
        sections.append(
            "PERINGATAN ANTI-HALUSINASI (PASAL TIDAK DITEMUKAN) (CASE 7):\n"
            f"- Rujukan berikut TIDAK DITEMUKAN dalam dokumen regulasi pada database: {missing_refs}.\n"
            "- ATURAN PRIORITAS TERTINGGI (mengesampingkan asumsi pengetahuan bawaan / innate knowledge): "
            "Nyatakan secara tegas bahwa pasal/ayat tersebut tidak ditemukan atau tidak dapat diverifikasi di dokumen sumber.\n"
            "- DILARANG mengarang bunyi pasal, nomor ayat, atau isi ketentuan untuk rujukan yang tidak ditemukan.\n"
            "- Jika ada pasal lain yang relevan di SUMBER, pisahkan di bagian tersendiri: "
            "`### Pasal Terkait yang Tersedia di Dokumen`."
        )

    if not sections:
        return ""
    return "\n\n" + "\n\n".join(sections)
