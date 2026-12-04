"""Single sign-on: a small OpenID Connect relying party for `likearr start`.

The provider's discovery document and signing keys are fetched lazily and cached. Every call to the provider is a
blocking request on the issuer's own origin, through a client that follows no redirects and
refuses any other origin, so callers run them in a worker thread (`anyio.to_thread`).

Nothing here logs or renders an authorization code, a PKCE verifier, a token or the client
secret. Errors carry the name of the check that failed and a message that is safe to show.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx
from joserfc import jwk
from joserfc.errors import JoseError
from joserfc.jwk import Key

from likearr.adapters.http import HttpError, build_client
from likearr.config import OIDC_ISSUER_ENV, OidcSettings

__all__ = [
    "DISCOVERY_TTL_S",
    "FAILURE_RETRY_S",
    "JWKS_REFETCH_COOLDOWN_S",
    "JWKS_TTL_S",
    "SIGNING_ALGORITHMS",
    "TIMEOUT",
    "OidcError",
    "OidcProvider",
    "ProviderMetadata",
    "ProviderUnavailable",
    "build_key_set",
    "discovery_url",
    "parse_discovery",
]

log = logging.getLogger(__name__)

TIMEOUT = httpx.Timeout(connect=5.0, read=10.0, write=10.0, pool=5.0)

DISCOVERY_TTL_S = 3600.0
"""How long a discovery document is used before it is fetched again."""

FAILURE_RETRY_S = 60.0
"""After a failed fetch, how long likearr waits before asking the provider again."""

JWKS_TTL_S = 600.0
"""How long the provider's signing keys are used before they are fetched again."""

JWKS_REFETCH_COOLDOWN_S = 30.0
"""A token signed with a key likearr does not hold fetches the keys again, at most this often."""

_KEY_TYPES = frozenset({"RSA", "EC", "OKP"})
_PRIVATE_MEMBERS = frozenset({"d", "p", "q", "dp", "dq", "qi", "oth", "k"})

SIGNING_ALGORITHMS = ("RS256", "PS256", "ES256", "ES384", "EdDSA")
"""The ID token signature algorithms likearr accepts: asymmetric only, never ``none`` or ``HS*``."""


class OidcError(Exception):
    """A single sign-on check failed. `check` names it for the log; the message is safe to show and
    never includes a code, token, secret or any other value the provider sent."""

    def __init__(self, check: str, message: str) -> None:
        super().__init__(message)
        self.check = check


class ProviderUnavailable(OidcError):
    """The provider could not be reached, or what it published cannot be used."""


@dataclass(frozen=True, slots=True)
class ProviderMetadata:
    """The parts of a checked discovery document that sign-in uses."""

    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    signing_algorithms: tuple[str, ...]
    """`SIGNING_ALGORITHMS` that the provider also advertises, in that order."""
    iss_parameter_supported: bool
    """``authorization_response_iss_parameter_supported`` (RFC 9207): when true, a callback
    without an ``iss`` parameter is refused."""


def discovery_url(issuer: str) -> str:
    """OpenID Connect Discovery 1.0, section 4."""
    return issuer.rstrip("/") + "/.well-known/openid-configuration"


def _origin(url: str) -> tuple[str, str, int | None] | None:
    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, TypeError):
        return None
    port = parsed.port if parsed.port is not None else {"http": 80, "https": 443}.get(parsed.scheme)
    return parsed.scheme, parsed.host, port


def _is_https_url(value: object) -> bool:
    if not isinstance(value, str) or not value.startswith("https://"):
        return False
    origin = _origin(value)
    return origin is not None and bool(origin[1])


