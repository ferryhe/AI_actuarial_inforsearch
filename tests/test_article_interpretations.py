from __future__ import annotations

import asyncio
import inspect
import json
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_actuarial import article_interpretations as articles
from ai_actuarial.codex_environment import CODEX_ENVIRONMENT_KEYS
from ai_actuarial.postgres import PostgresConnection
from ai_actuarial.storage import Storage
from tests.postgres_helpers import postgres_url_for_path


def source_body(label="research"):
    return "\n\n".join(
        f"## {heading}\n\n"
        + (
            f"This {label} research examines insurance estimation. "
            "The method estimates risk using observed claims and a regression model. "
            "The experiment compares the estimated risk with observed outcomes. "
            "Limitations require the same population and consistent data definitions. "
        )
        for heading in ("Abstract", "Problem", "Method", "Case study", "Results", "Limitations")
    )


def response(messages):
    material = json.loads(messages[-1]["content"])
    evidence = material["evidence"]
    text = (
        "研究围绕保险风险估计中的资料和方法展开。原文把观察资料作为模型估计的基础，"
        "并将估计结果与观察结果进行比较。对于精算工作，理解这种方法需要先确认资料口径，"
        "再区分模型所作的假设与实际观察到的现象。样本所属群体和数据定义构成适用条件，"
        "不能因为存在估计结果，就把方法理解成对所有业务都有效的保证。"
        "阅读这类研究时，需要把问题、方法、结果以及局限放在一起判断。"
    )
    return json.dumps(
        {
            "title_zh": "保险风险估计：从资料到方法的边界",
            "short_reason": "",
            "authors": [entry["name"] for entry in material.get("author_metadata", [])],
            "sections": [
                {
                    "role": role,
                    "heading": "研究解读",
                    "paragraphs": [
                        {"text": text + text, "kind": "source", "evidence_ids": [evidence[i]["id"]]}
                    ],
                }
                for i, role in enumerate(articles.SECTION_ROLES)
            ],
        },
        ensure_ascii=False,
    )


class Generator:
    def __init__(self, *, output=None, error=None, on_call=None):
        self.calls = []
        self.output, self.error, self.on_call = output, error, on_call

    async def generate(self, messages, *, deadline):
        self.calls.append({"messages": messages, "timeout_seconds": deadline - time.monotonic()})
        if self.on_call:
            result = self.on_call()
            if inspect.isawaitable(result):
                await result
        if self.error:
            raise self.error
        return self.output if self.output is not None else response(messages)


class Resolver:
    def __init__(self, fail=False):
        self.fail, self.calls = fail, []

    def resolve(self, identity, *, timeout_seconds):
        self.calls.append((identity, timeout_seconds))
        if self.fail:
            raise ValueError("link unavailable")
        return {
            "link_identity": identity,
            "china_article_url": "https://aiactuary.cn/file-detail?file_id=1",
            "china_file_id": 1,
            "link_verified_at": "2026-10-31T00:00:00+00:00",
        }


def _codex_test_runtime(model="gpt-6-luna", reasoning_effort="high"):
    return articles.CodexArticleRuntime(
        backend="codex-cli", model=model, reasoning_effort=reasoning_effort
    )


@pytest.fixture
def storage(tmp_path):
    db = postgres_url_for_path(tmp_path / "article-test")
    value = Storage(db)
    for key in ("a", "b", "c", "d", "e", "f", "g"):
        value._conn.execute(
            "INSERT INTO canonical_sources VALUES (?,?,?,'active',NULL,'{}'::jsonb)",
            (key, key, key),
        )
        value._conn.execute(
            "INSERT INTO source_aliases VALUES (?,'hostname',?,'verified','{}'::jsonb)",
            (f"{key}.example", key),
        )
    yield value
    value.close()


def seed(
    storage,
    key,
    *,
    body=None,
    title="Research method insurance",
    date=None,
    deleted=None,
    path="fixture.pdf",
    status="ok",
    url=None,
):
    url = url or f"https://{key}.example/研究.pdf?q=中文&x=1"
    body = source_body(key) if body is None else body
    digest = articles._hash(body)
    storage._conn.execute(
        "INSERT INTO files(url,sha256,title,local_path,published_time,deleted_at) VALUES (?,?,?,?,?,?)",
        (url, digest, title, path, date, deleted),
    )
    storage._conn.execute(
        "INSERT INTO catalog_items(file_url,sha256,pipeline_version,status,markdown_content) VALUES (?,?,'fixture',?,?)",
        (url, digest, status, body),
    )
    return url


def service(storage, **kwargs):
    return articles.ArticleInterpretationService(
        storage,
        generator=kwargs.pop("generator", Generator()),
        resolver=kwargs.pop("resolver", Resolver()),
        **kwargs,
    )


def select_fixture_candidate(runner, key):
    ranked, audit = runner._rank_candidates([key])
    for decision, row in runner._eligible_candidates(ranked, {}, set()):
        decision.update(selected=True, reason="highest_actuarial_ai_value")
        return row, audit
    return None, audit


def applied_ai_body(label):
    return source_body(label) + (
        "\n\nThis machine learning study uses a random forest for claim severity prediction. "
        "The authors use cross-validation on out-of-sample claims and report RMSE and a "
        "confidence interval against the regression benchmark on the same holdout data."
    )


def test_daily_ranks_across_pages_and_uses_verified_date_to_break_value_ties(storage):
    today = datetime(2026, 12, 17, tzinfo=timezone.utc)
    winner = seed(
        storage,
        "a",
        url="https://a.example/z.pdf",
        date="2026-11",
        body=applied_ai_body("recent"),
    )
    for name, date in (
        ("historical", "2026-03-01"),
        ("future", "2027-01-01"),
        ("future-month", "2027-01"),
        ("invalid-month", "2026-13"),
        ("malformed", "2026-12-99"),
    ):
        seed(
            storage,
            "a",
            url=f"https://a.example/a-{name}.pdf",
            date=date,
            body=applied_ai_body(name),
        )
    for i in range(16):
        seed(storage, "a", url=f"https://a.example/b-{i}.pdf", body=source_body(f"generic-{i}"))
    storage._conn.execute("UPDATE catalog_items SET category='AI', summary='Insurance research'")
    receipt = service(storage, now=lambda: today).run(round_key="rank-over-pages")
    first = receipt["slots"][0]
    assert first["selection"]["file_url"] == winner
    assert first["selection"]["reason"] == "highest_actuarial_ai_value"
    assert first["selection"]["score_components"]["actuarial_application"] > 0
    assert first["selection"]["score_components"]["measured_results"] > 0
    assert len(first["decisions"]) == 22
    assert [d["file_url"] for d in first["decisions"] if d["selected"]] == [winner]
    assert receipt["outer_attempts"] == 1


@pytest.mark.parametrize(
    ("calendar_zone", "expected_day"),
    [(None, "2026-12-17"), ("America/New_York", "2026-12-16")],
)
def test_daily_rank_uses_publication_calendar_without_changing_round_key(
    storage,
    calendar_zone,
    expected_day,
):
    for day in ("2026-12-16", "2026-12-17"):
        seed(
            storage,
            "a",
            url=f"https://a.example/{day}.pdf",
            date=day,
            body=applied_ai_body(day),
        )
    current_time = datetime(2026, 12, 16, 22, tzinfo=timezone.utc)
    receipt = service(storage, now=lambda: current_time, config={"timezone": calendar_zone}).run()
    assert receipt["round_key"] == "2026-12-17" and receipt["timezone"] == "Asia/Shanghai"
    assert receipt["slots"][0]["selection"]["published_time"] == expected_day


@pytest.mark.parametrize(
    "scenario",
    [
        "primary",
        "legacy",
        "fallback",
        "empty",
        "consumed",
        "running",
        "running_reassigned",
        "duplicate_ready",
    ],
)
def test_daily_releases_only_unconsumed_ineligible_draft(storage, monkeypatch, scenario):
    old_key = "a" if scenario in {"primary", "legacy"} else "d"
    original = applied_ai_body("stale queued draft")
    old_url = seed(storage, old_key, body=original)
    replacement = None
    if scenario != "empty":
        replacement_key = "a" if scenario in {"primary", "legacy"} else "e"
        replacement = seed(
            storage,
            replacement_key,
            url=f"https://{replacement_key}.example/remaining.pdf",
        )
    seed(storage, "b")
    seed(storage, "c")
    stopped = [False]
    runner = service(storage, stop_check=lambda: stopped[0])
    prepare = runner._prepare

    def stop_after_prepare(row, key, reason):
        draft = prepare(row, key, reason)
        if row["url"] == old_url:
            stopped[0] = True
        return draft

    if scenario.startswith("running"):
        save = runner._save

        def crash_after_running(draft):
            save(draft)
            if draft["file_url"] == old_url and draft["status"] == "running":
                raise KeyboardInterrupt

        monkeypatch.setattr(runner, "_save", crash_after_running)
        with pytest.raises(KeyboardInterrupt):
            runner.run(round_key="queued-stale")
        stopped_receipt = storage._conn.execute(
            "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key='queued-stale'"
        ).fetchone()[0]
    else:
        monkeypatch.setattr(runner, "_prepare", stop_after_prepare)
        stopped_receipt = runner.run(round_key="queued-stale")
        assert stopped_receipt["status"] == "stopped"
    before = stopped_receipt["slots"][0]
    if scenario == "legacy":
        stopped_receipt.pop("fallback_sources")
        before.pop("selection")
        runner._receipt(stopped_receipt)
    draft_id = before["interpretation_id"]
    draft = runner._get(draft_id)
    if scenario.startswith("running"):
        assert draft["status"] == "running" and len(draft["attempts"]) == 1
        assert not draft["attempts"][0]["calls"]
    else:
        assert draft["status"] == "queued" and not draft["attempts"]
    if scenario == "consumed":
        attempt = runner._start_generation_attempt(draft)
        attempt.update(calls=[{"status": "failed"}], provider_seconds=1, outer_attempts=1)
        articles._record_outer_attempt(stopped_receipt, draft)
        runner._save(draft)
        runner._receipt(stopped_receipt)
    manual_draft = None
    if scenario == "running_reassigned":
        storage._conn.execute(
            "UPDATE source_aliases SET source_key='f' WHERE alias_norm='d.example'"
        )
    elif scenario == "duplicate_ready":
        duplicate = seed(storage, "f", body=original)
        manual = service(storage).run(file_url=duplicate)
        manual_draft = runner._get(manual["slots"][0]["interpretation_id"])
        assert manual_draft["status"] == "ready"
    else:
        storage._conn.execute("UPDATE files SET deleted_at='2026-12-17' WHERE url=?", (old_url,))

    generator = Generator()
    resumed = service(storage, generator=generator)
    final = resumed.run(round_key="next-day")
    slot = final["slots"][0]
    assert final["status"] == "complete" and final["round_key"] == "queued-stale"
    assert (
        storage._conn.execute(
            "SELECT last_source_key FROM article_interpretation_state"
        ).fetchone()[0]
        == "c"
    )
    saved = resumed._get(draft_id)
    if scenario == "consumed":
        assert slot["source_key"] == "d" and slot["interpretation_id"] == draft_id
        assert "invalidated_selections" not in slot
        budget = resumed._content_budget(draft["content_key"])
        assert budget["calls"] == 1 and budget["provider_seconds"] == 1
        assert final["outer_attempts"] == 3 and not generator.calls
    else:
        assert slot["invalidated_selections"][0]["interpretation_id"] == draft_id
        assert saved["status"] == "skipped" and saved["attempts"] == draft["attempts"]
        if manual_draft:
            assert saved["error"] == "content_version_already_interpreted"
            assert resumed._get(manual_draft["interpretation_id"]) == manual_draft
            assert resumed._content_budget(draft["content_key"])["calls"] == 1
        else:
            assert saved["error"] == "source_version_no_longer_current"
        if scenario == "empty":
            assert slot["source_key"] == "a" and slot["status"] == "skipped"
            assert {
                "interpretation_id",
                "source",
                "prompt_version",
                "input_fingerprint",
                "generation_options",
                "provider_calls_before",
                "outer_attempts_before",
            }.isdisjoint(slot)
            assert not generator.calls
        else:
            assert slot["status"] == "ready" and slot["selection"]["file_url"] == replacement
            assert slot["interpretation_id"] != draft_id
            assert slot["input_fingerprint"] != before["input_fingerprint"]
            assert len(generator.calls) == (3 if scenario in {"primary", "legacy"} else 1)
    assert resumed.run(round_key="queued-stale") == final


def test_expired_preparation_pin_cannot_retry_same_content_at_another_url(storage, monkeypatch):
    original = applied_ai_body("expired selection")
    pinned_url = seed(storage, "d", body=original)
    duplicate = seed(storage, "f", body=original)
    replacement = seed(storage, "e")
    last_replacement = seed(storage, "g")
    seed(storage, "b")
    tick = [datetime(2026, 12, 17, 15, tzinfo=timezone.utc)]
    runner = service(storage, now=lambda: tick[0])
    prepare = runner._prepare

    def crash_after_pin(row, key, reason):
        if row["url"] == pinned_url:
            raise KeyboardInterrupt
        return prepare(row, key, reason)

    monkeypatch.setattr(runner, "_prepare", crash_after_pin)
    with pytest.raises(KeyboardInterrupt):
        runner.run(round_key="expired-pin")
    tick[0] += timedelta(minutes=5)
    stop = [False]
    generator = Generator(on_call=lambda: stop.__setitem__(0, True))
    paused = service(storage, generator=generator, now=lambda: tick[0], stop_check=lambda: stop[0])
    receipt = paused.run(round_key="later")
    first = receipt["slots"][0]
    assert receipt["status"] == "stopped"
    assert first["selection"]["file_url"] == replacement
    invalidated = first["invalidated_selections"][0]
    assert invalidated["file_url"] == pinned_url
    assert invalidated["reason"] == "content_selection_deadline_exhausted"
    assert tick[0] - datetime.fromisoformat(invalidated["selected_at"]) == timedelta(minutes=5)

    generator = Generator()
    completed = service(storage, generator=generator, now=lambda: tick[0]).run(round_key="later")
    assert completed["status"] == "complete" and completed["round_key"] == "expired-pin"
    assert completed["slots"][2]["selection"]["file_url"] == last_replacement
    assert len(generator.calls) == 1 and completed["outer_attempts"] == 3
    assert (
        storage._conn.execute(
            "SELECT count(*) FROM article_interpretations WHERE file_url IN (?,?)",
            (pinned_url, duplicate),
        ).fetchone()[0]
        == 0
    )


def test_daily_fills_two_holes_by_value_and_preserves_scheduled_cursor(storage):
    primary_body = applied_ai_body("primary")
    seed(storage, "a", body=primary_body)
    seed(storage, "c", title="Webinar registration")
    seed(storage, "d")
    seed(storage, "e", body=primary_body)
    f = seed(storage, "f", url="https://f.example/000.pdf", body=applied_ai_body("first alternate"))
    seed(storage, "f", url="https://f.example/another.pdf", body=applied_ai_body("same source"))
    g = seed(storage, "g", body=applied_ai_body("second alternate"))
    generator = Generator()
    runner = service(storage, generator=generator)
    result = runner.run(round_key="holes")
    first, second, third = result["slots"]
    assert result["status"] == "complete" and result["outer_attempts"] == 3
    assert [slot["source_key"] for slot in result["slots"]] == list("afg")
    assert [slot["scheduled_source_key"] for slot in (second, third)] == list("bc")
    assert second["scheduled_source_reason"] == "no_qualified_candidate"
    assert third["scheduled_source_decisions"][0]["reason"] == "notice_directory_or_promotion"
    assert {second["selection"]["file_url"], third["selection"]["file_url"]} == {f, g}
    assert second["selection"]["reason"] == "highest_actuarial_ai_value_fallback"
    assert first["selection"]["content_key"] != second["selection"]["content_key"]
    assert (
        storage._conn.execute(
            "SELECT last_source_key FROM article_interpretation_state"
        ).fetchone()[0]
        == "c"
    )
    assert runner.run(round_key="holes") == result
    assert len(generator.calls) == 3
    following = runner.run(round_key="following")
    assert following["slots"][0]["source_key"] == "d"


def test_daily_resumes_pinned_fallback_without_reopening_completed_round(storage, monkeypatch):
    seed(storage, "a")
    generator = Generator()
    runner = service(storage, generator=generator)
    completed = runner.run(round_key="completed")
    seed(storage, "d")
    replacement = seed(
        storage, "a", url="https://a.example/replacement.pdf", body=source_body("replacement")
    )
    prepare = runner._prepare

    def crash(row, key, reason):
        if reason.endswith("_fallback"):
            raise KeyboardInterrupt
        return prepare(row, key, reason)

    monkeypatch.setattr(runner, "_prepare", crash)
    with pytest.raises(KeyboardInterrupt):
        runner.run(round_key="pinned")
    saved = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key='pinned'"
    ).fetchone()[0]
    assert saved["slots"][1]["selection"]["file_url"] == replacement
    assert saved["slots"][1]["scheduled_source_key"] == "e"
    seed(storage, "b", body=applied_ai_body("new stronger alternative"))
    assert runner.run(round_key="completed") == completed

    stopped = [False]
    resumed_generator = Generator(on_call=lambda: stopped.__setitem__(0, True))
    resumed_runner = service(storage, generator=resumed_generator, stop_check=lambda: stopped[0])
    stopped_receipt = resumed_runner.run(round_key="next-key")
    assert stopped_receipt["status"] == "stopped" and len(resumed_generator.calls) == 1
    assert stopped_receipt["slots"][1]["selection"] == saved["slots"][1]["selection"]
    assert stopped_receipt["slots"][1]["status"] == "ready"
    assert (
        storage._conn.execute(
            "SELECT last_source_key FROM article_interpretation_state"
        ).fetchone()[0]
        == "f"
    )
    stopped[0] = False
    final = service(storage).run(round_key="next-key")
    assert final["round_key"] == "pinned" and final["status"] == "complete"
    assert final["slots"][2]["source_key"] == "b"
    assert final["outer_attempts"] == 3


@pytest.mark.parametrize(
    "change", ["deleted", "changed_version", "reassigned", "fallback", "retired"]
)
def test_daily_recovers_unconsumed_pin_when_current_source_changes(storage, monkeypatch, change):
    key = "d" if change == "fallback" else "a"
    old = seed(
        storage,
        key,
        body=applied_ai_body("stale pin"),
        url="https://moved.example/pin.pdf" if change == "reassigned" else None,
    )
    survivor_key = "e" if change in {"fallback", "retired"} else "a"
    survivor = seed(
        storage,
        survivor_key,
        url=f"https://{survivor_key}.example/remaining.pdf",
        body=source_body("underwriting survivor"),
    )
    if change == "reassigned":
        storage._conn.execute(
            "INSERT INTO source_aliases VALUES ('moved.example','hostname','a','verified','{}'::jsonb)"
        )
    seed(storage, "b")
    seed(storage, "c")
    runner = service(storage)
    prepare = runner._prepare

    def crash(row, key, reason):
        if row["url"] == old:
            raise KeyboardInterrupt
        return prepare(row, key, reason)

    monkeypatch.setattr(runner, "_prepare", crash)
    with pytest.raises(KeyboardInterrupt):
        runner.run(round_key="invalidated-pin")
    saved = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key='invalidated-pin'"
    ).fetchone()[0]
    assert saved["slots"][0]["selection"]["file_url"] == old
    assert "interpretation_id" not in saved["slots"][0]
    if change == "changed_version":
        body = source_body("replacement version")
        digest = articles._hash(body)
        storage._conn.execute("UPDATE files SET sha256=? WHERE url=?", (digest, old))
        storage._conn.execute(
            "UPDATE catalog_items SET sha256=?,markdown_content=? WHERE file_url=?",
            (digest, body, old),
        )
    elif change == "reassigned":
        storage._conn.execute(
            "UPDATE source_aliases SET source_key='d' WHERE alias_norm='moved.example'"
        )
    elif change == "retired":
        storage._conn.execute("UPDATE canonical_sources SET status='retired' WHERE source_key='a'")
    else:
        storage._conn.execute("UPDATE files SET deleted_at='2026-12-17' WHERE url=?", (old,))

    generator = Generator()
    restarted = service(storage, generator=generator)
    result = restarted.run(round_key="following")
    slot = result["slots"][0]
    assert result["round_key"] == "invalidated-pin" and result["status"] == "complete"
    assert slot["selection"]["file_url"] == survivor and slot["status"] == "ready"
    assert slot["invalidated_selections"][0]["file_url"] == old
    assert slot["invalidated_selections"][0]["reason"] == "source_version_no_longer_current"
    assert slot["invalidated_selections"][0]["selected"] is False
    if change in {"fallback", "retired"}:
        assert slot["scheduled_source_key"] == "a"
    assert len(generator.calls) == (1 if change == "fallback" else 3)
    assert (
        storage._conn.execute(
            "SELECT last_source_key FROM article_interpretation_state"
        ).fetchone()[0]
        == "c"
    )
    assert restarted.run(round_key="invalidated-pin") == result


def test_daily_favors_ai_applied_to_underwriting_over_catalog_category(storage):
    seed(
        storage,
        "a",
        url="https://a.example/a.pdf",
        body=source_body("ordinary")
        + (
            "\n\nThe underwriting study uses regression on historical policy observations. "
            "The comparison includes a holdout cohort and reports RMSE and the confidence "
            "interval for risk estimates on the historical observations."
        ),
    )
    expected = seed(
        storage,
        "a",
        url="https://a.example/z.pdf",
        body=source_body("applied")
        + (
            "\n\nFor this underwriting application, AI assigns cases to a risk tier using "
            "case records and sends uncertain applications to a reviewer. The approach is "
            "evaluated in an insurer's existing underwriting workflow."
        ),
    )
    storage._conn.execute("UPDATE catalog_items SET category='AI'")
    result = service(storage).run(round_key="explicit-ai")
    assert result["slots"][0]["selection"]["file_url"] == expected
    assert result["slots"][0]["selection"]["score_components"]["applied_ai"] > 0


def oversized_ai_evidence():
    return "\n\n".join(
        "Results. " + applied_ai_body("bad").split("\n\n")[-1] + " Unusable extraction." * 205
        for _ in range(6)
    )


@pytest.mark.parametrize("rejection", ["ready", "exhausted", "evidence"])
def test_daily_rechecks_a_preparation_pin_and_tries_next_fallback(storage, monkeypatch, rejection):
    seed(storage, "b")
    seed(storage, "c")
    pinned_url = seed(
        storage,
        "d",
        body=oversized_ai_evidence() if rejection == "evidence" else applied_ai_body("preferred"),
    )
    alternate = seed(storage, "e")
    runner = service(storage)
    prepare = runner._prepare

    def crash_before_preparation(row, key, reason):
        if row["url"] == pinned_url:
            raise KeyboardInterrupt
        return prepare(row, key, reason)

    monkeypatch.setattr(runner, "_prepare", crash_before_preparation)
    with pytest.raises(KeyboardInterrupt):
        runner.run(round_key="recheck-preparation")
    stopped = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key='recheck-preparation'"
    ).fetchone()[0]
    assert stopped["slots"][0]["selection"]["file_url"] == pinned_url
    assert "interpretation_id" not in stopped["slots"][0]
    prior_draft = None
    if rejection != "evidence":
        manual_generator = Generator(output="invalid-json" if rejection == "exhausted" else None)
        manual = service(storage, generator=manual_generator).run(file_url=pinned_url)
        prior_draft = runner._get(manual["slots"][0]["interpretation_id"])
        assert len(manual_generator.calls) == (1 if rejection == "ready" else 2)

    generator = Generator()
    resolver = Resolver()
    resumed = service(storage, generator=generator, resolver=resolver)
    finished = resumed.run(round_key="following")
    slot = finished["slots"][0]
    assert finished["round_key"] == "recheck-preparation" and finished["status"] == "complete"
    assert slot["selection"]["file_url"] == alternate and slot["scheduled_source_key"] == "a"
    assert slot["invalidated_selections"][0]["file_url"] == pinned_url
    assert (
        slot["invalidated_selections"][0]["reason"]
        == {
            "ready": "content_version_already_interpreted",
            "exhausted": "content_provider_calls_exhausted",
            "evidence": "insufficient_evidence_within_model_budget",
        }[rejection]
    )
    assert len(generator.calls) == len(resolver.calls) == 1
    if prior_draft:
        assert resumed._get(prior_draft["interpretation_id"]) == prior_draft
    assert (
        storage._conn.execute(
            "SELECT last_source_key FROM article_interpretation_state"
        ).fetchone()[0]
        == "c"
    )
    assert resumed.run(round_key="recheck-preparation") == finished


def test_daily_tries_next_ranked_candidate_when_evidence_cannot_fit(storage):
    too_long = oversized_ai_evidence()
    bad = seed(storage, "a", url="https://a.example/0.pdf", body=too_long)
    good = seed(storage, "a", url="https://a.example/1.pdf")
    result = service(storage).run(round_key="usable-evidence")
    slot = result["slots"][0]
    assert slot["selection"]["file_url"] == good and slot["status"] == "ready"
    assert next(d["reason"] for d in slot["decisions"] if d["file_url"] == bad) == (
        "insufficient_evidence_within_model_budget"
    )


