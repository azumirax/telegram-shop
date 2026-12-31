"""خواندن وضعیت مالی و ثبت تغییرات تاییدشده با مجوز تازه مالک."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import text

from app.access import Permission, Role
from app.customers import TRIAL_LIMIT, CustomerAction, locked_profile
from app.rules import Policy, load_policy, owner_only
from app.sales_mode import control
from app.shop import Shop
from app.wallet import ORDER_CHARGES, State, start_of_day


class Report(StrEnum):
    CUSTOMERS = "customers"
    DEPOSITS = "deposits"
    JOURNAL = "journal"
    RECONCILIATION = "reconciliation"
    HISTORY = "rules/history"


async def current_policy(shop: Shop, actor: int) -> Policy:
    async with shop.engine.begin() as db:
        await owner_only(shop, db, actor)
        return await load_policy(db)


# Project only the fields needed by the panel. Never include a phone digest,
# transfer fingerprint, credential or receipt content in a report.
_ACCOUNTS = f"""
    SELECT c.user_id,c.created_at,c.verified_at,c.full_at,c.phone_suffix,c.trial,
        COALESCE((SELECT balance_after FROM shop.journal j
                    WHERE j.sandbox=c.trial AND j.user_id=c.user_id ORDER BY id DESC LIMIT 1),0) AS balance,
        COALESCE(j.total,0) AS journal_total,COALESCE(d.total,0)+COALESCE(t.total,0)-COALESCE(o.spent,0) AS settled_total,
        GREATEST(0,CASE WHEN c.trial THEN CAST(:trial_limit AS bigint)
            WHEN c.full_at IS NOT NULL THEN CAST(:full AS bigint)
            WHEN c.verified_at IS NOT NULL THEN CAST(:phone AS bigint) ELSE 0 END
            - COALESCE(j.credited,0) - COALESCE(d.reserved,0)) AS remaining
    FROM (
        SELECT user_id,created_at,verified_at,full_at,phone_suffix,
            (user_id=ANY(CAST(:trial_users AS bigint[]))) AS trial
        FROM shop.customers
    ) c
    LEFT JOIN (
        SELECT user_id,sandbox,sum(amount) AS total,sum(amount) FILTER (WHERE deposit_id IS NOT NULL AND at>=:since) AS credited
        FROM shop.journal GROUP BY user_id,sandbox
    ) j ON j.user_id=c.user_id AND j.sandbox=c.trial
    LEFT JOIN (
        SELECT user_id,sandbox,sum(amount) FILTER (WHERE state='settled') AS total,
            sum(amount) FILTER (WHERE state IN ('review','unknown','sending','open')) AS reserved
        FROM shop.deposits GROUP BY user_id,sandbox
     ) d ON d.user_id=c.user_id AND d.sandbox=c.trial
    LEFT JOIN (
        SELECT i.user_id,i.sandbox,sum(i.amount) AS total FROM shop.ton_invoices i
        JOIN shop.ton_incoming t ON i.id=t.invoice_id WHERE t.outcome='credited'
        GROUP BY i.user_id,i.sandbox
    ) t ON t.user_id=c.user_id AND t.sandbox=c.trial
    LEFT JOIN (
        SELECT user_id,sandbox,sum(total) AS spent FROM ({ORDER_CHARGES}) charges WHERE paid
        GROUP BY user_id,sandbox
    ) o ON o.user_id=c.user_id AND o.sandbox=c.trial
