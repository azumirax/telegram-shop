"""چرخه خصوصی هزینه آزمون مالک در موتور مشترک، با یک فرصت ارسال برای تمام تلاش‌ها."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import orders
from app.fragment_intents import reference
from app.fragment_policy import audit, current, emergency
from app.fragment_source import account_id
from app.fragment_source.confirmation import validate_confirmation
from app.orders import Order, Stage
from app.private_data import PrivateData
from app.rules import owner_only
from app.shop import Shop
from app.ton_sales import inventory
from app.wallet import _now
from deploy.fragment_review import destinations

from . import Stop
from .purchase import WALLET, Plan, Scope, check

SERVICE = "fragment_owner_50"


@dataclass(frozen=True, slots=True, repr=False)
class Purchase:
    plan: Plan
    order: Order

    @property
    def decision(self) -> str:
        return self.plan.commitment(0, 0, 0)

    @property
    def payment(self) -> UUID:
        return self.order.payment_id


def packed(plan: Plan) -> str:
    s = plan.scope
    return json.dumps(
        {
            "sealed": plan.sealed_data(),
            "cap": s.cap,
            "fee_cap": s.fee_cap,
            "sender": s.sender_hash.hex(),
            "recipient": s.identity_hash.hex(),
            "destination": s.destination_hash.hex(),
        },
        separators=(",", ":"),
    )


def unpacked(raw: str, actor: int, key: UUID, payment: UUID) -> Plan:
    data = json.loads(raw)
    scope = Scope(
        actor,
        key,
        payment,
        WALLET,
        bytes.fromhex(data["sender"]),
        bytes.fromhex(data["recipient"]),
        bytes.fromhex(data["destination"]),
        data["cap"],
        data["fee_cap"],
    )
    return Plan.restore(scope, data["sealed"])


@dataclass(frozen=True, slots=True, repr=False)
class OwnerStore:
    shop: Shop
    data: PrivateData
    actor: int

    async def lock(self, db: AsyncConnection, *, spending: bool = False) -> int:
        check(self.actor == self.shop.trial_owner_id, "owner")
        await owner_only(self.shop, db, self.actor)
        await current(db, lock=True)
        s = (
            await db.execute(
                text("""SELECT fee_cap,stopped FROM shop.fragment_owner_scope
            WHERE actor=:actor AND wallet=:wallet AND singleton FOR SHARE"""),
                {"actor": self.actor, "wallet": WALLET},
            )
        ).one_or_none()
        if not s:
            raise Stop("owner_scope")
        if spending:
            check(not s.stopped and not await emergency(db), "stopped")
        return int(s.fee_cap)

    async def active(self, db: AsyncConnection) -> Purchase | None:
        row = (
            (
                await db.execute(
                    text("""SELECT * FROM shop.orders WHERE service=:service
            AND state IN ('quoted','reserved','unknown','delivered') FOR UPDATE"""),
                    {"service": SERVICE},
                )
            )
            .mappings()
            .one_or_none()
        )
        if not row:
            return None
        order = Order(**{**row, "state": Stage(row["state"])})
        check(
            not order.sandbox and order.total == 0 and order.user_id == self.actor,
            "owner",
        )
        details = (
            await db.execute(
                text("""SELECT s.*,a.detail AS approval
            FROM shop.fragment_sales s LEFT JOIN shop.fragment_audit a ON a.order_id=s.order_id
            AND a.reason='owner_confirmed' AND a.actor=:actor
            WHERE s.order_id=:id AND s.wallet=:wallet AND NOT s.sandbox"""),
                {"id": order.id, "actor": self.actor, "wallet": WALLET},
            )
        ).one()
        plan = unpacked(
            self.data.decrypt(
                details.invoice, purpose=f"owner:quote:{order.id}", user_id=self.actor
            ),
            self.actor,
            order.id,
            order.payment_id,
        )
        check(
            details.nano == plan.invoice.payment_nanoton
            and details.fee_reserve == plan.scope.fee_cap
            and details.fee_estimate == plan.estimate.fee_nanoton
            and details.reference == reference(plan.invoice.req_id)
            and int(order.expires_at.timestamp()) == plan.invoice.valid_until,
            "order",
        )
        if order.state != Stage.QUOTED:
            proof = details.approval
            check(bool(proof), "approval")
            newer = unpacked(
                self.data.decrypt(
                    bytes.fromhex(proof["plan"]),
                    purpose=f"owner:approval:{order.id}",
                    user_id=self.actor,
                ),
                self.actor,
                order.id,
                order.payment_id,
            )
            check(
                newer.invoice == plan.invoice
                and newer.identity == plan.identity
                and newer.scope == plan.scope
                and newer.seqno == plan.seqno
                and newer.balance == plan.balance
                and newer.estimate.fee_nanoton <= plan.estimate.fee_nanoton
                and Purchase(newer, order).decision == proof["decision"]
                and proof["payment"] == str(order.payment_id)
                and proof["digest"] == newer.estimate.digest.hex(),
                "approval",
            )
            plan = newer
        return Purchase(plan, order)

    async def read(self, db: AsyncConnection, payment: UUID) -> Purchase:
        item = await self.active(db)
        if not item or item.payment != payment:
            raise Stop("order")
        return item

    async def issue(self, plan: Plan) -> Purchase:
        s = plan.scope
        async with self.shop.engine.begin() as db:
            limit = await self.lock(db, spending=True)
            check(
                s.actor == self.actor
                and s.fee_cap <= limit
                and s.destination_hash
                == sha256(account_id(destinations()[1])).digest(),
                "scope",
            )
            check(await self.active(db) is None, "reconcile_only")
            validate_confirmation(plan.invoice)
            now = await _now(db)
            review = plan.validate(int(now.timestamp()))
            stock = await inventory(db, WALLET)
            check(stock.held == 0, "reserve")
            # ثبت تغییر مانده احرازشده کیف. هیچ نرخ یا معادل تومانی ساخته نمی‌شود.
            if plan.balance != stock.nano:
                await db.execute(
                    text("""INSERT INTO shop.ton_stock(source,wallet,sandbox,nano,cost,actor_id,reason)
                    VALUES(:source,:wallet,false,:delta,0,:actor,'v5r1_owner_snapshot')"""),
                    {
                        "source": plan.estimate.digest,
                        "wallet": WALLET,
                        "delta": plan.balance - stock.nano,
                        "actor": self.actor,
                    },
                )
            await db.execute(
                text("""INSERT INTO shop.orders(id,user_id,service,total,payment_id,sandbox,created_at,expires_at)
                VALUES(:id,:actor,:service,0,:payment,false,:now,:expires)"""),
                {
                    "id": s.order_id,
                    "actor": self.actor,
                    "service": SERVICE,
                    "payment": s.payment_id,
                    "now": now,
                    "expires": datetime.fromtimestamp(plan.invoice.valid_until, UTC),
                },
            )
            await orders._event(
                db,
                s.order_id,
                Stage.QUOTED,
                "owner_invoice",
                detail={
                    "network": plan.network,
                    "source": plan.network_source,
                    "checked": plan.estimate.checked_at,
                    "estimate_until": plan.estimate.valid_until,
                    "seqno": plan.seqno,
                },
            )
            encrypted = self.data.encrypt(
                packed(plan), purpose=f"owner:quote:{s.order_id}", user_id=self.actor
            )
            await db.execute(
                text("""INSERT INTO shop.fragment_sales(order_id,sandbox,wallet,revision,invoice,reference,
                recipient,amount,nano,fee_reserve,fee_estimate,replacement)
                VALUES(:key,false,:wallet,NULL,:encrypted,:reference,'verified_self',50,:nano,:reserve,:fee,0)"""),
                {
                    "key": s.order_id,
                    "wallet": WALLET,
                    "encrypted": encrypted,
                    "reference": reference(plan.invoice.req_id),
                    "nano": review.payment_nanoton,
                    "reserve": s.fee_cap,
                    "fee": review.fee_nanoton,
                },
            )
            return await self.read(db, s.payment_id)

    async def guarded(
        self, db: AsyncConnection, payment: UUID, stage: Stage
    ) -> Purchase:
        limit = await self.lock(db, spending=True)
        item = await self.read(db, payment)
        plan = item.plan
        check(item.order.state == stage and plan.scope.fee_cap <= limit, "changed")
        validate_confirmation(plan.invoice)
        now = await _now(db)
        check(now < item.order.expires_at, "expired")
        stock = await inventory(db, WALLET)
        held = plan.invoice.payment_nanoton + plan.scope.fee_cap
        check(
            stock.nano == plan.balance
            and plan.balance >= held
            and stock.held == (0 if stage == Stage.QUOTED else held),
            "reserve",
        )
        check(
            not await db.scalar(
                text("""SELECT EXISTS(SELECT FROM shop.fragment_audit WHERE reason='owner_submit')
            OR EXISTS (SELECT FROM shop.order_events WHERE state='unknown' AND detail->>'fragment_wallet'=:name)"""),
                {"name": str(WALLET)},
            ),
            "reconcile_only",
        )
        if stage == Stage.RESERVED:
            plan.validate(int(now.timestamp()))
            check(
                bool(
                    await db.scalar(
                        text("""SELECT true FROM shop.fragment_audit WHERE reason='owner_confirmed'
                AND actor=:actor AND order_id=:key AND detail->>'decision'=:decision
                AND at BETWEEN clock_timestamp()-interval '60 seconds' AND clock_timestamp()"""),
                        {
                            "actor": self.actor,
                            "key": item.order.id,
                            "decision": item.decision,
                        },
                    )
                ),
                "approval",
            )
        return item

    async def authorize(
        self, shown: Purchase, updated: Plan, confirmation: str
    ) -> Purchase:
        """درگاه خصوصی فقط تعهد برگشتی از تایید یک‌بار مصرف پایانه را می‌پذیرد."""
        check(
            shown.order.state == Stage.QUOTED
            and confirmation == shown.decision
            and shown.plan.permits_update(updated),
            "approval",
        )
        async with self.shop.engine.begin() as db:
            prior = await self.guarded(db, shown.payment, Stage.QUOTED)
            check(prior == shown, "changed")
            updated.validate(int((await _now(db)).timestamp()))
            item = Purchase(updated, shown.order)
            sealed = self.data.encrypt(
                packed(updated),
                purpose=f"owner:approval:{prior.order.id}",
                user_id=self.actor,
            )
            await audit(
                db,
                self.actor,
                prior.order.id,
                "owner_confirmed",
                {
                    "decision": item.decision,
                    "displayed": confirmation,
                    "payment": str(item.payment),
                    "plan": sealed.hex(),
                    "seqno": updated.seqno,
                    "digest": updated.estimate.digest.hex(),
                },
            )
            await orders._transition(
                db, prior.order, Stage.RESERVED, "owner_authorized"
            )
            return await self.read(db, shown.payment)

    async def abandon(self, payment: UUID, *, cancel: bool = False) -> Stage:
        async with self.shop.engine.begin() as db:
            await self.lock(db)
            item = await self.read(db, payment)
            o = item.order
            if o.state in (Stage.UNKNOWN, Stage.DELIVERED):
                return o.state
            expired = await _now(db) >= o.expires_at
            if not cancel and not expired:
                return o.state
            check(
                not await db.scalar(
                    text("""SELECT EXISTS(SELECT FROM shop.fragment_audit WHERE order_id=:key
               AND reason IN ('owner_submit','owner_signed'))"""),
                    {"key": o.id},
                ),
                "reconcile_only",
            )
            if o.state == Stage.QUOTED:
                return await orders._transition(
                    db,
                    o,
                    Stage.EXPIRED if expired else Stage.CANCELLED,
                    "before_signing",
                )
            check(o.state == Stage.RESERVED, "state")
            await db.execute(
                text("""INSERT INTO shop.order_results(order_id,cost,fee,profit,fee_units)
                VALUES(:id,0,0,0,0)"""),
                {"id": o.id},
            )
            return await orders._transition(db, o, Stage.FAILED, "never_submitted")
