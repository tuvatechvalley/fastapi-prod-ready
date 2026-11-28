#!/usr/bin/env python3
"""Zero-dependency Alembic & PostgreSQL zero-downtime migration auditor."""

from __future__ import annotations

import argparse
import ast
import json
import os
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
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=lambda _: None):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and d not in {"test", "tests"})
        cur = Path(dirpath)
        for name in sorted(filenames):
            if name.endswith(".sql"):
                p = cur / name
                try:
                    if p.is_file():
                        sql_files.append(p)
                except OSError:
                    continue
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


def _updated_tables(node: ast.AST) -> set[str]:
    """Tables an UPDATE statement writes to, lower-cased.

    Handles plain strings, `sa.text("...")`, and f-strings whose table is a
    variable (`f"UPDATE {table} SET ..."` -> "{table}").
    """
    found: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.JoinedStr):
            parts = sub.values
            for i, part in enumerate(parts[:-1]):
                nxt = parts[i + 1]
                if (
                    isinstance(part, ast.Constant)
                    and isinstance(part.value, str)
                    and re.search(r"\bUPDATE\s+(?:ONLY\s+)?$", part.value, re.IGNORECASE)
                    and isinstance(nxt, ast.FormattedValue)
                    and isinstance(nxt.value, ast.Name)
                ):
                    found.add("{" + nxt.value.id.lower() + "}")
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            for m in re.finditer(r'\bUPDATE\s+(?:ONLY\s+)?"?([A-Za-z_][\w.]*)', sub.value, re.IGNORECASE):
                found.add(m.group(1).split(".")[-1].lower())
    return found


def _string_length(type_node: ast.AST | None) -> int | None:
    """N for `sa.String(N)` / `String(length=N)`; 0 for unbounded `Text` / `String()`."""
    if not isinstance(type_node, ast.Call):
        return None
    name = dotted_name(type_node.func).split(".")[-1]
    if name == "Text":
        return 0
    if name not in {"String", "VARCHAR", "Unicode"}:
        return None
    arg = type_node.args[0] if type_node.args else get_kwarg(type_node, "length")
    if arg is None:
        return 0
    return arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, int) else None


def _is_varchar_widening(type_kw: ast.AST | None, existing: ast.AST | None) -> bool:
    """PostgreSQL widens varchar(n) -> varchar(m > n) / text without rewriting the table."""
    new_len, old_len = _string_length(type_kw), _string_length(existing)
    if new_len is None or old_len is None or old_len == 0:
        return False
    return new_len == 0 or new_len >= old_len


class UnknownRevisionError(ValueError):
    """`--migrations-since` names a revision that no migration file declares."""


def _revision_ids(path: Path) -> tuple[str | None, tuple[str, ...]]:
    """(revision, down_revisions) declared at module level of an Alembic file."""
    try:
        tree = ast.parse("\n".join(read_lines(path)))
    except SyntaxError:
        return None, ()
    rev: str | None = None
    downs: tuple[str, ...] = ()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            target, value = stmt.target, stmt.value
        else:
            continue
        if not isinstance(target, ast.Name):
            continue
        if target.id == "revision":
            rev = const_str(value)
        elif target.id == "down_revision":
            items = value.elts if isinstance(value, (ast.Tuple, ast.List)) else [value]
            downs = tuple(s for s in (const_str(i) for i in items) if s)
    return rev, downs


def migrations_after(mig_files: list[Path], since: str) -> list[Path]:
    """Migration files that come after revision `since` (exclusive).

    Already-applied migrations cannot be changed any more, so re-reporting
    them on every audit is noise. A unique prefix of the revision id works
    too. Files that declare no revision are kept.
    """
    info = {p: _revision_ids(p) for p in mig_files}
    # A revision whose file was squashed or deleted is still known as a parent.
    revisions = {rev for rev, _ in info.values() if rev} | {d for _, downs in info.values() for d in downs}
    if since not in revisions:
        matches = [r for r in revisions if r.startswith(since)]
        if len(matches) != 1:
            raise UnknownRevisionError(
                f"--migrations-since {since!r} matches {len(matches)} revisions; give the full revision id"
            )
        since = matches[0]
    children: dict[str, list[str]] = {}
    for rev, downs in info.values():
        for down in downs:
            if rev:
                children.setdefault(down, []).append(rev)
    newer: set[str] = set()
    queue = [since]
    while queue:
        for child in children.get(queue.pop(), []):
            if child not in newer:
                newer.add(child)
                queue.append(child)
    return [p for p in mig_files if info[p][0] is None or info[p][0] in newer]


