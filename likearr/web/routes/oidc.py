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

import logging
import secrets
import string

import anyio
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from likearr.web.context import _Web, _web
from likearr.web.oidc import ProviderUnavailable, authorize_url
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
        metadata = await anyio.to_thread.run_sync(provider.metadata)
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


ROUTES: list[Route] = [
    Route("/oidc/start", oidc_start, methods=["GET"]),
]
"""Mounted by `create_app` only when single sign-on is configured."""
