"""
Unit tests for portal adapters (Spec 003 R1) using fixture responses.

Run from the skill root:
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))

import httpx  # noqa: E402

from portal_adapters import (  # noqa: E402
    enumerate_ckan,
    enumerate_dkan,
    enumerate_socrata,
    ADAPTERS,
)

FIXTURES = Path(__file__).parent / "fixtures"


class FakeClient:
    """Stub for httpx.AsyncClient: maps URL substrings to canned responses."""

    def __init__(self, routes: list[tuple[str, int, object]]):
        # routes: (url_substring, status_code, json_body)
        self.routes = routes
        self.requests: list[str] = []

    async def get(self, url, params=None, headers=None, **kwargs):
        if params:
            url = url + "?" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))
        self.requests.append(url)
        for substr, status, body in self.routes:
            if substr in url:
                return httpx.Response(
                    status_code=status,
                    json=body,
                    request=httpx.Request("GET", url),
                )
        return httpx.Response(404, json={}, request=httpx.Request("GET", url))


def _load(name: str):
    return json.loads((FIXTURES / name).read_text())


def _run(coro):
    return asyncio.run(coro)


class TestSocrataAdapter(unittest.TestCase):
    def test_enumerate_and_d004_not_applicable(self):
        fixture = _load("socrata_catalog.json")
        empty = {"results": [], "resultSetSize": 2}
        client = FakeClient([
            ("offset=0", 200, fixture),
            ("offset=100", 200, empty),
        ])
        datasets = _run(enumerate_socrata(client, "data.example.gov"))
        self.assertEqual(len(datasets), 2)

        tabular = next(d for d in datasets if d.dataset_id == "abcd-1234")
        self.assertEqual(tabular.resource_type, "dataset")
        # Tabular: export URLs present, no na_urls
        self.assertTrue(any("rows.csv" in u for u in tabular.urls))
        self.assertTrue(any("rows.json" in u for u in tabular.urls))
        self.assertEqual(tabular.na_urls, [])

        non_tabular = next(d for d in datasets if d.dataset_id == "wxyz-9999")
        self.assertEqual(non_tabular.resource_type, "map")
        # D-004: export URLs diverted to na_urls, never checked
        self.assertFalse(any("rows.csv" in u for u in non_tabular.urls))
        self.assertEqual(len(non_tabular.na_urls), 2)
        for url, reason in non_tabular.na_urls:
            self.assertIn("rows.", url)
            self.assertIn("D-004", reason)
            self.assertIn("map", reason)

    def test_limit(self):
        fixture = _load("socrata_catalog.json")
        client = FakeClient([("catalog/v1", 200, fixture)])
        datasets = _run(enumerate_socrata(client, "data.example.gov", limit=1))
        self.assertEqual(len(datasets), 1)


class TestCkanAdapter(unittest.TestCase):
    def test_enumerate(self):
        fixture = _load("ckan_package_search.json")
        empty = {"success": True, "result": {"count": 2, "results": []}}
        client = FakeClient([
            ("start=0", 200, fixture),
            ("start=2", 200, empty),
        ])
        datasets = _run(enumerate_ckan(client, "data.example.gov"))
        self.assertEqual(len(datasets), 2)

        ds = datasets[0]
        self.assertEqual(ds.name, "Example Budget Data")
        self.assertEqual(ds.landing_url, "https://data.example.gov/dataset/example-budget-data")
        # Landing page + 2 resource URLs
        self.assertIn("https://files.example.gov/budget.csv", ds.urls)
        self.assertIn("https://files.example.gov/budget.json", ds.urls)
        self.assertEqual(len(ds.urls), 3)
        # Non-http resource URLs are dropped
        ds2 = datasets[1]
        self.assertFalse(any(u.startswith("ftp") for u in ds2.urls))

    def test_success_false_raises(self):
        client = FakeClient([("package_search", 200, {"success": False})])
        with self.assertRaises(RuntimeError):
            _run(enumerate_ckan(client, "data.example.gov"))

    def test_429_retry(self):
        fixture = _load("ckan_package_search.json")
        empty = {"success": True, "result": {"count": 2, "results": []}}

        class Flaky429Client(FakeClient):
            def __init__(self, routes):
                super().__init__(routes)
                self.first = True

            async def get(self, url, params=None, headers=None, **kwargs):
                if self.first:
                    self.first = False
                    return httpx.Response(
                        429,
                        headers={"retry-after": "0"},
                        json={},
                        request=httpx.Request("GET", url),
                    )
                return await super().get(url, params=params, headers=headers)

        client = Flaky429Client([
            ("start=0", 200, fixture),
            ("start=2", 200, empty),
        ])
        datasets = _run(enumerate_ckan(client, "data.example.gov"))
        self.assertEqual(len(datasets), 2)


class TestDkanAdapter(unittest.TestCase):
    def test_metastore_primary(self):
        fixture = _load("dkan_metastore_items.json")
        client = FakeClient([("metastore/schemas/dataset/items", 200, fixture)])
        datasets = _run(enumerate_dkan(client, "data.example.gov"))
        self.assertEqual(len(datasets), 2)

        ds = datasets[0]
        self.assertEqual(ds.dataset_id, "uuid-0001")
        self.assertEqual(ds.landing_url, "https://data.example.gov/dataset/uuid-0001")
        self.assertIn("https://download.example.gov/data-1991.csv", ds.urls)
        # accessURL also collected
        ds2 = datasets[1]
        self.assertIn("https://api.example.gov/access/2", ds2.urls)

    def test_data_json_fallback(self):
        """DKAN 1.x (no metastore): falls back to /data.json."""
        fixture = _load("dkan_metastore_items.json")
        catalog = {"dataset": fixture}
        client = FakeClient([
            ("metastore/schemas/dataset/items", 404, {}),
            ("data.json", 200, catalog),
        ])
        datasets = _run(enumerate_dkan(client, "data.example.gov"))
        self.assertEqual(len(datasets), 2)
        self.assertTrue(any("data.json" in r for r in client.requests))

    def test_limit(self):
        fixture = _load("dkan_metastore_items.json")
        client = FakeClient([("metastore/schemas/dataset/items", 200, fixture)])
        datasets = _run(enumerate_dkan(client, "data.example.gov", limit=1))
        self.assertEqual(len(datasets), 1)


class TestRegistry(unittest.TestCase):
    def test_all_types_registered(self):
        self.assertEqual(sorted(ADAPTERS), ["ckan", "dkan", "socrata"])


if __name__ == "__main__":
    unittest.main()
