import datetime as dt
import json
from contextlib import closing
from types import SimpleNamespace

import pytest

from ai_actuarial import capacity, collection_quality, content_hub
from ai_actuarial import local_collection_runtime as runtime
from ai_actuarial import local_collection_target_worker as worker
from ai_actuarial.api.services.read import get_file_detail
from ai_actuarial.collection_quality import collection_quality_candidates, finish_collection_quality
from ai_actuarial.original_derivative_repair import repair_original_derivative
from ai_actuarial.publication_date_hub import (
    backfill_original_dates,
    date_projection_page,
    register_operator_publication_date,
)
from ai_actuarial.publication_date_site import apply_date_projection
from ai_actuarial.publication_dates import extract_original_dates
from ai_actuarial.rag.knowledge_base import KnowledgeBaseManager
from ai_actuarial.report_material_site import apply_material_projection, read_chunk_versions
from ai_actuarial.storage import Storage
from tests.postgres_helpers import postgres_url_for_path
from tests.test_local_collection_target_worker import _FakeKB, _item
from tests.test_publication_dates import TITLE, _cover, _html, _write_original
from tests.test_report_materials import _database, _schema


def test_daily_relationship_quality_uses_exact_receipts_and_keeps_unknown_until_recovery(tmp_path):
    pair = {
        "page_version_id": 27,
        "page_url": "https://www.soa.org/research/report/",
        "page_sha256": "a" * 64,
        "target_version_id": 13,
        "target_url": "https://www.soa.org/research/report-zh.pdf",
        "target_sha256": "b" * 64,
        "role": "translation",
    }
    confirmed = {
        "page_version_id": 27,
        "target_version_id": 13,
        "role": "translation",
        "roles": ["translation"],
        "source": "confirmed",
        "target": "confirmed",
        "forward": "confirmed",
        "reverse": "confirmed",
    }
    wrong = {**confirmed, "roles": ["primary"], "forward": "missing", "reverse": "missing"}
    state = {}
    flow = runtime._load_flow_module()
    receipts = tmp_path / "receipts"

    def check(day_text, observations, reasons=()):
        quality = collection_quality.finish_relationship_quality(
            state,
            "soa",
            day_text,
            [{"pair": pair, "reasons": reasons, "previous_page_version_id": 17}],
            observations,
        )
        original_quality = {"status": "checked", "checked_count": 1, "cases": []}
        original_quality["relationships"] = quality
        receipt = runtime._write_receipt(
            receipts,
            day_text,
            "soa",
            {"downloaded": runtime._receipt_stage("succeeded", count=1)},
            [],
            None,
            quality=original_quality,
        )
        assert (
            flow.read_receipts(receipts)[(day_text, "soa")]["collection_quality"]
            == original_quality
        )
        day = dt.date.fromisoformat(day_text)
        output = flow._normalize_runtime_output(
            {
                "schema_version": 1,
                "date_local": day_text,
                "runs": [receipt, {"site_id": "cas", "error": "site run interrupted"}],
                "collection_quality": {"schema_version": 1, "sites": {"soa": original_quality}},
            },
            day,
            tmp_path,
        )
        report = flow.make_report(day, flow.read_receipts(receipts), runtime_output=output)
        missing = flow.make_report(day, {}, runtime_output=output)
        assert missing["collection_quality"]["relationships"]["status"] == "unknown"
        assert not missing["collection_quality"]["relationships"]["cases"]
        return quality, report

    initial, report = check(
        "2026-12-28",
        {"china": {"quality_readback": [wrong]}, "overseas": {"quality_readback": [confirmed]}},
        ["missing_current"],
    )
    expected = {"missing_current", "broken_reverse", "wrong_translation_role", "two_site_drift"}
    assert {row["reason"] for row in initial["cases"]} == expected
    assert report["collection_quality"]["relationships"]["unknown_sites"] == ["cas"]
    assert report["collection_quality"]["relationships"]["open_count"] == 4
    assert "Reverse link unavailable" in flow.render_markdown(report, "en")
    waiting, _ = check(
        "2026-12-29", {"china": {"quality_readback": [confirmed]}, "overseas": {"error": "outage"}}
    )
    unresolved = [row for row in waiting["cases"] if row["status"] == "open"]
    assert {row["reason"] for row in unresolved} == expected - {"missing_current"}
    assert waiting["status"] == "partial" and waiting["unknown_count"] == 1
    recovered, report = check(
        "2026-12-30",
        {target: {"quality_readback": [confirmed]} for target in ("china", "overseas")},
    )
    assert {row["status"] for row in recovered["cases"]} == {"recovered"}
    assert not state["relationship_quality_pending"]
    assert report["collection_quality"]["relationships"]["recovered_count"] == 4
    assert "Recovery confirmed" in flow.render_markdown(report, "en")

    broken = {
        **confirmed,
        "source": "unavailable",
        "forward": "unavailable",
        "reverse": "unavailable",
    }
    opened, _ = check(
        "2026-12-31", {target: {"quality_readback": [broken]} for target in ("china", "overseas")}
    )
    assert {(row["reason"], row["status"]) for row in opened["cases"]} == {
        ("broken_reverse", "open")
    }
    unavailable = {**broken, "target": "unavailable"}
    pending, report = check(
        "2027-01-01",
        {target: {"quality_readback": [unavailable]} for target in ("china", "overseas")},
    )
    assert not any(row["status"] == "recovered" for row in pending["cases"])
    assert pending["pending_retries"] == 1
    assert report["collection_quality"]["relationships"]["recovered_count"] == 0
    assert "Reverse link unavailable" in flow.render_markdown(report, "en")
    recovered, report = check(
        "2027-01-02",
        {target: {"quality_readback": [confirmed]} for target in ("china", "overseas")},
    )
    assert {(row["reason"], row["status"]) for row in recovered["cases"]} == {
        ("broken_reverse", "recovered")
    }
    assert report["collection_quality"]["relationships"]["recovered_count"] == 1
    overlapping = {**confirmed, "roles": ["primary", "translation"]}
    conflict, _ = check(
        "2027-01-03",
        {target: {"quality_readback": [overlapping]} for target in ("china", "overseas")},
    )
    assert {(row["reason"], row["status"]) for row in conflict["cases"]} == {
        ("wrong_translation_role", "open")
    }


