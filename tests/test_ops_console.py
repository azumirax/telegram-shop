"""Private terminal entry with fake Docker/systemd processes and synthetic data only."""

import io
import json
import runpy
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app.ops_private import Command, main
from deploy.operations import credentials, menu, secure
from deploy.operations.host import Host, Unavailable, verify_project


@pytest.fixture
def host(tmp_path: Path) -> Host:
    state = tmp_path / "private"
    state.mkdir(mode=0o700)
    return Host(tmp_path, state, "isolated", True, False, False)


def status() -> dict[str, object]:
    return {
        "ok": True,
        "mode": "test",
        "grant_manager": False,
        "revision": 2,
        "ready": False,
        "pending": 1,
        "queued": 3,
        "audience_count": 0,
        "quarantine": False,
        "schema": "0020",
        "reasons": ["موجودی کافی نیست", "private=synthetic"],
    }


def test_offline_menu_stops_without_restarting_api(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[list[str]] = []
    stdin: list[dict[str, Any]] = []

    def process(root: Path, args: list[str], **kwargs: Any) -> bytes:
        assert root == host.root
        calls.append(args)
        if args[1] == "ps":
            return bytes(root) + b"\n"
        if "ps" in args:
            return b'{"Project":"isolated","Service":"api","State":"exited"}\n'
        assert args[-1] == "app.sales_admin"
        data = json.loads(kwargs["data"])
        stdin.append(data)
        result = status()
        if data["action"] == "set":
            result.update(mode="stopped", revision=3)
        return json.dumps(result).encode()

    with (
        patch("deploy.operations.host.run", side_effect=process),
        patch("deploy.operations.secure.private_terminal", return_value=True),
        patch("builtins.input", side_effect=("2", "2", "2", "تایید", "5", "0")),
    ):
        menu.console(host)
    assert stdin == [
        {"action": "control"},
        {
            "action": "set",
            "mode": "stopped",
            "revision": 2,
            "audience": [],
            "grant_manager": False,
            "confirmed": True,
        },
    ]
    assert all(
        "run" in args and "--no-deps" in args and "-T" in args
        for args in calls
        if "app.sales_admin" in args
    )
    visible = capsys.readouterr().out
    assert (
        "توقف فروش" in visible and "راهنمای" in visible and "synthetic" not in visible
    )
    assert "sales_stopped" in (host.state / "events").read_text()


def test_readonly_account_and_other_project_fail_closed(host: Host) -> None:
    observer = replace(host, owner=False)
    with patch("deploy.operations.host.run") as call, pytest.raises(PermissionError):
        observer.operate("bot", "restart")
    assert not call.called
    with pytest.raises(PermissionError):
        observer.rpc("sales_admin", {"action": "set"})
    with pytest.raises(PermissionError):
        observer.rpc("ops_private", {"action": "status"})
    with pytest.raises(PermissionError):
        menu.backup_menu(observer)
    with pytest.raises(ValueError):
        host.operate("bot&&other", "restart")
    with pytest.raises(ValueError):
        host.operate("market-broker", "start")
    with (
        patch("deploy.operations.host.run", return_value=b"/opt/other\n"),
        pytest.raises(Unavailable),
    ):
        verify_project(host.root, host.project)


def test_dependencies_grace_period_and_postcheck(host: Host) -> None:
    with (
        patch.object(Host, "processes", return_value={"bot": ("running", "")}),
        pytest.raises(Unavailable),
    ):
        host.operate("api", "stop")
    with (
        patch.object(Host, "processes", return_value={"api": ("running", "starting")}),
        pytest.raises(Unavailable),
    ):
        host.operate("bot", "start")
    with (
        patch.object(
            Host,
            "processes",
            side_effect=[{"bot": ("running", "")}, {"bot": ("exited", "")}],
        ),
        patch.object(Host, "rpc", return_value={"mode": "stopped"}),
        patch.object(Host, "command") as call,
    ):
        host.operate("bot", "stop")
    call.assert_called_once_with("stop", "--timeout", "90", "bot", timeout=110)


def test_private_value_never_in_argv_history_or_error(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    value = "whsec_synthetic"
    status_row = {"ok": True, "revision": 1, "enabled": True, "configured": True}
    updated = {**status_row, "revision": 2, "enabled": False}
    with (
        patch.object(Host, "processes", return_value={"api": ("running", "healthy")}),
        patch.object(
            Host, "command", side_effect=[json.dumps(status_row), json.dumps(updated)]
        ) as call,
        patch("deploy.operations.secure.private_terminal", return_value=True),
        patch("deploy.operations.menu.hidden", return_value=value),
        patch("builtins.input", side_effect=("2", "1", "3", "1", "2", "تایید")),
    ):
        menu.provider(host)
    assert value not in repr(call.call_args.args)
    assert call.call_args.args[:2] == ("exec", "-T")
    payload = Command.model_validate_json(call.call_args.kwargs["data"])
    assert payload.value and payload.value.get_secret_value() == value
    assert value not in repr(payload)
    assert main(io.BytesIO(b'{"value":"whsec_synthetic"}')) == 1
    assert value not in (host.state / "events").read_text() + capsys.readouterr().out
    with pytest.raises(ValidationError):
        Command.model_validate({**payload.model_dump(), "confirmed": False})


def test_live_logs_whitelist_and_concurrency(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    lines = (
        b"2026-01-02T00:00:00.1Z INFO private\n"
        b"2026-01-02T00:00:01.1Z ERROR bot_stopped token=private\x1b[31m\n"
    )
    with (
        patch.object(Host, "command", return_value=lines),
        patch("deploy.operations.host.time.sleep", side_effect=KeyboardInterrupt),
    ):
        events = host.events("bot", "5m", "error", follow=True)
        text = next(events)
        assert "private" not in text and "\x1b" not in text and "متوقف شد" in text
        with pytest.raises(KeyboardInterrupt):
            next(events)
    with (
        secure.locked(host.state),
        pytest.raises(BlockingIOError),
        secure.locked(host.state),
    ):
        pytest.fail()
    with pytest.raises(ValueError):
        secure.audit(host.state, "dangerous/\n", "ok")
    with (
        patch("deploy.operations.secure.private_terminal", return_value=False),
        pytest.raises(PermissionError),
    ):
        secure.hidden("input")
    menu.show(status())
    assert "private" not in capsys.readouterr().out


def test_settings_new_version_and_rollback_on_failed_validation(host: Host) -> None:
    path = host.root / ".env"
    old = b"SHOP_ENVIRONMENT=test\nSHOP_OWNER_ID=987\n"
    secure.atomic(path, old)
    value = "123456:" + "t" * 35

    def crypt(target: Host, mode: str, data: bytes) -> bytes:
        return bytes(255 - x for x in data)

    with (
        patch.object(Host, "processes", return_value={"bot": ("exited", "")}),
        patch("deploy.operations.credentials._codec", side_effect=crypt),
        patch.object(Host, "command") as check,
    ):
        credentials.save(host, old, "SHOP_BOT_TOKEN", value)
        assert path.stat().st_mode & 0o777 == 0o600
        assert value.encode() not in (host.state / "previous.cred").read_bytes()
        assert credentials.revision(host) == 1
        assert credentials.rollback_key(host) == "SHOP_BOT_TOKEN"
        with pytest.raises(ValueError):
            credentials.save(host, old, "SHOP_BOT_TOKEN", "", revoke=True)
        current = path.read_bytes()
        credentials.save(host, current, "SHOP_BOT_TOKEN", "", revoke=True)
        assert value not in path.read_text()
        credentials.save(host, path.read_bytes(), "SHOP_BOT_TOKEN", "", restore=True)
        assert path.read_bytes() == current
        check.side_effect = Unavailable
        with pytest.raises(Unavailable):
            credentials.save(host, current, "SHOP_BOT_TOKEN", "", revoke=True)
        assert path.read_bytes() == current
        assert value not in repr(check.call_args_list)
    with pytest.raises(PermissionError):
        credentials.encode(
            "SHOP_OWNER_ID", "123", {"SHOP_OWNER_ID": "456"}, revoke=False
        )
    with pytest.raises(ValueError):
        credentials.encode(
            "SHOP_BOT_TOKEN", value + "\nSHOP_PRODUCTION_ALLOWED=true", {}, revoke=False
        )


def test_no_raw_subprocess_failure_or_credential_output(host: Host) -> None:
    with (
        patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess([], 1, b"private", b"private"),
        ),
        pytest.raises(Unavailable) as caught,
    ):
        host.command("ps")
    assert "private" not in str(caught.value)


def test_owner_must_confirm_exact_restricted_audience(host: Host) -> None:
    ready = {**status(), "ready": True, "reasons": []}
    with (
        patch.object(Host, "rpc", return_value=ready) as command,
        patch("builtins.input", return_value="4"),
        patch("deploy.operations.menu.hidden", side_effect=["111 222", "111 333"]),
        pytest.raises(ValueError),
    ):
        menu.sales(host)
    assert command.call_count == 2
    assert all(call.args[1]["action"] != "set" for call in command.call_args_list)


def test_interrupted_change_blocks_start_until_reconciled(host: Host) -> None:
    path = host.root / ".env"
    secure.atomic(path, b"SHOP_ENVIRONMENT=test\n")
    original = secure.atomic

    def interrupt(target: Path, data: bytes) -> None:
        original(target, data)
        if target == path:
            raise KeyboardInterrupt

    with (
        patch.object(Host, "processes", return_value={}),
        patch("deploy.operations.credentials._codec", return_value=b"synthetic"),
        patch("deploy.operations.credentials.atomic", side_effect=interrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        credentials.save(host, path.read_bytes(), "SHOP_OWNER_USERNAME", "operator")
    assert (host.state / "pending").exists()
    with pytest.raises(Unavailable):
        host.operate("api", "start")
    with (
        patch.object(Host, "processes", return_value={}),
        patch.object(Host, "command"),
    ):
        credentials.resume(host)
    assert not (host.state / "pending").exists()


def test_entry_checks_real_os_role_and_sanitises_menu(
    host: Host, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = host.root / "install.json"
    config.write_text(
        json.dumps(
            {
                "root": str(host.root),
                "project": host.project,
                "https": False,
                "market": False,
                "device": False,
                "owner": 112,
                "observer": 113,
            }
        )
    )
    monkeypatch.chdir(host.root)
    with (
        patch("deploy.operations.host.INPUT", config),
        patch("deploy.operations.host.STATE", host.state),
        patch("deploy.operations.host.protect"),
        patch("deploy.operations.host.private_terminal", return_value=True),
        patch("os.geteuid", return_value=0),
        patch("os.umask"),
        patch("resource.setrlimit"),
        patch("builtins.input", return_value="0"),
    ):
        monkeypatch.setenv("SUDO_UID", "114")
        assert menu.main() == 1
        monkeypatch.setenv("SUDO_UID", "113")
        assert menu.main() == 0
        assert "تنظیمات محرمانه" not in capsys.readouterr().out
        monkeypatch.setenv("SUDO_UID", "112")
        assert menu.main() == 0
        assert "تنظیمات محرمانه" in capsys.readouterr().out
        assert '"actor":112' in (host.state / "events").read_text()


def test_maintenance_commands_keep_database_password_in_stdin(host: Host) -> None:
    token = "a" * 64
    with patch.object(Host, "command") as invoke:
        credentials._database(host, "SHOP_DB_PASSWORD", token)
    assert invoke.call_count == 2
    for call in invoke.call_args_list:
        assert token not in repr(call.args)
        assert call.kwargs["data"].decode().strip().splitlines()[0] == token
    assert r"\password shop" in invoke.call_args_list[0].args


def test_market_roles_need_dedicated_setup_and_revocation(host: Host) -> None:
    market = replace(host, market=True)
    key = "MARKET_AUTHORITY_PASSWORD"
    with (
        patch.object(Host, "command", return_value=b"") as denied,
        pytest.raises(Unavailable),
    ):
        credentials._database(market, key, "b" * 64)
    assert denied.call_count == 1
    with patch.object(Host, "command", side_effect=[b"f", b"", b"1"]) as registration:
        credentials._database(market, key, "b" * 64)
    assert "ALTER ROLE market_authority LOGIN" in registration.call_args_list[1].args
    with patch.object(Host, "command", side_effect=[b"t", b"", b"f"]) as revocation:
        credentials._database(market, key, "")
    assert (
        "ALTER ROLE market_authority NOLOGIN PASSWORD NULL"
        in revocation.call_args_list[1].args
    )
    assert (
        "compose.market.yaml" in market.compose
        and "compose.market.yaml" not in host.compose
    )


def test_private_timer_must_be_able_to_access_python() -> None:
    installer = Path(__file__).resolve().parents[1] / "scripts/install-operations.py"
    check = runpy.run_path(str(installer))["check_interpreter"]
    path = Path("/opt/fixture/.venv/bin/python")
    with (
        patch.object(Path, "resolve", return_value=Path("/root/.local/python")),
        pytest.raises(PermissionError),
    ):
        check(path)
    with patch.object(Path, "resolve", return_value=Path("/usr/bin/python3.12")):
        check(path)
