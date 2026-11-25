"""REST API router for Generic OIDC Single Sign-On (Microsoft Entra ID ready) + Dev Mock SSO."""

from __future__ import annotations

import hashlib
import urllib.parse
from typing import List, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from services import sso_service
from services.request_meta import get_client_ip, get_user_agent

router = APIRouter(prefix="/api/auth", tags=["sso"])


class SsoExchangeRequest(BaseModel):
    code: str


class DevMockSsoRequest(BaseModel):
    email: str
    display_name: Optional[str] = None
    groups: Optional[List[str]] = None


@router.get("/config")
def get_auth_config():
    """Public auth capabilities for the Login page (SSO toggle, local login toggle, dev mock)."""
    return sso_service.get_public_auth_config()


@router.get("/sso/login")
def start_sso_login(
    login_hint: Optional[str] = Query(default=None),
    prompt: Optional[str] = Query(default=None),
):
    """Redirect browser to the configured OIDC provider's Authorization Code + PKCE URL."""
    cfg = sso_service.get_sso_config()
    if not cfg["sso_enabled"]:
        raise HTTPException(status_code=404, detail="SSO is not enabled.")
    if cfg["sso_dev_mock"]:
        raise HTTPException(
            status_code=400,
            detail="Dev Mock SSO is enabled; use the Dev Mock SSO picker on the login page.",
        )
    auth_url = sso_service.build_oidc_authorize_url(cfg, login_hint=login_hint, prompt=prompt)
    return RedirectResponse(url=auth_url, status_code=302)


@router.get("/sso/callback")
def sso_callback(
    request: Request,
    code: Optional[str] = Query(default=None),
    state: Optional[str] = Query(default=None),
    error: Optional[str] = Query(default=None),
    error_description: Optional[str] = Query(default=None),
):
    """Handle OIDC provider redirect, verify ID token, provision/link user, and redirect to FE with 30s one-time code."""
    cfg = sso_service.get_sso_config()
    fe_cb = cfg["frontend_callback_url"]

    def _redirect_err(msg: str) -> RedirectResponse:
        qs = urllib.parse.urlencode({"error": msg})
        return RedirectResponse(url=f"{fe_cb}?{qs}", status_code=302)

    if not cfg["sso_enabled"]:
        return _redirect_err("SSO is not enabled.")
    if error:
        return _redirect_err(error_description or error)
    if not code or not state:
        return _redirect_err("Missing OIDC authorization code or state.")

    ip = get_client_ip(request)
    ua = get_user_agent(request)
    ctx = f'ip={ip} ua="{ua}"'

    try:
        claims = sso_service.exchange_oidc_code_for_claims(code, state, cfg)
        sub = str(claims.get("sub") or "").strip()
        email = str(
            claims.get("email")
            or claims.get("preferred_username")
            or claims.get("upn")
            or ""
        ).strip().lower()
        # Entra ID v2 tokens often omit email_verified for tenant users; treat non-false as verified
        email_verified = claims.get("email_verified", True) is not False
        display_name = str(claims.get("name") or claims.get("given_name") or "").strip()
        provider = str(claims.get("iss") or "oidc").strip()

        if not sub or not email:
            return _redirect_err("SSO provider did not return required identity claims (sub/email).")

        auth_payload = sso_service.provision_or_link_sso_user(
            provider=provider,
            sub=sub,
            email=email,
            email_verified=email_verified,
            display_name=display_name,
            claims=claims,
            cfg=cfg,
            audit_ctx=ctx,
        )
        one_time_code = sso_service.create_exchange_code(auth_payload)
        return RedirectResponse(
            url=f"{fe_cb}?{urllib.parse.urlencode({'code': one_time_code})}",
            status_code=302,
        )
    except HTTPException as he:
        return _redirect_err(str(he.detail))
    except Exception as e:
        print(f"[SSO] Callback error: {e}")
        return _redirect_err("SSO authentication failed. Please contact your administrator.")


@router.post("/sso/exchange")
def exchange_sso_code(req: SsoExchangeRequest):
    """Swap a 30-second single-use exchange code for the local Legal Analyzer JWT."""
    payload = sso_service.consume_exchange_code((req.code or "").strip())
    if not payload:
        raise HTTPException(status_code=400, detail="Invalid or expired SSO exchange code.")
    return payload


@router.post("/sso/dev-mock")
def dev_mock_sso_login(req: DevMockSsoRequest, request: Request):
    """Dev-only Mock SSO endpoint (only active when SSO_ENABLED=true AND SSO_DEV_MOCK=true).

    Exercises the exact same domain allowlist, auto-linking, JIT provisioning, and hybrid
    role-mapping pipeline as real Microsoft Entra ID OIDC.
    """
    cfg = sso_service.get_sso_config()
    if not (cfg["sso_enabled"] and cfg["sso_dev_mock"]):
        raise HTTPException(status_code=404, detail="Dev Mock SSO is disabled.")

    email = (req.email or "").strip().lower()
    sub = "dev-" + hashlib.sha256(email.encode("utf-8")).hexdigest()[:24]
    display_name = (req.display_name or email.split("@")[0]).strip()
    claims = {
        "sub": sub,
        "email": email,
        "email_verified": True,
        "name": display_name,
        cfg["role_claim"]: req.groups or [],
    }
    ip = get_client_ip(request)
    ua = get_user_agent(request)
    return sso_service.provision_or_link_sso_user(
        provider="dev_mock",
        sub=sub,
        email=email,
        email_verified=True,
        display_name=display_name,
        claims=claims,
        cfg=cfg,
        audit_ctx=f'ip={ip} ua="{ua}"',
    )
