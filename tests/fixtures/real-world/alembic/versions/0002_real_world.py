"""Broken downgrade op.drop_constraint(None, ...) and existing-table FK lock."""

from __future__ import annotations

from alembic import op

revision = "0002_real_world"
down_revision = "0001_init"


def upgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    op.execute("SET statement_timeout = '30s'")
    op.create_foreign_key("fk_orders_user", "orders", "users", ["user_id"], ["id"])


def downgrade() -> None:
    op.drop_constraint(None, "orders", type_="foreignkey")
