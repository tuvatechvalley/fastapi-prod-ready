#!/usr/bin/env python3
"""Install fastapi-prod-ready toolkit scripts (and optional production starter) into a project."""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from backend_report import detect_stack

TOOLKIT_SCRIPTS = (
    "ast_audit.py",
    "migration_audit.py",
    "concurrency_probe.py",
    "check_forbidden.py",
    "config_loader.py",
    "extra_rules.py",
    "sarif_export.py",
    "backend_report.py",
    "verify.py",
    "install.py",
)

GITIGNORE_ENTRIES = (
    "reports/fastapi-prod-ready/",
    ".env",
    ".env.*",
    "!.env.example",
)


def _ensure_gitignore(project: Path) -> bool:
    gi = project / ".gitignore"
    existing = gi.read_text(encoding="utf-8", errors="replace") if gi.is_file() else ""
    norm = existing.replace("\r\n", "\n")
    lines = norm.splitlines()
    missing = [entry for entry in GITIGNORE_ENTRIES if entry not in lines]
    if not missing:
        return False
    block = "\n".join(missing)
    addition = (
        ("\n\n" if norm and not norm.endswith("\n\n") else ("\n" if norm and not norm.endswith("\n") else ""))
        + "# fastapi-prod-ready\n"
        + block
        + "\n"
    )
    gi.write_text(norm + addition, encoding="utf-8")
    return True


def _copy_starter(starter_dir: Path, project: Path, *, force: bool) -> None:
    if not starter_dir.is_dir():
        raise FileNotFoundError(f"Starter template directory not found: {starter_dir}")

    app_main = project / "app" / "main.py"
    if app_main.exists() and not force:
        raise FileExistsError(
            f"{app_main} already exists. Refusing --starter on an existing project; "
            "run without --starter to preserve your architecture, or pass --force."
        )

    for src in sorted(starter_dir.rglob("*")):
        rel = src.relative_to(starter_dir)
        dst = project / rel
        if src.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


def install(project: Path, *, starter: bool = False, force: bool = False) -> None:
    script_dir = Path(__file__).resolve().parent
    kit_dir = script_dir.parent
    project = project.resolve()
    project.mkdir(parents=True, exist_ok=True)

    if starter:
        _copy_starter(kit_dir / "templates" / "starter_app", project, force=force)
        print(f"Scaffolded production FastAPI starter into {project}")

    dest_tools = project / "tools" / "fastapi_prod_ready"
    dest_tools.mkdir(parents=True, exist_ok=True)
    for name in TOOLKIT_SCRIPTS:
        src = script_dir / name
        if src.is_file():
            shutil.copy2(src, dest_tools / name)

    gi_updated = _ensure_gitignore(project)
    stack = detect_stack(project)

    print(f"Installed zero-dependency audit scripts -> {dest_tools}")
    if gi_updated:
        print(f"Updated {project / '.gitignore'} with report & secret ignore rules")
    if not starter:
        print(
            f"Detected existing stack: dependency_file={stack['dependency_file']}, "
            f"FastAPI={stack['fastapi']}, SQLAlchemy={stack['sqlalchemy']}, Alembic={stack['alembic']}"
        )
        print("Architecture preserved — run `python tools/fastapi_prod_ready/verify.py .` next.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install fastapi-prod-ready scripts or scaffold production starter")
    parser.add_argument("project", type=Path, help="Target FastAPI project directory")
    parser.add_argument("--starter", action="store_true", help="Copy the clean production starter template into a fresh folder")
    parser.add_argument("--force", action="store_true", help="Allow --starter to overwrite existing app/main.py")
    args = parser.parse_args(argv)

    try:
        install(args.project, starter=args.starter, force=args.force)
    except (FileExistsError, FileNotFoundError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    # Windows consoles default to a legacy code page (cp1252 / cp1254) that
    # cannot print the report icons; write UTF-8 instead of crashing.
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