def _strings(value: object) -> list[str]:
    """`value` if it is a JSON array, keeping only its strings; anything else is empty."""
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def parse_discovery(document: object, issuer: str) -> ProviderMetadata:
    """Check a discovery document against what sign-in needs.

    Raises:
        ProviderUnavailable: the document is unusable; the message says why.
    """

    def unusable(why: str) -> ProviderUnavailable:
        return ProviderUnavailable("discovery", f"the provider's discovery document {why}")

    if not isinstance(document, dict):
        raise unusable("is not a JSON object")
    if document.get("issuer") != issuer:
        raise unusable(
            f"names a different issuer: set {OIDC_ISSUER_ENV} to the provider's issuer exactly, trailing slash included"
        )
    if "code" not in _strings(document.get("response_types_supported")):
        raise unusable("does not offer the authorization code flow")
    if "S256" not in _strings(document.get("code_challenge_methods_supported")):
        raise unusable("does not offer PKCE with S256")
    advertised = _strings(document.get("id_token_signing_alg_values_supported"))
    algorithms = tuple(a for a in SIGNING_ALGORITHMS if a in advertised)
    if not algorithms:
        raise unusable("offers no ID token signing algorithm likearr accepts: select a signing key in your provider")
    for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        if name not in document:
            raise unusable(f"has no {name}")
    for name, value in document.items():
        if (name.endswith("_endpoint") or name == "jwks_uri") and not _is_https_url(value):
            raise unusable(f"gives {name} as something other than an https address")
    for name in ("token_endpoint", "jwks_uri"):
        if _origin(document[name]) != _origin(issuer):
            raise unusable(f"puts {name} on another origin than the issuer")
    return ProviderMetadata(
        issuer=issuer,
        authorization_endpoint=document["authorization_endpoint"],
        token_endpoint=document["token_endpoint"],
        jwks_uri=document["jwks_uri"],
        signing_algorithms=algorithms,
        iss_parameter_supported=document.get("authorization_response_iss_parameter_supported") is True,
    )


def build_key_set(document: object) -> tuple[Key, ...]:
    """The signature keys in a JWKS: ``kty`` RSA, EC or OKP, with ``use`` absent or ``sig``, as
    public keys. Anything else, a symmetric ``oct`` key above all, is dropped.

    Raises:
        ProviderUnavailable: `document` is not a JWKS.
    """
    entries = document.get("keys") if isinstance(document, dict) else None
    if not isinstance(entries, list):
        raise ProviderUnavailable("jwks", "the provider's signing keys are not a JSON Web Key Set")
    keys: list[Key] = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("kty") not in _KEY_TYPES or entry.get("use", "sig") != "sig":
            continue
        try:
            keys.append(jwk.import_key({k: v for k, v in entry.items() if k not in _PRIVATE_MEMBERS}))
        except (JoseError, ValueError, TypeError):
            continue
    return tuple(keys)


def _client(issuer: str, transport: httpx.BaseTransport | None, headers: dict[str, str] | None = None) -> httpx.Client:
    """No redirects, and no request off the issuer's origin."""
    return build_client(
        timeout=TIMEOUT, transport=transport, follow_redirects=False, pinned_origin=issuer, headers=headers
    )


def _get_json(url: str, *, issuer: str, transport: httpx.BaseTransport | None, check: str, what: str) -> object:
    """One GET on the issuer's origin.

    Raises:
        ProviderUnavailable: unreachable, not a 200, or not JSON.
    """
    try:
        with _client(issuer, transport) as client:
            response = client.get(url)
    except (httpx.HTTPError, HttpError) as exc:
        raise ProviderUnavailable(
            check, f"could not reach the provider for its {what} ({type(exc).__name__})"
        ) from None
    if response.status_code != 200:
        raise ProviderUnavailable(check, f"the provider answered HTTP {response.status_code} for its {what}")
    try:
        return response.json()
    except ValueError:
        raise ProviderUnavailable(check, f"the provider's {what} is not JSON") from None