def test_daily_quality_keeps_each_earlier_translation_when_newer_history_only_confirms_primary(
    monkeypatch,
):
    page_url = "https://www.soa.org/resources/research-reports/2025/ai-member-survey-summer-2025/"
    root = "https://www.soa.org/globalassets/assets/files/resources/research-report/2025/"
    translation_url = root + "2025-11-ait-172-ai-quarter-survey-report-chinese.pdf"
    primary = {
        "page_version_id": 49590,
        "role": "primary",
        "target_version_id": 49466,
        "current_target_version_id": 49466,
        "resolved_url": root + "2025-11-ait-172-ai-quarter-survey-report.pdf",
        "target_sha256": "a" * 64,
    }
    translation = {
        "page_version_id": 49590,
        "role": "translation",
        "target_version_id": 49468,
        "current_target_version_id": 49468,
        "resolved_url": translation_url,
        "target_url": translation_url,
        "target_sha256": "b" * 64,
    }
    monkeypatch.setattr(
        collection_quality,
        "material_relationship_inventory",
        lambda **kwargs: {
            "sources": [
                {
                    "version_id": 52843,
                    "url": page_url,
                    "sha256": "c" * 64,
                    "historical": [primary, translation, {**primary, "page_version_id": 51591}],
                    "current": [
                        {
                            "status": "pending",
                            "role": "unclassified",
                            "target_url": translation_url,
                            "reason": "language_conflict",
                        }
                    ],
                }
            ],
            "has_more": False,
        },
    )
    rows, truncated = collection_quality.relationship_quality_candidates({}, "soa", [52843], None)
    assert not truncated
    assert {
        row["pair"]["target_version_id"]: (row["previous_page_version_id"], row["reasons"])
        for row in rows
    } == {
        49466: (51591, ["missing_current"]),
        49468: (49590, ["missing_current", "wrong_translation_role"]),
    }


