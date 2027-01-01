from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest

from ai_actuarial import article_interpretation_english as english
from ai_actuarial import article_interpretations as articles
from ai_actuarial.api.routers import article_interpretations as api
from ai_actuarial.article_interpretation_english import (
    EnglishTranslationService,
    read_english_interpretations,
    validate_english_output,
)
from ai_actuarial.article_interpretations import ArticleRequestCleanupError
from ai_actuarial.chatbot.exceptions import LLMAuthenticationError
from ai_actuarial.storage import Storage
from tests.postgres_helpers import postgres_url_for_path

ROLES = articles.SECTION_ROLES
URL = "https://cas.example/research/paper.pdf"
CHINA_URL = "https://aiactuary.cn/file-detail?file_id=3678"


def _draft(storage, *, url=URL, number="2", existing_translation=None):
    headings = ("摘要", "问题", "方法", "案例", "结果", "局限")
    source_text = "\n\n".join(f"## {heading}\n\nEvidence for this section." for heading in headings)
    source_text += "\n\nSource URL: " + url
    raw_sha = articles._hash(source_text)
    markdown_sha = articles._hash(source_text)
    content_key = articles._hash(raw_sha + markdown_sha)
    source_key = "cas"
    storage._conn.execute(
        "INSERT INTO canonical_sources VALUES (?,?,?,'active',NULL,'{}'::jsonb) ON CONFLICT (source_key) DO NOTHING",
        (source_key, "Casualty Actuarial Society", "Casualty Actuarial Society"),
    )
    storage._conn.execute(
        "INSERT INTO files(url,sha256,title,local_path,published_time,deleted_at) VALUES (?,?,?,?,?,NULL)",
        (url, raw_sha, "Insurance research", "fixture.pdf", "2025-04"),
    )
    storage._conn.execute(
        "INSERT INTO catalog_items(file_url,sha256,file_sha256,pipeline_version,status,markdown_content) "
        "VALUES (?,?,?,'fixture','ok',?)",
        (url, raw_sha, raw_sha, source_text),
    )
    evidence = []
    claims = []
    body = []
    for index, (role, heading) in enumerate(zip(ROLES, headings, strict=True), start=1):
        evidence_id = f"e{index}"
        # Avoid extra quantities in the source claim; only the first one is used by numeric tests.
        chinese_text = f"结果值为{number}" if index == 1 else "原文论述了这一研究内容"
        evidence.append({"id": evidence_id, "quote": "证据。", "section": heading})
        claims.append(
            {
                "text": chinese_text,
                "kind": "inference" if index == 2 else "example" if index == 3 else "source",
                "evidence_ids": [evidence_id],
                "section_role": role,
            }
        )
        body.extend([f"## {heading}", "中文正文。"])
    body.extend(
        [
            "## 原文出处与阅读",
            "",
            "原文日期：2025-04。",
            "",
            f"[原文]({url}) · [国内阅读]({CHINA_URL})",
        ]
    )
    interpretation_id = str(uuid.uuid4())
    references = {
        "original_url": url,
        "original_title": "Original research title",
        "source": {"name_zh": "北美产险精算协会", "name_en": "Casualty Actuarial Society"},
        "published_time": "2025-04",
        "china_article_url": CHINA_URL,
        "evidence": evidence,
        "authors": ["Researcher One", "Researcher Two"],
    }
    draft = {
        "interpretation_id": interpretation_id,
        "file_url": url,
        "raw_sha256": raw_sha,
        "markdown_sha256": markdown_sha,
        "content_key": content_key,
        "source_key": source_key,
        "input_fingerprint": "saved-chinese-fingerprint-" + articles._hash(url),
        "status": "ready",
        "title_zh": "研究解读",
        "body_markdown_zh": "\n\n".join(body),
        "claims": claims,
        "coverage": {"context_tokens": 40_000, "evidence": evidence},
        "references": references,
        "china_article_url": CHINA_URL,
        "generated_at": "2026-11-01T00:00:00+00:00",
        "attempts": [{"calls": [{"status": "valid"}]}],
    }
    if existing_translation:
        draft["english_translation"] = existing_translation
    storage._conn.execute(
        "INSERT INTO article_interpretations(interpretation_id,file_url,raw_sha256,markdown_sha256,"
        "content_key,source_key,input_fingerprint,status,payload_json) VALUES (?,?,?,?,?,?,?,'ready',?::jsonb)",
        (
            interpretation_id,
            url,
            raw_sha,
            markdown_sha,
            content_key,
            source_key,
            "saved-chinese-fingerprint-" + articles._hash(url),
            json.dumps(draft, ensure_ascii=False),
        ),
    )
    return draft


@pytest.fixture
def storage(tmp_path):
    value = Storage(postgres_url_for_path(tmp_path / "english-interpretation"))
    yield value
    value.close()


def _valid_response(messages, *, first_number="2"):
    material = json.loads(messages[1]["content"])
    sections = []
    claim_index = 0
    english_headings = ("Introduction", "Problem", "Method", "Case study", "Results", "Limitations")
    for index, section in enumerate(material["sections"], start=1):
        paragraphs = []
        for _claim in section["claims"]:
            claim_index += 1
            paragraphs.append(
                f"The result is {first_number}."
                if claim_index == 1
                else "The source discusses this research point."
            )
        sections.append(
            {
                "role": section["role"],
                "heading_en": english_headings[index - 1],
                "paragraphs": paragraphs,
            }
        )
    return json.dumps({"title_en": "Research interpretation", "sections": sections})


class Generator:
    def __init__(self, outputs=None, error=None, on_call=None):
        self.outputs = list(outputs or [])
        self.error = error
        self.on_call = on_call
        self.calls = []

    async def generate(self, messages, *, deadline):
        self.calls.append({"messages": messages, "deadline": deadline})
        if self.on_call:
            self.on_call()
        if self.error:
            raise self.error
        if self.outputs:
            output = self.outputs.pop(0)
            return output(messages) if callable(output) else output
        return _valid_response(messages)


def _legacy_english_translation(*, provider="deepseek", model="deepseek-flash", route=None):
    state = {
        "status": "failed",
        "provider": provider,
        "model": model,
        "attempts": [
            {
                "attempt_id": "legacy-attempt",
                "status": "failed",
                "calls": [
                    {"status": "failed", "provider_calls": 1, "reserved_provider_seconds": 10}
                ],
            }
        ],
    }
    if route is not None:
        state["route"] = route
    return state


def _fake_routed_generator():
    generator = Generator()
    generator.runtime = SimpleNamespace(
        provider="deepseek",
        model="deepseek-flash",
        stable_credential_id="synthetic-credential",
        base_url=None,
    )
    return generator


def test_english_generator_uses_provider_specific_defaults(monkeypatch):
    runtime = SimpleNamespace(
        configured=True,
        provider="deepseek",
        model="deepseek-flash",
        stable_credential_id="fixture-credential",
        base_url=None,
    )
    monkeypatch.setattr(english, "resolve_ai_function_runtime", lambda *_args, **_kwargs: runtime)
    service = object.__new__(EnglishTranslationService)
    service.storage = object()
    service.generator = None

    generator, route = service._generator()

    assert route == {
        "provider": "deepseek",
        "model": "deepseek-flash",
        "credential_id": "fixture-credential",
        "base_url": None,
    }
    assert generator.request_options == articles._request_options("deepseek")
    assert generator.request_options["extra_body"] == {"thinking": {"type": "disabled"}}


def test_english_codex_receipt_counts_outer_attempt_not_provider_request():
    codex = {
        "provider_calls": 0,
        "outer_attempts": 0,
        "provider_seconds": 0,
    }
    english._reserve_english_receipt_attempt(
        codex,
        {
            "backend": "codex-cli",
            "requested_model": "gpt-6-luna",
            "effective_model": "unreported",
            "requested_reasoning_effort": "high",
            "effective_reasoning_effort": "unreported",
            "internal_provider_requests": "unknown/unmetered",
        },
        12,
    )
    assert codex["outer_attempts"] == 1
    assert codex["provider_calls"] is None
    assert codex["internal_provider_requests"] == "unknown/unmetered"
    assert codex["provider_seconds"] == 12

    chat = {"provider_calls": 0, "outer_attempts": 0, "provider_seconds": 0}
    english._reserve_english_receipt_attempt(
        chat, {"backend": "deepseek", "model": "deepseek-flash"}, 12
    )
    assert chat["outer_attempts"] == 1
    assert chat["provider_calls"] == 1
    assert "internal_provider_requests" not in chat


def test_english_codex_budget_error_names_outer_attempts():
    service = EnglishTranslationService.__new__(EnglishTranslationService)
    service.generator = SimpleNamespace(runtime=SimpleNamespace(backend="codex-cli"))
    assert service._content_calls_exhausted_reason() == "content_outer_attempts_exhausted"
    service.generator = SimpleNamespace(runtime=SimpleNamespace(backend="deepseek"))
    assert service._content_calls_exhausted_reason() == "content_provider_calls_exhausted"


def test_legacy_translation_without_route_resumes_and_preserves_old_ledger(storage):
    legacy = _legacy_english_translation()
    draft = _draft(storage, existing_translation=legacy)
    generator = _fake_routed_generator()

    receipt = EnglishTranslationService(storage, generator=generator).run(
        interpretation_ids=[draft["interpretation_id"]]
    )

    saved = dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (draft["interpretation_id"],),
        ).fetchone()[0]
    )["english_translation"]
    service = EnglishTranslationService(storage, generator=generator)
    budget = service._content_totals(draft["content_key"])
    assert receipt["slots"][0]["status"] == "ready"
    assert receipt["slots"][0]["reason"] == "translation_and_evidence_valid"
    assert len(generator.calls) == 1
    assert saved["route"] == articles._runtime_route(generator.runtime)
    assert saved["attempts"][0] == legacy["attempts"][0]
    assert len(saved["attempts"]) == 2
    assert sum(len(attempt["calls"]) for attempt in saved["attempts"]) == 2
    assert budget["calls"] == 2


@pytest.mark.parametrize(
    "provider,model",
    [("other-provider", "deepseek-flash"), ("deepseek", "other-model")],
)
def test_legacy_translation_without_route_rejects_provider_or_model_mismatch(
    storage, provider, model
):
    legacy = _legacy_english_translation(provider=provider, model=model)
    draft = _draft(storage, existing_translation=legacy)
    generator = _fake_routed_generator()

    receipt = EnglishTranslationService(storage, generator=generator).run(
        interpretation_ids=[draft["interpretation_id"]]
    )

    saved = dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (draft["interpretation_id"],),
        ).fetchone()[0]
    )["english_translation"]
    assert receipt["slots"][0]["reason"] == "english_translation_route_changed"
    assert generator.calls == []
    assert saved["attempts"] == legacy["attempts"]
    assert "route" not in saved
    assert (
        EnglishTranslationService(storage, generator=generator)._content_totals(
            draft["content_key"]
        )["calls"]
        == 1
    )


def test_legacy_translation_with_route_still_requires_full_route_match(storage):
    generator = _fake_routed_generator()
    old_route = articles._runtime_route(generator.runtime)
    old_route["credential_id"] = "different-synthetic-credential"
    legacy = _legacy_english_translation(route=old_route)
    draft = _draft(storage, existing_translation=legacy)

    receipt = EnglishTranslationService(storage, generator=generator).run(
        interpretation_ids=[draft["interpretation_id"]]
    )

    saved = dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (draft["interpretation_id"],),
        ).fetchone()[0]
    )["english_translation"]
    assert receipt["slots"][0]["reason"] == "english_translation_route_changed"
    assert generator.calls == []
    assert saved["route"] == old_route
    assert saved["attempts"] == legacy["attempts"]
    assert (
        EnglishTranslationService(storage, generator=generator)._content_totals(
            draft["content_key"]
        )["calls"]
        == 1
    )


def test_saved_chinese_claims_translate_without_mutating_chinese_and_reader_hides_internals(
    storage,
):
    draft = _draft(storage)
    generator = Generator()
    receipt = EnglishTranslationService(storage, generator=generator).run(
        interpretation_ids=[draft["interpretation_id"]]
    )

    saved = dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (draft["interpretation_id"],),
        ).fetchone()[0]
    )
    assert receipt["receipt_type"] == "english_translation"
    assert receipt["provider_calls"] == 1
    assert saved["status"] == "ready"
    assert saved["body_markdown_zh"] == draft["body_markdown_zh"]
    assert saved["attempts"] == draft["attempts"]
    assert saved["english_translation"]["status"] == "ready"
    assert "Interpretation:" in saved["english_translation"]["body_markdown_en"]
    assert "Illustrative example:" in saved["english_translation"]["body_markdown_en"]

    public = read_english_interpretations(storage.database, file_url=URL)
    assert len(public) == 1
    assert public[0]["title_en"] == "Research interpretation"
    assert public[0]["references"]["source"]["name_en"] == "Casualty Actuarial Society"
    assert "evidence" not in public[0]["references"]
    assert "english_translation" not in public[0]
    assert "attempts" not in public[0]


