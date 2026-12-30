"""تنها مرجع تغییر تنظیمات در وب و تلگرام."""

import re
from dataclasses import dataclass, replace

from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.access import AccessPolicy, Permission, Role
from app.appearance import MESSAGE_LABELS, Appearance, Button

DEFAULT_NAME = "هما"
_GRANT_LABELS = {
    Permission.REVIEW_RECEIPT: "بررسی رسید",
    Permission.MANUAL_CREDIT: "شارژ دستی",
    Permission.MANAGE_APPEARANCE: "مدیریت ظاهر و منوها",
    Permission.VIEW_SETTINGS: "مشاهده تنظیمات",
    Permission.EDIT_SETTINGS: "ویرایش تنظیمات",
    Permission.REVIEW_IDENTITY: "بررسی احراز کامل",
    Permission.VIEW_HISTORY: "مشاهده تاریخچه",
}
_COLORS = {"primary": "آبی", "success": "سبز", "danger": "قرمز", "default": "پیش‌فرض"}
_GROUPS = {
    "labels": "عنوان پیام‌ها",
    "ton": "خرید و واریز TON",
    "ton_admin": "مدیریت TON",
    "service": "خدمات تلگرام",
    "service_admin": "مدیریت خدمات تلگرام",
    "finance": "امور مالی",
    "menus": "گروه‌های ظاهر",
    "editor_tools": "ابزار ویرایش",
    "settings": "تنظیمات",
    "kyc": "احراز کامل",
    "identity": "عضویت و حساب",
    "payments": "افزایش موجودی",
    "main": "مشتری",
    "admin": "پنل",
    "editor": "ویرایش",
    "management": "مدیریت",
    "shared": "مشترک",
}
_READ = "SELECT revision, shop_name, manager_id, grants, appearance FROM shop.settings WHERE singleton"
_INVALID = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


class ConflictError(Exception):
    """نسخه قبلی دیگر معتبر نیست."""


@dataclass(frozen=True, slots=True)
class Snapshot:
    revision: int
    policy: AccessPolicy
    shop_name: str
    appearance: Appearance
    owner_name: str
    manager_name: str
    trial_owner_id: int = 0


def _clean(value: str, low: int, high: int) -> str:
    value = value.strip()
    if low == 0 and not value:
        return ""
    if (
        not low <= len(value) <= high
        or _INVALID.search(value)
        or not value.replace("\u200c", "").strip()
    ):
        raise ValueError("Invalid text")
    return value


def _describe_button(b: Button) -> str:
    state = "نمایان" if b.visible else "پنهان"
    icon = "پرمیوم" if b.custom_emoji_id else "معمولی"
    return f"{b.label} · {_COLORS[b.color]} · {icon} · {_GROUPS[b.group]} · ردیف {b.row}، جایگاه {b.position} · {state}"


def _appearance_diff(left: Appearance, right: Appearance) -> tuple[str, str]:
    changed = [k for k, b in left.buttons.items() if b != right.buttons[k]]
    messages = [k for k, m in left.messages.items() if m != right.messages[k]]

    def describe(a: Appearance) -> str:
        lines = [_describe_button(a.buttons[k]) for k in changed]
        for k in messages:
            msg = a.messages[k]
            kind = "ساده" if msg.html == msg.plain else "قالب‌دار"
            lines.append(f"{MESSAGE_LABELS[k]} ({kind}) · {msg.plain}")
            if msg.custom_plain:
                lines.append(msg.html)
        return "\n".join(lines)

    return describe(left), describe(right)


def _grant_text(grants: frozenset[Permission]) -> str:
    return (
        "، ".join(label for key, label in _GRANT_LABELS.items() if key in grants)
        or "بدون مجوز"
    )


