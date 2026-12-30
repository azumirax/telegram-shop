"""Linux-only console primitives. Never pass payloads to the audit trail."""

import fcntl
import getpass
import json
import os
import re
import sys
import tempfile
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .display import choose, say


def private_terminal() -> bool:
    return all(stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr))


def hidden(prompt: str) -> str:
    if not private_terminal():
        raise PermissionError
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        say(prompt)
        return getpass.getpass("Hidden input > ")


def confirm(summary: str) -> bool:
    say(summary, "danger")
    return private_terminal() and input("Type YES to confirm > ").strip() == "YES"


def actor() -> int:
    uid = os.environ.get("SUDO_UID", "0")
    if not re.fullmatch(r"[0-9]{1,10}", uid):
        raise PermissionError
    return int(uid)


def atomic(path: Path, data: bytes) -> None:
    """Write a complete private file or leave the old version intact."""
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temp).unlink(missing_ok=True)


@contextmanager
def locked(state: Path) -> Iterator[None]:
    fd = os.open(state / "lock", os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def audit(state: Path, action: str, result: str) -> None:
    if not all(re.fullmatch(r"[a-z][a-z_\-]{0,79}", part) for part in (action, result)):
        raise ValueError
    line = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "actor": actor(),
        "action": action,
        "result": result,
    }
    fd = os.open(
        state / "events", os.O_NOFOLLOW | os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600
    )
    with os.fdopen(fd, "ab", buffering=0) as stream:
        stream.write((json.dumps(line, separators=(",", ":")) + "\n").encode("ascii"))
        os.fsync(fd)


@contextmanager
def change(state: Path, action: str, summary: str) -> Iterator[None]:
    try:
        reason = choose(
            "Why make this change?",
            {
                "setup": "Setup",
                "maintenance": "Maintenance",
                "repair": "Repair",
                "security": "Security",
            },
        )
        if not confirm(summary):
            say("Change cancelled.", "warn")
            raise InterruptedError
    except (InterruptedError, EOFError, KeyboardInterrupt):
        audit(state, action, "cancelled")
        raise
    with locked(state):
        audit(state, action, reason)
        try:
            yield
        except BaseException:
            audit(state, action, "unconfirmed")
            raise
        audit(state, action, "ok")
