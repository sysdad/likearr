"""Single sign-on's routes, end to end against a fake provider that signs real tokens.

Over https (`BASE`), because the transaction cookie is ``Secure`` and the test client's jar never
returns a ``Secure`` cookie over http. The jar ignores ``SameSite``, so cookie attributes are read
from ``Set-Cookie`` itself.
"""

from __future__ import annotations

import base64
import json
import logging
import time
import urllib.parse
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest
from itsdangerous import TimestampSigner, URLSafeTimedSerializer
from starlette.testclient import TestClient

from likearr.config import OidcSettings
from likearr.logging_setup import setup_logging
from likearr.web.app import WebSettings, create_app
from likearr.web.context import OIDC_THREADS
from likearr.web.oidc import OidcProvider, code_challenge
from tests.web.app_support import CONFIG, NOW, PASSWORD
from tests.web.test_oidc import CLIENT_ID, DISCOVERY, DROP, ISSUER, SETTINGS, FakeProvider, _claims, _sign

PUBLIC_URL = "https://likearr.example.com"
BASE = PUBLIC_URL
COOKIE = "__Host-likearr_oidc"
SESSION = "likearr_session"
SESSION_SECRET = "session-secret-for-tests"
BARE_START = "/oidc/start"
START = "/oidc/start?h=1"
"""Where the login page's link points: straight at the public URL, already marked as redirected."""
ANY_GROUP = replace(SETTINGS, allowed_groups=None)


class Now:
    """`WebSettings.now`, moved by the test."""

    def __init__(self) -> None:
        self.at = NOW

    def __call__(self) -> datetime:
        return self.at


@pytest.fixture(autouse=True)
def _hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LIKEARR_ALLOWED_HOSTS", "testserver,likearr.example.com")


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider()


@pytest.fixture
def now() -> Now:
    return Now()


def _config(tmp_path: Path, public_url: str = PUBLIC_URL) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG.replace("[ui]\n", f'[ui]\npublic_url = "{public_url}"\n'))
    return path


def _app(
    tmp_path: Path,
    fake: FakeProvider,
    now: Now,
    *,
    password: str | None = None,
    oidc: OidcSettings | None = SETTINGS,
    public_url: str = PUBLIC_URL,
) -> Any:
    return create_app(
        WebSettings(
            config_path=_config(tmp_path, public_url),
            password=password,
            oidc=oidc,
            oidc_transport=fake.transport,
            now=now,
            session_secret=SESSION_SECRET,
        )
    )


def _web(app: Any) -> Any:
    while not hasattr(app, "state"):
        app = app.app
    return app.state.web


@pytest.fixture
def app(tmp_path: Path, fake: FakeProvider, now: Now) -> Any:
    return _app(tmp_path, fake, now)


@pytest.fixture
def client(app: Any) -> Iterator[TestClient]:
    with TestClient(app, base_url=BASE) as c:
        yield c


def _set_cookie(response: Any, name: str) -> str:
    """The one ``Set-Cookie`` header for `name`."""
    (header,) = [h for h in response.headers.get_list("set-cookie") if h.startswith(f"{name}=")]
    return header


def _attributes(header: str) -> set[str]:
    return {part.strip().lower() for part in header.split(";")[1:]}


def _transaction(app: Any, response: Any) -> dict[str, str]:
    value = _set_cookie(response, COOKIE).split(";", 1)[0].split("=", 1)[1]
    return _web(app).oidc_cookie.loads(value)


# ---------------------------------------------------------------- /oidc/start


def test_start_redirects_to_the_provider_with_every_parameter_and_s256(app: Any, client: TestClient) -> None:
    response = client.get(START, follow_redirects=False)

    assert response.status_code == 303
    location = urllib.parse.urlsplit(response.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == DISCOVERY["authorization_endpoint"]
    params = dict(urllib.parse.parse_qsl(location.query))
    flow = _transaction(app, response)
    assert params == {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": f"{PUBLIC_URL}/oidc/callback",
        "scope": "openid profile",
        "state": flow["state"],
        "nonce": flow["nonce"],
        "code_challenge": code_challenge(flow["verifier"]),
        "code_challenge_method": "S256",
    }
    assert "response_mode" not in params


@pytest.mark.parametrize(("oidc", "expected"), [(SETTINGS, "openid profile groups"), (ANY_GROUP, "openid profile")])
def test_start_asks_for_groups_when_a_group_list_is_set_and_the_provider_offers_it(
    tmp_path: Path, fake: FakeProvider, now: Now, oidc: OidcSettings, expected: str
) -> None:
    fake.discovery["scopes_supported"] = ["openid", "profile", "groups"]
    with TestClient(_app(tmp_path, fake, now, oidc=oidc), base_url=BASE) as client:
        response = client.get(START, follow_redirects=False)

    params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(response.headers["location"]).query))
    assert params["scope"] == expected


