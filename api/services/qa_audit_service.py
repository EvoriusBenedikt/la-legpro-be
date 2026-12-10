"""Immutable AI Q&A and user feedback audit service.

Records every AI question/prompt, response/output, citations, and model/token/latency
metadata into `ai_qa_audit_logs`. For chat turns, also persists user-facing history
to `chat_sessions` and `chat_messages`. Feedback is strictly one-shot (`up` or `down`)
and audit rows are never edited or deleted.
"""
from __future__ import annotations

import json
import re
import uuid
from typing import Any, Optional

from services import pg_service


_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+-]{1,64})@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_NPWP_RE = re.compile(r"\b(\d{2})\.(\d{3})\.(\d{3})\.(\d)-(\d{3})\.(\d{3})\b")
_PHONE_RE = re.compile(r"(?<!\d)(\+?62|0)8\d{7,11}(?!\d)")
_LONG_DIGITS_RE = re.compile(r"(?<!\d)(\d{10,19})(?!\d)")


def mask_confidential_data(text: str) -> str:
    """Censor confidential identifiers (emails, NIK/KTP, NPWP, phone, account numbers)
    by placing `***` in the middle before storing in `ai_qa_audit_logs`.
    """
    if not text:
        return text

    def _mask_email(m: re.Match) -> str:
        local, domain = m.group(1), m.group(2)
        if len(local) <= 2:
            return f"{local[0]}***@{domain}"
        return f"{local[:2]}***{local[-2:]}@{domain}"

    def _mask_npwp(m: re.Match) -> str:
        return f"{m.group(1)}.***-{m.group(5)}.{m.group(6)}"

    def _mask_phone(m: re.Match) -> str:
        val = m.group(0)
        return f"{val[:4]}***{val[-3:]}"

    def _mask_digits(m: re.Match) -> str:
        val = m.group(1)
        return f"{val[:4]}***{val[-3:]}"

    out = _EMAIL_RE.sub(_mask_email, text)
    out = _NPWP_RE.sub(_mask_npwp, out)
    out = _PHONE_RE.sub(_mask_phone, out)
    out = _LONG_DIGITS_RE.sub(_mask_digits, out)
    return out


FLOW_TYPES = (
    "chat",
    "editor_ai_assist",
    "template_generate",
    "kg_analyze_scenario",
    "check_compliance",
    "summary_report",
    "analyze",
    "analyze_pasals",
    "recheck_gaps",
)


def _serialize_sources(sources: Any) -> Optional[str]:
    if sources is None:
        return None
    if isinstance(sources, str):
        try:
            json.loads(sources)
            return sources
        except Exception:
            return json.dumps([sources], ensure_ascii=False)
    try:
        return json.dumps(sources, ensure_ascii=False, default=str)
    except Exception:
        return None


def _user_identity(user: Optional[dict], user_id: Optional[str] = None) -> tuple[str, str]:
    uid = str((user or {}).get("id") or user_id or "")
    uname = str((user or {}).get("username") or "")
    return uid, uname


