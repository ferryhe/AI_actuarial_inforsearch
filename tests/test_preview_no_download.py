from __future__ import annotations

import hashlib
from base64 import b64decode
from io import BytesIO
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from pypdf import PdfWriter

from ai_actuarial.api.app import create_app
from ai_actuarial.storage import Storage
from tests.postgres_helpers import postgres_url_for_path


def _sample_pdf() -> bytes:
    output = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.write(output)
    return output.getvalue()


PDF_BYTES = _sample_pdf()
PNG_BYTES = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4//8/AAX+Av4N70a4AAAAAElFTkSuQmCC"
)
HTML_BYTES = b"<!doctype html><title>Publisher error</title><p>Expected %PDF-1.4</p>"


def _build_client(tmp_path: Path, monkeypatch) -> tuple[TestClient, dict[str, str]]:
    files_dir = tmp_path / "files"
    files_dir.mkdir()
    db_path = tmp_path / "index.db"
    config_path = tmp_path / "sites.yaml"
    categories_path = tmp_path / "categories.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "paths": {
                    "db": str(db_path),
                    "download_dir": str(files_dir),
                    "updates_dir": str(tmp_path / "updates"),
                    "last_run_new": str(tmp_path / "last_run_new.json"),
                },
                "defaults": {
                    "user_agent": "test-agent/1.0",
                    "max_pages": 10,
                    "max_depth": 1,
                    "file_exts": [".pdf", ".docx"],
                },
                "system": {"file_deletion_enabled": True},
                "sites": [],
                "scheduled_tasks": [],
            }
        ),
        encoding="utf-8",
    )
    categories_path.write_text("categories: {}\n", encoding="utf-8")

    pdf_path = files_dir / "preview.pdf"
    pdf_path.write_bytes(PDF_BYTES)
    file_url = "https://example.test/preview.pdf"
    guest_credential = "guest-preview-credential"
    read_only_credential = "read-only-preview-credential"
    admin_credential = "admin-preview-credential"
    storage = Storage(postgres_url_for_path(str(db_path)))
    try:
        storage.insert_file(
            url=file_url,
            sha256=hashlib.sha256(PDF_BYTES).hexdigest(),
            title="Preview document",
            source_site="example.test",
            source_page_url="https://example.test",
            original_filename=pdf_path.name,
            local_path=str(pdf_path),
            bytes=len(PDF_BYTES),
            content_type="application/pdf",
        )
        png_path = files_dir / "preview.png"
        png_path.write_bytes(PNG_BYTES)
        storage.insert_file(
            url="https://example.test/preview.png",
            sha256=hashlib.sha256(PNG_BYTES).hexdigest(),
            title="Preview image",
            source_site="example.test",
            source_page_url="https://example.test",
            original_filename=png_path.name,
            local_path=str(png_path),
            bytes=len(PNG_BYTES),
            content_type="image/png",
        )
        for subject, credential, group_name in (
            ("guest-preview", guest_credential, "guest"),
            ("read-only-preview", read_only_credential, "registered"),
            ("admin-preview", admin_credential, "admin"),
        ):
            storage.upsert_auth_token_by_hash(
                subject=subject,
                group_name=group_name,
                token_hash=hashlib.sha256(credential.encode("utf-8")).hexdigest(),
                is_active=True,
            )
    finally:
        storage.close()

    monkeypatch.setenv("CONFIG_PATH", str(config_path))
    monkeypatch.setenv("CATEGORIES_CONFIG_PATH", str(categories_path))
    monkeypatch.setenv("FASTAPI_SESSION_SECRET", "preview-test-session-secret")
    monkeypatch.delenv("REQUIRE_AUTH", raising=False)
    return TestClient(create_app()), {
        "file_url": file_url,
        "image_url": "https://example.test/preview.png",
        "guest_credential": guest_credential,
        "read_only_credential": read_only_credential,
        "admin_credential": admin_credential,
        "db_path": str(db_path),
    }