def test_daily_requires_own_research_before_bibliography(storage):
    bibliography = "\n\n## References\n\n" + "\n\n".join(
        f"{index}. Author, A., Coauthor, B., and Contributor, C. "
        + (
            "Regression Methods and Results for Machine Learning in Insurance Underwriting. "
            if index == 1
            else "Selected Topics in Insurance Practice. "
        )
        + "Journal of Insurance, vol. 18, no. 3, pp. 231–255. University Press. "
        "International Insurance Research Series, 2025."
        for index in range(1, 7)
    )
    seed(storage, "a", title="Reading List", body="# Reading List" + bibliography)
    overview = "\n\n".join(
        "This research overview introduces topics for readers interested in insurance. Its scope "
        "includes introductory material and a collection of documents for background reading. "
        "The intended audience includes students and industry participants."
        for _ in range(6)
    )
    seed(storage, "b", title="Research overview", body=overview + bibliography)
    fallback_list = seed(
        storage, "d", title="Further Reading", body="# Further Reading" + bibliography
    )
    body = source_body("original") + bibliography
    research = seed(storage, "e", body=body)

    runner = service(storage)
    receipt = runner.run(round_key="research-before-references")
    first, second, third = receipt["slots"]
    assert first["source_key"] == "e" and first["selection"]["file_url"] == research
    assert first["selection"]["score"] == 2 and receipt["outer_attempts"] == 1
    reason = "insufficient_research_method_or_case_evidence"
    assert first["scheduled_source_decisions"][0]["reason"] == reason
    assert second["status"] == third["status"] == "skipped"
    assert second["decisions"][0]["reason"] == reason
    assert runner._get(first["interpretation_id"])["markdown_sha256"] == articles._hash(body)
    assert (
        storage._conn.execute(
            "SELECT count(*) FROM article_interpretations WHERE file_url=?", (fallback_list,)
        ).fetchone()[0]
        == 0
    )


def test_daily_score_uses_research_body_without_promotional_claims(storage):
    published = "2026-12-16"
    ordinary = source_body("renewal regression") + (
        "\n\nRegistration is now open. In the next webinar, the instructors will demonstrate "
        "a machine learning case study in insurance underwriting and pricing with a random forest, "
        "including cross-validation, comparison against a regression benchmark, reporting RMSE "
        "and a confidence interval."
    )
    promoted = seed(
        storage,
        "a",
        url="https://a.example/a-renewal.pdf",
        body=ordinary,
        date=published,
    )
    genuine = seed(
        storage,
        "a",
        url="https://a.example/z-claims.pdf",
        date=published,
        body=source_body("claims triage")
        + (
            "\n\nThe case study uses AI for claims triage. The experiment compares classifications "
            "against the observed claim outcomes and evaluates calibration across a holdout cohort."
        ),
    )

    receipt = service(storage).run(round_key="promotional-score")
    slot = receipt["slots"][0]
    assert slot["status"] == "ready" and slot["selection"]["file_url"] == genuine
    assert slot["selection"]["score"] == 14
    comparison = next(
        decision for decision in slot["decisions"] if decision["file_url"] == promoted
    )
    assert comparison["score_components"] == {
        "catalog_ai_topic": 0,
        "body_ai_topic": 0,
        "actuarial_application": 0,
        "research_method": 2,
        "measured_results": 0,
        "applied_ai": 0,
    }
    assert comparison["score"] == 2
    original_hash = articles._hash(ordinary)
    assert comparison["content_key"] == articles._hash(original_hash + original_hash)


def test_daily_rejects_registration_agenda_with_any_title_and_keeps_completed_research(storage):
    booking = "Registration is now open. [Register here](https://example.com/register) to reserve your seat."
    outline = "\n\n".join(
        f"## {heading}\n\n"
        "The masterclass will cover research methods for insurance pricing. The instructor will "
        "demonstrate a machine learning case study and discuss future results using RMSE and "
        "cross-validation, including limitations of the planned examples and regression comparisons."
        for heading in (
            "About",
            "Learning objectives",
            "Morning session",
            "Afternoon session",
            "Audience",
            "Booking",
        )
    )
    notices = [
        seed(
            storage,
            "a",
            url=f"https://a.example/0-outline-{i}.pdf",
            title=title,
            body=f"{outline}\n\n{booking}",
        )
        for i, title in enumerate(
            (
                "Masterclass: Machine Learning for Insurance Pricing",
                "Machine Learning for Insurance Pricing",
            )
        )
    ]
    paper = seed(
        storage,
        "a",
        url="https://a.example/completed-study.pdf",
        title="Machine Learning for Insurance Pricing",
        body=applied_ai_body("completed insurance pricing research").replace(
            "Limitations require", "This model will inform future pricing. Limitations require"
        )
        + "\n\n"
        + booking,
    )
    receipt = service(storage).run(round_key="registration-body")
    slot = receipt["slots"][0]
    assert slot["status"] == "ready" and slot["selection"]["file_url"] == paper
    assert receipt["outer_attempts"] == 1
    assert {
        decision["file_url"]: decision["reason"]
        for decision in slot["decisions"]
        if decision["file_url"] in notices
    } == dict.fromkeys(notices, "notice_directory_or_promotion")


def test_daily_accepts_italian_case_study_from_webinar_and_rejects_promotion(storage):
    italian = "\n\n".join(
        f"## {heading}\n\n"
        "Questo lavoro presenta un modello di apprendimento automatico per la tariffazione. "
        "La simulazione di regressione considera le polizze osservate e confronta le stime "
        "con l'intervallo di confidenza calcolato su un campione indipendente."
        for heading in (
            "Sommario",
            "Problema",
            "Metodi",
            "Applicazione",
            "Risultati",
            "Conclusioni",
        )
    )
    # No English method/results cues in the original evidence.
    notices = [
        seed(
            storage,
            "a",
            url=f"https://a.example/0-{i}.pdf",
            body=applied_ai_body(title),
            title=title,
        )
        for i, title in enumerate(
            (
                "Join our webinar",
                "Free webinar: machine learning for underwriting",
                "Upcoming webinar: AI methods and results",
            )
        )
    ]
    registration = "Registration is open. Please reserve a place."
    agenda = "\n\n".join(
        f"## {heading}\n\n"
        "We will discuss machine learning for insurance underwriting and cover regression "
        "methods and sample results. We will introduce a case study including RMSE and validation."
        for heading in ("Overview", "Research", "Method", "Case Study", "Results", "Summary")
    )
    for i, body in enumerate(
        [registration + "\n\n" + agenda, agenda.replace("We will", f"{registration} We will", 1)]
    ):
        notices.append(
            seed(
                storage,
                "a",
                url=f"https://a.example/0-agenda-{i}.pdf",
                body=body,
                title="Webinar: Machine learning for insurance underwriting",
            )
        )
    prospective = "\n\n".join(
        f"## {heading}\n\n"
        "We will review methods for applying machine learning in insurance underwriting, "
        "demonstrate a future case study and walk through risk prediction results with RMSE. "
        "The webinar will describe methods and expected limitations."
        for heading in ("Overview", "Abstract", "Method", "Application", "Results", "Summary")
    )
    for i, title in enumerate(
        ("Webinar: Applying ML to Insurance Underwriting", "Webinar case study preview")
    ):
        notices.append(
            seed(
                storage,
                "a",
                url=f"https://a.example/0-prospective-{i}.pdf",
                body="Register here.\n\n" + prospective,
                title=title,
            )
        )
    ordinary = seed(storage, "b", body=applied_ai_body("ordinary paper") + "\n\n" + agenda)
    research = seed(
        storage,
        "a",
        body=italian + "\n\nRegistration is open for the separate workshop.",
        url="https://a.example/study.pdf",
        title="Webinar case study on Italian insurance pricing",
    )
    result = service(storage).run(round_key="italian")
    slot = result["slots"][0]
    assert slot["selection"]["file_url"] == research and slot["status"] == "ready"
    assert result["slots"][1]["selection"]["file_url"] == ordinary
    assert slot["selection"]["score_components"]["body_ai_topic"] == 4
    assert {
        d["file_url"]: d["reason"] for d in slot["decisions"] if d["file_url"] in notices
    } == dict.fromkeys(notices, "notice_directory_or_promotion")


def test_fair_three_source_rotation_and_old_success_dedupe(storage):
    for key in "abcdefg":
        seed(storage, key)
    generator = Generator()
    runner = service(storage, generator=generator)
    receipts = [runner.run(round_key=f"day-{i}") for i in range(3)]
    assert [[s["source_key"] for s in r["slots"]] for r in receipts] == [
        list("abc"),
        list("def"),
        list("gab"),
    ]
    assert all(r["status"] == "complete" for r in receipts)
    assert len(generator.calls) == 7
    assert (
        receipts[2]["slots"][1]["decisions"][0]["reason"] == "content_version_already_interpreted"
    )
    assert runner.run(round_key="day-0") == receipts[0]
    assert len(articles.read_interpretations(storage.database)) == 7


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"title": "Webinar registration"}, "notice_directory_or_promotion"),
        ({"body": ""}, "full_text_missing_or_size_limit"),
        ({"body": "extraction failed\n" + source_body()}, "extraction_failed"),
        ({"path": ""}, "not_current_visible"),
        ({"deleted": "yesterday"}, "not_current_visible"),
        ({"status": "failed"}, "not_current_visible"),
    ],
)
def test_rejected_material_decision_persisted_and_cursor_advances(storage, changes, reason):
    seed(storage, "a", **changes)
    receipt = service(storage).run(round_key="reject")
    assert receipt["slots"][0]["status"] == "skipped"
    assert receipt["slots"][0]["decisions"][0]["reason"] == reason
    assert (
        storage._conn.execute(
            "SELECT last_source_key FROM article_interpretation_state"
        ).fetchone()[0]
        == "c"
    )


def test_cross_source_content_dedup_and_unknown_historical_dates(storage):
    body = source_body()
    seed(storage, "a", body=body, date="1998")
    seed(storage, "b", body=body)
    generator = Generator()
    receipt = service(storage, generator=generator).run(round_key="dedup")
    assert len(generator.calls) == 1
    assert receipt["slots"][1]["status"] == "skipped"
    saved = articles.read_interpretations(storage.database)[0]
    assert saved["coverage"]["published_time"] == "1998"


def test_link_failure_retry_reuses_body_and_read_marks_changed_version(storage):
    url = seed(storage, "a")
    generator, resolver = Generator(), Resolver(fail=True)
    runner = service(storage, generator=generator, resolver=resolver)
    receipt = runner.run(round_key="link")
    identity = receipt["slots"][0]["interpretation_id"]
    draft = runner._get(identity)
    assert draft["status"] == "failed" and draft["error"] == "link_unavailable"
    assert draft["body_markdown_zh"]
    draft["references"] = {"authors": ["Verified Author"]}
    runner._save(draft)
    cursor = storage._conn.execute(
        "SELECT last_source_key FROM article_interpretation_state"
    ).fetchone()[0]
    resolver.fail = False
    result = runner.run(retry_id=identity)["interpretation"]
    assert result["status"] == "ready" and len(generator.calls) == 1
    assert result["references"]["authors"] == ["Verified Author"]
    assert (
        storage._conn.execute(
            "SELECT last_source_key FROM article_interpretation_state"
        ).fetchone()[0]
        == cursor
    )
    storage._conn.execute(
        "UPDATE catalog_items SET markdown_content=markdown_content || 'changed' WHERE file_url=?",
        (url,),
    )
    saved = articles.read_interpretations(storage.database)[0]
    assert saved["status"] == "ready" and not saved["is_current"] and not saved["reader_eligible"]


def test_stop_and_restart_keep_completed_slot_and_cursor(storage):
    for key in "abc":
        seed(storage, key)
    stopped = [False]
    generator = Generator(on_call=lambda: stopped.__setitem__(0, True))
    receipt = service(storage, generator=generator, stop_check=lambda: stopped[0]).run(
        round_key="stop"
    )
    assert receipt["status"] == "stopped" and len(generator.calls) == 1
    assert receipt["slots"][0]["status"] == "ready"
    assert (
        storage._conn.execute(
            "SELECT last_source_key FROM article_interpretation_state"
        ).fetchone()[0]
        == "a"
    )
    resumed = service(storage).run(round_key="next-day")
    assert resumed["round_key"] == "stop" and resumed["status"] == "complete"
    assert len(articles.read_interpretations(storage.database)) == 3


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("source_changed", [False, True])
def test_crash_after_ready_before_cursor_resumes_without_provider_or_double_advance(
    storage,
    monkeypatch,
    fallback,
    source_changed,
):
    key = "d" if fallback else "a"
    url = seed(storage, key)
    if fallback:
        seed(storage, "b")
        seed(storage, "c")
        seed(storage, "e")
    generator, resolver = Generator(), Resolver()
    runner = service(storage, generator=generator, resolver=resolver)
    save_receipt = runner._receipt

    def crash_before_slot_is_stored(receipt):
        if receipt["slots"][0]["status"] == "ready":
            raise KeyboardInterrupt
        save_receipt(receipt)

    if fallback:
        monkeypatch.setattr(runner, "_receipt", crash_before_slot_is_stored)
    else:

        def crash_before_advance(*_):
            raise KeyboardInterrupt

        monkeypatch.setattr(runner, "_advance", crash_before_advance)
    with pytest.raises(KeyboardInterrupt):
        runner.run(round_key="crash")
    saved = storage._conn.execute(
        "SELECT payload_json FROM article_interpretations WHERE file_url=?", (url,)
    ).fetchone()[0]
    assert saved["status"] == "ready"
    calls, links = len(generator.calls), len(resolver.calls)
    resolver.fail = True
    if source_changed:
        body = source_body("current replacement version")
        sha256 = articles._hash(body)
        storage._conn.execute("UPDATE files SET sha256=? WHERE url=?", (sha256, url))
        storage._conn.execute(
            "UPDATE catalog_items SET sha256=?,markdown_content=? WHERE file_url=?",
            (sha256, body, url),
        )
    assert articles._current(storage._conn, saved) is not source_changed

    restart = service(storage, generator=generator, resolver=resolver)
    resumed = restart.run(round_key="crash")
    assert resumed["status"] == "complete" and resumed["outer_attempts"] == calls
    slot = resumed["slots"][0]
    assert slot["source_key"] == key and slot["interpretation_id"] == saved["interpretation_id"]
    assert (slot["status"], slot["reason"]) == (
        ("skipped", "source_version_no_longer_current")
        if source_changed
        else ("ready", "draft_and_evidence_valid")
    )
    assert restart.run(round_key="crash") == resumed
    assert runner._get(saved["interpretation_id"]) == saved
    assert len(generator.calls) == calls and len(resolver.calls) == links
    assert (
        storage._conn.execute(
            "SELECT last_source_key FROM article_interpretation_state"
        ).fetchone()[0]
        == "c"
    )


def test_retry_by_identity_recovers_committed_reservation_before_ready(storage):
    seed(storage, "a")

    class ProcessCrash(BaseException):
        pass

    def crash_after_reservation():
        raise ProcessCrash("simulated process interruption")

    generator = Generator(on_call=crash_after_reservation)
    runner = service(storage, generator=generator)
    with pytest.raises(ProcessCrash, match="simulated process interruption"):
        runner.run(round_key="retry-reserved-call")

    saved_receipt = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key=?",
        ("retry-reserved-call",),
    ).fetchone()[0]
    identity = saved_receipt["slots"][0]["interpretation_id"]
    crashed = runner._get(identity)
    assert crashed["attempts"][-1]["status"] == "running"
    assert crashed["attempts"][-1]["calls"][-1]["status"] == "reserved"
    assert saved_receipt["outer_attempts"] == saved_receipt["provider_calls"] == 1

    generator.on_call = None
    retry_runner = service(storage, generator=generator)
    retry = retry_runner.run(retry_id=identity)
    saved = retry_runner._get(identity)
    origin = retry_runner._origin_receipt(retry_runner._content_budget(saved["content_key"]))

    assert retry["status"] == "complete" and retry["outer_attempts"] == 1
    assert len(generator.calls) == 2
    assert len(saved["attempts"]) == 2
    assert saved["attempts"][0]["status"] == "interrupted"
    assert len(saved["attempts"][0]["calls"]) == 1
    assert saved["attempts"][0]["calls"][0]["status"] == "interrupted"
    assert saved["attempts"][1]["status"] == "ready"
    assert all(call["status"] != "reserved" for call in saved["attempts"][1]["calls"])
    assert [call["status"] for attempt in saved["attempts"] for call in attempt["calls"]] == [
        "interrupted",
        "valid",
    ]
    assert retry_runner._content_budget(saved["content_key"])["calls"] == 2
    assert origin["provider_calls"] == origin["outer_attempts"] == 2
    assert origin["generation_retries"][-1]["status"] == "ready"


def test_concurrent_run_claim_is_exclusive(storage):
    seed(storage, "a")
    entered, release, result = threading.Event(), threading.Event(), []

    async def hold():
        entered.set()
        while not release.is_set():
            await asyncio.sleep(0.01)

    generator = Generator(on_call=hold)

    def run():
        local = Storage(storage.database)
        try:
            result.append(service(local, generator=generator).run(round_key="concurrent"))
        finally:
            local.close()

    thread = threading.Thread(target=run)
    thread.start()
    assert entered.wait(10)
    try:
        assert service(storage).run(round_key="concurrent")["status"] == "busy"
    finally:
        release.set()
        thread.join(10)
    assert len(generator.calls) == 1 and result[0]["status"] == "complete"


def test_invalid_output_two_calls_then_next_source(storage):
    seed(storage, "a")
    seed(storage, "b")
    generator = Generator(output="invalid")
    receipt = service(storage, generator=generator).run(round_key="invalid")
    assert len(generator.calls) == 4
    assert [s["status"] for s in receipt["slots"]] == ["failed", "failed", "skipped"]
    assert all(
        len(a["calls"]) == 2
        for d in articles.read_interpretations(storage.database)
        for a in d["attempts"]
    )


def test_slow_generator_and_article_deadline_with_fake_clock(storage):
    seed(storage, "a")
    clock = [0.0]
    generator = Generator(on_call=lambda: clock.__setitem__(0, clock[0] + 91))
    receipt = service(storage, generator=generator, clock=lambda: clock[0]).run(round_key="slow")
    assert receipt["slots"][0]["status"] == "failed"
    assert len(generator.calls) == 1 and 0 < generator.calls[0]["timeout_seconds"] <= 90
    assert articles.read_interpretations(storage.database)[0]["error"] == "timeout"


def test_long_evidence_covers_end_and_model_limits():
    body = (
        source_body()
        + "\n\n"
        + "\n\n".join(
            f"## Method section {i}\n\n"
            + ("A substantive method and experiment is described here. " * 20)
            for i in range(80)
        )
        + "\n\n## Final limitations\n\n"
        + "The limitations constrain model application. " * 12
    )
    row = {"url": "https://a.example/x", "sha256": "a" * 64, "markdown_content": body}
    messages, coverage = articles.build_input(
        row, {"model_context_tokens": 48000, "model_max_output_tokens": 2000}, {}
    )
    assert coverage["source_chars"] <= 24000
    assert coverage["all_input_chars"] <= (
        articles.MAX_INPUT_CHARS - articles.NUMERIC_CORRECTION_RESERVE_CHARS
    )
    assert (
        coverage["input_token_upper_bound"]
        + coverage["max_output_tokens"]
        + articles.NUMERIC_CORRECTION_RESERVE_BYTES
        + 16
        <= 48000
    )
    assert coverage["max_output_tokens"] == 2000
    assert coverage["uncovered_sections"]
    assert any(e["section"] == "Final limitations" for e in coverage["evidence"])
    assert all(body[e["start"] : e["end"]] == e["quote"] for e in coverage["evidence"])
    assert sum(len(m["content"]) for m in messages) == coverage["all_input_chars"]


@pytest.mark.parametrize("failure", ["spa", "foreign", "hidden", "version", "unreachable"])
def test_domestic_resolver_blocks_wrong_identity_and_unreachable(storage, failure):
    url = seed(storage, "a")
    row = articles._load_file(storage._conn, url)
    identity = articles._identity(row)

    class Reply:
        status_code = 200
        headers = {"content-type": "text/html" if failure == "spa" else "application/json"}

        def json(self):
            return {"file": {"url": "https://overseas.example/x" if failure == "foreign" else url}}

    def get(*args, **kwargs):
        assert args[0] == "https://aiactuary.cn/api/files/detail"
        assert kwargs["params"] == {"file_id": row["id"]}
        if failure == "unreachable":
            raise OSError("network unavailable")
        return Reply()

    resolver = articles.DomesticLinkResolver(storage._conn, environment="china", get=get)
    if failure == "hidden":
        storage._conn.execute("UPDATE files SET local_path='' WHERE url=?", (url,))
    if failure == "version":
        identity["markdown_sha256"] = "b" * 64
    with pytest.raises((ValueError, OSError)):
        resolver.resolve(identity, timeout_seconds=2)


def test_domestic_resolver_uses_native_id_and_encoded_route(storage):
    url = seed(storage, "a")
    row = articles._load_file(storage._conn, url)

    class Reply:
        status_code = 200
        headers = {"content-type": "application/json"}

        def json(self):
            return {"file": {"url": url}}

    resolver = articles.DomesticLinkResolver(
        storage._conn, environment="china", get=lambda *a, **k: Reply()
    )
    result = resolver.resolve(articles._identity(row), timeout_seconds=2)
    assert result["china_article_url"] == f"https://aiactuary.cn/file-detail?file_id={row['id']}"
    assert result["link_identity"] == articles._identity(row)
    with pytest.raises(ValueError):
        articles.DomesticLinkResolver(storage._conn, environment="overseas")


def test_schedules_default_off_and_domestic_singleton():
    articles.validate_schedules({})
    task = {
        "type": "article_interpretation",
        "enabled": True,
        "interval": "daily at 10:00",
        "timezone": "Asia/Shanghai",
    }
    for environment in ("local", "overseas"):
        with pytest.raises(ValueError):
            articles.validate_schedules(
                {"article_interpretation": {"environment": environment}, "scheduled_tasks": [task]}
            )
    config = {"article_interpretation": {"environment": "china"}, "scheduled_tasks": [task]}
    articles.validate_schedules(config)
    with pytest.raises(ValueError):
        articles.validate_schedules({**config, "scheduled_tasks": [task, task]})


def test_authentication_stops_without_advancing_failed_slot(storage):
    seed(storage, "a")
    seed(storage, "b")
    generator = Generator(error=articles.LLMAuthenticationError("not configured"))
    runner = service(storage, generator=generator)
    receipt = runner.run(round_key="auth")
    assert receipt["status"] == "authentication" and len(generator.calls) == 1
    assert (
        storage._conn.execute(
            "SELECT last_source_key FROM article_interpretation_state"
        ).fetchone()[0]
        == ""
    )


def test_owned_transport_cleanup_failure_stops_before_next_source(storage):
    seed(storage, "a")
    seed(storage, "b")
    generator = Generator(error=articles.ArticleRequestCleanupError("not closed"))
    receipt = service(storage, generator=generator).run(round_key="cleanup-failed")
    assert receipt["status"] == "provider_cleanup" and len(generator.calls) == 1
    assert receipt["provider_calls"] == 1
    draft = storage._conn.execute("SELECT payload_json FROM article_interpretations").fetchone()[0]
    call = draft["attempts"][-1]["calls"][0]
    assert call["status"] == "cleanup_failed"
    assert call["charged_provider_seconds"] == call["timeout_seconds"]
    assert (
        storage._conn.execute(
            "SELECT last_source_key FROM article_interpretation_state"
        ).fetchone()[0]
        == ""
    )


def test_saved_article_survives_new_connection(storage):
    seed(storage, "a")
    receipt = service(storage).run(round_key="persist")
    connection = PostgresConnection(storage.database, read_only=True)
    try:
        assert (
            connection.execute("SELECT receipt_json FROM article_interpretation_rounds").fetchone()[
                0
            ]
            == receipt
        )
        assert (
            connection.execute(
                "SELECT count(*) FROM article_interpretations WHERE status='ready'"
            ).fetchone()[0]
            == 1
        )
    finally:
        connection.close()


def test_round_six_calls_and_budget_includes_validation_retry(storage):
    for key in "abc":
        seed(storage, key)
    clock = [0.0]
    generator = Generator(output="bad", on_call=lambda: clock.__setitem__(0, clock[0] + 89))
    receipt = service(storage, generator=generator, clock=lambda: clock[0]).run(
        round_key="six-calls"
    )
    assert receipt["provider_calls"] == 6 and len(generator.calls) == 6
    assert receipt["elapsed_seconds"] == 534
    drafts = articles.read_interpretations(storage.database)
    assert all(a["provider_seconds"] == 178 for d in drafts for a in d["attempts"])
    assert all(a["elapsed_seconds"] <= 240 for d in drafts for a in d["attempts"])


def test_expired_article_resumes_without_starting_provider(storage):
    seed(storage, "a")
    generator = Generator()
    runner = service(storage, generator=generator)
    row, decisions = select_fixture_candidate(runner, "a")
    draft, _ = runner._prepare(row, "a", next(d["reason"] for d in decisions if d["selected"]))
    draft["selection_started_at"] = "2000-01-01T00:00:00+00:00"
    runner._save(draft)
    result = runner._generate(draft, round_deadline=runner.clock() + 900, origin_receipt=None)
    assert result["error"] == "budget_exhausted" and not generator.calls


def test_round_budget_resume_does_not_start_next_source(storage):
    seed(storage, "a")
    runner = service(storage)
    receipt = {
        "round_key": "exhausted",
        "status": "stopped",
        "timezone": "Asia/Shanghai",
        "next_run": None,
        "elapsed_seconds": 900,
        "provider_calls": 0,
        "slots": [{"source_key": k, "status": "queued", "decisions": []} for k in "abc"],
    }
    storage._conn.execute(
        "INSERT INTO article_interpretation_rounds VALUES (?,?::jsonb, CURRENT_TIMESTAMP)",
        ("exhausted", articles._json(receipt)),
    )
    result = runner.run(round_key="next-day")
    assert result["status"] == "budget_exhausted" and result["provider_calls"] == 0
    next_day = runner.run(round_key="next-day")
    assert next_day["round_key"] == "next-day" and next_day["status"] == "complete"


