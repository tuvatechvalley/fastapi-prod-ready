#!/usr/bin/env python3
"""Zero-dependency Python 3.11+ AST auditor for FastAPI + PostgreSQL + SQLAlchemy 2.0 (async).

Inspects Python source files via the standard library `ast` module so comments,
docstrings, and string literals never trigger false alarms. Supports inline
line-level exemptions with `# prod-ready:allow <reason>` or `# forbidden:allow`.

Standalone usage:
    python ast_audit.py <project_dir> [--json]
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable

SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "build",
    "dist",
    "reports",
    ".tox",
    ".eggs",
    "site-packages",
    ".agents",
    ".agent",
    ".claude",
    ".claude-plugin",
    ".cursor",
    ".gemini",
    ".codex",
    ".windsurf",
    ".github",
    "fastapi-prod-ready",
    "fastapi_prod_ready",
}

ALLOW_MARKER_RE = re.compile(r"#\s*(?:prod-ready|forbidden):allow\b")

HTTP_ROUTE_METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "api_route"}

CRITICAL_POST_KEYWORDS = (
    "order",
    "pay",
    "payment",
    "charge",
    "transfer",
    "withdraw",
    "deposit",
    "refund",
    "checkout",
    "purchase",
    "book",
    "booking",
    "appointment",
    "redeem",
    "coupon",
    "invoice",
    "subscribe",
    "subscription",
    "wallet",
)

CRITICAL_POST_TOKEN_RE = re.compile(
    r"(?:^|[/_\-\s])(?:"
    r"orders?|pay|payments?|charges?|transfers?|withdraw(?:al)?s?|deposits?|"
    r"refunds?|checkouts?|purchases?|bookings?|book|appointments?|redeem|"
    r"coupons?|invoices?|subscri(?:be|ptions?)|wallets?"
    r")(?:$|[/_\-\s])",
    re.IGNORECASE,
)

RMW_STATE_NAMES = {
    "balance",
    "stock",
    "quantity",
    "qty",
    "amount",
    "credit",
    "credits",
    "quota",
    "seats",
    "slots",
    "available",
    "remaining",
    "count",
    "status",
    "used",
    "redeemed",
    "booked",
    "claimed",
    "coupon",
    "inventory",
    "limit",
    "points",
    "revoked",
    "is_revoked",
    "used_at",
    "consumed",
    "converted",
    "approved",
    "xp",
    "streak",
    "score",
    "level",
}

GLOBAL_STATE_HINTS = (
    "cache",
    "store",
    "session",
    "token",
    "rate_limit",
    "limiter",
    "request_count",
    "requests_count",
    "hits",
    "bucket",
    "counter",
    "lock",
    "active_user",
    "in_memory",
    "pending",
    "queue",
    "job",
    "state",
    "memory",
    "users_db",
    "orders_db",
    "items_db",
)

GLOBAL_STATE_CRITICAL_HINTS = (
    "rate_limit",
    "ratelimit",
    "limiter",
    "session",
    "bucket",
    "counter",
    "hits",
    "request_count",
    "requests_count",
    "active_user",
    "_db",
    "revoked",
    "blacklist",
    "blocklist",
    "otp",
    "nonce",
    "idempot",
    "lock",
)

CLI_PATH_SEGMENTS = {"seed", "seeds", "tools", "cli", "scripts", "commands", "management"}


def _is_harmless_process_cache(name: str, annotation: str) -> bool:
    """Per-process caches and task registries are fine with many workers."""
    low = name.lower()
    if any(h in low for h in GLOBAL_STATE_CRITICAL_HINTS):
        return False
    if "task" in annotation.lower() or low.strip("_") in {"tasks", "background_tasks"}:
        return True
    if "cache" in low or "memo" in low:
        return True
    if low.endswith("token") or low.endswith("access_token"):
        return True
    return False


AUTH_DEPENDENCY_HINTS = (
    "user",
    "auth",
    "token",
    "current",
    "principal",
    "permission",
    "role",
    "admin",
    "tenant",
    "org",
    "jwt",
    "oauth",
    "api_key",
    "bearer",
    "security",
    "editor",
    "staff",
    "moderator",
    "kullanici",
    "oturum",
    "yetki",
    "kimlik",
    "giris",
    "yonetici",
)

RBAC_PRIVILEGED_HINTS = (
    "admin",
    "editor",
    "staff",
    "superuser",
    "moderator",
    "yonetici",
    "operator",
    "require_admin",
    "require_editor",
    "require_role",
    "require_staff",
    "require_permission",
)

OWNERSHIP_HINTS = (
    "current_user",
    "owner_id",
    "user_id",
    "tenant_id",
    "org_id",
    "account_id",
    "created_by",
    "check_owner",
    "authorize",
    "is_admin",
    "is_superuser",
    "has_permission",
)

HEALTH_LIVENESS_PATHS = {"/healthz", "/livez", "/health/live", "/health/liveness"}
HEALTH_READINESS_PATHS = {"/readyz", "/health/ready", "/health/readiness"}
HEALTH_GENERIC_PATHS = {"/health", "/ping", "/status"}

_API_VERSION_PREFIX_RE = re.compile(r"^(?:/api)?(?:/v\d+)?$")


def _health_path_matches(path: str, candidates: set[str], *, generic: bool = False) -> bool:
    if path in candidates:
        return True
    for cand in candidates:
        if path.endswith(cand):
            prefix = path[: -len(cand)]
            if not generic or _API_VERSION_PREFIX_RE.match(prefix):
                return True
    return False


BLOCKING_SYNC_MODULES = {
    "requests": {"get", "post", "put", "patch", "delete", "head", "options", "request", "Session"},
    "time": {"sleep"},
    "urllib.request": {"urlopen", "urlretrieve"},
    "httpx": {"get", "post", "put", "patch", "delete", "head", "options", "request", "Client"},
    "psycopg2": {"connect"},
    "psycopg": {"connect"},
    "bcrypt": {"hashpw", "checkpw", "gensalt"},
    "hashlib": {"pbkdf2_hmac", "scrypt"},
}

BLOCKING_BARE_NAMES = {"urlopen", "pbkdf2_hmac", "scrypt", "hashpw", "checkpw"}

BLOCKING_DISK_METHODS = {"read_bytes", "write_bytes", "read_text", "write_text", "rglob", "glob", "iterdir"}

TX_HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "request", "send"}

NON_JSON_RESPONSE_CLASSES = {
    "Response",
    "PlainTextResponse",
    "HTMLResponse",
    "StreamingResponse",
    "FileResponse",
    "RedirectResponse",
}

LIMIT_PARAM_NAMES = {"limit", "page_size", "per_page", "pagesize", "size", "take", "adet", "sayfa_boyutu"}

CLIENT_FACING_EXCEPTIONS = {"HTTPException", "StarletteHTTPException", "WebSocketException"}

LEAKY_EXCEPTION_ATTRS = {"args", "orig", "pgerror", "pgcode", "statement", "params", "__traceback__", "__cause__"}

_EXCEPTION_BASE_SUFFIXES = ("Exception", "Error", "Hata", "Hatasi", "Hatası")


@dataclass
class Finding:
    id: str
    section: str
    level: str  # blocking | warning | manual | ok
    title: str
    detail: str
    fix: str
    locations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def rel_posix(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _is_test_dir_name(d: str) -> bool:
    return d in {"test", "tests", "testing"} or d.endswith(("_tests", "_test", "-tests")) or d.startswith("tests_")


def iter_python_files(root: Path, *, include_tests: bool = False, include_alembic: bool = False) -> list[Path]:
    result: list[Path] = []
    root = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=lambda _: None):
        kept: list[str] = []
        for d in sorted(dirnames):
            if d in SKIP_DIRS:
                continue
            if not include_alembic and d in {"alembic", "migrations"}:
                continue
            if not include_tests and _is_test_dir_name(d):
                continue
            kept.append(d)
        dirnames[:] = kept
        cur_dir = Path(dirpath)
        for name in sorted(filenames):
            if not name.endswith(".py"):
                continue
            if not include_tests and (name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"):
                continue
            p = cur_dir / name
            try:
                if p.is_file():
                    result.append(p)
            except OSError:
                continue
    return result


def collect_accepted(root: Path) -> list[dict[str, str]]:
    root = root.resolve()
    accepted: list[dict[str, str]] = []
    for path in iter_python_files(root, include_alembic=True):
        for lineno, line in enumerate(read_lines(path), start=1):
            m = ALLOW_MARKER_RE.search(line)
            if not m:
                continue
            reason = line[m.end():].strip().lstrip("-–—:").strip()
            accepted.append({"location": f"{rel_posix(path, root)}:{lineno}", "reason": reason})
    return accepted


def read_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def is_line_allowed(lines: list[str], lineno: int) -> bool:
    if lineno <= 0 or lineno > len(lines):
        return False
    if ALLOW_MARKER_RE.search(lines[lineno - 1]):
        return True
    if lineno >= 2 and ALLOW_MARKER_RE.search(lines[lineno - 2]):
        return True
    return False


def dotted_name(node: ast.AST | None) -> str:
    if node is None:
        return ""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = dotted_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    if isinstance(node, ast.Call):
        return dotted_name(node.func)
    if isinstance(node, ast.Subscript):
        return dotted_name(node.value)
    return ""


def get_kwarg(call: ast.Call, name: str) -> ast.AST | None:
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


def const_str(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def const_bool(node: ast.AST | None) -> bool | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, bool):
        return node.value
    return None


def const_int(node: ast.AST | None) -> int | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
        return node.value
    return None


def collect_imports(tree: ast.AST) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
    mod_aliases: dict[str, str] = {}
    sym_imports: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                mod_aliases[local] = alias.name
                if "." in alias.name and not alias.asname:
                    mod_aliases[alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                local = alias.asname or alias.name
                sym_imports[local] = (mod, alias.name)
    return mod_aliases, sym_imports


def resolve_call(
    call: ast.Call,
    mod_aliases: dict[str, str],
    sym_imports: dict[str, tuple[str, str]],
) -> tuple[str, str]:
    raw = dotted_name(call.func)
    if not raw:
        return "", ""
    parts = raw.split(".")
    head = parts[0]
    if len(parts) == 1:
        if head in sym_imports:
            return sym_imports[head]
        return "", head
    if raw.startswith("urllib.request."):
        return "urllib.request", parts[-1]
    if head in mod_aliases:
        resolved_mod = mod_aliases[head]
        if len(parts) == 2:
            return resolved_mod, parts[1]
        return f"{resolved_mod}.{'.'.join(parts[1:-1])}", parts[-1]
    if head in sym_imports:
        mod, sym = sym_imports[head]
        return f"{mod}.{sym}" if mod else sym, parts[-1]
    return ".".join(parts[:-1]), parts[-1]


def extract_route_info(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    router_prefixes: dict[str, str] | None = None,
) -> tuple[str, str, ast.Call] | None:
    for dec in func.decorator_list:
        if not isinstance(dec, ast.Call):
            continue
        if isinstance(dec.func, ast.Attribute) and dec.func.attr in HTTP_ROUTE_METHODS:
            method = dec.func.attr.upper()
            path = ""
            if dec.args:
                path = const_str(dec.args[0]) or ""
            else:
                path = const_str(get_kwarg(dec, "path")) or ""
            if router_prefixes and isinstance(dec.func.value, ast.Name):
                prefix = router_prefixes.get(dec.func.value.id, "")
                if prefix:
                    if not path or path == "/":
                        path = f"{prefix}{path}"
                    else:
                        path = f"{prefix}/{path.lstrip('/')}"
            if method == "API_ROUTE":
                methods_kw = get_kwarg(dec, "methods")
                if isinstance(methods_kw, (ast.List, ast.Tuple, ast.Set)) and methods_kw.elts:
                    first = const_str(methods_kw.elts[0])
                    if first:
                        method = first.upper()
            return method, path, dec
    return None


def is_cli_or_seed_file(rel: str, tree: ast.Module) -> bool:
    """True for standalone CLI/seed/utility scripts with no FastAPI routes or routers."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if extract_route_info(node) is not None:
                return False
        elif isinstance(node, ast.Call) and dotted_name(node.func).split(".")[-1] in {"FastAPI", "APIRouter"}:
            return False

    parts = [p.lower() for p in Path(rel).parts]
    stem = Path(rel).stem.lower()
    if any(p in CLI_PATH_SEGMENTS for p in parts[:-1]):
        return True
    if stem in CLI_PATH_SEGMENTS or stem.startswith("seed_") or stem.endswith("_cli"):
        return True
    for stmt in tree.body:
        if isinstance(stmt, ast.If) and isinstance(stmt.test, ast.Compare) and len(stmt.test.comparators) == 1:
            if isinstance(stmt.test.left, ast.Name) and stmt.test.left.id == "__name__" and const_str(stmt.test.comparators[0]) == "__main__":
                return True
    return False