def audit_migrations(root: Path, *, since: str | None = None) -> list[Finding]:
    root = root.resolve()
    mig_files, env_py = _find_migration_py_files(root)
    sql_files = _find_sql_files(root)
    if since:
        # Plain .sql files carry no revision order, so they are skipped too.
        mig_files = migrations_after(mig_files, since)
        sql_files = []

    env_has_lock, env_has_stmt = _env_sets_timeouts(env_py)

    non_concurrent_index: list[str] = []
    concurrent_missing_autocommit: list[str] = []
    unsafe_add_not_null: list[str] = []
    destructive_ops: list[str] = []
    table_rewrites: list[str] = []
    backfilled_not_null: list[str] = []
    missing_timeouts: list[str] = []
    empty_downgrades: list[str] = []
    null_drop_constraints: list[str] = []
    blocking_fks: list[str] = []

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

        if downgrade_fn is not None:
            for dnode in ast.walk(downgrade_fn):
                if isinstance(dnode, ast.Call) and dotted_name(dnode.func) == "op.drop_constraint" and not is_line_allowed(lines, dnode.lineno):
                    cname_arg = dnode.args[0] if dnode.args else get_kwarg(dnode, "constraint_name")
                    if isinstance(cname_arg, ast.Constant) and cname_arg.value is None:
                        null_drop_constraints.append(f"{rel}:{dnode.lineno} (downgrade op.drop_constraint(None, ...))")

        if upgrade_fn is None:
            continue

        created_tables: set[str] = set()
        has_any_ddl = False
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

        # (line, tables) of UPDATE statements; a table given by a variable
        # (`f"UPDATE {table} ..."` in a loop) is recorded as "{table}".
        backfills: list[tuple[int, set[str]]] = []
        for node in ast.walk(upgrade_fn):
            if not isinstance(node, ast.Call):
                continue
            fname = dotted_name(node.func)
            if fname.endswith("execute") and node.args:
                tables = _updated_tables(node.args[0])
                if tables:
                    backfills.append((node.lineno, tables))
            if fname in {
                "op.create_table",
                "op.drop_table",
                "op.add_column",
                "op.drop_column",
                "op.alter_column",
                "op.create_index",
                "op.drop_index",
                "op.create_foreign_key",
                "op.drop_constraint",
                "op.rename_table",
            }:
                has_any_ddl = True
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
                table_node = node.args[0] if node.args else get_kwarg(node, "table_name")
                target = const_str(table_node) if table_node is not None else ""
                if not target and isinstance(table_node, ast.Name):
                    target = "{" + table_node.id + "}"
                col = const_str(node.args[1]) if len(node.args) >= 2 else ""
                if type_kw is not None:
                    if not _is_varchar_widening(type_kw, get_kwarg(node, "existing_type")):
                        table_rewrites.append(f"{rel}:{node.lineno} (op.alter_column type_ change on {target}.{col})")
                elif nullable_kw is False:
                    if target and any(line < node.lineno and target.lower() in tables for line, tables in backfills):
                        # Backfilled earlier in the same migration: it will not fail,
                        # it only scans the table under an ACCESS EXCLUSIVE lock.
                        backfilled_not_null.append(f"{rel}:{node.lineno} (alter_column nullable=False on {target}.{col})")
                    else:
                        unsafe_add_not_null.append(f"{rel}:{node.lineno} (alter_column nullable=False on {target}.{col})")

            elif fname == "op.drop_constraint":
                has_ddl_requiring_lock = True
                cname_arg = node.args[0] if node.args else get_kwarg(node, "constraint_name")
                if isinstance(cname_arg, ast.Constant) and cname_arg.value is None:
                    null_drop_constraints.append(f"{rel}:{node.lineno} (upgrade op.drop_constraint(None, ...))")

            elif fname == "op.create_foreign_key":
                src_tbl = const_str(node.args[1]) if len(node.args) >= 2 else const_str(get_kwarg(node, "source_table"))
                if not (src_tbl and src_tbl in created_tables):
                    has_ddl_requiring_lock = True
                    blocking_fks.append(f"{rel}:{node.lineno} (op.create_foreign_key on {src_tbl or 'table'})")

            elif fname == "op.execute" and node.args:
                raw_sql = const_str(node.args[0])
                if raw_sql is None and isinstance(node.args[0], ast.Call) and dotted_name(node.args[0].func).endswith("text") and node.args[0].args:
                    raw_sql = const_str(node.args[0].args[0])
                if raw_sql:
                    if re.search(r"\b(?:CREATE|ALTER|DROP)\s+(?:TABLE|INDEX|CONSTRAINT|TYPE|UNIQUE)\b", raw_sql, re.IGNORECASE):
                        has_any_ddl = True
                    _scan_sql_text(
                        raw_sql,
                        rel,
                        node.lineno,
                        non_concurrent_index,
                        unsafe_add_not_null,
                        destructive_ops,
                        table_rewrites,
                    )

        if downgrade_fn is not None and has_any_ddl and not is_line_allowed(lines, downgrade_fn.lineno):
            if _is_empty_body(downgrade_fn.body):
                empty_downgrades.append(f"{rel}:{downgrade_fn.lineno}")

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
        _scan_sql_text(cleaned, rel, 1, non_concurrent_index, unsafe_add_not_null, destructive_ops, table_rewrites, per_line=True)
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

    if since and not mig_files:
        findings.append(
            Finding(
                id="no-new-migrations",
                section="Migrations & Zero-Downtime",
                level="ok",
                title="No migrations newer than the given revision",
                detail=f"Only migrations after `{since}` were audited (`--migrations-since`), and there are none.",
                fix="",
            )
        )
    elif not mig_files and not sql_files:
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
                    level="warning",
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
                    detail=f"`drop_column` / `drop_table` delete data and crash old app instances that still read the column during a rolling deploy. Only matters for migrations not yet applied in production: {', '.join(destructive_ops)}.",
                    fix="Use expand-and-contract across two deploys: stop reading/writing the old column first, then drop in a follow-up release, after a backup.",
                    locations=destructive_ops,
                )
            )

        if table_rewrites:
            findings.append(
                Finding(
                    id="migration-table-rewrite",
                    section="Migrations & Zero-Downtime",
                    level="warning",
                    title="Column type change rewrites the table",
                    detail=f"Changing a column type rewrites the table under an `ACCESS EXCLUSIVE` lock; fine for small tables, an outage for large ones. Widening `varchar(n)` is not reported (no rewrite): {', '.join(table_rewrites)}.",
                    fix="For large tables add a new column, dual-write, backfill in batches, and swap; otherwise run it in a low-traffic window with `lock_timeout` set.",
                    locations=table_rewrites,
                )
            )

        if backfilled_not_null:
            findings.append(
                Finding(
                    id="migration-not-null-scan",
                    section="Migrations & Zero-Downtime",
                    level="warning",
                    title="SET NOT NULL scans the table under an exclusive lock",
                    detail=f"The column is backfilled earlier in the same migration, so this will not fail, but `SET NOT NULL` scans every row while holding `ACCESS EXCLUSIVE`: {', '.join(backfilled_not_null)}.",
                    fix="On large tables add `CHECK (col IS NOT NULL) NOT VALID`, `VALIDATE CONSTRAINT`, then `SET NOT NULL` (PostgreSQL 12+ skips the scan).",
                    locations=backfilled_not_null,
                )
            )

        if missing_timeouts:
            findings.append(
                Finding(
                    id="migration-missing-timeouts",
                    section="Migrations & Zero-Downtime",
                    level="warning",
                    title="Migration missing lock_timeout / statement_timeout",
                    detail=f"Without `lock_timeout`, a DDL statement waiting for a lock queues behind long queries and blocks all subsequent traffic (lock queue amplification): {', '.join(missing_timeouts)}.",
                    fix="Set `op.execute(\"SET lock_timeout = '5s'\")` and `op.execute(\"SET statement_timeout = '30s'\")` (in each migration or `alembic/env.py`).",
                    locations=missing_timeouts,
                )
            )

        # In upgrade() it breaks the deploy; in downgrade() only a rollback,
        # which is graded like an empty downgrade() (warning).
        null_drop_upgrade = [x for x in null_drop_constraints if "(downgrade " not in x]
        null_drop_downgrade = [x for x in null_drop_constraints if "(downgrade " in x]
        for level, suffix, items, when in (
            ("blocking", "", null_drop_upgrade, "the deploy fails"),
            ("warning", "-downgrade", null_drop_downgrade, "a rollback fails"),
        ):
            if items:
                findings.append(
                    Finding(
                        id=f"migration-null-drop-constraint{suffix}",
                        section="Migrations & Zero-Downtime",
                        level=level,
                        title="Alembic op.drop_constraint(None, ...) fails on PostgreSQL",
                        detail=f"Autogenerated `op.drop_constraint(None, ...)` crashes on PostgreSQL because constraint names are mandatory, so {when}: {', '.join(items)}.",
                        fix="Set an explicit naming convention on SQLAlchemy `MetaData(naming_convention=...)` and pass the real constraint name.",
                        locations=items,
                    )
                )

        if blocking_fks:
            findings.append(
                Finding(
                    id="migration-blocking-fk",
                    section="Migrations & Zero-Downtime",
                    level="warning",
                    title="op.create_foreign_key() locks both tables on PostgreSQL",
                    detail=f"Adding a validated Foreign Key to an existing table acquires `SHARE ROW EXCLUSIVE` locks on both parent and child tables while scanning: {', '.join(blocking_fks)}.",
                    fix="Add the Foreign Key with `NOT VALID` first, then run `ALTER TABLE ... VALIDATE CONSTRAINT ...` in a separate step.",
                    locations=blocking_fks,
                )
            )

        if empty_downgrades:
            findings.append(
                Finding(
                    id="migration-empty-downgrade",
                    section="Migrations & Zero-Downtime",
                    level="warning",
                    title="Empty or non-reversible downgrade()",
                    detail=f"DDL migration cannot be rolled back cleanly during a failed release: {', '.join(empty_downgrades)}.",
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
    table_rewrites: list[str],
    *,
    per_line: bool = False,
) -> None:
    def line_of(offset: int) -> int:
        return base_line + sql[:offset].count("\n") if per_line else base_line

    for m in re.finditer(r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\b(?![^\n;]*\bCONCURRENTLY\b)", sql, re.IGNORECASE):
        non_concurrent_index.append(f"{rel}:{line_of(m.start())} (SQL CREATE INDEX)")
    for m in re.finditer(r"\bALTER\s+TABLE\s+\S+\s+ADD\s+(?:COLUMN\s+)?\S+[^;]*\bNOT\s+NULL\b(?![^;]*\bDEFAULT\b)", sql, re.IGNORECASE):
        unsafe_add_not_null.append(f"{rel}:{line_of(m.start())} (SQL ADD COLUMN NOT NULL)")
    # DROP DEFAULT / DROP NOT NULL / DROP CONSTRAINT / DROP INDEX are not data loss.
    drop_re = r"\b(?:DROP\s+TABLE|ALTER\s+TABLE\s+\S+\s+DROP\s+(?!DEFAULT\b|NOT\s+NULL\b|CONSTRAINT\b|INDEX\b)(?:COLUMN\s+)?\S+)"
    for m in re.finditer(drop_re, sql, re.IGNORECASE):
        destructive_ops.append(f"{rel}:{line_of(m.start())} (SQL {m.group(0).strip()[:40]})")
    rewrite_re = r"\bALTER\s+TABLE\s+\S+\s+ALTER\s+(?:COLUMN\s+)?\S+\s+(?:SET\s+DATA\s+)?TYPE\b"
    for m in re.finditer(rewrite_re, sql, re.IGNORECASE):
        table_rewrites.append(f"{rel}:{line_of(m.start())} (SQL {m.group(0).strip()[:40]})")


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
    parser.add_argument(
        "--since",
        "--migrations-since",
        dest="since",
        default=None,
        help="Only audit Alembic migrations after this revision (e.g. the one live in production); skips .sql files",
    )
    args = parser.parse_args(argv)

    if not args.project.exists():
        print(f"Error: project path does not exist: {args.project}", file=sys.stderr)
        return 2

    try:
        findings = audit_migrations(args.project, since=args.since)
    except UnknownRevisionError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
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
    # Windows consoles default to a legacy code page (cp1252 / cp1254) that
    # cannot print the report icons; write UTF-8 instead of crashing.
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
