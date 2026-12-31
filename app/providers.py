"""چرخه تنظیم، تست و تعویض اتصال سرویس با کنترل زنده مالک در تراکنش."""

import hmac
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

from app.bezanbecard import Contract, Environment, key_matches
from app.phone import PhoneResult, Sender, send_result
from app.private_data import PrivateData
from app.rules import Method, Rules, load_policy, owner_only, write_rules
from app.shop import ConflictError, Shop, _clean
from app.sms_ir import SmsClient, SmsPolicy, Template

Service = Literal["sms", "gateway"]
_EMPTY = SecretStr("")


class GatewayConfig(BaseModel):
    model_config = ConfigDict(
        strict=True, frozen=True, extra="forbid", hide_input_in_errors=True
    )

    merchant: str = Field(default="", pattern=r"^[A-Za-z0-9._-]{0,64}$")
    environment: Environment = "sandbox"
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


def endpoints(config: GatewayConfig, origin: str) -> GatewayConfig:
    config.validate_origin(origin)
    if config.environment not in ("sandbox", "production"):
        raise ValueError("Invalid payment environment")
    if config.merchant and not re.fullmatch(
        r"acct_[A-Za-z0-9_-]{1,59}", config.merchant
    ):
        raise ValueError("Invalid merchant identifier")
    fixed = config.model_copy(
        update={
            "return_url": origin.rstrip("/") + "/payments/bezanbecard/return",
            "callback_url": origin.rstrip("/") + "/payments/bezanbecard/webhook",
        }
    )
    fixed.validate_origin(origin)
    if (config.return_url and config.return_url != fixed.return_url) or (
        config.callback_url and config.callback_url != fixed.callback_url
    ):
        raise ValueError("Invalid endpoint")
    return fixed


async def check_account(
    client: httpx.AsyncClient, key: SecretStr, config: GatewayConfig
) -> tuple[str, str, int]:
    result = await Contract(client, config.environment).account(key)
    if result.status != "ok":
        return result.status, "", result.retry_after
    account = result.data
    uid = account.get("id")
    if (
        account.get("object") != "account"
        or not isinstance(uid, str)
        or not re.fullmatch(r"acct_[A-Za-z0-9_-]{1,59}", uid)
        or account.get("livemode") is not (config.environment == "production")
        or not isinstance(account.get("capabilities"), dict)
    ):
        return "invalid_response", "", 0
    if config.merchant and uid != config.merchant:
        return "validation_error", "", 0
    if (
        account.get("status") != "active"
        or account["capabilities"].get("api") is not True
    ):
        return "forbidden", "", 0
    return "ok", uid, 0


_READ = """
    SELECT p.*,k.owner_id,k.encrypted,
        coalesce(p.testing_until>clock_timestamp(),false) AS busy,
        coalesce(p.retry_at>clock_timestamp(),false) AS throttled
    FROM shop.providers p LEFT JOIN shop.provider_keys k
        ON k.id=p.key_id AND k.service=p.name
    WHERE p.name=:name
"""


