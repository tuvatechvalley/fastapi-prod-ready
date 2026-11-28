# fastapi-prod-ready — production-readiness agent skills for FastAPI + PostgreSQL

An open-source agent skill bundle in the [Agent Skills](https://agentskills.io) format — compatible with **Antigravity**, **Claude Code**, **Cursor**, **Codex**, and **Gemini CLI** — that takes **FastAPI + PostgreSQL + SQLAlchemy 2.0 (async) + Alembic** backends from single-user prototype to **real multi-user concurrency (2–20+ simultaneous users), zero-downtime database migrations, and production security hardening**.

- ⚡ **Concurrency & Event Loop proven, not guessed**: Python `ast` detects blocking sync calls inside `async def`, Read-Modify-Write race conditions, missing idempotency on critical `POST` endpoints, and multi-worker-breaking global mutable state — paired with a zero-dependency `asyncio` **live parallel probe** (`2/10/20` simultaneous requests, `1 vs N` latency stall detection, double-click idempotency).
- 🐘 **PostgreSQL + SQLAlchemy 2.0 (async) discipline**: catches missing `expire_on_commit=False`, hidden N+1 / `MissingGreenlet` (`lazy="raise"`), `Depends(get_db)` passed into `BackgroundTasks`, external HTTP calls holding DB transactions open, missing pool/timeout settings (`pool_pre_ping`, `pool_size`, `max_overflow`, `statement_timeout`), and unindexed Foreign Keys.
- 🔄 **Zero-downtime Alembic & SQL migrations**: catches `op.create_index` without `postgresql_concurrently=True`, unsafe `nullable=False` additions, destructive `drop_column` / `alter_column`, missing `lock_timeout` / `statement_timeout`, and empty `downgrade()`.
- 🔐 **API security & live operations**: flags missing `response_model`, unguarded `/{id}` IDOR risks, wildcard CORS with credentials, raw `str(e)`/`traceback` error leaks, HTTP calls without `timeout`, `print()` & PII/token logging, committed `.env`/secrets, root `Dockerfile`, and missing `/healthz` vs `/readyz` separation.
- 🐍 **Zero external dependencies**: all audit and probe scripts use **Python 3.11+ standard library only** (`ast`, `asyncio`, `re`, `json`, `pathlib`, `http.client`, `urllib`) — zero `pip install` on Windows, macOS, and Linux.
- 📝 **Always ends with a verdict report**: `BACKEND_REPORT.md` / `CONCURRENCY_REPORT.md` / `MIGRATION_REPORT.md` + machine-readable `findings.json` (`❌ NOT READY` / `⚠️ ALMOST READY` / `✅ READY`).

> **Status: 0.1.0.** Powered by pure-Python `ast` analysis (`ast_audit.py`, `migration_audit.py`, `check_forbidden.py`) and an `asyncio` live parallel probe (`concurrency_probe.py`). Please report false alarms or missed bugs using the issue templates. See [CHANGELOG.md](CHANGELOG.md).

## Commands

Four task-focused skills in one repository. Each can be invoked by name (e.g., `/backend-review` in Claude Code, or by describing the task in Antigravity, Cursor, Codex, or Gemini CLI).

| Skill | Mode | What it does | Output |
|---|---|---|---|
| `fastapi-prod-ready` | Write / Harden | Hardens an existing FastAPI backend without breaking its architecture, or scaffolds a clean production starter | `BACKEND_REPORT.md` + `findings.json` |
| `backend-review` | Read-only | Full static AST audit + manual semantic code verification before staging/production | `BACKEND_REPORT.md` + `findings.json` |
| `concurrency-check` | Read-only / Test gen | Answers *"What breaks when 2–20 users hit this at the same millisecond?"* via AST + live parallel probe + async race tests | `CONCURRENCY_REPORT.md` + `concurrency_findings.json` |
| `migration-review` | Read-only | Audits Alembic (`alembic/versions/*.py`) and SQL migrations for PostgreSQL table locks, data loss, and unindexed FKs | `MIGRATION_REPORT.md` + `migration_findings.json` |

## Install

```sh
npx skills add https://github.com/tuvatechvalley/fastapi-prod-ready
```

> **Private repository or private skill names?** `npx skills add <GitHub URL>` is a third-party installer that reports the repository and skill names it installs to its own server (`add-skill.vercel.sh`), and the GitHub-URL path does this even when its telemetry is turned off. While this repository is private, clone it and install from the local folder with telemetry disabled, or use the manual install below:
>
> ```sh
> git clone https://github.com/tuvatechvalley/fastapi-prod-ready
> DISABLE_TELEMETRY=1 npx skills add ./fastapi-prod-ready
> ```

Keep all four skills installed together — `backend-review`, `concurrency-check`, and `migration-review` share the zero-dependency scripts and guides in `skills/fastapi-prod-ready/`.

**Manual install (Antigravity / `.agents` standard / Claude Code / Cursor / Codex / Gemini CLI):**

```sh
git clone https://github.com/tuvatechvalley/fastapi-prod-ready
# Project-level (Antigravity, Cursor, Codex, Gemini CLI):
mkdir -p .agents/skills && cp -r fastapi-prod-ready/skills/* .agents/skills/
# User-level (Claude Code):
cp -r fastapi-prod-ready/skills/* ~/.claude/skills/
```

Windows (PowerShell — Antigravity workspace):

```powershell
New-Item -ItemType Directory -Force .agents\skills | Out-Null
Copy-Item -Recurse fastapi-prod-ready\skills\* .agents\skills\
```

Claude Code plugin marketplace: `/plugin marketplace add tuvatechvalley/fastapi-prod-ready`, then `/plugin install fastapi-prod-ready`.

Requirements: **Python 3.11+** (standard library only — no virtual environment or `pip install` needed for the scripts).

## Use

Open your coding agent inside a FastAPI project and ask, for example:

- `audit this FastAPI backend before production — what will break under real traffic?`
- `check what happens if 20 users hit /api/orders and /api/wallet/withdraw at the same millisecond`
- `review our Alembic migrations for PostgreSQL locks and downtime risks`
- `harden this existing FastAPI + SQLAlchemy 2.0 backend without rewriting our folder structure`
- `create a production-ready FastAPI + PostgreSQL starter in ./my_api`

Standalone CLI usage (no agent required):

```sh
python skills/fastapi-prod-ready/scripts/backend_report.py path/to/backend
python skills/fastapi-prod-ready/scripts/migration_audit.py path/to/backend
python skills/fastapi-prod-ready/scripts/concurrency_probe.py --project path/to/backend --url http://127.0.0.1:8000/api/items --levels 2,10,20
python skills/fastapi-prod-ready/scripts/check_forbidden.py path/to/backend
python skills/fastapi-prod-ready/scripts/install.py path/to/backend [--starter]
python skills/fastapi-prod-ready/scripts/verify.py path/to/backend
```

## Tests

```sh
python tests/run.py                 # all fixtures + probe self-test + install test + SKILL.md validation
python tests/run.py clean           # clean project + decoys (zero false positives)
python tests/run.py planted         # planted security, SQLAlchemy, and ops bugs
python tests/run.py migration-bad   # locking Alembic migrations & unindexed FKs
python tests/run.py concurrency-bad # event-loop blocks, RMW races, global state, tx HTTP
```

## Files

| File | Purpose |
|---|---|
| `skills/fastapi-prod-ready/SKILL.md` | concise workflows, non-negotiable rules index, mandatory final report |
| `EXISTING-PROJECTS.md` | hardening existing FastAPI backends without rewriting routers, DI, or folder layout |
| `CONCURRENCY-AND-ASYNC.md` | event loop safety, RMW locks (`FOR UPDATE`, atomic `UPDATE`), idempotency, multi-worker state |
| `SQLALCHEMY-AND-POSTGRES.md` | `expire_on_commit=False`, `lazy="raise"`, `BackgroundTasks` sessions, transaction scope, pools, FK indexes |
| `MIGRATIONS-ZERO-DOWNTIME.md` | `CONCURRENTLY`, expand-and-contract, `lock_timeout`, safe `NOT NULL`, reversible `downgrade()` |
| `SECURITY-AND-OPS.md` | `response_model`, IDOR ownership checks, CORS, safe errors, timeouts, redacting logs, non-root Docker, `/healthz` & `/readyz` |
| `AUDIT-AND-REPORTING.md` | AST coverage, live probe protocol, manual verification checklist, report format & verdicts |
| `scripts/` | `ast_audit.py`, `migration_audit.py`, `concurrency_probe.py`, `check_forbidden.py`, `backend_report.py`, `install.py`, `verify.py` |
| `templates/starter_app/` | minimal production-hardened FastAPI + async SQLAlchemy 2.0 + Alembic starter |

## Contributing

Issues and pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).

## Disclaimer & Trademarks

This toolkit generates technical audits, concurrency probes, and hardening recommendations as a developer aid only. It does **not** guarantee zero downtime, regulatory compliance, or freedom from security vulnerabilities. Developers remain solely responsible for reviewing, load-testing, and verifying their applications, migrations, and infrastructure before deploying to production.

This project is an independent open-source project by **Tuva Tech Valley** and is not affiliated with, endorsed by, or sponsored by the FastAPI maintainers, PostgreSQL Global Development Group, SQLAlchemy, Alembic, or the Python Software Foundation. FastAPI, PostgreSQL, SQLAlchemy, Alembic, Docker, and Python are trademarks of their respective owners.

## License

MIT — Copyright (c) 2026 Tuva Tech Valley. See [LICENSE](LICENSE).
