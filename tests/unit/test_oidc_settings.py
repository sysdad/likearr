"""`OidcSettings.from_env`: single sign-on settings, read from the environment only."""

from __future__ import annotations

import pytest

from likearr.config import (
    OIDC_ALLOWED_GROUPS_ENV,
    OIDC_CLIENT_ID_ENV,
    OIDC_CLIENT_SECRET_ENV,
    OIDC_ISSUER_ENV,
    OIDC_PROVIDER_NAME_ENV,
    ConfigError,
    OidcSettings,
)

ISSUER = "https://auth.example.com/application/o/likearr/"
SECRET = "client-secret-SENTINEL"

FULL = {
    OIDC_ISSUER_ENV: ISSUER,
    OIDC_CLIENT_ID_ENV: "likearr",
    OIDC_CLIENT_SECRET_ENV: SECRET,
    OIDC_ALLOWED_GROUPS_ENV: "likearr-admins",
}


def _env(**changes: str | None) -> dict[str, str]:
    env = dict(FULL)
    for name, value in changes.items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    return env


def _refusal(env: dict[str, str]) -> str:
    with pytest.raises(ConfigError) as caught:
        OidcSettings.from_env(env)
    message = str(caught.value)
    assert "\n" not in message
    assert SECRET not in message
    return message


def test_nothing_set_is_no_single_sign_on() -> None:
    assert OidcSettings.from_env({}) is None


def test_a_provider_name_alone_is_no_single_sign_on() -> None:
    assert OidcSettings.from_env({OIDC_PROVIDER_NAME_ENV: "Authentik"}) is None


def test_all_four_set_parse() -> None:
    settings = OidcSettings.from_env(FULL)

    assert settings == OidcSettings(
        issuer=ISSUER,
        client_id="likearr",
        client_secret=SECRET,
        allowed_groups=("likearr-admins",),
        provider_name="single sign-on",
    )


def test_issuer_and_client_id_are_stripped_and_the_secret_is_kept_as_given() -> None:
    settings = OidcSettings.from_env(
        _env(
            **{
                OIDC_ISSUER_ENV: f"  {ISSUER} ",
                OIDC_CLIENT_ID_ENV: " likearr ",
                OIDC_CLIENT_SECRET_ENV: f"{SECRET} ",
            }
        )
    )

    assert settings is not None
    assert settings.issuer == ISSUER
    assert settings.client_id == "likearr"
    assert settings.client_secret == f"{SECRET} "


def test_the_issuer_keeps_its_trailing_slash_exactly() -> None:
    settings = OidcSettings.from_env(_env(**{OIDC_ISSUER_ENV: "https://auth.example.com"}))

    assert settings is not None
    assert settings.issuer == "https://auth.example.com"


def test_the_secret_never_appears_in_repr() -> None:
    settings = OidcSettings.from_env(FULL)

    assert SECRET not in repr(settings)


@pytest.mark.parametrize(
    "missing",
    [
        (OIDC_ISSUER_ENV,),
        (OIDC_CLIENT_ID_ENV,),
        (OIDC_CLIENT_SECRET_ENV,),
        (OIDC_ALLOWED_GROUPS_ENV,),
        (OIDC_CLIENT_SECRET_ENV, OIDC_ALLOWED_GROUPS_ENV),
        (OIDC_ISSUER_ENV, OIDC_CLIENT_ID_ENV, OIDC_CLIENT_SECRET_ENV),
    ],
)
def test_some_but_not_all_set_refuses_naming_the_missing_ones(missing: tuple[str, ...]) -> None:
    message = _refusal(_env(**dict.fromkeys(missing)))

    for name in missing:
        assert name in message
    for name in set(FULL) - set(missing):
        assert name not in message


@pytest.mark.parametrize("name", list(FULL))
@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_required_variable_refuses_naming_it(name: str, blank: str) -> None:
    message = _refusal(_env(**{name: blank}))

    assert name in message


@pytest.mark.parametrize("blank", ["", "   "])
def test_all_four_blank_is_no_single_sign_on(blank: str) -> None:
    """Compose sets an empty env-file line to an empty string: blank everywhere means unset."""
    assert OidcSettings.from_env(dict.fromkeys(FULL, blank)) is None
    assert OidcSettings.from_env({**dict.fromkeys(FULL, blank), OIDC_PROVIDER_NAME_ENV: "Authentik"}) is None


