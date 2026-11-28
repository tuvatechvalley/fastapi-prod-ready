#!/usr/bin/env python3
"""Zero-dependency live concurrency probe & static concurrency reporter."""

from __future__ import annotations

import argparse
import asyncio
import json
import ssl
import statistics
import sys
import time
import urllib.parse
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ast_audit import Finding, audit_project as ast_audit_project


@dataclass
class ProbeSample:
    status: int
    latency_ms: float
    error: str = ""
    body_snippet: str = ""
    body_text: str = ""


@dataclass
class LevelResult:
    concurrency: int
    total_wall_ms: float
    min_ms: float
    median_ms: float
    p95_ms: float
    max_ms: float
    status_counts: dict[str, int] = field(default_factory=dict)
    errors: int = 0
    scaling_ratio: float = 1.0


@dataclass
class IdempotencyResult:
    key: str
    statuses: list[int]
    distinct_ids: list[str]
    duplicate_created: bool
    detail: str


async def _read_http_response(reader: asyncio.StreamReader) -> tuple[int, dict[str, str], bytes]:
    status_line = await reader.readline()
    if not status_line:
        raise ConnectionError("Empty HTTP response")
    parts = status_line.decode("latin-1", errors="replace").strip().split(" ", 2)
    status = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0

    headers: dict[str, str] = {}
    while True:
        line = await reader.readline()
        if not line or line in (b"\r\n", b"\n"):
            break
        decoded = line.decode("latin-1", errors="replace").strip()
        if ":" in decoded:
            k, v = decoded.split(":", 1)
            headers[k.strip().lower()] = v.strip()

    body = b""
    if headers.get("transfer-encoding", "").lower() == "chunked":
        chunks: list[bytes] = []
        while True:
            size_line = await reader.readline()
            if not size_line:
                break
            size_str = size_line.split(b";", 1)[0].strip()
            chunk_size = int(size_str, 16)
            if chunk_size == 0:
                await reader.readline()
                break
            chunks.append(await reader.readexactly(chunk_size))
            await reader.readexactly(2)
        body = b"".join(chunks)
    elif "content-length" in headers:
        length = int(headers["content-length"])
        if length > 0:
            body = await reader.readexactly(length)
    else:
        body = await reader.read()

    return status, headers, body