class Shop:
    def __init__(
        self,
        engine: AsyncEngine,
        owner_id: int,
        manager_id: int | None,
        owner_name: str,
        manager_name: str,
        *,
        trial_owner_id: int = 0,
        production_allowed: bool = False,
        market_setup: bool = False,
    ):
        self.engine = engine
        self._base = AccessPolicy(owner_id, manager_id)
        self.owner_id = owner_id
        self.manager_id = manager_id
        self.production_allowed = production_allowed
        self.market_setup = market_setup
        self.trial_owner_id = trial_owner_id if trial_owner_id == owner_id else 0
        self._owner_name = _clean(owner_name, 1, 64)
        self._manager_name = _clean(manager_name, 1, 64)

    def _snapshot(self, row: RowMapping) -> Snapshot:
        policy = self._base
        # تعویض حساب مدیر در محیط، مجوزهای مدیر قبلی را منتقل نمی‌کند.
        if policy.manager_id is not None and row["manager_id"] == policy.manager_id:
            policy = replace(
                policy, grants=frozenset(Permission(p) for p in row["grants"])
            )
        return Snapshot(
            row["revision"],
            policy,
            row["shop_name"],
            Appearance.model_validate(row["appearance"]),
            self._owner_name,
            self._manager_name,
            self.trial_owner_id,
        )

    async def lock_policy(self, db: AsyncConnection) -> AccessPolicy:
        row = (await db.execute(text(_READ + " FOR SHARE"))).mappings().one()
        return self._snapshot(row).policy

    async def snapshot(self) -> Snapshot:
        async with self.engine.connect() as db:
            row = (await db.execute(text(_READ))).mappings().one()
        return self._snapshot(row)

    async def change_name(
        self, actor_id: int, revision: int, shop_name: str, reason: str
    ) -> Snapshot:
        return await self._change(
            actor_id, revision, Permission.EDIT_SETTINGS, reason, shop_name
        )

    async def change_grants(
        self, actor_id: int, revision: int, grants: frozenset[Permission], reason: str
    ) -> Snapshot:
        return await self._change(
            actor_id, revision, Permission.MANAGE_ACCESS, reason, grants
        )

    async def change_appearance(
        self, actor_id: int, revision: int, appearance: Appearance, reason: str
    ) -> Snapshot:
        return await self._change(
            actor_id, revision, Permission.MANAGE_APPEARANCE, reason, appearance
        )

    async def _change(
        self,
        actor_id: int,
        revision: int,
        action: Permission,
        reason: str,
        value: str | frozenset[Permission] | Appearance,
    ) -> Snapshot:
        async with self.engine.begin() as db:
            row = (await db.execute(text(_READ + " FOR UPDATE"))).mappings().one()
            old = self._snapshot(row)
            old.policy.require(actor_id, action)
            if old.revision != revision:
                raise ConflictError
            state, kind, before, after = _apply(old, action, value)
            sensitive = action == Permission.MANAGE_ACCESS or pledge_changed(
                old.appearance, state.appearance
            )
            reason = _clean(reason, int(sensitive), 160)
            role = old.policy.role_for(actor_id)
            await db.execute(
                text("""
                UPDATE shop.settings
                SET revision=:revision,shop_name=:name,manager_id=:manager_id,
                    grants=CAST(:grants AS text[]),appearance=CAST(:appearance AS jsonb)
                WHERE singleton
            """),
                {
                    "revision": state.revision,
                    "name": state.shop_name,
                    "manager_id": state.policy.manager_id,
                    "grants": sorted(state.policy.grants),
                    "appearance": state.appearance.model_dump_json(),
                },
            )
            await db.execute(
                text("""
                INSERT INTO shop.activity
                    (revision,actor,role,source,kind,previous,current_value,reason)
                VALUES (:revision,:actor,:role,:source,:kind,:before,:after,:reason)
            """),
                {
                    "revision": state.revision,
                    "actor": state.owner_name
                    if role is Role.OWNER
                    else state.manager_name,
                    "role": role.value,
                    "source": "telegram" if kind == "appearance" else "web",
                    "kind": kind,
                    "before": before,
                    "after": after,
                    "reason": reason,
                },
            )
        return state

    async def history(
        self,
        actor_id: int,
        q: str = "",
        source: str = "",
        role: str = "",
        days: int = 0,
        page: int = 1,
        size: int = 4,
        kind: str = "",
    ) -> dict[str, object]:
        if (
            days not in (0, 1, 7, 30)
            or page < 1
            or not 1 <= size <= 30
            or len(q) > 100
            or role not in ("", "owner", "manager", "system")
            or source not in ("", "telegram", "web", "system")
            or kind not in ("", "settings", "access", "appearance")
        ):
            raise ValueError("Invalid filters")
        where = """
            FROM shop.activity
            WHERE (:source='' OR source=:source) AND (:role='' OR role=:role)
              AND (:kind='' OR kind=:kind)
              AND (:days=0 OR at >= now() - make_interval(days => :days))
              AND (:q='' OR strpos(lower(concat_ws(' ', actor, reason, previous, current_value,
                  CASE kind WHEN 'appearance' THEN 'ظاهر' WHEN 'settings' THEN 'تنظیمات' ELSE 'دسترسی' END)), lower(:q))>0)
        """
        params = {
            "q": q.strip(),
            "source": source,
            "role": role,
            "kind": kind,
            "days": days,
            "limit": size,
            "offset": (page - 1) * size,
        }
        async with self.engine.begin() as db:
            row = (await db.execute(text(_READ + " FOR SHARE"))).mappings().one()
            self._snapshot(row).policy.require(actor_id, Permission.VIEW_HISTORY)
            total = await db.scalar(text("SELECT count(*) " + where), params)
            rows = (
                await db.execute(
                    text(
                        'SELECT revision,at,actor,role,source,kind,previous AS "before",current_value AS "after",reason '
                        + where
                        + " ORDER BY revision DESC LIMIT :limit OFFSET :offset"
                    ),
                    params,
                )
            ).mappings()
            return {"total": total, "items": [dict(r) for r in rows]}


def pledge_changed(before: Appearance, after: Appearance) -> bool:
    return before.messages["kyc_pledge_text"] != after.messages["kyc_pledge_text"]


def _apply(
    old: Snapshot, action: Permission, value: str | frozenset[Permission] | Appearance
) -> tuple[Snapshot, str, str, str]:
    updated = replace(old, revision=old.revision + 1)
    if action is Permission.EDIT_SETTINGS and type(value) is str:
        name = _clean(value, 2, 40)
        if name != old.shop_name:
            return replace(updated, shop_name=name), "settings", old.shop_name, name
    if action is Permission.MANAGE_ACCESS and isinstance(value, frozenset):
        policy = replace(old.policy, grants=value)
        if policy.manager_id is None or (
            Permission.EDIT_SETTINGS in value and Permission.VIEW_SETTINGS not in value
        ):
            raise ValueError("Invalid grants")
        if value != old.policy.grants:
            return (
                replace(updated, policy=policy),
                "access",
                _grant_text(old.policy.grants),
                _grant_text(value),
            )
    if action is Permission.MANAGE_APPEARANCE and isinstance(value, Appearance):
        appearance = Appearance.model_validate(value.model_dump(mode="json"))
        if appearance != old.appearance:
            return (
                replace(updated, appearance=appearance),
                "appearance",
                *_appearance_diff(old.appearance, appearance),
            )
    raise ValueError("Invalid or unchanged setting")
