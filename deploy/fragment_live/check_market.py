"""آزمون کوتاه با PostgreSQL خالی، نقش‌های واقعی، بدون شبکه یا امضای مالی."""

import asyncio
import base64
import json
import os
import secrets
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fragment_customer_probe import FAST, NEW, configure
from fragment_market_probe import TARGET, Local
from nacl.signing import VerifyKey
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from ton_core import ExternalMessage, begin_cell
from websockets.protocol import State

from app import orders, swapwallet, wallet
from app.customers import CustomerAction, locked_profile
from app.fragment_intents import Intents
from app.fragment_policy import DEFAULT_DIRECT, LIVE_WALLET
from app.fragment_provider import RemoteMarket, build_market
from app.fragment_source import Product
from app.fragment_source.connection import Unavailable
from app.fragment_source.session import Identity
from app.omniston import LiveQuote, Offer, Omniston
from app.private_data import PrivateData
from app.rules import load_policy
from app.sales_mode import control
from app.shop import ConflictError, Shop
from deploy.fragment_review import _encode, destinations
from deploy.fragment_review import check as samples
from deploy.fragment_signer import Stop, customer_device
from deploy.fragment_signer.check_purchase import trace
from deploy.fragment_signer.purchase import strict_body

from . import authority, broker
from .rates import Rates


class Fixture(Local):
    by_token = True
    premium = False
    prices = 0
    expires = 0

    async def _option_locked(self, kind, amount, *, customer):
        assert customer and kind == "premium" and amount in (3, 6, 12)
        if not self.premium or amount != 3:
            raise Unavailable("price_changed")
        return 16_400_000_000

    async def call(self, page, method, fields):
        code, raw = await super().call(page, method, fields)
        if method == "updateStarsPrices":
            self.prices += 1
        if method.startswith("search") and self.by_token:
            data = json.loads(raw)
            found = data["found"]
            data["found"] = {"recipient": found["recipient"], "name": "Example"}
            raw = json.dumps(data).encode()
        if method.startswith("get"):
            data = json.loads(raw)
            if self.expires:
                data["transaction"]["validUntil"] = self.expires
            message = data["transaction"]["messages"][0]
            message["address"] = destinations()[0]
            message["payload"] = _encode(
                begin_cell()
                .store_bytes(bytes(4) + b"250 Telegram Stars \n\nRef#Abc123xyZ")
                .end_cell()
            )
            raw = json.dumps(data).encode()
        return code, raw


async def prepare(shop):
    await configure(shop.engine, stock_nano=300 * 10**9, order_nano=110 * 10**9)
    async with shop.engine.begin() as db:
        await db.execute(
            text("""UPDATE shop.customers SET phone_suffix='0000',phone_digest=:phone,verified_at=clock_timestamp()
            WHERE user_id=:buyer"""),
            {"phone": secrets.token_bytes(32), "buyer": FAST},
        )
        await db.execute(
            text(
                """UPDATE shop.sales_control SET mode='limited',audience=ARRAY[:customer]::bigint[],revision=revision+1"""
            ),
            {"customer": FAST},
        )
        await db.execute(
            text("""INSERT INTO shop.fragment_policy(revision,actor,value,paused,cause,action,reason,sandbox)
            SELECT revision+1,actor,value || jsonb_build_object('direct',CAST(:terms AS jsonb)),false,'','resume','آزمون مستقل',false
            FROM shop.fragment_policy ORDER BY revision DESC LIMIT 1"""),
            {
                "terms": DEFAULT_DIRECT.model_copy(
                    update={"reserve_nano": 10**9, "low_nano": 299 * 10**9}
                ).model_dump_json()
            },
        )
        await db.execute(
            text("""INSERT INTO shop.ton_stock(source,wallet,sandbox,nano,cost,actor_id,reason)
            SELECT :fresh,:wallet,false,nano,15000000,actor_id,reason FROM shop.ton_stock WHERE sandbox"""),
            {"wallet": LIVE_WALLET, "fresh": secrets.token_bytes(32)},
        )
    await wallet.manual_credit(
        shop, NEW, FAST, uuid4(), 600000, uuid4().hex, "آزمون مستقل"
    )