def persist_chat_turn(
    *,
    user: Optional[dict],
    session_id: Optional[str],
    question_text: str,
    answer_text: str,
    sources: Any = None,
    workspace_id: Optional[str] = None,
    report_id: Optional[str] = None,
    doc_id: Optional[str] = None,
    model_name: Optional[str] = None,
    tokens_used: Optional[int] = None,
    latency_ms: Optional[int] = None,
    primary_topic: Optional[str] = None,
    secondary_topics: Optional[list[dict]] = None,
    topic_source: Optional[str] = None,
    company_id: Optional[str] = None,
) -> dict:
    """Persist a chat turn to chat_sessions/chat_messages and ai_qa_audit_logs.

    Returns {"session_id": str | None, "message_id": int | None, "audit_id": int | None}.
    Swallows DB errors so audit persistence never breaks user chat responses.
    """
    uid, uname = _user_identity(user)
    if not uid:
        return {"session_id": session_id, "message_id": None, "audit_id": None}

    resolved_session_id = (session_id or "").strip() or str(uuid.uuid4())
    sources_str = _serialize_sources(sources)
    assistant_msg_id: Optional[int] = None

    try:
        existing = pg_service.query_one(
            "SELECT id, user_id FROM chat_sessions WHERE id = %s",
            (resolved_session_id,),
        )
        if existing is None:
            title = (question_text or "Chat").strip().splitlines()[0][:80] or "Chat"
            pg_service.execute(
                "INSERT INTO chat_sessions (id, user_id, title) VALUES (%s, %s, %s)",
                (resolved_session_id, uid, title),
            )
        elif str(existing.get("user_id") or "") != uid:
            # Never hijack another user's session_id; allocate a fresh session for this user.
            resolved_session_id = str(uuid.uuid4())
            title = (question_text or "Chat").strip().splitlines()[0][:80] or "Chat"
            pg_service.execute(
                "INSERT INTO chat_sessions (id, user_id, title) VALUES (%s, %s, %s)",
                (resolved_session_id, uid, title),
            )
        else:
            pg_service.execute(
                "UPDATE chat_sessions SET updated_at = now() WHERE id = %s",
                (resolved_session_id,),
            )

        pg_service.execute(
            "INSERT INTO chat_messages (session_id, role, content, sources_json) "
            "VALUES (%s, %s, %s, %s)",
            (resolved_session_id, "user", question_text or "", None),
        )
        msg_row = pg_service.query_one(
            "INSERT INTO chat_messages (session_id, role, content, sources_json) "
            "VALUES (%s, %s, %s, %s) RETURNING id",
            (resolved_session_id, "assistant", answer_text or "", sources_str),
        )
        if msg_row:
            assistant_msg_id = int(msg_row["id"])
    except Exception as e:
        print(f"Failed to persist chat_messages: {e}")

    audit_id = record_qa_audit(
        user=user,
        flow_type="chat",
        question_text=question_text,
        answer_text=answer_text,
        sources=sources,
        session_id=resolved_session_id,
        chat_message_id=assistant_msg_id,
        workspace_id=workspace_id,
        report_id=report_id,
        doc_id=doc_id,
        model_name=model_name,
        tokens_used=tokens_used,
        latency_ms=latency_ms,
        primary_topic=primary_topic,
        secondary_topics=secondary_topics,
        topic_source=topic_source,
        company_id=company_id,
    )
    return {
        "session_id": resolved_session_id,
        "message_id": assistant_msg_id,
        "audit_id": audit_id,
    }


def record_qa_audit(
    *,
    user: Optional[dict] = None,
    user_id: Optional[str] = None,
    company_id: Optional[str] = None,
    flow_type: str,
    question_text: str,
    answer_text: str,
    sources: Any = None,
    session_id: Optional[str] = None,
    chat_message_id: Optional[int] = None,
    workspace_id: Optional[str] = None,
    report_id: Optional[str] = None,
    doc_id: Optional[str] = None,
    model_name: Optional[str] = None,
    tokens_used: Optional[int] = None,
    latency_ms: Optional[int] = None,
    primary_topic: Optional[str] = None,
    secondary_topics: Optional[list[dict]] = None,
    topic_source: Optional[str] = None,
) -> Optional[int]:
    """Insert an immutable row into ai_qa_audit_logs and return its id."""
    uid, uname = _user_identity(user, user_id=user_id)
    if not uid:
        return None

    resolved_company_id = company_id or (user or {}).get("company_id") or None
    if resolved_company_id is None:
        try:
            u_row = pg_service.query_one(
                "SELECT company_id FROM users WHERE id = %s",
                (uid,),
            )
            if u_row:
                resolved_company_id = u_row.get("company_id") or None
        except Exception:
            resolved_company_id = None

    sources_str = _serialize_sources(sources)
    sec_topics_str = _serialize_sources(secondary_topics) if secondary_topics is not None else None
    masked_question = mask_confidential_data(question_text or "")
    try:
        row = pg_service.query_one(
            """
            INSERT INTO ai_qa_audit_logs (
                user_id, username_snapshot, company_id, flow_type,
                session_id, chat_message_id, workspace_id, report_id, doc_id,
                question_text, answer_text, sources_json,
                model_name, tokens_used, latency_ms,
                primary_topic, secondary_topics, topic_source
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s::jsonb, %s)
            RETURNING id
            """,
            (
                uid,
                uname,
                resolved_company_id,
                flow_type,
                session_id,
                chat_message_id,
                workspace_id,
                report_id,
                doc_id,
                masked_question,
                answer_text or "",
                sources_str,
                model_name,
                tokens_used,
                latency_ms,
                primary_topic,
                sec_topics_str,
                topic_source,
            ),
        )
        return int(row["id"]) if row else None
    except Exception as e:
        print(f"Failed to write ai_qa_audit_logs: {e}")
        return None


