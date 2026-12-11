from __future__ import annotations

import hashlib
import json
from contextlib import closing
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from ai_actuarial.api.app import create_app
from ai_actuarial.api.services.weekly_updates import generate_weekly_update_summary
from ai_actuarial.source_portals import SOURCE_PORTALS_BY_KEY
from ai_actuarial.source_registry import install_registry
from ai_actuarial.storage import Storage
from tests.postgres_helpers import postgres_url_for_path

PERIOD_START = "2026-03-09T00:00:00+00:00"
PERIOD_END = "2026-03-16T00:00:00+00:00"


def _build_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, Path, str]:
    db_path = tmp_path / "index.db"
    config_path = tmp_path / "sites.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "paths": {
                    "db": str(db_path),
                    "download_dir": str(tmp_path / "files"),
                    "updates_dir": str(tmp_path / "updates"),
                },
                "defaults": {"file_exts": [".pdf"]},
                "sites": [],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    rows = [
        ("lower.pdf", "Weekly lower", "www.casact.org", PERIOD_START, "Risk", False),
        (
            "middle.pdf",
            "Weekly middle",
            "www.casact.org",
            "2026-03-12T12:00:00+00:00",
            "Risk",
            False,
        ),
        ("upper.pdf", "Weekly upper", "www.casact.org", PERIOD_END, "Risk", False),
        ("prior.pdf", "Weekly prior", "www.casact.org", "2026-03-08T23:59:59+00:00", "Risk", False),
        (
            "other.pdf",
            "Weekly other",
            "www.soa.org",
            "2026-03-11T00:00:00+00:00",
            "Pricing",
            False,
        ),
        (
            "deleted.pdf",
            "Weekly deleted",
            "www.casact.org",
            "2026-03-13T00:00:00+00:00",
            "Risk",
            True,
        ),
    ]
    storage = Storage(postgres_url_for_path(str(db_path)))
    try:
        with storage.transaction():
            install_registry(
                storage._conn,
                json.loads(
                    (Path(__file__).parents[1] / "config" / "source_registry_seed.json").read_text(
                        encoding="utf-8"
                    )
                ),
                target="test",
                apply=True,
            )
        for filename, title, source, first_seen, category, deleted in rows:
            url = f"https://{source}/{filename}"
            storage.insert_file(
                url=url,
                sha256=f"hash-{filename}",
                title=title,
                source_site=source,
                source_page_url=f"https://{source}",
                original_filename=filename,
                local_path=str(tmp_path / filename),
                bytes=1024,
                content_type="application/pdf",
            )
            storage.upsert_catalog_item(
                item={
                    "url": url,
                    "sha256": f"hash-{filename}",
                    "keywords": ["weekly"],
                    "summary": f"Summary for {title}",
                    "category": category,
                },
                pipeline_version="issue-268",
                status="ok",
            )
            storage._conn.execute(
                "UPDATE files SET first_seen = ?, last_seen = ? WHERE url = ?",
                (first_seen, first_seen, url),
            )
            storage._conn.commit()
            if deleted:
                storage.mark_file_deleted(url, "2026-03-14T00:00:00+00:00")
                storage.clear_local_path(url)
            storage._conn.commit()

        operator_token = "issue-268-operator"
        storage.upsert_auth_token_by_hash(
            subject="issue-268-operator",
            group_name="operator",
            token_hash=hashlib.sha256(operator_token.encode("utf-8")).hexdigest(),
            is_active=True,
        )
        storage._conn.commit()
    finally:
        storage.close()

    monkeypatch.setenv("CONFIG_PATH", str(config_path))
    monkeypatch.setenv("REQUIRE_AUTH", "false")
    return TestClient(create_app()), db_path, operator_token


