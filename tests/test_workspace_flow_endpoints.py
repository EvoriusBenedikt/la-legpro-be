import sys
from pathlib import Path
from unittest.mock import patch
import pytest
from fastapi import HTTPException

API_DIR = Path(__file__).resolve().parent.parent / "api"
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from routers.knowledge_graph import _filter_subgraph_hops  # noqa: E402
from routers.editor import DraftSaveRequest, save_editor_draft  # noqa: E402


def test_filter_subgraph_hops_1_and_2_hops():
    nodes = [
        {"id": "n0", "label": "UU PDP", "type": "regulasi"},
        {"id": "n1", "label": "PP 71", "type": "regulasi"},
        {"id": "n2", "label": "Kominfo", "type": "entitas"},
        {"id": "n3", "label": "Unrelated", "type": "topik"},
    ]
    edges = [
        {"id": "e1", "source_id": "n0", "target_id": "n1", "relation": "IMPLEMENTS"},
        {"id": "e2", "source_id": "n1", "target_id": "n2", "relation": "ISSUED_BY"},
    ]

    sub_n1, sub_e1 = _filter_subgraph_hops(nodes, edges, "UU PDP", 1)
    assert {n["id"] for n in sub_n1} == {"n0", "n1"}
    assert len(sub_e1) == 1

    sub_n2, sub_e2 = _filter_subgraph_hops(nodes, edges, "UU PDP", 2)
    assert {n["id"] for n in sub_n2} == {"n0", "n1", "n2"}
    assert len(sub_e2) == 2

    sub_empty, _ = _filter_subgraph_hops(nodes, edges, "nonexistent-node", 1)
    assert sub_empty == []


def test_save_editor_draft_returns_409_on_version_conflict():
    req = DraftSaveRequest(content_html="<p>new</p>", expected_version_id=1)
    with (
        patch("routers.editor._ensure_editor_tables"),
        patch("routers.editor.verify_report_access", return_value={"collab_role": "editor", "filename": "test.docx"}),
        patch("routers.editor.pg_service.query", return_value=[{"version": 3}]),
    ):
        with pytest.raises(HTTPException) as exc:
            save_editor_draft("rep-1", req, {"id": "user-1"})
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "VERSION_CONFLICT"
    assert exc.value.detail["current_version"] == 3
