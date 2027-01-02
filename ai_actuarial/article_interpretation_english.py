"""Bounded, evidence-preserving English translations of saved Chinese articles."""

from __future__ import annotations

import hashlib
import inspect
import json
import re
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from ai_actuarial import article_interpretations as articles
from ai_actuarial.ai_runtime import resolve_ai_function_runtime
from ai_actuarial.article_interpretations import (
    ArticleRequestCleanupError,
    ChatArticleGenerator,
    _call_article_with_deadline,
    _current,
    _identity,
    _load_file,
    _now,
)
from ai_actuarial.chatbot.exceptions import LLMAuthenticationError, LLMTimeoutError
from ai_actuarial.postgres import PostgresConnection

MAX_CALLS = 2
MAX_PROVIDER_SECONDS = 180.0
MAX_CONTENT_SECONDS = 240.0
MAX_CALL_SECONDS = 90.0
MAX_DAILY_ITEMS = 3
MAX_DAILY_CALLS = 6
MAX_DAILY_PROVIDER_SECONDS = 900.0
MAX_INPUT_CHARS = 32_000
MAX_OUTPUT_TOKENS = 6_000
CORRECTION_FEEDBACK_PREFIX = (
    "Return the complete corrected English JSON from the saved Chinese material. "
    "Fix this validation issue: "
)
MAX_CORRECTION_DIAGNOSTIC_CHARS = 180
MAX_CORRECTION_FEEDBACK_CHARS = len(CORRECTION_FEEDBACK_PREFIX) + MAX_CORRECTION_DIAGNOSTIC_CHARS
# Reserve worst-case UTF-8 bytes and the extra message overhead used on retry.
MAX_CORRECTION_FEEDBACK_BYTES = (
    len(CORRECTION_FEEDBACK_PREFIX.encode("utf-8")) + MAX_CORRECTION_DIAGNOSTIC_CHARS * 4 + 16
)
PROMPT_VERSION = "article-interpretation-english-v2"
ROLES = articles.SECTION_ROLES

PROMPT = """Translate this saved, evidence-validated Chinese article interpretation into clear English.
Use only the supplied saved Chinese title, ordered section headings and ordered claims, and their
same cited source evidence. Preserve every claim, its order, facts, figures, units, precision,
dates, model names, formulas, quoted source wording, caveats and uncertainty. Translate the text;
do not add explanations or remove claims. Do not make new claims from background knowledge.
Translate distributives such as 每一项 as "each", and pronouns such as 彼此 and 二者 as
"each other" and "they". Preserve measured counts and quantities, including "only one".
Introduce source material with "the material" or "the document" unless the claim counts parts.
Return only compact JSON with exactly this shape:
{"title_en":"...","sections":[{"role":"intro","heading_en":"...","paragraphs":["..."]}]}
Include each supplied section exactly once in order, with the same role and paragraph count.
Do not add metadata fields such as authors, publication dates, source names, or URLs; references, citation markers, and claim-kind labels are supplied by code. Dates and facts within the supplied claims remain claim text and must be translated faithfully.
"""


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _correction_feedback(correction):
    return (
        CORRECTION_FEEDBACK_PREFIX + str(correction)[:MAX_CORRECTION_DIAGNOSTIC_CHARS]
        if correction
        else None
    )


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def editorial_revision_digest(draft: dict, translation: dict) -> str:
    """Bind an editorial translation to the Chinese revision and both final texts."""
    return _sha(
        _json(
            [
                draft.get("manual_edit_revision"),
                draft.get("title_zh"),
                draft.get("body_markdown_zh"),
                translation.get("title_en"),
                translation.get("body_markdown_en"),
            ]
        )
    )


def _source_sections(draft: dict) -> list[dict]:
    claims = draft.get("claims")
    body = str(draft.get("body_markdown_zh") or "").split("\n## 原文出处与阅读", 1)[0]
    headings = re.findall(r"(?m)^## ([^\r\n]+)$", body)
    if not isinstance(claims, list) or not claims or len(headings) != len(ROLES):
        raise ValueError("saved_chinese_structure_unavailable")

    ordered_roles = []
    for claim in claims:
        role = claim.get("section_role") if isinstance(claim, dict) else None
        if role not in ROLES:
            raise ValueError("saved_chinese_claim_invalid")
        if not ordered_roles or ordered_roles[-1] != role:
            ordered_roles.append(role)
    if ordered_roles != list(ROLES):
        raise ValueError("saved_chinese_section_order_invalid")

    coverage = draft.get("coverage") or {}
    evidence = coverage.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        raise ValueError("saved_source_evidence_unavailable")
    evidence_by_id = {item.get("id"): item for item in evidence if isinstance(item, dict)}

    result = []
    claim_index = 0
    for role, heading in zip(ROLES, headings, strict=True):
        section_claims = []
        while claim_index < len(claims) and claims[claim_index]["section_role"] == role:
            claim = claims[claim_index]
            ids = claim.get("evidence_ids")
            if (
                not isinstance(claim.get("text"), str)
                or claim.get("kind") not in {"source", "inference", "example"}
                or not isinstance(ids, list)
                or not ids
                or any(identity not in evidence_by_id for identity in ids)
            ):
                raise ValueError("saved_claim_evidence_unavailable")
            section_claims.append(
                {
                    "text": claim["text"],
                    "kind": claim["kind"],
                    "evidence": [
                        {
                            "id": identity,
                            "quote": evidence_by_id[identity].get("quote", ""),
                            "section": evidence_by_id[identity].get("section", ""),
                        }
                        for identity in ids
                    ],
                }
            )
            claim_index += 1
        if not section_claims:
            raise ValueError("saved_chinese_section_empty")
        result.append({"role": role, "heading_zh": heading, "claims": section_claims})
    if claim_index != len(claims):
        raise ValueError("saved_chinese_claim_order_invalid")
    return result


def _material(draft: dict) -> dict:
    return {
        "title_zh": draft.get("title_zh", ""),
        "sections": _source_sections(draft),
    }


def _compact_material(material: dict) -> dict | None:
    evidence = {}
    sections = []
    repeated = False
    for section in material["sections"]:
        claims = []
        for claim in section["claims"]:
            evidence_ids = []
            for item in claim["evidence"]:
                identity = item["id"]
                repeated |= identity in evidence
                evidence[identity] = item
                evidence_ids.append(identity)
            claims.append(
                {"text": claim["text"], "kind": claim["kind"], "evidence_ids": evidence_ids}
            )
        sections.append({**section, "claims": claims})
    if not repeated:
        return None
    return {**material, "sections": sections, "source_evidence": evidence}


def _quote_values(text: str) -> list[str]:
    return [
        next(value for value in match if value)
        for match in re.findall(
            r'“([^”]+)”|"([^"\n]+)"|「([^」]+)」|『([^』]+)』|‘([^’]+)’|\$([^$]+)\$',
            text,
        )
    ]


_MONTH_NUMBERS = {
    month.casefold(): index
    for index, month in enumerate(
        "January February March April May June July August September October November December".split(),
        1,
    )
}
_MONTH_PATTERN = "|".join(_MONTH_NUMBERS)
_EXPLICIT_DATES = (
    re.compile(r"(?<!\d)(?P<year>\d{4})年(?P<month>\d{1,2})月(?:\s*(?P<day>\d{1,2})日)?"),
    re.compile(
        rf"\b(?P<month>{_MONTH_PATTERN})\s+(?:(?P<day>\d{{1,2}}),?\s+)?(?P<year>\d{{4}})\b|"
        rf"\b(?P<day_before>\d{{1,2}})\s+(?P<month_before>{_MONTH_PATTERN})\s+(?P<year_before>\d{{4}})\b",
        re.I,
    ),
    re.compile(r"(?<!\d)(?P<year>\d{4})-(?P<month>\d{2})(?:-(?P<day>\d{2}))?(?!\d)"),
)


def _date_events(text: str):
    matches = []
    for pattern in _EXPLICIT_DATES:
        for match in pattern.finditer(text):
            groups = match.groupdict()
            month_name = groups.get("month") or groups.get("month_before")
            month = (
                int(month_name)
                if month_name and month_name.isdigit()
                else _MONTH_NUMBERS[month_name.casefold()]
            )
            year = int(groups.get("year") or groups.get("year_before"))
            day_text = groups.get("day") or groups.get("day_before")
            day = int(day_text) if day_text else None
            try:
                date(year, month, day or 1)
            except ValueError:
                continue
            matches.append((match.start(), match.end(), year, month, day))
    matches.sort()
    return matches


