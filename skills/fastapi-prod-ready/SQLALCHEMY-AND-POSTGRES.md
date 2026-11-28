# PostgreSQL + SQLAlchemy 2.0 (Async) Hygiene

Async SQLAlchemy 2.0 fails loudly—or stalls under load—when configured with sync-era defaults.

## 1. Engine pool sizing & timeouts (`create_async_engine`)

```python
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

engine = create_async_engine(
    settings.database_url,
    pool_pre_ping=True,        # drops dead connections before checkout
    pool_size=10,              # steady connections per worker process
    max_overflow=10,           # burst connections per worker process
    pool_timeout=10,           # fail fast instead of hanging requests forever
    pool_recycle=1800,         # refresh connections every 30 min
    connect_args={
        "server_settings": {
            "statement_timeout": "30000",                 # 30s max query duration
            "idle_in_transaction_session_timeout": "15000",  # kills abandoned tx
        }
    },
)

AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,    # mandatory in async SQLAlchemy 2.0
)
```

**Connection budget rule:**

`workers * (pool_size + max_overflow) + admin_headroom < postgres max_connections`

Example: 4 workers × `(10 + 10)` = 80 connections (< PostgreSQL default 100, leaving 20 for migrations/ops). Use PgBouncer in transaction mode when scaling replicas horizontally.

### PgBouncer / Supabase / Neon (Transaction-Mode Poolers)

When connecting through a transaction-mode pooler (PgBouncer `pool_mode = transaction`, Supabase Supavisor, Neon `-pooler` endpoints, or AWS RDS Proxy), `asyncpg`'s per-connection prepared-statement cache collides across multiplexed transactions and fails under concurrent load with `DuplicatePreparedStatementError` or `InvalidSQLStatementNameError`. Disable statement caching in `connect_args`:

```python
connect_args={
    "statement_cache_size": 0,
    "prepared_statement_cache_size": 0,
    "server_settings": {"statement_timeout": "30000"},
}
```

## 2. `expire_on_commit=False`

With the default `expire_on_commit=True`, accessing `user.id` after `await db.commit()` triggers an implicit lazy SQL query that crashes with `sqlalchemy.exc.MissingGreenlet` inside `async def`. Always set `expire_on_commit=False`.

## 3. Explicit relationship loading (`lazy="raise"`)

Default `lazy="select"` causes silent N+1 queries in sync code and `MissingGreenlet` crashes in async code. Force explicit loading on every ORM relationship:

```python
class Order(Base):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    items: Mapped[list["OrderItem"]] = relationship(back_populates="order", lazy="raise")
```

Load explicitly per query with `select(Order).options(selectinload(Order.items))` (collections) or `joinedload(Order.user)` (many-to-one).

## 4. Never pass `Depends(get_db)` into `BackgroundTasks`

FastAPI closes generator dependencies (`get_db`) as soon as the HTTP response is sent. A background task using that request session crashes intermittently with `Session is closed` or corrupts connection pool state.

```python
# BAD
background_tasks.add_task(send_receipt_email, db, order.id)

# GOOD: pass only IDs; open an independent session inside the task
async def send_receipt_email(order_id: int) -> None:
    async with AsyncSessionLocal() as db:
        order = await db.get(Order, order_id)
        ...

background_tasks.add_task(send_receipt_email, order.id)
```

## 5. Never hold a DB transaction open during external HTTP calls

An `httpx` call inside `async with db.begin():` holds a PostgreSQL connection AND row locks for the entire network round-trip (hundreds of milliseconds to 30+ seconds). Under 20 concurrent users, the connection pool drains immediately and unrelated endpoints time out.

Fix:
- Call external APIs **before** opening the DB transaction, or
- Commit a `PENDING` row / transactional outbox event first, call the external API outside the transaction, then commit the status update in a second short transaction.

## 6. Always index Foreign Keys in PostgreSQL

Unlike MySQL, **PostgreSQL does not automatically create indexes on Foreign Key columns**. Without an index on `orders.user_id`, deleting or updating a parent `users` row performs a sequential scan of `orders` while holding locks. Add `index=True` on every `ForeignKey` column (or lead a composite `Index` in `__table_args__`).
