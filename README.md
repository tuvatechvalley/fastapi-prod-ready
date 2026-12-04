# fastapi-prod-ready — pre-production audit & hardening skills for FastAPI + PostgreSQL

An open-source agent skill bundle in the [Agent Skills](https://agentskills.io) format — compatible with **Antigravity**, **Claude Code**, **Cursor**, **Codex**, and **Gemini CLI** — that takes **FastAPI + PostgreSQL + SQLAlchemy 2.0 (async) + Alembic** backends from a single-user localhost prototype to **real multi-user concurrency (2–20+ simultaneous users), zero-downtime database migrations, and production security**.

- ⚡ **Concurrency & Event Loop proven, not guessed**: Python `ast` catches blocking sync calls inside `async def`, Read-Modify-Write race suspects, missing idempotency on critical `POST` endpoints, and multi-worker-unsafe global state — paired with a zero-dependency `asyncio` **live parallel burst probe** (`2/10/20` simultaneous requests, `1 vs N` latency stall ratio, double-click idempotency).
- 🐘 **PostgreSQL + SQLAlchemy 2.0 (async) discipline**: catches missing `expire_on_commit=False`, hidden N+1 / `MissingGreenlet` (`lazy="raise"`), `Depends(get_db)` (including `Annotated` aliases) passed into `BackgroundTasks`, external HTTP calls holding DB transactions open, missing engine pool/timeout settings, PgBouncer transaction-pooler pitfalls, and unindexed Foreign Keys.
- 🔄 **Zero-downtime Alembic & SQL migrations**: catches `op.create_index` without `postgresql_concurrently=True` + `autocommit_block()`, unsafe `NOT NULL` additions vs backfilled `SET NOT NULL` table scans, table-rewriting column type changes (while allowing zero-rewrite `VARCHAR` widening), destructive `drop_column` / `drop_table`, missing `lock_timeout` / `statement_timeout`, and empty `downgrade()` — with `--migrations-since <rev>` to skip migrations already live in production.
- 🔐 **API security & live operations**: flags unauthenticated or unscoped `/{id}` IDOR routes, `jwt.decode` without signature verification or `algorithms=`, wildcard CORS with credentials, raw DB/driver `str(e)` leaks (while allowing project domain exceptions), unbounded `?limit=` page sizes, `requests`/`urllib` calls without `timeout`, `print()` & PII/token logging, committed or unignored `.env`/keys, root `Dockerfile`, and missing `/healthz` vs DB-checked `/readyz` separation.
- 🎯 **Built for low false-positive noise**: strict severity rule (`❌ Blocking` only on crash, data/secret exposure, or infinite worker hang; heuristics and operational hardening are `⚠️ Warning`), `# prod-ready:allow <reason>` audit trail in the final report, and **134 regression checks** with paired decoys tested against real backends.
- 🐍 **Zero external dependencies**: every script in `skills/fastapi-prod-ready/scripts/` uses **Python 3.11+ standard library only** (`ast`, `asyncio`, `ssl`, `re`, `json`, `pathlib`, `urllib`) — zero `pip install` on Windows, macOS, and Linux.

> **Status: 0.3.1.** Calibrated against real FastAPI + PostgreSQL backends (134 regression and decoy checks). Report false alarms or missed bugs via the issue templates. See [CHANGELOG.md](CHANGELOG.md).

---

## Why FastAPI Prototypes Break in Production (What Standard Linters Miss)

`ruff`, `flake8`, `mypy`, and `bandit` check syntax, types, and generic Python style. They do **not** model the runtime behavior of **FastAPI + async SQLAlchemy 2.0 + Alembic + PostgreSQL** when 20 users hit your API at the same millisecond or when a migration runs against a live table:

| Production Failure | Why It Worked on Localhost (1 User) | What Happens Under Real Traffic / Deploy | How `fastapi-prod-ready` Catches It |
|---|---|---|---|
| **Double-spend / negative stock** | Requests ran one by one in Swagger | 2 simultaneous requests read `balance=100`, both pass `if balance >= 80`, both subtract `80` | AST detects `SELECT -> if -> UPDATE/commit` without `with_for_update()`, atomic `UPDATE ... WHERE`, or `IntegrityError`; live probe fires simultaneous `POST` bursts |
| **Entire worker freezes** | 1 user never notices a 200 ms sync call | A single `requests.get`, `time.sleep`, or `bcrypt.checkpw` inside `async def` blocks the event loop for **all** concurrent users | AST flags sync blocking calls inside `async def` (ignoring sync `def` routes and `asyncio.to_thread`); live probe measures `N=1` vs `N=20` latency scaling |
| **`Session is closed` / `MissingGreenlet` crashes** | Lazy loads or fast background tasks happened to finish in time | `Depends(get_db)` closes as soon as the response returns while `BackgroundTasks` is still running; post-commit attribute access crashes | AST catches `db` (and `Annotated[AsyncSession, Depends(get_db)]` aliases) passed to `BackgroundTasks.add_task`, missing `expire_on_commit=False`, and missing `lazy="raise"` |
| **Connection pool exhaustion** | 1 request holding a DB tx open for 2 s is invisible | `httpx` call inside `async with db.begin():` holds row locks and drains `pool_size` across 10–20 users | AST flags outbound HTTP calls inside open DB transaction blocks and checks engine `pool_pre_ping`, `statement_timeout` / `command_timeout`, and pool sizing |
| **Zero-downtime deploy outage** | `CREATE INDEX` on 50 local rows takes 2 ms | Non-concurrent index or `ALTER COLUMN` without `lock_timeout` queues behind a slow query and blocks **all** reads and writes on the table | AST & SQL scanner checks `postgresql_concurrently=True`, `autocommit_block()`, `lock_timeout`, backfill vs unbackfilled `NOT NULL`, type rewrites, and unindexed Foreign Keys |
| **Forged JWTs, IDOR & OOM** | Tested only with valid tokens and `?limit=10` | `jwt.decode(..., options={"verify_signature": False})` accepts forged tokens; `GET /orders/{id}` leaks other users' rows; `?limit=1000000` loads the whole table | AST flags unverified `jwt.decode` (PyJWT & `python-jose`), unauthenticated/unscoped `/{id}` routes, unbounded `limit`/`page_size`, and raw driver error leaks |

---

## Sample Report Output

Running `backend_report.py` and `concurrency_probe.py` produces human-readable Markdown reports (`BACKEND_REPORT.md`, `MIGRATION_REPORT.md`, `CONCURRENCY_REPORT.md`) plus machine-readable JSON (`findings.json`):

```markdown
# Backend Production-Readiness Report

- **Project:** `acme-payments-api`
- **Verdict:** **❌ NOT READY**
- **Counts:** ❌ 2 blocking · ⚠️ 3 warning · 📝 0 manual · ✅ 4 ok

## ❌ Blocking (must fix before production)

### [PostgreSQL & SQLAlchemy 2.0] Request DB session passed to BackgroundTasks
- **Details:** `Depends(get_db)` closes the session when the response finishes, causing `Session is closed` errors in background tasks: app/routers/checkout.py:64 (db -> background_tasks.add_task).
- **Fix:** Pass only primitive IDs to `background_tasks.add_task(...)` and open a fresh `async with AsyncSessionLocal() as db:` inside the background function.

### [API Security & Ops] JWT decoded without signature or algorithm check
- **Details:** Anyone can forge a token that this code accepts: app/security.py:28 (jwt.decode: no algorithms= list).
- **Fix:** Pass the key and an explicit list, e.g. `jwt.decode(token, key, algorithms=["HS256"])`.

## ✔️ Accepted on purpose (`# prod-ready:allow`)
- `app/security.py:19`: issuer is read only to pick the verification key
```

And from `CONCURRENCY_REPORT.md` when probing a live local/staging endpoint:

```markdown
## Live Parallel Burst Metrics

| Concurrency (N) | Wall (ms) | Min (ms) | Median (ms) | P95 (ms) | Max (ms) | Scaling vs N=1 | Statuses |
|---:|---:|---:|---:|---:|---:|---:|---|
| 1 | 34.2 | 34.2 | 34.2 | 34.2 | 34.2 | 1.00x | `{'200': 1}` |
| 2 | 68.9 | 34.5 | 51.6 | 68.8 | 68.8 | 1.51x | `{'200': 2}` |
| 10 | 345.1 | 35.0 | 189.4 | 344.8 | 344.8 | 5.54x | `{'200': 10}` |
| 20 | 688.7 | 35.1 | 362.0 | 688.2 | 688.2 | 10.58x | `{'200': 20}` |

### [Live Concurrency Probe] Event-loop blocking detected under live parallel load
- **Details:** 1 request took 34.2 ms, while N=20 parallel requests had median 362.0 ms (10.6x baseline; wall=688.7 ms), indicating requests executed serially instead of concurrently.
```

---

## Commands (Four Task-Based Skills)

Each skill can be invoked by slash command (`/backend-review` in Claude Code) or by natural-language request in **Antigravity**, **Cursor**, **Codex**, or **Gemini CLI**.

| Skill | Mode | What it does | Output |
|---|---|---|---|
| `fastapi-prod-ready` | Write / Harden | Hardens an existing FastAPI backend without breaking its architecture, or scaffolds a clean production starter | `BACKEND_REPORT.md` + `findings.json` |
| `backend-review` | Read-only | Full static AST + migration + security scan followed by mandatory semantic code verification | `BACKEND_REPORT.md` + `findings.json` |
| `concurrency-check` | Read-only / Test gen | Answers *"What breaks when 2–20 users hit this at the same millisecond?"* via AST + live parallel burst probe + async race tests | `CONCURRENCY_REPORT.md` + `concurrency_findings.json` |
| `migration-review` | Read-only | Audits Alembic (`alembic/versions/*.py`) and SQL migrations for PostgreSQL table locks, data loss, and unindexed FKs | `MIGRATION_REPORT.md` + `migration_findings.json` |

---

## Install

```sh
npx skills add https://github.com/tuvatechvalley/fastapi-prod-ready
```

> **Private repository or offline install?** `npx skills add <GitHub URL>` is a third-party installer that reports the repository and skill names it installs to its own server (`add-skill.vercel.sh`), even when telemetry is disabled. To install without external reporting, clone locally first or use the manual install below:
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

Requirements: **Python 3.11+** (standard library only — no virtual environment or `pip install` needed).

---

## Use

### 1. With Your Coding Agent
Open your agent inside a FastAPI repository and ask:
- `audit this FastAPI backend before production — what will break under real traffic?`
- ` only migrations after revision 0004_init are new — run a backend review with --migrations-since 0004_init`
- `check what happens if 20 users hit /api/orders and /api/wallet/withdraw at the same millisecond`
- `review our Alembic migrations for PostgreSQL locks and downtime risks`
- `harden this existing FastAPI + SQLAlchemy 2.0 backend without changing our folder structure`
- `create a production-ready FastAPI + PostgreSQL starter in ./my_api`

### 2. Standalone CLI (No Agent Required)

```sh
# Full backend + migration + secret audit (skipping migrations already applied in production):
python skills/fastapi-prod-ready/scripts/backend_report.py path/to/backend [--migrations-since <prod_revision>]

# Migration-only zero-downtime audit:
python skills/fastapi-prod-ready/scripts/migration_audit.py path/to/backend [--since <prod_revision>]

# Static concurrency scan + live parallel burst probe (local server by default):
python skills/fastapi-prod-ready/scripts/concurrency_probe.py --project path/to/backend --url http://127.0.0.1:8000/api/items --levels 2,10,20

# Live double-click idempotency POST probe (requires --allow-writes against a disposable test DB):
python skills/fastapi-prod-ready/scripts/concurrency_probe.py --url http://127.0.0.1:8000/api/orders --method POST --body '{"amount": 100}' --idempotency-check --allow-writes

# Forbidden patterns & secrets check:
python skills/fastapi-prod-ready/scripts/check_forbidden.py path/to/backend

# Install toolkit scripts into a project (or scaffold a fresh production starter):
python skills/fastapi-prod-ready/scripts/install.py path/to/backend [--starter]
python skills/fastapi-prod-ready/scripts/verify.py path/to/backend
```

### 3. In Your Project's CI (GitHub Actions — Zero `pip install`)

Use the reusable GitHub Action with SARIF upload to surface findings directly in GitHub Code Scanning and pull requests:

```yaml
permissions:
  contents: read
  security-events: write

jobs:
  fastapi-audit:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - id: audit
        uses: tuvatechvalley/fastapi-prod-ready@v0.3.1
        with:
          project-path: "."
          migrations-since: "<live_prod_revision>"
          sarif: "true"
          fail-on-blocking: "true"
      - if: always() && steps.audit.outputs.sarif-file != ''
        uses: github/codeql-action/upload-sarif@v3
        with:
          sarif_file: ${{ steps.audit.outputs.sarif-file }}
```

Or, after running `install.py .` (which copies the zero-dependency scripts into `tools/fastapi_prod_ready/`), run the CLI directly (pass `--sarif` to write `results.sarif`, or `--format sarif` for SARIF JSON on stdout):

```yaml
- uses: actions/setup-python@v5
  with:
    python-version: "3.12"
- name: FastAPI production-readiness audit
  run: python tools/fastapi_prod_ready/backend_report.py . --migrations-since <live_prod_revision> --sarif
```

#### Project Configuration (`.fastapi-prod-ready.toml` & `--fail-on`)

Configure rule/path suppressions and default thresholds in `.fastapi-prod-ready.toml` (or `[tool.fastapi-prod-ready]` in `pyproject.toml`):

```toml
ignore = ["missing-lifespan-dispose"]
ignore_paths = ["scripts/*", "legacy/**"]
fail_on = "warning"          # "blocking" (default) or "warning"
migrations_since = "0004_init"

[per_file_ignores]
"app/seed.py" = ["raw-print-calls"]
```

Override from CLI at any time with `--config path/to/config.toml` or `--fail-on warning`.

---

## Tests

```sh
python tests/run.py                 # all 134 checks: fixtures + decoys + git + health + since + install + live probe + edge cases
python tests/run.py clean           # clean project + decoys (zero false positives)
python tests/run.py decoys          # paired real bugs vs look-alike safe code (Annotated aliases, custom errors, caches, JWT, pagination)
python tests/run.py real-world      # 2-pass blocking helpers, autobegin tx HTTP, slowapi, UploadFile, RBAC, **_kwargs, CLI seeds, broken FK/downgrade
python tests/run.py planted         # planted security, SQLAlchemy, and ops bugs
python tests/run.py migration-bad   # locking Alembic migrations & unindexed FKs
python tests/run.py concurrency-bad # event-loop blocks, RMW races, global state, tx HTTP
```

---

## Files

| File | Purpose |
|---|---|
| `skills/fastapi-prod-ready/SKILL.md` | concise workflows, non-negotiable rules index, mandatory final report |
| `EXISTING-PROJECTS.md` | hardening existing FastAPI backends without rewriting routers, DI, or folder layout; `# prod-ready:allow <reason>` & `--migrations-since` |
| `CONCURRENCY-AND-ASYNC.md` | event loop safety, RMW locks (`FOR UPDATE`, atomic `UPDATE`), idempotency, multi-worker state, pytest async race template |
| `SQLALCHEMY-AND-POSTGRES.md` | `expire_on_commit=False`, `lazy="raise"`, `BackgroundTasks` sessions, transaction scope, pools, PgBouncer (`NullPool` + `command_timeout`), FK indexes |
| `MIGRATIONS-ZERO-DOWNTIME.md` | `CONCURRENTLY`, expand-and-contract, `lock_timeout`, safe `NOT NULL`, reversible `downgrade()` |
| `SECURITY-AND-OPS.md` | `response_model`, IDOR ownership checks, CORS, safe errors, timeouts, redacting logs, non-root Docker, `/healthz` & `/readyz` |
| `AUDIT-AND-REPORTING.md` | AST coverage, severity rule, live probe protocol, manual verification checklist, report format & verdicts |
| `scripts/` | `ast_audit.py`, `migration_audit.py`, `concurrency_probe.py`, `check_forbidden.py`, `backend_report.py`, `install.py`, `verify.py` |
| `templates/starter_app/` | minimal production-hardened FastAPI + async SQLAlchemy 2.0 + Alembic starter |

## Contributing

Issues and pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).

## Disclaimer & Trademarks

This toolkit generates technical audits, concurrency probes, and hardening recommendations as a developer aid only. It does **not** guarantee zero downtime, regulatory compliance, or freedom from security vulnerabilities. Developers remain solely responsible for reviewing, load-testing, and verifying their applications, migrations, and infrastructure before deploying to production.

This project is an independent open-source project by **Tuva Tech Valley** and is not affiliated with, endorsed by, or sponsored by the FastAPI maintainers, PostgreSQL Global Development Group, SQLAlchemy, Alembic, or the Python Software Foundation. FastAPI, PostgreSQL, SQLAlchemy, Alembic, Docker, and Python are trademarks of their respective owners.

## License

MIT — Copyright (c) 2026 Tuva Tech Valley. See [LICENSE](LICENSE).