# shortcut: cover recognizable indefinite phrases; other ambiguous counts require a faithful rewrite.
_INDEFINITE_STUDY = r"(?:^|(?<=[。；]))一项(?=[\u4e00-\u9fff]{0,12}研究(?:使用|采用|分析))"
_INDEFINITE_THRESHOLD = r"(?<=的)一项(?=门槛)"
_ILLUSTRATIVE_PERSON = r"(?<=例子：对)一名(?=[\u4e00-\u9fff]{1,24}时)"
_ZH_INTEGER_START = r"(?<![\d.零一二两三四五六七八九十百千万])"
_PAIRED_OPTION = rf"{_ZH_INTEGER_START}一[条种](?=(?:路径|方法|方案)[^。！？]{{0,96}}另一[条种](?:路径|方法|方案))"
_REFERENCED_PASSAGE = r"(?<=其)一处(?=说明[^。！？]{0,96}另(?:一处|有))"
_TOPIC_INTRODUCTION = (
    rf"{_ZH_INTEGER_START}一[条种项](?=(?:关键|重要|主要|核心)?(?:机制|做法|方法|工作|任务|例子)是)"
)
_ONE_TIME = rf"{_ZH_INTEGER_START}一次性(?=[\u4e00-\u9fff])"
_CHINESE_NON_COUNTS = re.compile(
    r"进一步|的一部分|另一层(?=难题|问题|困难)|(?<=而不是)一项"
    rf"|(?<=每)一(?=[个名件笔项条张份位只次种])|{_ONE_TIME}"
    rf"|{_INDEFINITE_THRESHOLD}|{_INDEFINITE_STUDY}|{_ILLUSTRATIVE_PERSON}"
    rf"|{_PAIRED_OPTION}|{_REFERENCED_PASSAGE}|{_TOPIC_INTRODUCTION}"
)
_ZH_EXACT_COUNT_PREFIX = (
    r"(?:[只仅](?:须|需|要|能|可)?(?:有|为|剩|限|用|使用|采用|满足|达到|选择)?"
    r"|唯一|恰好|正好|总共|一共|共(?:有)?|至少|至多)"
    r"(?:保留|使用|包含|涵盖|选择|需要|持有)?\s*的?\s*"
)
_EXACT_CHINESE_COUNT = re.compile(_ZH_EXACT_COUNT_PREFIX + "$")
_ZH_CLASSIFIER_COUNT = re.compile(
    rf"{_ZH_EXACT_COUNT_PREFIX}(?P<count>(?P<number>[\d零一二两三四五六七八九十百千万亿]+)[份张条])"
)
_SENTENCE_END = re.compile(r"[。！？!?\n]|(?<!\d)\.|\.(?!\d)")
_COUNT_CLAUSE_BREAK = re.compile(
    r"[,，;；、]|(?:而|但(?:是)?|另(?:有)?|或|与|和|及)\s*(?=[\d零一二两三四五六七八九十])"
)
_ENGLISH_LEXICAL_NON_COUNTS = re.compile(
    r"\bone(?=\s+another\b)"
    r"|\b(?:each|every)\s+(?:single\s+)?one(?=\s+of\b)"
    r"|\bone(?=[-‐‑‒–—]hot\s+(?:encodings?|encoded|vectors?)\b)",
    re.I,
)
_GENERIC_ONE = (
    r"(?:^|(?<=[.!?])\s+|\b(?:whether|if)\s+"
    r"|(?:^|(?<=[.!?])\s+)(?:from\s+(?:this|that|here)|"
    r"(?:in|under|by|for)\s+(?!(?:these|those|[0-9]+|two|three)\b)[^,.!?]{1,65}),\s*)"
    r"(?P<token>one)(?=\s+(?:can|could|may|might|should|must|would)\s+(?:not\s+)?"
    r"(?!(?:a|an|and|for|from|in|is|may|of|on|or|per|should|the|to|was|will|would)\b)"
    r"(?:[a-z]+(?<!s)|address|assess|class|pass|process)\b)"
)
_ENGLISH_NON_COUNTS = (
    (r"一一对应", r"\bone[-‐‑‒–—]to[-‐‑‒–—]one\b"),
    (
        r"二分类",
        r"\btwo[-‐‑‒–—]class(?=\s+(?:and\s+multi[- ]?class\s+)?classification\b)",
    ),
    (
        r"某个案例",
        r"\b(?:results?\s+(?:of|from|in)|outcomes?\s+of|performance\s+in)\s+one(?=\s+case\b)",
    ),
    (
        r"某(?:一|个|种)?[\u4e00-\u9fff]{0,6}神经网络",
        r"\bone(?=\s+(?:artificial\s+)?neural network\b)",
    ),
    (r"某一[\u4e00-\u9fff]", r"\bany\s+one\b(?!\s+of\b)"),
    (
        r"某类[^。；]{0,30}另一(?:个|类)?群体",
        r"\bone(?=\s+(?:cohort|population|group)\b[^.!?]*\banother\b)",
    ),
    (r"举出的情形|举例", r"(?:^|(?<=[.!?])\s+)\bone(?=\s+example\s+is\b)"),
    (r"(?:只|仅)是[^。；]{0,30}的一部分", r"\bonly\s+one(?=\s+(?:part|component|element) of\b)"),
    (r"的一部分", r"\bone(?=\s+(?:part|component|element) of\b)"),
    (_INDEFINITE_THRESHOLD, r"\bone(?=\s+(?:barrier|threshold|hurdle)\b)"),
    (_INDEFINITE_STUDY, r"^\s*\bone(?=\s+(?:[a-z]+\s+){0,4}study\b)"),
    (
        r"^一种[^。；]{0,8}(?:做法|方法)是",
        r"^\s*\bone(?=\s+(?:[a-z]+\s+){0,3}(?:approach|method)\s+is\b)",
    ),
    (r"另一(?:条|种)机制", r"\bone(?=\s+(?:further|additional)\s+mechanism\b)"),
    (
        r"另一层(?:难题|问题|困难)",
        r"\bone(?=\s+(?:further|additional)\s+(?:challenge|difficulty|problem)\b)",
    ),
    (
        r"两者|二者",
        r"\b(?:(?:between|conflat(?:e|ing))\s+the\s+two\b(?!\s+\w)"
        r"|the\s+two(?=\s+(?:match|agree|differ|align|interact|coincide)\b))",
    ),
    (r"能否|能不能|(?:可|能够)(?=[\u4e00-\u9fff])", _GENERIC_ONE),
    (
        _PAIRED_OPTION,
        r"\bone(?=\s+(?:path|route|approach|option|method)\b[^.!?]{0,180}"
        r"\b(?:another|the\s+other)\b)",
    ),
    (
        _REFERENCED_PASSAGE,
        r"\b(?:one(?=\s+(?:part|passage|paragraph|section)\s+(?:says|explains|notes|states)\b)"
        r"|in\s+one(?=\s+place,?\s+(?:it|the\s+(?:document|report|material))"
        r"\s+(?:says|explains|notes|states)\b))",
    ),
    (
        rf"{_TOPIC_INTRODUCTION}|(?:关键|重要|主要|核心)(?:工作|任务|机制|方法)之一",
        r"\bone(?=\s+(?:(?:key|important|main|central)\s+)?"
        r"(?:mechanism|approach|method|task|example)(?:\s+in\s+[^.,;!?]{1,40})?\s+is\b)",
    ),
    (
        r"(?:展示|说明|呈现)[^。；，]{0,32}的(?:路径|途径)",
        r"\b(?:show(?:s|ed)?|illustrat(?:es|ed)|present(?:s|ed))\s+one"
        r"(?=\s+(?:path|route|approach)\s+(?:from|to)\b)",
    ),
    (r"其中一[个项种]", r"\bone(?=\s+(?:product|example|method)\s+that\b)"),
    (r"之一", r"\bone(?=\s+of\s+(?:its|their|the)\s+)"),
    (r"某一(?:环节|步骤|阶段)", r"\bone(?=\s+(?:stage|step|phase)\b)"),
    (
        r"(?:采用|选择|使用)哪种",
        r"\b(?:choosing|selecting|using)\s+one(?=\s+(?:(?:often|usually|typically)\s+)?"
        r"(?:involves|requires|depends)\b)",
    ),
    (
        _ILLUSTRATIVE_PERSON,
        r"\bone(?=\s+(?:[a-z]+\s+){0,2}(?:driver|applicant|policyholder|insured|person|customer)\b)",
    ),
    (_ONE_TIME, r"\bone(?=[-‐‑‒–—](?:time|off)\b)"),
)
_BALANCED_CONTRAST = re.compile(
    r"\bon (?:the one hand|one side)\b" r"(?=(?:[^.!?]|(?<=\d)\.(?=\d))*\bon the other\b)",
    re.I,
)
_EXACT_ENGLISH_COUNT = re.compile(
    r"\b(?:only|just|exactly|precisely|at (?:least|most)|no (?:more|fewer) than|a total of)\s*$",
    re.I,
)
_EXACT_ENGLISH_COUNT_SUFFIX = re.compile(
    r"\s+[a-z]+(?:[ -][a-z]+){0,3}(?:\s+(?:only|alone)(?=\s*[,.;!?)]|$)"
    r"|\s*,?\s+(?:in\s+total|altogether)\b|\s*[,;]?\s+and\s+no\s+(?:others?|more)\b)",
    re.I,
)
_YEAR_NUMBER = r"[12][0-9]{3}"
_CHINESE_YEAR_RANGE = re.compile(
    rf"(?<![\d+\-−])(?P<first>{_YEAR_NUMBER})(?P<separator>[-–—]){_YEAR_NUMBER}年"
)
_YEAR_CUES = re.compile(
    rf"\b(?:copyright\s+(?:year\s+(?:is|of)\s+|©\s*)?|issued\s+(?:in|before|after)\s+)"
    rf"(?P<year>{_YEAR_NUMBER})\b",
    re.I,
)
_YEAR_RANGES = re.compile(
    rf"\b(?P<first>{_YEAR_NUMBER})(?:\s*(?:[-–—]|\bto\b|\bthrough\b)\s*(?:the year\s+)?)"
    rf"(?P<last>{_YEAR_NUMBER}|[0-9]{{2}})\b"
)
_EN_YEAR_INTERVAL = (
    rf"(?P<phrase>(?:the\s+years?\s+)?(?P<year>{_YEAR_NUMBER})"
    rf"\s*(?:[-–—]|\bto\b|\bthrough\b)\s*(?:the\s+years?\s+)?"
    rf"(?P<last>{_YEAR_NUMBER}))"
)

_CARDINAL_WORDS = "zero one two three four five six seven eight nine ten eleven twelve".split()
_FRACTION_ORDINALS = "third fourth fifth sixth seventh eighth ninth tenth".split()
_FRACTION_DENOMINATORS = {word: i for i, word in enumerate(_FRACTION_ORDINALS, 3)}
_FRACTION_DENOMINATORS.update(half=2, halve=2)
_ZH_SMALL_INTEGER = r"(?:[0-9]{1,2}|[零一二两三四五六七八九十]{1,3})"
_EN_SMALL_INTEGER = rf"(?:[0-9]{{1,2}}|{'|'.join(_CARDINAL_WORDS)})"
_COUNTED_OBJECTS = (
    ("business_line", r"业务线", r"(?:lines? of business|business lines?)"),
    ("employee", r"员工", r"(?:employees?|staff(?: members?)?|workforce)"),
    ("policy", r"保单", r"polic(?:y|ies)"),
    ("claim", r"赔案", r"claims?"),
    ("model", r"模型", r"models?"),
    ("rule", r"(?:规则|检验|法则)", r"(?:rules?|tests?)"),
    ("mile", r"英里", r"miles?"),
    ("kilometer", r"(?:千米|公里)", r"(?:kilomet(?:er|re)s?|km)"),
)
_ZH_OBJECT = "|".join(f"(?P<zh_{name}>{zh})" for name, zh, _ in _COUNTED_OBJECTS)
_ZH_PREFIX_OBJECT = "|".join(f"(?P<pre_{name}>{zh})" for name, zh, _ in _COUNTED_OBJECTS)
_EN_OBJECT = "|".join(f"(?P<en_{name}>{en})" for name, _, en in _COUNTED_OBJECTS)
_GROUP_NAME_WORD = r"[A-Z][\w’'-]*"
_GROUP_NAME = rf"(?-i:{_GROUP_NAME_WORD}(?:\s+{_GROUP_NAME_WORD}){{0,3}})"
_SCOPE_SENTENCE_BOUNDARY = re.compile(r"[:;!?]|(?<!\b[a-z])\.", re.I)
_SCOPE_TIME = re.compile(
    r"(?:within|after|before|during|in)\s+(?:[\w'-]+\s+){0,3}"
    r"(?:minutes?|hours?|days?|weeks?|months?|quarters?|years?)"
    r"(?:\s+(?:of|after|before)\s+(?:(?:the|its)\s+)?[\w'-]+)?\b",
    re.I,
)
_SCOPE_APPROXIMATION = re.compile(r"(?:about|around|roughly|approximately|nearly)?", re.I)
_SCOPE_PREPOSITION = re.compile(r"(at|for|from|in|of|within)\s+([^,]{1,64})", re.I)
_SCOPE_FRAMING = re.compile(
    r"(?:example|instance|comparison|clarity|reference|"
    r"this (?:case|context|analysis|study|purpose)|"
    r"the (?:analysis|study|data|dataset|report|company|firm|organisation|organization|insurer))",
    re.I,
)
_SCOPE_NAME_TOKEN = r"(?:(?:[A-Z]\.){2,}|[A-Z][\w’'-]*)"
_SCOPE_NAMES = re.compile(rf"\b{_SCOPE_NAME_TOKEN}(?:\s+{_SCOPE_NAME_TOKEN})*")
_SCOPE_PREDICATE = re.compile(
    r"\b(?:am|is|are|was|were|have|has|had|do|does|did|will|would|can|could|"
    r"must|may|should|use[ds]?|participate[ds]?|respond[sed]*)\b",
    re.I,
)
_EMPLOYEE_ATTACHMENT = re.compile(
    r"\s+(?:(?:who|that)\s+(?:(?:are|were|have been|had been)\s+)?"
    r"|(?:[a-z]+(?:ing|ed)\s+){1,2}(?=(?:at|by|for|from|in|of|within)\b))",
    re.I,
)
_EMPLOYEE_SUBJECT = re.compile(
    rf"\s*(?P<group>{_GROUP_NAME})\s+(?:had|saw|observed|recorded|counted)\s+"
    r"(?:(?:about|around|roughly|approximately|nearly)\s+)?$",
    re.I,
)
_GROUP_WORD = (
    r"(?!(?:am|is|are|was|were|be|has|have|had|will|would|could|do|did|"
    r"use[ds]?|work[sed]*|participate[ds]?|respond[sed]*)\b)[\w’'-]+"
)
_GROUP_DETAIL = re.compile(
    r"\s+(?:at|from|in|within|of|for)\s+(?!(?:least|most|once|total|general|all|"
    r"the\s+year|[0-9]+)\b)"
    rf"(?P<group>{_GROUP_NAME}|{_SCOPE_FRAMING.pattern}\b"
    r"(?!\s+(?:at|by|from|of|for|in|within|named|called)\b)"
    rf"|{_GROUP_WORD}(?:\s+{_GROUP_WORD}){{0,5}})",
    re.I,
)
_GROUP_DETERMINER = (
    r"(?:the\s+(?:company|firm|organisation|organization|insurer)['’]s|a|an|the|its|their)"
)