def test_wall_clock_timeout_starts_no_retry_and_preserves_previous_ready(storage, monkeypatch):
    first_url = seed(storage, "a")
    service(storage).run(round_key="previous")
    previous = articles.read_interpretations(storage.database)[0]
    seed(storage, "d", body=source_body("updated"), url="https://d.example/updated.pdf")
    monkeypatch.setattr(articles, "MAX_CALL_SECONDS", 0.03)
    generator = Generator(on_call=lambda: asyncio.sleep(0.1))
    result = service(storage, generator=generator).run(round_key="slow-wall")
    assert len(generator.calls) == 1 and result["provider_calls"] == 1
    assert (
        next(
            d for d in articles.read_interpretations(storage.database) if d["file_url"] == first_url
        )
        == previous
    )


def test_output_keeps_content_warnings_but_rejects_quotes_and_unlabelled_examples():
    row = {"url": "https://a.example/x", "sha256": "a" * 64, "markdown_content": source_body()}
    messages, coverage = articles.build_input(row, {}, {})
    original = json.loads(response(messages))
    for text, kind, warning in (
        ("研究证明收益提高999%。", "source", "unsupported_number"),
        ("解读推断：研究证明收益提高999%。", "inference", "unsupported_number"),
        ("我们可以因此断定可推广。", "inference", "unlabelled_inference"),
    ):
        value = json.loads(json.dumps(original))
        value["sections"][0]["paragraphs"][0].update(text=text, kind=kind)
        assert warning in articles.validate_output(json.dumps(value), coverage)["content_warnings"]

    for text, kind, error in (
        ("原文称“并不存在的引文”。", "source", "unsupported_quote"),
        ("公式 a=b。", "source", "formula_requires"),
        ("我们可以因此断定可推广。", "example", "unlabelled_example"),
    ):
        value = json.loads(json.dumps(original))
        value["sections"][0]["paragraphs"][0].update(text=text, kind=kind)
        with pytest.raises(ValueError, match=error):
            articles.validate_output(json.dumps(value), coverage)


def test_output_uses_only_source_author_metadata():
    row = {"url": "https://a.example/x", "sha256": "a" * 64, "markdown_content": source_body()}
    messages, coverage = articles.build_input(row, {}, {})
    value = json.loads(response(messages))
    value["authors"] = ["Unverified Person"]
    raw = json.dumps(value)

    assert "author_metadata" not in coverage
    assert articles.validate_output(raw, coverage)["authors"] == []
    assert articles.validate_output(raw, {**coverage, "author_metadata": []})["authors"] == []

    names = ["Jamie Example", "Taylor Example"]
    coverage["author_metadata"] = [{"name": name} for name in names]
    with pytest.raises(ValueError, match="author_metadata_mismatch"):
        articles.validate_output(raw, coverage)
    value["authors"] = names[::-1]
    with pytest.raises(ValueError, match="author_metadata_mismatch"):
        articles.validate_output(json.dumps(value), coverage)
    value["authors"] = names
    assert articles.validate_output(json.dumps(value), coverage)["authors"] == names


def test_spaced_currency_amount_still_checks_cited_value_and_currency():
    markdown = source_body("with reserves of 0.7 billion EUR")
    row = {"url": "https://a.example/x", "sha256": "a" * 64, "markdown_content": markdown}
    messages, coverage = articles.build_input(row, {}, {})
    value = json.loads(response(messages))
    paragraph = value["sections"][0]["paragraphs"][0]
    original_text = paragraph["text"]
    for amount, warnings in (
        ("7 亿欧元", []),
        ("7亿 欧元", []),
        ("7 亿 欧元", []),
        ("8 亿欧元", ["unsupported_number"]),
        ("7 亿美元", ["unsupported_number"]),
    ):
        paragraph["text"] = original_text + "原文介绍准备金额为" + amount + "。"
        assert (
            articles.validate_output(json.dumps(value, ensure_ascii=False), coverage)[
                "content_warnings"
            ]
            == warnings
        )


def test_numeric_warning_diagnostic_is_preserved_without_relaxing_evidence_checks():
    row = {"url": "https://a.example/x", "sha256": "a" * 64, "markdown_content": source_body()}
    messages, coverage = articles.build_input(row, {}, {})
    value = json.loads(response(messages))
    paragraph = "研究证明收益提高999%。"
    value["sections"][0]["paragraphs"][0]["text"] = paragraph
    validated = articles.validate_output(json.dumps(value, ensure_ascii=False), coverage)
    assert validated["content_warnings"] == ["unsupported_number"]
    assert validated["content_warning_diagnostics"] == [
        {
            "code": "unsupported_number",
            "paragraph": paragraph,
            "paragraph_truncated": False,
            "evidence_ids": [coverage["evidence"][0]["id"]],
            "evidence_ids_truncated": False,
            "token": "",
            "token_truncated": False,
            "missing_quantities": [{"dimension": "percent", "value": "999"}],
            "missing_quantities_truncated": False,
        }
    ]
    value["sections"][0]["paragraphs"][0]["text"] = "原文称‘不受支持的引文’。"
    with pytest.raises(ValueError, match="unsupported_quote_or_formula"):
        articles.validate_output(json.dumps(value, ensure_ascii=False), coverage)


@pytest.mark.parametrize(
    ("validation_error", "corrected", "feedback_fragment"),
    [
        (
            "article_length_requires_short_reason_or_reduction",
            True,
            "低于1500字且资料不足时填写short_reason",
        ),
        (
            "article_length_requires_short_reason_or_reduction",
            False,
            "低于1500字且资料不足时填写short_reason",
        ),
    ],
)
def test_validation_failures_get_bounded_targeted_correction_feedback(
    storage, validation_error, corrected, feedback_fragment
):
    url = seed(storage, "a")

    class CorrectingGenerator:
        def __init__(self):
            self.calls = []

        async def generate(self, messages, *, deadline):
            self.calls.append(messages)
            source_messages = messages[:-1] if len(messages) > 2 else messages
            value = json.loads(response(source_messages))
            first_call = len(self.calls) == 1
            apply_fix = corrected and not first_call
            if validation_error == "unlabelled_inference":
                paragraph = value["sections"][0]["paragraphs"][0]
                text = "根据研究说明的适用条件，可以推断应结合样本群体理解方法。"
                if apply_fix:
                    text = "解读推断：" + text
                paragraph.update(text=text, kind="inference")
            else:
                for section in value["sections"]:
                    for paragraph in section["paragraphs"]:
                        paragraph["text"] = "来源说明了方法及其适用条件。"
                value["short_reason"] = (
                    "现有资料不足以支持更多细节，故保留简短概述。" if apply_fix else ""
                )
            return json.dumps(value, ensure_ascii=False)

    generator = CorrectingGenerator()
    receipt = service(storage, generator=generator).run(
        file_url=url, round_key="validation-feedback-fixture"
    )

    assert len(generator.calls) == receipt["provider_calls"] == 2
    assert generator.calls[1][:-1] == generator.calls[0]
    assert feedback_fragment in generator.calls[1][-1]["content"]
    assert generator.calls[1][-1]["role"] == "user"
    draft = articles.read_interpretations(storage.database, file_url=url)[0]
    calls = draft["attempts"][-1]["calls"]
    assert len(calls) == 2 and calls[0]["validation_error"] == validation_error
    if corrected:
        assert receipt["slots"][0]["status"] == "ready"
        assert calls[1]["status"] == "valid"
    else:
        assert receipt["slots"][0]["status"] == "failed"
        assert calls[1]["validation_error"] == validation_error


def test_numeric_correction_feedback_omits_incomplete_diagnostic_when_too_large():
    diagnostic = {
        "code": "unsupported_number",
        "paragraph": "研究证明收益提高999%。",
        "evidence_ids": ["E1"],
        "token": "999",
        "missing_quantities": [{"dimension": "percent", "value": "999"}],
    }

    assert articles._numeric_correction_message(diagnostic, max_chars=1000, max_bytes=300) == ""

    complete = articles._numeric_correction_message(diagnostic, max_chars=2000, max_bytes=2000)
    assert "999" in complete and "E1" in complete
    for max_chars, max_bytes in (
        (len(complete) - 1, 2000),
        (2000, len(complete.encode("utf-8")) - 1),
    ):
        message = articles._numeric_correction_message(
            diagnostic, max_chars=max_chars, max_bytes=max_bytes
        )
        assert len(message) <= max_chars
        assert len(message.encode("utf-8")) <= max_bytes
        if message:
            assert "999" in message and "E1" in message


def test_numeric_correction_reserve_fits_saved_cas_diagnostic():
    diagnostic = {
        "code": "unsupported_number",
        "paragraph": "基于单一年度观察的412,748份保单，构建包括八个解释变量的模型。",
        "paragraph_truncated": False,
        "evidence_ids": ["E2", "E19", "E44"],
        "evidence_ids_truncated": False,
        "token": "单一年度",
        "missing_quantities": [{"dimension": "year", "value": "1"}],
        "missing_quantities_truncated": False,
    }
    message = articles._numeric_correction_message(
        diagnostic,
        max_chars=articles.NUMERIC_CORRECTION_RESERVE_CHARS,
        max_bytes=articles.NUMERIC_CORRECTION_RESERVE_BYTES,
    )
    assert message
    assert all(value in message for value in ("unsupported_number", "year", "E2", "E19", "E44"))
    assert "单一年度观察" in message
    assert len(message) <= articles.NUMERIC_CORRECTION_RESERVE_CHARS
    assert len(message.encode("utf-8")) <= articles.NUMERIC_CORRECTION_RESERVE_BYTES


def test_manual_numeric_warning_uses_one_call_and_does_not_renew_budget(storage):
    url = seed(storage, "a")

    class CorrectingGenerator:
        def __init__(self):
            self.calls = []

        async def generate(self, messages, *, deadline):
            self.calls.append(messages)
            source_messages = messages[:-1] if len(messages) > 2 else messages
            value = json.loads(response(source_messages))
            if len(self.calls) == 1:
                value["sections"][0]["paragraphs"][0]["text"] = "研究证明收益提高999%。"
            return json.dumps(value, ensure_ascii=False)

    generator = CorrectingGenerator()
    receipt = service(storage, generator=generator).run(file_url=url, round_key="client-round")
    assert receipt["receipt_type"] == "manual"
    assert receipt["round_key"].startswith("manual:")
    assert len(receipt["slots"]) == 1 and receipt["slots"][0]["status"] == "ready"
    assert receipt["provider_calls"] == len(generator.calls) == 1
    draft = articles.read_interpretations(storage.database, file_url=url)[0]
    calls = draft["attempts"][-1]["calls"]
    assert calls[0]["status"] == "valid_with_content_warnings"
    assert calls[0]["content_warnings"] == ["unsupported_number"]
    assert calls[0]["validation_diagnostic"]["evidence_ids"]
    assert draft["content_warnings"] == ["unsupported_number"]
    assert draft["reader_eligible"] and draft["china_article_url"]
    assert (
        storage._conn.execute(
            "SELECT last_source_key FROM article_interpretation_state WHERE singleton"
        ).fetchone()[0]
        == ""
    )
    before = service(storage)._content_budget(draft["content_key"])
    repeated = service(storage).run(file_url=url)
    assert repeated == receipt
    assert service(storage)._content_budget(draft["content_key"]) == before
    assert (
        storage._conn.execute(
            "SELECT count(*) FROM article_interpretation_rounds WHERE receipt_json->>'receipt_type'='manual'"
        ).fetchone()[0]
        == 1
    )
    assert (
        storage._conn.execute(
            "SELECT count(*) FROM article_interpretations WHERE content_key=? AND status='ready'",
            (draft["content_key"],),
        ).fetchone()[0]
        == 1
    )


@pytest.mark.parametrize("warning", ["unsupported_number", "unlabelled_inference"])
def test_content_warnings_do_not_start_a_correction_call(storage, warning):
    url = seed(storage, "a")

    class WarningGenerator:
        def __init__(self):
            self.calls = []

        async def generate(self, messages, *, deadline):
            self.calls.append(messages)
            value = json.loads(response(messages))
            paragraph = value["sections"][0]["paragraphs"][0]
            if warning == "unsupported_number":
                paragraph["text"] = "研究结果指出风险变化999%。"
            else:
                paragraph.update(text="研究结果提示可结合实际情况理解。", kind="inference")
            return json.dumps(value, ensure_ascii=False)

    generator = WarningGenerator()
    receipt = service(storage, generator=generator).run(
        file_url=url, round_key=f"warning-{warning}"
    )
    draft = articles.read_interpretations(storage.database, file_url=url)[0]
    assert receipt["slots"][0]["status"] == "ready"
    assert receipt["provider_calls"] == len(generator.calls) == 1
    assert draft["status"] == "ready"
    assert draft["content_warnings"] == [warning]
    assert draft["attempts"][-1]["status"] == "ready"
    assert [call["status"] for call in draft["attempts"][-1]["calls"]] == [
        "valid_with_content_warnings"
    ]


def test_failed_manual_acceptance_requires_only_supported_warning_failures():
    warning_call = {"status": "failed", "validation_error": "unsupported_number"}
    draft = {
        "status": "failed",
        "error": "validation",
        "failure_stage": "generation",
        "title_zh": "",
        "body_markdown_zh": "",
        "attempts": [{"calls": [warning_call]}],
    }
    assert articles.article_content_warning_codes(draft) == ["unsupported_number"]
    mixed = {
        **draft,
        "attempts": [
            {
                "calls": [
                    warning_call,
                    {"status": "failed", "validation_error": "invalid_reader_title"},
                ]
            }
        ],
    }
    assert articles.article_content_warning_codes(mixed) == []
    non_validation = {**draft, "error": "upstream"}
    assert articles.article_content_warning_codes(non_validation) == []


def test_manual_single_blocks_failed_daily_content_without_touching_daily_receipt(storage):
    url = seed(storage, "a")
    daily = service(storage, generator=Generator(output="invalid-json")).run(round_key="old-daily")
    assert daily["status"] == "complete" and daily["provider_calls"] == 2
    identity = articles._identity(articles._load_file(storage._conn, url))
    content_key = articles._hash(identity["raw_sha256"] + identity["markdown_sha256"])
    before_budget = service(storage)._content_budget(content_key)
    cursor = storage._conn.execute(
        "SELECT last_source_key FROM article_interpretation_state WHERE singleton"
    ).fetchone()[0]
    retry_generator = Generator()
    manual = service(storage, generator=retry_generator).run(file_url=url)
    assert manual["status"] == "budget_exhausted"
    assert manual["slots"][0]["status"] == "skipped"
    assert manual["slots"][0]["reason"] == "content_provider_calls_exhausted"
    assert not retry_generator.calls
    assert service(storage)._content_budget(content_key) == before_budget
    assert (
        storage._conn.execute(
            "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key='old-daily'"
        ).fetchone()[0]
        == daily
    )
    assert (
        storage._conn.execute(
            "SELECT last_source_key FROM article_interpretation_state WHERE singleton"
        ).fetchone()[0]
        == cursor
    )


def test_manual_cleanup_failure_cannot_start_another_provider_call(storage):
    url = seed(storage, "a")

    class CleanupGenerator:
        def __init__(self):
            self.calls = 0

        async def generate(self, _messages, *, deadline):
            del deadline
            self.calls += 1
            raise articles.ArticleRequestCleanupError("fixture cleanup unconfirmed")

    generator = CleanupGenerator()
    daily = service(storage, generator=generator).run(round_key="cleanup-origin")
    draft_id = daily["slots"][0]["interpretation_id"]
    manual = service(storage, generator=generator).run(file_url=url)
    assert daily["status"] == "provider_cleanup" and daily["provider_calls"] == 1
    assert generator.calls == 1
    assert manual["status"] == "provider_cleanup"
    assert manual["slots"][0]["reason"] == "provider_cleanup"
    assert manual["provider_calls"] == 0
    assert service(storage)._get(draft_id)["error"] == "provider_cleanup"


def test_manual_resume_validates_saved_body_after_generation_budget_is_spent(storage):
    url = seed(storage, "a")

    class SecondCallThenInterrupt(Generator):
        async def generate(self, messages, *, deadline):
            if len(self.calls) == 0:
                self.calls.append(
                    {"messages": messages, "timeout_seconds": deadline - time.monotonic()}
                )
                return "invalid-json"
            if len(self.calls) == 1:
                self.calls.append(
                    {"messages": messages, "timeout_seconds": deadline - time.monotonic()}
                )
                return response(messages)
            raise AssertionError("link validation resume must not regenerate")

    class InterruptResolver(Resolver):
        def resolve(self, identity, *, timeout_seconds):
            self.calls.append((identity, timeout_seconds))
            raise SystemExit("fixture interruption after body save")

    generator, resolver = SecondCallThenInterrupt(), InterruptResolver()
    runner = service(storage, generator=generator, resolver=resolver)
    with pytest.raises(SystemExit, match="after body save"):
        runner.run(file_url=url)
    before = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE receipt_json->>'receipt_type'='manual'"
    ).fetchone()[0]
    draft = runner._get(before["slots"][0]["interpretation_id"])
    assert before["status"] == "running" and before["provider_calls"] == 2
    assert draft["body_markdown_zh"] and draft["failure_stage"] == "link_validation"
    assert len(generator.calls) == 2 and len(resolver.calls) == 1

    retry_resolver = Resolver()
    resumed = service(storage, generator=generator, resolver=retry_resolver).run(file_url=url)
    assert resumed["status"] == "complete" and resumed["provider_calls"] == 2
    assert resumed["slots"][0]["status"] == "ready"
    assert len(generator.calls) == 2 and len(retry_resolver.calls) == 1
    assert service(storage)._get(draft["interpretation_id"])["status"] == "ready"


def test_daily_round_resume_validates_saved_body_after_six_calls(storage):
    for key in "abc":
        seed(storage, key)

    class AlternatingGenerator:
        def __init__(self):
            self.calls = 0

        async def generate(self, messages, *, deadline):
            del deadline
            self.calls += 1
            return "invalid-json" if self.calls % 2 else response(messages)

    class InterruptThirdLink(Resolver):
        def __init__(self):
            super().__init__()
            self.resolve_count = 0

        def resolve(self, identity, *, timeout_seconds):
            self.resolve_count += 1
            if self.resolve_count == 3:
                raise SystemExit("fixture interruption after final saved body")
            return super().resolve(identity, timeout_seconds=timeout_seconds)

    generator = AlternatingGenerator()
    initial_resolver = InterruptThirdLink()
    runner = service(storage, generator=generator, resolver=initial_resolver)
    with pytest.raises(SystemExit, match="final saved body"):
        runner.run(round_key="daily-six-call-interruption")
    receipt = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key=?",
        ("daily-six-call-interruption",),
    ).fetchone()[0]
    draft_id = receipt["slots"][2]["interpretation_id"]
    draft = runner._get(draft_id)
    assert receipt["provider_calls"] == 6 and len(draft["attempts"][0]["calls"]) == 2
    assert draft["body_markdown_zh"] and draft["failure_stage"] == "link_validation"
    assert receipt["status"] == "running"

    retry_resolver = Resolver()
    resumed = service(storage, generator=generator, resolver=retry_resolver).run(
        round_key="unused-after-interruption"
    )
    assert resumed["round_key"] == "daily-six-call-interruption"
    assert resumed["status"] == "complete" and resumed["provider_calls"] == 6
    assert generator.calls == 6 and len(retry_resolver.calls) == 1
    assert service(storage)._get(draft_id)["status"] == "ready"


@pytest.mark.parametrize(
    ("change", "interrupt_at"),
    [(None, "link"), ("b", "link"), ("e", "link"), ("retired", "link"), ("b", "ready")],
)
def test_daily_recovers_consumed_fallback_only_under_its_current_source(
    storage,
    monkeypatch,
    change,
    interrupt_at,
):
    for key in "bcde":
        seed(storage, key)
    generator = Generator()
    runner = service(storage, generator=generator)
    verify_link, write_receipt = runner._verify_link, runner._receipt

    def stop_at_link(draft, deadline, **kwargs):
        if draft["source_key"] == "d" and interrupt_at == "link":
            raise KeyboardInterrupt
        verify_link(draft, deadline, **kwargs)

    def stop_at_ready(receipt):
        slot = receipt["slots"][0]
        if slot["source_key"] == "d" and slot["status"] == "ready" and interrupt_at == "ready":
            raise KeyboardInterrupt
        write_receipt(receipt)

    monkeypatch.setattr(runner, "_verify_link", stop_at_link)
    monkeypatch.setattr(runner, "_receipt", stop_at_ready)
    with pytest.raises(KeyboardInterrupt):
        runner.run(round_key="fallback-source-recovery")
    pending = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key='fallback-source-recovery'"
    ).fetchone()[0]
    original = pending["slots"][0]
    draft_id = original["interpretation_id"]
    before = runner._get(draft_id)
    budget = runner._content_budget(before["content_key"])
    assert original["scheduled_source_key"] == "a" and original["source_key"] == "d"
    assert before["body_markdown_zh"] and budget["calls"] == 1
    assert before["status"] == ("ready" if interrupt_at == "ready" else "running")
    if change == "retired":
        storage._conn.execute("UPDATE canonical_sources SET status='retired' WHERE source_key='d'")
    elif change:
        storage._conn.execute(
            "UPDATE source_aliases SET source_key=? WHERE alias_norm='d.example'", (change,)
        )
    assert articles._current(storage._conn, before)

    resolver = Resolver()
    restart = service(storage, generator=generator, resolver=resolver)
    resumed = restart.run(round_key="following")
    slot = resumed["slots"][0]
    assert resumed["status"] == "complete" and resumed["round_key"] == "fallback-source-recovery"
    assert slot["scheduled_source_key"] == "a" and slot["source_key"] == "d"
    assert slot["interpretation_id"] == draft_id
    assert resumed["outer_attempts"] == pending["outer_attempts"] == len(generator.calls) == 3
    assert restart._content_budget(before["content_key"]) == budget
    if change:
        assert (
            slot["status"] == "skipped" and slot["reason"] == "canonical_source_no_longer_current"
        )
        assert restart._get(draft_id) == before and not resolver.calls
    else:
        assert slot["status"] == "ready" and restart._get(draft_id)["status"] == "ready"
        assert len(resolver.calls) == 1
    assert (
        storage._conn.execute(
            "SELECT last_source_key FROM article_interpretation_state"
        ).fetchone()[0]
        == "c"
    )
    assert restart.run(round_key="fallback-source-recovery") == resumed


@pytest.mark.parametrize("resume_during_link", [False, True])
def test_daily_fallback_checks_source_again_after_resolver_returns(
    storage,
    monkeypatch,
    resume_during_link,
):
    seed(storage, "b")
    changed = seed(storage, "d")
    alternate = seed(storage, "e")
    generator = Generator()

    class ReassigningResolver(Resolver):
        def resolve(self, identity, *, timeout_seconds):
            binding = super().resolve(identity, timeout_seconds=timeout_seconds)
            if identity["file_url"] == changed:
                storage._conn.execute(
                    "UPDATE source_aliases SET source_key='e' WHERE alias_norm='d.example'"
                )
            return binding

    resolver = ReassigningResolver()
    runner = service(storage, generator=generator, resolver=resolver)
    if resume_during_link:
        verify_link = runner._verify_link

        def interrupt_link(draft, deadline, **kwargs):
            if draft["file_url"] == changed:
                raise KeyboardInterrupt
            return verify_link(draft, deadline, **kwargs)

        monkeypatch.setattr(runner, "_verify_link", interrupt_link)
        with pytest.raises(KeyboardInterrupt):
            runner.run(round_key="reassigned-during-link")
        runner = service(storage, generator=generator, resolver=resolver)

    receipt = runner.run(round_key="reassigned-during-link")
    skipped, original, replacement = receipt["slots"]
    assert receipt["status"] == "complete" and receipt["outer_attempts"] == 3
    assert skipped["scheduled_source_key"] == "a" and skipped["source_key"] == "d"
    assert (
        skipped["status"] == "skipped" and skipped["reason"] == "canonical_source_no_longer_current"
    )
    assert original["status"] == replacement["status"] == "ready"
    assert (
        replacement["scheduled_source_key"] == "c"
        and replacement["selection"]["file_url"] == alternate
    )
    discarded = runner._get(skipped["interpretation_id"])
    assert discarded["status"] == "skipped" and discarded["body_markdown_zh"]
    assert not discarded["china_article_url"] and not discarded.get("reference_footer_added")
    assert runner._content_budget(discarded["content_key"])["calls"] == 1
    assert len(generator.calls) == len(resolver.calls) == 3
    assert sorted(
        draft["source_key"]
        for draft in articles.read_interpretations(storage.database)
        if draft["reader_eligible"]
    ) == ["b", "e"]
    assert (
        storage._conn.execute(
            "SELECT last_source_key FROM article_interpretation_state"
        ).fetchone()[0]
        == "c"
    )
    assert runner.run(round_key="reassigned-during-link") == receipt


def test_manual_retry_deadline_includes_preparation_time(storage):
    url = seed(storage, "a")
    real_mono = time.monotonic()
    start_time = datetime.now(timezone.utc)
    elapsed = [0.0]
    stopped = [False]

    def clock():
        return real_mono + elapsed[0]

    def now():
        return start_time + timedelta(seconds=elapsed[0])

    generator = Generator(output="invalid-json", on_call=lambda: stopped.__setitem__(0, True))
    runner = service(
        storage,
        generator=generator,
        clock=clock,
        now=now,
        stop_check=lambda: stopped[0],
    )
    prepare = runner._prepare

    def slow_prepare(*args):
        elapsed[0] += 60
        return prepare(*args)

    runner._prepare = slow_prepare
    manual = runner.run(file_url=url)
    draft_id = manual["slots"][0]["interpretation_id"]
    draft = runner._get(draft_id)
    assert manual["status"] == "stopped" and len(generator.calls) == 1
    assert draft["selection_started_at"] == manual["started_at"]

    elapsed[0] = 240
    stopped[0] = False
    retry_generator = Generator()
    retried = service(
        storage,
        generator=retry_generator,
        clock=clock,
        now=now,
        stop_check=lambda: stopped[0],
    ).run(retry_id=draft_id)["interpretation"]
    assert retried["error"] == "budget_exhausted"
    assert retried["retry_blocked_reason"] == "content_selection_deadline_exhausted"
    assert not retry_generator.calls


