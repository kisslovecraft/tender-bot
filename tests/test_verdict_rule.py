from __future__ import annotations

from tender_bot.deep.agents import rule_verdict


def test_profitable_with_caution_stays_go():
    verdict, notes = rule_verdict({"verdict": "go"}, {"verdict": "caution"})

    assert verdict == "go"
    assert any("проверки" in note for note in notes)


def test_profitable_with_danger_is_no_go():
    verdict, notes = rule_verdict({"verdict": "go"}, {"verdict": "danger"})

    assert verdict == "no_go"
    assert any("стоп-риск" in note for note in notes)


def test_loss_stays_no_go_even_with_caution():
    verdict, _ = rule_verdict({"verdict": "no_go"}, {"verdict": "caution"})

    assert verdict == "no_go"


def test_watch_finance_stays_watch():
    verdict, _ = rule_verdict({"verdict": "watch"}, {"verdict": "caution"})

    assert verdict == "watch"


def test_missing_text_downgrades_to_watch():
    verdict, notes = rule_verdict({"verdict": "go"}, {"verdict": "caution"}, has_text=False)

    assert verdict == "watch"
    assert any("текста" in note for note in notes)


def test_final_verdict_keeps_go_when_economics_are_above_target():
    from tender_bot.deep.agents import final_verdict

    assert final_verdict("watch", "go", {"verdict": "go"}) == "go"


def test_final_verdict_keeps_aggregator_no_go():
    from tender_bot.deep.agents import final_verdict

    assert final_verdict("no_go", "go", {"verdict": "go"}) == "no_go"


def test_final_verdict_does_not_upgrade_without_rule_go():
    from tender_bot.deep.agents import final_verdict

    assert final_verdict("watch", "watch", {"verdict": "go"}) == "watch"
    assert final_verdict("watch", "no_go", {"verdict": "go"}) == "no_go"
