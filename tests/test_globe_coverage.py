import json
import os
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ai_actuarial.api.routers.read import router
from ai_actuarial.source_portals import SOURCE_PORTAL_URLS
from ai_actuarial.source_registry import install_registry
from ai_actuarial.storage import Storage
from tests.postgres_helpers import postgres_url_for_path


def test_globe_rejects_unbounded_or_invalid_filters():
    app = FastAPI()
    app.include_router(router, prefix="/api")
    with TestClient(app) as client:
        for params in (
            {"year": "all"},
            {"period": "any"},
            {"year": 2026, "period": "today"},
            {"location": "anywhere"},
            {"offset": -1},
            {"q": "x" * 201},
        ):
            assert client.get("/api/globe", params=params).status_code == 422


@pytest.mark.skipif(not os.getenv("POSTGRES_TEST_URL"), reason="Disposable PostgreSQL required")
def test_globe_counts_publishers_and_pages_only_the_selected_year(tmp_path):
    database = postgres_url_for_path(tmp_path / "globe")
    storage = Storage(database)
    seed = Path(__file__).resolve().parents[1] / "config" / "source_registry_seed.json"
    canada = "https://www.cia-ica.ca/fixture-coverage"
    previous = "https://www.soa.org/fixture-previous"
    unknown = "https://unknown.example/fixture-coverage"
    global_source = "https://actuaries.org/fixture-coverage"
    try:
        with storage.transaction():
            install_registry(
                storage._conn,
                json.loads(seed.read_text(encoding="utf-8")),
                target="test",
                apply=True,
            )
            fixtures = [
                (f"https://www.soa.org/fixture-{index}", "Pricing AI", "2026-01-01", "local", None)
                for index in range(16)
            ] + [
                (canada, "Canadian report", "2026-01-01T05:00:00Z", "local", None),
                (previous, "December report", "2026-01-01T04:59:59Z", "local", None),
                (unknown, "Unclassified publisher", "2026-03-02", "local", None),
                (global_source, "IAA report", "2026-02-03", "local", None),
                (
                    next(iter(SOURCE_PORTAL_URLS)),
                    "Source landing page",
                    "2029-01-01",
                    "local",
                    None,
                ),
                (
                    "https://www.soa.org/fixture-deleted",
                    "Deleted",
                    "2030-01-01",
                    "local",
                    "2030-02-01",
                ),
                ("https://www.soa.org/fixture-remote", "Missing", "2031-01-01", None, None),
                (
                    "https://www.soa.org/fixture-invalid-date",
                    "Invalid",
                    "2032-99-12",
                    "local",
                    None,
                ),
            ]
            for url, title, first_seen, local_path, deleted_at in fixtures:
                storage._conn.execute(
                    "INSERT INTO files (url, title, first_seen, local_path, deleted_at) VALUES (?, ?, ?, ?, ?)",
                    (url, title, first_seen, local_path, deleted_at),
                )
            storage._conn.execute(
                "INSERT INTO catalog_items (file_url, category, sha256, pipeline_version, "
                "bilingual_metadata_json) VALUES (?, ?, ?, ?, ?)",
                (
                    "https://www.soa.org/fixture-0",
                    "AI; Risk & Capital",
                    "fixture",
                    "test",
                    json.dumps(
                        {"zh": {"title": "智能费率研究"}, "en": {"title": "Machine learning rates"}}
                    ),
                ),
            )
    finally:
        storage.close()

    app = FastAPI()
    app.state.database = database
    app.include_router(router, prefix="/api")
    with TestClient(app) as client:

        def read(**params):
            response = client.get("/api/globe", params=params)
            assert response.status_code == 200
            return response.json()

        first = read()
        assert first["years"] == [2026, 2025] and first["year"] == 2026
        assert first["total"] == 19 and len(first["files"]) == 15
        assert {source["location"]: source["count"] for source in first["sources"]} == {
            "US": 16,
            "CA": 1,
            "GLOBAL": 1,
            "UNKNOWN": 1,
        }
        assert {row["url"] for row in first["files"]}.isdisjoint(
            row["url"] for row in read(offset=15)["files"]
        )
        assert [row["url"] for row in read(location="US", offset=15)["files"]] == [
            "https://www.soa.org/fixture-0"
        ]
        assert read(location="UNKNOWN")["files"][0]["url"] == unknown
        assert read(year=2025)["files"][0]["intake_date"] == "2025-12-31"
        assert read(category="Risk & Capital", q="pricing")["total"] == 1
        assert read(category="Risk", q="pricing")["total"] == 0
        translated = read(q="智能费率")
        assert translated["total"] == 1
        assert translated["files"][0]["title_zh"] == "智能费率研究"
        assert translated["sources"][0]["count"] == 1
        assert read(q="machine learning")["files"][0]["title_en"] == "Machine learning rates"

        with patch("ai_actuarial.api.services.globe.datetime") as clock:
            clock.now.return_value = datetime(2026, 1, 1)
            today = read(period="today")
            clock.now.assert_called_with(ZoneInfo("America/New_York"))
            assert today["year"] is None and today["current_year"] == 2026
            assert today["total"] == 17
            assert {s["location"]: s["count"] for s in today["sources"]} == {"US": 16, "CA": 1}
            assert read(period="today", location="CA")["files"][0]["url"] == canada
            clock.now.return_value = datetime(2026, 1, 6)
            week = read(period="last-7-days", offset=15)
            assert week["total"] == 18 and week["files"][-1]["url"] == previous
            clock.now.return_value = datetime(2026, 1, 7)
            assert read(period="last-7-days")["total"] == 17
            clock.now.return_value = datetime(2026, 1, 31)
            assert read(period="last-month", q="December")["total"] == 1
            clock.now.return_value = datetime(2026, 2, 1)
            assert read(period="last-month")["total"] == 17
            clock.now.return_value = datetime(2026, 3, 31)
            month = read(period="last-month")
            assert month["total"] == 1 and month["files"][0]["url"] == unknown
            empty = read(period="today")
            assert empty["sources"] == empty["files"] == [] and empty["total"] == 0
