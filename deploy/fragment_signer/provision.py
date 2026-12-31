"""فقط نصب نخست افزونهٔ مالک روی پایگاه خصوصی Fragment پس از بازیابی آزمایشی."""

import json
import os
import resource
import secrets
import stat
import subprocess
import sys
import time
from pathlib import Path

DB = "starino-fragment-postgres-1"
PG = "postgres:16-alpine@sha256:e7642ac3e515e24afb33f63eb6a21f3326e4c0ae6110129f5ef206ee48502c93"
BACKUPS = Path("/var/lib/starino-fragment/backups")
BUNDLE = Path("/etc/credstore.encrypted/starino-owner.bundle")
SCHEMA = Path(__file__).resolve().parent / "schema"
DOCKER = "/usr/bin/docker"
CREDS = "/usr/bin/systemd-creds"


def require(condition: bool) -> None:
    if not condition:
        raise PermissionError


def run(*cmd: str, data: bytes = b"") -> bytes:
    return subprocess.run(
        cmd,
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=65,
        check=True,
    ).stdout


def write(path: Path, label: str, clear: bytes) -> None:
    encrypted = run(
        CREDS, "encrypt", "--with-key=host", "--name=" + label, "-", "-", data=clear
    )
    with path.open("xb") as file:
        os.fchmod(file.fileno(), 0o400)
        file.write(encrypted)
        file.flush()
        os.fsync(file.fileno())
    handle = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)
    require(clear == run(CREDS, "decrypt", "--name=" + label, str(path), "-"))


def execute(db: str, *args: str, data: bytes = b"") -> bytes:
    return run(DOCKER, "exec", "-i", "-u", "postgres", db, *args, data=data)


def sql(db: str, statement: str) -> bytes:
    return execute(
        db,
        "psql",
        "-XqAt",
        "-d",
        "shop",
        "-v",
        "ON_ERROR_STOP=1",
        data=statement.encode(),
    ).strip()


def snapshot(db: str) -> bytes:
    result = sql(
        db,
        """BEGIN READ ONLY;
    SELECT version_num FROM public.alembic_version;
    SELECT count(*), count(reference),count(DISTINCT reference) FROM shop.fragment_intents;
    SELECT count(*) FROM shop.customers;
    SELECT (SELECT count(*) FROM shop.orders)+(SELECT count(*) FROM shop.ton_stock)
    +(SELECT count(*) FROM shop.journal)+(SELECT count(*) FROM shop.fragment_sales);
    SELECT md5(string_agg(row_to_json(c)::text,',' ORDER BY c.user_id)) FROM shop.customers c;
    SELECT md5(string_agg(row_to_json(i)::text,',' ORDER BY i.payment_id,i.phase)) FROM shop.fragment_intents i;
    COMMIT;""",
    )
    require(result.splitlines()[:4] == [b"0018", b"18|9|9", b"1", b"0"])
    return result


def migrate(db: str, password: str) -> None:
    base = (SCHEMA / "owner_0018.sql").read_text().rstrip()
    grants = (SCHEMA / "role.sql").read_text()
    require(base.endswith("COMMIT;"))
    statement = (
        base.removesuffix("COMMIT;")
        + f"""
    CREATE ROLE owner_purchase LOGIN NOSUPERUSER NOINHERIT NOCREATEDB NOCREATEROLE
        NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 3 PASSWORD '{password}';
    {grants}
    INSERT INTO shop.fragment_owner_scope(actor,wallet,fee_cap)
        SELECT user_id,'21878eed-c693-507f-a2b0-d9026f3a9663',5000000 FROM shop.customers;
    SET LOCAL ROLE owner_purchase;
    DO $$ BEGIN
      IF has_table_privilege(current_user,'shop.journal','INSERT')
      OR has_table_privilege(current_user,'shop.fragment_owner_scope','INSERT')
      OR has_table_privilege(current_user,'shop.fragment_intents','INSERT')
      OR NOT EXISTS(SELECT FROM shop.fragment_owner_scope WHERE NOT stopped)
      THEN RAISE EXCEPTION 'role'; END IF;
    END $$;
    COMMIT;"""
    )
    sql(db, statement)


def rehearse(dump: bytes, previous: bytes) -> None:
    test = (
        run(
            DOCKER,
            "run",
            "--rm",
            "-d",
            "--pull=never",
            "--network",
            "none",
            "--tmpfs",
            "/var/lib/postgresql/data:rw,nosuid,noexec,size=92m",
            "--memory",
            "128m",
            "--memory-swap",
            "160m",
            "--cpus",
            "0.50",
            "--log-driver",
            "none",
            "-e",
            "POSTGRES_DB=shop",
            "-e",
            "POSTGRES_HOST_AUTH_METHOD=trust",
            PG,
            "postgres",
            "-c",
            "shared_buffers=16MB",
            "-c",
            "max_connections=12",
            "-c",
            "listen_addresses=127.0.0.1",
        )
        .decode()
        .strip()
    )
    try:
        for _ in range(40):
            try:
                execute(test, "pg_isready", "-d", "shop", "-h", "127.0.0.1")
                break
            except subprocess.CalledProcessError:
                time.sleep(1)
        sql(test, "CREATE ROLE shop; CREATE ROLE monitor; CREATE ROLE notify;")
        execute(test, "pg_restore", "-e", "-d", "shop", data=dump)
        require(snapshot(test) == previous)
        print("restored_snapshot_matched", flush=True)
        migrate(test, secrets.token_hex(32))
        require(snapshot(test) == previous)
        print("rehearsal_passed", flush=True)
    finally:
        run(DOCKER, "stop", "-t", "6", test)


def main() -> None:
    require(
        os.geteuid() == 0 and sys.flags.isolated == 1 and sys.argv[1:] == ["install"]
    )
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.environ.clear()
    os.environ.update(PATH="/usr/bin:/bin", LANG="C.UTF-8")
    require(not os.path.lexists(BUNDLE))
    require(
        sql(
            DB,
            """SELECT current_setting('log_statement'), current_setting('log_min_error_statement'),
    current_setting('password_encryption'), to_regclass('shop.fragment_owner_scope'),
    EXISTS(SELECT FROM pg_roles WHERE rolname='owner_purchase')""",
        )
        == b"none|panic|scram-sha-256||f"
    )
    initial = snapshot(DB)
    actor = int(sql(DB, "SELECT user_id FROM shop.customers"))
    BACKUPS.mkdir(mode=0o700, exist_ok=True)
    info = BACKUPS.lstat()
    require(
        info.st_uid == 0
        and stat.S_ISDIR(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o700
    )
    path = BACKUPS / f"before-owner-{time.time_ns()}.cred"
    backup = execute(DB, "pg_dump", "-Fc", "-Z6", "-d", "shop")
    require(backup.startswith(b"PGDMP"))
    write(path, "fragment-backup", backup)
    print("encrypted_backup_verified", flush=True)
    rehearse(backup, initial)
    require(snapshot(DB) == initial)
    password = secrets.token_hex(32)
    write(
        BUNDLE,
        "owner.bundle",
        json.dumps(
            {"password": password, "storage": secrets.token_hex(32), "actor": actor}
        ).encode(),
    )
    migrate(DB, password)
    require(snapshot(DB) == initial)
    print("installed_history_intact")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:  # noqa: BLE001 - فقط محل توقف و نوع خطا
        trace = error.__traceback__
        while (
            trace
            and trace.tb_next
            and trace.tb_next.tb_frame.f_code.co_filename == __file__
        ):
            trace = trace.tb_next
        print("install_stopped", type(error).__name__, trace.tb_lineno if trace else 0)
        sys.exit(1)
