"""REAL: op.drop_constraint(None, ...) in upgrade() breaks the deploy itself."""

from __future__ import annotations

from alembic import op

revision = "0004_drop_in_upgrade"
down_revision = "0003_data_only"


def upgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    op.execute("SET statement_timeout = '30s'")
    op.drop_constraint(None, "invoices", type_="foreignkey")


def downgrade() -> None:
    op.create_foreign_key("fk_invoices_order", "invoices", "orders", ["order_id"], ["id"])