async def exercise(engine, broker_engine, authority_engine):
    if os.getenv("SHOP_ENVIRONMENT") != "test" or not __debug__:
        raise PermissionError
    for db_engine, role in (
        (broker_engine, "market_broker"),
        (authority_engine, "market_authority"),
    ):
        async with db_engine.begin() as db:
            assert await db.scalar(text("SELECT current_user")) == role
            assert not await db.scalar(
                text("SELECT has_table_privilege(current_user,'shop.orders','INSERT')")
            )

    def shop(db_engine):
        return Shop(db_engine, NEW, None, "مالک", "مدیر", production_allowed=True)

    customer = shop(engine)
    await prepare(customer)
    key = SecretStr(secrets.token_hex(32))
    data = PrivateData(key)
    upstream = Fixture(engine)
    case = samples.EstimateTest()
    case.setUp()
    upstream.payer = case.payer
    upstream.identity = Identity(999, case.payer)
    upstream.settled = upstream.received = True
    upstream.lost = False
    service_shop = shop(broker_engine)
    runtime = SimpleNamespace(
        shop=service_shop,
        monitor=SimpleNamespace(session=upstream),
        intents=Intents(service_shop, data, NEW, customer_orders=True, sandbox=False),
    )
    service = broker.Broker(runtime)
    guard = authority.Authority(shop(authority_engine), data)
    market = build_market(customer, key, sandbox=False)
    worker = market.worker()
    product = Product("stars", TARGET, 250)
    request = uuid4()
    attempts = []
    pending = True
    txs = []
    packets = []
    insufficient = False
    offline = False
    volumes = []

    async def device(_, uid, message, *, seconds):
        assert uid == 0
        if message == {"action": "check"}:
            return {"sender": sha256(case.address.encode()).hexdigest()}
        payload = json.loads(json.dumps(message))
        assert "price_until" not in payload
        for deadline in (int(time.time()), int(time.time()) + 30):
            try:
                customer_device.verify(payload | {"authorize_until": deadline})
            except Stop:
                pass
            else:
                raise AssertionError
        plan = customer_device.verify(payload)
        assert plan.invoice.product == product and plan.invoice.payment_nanoton > 10**9
        body = strict_body(plan.invoice, plan.expected, plan.evidence.seqno)
        # امضای غیرقابل استفاده. تنها کنترل Ed25519 در مرز پاسخ دستگاه جایگزین می‌شود.
        fake = begin_cell().store_cell(body).store_bytes(bytes(64)).end_cell()
        packet = ExternalMessage(dest=case.address, body=fake).serialize().to_boc()
        source, target = trace(
            SimpleNamespace(
                invoice=plan.invoice,
                expected=plan.expected,
                balance=plan.evidence.balance,
                synced=int(time.time()),
            )
        )
        source["in_msg"]["message_content"]["hash"] = fake.hash.hex()
        txs.extend([source, target])
        packets.append(packet)
        # نوسان فقط در نگهداری، بین دریافت برآورد اولیه و بازبینی پیش از پخش.
        case.fees["storage_fee"] = "1"
        return {"packet": base64.b64encode(packet).decode()}

    async def authorize(_, uid, message, *, seconds):
        assert uid == authority.AUTH_UID
        if message["action"] == "authorize":
            attempts.append(message)
        return await guard.handle(message)

    async def rpc(self, method, *args):
        if args[0] == "getAddressInformation":
            return case.info | {"balance": str(0 if insufficient else 300 * 10**9)}
        if args[0] == "estimateFee":
            return case.result
        if args[0] == "body_hash" and pending:
            raise TimeoutError
        if args[0] in {"body_hash", "msg_hash"}:
            return txs.pop(0)
        raise AssertionError

    @asynccontextmanager
    async def quote(self, *, output_nano):
        volumes.append(output_nano)
        assert output_nano == 10**9
        now = datetime.now(UTC)
        swap = Offer(
            uuid4().hex,
            (output_nano * 74 + 99999) // 100000,
            output_nano,
            output_nano - output_nano * self.slippage_pips // 10**6,
            260_000_000,
            12_000_000,
            0,
            0,
            now,
            now,
            ("sample",),
        )
        yield LiveQuote(SimpleNamespace(state=State.OPEN), swap, self.max_age_ms)

    async def rate(*, transport, clock):
        if offline:
            raise swapwallet.SwapUnavailable
        now = clock()
        return swapwallet.Observation(Decimal(67000), now, now.replace(microsecond=0))

    async def action(db):
        return CustomerAction(
            db,
            await locked_profile(db, FAST),
            await load_policy(db),
            (await control(db)).scope(customer, FAST),
        )

    with (
        patch.dict(os.environ, MARKET_FEE_CAP_NANO="1000000"),
        patch.object(RemoteMarket, "_call", AsyncMock(side_effect=service.handle)),
        patch.object(swapwallet, "fetch_usdt_toman", rate),
        patch.object(Omniston, "quote", quote),
        patch.object(broker.ProductionProvider, "_rpc", rpc),
        patch.object(authority, "request", device),
        patch.object(broker, "request", authorize),
        patch.object(VerifyKey, "verify"),
        patch.object(broker.broadcast, "submit", AsyncMock()) as submit,
    ):
        await service.rates.tick()
        assert await service.handle({"action": "ready", "kind": "premium"}) == {
            "kind": "premium",
            "issues": ["rate"],
        }
        assert await service.handle({"action": "ready", "kind": "stars"}) == {
            "kind": "stars",
            "issues": [],
        }
        upstream.premium = True
        assert await service.handle({"action": "ready", "kind": "premium"}) == {
            "kind": "premium",
            "issues": [],
        }
        proposal = await market.quote(product, myself=None)
        assert proposal.recipient.telegram_id is None
        assert proposal.price.replacement == 254098
        assert Decimal(proposal.price.rate_toman) == Decimal(49580)
        assert time.time() < proposal.valid_until == proposal.price.rate_at + 300
        async with engine.begin() as db:
            await worker.sales.issue(
                await action(db), request, product, proposal=proposal
            )
        assert (
            await market.follow(worker, request) == orders.Stage.QUOTED and not attempts
        )
        other = uuid4()
        upstream.by_token = False
        second = await market.quote(product, myself=None)
        assert second.recipient.telegram_id == 333 and volumes == [10**9]
        third = uuid4()
        async with engine.begin() as db:
            await worker.sales.issue(await action(db), other, product, proposal=second)
            third_sale = await worker.sales.issue(
                await action(db), third, product, proposal=second
            )
        # راه‌اندازی مجدد و قطعی منبع، پیشنهاد تازه را می‌بندند و به مبلغ قبلی دست نمی‌زنند.
        upstream.by_token = True
        offline = True
        service.provider = None
        service.rates = Rates(service_shop)
        for _ in range(2):
            try:
                await service.rates.tick()
            except ValueError:
                pass
            else:
                raise AssertionError
        assert await service.handle({"action": "ready", "kind": "stars"}) == {
            "kind": "stars",
            "issues": ["rate"],
        }
        prior = upstream.prices
        interrupted = uuid4()
        async with engine.begin() as db:
            lost = await worker.sales.issue(
                await action(db), interrupted, product, proposal=proposal
            )
        await market.verify(lost)
        async with engine.begin() as db:
            assert (
                await worker.sales.confirm(await action(db), interrupted, verified=lost)
                == orders.Stage.RESERVED
            )
        # قطع درست پس از commit بسته، پیش از قفل پخش کارگزار. فاکتور چند ثانیه اعتبار دارد.
        upstream.expires = int(time.time()) + 4
        with patch.object(broker, "committed", side_effect=asyncio.CancelledError):
            try:
                await worker.process(interrupted)
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError
        assert not submit.await_count and len(attempts) == len(packets) == 1
        assert await worker.status(interrupted) == orders.Stage.UNKNOWN
        try:
            async with engine.begin() as db:
                await db.execute(
                    text("""
                    INSERT INTO shop.fragment_audit(actor,order_id,reason,detail)
                    SELECT actor,order_id,'customer_void',jsonb_build_object('digest',detail->>'digest')
                    FROM shop.fragment_audit WHERE order_id=:key AND reason='customer_submit'
                """),
                    {"key": interrupted},
                )
        except IntegrityError as exc:
            assert exc.orig.sqlstate == "23514"
        else:
            raise AssertionError
        await asyncio.sleep(max(0, upstream.expires - time.time()) + 0.02)
        upstream.expires = 0
        # حتی در نبود نشست، دو پردازشگر فقط یک سند برگشت ایجاد می‌کنند.
        with patch.object(runtime, "monitor", None):
            await asyncio.gather(worker.pending(None), worker.pending(None))
        assert await worker.status(interrupted) == orders.Stage.FAILED
        async with engine.connect() as db:
            assert (
                await db.scalar(
                    text("""
                SELECT count(*) FROM shop.journal j JOIN shop.fragment_audit a
                  ON a.order_id=j.refund_order_id AND a.reason='customer_void'
                WHERE j.refund_order_id=:key
            """),
                    {"key": interrupted},
                )
                == 1
            )
        try:
            await service.provider.submit_once(packets[0])
        except Stop:
            pass
        else:
            raise AssertionError
        assert not submit.await_count
        txs.clear()
        case.fees["storage_fee"] = "0"
        async with engine.begin() as db:
            first = await worker.sales.read(await action(db), request)
        upstream.by_token = False
        try:
            await market.verify(first)
        except ConflictError:
            pass
        else:
            raise AssertionError
        upstream.by_token = True
        await market.verify(first)
        async with engine.begin() as db:
            assert (
                await worker.sales.confirm(await action(db), request, verified=first)
                == orders.Stage.RESERVED
            )
        assert (
            await market.follow(worker, request) == orders.Stage.RESERVED
            and len(attempts) == 1
        )

        # وقفه بعد از برداشت و پیش از ثبت قصد ایجاد فاکتور، با همان سفارش از سر گرفته می‌شود.
        async def abandoned(key):
            async with engine.begin() as db:
                await db.execute(
                    text("""INSERT INTO shop.fragment_audit(actor,order_id,reason,at)
                         VALUES(:actor,:key,'preparing',clock_timestamp()-interval '2 minutes')"""),
                    {"actor": NEW, "key": key},
                )

        await abandoned(request)
        outcomes = await asyncio.gather(
            worker.process(request), worker.process(request)
        )
        assert orders.Stage.UNKNOWN in outcomes and set(outcomes) <= {
            orders.Stage.RESERVED,
            orders.Stage.UNKNOWN,
        }
        assert len(attempts) == 2 and submit.await_count == 1
        try:
            await guard.handle(attempts[1])
        except Stop:
            pass
        else:
            raise AssertionError
        # وقفهٔ آزمایشی پایگاه پس از ثبت پذیرش و پیش از ثبت نتیجه.
        pending = False
        async with engine.begin() as db:
            await db.execute(
                text("""CREATE FUNCTION shop.pause_result() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'Pause' USING ERRCODE='23514'; END $$""")
            )
            await db.execute(
                text("""CREATE TRIGGER pause_result BEFORE INSERT ON shop.order_results
                FOR EACH ROW EXECUTE FUNCTION shop.pause_result()""")
            )
        try:
            await market.follow(worker, request)
        except IntegrityError as exc:
            assert "Pause" in str(exc.orig)
        else:
            raise AssertionError
        async with engine.begin() as db:
            await db.execute(text("DROP TRIGGER pause_result ON shop.order_results"))
            await db.execute(text("DROP FUNCTION shop.pause_result()"))
            second_sale = await worker.sales.read(await action(db), other)
        # نامشخص ماندن نتیجه پس از قطعیت زنجیره مانع اقدام مستقل بعدی نیست.
        upstream.by_token = False
        await market.verify(second_sale)
        async with engine.begin() as db:
            assert (
                await worker.sales.confirm(
                    await action(db), other, verified=second_sale
                )
                == orders.Stage.RESERVED
            )
        insufficient = True
        assert (
            await worker.process(other)
            == await worker.process(other)
            == orders.Stage.FAILED
        )
        # بعد از ثبت قصد ایجاد فاکتور و پیش از مجوز امضا، ساخت فاکتور دوم ممنوع است.
        insufficient = False
        await market.verify(third_sale)
        async with engine.begin() as db:
            assert (
                await worker.sales.confirm(await action(db), third, verified=third_sale)
                == orders.Stage.RESERVED
            )
        await abandoned(third)
        assert await runtime.intents.claim(third_sale.order.payment_id, product)
        references = len(upstream.references)
        assert (
            await worker.process(third)
            == await worker.process(third)
            == orders.Stage.FAILED
        )
        assert len(upstream.references) == references
        async with engine.begin() as db:
            assert (
                await db.scalar(
                    text(
                        "SELECT count(*) FROM shop.journal WHERE refund_order_id=:key"
                    ),
                    {"key": third},
                )
                == 1
            )
            assert (
                await db.scalar(
                    text(
                        "SELECT count(*) FROM shop.journal WHERE refund_order_id=:key"
                    ),
                    {"key": other},
                )
                == 1
            )
            await db.execute(
                text(
                    "UPDATE shop.sales_control SET mode='stopped',audience='{}',quarantine=true,revision=revision+1"
                )
            )
        for operation in (worker.process, worker.status):
            try:
                await operation(request)
            except PermissionError:
                pass
            else:
                raise AssertionError
        async with engine.begin() as db:
            await db.execute(
                text(
                    "UPDATE shop.sales_control SET quarantine=false,revision=revision+1"
                )
            )
        service.provider = None
        assert await market.follow(worker, request) == orders.Stage.DELIVERED
        assert volumes == [10**9] and upstream.prices == prior and not upstream.modes
        assert await worker.process(request) == orders.Stage.DELIVERED
        assert (
            len(attempts) == 2
            and submit.await_count == 1
            and len(upstream.reports) == 1
        )
        async with engine.connect() as db:
            assert (
                await db.scalar(
                    text("SELECT count(*) FROM shop.journal WHERE order_id=:key"),
                    {"key": request},
                )
                == 1
            )
            assert (
                await db.scalar(
                    text(
                        "SELECT count(*) FROM shop.order_results WHERE fee_units=150 AND profit>0"
                    )
                )
                == 1
            )
            assert (
                await db.scalar(
                    text("""SELECT count(*) FROM shop.fragment_audit WHERE reason IN
               ('customer_sign','customer_submit','customer_broadcast','customer_chain','customer_completion')""")
                )
                == 7
            )
            assert (
                await db.scalar(
                    text("""
                SELECT count(*) FROM shop.fragment_audit
                WHERE reason='customer_submit' AND detail->>'seqno'='37'
            """)
                )
                == 2
            )
            assert (
                await db.scalar(
                    text("""
                SELECT count(*) FROM shop.fragment_audit WHERE reason='customer_completion'
                AND detail->>'policy'='chain_and_accepted' AND detail->'independent_receipt'='false'::jsonb
            """)
                )
                == 1
            )
            assert (
                await db.scalar(
                    text("""
                SELECT count(*) FROM shop.fragment_audit WHERE reason='market_rate'
                AND detail->>'rate_source'='omniston+swapwallet' AND detail->>'unit'='TOMAN/TON'
            """)
                )
                == 1
            )
            assert (
                await db.scalar(
                    text("""
                SELECT count(*) FROM shop.ton_notices WHERE kind='fragment_connection'
                AND reference='market_low' AND recipient=:owner
            """),
                    {"owner": NEW},
                )
                == 1
            )
            assert (
                await db.scalar(
                    text("""
                SELECT count(*) FROM shop.ton_notices WHERE kind='fragment_connection'
                AND reference='market_rate' AND recipient=:owner
            """),
                    {"owner": NEW},
                )
                == 1
            )


