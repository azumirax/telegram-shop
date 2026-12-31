"""Private host credentials. Plaintext stays in memory and the existing private .env."""

import hashlib
import hmac
import json
import re
from pathlib import Path

from app.passwords import hash_password

from .host import Host, Unavailable, run
from .secure import atomic

LABELS = {
    "SHOP_BOT_TOKEN": "Bot token",
    "SHOP_BOT_USERNAME": "Bot username",
    "SHOP_OWNER_USERNAME": "Owner login",
    "SHOP_OWNER_HASH": "Owner password",
    "SHOP_MANAGER_USERNAME": "Manager login",
    "SHOP_MANAGER_HASH": "Manager password",
    "SHOP_OWNER_ID": "Initial owner ID",
    "SHOP_MANAGER_ID": "Initial manager ID",
    "SHOP_DATA_KEY": "Initial data key",
    "SHOP_PHONE_SECRET": "Initial phone key",
    "SHOP_DB_PASSWORD": "App database password",
    "POSTGRES_PASSWORD": "Database admin password",
    "SHOP_REDIS_PASSWORD": "Cache password",
    "MARKET_BROKER_PASSWORD": "Broker database password",
    "MARKET_AUTHORITY_PASSWORD": "Authority database password",
    "MARKET_FEE_CAP_NANO": "Network fee limit (nanoton)",
}
DATABASE = {
    "MARKET_BROKER_PASSWORD": "market_broker",
    "MARKET_AUTHORITY_PASSWORD": "market_authority",
    "POSTGRES_PASSWORD": "postgres",
    "SHOP_DB_PASSWORD": "shop",
}
BOOTSTRAP = {"SHOP_OWNER_ID", "SHOP_MANAGER_ID", "SHOP_DATA_KEY", "SHOP_PHONE_SECRET"}
REVOCABLE = {
    k
    for k in LABELS
    if k.endswith(("_HASH", "_USERNAME", "_TOKEN")) or k.startswith("MARKET_")
}
ASSIGN = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")


def read(path: Path) -> tuple[bytes, dict[str, str]]:
    raw = path.read_bytes()
    values: dict[str, str] = {}
    for line in raw.decode().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = ASSIGN.fullmatch(line)
        if not match or match[1] in values:
            raise ValueError
        key, value = match.groups()
        if value[:1] in ("'", '"'):
            if len(value) < 2 or value[-1] != value[0]:
                raise ValueError
            value = value[1:-1]
        if key in LABELS and re.search(r"[#\s$\\'\"]", value):
            raise ValueError
        values[key] = value
    return raw, values


def encode(key: str, raw: str, values: dict[str, str], *, revoke: bool) -> str:
    if key not in LABELS:
        raise ValueError
    if revoke:
        if key not in REVOCABLE or raw or not values.get(key):
            raise ValueError
        return ""
    if key in BOOTSTRAP and values.get(key) not in (None, "", "0"):
        raise PermissionError
    if key.endswith("_HASH"):
        if not 14 <= len(raw) <= 128 or not raw.strip():
            raise ValueError
        return hash_password(raw)
    if key.endswith("_ID"):
        if not re.fullmatch(r"[1-9][0-9]{0,15}", raw) or int(raw) >= 2**52:
            raise ValueError
    elif key == "MARKET_FEE_CAP_NANO":
        if not re.fullmatch(r"[1-9][0-9]{0,18}", raw) or int(raw) >= 2**63:
            raise ValueError
    elif key == "SHOP_BOT_TOKEN":
        if not re.fullmatch(r"[1-9][0-9]{4,15}:[A-Za-z0-9_-]{30,128}", raw):
            raise ValueError
    elif key == "SHOP_BOT_USERNAME":
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", raw):
            raise ValueError
    elif key.endswith("_USERNAME"):
        if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", raw):
            raise ValueError
    elif not re.fullmatch("[0-9a-f]{64}", raw):
        raise ValueError
    if any(raw == values.get(name) for name in LABELS):
        raise ValueError
    return raw


def replace(source: bytes, key: str, value: str) -> bytes:
    lines = source.decode().splitlines(keepends=True)
    for i, line in enumerate(lines):
        if line.startswith(key + "="):
            lines[i] = key + "=" + value + "\n"
            break
    else:
        lines.append("\n" + key + "=" + value + "\n")
    return "".join(lines).encode()


def _codec(host: Host, mode: str, data: bytes) -> bytes:
    return run(
        host.root,
        ["/usr/bin/systemd-creds", "--name=starino-previous", mode, "-", "-"],
        data=data,
    )


_PSQL = (
    "exec",
    "-T",
    "-u",
    "postgres",
    "postgres",
    "psql",
    "-X",
    "-q",
    "-v",
    "ON_ERROR_STOP=1",
    "-d",
    "shop",
)


def _market_check(host: Host, key: str, *, enabled: bool | None = None) -> None:
    if not host.market or not key.startswith("MARKET_"):
        raise PermissionError
    role = DATABASE[key]
    # Only a restricted role that has been provisioned on the customer database.
    query = f"""
      SELECT rolcanlogin FROM pg_roles r WHERE rolname='{role}'
        AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
        AND NOT EXISTS (SELECT FROM pg_auth_members m WHERE m.member=r.oid)
        AND NOT EXISTS (SELECT FROM pg_stat_activity WHERE usename='{role}')
        AND to_regclass('shop.fragment_owner_scope') IS NULL
        AND to_regclass('shop.sales_control') IS NOT NULL
        AND has_table_privilege(r.oid,'shop.sales_control','SELECT')
    """
    result = host.command(*_PSQL, "-U", "postgres", "-At", "-c", query).strip()
    if result not in (b"t", b"f") or (
        enabled is not None and (result == b"t") != enabled
    ):
        raise Unavailable


