#!/usr/bin/env python3
"""
GovClaw Link-Rot Detector — data.ny.gov (Socrata Discovery API)

Crawls a Socrata portal's dataset catalog, checks all discoverable URLs for
link rot, writes findings to a portal-agnostic SQLite corpus, and emits
JSON + Markdown reports with cost telemetry.

Usage:
    python link_rot_detector.py [--portal data.ny.gov] [--limit N] [--concurrency N]
                                [--rate-limit N] [--timeout N] [--corpus PATH]
                                [--output-dir PATH]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

USER_AGENT = "GovClawBot/0.1 (+https://govclaw.ai; data-quality research)"
SKILL_VERSION = "0.1.0"
DISCOVERY_API = "https://api.us.socrata.com/api/catalog/v1"
DEFAULT_CONCURRENCY = 4
DEFAULT_RATE_LIMIT = 5  # req/s/host
DEFAULT_TIMEOUT = 15  # seconds
MAX_REDIRECTS = 10
PAGE_SIZE = 100  # Socrata pagination

# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class DatasetInfo:
    dataset_id: str
    name: str
    description: str
    landing_url: str
    last_updated: str
    update_cadence: str
    urls: list[str] = field(default_factory=list)


@dataclass
class Finding:
    dataset_id: str
    dataset_name: str
    url: str
    result: str  # ok | redirected | broken | suspect
    http_status: int | None
    redirect_chain: list[str]
    final_url: str | None
    response_ms: int
    severity: str  # high | medium | low | none
    detail: str
    content_type: str | None = None


@dataclass
class RunTelemetry:
    run_id: str
    portal: str
    portal_type: str
    started_at: str
    finished_at: str | None = None
    datasets_checked: int = 0
    urls_checked: int = 0
    bytes_transferred: int = 0
    llm_tokens: int = 0
    est_cost_usd: float = 0.0
    wall_clock_s: float = 0.0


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
            if next_allowed > now:
                await asyncio.sleep(next_allowed - now)
            self._buckets[host] = max(now, next_allowed) + (1.0 / self._rate)


# ---------------------------------------------------------------------------
# Catalog enumeration (Socrata Discovery API)
# ---------------------------------------------------------------------------


async def enumerate_catalog(
    client: httpx.AsyncClient,
    portal: str,
    limit: int | None = None,
) -> list[DatasetInfo]:
    """Paginate through the Socrata Discovery API and collect datasets."""
    datasets: list[DatasetInfo] = []
    offset = 0

    while True:
        params: dict[str, Any] = {
            "domains": portal,
            "search_context": portal,
            "limit": PAGE_SIZE,
            "offset": offset,
        }
        resp = await client.get(DISCOVERY_API, params=params)
        resp.raise_for_status()
        body = resp.json()

        results = body.get("results", [])
        if not results:
            break

        for item in results:
            resource = item.get("resource", {})
            link = item.get("link", "")
            metadata = item.get("metadata", {})

            ds = DatasetInfo(
                dataset_id=resource.get("id", ""),
                name=resource.get("name", ""),
                description=resource.get("description", "")[:500],
                landing_url=link if link else f"https://{portal}/d/{resource.get('id', '')}",
                last_updated=resource.get("updatedAt", ""),
                update_cadence=_extract_cadence(metadata),
            )

            # Collect checkable URLs
            urls = set()
            if ds.landing_url:
                urls.add(ds.landing_url)

            # Distribution / download endpoints
            permalink = item.get("permalink", "")
            if permalink:
                urls.add(permalink if permalink.startswith("http") else f"https://{portal}{permalink}")

            # Socrata-specific download URLs
            if ds.dataset_id:
                urls.add(f"https://{portal}/api/views/{ds.dataset_id}/rows.csv?accessType=DOWNLOAD")
                urls.add(f"https://{portal}/api/views/{ds.dataset_id}/rows.json?accessType=DOWNLOAD")

            ds.urls = list(urls)
            datasets.append(ds)

            if limit and len(datasets) >= limit:
                return datasets

        offset += PAGE_SIZE
        if offset >= body.get("resultSetSize", 0):
            break

    return datasets


def _extract_cadence(metadata: dict) -> str:
    """Best-effort extraction of update cadence from Socrata metadata."""
    domain_meta = metadata.get("domain_metadata", [])
    for entry in domain_meta:
        key = entry.get("key", "").lower()
        if "update" in key or "cadence" in key or "frequency" in key:
            return entry.get("value", "")
    return ""


# ---------------------------------------------------------------------------
# URL extraction helpers
# ---------------------------------------------------------------------------

# Content types that suggest an error page masquerading as a data file
DATA_CONTENT_TYPES = {
    "text/csv",
    "application/json",
    "application/xml",
    "text/xml",
    "application/zip",
    "application/octet-stream",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/geo+json",
    "application/pdf",
}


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
    from urllib.parse import urlparse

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
        # HEAD first (some gov servers reject HEAD, so fall back to GET)
        resp = await client.head(url, timeout=timeout, follow_redirects=False)
        bytes_transferred += len(resp.content)

        # If HEAD returns 405 or other client errors suggesting method not allowed, try GET
        if resp.status_code in (405, 403, 400):
            resp = await client.get(url, timeout=timeout, follow_redirects=False)
            bytes_transferred += len(resp.content)

        # Manually follow redirects to capture chain
        hops = 0
        while resp.is_redirect and hops < MAX_REDIRECTS:
            location = resp.headers.get("location", "")
            if not location:
                break
            redirect_chain.append(location)
            # Resolve relative redirects
            if not location.startswith("http"):
                from urllib.parse import urljoin
                location = urljoin(str(resp.url), location)
            resp = await client.head(location, timeout=timeout, follow_redirects=False)
            bytes_transferred += len(resp.content)
            if resp.status_code in (405, 403, 400):
                resp = await client.get(location, timeout=timeout, follow_redirects=False)
                bytes_transferred += len(resp.content)
            hops += 1

        http_status = resp.status_code
        final_url = str(resp.url)
        content_type = resp.headers.get("content-type", "").split(";")[0].strip().lower()
        response_ms = int((time.monotonic() - start) * 1000)

        # Classify
        if 200 <= http_status < 300:
            # Check for suspect: data URL returning HTML (potential soft-404)
            if _is_data_url(url) and content_type and "html" in content_type:
                result = "suspect"
                severity = "medium"
                detail = f"Expected data content-type, got {content_type}"
            elif redirect_chain:
                result = "redirected"
                severity = "low"
                permanence = "permanent" if any(
                    r == 301 for r in []  # we don't store intermediate codes; note in detail
                ) else "unknown-permanence"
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

    for r in results:
        if isinstance(r, Exception):
            # Individual URL failure never aborts the run
            continue
        finding, nbytes = r
        if finding:
            finding.dataset_id = dataset.dataset_id
            finding.dataset_name = dataset.name
            findings.append(finding)
            total_bytes += nbytes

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
    summary = {
        "ok": 0, "redirected": 0, "broken": 0, "suspect": 0,
    }
    for f in findings:
        summary[f.result] = summary.get(f.result, 0) + 1

    total = len(findings)
    pct = {k: round(v / total * 100, 1) if total else 0.0 for k, v in summary.items()}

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
        "summary": {**summary, "total": total, "percentages": pct},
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
        f"**Skill**: link-rot-detector v{SKILL_VERSION}",
        "",
        "## Summary",
        "",
        f"| Metric | Value |",
        f"|--------|-------|",
        f"| Datasets checked | {telemetry.datasets_checked} |",
        f"| URLs checked | {summary['total']} |",
        f"| OK | {summary['ok']} ({pct['ok']}%) |",
        f"| Redirected | {summary['redirected']} ({pct['redirected']}%) |",
        f"| Broken | {summary['broken']} ({pct['broken']}%) |",
        f"| Suspect | {summary['suspect']} ({pct['suspect']}%) |",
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
        "Politeness constraints: configurable concurrency and per-host rate limiting.",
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


async def run(args: argparse.Namespace) -> int:
    portal = args.portal
    limit = args.limit
    concurrency = args.concurrency
    rate_limit = args.rate_limit
    timeout = args.timeout
    corpus_path = Path(args.corpus)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    run_id = f"run-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
    started_at = datetime.now(timezone.utc).isoformat()
    wall_start = time.monotonic()

    telemetry = RunTelemetry(
        run_id=run_id,
        portal=portal,
        portal_type="socrata",
        started_at=started_at,
    )

    print(f"[govclaw] Starting link-rot check on {portal}")
    print(f"[govclaw] Run ID: {run_id}")
    if limit:
        print(f"[govclaw] Limit: {limit} datasets (smoke mode)")

    # 1. Enumerate catalog
    async with httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT},
        follow_redirects=False,
        timeout=httpx.Timeout(30.0),
    ) as catalog_client:
        print("[govclaw] Enumerating catalog...")
        datasets = await enumerate_catalog(catalog_client, portal, limit)
        telemetry.datasets_checked = len(datasets)
        print(f"[govclaw] Found {len(datasets)} datasets, {sum(len(d.urls) for d in datasets)} URLs to check")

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
        print("[govclaw] Checking URLs...")
        for i, ds in enumerate(datasets, 1):
            ds_findings, ds_bytes = await check_dataset_urls(
                check_client, ds, rate_limiter, timeout, semaphore,
            )
            all_findings.extend(ds_findings)
            total_bytes += ds_bytes
            if i % 10 == 0 or i == len(datasets):
                print(f"[govclaw] Progress: {i}/{len(datasets)} datasets checked")

    # 3. Finalize telemetry
    wall_end = time.monotonic()
    telemetry.finished_at = datetime.now(timezone.utc).isoformat()
    telemetry.urls_checked = len(all_findings)
    telemetry.bytes_transferred = total_bytes
    telemetry.llm_tokens = 0  # No LLM usage in this skill
    telemetry.wall_clock_s = round(wall_end - wall_start, 2)
    # Cost estimate: only compute/network costs, no LLM
    # Rough estimate: negligible for pure HTTP checks
    telemetry.est_cost_usd = 0.0

    # 4. Write corpus
    print("[govclaw] Writing corpus...")
    conn = init_corpus(corpus_path)
    write_run(conn, telemetry)
    write_findings(conn, run_id, portal, all_findings)
    conn.close()

    # 5. Generate reports
    print("[govclaw] Generating reports...")
    json_report = build_json_report(telemetry, all_findings)
    md_report = build_markdown_report(telemetry, all_findings, json_report)

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    json_path = output_dir / f"link-rot-{portal}-{timestamp}.json"
    md_path = output_dir / f"link-rot-{portal}-{timestamp}.md"

    json_path.write_text(json.dumps(json_report, indent=2))
    md_path.write_text(md_report)

    print(f"[govclaw] Reports written:")
    print(f"  JSON: {json_path}")
    print(f"  Markdown: {md_path}")
    print()

    # Print summary
    s = json_report["summary"]
    print(f"[govclaw] === RESULTS ===")
    print(f"  Datasets: {telemetry.datasets_checked}")
    print(f"  URLs checked: {s['total']}")
    print(f"  OK: {s['ok']} ({s['percentages']['ok']}%)")
    print(f"  Redirected: {s['redirected']} ({s['percentages']['redirected']}%)")
    print(f"  Broken: {s['broken']} ({s['percentages']['broken']}%)")
    print(f"  Suspect: {s['suspect']} ({s['percentages']['suspect']}%)")
    print(f"  Wall clock: {telemetry.wall_clock_s}s")
    print(f"  Run ID: {run_id}")

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="GovClaw Link-Rot Detector for Socrata portals",
    )
    parser.add_argument(
        "--portal", default="data.ny.gov",
        help="Socrata portal domain (default: data.ny.gov)",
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
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
