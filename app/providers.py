"""چرخه تنظیم، تست و تعویض اتصال سرویس با کنترل زنده مالک در تراکنش."""

import json
import re
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.phone import PhoneResult, Sender, send_result
from app.private_data import PrivateData
from app.rules import Policy, load_policy, owner_only
from app.shop import ConflictError, Shop, _clean
from app.sms_ir import SmsClient, SmsPolicy, Template

Service = Literal["sms", "gateway"]


class GatewayConfig(BaseModel):
    model_config = ConfigDict(
        strict=True, frozen=True, extra="forbid", hide_input_in_errors=True
    )

    merchant: str = Field(default="", pattern=r"^[A-Za-z0-9._-]{0,64}$")
    environment: Literal["sandbox", "live"] = "sandbox"
    callback_url: str = Field(default="", max_length=2048)
    return_url: str = Field(default="", max_length=2048)

    def validate_origin(self, origin: str) -> None:
        for value in (self.callback_url, self.return_url):
            if not value:
                continue
            url = urlsplit(value)
            if (
                not origin.startswith("https://")
                or url.scheme != "https"
                or url.netloc != urlsplit(origin).netloc
                or not url.hostname
                or url.username is not None
                or url.password is not None
                or not re.fullmatch(r"/[a-zA-Z0-9/_\-.]+", url.path)
                or ".." in url.path
                or "//" in url.path
                or value != origin.rstrip("/") + url.path
            ):
                raise ValueError("Invalid payment destination")


async def check_account(
    client: httpx.AsyncClient, key: SecretStr, config: GatewayConfig
) -> str:
    token = key.get_secret_value()
    if config.environment != "sandbox" or not token.startswith("sk_test_"):
        return "validation_error"
    try:
        response = await client.get(
            "https://a.bezanbecard.com/v1/account",
            headers={
                "Authorization": f"Bearer {token}",
                "Bezanbecard-Version": "2026-10-01",
            },
            follow_redirects=False,
            timeout=8,
        )
        if response.status_code != 200:
            return {
                401: "unauthenticated",
                403: "forbidden",
                429: "rate_limited",
            }.get(response.status_code, "unavailable")
        account = response.json()
    except httpx.HTTPError:
        return "unavailable"
    except ValueError:
        return "invalid_response"
    if (
        not isinstance(account, dict)
        or account.get("object") != "account"
        or not isinstance(account.get("id"), str)
        or not account["id"].startswith("acct_")
        or account.get("livemode") is not False
        or not isinstance(account.get("capabilities"), dict)
    ):
        return "invalid_response"
    if config.merchant and account["id"] != config.merchant:
        return "validation_error"
    if (
        account.get("status") != "active"
        or account["capabilities"].get("api") is not True
    ):
        return "forbidden"
    return "ok"


_READ = """
    SELECT p.*,k.owner_id,k.encrypted,
        coalesce(p.testing_until>clock_timestamp(),false) AS busy,
        coalesce(p.retry_at>clock_timestamp(),false) AS throttled
    FROM shop.providers p LEFT JOIN shop.provider_keys k
        ON k.id=p.key_id AND k.service=p.name
    WHERE p.name=:name
"""


async def _load(
    db: AsyncConnection, name: Service, *, write: bool = False
) -> RowMapping:
    lock = " FOR UPDATE OF p" if write else " FOR SHARE OF p"
    return (await db.execute(text(_READ + lock), {"name": name})).mappings().one()


def _cipher(key: SecretStr) -> PrivateData | None:
    try:
        return PrivateData(key)
    except ValueError:
        return None


def decrypt_key(
    cipher: PrivateData, name: Service, key_id: UUID, owner: int, encrypted: bytes
) -> SecretStr:
    return SecretStr(
        cipher.decrypt(encrypted, purpose=f"provider:{name}:{key_id}", user_id=owner)
    )


async def _replace_key(
    db: AsyncConnection, cipher: PrivateData, name: Service, owner: int, raw: str
) -> UUID:
    if not re.fullmatch(r"[!-~]{1,1024}", raw):
        raise ValueError("Invalid provider key")
    uid = uuid4()
    encrypted = cipher.encrypt(raw, purpose=f"provider:{name}:{uid}", user_id=owner)
    await db.execute(
        text("""
        INSERT INTO shop.provider_keys(id,service,owner_id,encrypted)
        VALUES (:key,:name,:actor,:encrypted)
    """),
        {"key": uid, "name": name, "actor": owner, "encrypted": encrypted},
    )
    return uid


