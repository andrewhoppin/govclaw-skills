#!/usr/bin/env python3
"""
GovClaw Link-Rot Detector — multi-portal (Socrata / CKAN / DKAN)

Crawls a government open-data portal's dataset catalog, checks all
discoverable URLs for link rot, writes findings to a portal-agnostic SQLite
corpus, and emits JSON + Markdown reports with cost telemetry.

Usage:
    python link_rot_detector.py [--portal data.ny.gov] [--portal-type socrata]
                                [--limit N] [--concurrency N] [--rate-limit N]
                                [--timeout N] [--corpus PATH] [--output-dir PATH]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
import time
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx

from models import DatasetInfo, Finding, RunTelemetry
from portal_adapters import ADAPTERS

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

USER_AGENT = "GovClawBot/0.2 (+https://govclaw.ai; data-quality research)"
SKILL_VERSION = "0.2.0"
DEFAULT_CONCURRENCY = 4
DEFAULT_RATE_LIMIT = 5  # req/s/host
DEFAULT_TIMEOUT = 15  # seconds
MAX_REDIRECTS = 10
RETRY_429_DEFAULT_WAIT = 30.0  # seconds, when no Retry-After header

RESULT_KEYS = ["ok", "redirected", "broken", "suspect", "not_applicable"]


# ---------------------------------------------------------------------------
# Rate limiter (token-bucket per host)
# ---------------------------------------------------------------------------


class HostRateLimiter:
    """Simple per-host token-bucket rate limiter."""

    def __init__(self, rate: float):
        self._rate = rate  # tokens per second
        self._buckets: dict[str, float] = {}  # host -> next_allowed timestamp
        self._lock = asyncio.Lock()

    async def acquire(self, host: str) -> None:
        async with self._lock:
            now = time.monotonic()
            next_allowed = self._buckets.get(host, now)
            self._buckets[host] = max(now, next_allowed) + (1.0 / self._rate)
        if next_allowed > now:
            await asyncio.sleep(next_allowed - now)


# ---------------------------------------------------------------------------
# URL heuristics
# ---------------------------------------------------------------------------


def _is_data_url(url: str) -> bool:
    """Heuristic: does this URL look like it should return data (not HTML)?"""
    lower = url.lower()
    return any(
        ext in lower
        for ext in [".csv", ".json", ".xml", ".zip", ".xlsx", ".xls", ".geojson", ".pdf",
                    "rows.csv", "rows.json"]
    )


# ---------------------------------------------------------------------------
# Link checking
# ---------------------------------------------------------------------------


async def _streamed_get(client: httpx.AsyncClient, url: str) -> httpx.Response:
    """GET that reads only status + headers, never the body.

    A plain client.get() downloads the full response body — on portal
    download endpoints that can be a multi-GB file (observed 40-140s per
    URL on data.ca.gov). We only need status/headers for classification.
    """
    request = client.build_request("GET", url)
    resp = await client.send(request, stream=True, follow_redirects=False)
    await resp.aclose()
    return resp


async def _request_once(
    client: httpx.AsyncClient,
    url: str,
    timeout: float,
) -> tuple[httpx.Response, int]:
    """HEAD with streamed-GET fallback; single 429 retry honoring Retry-After."""
    nbytes = 0
    resp = await client.head(url, timeout=timeout, follow_redirects=False)
    nbytes += len(resp.content)
    if resp.status_code in (405, 403, 400):
        resp = await _streamed_get(client, url)
    if resp.status_code == 429:
        retry_after = resp.headers.get("retry-after", "")
        try:
            wait = min(float(retry_after), 120.0) if retry_after else RETRY_429_DEFAULT_WAIT
        except ValueError:
            wait = RETRY_429_DEFAULT_WAIT
        await asyncio.sleep(wait)
        resp = await _streamed_get(client, url)
    return resp, nbytes


async def check_url(
    client: httpx.AsyncClient,
    url: str,
    rate_limiter: HostRateLimiter,
    timeout: float,
) -> tuple[Finding | None, int]:
    """
    Check a single URL. Returns (partial Finding, bytes_transferred).
    The caller fills in dataset_id/name.
    """
    host = urlparse(url).hostname or "unknown"
    await rate_limiter.acquire(host)

    redirect_chain: list[str] = []
    final_url: str | None = None
    http_status: int | None = None
    response_ms = 0
    content_type: str | None = None
    bytes_transferred = 0
    detail = ""

    start = time.monotonic()

    try:
        resp, nbytes = await _request_once(client, url, timeout)
        bytes_transferred += nbytes

        # Manually follow redirects to capture chain
        hops = 0
        current_host = host
        while resp.is_redirect and hops < MAX_REDIRECTS:
            location = resp.headers.get("location", "")
            if not location:
                break
            # Resolve relative redirects
            if not location.startswith("http"):
                location = urljoin(str(resp.url), location)
            redirect_chain.append(location)
            redirect_host = urlparse(location).hostname or "unknown"
            if redirect_host != current_host:
                await rate_limiter.acquire(redirect_host)
                current_host = redirect_host
            resp, nbytes = await _request_once(client, location, timeout)
            bytes_transferred += nbytes
            hops += 1

        http_status = resp.status_code
        final_url = str(resp.url)
        content_type = resp.headers.get("content-type", "").split(";")[0].strip().lower()
        response_ms = int((time.monotonic() - start) * 1000)

        # Classify
        if 200 <= http_status < 300:
            if _is_data_url(url) and content_type and "html" in content_type:
                result = "suspect"
                severity = "medium"
                detail = f"Expected data content-type, got {content_type}"
            elif redirect_chain:
                result = "redirected"
                severity = "low"
                detail = f"{len(redirect_chain)}-hop redirect chain"
            else:
                result = "ok"
                severity = "none"
                detail = ""
        elif 300 <= http_status < 400:
            result = "redirected"
            severity = "low"
            detail = f"Redirect (status {http_status}), chain: {redirect_chain}"
        elif 400 <= http_status < 500:
            result = "broken"
            severity = "high"
            detail = f"Client error: {http_status}"
        else:
            result = "broken"
            severity = "high"
            detail = f"Server error: {http_status}"

    except httpx.TimeoutException:
        response_ms = int((time.monotonic() - start) * 1000)
        result = "broken"
        severity = "high"
        http_status = None
        detail = f"Timeout after {timeout}s"
    except httpx.ConnectError as e:
        response_ms = int((time.monotonic() - start) * 1000)
        result = "broken"
        severity = "high"
        http_status = None
        detail = f"Connection error: {e}"
    except Exception as e:
        response_ms = int((time.monotonic() - start) * 1000)
        result = "broken"
        severity = "high"
        http_status = None
        detail = f"Error: {type(e).__name__}: {e}"

    finding = Finding(
        dataset_id="",  # filled by caller
        dataset_name="",
        url=url,
        result=result,
        http_status=http_status,
        redirect_chain=redirect_chain,
        final_url=final_url,
        response_ms=response_ms,
        severity=severity,
        detail=detail,
        content_type=content_type,
    )
    return finding, bytes_transferred


async def check_dataset_urls(
    client: httpx.AsyncClient,
    dataset: DatasetInfo,
    rate_limiter: HostRateLimiter,
    timeout: float,
    semaphore: asyncio.Semaphore,
) -> tuple[list[Finding], int]:
    """Check all URLs for a single dataset, respecting concurrency."""
    findings = []
    total_bytes = 0

    async def _check_one(url: str) -> tuple[Finding | None, int]:
        async with semaphore:
            return await check_url(client, url, rate_limiter, timeout)

    tasks = [_check_one(url) for url in dataset.urls]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    for url, r in zip(dataset.urls, results):
        if isinstance(r, BaseException):
            # Individual URL failure never aborts the run, but must not
            # silently vanish either — record it as broken with the error.
            findings.append(Finding(
                dataset_id=dataset.dataset_id,
                dataset_name=dataset.name,
                url=url,
                result="broken",
                http_status=None,
                redirect_chain=[],
                final_url=None,
                response_ms=0,
                severity="high",
                detail=f"Checker error: {type(r).__name__}: {r}",
                content_type=None,
            ))
            continue
        finding, nbytes = r
        if finding:
            finding.dataset_id = dataset.dataset_id
            finding.dataset_name = dataset.name
            findings.append(finding)
            total_bytes += nbytes

    # D-004: structurally not-applicable URLs — recorded without network checks
    for url, reason in dataset.na_urls:
        findings.append(Finding(
            dataset_id=dataset.dataset_id,
            dataset_name=dataset.name,
            url=url,
            result="not_applicable",
            http_status=None,
            redirect_chain=[],
            final_url=None,
            response_ms=0,
            severity="none",
            detail=reason,
        ))

    return findings, total_bytes


# ---------------------------------------------------------------------------
# Corpus (SQLite)
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    portal TEXT,
    portal_type TEXT,
    skill TEXT,
    skill_version TEXT,
    started_at TEXT,
    finished_at TEXT,
    datasets_checked INTEGER,
    urls_checked INTEGER,
    bytes_transferred INTEGER,
    llm_tokens INTEGER,
    est_cost_usd REAL,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT REFERENCES runs(run_id),
    portal TEXT,
    dataset_id TEXT,
    dataset_name TEXT,
    check_type TEXT,
    url TEXT,
    result TEXT,
    http_status INTEGER,
    redirect_chain TEXT,
    final_url TEXT,
    response_ms INTEGER,
    severity TEXT,
    detail TEXT,
    observed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_findings_portal_dataset
    ON findings(portal, dataset_id, observed_at);
"""


