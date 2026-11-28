# Contributing

Issues and pull requests are welcome. Every pull request is reviewed by a maintainer before it is merged.

## The most useful contributions

1. **False alarms** — the audit flagged safe code. Open a **False alarm** issue with the finding and a minimal snippet.
2. **Missed problems** — a real concurrency race, event-loop stall, PostgreSQL lock, or security leak the audit missed. Open a **Missed problem** issue with root cause and fix.
3. A pull request that turns a report into a regression fixture and a fix.

## Before you open a pull request

```sh
python -m py_compile skills/fastapi-prod-ready/scripts/*.py tests/run.py
python tests/run.py        # must end with "everything passes"
```

- **A check changes -> a fixture changes.** `tests/fixtures/` holds minimal projects with planted problems (`must`) and decoys (`must_not`). Fixing a false alarm adds the pattern as a decoy; adding a check plants the problem and at least one safe decoy.
- **One topic per pull request.** Keep a check, its guide text, and its fixture together.

## What a reviewer checks

This package runs Python scripts on developers' machines, and coding agents follow its Markdown instructions. Both are reviewed as code.

- **Zero dependencies (`skills/fastapi-prod-ready/scripts/`):** Python 3.11+ standard library only (`ast`, `re`, `json`, `pathlib`, `asyncio`, `http.client`, `urllib`, etc.). Zero `pip install`.
- **AST-first accuracy:** Python code checks must use `ast` so comments, docstrings, and string literals do not trigger false alarms.
- **Safety:** Audit scripts never send project code to external hosts (`concurrency_probe.py` only contacts the URL explicitly supplied by the user), never execute audited project code via `import`/`exec`, and never print secret values into reports.
- **Agent-neutral:** Works across Antigravity, Claude Code, Cursor, Codex, and Gemini CLI without vendor-only syntax.
- **Severity discipline:** Blocking (`❌`) is reserved for bugs that corrupt data under concurrency, lock production tables, expose user data/secrets, or crash requests. Heuristic patterns stay warnings (`⚠️`) until verified by reading the code.

## Security problems

Do not open a public issue. See [SECURITY.md](SECURITY.md).

## License

By contributing you agree that your contribution is released under the repository's [MIT license](LICENSE).
