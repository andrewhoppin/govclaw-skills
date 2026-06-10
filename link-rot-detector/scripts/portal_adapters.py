"""
Portal adapters for the GovClaw link-rot detector (Spec 003).

Each adapter enumerates a portal's dataset catalog and returns a list of
DatasetInfo with checkable URLs. Common signature:

    async def enumerate_<type>(client, portal, limit=None) -> list[DatasetInfo]

Supported portal types:
- socrata  — Socrata Discovery API (api.us.socrata.com/api/catalog/v1)
- ckan     — CKAN Action API (package_search pagination)
- dkan     — DKAN 2.x metastore API, with /data.json (Project Open Data)
             fallback covering DKAN 1.x

D-004: Socrata returns HTTP 400 for tabular exports (rows.csv / rows.json)
of non-tabular dataset types (map, chart, href, story, ...). Those export
URLs are structurally not applicable — the Socrata adapter records them in
DatasetInfo.na_urls so the detector emits `not_applicable` findings without
issuing network requests, instead of false `broken` findings.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from models import DatasetInfo

SOCRATA_DISCOVERY_API = "https://api.us.socrata.com/api/catalog/v1"
PAGE_SIZE = 100
CATALOG_RETRY_BACKOFF_S = 30  # default wait on 429 when no Retry-After header

# Socrata resource types that support tabular export (rows.csv / rows.json)
SOCRATA_TABULAR_TYPES = {"dataset", "filter"}


async def _get_with_429_retry(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict | None = None,
    headers: dict | None = None,
) -> httpx.Response:
    """GET with a single retry on 429, honoring Retry-After (CKAN/Cloudflare)."""
    resp = await client.get(url, params=params, headers=headers)
    if resp.status_code == 429:
        retry_after = resp.headers.get("retry-after", "")
        try:
            wait = min(float(retry_after), 120.0) if retry_after else CATALOG_RETRY_BACKOFF_S
        except ValueError:
            wait = CATALOG_RETRY_BACKOFF_S
        await asyncio.sleep(wait)
        resp = await client.get(url, params=params, headers=headers)
    return resp


# ---------------------------------------------------------------------------
# Socrata
# ---------------------------------------------------------------------------


def _extract_cadence(metadata: dict) -> str:
    """Best-effort extraction of update cadence from Socrata metadata."""
    domain_meta = metadata.get("domain_metadata", [])
    for entry in domain_meta:
        key = entry.get("key", "").lower()
        if "update" in key or "cadence" in key or "frequency" in key:
            return entry.get("value", "")
    return ""


async def enumerate_socrata(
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
        resp = await _get_with_429_retry(client, SOCRATA_DISCOVERY_API, params=params)
        resp.raise_for_status()
        body = resp.json()

        results = body.get("results", [])
        if not results:
            break

        for item in results:
            # `or ""` everywhere: .get(key, "") still returns None when the
            # API sends an explicit null, and None names crash report slicing
            resource = item.get("resource") or {}
            link = item.get("link") or ""
            metadata = item.get("metadata") or {}
            resource_type = resource.get("type") or ""

            ds = DatasetInfo(
                dataset_id=resource.get("id") or "",
                name=resource.get("name") or "",
                description=(resource.get("description") or "")[:500],
                landing_url=link if link else f"https://{portal}/d/{resource.get('id') or ''}",
                last_updated=resource.get("updatedAt") or "",
                update_cadence=_extract_cadence(metadata),
                resource_type=resource_type,
            )

            urls = set()
            if ds.landing_url:
                urls.add(ds.landing_url)

            permalink = item.get("permalink") or ""
            if permalink:
                urls.add(permalink if permalink.startswith("http") else f"https://{portal}{permalink}")

            # Socrata tabular export URLs — only applicable to tabular types (D-004)
            if ds.dataset_id:
                export_urls = [
                    f"https://{portal}/api/views/{ds.dataset_id}/rows.csv?accessType=DOWNLOAD",
                    f"https://{portal}/api/views/{ds.dataset_id}/rows.json?accessType=DOWNLOAD",
                ]
                if resource_type in SOCRATA_TABULAR_TYPES:
                    urls.update(export_urls)
                else:
                    reason = (
                        f"Tabular export not applicable for Socrata resource type "
                        f"'{resource_type or 'unknown'}' (D-004)"
                    )
                    ds.na_urls.extend((u, reason) for u in export_urls)

            ds.urls = sorted(urls)
            datasets.append(ds)

            if limit and len(datasets) >= limit:
                return datasets

        offset += PAGE_SIZE
        if offset >= body.get("resultSetSize", 0):
            break

    return datasets


# ---------------------------------------------------------------------------
# CKAN
# ---------------------------------------------------------------------------


async def enumerate_ckan(
    client: httpx.AsyncClient,
    portal: str,
    limit: int | None = None,
) -> list[DatasetInfo]:
    """Paginate through CKAN's package_search Action API."""
    datasets: list[DatasetInfo] = []
    start = 0
    base = f"https://{portal}"

    while True:
        rows = PAGE_SIZE if limit is None else min(PAGE_SIZE, limit - len(datasets))
        if rows <= 0:
            break
        resp = await _get_with_429_retry(
            client,
            f"{base}/api/3/action/package_search",
            params={"rows": rows, "start": start},
        )
        resp.raise_for_status()
        body = resp.json()
        if not body.get("success"):
            raise RuntimeError(f"CKAN package_search returned success=false on {portal}")

        result = body.get("result", {})
        results = result.get("results", [])
        if not results:
            break

        for pkg in results:
            name = pkg.get("name") or ""
            ds = DatasetInfo(
                dataset_id=pkg.get("id") or "",
                name=pkg.get("title") or name,
                description=(pkg.get("notes") or "")[:500],
                landing_url=f"{base}/dataset/{name}" if name else "",
                last_updated=pkg.get("metadata_modified") or "",
                update_cadence=pkg.get("accrualPeriodicity") or pkg.get("frequency") or "",
                resource_type="dataset",
            )

            urls = set()
            if ds.landing_url:
                urls.add(ds.landing_url)
            for res in pkg.get("resources", []):
                url = (res.get("url") or "").strip()
                if url.startswith("http"):
                    urls.add(url)

            ds.urls = sorted(urls)
            datasets.append(ds)

            if limit and len(datasets) >= limit:
                return datasets

        start += len(results)
        if start >= result.get("count", 0):
            break

    return datasets


