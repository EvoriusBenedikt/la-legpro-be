# Legal Analyzer — Backend (`la-legpro-be`)

FastAPI + PostgreSQL 16 (`pgvector`) backend for the Legal Analyzer platform.

> For full-stack setup, **local vs. production differences**, and the complete environment variable reference, see the root [`../README.md`](../README.md).

---

## Architecture

- **API Server:** FastAPI (`api/main.py`) served by Uvicorn (`0.0.0.0:8000`, `--proxy-headers`) inside `legpro-backend` (`python:3.12-slim` + WeasyPrint native libs).
- **Database & Vector Store:** PostgreSQL 16 + `pgvector` (`legpro-postgres`, database `legpro`) using `halfvec(2560)` HNSW cosine indexes (`043_embedding_halfvec_2560.sql`) and GIN `tsvector` FTS (`'simple'`).
- **AI / ML Stack:**
  - OpenAI-compatible LLM & Vision (`MODEL_BASE_URL`, `MODEL_API_KEY`, `LLM_MODEL=llama-4-maverick-instruct`) via `api/services/llm_client.py`.
  - Remote OpenAI-compatible embeddings (`EMBEDDING_MODEL=qwen/qwen3-embedding-4b`, 2560-dim) via `api/services/embed_service.py`, with local `all-MiniLM-L6-v2` fallback (384-dim) when `EMBEDDING_MODEL` is unset.
  - Local CrossEncoder reranker (`ms-marco-MiniLM-L-6-v2`, CPU PyTorch) vendored in `data/models/`.

---

## Directory Structure

```text
la-legpro-be/
├── api/
│   ├── main.py                  # App entrypoint, CORS, /api/healthz, startup warmup, router mounts
│   ├── auth.py                  # JWT auth, 7-level RBAC ladder, lockout, password policy
│   ├── history.py               # Workspace & compliance history + atomic purge
│   ├── internal_docs.py         # Private internal reference documents
│   ├── templates.py             # Document template generation
│   ├── requirements.txt         # Pinned Python dependencies (CPU PyTorch + WeasyPrint)
│   ├── routers/                 # Domain routers:
│   │   ├── admin.py, admin_access_grants.py, engineer.py
│   │   ├── chat.py, chat_attachments.py
│   │   ├── compliance.py, custom_rules.py, summary_reports.py, inspection_sheets.py
│   │   ├── editor.py, sop_studio.py, policy_analysis.py
│   │   ├── repository.py, rag_sources.py, taxonomy.py, knowledge_graph.py
│   │   └── scraper.py, sso.py, notification.py, public_demo.py
│   ├── services/                # Business logic: rag_service, llm_client, embed_service,
│   │                            #   rbac_policy, prompt_guard, qa_audit_service, topic_classifier,
│   │                            #   bilingual_extractor, favorability, gap_detector,
│   │                            #   sop_service, sop_template_engine, policy_conflict_service,
│   │                            #   policy_impact_service, inspection_sheet_builder/docx/pdf,
│   │                            #   retention_service, backup_service, scheduler, alert_scheduler
│   ├── models/                  # Pydantic models
│   └── templates/               # LP_Template.docx, lembar_pemeriksaan.html
├── migrations/                  # Idempotent numbered SQL migrations (001_*.sql .. 051_*.sql)
├── parser/pdf_parser.py         # LegalDocumentParser & LegalChunker
├── scraper/                     # JDIH & OJK regulatory scrapers (run_all_scrapers.py)
├── vector_db/                   # Bulk ingestion & KB audit scripts (ingest.py, audit_kb.py, reingest_missing.py)
├── data/                        # Bind-mounted persistent data (models/, pdfs/, backups) — not in git
├── tests/                       # Pytest suite
├── scripts/                     # Benchmark & ops scripts (benchmark_platform.py)
├── Dockerfile                   # Multi-stage build (python:3.12-slim + WeasyPrint deps)
├── docker-compose.yml           # Production compose (no :8080 published; legpro-net only)
├── docker-compose.dev.yml       # Dev override (127.0.0.1:8080:8000 + ENABLE_DOCS=true)
└── docker-compose.override.yml  # Local auto-override (do NOT use in production)
```

---

## Running in Docker

### Local Dev Mode
Publishes `127.0.0.1:8080 -> 8000` and enables `/docs`:
```bash
docker network create legpro-net 2>/dev/null || true
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d
```
Apply migrations idempotently after PostgreSQL is healthy:
```bash
for f in migrations/*.sql; do
  docker exec -i legpro-postgres psql -U legpro -d legpro -v ON_ERROR_STOP=1 < "$f"
done
```
Code under `./api`, `./vector_db`, `./scraper`, and `./.env` is bind-mounted — after editing Python files, run:
```bash
docker restart legpro-backend
```

### Production Mode
Uses `docker-compose.yml` **alone** (port `8080` stays closed; only `legpro-frontend` nginx reaches `legpro-backend:8000` over `legpro-net`):
```bash
docker compose -f docker-compose.yml up -d --build
```
Verify health:
```bash
docker exec legpro-backend python -c "import urllib.request as u; print(u.urlopen('http://localhost:8000/api/healthz').read().decode())"
```

---

## Operations & Testing

- **Run tests:** `docker exec legpro-backend pytest -v`
- **KB Audit / Re-ingest:** `docker exec legpro-backend python vector_db/audit_kb.py` / `reingest_missing.py`
- **Run Scrapers:** `docker exec legpro-backend python run_all_scrapers.py`
- **Benchmark:** `docker exec legpro-backend python scripts/benchmark_platform.py --mode mock --concurrency 5 --requests 15`
