"""ارتباط تلگرام فقط در مرز HTTPS قطع می‌شود. کلید age موقت و مستقل است."""

import hashlib
import json
import re
import shutil
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from deploy.operations import backup
from deploy.operations import backup_archive as archive
from deploy.operations import backup_delivery as delivery
from deploy.operations.secure import locked

_NEEDS_AGE = pytest.mark.skipif(
    not shutil.which("age-keygen") or not shutil.which("age"), reason="age"
)
_TARGET = delivery.Destination(
    sender=43, chat=44, token="43:" + "x" * 35, recipient_bot="ReceiverBot"
)


def _keys(base: Path) -> tuple[str, Ed25519PrivateKey]:
    identity = base / "age.key"
    archive.command(["age-keygen", "-o", str(identity)])
    recipient = archive.command(["age-keygen", "-y", str(identity)]).decode().strip()
    return recipient, Ed25519PrivateKey.generate()


def _click(state: Path, *keys: str) -> None:
    with (
        patch("deploy.operations.secure.private_terminal", return_value=True),
        patch("builtins.input", side_effect=(*keys, "0")),
    ):
        backup.menu(state, "isolated", [], state)


def test_menu_schedule_revoke_and_busy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = backup._directory(tmp_path)
    assert "Off" in backup.status(tmp_path)
    with locked(tmp_path):
        _click(tmp_path, "4", "1", "YES")
        assert "Another task" in capsys.readouterr().out
    plan = backup.Schedule(
        recipient="age1" + "a" * 58, sealed="private-credential", send=True
    )
    backup._save(directory, plan)
    _click(tmp_path, "3", "2", "3", "1", "YES", "5", "4", "1", "YES")
    plan = backup._load(directory)
    assert (
        plan.minutes == 180
        and plan.due > time.time()
        and not plan.send
        and plan.keep == 4
    )
    backup.tick(tmp_path, "isolated", [], tmp_path)
    assert backup._load(directory) == plan
    _click(tmp_path, "4", "1", "YES", "8", "4", "YES")
    plan = backup._load(directory)
    assert not (plan.send or plan.sealed or plan.due or plan.minutes)
    audit = (tmp_path / "events").read_text()
    visible = capsys.readouterr().out + audit
    assert "private-credential" not in visible and plan.recipient not in visible
    assert "backup_schedule" in audit and "backup_disable" in audit


def test_failure_reschedules_without_losing_older_backup(tmp_path: Path) -> None:
    directory = backup._directory(tmp_path)
    previous = directory / ("1" * 19 + "-" + "a" * 16 + ".stb")
    previous.write_bytes(b"preserve")
    backup._signer(directory, initialize=True)
    backup._save(
        directory,
        backup.Schedule(recipient="age1" + "a" * 58, minutes=10, due=1, keep=1),
    )
    with (
        patch(
            "deploy.operations.host.run",
            return_value=b"1" * 64 + b"\tpostgres\t" + bytes(tmp_path) + b"\n",
        ),
        patch.object(shutil, "disk_usage", return_value=Mock(free=0)) as capacity,
        pytest.raises(RuntimeError),
    ):
        backup.tick(tmp_path, "isolated", [], tmp_path)
    capacity.assert_called_once_with(directory)
    plan = backup._load(directory)
    assert plan.due > time.time() and plan.result == "failed"
    backup.tick(tmp_path, "isolated", [], tmp_path)
    assert previous.read_bytes() == b"preserve" and plan == backup._load(directory)


class Telegram:
    """پاسخ‌های HTTPS ساختگی با محتوای خود درخواست برای تطبیق سند."""

    def __init__(self, chat: int = 44, timeout: bool = False):
        self.chat = {"id": chat, "type": "private", "username": "ReceiverBot"}
        self.result: dict[str, Any] = {}
        self.parts: dict[str, bytes] = {}
        self.timeout = timeout
        self.status = 200

    def connect(self) -> None:
        pass

    def close(self) -> None:
        pass

    def request(
        self, verb: str, path: str, body: bytes, headers: dict[str, str]
    ) -> None:
        assert verb == "POST"
        if path.endswith("/getMe"):
            self.result = {"id": 43, "is_bot": True}
        elif path.endswith("/getChat"):
            assert json.loads(body) == {"chat_id": 44}
            self.result = self.chat
        else:
            assert path.endswith("/sendDocument")
            assert b'name="chat_id"\r\n\r\n44\r\n' in body
            filename = re.search(rb'filename="([^"]+)"', body)
            assert filename
            name = filename.group(1).decode()
            end = (
                b"\r\n--" + headers["Content-Type"].split("=")[-1].encode() + b"--\r\n"
            )
            data = body.split(b"application/octet-stream\r\n\r\n", 1)[1].removesuffix(
                end
            )
            self.parts[name] = data
            if self.timeout:
                raise TimeoutError
            self.result = {
                "chat": self.chat,
                "message_id": len(self.parts),
                "document": {"file_size": len(data), "file_name": name},
            }

    def getresponse(self) -> "Telegram":
        return self

    def read(self, limit: int) -> bytes:
        return json.dumps({"ok": True, "result": self.result}).encode()


