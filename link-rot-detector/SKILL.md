---
name: link-rot-detector
description: >
  Detect broken, redirected, and suspect links across government open-data
  portals. Use when you need to audit link health on a Socrata, CKAN, or
  DKAN portal (e.g., data.ny.gov, data.ca.gov, data.medicaid.gov). Checks
  HTTP status, redirect chains, and content-type mismatches. Outputs JSON +
  Markdown reports with cost telemetry, writes findings to a longitudinal
  SQLite corpus, and can generate a cross-portal findings page.
license: MIT
compatibility: >
  Python 3.11+, httpx package, network access to target portal (and
  api.us.socrata.com for Socrata portals). No API keys required.
metadata:
  author: govclaw
  version: "0.2.0"
allowed-tools: Bash(python3:*) Bash(pip:*) Read Write
---

# Link-Rot Detector

Detect broken, redirected, and suspect links across government open-data portals. Supports **Socrata** (e.g., data.ny.gov), **CKAN** (e.g., data.ca.gov, data.boston.gov), and **DKAN** (e.g., data.medicaid.gov) portals. Part of the GovClaw data-quality toolkit.

## When to Use

- Auditing link health on a government open-data portal
- Checking for broken download endpoints, redirected landing pages, or content-type mismatches
- Building a longitudinal corpus of data-quality findings across repeated runs
- Comparing link-rot rates across multiple portals / portal platforms

## Procedure

1. Install dependencies: `pip install -r scripts/requirements.txt`
2. Run the detector:
   ```bash
   # Smoke test (10 datasets, <60s)
   python scripts/link_rot_detector.py --portal data.ny.gov --limit 10

   # Full catalog scan (Socrata)
   python scripts/link_rot_detector.py --portal data.ny.gov

   # CKAN portal
   python scripts/link_rot_detector.py --portal data.ca.gov --portal-type ckan

   # DKAN portal
   python scripts/link_rot_detector.py --portal data.medicaid.gov --portal-type dkan

   # All configured portals (see scripts/portals.json)
   python scripts/run_all_portals.py
   ```
3. Check `reports/` for JSON + Markdown output
4. Query `corpus/govclaw_corpus.sqlite` for longitudinal analysis
5. Optional: generate the cross-portal findings page:
   ```bash
   python scripts/findings_page.py --corpus corpus/govclaw_corpus.sqlite --output site/findings/index.html
   # Verify every published number against the corpus:
   python scripts/findings_page.py --corpus corpus/govclaw_corpus.sqlite --verify
   ```

## What It Does

1. **Enumerates** the portal's dataset catalog via its native API (Socrata Discovery API, CKAN `package_search`, DKAN 2.x metastore with `/data.json` fallback)
2. **Extracts** checkable URLs: landing pages, permalinks, resource/distribution URLs, download endpoints
3. **Checks** each URL (HEAD with headers-only GET fallback, redirect chain tracking, per-host rate limiting, 429 backoff)
4. **Classifies** results: `ok`, `redirected`, `broken`, `suspect`, `not_applicable`
5. **Writes** findings to a longitudinal SQLite corpus (`corpus/govclaw_corpus.sqlite`)
6. **Emits** JSON + Markdown reports with cost telemetry

## Options

| Flag | Default | Description |
|------|---------|-------------|
| `--portal` | `data.ny.gov` | Portal domain |
| `--portal-type` | `socrata` | Portal platform: `socrata`, `ckan`, or `dkan` |
| `--limit` | None (all) | Limit to N datasets (smoke mode) |
| `--concurrency` | 4 | Max concurrent HTTP requests |
| `--rate-limit` | 5 | Max requests/sec/host |
| `--timeout` | 15 | Per-request timeout (seconds) |
| `--corpus` | `corpus/govclaw_corpus.sqlite` | Corpus database path |
| `--output-dir` | `reports/` | Report output directory |

## Output

- **JSON report**: `reports/link-rot-{portal}-{timestamp}.json` — machine-readable, per-dataset findings
- **Markdown report**: `reports/link-rot-{portal}-{timestamp}.md` — human-readable summary with top broken links
- **Corpus**: `corpus/govclaw_corpus.sqlite` — longitudinal database, appends across runs
- **Findings page** (optional): static HTML cross-portal report via `scripts/findings_page.py`

## Requirements

- Python 3.11+
- httpx (see `scripts/requirements.txt`)
- No API keys or credentials needed

## Classification

| Result | Severity | Meaning |
|--------|----------|---------|
| `ok` | none | 200 direct response |
| `redirected` | low | 3xx chain (full chain recorded) |
| `broken` | high | 4xx, 5xx, timeout, DNS failure |
| `suspect` | medium | 200 but content-type mismatch (e.g., HTML where CSV expected) |
| `not_applicable` | none | URL structurally inapplicable to the dataset type (e.g., Socrata tabular export of a map resource) — recorded without a network request, excluded from broken-link rates |

Methodology references ISO/IEC 25012 Accessibility and Availability dimensions.
