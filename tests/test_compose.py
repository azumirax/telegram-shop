import json
import os
import secrets
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from app.appearance import Appearance

pytestmark = pytest.mark.skipif(os.getenv("SHOP_COMPOSE_TEST") != "1", reason="CI only")


def execute(
    service: str, *args: str, script: str | None = None, timeout: int = 30
) -> str:
    return subprocess.check_output(
        ["docker", "compose", "exec", "-T", service, *args],
        input=script,
        text=True,
        timeout=timeout,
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


@pytest.fixture(autouse=True)
def isolated_stack() -> None:
    assert execute("api", "printenv", "SHOP_ENVIRONMENT") == "test"
    assert status("ready") == "200"


def wait_ready() -> None:
    for _ in range(15):
        try:
            if status("ready") == "200":
                return
        except subprocess.CalledProcessError:
            pass  # ممکن است پردازهٔ API هنوز در حال راه‌اندازی باشد.
        time.sleep(1)
    pytest.fail("API did not recover")


@contextmanager
def downgraded(revision: str) -> Iterator[None]:
    execute("api", "alembic", "downgrade", revision)
    try:
        assert status("ready") == "503"
        yield
    finally:
        execute("api", "alembic", "upgrade", "head")
    assert status("ready") == "200"


def test_stack() -> None:
    assert sql("SELECT rolsuper FROM pg_roles WHERE rolname='shop'") == "f"
    sql("CREATE TABLE public.fixture AS SELECT 42 AS value")
    try:
        with downgraded("base"):
            assert sql("SELECT to_regnamespace('shop') IS NULL") == "t"
        assert sql("SELECT to_regnamespace('shop') IS NOT NULL") == "t"
        assert sql("SELECT value FROM public.fixture") == "42"
    finally:
        sql("DROP TABLE IF EXISTS public.fixture")
    subprocess.run(["docker", "compose", "stop", "redis"], check=True)
    try:
        assert status("live") == "200"
        assert status("ready") == "503"
    finally:
        subprocess.run(["docker", "compose", "start", "redis"], check=True)
        wait_ready()


def saved_state(schema: str) -> str:
    return sql(
        "SELECT to_jsonb(s), "
        f"(SELECT jsonb_agg(a ORDER BY revision) FROM {schema}.activity a) "
        f"FROM {schema}.settings s"
    )


def test_upgrade_menu_and_preserve_later_color_choice() -> None:
    old = Appearance()
    old.buttons["account"].color = old.buttons["topup"].color = "default"
    with downgraded("0002"):
        # The complete editable catalog exceeds the Linux per-argument limit.
        execute(
            "postgres",
            "psql",
            "-X",
            "-U",
            "shop",
            "-d",
            "shop",
            "-v",
            "ON_ERROR_STOP=1",
            "-f",
            "-",
            script=f"UPDATE shop.settings SET appearance=$json${old.model_dump_json()}$json$;\n",
        )
    stored = json.loads(sql("SELECT appearance FROM shop.settings"))
    assert Appearance.model_validate(stored) == Appearance()
    assert sql("SELECT count(*) FROM shop.activity WHERE source='system'") == "1"
    sql("""UPDATE shop.settings SET appearance=jsonb_set(
        appearance, '{buttons,topup,color}', '"default"')""")
    with downgraded("0002"):
        pass
    assert (
        sql("SELECT appearance #>> '{buttons,topup,color}' FROM shop.settings")
        == "default"
    )
    assert sql("SELECT count(*) FROM shop.activity WHERE source='system'") == "1"
    sql("""UPDATE shop.settings SET appearance=jsonb_set(
        appearance, '{buttons,topup,color}', '"primary"')""")


def test_panel() -> None:
    assert status("admin/") == "200"
    script = Path(__file__).with_name("panel_probe.py").read_text(encoding="utf-8")
    tag = secrets.token_hex(6)
    execute("api", "python", "-", "exercise", tag, script=script)
    before = saved_state("shop")
    assert tag in before
    subprocess.run(["docker", "compose", "restart", "api"], check=True, timeout=45)
    wait_ready()
    execute("api", "python", "-", "verify", tag, script=script)
    assert saved_state("shop") == before
    with downgraded("0001"):
        assert sql("SELECT version_num FROM alembic_version") == "0001"
        assert sql("SELECT to_regclass('shop.settings') IS NULL") == "t"
        assert (
            sql("""SELECT count(*) FROM phase2_saved.settings,
                   jsonb_each(appearance->'buttons')
                   WHERE value->>'group' IN ('identity','payments')""")
            == "0"
        )
    assert sql("SELECT version_num FROM alembic_version") == "0020"
    assert sql("SELECT to_regnamespace('phase2_saved') IS NULL") == "t"
    assert saved_state("shop") == before


def run_probe(name: str) -> None:
    script = Path(__file__).with_name(name + "_probe.py").read_text(encoding="utf-8")
    script += """
from app.config import Settings
async def run():
    config = Settings()
    assert config.environment == "test"
    engine = config.engine()
    try:
        await exercise(engine)
    finally:
        await engine.dispose()
asyncio.run(run())
"""
    execute(
        "api",
        "python",
        "-",
        script=script,
        timeout=90 if name == "service_sales" else 30,
    )


def test_customer_verification() -> None:
    run_probe("phone")
    with downgraded("0003"):
        assert sql("SELECT to_regclass('shop.customers') IS NULL") == "t"
    assert (
        sql("SELECT verified_at IS NOT NULL FROM shop.customers WHERE user_id=91001")
        == "t"
    )


def test_wallet() -> None:
    run_probe("wallet")
    query = "SELECT jsonb_agg(j ORDER BY id) FROM {}.journal j"
    before = sql(query.format("shop"))
    # فقط ستون‌های افزوده‌شده بعد از فاز سوم در مقایسهٔ نسخهٔ قدیم کنار می‌روند.
    # پس از ارتقا همهٔ ستون‌های ردیف اصلی باید عیناً بازیابی شوند.
    legacy = sql(
        query.replace(
            "agg(j ", "agg(to_jsonb(j)-'order_id'-'ton_invoice_id'-'refund_order_id' "
        ).format("shop")
    )
    with downgraded("0003"):
        assert sql(query.format("phase3_saved")) == legacy
    assert sql(query.format("shop")) == before
    assert sql("SELECT count(*) FROM shop.deposit_events WHERE state='settled'") == "6"


def test_identity_review_and_rollback() -> None:
    run_probe("identity")
    query = "SELECT jsonb_agg(l ORDER BY id) FROM {}.identity_log l"
    before = sql(query.format("shop"))
    with downgraded("0003"):
        assert sql(query.format("phase3_saved")) == before
    assert sql(query.format("shop")) == before
    assert sql("SELECT count(*) FROM shop.identity_files") == "0"


def test_providers_and_review_delivery() -> None:
    run_probe("provider")
    sandbox = sql("SELECT count(*) FROM shop.journal WHERE sandbox")
    assert sandbox == "3"
    with downgraded("0009"):
        assert sql("SELECT count(*) FROM shop.journal WHERE sandbox") == "0"
        assert sql("SELECT count(*) FROM shop.deposits WHERE sandbox") == "0"
    assert sql("SELECT count(*) FROM shop.journal WHERE sandbox") == sandbox
    run_probe("delivery")
    query = "SELECT jsonb_agg((deposit_id,revision,issue) ORDER BY deposit_id) FROM {}.receipts"
    before = sql(query.format("shop"))
    options = sql("SELECT value FROM shop.rules")
    with downgraded("0007"):
        assert (
            sql("SELECT appearance->'messages' ? 'kyc_consent' FROM shop.settings")
            == "f"
        )
        assert sql(query.format("phase3_saved")) == before
        assert sql("SELECT count(*) FROM phase3_saved.provider_keys") != "0"
    assert sql(query.format("shop")) == before
    assert sql("SELECT value FROM shop.rules") == options


def test_trial_and_card_recovery() -> None:
    run_probe("trial")
    run_probe("card")

    def counts() -> str:
        return sql("""SELECT
                (SELECT count(*) FROM shop.journal WHERE user_id=98001 AND sandbox),
                (SELECT count(*) FROM shop.identity_cases WHERE user_id=98001),
                (SELECT count(*) FROM shop.payments WHERE environment='production')""")

    before = counts()
    assert before == "1|2|2"
    with downgraded("0010"):
        assert counts() == "0|0|0"
        assert sql("SELECT count(*) FROM phase3_saved.card_versions") == "4"
    assert counts() == before
    assert sql("SELECT count(*) FROM shop.card_versions") == "4"


def test_receipt_flow() -> None:
    run_probe("receipt_flow")


def test_channel_activation() -> None:
    run_probe("channel")


def test_ton_trade() -> None:
    with downgraded("0013"):
        assert sql("SELECT to_regclass('shop.orders') IS NULL") == "t"
    run_probe("ton_deposit")
    run_probe("ton_sale")
    run_probe("ton_admin")
    run_probe("ton_worker")
    run_probe("ton_wallet")


def test_trial_services() -> None:
    with downgraded("0016"):
        assert sql("SELECT to_regclass('shop.service_sales') IS NULL") == "t"
    run_probe("service_sales")
    run_probe("service_settings")
    with pytest.raises(subprocess.CalledProcessError):
        execute("api", "alembic", "downgrade", "0016")
    assert sql("SELECT version_num FROM alembic_version") == "0020"
    assert status("ready") == "200"


def test_fragment_trial() -> None:
    run_probe("fragment")
    with pytest.raises(subprocess.CalledProcessError):
        execute("api", "alembic", "downgrade", "0017")
    assert sql("SELECT version_num FROM alembic_version") == "0020"
    assert status("ready") == "200"
