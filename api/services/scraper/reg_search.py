"""Regulation query parser & local-first catalog search (Phase 2)."""
from __future__ import annotations

import re
from typing import Optional

from services import pg_service
from services.scraper.canonicalizer import normalize_jenis

_ACRONYM_EXPANSIONS = {
    "PDP": "Pelindungan Data Pribadi",
    "ITE": "Informasi dan Transaksi Elektronik",
    "PT": "Perseroan Terbatas",
    "KUHPER": "Kitab Undang-Undang Hukum Perdata",
    "KUHP": "Kitab Undang-Undang Hukum Pidana",
    "TIPIDKOR": "Tindak Pidana Korupsi",
    "KPK": "Komisi Pemberantasan Korupsi",
    "OJK": "Otoritas Jasa Keuangan",
    "BI": "Bank Indonesia",
    "PBJ": "Pengadaan Barang dan Jasa",
    "OSS": "Perizinan Berusaha Terintegrasi Secara Elektronik",
}

_JENIS_RE = re.compile(
    r"\b(UU|PP|PERPRES|PERMEN|PERMENKOMINFO|PERMENKEU|PERMENAKER|POJK|SEOJK|PBI|PADG|PERBAN|PERKPPU|PERDA|KEPPRES)\b",
    re.IGNORECASE,
)
_NUM_YEAR_RE = re.compile(r"\b(\d{1,4})\s*(?:/|TAHUN|THN\.?|TH\.?)\s*((?:19|20)\d{2})\b", re.IGNORECASE)
_YEAR_ONLY_RE = re.compile(r"\b((?:19|20)\d{2})\b")


def parse_regulation_query(raw_query: str) -> dict:
    """Extract structured (jenis, nomor, tahun) and expanded keywords from a user query."""
    q = " ".join((raw_query or "").strip().split())
    if not q:
        return {"raw": "", "jenis": None, "nomor": None, "tahun": None, "keywords": []}

    jenis_match = _JENIS_RE.search(q)
    jenis = normalize_jenis(jenis_match.group(1)) if jenis_match else None

    nomor: Optional[str] = None
    tahun: Optional[int] = None
    num_year = _NUM_YEAR_RE.search(q)
    if num_year:
        nomor = num_year.group(1).lstrip("0") or num_year.group(1)
        tahun = int(num_year.group(2))
    else:
        year_match = _YEAR_ONLY_RE.search(q)
        if year_match:
            tahun = int(year_match.group(1))

    tokens = re.findall(r"[A-Za-z0-9]+", q)
    keywords: list[str] = []
    for tok in tokens:
        up = tok.upper()
        if up in _ACRONYM_EXPANSIONS:
            keywords.append(_ACRONYM_EXPANSIONS[up])
        if len(tok) >= 2 and not tok.isdigit() and (not jenis or up != jenis.upper()):
            keywords.append(tok)

    return {
        "raw": q,
        "jenis": jenis,
        "nomor": nomor,
        "tahun": tahun,
        "keywords": list(dict.fromkeys(keywords)),
    }


def search_regulations_catalog(query: str, limit: int = 12) -> list[dict]:
    """Search local `regulations` and `scraper_crawl_queue` for matching laws."""
    parsed = parse_regulation_query(query)
    raw = parsed["raw"]
    if not raw:
        return []

    clauses: list[str] = []
    params: list = []

    if parsed["jenis"]:
        clauses.append("UPPER(COALESCE(r.jenis, '')) = %s")
        params.append(parsed["jenis"].upper())
    if parsed["nomor"]:
        clauses.append("COALESCE(r.nomor, '') ILIKE %s")
        params.append(f"%{parsed['nomor']}%")
    if parsed["tahun"]:
        clauses.append("(r.tahun = %s OR COALESCE(r.nomor, '') ILIKE %s)")
        params.extend([parsed["tahun"], f"%{parsed['tahun']}%"])

    kw_clauses: list[str] = []
    for kw in parsed["keywords"][:4]:
        like_pat = f"%{kw}%"
        kw_clauses.append("(COALESCE(r.judul, '') ILIKE %s OR COALESCE(r.tentang, '') ILIKE %s)")
        params.extend([like_pat, like_pat])

    if not clauses and not kw_clauses:
        like_pat = f"%{raw}%"
        where_sql = "(COALESCE(r.judul, '') ILIKE %s OR COALESCE(r.nomor, '') ILIKE %s OR COALESCE(r.canonical_key, '') ILIKE %s)"
        params = [like_pat, like_pat, like_pat]
    else:
        all_parts = clauses + kw_clauses
        where_sql = " AND ".join(all_parts)

    params.append(max(1, min(limit, 30)))
    rows = pg_service.query(
        f"""
        SELECT
            r.id,
            r.canonical_key,
            r.jenis,
            r.nomor,
            r.tahun,
            COALESCE(NULLIF(r.tentang, ''), r.judul, r.nomor) AS title,
            COALESCE(r.legal_status, 'berlaku') AS legal_status,
            COALESCE(r.sektor, 'Nasional') AS sektor,
            r.source_portals,
            r.source_urls,
            EXISTS (SELECT 1 FROM chunks c WHERE c.doc_id = r.id::text LIMIT 1) AS has_chunks
        FROM regulations r
        WHERE {where_sql}
        ORDER BY r.tahun DESC NULLS LAST, r.id DESC
        LIMIT %s
        """,
        tuple(params),
    )

    results: list[dict] = []
    for r in rows:
        portals = r.get("source_portals") or []
        urls = r.get("source_urls") or {}
        portal_key = portals[0] if isinstance(portals, list) and portals else "catalog"
        source_url = ""
        if isinstance(urls, dict) and urls:
            source_url = next(iter(urls.values()), "") or ""
        results.append({
            "regulation_id": r["id"],
            "canonical_key": r.get("canonical_key"),
            "jenis": r.get("jenis") or "",
            "nomor": r.get("nomor") or "",
            "tahun": r.get("tahun"),
            "title": r.get("title") or "",
            "legal_status": (r.get("legal_status") or "berlaku").lower(),
            "portal_key": portal_key,
            "source_url": source_url,
            "readiness": "ready" if r.get("has_chunks") else "will_sync",
        })
    return results