async def _load(
    db: AsyncConnection, name: Service, *, write: bool = False, standby: bool = False
) -> RowMapping:
    lock = " FOR UPDATE OF p" if write else " FOR SHARE OF p"
    query = (
        _READ.replace("shop.providers", "shop.gateway_standby") if standby else _READ
    )
    return (await db.execute(text(query + lock), {"name": name})).mappings().one()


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
    db: AsyncConnection,
    cipher: PrivateData,
    name: Service,
    owner: int,
    raw: str,
    environment: Environment = "sandbox",
) -> UUID:
    if not re.fullmatch(r"[!-~]{1,1024}", raw):
        raise ValueError("Invalid provider key")
    if name == "gateway" and not key_matches(raw, environment):
        raise ValueError("Key does not match environment")
    uid = uuid4()
    encrypted = cipher.encrypt(raw, purpose=f"provider:{name}:{uid}", user_id=owner)
    await db.execute(
        text("""
        INSERT INTO shop.provider_keys(id,service,owner_id,encrypted,environment)
        VALUES (:key,:name,:actor,:encrypted,:environment)
    """),
        {
            "key": uid,
            "environment": environment,
            "name": name,
            "actor": owner,
            "encrypted": encrypted,
        },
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
            "config_revision": provider["config_revision"],
            "merchant": bool(config.get("merchant")),
            "return_configured": provider["return_id"] is not None,
            "webhook_configured": provider["webhook_id"] is not None,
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
    *,
    profile: RowMapping | None = None,
) -> None:
    previous_keys = profile if profile is not None else old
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
            "changed": any(
                latest[k] != previous_keys[k]
                for k in ("key_id", "webhook_id", "return_id")
            ),
            "enabled": latest["enabled"],
            "before": json.dumps(_audit(old, before)),
            "after": json.dumps(_audit(latest, after)),
            "result": result,
        },
    )


async def signing_secret(
    db: AsyncConnection, cipher: PrivateData, kind: str, uid: UUID
) -> SecretStr:
    row = (
        await db.execute(
            text(
                "SELECT owner_id, encrypted FROM shop.signing_keys WHERE id=:id AND kind=:kind"
            ),
            {"id": uid, "kind": kind},
        )
    ).one()
    return SecretStr(
        cipher.decrypt(
            row.encrypted, purpose=f"payment:{kind}:{uid}", user_id=row.owner_id
        )
    )


async def _signing(
    db: AsyncConnection,
    cipher: PrivateData | None,
    actor: int,
    row: RowMapping,
    kind: str,
    value: SecretStr,
    reason: str,
) -> UUID | None:
    current: UUID | None = row[kind + "_id"]
    if (
        cipher
        and current
        and (await signing_secret(db, cipher, kind, current)).get_secret_value()
        in reason
    ):
        raise ValueError("Private value in reason")
    raw = value.get_secret_value()
    if not raw:
        return current
    prefix = "rds_" if kind == "return" else "whsec_"
    if (
        not cipher
        or row["name"] != "gateway"
        or not re.fullmatch(prefix + r"[!-~]{1,1018}", raw)
        or raw in reason
    ):
        raise ValueError("Invalid signing secret")
    environment = row["gateway"].get("environment", "sandbox")
    # Old bindings remain valid for outstanding events. A key shared across
    # environments would make a signed browser return ambiguous.
    others = await db.execute(
        text(
            "SELECT id,environment,owner_id,encrypted FROM shop.signing_keys WHERE kind=:kind"
        ),
        {"kind": kind},
    )
    for other in others:
        existing = cipher.decrypt(
            other.encrypted,
            purpose=f"payment:{kind}:{other.id}",
            user_id=other.owner_id,
        )
        if hmac.compare_digest(raw, existing):
            if other.environment != environment:
                raise ValueError("Signing secrets must be independent")
            return UUID(str(other.id))
    uid = uuid4()
    encrypted = cipher.encrypt(raw, purpose=f"payment:{kind}:{uid}", user_id=actor)
    await db.execute(
        text(
            "INSERT INTO shop.signing_keys(id,kind,owner_id,encrypted,environment) VALUES (:id,:kind,:owner,:value,:env)"
        ),
        {
            "id": uid,
            "kind": kind,
            "owner": actor,
            "value": encrypted,
            "env": environment,
        },
    )
    return uid


def _limits(rules: Rules) -> bool:
    return bool(
        rules.minimum
        and rules.maximum
        and max(1000, rules.minimum) <= min(200_000_000, rules.maximum)
    )


def _clean_reason(value: str) -> str:
    if re.search(r"(?:rds_|whsec_|[sr]k_)", value):
        raise ValueError("Private value in reason")
    return _clean(value, 1, 160)


