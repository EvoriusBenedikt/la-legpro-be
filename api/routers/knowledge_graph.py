from fastapi import APIRouter, Depends, BackgroundTasks
import json
from pydantic import BaseModel
import auth
from services import pg_service, rate_limit, rbac_policy, prompt_guard
from services.llm_client import call_llm

router = APIRouter(prefix="/api/knowledge-graph", tags=["kg"])

class ScenarioRequest(BaseModel):
    scenario: str

def _filter_subgraph_hops(
    nodes: list[dict],
    edges: list[dict],
    seed_node: str,
    hops: int,
) -> tuple[list[dict], list[dict]]:
    """Return nodes and edges within `hops` (1 or 2) of nodes matching `seed_node`."""
    needle = seed_node.strip().lower()
    if not needle:
        return nodes, edges
    seed_ids = {
        n["id"]
        for n in nodes
        if needle in str(n.get("id", "")).lower() or needle in str(n.get("label", "")).lower()
    }
    if not seed_ids:
        return [], []
    frontier = set(seed_ids)
    visited = set(seed_ids)
    for _ in range(max(1, min(hops, 2))):
        next_frontier: set = set()
        for e in edges:
            src, tgt = e.get("source_id"), e.get("target_id")
            if src in frontier and tgt not in visited:
                next_frontier.add(tgt)
            if tgt in frontier and src not in visited:
                next_frontier.add(src)
        visited.update(next_frontier)
        frontier = next_frontier
        if not frontier:
            break
    sub_nodes = [n for n in nodes if n["id"] in visited]
    sub_edges = [e for e in edges if e.get("source_id") in visited and e.get("target_id") in visited]
    return sub_nodes, sub_edges


@router.get("")
async def get_knowledge_graph(
    search: str = "",
    node_type: str = "",
    seed_node: str = "",
    hops: str = "all",
    current_user: dict = Depends(auth.require_role("manajer"))
):
    """Returns all KG nodes and edges for the graph visualizer."""
    # doc_status: the legal-effect status of the node's own regulation. Only
    # 'regulasi' nodes carry a doc_id â€” kg_service upserts each document's
    # self-node with doc_id = regulations.id while entitas/topik stay NULL â€”
    # so this LEFT JOIN can never misattribute another document's status
    # (v5 status rings; same id::text cast as the rebuild query below).
    # The LIMIT lives INSIDE the subquery on purpose: with the join written
    # at the top level, Postgres flipped the plan and the 500-row cap came
    # back regulasi-only (psql differential: plain LIMIT 500 = 145 regulasi
    # / 122 entitas / 233 topik; joined-at-top LIMIT 500 = 500/0/0), which
    # stripped every cluster hub from the default graph view. Postgres never
    # pulls a LIMIT subquery up into the join, so the row selection stays
    # identical to the pre-status query and the join only decorates it.
    node_query = (
        "SELECT n.id, n.label, n.type, n.doc_id, r.status AS doc_status "
        "FROM (SELECT * FROM kg_nodes WHERE 1=1"
    )
    params = []
    if search:
        node_query += " AND label LIKE %s"
        params.append(f"%{search}%")
    if node_type:
        node_query += " AND type = %s"
        params.append(node_type)
    node_query += (
        " LIMIT 500) n "
        "LEFT JOIN regulations r ON r.id::text = n.doc_id"
    )

    nodes = pg_service.query(node_query, tuple(params))

    # Case 20: Filter out classified regulation nodes not accessible to current_user
    reg_doc_ids = [n["doc_id"] for n in nodes if n.get("doc_id")]
    allowed_doc_ids = rbac_policy.filter_regulation_ids(current_user, reg_doc_ids, touch=False) if reg_doc_ids else set()
    nodes = [n for n in nodes if not n.get("doc_id") or str(n["doc_id"]) in allowed_doc_ids]

    node_ids = {n["id"] for n in nodes}

    # Only return edges where both endpoints are in the node set and doc_id is authorized
    all_edges = pg_service.query(
        "SELECT id, source_id, target_id, relation, doc_id FROM kg_edges LIMIT 2000")
    edge_doc_ids = [e["doc_id"] for e in all_edges if e.get("doc_id")]
    allowed_edge_docs = rbac_policy.filter_regulation_ids(current_user, edge_doc_ids, touch=False) if edge_doc_ids else set()
    edges = [
        e for e in all_edges
        if e["source_id"] in node_ids
        and e["target_id"] in node_ids
        and (not e.get("doc_id") or str(e["doc_id"]) in allowed_edge_docs)
    ]

    if seed_node.strip() and hops in ("1", "2"):
        nodes, edges = _filter_subgraph_hops(nodes, edges, seed_node, int(hops))

    return {"nodes": nodes, "edges": edges, "total_nodes": len(nodes), "total_edges": len(edges)}

