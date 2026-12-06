"""Unit tests for AI Metering & Quotas, IDR unit costs, and Developer/Super-Admin RBAC."""

import os
import sys
from unittest.mock import patch

import pytest
from fastapi import HTTPException

API_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "api"))
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

import auth
from services import metering_service
from services.tenant_service import resolve_admin_tenant


def test_role_hierarchy_developer_above_super_admin():
    assert auth.ROLE_LEVELS["developer"] > auth.ROLE_LEVELS["super_admin"]
    assert auth.ROLE_LEVELS["super_admin"] > auth.ROLE_LEVELS["admin"]


def test_require_exact_role_allows_developer_blocks_super_admin_on_engineer():
    dep = auth.require_exact_role("insinyur ti")
    assert dep(current_user={"role": "developer"})["role"] == "developer"
    with pytest.raises(HTTPException) as exc:
        dep(current_user={"role": "super_admin"})
    assert exc.value.status_code == 403


def test_resolve_admin_tenant_allows_super_admin_and_developer_blocks_cross_tenant_admin():
    with patch("services.tenant_service.pg_service.query_one") as q1:
        q1.return_value = {"id": "c-2", "slug": "acme", "name": "Acme", "is_active": True}
        assert resolve_admin_tenant("acme", {"role": "super_admin"})["id"] == "c-2"
        assert resolve_admin_tenant("acme", {"role": "developer"})["id"] == "c-2"

    with pytest.raises(HTTPException) as exc:
        resolve_admin_tenant("acme", {"role": "admin", "company_id": "c-1", "company_slug": "lintasarta"})
    assert exc.value.status_code == 403


def test_idr_unit_cost_and_cap_statuses():
    cfg = {
        "idr_per_1k_input_tokens": 15.0,
        "idr_per_1k_output_tokens": 60.0,
        "idr_per_ocr_page": 150.0,
        "idr_per_document": 500.0,
        "default_soft_cap_pct": 80,
    }
    usage = {
        "docs_analyzed": 10,
        "ocr_pages": 20,
        "input_tokens": 100_000,
        "output_tokens": 50_000,
        "total_tokens": 150_000,
    }
    costs = metering_service._compute_idr_costs(usage, cfg)
    # 100*15 + 50*60 + 20*150 + 10*500 = 1500 + 3000 + 3000 + 5000 = 12500
    assert costs["total_cost_idr"] == 12500.0
    assert costs["unit_cost_per_doc_idr"] == 1250.0

    assert metering_service._metric_status(80, 100, 80) == (80.0, "soft_cap")
    assert metering_service._metric_status(100, 100, 80) == (100.0, "hard_cap")
    assert metering_service._metric_status(40, 100, 80) == (40.0, "ok")


def test_check_quota_or_raise_respects_enforce_hard_cap_toggle():
    with patch("services.metering_service.get_tenant_metering") as gm:
        gm.return_value = {
            "quota": {"enforce_hard_cap": False},
            "statuses": {"docs_analyzed": "hard_cap"},
        }
        metering_service.check_quota_or_raise("c-1", "docs_analyzed")

        gm.return_value = {
            "quota": {"enforce_hard_cap": True},
            "statuses": {"docs_analyzed": "hard_cap"},
        }
        with pytest.raises(HTTPException) as exc:
            metering_service.check_quota_or_raise("c-1", "docs_analyzed")
        assert exc.value.status_code == 429
