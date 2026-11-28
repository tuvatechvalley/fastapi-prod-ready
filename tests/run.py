#!/usr/bin/env python3
"""Self-testing regression suite for fastapi-prod-ready.

Usage:
    python tests/run.py                 # run all fixtures + skills + install + live probe
    python tests/run.py clean           # run a single fixture or test group

Zero external dependencies — Python 3.11+ stdlib only.
Exits with code 1 on any failure.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "skills" / "fastapi-prod-ready" / "scripts"
FIXTURES_DIR = ROOT / "tests" / "fixtures"

sys.path.insert(0, str(SCRIPTS))
import ast_audit  # noqa: E402
import concurrency_probe  # noqa: E402


def check_migrations_since() -> list[str]:
    """--migrations-since skips applied migrations and rejects unknown revisions."""
    import migration_audit

    problems: list[str] = []
    decoys = FIXTURES_DIR / "decoys"
    dest = "Destructive or table-rewriting migration operation"

    def titles(since: str | None) -> set[str]:
        return {f.title for f in migration_audit.audit_migrations(decoys, since=since)}

    if dest not in titles("0001"):
        problems.append("--migrations-since 0001 should still audit 0002 (it comes after 0001)")
    after_head = titles("0002")
    if dest in after_head:
        problems.append("--migrations-since 0002 still reported migration 0002, which is already applied")
    if "No migrations newer than the given revision" not in after_head:
        problems.append("--migrations-since at head should say there are no newer migrations")
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "migration_audit.py"), str(decoys), "--since", "nope"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 2:
        problems.append(f"unknown --since revision should exit 2, got {proc.returncode}: {proc.stderr[-200:]}")
    return problems


def check_health_paths() -> list[str]:
    """Health probes behind a router prefix still count; business routes do not."""
    live, ready, generic = ast_audit.HEALTH_LIVENESS_PATHS, ast_audit.HEALTH_READINESS_PATHS, ast_audit.HEALTH_GENERIC_PATHS
    match = ast_audit._health_path_matches
    cases = [
        ("/healthz", live, False, True),
        ("/api/v1/healthz", live, False, True),
        ("/internal/readyz", ready, False, True),
        ("/api/v1/health/ready", ready, False, True),
        ("/health", generic, True, True),
        ("/api/v2/status", generic, True, True),
        ("/orders/{order_id}/status", generic, True, False),
        ("/games/ping", generic, True, False),
        ("/statuses", generic, True, False),
    ]
    return [
        f"health path {path!r} matched={not want}, expected {want}"
        for path, cands, is_generic, want in cases
        if match(path, cands, generic=is_generic) != want
    ]


def run_fixture(fixture_dir: Path) -> tuple[int, list[str]]:
    expected = json.loads((fixture_dir / "expected.json").read_text(encoding="utf-8"))
    problems: list[str] = []
    checks = 0

    with tempfile.TemporaryDirectory(prefix=f"fpr_{fixture_dir.name}_") as tmp:
        out_dir = Path(tmp) / "out"
        # Audit a copy outside any git repository, so results do not depend on
        # whether this checkout tracks or ignores the fixture's .env files.
        project = Path(tmp) / "project"
        shutil.copytree(fixture_dir, project, ignore=shutil.ignore_patterns("expected.json"))
        fixture_dir = project
        extra_args = [str(a) for a in expected.get("args", [])]
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "backend_report.py"),
                str(fixture_dir),
                "--out",
                str(out_dir),
                "--no-fail",
                *extra_args,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        findings_file = out_dir / "findings.json"
        if not findings_file.is_file():
            problems.append(f"backend_report.py wrote no findings.json:\n{proc.stderr}")
            return checks + 1, problems

        report = json.loads(findings_file.read_text(encoding="utf-8"))
        items: list[dict[str, object]] = report.get("items", [])

        if "verdict" in expected:
            checks += 1
            if report.get("verdict") != expected["verdict"]:
                problems.append(
                    f"verdict mismatch: got {report.get('verdict')!r}, expected {expected['verdict']!r}"
                )

        def named(spec: dict[str, object]) -> list[dict[str, object]]:
            return [
                i
                for i in items
                if i.get("title") == spec.get("title")
                and (
                    spec.get("section_contains") is None
                    or str(spec["section_contains"]) in str(i.get("section", ""))
                )
            ]

        for spec in expected.get("must", []):
            checks += 1
            label = f'"{spec["title"]}"'
            found = named(spec)
            if not found:
                problems.append(f"missing: {label} (expected {spec['level']})")
                continue
            match = next((i for i in found if i.get("level") == spec["level"]), None)
            if match is None:
                got_levels = "/".join(str(i.get("level")) for i in found)
                problems.append(f"wrong level: {label} is {got_levels}, expected {spec['level']}")
                continue
            detail = str(match.get("detail", ""))
            want = spec.get("detail_contains")
            if want and str(want) not in detail:
                problems.append(f"{label} does not mention {want!r}: {detail}")
            decoy = spec.get("detail_not_contains")
            if decoy and str(decoy) in detail:
                problems.append(f"false positive: {label} mentions decoy {decoy!r}: {detail}")

        for spec in expected.get("must_not", []):
            checks += 1
            levels = spec.get("levels")
            found = [i for i in named(spec) if levels is None or i.get("level") in levels]
            if found:
                got_levels = "/".join(str(i.get("level")) for i in found)
                problems.append(
                    f'false positive: "{spec["title"]}" reported as {got_levels}: {found[0].get("detail")}'
                )

        accepted = [f"{a['location']}: {a['reason']}" for a in report.get("accepted", [])]
        for want_accepted in expected.get("accepted_contains", []):
            checks += 1
            if not any(want_accepted in a for a in accepted):
                problems.append(f"accepted list misses {want_accepted!r}: {accepted}")
            report_md = (out_dir / "BACKEND_REPORT.md").read_text(encoding="utf-8")
            if want_accepted.split(": ", 1)[-1] not in report_md:
                problems.append(f"BACKEND_REPORT.md does not show accepted reason {want_accepted!r}")

        if "forbidden" in expected:
            checks += 1
            want_forb = expected["forbidden"]
            fproc = subprocess.run(
                [sys.executable, str(SCRIPTS / "check_forbidden.py"), str(fixture_dir)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            m = re.search(r"(\d+) blocking, (\d+) warning", fproc.stdout)
            got = {
                "blocking": int(m.group(1)) if m else -1,
                "warnings": int(m.group(2)) if m else -1,
            }
            if got["blocking"] != want_forb["blocking"] or got["warnings"] != want_forb["warnings"]:
                problems.append(f"check_forbidden: got {got}, expected {want_forb}\n{fproc.stdout.strip()}")

    return checks, problems


def check_git_secret_states() -> list[str]:
    """`.env` handling in real repositories: committed = blocking, ignored =
    fine (also when the backend is a sub-folder of the repository),
    untracked but not ignored = warning."""
    if shutil.which("git") is None:
        return []  # nothing to check without git
    problems: list[str] = []

    def git(cwd: Path, *args: str) -> None:
        subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, check=True)

    def findings(project: Path) -> dict[str, str]:
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS / "check_forbidden.py"), str(project)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        out = proc.stdout
        return {
            "committed": "Committed .env or private key file" in out,
            "unignored": ".env or private key file not ignored by git" in out,
        }

    cases = [
        # (name, backend sub-folder, ignore .env?, commit .env?, expected)
        ("committed", "", False, True, {"committed": True, "unignored": False}),
        ("ignored", "", True, False, {"committed": False, "unignored": False}),
        ("ignored in a sub-folder backend", "backend", True, False, {"committed": False, "unignored": False}),
        ("untracked, not ignored", "", False, False, {"committed": False, "unignored": True}),
    ]
    for name, sub, ignore, commit, expected in cases:
        with tempfile.TemporaryDirectory(prefix="fpr_git_") as tmp:
            repo = Path(tmp)
            backend = repo / sub if sub else repo
            (backend / "app").mkdir(parents=True)
            (backend / "app" / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
            (backend / ".env").write_text("DATABASE_URL=postgresql://fixture\n", encoding="utf-8")
            git(repo, "init", "-q")
            git(repo, "config", "user.email", "fixture@example.invalid")
            git(repo, "config", "user.name", "fixture")
            if ignore:
                (repo / ".gitignore").write_text((f"{sub}/" if sub else "") + ".env\n", encoding="utf-8")
                git(repo, "add", ".gitignore")
            if commit:
                git(repo, "add", "-f", (f"{sub}/" if sub else "") + ".env")
            git(repo, "add", "app" if not sub else f"{sub}/app")
            git(repo, "commit", "-q", "-m", "fixture")
            got = findings(backend)
            if got != expected:
                problems.append(f"git case '{name}': got {got}, expected {expected}")
    return problems


def check_skills() -> list[str]:
    problems: list[str] = []
    skills_dir = ROOT / "skills"
    kit_dir = skills_dir / "fastapi-prod-ready"

    expected_skills = {"fastapi-prod-ready", "backend-review", "concurrency-check", "migration-review"}
    found_skills = {d.name for d in skills_dir.iterdir() if d.is_dir()}
    missing_skills = expected_skills - found_skills
    if missing_skills:
        problems.append(f"missing skill directories: {sorted(missing_skills)}")

    generated_reports = {
        "BACKEND_REPORT.md",
        "CONCURRENCY_REPORT.md",
        "MIGRATION_REPORT.md",
        "SKILL.md",
        "CHANGELOG.md",
        "AGENTS.md",
        "CLAUDE.md",
        "README.md",
    }

    for skill_dir in sorted(d for d in skills_dir.iterdir() if d.is_dir()):
        name = skill_dir.name
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.is_file():
            problems.append(f"{name}: missing SKILL.md")
            continue
        text = skill_md.read_text(encoding="utf-8").replace("\r\n", "\n")
        fm = re.match(r"^---\n([\s\S]*?)\n---\n", text)
        if not fm:
            problems.append(f"{name}: SKILL.md missing YAML frontmatter")
            continue
        front = fm.group(1)
        m_name = re.search(r"^name:\s*(.+)$", front, re.MULTILINE)
        declared = m_name.group(1).strip() if m_name else ""
        if declared != name:
            problems.append(f"{name}: frontmatter name is {declared!r}")
        if not re.match(r"^[a-z0-9]+(-[a-z0-9]+)*$", name) or len(name) > 64:
            problems.append(f"{name}: invalid Agent Skills slug name")
        m_desc = re.search(r"^description:\s*(.+)$", front, re.MULTILINE)
        desc = m_desc.group(1).strip() if m_desc else ""
        if not desc:
            problems.append(f"{name}: missing description")
        elif len(desc) > 1024:
            problems.append(f"{name}: description too long ({len(desc)} > 1024)")

        for md in sorted(skill_dir.glob("*.md")):
            body = md.read_text(encoding="utf-8")
            for ref in re.finditer(r"<kit>/([\w./-]+)", body):
                target = ref.group(1).rstrip(".,;:")
                if not (kit_dir / target).exists():
                    problems.append(f"{name}/{md.name}: <kit>/{target} does not exist")
            for ref in re.finditer(r"`([A-Z][A-Z0-9-]+\.md)`", body):
                target = ref.group(1)
                if (
                    target not in generated_reports
                    and not (skill_dir / target).is_file()
                    and not (kit_dir / target).is_file()
                ):
                    problems.append(f"{name}/{md.name}: `{target}` does not exist")

    return problems


def check_install_and_starter() -> list[str]:
    problems: list[str] = []
    with tempfile.TemporaryDirectory(prefix="fpr_starter_") as tmp:
        project = Path(tmp) / "demo_api"
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS / "install.py"), str(project), "--starter"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            return [f"install.py --starter failed:\n{proc.stderr}\n{proc.stdout}"]

        for rel in (
            "app/main.py",
            "app/db.py",
            "app/models.py",
            "Dockerfile",
            "AGENTS.md",
            "CLAUDE.md",
            "tools/fastapi_prod_ready/backend_report.py",
            "tools/fastapi_prod_ready/concurrency_probe.py",
        ):
            if not (project / rel).is_file():
                problems.append(f"starter missing expected file: {rel}")

        out_dir = Path(tmp) / "report"
        rproc = subprocess.run(
            [
                sys.executable,
                str(project / "tools" / "fastapi_prod_ready" / "backend_report.py"),
                str(project),
                "--out",
                str(out_dir),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        findings_path = out_dir / "findings.json"
        if not findings_path.is_file():
            problems.append(f"starter backend_report.py wrote no findings.json:\n{rproc.stderr}")
        else:
            report = json.loads(findings_path.read_text(encoding="utf-8"))
            if report.get("verdict") != "READY":
                bad = [i for i in report.get("items", []) if i.get("level") in {"blocking", "warning"}]
                problems.append(f"starter verdict is {report.get('verdict')} (expected READY): {bad}")

    return problems


async def _run_live_probe_self_test() -> list[str]:
    problems: list[str] = []
    order_counter = 0

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal order_counter
        try:
            req_line = await reader.readline()
            parts = req_line.decode("latin-1", errors="replace").strip().split(" ")
            method = parts[0] if parts else "GET"
            path = parts[1] if len(parts) > 1 else "/"
            content_length = 0
            while True:
                line = await reader.readline()
                if not line or line in (b"\r\n", b"\n"):
                    break
                decoded = line.decode("latin-1", errors="replace")
                if decoded.lower().startswith("content-length:"):
                    content_length = int(decoded.split(":", 1)[1].strip())
            if content_length:
                await reader.readexactly(content_length)

            status = "200 OK"
            if path == "/fast":
                await asyncio.sleep(0.03)
                body = b'{"status":"ok"}'
            elif path == "/blocking":
                time.sleep(0.035)
                body = b'{"status":"blocked"}'
            elif path == "/orders" and method == "POST":
                order_counter += 1
                status = "201 Created"
                body = json.dumps({"id": order_counter}).encode("utf-8")
            elif path == "/orders-large" and method == "POST":
                order_counter += 1
                status = "201 Created"
                body = json.dumps({"padding": "x" * 400, "id": order_counter}).encode("utf-8")
            else:
                body = b'{"status":"ok"}'

            resp = (
                f"HTTP/1.1 {status}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1") + body
            writer.write(resp)
            await writer.drain()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    try:
        _, _, _, fast_findings = await concurrency_probe.run_live_probe(f"{base}/fast", [2, 8])
        if any(f.id == "live-event-loop-block" for f in fast_findings):
            problems.append("live probe falsely flagged /fast async endpoint as event-loop blocking")
        if any(f.level == "blocking" for f in fast_findings):
            problems.append(f"live probe reported unexpected blocking finding on /fast: {fast_findings}")

        _, _, _, block_findings = await concurrency_probe.run_live_probe(f"{base}/blocking", [2, 8])
        if not any(f.id == "live-event-loop-block" for f in block_findings):
            problems.append(f"live probe failed to detect event-loop blocking on /blocking: {block_findings}")

        _, _, idemp, idemp_findings = await concurrency_probe.run_live_probe(
            f"{base}/orders",
            [2],
            method="POST",
            body=b'{"item":1}',
            idempotency_check=True,
        )
        if not (idemp and idemp.duplicate_created) or not any(
            f.id == "live-double-click-duplicate" for f in idemp_findings
        ):
            problems.append(f"live probe failed to detect double-click duplicate creation: {idemp}")

        # Large (>256 byte) JSON response must still parse `id` and catch duplicates (P0.2)
        _, _, idemp_lg, idemp_lg_findings = await concurrency_probe.run_live_probe(
            f"{base}/orders-large",
            [2],
            method="POST",
            body=b'{"item":1}',
            idempotency_check=True,
        )
        if not (idemp_lg and idemp_lg.duplicate_created) or not any(
            f.id == "live-double-click-duplicate" for f in idemp_lg_findings
        ):
            problems.append(f"live probe failed to detect duplicate on >256-byte JSON response: {idemp_lg}")
    finally:
        server.close()
        await server.wait_closed()

    return problems


def check_probe_guard() -> list[str]:
    """The live probe must refuse non-local hosts and write requests unless opted in."""
    problems: list[str] = []
    refuse = concurrency_probe.probe_safety_refusal
    cases = [
        # (url, method, idempotency_check, allow_remote, allow_writes, should_refuse)
        ("http://127.0.0.1:8000/api/items", "GET", False, False, False, False),
        ("http://localhost:8000/api/items", "GET", False, False, False, False),
        ("http://[::1]:8000/api/items", "GET", False, False, False, False),
        ("https://api.example.com/items", "GET", False, False, False, True),
        ("https://staging.example.com/items", "GET", False, True, False, False),
        ("http://127.0.0.1:8000/api/orders", "POST", False, False, False, True),
        ("http://127.0.0.1:8000/api/orders", "DELETE", False, False, False, True),
        ("http://127.0.0.1:8000/api/orders", "GET", True, False, False, True),
        ("http://127.0.0.1:8000/api/orders", "POST", True, False, True, False),
        ("https://api.example.com/orders", "POST", False, False, True, True),
        ("ftp://127.0.0.1/x", "GET", False, False, False, True),
    ]
    for url, method, idem, remote, writes, should_refuse in cases:
        got = refuse(url, method, idempotency_check=idem, allow_remote=remote, allow_writes=writes)
        if bool(got) != should_refuse:
            problems.append(
                f"probe guard {'allowed' if should_refuse else 'refused'} {method} {url} "
                f"(idempotency={idem}, allow_remote={remote}, allow_writes={writes}): {got}"
            )

    # The CLI must stop before sending a single request.
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "concurrency_probe.py"), "--url", "https://api.example.com/items"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if proc.returncode != 2 or "Refused" not in proc.stderr:
        problems.append(f"concurrency_probe.py did not refuse a remote URL (exit {proc.returncode}): {proc.stderr[-300:]}")
    return problems


def main(argv: list[str] | None = None) -> int:
    selected = set(argv or sys.argv[1:])
    failed = 0
    total_checks = 0

    for fdir in sorted(d for d in FIXTURES_DIR.iterdir() if d.is_dir()):
        if selected and fdir.name not in selected:
            continue
        checks, problems = run_fixture(fdir)
        total_checks += checks
        if not problems:
            print(f"PASS  {fdir.name}")
        else:
            failed += 1
            print(f"FAIL  {fdir.name}")
            for p in problems:
                print("      - " + p.replace("\n", "\n        "))

    if not selected or "since" in selected:
        total_checks += 1
        problems = check_migrations_since()
        if not problems:
            print("PASS  since")
        else:
            failed += 1
            print("FAIL  since")
            for p in problems:
                print(f"      - {p}")

    if not selected or "health" in selected:
        total_checks += 1
        problems = check_health_paths()
        if not problems:
            print("PASS  health")
        else:
            failed += 1
            print("FAIL  health")
            for p in problems:
                print(f"      - {p}")

    if not selected or "git" in selected:
        total_checks += 1
        problems = check_git_secret_states()
        if not problems:
            print("PASS  git")
        else:
            failed += 1
            print("FAIL  git")
            for p in problems:
                print(f"      - {p}")

    if not selected or "skills" in selected:
        total_checks += 1
        problems = check_skills()
        if not problems:
            print("PASS  skills")
        else:
            failed += 1
            print("FAIL  skills")
            for p in problems:
                print(f"      - {p}")

    if not selected or "install" in selected:
        total_checks += 1
        problems = check_install_and_starter()
        if not problems:
            print("PASS  install")
        else:
            failed += 1
            print("FAIL  install")
            for p in problems:
                print(f"      - {p}")

    if not selected or "probe" in selected:
        total_checks += 1
        problems = check_probe_guard() + asyncio.run(_run_live_probe_self_test())
        if not problems:
            print("PASS  probe")
        else:
            failed += 1
            print("FAIL  probe")
            for p in problems:
                print(f"      - {p}")

    print(f"\n{total_checks} checks, {'everything passes' if failed == 0 else f'{failed} test(s) failed'}.")
    return 1 if failed else 0


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
