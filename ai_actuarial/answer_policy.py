"""Apply per-answer quotation limits after generation and verification."""

from __future__ import annotations

import json
import logging
import re
from contextvars import ContextVar
from dataclasses import dataclass

logger = logging.getLogger(__name__)

_INLINE = re.compile(r'“([^”]+)”|「([^」]+)」|"([^"\n]+)"')
_LIST_MARKER = r"(?:(?:[-+*]|\d{1,9}[.)])[ \t]+)?"
_QUOTE_PREFIX = re.compile(rf"[ \t]*{_LIST_MARKER}(?:>[ \t]*{_LIST_MARKER})+")
_BLOCKQUOTE = re.compile(
    rf"^{_QUOTE_PREFIX.pattern}[^\n]*(?:\n{_QUOTE_PREFIX.pattern}[^\n]*)*", re.M
)
_TRAILING_REFERENCE = re.compile(r"([ \t]*\[[^\]\n]+\](?:\([^\n)]*\))?)$")
_REFERENCE_FIELDS = {
    "title",
    "filename",
    "kb_id",
    "kb_name",
    "chunk_id",
    "score",
    "similarity_score",
    "file_url",
    "source_url",
    "file_detail_url",
    "file_preview_url",
    "quote",
    "semantic_relevance_100",
    "keyword_relevance_100",
    "retrieval_method",
    "section_id",
    "doc_id",
    "page",
    "page_number",
    "source",
    "tool",
    "index_version_id",
}


@dataclass
class AnswerUsage:
    anonymous: bool | None = None
    calls: int = 0
    http_attempts: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0
    missing_cost: int = 0
    missing_usage: int = 0
    observed: int = 0
    hits: int = 0

    def count_request(self, _request):
        # Includes retries performed inside the SDK. No headers, URLs or body are retained.
        self.http_attempts += 1

    def record_response(self, response, *, embedding=False):
        def field(value, key):
            return value.get(key) if isinstance(value, dict) else getattr(value, key, None)

        usage = field(response, "usage")
        prompt = field(usage, "prompt_tokens")
        if prompt is None:
            prompt = field(usage, "input_tokens")
        if prompt is None and embedding:
            prompt = field(usage, "total_tokens")
        completion = 0 if embedding else field(usage, "completion_tokens")
        if completion is None:
            completion = field(usage, "output_tokens")
        cost = field(usage, "cost_usd")
        self.record(prompt, completion, cost if cost is not None else field(response, "cost_usd"))

    def record(self, prompt, completion, cost):
        self.calls += 1
        if isinstance(prompt, int) and isinstance(completion, int):
            self.input_tokens += prompt
            self.output_tokens += completion
        else:
            self.missing_usage += 1
        if isinstance(cost, (int, float)) and cost >= 0:
            self.cost_usd += cost
        else:
            self.missing_cost += 1


current_usage: ContextVar[AnswerUsage | None] = ContextVar("answer_usage", default=None)