def test_translation_validation_rejects_changed_numbers_units_order_and_claim_count():
    source = {
        "title_zh": "研究方法",
        "sections": [
            {
                "role": "method",
                "heading_zh": "方法",
                "claims": [
                    {
                        "text": "试验持续12个月",
                        "evidence": [{"quote": "试验持续12个月。", "section": "方法"}],
                    }
                ],
            }
        ],
    }
    valid = {
        "title_en": "Research method",
        "sections": [
            {
                "role": "method",
                "heading_en": "Method",
                "paragraphs": ["The trial lasted 12 months."],
            }
        ],
    }
    assert validate_english_output(json.dumps(valid), source)["title_en"] == "Research method"

    marked_title = json.loads(json.dumps(valid))
    marked_title["title_en"] += " [e9]"
    marked_heading = json.loads(json.dumps(valid))
    marked_heading["sections"][0]["heading_en"] += " [E9]"
    marked_paragraph = json.loads(json.dumps(valid))
    marked_paragraph["sections"][0]["paragraphs"][0] += " [e9]"
    for marked in (marked_title, marked_heading, marked_paragraph):
        with pytest.raises(ValueError, match="unexpected_evidence_marker"):
            validate_english_output(json.dumps(marked), source)

    precision_source = {
        "title_zh": "成功率",
        "sections": [
            {
                "role": "method",
                "heading_zh": "成功率",
                "claims": [
                    {
                        "text": "成功率为12.00%",
                        "evidence": [{"quote": "成功率为12.00%。", "section": "方法"}],
                    }
                ],
            }
        ],
    }
    precision_valid = {
        "title_en": "Success rate",
        "sections": [
            {
                "role": "method",
                "heading_en": "Success rate",
                "paragraphs": ["The success rate was 12.00%."],
            }
        ],
    }
    assert validate_english_output(json.dumps(precision_valid), precision_source)
    lost_precision = json.loads(json.dumps(precision_valid))
    lost_precision["sections"][0]["paragraphs"][0] = "The success rate was 12%."
    with pytest.raises(ValueError, match="number_mismatch"):
        validate_english_output(json.dumps(lost_precision), precision_source)

    changed_number = json.loads(json.dumps(valid))
    changed_number["sections"][0]["paragraphs"][0] = "The trial lasted 13 months."
    with pytest.raises(ValueError, match="number_mismatch"):
        validate_english_output(json.dumps(changed_number), source)

    changed_unit = json.loads(json.dumps(valid))
    changed_unit["sections"][0]["paragraphs"][0] = "The trial lasted 12 years."
    with pytest.raises(ValueError, match="number_mismatch"):
        validate_english_output(json.dumps(changed_unit), source)

    changed_order = json.loads(json.dumps(valid))
    changed_order["sections"][0]["role"] = "results"
    with pytest.raises(ValueError, match="order_mismatch"):
        validate_english_output(json.dumps(changed_order), source)

    missing_claim = json.loads(json.dumps(valid))
    missing_claim["sections"][0]["paragraphs"] = []
    with pytest.raises(ValueError, match="paragraph_count_mismatch"):
        validate_english_output(json.dumps(missing_claim), source)

    formula_source = {
        "title_zh": "模型公式",
        "sections": [
            {
                "role": "method",
                "heading_zh": "公式",
                "claims": [
                    {
                        "text": "公式为 $E[X]=2$",
                        "evidence": [{"quote": "公式为 $E[X]=2$。", "section": "方法"}],
                    }
                ],
            }
        ],
    }
    formula_result = {
        "title_en": "Model formula",
        "sections": [
            {"role": "method", "heading_en": "Formula", "paragraphs": ["The formula is $E[X]=2$."]}
        ],
    }
    assert validate_english_output(json.dumps(formula_result), formula_source)
    formula_loss = json.loads(json.dumps(formula_result))
    formula_loss["sections"][0]["paragraphs"][0] = "The expected value is 2."
    with pytest.raises(ValueError, match="formula_missing"):
        validate_english_output(json.dumps(formula_loss), formula_source)


def test_translation_keeps_source_quotes_and_rejects_new_unsupported_quotes():
    source = {
        "title_zh": "研究结论",
        "sections": [
            {
                "role": "results",
                "heading_zh": "研究结论",
                "claims": [
                    {
                        "text": "作者将方法称为“low-cost feature engineering”。",
                        "evidence": [
                            {
                                "quote": "The paper calls the method a “low-cost feature engineering” approach and later a “novel pipeline”.",
                                "section": "Results",
                            }
                        ],
                    }
                ],
            }
        ],
    }
    result = {
        "title_en": "Research conclusion",
        "sections": [
            {
                "role": "results",
                "heading_en": "Research conclusion",
                "paragraphs": [
                    "The authors describe it as a “low-cost feature engineering” method."
                ],
            }
        ],
    }
    assert validate_english_output(json.dumps(result), source)

    repeated_saved_quote = json.loads(json.dumps(result))
    repeated_saved_quote["sections"][0]["paragraphs"][0] = (
        "The authors describe it as a “low-cost feature engineering” method, a “low-cost feature engineering” method."
    )
    with pytest.raises(ValueError, match="quote_mismatch"):
        validate_english_output(json.dumps(repeated_saved_quote), source)

    added_supported_quote = json.loads(json.dumps(result))
    added_supported_quote["sections"][0]["paragraphs"][0] = (
        "The authors describe it as a “low-cost feature engineering” method and a “novel pipeline”."
    )
    assert validate_english_output(json.dumps(added_supported_quote), source)

    dropped_quote = json.loads(json.dumps(result))
    dropped_quote["sections"][0]["paragraphs"][0] = (
        "The authors describe it as a low-cost feature engineering method."
    )
    with pytest.raises(ValueError, match="quote_mismatch"):
        validate_english_output(json.dumps(dropped_quote), source)

    replaced_quote = json.loads(json.dumps(result))
    replaced_quote["sections"][0]["paragraphs"][0] = (
        "The authors describe it as a “novel pipeline”."
    )
    with pytest.raises(ValueError, match="quote_mismatch"):
        validate_english_output(json.dumps(replaced_quote), source)

    unsupported_quote = json.loads(json.dumps(result))
    unsupported_quote["sections"][0]["paragraphs"][0] = (
        "The authors describe it as a “miraculous” method."
    )
    with pytest.raises(ValueError, match="quote_mismatch"):
        validate_english_output(json.dumps(unsupported_quote), source)


def test_quantity_validation_preserves_order_multiplicity_and_explicit_date_aliases():
    check = english._check_quantities
    check("ordered", "从2增加到5", "increased from 2 to 5")
    with pytest.raises(ValueError, match="number_mismatch"):
        check("ordered", "从2增加到5", "decreased from 5 to 2")

    check("duplicate", "样本数为2个和2个", "There were 2 and 2 samples.")
    with pytest.raises(ValueError, match="number_mismatch"):
        check("duplicate", "样本数为2个和2个", "There were 2 samples.")

    check("calendar", "2018年9月", "September 2018")
    check("calendar", "2018年9月", "2018-09")
    check("calendar_day", "2018年9月12日", "September 12, 2018")
    check(
        "repeated_date",
        "2018年9月和2018年9月",
        "September 2018 and September 2018",
    )
    with pytest.raises(ValueError, match="number_mismatch"):
        check("repeated_date", "2018年9月和2018年9月", "September 2018")
    with pytest.raises(ValueError, match="number_mismatch"):
        check("calendar", "2018年9月", "October 2018")
    with pytest.raises(ValueError, match="number_mismatch"):
        check("calendar", "2018年9月", "September 2019")
    with pytest.raises(ValueError, match="number_mismatch"):
        check("calendar_day", "2018年9月12日", "September 13, 2018")
    with pytest.raises(ValueError, match="number_mismatch"):
        check(
            "calendar_order",
            "2018年9月到2019年10月",
            "October 2019, then September 2018",
        )

    # Four-digit sample ranges remain ordinary quantities without explicit date context.
    check(
        "sample_range",
        "保单数从2006增加到2010",
        "The number of policies increased from 2006 to 2010.",
    )
    check("scale", "数十亿美元", "billions of dollars")
    check("one_hot_encoding", "研究采用独热编码。", "The study uses one-hot encoding.")
    check(
        "one_hot_count",
        "研究使用1种独热编码。",
        "The study uses one feature and one-hot encoding.",
    )
    check(
        "selected_source_one_hot_vectors",
        "将类别变量编码为独热向量。",
        "They encoded the categorical variables using one-hot vectors.",
    )
    check(
        "one_hot_encoded",
        "类别变量采用独热编码。",
        "The categorical variables were one-hot encoded.",
    )
    check(
        "one_hot_term_and_count",
        "1个类别变量使用独热向量。",
        "One categorical variable is encoded using a one-hot vector.",
    )
    check("ordinary_hot_day_count", "发生了1个热天。", "There was one hot day.")
    with pytest.raises(ValueError, match="number_mismatch"):
        check("ordinary_hot_day_wrong_count", "发生了1个热天。", "There were two hot days.")
    with pytest.raises(ValueError, match="number_mismatch"):
        check("one_hot_fabricated", "研究采用2种独热编码。", "The study uses one-hot encoding.")

    check("ordinal", "第二阶段评估模型。", "The 2nd stage evaluates the model.")
    check(
        "ordinal_with_count",
        "第二阶段包含2个样本。",
        "The 2nd stage contains 2 samples.",
    )
    check(
        "ordinal_order_and_multiplicity",
        "第二阶段和第三阶段",
        "The 2nd stage and 3rd stage",
    )
    with pytest.raises(ValueError, match="number_mismatch"):
        check("ordinal_wrong_value", "第二阶段有3个样本", "The 3rd stage has 2 samples.")
    chinese_quantities = articles._quantities("第二阶段", strict=True)
    check("ordinal_default", "第二阶段", "2nd stage")
    assert articles._quantities("第二阶段", strict=True) == chinese_quantities

    for text in ("从2增加到5", "2018年9月", "数十亿美元"):
        collected = []
        assert articles._quantities(text, strict=True) == articles._quantities(
            text, strict=True, occurrences=collected
        )
        assert collected


def test_english_quantity_validation_handles_saved_som_decade_and_percent_range():
    check = english._check_quantities
    saved_decade_claim = "保险与金融领域三十年来积累的私有机器学习系统"
    saved_growth_paragraph = (
        "作者以马来西亚和印度尼西亚为例，指出该地区毛承保保费年增长5%至8%，"
        "市场扩张快、数据稀疏、历史经验有限，因此结构简单、定价透明的成数分保更具优势。"
    )

    check(
        "saved_som_decade",
        saved_decade_claim,
        "Private machine learning systems built over three decades.",
    )
    check(
        "saved_som_growth",
        saved_growth_paragraph,
        "Gross Underwritten Premium grew 5-to-8 percent annually in Malaysia and Indonesia.",
    )
    check("signed_percent_range", "从-5%到8%", "from -5% to 8%")

    with pytest.raises(ValueError, match="number_mismatch"):
        check("wrong_decade_value", "三十年来", "For two decades")
    with pytest.raises(ValueError, match="number_mismatch"):
        check("years_are_not_decades", "三十年来", "For three years")
    with pytest.raises(ValueError, match="number_mismatch"):
        check("wrong_percent_lower_bound", "年增长5%至8%", "5-to-6 percent")
    with pytest.raises(ValueError, match="number_mismatch"):
        check("wrong_percent_upper_bound", "年增长5%至8%", "5-to-9 percent")
    with pytest.raises(ValueError, match="number_mismatch"):
        check("percent_unit_missing", "年增长5%至8%", "5-to-8")
    with pytest.raises(ValueError, match="number_mismatch"):
        check("percent_unit_changed", "年增长5%至8%", "5-to-8 USD")
    with pytest.raises(ValueError, match="number_mismatch"):
        check("percent_precision_changed", "年增长5%至8%", "5.0-to-8.0 percent")


