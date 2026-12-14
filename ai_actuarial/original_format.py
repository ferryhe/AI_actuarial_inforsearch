"""Describe original bytes and publisher declarations independently of acceptance."""

from __future__ import annotations

import re
from codecs import BOM_UTF8, BOM_UTF16_BE, BOM_UTF16_LE
from io import BytesIO
from pathlib import PurePosixPath
from struct import unpack_from
from urllib.parse import urlsplit
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from lxml.html.defs import tags as HTML_ELEMENTS

PDF_HEADER = b"%PDF-"
ZIP_HEADERS = (b"PK\x03\x04", b"PK\x05\x06")
OLE_HEADER = bytes.fromhex("d0cf11e0a1b11ae1")
HTML_TAG = re.compile(rb"<(?:!doctype\s+html|html\b|head\b|title\b|body\b|main\b|article\b)", re.I)
_HTML_FRAGMENT_START = re.compile(rb"\s*<([a-z][a-z0-9:-]*)(?:\s[^<>]*)?/?>", re.I)
_HTML_DOCTYPE = re.compile(rb"""<!doctype\s+html(?=\s|>)(?:[^>'"]|"[^"]*"|'[^']*')*>""", re.I)
OOXML_MIME_TYPES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.ms-excel.sheet.macroenabled.12": "xlsm",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.template": "xltx",
    "application/vnd.ms-excel.template.macroenabled.12": "xltm",
}
_DECLARED_MIME_TYPES = {
    **OOXML_MIME_TYPES,
    "application/pdf": "pdf",
    "application/x-pdf": "pdf",
    "application/zip": "zip",
    "application/x-zip-compressed": "zip",
    "text/html": "html",
    "application/xhtml+xml": "html",
    "video/mp4": "mp4",
}
_PACKAGE_TYPES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml": (
        "word/document.xml",
        "docx",
    ),
    "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml": (
        "ppt/presentation.xml",
        "pptx",
    ),
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml": (
        "xl/workbook.xml",
        "xlsx",
    ),
    "application/vnd.ms-excel.sheet.macroenabled.main+xml": ("xl/workbook.xml", "xlsm"),
    "application/vnd.openxmlformats-officedocument.spreadsheetml.template.main+xml": (
        "xl/workbook.xml",
        "xltx",
    ),
    "application/vnd.ms-excel.template.macroenabled.main+xml": ("xl/workbook.xml", "xltm"),
}
_CONTENT_TYPES_NS = "{http://schemas.openxmlformats.org/package/2006/content-types}"
_MAX_ZIP_ENTRIES = 2048
_MAX_ZIP_DIRECTORY_BYTES = 512 * 1024
_MAX_CONTENT_TYPES_BYTES = 64 * 1024


def _zip_kind(raw: bytes) -> str:
    # Check the end-of-directory record before ZipFile reads the central directory.
    end = raw.rfind(b"PK\x05\x06", max(0, len(raw) - 65557))
    if end < 0 or len(raw) - end < 22:
        return "unknown"
    disk, directory_disk, disk_entries, entries, size, offset, comment_size = unpack_from(
        "<4H2IH", raw, end + 4
    )
    if (
        disk
        or directory_disk
        or disk_entries != entries
        or entries > _MAX_ZIP_ENTRIES
        or size > _MAX_ZIP_DIRECTORY_BYTES
        or offset + size != end
        or end + 22 + comment_size != len(raw)
    ):
        return "unknown"

    try:
        with ZipFile(BytesIO(raw)) as archive:
            members = archive.namelist()
            if len(members) != entries or len(set(members)) != entries:
                return "unknown"
            if "[Content_Types].xml" not in members:
                if any(name.startswith(("word/", "xl/", "ppt/")) for name in members):
                    return "unknown"
                return (
                    "zip"
                    if all(
                        0 <= member.header_offset <= offset - 4
                        and raw.startswith(ZIP_HEADERS[0], member.header_offset)
                        for member in archive.infolist()
                    )
                    else "unknown"
                )
            manifest = archive.getinfo("[Content_Types].xml")
            if (
                manifest.file_size > _MAX_CONTENT_TYPES_BYTES
                or manifest.compress_size > _MAX_CONTENT_TYPES_BYTES
            ):
                return "unknown"
            with archive.open(manifest) as stream:
                data = stream.read(_MAX_CONTENT_TYPES_BYTES + 1)
            if len(data) > _MAX_CONTENT_TYPES_BYTES or re.search(rb"<!DOCTYPE", data, re.I):
                return "unknown"
            types = ElementTree.fromstring(data)
            if types.tag != _CONTENT_TYPES_NS + "Types":
                return "unknown"
            matches = []
            for part in types.findall(_CONTENT_TYPES_NS + "Override"):
                content_type = part.get("ContentType", "").lower()
                if content_type in _PACKAGE_TYPES:
                    member, kind = _PACKAGE_TYPES[content_type]
                    if part.get("PartName") == "/" + member and member in members:
                        matches.append((member, kind))
            if len(matches) != 1:
                return "unknown"
            member, kind = matches[0]
            archive.open(member).close()  # Check the member header without reading its payload.
            return kind
    except (
        BadZipFile,
        ElementTree.ParseError,
        EOFError,
        LookupError,
        OSError,
        RuntimeError,
        ValueError,
        ZlibError,
    ):
        return "unknown"


