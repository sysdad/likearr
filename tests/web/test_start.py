"""`likearr start`: refuses to start without its password, and never builds a Context."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest

from likearr.config import UI_PASSWORD_MIN_LENGTH
from likearr.models import EXIT_ERROR, EXIT_OK
from likearr.shell import cli
from tests.web.app_support import CONFIG

PASSWORD = "start-test-password-long-enough"
"""Long enough for `start`'s minimum, for every test that is not about the password."""


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    return path


@pytest.fixture
def no_context(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("start must not build a Context: it would construct Spotify and Lidarr clients")

    monkeypatch.setattr(cli, "build_context", refuse)


@pytest.fixture(autouse=True)
def uvicorn_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every test here: record what `start` would have run instead of running it.

    Autouse, because a real `uvicorn.run` serves until it is killed - a test that reached it by
    mistake once hung a session for hours.
    """
    import uvicorn

    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append({"app": app, **kwargs}))
    return calls


@pytest.mark.parametrize("value", [None, "", "   "])
def test_start_refuses_to_start_without_a_password(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    no_context: None,
    uvicorn_calls: list[dict[str, Any]],
    value: str | None,
) -> None:
    if value is None:
        monkeypatch.delenv("LIKEARR_UI_PASSWORD", raising=False)
    else:
        monkeypatch.setenv("LIKEARR_UI_PASSWORD", value)

    assert cli.main(["start", "-c", str(config_path)]) == EXIT_ERROR

    assert "LIKEARR_UI_PASSWORD" in capsys.readouterr().out
    assert uvicorn_calls == []


@pytest.mark.parametrize(
    "value",
    [
        "Q",  # the issue's reproduction: one character started the service
        "Zq",  # a two-character password
        "Kw7vRbX2pLm9tQs",  # 15, one short of the minimum
        "  Hj4nT8  ",  # padded with spaces, and short either way
    ],
)
def test_start_refuses_a_password_shorter_than_the_minimum(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    no_context: None,
    uvicorn_calls: list[dict[str, Any]],
    value: str,
) -> None:
    """A one-character password used to start the service and log in."""
    monkeypatch.setenv("LIKEARR_UI_PASSWORD", value)

    assert cli.main(["start", "-c", str(config_path)]) == EXIT_ERROR

    captured = capsys.readouterr()
    out = captured.out + captured.err
    count = "1 character" if len(value) == 1 else f"{len(value)} characters"
    assert (
        f"refusing to start: LIKEARR_UI_PASSWORD is {count}; use at least 16 (openssl rand -base64 24 makes one)"
    ) in out
    # Never the password, nor any part of it that could narrow a guess.
    assert value.strip() not in out
    assert uvicorn_calls == []


def test_the_minimum_is_16() -> None:
    assert UI_PASSWORD_MIN_LENGTH == 16


@pytest.mark.parametrize(
    "value",
    [
        "Kw7vRbX2pLm9tQs4",  # exactly the minimum
        " Kw7vRbX2pLm9tQ ",  # 16 as given, 14 once stripped: measured as given, passed on as given
    ],
)
def test_start_accepts_a_password_of_exactly_the_minimum(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_context: None,
    value: str,
) -> None:
    import likearr.web.server as server_module

    seen: dict[str, Any] = {}

    def fake_serve(config_path: Any, **kwargs: Any) -> int:
        seen.update(kwargs)
        return EXIT_OK

    monkeypatch.setattr(server_module, "serve", fake_serve)
    monkeypatch.setenv("LIKEARR_UI_PASSWORD", value)

    assert cli.main(["start", "-c", str(config_path)]) == EXIT_OK
    assert seen["password"] == value


def test_start_runs_uvicorn_without_trusting_proxy_headers(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_context: None,
    uvicorn_calls: list[dict[str, Any]],
) -> None:
    monkeypatch.setenv("LIKEARR_UI_PASSWORD", PASSWORD)

    assert cli.main(["start", "-c", str(config_path), "--host", "0.0.0.0", "--port", "8771"]) == EXIT_OK

    (call,) = uvicorn_calls
    assert call["host"] == "0.0.0.0"
    assert call["port"] == 8771
    assert call["proxy_headers"] is False
    assert call["forwarded_allow_ips"] == ""


def test_start_logs_the_allowed_host_list(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_context: None,
    uvicorn_calls: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`docker compose logs` is where a stuck user looks next after a refused Host."""
    import likearr.web.server as server_module

    monkeypatch.setenv("LIKEARR_UI_PASSWORD", PASSWORD)
    # `setup_logging` clears the root logger's handlers, including caplog's - a real `start` calls
    # it before `create_app`, so it is turned off here the same way `context_module.setup_logging`
    # is in tests/shell/test_run.py.
    monkeypatch.setattr(server_module, "setup_logging", lambda _verbose: None)

    with caplog.at_level(logging.INFO, logger="likearr.web.app"):
        assert cli.main(["start", "-c", str(config_path)]) == EXIT_OK

    (record,) = [r for r in caplog.records if "LIKEARR_ALLOWED_HOSTS" in r.message]
    assert "testserver" in record.message
    assert "likearr.example.org" in record.message


def test_start_turns_the_scheduler_on(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_context: None,
    uvicorn_calls: list[dict[str, Any]],
) -> None:
    """`likearr start` runs the scheduler; tests turn it off by default so a
    background thread is never running behind a test that never asked for it."""
    import likearr.web.server as server_module
    from likearr.web.app import WebSettings as _WebSettings

    monkeypatch.setenv("LIKEARR_UI_PASSWORD", PASSWORD)
    seen: list[_WebSettings] = []
    real_create_app = server_module.create_app

    def spy(settings: _WebSettings) -> Any:
        seen.append(settings)
        return real_create_app(settings)

    monkeypatch.setattr(server_module, "create_app", spy)

    assert cli.main(["start", "-c", str(config_path)]) == EXIT_OK

    (settings,) = seen
    assert settings.scheduler is True
    assert settings.auto_oidc_warm_up is True
    assert settings.workers == 1
    assert settings.reload is False


def test_start_binds_to_loopback_unless_told_otherwise(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_context: None,
    uvicorn_calls: list[dict[str, Any]],
) -> None:
    monkeypatch.setenv("LIKEARR_UI_PASSWORD", PASSWORD)

    cli.main(["start", "-c", str(config_path)])

    assert uvicorn_calls[0]["host"] == "127.0.0.1"
    assert uvicorn_calls[0]["port"] == 8770


def test_start_with_a_broken_config_is_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], no_context: None
) -> None:
    monkeypatch.setenv("LIKEARR_UI_PASSWORD", PASSWORD)
    path = tmp_path / "config.toml"
    path.write_text("this is not [ valid toml")

    assert cli.main(["start", "-c", str(path)]) == EXIT_ERROR
    assert "config error" in capsys.readouterr().out


