from __future__ import annotations

from datetime import datetime
from pathlib import Path

from tender_bot.deep.storage import DocumentStore, safe_filename


class FakeResponse:
    def __init__(self, content: bytes, content_type: str = "application/octet-stream"):
        self.content = content
        self.headers = {"Content-Type": content_type}


class FakeClient:
    def __init__(self, responses: dict[str, FakeResponse]):
        self.responses = responses
        self.calls: list[str] = []

    def get(self, url: str) -> FakeResponse:
        self.calls.append(url)
        return self.responses[url]


def test_safe_filename_strips_paths() -> None:
    assert safe_filename("../../etc/passwd") == "passwd"
    assert safe_filename("..\\..\\secret.doc") == "secret.doc"
    assert safe_filename("Песок строительный.doc") == "Песок строительный.doc"
    assert safe_filename("") == "document"


def test_store_downloads_and_reuses_cache(tmp_path: Path) -> None:
    url = "https://example.test/file/1"
    client = FakeClient({url: FakeResponse(b"hello", "text/plain")})
    store = DocumentStore(tmp_path / "deep", ttl_days=7)
    documents = [{"name": "Песок.doc", "url": url}]

    first = store.store_documents(client, "goszakupki", "auc1", documents)
    assert len(first) == 1
    assert first[0].error == ""
    assert Path(first[0].path).exists()
    assert Path(first[0].path).read_bytes() == b"hello"
    assert client.calls == [url]

    second = store.store_documents(client, "goszakupki", "auc1", documents)
    assert len(second) == 1
    assert second[0].note == "из кэша"
    assert client.calls == [url]

    third = store.store_documents(client, "goszakupki", "auc1", documents, force=True)
    assert third[0].error == ""
    assert client.calls == [url, url]

    manifest = store.load_manifest(store.tender_dir("goszakupki", "auc1"))
    assert manifest["documents"][0]["size"] == 5


def test_store_adds_extension_from_magic(tmp_path: Path) -> None:
    url = "https://example.test/file/2"
    client = FakeClient({url: FakeResponse(b"%PDF-1.5 test", "application/pdf")})
    store = DocumentStore(tmp_path / "deep")
    result = store.store_documents(
        client,
        "goszakupki",
        "auc2",
        [{"name": "document", "url": url}],
    )
    assert result[0].path.endswith(".pdf")


def test_store_reports_json_instead_of_file(tmp_path: Path) -> None:
    url = "https://example.test/file/3"
    client = FakeClient({url: FakeResponse(b'{"error": "login"}', "application/json")})
    store = DocumentStore(tmp_path / "deep")
    result = store.store_documents(
        client,
        "goszakupki",
        "auc3",
        [{"name": "file.doc", "url": url}],
    )
    assert "JSON" in result[0].error


def test_store_cleanup_removes_old_folders(tmp_path: Path) -> None:
    import json

    store = DocumentStore(tmp_path / "deep", ttl_days=7)
    old = store.tender_dir("goszakupki", "old")
    (old / "manifest.json").write_text(
        json.dumps({"documents": [], "updated_at": "2020-01-01T00:00:00"}),
        encoding="utf-8",
    )
    new = store.tender_dir("goszakupki", "new")
    store.save_manifest(new, {"documents": []})

    removed = store.cleanup(now=datetime(2026, 11, 19, 12, 0, 0))
    assert removed == 1
    assert not old.exists()
    assert new.exists()
