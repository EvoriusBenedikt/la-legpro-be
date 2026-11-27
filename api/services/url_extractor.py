"""Magic-byte format sniffing, auth-wall detection, ZIP-bomb guard & text extraction."""
from __future__ import annotations

import re
import urllib.parse
import zipfile

from lxml import html as lhtml

_MAX_DOCX_UNCOMPRESSED_BYTES = 80 * 1024 * 1024  # 80 MB ZIP-bomb guard
_MAX_SCANNED_PDF_PAGES = 100
_MIN_MEANINGFUL_CHARS = 200
_DIGITAL_DENSITY_THRESHOLD = 120.0

_AUTH_HOSTS = (
    "login.microsoftonline.com",
    "accounts.google.com",
    "login.live.com",
    "auth0.com",
    "okta.com",
)
_AUTH_PATH_FRAGMENTS = ("/login", "/signin", "/sign-in", "/oauth", "/sso", "/auth/")
_PASSWORD_INPUT_RE = re.compile(r"""<input[^>]+type\s*=\s*["']?password\b""", re.IGNORECASE)
_CLOUDFLARE_RE = re.compile(r"(cf-browser-verification|Just a moment\.\.\.|Attention Required!\s*\|\s*Cloudflare)", re.IGNORECASE)


class UrlExtractionError(ValueError):
    """Raised when fetched payload fails format, auth-wall, ZIP-bomb, or quality gates."""

    def __init__(self, message: str, outcome: str = "rejected_invalid"):
        super().__init__(message)
        self.outcome = outcome


def _detect_auth_wall(final_url: str, html_text: str) -> None:
    parsed = urllib.parse.urlsplit(final_url)
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    if any(host == ah or host.endswith(f".{ah}") for ah in _AUTH_HOSTS) or any(
        frag in path for frag in _AUTH_PATH_FRAGMENTS
    ):
        raise UrlExtractionError(
            "This page requires sign-in. Download the document and upload it via Upload File instead.",
            outcome="blocked_auth_wall",
        )
    if _PASSWORD_INPUT_RE.search(html_text) or _CLOUDFLARE_RE.search(html_text):
        raise UrlExtractionError(
            "This page requires sign-in or anti-bot verification. Download the document and upload it via Upload File instead.",
            outcome="blocked_auth_wall",
        )


def _extract_html_main_content(html_text: str, final_url: str) -> tuple[str, str]:
    """Extract clean main text via trafilatura when installed, or lxml fallback."""
    try:
        import trafilatura  # type: ignore

        extracted = trafilatura.bare_extraction(
            html_text,
            url=final_url,
            output_format="markdown",
            include_tables=True,
            include_comments=False,
        )
        if extracted:
            text = (extracted.get("text") or "").strip() if isinstance(extracted, dict) else (getattr(extracted, "text", "") or "").strip()
            title = (extracted.get("title") or "").strip() if isinstance(extracted, dict) else (getattr(extracted, "title", "") or "").strip()
            if text:
                return text, title[:180]
    except Exception:
        pass

    doc = lhtml.fromstring(html_text)
    title_nodes = doc.xpath("//title/text()")
    title = (title_nodes[0].strip() if title_nodes else "") or urllib.parse.urlparse(final_url).hostname or "External Reference"
    for bad in doc.xpath("//script|//style|//noscript|//nav|//footer|//header|//aside"):
        parent = bad.getparent()
        if parent is not None:
            parent.remove(bad)
    main_nodes = doc.xpath("//main | //article")
    target = main_nodes[0] if main_nodes else doc
    text = "\n".join(line.strip() for line in target.text_content().splitlines() if line.strip())
    return text, title[:180]


def _check_meaningful_length(text: str) -> None:
    stripped = re.sub(r"[\W_]+", "", text or "", flags=re.UNICODE)
    if len(stripped) < _MIN_MEANINGFUL_CHARS:
        raise UrlExtractionError(
            "Could not extract readable text (the page may require JavaScript or be empty).",
            outcome="rejected_too_short",
        )


def extract_url_payload(file_path: str, final_url: str, content_type: str = "") -> tuple[str, str, str]:
    """Sniff magic bytes and extract (text, title, format_kind) with all safety gates."""
    with open(file_path, "rb") as f:
        head = f.read(8192)

    # 1. PDF
    if head.startswith(b"%PDF-"):
        import fitz
        from services.rag_service import extract_text_hybrid

        doc = fitz.open(file_path)
        page_count = len(doc)
        total_chars = sum(len((doc.load_page(i).get_text("text") or "").strip()) for i in range(page_count))
        avg_chars = total_chars / max(1, page_count)
        if avg_chars < _DIGITAL_DENSITY_THRESHOLD and page_count > _MAX_SCANNED_PDF_PAGES:
            raise UrlExtractionError(
                f"Scanned PDF has {page_count} pages, exceeding the 100-page OCR limit for URL imports.",
                outcome="rejected_page_limit",
            )
        text = extract_text_hybrid(file_path)
        _check_meaningful_length(text)
        title = urllib.parse.unquote(urllib.parse.urlparse(final_url).path.rsplit("/", 1)[-1] or "") or "Imported PDF"
        return text, title[:180], "pdf"

    # 2. DOCX (ZIP-bomb guard)
    if head.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(file_path, "r") as zf:
                names = set(zf.namelist())
                if "word/document.xml" not in names:
                    raise UrlExtractionError(
                        "Unsupported ZIP archive (expected a .docx document).",
                        outcome="rejected_format",
                    )
                total_uncompressed = sum(info.file_size for info in zf.infolist())
                if total_uncompressed > _MAX_DOCX_UNCOMPRESSED_BYTES:
                    raise UrlExtractionError(
                        "DOCX archive exceeds the 80 MB uncompressed safety limit.",
                        outcome="rejected_zip_bomb",
                    )
        except zipfile.BadZipFile as e:
            raise UrlExtractionError("Corrupted DOCX archive.", outcome="rejected_format") from e

        from internal_docs import _extract_docx_text

        text = _extract_docx_text(file_path)
        _check_meaningful_length(text)
        title = urllib.parse.unquote(urllib.parse.urlparse(final_url).path.rsplit("/", 1)[-1] or "") or "Imported DOCX"
        return text, title[:180], "docx"

    # 3. HTML / Plain Text (UTF-8)
    with open(file_path, "rb") as f:
        raw_bytes = f.read()
    try:
        decoded = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as e:
        raise UrlExtractionError("Unsupported binary format (expected PDF, DOCX, or UTF-8 HTML).", outcome="rejected_format") from e

    sample_lower = decoded[:4096].lstrip().lower()
    if "<html" in sample_lower or "<!doctype html" in sample_lower or "text/html" in (content_type or ""):
        _detect_auth_wall(final_url, decoded)
        text, title = _extract_html_main_content(decoded, final_url)
    else:
        text = decoded
        title = urllib.parse.unquote(urllib.parse.urlparse(final_url).path.rsplit("/", 1)[-1] or "") or "Imported Text"

    _check_meaningful_length(text)
    return text, title, "html"