@pytest.mark.parametrize("fail_after_binding", [False, True, "withdrawn"])
def test_derivative_preview_apply_partial_ready_and_repeat(
    tmp_path, monkeypatch, fail_after_binding
):
    url = "https://example.test/repair.pdf"
    raw = _cover(TITLE, TITLE, "September 2024")
    old_text = "Pricing models use AI methods."
    new_text = "## Page 1\n\nPricing models use AI methods. Reviewed explanatory paragraph."
    hub_db = _database(tmp_path, "repair-hub")
    opts = {"database_url": hub_db, "schema": _schema(hub_db)}
    monkeypatch.setattr(content_hub, "HUB_SCHEMA", opts["schema"])
    content_hub.apply_content_hub_schema(**opts)
    hub_root = tmp_path / "hub-files"
    source = content_hub.ingest_live_article(
        canonical_url=url,
        source_page_url=url,
        source_site="soa",
        title=TITLE,
        raw_bytes=raw,
        markdown=old_text,
        content_type="application/pdf",
        data_root=hub_root,
        **opts,
    )
    version = source["content_version_id"]
    old = _item(url, raw, old_text, version=version)
    fields = (
        "categories",
        "bilingual_metadata",
        "date_facts",
        "date_review_status",
        "date_review_reason",
        "date_review_unresolved",
    )
    content_hub.save_live_enrichment(
        **{key: old[key] for key in fields},
        primary_category="AI",
        content_version_id=version,
        markdown_text_variant_id=source["markdown_text_variant_id"],
        markdown_sha256=source["markdown_sha256"],
        recipe="initial",
        run_id="initial",
        **opts,
    )
    exact = content_hub.content_hub_read_version(url, source["raw_sha256"], **opts)
    candidate_annotations = {key: old[key] for key in fields}
    candidate_annotations["bilingual_metadata"] = {
        lang: {**package, "summary": "Reviewed explanatory paragraph."}
        for lang, package in old["bilingual_metadata"].items()
    }
    candidate = tmp_path / "candidate.json"
    (tmp_path / "new.md").write_text(new_text, encoding="utf-8")
    candidate.write_text(
        json.dumps(
            {
                "url": url,
                "raw_sha256": source["raw_sha256"],
                "version_id": version,
                "prior_markdown_text_variant_id": exact["markdown_text_variant_id"],
                "prior_bound_markdown_sha256": exact["hub_markdown_sha256"],
                "prior_annotation_result_sha256": exact["annotation"]["result_sha256"],
                "candidate_markdown_file": "new.md",
                "candidate_markdown_sha256": worker._hash(new_text.encode()),
                "recipe": "reviewed",
                "run_id": "repair",
                "candidate_enrichment": candidate_annotations,
            }
        ),
        encoding="utf-8",
    )
    targets = {}
    profiles = {}
    old_citations = {}
    for target in ("china", "overseas"):
        root = tmp_path / target
        db = postgres_url_for_path(root / "db")
        targets[target] = (db, root)
        with closing(Storage(db, data_root=root)) as storage:
            manager = KnowledgeBaseManager(storage)
            _write_original(
                storage,
                url,
                raw,
                source,
                "2026-12-01T12:00:00+00:00",
                markdown=old_text,
                title=TITLE,
                bind=False,
            )
            storage.update_file_markdown(url, old_text, "local-live-capture-v1")
            item = {
                **old,
                "markdown_text_variant_id": exact["markdown_text_variant_id"],
                "source_signature": exact["annotation"]["source_signature"],
            }
            normalized = worker._normalize_item(item, target, ["AI", "Pricing", "Other"])
            metadata = normalized["serving_metadata"]
            metadata["hub_enrichment"]["result_sha256"] = exact["annotation"]["result_sha256"]
            metadata["zh"]["original_field"] = "preserve"
            storage.upsert_catalog_item(
                {
                    "url": url,
                    "sha256": source["raw_sha256"],
                    "category": "AI",
                    "summary": old["bilingual_metadata"]["en"]["summary"],
                    "bilingual_metadata": metadata,
                    "keywords": ["site"],
                },
                pipeline_version="source-capture-v1",
            )
            for kb_id in ("ai", "all") if target == "china" else ("ai",):
                if manager.get_kb(kb_id) is None:
                    manager.create_kb(kb_id=kb_id, name=kb_id)
                manager.add_files_to_kb(kb_id, [url])
                profile = profiles.get(target)
                if not profile:
                    profile = storage.create_chunk_profile(
                        name="pinned test", chunk_size=120, chunk_overlap=12
                    )["profile_id"]
                profiles[target] = profile
                chunk = storage.get_or_create_file_chunk_set(
                    file_url=url, profile_id=profile, markdown_hash=worker._hash(old_text.encode())
                )
                storage.bind_chunk_set_to_kb(
                    kb_id=kb_id,
                    file_url=url,
                    chunk_set_id=chunk["chunk_set_id"],
                    binding_mode="pin",
                )
                storage.replace_global_chunks(
                    chunk_set_id=chunk["chunk_set_id"],
                    chunks=[{"content": old_text, "token_count": 6}],
                )
                [section] = storage.list_chunks_for_embedding([chunk["chunk_set_id"]])
                old_citations[target] = chunk["chunk_set_id"], (url, section["chunk_id"], old_text)
        apply_material_projection(
            {
                "schema_version": 1,
                "target": target,
                "events": [
                    {
                        "revision": 1,
                        "aliases": [],
                        "links": [],
                        "members": [
                            {
                                "version_id": version,
                                "url": url,
                                "sha256": source["raw_sha256"],
                                "material_id": version,
                                "role": "body",
                                "multiple_versions": False,
                            }
                        ],
                    }
                ],
            },
            storage_factory=lambda: Storage(db, data_root=root),
        )
        old_chunk, citation = old_citations[target]
        with closing(Storage(db, data_root=root)) as storage:
            assert (
                storage._conn.execute(
                    "SELECT 1 FROM report_chunk_versions WHERE chunk_set_id = ?", (old_chunk,)
                ).fetchone()
                is None
            )
        assert read_chunk_versions(db, [citation])[citation]["content_version_id"] == version
    config = {
        "data_root": hub_root,
        "targets": {target: {"host": "isolated"} for target in targets},
    }
    readiness = set()
    attempted = []
    monkeypatch.setattr(capacity, "ensure_capacity", lambda **kwargs: None)

    def confirm(storage, kb, _articles, *, markdown_sha256=None):
        assert markdown_sha256 in {None, worker._hash(new_text.encode())}
        return (
            {"index_version_id": kb.kb_id}
            if (storage.data_root.name, kb.kb_id) in readiness
            else None
        )

    def refresh(runtime_instance, storage, kb, urls, *, derivative=None):
        target = runtime_instance.data_root.name
        attempted.append((target, kb.kb_id, urls))
        fail = target == "overseas" and len(attempted) == 3
        if fail and not fail_after_binding:
            raise RuntimeError("controlled index retry")
        for file_url in urls:
            digest = worker._hash(
                storage.get_file_with_catalog(file_url)["markdown_content"].encode()
            )
            chunk = storage.get_or_create_file_chunk_set(
                file_url=file_url,
                profile_id=profiles[target],
                markdown_hash=digest,
            )
            storage.bind_chunk_set_to_kb(
                kb_id=kb.kb_id,
                file_url=file_url,
                chunk_set_id=chunk["chunk_set_id"],
                binding_mode="pin" if derivative else "follow_latest",
            )
        if fail:
            raise RuntimeError("controlled index retry after binding")
        if derivative:
            assert derivative["markdown_sha256"] == worker._hash(new_text.encode())
        readiness.add((target, kb.kb_id))
        return {"index_version_id": kb.kb_id}

    monkeypatch.setattr(worker, "_confirm_current_ready", confirm)
    monkeypatch.setattr(worker, "_refresh_ready", refresh)

    def invoke(_config, target, payload):
        db, root = targets[target]
        if payload.get("operation") == "read_original_derivative":
            return worker.read_original_derivative(
                payload, storage_factory=lambda: Storage.open_read_only(db, data_root=root)
            )
        if payload.get("original_derivative"):
            assert "raw_bytes_b64" not in payload["items"][0]
        native = SimpleNamespace(
            data_root=root, _load_site_config=lambda: {}, _resolve_db_path=lambda _: db
        )
        dimension = 1024 if target == "china" else 3072
        ids = ("ai", "all") if target == "china" else ("ai",)
        return worker.apply_batch(
            payload,
            runtime_factory=lambda: native,
            storage_factory=Storage,
            manager_factory=lambda _: SimpleNamespace(
                get_kb=lambda key: _FakeKB(key, dimension) if key in ids else None
            ),
        )

    monkeypatch.setattr(runtime, "_invoke_target_worker", invoke)
    preview_path, receipt_path = tmp_path / "preview.json", tmp_path / "receipt.json"
    if fail_after_binding == "withdrawn":
        from ai_actuarial import original_derivative_repair, rights_hub, rights_site
        from ai_actuarial.collection_site_skills import RIGHTS_CHECKLISTS
        from tests.test_rights_hub import entry

        ledger = rights_hub.Hub(hub_db, opts["schema"])
        registration = entry(url, source_id="soa")
        monkeypatch.setitem(
            RIGHTS_CHECKLISTS,
            ("soa", registration["skill_version"], "attachment"),
            ("document", "page:1"),
        )
        registration["channels"].extend(
            {
                "target": "local-editor",
                "actions": ["send_text"],
                "language": language,
                "audience": "internal",
                "basis_ref": "synthetic preview",
            }
            for language in ("zh", "en")
        )
        ledger.register(registration)
        ledger.inspect(url, raw)
        monkeypatch.setattr(rights_site, "Hub", lambda: ledger)
        for target, (db, root) in targets.items():
            assert rights_site.apply_projection(
                {
                    "target": target,
                    "schema_version": 1,
                    "events": rights_hub.projection_page(0, target=target, **opts),
                },
                storage_factory=lambda db=db, root=root: Storage(db, data_root=root),
            )["authority_current"]
    preview = repair_original_derivative(config, hub_db, candidate)
    preview_path.write_text(json.dumps(preview), encoding="utf-8")
    for path in (candidate, tmp_path / "new.md", preview_path):
        unchanged = path.read_bytes()
        with pytest.raises(ValueError, match="receipt destination separate"):
            repair_original_derivative(
                config, hub_db, candidate, preview_path=preview_path, receipt_path=path
            )
        assert path.read_bytes() == unchanged
    assert (
        content_hub.content_hub_read_version(url, source["raw_sha256"], **opts)["markdown"]
        == old_text
    )
    db, root = targets["overseas"]
    with closing(Storage(db, data_root=root)) as storage:
        storage.update_file_markdown(url, old_text, "manual")
        with pytest.raises(ValueError, match="manual"):
            repair_original_derivative(
                config, hub_db, candidate, preview_path=preview_path, receipt_path=receipt_path
            )
        assert not receipt_path.exists()
        assert (
            content_hub.content_hub_read_version(url, source["raw_sha256"], **opts)["markdown"]
            == old_text
        )
        storage.update_file_markdown(url, old_text, "local-live-capture-v1")
    if fail_after_binding == "withdrawn":
        ledger.stop(url, "withdrawal", "synthetic withdrawal after preview")
        monkeypatch.setattr(
            original_derivative_repair,
            "read_report_artifact",
            lambda *a, **kw: pytest.fail("withdrawn original read"),
        )
        monkeypatch.setattr(
            runtime,
            "_invoke_target_worker",
            lambda *a, **kw: pytest.fail("withdrawn original transmitted"),
        )
        for options in ({}, {"preview_path": preview_path, "receipt_path": receipt_path}):
            with pytest.raises(rights_hub.RightsPending):
                repair_original_derivative(config, hub_db, candidate, **options)
        with pytest.raises(rights_hub.RightsPending):
            content_hub.stage_original_derivative(
                url,
                source["raw_sha256"],
                version,
                preview["hub_before"],
                new_text,
                "reviewed",
                hub_db,
                schema=opts["schema"],
            )
        with pytest.raises(rights_hub.RightsPending):
            content_hub.save_live_enrichment(
                **candidate_annotations,
                primary_category="AI",
                content_version_id=version,
                markdown_text_variant_id=source["markdown_text_variant_id"],
                markdown_sha256=source["markdown_sha256"],
                recipe="reviewed",
                run_id="repair",
                _derivative_before=preview["hub_before"],
                **opts,
            )
        assert not receipt_path.exists() and not attempted
        assert (
            content_hub.content_hub_read_version(url, source["raw_sha256"], **opts)["markdown"]
            == old_text
        )
        return
    first = repair_original_derivative(
        config, hub_db, candidate, preview_path=preview_path, receipt_path=receipt_path
    )
    assert first["targets"]["china"]["ready_status"] == "succeeded"
    assert first["targets"]["overseas"]["ready_status"] == "failed"
    old_chunk, citation = old_citations["overseas"]
    assert read_chunk_versions(db, [citation]) == {
        citation: {
            "content_version_id": version,
            "raw_sha256": source["raw_sha256"],
            "markdown_sha256": worker._hash(old_text.encode()),
        }
    }
    normal = invoke(
        config,
        "overseas",
        {
            "target": "overseas",
            "ready_pending": True,
            "ready_checks": [[url, source["raw_sha256"]]],
            "approved_categories": ["AI", "Pricing", "Other"],
        },
    )
    assert normal["ready_status"] != "succeeded"
    assert (
        invoke(
            config,
            "overseas",
            {
                "target": "overseas",
                "ready_pending": True,
                "approved_categories": ["AI", "Pricing", "Other"],
            },
        )["ready_status"]
        != "succeeded"
    )
    assert len(attempted) == 3
    with closing(Storage(db, data_root=root)) as storage:
        assert worker._read_pending_ready(root, "overseas") == {}
        binding = worker._derivative_bindings(storage, url)["ai"]
        assert binding["binding_mode"] == "pin"
        assert binding["markdown_sha256"] == worker._hash(
            (new_text if fail_after_binding else old_text).encode()
        )
        if fail_after_binding:
            storage.bind_chunk_set_to_kb(
                kb_id="ai",
                file_url=url,
                chunk_set_id=binding["chunk_set_id"],
                binding_mode="follow_latest",
            )
    if fail_after_binding:
        readiness.add(("overseas", "ai"))
        changed_mode = repair_original_derivative(
            config, hub_db, candidate, preview_path=preview_path, receipt_path=receipt_path
        )
        assert changed_mode["targets"]["overseas"]["ready_status"] == "failed"
        readiness.remove(("overseas", "ai"))
        with closing(Storage(db, data_root=root)) as storage:
            storage.bind_chunk_set_to_kb(
                kb_id="ai",
                file_url=url,
                chunk_set_id=binding["chunk_set_id"],
                binding_mode="pin",
            )
    second = repair_original_derivative(
        config, hub_db, candidate, preview_path=preview_path, receipt_path=receipt_path
    )
    assert second["hub"]["status"] == "already_current"
    assert second["targets"]["overseas"]["ready_status"] == "succeeded"
    assert second["targets"]["overseas"]["acknowledgements"][0]["status"] == "already_current"
    old_snapshot = first["targets"]["overseas"]["snapshot"]
    new_snapshot = second["targets"]["overseas"]["snapshot"]
    assert old_snapshot["markdown_updated_at"] == new_snapshot["markdown_updated_at"]
    assert old_snapshot["file"]["pipeline_version"] == worker._DERIVATIVE_PENDING_PIPELINE
    assert new_snapshot["file"]["pipeline_version"] == "source-capture-v1"
    assert old_snapshot["markdown_source"] == worker._LIVE_MARKDOWN_SOURCE
    assert new_snapshot["markdown_source"] == worker._LIVE_MARKDOWN_SOURCE
    assert len(attempted) == 4
    assert attempted[-1] == ("overseas", "ai", [] if fail_after_binding else [url])
    with closing(Storage(db, data_root=root)) as storage:
        assert (
            storage._conn.execute(
                "SELECT COUNT(*) FROM report_chunk_versions WHERE chunk_set_id = ?", (old_chunk,)
            ).fetchone()[0]
            == 1
        )
    repaired = content_hub.content_hub_read_version(url, source["raw_sha256"], **opts)
    assert repaired["markdown"] == new_text and repaired["content_version_id"] == version
    for target, (db, root) in targets.items():
        with closing(Storage(db, data_root=root)) as storage:
            readback = worker._derivative_snapshot(storage, preview["identity"])
            assert readback["file"] == preview["targets"][target]["file"]
            assert readback["file"]["pipeline_version"] == "source-capture-v1"
            assert readback["bilingual_metadata"]["zh"]["original_field"] == "preserve"
            assert readback["catalog_keywords"] == ["site"]
            assert {value["binding_mode"] for value in readback["bindings"].values()} == {"pin"}
    revised_raw = _cover(TITLE, TITLE, "October 2024")
    db, root = targets["overseas"]
    with closing(Storage(db, data_root=root)) as storage:
        _write_original(
            storage,
            url,
            revised_raw,
            {"raw_sha256": worker._hash(revised_raw), "content_version_id": version + 1},
            "2026-12-28T12:00:00+00:00",
            bind=False,
            markdown="New original",
        )
    with pytest.raises(ValueError, match="target does not have this active"):
        repair_original_derivative(
            config, hub_db, candidate, preview_path=preview_path, receipt_path=receipt_path
        )
    with closing(Storage(db, data_root=root)) as storage:
        assert storage.get_file_with_catalog(url)["markdown_content"] == "New original"