def _context_words(text):
    return " ".join(re.findall(r"[^\W_]+", text.casefold()))


def _adjacent_scopes(text, end):
    # Only comma-delimited phrases directly before this quantity or its noun qualify it.
    clause = _SCOPE_SENTENCE_BOUNDARY.split(text[:end])[-1]
    parts = clause.split(",")
    if len(parts) < 2 or not _SCOPE_APPROXIMATION.fullmatch(parts[-1].strip()):
        return
    for part in reversed(parts[:-1]):
        part = part.strip()
        if time_span := _SCOPE_TIME.match(part):
            part = part[time_span.end() :].strip()
            if not part:
                continue
        scope = _SCOPE_PREPOSITION.fullmatch(part)
        if not scope:
            break
        if not _SCOPE_FRAMING.fullmatch(scope[2]):
            yield scope[2]


def _attached_names(fragment):
    local = _SCOPE_SENTENCE_BOUNDARY.split(fragment, maxsplit=1)[0].split(",", 1)[0]
    local = _SCOPE_PREDICATE.split(local, maxsplit=1)[0]
    for match in _SCOPE_NAMES.finditer(local):
        name = re.sub(r"['’]s\b", "", match[0], flags=re.I)
        normalized = re.sub(r"^(?:a|an|the|its|their)(?:\s+|$)", "", _context_words(name))
        if normalized:
            yield normalized


_PART_WHOLE_PATTERNS = {
    False: (
        (
            "fraction",
            re.compile(
                rf"(?P<prefix>(?:{_ZH_PREFIX_OBJECT})(?:当|之)?中(?:的|有)?)?"
                rf"{_ZH_INTEGER_START}(?P<total>{_ZH_SMALL_INTEGER})分之(?P<part>{_ZH_SMALL_INTEGER})"
                rf"(?(prefix)(?![\d零一二两三四五六七八九十百千万])"
                rf"|(?:的?(?:{_ZH_OBJECT})|(?=\s*[,，。.;；:：!?！？)]|$)))"
            ),
        ),
        (
            "subset",
            re.compile(
                rf"{_ZH_INTEGER_START}(?P<total>{_ZH_SMALL_INTEGER})"
                rf"[个条份名]?(?:{_ZH_OBJECT})(?:当|之)?中[，,]?(?:的|有)?"
                rf"(?P<part>{_ZH_SMALL_INTEGER})(?![\d.零一二两三四五六七八九十百千万])[个条份名]?"
            ),
        ),
    ),
    True: (
        (
            "fraction",
            re.compile(
                rf"(?<![\d.])\b(?P<part>{_EN_SMALL_INTEGER}|a)(?:(?P<hyphen>[-‐‑‒–—])|\s+)"
                rf"(?P<total>{'|'.join(_FRACTION_DENOMINATORS)})s?\b(?![-‐‑‒–—])"
                rf"(?:(?:\s+of\s+(?:{_GROUP_DETERMINER}\s+)?"
                rf"(?:(?P<owner>{_GROUP_NAME}|[\w’'-]+)['’]s\s+|(?P<named_group>{_GROUP_NAME})\s+)?"
                rf"|(?(hyphen)\s+|(?!)))(?:{_EN_OBJECT})\b|(?=\s*[,.;:!?)]|$))",
                re.I,
            ),
        ),
        (
            "subset",
            re.compile(
                rf"(?<![\d.])\b(?P<part>{_EN_SMALL_INTEGER})\s+(?:out\s+)?of\s+(?:the\s+)?"
                rf"(?P<total>{_EN_SMALL_INTEGER})\s+(?:{_EN_OBJECT})\b",
                re.I,
            ),
        ),
    ),
}


def _part_whole_spans(text, english):
    def cardinal(word):
        if word.isascii() and word.isdecimal():
            return int(word)
        if english:
            return _CARDINAL_WORDS.index(word)
        return int(articles._chinese_number(word))

    for dimension, pattern in _PART_WHOLE_PATTERNS[english]:
        for match in pattern.finditer(text):
            part, total = match["part"].casefold(), match["total"].casefold()
            try:
                part = 1 if part == "a" else cardinal(part)
                total = (
                    _FRACTION_DENOMINATORS[total]
                    if english and dimension == "fraction"
                    else cardinal(total)
                )
            except ValueError:
                continue
            if total == 0 or (dimension == "subset" and part > total):
                continue
            object_type = next(
                (
                    name.split("_", 1)[1]
                    for name, value in match.groupdict().items()
                    if name.startswith(("en_", "zh_", "pre_")) and value
                ),
                "",
            )
            unit = f"{dimension}:{object_type}" if object_type else dimension
            qualifiers = set()
            if english and object_type:
                parts = match.groupdict()
                if owner := parts.get("owner") or parts.get("named_group"):
                    qualifiers.add(_context_words(owner))
                qualifiers.update(
                    _context_words(scope)
                    for scope in _adjacent_scopes(text, match.start())
                    if re.fullmatch(_GROUP_NAME, scope)
                    or re.search(r"\b(?:department|division|branch|office|team)\b$", scope, re.I)
                )
                if detail := _GROUP_DETAIL.match(text, match.end()):
                    group = _context_words(detail["group"])
                    if not _SCOPE_FRAMING.fullmatch(group):
                        qualifiers.add(re.sub(r"^(?:the|a|an)\s+", "", group))
                if object_type == "employee":
                    if attachment := _EMPLOYEE_ATTACHMENT.match(text, match.end()):
                        qualifiers.update(_attached_names(text[attachment.end() :]))
                    prefix = _SCOPE_SENTENCE_BOUNDARY.split(text[: match.start()])[-1]
                    if subject := _EMPLOYEE_SUBJECT.fullmatch(prefix.rsplit(",", 1)[-1]):
                        qualifiers.add(_context_words(subject["group"]))
            yield match.start(), match.end(), (unit, (part, total)), frozenset(qualifiers)