"""
_QUERIES = {
    Report.CUSTOMERS: f"""
        SELECT user_id,created_at,verified_at,full_at,phone_suffix,trial,balance,remaining
        FROM ({_ACCOUNTS}) AS accounts WHERE :q='' OR user_id::text=:q
        ORDER BY created_at DESC,user_id DESC
    """,
    Report.RECONCILIATION: f"""
        SELECT user_id,balance,journal_total,settled_total,
            (balance=journal_total AND journal_total=settled_total) AS matches
        FROM ({_ACCOUNTS}) AS accounts WHERE :q='' OR user_id::text=:q
        ORDER BY matches,user_id DESC
    """,
    Report.DEPOSITS: """
        SELECT d.id,d.user_id,d.method,d.amount,d.created_at,d.state,r.received_at,d.sandbox,
            p.result AS gateway_status,p.expected_rial,p.received_rial,
            CASE WHEN c.full_at IS NOT NULL THEN 2 WHEN c.verified_at IS NOT NULL OR d.sandbox THEN 1 ELSE 0 END AS level,
            CASE WHEN :owner THEN (
                SELECT jsonb_agg(h ORDER BY h.created_at DESC) FROM (
                    SELECT actor_id,event,reason,related_id,bank_amount,at AS created_at
                    FROM shop.receipt_history WHERE deposit_id=d.id
                ) h
            ) END AS history,
            COALESCE(r.revision,0) AS revision,COALESCE(r.issue,p.flagged,false) AS issue,
            COALESCE(r.issue_reason,'') AS issue_reason, r.image IS NOT NULL AS has_receipt,
            COALESCE((SELECT reason FROM shop.deposit_events WHERE deposit_id=d.id
                    AND state=d.state AND state IN ('settled','rejected')),'') AS reason,
            (SELECT related_id FROM shop.receipt_history WHERE deposit_id=d.id AND related_id IS NOT NULL
                AND :owner ORDER BY revision DESC LIMIT 1) AS related_id
        FROM shop.deposits d JOIN shop.customers c ON c.user_id=d.user_id LEFT JOIN shop.receipts r ON r.deposit_id=d.id
        LEFT JOIN shop.payments p ON p.operation=d.id
        WHERE (:q='' OR d.user_id::text=:q OR d.id::text=:q)
            AND (:state='' OR d.state=:state OR (:state='issue' AND (r.issue OR p.flagged)) OR (:state='queue' AND (r.issue OR d.state='review')))
            AND (:owner OR (d.method='card' AND (r.deposit_id IS NOT NULL OR d.state='review')))
        ORDER BY r.issue DESC NULLS LAST, d.created_at DESC,d.id DESC
    """,
    Report.JOURNAL: """
        SELECT j.id,j.deposit_id,COALESCE(j.order_id,j.refund_order_id) AS order_id,j.ton_invoice_id,j.user_id,j.amount,j.balance_after,
            COALESCE(d.method,CASE WHEN j.refund_order_id IS NOT NULL THEN 'refund' WHEN j.order_id IS NULL THEN 'ton' ELSE 'purchase' END) AS method,j.at
        FROM shop.journal j LEFT JOIN shop.deposits d ON j.deposit_id=d.id
        WHERE NOT j.sandbox AND (:q='' OR j.user_id::text=:q OR COALESCE(j.deposit_id,j.order_id,j.refund_order_id,j.ton_invoice_id)::text=:q)
        ORDER BY j.id DESC
    """,
    Report.HISTORY: """
        SELECT revision,actor_id,at,reason,previous,current_value
        FROM shop.rule_changes ORDER BY revision DESC
    """,
}


async def report(
    shop: Shop,
    actor: int,
    kind: Report,
    page: int,
    size: int,
    q: str = "",
    state: str = "",
) -> dict[str, object]:
    if not 1 <= page <= 1_000_000 or not 1 <= size <= 30 or len(q) > 64:
        raise ValueError("Invalid filters")
    if state and state not in {"issue", "queue"}:
        State(state)
    async with shop.engine.begin() as db:
        policy = await shop.lock_policy(db)
        if kind == Report.DEPOSITS:
            policy.require(actor, Permission.REVIEW_RECEIPT)
        elif policy.role_for(actor) != Role.OWNER:
            raise PermissionError
        rules = (await load_policy(db)).rules
        now: datetime = (
            await db.execute(text("SELECT clock_timestamp()"))
        ).scalar_one()
        args = {
            "q": q.strip().lower(),
            "state": state,
            "size": size,
            "offset": (page - 1) * size,
            "owner": policy.role_for(actor) == Role.OWNER,
            "since": start_of_day(now, rules.day_start_minutes),
            "trial_users": [
                uid
                for uid in (shop.owner_id, shop.manager_id)
                if uid
                and kind == Report.CUSTOMERS
                and (await control(db)).scope(shop, uid).sandbox
            ],
            "trial_limit": TRIAL_LIMIT,
            "phone": rules.phone_limit or 0,
            "full": rules.full_limit or 0,
        }
        # Only the enum chooses SQL. All user-supplied values are bound separately.
        query = _QUERIES[kind]
        summary = (
            """
            , (SELECT jsonb_build_object(
               'review',count(*) FILTER(WHERE state='review'),
               'unknown',count(*) FILTER(WHERE state IN ('sending','unknown')),
               'credited_today',(SELECT COALESCE(sum(amount),0) FROM shop.journal WHERE NOT sandbox AND deposit_id IS NOT NULL AND at>=:since))
               FROM shop.deposits WHERE NOT sandbox) AS summary
        """
            if kind is Report.DEPOSITS and policy.role_for(actor) == Role.OWNER
            else ""
        )
        rows = (
            await db.execute(
                text(f"""
            WITH entries AS MATERIALIZED ({query})
            SELECT (SELECT count(*) FROM entries) AS total,
                (SELECT jsonb_agg(page_items) FROM
                   (SELECT * FROM entries LIMIT :size OFFSET :offset) AS page_items) AS items {summary}
        """),
                args,
            )
        ).one()
        return {**dict(rows._mapping), "items": rows.items or []}


async def credit_info(shop: Shop, actor: int, user_id: int) -> dict[str, object]:
    from app.rules import Method
    from app.wallet import statement

    async with shop.engine.begin() as db:
        (await shop.lock_policy(db)).require(actor, Permission.MANUAL_CREDIT)
        policy = await load_policy(db)
        state = await control(db)
        scope = state.scope(shop, user_id)
        if scope.sandbox:
            state.scope(shop, actor).require(True)
        scope.require(scope.sandbox)
        p = await locked_profile(
            db, user_id, trial_owner_id=user_id if scope.sandbox else 0
        )
        info = await statement(CustomerAction(db, p, policy))
        return {
            "sales_revision": scope.revision,
            "customer": {
                "user_id": user_id,
                "created_at": p.created_at,
                "phone_suffix": p.phone_suffix,
                "trial": p.trial,
                "verified_at": p.verified_at,
                "full_at": p.full_at,
                "remaining": info.remaining,
                "balance": info.balance,
            },
            "minimum": policy.rules.minimum,
            "maximum": policy.rules.maximum,
            "enabled": Method.MANUAL in policy.rules.methods and info.matches,
        }