def test_quality_uses_exact_target_readback_and_reports_retry_then_recovery(tmp_path, monkeypatch):
    url = "https://www.casact.org/article/pricing"
    raw = _html(
        '<div class="node__meta"><time datetime="2026-07-15">07/15/2026</time></div><p>Pricing models.</p>',
        url=url,
    )
    hub_db = _database(tmp_path, "quality-hub")
    opts = {"database_url": hub_db, "schema": _schema(hub_db)}
    monkeypatch.setattr(content_hub, "HUB_SCHEMA", opts["schema"])
    content_hub.apply_content_hub_schema(**opts)
    source = content_hub.ingest_live_article(
        canonical_url=url,
        source_page_url=url,
        source_site="cas",
        title=TITLE,
        raw_bytes=raw,
        markdown="Pricing models.",
        content_type="text/html",
        data_root=tmp_path,
        **opts,
    )
    version = source["content_version_id"]
    identity = {"version_id": version, "url": url, "sha256": source["raw_sha256"]}
    options = {**opts, "version_ids": [version]}
    preview = backfill_original_dates(tmp_path, **options)
    assert register_operator_publication_date(
        tmp_path, version, url, source["raw_sha256"], "2026-07-20", **opts
    )["changed"]
    guarded = backfill_original_dates(tmp_path, **options, expected_preview=preview, apply=True)
    assert guarded["versions"][0]["disposition"] == "conflict" and guarded["changed"] == 0
    root = tmp_path / "target"
    target_db = postgres_url_for_path(root / "db")
    with closing(Storage(target_db, data_root=root)) as target:
        _write_original(target, url, raw, source, "2026-12-01T12:00:00+00:00", title=TITLE)
    reply = apply_date_projection(
        {
            "schema_version": 1,
            "target": "china",
            "events": date_projection_page(0, **opts),
            "quality_versions": [identity],
        },
        storage_factory=lambda: Storage(target_db, data_root=root),
    )
    assert reply["quality_readback"][0]["publication_date"] == "2026-07-20"
    article = {**source, "url": url, "discovery_sites": ["cas"], "title": TITLE}
    state = {"articles": {url: article}}
    processed = {"database": {"new_version_ids": [str(version)], "duplicate_version_ids": []}}
    items, truncated = collection_quality_candidates(
        state, "cas", {"downloads": [article]}, processed, hub_db
    )
    quality = finish_collection_quality(state, "cas", "2026-12-20", items, {}, truncated=truncated)
    assert quality["checked_count"] == 1
    assert quality["cases"][0]["reasons"] == {"html_header_missing": "07/15/2026"}
    again, _ = collection_quality_candidates(state, "cas", {"downloads": []}, {}, hub_db)
    assert len(again) == 1
    again[0]["reading"]["markdown"] = "# Article\n\n07/15/2026\n\nPricing models."
    recovery = finish_collection_quality(state, "cas", "2026-12-21", again, {})
    assert recovery["cases"][0]["retry"]
    assert recovery["cases"][0]["recovered"] == ["html_header_missing"]
    assert not state["collection_quality_pending"]
    flow = runtime._load_flow_module()
    day = dt.date(2026, 12, 21)
    runtime_output = flow._normalize_runtime_output(
        {
            "schema_version": 1,
            "date_local": day.isoformat(),
            "runs": [{"site_id": "cas"}],
            "collection_quality": {"schema_version": 1, "sites": {"cas": recovery}},
        },
        day,
        tmp_path,
    )
    daily = flow.make_report(day, {}, runtime_output=runtime_output)
    assert "Recovered: Missing web header date" in flow.render_markdown(daily, "en")
    assert flow.make_report(day, {})["collection_quality"]["status"] == "unknown"