_TITLE_WORD = r"(?:[A-Z][\w’'‐‑-]*|of|the|and|for|on|&)"
_TITLE_PUNCTUATION = str.maketrans("’‐‑", "'--")
_CLAUSE_END = r"(?=\s*[,.;:!?)]|$)"
_EVENT_TYPES = (
    ("summit", ("峰会",), ("Summit",)),
    ("conference", ("会议", "大会", "年会"), ("Conference", "Congress", "Convention", "Meeting")),
    ("forum", ("论坛",), ("Forum",)),
    ("symposium", ("研讨会",), ("Symposium", "Seminar")),
    ("workshop", ("研习会", "工作坊"), ("Workshop",)),
)
_ZH_EVENT_NAMES = "|".join(name for _, names, _ in _EVENT_TYPES for name in names)
_EN_EVENT_NAMES = "|".join(name for _, _, names in _EVENT_TYPES for name in names)
_EVENT_KIND = {name: kind for kind, zh, en in _EVENT_TYPES for name in (*zh, *en)}
# shortcut: recognize attested year contexts, extend with evidence and role-specific cases.
_ZH_YEAR_PHRASES = (
    (
        "event",
        re.compile(
            rf"(?<![\d.+\-−])(?P<year>{_YEAR_NUMBER})年(?:召开的|举行的|举办的)?"
            r"(?:(?!发布|发表|公布|出版|刊登|刊发|披露|报告|提交|准备|召开|举行|举办|参加|出席|介绍)"
            rf"[^\d，。；、：]){{0,20}}?(?P<event_kind>{_ZH_EVENT_NAMES})"
        ),
    ),
    ("deliverable", re.compile(rf"(?<![\d.+\-−])(?P<year>{_YEAR_NUMBER})年的?交付(?:文件|成果)")),
    (
        "accident_period",
        re.compile(
            rf"覆盖\s*(?P<year>{_YEAR_NUMBER})\s*(?:至|到|[-–—])"
            rf"\s*(?P<last>{_YEAR_NUMBER})年的事故年度(?:经验|数据)"
        ),
    ),
    (
        "data_period",
        re.compile(
            r"(?:数据|资料|记录)(?:(?:包含|包括|收录)[^。，；]{1,60}，)?"
            rf"(?:年份[^。，；]{{0,12}}?|(?:所)?覆盖[^。，；]{{0,8}}?|涵盖|范围为)"
            rf"(?P<year>{_YEAR_NUMBER})\s*(?:至|到|[-–—])\s*"
            rf"(?P<last>{_YEAR_NUMBER})年"
        ),
    ),
)
_EN_EVENT_START = r"(?:(?i:\b(?:for|at|during)\s+)|(?m:^))(?i:(?:the\s+)?)"
_EN_EVENT_END = (
    r"(?=\s*(?:[,.;:!?)]|$)|\s+(?i:was|were|is|are|will|where|held|and|but)\b"
    r"|\s+(?i:in|at|near)\s+[A-Z])"
)
_ACCIDENT_SCOPE_BOUNDARY = re.compile(
    r"(?:[,:;!?]|(?<!\b[a-z])\.|\b(?:that|shows?|showed|reports?|reported|"
    r"describes?|described|explains?|explained|presents?|uses?|used|includes?|covers?|covered)\b"
    r"|\b(?:we|they|it|(?:the|this)\s+(?:study|analysis|authors|researchers|report|paper|model|team))"
    r"\s+(?:also\s+)?simulated\b)\s*",
    re.I,
)
_ACCIDENT_SCOPE_SUFFIX = re.compile(r"^\s*\)?\s*(?:(?:was|were)\s+simulated\b)?", re.I)
_ACCIDENT_DATA_SOURCE = re.compile(
    r"\s*(?:,\s*(?=(?:using|based on|drawn from)\b))?"
    r"(?:with|using|based on|drawn from|from|on the basis of)\s+",
    re.I,
)
_ACCIDENT_SOURCE_NOUN = (
    r"(?:data(?:sets?)?|experience|observations?|records?|samples?|claims?|loss(?:es)?)"
)
_ACCIDENT_GENERIC_DATA = re.compile(
    rf"(?:(?:same|available|original|source|study|simulation|simulated|synthetic|illustrative)\s+)*"
    rf"{_ACCIDENT_SOURCE_NOUN}"
)
_EN_YEAR_PHRASES = (
    (
        "event",
        re.compile(
            rf"{_EN_EVENT_START}(?P<phrase>(?P<name_prefix>(?:{_TITLE_WORD}\s+){{0,8}})"
            rf"(?P<year>{_YEAR_NUMBER})\s+(?P<name>(?:{_TITLE_WORD}\s+){{0,8}}"
            rf"(?P<event_kind>{_EN_EVENT_NAMES})))"
            rf"{_EN_EVENT_END}"
        ),
    ),
    (
        "event",
        re.compile(
            rf"{_EN_EVENT_START}(?P<phrase>(?P<name>(?:{_TITLE_WORD}\s+){{0,12}}"
            rf"(?P<event_kind>{_EN_EVENT_NAMES}))"
            r"(?i:(?:(?:,\s*|\s+)(?:held|which\s+(?:took\s+place|was\s+held|occurred)))?"
            r"\s+in\s+(?:the\s+year\s+)?)"
            rf"(?P<year>{_YEAR_NUMBER})){_EN_EVENT_END}"
        ),
    ),
    (
        "deliverable",
        re.compile(
            rf"\b(?P<phrase>(?P<name>(?:{_TITLE_WORD}\s+){{0,8}})"
            rf"Deliverable\s+\((?P<year>{_YEAR_NUMBER})\))"
        ),
    ),
    (
        "deliverable",
        re.compile(
            rf"\b(?:a|the)\s+(?P<phrase>(?P<year>{_YEAR_NUMBER})\s+deliverable){_CLAUSE_END}", re.I
        ),
    ),
    (
        "deliverable",
        re.compile(
            r"\bthe\s+(?:source\s+)?(?:document|file|report|material)\s+(?:is|was)\s+"
            r"(?:labeled|labelled|identified|described|designated|marked)\s+(?:as\s+)?"
            rf"a\s+(?P<phrase>deliverable\s+(?:for\s+the\s+year|(?:in|from)(?:\s+the\s+year)?)"
            rf"\s+(?P<year>{_YEAR_NUMBER})){_CLAUSE_END}",
            re.I,
        ),
    ),
    (
        "deliverable",
        re.compile(
            rf"\b(?P<phrase>(?P<name>(?:{_TITLE_WORD}\s+){{1,8}})(?i:deliverable)"
            r"\s+(?i:for\s+the\s+year|in(?:\s+the\s+year)?)"
            rf"\s+(?P<year>{_YEAR_NUMBER})){_CLAUSE_END}"
        ),
    ),
    (
        "data_period",
        re.compile(
            r"\b(?:data(?:set)?|records?|series|observations?)"
            r"(?:\s+years?\s+(?:specified\s+in\s+the\s+article\s+)?(?:are|were|is|was)\s+(?:explicitly\s+)?"
            r"|\s+(?:cover(?:s|ed)?|span(?:s|ned)?)\s+(?:(?:the\s+)?period\s+)?(?:from\s+)?"
            r"|\s+from\s+"
            r"|\s+(?:is\s+composed\s+of|contains?|includes?|comprises?)"
            r"\s+\d+(?:,\d{3})*(?:\s+[a-z][\w'-]*){0,4}?"
            r"\s+(?:records?|narratives?|observations?|entries|cases)\s+covering"
            r"(?:\s+[\w'-]+){0,4}?\s+(?:(?:over\s+)?(?:the\s+)?period\s+(?:from\s+)?|from\s+))"
            rf"{_EN_YEAR_INTERVAL}(?:\s+inclusive)?{_CLAUSE_END}",
            re.I,
        ),
    ),
    (
        "accident_period",
        re.compile(
            r"\baccident[-\s]+year(?:\s+(?:experience|data)\s+(?:covering|spanning|from)\s+"
            r"|s\s*\()"
            rf"{_EN_YEAR_INTERVAL}(?:\s+inclusive)?"
            r"(?=\s*(?:[),.;:!?]|$)|\s+(?:was|were)\s+simulated\b)",
            re.I,
        ),
    ),
)


@dataclass(frozen=True)
class _YearPhrase:
    role: str
    event_kind: str | None
    values: tuple[Decimal, ...]
    positions: tuple[tuple[int, int], ...]
    wording: str
    subject: str
    qualifiers: tuple[str, ...]

    @property
    def key(self):
        return self.role, self.event_kind, self.values


def _year_phrases(text, patterns):
    for role, pattern in patterns:
        for match in pattern.finditer(text):
            parts = match.groupdict()
            groups = [group for group in ("year", "last") if parts.get(group)]
            subject = (parts.get("name_prefix") or "") + (parts.get("name") or "")
            qualifiers = ()
            if role == "accident_period" and patterns is _EN_YEAR_PHRASES:
                prefix = _context_words(_ACCIDENT_SCOPE_BOUNDARY.split(text[: match.start()])[-1])
                prefix = re.sub(r"^(?:the|a|an)\s+", "", prefix)
                qualifiers = (prefix,) if prefix else ()
                if prefix.startswith("simulated "):
                    qualifiers = ("simulated", prefix.removeprefix("simulated "))
                elif prefix.endswith(" simulated"):
                    qualifiers = (prefix.removesuffix(" simulated"), "simulated")
                qualifiers += tuple(
                    _context_words(scope) for scope in _adjacent_scopes(text, match.start())
                )
                suffix = _ACCIDENT_SCOPE_SUFFIX.sub(" ", text[match.end() :], count=1)
                suffix = re.sub(r"^\s+to reflect\s+", " for ", suffix, flags=re.I)
                if detail := _GROUP_DETAIL.match(suffix):
                    description = _context_words(detail["group"])
                    if not _SCOPE_FRAMING.fullmatch(description):
                        qualifiers += (description,)
                qualifiers += tuple(_attached_names(suffix))
                if data_source := _ACCIDENT_DATA_SOURCE.match(suffix):
                    detail = _SCOPE_SENTENCE_BOUNDARY.split(suffix[data_source.end() :], 1)[0]
                    detail = _context_words(detail.split(",", 1)[0])
                    if re.search(rf"\b{_ACCIDENT_SOURCE_NOUN}\b", detail):
                        detail = re.sub(
                            r"^(?:a|an|the|this|that|these|those|its|their|our)\s+", "", detail
                        )
                        if not _ACCIDENT_GENERIC_DATA.fullmatch(detail):
                            detail = re.sub(
                                rf"^{_ACCIDENT_SOURCE_NOUN}\s+(?:from|of|for|on)\s+"
                                rf"|\s+{_ACCIDENT_SOURCE_NOUN}$",
                                "",
                                detail,
                            )
                            if not _SCOPE_FRAMING.fullmatch(detail):
                                qualifiers += (detail,)
            yield _YearPhrase(
                role,
                _EVENT_KIND.get(parts.get("event_kind")),
                tuple(Decimal(match[group]) for group in groups),
                tuple(match.span(group) for group in groups),
                parts.get("phrase") or match[0],
                re.sub(
                    r"^(?:the|a|an) ",
                    "",
                    " ".join(subject.translate(_TITLE_PUNCTUATION).split()).casefold(),
                ),
                qualifiers,
            )


def _bound_year_phrases(original, evidence, spans):
    saved_years = {
        (start, event[1]) for start, _, event in spans if event[0] == "year" and event[2] == 0
    }
    if not saved_years or not evidence:
        return [], []
    saved = [
        phrase
        for phrase in _year_phrases(original, _ZH_YEAR_PHRASES)
        if all(
            (start, year) in saved_years
            for (start, _), year in zip(phrase.positions, phrase.values, strict=True)
        )
    ]
    if not saved:
        return [], []
    counts = Counter(phrase.key for phrase in saved)
    cited = defaultdict(list)
    headings = defaultdict(list)
    seen = set()
    for item in evidence:
        identity = item.get("id")
        if not identity or identity in seen:
            continue
        seen.add(identity)
        quote = articles._prose(str(item.get("quote") or ""))
        for phrase in _year_phrases(quote, _EN_YEAR_PHRASES):
            candidates = cited[phrase.key]
            if not phrase.subject or all(
                previous.subject != phrase.subject for _, previous in candidates
            ):
                candidates.append((identity, phrase))
        for phrase in _year_phrases(str(item.get("section") or ""), _EN_YEAR_PHRASES):
            if phrase.key in counts and not any(
                re.search(rf"(?<!\d){year}(?!\d)", quote) for year in phrase.values
            ):
                headings[phrase.key].append((identity, phrase))
    for key, candidates in headings.items():
        if not cited[key]:
            cited[key] = candidates
    bindings, ambiguous = [], []
    for phrase in saved:
        candidates = cited[phrase.key]
        if counts[phrase.key] == len(candidates) == 1:
            bindings.append((phrase, *candidates[0]))
        else:
            names = {candidate.subject for _, candidate in candidates if candidate.subject}
            if len(names) > 1:
                ambiguous.append((phrase, names))
    return bindings, ambiguous


def _english_year_spans(text: str) -> dict[tuple[int, int], Decimal]:
    years = {match.span("year"): Decimal(match["year"]) for match in _YEAR_CUES.finditer(text)}
    for match in _YEAR_RANGES.finditer(text):
        before = text[max(0, match.start() - 50) : match.start()]
        after = text[match.end() :]
        if not (
            re.search(
                r"\b(?:data|dataset|series|records)\s+(?:covers?|covered|includes?|spans?|spanned|from)"
                r"(?:\s+\w+){0,3}\s+$",
                before,
                re.I,
            )
            and re.match(r"\s*[,.;)]|$", after)
            or re.match(r"\s+(?:[A-Z][\w’'-]*\s+){1,8}(?:Report|Study|Survey)\b", after)
        ):
            continue
        first, last = match["first"], match["last"]
        years[match.span("first")] = Decimal(first)
        years[match.span("last")] = Decimal(first[:2] + last if len(last) == 2 else last)
    return years