def test_english_quantity_validation_handles_saved_primer_next_step_phrase():
    check = english._check_quantities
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
    check(
        "saved_primer_call_1",
        saved_call_1,
        "The source distinguishes a language model from an agent, which observes results and "
        "decides what to do next. Traditional automation handles deterministic actuarial work "
        "well, while investigation includes interpreting inconsistent inputs and deciding which "
        "of several approved approaches applies.",
    )
    check(
        "saved_primer_call_2",
        saved_call_2,
        "A language model is a text processor; an agent has a goal, a set of tools, relevant "
        "context, and a feedback loop to observe results and decide what to do next.",
    )
    check("explicit_one_step", "只有一步", "There is only one step.")
    check("two_next_steps", "下两步", "the next two steps")
    check("first_step_ordinal", "第一步", "the first step")
    check("arabic_step_ordinal", "第1步", "the 1st step")
    with pytest.raises(ValueError, match="number_mismatch"):
        check("missing_explicit_one", "只有一步", "There is a next step.")
    with pytest.raises(ValueError, match="number_mismatch"):
        check("fabricated_one", "下一步", "take one step next")


def test_second_call_receives_bounded_correction_and_does_not_refresh_chinese_budget(storage):
    draft = _draft(storage)
    generator = Generator(outputs=[lambda messages: _valid_response(messages, first_number="999")])
    receipt = EnglishTranslationService(storage, generator=generator).run(
        interpretation_ids=[draft["interpretation_id"]]
    )
    assert len(generator.calls) == 2
    assert receipt["provider_calls"] == 2
    assert generator.calls[1]["messages"][-1]["content"].startswith(
        "Return the complete corrected English JSON from the saved Chinese material."
    )
    assert "english_claim_1_1_number_mismatch" in generator.calls[1]["messages"][-1]["content"]
    assert sum(len(message["content"]) for message in generator.calls[1]["messages"]) <= 32_000
    assert (
        sum(
            len(message["content"].encode("utf-8")) + 16
            for message in generator.calls[1]["messages"]
        )
        + 6_000
        <= 40_000
    )
    saved = dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (draft["interpretation_id"],),
        ).fetchone()[0]
    )
    assert saved["status"] == "ready"
    assert saved["english_translation"]["status"] == "ready"
    repeated = EnglishTranslationService(storage, generator=generator).run(
        interpretation_ids=[draft["interpretation_id"]]
    )
    assert repeated["provider_calls"] == 2
    assert len(generator.calls) == 2


def test_false_evidence_marker_is_corrected_before_saved_ids_are_rendered(storage):
    draft = _draft(storage)

    def false_marker(messages):
        value = json.loads(_valid_response(messages))
        value["sections"][0]["paragraphs"][0] += " [e9]"
        return json.dumps(value)

    generator = Generator(outputs=[false_marker, _valid_response])
    receipt = EnglishTranslationService(storage, generator=generator).run(
        interpretation_ids=[draft["interpretation_id"]]
    )

    assert len(generator.calls) == 2
    assert receipt["provider_calls"] == 2
    assert receipt["slots"][0]["status"] == "ready"
    assert "unexpected_evidence_marker" in generator.calls[1]["messages"][-1]["content"]
    saved = dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (draft["interpretation_id"],),
        ).fetchone()[0]
    )
    assert saved["status"] == "ready"
    assert saved["body_markdown_zh"] == draft["body_markdown_zh"]
    assert saved["claims"][0]["evidence_ids"] == ["e1"]
    body = saved["english_translation"]["body_markdown_en"]
    assert "[e1]" in body
    assert "[e9]" not in body
    assert len(saved["english_translation"]["attempts"][0]["calls"]) == 2


def test_failed_translation_and_same_content_replay_cannot_renew_two_call_budget(storage):
    draft = _draft(storage)
    generator = Generator(
        outputs=[lambda messages: _valid_response(messages, first_number="999") for _ in range(2)]
    )
    first = EnglishTranslationService(storage, generator=generator).run(file_urls=[URL])
    assert first["provider_calls"] == 2
    assert first["slots"][0]["status"] == "failed"

    saved = dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (draft["interpretation_id"],),
        ).fetchone()[0]
    )
    legacy_diagnostic = "english_claim_1_1_number_mismatch".ljust(
        english.MAX_CORRECTION_DIAGNOSTIC_CHARS, "."
    )
    saved["english_translation"]["last_validation_error"] = legacy_diagnostic
    material = english._material(saved)
    messages = [
        {"role": "system", "content": english.PROMPT},
        {
            "role": "user",
            "content": json.dumps(material, ensure_ascii=False, separators=(",", ":")),
        },
    ]
    base_bytes = sum(len(message["content"].encode("utf-8")) + 16 for message in messages)
    saved["coverage"]["context_tokens"] = base_bytes + english.MAX_OUTPUT_TOKENS
    storage._conn.execute(
        "UPDATE article_interpretations SET payload_json=?::jsonb WHERE interpretation_id=?",
        (json.dumps(saved, ensure_ascii=False), draft["interpretation_id"]),
    )

    second = EnglishTranslationService(storage, generator=generator).run(file_urls=[URL])
    assert second["provider_calls"] == 2
    assert len(generator.calls) == 2
    assert second["slots"][0]["reason"] == "validation"
    saved = dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (draft["interpretation_id"],),
        ).fetchone()[0]
    )
    assert saved["english_translation"]["status"] == "failed"
    assert saved["english_translation"]["error"] == "validation"
    assert saved["english_translation"]["last_validation_error"] == legacy_diagnostic


def test_reserved_translation_call_survives_process_interruption_and_only_uses_remaining_call(
    storage, monkeypatch
):
    draft = _draft(storage)
    generator = Generator()
    with monkeypatch.context() as context:
        context.setattr(
            english,
            "_call_article_with_deadline",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(SystemExit("simulated interruption")),
        )
        with pytest.raises(SystemExit, match="simulated interruption"):
            EnglishTranslationService(storage, generator=generator).run(file_urls=[URL])

    interrupted = dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (draft["interpretation_id"],),
        ).fetchone()[0]
    )
    assert interrupted["english_translation"]["attempts"][0]["calls"][0]["status"] == "reserved"
    assert "last_validation_error" not in interrupted["english_translation"]
    material = english._material(interrupted)
    messages = [
        {"role": "system", "content": english.PROMPT},
        {
            "role": "user",
            "content": json.dumps(material, ensure_ascii=False, separators=(",", ":")),
        },
    ]
    base_bytes = sum(len(message["content"].encode("utf-8")) + 16 for message in messages)
    interrupted["coverage"]["context_tokens"] = base_bytes + english.MAX_OUTPUT_TOKENS
    storage._conn.execute(
        "UPDATE article_interpretations SET payload_json=?::jsonb WHERE interpretation_id=?",
        (json.dumps(interrupted, ensure_ascii=False), draft["interpretation_id"]),
    )
    resumed = EnglishTranslationService(storage, generator=generator).run(file_urls=[URL])
    assert resumed["provider_calls"] == 2
    assert len(generator.calls) == 1
    assert generator.calls[0]["messages"][-1]["role"] == "user"
    assert (
        "Return the complete corrected English JSON"
        not in generator.calls[0]["messages"][-1]["content"]
    )
    resumed_state = dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (draft["interpretation_id"],),
        ).fetchone()[0]
    )["english_translation"]
    assert sum(len(attempt["calls"]) for attempt in resumed_state["attempts"]) == english.MAX_CALLS


def test_provider_cleanup_stops_batch_and_blocks_same_content_on_later_day(storage):
    first = _draft(storage)
    second_url = "https://cas.example/research/second.pdf"
    second = _draft(storage, url=second_url)
    first_day = articles.datetime(2026, 11, 1, 0, 0, tzinfo=articles.timezone.utc)
    generator = Generator(error=ArticleRequestCleanupError("owned client did not close"))
    first_receipt = EnglishTranslationService(
        storage, generator=generator, now=lambda: first_day
    ).run(file_urls=[URL, second_url])
    assert first_receipt["status"] == "provider_cleanup"
    assert first_receipt["provider_calls"] == 1
    assert len(first_receipt["slots"]) == 1
    assert first_receipt["slots"][0]["reason"] == "provider_cleanup"
    assert len(generator.calls) == 1
    assert not dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (second["interpretation_id"],),
        ).fetchone()[0]
    ).get("english_translation")

    same_day = EnglishTranslationService(storage, generator=generator, now=lambda: first_day).run(
        file_urls=[URL, second_url]
    )
    assert same_day["status"] == "provider_cleanup"
    assert len(generator.calls) == 1

    next_day = first_day.replace(day=2)
    later = EnglishTranslationService(storage, generator=generator, now=lambda: next_day).run(
        file_urls=[URL]
    )
    assert later["status"] == "provider_cleanup"
    assert later["provider_calls"] == 0
    assert len(generator.calls) == 1
    saved = dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (first["interpretation_id"],),
        ).fetchone()[0]
    )
    assert saved["status"] == "ready"
    assert saved["english_translation"]["error"] == "provider_cleanup"


def test_authentication_failure_stops_remaining_english_batch(storage):
    _draft(storage)
    _draft(storage, url="https://cas.example/research/second.pdf")
    generator = Generator(error=LLMAuthenticationError("not authorized"))
    receipt = EnglishTranslationService(storage, generator=generator).run(
        file_urls=[URL, "https://cas.example/research/second.pdf"]
    )
    assert receipt["status"] == "authentication"
    assert receipt["provider_calls"] == 1
    assert len(receipt["slots"]) == 1
    assert len(generator.calls) == 1


def test_oversized_translation_input_shares_evidence_without_dropping_claims():
    quote = "Source excerpt " * 260
    shared = {"id": "e1", "quote": quote, "section": "Results"}
    optional = {"id": "e2", "quote": "Extra evidence.", "section": "Method"}
    claims = [
        {"text": f"测试陈述 {index}", "kind": "source", "evidence": [shared]} for index in range(10)
    ]
    claims[-1]["evidence"] = [optional, shared]
    source = {
        "title_zh": "样例",
        "sections": [{"role": "intro", "heading_zh": "摘要", "claims": claims}],
    }
    assert len(english._json(source)) > english.MAX_INPUT_CHARS
    draft = {"coverage": {"context_tokens": 128_000}}
    messages, _, _ = EnglishTranslationService._build_messages(None, source, draft)
    payload = json.loads(messages[1]["content"])
    contract = payload.pop("quantity_contract")
    assert contract["claim_1_1"] == [{"saved": "0", "unit": "number"}]
    shared_evidence = payload.pop("source_evidence")
    assert set(shared_evidence) == {"e1", "e2"}
    for section in payload["sections"]:
        for claim in section["claims"]:
            claim["evidence"] = [shared_evidence[key] for key in claim.pop("evidence_ids")]
    assert payload == source
    assert len(messages[1]["content"]) < len(english._json(source)) // 2

    draft["coverage"]["context_tokens"] = english.MAX_OUTPUT_TOKENS
    with pytest.raises(ValueError, match="english_translation_input_too_large"):
        EnglishTranslationService._build_messages(None, source, draft)


def test_translation_requires_room_for_its_bounded_correction(storage):
    draft = _draft(storage)
    material = english._material(draft)
    messages = [
        {"role": "system", "content": english.PROMPT},
        {
            "role": "user",
            "content": json.dumps(material, ensure_ascii=False, separators=(",", ":")),
        },
    ]
    base_bytes = sum(len(message["content"].encode("utf-8")) + 16 for message in messages)
    draft["coverage"]["context_tokens"] = base_bytes + english.MAX_OUTPUT_TOKENS
    storage._conn.execute(
        "UPDATE article_interpretations SET payload_json=?::jsonb WHERE interpretation_id=?",
        (json.dumps(draft, ensure_ascii=False), draft["interpretation_id"]),
    )
    generator = Generator(outputs=[lambda request: _valid_response(request, first_number="999")])
    receipt = EnglishTranslationService(storage, generator=generator).run(
        interpretation_ids=[draft["interpretation_id"]]
    )
    assert len(generator.calls) == 0
    assert receipt["provider_calls"] == 0
    assert receipt["slots"][0]["reason"] == "english_translation_input_too_large"


