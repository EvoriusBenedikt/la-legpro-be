"""Event-driven counterparty screening orchestrator & 7-day TTL cache (Phase 3)."""
from __future__ import annotations

import concurrent.futures
import json
import uuid
from typing import Optional

from services import pg_service
from services.counterparty.adapters import screen_inaproc_blacklist, screen_putusan_ma
from services.counterparty.normalizer import normalize_company_name

_SCREEN_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="counterparty-screen",
)
_TTL_DAYS = 7


def _upsert_entity_and_link(conn, report_id: str, raw_name: str) -> Optional[dict]:
    canon = normalize_company_name(raw_name)
    if len(canon) < 3:
        return None
    row = conn.execute(
        """
        INSERT INTO counterparty_entities (id, canonical_name, raw_aliases)
        VALUES (%s, %s, ARRAY[%s]::text[])
        ON CONFLICT (canonical_name) DO UPDATE
        SET raw_aliases = CASE
            WHEN %s = ANY(counterparty_entities.raw_aliases) THEN counterparty_entities.raw_aliases
            ELSE array_append(counterparty_entities.raw_aliases, %s)
        END
        RETURNING id, canonical_name, last_screened_at, ttl_expires_at,
                  (ttl_expires_at IS NOT NULL AND ttl_expires_at > NOW()) AS is_fresh
        """,
        (uuid.uuid4().hex, canon, raw_name, raw_name, raw_name),
    ).fetchone()
    if report_id and row:
        conn.execute(
            """
            INSERT INTO workspace_counterparties (report_id, entity_id, raw_name)
            VALUES (%s, %s, %s)
            ON CONFLICT (report_id, entity_id) DO NOTHING
            """,
            (report_id, row["id"], raw_name),
        )
    return dict(row) if row else None


def _run_adapters_parallel(canonical_name: str) -> list[dict]:
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_inaproc = pool.submit(screen_inaproc_blacklist, canonical_name)
        f_ma = pool.submit(screen_putusan_ma, canonical_name)
        return [f_inaproc.result(), f_ma.result()]


def screen_workspace_counterparties(
    report_id: str,
    party_names: list[str],
    force_refresh: bool = False,
) -> dict:
    """Screen extracted counterparties for a workspace, using 7-day TTL cache when fresh."""
    checked_entities = 0
    cache_hits = 0
    external_runs = 0

    for raw_name in party_names:
        with pg_service.get_conn() as conn:
            with conn.transaction():
                entity = _upsert_entity_and_link(conn, report_id, raw_name)
        if not entity:
            continue
        checked_entities += 1

        if entity.get("is_fresh") and not force_refresh:
            cache_hits += 1
            continue

        results = _run_adapters_parallel(entity["canonical_name"])
        external_runs += 1
        with pg_service.get_conn() as conn:
            with conn.transaction():
                for res in results:
                    conn.execute(
                        """
                        INSERT INTO counterparty_screenings
                            (id, entity_id, source, status, match_confidence, severity, record_summary, source_url, checked_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, NOW())
                        """,
                        (
                            uuid.uuid4().hex,
                            entity["id"],
                            res["source"],
                            res["status"],
                            res["match_confidence"],
                            res["severity"],
                            json.dumps(res.get("record_summary") or {}),
                            res.get("source_url") or "",
                        ),
                    )
                conn.execute(
                    """
                    UPDATE counterparty_entities
                    SET last_screened_at = NOW(),
                        ttl_expires_at = NOW() + make_interval(days => %s)
                    WHERE id = %s
                    """,
                    (_TTL_DAYS, entity["id"]),
                )

    return {
        "checked_entities": checked_entities,
        "cache_hits": cache_hits,
        "external_runs": external_runs,
    }


def trigger_counterparty_screening_async(report_id: str, party_names: list[str]) -> None:
    """Fire-and-forget counterparty screening in bounded background pool."""
    if not party_names:
        return
    try:
        _SCREEN_EXECUTOR.submit(screen_workspace_counterparties, report_id, party_names, False)
    except Exception as e:
        print(f"[Counterparty] Failed to enqueue async screening: {e}")


