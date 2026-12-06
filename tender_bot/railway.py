"""Meaning-aware detection of real railway work.

The words «железнодорож», «переезд», «шпалы» and «вагон» are not enough on
their own: they appear in addresses, district names, culverts and household
trailers.  The gate and the Telegram topic router must only switch to the
all-Belarus railway rule for an actual railway *work* (track, sleepers, rails,
crossing deck, crane rails, etc.).
"""

from __future__ import annotations

import re

# Phrases that contain a railway-sounding word but mean something else.
_NON_RAILWAY_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        # «труба-переезд» — culvert under a road, not a level crossing.
        r"труб\w*[-\s]?переезд\w*",
        # «шпалерные столбы» are not railway sleepers.
        r"шпалер\w*",
        # Household trailers and bus trailers.
        r"вагон\w*[-\s]бытов\w*",
        r"бытов\w*[-\s]вагон\w*",
        r"автобус\w*[-\s]вагон\w*",
        r"вагон\w*[-\s]автобус\w*",
        # Relocation, not a level crossing.
        r"в\s+связи\s+с\s+переезд\w*",
        # «Железнодорожный район» and «Железнодорожный р-н».
        r"железнодорожн\w*\s+(?:район|р-н)\w*",
        # «ул. Железнодорожная», «до железнодорожной станции», вокзал.
        r"железнодорожн\w*\s+(?:ул|улиц\w*|переул\w*|проспект\w*|"
        r"шоссе|площад\w*|набережн\w*|остановк\w*|вокзал\w*)",
        # «рельсовый склад», «рельсовые профили» — material, not track work.
        r"рельсов\w*\s+(?:склад\w*|профил\w*|прокат\w*|заготовк\w*|издел\w*)",
        # Library/office relocation.
        r"переезд\w*\s+(?:библиотек\w*|офис\w*|организац\w*|учрежден\w*|"
        r"школ\w*|сотрудник\w*|в\s+нов\w+|в\s+друг\w+|на\s+нов\w+|"
        r"на\s+друг\w+)",
        # A crane or trolley «на рельсовом ходу» is equipment, not track work.
        r"на\s+рельсов\w*\s+ходу",
        r"рельсов\w*\s+ход\w*",
        # Hockey clubs and teams named «Локомотив» (e.g. «Локомотив-Орша»).
        r"команд\w*\s+[«\"]?локомотив",
        r"локомотив\s*[-\s]\s*орша",
        r"[«\"]локомотив[»\"]",
        # «Автобус (вагон)» is a vehicle purchase, not a railcar.
        r"автобус\w*\s*\(\s*вагон\w*\s*\)",
        # Loading, unloading, washing and weighing railcars are services.
        r"(?:погрузк|разгрузк|обмывк|перевозк|экспедирован)\w*.{0,40}вагон",
        r"весоповерочн\w*\s+(?:вагон|модул)",
        # Mining shuttle cars are not railway wagons.
        r"(?:шахтн\w*|самоходн\w*)\s+(?:\w+\s+)?вагон",
        # Waste sleepers: disposal, not track repair.
        r"отход\w*.{0,30}шпал|шпал\w*.{0,30}отход",
    )
)

_STRONG_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        # Access track, «путь необщего пользования», upper structure of track.
        r"подъездн\w*\s+(?:железнодорожн\w*\s+)?пут\w*",
        r"пут\w*\s+необщего\s+пользования",
        r"верхн\w+\s+строени\w+\s+пут\w*",
        # Crane rails and tram rails.
        r"(?:кранов|подкранов|трамвайн)\w*\s+пут\w*",
        # Railway track, crossing, sleeper, rail, ballast, alignment.
        r"железнодорожн\w*\s+(?:пут\w*|переезд\w*|настил\w*|полотн\w*|"
        r"стрелочн\w*|мост\w*|тоннел\w*|депо\w*)",
        r"стрелочн\w*\s+перевод\w*",
        r"настил\w*.{0,50}?переезд\w*",
        r"переезд\w*.{0,50}?настил\w*",
        r"рельс\w*",
        r"шпал\w*",
        r"балласт\w*",
        r"рихтовк\w*",
        r"выправк\w*",
        r"перешивк\w*",
        r"стрелочн\w*",
        r"локомотив\w*",
        r"вагон\w*",
        r"(?<![а-яa-z])жд(?![а-яa-z])",
        r"ж\s*/\s*д",
    )
)


def _norm(value: str | None) -> str:
    return (value or "").lower().replace("ё", "е")


def is_railway_work(title: str | None, category: str | None = "") -> bool:
    """Return True only for an actual railway work, not a railway-sounding word.

    ``category`` is the industry/category text from the tender card.  A category
    that explicitly says «ЖД-работы» or «железнодорожные работы» wins even when
    the title is terse.
    """
    cat = _norm(category)
    if cat and (cat.startswith("жд") or "железнодорож" in cat):
        return True

    text = _norm(title)
    if not text:
        return False
    for pattern in _NON_RAILWAY_PATTERNS:
        text = pattern.sub(" ", text)
    return any(pattern.search(text) for pattern in _STRONG_PATTERNS)
