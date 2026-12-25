from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.access import AccessPolicy
from app.appearance import Appearance
from app.bot.verification import Book
from app.config import Settings
from app.identity import Case
from app.rules import Rules
from app.shop import Snapshot


def _settings(env: str, pin: int = 100, *, live: bool = False) -> Settings:
    return Settings.model_validate(
        {
            "environment": env,
            "db_password": "synthetic-password" * 2,
            "redis_password": "synthetic-redis" * 2,
            "production_allowed": live,
            "owner_id": 100,
            "trial_owner_id": pin,
        }
    )


def test_trial_is_pinned_to_one_staging_owner() -> None:
    engine = Mock(spec=AsyncEngine)
    for env, pin, live, expected in (
        ("staging", 100, False, 100),
        ("staging", 0, False, 0),
        ("staging", 109, False, 0),
        ("production", 100, False, 0),
        ("production", 100, True, 0),
        ("test", 100, False, 0),
        ("development", 100, False, 0),
    ):
        shop = _settings(env, pin, live=live).shop(engine)
        assert shop and shop.trial_owner_id == expected
    with pytest.raises(ValidationError):
        _settings("staging", live=True)


def test_trial_never_offers_submission() -> None:
    snap = Snapshot(1, AccessPolicy(100), "test", Appearance(), "owner", "manager")
    case = Case(5, 2, "draft", (), "0000", None, "", datetime.now(UTC))
    for trial in (True, False):
        book = Book(snap, Rules(), trial=trial)
        intro = book.page("intro")
        assert any(b.action == "kyc_start" for row in intro.keys for b in row)
        review = book.page("review", case)
        actions = {b.action for row in review.keys for b in row}
        assert ("kyc_submit" in actions) is not trial
        assert {"kyc_edit", "cancel", "back"} <= actions
        for view in (intro, review):
            assert (book.message("trial").plain in view.plain) is trial
