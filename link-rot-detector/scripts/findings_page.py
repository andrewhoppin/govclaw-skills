#!/usr/bin/env python3
"""
GovClaw findings page generator (Spec 003 R4/R5).

Reads the longitudinal corpus, takes the LATEST run per portal, and emits a
static HTML findings page: "The State of Government Open Data: Link Rot".

Every number on the page is computed by the SQL in this file, directly from
the corpus (standing rule 44). Run with --verify to print each published
number alongside the query that produced it.

Usage:
    python findings_page.py [--corpus PATH] [--output PATH] [--verify]
"""

from __future__ import annotations

import argparse
import html
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

# Latest run per portal (the publication snapshot). Smoke runs (--limit)
# are tagged `smoke:` in runs.notes and excluded so they can never become
# the published snapshot (rule 44 integrity).
LATEST_RUNS_SQL = """
SELECT r.run_id, r.portal, r.portal_type, r.started_at, r.datasets_checked
FROM runs r
JOIN (
    SELECT portal, MAX(started_at) AS max_started
    FROM runs
    WHERE COALESCE(notes, '') NOT LIKE 'smoke:%'
    GROUP BY portal
) latest ON latest.portal = r.portal AND latest.max_started = r.started_at
WHERE COALESCE(r.notes, '') NOT LIKE 'smoke:%'
ORDER BY r.portal
"""

# Per-portal result counts for one run (not_applicable excluded from checked)
PORTAL_COUNTS_SQL = """
SELECT result, COUNT(*) FROM findings
WHERE run_id = ?
GROUP BY result
"""

# Notable broken examples for one run: distinct datasets, concrete fixable
# failures first (definite HTTP errors before timeouts/connection issues)
NOTABLE_SQL = """
SELECT dataset_name, url, http_status, detail FROM (
    SELECT dataset_name, url, http_status, detail,
           ROW_NUMBER() OVER (
               PARTITION BY dataset_id
               ORDER BY (http_status IS NULL), http_status
           ) AS rn
    FROM findings
    WHERE run_id = ? AND result = 'broken'
)
WHERE rn = 1
ORDER BY (http_status IS NULL), http_status, dataset_name
LIMIT 3
"""

# Cross-portal broken-rate comparison (R3 success criterion)
CROSS_PORTAL_SQL = """
SELECT f.portal,
       SUM(CASE WHEN f.result != 'not_applicable' THEN 1 ELSE 0 END) AS checked,
       SUM(CASE WHEN f.result = 'broken' THEN 1 ELSE 0 END) AS broken,
       COALESCE(ROUND(100.0 * SUM(CASE WHEN f.result = 'broken' THEN 1 ELSE 0 END)
             / NULLIF(SUM(CASE WHEN f.result != 'not_applicable' THEN 1 ELSE 0 END), 0), 2), 0.0) AS broken_pct
FROM findings f
JOIN (
    SELECT r.run_id FROM runs r
    JOIN (SELECT portal, MAX(started_at) AS m FROM runs
          WHERE COALESCE(notes, '') NOT LIKE 'smoke:%' GROUP BY portal) x
      ON x.portal = r.portal AND x.m = r.started_at
    WHERE COALESCE(r.notes, '') NOT LIKE 'smoke:%'
) latest ON latest.run_id = f.run_id
GROUP BY f.portal
ORDER BY broken_pct DESC
"""

PORTAL_LABELS = {
    "socrata": "Socrata",
    "ckan": "CKAN",
    "dkan": "DKAN",
}