def _audit(provider: RowMapping, sms: SmsPolicy) -> dict[str, object]:
    config = provider["gateway"]
    return {
        "enabled": provider["enabled"],
        "has_key": provider["key_id"] is not None,
        "settings": sms.model_dump()
        if provider["name"] == "sms"
        else {
            "environment": config.get("environment", "sandbox"),
            "merchant": bool(config.get("merchant")),
            "callback": bool(config.get("callback_url")),
            "return": bool(config.get("return_url")),
        },
    }


async def _audit_change(
    db: AsyncConnection,
    old: RowMapping,
    actor: int,
    reason: str,
    before: SmsPolicy,
    after: SmsPolicy,
    result: str | None = None,
) -> None:
    latest = await _load(db, old["name"])
    await db.execute(
        text("""
        INSERT INTO shop.provider_changes(service,revision,actor_id,reason,key_changed,
            enabled,previous,current_value,test_result)
        VALUES (:service,:revision,:actor,:reason,:changed,:enabled,
            CAST(:before AS jsonb),CAST(:after AS jsonb),:result)
    """),
        {
            "service": latest["name"],
            "revision": latest["revision"],
            "actor": actor,
            "reason": reason,
            "changed": latest["key_id"] != old["key_id"],
            "enabled": latest["enabled"],
            "before": json.dumps(_audit(old, before)),
            "after": json.dumps(_audit(latest, after)),
            "result": result,
        },
    )


async def _sms_policy(
    db: AsyncConnection, actor: int, policy: Policy, sms: SmsPolicy, reason: str
) -> None:
    if policy.rules.sms == sms:
        return
    revision = policy.revision + 1
    await db.execute(
        text("""
        UPDATE shop.rules SET revision=:rev,
            value=jsonb_set(value,'{sms}',CAST(:sms AS jsonb)) WHERE singleton
    """),
        {"rev": revision, "sms": sms.model_dump_json()},
    )
    await db.execute(
        text("""
        INSERT INTO shop.rule_changes(revision,actor_id,reason,previous,current_value)
        VALUES (:rev,:actor,:reason,CAST(:before AS jsonb),CAST(:after AS jsonb))
    """),
        {
            "rev": revision,
            "actor": actor,
            "reason": reason,
            "before": json.dumps(policy.rules.audit()),
            "after": json.dumps(policy.rules.model_copy(update={"sms": sms}).audit()),
        },
    )