async def send_single_http(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    timeout: float = 10.0,
    start_event: asyncio.Event | None = None,
) -> ProbeSample:
    parsed = urllib.parse.urlparse(url)
    scheme = parsed.scheme.lower()
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    ssl_ctx = ssl.create_default_context() if scheme == "https" else None
    req_headers = {
        "Host": f"{host}:{port}" if parsed.port else host,
        "User-Agent": "fastapi-prod-ready-probe/0.1",
        "Connection": "close",
    }
    if body:
        req_headers["Content-Length"] = str(len(body))
        req_headers.setdefault("Content-Type", "application/json")
    if headers:
        req_headers.update(headers)

    raw_head = f"{method.upper()} {path} HTTP/1.1\r\n" + "".join(
        f"{k}: {v}\r\n" for k, v in req_headers.items()
    ) + "\r\n"
    payload = raw_head.encode("latin-1") + body

    if start_event is not None:
        await start_event.wait()

    t0 = time.perf_counter()
    writer: asyncio.StreamWriter | None = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=ssl_ctx),
            timeout=timeout,
        )
        writer.write(payload)
        await asyncio.wait_for(writer.drain(), timeout=timeout)
        status, _resp_headers, resp_body = await asyncio.wait_for(
            _read_http_response(reader),
            timeout=timeout,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        full_text = resp_body[:65536].decode("utf-8", errors="replace")
        snippet = full_text[:256]
        return ProbeSample(status=status, latency_ms=elapsed_ms, body_snippet=snippet, body_text=full_text)
    except Exception as exc:  # noqa: BLE001
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return ProbeSample(status=0, latency_ms=elapsed_ms, error=f"{type(exc).__name__}: {exc}")
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass


async def run_burst(
    url: str,
    concurrency: int,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    timeout: float = 10.0,
) -> tuple[list[ProbeSample], float]:
    gate = asyncio.Event()
    tasks = [
        asyncio.create_task(
            send_single_http(
                url,
                method=method,
                headers=headers,
                body=body,
                timeout=timeout,
                start_event=gate,
            )
        )
        for _ in range(concurrency)
    ]
    await asyncio.sleep(0)
    wall_t0 = time.perf_counter()
    gate.set()
    samples = await asyncio.gather(*tasks)
    wall_ms = (time.perf_counter() - wall_t0) * 1000.0
    return list(samples), wall_ms


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def summarize_level(concurrency: int, samples: list[ProbeSample], wall_ms: float, baseline_ms: float) -> LevelResult:
    latencies = [s.latency_ms for s in samples]
    counts: dict[str, int] = {}
    errors = 0
    for s in samples:
        key = str(s.status) if s.status else "ERR"
        counts[key] = counts.get(key, 0) + 1
        if s.error or s.status >= 500 or s.status == 0:
            errors += 1
    med = statistics.median(latencies) if latencies else 0.0
    ratio = (med / baseline_ms) if baseline_ms > 0.5 else 1.0
    return LevelResult(
        concurrency=concurrency,
        total_wall_ms=round(wall_ms, 2),
        min_ms=round(min(latencies), 2) if latencies else 0.0,
        median_ms=round(med, 2),
        p95_ms=round(_percentile(latencies, 95), 2),
        max_ms=round(max(latencies), 2) if latencies else 0.0,
        status_counts=counts,
        errors=errors,
        scaling_ratio=round(ratio, 2),
    )


async def probe_idempotency(
    url: str,
    *,
    method: str = "POST",
    headers: dict[str, str] | None = None,
    body: bytes = b"{}",
    timeout: float = 10.0,
) -> IdempotencyResult:
    key = f"probe-{uuid.uuid4()}"
    merged = dict(headers or {})
    merged["Idempotency-Key"] = key
    samples, _ = await run_burst(url, 2, method=method, headers=merged, body=body, timeout=timeout)
    statuses = [s.status for s in samples]
    ids: list[str] = []
    for s in samples:
        try:
            parsed = json.loads(s.body_text or s.body_snippet)
            if isinstance(parsed, dict):
                for k in ("id", "order_id", "payment_id", "transaction_id", "booking_id"):
                    if k in parsed and parsed[k] is not None:
                        ids.append(str(parsed[k]))
                        break
        except json.JSONDecodeError:
            pass

    distinct_ids = list(dict.fromkeys(ids))
    both_2xx = all(200 <= st < 300 for st in statuses)
    duplicate_created = False
    if both_2xx and len(distinct_ids) >= 2:
        duplicate_created = True
        detail = f"2 simultaneous requests with identical Idempotency-Key created distinct resources ({', '.join(distinct_ids)})."
    elif statuses == [201, 201] and not distinct_ids:
        duplicate_created = True
        detail = "2 simultaneous POST requests both returned 201 Created without returning an identical resource ID."
    else:
        detail = f"Statuses={statuses}, returned IDs={distinct_ids or ['n/a']}."

    return IdempotencyResult(
        key=key,
        statuses=statuses,
        distinct_ids=distinct_ids,
        duplicate_created=duplicate_created,
        detail=detail,
    )


async def run_live_probe(
    url: str,
    levels: list[int],
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    timeout: float = 10.0,
    idempotency_check: bool = False,
) -> tuple[LevelResult, list[LevelResult], IdempotencyResult | None, list[Finding]]:
    baseline_samples, baseline_wall = await run_burst(
        url, 1, method=method, headers=headers, body=body, timeout=timeout
    )
    base_ms = baseline_samples[0].latency_ms if baseline_samples else 1.0
    baseline = summarize_level(1, baseline_samples, baseline_wall, base_ms)

    results: list[LevelResult] = []
    for n in levels:
        samples, wall = await run_burst(
            url, n, method=method, headers=headers, body=body, timeout=timeout
        )
        results.append(summarize_level(n, samples, wall, base_ms))

    idemp: IdempotencyResult | None = None
    if idempotency_check:
        idemp = await probe_idempotency(
            url,
            method=method if method.upper() != "GET" else "POST",
            headers=headers,
            body=body or b"{}",
            timeout=timeout,
        )

    findings: list[Finding] = []
    server_errors = [r for r in ([baseline] + results) if r.errors > 0]
    if server_errors:
        desc = ", ".join(f"N={r.concurrency}: {r.errors} err ({r.status_counts})" for r in server_errors)
        findings.append(
            Finding(
                id="live-probe-errors",
                section="Live Concurrency Probe",
                level="blocking",
                title="Server or connection errors under parallel load",
                detail=f"Target `{url}` failed under simultaneous requests: {desc}.",
                fix="Inspect pool sizing (`pool_size`, `max_overflow`), transaction deadlocks, and unhandled exceptions under concurrent load.",
                locations=[url],
            )
        )

    stall_levels = [
        r for r in results
        if r.concurrency >= 5 and baseline.median_ms >= 15.0 and r.scaling_ratio >= max(2.5, r.concurrency * 0.45)
    ]
    if stall_levels:
        worst = max(stall_levels, key=lambda r: r.scaling_ratio)
        findings.append(
            Finding(
                id="live-event-loop-block",
                section="Live Concurrency Probe",
                level="blocking",
                title="Event-loop blocking detected under live parallel load",
                detail=(
                    f"1 request took {baseline.median_ms:.1f} ms, while N={worst.concurrency} parallel requests had median "
                    f"{worst.median_ms:.1f} ms ({worst.scaling_ratio:.1f}x baseline; wall={worst.total_wall_ms:.1f} ms), "
                    "indicating requests executed serially instead of concurrently."
                ),
                fix="Eliminate blocking synchronous I/O or CPU work inside `async def` handlers (use `httpx.AsyncClient`, async DB drivers, or `asyncio.to_thread`).",
                locations=[url],
            )
        )
    elif results and not server_errors:
        highest = results[-1]
        findings.append(
            Finding(
                id="live-probe-concurrency-ok",
                section="Live Concurrency Probe",
                level="ok",
                title="Parallel burst probe completed without event-loop stall or 5xx errors",
                detail=(
                    f"Baseline 1 req={baseline.median_ms:.1f} ms; N={highest.concurrency} parallel median={highest.median_ms:.1f} ms "
                    f"({highest.scaling_ratio:.2f}x), statuses={highest.status_counts}."
                ),
                fix="",
                locations=[url],
            )
        )

    if idemp is not None:
        if idemp.duplicate_created:
            findings.append(
                Finding(
                    id="live-double-click-duplicate",
                    section="Live Concurrency Probe",
                    level="blocking",
                    title="Double-click / duplicate creation under simultaneous POST",
                    detail=idemp.detail,
                    fix="Enforce an `Idempotency-Key` unique constraint in PostgreSQL and return the original result (or 409) on concurrent replays.",
                    locations=[url],
                )
            )
        else:
            findings.append(
                Finding(
                    id="live-idempotency-ok",
                    section="Live Concurrency Probe",
                    level="ok",
                    title="Double-click idempotency probe did not create duplicates",
                    detail=idemp.detail,
                    fix="",
                    locations=[url],
                )
            )

    return baseline, results, idemp, findings


def render_markdown(
    project: Path | None,
    url: str | None,
    baseline: LevelResult | None,
    levels: list[LevelResult],
    idemp: IdempotencyResult | None,
    findings: list[Finding],
) -> str:
    blocking = [f for f in findings if f.level == "blocking"]
    warnings = [f for f in findings if f.level == "warning"]
    ok = [f for f in findings if f.level == "ok"]

    verdict = "❌ NOT READY" if blocking else ("⚠️ ALMOST READY" if warnings else "✅ READY")

    lines = [
        "# Concurrency Readiness Report",
        "",
        f"- **Verdict:** **{verdict}**",
    ]
    if project:
        lines.append(f"- **Project:** `{project.name}`")
    if url:
        lines.append(f"- **Probed URL:** `{url}`")
    lines.append(f"- **Counts:** ❌ {len(blocking)} blocking · ⚠️ {len(warnings)} warning · ✅ {len(ok)} ok")
    lines.append("")

    if baseline is not None:
        lines.extend([
            "## Live Parallel Burst Metrics",
            "",
            "| Concurrency (N) | Wall (ms) | Min (ms) | Median (ms) | P95 (ms) | Max (ms) | Scaling vs N=1 | Statuses |",
            "|---:|---:|---:|---:|---:|---:|---:|---|",
        ])
        for row in [baseline] + levels:
            lines.append(
                f"| {row.concurrency} | {row.total_wall_ms:.1f} | {row.min_ms:.1f} | {row.median_ms:.1f} | "
                f"{row.p95_ms:.1f} | {row.max_ms:.1f} | {row.scaling_ratio:.2f}x | `{row.status_counts}` |"
            )
        lines.append("")

    if idemp is not None:
        lines.extend([
            "## Double-Click / Idempotency Probe",
            "",
            f"- **Idempotency-Key:** `{idemp.key}`",
            f"- **Result:** {'❌ Duplicate created' if idemp.duplicate_created else '✅ Protected'} — {idemp.detail}",
            "",
        ])

    for heading, icon, items in (
        ("Blocking", "❌", blocking),
        ("Warnings", "⚠️", warnings),
        ("Passed", "✅", ok),
    ):
        if not items:
            continue
        lines.append(f"## {icon} {heading}")
        lines.append("")
        for f in items:
            lines.append(f"### [{f.section}] {f.title}")
            lines.append(f"- **Details:** {f.detail}")
            if f.fix:
                lines.append(f"- **Fix:** {f.fix}")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _parse_headers(raw_headers: list[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in raw_headers:
        if ":" in item:
            k, v = item.split(":", 1)
            parsed[k.strip()] = v.strip()
    return parsed


LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def probe_safety_refusal(
    url: str,
    method: str,
    *,
    idempotency_check: bool,
    allow_remote: bool,
    allow_writes: bool,
) -> str | None:
    """Why the live probe must not run against this target, or None if it may.

    The probe fires up to 20+ simultaneous requests. Against production that is a
    small load test, and with a write method it creates real orders/payments.
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return f"--url must be an http(s) URL, got {url!r}."
    host = parsed.hostname.lower()
    is_local = host in LOCAL_HOSTS or host.endswith(".localhost")
    if not is_local and not allow_remote:
        return (
            f"{host} is not a local server. The probe sends bursts of parallel requests; "
            "run it against a local or staging copy. Pass --allow-remote only for a staging server you own, never production."
        )
    if (method.upper() in WRITE_METHODS or idempotency_check) and not allow_writes:
        what = "--idempotency-check sends duplicate POSTs" if idempotency_check else f"{method.upper()} requests write data"
        return (
            f"{what}, which creates real records on the target. "
            "Use a disposable test database and pass --allow-writes to confirm."
        )
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Static + live concurrency probe for FastAPI backends")
    parser.add_argument("--project", type=Path, default=None, help="Optional FastAPI project path for static AST concurrency scan")
    parser.add_argument("--url", type=str, default=None, help="Target HTTP(S) endpoint URL for live parallel probe")
    parser.add_argument("--method", type=str, default="GET", help="HTTP method (default: GET)")
    parser.add_argument("--body", type=str, default="", help="Request body string (JSON)")
    parser.add_argument("--header", action="append", default=[], help="Extra header 'Name: Value' (repeatable)")
    parser.add_argument("--levels", type=str, default="2,10,20", help="Comma-separated parallel concurrency levels (default: 2,10,20)")
    parser.add_argument("--timeout", type=float, default=10.0, help="Per-request timeout in seconds")
    parser.add_argument("--idempotency-check", action="store_true", help="Run simultaneous double-click POST idempotency probe")
    parser.add_argument("--out", type=Path, default=None, help="Output folder for CONCURRENCY_REPORT.md and concurrency_findings.json")
    parser.add_argument("--no-fail", action="store_true", help="Exit 0 even when blocking findings exist")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print JSON payload to stdout")
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="Allow a --url that is not localhost / 127.0.0.1 / ::1 (only for a staging server you own)",
    )
    parser.add_argument(
        "--allow-writes",
        action="store_true",
        help="Allow write requests (POST/PUT/PATCH/DELETE or --idempotency-check); they create real rows",
    )
    args = parser.parse_args(argv)

    if args.project is None and args.url is None:
        parser.error("Provide at least --project or --url")

    if args.url is not None:
        refusal = probe_safety_refusal(
            args.url,
            args.method,
            idempotency_check=args.idempotency_check,
            allow_remote=args.allow_remote,
            allow_writes=args.allow_writes,
        )
        if refusal:
            print(f"Refused: {refusal}", file=sys.stderr)
            return 2

    findings: list[Finding] = []
    if args.project is not None:
        if not args.project.exists():
            print(f"Error: project path does not exist: {args.project}", file=sys.stderr)
            return 2
        findings.extend(ast_audit_project(args.project, concurrency_only=True))

    baseline: LevelResult | None = None
    level_results: list[LevelResult] = []
    idemp: IdempotencyResult | None = None

    if args.url is not None:
        levels = [int(x.strip()) for x in args.levels.split(",") if x.strip()]
        headers = _parse_headers(args.header)
        baseline, level_results, idemp, live_findings = asyncio.run(
            run_live_probe(
                args.url,
                levels,
                method=args.method,
                headers=headers,
                body=args.body.encode("utf-8"),
                timeout=args.timeout,
                idempotency_check=args.idempotency_check,
            )
        )
        findings.extend(live_findings)

    blocking = sum(1 for f in findings if f.level == "blocking")
    warnings = sum(1 for f in findings if f.level == "warning")
    verdict = "NOT READY" if blocking else ("ALMOST READY" if warnings else "READY")

    payload = {
        "project": args.project.resolve().name if args.project else None,
        "url": args.url,
        "verdict": verdict,
        "counts": {
            "blocking": blocking,
            "warning": warnings,
            "ok": sum(1 for f in findings if f.level == "ok"),
        },
        "live_probe": {
            "baseline": asdict(baseline) if baseline else None,
            "levels": [asdict(r) for r in level_results],
            "idempotency": asdict(idemp) if idemp else None,
        } if args.url else None,
        "items": [f.to_dict() for f in findings],
    }

    report_md = render_markdown(
        args.project.resolve() if args.project else None,
        args.url,
        baseline,
        level_results,
        idemp,
        findings,
    )

    if args.out is not None:
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "CONCURRENCY_REPORT.md").write_text(report_md, encoding="utf-8")
        (args.out / "concurrency_findings.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")

    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(report_md)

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
