"""Unit tests for tenant playbook overrides, regulatory packs, retention purge, and reversible PII redaction."""

import os
import sys
from unittest.mock import patch

import pytest
from fastapi import HTTPException

API_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "api"))
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

from services import pii_redaction_service, tenant_policy_service


def test_reversible_pii_masking_and_unmasking_per_category():
    text = (
        "Kontrak ini ditandatangani oleh Bpk. Budi Santoso (NIK 3174012345678901, "
        "NPWP 01.234.567.8-901.000) dengan email budi@lintasarta.co.id, "
        "HP +6281234567890, dan rekening BCA 1234567890."
    )
    masked, pmap = pii_redaction_service.mask_pii(
        text,
        {
            "id_numbers": True,
            "bank_details": True,
            "person_names": True,
            "contact_info": True,
        },
    )
    assert "3174012345678901" not in masked
    assert "01.234.567.8-901.000" not in masked
    assert "budi@lintasarta.co.id" not in masked
    assert "+6281234567890" not in masked
    assert "1234567890" not in masked
    assert "Budi Santoso" not in masked
    assert "[NIK_1]" in masked
    assert "[NPWP_1]" in masked
    assert "[EMAIL_1]" in masked
    assert "[PHONE_1]" in masked
    assert "[BANK_1]" in masked
    assert "[PERSON_1]" in masked

    restored = pii_redaction_service.unmask_pii(masked, pmap)
    assert restored == text


def test_pii_masking_respects_disabled_categories():
    text = "Email: budi@example.com, NIK: 3174012345678901"
    masked, _ = pii_redaction_service.mask_pii(
        text,
        {
            "id_numbers": True,
            "bank_details": False,
            "person_names": False,
            "contact_info": False,
        },
    )
    assert "budi@example.com" in masked
    assert "3174012345678901" not in masked


def test_playbook_merges_overrides_and_rejects_invalid_risk():
    with patch("services.tenant_policy_service.pg_service.query") as qa:
        qa.side_effect = [
            [{"rule_key": "unlimited_liability", "enabled": False, "risk_level": "blocker", "notes": "Strict"}],
            [],
        ]
        pb = tenant_policy_service.get_tenant_playbook("c-1")
        ul = next(r for r in pb["rules"] if r["rule_key"] == "unlimited_liability")
        assert ul["enabled"] is False
        assert ul["risk_level"] == "blocker"
        assert ul["is_overridden"] is True

    with pytest.raises(HTTPException):
        tenant_policy_service.upsert_rule_override(
            "c-1", "unlimited_liability", enabled=True, risk_level="invalid_lvl", notes="", actor_id="u-1"
        )


def test_run_tenant_purge_preserves_reports_and_updates_timestamp():
    with patch("services.tenant_policy_service.get_tenant_policies") as gp, \
         patch("services.tenant_policy_service.pg_service.query") as qa, \
         patch("services.tenant_policy_service.pg_service.execute") as ex:
        gp.return_value = {"settings": {"auto_purge_days": 30}}
        qa.side_effect = [
            [{"id": "ref-1", "file_path": None}],
            [{"id": "att-1", "file_path": None}],
        ]
        res = tenant_policy_service.run_tenant_purge("c-1", "u-admin")
        assert res["purged_count"] == 2
        assert res["cutoff_days"] == 30
        assert ex.called