def test_fresh_translation_fits_at_exact_maximum_correction_reserve(storage):
    draft = _draft(storage)
    material = english._material(draft)
    messages = [
        {"role": "system", "content": english.PROMPT},
        {
            "role": "user",
            "content": json.dumps(material, ensure_ascii=False, separators=(",", ":")),
        },
    ]
    base_bytes = sum(len(message["content"].encode("utf-8")) + 16 for message in messages)
    assert english.MAX_CORRECTION_FEEDBACK_BYTES == (
        len(english.CORRECTION_FEEDBACK_PREFIX.encode("utf-8"))
        + english.MAX_CORRECTION_DIAGNOSTIC_CHARS * 4
        + 16
    )
    draft["coverage"]["context_tokens"] = (
        base_bytes + english.MAX_CORRECTION_FEEDBACK_BYTES + english.MAX_OUTPUT_TOKENS
    )
    storage._conn.execute(
        "UPDATE article_interpretations SET payload_json=?::jsonb WHERE interpretation_id=?",
        (json.dumps(draft, ensure_ascii=False), draft["interpretation_id"]),
    )
    generator = Generator()

    receipt = EnglishTranslationService(storage, generator=generator).run(
        interpretation_ids=[draft["interpretation_id"]]
    )

    assert len(generator.calls) == 1
    assert receipt["provider_calls"] == 1
    assert receipt["slots"][0]["status"] == "ready"


def test_saved_bounded_correction_resumes_with_one_remaining_content_call(storage):
    draft = _draft(storage)
    first_generator = Generator(
        outputs=[lambda messages: _valid_response(messages, first_number="999")]
    )
    stopped = EnglishTranslationService(
        storage,
        generator=first_generator,
        stop_check=lambda: bool(first_generator.calls),
    ).run(interpretation_ids=[draft["interpretation_id"]])
    assert len(first_generator.calls) == 1
    assert stopped["provider_calls"] == 1

    saved = dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (draft["interpretation_id"],),
        ).fetchone()[0]
    )
    translation = saved["english_translation"]
    assert translation["status"] == "queued"
    assert len(translation["attempts"][0]["calls"]) == 1
    assert translation["last_validation_error"].startswith("english_claim_1_1_number_mismatch")

    legacy_correction = "english_claim_1_1_number_mismatch".ljust(140, ".")
    feedback = english.CORRECTION_FEEDBACK_PREFIX + legacy_correction
    assert len(feedback.encode("utf-8")) == 243
    material = english._material(saved)
    messages = [
        {"role": "system", "content": english.PROMPT},
        {
            "role": "user",
            "content": json.dumps(material, ensure_ascii=False, separators=(",", ":")),
        },
    ]
    base_bytes = sum(len(message["content"].encode("utf-8")) + 16 for message in messages)
    saved["coverage"]["context_tokens"] = (
        base_bytes + len(feedback.encode("utf-8")) + 16 + english.MAX_OUTPUT_TOKENS
    )
    translation["last_validation_error"] = legacy_correction
    storage._conn.execute(
        "UPDATE article_interpretations SET payload_json=?::jsonb WHERE interpretation_id=?",
        (json.dumps(saved, ensure_ascii=False), draft["interpretation_id"]),
    )

    resume_generator = Generator()
    resumed = EnglishTranslationService(storage, generator=resume_generator).run(
        interpretation_ids=[draft["interpretation_id"]]
    )
    assert resumed["provider_calls"] == 2
    assert len(resume_generator.calls) == 1
    assert resume_generator.calls[0]["messages"][-1]["content"] == feedback
    saved = dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (draft["interpretation_id"],),
        ).fetchone()[0]
    )
    assert saved["english_translation"]["status"] == "ready"
    assert len(saved["english_translation"]["attempts"]) == 2
    assert sum(len(attempt["calls"]) for attempt in saved["english_translation"]["attempts"]) == 2


def test_manual_ready_chinese_replay_translates_once_and_skips_hidden_or_stale(storage):
    draft = _draft(storage)
    generator = Generator()
    first = EnglishTranslationService(storage, generator=generator).run(file_urls=[URL])
    assert len(generator.calls) == 1
    again = EnglishTranslationService(storage, generator=generator).run(file_urls=[URL])
    assert len(generator.calls) == 1
    assert again["provider_calls"] == 1

    hidden_url = "https://cas.example/research/hidden.pdf"
    _draft(storage, url=hidden_url)
    storage._conn.execute("UPDATE files SET local_path='' WHERE url=?", (hidden_url,))
    skipped = EnglishTranslationService(storage, generator=generator).run(file_urls=[hidden_url])
    assert all(slot["file_url"] != hidden_url for slot in skipped["slots"])
    assert len(generator.calls) == 1
    assert draft["interpretation_id"] == first["slots"][0]["interpretation_id"]


def test_manual_chinese_edit_during_translation_keeps_completed_english_stale(storage):
    draft = _draft(storage)
    original_body_sha256 = articles._hash(draft["body_markdown_zh"])

    def edit_chinese_body_during_call():
        from ai_actuarial.article_interpretations import update_interpretation_body

        update_interpretation_body(
            storage.database,
            interpretation_id=draft["interpretation_id"],
            payload={
                "file_url": draft["file_url"],
                "raw_sha256": draft["raw_sha256"],
                "markdown_sha256": draft["markdown_sha256"],
                "expected_body_sha256": original_body_sha256,
                "body_markdown_zh": "A new, manually edited Chinese interpretation.",
            },
            actor="operator-token",
        )

    generator = Generator(on_call=edit_chinese_body_during_call)
    receipt = EnglishTranslationService(storage, generator=generator).run(
        interpretation_ids=[draft["interpretation_id"]]
    )

    assert len(generator.calls) == 1
    assert receipt["slots"][0]["status"] == "skipped"
    assert receipt["slots"][0]["reason"] == "chinese_body_changed_during_translation"
    saved = dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (draft["interpretation_id"],),
        ).fetchone()[0]
    )
    translation = saved["english_translation"]
    assert saved["body_markdown_zh"] == "A new, manually edited Chinese interpretation."
    assert saved["manual_edit_revision"]
    assert translation["status"] == "stale"
    assert translation["source_body_sha256"] == original_body_sha256
    assert translation["source_manual_edit_revision"] == ""
    assert translation.get("body_markdown_en") is None
    assert read_english_interpretations(storage.database, file_url=URL) == []

    legacy_completion = dict(translation)
    legacy_completion.update(
        status="ready",
        title_en="Stale English title",
        body_markdown_en="Stale English body.",
        generated_at="2026-11-04T00:00:00+00:00",
    )
    legacy_completion.pop("source_body_sha256", None)
    legacy_completion.pop("source_manual_edit_revision", None)
    saved["english_translation"] = legacy_completion
    storage._conn.execute(
        "UPDATE article_interpretations SET payload_json=?::jsonb WHERE interpretation_id=?",
        (json.dumps(saved, ensure_ascii=False), draft["interpretation_id"]),
    )
    assert read_english_interpretations(storage.database, file_url=URL) == []


def test_manual_chinese_edit_blocks_translation_of_old_structured_claims(storage):
    existing = {
        "status": "ready",
        "title_en": "Translation from the generated claims",
        "body_markdown_en": "Translation based on the original structured claims.",
        "generated_at": "2026-11-03T00:00:00+00:00",
        "attempts": [],
    }
    draft = _draft(storage, existing_translation=existing)
    claims_before = draft["claims"]
    original_body_sha256 = articles._hash(draft["body_markdown_zh"])
    manually_edited_body = draft["body_markdown_zh"].replace("中文正文。", "手工修订正文。", 1)
    edit = articles.update_interpretation_body(
        storage.database,
        interpretation_id=draft["interpretation_id"],
        payload={
            "file_url": draft["file_url"],
            "raw_sha256": draft["raw_sha256"],
            "markdown_sha256": draft["markdown_sha256"],
            "expected_body_sha256": original_body_sha256,
            "body_markdown_zh": manually_edited_body,
        },
        actor="operator-token",
    )
    edited = dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (draft["interpretation_id"],),
        ).fetchone()[0]
    )
    assert edited["claims"] == claims_before
    assert edited["english_translation"]["status"] == "stale"

    generator = Generator()
    receipt = EnglishTranslationService(storage, generator=generator).run(
        interpretation_ids=[draft["interpretation_id"]]
    )

    assert generator.calls == []
    assert receipt["provider_calls"] == 0
    assert receipt["slots"][0]["status"] == "skipped"
    assert receipt["slots"][0]["reason"] == "manual_chinese_edit_requires_claim_refresh"
    saved = dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (draft["interpretation_id"],),
        ).fetchone()[0]
    )
    assert saved["claims"] == claims_before
    assert saved["english_translation"]["status"] == "stale"
    assert (
        saved["english_translation"].get("source_manual_edit_revision")
        != edit["manual_edit_revision"]
    )
    assert read_english_interpretations(storage.database, file_url=URL) == []


def test_manual_revision_requires_review_of_the_current_english_text(storage):
    draft = _draft(storage)
    manually_edited_body = draft["body_markdown_zh"].replace("中文正文。", "手工修订正文。", 1)
    edit = articles.update_interpretation_body(
        storage.database,
        interpretation_id=draft["interpretation_id"],
        payload={
            "file_url": draft["file_url"],
            "raw_sha256": draft["raw_sha256"],
            "markdown_sha256": draft["markdown_sha256"],
            "expected_body_sha256": articles._hash(draft["body_markdown_zh"]),
            "body_markdown_zh": manually_edited_body,
        },
        actor="operator-token",
    )
    saved = dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (draft["interpretation_id"],),
        ).fetchone()[0]
    )
    saved["english_translation"] = {
        "status": "ready",
        "title_en": "Old claims translated as current",
        "body_markdown_en": "This translation used structured claims from before the manual edit.",
        "generated_at": "2026-11-04T00:00:00+00:00",
        "source_body_sha256": articles._hash(manually_edited_body),
        "source_manual_edit_revision": edit["manual_edit_revision"],
        "attempts": [],
    }
    storage._conn.execute(
        "UPDATE article_interpretations SET payload_json=?::jsonb WHERE interpretation_id=?",
        (json.dumps(saved, ensure_ascii=False), draft["interpretation_id"]),
    )

    assert read_english_interpretations(storage.database, file_url=URL) == []

    reviewed = saved["english_translation"]
    reviewed.update(
        title_en="Reviewed English title",
        body_markdown_en="This translation reflects the revised Chinese text.",
    )
    reviewed["editorial_revision_sha256"] = english.editorial_revision_digest(saved, reviewed)
    storage._conn.execute(
        "UPDATE article_interpretations SET payload_json=?::jsonb WHERE interpretation_id=?",
        (json.dumps(saved, ensure_ascii=False), draft["interpretation_id"]),
    )
    [visible] = read_english_interpretations(storage.database, file_url=URL)
    assert visible["body_markdown_en"] == reviewed["body_markdown_en"]

    reviewed["body_markdown_en"] = "This replacement has not been reviewed."
    storage._conn.execute(
        "UPDATE article_interpretations SET payload_json=?::jsonb WHERE interpretation_id=?",
        (json.dumps(saved, ensure_ascii=False), draft["interpretation_id"]),
    )
    assert read_english_interpretations(storage.database, file_url=URL) == []


def test_source_change_during_translation_does_not_make_a_second_call_or_ready_english(storage):
    draft = _draft(storage)
    generator = Generator(
        on_call=lambda: storage._conn.execute("UPDATE files SET local_path='' WHERE url=?", (URL,))
    )
    receipt = EnglishTranslationService(storage, generator=generator).run(file_urls=[URL])
    assert len(generator.calls) == 1
    assert receipt["slots"][0]["status"] == "skipped"
    saved = dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (draft["interpretation_id"],),
        ).fetchone()[0]
    )
    assert saved["status"] == "ready"
    assert saved["english_translation"]["status"] == "failed"
    assert saved["english_translation"]["error"] == "source_version_no_longer_current"


