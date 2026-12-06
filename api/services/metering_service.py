"""AI Metering, Plan Tiers, Quotas, and IDR Unit-Cost Service."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import HTTPException

from services import pg_service

TIER_PRESETS: dict[str, dict[str, int]] = {
    "starter": {
        "monthly_docs_limit": 50,
        "monthly_ocr_pages_limit": 500,
        "monthly_tokens_limit": 2_000_000,
    },
    "business": {
        "monthly_docs_limit": 250,
        "monthly_ocr_pages_limit": 2_500,
        "monthly_tokens_limit": 15_000_000,
    },
    "enterprise": {
        "monthly_docs_limit": 1_500,
        "monthly_ocr_pages_limit": 15_000,
        "monthly_tokens_limit": 100_000_000,
    },
}

DEFAULT_COST_CONFIG: dict[str, Any] = {
    "idr_per_1k_input_tokens": 15.0,
    "idr_per_1k_output_tokens": 60.0,
    "idr_per_ocr_page": 150.0,
    "idr_per_document": 500.0,
    "default_soft_cap_pct": 80,
}


def _month_bounds(month: Optional[str] = None) -> tuple[str, datetime, datetime]:
    """Return (YYYY-MM, start_utc, end_utc) for the requested or current month."""
    now = datetime.now(timezone.utc)
    if month:
        try:
            year_s, mon_s = month.strip().split("-", 1)
            year, mon = int(year_s), int(mon_s)
            start = datetime(year, mon, 1, tzinfo=timezone.utc)
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid month format. Expected YYYY-MM")
    else:
        start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)

    if start.month == 12:
        end = datetime(start.year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(start.year, start.month + 1, 1, tzinfo=timezone.utc)
    return f"{start.year:04d}-{start.month:02d}", start, end


def get_metering_config() -> dict[str, Any]:
    row = pg_service.query_one(
        "SELECT idr_per_1k_input_tokens, idr_per_1k_output_tokens, "
        "       idr_per_ocr_page, idr_per_document, default_soft_cap_pct "
        "FROM metering_config WHERE id = 1"
    )
    if not row:
        return dict(DEFAULT_COST_CONFIG)
    return {
        "idr_per_1k_input_tokens": float(row.get("idr_per_1k_input_tokens", 15.0)),
        "idr_per_1k_output_tokens": float(row.get("idr_per_1k_output_tokens", 60.0)),
        "idr_per_ocr_page": float(row.get("idr_per_ocr_page", 150.0)),
        "idr_per_document": float(row.get("idr_per_document", 500.0)),
        "default_soft_cap_pct": int(row.get("default_soft_cap_pct", 80)),
    }


def _resolve_effective_quota(quota_row: Optional[dict], default_soft_cap_pct: int) -> dict[str, Any]:
    tier = (quota_row or {}).get("tier") or "starter"
    if tier not in TIER_PRESETS:
        tier = "starter"
    preset = TIER_PRESETS[tier]

    docs_override = (quota_row or {}).get("monthly_docs_limit")
    ocr_override = (quota_row or {}).get("monthly_ocr_pages_limit")
    tok_override = (quota_row or {}).get("monthly_tokens_limit")
    soft_cap = (quota_row or {}).get("soft_cap_pct")
    enforce_hard = bool((quota_row or {}).get("enforce_hard_cap", False))

    return {
        "tier": tier,
        "monthly_docs_limit": int(docs_override) if docs_override is not None else preset["monthly_docs_limit"],
        "monthly_ocr_pages_limit": int(ocr_override) if ocr_override is not None else preset["monthly_ocr_pages_limit"],
        "monthly_tokens_limit": int(tok_override) if tok_override is not None else preset["monthly_tokens_limit"],
        "overrides": {
            "monthly_docs_limit": int(docs_override) if docs_override is not None else None,
            "monthly_ocr_pages_limit": int(ocr_override) if ocr_override is not None else None,
            "monthly_tokens_limit": int(tok_override) if tok_override is not None else None,
        },
        "soft_cap_pct": int(soft_cap) if soft_cap is not None else int(default_soft_cap_pct),
        "enforce_hard_cap": enforce_hard,
    }


def _metric_status(used: int, limit: int, soft_cap_pct: int) -> tuple[float, str]:
    if limit <= 0:
        return 0.0, "ok"
    pct = round((used / limit) * 100.0, 1)
    if used >= limit:
        return pct, "hard_cap"
    if pct >= soft_cap_pct:
        return pct, "soft_cap"
    return pct, "ok"


def _compute_idr_costs(usage: dict[str, int], cfg: dict[str, Any]) -> dict[str, float]:
    docs = usage["docs_analyzed"]
    ocr = usage["ocr_pages"]
    in_tok = usage["input_tokens"]
    out_tok = usage["output_tokens"]
    total_tok = usage["total_tokens"]

    # Fallback: if input/output split wasn't provided, attribute total_tokens 70/30
    if in_tok == 0 and out_tok == 0 and total_tok > 0:
        in_tok = int(total_tok * 0.7)
        out_tok = total_tok - in_tok

    token_cost = (in_tok / 1000.0) * cfg["idr_per_1k_input_tokens"] + (out_tok / 1000.0) * cfg["idr_per_1k_output_tokens"]
    ocr_cost = ocr * cfg["idr_per_ocr_page"]
    doc_cost = docs * cfg["idr_per_document"]
    total_cost = token_cost + ocr_cost + doc_cost
    unit_cost_per_doc = (total_cost / docs) if docs > 0 else 0.0

    return {
        "token_cost_idr": round(token_cost, 2),
        "ocr_cost_idr": round(ocr_cost, 2),
        "doc_cost_idr": round(doc_cost, 2),
        "total_cost_idr": round(total_cost, 2),
        "unit_cost_per_doc_idr": round(unit_cost_per_doc, 2),
    }


def record_usage_event(
    *,
    company_id: Optional[str],
    user_id: Optional[str],
    event_type: str,
    model_name: Optional[str] = None,
    docs_count: int = 0,
    ocr_pages: int = 0,
    input_tokens: int = 0,
    output_tokens: int = 0,
    total_tokens: int = 0,
) -> None:
    """Persist an AI usage event (best-effort so metering never breaks user flows)."""
    try:
        total = int(total_tokens or (int(input_tokens or 0) + int(output_tokens or 0)))
        pg_service.execute(
            "INSERT INTO ai_usage_events "
            "(company_id, user_id, event_type, model_name, docs_count, ocr_pages, input_tokens, output_tokens, total_tokens) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                company_id,
                user_id,
                event_type,
                model_name,
                int(docs_count or 0),
                int(ocr_pages or 0),
                int(input_tokens or 0),
                int(output_tokens or 0),
                total,
            ),
        )
    except Exception:
        pass


def get_tenant_metering(
    company_id: str,
    month: Optional[str] = None,
    include_costs: bool = False,
) -> dict[str, Any]:
    month_label, start, end = _month_bounds(month)
    cfg = get_metering_config()
    quota_row = pg_service.query_one(
        "SELECT tier, monthly_docs_limit, monthly_ocr_pages_limit, "
        "       monthly_tokens_limit, soft_cap_pct, enforce_hard_cap "
        "FROM company_quotas WHERE company_id = %s",
        (company_id,),
    )
    quota = _resolve_effective_quota(quota_row, cfg["default_soft_cap_pct"])

    agg = pg_service.query_one(
        "SELECT COALESCE(SUM(docs_count), 0) AS docs_analyzed, "
        "       COALESCE(SUM(ocr_pages), 0) AS ocr_pages, "
        "       COALESCE(SUM(input_tokens), 0) AS input_tokens, "
        "       COALESCE(SUM(output_tokens), 0) AS output_tokens, "
        "       COALESCE(SUM(total_tokens), 0) AS total_tokens "
        "FROM ai_usage_events "
        "WHERE company_id = %s AND created_at >= %s AND created_at < %s",
        (company_id, start, end),
    ) or {}

    usage = {
        "docs_analyzed": int(agg.get("docs_analyzed") or 0),
        "ocr_pages": int(agg.get("ocr_pages") or 0),
        "input_tokens": int(agg.get("input_tokens") or 0),
        "output_tokens": int(agg.get("output_tokens") or 0),
        "total_tokens": int(agg.get("total_tokens") or 0),
    }

    docs_pct, docs_status = _metric_status(usage["docs_analyzed"], quota["monthly_docs_limit"], quota["soft_cap_pct"])
    ocr_pct, ocr_status = _metric_status(usage["ocr_pages"], quota["monthly_ocr_pages_limit"], quota["soft_cap_pct"])
    tok_pct, tok_status = _metric_status(usage["total_tokens"], quota["monthly_tokens_limit"], quota["soft_cap_pct"])

    alerts: list[dict[str, Any]] = []
    for metric_key, label, st, pct in [
        ("docs_analyzed", "Documents Analyzed", docs_status, docs_pct),
        ("ocr_pages", "OCR Pages Processed", ocr_status, ocr_pct),
        ("total_tokens", "LLM Tokens", tok_status, tok_pct),
    ]:
        if st != "ok":
            alerts.append({
                "metric": metric_key,
                "label": label,
                "level": st,
                "pct": pct,
            })

    payload: dict[str, Any] = {
        "month": month_label,
        "company_id": company_id,
        "quota": quota,
        "usage": usage,
        "percentages": {
            "docs_analyzed": docs_pct,
            "ocr_pages": ocr_pct,
            "total_tokens": tok_pct,
        },
        "statuses": {
            "docs_analyzed": docs_status,
            "ocr_pages": ocr_status,
            "total_tokens": tok_status,
        },
        "alerts": alerts,
    }
    if include_costs:
        payload["costs_idr"] = _compute_idr_costs(usage, cfg)
    return payload


def check_quota_or_raise(company_id: Optional[str], metric: str = "docs_analyzed") -> None:
    """Enforce hard cap only when company_id is set AND enforce_hard_cap is True."""
    if not company_id:
        return
    try:
        metering = get_tenant_metering(company_id, include_costs=False)
    except Exception:
        return
    if not metering["quota"]["enforce_hard_cap"]:
        return
    if metering["statuses"].get(metric) == "hard_cap":
        raise HTTPException(
            status_code=429,
            detail=f"Monthly AI quota reached for {metric}. Please contact your administrator or Super Admin.",
        )


def get_platform_metering_overview(month: Optional[str] = None) -> dict[str, Any]:
    month_label, start, end = _month_bounds(month)
    cfg = get_metering_config()
    companies = pg_service.query(
        "SELECT id, name, slug, is_active FROM companies ORDER BY created_at ASC"
    ) or []
    quotas = pg_service.query(
        "SELECT company_id, tier, monthly_docs_limit, monthly_ocr_pages_limit, "
        "       monthly_tokens_limit, soft_cap_pct, enforce_hard_cap "
        "FROM company_quotas"
    ) or []
    quota_map = {q["company_id"]: q for q in quotas}

    usage_rows = pg_service.query(
        "SELECT company_id, "
        "       COALESCE(SUM(docs_count), 0) AS docs_analyzed, "
        "       COALESCE(SUM(ocr_pages), 0) AS ocr_pages, "
        "       COALESCE(SUM(input_tokens), 0) AS input_tokens, "
        "       COALESCE(SUM(output_tokens), 0) AS output_tokens, "
        "       COALESCE(SUM(total_tokens), 0) AS total_tokens "
        "FROM ai_usage_events "
        "WHERE created_at >= %s AND created_at < %s AND company_id IS NOT NULL "
        "GROUP BY company_id",
        (start, end),
    ) or []
    usage_map = {u["company_id"]: u for u in usage_rows}

    tenants: list[dict[str, Any]] = []
    total_idr = 0.0
    total_docs = 0
    total_ocr = 0
    total_tokens = 0

    for comp in companies:
        cid = comp["id"]
        quota = _resolve_effective_quota(quota_map.get(cid), cfg["default_soft_cap_pct"])
        raw_u = usage_map.get(cid) or {}
        usage = {
            "docs_analyzed": int(raw_u.get("docs_analyzed") or 0),
            "ocr_pages": int(raw_u.get("ocr_pages") or 0),
            "input_tokens": int(raw_u.get("input_tokens") or 0),
            "output_tokens": int(raw_u.get("output_tokens") or 0),
            "total_tokens": int(raw_u.get("total_tokens") or 0),
        }
        docs_pct, docs_status = _metric_status(usage["docs_analyzed"], quota["monthly_docs_limit"], quota["soft_cap_pct"])
        ocr_pct, ocr_status = _metric_status(usage["ocr_pages"], quota["monthly_ocr_pages_limit"], quota["soft_cap_pct"])
        tok_pct, tok_status = _metric_status(usage["total_tokens"], quota["monthly_tokens_limit"], quota["soft_cap_pct"])
        costs_idr = _compute_idr_costs(usage, cfg)

        total_idr += costs_idr["total_cost_idr"]
        total_docs += usage["docs_analyzed"]
        total_ocr += usage["ocr_pages"]
        total_tokens += usage["total_tokens"]

        tenants.append({
            "company_id": cid,
            "name": comp["name"],
            "slug": comp["slug"],
            "is_active": bool(comp.get("is_active", True)),
            "quota": quota,
            "usage": usage,
            "percentages": {
                "docs_analyzed": docs_pct,
                "ocr_pages": ocr_pct,
                "total_tokens": tok_pct,
            },
            "statuses": {
                "docs_analyzed": docs_status,
                "ocr_pages": ocr_status,
                "total_tokens": tok_status,
            },
            "costs_idr": costs_idr,
        })

    return {
        "month": month_label,
        "tiers": TIER_PRESETS,
        "config": cfg,
        "summary": {
            "total_cost_idr": round(total_idr, 2),
            "total_docs_analyzed": total_docs,
            "total_ocr_pages": total_ocr,
            "total_tokens": total_tokens,
            "avg_unit_cost_per_doc_idr": round(total_idr / total_docs, 2) if total_docs > 0 else 0.0,
        },
        "tenants": tenants,
    }


def update_company_quota(company_id: str, payload: dict[str, Any], actor_id: str) -> dict[str, Any]:
    comp = pg_service.query_one("SELECT id FROM companies WHERE id = %s", (company_id,))
    if not comp:
        raise HTTPException(status_code=404, detail="Company not found")

    tier = (payload.get("tier") or "starter").strip().lower()
    if tier not in TIER_PRESETS:
        raise HTTPException(status_code=400, detail=f"Invalid tier: {tier}")

    soft_cap = int(payload.get("soft_cap_pct", 80))
    if soft_cap < 10 or soft_cap > 100:
        raise HTTPException(status_code=400, detail="soft_cap_pct must be between 10 and 100")

    docs_lim = payload.get("monthly_docs_limit")
    ocr_lim = payload.get("monthly_ocr_pages_limit")
    tok_lim = payload.get("monthly_tokens_limit")
    enforce_hard = bool(payload.get("enforce_hard_cap", False))

    pg_service.execute(
        "INSERT INTO company_quotas "
        "(company_id, tier, monthly_docs_limit, monthly_ocr_pages_limit, monthly_tokens_limit, soft_cap_pct, enforce_hard_cap, updated_by, updated_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW()) "
        "ON CONFLICT (company_id) DO UPDATE SET "
        "  tier = EXCLUDED.tier, "
        "  monthly_docs_limit = EXCLUDED.monthly_docs_limit, "
        "  monthly_ocr_pages_limit = EXCLUDED.monthly_ocr_pages_limit, "
        "  monthly_tokens_limit = EXCLUDED.monthly_tokens_limit, "
        "  soft_cap_pct = EXCLUDED.soft_cap_pct, "
        "  enforce_hard_cap = EXCLUDED.enforce_hard_cap, "
        "  updated_by = EXCLUDED.updated_by, "
        "  updated_at = NOW()",
        (
            company_id,
            tier,
            int(docs_lim) if docs_lim is not None else None,
            int(ocr_lim) if ocr_lim is not None else None,
            int(tok_lim) if tok_lim is not None else None,
            soft_cap,
            enforce_hard,
            actor_id,
        ),
    )
    return get_tenant_metering(company_id, include_costs=True)


def update_global_metering_config(payload: dict[str, Any], actor_id: str) -> dict[str, Any]:
    in_rate = float(payload.get("idr_per_1k_input_tokens", 15.0))
    out_rate = float(payload.get("idr_per_1k_output_tokens", 60.0))
    ocr_rate = float(payload.get("idr_per_ocr_page", 150.0))
    doc_rate = float(payload.get("idr_per_document", 500.0))
    soft_pct = int(payload.get("default_soft_cap_pct", 80))

    if min(in_rate, out_rate, ocr_rate, doc_rate) < 0:
        raise HTTPException(status_code=400, detail="Unit cost rates cannot be negative")
    if soft_pct < 10 or soft_pct > 100:
        raise HTTPException(status_code=400, detail="default_soft_cap_pct must be between 10 and 100")

    pg_service.execute(
        "INSERT INTO metering_config "
        "(id, idr_per_1k_input_tokens, idr_per_1k_output_tokens, idr_per_ocr_page, idr_per_document, default_soft_cap_pct, updated_by, updated_at) "
        "VALUES (1, %s, %s, %s, %s, %s, %s, NOW()) "
        "ON CONFLICT (id) DO UPDATE SET "
        "  idr_per_1k_input_tokens = EXCLUDED.idr_per_1k_input_tokens, "
        "  idr_per_1k_output_tokens = EXCLUDED.idr_per_1k_output_tokens, "
        "  idr_per_ocr_page = EXCLUDED.idr_per_ocr_page, "
        "  idr_per_document = EXCLUDED.idr_per_document, "
        "  default_soft_cap_pct = EXCLUDED.default_soft_cap_pct, "
        "  updated_by = EXCLUDED.updated_by, "
        "  updated_at = NOW()",
        (in_rate, out_rate, ocr_rate, doc_rate, soft_pct, actor_id),
    )
    return get_metering_config()
