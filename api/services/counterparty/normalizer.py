"""Canonical Indonesian legal-entity normalizer & structured party matcher (Phase 3)."""
from __future__ import annotations

import difflib
import re
from typing import Optional

_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)
_SPACE_RE = re.compile(r"\s+")
_PREFIX_RE = re.compile(r"^(PT|CV|UD|PD|PERUM|FIRMA|YAYASAN|KOPERASI)\b\.?\s*", re.IGNORECASE)
_SUFFIX_RE = re.compile(r"\b(TBK|PERSERO|LIMITED|LTD|INC|CORP)\b\.?$", re.IGNORECASE)


def normalize_company_name(raw_name: str) -> str:
    """Normalize Indonesian company names for deterministic deduplication and matching."""
    text = (raw_name or "").strip()
    if not text:
        return ""
    text = _PUNCT_RE.sub(" ", text)
    text = _SPACE_RE.sub(" ", text).strip().upper()
    prefix = ""
    m_pre = _PREFIX_RE.match(text)
    if m_pre:
        prefix = m_pre.group(1).upper()
        text = text[m_pre.end():].strip()
    # Strip trailing corporate qualifiers repeatedly (e.g. "(PERSERO) TBK")
    while True:
        m_suf = _SUFFIX_RE.search(text)
        if not m_suf:
            break
        text = text[:m_suf.start()].strip()
    core = _SPACE_RE.sub(" ", text).strip()
    if prefix and core:
        return f"{prefix} {core}"
    return core or prefix


def extract_party_names(company_name: Optional[str], results: Optional[dict] = None) -> list[str]:
    """Extract unique counterparty names from contract metadata and summary."""
    candidates: list[str] = []
    if company_name and company_name.strip():
        candidates.append(company_name.strip())

    if isinstance(results, dict):
        summary = results.get("ringkasan") or results.get("summary") or {}
        if isinstance(summary, dict):
            for key in ("pihak_pertama", "pihak_kedua", "pihak_ketiga"):
                val = summary.get(key)
                if isinstance(val, str) and val.strip():
                    candidates.append(val.strip())

    seen_canon: set[str] = set()
    unique: list[str] = []
    for raw in candidates:
        canon = normalize_company_name(raw)
        if len(canon) < 3 or canon in seen_canon:
            continue
        seen_canon.add(canon)
        unique.append(raw)
    return unique


def score_party_match(canonical_query: str, structured_party_field: str) -> Optional[str]:
    """Verify match strictly against a structured party/vendor field.

    Returns 'exact', 'likely' (>= 0.85 similarity), or None.
    Never matches incidental mentions inside unstructured document bodies.
    """
    q = normalize_company_name(canonical_query)
    cand = normalize_company_name(structured_party_field)
    if not q or not cand:
        return None
    if q == cand:
        return "exact"
    ratio = difflib.SequenceMatcher(None, q, cand).ratio()
    if ratio >= 0.85:
        return "likely"
    return None