@pytest.mark.parametrize("mutation", ["hidden", "markdown_changed"])
def test_invalid_translation_rechecks_source_before_reserving_second_call(storage, mutation):
    draft = _draft(storage)
    call_count = 0

    def change_source_on_first_call():
        nonlocal call_count
        call_count += 1
        if call_count != 1:
            return
        if mutation == "hidden":
            storage._conn.execute("UPDATE files SET local_path='' WHERE url=?", (URL,))
        else:
            markdown = storage._conn.execute(
                "SELECT markdown_content FROM catalog_items WHERE file_url=?", (URL,)
            ).fetchone()[0]
            storage._conn.execute(
                "UPDATE catalog_items SET markdown_content=? WHERE file_url=?",
                (markdown + "\nChanged source version.", URL),
            )

    generator = Generator(
        outputs=["{}", lambda messages: _valid_response(messages)],
        on_call=change_source_on_first_call,
    )
    receipt = EnglishTranslationService(storage, generator=generator).run(file_urls=[URL])

    assert len(generator.calls) == 1
    assert receipt["provider_calls"] == 1
    assert receipt["slots"][0]["status"] == "skipped"
    assert receipt["slots"][0]["reason"] == "source_version_no_longer_current"
    saved = dict(
        storage._conn.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (draft["interpretation_id"],),
        ).fetchone()[0]
    )
    translation = saved["english_translation"]
    assert translation["status"] == "failed"
    assert translation["error"] == "source_version_no_longer_current"
    assert len(translation["attempts"][0]["calls"]) == 1


def _request(*, database, config, file_url, locale="en"):
    return SimpleNamespace(
        query_params={"file_url": file_url, "locale": locale},
        app=SimpleNamespace(
            state=SimpleNamespace(database=database, db_path=database, site_config=config)
        ),
    )


def test_local_english_api_allowlists_reader_fields(storage):
    draft = _draft(storage)
    EnglishTranslationService(storage, generator=Generator()).run(
        interpretation_ids=[draft["interpretation_id"]]
    )
    response = api.api_article_interpretations(
        _request(database=storage.database, config={}, file_url=URL)
    )
    item = response["interpretations"][0]
    assert item["title_en"] == "Research interpretation"
    assert set(item) == {
        "truncated",
        "requires_login",
        "interpretation_id",
        "title_en",
        "body_markdown_en",
        "generated_at",
        "file_url",
        "raw_sha256",
        "markdown_sha256",
        "china_article_url",
        "references",
    }
    assert "attempts" not in item and "english_translation" not in item


def test_overseas_proxy_requires_exact_current_identity_and_forwards_no_browser_credentials(
    monkeypatch,
):
    local_identity = {"file_url": URL, "raw_sha256": "raw", "markdown_sha256": "md"}
    monkeypatch.setattr(api, "read_current_article_identity", lambda _db, _url: local_identity)
    monkeypatch.setattr(api, "_has_local_manual_edit", lambda _request, _url: False)
    calls = []

    class Reply:
        status_code = 200

        def json(self):
            return {
                "interpretations": [
                    {
                        **local_identity,
                        "interpretation_id": "public-id",
                        "title_en": "English title",
                        "body_markdown_en": "English body",
                        "generated_at": "2026-11-01T00:00:00Z",
                        "china_article_url": CHINA_URL,
                        "references": {"original_title": "Original title", "evidence": ["private"]},
                        "attempts": ["private"],
                        "english_translation": {"state": "private"},
                    }
                ]
            }

    def get(url, **kwargs):
        calls.append((url, kwargs))
        return Reply()

    monkeypatch.setattr(api.requests, "get", get)
    config = {
        "article_interpretation": {
            "english_proxy": {"enabled": True, "china_origin": "https://aiactuary.cn"}
        }
    }
    response = api.api_article_interpretations(
        _request(database="local-test-db", config=config, file_url=URL)
    )
    assert len(response["interpretations"]) == 1
    assert "attempts" not in response["interpretations"][0]
    assert "english_translation" not in response["interpretations"][0]
    assert "evidence" not in response["interpretations"][0]["references"]
    url, kwargs = calls[0]
    assert url == "https://aiactuary.cn/api/article-interpretations"
    assert kwargs == {
        "params": {"file_url": URL, "locale": "en"},
        "timeout": (2.0, 2.0),
        "allow_redirects": False,
    }

    class Mismatch(Reply):
        def json(self):
            value = super().json()
            value["interpretations"][0]["markdown_sha256"] = "stale"
            return value

    monkeypatch.setattr(api.requests, "get", lambda *_args, **_kwargs: Mismatch())
    assert api.api_article_interpretations(
        _request(database="local-test-db", config=config, file_url=URL)
    ) == {"interpretations": []}


def test_overseas_proxy_fails_closed_for_hidden_article_or_untrusted_origin(monkeypatch):
    calls = []
    monkeypatch.setattr(api, "read_current_article_identity", lambda _db, _url: None)
    monkeypatch.setattr(api, "_has_local_manual_edit", lambda _request, _url: False)
    monkeypatch.setattr(api.requests, "get", lambda *args, **kwargs: calls.append((args, kwargs)))
    config = {
        "article_interpretation": {
            "english_proxy": {"enabled": True, "china_origin": "https://aiactuary.cn"}
        }
    }
    assert api.api_article_interpretations(
        _request(database="local-test-db", config=config, file_url=URL)
    ) == {"interpretations": []}
    assert calls == []
    invalid = {
        "article_interpretation": {
            "english_proxy": {"enabled": True, "china_origin": "http://aiactuary.cn"}
        }
    }
    assert api.api_article_interpretations(
        _request(database="local-test-db", config=invalid, file_url=URL)
    ) == {"interpretations": []}
    assert calls == []

    config = {
        "article_interpretation": {
            "english_proxy": {"enabled": True, "china_origin": "https://aiactuary.cn"}
        }
    }
    monkeypatch.setattr(
        api,
        "read_current_article_identity",
        lambda _db, _url: {"file_url": URL, "raw_sha256": "raw", "markdown_sha256": "md"},
    )
    monkeypatch.setattr(
        api.requests, "get", lambda *_args, **_kwargs: (_ for _ in ()).throw(api.requests.Timeout())
    )
    assert api.api_article_interpretations(
        _request(database="local-test-db", config=config, file_url=URL)
    ) == {"interpretations": []}


def test_task_runtime_runs_enabled_translation_after_chinese_and_strips_scheduled_url(
    storage, tmp_path, monkeypatch
):
    from ai_actuarial import article_interpretation_english as en_articles
    from ai_actuarial import article_interpretations as cn_articles
    from ai_actuarial import task_runtime

    calls = []
    chinese_status = {"value": "complete"}

    class ChineseService:
        def __init__(self, *_args, **_kwargs):
            pass

        def run(self, **kwargs):
            calls.append(("chinese", kwargs))
            return {
                "status": chinese_status["value"],
                "slots": [{"status": "ready", "interpretation_id": "current-cn"}],
            }

    class EnglishService:
        def __init__(self, *_args, **_kwargs):
            pass

        def run(self, **kwargs):
            calls.append(("english", kwargs))
            return {"status": "complete", "receipt_type": "english_translation"}

    monkeypatch.setattr(cn_articles, "ArticleInterpretationService", ChineseService)
    monkeypatch.setattr(en_articles, "EnglishTranslationService", EnglishService)
    runtime = task_runtime.NativeTaskRuntime(
        ready_data_database=storage.database,
        data_root=tmp_path,
    )
    runtime._site_config_override = {
        "paths": {"download_dir": str(tmp_path)},
        "article_interpretation": {
            "environment": "china",
            "english_translation": {"enabled": True},
        },
    }
    runtime._stop_requested = lambda _task_id: False

    result = runtime._run_collection("manual-task", "article_interpretation", {"file_url": URL})
    assert result.success
    assert result.metadata["status"] == "complete"
    assert result.metadata["english_translation"]["receipt_type"] == "english_translation"
    assert calls[0] == ("chinese", {"retry_id": None, "file_url": URL})
    assert calls[1][0] == "english"
    assert calls[1][1]["interpretation_ids"] == ["current-cn"]
    assert calls[1][1]["file_urls"] == [URL]

    calls.clear()
    monkeypatch.setattr(
        "ai_actuarial.api.services.ops_read.get_schedule_status",
        lambda _scheduler: {"jobs": []},
    )
    runtime._run_collection(
        "scheduled-task",
        "article_interpretation",
        {"scheduled": True, "schedule_name": "daily", "file_url": URL},
    )
    assert calls[0] == ("chinese", {"retry_id": None, "file_url": None})
    assert calls[1][1]["file_urls"] == []

    calls.clear()
    runtime._site_config_override = {
        "paths": {"download_dir": str(tmp_path)},
        "article_interpretation": {
            "environment": "local",
            "english_translation": {"enabled": True},
        },
    }
    result = runtime._run_collection("local-task", "article_interpretation", {"file_url": URL})
    assert result.metadata.get("english_translation") is None
    assert [kind for kind, _kwargs in calls] == ["chinese"]

    calls.clear()
    chinese_status["value"] = "provider_cleanup"
    runtime._site_config_override["article_interpretation"]["environment"] = "china"
    result = runtime._run_collection("cleanup-task", "article_interpretation", {"file_url": URL})
    assert result.metadata.get("english_translation") is None
    assert [kind for kind, _kwargs in calls] == ["chinese"]


def test_translation_prompt_exposes_numeric_contract_without_relaxing_input_limit(
    monkeypatch,
):
    source = {
        "title_zh": "保险模型",
        "sections": [
            {
                "role": "intro",
                "heading_zh": "背景",
                "claims": [
                    {
                        "text": "这是业务审查的一部分。",
                        "kind": "source",
                        "evidence": [],
                    },
                    {
                        "text": "报告版权年份为2021年。",
                        "kind": "source",
                        "evidence": [
                            {"id": "E4", "quote": "Policy count: 2021.", "section": "Results"},
                            {"id": "E5", "quote": "Copyright © 2021. Policy count: 799."},
                        ],
                    },
                ],
            }
        ],
    }
    messages, _, _ = english.EnglishTranslationService._build_messages(
        None, source, {"coverage": {"context_tokens": 128_000}}, prior_calls=1
    )
    assert json.loads(messages[1]["content"])["quantity_contract"] == {
        "claim_1_2": [{"saved": "2021年", "unit": "year", "cited": ["E5", "2021"]}],
    }
    assert "the year YYYY" in messages[0]["content"]
    original_chars = len(english.PROMPT) + len(english._json(source))
    monkeypatch.setattr(english, "MAX_INPUT_CHARS", original_chars)
    fallback, _, _ = english.EnglishTranslationService._build_messages(
        None, source, {"coverage": {"context_tokens": 128_000}}, prior_calls=1
    )
    assert fallback == [
        {"role": "system", "content": english.PROMPT},
        {"role": "user", "content": english._json(source)},
    ]

    for claim in source["sections"][0]["claims"]:
        claim["text"] = "报告讨论保险模型。"
    monkeypatch.setattr(english, "MAX_INPUT_CHARS", 32_000)
    messages, _, _ = english.EnglishTranslationService._build_messages(
        None, source, {"coverage": {"context_tokens": 128_000}}, prior_calls=1
    )
    assert json.loads(messages[1]["content"])["quantity_contract"] == {}


def test_translation_prefers_compact_quantity_contract_to_unlabelled_full_input(monkeypatch):
    evidence = {"id": "e1", "quote": "Source evidence " * 100, "section": "Results"}
    source = {
        "title_zh": "样例",
        "sections": [
            {
                "role": "intro",
                "heading_zh": "背景",
                "claims": [
                    {"text": "结果为1。", "kind": "source", "evidence": [evidence]},
                    {"text": "报告在2021年发布。", "kind": "source", "evidence": [evidence]},
                ],
            }
        ],
    }
    monkeypatch.setattr(
        english, "MAX_INPUT_CHARS", len(english.PROMPT) + len(english._json(source))
    )
    messages, _, _ = EnglishTranslationService._build_messages(
        None, source, {"coverage": {"context_tokens": 128_000}}, prior_calls=1
    )
    payload = json.loads(messages[1]["content"])
    assert payload["source_evidence"] == {"e1": evidence}
    assert payload["quantity_contract"]["claim_1_2"] == [{"saved": "2021年", "unit": "year"}]