@router.get("/export")
async def export_knowledge_graph(
    format: str = "json",
    current_user: dict = Depends(auth.require_role("manajer"))
):
    """Exports KG nodes, edges, and document metadata (FR-28)."""
    import io, csv, zipfile
    from fastapi.responses import JSONResponse, StreamingResponse
    nodes = pg_service.query("SELECT id, label, type, doc_id FROM kg_nodes")

    edges = pg_service.query("SELECT id, source_id, target_id, relation, doc_id FROM kg_edges")

    documents = pg_service.query(
        "SELECT id, domain, jenis, nomor, judul, status, sektor, detail_url, "
        "download_url, local_path, klasifikasi FROM regulations")

    # Case 20: RBAC filter exported documents, nodes, and edges
    documents = [d for d in documents if rbac_policy.can_access_regulation(current_user, d, touch=False)]
    allowed_doc_ids = {str(d["id"]) for d in documents}
    nodes = [n for n in nodes if not n.get("doc_id") or str(n["doc_id"]) in allowed_doc_ids]
    node_ids = {n["id"] for n in nodes}
    edges = [
        e for e in edges
        if e["source_id"] in node_ids
        and e["target_id"] in node_ids
        and (not e.get("doc_id") or str(e["doc_id"]) in allowed_doc_ids)
    ]

    if format.lower() == "csv":
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "a", zipfile.ZIP_DEFLATED, False) as zip_file:
            if nodes:
                node_buffer = io.StringIO()
                writer = csv.DictWriter(node_buffer, fieldnames=nodes[0].keys())
                writer.writeheader()
                writer.writerows(nodes)
                zip_file.writestr("nodes.csv", node_buffer.getvalue())
            if edges:
                edge_buffer = io.StringIO()
                writer = csv.DictWriter(edge_buffer, fieldnames=edges[0].keys())
                writer.writeheader()
                writer.writerows(edges)
                zip_file.writestr("edges.csv", edge_buffer.getvalue())
            if documents:
                doc_buffer = io.StringIO()
                writer = csv.DictWriter(doc_buffer, fieldnames=documents[0].keys())
                writer.writeheader()
                writer.writerows(documents)
                zip_file.writestr("documents.csv", doc_buffer.getvalue())

        zip_buffer.seek(0)
        return StreamingResponse(
            zip_buffer, 
            media_type="application/zip",
            headers={"Content-Disposition": "attachment; filename=legal_data_export.zip"}
        )
    
    return JSONResponse(
        content={"nodes": nodes, "edges": edges, "documents": documents},
        headers={"Content-Disposition": "attachment; filename=legal_data_export.json"}
    )

