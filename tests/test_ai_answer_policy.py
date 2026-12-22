from __future__ import annotations

import logging

import pytest

from ai_actuarial.answer_policy import AnswerUsage, QuoteBudget, current_usage, project_answer


@pytest.mark.parametrize("length", [199, 200, 201])
@pytest.mark.parametrize("prefix", ["中文跨文档", "English", "| x | y |", "$PV=FV/(1+r)^n$"])
def test_quote_character_boundaries(length, prefix):
    excerpt = (prefix * 201)[:length]
    budget = QuoteBudget()
    assert budget.answer(f"Summary “{excerpt}”", [excerpt]) == f"Summary “{excerpt[:200]}”"
    assert budget.answer(f"> {excerpt}", [excerpt]) == f"> {excerpt[:200]}"
    assert budget.answer("“analysis”", [excerpt]) == "“analysis”"
    assert QuoteBudget(full=True).take(excerpt) == excerpt


@pytest.mark.parametrize("total", [999, 1000, 1001])
def test_combined_quote_budget_across_occurrences_and_sources(total):
    rows = [{"quote": str(i) * 200, "content": "sensitive", "title": str(i)} for i in range(4)]
    rows.extend([{"quote": "a" * 199}, {"quote": "b" * (total - 999)}])
    budget = QuoteBudget()
    rendered = budget.references(rows)
    assert sum(len(row["quote"]) for row in rendered) == min(total, 1000)
    assert all("content" not in row for row in rendered)
    assert rendered[0]["title"] == "0"


def test_selected_answer_and_structured_sources_share_one_budget_and_hide_nested_text():
    source = "原文" * 160
    row = {
        "quote": source,
        "content": source,
        "raw": source,
        "original_version": {"raw_sha256": "sha", "excerpt": source},
        "file_url": "https://synthetic.test",
    }
    answer, citations, blocks = project_answer(f"“{source}”", [row] * 2, [row] * 4, full=False)
    assert answer == f"“{source[:200]}”"
    assert sum(len(r["quote"]) for r in citations + blocks) == 800
    assert all(r["original_version"] == {"raw_sha256": "sha"} for r in citations + blocks)
    assert source not in str(citations + blocks)
    assert project_answer(source, [row], [row], full=True) == (source, [row], [row])


def test_agentic_fallback_limits_each_rendered_occurrence_without_modifying_analysis():
    source = "a" * 280
    blocks = [{"quote": source, "content": source} for _ in range(2)]
    text = f"Details\n- One: {source}\n- Two: {source}"
    spans = []
    answer, _, _ = project_answer(text, [], blocks, full=False, fallback=True, quote_spans=spans)
    assert answer == f"Details\n- One: {source[:200]}\n- Two: {source[:200]}"
    assert [(answer[start:end], indices) for start, end, indices in spans] == [
        (source[:200], [0]),
        (source[:200], [1]),
    ]


def test_aggregate_copy_observation_preserves_unmarked_analysis(caplog):
    source = "SYNTHETIC-PRIVATE-MARKER" * 25
    with caplog.at_level(logging.INFO):
        answer, _, _ = project_answer(source, [], [{"content": source}], full=False, observe=True)
    assert answer == source and source not in caplog.text and "hits=1" in caplog.text
    usage = AnswerUsage()
    token = current_usage.set(usage)
    try:
        project_answer(source, [], [{"content": source}], full=False, observe=True)
        usage.record(25, 11, 0.04)
        usage.record(None, None, None)
        assert (usage.observed, usage.hits, usage.calls) == (1, 1, 2)
        assert (usage.input_tokens, usage.output_tokens, usage.cost_usd) == (25, 11, 0.04)
        assert (usage.missing_usage, usage.missing_cost) == (1, 1)
        assert "SYNTHETIC" not in repr(usage)
    finally:
        current_usage.reset(token)


@pytest.mark.parametrize(
    ("provider", "model"), [("openai", "gpt-5.4-mini"), ("deepseek", "deepseek-flash")]
)
def test_completion_usage_counts_retries_and_recovers_without_real_http(
    monkeypatch, provider, model
):
    import httpx
    import openai

    from ai_actuarial.chatbot.config import ChatbotConfig
    from ai_actuarial.chatbot.llm import LLMClient

    results = iter(
        [
            (429, {"error": {"message": "retry"}}),
            (
                200,
                {
                    "id": "first",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "length",
                            "message": {"role": "assistant", "content": ""},
                        }
                    ],
                    "usage": {"prompt_tokens": 19, "completion_tokens": 7, "cost_usd": 0.012},
                },
            ),
            (
                200,
                {
                    "id": "second",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "done"},
                        }
                    ],
                    "usage": {"input_tokens": 20, "output_tokens": 9},
                },
            ),
        ]
    )

    def transport(request):
        status, body = next(results)
        return httpx.Response(status, json=body, headers={"retry-after-ms": "1"})

    monkeypatch.setattr(
        openai,
        "DefaultHttpxClient",
        lambda **kwargs: httpx.Client(transport=httpx.MockTransport(transport), **kwargs),
    )
    usage = AnswerUsage()
    context_token = current_usage.set(usage)
    try:
        config = ChatbotConfig(
            api_key="synthetic",
            llm_provider=provider,
            model=model,
            rate_limit_rpm=60000,
            max_retries=3,
            retry_delay=0,
            length_recovery_enabled=True,
            length_recovery_max_tokens=4000,
            _apply_env_defaults=False,
        )
        client = LLMClient(config)
        assert client.generate([{"role": "user", "content": "sample"}]) == "done"
        assert (usage.calls, usage.http_attempts) == (2, 3)
        assert (usage.input_tokens, usage.output_tokens, usage.missing_usage) == (39, 16, 0)
        assert usage.cost_usd == 0.012 and usage.missing_cost == 1
    finally:
        current_usage.reset(context_token)


