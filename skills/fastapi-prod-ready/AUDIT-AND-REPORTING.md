# Audit and Reporting

## Automated commands (zero external dependencies)

```sh
python <skill>/scripts/backend_report.py <project> [--out <dir>] [--skip-migrations] [--no-fail]
python <skill>/scripts/migration_audit.py <project> [--out <dir>] [--no-fail]
python <skill>/scripts/concurrency_probe.py --project <project> [--url <endpoint> --levels 2,10,20] [--idempotency-check] [--out <dir>]
python <skill>/scripts/check_forbidden.py <project>
python <skill>/scripts/verify.py <project> [--skip-tests] [--url <endpoint>]
```

Default report directory: `<project>/reports/fastapi-prod-ready/` (added to `.gitignore` by `install.py`).

| Output file | Contents |
|---|---|
| `BACKEND_REPORT.md` | Verdict, detected stack, gate summary, ❌ Blocking, ⚠️ Warnings, 📝 Manual, ✅ Passed |
| `findings.json` | Machine-readable report (`project`, `verdict`, `stack`, `counts`, `forbidden`, `items`) |
| `CONCURRENCY_REPORT.md` / `concurrency_findings.json` | Static AST concurrency findings + live `N=1/2/10/20` latency table & idempotency result |
| `MIGRATION_REPORT.md` / `migration_findings.json` | Zero-downtime Alembic/SQL lock & rollback checks + unindexed Foreign Keys |

## What the AST scripts check deterministically

- **Concurrency & Event Loop (`ast_audit.py`):** blocking sync calls inside `async def` (ignoring sync `def` handlers and `asyncio.to_thread`), Read-Modify-Write race suspects (`SELECT -> if -> UPDATE/commit` without `with_for_update()` / atomic `UPDATE ... WHERE` / `IntegrityError`), critical `POST` endpoints lacking idempotency protection, module-level mutable global state.
- **PostgreSQL & SQLAlchemy 2.0 (`ast_audit.py`):** `async_sessionmaker` missing `expire_on_commit=False`, `relationship()` missing `lazy="raise"` / async-safe loading, `Depends(get_db)` passed to `BackgroundTasks.add_task`, external HTTP calls inside `async with db.begin():`, `create_async_engine` missing `pool_pre_ping=True` / `statement_timeout` / pool sizing, ForeignKey columns without `index=True`.
- **Alembic & SQL Migrations (`migration_audit.py`):** `op.create_index`/`drop_index` without `postgresql_concurrently=True` (and missing `autocommit_block()`), `op.add_column(..., nullable=False)` without `server_default`, destructive `drop_column`/`drop_table`/`alter_column(type_=...)`, missing `lock_timeout`/`statement_timeout`, empty `downgrade()`, unindexed FKs.
- **API Security & Ops (`ast_audit.py` + `check_forbidden.py`):** missing `response_model`, unauthenticated or unscoped `/{id}` IDOR routes, `CORSMiddleware` wildcard + credentials, raw `str(e)`/`traceback` returned to clients, outbound HTTP without `timeout`, committed `.env`/keys, hardcoded secrets, `verify=False`, raw SQL interpolation, raw `print()`, PII/token logging, empty `except: pass`, root `Dockerfile`, `/healthz` vs DB-checked `/readyz`.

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