def _rebuild_kg_batch():
    from services.kg_service import extract_and_store_graph
    from services.embed_service import embed_query
    """Background worker: rebuilds KG by pulling text from the PG chunks store.
    Used for documents ingested via the scraper that have no local PDF files.
    (Migration M3: the per-document Chroma semantic lookup became a pgvector
    nearest-neighbour query filtered to that doc_id.)
    """
    import time
    start_time_ts = time.time()
    
    history_id = None
    try:
        rows = pg_service.execute_returning(
            "INSERT INTO kg_rebuild_history (start_time, status) "
            "VALUES (NOW(), 'RUNNING') RETURNING id")
        history_id = rows[0]["id"] if rows else None
    except Exception:
        pass
    
    nodes_before = pg_service.query_one("SELECT COUNT(*) AS n FROM kg_nodes")["n"]
    edges_before = pg_service.query_one("SELECT COUNT(*) AS n FROM kg_edges")["n"]
    # id::text -- kg_nodes.doc_id is TEXT while regulations.id is int; no
    # params given, so the literal % in LIKE 'Berlaku%' needs no doubling.
    docs = pg_service.query(
        "SELECT id, nomor, jenis, judul FROM regulations "
        "WHERE status LIKE 'Berlaku%' "
        "AND id::text NOT IN (SELECT DISTINCT doc_id FROM kg_nodes "
        "                     WHERE doc_id IS NOT NULL)")

    print(f"[KG Rebuild] Starting chunks-based batch for {len(docs)} documents...")
    success, failed, skipped = 0, 0, 0

    for doc in docs:
        try:
            # Fetch the chunks that belong to this regulation (Migration M3:
            # pgvector nearest-neighbour on the doc identity text -- same
            # query text, filter and n_results=5 as the legacy Chroma call)
            q_text = doc["nomor"] or doc["judul"] or ""
            q_vec = embed_query(q_text)
            chunk_rows = pg_service.query(
                "SELECT text FROM chunks "
                "WHERE doc_id = %s AND embedding IS NOT NULL "
                "ORDER BY embedding <=> %s::halfvec LIMIT 5",
                (str(doc["id"]), q_vec))
            documents_list = [r["text"] for r in chunk_rows]
            if not documents_list:
                # fallback: try matching by nomor in metadata
                skipped += 1
                continue

            full_text = "\n\n".join(documents_list)
            extract_and_store_graph(
                # str(): kg_nodes.doc_id / kg_edges.doc_id are TEXT; legacy
                # sqlite coerced the int id via column affinity, PG errors on
                # an int param into a TEXT column (same value as legacy '123').
                str(doc["id"]), full_text,
                doc["nomor"] or "", doc["judul"] or "", doc["jenis"] or ""
            )
            success += 1
        except Exception as e:
            print(f"[KG Rebuild] Failed for {doc['nomor']}: {e}")
            failed += 1

    print(f"[KG Rebuild] Done. Success: {success}, Skipped (no chunks): {skipped}, Failed: {failed}")

    try:
        nodes_after = pg_service.query_one("SELECT COUNT(*) AS n FROM kg_nodes")["n"]
        edges_after = pg_service.query_one("SELECT COUNT(*) AS n FROM kg_edges")["n"]
        duration = int(time.time() - start_time_ts)
        if history_id:
            pg_service.execute(
                "UPDATE kg_rebuild_history SET end_time = NOW(), duration_s = %s, "
                "nodes_changed = %s, edges_changed = %s, status = %s WHERE id = %s",
                (duration, nodes_after - nodes_before, edges_after - edges_before,
                 'COMPLETED', history_id))
    except Exception as e:
        print(f"[KG Rebuild] Failed to save history: {e}")


class ScenarioAnalyzeRequest(BaseModel):
    scenario: str