def submit_qa_feedback(
    audit_id: int,
    user_id: str,
    feedback: str,
    note: Optional[str] = None,
) -> dict:
    """Record one-shot thumbs up/down feedback (with optional note) on an audit entry.

    Returns {"status": "ok"|"already_set"|"not_found"|"forbidden", "row": dict | None}.
    """
    if feedback not in ("up", "down"):
        raise ValueError("feedback must be 'up' or 'down'")

    clean_note = mask_confidential_data((note or "").strip()[:1000]) or None

    existing = pg_service.query_one(
        "SELECT id, user_id, feedback, feedback_note, feedback_at FROM ai_qa_audit_logs WHERE id = %s",
        (audit_id,),
    )
    if not existing:
        return {"status": "not_found", "row": None}
    if str(existing.get("user_id") or "") != str(user_id):
        return {"status": "forbidden", "row": None}
    if existing.get("feedback") is not None:
        return {"status": "already_set", "row": existing}

    updated = pg_service.query_one(
        """
        UPDATE ai_qa_audit_logs
        SET feedback = %s,
            feedback_note = %s,
            feedback_at = now(),
            feedback_user_id = %s
        WHERE id = %s AND feedback IS NULL
        RETURNING id, feedback, feedback_note, feedback_at
        """,
        (feedback, clean_note, str(user_id), audit_id),
    )
    if not updated:
        # Concurrent request won the race.
        latest = pg_service.query_one(
            "SELECT id, user_id, feedback, feedback_note, feedback_at FROM ai_qa_audit_logs WHERE id = %s",
            (audit_id,),
        )
        return {"status": "already_set", "row": latest}
    return {"status": "ok", "row": updated}


def _build_qa_audit_where(
    *,
    search: Optional[str] = None,
    user_filter: Optional[str] = None,
    flow_type: Optional[str] = None,
    topic: Optional[str] = None,
    feedback: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    company_id: Optional[str] = None,
) -> tuple[str, list]:
    clauses = ["1=1"]
    params: list = []

    if company_id:
        clauses.append("q.company_id = %s")
        params.append(company_id)

    if search and search.strip():
        like = f"%{search.strip()}%"
        clauses.append(
            "(q.question_text ILIKE %s OR q.answer_text ILIKE %s "
            "OR COALESCE(q.feedback_note, '') ILIKE %s "
            "OR COALESCE(u.username, q.username_snapshot) ILIKE %s)"
        )
        params.extend([like, like, like, like])

    if user_filter and user_filter.strip():
        uf = user_filter.strip()
        clauses.append(
            "(q.user_id = %s OR COALESCE(u.username, q.username_snapshot) ILIKE %s)"
        )
        params.extend([uf, f"%{uf}%"])

    if flow_type and flow_type.strip():
        # Accepts a single flow or a comma-separated list (used by per-feature audit tabs).
        flows = [f.strip() for f in flow_type.split(",") if f.strip()]
        if len(flows) == 1:
            clauses.append("q.flow_type = %s")
            params.append(flows[0])
        elif flows:
            clauses.append("q.flow_type = ANY(%s)")
            params.append(flows)

    if topic and topic.strip():
        clauses.append("q.primary_topic = %s")
        params.append(topic.strip())

    if feedback and feedback.strip():
        fb = feedback.strip().lower()
        if fb == "none":
            clauses.append("q.feedback IS NULL")
        elif fb in ("up", "down"):
            clauses.append("q.feedback = %s")
            params.append(fb)

    if date_from and date_from.strip():
        clauses.append("q.created_at >= %s::date")
        params.append(date_from.strip())

    if date_to and date_to.strip():
        clauses.append("q.created_at < (%s::date + INTERVAL '1 day')")
        params.append(date_to.strip())

    return " AND ".join(clauses), params


