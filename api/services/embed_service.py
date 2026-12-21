"""Query/document embedding for the pgvector store.

Supports two modes:
1. Remote OpenAI-compatible ``/embeddings`` API when ``EMBEDDING_MODEL`` is set
   (uses ``MODEL_BASE_URL`` and ``MODEL_API_KEY`` and skips loading the local
   SentenceTransformer model).
2. Local ``SentenceTransformer`` fallback using ``EMBEDDER_MODEL_NAME``
   (default ``all-MiniLM-L6-v2``) when ``EMBEDDING_MODEL`` is unset.

Outputs are pgvector text literals ("[v1,v2,...]") for use with ``%s::halfvec``
casts.
"""
import math
import os
import concurrent.futures
import threading
import time

import requests
from requests.adapters import HTTPAdapter

from services.pg_service import vector_literal

EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", "").strip()
EMBEDDER_MODEL_NAME = os.environ.get("EMBEDDER_MODEL_NAME", "all-MiniLM-L6-v2")

_EMBED_BATCH_SIZE = 32
_EMBED_TIMEOUT_SECS = 60
_EMBED_MAX_ATTEMPTS = 3

_embedder = None
_embedder_lock = threading.Lock()
_embed_session: requests.Session | None = None
_embed_session_lock = threading.Lock()


def _get_embed_session() -> requests.Session:
    global _embed_session
    with _embed_session_lock:
        if _embed_session is None:
            s = requests.Session()
            adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8)
            s.mount("https://", adapter)
            s.mount("http://", adapter)
            _embed_session = s
        return _embed_session


def _get_api_config() -> tuple[str, str, str]:
    """Read remote embedding configuration at call time from environment."""
    model = os.environ.get("EMBEDDING_MODEL", "").strip()
    # Dedicated embedding endpoint/key take precedence; fall back to the shared LLM ones.
    base_url = (
        os.environ.get("EMBEDDING_BASE_URL", "").strip()
        or os.environ.get("MODEL_BASE_URL", "").strip()
    ).rstrip("/")
    api_key = (
        os.environ.get("EMBEDDING_API_KEY", "").strip()
        or os.environ.get("MODEL_API_KEY", "").strip()
    )
    return model, base_url, api_key


def _l2_normalize(vec: list[float]) -> list[float]:
    """Normalize a vector to unit L2 length for cosine similarity."""
    norm = math.sqrt(sum(x * x for x in vec))
    if norm > 0.0:
        return [x / norm for x in vec]
    return vec


def _embed_via_api(texts: list[str]) -> list[str]:
    """Embed texts using the configured OpenAI-compatible /embeddings endpoint."""
    model, base_url, api_key = _get_api_config()
    if not base_url:
        raise RuntimeError("MODEL_BASE_URL must be set when EMBEDDING_MODEL is configured.")
    if not api_key:
        raise RuntimeError("MODEL_API_KEY must be set when EMBEDDING_MODEL is configured.")

    url = f"{base_url}/embeddings"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    session = _get_embed_session()

    batches = [
        texts[start : start + _EMBED_BATCH_SIZE]
        for start in range(0, len(texts), _EMBED_BATCH_SIZE)
    ]

    def _embed_batch(batch: list[str]) -> list[str]:
        payload = {"model": model, "input": batch}
        last_err: Exception | None = None
        for attempt in range(1, _EMBED_MAX_ATTEMPTS + 1):
            try:
                resp = session.post(
                    url, headers=headers, json=payload, timeout=_EMBED_TIMEOUT_SECS
                )
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < _EMBED_MAX_ATTEMPTS:
                    time.sleep(0.8 * (2 ** (attempt - 1)))
                    continue
                resp.raise_for_status()
                body = resp.json()
                items = sorted(body["data"], key=lambda item: item.get("index", 0))
                if len(items) != len(batch):
                    raise RuntimeError(
                        f"Embeddings API returned {len(items)} vectors for {len(batch)} inputs."
                    )
                return [vector_literal(_l2_normalize(item["embedding"])) for item in items]
            except Exception as exc:
                last_err = exc
                if attempt < _EMBED_MAX_ATTEMPTS:
                    time.sleep(0.8 * (2 ** (attempt - 1)))
        raise RuntimeError(
            f"Embedding request failed for model '{model}': {last_err}"
        ) from last_err

    if len(batches) <= 1:
        return _embed_batch(batches[0]) if batches else []

    results: list[str] = []
    workers = min(4, len(batches))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for batch_vecs in pool.map(_embed_batch, batches):
            results.extend(batch_vecs)
    return results


def get_embedder():
    """Return the process-wide SentenceTransformer, loading it on first use.

    Only used when ``EMBEDDING_MODEL`` is unset.
    """
    global _embedder
    if _embedder is None:
        with _embedder_lock:
            if _embedder is None:
                from sentence_transformers import SentenceTransformer

                print(f"Initializing SentenceTransformer embedder: {EMBEDDER_MODEL_NAME}")
                _embedder = SentenceTransformer(EMBEDDER_MODEL_NAME)
    return _embedder


def embed_query(text: str) -> str:
    """Embed a single search query; returns a pgvector literal string."""
    model, _, _ = _get_api_config()
    if model:
        return _embed_via_api([text])[0]
    emb = get_embedder().encode([text], normalize_embeddings=True)[0]
    return vector_literal(emb)


def embed_documents(texts) -> list:
    """Embed a batch of chunk texts; returns pgvector literal strings."""
    texts = list(texts)
    if not texts:
        return []
    model, _, _ = _get_api_config()
    if model:
        return _embed_via_api(texts)
    embs = get_embedder().encode(
        texts, normalize_embeddings=True, batch_size=32, show_progress_bar=False
    )
    return [vector_literal(e) for e in embs]