class QuoteBudget:
    def __init__(self, full: bool = False):
        self.full = full
        self.remaining = 1000

    def preview(self, quote: str, used: int) -> str:
        """Candidate answers spend their own budget only for the findings they keep."""
        return quote if self.full else quote[: max(0, min(200, self.remaining - used))]

    def take(self, quote: str) -> str:
        excerpt = self.preview(quote, 0)
        if not self.full:
            self.remaining -= len(excerpt)
        return excerpt

    def answer(
        self, text: str, sources: list[str], *, fallback: bool = False, quote_spans=None
    ) -> str:
        if not sources or (self.full and quote_spans is None):
            return text

        # Offsets refer to the saved answer, after clipping and Markdown formatting.
        result = []
        offset = 0

        def append(value, matches=None):
            nonlocal offset
            if value and matches and quote_spans is not None:
                quote_spans.append([offset, offset + len(value), matches])
            result.append(value)
            offset += len(value)

        def matching(quote):
            return [i for i, source in enumerate(sources) if quote and quote in source]

        def clip(quote, indices):
            displayed = self.take(quote)
            if quote_spans is not None and displayed != quote:
                # A clipped passage can also be supported by another current document.
                indices = matching(displayed)
            return displayed, indices

        def inline(value):
            position = 0
            for match in _INLINE.finditer(value):
                quote = match.group()[1:-1]
                indices = matching(quote)
                if indices:
                    append(value[position : match.start() + 1])
                    append(*clip(quote, indices))
                    position = match.end() - 1
            append(value[position:])

        def passage(line):
            prefix = _QUOTE_PREFIX.match(line).group()
            body = line[len(prefix) :]
            reference = _TRAILING_REFERENCE.search(body)
            if reference and matching(body[: reference.start()]):
                return prefix, body[: reference.start()], reference.group()
            return prefix, body, ""

        def block(value):
            # An indented callout may contain both original analysis and quoted passages.
            lines = value.split("\n")
            index = 0
            while index < len(lines):
                if index:
                    append("\n")
                line = lines[index]
                prefix, quote, reference = passage(line)
                index += 1
                indices = matching(quote)
                if not indices:
                    inline(line)
                    continue
                prefixes = [prefix]
                while not reference and index < len(lines):
                    prefix, next_line, next_reference = passage(lines[index])
                    candidate = quote + "\n" + next_line
                    combined = matching(candidate)
                    if not combined:
                        break
                    prefixes.append(prefix)
                    quote, reference, indices = candidate, next_reference, combined
                    index += 1
                displayed, indices = clip(quote, indices)
                for i, part in enumerate(displayed.split("\n")):
                    if i:
                        append("\n")
                    append(prefixes[i])
                    append(part, indices)
                append(reference)

        position = 0
        if fallback:
            # The existing Agentic renderer uses one bullet per block, in source order.
            for i, source in enumerate(sources):
                quote = source[:320].rstrip() + "…" if len(source) > 320 else source
                start = text.find(quote, position) if quote else -1
                if start >= 0:
                    append(text[position:start])
                    append(self.take(quote), [i])
                    position = start + len(quote)
            append(text[position:])
        else:
            for match in _BLOCKQUOTE.finditer(text):
                inline(text[position : match.start()])
                block(match.group())
                position = match.end()
            inline(text[position:])
        return "".join(result)

    def references(self, rows: list[dict]) -> list[dict]:
        if self.full:
            return rows
        result = []
        for row in rows:
            item = {
                key: value
                for key, value in row.items()
                if key in _REFERENCE_FIELDS and not isinstance(value, (dict, list))
            }
            version = row.get("original_version")
            if isinstance(version, dict):
                item["original_version"] = {
                    key: version[key]
                    for key in ("content_version_id", "raw_sha256", "markdown_sha256")
                    if key in version and isinstance(version[key], (str, int))
                }
            if "quote" in item:
                item["quote"] = self.take(str(item["quote"] or ""))
            result.append(item)
        return result


def observe_copy(answer: str, sources: list[str]) -> None:
    """Count only this answer. No source, answer, or reusable fingerprint in logs."""
    if not sources:
        return
    windows = {answer[i : i + 201] for i in range(len(answer) - 200)}
    hit = bool(windows) and any(
        source[i : i + 201] in windows for source in sources for i in range(len(source) - 200)
    )
    usage = current_usage.get()
    if usage is not None:
        usage.observed = 1
        usage.hits = int(hit)
    else:
        logger.info("ai_copy_observation answers=1 hits=%d false_positives=unknown", int(hit))


def references(value) -> list[dict]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def project_answer(
    text,
    citations,
    blocks,
    *,
    full: bool,
    fallback=False,
    observe=False,
    withdrawn=(),
    quote_spans=None,
):
    def passages(rows, rendered=False):
        primary, secondary = ("quote", "content") if rendered else ("content", "quote")
        return [str(row.get(primary) or row.get(secondary) or "") for row in rows]

    if withdrawn and text:
        # Even a reader of full current documents loses quotations from retired versions.
        removed = QuoteBudget()
        removed.remaining = 0
        text = removed.answer(text, passages(withdrawn, fallback), fallback=fallback)
    if full and quote_spans is None:
        return text, citations, blocks
    budget = QuoteBudget(full)
    rows = blocks or citations
    sources = passages(rows, fallback)
    text = budget.answer(text, sources, fallback=fallback, quote_spans=quote_spans)
    if observe and not full:
        observe_copy(text, passages(rows) if fallback else sources)
    return text, budget.references(citations), budget.references(blocks)
