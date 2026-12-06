from __future__ import annotations

import zipfile
from pathlib import Path

from tender_bot.deep.extract import extract_all, extract_document


def test_extract_all_prioritizes_estimate_and_defect_documents(
    tmp_path: Path,
) -> None:
    names = {
        "01_zoi--na-jetp.docx": "Заявка на участие",
        "02_tz-m.gorkogo.pdf.txt": "Техническое задание",
        "03_defektnyjj-akt.pdf.txt": "Дефектный акт",
        "04_smeta-m.gorkogo.pdf.txt": "Смета работ",
    }
    documents = []
    for name, text in names.items():
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        documents.append({"name": name, "path": str(path)})

    results = extract_all(documents)

    assert [item.name for item in results] == [
        "04_smeta-m.gorkogo.pdf.txt",
        "03_defektnyjj-akt.pdf.txt",
        "02_tz-m.gorkogo.pdf.txt",
        "01_zoi--na-jetp.docx",
    ]


def test_extract_all_reads_head_of_every_document_when_budget_is_spent(
    tmp_path: Path,
) -> None:
    documents = []
    for index in range(3):
        path = tmp_path / f"doc{index}.txt"
        path.write_text("данные " * 1000, encoding="utf-8")
        documents.append({"name": f"doc{index}.txt", "path": str(path)})

    results = extract_all(
        documents, max_chars_per_doc=4000, max_total_chars=4000
    )

    assert len(results) == 3
    assert 4000 <= results[0].chars <= 4020
    assert results[1].chars > 0
    assert results[2].chars > 0
    assert results[1].truncated is True
    assert "общий лимит" in results[1].note
    assert all(item.status in {"partial", "read"} for item in results)


def test_extract_all_reads_1c_binary_and_labels_it(tmp_path: Path) -> None:
    path = tmp_path / "cic1636.fdb"
    path.write_bytes(b"\x00\x01" + "Смета работ и материалов".encode("cp1251") + b"\x00" * 12)

    result = extract_all([{"name": "cic1636.fdb", "path": str(path)}])[0]

    assert result.chars > 0
    assert result.status == "binary"
    assert "Firebird" in result.purpose
    assert "извлечены строки" in result.note


def test_extract_all_reads_zip_with_1c_database(tmp_path: Path) -> None:
    path = tmp_path / "cic1636.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "cic1636.fdb",
            b"\x00\x01" + "Смета работ и материалов".encode("cp1251"),
        )

    result = extract_all([{"name": "cic1636.zip", "path": str(path)}])[0]

    assert result.chars > 0
    assert result.purpose == "архив баз 1С"
    assert "Firebird" in result.note


def test_extract_all_indexes_purpose_and_status(tmp_path: Path) -> None:
    path = tmp_path / "smeta-rabot.txt"
    path.write_text("Смета работ\nИтого 1 000,00 BYN", encoding="utf-8")

    result = extract_all([{"name": "smeta-rabot.txt", "path": str(path)}])[0]

    assert result.purpose.startswith("смета")
    assert result.status in {"read", "partial"}
    assert result.chars > 0


def test_looks_like_real_text_rejects_transliterated_scan() -> None:
    from tender_bot.deep.extract import looks_like_real_text

    garbage = (
        "Tpeanapwreanuan emera Ne 2 | AokyMenranun AN 2 | KOMIICKCa 110 "
        "OObeKTy | rpoiicrsa | hapa | aapeey: rat. ya. | He yUTeHHbIe B "
        "COCTABE OCHOBHLIX | Tapuousiii paspaa"
    )
    real = (
        "Требования к производству работ по объекту. Заказчик предоставляет "
        "проектную документацию и смету. Подрядчик выполняет работы в срок "
        "по договору, обеспечивает материалы и вывоз мусора."
    )

    assert looks_like_real_text(garbage) is False
    assert looks_like_real_text(real) is True


def test_document_status_marks_unsupported_and_ocr_failure() -> None:
    from tender_bot.deep.extract import ExtractedDocument, document_status

    unsupported = ExtractedDocument(
        name="base.ibd", path="base.ibd", note="формат не поддерживается"
    )
    failed = ExtractedDocument(
        name="scan.pdf", path="scan.pdf", note="текст не распознан"
    )

    assert document_status(unsupported) == "unsupported"
    assert document_status(failed) == "ocr_failed"


def _write_docx(path: Path, text: str = "Песок строительный") -> None:
    xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:r><w:t>{text}</w:t></w:r></w:p>
    <w:tbl>
      <w:tr><w:tc><w:p><w:r><w:t>Объём</w:t></w:r></w:p></w:tc>
      <w:tc><w:p><w:r><w:t>20 м3</w:t></w:r></w:p></w:tc></w:tr>
    </w:tbl>
  </w:body>
</w:document>"""
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", xml)


def test_docx_extracts_paragraphs_and_tables(tmp_path: Path) -> None:
    path = tmp_path / "doc.docx"
    _write_docx(path)
    result = extract_document(path)
    assert not result.error
    assert "Песок строительный" in result.text
    assert "Объём" in result.text
    assert "20 м3" in result.text
    assert result.chars > 0


def test_xlsx_extracts_shared_strings(tmp_path: Path) -> None:
    path = tmp_path / "sheet.xlsx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "xl/sharedStrings.xml",
            """<?xml version="1.0" encoding="UTF-8"?>
<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <si><t>Песок</t></si><si><t>20</t></si>
</sst>""",
        )
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            """<?xml version="1.0" encoding="UTF-8"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <sheetData><row r="1">
    <c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c>
  </row></sheetData>
</worksheet>""",
        )
    result = extract_document(path)
    assert not result.error
    assert "Песок" in result.text
    assert "20" in result.text


def test_text_html_and_rtf(tmp_path: Path) -> None:
    txt = tmp_path / "note.txt"
    txt.write_text("Срок поставки 30.11.2026", encoding="utf-8")
    assert "30.11.2026" in extract_document(txt).text

    html = tmp_path / "page.html"
    html.write_text("<html><body><p>Песок &amp; щебень</p></body></html>", encoding="utf-8")
    assert "Песок & щебень" in extract_document(html).text

    rtf = tmp_path / "note.rtf"
    rtf.write_text(r"{\rtf1\ansi Песок 20 м3}", encoding="utf-8")
    assert "Песок" in extract_document(rtf).text


def test_zip_extracts_nested_text(tmp_path: Path) -> None:
    path = tmp_path / "docs.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("inside.txt", "Внутри архива: песок".encode("utf-8"))
    result = extract_document(path)
    assert not result.error
    assert "Внутри архива" in result.text


def test_image_without_vision_is_reported(tmp_path: Path) -> None:
    from PIL import Image

    path = tmp_path / "scan.png"
    Image.new("RGB", (10, 10), "white").save(path)
    result = extract_document(path)
    assert not result.error
    assert "OCR" in result.note
    assert result.chars == 0


def test_missing_file_returns_error(tmp_path: Path) -> None:
    result = extract_document(tmp_path / "missing.docx")
    assert result.error


def test_extract_all_keeps_original_attachment_name(tmp_path: Path) -> None:
    path = tmp_path / "01_sand.txt"
    path.write_text("Песок строительный", encoding="utf-8")
    results = extract_all([{"name": "sand.doc", "path": str(path)}])
    assert len(results) == 1
    assert results[0].name == "sand.doc"
    assert "Песок" in results[0].text
