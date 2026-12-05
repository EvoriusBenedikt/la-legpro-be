"""Generic OIDC Single Sign-On service (Microsoft Entra ID ready) with PKCE,
JIT auto-provisioning, domain allowlist, auto-linking, hybrid role mapping,
and optional dev-only Mock SSO mode.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
import uuid
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

import jwt
import requests
from fastapi import HTTPException

from services import pg_service, tenant_service
from services.db_service import log_audit

# ── Thread-safe in-memory TTL stores ──────────────────────────────────────────
_STATE_LOCK = threading.Lock()
_AUTH_STATES: Dict[str, Dict[str, Any]] = {}
_EXCHANGE_CODES: Dict[str, Dict[str, Any]] = {}
_DISCOVERY_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}

_STATE_TTL_SECONDS = 300       # 5 minutes for OIDC login handshake
_EXCHANGE_TTL_SECONDS = 30     # 30 seconds for single-use FE token swap
_DISCOVERY_TTL_SECONDS = 3600  # 1 hour for OIDC discovery metadata

_ALLOWED_SSO_ROLES = {"pengguna", "admin", "super_admin"}


def _env_bool(key: str, default: bool = False) -> bool:
    raw = os.getenv(key)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def get_sso_config() -> Dict[str, Any]:
    """Read current SSO configuration from environment variables."""
    allowed_raw = os.getenv("SSO_ALLOWED_DOMAINS", "lintasarta.co.id,gmail.com")
    allowed_domains = [
        d.strip().lower().lstrip("@")
        for d in allowed_raw.split(",")
        if d.strip()
    ]
    role_map_raw = os.getenv("SSO_ROLE_MAP", "{}").strip() or "{}"
    try:
        parsed_map = json.loads(role_map_raw)
        role_map = parsed_map if isinstance(parsed_map, dict) else {}
    except Exception:
        role_map = {}

    return {
        "sso_enabled": _env_bool("SSO_ENABLED", False),
        "local_login_enabled": _env_bool("LOCAL_LOGIN_ENABLED", True),
        "sso_provider_name": os.getenv("SSO_PROVIDER_NAME", "Microsoft SSO").strip() or "Microsoft SSO",
        "sso_dev_mock": _env_bool("SSO_DEV_MOCK", False),
        "allowed_domains": allowed_domains,
        "discovery_url": os.getenv("SSO_DISCOVERY_URL", "").strip(),
        "client_id": os.getenv("SSO_CLIENT_ID", "").strip(),
        "client_secret": os.getenv("SSO_CLIENT_SECRET", "").strip(),
        "redirect_uri": os.getenv("SSO_REDIRECT_URI", "http://localhost:8080/api/auth/sso/callback").strip(),
        "frontend_callback_url": os.getenv("SSO_FRONTEND_CALLBACK_URL", "http://localhost:5173/sso/callback").strip(),
        "scopes": os.getenv("SSO_SCOPES", "openid profile email").strip() or "openid profile email",
        "role_claim": os.getenv("SSO_ROLE_CLAIM", "groups").strip() or "groups",
        "role_map": role_map,
    }


def get_public_auth_config() -> Dict[str, Any]:
    """Safe subset of auth config exposed to the Login page before authentication."""
    cfg = get_sso_config()
    return {
        "sso_enabled": cfg["sso_enabled"],
        "local_login_enabled": cfg["local_login_enabled"],
        "sso_provider_name": cfg["sso_provider_name"],
        "sso_dev_mock": cfg["sso_enabled"] and cfg["sso_dev_mock"],
        "allowed_domains": cfg["allowed_domains"],
    }


def is_email_domain_allowed(email: str, allowed_domains: List[str]) -> bool:
    """Return True if email's domain is in the allowlist (or allowlist is empty)."""
    clean = (email or "").strip().lower()
    if "@" not in clean or " " in clean:
        return False
    domain = clean.rsplit("@", 1)[1]
    if not domain:
        return False
    if not allowed_domains:
        return True
    return domain in {d.strip().lower().lstrip("@") for d in allowed_domains if d.strip()}


