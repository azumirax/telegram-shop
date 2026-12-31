from dataclasses import dataclass
from enum import StrEnum


class Role(StrEnum):
    OWNER = "owner"
    MANAGER = "manager"
    CUSTOMER = "customer"


class Permission(StrEnum):
    MANAGE_APPEARANCE = "appearance.manage"
    VIEW_SETTINGS = "settings.view"
    EDIT_SETTINGS = "settings.edit"
    VIEW_HISTORY = "history.view"
    REVIEW_IDENTITY = "identity.review"
    REVIEW_RECEIPT = "receipt.review"
    MANUAL_CREDIT = "wallet.credit"
    MANAGE_ACCESS = "access.manage"


def _validate_user_id(user_id: int) -> None:
    if type(user_id) is not int or not 0 < user_id < 2**52:
        raise ValueError("Invalid Telegram user ID")


@dataclass(frozen=True, slots=True, repr=False)
class AccessPolicy:
    """برای هر اقدام، سیاست را از داده‌های معتبر و به‌روز سرور بسازید."""

    owner_id: int
    manager_id: int | None = None
    grants: frozenset[Permission] = frozenset()

    def __post_init__(self) -> None:
        _validate_user_id(self.owner_id)
        if self.manager_id is not None:
            _validate_user_id(self.manager_id)
            if self.manager_id == self.owner_id:
                raise ValueError("Owner and manager must be distinct")
        if type(self.grants) is not frozenset or any(
            type(grant) is not Permission for grant in self.grants
        ):
            raise ValueError("Invalid permission grants")
        if self.grants and self.manager_id is None:
            raise ValueError("Grants require a manager")
        if Permission.MANAGE_ACCESS in self.grants:
            raise ValueError("Only the owner can manage access")

    def role_for(self, actor_id: int) -> Role:
        _validate_user_id(actor_id)
        if actor_id == self.owner_id:
            return Role.OWNER
        if actor_id == self.manager_id:
            return Role.MANAGER
        return Role.CUSTOMER

    def may_test(self, actor_id: int, granted_manager: int | None) -> bool:
        """فقط مجوز خصوصی سرور برای مدیر جاری معتبر است."""
        role = self.role_for(actor_id)
        return role == Role.OWNER or (
            role == Role.MANAGER and actor_id == granted_manager
        )

    def allows(self, actor_id: int, permission: Permission) -> bool:
        if type(permission) is not Permission:
            return False
        try:
            role = self.role_for(actor_id)
        except ValueError:
            return False
        return role is Role.OWNER or (
            role is Role.MANAGER and permission in self.grants
        )

    def require(self, actor_id: int, permission: Permission) -> None:
        if not self.allows(actor_id, permission):
            raise PermissionError("Access denied")
