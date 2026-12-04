"""`likearr.web.oidc` against a fake provider served by `httpx.MockTransport`."""

from __future__ import annotations

import copy
import logging
import threading
from typing import Any

import httpx
import pytest
from joserfc.jwk import ECKey, OctKey, RSAKey

from likearr.config import OidcSettings
from likearr.web.oidc import (
    DISCOVERY_TTL_S,
    FAILURE_RETRY_S,
    JWKS_REFETCH_COOLDOWN_S,
    JWKS_TTL_S,
    OidcProvider,
    ProviderUnavailable,
    build_key_set,
    discovery_url,
    parse_discovery,
)

ISSUER = "https://auth.example.com/application/o/likearr/"
CLIENT_ID = "likearr-client"
CLIENT_SECRET = "client-secret-SENTINEL"

DISCOVERY_PATH = "/application/o/likearr/.well-known/openid-configuration"
JWKS_PATH = "/application/o/likearr/jwks/"
TOKEN_PATH = "/application/o/token/"

SETTINGS = OidcSettings(
    issuer=ISSUER, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, allowed_groups=("likearr-admins",)
)

DISCOVERY: dict[str, Any] = {
    "issuer": ISSUER,
    "authorization_endpoint": "https://auth.example.com/application/o/authorize/",
    "token_endpoint": f"https://auth.example.com{TOKEN_PATH}",
    "userinfo_endpoint": "https://auth.example.com/application/o/userinfo/",
    "jwks_uri": f"https://auth.example.com{JWKS_PATH}",
    "response_types_supported": ["code", "id_token", "id_token token"],
    "code_challenge_methods_supported": ["plain", "S256"],
    "id_token_signing_alg_values_supported": ["RS256", "HS256"],
    "scopes_supported": ["openid", "profile"],
}


RSA_KEY = RSAKey.generate_key(2048, parameters={"kid": "rsa-1"})
RSA_KEY_2 = RSAKey.generate_key(2048, parameters={"kid": "rsa-2"})
EC_KEY = ECKey.generate_key("P-256", parameters={"kid": "ec-1"})


def public(key: RSAKey | ECKey, **extra: Any) -> dict[str, Any]:
    return {**key.as_dict(private=False), **extra}


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class FakeProvider:
    """An OpenID provider: discovery, JWKS and token endpoints, and a count of every request."""

    def __init__(self) -> None:
        self.discovery: dict[str, Any] = copy.deepcopy(DISCOVERY)
        self.jwks: dict[str, Any] = {"keys": [public(RSA_KEY)]}
        self.token_status = 200
        self.token_body: Any = {}
        self.token_headers: dict[str, str] = {}
        self.down = False
        self.requests: list[httpx.Request] = []
        self.gate: threading.Event | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.gate is not None:
            assert self.gate.wait(5), "the test never opened the gate"
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        path = request.url.path
        if path == DISCOVERY_PATH:
            return httpx.Response(200, json=self.discovery)
        if path == JWKS_PATH:
            return httpx.Response(200, json=self.jwks)
        if path == TOKEN_PATH and request.method == "POST":
            return httpx.Response(self.token_status, json=self.token_body, headers=self.token_headers)
        return httpx.Response(404)

    def count(self, path: str) -> int:
        return sum(1 for r in self.requests if r.url.path == path)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def provider(fake: FakeProvider, clock: Clock) -> OidcProvider:
    return OidcProvider(SETTINGS, transport=fake.transport, clock=clock)


# ---------------------------------------------------------------- discovery


def test_the_discovery_url_keeps_one_slash() -> None:
    assert discovery_url(ISSUER) == f"https://auth.example.com{DISCOVERY_PATH}"
    assert discovery_url("https://auth.example.com") == "https://auth.example.com/.well-known/openid-configuration"


def test_a_good_discovery_document_parses() -> None:
    metadata = parse_discovery(DISCOVERY, ISSUER)

    assert metadata.issuer == ISSUER
    assert metadata.authorization_endpoint == DISCOVERY["authorization_endpoint"]
    assert metadata.token_endpoint == DISCOVERY["token_endpoint"]
    assert metadata.jwks_uri == DISCOVERY["jwks_uri"]
    assert metadata.signing_algorithms == ("RS256",)
    assert metadata.iss_parameter_supported is False


