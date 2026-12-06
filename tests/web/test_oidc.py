"""`likearr.web.oidc` against a fake provider served by `httpx.MockTransport`."""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import logging
import threading
import urllib.parse
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from joserfc import jws, jwt
from joserfc.jwk import ECKey, OctKey, OKPKey, RSAKey
from joserfc.jws import JWSRegistry

from likearr.config import OidcSettings
from likearr.web.oidc import (
    DISCOVERY_TTL_S,
    FAILURE_RETRY_S,
    JWKS_REFETCH_COOLDOWN_S,
    JWKS_TTL_S,
    OidcError,
    OidcProvider,
    ProviderUnavailable,
    UnknownKeyId,
    authorize_url,
    build_key_set,
    discovery_url,
    exchange,
    parse_discovery,
    validate_id_token,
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
        self.jwks_status = 200
        self.token_status = 200
        self.token_body: Any = {}
        self.token_headers: dict[str, str] = {}
        self.down = False
        self.requests: list[httpx.Request] = []
        self.gate: threading.Event | None = None
        self.entered = threading.Event()

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.entered.set()
        if self.gate is not None:
            assert self.gate.wait(5), "the test never opened the gate"
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        path = request.url.path
        if path == DISCOVERY_PATH:
            return httpx.Response(200, json=self.discovery)
        if path == JWKS_PATH:
            return httpx.Response(self.jwks_status, json=self.jwks)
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


def test_unavailable_lasts_only_as_long_as_the_retry_window(
    provider: OidcProvider, fake: FakeProvider, clock: Clock
) -> None:
    fake.down = True
    with pytest.raises(ProviderUnavailable):
        provider.metadata()

    clock.t += FAILURE_RETRY_S - 1
    assert provider.available() is False
    clock.t += 1
    assert provider.available() is None
    assert fake.count(DISCOVERY_PATH) == 1


def test_an_invalid_document_is_negatively_cached_too(provider: OidcProvider, fake: FakeProvider, clock: Clock) -> None:
    fake.discovery["issuer"] = "https://auth.example.com/"

    for _ in range(3):
        with pytest.raises(ProviderUnavailable, match="different issuer"):
            provider.metadata()
    assert fake.count(DISCOVERY_PATH) == 1


def test_an_endpoint_host_that_does_not_encode_is_negatively_cached(provider: OidcProvider, fake: FakeProvider) -> None:
    fake.discovery["userinfo_endpoint"] = "https://xn--a.example.com/x"

    for _ in range(2):
        with pytest.raises(ProviderUnavailable):
            provider.metadata()
    assert fake.count(DISCOVERY_PATH) == 1
    assert provider.available() is False


def test_an_unexpected_error_while_parsing_discovery_is_unavailable(
    provider: OidcProvider, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(document: object, issuer: str) -> Any:
        raise RuntimeError("SENTINEL-detail")

    monkeypatch.setattr("likearr.web.oidc.parse_discovery", boom)

    with caplog.at_level(logging.WARNING, logger="likearr.web.oidc"):
        for _ in range(2):
            with pytest.raises(ProviderUnavailable) as caught:
                provider.metadata()
            assert caught.value.check == "discovery"
    assert fake.count(DISCOVERY_PATH) == 1
    assert "RuntimeError" in caplog.text
    assert "SENTINEL-detail" not in caplog.text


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


def _returns_at_once(call: Callable[[], object]) -> object:
    """`call`'s answer, which must come back within a second."""
    results: list[object] = []
    thread = threading.Thread(target=lambda: results.append(call()))
    thread.start()
    thread.join(1)
    assert results, "the call waited on the refresh in progress"
    return results[0]


def _refreshing(fake: FakeProvider, call: Callable[[], object]) -> threading.Thread:
    """`call` started on a thread and held inside its fetch until `fake.gate` opens."""
    fake.gate = threading.Event()
    fake.entered.clear()
    thread = threading.Thread(target=call)
    thread.start()
    assert fake.entered.wait(5)
    return thread


def test_a_held_document_is_returned_while_another_thread_refreshes_it(
    provider: OidcProvider, fake: FakeProvider, clock: Clock
) -> None:
    first = provider.metadata()
    clock.t += DISCOVERY_TTL_S
    refresher = _refreshing(fake, provider.metadata)

    assert _returns_at_once(provider.metadata) is first

    assert fake.gate is not None
    fake.gate.set()
    refresher.join(5)
    assert fake.count(DISCOVERY_PATH) == 2


def test_held_keys_are_returned_while_another_thread_refreshes_them(
    provider: OidcProvider, fake: FakeProvider, clock: Clock
) -> None:
    first = provider.keys()
    clock.t += JWKS_TTL_S
    refresher = _refreshing(fake, provider.keys)

    assert _returns_at_once(provider.keys) is first

    assert fake.gate is not None
    fake.gate.set()
    refresher.join(5)
    assert fake.count(JWKS_PATH) == 2


def test_warm_up_fetches_and_never_raises(provider: OidcProvider, fake: FakeProvider) -> None:
    fake.down = True
    provider.warm_up()
    assert provider.available() is False

    fresh = OidcProvider(SETTINGS, transport=FakeProvider().transport)
    fresh.warm_up()
    assert fresh.available() is True


def test_warm_up_survives_an_unexpected_error(
    provider: OidcProvider, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(*, unknown_kid: bool = False) -> Any:
        raise RuntimeError("SENTINEL-detail")

    monkeypatch.setattr(provider, "keys", boom)

    with caplog.at_level(logging.WARNING, logger="likearr.web.oidc"):
        provider.warm_up()
    assert "RuntimeError" in caplog.text
    assert "SENTINEL-detail" not in caplog.text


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


def test_a_key_on_an_unsupported_curve_is_skipped() -> None:
    keys = build_key_set(
        {"keys": [public(RSA_KEY), {"kty": "EC", "crv": "BP-256", "x": "AAAA", "y": "AAAA", "kid": "bp-1"}]}
    )

    assert _kids(keys) == ["rsa-1"]


def test_a_key_type_that_is_not_a_string_is_skipped() -> None:
    assert _kids(build_key_set({"keys": [{"kty": ["RSA"]}, public(RSA_KEY)]})) == ["rsa-1"]


def test_an_unexpected_error_while_parsing_keys_is_unavailable(
    provider: OidcProvider, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider.metadata()

    def boom(document: object) -> Any:
        raise RuntimeError("SENTINEL-detail")

    monkeypatch.setattr("likearr.web.oidc.build_key_set", boom)

    for _ in range(2):
        with pytest.raises(ProviderUnavailable) as caught:
            provider.keys()
        assert caught.value.check == "jwks"
    assert fake.count(JWKS_PATH) == 1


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


def test_an_empty_key_set_keeps_the_held_keys(provider: OidcProvider, fake: FakeProvider, clock: Clock) -> None:
    first = provider.keys()
    clock.t += JWKS_TTL_S
    fake.jwks = {"keys": []}

    assert provider.keys() is first
    assert provider.keys() is first
    assert fake.count(JWKS_PATH) == 2


def test_an_empty_key_set_is_unavailable_and_negatively_cached(
    provider: OidcProvider, fake: FakeProvider, clock: Clock
) -> None:
    fake.jwks = {"keys": [{"kty": "oct", "k": "AAAA"}]}

    for _ in range(2):
        with pytest.raises(ProviderUnavailable) as caught:
            provider.keys()
        assert caught.value.check == "jwks"
    assert fake.count(JWKS_PATH) == 1


def test_stale_keys_are_not_refetched_inside_the_retry_window(
    provider: OidcProvider, fake: FakeProvider, clock: Clock
) -> None:
    first = provider.keys()
    clock.t += JWKS_TTL_S
    fake.jwks_status = 500

    for _ in range(3):
        assert provider.keys() is first
        clock.t += 10
    assert fake.count(JWKS_PATH) == 2

    clock.t += FAILURE_RETRY_S
    provider.keys()
    assert fake.count(JWKS_PATH) == 3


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


# ---------------------------------------------------------------- ID token

NOW = 1_800_000_000
NONCE = "nonce-SENTINEL"
METADATA = parse_discovery({**DISCOVERY, "id_token_signing_alg_values_supported": ["RS256", "ES256", "HS256"]}, ISSUER)
DROP = object()


def _claims(**changes: object) -> dict[str, Any]:
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "sub": "subject-1",
        "exp": NOW + 300,
        "iat": NOW,
        "nonce": NONCE,
        "preferred_username": "listener",
        "groups": ["likearr-admins"],
    }
    for name, value in changes.items():
        if value is DROP:
            claims.pop(name, None)
        else:
            claims[name] = value
    return claims


def _sign(claims: dict[str, Any], key: RSAKey | ECKey = RSA_KEY, alg: str = "RS256", kid: object = None) -> str:
    header: dict[str, Any] = {"alg": alg, "kid": key.kid if kid is None else kid}
    if kid is DROP:
        del header["kid"]
    return jwt.encode(header, claims, key, algorithms=[alg])


def _b64(data: bytes) -> bytes:
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def _forge(header: dict[str, Any], claims: dict[str, Any], key: bytes | None) -> str:
    """A token signed by hand: with HMAC-SHA256 under `key`, or with no signature at all."""
    signing_input = _b64(json.dumps(header).encode()) + b"." + _b64(json.dumps(claims).encode())
    signature = b"" if key is None else _b64(hmac.new(key, signing_input, hashlib.sha256).digest())
    return (signing_input + b"." + signature).decode()


def _validate(token: str, *, keys: Any = None, metadata: Any = METADATA, nonce: str = NONCE, now: int = NOW) -> Any:
    keys = build_key_set({"keys": [public(RSA_KEY), public(EC_KEY)]}) if keys is None else keys
    return validate_id_token(token, metadata=metadata, keys=keys, client_id=CLIENT_ID, nonce=nonce, now=now)


def _refused(token: str, check: str, **kwargs: Any) -> str:
    with pytest.raises(OidcError) as caught:
        _validate(token, **kwargs)
    assert caught.value.check == check, str(caught.value)
    message = str(caught.value)
    assert NONCE not in message
    assert token not in message
    assert "\n" not in message
    return message


@pytest.mark.filterwarnings("ignore:EdDSA is deprecated")
@pytest.mark.parametrize("alg", ["EdDSA", "Ed25519"])
def test_an_ed25519_token_is_accepted(alg: str) -> None:
    key = OKPKey.generate_key("Ed25519", parameters={"kid": "okp-1"})
    metadata = parse_discovery({**DISCOVERY, "id_token_signing_alg_values_supported": [alg]}, ISSUER)
    keys = build_key_set({"keys": [key.as_dict(private=False)]})
    token = jwt.encode({"alg": alg, "kid": "okp-1"}, _claims(), key, algorithms=[alg])

    assert _validate(token, keys=keys, metadata=metadata)["sub"] == "subject-1"


@pytest.mark.parametrize(("key", "alg"), [(RSA_KEY, "RS256"), (EC_KEY, "ES256")])
def test_a_good_token_is_accepted(key: RSAKey | ECKey, alg: str) -> None:
    claims = _validate(_sign(_claims(), key, alg))

    assert claims["sub"] == "subject-1"
    assert claims["iss"] == ISSUER


def test_an_audience_list_of_only_this_client_is_accepted() -> None:
    assert _validate(_sign(_claims(aud=[CLIENT_ID])))["sub"] == "subject-1"


def test_an_azp_of_this_client_is_accepted() -> None:
    assert _validate(_sign(_claims(azp=CLIENT_ID)))["sub"] == "subject-1"


@pytest.mark.parametrize(
    "iss",
    [
        "https://auth.example.com/application/o/likearr",  # a trailing-slash difference
        "https://auth.example.com/application/o/other/",
        "https://auth.example.com/application/o/likearr//",
    ],
)
def test_a_wrong_issuer_is_refused(iss: str) -> None:
    assert "LIKEARR_OIDC_ISSUER" in _refused(_sign(_claims(iss=iss)), "iss")


@pytest.mark.parametrize("aud", ["other-client", [CLIENT_ID, "other"], ["other"], [], [CLIENT_ID, 3]])
def test_a_wrong_audience_is_refused(aud: object) -> None:
    _refused(_sign(_claims(aud=aud)), "aud")


def test_an_azp_mismatch_is_refused() -> None:
    _refused(_sign(_claims(azp="other-client")), "azp")


@pytest.mark.parametrize("claim", ["exp", "iat", "nonce", "sub", "iss", "aud"])
def test_a_missing_claim_is_refused(claim: str) -> None:
    assert claim in _refused(_sign(_claims(**{claim: DROP})), "claims")


def test_an_expired_token_is_refused() -> None:
    _refused(_sign(_claims(exp=NOW - 61)), "exp")


def test_expiry_has_a_minute_of_leeway() -> None:
    assert _validate(_sign(_claims(exp=NOW - 59)))["sub"] == "subject-1"


def test_a_token_issued_in_the_future_beyond_the_leeway_names_the_clock() -> None:
    assert "clock" in _refused(_sign(_claims(iat=NOW + 61)), "iat")
    assert _validate(_sign(_claims(iat=NOW + 59)))["sub"] == "subject-1"


def test_a_token_not_valid_yet_is_refused() -> None:
    assert "clock" in _refused(_sign(_claims(nbf=NOW + 61)), "nbf")
    assert _validate(_sign(_claims(nbf=NOW + 59)))["sub"] == "subject-1"


@pytest.mark.parametrize("value", [True, "1800000000", float("nan")])
def test_a_time_claim_that_is_not_a_number_is_refused(value: object) -> None:
    with pytest.raises(OidcError):
        _validate(_sign(_claims(exp=value)))


def test_a_wrong_nonce_is_refused() -> None:
    _refused(_sign(_claims(nonce="another-nonce")), "nonce")
    _refused(_sign(_claims(nonce=["x"])), "nonce")


def test_alg_none_is_refused() -> None:
    token = _forge({"alg": "none", "kid": "rsa-1"}, _claims(), None)

    assert "signing key" in _refused(token, "algorithm")


def test_hs256_signed_with_the_client_secret_is_refused() -> None:
    """What a provider with no signing key selected sends."""
    token = _forge({"alg": "HS256"}, _claims(), CLIENT_SECRET.encode())

    assert "select a signing key in your provider" in _refused(token, "algorithm")


def test_rs256_to_hs256_key_confusion_is_refused() -> None:
    """HMAC under the provider's public key, which an attacker can read from the JWKS."""
    pem = RSA_KEY.as_pem(private=False)
    token = _forge({"alg": "HS256", "kid": "rsa-1"}, _claims(), pem)

    _refused(token, "algorithm")


def test_an_oct_key_in_the_jwks_cannot_sign_a_token() -> None:
    oct_key = OctKey.generate_key(256, parameters={"kid": "oct-1"})
    keys = build_key_set({"keys": [public(RSA_KEY), oct_key.as_dict(private=True)]})
    token = _forge({"alg": "HS256", "kid": "oct-1"}, _claims(), oct_key.raw_value)

    _refused(token, "algorithm", keys=keys)


def test_an_algorithm_the_provider_does_not_advertise_is_refused() -> None:
    metadata = parse_discovery({**DISCOVERY, "id_token_signing_alg_values_supported": ["ES256"]}, ISSUER)

    _refused(_sign(_claims()), "algorithm", metadata=metadata)


def test_a_token_whose_key_type_does_not_fit_its_algorithm_is_refused() -> None:
    token = _sign(_claims(), RSA_KEY, "RS256", kid="ec-1")

    _refused(token, "signature")


def test_a_bad_signature_is_refused() -> None:
    token = _sign(_claims(), RSA_KEY_2, "RS256", kid="rsa-1")

    _refused(token, "signature")


def test_no_kid_with_one_key_is_accepted() -> None:
    keys = build_key_set({"keys": [public(RSA_KEY)]})

    assert _validate(_sign(_claims(), kid=DROP), keys=keys)["sub"] == "subject-1"


def test_no_kid_with_two_keys_is_refused() -> None:
    keys = build_key_set({"keys": [public(RSA_KEY), public(RSA_KEY_2)]})

    _refused(_sign(_claims(), kid=DROP), "key", keys=keys)


def test_no_usable_key_names_the_provider_setting() -> None:
    assert "signing key" in _refused(_sign(_claims()), "key", keys=())


def test_an_unknown_kid_is_its_own_error() -> None:
    with pytest.raises(UnknownKeyId):
        _validate(_sign(_claims(), RSA_KEY_2))


def test_a_key_pinned_to_another_algorithm_is_refused() -> None:
    keys = build_key_set({"keys": [public(RSA_KEY, alg="PS256")]})

    _refused(_sign(_claims()), "key", keys=keys)


@pytest.mark.parametrize("token", ["", "abc", "a.b.c", "a.b", "e30.e30.e30"])
def test_a_malformed_token_is_refused(token: str) -> None:
    with pytest.raises(OidcError):
        _validate(token)


def test_a_payload_that_is_not_an_object_is_refused() -> None:
    token = jws.serialize_compact({"alg": "RS256", "kid": "rsa-1"}, b"[1, 2]", RSA_KEY, algorithms=["RS256"])

    _refused(token, "id_token")


def _sign_with_header(header: dict[str, Any], claims: dict[str, Any]) -> str:
    """An RS256 token signed with `RSA_KEY` under exactly `header`, whatever it holds."""
    signing_input = _b64(json.dumps(header).encode()) + b"." + _b64(json.dumps(claims).encode())
    signature = JWSRegistry.algorithms["RS256"].sign(signing_input, RSA_KEY)
    return (signing_input + b"." + _b64(signature)).decode()


def test_a_header_with_an_unregistered_parameter_is_accepted() -> None:
    token = _sign_with_header({"alg": "RS256", "kid": "rsa-1", "typ": "JWT", "ver": "1.0"}, _claims())

    assert _validate(token)["sub"] == "subject-1"


def test_a_header_with_a_certificate_chain_is_accepted() -> None:
    x5c = [base64.b64encode(bytes(1500)).decode()]
    token = _sign_with_header({"alg": "RS256", "kid": "rsa-1", "x5c": x5c}, _claims())

    assert _validate(token)["sub"] == "subject-1"


def test_a_critical_header_parameter_likearr_does_not_know_is_refused() -> None:
    token = _sign_with_header({"alg": "RS256", "kid": "rsa-1", "crit": ["ext"], "ext": 1}, _claims())

    _refused(token, "signature")


# ---------------------------------------------------------------- the provider, end to end


def test_the_provider_validates_against_its_fetched_keys(provider: OidcProvider) -> None:
    claims = provider.validate_id_token(_sign(_claims()), nonce=NONCE, now=NOW)

    assert claims["sub"] == "subject-1"


def test_an_unknown_kid_then_rotation(provider: OidcProvider, fake: FakeProvider, clock: Clock) -> None:
    provider.keys()
    clock.t += JWKS_REFETCH_COOLDOWN_S
    rotated = _sign(_claims(), RSA_KEY_2)

    with pytest.raises(UnknownKeyId):
        provider.validate_id_token(rotated, nonce=NONCE, now=NOW)
    assert fake.count(JWKS_PATH) == 2

    fake.jwks = {"keys": [public(RSA_KEY), public(RSA_KEY_2)]}
    with pytest.raises(UnknownKeyId):  # inside the cooldown: no third fetch yet
        provider.validate_id_token(rotated, nonce=NONCE, now=NOW)
    assert fake.count(JWKS_PATH) == 2

    clock.t += JWKS_REFETCH_COOLDOWN_S
    assert provider.validate_id_token(rotated, nonce=NONCE, now=NOW)["sub"] == "subject-1"
    assert fake.count(JWKS_PATH) == 3
    assert provider.validate_id_token(_sign(_claims()), nonce=NONCE, now=NOW)["sub"] == "subject-1"
    assert fake.count(JWKS_PATH) == 3


def test_a_provider_that_is_down_cannot_validate(provider: OidcProvider, fake: FakeProvider) -> None:
    fake.down = True

    with pytest.raises(ProviderUnavailable):
        provider.validate_id_token(_sign(_claims()), nonce=NONCE, now=NOW)


# ---------------------------------------------------------------- authorize and exchange

REDIRECT_URI = "https://likearr.example.org/oidc/callback"
VERIFIER = "v" * 64


def test_the_authorize_url_carries_every_parameter_and_s256() -> None:
    url = authorize_url(
        METADATA, client_id=CLIENT_ID, redirect_uri=REDIRECT_URI, state="state-1", nonce=NONCE, code_verifier=VERIFIER
    )

    parts = urllib.parse.urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == DISCOVERY["authorization_endpoint"]
    query = urllib.parse.parse_qs(parts.query, strict_parsing=True)
    expected_challenge = _b64(hashlib.sha256(VERIFIER.encode()).digest()).decode()
    assert query == {
        "response_type": ["code"],
        "client_id": [CLIENT_ID],
        "redirect_uri": [REDIRECT_URI],
        "scope": ["openid profile"],
        "state": ["state-1"],
        "nonce": [NONCE],
        "code_challenge": [expected_challenge],
        "code_challenge_method": ["S256"],
    }
    assert VERIFIER not in url


@pytest.mark.parametrize(
    ("scopes", "groups", "expected"),
    [
        (["openid", "profile", "groups"], True, "openid profile groups"),
        (["openid", "profile"], True, "openid profile"),
        ("groups", True, "openid profile"),
        (["openid", "profile", "groups"], False, "openid profile"),
    ],
)
def test_the_groups_scope_is_asked_for_only_when_wanted_and_offered(
    scopes: object, groups: bool, expected: str
) -> None:
    metadata = parse_discovery({**DISCOVERY, "scopes_supported": scopes}, ISSUER)

    url = authorize_url(
        metadata,
        client_id=CLIENT_ID,
        redirect_uri=REDIRECT_URI,
        state="s",
        nonce="n",
        code_verifier=VERIFIER,
        groups=groups,
    )

    assert urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["scope"] == [expected]


def test_the_authorize_url_keeps_a_query_the_endpoint_already_has() -> None:
    metadata = parse_discovery(
        {**DISCOVERY, "authorization_endpoint": "https://auth.example.com/authorize?tenant=a"}, ISSUER
    )

    url = authorize_url(
        metadata, client_id=CLIENT_ID, redirect_uri=REDIRECT_URI, state="s", nonce="n", code_verifier=VERIFIER
    )

    query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert query["tenant"] == ["a"]
    assert query["response_type"] == ["code"]


def _exchange(fake: FakeProvider, *, settings: OidcSettings = SETTINGS) -> str:
    return exchange(
        METADATA,
        settings,
        code="code-SENTINEL",
        code_verifier=VERIFIER,
        redirect_uri=REDIRECT_URI,
        transport=fake.transport,
    )


def test_the_exchange_posts_the_code_with_basic_client_auth(fake: FakeProvider) -> None:
    fake.token_body = {"access_token": "at", "token_type": "Bearer", "id_token": "the.id.token"}
    settings = OidcSettings(issuer=ISSUER, client_id="client id:1", client_secret="s3cr:t/+=", allowed_groups=None)

    assert _exchange(fake, settings=settings) == "the.id.token"

    (request,) = fake.requests
    assert request.method == "POST"
    assert str(request.url) == DISCOVERY["token_endpoint"]
    basic = base64.b64decode(request.headers["authorization"].removeprefix("Basic ")).decode()
    assert basic == "client+id%3A1:s3cr%3At%2F%2B%3D"
    assert urllib.parse.parse_qs(request.content.decode(), strict_parsing=True) == {
        "grant_type": ["authorization_code"],
        "code": ["code-SENTINEL"],
        "redirect_uri": [REDIRECT_URI],
        "code_verifier": [VERIFIER],
    }


def test_the_exchange_uses_short_timeouts(fake: FakeProvider) -> None:
    fake.token_body = {"id_token": "the.id.token"}

    _exchange(fake)

    timeout = fake.requests[0].extensions["timeout"]
    assert timeout["connect"] == 5.0
    assert timeout["read"] == 10.0


def test_a_redirect_from_the_token_endpoint_is_refused(fake: FakeProvider) -> None:
    fake.token_status = 307
    fake.token_headers = {"location": "https://auth.example.com/elsewhere"}

    with pytest.raises(OidcError) as caught:
        _exchange(fake)

    assert caught.value.check == "token"
    assert "redirect" in str(caught.value)
    assert len(fake.requests) == 1


def test_a_refused_code_names_the_providers_error_code(fake: FakeProvider) -> None:
    fake.token_status = 400
    fake.token_body = {"error": "invalid_grant", "error_description": "code-SENTINEL is bad"}

    with pytest.raises(OidcError) as caught:
        _exchange(fake)

    assert "invalid_grant" in str(caught.value)
    assert "code-SENTINEL" not in str(caught.value)


@pytest.mark.parametrize("error", ["Invalid Grant", "<script>", 3])
def test_an_odd_error_code_is_not_echoed(fake: FakeProvider, error: object) -> None:
    fake.token_status = 400
    fake.token_body = {"error": error}

    with pytest.raises(OidcError) as caught:
        _exchange(fake)

    assert "HTTP 400" in str(caught.value)
    assert str(error) not in str(caught.value)


@pytest.mark.parametrize("body", [{}, {"id_token": ""}, {"id_token": 3}, [], "x"])
def test_a_token_response_without_an_id_token_is_refused(fake: FakeProvider, body: object) -> None:
    fake.token_body = body

    with pytest.raises(OidcError, match="ID token"):
        _exchange(fake)


def test_an_unreachable_token_endpoint_is_refused(fake: FakeProvider) -> None:
    fake.down = True

    with pytest.raises(OidcError, match="could not reach"):
        _exchange(fake)


def test_nothing_secret_is_logged_or_raised(fake: FakeProvider, caplog: pytest.LogCaptureFixture) -> None:
    """The code, verifier, secret and tokens never reach a log line or an error message."""
    fake.token_body = {"id_token": "id-token-SENTINEL", "access_token": "access-SENTINEL"}
    secrets = ("code-SENTINEL", VERIFIER, CLIENT_SECRET, "id-token-SENTINEL", "access-SENTINEL", NONCE)
    messages: list[str] = []
    with caplog.at_level(logging.DEBUG):
        _exchange(fake)
        for status in (400, 500):
            fake.token_status = status
            with pytest.raises(OidcError) as caught:
                _exchange(fake)
            messages.append(str(caught.value))
        for token in (_sign(_claims(nonce="x")), _sign(_claims(exp=NOW - 999)), "id-token-SENTINEL"):
            with pytest.raises(OidcError) as caught:
                _validate(token)
            messages.append(str(caught.value))

    for secret in secrets:
        assert secret not in caplog.text
        assert not any(secret in m for m in messages)


def test_the_provider_exchanges_through_its_transport(provider: OidcProvider, fake: FakeProvider) -> None:
    fake.token_body = {"id_token": "the.id.token"}

    assert provider.exchange(code="c", code_verifier=VERIFIER, redirect_uri=REDIRECT_URI) == "the.id.token"
    assert fake.count(TOKEN_PATH) == 1
