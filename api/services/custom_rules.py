"""Legal Team Custom Rules / Playbook service.

Supports 3 strictly additive scopes:
  - ``global`` (organization-wide, scope_id is NULL)
  - ``workspace`` (per-notebook, scope_id = notebook_id)
  - ``document`` (per-report, scope_id = report_id)

Includes smart prompt filtering above a configurable threshold (default 25)
so large rulebooks stay focused and avoid LLM token bloat / hallucination,
per-rule edit history, and in-app notifications for global rule changes.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any, Dict, List, Optional

from services import pg_service

_TABLES_ENSURED = False

RULE_CATEGORIES = [
    "General",
    "Payment & Fees",
    "Liability & Indemnification",
    "SLA & Deliverables",
    "IP & Confidentiality",
    "Termination & Renewal",
    "Data Privacy & Security",
    "Governing Law & Dispute",
]

SMART_FILTER_THRESHOLD = 25


def ensure_custom_rules_tables() -> None:
    """Idempotently create custom_rules, custom_rule_history, and rule_notifications tables."""
    global _TABLES_ENSURED
    if _TABLES_ENSURED:
        return
    try:
        pg_service.execute(
            """
            CREATE TABLE IF NOT EXISTS custom_rules (
                id                 TEXT PRIMARY KEY,
                scope              TEXT NOT NULL CHECK (scope IN ('global', 'workspace', 'document')),
                scope_id           TEXT,
                title              TEXT NOT NULL,
                category           TEXT NOT NULL DEFAULT 'General',
                rule_text          TEXT NOT NULL,
                severity           TEXT NOT NULL DEFAULT 'BERESIKO' CHECK (severity IN ('FATAL', 'BERESIKO')),
                preferred_fallback TEXT,
                is_active          BOOLEAN NOT NULL DEFAULT true,
                created_by         TEXT,
                created_by_name    TEXT,
                updated_by         TEXT,
                updated_by_name    TEXT,
                created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
            );

            CREATE INDEX IF NOT EXISTS idx_custom_rules_scope
                ON custom_rules (scope, scope_id, is_active);

            CREATE TABLE IF NOT EXISTS custom_rule_history (
                id           TEXT PRIMARY KEY,
                rule_id      TEXT NOT NULL REFERENCES custom_rules(id) ON DELETE CASCADE,
                action       TEXT NOT NULL,
                actor_id     TEXT,
                actor_name   TEXT,
                changes_json JSONB,
                created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
            );

            CREATE INDEX IF NOT EXISTS idx_custom_rule_history_rule
                ON custom_rule_history (rule_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS rule_notifications (
                id           TEXT PRIMARY KEY,
                recipient_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                actor_id     TEXT NOT NULL,
                actor_name   TEXT,
                rule_id      TEXT,
                rule_title   TEXT NOT NULL,
                action       TEXT NOT NULL,
                is_read      BOOLEAN NOT NULL DEFAULT false,
                created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
            );

            CREATE INDEX IF NOT EXISTS idx_rule_notif_recipient_unread
                ON rule_notifications (recipient_id, is_read, created_at DESC);
            """
        )
        _TABLES_ENSURED = True
    except Exception as e:
        print(f"[CustomRules] Table initialization warning: {e}")


def _serialize_row(row: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(row)
    for k in ("created_at", "updated_at"):
        if out.get(k) is not None and hasattr(out[k], "isoformat"):
            out[k] = out[k].isoformat()
    return out


def list_rules(
    scope: Optional[str] = None,
    scope_id: Optional[str] = None,
    active_only: bool = False,
) -> List[Dict[str, Any]]:
    ensure_custom_rules_tables()
    clauses: List[str] = []
    params: List[Any] = []
    if scope:
        clauses.append("scope = %s")
        params.append(scope)
        if scope == "global":
            clauses.append("scope_id IS NULL")
        elif scope_id is not None:
            clauses.append("scope_id = %s")
            params.append(scope_id)
    if active_only:
        clauses.append("is_active = true")

    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = pg_service.query(
        f"""
        SELECT id, scope, scope_id, title, category, rule_text, severity,
               preferred_fallback, is_active, created_by, created_by_name,
               updated_by, updated_by_name, created_at, updated_at
        FROM custom_rules
        {where}
        ORDER BY
            CASE severity WHEN 'FATAL' THEN 0 ELSE 1 END,
            updated_at DESC
        """,
        tuple(params),
    )
    return [_serialize_row(r) for r in (rows or [])]


def get_effective_rules(
    workspace_id: Optional[str] = None,
    report_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return strictly additive active rules for Global + Workspace + Document."""
    ensure_custom_rules_tables()
    conditions = ["(scope = 'global' AND scope_id IS NULL)"]
    params: List[Any] = []
    if workspace_id:
        conditions.append("(scope = 'workspace' AND scope_id = %s)")
        params.append(workspace_id)
    if report_id:
        conditions.append("(scope = 'document' AND scope_id = %s)")
        params.append(report_id)

    where = "is_active = true AND (" + " OR ".join(conditions) + ")"
    rows = pg_service.query(
        f"""
        SELECT id, scope, scope_id, title, category, rule_text, severity,
               preferred_fallback, is_active, created_by, created_by_name,
               updated_by, updated_by_name, created_at, updated_at
        FROM custom_rules
        WHERE {where}
        ORDER BY
            CASE scope WHEN 'document' THEN 0 WHEN 'workspace' THEN 1 ELSE 2 END,
            CASE severity WHEN 'FATAL' THEN 0 ELSE 1 END,
            updated_at DESC
        """,
        tuple(params),
    )
    return [_serialize_row(r) for r in (rows or [])]


def get_latest_rules_updated_at(
    workspace_id: Optional[str] = None,
    report_id: Optional[str] = None,
) -> Optional[str]:
    """Return the most recent updated_at timestamp among rules applicable to this scope."""
    ensure_custom_rules_tables()
    conditions = ["(scope = 'global' AND scope_id IS NULL)"]
    params: List[Any] = []
    if workspace_id:
        conditions.append("(scope = 'workspace' AND scope_id = %s)")
        params.append(workspace_id)
    if report_id:
        conditions.append("(scope = 'document' AND scope_id = %s)")
        params.append(report_id)

    where = "(" + " OR ".join(conditions) + ")"
    row = pg_service.query_one(
        f"SELECT MAX(updated_at) AS latest FROM custom_rules WHERE {where}",
        tuple(params),
    )
    if row and row.get("latest") is not None:
        return row["latest"].isoformat() if hasattr(row["latest"], "isoformat") else str(row["latest"])
    return None


def _tokenize(text: str) -> set[str]:
    return {
        tok
        for tok in re.findall(r"[a-zA-Z0-9]{3,}", (text or "").lower())
        if tok not in {"yang", "dan", "atau", "untuk", "dengan", "dari", "pada", "the", "and", "for", "with", "that", "this", "from"}
    }


def select_relevant_rules(
    rules: List[Dict[str, Any]],
    clause_text: str = "",
    category_hint: str = "",
    threshold: int = SMART_FILTER_THRESHOLD,
) -> List[Dict[str, Any]]:
    """Smart prompt filtering: inject all rules up to ``threshold``; above it,
    rank by category match + keyword overlap with ``clause_text`` so the LLM
    stays focused and avoids hallucination.
    """
    if not rules or len(rules) <= threshold:
        return rules

    clause_tokens = _tokenize(clause_text)
    hint_tokens = _tokenize(category_hint)
    scored = []
    for idx, r in enumerate(rules):
        cat = (r.get("category") or "General").lower()
        rule_tokens = _tokenize(f"{r.get('title', '')} {cat} {r.get('rule_text', '')}")
        overlap = len(clause_tokens & rule_tokens)
        cat_bonus = 3 if (cat == "general" or (hint_tokens and (hint_tokens & _tokenize(cat)))) else 0
        severity_bonus = 1 if r.get("severity") == "FATAL" else 0
        scope_bonus = 2 if r.get("scope") == "document" else (1 if r.get("scope") == "workspace" else 0)
        score = overlap * 2 + cat_bonus + severity_bonus + scope_bonus
        scored.append((score, -idx, r))

    scored.sort(reverse=True)
    return [item[2] for item in scored[:threshold]]


def filter_rules_by_categories(
    rules: List[Dict[str, Any]],
    selected_categories: Optional[List[str]],
) -> List[Dict[str, Any]]:
    """Filter active rules to user-selected categories; 'General' is always included."""
    if not rules or selected_categories is None:
        return rules
    allowed = {c.strip().lower() for c in selected_categories if c and c.strip()}
    allowed.add("general")
    return [r for r in rules if (r.get("category") or "General").strip().lower() in allowed]


def recommend_categories_for_document(
    doc_excerpt: str,
    rules: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Recommend which active Playbook categories apply to an uploaded contract."""
    if not rules:
        return []

    by_cat: Dict[str, List[Dict[str, Any]]] = {}
    for r in rules:
        cat = (r.get("category") or "General").strip() or "General"
        by_cat.setdefault(cat, []).append(r)

    ordered_cats = sorted(
        by_cat.keys(),
        key=lambda c: (0 if c.lower() == "general" else 1, c.lower()),
    )
    non_general = [c for c in ordered_cats if c.lower() != "general"]

    rec_map: Dict[str, Dict[str, Any]] = {}
    if non_general and (doc_excerpt or "").strip():
        try:
            import math
            from services.embed_service import embed_documents

            cat_texts = [
                f"{c}: " + "; ".join((r.get("title") or "")[:80] for r in by_cat[c][:6])
                for c in non_general
            ]
            vecs = embed_documents([doc_excerpt[:2500]] + cat_texts)
            doc_vec = vecs[0]
            doc_norm = math.sqrt(sum(x * x for x in doc_vec)) or 1.0
            scored: List[tuple[str, float]] = []
            for cat, cvec in zip(non_general, vecs[1:]):
                cnorm = math.sqrt(sum(x * x for x in cvec)) or 1.0
                sim = sum(a * b for a, b in zip(doc_vec, cvec)) / (doc_norm * cnorm)
                scored.append((cat, sim))
            scored.sort(key=lambda x: x[1], reverse=True)
            top_fallback = {c for c, _ in scored[:3]}
            for cat, sim in scored:
                is_rec = sim >= 0.30 or (not any(s >= 0.30 for _, s in scored) and cat in top_fallback)
                rec_map[cat.lower()] = {
                    "recommended": is_rec,
                    "reason": (
                        f"Semantic match ({int(round(max(0.0, sim) * 100))}%) with contract content."
                        if is_rec
                        else "Low semantic overlap with contract content."
                    ),
                }
        except Exception as e:
            print(f"[CustomRules] Category recommendation embedding fallback: {e}")

    out: List[Dict[str, Any]] = []
    for cat in ordered_cats:
        is_gen = cat.lower() == "general"
        if is_gen:
            out.append({
                "category": cat,
                "count": len(by_cat[cat]),
                "recommended": True,
                "always_applied": True,
                "reason": "Always applied to every clause.",
            })
        else:
            info = rec_map.get(cat.lower())
            out.append({
                "category": cat,
                "count": len(by_cat[cat]),
                "recommended": info["recommended"] if info is not None else True,
                "always_applied": False,
                "reason": (info["reason"] if info and info.get("reason") else "Relevant to contract review."),
            })
    return out


def route_clauses_to_categories(
    clauses: List[Dict[str, Any]],
    rules: List[Dict[str, Any]],
) -> Dict[int, List[str]]:
    """Single batched LLM router mapping each clause index to 0-2 relevant Playbook categories.

    'General' rules are always applied separately, so this routes only non-General categories.
    """
    if not clauses or not rules:
        return {}

    non_general_cats = sorted(
        {
            (r.get("category") or "General").strip()
            for r in rules
            if (r.get("category") or "General").strip().lower() != "general"
        }
    )
    if not non_general_cats:
        return {}

    clause_lines = []
    for idx, c in enumerate(clauses):
        label = (c.get("pasal") or f"Clause {idx + 1}").strip()
        desc = re.sub(r"\s+", " ", (c.get("deskripsi") or "").strip())[:180]
        clause_lines.append(f"[{idx}] {label}: {desc}")

    try:
        import math
        from services.embed_service import embed_documents

        by_cat: Dict[str, List[Dict[str, Any]]] = {}
        for r in rules:
            cat = (r.get("category") or "General").strip()
            if cat.lower() != "general":
                by_cat.setdefault(cat, []).append(r)

        cat_texts = [
            f"{c}: " + "; ".join((r.get("title") or "")[:80] for r in by_cat.get(c, [])[:6])
            for c in non_general_cats
        ]
        raw_vecs = embed_documents(clause_lines + cat_texts)
        vecs = [json.loads(v) if isinstance(v, str) else list(v) for v in raw_vecs]
        clause_vecs = vecs[:len(clause_lines)]
        cat_vecs = vecs[len(clause_lines):]
        cat_norms = [math.sqrt(sum(x * x for x in v)) or 1.0 for v in cat_vecs]

        routed: Dict[int, List[str]] = {}
        for ci, cvec in enumerate(clause_vecs):
            cnorm = math.sqrt(sum(x * x for x in cvec)) or 1.0
            sims = [
                (cat, sum(a * b for a, b in zip(cvec, kvec)) / (cnorm * knorm))
                for cat, kvec, knorm in zip(non_general_cats, cat_vecs, cat_norms)
            ]
            sims.sort(key=lambda x: x[1], reverse=True)
            routed[ci] = [cat for cat, s in sims[:2] if s >= 0.32]
        return routed
    except Exception as e:
        print(f"[CustomRules] Embedding clause category router fallback: {e}")

    return {}


def get_rules_for_routed_clause(
    rules: List[Dict[str, Any]],
    matched_categories: Optional[List[str]],
    clause_text: str = "",
    category_hint: str = "",
) -> List[Dict[str, Any]]:
    """Return 'General' rules + rules from the clause's LLM-routed categories."""
    if not rules:
        return []
    if matched_categories is None:
        return select_relevant_rules(rules, clause_text=clause_text, category_hint=category_hint)
    allowed = {c.strip().lower() for c in matched_categories if c and c.strip()}
    allowed.add("general")
    filtered = [r for r in rules if (r.get("category") or "General").strip().lower() in allowed]
    return select_relevant_rules(filtered, clause_text=clause_text, category_hint=category_hint)


def evaluate_clauses_against_playbook(
    clauses: List[Dict[str, Any]],
    rules: List[Dict[str, Any]],
    routed_cats_map: Dict[int, List[str]],
    doc_type: str = "",
) -> List[Dict[str, Any]]:
    """Dedicated Part-2 analysis: evaluate each clause strictly against its relevant Playbook rules.

    Returns a list grouped by clause, containing per-rule VIOLATED / COMPLIANT findings,
    explanations, recommendations, and preferred fallback wording.
    """
    if not clauses or not rules:
        return []

    items_to_eval: List[tuple[int, Dict[str, Any], List[Dict[str, Any]], List[str]]] = []
    for idx, c in enumerate(clauses):
        pasal = (c.get("pasal") or f"Pasal {idx + 1}").strip()
        desc = (c.get("deskripsi") or "").strip()
        if not desc or len(desc) < 10:
            continue
        routed = routed_cats_map.get(idx, [])
        clause_rules = get_rules_for_routed_clause(rules, routed, clause_text=desc, category_hint=pasal)
        if not clause_rules:
            continue
        cats = sorted({(r.get("category") or "General").strip() for r in clause_rules})
        items_to_eval.append((idx, c, clause_rules, cats))

    if not items_to_eval:
        return []

    try:
        from services.llm_client import call_fast_llm as call_llm, extract_json
    except Exception:
        return []

    import concurrent.futures

    results_out: List[Dict[str, Any]] = []
    batch_size = 3
    batches = [
        items_to_eval[b_start : b_start + batch_size]
        for b_start in range(0, len(items_to_eval), batch_size)
    ]

    def _eval_batch(batch: list) -> List[Dict[str, Any]]:
        blocks = []
        for local_i, (_orig_idx, c, clause_rules, _cats) in enumerate(batch):
            pasal = (c.get("pasal") or f"Pasal {local_i + 1}").strip()
            desc = (c.get("deskripsi") or "").strip()
            r_block = format_rules_for_prompt(clause_rules, include_fallback=False)
            blocks.append(
                f"=== ITEM {local_i} ({pasal}) ===\n"
                f"KLAUSUL:\n{desc[:900]}\n\n"
                f"ATURAN PLAYBOOK UNTUK ITEM {local_i}:\n{r_block}"
            )

        prompt = (
            "Anda adalah konsultan hukum korporasi yang memeriksa kepatuhan klausul kontrak terhadap "
            "ATURAN INTERNAL PLAYBOOK perusahaan (bukan regulasi eksternal).\n"
            f"Jenis Dokumen: {doc_type or 'Kontrak'}\n\n"
            + "\n\n".join(blocks)
            + "\n\nINSTRUKSI:\n"
            "Untuk setiap ITEM, periksa setiap aturan Playbook yang terdaftar di item tersebut:\n"
            "- Tandai VIOLATED hanya jika isi klausul secara nyata bertentangan atau gagal memenuhi batasan aturan Playbook tersebut.\n"
            "- Tandai COMPLIANT jika klausul mematuhi aturan tersebut atau aturan tidak terlanggar.\n"
            "- Berikan penjelasan singkat (1-2 kalimat) dan saran perbaikan konkret jika VIOLATED.\n\n"
            f"Kembalikan HANYA JSON objek dengan key \"results\" berisi tepat {len(batch)} objek (id 0..{len(batch) - 1}, tanpa markdown):\n"
            '{\n'
            '  "results": [\n'
            '    {\n'
            '      "id": 0,\n'
            '      "findings": [\n'
            '        {\n'
            '          "rule_title": "<judul aturan persis>",\n'
            '          "status": "VIOLATED" | "COMPLIANT",\n'
            '          "explanation": "<1-2 kalimat>",\n'
            '          "recommendation": "<saran perbaikan jika VIOLATED, kosongkan jika COMPLIANT>"\n'
            '        }\n'
            '      ]\n'
            '    }\n'
            '  ]\n'
            '}'
        )

        parsed_by_id: Dict[int, Dict[str, Any]] = {}
        try:
            raw = call_llm(
                [{"role": "user", "content": prompt}],
                temperature=0.0,
                max_tokens=2000,
                timeout=20,
                max_attempts=2,
                thinking=False,
            )
            parsed = extract_json(raw)
            res_list = parsed.get("results") if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
            if isinstance(res_list, list):
                for entry in res_list:
                    if isinstance(entry, dict) and "id" in entry:
                        try:
                            parsed_by_id[int(entry["id"])] = entry
                        except Exception:
                            pass
        except Exception as e:
            print(f"[CustomRules] Playbook batch evaluation error: {e}")

        batch_out: List[Dict[str, Any]] = []
        for local_i, (_orig_idx, c, clause_rules, cats) in enumerate(batch):
            pasal = (c.get("pasal") or f"Pasal {local_i + 1}").strip()
            desc = (c.get("deskripsi") or "").strip()
            rule_lookup = {(r.get("title") or "").strip().lower(): r for r in clause_rules}
            raw_findings = (parsed_by_id.get(local_i) or {}).get("findings") or []

            normalized_findings: List[Dict[str, Any]] = []
            for f in raw_findings:
                if not isinstance(f, dict):
                    continue
                r_title = str(f.get("rule_title") or "").strip()
                if not r_title:
                    continue
                matched_r = rule_lookup.get(r_title.lower())
                if not matched_r:
                    for k, v in rule_lookup.items():
                        if k and (k in r_title.lower() or r_title.lower() in k):
                            matched_r = v
                            break
                st = str(f.get("status") or "COMPLIANT").strip().upper()
                if st not in ("VIOLATED", "COMPLIANT"):
                    st = "VIOLATED" if "VIOLAT" in st or "LANGGAR" in st else "COMPLIANT"
                normalized_findings.append({
                    "rule_title": (matched_r.get("title") if matched_r else r_title),
                    "category": (matched_r.get("category") if matched_r else (cats[0] if cats else "General")),
                    "severity": (matched_r.get("severity") if matched_r else "FATAL"),
                    "status": st,
                    "explanation": str(f.get("explanation") or "").strip(),
                    "recommendation": str(f.get("recommendation") or "").strip() if st == "VIOLATED" else "",
                    "preferred_fallback": (matched_r.get("preferred_fallback") or "").strip() if (matched_r and st == "VIOLATED") else "",
                })

            if not normalized_findings:
                continue

            violated_count = sum(1 for f in normalized_findings if f["status"] == "VIOLATED")
            batch_out.append({
                "pasal": pasal,
                "isi_pasal": desc,
                "status": "FATAL" if violated_count > 0 else "SESUAI",
                "matched_categories": cats,
                "violated_count": violated_count,
                "compliant_count": len(normalized_findings) - violated_count,
                "rule_findings": normalized_findings,
            })
        return batch_out

    if len(batches) <= 1:
        for b in batches:
            results_out.extend(_eval_batch(b))
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(batches))) as pool:
            for b_res in pool.map(_eval_batch, batches):
                results_out.extend(b_res)

    return results_out