def _headers(credential: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {credential}"}


def test_raw_and_text_preview_require_their_own_permissions(tmp_path: Path, monkeypatch) -> None:
    client, seed = _build_client(tmp_path, monkeypatch)
    for headers, status in (({}, 401), (_headers(seed["guest_credential"]), 403)):
        for method, path, extra in (
            ("GET", "/api/rag/files/preview/raw", {}),
            ("HEAD", "/api/rag/files/preview/raw", {}),
            ("GET", "/api/rag/files/preview/raw", {"Range": "bytes=0-4"}),
            ("GET", "/api/rag/files/preview", {}),
            ("GET", "/api/download", {}),
            ("GET", "/api/files/document/markdown", {}),
            ("GET", "/api/files/document/chunk-sets", {}),
        ):
            response = client.request(
                method, path, params={"file_url": seed["file_url"]}, headers={**headers, **extra}
            )
            assert response.status_code == status
            assert response.headers["cache-control"] == "private, no-store"


def test_registered_user_can_preview_and_download(tmp_path: Path, monkeypatch) -> None:
    client, seed = _build_client(tmp_path, monkeypatch)
    headers = _headers(seed["read_only_credential"])
    preview = client.get(
        "/api/rag/files/preview/raw", params={"file_url": seed["file_url"]}, headers=headers
    )
    download = client.get("/api/download", params={"url": seed["file_url"]}, headers=headers)
    assert preview.content == download.content == PDF_BYTES
    assert preview.headers["content-disposition"].startswith("inline;")
    assert preview.headers["x-content-type-options"] == "nosniff"
    assert (
        preview.headers["cache-control"] == download.headers["cache-control"] == "private, no-store"
    )


def test_file_detail_reports_original_availability_without_disclosing_path(
    tmp_path: Path, monkeypatch
) -> None:
    client, seed = _build_client(tmp_path, monkeypatch)
    file_url = seed["file_url"]
    for headers in ({}, _headers(seed["guest_credential"])):
        response = client.get("/api/files/detail", params={"url": file_url}, headers=headers)
        assert response.status_code == 200
        assert response.json()["file"]["has_local_original"] is True
        assert "local_path" not in response.json()["file"]
        assert "sha256" not in response.json()["file"]

    (tmp_path / "files" / "preview.pdf").unlink()
    response = client.get("/api/files/detail", params={"url": file_url})
    assert response.status_code == 200
    assert response.json()["file"]["has_local_original"] is False
    assert "local_path" not in response.json()["file"]
    assert (
        client.get(
            "/api/rag/files/preview/raw",
            params={"file_url": file_url},
            headers=_headers(seed["read_only_credential"]),
        ).status_code
        == 404
    )


def test_registered_can_preview_inline_png(tmp_path: Path, monkeypatch) -> None:
    client, seed = _build_client(tmp_path, monkeypatch)

    response = client.get(
        "/api/rag/files/preview/raw",
        params={"file_url": seed["image_url"]},
        headers=_headers(seed["read_only_credential"]),
    )

    assert response.status_code == 200
    assert response.content == PNG_BYTES
    assert response.headers["content-type"].startswith("image/png")
    assert response.headers["content-disposition"].startswith("inline;")


@pytest.mark.parametrize(
    ("filename", "declared_type", "is_pdf"),
    [
        ("asset", "application/pdf", True),
        ("asset", "application/octet-stream", True),
        ("download.ashx", "application/pdf", True),
        ("download.ASHX", "application/octet-stream", True),
        ("dispatch.do", "application/pdf", True),
        ("asset.php", "application/octet-stream", True),
        ("document.aspx", "application/octet-stream", True),
        ("publisher.bin", "application/octet-stream", True),
        ("preview.PDF", "application/octet-stream", True),
        ("legacy.png", "application/octet-stream", True),
        ("asset", "application/pdf", False),
        ("download.ashx", "application/pdf", False),
        ("download.ashx", "application/octet-stream", False),
        ("dispatch.do", "application/pdf", False),
    ],
)
def test_inline_pdf_preview_checks_bytes_and_preserves_original(
    tmp_path: Path, monkeypatch, filename: str, declared_type: str, is_pdf: bool
) -> None:
    client, seed = _build_client(tmp_path, monkeypatch)
    url = f"https://example.test/research/{filename}?id=7"
    path = tmp_path / "files" / filename
    raw = PDF_BYTES if is_pdf else HTML_BYTES
    path.write_bytes(raw)
    storage = Storage(postgres_url_for_path(seed["db_path"]))
    try:
        storage.insert_file(
            url=url,
            sha256=hashlib.sha256(raw).hexdigest(),
            title="Publisher download",
            source_site="example.test",
            source_page_url="https://example.test",
            original_filename=filename,
            local_path=str(path),
            bytes=len(raw),
            content_type=declared_type,
        )
    finally:
        storage.close()

    user = _headers(seed["read_only_credential"])
    metadata = client.get("/api/rag/files/preview", params={"file_url": url}, headers=user)
    assert metadata.status_code == 200
    assert metadata.json()["file_info"]["original_filename"] == filename
    assert metadata.json()["file_info"]["local_path"] == str(path)
    assert metadata.json()["file_info"]["content_type"] == (
        "application/pdf" if is_pdf else declared_type
    )
    original = client.get("/api/rag/files/preview/raw", params={"file_url": url}, headers=user)
    assert original.status_code == (200 if is_pdf else 415)
    assert client.get("/api/download", params={"url": url}, headers=user).status_code == 200
    if is_pdf:
        assert original.content == raw
        assert original.headers["content-type"].startswith("application/pdf")
        inline_name = filename if Path(filename).suffix.casefold() == ".pdf" else f"{filename}.pdf"
        assert original.headers["content-disposition"] == f'inline; filename="{inline_name}"'
        ranged = client.get(
            "/api/rag/files/preview/raw",
            params={"file_url": url},
            headers={**user, "Range": "bytes=0-4"},
        )
        assert (ranged.status_code, ranged.content) == (206, b"%PDF-")
    download = client.get(
        "/api/download", params={"url": url}, headers=_headers(seed["admin_credential"])
    )
    assert (download.status_code, download.content) == (200, raw)
    assert download.headers["content-disposition"] == f'attachment; filename="{filename}"'
    assert path.read_bytes() == raw
    storage = Storage(postgres_url_for_path(seed["db_path"]))
    try:
        original_record = storage.get_file_by_url(url)
        assert original_record["content_type"] == declared_type
        assert original_record["original_filename"] == filename
        assert original_record["sha256"] == hashlib.sha256(raw).hexdigest()
    finally:
        storage.close()


@pytest.mark.parametrize(
    ("filename", "raw"),
    [
        ("preview.svg", b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>'),
        ("preview.png", HTML_BYTES),
        ("preview.pdf", PNG_BYTES),
        ("preview.do", PNG_BYTES),
    ],
)
def test_raw_preview_rejects_unknown_and_mismatched_file_types(
    tmp_path: Path, monkeypatch, filename: str, raw: bytes
) -> None:
    client, seed = _build_client(tmp_path, monkeypatch)
    path = tmp_path / "files" / filename
    path.write_bytes(raw)
    storage = Storage(postgres_url_for_path(seed["db_path"]))
    try:
        storage._conn.execute(
            "UPDATE files SET original_filename = ?, local_path = ?, sha256 = ?, bytes = ? WHERE url = ?",
            (filename, str(path), hashlib.sha256(raw).hexdigest(), len(raw), seed["file_url"]),
        )
        storage._conn.commit()
    finally:
        storage.close()

    response = client.get(
        "/api/rag/files/preview/raw",
        params={"file_url": seed["file_url"]},
        headers=_headers(seed["read_only_credential"]),
    )
    assert response.status_code == 415


def test_raw_preview_rejects_deleted_file(tmp_path: Path, monkeypatch) -> None:
    client, seed = _build_client(tmp_path, monkeypatch)
    storage = Storage(postgres_url_for_path(seed["db_path"]))
    try:
        storage._conn.execute(
            "UPDATE files SET deleted_at = ? WHERE url = ?",
            ("2026-09-29T00:00:00Z", seed["file_url"]),
        )
        storage._conn.commit()
    finally:
        storage.close()

    response = client.get(
        "/api/rag/files/preview/raw",
        params={"file_url": seed["file_url"]},
        headers=_headers(seed["read_only_credential"]),
    )

    assert response.status_code == 404
    assert str(tmp_path) not in response.text
    detail = client.get("/api/files/detail", params={"url": seed["file_url"]})
    assert detail.status_code == 404
    assert str(tmp_path) not in detail.text
    for endpoint in ("/api/rag/files/preview", "/api/files/" + seed["file_url"] + "/chunk-sets"):
        result = client.get(
            endpoint,
            params={"file_url": seed["file_url"]},
            headers=_headers(seed["read_only_credential"]),
        )
        assert result.status_code == 404
        assert str(tmp_path) not in result.text


def test_raw_preview_rejects_path_outside_managed_data_root(tmp_path: Path, monkeypatch) -> None:
    client, seed = _build_client(tmp_path, monkeypatch)
    outside_path = tmp_path.parent / f"{tmp_path.name}-outside.pdf"
    outside_path.write_bytes(PDF_BYTES)
    storage = Storage(postgres_url_for_path(seed["db_path"]))
    try:
        storage._conn.execute(
            "UPDATE files SET local_path = ?, content_type = ? WHERE url = ?",
            (str(outside_path), "application/octet-stream", seed["file_url"]),
        )
        storage._conn.commit()
        storage.update_file_markdown(seed["file_url"], "Catalog Markdown.")
    finally:
        storage.close()

    response = client.get(
        "/api/rag/files/preview/raw",
        params={"file_url": seed["file_url"]},
        headers=_headers(seed["read_only_credential"]),
    )

    assert response.status_code == 403
    assert str(outside_path) not in response.json()["error"]
    metadata = client.get(
        "/api/rag/files/preview",
        params={"file_url": seed["file_url"]},
        headers=_headers(seed["read_only_credential"]),
    )
    assert metadata.status_code == 200
    preview = metadata.json()
    assert preview["file_info"]["content_type"] == "application/octet-stream"
    assert "local_path" not in preview["file_info"]
    assert preview["markdown"]["content"] == "Catalog Markdown."
    assert preview["chunk_sets"] == preview["chunks"] == []
    detail = client.get("/api/files/detail", params={"url": seed["file_url"]})
    assert detail.status_code == 200
    assert detail.json()["file"]["has_local_original"] is False
    assert "local_path" not in detail.json()["file"]


def test_raw_preview_supports_head_and_ranges_and_rejects_invalid_range(
    tmp_path: Path, monkeypatch
) -> None:
    client, seed = _build_client(tmp_path, monkeypatch)
    headers = _headers(seed["read_only_credential"])

    head = client.head(
        "/api/rag/files/preview/raw", params={"file_url": seed["file_url"]}, headers=headers
    )
    ranged = client.get(
        "/api/rag/files/preview/raw",
        params={"file_url": seed["file_url"]},
        headers={**headers, "Range": "bytes=0-4"},
    )
    invalid_range = client.get(
        "/api/rag/files/preview/raw",
        params={"file_url": seed["file_url"]},
        headers={**headers, "Range": "bytes=999-1000"},
    )

    assert head.status_code == 200
    assert head.content == b""
    assert int(head.headers["content-length"]) == len(PDF_BYTES)
    assert ranged.status_code == 206
    assert ranged.content == PDF_BYTES[:5]
    assert ranged.headers["content-range"] == f"bytes 0-4/{len(PDF_BYTES)}"
    assert invalid_range.status_code == 416
    assert invalid_range.headers["content-range"] == f"bytes */{len(PDF_BYTES)}"


def test_admin_can_preview_and_download(tmp_path: Path, monkeypatch) -> None:
    client, seed = _build_client(tmp_path, monkeypatch)
    headers = _headers(seed["admin_credential"])

    preview = client.get(
        "/api/rag/files/preview/raw", params={"file_url": seed["file_url"]}, headers=headers
    )
    download = client.get("/api/download", params={"url": seed["file_url"]}, headers=headers)

    assert preview.status_code == 200
    assert preview.headers["content-disposition"].startswith("inline;")
    assert download.status_code == 200
    assert download.content == PDF_BYTES
    assert download.headers["content-disposition"].startswith("attachment;")


def test_file_preview_uses_raw_preview_url_instead_of_download_url() -> None:
    source = (Path(__file__).parents[1] / "client" / "src" / "pages" / "FilePreview.tsx").read_text(
        encoding="utf-8"
    )
    pdf_viewer = source.split("function PdfViewer", 1)[1].split("const PDFJS_SCRIPT_URL", 1)[0]
    image_viewer = source.split("function ImageViewer", 1)[1].split("function OriginalPane", 1)[0]

    assert "/api/rag/files/preview/raw?file_url=" in pdf_viewer
    assert '"X-Auth-Token": authToken' in pdf_viewer
    assert "apiGetBlob(`/api/rag/files/preview/raw?file_url=" in image_viewer
    assert "/api/download" not in pdf_viewer
    assert "/api/download" not in image_viewer
