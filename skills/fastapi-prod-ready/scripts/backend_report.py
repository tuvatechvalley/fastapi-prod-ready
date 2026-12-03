#!/usr/bin/env python3
"""Unified pre-production backend report generator for FastAPI + PostgreSQL projects."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from ast_audit import Finding, audit_project, collect_accepted
from check_forbidden import scan_forbidden
from config_loader import ConfigError, apply_config_filters, load_config, should_fail
from migration_audit import UnknownRevisionError, audit_migrations, render_markdown as render_migration_md
from sarif_export import findings_to_sarif, write_sarif_report


def detect_stack(root: Path) -> dict[str, object]:
    dep_text = ""
    for fname in ("pyproject.toml", "requirements.txt", "requirements-dev.txt", "Pipfile", "setup.cfg"):
        p = root / fname
        if p.is_file():
            dep_text += "\n" + p.read_text(encoding="utf-8", errors="replace").lower()

    has_alembic = (root / "alembic").is_dir() or (root / "migrations").is_dir() or (root / "alembic.ini").is_file()
    has_dockerfile = (root / "Dockerfile").is_file() or any(root.glob("Dockerfile.*"))
    return {
        "fastapi": "fastapi" in dep_text,
        "sqlalchemy": "sqlalchemy" in dep_text,
        "asyncpg": bool(re.search(r"\b(?:asyncpg|aiopg|psycopg(?![0-9]))\b", dep_text)),
        "alembic": has_alembic or "alembic" in dep_text,
        "pydantic_settings": "pydantic-settings" in dep_text or "pydantic_settings" in dep_text,
        "dockerfile": has_dockerfile,
        "dependency_file": next((f for f in ("pyproject.toml", "requirements.txt", "Pipfile") if (root / f).is_file()), "none"),
    }


def collect_all_findings(
    root: Path, *, skip_migrations: bool = False, migrations_since: str | None = None
) -> tuple[list[Finding], list[Finding], dict[str, int]]:
    ast_findings = audit_project(root)
    forbidden_findings, forb_blocking, forb_warnings = scan_forbidden(root)
    mig_findings: list[Finding] = [] if skip_migrations else audit_migrations(root, since=migrations_since)

    seen_ids: set[str] = set()
    combined: list[Finding] = []
    for item in ast_findings + mig_findings + forbidden_findings:
        if item.id in seen_ids:
            continue
        seen_ids.add(item.id)
        combined.append(item)

    forbidden_counts = {"blocking": forb_blocking, "warnings": forb_warnings}
    return combined, mig_findings, forbidden_counts


def compute_verdict(findings: list[Finding]) -> str:
    if any(f.level == "blocking" for f in findings):
        return "NOT READY"
    if any(f.level == "warning" for f in findings):
        return "ALMOST READY"
    return "READY"


def render_backend_report(
    root: Path,
    stack: dict[str, object],
    findings: list[Finding],
    gate_notes: list[str] | None = None,
    accepted: list[dict[str, str]] | None = None,
) -> str:
    blocking = [f for f in findings if f.level == "blocking"]
    warnings = [f for f in findings if f.level == "warning"]
    manual = [f for f in findings if f.level == "manual"]
    ok = [f for f in findings if f.level == "ok"]

    verdict = compute_verdict(findings)
    badge = {"NOT READY": "❌ NOT READY", "ALMOST READY": "⚠️ ALMOST READY", "READY": "✅ READY"}[verdict]

    lines = [
        "# Backend Production-Readiness Report",
        "",
        f"- **Project:** `{root.name}`",
        f"- **Verdict:** **{badge}**",
        f"- **Counts:** ❌ {len(blocking)} blocking · ⚠️ {len(warnings)} warning · 📝 {len(manual)} manual · ✅ {len(ok)} ok",
        f"- **Detected Stack:** dependency file=`{stack['dependency_file']}`, FastAPI=`{stack['fastapi']}`, SQLAlchemy=`{stack['sqlalchemy']}`, async PG driver=`{stack['asyncpg']}`, Alembic=`{stack['alembic']}`, Dockerfile=`{stack['dockerfile']}`",
        "",
    ]

    if gate_notes:
        lines.append("## Quality Gates")
        lines.append("")
        for note in gate_notes:
            lines.append(f"- {note}")
        lines.append("")

    for heading, icon, items in (
        ("Blocking (must fix before production)", "❌", blocking),
        ("Warnings (recommended hardening)", "⚠️", warnings),
        ("Manual verification required", "📝", manual),
        ("Passed checks", "✅", ok),
    ):
        if not items:
            continue
        lines.append(f"## {icon} {heading}")
        lines.append("")
        for item in items:
            lines.append(f"### [{item.section}] {item.title}")
            lines.append(f"- **Details:** {item.detail}")
            if item.fix:
                lines.append(f"- **Fix:** {item.fix}")
            lines.append("")

    if accepted:
        lines.append("## ✔️ Accepted on purpose (`# prod-ready:allow`)")
        lines.append("")
        lines.append("These lines are excluded from the checks above. Confirm each reason still holds.")
        lines.append("")
        for item in accepted:
            reason = item["reason"] or "**no reason given**: write one after the marker"
            lines.append(f"- `{item['location']}`: {reason}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate BACKEND_REPORT.md and findings.json for a FastAPI project")
    parser.add_argument("project", type=Path, help="Path to FastAPI backend project")
    parser.add_argument("--out", type=Path, default=None, help="Output folder (default: <project>/reports/fastapi-prod-ready)")
    parser.add_argument("--skip-migrations", action="store_true", help="Skip Alembic/SQL migration checks")
    parser.add_argument(
        "--migrations-since",
        default=None,
        help="Only audit Alembic migrations after this revision (e.g. the one live in production)",
    )
    parser.add_argument("--no-fail", action="store_true", help="Always exit 0 even when blocking issues exist")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print findings.json to stdout")
    parser.add_argument("--sarif", action="store_true", help="Write SARIF v2.1.0 report (results.sarif) into --out directory")
    parser.add_argument(
        "--format",
        choices=("text", "json", "sarif"),
        default=None,
        dest="output_format",
        help="Stdout output format (text, json, or sarif)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to .fastapi-prod-ready.toml or pyproject.toml",
    )
    parser.add_argument(
        "--fail-on",
        choices=("blocking", "warning"),
        default=None,
        dest="fail_on",
        help="Minimum severity level that causes a non-zero exit code (default: blocking)",
    )
    args = parser.parse_args(argv)

    root = args.project.resolve()
    if not root.exists():
        print(f"Error: project path does not exist: {root}", file=sys.stderr)
        return 2

    try:
        cfg = load_config(root, args.config)
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    effective_skip_migrations = args.skip_migrations or cfg.skip_migrations
    effective_migrations_since = args.migrations_since or cfg.migrations_since
    effective_fail_on = args.fail_on or cfg.fail_on

    out_dir = args.out.resolve() if args.out is not None else (root / "reports" / "fastapi-prod-ready")
    out_dir.mkdir(parents=True, exist_ok=True)

    stack = detect_stack(root)
    try:
        findings, mig_findings, forbidden_counts = collect_all_findings(
            root,
            skip_migrations=effective_skip_migrations,
            migrations_since=effective_migrations_since,
        )
    except UnknownRevisionError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    findings, config_accepted = apply_config_filters(findings, cfg)
    verdict = compute_verdict(findings)
    accepted = collect_accepted(root) + config_accepted

    report_md = render_backend_report(root, stack, findings, accepted=accepted)
    (out_dir / "BACKEND_REPORT.md").write_text(report_md, encoding="utf-8")

    payload = {
        "project": root.name,
        "verdict": verdict,
        "fail_on": effective_fail_on,
        "stack": stack,
        "counts": {
            "blocking": sum(1 for f in findings if f.level == "blocking"),
            "warning": sum(1 for f in findings if f.level == "warning"),
            "manual": sum(1 for f in findings if f.level == "manual"),
            "ok": sum(1 for f in findings if f.level == "ok"),
        },
        "forbidden": forbidden_counts,
        "accepted": accepted,
        "items": [f.to_dict() for f in findings],
    }
    (out_dir / "findings.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")

    if not effective_skip_migrations:
        (out_dir / "MIGRATION_REPORT.md").write_text(render_migration_md(root, mig_findings), encoding="utf-8")

    sarif_path: Path | None = None
    if args.sarif:
        sarif_path = write_sarif_report(findings, out_dir / "results.sarif")

    output_format = args.output_format or ("json" if args.as_json else "text")
    if output_format == "sarif":
        print(json.dumps(findings_to_sarif(findings), indent=2, ensure_ascii=False))
    elif output_format == "json":
        print(json.dumps(payload, indent=2))
    else:
        badge = {"NOT READY": "❌ NOT READY", "ALMOST READY": "⚠️ ALMOST READY", "READY": "✅ READY"}[verdict]
        written = f"{out_dir / 'BACKEND_REPORT.md'} and {out_dir / 'findings.json'}"
        if sarif_path is not None:
            written += f" and {sarif_path}"
        print(f"{badge} — wrote {written}")
        print(
            f"Counts: {payload['counts']['blocking']} blocking, "
            f"{payload['counts']['warning']} warning, "
            f"{payload['counts']['manual']} manual, "
            f"{payload['counts']['ok']} ok"
        )

    if should_fail(payload["counts"], effective_fail_on, no_fail=args.no_fail):
        return 1
    return 0


if __name__ == "__main__":
    # Windows consoles default to a legacy code page (cp1252 / cp1254) that
    # cannot print the report icons; write UTF-8 instead of crashing.
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