def map_initial_role(
    claims: Dict[str, Any],
    role_claim: str,
    role_map: Dict[str, str],
) -> str:
    """Hybrid role mapping: derive initial role from IdP claims on first login.

    Only maps to allowed SSO roles (pengguna, admin, super_admin). Defaults to 'pengguna'.
    """
    if not claims or not role_map:
        return "pengguna"
    raw_val = claims.get(role_claim)
    if raw_val is None:
        return "pengguna"
    values = raw_val if isinstance(raw_val, list) else [raw_val]
    norm_map = {str(k).strip().lower(): str(v).strip().lower() for k, v in role_map.items()}

    # Pick highest-privilege matched role (super_admin > admin > pengguna)
    rank = {"pengguna": 1, "admin": 2, "super_admin": 3}
    best_role = "pengguna"
    for v in values:
        mapped = norm_map.get(str(v).strip().lower())
        if mapped in _ALLOWED_SSO_ROLES and rank[mapped] > rank[best_role]:
            best_role = mapped
    return best_role


def _prune_stores() -> None:
    now = time.time()
    for k in [k for k, v in _AUTH_STATES.items() if now - v["created_at"] > _STATE_TTL_SECONDS]:
        _AUTH_STATES.pop(k, None)
    for k in [k for k, v in _EXCHANGE_CODES.items() if now - v["created_at"] > _EXCHANGE_TTL_SECONDS]:
        _EXCHANGE_CODES.pop(k, None)


def _generate_pkce_pair() -> Tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def create_auth_state() -> Tuple[str, str, str]:
    """Create and persist a short-lived PKCE state + nonce. Returns (state, code_challenge, nonce)."""
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    verifier, challenge = _generate_pkce_pair()
    with _STATE_LOCK:
        _prune_stores()
        _AUTH_STATES[state] = {
            "code_verifier": verifier,
            "nonce": nonce,
            "created_at": time.time(),
        }
    return state, challenge, nonce


def consume_auth_state(state: str) -> Optional[Dict[str, Any]]:
    with _STATE_LOCK:
        _prune_stores()
        return _AUTH_STATES.pop(state, None)


def create_exchange_code(payload: Dict[str, Any]) -> str:
    """Create a 30-second single-use code so JWTs never appear in URLs."""
    code = secrets.token_urlsafe(32)
    with _STATE_LOCK:
        _prune_stores()
        _EXCHANGE_CODES[code] = {
            "payload": payload,
            "created_at": time.time(),
        }
    return code


def consume_exchange_code(code: str) -> Optional[Dict[str, Any]]:
    with _STATE_LOCK:
        _prune_stores()
        entry = _EXCHANGE_CODES.pop(code, None)
        return entry["payload"] if entry else None


def get_oidc_discovery(discovery_url: str) -> Dict[str, Any]:
    """Fetch and cache OIDC well-known discovery document."""
    if not discovery_url:
        raise HTTPException(status_code=500, detail="SSO_DISCOVERY_URL is not configured.")
    now = time.time()
    cached = _DISCOVERY_CACHE.get(discovery_url)
    if cached and (now - cached[0]) < _DISCOVERY_TTL_SECONDS:
        return cached[1]
    try:
        resp = requests.get(discovery_url, timeout=10)
        resp.raise_for_status()
        doc = resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to fetch OIDC discovery metadata: {e}")
    _DISCOVERY_CACHE[discovery_url] = (now, doc)
    return doc


