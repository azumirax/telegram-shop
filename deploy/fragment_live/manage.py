"""راه‌اندازی ریشه‌محور فقط روی سرور آزمایشی. ورودی خصوصی از stdin ابزار دریافت نمی‌شود."""

import json
import os
import pwd
import re
import secrets
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path("/opt/starino-fragment")
RUN = Path("/run/starino-fragment")
STATE = Path("/var/lib/starino-fragment")
BUNDLE = Path("/etc/credstore.encrypted/starino-fragment.bundle")


def call(*args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(args, check=True, input=data, capture_output=True).stdout


def compose(*args: str, data: bytes | None = None) -> bytes:
    return call("docker", "compose", *args, data=data)


def account(name: str) -> int:
    value = pwd.getpwnam("starino-" + name)
    if (
        not value.pw_uid
        or value.pw_uid != value.pw_gid
        or value.pw_shell != "/usr/sbin/nologin"
    ):
        raise PermissionError
    return value.pw_uid


def provision() -> None:
    if BUNDLE.exists() or (STATE / "initialized").exists():
        raise PermissionError
    # مقایسه محیط تاییدشده فعال. اطلاعات ربات فقط به فرستنده جدا می‌رسد.
    ids = (
        call("docker", "ps", "-q", "--filter", "ancestor=starino-phase5-check:df5a8c0")
        .decode()
        .split()
    )
    if len(ids) != 2:
        raise PermissionError
    owners = set()
    token = None
    for item in json.loads(call("docker", "inspect", *ids)):
        config = item["Config"]
        env = dict(v.split("=", 1) for v in config["Env"])
        owner = env["SHOP_OWNER_ID"]
        if (
            env["SHOP_ENVIRONMENT"] != "staging"
            or env["SHOP_PRODUCTION_ALLOWED"] != "false"
            or not 0 < int(owner) < 2**52
            or env["SHOP_TRIAL_OWNER_ID"] != owner
        ):
            raise PermissionError
        owners.add(owner)
        if config["Labels"]["com.docker.compose.service"] == "bot":
            token = env["SHOP_BOT_TOKEN"]
    if len(owners) != 1 or not token:
        raise PermissionError
    bundle = {
        k: secrets.token_hex(32)
        for k in ("monitor", "notify", "db", "schema", "pad", "session", "intent")
    }
    bundle.update(owner=owners.pop(), bot=token)
    BUNDLE.parent.mkdir(mode=0o700, exist_ok=True)
    sealed = call(
        "systemd-creds",
        "encrypt",
        "--name=fragment.bundle",
        "--with-key=host",
        "-",
        "-",
        data=json.dumps(bundle).encode(),
    )
    with BUNDLE.open("xb") as dest:
        dest.write(sealed)
        dest.flush()
        os.fsync(dest.fileno())


def prepare_directory(root: Path) -> None:
    """پس از بوت ممکن است Docker پیش از واحد، پوشه اتصال خالی ساخته باشد."""
    try:
        root.mkdir(mode=0o700)
    except FileExistsError:
        fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            info = os.fstat(fd)
            if (
                info.st_uid != os.geteuid()
                or info.st_gid != os.getegid()
                or stat.S_IMODE(info.st_mode) not in (0o700, 0o750, 0o755)
                or os.listdir(fd)
            ):
                raise PermissionError
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)


def materialize(folder: str, uid: int, files: dict[str, bytes]) -> None:
    root = RUN / folder
    prepare_directory(root)
    for name, value in files.items():
        path = root / name
        with path.open("xb") as out:
            out.write(value)
        path.chmod(0o400)
        os.chown(path, uid, uid)
    os.chown(root, uid, uid)


def sql(statement: str) -> bytes:
    return compose(
        "exec",
        "-T",
        "-u",
        "postgres",
        "postgres",
        "psql",
        "-qAtX",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        "shop",
        data=statement.encode(),
    ).strip()


