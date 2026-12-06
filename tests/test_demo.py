from __future__ import annotations

from tender_bot import __version__
from tender_bot.demo import write_demo


def test_demo_digest_renders_without_touching_the_database(config):
    path = write_demo(config)

    html = path.read_text(encoding="utf-8")
    assert "Ремонт мягкой кровли" in html
    assert "Текущий ремонт железнодорожного" in html
    assert f"v{__version__}" in html
    assert "Удачные тендеры" in html
    # the demo works on a throwaway database
    assert not config.db_path.exists()
