"""Private terminal entry with fake Docker/systemd processes and synthetic data only."""

import io
import json
import os
import re
import runpy
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app.ops_private import Command, main
from deploy.operations import credentials, display, menu, secure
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
        "schema": "0022",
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
            return b"1" * 64 + b"\tapi\t" + bytes(root) + b"\n"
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
        patch("builtins.input", side_effect=("3", "2", "2", "YES", "0", "8", "0", "0")),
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
        "Stop sales" in visible
        and "Help - deploy" in visible
        and "synthetic" not in visible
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
        patch("builtins.input", side_effect=("2", "1", "3", "1", "2", "YES")),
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
        assert "private" not in text and "\x1b" not in text and "Bot stopped" in text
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
    ready = {
        **status(),
        "ready": True,
        "reasons": [],
        "products": {"stars": [], "premium": ["rate"]},
        "policy_revision": 17,
    }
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
        patch.object(Host, "snapshot", return_value=display.Snapshot()),
        patch("builtins.input", return_value="0"),
    ):
        monkeypatch.setenv("SUDO_UID", "114")
        assert menu.main() == 1
        monkeypatch.setenv("SUDO_UID", "113")
        assert menu.main() == 0
        assert "Settings" not in capsys.readouterr().out
        monkeypatch.setenv("SUDO_UID", "112")
        assert menu.main() == 0
        assert "Settings" in capsys.readouterr().out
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


def test_local_snapshot_bounded_and_read_only(host: Host) -> None:
    processes = (
        b'{"Project":"isolated","Service":"bot","State":"running"}\n'
        b'{"Project":"isolated","Service":"postgres","State":"running","Health":"healthy"}\n'
    )
    for data, expected in [
        (b"test|23|1", display.Snapshot("running", "test", 23, 1)),
        (b"test|23|1\nprivate\x1b[31m", display.Snapshot("running")),
        (b"private|23|1", display.Snapshot("running")),
    ]:
        with patch(
            "deploy.operations.host.run",
            side_effect=[b"1" * 64 + b"\tapi\t" + bytes(host.root), processes, data],
        ) as read:
            assert host.snapshot() == expected
            assert sum(call.kwargs["timeout"] for call in read.call_args_list) <= 2
            assert all("run" not in call.args[1] for call in read.call_args_list)
            assert b"BEGIN READ ONLY" in read.call_args.kwargs["data"]
    with patch("deploy.operations.host.run", side_effect=Unavailable):
        assert host.snapshot() == display.Snapshot()


@pytest.mark.parametrize("columns", [40, 80])
def test_ansi_and_plain_layout(monkeypatch: pytest.MonkeyPatch, columns: int) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    data = display.Snapshot("running", "test", 3, 1)
    with (
        patch("sys.stdout.isatty", return_value=True),
        patch("sys.stdout.fileno", return_value=1),
        patch("os.get_terminal_size", return_value=os.terminal_size((columns, 24))),
    ):
        view = display.screen()
        home = view.home(True, data)
        controls = view.services(data)
        assert "\x1b[" in home and "\x1b[" in controls
        for content in (home, controls, view.home(False, data)):
            lines = re.sub(r"\x1b\[[0-9;]*m", "", content).splitlines()
            assert len(lines) < 24 and all(len(line) < columns for line in lines)
            assert all(line.isascii() for line in lines)
        assert all(title in home for title, _, _ in display.HOME.values())
        assert all(
            label in home
            for label in ("Running", "Test only", "3 waiting", "1 to check")
        )
        assert "Start bot" in controls and "Stop bot" in controls
        monkeypatch.setenv("NO_COLOR", "")
        assert "\x1b" not in display.screen().home(True, data)
        monkeypatch.delenv("NO_COLOR")
        monkeypatch.setenv("TERM", "dumb")
        assert "\x1b" not in display.screen().services(data)


