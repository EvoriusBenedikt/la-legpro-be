"""Unit tests for Generic OIDC SSO service (domain allowlist, hybrid role mapping,
PKCE state, single-use exchange codes).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "api"))

from services.sso_service import (
    consume_auth_state,
    consume_exchange_code,
    create_auth_state,
    create_exchange_code,
    is_email_domain_allowed,
    map_initial_role,
)


def test_email_domain_allowlist():
    allowed = ["lintasarta.co.id", "gmail.com"]
    assert is_email_domain_allowed("budi@lintasarta.co.id", allowed) is True
    assert is_email_domain_allowed("Budi.Santoso@GMAIL.COM", allowed) is True
    assert is_email_domain_allowed("intruder@evil.com", allowed) is False
    assert is_email_domain_allowed("bad email@lintasarta.co.id", allowed) is False
    assert is_email_domain_allowed("no-at-sign", allowed) is False


def test_hybrid_role_mapping_never_grants_dewa():
    role_map = {
        "Legal-Admins": "admin",
        "Legal-Super": "super_admin",
        "Secret-Dewa": "dewa",
    }
    assert map_initial_role({"groups": ["Legal-Admins"]}, "groups", role_map) == "admin"
    assert map_initial_role({"groups": ["Legal-Admins", "Legal-Super"]}, "groups", role_map) == "super_admin"
    assert map_initial_role({"groups": ["Secret-Dewa"]}, "groups", role_map) == "pengguna"
    assert map_initial_role({"groups": ["Other-Group"]}, "groups", role_map) == "pengguna"
    assert map_initial_role({}, "groups", role_map) == "pengguna"


def test_pkce_state_and_exchange_code_are_single_use():
    state, challenge, nonce = create_auth_state()
    assert state and challenge and nonce
    first = consume_auth_state(state)
    assert first is not None and first["nonce"] == nonce
    assert consume_auth_state(state) is None  # single-use

    code = create_exchange_code({"access_token": "tok123", "user": {"id": "u1"}})
    payload = consume_exchange_code(code)
    assert payload == {"access_token": "tok123", "user": {"id": "u1"}}
    assert consume_exchange_code(code) is None  # single-use