def gather(corpus_path: Path) -> dict:
    conn = sqlite3.connect(str(corpus_path))
    conn.row_factory = sqlite3.Row

    runs = [dict(r) for r in conn.execute(LATEST_RUNS_SQL)]
    if not runs:
        raise SystemExit("No runs in corpus — run the detector first.")

    portals = []
    for run in runs:
        counts = {row[0]: row[1] for row in conn.execute(PORTAL_COUNTS_SQL, (run["run_id"],))}
        checked = sum(v for k, v in counts.items() if k != "not_applicable")
        notable = [dict(r) for r in conn.execute(NOTABLE_SQL, (run["run_id"],))]
        portals.append({
            **run,
            "counts": counts,
            "checked": checked,
            "broken": counts.get("broken", 0),
            "redirected": counts.get("redirected", 0),
            "suspect": counts.get("suspect", 0),
            "not_applicable": counts.get("not_applicable", 0),
            "broken_pct": round(counts.get("broken", 0) / checked * 100, 1) if checked else 0.0,
            "redirected_pct": round(counts.get("redirected", 0) / checked * 100, 1) if checked else 0.0,
            "notable": notable,
        })

    cross = [dict(r) for r in conn.execute(CROSS_PORTAL_SQL)]

    totals = {
        "portals": len(portals),
        "datasets": sum(p["datasets_checked"] for p in portals),
        "checked": sum(p["checked"] for p in portals),
        "broken": sum(p["broken"] for p in portals),
        "redirected": sum(p["redirected"] for p in portals),
    }
    totals["broken_pct"] = round(totals["broken"] / totals["checked"] * 100, 1) if totals["checked"] else 0.0
    totals["redirected_pct"] = round(totals["redirected"] / totals["checked"] * 100, 1) if totals["checked"] else 0.0

    conn.close()
    return {"runs": runs, "portals": portals, "cross": cross, "totals": totals}


def verify(corpus_path: Path) -> None:
    """Rule 44: print every published number with the SQL that produced it."""
    data = gather(corpus_path)
    print("=== RULE 44 VERIFICATION — published numbers vs corpus SQL ===\n")
    print("Headline (sums over latest run per portal; LATEST_RUNS_SQL + PORTAL_COUNTS_SQL):")
    for k, v in data["totals"].items():
        print(f"  {k}: {v}")
    print("\nPer-portal cards (PORTAL_COUNTS_SQL per latest run_id):")
    for p in data["portals"]:
        print(f"  {p['portal']} [{p['run_id']}]: datasets={p['datasets_checked']} "
              f"checked={p['checked']} broken={p['broken']} ({p['broken_pct']}%) "
              f"redirected={p['redirected']} ({p['redirected_pct']}%) "
              f"suspect={p['suspect']} not_applicable={p['not_applicable']}")
    print("\nCross-portal broken-rate query (CROSS_PORTAL_SQL):")
    for row in data["cross"]:
        print(f"  {row['portal']}: {row['broken']}/{row['checked']} = {row['broken_pct']}%")


def _esc(s) -> str:
    return html.escape(str(s if s is not None else ""))


