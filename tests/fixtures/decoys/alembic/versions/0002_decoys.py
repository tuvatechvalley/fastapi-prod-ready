"""Decoys next to real problems of the same kind."""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    op.execute("SET statement_timeout = '60s'")

    # DECOY: add nullable, backfill, then SET NOT NULL. It cannot fail.
    for table in ("customers", "marketers"):
        op.add_column(table, sa.Column("first_name", sa.String(length=120), nullable=True))
        op.execute(f"UPDATE {table} SET first_name = split_part(full_name, ' ', 1)")
        op.alter_column(table, "first_name", nullable=False)

    # REAL: SET NOT NULL on a column nothing backfilled.
    op.alter_column("orders", "region", nullable=False)

    # DECOY: widening varchar is a catalog-only change in PostgreSQL.
    op.alter_column("sessions", "kind", type_=sa.String(length=32), existing_type=sa.String(length=5))

    # REAL (warning): integer -> bigint rewrites the table.
    op.alter_column("events", "counter", type_=sa.BigInteger(), existing_type=sa.Integer())

    # DECOY: dropping a constraint or a default is not data loss.
    op.execute("ALTER TABLE sales DROP CONSTRAINT sales_payment_check")
    op.execute("ALTER TABLE sales ALTER COLUMN payment_status DROP DEFAULT")

    # REAL: data loss.
    op.drop_column("leads", "legacy_consent_at")


def downgrade() -> None:
    op.add_column("leads", sa.Column("legacy_consent_at", sa.DateTime(), nullable=True))
