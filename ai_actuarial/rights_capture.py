"""Inspect approved original bytes, including material outside the extraction window."""

import hashlib
import json
import re
from datetime import UTC, datetime
from io import BytesIO
from uuid import uuid4

from lxml import etree, html
from pypdf import PdfReader

from . import rights
from .collection_site_skills import RIGHTS_CHECKLISTS

PDF_METHOD = "original-pdf-pages-and-images/1"

_NOTICE = re.compile(
    r"©|copyright|licen[cs]e|rights reserved|terms (?:of|and)|creative commons|creativecommons\.org"
    r"|attribution|without (?:written |prior )?(?:consent|permission)|(?:may|must|do) not"
    r"|confidential|restricted|not for |prohibited|permission|reproduction|redistribut"
    r"|\bcc by\b|著作权|版权|许可|禁止|不得|严禁|保密|未经|转载|署名|限制使用|tous droits|droit d.auteur",
    re.I,
)
_BAN = re.compile(
    r"confidential|(?:do|may|must) not (?:copy|quote|distribute|share|reproduce|redistribute|access|download|save|store)"
    r"|not for (?:public|redistribution)|禁止转载|不得引用|保密|禁止下载|禁止保存",
    re.I,
)


def digest(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def inspect_bytes(entry, raw, parent_facts):
    now = datetime.now(UTC).isoformat()
    sha = hashlib.sha256(raw).hexdigest()
    locations = {}
    notices = []
    bans = []
    prohibited = set()
    licenses = set()
    expected = RIGHTS_CHECKLISTS.get(
        (entry["source_id"], entry["skill_version"], entry["component"]), ("checklist",)
    )

    def record(name, text):
        text = " ".join(text.split())
        locations[name] = "complete" if text and "\ufffd" not in text else "scan_unreadable"
        if _NOTICE.search(text):
            notices.append(name)
        if _BAN.search(text):
            bans.append(name)
            if re.search("confidential|保密", text, re.I):
                prohibited.update(rights.ACTIONS)
            if re.search("not access", text, re.I):
                prohibited.update(["read_page", "fetch_file"])
            if re.search("not download|禁止下载", text, re.I):
                prohibited.add("fetch_file")
            if re.search("not (?:save|store|copy)|禁止保存", text, re.I):
                prohibited.add("save")
            if re.search("not quote|不得引用", text, re.I):
                prohibited.add("quote")
            if re.search(
                "distribut|not (?:copy|share|reproduce)|not for public|禁止转载", text, re.I
            ):
                prohibited.update(
                    [
                        "send_text",
                        "send_file",
                        "send_vector",
                        "preview",
                        "download",
                        "publish_summary",
                        "publish_analysis",
                        "publish_translation",
                    ]
                )
        if re.search(r"creative commons|creativecommons\.org|\bcc by\b", text, re.I):
            licenses.add("cc")
        if re.search("all rights reserved|保留所有权利", text, re.I):
            licenses.add("reserved")

    is_pdf = raw.lstrip().startswith(b"%PDF")
    if is_pdf:
        locations["document"] = "truncated"
        try:
            reader = PdfReader(BytesIO(raw), strict=True)
            if reader.is_encrypted and not reader.decrypt(""):
                locations["document"] = "encrypted"
            elif len(reader.pages):
                if b"%%EOF" in raw[-1024:]:
                    locations["document"] = "complete"
                expected_count = entry.get("expected_pages", len(reader.pages))
                if expected_count != len(reader.pages):
                    locations["document"] = "page_count_mismatch"
                for number in range(1, expected_count + 1):
                    locations[f"page:{number}"] = "missing"
                for number, page in enumerate(reader.pages, 1):
                    key = f"page:{number}"
                    try:
                        record(key, page.extract_text())
                        # A searchable heading does not establish the contents of a scanned body.
                        if page.images:
                            locations[key] = "scan_unreadable"
                    except Exception:
                        locations[key] = "ocr_failed"
        except Exception:
            locations["document"] = "unreadable"
    elif raw.lstrip().startswith(b"<"):
        locations["document"] = "unreadable"
        try:
            source = raw.decode("utf-8-sig")
            tree = html.fromstring(source)
            for element in tree.xpath("//script|//style"):
                element.drop_tree()
            record("body", tree.text_content())
            footers = tree.xpath("//footer|//*[@role='contentinfo']")
            if footers:
                locations["footer"] = "complete"
                for i, node in enumerate(footers, 1):
                    record(f"footer:{i}", node.text_content())
            extra = tree.xpath("//a/@href|//link[@rel='license']/@href|//meta/@content|//img/@alt")
            if extra:
                record("fields", " ".join(extra))
            if "article" in expected:
                for article in tree.xpath("//*[@id='article-tab']"):
                    record("article", article.text_content())
                    addresses = article.xpath(
                        ".//a[contains(@href,'creativecommons.org/licenses/')]/@href"
                    )
                    if addresses:
                        record("license-link", " ".join(addresses))
            locations["document"] = (
                "complete" if re.search(r"</html\s*>", source, re.I) else "truncated"
            )
            if re.search(
                r"access denied|just a moment\.\.\.|captcha challenge|request blocked",
                tree.text_content(),
                re.I,
            ):
                locations["document"] = "access_blocked"
        except (UnicodeError, ValueError, etree.ParserError):
            locations["document"] = "unreadable"
    else:
        locations["document"] = "unsupported"
    for ref in entry["terms"]:
        parent = parent_facts.get(ref)
        key = f"terms:{ref}"
        locations[key] = "missing"
        if parent:
            finding = parent["evidence"]["finding"]
            locations[key] = "complete" if finding in {"not_found", "found"} else finding
            if finding == "found":
                notices.append(key)
            if parent["scope"].get("bans"):
                bans.append(key)
                prohibited.update(parent["scope"]["prohibited_actions"])
    for key in expected:
        locations.setdefault(key, "missing")
    required = list(locations)
    scope = {
        "required": required,
        "locations": locations,
        "bans": bans,
        "checked_at": now,
        "prohibited_actions": sorted(prohibited),
        "checklist": list(expected),
        "expected_pages": entry.get("expected_pages"),
        "terms": {
            key: value["evidence"]["evidence_version"] for key, value in parent_facts.items()
        },
        "url": entry["url"],
        "final_url": entry.get("final_url", entry["url"]),
        "native_id": entry["native_id"],
        "method": PDF_METHOD if is_pdf else "original-html-or-all-pdf-pages",
        "access_ref": entry["access_ref"],
        "recheck_on": "source, terms, scope, incomplete check or effective restriction changes",
    }
    scope["scope_ref"] = digest(scope)
    finding = "found" if notices else "not_found"
    if len(licenses) > 1:
        finding = "conflict"
    if any(locations[key] != "complete" for key in required):
        finding = "unchecked"
    evidence = {
        key: entry[key] for key in ("source_id", "component", "source_language", "skill_version")
    }
    evidence.update(
        source_version=sha,
        observation_id=uuid4().hex,
        evidence_version=uuid4().hex,
        finding=finding,
        checked_at=now,
        recorded_at=now,
        scope_ref=scope["scope_ref"],
    )
    if notices:
        evidence["locators"] = notices
    document = {"contract_version": "1.0.0", "evidence": evidence}
    rights.validate(document)
    return {"url": entry["url"], "sha256": sha, "scope": scope, **document}
