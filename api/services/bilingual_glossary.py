"""Per-document bilingual terminology glossary extraction, consistency checking, and prompt locking."""

from __future__ import annotations

import re
import uuid
from typing import Any, Optional

# Strip leading clause/list numbering like "1.1 ", "(a) ", "• ", "- "
_LEAD_NUM_RE = re.compile(r"^\s*(?:(?:\d+(?:\.\d+)*|[a-zA-Z])\s*[.)]\s*|[•\-–—]\s*)")

# English definition introducers:
#   Business Day means ...
#   "Business Day" shall mean ...
_EN_DEF_RE = re.compile(
    r'^\s*["“\']?(?P<term>[A-Za-z][A-Za-z0-9\s\-/&()]{1,70}?)["”\']?\s+'
    r'(?:means|shall\s+mean|refers\s+to|is\s+defined\s+as|has\s+the\s+meaning)\b',
    re.IGNORECASE,
)

# Indonesian definition introducers:
#   Hari Kerja berarti ...
#   "Hari Kerja" adalah ...
_ID_DEF_RE = re.compile(
    r'^\s*["“\']?(?P<term>[A-Za-z][A-Za-z0-9\s\-/&()]{1,70}?)["”\']?\s+'
    r'(?:berarti|adalah|merujuk\s+pada|dimaksudkan\s+sebagai|memiliki\s+arti|diartikan\s+sebagai)\b',
    re.IGNORECASE,
)

_DEF_HEADING_RE = re.compile(
    r'\b(defini(?:tions?|si)|pengertian|istilah|interpretation|penafsiran)\b',
    re.IGNORECASE,
)

_CLAUSE_HEADING_RE = re.compile(
    r'^\s*((?:pasal|article|bab|section|lampiran|schedule|annex)\s+[A-Za-z0-9.\-]+(?:\s*[:\-–—]\s*[^\n]{0,60})?)',
    re.IGNORECASE,
)


def _clean_term(raw: str) -> str:
    term = re.sub(r"\s+", " ", (raw or "").strip())
    term = term.strip('"\'“”‘’()[].,;:')
    return term


def _is_valid_term(term: str) -> bool:
    if not term or len(term) < 2 or len(term) > 65:
        return False
    words = term.split()
    if len(words) > 7:
        return False
    # Reject generic sentence starters that aren't defined terms
    lower = term.lower()
    if lower in {
        "this", "that", "the", "it", "any", "each", "all", "such",
        "ini", "itu", "yang", "setiap", "semua", "hal", "ketentuan",
    }:
        return False
    return True


def _extract_deterministic_pairs(segments: list[dict]) -> list[dict]:
    """Fast regex extraction from paired bilingual definition rows."""
    pairs: list[dict] = []
    seen: set[tuple[str, str]] = set()

    for seg in segments or []:
        if seg.get("type") not in ("paired_clause", None):
            continue
        en_raw = _LEAD_NUM_RE.sub("", (seg.get("en") or "").strip())
        id_raw = _LEAD_NUM_RE.sub("", (seg.get("id") or "").strip())
        if not en_raw or not id_raw:
            continue

        m_en = _EN_DEF_RE.match(en_raw)
        m_id = _ID_DEF_RE.match(id_raw)
        if not (m_en and m_id):
            continue

        en_term = _clean_term(m_en.group("term"))
        id_term = _clean_term(m_id.group("term"))
        if not (_is_valid_term(en_term) and _is_valid_term(id_term)):
            continue

        key = (en_term.lower(), id_term.lower())
        if key in seen:
            continue
        seen.add(key)
        pairs.append({
            "id": str(uuid.uuid4())[:8],
            "en": en_term,
            "id_term": id_term,
            "source": "auto",
            "segment_id": seg.get("segment_id") or "",
        })

    return pairs


