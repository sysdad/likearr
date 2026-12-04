"""Single sign-on's routes, end to end against a fake provider that signs real tokens.

Over https (`BASE`), because the transaction cookie is ``Secure`` and the test client's jar never
returns a ``Secure`` cookie over http. The jar ignores ``SameSite``, so cookie attributes are read
from ``Set-Cookie`` itself.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from likearr.config import OidcSettings
from likearr.web.app import WebSettings, create_app
from likearr.web.oidc import code_challenge
from tests.web.app_support import CONFIG, NOW, PASSWORD
from tests.web.test_oidc import CLIENT_ID, DISCOVERY, ISSUER, SETTINGS, FakeProvider

PUBLIC_URL = "https://likearr.example.com"
BASE = PUBLIC_URL
COOKIE = "__Host-likearr_oidc"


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


def _config(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG.replace("[ui]\n", f'[ui]\npublic_url = "{PUBLIC_URL}"\n'))
    return path


def _app(
    tmp_path: Path,
    fake: FakeProvider,
    now: Now,
    *,
    password: str | None = None,
    oidc: OidcSettings | None = SETTINGS,
) -> Any:
    return create_app(
        WebSettings(
            config_path=_config(tmp_path),
            password=password,
            oidc=oidc,
            oidc_transport=fake.transport,
            now=now,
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
    response = client.get("/oidc/start", follow_redirects=False)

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


def test_start_mints_fresh_random_values_each_time(app: Any, client: TestClient) -> None:
    first = _transaction(app, client.get("/oidc/start", follow_redirects=False))
    second = _transaction(app, client.get("/oidc/start", follow_redirects=False))

    for name in ("state", "nonce", "verifier"):
        assert first[name] != second[name]
    assert len(first["state"]) >= 43
    assert len(first["nonce"]) >= 43
    assert len(first["verifier"]) == 64


def test_the_transaction_cookie_is_host_prefixed_secure_lax_and_short_lived(client: TestClient) -> None:
    response = client.get("/oidc/start", follow_redirects=False)

    header = _set_cookie(response, COOKIE)
    attributes = _attributes(header)
    assert {"secure", "httponly", "samesite=lax", "path=/", "max-age=600"} <= attributes
    assert not any(a.startswith("domain") for a in attributes)


def test_start_is_never_cached(client: TestClient) -> None:
    assert client.get("/oidc/start", follow_redirects=False).headers["cache-control"] == "no-store"


def test_start_needs_no_session_and_sets_none(client: TestClient) -> None:
    response = client.get("/oidc/start", follow_redirects=False)

    assert response.status_code == 303
    assert not [h for h in response.headers.get_list("set-cookie") if h.startswith("likearr_session=")]


def test_start_from_another_host_redirects_once_to_the_public_url(app: Any) -> None:
    with TestClient(app, base_url="https://testserver") as other:
        response = other.get("/oidc/start", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == f"{PUBLIC_URL}/oidc/start?h=1"
    assert response.headers["cache-control"] == "no-store"
    assert not response.headers.get_list("set-cookie")


def test_a_redirected_start_that_still_arrives_at_another_host_explains_the_proxy(app: Any) -> None:
    with TestClient(app, base_url="https://testserver") as other:
        response = other.get("/oidc/start?h=1", follow_redirects=False)

    assert response.status_code == 400
    assert "Host header" in response.text
    assert response.headers["cache-control"] == "no-store"
    assert not response.headers.get_list("set-cookie")


def test_a_redirected_start_at_the_public_url_carries_on(client: TestClient) -> None:
    response = client.get("/oidc/start?h=1", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].startswith(DISCOVERY["authorization_endpoint"])


def test_start_with_the_provider_down_says_single_sign_on_is_unavailable(
    client: TestClient, fake: FakeProvider
) -> None:
    fake.down = True

    response = client.get("/oidc/start", follow_redirects=False)

    assert response.status_code == 503
    assert "unavailable" in response.text
    assert response.headers["cache-control"] == "no-store"
    assert not response.headers.get_list("set-cookie")


def test_start_answers_404_when_single_sign_on_is_off(tmp_path: Path, fake: FakeProvider, now: Now) -> None:
    app = _app(tmp_path, fake, now, password=PASSWORD, oidc=None)
    with TestClient(app, base_url=BASE) as c:
        assert c.get("/oidc/start", follow_redirects=False).status_code == 404
        assert c.get("/oidc/callback", follow_redirects=False).status_code == 404


def test_the_provider_name_does_not_change_the_flow(tmp_path: Path, fake: FakeProvider, now: Now) -> None:
    app = _app(tmp_path, fake, now, oidc=replace(SETTINGS, provider_name="Authentik"))
    with TestClient(app, base_url=BASE) as c:
        assert c.get("/oidc/start", follow_redirects=False).status_code == 303


def test_start_is_fetched_from_the_issuer(client: TestClient, fake: FakeProvider) -> None:
    client.get("/oidc/start", follow_redirects=False)

    assert {r.url.host for r in fake.requests} == {urllib.parse.urlsplit(ISSUER).hostname}