def test_start_on_an_empty_data_dir_writes_the_config_and_serves_any_ipv4_address(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    no_context: None,
    uvicorn_calls: list[dict[str, Any]],
) -> None:
    """The README's Compose block - environment variables and an empty `/data` - and
    nothing else. The first start writes config.toml from the example and serves; the next start
    reads that file unchanged."""
    from starlette.testclient import TestClient

    import likearr.web.server as server_module

    monkeypatch.setattr(server_module, "setup_logging", lambda _verbose: None)
    monkeypatch.setenv("LIKEARR_UI_PASSWORD", PASSWORD)
    monkeypatch.setenv("LIKEARR_LIDARR_API_KEY", "compose-start-key")
    monkeypatch.delenv("LIKEARR_ALLOWED_HOSTS")
    data = tmp_path / "data"
    data.mkdir()
    path = data / "config.toml"

    assert cli.main(["start", "-c", str(path)]) == EXIT_OK

    assert "wrote a new config file" in capsys.readouterr().out
    written = path.read_bytes()
    assert written == (Path(__file__).resolve().parents[2] / "deploy" / "config.example.toml").read_bytes()
    # No `with`: the lifespan (scheduler, start-time jobs) stays off; only the routing is exercised.
    app = TestClient(uvicorn_calls[0]["app"])
    assert app.get("/healthz", headers={"Host": "192.168.1.20:8770"}).status_code == 200
    assert app.get("/healthz", headers={"Host": "likearr.example.org"}).status_code == 400

    monkeypatch.setenv("LIKEARR_UI_PASSWORD", PASSWORD)  # `start` takes it out of the environment
    assert cli.main(["start", "-c", str(path)]) == EXIT_OK
    assert "wrote a new config file" not in capsys.readouterr().out
    assert path.read_bytes() == written
    assert len(uvicorn_calls) == 2