def build_oidc_authorize_url(
    cfg: Dict[str, Any],
    login_hint: Optional[str] = None,
    prompt: Optional[str] = None,
) -> str:
    """Build the IdP Authorization Code + PKCE redirect URL."""
    if not cfg["client_id"] or not cfg["discovery_url"]:
        raise HTTPException(
            status_code=500,
            detail="OIDC SSO is enabled but SSO_DISCOVERY_URL or SSO_CLIENT_ID is missing.",
        )
    doc = get_oidc_discovery(cfg["discovery_url"])
    auth_endpoint = doc.get("authorization_endpoint")
    if not auth_endpoint:
        raise HTTPException(status_code=502, detail="OIDC discovery document missing authorization_endpoint.")

    state, challenge, nonce = create_auth_state()
    params = {
        "client_id": cfg["client_id"],
        "response_type": "code",
        "redirect_uri": cfg["redirect_uri"],
        "scope": cfg["scopes"],
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "response_mode": "query",
    }
    if login_hint and login_hint.strip():
        params["login_hint"] = login_hint.strip()
    if prompt and prompt.strip() in ("select_account", "login"):
        params["prompt"] = prompt.strip()
    return f"{auth_endpoint}?{urllib.parse.urlencode(params)}"


def exchange_oidc_code_for_claims(code: str, state: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Exchange authorization code + PKCE verifier at IdP token endpoint and verify ID token."""
    st = consume_auth_state(state)
    if not st:
        raise HTTPException(status_code=400, detail="Invalid or expired SSO state. Please try signing in again.")

    doc = get_oidc_discovery(cfg["discovery_url"])
    token_endpoint = doc.get("token_endpoint")
    jwks_uri = doc.get("jwks_uri")
    issuer = doc.get("issuer")
    if not token_endpoint or not jwks_uri:
        raise HTTPException(status_code=502, detail="OIDC discovery document missing token_endpoint or jwks_uri.")

    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": cfg["redirect_uri"],
        "client_id": cfg["client_id"],
        "code_verifier": st["code_verifier"],
    }
    if cfg["client_secret"]:
        data["client_secret"] = cfg["client_secret"]

    try:
        tok_resp = requests.post(token_endpoint, data=data, timeout=15)
        tok_resp.raise_for_status()
        tok_json = tok_resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"OIDC token exchange failed: {e}")

    id_token = tok_json.get("id_token")
    if not id_token:
        raise HTTPException(status_code=502, detail="OIDC provider did not return an id_token.")

    try:
        jwks_client = jwt.PyJWKClient(jwks_uri)
        signing_key = jwks_client.get_signing_key_from_jwt(id_token)
        claims = jwt.decode(
            id_token,
            signing_key.key,
            algorithms=["RS256", "RS384", "RS512", "ES256", "ES384"],
            audience=cfg["client_id"],
            issuer=issuer if issuer else None,
            options={"verify_iss": bool(issuer)},
        )
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Invalid OIDC ID token: {e}")

    if claims.get("nonce") != st["nonce"]:
        raise HTTPException(status_code=401, detail="OIDC nonce mismatch.")

    return claims


def _dedupe_username(base: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9._-]", "", (base or "user").strip().lower()) or "user"
    clean = clean[:40]
    candidate = clean
    suffix = 2
    while pg_service.query_one("SELECT 1 FROM users WHERE lower(username) = lower(%s)", (candidate,)):
        candidate = f"{clean[:34]}{suffix}"
        suffix += 1
    return candidate


def provision_or_link_sso_user(
    *,
    provider: str,
    sub: str,
    email: str,
    email_verified: bool,
    display_name: str,
    claims: Dict[str, Any],
    cfg: Dict[str, Any],
    audit_ctx: str = "",
) -> Dict[str, Any]:
    """Authenticate an SSO identity via lookup -> auto-link by email -> JIT create,
    then mint the standard local Legal Analyzer JWT.
    """
    import auth  # late import to avoid circularity

    clean_email = (email or "").strip().lower()
    if not clean_email or not is_email_domain_allowed(clean_email, cfg["allowed_domains"]):
        allowed_str = ", ".join(f"@{d}" for d in cfg["allowed_domains"])
        raise HTTPException(
            status_code=403,
            detail=f"Email domain is not authorized for SSO. Allowed domains: {allowed_str}",
        )

    # 1. Exact SSO identity match
    row = pg_service.query_one(
        "SELECT u.id, u.username, u.email, u.role, u.is_active, u.token_version, u.display_name, "
        "       u.company_id, c.slug AS company_slug, c.name AS company_name "
        "FROM users u "
        "LEFT JOIN companies c ON c.id = u.company_id "
        "WHERE u.sso_provider = %s AND u.sso_sub = %s LIMIT 1",
        (provider, sub),
    )

    # 2. Auto-link existing local account with same verified email
    if row is None and email_verified:
        existing = pg_service.query_one(
            "SELECT u.id, u.username, u.email, u.role, u.is_active, u.token_version, u.display_name, "
            "       u.company_id, c.slug AS company_slug, c.name AS company_name "
            "FROM users u "
            "LEFT JOIN companies c ON c.id = u.company_id "
            "WHERE lower(u.email) = lower(%s) ORDER BY u.created_at ASC LIMIT 1",
            (clean_email,),
        )
        if existing is not None:
            pg_service.execute(
                "UPDATE users SET sso_provider = %s, sso_sub = %s, "
                "display_name = COALESCE(NULLIF(display_name, ''), %s) "
                "WHERE id = %s",
                (provider, sub, display_name or None, existing["id"]),
            )
            row = existing
            log_audit(existing["id"], "SSO_ACCOUNT_LINKED", existing["username"], f"provider={provider} {audit_ctx}")

    # 3. Just-In-Time (JIT) auto-provisioning
    if row is None:
        company = tenant_service.resolve_company_for_email(clean_email)
        company_id = company["id"] if company else None
        new_id = str(uuid.uuid4())
        base_username = clean_email.split("@", 1)[0]
        username = _dedupe_username(base_username)
        initial_role = (
            map_initial_role(claims, cfg["role_claim"], cfg["role_map"])
            if company is not None
            else "pengguna"
        )
        # Unguessable random password hash so local password login never matches
        sentinel_hash = auth.get_password_hash(secrets.token_urlsafe(32))
        pg_service.execute(
            "INSERT INTO users (id, username, email, password_hash, role, is_active, "
            "token_version, display_name, sso_provider, sso_sub, role_source, company_id) "
            "VALUES (%s, %s, %s, %s, %s, TRUE, 0, %s, %s, %s, 'sso', %s)",
            (new_id, username, clean_email, sentinel_hash, initial_role,
             display_name or username, provider, sub, company_id),
        )
        row = {
            "id": new_id,
            "username": username,
            "email": clean_email,
            "role": initial_role,
            "is_active": True,
            "token_version": 0,
            "display_name": display_name or username,
            "company_id": company_id,
            "company_slug": company["slug"] if company else None,
            "company_name": company["name"] if company else None,
        }
        log_audit(new_id, "SSO_JIT_PROVISIONED", username, f"provider={provider} role={initial_role} {audit_ctx}")

    if not row["is_active"]:
        raise HTTPException(status_code=403, detail="Account deactivated. Contact your administrator.")

    role = row["role"] or "pengguna"
    try:
        pg_service.execute(
            "UPDATE users SET last_login = now(), failed_login_count = 0, locked_until = NULL WHERE id = %s",
            (row["id"],),
        )
    except Exception:
        pass

    log_audit(row["id"], "SSO_LOGIN_SUCCESS", row["username"], f"provider={provider} {audit_ctx}")

    access_token = auth.create_access_token(
        data={
            "sub": row["id"],
            "username": row["username"],
            "email": row["email"],
            "role": role,
            "company_id": row.get("company_id"),
            "tv": row["token_version"],
        },
        expires_delta=timedelta(minutes=auth.ACCESS_TOKEN_EXPIRE_MINUTES),
    )
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user": {
            "id": row["id"],
            "username": row["username"],
            "email": row["email"],
            "role": role,
            "display_name": row.get("display_name") or display_name or row["username"],
            "company_id": row.get("company_id"),
            "company_slug": row.get("company_slug"),
            "company_name": row.get("company_name"),
        },
    }