def _is_chinese_non_count(text, match):
    before = text[: match.start()]
    if _EXACT_CHINESE_COUNT.search(before):
        return False
    if match[0] == "一项":
        # Keep both counts when the sentence compares groups, including across a semicolon.
        left = _SENTENCE_END.split(before)[-1]
        right = _SENTENCE_END.split(text[match.end() :], maxsplit=1)[0]
        negated = "不是" in left
        if negated:
            other = f"{left} {right}"
        else:
            other = "，".join(
                [*_COUNT_CLAUSE_BREAK.split(left)[:-1], *_COUNT_CLAUSE_BREAK.split(right)[1:]]
            )
        if (
            any(unit == "number" for unit, _ in articles._quantities(other))
            or re.search(r"(?:^|[,，;；])\s*[二两三四五六七八九十]", other)
            or (negated and ("而是" in right or re.search(r"[二两三四五六七八九十]", other)))
        ):
            return False
    return True


def _english_non_count_matches(text, original):
    claimed = []
    yield from _ENGLISH_LEXICAL_NON_COUNTS.finditer(text)
    yield from _BALANCED_CONTRAST.finditer(text)
    for match in re.finditer(r"\bone(?=\s+hot\s+(?:encodings?|encoded|vectors?)\b)", text, re.I):
        if not (
            _EXACT_ENGLISH_COUNT.search(text[: match.start()])
            or _EXACT_ENGLISH_COUNT_SUFFIX.match(text, match.end())
        ):
            yield match
    for chinese, phrase in _ENGLISH_NON_COUNTS:
        source = (
            match
            for match in re.finditer(chinese, original)
            if _is_chinese_non_count(original, match)
            and not any(match.start() < end and start < match.end() for start, end in claimed)
        )
        for saved, translated in zip(source, re.finditer(phrase, text, re.I)):
            if not (
                _EXACT_ENGLISH_COUNT.search(text[: translated.start()])
                or _EXACT_ENGLISH_COUNT_SUFFIX.match(text, translated.end())
            ):
                claimed.append(saved.span())
                yield translated


def _quantity_spans(text: str, *, english=False, original="", year_spans=None, strict=True):
    occurrences = []
    non_counts = (
        _english_non_count_matches(text, original)
        if english
        else (
            match
            for match in _CHINESE_NON_COUNTS.finditer(text)
            if _is_chinese_non_count(text, match)
        )
    )
    masked = list(text)
    for match in non_counts:
        start, end = match.span("token") if "token" in match.re.groupindex else match.span()
        masked[start:end] = " " * (end - start)
    years = year_spans or {}
    if not english:
        for match in _CHINESE_YEAR_RANGE.finditer(text):
            masked[match.start("separator")] = "–"
            years[match.span("first")] = Decimal(match["first"])
    articles._quantities("".join(masked), strict=strict, occurrences=occurrences)
    dates = _date_events(text)
    ordinal_occurrences = [
        (start, end, value, exponent)
        for start, end, dimension, value, exponent in occurrences
        if dimension.startswith("ordinal:")
    ]
    events = []
    for start, end, dimension, value, exponent in occurrences:
        if (
            english
            and dimension == "number"
            and any(
                ordinal_start == start
                and end <= ordinal_end
                and value == ordinal_value
                and exponent == ordinal_exponent
                for ordinal_start, ordinal_end, ordinal_value, ordinal_exponent in ordinal_occurrences
            )
        ):
            continue
        if dimension == "number":
            year = years.get((start, end))
            if year is None and text[start] == "-":
                year = years.get((start + 1, end))
                if year is not None:
                    start += 1
            if year is not None:
                dimension, value, exponent = "year", year, 0
        elif dimension == "year" and 1000 <= abs(value) < 3000:
            spelling = text[start:end]
            if (
                english
                and re.search(r"\b(?:years?|decades?)\s*$", spelling, re.I)
                or not english
                and re.fullmatch(r"[-−]?\d{4}年", spelling)
                and (
                    re.search(r"(?:历时|耗时|持续|长达|为期)\s*$", text[:start])
                    or re.match(r"期(?!间)|之久", text[end:])
                )
            ):
                dimension = "year_duration"
        events.append((start, end, (dimension, value, exponent)))
    if not english:
        for match in _ZH_CLASSIFIER_COUNT.finditer(text):
            start, end = match.span("count")
            if any(start <= event_start < end for event_start, _, _ in events):
                continue
            number = match["number"]
            try:
                value = Decimal(number if number.isdecimal() else articles._chinese_number(number))
            except ValueError:
                if strict:
                    raise articles._UnsupportedNumberFormat(number) from None
                continue
            events.append((start, end, ("number", value, 0)))
    for start, end, signature, _ in _part_whole_spans(text, english):
        events = [event for event in events if not (start <= event[0] and event[1] <= end)]
        events.append((start, end, signature))
    for start, end, year, month, day in dates:
        events = [event for event in events if not (start <= event[0] and event[1] <= end)]
        year_value, month_value = Decimal(year), Decimal(month)
        signature = (
            "calendar_date",
            (year_value, year_value.as_tuple().exponent),
            (month_value, month_value.as_tuple().exponent),
            None if day is None else (Decimal(day), Decimal(day).as_tuple().exponent),
        )
        events.append((start, end, signature))
    return sorted(events, key=lambda item: (item[0], item[1]))


def _quantity_without_precision(event):
    return event[:2] if isinstance(event[1], Decimal) else event


def _cited_quantities(evidence, expected):
    matches = defaultdict(list)
    if not expected:
        return matches
    expected_values = {_quantity_without_precision(event) for event in expected}
    cited_ids = set()
    for item in evidence:
        identity = item.get("id")
        if not identity or identity in cited_ids:
            continue
        cited_ids.add(identity)
        text = articles._prose(str(item.get("quote") or ""))
        year_spans = _english_year_spans(text)
        spans = _quantity_spans(text, english=True, year_spans=year_spans, strict=False)
        ranges = {
            span: match[0]
            for match in _YEAR_RANGES.finditer(text)
            for span in (match.span("first"), match.span("last"))
            if span in year_spans
        }
        for start, end, event in spans:
            if _quantity_without_precision(event) in expected_values:
                matches[event].append([identity, ranges.get((start, end), text[start:end]).strip()])
    return matches


def _quantity_contract(material: dict) -> dict:
    fields = {"title_en": (material["title_zh"], [])}
    for index, section in enumerate(material["sections"], 1):
        fields[f"heading_{index}"] = (section["heading_zh"], [])
        for offset, claim in enumerate(section["claims"], 1):
            fields[f"claim_{index}_{offset}"] = (claim["text"], claim["evidence"])

    contract = {}
    for field, (text, evidence) in fields.items():
        spans = _quantity_spans(text)
        if spans:
            counts = Counter(_quantity_without_precision(event) for _, _, event in spans)
            span_counts = Counter((start, end) for start, end, _ in spans)
            cited = _cited_quantities(evidence, {event for _, _, event in spans})
            cited_counts = Counter()
            for event, anchors in cited.items():
                cited_counts[_quantity_without_precision(event)] += len(anchors)
            matches = {
                event: anchors[0]
                for event, anchors in cited.items()
                if counts[_quantity_without_precision(event)]
                == cited_counts[_quantity_without_precision(event)]
                == 1
            }
            bindings, ambiguous = _bound_year_phrases(text, evidence, spans)
            ambiguous_starts = {start for saved, _ in ambiguous for start, _ in saved.positions}
            contextual = {
                start: {
                    "cited": [identity, source.wording],
                    "context": saved.role,
                    **({"value": str(year)} if len(source.values) > 1 else {}),
                }
                for saved, identity, source in bindings
                for (start, _), year in zip(saved.positions, saved.values, strict=True)
                if counts["year", year] == 1
            }
            contract[field] = [
                {
                    "saved": text[start:end],
                    "unit": event[0],
                    **({"value": str(event[1])} if span_counts[start, end] > 1 else {}),
                    **contextual.get(
                        start,
                        (
                            {"cited": matches[event]}
                            if start not in ambiguous_starts and event in matches
                            else {}
                        ),
                    ),
                }
                for start, end, event in spans
            ]
    return contract


QUANTITY_INSTRUCTIONS = """
The input may include quantity_contract, keyed by title_en, heading_N, and claim_N_M
(1-based section and paragraph positions). Keep each field's saved quantities in order,
with the same value, unit and precision. A cited [ID, original wording] is a candidate
with a matching quantity in that paragraph's evidence. Use it only after checking that
the wording around the number supports the same fact as the saved claim.
Several entries can share the wording of a range, with each endpoint labeled by value.
Keep both parts and the group of a fraction or subset, such as "three out of four business lines".
If no cited wording matches the fact, keep the saved quantity without adding a new one.
An unlisted field expects no quantities. Use ordinary articles for indefinite expressions.
Do not add inferred counts like "the two". For calendar years use "the year YYYY" when
natural wording is ambiguous. Keep year-based durations and return periods as "N years".
A bare number must not gain a unit. Preserve full dates, original quotes and formulas.
Return only the requested translation JSON.
"""

CONTEXTUAL_YEAR_INSTRUCTIONS = """
When a candidate has context, keep the same event, deliverable or data period. Preserve the
full cited name of an event or deliverable with its year. For a data period, keep the dataset
and both endpoints together. An accident-year range is not a count or publication date.
"""