def iter_body_without_nested_sync_defs(node: ast.AST) -> Iterable[ast.AST]:
    stack: list[ast.AST] = list(getattr(node, "body", []))
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.FunctionDef):
            continue
        if isinstance(cur, ast.Call):
            fname = dotted_name(cur.func)
            if fname.endswith("to_thread") or fname.endswith("run_in_executor"):
                continue
        yield cur
        for child in ast.iter_child_nodes(cur):
            stack.append(child)


def collect_router_auth_vars(tree: ast.AST) -> tuple[set[str], set[str]]:
    """Return (auth_router_vars, rbac_router_vars)."""
    protected: set[str] = set()
    rbac: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            if dotted_name(node.value.func).endswith("APIRouter"):
                deps = get_kwarg(node.value, "dependencies")
                if deps and _expr_has_auth_hint(deps):
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            protected.add(target.id)
                            if _expr_has_rbac_hint(deps):
                                rbac.add(target.id)
    return protected, rbac


def collect_router_prefixes(tree: ast.AST) -> dict[str, str]:
    prefixes: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            if dotted_name(node.value.func).endswith("APIRouter"):
                pref = const_str(get_kwarg(node.value, "prefix"))
                if pref:
                    clean_pref = "/" + pref.strip("/") if pref.strip("/") else ""
                    if clean_pref:
                        for target in node.targets:
                            if isinstance(target, ast.Name):
                                prefixes[target.id] = clean_pref
    return prefixes


def _expr_has_auth_hint(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            low = sub.id.lower()
            if any(h in low for h in AUTH_DEPENDENCY_HINTS):
                return True
        elif isinstance(sub, ast.Attribute):
            low = sub.attr.lower()
            if any(h in low for h in AUTH_DEPENDENCY_HINTS):
                return True
    return False


def _expr_has_rbac_hint(node: ast.AST | None) -> bool:
    if node is None:
        return False
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            low = sub.id.lower()
            if any(h in low for h in RBAC_PRIVILEGED_HINTS):
                return True
        elif isinstance(sub, ast.Attribute):
            low = sub.attr.lower()
            if any(h in low for h in RBAC_PRIVILEGED_HINTS):
                return True
    return False


def collect_auth_aliases(py_files: list[Path]) -> tuple[set[str], set[str]]:
    """Return (auth_aliases, rbac_aliases) for `Annotated[..., Depends(...)]`."""
    aliases: set[str] = set()
    rbac_aliases: set[str] = set()
    for path in py_files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except (SyntaxError, ValueError, OSError):
            continue
        for node in ast.walk(tree):
            target: ast.AST | None = None
            value: ast.AST | None = None
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target, value = node.targets[0], node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                target, value = node.target, node.value
            elif hasattr(ast, "TypeAlias") and isinstance(node, ast.TypeAlias):
                target, value = node.name, node.value
            if not isinstance(target, ast.Name) or value is None:
                continue
            if isinstance(value, ast.Subscript) and dotted_name(value.value).endswith("Annotated"):
                if _has_depends_call(value) and _expr_has_auth_hint(value):
                    aliases.add(target.id)
                    if _expr_has_rbac_hint(value) or any(h in target.id.lower() for h in RBAC_PRIVILEGED_HINTS):
                        rbac_aliases.add(target.id)
    return aliases, rbac_aliases


def collect_db_aliases(py_files: list[Path]) -> set[str]:
    aliases: set[str] = set()
    for path in py_files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except (SyntaxError, ValueError, OSError):
            continue
        for node in ast.walk(tree):
            target: ast.AST | None = None
            value: ast.AST | None = None
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target, value = node.targets[0], node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                target, value = node.target, node.value
            elif hasattr(ast, "TypeAlias") and isinstance(node, ast.TypeAlias):
                target, value = node.name, node.value
            if not isinstance(target, ast.Name) or value is None:
                continue
            if isinstance(value, ast.Subscript) and dotted_name(value.value).endswith("Annotated"):
                dump_low = ast.dump(value).lower()
                if "asyncsession" in dump_low or (
                    _has_depends_call(value)
                    and any(k in dump_low for k in ("get_db", "get_session", "db_session", "veritabani"))
                ):
                    aliases.add(target.id)
    return aliases


def _has_depends_call(node: ast.AST | None) -> bool:
    if node is None:
        return False
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call) and dotted_name(sub.func).endswith(("Depends", "Security")):
            return True
    return False


def _is_unbounded_limit_param(
    arg: ast.arg, default: ast.AST | None, func: ast.FunctionDef | ast.AsyncFunctionDef
) -> bool:
    if arg.arg.lower() not in LIMIT_PARAM_NAMES:
        return False
    ann_src = ast.dump(arg.annotation) if arg.annotation is not None else ""
    if "Name(id='int'" not in ann_src and "conint" not in ann_src:
        return False
    for part in (arg.annotation, default):
        if part is None:
            continue
        for sub in ast.walk(part):
            if isinstance(sub, ast.keyword) and sub.arg in {"le", "lt"}:
                return False
            if isinstance(sub, ast.Call) and dotted_name(sub.func).split(".")[-1] in {"Le", "Lt", "Interval"}:
                return False
    for sub in ast.walk(func):
        if isinstance(sub, ast.Call) and dotted_name(sub.func) == "min":
            if any(isinstance(a, ast.Name) and a.id == arg.arg for a in sub.args):
                return False
    return True


def _function_param_defaults(func: ast.FunctionDef | ast.AsyncFunctionDef) -> list[tuple[ast.arg, ast.AST | None]]:
    args = func.args
    positional = list(args.posonlyargs) + list(args.args)
    pad = len(positional) - len(args.defaults)
    pairs: list[tuple[ast.arg, ast.AST | None]] = []
    for idx, arg in enumerate(positional):
        default = args.defaults[idx - pad] if idx >= pad else None
        pairs.append((arg, default))
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        pairs.append((arg, default))
    return pairs


def _extract_table_indexed_cols(cls: ast.ClassDef) -> set[str]:
    indexed: set[str] = set()
    for stmt in cls.body:
        if isinstance(stmt, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "__table_args__" for t in stmt.targets):
                for sub in ast.walk(stmt.value):
                    if isinstance(sub, ast.Call) and dotted_name(sub.func).endswith(("Index", "UniqueConstraint")):
                        str_args = [const_str(a) for a in sub.args if const_str(a)]
                        if dotted_name(sub.func).endswith("Index"):
                            if len(str_args) >= 2 and str_args[1]:
                                indexed.add(str_args[1])
                            for a in sub.args[1:2]:
                                if isinstance(a, ast.Attribute):
                                    indexed.add(a.attr)
                        else:
                            if str_args and str_args[0]:
                                indexed.add(str_args[0])
    return indexed


def _is_orm_model_class(cls: ast.ClassDef) -> bool:
    for stmt in cls.body:
        if isinstance(stmt, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "__tablename__" for t in stmt.targets):
                return True
    for base in cls.bases:
        bname = dotted_name(base)
        if bname.endswith(("Base", "DeclarativeBase", "SQLModel", "Model")):
            return True
    return False


def _dict_contains_key_or_text(node: ast.AST | None, needle: str) -> bool:
    if node is None:
        return False
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and needle in sub.value:
            return True
        if isinstance(sub, ast.keyword) and sub.arg and needle in sub.arg:
            return True
    return False


def _collect_dict_vars(tree: ast.AST) -> dict[str, dict[str, ast.AST]]:
    """Collect simple dict literals and subscript assignments (`_kwargs = {...}; _kwargs['k'] = v`)."""
    dicts: dict[str, dict[str, ast.AST]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            t = node.targets[0]
            if isinstance(t, ast.Name) and isinstance(node.value, ast.Dict):
                entry = dicts.setdefault(t.id, {})
                for k, v in zip(node.value.keys, node.value.values):
                    ks = const_str(k)
                    if ks is not None:
                        entry[ks] = v
            elif isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name):
                ks = const_str(t.slice)
                if ks is not None:
                    dicts.setdefault(t.value.id, {})[ks] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and isinstance(node.value, ast.Dict):
            entry = dicts.setdefault(node.target.id, {})
            for k, v in zip(node.value.keys, node.value.values):
                ks = const_str(k)
                if ks is not None:
                    entry[ks] = v
    return dicts


def _resolved_engine_kwargs(call: ast.Call, dict_vars: dict[str, dict[str, ast.AST]]) -> dict[str, ast.AST]:
    merged: dict[str, ast.AST] = {}
    for kw in call.keywords:
        if kw.arg is None and isinstance(kw.value, ast.Name) and kw.value.id in dict_vars:
            merged.update(dict_vars[kw.value.id])
        elif kw.arg is not None:
            merged[kw.arg] = kw.value
    return merged


def _direct_blocking_call_label(
    sub: ast.Call,
    mod_aliases: dict[str, str],
    sym_imports: dict[str, tuple[str, str]],
    sync_session_params: set[str],
    *,
    include_disk_io: bool = True,
) -> str | None:
    mod, attr = resolve_call(sub, mod_aliases, sym_imports)
    if mod in BLOCKING_SYNC_MODULES and attr in BLOCKING_SYNC_MODULES[mod]:
        return f"{mod}.{attr}"
    if not mod and attr in BLOCKING_BARE_NAMES:
        return attr
    if include_disk_io:
        if not mod and attr == "open":
            return "open"
        if mod == "shutil" and attr in {"copyfileobj", "copy", "copy2", "copyfile", "rmtree"}:
            return f"shutil.{attr}"
        if isinstance(sub.func, ast.Attribute) and sub.func.attr in BLOCKING_DISK_METHODS:
            return f"Path.{sub.func.attr}"
    if mod == "sqlalchemy" and attr == "create_engine":
        return "sqlalchemy.create_engine"
    if isinstance(sub.func, ast.Attribute) and sub.func.attr == "query":
        recv = dotted_name(sub.func.value).lower()
        if recv in sync_session_params or recv in {"db", "session", "sess"}:
            return f"{dotted_name(sub.func)} (sync ORM query)"
    if isinstance(sub.func, ast.Attribute) and sub.func.attr in {"hash", "verify"}:
        recv = dotted_name(sub.func.value).lower()
        if any(k in recv for k in ("pwd", "passlib", "crypt", "bcrypt", "argon")):
            return dotted_name(sub.func)
    return None


EAGER_RELATIONSHIP_LAZY_MODES = {"selectin", "joined", "subquery", "immediate", "noload", "write_only"}
EAGER_LOADER_CALLS = {"selectinload", "joinedload", "subqueryload", "immediateload", "contains_eager"}
_STMT_CHAIN_METHODS = {
    "where",
    "filter",
    "filter_by",
    "options",
    "order_by",
    "group_by",
    "having",
    "limit",
    "offset",
    "join",
    "outerjoin",
    "distinct",
    "with_for_update",
    "execution_options",
    "params",
    "add_columns",
}
_DISABLED_TIMEOUT_VALUES = {"", "0", "0ms", "0s", "0min"}


def _is_disabled_timeout_expr(node: ast.AST | None) -> bool:
    if node is None:
        return True
    if isinstance(node, ast.Constant):
        if node.value is None or node.value is False:
            return True
        if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return node.value <= 0
        if isinstance(node.value, str):
            return node.value.strip().lower() in _DISABLED_TIMEOUT_VALUES
    return False


def _options_str_has_active_stmt_timeout(text: str) -> bool:
    m = re.search(r"statement_timeout\s*(?:=|\s+)\s*([^\s'\"&]+)", text, re.IGNORECASE)
    if not m:
        return False
    val = m.group(1).strip().lower()
    return val not in _DISABLED_TIMEOUT_VALUES