def test_the_iss_parameter_flag_is_read() -> None:
    document = {**DISCOVERY, "authorization_response_iss_parameter_supported": True}

    assert parse_discovery(document, ISSUER).iss_parameter_supported is True


def _unusable(document: object, issuer: str = ISSUER) -> str:
    with pytest.raises(ProviderUnavailable) as caught:
        parse_discovery(document, issuer)
    assert caught.value.check == "discovery"
    return str(caught.value)


@pytest.mark.parametrize(
    "issuer",
    [
        "https://auth.example.com/application/o/likearr",  # the trailing slash differs
        "https://auth.example.com/application/o/other/",
        "https://AUTH.example.com/application/o/likearr/",
    ],
)
def test_an_issuer_mismatch_is_refused(issuer: str) -> None:
    message = _unusable({**DISCOVERY, "issuer": issuer})

    assert "LIKEARR_OIDC_ISSUER" in message
    assert issuer not in message


def test_a_document_without_s256_is_refused() -> None:
    assert "S256" in _unusable({**DISCOVERY, "code_challenge_methods_supported": ["plain"]})
    assert "S256" in _unusable({k: v for k, v in DISCOVERY.items() if k != "code_challenge_methods_supported"})


def test_a_document_without_the_code_flow_is_refused() -> None:
    assert "authorization code" in _unusable({**DISCOVERY, "response_types_supported": ["id_token"]})
    assert "authorization code" in _unusable({**DISCOVERY, "response_types_supported": "code"})


@pytest.mark.parametrize("algorithms", [["HS256"], ["none"], [], "RS256", ["RS512"]])
def test_a_document_without_an_accepted_algorithm_is_refused(algorithms: object) -> None:
    message = _unusable({**DISCOVERY, "id_token_signing_alg_values_supported": algorithms})

    assert "signing key" in message


@pytest.mark.parametrize("name", ["token_endpoint", "jwks_uri"])
def test_a_cross_origin_token_endpoint_or_jwks_uri_is_refused(name: str) -> None:
    for elsewhere in (
        "https://evil.example.net/token/",
        "https://auth.example.com:8443/token/",
        "https://other.auth.example.com/token/",
    ):
        assert "another origin" in _unusable({**DISCOVERY, name: elsewhere})


def test_the_authorization_endpoint_may_be_on_another_origin() -> None:
    document = {**DISCOVERY, "authorization_endpoint": "https://login.example.com/authorize"}

    assert parse_discovery(document, ISSUER).authorization_endpoint == "https://login.example.com/authorize"


@pytest.mark.parametrize("name", ["authorization_endpoint", "token_endpoint", "jwks_uri", "userinfo_endpoint"])
def test_every_endpoint_must_be_https(name: str) -> None:
    url = DISCOVERY[name].replace("https://", "http://")

    assert name in _unusable({**DISCOVERY, name: url})


@pytest.mark.parametrize("name", ["authorization_endpoint", "token_endpoint", "jwks_uri"])
def test_a_missing_endpoint_is_refused(name: str) -> None:
    assert name in _unusable({k: v for k, v in DISCOVERY.items() if k != name})


@pytest.mark.parametrize("document", [[], "x", None, 3])
def test_a_document_that_is_not_an_object_is_refused(document: object) -> None:
    _unusable(document)


def test_the_provider_fetches_discovery_once_and_caches_it_for_an_hour(
    provider: OidcProvider, fake: FakeProvider, clock: Clock
) -> None:
    assert provider.available() is None

    first = provider.metadata()
    clock.t += DISCOVERY_TTL_S - 1
    assert provider.metadata() is first
    assert fake.count(DISCOVERY_PATH) == 1
    assert provider.available() is True

    clock.t += 1
    provider.metadata()
    assert fake.count(DISCOVERY_PATH) == 2


