#!/usr/bin/env python3
"""
GovClaw — run link-rot checks across all configured portals (Spec 003 R7).

Reads a JSON config listing portals, runs each portal's full link-rot check,
and appends all results to the shared corpus. Portals run concurrently —
they are distinct hosts, and the per-host token-bucket rate limiter inside
each run preserves Spec 001 politeness limits.

Usage:
    python run_all_portals.py [--config portals.json] [--limit N]
                              [--corpus PATH] [--output-dir PATH]
                              [--sequential]

Designed to be invoked by a weekly scheduler (placement DEFERRED, D-003 —
GitHub Actions cron on this repo is the zero-infra default candidate).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

from link_rot_detector import run_portal

DEFAULT_CONFIG = Path(__file__).parent / "portals.json"


async def run_all(args: argparse.Namespace) -> int:
    config_path = Path(args.config)
    config = json.loads(config_path.read_text())
    portals = config["portals"]

    print(f"[run-all] {len(portals)} portals configured: "
          + ", ".join(f"{p['portal']} ({p['type']})" for p in portals))
    wall_start = time.monotonic()

    async def _one(p: dict) -> tuple[str, dict | None]:
        try:
            report = await run_portal(
                portal=p["portal"],
                portal_type=p["type"],
                limit=args.limit,
                concurrency=p.get("concurrency", 4),
                rate_limit=p.get("rate_limit", 5),
                timeout=p.get("timeout", 15),
                corpus_path=Path(args.corpus),
                output_dir=Path(args.output_dir),
                log_prefix=p["portal"],
            )
            return p["portal"], report
        except Exception as e:
            print(f"[run-all] FAILED {p['portal']}: {type(e).__name__}: {e}")
            return p["portal"], None

    if args.sequential:
        results = [await _one(p) for p in portals]
    else:
        results = await asyncio.gather(*[_one(p) for p in portals])

    wall = time.monotonic() - wall_start
    print(f"\n[run-all] === ALL PORTALS COMPLETE in {wall:.0f}s ({wall/60:.1f} min) ===")
    failed = [portal for portal, report in results if report is None]
    for portal, report in results:
        if report is None:
            print(f"  {portal}: FAILED")
        else:
            s = report["summary"]
            t = report["telemetry"]
            print(f"  {portal}: {t['datasets_checked']} datasets, {s['checked']} URLs, "
                  f"broken {s['broken']} ({s['percentages']['broken']}%), "
                  f"{t['wall_clock_s']:.0f}s")

    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run link-rot checks on all configured portals")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG),
                        help=f"Portal config JSON (default: {DEFAULT_CONFIG})")
    parser.add_argument("--limit", type=int, default=None,
                        help="Limit datasets per portal (smoke mode)")
    parser.add_argument("--corpus", default="corpus/govclaw_corpus.sqlite",
                        help="Path to corpus SQLite")
    parser.add_argument("--output-dir", default="reports",
                        help="Output directory for reports")
    parser.add_argument("--sequential", action="store_true",
                        help="Run portals one at a time instead of concurrently")
    args = parser.parse_args()
    return asyncio.run(run_all(args))


if __name__ == "__main__":
    sys.exit(main())
