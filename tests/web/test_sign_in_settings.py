"""`create_app`'s sign-in checks: single sign-on needs `[ui] public_url` at an address likearr
answers to, and `WebSettings` must hold a usable combination of sign-in methods."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from likearr.config import ConfigError, OidcSettings
from likearr.web.app import WebSettings, create_app
from likearr.web.auth import host_allowed
from likearr.web.settings import FIELDS
from tests.web.app_support import CONFIG, PASSWORD

OIDC = OidcSettings(
    issuer="https://auth.example.com/application/o/likearr/",
    client_id="likearr",
    client_secret="oidc-client-secret-SENTINEL",
    allowed_groups=("likearr-admins",),
)


def _config(tmp_path: Path, public_url: str | None = "https://likearr.example.org") -> Path:
    path = tmp_path / "config.toml"
    line = f'public_url = "{public_url}"\n' if public_url is not None else ""
    path.write_text(CONFIG.replace("[ui]\n", f"[ui]\n{line}"))
    return path


def _web(app: object) -> object:
    while not hasattr(app, "state"):
        app = app.app  # type: ignore[attr-defined]
    return app.state.web  # type: ignore[attr-defined]


def test_single_sign_on_without_a_public_url_refuses_naming_the_file_and_key(tmp_path: Path) -> None:
    path = _config(tmp_path, public_url=None)

    with pytest.raises(ConfigError) as caught:
        create_app(WebSettings(config_path=path, password=None, oidc=OIDC))

    message = str(caught.value)
    assert "[ui] public_url" in message
    assert str(path) in message
    assert "\n" not in message


def test_single_sign_on_needs_the_public_url_host_to_be_answered_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIKEARR_ALLOWED_HOSTS", "testserver")
    path = _config(tmp_path)

    with pytest.raises(ConfigError) as caught:
        create_app(WebSettings(config_path=path, password=None, oidc=OIDC))

    message = str(caught.value)
    assert "LIKEARR_ALLOWED_HOSTS" in message
    assert "[ui] public_url" in message
    assert "likearr.example.org" not in message


@pytest.mark.parametrize(
    "public_url",
    [
        "https://likearr.example.org.",
        "https://user@likearr.example.org",
        "https://user:pass@likearr.example.org",
        "https://likearr_ui.example.org",
        "https://[2001:db8::1]",
        "https://[2001:db8::1]:8443",
    ],
)
def test_single_sign_on_needs_a_plain_public_url_host_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, public_url: str
) -> None:
    monkeypatch.setenv("LIKEARR_ALLOWED_HOSTS", "likearr.example.org,likearr_ui.example.org")
    path = _config(tmp_path, public_url=public_url)

    with pytest.raises(ConfigError) as caught:
        create_app(WebSettings(config_path=path, password=None, oidc=OIDC))

    message = str(caught.value)
    assert "[ui] public_url" in message
    assert "plain host name" in message
    assert "pass" not in message


@pytest.mark.parametrize("public_url", ["https://likearr.example.org:8443", "https://Likearr.Example.org"])
def test_a_port_or_capitals_in_the_public_url_are_fine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, public_url: str
) -> None:
    monkeypatch.setenv("LIKEARR_ALLOWED_HOSTS", "likearr.example.org")

    create_app(WebSettings(config_path=_config(tmp_path, public_url=public_url), password=None, oidc=OIDC))


def test_with_allowed_hosts_unset_a_public_url_host_name_is_not_answered_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unset answers loopback and any IPv4 address, never a host name."""
    monkeypatch.delenv("LIKEARR_ALLOWED_HOSTS")

    with pytest.raises(ConfigError, match="LIKEARR_ALLOWED_HOSTS"):
        create_app(WebSettings(config_path=_config(tmp_path), password=None, oidc=OIDC))


def test_with_allowed_hosts_unset_an_ipv4_public_url_is_answered_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LIKEARR_ALLOWED_HOSTS")

    create_app(WebSettings(config_path=_config(tmp_path, "https://192.0.2.10:8443"), password=None, oidc=OIDC))


def test_single_sign_on_with_an_answered_public_url_builds_the_redirect_uri_once(tmp_path: Path) -> None:
    app = create_app(WebSettings(config_path=_config(tmp_path), password=None, oidc=OIDC))

    assert _web(app).oidc_redirect_uri == "https://likearr.example.org/oidc/callback"  # type: ignore[attr-defined]


def test_without_single_sign_on_there_is_no_redirect_uri_and_no_public_url_is_needed(tmp_path: Path) -> None:
    app = create_app(WebSettings(config_path=_config(tmp_path, public_url=None), password=PASSWORD))

    assert _web(app).oidc_redirect_uri is None  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("password", "oidc"),
    [
        (None, None),  # no way in at all
        ("", OIDC),  # blank is not a password: `start` passes None
        ("Kw7vRbX2pLm9tQs", None),  # 15 characters
        ("Kw7vRbX2pLm9tQs", OIDC),
    ],
)
def test_the_sign_in_invariant_is_asserted(tmp_path: Path, password: str | None, oidc: OidcSettings | None) -> None:
    with pytest.raises(ValueError, match="sign-in"):
        create_app(WebSettings(config_path=_config(tmp_path), password=password, oidc=oidc))


@pytest.mark.parametrize(
    ("password", "oidc", "methods"),
    [
        (PASSWORD, None, "password"),
        (None, OIDC, "single sign-on"),
        (PASSWORD, OIDC, "password and single sign-on"),
    ],
)
def test_start_logs_the_enabled_sign_in_methods(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    password: str | None,
    oidc: OidcSettings | None,
    methods: str,
) -> None:
    with caplog.at_level(logging.INFO, logger="likearr.web.app"):
        create_app(WebSettings(config_path=_config(tmp_path), password=password, oidc=oidc))

    (record,) = [r for r in caplog.records if "sign-in" in r.message]
    assert record.levelno == logging.INFO
    assert record.message == f"sign-in methods: {methods}"


def test_the_client_secret_is_never_logged_at_start(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        create_app(WebSettings(config_path=_config(tmp_path), password=PASSWORD, oidc=OIDC))

    assert OIDC.client_secret not in caplog.text
    assert PASSWORD not in caplog.text


@pytest.mark.parametrize(
    ("host", "allowed", "any_ipv4", "expected"),
    [
        ("likearr.example.org", ("likearr.example.org",), False, True),
        ("other.example.org", ("likearr.example.org",), False, False),
        ("192.0.2.10", (), True, True),
        ("192.0.2.10", (), False, False),
        ("likearr.example.org", (), True, False),
        ("01.2.3.4", (), True, False),
    ],
)
def test_host_allowed(host: str, allowed: tuple[str, ...], any_ipv4: bool, expected: bool) -> None:
    assert host_allowed(host, frozenset(allowed), any_ipv4=any_ipv4) is expected


def test_the_settings_page_has_no_ui_fields() -> None:
    """`[ui] public_url` decides single sign-on's redirect URI, so only a hand edit may change it."""
    assert not [f for f in FIELDS if f.section == "ui"]