def init(data: dict[str, str]) -> None:
    if (
        sql(
            "SELECT to_regnamespace('shop') IS NULL AND NOT EXISTS(SELECT FROM pg_roles WHERE rolname IN ('shop','monitor','notify'));"
        )
        != b"t"
    ):
        raise PermissionError
    for role, label in (
        ("shop", "schema"),
        ("monitor", "monitor"),
        ("notify", "notify"),
    ):
        if not re.fullmatch("[0-9a-f]{64}", data[label]):
            raise ValueError
        sql(f"CREATE ROLE {role} LOGIN PASSWORD '{data[label]}';")
    sql("ALTER DATABASE shop OWNER TO shop;")
    materialize(
        "init",
        account("fragment"),
        {"pass": data["schema"].encode(), "pad": data["pad"].encode()},
    )
    compose("run", "--rm", "--no-deps", "-T", "migrate")
    sql(f"""
    BEGIN;
    INSERT INTO shop.customers(user_id) VALUES ({int(data["owner"])});
    GRANT USAGE ON SCHEMA shop TO monitor, notify;
    GRANT SELECT, UPDATE(singleton) ON shop.settings TO monitor,notify;
    GRANT SELECT ON shop.customers,shop.fragment_policy,shop.ton_stock,shop.ton_sales,
        shop.fragment_sales,shop.orders,shop.order_results TO monitor;
    GRANT SELECT,INSERT ON shop.fragment_intents,shop.fragment_audit TO monitor;
    GRANT USAGE ON SEQUENCE shop.fragment_audit_id_seq TO monitor;
    GRANT INSERT ON shop.ton_notices TO monitor;
    GRANT SELECT,UPDATE ON shop.ton_notices TO notify;
    ALTER TABLE shop.ton_notices ADD CONSTRAINT only_fragment_alerts CHECK
      (kind='fragment_connection' AND recipient={int(data["owner"])} AND
       reference IN ('expired','auth_required','limited','disrupted','unknown'));
    COMMIT;
    """)
    (STATE / "initialized").touch(exist_ok=False)


def up() -> None:
    folder = Path(os.environ["CREDENTIALS_DIRECTORY"])
    data = json.loads((folder / "fragment.bundle").read_bytes())
    connector, notify = account("fragment"), account("fragment-notify")
    if connector == notify:
        raise PermissionError
    STATE.mkdir(mode=0o700, exist_ok=True)
    path = STATE / "session"
    if not (STATE / "initialized").exists():
        path.mkdir(mode=0o700, exist_ok=True)
        os.chown(path, connector, connector)
    if path.stat().st_uid != connector or path.stat().st_mode & 0o777 != 0o700:
        raise PermissionError
    materialize(
        "monitor",
        connector,
        {
            "owner": data["owner"].encode(),
            "password": data["monitor"].encode(),
            "fragment-session.key": bytes.fromhex(data["session"]),
            "intents.key": data["intent"].encode(),
        },
    )
    materialize(
        "notify",
        notify,
        {
            "owner": data["owner"].encode(),
            "password": data["notify"].encode(),
            "bot": data["bot"].encode(),
        },
    )
    materialize("pg", 70, {"pass": data["db"].encode()})
    compose("up", "-d", "--wait", "postgres")
    if not (STATE / "initialized").exists():
        init(data)
    if sql("SELECT version_num FROM public.alembic_version;") != b"0018":
        raise PermissionError
    if (
        sql(
            "SELECT count(*) FROM shop.customers WHERE user_id="
            + str(int(data["owner"]))
            + ";"
        )
        != b"1"
    ):
        raise PermissionError
    compose("up", "-d", "--wait", "--wait-timeout", "95", "monitor", "notify")


if __name__ == "__main__":
    os.umask(0o077)
    if os.getuid() != 0 or Path.cwd() != ROOT or len(sys.argv) != 2:
        raise SystemExit(2)
    try:
        {"provision": provision, "up": up}[sys.argv[1]]()
    except Exception as exc:  # noqa: BLE001 - هرگز دستور، آرگومان یا خطای خام ثبت نشود
        import traceback

        print(
            "setup_failed",
            type(exc).__name__,
            [
                frame.lineno
                for frame in traceback.extract_tb(exc.__traceback__)
                if frame.filename.endswith("manage.py")
            ],
        )
        raise SystemExit(1) from None
