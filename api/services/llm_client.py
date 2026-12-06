"""Canonical LLM transport client (OpenAI-compatible LLM/VLM endpoints).

Phase 2 refactor note: replaces legacy call_glm / get_glm_session naming with
call_llm / call_llm_vision / get_llm_session while keeping full transport
contract (URL handling, payload, retry env knobs, HTTPException status codes,
llm_metrics logging, and user-facing messages).
"""
import os
import json
import re
import time
import base64
import threading
import contextvars
from contextlib import contextmanager
import requests
from typing import Optional
from urllib.parse import urlparse
from fastapi import HTTPException
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from services import pg_service

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# ── LLM API Config ──────────────────────────────────────────────────────────
API_BASE_URL = os.getenv("MODEL_BASE_URL", "https://console.labahasa.ai/v1").rstrip("/")
API_KEY      = os.getenv("MODEL_API_KEY", "")
LLM_MODEL      = os.getenv("LLM_MODEL", "llama-4-maverick-instruct")
FAST_LLM_MODEL = os.getenv("FAST_LLM_MODEL") or LLM_MODEL
VLM_MODEL      = os.getenv("VLM_MODEL") or LLM_MODEL
LLM_MAX_ATTEMPTS = int(os.getenv("LLM_MAX_ATTEMPTS") or os.getenv("GLM_MAX_ATTEMPTS", "5"))
LLM_RETRY_BACKOFF_BASE = float(os.getenv("LLM_RETRY_BACKOFF_BASE") or os.getenv("GLM_RETRY_BACKOFF_BASE", "0.8"))
LLM_MAX_CONCURRENCY = max(1, int(os.getenv("LLM_MAX_CONCURRENCY", "16")))
_llm_semaphore = threading.BoundedSemaphore(LLM_MAX_CONCURRENCY)

_llm_usage_var: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "llm_usage_accumulator", default=None
)


@contextmanager
def track_llm_usage():
    """Accumulate tokens_used, input_tokens, output_tokens, latency_ms, and model_name across LLM calls in this context."""
    usage = {
        "model_name": LLM_MODEL,
        "tokens_used": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "latency_ms": 0,
    }
    token = _llm_usage_var.set(usage)
    try:
        yield usage
    finally:
        _llm_usage_var.reset(token)


def _record_usage(
    model_name: str,
    tokens: int,
    latency_ms: int,
    input_tokens: int = 0,
    output_tokens: int = 0,
) -> None:
    acc = _llm_usage_var.get()
    if acc is not None:
        acc["model_name"] = model_name or acc.get("model_name") or LLM_MODEL
        acc["tokens_used"] = int(acc.get("tokens_used", 0)) + int(tokens or 0)
        acc["input_tokens"] = int(acc.get("input_tokens", 0)) + int(input_tokens or 0)
        acc["output_tokens"] = int(acc.get("output_tokens", 0)) + int(output_tokens or 0)
        acc["latency_ms"] = int(acc.get("latency_ms", 0)) + int(latency_ms or 0)

if not API_BASE_URL or not API_KEY:
    print("[WARNING] MODEL_BASE_URL or MODEL_API_KEY is not set in .env — LLM calls will fail.")

_llm_session: Optional[requests.Session] = None

GENERIC_LLM_ERROR_MESSAGE = (
    "Layanan AI sedang mengalami gangguan koneksi sementara. "
    "Silakan coba lagi dalam beberapa saat."
)

_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


