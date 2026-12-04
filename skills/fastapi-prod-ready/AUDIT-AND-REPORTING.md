# Audit and Reporting

## Automated commands (zero external dependencies)

```sh
python <skill>/scripts/backend_report.py <project> [--out <dir>] [--skip-migrations] [--migrations-since <rev>] [--no-fail]
python <skill>/scripts/migration_audit.py <project> [--out <dir>] [--since <rev>] [--no-fail]
python <skill>/scripts/concurrency_probe.py --project <project> [--url <endpoint> --levels 2,10,20] [--idempotency-check --allow-writes] [--allow-remote] [--out <dir>]
# --url must be local unless --allow-remote (staging you own, never production);
# write methods / --idempotency-check need --allow-writes (disposable test DB only).
python <skill>/scripts/check_forbidden.py <project>
python <skill>/scripts/verify.py <project> [--skip-tests] [--migrations-since <rev>] [--url <endpoint>]
```

Default report directory: `<project>/reports/fastapi-prod-ready/` (added to `.gitignore` by `install.py`).

| Output file | Contents |
|---|---|
| `BACKEND_REPORT.md` | Verdict, detected stack, gate summary, ❌ Blocking, ⚠️ Warnings, 📝 Manual, ✅ Passed |
| `findings.json` | Machine-readable report (`project`, `verdict`, `stack`, `counts`, `forbidden`, `items`) |
| `CONCURRENCY_REPORT.md` / `concurrency_findings.json` | Static AST concurrency findings + live `N=1/2/10/20` latency table & idempotency result |
| `MIGRATION_REPORT.md` / `migration_findings.json` | Zero-downtime Alembic/SQL lock & rollback checks + unindexed Foreign Keys |

## What the AST scripts check deterministically

- **Concurrency & Event Loop (`ast_audit.py`):** blocking sync calls (`requests`, `time.sleep`, sync SQLAlchemy `Session`/`db.query`, `open()`, `Path.read_bytes/rglob`, plus 2-pass project blocking helpers) inside `async def` (ignoring sync `def` handlers and `asyncio.to_thread`), Read-Modify-Write race suspects (`SELECT -> if -> UPDATE/commit` without `with_for_update()` / atomic `UPDATE ... WHERE` / `IntegrityError`), critical `POST` endpoints lacking idempotency protection, module-level mutable global state.
- **PostgreSQL & SQLAlchemy 2.0 (`ast_audit.py`):** `async_sessionmaker` missing `expire_on_commit=False`, `relationship()` missing `lazy="raise"` / async-safe loading, async queries accessing lazy/raise relationships without `selectinload`/`joinedload` (`async-lazy-relationship-access`), `Depends(get_db)` passed to `BackgroundTasks.add_task`, external HTTP calls inside `async with db.begin():`, `create_async_engine` missing `pool_pre_ping=True` / non-zero `statement_timeout` / pool sizing, ForeignKey columns without `index=True`.
- **Alembic & SQL Migrations (`migration_audit.py`):** `op.create_index`/`drop_index` without `postgresql_concurrently=True` (and missing `autocommit_block()`), `op.add_column(..., nullable=False)` without `server_default`, destructive `drop_column`/`drop_table`/`alter_column(type_=...)`, missing `lock_timeout`/`statement_timeout`, empty DDL `downgrade()`, `op.drop_constraint(None, ...)`, existing-table `op.create_foreign_key()`, unindexed FKs.
- **API Security & Ops (`ast_audit.py` + `check_forbidden.py`):** missing `response_model`, unauthenticated or unscoped `/{id}` IDOR routes, `CORSMiddleware` wildcard + credentials (`add_middleware`, `Middleware`, direct ASGI wrapping, env fallbacks), raw `str(e)`/`traceback` returned to clients, outbound HTTP without `timeout`, `jwt.decode` without signature check or `algorithms=` list, list endpoints whose `limit` / `page_size` has no upper bound, committed `.env`/keys, hardcoded secrets, `verify=False`, raw SQL interpolation, raw `print()`, PII/token logging, empty `except: pass`, root `Dockerfile`, `/healthz` vs DB-checked `/readyz`.

## Severity rule

A finding is ❌ **blocking** only when shipping it would crash or corrupt the running app, expose another user's data or a secret, or let a request hang a worker forever. Everything else is ⚠️ **warning**, including:

- **Heuristics** (Read-Modify-Write suspects, module-level global state): the script cannot prove the race, so it never blocks on a guess. Upgrade one to blocking yourself only after you confirm the race on money, stock, bookings, quotas, sessions or rate limits.
- **Operational hardening** (missing `lock_timeout`, index without `CONCURRENTLY`, column type change / table rewrite, `SET NOT NULL` after a backfill, empty `downgrade()`, FK without index, `lazy="raise"`, engine `pool_pre_ping`/`statement_timeout`, root `Dockerfile`, missing health endpoints): real advice, but the app runs correctly without it.

Not flagged on purpose: per-process caches (`_key_cache`, a cached OAuth `_access_token`), `set[asyncio.Task]` registries, `HTTPException.detail` / project-defined exception messages returned by an exception handler, and `httpx` clients without `timeout=` (httpx defaults to 5 s).

## Mandatory manual semantic verification

After running the scripts, inspect the code for issues static analysis cannot fully judge:

1. Confirm every ❌ finding in its cited file; drop or re-grade false alarms with a one-line reason.
2. Verify business invariants on money, stock, bookings, and quotas across multi-step service calls (including helpers called across modules).
3. Verify tenant/role isolation on list queries, bulk updates, and admin routes (not just `/{id}` routes).
4. Verify worker/pool math: `workers * (pool_size + max_overflow) < postgres max_connections`.
5. Verify rate limiting, webhook signature verification, and pagination bounds (`limit <= max_limit`) on public/list endpoints.

## Report rules

- **Verdict first:** `❌ NOT READY` (any blocking item), `⚠️ ALMOST READY` (no blockers, one or more warnings), `✅ READY` (zero blockers and warnings).
- **Evidence always:** every finding cites `file:line`, impact, and fix.
- **"Changes to automated findings":** record every dropped/re-graded automated finding and every manually discovered issue.
- **Redaction:** never print secret values, tokens, passwords, or real connection strings in reports.
- **Honesty:** report skipped gates or unrun live probes explicitly as skipped — never as passed.