def format_rules_for_prompt(
    rules: List[Dict[str, Any]],
    include_fallback: bool = True,
) -> str:
    """Render active custom rules into a structured prompt block."""
    if not rules:
        return ""
    lines = []
    for i, r in enumerate(rules, 1):
        sev = r.get("severity") or "BERESIKO"
        cat = r.get("category") or "General"
        scope = (r.get("scope") or "global").upper()
        title = (r.get("title") or "").strip()
        body = (r.get("rule_text") or "").strip()
        entry = f"{i}. [INTERNAL POLICY | {sev} | {cat} | {scope}] {title}: {body}"
        fb = (r.get("preferred_fallback") or "").strip()
        if include_fallback and fb:
            entry += f"\n   Preferred Fallback Wording: {fb}"
        lines.append(entry)
    return "\n".join(lines)


def _record_history(
    rule_id: str,
    action: str,
    actor_id: Optional[str],
    actor_name: Optional[str],
    changes: Optional[Dict[str, Any]] = None,
) -> None:
    try:
        pg_service.execute(
            """
            INSERT INTO custom_rule_history (id, rule_id, action, actor_id, actor_name, changes_json)
            VALUES (%s, %s, %s, %s, %s, %s::jsonb)
            """,
            (
                str(uuid.uuid4()),
                rule_id,
                action,
                actor_id,
                actor_name,
                json.dumps(changes or {}),
            ),
        )
    except Exception as e:
        print(f"[CustomRules] Failed to record history: {e}")


