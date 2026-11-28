"""DECOY (P2.4): Data-only backfill migration with empty downgrade() must NOT trigger DDL empty-downgrade warning."""

from __future__ import annotations

from alembic import op

revision = "0003_data_only"
down_revision = "0002_real_world"


def upgrade() -> None:
    op.execute("UPDATE orders SET status = 'archived' WHERE status = 'legacy'")


def downgrade() -> None:
    pass
