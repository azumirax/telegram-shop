"""چرخه پرونده خصوصی. تراکنش مشتری از قبل ردیف حساب را قفل کرده است."""

import hmac
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from pydantic import SecretStr
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.access import Permission
from app.appearance import MESSAGES, Message
from app.customers import CustomerAction, locked_profile
from app.evidence import normalize_pan, validate_media
from app.private_data import PrivateData
from app.rules import KycPolicy, load_policy
from app.shop import ConflictError, Shop, _clean

KINDS = ("card", "pledge", "video", "pan")
ACTIVE = ("draft", "correction", "pending")


@dataclass(frozen=True)
class Case:
    id: int
    revision: int
    state: str
    missing: tuple[str, ...]
    suffix: str | None
    correction: str | None
    reason: str
    expires_at: datetime
    policy: KycPolicy = field(default_factory=KycPolicy)
    pledge: Message | None = None


async def _log(
    db: AsyncConnection,
    key: int,
    revision: int,
    event: str,
    actor: int | None,
    kind: str | None = None,
    reason: str = "",
    *,
    notify: bool = False,
) -> None:
    await db.execute(
        text("""
        WITH entry AS (
            INSERT INTO shop.identity_log(case_id,revision,event,actor_id,kind,reason)
            VALUES (:key,:rev,:event,:actor,:kind,:reason) RETURNING id
        )
        INSERT INTO shop.identity_notices(event_id) SELECT id FROM entry WHERE :notify
    """),
        {
            "key": key,
            "rev": revision,
            "event": event,
            "actor": actor,
            "kind": kind,
            "reason": reason,
            "notify": notify,
        },
    )


async def _erase(db: AsyncConnection, key: int, *, cancel: bool = False) -> None:
    # Preserve the masked card fingerprint only for an approved account.
    await db.execute(
        text("DELETE FROM shop.identity_files WHERE case_id=:key"), {"key": key}
    )
    row = (
        await db.execute(
            text("""
        UPDATE shop.identity_cases SET
            purged_at=clock_timestamp(),revision=revision+1,correction=NULL,
            card_digest=CASE WHEN state='approved' THEN card_digest END,
            suffix=CASE WHEN state='approved' THEN suffix END,
            state=CASE WHEN :cancel THEN 'cancelled'
                WHEN state IN ('pending','draft','correction') THEN 'expired' ELSE state END
        WHERE id=:key AND purged_at IS NULL RETURNING revision,state,user_id,verified_at
    """),
            {"key": key, "cancel": cancel},
        )
    ).one()
    event = row.state if row.state in {"expired", "cancelled"} else "purged"
    await _log(
        db,
        key,
        row.revision,
        event,
        row.user_id if cancel else None,
        notify=event == "expired" and row.verified_at is not None,
    )


async def purge(engine: AsyncEngine) -> None:
    async with engine.begin() as db:
        keys = await db.scalars(
            text("""
            SELECT id FROM shop.identity_cases
            WHERE purged_at IS NULL AND expires_at<=clock_timestamp()
            ORDER BY expires_at LIMIT 100 FOR UPDATE SKIP LOCKED
        """)
        )
        for key in keys:
            await _erase(db, key)


