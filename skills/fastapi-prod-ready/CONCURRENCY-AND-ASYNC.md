# Concurrency, Event Loop & Multi-Worker Safety

A FastAPI prototype that works with 1 user often corrupts data or freezes under 2–20 simultaneous users. Every fix below prevents a concrete multi-user failure.

## 1. Never block the asyncio event loop (`async def`)

In `async def`, a single blocking call (`time.sleep`, `requests.get`, sync `psycopg2`, `bcrypt.hashpw`, large sync file reads) freezes **every concurrent request** on that worker process.

```python
# BAD: freezes the event loop for all users on this worker
@router.post("/login")
async def login(payload: LoginIn):
    ok = bcrypt.checkpw(payload.password.encode(), user.password_hash)  # blocks!
    res = requests.post("https://auth.internal/audit", json={...})     # blocks!

# GOOD: async HTTP + CPU-heavy hashing offloaded to threadpool
@router.post("/login", response_model=TokenOut)
async def login(payload: LoginIn, http: httpx.AsyncClient = Depends(get_http)):
    ok = await asyncio.to_thread(bcrypt.checkpw, payload.password.encode(), user.password_hash)
    await http.post("https://auth.internal/audit", json={...}, timeout=3.0)
```

Note: Synchronous `def` endpoints in FastAPI run in AnyIO's worker threadpool, so `requests` inside a sync `def` does not block the event loop (though async I/O scales better under high concurrency).

## 2. Eliminate Read-Modify-Write (RMW) race conditions

Classic double-spend / oversell bug when 2 users hit `/withdraw` or `/orders` at the exact same millisecond:

```python
# BAD: Both concurrent requests read balance=100, both pass the check, both subtract 80!
account = await db.scalar(select(Account).where(Account.id == account_id))
if account.balance < amount:
    raise HTTPException(400, "Insufficient funds")
account.balance -= amount
await db.commit()
```

### Safe Pattern A — Atomic conditional `UPDATE ... WHERE` (fastest, no lock wait on failure)

```python
stmt = (
    update(Account)
    .where(Account.id == account_id, Account.balance >= amount)
    .values(balance=Account.balance - amount)
    .returning(Account.balance)
)
new_balance = await db.scalar(stmt)
if new_balance is None:
    raise HTTPException(status_code=409, detail="Insufficient funds")
await db.commit()
```

### Safe Pattern B — Pessimistic row lock (`SELECT ... FOR UPDATE`)

Note: When an earlier dependency (such as `get_current_user`) queries the same `AsyncSession`, SQLAlchemy 2.0 autobegin has already opened a transaction — calling `async with db.begin():` then raises `InvalidRequestError: A transaction is already begun`. Rely on autobegin + `await db.commit()` (or open a dedicated `async with AsyncSessionLocal.begin() as tx:`):

```python
account = await db.scalar(
    select(Account)
    .where(Account.id == account_id, Account.owner_id == current_user.id)
    .with_for_update()
)
if account is None or account.balance < amount:
    raise HTTPException(status_code=409, detail="Insufficient funds")
account.balance -= amount
await db.commit()
```

### Safe Pattern C — Database `UNIQUE` / `CHECK` constraint + `IntegrityError`

For bookings, coupons, and unique claims, enforce uniqueness in PostgreSQL (`UNIQUE(slot_id)` or `CHECK (stock >= 0)`) and catch `sqlalchemy.exc.IntegrityError` to return `409 Conflict`.

## 3. Idempotency / double-click protection on critical `POST` endpoints

Mobile retries and impatient double-clicks send identical `POST /orders` or `POST /payments` within milliseconds:
1. Require an `Idempotency-Key` header (UUID generated per client action).
2. Store `(user_id, idempotency_key)` with a PostgreSQL `UNIQUE` constraint in an `idempotency_keys` table inside the **same transaction** as the domain write.
3. On `IntegrityError`, return the previously stored response (or `409 Conflict` if the first request is still in flight).

## 4. No module-level mutable global state (`--workers > 1`)

Production runs multiple Uvicorn/Gunicorn workers (`--workers 4`) or multiple container replicas. Module-level `CACHE = {}`, `RATE_LIMITS = defaultdict(list)`, or `ACTIVE_SESSIONS = set()` silently diverge across workers and leak unbounded RAM. Move shared state to **Redis** or **PostgreSQL**.

## 5. Async race regression test template (real PostgreSQL)

Always test locking against a **real PostgreSQL** test database (SQLite serializes writers differently and hides PostgreSQL races):

```python
import asyncio
import pytest
from httpx import ASGITransport, AsyncClient

@pytest.mark.asyncio
async def test_concurrent_withdraw_prevents_double_spend(app, funded_account_id):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        async def attempt():
            return await client.post(
                f"/api/accounts/{funded_account_id}/withdraw",
                json={"amount": 80},
                headers={"Authorization": "Bearer test-token"},
            )

        responses = await asyncio.gather(*(attempt() for _ in range(10)))

    succeeded = [r for r in responses if r.status_code == 200]
    assert len(succeeded) == 1, f"Expected 1 success, got {len(succeeded)}"
```
