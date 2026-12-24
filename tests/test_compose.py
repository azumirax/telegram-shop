import os
import subprocess
import time

import pytest

pytestmark = pytest.mark.skipif(os.getenv("SHOP_COMPOSE_TEST") != "1", reason="CI only")


def execute(service: str, *args: str) -> str:
    return subprocess.check_output(
        ["docker", "compose", "exec", "-T", service, *args], text=True, timeout=30
    ).strip()


def sql(query: str) -> str:
    return execute("postgres", "psql", "-U", "shop", "-d", "shop", "-Atc", query)


def status(path: str) -> str:
    return execute(
        "api",
        "python",
        "-c",
        f"import http.client as h; c=h.HTTPConnection('127.0.0.1',8000,timeout=6); c.request('GET','/{path}'); print(c.getresponse().status)",
    )


def test_stack() -> None:
    assert execute("api", "printenv", "SHOP_ENVIRONMENT") == "test"
    assert status("ready") == "200"
    assert sql("SELECT rolsuper FROM pg_roles WHERE rolname='shop'") == "f"
    sql("CREATE TABLE public.fixture AS SELECT 42 AS value")
    execute("api", "alembic", "downgrade", "base")
    assert sql("SELECT to_regnamespace('shop') IS NULL") == "t"
    assert status("ready") == "503"
    execute("api", "alembic", "upgrade", "head")
    assert sql("SELECT to_regnamespace('shop') IS NOT NULL") == "t"
    assert sql("SELECT value FROM public.fixture") == "42"
    assert status("ready") == "200"
    subprocess.run(["docker", "compose", "stop", "redis"], check=True)
    assert status("live") == "200"
    assert status("ready") == "503"
    subprocess.run(["docker", "compose", "start", "redis"], check=True)
    for _ in range(10):
        if status("ready") == "200":
            return
        time.sleep(1)
    pytest.fail("Redis recovery")
