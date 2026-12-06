from __future__ import annotations

from tender_bot.ai.llamacpp import repair_truncated_json


def test_repairs_array_cut_mid_element():
    text = (
        '{"summary":"итог","line_items":['
        '{"name":"Арматура","quantity":2,"unit_price":1250},'
        '{"name":"Бетон","qua'
    )

    data = repair_truncated_json(text)

    assert data is not None
    assert data["summary"] == "итог"
    assert len(data["line_items"]) == 1
    assert data["line_items"][0]["name"] == "Арматура"


def test_repairs_truncated_inside_string():
    text = '{"summary":"Тендер убыточен, потому что стоимо'

    data = repair_truncated_json(text)

    assert data is not None
    assert data["summary"].startswith("Тендер убыточен")


def test_repairs_scope_answer_cut_before_closing_brace():
    text = (
        '{"scope":"no","kind":"other","object_place":"vitebsk_area",'
        '"reason":"Заказчик в Витебске, но это технический надзор'
    )

    data = repair_truncated_json(text)

    assert data is not None
    assert data["scope"] == "no"
    assert data["reason"].startswith("Заказчик в Витебске")


def test_repairs_nested_objects():
    text = '{"finance":{"items":[{"name":"песок","price":16}],"verdict":"go"},"legal":{'

    data = repair_truncated_json(text)

    assert data is not None
    assert data["finance"]["items"][0]["name"] == "песок"
    assert data["finance"]["verdict"] == "go"


def test_returns_none_for_garbage():
    assert repair_truncated_json("совсем не json") is None
    assert repair_truncated_json('{"a": ') is None


def test_closes_truncated_array_without_waiting_for_bracket():
    assert repair_truncated_json('{"a": [1, 2') == {"a": [1, 2]}


def test_complete_json_is_returned_unchanged():
    text = '{"a":1}'

    assert repair_truncated_json(text) == {"a": 1}