class Providers:
    def __init__(
        self,
        shop: Shop,
        key: SecretStr,
        *,
        phone_ready: bool,
        panel_origin: str,
        production_allowed: bool = False,
    ):
        self.shop = shop
        self.cipher = _cipher(key)
        self.phone_ready = phone_ready
        self.panel_origin = panel_origin
        self.production_allowed = production_allowed

    async def _state(
        self,
        db: AsyncConnection,
        name: Service,
        templates: list[Template] | None = None,
        environment: Environment | None = None,
    ) -> dict[str, Any]:
        rules = (await load_policy(db)).rules
        sms = rules.sms if name == "sms" else None
        selected = row = await _load(db, name)
        mode = (
            selected["gateway"].get("environment", "sandbox")
            if name == "gateway"
            else None
        )
        if environment is not None and environment != mode:
            if name != "gateway":
                raise ValueError("Wrong provider")
            row = await _load(db, name, standby=True)
        history = await db.execute(
            text("""
            SELECT revision,at,reason,key_changed,enabled,test_result,
                    current_value #>> '{settings,environment}' AS environment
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
                    "config_revision",
                    "enabled",
                    "last_test_at",
                    "last_test_result",
                    "last_error",
                    "last_operation_at",
                    "last_operation_result",
                )
            },
            "revision": selected["revision"],
            "selected_environment": mode,
            "limits_ready": _limits(rules),
            "encryption_ready": self.cipher is not None,
            "production_allowed": self.production_allowed,
            "sms": sms,
            "gateway": GatewayConfig.model_validate(row["gateway"])
            if name == "gateway"
            else None,
            "configured": configured,
            "available": available,
            "return_configured": row["return_id"] is not None,
            "webhook_configured": row["webhook_id"] is not None,
            "connected": row["last_test_result"]
            in (
                "ok",
                "template_pending",
                "template_rejected",
                "template_invalid",
                "template_missing",
            ),
            "template_count": row["template_count"],
            "can_enable": tested
            and selected is row
            and (mode != "production" or self.production_allowed)
            and (
                name == "sms"
                or bool(
                    row["return_id"]
                    and row["webhook_id"]
                    and row["gateway"].get("merchant")
                    and _limits(rules)
                )
            ),
            "healthy": tested and not row["last_error"],
            "history": [dict(r) for r in history.mappings()],
            "templates": templates,
            "suggestion": candidates[0] if len(candidates) == 1 else None,
        }

    async def state(
        self, actor: int, name: Service, environment: Environment | None = None
    ) -> dict[str, Any]:
        async with self.shop.engine.begin() as db:
            await owner_only(self.shop, db, actor)
            return await self._state(db, name, environment=environment)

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
                UPDATE shop.providers SET key_id=:key, revision=1, config_revision=1, enabled=false,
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
        sms: SmsPolicy | None,
        gateway: GatewayConfig | None,
    ) -> dict[str, Any]:
        return await self._save(
            actor,
            name,
            revision,
            reason,
            enabled=enabled,
            api_key=_EMPTY,
            sms=sms,
            gateway=gateway,
        )

    async def _save(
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
        return_secret: SecretStr = _EMPTY,
        webhook_secret: SecretStr = _EMPTY,
        revoke: Literal["api_key", "return_secret", "webhook_secret"] | None = None,
        credentials_only: bool = False,
    ) -> dict[str, Any]:
        async with self.shop.engine.begin() as db:
            await owner_only(self.shop, db, actor)
            policy = await load_policy(db, write=True)
            row = await _load(db, name, write=True)
            if row["revision"] != revision:
                raise ConflictError
            reason = _clean_reason(reason)
            current_key = self._key(row, reason)
            if (name == "sms") != (sms is not None) or (name == "gateway") != (
                gateway is not None
            ):
                raise ValueError("Wrong provider settings")
            selected = row
            switching = False
            if credentials_only:
                # Rotation may need to disable an account after its HTTPS origin disappeared.
                # Do not switch profiles or write another origin, merchant or SMS policy.
                if (
                    enabled
                    or (sms and sms != policy.rules.sms)
                    or (
                        gateway
                        and gateway != GatewayConfig.model_validate(row["gateway"])
                    )
                ):
                    raise ConflictError
            elif gateway:
                gateway = endpoints(gateway, self.panel_origin)
                switching = gateway.environment != row["gateway"].get(
                    "environment", "sandbox"
                )
                if switching:
                    if enabled:
                        raise ValueError("Change environments while disabled")
                    await db.execute(text("SELECT shop.switch_gateway()"))
                    row = await _load(db, name, write=True)
                    current_key = self._key(row, reason)
                    if (
                        row["gateway"].get("environment", "sandbox")
                        != gateway.environment
                    ):
                        raise ConflictError
            raw = api_key.get_secret_value()
            if current_key and raw == current_key.get_secret_value():
                raw = ""
            key_id = row["key_id"]
            previous_gateway = GatewayConfig.model_validate(row["gateway"])
            if (
                gateway
                and not credentials_only
                and not previous_gateway.return_url
                and not previous_gateway.callback_url
            ):
                # Initial private provisioning has no web form to save the two
                # server-defined endpoints. Compare with the same validated defaults.
                previous_gateway = endpoints(previous_gateway, self.panel_origin)
            rid = await _signing(
                db, self.cipher, actor, row, "return", return_secret, reason
            )
            wid = await _signing(
                db, self.cipher, actor, row, "webhook", webhook_secret, reason
            )
            if raw:
                if not self.cipher or raw in reason:
                    raise ValueError("Invalid provider key")
                key_id = await _replace_key(
                    db,
                    self.cipher,
                    name,
                    actor,
                    raw,
                    gateway.environment if gateway else "sandbox",
                )
            if revoke == "api_key":
                key_id = None
            elif revoke == "return_secret":
                rid = None
            elif revoke == "webhook_secret":
                wid = None
            old_sms = policy.rules.sms
            new_sms = sms or old_sms
            changed = bool(
                key_id != row["key_id"]
                or rid != row["return_id"]
                or wid != row["webhook_id"]
                or (gateway and gateway != previous_gateway)
                or (old_sms.template_id, old_sms.parameter)
                != (new_sms.template_id, new_sms.parameter)
            )
            if (
                not switching
                and not changed
                and new_sms == old_sms
                and enabled == row["enabled"]
            ):
                raise ValueError("Unchanged settings")
            if enabled and (
                (name == "sms" and (not self.phone_ready or not new_sms.template_id))
                or (
                    gateway
                    and (
                        (
                            gateway.environment == "production"
                            and not self.production_allowed
                        )
                        or not gateway.merchant
                        or not rid
                        or not wid
                        or not _limits(policy.rules)
                    )
                )
                or not self.cipher
                or not key_id
                or changed
                or row["last_test_result"] != "ok"
            ):
                raise ValueError("Provider not verified")
            methods = list(policy.rules.methods)
            if gateway:
                if enabled and Method.GATEWAY not in methods:
                    methods.append(Method.GATEWAY)
                if not enabled and Method.GATEWAY in methods:
                    methods.remove(Method.GATEWAY)
            updated = Rules.model_validate(
                {**policy.rules.model_dump(), "sms": new_sms, "methods": tuple(methods)}
            )
            if updated != policy.rules:
                await write_rules(db, actor, policy, updated, reason)
            await db.execute(
                text("""
                UPDATE shop.providers SET revision=revision+1,key_id=:key,enabled=:enabled,
                    config_revision=CASE WHEN :reset THEN revision+1 ELSE config_revision END,
                    last_operation_at=CASE WHEN NOT :reset THEN last_operation_at END,
                    last_operation_result=CASE WHEN NOT :reset THEN last_operation_result END,
                    gateway=CAST(:gateway AS jsonb),return_id=:rid, webhook_id=:wid,template_count=CASE WHEN NOT :reset THEN template_count END,testing=NULL,testing_until=NULL,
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
                    "rid": rid,
                    "wid": wid,
                    "gateway": gateway.model_dump_json() if gateway else "{}",
                },
            )
            await _audit_change(
                db, selected, actor, reason, old_sms, new_sms, profile=row
            )
            if key_id != row["key_id"] and row["key_id"]:
                await db.execute(
                    text("""
                    DELETE FROM shop.provider_keys k WHERE id=:id
                    AND NOT EXISTS(SELECT 1 FROM shop.payments p WHERE p.key_id=k.id)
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
            reason = _clean_reason(reason.strip() or "بررسی اتصال")
            key = self._key(row, reason)
            await db.execute(
                text("""
                UPDATE shop.providers SET testing=:claim,testing_until=clock_timestamp()+interval '30 seconds'
                WHERE name=:name
            """),
                {"claim": claim, "name": name},
            )

        templates: list[Template] = []
        merchant = ""
        retry = 0
        count = None
        if not self.cipher:
            result = "unavailable"
        elif not key:
            result = "key_missing"
        elif name == "gateway":
            config = GatewayConfig.model_validate(row["gateway"])
            result, merchant, retry = await check_account(client, key, config)
        else:
            sender = SmsClient(key, client)
            result, templates = await sender.templates(policy.rules.sms)
            count = sender.template_count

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
                    last_test_at=clock_timestamp(),last_test_result=:result,template_count=:count,
                    gateway=CASE WHEN CAST(:merchant AS text)<>'' THEN jsonb_set(gateway,'{merchant}',to_jsonb(CAST(:merchant AS text))) ELSE gateway END,
                    last_error=nullif(:result,'ok'),
                    retry_at=CASE WHEN :result='rate_limited' THEN clock_timestamp()+make_interval(secs=>:retry) END
                WHERE name=:name
            """),
                {
                    "name": name,
                    "result": result,
                    "count": count,
                    "merchant": merchant,
                    "retry": retry or 60,
                },
            )
            await _audit_change(db, current, actor, reason, sms, sms, result)
            return await self._state(db, name, templates)