@pytest.mark.parametrize(
    ("original", "translated"),
    [
        ("行为只是客户情况的一部分。", "Behavior is only part of a customer's circumstances."),
        ("行为只是客户情况的一部分。", "Behavior is only one part of a customer's circumstances."),
        (
            "行为只是客户情况的一部分。",
            "Behavior is only one component of a customer's circumstances.",
        ),
        ("客户需要满足的一项门槛高于10%。", "Customers face one threshold higher than 10%."),
        ("投保仅一项门槛。", "Applicants face only one threshold."),
        ("资格审查共有一项门槛。", "Qualification has a total of one threshold."),
        ("这是唯一的一项门槛。", "This is the only one threshold."),
        ("客户只需满足一项门槛。", "Customers need to meet just one threshold."),
        ("这不是一项研究，而是两项研究。", "This was not one study but two studies."),
        ("这不是一项研究，是两项研究。", "This was not one study. There were two studies."),
        ("这是两项研究，而不是一项研究。", "These were two studies, rather than one study."),
        (
            "这些是两个研究项目，而不是一项研究。",
            "These were two research projects, rather than one study.",
        ),
        (
            "这些是2类方案，而不是一项研究。",
            "These were two types of proposals, rather than one study.",
        ),
        (
            "这些是2份研究报告，而不是一项研究。",
            "These were two research reports, rather than one study.",
        ),
        ("需要进一步说明。", "Further clarification is needed."),
        (
            "一方面讨论定价，另一方面讨论准备金。",
            "On the one hand, it covers pricing, and on the other, reserving.",
        ),
        ("不能把某个案例的表现当作规律。", "The outcome of one case cannot be generalized."),
        ("不能把某个案例的结果当作规律。", "The results from one case cannot be generalized."),
        ("输入输出一一对应。", "Inputs map to outputs one-to-one."),
        ("适用于二分类和多分类。", "Suited to two-class and multiclass classification."),
        ("举出的情形是小型保险公司。", "One example is a small insurer."),
        ("未把某一职位规定为通用答案。", "No rule prescribes any one position for this role."),
        ("这是学习的一项门槛。", "This is one barrier to learning."),
        ("一项早期研究使用车险数据。", "One early study used auto insurance data."),
        ("一项研究足以验证。", "One study is enough to verify it."),
        (
            "一项研究支持提高费率。两项研究反对。",
            "One study supports a rate increase. Two studies oppose it.",
        ),
    ],
)
def test_indefinite_phrases_keep_their_meaning_without_creating_counts(original, translated):
    english._check_quantities("claim", original, translated)


@pytest.mark.parametrize(
    ("original", "translated"),
    [
        ("需要进一步明确标准。", "One reasonable standard is needed."),
        ("采用各类方法。", "On the one hand, it covers pricing."),
        ("不能把某个案例的表现当作规律。", "Only one case was reported."),
        ("研究采用某个案例。", "We studied one case only."),
        ("研究采用某个案例。", "We studied one case, and no others."),
        ("研究采用某个案例。", "We studied one case."),
        ("研究采用某个案例。", "We studied one case in total."),
        ("研究采用某个案例。", "We studied one case altogether."),
        ("研究采用某个案例的结果。", "We used the results of one case in total."),
        ("研究采用某个案例的结果。", "We used the results of one case altogether."),
        ("研究采用某个案例的结果。", "We used the results of one case, in total."),
        ("这不是一项研究，而是两项研究。", "This was not a study but two studies."),
        ("这不是一项研究，是两项研究。", "This was not a study. There were two studies."),
        ("这是两项研究，而不是一项研究。", "These were two studies rather than a study."),
        (
            "这些是两个研究项目，而不是一项研究。",
            "These were two research projects, rather than a study.",
        ),
        (
            "这些是2类方案，而不是一项研究。",
            "These were two types of proposals, rather than a study.",
        ),
        (
            "这些是2份研究报告，而不是一项研究。",
            "These were two research reports, rather than a study.",
        ),
        (
            "这些是两类方案，而不是一项研究。",
            "These were distinct types of proposals, rather than a study.",
        ),
        (
            "这些是两份研究报告，而不是一项研究。",
            "These were research reports, rather than a study.",
        ),
        ("投保仅一项门槛。", "Applicants face a threshold."),
        ("资格审查共有一项门槛。", "Qualification has a threshold."),
        ("这是唯一的一项门槛。", "This is a threshold."),
        ("资格审查设有一项门槛。", "Qualification has a threshold."),
        ("客户只需满足一项门槛。", "Customers need to meet a threshold."),
        ("不能把某个案例的表现当作规律。", "One case was compared with one case."),
        ("行为是客户情况的一部分。", "Behavior is exactly one part of a customer's circumstances."),
        ("行为只是客户情况的一部分。", "Behavior is only one part of that and one part of that."),
        ("输入输出一一对应。", "Inputs map one-to-one to one output."),
        ("适用于二分类。", "Suited to two-class classification using two models."),
        ("只有一项研究。", "A study was conducted."),
        ("结果是1。", "There was a result."),
        ("一项研究足以验证。", "A study is enough to verify it."),
        (
            "一项研究支持提高费率。两项研究反对。",
            "Research supports a rate increase. Two studies oppose it.",
        ),
    ],
)
def test_indefinite_phrases_do_not_override_added_or_missing_counts(original, translated):
    with pytest.raises(ValueError, match="number_mismatch"):
        english._check_quantities("claim", original, translated)


@pytest.mark.parametrize("separator", ["，", "；", "而"])
def test_parallel_research_counts_require_both_values(separator):
    original = f"一项研究支持将费率上调4.5%{separator}两项研究反对。"
    english._check_quantities(
        "claim",
        original,
        "One study supports increasing rates by 4.5%, while two studies oppose it.",
    )
    with pytest.raises(ValueError, match="number_mismatch"):
        english._check_quantities(
            "claim",
            original,
            "Research supports increasing rates by 4.5%, while two studies oppose it.",
        )


def test_third_party_insurance_is_not_a_parallel_count():
    original = "一项早期车联网研究使用比利时保险公司的第三方责任险数据。"
    english._check_quantities(
        "claim",
        original,
        "An early telematics study used a Belgian insurer's third-party liability data.",
    )


def test_a_studys_own_sample_count_does_not_make_the_study_count_explicit():
    english._check_quantities(
        "claim", "一项早期研究使用了3个变量。", "An early study used 3 variables."
    )


def test_balanced_hands_allow_decimal_points_and_still_validate_the_percentages():
    original = "一方面赔付率为4.5%，另一方面为5%。"
    translated = "On the one hand, the loss ratio was 4.5%, and on the other hand, it was 5%."
    english._check_quantities("claim", original, translated)
    for wrong in (
        translated.replace("4.5%", "4.6%"),
        translated.replace("5%.", "5.0%."),
        "On the one hand, the loss ratio was 4.5%. Later, it was 5%.",
    ):
        with pytest.raises(ValueError, match="number_mismatch"):
            english._check_quantities("claim", original, wrong)


def test_calendar_aliases_require_a_matching_cited_year_and_calendar_context():
    original = "报告版权年份为2021年。"
    natural = "The report's copyright year is 2021."
    evidence = [{"id": "E4", "quote": "Copyright © 2021."}]
    english._check_quantities("claim", original, natural, evidence)
    year_of = "The report has a copyright year of 2021."
    english._check_quantities("claim", original, year_of, evidence)
    for wrong in ([], [{"id": "E5", "quote": "Sample count: 2021. Copyright © 2019."}]):
        with pytest.raises(ValueError, match="number_mismatch"):
            english._check_quantities("claim", original, natural, wrong)
        with pytest.raises(ValueError, match="number_mismatch"):
            english._check_quantities("claim", original, year_of, wrong)
    for wrong in (
        "The sample count is 2021.",
        "The report's copyright year is 2022.",
        "The report has a copyright year of 2022.",
        "The report's copyright year is 2021. Sample count: 2021.",
    ):
        with pytest.raises(ValueError, match="number_mismatch"):
            english._check_quantities("claim", original, wrong, evidence)
    with pytest.raises(ValueError, match="number_mismatch"):
        english._check_quantities("claim", "观察期为2021年。", natural, [])


def test_event_year_uses_a_unique_cited_name_and_keeps_other_quantities():
    original = "文章为地方精算协会2024年保险风险论坛准备，赔付率为3.0%。"
    evidence = [
        {
            "id": "E5",
            "quote": "The paper was prepared for the Regional Actuarial Society 2024 Insurance Risk Forum.",
        },
        {"id": "E8", "quote": "The loss ratio was 3.0%."},
    ]
    event = "Regional Actuarial Society 2024 Insurance Risk Forum"
    translation = f"The paper was prepared for the {event}; the loss ratio was 3.0%."
    for worded in (event, event.replace("2024 ", "") + " in the year 2024"):
        english._check_quantities("claim", original, translation.replace(event, worded), evidence)
    for worded in (
        f"The {event} was the intended audience for the paper; the loss ratio was 3.0%.",
        translation.replace(event, event + " in Canada"),
        translation.replace(event + ";", event.replace("2024 ", "") + " in 2024 and"),
        translation.replace(event, event.replace("2024 ", "") + ", which took place in 2024"),
    ):
        english._check_quantities("claim", original, worded, evidence)

    material = {
        "title_zh": "赔付率",
        "sections": [
            {
                "role": "intro",
                "heading_zh": "背景",
                "claims": [{"text": original, "kind": "source", "evidence": evidence}],
            }
        ],
    }
    messages, _, _ = EnglishTranslationService._build_messages(None, material, {})
    contract = json.loads(messages[1]["content"])["quantity_contract"]
    assert contract["claim_1_1"] == [
        {"saved": "2024年", "unit": "year", "cited": ["E5", event], "context": "event"},
        {"saved": "3.0%", "unit": "percent", "cited": ["E8", "3.0%"]},
    ]
    assert english.CONTEXTUAL_YEAR_INSTRUCTIONS in messages[0]["content"]

    for rewritten in (
        "Regional Actuarial Society 2023 Insurance Risk Forum",
        "Regional Actuarial Society Other Forum in 2024",
        "Different Society 2024 Insurance Risk Forum",
        "2024 years",
        "2024 attendees",
        "the sample code 2024",
        f"{event} participants",
        f"{event.replace('2024 ', '')}, followed by publication in 2024",
        f"{event.replace('2024 ', '')}, where the paper was published in 2024",
    ):
        with pytest.raises(ValueError, match="claim_number_mismatch") as caught:
            english._check_quantities(
                "claim", original, translation.replace(event, rewritten), evidence
            )
        feedback = english._correction_feedback(str(caught.value))
        assert f"from E5: {event}" in (feedback or "")

    for other in (
        [],
        [{"id": "E1", "quote": "The number of records was 2024."}],
        [{"id": "E1", "quote": "The paper was prepared for the 2024 Other Forum."}],
        [*evidence, {"id": "E9", "quote": "The 2024 Other Forum."}],
    ):
        with pytest.raises(ValueError, match="number_mismatch"):
            english._check_quantities("claim", original, translation, other)
    with pytest.raises(ValueError, match="number_mismatch"):
        english._check_quantities("claim", original, translation.replace("3.0%", "3%"), evidence)
    with pytest.raises(ValueError, match="number_mismatch"):
        english._check_quantities(
            "claim",
            original,
            translation.replace(event, f"{event}, with another 2024 attendees"),
            evidence,
        )
    ambiguous = [*evidence, {"id": "E9", "quote": "The Alternative Research Forum in 2024."}]
    explicit_event = event.replace("2024 ", "") + " in the year 2024"
    english._check_quantities(
        "claim", original, translation.replace(event, explicit_event), ambiguous
    )
    material["sections"][0]["claims"][0]["evidence"] = ambiguous
    assert "cited" not in english._quantity_contract(material)["claim_1_1"][0]
    with pytest.raises(ValueError, match="multiple cited event names"):
        english._check_quantities(
            "claim", original, translation.replace(event, "Fraud Forum in 2024"), ambiguous
        )
    with pytest.raises(ValueError, match="multiple cited event names"):
        english._check_quantities("claim", original, translation, ambiguous)


def test_calendar_year_keeps_the_event_type_and_does_not_replace_publication_year():
    summit = "Actuarial Society 2025 Research Summit"
    evidence = [
        {"id": "E1", "quote": f"The paper was prepared for the {summit}."},
        {"id": "E2", "quote": "The 2025 Insurance Pricing Forum."},
    ]
    english._check_quantities(
        "claim",
        "报告为精算协会2025年研究峰会准备。",
        "The paper was prepared for the Actuarial Society Research Summit in the year 2025.",
        evidence,
    )
    for wrong_subject in (
        "本报告为精算师协会2025年定价论坛准备。",
        "报告2025年发布于研究峰会。",
    ):
        with pytest.raises(ValueError, match="number_mismatch"):
            english._check_quantities(
                "claim", wrong_subject, f"The paper was prepared for the {summit}.", evidence
            )
    english._check_quantities(
        "claim",
        "报告2025年发布于研究峰会。",
        "The paper was published in the year 2025 at the Research Summit.",
        evidence,
    )