def test_observer_retries_and_refreshes_without_writes(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    with (
        patch.object(Host, "snapshot", return_value=display.Snapshot()) as refresh,
        patch.object(Host, "operate") as prohibited,
        patch("builtins.input", side_effect=["2", "5", "6", "R", "0"]),
    ):
        menu.console(replace(host, owner=False))
    assert not prohibited.called and refresh.call_count == 2
    visible = capsys.readouterr().out
    assert visible.count("Choose a key shown above.") == 3
    assert "OBSERVER" in visible and "Unknown" in visible
    assert "Settings" not in visible and "Backups" not in visible


def test_direct_bot_controls_require_explicit_confirmation(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    with (
        patch.object(Host, "snapshot", return_value=display.Snapshot()),
        patch.object(Host, "operate") as operate,
        patch("deploy.operations.secure.private_terminal", return_value=True),
        patch(
            "builtins.input",
            side_effect=["2", "2", "2", "", "2", "bad", "1", "1", "YES", "0", "0"],
        ),
    ):
        menu.console(host)
    operate.assert_called_once_with("bot", "start", recreate=True)
    visible = capsys.readouterr().out
    assert "Stop Bot." in visible and "Start Bot." in visible
    assert "cancelled" in (host.state / "events").read_text()


def test_only_ready_product_and_policy_version_confirmed(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    current = {
        **status(),
        "ready": True,
        "reasons": [],
        "products": {"stars": ["rate", "private"], "premium": []},
        "policy_revision": 12,
    }
    saved = {**current, "mode": "limited", "revision": 3}
    with (
        patch.object(Host, "rpc", side_effect=[status(), current, saved]) as command,
        patch("deploy.operations.menu.hidden", return_value="123 456"),
        patch("deploy.operations.secure.private_terminal", return_value=True),
        patch("builtins.input", side_effect=["4", "1", "YES"]),
    ):
        menu.sales(host)
    request = command.call_args.args[1]
    assert request["products"] == ["premium"] and request["policy_revision"] == 12
    visible = capsys.readouterr().out
    assert visible.isascii() and "private" not in visible and "123" not in visible
    assert "Ready now - Premium" in visible and "No fresh TON rate" in visible


@pytest.mark.parametrize(
    ("action", "result"),
    [("status", "active"), ("activate", "activate"), ("revoke", "revoke")],
)
def test_history_and_device_only_show_known_labels(
    host: Host, capsys: pytest.CaptureFixture[str], action: str, result: str
) -> None:
    from app.owner_console import PROMPTS, RESULTS

    prompt = PROMPTS.get(action, "").encode()
    packet = (
        b"private\x1b[31m\r\n" + prompt + b"\r\n" + RESULTS[result].encode() + b"\r\n"
    )

    secure.audit(host.state, "private", "private")
    secure.audit(host.state, "backup_timer", "unconfirmed")
    menu.history(host)
    directory = host.root.parent / "shop-phase5-device"
    with (
        patch.object(Host, "verify_project"),
        patch("deploy.operations.host.private_terminal", return_value=True),
        patch.object(Path, "resolve", return_value=directory),
        patch.object(Path, "stat", return_value=os.stat_result([0o700] + [0] * 9)),
        patch("subprocess.Popen") as launch,
        patch("termios.tcgetattr", return_value=["previous"]),
        patch("termios.tcsetattr") as restore_tty,
        patch("deploy.operations.host.select.select", return_value=([1], [], [])),
        patch(
            "deploy.operations.host.os.read",
            side_effect=[packet[:22], packet[22:], b""],
        ),
    ):
        launch.return_value.__enter__.return_value.wait.return_value = 0
        replace(host, device=True).device_action(action)
    visible = capsys.readouterr().out
    assert visible.isascii() and "\x1b" not in visible and "private" not in visible
    restore_tty.assert_called_once()
    assert "Backup timer" in visible and RESULTS[result] in visible
    if prompt:
        assert PROMPTS[action] in visible


def test_every_submenu_uses_simple_safe_english_at_40_columns(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    from deploy.operations import backup

    with (
        patch("os.get_terminal_size", return_value=os.terminal_size((40, 24))),
        patch("sys.stdout.fileno", return_value=1),
        patch("deploy.operations.secure.private_terminal", return_value=True),
        patch.object(Host, "snapshot", return_value=display.Snapshot()),
        patch.object(Host, "rpc", return_value=status()),
        patch("builtins.input", return_value="0"),
    ):
        secure.atomic(host.root / ".env", b"SHOP_BOT_TOKEN=private-value\n")
        for action in (
            menu.service,
            menu.sales,
            menu.provider,
            menu.device,
            menu.settings,
            menu.environment,
            menu.logs,
        ):
            with pytest.raises(InterruptedError):
                action(host)
        menu.help_page(host)
        menu.backup_menu(host)
        for code in (*menu.ISSUES, "private-value", "متن خام", "\x1b[31m"):
            menu.issue(code)
        for summary in backup._ACTIONS.values():
            assert not secure.confirm(summary)
    visible = capsys.readouterr().out
    assert (
        visible.isascii() and "\x1b" not in visible and "private-value" not in visible
    )
    assert max(map(len, visible.splitlines())) < 40
    assert "Restore in quarantine" in visible and "Check readiness" in visible


def test_preview_uses_current_console_without_live_reads() -> None:
    from scripts.preview_operations import OUTPUT, render

    with patch.object(Host, "snapshot", side_effect=AssertionError):
        assert render() == OUTPUT.read_text(encoding="utf-8")


def test_hidden_device_prompt_flushes_and_returns_to_column_one() -> None:
    output = io.StringIO()
    with (
        patch("sys.stdout", output),
        patch.object(output, "flush") as flush,
        patch(
            "deploy.operations.display.screen", return_value=display.Screen(39, False)
        ),
    ):
        display.say(
            "Type REVOKE to cancel the owner key, sessions and open request.",
            "warn",
            raw_tty=True,
        )
    flush.assert_called_once()
    assert output.getvalue().count("\r\n") == 2


def test_retained_projects_reject_container_substitution(
    host: Host, tmp_path: Path
) -> None:
    from deploy.operations import retained

    base = Path("/home/demo/shop-phase5-ui-abcdef1")
    rows = b"\n".join(
        str(i).encode() * 64 + b"\t" + name.encode() + b"\t/home/demo/old-shop"
        for i, name in enumerate(sorted(retained.SERVICES), 1)
    )
    project = retained.PROJECT
    record = tmp_path / "pin"
    record.write_text(
        json.dumps(
            {
                "root": str(host.root),
                "project": project,
                "retained": {
                    "base": str(base),
                    "services": retained.fingerprints(rows, base),
                },
            }
        )
    )
    with (
        patch("deploy.operations.host.INPUT", record),
        patch("deploy.operations.host.protect"),
    ):
        with patch("deploy.operations.host.run", return_value=rows):
            verify_project(host.root, project)
        for invalid in (
            rows.replace(b"1" * 64, b"a" * 64),
            rows.replace(b"old-shop", b"other-shop"),
            rows + b"\n" + rows,
        ):
            with (
                patch("deploy.operations.host.run", return_value=invalid),
                pytest.raises(Unavailable),
            ):
                verify_project(host.root, project)


def test_retained_env_is_frozen_and_read_only() -> None:
    from hashlib import sha256

    from deploy.operations import retained

    base = Path("/home/demo/shop-phase5-ui-abcdef1")
    raw = b"SHOP_ENVIRONMENT=staging\n"
    with (
        patch.object(retained, "read", return_value=raw),
        patch.object(
            retained, "device", return_value=base.parent / "shop-phase5-device"
        ),
    ):
        with pytest.raises(PermissionError):
            retained.environment(base, 11, "0" * 64, "1" * 40)
        path = retained.environment(base, 11, sha256(raw).hexdigest(), "1" * 40)
        try:
            assert Path(path).read_bytes().startswith(raw)
            with pytest.raises(OSError):
                os.write(int(Path(path).name), b"changed")
        finally:
            os.close(int(Path(path).name))


def test_retained_proxy_start_keeps_the_installed_mount(host: Host) -> None:
    with (
        patch.object(Host, "snapshot", return_value=display.Snapshot()),
        patch.object(Host, "operate") as operate,
        patch("deploy.operations.secure.private_terminal", return_value=True),
        patch("deploy.operations.menu.choose", side_effect=["panel-proxy", "start"]),
        patch("builtins.input", side_effect=["4", "2", "YES"]),
    ):
        menu.service(replace(host, https=True, retained_env="/proc/1/fd/7"))
    operate.assert_called_once_with("panel-proxy", "start", recreate=False)


def test_retained_market_separate_settings_and_service_guards(host: Host) -> None:
    from deploy.operations import retained

    market = replace(host, market=True, retained_env="/proc/1/fd/5")
    path = host.root / "market.env"
    path.write_bytes(b"MARKET_AUTHORITY_PASSWORD=" + b"a" * 64 + b"\n")
    path.chmod(0o600)
    with (
        patch("deploy.operations.host.INPUT", host.root / "install.json"),
        patch("deploy.operations.host.protect"),
    ):
        assert market.compose.count("--env-file") == 2
        approval = host.root / "production.env"
        approval.write_text("SHOP_PRODUCTION_ALLOWED=true\n")
        with pytest.raises(PermissionError):
            _ = market.compose
        approval.write_text(
            "SHOP_ENVIRONMENT=production\nSHOP_PRODUCTION_ALLOWED=true\n"
        )
        assert market.compose.count("--env-file") == 3
        approval.unlink()
        assert str(path) in market.compose and "a" * 64 not in str(market.compose)
        assert "deploy/retained.yaml" in market.compose
        for line in (
            "COMPOSE_FILE=/tmp/bad",
            "SHOP_PRODUCTION_ALLOWED=true",
            "MARKET_FEE_CAP_NANO=0",
            "MARKET_BROKER_PASSWORD=$OTHER",
        ):
            path.write_text(line)
            with pytest.raises(ValueError):
                retained.market_settings(path)
        path.write_bytes(b"")
        with pytest.raises(PermissionError):
            credentials.save(market, b"", "SHOP_DB_PASSWORD", "b" * 64)
        with (
            patch.object(Host, "processes", return_value={"bot": ("running", "")}),
            patch.object(Host, "command"),
            patch.object(credentials, "_codec", return_value=b"encrypted"),
        ):
            credentials.save(market, b"", "MARKET_FEE_CAP_NANO", "123456")
            assert path.read_bytes().strip() == b"MARKET_FEE_CAP_NANO=123456"
            assert not (host.root / ".env").exists()

    db = {"postgres": ("running", "healthy")}
    ready = {**db, "market-authority": ("running", "healthy")}
    both = {**ready, "market-broker": ("running", "healthy")}
    with (
        patch.object(Host, "processes", side_effect=[db, ready, both, both, both]),
        patch.object(Host, "command") as request,
        patch.object(Host, "rpc", return_value={"mode": "test", "pending": 1}),
        patch("deploy.operations.host.run"),
    ):
        with pytest.raises(Unavailable, match="dependencies"):
            market.operate("market-broker", "start")
        market.operate("market-broker", "start")
        assert request.call_count == 1 and request.call_args.args[-1] == "market-broker"
        assert (
            "--no-deps" in request.call_args.args
            and "--no-build" in request.call_args.args
        )
        with pytest.raises(Unavailable, match="dependents"):
            market.operate("market-authority", "stop")
        with pytest.raises(Unavailable, match="pending"):
            market.operate("market-broker", "stop")
        assert request.call_count == 1
    for account in (host, replace(market, owner=False)):
        with pytest.raises(PermissionError):
            account.session("login")
        with pytest.raises(PermissionError):
            account.signer("stop")
        with pytest.raises(PermissionError):
            account.market_inspect()


def test_readiness_explains_funding_without_printing_provider_data(
    capsys: pytest.CaptureFixture[str],
) -> None:
    data = status()
    data.update(
        checks={"phone": False, "card": False, "gateway": False, "deposit": False},
        blockers={
            "phone": ["environment", "template", "test"],
            "card": ["limits"],
            "gateway": ["environment", "private-error", "webhook"],
            "deposit": ["method"],
        },
    )
    assert menu.show(data) == []
    out = capsys.readouterr().out
    assert "private-error" not in out and "private=synthetic" not in out
    assert "SMS is off" in out and "approved SMS template" in out
    assert "Production gateway not selected" in out and "webhook secret" in out
    assert "user limits" in out and "Check card transfer" in out


def test_supply_report_filters_private_text(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    result: dict[str, Any] = {
        "rate": True,
        "rate_toman": "123456.2",
        "rate_at": 1700000000,
        "cost_toman": 0,
        "signing": False,
        "private": "private-user",
    }
    for term in (50, 3, 6, 12):
        result["stars" if term == 50 else f"premium_{term}"] = {
            "units": term,
            "issues": ["session", "private-user"],
            "recipient": "private-user",
        }
    with patch.object(Host, "market_inspect", return_value=result):
        menu.supply(replace(host, market=True))
    out = capsys.readouterr().out
    assert all(
        title in out
        for title in (
            "Stars 50",
            "Premium 3",
            "Premium 6",
            "Premium 12",
            "Signing off",
            "123456.2",
        )
    )
    assert "private-user" not in out


def test_bounded_host_keeps_admin_outside_live_api(host: Host) -> None:
    with (
        patch.object(Host, "processes", return_value={"api": ("running", "healthy")}),
        patch.object(Host, "command", return_value=b'{"ok":true}') as cmd,
    ):
        replace(host, market=True).rpc("sales_admin", {"action": "control"})
        assert cmd.call_args.args[:4] == ("run", "--rm", "--no-deps", "--pull")
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, app.ops_private, app.sales_admin; assert 'aiogram' not in sys.modules",
        ],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        timeout=25,
    )