def test_manual_receipt_counts_calls_when_resuming_daily_draft(storage):
    url = seed(storage, "a")
    stopped = [False]
    generator = Generator(output="invalid-json", on_call=lambda: stopped.__setitem__(0, True))
    daily = service(storage, generator=generator, stop_check=lambda: stopped[0]).run(
        round_key="manual-call-origin"
    )
    assert daily["status"] == "stopped" and daily["provider_calls"] == 1
    stopped[0] = False
    generator.output, generator.on_call = None, None
    manual = service(storage, generator=generator, stop_check=lambda: stopped[0]).run(file_url=url)
    assert manual["status"] == "complete" and manual["slots"][0]["status"] == "ready"
    assert manual["provider_calls"] == 1 and len(generator.calls) == 2
    origin = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key='manual-call-origin'"
    ).fetchone()[0]
    assert origin["provider_calls"] == 2


def test_manual_receipt_reservation_survives_interruption_and_replay(storage, monkeypatch):
    url = seed(storage, "a")
    stopped = [False]
    daily_generator = Generator(output="invalid-json", on_call=lambda: stopped.__setitem__(0, True))
    daily = service(storage, generator=daily_generator, stop_check=lambda: stopped[0]).run(
        round_key="manual-reservation-origin"
    )
    assert daily["status"] == "stopped" and daily["provider_calls"] == 1
    stopped[0] = False
    crashing = Generator()
    call = articles._call_article_with_deadline

    def crash_after_reserved_call(generator, messages, deadline):
        call(generator, messages, deadline)
        raise SystemExit("fixture process crash after reservation")

    monkeypatch.setattr(articles, "_call_article_with_deadline", crash_after_reserved_call)
    with pytest.raises(SystemExit, match="process crash"):
        service(storage, generator=crashing).run(file_url=url)
    saved = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE receipt_json->>'receipt_type'='manual'"
    ).fetchone()[0]
    assert saved["provider_calls"] == 1
    assert saved["status"] == "running"
    assert len(crashing.calls) == 1
    origin = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key=?",
        ("manual-reservation-origin",),
    ).fetchone()[0]
    assert origin["provider_calls"] == 2

    monkeypatch.setattr(articles, "_call_article_with_deadline", call)
    retry_generator = Generator()
    resumed = service(storage, generator=retry_generator).run(file_url=url)
    assert resumed["status"] == "budget_exhausted" and resumed["provider_calls"] == 1
    assert not retry_generator.calls


def test_manual_file_retry_recovers_reserved_call_before_ready(storage):
    url = seed(storage, "a")

    class ProcessCrash(BaseException):
        pass

    def crash_after_reservation():
        raise ProcessCrash("simulated manual process interruption")

    first_generator = Generator(on_call=crash_after_reservation)
    with pytest.raises(ProcessCrash, match="simulated manual process interruption"):
        service(storage, generator=first_generator).run(file_url=url)

    crashed_receipt = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds "
        "WHERE receipt_json->>'receipt_type'='manual'"
    ).fetchone()[0]
    interpretation_id = crashed_receipt["slots"][0]["interpretation_id"]
    crashed = service(storage)._get(interpretation_id)
    assert crashed_receipt["provider_calls"] == crashed_receipt["outer_attempts"] == 1
    assert crashed["attempts"][-1]["status"] == "running"
    assert crashed["attempts"][-1]["calls"][-1]["status"] == "reserved"

    retry = service(storage, generator=Generator()).run(file_url=url)
    saved = service(storage)._get(interpretation_id)
    saved_receipt = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key=?",
        (crashed_receipt["round_key"],),
    ).fetchone()[0]

    assert retry["status"] == "complete" and retry["round_key"] == crashed_receipt["round_key"]
    assert saved_receipt["provider_calls"] == saved_receipt["outer_attempts"] == 2
    assert len(saved["attempts"]) == 2
    assert saved["attempts"][0]["status"] == "interrupted"
    assert saved["attempts"][0]["calls"][0]["status"] == "interrupted"
    assert saved["attempts"][1]["status"] == "ready"
    assert all(call["status"] != "reserved" for call in saved["attempts"][1]["calls"])
    assert [call["status"] for attempt in saved["attempts"] for call in attempt["calls"]] == [
        "interrupted",
        "valid",
    ]
    assert len(first_generator.calls) == 1


def test_scheduled_round_recovers_manual_reservation_before_retrying_reused_draft(
    storage, monkeypatch
):
    url = seed(storage, "a")
    monkeypatch.setattr(articles, "MAX_PROVIDER_SECONDS", articles.MAX_CALL_SECONDS + 30)

    class ProcessCrash(BaseException):
        pass

    def crash_after_reservation():
        raise ProcessCrash("simulated manual process interruption")

    with pytest.raises(ProcessCrash, match="simulated manual process interruption"):
        service(storage, generator=Generator(on_call=crash_after_reservation)).run(file_url=url)

    manual_before = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds "
        "WHERE receipt_json->>'receipt_type'='manual'"
    ).fetchone()[0]
    interpretation_id = manual_before["slots"][0]["interpretation_id"]
    draft_before = service(storage)._get(interpretation_id)
    selected_at = draft_before["selection_started_at"]
    assert manual_before["status"] == "running"
    assert manual_before["provider_calls"] == manual_before["outer_attempts"] == 1
    assert draft_before["attempts"][-1]["calls"][-1]["status"] == "reserved"
    assert service(storage)._content_budget(draft_before["content_key"])["calls"] == 1

    scheduled_generator = Generator()
    scheduled = service(storage, generator=scheduled_generator).run(
        round_key="scheduled-reuses-manual-draft"
    )
    draft = service(storage)._get(interpretation_id)
    manual_after = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key=?",
        (manual_before["round_key"],),
    ).fetchone()[0]

    assert scheduled["status"] == "complete" and scheduled["provider_calls"] == 1
    assert scheduled["slots"][0]["status"] == "ready"
    assert len(scheduled_generator.calls) == 1
    assert manual_after["status"] == "interrupted"
    assert manual_after["provider_calls"] == manual_after["outer_attempts"] == 2
    assert manual_after["slots"][0]["status"] == "failed"
    assert manual_after["slots"][0]["reason"] == "interrupted"
    assert len(draft["attempts"]) == 2
    assert draft["attempts"][0]["status"] == "interrupted"
    assert draft["attempts"][0]["calls"][0]["status"] == "interrupted"
    assert draft["attempts"][1]["status"] == "ready"
    assert [call["status"] for attempt in draft["attempts"] for call in attempt["calls"]] == [
        "interrupted",
        "valid",
    ]
    assert all(call["status"] != "reserved" for call in draft["attempts"][1]["calls"])
    assert draft["selection_started_at"] == selected_at
    assert service(storage)._content_budget(draft["content_key"])["calls"] == 2


def test_scheduled_round_recovers_manual_reservation_before_budget_exhaustion(storage):
    url = seed(storage, "a")

    class ProcessCrash(BaseException):
        pass

    calls = []

    def crash_after_second_reservation():
        calls.append(None)
        if len(calls) == 2:
            raise ProcessCrash("simulated second-call interruption")

    with pytest.raises(ProcessCrash, match="simulated second-call interruption"):
        service(
            storage,
            generator=Generator(output="invalid-json", on_call=crash_after_second_reservation),
        ).run(file_url=url)

    manual_before = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds "
        "WHERE receipt_json->>'receipt_type'='manual'"
    ).fetchone()[0]
    interpretation_id = manual_before["slots"][0]["interpretation_id"]
    draft_before = service(storage)._get(interpretation_id)
    assert manual_before["status"] == "running"
    assert manual_before["provider_calls"] == manual_before["outer_attempts"] == 2
    assert [call["status"] for call in draft_before["attempts"][-1]["calls"]] == [
        "failed",
        "reserved",
    ]
    before_budget = service(storage)._content_budget(draft_before["content_key"])
    assert before_budget["calls"] == 2

    scheduled_generator = Generator()
    scheduled = service(storage, generator=scheduled_generator).run(
        round_key="scheduled-manual-draft-budget-exhausted"
    )
    draft = service(storage)._get(interpretation_id)
    manual_after = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key=?",
        (manual_before["round_key"],),
    ).fetchone()[0]
    after_budget = service(storage)._content_budget(draft["content_key"])

    assert scheduled["status"] == "complete" and scheduled["provider_calls"] == 0
    assert not scheduled_generator.calls
    assert manual_after["status"] == "interrupted"
    assert manual_after["provider_calls"] == manual_after["outer_attempts"] == 2
    assert manual_after["slots"][0]["status"] == "failed"
    assert manual_after["slots"][0]["reason"] == "interrupted"
    assert draft["attempts"][-1]["status"] == "interrupted"
    assert [call["status"] for call in draft["attempts"][-1]["calls"]] == [
        "failed",
        "interrupted",
    ]
    assert after_budget["calls"] == before_budget["calls"] == 2
    assert after_budget["provider_seconds"] == before_budget["provider_seconds"]


def test_manual_budget_exit_recovers_unlinked_daily_reserved_call(storage):
    url = seed(storage, "a")

    class ProcessCrash(BaseException):
        pass

    calls = []

    def crash_after_second_reservation():
        calls.append(None)
        if len(calls) == 2:
            raise ProcessCrash("simulated daily second-call interruption")

    with pytest.raises(ProcessCrash, match="daily second-call interruption"):
        service(
            storage,
            generator=Generator(output="invalid-json", on_call=crash_after_second_reservation),
        ).run(round_key="daily-second-call-origin")

    daily_before = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key=?",
        ("daily-second-call-origin",),
    ).fetchone()[0]
    interpretation_id = daily_before["slots"][0]["interpretation_id"]
    draft_before = service(storage)._get(interpretation_id)
    budget_before = service(storage)._content_budget(draft_before["content_key"])
    manual_generator = Generator()

    manual = service(storage, generator=manual_generator).run(file_url=url)

    saved_daily = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key=?",
        ("daily-second-call-origin",),
    ).fetchone()[0]
    saved_draft = service(storage)._get(interpretation_id)
    saved_manual = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds "
        "WHERE receipt_json->>'receipt_type'='manual'"
    ).fetchone()[0]
    budget_after = service(storage)._content_budget(saved_draft["content_key"])

    assert manual["status"] == "budget_exhausted"
    assert manual["slots"][0]["interpretation_id"] == interpretation_id
    assert manual["slots"][0]["reason"] == "content_provider_calls_exhausted"
    assert not manual_generator.calls
    assert saved_manual["status"] == "budget_exhausted"
    assert saved_manual["slots"][0]["interpretation_id"] == interpretation_id
    assert saved_daily["status"] == "interrupted"
    assert saved_daily["slots"][0]["reason"] == "interrupted"
    assert saved_draft["attempts"][-1]["status"] == "interrupted"
    assert [call["status"] for call in saved_draft["attempts"][-1]["calls"]] == [
        "failed",
        "interrupted",
    ]
    assert budget_after["calls"] == budget_before["calls"] == 2
    assert budget_after["provider_seconds"] == budget_before["provider_seconds"]


@pytest.mark.parametrize("entry", ["retry_id", "current_round"])
def test_reserved_recovery_finishes_all_linked_execution_receipts(storage, entry):
    url = seed(storage, "a")

    class ProcessCrash(BaseException):
        pass

    calls = []

    def crash_after_second_reservation():
        calls.append(None)
        if len(calls) == 2:
            raise ProcessCrash("simulated linked manual interruption")

    with pytest.raises(ProcessCrash, match="linked manual interruption"):
        service(
            storage,
            generator=Generator(output="invalid-json", on_call=crash_after_second_reservation),
        ).run(file_url=url)

    manual_before = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds "
        "WHERE receipt_json->>'receipt_type'='manual'"
    ).fetchone()[0]
    interpretation_id = manual_before["slots"][0]["interpretation_id"]
    draft = service(storage)._get(interpretation_id)
    draft["origin_round_key"] = "linked-daily-origin"
    service(storage)._save(draft)
    daily = {
        "round_key": "linked-daily-origin",
        "receipt_type": "generation",
        "status": "running",
        "provider_calls": 2,
        "outer_attempts": 2,
        "elapsed_seconds": 0,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "slots": [
            {
                "interpretation_id": interpretation_id,
                "source_key": "a",
                "status": "queued",
            }
        ],
    }
    storage._conn.execute(
        "INSERT INTO article_interpretation_rounds(round_key,receipt_json) VALUES (?,?::jsonb)",
        (daily["round_key"], json.dumps(daily)),
    )
    budget_before = service(storage)._content_budget(draft["content_key"])
    retry_generator = Generator()

    if entry == "retry_id":
        result = service(storage, generator=retry_generator).run(retry_id=interpretation_id)
    else:
        result = service(storage, generator=retry_generator).run(round_key=daily["round_key"])

    saved_manual = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key=?",
        (manual_before["round_key"],),
    ).fetchone()[0]
    saved_daily = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key=?",
        (daily["round_key"],),
    ).fetchone()[0]
    saved_draft = service(storage)._get(interpretation_id)
    budget_after = service(storage)._content_budget(draft["content_key"])

    assert result["status"] in {"failed", "interrupted", "budget_exhausted"}
    assert not retry_generator.calls
    assert saved_manual["status"] == "interrupted"
    assert saved_manual["slots"][0]["status"] == "failed"
    assert saved_manual["slots"][0]["reason"] == "interrupted"
    assert saved_daily["status"] == "interrupted"
    assert saved_daily["slots"][0]["status"] == "failed"
    assert saved_daily["slots"][0]["reason"] == "interrupted"
    assert saved_draft["attempts"][-1]["status"] == "interrupted"
    assert [call["status"] for call in saved_draft["attempts"][-1]["calls"]] == [
        "failed",
        "interrupted",
    ]
    assert budget_after["calls"] == budget_before["calls"] == 2
    assert budget_after["provider_seconds"] == budget_before["provider_seconds"]


def test_manual_file_recovers_reserved_daily_attempt_and_keeps_both_receipts(storage):
    url = seed(storage, "a")

    class ProcessCrash(BaseException):
        pass

    def crash_after_reservation():
        raise ProcessCrash("simulated daily process interruption")

    with pytest.raises(ProcessCrash, match="simulated daily process interruption"):
        service(storage, generator=Generator(on_call=crash_after_reservation)).run(
            round_key="manual-retry-daily-origin"
        )
    origin = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key=?",
        ("manual-retry-daily-origin",),
    ).fetchone()[0]
    interpretation_id = origin["slots"][0]["interpretation_id"]

    manual = service(storage, generator=Generator()).run(file_url=url)
    draft = service(storage)._get(interpretation_id)
    saved_origin = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key=?",
        ("manual-retry-daily-origin",),
    ).fetchone()[0]
    manual_receipt = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds "
        "WHERE receipt_json->>'receipt_type'='manual'"
    ).fetchone()[0]

    assert manual["status"] == "complete" and manual["slots"][0]["status"] == "ready"
    assert saved_origin["provider_calls"] == saved_origin["outer_attempts"] == 2
    assert manual_receipt["provider_calls"] == manual_receipt["outer_attempts"] == 1
    assert len(draft["attempts"]) == 2
    assert draft["attempts"][0]["status"] == "interrupted"
    assert draft["attempts"][0]["calls"][0]["status"] == "interrupted"
    assert draft["attempts"][1]["status"] == "ready"
    assert all(call["status"] != "reserved" for call in draft["attempts"][1]["calls"])


def test_manual_stop_resumes_same_receipt_and_rejects_retry_id_combination(storage):
    url = seed(storage, "a")
    stopped = service(storage, stop_check=lambda: True).run(file_url=url)
    assert stopped["status"] == "stopped" and stopped["provider_calls"] == 0
    generator = Generator()
    resumed = service(storage, generator=generator).run(file_url=url)
    assert resumed["status"] == "complete" and resumed["round_key"] == stopped["round_key"]
    assert resumed["slots"][0]["status"] == "ready" and len(generator.calls) == 1
    assert (
        storage._conn.execute(
            "SELECT count(*) FROM article_interpretation_rounds WHERE receipt_json->>'receipt_type'='manual'"
        ).fetchone()[0]
        == 1
    )
    with pytest.raises(ValueError, match="mutually_exclusive"):
        service(storage).run(file_url=url, retry_id="prior-draft")


def test_manual_article_collection_start_contract(monkeypatch):
    from ai_actuarial.api.services import ops_write

    started = []
    bridge = ops_write.BridgeState(
        SimpleNamespace(
            start_background_task=lambda *args, **kwargs: started.append((args, kwargs)) or "job-1"
        )
    )
    payload = {
        "type": "article_interpretation",
        "file_url": "  https://a.example/selected.pdf  ",
    }
    assert ops_write.start_collection(payload, bridge=bridge) == {
        "success": True,
        "message": "Task started in background",
        "job_id": "job-1",
    }
    assert payload["file_url"] == "https://a.example/selected.pdf"
    assert started[0][0][0:2] == ("article_interpretation", payload)

    def reject(reason, **_kwargs):
        raise ops_write.OpsWriteError(reason)

    monkeypatch.setattr(ops_write, "_reject_request", reject)
    for extra in ({"retry_id": "old"}, {"scheduled": True}):
        with pytest.raises(ops_write.OpsWriteError):
            ops_write.start_collection(
                {"type": "article_interpretation", "file_url": "https://a.example/x", **extra},
                bridge=bridge,
            )


def test_title_page_author_extraction_is_explicit_and_bounded():
    france = (
        "Fidélisation des assurés\n\n###### Virginie Normand\n\n"
        "Responsable Domaine Décisionnel VIASANTE Mutuelle\n\n"
        "###### Léonard Fontaine\n\nAssocié Galea &amp; Associés\n\n"
        "# Main Article\n\n###### Incidental Person\n\nProfessor of Something\n\n" + source_body()
    )
    assert articles.extract_title_page_author_metadata(france) == [
        {
            "name": "Virginie Normand",
            "quote": "###### Virginie Normand\nResponsable Domaine Décisionnel VIASANTE Mutuelle",
        },
        {
            "name": "Léonard Fontaine",
            "quote": "###### Léonard Fontaine\nAssocié Galea &amp; Associés",
        },
    ]

    # These nonauthor names are in an acknowledgment section of the same saved
    # SOA source, after its contents boundary.
    soa = (Path(__file__).parent / "fixtures/article_interpretation_soa_title_page.md").read_text(
        encoding="utf-8"
    )
    soa_authors = articles.extract_title_page_author_metadata(soa)
    assert [entry["name"] for entry in soa_authors] == [
        "Satya Sai Mudigonda",
        "Pallav Kumar Baruah",
        "Phani Krishna Kandala",
        "Rohan Yashraj Gupta",
        "Srinand N Hegde",
        "Sumanth Chebrolu",
    ]
    assert "R. Dale Hall" not in {entry["name"] for entry in soa_authors}
    assert "Achilles Natsis" not in {entry["name"] for entry in soa_authors}

    assert articles.extract_title_page_author_metadata(
        "By the CAS Machine Learning Working Party\n\n# Main Article\n\n" + source_body()
    ) == [
        {
            "name": "CAS Machine Learning Working Party",
            "quote": "By the CAS Machine Learning Working Party",
        }
    ]
    assert (
        articles.extract_title_page_author_metadata(
            "Casualty Actuarial Society\n\n# Main Article\n\n" + source_body()
        )
        == []
    )
    assert (
        articles.extract_title_page_author_metadata(
            "By working with the research team\n\n# Main Article\n\n" + source_body()
        )
        == []
    )
    assert articles.extract_title_page_author_metadata(
        "R. Dale Hall, FSA, MAAA, Managing Director, Research\n"
        "Advisor Jane Smith, PhD, Senior Researcher\n"
        "Contact: Alex Example, Actuary\n\n"
        "Author: Verified Author, PhD, Professor of Statistics\n\n"
        "### Contents\n\n" + source_body()
    ) == [
        {
            "name": "Verified Author",
            "quote": "Author: Verified Author, PhD, Professor of Statistics",
        }
    ]

    assert (
        articles.extract_title_page_author_metadata(
            "# Main article\n\n###### Incidental Person\n\nProfessor of Mathematics\n\n"
            + source_body()
        )
        == []
    )


def test_article_adapter_closes_owned_client_and_preserves_length_metadata(monkeypatch):
    from unittest.mock import AsyncMock, Mock

    sdk = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock())),
        close=AsyncMock(),
        is_closed=lambda: True,
    )
    factory = Mock(return_value=sdk)
    monkeypatch.setattr(articles.openai, "AsyncOpenAI", factory)
    runtime = SimpleNamespace(
        provider="deepseek", model="deepseek-flash", api_key="fixture", base_url=None
    )
    sdk.chat.completions.create.return_value = SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="length", message=SimpleNamespace(content="partial", refusal=None)
            )
        ],
        usage=SimpleNamespace(completion_tokens=6000),
    )
    adapter = articles.ChatArticleGenerator(runtime, 6000)
    with pytest.raises(ValueError, match="provider_output_truncated"):
        asyncio.run(
            adapter.generate([{"role": "user", "content": "JSON"}], deadline=time.monotonic() + 17)
        )
    assert factory.call_args.kwargs["max_retries"] == 0
    assert 0 < factory.call_args.kwargs["timeout"] <= 17
    assert adapter.last_call_metadata["finish_reason"] == "length"
    assert adapter.last_call_metadata["completion_tokens"] == 6000
    assert adapter.last_call_metadata["owned_client_closed"]
    sdk.close.assert_awaited_once()
    assert sdk.chat.completions.create.call_args.kwargs["extra_body"] == {
        "thinking": {"type": "disabled"}
    }


def test_blocking_sync_generator_is_explicitly_unsupported(storage):
    class Blocking:
        def generate(self, *_args, **_kwargs):
            raise AssertionError("must never start blocking work")

    with pytest.raises(TypeError, match="requires_cancellable_async"):
        service(storage, generator=Blocking())


@pytest.mark.parametrize("close_error", [None, RuntimeError("close failed")])
def test_article_adapter_requires_confirmed_owned_transport_closure(monkeypatch, close_error):
    from unittest.mock import AsyncMock

    sdk = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=None))),
        close=AsyncMock(side_effect=close_error),
        is_closed=lambda: False,
    )
    monkeypatch.setattr(articles.openai, "AsyncOpenAI", lambda **_: sdk)
    runtime = SimpleNamespace(
        provider="deepseek", model="deepseek-flash", api_key="fixture", base_url=None
    )
    adapter = articles.ChatArticleGenerator(runtime, 6000)
    with pytest.raises(articles.ArticleRequestCleanupError):
        asyncio.run(adapter.generate([], deadline=time.monotonic() + 2))
    sdk.close.assert_awaited_once()
    assert not adapter.last_call_metadata["owned_client_closed"]


def test_native_task_stop_history_and_restart(storage, tmp_path):
    from ai_actuarial.task_runtime import NativeTaskRuntime

    for key in "abc":
        seed(storage, key)
    runtime = NativeTaskRuntime(
        ready_data_database=storage.database,
        data_root=tmp_path,
        article_interpretation_resolver=Resolver(),
    )
    runtime._site_config_override = {"paths": {"download_dir": str(tmp_path)}}
    history_written = threading.Event()
    append_history_to_disk = runtime._append_history_to_disk

    def append_history_and_signal(task_data):
        append_history_to_disk(task_data)
        history_written.set()

    runtime._append_history_to_disk = append_history_and_signal
    generator = Generator(on_call=lambda: runtime._update_task("stop-native", stop_requested=True))
    runtime._article_interpretation_generator = generator
    runtime.start_background_task("article_interpretation", {}, task_id="stop-native")
    deadline = time.monotonic() + 10
    assert history_written.wait(max(0, deadline - time.monotonic()))
    while runtime.active_tasks and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not runtime.active_tasks and len(generator.calls) == 1
    assert runtime.task_history[0]["status"] == "stopped"
    reloaded = NativeTaskRuntime(ready_data_database=storage.database, data_root=tmp_path)
    assert reloaded.task_history[0]["status"] == "stopped"
    assert service(storage).run()["status"] == "complete"


def test_native_task_runtime_forwards_only_manual_file_selection(storage, tmp_path):
    from ai_actuarial.task_runtime import NativeTaskRuntime

    url = seed(storage, "a")
    seed(storage, "b")
    runtime = NativeTaskRuntime(
        ready_data_database=storage.database,
        data_root=tmp_path,
        article_interpretation_resolver=Resolver(),
    )
    runtime._site_config_override = {"paths": {"download_dir": str(tmp_path)}}
    generator = Generator()
    runtime._article_interpretation_generator = generator
    runtime.start_background_task(
        "article_interpretation",
        {"file_url": url, "round_key": "client-round", "timezone": "Etc/GMT+12"},
        task_id="manual-selection",
    )
    deadline = time.monotonic() + 10
    while runtime.active_tasks and time.monotonic() < deadline:
        time.sleep(0.01)
    manual = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds "
        "WHERE receipt_json->>'receipt_type'='manual'"
    ).fetchone()[0]
    assert manual["round_key"].startswith("manual:") and manual["file_url"] == url
    assert len(manual["slots"]) == 1 and manual["slots"][0]["status"] == "ready"
    assert len(generator.calls) == 1
    assert (
        storage._conn.execute(
            "SELECT last_source_key FROM article_interpretation_state WHERE singleton"
        ).fetchone()[0]
        == ""
    )


