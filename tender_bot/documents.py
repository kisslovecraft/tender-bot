from __future__ import annotations

from urllib.parse import parse_qsl, urlparse

DOWNLOAD_PARAM = "download"


def _query_pairs(url: str) -> list[tuple[str, str]]:
    return parse_qsl(urlparse(url).query, keep_blank_values=True)


def is_detail_file_url(url: str) -> bool:
    """Return True for goszakupki.by get-file links opened from a tender card."""
    if not url:
        return False
    parsed = urlparse(url)
    if "get-file" not in parsed.path:
        return False
    return any(key == "c" and value.lower() == "detail" for key, value in _query_pairs(url))


def download_url(info_url: str) -> str:
    """Build the direct-download URL used by the goszakupki.by card JavaScript.

    The site serves JSON metadata for a document info link and the file itself
    only after ``download=1`` is appended. Other get-file links are returned
    untouched.
    """
    if not info_url:
        return ""
    base, fragment_separator, fragment = info_url.partition("#")
    if not is_detail_file_url(base):
        return info_url
    pairs = _query_pairs(base)
    if any(key == DOWNLOAD_PARAM for key, _ in pairs):
        return info_url
    separator = "&" if urlparse(base).query else "?"
    result = f"{base}{separator}{DOWNLOAD_PARAM}=1"
    if fragment_separator:
        result += f"#{fragment}"
    return result


def normalize_document(document: dict) -> dict[str, str]:
    """Return a document dict with name, info_url and a direct download url."""
    if not isinstance(document, dict):
        return {}
    result = dict(document)
    name = str(document.get("name") or "")
    info_url = str(document.get("info_url") or document.get("url") or "")
    result["name"] = name
    result["info_url"] = info_url
    result["url"] = download_url(info_url)
    return result


def normalize_documents(documents: list[dict] | None) -> list[dict[str, str]]:
    """Normalize stored and freshly parsed document records."""
    return [
        normalized
        for document in documents or []
        if (normalized := normalize_document(document))
    ]
