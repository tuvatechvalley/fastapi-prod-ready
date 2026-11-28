"""Safe concurrent index migration with timeouts and reversible downgrade."""

from __future__ import annotations

from alembic import op

revision = "0001_add_orders_index"
down_revision = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    op.execute("SET statement_timeout = '120s'")
    with op.get_context().autocommit_block():
        op.create_index(
            "ix_orders_owner_id",
            "orders",
            ["owner_id"],
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    op.execute("SET statement_timeout = '120s'")
    with op.get_context().autocommit_block():
        op.drop_index(
            "ix_orders_owner_id",
            table_name="orders",
            postgresql_concurrently=True,
        )
