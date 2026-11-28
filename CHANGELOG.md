# Changelog

Versions follow [semantic versioning](https://semver.org). While the version is `0.x`, check titles and severities may evolve based on real-world backend feedback.

## Unreleased

- Agent skill directories (`.agents/`, `.claude/`, `.cursor/`, `.gemini/`, `.codex/`, `.windsurf/`, `fastapi-prod-ready/`) are now in `SKIP_DIRS`, so an installed skill copy never audits its own scripts or starter template.
- `check_forbidden.py` now inspects type-annotated assignments (`ast.AnnAssign` and Pydantic `Field(default=...)`), catching hardcoded passwords in `BaseSettings` classes (`FIRST_ADMIN_PASSWORD: str = "..."`).
- `ast_audit.py` flags synchronous SQLAlchemy `Session` parameters, `db.query(...)`, and synchronous file I/O (`open()`, `shutil.copyfileobj`, `Path.read_bytes/write_bytes`) inside `async def` functions, checks sync `create_engine` pool/timeout settings, and distinguishes `psycopg2` from async `psycopg`/`asyncpg`.
- Critical `POST` idempotency keyword matching now uses token boundaries (`CRITICAL_POST_TOKEN_RE`) so `/notebooks` is no longer matched by `book`.
- Two-step local variable/dict exception leaks (`checks["db"] = f"error: {exc}"` followed by `return {"checks": checks}`) are now tracked and flagged.
- Expanded `RMW_STATE_NAMES` with `revoked`, `is_revoked`, `used_at`, `consumed`, `converted`, and `approved` (105 checks).
- Routes report their full path including the `APIRouter(prefix=...)`; `Annotated[AsyncSession, Depends(...)]` aliases (`db: DB`) count as DB sessions; PgBouncer / transaction-pooler guide.
- Health endpoints behind a router prefix (`/api/v1/healthz`) are recognised again. Generic names (`/status`, `/ping`) only count directly or behind `/api` / `/vN`, so `/orders/{id}/status` is not a health check.
- `create_async_engine(poolclass=NullPool)` no longer asks for `pool_pre_ping` (no pooled connection to ping).
- PgBouncer guide: `NullPool`, unique `prepared_statement_name_func`, and `command_timeout` instead of `server_settings` `statement_timeout` (PgBouncer rejects unknown startup parameters).
- `--migrations-since <revision>` (`backend_report.py`, `verify.py`; `migration_audit.py --since`): audits only migrations after the revision live in production, so applied migrations stop being reported. A unique prefix works; an unknown revision exits 2.
- `# prod-ready:allow <reason>` lines are listed with their reasons under **Accepted on purpose** in `BACKEND_REPORT.md` and as `accepted` in `findings.json`, instead of disappearing silently.
- New blocking check: `jwt.decode` (PyJWT / python-jose, including import aliases) with `verify_signature=False`, `verify=False`, no `algorithms=` list, or `none` allowed. No longer mislabelled as a TLS finding.
- New warning: GET list endpoints whose `limit` / `page_size` / `per_page` has no upper bound (`Query(le=...)`, `conint(le=...)`, `Annotated[..., Le]`, or `min(limit, …)` in the body count as bounded).
- Prefixed health routes are also exempt from the `response_model` warning.

## 0.1.1 — 2026-11-28

Fixes from running 0.1.0 on five real FastAPI backends, where about half of the blocking findings were false alarms.

### Severity rule
- A finding blocks only when it would crash or corrupt the app, expose data or a secret, or hang a worker forever. Heuristics never block. Documented in `AUDIT-AND-REPORTING.md`.
- Now warnings instead of blocking: Read-Modify-Write suspects, module-level global state, external HTTP inside a DB transaction, `lazy="raise"`, engine `pool_pre_ping` / `statement_timeout`, FK without index, root `Dockerfile`, missing health endpoints, index without `CONCURRENTLY`, missing `lock_timeout`, empty `downgrade()`.

### False alarms fixed
- `.env` / key files: decided by git itself (`git ls-files`, `git check-ignore`) from the audited folder, so a backend inside a larger repository whose root `.gitignore` covers `.env` is no longer reported as committed. Committed files stay blocking; files that are merely not ignored are a new warning (`unignored-env-or-key`).
- Unauthenticated `/{id}`: auth carried by an `Annotated[..., Depends(...)]` alias (`user: CurrentUser`) and Turkish dependency names (`aktif_kullanici`, `oturum`, `yetki`, …) are recognised.
- Raw exception leak: exception handlers for the project's own exception classes or `HTTPException`, `str(e)` of a project-defined domain error, and `exc.detail` / `exc.code` / `exc.status_code` are no longer leaks. `str(e)` of an arbitrary exception and driver attributes (`args`, `orig`, `pgerror`, …) still block.
- Global state: per-process caches (`_key_cache`, a cached `_access_token`) and `set[asyncio.Task]` registries are skipped. Rate-limit counters, sessions, revoked tokens and OTP/nonce state are still reported.
- Outbound HTTP timeout: `httpx` clients are only reported with an explicit `timeout=None` (httpx defaults to 5 s). `requests` / `urllib` without a timeout still block.
- Test helpers (`tests/`, `migration_tests/`, `conftest.py`, `test_*.py`, `*_test.py`) are no longer audited as application code.
- Migrations: `SET NOT NULL` after an `UPDATE` of the same table in the same migration (add nullable → backfill → set NOT NULL) is a new warning, "SET NOT NULL scans the table under an exclusive lock", instead of blocking. Column type changes are a new warning, "Column type change rewrites the table", and widening `varchar(n)` is not reported at all (PostgreSQL does it without a rewrite). `ALTER TABLE … DROP CONSTRAINT / DEFAULT / NOT NULL / INDEX` is not data loss. `drop_table` / `drop_column` stay blocking.

### Safety
- `concurrency_probe.py` refuses any host other than localhost / 127.0.0.1 / ::1 unless `--allow-remote` is passed, and refuses POST/PUT/PATCH/DELETE or `--idempotency-check` unless `--allow-writes` is passed. `verify.py --url` reports a refused probe as skipped and accepts `--allow-remote`.
- README: how to install from a private repository without the installer reporting repository names.

### Windows
- All scripts and `tests/run.py` write UTF-8, so a Turkish (cp1254) or other legacy console no longer crashes on the report icons.

### Tests
- New `decoys` fixture: each false alarm above next to a real problem of the same kind, so the check is proven to still fire. Each fix was reverted once to confirm the suite fails without it.
- New `git` group (committed / ignored / ignored by a parent repo / untracked `.env`) and probe-guard cases. 86 checks.

## 0.1.0 — 2026-11-28

Initial open-source release by Tuva Tech Valley.

### Four task-based Agent Skills (`agentskills.io`)
- `fastapi-prod-ready`: hardens existing FastAPI + PostgreSQL + SQLAlchemy 2.0 (async) + Alembic backends without rewriting architecture, or scaffolds a clean production starter.
- `backend-review`: read-only AST audit + semantic verification -> `BACKEND_REPORT.md` & `findings.json`.
- `concurrency-check`: static concurrency AST scan + zero-dependency live parallel request probe (`2/10/20` concurrent requests, event-loop stall ratio, double-click idempotency check) + async race test guidance -> `CONCURRENCY_REPORT.md`.
- `migration-review`: read-only Alembic & SQL zero-downtime migration lock/data-loss audit + unindexed Foreign Key detection -> `MIGRATION_REPORT.md`.

### Zero-dependency Python 3.11+ toolkit (`skills/fastapi-prod-ready/scripts/`)
- `ast_audit.py`: Python `ast`-based checks for event-loop blocking calls inside `async def`, RMW race suspects, missing idempotency protection, multi-worker global mutable state, `async_sessionmaker(expire_on_commit=False)`, `lazy="raise"`, `BackgroundTasks` session reuse, external HTTP inside open DB transactions, async engine pool/timeout tuning, unindexed Foreign Keys, missing `response_model`, IDOR ownership risks, unsafe CORS, raw exception leaks, missing HTTP client timeouts, `/healthz` vs `/readyz` separation, and non-root `Dockerfile`.
- `migration_audit.py`: AST & SQL scanner for non-concurrent `op.create_index`, unsafe `nullable=False` column additions, destructive `drop_column`/`alter_column`, missing `lock_timeout`/`statement_timeout`, empty `downgrade()`, and unindexed FKs.
- `concurrency_probe.py`: pure-stdlib `asyncio` parallel HTTP/1.1 burst probe + latency scaling ratio detector + double-click idempotency checker.
- `check_forbidden.py`, `backend_report.py`, `install.py`, `verify.py`.

### Self-testing regression suite
- `tests/run.py` with four fixtures (`clean`, `planted`, `migration-bad`, `concurrency-bad`), recall (`must`) and false-positive (`must_not`) assertions, live loopback probe test, `install.py` verification, and `SKILL.md` frontmatter/reference validation on Linux and Windows CI.