def test_start_refuses_a_ui_block_with_a_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], no_context: None
) -> None:
    monkeypatch.setenv("LIKEARR_UI_PASSWORD", PASSWORD)
    path = tmp_path / "config.toml"
    path.write_text(CONFIG.replace("[ui]\n", '[ui]\ncli_command = ""\n'))

    assert cli.main(["start", "-c", str(path)]) == EXIT_ERROR
    assert "[ui] cli_command" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("key", "env"), [("oidc_issuer", "LIKEARR_OIDC_ISSUER"), ("password_login", "LIKEARR_UI_PASSWORD_LOGIN")]
)
def test_start_refuses_a_sign_in_key_in_the_ui_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    no_context: None,
    uvicorn_calls: list[dict[str, Any]],
    key: str,
    env: str,
) -> None:
    monkeypatch.setenv("LIKEARR_UI_PASSWORD", PASSWORD)
    path = tmp_path / "config.toml"
    path.write_text(CONFIG.replace("[ui]\n", f'[ui]\n{key} = "off"\n'))

    assert cli.main(["start", "-c", str(path)]) == EXIT_ERROR
    assert f"set {env}" in capsys.readouterr().out
    assert uvicorn_calls == []


def test_start_refuses_bad_allowed_hosts_naming_the_variable(
    config_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], no_context: None
) -> None:
    monkeypatch.setenv("LIKEARR_UI_PASSWORD", PASSWORD)
    monkeypatch.setenv("LIKEARR_ALLOWED_HOSTS", "likearr.lan:8770")

    assert cli.main(["start", "-c", str(config_path)]) == EXIT_ERROR
    assert "LIKEARR_ALLOWED_HOSTS entries ['likearr.lan:8770']" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("line", "env"),
    [
        ('[lidarr]\nurl = "http://lidarr:8686"\n', "LIKEARR_LIDARR_URL"),
        ('[musicbrainz]\ncontact = "you@example.invalid"\n', "LIKEARR_MUSICBRAINZ_CONTACT"),
        ('[ui]\nallowed_hosts = ["likearr.lan"]\n', "LIKEARR_ALLOWED_HOSTS"),
    ],
)
def test_start_refuses_a_removed_key_naming_its_variable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    no_context: None,
    uvicorn_calls: list[dict[str, Any]],
    line: str,
    env: str,
) -> None:
    """An upgraded install that has not moved its settings yet does not start."""
    monkeypatch.setenv("LIKEARR_UI_PASSWORD", PASSWORD)
    path = tmp_path / "config.toml"
    path.write_text(line)

    assert cli.main(["start", "-c", str(path)]) == EXIT_ERROR
    assert f"set {env} instead" in capsys.readouterr().out
    assert uvicorn_calls == []


def test_start_takes_the_password_out_of_the_environment(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_context: None,
    uvicorn_calls: list[dict[str, Any]],
) -> None:
    # Nothing the server spawns can inherit what the server no longer holds.
    import os

    monkeypatch.setenv("LIKEARR_UI_PASSWORD", PASSWORD)

    cli.main(["start", "-c", str(config_path)])

    assert "LIKEARR_UI_PASSWORD" not in os.environ


# ---------------------------------------------------------------- sign-in methods

OIDC_SECRET = "oidc-client-secret-SENTINEL"

OIDC_ENV = {
    "LIKEARR_OIDC_ISSUER": "https://auth.example.com/application/o/likearr/",
    "LIKEARR_OIDC_CLIENT_ID": "likearr",
    "LIKEARR_OIDC_CLIENT_SECRET": OIDC_SECRET,
    "LIKEARR_OIDC_ALLOWED_GROUPS": "likearr-admins",
}


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """What `start` passed to `serve`, which is not run."""
    import likearr.web.server as server_module

    calls: list[dict[str, Any]] = []

    def fake_serve(config_path: Any, **kwargs: Any) -> int:
        calls.append(kwargs)
        return EXIT_OK

    monkeypatch.setattr(server_module, "serve", fake_serve)
    return calls


def _set_oidc(monkeypatch: pytest.MonkeyPatch, **changes: str | None) -> None:
    for name, value in {**OIDC_ENV, **changes}.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


def _refused(config_path: Path, capsys: pytest.CaptureFixture[str], served: list[dict[str, Any]]) -> str:
    assert cli.main(["start", "-c", str(config_path)]) == EXIT_ERROR
    captured = capsys.readouterr()
    out = captured.out + captured.err
    assert out.startswith("refusing to start: ")
    assert out.count("\n") == 1
    assert OIDC_SECRET not in out
    assert PASSWORD not in out
    assert served == []
    return out