class Providers:
    def __init__(
        self, shop: Shop, key: SecretStr, *, phone_ready: bool, panel_origin: str
    ):
        self.shop = shop
        self.cipher = _cipher(key)
        self.phone_ready = phone_ready
        self.panel_origin = panel_origin

    async def _state(
        self,
        db: AsyncConnection,
        name: Service,
        templates: list[Template] | None = None,
    ) -> dict[str, Any]:
        sms = (await load_policy(db)).rules.sms if name == "sms" else None
        row = await _load(db, name)
        history = await db.execute(
            text("""
            SELECT revision,at,reason,key_changed,enabled,test_result
            FROM shop.provider_changes WHERE service=:name ORDER BY revision DESC LIMIT 25
        """),
            {"name": name},
        )
        configured = row["key_id"] is not None
        available = self.cipher is not None and (
            self.phone_ready if name == "sms" else configured
        )
        tested = available and configured and row["last_test_result"] == "ok"
        templates = templates or []
        candidates = [t for t in templates if len(t.parameters) == 1]
        return {
            **{
                k: row[k]
                for k in (
                    "name",
                    "revision",
                    "enabled",
                    "last_test_at",
                    "last_test_result",
                    "last_error",
                    "last_operation_at",
                    "last_operation_result",
                )
            },
            "sms": sms,
            "gateway": GatewayConfig.model_validate(row["gateway"])
            if name == "gateway"
            else None,
            "configured": configured,
            "available": available,
            "can_enable": tested and name == "sms",
            "healthy": tested and not row["last_error"],
            "history": [dict(r) for r in history.mappings()],
            "templates": templates,
            "suggestion": candidates[0] if len(candidates) == 1 else None,
        }

    async def state(self, actor: int, name: Service) -> dict[str, Any]:
        async with self.shop.engine.begin() as db:
            await owner_only(self.shop, db, actor)
            return await self._state(db, name)

    def _key(self, row: RowMapping, reason: str) -> SecretStr | None:
        if not row["key_id"] or self.cipher is None:
            return None
        secret = decrypt_key(
            self.cipher, row["name"], row["key_id"], row["owner_id"], row["encrypted"]
        )
        if secret.get_secret_value() in reason:
            raise ValueError("Private value in reason")
        return secret

    async def initialize(self, actor: int, name: Service, api_key: SecretStr) -> None:
        """One-time private import. The HTTP routes never invoke this command."""
        if not self.cipher or name not in ("sms", "gateway"):
            raise ValueError("Unavailable provider")
        async with self.shop.engine.begin() as db:
            await owner_only(self.shop, db, actor)
            sms = (await load_policy(db)).rules.sms
            row = await _load(db, name, write=True)
            if row["revision"] or row["key_id"] or row["testing"] or row["enabled"]:
                raise ConflictError
            gateway = GatewayConfig.model_validate(row["gateway"])
            if name == "gateway" and gateway.environment != "sandbox":
                raise ConflictError
            key_id = await _replace_key(
                db, self.cipher, name, actor, api_key.get_secret_value()
            )
            await db.execute(
                text("""
                UPDATE shop.providers SET key_id=:key, revision=1, enabled=false,
                    gateway=CASE WHEN name='gateway' THEN CAST(:config AS jsonb) ELSE gateway END
                WHERE name=:name
            """),
                {"key": key_id, "name": name, "config": gateway.model_dump_json()},
            )
            await _audit_change(db, row, actor, "ورود اولیه از مسیر خصوصی", sms, sms)

    async def save(
        self,
        actor: int,
        name: Service,
        revision: int,
        reason: str,
        *,
        enabled: bool,
        api_key: SecretStr,
        sms: SmsPolicy | None,
        gateway: GatewayConfig | None,
    ) -> dict[str, Any]:
        async with self.shop.engine.begin() as db:
            await owner_only(self.shop, db, actor)
            policy = await load_policy(db, write=name == "sms")
            row = await _load(db, name, write=True)
            if row["revision"] != revision:
                raise ConflictError
            reason = _clean(reason, 1, 160)
            previous_key = self._key(row, reason)
            if (name == "sms") != (sms is not None) or (name == "gateway") != (
                gateway is not None
            ):
                raise ValueError("Wrong provider settings")
            if gateway:
                gateway.validate_origin(self.panel_origin)
            raw = api_key.get_secret_value()
            key_id = row["key_id"]
            previous_gateway = GatewayConfig.model_validate(row["gateway"])
            if (
                gateway
                and key_id
                and gateway.environment != previous_gateway.environment
                and (not raw or api_key == previous_key)
            ):
                raise ValueError("A new key is required when switching environments")
            if raw:
                if not self.cipher or raw in reason:
                    raise ValueError("Invalid provider key")
                key_id = await _replace_key(db, self.cipher, name, actor, raw)
            old_sms = policy.rules.sms
            new_sms = sms or old_sms
            changed = bool(
                raw
                or (gateway and gateway != previous_gateway)
                or (old_sms.template_id, old_sms.parameter)
                != (new_sms.template_id, new_sms.parameter)
            )
            if not changed and new_sms == old_sms and enabled == row["enabled"]:
                raise ValueError("Unchanged settings")
            if enabled and (
                name != "sms"
                or not self.phone_ready
                or not self.cipher
                or not key_id
                or not new_sms.template_id
                or changed
                or row["last_test_result"] != "ok"
            ):
                raise ValueError("Provider not verified")
            if sms:
                await _sms_policy(db, actor, policy, sms, reason)
            await db.execute(
                text("""
                UPDATE shop.providers SET revision=revision+1,key_id=:key,enabled=:enabled,
                    gateway=CAST(:gateway AS jsonb),testing=NULL,testing_until=NULL,
                    last_test_at=CASE WHEN NOT :reset THEN last_test_at END,
                    last_test_result=CASE WHEN NOT :reset THEN last_test_result END,
                    last_error=CASE WHEN NOT :reset THEN last_error END,
                    retry_at=CASE WHEN NOT :reset THEN retry_at END
                WHERE name=:name
            """),
                {
                    "name": name,
                    "key": key_id,
                    "enabled": enabled,
                    "reset": changed,
                    "gateway": gateway.model_dump_json() if gateway else "{}",
                },
            )
            await _audit_change(db, row, actor, reason, old_sms, new_sms)
            if raw and row["key_id"]:
                await db.execute(
                    text("""
                    DELETE FROM shop.provider_keys k WHERE id=:id
                    AND NOT EXISTS(SELECT 1 FROM shop.gateway_orders g WHERE g.key_id=k.id)
                """),
                    {"id": row["key_id"]},
                )
            return await self._state(db, name)

    async def check(
        self,
        actor: int,
        name: Service,
        revision: int,
        reason: str,
        client: httpx.AsyncClient,
    ) -> dict[str, Any]:
        claim = uuid4()
        async with self.shop.engine.begin() as db:
            await owner_only(self.shop, db, actor)
            policy = await load_policy(db)
            row = await _load(db, name, write=True)
            if row["revision"] != revision or row["busy"] or row["throttled"]:
                raise ConflictError
            reason = _clean(reason, 1, 160)
            key = self._key(row, reason)
            await db.execute(
                text("""
                UPDATE shop.providers SET testing=:claim,testing_until=clock_timestamp()+interval '30 seconds'
                WHERE name=:name
            """),
                {"claim": claim, "name": name},
            )

        templates: list[Template] = []
        if not self.cipher:
            result = "unavailable"
        elif not key:
            result = "key_missing"
        elif name == "gateway":
            config = GatewayConfig.model_validate(row["gateway"])
            result = await check_account(client, key, config)
        else:
            result, templates = await SmsClient(key, client).templates(policy.rules.sms)

        async with self.shop.engine.begin() as db:
            await owner_only(self.shop, db, actor)
            sms = (await load_policy(db)).rules.sms
            current = await _load(db, name, write=True)
            if (
                current["revision"] != revision
                or current["testing"] != claim
                or (name == "sms" and sms != policy.rules.sms)
            ):
                raise ConflictError
            await db.execute(
                text("""
                UPDATE shop.providers SET revision=revision+1,testing=NULL,testing_until=NULL,
                    last_test_at=clock_timestamp(),last_test_result=:result,
                    last_error=nullif(:result,'ok'),
                    retry_at=CASE WHEN :result='rate_limited' THEN clock_timestamp()+interval '60 seconds' END
                WHERE name=:name
            """),
                {"name": name, "result": result},
            )
            await _audit_change(db, current, actor, reason, sms, sms, result)
            return await self._state(db, name, templates)


