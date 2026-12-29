"""L2 approval TTL 180s per operator decision 2026-12-29 (ADR-0023 addendum).

Replaces CHECK (expires_at - created_at <= interval '60 seconds') on autonomy_approvals
with a named CHECK allowing up to interval '180 seconds'. Downgrade restores original 60s CHECK.
SQL intentionally contains no '%' characters so psycopg never parses placeholders.
"""

from __future__ import annotations

from alembic import op

revision = "0002_l2_ttl_180"
down_revision = "0001_phase0_schema"
branch_labels = None
depends_on = None


def _exec(sql: str) -> None:
    op.get_bind().exec_driver_sql(sql)


def _drop_ttl_checks() -> None:
    _exec(
        """
DO $$
DECLARE
    r RECORD;
BEGIN
    FOR r IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'public.autonomy_approvals'::regclass
          AND contype = 'c'
          AND position('expires_at' in pg_get_constraintdef(oid)) > 0
          AND position('created_at' in pg_get_constraintdef(oid)) > 0
    LOOP
        EXECUTE 'ALTER TABLE public.autonomy_approvals DROP CONSTRAINT ' || quote_ident(r.conname);
    END LOOP;
END
$$;
"""
    )


def upgrade() -> None:
    _drop_ttl_checks()
    _exec(
        """
ALTER TABLE public.autonomy_approvals
ADD CONSTRAINT ck_autonomy_approvals_ttl
CHECK (expires_at > created_at AND expires_at - created_at <= interval '180 seconds')
"""
    )


def downgrade() -> None:
    _drop_ttl_checks()
    _exec(
        "ALTER TABLE public.autonomy_approvals DROP CONSTRAINT IF EXISTS ck_autonomy_approvals_ttl"
    )
    _exec(
        """
ALTER TABLE public.autonomy_approvals
ADD CONSTRAINT autonomy_approvals_check
CHECK (expires_at > created_at AND expires_at - created_at <= interval '60 seconds')
"""
    )