def _extract_llm_fallback(segments: list[dict]) -> list[dict]:
    """Single lightweight LLM call on definition-like segments when regex finds < 2 terms."""
    def_chunks: list[str] = []
    in_def_section = False
    total_chars = 0

    for seg in segments or []:
        en = (seg.get("en") or "").strip()
        id_txt = (seg.get("id") or "").strip()
        if not (en and id_txt):
            continue
        if seg.get("type") == "section_header":
            if _DEF_HEADING_RE.search(en) or _DEF_HEADING_RE.search(id_txt):
                in_def_section = True
            elif in_def_section:
                # Reached next major section after Definitions
                break
            continue
        if in_def_section:
            line = f"EN: {en}\nID: {id_txt}"
            if total_chars + len(line) > 7500:
                break
            def_chunks.append(line)
            total_chars += len(line)

    # If no explicit Definitions heading was detected, sample the first 15 paired clauses
    if not def_chunks:
        for seg in segments or []:
            if seg.get("type") != "paired_clause":
                continue
            en = (seg.get("en") or "").strip()
            id_txt = (seg.get("id") or "").strip()
            if not (en and id_txt):
                continue
            line = f"EN: {en[:350]}\nID: {id_txt[:350]}"
            if total_chars + len(line) > 6000 or len(def_chunks) >= 15:
                break
            def_chunks.append(line)
            total_chars += len(line)

    if not def_chunks:
        return []

    try:
        from services.llm_client import call_llm, extract_json

        prompt = (
            "Extract the defined legal terminology pairs (English term ↔ Indonesian term) "
            "from the bilingual contract excerpts below.\n"
            "Only include explicitly defined terms (e.g., 'Business Day' ↔ 'Hari Kerja', "
            "'Partner Revenue Share' ↔ 'Bagian Pendapatan Mitra').\n"
            "Return ONLY a valid JSON array with no markdown:\n"
            '[{"en": "Business Day", "id_term": "Hari Kerja"}]\n\n'
            + "\n---\n".join(def_chunks)
        )
        raw = call_llm([{"role": "user", "content": prompt}], temperature=0.0, max_tokens=900)
        parsed = extract_json(raw)
        if not isinstance(parsed, list):
            return []

        out: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for item in parsed:
            if not isinstance(item, dict):
                continue
            en_term = _clean_term(str(item.get("en") or ""))
            id_term = _clean_term(str(item.get("id_term") or item.get("id") or ""))
            if not (_is_valid_term(en_term) and _is_valid_term(id_term)):
                continue
            key = (en_term.lower(), id_term.lower())
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "id": str(uuid.uuid4())[:8],
                "en": en_term,
                "id_term": id_term,
                "source": "auto",
                "segment_id": "",
            })
        return out
    except Exception as e:
        print(f"[BilingualGlossary] LLM fallback skipped: {e}")
        return []


def extract_bilingual_glossary(segments: list[dict], allow_llm_fallback: bool = True) -> list[dict]:
    """Extract canonical EN <-> ID defined-term pairs from bilingual segments.

    Runs a fast deterministic parser first; falls back to a single lightweight LLM
    call only when fewer than 2 pairs are found.
    """
    pairs = _extract_deterministic_pairs(segments)
    if len(pairs) < 2 and allow_llm_fallback and segments:
        llm_pairs = _extract_llm_fallback(segments)
        seen = {(p["en"].lower(), p["id_term"].lower()) for p in pairs}
        for lp in llm_pairs:
            key = (lp["en"].lower(), lp["id_term"].lower())
            if key not in seen:
                seen.add(key)
                pairs.append(lp)
    return pairs


def _build_en_term_regex(term: str) -> re.Pattern:
    """Case-insensitive + plural-aware regex for an English defined term."""
    words = term.strip().split()
    if not words:
        return re.compile(r"(?!x)x")
    parts = [re.escape(w) for w in words[:-1]]
    last = words[-1]
    lower_last = last.lower()
    if len(last) > 2 and lower_last.endswith("y") and lower_last[-2] not in "aeiou":
        # e.g. Party -> Party | Parties
        stem = re.escape(last[:-1])
        last_pat = f"(?:{stem}y|{stem}ies)"
    elif lower_last.endswith(("s", "x", "z", "ch", "sh")):
        last_pat = f"{re.escape(last)}(?:es)?"
    else:
        last_pat = f"{re.escape(last)}s?"
    parts.append(last_pat)
    pattern = r"\b" + r"\s+".join(parts) + r"\b"
    return re.compile(pattern, re.IGNORECASE)


