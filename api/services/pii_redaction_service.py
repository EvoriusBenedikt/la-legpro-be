"""Reversible PII masking & unmasking before external LLM calls."""

from __future__ import annotations

import re
from typing import Dict, Tuple

# Indonesian NPWP: 01.234.567.8-901.000
_NPWP_RE = re.compile(r"\b\d{2}\.\d{3}\.\d{3}\.\d-\d{3}\.\d{3}\b")
# Indonesian NIK: 16-digit standalone number
_NIK_RE = re.compile(r"\b\d{16}\b")
# Bank account numbers near bank/rekening context (8-18 digits)
_BANK_RE = re.compile(
    r"(?i)((?:rekening|rek\.?|no\.?\s*rek|account(?:\s*no\.?)?|bca|mandiri|bni|bri|cimb|permata)\s*[:#\-]?\s*)(\d[\d\-\s]{6,18}\d)"
)
# Email addresses
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
# Indonesian phone numbers (+62 / 62 / 08...)
_PHONE_RE = re.compile(r"(?<!\d)(?:\+62|62|0)8\d{7,11}\b")
# Titled person names (Bpk./Ibu/Sdr./Tn./Ny./Dr./Ir. + Capitalized Name)
_PERSON_RE = re.compile(
    r"\b((?:Bpk\.?|Bapak|Ibu|Sdr\.?|Sdri\.?|Tn\.?|Ny\.?|Dr\.?|Ir\.?|Mr\.?|Mrs\.?|Ms\.?)\s+)([A-Z][a-zA-Z'.]+(?:\s+[A-Z][a-zA-Z'.]+){0,3})"
)


def mask_pii(text: str, categories: Dict[str, bool] | None = None) -> Tuple[str, Dict[str, str]]:
    """Mask PII with reversible placeholders like [NIK_1], [BANK_1], [EMAIL_1], [PERSON_1].

    Returns (masked_text, placeholder_map) where placeholder_map maps placeholder -> original.
    """
    if not text:
        return text, {}

    cats = categories or {
        "id_numbers": True,
        "bank_details": True,
        "person_names": True,
        "contact_info": True,
    }
    placeholder_map: Dict[str, str] = {}
    reverse_map: Dict[str, str] = {}
    counters: Dict[str, int] = {}

    def _tok(prefix: str, original: str) -> str:
        if original in reverse_map:
            return reverse_map[original]
        idx = counters.get(prefix, 0) + 1
        counters[prefix] = idx
        token = f"[{prefix}_{idx}]"
        placeholder_map[token] = original
        reverse_map[original] = token
        return token

    out = text

    if cats.get("id_numbers", True):
        out = _NPWP_RE.sub(lambda m: _tok("NPWP", m.group(0)), out)
        out = _NIK_RE.sub(lambda m: _tok("NIK", m.group(0)), out)

    if cats.get("bank_details", True):
        out = _BANK_RE.sub(lambda m: f"{m.group(1)}{_tok('BANK', m.group(2))}", out)

    if cats.get("contact_info", True):
        out = _EMAIL_RE.sub(lambda m: _tok("EMAIL", m.group(0)), out)
        out = _PHONE_RE.sub(lambda m: _tok("PHONE", m.group(0)), out)

    if cats.get("person_names", True):
        out = _PERSON_RE.sub(lambda m: f"{m.group(1)}{_tok('PERSON', m.group(2))}", out)

    return out, placeholder_map


def unmask_pii(text: str, placeholder_map: Dict[str, str]) -> str:
    """Restore reversible PII placeholders back to their original values."""
    if not text or not placeholder_map:
        return text
    out = text
    for token, original in placeholder_map.items():
        out = out.replace(token, original)
    return out
