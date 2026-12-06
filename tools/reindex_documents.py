"""Re-read documents of stored deep analyses without re-running the LLM.

Old analyses were produced with a 24 000-character extraction limit, so many
attachments were marked "пропущен: исчерпан общий лимит текста". The files are
still in ``data/deep/<source>_<id>/``; this tool extracts them again with the
current limits, fills the document index (purpose + status) and regenerates the
HTML report. Finance/legal verdicts are not recalculated.

Run from the repository root:

    .venv\\Scripts\\python.exe -m tools.reindex_documents
    .venv\\Scripts\\python.exe -m tools.reindex_documents --id auc0003882148
    .venv\\Scripts\\python.exe -m tools.reindex_documents --all --dry-run
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

from tender_bot.config import Config
from tender_bot.db import Database
from tender_bot.deep.extract import (
    ExtractedDocument,
    build_document_index,
    document_purpose,
    extract_all,
)
from tender_bot.deep.ocr import OCRSettings
from tender_bot.deep.report import build_deep_report

log = logging.getLogger("reindex_documents")


def _ocr_settings(config: Config) -> OCRSettings:
    return OCRSettings(
        enabled=bool(getattr(config, "deep_ocr", True)),
        engine=str(getattr(config, "deep_ocr_engine", "auto")),
        max_pages=int(getattr(config, "deep_ocr_max_pages", 12)),
        dpi=int(getattr(config, "deep_ocr_dpi", 300)),
        languages=tuple(getattr(config, "deep_ocr_languages", ("ru", "en-US"))),
        psm=int(getattr(config, "deep_ocr_psm", 3)),
        tesseract_exe=str(getattr(config, "deep_tesseract_exe", "")),
        tessdata_dir=getattr(config, "deep_tessdata_dir", None),
    )


def _needs_reindex(data: dict) -> bool:
    extraction = data.get("extraction")
    if not isinstance(extraction, list):
        return True
    for item in extraction:
        if not isinstance(item, dict):
            continue
        if int(item.get("chars") or 0) == 0:
            return True
        note = str(item.get("note") or "").lower()
        if "лимит" in note or "пропущен" in note:
            return True
    return False


def _missing_entry(document: dict) -> ExtractedDocument:
    name = str(document.get("name") or "document")
    return ExtractedDocument(
        name=name,
        path=str(document.get("path") or ""),
        kind=name.rsplit(".", 1)[-1].lower() if "." in name else "",
        note="файл удалён из кэша",
        status="not_cached",
        purpose=document_purpose(name, "", "файл удалён из кэша"),
    )


def _from_old(old: dict, document: dict) -> ExtractedDocument:
    """Keep text already extracted before the cache file was deleted."""
    note = str(old.get("note") or "")
    if "удалён" not in note.lower():
        note = (note + "; файл удалён из кэша, текст сохранён").strip("; ")
    return ExtractedDocument(
        name=str(old.get("name") or document.get("name") or "document"),
        path=str(document.get("path") or old.get("path") or ""),
        kind=str(old.get("kind") or ""),
        text=str(old.get("text") or ""),
        chars=int(old.get("chars") or 0),
        pages=int(old.get("pages") or 0),
        error=str(old.get("error") or ""),
        note=note,
        truncated=bool(old.get("truncated")),
        purpose=str(old.get("purpose") or ""),
        status=str(old.get("status") or ""),
    )


def reindex_one(
    db: Database,
    config: Config,
    row: dict,
    *,
    dry_run: bool,
) -> dict:
    external_id = str(row["external_id"])
    source = str(row["source"])
    try:
        data = json.loads(row["result_json"] or "{}")
    except (TypeError, ValueError):
        return {"id": external_id, "skipped": "битый result_json"}
    if not isinstance(data, dict):
        return {"id": external_id, "skipped": "result_json не объект"}

    old_extraction = [
        item for item in (data.get("extraction") or []) if isinstance(item, dict)
    ]
    before_skipped = sum(
        1 for item in old_extraction if int(item.get("chars") or 0) == 0
    )
    documents = [
        item for item in (data.get("documents") or []) if isinstance(item, dict)
    ]
    if not documents:
        return {"id": external_id, "skipped": "нет списка документов"}

    present = [
        item for item in documents if item.get("path") and Path(item["path"]).exists()
    ]
    missing = [
        item
        for item in documents
        if not item.get("path") or not Path(item["path"]).exists()
    ]
    extracted = extract_all(
        present,
        max_chars_per_doc=int(getattr(config, "deep_max_chars_per_doc", 60000)),
        max_total_chars=int(getattr(config, "deep_max_total_chars", 600000)),
        ocr=_ocr_settings(config),
    )
    old_by_name = {
        str(item.get("name") or ""): item
        for item in old_extraction
        if str(item.get("name") or "")
    }
    for item in missing:
        name = str(item.get("name") or "")
        old = old_by_name.get(name)
        if old and int(old.get("chars") or 0) > 0:
            extracted.append(_from_old(old, item))
        else:
            extracted.append(_missing_entry(item))
    data["extraction"] = [item.to_dict() for item in extracted]

    index = build_document_index(documents, data["extraction"])
    read = sum(1 for item in index if item["status"] in {"read", "ocr"})
    partial = sum(1 for item in index if item["status"] == "partial")
    unread = len(index) - read - partial

    result = {
        "id": external_id,
        "source": source,
        "documents": len(index),
        "present": len(present),
        "missing": len(missing),
        "before_empty": before_skipped,
        "read": read,
        "partial": partial,
        "unread": unread,
        "chars": sum(int(item.get("chars") or 0) for item in index),
    }
    if dry_run:
        return result

    payload = json.dumps(data, ensure_ascii=False)
    db.conn.execute(
        "UPDATE deep_analyses SET result_json = ?, documents_count = ?, "
        "extracted_chars = ? WHERE source = ? AND external_id = ?",
        (
            payload,
            len(index),
            result["chars"],
            source,
            external_id,
        ),
    )
    db.conn.commit()

    report_path = str(row.get("report_path") or "")
    if report_path:
        try:
            path = Path(report_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(build_deep_report(data), encoding="utf-8")
            result["report"] = str(path)
        except OSError as exc:  # a report failure must not lose the DB update
            log.warning("Не удалось перезаписать отчёт %s: %s", report_path, exc)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--id", action="append", default=[], help="external_id")
    parser.add_argument("--all", action="store_true", help="все анализы")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    config = Config.load()
    db = Database(config.db_path)
    db.init()
    try:
        rows = db.conn.execute(
            "SELECT source, external_id, report_path, result_json "
            "FROM deep_analyses ORDER BY created_at"
        ).fetchall()
        selected = []
        wanted = set(args.id)
        for row in rows:
            if wanted and row["external_id"] not in wanted:
                continue
            try:
                data = json.loads(row["result_json"] or "{}")
            except (TypeError, ValueError):
                data = {}
            if not args.all and not wanted and not _needs_reindex(data):
                continue
            selected.append(dict(row))
        if args.limit > 0:
            selected = selected[: args.limit]

        print(f"Анализов к переиндексации: {len(selected)}")
        total = {"read": 0, "partial": 0, "unread": 0, "missing": 0}
        for row in selected:
            result = reindex_one(db, config, row, dry_run=args.dry_run)
            if "skipped" in result:
                print(f"  {result['id']}: пропущен — {result['skipped']}")
                continue
            total["read"] += result["read"]
            total["partial"] += result["partial"]
            total["unread"] += result["unread"]
            total["missing"] += result["missing"]
            print(
                f"  {result['id']}: документов {result['documents']} · "
                f"прочитано {result['read']} · частично {result['partial']} · "
                f"без текста {result['unread']} · нет в кэше {result['missing']} · "
                f"{result['chars']} симв."
            )
        print(
            "Итого: прочитано {read} · частично {partial} · "
            "без текста {unread} · нет в кэше {missing}".format(**total)
        )
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
