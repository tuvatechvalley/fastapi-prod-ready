#!/usr/bin/env python3
"""Run backend verification gates (optional ruff/pytest + forbidden + full AST & migration report)."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

from ast_audit import collect_accepted
from backend_report import collect_all_findings, compute_verdict, detect_stack, render_backend_report
from config_loader import ConfigError, apply_config_filters, load_config, should_fail
from migration_audit import UnknownRevisionError, render_markdown as render_migration_md
from sarif_export import write_sarif_report


def _run_optional_tool(cmd: list[str], cwd: Path, label: str) -> tuple[bool | None, str]:
    exe = shutil.which(cmd[0])
    if exe is None:
        return None, f"{label}: skipped (`{cmd[0]}` not installed in PATH)"
    proc = subprocess.run([exe, *cmd[1:]], cwd=str(cwd), capture_output=True, text=True, check=False)
    if proc.returncode == 0:
        return True, f"{label}: passed"
    snippet = (proc.stdout + "\n" + proc.stderr).strip().splitlines()[:6]
    summary = " | ".join(line.strip() for line in snippet if line.strip())
    return False, f"{label}: failed (exit {proc.returncode}) — {summary}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run FastAPI production-readiness verification gates")
    parser.add_argument("project", nargs="?", type=Path, default=Path("."), help="Target project directory (default: .)")
    parser.add_argument("--skip-tests", action="store_true", help="Skip running pytest")
    parser.add_argument("--skip-migrations", action="store_true", help="Skip migration checks")
    parser.add_argument("--migrations-since", default=None, help="Only audit Alembic migrations after this revision")
    parser.add_argument("--url", type=str, default=None, help="Optional running endpoint URL for live concurrency probe")
    parser.add_argument("--allow-remote", action="store_true", help="Let the live probe hit a non-local --url (staging you own, never production)")
    parser.add_argument("--out", type=Path, default=None, help="Output report directory")
    parser.add_argument("--sarif", action="store_true", help="Write SARIF v2.1.0 report (results.sarif) into --out directory")
    parser.add_argument("--config", type=Path, default=None, help="Path to .fastapi-prod-ready.toml or pyproject.toml")
    parser.add_argument(
        "--fail-on",
        choices=("blocking", "warning"),
        default=None,
        dest="fail_on",
        help="Minimum severity level that causes a non-zero exit code (default: blocking)",
    )
    parser.add_argument("--no-fail", action="store_true", help="Always exit 0")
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

    gate_notes: list[str] = []
    gate_failed = False

    ruff_ok, ruff_note = _run_optional_tool(["ruff", "check", "."], root, "ruff check")
    gate_notes.append(ruff_note)
    if ruff_ok is False:
        gate_failed = True

    if args.skip_tests:
        gate_notes.append("pytest: skipped (`--skip-tests`)")
    elif not ((root / "tests").is_dir() or any(root.glob("test_*.py"))):
        gate_notes.append("pytest: skipped (no test files found)")
    else:
        pytest_ok, pytest_note = _run_optional_tool(["pytest", "-q"], root, "pytest")
        gate_notes.append(pytest_note)
        if pytest_ok is False:
            gate_failed = True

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

    report_md = render_backend_report(root, stack, findings, gate_notes=gate_notes, accepted=accepted)
    (out_dir / "BACKEND_REPORT.md").write_text(report_md, encoding="utf-8")

    payload = {
        "project": root.name,
        "verdict": verdict,
        "fail_on": effective_fail_on,
        "stack": stack,
        "gates": gate_notes,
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

    if args.url:
        probe_script = Path(__file__).resolve().parent / "concurrency_probe.py"
        probe_cmd = [sys.executable, str(probe_script), "--project", str(root), "--url", args.url, "--out", str(out_dir), "--no-fail"]
        if args.allow_remote:
            probe_cmd.append("--allow-remote")
        proc = subprocess.run(
            probe_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode == 2:
            reason = (proc.stderr or "").strip().splitlines()[-1:] or ["unknown reason"]
            gate_notes.append(f"concurrency_probe ({args.url}): skipped — {reason[0]}")
        else:
            gate_notes.append(f"concurrency_probe ({args.url}): wrote CONCURRENCY_REPORT.md (exit {proc.returncode})")

    for note in gate_notes:
        print(f"• {note}")
    badge = {"NOT READY": "❌ NOT READY", "ALMOST READY": "⚠️ ALMOST READY", "READY": "✅ READY"}[verdict]
    print(f"{badge} — report: {out_dir / 'BACKEND_REPORT.md'}")
    if sarif_path is not None:
        print(f"SARIF report: {sarif_path}")

    if not args.no_fail and (should_fail(payload["counts"], effective_fail_on) or gate_failed):
        return 1
    return 0


if __name__ == "__main__":
    # Windows consoles default to a legacy code page (cp1252 / cp1254) that
    # cannot print the report icons; write UTF-8 instead of crashing.
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
