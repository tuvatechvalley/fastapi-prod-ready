from __future__ import annotations

import ast
import os
from pathlib import Path
from typing import Any

SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        "node_modules",
        "build",
        "dist",
        "reports",
        "tools",
        "tests",
        "test",
        ".claude",
        ".cursor",
        ".agents",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    }
)

ROUTE_METHODS = frozenset(
    {"get", "post", "put", "patch", "delete", "options", "head", "api_route"}
)


def _iter_source_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")
        )
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        if rel_dir.startswith("alembic/versions") or "/alembic/versions" in rel_dir:
            continue
        for fname in sorted(filenames):
            if fname.endswith(".py"):
                found.append(Path(dirpath) / fname)
    return found


def _is_allowed(lines: list[str], lineno: int) -> bool:
    for idx in (lineno - 1, lineno - 2):
        if 0 <= idx < len(lines) and "prod-ready:allow" in lines[idx]:
            return True
    return False


def _has_route_decorator(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if isinstance(target, ast.Attribute) and target.attr in ROUTE_METHODS:
            return True
    return False


def _walk_own_body(node: ast.AST) -> list[ast.Call]:
    calls: list[ast.Call] = []
    stack: list[ast.AST] = list(getattr(node, "body", []))
    while stack:
        current = stack.pop()
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(current, ast.Call):
            calls.append(current)
        stack.extend(ast.iter_child_nodes(current))
    return calls


def _collect_imports(tree: ast.AST) -> tuple[set[str], set[str], set[str], set[str]]:
    httpx_mods: set[str] = set()
    httpx_clients: set[str] = set()
    slowapi_mods: set[str] = set()
    slowapi_limiters: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if alias.name == "httpx":
                    httpx_mods.add(bound)
                elif alias.name == "slowapi":
                    slowapi_mods.add(bound)
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "httpx" or node.module.startswith("httpx."):
                for alias in node.names:
                    if alias.name in {"AsyncClient", "Client"}:
                        httpx_clients.add(alias.asname or alias.name)
            elif node.module == "slowapi" or node.module.startswith("slowapi."):
                for alias in node.names:
                    if alias.name == "Limiter":
                        slowapi_limiters.add(alias.asname or alias.name)

    return httpx_mods, httpx_clients, slowapi_mods, slowapi_limiters


def _is_httpx_client_call(
    call: ast.Call, httpx_mods: set[str], httpx_clients: set[str]
) -> bool:
    func = call.func
    return bool(
        (isinstance(func, ast.Name) and func.id in httpx_clients)
        or (
            isinstance(func, ast.Attribute)
            and func.attr in {"AsyncClient", "Client"}
            and isinstance(func.value, ast.Name)
            and func.value.id in httpx_mods
        )
    )


def _is_in_memory_limiter_call(
    call: ast.Call, slowapi_mods: set[str], slowapi_limiters: set[str]
) -> bool:
    func = call.func
    matched = (isinstance(func, ast.Name) and func.id in slowapi_limiters) or (
        isinstance(func, ast.Attribute)
        and func.attr == "Limiter"
        and isinstance(func.value, ast.Name)
        and func.value.id in slowapi_mods
    )

    if not matched:
        return False

    storage_kw = next((kw for kw in call.keywords if kw.arg == "storage_uri"), None)
    if storage_kw is None:
        return True
    val = storage_kw.value
    if isinstance(val, ast.Constant):
        if val.value is None:
            return True
        if isinstance(val.value, str) and val.value.strip().lower().startswith("memory://"):
            return True
    return False


def audit_extra_rules(root: Path) -> list[Any]:
    from ast_audit import Finding

    httpx_locs: list[str] = []
    limiter_locs: list[str] = []

    for path in _iter_source_files(root):
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue

        httpx_mods, httpx_clients, slowapi_mods, slowapi_limiters = _collect_imports(tree)
        if not (httpx_mods or httpx_clients or slowapi_mods or slowapi_limiters):
            continue

        lines = source.splitlines()
        rel = path.relative_to(root).as_posix()

        if httpx_mods or httpx_clients:
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _has_route_decorator(node):
                    for call in _walk_own_body(node):
                        if _is_httpx_client_call(call, httpx_mods, httpx_clients) and not _is_allowed(lines, call.lineno):
                            httpx_locs.append(f"{rel}:{call.lineno} ({node.name})")

        if slowapi_mods or slowapi_limiters:
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and _is_in_memory_limiter_call(node, slowapi_mods, slowapi_limiters)
                    and not _is_allowed(lines, node.lineno)
                ):
                    limiter_locs.append(f"{rel}:{node.lineno}")

    findings: list[Any] = []
    if httpx_locs:
        findings.append(
            Finding(
                id="httpx-client-per-request",
                section="Concurrency & Event Loop",
                level="warning",
                title="httpx client created per request inside route handler",
                detail=(
                    "Instantiating httpx.AsyncClient/Client inside a route handler "
                    "bypasses connection pooling and repeats TLS handshakes on every "
                    f"request: {', '.join(httpx_locs)}."
                ),
                fix=(
                    "Create a shared httpx.AsyncClient once in FastAPI lifespan "
                    "(app.state.http) with explicit timeout/limits and close it on shutdown."
                ),
                locations=httpx_locs,
            )
        )

    if limiter_locs:
        findings.append(
            Finding(
                id="in-memory-rate-limiter",
                section="Concurrency & Event Loop",
                level="warning",
                title="Rate limiter uses in-memory storage (breaks under multiple workers)",
                detail=(
                    "slowapi.Limiter without a shared storage_uri (or with memory://) "
                    "tracks limits per worker process and resets on restart: "
                    f"{', '.join(limiter_locs)}."
                ),
                fix=(
                    "Pass a shared backend such as storage_uri=settings.redis_url "
                    "(Redis/Memcached) to Limiter(...)."
                ),
                locations=limiter_locs,
            )
        )

    return findings