def test_api_read_empty_and_cli_entry_contract(storage, tmp_path, monkeypatch):
    from ai_actuarial import cli
    from tests.test_fastapi_ops_read_endpoints import _build_test_client

    client, app, _ = _build_test_client(tmp_path, monkeypatch, require_auth=False)
    response_data = client.get("/api/article-interpretations")
    assert response_data.status_code == 400
    assert client.get("/api/article-interpretations?file_url=%20").status_code == 400
    requests = []
    monkeypatch.setattr(
        cli,
        "_api_json_request",
        lambda *args, **kwargs: requests.append((args, kwargs)) or {"success": True},
    )
    parser = cli.build_parser()
    for command in (
        ["article-interpretation", "run", "--json"],
        [
            "article-interpretation",
            "run",
            "--file-url",
            "https://a.example/selected.pdf",
            "--json",
        ],
        ["article-interpretation", "retry", "saved-id", "--json"],
        ["article-interpretation", "get", "saved-id", "--json"],
    ):
        args = parser.parse_args(command)
        assert args.func(args) == 0
    assert requests[0][0][1] == "/api/collections/run"
    assert requests[1][1]["payload"] == {
        "type": "article_interpretation",
        "file_url": "https://a.example/selected.pdf",
    }
    assert requests[2][1]["payload"] == {"type": "article_interpretation", "retry_id": "saved-id"}
    assert requests[3][1]["method"] == "GET"
    help_result = subprocess.run(
        [sys.executable, "-m", "ai_actuarial.cli", "article-interpretation", "--help"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert help_result.returncode == 0 and "retry" in help_result.stdout
    run_help = subprocess.run(
        [sys.executable, "-m", "ai_actuarial.cli", "article-interpretation", "run", "--help"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert run_help.returncode == 0 and "--file-url" in run_help.stdout


def test_reader_api_returns_only_current_public_latest_fields(tmp_path, monkeypatch):
    from ai_actuarial.api.routers import article_interpretations as reader_api
    from tests.test_fastapi_ops_read_endpoints import _build_test_client

    client, _, _ = _build_test_client(tmp_path, monkeypatch, require_auth=False)
    public = {
        "interpretation_id": "current",
        "file_url": "https://example.test/article",
        "title_zh": "文章标题",
        "body_markdown_zh": "正文",
        "generated_at": "2026-10-30T00:00:00Z",
        "raw_sha256": "raw",
        "markdown_sha256": "markdown",
        "china_article_url": "https://aiactuary.cn/file-detail?file_id=1386",
        "references": {
            "published_time": "2026-10-01",
            "source": {"name_zh": "来源"},
            "authors": ["Verified Author"],
        },
        "provider": "private-provider",
        "error": "internal-error",
        "attempts": [
            {
                "credential": "private",
                "validation_diagnostic": {
                    "paragraph": "private numeric output",
                    "evidence_ids": ["E1"],
                    "missing_quantities": [{"dimension": "percent", "value": "999"}],
                },
            }
        ],
        "reader_eligible": True,
        "status": "ready",
    }
    monkeypatch.setattr(
        reader_api,
        "read_interpretations",
        lambda *a, **_kw: [
            {**public, "interpretation_id": "failed", "reader_eligible": False},
            public,
            {**public, "interpretation_id": "older"},
        ],
    )
    response = client.get(
        "/api/article-interpretations?file_url=https%3A%2F%2Fexample.test%2Farticle"
    )
    assert response.status_code == 200
    public.update(truncated=True, requires_login=True)
    public["body_markdown_zh"] = public["body_markdown_zh"][: len(public["body_markdown_zh"]) // 2]
    assert response.json() == {
        "interpretations": [
            {
                key: public[key]
                for key in (
                    "interpretation_id",
                    "title_zh",
                    "body_markdown_zh",
                    "generated_at",
                    "file_url",
                    "raw_sha256",
                    "markdown_sha256",
                    "china_article_url",
                    "references",
                    "truncated",
                    "requires_login",
                    "status",
                )
            }
        ]
    }


def test_france_title_page_authors_reach_reader_api_from_saved_markdown(tmp_path, monkeypatch):
    from tests.test_fastapi_ops_read_endpoints import _build_test_client

    client, _, _ = _build_test_client(tmp_path, monkeypatch, require_auth=False)
    database = postgres_url_for_path(tmp_path / "index.db")
    # This is the verbatim saved title-page excerpt; append only generic test prose
    # so the normal eligibility and generation path can run offline.
    saved_title_page = (
        Path(__file__).parent / "fixtures/article_interpretation_france_title_page.md"
    ).read_text(encoding="utf-8")
    saved_markdown = saved_title_page + "\n\n" + source_body("mutuelle")
    authors = [
        "Virginie Normand",
        "Léonard Fontaine",
        "Vincent Dalon",
        "Alexandre Eby",
    ]
    url = "https://www.institutdesactuaires.com/global/gene/link.php?doc_id=17510&fg=1"
    storage = Storage(database)
    try:
        storage._conn.execute(
            "INSERT INTO canonical_sources VALUES ('france','Institut des actuaires',"
            "'Institut des actuaires','active',NULL,'{}'::jsonb)"
        )
        storage._conn.execute(
            "INSERT INTO source_aliases VALUES "
            "('www.institutdesactuaires.com','hostname','france','verified','{}'::jsonb)"
        )
        seed(
            storage,
            "france",
            body=saved_markdown,
            title="Machine Learning for Health Insurance Member Retention: A Case Study",
            date="2022-09",
            url=url,
        )
        generator = Generator()
        resolver = Resolver(fail=True)
        runner = service(storage, generator=generator, resolver=resolver)
        receipt = runner.run(round_key="france-authors")
        assert receipt["status"] == "complete"
        assert len(generator.calls) == 1
        interpretation_id = receipt["slots"][0]["interpretation_id"]
        failed = runner._get(interpretation_id)
        assert failed["status"] == "failed" and failed["authors"] == authors
        resolver.fail = False
        retried = runner.run(retry_id=interpretation_id)["interpretation"]
        assert retried["status"] == "ready"
        assert retried["references"]["authors"] == authors
        assert len(generator.calls) == 1
        material = json.loads(generator.calls[0]["messages"][-1]["content"])
        assert [entry["name"] for entry in material["author_metadata"]] == authors
        assert all(
            name in "\n".join(entry["quote"] for entry in material["author_metadata"])
            for name in authors
        )
        assert "summary" not in material

        readback = articles.read_interpretations(database, file_url=url)
        assert len(readback) == 1 and readback[0]["reader_eligible"]
        assert [entry["name"] for entry in readback[0]["coverage"]["author_metadata"]] == authors
        assert readback[0]["authors"] == authors
        assert readback[0]["references"]["authors"] == authors
        assert readback[0]["coverage"]["all_input_chars"] == sum(
            len(message["content"]) for message in generator.calls[0]["messages"]
        )
        assert readback[0]["coverage"]["input_token_upper_bound"] == sum(
            len(message["content"].encode("utf-8")) + 16
            for message in generator.calls[0]["messages"]
        )
        public = client.get("/api/article-interpretations", params={"file_url": url})
        assert public.status_code == 200
        assert public.json()["interpretations"][0]["references"]["authors"] == authors
        assert public.json()["interpretations"][0]["references"]["published_time"] == "2022-09"
        current = storage._conn.execute(
            "SELECT markdown_content FROM catalog_items WHERE file_url=?", (url,)
        ).fetchone()[0]
        assert current == saved_markdown
    finally:
        storage.close()


def test_native_domestic_schedule_metadata_and_local_rejection(storage, tmp_path, monkeypatch):
    from ai_actuarial.api.services.ops_read import get_schedule_status
    from ai_actuarial.task_runtime import NativeTaskRuntime

    runtime = NativeTaskRuntime(ready_data_database=storage.database, data_root=tmp_path)
    runtime._scheduler_loop_started = True
    task = {
        "name": "Daily interpretation",
        "type": "article_interpretation",
        "enabled": True,
        "interval": "daily at 10:00",
        "timezone": "Asia/Shanghai",
        "params": {
            "file_url": "https://a.example/selected.pdf",
            "retry_id": "client-retry",
            "round_key": "client-round",
        },
    }
    runtime._site_config_override = {
        "article_interpretation": {"environment": "china"},
        "scheduled_tasks": [task],
    }
    runtime.init_scheduler(configured_only=True)
    job = get_schedule_status(runtime.scheduler)["jobs"][0]
    assert job["timezone"] == "Asia/Shanghai" and job["next_run"]
    started = []
    monkeypatch.setattr(
        runtime,
        "start_background_task",
        lambda *args, **kwargs: started.append((args, kwargs)) or "scheduled-id",
    )
    scheduled_job = runtime.scheduler.jobs[0]
    (getattr(scheduled_job, "func", None) or scheduled_job.job_func)()
    scheduled_payload = started[0][0][1]
    assert scheduled_payload["scheduled"] is True
    assert not {"file_url", "retry_id", "round_key"}.intersection(scheduled_payload)
    runtime._site_config_override["article_interpretation"]["environment"] = "local"
    with pytest.raises(ValueError, match="china"):
        runtime.init_scheduler(configured_only=True)
    assert len(runtime.scheduler.jobs) == 1


def test_native_schema_dump_restore_contains_drafts_and_cursor(storage, tmp_path):
    """Exercise the same native clients as the application's schema backup."""
    from ai_actuarial.postgres import run_postgres_dump, run_postgres_restore

    if not shutil.which("pg_dump") or not shutil.which("pg_restore"):
        pytest.skip("native PostgreSQL clients not installed")
    seed(storage, "a")
    before = service(storage).run(round_key="backup")
    schema = storage._conn.execute("SELECT current_schema()").fetchone()[0]
    assert schema.startswith("test_")
    dump = tmp_path / "article-backup.dump"
    run_postgres_dump(storage.database, dump, schema=schema)
    storage._conn.execute("DROP SCHEMA " + schema + " CASCADE")
    storage._conn.execute("CREATE SCHEMA " + schema)
    run_postgres_restore(storage.database, dump, schema=schema)
    assert (
        storage._conn.execute("SELECT receipt_json FROM article_interpretation_rounds").fetchone()[
            0
        ]
        == before
    )
    assert articles.read_interpretations(storage.database)[0]["reader_eligible"]


def test_orphan_queued_draft_after_crash_is_reclaimed(storage, monkeypatch):
    seed(storage, "a")
    generator = Generator()
    runner = service(storage, generator=generator)
    original = runner._receipt

    def crash(receipt):
        if receipt["slots"][0].get("interpretation_id"):
            raise KeyboardInterrupt()
        original(receipt)

    monkeypatch.setattr(runner, "_receipt", crash)
    with pytest.raises(KeyboardInterrupt):
        runner.run(round_key="orphan")
    assert not generator.calls
    assert (
        storage._conn.execute("SELECT status FROM article_interpretations").fetchone()[0]
        == "queued"
    )
    monkeypatch.setattr(runner, "_receipt", original)
    resumed = runner.run(round_key="orphan")
    assert resumed["status"] == "complete" and len(generator.calls) == 1
    assert storage._conn.execute("SELECT count(*) FROM article_interpretations").fetchone()[0] == 1


def test_provider_metadata_retained_without_prompt_or_secret():
    from ai_actuarial.chatbot.llm import LLMClient

    client = LLMClient.__new__(LLMClient)
    client.config = SimpleNamespace(llm_provider="deepseek")
    response_data = SimpleNamespace(
        id="response-id",
        usage=SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=6000,
            total_tokens=6100,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=5500),
        ),
    )
    client._log_response_metadata(
        response_data,
        model="deepseek-flash",
        finish_reason="length",
        classification="text",
        attempt=1,
        recovery=False,
        successful=True,
    )
    assert client.last_response_metadata == {
        "finish_reason": "length",
        "prompt_tokens": 100,
        "completion_tokens": 6000,
        "total_tokens": 6100,
        "reasoning_tokens": 5500,
    }


def test_declared_chat_model_limits_cannot_be_raised_by_article_settings(storage, monkeypatch):
    from ai_actuarial.ai_runtime import AIFunctionRuntime

    seed(storage, "a")
    runtime = AIFunctionRuntime(
        function_name="chatbot",
        provider="deepseek",
        model="fixture-model",
        configured=True,
        stable_credential_id="fixture-credential",
        raw_config={
            "model_context_tokens": 16000,
            "model_max_output_tokens": 2000,
            "max_tokens": 32,
        },
    )
    monkeypatch.setattr(articles, "resolve_ai_function_runtime", lambda *a, **k: runtime)
    runner = articles.ArticleInterpretationService(
        storage,
        resolver=Resolver(),
        config={
            "model_context_tokens": 999999,
            "model_max_output_tokens": 999999,
            "max_tokens": 999999,
        },
    )
    row, decisions = select_fixture_candidate(runner, "a")
    draft, actual_runtime = runner._prepare(
        row, "a", next(d["reason"] for d in decisions if d["selected"])
    )
    assert draft["coverage"]["context_tokens"] == 16000
    assert draft["coverage"]["max_output_tokens"] == 2000
    assert draft["coverage"]["generation_options"]["extra_body"] == {
        "thinking": {"type": "disabled"}
    }
    assert actual_runtime is runtime


@pytest.mark.parametrize("cap", [2000, 6000])
@pytest.mark.parametrize(
    "provider,model",
    [
        ("deepseek", "deepseek-flash"),
        ("qwen", "qwen-plus"),
        ("openai", "gpt-6"),
        ("openai", "gpt-5"),
    ],
)
def test_actual_async_sdk_request_reuses_chat_compatibility_kwargs(
    monkeypatch, cap, provider, model
):
    from unittest.mock import AsyncMock, Mock

    from ai_actuarial.chatbot.config import ChatbotConfig
    from ai_actuarial.chatbot.llm import LLMClient

    sdk = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(
                    return_value=SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                finish_reason="stop",
                                message=SimpleNamespace(content="{}", refusal=None),
                            )
                        ],
                        usage=SimpleNamespace(
                            prompt_tokens=100, completion_tokens=10, total_tokens=110
                        ),
                    )
                )
            )
        ),
        close=AsyncMock(),
        is_closed=lambda: True,
    )
    factory = Mock(return_value=sdk)
    monkeypatch.setattr(articles.openai, "AsyncOpenAI", factory)
    runtime = SimpleNamespace(
        provider=provider, model=model, api_key="fixture", base_url="https://api.example.test"
    )
    adapter = articles.ChatArticleGenerator(runtime, cap)
    messages = [{"role": "user", "content": "Return JSON"}]
    assert asyncio.run(adapter.generate(messages, deadline=time.monotonic() + 73)) == "{}"
    # Construct no sync transport: exercise the unchanged Chat method with just its config.
    chat = LLMClient.__new__(LLMClient)
    chat.config = ChatbotConfig(
        llm_provider=provider, model=model, api_key="fixture", _apply_env_defaults=False
    )
    expected = chat._completion_request_kwargs(
        messages=messages,
        model=model,
        temperature=0.0,
        max_tokens=cap,
        stream=False,
        **articles._request_options(provider),
    )
    assert sdk.chat.completions.create.call_args.kwargs == expected
    assert factory.call_args.kwargs["api_key"] == "fixture"
    assert factory.call_args.kwargs["base_url"] == runtime.base_url
    assert factory.call_args.kwargs["max_retries"] == 0
    assert 0 < factory.call_args.kwargs["timeout"] <= 73
    sdk.close.assert_awaited_once()
    assert adapter.last_call_metadata["finish_reason"] == "stop"
    assert adapter.last_call_metadata["owned_client_closed"]


@pytest.mark.parametrize(
    "target,source",
    [
        ("64142起", "64,142 reported cases"),
        ("687亿美元", "68.7 billion USD"),
        ("0", "0.0"),
        ("1.6倍", "1,6 fois supérieur"),
        ("2018年9月", "September 2018"),
        ("0.142%", "0,142%"),
        ("1e-3", "0.001"),
        ("123456789012345678901234567890亿美元", "12345678901234567890123456789 billion USD"),
    ],
)
def test_numeric_normalization_accepts_only_exact_explicit_equivalence(target, source):
    assert articles._quantities(target, strict=True).issubset(articles._quantities(source))


@pytest.mark.parametrize(
    "target,source",
    [
        ("64143起", "64,142 reported cases"),
        ("688亿美元", "68.7 billion USD"),
        ("68.7亿美元", "68.7 billion USD"),
        ("687亿人民币", "68.7 billion USD"),
        ("0.01", "0.0"),
        ("1.7倍", "1,6 fois supérieur"),
        ("2018年8月", "September 2018"),
        ("5月", "The method may improve accuracy."),
        ("0.14%", "0,142%"),
        ("3.8%", "-3.8%"),
        ("73%", "0.73 probability"),
        ("123456789012345678901234567891亿美元", "12345678901234567890123456789 billion USD"),
    ],
)
def test_numeric_normalization_rejects_near_miss_wrong_dimension_and_rounding(target, source):
    assert not articles._quantities(target, strict=True).issubset(articles._quantities(source))


def test_unsupported_numeric_format_remains_rejected():
    with pytest.raises(ValueError, match="unsupported_number_format"):
        articles._quantities("1.234,567", strict=True)
    with pytest.raises(ValueError, match="unsupported_number_format"):
        articles._quantities("7 亿欧元与万亿美元", strict=True)


@pytest.mark.parametrize(
    "target,source",
    [
        ("12年", "12 years"),
        ("12个月", "12 months"),
        ("12周", "12 weeks"),
        ("12天", "12 days"),
        ("12小时", "12 hours"),
        ("2022财年", "fiscal year 2022"),
        ("1,234", "1,234"),
    ],
)
def test_explicit_time_units_and_unchanged_ambiguous_spelling(target, source):
    assert articles._quantities(target, strict=True).issubset(articles._quantities(source))


@pytest.mark.parametrize(
    "target,source",
    [
        ("12个月", "12 years"),
        ("12年", "12 days"),
        ("12周", "12 hours"),
        ("12小时", "12 days"),
        ("12天", "12 months"),
        ("1234", "1,234"),
        ("1.234", "1,234"),
        ("1234 USD", "1,234 USD"),
        ("1234起", "1,234 expected cases"),
        ("10000欧元", "10000"),
    ],
)
def test_time_dimension_and_ambiguous_comma_do_not_get_guessed(target, source):
    assert not articles._quantities(target, strict=True).issubset(articles._quantities(source))


def test_current_registry_names_are_in_input_fingerprint_receipt_and_references(storage):
    seed(storage, "a")
    storage._conn.execute(
        "UPDATE canonical_sources SET name_zh=?,name_en=? WHERE source_key='a'",
        ("当前规范机构", "Current Registry Institution"),
    )
    generator = Generator()
    receipt = service(storage, generator=generator).run(round_key="source-names")
    source = {
        "source_key": "a",
        "name_zh": "当前规范机构",
        "name_en": "Current Registry Institution",
    }
    assert json.loads(generator.calls[0]["messages"][-1]["content"])["source"] == source
    slot = receipt["slots"][0]
    assert slot["source"] == source
    draft = articles.read_interpretations(storage.database)[0]
    assert draft["coverage"]["source"] == source and draft["references"]["source"] == source
    assert draft["canonical_source"] == source and "当前规范机构" in draft["body_markdown_zh"]
    assert slot["input_fingerprint"] == draft["input_fingerprint"]
    changed = {**draft["coverage"], "source": {**source, "name_zh": "另一个名字"}}
    assert (
        articles._hash(
            articles._json({"messages": generator.calls[0]["messages"], "coverage": changed})
        )
        != draft["input_fingerprint"]
    )
    storage._conn.execute(
        "UPDATE canonical_sources SET name_zh='更新后的名称' WHERE source_key='a'"
    )
    assert (
        articles.read_interpretations(storage.database)[0]["canonical_source"]["name_zh"]
        == "更新后的名称"
    )


@pytest.mark.parametrize("key,status", [("a", "retired"), ("pending", "active")])
def test_retired_and_pending_source_names_never_become_institution_fallback(storage, key, status):
    url = seed(storage, "a")
    if key == "pending":
        storage._conn.execute(
            "INSERT INTO canonical_sources VALUES ('pending','待确认','Pending','active',NULL,'{}'::jsonb)"
        )
    else:
        storage._conn.execute("UPDATE canonical_sources SET status='retired' WHERE source_key='a'")
    runner = service(storage)
    row = articles._load_file(storage._conn, url)
    with pytest.raises(ValueError, match="canonical_source_unavailable"):
        runner._prepare(row, key, "fixture")
    assert not articles._canonical_source(storage._conn, "pending")


def test_explicit_french_year_is_supported_without_guessing_counts():
    assert articles._quantities("2002年", strict=True).issubset(
        articles._quantities("introduit en 2002")
    )
    assert not articles._quantities("2003年", strict=True).issubset(
        articles._quantities("introduit en 2002")
    )
    assert ("year", articles.Decimal(2002)) not in articles._quantities("en 2002 cases")
    assert articles._quantities("12个月", strict=True).issubset(
        articles._quantities("12 mois d’ancienneté")
    )
    assert not articles._quantities("12年", strict=True).issubset(
        articles._quantities("12 mois d’ancienneté")
    )


def test_saved_cas_numeric_diagnostics_validate_with_narrow_parser_contexts():
    call_one = (
        "研究采用威斯康星地方政府财产保险基金的数据。该基金为州政府所有之外的市政建筑、学校、图书馆、车辆等地方政府财产提供保险。"
        "数据集包含2006至2010年的理赔作为训练集，样本量为4991；2011年的理赔作为测试集，样本量为1039。"
        "变量包括九个二元灾害类型变量、一个文本变量Description和一个连续变量Loss。"
    )
    call_two = "解读推断：这一问题的实质是把提示工程当作一种低成本的特征工程手段，用模型输出的语义标签替代人工编码，从而绕开标注瓶颈。"
    evidence = [
        {
            "id": f"E{index}",
            "quote": "The source describes the study without a numeric claim.",
            "section": "Introduction",
        }
        for index in range(1, 6)
    ] + [
        {
            "id": "E6",
            "quote": (
                "The dataset includes claims collected from 2006 to 2010 as a training set "
                "( = 4,991) and claims from 2011 as a test set ( = 1,039). 1 The dataset "
                "includes nine binary variables (Vandalism, Fire, Lightning, Wind, Hail, "
                "Vehicle, WaterNW, WaterW, and Misc), one text variable (Description), "
                "and a continuous variable (Loss)."
            ),
            "section": "3. DESCRIPTION OF THE DATA",
        },
        {
            "id": "E7",
            "quote": (
                "This section introduces prompt engineering, which plays an essential role when using pretrained LLMs to create features from text data. "
                "A prompt is an input provided to an LLM to produce the desired output. In other words, a prompt is a set of instructions an LLM uses to predict the desired results."
            ),
            "section": "4. PROMPT ENGINEERING",
        },
        {
            "id": "E8",
            "quote": (
                "In traditional supervised learning systems for text data, we develop a model to predict an output. "
                "The model parameters are learned by using a dataset that contains pairs of inputs and outputs. "
                "For many tasks, however, it is difficult to find large quantities of labeled data."
            ),
            "section": "4.1. PROMPT-BASED LEARNING",
        },
    ]
    value = {
        "title_zh": "保险研究资料与方法解读",
        "short_reason": "诊断用短文",
        "authors": [],
        "sections": [],
    }
    for index, role in enumerate(articles.SECTION_ROLES):
        paragraphs = [
            {
                "text": "研究材料说明其适用边界，实际应用仍需结合业务背景判断。",
                "kind": "source",
                "evidence_ids": [f"E{index + 1}"],
            }
        ]
        if index == 0:
            paragraphs.insert(0, {"text": call_one, "kind": "source", "evidence_ids": ["E6"]})
        if index == len(articles.SECTION_ROLES) - 1:
            paragraphs.append({"text": call_two, "kind": "inference", "evidence_ids": ["E7", "E8"]})
        value["sections"].append({"role": role, "heading": "研究解读", "paragraphs": paragraphs})
    coverage = {"evidence": evidence, "author_metadata": []}

    accepted = articles.validate_output(json.dumps(value, ensure_ascii=False), coverage)
    assert any(claim["text"] == call_one for claim in accepted["claims"])
    assert any(claim["text"] == call_two for claim in accepted["claims"])

    invalid_variants = (
        (call_one.replace("样本量为4991", "样本量为4992"), call_two),
        (call_one.replace("2011年", "2012年"), call_two),
        (call_one + "另有2元费用。", call_two),
        (call_one, call_two.replace("一种低成本", "只有一种低成本")),
        (call_one, call_two.replace("一种低成本", "两种低成本")),
    )
    for invalid_call_one, invalid_call_two in invalid_variants:
        changed = json.loads(json.dumps(value, ensure_ascii=False))
        changed["sections"][0]["paragraphs"][0]["text"] = invalid_call_one
        changed["sections"][-1]["paragraphs"][-1]["text"] = invalid_call_two
        result = articles.validate_output(json.dumps(changed, ensure_ascii=False), coverage)
        assert "unsupported_number" in result["content_warnings"]