def get_workspace_counterparty_risk(report_id: str) -> dict:
    """Return latest counterparty screening results and overall status for a workspace."""
    try:
        entities = pg_service.query(
            """
            SELECT wc.entity_id, wc.raw_name, wc.muted_rescreen, ce.canonical_name, ce.last_screened_at
            FROM workspace_counterparties wc
            JOIN counterparty_entities ce ON ce.id = wc.entity_id
            WHERE wc.report_id = %s
            ORDER BY wc.created_at ASC
            """,
            (report_id,),
        )
    except Exception:
        return {"overall_status": "clear", "muted_rescreen": False, "entities": []}

    if not entities:
        return {"overall_status": "clear", "muted_rescreen": False, "entities": []}

    muted = all(bool(e.get("muted_rescreen")) for e in entities)
    overall = "clear"
    enriched: list[dict] = []

    for ent in entities:
        rows = pg_service.query(
            """
            SELECT DISTINCT ON (source)
                source, status, match_confidence, severity, record_summary, source_url, checked_at
            FROM counterparty_screenings
            WHERE entity_id = %s
            ORDER BY source, checked_at DESC
            """,
            (ent["entity_id"],),
        )
        sources = []
        for r in rows:
            st = r.get("status") or "clear"
            if st == "flagged":
                overall = "flagged"
            elif st == "partial_error" and overall != "flagged":
                overall = "partial_error"
            sources.append({
                "source": r["source"],
                "status": st,
                "match_confidence": r.get("match_confidence"),
                "severity": r.get("severity"),
                "record_summary": r.get("record_summary") or {},
                "source_url": r.get("source_url") or "",
                "checked_at": r["checked_at"].isoformat() if r.get("checked_at") else None,
            })
        enriched.append({
            "entity_id": ent["entity_id"],
            "raw_name": ent["raw_name"],
            "canonical_name": ent["canonical_name"],
            "last_screened_at": ent["last_screened_at"].isoformat() if ent.get("last_screened_at") else None,
            "sources": sources,
        })

    return {
        "overall_status": overall,
        "muted_rescreen": muted,
        "entities": enriched,
    }


def run_weekly_counterparty_rescreen(limit: int = 20) -> dict:
    """Re-screen expired counterparties linked to unmuted workspaces and alert on new flags."""
    rows = pg_service.query(
        """
        SELECT DISTINCT ce.id, ce.canonical_name
        FROM counterparty_entities ce
        JOIN workspace_counterparties wc ON wc.entity_id = ce.id
        WHERE wc.muted_rescreen = FALSE
          AND (ce.ttl_expires_at IS NULL OR ce.ttl_expires_at <= NOW())
        LIMIT %s
        """,
        (limit,),
    )
    rescreened = 0
    newly_flagged = 0
    for ent in rows:
        results = _run_adapters_parallel(ent["canonical_name"])
        rescreened += 1
        has_flag = any(r["status"] == "flagged" for r in results)
        with pg_service.get_conn() as conn:
            with conn.transaction():
                for res in results:
                    conn.execute(
                        """
                        INSERT INTO counterparty_screenings
                            (id, entity_id, source, status, match_confidence, severity, record_summary, source_url, checked_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, NOW())
                        """,
                        (
                            uuid.uuid4().hex,
                            ent["id"],
                            res["source"],
                            res["status"],
                            res["match_confidence"],
                            res["severity"],
                            json.dumps(res.get("record_summary") or {}),
                            res.get("source_url") or "",
                        ),
                    )
                conn.execute(
                    "UPDATE counterparty_entities SET last_screened_at = NOW(), ttl_expires_at = NOW() + make_interval(days => %s) WHERE id = %s",
                    (_TTL_DAYS, ent["id"]),
                )
                if has_flag:
                    newly_flagged += 1
                    affected = conn.execute(
                        """
                        SELECT DISTINCT wc.report_id, ch.user_id
                        FROM workspace_counterparties wc
                        JOIN compliance_history ch ON ch.id = wc.report_id
                        WHERE wc.entity_id = %s AND wc.muted_rescreen = FALSE AND ch.user_id IS NOT NULL
                        """,
                        (ent["id"],),
                    ).fetchall()
                    for ws in affected:
                        uid = str(ws["user_id"])
                        conn.execute(
                            """
                            INSERT INTO document_notifications
                                (id, recipient_id, actor_id, report_id, event_type, reference_id, edit_count, is_read)
                            VALUES (%s, %s, %s, %s, 'counterparty_flagged', %s, 1, FALSE)
                            """,
                            (uuid.uuid4().hex, uid, uid, ws["report_id"], ent["canonical_name"]),
                        )
    return {"rescreened": rescreened, "newly_flagged": newly_flagged}
