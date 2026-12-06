from __future__ import annotations

from tender_bot.deep.extract import document_priority, extract_all, readable_text


def test_vedomost_and_specification_are_top_priority():
    for name in (
        "razdelitelnaya-vedomost_1795699768.zip",
        "Локальная смета.xlsx",
        "спецификация материалов.xlsx",
    ):
        assert document_priority({"name": name}) == 0, name


def test_estimate_comes_before_contract_and_application():
    documents = [
        {"name": "zayavka-na-uchastie.pdf"},
        {"name": "proekt-dogovora.pdf"},
        {"name": "razdelitelnaya-vedomost.zip"},
        {"name": "dokumentaciya-zcp.pdf"},
    ]

    ordered = sorted(documents, key=document_priority)

    assert ordered[0]["name"] == "razdelitelnaya-vedomost.zip"
    assert document_priority({"name": "proekt-dogovora.pdf"}) == 3
    assert document_priority({"name": "zayavka-na-uchastie.pdf"}) == 4


def test_extract_all_skips_missing_paths_without_crashing():
    results = extract_all([{"name": "smeta.pdf", "path": ""}])

    assert len(results) == 1
    assert results[0].error


def test_readable_text_accepts_russian_documents():
    text = (
        "Локальная смета на текущий ремонт помещений. "
        "Наименование работ и затрат, единица измерения, количество, цена. "
        "ИТОГО по смете 12 345,67 BYN. " * 3
    )

    assert readable_text(text) is True


def test_readable_text_rejects_ocr_garbage():
    garbage = (
        "| che | 706 as | 2) | en | | 1 3 | | OE aH | 62-61 9 | ann "
        "130, | 2 | adogun UG. 3 B= ren | 116-70L0L 130) 20.9 | 2 | L-L7=1 "
        "icp | 3 | enn = 1901 5.9 | 7 wp | 3 | 9 D>qnunice own > 150918 "
    ) * 2

    assert readable_text(garbage) is False


def test_readable_text_accepts_short_strings():
    assert readable_text("ИТОГО 100 BYN") is True
