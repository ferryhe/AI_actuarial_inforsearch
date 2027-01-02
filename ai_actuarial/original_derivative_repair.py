"""Preview and resume one reviewed Markdown repair for an archived original."""

import hashlib
import json
from pathlib import Path

from . import content_hub
from .report_materials import read_report_artifact
from .rights_hub import Hub, require_derivative


def _digest(value):
    return hashlib.sha256(content_hub._canonical_json(value).encode("utf-8")).hexdigest()


def _hub_binding(original):
    return {
        "markdown_text_variant_id": original["markdown_text_variant_id"],
        "hub_markdown_sha256": original["hub_markdown_sha256"],
        "result_sha256": original["annotation"]["result_sha256"],
        "bilingual_metadata": original["bilingual_metadata"],
    }


def repair_original_derivative(
    config, database, candidate_path, *, preview_path=None, receipt_path=None
):
    from .local_collection_runtime import (
        _atomic_json,
        _invoke_target_worker,
        _refresh_pending_target_item,
        _stream_target,
    )
    from .local_collection_target_worker import _DERIVATIVE_PENDING_PIPELINE, _derivative_metadata

    candidate = json.loads(candidate_path.read_text(encoding="utf-8-sig"))
    schema = content_hub.HUB_SCHEMA
    identity = {
        "url": candidate["url"],
        "raw_sha256": candidate["raw_sha256"],
        "content_version_id": candidate["version_id"],
    }
    markdown_path = candidate_path.parent / Path(candidate["candidate_markdown_file"])
    if preview_path is not None and (
        receipt_path is None
        or receipt_path.resolve()
        in {path.resolve() for path in (preview_path, candidate_path, markdown_path)}
    ):
        raise ValueError(
            "apply requires a receipt destination separate from the preview and candidate inputs"
        )
    ledger = Hub(database, schema)
    with ledger.transaction() as cursor:
        managed = require_derivative(cursor, schema, identity["content_version_id"], identity)
    config = {**config, "_rights_hub": ledger}

    def read_target(target):
        payload = {"target": target, "operation": "read_original_derivative", "identity": identity}
        if managed:
            revision = ledger.revision()
            for lang in ("zh", "en"):
                ledger.require(
                    [(identity["url"], identity["raw_sha256"])],
                    ["send_text"],
                    "local-editor",
                    lang,
                    anchor=revision,
                )
            payload["rights_revision"] = revision
        return _invoke_target_worker(config, target, payload)["snapshot"]

    markdown = markdown_path.read_text(encoding="utf-8")
    markdown_sha = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    if markdown_sha != candidate["candidate_markdown_sha256"]:
        raise ValueError("reviewed derivative Markdown changed")
    original = read_report_artifact(
        config["data_root"],
        identity["content_version_id"],
        identity["raw_sha256"],
        database_url=database,
        schema=schema,
    )
    if (
        not original
        or not original["blob_available"]
        or original["excluded_reason"]
        or any(original.get(key) != value for key, value in identity.items())
        or not original["annotation"]
    ):
        raise ValueError("exact archived original or its enrichment is unavailable")
    primary = original["annotation"]["source_primary_category"]
    desired = content_hub._normalize_live_enrichment_payload(
        **candidate["candidate_enrichment"],
        primary_category=primary,
        recipe=candidate["recipe"],
        run_id=candidate["run_id"],
    )
    content_hub._validate_enrichment_markdown(
        markdown,
        categories=desired["categories"],
        date_facts=desired["date_facts"],
        date_review_unresolved=desired["date_review_unresolved"],
    )
    if primary != "AI" or [item["key"] for item in desired["categories"]] != [
        item["key"] for item in original["annotation"]["categories"]
    ]:
        raise ValueError(
            "derivative repair must preserve the existing serving primary and category order"
        )
    result_sha = _digest(
        {
            key: desired[key]
            for key in (
                "categories",
                "date_facts",
                "date_review_status",
                "date_review_reason",
                "date_review_unresolved",
            )
        }
    )
    old_binding = {
        "markdown_text_variant_id": candidate["prior_markdown_text_variant_id"],
        "hub_markdown_sha256": candidate["prior_bound_markdown_sha256"],
        "result_sha256": candidate["prior_annotation_result_sha256"],
    }
    active = _hub_binding(original)
    already_selected = (
        original.get("requires_derivative_repair")
        and active["hub_markdown_sha256"] == markdown_sha
        and active["result_sha256"] == result_sha
        and active["bilingual_metadata"] == desired["bilingual_metadata"]
    )
    targets = [target for target in ("china", "overseas") if config["targets"].get(target)]
    if not targets or markdown_sha == original["markdown_sha256"] and not already_selected:
        raise ValueError("derivative repair requires a changed Markdown and configured target")
    result = {
        "schema_version": 1,
        "mode": "apply" if preview_path else "preview",
        "identity": identity,
        "candidate_sha256": _digest(candidate),
        "markdown_sha256": markdown_sha,
        "candidate_annotation_sha256": result_sha,
        "targets": {},
    }
    proposal = {
        "serving_metadata": {**desired["bilingual_metadata"], "hub_enrichment": {}},
    }
    if preview_path is None:
        if {key: active[key] for key in old_binding} != old_binding:
            raise ValueError("reviewed old binding does not match the current Hub annotation")
        result["hub_before"] = active
        result["hub_annotation_before"] = original["annotation"]
        result["hub_markdown_sha256_kind_before"] = original["hub_markdown_sha256_kind"]
        result["date_evidence_before"] = original.get("date_evidence")
        for target in targets:
            snapshot = read_target(target)
            if snapshot["markdown_sha256"] != original["markdown_sha256"]:
                raise ValueError(
                    f"{target} Markdown differs from the reviewed preceding Hub binding"
                )
            _derivative_metadata(snapshot, active["bilingual_metadata"], proposal)
            result["targets"][target] = snapshot
        return result

    preview = json.loads(preview_path.read_text(encoding="utf-8-sig"))
    if not (
        preview.get("schema_version") == 1
        and preview.get("mode") == "preview"
        and result["candidate_sha256"] == preview.get("candidate_sha256")
        and identity == preview.get("identity")
        and set(targets) == set(preview.get("targets") or ())
    ):
        raise ValueError("apply requires the matching preview and a separate receipt destination")
    before = preview["hub_before"]
    if not already_selected and active != before:
        raise ValueError("Hub Markdown or enrichment changed after derivative preview")
    last_receipt = (
        json.loads(receipt_path.read_text(encoding="utf-8-sig")) if receipt_path.is_file() else {}
    )
    completed = (
        last_receipt.get("targets", {})
        if (
            already_selected
            and last_receipt.get("candidate_sha256") == result["candidate_sha256"]
            and last_receipt.get("identity") == identity
        )
        else {}
    )
    for target in targets:
        _derivative_metadata(preview["targets"][target], before["bilingual_metadata"], proposal)
        snapshot = read_target(target)
        target_before = preview["targets"][target]
        old_file = target_before["file"]
        candidate_current = (
            already_selected
            and snapshot["markdown_sha256"] == markdown_sha
            and snapshot["annotation_result_sha256"] == result_sha
            and snapshot["file"]
            in (old_file, {**old_file, "pipeline_version": _DERIVATIVE_PENDING_PIPELINE})
        )
        if not candidate_current and (
            snapshot["fingerprint"] != target_before["fingerprint"] or snapshot["file"] != old_file
        ):
            raise ValueError(f"{target} original or Markdown changed after derivative preview")
        earlier = completed.get(target) or {}
        if (
            earlier.get("ready_status") == "succeeded"
            and earlier.get("snapshot") == snapshot
            and all(
                snapshot["ready_index_ids"].get(kb_id) == proof.get("index_version_id")
                and any(
                    slot["kb_id"] == kb_id
                    and slot["active_publication_id"] == proof.get("publication_id")
                    for slot in snapshot["ready_slots"]
                )
                for kb_id, proof in earlier["ready"].items()
            )
        ):
            result["targets"][target] = earlier
    if not already_selected:
        variant_id = content_hub.stage_original_derivative(
            identity["url"],
            identity["raw_sha256"],
            identity["content_version_id"],
            before,
            markdown,
            candidate["recipe"],
            database,
            schema=schema,
        )
        result["hub"] = {"status": "variant_staged", "markdown_text_variant_id": variant_id}
        _atomic_json(receipt_path, result)
        content_hub.save_live_enrichment(
            **candidate["candidate_enrichment"],
            content_version_id=identity["content_version_id"],
            markdown_text_variant_id=variant_id,
            markdown_sha256=markdown_sha,
            primary_category=primary,
            recipe=candidate["recipe"],
            run_id=candidate["run_id"],
            database_url=database,
            schema=schema,
            _derivative_before=before,
        )
    item, reason = _refresh_pending_target_item(identity, database, schema=schema)
    if (
        not item
        or item["markdown_sha256"] != markdown_sha
        or item["result_sha256"] != result_sha
        or not item.get("requires_derivative_repair")
    ):
        raise ValueError(reason or "Hub did not select the reviewed derivative and enrichment")
    result["hub"] = {
        "status": "already_current" if already_selected else "selected",
        "markdown_text_variant_id": item["markdown_text_variant_id"],
    }
    _atomic_json(receipt_path, result)
    for target in targets:
        if target in result["targets"]:
            continue
        try:
            result["targets"][target] = _stream_target(
                config,
                target,
                [item],
                False,
                original_derivative={
                    "target_before": preview["targets"][target],
                    "hub_bilingual_before": before["bilingual_metadata"],
                },
            )
        except (OSError, ValueError, RuntimeError) as exc:
            result["targets"][target] = {"status": "failed", "error": str(exc)}
        _atomic_json(receipt_path, result)
    return result
