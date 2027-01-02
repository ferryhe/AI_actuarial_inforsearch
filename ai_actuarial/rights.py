"""The fixed evidence contract and project-only rights-policy/2 decisions."""

import hashlib
import json
import re
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker, ValidationError

ROOT = Path(__file__).with_name("contracts") / "rights"
# ferryhe/AI-Actuarial-CaseStudy @ c061b9753a47737e18a392879a3464bae91f5636
PINS = {
    "rights_contract_v1.json": "bbdda43c258887e35e95cd729077659af9601260bed4fbfa1fd4199fa5b3cd32",
    "rights_policy_v2.json": "5136c1549820fcf4e649ba9238699132885fc107821a79785b33911508e4bac6",
    "rights_policy_v2.example.json": "68db6beb14138fba9e0a7f784125de5d2c60252603894fde1e26132c9c8d5a26",
    "rights_policy_v2.cases.json": "248c9d902f2b902e97643616ac04a0688658f2d487665cb6f7ba7e8cfc2e384a",
}
IDENTITY = ("source_id", "component", "source_language", "source_version", "evidence_version")
PROJECT = "AI_actuarial_inforsearch"
RULE = "rights-policy/2"
ENGINE = "project-policy-engine"
FORMATS = FormatChecker()


def _aware(value):
    if not isinstance(value, str):
        return True
    if not re.fullmatch(
        r"\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d+)?(?:[Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)", value
    ):
        return False
    return _instant(value).tzinfo is not None


def _instant(value):
    return datetime.fromisoformat(value.upper())


FORMATS.checks("date-time", raises=ValueError)(_aware)


def _verified(root, name):
    raw = (root / name).read_bytes()
    if hashlib.sha256(raw).hexdigest() != PINS[name]:
        raise ValueError(f"rights contract checksum mismatch: {name}")
    return json.loads(raw)


_SCHEMA = _verified(ROOT, "rights_contract_v1.json")
_VALIDATOR = Draft202012Validator(_SCHEMA, format_checker=FORMATS)
ACTIONS = {
    action: pair["properties"]["purpose"]["const"]
    for pair in _SCHEMA["$defs"]["review"]["oneOf"]
    for action in pair["properties"]["action"]["enum"]
}


def policy(root=ROOT):
    """Only the business side loads the exact policy. No schema annotations are consulted."""
    try:
        return _verified(root, "rights_policy_v2.json")
    except (OSError, ValueError):
        return None


@lru_cache(maxsize=2048)
def _validate_bytes(raw):
    _VALIDATOR.validate(json.loads(raw))


def validate(document):
    # Cache structural validation only. Mutable controls and operation times are always checked.
    _validate_bytes(json.dumps(document, sort_keys=True, ensure_ascii=False))


def binding(evidence):
    return {key: evidence[key] for key in IDENTITY}


def request(action, target, language, audience="internal"):
    return dict(
        project=PROJECT,
        purpose=ACTIONS[action],
        action=action,
        target=target,
        language=language,
        audience=audience,
    )


def first_access(entry_allowed, controls):
    return {"result": "site_scope_only", "execute": entry_allowed is True and not controls}


