# Link-Rot Detector

Detect broken, redirected, and suspect links across government open-data portals. Currently supports Socrata portals (e.g., data.ny.gov). Part of the GovClaw data-quality toolkit.

## Usage

Run a link-rot check against data.ny.gov (or any Socrata portal):

```bash
# Full catalog scan
cd skills/link-rot-detector
pip install -r scripts/requirements.txt
python scripts/link_rot_detector.py --portal data.ny.gov

# Smoke test (10 datasets, <60s)
python scripts/link_rot_detector.py --portal data.ny.gov --limit 10

# Custom settings
python scripts/link_rot_detector.py --portal data.ny.gov --concurrency 4 --rate-limit 5 --timeout 15
```

## What It Does

1. **Enumerates** the portal's dataset catalog via the Socrata Discovery API
2. **Extracts** checkable URLs: landing pages, API endpoints, download links
3. **Checks** each URL (HEAD with GET fallback, redirect chain tracking, politeness limits)
4. **Classifies** results: `ok`, `redirected`, `broken`, `suspect` (content-type mismatch)
5. **Writes** findings to a longitudinal SQLite corpus (`corpus/govclaw_corpus.sqlite`)
6. **Emits** JSON + Markdown reports with cost telemetry

## Options

| Flag | Default | Description |
|------|---------|-------------|
| `--portal` | `data.ny.gov` | Socrata portal domain |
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

## Requirements

- Python 3.11+
- httpx (see `scripts/requirements.txt`)
- No API keys or credentials needed

## Classification

| Result | Severity | Meaning |
|--------|----------|---------|
| `ok` | none | 200 direct response |
| `redirected` | low | 3xx chain (301 vs 302 noted) |
| `broken` | high | 4xx, 5xx, timeout, DNS failure |
| `suspect` | medium | 200 but content-type mismatch (e.g., HTML where CSV expected) |

Methodology references ISO/IEC 25012 Accessibility and Availability dimensions.