def _check_quantities(label: str, original: str, translated: str, evidence=()) -> None:
    saved_spans = _quantity_spans(original)
    bindings, ambiguous = _bound_year_phrases(original, evidence, saved_spans)
    saved_roles, translated_roles, contextual_years = {}, {}, {}
    if bindings or ambiguous:
        phrases = list(_year_phrases(translated, _EN_YEAR_PHRASES))

        def assign(saved, phrase):
            saved_roles.update((start, saved.role) for start, _ in saved.positions)
            for position, year in zip(phrase.positions, phrase.values, strict=True):
                contextual_years[position] = year
                translated_roles[position[0]] = saved.role

        for saved, identity, source in bindings:
            if saved.role == "accident_period":
                cited = next(item for item in evidence if item.get("id") == identity)
                scope = [
                    f" {_context_words(str(cited.get(key) or ''))} " for key in ("quote", "section")
                ]
            else:
                scope = []
            matches = [
                phrase
                for phrase in phrases
                if phrase.key == source.key
                and (
                    phrase.subject == source.subject
                    or (source.role == "deliverable" and not phrase.subject)
                )
                and all(any(f" {term} " in text for text in scope) for term in phrase.qualifiers)
            ]
            if len(matches) != 1:
                wording = " ".join(source.wording.split())
                if saved.role == "accident_period":
                    wording = f"accident years ({source.values[0]}–{source.values[1]})"
                raise ValueError(
                    f"{label}_number_mismatch keep the same {saved.role.replace('_', ' ')} "
                    f"and year(s) from {identity}: {wording}"
                )
            assign(saved, matches[0])
        if ambiguous:
            explicit = {
                (start, end)
                for start, end, event in _quantity_spans(
                    translated, english=True, original=original
                )
                if event[0] == "year"
            }
            for saved, names in ambiguous:
                matches = [
                    phrase
                    for phrase in phrases
                    if phrase.key == saved.key
                    and phrase.subject in names
                    and set(phrase.positions) <= explicit
                ]
                if len(matches) != 1:
                    raise ValueError(
                        f"{label}_number_mismatch multiple cited {saved.role} names share the year; "
                        f"preserve the name supported by the claim and use an explicit year"
                    )
                assign(saved, matches[0])

    def events(spans, roles):
        return [
            ("year:" + roles[start], *event[1:]) if event[0] == "year" and start in roles else event
            for start, _, event in spans
        ]

    def translated_events(year_spans):
        spans = _quantity_spans(translated, english=True, original=original, year_spans=year_spans)
        return events(spans, translated_roles)

    expected = events(saved_spans, saved_roles)
    actual = translated_events(contextual_years)
    if actual != expected and (
        years := {event for _, _, event in saved_spans if event[0] == "year"}
    ):
        natural_years = _english_year_spans(translated)
        if natural_years and set(natural_years.values()) <= {
            event[1] for event in _cited_quantities(evidence, years).keys() & years
        }:
            actual = translated_events({**natural_years, **contextual_years})
    if actual != expected:
        mistaken_year = next(
            (
                event[1]
                for event in expected
                if event[0] == "year"
                and ("number", *event[1:]) in actual
                and 1000 <= event[1] < 3000
            ),
            None,
        )
        hint = ""
        if mistaken_year is not None:
            hint = f" write 'in the year {mistaken_year}' for the same fact."
        elif actual.count(("number", Decimal(1), 0)) > expected.count(
            ("number", Decimal(1), 0)
        ) and re.search(r"\bone\b", translated, re.I):
            hint = (
                " If 'one' is a pronoun or indefinite, use a/the/each. Keep explicit source counts."
            )
        raise ValueError(
            f"{label}_number_mismatch{hint} expected={list(map(str, expected))} "
            f"actual={list(map(str, actual))} evidence={[item.get('id') for item in evidence]}"
        )
    if named := {
        (event, owner)
        for _, _, event, owner in _part_whole_spans(translated, english=True)
        if owner
    }:
        owners = defaultdict(set)
        for item in evidence:
            quote = articles._prose(str(item.get("quote") or ""))
            for _, _, event, owner in _part_whole_spans(quote, english=True):
                if owner:
                    owners[event].add(owner)
        if any(owners[event] != {owner} for event, owner in named):
            raise ValueError(f"{label}_number_mismatch keep the cited group for the fraction")


def _reject_model_evidence_marker(label: str, text: str) -> None:
    if re.search(r"\[e\d+\]", text, flags=re.IGNORECASE):
        raise ValueError(f"{label}_unexpected_evidence_marker")


def _outer_attempt_count(receipt: dict) -> int:
    return int(receipt.get("outer_attempts", receipt.get("provider_calls", 0)) or 0)


def _reserve_english_receipt_attempt(receipt: dict, route: dict, timeout: float) -> None:
    receipt["outer_attempts"] = _outer_attempt_count(receipt) + 1
    receipt.update(route)
    if route.get("backend") == "codex-cli":
        receipt["provider_calls"] = None
        receipt["internal_provider_requests"] = "unknown/unmetered"
    else:
        receipt["provider_calls"] = int(receipt.get("provider_calls") or 0) + 1
    receipt["provider_seconds"] += timeout


def validate_english_output(raw: str, source: dict) -> dict:
    if not isinstance(raw, str) or len(raw) > 40_000:
        raise ValueError("invalid_english_output_size")
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        raise ValueError("invalid_english_json") from None
    if not isinstance(value, dict) or set(value) != {"title_en", "sections"}:
        raise ValueError("invalid_english_object")

    title = value.get("title_en")
    if not isinstance(title, str) or not title.strip() or len(title) > 240:
        raise ValueError("invalid_english_title")
    _reject_model_evidence_marker("english_title", title)
    _check_quantities("english_title", str(source.get("title_zh") or ""), title)

    expected_sections = source["sections"]
    output_sections = value.get("sections")
    if not isinstance(output_sections, list) or len(output_sections) != len(expected_sections):
        raise ValueError("english_section_count_mismatch")

    translated_sections = []
    for section_index, (expected, actual) in enumerate(
        zip(expected_sections, output_sections, strict=True), start=1
    ):
        if not isinstance(actual, dict) or set(actual) != {"role", "heading_en", "paragraphs"}:
            raise ValueError(f"english_section_{section_index}_invalid")
        if actual.get("role") != expected["role"]:
            raise ValueError(f"english_section_{section_index}_order_mismatch")
        heading = actual.get("heading_en")
        if not isinstance(heading, str) or not heading.strip() or len(heading) > 240:
            raise ValueError(f"english_heading_{section_index}_invalid")
        _reject_model_evidence_marker(f"english_heading_{section_index}", heading)
        _check_quantities(f"english_heading_{section_index}", expected["heading_zh"], heading)

        paragraphs = actual.get("paragraphs")
        if not isinstance(paragraphs, list) or len(paragraphs) != len(expected["claims"]):
            raise ValueError(f"english_section_{section_index}_paragraph_count_mismatch")
        translated_paragraphs = []
        for claim_index, (claim, text) in enumerate(
            zip(expected["claims"], paragraphs, strict=True), start=1
        ):
            label = f"english_claim_{section_index}_{claim_index}"
            if not isinstance(text, str) or not text.strip() or len(text) > 6_000:
                raise ValueError(f"{label}_invalid")
            _reject_model_evidence_marker(label, text)
            _check_quantities(label, claim["text"], text, claim["evidence"])
            support = "\n".join(
                articles._prose(str(item.get("quote") or ""))
                + "\n"
                + str(item.get("section") or "")
                for item in claim["evidence"]
            )
            if any(formula not in text for formula in re.findall(r"\$[^$]+\$", claim["text"])):
                raise ValueError(f"{label}_formula_missing")
            if any(
                token in text for token in ("=", "\\", "∑", "∫", "≈", "≤", "≥")
            ) and not re.search(r"\$[^$]+\$", text):
                raise ValueError(f"{label}_formula_mismatch")
            source_quotes = Counter(_quote_values(claim["text"]))
            translated_quotes = Counter(_quote_values(text))
            if any(
                translated_quotes[quote] != count for quote, count in source_quotes.items()
            ) or any(quote not in support for quote in translated_quotes.elements()):
                raise ValueError(f"{label}_quote_mismatch")
            translated_paragraphs.append(text.strip())
        translated_sections.append(
            {
                "role": expected["role"],
                "heading_en": heading.strip(),
                "paragraphs": translated_paragraphs,
            }
        )
    return {"title_en": title.strip(), "sections": translated_sections}


def render_english_body(sections: list[dict], claims: list[dict]) -> str:
    lines = []
    claim_index = 0
    for section in sections:
        lines.append("## " + section["heading_en"])
        for text in section["paragraphs"]:
            claim = claims[claim_index]
            claim_index += 1
            if claim["kind"] == "inference":
                text = "Interpretation: " + text
            elif claim["kind"] == "example":
                text = "Illustrative example: " + text
            text += " " + " ".join(f"[{identity}]" for identity in claim["evidence_ids"])
            lines.append(text)
    if claim_index != len(claims):
        raise ValueError("english_claim_render_mismatch")
    return "\n\n".join(lines)