def init_corpus(corpus_path: Path) -> sqlite3.Connection:
    """Initialize or open the corpus database."""
    corpus_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(corpus_path))
    # busy_timeout first: the WAL switch itself can hit SQLITE_BUSY when
    # multiple portal runs open the corpus concurrently.
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    return conn


def write_run(conn: sqlite3.Connection, telemetry: RunTelemetry, notes: str = "") -> None:
    conn.execute(
        """INSERT INTO runs (run_id, portal, portal_type, skill, skill_version,
           started_at, finished_at, datasets_checked, urls_checked,
           bytes_transferred, llm_tokens, est_cost_usd, notes)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            telemetry.run_id, telemetry.portal, telemetry.portal_type,
            "link-rot-detector", SKILL_VERSION,
            telemetry.started_at, telemetry.finished_at,
            telemetry.datasets_checked, telemetry.urls_checked,
            telemetry.bytes_transferred, telemetry.llm_tokens,
            telemetry.est_cost_usd, notes,
        ),
    )
    conn.commit()


def write_findings(
    conn: sqlite3.Connection,
    run_id: str,
    portal: str,
    findings: list[Finding],
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    rows = [
        (
            run_id, portal, f.dataset_id, f.dataset_name, "link_rot",
            f.url, f.result, f.http_status, json.dumps(f.redirect_chain),
            f.final_url, f.response_ms, f.severity, f.detail, now,
        )
        for f in findings
    ]
    conn.executemany(
        """INSERT INTO findings (run_id, portal, dataset_id, dataset_name,
           check_type, url, result, http_status, redirect_chain, final_url,
           response_ms, severity, detail, observed_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        rows,
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def build_json_report(
    telemetry: RunTelemetry,
    findings: list[Finding],
) -> dict:
    summary = {k: 0 for k in RESULT_KEYS}
    for f in findings:
        summary[f.result] = summary.get(f.result, 0) + 1

    total = len(findings)
    # Checked = findings that involved a network request (excludes not_applicable)
    checked = total - summary["not_applicable"]
    pct_base = checked if checked else 1
    pct = {
        k: round(v / pct_base * 100, 1) if k != "not_applicable" else round(v / (total or 1) * 100, 1)
        for k, v in summary.items()
    }

    datasets_with_issues: dict[str, list[dict]] = {}
    for f in findings:
        if f.result in ("broken", "suspect"):
            datasets_with_issues.setdefault(f.dataset_id, []).append({
                "url": f.url,
                "result": f.result,
                "http_status": f.http_status,
                "detail": f.detail,
                "severity": f.severity,
            })

    return {
        "run_id": telemetry.run_id,
        "portal": telemetry.portal,
        "portal_type": telemetry.portal_type,
        "started_at": telemetry.started_at,
        "finished_at": telemetry.finished_at,
        "telemetry": {
            "wall_clock_s": telemetry.wall_clock_s,
            "datasets_checked": telemetry.datasets_checked,
            "urls_checked": telemetry.urls_checked,
            "bytes_transferred": telemetry.bytes_transferred,
            "llm_tokens": telemetry.llm_tokens,
            "est_cost_usd": telemetry.est_cost_usd,
            "projected_monthly_cost_weekly_runs": round(telemetry.est_cost_usd * 4.33, 4),
        },
        "summary": {**summary, "total": total, "checked": checked, "percentages": pct},
        "datasets_with_issues": datasets_with_issues,
        "all_findings": [asdict(f) for f in findings],
    }


def build_markdown_report(
    telemetry: RunTelemetry,
    findings: list[Finding],
    json_report: dict,
) -> str:
    summary = json_report["summary"]
    pct = summary["percentages"]
    tel = json_report["telemetry"]

    lines = [
        f"# GovClaw Link-Rot Report: {telemetry.portal}",
        "",
        f"**Run ID**: `{telemetry.run_id}`",
        f"**Date**: {telemetry.started_at}",
        f"**Portal type**: {telemetry.portal_type}",
        f"**Skill**: link-rot-detector v{SKILL_VERSION}",
        "",
        "## Summary",
        "",
        f"| Metric | Value |",
        f"|--------|-------|",
        f"| Datasets checked | {telemetry.datasets_checked} |",
        f"| URLs checked (network) | {summary['checked']} |",
        f"| OK | {summary['ok']} ({pct['ok']}%) |",
        f"| Redirected | {summary['redirected']} ({pct['redirected']}%) |",
        f"| Broken | {summary['broken']} ({pct['broken']}%) |",
        f"| Suspect | {summary['suspect']} ({pct['suspect']}%) |",
        f"| Not applicable (no check) | {summary['not_applicable']} |",
        "",
        "## Telemetry",
        "",
        f"| Metric | Value |",
        f"|--------|-------|",
        f"| Wall clock | {tel['wall_clock_s']:.1f}s |",
        f"| Bytes transferred | {tel['bytes_transferred']:,} |",
        f"| LLM tokens | {tel['llm_tokens']} |",
        f"| Estimated cost (this run) | ${tel['est_cost_usd']:.4f} |",
        f"| Projected monthly (weekly runs) | ${tel['projected_monthly_cost_weekly_runs']:.4f} |",
        "",
    ]

    # Top 20 broken links
    broken = [f for f in findings if f.result in ("broken", "suspect")]
    broken.sort(key=lambda f: (0 if f.severity == "high" else 1, f.dataset_name))

    if broken:
        lines.append("## Top Broken/Suspect Links (up to 20)")
        lines.append("")
        lines.append("| # | Dataset | URL | Status | Severity | Detail |")
        lines.append("|---|---------|-----|--------|----------|--------|")
        for i, f in enumerate(broken[:20], 1):
            url_short = f.url[:80] + ("..." if len(f.url) > 80 else "")
            status_str = str(f.http_status) if f.http_status else "N/A"
            lines.append(
                f"| {i} | {f.dataset_name[:40]} | {url_short} | {status_str} | {f.severity} | {f.detail[:60]} |"
            )
        lines.append("")

    lines.extend([
        "## Methodology",
        "",
        "This report was generated by the GovClaw Link-Rot Detector skill. Each URL",
        "was checked using HTTP HEAD with GET fallback, following up to 10 redirects.",
        "Politeness constraints: configurable concurrency, per-host rate limiting,",
        "and single-retry backoff on HTTP 429.",
        "",
        "URLs that are structurally inapplicable for a dataset's type (e.g. Socrata",
        "tabular exports of map/chart/href resources) are classified `not_applicable`",
        "without a network request and are excluded from broken-link rates.",
        "",
        "Classification follows ISO/IEC 25012 data quality dimensions for",
        "Accessibility and Availability: a URL that cannot be reached (broken) or",
        "returns unexpected content (suspect) degrades both dimensions.",
        "",
        "---",
        f"*Generated by GovClaw Link-Rot Detector v{SKILL_VERSION}*",
    ])

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main orchestrator
# ---------------------------------------------------------------------------


async def run_portal(
    portal: str,
    portal_type: str = "socrata",
    limit: int | None = None,
    concurrency: int = DEFAULT_CONCURRENCY,
    rate_limit: float = DEFAULT_RATE_LIMIT,
    timeout: float = DEFAULT_TIMEOUT,
    corpus_path: Path = Path("corpus/govclaw_corpus.sqlite"),
    output_dir: Path = Path("reports"),
    log_prefix: str = "govclaw",
) -> dict:
    """Run a full link-rot check against one portal. Returns the JSON report."""
    if portal_type not in ADAPTERS:
        raise ValueError(f"Unknown portal type: {portal_type} (expected one of {sorted(ADAPTERS)})")

    output_dir.mkdir(parents=True, exist_ok=True)

    run_id = f"run-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
    started_at = datetime.now(timezone.utc).isoformat()
    wall_start = time.monotonic()

    telemetry = RunTelemetry(
        run_id=run_id,
        portal=portal,
        portal_type=portal_type,
        started_at=started_at,
    )

    print(f"[{log_prefix}] Starting link-rot check on {portal} ({portal_type})")
    print(f"[{log_prefix}] Run ID: {run_id}")
    if limit:
        print(f"[{log_prefix}] Limit: {limit} datasets (smoke mode)")

    # 1. Enumerate catalog
    enumerate_catalog = ADAPTERS[portal_type]
    async with httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT},
        # Catalog enumeration follows redirects (http→https, apex→www) so a
        # portal-level 301 doesn't fail the whole run. Link *checking* keeps
        # follow_redirects=False to record chains manually.
        follow_redirects=True,
        timeout=httpx.Timeout(60.0),
    ) as catalog_client:
        print(f"[{log_prefix}] Enumerating catalog...")
        datasets = await enumerate_catalog(catalog_client, portal, limit)
        telemetry.datasets_checked = len(datasets)
        n_urls = sum(len(d.urls) for d in datasets)
        n_na = sum(len(d.na_urls) for d in datasets)
        print(f"[{log_prefix}] Found {len(datasets)} datasets, {n_urls} URLs to check"
              f" ({n_na} not-applicable, skipped)")

    # 2. Check URLs
    rate_limiter = HostRateLimiter(rate_limit)
    semaphore = asyncio.Semaphore(concurrency)
    all_findings: list[Finding] = []
    total_bytes = 0

    async with httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT},
        follow_redirects=False,
        timeout=httpx.Timeout(timeout),
    ) as check_client:
        print(f"[{log_prefix}] Checking URLs...")
        for i, ds in enumerate(datasets, 1):
            ds_findings, ds_bytes = await check_dataset_urls(
                check_client, ds, rate_limiter, timeout, semaphore,
            )
            all_findings.extend(ds_findings)
            total_bytes += ds_bytes
            if i % 50 == 0 or i == len(datasets):
                elapsed = time.monotonic() - wall_start
                print(f"[{log_prefix}] Progress: {i}/{len(datasets)} datasets ({elapsed:.0f}s)")

    # 3. Finalize telemetry
    wall_end = time.monotonic()
    telemetry.finished_at = datetime.now(timezone.utc).isoformat()
    telemetry.urls_checked = sum(1 for f in all_findings if f.result != "not_applicable")
    telemetry.bytes_transferred = total_bytes
    telemetry.llm_tokens = 0  # No LLM usage in this skill
    telemetry.wall_clock_s = round(wall_end - wall_start, 2)
    telemetry.est_cost_usd = 0.0  # pure HTTP, no LLM

    # 4. Write corpus
    print(f"[{log_prefix}] Writing corpus...")
    conn = init_corpus(corpus_path)
    # Smoke runs are tagged so findings_page.py never publishes them (rule 44)
    write_run(conn, telemetry, notes=f"smoke:limit={limit}" if limit else "")
    write_findings(conn, run_id, portal, all_findings)
    conn.close()

    # 5. Generate reports
    print(f"[{log_prefix}] Generating reports...")
    json_report = build_json_report(telemetry, all_findings)
    md_report = build_markdown_report(telemetry, all_findings, json_report)

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    json_path = output_dir / f"link-rot-{portal}-{timestamp}.json"
    md_path = output_dir / f"link-rot-{portal}-{timestamp}.md"

    json_path.write_text(json.dumps(json_report, indent=2))
    md_path.write_text(md_report)

    print(f"[{log_prefix}] Reports written:")
    print(f"  JSON: {json_path}")
    print(f"  Markdown: {md_path}")

    # Print summary
    s = json_report["summary"]
    print(f"[{log_prefix}] === RESULTS: {portal} ===")
    print(f"  Datasets: {telemetry.datasets_checked}")
    print(f"  URLs checked: {s['checked']}")
    print(f"  OK: {s['ok']} ({s['percentages']['ok']}%)")
    print(f"  Redirected: {s['redirected']} ({s['percentages']['redirected']}%)")
    print(f"  Broken: {s['broken']} ({s['percentages']['broken']}%)")
    print(f"  Suspect: {s['suspect']} ({s['percentages']['suspect']}%)")
    print(f"  Not applicable: {s['not_applicable']}")
    print(f"  Wall clock: {telemetry.wall_clock_s}s")
    print(f"  Run ID: {run_id}")

    return json_report