def is_tls_verify_enabled() -> bool:
    """Return True unless LLM_TLS_VERIFY is explicitly set to false/0/no."""
    raw = os.getenv("LLM_TLS_VERIFY", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


def get_allowed_hosts() -> set[str]:
    """Return lowercase set of allowed outbound LLM hostnames from LLM_ALLOWED_HOSTS."""
    raw = os.getenv("LLM_ALLOWED_HOSTS", "").strip()
    if not raw:
        return set()
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def is_no_training_mode() -> bool:
    """Return True when LLM_NO_TRAINING_MODE is enabled."""
    return os.getenv("LLM_NO_TRAINING_MODE", "true").strip().lower() in ("1", "true", "yes", "on")


def _validate_egress_url(url: str) -> None:
    """Enforce LLM_ALLOWED_HOSTS allowlist when configured (Case 24)."""
    allowed = get_allowed_hosts()
    if not allowed:
        return
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host not in allowed:
        try:
            from services.db_service import log_audit
            log_audit(
                user_id="system",
                action_type="EGRESS_BLOCKED",
                resource_id=host or url[:80],
                details=f"Blocked outbound LLM request to unapproved host '{host}'",
            )
        except Exception:
            pass
        raise HTTPException(
            status_code=403,
            detail=f"Outbound LLM host '{host}' is not in LLM_ALLOWED_HOSTS.",
        )


def reset_llm_session() -> None:
    """Reset cached HTTP session (used when TLS config changes or in tests)."""
    global _llm_session
    _llm_session = None


def get_llm_session() -> requests.Session:
    """Build a reusable HTTP session with connect-level retries only (read/status
    retries are managed once by call_llm / call_llm_vision to avoid 3x5=15
    multiplied waits)."""
    global _llm_session
    if _llm_session is None:
        session = requests.Session()
        ca_bundle = os.getenv("LLM_CA_BUNDLE", "").strip()
        if ca_bundle:
            session.verify = ca_bundle
        else:
            tls_verify = is_tls_verify_enabled()
            session.verify = tls_verify
            if not tls_verify:
                import urllib3
                urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

        retry_cfg = Retry(
            total=2,
            connect=2,
            read=0,
            status=0,
            backoff_factor=0.4,
            allowed_methods=frozenset(["POST"]),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry_cfg, pool_connections=10, pool_maxsize=20)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        _llm_session = session
    return _llm_session

def is_transient_network_error(err: Exception | None) -> bool:
    if err is None:
        return False
    text = str(err).lower()
    transient_markers = [
        "name resolution",
        "failed to resolve",
        "getaddrinfo failed",
        "remote end closed connection",
        "connection aborted",
        "connection reset",
        "temporarily unavailable",
        "timed out",
        "timeout",
    ]
    return any(marker in text for marker in transient_markers)


def extract_json(raw: str):
    """Parse the JSON object/array out of an LLM response (Migration M4).

    llama-4-maverick via MODEL_BASE_URL sometimes prefixes a prose preamble
    ("Berikut adalah ...:\\n```json\\n{...}\\n```") or appends trailing
    commentary, after which a bare json.loads on the fence-stripped text
    fails -- this silently killed KG extraction during the M3 smokes (see
    bug_reports.md). Strategy: strip markdown fences anywhere, try a direct
    parse, then fall back to the outermost {...} span, then the outermost
    [...] span (some prompts ask for bare arrays).

    Raises json.JSONDecodeError when nothing parseable is found, so the
    pre-existing `except json.JSONDecodeError` handlers at call sites keep
    working unchanged.
    """
    if not raw or not isinstance(raw, str):
        raise json.JSONDecodeError(
            "empty or non-string LLM response", "" if raw is None else str(raw), 0)
    text = re.sub(r'```json|```', '', raw).strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    # Candidate spans: outermost {...} and outermost [...], tried in order of
    # where they OPEN -- a prose-wrapped array [{"a":1}] must win over the
    # object nested inside it (fixed after the M4 unit battery caught the
    # fixed-order version returning the inner object).
    spans = []
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        i, j = text.find(open_ch), text.rfind(close_ch)
        if i != -1 and j > i:
            spans.append((i, text[i:j + 1]))
    for _, candidate in sorted(spans, key=lambda s: s[0]):
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    raise json.JSONDecodeError(
        "no parseable JSON object/array in LLM response", text, 0)


def call_llm(
    messages: list,
    temperature: float = 0.1,
    timeout: int = 90,
    max_attempts: Optional[int] = None,
    max_tokens: Optional[int] = None,
    thinking: Optional[bool] = None,
    model: Optional[str] = None,
) -> str:
    """
    Unified LLM API caller (OpenAI-compatible).
    Returns the assistant message content string.
    Raises HTTPException on failure.
    """
    selected_model = model or LLM_MODEL
    if API_BASE_URL.endswith("/chat/completions"):
        url = API_BASE_URL
    else:
        url = f"{API_BASE_URL}/chat/completions"

    _validate_egress_url(url)

    print(f"DEBUG: Calling LLM at URL: {url}")
    print(f"DEBUG: Model: {selected_model}")
    print(f"DEBUG: API Key configured: {'Yes' if API_KEY else 'No (EMPTY)'}")

    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json"
    }
    if is_no_training_mode():
        headers["X-No-Training"] = "true"
        headers["X-Zero-Data-Retention"] = "true"
    payload: dict = {
        "model": selected_model,
        "messages": messages,
        "temperature": temperature,
        "stream": False
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    if thinking is False:
        payload["chat_template_kwargs"] = {"enable_thinking": False}

    attempts = max(1, max_attempts if max_attempts is not None else LLM_MAX_ATTEMPTS)
    last_error: Exception | None = None
    session = get_llm_session()

    for attempt in range(1, attempts + 1):
        try:
            start_time = time.time()
            # Tuple timeout: (connect_timeout, read_timeout)
            with _llm_semaphore:
                resp = session.post(url, json=payload, headers=headers, timeout=(15, timeout))
            latency_ms = int((time.time() - start_time) * 1000)

            if not resp.ok:
                body_snippet = (resp.text or "")[:300]
                print(f"LLM non-2xx response (attempt {attempt}/{attempts}): status={resp.status_code}, body={body_snippet}")
                if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < attempts:
                    sleep_s = LLM_RETRY_BACKOFF_BASE * (2 ** (attempt - 1))
                    time.sleep(sleep_s)
                    continue
                raise HTTPException(
                    status_code=503 if resp.status_code in _RETRYABLE_STATUS_CODES else 500,
                    detail=GENERIC_LLM_ERROR_MESSAGE
                )

            data = resp.json()
            usage_obj = data.get("usage", {}) or {}
            in_tok = int(usage_obj.get("prompt_tokens", 0) or 0)
            out_tok = int(usage_obj.get("completion_tokens", 0) or 0)
            tokens = int(usage_obj.get("total_tokens", 0) or (in_tok + out_tok))
            cost = (tokens / 1000.0) * 0.001
            _record_usage(data.get("model") or LLM_MODEL, tokens, latency_ms, in_tok, out_tok)
            try:
                pg_service.execute(
                    "INSERT INTO llm_metrics (endpoint, tokens_used, latency_ms, cost_estimate) "
                    "VALUES (%s, %s, %s, %s)",
                    ("chat_completions", tokens, latency_ms, cost),
                )
            except Exception:
                pass
            msg = data["choices"][0]["message"]
            content = msg.get("content")
            if content is None:
                content = msg.get("reasoning_content") or msg.get("reasoning") or ""
            return content
        except HTTPException:
            raise
        except requests.exceptions.RequestException as e:
            last_error = e
            print(f"LLM request attempt {attempt}/{attempts} failed: {e}")
            if attempt < attempts:
                sleep_s = LLM_RETRY_BACKOFF_BASE * (2 ** (attempt - 1))
                time.sleep(sleep_s)
                continue
            break
        except (KeyError, IndexError, TypeError) as e:
            print(f"Unexpected LLM response format: {e}")
            raise HTTPException(status_code=500, detail=GENERIC_LLM_ERROR_MESSAGE)

    if is_transient_network_error(last_error):
        raise HTTPException(status_code=503, detail=GENERIC_LLM_ERROR_MESSAGE)
    raise HTTPException(status_code=500, detail=GENERIC_LLM_ERROR_MESSAGE)


def vlm_extract_page_image(page) -> str:
    """
    Render a PyMuPDF page as a crisp JPEG image and return base64-encoded string.
    Uses 2x scale (~192 DPI) with 88% JPEG quality: ~9x smaller payload than PNG
    with zero loss in OCR legibility, drastically reducing network transmission and latency.
    """
    import fitz
    mat = fitz.Matrix(2, 2)
    pix = page.get_pixmap(matrix=mat, colorspace=fitz.csRGB)
    return base64.b64encode(pix.tobytes("jpeg", jpg_quality=88)).decode("utf-8")


def call_fast_llm(
    messages: list,
    temperature: float = 0.1,
    timeout: int = 90,
    max_attempts: Optional[int] = None,
    max_tokens: Optional[int] = None,
    thinking: Optional[bool] = None,
) -> str:
    """High-throughput LLM caller using FAST_LLM_MODEL (falls back to LLM_MODEL)."""
    return call_llm(
        messages,
        temperature=temperature,
        timeout=timeout,
        max_attempts=max_attempts,
        max_tokens=max_tokens,
        thinking=thinking,
        model=FAST_LLM_MODEL,
    )


def call_llm_vision(image_b64: str, prompt: str, timeout: int = 90, mime_type: str = "image/jpeg") -> str:
    """
    Send a page image to the vision (multimodal) API.
    Returns the extracted text content.
    """
    if API_BASE_URL.endswith("/chat/completions"):
        url = API_BASE_URL
    else:
        url = f"{API_BASE_URL}/chat/completions"

    _validate_egress_url(url)

    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json"
    }
    if is_no_training_mode():
        headers["X-No-Training"] = "true"
        headers["X-Zero-Data-Retention"] = "true"
    payload = {
        "model": VLM_MODEL,
        "messages": [{
            "role": "user",
            "content": [
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime_type};base64,{image_b64}"}
                },
                {
                    "type": "text",
                    "text": prompt
                }
            ]
        }],
        "temperature": 0.0,
        "stream": False
    }
    session = get_llm_session()
    attempts = 2
    for attempt in range(1, attempts + 1):
        start_time = time.time()
        resp = session.post(url, json=payload, headers=headers, timeout=(15, timeout))
        latency_ms = int((time.time() - start_time) * 1000)

        if resp.ok:
            data = resp.json()
            usage_obj = data.get("usage", {}) or {}
            in_tok = int(usage_obj.get("prompt_tokens", 0) or 0)
            out_tok = int(usage_obj.get("completion_tokens", 0) or 0)
            tokens = int(usage_obj.get("total_tokens", 0) or (in_tok + out_tok))
            cost = (tokens / 1000.0) * 0.001
            _record_usage(data.get("model") or VLM_MODEL, tokens, latency_ms, in_tok, out_tok)
            try:
                pg_service.execute(
                    "INSERT INTO llm_metrics (endpoint, tokens_used, latency_ms, cost_estimate) "
                    "VALUES (%s, %s, %s, %s)",
                    ("vlm_vision", tokens, latency_ms, cost),
                )
            except Exception:
                pass
            msg = data["choices"][0]["message"]
            content = msg.get("content")
            if content is None:
                content = msg.get("reasoning_content") or msg.get("reasoning") or ""
            return content
        if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < attempts:
            time.sleep(LLM_RETRY_BACKOFF_BASE * attempt)
            continue
        print(f"VLM page extraction failed: {resp.status_code} {resp.text[:200]}")
        return ""
    return ""