def test_quality_publication_matches_detail_when_only_older_original_has_date_event(tmp_path):
    url = "https://example.test/reissued.html"
    raw = _html("<p>Published: December 20, 2026</p>", url=url)
    revision = _html("<p>Published: December 21, 2026</p>", url=url)
    hub_db = _database(tmp_path, "date-version-hub")
    opts = {"database_url": hub_db, "schema": _schema(hub_db)}
    content_hub.apply_content_hub_schema(**opts)

    def ingest(body):
        return content_hub.ingest_live_article(
            canonical_url=url,
            source_page_url=url,
            source_site="cas",
            title=TITLE,
            raw_bytes=body,
            markdown="# " + TITLE,
            content_type="text/html",
            data_root=tmp_path,
            **opts,
        )

    first = ingest(raw)
    first_events = date_projection_page(0, **opts)
    latest = ingest(revision)
    identity = {
        "version_id": latest["content_version_id"],
        "url": url,
        "sha256": latest["raw_sha256"],
    }
    site = tmp_path / "site"
    site_db = postgres_url_for_path(site / "db")
    with closing(Storage(site_db, data_root=site)) as storage:
        _write_original(storage, url, raw, first, "2026-12-22T12:00:00+00:00", bind=False)
    apply_date_projection(
        {"schema_version": 1, "target": "china", "events": first_events},
        storage_factory=lambda: Storage(site_db, data_root=site),
    )
    with closing(Storage(site_db, data_root=site)) as storage:
        _write_original(
            storage,
            url,
            revision,
            latest,
            "2026-12-23T12:00:00+00:00",
            date="2026-12-21",
            bind=False,
        )
        storage.upsert_catalog_item(
            {
                "url": url,
                "sha256": latest["raw_sha256"],
                "category": "AI",
                "bilingual_metadata": {
                    "hub_enrichment": {
                        "content_version_id": identity["version_id"],
                        "date_facts": {
                            "publication_date": {
                                "semantic": "publication",
                                "value": "2026-12-21",
                                "precision": "day",
                                "evidence": "Published: December 21, 2026",
                            }
                        },
                    }
                },
            }
        )
    reply = apply_date_projection(
        {"schema_version": 1, "target": "china", "events": [], "quality_versions": [identity]},
        storage_factory=lambda: Storage(site_db, data_root=site),
    )
    detail = get_file_detail(db_path=site_db, url=url)
    assert detail["date_evidence"]["publication"]["reason"] == "local_exact_version_unconfirmed"
    assert reply["quality_readback"][0]["status"] == "confirmed"
    assert reply["quality_readback"][0]["publication_date"] == detail["publication_date"] is None


