from __future__ import annotations

import base64
import hashlib
import json
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
import structlog
from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy import select, update

from app.api.deps import AppSettings, CurrentUser, DbSession, RedisClient
from app.core.rate_limit import enforce_rate_limit, resolve_client_ip
from app.models import User, UserSession
from app.services.audit import record_audit_log

router = APIRouter(prefix="/auth", tags=["auth"])
_LOGGER = structlog.get_logger("app.auth")

_PKCE_STATE_TTL_SECONDS = 600


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _pkce_challenge_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


async def _fetch_github_user_identity_and_installations(
    *,
    token_url: str,
    api_base_url: str,
    client_id: str,
    client_secret: str,
    code: str,
    code_verifier: str,
    redirect_uri: str,
) -> tuple[int, str, str, list[int]]:
    """Exchange OAuth code with PKCE, fetch user + installations, and discard token."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        token_resp = await client.post(
            token_url,
            headers={"Accept": "application/json"},
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
                "code_verifier": code_verifier,
                "redirect_uri": redirect_uri,
            },
        )
        if token_resp.status_code != 200:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={"code": "github_oauth_failed", "message": "GitHub token exchange failed."},
            )
        token_data = token_resp.json()
        access_token = token_data.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={"code": "github_oauth_failed", "message": "Missing GitHub access token."},
            )

        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {access_token}",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        base = api_base_url.rstrip("/")
        user_resp = await client.get(f"{base}/user", headers=headers)
        if user_resp.status_code != 200:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={
                    "code": "github_user_fetch_failed",
                    "message": "Failed to load GitHub user.",
                },
            )
        user_json: dict[str, Any] = user_resp.json()
        github_user_id = int(user_json["id"])
        github_login = str(user_json["login"]).strip()
        email_raw = user_json.get("email")
        email = (
            str(email_raw).strip().lower()
            if isinstance(email_raw, str) and "@" in email_raw
            else f"{github_user_id}+{github_login.lower()}@users.noreply.github.com"
        )

        inst_resp = await client.get(
            f"{base}/user/installations",
            headers=headers,
            params={"per_page": 100},
        )
        installation_ids: list[int] = []
        if inst_resp.status_code == 200:
            inst_payload = inst_resp.json()
            for item in inst_payload.get("installations", []):
                if isinstance(item, dict) and isinstance(item.get("id"), int):
                    installation_ids.append(int(item["id"]))

        # User access token is never stored or logged and goes out of scope here.
        return github_user_id, github_login, email, installation_ids


def _set_auth_cookies(
    response: Response,
    *,
    settings: AppSettings,
    session_token: str,
    csrf_token: str,
) -> None:
    secure = settings.effective_cookie_secure()
    max_age = settings.SESSION_ABSOLUTE_TTL_SECONDS
    response.set_cookie(
        key=settings.session_cookie_name(),
        value=session_token,
        max_age=max_age,
        path="/",
        httponly=True,
        secure=secure,
        samesite="lax",
    )
    response.set_cookie(
        key=settings.csrf_cookie_name(),
        value=csrf_token,
        max_age=max_age,
        path="/",
        httponly=False,
        secure=secure,
        samesite="lax",
    )


def _clear_auth_cookies(response: Response, *, settings: AppSettings) -> None:
    secure = settings.effective_cookie_secure()
    response.delete_cookie(
        key=settings.session_cookie_name(),
        path="/",
        httponly=True,
        secure=secure,
        samesite="lax",
    )
    response.delete_cookie(
        key=settings.csrf_cookie_name(),
        path="/",
        httponly=False,
        secure=secure,
        samesite="lax",
    )


@router.get("/github/login")
async def github_login(
    request: Request,
    settings: AppSettings,
    redis: RedisClient,
) -> RedirectResponse:
    """Start GitHub App user authorization (Web Application Flow with state + PKCE S256)."""
    if settings.AUTH_MODE != "github":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "auth_mode_disabled", "message": "GitHub login is not enabled."},
        )
    client_ip = resolve_client_ip(request, settings.TRUSTED_PROXY_IPS)
    await enforce_rate_limit(
        redis,
        bucket="auth:login:ip",
        subject=client_ip,
        limit=settings.RATE_LIMIT_LOGIN_PER_MINUTE,
        enabled=settings.RATE_LIMIT_ENABLED,
    )

    state = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(48)
    code_challenge = _pkce_challenge_s256(code_verifier)
    await redis.set(
        f"oauth:pkce:{state}",
        json.dumps({"code_verifier": code_verifier, "ip": client_ip}),
        ex=_PKCE_STATE_TTL_SECONDS,
    )

    callback_url = str(request.url_for("github_auth_callback"))
    params = urlencode(
        {
            "client_id": settings.GITHUB_APP_CLIENT_ID or "",
            "redirect_uri": callback_url,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    return RedirectResponse(
        url=f"{str(settings.GITHUB_OAUTH_AUTHORIZE_URL).rstrip('/')}?{params}",
        status_code=status.HTTP_302_FOUND,
    )


@router.get("/github/callback", name="github_auth_callback")
async def github_auth_callback(
    request: Request,
    session: DbSession,
    settings: AppSettings,
    redis: RedisClient,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
) -> RedirectResponse:
    """Complete GitHub App PKCE login, enforce invite allowlist, and rotate session."""
    if settings.AUTH_MODE != "github":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "auth_mode_disabled", "message": "GitHub login is not enabled."},
        )
    client_ip = resolve_client_ip(request, settings.TRUSTED_PROXY_IPS)
    await enforce_rate_limit(
        redis,
        bucket="auth:callback:ip",
        subject=client_ip,
        limit=settings.RATE_LIMIT_LOGIN_PER_MINUTE,
        enabled=settings.RATE_LIMIT_ENABLED,
    )

    web_base = str(settings.WEB_BASE_URL).rstrip("/")
    if not code or not state:
        return RedirectResponse(url=f"{web_base}/login?error=missing_code", status_code=302)

    raw_pkce = await redis.get(f"oauth:pkce:{state}")
    await redis.delete(f"oauth:pkce:{state}")
    if raw_pkce is None:
        return RedirectResponse(url=f"{web_base}/login?error=invalid_state", status_code=302)
    pkce_data = json.loads(raw_pkce)
    code_verifier = str(pkce_data.get("code_verifier", ""))

    assert settings.GITHUB_APP_CLIENT_ID is not None
    assert settings.GITHUB_APP_CLIENT_SECRET is not None
    (
        github_user_id,
        github_login_name,
        email,
        installation_ids,
    ) = await _fetch_github_user_identity_and_installations(
        token_url=str(settings.GITHUB_OAUTH_TOKEN_URL),
        api_base_url=str(settings.GITHUB_API_BASE_URL),
        client_id=settings.GITHUB_APP_CLIENT_ID,
        client_secret=settings.GITHUB_APP_CLIENT_SECRET.get_secret_value(),
        code=code,
        code_verifier=code_verifier,
        redirect_uri=str(request.url_for("github_auth_callback")),
    )

    allowed_logins = {login.lower() for login in settings.ALLOWED_GITHUB_LOGINS}
    if github_login_name.lower() not in allowed_logins:
        await record_audit_log(
            session,
            actor_user_id=None,
            actor_type="user",
            action="auth_login",
            target_type="github_user",
            target_id=github_login_name.lower(),
            result="denied",
            metadata={"reason": "not_invited"},
        )
        await session.commit()
        denied_resp = RedirectResponse(url=f"{web_base}/not-invited", status_code=302)
        _clear_auth_cookies(denied_resp, settings=settings)
        return denied_resp

    user = (
        await session.execute(select(User).where(User.github_user_id == github_user_id))
    ).scalar_one_or_none()
    if user is None:
        user = (await session.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if user is None:
        user = User(email=email, github_user_id=github_user_id, github_login=github_login_name)
        session.add(user)
        await session.flush()
    else:
        user.github_user_id = github_user_id
        user.github_login = github_login_name

    now = datetime.now(UTC)
    # Session rotation: revoke any prior session cookie presented by this browser.
    prior_cookie = request.cookies.get(settings.session_cookie_name())
    if prior_cookie:
        await session.execute(
            update(UserSession)
            .where(
                UserSession.token_hash == _sha256_hex(prior_cookie),
                UserSession.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )

    session_token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    new_session = UserSession(
        token_hash=_sha256_hex(session_token),
        user_id=user.id,
        csrf_token_hash=_sha256_hex(csrf_token),
        last_seen_at=now,
        expires_at=now + timedelta(seconds=settings.SESSION_ABSOLUTE_TTL_SECONDS),
        ip_prefix=client_ip[:64],
        user_agent=(request.headers.get("user-agent") or "")[:256] or None,
    )
    session.add(new_session)
    await session.flush()

    await redis.set(
        f"user:installations:{user.id}",
        json.dumps(installation_ids),
        ex=3600,
    )

    await record_audit_log(
        session,
        actor_user_id=user.id,
        actor_type="user",
        action="auth_login",
        target_type="user_session",
        target_id=str(new_session.id),
        result="success",
        metadata={"github_login": github_login_name.lower()},
    )
    await session.commit()

    _LOGGER.info("auth_login_succeeded", user_id=str(user.id), github_login=github_login_name)
    resp = RedirectResponse(url=f"{web_base}/", status_code=status.HTTP_302_FOUND)
    _set_auth_cookies(resp, settings=settings, session_token=session_token, csrf_token=csrf_token)
    return resp


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    current_user: CurrentUser,
    session: DbSession,
    settings: AppSettings,
) -> dict[str, str]:
    """Revoke the current server-side session and clear auth cookies."""
    now = datetime.now(UTC)
    cookie_val = request.cookies.get(settings.session_cookie_name())
    if cookie_val:
        await session.execute(
            update(UserSession)
            .where(
                UserSession.token_hash == _sha256_hex(cookie_val),
                UserSession.user_id == current_user.id,
                UserSession.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )
    await record_audit_log(
        session,
        actor_user_id=current_user.id,
        actor_type="user",
        action="auth_logout",
        target_type="user",
        target_id=str(current_user.id),
        result="success",
    )
    await session.commit()
    _clear_auth_cookies(response, settings=settings)
    return {"status": "logged_out"}


@router.post("/logout-all")
async def logout_all(
    response: Response,
    current_user: CurrentUser,
    session: DbSession,
    settings: AppSettings,
) -> dict[str, str]:
    """Revoke all active server-side sessions for the current user."""
    now = datetime.now(UTC)
    await session.execute(
        update(UserSession)
        .where(
            UserSession.user_id == current_user.id,
            UserSession.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    await record_audit_log(
        session,
        actor_user_id=current_user.id,
        actor_type="user",
        action="auth_logout_all",
        target_type="user",
        target_id=str(current_user.id),
        result="success",
    )
    await session.commit()
    _clear_auth_cookies(response, settings=settings)
    return {"status": "all_sessions_revoked"}
