# Hardening Existing FastAPI Projects

When hardening an existing FastAPI + PostgreSQL codebase, **preserve the project's architecture**. Do not rewrite folder layout, swap routers, rename models, or introduce heavy frameworks.

## 1. Detect and respect existing patterns

Before editing any code, inspect:
- **Layout:** `app/` vs `src/` vs domain modules (`features/*`, `modules/*`). Keep files where they live.
- **Dependency file:** `pyproject.toml` (uv/Poetry/PEP 621) vs `requirements.txt`. Add only minimal fixes; never upgrade unrelated packages.
- **Sync vs Async endpoints:** FastAPI runs sync `def` endpoints in an AnyIO threadpool and `async def` endpoints directly on the asyncio event loop.
  - If an existing endpoint uses synchronous SQLAlchemy (`Session`) or `requests`, keep it as `def` (or migrate incrementally to `AsyncSession` + `httpx.AsyncClient`). **Never mix sync blocking I/O inside `async def`.**
- **Auth & DI:** Keep the project's existing auth dependency (`get_current_user`, OAuth2, JWT, API key) and add ownership filtering in queries rather than replacing the auth stack.

## 2. Safe incremental hardening order

Fix blockers in this order so each PR stays small, testable, and reversible:

1. **Data integrity & concurrency first:**
   - Replace `SELECT -> if -> UPDATE` on balances, stock, bookings, and coupons with `.with_for_update()` or atomic `UPDATE ... WHERE`.
   - Fix `BackgroundTasks` receiving `Depends(get_db)` sessions.
   - Move outbound HTTP calls outside `async with db.begin():`.
2. **Event loop & multi-worker safety:**
   - Offload blocking sync calls in `async def` via `await asyncio.to_thread(...)` or switch to `httpx.AsyncClient` / `asyncio.sleep`.
   - Move module-level mutable caches/rate limiters to Redis or PostgreSQL.
3. **SQLAlchemy 2.0 async engine & session hygiene:**
   - Set `expire_on_commit=False` on `async_sessionmaker`.
   - Add `pool_pre_ping=True`, explicit `pool_size`, `max_overflow`, and `statement_timeout` on `create_async_engine`.
   - Add `lazy="raise"` on ORM relationships and add `selectinload(...)` / `joinedload(...)` where queries read related models.
   - Create a single `CONCURRENTLY` migration to index any unindexed Foreign Keys.
4. **API security & live operations:**
   - Add `response_model` (or Pydantic return type) on endpoints returning ORM objects.
   - Lock down `/{id}` routes with auth + ownership predicates.
   - Fix wildcard CORS with credentials, sanitize exception handlers, add explicit `timeout` on all outbound HTTP calls, add `/healthz` + DB-checked `/readyz`, and switch `Dockerfile` to a non-root `USER`.

## 3. Inline exemptions (when a warning is intentional)

When an intentional line triggers a heuristic warning (for example, a genuinely public `GET /catalog/{item_id}` endpoint), document why and suppress that specific line with:

```python
@router.get("/catalog/{item_id}", response_model=CatalogItemOut)  # prod-ready:allow public catalog
async def get_public_item(item_id: int, db: AsyncSession = Depends(get_db)):
    ...
```

Always write the reason after the marker. `BACKEND_REPORT.md` lists every marker with its reason under **Accepted on purpose**, so the decision stays visible to reviewers; a marker without a reason is shown as such.

Never add `# prod-ready:allow` to hide a real race condition, SQL injection, or secret leak.

## 4. Already-applied migrations

Migrations that already ran in production cannot be changed, so re-reporting them on every audit is noise. Pass the revision that is live in production (`alembic current` on the server) and only the migrations after it are audited:

```sh
python <kit>/scripts/backend_report.py <project> --migrations-since <revision>
```

Plain `.sql` files carry no revision order and are skipped in this mode. Ask the user for the production revision; never guess it.
