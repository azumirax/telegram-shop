"""Preserve each encrypted destination and its effective limits."""

from alembic import op
from sqlalchemy import text

revision = "0013"
down_revision = "0012"


def upgrade() -> None:
    if op.get_bind().scalar(
        text("SELECT to_regclass('phase3_saved.card_versions') IS NOT NULL")
    ):
        op.execute("ALTER TABLE phase3_saved.card_versions SET SCHEMA shop")
        return
    op.execute("""
        CREATE TABLE shop.card_versions (
            revision bigint PRIMARY KEY CHECK(revision>0),
            actor_id bigint NOT NULL,
            at timestamptz NOT NULL DEFAULT clock_timestamp(),
            reason varchar(160) NOT NULL CHECK(length(btrim(reason))>0),
            destination bytea CHECK(octet_length(destination)=32),
            encrypted bytea CHECK(octet_length(encrypted)>28),
            minimum bigint, maximum bigint, enabled boolean NOT NULL,
            CHECK ((destination IS NULL)=(encrypted IS NULL)),
            CHECK ((minimum IS NULL AND maximum IS NULL) OR
                (minimum IS NOT NULL AND maximum IS NOT NULL AND minimum>0 AND maximum>=minimum)),
            CHECK (NOT enabled OR (minimum IS NOT NULL AND destination IS NOT NULL))
        )
    """)
    op.execute("CREATE INDEX ON shop.card_versions(destination,revision DESC)")
    op.execute("""
        CREATE TRIGGER protect_card_versions BEFORE UPDATE OR DELETE OR TRUNCATE
        ON shop.card_versions FOR EACH STATEMENT EXECUTE FUNCTION shop.immutable()
    """)


def downgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS phase3_saved")
    op.execute("ALTER TABLE shop.card_versions SET SCHEMA phase3_saved")