@pytest.mark.parametrize("target_waiting", ["original_pending", None])
def test_quality_queues_first_unconfirmed_target_without_claiming_an_issue(
    target_waiting, monkeypatch
):
    day = "2026-12-22"
    identity = {"url": "https://example.test/new", "sha256": "a" * 64, "version_id": 7}
    markdown = "A readable article about insurance and AI."
    reading = {
        "primary": "AI",
        "markdown": markdown,
        "url": identity["url"],
        "sha256": identity["sha256"],
        "facts": {"publication_date": {"value": "2026-12-21"}},
    }
    item = {"identity": identity, "title": "New", "reading": reading, "pending_body": False}
    confirmation = {
        "version_id": 7,
        "status": "confirmed",
        "publication_date": "2026-12-21",
        "markdown_sha256": worker._hash(markdown.encode()),
    }
    targets = {"china": {"quality_readback": [confirmation]}}
    if target_waiting:
        targets["overseas"] = {"quality_readback": [{"version_id": 7, "status": target_waiting}]}
    state = {"articles": {}}
    initial = finish_collection_quality(state, "cas", day, [item], targets)
    assert len(initial["cases"]) == 1 and initial["unknown_count"] == 1
    assert initial["cases"][0]["reasons"] == {} and initial["cases"][0]["recovered"] == []
    assert initial["cases"][0]["targets"]["overseas"] == (target_waiting or "unknown")
    monkeypatch.setattr(collection_quality, "_read_quality_originals", lambda *_: {7: reading})
    retried, _ = collection_quality_candidates(state, "cas", {}, {}, None)
    assert [row["identity"] for row in retried] == [identity]
    targets["overseas"] = targets["china"]
    resolved = finish_collection_quality(state, "cas", day, retried, targets)
    assert resolved["cases"][0]["recovered"] == []
    assert not state["collection_quality_pending"]