def test_files_api_period_is_half_open_sorted_paginated_and_composes_filters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _db_path, operator_token = _build_client(tmp_path, monkeypatch)
    base = (
        "/api/files?first_seen_from=2026-03-09T00%3A00%3A00%2B00%3A00"
        "&first_seen_before=2026-03-16T00%3A00%3A00%2B00%3A00"
        "&query=weekly&source=cas&category=Risk"
        "&order_by=first_seen&order_dir=desc&limit=1"
    )

    first_page = client.get(f"{base}&offset=0")
    second_page = client.get(f"{base}&offset=1")

    assert first_page.status_code == second_page.status_code == 200
    assert first_page.json()["total"] == second_page.json()["total"] == 2
    assert [item["title"] for item in first_page.json()["files"]] == ["Weekly middle"]
    assert [item["title"] for item in second_page.json()["files"]] == ["Weekly lower"]
    assert first_page.json()["files"][0]["first_seen"] == "2026-03-12T12:00:00+00:00"

    without_permission = client.get(f"{base}&include_deleted=true")
    assert without_permission.status_code == 401

    with_deleted = client.get(
        f"{base}&include_deleted=true&limit=20",
        headers={"Authorization": f"Bearer {operator_token}"},
    )
    assert with_deleted.status_code == 200
    assert with_deleted.json()["total"] == 3
    assert [item["title"] for item in with_deleted.json()["files"]] == [
        "Weekly deleted",
        "Weekly middle",
        "Weekly lower",
    ]


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("order_by=not-a-field", "Invalid order_by"),
        ("order_by=", "Invalid order_by"),
        ("order_dir=sideways", "Invalid order_dir"),
        ("order_dir=", "Invalid order_dir"),
        (
            "first_seen_from=2026-03-09T00:00:00",
            "first_seen_from must be a timezone-aware RFC3339 timestamp",
        ),
        (
            "first_seen_before=not-a-date",
            "first_seen_before must be a timezone-aware RFC3339 timestamp",
        ),
        (
            "first_seen_from=2026-03-09T00:00:00Z",
            "first_seen_from and first_seen_before must be provided together",
        ),
        (
            "first_seen_before=2026-03-16T00:00:00Z",
            "first_seen_from and first_seen_before must be provided together",
        ),
        (
            "first_seen_from=&first_seen_before=",
            "first_seen_from and first_seen_before must be provided together",
        ),
        (
            "first_seen_from=2026-03-16T00:00:00Z&first_seen_before=2026-03-09T00:00:00Z",
            "first_seen_from must be before first_seen_before",
        ),
    ],
)
def test_files_api_rejects_invalid_sort_and_period_contracts_with_stable_400(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    query: str,
    message: str,
) -> None:
    client, _db_path, _operator_token = _build_client(tmp_path, monkeypatch)

    response = client.get(f"/api/files?{query}")

    assert response.status_code == 400
    assert response.json() == {"error": message}


def test_weekly_files_api_projects_a_title_edit_without_rebuilding_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db_path, _operator_token = _build_client(tmp_path, monkeypatch)
    snapshot = generate_weekly_update_summary(
        db_path=postgres_url_for_path(db_path),
        period_start=PERIOD_START,
        period_end=PERIOD_END,
    )
    target_url = "https://www.casact.org/lower.pdf"
    first = client.get(f"/api/weekly-updates/{snapshot['id']}/files?limit=8")
    assert first.status_code == 200
    classified = client.get(f"/api/weekly-updates/{snapshot['id']}/files?classified=true&limit=1")
    assert classified.status_code == 200
    assert classified.json()["files"][0]["intake_timing"] == "other"
    assert classified.json()["files"][0]["file_available"] is True
    assert classified.json()["truncated"] is True
    read_members = Storage.list_weekly_snapshot_files
    windows = []

    def track_member_reads(storage, **options):
        windows.append((options["offset"], options["limit"]))
        return read_members(storage, **options)

    with monkeypatch.context() as check:
        check.setattr(Storage, "list_weekly_snapshot_files", track_member_reads)
        next_classified = client.get(
            f"/api/weekly-updates/{snapshot['id']}/files?classified=true&limit=1&offset=1"
        ).json()
    assert windows == [(1, 1)]
    assert next_classified["files"][0]["url"] == first.json()["files"][1]["url"]
    assert (
        next(item for item in first.json()["files"] if item["url"] == target_url)["title"]
        == "Weekly lower"
    )
    originals = first.json()["files"][:2]
    metadata = {
        "collection_material_intake_v1": {
            "member_material_ids": {item["url"]: "42" for item in originals},
            "materials": [],
        },
        "weekly_original_dates_v1": {
            item["url"]: {
                "snapshot_first_seen": item["first_seen"],
                "timing": "new",
                "published_time": "2026-03-01",
            }
            for item in originals
        },
    }
    with closing(Storage(postgres_url_for_path(db_path))) as storage:
        storage._conn.execute(
            "UPDATE weekly_snapshots SET metadata_json = ? WHERE id = ?",
            (json.dumps(metadata), snapshot["id"]),
        )
        storage._conn.commit()
    published = client.get(f"/api/weekly-updates/{snapshot['id']}/files?published_only=true").json()
    assert published["total"] == 2
    assert published["material_publication_count"] == 1

    storage = Storage(postgres_url_for_path(db_path))
    try:
        conn = storage._conn
        conn.execute("UPDATE files SET title = ? WHERE url = ?", ("Edited live title", target_url))
        conn.commit()
    finally:
        storage.close()

    reloaded = client.get(f"/api/weekly-updates/{snapshot['id']}/files?limit=8")
    assert reloaded.status_code == 200
    assert (
        next(item for item in reloaded.json()["files"] if item["url"] == target_url)["title"]
        == "Edited live title"
    )

    storage = Storage(postgres_url_for_path(db_path))
    try:
        conn = storage._conn
        conn.execute(
            "UPDATE files SET title = NULL, original_filename = NULL WHERE url = ?",
            (target_url,),
        )
        conn.execute(
            "UPDATE weekly_snapshot_members SET original_filename = NULL WHERE snapshot_id = ? AND file_url = ?",
            (snapshot["id"], target_url),
        )
        conn.commit()
    finally:
        storage.close()

    url_fallback = client.get(f"/api/weekly-updates/{snapshot['id']}/files?limit=8")
    assert url_fallback.status_code == 200
    assert (
        next(item for item in url_fallback.json()["files"] if item["url"] == target_url)["title"]
        == ""
    )