def test_start_mints_fresh_random_values_each_time(app: Any, client: TestClient) -> None:
    first = _transaction(app, client.get(START, follow_redirects=False))
    second = _transaction(app, client.get(START, follow_redirects=False))

    for name in ("state", "nonce", "verifier"):
        assert first[name] != second[name]
    assert len(first["state"]) >= 43
    assert len(first["nonce"]) >= 43
    assert len(first["verifier"]) == 64


def test_the_transaction_cookie_is_host_prefixed_secure_lax_and_short_lived(client: TestClient) -> None:
    response = client.get(START, follow_redirects=False)

    header = _set_cookie(response, COOKIE)
    attributes = _attributes(header)
    assert {"secure", "httponly", "samesite=lax", "path=/", "max-age=600"} <= attributes
    assert not any(a.startswith("domain") for a in attributes)


def test_start_is_never_cached(client: TestClient) -> None:
    assert client.get(START, follow_redirects=False).headers["cache-control"] == "no-store"


def test_start_needs_no_session_and_sets_none(client: TestClient) -> None:
    response = client.get(START, follow_redirects=False)

    assert response.status_code == 303
    assert not [h for h in response.headers.get_list("set-cookie") if h.startswith("likearr_session=")]


def test_start_from_another_host_redirects_once_to_the_public_url(app: Any) -> None:
    with TestClient(app, base_url="https://testserver") as other:
        response = other.get(BARE_START, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == f"{PUBLIC_URL}/oidc/start?h=1"
    assert response.headers["cache-control"] == "no-store"
    assert not response.headers.get_list("set-cookie")


def test_a_start_without_the_marker_always_redirects_to_the_public_url(client: TestClient) -> None:
    response = client.get(BARE_START, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == f"{PUBLIC_URL}/oidc/start?h=1"
    assert response.headers["cache-control"] == "no-store"
    assert not response.headers.get_list("set-cookie")


def test_a_port_in_the_public_url_does_not_stop_the_start(tmp_path: Path, fake: FakeProvider, now: Now) -> None:
    app = _app(tmp_path, fake, now, public_url="https://likearr.example.com:8443")
    with TestClient(app, base_url="https://likearr.example.com") as client:
        response = client.get(START, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].startswith(DISCOVERY["authorization_endpoint"])


def test_a_redirected_start_that_still_arrives_at_another_host_explains_the_proxy(app: Any) -> None:
    with TestClient(app, base_url="https://testserver") as other:
        response = other.get(START, follow_redirects=False)

    assert response.status_code == 400
    assert "Host header" in response.text
    assert response.headers["cache-control"] == "no-store"
    assert not response.headers.get_list("set-cookie")


def test_a_redirected_start_at_the_public_url_carries_on(client: TestClient) -> None:
    response = client.get(START, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].startswith(DISCOVERY["authorization_endpoint"])


def test_start_with_the_provider_down_says_single_sign_on_is_unavailable(
    client: TestClient, fake: FakeProvider
) -> None:
    fake.down = True

    response = client.get(START, follow_redirects=False)

    assert response.status_code == 503
    assert "unavailable" in response.text
    assert response.headers["cache-control"] == "no-store"
    assert not response.headers.get_list("set-cookie")


def test_the_unavailable_error_is_shown_once(client: TestClient, fake: FakeProvider) -> None:
    fake.down = True

    page = client.get(START, follow_redirects=False).text

    assert page.count("unavailable right now") == 1


def test_start_answers_404_when_single_sign_on_is_off(tmp_path: Path, fake: FakeProvider, now: Now) -> None:
    app = _app(tmp_path, fake, now, password=PASSWORD, oidc=None)
    with TestClient(app, base_url=BASE) as c:
        assert c.get(BARE_START, follow_redirects=False).status_code == 404
        assert c.get("/oidc/callback", follow_redirects=False).status_code == 404


def test_the_provider_name_does_not_change_the_flow(tmp_path: Path, fake: FakeProvider, now: Now) -> None:
    app = _app(tmp_path, fake, now, oidc=replace(SETTINGS, provider_name="Authentik"))
    with TestClient(app, base_url=BASE) as c:
        assert c.get(START, follow_redirects=False).status_code == 303


def test_start_is_fetched_from_the_issuer(client: TestClient, fake: FakeProvider) -> None:
    client.get(START, follow_redirects=False)

    assert {r.url.host for r in fake.requests} == {urllib.parse.urlsplit(ISSUER).hostname}


# ---------------------------------------------------------------- /oidc/callback

CODE = "code-SENTINEL"
STARTED_ELSEWHERE = "started in another browser"


def _flow(app: Any, client: TestClient) -> dict[str, str]:
    """Start a sign-in in `client`, whose jar then holds the transaction cookie."""
    return _transaction(app, client.get(START, follow_redirects=False))


def _id_token(fake: FakeProvider, flow: dict[str, str], now: Now, **changes: object) -> None:
    """Have the fake provider's token endpoint answer with a good ID token, changed by `changes`."""
    at = int(now.at.timestamp())
    claims = _claims(nonce=flow["nonce"], exp=at + 300, iat=at)
    claims.update(changes)
    for name in [n for n, v in changes.items() if v is DROP]:
        del claims[name]
    fake.token_body = {"id_token": _sign(claims), "access_token": "access-SENTINEL", "token_type": "Bearer"}


def _callback(client: TestClient, flow: dict[str, str] | None = None, **params: str | None) -> Any:
    query = {"state": flow["state"] if flow else "no-flow", "code": CODE, **params}
    return client.get(
        "/oidc/callback", params={k: v for k, v in query.items() if v is not None}, follow_redirects=False
    )


def _session(response: Any) -> dict[str, Any]:
    value = _set_cookie(response, SESSION).split(";", 1)[0].split("=", 1)[1]
    return json.loads(base64.b64decode(TimestampSigner(SESSION_SECRET).unsign(value)))


def _session_cookie(data: dict[str, Any]) -> str:
    return TimestampSigner(SESSION_SECRET).sign(base64.b64encode(json.dumps(data).encode())).decode()


def _sign_in(app: Any, client: TestClient, fake: FakeProvider, now: Now) -> Any:
    flow = _flow(app, client)
    _id_token(fake, flow, now)
    response = _callback(client, flow)
    assert response.status_code == 200, response.text
    return response


def _refused(response: Any, status: int = 400) -> str:
    """A refused callback: the login page with an error, no session, the transaction cookie deleted."""
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "no-store"
    assert not [h for h in response.headers.get_list("set-cookie") if h.startswith(f"{SESSION}=")]
    deleted = _set_cookie(response, COOKIE)
    assert {"secure", "path=/", "max-age=0"} <= _attributes(deleted)
    assert 'class="error"' in response.text
    assert "Log out" not in response.text
    assert CODE not in response.text
    return response.text


def test_a_full_sign_in(app: Any, client: TestClient, fake: FakeProvider, now: Now) -> None:
    response = _sign_in(app, client, fake, now)

    session = _session(response)
    assert session == {
        "authenticated": True,
        "generation": _web(app).generation,
        "method": "oidc",
        "iss": ISSUER,
        "sub": "subject-1",
        "name": "listener",
        "auth_at": int(NOW.timestamp()),
    }
    assert "samesite=strict" in _attributes(_set_cookie(response, SESSION))
    assert client.get("/", follow_redirects=False).status_code == 200


def test_the_code_is_exchanged_with_the_verifier_and_the_redirect_uri(
    app: Any, client: TestClient, fake: FakeProvider, now: Now
) -> None:
    flow = _flow(app, client)
    _id_token(fake, flow, now)
    _callback(client, flow)

    (token_request,) = [r for r in fake.requests if r.method == "POST"]
    form = dict(urllib.parse.parse_qsl(token_request.content.decode()))
    assert form == {
        "grant_type": "authorization_code",
        "code": CODE,
        "redirect_uri": f"{PUBLIC_URL}/oidc/callback",
        "code_verifier": flow["verifier"],
    }


def test_sign_in_replaces_whatever_session_was_there(
    app: Any, client: TestClient, fake: FakeProvider, now: Now
) -> None:
    client.cookies.set(SESSION, _session_cookie({"authenticated": True, "generation": "old", "stale": "x"}))

    session = _session(_sign_in(app, client, fake, now))

    assert "stale" not in session
    assert session["generation"] == _web(app).generation


def test_the_display_name_is_sanitised(app: Any, client: TestClient, fake: FakeProvider, now: Now) -> None:
    flow = _flow(app, client)
    _id_token(fake, flow, now, preferred_username="lis\ntener\x1b")

    assert _session(_callback(client, flow))["name"] == "listener"


def test_a_sign_in_is_logged_by_name(
    app: Any, client: TestClient, fake: FakeProvider, now: Now, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        _sign_in(app, client, fake, now)

    assert "signed in via single sign-on as listener" in caplog.text


def test_the_interstitial_moves_on_without_a_referrer_and_is_never_cached(
    app: Any, client: TestClient, fake: FakeProvider, now: Now
) -> None:
    response = _sign_in(app, client, fake, now)

    assert '<meta http-equiv="refresh" content="0; url=/">' in response.text
    assert 'href="/"' in response.text
    assert response.headers.get_list("referrer-policy") == ["no-referrer"]
    assert response.headers["cache-control"] == "no-store"
    assert "Log out" not in response.text
    deleted = _set_cookie(response, COOKIE)
    assert {"secure", "path=/", "max-age=0"} <= _attributes(deleted)


def test_other_pages_keep_the_same_origin_referrer_policy(client: TestClient) -> None:
    assert client.get("/login").headers.get_list("referrer-policy") == ["same-origin"]


# Browser binding


def test_a_callback_without_the_transaction_cookie_is_refused(
    client: TestClient, fake: FakeProvider, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        text = _refused(_callback(client))

    assert STARTED_ELSEWHERE in text
    assert fake.requests == []
    assert "browser" in caplog.text
    assert CODE not in caplog.text


def test_a_callback_for_another_flow_is_refused(app: Any, client: TestClient, fake: FakeProvider, now: Now) -> None:
    flow = _flow(app, client)
    _id_token(fake, flow, now)

    assert STARTED_ELSEWHERE in _refused(_callback(client, flow, state="another-flows-state"))
    assert not [r for r in fake.requests if r.method == "POST"]


def test_a_tampered_transaction_cookie_is_refused(app: Any, client: TestClient, fake: FakeProvider, now: Now) -> None:
    flow = _flow(app, client)
    forged = _web(app).oidc_cookie.dumps({**flow, "nonce": "chosen"}) + "x"
    client.cookies.clear()
    client.cookies.set(COOKIE, forged)

    assert STARTED_ELSEWHERE in _refused(_callback(client, flow))


def test_a_cookie_signed_with_another_key_is_refused(app: Any, client: TestClient) -> None:
    flow = {"state": "s" * 43, "nonce": "n" * 43, "verifier": "v" * 64}
    client.cookies.set(COOKIE, URLSafeTimedSerializer("another-key", salt="likearr-oidc-transaction").dumps(flow))

    assert STARTED_ELSEWHERE in _refused(_callback(client, flow))


def test_an_expired_transaction_cookie_is_refused(
    app: Any, client: TestClient, fake: FakeProvider, now: Now, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow = {"state": "s" * 43, "nonce": "n" * 43, "verifier": "v" * 64}
    real = time.time
    with monkeypatch.context() as m:
        m.setattr(time, "time", lambda: real() - 601)
        old = _web(app).oidc_cookie.dumps(flow)
    client.cookies.set(COOKIE, old)
    _id_token(fake, flow, now)

    assert STARTED_ELSEWHERE in _refused(_callback(client, flow))


# The provider's answer


def test_an_error_from_the_provider_is_shown_by_its_code(app: Any, client: TestClient) -> None:
    flow = _flow(app, client)

    text = _refused(_callback(client, flow, code=None, error="access_denied", error_description="<b>no</b>"), 403)

    assert "access_denied" in text
    assert "<b>no</b>" not in text


def test_an_odd_error_code_is_not_echoed(app: Any, client: TestClient) -> None:
    flow = _flow(app, client)

    text = _refused(_callback(client, flow, code=None, error="<script>x</script>"), 403)

    assert "<script>x" not in text
    assert "&lt;script&gt;" not in text


def test_an_error_is_handled_only_after_the_browser_check(client: TestClient) -> None:
    text = _refused(_callback(client, None, code=None, error="access_denied"))

    assert STARTED_ELSEWHERE in text


def test_a_callback_without_a_code_is_refused(app: Any, client: TestClient) -> None:
    flow = _flow(app, client)

    _refused(_callback(client, flow, code=None))


def test_an_iss_parameter_for_another_issuer_is_refused(
    app: Any, client: TestClient, fake: FakeProvider, now: Now
) -> None:
    flow = _flow(app, client)
    _id_token(fake, flow, now)

    _refused(_callback(client, flow, iss="https://auth.example.com/application/o/other/"))
    assert not [r for r in fake.requests if r.method == "POST"]


def test_the_right_iss_parameter_is_accepted(app: Any, client: TestClient, fake: FakeProvider, now: Now) -> None:
    flow = _flow(app, client)
    _id_token(fake, flow, now)

    assert _callback(client, flow, iss=ISSUER).status_code == 200


def test_a_missing_iss_is_refused_when_the_provider_says_it_sends_one(
    app: Any, client: TestClient, fake: FakeProvider, now: Now
) -> None:
    fake.discovery["authorization_response_iss_parameter_supported"] = True
    flow = _flow(app, client)
    _id_token(fake, flow, now)

    _refused(_callback(client, flow))


def test_a_missing_iss_is_accepted_when_the_provider_does_not_send_one(
    app: Any, client: TestClient, fake: FakeProvider, now: Now
) -> None:
    flow = _flow(app, client)
    _id_token(fake, flow, now)

    assert _callback(client, flow).status_code == 200


def test_a_refused_code_is_refused(app: Any, client: TestClient, fake: FakeProvider) -> None:
    flow = _flow(app, client)
    fake.token_status = 400
    fake.token_body = {"error": "invalid_grant"}

    assert "invalid_grant" in _refused(_callback(client, flow))


def test_an_id_token_that_fails_a_check_is_refused_with_its_reason(
    app: Any, client: TestClient, fake: FakeProvider, now: Now, caplog: pytest.LogCaptureFixture
) -> None:
    flow = _flow(app, client)
    _id_token(fake, flow, now, nonce="another-nonce")

    with caplog.at_level(logging.WARNING):
        assert "nonce" in _refused(_callback(client, flow))

    assert "nonce" in caplog.text
    assert flow["nonce"] not in caplog.text
    assert flow["state"] not in caplog.text


def test_a_token_from_the_future_names_the_clock(app: Any, client: TestClient, fake: FakeProvider, now: Now) -> None:
    flow = _flow(app, client)
    _id_token(fake, flow, now, iat=int(now.at.timestamp()) + 3600, exp=int(now.at.timestamp()) + 7200)

    assert "clock" in _refused(_callback(client, flow))


def test_a_provider_that_is_down_at_the_callback_is_refused(app: Any, client: TestClient, fake: FakeProvider) -> None:
    flow = _flow(app, client)
    fake.down = True

    assert "could not reach" in _refused(_callback(client, flow))


def test_a_provider_unreachable_for_discovery_at_the_callback_is_unavailable(
    app: Any, client: TestClient, fake: FakeProvider
) -> None:
    flow = _flow(app, client)
    _web(app).oidc = OidcProvider(SETTINGS, transport=fake.transport)  # nothing cached
    fake.down = True

    assert "unavailable" in _refused(_callback(client, flow), 503)


def test_provider_calls_run_under_the_apps_own_thread_limiter(
    app: Any, client: TestClient, fake: FakeProvider, now: Now, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = anyio.to_thread.run_sync
    limiters: list[object] = []

    async def run_sync(func: Any, *args: Any, **kwargs: Any) -> Any:
        if func.__module__.startswith("likearr.web") and "oidc" in func.__qualname__ + func.__module__:
            limiters.append(kwargs.get("limiter"))
        return await real(func, *args, **kwargs)

    monkeypatch.setattr(anyio.to_thread, "run_sync", run_sync)
    _sign_in(app, client, fake, now)

    assert len(limiters) == 3
    assert all(isinstance(limiter, anyio.CapacityLimiter) for limiter in limiters)
    assert len({id(limiter) for limiter in limiters}) == 1
    assert limiters[0].total_tokens == OIDC_THREADS  # type: ignore[union-attr]


def test_an_unexpected_error_at_the_callback_renders_the_failure_page(
    app: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    flow = _flow(app, client)

    def boom(**_: Any) -> str:
        raise RuntimeError("SENTINEL-detail")

    monkeypatch.setattr(_web(app).oidc, "exchange", boom)

    with caplog.at_level(logging.WARNING):
        text = _refused(_callback(client, flow), 500)

    assert "Single sign-on failed" in text
    assert "RuntimeError" in caplog.text
    assert "SENTINEL-detail" not in caplog.text
    assert "SENTINEL-detail" not in text


# Groups


@pytest.mark.parametrize(
    ("groups", "expected"),
    [
        (["other-group"], "not in a group"),
        (DROP, "groups"),
        ("likearr-admins", "groups"),
        (["likearr-admins", 7], "groups"),
    ],
)
def test_groups_must_hold_an_allowed_group(
    app: Any, client: TestClient, fake: FakeProvider, now: Now, groups: object, expected: str
) -> None:
    flow = _flow(app, client)
    _id_token(fake, flow, now, groups=groups)

    assert expected in _refused(_callback(client, flow), 403)


def test_one_allowed_group_among_others_is_enough(app: Any, client: TestClient, fake: FakeProvider, now: Now) -> None:
    flow = _flow(app, client)
    _id_token(fake, flow, now, groups=["family", "likearr-admins"])

    assert _callback(client, flow).status_code == 200


def test_any_group_lets_in_without_a_groups_claim(tmp_path: Path, fake: FakeProvider, now: Now) -> None:
    app = _app(tmp_path, fake, now, oidc=replace(SETTINGS, allowed_groups=None))
    with TestClient(app, base_url=BASE) as c:
        flow = _flow(app, c)
        _id_token(fake, flow, now, groups=DROP)

        assert _callback(c, flow).status_code == 200


# ---------------------------------------------------------------- session lifetime


def test_a_single_sign_on_session_ends_after_twelve_hours(
    app: Any, client: TestClient, fake: FakeProvider, now: Now
) -> None:
    _sign_in(app, client, fake, now)

    now.at = NOW + timedelta(hours=12) - timedelta(seconds=1)
    assert client.get("/", follow_redirects=False).status_code == 200
    now.at = NOW + timedelta(hours=12)
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_an_expired_single_sign_on_session_gets_the_plain_404(
    app: Any, client: TestClient, fake: FakeProvider, now: Now
) -> None:
    _sign_in(app, client, fake, now)
    assert "Log out" in client.get("/static/nothing-here.css").text

    now.at = NOW + timedelta(hours=13)
    response = client.get("/static/nothing-here.css")
    assert response.status_code == 404
    assert response.text == "Not Found"


@pytest.mark.parametrize("auth_at", [DROP, int(NOW.timestamp()) + 60, "1790186400", True, None])
def test_a_single_sign_on_session_without_a_sound_auth_at_is_not_signed_in(
    app: Any, client: TestClient, auth_at: object
) -> None:
    data = {"authenticated": True, "generation": _web(app).generation, "method": "oidc", "auth_at": auth_at}
    if auth_at is DROP:
        del data["auth_at"]
    client.cookies.set(SESSION, _session_cookie(data))

    assert client.get("/", follow_redirects=False).status_code == 303


def test_a_password_session_keeps_its_seven_days(tmp_path: Path, fake: FakeProvider, now: Now) -> None:
    app = _app(tmp_path, fake, now, password=PASSWORD)
    with TestClient(app, base_url=BASE) as c:
        assert c.post("/login", data={"password": PASSWORD}, follow_redirects=False).status_code == 303
        now.at = NOW + timedelta(days=3)

        assert c.get("/", follow_redirects=False).status_code == 200


def test_logout_ends_a_single_sign_on_session(app: Any, client: TestClient, fake: FakeProvider, now: Now) -> None:
    response = _sign_in(app, client, fake, now)
    kept = _set_cookie(response, SESSION).split(";", 1)[0].split("=", 1)[1]

    client.post("/logout", follow_redirects=False)
    client.cookies.set(SESSION, kept)

    assert client.get("/", follow_redirects=False).status_code == 303


# ---------------------------------------------------------------- the access log


def test_the_code_in_a_callback_access_line_is_redacted(capsys: pytest.CaptureFixture[str]) -> None:
    """TestClient never writes access lines, so this emits one shaped like uvicorn's."""
    setup_logging(verbose=False)

    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d',
        "192.0.2.10:51000",
        "GET",
        f"/oidc/callback?state=some-state&code={CODE}&iss=x",
        "1.1",
        200,
    )

    err = capsys.readouterr().err
    assert "/oidc/callback?state=some-state&code=" in err
    assert CODE not in err


# ---------------------------------------------------------------- the login page

SSO_LINK = f'<a href="{PUBLIC_URL}/oidc/start?h=1"'


def test_with_password_login_off_the_form_is_hidden_and_the_link_shown(client: TestClient) -> None:
    page = client.get("/login")

    assert page.status_code == 200
    assert 'name="password"' not in page.text
    assert 'action="/login"' not in page.text
    assert SSO_LINK in page.text
    assert "Sign in with single sign-on" in page.text
    assert page.headers["cache-control"] == "no-store"


def test_with_password_login_off_posting_a_password_is_405_and_sets_no_session(client: TestClient) -> None:
    for data in ({"password": PASSWORD}, {"password": ""}):
        response = client.post("/login", data=data, follow_redirects=False)

        assert response.status_code == 405
        assert not [h for h in response.headers.get_list("set-cookie") if h.startswith(f"{SESSION}=")]
    assert client.get("/", follow_redirects=False).status_code == 303


def test_the_single_sign_on_control_is_a_link_not_a_form(client: TestClient) -> None:
    page = client.get("/login").text

    assert "/oidc/start" not in "".join(part for part in page.split("<form")[1:])
    assert page.count("/oidc/start") == 1


def test_the_link_names_the_provider(tmp_path: Path, fake: FakeProvider, now: Now) -> None:
    app = _app(tmp_path, fake, now, oidc=replace(SETTINGS, provider_name="Authentik"))
    with TestClient(app, base_url=BASE) as c:
        assert "Sign in with Authentik" in c.get("/login").text


def test_with_both_methods_both_work(tmp_path: Path, fake: FakeProvider, now: Now) -> None:
    app = _app(tmp_path, fake, now, password=PASSWORD)
    with TestClient(app, base_url=BASE) as c:
        page = c.get("/login").text
        assert 'name="password"' in page
        assert SSO_LINK in page
        assert c.post("/login", data={"password": PASSWORD}, follow_redirects=False).status_code == 303
        assert c.get("/", follow_redirects=False).status_code == 200
    with TestClient(app, base_url=BASE) as c:
        _sign_in(app, c, fake, now)
        assert c.get("/", follow_redirects=False).status_code == 200


def test_without_single_sign_on_there_is_no_link(tmp_path: Path, fake: FakeProvider, now: Now) -> None:
    app = _app(tmp_path, fake, now, password=PASSWORD, oidc=None)
    with TestClient(app, base_url=BASE) as c:
        page = c.get("/login").text

    assert 'name="password"' in page
    assert "/oidc/start" not in page
    assert "single sign-on" not in page.lower()


def test_the_login_page_never_fetches_from_the_provider(client: TestClient, fake: FakeProvider) -> None:
    page = client.get("/login").text

    assert fake.requests == []
    assert "unavailable" not in page


def test_with_the_provider_down_the_login_page_says_unavailable_without_fetching(
    client: TestClient, fake: FakeProvider
) -> None:
    fake.down = True
    client.get(START, follow_redirects=False)
    asked = len(fake.requests)

    page = client.get("/login").text

    assert "Single sign-on is unavailable right now." in page
    assert len(fake.requests) == asked


def _anonymous(text: str) -> None:
    assert "Log out" not in text
    assert 'class="count"' not in text
    assert 'href="/plan"' not in text
    assert "app-footer" not in text


def test_a_refused_callback_shows_no_nav(client: TestClient) -> None:
    _anonymous(_refused(_callback(client)))


def test_the_proxy_host_page_shows_no_nav(app: Any) -> None:
    with TestClient(app, base_url="https://testserver") as other:
        _anonymous(other.get(START).text)


def test_the_login_page_shows_no_nav(client: TestClient) -> None:
    _anonymous(client.get("/login").text)
