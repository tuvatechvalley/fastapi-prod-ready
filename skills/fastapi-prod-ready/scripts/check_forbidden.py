#!/usr/bin/env python3
"""Zero-dependency forbidden pattern and secret scanner for FastAPI backends."""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from ast_audit import (
    Finding,
    SKIP_DIRS,
    const_bool,
    const_str,
    dotted_name,
    get_kwarg,
    is_cli_or_seed_file,
    is_line_allowed,
    iter_python_files,
    read_lines,
    rel_posix,
)

SENSITIVE_VAR_RE = re.compile(
    r"(?:password|passwd|pwd|secret|api_key|apikey|access_token|refresh_token|jwt_secret|private_key|auth_token)",
    re.IGNORECASE,
)

SENSITIVE_LOG_RE = re.compile(
    r"\b(?:password|passwd|secret|token|authorization|api_key|credit_card|card_number|cvv|ssn|tc_no|refresh_token|access_token|bearer)\b",
    re.IGNORECASE,
)

HARDCODED_SECRET_PATTERNS = [
    ("OpenAI / Stripe-style key", re.compile(r"\b(?:sk_live_|sk_test_|pk_live_|rk_live_|ghp_|gho_|github_pat_|AIza)[A-Za-z0-9_\-]{12,}")),
    ("AWS Access Key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Private key PEM block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("Hardcoded DB password in URL", re.compile(r"(?:postgres(?:ql)?(?:\+\w+)?|mysql(?:\+\w+)?|redis)://[^:/\s]+:[^@\s${}<>]{4,}@(?!localhost\b|127\.0\.0\.1\b|db\b|postgres\b)")),
]

PLACEHOLDER_SECRETS = {
    "",
    "changeme",
    "change-me",
    "placeholder",
    "example",
    "your-secret-here",
    "replace-me",
    "dummy",
    "test",
    "dev",
}


# Defaults that announce themselves as "replace me" (`dev-secret-degistir`,
# `change-me-in-production`). They are not leaked keys; the risk is that
# production starts with them when the environment variable is missing.
PLACEHOLDER_SECRET_HINT_RE = re.compile(
    r"change|chang[e-]?me|degistir|değiştir|replace|placeholder|example|dummy|insecure|"
    r"not[-_ ]?secret|your[-_ ]|todo|xxx|^dev\b|[-_]dev\b|\bdev[-_]|\blocal[-_]",
    re.IGNORECASE,
)


def _collect_secret_guards(py_files: list[Path]) -> set[str]:
    """String literals the project compares secrets against at startup.

    `if secret == "change-me-in-production"` or `deger.startswith("degistir-beni")`
    means the app refuses to run with the placeholder, so the default is safe.
    """
    guards: set[str] = set()
    for path in py_files:
        try:
            tree = ast.parse("\n".join(read_lines(path)))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            candidates: list[ast.AST] = []
            if isinstance(node, ast.Compare):
                candidates = [node.left, *node.comparators]
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "startswith":
                candidates = list(node.args)
            for cand in candidates:
                items = cand.elts if isinstance(cand, (ast.Tuple, ast.List, ast.Set)) else [cand]
                for item in items:
                    text = const_str(item)
                    if text and len(text) >= 6:
                        guards.add(text)
    return guards


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _git_state(root: Path, path: Path) -> str:
    """'tracked', 'ignored', 'untracked' or 'no-git'.

    Asks git itself, so it also works when the audited folder is a
    sub-directory of the repository (a `backend/` next to `mobile/`).
    """
    inside = _git(root, "rev-parse", "--is-inside-work-tree")
    if inside is None or inside.returncode != 0 or inside.stdout.strip() != "true":
        return "no-git"
    rel = path.relative_to(root).as_posix()
    tracked = _git(root, "ls-files", "--error-unmatch", "--", rel)
    if tracked is not None and tracked.returncode == 0:
        return "tracked"
    ignored = _git(root, "check-ignore", "-q", "--", rel)
    if ignored is not None and ignored.returncode == 0:
        return "ignored"
    return "untracked"


def _is_main_guard(node: ast.If) -> bool:
    if isinstance(node.test, ast.Compare) and len(node.test.comparators) == 1:
        left = node.test.left
        right = node.test.comparators[0]
        if isinstance(left, ast.Name) and left.id == "__name__" and const_str(right) == "__main__":
            return True
    return False


def _collect_main_guard_lines(tree: ast.AST) -> set[int]:
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and _is_main_guard(node):
            for sub in ast.walk(node):
                if hasattr(sub, "lineno"):
                    lines.add(sub.lineno)
    return lines


def _call_logs_sensitive_data(call: ast.Call) -> bool:
    for arg in list(call.args) + [kw.value for kw in call.keywords]:
        for sub in ast.walk(arg):
            if isinstance(sub, ast.Name) and SENSITIVE_LOG_RE.search(sub.id):
                return True
            if isinstance(sub, ast.Attribute) and SENSITIVE_LOG_RE.search(sub.attr):
                return True
            if isinstance(sub, ast.FormattedValue):
                if isinstance(sub.value, ast.Name) and SENSITIVE_LOG_RE.search(sub.value.id):
                    return True
                if isinstance(sub.value, ast.Attribute) and SENSITIVE_LOG_RE.search(sub.value.attr):
                    return True
            if isinstance(sub, ast.Subscript) and isinstance(sub.slice, ast.Constant) and isinstance(sub.slice.value, str):
                if SENSITIVE_LOG_RE.search(sub.slice.value):
                    return True
    return False


def _jwt_module_aliases(tree: ast.AST) -> set[str]:
    """Local names of the PyJWT / python-jose `jwt` module (`import jwt as pyjwt`,
    `from jose import jwt as jose_jwt`)."""
    names = {"jwt"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in {"jwt", "jose.jwt"} and alias.asname:
                    names.add(alias.asname)
        elif isinstance(node, ast.ImportFrom) and node.module == "jose":
            for alias in node.names:
                if alias.name == "jwt":
                    names.add(alias.asname or "jwt")
    return names


def _jwt_decode_problem(node: ast.Call, fname: str, jwt_names: set[str] | None = None) -> str | None:
    """Why a PyJWT / python-jose `jwt.decode(...)` call accepts forged tokens, or None."""
    receiver, _, attr = fname.rpartition(".")
    if attr != "decode" or not (receiver in (jwt_names or {"jwt"}) or receiver.endswith(".jwt")):
        return None
    if const_bool(get_kwarg(node, "verify")) is False:
        return "verify=False"
    options = get_kwarg(node, "options")
    if isinstance(options, ast.Dict):
        for key, value in zip(options.keys, options.values):
            if const_str(key) == "verify_signature" and const_bool(value) is False:
                return "verify_signature=False"
    algorithms = get_kwarg(node, "algorithms")
    if algorithms is None and len(node.args) >= 3:
        algorithms = node.args[2]  # decode(token, key, algorithms) in PyJWT and python-jose
    if algorithms is None:
        return "no algorithms= list"
    items = algorithms.elts if isinstance(algorithms, (ast.List, ast.Tuple, ast.Set)) else [algorithms]
    if any((const_str(i) or "").lower() == "none" for i in items):
        return "algorithm 'none' allowed"
    return None


def scan_forbidden(root: Path) -> tuple[list[Finding], int, int]:
    root = root.resolve()

    env_files: list[str] = []
    unignored_env_files: list[str] = []
    hardcoded_secrets: list[str] = []
    placeholder_secrets: list[str] = []
    tls_disabled: list[str] = []
    jwt_unverified: list[str] = []
    sql_injection: list[str] = []
    raw_prints: list[str] = []
    sensitive_logs: list[str] = []
    empty_excepts: list[str] = []

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=lambda _: None):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        cur_dir = Path(dirpath)
        for name in sorted(filenames):
            is_env = (name == ".env" or (name.startswith(".env.") and not name.endswith((".example", ".sample", ".template"))))
            is_priv_key = name.endswith((".pem", ".key", ".p12"))
            if not (is_env or is_priv_key):
                continue
            path = cur_dir / name
            try:
                if not path.is_file():
                    continue
            except OSError:
                continue
            state = _git_state(root, path)
            if state == "tracked":
                env_files.append(rel_posix(path, root))
            elif state in ("untracked", "no-git"):
                unignored_env_files.append(f"{rel_posix(path, root)} ({state})")

    py_files = iter_python_files(root)
    secret_guards = _collect_secret_guards(py_files)
    for path in py_files:
        lines = read_lines(path)
        src = "\n".join(lines)
        rel = rel_posix(path, root)
        try:
            tree = ast.parse(src, filename=str(path))
        except SyntaxError:
            continue

        main_guard_lines = _collect_main_guard_lines(tree)
        jwt_names = _jwt_module_aliases(tree)
        is_cli = is_cli_or_seed_file(rel, tree)

        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                assign_targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                val_node = node.value
                # Unwrap Pydantic Field("secret") or Field(default="secret")
                if isinstance(val_node, ast.Call) and dotted_name(val_node.func).split(".")[-1] == "Field":
                    if val_node.args and isinstance(val_node.args[0], ast.Constant):
                        val_node = val_node.args[0]
                    elif get_kwarg(val_node, "default") is not None:
                        val_node = get_kwarg(val_node, "default")
                if isinstance(val_node, ast.Constant) and isinstance(val_node.value, str) and not is_line_allowed(lines, node.lineno):
                    val = val_node.value.strip()
                    matched_pat = False
                    for label, pat in HARDCODED_SECRET_PATTERNS:
                        if pat.search(val):
                            hardcoded_secrets.append(f"{rel}:{node.lineno} ({label})")
                            matched_pat = True
                            break
                    if not matched_pat and len(val) >= 8 and val.lower() not in PLACEHOLDER_SECRETS:
                        for t in assign_targets:
                            tname = dotted_name(t)
                            if tname and SENSITIVE_VAR_RE.search(tname) and not val.startswith(("${", "env:", "os.")):
                                if PLACEHOLDER_SECRET_HINT_RE.search(val):
                                    if not any(val == g or val.startswith(g) for g in secret_guards):
                                        placeholder_secrets.append(f"{rel}:{node.lineno} ({tname})")
                                else:
                                    hardcoded_secrets.append(f"{rel}:{node.lineno} (hardcoded {tname})")
                                break

            elif isinstance(node, ast.Call) and not is_line_allowed(lines, node.lineno):
                fname = dotted_name(node.func)
                base = fname.split(".")[-1]

                for arg in list(node.args) + [kw.value for kw in node.keywords]:
                    sval = const_str(arg)
                    if sval:
                        for label, pat in HARDCODED_SECRET_PATTERNS:
                            if pat.search(sval):
                                hardcoded_secrets.append(f"{rel}:{node.lineno} ({label})")
                                break

                if fname == "print" and not is_cli and node.lineno not in main_guard_lines:
                    raw_prints.append(f"{rel}:{node.lineno}")

                jwt_problem = _jwt_decode_problem(node, fname, jwt_names)
                if jwt_problem:
                    jwt_unverified.append(f"{rel}:{node.lineno} ({fname}: {jwt_problem})")
                elif const_bool(get_kwarg(node, "verify")) is False:
                    tls_disabled.append(f"{rel}:{node.lineno} ({fname})")

                if base in {"text", "execute", "exec_driver_sql"} and node.args:
                    arg0 = node.args[0]
                    is_dynamic_sql = (
                        isinstance(arg0, ast.JoinedStr)
                        or (isinstance(arg0, ast.BinOp) and isinstance(arg0.op, (ast.Mod, ast.Add)))
                        or (isinstance(arg0, ast.Call) and isinstance(arg0.func, ast.Attribute) and arg0.func.attr == "format")
                    )
                    if is_dynamic_sql:
                        sql_injection.append(f"{rel}:{node.lineno} ({fname})")

                if base in {"debug", "info", "warning", "warn", "error", "critical", "exception"}:
                    recv = dotted_name(node.func.value).lower() if isinstance(node.func, ast.Attribute) else ""
                    if any(k in recv for k in ("log", "logger", "logging")):
                        if _call_logs_sensitive_data(node):
                            sensitive_logs.append(f"{rel}:{node.lineno} ({fname})")

            elif isinstance(node, ast.ExceptHandler) and not is_line_allowed(lines, node.lineno):
                if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                    empty_excepts.append(f"{rel}:{node.lineno}")

    def _dedup(items: list[str]) -> list[str]:
        return list(dict.fromkeys(items))

    env_files = _dedup(env_files)
    unignored_env_files = _dedup(unignored_env_files)
    hardcoded_secrets = _dedup(hardcoded_secrets)
    placeholder_secrets = _dedup(placeholder_secrets)
    tls_disabled = _dedup(tls_disabled)
    jwt_unverified = _dedup(jwt_unverified)
    sql_injection = _dedup(sql_injection)
    raw_prints = _dedup(raw_prints)
    sensitive_logs = _dedup(sensitive_logs)
    empty_excepts = _dedup(empty_excepts)

    findings: list[Finding] = []
    if env_files:
        findings.append(
            Finding(
                id="committed-env-or-key",
                section="API Security & Ops",
                level="blocking",
                title="Committed .env or private key file in repository",
                detail=f"Tracked by git (in the repository history): {', '.join(env_files)}.",
                fix="Remove from git history, rotate all exposed credentials, keep only `.env.example`, and ignore `.env` / `*.pem` / `*.key` in `.gitignore`.",
                locations=env_files,
            )
        )
    if unignored_env_files:
        findings.append(
            Finding(
                id="unignored-env-or-key",
                section="API Security & Ops",
                level="warning",
                title=".env or private key file not ignored by git",
                detail=f"Not committed, but nothing stops `git add .` from committing it: {', '.join(unignored_env_files)}.",
                fix="Add `.env`, `.env.*` (except `.env.example`), `*.pem` and `*.key` to `.gitignore`.",
                locations=[x.split(" (")[0] for x in unignored_env_files],
            )
        )
    if hardcoded_secrets:
        findings.append(
            Finding(
                id="hardcoded-secrets",
                section="API Security & Ops",
                level="blocking",
                title="Hardcoded secret or database credential in source code",
                detail=f"Found secret literal(s) in code (values redacted): {', '.join(hardcoded_secrets)}.",
                fix="Load all secrets and database URLs from environment variables via `pydantic-settings` (never hardcode literals).",
                locations=hardcoded_secrets,
            )
        )
    if placeholder_secrets:
        findings.append(
            Finding(
                id="placeholder-secret-default",
                section="API Security & Ops",
                level="warning",
                title="Placeholder secret default with no startup check",
                detail=f"If the environment variable is missing in production, the app starts with this public placeholder and anyone can forge tokens or signatures: {', '.join(placeholder_secrets)}.",
                fix="Remove the default so pydantic-settings refuses to start without it (`jwt_secret: str`), or reject the placeholder at startup (e.g. `if settings.jwt_secret.startswith(\"change-me\"): raise RuntimeError(...)`).",
                locations=placeholder_secrets,
            )
        )
    if tls_disabled:
        findings.append(
            Finding(
                id="tls-verify-disabled",
                section="API Security & Ops",
                level="blocking",
                title="TLS certificate verification disabled (verify=False)",
                detail=f"Disabled TLS verification enables MITM attacks: {', '.join(tls_disabled)}.",
                fix="Remove `verify=False` and configure the proper CA bundle when needed.",
                locations=tls_disabled,
            )
        )
    if jwt_unverified:
        findings.append(
            Finding(
                id="jwt-unverified",
                section="API Security & Ops",
                level="blocking",
                title="JWT decoded without signature or algorithm check",
                detail=f"Anyone can forge a token that this code accepts (signature off, `none` allowed, or no `algorithms=` list): {', '.join(jwt_unverified)}.",
                fix="Pass the key and an explicit list, e.g. `jwt.decode(token, key, algorithms=[\"HS256\"])`. To read the `kid` before verifying use `jwt.get_unverified_header()`; if an unverified read is really needed, mark the line `# prod-ready:allow <reason>`.",
                locations=jwt_unverified,
            )
        )
    if sql_injection:
        findings.append(
            Finding(
                id="raw-sql-interpolation",
                section="API Security & Ops",
                level="blocking",
                title="Dynamic SQL string interpolation (SQL injection risk)",
                detail=f"Interpolated SQL passed to `text()` / `execute()`: {', '.join(sql_injection)}.",
                fix="Use SQLAlchemy bind parameters (`text('SELECT ... WHERE id = :id'), {'id': val}`) or Core/ORM expressions.",
                locations=sql_injection,
            )
        )
    if raw_prints:
        findings.append(
            Finding(
                id="raw-print-calls",
                section="API Security & Ops",
                level="warning",
                title="Raw print() calls in application code",
                detail=f"`print()` bypasses structured logging, levels, and redaction filters: {', '.join(raw_prints)}.",
                fix="Replace with structured `logging.getLogger(__name__)` calls.",
                locations=raw_prints,
            )
        )
    if sensitive_logs:
        findings.append(
            Finding(
                id="sensitive-data-in-logs",
                section="API Security & Ops",
                level="warning",
                title="Potential token, password, or PII written to logs",
                detail=f"Log call references sensitive field(s): {', '.join(sensitive_logs)}.",
                fix="Redact secrets/tokens/PII before logging; log only opaque user/request IDs.",
                locations=sensitive_logs,
            )
        )
    if empty_excepts:
        findings.append(
            Finding(
                id="empty-except-pass",
                section="API Security & Ops",
                level="warning",
                title="Silenced exception block (except: pass)",
                detail=f"Silent `except ...: pass` hides production failures: {', '.join(empty_excepts)}.",
                fix="Catch specific exception types and log or handle them explicitly.",
                locations=empty_excepts,
            )
        )

    blocking_count = len(env_files) + len(hardcoded_secrets) + len(tls_disabled) + len(jwt_unverified) + len(sql_injection)
    warning_count = len(raw_prints) + len(sensitive_logs) + len(empty_excepts) + len(unignored_env_files) + len(placeholder_secrets)
    return findings, blocking_count, warning_count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check FastAPI project for forbidden security & logging patterns")
    parser.add_argument("project", type=Path, help="Path to backend project")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print findings as JSON")
    args = parser.parse_args(argv)

    if not args.project.exists():
        print(f"Error: project path does not exist: {args.project}", file=sys.stderr)
        return 2

    findings, blocking_count, warning_count = scan_forbidden(args.project)
    if args.as_json:
        print(json.dumps({"blocking": blocking_count, "warnings": warning_count, "items": [f.to_dict() for f in findings]}, indent=2))
    else:
        for f in findings:
            icon = "❌" if f.level == "blocking" else "⚠️"
            print(f"{icon} {f.title}: {f.detail}")
        print(f"Summary: {blocking_count} blocking, {warning_count} warning")

    return 1 if blocking_count > 0 else 0


if __name__ == "__main__":
    # Windows consoles default to a legacy code page (cp1252 / cp1254) that
    # cannot print the report icons; write UTF-8 instead of crashing.
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