def test_rate_limit_and_disconnection_are_bounded() -> None:
    network = Mock()
    network.getresponse.return_value.status = 429
    network.getresponse.return_value.read.return_value = (
        b'{"ok":false,"parameters":{"retry_after":1}}'
    )
    with (
        patch.object(delivery, "HTTPSConnection", return_value=network),
        patch.object(time, "sleep"),
        pytest.raises(ValueError),
    ):
        delivery._validate(_TARGET)
    assert network.request.call_count == 3


@_NEEDS_AGE
def test_receipt_integrity_and_pinned_destination(tmp_path: Path) -> None:
    recipient, key = _keys(tmp_path)
    public = key.public_key().public_bytes_raw()
    encrypted = archive.command(["age", "-r", recipient], b"inert synthetic content")
    digest = hashlib.sha256(encrypted).digest()
    path = tmp_path / ("1" * 19 + "-" + digest.hex()[:16] + ".stb")
    blob = encrypted + key.sign(archive._TAG + digest)
    path.write_bytes(blob)
    wrong = Telegram(chat=45)
    with (
        patch.object(delivery, "HTTPSConnection", return_value=wrong),
        pytest.raises(ValueError),
    ):
        delivery.deliver(_TARGET, path, public)
    assert not wrong.parts
    uncertain = Telegram(timeout=True)
    with (
        patch.object(delivery, "HTTPSConnection", return_value=uncertain),
        pytest.raises(TimeoutError),
    ):
        delivery.deliver(_TARGET, path, public)
    assert len(uncertain.parts) == 1
    telegram = Telegram()
    with (
        patch.object(delivery, "HTTPSConnection", return_value=telegram),
        patch.object(delivery, "_PART", 80),
    ):
        delivery.deliver(_TARGET, path, public)
    assert len(telegram.parts) > 1
    parts = tmp_path / "parts"
    parts.mkdir()
    for name, data in telegram.parts.items():
        (parts / name).write_bytes(data)
    with archive._source(tmp_path) as assembled:
        assert archive.verify(assembled, public) == len(encrypted)
        assert assembled.read() == blob
    fragment = next(parts.iterdir())
    fragment.write_bytes(b"bad")
    with pytest.raises(ValueError), archive._source(tmp_path):
        pytest.fail()
    fragment.unlink()
    with pytest.raises(ValueError), archive._source(tmp_path):
        pytest.fail()
    path.write_bytes(blob[:-1])
    with (
        patch.object(delivery, "HTTPSConnection") as forbidden,
        pytest.raises(InvalidSignature),
    ):
        delivery.deliver(_TARGET, path, public)
    forbidden.assert_not_called()


@_NEEDS_AGE
def test_independent_key_setup_stays_private(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    recipient, _ = _keys(tmp_path)
    with patch.object(backup, "hidden", return_value=recipient):
        _click(tmp_path, "1", "1", "YES")
    folder = tmp_path / "backups"
    assert not (folder / "signing.key").stat().st_mode & 0o077
    assert (folder / "signing.pub").stat().st_size == 32
    assert backup._load(folder) == backup.Schedule(recipient=recipient)
    assert recipient not in capsys.readouterr().out + (tmp_path / "events").read_text()


def test_confirm_exact_backup_interval_and_target_before_writing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = backup._directory(tmp_path)
    plan = backup.Schedule(recipient="age1" + "a" * 58)
    backup._save(directory, plan)
    _click(tmp_path, "3", "2", "0x3", "3", "1", "")
    with (
        patch(
            "deploy.operations.backup.hidden",
            side_effect=["123:" + "x" * 35, "123", "456", "457"],
        ),
        patch("deploy.operations.backup._protect") as seal,
    ):
        _click(tmp_path, "6", "1")
    seal.assert_not_called()
    assert backup._load(directory) == plan
    output = capsys.readouterr().out
    assert "180 minutes" in output and output.isascii() and "456" not in output
