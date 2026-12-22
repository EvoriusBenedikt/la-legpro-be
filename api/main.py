import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dotenv import load_dotenv
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(BASE_DIR, ".env"), override=True)

import logging
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

# ── File logging setup ──────────────────────────────────────────────────────
_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.log")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(message)s",
    handlers=[
        logging.FileHandler(_LOG_PATH, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
# Redirect all print() calls to the logger so nothing is missed
import builtins as _builtins
_real_print = _builtins.print
def _log_print(*args, **kwargs):
    msg = " ".join(str(a) for a in args)
    logging.info(msg)
_builtins.print = _log_print

# Setup Paths for Parser (internal_docs.py and some routers import pdf_parser from there)
sys.path.append(os.path.join(BASE_DIR, "parser"))

# ── App imports (after load_dotenv: llm_client/email_service read env at import time) ──
import auth
import history
import internal_docs
import templates
from routers import admin, admin_access_grants, engineer, platform_companies, metering, tenant_policies
from routers import chat, chat_attachments, repository, knowledge_graph
from routers import compliance, scraper, taxonomy, rag_sources, editor, custom_rules, sso, public_demo, summary_reports, inspection_sheets, sop_studio, policy_analysis
from routers.notification import router as notification_router
from services.app_config import docs_kwargs
from services.app_state import API_STATS
from services.db_service import init_main_db
from services.scheduler import start_background_loops

# Setup FastAPI App
# Swagger/ReDoc/OpenAPI are off unless ENABLE_DOCS=true (services/app_config.py).
app = FastAPI(title="Legal Analyzer API", **docs_kwargs())

# ── In-memory API stats for monitoring (FR-31) ──────────────────────────────
# API_STATS / ACTIVE_TASKS live in services.app_state so the middleware below
# and the routers (engineer, repository) all mutate the SAME dict objects.
# Previously `from main import API_STATS` in engineer.py loaded a second
# instance of main.py under `uvicorn api.main:app`, so the stats endpoint
# read dicts the middleware never wrote to.

@app.middleware("http")
async def track_api_stats(request, call_next):
    import time
    from collections import deque

    status_code = 200
    t0 = time.perf_counter()
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    except Exception:
        status_code = 500
        raise
    finally:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        route_obj = request.scope.get("route")
        route = route_obj.path if (route_obj and hasattr(route_obj, "path")) else ("(unmatched)" if status_code == 404 else request.url.path)
        if route not in API_STATS:
            if len(API_STATS) < 300:
                API_STATS[route] = {"total": 0, "errors": 0, "latencies_ms": deque(maxlen=200)}
        if route in API_STATS:
            API_STATS[route]["total"] += 1
            if status_code >= 400:
                API_STATS[route]["errors"] += 1
            if "latencies_ms" not in API_STATS[route]:
                API_STATS[route]["latencies_ms"] = deque(maxlen=200)
            API_STATS[route]["latencies_ms"].append(elapsed_ms)


# ── Liveness probe for container healthchecks ───────────────────────────────
# Unauthenticated BY DESIGN: docker-compose healthchecks carry no credentials,
# and /api/engineer/health (the FR-31 metrics endpoint) is role-guarded. This
# returns a constant and touches nothing; readiness is covered by the postgres
# healthcheck + depends_on, so no DB work belongs here.
@app.get("/api/healthz", include_in_schema=False)
async def healthz():
    return {"status": "ok"}


# ── Startup: contract-expiration email alerts (APScheduler cron) ────────────
@app.on_event("startup")
def startup_event():
    from services.alert_scheduler import start_scheduler
    start_scheduler()

# ── Startup: system metrics & backup asyncio loops ──────────────────────────
@app.on_event("startup")
async def async_startup_event():
    start_background_loops()

# ── Startup: warm ML singletons in the background (2026-09-29 RAG audit) ────
# The embedder (~10 s) and cross-encoder reranker (~2 s) are lazy singletons;
# without warmup the first chat query after every restart paid both loads.
# A background thread keeps readiness fast; the double-checked locks in
# embed_service.get_embedder / rag_service.get_reranker make a concurrent
# first query wait for the warm load instead of double-loading.
@app.on_event("startup")
def warm_ml_models():
    import threading

    def _warm():
        try:
            from services.embed_service import embed_query
            embed_query("warmup")
            from services.rag_service import get_reranker
            get_reranker().predict([["warmup", "warmup"]])
            print("[Startup] ML models warm (embedder + reranker).")
        except Exception as e:
            print(f"[Startup] ML warmup failed (models will lazy-load on first use): {e}")

    threading.Thread(target=_warm, daemon=True).start()

# ── Shutdown: release the PG connection pool (Migration M3) ─────────────────
@app.on_event("shutdown")
def shutdown_event():
    from services.pg_service import close_pool
    close_pool()

# Chat attachments (2026-10-12): a restart kills in-flight PDF extraction
# jobs, so 'processing' rows past the staleness threshold would spin forever.
# One UPDATE at startup flips them to failed with a re-upload instruction.
@app.on_event("startup")
def sweep_stale_chat_attachments():
    try:
        from services.attachment_service import sweep_stale_processing
        n = sweep_stale_processing()
        if n:
            print(f"[Startup] Chat-attachment sweep: {n} stale 'processing' row(s) marked failed.")
    except Exception as e:
        print(f"[Startup] Chat-attachment sweep failed: {e}")

# ── Init DB for metadata ────────────────────────────────────────────────────
if not os.environ.get("PYTEST_CURRENT_TEST"):
    init_main_db()

app.include_router(auth.router, prefix="/api/auth", tags=["auth"])
app.include_router(sso.router)
app.include_router(history.router, prefix="/api", tags=["history"])
app.include_router(internal_docs.router, prefix="/api", tags=["internal_docs"])
app.include_router(templates.router, prefix="/api", tags=["templates"])

app.include_router(admin.router)
app.include_router(admin_access_grants.router)
app.include_router(engineer.router)
app.include_router(platform_companies.router)
app.include_router(metering.router)
app.include_router(tenant_policies.router)
app.include_router(chat.router)
app.include_router(chat_attachments.router)
app.include_router(repository.router)
app.include_router(knowledge_graph.router)
app.include_router(compliance.router)
# rag_sources.router carries prefix="/api" on the router object (like
# repository/compliance), so it is included with NO prefix= kwarg.
app.include_router(rag_sources.router)
app.include_router(editor.router)
app.include_router(custom_rules.router)
app.include_router(taxonomy.router, prefix="/api", tags=["taxonomy"])
app.include_router(scraper.router, prefix="/api", tags=["scraper"])
app.include_router(notification_router, prefix="/api", tags=["notification"])
app.include_router(public_demo.router)
app.include_router(summary_reports.router)
app.include_router(inspection_sheets.router)
app.include_router(sop_studio.router)
app.include_router(policy_analysis.router)

# Serve local PDFs as static files
PDFS_DIR = os.path.join(BASE_DIR, "data", "pdfs")
os.makedirs(PDFS_DIR, exist_ok=True)
# NOTE: We do NOT use app.mount(StaticFiles) because Starlette mounts bypass CORS middleware.
# Instead we use a regular route (/api/pdf/{filename}, in routers/repository.py) which correctly gets CORS headers.

# Setup CORS to allow frontend communication.
# Tightened: explicit origins (wildcard "*" is rejected by browsers when
# allow_credentials=True, so credentials never worked cross-origin anyway).
# Override per environment, e.g. ALLOWED_ORIGINS="https://app.example.com,http://localhost:5173"
ALLOWED_ORIGINS = [
    o.strip()
    for o in os.getenv(
        "ALLOWED_ORIGINS",
        "https://legal-analyzer.lintasarta.dev,http://localhost:5173,http://localhost:5174,http://localhost:3000,http://localhost",
    ).split(",")
    if o.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # The audit-export download (admin.py) names its file via
    # Content-Disposition; without exposure the browser hides the header
    # from cross-origin JS and the FE falls back to a local filename.
    expose_headers=["Content-Disposition"],
)
