"""Execute the pinned cross-project cases with synthetic observations and channel checks."""

import hashlib
import json
from datetime import datetime
from pathlib import Path

import pytest
from jsonschema.exceptions import ValidationError

from ai_actuarial import rights

ROOT = Path(__file__).parents[1] / "ai_actuarial" / "contracts" / "rights"
EXAMPLE = json.loads((ROOT / "rights_policy_v2.example.json").read_bytes())
CASES = json.loads((ROOT / "rights_policy_v2.cases.json").read_bytes())


def test_fixed_bytes_and_asserting_date_format(tmp_path):
    assert len(CASES["cases"]) == 52
    assert len(rights.ACTIONS) == 22
    assert len(set(rights.ACTIONS.values())) == 9
    for name, sha in rights.PINS.items():
        assert hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == sha
    rights.validate(EXAMPLE)
    for invalid in ("2027-02-29T12:45:00Z", "2027-01-01T12:00:00", "2027-01-01"):
        with pytest.raises(ValidationError):
            rights.validate({**EXAMPLE, "evidence": {**EXAMPLE["evidence"], "checked_at": invalid}})
    assert rights.policy(tmp_path) is None
    (tmp_path / "rights_policy_v2.json").write_bytes(
        (ROOT / "rights_policy_v2.json").read_bytes() + b" "
    )
    assert rights.policy(tmp_path) is None


def component(key, case, request):
    pdf = key == "pdf"
    evidence = {**EXAMPLE["evidence"]}
    if pdf:
        evidence.update(component="attachment", evidence_version="ev-pdf", source_version="pdf-2")
    evidence["finding"] = case.get("pdf_finding", "not_found") if pdf else case["current_finding"]
    state = case["required_check"]
    scope = {"scope_ref": "check-7", "required": ["body"], "locations": {"body": state}}
    if state != "complete":
        evidence["finding"] = "unchecked"
    if evidence["finding"] == "conflict":
        evidence["locators"] = ["original", "terms"]
    review = {
        **EXAMPLE["rights_review"][1],
        **request,
        "evidence_version": evidence["evidence_version"],
    }
    reviews = []
    controls = list(case["active_restrictions"])
    if "pdf_withdrawal" in controls:
        controls = ["withdrawal"] if pdf else []
    conditions = {}
    if case.get("historical_default"):
        reviews.append(
            {
                "review": {**review, "rule_version": "legacy", "decision": "pending"},
                "origin": "old_default",
            }
        )
    if evidence["finding"] == "found" or case.get("new_approval"):
        review.update(rule_version="direct", reviewer_ref="editor", basis_ref="license-1")
        if evidence["finding"] == "found":
            evidence["locators"] = ["footer"]
            review.update(decision="conditional", condition_ref="credit")
            if case["condition_met"]:
                conditions["credit"] = "credited-by-editor"
        reviews.append({"origin": "independent", "review": review})
    if case.get("review_override") or case.get("evidence_override"):
        review.update(case.get("review_override", {}))
        evidence.update(case.get("evidence_override", {}))
        reviews.append({"origin": "automatic", "review": review})
    if "conflicting_reviews" in controls:
        controls.remove("conflicting_reviews")
        for decision in ("allow", "pending"):
            reviews.append(
                {
                    "origin": "independent",
                    "review": {
                        **review,
                        "rule_version": "manual",
                        "basis_ref": "review",
                        "reviewer_ref": "editor",
                        "decision": decision,
                    },
                }
            )
    if case.get("late_event") == "newer_allow":
        reviews.append({"origin": "automatic", "review": review})
    for item in reviews:
        item["binding"] = rights.binding(evidence)
    return {
        "evidence": evidence,
        "scope": scope,
        "reviews": reviews,
        "controls": controls,
        "conditions": conditions,
        "current": case["version_current"],
    }