def _dict_node_has_active_stmt_timeout(
    node: ast.AST | None,
    dict_vars: dict[str, dict[str, ast.AST]],
    *,
    _depth: int = 0,
) -> bool:
    if node is None or _depth > 3:
        return False
    if isinstance(node, ast.Name) and node.id in dict_vars:
        for k, v in dict_vars[node.id].items():
            kl = k.lower()
            if kl in {"statement_timeout", "command_timeout"}:
                if not _is_disabled_timeout_expr(v):
                    return True
            elif kl == "options":
                sv = const_str(v)
                if sv is not None:
                    if _options_str_has_active_stmt_timeout(sv):
                        return True
                elif _dict_contains_key_or_text(v, "statement_timeout"):
                    return True
            elif _dict_node_has_active_stmt_timeout(v, dict_vars, _depth=_depth + 1):
                return True
        return False
    if isinstance(node, ast.Dict):
        for k, v in zip(node.keys, node.values):
            if k is None and v is not None:
                if _dict_node_has_active_stmt_timeout(v, dict_vars, _depth=_depth + 1):
                    return True
                continue
            ks = const_str(k)
            if ks is None:
                continue
            kl = ks.lower()
            if kl in {"statement_timeout", "command_timeout"}:
                if not _is_disabled_timeout_expr(v):
                    return True
            elif kl == "options":
                sv = const_str(v)
                if sv is not None:
                    if _options_str_has_active_stmt_timeout(sv):
                        return True
                elif _dict_contains_key_or_text(v, "statement_timeout"):
                    return True
            elif _dict_node_has_active_stmt_timeout(v, dict_vars, _depth=_depth + 1):
                return True
        return False
    if isinstance(node, ast.Call):
        for kw in node.keywords:
            if kw.arg is None:
                if _dict_node_has_active_stmt_timeout(kw.value, dict_vars, _depth=_depth + 1):
                    return True
                continue
            kl = kw.arg.lower()
            if kl in {"statement_timeout", "command_timeout"}:
                if not _is_disabled_timeout_expr(kw.value):
                    return True
            elif _dict_node_has_active_stmt_timeout(kw.value, dict_vars, _depth=_depth + 1):
                return True
        for arg in node.args:
            if _dict_node_has_active_stmt_timeout(arg, dict_vars, _depth=_depth + 1):
                return True
        return False
    sv = const_str(node)
    if sv is not None:
        return _options_str_has_active_stmt_timeout(sv)
    return False


def _has_connect_event_stmt_timeout(tree: ast.AST) -> bool:
    """True if the module configures `SET statement_timeout` via a SQLAlchemy `connect` listener."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            is_connect_listener = any(
                isinstance(d, ast.Call)
                and dotted_name(d.func).endswith("listens_for")
                and any(const_str(a) == "connect" for a in d.args)
                for d in node.decorator_list
            )
            if is_connect_listener:
                for sub in ast.walk(node):
                    sv = const_str(sub)
                    if sv and _options_str_has_active_stmt_timeout(sv):
                        return True
    return False


def _origins_expr_allows_wildcard(
    node: ast.AST | None,
    module_var_exprs: dict[str, ast.AST],
    settings_wildcard_fields: set[str],
    *,
    _depth: int = 0,
) -> bool:
    """True when an `allow_origins=` expression resolves to wildcard `*` (without matching `!= "*"` filters)."""
    if node is None or _depth > 3:
        return False
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return any(
            _origins_expr_allows_wildcard(e, module_var_exprs, settings_wildcard_fields, _depth=_depth + 1)
            for e in node.elts
        )
    if const_str(node) == "*":
        return True
    if isinstance(node, ast.Name) and node.id in module_var_exprs:
        return _origins_expr_allows_wildcard(
            module_var_exprs[node.id], module_var_exprs, settings_wildcard_fields, _depth=_depth + 1
        )
    if isinstance(node, ast.Attribute) and node.attr in settings_wildcard_fields:
        return True
    if isinstance(node, ast.IfExp):
        return _origins_expr_allows_wildcard(
            node.body, module_var_exprs, settings_wildcard_fields, _depth=_depth + 1
        ) or _origins_expr_allows_wildcard(
            node.orelse, module_var_exprs, settings_wildcard_fields, _depth=_depth + 1
        )
    if isinstance(node, ast.BoolOp):
        return any(
            _origins_expr_allows_wildcard(v, module_var_exprs, settings_wildcard_fields, _depth=_depth + 1)
            for v in node.values
        )
    if isinstance(node, ast.Call):
        fname = dotted_name(node.func)
        base = fname.split(".")[-1]
        # e.g. os.getenv("CORS_ORIGINS", "*").split(",") or os.environ.get("CORS_ORIGINS", "*").split(",")
        if base == "split" and isinstance(node.func, ast.Attribute):
            return _origins_expr_allows_wildcard(
                node.func.value, module_var_exprs, settings_wildcard_fields, _depth=_depth + 1
            )
        if base in {"getenv", "get"} and (fname.startswith(("os.", "environ.")) or base == "getenv"):
            default_arg = node.args[1] if len(node.args) >= 2 else get_kwarg(node, "default")
            return _origins_expr_allows_wildcard(
                default_arg, module_var_exprs, settings_wildcard_fields, _depth=_depth + 1
            )
    return False


def _extract_select_model(
    expr: ast.AST | None,
    orm_lazy_rels: dict[str, set[str]],
    stmt_models: dict[str, str],
) -> str | None:
    if expr is None:
        return None
    if isinstance(expr, ast.Name):
        return stmt_models.get(expr.id)
    if isinstance(expr, ast.Await):
        return _extract_select_model(expr.value, orm_lazy_rels, stmt_models)
    if isinstance(expr, ast.Call):
        fname = dotted_name(expr.func)
        base = fname.split(".")[-1]
        if base == "select" and expr.args:
            m = dotted_name(expr.args[0]).split(".")[-1]
            if m in orm_lazy_rels:
                return m
        if isinstance(expr.func, ast.Attribute) and expr.func.attr in _STMT_CHAIN_METHODS:
            return _extract_select_model(expr.func.value, orm_lazy_rels, stmt_models)
    return None


def _extract_db_query_result_kind(
    expr: ast.AST | None,
    orm_lazy_rels: dict[str, set[str]],
    stmt_models: dict[str, str],
    result_models: dict[str, str],
) -> tuple[str | None, str | None]:
    """Return (kind, model_name) where kind is 'instance', 'collection', or 'result'."""
    if expr is None:
        return None, None
    if isinstance(expr, ast.Await):
        return _extract_db_query_result_kind(expr.value, orm_lazy_rels, stmt_models, result_models)
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute):
        attr = expr.func.attr
        recv = expr.func.value
        recv_name = dotted_name(recv).lower()
        # db.get(Model, pk)
        if attr == "get" and expr.args and any(k in recv_name for k in ("db", "session", "sess", "uow")):
            m = dotted_name(expr.args[0]).split(".")[-1]
            if m in orm_lazy_rels:
                return "instance", m
        # db.scalar(select(Model)...)
        if attr == "scalar" and expr.args and any(k in recv_name for k in ("db", "session", "sess", "uow")):
            m = _extract_select_model(expr.args[0], orm_lazy_rels, stmt_models)
            if m:
                return "instance", m
        # db.scalars(select(Model)...)
        if attr == "scalars" and expr.args and any(k in recv_name for k in ("db", "session", "sess", "uow")):
            m = _extract_select_model(expr.args[0], orm_lazy_rels, stmt_models)
            if m:
                return "collection", m
        # db.execute(select(Model)...)
        if attr == "execute" and expr.args and any(k in recv_name for k in ("db", "session", "sess", "uow")):
            m = _extract_select_model(expr.args[0], orm_lazy_rels, stmt_models)
            if m:
                return "result", m
        # result.scalar() / scalar_one() / scalar_one_or_none() / first()
        if attr in {"scalar", "scalar_one", "scalar_one_or_none", "first"}:
            if isinstance(recv, ast.Name) and recv.id in result_models:
                return "instance", result_models[recv.id]
            rkind, rmodel = _extract_db_query_result_kind(recv, orm_lazy_rels, stmt_models, result_models)
            if rkind in {"result", "collection"} and rmodel:
                return "instance", rmodel
        # result.scalars() / result.scalars().all() / result.unique()
        if attr in {"scalars", "all", "unique"}:
            if isinstance(recv, ast.Name) and recv.id in result_models:
                return "collection", result_models[recv.id]
            rkind, rmodel = _extract_db_query_result_kind(recv, orm_lazy_rels, stmt_models, result_models)
            if rkind in {"result", "collection"} and rmodel:
                return "collection", rmodel
    return None, None


def _collect_eager_loaded_rels(func: ast.AsyncFunctionDef) -> tuple[set[str], set[str]]:
    """Return (eager_rel_names, dynamically_refreshed_vars) inside an async function."""
    eager_rels: set[str] = set()
    dyn_refreshed_vars: set[str] = set()

    def _walk_no_nested(node: ast.AST) -> Iterable[ast.AST]:
        stack = list(getattr(node, "body", []))
        while stack:
            cur = stack.pop()
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            yield cur
            stack.extend(ast.iter_child_nodes(cur))

    for sub in _walk_no_nested(func):
        if not isinstance(sub, ast.Call):
            continue
        base = dotted_name(sub.func).split(".")[-1]
        if base in EAGER_LOADER_CALLS:
            for arg in list(sub.args) + [kw.value for kw in sub.keywords]:
                for inner in ast.walk(arg):
                    if isinstance(inner, ast.Attribute):
                        eager_rels.add(inner.attr)
                    elif isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                        eager_rels.add(inner.value)
        elif isinstance(sub.func, ast.Attribute) and sub.func.attr == "refresh" and sub.args:
            attrs_arg = get_kwarg(sub, "attribute_names")
            if attrs_arg is None and len(sub.args) >= 2:
                attrs_arg = sub.args[1]
            if attrs_arg is not None:
                found_any = False
                if isinstance(attrs_arg, (ast.List, ast.Tuple, ast.Set)):
                    for elt in attrs_arg.elts:
                        s = const_str(elt)
                        if s:
                            eager_rels.add(s)
                            found_any = True
                if not found_any and isinstance(sub.args[0], ast.Name):
                    dyn_refreshed_vars.add(sub.args[0].id)
    return eager_rels, dyn_refreshed_vars


def _find_async_lazy_rel_accesses(
    func: ast.AsyncFunctionDef,
    orm_lazy_rels: dict[str, set[str]],
    lines: list[str],
    rel: str,
) -> list[str]:
    """Detect lazy/raise SQLAlchemy relationship accesses on queried ORM instances without eager loading."""
    if not orm_lazy_rels:
        return []

    eager_rels, dyn_refreshed_vars = _collect_eager_loaded_rels(func)
    stmt_models: dict[str, str] = {}
    result_models: dict[str, str] = {}
    orm_vars: dict[str, str] = {}
    orm_collections: dict[str, str] = {}
    hits: list[str] = []

    def _invalidate_stmt_passed_to_helper(node: ast.AST) -> None:
        if not isinstance(node, ast.Call):
            return
        fname = dotted_name(node.func)
        base = fname.split(".")[-1]
        if base in {"execute", "scalar", "scalars"} or base in _STMT_CHAIN_METHODS:
            return
        for arg in list(node.args) + [kw.value for kw in node.keywords]:
            if isinstance(arg, ast.Name) and arg.id in stmt_models:
                stmt_models.pop(arg.id, None)

    def _scan_expr(expr: ast.AST, extra_vars: dict[str, str] | None = None) -> None:
        local_orm = {**orm_vars, **(extra_vars or {})}
        if isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            comp_vars = dict(local_orm)
            for gen in expr.generators:
                _scan_expr(gen.iter, comp_vars)
                iter_model: str | None = None
                if isinstance(gen.iter, ast.Name) and gen.iter.id in orm_collections:
                    iter_model = orm_collections[gen.iter.id]
                else:
                    ikind, imodel = _extract_db_query_result_kind(
                        gen.iter, orm_lazy_rels, stmt_models, result_models
                    )
                    if ikind == "collection" and imodel:
                        iter_model = imodel
                if iter_model and isinstance(gen.target, ast.Name):
                    comp_vars[gen.target.id] = iter_model
                for cond in gen.ifs:
                    _scan_expr(cond, comp_vars)
            if isinstance(expr, ast.DictComp):
                _scan_expr(expr.key, comp_vars)
                _scan_expr(expr.value, comp_vars)
            else:
                _scan_expr(expr.elt, comp_vars)
            return

        if isinstance(expr, ast.Attribute) and isinstance(expr.ctx, ast.Load):
            if not (isinstance(expr.value, ast.Attribute) and expr.value.attr == "awaitable_attrs"):
                model_name: str | None = None
                if isinstance(expr.value, ast.Name) and expr.value.id in local_orm and expr.value.id not in dyn_refreshed_vars:
                    model_name = local_orm[expr.value.id]
                else:
                    ikind, imodel = _extract_db_query_result_kind(
                        expr.value, orm_lazy_rels, stmt_models, result_models
                    )
                    if ikind == "instance" and imodel:
                        model_name = imodel
                if (
                    model_name
                    and expr.attr in orm_lazy_rels.get(model_name, set())
                    and expr.attr not in eager_rels
                    and not is_line_allowed(lines, expr.lineno)
                ):
                    hits.append(f"{rel}:{expr.lineno} ({model_name}.{expr.attr} in {func.name})")

        if isinstance(expr, ast.Call):
            _invalidate_stmt_passed_to_helper(expr)

        for child in ast.iter_child_nodes(expr):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            _scan_expr(child, extra_vars)

    def _walk_stmts(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                val = stmt.value
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                if val is not None:
                    _scan_expr(val)
                    sm = _extract_select_model(val, orm_lazy_rels, stmt_models)
                    kind, qmodel = _extract_db_query_result_kind(val, orm_lazy_rels, stmt_models, result_models)
                    for t in targets:
                        if isinstance(t, ast.Name):
                            # Clear stale bindings on reassignment
                            stmt_models.pop(t.id, None)
                            result_models.pop(t.id, None)
                            orm_vars.pop(t.id, None)
                            orm_collections.pop(t.id, None)
                            if sm:
                                stmt_models[t.id] = sm
                            elif kind == "result" and qmodel:
                                result_models[t.id] = qmodel
                            elif kind == "instance" and qmodel:
                                orm_vars[t.id] = qmodel
                            elif kind == "collection" and qmodel:
                                orm_collections[t.id] = qmodel
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                _scan_expr(stmt.iter)
                iter_model: str | None = None
                if isinstance(stmt.iter, ast.Name) and stmt.iter.id in orm_collections:
                    iter_model = orm_collections[stmt.iter.id]
                else:
                    ikind, imodel = _extract_db_query_result_kind(
                        stmt.iter, orm_lazy_rels, stmt_models, result_models
                    )
                    if ikind == "collection" and imodel:
                        iter_model = imodel
                prev = orm_vars.get(stmt.target.id) if isinstance(stmt.target, ast.Name) else None
                if iter_model and isinstance(stmt.target, ast.Name):
                    orm_vars[stmt.target.id] = iter_model
                _walk_stmts(stmt.body)
                if iter_model and isinstance(stmt.target, ast.Name):
                    if prev is None:
                        orm_vars.pop(stmt.target.id, None)
                    else:
                        orm_vars[stmt.target.id] = prev
                _walk_stmts(stmt.orelse)
            elif isinstance(stmt, ast.If):
                _scan_expr(stmt.test)
                _walk_stmts(stmt.body)
                _walk_stmts(stmt.orelse)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    _scan_expr(item.context_expr)
                _walk_stmts(stmt.body)
            elif isinstance(stmt, ast.Try):
                _walk_stmts(stmt.body)
                for h in stmt.handlers:
                    _walk_stmts(h.body)
                _walk_stmts(stmt.orelse)
                _walk_stmts(stmt.finalbody)
            elif isinstance(stmt, ast.While):
                _scan_expr(stmt.test)
                _walk_stmts(stmt.body)
                _walk_stmts(stmt.orelse)
            else:
                for child in ast.iter_child_nodes(stmt):
                    _scan_expr(child)

    _walk_stmts(func.body)
    return hits


def _expr_contains_wildcard_origin(node: ast.AST | None) -> bool:
    if node is None:
        return False
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and sub.value == "*":
            return True
    return False


def _has_real_idempotency_usage(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Confirm idempotency key is actually used (not merely `_ = idempotency_key`),
    or that IntegrityError / ON CONFLICT deduplication is present."""
    for node in ast.walk(func):
        if isinstance(node, ast.ExceptHandler):
            if "integrityerror" in ast.dump(node.type or node).lower():
                return True
        elif isinstance(node, ast.Call):
            fname = dotted_name(node.func).lower()
            if "on_conflict_do_nothing" in fname or "on_conflict_do_update" in fname:
                return True
    for stmt in func.body:
        # Ignore dummy discard assignments like `_ = idempotency_key`
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and stmt.targets[0].id == "_"
        ):
            continue
        if "idempot" in ast.dump(stmt).lower():
            return True
    return False


