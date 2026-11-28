#!/usr/bin/env python3
"""Zero-dependency Alembic & PostgreSQL zero-downtime migration auditor."""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

from ast_audit import (
    Finding,
    SKIP_DIRS,
    audit_project as ast_audit_project,
    const_bool,
    const_str,
    dotted_name,
    get_kwarg,
    is_line_allowed,
    read_lines,
    rel_posix,
)

SQL_BLOCK_COMMENT_RE = re.compile(r"/\*[\s\S]*?\*/")
SQL_LINE_COMMENT_RE = re.compile(r"--[^\n]*")


def _strip_sql_comments(sql: str) -> str:
    no_block = SQL_BLOCK_COMMENT_RE.sub(lambda m: "\n" * m.group(0).count("\n"), sql)
    return SQL_LINE_COMMENT_RE.sub("", no_block)


def _find_migration_py_files(root: Path) -> tuple[list[Path], Path | None]:
    mig_files: list[Path] = []
    env_py: Path | None = None
    for candidate in ("alembic/versions", "migrations/versions", "db/migrations/versions"):
        vdir = root / candidate
        if vdir.is_dir():
            mig_files.extend(sorted(p for p in vdir.glob("*.py") if p.name != "__init__.py"))
            parent_env = vdir.parent / "env.py"
            if parent_env.is_file():
                env_py = parent_env
    return mig_files, env_py


def _find_sql_files(root: Path) -> list[Path]:
    sql_files: list[Path] = []
    for path in sorted(root.rglob("*.sql")):
        parts = set(path.relative_to(root).parts)
        if parts & SKIP_DIRS:
            continue
        if "tests" in parts or "test" in parts:
            continue
        sql_files.append(path)
    return sql_files


def _env_sets_timeouts(env_py: Path | None) -> tuple[bool, bool]:
    if env_py is None or not env_py.is_file():
        return False, False
    text = env_py.read_text(encoding="utf-8", errors="replace").lower()
    return ("lock_timeout" in text), ("statement_timeout" in text)


def _is_empty_body(stmts: list[ast.stmt]) -> bool:
    meaningful: list[ast.stmt] = []
    for st in stmts:
        if isinstance(st, ast.Pass):
            continue
        if isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant):
            if isinstance(st.value.value, str) or st.value.value is Ellipsis:
                continue
        if isinstance(st, ast.Raise) and isinstance(st.exc, (ast.Name, ast.Call)):
            if "NotImplementedError" in dotted_name(st.exc):
                continue
        meaningful.append(st)
    return len(meaningful) == 0