class EnglishTranslationService:
    """Translate only current ready Chinese rows under their separate English budget."""

    def __init__(
        self, storage, *, generator=None, now=_now, clock=time.monotonic, stop_check=lambda: False
    ):
        self.storage = storage
        self.connection = storage._conn
        if generator is not None and not inspect.iscoroutinefunction(
            getattr(generator, "generate", None)
        ):
            raise TypeError("article_generator_requires_cancellable_async_generate")
        self.generator = generator
        self.now = now
        self.clock = clock
        self.stop_check = stop_check
        self.connection.execute("SET statement_timeout = '3000ms'")
        self.connection.execute("SET lock_timeout = '3000ms'")

    def _get(self, interpretation_id):
        row = self.connection.execute(
            "SELECT payload_json FROM article_interpretations WHERE interpretation_id=?",
            (interpretation_id,),
        ).fetchone()
        return dict(row[0]) if row else None

    def _save_translation(self, draft, state):
        result = self.connection.execute(
            "UPDATE article_interpretations SET payload_json=jsonb_set(payload_json,'{english_translation}',?::jsonb,true),updated_at=CURRENT_TIMESTAMP "
            "WHERE interpretation_id=? AND payload_json->>'body_markdown_zh'=? "
            "AND COALESCE(payload_json->>'manual_edit_revision','')=?",
            (
                _json(state),
                draft["interpretation_id"],
                str(draft.get("body_markdown_zh") or ""),
                str(draft.get("manual_edit_revision") or ""),
            ),
        )
        if result.rowcount != 1:
            return False
        draft["english_translation"] = state
        return True

    def _content_totals(self, content_key):
        rows = self.connection.execute(
            "SELECT payload_json FROM article_interpretations WHERE content_key=?",
            (content_key,),
        ).fetchall()
        states = [dict(row[0]).get("english_translation") or {} for row in rows]
        calls = [
            call
            for state in states
            for attempt in state.get("attempts", [])
            for call in attempt.get("calls", [])
        ]
        starts = [state["started_at"] for state in states if state.get("started_at")]
        return {
            "calls": len(calls),
            "provider_cleanup": any(
                call.get("error") == "provider_cleanup" or call.get("status") == "cleanup_failed"
                for call in calls
            ),
            "provider_seconds": sum(
                float(
                    call.get("charged_provider_seconds", call.get("reserved_provider_seconds", 0))
                )
                for call in calls
            ),
            "started_at": min(starts) if starts else None,
        }

    def _build_messages(self, material, draft, correction=None, prior_calls=0):
        feedback = _correction_feedback(correction)
        if feedback:
            feedback_chars = len(feedback)
            feedback_bytes = len(feedback.encode("utf-8")) + 16
        elif prior_calls:
            feedback_chars = feedback_bytes = 0
        else:
            feedback_chars = MAX_CORRECTION_FEEDBACK_CHARS
            feedback_bytes = MAX_CORRECTION_FEEDBACK_BYTES
        context_tokens = int(
            (draft.get("coverage") or {}).get("context_tokens")
            or MAX_INPUT_CHARS + MAX_OUTPUT_TOKENS + 16
        )

        def fits(messages):
            chars = sum(len(message["content"]) for message in messages)
            input_bytes = sum(len(message["content"].encode("utf-8")) + 16 for message in messages)
            return (
                chars + feedback_chars <= MAX_INPUT_CHARS
                and input_bytes + feedback_bytes + MAX_OUTPUT_TOKENS <= context_tokens
            )

        try:
            contract = _quantity_contract(material)
        except ValueError:
            contract = None
        candidates = [(material, PROMPT)]
        compact = _compact_material(material)
        if compact is not None:
            candidates.append(
                (
                    compact,
                    PROMPT
                    + (
                        "\nEach claim's evidence_ids refers to the source_evidence object. "
                        "Use only the entries listed for that claim."
                    ),
                )
            )

        fallback = None
        for source, system in candidates:
            messages = [
                {"role": "system", "content": system},
                {"role": "user", "content": _json(source)},
            ]
            if contract is not None:
                instructions = QUANTITY_INSTRUCTIONS
                if any("context" in item for entries in contract.values() for item in entries):
                    instructions += CONTEXTUAL_YEAR_INSTRUCTIONS
                with_contract = [
                    {"role": "system", "content": system + instructions},
                    {
                        "role": "user",
                        "content": _json({**source, "quantity_contract": contract}),
                    },
                ]
                if fits(with_contract):
                    return with_contract, context_tokens, feedback
            if fallback is None and fits(messages):
                fallback = messages
        if fallback is not None:
            return fallback, context_tokens, feedback
        raise ValueError("english_translation_input_too_large")

    def _content_calls_exhausted_reason(self) -> str:
        runtime = getattr(getattr(self, "generator", None), "runtime", None)
        return (
            "content_outer_attempts_exhausted"
            if getattr(runtime, "backend", None) == "codex-cli"
            else "content_provider_calls_exhausted"
        )

    def _call_budget(self, draft, receipt, daily_started):
        content = self._content_totals(draft["content_key"])
        if content["calls"] >= MAX_CALLS:
            return 0.0, self._content_calls_exhausted_reason()
        if content["provider_seconds"] >= MAX_PROVIDER_SECONDS:
            return 0.0, "content_provider_seconds_exhausted"
        content_age = 0.0
        if content["started_at"]:
            content_age = max(
                0.0,
                (self.now() - datetime.fromisoformat(content["started_at"])).total_seconds(),
            )
            if content_age >= MAX_CONTENT_SECONDS:
                return 0.0, "content_wall_budget_exhausted"
        if _outer_attempt_count(receipt) >= MAX_DAILY_CALLS:
            return 0.0, "daily_outer_attempts_exhausted"
        if receipt["provider_seconds"] >= MAX_DAILY_PROVIDER_SECONDS:
            return 0.0, "daily_provider_seconds_exhausted"
        daily_age = max(0.0, self.clock() - daily_started)
        if daily_age >= MAX_DAILY_PROVIDER_SECONDS:
            return 0.0, "daily_wall_budget_exhausted"
        remaining = min(
            MAX_CALL_SECONDS,
            MAX_PROVIDER_SECONDS - content["provider_seconds"],
            MAX_DAILY_PROVIDER_SECONDS - receipt["provider_seconds"],
            MAX_CONTENT_SECONDS - content_age,
            MAX_DAILY_PROVIDER_SECONDS - daily_age,
        )
        return remaining, "" if remaining > 0 else "provider_budget_exhausted"

    def _save_receipt(self, receipt):
        self.connection.execute(
            "UPDATE article_interpretation_rounds SET receipt_json=?::jsonb WHERE round_key=?",
            (_json(receipt), receipt["round_key"]),
        )

    def _generator(self):
        if self.generator is not None:
            runtime = getattr(self.generator, "runtime", None)
            return (
                self.generator,
                (
                    articles._runtime_route(runtime)
                    if runtime is not None
                    else {"provider": "injected", "model": "injected"}
                ),
            )
        runtime = resolve_ai_function_runtime("chatbot", storage=self.storage)
        if not runtime.configured:
            raise LLMAuthenticationError("Chat credential unavailable")
        return (
            ChatArticleGenerator(
                runtime,
                MAX_OUTPUT_TOKENS,
            ),
            articles._runtime_route(runtime),
        )

    def _translate(self, draft, receipt, slot, daily_started):
        from .rights_site import RightsPending, require, require_markdown

        inputs = [(draft["file_url"], draft["raw_sha256"])]
        try:
            require(self.connection, inputs, ["translate"], language="en")
        except RightsPending:
            slot.update(status="skipped", reason="rights_review")
            return
        current = self._get(draft["interpretation_id"])
        if (
            not current
            or current.get("status") != "ready"
            or not _current(self.connection, current)
        ):
            slot.update(status="skipped", reason="chinese_interpretation_not_current_ready")
            return
        if current.get("manual_edit_revision"):
            slot.update(status="skipped", reason="manual_chinese_edit_requires_claim_refresh")
            return
        draft = current
        state = dict(draft.get("english_translation") or {})
        if state.get("status") == "ready":
            slot.update(status="ready", reason="english_translation_already_ready")
            return
        for old_attempt in state.get("attempts", []):
            if old_attempt.get("status") != "running":
                continue
            reserved = [
                call for call in old_attempt.get("calls", []) if call.get("status") == "reserved"
            ]
            for call in reserved:
                call["status"] = "interrupted"
                call["error"] = "interrupted"
            if reserved:
                old_attempt["status"] = "interrupted"
                state.update(status="failed", error="interrupted")
                self._save_translation(draft, state)
        totals = self._content_totals(draft["content_key"])
        if totals["provider_cleanup"] or state.get("error") == "provider_cleanup":
            state.update(status="failed", error="provider_cleanup")
            self._save_translation(draft, state)
            slot.update(status="failed", reason="provider_cleanup")
            return
        if totals["calls"] >= MAX_CALLS:
            reason = state.get("error") or self._content_calls_exhausted_reason()
            state.update(status="failed", error=reason)
            self._save_translation(draft, state)
            slot.update(status="failed", reason=reason)
            return
        try:
            material = _material(draft)
            messages, context_tokens, feedback = self._build_messages(
                material, draft, state.get("last_validation_error"), totals["calls"]
            )
            generator, route = self._generator()
        except (ValueError, LLMAuthenticationError) as exc:
            reason = "authentication" if isinstance(exc, LLMAuthenticationError) else str(exc)[:120]
            state.update(status="failed", error=reason, prompt_version=PROMPT_VERSION)
            self._save_translation(draft, state)
            slot.update(status="failed", reason=reason)
            return

        route_fields = {
            key: route[key]
            for key in (
                "backend",
                "requested_backend",
                "effective_backend",
                "requested_model",
                "effective_model",
                "reasoning_effort",
                "requested_reasoning_effort",
                "effective_reasoning_effort",
            )
            if key in route
        }
        route_fields.update(
            {"internal_provider_requests": "unknown/unmetered"}
            if route.get("backend") == "codex-cli"
            else {}
        )
        saved_route = state.get("route")
        current_route = {
            key: route.get(key)
            for key in (
                "provider",
                "model",
                "credential_id",
                "base_url",
                "backend",
                "requested_backend",
                "effective_backend",
                "requested_model",
                "effective_model",
                "reasoning_effort",
                "requested_reasoning_effort",
                "effective_reasoning_effort",
            )
            if key in route
        }
        # Legacy receipts predate full route persistence, so they only prove provider/model.
        legacy_route_matches = state.get("provider") == current_route.get("provider") and state.get(
            "model"
        ) == current_route.get("model")
        route_matches = (
            saved_route == current_route if saved_route is not None else legacy_route_matches
        )
        if state.get("attempts") and not route_matches:
            state.update(status="failed", error="english_translation_route_changed")
            self._save_translation(draft, state)
            slot.update(status="failed", reason=state["error"])
            return
        fingerprint = _sha(
            _json(
                {
                    "content_key": draft["content_key"],
                    "input_fingerprint": draft.get("input_fingerprint"),
                    "material": material,
                    "prompt_version": PROMPT_VERSION,
                    "language": "en",
                }
            )
        )
        if state.get("input_fingerprint") and state["input_fingerprint"] != fingerprint:
            state.update(status="failed", error="english_translation_recipe_changed")
            self._save_translation(draft, state)
            slot.update(status="failed", reason=state["error"])
            return
        state.setdefault("attempts", [])
        state.setdefault("started_at", self.now().isoformat())
        state.update(
            status="running",
            prompt_version=PROMPT_VERSION,
            input_fingerprint=fingerprint,
            provider=route["provider"],
            model=route["model"],
            route=current_route,
            source_body_sha256=_sha(str(draft.get("body_markdown_zh") or "")),
            source_manual_edit_revision=str(draft.get("manual_edit_revision") or ""),
            **route_fields,
        )
        attempt = (
            state["attempts"][-1]
            if state["attempts"] and state["attempts"][-1].get("status") == "running"
            else None
        )
        if attempt is None:
            attempt = {
                "attempt_id": str(uuid.uuid4()),
                "status": "running",
                "calls": [],
                "started_at": self.now().isoformat(),
            }
            state["attempts"].append(attempt)

        while self._content_totals(draft["content_key"])["calls"] < MAX_CALLS:
            try:
                require_markdown(
                    self.connection,
                    draft["file_url"],
                    draft["raw_sha256"],
                    ["translate", "send_text"],
                    markdown_sha256=draft["markdown_sha256"],
                    target="codex-cli"
                    if route.get("backend") == "codex-cli"
                    else route["provider"],
                    base_url=None
                    if route.get("backend") == "codex-cli"
                    else route.get("base_url") or "",
                    language="en",
                )
            except RightsPending:
                slot.update(status="skipped", reason="rights_review")
                return
            current = self._get(draft["interpretation_id"])
            if (
                not current
                or current.get("status") != "ready"
                or not _current(self.connection, current)
            ):
                state.update(status="failed", error="source_version_no_longer_current")
                attempt["status"] = "failed"
                self._save_translation(draft, state)
                slot.update(status="skipped", reason="source_version_no_longer_current")
                return
            if self.stop_check():
                state["status"] = "queued"
                self._save_translation(draft, state)
                slot.update(status="queued", reason="stopped")
                return
            timeout, reason = self._call_budget(draft, receipt, daily_started)
            if timeout <= 0:
                state.update(status="failed", error=reason)
                attempt["status"] = "failed"
                self._save_translation(draft, state)
                slot.update(status="failed", reason=reason)
                return

            feedback = _correction_feedback(state.get("last_validation_error"))
            request_messages = messages
            if feedback:
                added_bytes = len(feedback.encode("utf-8")) + 16
                base_bytes = sum(
                    len(message["content"].encode("utf-8")) + 16 for message in messages
                )
                if (
                    sum(len(message["content"]) for message in messages) + len(feedback)
                    <= MAX_INPUT_CHARS
                    and base_bytes + added_bytes + MAX_OUTPUT_TOKENS <= context_tokens
                ):
                    request_messages = [*messages, {"role": "user", "content": feedback}]
                else:
                    state.update(status="failed", error="english_correction_feedback_does_not_fit")
                    attempt["status"] = "failed"
                    self._save_translation(draft, state)
                    slot.update(status="failed", reason=state["error"])
                    return

            deadline = time.monotonic() + timeout
            call = {
                "status": "reserved",
                "outer_attempts": 1,
                "reserved_provider_seconds": timeout,
                "started_at": self.now().isoformat(),
                "correction": bool(feedback),
                **route_fields,
            }
            attempt["calls"].append(call)
            with self.storage.transaction():
                if not self._save_translation(draft, state):
                    slot.update(status="skipped", reason="chinese_body_changed_during_translation")
                    self._save_receipt(receipt)
                    return
                _reserve_english_receipt_attempt(receipt, route_fields, timeout)
                self._save_receipt(receipt)

            call_started = self.clock()
            error = None
            try:
                raw = _call_article_with_deadline(generator, request_messages, deadline)
                elapsed = max(0.0, self.clock() - call_started)
                if elapsed > timeout:
                    raise TimeoutError("english_provider_deadline")
                translated = validate_english_output(raw, material)
                require(self.connection, inputs, ["translate"], language="en")
                body = render_english_body(translated["sections"], draft["claims"])
                if not _current(self.connection, draft):
                    raise ValueError("source_version_no_longer_current")
                state.update(
                    status="ready",
                    title_en=translated["title_en"],
                    body_markdown_en=body,
                    sections_en=translated["sections"],
                    generated_at=self.now().isoformat(),
                    error="",
                )
                state.pop("last_validation_error", None)
                call["status"] = "valid"
                attempt["status"] = "ready"
                slot.update(status="ready", reason="translation_and_evidence_valid")
            except (LLMAuthenticationError, ArticleRequestCleanupError) as exc:
                error = exc
                call["status"] = (
                    "authentication"
                    if isinstance(exc, LLMAuthenticationError)
                    else "cleanup_failed"
                )
                call["error"] = (
                    "authentication"
                    if isinstance(exc, LLMAuthenticationError)
                    else "provider_cleanup"
                )
                state.update(status="failed", error=call["error"])
                attempt["status"] = "failed"
                slot.update(status="failed", reason=call["error"])
            except articles.ArticleStreamInterrupted as exc:
                error = exc
                call["status"] = "interrupted"
                call["error"] = "interrupted"
                state.update(status="failed", error="interrupted")
                attempt["status"] = "interrupted"
                slot.update(status="failed", reason="interrupted")
            except Exception as exc:  # noqa: BLE001
                error = exc
                call["status"] = "failed"
                if isinstance(exc, ValueError) and str(exc) == "source_version_no_longer_current":
                    call["error"] = "source_version_no_longer_current"
                    state.update(status="failed", error=call["error"])
                    attempt["status"] = "failed"
                    slot.update(status="skipped", reason=call["error"])
                    return
                if isinstance(exc, ValueError):
                    call["validation_error"] = str(exc)[:180]
                    state["last_validation_error"] = str(exc)[:180]
                    call["error"] = "validation"
                else:
                    call["error"] = type(exc).__name__
                state.update(status="failed", error=call["error"])
                attempt["status"] = "failed"
                slot.update(status="failed", reason=call["error"])
            finally:
                elapsed = max(0.0, self.clock() - call_started)
                timed_out = isinstance(error, (TimeoutError, LLMTimeoutError))
                cleanup_failed = isinstance(error, ArticleRequestCleanupError)
                charge = (
                    max(timeout, elapsed)
                    if timed_out or cleanup_failed or call["status"] in {"reserved", "interrupted"}
                    else elapsed
                )
                call["elapsed_seconds"] = elapsed
                call["charged_provider_seconds"] = charge
                attempt["provider_seconds"] = float(attempt.get("provider_seconds", 0)) + charge
                receipt["provider_seconds"] += charge - timeout
                with self.storage.transaction():
                    if not self._save_translation(draft, state):
                        slot.update(
                            status="skipped", reason="chinese_body_changed_during_translation"
                        )
                    self._save_receipt(receipt)

            if state.get("status") == "ready":
                return
            if isinstance(
                error,
                (LLMAuthenticationError, ArticleRequestCleanupError, TimeoutError, LLMTimeoutError),
            ):
                return
            if not isinstance(error, ValueError):
                return

        state.update(
            status="failed",
            error=state.get("error") or self._content_calls_exhausted_reason(),
        )
        self._save_translation(draft, state)
        slot.update(status="failed", reason=state["error"])

    def run(self, *, interpretation_ids=(), file_urls=()):
        acquired = self.connection.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(current_schema() || ':article_interpretation',0))"
        ).fetchone()[0]
        if not acquired:
            return {"status": "busy", "receipt_type": "english_translation", "slots": []}
        try:
            now = self.now()
            round_key = (
                "english_translation:"
                + now.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
            )
            saved = self.connection.execute(
                "SELECT receipt_json FROM article_interpretation_rounds WHERE round_key=?",
                (round_key,),
            ).fetchone()
            if saved:
                receipt = dict(saved[0])
                # Older rows under this prefix must still be visibly separate from Chinese runs.
                receipt["receipt_type"] = "english_translation"
                if receipt.get("status") == "provider_cleanup":
                    return receipt
            else:
                receipt = {
                    "round_key": round_key,
                    "receipt_type": "english_translation",
                    "status": "running",
                    "started_at": now.isoformat(),
                    "provider_calls": 0,
                    "outer_attempts": 0,
                    "provider_seconds": 0.0,
                    "elapsed_seconds": 0.0,
                    "slots": [],
                }
                self.connection.execute(
                    "INSERT INTO article_interpretation_rounds(round_key,receipt_json) VALUES (?,?::jsonb)",
                    (round_key, _json(receipt)),
                )

            candidates = []
            for identity in interpretation_ids:
                draft = self._get(identity)
                if draft:
                    candidates.append(draft)
            for file_url in file_urls:
                if not isinstance(file_url, str) or not file_url.strip():
                    continue
                rows = self.connection.execute(
                    "SELECT payload_json FROM article_interpretations WHERE file_url=? AND status='ready' "
                    "ORDER BY created_at DESC",
                    (file_url.strip(),),
                ).fetchall()
                candidates.extend(dict(row[0]) for row in rows)

            unique = []
            seen = set()
            for draft in candidates:
                if draft.get("status") != "ready" or not _current(self.connection, draft):
                    continue
                key = draft.get("content_key") or draft.get("interpretation_id")
                if key not in seen:
                    seen.add(key)
                    unique.append(draft)

            run_started = self.clock()
            daily_started_at = datetime.fromisoformat(receipt["started_at"])
            daily_age = max(0.0, (now - daily_started_at).total_seconds())
            daily_started = run_started - daily_age
            receipt["status"] = "running"
            self._save_receipt(receipt)
            for draft in unique:
                if self.stop_check():
                    receipt["status"] = "stopped"
                    break
                content_key = draft.get("content_key") or draft["interpretation_id"]
                slot = next(
                    (item for item in receipt["slots"] if item.get("content_key") == content_key),
                    None,
                )
                if slot is None:
                    if len(receipt["slots"]) >= MAX_DAILY_ITEMS:
                        continue
                    slot = {
                        "content_key": content_key,
                        "interpretation_id": draft["interpretation_id"],
                        "file_url": draft["file_url"],
                        "status": "queued",
                        "reason": "",
                    }
                    receipt["slots"].append(slot)
                    self._save_receipt(receipt)
                if slot.get("status") in {"ready", "skipped"}:
                    continue
                if (
                    _outer_attempt_count(receipt) >= MAX_DAILY_CALLS
                    or receipt["provider_seconds"] >= MAX_DAILY_PROVIDER_SECONDS
                ):
                    receipt["status"] = "budget_exhausted"
                    break
                self._translate(draft, receipt, slot, daily_started)
                self._save_receipt(receipt)
                if slot.get("reason") in {"authentication", "provider_cleanup", "interrupted"}:
                    receipt["status"] = slot["reason"]
                    break
            else:
                receipt["status"] = "complete"
            receipt["elapsed_seconds"] = max(
                float(receipt.get("elapsed_seconds", 0)), self.clock() - run_started
            )
            self._save_receipt(receipt)
            return receipt
        finally:
            self.connection.execute(
                "SELECT pg_advisory_unlock(hashtextextended(current_schema() || ':article_interpretation',0))"
            )