# ---------------------------------------------------------------------------
# DKAN
# ---------------------------------------------------------------------------
#
# Version handling (R1): DKAN 2.x exposes the metastore API at
#   /api/1/metastore/schemas/dataset/items  (JSON array of DCAT datasets)
# Some hosts serve an SPA shell unless the request carries
# Accept: application/json, so we always send it. DKAN 1.x predates the
# metastore; both 1.x and 2.x publish a Project Open Data catalog at
# /data.json, which we use as the fallback. The adapter tries the metastore
# first and falls back to /data.json on a non-200 or non-JSON response.


def _dkan_items_to_datasets(
    items: list[dict],
    portal: str,
    limit: int | None,
) -> list[DatasetInfo]:
    datasets: list[DatasetInfo] = []
    base = f"https://{portal}"

    for item in items:
        identifier = item.get("identifier") or ""
        ds = DatasetInfo(
            dataset_id=identifier,
            name=item.get("title") or "",
            description=(item.get("description") or "")[:500],
            landing_url=f"{base}/dataset/{identifier}" if identifier else "",
            last_updated=item.get("modified") or "",
            update_cadence=item.get("accrualPeriodicity") or "",
            resource_type="dataset",
        )

        urls = set()
        if ds.landing_url:
            urls.add(ds.landing_url)
        for dist in item.get("distribution", []):
            if not isinstance(dist, dict):
                continue
            for key in ("downloadURL", "accessURL"):
                url = (dist.get(key) or "").strip()
                if url.startswith("http"):
                    urls.add(url)

        ds.urls = sorted(urls)
        datasets.append(ds)

        if limit and len(datasets) >= limit:
            break

    return datasets


async def enumerate_dkan(
    client: httpx.AsyncClient,
    portal: str,
    limit: int | None = None,
) -> list[DatasetInfo]:
    """Enumerate a DKAN portal: 2.x metastore first, /data.json fallback."""
    base = f"https://{portal}"
    headers = {"Accept": "application/json"}

    # Primary: DKAN 2.x metastore
    try:
        resp = await _get_with_429_retry(
            client,
            f"{base}/api/1/metastore/schemas/dataset/items",
            headers=headers,
        )
        if resp.status_code == 200:
            items = resp.json()
            if isinstance(items, list):
                return _dkan_items_to_datasets(items, portal, limit)
    except (httpx.HTTPError, json.JSONDecodeError, ValueError):
        pass

    # Fallback: Project Open Data catalog (DKAN 1.x and 2.x)
    resp = await _get_with_429_retry(client, f"{base}/data.json", headers=headers)
    resp.raise_for_status()
    catalog = resp.json()
    items = catalog.get("dataset", []) if isinstance(catalog, dict) else []
    return _dkan_items_to_datasets(items, portal, limit)


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

ADAPTERS = {
    "socrata": enumerate_socrata,
    "ckan": enumerate_ckan,
    "dkan": enumerate_dkan,
}
