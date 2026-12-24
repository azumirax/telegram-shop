"""خواندن وضعیت مالی و ثبت تغییرات تاییدشده با مجوز تازه مالک."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import text

from app.rules import Policy, load_policy, owner_only
from app.shop import Shop
from app.wallet import State, start_of_day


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
_ACCOUNTS = """
    SELECT c.user_id,c.created_at,c.verified_at,c.full_at,c.phone_suffix,
        COALESCE((SELECT balance_after FROM shop.journal j
                    WHERE j.user_id=c.user_id ORDER BY id DESC LIMIT 1),0) AS balance,
        COALESCE(j.total,0) AS journal_total,COALESCE(d.total,0) AS settled_total,
        GREATEST(0,CASE WHEN c.full_at IS NOT NULL THEN CAST(:full AS bigint)
            WHEN c.verified_at IS NOT NULL THEN CAST(:phone AS bigint) ELSE 0 END
            - COALESCE(j.credited,0) - COALESCE(d.reserved,0)) AS remaining
    FROM shop.customers c
    LEFT JOIN (
        SELECT user_id,sum(amount) AS total,sum(amount) FILTER (WHERE at>=:since) AS credited
        FROM shop.journal GROUP BY user_id
    ) j USING (user_id)
    LEFT JOIN (
        SELECT user_id,sum(amount) FILTER (WHERE state='settled') AS total,
            sum(amount) FILTER (WHERE state IN ('review','unknown','sending')
                OR (state='open' AND expires_at>:now)) AS reserved
        FROM shop.deposits GROUP BY user_id
    ) d USING (user_id)
"""
_QUERIES = {
    Report.CUSTOMERS: f"""
        SELECT user_id,created_at,verified_at,full_at,phone_suffix,balance,remaining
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
        SELECT * FROM (
            SELECT id,user_id,method,amount,created_at,expires_at,receipt_message,
                CASE WHEN state='open' AND expires_at<=:now THEN 'expired' ELSE state END AS state
            FROM shop.deposits
        ) AS orders
        WHERE (:q='' OR user_id::text=:q OR id::text=:q) AND (:state='' OR state=:state)
        ORDER BY created_at DESC,id DESC
    """,
    Report.JOURNAL: """
        SELECT j.id,j.deposit_id,j.user_id,j.amount,j.balance_after,d.method,j.at
        FROM shop.journal j JOIN shop.deposits d ON j.deposit_id=d.id
        WHERE :q='' OR j.user_id::text=:q OR j.deposit_id::text=:q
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
    if state:
        State(state)
    async with shop.engine.begin() as db:
        await owner_only(shop, db, actor)
        rules = (await load_policy(db)).rules
        now: datetime = (
            await db.execute(text("SELECT clock_timestamp()"))
        ).scalar_one()
        args = {
            "q": q.strip().lower(),
            "state": state,
            "size": size,
            "offset": (page - 1) * size,
            "now": now,
            "since": start_of_day(now, rules.day_start_minutes),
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
               'credited_today',(SELECT COALESCE(sum(amount),0) FROM shop.journal WHERE at>=:since))
               FROM shop.deposits) AS summary
        """
            if kind is Report.DEPOSITS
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