def query_qa_audit_logs(
    *,
    page: int = 1,
    page_size: int = 20,
    search: Optional[str] = None,
    user_filter: Optional[str] = None,
    flow_type: Optional[str] = None,
    topic: Optional[str] = None,
    feedback: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    company_id: Optional[str] = None,
) -> dict:
    """Query paginated Q&A audit logs for the admin-only audit tab."""
    where_sql, params = _build_qa_audit_where(
        search=search,
        user_filter=user_filter,
        flow_type=flow_type,
        topic=topic,
        feedback=feedback,
        date_from=date_from,
        date_to=date_to,
        company_id=company_id,
    )
    count_row = pg_service.query_one(
        f"""
        SELECT COUNT(*) AS cnt
        FROM ai_qa_audit_logs q
        LEFT JOIN users u ON u.id = q.user_id
        WHERE {where_sql}
        """,
        tuple(params),
    )
    total = int(count_row["cnt"]) if count_row else 0
    offset = (page - 1) * page_size

    rows = pg_service.query(
        f"""
        SELECT
            q.id,
            to_char(q.created_at, 'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"') AS created_at,
            q.user_id,
            COALESCE(NULLIF(u.username, ''), q.username_snapshot) AS username,
            q.flow_type,
            q.session_id,
            q.chat_message_id,
            q.workspace_id,
            q.report_id,
            q.doc_id,
            ch.filename AS report_filename,
            q.question_text,
            q.answer_text,
            q.sources_json,
            q.model_name,
            q.tokens_used,
            q.latency_ms,
            q.feedback,
            q.feedback_note,
            to_char(q.feedback_at, 'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"') AS feedback_at,
            q.primary_topic,
            q.secondary_topics,
            q.topic_source
        FROM ai_qa_audit_logs q
        LEFT JOIN users u ON u.id = q.user_id
        LEFT JOIN compliance_history ch ON ch.id = q.report_id
        WHERE {where_sql}
        ORDER BY q.created_at DESC, q.id DESC
        LIMIT %s OFFSET %s
        """,
        tuple(params + [page_size, offset]),
    )

    if company_id:
        flow_rows = pg_service.query(
            "SELECT DISTINCT q.flow_type FROM ai_qa_audit_logs q "
            "WHERE q.company_id = %s ORDER BY q.flow_type",
            (company_id,),
        )
        topic_rows = pg_service.query(
            "SELECT DISTINCT q.primary_topic FROM ai_qa_audit_logs q "
            "WHERE q.primary_topic IS NOT NULL AND q.company_id = %s ORDER BY q.primary_topic",
            (company_id,),
        )
    else:
        flow_rows = pg_service.query(
            "SELECT DISTINCT flow_type FROM ai_qa_audit_logs ORDER BY flow_type"
        )
        topic_rows = pg_service.query(
            "SELECT DISTINCT primary_topic FROM ai_qa_audit_logs WHERE primary_topic IS NOT NULL ORDER BY primary_topic"
        )
    flow_types = [r["flow_type"] for r in flow_rows]
    topics = [r["primary_topic"] for r in topic_rows]

    return {
        "logs": rows,
        "total": total,
        "page": page,
        "page_size": page_size,
        "flow_types": flow_types,
        "topics": topics,
    }