async def sms_enabled(db: AsyncConnection) -> bool:
    return bool(
        await db.scalar(
            text("""
        SELECT enabled AND key_id IS NOT NULL FROM shop.providers WHERE name='sms'
    """)
        )
    )


async def operation(
    db: AsyncConnection, name: Service, revision: int, result: str
) -> None:
    await db.execute(
        text("""
        UPDATE shop.providers SET last_operation_at=clock_timestamp(),
            last_operation_result=:result,
            last_error=CASE WHEN :result NOT IN ('sent','paid','pending','creating','verify_payment') THEN :result END,
            retry_at=CASE WHEN :result='rate_limited' THEN clock_timestamp()+interval '60 seconds' ELSE retry_at END
        WHERE name=:name AND revision=:revision
    """),
        {"name": name, "revision": revision, "result": result},
    )


class PanelSms:
    """خواندن تنظیمات فعلی برای ارسال جدید، بدون نگه داشتن قفل حین ارتباط."""

    def __init__(self, engine: AsyncEngine, key: SecretStr, client: httpx.AsyncClient):
        self.engine = engine
        self.cipher = PrivateData(key)
        self.client = client

    async def prepare(
        self, db: AsyncConnection, policy: SmsPolicy
    ) -> Sender | PhoneResult:
        current = await load_policy(db)
        row = await _load(db, "sms")
        if not row["enabled"] or current.rules.sms != policy:
            return PhoneResult.DISABLED
        if row["throttled"]:
            return PhoneResult.LIMITED
        key = decrypt_key(
            self.cipher, "sms", row["key_id"], row["owner_id"], row["encrypted"]
        )
        return _BoundSms(self.engine, row["revision"], SmsClient(key, self.client))


@dataclass(frozen=True, repr=False)
class _BoundSms:
    engine: AsyncEngine
    revision: int
    client: SmsClient

    async def send(self, mobile: str, code: str, policy: SmsPolicy) -> PhoneResult:
        result = await self.client.send_status(mobile, code, policy)
        async with self.engine.begin() as db:
            await operation(db, "sms", self.revision, result)
        return send_result(result)