def test_source_daily_intake_requires_a_public_update_and_uses_eastern_days(tmp_path, monkeypatch):
    client, db_path, _operator_token = _build_client(tmp_path, monkeypatch)
    portal = "cas-publications-research"
    directory = SOURCE_PORTALS_BY_KEY[portal].url
    day = "2026-03-12"
    assert client.get(f"/api/source-portals/daily?day={day}").json() == {"intake": {}}

    storage = Storage(postgres_url_for_path(db_path))
    try:
        with storage.transaction():
            conn = storage._conn
            conn.execute(
                "INSERT INTO source_portal_cards (portal_key, official_url, title_zh, title_en, "
                "institution_zh, institution_en, overview_zh, overview_en, sort_order) "
                "VALUES (?, 'https://www.casact.org', 'CAS', 'CAS', 'CAS', 'CAS', '', '', 0)",
                (portal,),
            )
            conn.execute(
                "INSERT INTO source_portal_updates (portal_key, acquired_on, capture_id, captured_at, "
                "description_zh, description_en) VALUES (?, ?, 1, '2026-03-12T19:00:00Z', 'CAS', 'CAS')",
                (portal, day),
            )
            conn.execute(
                "INSERT INTO source_portal_catalog_runs (portal_key, run_id, observed_on, projected_at, "
                "detail_json) VALUES (?, 'private-run', '2026-01-01', now(), '{\"baseline\": \"first\"}')",
                (portal,),
            )
            storage.insert_file(
                url=directory,
                sha256="directory",
                title="Source directory",
                source_site="cas",
                source_page_url=directory,
                original_filename="directory.html",
                local_path=str(tmp_path / "directory.html"),
                bytes=100,
                content_type="text/html",
            )
            conn.execute(
                "UPDATE files SET first_seen = '2026-03-12T18:00:00Z' WHERE url = ?", (directory,)
            )
            conn.execute(
                "UPDATE files SET first_seen = CASE WHEN url LIKE '%/lower.pdf' "
                "THEN '2026-03-13T03:59:30Z' ELSE '2026-03-13T04:00:00Z' END "
                "WHERE url LIKE '%/lower.pdf' OR url LIKE '%/upper.pdf'"
            )
            for filename, published in (("middle.pdf", "2026-02-09"), ("lower.pdf", "2026-03-10")):
                url = f"https://www.casact.org/{filename}"
                fact = {
                    "semantic": "publication",
                    "precision": "day",
                    "value": published,
                    "evidence": published,
                }
                metadata = {"hub_enrichment": {"date_facts": {"publication_date": fact}}}
                conn.execute("UPDATE files SET published_time = ? WHERE url = ?", (published, url))
                conn.execute(
                    "UPDATE catalog_items SET bilingual_metadata_json = ? WHERE file_url = ?",
                    (json.dumps(metadata), url),
                )
    finally:
        storage.close()

    response = client.get(f"/api/source-portals/daily?day={day}")
    assert response.status_code == 200
    assert "private-run" not in response.text
    assert "hub_enrichment" not in response.text
    rows = response.json()["intake"][portal]
    assert [
        (row["url"].rsplit("/", 1)[-1], row["timing"], row["since_baseline"]) for row in rows
    ] == [
        ("lower.pdf", "new", True),
        ("middle.pdf", "backfill", True),
    ]

    storage = Storage(postgres_url_for_path(db_path))
    try:
        with storage.transaction():
            url = "https://www.casact.org/lower.pdf"
            current_sha = "a" * 64
            storage._conn.execute(
                "INSERT INTO report_material_url_changes (url, previous_sha256, replacement_sha256) "
                "VALUES (?, 'old-content', ?)",
                (url, current_sha),
            )
            storage._conn.execute(
                "UPDATE files SET title = 'Replacement', sha256 = ? WHERE url = ?",
                (current_sha, url),
            )
            storage._conn.execute(
                "UPDATE catalog_items SET sha256 = ? WHERE file_url = ?",
                (current_sha, url),
            )
            storage._conn.execute(
                "INSERT INTO report_material_versions (url, sha256, version_id, first_seen) "
                "VALUES (?, ?, 1, '2026-03-13T18:30:00Z')",
                (url, current_sha),
            )
            storage._conn.execute(
                "INSERT INTO source_portal_updates (portal_key, acquired_on, capture_id, captured_at, "
                "description_zh, description_en) VALUES (?, '2026-03-13', 2, '2026-03-13T19:00:00Z', 'CAS', 'CAS')",
                (portal,),
            )
    finally:
        storage.close()
    history = client.get(f"/api/source-portals/daily?day={day}").json()["intake"][portal]
    assert [row["url"] for row in history] == ["https://www.casact.org/middle.pdf"]
    following = client.get("/api/source-portals/daily?day=2026-03-13").json()["intake"][portal]
    replacement = next(item for item in following if item["url"].endswith("/lower.pdf"))
    assert replacement["title"] == "Replacement"
    assert replacement["timing"] == "other"
    assert replacement["published_on"] is None
    assert not replacement["since_baseline"]