def _check_rmw_in_function(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    has_select_read = False
    has_for_update = False
    has_atomic_update_where = False
    has_integrity_guard = False
    has_advisory_lock = False
    has_state_if = False
    has_mutation = False
    has_commit_or_flush = False

    for node in ast.walk(func):
        if isinstance(node, ast.Call):
            fname = dotted_name(node.func)
            low = fname.lower()
            if fname.endswith("with_for_update"):
                has_for_update = True
            if low.endswith(("select", "get", "scalar", "scalar_one", "scalar_one_or_none", "first")):
                if low != "get" or (isinstance(node.func, ast.Attribute) and any(
                    k in dotted_name(node.func.value).lower() for k in ("db", "session", "sess", "uow")
                )):
                    has_select_read = True
            if low.endswith("commit") or low.endswith("flush"):
                has_commit_or_flush = True
            if "advisory" in low or "serializable" in low:
                has_advisory_lock = True
            if fname.endswith("where"):
                chain = dotted_name(node.func.value) if isinstance(node.func, ast.Attribute) else ""
                if "update" in chain.lower() or any(
                    isinstance(sub, ast.Call) and dotted_name(sub.func).endswith("update")
                    for sub in ast.walk(node.func.value)
                ):
                    has_atomic_update_where = True
            if isinstance(node.func, ast.Attribute) and node.func.attr == "add":
                if any(k in dotted_name(node.func.value).lower() for k in ("db", "session", "sess")):
                    has_mutation = True

        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            up = node.value.upper()
            if "FOR UPDATE" in up or "PG_ADVISORY" in up or "SERIALIZABLE" in up:
                has_advisory_lock = True

        elif isinstance(node, ast.ExceptHandler):
            tname = dotted_name(node.type)
            if "IntegrityError" in tname or "UniqueViolation" in tname or "OperationalError" in tname:
                has_integrity_guard = True
            elif isinstance(node.type, ast.Tuple):
                for elt in node.type.elts:
                    if "IntegrityError" in dotted_name(elt):
                        has_integrity_guard = True

        elif isinstance(node, ast.If):
            for sub in ast.walk(node.test):
                if isinstance(sub, ast.Attribute) and sub.attr.lower() in RMW_STATE_NAMES:
                    has_state_if = True
                elif isinstance(sub, ast.Name) and any(s in sub.id.lower() for s in RMW_STATE_NAMES):
                    has_state_if = True
                elif isinstance(sub, ast.Compare):
                    for sub2 in ast.walk(sub):
                        if isinstance(sub2, ast.Attribute) and sub2.attr.lower() in RMW_STATE_NAMES:
                            has_state_if = True

        elif isinstance(node, ast.AugAssign):
            if isinstance(node.target, ast.Attribute) and node.target.attr.lower() in RMW_STATE_NAMES:
                has_mutation = True

        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Attribute) and t.attr.lower() in RMW_STATE_NAMES:
                    has_mutation = True

    if has_for_update or has_integrity_guard or has_advisory_lock:
        return False
    if has_atomic_update_where and not has_select_read:
        return False
    return has_select_read and has_state_if and has_mutation and has_commit_or_flush