def notify_global_rule_change(
    actor_id: str,
    actor_name: str,
    rule_id: Optional[str],
    rule_title: str,
    action: str,
) -> None:
    """Notify all other users in-app when a Global rule is created, updated, or deleted."""
    try:
        ensure_custom_rules_tables()
        users = pg_service.query(
            "SELECT id FROM users WHERE id <> %s",
            (actor_id,),
        )
        for u in users or []:
            pg_service.execute(
                """
                INSERT INTO rule_notifications (id, recipient_id, actor_id, actor_name, rule_id, rule_title, action)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    str(uuid.uuid4()),
                    u["id"],
                    actor_id,
                    actor_name,
                    rule_id,
                    rule_title,
                    action,
                ),
            )
    except Exception as e:
        print(f"[CustomRules] Global rule notification warning: {e}")


def create_rule(
    *,
    scope: str,
    scope_id: Optional[str],
    title: str,
    category: str,
    rule_text: str,
    severity: str,
    preferred_fallback: Optional[str],
    is_active: bool,
    actor_id: str,
    actor_name: str,
) -> Dict[str, Any]:
    ensure_custom_rules_tables()
    rule_id = str(uuid.uuid4())
    norm_scope_id = None if scope == "global" else (scope_id or None)
    row = pg_service.query_one(
        """
        INSERT INTO custom_rules (
            id, scope, scope_id, title, category, rule_text, severity,
            preferred_fallback, is_active, created_by, created_by_name,
            updated_by, updated_by_name
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id, scope, scope_id, title, category, rule_text, severity,
                  preferred_fallback, is_active, created_by, created_by_name,
                  updated_by, updated_by_name, created_at, updated_at
        """,
        (
            rule_id,
            scope,
            norm_scope_id,
            title.strip(),
            (category or "General").strip(),
            rule_text.strip(),
            severity if severity in ("FATAL", "BERESIKO") else "BERESIKO",
            (preferred_fallback or "").strip() or None,
            bool(is_active),
            actor_id,
            actor_name,
            actor_id,
            actor_name,
        ),
    )
    _record_history(
        rule_id,
        "created",
        actor_id,
        actor_name,
        {"title": title.strip(), "severity": severity, "scope": scope},
    )
    if scope == "global":
        notify_global_rule_change(actor_id, actor_name, rule_id, title.strip(), "created")
    return _serialize_row(row)


def update_rule(
    rule_id: str,
    *,
    title: Optional[str] = None,
    category: Optional[str] = None,
    rule_text: Optional[str] = None,
    severity: Optional[str] = None,
    preferred_fallback: Optional[str] = None,
    is_active: Optional[bool] = None,
    actor_id: str,
    actor_name: str,
) -> Optional[Dict[str, Any]]:
    ensure_custom_rules_tables()
    existing = pg_service.query_one("SELECT * FROM custom_rules WHERE id = %s", (rule_id,))
    if not existing:
        return None

    next_title = title.strip() if title is not None else existing["title"]
    next_cat = category.strip() if category is not None else existing["category"]
    next_text = rule_text.strip() if rule_text is not None else existing["rule_text"]
    next_sev = severity if severity in ("FATAL", "BERESIKO") else existing["severity"]
    next_fb = (
        (preferred_fallback.strip() or None)
        if preferred_fallback is not None
        else existing["preferred_fallback"]
    )
    next_active = bool(is_active) if is_active is not None else existing["is_active"]

    row = pg_service.query_one(
        """
        UPDATE custom_rules
        SET title = %s,
            category = %s,
            rule_text = %s,
            severity = %s,
            preferred_fallback = %s,
            is_active = %s,
            updated_by = %s,
            updated_by_name = %s,
            updated_at = now()
        WHERE id = %s
        RETURNING id, scope, scope_id, title, category, rule_text, severity,
                  preferred_fallback, is_active, created_by, created_by_name,
                  updated_by, updated_by_name, created_at, updated_at
        """,
        (
            next_title,
            next_cat,
            next_text,
            next_sev,
            next_fb,
            next_active,
            actor_id,
            actor_name,
            rule_id,
        ),
    )

    action = "toggled" if (
        title is None and category is None and rule_text is None
        and severity is None and preferred_fallback is None and is_active is not None
    ) else "updated"

    _record_history(
        rule_id,
        action,
        actor_id,
        actor_name,
        {"title": next_title, "severity": next_sev, "is_active": next_active},
    )
    if existing["scope"] == "global":
        notify_global_rule_change(actor_id, actor_name, rule_id, next_title, action)
    return _serialize_row(row)


def delete_rule(rule_id: str, *, actor_id: str, actor_name: str) -> bool:
    ensure_custom_rules_tables()
    existing = pg_service.query_one("SELECT id, scope, title FROM custom_rules WHERE id = %s", (rule_id,))
    if not existing:
        return False
    pg_service.execute("DELETE FROM custom_rules WHERE id = %s", (rule_id,))
    if existing["scope"] == "global":
        notify_global_rule_change(actor_id, actor_name, None, existing["title"], "deleted")
    return True


def get_rule_history(rule_id: str, limit: int = 30) -> List[Dict[str, Any]]:
    ensure_custom_rules_tables()
    rows = pg_service.query(
        """
        SELECT id, rule_id, action, actor_id, actor_name, changes_json, created_at
        FROM custom_rule_history
        WHERE rule_id = %s
        ORDER BY created_at DESC
        LIMIT %s
        """,
        (rule_id, limit),
    )
    return [_serialize_row(r) for r in (rows or [])]


def get_unread_rule_notifications(user_id: str, limit: int = 20) -> List[Dict[str, Any]]:
    ensure_custom_rules_tables()
    rows = pg_service.query(
        """
        SELECT id, actor_id, actor_name, rule_id, rule_title, action, is_read, created_at
        FROM rule_notifications
        WHERE recipient_id = %s AND is_read = false
        ORDER BY created_at DESC
        LIMIT %s
        """,
        (user_id, limit),
    )
    return [_serialize_row(r) for r in (rows or [])]


def mark_rule_notifications_read(user_id: str) -> None:
    ensure_custom_rules_tables()
    pg_service.execute(
        "UPDATE rule_notifications SET is_read = true WHERE recipient_id = %s AND is_read = false",
        (user_id,),
    )


def extract_rules_from_text(raw_text: str) -> List[Dict[str, Any]]:
    """Use the configured LLM to extract candidate structured rules from a policy/SOP document."""
    from services.llm_client import call_fast_llm as call_llm

    snippet = (raw_text or "").strip()[:24000]
    if not snippet:
        return []

    categories_str = ", ".join(RULE_CATEGORIES)
    system_prompt = (
        "You are a senior corporate legal counsel extracting actionable contract review rules "
        "and boundaries from an internal company policy, SOP, or legal playbook.\n"
        "Return ONLY a valid JSON array of objects. Each object MUST have:\n"
        '  - "title": short concise rule name (max 80 chars)\n'
        f'  - "category": one of [{categories_str}]\n'
        '  - "rule_text": clear, enforceable boundary/requirement in plain language\n'
        '  - "severity": "FATAL" (hard red-line / must reject) or "BERESIKO" (negotiate / warning)\n'
        '  - "preferred_fallback": optional preferred standard wording or fallback position (empty string if none)\n'
        "Extract only concrete, enforceable contract rules (skip table of contents, headers, or fluff). "
        "Output raw JSON array only, no markdown fences."
    )
    user_prompt = f"Extract contract review rules from the following policy document:\n\n{snippet}"

    try:
        raw_resp = call_llm(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.1,
        )
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw_resp or "").strip())
        parsed = json.loads(cleaned)
        if not isinstance(parsed, list):
            return []
        results: List[Dict[str, Any]] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            rule_text = str(item.get("rule_text") or "").strip()
            if not title or not rule_text:
                continue
            cat = str(item.get("category") or "General").strip()
            if cat not in RULE_CATEGORIES:
                cat = "General"
            sev = str(item.get("severity") or "BERESIKO").upper().strip()
            if sev not in ("FATAL", "BERESIKO"):
                sev = "BERESIKO"
            results.append(
                {
                    "title": title[:120],
                    "category": cat,
                    "rule_text": rule_text,
                    "severity": sev,
                    "preferred_fallback": str(item.get("preferred_fallback") or "").strip(),
                }
            )
        return results
    except Exception as e:
        print(f"[CustomRules] Document rule extraction failed: {e}")
        return []