def render(data: dict, month_label: str) -> str:
    t = data["totals"]

    portal_cards = []
    for p in data["portals"]:
        notable_rows = ""
        if p["notable"]:
            items = "".join(
                f"<li><span class='ds-name'>{_esc((n['dataset_name'] or '')[:70])}</span> "
                f"<span class='ds-status'>{_esc((n['detail'] or '')[:60]) or 'unreachable'}</span></li>"
                for n in p["notable"]
            )
            notable_rows = (
                "<p class='fix-label'>Where to start fixing</p>"
                f"<ul class='notable'>{items}</ul>"
            )
        else:
            notable_rows = "<p class='fix-label clean'>No broken links found in this run.</p>"

        na_note = ""
        if p["not_applicable"]:
            na_note = (f"<p class='na-note'>{p['not_applicable']:,} structurally inapplicable "
                       f"export URLs excluded (non-tabular resources).</p>")

        portal_cards.append(f"""
        <div class="portal-card">
            <div class="portal-head">
                <span class="portal-name">{_esc(p['portal'])}</span>
                <span class="portal-type">{_esc(PORTAL_LABELS.get(p['portal_type'], p['portal_type']))}</span>
            </div>
            <div class="portal-stats">
                <div class="stat"><span class="num">{p['datasets_checked']:,}</span><span class="lbl">datasets</span></div>
                <div class="stat"><span class="num">{p['checked']:,}</span><span class="lbl">URLs checked</span></div>
                <div class="stat"><span class="num accent">{p['broken_pct']}%</span><span class="lbl">broken</span></div>
                <div class="stat"><span class="num">{p['redirected_pct']}%</span><span class="lbl">redirected</span></div>
            </div>
            {notable_rows}
            {na_note}
        </div>""")

    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>The State of Government Open Data: Link Rot — {month_label} | GovClaw</title>
    <meta name="description" content="Link-rot findings across {t['portals']} US government open-data portals: {t['checked']:,} URLs checked, {t['broken_pct']}% broken. Reproducible methodology, free skill.">
    <meta property="og:title" content="The State of Government Open Data: Link Rot — {month_label}">
    <meta property="og:description" content="{t['checked']:,} URLs checked across {t['portals']} government portals. {t['broken_pct']}% broken, {t['redirected_pct']}% redirected. Here's what to fix.">
    <meta property="og:type" content="article">
    <meta property="og:url" content="https://govclaw.ai/findings">
    <link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect x='12' y='12' width='8' height='8' fill='%23b91c1c'/%3E%3C/svg%3E">
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
    <style>
        :root {{
            --ink: #0a0e1a; --paper: #fafaf7; --muted: #475569;
            --rule: #e5e7eb; --accent: #b91c1c; --warm: #f5f1e8;
            --max-width: 760px;
        }}
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{
            font-family: 'Inter', system-ui, -apple-system, sans-serif;
            color: var(--ink); background: var(--paper);
            line-height: 1.65; font-size: 17px;
            -webkit-font-smoothing: antialiased;
        }}
        .container {{ max-width: var(--max-width); margin: 0 auto; padding: 4.5rem 1.75rem 5rem; }}
        .wordmark {{
            font-family: 'JetBrains Mono', monospace; font-size: 0.875rem; font-weight: 500;
            letter-spacing: 0.05em; text-transform: uppercase; color: var(--ink);
            display: inline-flex; align-items: center; gap: 0.6rem; margin-bottom: 4rem;
            text-decoration: none;
        }}
        .wordmark::before {{ content: ''; width: 8px; height: 8px; background: var(--accent); }}
        .series {{
            font-family: 'JetBrains Mono', monospace; font-size: 0.8125rem;
            text-transform: uppercase; letter-spacing: 0.08em; color: var(--accent);
            margin-bottom: 1rem;
        }}
        h1 {{ font-size: 2.25rem; font-weight: 700; line-height: 1.15; letter-spacing: -0.025em; margin-bottom: 1.25rem; }}
        .lede {{ font-size: 1.1875rem; color: var(--muted); margin-bottom: 3rem; max-width: 620px; }}
        h2 {{
            font-size: 0.8125rem; font-family: 'JetBrains Mono', monospace; font-weight: 500;
            text-transform: uppercase; letter-spacing: 0.08em; color: var(--accent);
            margin: 3rem 0 1.25rem;
        }}
        p {{ margin-bottom: 1.1rem; }}
        .headline-stats {{
            display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
            gap: 1px; background: var(--rule); border: 1px solid var(--rule);
            border-radius: 4px; overflow: hidden; margin-bottom: 1rem;
        }}
        .headline-stats .cell {{ background: white; padding: 1.25rem 1rem; text-align: center; }}
        .headline-stats .num {{
            display: block; font-family: 'JetBrains Mono', monospace;
            font-size: 1.75rem; font-weight: 500;
        }}
        .headline-stats .num.accent {{ color: var(--accent); }}
        .headline-stats .lbl {{
            font-family: 'JetBrains Mono', monospace; font-size: 0.6875rem;
            text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted);
        }}
        .portal-card {{
            background: white; border: 1px solid var(--rule); border-left: 3px solid var(--ink);
            border-radius: 0 4px 4px 0; padding: 1.5rem 1.75rem; margin-bottom: 1.25rem;
        }}
        .portal-head {{ display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 1rem; }}
        .portal-name {{ font-family: 'JetBrains Mono', monospace; font-weight: 500; font-size: 1.0625rem; }}
        .portal-type {{
            font-family: 'JetBrains Mono', monospace; font-size: 0.6875rem;
            text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted);
            border: 1px solid var(--rule); border-radius: 3px; padding: 0.15rem 0.5rem;
        }}
        .portal-stats {{ display: flex; flex-wrap: wrap; gap: 1.75rem; margin-bottom: 1rem; }}
        .portal-stats .num {{ display: block; font-family: 'JetBrains Mono', monospace; font-size: 1.25rem; font-weight: 500; }}
        .portal-stats .num.accent {{ color: var(--accent); }}
        .portal-stats .lbl {{ font-size: 0.75rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; font-family: 'JetBrains Mono', monospace; }}
        .fix-label {{
            font-family: 'JetBrains Mono', monospace; font-size: 0.75rem;
            text-transform: uppercase; letter-spacing: 0.06em; color: var(--ink);
            margin: 0.75rem 0 0.4rem;
        }}
        .fix-label.clean {{ color: var(--muted); margin-bottom: 0; }}
        ul.notable {{ list-style: none; }}
        ul.notable li {{
            font-size: 0.9rem; padding: 0.4rem 0; border-top: 1px solid var(--rule);
            display: flex; justify-content: space-between; gap: 1rem; flex-wrap: wrap;
        }}
        .ds-name {{ font-weight: 500; }}
        .ds-status {{ font-family: 'JetBrains Mono', monospace; font-size: 0.75rem; color: var(--muted); }}
        .na-note {{ font-size: 0.8125rem; color: var(--muted); margin: 0.6rem 0 0; }}
        .mission {{
            background: var(--warm); border-left: 3px solid var(--accent);
            padding: 1.75rem 2rem; border-radius: 0 4px 4px 0; margin: 1rem 0;
        }}
        .mission p:last-child {{ margin-bottom: 0; }}
        pre {{
            background: var(--ink); color: var(--paper); font-family: 'JetBrains Mono', monospace;
            font-size: 0.8125rem; line-height: 1.6; padding: 1.25rem 1.5rem;
            border-radius: 4px; overflow-x: auto; margin-bottom: 1.1rem;
        }}
        a {{ color: var(--ink); }}
        .contact-link {{
            display: inline-flex; align-items: center; gap: 0.6rem;
            font-family: 'JetBrains Mono', monospace; font-size: 1rem; font-weight: 500;
            color: var(--ink); background: white; border: 1px solid var(--ink);
            border-radius: 4px; padding: 0.85rem 1.25rem; text-decoration: none; margin-top: 0.5rem;
        }}
        .contact-link:hover {{ background: var(--ink); color: var(--paper); }}
        .contact-link::before {{ content: '→'; color: var(--accent); font-weight: 700; }}
        footer {{
            margin-top: 5rem; padding-top: 1.75rem; border-top: 1px solid var(--rule);
            display: flex; flex-wrap: wrap; justify-content: space-between; gap: 1rem;
            font-family: 'JetBrains Mono', monospace; font-size: 0.75rem; color: var(--muted);
            text-transform: uppercase; letter-spacing: 0.05em;
        }}
        ::selection {{ background: var(--accent); color: var(--paper); }}
        @media (max-width: 480px) {{
            body {{ font-size: 16px; }} h1 {{ font-size: 1.75rem; }}
            .container {{ padding: 2.5rem 1.25rem 4rem; }}
        }}
    </style>