def test_cas_quantity_context_fixes_keep_currency_counts_and_ambiguous_commas_strict():
    for binary_term in ("二元灾害类型变量", "二元分类变量", "二元特征", "二元模型"):
        assert articles._quantities("九个" + binary_term, strict=True) == {
            ("number", articles.Decimal(9))
        }
    for currency_term in ("二元", "二元货币", "2元"):
        assert articles._quantities(currency_term, strict=True) == {
            ("currency_unspecified", articles.Decimal(2))
        }
    assert articles._quantities("一种低成本手段", strict=True) == set()
    assert articles._quantities("只有一种手段", strict=True) == {("number", articles.Decimal(1))}
    assert articles._quantities("两种手段", strict=True) == {("number", articles.Decimal(2))}

    source_counts = articles._quantities(
        "training set ( = 4,991) and claims from 2011 as a test set ( = 1,039)", strict=True
    )
    assert source_counts == {
        ("number", articles.Decimal(4991)),
        ("year", articles.Decimal(2011)),
        ("number", articles.Decimal(1039)),
    }
    assert articles._quantities("2006至2010年", strict=True) == {
        ("year", articles.Decimal(2006)),
        ("year", articles.Decimal(2010)),
    }
    assert articles._quantities("from 2006 to 2010 as a training set", strict=True) == {
        ("year", articles.Decimal(2006)),
        ("year", articles.Decimal(2010)),
    }
    assert articles._quantities("from 2011 as a test set", strict=True) == {
        ("year", articles.Decimal(2011)),
    }
    assert articles._quantities(
        "The number of policies increased from 2006 to 2010", strict=True
    ) == {("number", articles.Decimal(2006)), ("number", articles.Decimal(2010))}
    assert articles._quantities("There were 2010 claims", strict=True) == {
        ("number", articles.Decimal(2010)),
    }
    assert articles._quantities("in a single year", strict=True) == {
        ("year", articles.Decimal(1)),
    }
    single_year = articles._quantities("in a single year", strict=True)
    assert not articles._quantities("in two years", strict=True).issubset(single_year)
    assert articles._quantities("in a single month", strict=True) == set()
    assert not articles._quantities("1 month", strict=True).issubset(single_year)

    assert articles._quantities("4,991", strict=True) == {("number:literal", "4,991")}
    assert not articles._quantities("4991", strict=True).issubset(
        articles._quantities("4,991", strict=True)
    )
    assert articles._quantities("12,34", strict=True) == {("number", articles.Decimal("12.34"))}
    assert not articles._quantities("1234", strict=True).issubset(
        articles._quantities("12,34", strict=True)
    )


def test_saved_som_numeric_diagnostics_have_narrow_decade_and_percent_range_equivalence():
    decade_paragraph = (
        "作者提出三条正在交汇的趋势：一是保险与金融领域三十年来积累的私有机器学习系统，"
        "包括遗传算法用于组合优化，以及较少为人所知的自组织映射；二是大型科技厂商提供的大语言模型；"
        "三是再保险业务向发展中市场扩张。作者以最古老的再保险合约——巨灾损失成数分保——作为案例。"
    )
    growth_paragraph = (
        "作者以马来西亚和印度尼西亚为例，指出该地区毛承保保费年增长5%至8%，"
        "市场扩张快、数据稀疏、历史经验有限，因此结构简单、定价透明的成数分保更具优势。"
    )
    source_decades = articles._quantities(
        "For three decades, specialists in insurance and finance have built machine learning systems.",
        strict=True,
    )
    source_growth = articles._quantities(
        "Two prescient cases in point are Malaysia and Indonesia with 5-to-8 percent annual growth in Gross Underwritten Premium.",
        strict=True,
    )
    assert articles._quantities(decade_paragraph, strict=True) == {("year", articles.Decimal(30))}
    assert articles._quantities(growth_paragraph, strict=True) == {
        ("percent", articles.Decimal(5)),
        ("percent", articles.Decimal(8)),
    }
    assert articles._quantities(decade_paragraph, strict=True).issubset(source_decades)
    assert articles._quantities(growth_paragraph, strict=True).issubset(source_growth)

    assert articles._quantities("For three decades", strict=True) == {
        ("year", articles.Decimal(30))
    }
    assert articles._quantities("3 decades", strict=True) == {("year", articles.Decimal(30))}
    assert articles._quantities("-3 decades", strict=True) == {("year", articles.Decimal(-30))}
    assert articles._quantities("2.0 decades", strict=True) == {("year", articles.Decimal("20.0"))}
    assert articles._quantities("三十年来", strict=True) == {("year", articles.Decimal(30))}
    assert articles._quantities("For three years", strict=True) == {("year", articles.Decimal(3))}
    assert not articles._quantities("三十年来", strict=True).issubset(
        articles._quantities("For three years", strict=True)
    )
    assert articles._quantities("In the 1980s", strict=True) == {("number", articles.Decimal(1980))}

    assert articles._quantities("5-to-8 percent annual growth", strict=True) == {
        ("percent", articles.Decimal(5)),
        ("percent", articles.Decimal(8)),
    }
    assert articles._quantities("5.0-to-8.0 percent", strict=True) == {
        ("percent", articles.Decimal("5.0")),
        ("percent", articles.Decimal("8.0")),
    }
    assert articles._quantities("5%至8%", strict=True) == articles._quantities(
        "5-to-8 percent", strict=True
    )
    assert articles._quantities("5.0%至8.0%", strict=True) == articles._quantities(
        "5.0-to-8.0 percent", strict=True
    )
    assert articles._quantities("5-to--8 percent", strict=True) == {
        ("number", articles.Decimal(5)),
        ("percent", articles.Decimal(-8)),
    }
    assert articles._quantities("5 to -8 percent", strict=True) == {
        ("number", articles.Decimal(5)),
        ("percent", articles.Decimal(-8)),
    }
    assert articles._quantities("-5% to 8%", strict=True) == {
        ("percent", articles.Decimal(-5)),
        ("percent", articles.Decimal(8)),
    }
    for changed_target in ("6%至8%", "5%至9%", "5至8", "5美元至8美元"):
        assert not articles._quantities(changed_target, strict=True).issubset(
            articles._quantities("5-to-8 percent", strict=True)
        )


@pytest.mark.parametrize("kind,label", [("example", "说明性例子"), ("inference", "解读推断")])
def test_supported_numeric_example_and_inference_are_allowed(kind, label):
    body = source_body().replace(
        "The experiment compares", "The experiment sets both flags to 1 and compares"
    )
    row = {"url": "https://a.example/x", "sha256": "a" * 64, "markdown_content": body}
    messages, coverage = articles.build_input(row, {}, {})
    value = json.loads(response(messages))
    paragraph = value["sections"][0]["paragraphs"][0]
    paragraph.update(kind=kind, text=f"{label}：沿用原文的标志取值1来说明这一机制。")
    assert (
        articles.validate_output(json.dumps(value, ensure_ascii=False), coverage)["claims"][0][
            "kind"
        ]
        == kind
    )
    paragraph["text"] = f"{label}：把标志改为2来说明这一机制。"
    assert (
        "unsupported_number"
        in articles.validate_output(json.dumps(value, ensure_ascii=False), coverage)[
            "content_warnings"
        ]
    )


@pytest.mark.parametrize(
    "text",
    [
        "第一阶段进行训练。",
        "第二阶段进行解释。",
        "二次验证后使用。",
        "第三部分讨论限制。",
        "第一次调用。",
    ],
)
def test_unsupported_chinese_numeric_ordinals_and_counts_are_warnings(text):
    row = {"url": "https://a.example/x", "sha256": "a" * 64, "markdown_content": source_body()}
    messages, coverage = articles.build_input(row, {}, {})
    value = json.loads(response(messages))
    value["sections"][0]["paragraphs"][0]["text"] = text
    assert (
        "unsupported_number"
        in articles.validate_output(json.dumps(value, ensure_ascii=False), coverage)[
            "content_warnings"
        ]
    )


@pytest.mark.parametrize(
    "text",
    [
        "一起判断并保持一致。",
        "统一口径，一方面核对数据，另一方面核对假设。",
        "一次性分类只是描述问题的形式。",
    ],
)
def test_non_counting_chinese_idioms_are_not_mistaken_for_numeric_claims(text):
    row = {"url": "https://a.example/x", "sha256": "a" * 64, "markdown_content": source_body()}
    messages, coverage = articles.build_input(row, {}, {})
    value = json.loads(response(messages))
    value["sections"][0]["paragraphs"][0]["text"] = text
    assert articles.validate_output(json.dumps(value, ensure_ascii=False), coverage)["claims"]


def test_article_deadline_failure_advances_to_next_source(storage, monkeypatch):
    for key in "abc":
        seed(storage, key)
    generator = Generator()
    runner = service(storage, generator=generator)
    prepare = runner._prepare

    def expired(*args):
        draft, runtime = prepare(*args)
        if draft["source_key"] == "a":
            draft["selection_started_at"] = "2000-01-01T00:00:00+00:00"
            runner._save(draft)
        return draft, runtime

    monkeypatch.setattr(runner, "_prepare", expired)
    receipt = runner.run(round_key="expired-round")
    assert receipt["status"] == "complete" and len(generator.calls) == 2
    assert [s["status"] for s in receipt["slots"]] == ["failed", "ready", "ready"]
    assert receipt["slots"][0]["advanced"]


def test_round_receipt_counts_new_calls_not_prior_manual_retry_calls(storage):
    seed(storage, "a")
    generator = Generator(output="bad JSON")
    runner = service(storage, generator=generator)
    first = runner.run(round_key="old-failure")
    assert first["provider_calls"] == 2
    runner.run(retry_id=first["slots"][0]["interpretation_id"])
    assert len(generator.calls) == 2
    runner.run(round_key="middle")
    result = runner.run(round_key="reconsider")
    assert result["provider_calls"] == 0 and len(generator.calls) == 2


def test_outer_attempt_count_keeps_metered_and_unmetered_receipts_distinct():
    assert articles._outer_attempt_count({"provider_calls": 6, "outer_attempts": 1}) == 6
    assert articles._outer_attempt_count({"provider_calls": 3}) == 3
    assert articles._outer_attempt_count({"provider_calls": None, "outer_attempts": 2}) == 2


def test_origin_round_budget_uses_metered_calls_and_codex_outer_attempts():
    runner = object.__new__(articles.ArticleInterpretationService)
    now = datetime.now(timezone.utc)
    runner.now = lambda: now
    budget = {
        "interpretation_ids": ["fixture-id"],
        "calls": 1,
        "provider_seconds": 0,
        "selection_started_at": None,
    }

    runner.generator = SimpleNamespace(runtime=SimpleNamespace(backend="chat-completions"))
    metered_receipt = {
        "status": "stopped",
        "started_at": now.isoformat(),
        "provider_calls": 6,
        "outer_attempts": 1,
    }
    assert (
        runner._content_budget_reason(budget, metered_receipt)
        == "content_origin_round_provider_calls_exhausted"
    )

    runner.generator = SimpleNamespace(runtime=SimpleNamespace(backend="codex-cli"))
    unmetered_receipt = {
        "status": "stopped",
        "started_at": now.isoformat(),
        "provider_calls": None,
        "outer_attempts": 6,
    }
    assert (
        runner._content_budget_reason(budget, unmetered_receipt)
        == "content_origin_round_outer_attempts_exhausted"
    )


def test_generation_attempt_resumes_queued_but_restarts_interrupted():
    runner = object.__new__(articles.ArticleInterpretationService)
    runner.now = lambda: datetime.now(timezone.utc)
    queued = {
        "attempt_id": "queued-attempt",
        "status": "queued",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "calls": [{"status": "failed"}],
    }
    draft = {"attempts": [queued], "selection_started_at": queued["started_at"]}

    assert runner._start_generation_attempt(draft, retry=True) is queued
    assert len(draft["attempts"]) == 1

    queued["status"] = "interrupted"
    resumed = runner._start_generation_attempt(draft, retry=True)
    assert resumed is not queued
    assert resumed["attempt_id"] != queued["attempt_id"]
    assert len(draft["attempts"]) == 2


def test_generation_retry_preserves_attempt_and_origin_round_accounting(storage):
    seed(storage, "a")
    stopped = [False]
    generator = Generator(output="invalid", on_call=lambda: stopped.__setitem__(0, True))
    runner = service(storage, generator=generator, stop_check=lambda: stopped[0])
    first = runner.run(round_key="partial-origin")
    identity = first["slots"][0]["interpretation_id"]
    assert first["status"] == "stopped" and first["provider_calls"] == 1
    stopped[0] = False
    generator.on_call = None
    retried = runner.run(retry_id=identity)["interpretation"]
    assert len(generator.calls) == 2 and len(retried["attempts"]) == 1
    origin = runner._origin_receipt(runner._content_budget(retried["content_key"]))
    assert origin["provider_calls"] == 2 and origin["status"] == "stopped"
    resumed = runner.run(round_key="ignored-while-unfinished")
    assert resumed["round_key"] == "partial-origin" and resumed["provider_calls"] == 2
    assert resumed["status"] == "complete"
    runner.run(retry_id=identity)
    assert len(generator.calls) == 2


def test_same_content_new_prompt_and_route_fingerprint_cannot_renew_budget(storage, monkeypatch):
    seed(storage, "a")
    generator = Generator(output="invalid")
    runner = service(storage, generator=generator)
    first = runner.run(round_key="original")
    old = runner._get(first["slots"][0]["interpretation_id"])
    # A different recipe and provider produce a new generation fingerprint, not new content.
    monkeypatch.setattr(articles, "PROMPT_VERSION", "article-interpretation-test-new")
    generator.runtime = SimpleNamespace(
        provider="other",
        model="other-model",
        stable_credential_id="other-route",
        base_url=None,
        raw_config={},
    )
    row, decisions = select_fixture_candidate(runner, "a")
    assert row is None and decisions[0]["reason"].startswith("content_")
    new, _ = runner._prepare(
        articles._load_file(storage._conn, old["file_url"]), "a", "manual fixture"
    )
    assert old["input_fingerprint"] != new["input_fingerprint"]
    assert old["content_key"] == new["content_key"]
    assert new["selection_started_at"] == old["selection_started_at"]
    assert new["origin_round_key"] == "original"
    result = runner._generate(new, round_deadline=runner.clock() + 900, origin_receipt=None)
    assert result["error"] == "budget_exhausted" and result["attempts"] == []
    assert len(generator.calls) == 2
    assert runner._content_budget(new["content_key"])["calls"] == 2


@pytest.mark.parametrize("exhaustion", ["selection", "round_time", "round_calls", "provider_time"])
def test_generation_retry_cannot_refresh_any_original_budget(storage, exhaustion):
    seed(storage, "a")
    stopped = [False]
    generator = Generator(output="invalid", on_call=lambda: stopped.__setitem__(0, True))
    runner = service(storage, generator=generator, stop_check=lambda: stopped[0])
    receipt = runner.run(round_key="strict-origin")
    identity = receipt["slots"][0]["interpretation_id"]
    draft = runner._get(identity)
    if exhaustion == "selection":
        draft["selection_started_at"] = (
            datetime.now(timezone.utc) - timedelta(seconds=241)
        ).isoformat()
    elif exhaustion == "round_time":
        receipt["started_at"] = (datetime.now(timezone.utc) - timedelta(seconds=901)).isoformat()
        runner._receipt(receipt)
    elif exhaustion == "round_calls":
        receipt["provider_calls"] = 6
        runner._receipt(receipt)
    else:
        draft["attempts"][0]["provider_seconds"] = 180
    runner._save(draft)
    before = runner._get(identity)["attempts"]
    stopped[0] = False
    result = runner.run(retry_id=identity)["interpretation"]
    assert result["error"] == "budget_exhausted" and len(generator.calls) == 1
    assert result["attempts"] == before


def test_provider_seconds_and_calls_accumulate_across_legacy_attempts(storage):
    seed(storage, "a")
    runner = service(storage)
    row, audit = select_fixture_candidate(runner, "a")
    draft, _ = runner._prepare(row, "a", next(d["reason"] for d in audit if d["selected"]))
    draft["attempts"] = [
        {
            "started_at": draft["selection_started_at"],
            "calls": [{"status": "failed"}],
            "provider_seconds": 89,
        },
        {
            "started_at": draft["selection_started_at"],
            "calls": [{"status": "failed"}],
            "provider_seconds": 90,
        },
    ]
    runner._save(draft)
    assert runner._content_budget(draft["content_key"])["provider_seconds"] == 179
    result = runner.run(retry_id=draft["interpretation_id"])["interpretation"]
    assert result["error"] == "budget_exhausted" and not runner.generator.calls
    assert len(result["attempts"]) == 2


def test_late_link_only_retry_has_independent_receipt_and_unchanged_generation(storage):
    seed(storage, "a")
    generator, resolver = Generator(), Resolver(fail=True)
    runner = service(storage, generator=generator, resolver=resolver)
    original = runner.run(round_key="link-origin")
    identity = original["slots"][0]["interpretation_id"]
    before = runner._get(identity)
    origin_before = runner._origin_receipt(runner._content_budget(before["content_key"]))
    resolver.fail = False
    late = service(
        storage,
        generator=generator,
        resolver=resolver,
        now=lambda: datetime.now(timezone.utc) + timedelta(days=2),
    )
    result = late.run(retry_id=identity)
    after, receipt = result["interpretation"], result["retry_receipt"]
    assert after["status"] == "ready" and len(generator.calls) == 1
    assert after["attempts"] == before["attempts"]
    assert after["generated_at"] == before["generated_at"]
    assert after["claims"] == before["claims"]
    assert receipt["receipt_type"] == "link_validation"
    assert receipt["provider_calls"] == receipt["provider_seconds"] == 0
    assert late._origin_receipt(late._content_budget(before["content_key"])) == origin_before
    saved = storage._conn.execute(
        "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key=?",
        (receipt["round_key"],),
    ).fetchone()[0]
    assert saved == receipt
    assert (
        late.run(round_key="following-generation-round")["round_key"]
        == "following-generation-round"
    )


def test_api_different_client_round_keys_reuse_same_shanghai_day(storage, tmp_path, monkeypatch):
    from ai_actuarial.task_runtime import NativeTaskRuntime
    from tests.test_fastapi_ops_read_endpoints import _build_test_client

    for key in "abcdef":
        seed(storage, key)
    client, app, auth = _build_test_client(tmp_path, monkeypatch, require_auth=False)
    generator = Generator()
    runtime = NativeTaskRuntime(
        ready_data_database=storage.database,
        data_root=tmp_path,
        article_interpretation_generator=generator,
        article_interpretation_resolver=Resolver(),
    )
    runtime._site_config_override = {"paths": {"download_dir": str(tmp_path)}}
    app.state.native_task_runtime = runtime
    app.state.start_background_task = runtime.start_background_task
    for key, zone in [("client-one", "Pacific/Honolulu"), ("client-two", "Asia/Tokyo")]:
        result = client.post(
            "/api/collections/run",
            json={
                "type": "article_interpretation",
                "round_key": key,
                "timezone": zone,
            },
            headers={"X-Auth-Token": str(auth["admin_token"])},
        )
        assert result.status_code == 200, result.text
        deadline = time.monotonic() + 10
        while runtime.active_tasks and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not runtime.active_tasks
    rows = storage._conn.execute(
        "SELECT round_key,receipt_json FROM article_interpretation_rounds"
    ).fetchall()
    assert len(rows) == 1 and len(generator.calls) == 3
    assert (
        rows[0][0]
        == datetime.now(timezone.utc)
        .astimezone(articles.ZoneInfo("Asia/Shanghai"))
        .date()
        .isoformat()
    )
    assert rows[0][1]["timezone"] == "Asia/Shanghai" and rows[0][1]["provider_calls"] == 3


def test_completed_round_generation_retry_cannot_reopen_generation_budget(storage):
    seed(storage, "a")
    generator = Generator(error=TimeoutError("fixture transport"))
    runner = service(storage, generator=generator)
    first = runner.run(round_key="completed-origin")
    assert first["status"] == "complete" and first["provider_calls"] == 1
    identity = first["slots"][0]["interpretation_id"]
    generator.error = None
    retried = runner.run(retry_id=identity)["interpretation"]
    origin = runner._origin_receipt(runner._content_budget(retried["content_key"]))
    assert retried["error"] == "budget_exhausted" and len(generator.calls) == 1
    assert origin["status"] == "complete" and origin["provider_calls"] == 1
    assert origin["slots"] == first["slots"]  # Historical selection/cursor is not reopened.
    assert origin["generation_retries"][-1]["status"] == "failed"
    assert len(retried["attempts"]) == 1 and len(retried["attempts"][0]["calls"]) == 1


def test_partial_provider_seconds_limit_lowers_retry_timeout(storage):
    seed(storage, "a")
    stopped = [False]
    clock = [0.0]
    generator = Generator(output="invalid", on_call=lambda: stopped.__setitem__(0, True))
    runner = service(
        storage, generator=generator, stop_check=lambda: stopped[0], clock=lambda: clock[0]
    )
    first = runner.run(round_key="seconds-origin")
    identity = first["slots"][0]["interpretation_id"]
    draft = runner._get(identity)
    draft["attempts"][0]["provider_seconds"] = 179
    runner._save(draft)
    stopped[0] = False
    generator.on_call = lambda: clock.__setitem__(0, clock[0] + 1)
    runner.run(retry_id=identity)
    assert len(generator.calls) == 2 and generator.calls[-1]["timeout_seconds"] == pytest.approx(
        1, abs=0.05
    )
    assert runner._content_budget(draft["content_key"])["provider_seconds"] == 180
    runner.run(retry_id=identity)
    assert len(generator.calls) == 2


def test_generation_deadline_includes_output_validation(storage, monkeypatch):
    seed(storage, "a")
    clock = [0.0]
    validator = articles.validate_output

    def delayed(*args):
        result = validator(*args)
        clock[0] = 241
        return result

    monkeypatch.setattr(articles, "validate_output", delayed)
    generator, resolver = Generator(), Resolver()
    runner = service(storage, generator=generator, resolver=resolver, clock=lambda: clock[0])
    result = runner.run(round_key="parse-deadline")
    draft = runner._get(result["slots"][0]["interpretation_id"])
    assert draft["error"] == "timeout" and not draft["body_markdown_zh"]
    assert len(generator.calls) == 1 and not resolver.calls


def test_late_link_only_deadline_does_not_touch_origin_or_provider(storage):
    seed(storage, "a")
    clock = [0.0]
    runner = service(storage, resolver=Resolver(fail=True), clock=lambda: clock[0])
    first = runner.run(round_key="bounded-link-origin")
    identity = first["slots"][0]["interpretation_id"]
    before = runner._get(identity)

    class SlowResolver(Resolver):
        def resolve(self, identity, *, timeout_seconds):
            assert timeout_seconds <= 5
            clock[0] += 241
            return super().resolve(identity, timeout_seconds=timeout_seconds)

    runner.resolver = SlowResolver()
    result = runner.run(retry_id=identity)
    assert result["retry_receipt"]["status"] == "failed"
    assert result["interpretation"]["status"] == "failed"
    assert result["interpretation"]["attempts"] == before["attempts"]
    assert result["retry_receipt"]["provider_calls"] == 0
    assert runner._origin_receipt(runner._content_budget(before["content_key"])) == first


@pytest.mark.parametrize("limit", ["calls", "provider_seconds", "selection_deadline"])
def test_article_local_budget_failure_does_not_starve_following_sources(
    storage, monkeypatch, limit
):
    for key in "abc":
        seed(storage, key)
    generator = Generator()
    runner = service(storage, generator=generator)
    prepare = runner._prepare

    def limited(*args):
        draft, runtime = prepare(*args)
        if draft["source_key"] == "a":
            if limit == "selection_deadline":
                draft["selection_started_at"] = "2000-01-01T00:00:00+00:00"
            else:
                draft["attempts"] = [
                    {
                        "started_at": draft["selection_started_at"],
                        "calls": [{"status": "failed"}] * (2 if limit == "calls" else 1),
                        "provider_seconds": 180 if limit == "provider_seconds" else 1,
                    }
                ]
            runner._save(draft)
        return draft, runtime

    monkeypatch.setattr(runner, "_prepare", limited)
    result = runner.run(round_key="local-" + limit)
    assert result["status"] == "complete"
    assert [slot["status"] for slot in result["slots"]] == ["failed", "ready", "ready"]
    assert len(generator.calls) == 2 and result["provider_calls"] == 2
    assert all(slot["advanced"] for slot in result["slots"])


@pytest.mark.parametrize("limit", ["round_calls", "round_seconds"])
def test_round_budget_exhaustion_starts_no_following_slot(storage, limit):
    seed(storage, "a")
    runner = service(storage)
    receipt = {
        "round_key": "global-" + limit,
        "status": "stopped",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": 900 if limit == "round_seconds" else 0,
        "provider_calls": 6 if limit == "round_calls" else 0,
        "slots": [{"source_key": key, "status": "queued", "decisions": []} for key in "abc"],
    }
    storage._conn.execute(
        "INSERT INTO article_interpretation_rounds(round_key,receipt_json) VALUES (?,?::jsonb)",
        (receipt["round_key"], articles._json(receipt)),
    )
    result = runner.run(round_key="unused")
    assert result["status"] == "budget_exhausted" and not runner.generator.calls
    assert all(slot["status"] == "queued" for slot in result["slots"])


def test_genuine_new_content_version_gets_its_own_budget(storage):
    url = seed(storage, "a")
    generator = Generator(output="invalid")
    runner = service(storage, generator=generator)
    first = runner.run(round_key="old-content")
    old = runner._get(first["slots"][0]["interpretation_id"])
    body = source_body("genuinely revised")
    digest = articles._hash(body)
    storage._conn.execute("UPDATE files SET sha256=? WHERE url=?", (digest, url))
    storage._conn.execute(
        "UPDATE catalog_items SET sha256=?,markdown_content=? WHERE file_url=?", (digest, body, url)
    )
    row, audit = select_fixture_candidate(runner, "a")
    new, _ = runner._prepare(row, "a", next(d["reason"] for d in audit if d["selected"]))
    assert new["content_key"] != old["content_key"] and new["origin_round_key"] is None
    generator.output = None
    result = runner._generate(new, round_deadline=runner.clock() + 900, origin_receipt=None)
    assert result["status"] == "ready" and len(generator.calls) == 3
    assert runner._content_budget(old["content_key"])["calls"] == 2
    assert runner._content_budget(new["content_key"])["calls"] == 1