# Auth hardening (2026-10-14, D2/P7): was open; now pengguna+ (blocks insinyur ti,
# like its KG siblings) with a per-user rate limit. Role check first so a 403
# never consumes rate-limit budget.
@router.post("/analyze-scenario")
async def analyze_kg_scenario(
    req: ScenarioAnalyzeRequest,
    current_user: dict = Depends(auth.require_role("pengguna")),
    _rl: dict = Depends(rate_limit.llm_rate_limit("analyze_scenario")),
):
    """
    Uses LLM to dynamically select which node IDs are relevant to the requested scenario.
    """
    # Fetch node IDs and labels, RBAC-filtered (Case 20)
    raw_nodes = pg_service.query("SELECT id, label, doc_id FROM kg_nodes")
    reg_doc_ids = [n["doc_id"] for n in raw_nodes if n.get("doc_id")]
    allowed_doc_ids = rbac_policy.filter_regulation_ids(current_user, reg_doc_ids, touch=False) if reg_doc_ids else set()
    nodes = [n for n in raw_nodes if not n.get("doc_id") or str(n["doc_id"]) in allowed_doc_ids]

    inj_hits = prompt_guard.detect_injection(req.scenario)
    if inj_hits:
        prompt_guard.audit_injection_attempt(current_user.get("id"), inj_hits, "kg:analyze-scenario")

    nodes_str = "\n".join([f"ID: {n['id']} | Label: {n['label']}" for n in nodes])
    wrapped_nodes = prompt_guard.wrap_untrusted_data(nodes_str, "knowledge_graph_nodes")

    messages = [
        {
            "role": "system",
            "content": (
                prompt_guard.ANTI_INJECTION_DIRECTIVE
                + "\n\nYou are an expert legal knowledge graph analyst. Your job is to return a JSON array of Node IDs "
                "that are highly relevant to the user's requested scenario. Be strict and only return nodes directly involved with the scenario."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Here is the list of authorized nodes in our knowledge graph:\n\n{wrapped_nodes}\n\n"
                f"Scenario: {req.scenario}\n\n"
                "Return ONLY a JSON array of strings containing the exact IDs of the nodes that are highly relevant to this scenario. "
                "Example: [\"node1\", \"node2\"]. Return nothing else."
            ),
        },
    ]
    
    try:
        from services.llm_client import track_llm_usage
        from services.qa_audit_service import record_qa_audit
        with track_llm_usage() as llm_usage:
            raw_response = call_llm(messages, temperature=0.1, timeout=90)
        
        # Parse out JSON block
        import re
        match = re.search(r'\[.*?\]', raw_response, re.DOTALL)
        if match:
            node_ids = json.loads(match.group(0))
            audit_id = record_qa_audit(
                user=current_user,
                flow_type="kg_analyze_scenario",
                question_text=req.scenario,
                answer_text=json.dumps({"matchedNodeIds": node_ids}, ensure_ascii=False),
                model_name=llm_usage.get("model_name"),
                tokens_used=llm_usage.get("tokens_used") or None,
                latency_ms=llm_usage.get("latency_ms") or None,
            )
            return {"status": "success", "matchedNodeIds": node_ids, "audit_id": audit_id}
        else:
            return {"status": "error", "matchedNodeIds": []}
    except Exception as e:
        print(f"LLM Scenario Error: {e}")
        return {"status": "error", "matchedNodeIds": []}

@router.post("/rebuild")
async def rebuild_knowledge_graph(
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(auth.require_role("admin"))
):
    """Admin-only: triggers batch KG rebuild for all existing documents."""
    background_tasks.add_task(_rebuild_kg_batch)
    return {"message": "Rebuild dimulai di background. Proses ini bisa memakan waktu 30-60 menit."}


@router.delete("/document/{doc_id}")
async def delete_doc_from_graph(
    doc_id: str,
    current_user: dict = Depends(auth.require_role("manajer"))
):
    """Removes all KG nodes and edges created by a specific document."""
    with pg_service.get_conn() as conn:
        conn.execute("DELETE FROM kg_edges WHERE doc_id = %s", (doc_id,))
        conn.execute("DELETE FROM kg_nodes WHERE doc_id = %s", (doc_id,))
    return {"message": "Data graph untuk dokumen ini telah dihapus."}