def main() -> int:
    parser = argparse.ArgumentParser(
        description="GovClaw Link-Rot Detector for Socrata/CKAN/DKAN portals",
    )
    parser.add_argument(
        "--portal", default="data.ny.gov",
        help="Portal domain (default: data.ny.gov)",
    )
    parser.add_argument(
        "--portal-type", default="socrata", choices=sorted(ADAPTERS),
        help="Portal software type (default: socrata)",
    )
    parser.add_argument(
        "--limit", type=int, default=None,
        help="Limit to N datasets (smoke/subset mode)",
    )
    parser.add_argument(
        "--concurrency", type=int, default=DEFAULT_CONCURRENCY,
        help=f"Max concurrent requests (default: {DEFAULT_CONCURRENCY})",
    )
    parser.add_argument(
        "--rate-limit", type=float, default=DEFAULT_RATE_LIMIT,
        help=f"Max requests/sec/host (default: {DEFAULT_RATE_LIMIT})",
    )
    parser.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT,
        help=f"Per-request timeout in seconds (default: {DEFAULT_TIMEOUT})",
    )
    parser.add_argument(
        "--corpus", default="corpus/govclaw_corpus.sqlite",
        help="Path to corpus SQLite (default: corpus/govclaw_corpus.sqlite)",
    )
    parser.add_argument(
        "--output-dir", default="reports",
        help="Output directory for reports (default: reports/)",
    )
    args = parser.parse_args()
    asyncio.run(run_portal(
        portal=args.portal,
        portal_type=args.portal_type,
        limit=args.limit,
        concurrency=args.concurrency,
        rate_limit=args.rate_limit,
        timeout=args.timeout,
        corpus_path=Path(args.corpus),
        output_dir=Path(args.output_dir),
    ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