def _build_id_term_regex(term: str) -> re.Pattern:
    """Case-insensitive + Indonesian reduplication & -nya affix-aware regex."""
    words = term.strip().split()
    if not words:
        return re.compile(r"(?!x)x")
    first = re.escape(words[0])
    # Allow reduplication of first word: "Hari Kerja" -> "Hari Kerja" or "Hari-Hari Kerja"
    first_pat = f"{first}(?:\\s*-\\s*{first})?"
    if len(words) == 1:
        pattern = rf"\b{first_pat}(?:nya)?\b"
    else:
        middle = [re.escape(w) for w in words[1:-1]]
        last = f"{re.escape(words[-1])}(?:nya)?"
        pattern = r"\b" + r"\s+".join([first_pat] + middle + [last]) + r"\b"
    return re.compile(pattern, re.IGNORECASE)


def _is_definition_row_for(seg: dict, entry: dict) -> bool:
    if entry.get("segment_id") and seg.get("segment_id") == entry.get("segment_id"):
        return True
    en_clean = _LEAD_NUM_RE.sub("", (seg.get("en") or "").strip())
    id_clean = _LEAD_NUM_RE.sub("", (seg.get("id") or "").strip())
    m_en = _EN_DEF_RE.match(en_clean)
    m_id = _ID_DEF_RE.match(id_clean)
    if m_en and _clean_term(m_en.group("term")).lower() == (entry.get("en") or "").lower():
        return True
    if m_id and _clean_term(m_id.group("term")).lower() == (entry.get("id_term") or "").lower():
        return True
    return False


def _snippet_around(text: str, match: Optional[re.Match], max_len: int = 180) -> str:
    txt = re.sub(r"\s+", " ", (text or "").strip())
    if len(txt) <= max_len or match is None:
        return txt[:max_len]
    start = max(0, match.start() - 55)
    end = min(len(txt), match.end() + 95)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(txt) else ""
    return f"{prefix}{txt[start:end]}{suffix}"


def _find_unconsumed_matches(
    pattern: re.Pattern,
    text: str,
    consumed: list[tuple[int, int]],
) -> list[re.Match]:
    """Return all regex matches in `text` that do not overlap any already-consumed span."""
    out: list[re.Match] = []
    for m in pattern.finditer(text):
        s, e = m.start(), m.end()
        if any(not (e <= cs or s >= ce) for cs, ce in consumed):
            continue
        out.append(m)
    return out


def _is_title_or_header_row(en_txt: str, id_txt: str) -> bool:
    """Skip ALL-CAPS document titles, cover headers, and short party-name rows."""
    if not en_txt or not id_txt:
        return True
    # Both sides are ALL CAPS (e.g. "COOPERATION AGREEMENT ON PRODUCT MARKETING SERVICES")
    en_letters = [ch for ch in en_txt if ch.isalpha()]
    id_letters = [ch for ch in id_txt if ch.isalpha()]
    if (
        len(en_txt) < 140
        and len(id_txt) < 140
        and en_letters
        and id_letters
        and all(ch.isupper() for ch in en_letters)
        and all(ch.isupper() for ch in id_letters)
    ):
        return True
    return False