def test_new_fingerprint_cannot_reopen_completed_origin_round(storage, monkeypatch):
    seed(storage, "a")
    generator = Generator(error=TimeoutError("first call failed"))
    runner = service(storage, generator=generator)
    old_round = runner.run(round_key="previous-recipe")
    old = runner._get(old_round["slots"][0]["interpretation_id"])
    assert old_round["provider_calls"] == 1
    monkeypatch.setattr(articles, "PROMPT_VERSION", "article-interpretation-changed-recipe")
    storage._conn.execute("UPDATE article_interpretation_state SET last_source_key='g'")
    generator.error = None
    current = runner.run(round_key="current-recipe")
    assert current["slots"][0]["status"] == "skipped"
    assert current["slots"][0]["decisions"][0]["reason"] == "content_origin_round_closed"
    new, _ = runner._prepare(
        articles._load_file(storage._conn, old["file_url"]), "a", "manual fixture"
    )
    new = runner._generate(new, round_deadline=runner.clock() + 900, origin_receipt=None)
    assert new["input_fingerprint"] != old["input_fingerprint"]
    assert new["selection_started_at"] == old["selection_started_at"]
    assert new["origin_round_key"] == "previous-recipe"
    assert new["error"] == "budget_exhausted" and len(generator.calls) == 1
    assert current["status"] == "complete" and current["provider_calls"] == 0
    assert current["slots"][0]["advanced"]
    assert runner._origin_receipt(runner._content_budget(new["content_key"]))["provider_calls"] == 1
    assert runner.run(round_key="current-recipe")["provider_calls"] == 0


def test_citation_section_author_dot_year_is_supported_as_year_only_in_context():
    citation = "CAS. 2026. *The CAS AI Primer*. 2nd ed."
    supported = articles._quantities(citation, source_section="Recommended Citation:")
    assert articles._quantities("2026年第2版", strict=True).issubset(supported)
    assert not articles._quantities("2025年第2版", strict=True).issubset(supported)
    assert ("year", articles.Decimal(2026)) not in articles._quantities(citation)
    assert ("year", articles.Decimal(2026)) not in articles._quantities(
        citation, source_section="Study of citation counts"
    )


@pytest.mark.parametrize(
    "text,section",
    [
        ("The model processed 2026 claims.", "Recommended Citation:"),
        ("CAS. 2026 cases. A study.", "References"),
        ("CAS. 2026. A study.", "Results"),
        ("CAS. 2,026. A study.", "Recommended Citation:"),
        ("CAS. 2026.5. A study.", "Recommended Citation:"),
    ],
)
def test_citation_year_does_not_reclassify_counts_units_or_ambiguous_numbers(text, section):
    assert ("year", articles.Decimal(2026)) not in articles._quantities(
        text, source_section=section
    )


@pytest.mark.parametrize("year,accepted", [(2026, True), (2025, False)])
def test_output_citation_year_support_and_wrong_year_rejection(year, accepted):
    row = {"url": "https://a.example/x", "sha256": "a" * 64, "markdown_content": source_body()}
    messages, coverage = articles.build_input(row, {}, {})
    citation = coverage["evidence"][0]
    citation.update(
        quote="CAS. 2026. *The CAS AI Primer*. 2nd ed.", section="Recommended Citation:"
    )
    value = json.loads(response(messages))
    value["sections"][0]["paragraphs"][0]["text"] = f"该文的推荐引用注明{year}年第2版。"
    if accepted:
        assert articles.validate_output(json.dumps(value, ensure_ascii=False), coverage)["claims"]
    else:
        assert (
            "unsupported_number"
            in articles.validate_output(json.dumps(value, ensure_ascii=False), coverage)[
                "content_warnings"
            ]
        )


def test_citation_label_does_not_promote_other_evidence_four_digit_counts_to_years():
    row = {"url": "https://a.example/x", "sha256": "a" * 64, "markdown_content": source_body()}
    messages, coverage = articles.build_input(row, {}, {})
    coverage["evidence"][0].update(quote="CAS. 2026. *A study*.", section="Recommended Citation:")
    coverage["evidence"][1].update(quote="Claims. 2025. Observations.", section="Results")
    value = json.loads(response(messages))
    value["sections"][0]["paragraphs"][0].update(
        text="原文是在2025年发布。",
        evidence_ids=[coverage["evidence"][0]["id"], coverage["evidence"][1]["id"]],
    )
    assert (
        "unsupported_number"
        in articles.validate_output(json.dumps(value, ensure_ascii=False), coverage)[
            "content_warnings"
        ]
    )


def test_prompt_v8_allows_source_supported_numerals_and_explicit_authors(monkeypatch):
    assert articles.PROMPT_VERSION == "article-interpretation-v8-numeric-feedback-reserve"
    assert "精确数字优先使用Arabic digits" in articles.PROMPT
    assert "不要仅靠自己数列举项推导精确总数" in articles.PROMPT
    assert "不得编成精确金额" in articles.PROMPT
    assert "author_metadata" in articles.PROMPT and "不能补充、删减或从正文推测" in articles.PROMPT
    row = {"url": "https://a.example/x", "sha256": "a" * 64, "markdown_content": source_body()}
    current_messages, current_coverage = articles.build_input(row, {}, {})
    with monkeypatch.context() as prior:
        prior.setattr(articles, "PROMPT_VERSION", "article-interpretation-v5")
        prior.setattr(articles, "PROMPT", "所有数值都用Arabic digits。")
        old_messages, old_coverage = articles.build_input(row, {}, {})
    assert (
        current_coverage["prompt_version"] == "article-interpretation-v8-numeric-feedback-reserve"
    )
    assert old_coverage["prompt_version"] == "article-interpretation-v5"
    assert articles._hash(
        articles._json({"messages": current_messages, "coverage": current_coverage})
    ) != articles._hash(articles._json({"messages": old_messages, "coverage": old_coverage}))


def test_v8_prompt_version_is_persisted_in_draft_and_slot_receipt(storage):
    seed(storage, "a")
    runner = service(storage)
    receipt = runner.run(round_key="v8-recipe-fixture")
    slot = receipt["slots"][0]
    draft = runner._get(slot["interpretation_id"])
    assert (
        slot["prompt_version"]
        == draft["prompt_version"]
        == draft["coverage"]["prompt_version"]
        == "article-interpretation-v8-numeric-feedback-reserve"
    )
    assert slot["input_fingerprint"] == draft["input_fingerprint"]
    assert receipt["provider_calls"] == 1


@pytest.mark.parametrize(
    "text,error",
    [
        ("原文提出四个层级。", None),
        ("原文提出5个层级。", "unsupported_number"),
        ("原文提出4个层级。", None),
    ],
)
def test_english_four_levels_supports_equivalent_chinese_and_exact_arabic_counts(text, error):
    row = {"url": "https://a.example/x", "sha256": "a" * 64, "markdown_content": source_body()}
    messages, coverage = articles.build_input(row, {}, {})
    coverage["evidence"][0]["quote"] = "The approach describes four levels."
    value = json.loads(response(messages))
    value["sections"][0]["paragraphs"][0]["text"] = text
    if error:
        assert (
            error
            in articles.validate_output(json.dumps(value, ensure_ascii=False), coverage)[
                "content_warnings"
            ]
        )
    else:
        assert articles.validate_output(json.dumps(value, ensure_ascii=False), coverage)["claims"]


@pytest.mark.parametrize(
    "target,source",
    [
        ("数十亿美元", "billions of dollars worldwide each year"),
        ("两种", "There are two main flavors"),
        ("第一步", "an important first step"),
        ("第1步", "the first step"),
        ("4种", "four different binning methods"),
        ("1维", "one-dimensional decision boundary"),
        ("4个", "four different datasets"),
        ("5个", "five financial ratios"),
        ("四个", "four levels"),
        ("十二个月", "12 months"),
        ("百分之二点五", "2.5%"),
        ("二点五亿美元", "250 million USD"),
        ("19个", "19 variables"),
        ("第1层", "Level 1: vendor products"),
    ],
)
def test_source_supported_chinese_numerals_and_english_words(target, source):
    claim = articles._quantities(target, strict=True)
    assert claim and claim.issubset(articles._quantities(source))


@pytest.mark.parametrize(
    "target,source",
    [
        ("三种", "two main flavors"),
        ("第二步", "an important first step"),
        ("第一年", "an important first step"),
        ("第一步", "one available model"),
        ("只有一个模型", "The model is useful."),
        ("数十亿欧元", "billions of dollars"),
        ("数十亿美元", "hundreds of billions of dollars"),
        ("数十亿美元", "tens of billions of dollars"),
        ("数亿元", "billions of dollars"),
        ("数百万美元", "billions of dollars"),
        ("数百亿美元", "billions of dollars"),
        ("十亿美元", "billions of dollars"),
        ("二十亿美元", "billions of dollars"),
        ("10 billion USD", "billions of dollars"),
        ("三种", "no numeric evidence"),
        ("十三种", "thirteen flavors"),
        ("两个月", "two years"),
        ("百分之二点五", "2.6%"),
        ("二点五亿欧元", "250 million USD"),
    ],
)
def test_source_supported_numerals_reject_wrong_value_unit_scale_and_precision(target, source):
    claim = articles._quantities(target, strict=True)
    assert claim and not claim.issubset(articles._quantities(source))


def test_indefinite_one_does_not_invent_numeric_claim_but_explicit_one_does():
    assert articles._quantities("原文的一个核心立场是部分依赖机器学习。", strict=True) == set()
    assert articles._quantities("只有一个模型", strict=True) == {("number", articles.Decimal(1))}
    assert articles._quantities("唯一一个模型", strict=True) == {("number", articles.Decimal(1))}


def test_saved_primer_agent_paragraphs_ignore_lexical_next_step_only():
    e16 = (
        "A large language model (LLM) on its own is a sophisticated text processor. "
        "An AI agent is something more: It is an LLM equipped with a goal, a set of tools, "
        "relevant context, and a feedback loop that allows it to observe results and decide "
        "what to do next."
    )
    e17 = (
        "Traditional automation handles the deterministic parts of actuarial work well: "
        "data transformation, triangle calculation, and exhibit formatting. What it handles "
        "less gracefully is the investigative layer: interpreting inconsistent inputs, "
        "flagging anomalies that warrant a different method, deciding which of several "
        "approved approaches applies under current conditions, or drafting a narrative "
        "that reflects what was found."
    )
    saved_call_1 = (
        "原文区分了语言模型与代理：单独的大语言模型只是复杂的文本处理器，而AI代理在此基础上拥有目标、"
        "工具、相关上下文与反馈回路，能观察结果并决定下一步。传统自动化擅长确定性环节，如数据转换、"
        "三角形计算与表格排版；较难处理的是调查层，例如解释不一致的输入、标记需要换方法的异常、"
        "在若干已批准方法中选择适用者，或撰写反映发现过程的叙述。"
    )
    saved_call_2 = (
        "指南区分了语言模型与代理：单独的大语言模型只是复杂的文本处理器，而AI代理在此基础上拥有目标、"
        "一组工具、相关上下文以及反馈回路，能够观察结果并决定下一步。"
    )
    evidence_quantities = articles._quantities(e16 + "\n" + e17, strict=True)
    assert evidence_quantities == set()
    assert articles._quantities(saved_call_1, strict=True).issubset(evidence_quantities)
    assert articles._quantities(saved_call_2, strict=True).issubset(evidence_quantities)
    assert articles._quantities("下一步", strict=True) == set()
    assert articles._quantities("一组工具", strict=True) == set()
    assert articles._quantities("不一致的输入", strict=True) == set()
    assert articles._quantities("一个工具", strict=True) == set()
    assert articles._quantities("仅有一个工具", strict=True) == {("number", articles.Decimal(1))}
    assert articles._quantities("一步", strict=True) == {("number", articles.Decimal(1))}
    assert articles._quantities("只有一步", strict=True) == {("number", articles.Decimal(1))}
    assert articles._quantities("下两步", strict=True) == {("number", articles.Decimal(2))}
    assert articles._quantities("第一步", strict=True) == {("ordinal:step", articles.Decimal(1))}
    assert articles._quantities("第1步", strict=True) == {("ordinal:step", articles.Decimal(1))}

    text = "决定下一步，随后观察3个样本。"
    occurrences = []
    assert articles._quantities(text, strict=True, occurrences=occurrences) == {
        ("number", articles.Decimal(3))
    }
    start, end, *_ = occurrences[0]
    assert text[start:end] == "3个"


@pytest.mark.parametrize("text", ["二三种", "一百二种", "数万亿美元"])
def test_unrecognized_or_ambiguous_chinese_quantity_shapes_fail_closed(text):
    with pytest.raises(ValueError, match="unsupported_number_format"):
        articles._quantities(text, strict=True)


def test_vague_billion_support_never_contains_an_exact_money_point():
    supported = articles._quantities("billions of dollars")
    assert supported == {("USD:scale", "billion")}
    assert articles._quantities("数十亿美元", strict=True) == supported


@pytest.mark.parametrize(
    "text", ["thirteen flavors", "trillions of dollars", "one hundred cases", "one million USD"]
)
def test_unknown_english_numeric_claim_shapes_fail_closed(text):
    with pytest.raises(ValueError, match="unsupported_number_format"):
        articles._quantities(text, strict=True)
    assert ("number", articles.Decimal(1)) not in articles._quantities(text)


def test_chinese_vague_currency_codes_preserve_currency_dimension():
    assert articles._quantities("数十亿USD", strict=True) == articles._quantities(
        "billions of dollars"
    )
    assert not articles._quantities("数十亿EUR", strict=True).issubset(
        articles._quantities("billions of dollars")
    )


@pytest.mark.parametrize(
    "limit", ["calls", "provider_seconds", "selection_deadline", "origin_closed"]
)
def test_exhausted_candidate_advances_to_next_article_without_new_budget(storage, limit):
    first_url = seed(storage, "a", url="https://a.example/a1.pdf", body=source_body("first"))
    second_url = seed(storage, "a", url="https://a.example/a2.pdf", body=source_body("second"))
    generator = Generator()
    runner = service(storage, generator=generator)
    first, _ = runner._prepare(articles._load_file(storage._conn, first_url), "a", "fixture")
    if limit in {"calls", "provider_seconds"}:
        first["attempts"] = [
            {
                "started_at": first["selection_started_at"],
                "calls": [{"status": "failed"}, {"status": "failed"}],
                "provider_seconds": 180 if limit == "provider_seconds" else 10,
            }
        ]
    elif limit == "selection_deadline":
        first["selection_started_at"] = "2000-01-01T00:00:00+00:00"
    else:
        first["origin_round_key"] = "finished-origin"
        receipt = {
            "round_key": "finished-origin",
            "status": "complete",
            "provider_calls": 0,
            "elapsed_seconds": 0,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "slots": [],
        }
        storage._conn.execute(
            "INSERT INTO article_interpretation_rounds(round_key,receipt_json) VALUES (?,?::jsonb)",
            (receipt["round_key"], articles._json(receipt)),
        )
    first.update(status="failed", error="fixture_failure")
    runner._save(first)
    before = runner._content_budget(first["content_key"])
    # A Registry/prompt-input change cannot make this consumed content selectable again.
    storage._conn.execute(
        "UPDATE canonical_sources SET name_zh='更新的规范来源名' WHERE source_key='a'"
    )
    selected, decisions = select_fixture_candidate(runner, "a")
    print(
        json.dumps(
            {
                "limit": limit,
                "selected_url": selected["url"] if selected else None,
                "expected_url": second_url,
                "prior_budget": before,
                "provider_calls": len(generator.calls),
                "decisions": decisions,
            },
            ensure_ascii=False,
        )
    )
    assert selected["url"] == second_url
    assert decisions[0]["selected"] is False
    assert decisions[0]["reason"].startswith("content_")
    assert runner._content_budget(first["content_key"]) == before
    retried, _ = runner._prepare(articles._load_file(storage._conn, first_url), "a", "fixture")
    assert retried["input_fingerprint"] != first["input_fingerprint"]
    result = runner._generate(retried, round_deadline=runner.clock() + 900, origin_receipt=None)
    assert result["error"] == "budget_exhausted" and not generator.calls
    after = runner._content_budget(first["content_key"])
    for field in ("calls", "provider_seconds", "selection_started_at", "origin_round_key"):
        assert after[field] == before[field]


def test_slash_date_evidence_supports_chinese_date_claim_only_when_present():
    evidence = [
        {
            "id": f"E{index}",
            "quote": (
                "Joint Regional Seminar date: 2018/7/25"
                if index == 1
                else "The paper describes its research method and limitations."
            ),
            "section": "Seminar" if index == 1 else "Method",
        }
        for index in range(1, 7)
    ]
    date_claim = {
        "text": "研讨会日期为2018年7月25日。",
        "kind": "source",
        "evidence_ids": ["E1"],
    }
    value = {
        "title_zh": "研究方法与应用边界",
        "short_reason": "日期校验 fixture",
        "authors": [],
        "sections": [
            {
                "role": role,
                "heading": "研究解读",
                "paragraphs": [
                    (
                        date_claim
                        if index == 0
                        else {
                            "text": "研究资料说明方法的适用边界。",
                            "kind": "source",
                            "evidence_ids": [f"E{index + 1}"],
                        }
                    )
                ],
            }
            for index, role in enumerate(articles.SECTION_ROLES)
        ],
    }
    value["sections"][-1]["paragraphs"].append(
        {
            "text": "实际应用需结合业务背景判断。",
            "kind": "source",
            "evidence_ids": ["E6"],
        }
    )

    accepted = articles.validate_output(
        json.dumps(value, ensure_ascii=False), {"evidence": evidence}
    )
    assert any(claim["text"] == date_claim["text"] for claim in accepted["claims"])

    unsupported = [dict(item) for item in evidence]
    unsupported[0] = {**unsupported[0], "quote": "Joint Regional Seminar"}
    assert (
        "unsupported_number"
        in articles.validate_output(
            json.dumps(value, ensure_ascii=False), {"evidence": unsupported}
        )["content_warnings"]
    )


def test_codex_adapter_uses_supported_ephemeral_readonly_request(monkeypatch):
    monkeypatch.setenv("CODEX_HOME", "fixture-codex-home")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-secret")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture-secret")
    monkeypatch.setenv("DATABASE_URL", "fixture-secret")
    monkeypatch.setenv("SSH_AUTH_SOCK", "fixture-secret")
    runtime = _codex_test_runtime()
    calls = []
    output = '{"title_zh":"fixture"}'

    class FakeProcess:
        pid = 123
        returncode = 0

        async def communicate(self, prompt):
            calls[-1]["prompt"] = prompt.decode("utf-8")
            output_index = calls[-1]["arguments"].index("--output-last-message") + 1
            Path(calls[-1]["arguments"][output_index]).write_text(output, encoding="utf-8")

        async def wait(self):
            return self.returncode

    async def process_factory(*arguments, **options):
        calls.append({"arguments": list(arguments), "options": options})
        return FakeProcess()

    generator = articles.CodexArticleGenerator(runtime, ("codex",), process_factory=process_factory)
    result = articles._call_article_with_deadline(
        generator,
        [
            {"role": "system", "content": "system fixture"},
            {"role": "user", "content": "body fixture"},
        ],
        time.monotonic() + 10,
    )

    arguments = calls[0]["arguments"]
    assert result == output
    assert arguments.index("--ask-for-approval") < arguments.index("exec")
    assert arguments[arguments.index("--ask-for-approval") + 1] == "never"
    assert "-" not in arguments
    assert "--ephemeral" in arguments
    assert "--ignore-user-config" in arguments
    assert "--ignore-rules" in arguments
    assert arguments[arguments.index("--sandbox") + 1] == "read-only"
    assert arguments[arguments.index("features.shell_tool=false") - 1] == "-c"
    for feature in articles.CODEX_DISABLED_TOOL_FEATURES:
        assert any(
            arguments[index : index + 2] == ["--disable", feature]
            for index in range(arguments.index("exec"), len(arguments) - 1)
        )
    assert "--enable" not in arguments
    assert arguments[arguments.index("--cd") + 1] == calls[0]["options"]["cwd"]
    assert arguments[arguments.index("--model") + 1] == "gpt-6-luna"
    assert 'model_reasoning_effort="high"' in arguments
    assert "--no-daemon" not in arguments
    assert not any("max-turn" in arg or "max-request" in arg for arg in arguments)
    assert calls[0]["options"]["stdout"] is articles.asyncio.subprocess.DEVNULL
    assert calls[0]["options"]["stderr"] is articles.asyncio.subprocess.DEVNULL
    process_env = calls[0]["options"]["env"]
    assert process_env["CODEX_HOME"] == "fixture-codex-home"
    assert set(process_env) <= CODEX_ENVIRONMENT_KEYS
    assert not {
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "DATABASE_URL",
        "SSH_AUTH_SOCK",
    }.intersection(process_env)
    assert b"body fixture" in calls[0]["prompt"].encode("utf-8")
    assert generator.last_call_metadata["outer_attempts"] == 1
    assert generator.last_call_metadata["internal_provider_requests"] == "unknown/unmetered"


@pytest.mark.parametrize(
    ("available", "expected", "powershell_output"),
    [
        (
            {
                "codex.exe": r"C:\tools\codex.exe",
                "codex.cmd": r"C:\tools\codex.cmd",
                "powershell.exe": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            },
            (r"C:\tools\codex.exe",),
            None,
        ),
        (
            {
                "codex.cmd": r"C:\tools\codex.cmd",
                "powershell.exe": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            },
            (r"C:\tools\codex.cmd",),
            None,
        ),
        (
            {"powershell.exe": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"},
            (
                r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                r"C:\tools\codex.ps1",
            ),
            r"C:\tools\codex.ps1",
        ),
    ],
)
def test_windows_codex_command_prefix_fallbacks(
    monkeypatch, available, expected, powershell_output
):
    monkeypatch.setattr(articles, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(articles.shutil, "which", lambda name: available.get(name))
    calls = []

    def run(command, **_options):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout=powershell_output, stderr="")

    monkeypatch.setattr(articles.subprocess, "run", run)

    assert articles._codex_command_prefix() == expected
    assert bool(calls) is (powershell_output is not None)


def test_codex_login_status_uses_the_same_secret_free_environment(monkeypatch):
    monkeypatch.setenv("CODEX_HOME", "fixture-codex-home")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-secret")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture-secret")
    monkeypatch.setenv("DATABASE_URL", "fixture-secret")
    monkeypatch.setenv("SSH_AUTH_SOCK", "fixture-secret")
    monkeypatch.setattr(articles, "_codex_command_prefix", lambda: ("codex",))
    calls = []

    def run(command, **options):
        calls.append((command, options))
        return SimpleNamespace(returncode=0, stdout="Logged in with ChatGPT", stderr="")

    monkeypatch.setattr(articles.subprocess, "run", run)
    generator = articles.create_codex_article_generator(
        {"backend": "codex-cli", "model": "gpt-6-luna", "reasoning_effort": "high"}
    )

    assert generator.runtime.requested_model == "gpt-6-luna"
    assert calls[0][0] == ["codex", "login", "status"]
    login_env = calls[0][1]["env"]
    assert login_env["CODEX_HOME"] == "fixture-codex-home"
    assert set(login_env) <= CODEX_ENVIRONMENT_KEYS
    assert not {
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "DATABASE_URL",
        "SSH_AUTH_SOCK",
    }.intersection(login_env)


def test_codex_runtime_requires_explicit_configured_backend_model_and_reasoning():
    runtime = articles.CodexArticleRuntime.from_config(
        {"backend": "codex-cli", "model": "fixture-model", "reasoning_effort": "low"}
    )
    assert runtime.backend == "codex-cli"
    assert runtime.requested_model == "fixture-model"
    assert runtime.requested_reasoning_effort == "low"
    assert runtime.effective_model == "unreported"
    assert runtime.effective_reasoning_effort == "unreported"

    for invalid in (
        {},
        {"backend": "codex-cli", "model": "fixture-model"},
        {"backend": "deepseek", "model": "fixture-model", "reasoning_effort": "high"},
        {"backend": "codex-cli", "model": "fixture model", "reasoning_effort": "high"},
    ):
        with pytest.raises(ValueError):
            articles.CodexArticleRuntime.from_config(invalid)


def test_codex_adapter_cancellation_terminates_and_reaps_process(monkeypatch):
    started = asyncio.Event()
    processes = []

    class FakeProcess:
        pid = 456
        returncode = None
        reaped = False

        async def communicate(self, _prompt):
            started.set()
            await asyncio.Event().wait()

        async def wait(self):
            self.returncode = 0
            self.reaped = True
            return self.returncode

    async def process_factory(*_arguments, **_options):
        process = FakeProcess()
        processes.append(process)
        return process

    async def cleanup(process):
        process.returncode = 0
        process.reaped = True

    monkeypatch.setattr(articles, "_terminate_codex_process_tree", cleanup)
    generator = articles.CodexArticleGenerator(
        _codex_test_runtime(), ("codex",), process_factory=process_factory
    )

    async def cancel_generation():
        task = asyncio.create_task(
            generator.generate(
                [{"role": "user", "content": "fixture"}], deadline=time.monotonic() + 10
            )
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_generation())
    assert len(processes) == 1
    assert processes[0].reaped is True


def test_codex_adapter_deadline_terminates_and_reaps_hung_process(monkeypatch):
    started = asyncio.Event()
    processes = []
    cleanup_calls = []

    class FakeProcess:
        pid = 457
        returncode = None
        communication_cancelled = False
        reaped = False

        async def communicate(self, _prompt):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.communication_cancelled = True

        async def wait(self):
            self.returncode = -9
            self.reaped = True
            return self.returncode

    async def process_factory(*_arguments, **_options):
        process = FakeProcess()
        processes.append(process)
        return process

    async def cleanup(process):
        cleanup_calls.append(process.pid)
        await process.wait()

    monkeypatch.setattr(articles, "_terminate_codex_process_tree", cleanup)
    generator = articles.CodexArticleGenerator(
        _codex_test_runtime(), ("codex",), process_factory=process_factory
    )
    deadline = time.monotonic() + 0.05

    async def run_hung_generation():
        with pytest.raises(TimeoutError, match="article_call_deadline"):
            await generator.generate([{"role": "user", "content": "fixture"}], deadline=deadline)

    asyncio.run(run_hung_generation())
    assert started.is_set()
    assert cleanup_calls == [457]
    assert len(processes) == 1
    assert processes[0].communication_cancelled is True
    assert processes[0].reaped is True


