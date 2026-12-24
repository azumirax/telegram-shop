from dataclasses import FrozenInstanceError

import pytest

from app.access import AccessPolicy, Permission, Role


def test_owner_and_customer_without_manager() -> None:
    policy = AccessPolicy(owner_id=2**52 - 1)
    assert policy.role_for(policy.owner_id) is Role.OWNER
    assert policy.role_for(1) is Role.CUSTOMER
    for permission in Permission:
        policy.require(policy.owner_id, permission)
        with pytest.raises(PermissionError):
            policy.require(1, permission)


@pytest.mark.parametrize(
    "grant", [p for p in Permission if p != Permission.MANAGE_ACCESS]
)
def test_manager_only_has_explicit_grant(grant: Permission) -> None:
    policy = AccessPolicy(1, 2, frozenset({grant}))
    assert policy.role_for(2) is Role.MANAGER
    policy.require(2, grant)
    for permission in Permission:
        assert policy.allows(2, permission) == (permission is grant)
        assert not policy.allows(3, permission)
    with pytest.raises(PermissionError):
        AccessPolicy(1, 2).require(2, grant)


@pytest.mark.parametrize("user_id", [True, 1.0, "1", 0, -1, 2**52])
def test_invalid_user_id(user_id: int) -> None:
    with pytest.raises(ValueError):
        AccessPolicy(user_id)
    with pytest.raises(ValueError):
        AccessPolicy(2, user_id)
    policy = AccessPolicy(1)
    with pytest.raises(ValueError):
        policy.role_for(user_id)
    with pytest.raises(PermissionError):
        policy.require(user_id, Permission.MANAGE_ACCESS)


def test_policy_cannot_be_reassigned() -> None:
    policy = AccessPolicy(1, 2)
    with pytest.raises(FrozenInstanceError):
        policy.owner_id = 2  # type: ignore[misc]


def test_invalid_manager_configuration() -> None:
    with pytest.raises(ValueError):
        AccessPolicy(1, 1)
    with pytest.raises(ValueError):
        AccessPolicy(1, grants=frozenset({Permission.VIEW_SETTINGS}))
    with pytest.raises(ValueError):
        AccessPolicy(1, 2, frozenset({Permission.MANAGE_ACCESS}))


@pytest.mark.parametrize("permission", ["unknown", "settings.view", None])
def test_invalid_permission(permission: Permission) -> None:
    with pytest.raises(ValueError):
        AccessPolicy(1, 2, frozenset({permission}))
    with pytest.raises(PermissionError):
        AccessPolicy(1).require(1, permission)


def test_mutable_grants_rejected() -> None:
    with pytest.raises(ValueError):
        AccessPolicy(1, 2, {Permission.VIEW_HISTORY})  # type: ignore[arg-type]