def test_deliverable_year_is_separate_from_publication_year():
    original = "材料标注为2023年的交付文件，发表日期不明。"
    evidence = [{"id": "E4", "quote": "Pricing Standards Task Force Deliverable (2023)"}]
    for correct in (
        "This is a 2023 deliverable; publication date is unknown.",
        "It was the Pricing Standards Task Force Deliverable (2023).",
        "It was the Pricing Standards Task Force deliverable for the year 2023.",
    ):
        english._check_quantities("claim", original, correct, evidence)
    for wrong in (
        "The document was published in 2023.",
        "There were 2023 deliverables.",
        "It was the Fraud Task Force Deliverable (2023).",
        "It was the Fraud Task Force deliverable for the year 2023.",
    ):
        with pytest.raises(ValueError, match="number_mismatch"):
            english._check_quantities("claim", original, wrong, evidence)


def test_repeated_citations_to_the_same_event_keep_the_name_bound_to_its_year():
    original = "该文为精算师协会2025年全体精算师峰会准备。"
    event = "Actuaries Institute 2025 All-Actuaries Summit"
    event_only = "Actuaries Institute All-Actuaries Summit"
    evidence = [
        {"id": "E27", "quote": f"This paper has been prepared for the {event}."},
        {"id": "E28", "quote": f"The project was presented at the {event.replace('-', '‑')}."},
    ]
    for correct in (
        event,
        f"{event_only}, held in 2025",
        f"{event_only} held in 2025",
        f"{event_only}, which was held in 2025",
    ):
        english._check_quantities(
            "claim", original, f"The paper was prepared for the {correct}.", evidence
        )
    with pytest.raises(ValueError, match="number_mismatch.*E27"):
        english._check_quantities(
            "claim",
            original,
            "The paper was prepared for the Unrelated Finance Summit in 2025.",
            evidence,
        )
    material = {
        "title_zh": "背景",
        "sections": [{"heading_zh": "介绍", "claims": [{"text": original, "evidence": evidence}]}],
    }
    assert english._quantity_contract(material)["claim_1_1"][0]["cited"] == ["E27", event]


def test_year_in_the_cited_section_heading_is_a_fallback():
    original = "报告为精算协会2024年产险论坛准备。"
    title = "Regional Actuarial Society 2024 Property Insurance Forum"
    translated = f"The paper was prepared for the {title}."
    evidence = {
        "id": "E5",
        "quote": "The report discussed property insurance pricing.",
        "section": title,
    }
    english._check_quantities("claim", original, translated, [evidence])
    english._check_quantities("claim", original, translated, [evidence, evidence])
    english._check_quantities(
        "claim", original, translated, [evidence, {"id": "E2", "quote": translated}]
    )
    for additional in (
        [{"id": "E6", "quote": "The number of claims was 2024.", "section": title}],
        [evidence, {**evidence, "id": "E6"}],
        [evidence, {"id": "E6", "quote": "2024 Alternate Forum."}],
    ):
        with pytest.raises(ValueError, match="number_mismatch"):
            english._check_quantities("claim", original, translated, additional)


@pytest.mark.parametrize("period_suffix", ["", "期间"])
def test_data_year_period_preserves_endpoints_and_protects_against_counts(period_suffix):
    original = f"研究数据覆盖1999至2004年{period_suffix}；样本数为2004。"
    evidence = [{"id": "E2", "quote": "Our dataset covers the period 1999–2004."}]
    for dates in (
        "1999 to 2004",
        "the year 1999 through the year 2004",
        "the year 1999 through the year 2004 inclusive",
        "1999-2004",
    ):
        english._check_quantities(
            "claim", original, f"The data cover {dates}; the sample count was 2004.", evidence
        )
    for wrong in (
        "The data cover 2004 to 1999; the sample count was 2004.",
        "There were 1999 to 2004 claims; the sample count was 2004.",
        "The study was published in 1999 and revised in 2004; the sample count was 2004.",
        "The data cover 1999 to 2004; then the survey was published in 2004.",
        "The dataset costs from 1999 to 2004; the sample count was 2004.",
    ):
        with pytest.raises(ValueError, match="number_mismatch"):
            english._check_quantities("claim", original, wrong, evidence)


def test_data_period_cannot_move_to_an_unrelated_predicate():
    original = "寿险死亡率数据覆盖1999至2004年。"
    evidence = [{"id": "E4", "quote": "Mortality data cover the period 1999–2004."}]
    english._check_quantities("claim", original, "The mortality data cover 1999 to 2004.", evidence)
    with pytest.raises(ValueError, match="number_mismatch"):
        english._check_quantities(
            "claim",
            original,
            "The mortality data show that insurers cover claims from 1999 to 2004.",
            evidence,
        )


def test_calendar_year_and_elapsed_years_are_distinct_even_with_the_same_number():
    english._check_quantities("claim", "事故发生于1999年。", "The accident occurred in 1999.")
    english._check_quantities("claim", "项目为期1999年。", "The project lasts 1999 years.")
    for original, wrong in (
        ("事故发生于1999年。", "The accident lasted 1999 years."),
        ("事故发生于1999年。", "The accident lasted 1.999 thousand years."),
        ("项目为期1999年。", "The project was held in 1999."),
    ):
        with pytest.raises(ValueError, match="number_mismatch"):
            english._check_quantities("claim", original, wrong)


@pytest.mark.parametrize(
    ("original", "translation", "wrong"),
    [
        (
            "每一项叙述都能回链到数据。",
            "Every one of the narratives can be traced back to data.",
            "Only one of the narratives can be traced back to data.",
        ),
        (
            "每一项的增幅为4.5%。",
            "Each item grew by 4.5%.",
            "Each item grew by 4.6%.",
        ),
        (
            "类别彼此正交，使用独热编码。",
            "Categories are orthogonal to one another, using one hot encoding.",
            "One category alone is orthogonal, using one hot encoding.",
        ),
        (
            "关键是能否追溯转换。",
            "The issue is whether one can trace transformations.",
            "The issue is whether one can of paint is enough.",
        ),
        (
            "这两个程序可用于分析输入。",
            "In this example, one can examine the inputs using two programs.",
            "Of the two programs, one can examine the inputs.",
        ),
        (
            "可先审视来源。",
            "In actuarial applications, one can first examine data sources.",
            "One can contains the data.",
        ),
        (
            "2025年可以复核参数。",
            "In the year 2025, one can verify the parameters.",
            "In the year 2026, one can verify the parameters.",
        ),
        (
            "一条路径直接预测，另一条路径使用更新后的表示。",
            "One path predicts directly, while another uses the updated representation.",
            "Exactly one path predicts directly, while another uses the updated representation.",
        ),
        (
            "说明性例子：对一名驾驶人估算风险时，可以结合车辆信息。",
            "As an example, when estimating risk for a driver, the vehicle can be considered.",
            "As an example, risk is estimated for exactly one driver.",
        ),
        (
            "一条关键机制是将数据与输出关联。",
            "One key mechanism is linking input data and output.",
            "The program offers exactly one key mechanism.",
        ),
        (
            "一处用于演示。",
            "A passage is used for the demonstration.",
            "Only one passage is used for the demonstration.",
        ),
    ],
)
def test_semantic_number_classification(original, translation, wrong):
    english._check_quantities("claim", original, translation)
    with pytest.raises(ValueError, match="number_mismatch"):
        english._check_quantities("claim", original, wrong)


def test_correction_retains_semantic_instructions_and_a_short_diagnostic():
    material = {
        "title_zh": "机制",
        "sections": [
            {
                "role": "intro",
                "heading_zh": "结论",
                "claims": [{"text": "需要确定合理标准。", "kind": "source", "evidence": []}],
            }
        ],
    }
    with pytest.raises(ValueError, match="number_mismatch") as caught:
        english._check_quantities(
            "english_claim_1_1", "需要确定合理标准。", "One reasonable standard needs to be set."
        )
    messages, _, feedback = EnglishTranslationService._build_messages(
        None, material, {}, str(caught.value), 1
    )
    assert "Preserve measured counts" in messages[0]["content"]
    assert (
        "If 'one' is a pronoun or indefinite, use a/the/each. Keep explicit source counts."
        in feedback
    )
    for original, translated in (
        ("仅一名驾驶人获赔。", "A driver received a payment."),
        ("恰好一项关键机制可用。", "A key mechanism is available."),
        ("有二十一项重要机制是公开的。", "20 important mechanisms are public."),
    ):
        with pytest.raises(ValueError, match="number_mismatch"):
            english._check_quantities("claim", original, translated)


@pytest.mark.parametrize("classifier", ["份", "张", "条"])
def test_distributives_do_not_hide_an_explicit_classifier_count(classifier):
    original = f"每一项至少保留一{classifier}保单。"
    english._check_quantities("claim", original, "Each individual item keeps at least one policy.")
    with pytest.raises(ValueError, match="number_mismatch"):
        english._check_quantities(
            "claim", original, "Each individual item keeps at least two policies."
        )


@pytest.mark.parametrize(
    ("original", "translation", "quote", "wrong"),
    [
        (
            "约三分之一员工使用该工具。",
            "About one-third of employees use the tool.",
            "About one-third of Stripe's workforce had used the tool.",
            (
                "About one-third of customers use the tool.",
                "About two-thirds of employees use the tool.",
                "About one-fourth of employees use the tool.",
            ),
        ),
        (
            "四个业务线中的三个有所改善。",
            "Three of the four lines of business improved.",
            "There was improvement in three out of the four lines of business tested.",
            (
                "Three of the four models improved.",
                "Four of three business lines improved.",
                "Three of five business lines improved.",
                "Three business lines improved.",
            ),
        ),
    ],
)
def test_fraction_and_subset_preserve_the_pair_and_group(original, translation, quote, wrong):
    evidence = [{"id": "E5", "quote": quote}]
    english._check_quantities("claim", original, translation, evidence)
    material = {
        "title_zh": "数据",
        "sections": [{"heading_zh": "结论", "claims": [{"text": original, "evidence": evidence}]}],
    }
    (anchor,) = english._quantity_contract(material)["claim_1_1"]
    assert anchor["cited"][0] == "E5"
    assert anchor["cited"][1] in quote
    for altered in wrong:
        with pytest.raises(ValueError, match="number_mismatch"):
            english._check_quantities("claim", original, altered, evidence)


def test_subset_can_refer_generically_to_the_same_study():
    english._check_quantities(
        "claim",
        "四个业务线中的三个有所改善。",
        "Three of the four lines of business in the study improved.",
        [
            {
                "id": "E22",
                "quote": "There was improvement in three out of the four lines of business tested.",
            }
        ],
    )


def test_fractions_distinguish_ordinary_ordinals_and_the_reversed_rule():
    english._check_quantities("claim", "材料讨论第三方责任险。", "It describes a third party.")
    assert english._quantity_spans("There is a third option.", english=True) == []
    english._check_quantities("claim", "适用五分之四规则。", "The four-fifths rule applies.")
    with pytest.raises(ValueError, match="number_mismatch"):
        english._check_quantities("claim", "适用四分之五规则。", "The four-fifths rule applies.")


@pytest.mark.parametrize("original", ["员工中的三分之一参加培训。", "三分之一的员工参加培训。"])
def test_fraction_requires_the_same_named_group_when_a_possessor_is_translated(original):
    evidence = [{"id": "E15", "quote": "A third of Stripe’s workforce participated in training."}]
    english._check_quantities(
        "claim", original, "A third of Stripe's employees participated in training.", evidence
    )
    english._check_quantities(
        "claim", original, "A third of employees participated in training.", evidence
    )
    english._check_quantities(
        "claim", original, "A third of the company’s employees participated in training.", evidence
    )
    english._check_quantities(
        "claim", original, "A third of employees at Stripe participated in training.", evidence
    )
    english._check_quantities(
        "claim", original, "A third of Stripe employees participated in training.", evidence
    )
    english._check_quantities(
        "claim", original, "At Stripe, a third of employees participated in training.", evidence
    )
    english._check_quantities(
        "claim",
        original,
        "At Stripe, within days of deployment, about one-third of employees participated in training.",
        evidence,
    )
    english._check_quantities(
        "claim",
        original,
        "Within days of deployment at Stripe, about one-third of employees participated in training.",
        evidence,
    )
    english._check_quantities(
        "claim",
        original,
        "According to the source, at Stripe, about one-third of employees participated in training.",
        evidence,
    )
    english._check_quantities(
        "claim",
        original,
        "At Stripe, training was held. A third of employees participated.",
        evidence,
    )
    for correct in (
        "A third of employees working at Stripe participated in training.",
        "A third of employees employed by Stripe participated in training.",
        "A third of employees who were employed by Stripe participated in training.",
        "Stripe saw a third of employees participate in training.",
        "Adobe released a separate report. A third of employees participated in training.",
    ):
        english._check_quantities("claim", original, correct, evidence)
    for wrong in (
        "A third of Adobe’s employees participated in training.",
        "A third of employees at Adobe participated in training.",
        "A third of employees in the underwriting department participated in training.",
        "A third of Adobe employees participated in training.",
        "At Adobe, a third of employees participated in training.",
        "At Adobe, about a third of employees participated in training.",
        "At Adobe, within days of deployment, about one-third of employees participated in training.",
        "Within days of deployment at Adobe, about one-third of employees participated in training.",
        "According to the source, at Adobe, about one-third of employees participated in training.",
        "A third of employees working at Adobe participated in training.",
        "A third of employees employed by Adobe participated in training.",
        "A third of employees who were employed by Adobe participated in training.",
        "Adobe saw a third of employees participate in training.",
    ):
        with pytest.raises(ValueError, match="number_mismatch.*cited group"):
            english._check_quantities("claim", original, wrong, evidence)