def _check_insert_race_in_function(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Detect `select/get -> if existing is None: db.add(...) -> commit()` without
    IntegrityError, with_for_update(), or ON CONFLICT."""
    has_select_read = False
    has_add_in_none_if = False
    has_commit = False
    for node in ast.walk(func):
        if isinstance(node, ast.ExceptHandler):
            if "integrityerror" in ast.dump(node.type or node).lower() or "uniqueviolation" in ast.dump(node.type or node).lower():
                return False
        elif isinstance(node, ast.Call):
            fname = dotted_name(node.func)
            low = fname.lower()
            if fname.endswith("with_for_update") or "on_conflict_do_" in low:
                return False
            if low.endswith(("select", "scalar", "scalar_one_or_none", "first")):
                has_select_read = True
            elif low.endswith("get") and isinstance(node.func, ast.Attribute) and any(
                k in dotted_name(node.func.value).lower() for k in ("db", "session", "sess")
            ):
                has_select_read = True
            elif low.endswith("commit"):
                has_commit = True
        elif isinstance(node, ast.If):
            is_none_check = False
            if isinstance(node.test, ast.Compare) and any(isinstance(op, ast.Is) for op in node.test.ops):
                if any(isinstance(c, ast.Constant) and c.value is None for c in node.test.comparators):
                    is_none_check = True
            elif isinstance(node.test, ast.UnaryOp) and isinstance(node.test.op, ast.Not) and isinstance(node.test.operand, ast.Name):
                is_none_check = True
            if is_none_check:
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and sub.func.attr == "add":
                        if any(k in dotted_name(sub.func.value).lower() for k in ("db", "session", "sess")):
                            has_add_in_none_if = True
    return has_select_read and has_add_in_none_if and has_commit


def _find_autobegin_tx_http_calls(
    func: ast.AsyncFunctionDef,
    mod_aliases: dict[str, str],
    sym_imports: dict[str, tuple[str, str]],
    lines: list[str],
    rel: str,
    explicit_begin_lines: set[int],
) -> list[str]:
    """Detect outbound HTTP calls sitting between a SQLAlchemy autobegin DB op and `db.commit()`."""
    events: list[tuple[int, str, str]] = []
    for sub in ast.walk(func):
        if not isinstance(sub, ast.Call) or sub.lineno in explicit_begin_lines or is_line_allowed(lines, sub.lineno):
            continue
        fname = dotted_name(sub.func)
        mod, attr = resolve_call(sub, mod_aliases, sym_imports)
        recv_low = dotted_name(sub.func.value).lower() if isinstance(sub.func, ast.Attribute) else ""

        if attr in {"commit", "rollback"} and any(k in recv_low for k in ("db", "session", "sess")):
            events.append((sub.lineno, attr, fname))
        elif attr in {"execute", "scalar", "scalars", "get", "add", "flush"} and any(
            k in recv_low for k in ("db", "session", "sess")
        ):
            events.append((sub.lineno, "db_op", fname))
        elif (mod in {"httpx", "requests", "aiohttp", "urllib.request"} and attr in TX_HTTP_METHODS | {"urlopen", "AsyncClient", "ClientSession"}) or (
            isinstance(sub.func, ast.Attribute)
            and attr in {"get", "post", "put", "patch", "delete", "request", "send_to_tokens", "send"}
            and any(h in recv_low for h in ("http", "client", "gateway", "stripe", "webhook", "fcm", "mailer", "notifier"))
        ):
            events.append((sub.lineno, "http", fname))

    events.sort(key=lambda e: e[0])
    in_tx = False
    pending_http: list[tuple[int, str]] = []
    hits: list[str] = []
    for lineno, kind, label in events:
        if kind == "db_op":
            in_tx = True
        elif kind == "http" and in_tx:
            pending_http.append((lineno, label))
        elif kind == "commit":
            for h_line, h_label in pending_http:
                hits.append(f"{rel}:{h_line} ({h_label} during autobegin tx)")
            pending_http.clear()
            in_tx = False
        elif kind == "rollback":
            pending_http.clear()
            in_tx = False
    return hits


def collect_project_exceptions(py_files: list[Path]) -> set[str]:
    classes: list[tuple[str, list[str]]] = []
    for path in py_files:
        try:
            tree = ast.parse("\n".join(read_lines(path)))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                bases = [dotted_name(b).split(".")[-1] for b in node.bases]
                classes.append((node.name, [b for b in bases if b]))
    found: set[str] = set()
    changed = True
    while changed:
        changed = False
        for name, bases in classes:
            if name in found:
                continue
            if any(b in found or b.endswith(_EXCEPTION_BASE_SUFFIXES) for b in bases):
                found.add(name)
                changed = True
    return found


def _handler_types(expr: ast.AST | None) -> list[str]:
    if expr is None:
        return []
    items = expr.elts if isinstance(expr, ast.Tuple) else [expr]
    return [dotted_name(e).split(".")[-1] for e in items]


def _extract_exception_var_names(tree: ast.AST, safe_exceptions: set[str] | None = None) -> set[str]:
    safe = safe_exceptions or set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.name:
            types = _handler_types(node.type)
            if types and all(t in safe for t in types):
                continue
            names.add(node.name)
    return names


def _expr_leaks_exception(node: ast.AST, exc_vars: set[str], tainted_vars: set[str] | None = None) -> bool:
    tainted = tainted_vars or set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id in tainted:
            return True
        if isinstance(sub, ast.Call):
            fname = dotted_name(sub.func)
            if fname in {"str", "repr"} and sub.args:
                arg0 = sub.args[0]
                if isinstance(arg0, ast.Name) and arg0.id in exc_vars:
                    return True
                if (
                    isinstance(arg0, ast.Attribute)
                    and isinstance(arg0.value, ast.Name)
                    and arg0.value.id in exc_vars
                    and arg0.attr in LEAKY_EXCEPTION_ATTRS
                ):
                    return True
            if fname.endswith(("format_exc", "format_exception", "print_exc")):
                return True
        elif isinstance(sub, ast.FormattedValue):
            val = sub.value
            if isinstance(val, ast.Name) and val.id in exc_vars:
                return True
            if (
                isinstance(val, ast.Attribute)
                and isinstance(val.value, ast.Name)
                and val.value.id in exc_vars
                and val.attr in LEAKY_EXCEPTION_ATTRS
            ):
                return True
        elif isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name) and sub.value.id in exc_vars:
            if sub.attr in LEAKY_EXCEPTION_ATTRS:
                return True
    return False


def _collect_tainted_leak_vars(func: ast.FunctionDef | ast.AsyncFunctionDef, exc_vars: set[str]) -> set[str]:
    tainted: set[str] = set()
    for sub in ast.walk(func):
        val: ast.AST | None = None
        targets: list[ast.AST] = []
        if isinstance(sub, ast.Assign):
            targets, val = sub.targets, sub.value
        elif isinstance(sub, ast.AnnAssign) and sub.value is not None:
            targets, val = [sub.target], sub.value
        if val is not None and _expr_leaks_exception(val, exc_vars, tainted):
            for t in targets:
                if isinstance(t, ast.Name):
                    tainted.add(t.id)
                elif isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name):
                    tainted.add(t.value.id)
    return tainted


def _is_pydantic_or_schema_annotation(ann: ast.AST | None) -> bool:
    if ann is None:
        return False
    raw = dotted_name(ann)
    if not raw:
        return False
    base = raw.split(".")[-1]
    if base in {"dict", "Dict", "Any", "object", "list", "List"}:
        if isinstance(ann, ast.Subscript):
            inner = dotted_name(ann.slice).split(".")[-1]
            if inner and inner[0].isupper() and inner not in {"Any", "Dict", "List"}:
                return True
        return False
    if base in NON_JSON_RESPONSE_CLASSES:
        return True
    return bool(base) and base[0].isupper()


def _check_dockerfile(root: Path) -> list[Finding]:
    findings: list[Finding] = []
    dockerfiles = [
        p for p in sorted(root.iterdir())
        if p.is_file() and (p.name == "Dockerfile" or p.name.startswith("Dockerfile."))
    ]
    if not dockerfiles:
        return findings

    root_locations: list[str] = []
    for df in dockerfiles:
        lines = read_lines(df)
        last_from_line = 0
        non_root_user = False
        for idx, raw in enumerate(lines, start=1):
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            upper = stripped.upper()
            if upper.startswith("FROM "):
                last_from_line = idx
                non_root_user = False
            elif upper.startswith("USER "):
                user_val = stripped.split(None, 1)[1].strip().split(":")[0].strip()
                if user_val.lower() not in {"root", "0", ""}:
                    non_root_user = True
                else:
                    non_root_user = False
        if last_from_line > 0 and not non_root_user:
            root_locations.append(f"{rel_posix(df, root)}:{last_from_line}")

    if root_locations:
        findings.append(
            Finding(
                id="docker-root-user",
                section="API Security & Ops",
                level="warning",
                title="Dockerfile runs container as root",
                detail=f"Final build stage has no non-root USER directive: {', '.join(root_locations)}.",
                fix="Create a dedicated system user (e.g. `adduser --disabled-password appuser`) and switch with `USER appuser` before CMD/ENTRYPOINT.",
                locations=root_locations,
            )
        )
    else:
        findings.append(
            Finding(
                id="docker-root-user-ok",
                section="API Security & Ops",
                level="ok",
                title="Dockerfile uses non-root user",
                detail="All inspected Dockerfiles set a non-root USER in their final stage.",
                fix="",
            )
        )
    return findings


def _rel_to_module_keys(rel: str) -> set[str]:
    p = Path(rel).with_suffix("")
    parts = [x for x in p.parts if x != "__init__"]
    if not parts:
        return set()
    keys = {".".join(parts), parts[-1]}
    if len(parts) >= 2:
        keys.add(".".join(parts[-2:]))
    return keys


def audit_project(root: Path, *, concurrency_only: bool = False) -> list[Finding]:
    root = root.resolve()
    py_files = iter_python_files(root)
    auth_aliases, rbac_aliases = collect_auth_aliases(py_files)
    db_aliases = collect_db_aliases(py_files)
    safe_exceptions = collect_project_exceptions(py_files) | CLIENT_FACING_EXCEPTIONS

    blocking_calls: list[str] = []
    rmw_suspects: list[str] = []
    insert_race_suspects: list[str] = []
    missing_idempotency: list[str] = []
    global_state_locs: list[str] = []
    limiter_calls: list[str] = []
    has_slowapi_middleware = False
    has_limiter_decorator = False

    missing_expire_on_commit: list[str] = []
    missing_lazy_raise: list[str] = []
    async_lazy_rel_locs: list[str] = []
    bg_task_db_locs: list[str] = []
    tx_http_locs: list[str] = []
    engine_missing_critical: list[str] = []
    engine_missing_pool: list[str] = []
    unindexed_fk_locs: list[str] = []

    missing_response_model: list[str] = []
    unbounded_limits: list[str] = []
    unbounded_uploads: list[str] = []
    idor_no_auth: list[str] = []
    idor_no_owner: list[str] = []
    unsafe_cors_locs: list[str] = []
    settings_cors_wildcards: list[str] = []
    settings_wildcard_fields: set[str] = set()
    raw_exc_leaks: list[str] = []
    missing_http_timeout: list[str] = []
    readyz_no_503_locs: list[str] = []

    has_fastapi_routes = False
    has_fastapi_app = False
    has_db_engine = False
    has_lifespan_or_shutdown = False
    has_engine_dispose = False
    has_liveness = False
    has_readiness = False
    readiness_checks_db = False
    generic_health_locs: list[str] = []

    # Pass 1: parse all files, identify CLI/seed files, ORM relationships, BaseSettings CORS wildcards, and sync blocking helpers
    parsed_files: list[tuple[Path, str, list[str], ast.Module, bool]] = []
    file_blocking_helpers: dict[str, dict[str, str]] = {}
    module_blocking_helpers: dict[str, dict[str, str]] = {}
    orm_lazy_rels: dict[str, set[str]] = {}

    for path in py_files:
        lines = read_lines(path)
        src = "\n".join(lines)
        try:
            tree = ast.parse(src, filename=str(path))
        except SyntaxError:
            continue
        rel = rel_posix(path, root)
        is_cli = is_cli_or_seed_file(rel, tree)
        parsed_files.append((path, rel, lines, tree, is_cli))

        mod_aliases, sym_imports = collect_imports(tree)

        # Collect BaseSettings wildcard CORS defaults and ORM lazy/raise relationships
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                if any(dotted_name(b).split(".")[-1] in {"BaseSettings", "Settings"} for b in node.bases):
                    for stmt in node.body:
                        tname = None
                        val = None
                        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                            tname, val = stmt.target.id, stmt.value
                        elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                            tname, val = stmt.targets[0].id, stmt.value
                        if tname and val is not None and "cors" in tname.lower() and "origin" in tname.lower():
                            if not is_line_allowed(lines, stmt.lineno) and _expr_contains_wildcard_origin(val):
                                settings_wildcard_fields.add(tname)
                                settings_cors_wildcards.append(f"{rel}:{stmt.lineno} ({node.name}.{tname})")
                if _is_orm_model_class(node):
                    for stmt in node.body:
                        col_name = None
                        call = None
                        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name) and isinstance(stmt.value, ast.Call):
                            col_name, call = stmt.targets[0].id, stmt.value
                        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and isinstance(stmt.value, ast.Call):
                            col_name, call = stmt.target.id, stmt.value
                        if col_name and call is not None and dotted_name(call.func).split(".")[-1] == "relationship":
                            lazy_val = const_str(get_kwarg(call, "lazy"))
                            if lazy_val not in EAGER_RELATIONSHIP_LAZY_MODES:
                                orm_lazy_rels.setdefault(node.name, set()).add(col_name)

        # Collect project sync helpers containing direct blocking calls (2-pass call-graph)
        if not is_cli:
            helpers_here: dict[str, str] = {}
            for stmt in tree.body:
                if isinstance(stmt, ast.FunctionDef) and extract_route_info(stmt) is None:
                    for sub in ast.walk(stmt):
                        if isinstance(sub, ast.Call):
                            lbl = _direct_blocking_call_label(sub, mod_aliases, sym_imports, set(), include_disk_io=False)
                            if lbl:
                                helpers_here[stmt.name] = lbl
                                break
            if helpers_here:
                file_blocking_helpers[rel] = helpers_here
                for mkey in _rel_to_module_keys(rel):
                    module_blocking_helpers.setdefault(mkey, {}).update(helpers_here)

    # Pass 2: full AST audit
    for _path, rel, lines, tree, is_cli in parsed_files:
        mod_aliases, sym_imports = collect_imports(tree)
        router_auth_vars, router_rbac_vars = collect_router_auth_vars(tree)
        router_prefixes = collect_router_prefixes(tree)
        dict_vars = _collect_dict_vars(tree)
        has_connect_timeout_listener = _has_connect_event_stmt_timeout(tree)

        module_var_exprs: dict[str, ast.AST] = {}
        module_mutables: dict[str, int] = {}
        mutable_annotations: dict[str, str] = {}
        for stmt in tree.body:
            target_name: str | None = None
            val: ast.AST | None = None
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                target_name = stmt.targets[0].id
                val = stmt.value
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                target_name = stmt.target.id
                val = stmt.value
            if not target_name or val is None:
                continue
            module_var_exprs[target_name] = val
            if is_line_allowed(lines, stmt.lineno):
                continue
            is_mutable_ctor = isinstance(val, (ast.Dict, ast.List, ast.Set))
            if isinstance(val, ast.Call):
                cname = dotted_name(val.func).split(".")[-1]
                if cname in {"dict", "list", "set", "defaultdict", "Counter", "deque", "TTLCache", "LRUCache"}:
                    is_mutable_ctor = True
            if is_mutable_ctor:
                module_mutables[target_name] = stmt.lineno
                if isinstance(stmt, ast.AnnAssign):
                    mutable_annotations[target_name] = ast.unparse(stmt.annotation) if hasattr(ast, "unparse") else ""

        mutated_globals: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Global):
                        mutated_globals.update(sub.names)
                    elif isinstance(sub, ast.Subscript) and isinstance(sub.ctx, (ast.Store, ast.Del)):
                        if isinstance(sub.value, ast.Name) and sub.value.id in module_mutables:
                            mutated_globals.add(sub.value.id)
                    elif isinstance(sub, ast.AugAssign) and isinstance(sub.target, ast.Subscript):
                        if isinstance(sub.target.value, ast.Name) and sub.target.value.id in module_mutables:
                            mutated_globals.add(sub.target.value.id)
                    elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                        if isinstance(sub.func.value, ast.Name) and sub.func.value.id in module_mutables:
                            if sub.func.attr in {"append", "extend", "insert", "pop", "remove", "clear", "add", "update", "setdefault", "discard"}:
                                mutated_globals.add(sub.func.value.id)

        for var_name, lineno in module_mutables.items():
            low = var_name.lower()
            is_hinted = any(h in low for h in GLOBAL_STATE_HINTS)
            if _is_harmless_process_cache(var_name, mutable_annotations.get(var_name, "")):
                continue
            if var_name in mutated_globals or is_hinted:
                if var_name.isupper() and var_name not in mutated_globals and not any(
                    k in low for k in ("cache", "rate_limit", "limiter", "session", "store", "in_memory")
                ):
                    continue
                global_state_locs.append(f"{rel}:{lineno} ({var_name})")

        # Collect lines inside explicit `with db.begin():` so autobegin scanner doesn't duplicate them
        explicit_begin_lines: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.AsyncWith, ast.With)):
                for item in node.items:
                    ctx = item.context_expr
                    if isinstance(ctx, ast.Call) and dotted_name(ctx.func).endswith(("begin", "begin_nested")):
                        for sub in ast.walk(node):
                            if hasattr(sub, "lineno"):
                                explicit_begin_lines.add(sub.lineno)

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fname = dotted_name(node.func)
                base_fname = fname.split(".")[-1]

                # Track FastAPI app & lifespan / dispose
                if base_fname == "FastAPI":
                    has_fastapi_app = True
                    if get_kwarg(node, "lifespan") is not None:
                        has_lifespan_or_shutdown = True
                if base_fname == "on_event" and node.args and const_str(node.args[0]) == "shutdown":
                    has_lifespan_or_shutdown = True
                if base_fname == "dispose":
                    has_engine_dispose = True

                # Track slowapi Limiter / middleware / .limit()
                if base_fname == "Limiter" and not is_line_allowed(lines, node.lineno):
                    limiter_calls.append(f"{rel}:{node.lineno}")
                    storage_kw = get_kwarg(node, "storage_uri")
                    storage_val = const_str(storage_kw)
                    if storage_kw is None or (storage_val is not None and storage_val.startswith("memory://")):
                        global_state_locs.append(f"{rel}:{node.lineno} (Limiter in-memory storage)")
                if base_fname == "add_middleware" and node.args and dotted_name(node.args[0]).endswith("SlowAPIMiddleware"):
                    has_slowapi_middleware = True

                if base_fname == "async_sessionmaker" or (
                    base_fname == "sessionmaker" and "AsyncSession" in dotted_name(get_kwarg(node, "class_"))
                ):
                    if not is_line_allowed(lines, node.lineno):
                        eoc = get_kwarg(node, "expire_on_commit")
                        if const_bool(eoc) is not False:
                            missing_expire_on_commit.append(f"{rel}:{node.lineno}")

                if base_fname in {"create_async_engine", "create_engine"} and not is_line_allowed(lines, node.lineno):
                    first_arg_str = const_str(node.args[0]) if node.args else ""
                    if first_arg_str and first_arg_str.startswith("sqlite"):
                        continue
                    has_db_engine = True
                    ekws = _resolved_engine_kwargs(node, dict_vars)
                    pre_ping = const_bool(ekws.get("pool_pre_ping"))
                    poolclass = dotted_name(ekws.get("poolclass"))
                    uses_null_pool = poolclass.endswith("NullPool")
                    has_pool_size = "pool_size" in ekws
                    has_max_overflow = "max_overflow" in ekws
                    connect_args = ekws.get("connect_args")
                    has_url_timeout = bool(first_arg_str and _options_str_has_active_stmt_timeout(first_arg_str))
                    has_stmt_timeout = (
                        has_connect_timeout_listener
                        or has_url_timeout
                        or _dict_node_has_active_stmt_timeout(connect_args, dict_vars)
                    )

                    crit_missing: list[str] = []
                    if pre_ping is not True and not uses_null_pool:
                        crit_missing.append("pool_pre_ping=True")
                    if not has_stmt_timeout:
                        crit_missing.append("statement_timeout")
                    pool_missing: list[str] = []
                    if not uses_null_pool:
                        if not has_pool_size:
                            pool_missing.append("pool_size")
                        if not has_max_overflow:
                            pool_missing.append("max_overflow")

                    if crit_missing:
                        all_missing = crit_missing + pool_missing
                        engine_missing_critical.append(f"{rel}:{node.lineno} ({base_fname}: missing {', '.join(all_missing)})")
                    elif pool_missing:
                        engine_missing_pool.append(f"{rel}:{node.lineno} ({base_fname}: missing {', '.join(pool_missing)})")

                is_cors_call = (
                    (base_fname in {"add_middleware", "Middleware"} and node.args and dotted_name(node.args[0]).endswith("CORSMiddleware"))
                    or base_fname == "CORSMiddleware"
                )
                if is_cors_call:
                    if not is_line_allowed(lines, node.lineno):
                        ckws = _resolved_engine_kwargs(node, dict_vars)
                        origins = ckws.get("allow_origins")
                        creds = const_bool(ckws.get("allow_credentials"))
                        has_star = _origins_expr_allows_wildcard(origins, module_var_exprs, settings_wildcard_fields)
                        if has_star and creds is True:
                            unsafe_cors_locs.append(f"{rel}:{node.lineno}")

                mod, attr = resolve_call(node, mod_aliases, sym_imports)
                if not is_line_allowed(lines, node.lineno):
                    is_standalone_http = (
                        (mod == "requests" and attr in {"get", "post", "put", "patch", "delete", "head", "options", "request"})
                        or (mod == "httpx" and attr in {"get", "post", "put", "patch", "delete", "head", "options", "request", "AsyncClient", "Client"})
                        or (mod == "urllib.request" and attr == "urlopen")
                    )
                    if is_standalone_http:
                        t_kw = get_kwarg(node, "timeout")
                        has_pos_timeout = (mod == "urllib.request" and len(node.args) >= 3)
                        explicit_none = isinstance(t_kw, ast.Constant) and t_kw.value is None
                        missing = explicit_none if mod == "httpx" else t_kw is None or explicit_none
                        if not has_pos_timeout and missing:
                            missing_http_timeout.append(f"{rel}:{node.lineno} ({mod}.{attr})")

            if isinstance(node, ast.ClassDef) and _is_orm_model_class(node):
                table_indexed = _extract_table_indexed_cols(node)
                for stmt in node.body:
                    col_name: str | None = None
                    call: ast.Call | None = None
                    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name) and isinstance(stmt.value, ast.Call):
                        col_name = stmt.targets[0].id
                        call = stmt.value
                    elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and isinstance(stmt.value, ast.Call):
                        col_name = stmt.target.id
                        call = stmt.value
                    if call is None or is_line_allowed(lines, call.lineno):
                        continue
                    cname = dotted_name(call.func).split(".")[-1]
                    if cname == "relationship":
                        lazy_val = const_str(get_kwarg(call, "lazy"))
                        if lazy_val not in {"raise", "raise_on_sql", "selectin", "joined", "noload", "write_only"}:
                            missing_lazy_raise.append(f"{rel}:{call.lineno} ({node.name}.{col_name})")
                    if cname in {"Column", "mapped_column"}:
                        has_fk = any(
                            isinstance(sub, ast.Call) and dotted_name(sub.func).split(".")[-1] == "ForeignKey"
                            for sub in call.args
                        )
                        if has_fk:
                            is_indexed = (
                                const_bool(get_kwarg(call, "index")) is True
                                or const_bool(get_kwarg(call, "unique")) is True
                                or const_bool(get_kwarg(call, "primary_key")) is True
                                or (col_name in table_indexed)
                            )
                            if not is_indexed:
                                unindexed_fk_locs.append(f"{rel}:{call.lineno} ({node.name}.{col_name})")

            if isinstance(node, (ast.AsyncWith, ast.With)):
                is_db_begin = False
                for item in node.items:
                    ctx = item.context_expr
                    if isinstance(ctx, ast.Call) and dotted_name(ctx.func).endswith(("begin", "begin_nested")):
                        is_db_begin = True
                if is_db_begin:
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Call) and not is_line_allowed(lines, sub.lineno):
                            mod, attr = resolve_call(sub, mod_aliases, sym_imports)
                            if (mod in {"httpx", "requests", "aiohttp", "urllib.request"} and attr in TX_HTTP_METHODS | {"urlopen", "AsyncClient", "ClientSession"}) or (
                                isinstance(sub.func, ast.Attribute)
                                and attr in {"get", "post", "put", "patch", "delete", "request"}
                                and any(h in dotted_name(sub.func.value).lower() for h in ("http", "client", "gateway", "stripe", "webhook"))
                            ):
                                tx_http_locs.append(f"{rel}:{sub.lineno} ({dotted_name(sub.func)})")

            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                # Track @limiter.limit(...) decorators
                for dec in node.decorator_list:
                    if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr == "limit":
                        has_limiter_decorator = True

                # Blocking calls inside async def (skipped in standalone CLI/seed scripts)
                if isinstance(node, ast.AsyncFunctionDef) and not is_cli:
                    sync_session_params: set[str] = set()
                    for arg, _def in _function_param_defaults(node):
                        ann_base = dotted_name(arg.annotation).split(".")[-1]
                        if ann_base == "Session":
                            sync_session_params.add(arg.arg)
                    for sp in sync_session_params:
                        if not is_line_allowed(lines, node.lineno):
                            blocking_calls.append(f"{rel}:{node.lineno} (sync SQLAlchemy Session '{sp}' in async def {node.name})")

                    local_helpers = file_blocking_helpers.get(rel, {})
                    for sub in iter_body_without_nested_sync_defs(node):
                        if isinstance(sub, ast.Call) and not is_line_allowed(lines, sub.lineno):
                            blocked_label = _direct_blocking_call_label(sub, mod_aliases, sym_imports, sync_session_params)
                            if not blocked_label:
                                # 2-pass project helper check (same file or imported project module)
                                if isinstance(sub.func, ast.Name):
                                    fn_name = sub.func.id
                                    if fn_name in local_helpers:
                                        blocked_label = f"{fn_name} -> {local_helpers[fn_name]}"
                                    elif fn_name in sym_imports:
                                        src_mod, orig_sym = sym_imports[fn_name]
                                        if src_mod in module_blocking_helpers and orig_sym in module_blocking_helpers[src_mod]:
                                            blocked_label = f"{fn_name} -> {module_blocking_helpers[src_mod][orig_sym]}"
                                elif isinstance(sub.func, ast.Attribute) and isinstance(sub.func.value, ast.Name):
                                    recv_id = sub.func.value.id
                                    attr_name = sub.func.attr
                                    resolved_mod = mod_aliases.get(recv_id, "")
                                    if not resolved_mod and recv_id in sym_imports:
                                        smod, ssym = sym_imports[recv_id]
                                        resolved_mod = f"{smod}.{ssym}" if smod else ssym
                                    if resolved_mod in module_blocking_helpers and attr_name in module_blocking_helpers[resolved_mod]:
                                        blocked_label = f"{recv_id}.{attr_name} -> {module_blocking_helpers[resolved_mod][attr_name]}"
                            if blocked_label:
                                blocking_calls.append(f"{rel}:{sub.lineno} ({blocked_label} in async def {node.name})")

                    # Autobegin implicit transaction HTTP check
                    tx_http_locs.extend(
                        _find_autobegin_tx_http_calls(node, mod_aliases, sym_imports, lines, rel, explicit_begin_lines)
                    )

                    # Async lazy/raise relationship access without eager loading (MissingGreenlet)
                    if orm_lazy_rels:
                        async_lazy_rel_locs.extend(
                            _find_async_lazy_rel_accesses(node, orm_lazy_rels, lines, rel)
                        )

                # RMW & check-then-insert race checks
                if not is_line_allowed(lines, node.lineno):
                    if _check_rmw_in_function(node):
                        rmw_suspects.append(f"{rel}:{node.lineno} ({node.name})")
                    elif extract_route_info(node, router_prefixes) is not None and _check_insert_race_in_function(node):
                        insert_race_suspects.append(f"{rel}:{node.lineno} ({node.name})")

                handler_decs = [
                    d for d in node.decorator_list
                    if isinstance(d, ast.Call) and dotted_name(d.func).endswith("exception_handler")
                ]
                is_exc_handler = bool(handler_decs)
                exc_vars = _extract_exception_var_names(node, safe_exceptions)
                if is_exc_handler and len(node.args.args) >= 2:
                    handled = [t for d in handler_decs for t in _handler_types(d.args[0] if d.args else None)]
                    if not handled or not all(t in safe_exceptions for t in handled):
                        exc_vars.add(node.args.args[1].arg)
                if exc_vars:
                    tainted_vars = _collect_tainted_leak_vars(node, exc_vars)
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Call) and not is_line_allowed(lines, sub.lineno):
                            cname = dotted_name(sub.func).split(".")[-1]
                            if cname in {"JSONResponse", "PlainTextResponse", "HTMLResponse", "HTTPException"}:
                                if _expr_leaks_exception(sub, exc_vars, tainted_vars):
                                    raw_exc_leaks.append(f"{rel}:{sub.lineno} ({cname} in {node.name})")
                        elif isinstance(sub, ast.Return) and sub.value is not None and not is_line_allowed(lines, sub.lineno):
                            if is_exc_handler or extract_route_info(node, router_prefixes) is not None:
                                if _expr_leaks_exception(sub.value, exc_vars, tainted_vars):
                                    raw_exc_leaks.append(f"{rel}:{sub.lineno} (return in {node.name})")

                route = extract_route_info(node, router_prefixes)
                if route is not None:
                    has_fastapi_routes = True
                    method, route_path, dec_call = route
                    norm_path = route_path.rstrip("/") or "/"

                    if _health_path_matches(norm_path, HEALTH_LIVENESS_PATHS):
                        has_liveness = True
                    elif _health_path_matches(norm_path, HEALTH_READINESS_PATHS):
                        has_readiness = True
                        body_src = ast.dump(node)
                        if any(k in body_src for k in ("execute", "SELECT 1", "select 1", "ping", "connect")):
                            readiness_checks_db = True
                            if not is_line_allowed(lines, node.lineno):
                                has_try_or_503 = any(isinstance(s, ast.Try) for s in ast.walk(node)) or "503" in body_src
                                if not has_try_or_503:
                                    readyz_no_503_locs.append(f"{rel}:{node.lineno} ({norm_path})")
                    elif _health_path_matches(norm_path, HEALTH_GENERIC_PATHS, generic=True):
                        generic_health_locs.append(f"{rel}:{node.lineno} ({norm_path})")

                    param_pairs = _function_param_defaults(node)
                    db_params: set[str] = set()
                    bg_params: set[str] = set()
                    upload_params: set[str] = set()
                    has_auth_dep = False
                    has_rbac_dep = False

                    if isinstance(dec_call.func, ast.Attribute) and isinstance(dec_call.func.value, ast.Name):
                        if dec_call.func.value.id in router_auth_vars:
                            has_auth_dep = True
                        if dec_call.func.value.id in router_rbac_vars:
                            has_rbac_dep = True
                    dec_deps = get_kwarg(dec_call, "dependencies")
                    if dec_deps and _expr_has_auth_hint(dec_deps):
                        has_auth_dep = True
                        if _expr_has_rbac_hint(dec_deps):
                            has_rbac_dep = True

                    for arg, default in param_pairs:
                        ann_name = dotted_name(arg.annotation)
                        ann_base = ann_name.split(".")[-1]
                        if ann_base == "UploadFile":
                            upload_params.add(arg.arg)
                        if ann_name.endswith("BackgroundTasks") or arg.arg in {"background_tasks", "bg_tasks"}:
                            bg_params.add(arg.arg)
                        if (
                            ann_name.endswith(("AsyncSession", "Session"))
                            or ann_base in db_aliases
                            or (_has_depends_call(default) and any(k in dotted_name(default).lower() for k in ("db", "session", "uow", "veritabani")))
                        ):
                            db_params.add(arg.arg)
                        if (_has_depends_call(default) or _has_depends_call(arg.annotation)) and (
                            _expr_has_auth_hint(default or arg.annotation) or any(h in arg.arg.lower() for h in AUTH_DEPENDENCY_HINTS)
                        ):
                            has_auth_dep = True
                            if _expr_has_rbac_hint(default) or _expr_has_rbac_hint(arg.annotation) or any(h in arg.arg.lower() for h in RBAC_PRIVILEGED_HINTS):
                                has_rbac_dep = True
                        if ann_base in auth_aliases:
                            has_auth_dep = True
                            if ann_base in rbac_aliases or any(h in ann_base.lower() for h in RBAC_PRIVILEGED_HINTS):
                                has_rbac_dep = True
                        if (
                            method == "GET"
                            and not is_line_allowed(lines, node.lineno)
                            and _is_unbounded_limit_param(arg, default, node)
                        ):
                            unbounded_limits.append(f"{rel}:{node.lineno} ({method} {route_path or node.name}: {arg.arg})")

                    if upload_params:
                        for sub in ast.walk(node):
                            if (
                                isinstance(sub, ast.Call)
                                and isinstance(sub.func, ast.Attribute)
                                and sub.func.attr == "read"
                                and isinstance(sub.func.value, ast.Name)
                                and sub.func.value.id in upload_params
                                and not is_line_allowed(lines, sub.lineno)
                            ):
                                if len(sub.args) == 0 and get_kwarg(sub, "size") is None:
                                    unbounded_uploads.append(f"{rel}:{sub.lineno} ({sub.func.value.id}.read() in {node.name})")

                    if bg_params and db_params:
                        for sub in ast.walk(node):
                            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and sub.func.attr == "add_task":
                                if isinstance(sub.func.value, ast.Name) and sub.func.value.id in bg_params:
                                    if is_line_allowed(lines, sub.lineno):
                                        continue
                                    passed_args = list(sub.args) + [kw.value for kw in sub.keywords]
                                    for pa in passed_args:
                                        if isinstance(pa, ast.Name) and pa.id in db_params:
                                            bg_task_db_locs.append(f"{rel}:{sub.lineno} ({pa.id} -> {sub.func.value.id}.add_task)")

                    if method == "POST" and not is_line_allowed(lines, node.lineno):
                        combined = f"{route_path} {node.name}".lower()
                        if CRITICAL_POST_TOKEN_RE.search(combined):
                            if not _has_real_idempotency_usage(node):
                                missing_idempotency.append(f"{rel}:{node.lineno} (POST {route_path or node.name})")

                    if not is_line_allowed(lines, node.lineno):
                        status_kw = get_kwarg(dec_call, "status_code")
                        is_204 = const_int(status_kw) == 204 or "204" in dotted_name(status_kw)
                        resp_cls = dotted_name(get_kwarg(dec_call, "response_class")).split(".")[-1]
                        is_health = (
                            _health_path_matches(norm_path, HEALTH_LIVENESS_PATHS | HEALTH_READINESS_PATHS)
                            or _health_path_matches(norm_path, HEALTH_GENERIC_PATHS | {"/metrics"}, generic=True)
                        )
                        has_resp_model = get_kwarg(dec_call, "response_model") is not None
                        if not is_204 and resp_cls not in NON_JSON_RESPONSE_CLASSES and not is_health:
                            if not has_resp_model and not _is_pydantic_or_schema_annotation(node.returns):
                                missing_response_model.append(f"{rel}:{node.lineno} ({method} {route_path or node.name})")

                    if method in {"GET", "PUT", "PATCH", "DELETE"} and re.search(r"\{[^}]*id[^}]*\}", route_path, re.IGNORECASE):
                        if not is_line_allowed(lines, node.lineno):
                            if not has_auth_dep:
                                idor_no_auth.append(f"{rel}:{node.lineno} ({method} {route_path})")
                            elif not has_rbac_dep:
                                body_text = "".join(ast.dump(s) for s in node.body).lower()
                                has_ownership = any(h in body_text for h in OWNERSHIP_HINTS)
                                if not has_ownership:
                                    idor_no_owner.append(f"{rel}:{node.lineno} ({method} {route_path})")

    def _dedup(items: list[str]) -> list[str]:
        return list(dict.fromkeys(items))

    tx_http_locs = _dedup(tx_http_locs)
    blocking_calls = _dedup(blocking_calls)
    global_state_locs = _dedup(global_state_locs)
    async_lazy_rel_locs = _dedup(async_lazy_rel_locs)

    findings: list[Finding] = []

    if blocking_calls:
        findings.append(
            Finding(
                id="async-blocking-call",
                section="Concurrency & Event Loop",
                level="blocking",
                title="Blocking synchronous call inside async def",
                detail=f"Synchronous I/O or CPU-heavy calls inside async coroutines stall the event loop for all concurrent users: {', '.join(blocking_calls)}.",
                fix="Replace with async equivalents (`httpx.AsyncClient`, `asyncio.sleep`) or offload via `await asyncio.to_thread(...)`, or change the route to sync `def`.",
                locations=blocking_calls,
            )
        )
    else:
        findings.append(
            Finding(
                id="async-blocking-call-ok",
                section="Concurrency & Event Loop",
                level="ok",
                title="No blocking synchronous calls inside async def",
                detail="All inspected `async def` functions are free of blocking `requests`, `time.sleep`, sync DB, or sync crypto calls.",
                fix="",
            )
        )

    if rmw_suspects:
        findings.append(
            Finding(
                id="rmw-race-condition",
                section="Concurrency & Event Loop",
                level="warning",
                title="Potential Read-Modify-Write race condition",
                detail=f"SELECT -> Python if-check -> UPDATE/commit without `with_for_update()`, atomic conditional `UPDATE ... WHERE`, or `IntegrityError` handling: {', '.join(rmw_suspects)}.",
                fix="Lock the row with `.with_for_update()` inside a transaction, use an atomic `UPDATE ... WHERE balance >= :amount`, or enforce a PostgreSQL `CHECK`/`UNIQUE` constraint and handle `IntegrityError`.",
                locations=rmw_suspects,
            )
        )

    if insert_race_suspects:
        findings.append(
            Finding(
                id="check-then-insert-race",
                section="Concurrency & Event Loop",
                level="warning",
                title="Potential check-then-insert race condition",
                detail=f"`SELECT -> if None: db.add(...) -> commit()` without `IntegrityError` handling or `ON CONFLICT` can raise 500 or insert duplicates under concurrent requests: {', '.join(insert_race_suspects)}.",
                fix="Enforce a PostgreSQL `UNIQUE` constraint and either catch `IntegrityError` (rollback + fetch existing) or use `insert(...).on_conflict_do_nothing()`.",
                locations=insert_race_suspects,
            )
        )

    if missing_idempotency:
        findings.append(
            Finding(
                id="post-missing-idempotency",
                section="Concurrency & Event Loop",
                level="warning",
                title="Critical POST endpoint without idempotency protection",
                detail=f"State-changing creation/payment/booking POST handlers show no real `Idempotency-Key` or unique-conflict handling (double-click risk): {', '.join(missing_idempotency)}.",
                fix="Accept an `Idempotency-Key` header backed by a per-user PostgreSQL `UniqueConstraint` and handle `IntegrityError` safely.",
                locations=missing_idempotency,
            )
        )

    if global_state_locs:
        findings.append(
            Finding(
                id="global-mutable-state",
                section="Concurrency & Event Loop",
                level="warning",
                title="Module-level mutable global state (multi-worker unsafe)",
                detail=f"In-memory module globals diverge across `--workers > 1` processes and leak memory: {', '.join(global_state_locs)}.",
                fix="Move shared caches, rate limiters (`storage_uri='redis://...'`), and session state to Redis or PostgreSQL.",
                locations=global_state_locs,
            )
        )

    if limiter_calls and not (has_slowapi_middleware or has_limiter_decorator):
        findings.append(
            Finding(
                id="inactive-rate-limiter",
                section="Concurrency & Event Loop",
                level="warning",
                title="Configured rate limiter is not active",
                detail=f"`Limiter(...)` is instantiated ({', '.join(limiter_calls)}) but neither `SlowAPIMiddleware` nor `@limiter.limit(...)` is applied.",
                fix="Attach `SlowAPIMiddleware` (with `default_limits`) or decorate sensitive routes with `@limiter.limit(...)`.",
                locations=limiter_calls,
            )
        )

    if bg_task_db_locs:
        findings.append(
            Finding(
                id="bg-task-db-session",
                section="PostgreSQL & SQLAlchemy 2.0",
                level="blocking",
                title="Request DB session passed to BackgroundTasks",
                detail=f"`Depends(get_db)` closes the session when the response finishes, causing `Session is closed` errors in background tasks: {', '.join(bg_task_db_locs)}.",
                fix="Pass only primitive IDs to `background_tasks.add_task(...)` and open a fresh `async with async_session_maker() as db:` inside the background function.",
                locations=bg_task_db_locs,
            )
        )

    if tx_http_locs:
        findings.append(
            Finding(
                id="http-inside-db-tx",
                section="PostgreSQL & SQLAlchemy 2.0",
                level="warning",
                title="External HTTP call inside open DB transaction",
                detail=f"Holding a PostgreSQL transaction open across network calls exhausts the connection pool and holds row locks: {', '.join(tx_http_locs)}.",
                fix="Complete external HTTP calls before starting DB queries/transactions, or commit first and use the transactional outbox pattern.",
                locations=tx_http_locs,
            )
        )

    if concurrency_only:
        return findings

    if missing_expire_on_commit:
        findings.append(
            Finding(
                id="sessionmaker-expire-on-commit",
                section="PostgreSQL & SQLAlchemy 2.0",
                level="blocking",
                title="async_sessionmaker missing expire_on_commit=False",
                detail=f"Default `expire_on_commit=True` triggers implicit lazy IO (`MissingGreenlet`) when reading attributes after `commit()`: {', '.join(missing_expire_on_commit)}.",
                fix="Configure `async_sessionmaker(engine, expire_on_commit=False)`.",
                locations=missing_expire_on_commit,
            )
        )

    if missing_lazy_raise:
        findings.append(
            Finding(
                id="relationship-missing-lazy-raise",
                section="PostgreSQL & SQLAlchemy 2.0",
                level="warning",
                title="SQLAlchemy relationship missing lazy=\"raise\" or eager strategy",
                detail=f"Default lazy loading causes hidden N+1 queries and `MissingGreenlet` crashes in async SQLAlchemy: {', '.join(missing_lazy_raise)}.",
                fix="Set `lazy=\"raise\"` on relationships and load explicitly per query with `selectinload(...)` or `joinedload(...)`.",
                locations=missing_lazy_raise,
            )
        )

    if async_lazy_rel_locs:
        findings.append(
            Finding(
                id="async-lazy-relationship-access",
                section="PostgreSQL & SQLAlchemy 2.0",
                level="warning",
                title="Async query accesses lazy relationship without eager loading",
                detail=f"Accessing a SQLAlchemy `relationship()` on a queried ORM object without `selectinload`/`joinedload` raises `MissingGreenlet` (or `InvalidRequestError` with `lazy='raise'`) at runtime: {', '.join(async_lazy_rel_locs)}.",
                fix="Eager-load the relationship in the query with `.options(selectinload(Model.rel))` or `.options(joinedload(Model.rel))`, or load explicitly via `await obj.awaitable_attrs.<rel>` / `await db.refresh(obj, ['<rel>'])`.",
                locations=async_lazy_rel_locs,
            )
        )

    if engine_missing_critical:
        findings.append(
            Finding(
                id="async-engine-pool-config",
                section="PostgreSQL & SQLAlchemy 2.0",
                level="warning",
                title="Database engine missing pool_pre_ping or statement_timeout",
                detail=f"Database engine lacks production resilience settings (without a non-zero PostgreSQL `statement_timeout`, a single slow unindexed query can hold connections until the pool is exhausted): {', '.join(engine_missing_critical)}.",
                fix="Set `pool_pre_ping=True`, explicit `pool_size` / `max_overflow`, and `connect_args={\"server_settings\": {\"statement_timeout\": \"30000\"}}` (or `command_timeout`). Never leave `statement_timeout` unset or `0`.",
                locations=engine_missing_critical,
            )
        )
    elif engine_missing_pool:
        findings.append(
            Finding(
                id="async-engine-pool-sizing",
                section="PostgreSQL & SQLAlchemy 2.0",
                level="warning",
                title="Database engine missing explicit pool_size / max_overflow",
                detail=f"Default pool sizing may not match worker count and PostgreSQL `max_connections`: {', '.join(engine_missing_pool)}.",
                fix="Set explicit `pool_size` and `max_overflow` sized to `(workers * (pool_size + max_overflow)) < max_connections`.",
                locations=engine_missing_pool,
            )
        )

    if unindexed_fk_locs:
        findings.append(
            Finding(
                id="unindexed-foreign-key",
                section="PostgreSQL & SQLAlchemy 2.0",
                level="warning",
                title="ForeignKey column without index=True",
                detail=f"PostgreSQL does not auto-index Foreign Keys, causing sequential scans and lock contention on parent DELETE/UPDATE: {', '.join(unindexed_fk_locs)}.",
                fix="Add `index=True` on the ForeignKey column or include it as the leading column of a composite `Index(...)` in `__table_args__`.",
                locations=unindexed_fk_locs,
            )
        )

    if missing_response_model:
        findings.append(
            Finding(
                id="missing-response-model",
                section="API Security & Ops",
                level="warning",
                title="Endpoint missing response_model",
                detail=f"Routes without `response_model` (or a Pydantic return schema) risk leaking sensitive ORM fields such as password hashes or internal flags: {', '.join(missing_response_model)}.",
                fix="Declare an explicit Pydantic output schema via `response_model=MyResponse` or a typed return annotation `-> MyResponse`.",
                locations=missing_response_model,
            )
        )

    if unbounded_limits:
        findings.append(
            Finding(
                id="unbounded-page-size",
                section="API Security & Ops",
                level="warning",
                title="List endpoint page size has no upper bound",
                detail=f"A client can send `?limit=1000000` and make one request load the whole table into memory: {', '.join(unbounded_limits)}.",
                fix="Cap it in the signature, e.g. `limit: int = Query(50, ge=1, le=200)`, or clamp it with `min(limit, 200)`.",
                locations=unbounded_limits,
            )
        )

    if unbounded_uploads:
        findings.append(
            Finding(
                id="unbounded-upload-read",
                section="API Security & Ops",
                level="warning",
                title="Unbounded UploadFile.read() loads entire upload into memory",
                detail=f"Calling `await file.read()` without a size limit allows a single large upload to OOM the worker: {', '.join(unbounded_uploads)}.",
                fix="Stream uploads in fixed chunks (`await file.read(1024 * 1024)`) and enforce a maximum byte limit.",
                locations=unbounded_uploads,
            )
        )

    if idor_no_auth:
        findings.append(
            Finding(
                id="idor-missing-auth",
                section="API Security & Ops",
                level="blocking",
                title="Unauthenticated /{id} endpoint (IDOR risk)",
                detail=f"Object-level route has no authentication dependency (`Depends`): {', '.join(idor_no_auth)}.",
                fix="Require an authenticated user via `Depends(get_current_user)` (or router-level auth dependency) and scope queries to the caller.",
                locations=idor_no_auth,
            )
        )

    if idor_no_owner:
        findings.append(
            Finding(
                id="idor-missing-ownership",
                section="API Security & Ops",
                level="warning",
                title="/{id} endpoint missing ownership filter (IDOR check)",
                detail=f"Authenticated object-level route does not visibly filter by `current_user` / `owner_id` / `tenant_id`: {', '.join(idor_no_owner)}.",
                fix="Verify authorization in the query (e.g. `.where(Item.id == item_id, Item.owner_id == current_user.id)`) or explicit policy check.",
                locations=idor_no_owner,
            )
        )

    if unsafe_cors_locs:
        findings.append(
            Finding(
                id="unsafe-cors-wildcard",
                section="API Security & Ops",
                level="blocking",
                title="Unsafe CORS: allow_origins=['*'] with allow_credentials=True",
                detail=f"Browsers reject wildcard origin `*` combined with `allow_credentials=True` per the Fetch spec, silently breaking auth in production even when local `curl` tests pass: {', '.join(unsafe_cors_locs)}.",
                fix="Specify an explicit allowlist of trusted origins from environment configuration when `allow_credentials=True`.",
                locations=unsafe_cors_locs,
            )
        )
    elif settings_cors_wildcards:
        findings.append(
            Finding(
                id="settings-cors-wildcard",
                section="API Security & Ops",
                level="warning",
                title="BaseSettings defaults CORS origins to wildcard '*'",
                detail=f"CORS origins default to `*` in settings: {', '.join(settings_cors_wildcards)}.",
                fix="Default to an empty list `[]` or explicit local origin and require production origins via environment variables.",
                locations=settings_cors_wildcards,
            )
        )

    if raw_exc_leaks:
        findings.append(
            Finding(
                id="raw-exception-leak",
                section="API Security & Ops",
                level="blocking",
                title="Raw exception or traceback returned to client",
                detail=f"Internal exception strings or stack traces leak SQL schemas, hostnames, and secrets: {', '.join(raw_exc_leaks)}.",
                fix="Log the full exception server-side (`logger.exception(...)`) and return a safe generic error payload with a correlation/request ID.",
                locations=raw_exc_leaks,
            )
        )

    if missing_http_timeout:
        findings.append(
            Finding(
                id="http-missing-timeout",
                section="API Security & Ops",
                level="blocking",
                title="Outbound HTTP call missing explicit timeout",
                detail=f"Unbounded outbound HTTP calls hang worker tasks indefinitely when upstream stalls: {', '.join(missing_http_timeout)}.",
                fix="Pass an explicit `timeout=httpx.Timeout(5.0, connect=2.0)` (or numeric seconds) on every outbound HTTP client/call.",
                locations=missing_http_timeout,
            )
        )

    if has_fastapi_routes:
        if has_liveness and has_readiness and readiness_checks_db:
            findings.append(
                Finding(
                    id="health-endpoints-ok",
                    section="API Security & Ops",
                    level="ok",
                    title="Separate /healthz (liveness) and /readyz (DB readiness) endpoints",
                    detail="Liveness and DB-verified readiness endpoints are both present.",
                    fix="",
                )
            )
        elif not has_liveness and not has_readiness and not generic_health_locs:
            findings.append(
                Finding(
                    id="missing-health-endpoints",
                    section="API Security & Ops",
                    level="warning",
                    title="Missing /healthz and /readyz health endpoints",
                    detail="No liveness (`/healthz`) or DB readiness (`/readyz`) endpoint was found for orchestrator probes.",
                    fix="Add lightweight `/healthz` (process alive, no DB call) and `/readyz` (executes `SELECT 1` against PostgreSQL and returns 503 on failure).",
                )
            )
        else:
            missing_parts = []
            if not has_liveness:
                missing_parts.append("/healthz (liveness)")
            if not has_readiness:
                missing_parts.append("/readyz (readiness)")
            elif not readiness_checks_db:
                missing_parts.append("DB connectivity check in /readyz")
            findings.append(
                Finding(
                    id="incomplete-health-separation",
                    section="API Security & Ops",
                    level="warning",
                    title="Health endpoints do not separate /healthz and DB-backed /readyz",
                    detail=f"Missing: {', '.join(missing_parts)}." + (f" Found generic health route(s): {', '.join(generic_health_locs)}." if generic_health_locs else ""),
                    fix="Keep `/healthz` dependency-free for container liveness restarts and `/readyz` executing `SELECT 1` for load-balancer traffic gating.",
                    locations=generic_health_locs,
                )
            )

    if readyz_no_503_locs:
        findings.append(
            Finding(
                id="readyz-missing-503",
                section="API Security & Ops",
                level="warning",
                title="/readyz endpoint does not return 503 on database failure",
                detail=f"Unhandled DB errors in readiness probes return 500 instead of 503 Service Unavailable: {', '.join(readyz_no_503_locs)}.",
                fix="Wrap the DB check in `try/except` and raise `HTTPException(status_code=503, detail='Database unavailable')`.",
                locations=readyz_no_503_locs,
            )
        )

    if has_fastapi_app and has_db_engine and not (has_lifespan_or_shutdown and has_engine_dispose):
        findings.append(
            Finding(
                id="missing-lifespan-dispose",
                section="API Security & Ops",
                level="warning",
                title="FastAPI app missing lifespan engine.dispose() shutdown hook",
                detail="Database engine connections are not explicitly disposed on graceful shutdown (`lifespan` + `await engine.dispose()`).",
                fix="Attach an `@asynccontextmanager async def lifespan(app): yield; await engine.dispose()` to `FastAPI(lifespan=lifespan)`.",
            )
        )

    findings.extend(_check_dockerfile(root))
    from extra_rules import audit_extra_rules
    findings.extend(audit_extra_rules(root))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AST audit for FastAPI + PostgreSQL + SQLAlchemy 2.0 projects")
    parser.add_argument("project", type=Path, help="Path to the FastAPI project root")
    parser.add_argument("--concurrency-only", action="store_true", help="Only run concurrency & transaction checks")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print findings as JSON")
    args = parser.parse_args(argv)

    if not args.project.exists():
        print(f"Error: project path does not exist: {args.project}", file=sys.stderr)
        return 2

    findings = audit_project(args.project, concurrency_only=args.concurrency_only)
    if args.as_json:
        print(json.dumps([f.to_dict() for f in findings], indent=2))
    else:
        for f in findings:
            icon = {"blocking": "❌", "warning": "⚠️", "manual": "📝", "ok": "✅"}.get(f.level, "•")
            print(f"{icon} [{f.section}] {f.title}: {f.detail}")

    has_blocking = any(f.level == "blocking" for f in findings)
    return 1 if has_blocking else 0


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