def test_analysis_callout_preserves_prose_and_only_charges_source_quotes():
    excerpt = "合成引文" * 65
    analysis = (
        "This analysis uses an independent assumption. " * 7 + "[source](https://test.invalid)"
    )
    callout = "> " + analysis
    rows = [{"content": excerpt, "quote": excerpt} for _ in range(5)]
    text, _, shown = project_answer(callout, [], rows, full=False)
    assert text == callout
    assert sum(len(item["quote"]) for item in shown) == 1000
    mixed = f"{callout}\n> {excerpt}\n> Key finding “{excerpt}” remains.\nConclusion."
    text, _, shown = project_answer(mixed, [], rows, full=False)
    assert (
        text
        == f"{callout}\n> {excerpt[:200]}\n> Key finding “{excerpt[:200]}” remains.\nConclusion."
    )
    assert sum(len(item["quote"]) for item in shown) == 600
    assert project_answer(mixed, [], rows, full=True)[0] == mixed
    link = " [1](https://test.invalid)"
    linked, _, _ = project_answer("> " + excerpt + link, [], rows, full=False)
    assert linked == "> " + excerpt[:200] + link


@pytest.mark.parametrize("prefix", ["   > ", "1. > ", "- > ", "  > > ", "> - ", "   > - > "])
def test_nested_source_quotes_preserve_prefix_and_share_budget(prefix):
    source = "引文。" * 130
    analysis = "This is independent analysis. " * 11
    heading = "1. Evidence\n\n"
    suffix = f" [1]\n{prefix}{analysis}\n\n2. Conclusion"
    text = heading + prefix + source + suffix
    row = {"content": source, "quote": source}
    rows = [row] * 3
    answer, citations, blocks = project_answer(text, rows, rows, full=False)
    assert answer == heading + prefix + source[:200] + suffix
    assert sum(len(ref["quote"]) for ref in citations + blocks) == 800
    spans = []
    assert project_answer(text, rows, rows, full=True, quote_spans=spans) == (text, rows, rows)
    assert [(text[start:end], indices) for start, end, indices in spans] == [(source, [0, 1, 2])]


def test_truncated_quote_tracks_authorized_sources_for_the_displayed_text():
    common = "共用段落" * 50
    blocks = [{"content": common + suffix} for suffix in (" edition A", " edition B")]
    spans = []
    text = f"Analysis “{common} edition A”\n\n   > {common} edition B"
    answer, _, _ = project_answer(text, [], blocks, full=False, quote_spans=spans)
    assert [(answer[start:end], indices) for start, end, indices in spans] == [
        (common, [0, 1]),
        (common, [0, 1]),
    ]


def test_nested_multiline_quote_keeps_list_and_link():
    source = "a" * 110 + "\n" + "b" * 170
    text = (
        "1. Evidence\n\n   > "
        + source.replace("\n", "\n   > ")
        + " [1](https://example.test)\n\nConclusion"
    )
    answer = QuoteBudget().answer(text, [source])
    assert answer == text.replace("b" * 170, "b" * 89)


def test_remote_embedding_usage_shares_completion_context_without_billing_cache_or_local(
    tmp_path, monkeypatch
):
    import httpx
    import openai

    from ai_actuarial.rag import embeddings
    from ai_actuarial.rag.config import RAGConfig

    requests = []

    def transport(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                429, json={"error": {"message": "retry"}}, headers={"retry-after-ms": "1"}
            )
        return httpx.Response(
            200,
            json={
                "data": [{"index": 0, "embedding": [0.1, 0.2]}],
                "model": "custom",
                "object": "list",
                "usage": {
                    "prompt_tokens": 37,
                    "total_tokens": 37,
                    **({"cost_usd": 0.002} if len(requests) == 2 else {}),
                },
            },
        )

    real = openai.OpenAI

    def client(**kwargs):
        hooks = kwargs.pop("http_client", None)
        options = hooks.event_hooks if hooks else {}
        if hooks:
            hooks.close()
        return real(
            http_client=httpx.Client(transport=httpx.MockTransport(transport), event_hooks=options),
            **kwargs,
        )

    monkeypatch.setattr(embeddings, "OpenAI", client)
    usage = AnswerUsage()
    token = current_usage.set(usage)
    try:
        config = RAGConfig(
            api_key="synthetic",
            embedding_model="custom",
            embedding_cache_enabled=True,
            data_dir=str(tmp_path),
        )
        generator = embeddings.EmbeddingGenerator(config)
        assert generator.generate_single("First") == [0.1, 0.2]
        assert generator.generate_single("First") == [0.1, 0.2]
        usage.record(11, 3, 0.01)
        assert (len(requests), usage.calls, usage.http_attempts) == (2, 2, 2)
        assert (usage.input_tokens, usage.output_tokens, usage.cost_usd) == (48, 3, 0.012)
        assert usage.missing_cost == 0
        generator.generate_single("Second")
        assert (usage.calls, usage.http_attempts, usage.input_tokens, usage.missing_cost) == (
            3,
            3,
            85,
            1,
        )
        local = embeddings.EmbeddingGenerator(
            RAGConfig(embedding_provider="local", embedding_cache_enabled=False)
        )
        monkeypatch.setattr(local, "_generate_local_embeddings", lambda texts: [[0.4, 0.5]])
        assert local.generate_single("Local") == [0.4, 0.5]
        assert (usage.calls, usage.http_attempts, usage.input_tokens) == (3, 3, 85)
    finally:
        current_usage.reset(token)