VLM_PAGE_PROMPT = (
    "Ekstrak SEMUA teks dari dokumen ini secara akurat dengan panduan berikut:\n"
    "1. Teks Biasa & Judul: Ekstrak semua teks secara lengkap dan akurat. Perbaiki salah ketik/typo visual hasil OCR "
    "(misalnya huruf 'l' yang seharusnya 'I' atau 'J') agar membentuk kalimat bahasa Indonesia baku yang masuk akal. "
    "Pertahankan penomoran pasal, ayat, dan hierarki dokumen.\n"
    "2. Tabel & Matriks: Jika halaman memiliki tabel, format sebagai tabel Markdown standar (| Kolom 1 | Kolom 2 |) "
    "dengan baris header dan pemisah yang rapi. "
    "Setiap tabel WAJIB memakai satu baris header, baris pemisah `|---|---|`, dan jumlah kolom yang SAMA di setiap baris. "
    "Jangan menyisipkan baris kosong di tengah tabel; sel kosong tulis sebagai spasi. Tabel yang berlanjut dari halaman sebelumnya tetap ditulis sebagai tabel.\n"
    "3. Diagram Alir & Flowchart (misal SOP / Prosedur Eskalasi / Swimlane / Metodologi): Jangan memotong teks secara acak melintasi kolom. "
    "Tulis judul prosedur sebagai `### Diagram Alir: <judul>`, lalu setiap swimlane/pihak sebagai `**Swimlane: <pihak>**`, "
    "lalu langkah-langkahnya sebagai daftar bernomor berurutan (`1. ...`), tuliskan keputusan sebagai `Jika <kondisi> -> <langkah berikutnya>`. "
    "Jangan menggambarkan diagram sebagai tabel satu kolom.\n"
    "4. Tanda Tangan & Paraf: Jangan mentranskripsi coretan tinta atau paraf tangan menjadi karakter acak (seperti ';;;...' atau 'nOZI'). "
    "Untuk SETIAP blok tanda tangan yang terlihat di halaman (termasuk yang hanya berupa coretan/stempel), tulis satu baris tersendiri "
    "dengan format `[Tanda Tangan: <Nama Perusahaan> - <Nama Penandatangan>, <Jabatan>]` (atau `[Paraf: <Nama Pihak>]`), "
    "ditempatkan persis pada posisi urutan dokumen di mana tanda tangan itu muncul. Jangan melewatkan blok tanda tangan.\n"
    "5. Format keluaran: Keluarkan HANYA isi dokumen. DILARANG menulis kalimat pembuka/penutup seperti 'Berikut adalah ekstraksi teks...', "
    "DILARANG memakai pagar kode (```), dan DILARANG memakai penebalan markdown `**...**` untuk teks biasa "
    "(gunakan `**` hanya untuk label swimlane). Jangan menambahkan komentar meta atau opini di luar teks dokumen. "
    "Jangan mengulang judul pasal dua kali."
)
