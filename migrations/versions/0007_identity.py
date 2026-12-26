"""مدارک خصوصی، تصمیم نسخه‌دار و سابقه دسترسی احراز کامل"""

from alembic import op
from sqlalchemy import text

revision = "0007"
down_revision = "0006"

_TABLES = ("identity_cases", "identity_files", "identity_log", "identity_notices")


def upgrade() -> None:
    db = op.get_bind()
    op.execute("""
        ALTER TABLE shop.deposits ADD COLUMN IF NOT EXISTS destination bytea
            CHECK(destination IS NULL OR (octet_length(destination)=32 AND method='card'))
    """)
    if db.scalar(text("SELECT to_regclass('phase3_saved.identity_cases') IS NOT NULL")):
        for table in _TABLES:
            op.execute(f"ALTER TABLE phase3_saved.{table} SET SCHEMA shop")
        op.execute("""
            UPDATE shop.settings s SET appearance=jsonb_set(jsonb_set(
                s.appearance,'{buttons}',s.appearance->'buttons'||b.buttons),
                '{messages}',s.appearance->'messages'||b.messages)
            FROM phase3_saved.identity_options b WHERE s.singleton AND s.appearance ? 'buttons'
        """)
        op.execute("""
            UPDATE shop.rules r SET value=jsonb_set(r.value,'{kyc}',b.kyc)
            FROM phase3_saved.identity_options b WHERE b.kyc IS NOT NULL
        """)
        op.execute("DROP TABLE phase3_saved.identity_options")
        return
    op.execute("""
        CREATE TABLE shop.identity_cases(
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            user_id bigint NOT NULL REFERENCES shop.customers(user_id),
            revision bigint NOT NULL DEFAULT 1,
            state text NOT NULL DEFAULT 'draft' CHECK(state IN
                ('draft','pending','approved','rejected','correction','cancelled','expired')),
            policy jsonb NOT NULL,
            pledge jsonb NOT NULL,
            verified_at timestamptz NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            submitted_at timestamptz,
            expires_at timestamptz NOT NULL,
            purged_at timestamptz,
            correction text CHECK(correction IN ('card','pledge','video','pan')),
            reason varchar(160) NOT NULL DEFAULT '',
            suffix varchar(4) CHECK(suffix ~ '^[0-9]{4}$'),
            card_digest bytea CHECK(octet_length(card_digest)=32),
            CHECK ((correction IS NOT NULL) = (state='correction')),
            CHECK (state NOT IN ('approved','pending','correction','rejected') OR submitted_at IS NOT NULL)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX active_case ON shop.identity_cases(user_id)
        WHERE state IN ('draft','pending','correction','approved')
    """)
    op.execute("CREATE INDEX ON shop.identity_cases(user_id,id DESC)")
    op.execute(
        "CREATE INDEX ON shop.identity_cases(expires_at) WHERE purged_at IS NULL"
    )
    op.execute("""
        CREATE UNIQUE INDEX verified_card ON shop.identity_cases(card_digest) WHERE state='approved'
    """)
    op.execute("""
        CREATE TABLE shop.identity_files(
            case_id bigint NOT NULL REFERENCES shop.identity_cases(id),
            kind text NOT NULL CHECK(kind IN ('card','pledge','video','pan')),
            content bytea NOT NULL CHECK(octet_length(content) BETWEEN 29 AND 15728668),
            message_id bigint NOT NULL CHECK(message_id>0),
            PRIMARY KEY(case_id,kind), UNIQUE(case_id,message_id)
        )
    """)
    op.execute("""
        CREATE TABLE shop.identity_log(
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            case_id bigint NOT NULL REFERENCES shop.identity_cases(id),
            revision bigint NOT NULL,
            event text NOT NULL,
            kind text,
            actor_id bigint,
            at timestamptz NOT NULL DEFAULT clock_timestamp(),
            reason varchar(160) NOT NULL DEFAULT ''
        )
    """)
    op.execute("CREATE INDEX ON shop.identity_log(case_id,revision,actor_id)")
    op.execute("""
        CREATE TRIGGER protect_identity_log BEFORE UPDATE OR DELETE OR TRUNCATE
        ON shop.identity_log FOR EACH STATEMENT EXECUTE FUNCTION shop.immutable()
    """)
    op.execute("""
        CREATE TABLE shop.identity_notices(
            event_id bigint PRIMARY KEY REFERENCES shop.identity_log(id),
            state text NOT NULL DEFAULT 'queued',
            available_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute(
        "CREATE INDEX ON shop.identity_notices(available_at) WHERE state='queued'"
    )


def downgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS phase3_saved")
    for table in _TABLES:
        op.execute(f"ALTER TABLE shop.{table} SET SCHEMA phase3_saved")
    # Revocation must survive a rollback. Never silently restore a manager grant.
    op.execute("""
        CREATE TABLE phase3_saved.identity_options AS SELECT
            COALESCE((SELECT jsonb_object_agg(key,value) FROM jsonb_each(appearance->'buttons')
                WHERE value->>'group'='kyc'),'{}'::jsonb) AS buttons,
            COALESCE((SELECT jsonb_object_agg(key,value) FROM jsonb_each(appearance->'messages')
                WHERE starts_with(key,'kyc_')),'{}'::jsonb) AS messages,
            (SELECT value->'kyc' FROM shop.rules WHERE singleton) AS kyc
        FROM shop.settings WHERE singleton
    """)
    op.execute("UPDATE shop.rules SET value=value-'kyc'")
    op.execute("UPDATE shop.settings SET grants=array_remove(grants,'identity.review')")
    op.execute("""
        UPDATE shop.settings s SET appearance=jsonb_set(jsonb_set(
            appearance,'{buttons}',(appearance->'buttons') - ARRAY(SELECT jsonb_object_keys(b.buttons))),
            '{messages}',(appearance->'messages') - ARRAY(SELECT jsonb_object_keys(b.messages)))
        FROM phase3_saved.identity_options b WHERE s.singleton AND appearance ? 'buttons'
    """)