def test_quality_report_folds_recovery_and_recurrence_in_runtime_order(tmp_path):
    day = dt.date(2026, 12, 22)
    identity = {"url": "https://example.test/common", "sha256": "b" * 64, "version_id": 8}
    state = {"articles": {}}
    flow = runtime._load_flow_module()
    sites = {}
    order = []

    def observe(site, markdown, targets=None):
        order.append({"site_id": site})
        item = {
            "identity": identity,
            "title": "Common",
            "pending_body": False,
            "reading": {"primary": "AI", "markdown": markdown},
        }
        if targets is None:
            targets = {
                key: {
                    "quality_readback": [
                        {
                            "version_id": 8,
                            "status": "confirmed",
                            "markdown_sha256": worker._hash(markdown.encode()),
                        }
                    ]
                }
                for key in ("china", "overseas")
            }
        sites[site] = finish_collection_quality(state, site, day.isoformat(), [item], targets)
        payload = json.loads(
            json.dumps(
                {
                    "schema_version": 1,
                    "date_local": day.isoformat(),
                    "runs": order,
                    "collection_quality": {"schema_version": 1, "sites": sites},
                },
                sort_keys=True,
            )
        )
        return flow.make_report(
            day, {}, runtime_output=flow._normalize_runtime_output(payload, day, tmp_path)
        )["collection_quality"]

    assert observe("soa", "")["open_count"] == 1
    recovered = observe("cas", "The newly available body.")
    assert (recovered["open_count"], recovered["recovered_count"]) == (0, 1)
    unknown = observe("aae", "The newly available body.", {})
    assert (unknown["open_count"], unknown["recovered_count"]) == (0, 1)
    assert unknown["cases"][0]["targets"]["china"] == "confirmed"
    reopened = observe("cia-research-publications", "")
    assert (reopened["open_count"], reopened["recovered_count"]) == (1, 0)


def test_quality_waits_for_both_bodies_even_when_a_publication_date_is_missing(tmp_path):
    url = "https://www.casact.org/article/pricing"
    date = "2026-07-15"
    raw = _html(
        f'<div class="node__meta"><time datetime="{date}">07/15/2026</time></div><p>Pricing models.</p>',
        url=url,
    )
    identity = {"url": url, "sha256": worker._hash(raw), "version_id": 8}
    day = dt.date(2026, 12, 22)
    state = {}
    old = "# Pricing\n\nPricing models."
    new = "# Pricing\n\n07/15/2026\n\nPricing models."
    flow = runtime._load_flow_module()
    item = {
        "identity": identity,
        "title": TITLE,
        "pending_body": False,
        "reading": {
            "primary": "AI",
            "facts": {"publication_date": {"value": date}},
            "dates": {"extraction": extract_original_dates(raw, url, TITLE)},
        },
    }

    def observe(hub, china, overseas):
        item["reading"]["markdown"] = hub
        results = {
            target: {
                "quality_readback": [
                    {
                        "version_id": 8,
                        "status": "confirmed",
                        "publication_date": published,
                        "markdown_sha256": worker._hash(body.encode()),
                    }
                ]
            }
            for target, (body, published) in {"china": china, "overseas": overseas}.items()
        }
        quality = finish_collection_quality(state, "cas", day.isoformat(), [item], results)
        output = flow._normalize_runtime_output(
            {
                "schema_version": 1,
                "date_local": day.isoformat(),
                "runs": [{"site_id": "cas"}],
                "collection_quality": {"schema_version": 1, "sites": {"cas": quality}},
            },
            day,
            tmp_path,
        )
        report = flow.make_report(day, {}, runtime_output=output)
        return quality, flow.render_markdown(report, "en")

    initial, _ = observe(old, (old, None), (old, None))
    assert initial["cases"][0]["reasons"]["html_header_missing"] == "07/15/2026"
    waiting, report = observe(new, (old, None), (new, date))
    case = waiting["cases"][0]
    assert waiting["status"] == "partial" and waiting["unknown_count"] == 1
    assert case["awaiting_confirmation"] and not case["recovered"]
    assert case["targets"] == {"china": "markdown_differs", "overseas": "confirmed"}
    assert case["reasons"] == {
        "classification_date_not_public": date,
        "html_header_missing": "07/15/2026",
    }
    assert "Body differs" in report and "Awaiting confirmation" in report
    assert "Recovered: Missing web header date" not in report

    ready, report = observe(new, (new, None), (new, date))
    assert ready["status"] == "checked"
    assert ready["cases"][0]["targets"]["china"] == "publication_date_missing"
    assert ready["cases"][0]["recovered"] == ["html_header_missing"]
    assert ready["cases"][0]["reasons"] == {"classification_date_not_public": date}
    assert report.count("Recovered: Missing web header date") == 1

    repeated, report = observe(new, (new, None), (new, date))
    assert not repeated["cases"][0]["recovered"]
    assert repeated["cases"][0]["reasons"] == {"classification_date_not_public": date}
    assert "Recovered: Missing web header date" not in report