def test_codex_process_tree_cleanup_uses_windows_tree_kill(monkeypatch):
    if articles.os.name != "nt":
        pytest.skip("Windows process tree cleanup contract")

    calls = []

    class FakeProcess:
        pid = 789
        returncode = None

        async def wait(self):
            self.returncode = 0
            return self.returncode

        def kill(self):
            self.returncode = -9

    class FakeKiller:
        async def wait(self):
            return 0

        def kill(self):
            raise AssertionError("taskkill must complete within the bounded wait")

    async def create_process(*arguments, **options):
        calls.append((arguments, options))
        return FakeKiller()

    process = FakeProcess()
    monkeypatch.setattr(articles.asyncio, "create_subprocess_exec", create_process)
    asyncio.run(articles._terminate_codex_process_tree(process))
    assert calls[0][0] == ("taskkill.exe", "/F", "/T", "/PID", "789")
    assert calls[0][1]["stdout"] is articles.asyncio.subprocess.DEVNULL
    assert calls[0][1]["stderr"] is articles.asyncio.subprocess.DEVNULL
    assert process.returncode == 0


def test_codex_process_tree_cleanup_kills_posix_child_after_leader_exits():
    if articles.os.name == "nt" or not Path("/proc").is_dir():
        pytest.skip("Linux process-group cleanup contract")

    import sys

    child_code = (
        "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('ready', flush=True); time.sleep(60)"
    )
    parent_code = (
        "import subprocess,sys,time; child=subprocess.Popen([sys.executable,'-c',sys.argv[1]], "
        "stdout=subprocess.PIPE,text=True); child.stdout.readline(); "
        "print(child.pid, flush=True); time.sleep(60)"
    )

    async def terminate_child():
        process = await articles.asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            parent_code,
            child_code,
            stdout=articles.asyncio.subprocess.PIPE,
            stderr=articles.asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        child_pid = int(await articles.asyncio.wait_for(process.stdout.readline(), timeout=5))
        try:
            await articles._terminate_codex_process_tree(process)
            for _ in range(50):
                try:
                    state = Path(f"/proc/{child_pid}/stat").read_text().split()[2]
                except FileNotFoundError:
                    break
                if state == "Z":
                    break
                await articles.asyncio.sleep(0.02)
            else:
                pytest.fail("POSIX child remained alive after process-tree cleanup")
            assert process.returncode is not None
        finally:
            await articles._terminate_codex_process_tree(process)

    articles.asyncio.run(terminate_child())


def test_codex_runtime_route_is_retry_identity_including_reasoning_effort():
    codex_runtime = _codex_test_runtime()
    route = articles._runtime_route(codex_runtime)
    assert articles._route_matches_runtime(codex_runtime, route)

    changed_reasoning = {
        **route,
        "requested_reasoning_effort": "medium",
        "reasoning_effort": "medium",
    }
    assert not articles._route_matches_runtime(codex_runtime, changed_reasoning)


def test_codex_receipts_separate_outer_attempts_from_unknown_internal_requests():
    runtime = _codex_test_runtime()
    draft = {
        "backend": "codex-cli",
        "coverage": {"route": articles._runtime_route(runtime)},
    }
    receipt = {"provider_calls": 0, "outer_attempts": 0}

    articles._record_outer_attempt(receipt, draft)
    articles._record_outer_attempt(receipt, draft)

    assert receipt["outer_attempts"] == 2
    assert receipt["provider_calls"] is None
    assert receipt["internal_provider_requests"] == "unknown/unmetered"
    assert receipt["requested_backend"] == "codex-cli"
    assert receipt["effective_backend"] == "codex-cli"
    assert receipt["requested_model"] == "gpt-6-luna"
    assert receipt["effective_model"] == "unreported"
    assert receipt["requested_reasoning_effort"] == "high"
    assert receipt["effective_reasoning_effort"] == "unreported"

    legacy_round = {"provider_calls": 5}
    assert articles._outer_attempt_count(legacy_round) == 5


def test_historical_content_budget_still_blocks_without_resetting_selection_or_origin():
    history = [
        {
            "interpretation_id": "historical-draft",
            "selection_started_at": "2026-11-01T08:00:00+00:00",
            "origin_round_key": "historical-round",
            "attempts": [
                {
                    "calls": [{"status": "failed"}, {"status": "failed"}],
                    "provider_seconds": 20,
                }
            ],
        }
    ]

    class Rows:
        def fetchall(self):
            return [(row,) for row in history]

    class Connection:
        def execute(self, *_args):
            return Rows()

    service = articles.ArticleInterpretationService.__new__(articles.ArticleInterpretationService)
    service.connection = Connection()
    budget = service._content_budget("same-content")
    assert budget["calls"] == 2
    assert budget["selection_started_at"] == "2026-11-01T08:00:00+00:00"
    assert budget["origin_round_key"] == "historical-round"
    assert budget["interpretation_ids"] == ["historical-draft"]
    assert service._content_budget_reason(budget) == "content_provider_calls_exhausted"
    service.generator = SimpleNamespace(runtime=_codex_test_runtime())
    assert service._content_budget_reason(budget) == "content_outer_attempts_exhausted"
    service._round_remaining = lambda _receipt: 10
    assert (
        service._content_budget_reason(
            {**budget, "calls": 0, "selection_started_at": None},
            {"status": "running", "outer_attempts": 6, "elapsed_seconds": 0},
        )
        == "content_origin_round_outer_attempts_exhausted"
    )


def test_interrupted_round_reservation_is_not_replayed_and_new_attempt_preserves_cursor():
    from contextlib import nullcontext

    draft = {
        "interpretation_id": "interrupted-draft",
        "selection_started_at": "2026-11-02T08:00:00+00:00",
        "status": "running",
        "attempts": [
            {
                "attempt_id": "old-attempt",
                "status": "running",
                "calls": [{"status": "reserved", "outer_attempts": 1}],
                "provider_seconds": 90,
            }
        ],
    }
    saved = []
    receipts = []

    class Storage:
        def transaction(self):
            return nullcontext()

    service = articles.ArticleInterpretationService.__new__(articles.ArticleInterpretationService)
    service.storage = Storage()
    service._get = lambda _identity: draft
    service._save = lambda value: saved.append(json.loads(json.dumps(value)))
    service._receipt = lambda value: receipts.append(json.loads(json.dumps(value)))
    service.now = lambda: datetime(2026, 11, 2, 8, 5, tzinfo=timezone.utc)

    round_receipt = {
        "round_key": "2026-11-02",
        "status": "running",
        "slots": [
            {
                "interpretation_id": "interrupted-draft",
                "source_key": "cas",
                "status": "queued",
            }
        ],
    }
    assert service._recover_reserved_attempt(round_receipt) is True

    assert round_receipt["status"] == "interrupted"
    assert round_receipt["slots"][0]["reason"] == "interrupted"
    assert "advanced" not in round_receipt["slots"][0]
    assert draft["error"] == "interrupted"
    assert draft["attempts"][0]["status"] == "interrupted"
    assert draft["attempts"][0]["calls"][0]["status"] == "interrupted"
    assert len(saved) == 1 and len(receipts) == 1

    new_attempt = service._start_generation_attempt(draft, retry=True)
    assert new_attempt["attempt_id"] != "old-attempt"
    assert new_attempt["calls"] == []
    assert len(draft["attempts"]) == 2
    assert draft["attempts"][0]["calls"][0]["status"] == "interrupted"
    assert draft["selection_started_at"] == "2026-11-02T08:00:00+00:00"


def _interrupted_draft_fixture():
    route = {
        "backend": "codex-cli",
        "requested_backend": "codex-cli",
        "effective_backend": "codex-cli",
        "requested_model": "gpt-6-luna",
        "effective_model": "unreported",
        "reasoning_effort": "high",
        "requested_reasoning_effort": "high",
        "effective_reasoning_effort": "unreported",
    }
    draft = {
        "interpretation_id": "interrupted-draft",
        "content_key": "same-content-version",
        "origin_round_key": "recover-same-day",
        "selection_started_at": "2026-11-02T08:00:00+00:00",
        "status": "failed",
        "error": "interrupted",
        "body_markdown_zh": "",
        "coverage": {"route": route},
        "attempts": [
            {
                "attempt_id": "old-attempt",
                "started_at": "2026-11-02T08:00:00+00:00",
                "status": "interrupted",
                "outer_attempts": 1,
                "calls": [{"status": "interrupted", "outer_attempts": 1}],
                "provider_seconds": 90,
            }
        ],
    }
    receipt = {
        "round_key": "recover-same-day",
        "receipt_type": "generation",
        "status": "interrupted",
        "started_at": "2026-11-02T08:00:00+00:00",
        "elapsed_seconds": 90,
        "outer_attempts": 1,
        "provider_calls": None,
        "internal_provider_requests": "unknown/unmetered",
        "slots": [
            {
                "source_key": "cas",
                "interpretation_id": "interrupted-draft",
                "status": "failed",
                "reason": "interrupted",
            }
        ],
    }
    return draft, receipt


def _interrupted_resume_service(draft, receipt):
    from contextlib import nullcontext

    class Result:
        def __init__(self, row=None):
            self.row = row

        def fetchone(self):
            return self.row

        def fetchall(self):
            return []

    class Connection:
        cursor = "previous-source"

        def execute(self, query, params=()):
            if "pg_try_advisory_lock" in query:
                return Result((True,))
            if "receipt_json->>'receipt_type'" in query:
                return Result(None)
            if "FROM article_interpretation_rounds WHERE round_key=?" in query:
                return Result((receipt,))
            if "UPDATE article_interpretation_state SET last_source_key" in query:
                self.cursor = params[0]
            return Result(None)

    class Storage:
        def __init__(self):
            self._conn = Connection()

        def transaction(self):
            return nullcontext()

    storage = Storage()
    runner = articles.ArticleInterpretationService.__new__(articles.ArticleInterpretationService)
    runner.storage = storage
    runner.connection = storage._conn
    runner.now = lambda: datetime(2026, 11, 2, 8, 5, tzinfo=timezone.utc)
    runner.clock = lambda: 100.0
    runner.stop_check = lambda: False
    runner.config = {}
    runner._get = lambda _identity: draft
    runner._save = lambda _draft: None

    def generate(saved_draft, *, origin_receipt, **_kwargs):
        assert storage._conn.cursor == "previous-source"
        old_calls = sum(len(item["calls"]) for item in saved_draft["attempts"])
        assert old_calls == 1
        attempt = runner._start_generation_attempt(saved_draft, retry=True)
        assert attempt["attempt_id"] != "old-attempt"
        attempt["calls"].append({"status": "valid", "outer_attempts": 1})
        attempt["outer_attempts"] = 1
        articles._record_outer_attempt(origin_receipt, saved_draft)
        saved_draft.update(
            status="ready",
            error="",
            body_markdown_zh="ready fixture body",
            outer_attempts=2,
        )
        return saved_draft

    runner._generate = generate
    return runner, storage


def test_same_round_retry_after_interruption_uses_new_attempt_and_preserves_budget():
    draft, receipt = _interrupted_draft_fixture()
    runner, storage = _interrupted_resume_service(draft, receipt)

    resumed = runner.run(round_key="recover-same-day")

    assert resumed["status"] == "complete"
    assert resumed["outer_attempts"] == 2
    assert resumed["internal_provider_requests"] == "unknown/unmetered"
    assert resumed["slots"][0]["status"] == "ready"
    assert resumed["slots"][0]["advanced"] is True
    assert len(draft["attempts"]) == 2
    assert draft["attempts"][0]["attempt_id"] == "old-attempt"
    assert draft["attempts"][0]["calls"] == [{"status": "interrupted", "outer_attempts": 1}]
    assert draft["attempts"][1]["calls"] == [{"status": "valid", "outer_attempts": 1}]
    assert sum(len(attempt["calls"]) for attempt in draft["attempts"]) == 2
    assert storage._conn.cursor == "cas"


def test_retry_id_reports_failure_and_outer_attempt_count_after_interruption():
    draft, receipt = _interrupted_draft_fixture()
    runner, _storage = _interrupted_resume_service(draft, receipt)
    runner._content_budget = lambda _key: {"calls": 1}
    runner._origin_receipt = lambda _budget: receipt

    retried = runner.run(retry_id=draft["interpretation_id"])

    assert retried["status"] == "complete"
    assert retried["outer_attempts"] == 1
    assert retried["internal_provider_requests"] == "unknown/unmetered"
    assert retried["interpretation"]["status"] == "ready"


def test_article_interpretation_manual_edit_api_is_current_site_cas_and_preserves_history(
    tmp_path, monkeypatch
):
    from tests.test_fastapi_ops_read_endpoints import _build_test_client

    client, app, auth = _build_test_client(tmp_path, monkeypatch, require_auth=True)
    database = app.state.database
    storage = Storage(database)
    try:
        storage._conn.execute(
            "INSERT INTO canonical_sources VALUES ('a','Source A','Source A','active',NULL,'{}'::jsonb)"
        )
        storage._conn.execute(
            "INSERT INTO source_aliases VALUES ('a.example','hostname','a','verified','{}'::jsonb)"
        )
        url = seed(storage, "a", url="https://a.example/manual-edit.pdf")
        runner = service(storage, generator=Generator())
        receipt = runner.run(round_key="manual-edit-cas")
        draft = runner._get(receipt["slots"][0]["interpretation_id"])
        assert draft["status"] == "ready"
        draft["english_translation"] = {
            "status": "ready",
            "title_en": "Existing English title",
            "body_markdown_en": "Existing English body.",
            "attempts": [{"calls": [{"status": "success"}]}],
        }
        runner._save(draft)
        storage._conn.commit()

        original_body = draft["body_markdown_zh"]
        expected_hash = articles._hash(original_body)
        payload = {
            "file_url": url,
            "raw_sha256": draft["raw_sha256"],
            "markdown_sha256": draft["markdown_sha256"],
            "expected_body_sha256": expected_hash,
            "body_markdown_zh": "人工修订的 Markdown 正文。",
        }
        before_rounds = storage._conn.execute(
            "SELECT round_key, receipt_json FROM article_interpretation_rounds ORDER BY round_key"
        ).fetchall()
        before_cursor = storage._conn.execute(
            "SELECT last_source_key FROM article_interpretation_state WHERE singleton=TRUE"
        ).fetchone()[0]
        before_budget = runner._content_budget(draft["content_key"])
        protected = {
            key: draft.get(key)
            for key in (
                "interpretation_id",
                "file_url",
                "raw_sha256",
                "markdown_sha256",
                "content_key",
                "source_key",
                "input_fingerprint",
                "prompt_version",
                "title_zh",
                "references",
                "coverage",
                "messages",
                "attempts",
                "origin_round_key",
                "selection_started_at",
            )
        }

        assert (
            client.post(
                f"/api/article-interpretations/{draft['interpretation_id']}/body", json=payload
            ).status_code
            == 401
        )
        assert (
            client.post(
                f"/api/article-interpretations/{draft['interpretation_id']}/body",
                json=payload,
                headers={"X-Auth-Token": auth["reader_token"]},
            ).status_code
            == 403
        )

        stale_source = {**payload, "markdown_sha256": "0" * 64}
        assert (
            client.post(
                f"/api/article-interpretations/{draft['interpretation_id']}/body",
                json=stale_source,
                headers={"X-Auth-Token": auth["operator_token"]},
            ).status_code
            == 409
        )

        saved = client.post(
            f"/api/article-interpretations/{draft['interpretation_id']}/body",
            json=payload,
            headers={"X-Auth-Token": auth["operator_token"]},
        )
        assert saved.status_code == 200
        assert saved.json()["success"] is True
        assert saved.json()["body_sha256"] == articles._hash(payload["body_markdown_zh"])
        revision = saved.json()["manual_edit_revision"]
        assert len(revision) == 32

        updated = runner._get(draft["interpretation_id"])
        assert updated["body_markdown_zh"] == payload["body_markdown_zh"]
        assert updated["body_sha256"] == articles._hash(payload["body_markdown_zh"])
        assert updated["manual_edit_revision"] == revision
        assert updated["manual_edits"][-1]["revision"] == revision
        assert updated["manual_edits"][-1]["edited_at_utc"].endswith("+00:00")
        assert updated["manual_edits"][-1]["actor"] == "operator-token"
        assert updated["manual_edits"][-1]["previous_body_sha256"] == expected_hash
        assert updated["manual_edits"][-1]["body_sha256"] == articles._hash(
            payload["body_markdown_zh"]
        )
        assert updated["english_translation"]["status"] == "stale"
        assert updated["english_translation"]["body_markdown_en"] == "Existing English body."
        assert (
            updated["english_translation"]["attempts"] == draft["english_translation"]["attempts"]
        )
        assert {key: updated.get(key) for key in protected} == protected
        assert articles.read_interpretations(database, file_url=url)[0][
            "body_sha256"
        ] == articles._hash(payload["body_markdown_zh"])
        from ai_actuarial.article_interpretation_english import read_english_interpretations

        assert read_english_interpretations(database, file_url=url) == []
        from ai_actuarial.api.routers import article_interpretations as reader_api

        app.state.site_config = {
            "article_interpretation": {
                "english_proxy": {"enabled": True, "china_origin": "https://china.example"}
            }
        }
        proxied = []
        monkeypatch.setattr(
            reader_api.requests,
            "get",
            lambda *args, **kwargs: proxied.append((args, kwargs)),
        )
        english_response = client.get(
            "/api/article-interpretations",
            params={"file_url": url, "locale": "en"},
            headers={"X-Auth-Token": auth["operator_token"]},
        )
        assert english_response.status_code == 200
        assert english_response.json() == {"interpretations": []}
        assert proxied == []
        assert runner._content_budget(draft["content_key"]) == before_budget
        assert (
            storage._conn.execute(
                "SELECT round_key, receipt_json FROM article_interpretation_rounds ORDER BY round_key"
            ).fetchall()
            == before_rounds
        )
        assert (
            storage._conn.execute(
                "SELECT last_source_key FROM article_interpretation_state WHERE singleton=TRUE"
            ).fetchone()[0]
            == before_cursor
        )
        source = storage._conn.execute(
            "SELECT f.sha256,c.markdown_content FROM files f JOIN catalog_items c ON c.file_url=f.url "
            "WHERE f.url=?",
            (url,),
        ).fetchone()
        assert source[0] == draft["raw_sha256"]
        assert articles._hash(source[1]) == draft["markdown_sha256"]

        stale_body = client.post(
            f"/api/article-interpretations/{draft['interpretation_id']}/body",
            json=payload,
            headers={"X-Auth-Token": auth["operator_token"]},
        )
        assert stale_body.status_code == 409
        assert (
            runner._get(draft["interpretation_id"])["body_markdown_zh"]
            == payload["body_markdown_zh"]
        )

        storage._conn.execute("UPDATE files SET sha256=? WHERE url=?", ("f" * 64, url))
        stale_current_source = client.post(
            f"/api/article-interpretations/{draft['interpretation_id']}/body",
            json={**payload, "expected_body_sha256": articles._hash(payload["body_markdown_zh"])},
            headers={"X-Auth-Token": auth["operator_token"]},
        )
        assert stale_current_source.status_code == 409
        assert (
            runner._get(draft["interpretation_id"])["body_markdown_zh"]
            == payload["body_markdown_zh"]
        )
    finally:
        storage.close()


def test_failed_content_warning_candidate_requires_explicit_current_source_acceptance(
    tmp_path, monkeypatch
):
    from tests.test_fastapi_ops_read_endpoints import _build_test_client

    client, app, auth = _build_test_client(tmp_path, monkeypatch, require_auth=True)
    storage = Storage(app.state.database)
    try:
        storage._conn.execute(
            "INSERT INTO canonical_sources VALUES ('a','Source A','Source A','active',NULL,'{}'::jsonb)"
        )
        storage._conn.execute(
            "INSERT INTO source_aliases VALUES ('a.example','hostname','a','verified','{}'::jsonb)"
        )
        url = seed(storage, "a", url="https://a.example/manual-content-accept.pdf")

        class ShortGenerator:
            def __init__(self):
                self.calls = 0

            async def generate(self, messages, *, deadline):
                self.calls += 1
                value = json.loads(response(messages))
                for section in value["sections"]:
                    section["paragraphs"][0]["text"] = "资料说明了研究方法。"
                return json.dumps(value, ensure_ascii=False)

        generator = ShortGenerator()
        receipt = service(storage, generator=generator).run(
            file_url=url, round_key="manual-content-warning-acceptance"
        )
        assert receipt["provider_calls"] == generator.calls == 2
        draft = service(storage)._get(receipt["slots"][0]["interpretation_id"])
        assert draft["status"] == "failed"
        for call, code in zip(
            draft["attempts"][-1]["calls"],
            ("unsupported_number", "unlabelled_inference"),
            strict=True,
        ):
            call["status"] = "failed"
            call["validation_error"] = code
            call["validation_diagnostic"] = {"code": code, "paragraph": "synthetic-only"}
        draft.update(
            title_zh="",
            body_markdown_zh="",
            error="validation",
            english_translation={
                "status": "ready",
                "title_en": "Synthetic English",
                "body_markdown_en": "Synthetic English body",
            },
        )
        draft.pop("content_warnings", None)
        assert articles.article_content_warning_codes(draft) == sorted(
            {"unsupported_number", "unlabelled_inference"}
        )
        service(storage)._save(draft)
        storage._conn.commit()

        before_attempts = draft["attempts"]
        before_budget = service(storage)._content_budget(draft["content_key"])
        before_receipts = storage._conn.execute(
            "SELECT round_key,receipt_json FROM article_interpretation_rounds ORDER BY round_key"
        ).fetchall()
        before_cursor = storage._conn.execute(
            "SELECT last_source_key FROM article_interpretation_state WHERE singleton=TRUE"
        ).fetchone()[0]
        reader = client.get(
            "/api/article-interpretations",
            params={"file_url": url, "locale": "zh"},
            headers={"X-Auth-Token": auth["reader_token"]},
        )
        assert reader.status_code == 200 and reader.json() == {"interpretations": []}

        operator = client.get(
            "/api/article-interpretations",
            params={"file_url": url, "locale": "zh"},
            headers={"X-Auth-Token": auth["operator_token"]},
        )
        candidate = operator.json()["interpretations"][0]
        assert operator.status_code == 200
        assert candidate["content_warning_acceptance_available"] is True
        assert set(candidate["content_warnings"]) == {"unsupported_number", "unlabelled_inference"}
        assert candidate["title_zh"] == candidate["body_markdown_zh"] == ""
        assert "coverage" not in candidate and "attempts" not in candidate
        assert "validation_diagnostic" not in candidate and "paragraph" not in candidate

        payload = {
            "file_url": url,
            "raw_sha256": draft["raw_sha256"],
            "markdown_sha256": draft["markdown_sha256"],
            "expected_body_sha256": articles._hash(""),
            "title_zh": "经编辑确认的研究解读",
            "body_markdown_zh": "用户明确确认的合成 Markdown 正文。",
            "accept_content_warnings": True,
        }
        no_ack = client.post(
            f"/api/article-interpretations/{draft['interpretation_id']}/body",
            json={**payload, "accept_content_warnings": False},
            headers={"X-Auth-Token": auth["operator_token"]},
        )
        assert no_ack.status_code == 409
        stale = client.post(
            f"/api/article-interpretations/{draft['interpretation_id']}/body",
            json={**payload, "raw_sha256": "0" * 64},
            headers={"X-Auth-Token": auth["operator_token"]},
        )
        assert stale.status_code == 409
        assert service(storage)._get(draft["interpretation_id"])["status"] == "failed"

        app.state.site_config = {
            "article_interpretation": {
                "environment": "china",
                "china_base_url": "https://aiactuary.cn",
            }
        }

        class ReaderResponse:
            status_code = 200
            headers = {"content-type": "application/json"}

            @staticmethod
            def json():
                return {"file": {"url": url}}

        monkeypatch.setattr(articles.requests, "get", lambda *args, **kwargs: ReaderResponse())
        accepted = client.post(
            f"/api/article-interpretations/{draft['interpretation_id']}/body",
            json=payload,
            headers={"X-Auth-Token": auth["operator_token"]},
        )
        assert accepted.status_code == 200, accepted.json()
        expected_warnings = sorted({"unsupported_number", "unlabelled_inference"})
        assert accepted.json()["content_warnings"] == expected_warnings
        saved = service(storage)._get(draft["interpretation_id"])
        assert saved["status"] == "ready"
        assert saved["title_zh"] == payload["title_zh"]
        assert saved["body_markdown_zh"].startswith(payload["body_markdown_zh"])
        assert saved["content_warnings"] == accepted.json()["content_warnings"]
        assert saved["manual_content_acceptance"]["actor"] == "operator-token"
        assert saved["manual_content_acceptance"]["previous_validation_errors"] == expected_warnings
        assert saved["attempts"] == before_attempts
        assert (
            saved["attempts"][-1]["calls"][0]["validation_diagnostic"]["paragraph"]
            == "synthetic-only"
        )
        assert saved["english_translation"]["status"] == "stale"
        manual_edit_count = len(saved["manual_edits"])
        duplicate = client.post(
            f"/api/article-interpretations/{draft['interpretation_id']}/body",
            json=payload,
            headers={"X-Auth-Token": auth["operator_token"]},
        )
        assert duplicate.status_code == 200 and duplicate.json()["idempotent"] is True
        assert (
            len(service(storage)._get(draft["interpretation_id"])["manual_edits"])
            == manual_edit_count
        )
        assert service(storage)._content_budget(draft["content_key"]) == before_budget
        assert (
            storage._conn.execute(
                "SELECT round_key,receipt_json FROM article_interpretation_rounds ORDER BY round_key"
            ).fetchall()
            == before_receipts
        )
        assert (
            storage._conn.execute(
                "SELECT last_source_key FROM article_interpretation_state WHERE singleton=TRUE"
            ).fetchone()[0]
            == before_cursor
        )
    finally:
        storage.close()
