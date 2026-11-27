"""SSRF-safe URL sanitizer, DNS/global-IP guard & streaming fetcher."""
from __future__ import annotations

import hashlib
import ipaddress
import os
import socket
import tempfile
import urllib.parse
from typing import Optional

import httpx

MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024  # 25 MB hard ceiling
MAX_REDIRECTS = 3
_TRACKING_PARAMS = {"fbclid", "gclid", "mc_cid", "mc_eid"}
_SENSITIVE_PARAMS = {
    "token",
    "sig",
    "signature",
    "key",
    "auth",
    "access_token",
    "x-amz-signature",
    "x-amz-credential",
    "x-amz-security-token",
}
_USER_AGENT = "LegalAnalyzer-Importer/1.0"


class SafeFetchError(ValueError):
    """Base error for SSRF, URL validation, redirect, or download cap failures."""

    def __init__(self, message: str, outcome: str = "blocked_ssrf"):
        super().__init__(message)
        self.outcome = outcome


def _intranet_allowlist() -> set[str]:
    raw = os.environ.get("INTRANET_ALLOWLIST_HOSTS", "")
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def sanitize_and_normalize_url(raw_url: str) -> tuple[str, str, str]:
    """Validate HTTPS URL and return (fetch_url, sanitized_url, normalized_url_hash).

    - Rejects non-https schemes, embedded credentials, missing host, or non-443 ports.
    - `fetch_url` strips tracking params (`utm_*`, `fbclid`, `gclid`) while keeping signed params.
    - `sanitized_url` redacts sensitive query keys before UI/audit persistence.
    """
    cleaned = (raw_url or "").strip()
    parts = urllib.parse.urlsplit(cleaned)
    if parts.scheme.lower() != "https":
        raise SafeFetchError("Only https:// URLs are permitted.")
    if parts.username or parts.password:
        raise SafeFetchError("URLs containing embedded credentials are not permitted.")
    host = (parts.hostname or "").strip().lower()
    if not host:
        raise SafeFetchError("URL hostname is required.")
    if parts.port not in (None, 443):
        raise SafeFetchError("Only standard HTTPS port 443 is permitted.")

    query_pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    fetch_pairs: list[tuple[str, str]] = []
    sanitized_pairs: list[tuple[str, str]] = []
    for k, v in query_pairs:
        kl = k.lower()
        if kl.startswith("utm_") or kl in _TRACKING_PARAMS:
            continue
        fetch_pairs.append((k, v))
        if kl in _SENSITIVE_PARAMS or kl.startswith("x-amz-"):
            sanitized_pairs.append((k, "REDACTED"))
        else:
            sanitized_pairs.append((k, v))

    norm_path = parts.path or "/"
    fetch_url = urllib.parse.urlunsplit(("https", host, norm_path, urllib.parse.urlencode(fetch_pairs), ""))
    sanitized_url = urllib.parse.urlunsplit(("https", host, norm_path, urllib.parse.urlencode(sanitized_pairs), ""))
    url_hash = hashlib.sha256(fetch_url.encode("utf-8")).hexdigest()
    return fetch_url, sanitized_url, url_hash


def resolve_and_validate_global_ip(hostname: str, port: int = 443) -> str:
    """Resolve all A/AAAA records and ensure every IP is globally routable (unless allowlisted)."""
    host = hostname.strip().lower().strip("[]")
    if host in _intranet_allowlist() and port == 443:
        return host

    # Direct IP literal check
    try:
        ip_lit = ipaddress.ip_address(host)
        if not ip_lit.is_global:
            raise SafeFetchError("Private, loopback, or metadata IP addresses are not permitted.")
        return str(ip_lit)
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise SafeFetchError(f"Could not resolve hostname: {e}") from e

    if not infos:
        raise SafeFetchError("No DNS records found for hostname.")

    validated_ips: list[str] = []
    for info in infos:
        raw_ip = info[4][0].split("%")[0]
        ip_obj = ipaddress.ip_address(raw_ip)
        if getattr(ip_obj, "ipv4_mapped", None) is not None:
            ip_obj = ip_obj.ipv4_mapped
        if not ip_obj.is_global:
            raise SafeFetchError("Resolved IP belongs to a non-global/private network range.")
        validated_ips.append(str(ip_obj))

    return validated_ips[0]


def safe_stream_fetch(
    raw_url: str,
    dest_dir: Optional[str] = None,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
) -> dict:
    """Safely fetch an HTTPS URL with manual redirect validation & streaming byte cap.

    Returns dict: {local_path, file_sha256, final_url, final_sanitized_url, content_type, byte_size}.
    """
    fetch_url, sanitized_url, _ = sanitize_and_normalize_url(raw_url)
    timeout = httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=5.0)
    headers = {"User-Agent": _USER_AGENT}

    with httpx.Client(follow_redirects=False, timeout=timeout, headers=headers) as client:
        current_url = fetch_url
        current_sanitized = sanitized_url

        for _ in range(MAX_REDIRECTS + 1):
            parsed = urllib.parse.urlsplit(current_url)
            host = (parsed.hostname or "").lower()
            resolve_and_validate_global_ip(host, 443)

            try:
                with client.stream("GET", current_url) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("Location")
                        if not location:
                            raise SafeFetchError("Redirect missing Location header.")
                        joined = urllib.parse.urljoin(current_url, location)
                        current_url, current_sanitized, _ = sanitize_and_normalize_url(joined)
                        continue

                    if resp.status_code >= 400:
                        raise SafeFetchError(
                            f"Remote server returned HTTP {resp.status_code}.",
                            outcome="failed_http",
                        )

                    if dest_dir:
                        os.makedirs(dest_dir, exist_ok=True)
                    fd, tmp_path = tempfile.mkstemp(prefix="url_ref_", suffix=".bin", dir=dest_dir)
                    hasher = hashlib.sha256()
                    total = 0
                    try:
                        with os.fdopen(fd, "wb") as out:
                            for chunk in resp.iter_bytes(chunk_size=65536):
                                if not chunk:
                                    continue
                                total += len(chunk)
                                if total > max_bytes:
                                    raise SafeFetchError(
                                        "Remote document exceeds the 25 MB limit.",
                                        outcome="failed_size",
                                    )
                                hasher.update(chunk)
                                out.write(chunk)
                    except Exception:
                        if os.path.exists(tmp_path):
                            os.remove(tmp_path)
                        raise

                    return {
                        "local_path": tmp_path,
                        "file_sha256": hasher.hexdigest(),
                        "final_url": current_url,
                        "final_sanitized_url": current_sanitized,
                        "content_type": (resp.headers.get("Content-Type") or "").lower(),
                        "byte_size": total,
                    }
            except httpx.TimeoutException as e:
                raise SafeFetchError(f"Request timed out: {e}", outcome="failed_timeout") from e
            except httpx.HTTPError as e:
                raise SafeFetchError(f"Network error: {e}", outcome="failed_network") from e

    raise SafeFetchError("Too many redirects (max 3).", outcome="blocked_ssrf")