@pytest.mark.parametrize("flag", [None, "", "   ", "on", "ON", " On "])
def test_password_login_is_on_when_the_flag_is_unset_blank_or_on(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_context: None,
    served: list[dict[str, Any]],
    flag: str | None,
) -> None:
    monkeypatch.setenv("LIKEARR_UI_PASSWORD", PASSWORD)
    if flag is not None:
        monkeypatch.setenv("LIKEARR_UI_PASSWORD_LOGIN", flag)

    assert cli.main(["start", "-c", str(config_path)]) == EXIT_OK

    (call,) = served
    assert call["password"] == PASSWORD
    assert call["oidc"] is None


@pytest.mark.parametrize("flag", ["off", "OFF", " OFF ", "Off"])
def test_password_login_off_with_single_sign_on_serves_without_a_password(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_context: None,
    served: list[dict[str, Any]],
    flag: str,
) -> None:
    monkeypatch.setenv("LIKEARR_UI_PASSWORD_LOGIN", flag)
    _set_oidc(monkeypatch)

    assert cli.main(["start", "-c", str(config_path)]) == EXIT_OK

    (call,) = served
    assert call["password"] is None
    assert call["oidc"].issuer == OIDC_ENV["LIKEARR_OIDC_ISSUER"]
    assert call["oidc"].client_secret == OIDC_SECRET


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_password_counts_as_unset_with_password_login_off(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_context: None,
    served: list[dict[str, Any]],
    blank: str,
) -> None:
    """Compose sets an empty env-file line to an empty string."""
    monkeypatch.setenv("LIKEARR_UI_PASSWORD_LOGIN", "off")
    monkeypatch.setenv("LIKEARR_UI_PASSWORD", blank)
    _set_oidc(monkeypatch)

    assert cli.main(["start", "-c", str(config_path)]) == EXIT_OK

    assert served[0]["password"] is None


@pytest.mark.parametrize("flag", ["no", "false", "0", "disabled", "of"])
def test_an_invalid_password_login_flag_refuses_naming_it(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    no_context: None,
    served: list[dict[str, Any]],
    flag: str,
) -> None:
    monkeypatch.setenv("LIKEARR_UI_PASSWORD", PASSWORD)
    monkeypatch.setenv("LIKEARR_UI_PASSWORD_LOGIN", flag)

    out = _refused(config_path, capsys, served)

    assert "LIKEARR_UI_PASSWORD_LOGIN must be on or off" in out


def test_password_login_off_with_a_password_set_refuses_naming_on(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    no_context: None,
    served: list[dict[str, Any]],
) -> None:
    """There is never a password that is set but ignored."""
    monkeypatch.setenv("LIKEARR_UI_PASSWORD_LOGIN", "off")
    monkeypatch.setenv("LIKEARR_UI_PASSWORD", PASSWORD)
    _set_oidc(monkeypatch)

    out = _refused(config_path, capsys, served)

    assert (
        "password login is off but LIKEARR_UI_PASSWORD is set: set LIKEARR_UI_PASSWORD_LOGIN=on to use the "
        "password, or remove it"
    ) in out


def test_password_login_off_without_single_sign_on_refuses(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    no_context: None,
    served: list[dict[str, Any]],
) -> None:
    monkeypatch.setenv("LIKEARR_UI_PASSWORD_LOGIN", "off")

    out = _refused(config_path, capsys, served)

    assert "LIKEARR_UI_PASSWORD_LOGIN is off" in out
    for name in OIDC_ENV:
        assert name in out
    assert "LIKEARR_UI_PASSWORD_LOGIN=on" in out


def test_password_login_on_with_single_sign_on_but_no_password_refuses_pointing_at_off(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    no_context: None,
    served: list[dict[str, Any]],
) -> None:
    """The half-done switch: an install moving to single sign-on deleted the password only."""
    _set_oidc(monkeypatch)

    out = _refused(config_path, capsys, served)

    assert "LIKEARR_UI_PASSWORD is not set, and the web UI never runs without a password" in out
    assert "or set LIKEARR_UI_PASSWORD_LOGIN=off for single sign-on only" in out


def test_no_password_without_single_sign_on_does_not_suggest_turning_password_login_off(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    no_context: None,
    served: list[dict[str, Any]],
) -> None:
    out = _refused(config_path, capsys, served)

    assert "LIKEARR_UI_PASSWORD_LOGIN" not in out


def test_a_short_password_refuses_even_with_single_sign_on(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    no_context: None,
    served: list[dict[str, Any]],
) -> None:
    monkeypatch.setenv("LIKEARR_UI_PASSWORD", "Kw7vRbX2pLm9tQs")  # gitleaks:allow (a test value)
    _set_oidc(monkeypatch)

    out = _refused(config_path, capsys, served)

    assert "LIKEARR_UI_PASSWORD is 15 characters; use at least 16" in out


