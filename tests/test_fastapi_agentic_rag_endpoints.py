from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

import ai_actuarial.agentic_rag.agentic_loop as agentic_loop
import ai_actuarial.api.services.agentic_rag as agentic_rag_service
from ai_actuarial.api.app import create_app
from ai_actuarial.api.routers import agentic_rag as agentic_rag_router
from ai_actuarial.rag.knowledge_base import KnowledgeBaseManager
from ai_actuarial.storage import Storage
from tests.postgres_helpers import postgres_url_for_path


def _datetime_at_agentic_chat_sunset(offset_seconds: int) -> type[datetime]:
    sunset = agentic_rag_router._parse_sunset(agentic_rag_router._AGENTIC_CHAT_SUNSET_HEADER)
    assert sunset is not None

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = sunset + timedelta(seconds=offset_seconds)
            return value.replace(tzinfo=None) if tz is None else value.astimezone(tz)

    return FrozenDateTime


_ORIGINAL_AGENTIC_CHAT_DATETIME = agentic_rag_router.datetime


def setup_module(_module: object) -> None:
    agentic_rag_router.datetime = _datetime_at_agentic_chat_sunset(-1)


def teardown_module(_module: object) -> None:
    agentic_rag_router.datetime = _ORIGINAL_AGENTIC_CHAT_DATETIME


def _write_config_files(base_dir: Path) -> Path:
    db_path = base_dir / "index.db"
    config_path = base_dir / "sites.yaml"
    categories_path = base_dir / "categories.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "paths": {
                    "db": str(db_path),
                    "download_dir": str(base_dir / "files"),
                    "updates_dir": str(base_dir / "updates"),
                    "last_run_new": str(base_dir / "last_run_new.json"),
                },
                "defaults": {"user_agent": "test-agent/1.0", "max_pages": 10, "max_depth": 1},
                "sites": [],
                "scheduled_tasks": [],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    categories_path.write_text(
        yaml.safe_dump({"categories": {}}, sort_keys=False), encoding="utf-8"
    )
    return db_path


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )


def _write_ready_data(output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    _write_jsonl(
        output_dir / "doc_catalog.jsonl",
        [
            {
                "doc_id": "doc-a",
                "file_url": "https://example.test/a.pdf",
                "title": "Capital Adequacy Guideline",
                "category": "regulation",
                "summary": "Capital adequacy overview.",
                "headings": ["Capital"],
            },
            {
                "doc_id": "doc-b",
                "file_url": "https://example.test/b.pdf",
                "title": "Reserve Method Note",
                "category": "method",
                "summary": "Reserve method overview.",
                "headings": ["Reserve"],
            },
        ],
    )
    _write_jsonl(
        output_dir / "doc_summaries.jsonl",
        [
            {
                "doc_id": "doc-a",
                "file_url": "https://example.test/a.pdf",
                "title": "Capital Adequacy Guideline",
                "category": "regulation",
                "summary": "Required capital and solvency ratio summary.",
            },
            {
                "doc_id": "doc-b",
                "file_url": "https://example.test/b.pdf",
                "title": "Reserve Method Note",
                "category": "method",
                "summary": "Reserve assumptions summary.",
            },
        ],
    )
    _write_jsonl(
        output_dir / "sections.jsonl",
        [
            {
                "section_id": "doc-a#1",
                "doc_id": "doc-a",
                "heading_path": ["Capital"],
                "text": "Required capital appears in the solvency section.",
                "token_count": 8,
            }
        ],
    )
    _write_jsonl(
        output_dir / "sections_structured.jsonl",
        [
            {
                "section_id": "doc-a#article-19",
                "doc_id": "doc-a",
                "file_url": "https://example.test/a.pdf",
                "title": "Capital Adequacy Guideline",
                "heading_path": ["Capital", "Article 19"],
                "heading": "Article 19",
                "text": "Article 19 defines required capital and solvency ratio rules.",
            }
        ],
    )
    (output_dir / "relations_graph.json").write_text(
        json.dumps(
            {
                "relations": [
                    {
                        "relation_type": "document_has_section",
                        "doc_id": "doc-a",
                        "file_url": "https://example.test/a.pdf",
                        "title": "Capital Adequacy Guideline",
                        "section_id": "doc-a#article-19",
                        "section_heading": "Article 19",
                        "target_type": "section",
                        "target_id": "doc-a#article-19",
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (output_dir / "ready_data_manifest.json").write_text(
        json.dumps(
            {
                "profile": "general",
                "profile_version": "1",
                "artifact_files": [
                    "doc_catalog.jsonl",
                    "doc_summaries.jsonl",
                    "sections.jsonl",
                    "sections_structured.jsonl",
                    "relations_graph.json",
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _write_formula_artifacts(output_dir: Path) -> None:
    _write_ready_data(output_dir)
    _write_jsonl(
        output_dir / "formula_cards.jsonl",
        [
            {
                "formula_id": "doc-b#formula-1",
                "doc_id": "doc-b",
                "file_url": "https://example.test/b.pdf",
                "title": "Reserve Method Note",
                "section_id": "doc-b#net-premium",
                "heading_path": ["Reserve", "Net premium"],
                "heading": "Net premium",
                "formula_text": "Net Premium = PV Benefits / PV Premiums.",
                "context": "Net Premium = PV Benefits / PV Premiums. Mortality rate q_x is used.",
                "terms": ["Net Premium", "PV Benefits", "PV Premiums", "mortality rate"],
            }
        ],
    )
    _write_jsonl(
        output_dir / "tables_structured.jsonl",
        [
            {
                "table_id": "doc-b#table-1",
                "doc_id": "doc-b",
                "file_url": "https://example.test/b.pdf",
                "title": "Reserve Method Note",
                "section_id": "doc-b#net-premium",
                "heading_path": ["Reserve", "Net premium"],
                "heading": "Net premium",
                "caption": "Assumption table",
                "headers": ["Term", "Description"],
                "rows": [{"Term": "q_x", "Description": "mortality rate"}],
                "text": "Term Description q_x mortality rate",
            }
        ],
    )
    _write_jsonl(
        output_dir / "calculation_terms.jsonl",
        [
            {
                "term_id": "doc-b#term-mortality-rate",
                "term": "mortality rate",
                "normalized_term": "mortality rate",
                "doc_id": "doc-b",
                "file_url": "https://example.test/b.pdf",
                "title": "Reserve Method Note",
                "section_id": "doc-b#net-premium",
                "heading_path": ["Reserve", "Net premium"],
                "context": "Mortality rate q_x is used.",
            }
        ],
    )
    manifest = json.loads((output_dir / "ready_data_manifest.json").read_text(encoding="utf-8"))
    manifest["profile"] = "formula"
    manifest["artifact_files"].extend(
        ["formula_cards.jsonl", "tables_structured.jsonl", "calculation_terms.jsonl"]
    )
    (output_dir / "ready_data_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def _build_client(tmp_path: Path, monkeypatch, *, reader=True) -> tuple[TestClient, Path]:
    db_path = _write_config_files(tmp_path)
    database_url = postgres_url_for_path(str(db_path))
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "sites.yaml"))
    monkeypatch.setenv("CATEGORIES_CONFIG_PATH", str(tmp_path / "categories.yaml"))
    monkeypatch.setenv("FASTAPI_SESSION_SECRET", "agentic-rag-test-secret")
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.delenv("REQUIRE_AUTH", raising=False)
    app = create_app()
    client = TestClient(app)
    if reader:
        from ai_actuarial.shared_auth import hash_token

        storage = Storage(database_url)
        try:
            storage.upsert_auth_token_by_hash(
                subject="agentic-reader",
                group_name="registered",
                token_hash=hash_token("reader-test"),
                is_active=True,
            )
        finally:
            storage.close()
        client.headers["X-Auth-Token"] = "reader-test"
    return client, db_path


def test_direct_agentic_read_endpoints_require_markdown(tmp_path, monkeypatch):
    client, _ = _build_client(tmp_path, monkeypatch, reader=False)
    paths = [
        f"search/{name}"
        for name in (
            "summaries",
            "titles",
            "sections",
            "formula-cards",
            "tables",
            "calculation-terms",
        )
    ]
    for path in [*paths, "trace/relations"]:
        response = client.post("/api/agentic-rag/" + path, json={"query": "example"})
        assert response.status_code == 401
        assert response.headers["cache-control"] == "private, no-store"


def test_fastapi_agentic_rag_summary_search_uses_explicit_output_dir(
    tmp_path: Path, monkeypatch
) -> None:
    client, db_path = _build_client(tmp_path, monkeypatch)
    ready_dir = tmp_path / "agentic_ready_data" / "explicit"
    _write_ready_data(ready_dir)

    response = client.post(
        "/api/agentic-rag/search/summaries",
        json={"query": "required capital solvency", "limit": 1, "output_dir": str(ready_dir)},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["query"] == "required capital solvency"
    assert body["limit"] == 1
    assert body["count"] == 1
    assert body["results"][0]["file_url"] == "https://example.test/a.pdf"
    assert body["results"][0]["source"] == "doc_summaries"


def test_fastapi_agentic_rag_title_search_resolves_registry_ready_manifest(
    tmp_path: Path, monkeypatch
) -> None:
    client, db_path = _build_client(tmp_path, monkeypatch)
    ready_dir = tmp_path / "agentic_ready_data" / "kbs" / "kb-a" / "general" / "1"
    _write_ready_data(ready_dir)
    storage = Storage(postgres_url_for_path(str(db_path)))
    try:
        manager = KnowledgeBaseManager(storage)
        manager.create_kb(kb_id="kb-a", name="KB A", kb_mode="manual", manifest_profile="general")
        storage.upsert_agentic_ready_manifest(
            kb_id="kb-a",
            profile="general",
            profile_version="1",
            status="ready",
            output_dir=str(ready_dir),
            artifact_files=["doc_catalog.jsonl", "doc_summaries.jsonl", "sections.jsonl"],
            doc_count=2,
            section_count=1,
            built_at="2026-06-14T00:00:00+00:00",
        )
    finally:
        storage.close()

    response = client.post(
        "/api/agentic-rag/search/titles",
        json={"query": "reserve method", "limit": 3, "kb_id": "kb-a", "profile": "general"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["kb_id"] == "kb-a"
    assert body["profile"] == "general"
    assert "output_dir" not in body
    assert body["results"][0]["title"] == "Reserve Method Note"

    client.app.state.assistant_staff_kb_ids = ["kb-a"]
    for source in ({"kb_id": "kb-a"}, {"output_dir": str(ready_dir)}):
        response = client.post(
            "/api/agentic-rag/search/titles", json={"query": "reserve method", **source}
        )
        assert response.status_code == 404
        assert "Reserve Method Note" not in response.text


def test_fastapi_agentic_rag_title_search_resolves_atomically_published_manifest(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client, db_path = _build_client(tmp_path, monkeypatch)
    ready_dir = tmp_path / "agentic_ready_data" / "staging" / "published"
    _write_ready_data(ready_dir)
    storage = Storage(postgres_url_for_path(str(db_path)))
    try:
        manager = KnowledgeBaseManager(storage)
        manager.create_kb(kb_id="kb-published", name="Published KB", kb_mode="manual")
        publication = storage.record_agentic_ready_publication(
            kb_id="kb-published",
            index_version_id=None,
            source_version_kind="kb_snapshot",
            source_version_id="kbsrc_test",
            profile="general",
            profile_version="1",
            status="validated",
            output_dir=str(ready_dir),
            artifact_files=["doc_catalog.jsonl", "doc_summaries.jsonl", "sections.jsonl"],
            doc_count=2,
            section_count=1,
            built_at="2026-06-14T00:00:00+00:00",
            artifact_digest="published-digest",
        )
        storage.publish_agentic_ready_publication(
            str(publication["publication_id"]),
            expected_active_publication_id=None,
        )
    finally:
        storage.close()

    response = client.post(
        "/api/agentic-rag/search/titles",
        json={"query": "reserve method", "limit": 3, "kb_id": "kb-published"},
    )

    assert response.status_code == 200, response.text
    assert "output_dir" not in response.json()
    assert response.json()["results"][0]["title"] == "Reserve Method Note"


def test_fastapi_agentic_rag_section_search_uses_explicit_output_dir(
    tmp_path: Path, monkeypatch
) -> None:
    client, _db_path = _build_client(tmp_path, monkeypatch)
    ready_dir = tmp_path / "agentic_ready_data" / "explicit"
    _write_ready_data(ready_dir)

    response = client.post(
        "/api/agentic-rag/search/sections",
        json={"query": "Article 19 solvency", "limit": 2, "output_dir": str(ready_dir)},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["search_type"] == "sections"
    assert body["count"] == 1
    assert body["results"][0]["section_id"] == "doc-a#article-19"
    assert body["results"][0]["source"] == "sections_structured"


def test_fastapi_agentic_rag_section_search_uses_kb_manifest_profile_by_default(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client, db_path = _build_client(tmp_path, monkeypatch)
    ready_dir = tmp_path / "agentic_ready_data" / "kbs" / "kb-regulation" / "regulation" / "1"
    _write_ready_data(ready_dir)
    manifest = json.loads((ready_dir / "ready_data_manifest.json").read_text(encoding="utf-8"))
    manifest["profile"] = "regulation"
    (ready_dir / "ready_data_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    storage = Storage(postgres_url_for_path(str(db_path)))
    try:
        manager = KnowledgeBaseManager(storage)
        manager.create_kb(
            kb_id="kb-regulation",
            name="Regulation KB",
            kb_mode="manual",
            manifest_profile="regulation",
        )
        storage.upsert_agentic_ready_manifest(
            kb_id="kb-regulation",
            profile="regulation",
            profile_version="1",
            status="ready",
            output_dir=str(ready_dir),
            artifact_files=[
                "doc_catalog.jsonl",
                "doc_summaries.jsonl",
                "sections.jsonl",
                "sections_structured.jsonl",
                "relations_graph.json",
            ],
            doc_count=2,
            section_count=1,
            built_at="2026-06-14T00:00:00+00:00",
        )
    finally:
        storage.close()

    response = client.post(
        "/api/agentic-rag/search/sections",
        json={"query": "Article 19 solvency", "limit": 2, "kb_id": "kb-regulation"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["profile"] == "regulation"
    assert "output_dir" not in body
    assert body["results"][0]["section_id"] == "doc-a#article-19"

    relation_response = client.post(
        "/api/agentic-rag/trace/relations",
        json={"query": "Article 19", "limit": 2, "kb_id": "kb-regulation"},
    )

    assert relation_response.status_code == 200, relation_response.text
    relation_body = relation_response.json()
    assert relation_body["profile"] == "regulation"
    assert relation_body["results"][0]["relation_type"] == "document_has_section"


def test_fastapi_agentic_rag_trace_relations_uses_explicit_output_dir(
    tmp_path: Path, monkeypatch
) -> None:
    client, _db_path = _build_client(tmp_path, monkeypatch)
    ready_dir = tmp_path / "agentic_ready_data" / "explicit"
    _write_ready_data(ready_dir)

    response = client.post(
        "/api/agentic-rag/trace/relations",
        json={"query": "Article 19", "limit": 2, "output_dir": str(ready_dir)},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["search_type"] == "relations"
    assert body["count"] == 1
    assert body["results"][0]["relation_type"] == "document_has_section"
    assert body["results"][0]["source"] == "relations_graph"


def test_fastapi_agentic_rag_formula_search_endpoints_use_explicit_output_dir(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client, _db_path = _build_client(tmp_path, monkeypatch)
    ready_dir = tmp_path / "agentic_ready_data" / "formula-explicit"
    _write_formula_artifacts(ready_dir)

    formula_response = client.post(
        "/api/agentic-rag/search/formula-cards",
        json={"query": "net premium mortality", "limit": 2, "output_dir": str(ready_dir)},
    )
    assert formula_response.status_code == 200, formula_response.text
    formula_body = formula_response.json()
    assert formula_body["search_type"] == "formula_cards"
    assert formula_body["profile"] == "formula"
    assert formula_body["results"][0]["formula_id"] == "doc-b#formula-1"
    assert formula_body["results"][0]["source"] == "formula_cards"

    table_response = client.post(
        "/api/agentic-rag/search/tables",
        json={"query": "q_x mortality", "limit": 2, "output_dir": str(ready_dir)},
    )
    assert table_response.status_code == 200, table_response.text
    table_body = table_response.json()
    assert table_body["search_type"] == "tables"
    assert table_body["results"][0]["table_id"] == "doc-b#table-1"
    assert table_body["results"][0]["source"] == "tables_structured"

    term_response = client.post(
        "/api/agentic-rag/search/calculation-terms",
        json={"query": "mortality rate", "limit": 2, "output_dir": str(ready_dir)},
    )
    assert term_response.status_code == 200, term_response.text
    term_body = term_response.json()
    assert term_body["search_type"] == "calculation_terms"
    assert term_body["results"][0]["term"] == "mortality rate"
    assert term_body["results"][0]["source"] == "calculation_terms"


def test_fastapi_agentic_rag_search_returns_empty_results_for_no_match(
    tmp_path: Path, monkeypatch
) -> None:
    client, _db_path = _build_client(tmp_path, monkeypatch)
    ready_dir = tmp_path / "agentic_ready_data" / "explicit"
    _write_ready_data(ready_dir)

    response = client.post(
        "/api/agentic-rag/search/summaries",
        json={"query": "nonexistent phrase", "output_dir": str(ready_dir)},
    )

    assert response.status_code == 200, response.text
    assert response.json()["results"] == []
    assert response.json()["count"] == 0


def test_fastapi_agentic_rag_search_rejects_missing_output_dir(tmp_path: Path, monkeypatch) -> None:
    client, _db_path = _build_client(tmp_path, monkeypatch)

    response = client.post(
        "/api/agentic-rag/search/summaries",
        json={"query": "capital", "output_dir": str(tmp_path / "missing-ready")},
    )

    assert response.status_code == 400
    assert "output_dir" in response.json()["error"]


def test_fastapi_agentic_rag_search_rejects_explicit_output_dir_outside_ready_root(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client, _db_path = _build_client(tmp_path, monkeypatch)
    ready_dir = tmp_path / "outside-ready"
    _write_ready_data(ready_dir)

    response = client.post(
        "/api/agentic-rag/search/summaries",
        json={"query": "capital", "output_dir": str(ready_dir)},
    )

    assert response.status_code == 400
    assert "agentic_ready_data" in response.json()["error"]


def test_fastapi_agentic_rag_search_rejects_output_dir_mixed_with_kb_registry(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client, _db_path = _build_client(tmp_path, monkeypatch)
    ready_dir = tmp_path / "agentic_ready_data" / "explicit"
    _write_ready_data(ready_dir)

    response = client.post(
        "/api/agentic-rag/search/titles",
        json={
            "query": "capital",
            "output_dir": str(ready_dir),
            "kb_id": "kb-a",
            "profile": "general",
        },
    )

    assert response.status_code == 400
    assert "cannot be combined" in response.json()["error"]


def test_fastapi_agentic_rag_search_rejects_missing_ready_data_registry(
    tmp_path: Path, monkeypatch
) -> None:
    client, _db_path = _build_client(tmp_path, monkeypatch)

    response = client.post(
        "/api/agentic-rag/search/titles",
        json={"query": "capital", "kb_id": "kb-missing", "profile": "general"},
    )

    assert response.status_code == 404
    assert "ready_data" in response.json()["error"]


def test_fastapi_agentic_rag_search_rejects_not_ready_registry_manifest(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client, db_path = _build_client(tmp_path, monkeypatch)
    ready_dir = tmp_path / "agentic_ready_data" / "kbs" / "kb-building" / "general" / "1"
    _write_ready_data(ready_dir)
    storage = Storage(postgres_url_for_path(str(db_path)))
    try:
        manager = KnowledgeBaseManager(storage)
        manager.create_kb(
            kb_id="kb-building", name="Building KB", kb_mode="manual", manifest_profile="general"
        )
        storage.upsert_agentic_ready_manifest(
            kb_id="kb-building",
            profile="general",
            profile_version="1",
            status="building",
            output_dir=str(ready_dir),
        )
    finally:
        storage.close()

    response = client.post(
        "/api/agentic-rag/search/titles",
        json={"query": "capital", "kb_id": "kb-building", "manifest_profile": "general"},
    )

    assert response.status_code == 409
    assert "not ready" in response.json()["error"]


def test_fastapi_agentic_rag_search_rejects_registry_output_dir_outside_ready_root(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client, db_path = _build_client(tmp_path, monkeypatch)
    ready_dir = tmp_path / "outside-ready"
    _write_ready_data(ready_dir)
    storage = Storage(postgres_url_for_path(str(db_path)))
    try:
        manager = KnowledgeBaseManager(storage)
        manager.create_kb(
            kb_id="kb-outside", name="Outside KB", kb_mode="manual", manifest_profile="general"
        )
        storage.upsert_agentic_ready_manifest(
            kb_id="kb-outside",
            profile="general",
            profile_version="1",
            status="ready",
            output_dir=str(ready_dir),
        )
    finally:
        storage.close()

    response = client.post(
        "/api/agentic-rag/search/titles",
        json={"query": "capital", "kb_id": "kb-outside", "profile": "general"},
    )

    assert response.status_code == 400
    assert "agentic_ready_data" in response.json()["error"]


def test_fastapi_agentic_rag_chat_rejects_explicit_output_dir(tmp_path: Path, monkeypatch) -> None:
    client, _db_path = _build_client(tmp_path, monkeypatch, reader=False)
    ready_dir = tmp_path / "agentic_ready_data" / "explicit"
    _write_ready_data(ready_dir)

    response = client.post(
        "/api/agentic-rag/chat",
        json={
            "query": "How does Article 19 define required capital?",
            "limit": 2,
            "output_dir": str(ready_dir),
        },
    )

    assert response.status_code == 400
    assert response.json()["error"].startswith("output_dir is not supported")


@pytest.mark.parametrize("offset_seconds", [0, 1])
def test_fastapi_agentic_rag_chat_is_retired_at_and_after_sunset(
    tmp_path: Path,
    monkeypatch,
    offset_seconds: int,
) -> None:
    monkeypatch.setattr(
        agentic_rag_router,
        "datetime",
        _datetime_at_agentic_chat_sunset(offset_seconds),
    )
    client, _db_path = _build_client(tmp_path, monkeypatch, reader=False)

    response = client.post(
        "/api/agentic-rag/chat",
        json={"query": "capital", "kb_id": "kb-a"},
    )

    assert response.status_code == 410
    assert response.json() == {
        "success": False,
        "error": "Endpoint retired; use /api/chat/query",
    }


def test_fastapi_agentic_rag_chat_resolves_registry_manifest_profile(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from ai_actuarial.api.services import chat as chat_service

    monkeypatch.setenv("OPENAI_API_KEY", "agentic-chat-test-key")
    monkeypatch.setattr(
        chat_service,
        "_synthesize_agentic_response",
        lambda **kwargs: ("Deterministic agentic answer", "deterministic_fallback"),
    )
    client, db_path = _build_client(tmp_path, monkeypatch, reader=False)
    ready_dir = tmp_path / "agentic_ready_data" / "kbs" / "kb-regulation" / "regulation" / "1"
    _write_ready_data(ready_dir)
    manifest = json.loads((ready_dir / "ready_data_manifest.json").read_text(encoding="utf-8"))
    manifest["profile"] = "regulation"
    (ready_dir / "ready_data_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    storage = Storage(postgres_url_for_path(str(db_path)))
    try:
        manager = KnowledgeBaseManager(storage)
        manager.create_kb(
            kb_id="kb-regulation",
            name="Regulation KB",
            kb_mode="manual",
            manifest_profile="regulation",
        )
        for label in ("a", "b"):
            url = f"https://example.test/{label}.pdf"
            storage.insert_file(
                url=url,
                sha256=label * 64,
                title=label,
                source_site="example.test",
                source_page_url="https://example.test",
                original_filename=f"{label}.pdf",
                local_path=f"{label}.pdf",
                bytes=10,
                content_type="application/pdf",
            )
            storage._conn.execute(
                "INSERT INTO rag_kb_files (kb_id,file_url,added_at) VALUES (?,?,?)",
                ("kb-regulation", url, "2026-06-14"),
            )
        storage._conn.commit()
        storage.upsert_agentic_ready_manifest(
            kb_id="kb-regulation",
            profile="regulation",
            profile_version="1",
            status="ready",
            output_dir=str(ready_dir),
            artifact_files=[
                "doc_catalog.jsonl",
                "doc_summaries.jsonl",
                "sections.jsonl",
                "sections_structured.jsonl",
                "relations_graph.json",
            ],
            doc_count=2,
            section_count=1,
            built_at="2026-06-14T00:00:00+00:00",
        )
    finally:
        storage.close()

    response = client.post(
        "/api/agentic-rag/chat",
        json={
            "query": "How does Article 19 define required capital?",
            "limit": 2,
            "kb_id": "kb-regulation",
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()["data"]
    assert body["metadata"]["kb_id"] == "kb-regulation"
    assert body["metadata"]["profile"] == "regulation"
    assert body["citations"]
    assert body["metadata"]["tool_trace"]
    assert body["metadata"]["category"] == "document_qa"


def test_fastapi_agentic_rag_chat_rejects_empty_query(tmp_path: Path, monkeypatch) -> None:
    client, _db_path = _build_client(tmp_path, monkeypatch, reader=False)
    ready_dir = tmp_path / "agentic_ready_data" / "explicit"
    _write_ready_data(ready_dir)

    response = client.post("/api/agentic-rag/chat", json={"query": "   ", "kb_id": "kb-a"})

    assert response.status_code == 400
    assert "Message" in response.json()["error"]


def test_fastapi_agentic_rag_chat_preserves_missing_kb_validation(
    tmp_path: Path, monkeypatch
) -> None:
    client, _db_path = _build_client(tmp_path, monkeypatch, reader=False)

    response = client.post("/api/agentic-rag/chat", json={"query": "capital"})

    assert response.status_code == 400
    assert response.json() == {"error": "output_dir or kb_id is required"}


def test_fastapi_agentic_rag_chat_reuses_missing_ready_data_registry_error(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client, db_path = _build_client(tmp_path, monkeypatch, reader=False)

    response = client.post(
        "/api/agentic-rag/chat", json={"query": "capital", "kb_id": "kb-missing"}
    )

    assert response.status_code == 503
    payload = response.json()
    assert payload["success"] is False
    assert payload["code"] == "CHAT_AGENTIC_UNAVAILABLE"
    assert payload["retryable"] is True
    assert payload["error"] == (
        "Agentic ready data is temporarily unavailable. Retry, or contact an administrator."
    )
    assert "conversation_id" not in payload
    assert "message_id" not in payload
    assert "manifest" not in response.text.lower()
    storage = Storage(postgres_url_for_path(str(db_path)))
    try:
        messages_table = storage._conn.execute("SELECT to_regclass('messages')").fetchone()[0]
        assert (
            messages_table is None
            or storage._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
        )
    finally:
        storage.close()


def test_fastapi_agentic_rag_chat_reuses_not_ready_registry_error(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client, db_path = _build_client(tmp_path, monkeypatch, reader=False)
    ready_dir = tmp_path / "agentic_ready_data" / "kbs" / "kb-building" / "general" / "1"
    _write_ready_data(ready_dir)
    storage = Storage(postgres_url_for_path(str(db_path)))
    try:
        manager = KnowledgeBaseManager(storage)
        manager.create_kb(
            kb_id="kb-building", name="Building KB", kb_mode="manual", manifest_profile="general"
        )
        storage.upsert_agentic_ready_manifest(
            kb_id="kb-building",
            profile="general",
            profile_version="1",
            status="building",
            output_dir=str(ready_dir),
        )
    finally:
        storage.close()

    response = client.post(
        "/api/agentic-rag/chat", json={"query": "capital", "kb_id": "kb-building"}
    )

    assert response.status_code == 503
    payload = response.json()
    assert payload["success"] is False
    assert payload["code"] == "CHAT_AGENTIC_UNAVAILABLE"
    assert payload["retryable"] is True
    assert payload["error"] == (
        "Agentic ready data is temporarily unavailable. Retry, or contact an administrator."
    )
    assert "conversation_id" not in payload
    assert "message_id" not in payload
    assert str(ready_dir) not in response.text
    assert "not ready" not in response.text.lower()
    storage = Storage(postgres_url_for_path(str(db_path)))
    try:
        messages_table = storage._conn.execute("SELECT to_regclass('messages')").fetchone()[0]
        assert (
            messages_table is None
            or storage._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
        )
    finally:
        storage.close()


def test_fastapi_agentic_rag_chat_does_not_hide_tool_runtime_errors(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client, _db_path = _build_client(tmp_path, monkeypatch, reader=False)
    ready_dir = tmp_path / "agentic_ready_data" / "explicit"
    _write_ready_data(ready_dir)

    def _raise_runtime_error(*_args, **_kwargs) -> list[dict[str, object]]:
        raise RuntimeError("tool runtime failure")

    monkeypatch.setitem(agentic_loop._TOOL_FUNCTIONS, "search_sections", _raise_runtime_error)
    no_raise_client = TestClient(client.app, raise_server_exceptions=False)

    response = no_raise_client.post(
        "/api/agentic-rag/chat",
        json={
            "query": "How does Article 19 define required capital?",
            "output_dir": str(ready_dir),
        },
    )

    assert response.status_code == 400
    assert response.json()["error"].startswith("output_dir is not supported")


def test_agentic_rag_registry_profile_lookup_does_not_hide_postgresql_errors(
    tmp_path: Path, monkeypatch
) -> None:
    import psycopg2

    class _BrokenConn:
        def execute(self, *_args, **_kwargs):
            raise psycopg2.OperationalError("connection is unavailable")

    class _BrokenStorage:
        def __init__(self, _db_path: str) -> None:
            self._conn = _BrokenConn()

        def get_agentic_ready_manifest(self, **_kwargs):
            raise AssertionError("manifest lookup should not run after profile lookup failure")

        def close(self) -> None:
            pass

    monkeypatch.setattr(agentic_rag_service, "Storage", _BrokenStorage)

    with pytest.raises(psycopg2.OperationalError, match="connection is unavailable"):
        agentic_rag_service._resolve_ready_output_dir(
            db_path=str(tmp_path / "index.db"),
            payload={"kb_id": "kb-regulation"},
        )