def export_qa_audit_logs(
    *,
    search: Optional[str] = None,
    user_filter: Optional[str] = None,
    flow_type: Optional[str] = None,
    topic: Optional[str] = None,
    feedback: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    company_id: Optional[str] = None,
    limit: int = 100_000,
) -> list[dict]:
    """Fetch filtered Q&A audit rows for CSV/JSON export."""
    where_sql, params = _build_qa_audit_where(
        search=search,
        user_filter=user_filter,
        flow_type=flow_type,
        topic=topic,
        feedback=feedback,
        date_from=date_from,
        date_to=date_to,
        company_id=company_id,
    )
    return pg_service.query(
        f"""
        SELECT
            q.id,
            to_char(q.created_at, 'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"') AS created_at,
            q.user_id,
            COALESCE(NULLIF(u.username, ''), q.username_snapshot) AS username,
            q.flow_type,
            q.session_id,
            q.chat_message_id,
            q.workspace_id,
            q.report_id,
            q.doc_id,
            ch.filename AS report_filename,
            q.question_text,
            q.answer_text,
            q.sources_json,
            q.model_name,
            q.tokens_used,
            q.latency_ms,
            q.feedback,
            q.feedback_note,
            to_char(q.feedback_at, 'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"') AS feedback_at,
            q.primary_topic,
            q.secondary_topics,
            q.topic_source
        FROM ai_qa_audit_logs q
        LEFT JOIN users u ON u.id = q.user_id
        LEFT JOIN compliance_history ch ON ch.id = q.report_id
        WHERE {where_sql}
        ORDER BY q.created_at DESC, q.id DESC
        LIMIT %s
        """,
        tuple(params + [limit]),
    )