def _verify_mismatches_with_llm(
    candidates: list[dict],
    glossary: list[dict],
) -> list[dict]:
    """Context-aware LLM filter that reads the full EN/ID sentence pair before keeping a mismatch.

    Filters out false positives where a word appears in a document title/agreement name,
    is used in its ordinary non-defined sense, or is already translated consistently in context.
    Falls back to returning `candidates` unchanged if the LLM is unavailable.
    """
    if not candidates:
        return []

    try:
        from services.llm_client import call_llm, extract_json
    except Exception:
        return candidates

    glossary_lines = "\n".join(
        f'- "{g.get("en", "")}" ↔ "{g.get("id_term", g.get("id", ""))}"'
        for g in (glossary or [])[:50]
        if g.get("en") and (g.get("id_term") or g.get("id"))
    )

    verified: list[dict] = []
    batch_size = 15

    for start in range(0, len(candidates), batch_size):
        batch = candidates[start : start + batch_size]
        items_text = []
        for local_idx, m in enumerate(batch):
            items_text.append(
                f"[{local_idx}] Clause: {m.get('clause_label', '')}\n"
                f"    Flagged rule: found '{m.get('matched_text') or m.get('source_term')}' "
                f"→ expected '{m.get('expected_term')}' ({m.get('direction')})\n"
                f"    EN: {m.get('en_full') or m.get('en_snippet', '')}\n"
                f"    ID: {m.get('id_full') or m.get('id_snippet', '')}"
            )

        prompt = (
            "You are a senior bilingual (EN ↔ ID) legal contract reviewer.\n"
            "Below are candidate terminology mismatches flagged by a regex scanner against the contract's Definitions glossary.\n"
            "Read the FULL English and Indonesian sentences for each candidate and decide whether it is a REAL terminology inconsistency or a FALSE POSITIVE.\n\n"
            "MARK AS FALSE POSITIVE (keep: false) IF:\n"
            "1. The word appears inside a document title, agreement name, party name, or schedule/section title "
            "(e.g., 'Product Marketing Services Cooperation Agreement' ↔ 'Perjanjian Kerjasama Jasa Pemasaran Produk').\n"
            "2. The word is used in its ordinary/generic everyday sense rather than referring to the capitalized defined legal term "
            "(e.g., generic 'for the purpose of' vs defined term 'Purpose').\n"
            "3. The parallel translation already conveys the defined term accurately via a valid compound term or grammatical structure.\n\n"
            "MARK AS REAL MISMATCH (keep: true) ONLY IF:\n"
            "- The sentence clearly refers to the defined legal term, AND the other language column mistranslated it, used a different term "
            "(e.g., translated 'Pengguna Layanan' as 'Mitra' instead of 'Service User', or 'Business Day' as 'hari bisnis' instead of 'Hari Kerja'), or omitted it.\n\n"
            f"GLOSSARY:\n{glossary_lines}\n\n"
            "CANDIDATES:\n" + "\n\n".join(items_text) + "\n\n"
            "Return ONLY a valid JSON array with no markdown, one object per candidate index:\n"
            '[{"index": 0, "keep": true, "reason": "short 1-sentence explanation"}]'
        )

        try:
            raw = call_llm([{"role": "user", "content": prompt}], temperature=0.0, max_tokens=1400)
            parsed = extract_json(raw)
            if not isinstance(parsed, list):
                verified.extend(batch)
                continue

            verdict_by_idx = {}
            for item in parsed:
                if isinstance(item, dict) and "index" in item:
                    try:
                        verdict_by_idx[int(item["index"])] = item
                    except Exception:
                        pass

            for local_idx, m in enumerate(batch):
                verdict = verdict_by_idx.get(local_idx)
                if verdict is None:
                    # If LLM omitted an index, keep conservatively
                    verified.append(m)
                elif bool(verdict.get("keep")):
                    reason = str(verdict.get("reason") or "").strip()
                    out_m = {k: v for k, v in m.items() if k not in ("en_full", "id_full")}
                    if reason:
                        out_m["reason"] = reason
                    verified.append(out_m)
        except Exception as e:
            print(f"[BilingualGlossary] LLM context filter fallback: {e}")
            verified.extend(batch)

    # Strip internal full-text helper fields before returning
    return [{k: v for k, v in m.items() if k not in ("en_full", "id_full")} for m in verified]