</head>
<body>
    <div class="container">
        <a class="wordmark" href="https://govclaw.ai">GovClaw</a>

        <p class="series">The State of Government Open Data · No. 1</p>
        <h1>Link Rot — {month_label}</h1>
        <p class="lede">We checked every discoverable URL on {t['portals']} US government open-data portals — {t['datasets']:,} datasets, {t['checked']:,} URLs. Here's what's working, what's drifting, and where to start fixing.</p>

        <div class="headline-stats">
            <div class="cell"><span class="num">{t['portals']}</span><span class="lbl">portals</span></div>
            <div class="cell"><span class="num">{t['datasets']:,}</span><span class="lbl">datasets</span></div>
            <div class="cell"><span class="num">{t['checked']:,}</span><span class="lbl">URLs checked</span></div>
            <div class="cell"><span class="num accent">{t['broken_pct']}%</span><span class="lbl">broken</span></div>
            <div class="cell"><span class="num">{t['redirected_pct']}%</span><span class="lbl">redirected</span></div>
        </div>

        <section>
            <h2>Why we publish this</h2>
            <div class="mission">
                <p>Open-data portals are critical public infrastructure, maintained by teams who are nearly always under-resourced for the catalog sizes they manage. Link rot is not negligence — it is entropy, and it accrues silently in every large catalog.</p>
                <p>These findings are published so the fixable things get fixed. Every number below is reproducible with a free, open skill you can run against your own portal before anyone else does.</p>
            </div>
        </section>

        <section>
            <h2>Portal findings</h2>
            {''.join(portal_cards)}
        </section>

        <section>
            <h2>Methodology</h2>
            <p>Each portal's full public catalog was enumerated through its native API (Socrata Discovery API, CKAN <code>package_search</code>, DKAN metastore). Every discoverable URL — landing pages, permalinks, distribution and download endpoints — was checked with HTTP HEAD (GET fallback, headers only), following up to 10 redirects, with per-host rate limiting (≤5 req/s) and backoff on HTTP 429.</p>
            <p><strong>Broken</strong> = HTTP 4xx/5xx, timeout, or connection failure. <strong>Redirected</strong> = reachable through one or more redirect hops (often a sign of unmanaged URL drift). <strong>Suspect</strong> = a data endpoint returning HTML (a likely soft-404). Export URLs that are structurally inapplicable to a dataset's type (e.g. tabular exports of map resources on Socrata) are excluded from all rates rather than counted as failures.</p>
            <p>Framing follows the <strong>ISO/IEC 25012</strong> data-quality dimensions of Accessibility and Availability, and supports the metadata-quality goals of <strong>DCAT-US 3.0</strong>: a published distribution URL that cannot be dereferenced degrades the catalog no matter how good its metadata is.</p>
        </section>

        <section>
            <h2>Run this yourself</h2>
            <p>The detector is a free, portable agent skill (agentskills.io format — works in Claude Code, Hermes, and compatible runtimes), or runs directly from the CLI:</p>
            <pre># Agent runtimes (Vercel Skills CLI)