def test_both_sign_in_methods_pass_through(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_context: None,
    served: list[dict[str, Any]],
) -> None:
    monkeypatch.setenv("LIKEARR_UI_PASSWORD", PASSWORD)
    _set_oidc(monkeypatch, LIKEARR_OIDC_PROVIDER_NAME="Authentik")

    assert cli.main(["start", "-c", str(config_path)]) == EXIT_OK

    (call,) = served
    assert call["password"] == PASSWORD
    assert call["oidc"].provider_name == "Authentik"
    assert call["oidc"].allowed_groups == ("likearr-admins",)


@pytest.mark.parametrize(
    ("changes", "named"),
    [
        ({"LIKEARR_OIDC_CLIENT_SECRET": None}, "LIKEARR_OIDC_CLIENT_SECRET"),
        ({"LIKEARR_OIDC_ISSUER": None, "LIKEARR_OIDC_CLIENT_ID": None}, "LIKEARR_OIDC_ISSUER, LIKEARR_OIDC_CLIENT_ID"),
        ({"LIKEARR_OIDC_ALLOWED_GROUPS": ""}, "LIKEARR_OIDC_ALLOWED_GROUPS"),
        ({"LIKEARR_OIDC_ISSUER": "http://auth.example.com/"}, "LIKEARR_OIDC_ISSUER must be"),
        (
            {"LIKEARR_OIDC_ISSUER": "https://auth.example.com/.well-known/openid-configuration"},
            "LIKEARR_OIDC_ISSUER looks like a discovery URL",
        ),
        ({"LIKEARR_OIDC_ALLOWED_GROUPS": "*,admins"}, "LIKEARR_OIDC_ALLOWED_GROUPS must be"),
        ({"LIKEARR_OIDC_PROVIDER_NAME": "x" * 41}, "LIKEARR_OIDC_PROVIDER_NAME must be"),
    ],
)
def test_malformed_single_sign_on_settings_refuse(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    no_context: None,
    served: list[dict[str, Any]],
    changes: dict[str, str | None],
    named: str,
) -> None:
    import os

    monkeypatch.setenv("LIKEARR_UI_PASSWORD", PASSWORD)
    _set_oidc(monkeypatch, **changes)

    out = _refused(config_path, capsys, served)

    assert named in out
    assert "LIKEARR_OIDC_CLIENT_SECRET" not in os.environ


@pytest.mark.parametrize("flag", ["on", "nonsense"])
def test_start_takes_the_client_secret_out_of_the_environment(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_context: None,
    served: list[dict[str, Any]],
    flag: str,
) -> None:
    """Whether it starts or refuses, nothing it spawns can inherit the secret."""
    import os

    monkeypatch.setenv("LIKEARR_UI_PASSWORD", PASSWORD)
    monkeypatch.setenv("LIKEARR_UI_PASSWORD_LOGIN", flag)
    _set_oidc(monkeypatch)

    cli.main(["start", "-c", str(config_path)])

    assert "LIKEARR_OIDC_CLIENT_SECRET" not in os.environ
    assert "LIKEARR_UI_PASSWORD" not in os.environ


def test_single_sign_on_only_without_a_public_url_refuses_to_start(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    no_context: None,
    uvicorn_calls: list[dict[str, Any]],
) -> None:
    """A fresh install that is single sign-on only has to add `public_url` to the file by hand."""
    monkeypatch.setenv("LIKEARR_UI_PASSWORD_LOGIN", "off")
    _set_oidc(monkeypatch)

    assert cli.main(["start", "-c", str(config_path)]) == EXIT_ERROR

    out = capsys.readouterr().out
    assert "single sign-on needs [ui] public_url" in out
    assert str(config_path) in out
    assert OIDC_SECRET not in out
    assert uvicorn_calls == []


def test_single_sign_on_only_with_a_public_url_it_answers_to_serves(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_context: None,
    uvicorn_calls: list[dict[str, Any]],
) -> None:
    import likearr.web.server as server_module

    monkeypatch.setattr(server_module, "setup_logging", lambda _verbose: None)
    monkeypatch.setenv("LIKEARR_UI_PASSWORD_LOGIN", "off")
    monkeypatch.setenv("LIKEARR_ALLOWED_HOSTS", "likearr.example.com")
    _set_oidc(monkeypatch)
    path = tmp_path / "config.toml"
    path.write_text(CONFIG.replace("[ui]\n", '[ui]\npublic_url = "https://likearr.example.com"\n'))

    assert cli.main(["start", "-c", str(path)]) == EXIT_OK

    assert len(uvicorn_calls) == 1