def check_terminology_consistency(
    segments: list[dict],
    glossary: list[dict],
    verify_with_llm: bool = True,
) -> list[dict]:
    """Verify that defined terms stay consistent across all bilingual segments.

    Stage 1: Longest-match span masking finds candidate mismatches while skipping
             ALL-CAPS title/header rows and preventing shorter sub-terms from matching
             inside longer compound defined terms.
    Stage 2: When `verify_with_llm=True`, a batched LLM pass reads each candidate's
             full EN/ID sentence context to drop false positives (agreement titles,
             ordinary non-defined usage, etc.) and keep only genuine inconsistencies.
    """
    if not segments or not glossary:
        return []

    compiled: list[tuple[dict, re.Pattern, re.Pattern]] = []
    for entry in glossary:
        en_term = _clean_term(str(entry.get("en") or ""))
        id_term = _clean_term(str(entry.get("id_term") or entry.get("id") or ""))
        if not (en_term and id_term):
            continue
        compiled.append((
            {**entry, "en": en_term, "id_term": id_term},
            _build_en_term_regex(en_term),
            _build_id_term_regex(id_term),
        ))

    if not compiled:
        return []

    # Longest compound terms first so they claim their character spans before sub-terms.
    compiled.sort(
        key=lambda item: (
            max(len(item[0]["en"]), len(item[0]["id_term"])),
            len(item[0]["en"]) + len(item[0]["id_term"]),
        ),
        reverse=True,
    )

    mismatches: list[dict] = []
    current_heading = ""

    for idx, seg in enumerate(segments):
        en_txt = (seg.get("en") or "").strip()
        id_txt = (seg.get("id") or "").strip()
        if seg.get("type") == "section_header":
            current_heading = (id_txt or en_txt)[:80]
            continue
        if not (en_txt and id_txt) or _is_title_or_header_row(en_txt, id_txt):
            continue

        # Infer a readable clause label from either current heading or cell prefix
        m_head = _CLAUSE_HEADING_RE.match(id_txt) or _CLAUSE_HEADING_RE.match(en_txt)
        clause_label = (
            m_head.group(1).strip()
            if m_head
            else (current_heading or seg.get("segment_id") or f"Row {idx + 1}")
        )

        consumed_en: list[tuple[int, int]] = []
        consumed_id: list[tuple[int, int]] = []

        for entry, en_re, id_re in compiled:
            en_matches = _find_unconsumed_matches(en_re, en_txt, consumed_en)
            id_matches = _find_unconsumed_matches(id_re, id_txt, consumed_id)

            if not en_matches and not id_matches:
                continue

            # Consume matched spans immediately so shorter sub-terms don't re-match inside them
            for m in en_matches:
                consumed_en.append((m.start(), m.end()))
            for m in id_matches:
                consumed_id.append((m.start(), m.end()))

            if _is_definition_row_for(seg, entry):
                continue

            if en_matches and not id_matches:
                mismatches.append({
                    "segment_id": seg.get("segment_id") or f"seg_{idx:03d}",
                    "segment_index": idx,
                    "clause_label": clause_label,
                    "direction": "en_to_id",
                    "source_term": entry["en"],
                    "expected_term": entry["id_term"],
                    "matched_text": en_matches[0].group(0),
                    "en_snippet": _snippet_around(en_txt, en_matches[0]),
                    "id_snippet": _snippet_around(id_txt, None),
                    "en_full": en_txt[:600],
                    "id_full": id_txt[:600],
                })
            elif id_matches and not en_matches:
                mismatches.append({
                    "segment_id": seg.get("segment_id") or f"seg_{idx:03d}",
                    "segment_index": idx,
                    "clause_label": clause_label,
                    "direction": "id_to_en",
                    "source_term": entry["id_term"],
                    "expected_term": entry["en"],
                    "matched_text": id_matches[0].group(0),
                    "en_snippet": _snippet_around(en_txt, None),
                    "id_snippet": _snippet_around(id_txt, id_matches[0]),
                    "en_full": en_txt[:600],
                    "id_full": id_txt[:600],
                })

    if verify_with_llm and mismatches:
        return _verify_mismatches_with_llm(mismatches, glossary)
    return [{k: v for k, v in m.items() if k not in ("en_full", "id_full")} for m in mismatches]