def read_english_interpretations(database, *, file_url="", interpretation_id="") -> list[dict]:
    connection = PostgresConnection(database, read_only=True)
    try:
        connection.execute("SET statement_timeout = '3000ms'")
        rows = connection.execute(
            "SELECT payload_json FROM article_interpretations WHERE (?='' OR file_url=?) "
            "AND (?='' OR interpretation_id=?) AND status='ready' ORDER BY created_at DESC LIMIT 100",
            (file_url, file_url, interpretation_id, interpretation_id),
        ).fetchall()
        result = []
        for row in rows:
            draft = dict(row[0])
            translation = draft.get("english_translation") or {}
            if translation.get("status") != "ready" or not _current(connection, draft):
                continue
            source_body_sha256 = _sha(str(draft.get("body_markdown_zh") or ""))
            current_edit_revision = str(draft.get("manual_edit_revision") or "")
            translation_edit_revision = str(translation.get("source_manual_edit_revision") or "")
            if current_edit_revision and (
                translation.get("source_body_sha256") != source_body_sha256
                or translation_edit_revision != current_edit_revision
                or translation.get("editorial_revision_sha256")
                != editorial_revision_digest(draft, translation)
            ):
                continue
            if (
                translation.get("source_body_sha256")
                and translation["source_body_sha256"] != source_body_sha256
            ):
                continue
            if (
                "source_manual_edit_revision" in translation
                and translation_edit_revision != current_edit_revision
            ):
                continue
            source = articles._canonical_source(connection, draft["source_key"])
            saved_references = draft.get("references") or {}
            references = {
                key: saved_references[key]
                for key in (
                    "original_url",
                    "original_title",
                    "published_time",
                    "china_article_url",
                    "author",
                    "authors",
                )
                if key in saved_references
            }
            references["source"] = (
                {key: source[key] for key in ("name_zh", "name_en") if key in source}
                if source
                else {}
            )
            result.append(
                {
                    "interpretation_id": draft["interpretation_id"],
                    "title_en": translation["title_en"],
                    "body_markdown_en": translation["body_markdown_en"],
                    "generated_at": translation["generated_at"],
                    "file_url": draft["file_url"],
                    "raw_sha256": draft["raw_sha256"],
                    "markdown_sha256": draft["markdown_sha256"],
                    "china_article_url": draft["china_article_url"],
                    "references": references,
                }
            )
        latest = {}
        for item in result:
            latest.setdefault(item["file_url"], item)
        return list(latest.values())
    finally:
        connection.close()


def read_current_article_identity(database, file_url: str) -> dict | None:
    connection = PostgresConnection(database, read_only=True)
    try:
        connection.execute("SET statement_timeout = '3000ms'")
        row = _load_file(connection, file_url)
        if not row or not articles._visible(row):
            return None
        identity = _identity(row)
        return identity if identity["file_url"] == file_url else None
    finally:
        connection.close()