def audit_migrations(root: Path) -> list[Finding]:
    root = root.resolve()
    mig_files, env_py = _find_migration_py_files(root)
    sql_files = _find_sql_files(root)

    env_has_lock, env_has_stmt = _env_sets_timeouts(env_py)

    non_concurrent_index: list[str] = []
    concurrent_missing_autocommit: list[str] = []
    unsafe_add_not_null: list[str] = []
    destructive_ops: list[str] = []
    missing_timeouts: list[str] = []
    empty_downgrades: list[str] = []

    for mf in mig_files:
        lines = read_lines(mf)
        src = "\n".join(lines)
        rel = rel_posix(mf, root)
        try:
            tree = ast.parse(src, filename=str(mf))
        except SyntaxError:
            continue

        upgrade_fn: ast.FunctionDef | None = None
        downgrade_fn: ast.FunctionDef | None = None
        for stmt in tree.body:
            if isinstance(stmt, ast.FunctionDef):
                if stmt.name == "upgrade":
                    upgrade_fn = stmt
                elif stmt.name == "downgrade":
                    downgrade_fn = stmt

        if downgrade_fn is not None and not is_line_allowed(lines, downgrade_fn.lineno):
            if _is_empty_body(downgrade_fn.body):
                empty_downgrades.append(f"{rel}:{downgrade_fn.lineno}")

        if upgrade_fn is None:
            continue

        created_tables: set[str] = set()
        has_ddl_requiring_lock = False
        has_lock_timeout = env_has_lock
        has_stmt_timeout = env_has_stmt
        uses_autocommit_block = False

        for node in ast.walk(upgrade_fn):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                low = node.value.lower()
                if "lock_timeout" in low:
                    has_lock_timeout = True
                if "statement_timeout" in low:
                    has_stmt_timeout = True
            if isinstance(node, ast.Call):
                fname = dotted_name(node.func)
                if fname.endswith("autocommit_block"):
                    uses_autocommit_block = True

        for node in ast.walk(upgrade_fn):
            if not isinstance(node, ast.Call):
                continue
            fname = dotted_name(node.func)
            if fname == "op.create_table" and node.args:
                tname = const_str(node.args[0])
                if tname:
                    created_tables.add(tname)

        for node in ast.walk(upgrade_fn):
            if not isinstance(node, ast.Call) or is_line_allowed(lines, node.lineno):
                continue
            fname = dotted_name(node.func)

            if fname in {"op.create_index", "op.drop_index"}:
                table_arg = const_str(node.args[1]) if len(node.args) >= 2 else const_str(get_kwarg(node, "table_name"))
                is_new_table = bool(table_arg and table_arg in created_tables)
                if not is_new_table:
                    has_ddl_requiring_lock = True
                    conc = const_bool(get_kwarg(node, "postgresql_concurrently"))
                    if conc is not True:
                        non_concurrent_index.append(f"{rel}:{node.lineno} ({fname})")
                    elif not uses_autocommit_block:
                        concurrent_missing_autocommit.append(f"{rel}:{node.lineno} ({fname})")

            elif fname == "op.add_column":
                table_arg = const_str(node.args[0]) if node.args else const_str(get_kwarg(node, "table_name"))
                if not (table_arg and table_arg in created_tables):
                    has_ddl_requiring_lock = True
                    col_arg = node.args[1] if len(node.args) >= 2 else get_kwarg(node, "column")
                    if isinstance(col_arg, ast.Call) and dotted_name(col_arg.func).endswith("Column"):
                        nullable = const_bool(get_kwarg(col_arg, "nullable"))
                        has_default = get_kwarg(col_arg, "server_default") is not None
                        if nullable is False and not has_default:
                            col_name = const_str(col_arg.args[0]) if col_arg.args else "column"
                            unsafe_add_not_null.append(f"{rel}:{node.lineno} ({table_arg}.{col_name})")

            elif fname in {"op.drop_column", "op.drop_table"}:
                has_ddl_requiring_lock = True
                target = const_str(node.args[0]) if node.args else ""
                extra = f".{const_str(node.args[1])}" if fname == "op.drop_column" and len(node.args) >= 2 else ""
                destructive_ops.append(f"{rel}:{node.lineno} ({fname} {target}{extra})")

            elif fname == "op.alter_column":
                has_ddl_requiring_lock = True
                type_kw = get_kwarg(node, "type_")
                nullable_kw = const_bool(get_kwarg(node, "nullable"))
                if type_kw is not None:
                    target = const_str(node.args[0]) if node.args else ""
                    col = const_str(node.args[1]) if len(node.args) >= 2 else ""
                    destructive_ops.append(f"{rel}:{node.lineno} (op.alter_column type_ change on {target}.{col})")
                elif nullable_kw is False:
                    target = const_str(node.args[0]) if node.args else ""
                    col = const_str(node.args[1]) if len(node.args) >= 2 else ""
                    unsafe_add_not_null.append(f"{rel}:{node.lineno} (alter_column nullable=False on {target}.{col})")

            elif fname == "op.execute" and node.args:
                raw_sql = const_str(node.args[0])
                if raw_sql is None and isinstance(node.args[0], ast.Call) and dotted_name(node.args[0].func).endswith("text") and node.args[0].args:
                    raw_sql = const_str(node.args[0].args[0])
                if raw_sql:
                    _scan_sql_text(
                        raw_sql,
                        rel,
                        node.lineno,
                        non_concurrent_index,
                        unsafe_add_not_null,
                        destructive_ops,
                    )

        if has_ddl_requiring_lock and not (has_lock_timeout and has_stmt_timeout) and not is_line_allowed(lines, upgrade_fn.lineno):
            missing = []
            if not has_lock_timeout:
                missing.append("lock_timeout")
            if not has_stmt_timeout:
                missing.append("statement_timeout")
            missing_timeouts.append(f"{rel}:{upgrade_fn.lineno} (missing {', '.join(missing)})")

    for sf in sql_files:
        lines = read_lines(sf)
        raw = "\n".join(lines)
        rel = rel_posix(sf, root)
        cleaned = _strip_sql_comments(raw)
        has_ddl = bool(re.search(r"\b(ALTER\s+TABLE|CREATE\s+(?:UNIQUE\s+)?INDEX|DROP\s+TABLE|DROP\s+INDEX)\b", cleaned, re.IGNORECASE))
        _scan_sql_text(cleaned, rel, 1, non_concurrent_index, unsafe_add_not_null, destructive_ops, per_line=True)
        if has_ddl:
            low = cleaned.lower()
            missing = []
            if "lock_timeout" not in low:
                missing.append("lock_timeout")
            if "statement_timeout" not in low:
                missing.append("statement_timeout")
            if missing:
                missing_timeouts.append(f"{rel}:1 (missing {', '.join(missing)})")

    findings: list[Finding] = []

    if not mig_files and not sql_files:
        findings.append(
            Finding(
                id="no-migrations-found",
                section="Migrations & Zero-Downtime",
                level="manual",
                title="No Alembic or SQL migration files found",
                detail="No files were found under `alembic/versions/` or `*.sql`. Confirm how schema changes are deployed.",
                fix="Initialize Alembic (`alembic init -t async alembic`) and manage all PostgreSQL schema changes via versioned migrations.",
            )
        )
    else:
        if non_concurrent_index:
            findings.append(
                Finding(
                    id="migration-non-concurrent-index",
                    section="Migrations & Zero-Downtime",
                    level="blocking",
                    title="Index creation/drop without CONCURRENTLY",
                    detail=f"Standard PostgreSQL index creation acquires a SHARE lock blocking all writes on the table: {', '.join(non_concurrent_index)}.",
                    fix="Use `postgresql_concurrently=True` inside `with op.get_context().autocommit_block():` (or `CREATE INDEX CONCURRENTLY` in SQL).",
                    locations=non_concurrent_index,
                )
            )
        else:
            findings.append(
                Finding(
                    id="migration-concurrent-index-ok",
                    section="Migrations & Zero-Downtime",
                    level="ok",
                    title="Index migrations use CONCURRENTLY safely",
                    detail="No blocking index creation/drop on existing tables was found.",
                    fix="",
                )
            )

        if concurrent_missing_autocommit:
            findings.append(
                Finding(
                    id="migration-concurrent-no-autocommit",
                    section="Migrations & Zero-Downtime",
                    level="warning",
                    title="postgresql_concurrently=True without autocommit_block()",
                    detail=f"PostgreSQL rejects `CREATE INDEX CONCURRENTLY` inside a transaction block: {', '.join(concurrent_missing_autocommit)}.",
                    fix="Wrap the call in `with op.get_context().autocommit_block():`.",
                    locations=concurrent_missing_autocommit,
                )
            )

        if unsafe_add_not_null:
            findings.append(
                Finding(
                    id="migration-unsafe-not-null",
                    section="Migrations & Zero-Downtime",
                    level="blocking",
                    title="NOT NULL column change without safe server_default / expand-contract",
                    detail=f"Adding `nullable=False` without `server_default` fails on non-empty tables; altering `nullable=False` directly takes an `ACCESS EXCLUSIVE` full-table scan lock: {', '.join(unsafe_add_not_null)}.",
                    fix="Use expand-and-contract: add nullable or with constant `server_default`, backfill in batches, add `CHECK (col IS NOT NULL) NOT VALID`, then `VALIDATE CONSTRAINT`.",
                    locations=unsafe_add_not_null,
                )
            )

        if destructive_ops:
            findings.append(
                Finding(
                    id="migration-destructive-op",
                    section="Migrations & Zero-Downtime",
                    level="blocking",
                    title="Destructive or table-rewriting migration operation",
                    detail=f"`drop_column`, `drop_table`, or `alter_column(type_=...)` can cause data loss, break running old app pods during rolling deploy, or lock the table during rewrite: {', '.join(destructive_ops)}.",
                    fix="Use expand-and-contract across two deploys: stop reading/writing the old column first, then drop in a follow-up release; for type changes, add a new column, dual-write, backfill, and swap.",
                    locations=destructive_ops,
                )
            )

        if missing_timeouts:
            findings.append(
                Finding(
                    id="migration-missing-timeouts",
                    section="Migrations & Zero-Downtime",
                    level="blocking",
                    title="Migration missing lock_timeout / statement_timeout",
                    detail=f"Without `lock_timeout`, a DDL statement waiting for a lock queues behind long queries and blocks all subsequent traffic (lock queue amplification): {', '.join(missing_timeouts)}.",
                    fix="Set `op.execute(\"SET lock_timeout = '5s'\")` and `op.execute(\"SET statement_timeout = '30s'\")` (in each migration or `alembic/env.py`).",
                    locations=missing_timeouts,
                )
            )

        if empty_downgrades:
            findings.append(
                Finding(
                    id="migration-empty-downgrade",
                    section="Migrations & Zero-Downtime",
                    level="blocking",
                    title="Empty or non-reversible downgrade()",
                    detail=f"Migration cannot be rolled back cleanly during a failed release: {', '.join(empty_downgrades)}.",
                    fix="Implement the inverse DDL operations in `downgrade()` and test `alembic upgrade head && alembic downgrade -1` in CI.",
                    locations=empty_downgrades,
                )
            )

    for f in ast_audit_project(root):
        if f.id == "unindexed-foreign-key":
            findings.append(f)

    return findings


