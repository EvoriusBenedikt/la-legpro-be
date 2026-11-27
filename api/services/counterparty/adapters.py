"""Counterparty screening adapters with timeouts & per-domain circuit breakers (Phase 3)."""
from __future__ import annotations

import time
import urllib.parse
from collections import defaultdict

import requests
from lxml import html as lhtml

from services.counterparty.normalizer import score_party_match

_TIMEOUT = (4.0, 8.0)
_CIRCUIT_THRESHOLD = 3
_CIRCUIT_COOLDOWN_S = 300.0

_DOMAIN_FAILURES: dict[str, int] = defaultdict(int)
_CIRCUIT_OPEN_UNTIL: dict[str, float] = {}

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; LA-LegPro-Bot/2.0; +https://legal-analyzer.lintasarta.dev)"
}


def _circuit_is_open(domain: str) -> bool:
    until = _CIRCUIT_OPEN_UNTIL.get(domain, 0.0)
    if until > time.monotonic():
        return True
    if until:
        _CIRCUIT_OPEN_UNTIL.pop(domain, None)
        _DOMAIN_FAILURES[domain] = 0
    return False


def _record_failure(domain: str) -> None:
    _DOMAIN_FAILURES[domain] += 1
    if _DOMAIN_FAILURES[domain] >= _CIRCUIT_THRESHOLD:
        _CIRCUIT_OPEN_UNTIL[domain] = time.monotonic() + _CIRCUIT_COOLDOWN_S


def _record_success(domain: str) -> None:
    _DOMAIN_FAILURES[domain] = 0
    _CIRCUIT_OPEN_UNTIL.pop(domain, None)


def screen_inaproc_blacklist(canonical_name: str) -> dict:
    """Query INAPROC Daftar Hitam Nasional for active ('Tayang') vendor sanctions."""
    domain = "daftar-hitam.inaproc.id"
    search_url = f"https://{domain}/?q={urllib.parse.quote_plus(canonical_name)}"
    if _circuit_is_open(domain):
        return {
            "source": "inaproc_blacklist",
            "status": "partial_error",
            "match_confidence": "needs_verification",
            "severity": "low",
            "record_summary": {"error": "circuit_open", "message": "INAPROC temporarily unavailable"},
            "source_url": search_url,
        }

    try:
        resp = requests.get(search_url, headers=_HEADERS, timeout=_TIMEOUT)
        if resp.status_code == 429 or not resp.ok:
            _record_failure(domain)
            return {
                "source": "inaproc_blacklist",
                "status": "partial_error",
                "match_confidence": "needs_verification",
                "severity": "low",
                "record_summary": {"error": f"http_{resp.status_code}"},
                "source_url": search_url,
            }
        _record_success(domain)
        doc = lhtml.fromstring(resp.text)
        rows = doc.xpath("//table//tr")
        hits: list[dict] = []
        best_conf = "needs_verification"
        for tr in rows:
            cells = [" ".join(td.text_content().split()) for td in tr.xpath("./td")]
            if len(cells) < 2:
                continue
            vendor_field = cells[0]
            row_text = " ".join(cells)
            conf = score_party_match(canonical_name, vendor_field)
            if not conf:
                continue
            is_tayang = "tayang" in row_text.lower() and "pembatalan" not in row_text.lower() and "selesai" not in row_text.lower()
            if not is_tayang:
                continue
            if conf == "exact":
                best_conf = "exact"
            elif best_conf != "exact":
                best_conf = conf
            hits.append({"vendor": vendor_field, "status": "Tayang", "details": row_text[:280]})

        if hits:
            return {
                "source": "inaproc_blacklist",
                "status": "flagged",
                "match_confidence": best_conf,
                "severity": "high",
                "record_summary": {"hits": hits[:5], "count": len(hits)},
                "source_url": search_url,
            }
        return {
            "source": "inaproc_blacklist",
            "status": "clear",
            "match_confidence": "exact",
            "severity": "low",
            "record_summary": {"hits": [], "count": 0},
            "source_url": search_url,
        }
    except Exception as e:
        _record_failure(domain)
        return {
            "source": "inaproc_blacklist",
            "status": "partial_error",
            "match_confidence": "needs_verification",
            "severity": "low",
            "record_summary": {"error": str(e)[:200]},
            "source_url": search_url,
        }


def screen_putusan_ma(canonical_name: str) -> dict:
    """Query Direktori Putusan MA, verifying matches strictly against structured Para Pihak fields."""
    domain = "putusan3.mahkamahagung.go.id"
    search_url = f"https://{domain}/search.html?q={urllib.parse.quote_plus(canonical_name)}"
    if _circuit_is_open(domain):
        return {
            "source": "putusan_ma",
            "status": "partial_error",
            "match_confidence": "needs_verification",
            "severity": "low",
            "record_summary": {"error": "circuit_open", "message": "Putusan MA temporarily unavailable"},
            "source_url": search_url,
        }

    try:
        resp = requests.get(search_url, headers=_HEADERS, timeout=_TIMEOUT)
        if resp.status_code == 429 or not resp.ok:
            _record_failure(domain)
            return {
                "source": "putusan_ma",
                "status": "partial_error",
                "match_confidence": "needs_verification",
                "severity": "low",
                "record_summary": {"error": f"http_{resp.status_code}"},
                "source_url": search_url,
            }
        _record_success(domain)
        doc = lhtml.fromstring(resp.text)
        items = doc.xpath("//div[contains(@class,'spost')] | //div[contains(@class,'entry')]")
        hits: list[dict] = []
        best_conf = "needs_verification"

        for item in items[:15]:
            # Structured party metadata only; ignore full-text body mentions
            party_nodes = item.xpath(
                ".//*[contains(translate(@class,'PIHAK','pihak'),'pihak') "
                "or contains(text(),'Para Pihak') or contains(text(),'Pihak')]"
            )
            party_text = " ".join(" ".join(n.text_content().split()) for n in party_nodes)
            if not party_text:
                continue
            # Split common "Penggugat ... vs Tergugat ..." / ";" separators
            segments = [s.strip() for s in party_text.replace("vs", ";").replace("VS", ";").split(";") if s.strip()]
            matched_conf = None
            for seg in segments:
                conf = score_party_match(canonical_name, seg)
                if conf == "exact":
                    matched_conf = "exact"
                    break
                if conf == "likely":
                    matched_conf = "likely"
            if not matched_conf:
                continue

            if matched_conf == "exact":
                best_conf = "exact"
            elif best_conf != "exact":
                best_conf = matched_conf

            link_nodes = item.xpath(".//a[contains(@href,'/direktori/putusan/')]/@href")
            case_url = urllib.parse.urljoin(f"https://{domain}", link_nodes[0]) if link_nodes else search_url
            title_text = " ".join(item.xpath(".//a[1]//text()")).strip()
            hits.append({"case_title": title_text[:180], "parties": party_text[:200], "url": case_url})

        if hits:
            return {
                "source": "putusan_ma",
                "status": "flagged",
                "match_confidence": best_conf,
                "severity": "medium",
                "record_summary": {"hits": hits[:5], "count": len(hits)},
                "source_url": search_url,
            }
        return {
            "source": "putusan_ma",
            "status": "clear",
            "match_confidence": "exact",
            "severity": "low",
            "record_summary": {"hits": [], "count": 0},
            "source_url": search_url,
        }
    except Exception as e:
        _record_failure(domain)
        return {
            "source": "putusan_ma",
            "status": "partial_error",
            "match_confidence": "needs_verification",
            "severity": "low",
            "record_summary": {"error": str(e)[:200]},
            "source_url": search_url,
        }