def _database(host: Host, key: str, value: str) -> None:
    role = DATABASE[key]
    admin = (*_PSQL, "-U", "postgres")
    market = key.startswith("MARKET_")
    if market:
        _market_check(host, key)
        if not value:
            host.command(*admin, "-c", f"ALTER ROLE {role} NOLOGIN PASSWORD NULL")
            _market_check(host, key, enabled=False)
            return
    if not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError
    # psql hashes locally using the server's password_encryption. No ALTER statement with raw text.
    login = ("-c", f"ALTER ROLE {role} LOGIN") if market else ()
    host.command(
        *admin,
        "--single-transaction",
        "-c",
        r"\password " + role,
        *login,
        data=(value + "\n").encode() * 2,
    )
    host.command(
        *_PSQL,
        "-h",
        "127.0.0.1",
        "-U",
        role,
        "-W",
        "-c",
        "SELECT 1",
        data=(value + "\n").encode(),
    )


def _apply(host: Host, key: str, value: str) -> None:
    if key in DATABASE:
        _database(host, key, value)
    elif key == "SHOP_REDIS_PASSWORD":
        host.command(
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            "--wait",
            "--wait-timeout",
            "60",
            "redis",
            timeout=90,
        )
        if host.processes().get("redis") != ("running", "healthy"):
            raise Unavailable


def revision(host: Host) -> int:
    file = host.state / "generation"
    return int(file.read_text()) if file.exists() else 0


def rollback_key(host: Host) -> str:
    host.require_owner()
    path = host.state / "previous.cred"
    if not path.exists():
        return ""
    item = json.loads(_codec(host, "decrypt", path.read_bytes()))
    if item["key"] not in LABELS:
        raise ValueError
    return str(item["key"])


def _offline(host: Host, key: str) -> None:
    if any(
        phase not in ("created", "exited")
        for name, (phase, _) in host.processes().items()
        if name not in ("postgres", "redis", "panel-proxy")
        and (not key.startswith("MARKET_") or name.startswith("market-"))
    ):
        raise Unavailable


def resume(host: Host) -> None:
    """A hard reboot during rotation must not leave .env and a dependency out of sync."""
    host.require_owner()
    pending = host.state / "pending"
    marker = json.loads(pending.read_bytes())
    key = marker["key"]
    raw, values = read(host.settings_file)
    if (
        key not in LABELS
        or host.retained_env
        and not key.startswith("MARKET_")
        or hashlib.sha256(raw).hexdigest() not in marker["digests"]
        or key.startswith("MARKET_")
        and not host.market
    ):
        raise ValueError
    _offline(host, key)
    host.command("config", "--quiet")
    _apply(host, key, values.get(key, ""))
    pending.unlink()


def save(
    host: Host,
    expected: bytes,
    key: str,
    raw: str,
    *,
    revoke: bool = False,
    restore: bool = False,
) -> None:
    """The caller owns the shared operation lock. Refuse a stale target and active consumers."""
    host.require_owner()
    if host.retained_env and not key.startswith("MARKET_"):
        raise PermissionError
    path = host.settings_file
    prior, values = read(path)
    if key not in LABELS or not hmac.compare_digest(expected, prior):
        raise ValueError
    if key.startswith("MARKET_") and not host.market:
        raise PermissionError
    pending = host.state / "pending"
    if pending.exists():
        raise Unavailable
    _offline(host, key)
    previous = host.state / "previous.cred"
    counter = host.state / "generation"
    generation = revision(host) + 1
    old = values.get(key, "")
    if restore:
        item = json.loads(_codec(host, "decrypt", previous.read_bytes()))
        if (
            key in BOOTSTRAP
            or item["key"] != key
            or item["digest"] != hashlib.sha256(prior).hexdigest()
            or item["generation"] != generation - 1
            or revoke
            or raw
        ):
            raise ValueError
        value = item["old"]
    else:
        value = encode(key, raw, values, revoke=revoke)
    if key.startswith("MARKET_") and key in DATABASE:
        _market_check(host, key, enabled=bool(old))
    if (
        (key in DATABASE or key == "SHOP_REDIS_PASSWORD")
        and not (key.startswith("MARKET_") and not old)
        and not re.fullmatch("[a-f0-9]{64}", old)
    ):
        raise ValueError
    after = replace(prior, key, value)
    if not restore and key not in BOOTSTRAP:
        record = {
            "old": old,
            "key": key,
            "digest": hashlib.sha256(after).hexdigest(),
            "generation": generation,
        }
        atomic(previous, _codec(host, "encrypt", json.dumps(record).encode()))
    marker = {
        "key": key,
        "digests": [hashlib.sha256(data).hexdigest() for data in (prior, after)],
    }
    atomic(pending, json.dumps(marker).encode())
    atomic(counter, str(generation).encode())
    atomic(path, after)
    applying = False
    try:
        host.command("config", "--quiet")
        applying = True
        _apply(host, key, value)
    except BaseException:
        atomic(path, prior)
        if applying:
            _apply(host, key, old)
        pending.unlink()
        raise
    pending.unlink()
    if restore or key in BOOTSTRAP:
        previous.unlink(missing_ok=True)