@pytest.mark.parametrize("case", CASES["cases"], ids=lambda case: case["id"])
def test_behavior(case):
    args = {**CASES["defaults"], **case["overrides"]}
    outcome = case["expected"]
    if args["first_request"]:
        assert not args["inputs"] and not args["prior_reviews"] and args["target_evidence"] is None
        assert rights.first_access(args["entry_in_scope"], []) == outcome
        return
    operations = (
        [f"{purpose}.{action}" for action, purpose in rights.ACTIONS.items()]
        if args.get("expand")
        else [args["operation"]]
    )
    for operation in operations:
        purpose, action = operation.split(".")
        request = {**rights.request(action, "local-editor", "zh"), "project": "demo"}
        assert request["purpose"] == purpose
        inputs = [component(key, args, request) for key in args["inputs"]]
        actual = [
            rights.binding(component(key, args, request)["evidence"])
            for key in args.get("actual_inputs", args["inputs"])
        ]
        checks = []
        sent = []

        def permitted():
            checks.append(True)
            return args["channel_permitted"]

        policy = rights.policy() if args["policy_loaded"] else None
        for _ in range(args.get("repetitions", 1)):
            result = rights.evaluate(
                inputs,
                actual,
                request,
                datetime.fromisoformat(args["action_at"]),
                policy,
                permitted,
                entry_allowed=args["entry_in_scope"],
            )
            if result["execute"]:
                sent.append(operation)
            for item, decision in zip(inputs, result["decisions"]):
                if decision and decision not in item["reviews"]:
                    item["reviews"].append(decision)
            assert result["result"] == outcome["result"]
            assert result["execute"] is outcome["execute"]
            if "deny" == outcome["result"]:
                assert not result["decisions"]
        assert len(checks) == args.get("repetitions", 1)
        assert len(sent) == (len(checks) if outcome["execute"] else 0)
        if args.get("repetitions"):
            assert len(inputs[0]["reviews"]) == 1


@pytest.mark.parametrize(
    "key",
    [
        "project",
        "purpose",
        "action",
        "audience",
        "target",
        "language",
        "reviewer_ref",
        "basis_ref",
        "rule_version",
        "source_id",
        "component",
        "source_version",
        "source_language",
        "evidence_version",
    ],
)
def test_does_not_trust_claimed_automatic_allow(key):
    request = {**rights.request("create_summary", "local-editor", "zh"), "project": "demo"}
    row = component("web", {**CASES["defaults"], "review_override": {"decision": "allow"}}, request)
    stored = row["reviews"][0]
    (stored["binding"] if key in stored["binding"] else stored["review"])[key] = "different"
    result = rights.evaluate(
        [row],
        [rights.binding(row["evidence"])],
        request,
        datetime.fromisoformat(CASES["defaults"]["action_at"]),
        rights.policy(),
        lambda: True,
    )
    assert not result["execute"] and not result["decisions"]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("active", ["deny", "allow"])
def test_expired_review_does_not_replace_an_active_decision(reverse, active):
    wanted = rights.request("title", "local", "zh")
    row = component("web", CASES["defaults"], wanted)
    binding = rights.binding(row["evidence"])
    review = {
        **EXAMPLE["rights_review"][0],
        **wanted,
        "rule_version": "independent-v1",
        "reviewer_ref": "editor",
        "basis_ref": "original-license",
    }
    row["reviews"] = [
        {
            "binding": binding,
            "origin": "independent",
            "review": {**review, "valid_until": "2027-01-01T15:15:00Z"},
        },
        {"binding": binding, "origin": "independent", "review": {**review, "decision": active}},
    ]
    if reverse:
        row["reviews"].reverse()
    verdict = rights.evaluate(
        [row],
        [binding],
        wanted,
        datetime.fromisoformat("2027-01-03T12:00:00Z"),
        rights.policy(),
        lambda: True,
    )
    assert verdict["result"] == active and verdict["execute"] == (active == "allow")
