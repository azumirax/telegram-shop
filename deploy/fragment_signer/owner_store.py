"""مسیر محدود و غیرعمومی اولین سفارش مالک، بدون اقدام مالی خودکار."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import orders
from app.auth import Session
from app.customers import CustomerAction, locked_profile
from app.fragment_intents import Intents, reference
from app.fragment_policy import audit, current
from app.fragment_sales import Offer, Sale, _risk
from app.fragment_source import Product
from app.fragment_source.session import ServerSession
from app.orders import Stage
from app.owner_proof import OwnerProof, Proof
from app.private_data import PrivateData
from app.rules import load_policy, owner_only
from app.shop import Shop
from app.ton_pricing import check_cost
from app.ton_sales import inventory
from app.wallet import _now, statement

from .purchase import WALLET, Plan, Scope, capture, check


@dataclass(frozen=True, slots=True, repr=False)
class Purchase:
    plan: Plan
    sale: Sale

    @property
    def decision(self) -> str:
        return self.plan.commitment(
            self.sale.revision, self.sale.order.total, self.sale.offer.replacement
        )

    def intent(self) -> dict[str, object]:
        return {
            "action": "fragment_owner_50",
            "order": str(self.sale.order.id),
            "payment": str(self.sale.order.payment_id),
            "decision": self.decision,
        }


@dataclass(frozen=True, slots=True, repr=False)
class OwnerStore:
    shop: Shop
    data: PrivateData
    actor: int

    async def scope(self, db: AsyncConnection) -> Scope:
        await owner_only(self.shop, db, self.actor)
        row = (
            (
                await db.execute(
                    text("""
            SELECT actor,order_id,payment_id,wallet,sender_hash,identity_hash,destination_hash,cap,fee_cap
            FROM shop.fragment_owner_scope WHERE singleton AND actor=:actor AND wallet=:wallet
        """),
                    {"actor": self.actor, "wallet": WALLET},
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise PermissionError
        return Scope(**row)

    async def account(self, db: AsyncConnection) -> CustomerAction:
        await owner_only(self.shop, db, self.actor)
        profile = await locked_profile(db, self.actor)
        check(profile.eligible and not profile.trial, "verified_owner_required")
        return CustomerAction(db, profile, await load_policy(db))

    async def prepare(
        self,
        user: Session,
        session: ServerSession,
        product: Product,
        *,
        ttl: int,
        interval: float,
        rpc_timeout: float,
    ) -> Purchase:
        """استعلام خصوصی پس از آماده‌سازی جداگانه پایگاه و بررسی مالک."""
        check(user.actor_id == self.actor, "owner")
        async with self.shop.engine.begin() as db:
            scope = await self.scope(db)
            await self.account(db)
            scope.match(session.identity, product)
            policy = (await current(db, lock=True)).active()
            policy.limits(product)
            check(scope.cap <= policy.order_nano, "limit")
            stock = await inventory(db, WALLET)
            check(stock.available(0) >= scope.cap, "reserve")
            check(
                not await db.scalar(
                    text("""
                SELECT EXISTS (SELECT FROM shop.orders WHERE id=:key OR payment_id=:payment)
                   OR EXISTS (SELECT FROM shop.fragment_intents WHERE payment_id=:payment)
            """),
                    {"key": scope.order_id, "payment": scope.payment_id},
                ),
                "reconcile_only",
            )
        intents = Intents(self.shop, self.data, self.actor)
        plan = await capture(
            scope,
            session,
            intents,
            product,
            ttl=ttl,
            interval=interval,
            rpc_timeout=rpc_timeout,
        )
        return await self.issue(plan, intents)

    async def issue(self, plan: Plan, intents: Intents) -> Purchase:
        s = plan.scope
        check(intents.shop is self.shop and intents.actor == self.actor, "owner")
        check(
            await intents.prior(s.payment_id, plan.invoice.product)
            == plan.invoice.req_id,
            "reference",
        )
        async with self.shop.engine.begin() as db:
            check(s == await self.scope(db), "scope")
            account = await self.account(db)
            version = await current(db, lock=True)
            policy = version.active()
            stock = await inventory(db, WALLET)
            now = await _now(db)
            report = plan.validate(int(now.timestamp()))
            item = plan.invoice.product
            offer = Offer(
                report.payment_nanoton,
                report.fee_nanoton,
                s.fee_cap,
                stock.estimate(report.payment_nanoton),
            )
            total, _ = await _risk(db, policy, stock, item, offer, wallet=WALLET)
            check_cost(
                total,
                offer.replacement,
                stock.estimate(offer.reserve),
                policy.limits(item),
            )
            expires = min(
                now + timedelta(seconds=policy.limits(item).quote_seconds),
                datetime.fromtimestamp(report.review_expires, UTC),
            )
            check(now < expires, "expired")
            order = await orders.create_order(
                account,
                s.order_id,
                "fragment_stars",
                total,
                now,
                expires,
                sandbox=False,
                payment_id=s.payment_id,
            )
            encrypted = self.data.encrypt(
                plan.sealed_data(), purpose=f"owner:v1:{order.id}", user_id=self.actor
            )
            await db.execute(
                text("""
                INSERT INTO shop.fragment_sales(order_id,sandbox,wallet,revision,invoice,reference,recipient,
                        amount,nano,fee_reserve,fee_estimate,replacement)
                VALUES(:key,false,:wallet,:revision,:encrypted,:reference,'verified_self',50,:nano,:fee_cap,:fee,:cost)
            """),
                {
                    "key": order.id,
                    "wallet": WALLET,
                    "revision": version.revision,
                    "encrypted": encrypted,
                    "reference": reference(plan.invoice.req_id),
                    "nano": offer.nano,
                    "fee_cap": offer.reserve,
                    "fee": offer.fee,
                    "cost": offer.replacement,
                },
            )
            return await self.read(db, account)

    async def read(self, db: AsyncConnection, account: CustomerAction) -> Purchase:
        s = await self.scope(db)
        order = await orders.get_order(account, s.order_id)
        check(
            not order.sandbox
            and order.payment_id == s.payment_id
            and order.service == "fragment_stars"
            and order.user_id == s.actor,
            "order",
        )
        row = (
            await db.execute(
                text("""
            SELECT * FROM shop.fragment_sales WHERE order_id=:key AND NOT sandbox AND wallet=:wallet
        """),
                {"key": order.id, "wallet": WALLET},
            )
        ).one()
        plan = Plan.restore(
            s,
            self.data.decrypt(
                row.invoice, purpose=f"owner:v1:{order.id}", user_id=self.actor
            ),
        )
        check(
            row.nano == plan.invoice.payment_nanoton
            and row.fee_estimate == plan.estimate.fee_nanoton
            and row.fee_reserve == s.fee_cap
            and row.reference == reference(plan.invoice.req_id)
            and order.expires_at.timestamp() <= plan.estimate.valid_until,
            "order",
        )
        offer = Offer(row.nano, row.fee_estimate, row.fee_reserve, row.replacement)
        return Purchase(
            plan,
            Sale(order, plan.invoice.product, row.revision, offer, plan.invoice, True),
        )

    async def _guard(
        self, db: AsyncConnection, account: CustomerAction, stage: Stage
    ) -> Purchase:
        item = await self.read(db, account)
        sale, plan = item.sale, item.plan
        version = await current(db, lock=True)
        policy = version.active()
        check(
            sale.order.state == stage and sale.revision == version.revision, "changed"
        )
        stock = await inventory(db, WALLET)
        fresh = Offer(
            sale.nano, sale.offer.fee, sale.offer.reserve, stock.estimate(sale.nano)
        )
        total, _ = await _risk(
            db, policy, stock, sale.product, fresh, sale, wallet=WALLET
        )
        check(total == sale.order.total and fresh == sale.offer, "cost")
        check_cost(
            total,
            fresh.replacement,
            stock.estimate(fresh.reserve),
            policy.limits(sale.product),
        )
        now = await _now(db)
        plan.validate(int(now.timestamp()))
        check(now < sale.order.expires_at, "expired")
        held = 0 if stage == Stage.QUOTED else sale.nano + sale.offer.reserve
        wallet = await statement(account, sandbox=False)
        check(
            wallet.matches
            and stock.held >= held
            and stock.held - held + sale.nano + sale.offer.reserve <= plan.balance
            and (not held or wallet.purchase_hold >= total),
            "reserve",
        )
        conflict = await db.scalar(
            text("""
            SELECT EXISTS(SELECT FROM shop.orders o JOIN shop.fragment_sales s ON s.order_id=o.id
                 WHERE s.wallet=:wallet AND o.state='unknown' AND o.id<>:key)
              OR EXISTS(SELECT FROM shop.order_events e WHERE e.state='unknown' AND e.order_id<>:key
                 AND e.detail->>'fragment_wallet'=:name AND (e.detail->>'seqno')::bigint>=:seq)
        """),
            {
                "wallet": WALLET,
                "key": sale.order.id,
                "name": str(WALLET),
                "seq": plan.seqno,
            },
        )
        check(conflict is False, "reconcile_only")
        return item

    async def review(self, user: Session) -> Purchase:
        check(user.actor_id == self.actor, "owner")
        async with self.shop.engine.begin() as db:
            return await self._guard(db, await self.account(db), Stage.QUOTED)

    async def challenge(self, user: Session, auth: OwnerProof) -> dict[str, object]:
        item = await self.review(user)
        result = await auth.begin(user, item.intent())
        check(bool(result.get("publicKey")), "passkey_required")
        return {**result, "fallback": False}

    async def authorize(
        self, user: Session, auth: OwnerProof, proof: Proof, *, rpc_timeout: float
    ) -> UUID:
        """یک گذرکلید تازه برای همین تعهد، حتی زیر سقف خودکار. هیچ کارگری این مسیر را فرا نمی‌خواند."""
        check(
            proof.assertion is not None
            and proof.password is None
            and proof.code is None,
            "passkey_required",
        )
        item = await self.review(user)
        await auth.verify(user, item.intent(), proof)
        await item.plan.refresh(rpc_timeout)
        async with self.shop.engine.begin() as db:
            account = await self.account(db)
            check(await self._guard(db, account, Stage.QUOTED) == item, "changed")
            order = item.sale.order
            check(await orders.reserve(account, order) == Stage.RESERVED, "reserve")
            await audit(
                db, self.actor, order.id, "owner_passkey", {"decision": item.decision}
            )
            return order.payment_id

    async def claim(self, payment: UUID, *, rpc_timeout: float) -> UUID:
        async with self.shop.engine.begin() as db:
            prior = await self._guard(db, await self.account(db), Stage.RESERVED)
            check(prior.sale.order.payment_id == payment, "order")
        await prior.plan.refresh(rpc_timeout)
        async with self.shop.engine.begin() as db:
            account = await self.account(db)
            item = await self._guard(db, account, Stage.RESERVED)
            check(item == prior, "changed")
            plan = item.plan
            attempt = uuid4()
            order = item.sale.order
            approved = await db.scalar(
                text("""
                SELECT detail->>'decision' FROM shop.fragment_audit WHERE order_id=:id
                AND actor=:owner AND reason='owner_passkey' AND at>clock_timestamp()-interval '60 seconds'
            """),
                {"id": order.id, "owner": self.actor},
            )
            check(approved == item.decision, "passkey_required")
            await orders.mark_dispatch(
                db,
                order,
                plan.estimate.digest,
                {
                    "fragment_wallet": str(WALLET),
                    "seqno": plan.seqno,
                    "attempt": str(attempt),
                    "decision": approved,
                    "reference": reference(plan.invoice.req_id).hex(),
                    "sender": plan.scope.sender_hash.hex(),
                },
            )
        return attempt

    async def guarded(
        self, db: AsyncConnection, payment: UUID, attempt: UUID
    ) -> Purchase:
        item = await self._guard(db, await self.account(db), Stage.UNKNOWN)
        check(item.sale.order.payment_id == payment, "order")
        proof = (
            await db.execute(
                text("""
            SELECT e.detail,e.reference,a.detail->>'decision' AS decision FROM shop.order_events e
            JOIN shop.fragment_audit a USING(order_id)
            WHERE e.order_id=:key AND e.state='unknown' AND a.reason='owner_passkey'
              AND a.actor=:owner AND a.at>clock_timestamp()-interval '60 seconds'
        """),
                {"key": item.sale.order.id, "owner": self.actor},
            )
        ).one()
        check(
            proof.reference == item.plan.estimate.digest
            and proof.decision == item.decision
            and proof.detail
            == {
                "fragment_wallet": str(WALLET),
                "seqno": item.plan.seqno,
                "attempt": str(attempt),
                "decision": item.decision,
                "reference": reference(item.plan.invoice.req_id).hex(),
                "sender": item.plan.scope.sender_hash.hex(),
            },
            "reconcile_only",
        )
        return item