def extract_segments_from_editor_html(content_html: str) -> list[dict]:
    """Parse bilingual table rows from Document Editor HTML into canonical segments."""
    if not content_html or not content_html.strip():
        return []

    try:
        from lxml import html as lxml_html
    except Exception:
        return []

    try:
        root = lxml_html.fromstring(f"<div>{content_html}</div>")
    except Exception:
        return []

    segments: list[dict] = []
    seg_idx = 0

    tables = root.xpath(".//table[contains(@class, 'bilingual-contract-table')]")
    if not tables:
        # Fallback: any 2-column table if class was stripped
        tables = root.xpath(".//table")

    for tbl in tables:
        order_attr = (tbl.get("data-column-order") or "").lower()
        col_order = [p.strip() for p in order_attr.split(",") if p.strip() in ("en", "id")]
        if len(col_order) != 2:
            col_order = ["en", "id"]

        for tr in tbl.xpath(".//tr"):
            tr_cls = tr.get("class") or ""
            cells = tr.xpath("./td|./th")
            if not cells:
                continue
            if "bilingual-section-row" in tr_cls or len(cells) == 1:
                txt = re.sub(r"\s+", " ", cells[0].text_content() or "").strip()
                if txt:
                    segments.append({
                        "segment_id": f"row_{seg_idx:03d}",
                        "type": "section_header",
                        "en": txt,
                        "id": txt,
                    })
                    seg_idx += 1
                continue

            if len(cells) >= 2:
                en_txt = ""
                id_txt = ""
                for idx_c, cell in enumerate(cells[:2]):
                    c_cls = cell.get("class") or ""
                    txt = re.sub(r"\s+", " ", cell.text_content() or "").strip()
                    if "col-en" in c_cls:
                        en_txt = txt
                    elif "col-id" in c_cls:
                        id_txt = txt
                    else:
                        if col_order[idx_c] == "en":
                            en_txt = txt
                        else:
                            id_txt = txt
                if en_txt or id_txt:
                    segments.append({
                        "segment_id": f"row_{seg_idx:03d}",
                        "type": "paired_clause",
                        "en": en_txt,
                        "id": id_txt,
                    })
                    seg_idx += 1

    return segments


def format_glossary_prompt_block(glossary: list[dict]) -> str:
    """Format locked bilingual terminology pairs as a strict LLM prompt instruction."""
    if not glossary:
        return ""
    lines = []
    for entry in glossary[:60]:
        en = _clean_term(str(entry.get("en") or ""))
        id_term = _clean_term(str(entry.get("id_term") or entry.get("id") or ""))
        if en and id_term:
            lines.append(f'- "{en}" ↔ "{id_term}"')
    if not lines:
        return ""
    return (
        "\n\nMANDATORY BILINGUAL TERMINOLOGY GLOSSARY (STRICT):\n"
        "You MUST use these exact defined-term equivalents consistently. "
        "Do NOT substitute synonyms or alternative translations for any term below:\n"
        + "\n".join(lines)
        + "\n"
    )


def sanitize_glossary_payload(raw_items: list[dict[str, Any]]) -> list[dict]:
    """Validate and normalize user-submitted glossary entries."""
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_items or []:
        if not isinstance(item, dict):
            continue
        en = _clean_term(str(item.get("en") or ""))
        id_term = _clean_term(str(item.get("id_term") or item.get("id") or ""))
        if not (en and id_term):
            continue
        key = (en.lower(), id_term.lower())
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "id": str(item.get("id") or uuid.uuid4().hex[:8]),
            "en": en,
            "id_term": id_term,
            "source": "manual" if item.get("source") == "manual" else "auto",
            "segment_id": str(item.get("segment_id") or ""),
        })
    return out