def main() -> None:
    """خوشهٔ محلی یک‌بارمصرف. هیچ نشانی، رمز یا نام پایگاه از محیط خوانده نمی‌شود."""
    import subprocess
    from pathlib import Path
    from tempfile import TemporaryDirectory

    import asyncpg
    from alembic import command
    from alembic.config import Config
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.config import Settings

    if not __debug__ or os.getenv("SHOP_ENVIRONMENT") != "test":
        raise PermissionError
    binaries = Path(os.environ["PG_BINDIR"]).resolve(strict=True)
    with TemporaryDirectory(prefix="starino-market-") as folder:
        target = Path(folder) / "db"

        def run(name, *args):
            subprocess.run(
                [binaries / name, "-D", target, *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                check=True,
                timeout=25,
            )

        run(
            "initdb",
            "--auth-local=trust",
            "--auth-host=reject",
            "--encoding=UTF8",
            "--no-locale",
            "-U",
            "shop",
        )
        run(
            "pg_ctl",
            "-l",
            "/dev/null",
            "-o",
            f"-k {folder} -c listen_addresses='' -c shared_buffers=12MB -c max_connections=16",
            "-w",
            "start",
        )

        def engine(role="shop"):
            return create_async_engine(
                "postgresql+asyncpg://shop@/postgres",
                hide_parameters=True,
                connect_args={"host": folder, "server_settings": {"role": role}},
            )

        async def run_case():
            db = await asyncpg.connect(host=folder, user="shop", database="postgres")
            try:
                await db.execute(
                    Path(__file__).with_name("market_roles.sql").read_text()
                )
            finally:
                await db.close()
            engines = (engine(), engine("market_broker"), engine("market_authority"))
            try:
                await exercise(*engines)
            finally:
                for pool in engines:
                    await pool.dispose()

        try:
            with (
                patch.dict(
                    os.environ, SHOP_DB_PASSWORD="x" * 32, SHOP_REDIS_PASSWORD="x" * 32
                ),
                patch.object(Settings, "engine", lambda _: engine()),
            ):
                command.upgrade(Config("alembic.ini"), "head")
                asyncio.run(run_case())
        finally:
            run("pg_ctl", "-m", "fast", "-w", "stop")
    print("کنترل تعهد، امضای ساختگی، پیگیری پس از توقف و تسویهٔ یک‌باره موفق بود.")


if __name__ == "__main__":
    main()