def _scan_sql_text(
    sql: str,
    rel: str,
    base_line: int,
    non_concurrent_index: list[str],
    unsafe_add_not_null: list[str],
    destructive_ops: list[str],
    *,
    per_line: bool = False,
) -> None:
    def line_of(offset: int) -> int:
        return base_line + sql[:offset].count("\n") if per_line else base_line

    for m in re.finditer(r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\b(?![^\n;]*\bCONCURRENTLY\b)", sql, re.IGNORECASE):
        non_concurrent_index.append(f"{rel}:{line_of(m.start())} (SQL CREATE INDEX)")
    for m in re.finditer(r"\bALTER\s+TABLE\s+\S+\s+ADD\s+(?:COLUMN\s+)?\S+[^;]*\bNOT\s+NULL\b(?![^;]*\bDEFAULT\b)", sql, re.IGNORECASE):
        unsafe_add_not_null.append(f"{rel}:{line_of(m.start())} (SQL ADD COLUMN NOT NULL)")
    for m in re.finditer(r"\b(?:DROP\s+TABLE|ALTER\s+TABLE\s+\S+\s+DROP\s+(?:COLUMN\s+)?\S+|ALTER\s+TABLE\s+\S+\s+ALTER\s+(?:COLUMN\s+)?\S+\s+(?:SET\s+DATA\s+)?TYPE)\b", sql, re.IGNORECASE):
        destructive_ops.append(f"{rel}:{line_of(m.start())} (SQL {m.group(0).strip()[:40]})")


def render_markdown(project: Path, findings: list[Finding]) -> str:
    blocking = [f for f in findings if f.level == "blocking"]
    warnings = [f for f in findings if f.level == "warning"]
    manual = [f for f in findings if f.level == "manual"]
    ok = [f for f in findings if f.level == "ok"]

    if blocking:
        verdict = "❌ NOT READY"
    elif warnings:
        verdict = "⚠️ ALMOST READY"
    else:
        verdict = "✅ READY"

    lines = [
        "# Migration Readiness Report",
        "",
        f"- **Project:** `{project.name}`",
        f"- **Verdict:** **{verdict}**",
        f"- **Counts:** ❌ {len(blocking)} blocking · ⚠️ {len(warnings)} warning · 📝 {len(manual)} manual · ✅ {len(ok)} ok",
        "",
    ]

    def _section(heading: str, icon: str, items: list[Finding]) -> None:
        if not items:
            return
        lines.append(f"## {icon} {heading}")
        lines.append("")
        for item in items:
            lines.append(f"### {item.title}")
            lines.append(f"- **Details:** {item.detail}")
            if item.fix:
                lines.append(f"- **Fix:** {item.fix}")
            lines.append("")

    _section("Blocking (lock or data-loss risk)", "❌", blocking)
    _section("Warnings", "⚠️", warnings)
    _section("Manual checks", "📝", manual)
    _section("Passed", "✅", ok)
    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Zero-downtime Alembic & PostgreSQL migration audit")
    parser.add_argument("project", type=Path, help="Path to backend project")
    parser.add_argument("--out", type=Path, default=None, help="Output directory for MIGRATION_REPORT.md and migration_findings.json")
    parser.add_argument("--no-fail", action="store_true", help="Exit 0 even when blocking findings exist")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print findings JSON to stdout")
    args = parser.parse_args(argv)

    if not args.project.exists():
        print(f"Error: project path does not exist: {args.project}", file=sys.stderr)
        return 2

    findings = audit_migrations(args.project)
    blocking = sum(1 for f in findings if f.level == "blocking")
    warnings = sum(1 for f in findings if f.level == "warning")
    verdict = "NOT READY" if blocking else ("ALMOST READY" if warnings else "READY")

    if args.out is not None:
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "MIGRATION_REPORT.md").write_text(render_markdown(args.project.resolve(), findings), encoding="utf-8")
        payload = {
            "project": args.project.resolve().name,
            "verdict": verdict,
            "counts": {
                "blocking": blocking,
                "warning": warnings,
                "manual": sum(1 for f in findings if f.level == "manual"),
                "ok": sum(1 for f in findings if f.level == "ok"),
            },
            "items": [f.to_dict() for f in findings],
        }
        (args.out / "migration_findings.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")

    if args.as_json:
        print(json.dumps([f.to_dict() for f in findings], indent=2))
    else:
        print(render_markdown(args.project.resolve(), findings))

    if blocking and not args.no_fail:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