def test_discovery_is_fetched_on_the_issuers_origin_without_following_redirects(fake: FakeProvider) -> None:
    def redirect(request: httpx.Request) -> httpx.Response:
        fake.requests.append(request)
        return httpx.Response(302, headers={"location": f"https://auth.example.com{DISCOVERY_PATH}x"})

    provider = OidcProvider(SETTINGS, transport=httpx.MockTransport(redirect))

    with pytest.raises(ProviderUnavailable, match="HTTP 302"):
        provider.metadata()
    assert len(fake.requests) == 1


def test_a_provider_that_is_down_is_not_asked_again_for_a_minute(
    provider: OidcProvider, fake: FakeProvider, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    fake.down = True

    with (
        caplog.at_level(logging.WARNING, logger="likearr.web.oidc"),
        pytest.raises(ProviderUnavailable, match="could not reach the provider"),
    ):
        provider.metadata()
    assert "single sign-on is unavailable" in caplog.text
    assert provider.available() is False

    clock.t += FAILURE_RETRY_S - 1
    with pytest.raises(ProviderUnavailable):
        provider.metadata()
    assert fake.count(DISCOVERY_PATH) == 1

    fake.down = False
    clock.t += 1
    provider.metadata()
    assert fake.count(DISCOVERY_PATH) == 2
    assert provider.available() is True


def test_an_invalid_document_is_negatively_cached_too(provider: OidcProvider, fake: FakeProvider, clock: Clock) -> None:
    fake.discovery["issuer"] = "https://auth.example.com/"

    for _ in range(3):
        with pytest.raises(ProviderUnavailable, match="different issuer"):
            provider.metadata()
    assert fake.count(DISCOVERY_PATH) == 1


def test_a_failed_refresh_keeps_the_last_good_document(
    provider: OidcProvider, fake: FakeProvider, clock: Clock
) -> None:
    first = provider.metadata()
    fake.down = True
    clock.t += DISCOVERY_TTL_S

    assert provider.metadata() is first
    clock.t += 1
    assert provider.metadata() is first
    assert fake.count(DISCOVERY_PATH) == 2


def test_a_refresh_is_single_flight(provider: OidcProvider, fake: FakeProvider) -> None:
    fake.gate = threading.Event()
    results: list[object] = []
    threads = [threading.Thread(target=lambda: results.append(provider.metadata())) for _ in range(4)]
    for thread in threads:
        thread.start()
    fake.gate.set()
    for thread in threads:
        thread.join(5)

    assert len(results) == 4
    assert fake.count(DISCOVERY_PATH) == 1


def test_warm_up_fetches_and_never_raises(provider: OidcProvider, fake: FakeProvider) -> None:
    fake.down = True
    provider.warm_up()
    assert provider.available() is False

    fresh = OidcProvider(SETTINGS, transport=FakeProvider().transport)
    fresh.warm_up()
    assert fresh.available() is True


# ---------------------------------------------------------------- warm-up at start


def _app(tmp_path: Any, fake: FakeProvider, **settings: Any) -> Any:
    from likearr.web.app import WebSettings, create_app
    from tests.web.app_support import CONFIG

    path = tmp_path / "config.toml"
    path.write_text(CONFIG.replace("[ui]\n", '[ui]\npublic_url = "https://likearr.example.org"\n'))
    return create_app(
        WebSettings(config_path=path, password=None, oidc=SETTINGS, oidc_transport=fake.transport, **settings)
    )


def _web(app: Any) -> Any:
    while not hasattr(app, "state"):
        app = app.app
    return app.state.web


def test_start_warms_the_provider_up_in_the_background(tmp_path: Any, fake: FakeProvider) -> None:
    from starlette.testclient import TestClient

    app = _app(tmp_path, fake, auto_oidc_warm_up=True)
    provider = _web(app).oidc
    done = threading.Event()
    real_warm_up = provider.warm_up

    def warm_up() -> None:
        real_warm_up()
        done.set()

    provider.warm_up = warm_up
    with TestClient(app):
        assert done.wait(5)

    assert fake.count(DISCOVERY_PATH) == 1
    assert fake.count(JWKS_PATH) == 1
    assert provider.available() is True


def test_a_provider_that_is_down_at_start_does_not_stop_the_app(tmp_path: Any, fake: FakeProvider) -> None:
    from starlette.testclient import TestClient

    fake.down = True
    app = _app(tmp_path, fake, auto_oidc_warm_up=True)
    with TestClient(app, base_url="http://likearr.example.org") as client:
        assert client.get("/healthz").status_code == 200


def test_tests_do_not_warm_up_unless_asked(tmp_path: Any, fake: FakeProvider) -> None:
    from starlette.testclient import TestClient

    app = _app(tmp_path, fake)
    with TestClient(app):
        pass

    assert fake.requests == []
    assert _web(app).oidc.available() is None


def test_without_single_sign_on_there_is_no_provider(tmp_path: Any) -> None:
    from likearr.web.app import WebSettings, create_app
    from tests.web.app_support import CONFIG, PASSWORD

    path = tmp_path / "config.toml"
    path.write_text(CONFIG)

    assert _web(create_app(WebSettings(config_path=path, password=PASSWORD, auto_oidc_warm_up=True))).oidc is None


# ---------------------------------------------------------------- JWKS


def _kids(keys: Any) -> list[str | None]:
    return [k.kid for k in keys]


def test_the_key_set_keeps_signing_keys_only() -> None:
    keys = build_key_set(
        {
            "keys": [
                public(RSA_KEY),
                public(EC_KEY, use="sig"),
                public(RSA_KEY_2, use="enc"),
                OctKey.generate_key(256, parameters={"kid": "oct-1"}).as_dict(private=True),
                {"kty": "XYZ", "kid": "odd"},
                {"kty": "RSA", "kid": "broken", "n": "x"},
                "not a key",
            ]
        }
    )

    assert _kids(keys) == ["rsa-1", "ec-1"]


def test_private_members_of_a_published_key_are_dropped() -> None:
    (key,) = build_key_set({"keys": [RSA_KEY.as_dict(private=True)]})

    assert key.is_private is False


@pytest.mark.parametrize("document", [[], {"keys": "x"}, {}, None])
def test_something_that_is_not_a_jwks_is_unavailable(document: object) -> None:
    with pytest.raises(ProviderUnavailable) as caught:
        build_key_set(document)
    assert caught.value.check == "jwks"


def test_keys_are_cached_for_ten_minutes(provider: OidcProvider, fake: FakeProvider, clock: Clock) -> None:
    first = provider.keys()
    clock.t += JWKS_TTL_S - 1
    assert provider.keys() is first
    assert fake.count(JWKS_PATH) == 1

    clock.t += 1
    provider.keys()
    assert fake.count(JWKS_PATH) == 2


def test_an_unknown_kid_refetches_once_with_a_cooldown(
    provider: OidcProvider, fake: FakeProvider, clock: Clock
) -> None:
    provider.keys()
    clock.t += JWKS_REFETCH_COOLDOWN_S
    fake.jwks = {"keys": [public(RSA_KEY_2)]}

    assert _kids(provider.keys(unknown_kid=True)) == ["rsa-2"]
    assert fake.count(JWKS_PATH) == 2

    clock.t += JWKS_REFETCH_COOLDOWN_S - 1
    provider.keys(unknown_kid=True)
    assert fake.count(JWKS_PATH) == 2

    clock.t += 1
    provider.keys(unknown_kid=True)
    assert fake.count(JWKS_PATH) == 3


def test_a_failed_key_refetch_keeps_the_last_good_set(provider: OidcProvider, fake: FakeProvider, clock: Clock) -> None:
    first = provider.keys()
    fake.down = True
    clock.t += JWKS_TTL_S

    assert provider.keys() is first
    clock.t += JWKS_REFETCH_COOLDOWN_S
    assert provider.keys(unknown_kid=True) is first


def test_keys_that_cannot_be_fetched_are_unavailable_and_not_asked_for_again_at_once(
    provider: OidcProvider, fake: FakeProvider, clock: Clock
) -> None:
    provider.metadata()
    fake.jwks = {"keys": "nope"}

    for _ in range(3):
        with pytest.raises(ProviderUnavailable, match="signing keys"):
            provider.keys()
    assert fake.count(JWKS_PATH) == 1

    clock.t += FAILURE_RETRY_S
    fake.jwks = {"keys": [public(RSA_KEY)]}
    assert _kids(provider.keys()) == ["rsa-1"]
