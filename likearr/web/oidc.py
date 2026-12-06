"""Single sign-on: a small OpenID Connect relying party for `likearr start`.

The provider's discovery document and signing keys are fetched lazily and cached. Every call to
the provider is a blocking request on the issuer's own origin, through a client that follows no
redirects and refuses any other origin, so callers run them in a worker thread
(`anyio.to_thread`).

Nothing here logs or renders an authorization code, a PKCE verifier, a token or the client
secret. Errors carry the name of the check that failed and a message that is safe to show.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import threading
import time
import urllib.parse
import warnings
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
from joserfc import jwk, jws
from joserfc.errors import ClaimError, ExpiredTokenError, JoseError, MissingClaimError, SecurityWarning
from joserfc.jwk import Key
from joserfc.jwt import ClaimsOption, JWTClaimsRegistry

from likearr.adapters.http import HttpError, build_client
from likearr.config import OIDC_ISSUER_ENV, OidcSettings

__all__ = [
    "DISCOVERY_TTL_S",
    "FAILURE_RETRY_S",
    "JWKS_REFETCH_COOLDOWN_S",
    "JWKS_TTL_S",
    "LEEWAY_S",
    "SIGNING_ALGORITHMS",
    "TIMEOUT",
    "OidcError",
    "OidcProvider",
    "ProviderMetadata",
    "ProviderUnavailable",
    "UnknownKeyId",
    "at_public_host",
    "authorize_url",
    "build_key_set",
    "code_challenge",
    "discovery_url",
    "exchange",
    "parse_discovery",
    "public_host",
    "validate_id_token",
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

LEEWAY_S = 60
"""Clock skew allowed on ``exp``, ``iat`` and ``nbf``."""

SCOPE = "openid profile"

_KEY_TYPES = frozenset({"RSA", "EC", "OKP"})
_PRIVATE_MEMBERS = frozenset({"d", "p", "q", "dp", "dq", "qi", "oth", "k"})

SIGNING_ALGORITHMS = ("RS256", "PS256", "ES256", "ES384", "EdDSA", "Ed25519")
"""The ID token signature algorithms likearr accepts: asymmetric only, never ``none`` or ``HS*``."""


class OidcError(Exception):
    """A single sign-on check failed. `check` names it for the log; the message is safe to show and
    never includes a code, token, secret or any other value the provider sent."""

    def __init__(self, check: str, message: str) -> None:
        super().__init__(message)
        self.check = check


class ProviderUnavailable(OidcError):
    """The provider could not be reached, or what it published cannot be used."""


class UnknownKeyId(OidcError):
    """The ID token names a key that is not among the keys held: they may have been rotated."""


# The RFC 9864 name for EdDSA over Ed25519 is "Ed25519", but providers still advertise "EdDSA";
# joserfc warns on every verification with it.
warnings.filterwarnings("ignore", message="EdDSA is deprecated", category=SecurityWarning)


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
    scopes_supported: tuple[str, ...] = ()
    """``scopes_supported``: the strings in it, in order."""


_DNS_NAME = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?")


def public_host(public_url: str) -> str | None:
    """`public_url`'s host name, lower-cased, when it is a plain ``https://host[:port]`` that the
    start check (`at_public_host`) can match: no user info, no trailing dot, no IPv6 literal, and
    a host name of letters, digits, dots and hyphens. Otherwise ``None``."""
    try:
        parts = urllib.parse.urlsplit(public_url)
        port = parts.port
    except ValueError:
        return None
    name = parts.hostname or ""
    plain_netloc = parts.netloc.lower() in {name, f"{name}:{port}"}
    if parts.scheme != "https" or not _DNS_NAME.fullmatch(name) or not plain_netloc:
        return None
    return name


def at_public_host(host_header: str, public_url: str) -> bool:
    """Whether a request's Host header names `public_url`'s host. Ports are not compared: the
    proxy may listen on another, and a ``__Host-`` cookie is sent to every port of its host."""
    want = public_host(public_url)
    try:
        asked = urllib.parse.urlsplit(f"//{host_header}").hostname
    except ValueError:
        return False
    return want is not None and asked == want


def discovery_url(issuer: str) -> str:
    """OpenID Connect Discovery 1.0, section 4."""
    return issuer.rstrip("/") + "/.well-known/openid-configuration"


def _origin(url: str) -> tuple[str, str, int | None] | None:
    try:
        parsed = httpx.URL(url)
        port = parsed.port if parsed.port is not None else {"http": 80, "https": 443}.get(parsed.scheme)
        return parsed.scheme, parsed.host, port
    except (httpx.InvalidURL, TypeError, ValueError):
        # ValueError covers idna.IDNAError: a host that does not encode.
        return None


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
        scopes_supported=tuple(_strings(document.get("scopes_supported"))),
    )


def build_key_set(document: object) -> tuple[Key, ...]:
    """The signature keys in a JWKS: ``kty`` RSA, EC or OKP, with ``use`` absent or ``sig``, as
    public keys. Anything else, a symmetric ``oct`` key above all, is dropped, as is any entry that
    cannot be imported for whatever reason.

    Raises:
        ProviderUnavailable: `document` is not a JWKS.
    """
    entries = document.get("keys") if isinstance(document, dict) else None
    if not isinstance(entries, list):
        raise ProviderUnavailable("jwks", "the provider's signing keys are not a JSON Web Key Set")
    keys: list[Key] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        kty = entry.get("kty")
        if not isinstance(kty, str) or kty not in _KEY_TYPES or entry.get("use", "sig") != "sig":
            continue
        try:
            keys.append(jwk.import_key({k: v for k, v in entry.items() if k not in _PRIVATE_MEMBERS}))
        except Exception:  # one unusable key (an unknown curve raises KeyError) never spoils the rest
            continue
    return tuple(keys)


def code_challenge(code_verifier: str) -> str:
    """The PKCE ``S256`` challenge for `code_verifier` (RFC 7636, section 4.2)."""
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def authorize_url(
    metadata: ProviderMetadata,
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    nonce: str,
    code_verifier: str,
    groups: bool = False,
) -> str:
    """Where to send the browser to sign in: the authorization code flow with PKCE ``S256``, the
    method always named (some providers assume ``plain`` without it), and the default
    ``response_mode``. A query the endpoint already has is kept.

    With `groups` (a group list is configured), the ``groups`` scope is asked for too when the
    provider lists it in ``scopes_supported``."""
    scope = f"{SCOPE} groups" if groups and "groups" in metadata.scopes_supported else SCOPE
    params = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": scope,
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge(code_verifier),
            "code_challenge_method": "S256",
        }
    )
    endpoint = metadata.authorization_endpoint
    return f"{endpoint}{'&' if urllib.parse.urlsplit(endpoint).query else '?'}{params}"


_ERROR_CODE = re.compile(r"[a-z_]+")


def exchange(
    metadata: ProviderMetadata,
    settings: OidcSettings,
    *,
    code: str,
    code_verifier: str,
    redirect_uri: str,
    transport: httpx.BaseTransport | None = None,
) -> str:
    """Trade an authorization code for an ID token at the token endpoint, authenticating with
    ``client_secret_basic``. Returns the ID token, not yet validated (`validate_id_token`).

    Raises:
        OidcError: ``token``: unreachable, a redirect, a refusal, or no ID token in the answer.
    """
    pair = f"{urllib.parse.quote_plus(settings.client_id)}:{urllib.parse.quote_plus(settings.client_secret)}"
    basic = base64.b64encode(pair.encode("utf-8")).decode("ascii")
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
    }
    try:
        with _client(metadata.issuer, transport, {"Authorization": f"Basic {basic}"}) as client:
            response = client.post(metadata.token_endpoint, data=form)
    except (httpx.HTTPError, HttpError) as exc:
        raise OidcError("token", f"could not reach the provider's token endpoint ({type(exc).__name__})") from None
    if response.is_redirect:
        raise OidcError("token", "the provider's token endpoint answered with a redirect, which likearr never follows")
    try:
        body = response.json()
    except ValueError:
        body = None
    if response.status_code != 200:
        error = body.get("error") if isinstance(body, dict) else None
        named = f" ({error})" if isinstance(error, str) and _ERROR_CODE.fullmatch(error) else ""
        raise OidcError("token", f"the provider refused the sign-in code: HTTP {response.status_code}{named}")
    id_token = body.get("id_token") if isinstance(body, dict) else None
    if not isinstance(id_token, str) or not id_token:
        raise OidcError("token", "the provider's token response has no ID token")
    return id_token


_NO_SIGNING_KEY = "select a signing key in your provider (RSA or EC)"


def _pick_key(keys: Sequence[Key], kid: object, alg: str) -> Key:
    if not keys:
        raise OidcError("key", f"the provider publishes no signing key likearr can use: {_NO_SIGNING_KEY}")
    if kid is None:
        if len(keys) != 1:
            raise OidcError("key", "the ID token names no key, and the provider publishes more than one")
        key = keys[0]
    else:
        matching = [k for k in keys if k.kid == kid]
        if not matching:
            raise UnknownKeyId("key", "the ID token is signed with a key the provider does not publish")
        if len(matching) != 1:
            raise OidcError("key", "the provider publishes more than one key with the ID token's key id")
        key = matching[0]
    if key.alg is not None and key.alg != alg:
        raise OidcError("key", "the ID token's algorithm is not the one its key is published for")
    return key


MAX_HEADER_BYTES = 8192
"""The largest ID token header accepted, base64url-encoded: room for an ``x5c`` certificate chain."""


def _registry(algorithms: Sequence[str]) -> jws.JWSRegistry:
    """Header parameters outside the JWS registry are allowed (providers add their own), but one
    named in ``crit`` is still refused."""
    registry = jws.JWSRegistry(algorithms=list(algorithms), strict_check_header=False)
    registry.max_header_length = MAX_HEADER_BYTES
    return registry


def validate_id_token(
    id_token: str,
    *,
    metadata: ProviderMetadata,
    keys: Sequence[Key],
    client_id: str,
    nonce: str,
    now: int,
) -> dict[str, Any]:
    """The ID token's claims, once its signature and claims are checked.

    The signature: only `metadata.signing_algorithms`, never ``none`` or ``HS*``, with the key its
    ``kid`` names (a token without one only when exactly one key is held). The claims: ``iss``,
    ``aud``, ``exp``, ``iat``, ``sub`` and ``nonce`` are required; ``iss`` equals the issuer
    exactly; ``aud`` is `client_id` or a list holding only it; ``azp``, if present, is `client_id`;
    ``exp``, ``iat`` and ``nbf`` hold at `now` with `LEEWAY_S` of skew; ``nonce`` equals `nonce`.

    Raises:
        UnknownKeyId: the token names a key not in `keys`.
        OidcError: any other check failed; `check` names it.
    """
    try:
        token = jws.extract_compact(id_token.encode("ascii"), registry=_registry(SIGNING_ALGORITHMS))
        header = token.headers()
    except (JoseError, ValueError, TypeError, UnicodeError):
        raise OidcError("id_token", "the provider's ID token is malformed") from None
    alg = header.get("alg")
    if not isinstance(alg, str) or alg not in metadata.signing_algorithms:
        if alg == "none" or (isinstance(alg, str) and alg.upper().startswith("HS")):
            raise OidcError(
                "algorithm", f"the ID token is signed with a shared secret or not at all: {_NO_SIGNING_KEY}"
            )
        raise OidcError("algorithm", "the ID token is signed with an algorithm likearr does not accept")
    key = _pick_key(keys, header.get("kid"), alg)
    try:
        verified = jws.validate_compact(token, key, registry=_registry([alg]))
    except JoseError:
        verified = False
    if not verified:
        raise OidcError("signature", "the ID token's signature does not verify")
    try:
        claims = json.loads(token.payload)
    except (ValueError, TypeError):
        claims = None
    if not isinstance(claims, dict):
        raise OidcError("id_token", "the provider's ID token is malformed")
    _check_claims(claims, issuer=metadata.issuer, client_id=client_id, nonce=nonce, now=now)
    return claims


def _check_claims(claims: dict[str, Any], *, issuer: str, client_id: str, nonce: str, now: int) -> None:
    required: ClaimsOption = {"essential": True}
    registry = JWTClaimsRegistry(
        now=now,
        leeway=LEEWAY_S,
        iss=required,
        aud=required,
        exp=required,
        iat=required,
        sub=required,
        nonce=required,
    )
    try:
        registry.validate(claims)
    except MissingClaimError as exc:
        raise OidcError("claims", f"the ID token is missing {exc.claim.replace(',', ', ')}") from None
    except ExpiredTokenError:
        raise OidcError("exp", "the ID token has expired: check this host's clock if this keeps happening") from None
    except ClaimError as exc:
        claim = exc.claim
        if claim == "iat" and _is_time(claims.get("iat")) and claims["iat"] > now + LEEWAY_S:
            raise OidcError("iat", "the ID token was issued in the future: check this host's clock") from None
        if claim == "nbf" and _is_time(claims.get("nbf")) and claims["nbf"] > now + LEEWAY_S:
            raise OidcError("nbf", "the ID token is not valid yet: check this host's clock") from None
        if claim in _CLAIM_NAMES:
            raise OidcError(claim, f"the ID token's {claim} claim is invalid") from None
        raise OidcError("claims", "the ID token has an invalid claim") from None
    if claims["iss"] != issuer:
        raise OidcError("iss", f"the ID token's issuer is not {OIDC_ISSUER_ENV} exactly")
    aud = claims["aud"]
    if not (aud == client_id or (isinstance(aud, list) and aud and all(a == client_id for a in aud))):
        raise OidcError("aud", "the ID token is for another client")
    if "azp" in claims and claims["azp"] != client_id:
        raise OidcError("azp", "the ID token was issued to another client")
    given = claims["nonce"]
    if not isinstance(given, str) or not hmac.compare_digest(given.encode("utf-8"), nonce.encode("utf-8")):
        raise OidcError("nonce", "the ID token does not belong to this sign-in (its nonce differs)")


_CLAIM_NAMES = frozenset({"iss", "aud", "exp", "iat", "nbf", "sub", "nonce", "jti", "azp"})


def _is_time(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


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


def _unavailable(exc: Exception, check: str, what: str) -> ProviderUnavailable:
    """`exc` as a `ProviderUnavailable`: as it is, or for an unexpected error, one naming only its type."""
    if isinstance(exc, ProviderUnavailable):
        return exc
    return ProviderUnavailable(check, f"the provider's {what} could not be used ({type(exc).__name__})")


class OidcProvider:
    """One configured provider: its discovery document and signing keys, cached.

    Safe to share between threads. A refresh is single-flight: one thread fetches. While something
    is held, the others get it at once; with nothing held, they wait for the fetch. Its methods
    block, so callers run them in a worker thread.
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
        ``False`` when none is and the last fetch failed less than `FAILURE_RETRY_S` ago, ``None``
        otherwise (not known)."""
        if self._metadata is not None:
            return True
        return False if self._failure is not None and self._clock() < self._retry_at else None

    def metadata(self) -> ProviderMetadata:
        """The discovery document, fetched when none is held or it is `DISCOVERY_TTL_S` old.

        After a failed fetch the provider is not asked again for `FAILURE_RETRY_S`; a document
        fetched earlier is kept and used meanwhile.

        Raises:
            ProviderUnavailable: no usable document is held and none could be fetched.
        """
        held = self._metadata
        if held is not None:
            now = self._clock()
            if now - self._fetched_at < DISCOVERY_TTL_S or now < self._retry_at:
                return held
            if not self._lock.acquire(blocking=False):
                return held  # another thread is refreshing it
        else:
            self._lock.acquire()
        try:
            return self._metadata_locked()
        finally:
            self._lock.release()

    def _metadata_locked(self) -> ProviderMetadata:
        """`metadata`, with `_lock` held."""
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
        except Exception as exc:  # anything unexpected is a failed fetch, cached like one
            failure = _unavailable(exc, "discovery", "discovery document")
            self._retry_at = now + FAILURE_RETRY_S
            self._failure = failure
            log.warning("single sign-on is unavailable: %s", failure)
            if self._metadata is not None:
                return self._metadata
            raise failure from None
        self._metadata, self._fetched_at, self._failure = metadata, now, None
        return metadata

    def keys(self, *, unknown_kid: bool = False) -> tuple[Key, ...]:
        """The provider's signature keys (`build_key_set`), fetched when none are held or they are
        `JWKS_TTL_S` old - or, with `unknown_kid`, when a token named a key not held, at most once
        every `JWKS_REFETCH_COOLDOWN_S`.

        A failed fetch, or a set with no usable key, keeps the keys held; either way the provider is
        not asked again on the TTL for `FAILURE_RETRY_S`.

        Raises:
            ProviderUnavailable: no keys are held and none could be fetched.
        """
        held = self._keys
        if held is not None:
            now = self._clock()
            if unknown_kid:
                if now - self._keys_tried_at < JWKS_REFETCH_COOLDOWN_S:
                    return held
                self._keys_lock.acquire()  # a token named a new key: wait for the refetch
            else:
                if now - self._keys_at < JWKS_TTL_S or now < self._keys_retry_at:
                    return held
                if not self._keys_lock.acquire(blocking=False):
                    return held  # another thread is refreshing them
        else:
            self._keys_lock.acquire()
        try:
            return self._keys_locked(unknown_kid=unknown_kid)
        finally:
            self._keys_lock.release()

    def _keys_locked(self, *, unknown_kid: bool) -> tuple[Key, ...]:
        """`keys`, with `_keys_lock` held."""
        now = self._clock()
        if self._keys is not None:
            if unknown_kid:
                if now - self._keys_tried_at < JWKS_REFETCH_COOLDOWN_S:
                    return self._keys
            elif now - self._keys_at < JWKS_TTL_S or now < self._keys_retry_at:
                return self._keys
        elif now < self._keys_retry_at:
            assert self._keys_failure is not None
            raise ProviderUnavailable(self._keys_failure.check, str(self._keys_failure))
        try:
            document = _get_json(
                self.metadata().jwks_uri,
                issuer=self.settings.issuer,
                transport=self._transport,
                check="jwks",
                what="signing keys",
            )
            keys = build_key_set(document)
            if not keys:
                raise ProviderUnavailable(
                    "jwks", f"the provider publishes no signing key likearr can use: {_NO_SIGNING_KEY}"
                )
        except Exception as exc:  # anything unexpected is a failed fetch, cached like one
            failure = _unavailable(exc, "jwks", "signing keys")
            self._keys_tried_at = now
            self._keys_retry_at = now + FAILURE_RETRY_S
            self._keys_failure = failure
            log.warning("single sign-on is unavailable: %s", failure)
            if self._keys is not None:
                return self._keys
            raise failure from None
        self._keys, self._keys_at, self._keys_tried_at, self._keys_failure = keys, now, now, None
        return keys

    def validate_id_token(self, id_token: str, *, nonce: str, now: int) -> dict[str, Any]:
        """`validate_id_token` against this provider's keys. A token naming a key not held fetches
        the keys again (see `keys`) and is checked once more.

        Raises:
            ProviderUnavailable: the discovery document or keys could not be had.
            UnknownKeyId: the key it names is still not published.
            OidcError: another check failed.
        """
        metadata = self.metadata()
        keys = self.keys()

        def check(held: Sequence[Key]) -> dict[str, Any]:
            return validate_id_token(
                id_token, metadata=metadata, keys=held, client_id=self.settings.client_id, nonce=nonce, now=now
            )

        try:
            return check(keys)
        except UnknownKeyId:
            refreshed = self.keys(unknown_kid=True)
            if refreshed is keys:
                raise
            return check(refreshed)

    def exchange(self, *, code: str, code_verifier: str, redirect_uri: str) -> str:
        """`exchange` at this provider's token endpoint."""
        return exchange(
            self.metadata(),
            self.settings,
            code=code,
            code_verifier=code_verifier,
            redirect_uri=redirect_uri,
            transport=self._transport,
        )

    def warm_up(self) -> None:
        """Fetch what sign-in needs ahead of the first sign-in. A failure is logged, never raised:
        the scheduler and jobs run whatever the provider's state."""
        try:
            self.keys()
        except ProviderUnavailable:
            pass  # already logged
        except Exception as exc:  # warm-up runs on its own thread and must never die loudly
            log.warning("single sign-on could not warm up (%s)", type(exc).__name__)
