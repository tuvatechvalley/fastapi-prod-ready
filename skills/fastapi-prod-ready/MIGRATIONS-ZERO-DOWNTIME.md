# Zero-Downtime PostgreSQL & Alembic Migrations

A migration that finishes in 5 ms on a 100-row laptop database can take down production by acquiring `ACCESS EXCLUSIVE` or `SHARE` locks on hot tables.

## 1. Always enforce `lock_timeout` and `statement_timeout`

Even a fast `ALTER TABLE` needs an `ACCESS EXCLUSIVE` lock. If a slow analytics query is running, the `ALTER TABLE` waits in the lock queue — and **every new `SELECT`/`UPDATE` queues behind it**, freezing the entire API (lock-queue amplification).

Set timeouts in `alembic/env.py` or at the top of every migration:

```python
op.execute("SET lock_timeout = '5s'")
op.execute("SET statement_timeout = '30s'")
```

If the lock cannot be acquired in 5 seconds, the migration fails safely and can be retried without taking the site down.

## 2. Create and drop indexes `CONCURRENTLY`

Standard `CREATE INDEX` acquires a `SHARE` lock that blocks all `INSERT`/`UPDATE`/`DELETE` until the build completes. Use `postgresql_concurrently=True` inside `autocommit_block()` (PostgreSQL forbids `CONCURRENTLY` inside a transaction):

```python
def upgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    op.execute("SET statement_timeout = '300s'")
    with op.get_context().autocommit_block():
        op.create_index(
            "ix_orders_user_id",
            "orders",
            ["user_id"],
            unique=False,
            postgresql_concurrently=True,
        )

def downgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    op.execute("SET statement_timeout = '300s'")
    with op.get_context().autocommit_block():
        op.drop_index(
            "ix_orders_user_id",
            table_name="orders",
            postgresql_concurrently=True,
        )
```

Exception: indexes on a brand-new table created in the **same** `upgrade()` have zero live traffic and do not need `CONCURRENTLY`.

## 3. Safe `NOT NULL` columns (Expand-and-Contract)

- **Adding a column with a constant default (PostgreSQL 11+):** fast metadata-only operation when `server_default` is a non-volatile constant (e.g., `server_default=sa.text("'pending'")` or `sa.text("false")`). Never add `nullable=False` without `server_default` on an existing table.
- **Making an existing column `NOT NULL` without a full-table lock:**
  1. Backfill `NULL` rows in small batches.
  2. Add a `NOT VALID` check constraint (takes only a brief `SHARE UPDATE EXCLUSIVE` lock):
     `ALTER TABLE orders ADD CONSTRAINT ck_orders_email_not_null CHECK (email IS NOT NULL) NOT VALID;`
  3. Validate without blocking reads/writes:
     `ALTER TABLE orders VALIDATE CONSTRAINT ck_orders_email_not_null;`
  4. On PostgreSQL 12+, `SET NOT NULL` can then use the validated constraint without a full table scan.

## 4. Destructive operations (`drop_column`, `drop_table`, `alter_column(type_=...)`)

During a rolling deployment, **old application pods still run while the new migration executes**:
- **Dropping or renaming a column/table:** Release 1 stops reading/writing the old column (and drops `NOT NULL` if needed). Release 2 drops the column once zero old pods remain.
- **Changing a column type (`alter_column(..., type_=...)`):** Rewrites the whole table under `ACCESS EXCLUSIVE`. Instead: add new column -> dual-write in app -> backfill -> switch reads -> drop old column in a later release.

## 5. Reversible `downgrade()`

Never leave `def downgrade(): pass`. Implement the inverse operations and verify `alembic upgrade head && alembic downgrade -1 && alembic upgrade head` in CI.

## PostgreSQL lock reference

| Operation | Lock acquired | Blocks | Safe alternative |
|---|---|---|---|
| `CREATE INDEX` | `SHARE` | All writes | `CREATE INDEX CONCURRENTLY` (`autocommit_block`) |
| `ADD COLUMN ... NOT NULL` (no default) | `ACCESS EXCLUSIVE` + fails | Everything | Add nullable or constant `server_default` |
| `ALTER COLUMN ... SET NOT NULL` | `ACCESS EXCLUSIVE` + scan | Everything | `CHECK (... IS NOT NULL) NOT VALID` -> `VALIDATE` |
| `ALTER COLUMN ... TYPE ...` | `ACCESS EXCLUSIVE` + rewrite | Everything | Expand-and-contract new column |
| `DROP COLUMN` / `DROP TABLE` | `ACCESS EXCLUSIVE` | Everything + old pods crash | Stop app references first, drop in Release N+1 |