def test_quality_retries_selected_original_after_hub_read_failure(monkeypatch):
    url, sha, version, day = "https://example.test/read", "d" * 64, 41, "2026-12-28"
    markdown = "The verified original contains an intact readable body."
    article = {
        "url": url,
        "raw_sha256": sha,
        "content_version_id": version,
        "title": "Archived original",
        "discovery_sites": ["cas"],
    }
    state = {"articles": {url: article}}
    reading = {"url": url, "sha256": sha, "markdown": markdown, "primary": "AI"}
    batches = []

    def read_once_unavailable(_hub, ids, _cached):
        batches.append(ids)
        if len(batches) == 1:
            raise ConnectionError("temporary Hub read failure")
        return {version: reading}

    monkeypatch.setattr(collection_quality, "_read_quality_originals", read_once_unavailable)
    processed = {"database": {"new_version_ids": [str(version)], "duplicate_version_ids": []}}
    with pytest.raises(ConnectionError, match="temporary Hub read failure"):
        collection_quality_candidates(state, "cas", {}, processed, None)
    [pending] = state["collection_quality_pending"].values()
    assert pending["version_id"] == version and pending["raw_sha256"] == sha
    assert pending["awaiting_confirmation"] is True and not pending["reasons"]
    retry, truncated = collection_quality_candidates(state, "cas", {}, {}, None)
    [candidate] = retry
    assert candidate["identity"] == {"url": url, "sha256": sha, "version_id": version}
    assert batches == [[version], [version]]
    reply = {
        "quality_readback": [
            {
                "version_id": version,
                "status": "confirmed",
                "publication_date": None,
                "markdown_sha256": worker._hash(markdown.encode()),
            }
        ]
    }
    recovered = finish_collection_quality(
        state,
        "cas",
        day,
        retry,
        {"china": reply, "overseas": reply},
        truncated=truncated,
    )
    [row] = recovered["cases"]
    assert recovered["status"] == "checked" and recovered["checked_count"] == 1
    assert row["retry"] and row["targets"] == {"china": "confirmed", "overseas": "confirmed"}
    assert not row["recovered"] and not state["collection_quality_pending"]


@pytest.mark.parametrize(
    ("damaged", "reason"),
    [(False, "local_original_unavailable"), (True, "local_original_checksum_mismatch")],
)
def test_quality_retries_failed_original_verification_and_keeps_undated_open(
    tmp_path, damaged, reason
):
    url = "https://example.test/undated"
    markdown = "An original without a reliable publication date."
    raw = _html(f"<p>{markdown}</p>", url=url)
    hub = _database(tmp_path, "original-quality")
    opts = {"database_url": hub, "schema": _schema(hub)}
    content_hub.apply_content_hub_schema(**opts)
    source = content_hub.ingest_live_article(
        canonical_url=url,
        source_page_url=url,
        source_site="cas",
        title=TITLE,
        raw_bytes=raw,
        markdown=markdown,
        content_type="text/html",
        data_root=tmp_path,
        **opts,
    )
    version, sha = source["content_version_id"], source["raw_sha256"]
    identity = {"url": url, "sha256": sha, "version_id": version}
    root = tmp_path / "site"
    site_db = postgres_url_for_path(root / "db")
    with closing(Storage(site_db, data_root=root)) as storage:
        _write_original(storage, url, raw, source, "2026-12-28T12:00:00+00:00", markdown=markdown)
    path = root / f"{sha}.original"
    if damaged:
        path.write_bytes(b"wrong content")
    else:
        path.unlink()

    def read(events):
        return apply_date_projection(
            {
                "schema_version": 1,
                "target": "china",
                "events": events,
                "quality_versions": [identity],
            },
            storage_factory=lambda: Storage(site_db, data_root=root),
        )

    first = read(date_projection_page(0, **opts))
    assert first["pending_dates"][0]["reason"] == reason
    assert first["quality_readback"] == [
        {"version_id": version, "status": "original_pending", "reason": reason}
    ]
    item = {
        "identity": identity,
        "title": TITLE,
        "reading": {"primary": "AI", "markdown": markdown},
        "pending_body": False,
    }
    state = {}
    quality = finish_collection_quality(
        state, "cas", "2026-12-28", [item], {"china": first, "overseas": first}
    )
    assert quality["status"] == "partial" and quality["unknown_count"] == 1
    assert quality["cases"][0]["targets"] == {
        "china": "original_pending",
        "overseas": "original_pending",
    }
    assert state["collection_quality_pending"]
    path.write_bytes(raw)
    confirmed = read([])
    assert confirmed["date_revision"] == first["date_revision"]
    assert confirmed["quality_readback"][0]["status"] == "confirmed"
    assert confirmed["quality_readback"][0]["publication_date"] is None
    assert confirmed["pending_dates"][0]["reason"] == "original_publication_date_unconfirmed"
    followup = finish_collection_quality(
        state, "cas", "2026-12-29", [item], {"china": confirmed, "overseas": confirmed}
    )
    assert followup["checked_count"] == 1 and not state["collection_quality_pending"]
