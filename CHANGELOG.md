# Changelog

Versions follow [semantic versioning](https://semver.org). While the version is `0.x`, check titles and severities may evolve based on real-world backend feedback.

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