def test_fraction_preserves_units_and_does_not_infer_unknown_objects():
    english._check_quantities("claim", "五分之四英里。", "Four-fifths of a mile.")
    english._check_quantities("claim", "四分之三千米。", "Three-fourths of a kilometer.")
    for original, translated in (
        ("五分之四英里。", "Four-fifths of a kilometer."),
        ("五分之四公斤。", "Four-fifths of a tonne."),
        ("三分之一员工参与。", "One-third of job applicants participate."),
        ("三分之一员工参与。", "One-third participate."),
    ):
        with pytest.raises(ValueError, match="number_mismatch"):
            english._check_quantities("claim", original, translated)


def test_deliverable_description_accepts_the_same_document_but_rejects_other_year_roles():
    original = "文件标注为2024年交付成果，发表日期不明。"
    evidence = [
        {
            "id": "E5",
            "quote": "International\nActuarial Association\nTask Force\nDeliverable (2024)",
        }
    ]
    for preposition in ("in", "from"):
        english._check_quantities(
            "claim",
            original,
            f"The document is labeled as a deliverable {preposition} the year 2024; its publication date is unknown.",
            evidence,
        )
    for wrong in (
        "The new task force produced a deliverable in the year 2024.",
        "The document is labeled as a deliverable in the year 2025.",
        "The document was published in the year 2024.",
        "The report is labeled as a Fraud Task Force Deliverable (2024).",
    ):
        with pytest.raises(ValueError, match="number_mismatch.*E5"):
            english._check_quantities("claim", original, wrong, evidence)


def test_accident_period_uses_its_cited_range_and_preserves_both_years():
    original = "其一处说明模拟了覆盖2005至2024年的事故年度经验；另有大额赔案的设定。"
    evidence = [
        {
            "id": "E8",
            "quote": "20 accident years (2005–2024) simulated to reflect French MTPL experience",
        },
        {"id": "E17", "quote": "The large-claim data were classified separately."},
        {"id": "E22", "quote": "Brauer (2024) used another model."},
    ]
    material = {
        "title_zh": "数据",
        "sections": [{"heading_zh": "模拟", "claims": [{"text": original, "evidence": evidence}]}],
    }
    contract = english._quantity_contract(material)
    assert [(item["cited"], item["value"]) for item in contract["claim_1_1"]] == [
        (["E8", "2005–2024"], "2005"),
        (["E8", "2005–2024"], "2024"),
    ]
    for correct in (
        "Accident-year experience covering the year 2005 through the year 2024 was simulated.",
        "The material describes simulated accident-year experience from 2005 through 2024.",
        "In one place it says that accident-year experience covering the years 2005 to 2024 was simulated.",
        "One part explains that accident-year experience covering 2005–2024 was simulated.",
        "One part explains that French MTPL accident-year experience covering 2005–2024 was simulated.",
        "It describes simulated French MTPL accident-year experience covering 2005–2024.",
        "The study simulated accident-year experience covering 2005–2024.",
        "We simulated accident-year experience covering 2005–2024.",
        "The study covers accident-year experience spanning 2005–2024.",
        "One passage says that, for French MTPL, accident-year experience covering 2005–2024 was simulated.",
        "Accident-year experience covering 2005–2024 was simulated using French MTPL data.",
        "Accident-year experience covering 2005–2024 was simulated with French MTPL data.",
        "Accident-year experience covering 2005–2024 was simulated, using French MTPL data.",
        "Accident-year experience covering 2005–2024 was simulated, and the report separately discusses large simulated claims.",
        "Accident-year experience covering 2005–2024 was simulated using these synthetic data.",
    ):
        english._check_quantities("claim", original, correct, evidence)
    for wrong in (
        "The paper was published in 2005 and revised in 2024.",
        "There were 2005 through 2024 claims.",
        "Accident-year experience from 2024 through 2005 was simulated.",
        "Accident-year experience from 2005 through 2025 was simulated.",
        "One part says that U.S. workers' compensation accident-year experience covering 2005–2024 was simulated.",
        "The study simulated U.S. workers' compensation accident-year experience covering 2005–2024.",
        "The study describes simulated U.S. workers' compensation accident-year experience covering 2005–2024.",
        "It describes U.S. workers' compensation simulated accident-year experience covering 2005–2024.",
        "One part says that U.S. accident-year experience covering 2005–2024 was simulated.",
        "One passage says that, for U.S. workers' compensation, accident-year experience covering 2005–2024 was simulated.",
        "Accident-year experience covering 2005–2024 was simulated for a different market.",
        "Accident-year experience covering 2005–2024 was simulated using U.S. workers’ compensation data.",
        "Accident-year experience covering 2005–2024 was simulated using workers’ compensation data.",
        "Accident-year experience covering 2005–2024 was simulated using the large-claim data.",
        "Accident-year experience covering 2005–2024 was simulated with the large-claim data.",
        "Accident-year experience covering 2005–2024 was simulated, using the large-claim data.",
        "Accident-year experience covering 2005–2024 was simulated using the large simulated claims.",
        "Accident-year experience covering 2005–2024 was simulated from large losses.",
        "Accident-year experience covering 2005–2024 was simulated on the basis of large-claim records.",
        "Accident-year experience covering 2005–2024 was simulated using data from the large-claim setup.",
    ):
        with pytest.raises(ValueError, match="number_mismatch.*E8"):
            english._check_quantities("claim", original, wrong, evidence)


def test_year_ranges_keep_both_endpoints_but_omit_ambiguous_repeated_anchors():
    saved = "案例依据2014—2015年报告，数据覆盖2009至2015年。"
    natural = "The 2014–2015 Experience Report. The data cover 2009 to 2015."
    evidence = [{"id": "E2", "quote": "The 2014-15 Experience Report. The data cover 2009-2015."}]
    english._check_quantities("claim", saved, natural, evidence)
    material = {
        "title_zh": "案例",
        "sections": [{"heading_zh": "数据", "claims": [{"text": saved, "evidence": evidence}]}],
    }
    quantities = english._quantity_contract(material)["claim_1_1"]
    assert [entry.get("cited") for entry in quantities] == [
        ["E2", "2014-15"],
        None,
        ["E2", "2009-2015"],
        None,
    ]
    with pytest.raises(ValueError, match="number_mismatch"):
        english._check_quantities(
            "claim", saved, natural.replace("2014–2015", "2015–2014"), evidence
        )
    with pytest.raises(ValueError, match="number_mismatch"):
        english._check_quantities(
            "claim",
            "保单数为2014，报告在2015年发布。",
            "The 2014–2015 Experience Report.",
            evidence,
        )


def test_year_range_with_ascii_hyphen_does_not_negate_the_second_year():
    english._check_quantities(
        "claim", "数据覆盖2014-2015年。", "The data cover the year 2014 to the year 2015."
    )
    english._check_quantities("claim", "财政年份为-2015年。", "The fiscal year -2015.")
    with pytest.raises(ValueError, match="number_mismatch"):
        english._check_quantities("claim", "财政年份为-2015年。", "The fiscal year 2015.")


def test_numeric_anchors_stay_in_the_claim_and_require_unambiguous_precision_and_units():
    result = {"id": "E4", "quote": "The return was −2.00% and the sample used two models."}
    unrelated = {"id": "E7", "quote": "Another return was −2.0% and there were two stages."}
    material = {
        "title_zh": "结果",
        "sections": [
            {
                "heading_zh": "数据",
                "claims": [
                    {"text": "收益率为-2.00%，使用两个模型。", "evidence": [result]},
                    {"text": "收益率为-2.00%。", "evidence": [unrelated]},
                    {"text": "收益率为-2.0%。", "evidence": [result, unrelated]},
                    {
                        "text": "收益率为-2.00%。",
                        "evidence": [result, {"id": "E9", "quote": "−2.00%"}],
                    },
                ],
            }
        ],
    }
    contract = english._quantity_contract(material)
    assert [entry.get("cited") for entry in contract["claim_1_1"]] == [
        ["E4", "−2.00%"],
        ["E4", "two models"],
    ]
    assert "cited" not in contract["claim_1_2"][0]
    assert "cited" not in contract["claim_1_3"][0]
    assert "cited" not in contract["claim_1_4"][0]


@pytest.mark.parametrize(
    ("text", "spelling", "unit", "values"),
    [
        ("增长百分之二十五", "百分之二十五", "percent", ["25"]),
        ("资产三十五万美元", "三十五万美元", "USD", ["3.5E+5"]),
        ("over three decades", "three decades", "year", ["30"]),
        ("growth of 5-to-8 percent", "5-to-8 percent", "percent", ["5", "8"]),
        ("growth of 5-to-5 percent", "5-to-5 percent", "percent", ["5", "5"]),
    ],
)
def test_normalized_quantities_keep_the_whole_spelling_and_each_occurrence(
    text, spelling, unit, values
):
    occurrences = []
    assert articles._quantities(text, strict=True, occurrences=occurrences) == articles._quantities(
        text, strict=True
    )
    assert [
        (text[start:end], dimension, str(value)) for start, end, dimension, value, _ in occurrences
    ] == [(spelling, unit, value) for value in values]


def test_range_contract_uses_the_original_phrase_and_labels_each_endpoint():
    source = {"title_zh": "5-to-8 percent", "sections": []}
    assert english._quantity_contract(source)["title_en"] == [
        {"saved": "5-to-8 percent", "unit": "percent", "value": "5"},
        {"saved": "5-to-8 percent", "unit": "percent", "value": "8"},
    ]
    english._check_quantities("claim", "从5%到5%", "from 5-to-5 percent")
    with pytest.raises(ValueError, match="number_mismatch"):
        english._check_quantities("claim", "从5%到5%", "5 percent")


def test_contract_omits_number_candidates_with_conflicting_precision():
    source = {
        "title_zh": "续保",
        "sections": [
            {
                "heading_zh": "数据",
                "claims": [
                    {
                        "text": "续保赔付率25%。",
                        "evidence": [
                            {"id": "E1", "quote": "New business loss ratio was 25%."},
                            {"id": "E2", "quote": "Renewal loss ratio was 25.0%."},
                        ],
                    }
                ],
            }
        ],
    }
    assert english._quantity_contract(source)["claim_1_1"] == [{"saved": "25%", "unit": "percent"}]


@pytest.mark.parametrize("first", ["5%", "5.0%"])
def test_repeated_values_are_not_matched_to_citations_by_list_order(first):
    source = {
        "title_zh": "变化",
        "sections": [
            {
                "heading_zh": "数据",
                "claims": [
                    {
                        "text": f"首年保费上升{first}，末年赔付率上升5%，次年保费上升7%。",
                        "evidence": [
                            {"id": "E1", "quote": "The final-year loss ratio increased 5 percent."},
                            {"id": "E2", "quote": "First-year premiums increased 5%."},
                            {"id": "E3", "quote": "Premiums increased 7% in the following year."},
                        ],
                    }
                ],
            }
        ],
    }
    expected = [
        {"saved": first, "unit": "percent"},
        {"saved": "5%", "unit": "percent"},
        {"saved": "7%", "unit": "percent", "cited": ["E3", "7%"]},
    ]
    assert english._quantity_contract(source)["claim_1_1"] == expected
    source["sections"][0]["claims"][0]["evidence"].reverse()
    assert english._quantity_contract(source)["claim_1_1"] == expected