async def current(action: CustomerAction) -> Case | None:
    row = (
        (
            await action.db.execute(
                text("""
        SELECT c.*,clock_timestamp()>=expires_at AS due,
            ARRAY(SELECT kind FROM shop.identity_files WHERE case_id=c.id) AS present
        FROM shop.identity_cases c WHERE user_id=:uid AND (verified_at IS NULL)=:trial
        ORDER BY id DESC LIMIT 1 FOR UPDATE
    """),
                {"uid": action.profile.user_id, "trial": action.profile.trial},
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        return None
    if row["due"] and row["purged_at"] is None:
        await _erase(action.db, row["id"])
        return await current(action)
    return Case(
        row["id"],
        row["revision"],
        row["state"],
        tuple(k for k in KINDS if k not in row["present"] or k == row["correction"]),
        row["suffix"],
        row["correction"],
        row["reason"],
        row["expires_at"],
        KycPolicy.model_validate(row["policy"]),
        Message.model_validate(row["pledge"]),
    )


async def _editable(action: CustomerAction, key: int, revision: int) -> Case:
    case = await current(action)
    if action.profile.full_at or not action.profile.eligible:
        raise PermissionError
    if (
        not case
        or case.id != key
        or case.revision != revision
        or case.state not in ("draft", "correction")
    ):
        raise ConflictError
    return case


async def _reload(action: CustomerAction) -> Case:
    case = await current(action)
    if case is None:
        raise ConflictError
    return case


def _purpose(case_id: int, kind: str, message: int) -> str:
    return f"identity:{case_id}:{kind}:{message}"


class Identity:
    def __init__(self, key: SecretStr, secret: SecretStr):
        if len(secret.get_secret_value()) < 32 or key == secret:
            raise ValueError("Invalid identity secret")
        self.cipher = PrivateData(key)
        self._secret = secret

    async def begin(self, action: CustomerAction) -> Case:
        uid = action.profile.user_id
        if not action.profile.eligible or action.profile.full_at:
            raise PermissionError
        case = await current(action)
        if case and case.state in ACTIVE:
            return case
        policy = action.policy.rules.kyc
        # The appearance editor may change this template after a case has started.
        saved, name = (
            await action.db.execute(
                text("""
            SELECT appearance #> '{messages,kyc_pledge_text}',shop_name FROM shop.settings WHERE singleton
        """)
            )
        ).one()
        template = (
            Message.model_validate(saved) if saved else MESSAGES["kyc_pledge_text"]
        )
        pledge = template.render(name, "")
        key = await action.db.scalar(
            text("""
            INSERT INTO shop.identity_cases(user_id,verified_at,policy,pledge,expires_at)
            VALUES (:uid,:phone,CAST(:policy AS jsonb),CAST(:pledge AS jsonb),
                clock_timestamp()+CAST(:ttl AS interval)) RETURNING id
        """),
            {
                "uid": uid,
                "phone": None if action.profile.trial else action.profile.verified_at,
                "policy": policy.model_dump_json(),
                "pledge": pledge.model_dump_json(),
                "ttl": timedelta(hours=policy.draft_hours),
            },
        )
        await _log(action.db, key, 1, "started", uid)
        return await _reload(action)

    async def save(
        self,
        action: CustomerAction,
        case_id: int,
        revision: int,
        kind: str,
        data: bytes | str,
        message_id: int,
    ) -> Case:
        case = await _editable(action, case_id, revision)
        if kind not in KINDS or type(message_id) is not int or message_id <= 0:
            raise ValueError("Invalid evidence")
        if (case.correction and kind != case.correction) or (
            kind in case.missing and case.missing[0] != kind
        ):
            raise ConflictError
        db, uid = action.db, action.profile.user_id
        if await db.scalar(
            text("""
            SELECT 1 FROM shop.identity_files WHERE case_id=:key AND message_id=:mid
        """),
            {"key": case_id, "mid": message_id},
        ):
            raise ConflictError
        if kind == "pan":
            if not isinstance(data, str):
                raise ValueError("Invalid card")
            raw = normalize_pan(data)
            digest = hmac.digest(
                self._secret.get_secret_value().encode(),
                b"card:" + raw.encode(),
                "sha256",
            )
            await db.execute(
                text("""
                UPDATE shop.identity_cases SET suffix=:suffix,card_digest=:digest WHERE id=:key
            """),
                {"key": case_id, "suffix": raw[-4:], "digest": digest},
            )
            payload = raw.encode()
        else:
            if not isinstance(data, bytes):
                raise ValueError("Invalid media")
            validate_media(kind, data)
            payload = data
        content = self.cipher.encrypt_bytes(
            payload, purpose=_purpose(case_id, kind, message_id), user_id=uid
        )
        await db.execute(
            text("""
            INSERT INTO shop.identity_files(case_id,kind,content,message_id)
            VALUES (:key,:kind,:content,:mid) ON CONFLICT(case_id,kind)
            DO UPDATE SET content=EXCLUDED.content,message_id=EXCLUDED.message_id
        """),
            {"key": case_id, "kind": kind, "content": content, "mid": message_id},
        )
        await db.execute(
            text("""
            UPDATE shop.identity_cases SET revision=revision+1,state='draft',correction=NULL,reason='',
                expires_at=clock_timestamp()+CAST(:ttl AS interval) WHERE id=:key
        """),
            {"key": case_id, "ttl": timedelta(hours=case.policy.draft_hours)},
        )
        return await _reload(action)

    async def submit(self, action: CustomerAction, case_id: int, revision: int) -> Case:
        if action.profile.trial:
            raise PermissionError
        case = await _editable(action, case_id, revision)
        if case.missing or not case.suffix:
            raise ConflictError
        changed = await action.db.scalar(
            text("""
            UPDATE shop.identity_cases SET revision=revision+1,state='pending',
                submitted_at=clock_timestamp(),expires_at=clock_timestamp()+CAST(:ttl AS interval)
            WHERE id=:key AND verified_at=:phone AND expires_at>clock_timestamp() RETURNING id
        """),
            {
                "key": case_id,
                "ttl": timedelta(days=case.policy.pending_days),
                "phone": action.profile.verified_at,
            },
        )
        if not changed:
            raise ConflictError
        await _log(
            action.db, case_id, revision + 1, "submitted", action.profile.user_id
        )
        return await _reload(action)

    async def cancel(self, action: CustomerAction, case_id: int, revision: int) -> Case:
        await _editable(action, case_id, revision)
        await _erase(action.db, case_id, cancel=True)
        return await _reload(action)


async def _authorize(shop: Shop, db: AsyncConnection, actor: int) -> None:
    (await shop.lock_policy(db)).require(actor, Permission.REVIEW_IDENTITY)


async def queue(
    shop: Shop, actor: int, page: int = 1, size: int = 10, q: str = "", state: str = ""
) -> dict[str, Any]:
    if (
        not 1 <= page <= 1_000_000
        or not 1 <= size <= 30
        or len(q) > 64
        or state not in {"", "pending", "approved", "rejected", "correction", "expired"}
    ):
        raise ValueError("Invalid filters")
    async with shop.engine.begin() as db:
        await _authorize(shop, db, actor)
        policy = await load_policy(db)
        row = (
            await db.execute(
                text("""
            WITH visible AS MATERIALIZED (
                SELECT c.id,c.user_id,c.revision,c.state,c.submitted_at,u.phone_suffix,c.suffix,
                    c.reason,c.correction,c.expires_at,c.policy->'checks' AS checks
                FROM shop.identity_cases c JOIN shop.customers u USING(user_id)
                WHERE c.submitted_at IS NOT NULL AND c.state NOT IN ('cancelled','draft')
                    AND (c.state NOT IN ('pending','correction') OR c.expires_at>clock_timestamp())
            ), filtered AS (
                SELECT * FROM visible WHERE (:state='' OR state=:state) AND
                    (:q='' OR user_id::text=:q OR 'K-'||id::text=:q)
            ), entries AS (
                SELECT * FROM filtered ORDER BY (state='pending') DESC,submitted_at,id
                    LIMIT :size OFFSET :offset
            )
            SELECT (SELECT count(*) FROM filtered) AS total,
                (SELECT jsonb_build_object('pending',count(*) FILTER(WHERE state='pending'),
                    'correction',count(*) FILTER(WHERE state='correction'),
                    'approved',count(*) FILTER(WHERE state='approved')) FROM visible) AS summary,
                (SELECT jsonb_agg(to_jsonb(e)||jsonb_build_object('events',(
                    SELECT jsonb_agg(jsonb_build_object('event',event,'kind',kind,'at',at,
                        'reason',reason,'actor_id',actor_id) ORDER BY id DESC)
                    FROM shop.identity_log WHERE case_id=e.id AND event NOT IN ('started','purged')
                ))) FROM entries e) AS items
        """),
                {
                    "page": page,
                    "size": size,
                    "offset": (page - 1) * size,
                    "q": q.strip().upper(),
                    "state": state,
                },
            )
        ).one()
        return {
            "total": row.total,
            "items": row.items or [],
            "summary": row.summary,
            "phone_limit": policy.rules.phone_limit,
            "full_limit": policy.rules.full_limit,
            "policy_revision": policy.revision,
        }


async def _pending(db: AsyncConnection, case_id: int, revision: int) -> RowMapping:
    case = (
        (
            await db.execute(
                text("""
        SELECT user_id,verified_at,policy,card_digest FROM shop.identity_cases
        WHERE id=:key AND revision=:rev AND state='pending' AND expires_at>clock_timestamp()
        FOR UPDATE
    """),
                {"key": case_id, "rev": revision},
            )
        )
        .mappings()
        .one_or_none()
    )
    if not case:
        raise ConflictError
    return case


async def media(
    shop: Shop, actor: int, key: SecretStr, case_id: int, revision: int, kind: str
) -> bytes:
    if kind not in KINDS[:3]:
        raise ValueError("Invalid evidence kind")
    async with shop.engine.begin() as db:
        await _authorize(shop, db, actor)
        case = await _pending(db, case_id, revision)
        if actor == case["user_id"]:
            raise PermissionError
        file = (
            await db.execute(
                text("""
            SELECT content,message_id FROM shop.identity_files WHERE case_id=:key AND kind=:kind
        """),
                {"key": case_id, "kind": kind},
            )
        ).one_or_none()
        if not file:
            raise ConflictError
        data = PrivateData(key).decrypt_bytes(
            file.content,
            user_id=case["user_id"],
            purpose=_purpose(case_id, kind, file.message_id),
        )
        validate_media(kind, data)
        await _log(db, case_id, revision, "viewed", actor, kind)
        return data


async def _approve(
    db: AsyncConnection,
    actor: int,
    uid: int,
    case_id: int,
    revision: int,
    digest: bytes,
    reason: str,
) -> None:
    seen = await db.scalar(
        text("""
        SELECT count(DISTINCT kind) FROM shop.identity_log
        WHERE case_id=:key AND revision=:rev AND actor_id=:actor AND event='viewed'
            AND kind IN ('card','pledge','video')
    """),
        {"key": case_id, "rev": revision, "actor": actor},
    )
    if seen != 3:
        raise ValueError("Incomplete review")
    await db.execute(
        text("SELECT pg_advisory_xact_lock(:lock)"),
        {"lock": int.from_bytes(digest[:8], signed=True)},
    )
    if await db.scalar(
        text("""
        SELECT 1 FROM shop.identity_cases WHERE state='approved' AND card_digest=:digest
    """),
        {"digest": digest},
    ):
        raise ConflictError
    await db.execute(
        text("UPDATE shop.customers SET full_at=clock_timestamp() WHERE user_id=:uid"),
        {"uid": uid},
    )
    await db.execute(
        text("""
        INSERT INTO shop.level_changes(user_id,actor_id,reason,upgraded)
        VALUES (:uid,:actor,:reason,true)
    """),
        {"uid": uid, "actor": actor, "reason": reason},
    )


async def decide(
    shop: Shop,
    actor: int,
    case_id: int,
    revision: int,
    policy_revision: int,
    decision: str,
    correction: str | None,
    checks: list[bool],
    reason: str,
) -> str:
    if decision not in {"approved", "correction", "rejected"} or (
        correction not in KINDS if decision == "correction" else correction is not None
    ):
        raise ValueError("Invalid decision")
    reason = _clean(reason, 1, 160)
    if re.search(r"(?:\d[ .-]*){5,}|https?://|@", reason):
        raise ValueError("Do not enter private data")
    async with shop.engine.begin() as db:
        await _authorize(shop, db, actor)
        if (await load_policy(db)).revision != policy_revision:
            raise ConflictError
        uid = await db.scalar(
            text("SELECT user_id FROM shop.identity_cases WHERE id=:key"),
            {"key": case_id},
        )
        if uid is None:
            raise ConflictError
        if actor == uid:
            raise PermissionError
        profile = await locked_profile(db, uid)
        case = await _pending(db, case_id, revision)
        if profile.full_at or case["verified_at"] != profile.verified_at:
            raise ConflictError
        policy = KycPolicy.model_validate(case["policy"])
        if len(checks) != len(policy.checks) or any(
            type(c) is not bool for c in checks
        ):
            raise ValueError("Invalid review checklist")
        if decision == "approved":
            if not all(checks):
                raise ValueError("Incomplete review")
            await _approve(
                db, actor, uid, case_id, revision, case["card_digest"], reason
            )
        ttl = {
            "approved": timedelta(hours=policy.approved_hours),
            "rejected": timedelta(days=policy.rejected_days),
            "correction": timedelta(days=policy.correction_days),
        }[decision]
        changed = await db.scalar(
            text("""
            UPDATE shop.identity_cases SET state=:state,revision=revision+1,reason=:reason,
                correction=:fix,expires_at=clock_timestamp()+CAST(:ttl AS interval)
            WHERE id=:key AND expires_at>clock_timestamp() RETURNING id
        """),
            {
                "key": case_id,
                "state": decision,
                "reason": reason,
                "fix": correction,
                "ttl": ttl,
            },
        )
        if not changed:
            raise ConflictError
        await _log(
            db, case_id, revision + 1, decision, actor, correction, reason, notify=True
        )
        return decision