def _one(row, wanted, now, rule):
    ev, scope = row["evidence"], row["scope"]
    doc = {"contract_version": "1.0.0", "evidence": ev}
    validate(doc)
    recorded = _instant(ev["recorded_at"])
    checked = _instant(ev.get("checked_at", ev["recorded_at"]))
    complete = (
        scope.get("required")
        and scope.get("scope_ref") == ev.get("scope_ref")
        and all(scope["locations"].get(name) == "complete" for name in scope["required"])
    )
    if checked > recorded or recorded > now:
        return "reject_record", None, False
    if row["current"] is not True:
        return "pending", None, False
    active = []
    expired = False
    for item in row["reviews"]:
        review = item["review"]
        validate({**doc, "rights_review": [review]})
        if (
            item["binding"] != binding(ev)
            or review["evidence_version"] != ev["evidence_version"]
            or any(review[key] != val for key, val in wanted.items())
        ):
            return "reject_record", None, False
        if item["origin"] == "old_default" and review["decision"] == "pending":
            continue
        reviewed = _instant(review["reviewed_at"])
        if reviewed > now or (item["origin"] == "automatic" and reviewed < recorded):
            return "reject_record", None, False
        if review.get("valid_until") and now >= _instant(review["valid_until"]):
            expired = True
            continue
        if item["origin"] == "automatic":
            if not rule:
                continue
            if (
                ev["finding"] != "not_found"
                or not complete
                or review["decision"] != "allow"
                or any(
                    review.get(key) != rule[key]
                    for key in ("reviewer_ref", "basis_ref", "rule_version")
                )
            ):
                return "reject_record", None, False
        elif (
            item["origin"] != "independent"
            or review["reviewer_ref"] == ENGINE
            or review["rule_version"] == RULE
        ):
            return "reject_record", None, False
        active.append(item)
    if active:
        decisions = {item["review"]["decision"] for item in active}
        if "deny" in decisions:
            return "deny", None, False
        if len(decisions) > 1:
            return "pending", None, False
        result = active[0]["review"]["decision"]
        satisfied = result == "allow" or (
            result == "conditional"
            and all(row["conditions"].get(item["review"]["condition_ref"]) for item in active)
        )
        return result, active[0], satisfied
    if expired:
        return "pending", None, False
    if not complete:
        return "unchecked", None, False
    if ev["finding"] != "not_found" or not rule:
        return "pending", None, False
    if not any(
        pair["purpose"] == wanted["purpose"]
        and wanted["action"] in pair["actions"]
        and pair["decision"] == "allow"
        for pair in rule["not_found_actions"]
    ):
        return "pending", None, False
    review = {
        **wanted,
        "evidence_version": ev["evidence_version"],
        "reviewed_at": now.isoformat(),
        "rule_version": rule["rule_version"],
        "reviewer_ref": rule["reviewer_ref"],
        "basis_ref": rule["basis_ref"],
        "decision": "allow",
        "recheck_on": "source, terms, scope, policy, approval period or withdrawal changes",
    }
    validate({**doc, "rights_review": [review]})
    return "allow", {"origin": "automatic", "binding": binding(ev), "review": review}, True


def evaluate(inputs, actual, wanted, now, rule, channel_check, *, entry_allowed=True):
    """Return a task decision, without granting a channel, approval or publication."""
    channel = channel_check() is True and entry_allowed is True
    result = {"result": "reject_record", "execute": False, "decisions": []}
    try:
        if (
            not actual
            or now.tzinfo is None
            or [binding(row["evidence"]) for row in inputs] != actual
            or wanted["purpose"] != ACTIONS[wanted["action"]]
        ):
            return result
        controls = {control for row in inputs for control in row["controls"]}
        if controls:
            result["result"] = "pending" if controls <= {"manual_hold", "recheck"} else "deny"
            return result
        results = [
            _one(row, wanted, now, rule if row.get("automatic", True) is True else None)
            for row in inputs
        ]
    except (ValidationError, KeyError, TypeError, ValueError):
        return result
    statuses = {status for status, _, _ in results}
    for status in ("deny", "reject_record", "unchecked", "pending", "not_applicable"):
        if status in statuses:
            return {**result, "result": status}
    return {
        "result": "conditional" if "conditional" in statuses else "allow",
        "execute": channel and all(ok for _, _, ok in results),
        "decisions": [item for _, item, _ in results],
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Verify the four pinned rights files.")
    parser.add_argument("--verify", required=True, action="store_true")
    parser.parse_args()
    for filename in PINS:
        _verified(ROOT, filename)
    Draft202012Validator.check_schema(_SCHEMA)
    validate(_verified(ROOT, "rights_policy_v2.example.json"))
    print(json.dumps({"verified": list(PINS)}))