def _after_html_comments(body: bytes) -> bytes:
    body = body.lstrip()
    while body.startswith(b"<!--"):
        _, closed, body = body.partition(b"-->")
        if not closed:
            return b""
        body = body.lstrip()
    return body


def _observed_type(raw: bytes | None) -> str:
    if raw is None:
        return "unavailable"
    if raw.startswith(PDF_HEADER):
        return "pdf"
    if raw.startswith(ZIP_HEADERS):
        return _zip_kind(raw)
    if raw.startswith(OLE_HEADER):
        return "office_ole"
    if raw[4:8] == b"ftyp":
        size = int.from_bytes(raw[:4], "big")
        brands = [raw[8:12]] + [raw[i : i + 4] for i in range(16, min(size, 128), 4)]
        if 16 <= size <= len(raw) and any(
            brand in {b"isom", b"iso2", b"mp41", b"mp42", b"avc1", b"M4V "} for brand in brands
        ):
            return "mp4"
        return "unknown"
    head = raw[:8192]
    utf16 = head.startswith((BOM_UTF16_LE, BOM_UTF16_BE))
    text_head = head.decode("utf-16", errors="replace").encode("utf-8") if utf16 else head
    body = _after_html_comments(text_head.removeprefix(BOM_UTF8))
    if body.startswith(b"<?xml"):
        _, _, body = body.partition(b"?>")
        body = _after_html_comments(body)
        if doctype := _HTML_DOCTYPE.match(body):
            body = _after_html_comments(body[doctype.end() :])
        root = _HTML_FRAGMENT_START.match(body)
        return "html" if root and root[1].lower() == b"html" else "unknown"
    fragment = _HTML_FRAGMENT_START.match(body)
    if fragment and fragment[1].decode("ascii").lower() in HTML_ELEMENTS:
        return "html"
    if utf16:
        return "html" if _HTML_DOCTYPE.match(body) else "unknown"
    start = len(head) - len(body)
    marker = head.find(PDF_HEADER, start, 1024)
    if marker >= 0 and not HTML_TAG.search(head, start, marker):
        return "pdf"
    if HTML_TAG.search(body):
        return "html"
    return "unknown"


def inspect_original(raw: bytes | None, content_type: str = "", url: str = "") -> dict[str, str]:
    mime = content_type.partition(";")[0].strip().lower()
    declared_type = _DECLARED_MIME_TYPES.get(mime)
    observed = _observed_type(raw)
    extension = PurePosixPath(urlsplit(url).path).suffix.lower()
    declared = {
        declared_type,
        {"htm": "html", "html": "html"}.get(extension[1:], extension[1:]),
    }.intersection(_DECLARED_MIME_TYPES.values())
    # ZIP is a correct container declaration for OOXML and octet-stream is unspecified.
    if observed in OOXML_MIME_TYPES.values():
        declared.discard("zip")
    conflict = ""
    if observed != "unavailable" and declared - {observed}:
        conflict = (
            "declared_pdf_mismatch" if "pdf" in declared - {observed} else "declared_type_mismatch"
        )
    return {
        "declared_content_type": content_type,
        "declared_extension": extension,
        "observed_type": observed,
        "conflict_reason": conflict,
    }