def connection_issues(row: RowMapping) -> list[str]:
    # The operator's switch can stay on after a later account/template check fails.
    issues = []
    if not row["enabled"]:
        issues.append("disabled")
    if not row["key_id"]:
        issues.append("api_key")
    if row["last_test_result"] != "ok":
        issues.append("test")
    if row["throttled"]:
        issues.append("throttled")
    return issues


async def sms_enabled(db: AsyncConnection) -> bool:
    row = (
        (
            await db.execute(
                text("""
        SELECT enabled, key_id, last_test_result,
               coalesce(retry_at>clock_timestamp(),false) AS throttled
        FROM shop.providers WHERE name='sms'
    """)
            )
        )
        .mappings()
        .one()
    )
    return not connection_issues(row)


async def operation(
    db: AsyncConnection, name: Service, revision: int, result: str, *, retry: int = 60
) -> None:
    await db.execute(
        text("""
        UPDATE shop.providers SET last_operation_at=clock_timestamp(),
            last_operation_result=:result,
            last_error=CASE WHEN :result NOT IN ('sent','paid','pending','requires_payment','processing','partially_paid','succeeded','expired','canceled') THEN :result END,
            retry_at=CASE WHEN :result='rate_limited' THEN greatest(retry_at,clock_timestamp()+make_interval(secs=>:retry)) ELSE retry_at END
        WHERE name=:name AND revision=:revision
    """),
        {"name": name, "revision": revision, "result": result, "retry": retry},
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
        if current.rules.sms != policy or not policy.template_id:
            return PhoneResult.DISABLED
        issues = connection_issues(row)
        if issues:
            return (
                PhoneResult.LIMITED if issues == ["throttled"] else PhoneResult.DISABLED
            )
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