class OidcProvider:
    """One configured provider: its discovery document and signing keys, cached.

    Safe to share between threads. A refresh is single-flight: one thread fetches while the others
    wait for its answer. Its methods block, so callers run them in a worker thread.
    """

    def __init__(
        self,
        settings: OidcSettings,
        *,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self._transport = transport
        self._clock = clock
        self._lock = threading.Lock()
        self._metadata: ProviderMetadata | None = None
        self._fetched_at = 0.0
        self._retry_at = 0.0
        self._failure: ProviderUnavailable | None = None
        self._keys_lock = threading.Lock()
        self._keys: tuple[Key, ...] | None = None
        self._keys_at = 0.0
        self._keys_tried_at = float("-inf")
        self._keys_retry_at = 0.0
        self._keys_failure: ProviderUnavailable | None = None

    def available(self) -> bool | None:
        """From the cache only, never a fetch: ``True`` while a usable discovery document is held,
        ``False`` when the last fetch failed and none is, ``None`` before the first fetch."""
        if self._metadata is not None:
            return True
        return False if self._failure is not None else None

    def metadata(self) -> ProviderMetadata:
        """The discovery document, fetched when none is held or it is `DISCOVERY_TTL_S` old.

        After a failed fetch the provider is not asked again for `FAILURE_RETRY_S`; a document
        fetched earlier is kept and used meanwhile.

        Raises:
            ProviderUnavailable: no usable document is held and none could be fetched.
        """
        with self._lock:
            now = self._clock()
            if self._metadata is not None and now - self._fetched_at < DISCOVERY_TTL_S:
                return self._metadata
            if now < self._retry_at:
                if self._metadata is not None:
                    return self._metadata
                assert self._failure is not None
                raise ProviderUnavailable(self._failure.check, str(self._failure))
            try:
                document = _get_json(
                    discovery_url(self.settings.issuer),
                    issuer=self.settings.issuer,
                    transport=self._transport,
                    check="discovery",
                    what="discovery document",
                )
                metadata = parse_discovery(document, self.settings.issuer)
            except ProviderUnavailable as exc:
                self._retry_at = now + FAILURE_RETRY_S
                self._failure = exc
                log.warning("single sign-on is unavailable: %s", exc)
                if self._metadata is not None:
                    return self._metadata
                raise
            self._metadata, self._fetched_at, self._failure = metadata, now, None
            return metadata

    def keys(self, *, unknown_kid: bool = False) -> tuple[Key, ...]:
        """The provider's signature keys (`build_key_set`), fetched when none are held or they are
        `JWKS_TTL_S` old - or, with `unknown_kid`, when a token named a key not held, at most once
        every `JWKS_REFETCH_COOLDOWN_S`.

        A failed fetch keeps the keys held, and with none held is not retried for `FAILURE_RETRY_S`.

        Raises:
            ProviderUnavailable: no keys are held and none could be fetched.
        """
        with self._keys_lock:
            now = self._clock()
            if self._keys is not None:
                if unknown_kid:
                    if now - self._keys_tried_at < JWKS_REFETCH_COOLDOWN_S:
                        return self._keys
                elif now - self._keys_at < JWKS_TTL_S:
                    return self._keys
            elif now < self._keys_retry_at:
                assert self._keys_failure is not None
                raise ProviderUnavailable(self._keys_failure.check, str(self._keys_failure))
            self._keys_tried_at = now
            try:
                document = _get_json(
                    self.metadata().jwks_uri,
                    issuer=self.settings.issuer,
                    transport=self._transport,
                    check="jwks",
                    what="signing keys",
                )
                keys = build_key_set(document)
            except ProviderUnavailable as exc:
                self._keys_retry_at = now + FAILURE_RETRY_S
                self._keys_failure = exc
                log.warning("single sign-on is unavailable: %s", exc)
                if self._keys is not None:
                    return self._keys
                raise
            self._keys, self._keys_at, self._keys_failure = keys, now, None
            return keys

    def warm_up(self) -> None:
        """Fetch what sign-in needs ahead of the first sign-in. A failure is logged, never raised:
        the scheduler and jobs run whatever the provider's state."""
        with contextlib.suppress(ProviderUnavailable):
            self.keys()