def get_qa_analytics(
    period: str = "30d",
    min_rated: int = 3,
    company_id: Optional[str] = None,
) -> dict:
    """Compute admin Q&A analytics:
    1. Most asked questions ranked by primary_topic (with up to 3 sample questions per topic)
    2. Trend per period (7d daily, 30d daily, 90d weekly) broken down by primary_topic
    3. Topic satisfaction ranking (lowest to highest, excluding NULL feedback, min_rated threshold)
    """
    period_clean = (period or "30d").lower()
    if period_clean not in ("7d", "30d", "90d"):
        period_clean = "30d"

    days_map = {"7d": 7, "30d": 30, "90d": 90}
    days = days_map[period_clean]
    trunc_unit = "week" if period_clean == "90d" else "day"
    company_clause = " AND q.company_id = %s" if company_id else ""
    base_params: tuple = (str(days), company_id) if company_id else (str(days),)

    # 1. Most asked questions ranked by primary_topic
    topic_counts = pg_service.query(
        f"""
        SELECT
            COALESCE(NULLIF(q.primary_topic, ''), 'Umum') AS topic,
            COUNT(*) AS total_questions
        FROM ai_qa_audit_logs q
        WHERE q.created_at >= now() - (%s || ' days')::interval{company_clause}
        GROUP BY 1
        ORDER BY total_questions DESC, topic ASC
        """,
        base_params,
    )

    sample_rows = pg_service.query(
        f"""
        SELECT topic, question_text, created_at, feedback
        FROM (
            SELECT
                COALESCE(NULLIF(q.primary_topic, ''), 'Umum') AS topic,
                q.question_text,
                to_char(q.created_at, 'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"') AS created_at,
                q.feedback,
                ROW_NUMBER() OVER (
                    PARTITION BY COALESCE(NULLIF(q.primary_topic, ''), 'Umum')
                    ORDER BY q.created_at DESC, q.id DESC
                ) AS rn
            FROM ai_qa_audit_logs q
            WHERE q.created_at >= now() - (%s || ' days')::interval{company_clause}
              AND COALESCE(TRIM(q.question_text), '') <> ''
        ) sub
        WHERE rn <= 3
        ORDER BY topic ASC, rn ASC
        """,
        base_params,
    )

    samples_by_topic: dict[str, list[dict]] = {}
    for sr in sample_rows:
        samples_by_topic.setdefault(sr["topic"], []).append({
            "question_text": sr["question_text"],
            "created_at": sr["created_at"],
            "feedback": sr["feedback"],
        })

    most_asked_by_topic = [
        {
            "topic": r["topic"],
            "total_questions": int(r["total_questions"]),
            "sample_questions": samples_by_topic.get(r["topic"], []),
        }
        for r in topic_counts
    ]

    # 2. Trend per period broken down by primary_topic
    trend_rows = pg_service.query(
        f"""
        SELECT
            to_char(date_trunc('{trunc_unit}', q.created_at AT TIME ZONE 'UTC'), 'YYYY-MM-DD') AS bucket,
            COALESCE(NULLIF(q.primary_topic, ''), 'Umum') AS topic,
            COUNT(*) AS cnt
        FROM ai_qa_audit_logs q
        WHERE q.created_at >= now() - (%s || ' days')::interval{company_clause}
        GROUP BY 1, 2
        ORDER BY 1 ASC, 2 ASC
        """,
        base_params,
    )

    buckets_map: dict[str, dict] = {}
    trend_topics_set: set[str] = set()
    for tr in trend_rows:
        b = tr["bucket"]
        t_name = tr["topic"]
        cnt = int(tr["cnt"])
        trend_topics_set.add(t_name)
        if b not in buckets_map:
            buckets_map[b] = {"bucket": b, "total": 0}
        buckets_map[b][t_name] = cnt
        buckets_map[b]["total"] += cnt

    trend = [buckets_map[k] for k in sorted(buckets_map.keys())]
    trend_topics = sorted(trend_topics_set)

    # 3. Topic satisfaction ranking (lowest to highest, NULL excluded, min_rated threshold)
    sat_rows = pg_service.query(
        f"""
        SELECT
            COALESCE(NULLIF(q.primary_topic, ''), 'Umum') AS topic,
            COUNT(*) AS total_questions,
            COUNT(*) FILTER (WHERE q.feedback = 'up') AS up_count,
            COUNT(*) FILTER (WHERE q.feedback = 'down') AS down_count,
            COUNT(*) FILTER (WHERE q.feedback IS NULL) AS unrated_count
        FROM ai_qa_audit_logs q
        WHERE q.created_at >= now() - (%s || ' days')::interval{company_clause}
        GROUP BY 1
        """,
        base_params,
    )

    satisfaction_ranking = []
    for sr in sat_rows:
        up = int(sr["up_count"] or 0)
        down = int(sr["down_count"] or 0)
        rated = up + down
        unrated = int(sr["unrated_count"] or 0)
        meets = rated >= min_rated
        sat_pct = round((up / rated) * 100.0, 1) if rated > 0 else None
        satisfaction_ranking.append({
            "topic": sr["topic"],
            "total_questions": int(sr["total_questions"] or 0),
            "up_count": up,
            "down_count": down,
            "rated_count": rated,
            "unrated_count": unrated,
            "satisfaction_pct": sat_pct,
            "meets_threshold": meets,
        })

    # Sort: topics meeting threshold first (lowest satisfaction % -> highest, tie-break more downs),
    # then topics below threshold.
    satisfaction_ranking.sort(
        key=lambda x: (
            0 if x["meets_threshold"] else 1,
            x["satisfaction_pct"] if x["satisfaction_pct"] is not None else 999.0,
            -x["down_count"],
            x["topic"],
        )
    )

    lowest_topic = next((x for x in satisfaction_ranking if x["meets_threshold"]), None)

    return {
        "period": period_clean,
        "granularity": trunc_unit,
        "min_rated": min_rated,
        "most_asked_by_topic": most_asked_by_topic,
        "trend": trend,
        "trend_topics": trend_topics,
        "satisfaction_ranking": satisfaction_ranking,
        "lowest_satisfaction_topic": lowest_topic,
    }