npx skills add andrewhoppin/govclaw --skill link-rot-detector

# Or plain CLI
git clone https://github.com/andrewhoppin/govclaw
cd govclaw/skills/link-rot-detector
pip install -r scripts/requirements.txt
python scripts/link_rot_detector.py --portal YOUR-PORTAL.gov --portal-type ckan</pre>
            <p>Portal operators: run it before the next installment and your fixes show up in the longitudinal data.</p>
        </section>

        <section>
            <h2>Get in touch</h2>
            <p>If you operate one of these portals and want the full finding set for your domain — every URL, status, and redirect chain — it's yours, free.</p>
            <a class="contact-link" href="mailto:govclaw@govclaw.ai?subject=Link%20rot%20findings%20—%20{month_label.replace(' ', '%20')}">govclaw@govclaw.ai</a>
        </section>

        <footer>
            <span>Generated {generated} · link-rot-detector</span>
            <span><a href="https://govclaw.ai">govclaw.ai</a></span>
        </footer>
    </div>
</body>
</html>
"""


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate the GovClaw findings page from the corpus")
    parser.add_argument("--corpus", default="corpus/govclaw_corpus.sqlite")
    parser.add_argument("--output", default="site/findings/index.html")
    parser.add_argument("--month", default=None, help="Month label, e.g. 'June 2026' (default: current month)")
    parser.add_argument("--verify", action="store_true",
                        help="Print every published number with its SQL source (rule 44)")
    args = parser.parse_args()

    corpus_path = Path(args.corpus)
    if args.verify:
        verify(corpus_path)
        return 0

    month_label = args.month or datetime.now(timezone.utc).strftime("%B %Y")
    data = gather(corpus_path)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(data, month_label))
    print(f"[findings] Wrote {out}")
    print(f"[findings] Portals: {data['totals']['portals']}, URLs: {data['totals']['checked']:,}, "
          f"broken: {data['totals']['broken_pct']}%")
    return 0


if __name__ == "__main__":
    sys.exit(main())
