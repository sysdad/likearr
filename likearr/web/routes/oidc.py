"""Single sign-on's routes: ``GET /oidc/start`` and ``GET /oidc/callback``.

Registered only when single sign-on is configured, and open without a session (`auth._OPEN_PATHS`):
an anonymous visitor starts the flow, and the provider ends it by a cross-site redirect that the
``SameSite=Strict`` session cookie is not sent on.

The flow's state lives in one signed, ten-minute cookie (`TRANSACTION_COOKIE`), never on the
server, so a flood of starts costs nothing and blocks no one. Its ``state`` must equal the
callback's: that binds the callback to the browser that started it.

Nothing here logs or renders the code, the PKCE verifier, a token or the client secret. Every
response carries ``Cache-Control: no-store``.
"""

from __future__ import annotations

import hmac
import logging
import re
import secrets
import string
from typing import Any

import anyio
from itsdangerous import BadData
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from likearr.config import OIDC_ALLOWED_GROUPS_ENV
from likearr.web.auth import (
    AUTH_AT_KEY,
    GENERATION_KEY,
    ISS_KEY,
    METHOD_KEY,
    METHOD_OIDC,
    NAME_KEY,
    SESSION_KEY,
    SUB_KEY,
    _sanitized,
)
from likearr.web.context import _Web, _web
from likearr.web.oidc import OidcError, ProviderUnavailable, authorize_url
from likearr.web.spotify_connect import public_origin

__all__ = ["ROUTES", "TRANSACTION_COOKIE", "TRANSACTION_MAX_AGE_S"]

log = logging.getLogger(__name__)

TRANSACTION_COOKIE = "__Host-likearr_oidc"
"""``__Host-``: only this exact host, over https, at ``/`` may set it, so a sibling host cannot
plant one."""

TRANSACTION_MAX_AGE_S = 600

_VERIFIER_ALPHABET = string.ascii_letters + string.digits + "-._~"
_VERIFIER_LENGTH = 64

UNAVAILABLE = "Single sign-on is unavailable right now. Try again in a minute."
PROXY_HOST = (
    "Single sign-on could not start at this address. The reverse proxy must pass the original Host header to likearr."
)


def _no_store(response: Response) -> Response:
    response.headers["cache-control"] = "no-store"
    return response


async def oidc_start(request: Request) -> Response:
    """GET /oidc/start: mint ``state``, ``nonce`` and the PKCE verifier, keep them in the signed
    transaction cookie, and send the browser to the provider.

    The callback must reach likearr at ``[ui] public_url``, where the cookie is set, so a start at
    any other address is redirected there once (``?h=1``). If it still arrives elsewhere, a proxy is
    rewriting the Host header, and the page says so instead of redirecting again."""
    web = _web(request)
    provider = web.oidc
    assert provider is not None and web.oidc_redirect_uri is not None
    if public_origin(request.headers.get("host", ""), web.oidc_public_url) is None:
        if request.query_params.get("h") == "1":
            log.warning("single sign-on could not start: the request did not arrive at [ui] public_url's host")
            return web.render_login(request, PROXY_HOST, status_code=400)
        return _no_store(RedirectResponse(f"{web.oidc_public_url}/oidc/start?h=1", status_code=303))
    try:
        metadata = await anyio.to_thread.run_sync(provider.metadata, limiter=web.oidc_limiter())
    except ProviderUnavailable:
        return web.render_login(request, UNAVAILABLE, status_code=503)
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    verifier = "".join(secrets.choice(_VERIFIER_ALPHABET) for _ in range(_VERIFIER_LENGTH))
    url = authorize_url(
        metadata,
        client_id=provider.settings.client_id,
        redirect_uri=web.oidc_redirect_uri,
        state=state,
        nonce=nonce,
        code_verifier=verifier,
        groups=provider.settings.allowed_groups is not None,
    )
    response = RedirectResponse(url, status_code=303)
    _set_transaction(web, response, {"state": state, "nonce": nonce, "verifier": verifier})
    return _no_store(response)


def _set_transaction(web: _Web, response: Response, flow: dict[str, str]) -> None:
    """``Secure`` set here, not left to `auth.SecureCookieMiddleware`: the ``__Host-`` prefix
    requires it. ``Lax``, so it comes back on the provider's top-level redirect."""
    response.set_cookie(
        TRANSACTION_COOKIE,
        web.oidc_cookie.dumps(flow),
        max_age=TRANSACTION_MAX_AGE_S,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )


class _Refused(Exception):
    """A callback check failed: `check` names it for the log, the message is safe to show."""

    def __init__(self, check: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.check = check
        self.status = status


FAILED = "Single sign-on failed. Try again."
STARTED_ELSEWHERE = "This sign-in expired or was started in another browser. Try again."
_ERROR_CODE = re.compile(r"[a-z_]+")


async def oidc_callback(request: Request) -> Response:
    """GET /oidc/callback: the provider's redirect back. Checked in order, stopping at the first
    failure: the browser binding, an ``error`` from the provider, RFC 9207's ``iss``, the code
    exchange, the ID token, then the groups. Only then is a session made.

    Every outcome deletes the transaction cookie. A failure renders the login page with the reason
    and logs the check that failed, never a value. Success answers a small page that moves on to
    ``/`` itself: the browser arrived here from the provider's site, so a redirect straight to ``/``
    might not carry the new ``SameSite=Strict`` cookie."""
    web = _web(request)
    try:
        claims = await _checked_claims(web, request)
    except _Refused as refused:
        log.warning("single sign-on refused at the %s check: %s", refused.check, refused)
        response = web.render_login(request, str(refused), status_code=refused.status)
        _delete_transaction(response)
        return response
    name = _sanitized(claims["preferred_username"]) if isinstance(claims.get("preferred_username"), str) else ""
    request.session.clear()
    request.session.update(
        {
            SESSION_KEY: True,
            GENERATION_KEY: web.generation,
            METHOD_KEY: METHOD_OIDC,
            ISS_KEY: claims["iss"],
            SUB_KEY: claims["sub"],
            NAME_KEY: name,
            AUTH_AT_KEY: int(web.now().timestamp()),
        }
    )
    log.info("signed in via single sign-on as %s", name or "a user with no preferred_username")
    response = web.templates.TemplateResponse(request, "oidc_done.html", {})
    response.headers["referrer-policy"] = "no-referrer"
    _delete_transaction(response)
    return _no_store(response)


async def _checked_claims(web: _Web, request: Request) -> dict[str, Any]:
    """The ID token's claims once every check has passed.

    Raises:
        _Refused: the first check that failed.
    """
    provider = web.oidc
    assert provider is not None and web.oidc_redirect_uri is not None
    params = request.query_params
    flow = _transaction(web, request.cookies.get(TRANSACTION_COOKIE))
    if flow is None or not hmac.compare_digest(flow["state"].encode(), params.get("state", "").encode()):
        raise _Refused("browser binding", STARTED_ELSEWHERE)
    if "error" in params:
        code = params["error"]
        named = f" ({code})" if _ERROR_CODE.fullmatch(code) else ""
        raise _Refused("provider error", f"The provider did not sign you in{named}.", 403)
    try:
        metadata = await anyio.to_thread.run_sync(provider.metadata, limiter=web.oidc_limiter())
    except ProviderUnavailable:
        raise _Refused("discovery", UNAVAILABLE, 503) from None
    if "iss" in params:
        if params["iss"] != metadata.issuer:
            raise _Refused("iss", "The answer came from another issuer than the one likearr is set up for.")
    elif metadata.iss_parameter_supported:
        raise _Refused("iss", "The provider's answer did not say which issuer sent it.")
    code = params.get("code", "")
    if not code:
        raise _Refused("code", "The provider's answer has no sign-in code. Try again.")
    nonce, verifier = flow["nonce"], flow["verifier"]
    now = int(web.now().timestamp())

    def exchange_and_validate() -> dict[str, Any]:
        id_token = provider.exchange(code=code, code_verifier=verifier, redirect_uri=web.oidc_redirect_uri or "")
        return provider.validate_id_token(id_token, nonce=nonce, now=now)

    try:
        claims = await anyio.to_thread.run_sync(exchange_and_validate, limiter=web.oidc_limiter())
    except ProviderUnavailable:
        raise _Refused("discovery", UNAVAILABLE, 503) from None
    except OidcError as exc:
        raise _Refused(exc.check, f"Single sign-on failed: {exc}.") from None
    except Exception as exc:  # never a bare 500 that leaves the transaction cookie behind
        raise _Refused(f"token exchange ({type(exc).__name__})", FAILED, 500) from None
    _check_groups(provider.settings.allowed_groups, claims)
    return claims


def _transaction(web: _Web, value: str | None) -> dict[str, str] | None:
    """The signed transaction cookie's ``state``, ``nonce`` and ``verifier``, or ``None`` when it
    is missing, expired, tampered with or malformed."""
    if not value:
        return None
    try:
        flow = web.oidc_cookie.loads(value, max_age=TRANSACTION_MAX_AGE_S)
    except BadData:
        return None
    if not isinstance(flow, dict) or not all(isinstance(flow.get(k), str) for k in ("state", "nonce", "verifier")):
        return None
    return flow


def _check_groups(allowed: tuple[str, ...] | None, claims: dict[str, Any]) -> None:
    """With a group list configured, ``groups`` must be a list of strings holding one of them.

    Raises:
        _Refused: it is not.
    """
    if allowed is None:
        return
    groups = claims.get("groups")
    if not isinstance(groups, list) or not all(isinstance(g, str) for g in groups):
        raise _Refused(
            "groups",
            "The provider sent no groups claim as a list of names. Check that it includes groups in the ID token.",
            403,
        )
    if not set(groups) & set(allowed):
        raise _Refused("groups", f"You are not in a group allowed to use likearr ({OIDC_ALLOWED_GROUPS_ENV}).", 403)


def _delete_transaction(response: Response) -> None:
    response.delete_cookie(TRANSACTION_COOKIE, path="/", secure=True, httponly=True, samesite="lax")


ROUTES: list[Route] = [
    Route("/oidc/start", oidc_start, methods=["GET"]),
    Route("/oidc/callback", oidc_callback, methods=["GET"]),
]
"""Mounted by `create_app` only when single sign-on is configured."""
