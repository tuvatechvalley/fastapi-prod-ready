# Changelog

Versions follow [semantic versioning](https://semver.org). While the version is `0.x`, check titles and severities may evolve based on real-world backend feedback.

## [0.3.1] - 2026-12-04

### Added
- **Async lazy relationship access check (`async-lazy-relationship-access` in `ast_audit.py`):** detects `async def` queries (`select(Model)`, `db.get(Model, ...)`, `db.scalars(...)`) that access a non-eager SQLAlchemy `relationship()` attribute without `selectinload`/`joinedload`/`subqueryload`/`immediateload`/`contains_eager` (or `awaitable_attrs` / `db.refresh(..., [...])`), preventing runtime `MissingGreenlet` and `lazy="raise"` crashes.
- **Regression & decoy tests (`check_prod_edge_cases` in `tests/run.py`):** verifies recall and zero false positives across async relationship loading, CORS middleware variants, and PostgreSQL `statement_timeout` configurations.

### Improved
- **CORS wildcard + credentials detection (`unsafe-cors-wildcard`):** now also catches `Middleware(CORSMiddleware, ...)`, direct `CORSMiddleware(app, ...)` ASGI wrapping, `**kwargs` unpacking, and `os.getenv(..., "*").split(",")` fallbacks while ignoring safe filter comprehensions (`if o != "*"`).
- **PostgreSQL `statement_timeout` detection (`async-engine-pool-config`):** flags explicitly disabled timeouts (`"0"`, `0`, `None`, `"0ms"`, `"0s"`), resolves nested `server_settings` variables inside `connect_args`, and recognizes `SET statement_timeout` in SQLAlchemy `@event.listens_for(..., "connect")` listeners and DSN URLs.

## [0.3.0] - 2026-12-03

### Added
- **SARIF v2.1.0 export (`sarif_export.py`):** `--sarif` (`results.sarif`) and `--format sarif` stdout support in `backend_report.py` and `verify.py` for GitHub Code Scanning integration.
- **Reusable Composite GitHub Action (`action.yml`):** Zero-dependency CI gate with `verdict`, `blocking-count`, `warning-count`, `sarif-file`, `report-file`, and `findings-file` outputs.
- **Project configuration (`config_loader.py`):** Stdlib `tomllib` loader for `.fastapi-prod-ready.toml` and `pyproject.toml` `[tool.fastapi-prod-ready]` (`ignore`, `ignore_paths`, `per_file_ignores`, `skip_migrations`, `migrations_since`, `fail_on`) plus `--config` and `--fail-on {blocking,warning}` CLI flags.
- **New AST checks (`extra_rules.py`):** `httpx-client-per-request` and `in-memory-rate-limiter` (`warning` level, `# prod-ready:allow` supported).

### Fixed
- Nested parentheses in finding locations (e.g. `app/main.py:40 (file.read() in upload)`) now preserve file URI and `startLine` in SARIF output.
- GitHub Action `fail_on` threshold now honors `.fastapi-prod-ready.toml` when workflow `fail-on` input is omitted.

## 0.2.1 — 2026-11-28

False alarms 0.2.0 introduced on real backends (6 new blockers, 3 of them wrong or over-graded).

- Settings secrets: a placeholder default (`dev-secret-degistir`, `change-me-in-production`, …) is no longer a blocking "hardcoded secret". If the project rejects that literal at startup (`== "..."` or `.startswith("...")`), it is not reported; otherwise it is a new warning, "Placeholder secret default with no startup check". Real-looking secret literals stay blocking.
- `op.drop_constraint(None, ...)` blocks only in `upgrade()`; in `downgrade()` it breaks only a rollback and is a warning, like an empty `downgrade()`.
- Engine findings are titled "Database engine missing …" and name the function (`create_engine` / `create_async_engine`), since they cover sync engines too.
- Tests: secret-grading decoys, an `upgrade()` `drop_constraint(None)` case; 130 checks.

## 0.2.0 — 2026-11-28

Major accuracy, resilience, and starter-template release incorporating real-world audits across production FastAPI + PostgreSQL backends (including 104-migration / 45+ endpoint apps).

### P0 Resilience & Starter Template Fixes
- `check_forbidden.py`, `ast_audit.py`, and `migration_audit.py`: switched directory walking to `os.walk(..., followlinks=False, onerror=...)` with `SKIP_DIRS` pruning and `except OSError`, preventing crashes on Windows NTFS junctions, symlinks, and unreadable folders.
- `concurrency_probe.py`: stores up to 64 KB of response text on `ProbeSample` so idempotency JSON parsing no longer fails silently on responses larger than 256 bytes.
- `templates/starter_app/` & `CONCURRENCY-AND-ASYNC.md`: replaced dummy `_ = idempotency_key` in `withdraw()` with a real `Withdrawal` table (`UniqueConstraint("owner_id", "idempotency_key")`), scoped `Order` idempotency per user, updated `withdraw()` to work with SQLAlchemy 2.0 autobegin (avoiding `InvalidRequestError: A transaction is already begun`), added `try/except -> 503` on `/readyz`, and added `poolclass=pool.NullPool` + `run_migrations_offline()` to `alembic/env.py`.

### P1 Recall Upgrades (AST & Migrations)
- **2-pass blocking helper detection (`ast_audit.py`):** catches sync helpers (e.g. `security.verify_password` wrapping `bcrypt.checkpw`) called directly inside `async def` without `asyncio.to_thread`.
- **1-hop CORS variable & `BaseSettings` wildcard detection:** resolves `origins = ... else ["*"]` and flags `BaseSettings` fields defaulting CORS origins to `*`.
- **SQLAlchemy 2.0 `autobegin` HTTP-in-tx detection:** catches outbound HTTP calls sitting between DB reads/writes and `await db.commit()` even without an explicit `async with db.begin():`.
- **`slowapi.Limiter` hygiene:** warns on in-memory `Limiter(...)` without Redis `storage_uri` and warns when `Limiter(...)` is instantiated but neither `SlowAPIMiddleware` nor `@limiter.limit(...)` is active.
- **Check-then-insert & domain RMW:** expands `RMW_STATE_NAMES` (`xp`, `streak`, `score`, `level`) and flags `SELECT -> if None: db.add(...) -> commit()` without `IntegrityError` / `ON CONFLICT`.
- **Upload & disk safety:** warns on unbounded `await file.read()` on `UploadFile` and flags `Path.rglob/glob/iterdir` inside `async def`.
- **Real idempotency, `/readyz` 503 & `lifespan`:** ignores dummy `_ = idempotency_key` discards, warns when `/readyz` lacks `try/except` / `503`, and warns when `FastAPI(...)` apps with a DB engine omit `lifespan` + `engine.dispose()`.
- **Alembic PostgreSQL hazards (`migration_audit.py`):** blocks on `op.drop_constraint(None, ...)` (crashes on PostgreSQL) and warns on `op.create_foreign_key(...)` against existing tables (`NOT VALID` + `VALIDATE CONSTRAINT`).

### P2 False-Positive Reductions
- **RBAC Admin/Editor IDOR filter:** skips `idor-missing-ownership` on routes protected by privileged role dependencies (`Admin`, `Editor`, `Staff`, `Superuser`, `Moderator`, `Yonetici`).
- **`create_async_engine(..., **_kwargs)` unpacking:** resolves 1-hop dict variables passed via `**kwargs`.
- **CLI / seed script context:** skips `async-blocking-call` and `raw-print-calls` in standalone CLI/seed scripts with no FastAPI routes.
- **Data-only migrations:** excludes migrations with zero DDL in `upgrade()` from `Empty or non-reversible downgrade()` warnings.

### Included from Unreleased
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