def test_one_non_blank_among_blanks_refuses_naming_the_blank_ones() -> None:
    message = _refusal({**dict.fromkeys(FULL, ""), OIDC_ISSUER_ENV: ISSUER})

    assert OIDC_ISSUER_ENV not in message
    for name in set(FULL) - {OIDC_ISSUER_ENV}:
        assert name in message


@pytest.mark.parametrize(
    "issuer",
    [
        "http://auth.example.com/application/o/likearr/",
        "auth.example.com/application/o/likearr/",
        "https:///application/o/likearr/",
        "https://auth.example.com/application/o/likearr/?x=1",
        "https://auth.example.com/application/o/likearr/#x",
        "https://user:pass@auth.example.com/application/o/likearr/",
        "https://user@auth.example.com/",
        "https://auth.example.com:notaport/",
        "https://auth.example.com/applica tion/",
    ],
)
def test_an_issuer_that_is_not_a_plain_https_url_refuses(issuer: str) -> None:
    message = _refusal(_env(**{OIDC_ISSUER_ENV: issuer}))

    assert OIDC_ISSUER_ENV in message
    assert "https://" in message
    assert issuer.strip() not in message


@pytest.mark.parametrize(
    "issuer",
    [
        "https://auth.example.com/application/o/likearr/.well-known/openid-configuration",
        "https://auth.example.com/.well-known/openid-configuration",
        "https://auth.example.com/application/o/likearr/.well-known/",
    ],
)
def test_a_pasted_discovery_url_refuses_saying_to_use_the_issuer(issuer: str) -> None:
    message = _refusal(_env(**{OIDC_ISSUER_ENV: issuer}))

    assert OIDC_ISSUER_ENV in message
    assert "discovery" in message
    assert "issuer" in message


def test_a_port_on_the_issuer_is_kept() -> None:
    settings = OidcSettings.from_env(_env(**{OIDC_ISSUER_ENV: "https://auth.example.com:9443/o/"}))

    assert settings is not None
    assert settings.issuer == "https://auth.example.com:9443/o/"


@pytest.mark.parametrize(
    ("raw", "groups"),
    [
        ("likearr-admins", ("likearr-admins",)),
        ("likearr-admins, music ,family", ("likearr-admins", "music", "family")),
        ("a,a", ("a",)),
        ("*", None),
        (" * ", None),
    ],
)
def test_allowed_groups_parse(raw: str, groups: tuple[str, ...] | None) -> None:
    settings = OidcSettings.from_env(_env(**{OIDC_ALLOWED_GROUPS_ENV: raw}))

    assert settings is not None
    assert settings.allowed_groups == groups


@pytest.mark.parametrize("raw", ["a,,b", "a,", ",a", "a, ,b", "*,a", "a,*", "*,*", "**"])
def test_malformed_allowed_groups_refuse(raw: str) -> None:
    message = _refusal(_env(**{OIDC_ALLOWED_GROUPS_ENV: raw}))

    assert OIDC_ALLOWED_GROUPS_ENV in message


@pytest.mark.parametrize(
    ("raw", "name"),
    [
        ("Authentik", "Authentik"),
        ("  Authentik  ", "Authentik"),
        ("", "single sign-on"),
        ("   ", "single sign-on"),
        ("x" * 40, "x" * 40),
    ],
)
def test_the_provider_name(raw: str, name: str) -> None:
    settings = OidcSettings.from_env(_env(**{OIDC_PROVIDER_NAME_ENV: raw}))

    assert settings is not None
    assert settings.provider_name == name


@pytest.mark.parametrize("raw", ["x" * 41, "Auth\nentik", "Auth\x00entik", "Auth\tentik", "Auth‮entik"])
def test_a_malformed_provider_name_refuses(raw: str) -> None:
    message = _refusal(_env(**{OIDC_PROVIDER_NAME_ENV: raw}))

    assert OIDC_PROVIDER_NAME_ENV in message
    assert "40" in message


def test_from_env_reads_the_process_environment_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in FULL.items():
        monkeypatch.setenv(name, value)

    settings = OidcSettings.from_env()

    assert settings is not None
    assert settings.client_id == "likearr"
