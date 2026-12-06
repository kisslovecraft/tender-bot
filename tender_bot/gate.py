"""Deterministic gate for the v2 pipeline: which tenders deserve a deep review.

The gate replaces the old "LLM score 0-10" filter. Every rejection has an
explicit, auditable reason; nothing is judged by a model here. Geography has a
deterministic fast path and an optional mini-agent for the few ambiguous cards
(villages, microdistricts, vague addresses).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from pathlib import Path

from .client_profile import client_profile
from .models import Tender
from .railway import is_railway_work
from .scope import (
    SCOPE_BORDERLINE,
    SCOPE_NO,
    SCOPE_YES,
)
from .textutils import now_iso, parse_date

log = logging.getLogger(__name__)

GEO_IN = "in"
GEO_OUT = "out"
GEO_UNKNOWN = "unknown"

PASS = "pass"
CHECK = "check"
REJECT = "reject"

# Geography of the company, as published on the site.
GEOGRAPHY_DESCRIPTION = (
    "Только Витебск и Витебский район: город Витебск и населённые пункты "
    "Витебского района (Руба, Вороны, Кировская, Новка, Октябрьская, Ольгово, "
    "Тулово, Лужесно, Сосновка и другие деревни/микрорайоны района). "
    "Железнодорожные работы выполняются по всей Беларуси."
)


def geography_description(profile=None) -> str:
    """The working zone in words, for the geo-agent prompt."""
    if profile is None:
        from .client_profile import client_profile

        profile = client_profile()
    return (
        f"Только {profile.city} и {profile.district_adjective} район: город "
        f"{profile.city} и населённые пункты района. Железнодорожные работы "
        "выполняются по всей Беларуси."
    )

DEFAULT_PLACES = (
    "Витебск",
    "Руба",
    "Вороны",
    "Кировская",
    "Новка",
    "Октябрьская",
    "Ольгово",
    "Тулово",
    "Лужесно",
    "Сосновка",
)

# Congress centres of other Vitebsk districts and other regions: an explicit
# match here means "outside the area" without asking the model.
DEFAULT_FAR_PLACES = (
    "Полоцк",
    "Новополоцк",
    "Орша",
    "Поставы",
    "Глубокое",
    "Верхнедвинск",
    "Браслав",
    "Миоры",
    "Докшицы",
    "Лепель",
    "Чашники",
    "Толочин",
    # Ближние районы Витебской области, но уже не Витебский район.
    "Лиозно",
    "Бешенковичи",
    "Шумилино",
    "Городок",
    "Дубровно",
    "Сенно",
    "Ушачи",
    "Россоны",
    "Шарковщина",
    "Минск",
    "Могилев",
    "Гомель",
    "Брест",
    "Гродно",
    # Областные и крупные города остальных регионов: страховка на случай,
    # если модель не указала район.
    "Бобруйск",
    "Мозырь",
    "Молодечно",
    "Пинск",
    "Барановичи",
    "Борисов",
    "Слуцк",
    "Солигорск",
    "Жодино",
    "Речица",
    "Светлогорск",
    "Жлобин",
    "Калинковичи",
    "Рогачев",
    "Кричев",
    "Осиповичи",
    "Кобрин",
    "Береза",
    "Лунинец",
    "Столин",
    "Пружаны",
    "Волковыск",
    "Лида",
    "Слоним",
    "Сморгонь",
    "Ошмяны",
    "Новогрудок",
    "Дзержинск",
    "Вилейка",
    "Горки",
    "Шклов",
    "Быхов",
    "Климовичи",
    "Костюковичи",
    "Чаусы",
    "Мстиславль",
    "Дрогичин",
    "Воложин",
)

DEFAULT_INDUSTRY_STEMS = (
    "строит",
    "ремонт",
    "снос",
    "демонтаж",
    "благоустройств",
    "дорожн",
    "кровл",
    "фасад",
    "монтаж",
)

DEFAULT_PROFILE_KEYWORDS = (
    "щеб",
    "пес",
    "грави",
    "пгс",
    "грунт",
    "керамз",
    "отсев",
    "инертн",
    "сыпуч",
    "манипул",
    "экскаватор",
    "погрузчик",
    "самосвал",
    "бето",
    "миксер",
    "жби",
    "железобетон",
    "фундамент",
    "асфальт",
    "бордюр",
    "тротуар",
    "водопровод",
    "канализ",
    "кабел",
    "освещен",
    "подстанц",
    # Construction work terms: a no-OKRB roof/facade/monolith tender must not
    # be rejected just because its noun is not in the material/equipment list.
    "кровл",
    "фасад",
    "отделк",
    "кладк",
    "монолит",
    "свай",
    "демонтаж",
    "снос",
    "благоустройств",
    "выкос",
    "землян",
    "котлован",
    "транше",
    "арматур",
    "опалубк",
    "перегородк",
    "штукатур",
    "стяжк",
    "утеплен",
    "гидроизоляц",
)

DEFAULT_OKRB_PREFIXES = ("41", "42", "43", "49.41")

# Railway maintenance/operation codes: 52.21.19 covers «текущее содержание
# подъездного железнодорожного пути». The code is honoured only when the title
# is an actual railway work (see railway.is_railway_work).
DEFAULT_RAILWAY_OKRB_PREFIXES = ("52.21.19",)

# Materials we haul ourselves: sand, gravel, PGС, soil, expanded clay, screenings
# and concrete products. The code alone is not enough — the title must name a
# material we actually carry, otherwise a 23.x tender for bricks or windows
# would slip through.
DEFAULT_MATERIAL_OKRB_PREFIXES = ("08.12", "23")
MATERIAL_KEYWORDS = (
    "пес",
    "щеб",
    "грави",
    "пгс",
    "грунт",
    "керамз",
    "отсев",
    "инертн",
    "сыпуч",
    "жби",
    "железобетон",
)
MATERIAL_SUPPLY_MARKERS = (
    "поставк",
    "закупк",
    "доставк",
    "перевозк",
    "отпуск",
    "реализац",
)

# A profile keyword alone is not enough: «Погрузчик вилочный» или «маркетинговые
# исследования рынка погрузчика» не должны попадать в разбор. Нужен признак
# работ/услуг/аренды в названии.
WORK_MARKERS = (
    "работ",
    "услуг",
    "аренд",
    "ремонт",
    "снос",
    "демонтаж",
    "доставк",
    "перевозк",
    "монтаж",
    "устройств",
    "укладк",
    "разработк",
    "возведен",
    "строительств",
    "обслуживан",
    "благоустройств",
    "вывоз",
    "погрузк",
    "разгрузк",
)

# The company works only in Vitebsk city + Vitebsk district.
DEFAULT_ALLOWED_DISTRICTS = ("витебск",)

DISTRICT_LABELS = {"витебск": "Витебский район"}

# Any other region of Belarus means "outside the area" without asking the model.
DEFAULT_OTHER_REGIONS = (
    "гомельская",
    "могилевская",
    "брестская",
    "городненская",
    "гродненская",
    "минская",
)

DEFAULT_BLACKLIST = (
    "продукт",
    "питани",
    "медикамент",
    "лекарствен",
    "канцеляр",
    "мебел",
    "одежд",
    "обув",
    "бензин",
    "дизел",
    "принтер",
    "картридж",
    "оргтехник",
    "компьютер",
    "ноутбук",
    "сервер",
    "лицензи",
    "страхован",
    "проживание",
    "стирка",
    "шиномонтаж",
)

# "Кировская" and "Октябрьская" are also common street names.
ADJECTIVAL_PLACES = ("Кировская", "Октябрьская")
STREET_MARKERS = (
    "ул",
    "улица",
    "пр",
    "пр-т",
    "проспект",
    "пер",
    "переулок",
    "шоссе",
    "бульвар",
    "пл",
    "площадь",
    "наб",
    "набережная",
)

# Inflectional tails allowed after a place stem: «Городок|ский», «Сосновк|е»,
# «Витебск|ая». Kept as an explicit list so «руб.» не считается «Рубой».
PLACE_SUFFIXES = (
    "енский", "енская", "енской", "енского",
    "ненский", "ненская",
    "анский", "анская", "анской", "анского", "анском",
    "овский", "овская", "овской",
    "ский", "ская", "ской", "ском", "скую", "ские", "ских", "ского", "скому",
    "ами", "ями", "ах", "ях", "ам", "ям", "ов", "ев",
    "ого", "его", "ому", "ему", "ыми", "ими",
    "ая", "яя", "ый", "ий", "ое", "ее", "ую", "юю", "ых", "их",
    "ом", "ем", "ой", "ей", "ым", "им",
    "а", "я", "е", "у", "ю", "о", "ы", "и", "ь",
    "",
)

# For towns (not districts) only nominal inflections: «Городокский район» —
# это не город Городок, такой тендер уйдёт мини-агенту.
NOMINAL_SUFFIXES = (
    "ами", "ями", "ах", "ях", "ам", "ям",
    "ом", "ем", "ой", "ей", "ым", "им",
    "а", "я", "е", "у", "ю", "о", "ы", "и", "ь",
    "",
)

_PLACE_SUFFIX_RE = "|".join(PLACE_SUFFIXES)
_NOMINAL_SUFFIX_RE = "|".join(NOMINAL_SUFFIXES)
_FINAL_VOWELS = "аяоеыиуюь"

VAGUE_ADDRESS_MARKERS = (
    "согласно",
    "по месту",
    "условиям",
    "заданию",
    "заявки",
    "договора",
    "не указан",
    "не определен",
)

# The region itself is not a settlement: "Витебская область, Полоцкий район"
# must not count as "Витебск". Any «X область» is dropped, so the same rule
# works for a customer in Minsk, Gomel or Brest.
_REGION_RE = re.compile(r"[а-яё]+\w*\s+(?:област\w*|обл\.?)", re.IGNORECASE)
_REGION_MARKERS = ("республика беларусь",)

_TOKEN_RE = re.compile(r"[а-яёa-z0-9\-]+")


def _norm(value: str | None) -> str:
    return (value or "").lower().replace("ё", "е")


def _geo_text(value: str | None) -> str:
    """Drop generic region wording before looking for a settlement."""
    text = _norm(value)
    text = _REGION_RE.sub(" ", text)
    for marker in _REGION_MARKERS:
        text = text.replace(marker, " ")
    return text


def _tokens(text: str | None) -> list[str]:
    return _TOKEN_RE.findall(_norm(text))


def _place_pattern(name: str, *, allow_adjective: bool = False) -> re.Pattern[str]:
    stem = _norm(name)
    if stem[-1:] in _FINAL_VOWELS:
        stem = stem[:-1]
    suffixes = _PLACE_SUFFIX_RE if allow_adjective else _NOMINAL_SUFFIX_RE
    # «Докшицы» → «Докшицкий», «Чашники» → «Чашникский»: the adjective adds a
    # к/ск before the usual ending.  Apply the bridge only to the stems that
    # need it, otherwise «Береза» would match the village «Березка».
    if allow_adjective and stem.endswith("ц"):
        bridge = "к"
    elif (
        allow_adjective
        and stem.endswith("к")
        and not stem.endswith("ск")
        and not stem.endswith("цк")
    ):
        bridge = "ск"
    else:
        bridge = ""
    return re.compile(
        rf"(?<![а-яёa-z]){re.escape(stem)}{bridge}(?:{suffixes})(?![а-яёa-z])",
        re.IGNORECASE,
    )


@dataclass(frozen=True)
class GeoDecision:
    state: str
    place: str = ""
    reason: str = ""
    source: str = "rules"
    district: str = ""


@dataclass(frozen=True)
class GateDecision:
    state: str
    reason: str
    priority: float = 0.0
    geo: GeoDecision | None = None
    days_left: int | None = None
    profile_strength: int = 0
    # AI scope verdict (stored even in shadow mode, where it does not change
    # the deterministic decision).
    scope: str = ""
    scope_kind: str = ""
    scope_reason: str = ""
    scope_source: str = ""

    @property
    def passed(self) -> bool:
        return self.state in (PASS, CHECK)


@dataclass
class GateRules:
    min_days_left: int = 3
    places: tuple[str, ...] = DEFAULT_PLACES
    far_places: tuple[str, ...] = DEFAULT_FAR_PLACES
    industry_stems: tuple[str, ...] = DEFAULT_INDUSTRY_STEMS
    profile_keywords: tuple[str, ...] = DEFAULT_PROFILE_KEYWORDS
    okrb_prefixes: tuple[str, ...] = DEFAULT_OKRB_PREFIXES
    railway_okrb_prefixes: tuple[str, ...] = DEFAULT_RAILWAY_OKRB_PREFIXES
    material_okrb_prefixes: tuple[str, ...] = DEFAULT_MATERIAL_OKRB_PREFIXES
    material_keywords: tuple[str, ...] = MATERIAL_KEYWORDS
    other_regions: tuple[str, ...] = DEFAULT_OTHER_REGIONS
    # Districts of the area: only «Витебский район» is in.
    allowed_district_stems: tuple[str, ...] = DEFAULT_ALLOWED_DISTRICTS
    blacklist: tuple[str, ...] = DEFAULT_BLACKLIST
    active_status_markers: tuple[str, ...] = ("подача",)

    @classmethod
    def load(cls, path: Path | None = None) -> "GateRules":
        """Load overrides from a JSON file, keeping the built-in defaults."""
        if path is None or not Path(path).exists():
            return cls()
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("Не удалось прочитать правила шлюза %s: %s", path, exc)
            return cls()
        known = {field_.name for field_ in cls.__dataclass_fields__.values()}
        values = {}
        for key, value in data.items():
            if key not in known:
                continue
            if key == "min_days_left":
                values[key] = int(value)
            else:
                values[key] = tuple(str(item) for item in value)
        return cls(**values)


class TenderGate:
    """Applies the deterministic rules and, when needed, the geography agent."""

    def __init__(
        self,
        rules: GateRules | None = None,
        geo_resolver=None,
        scope_judge=None,
        scope_mode: str = "off",
    ):
        self.rules = rules or GateRules()
        self._profile_city = _norm(client_profile().city)
        self.geo_resolver = geo_resolver
        self.scope_judge = scope_judge
        self.scope_mode = (scope_mode or "off").strip().lower()
        if self.scope_mode not in {"off", "shadow", "on"}:
            log.warning(
                "Неизвестный SCOPE_MODE=%r, использую off", self.scope_mode
            )
            self.scope_mode = "off"
        self._place_patterns = [
            (
                label,
                _place_pattern(
                    label, allow_adjective=_norm(label) == self._profile_city
                ),
            )
            for label in self.rules.places
        ]
        self._far_patterns = [
            (label, _place_pattern(label, allow_adjective=True))
            for label in self.rules.far_places
        ]
        self._industries = tuple(_norm(k) for k in self.rules.industry_stems)
        self._keywords = tuple(_norm(k) for k in self.rules.profile_keywords)
        self._blacklist = tuple(_norm(k) for k in self.rules.blacklist)
        self._okrb = tuple(
            re.sub(r"\D", "", p) for p in self.rules.okrb_prefixes if p.strip()
        )
        self._railway_okrb = tuple(
            re.sub(r"\D", "", p)
            for p in self.rules.railway_okrb_prefixes
            if p.strip()
        )
        self._material_okrb = tuple(
            re.sub(r"\D", "", p)
            for p in self.rules.material_okrb_prefixes
            if p.strip()
        )
        self._material_keywords = tuple(
            _norm(k) for k in self.rules.material_keywords
        )
        self._other_regions = tuple(_norm(k) for k in self.rules.other_regions)
        self._districts = tuple(_norm(k) for k in self.rules.allowed_district_stems)

    # -- geography -----------------------------------------------------------
    @staticmethod
    def _street_context(text: str, start: int) -> bool:
        before = _tokens(text[max(0, start - 40) : start])
        return bool(before) and before[-1] in STREET_MARKERS

    def _allowed_district(self, text: str) -> str:
        """«Витебский район» / «Витебский р-н» → in-area district."""
        for stem in self._districts:
            pattern = re.compile(
                rf"(?<![а-яё]){re.escape(stem)}[а-яё]{{0,6}}\s*(?:район|р-н)",
                re.IGNORECASE,
            )
            if pattern.search(text):
                return stem
        return ""

    def _match_list(self, text: str, patterns) -> str:
        if not text:
            return ""
        for label, pattern in patterns:
            for match in pattern.finditer(text):
                if label in ADJECTIVAL_PLACES and self._street_context(
                    text, match.start()
                ):
                    continue
                return label
        return ""

    def reconcile_geo(self, geo: GeoDecision) -> GeoDecision:
        """Rules decide; the agent only supplies place and district facts.

        A model can confuse "Витебская область" with the working area, so its
        own in_area hint is used only when neither the place nor the district
        is recognised.
        """
        if geo.source != "agent":
            return geo
        place_text = _geo_text(geo.place)
        district_text = _geo_text(geo.district)

        for label, pattern in self._place_patterns:
            if place_text and pattern.search(place_text):
                return GeoDecision(
                    GEO_IN,
                    place=geo.place,
                    district=geo.district,
                    reason=f"агент: {geo.place} в зоне",
                    source="agent+rules",
                )
        for label, pattern in self._far_patterns:
            if place_text and pattern.search(place_text):
                return GeoDecision(
                    GEO_OUT,
                    place=geo.place,
                    district=geo.district,
                    reason=f"агент: {geo.place} вне зоны",
                    source="agent+rules",
                )
        if district_text:
            if self._allowed_district(district_text) or any(
                stem in district_text for stem in self._districts
            ):
                return GeoDecision(
                    GEO_IN,
                    place=geo.place,
                    district=geo.district,
                    reason=f"агент: {geo.district} — в зоне",
                    source="agent+rules",
                )
            return GeoDecision(
                GEO_OUT,
                place=geo.place,
                district=geo.district,
                reason=f"агент: {geo.district} вне зоны",
                source="agent+rules",
            )
        return geo

    def resolve_geo(
        self, tender: Tender, *, railway_override: bool = False
    ) -> GeoDecision:
        title = tender.title or ""
        place = tender.delivery_place or ""

        # Railway work is the only profile allowed anywhere in Belarus.  Only
        # an actual work title counts: a street, station, district or culvert
        # must not open the whole country.
        if railway_override or is_railway_work(title, tender.industry):
            return GeoDecision(
                GEO_IN, reason="железнодорожные работы — по всей Беларуси"
            )

        title_text = _geo_text(title)
        place_text = _geo_text(place)

        # The object in the title is more specific than the customer's address
        # in delivery_place: «Новополоцкая ТЭЦ» with a Vitebsk customer address
        # is still outside the area.
        for region in self._other_regions:
            if region in title_text:
                return GeoDecision(
                    GEO_OUT, place=region, reason=f"другой регион: {region}"
                )
        far = self._match_list(title_text, self._far_patterns)
        if far:
            return GeoDecision(GEO_OUT, place=far, reason=f"вне зоны: {far}")
        hit = self._match_list(title_text, self._place_patterns)
        if hit:
            return GeoDecision(GEO_IN, place=hit, reason=f"в зоне: {hit}")
        district = self._allowed_district(title_text)
        if district:
            label = DISTRICT_LABELS.get(district, f"{district} район")
            return GeoDecision(GEO_IN, place=label, reason=f"в зоне: {label}")

        raw_place = _norm(place)
        for region in self._other_regions:
            if region in raw_place:
                return GeoDecision(
                    GEO_OUT, place=region, reason=f"другой регион: {region}"
                )
        hit = self._match_list(place_text, self._place_patterns)
        if hit:
            return GeoDecision(GEO_IN, place=hit, reason=f"в зоне: {hit}")
        district = self._allowed_district(place_text)
        if district:
            label = DISTRICT_LABELS.get(district, f"{district} район")
            return GeoDecision(GEO_IN, place=label, reason=f"в зоне: {label}")
        far = self._match_list(place_text, self._far_patterns)
        if far:
            return GeoDecision(GEO_OUT, place=far, reason=f"вне зоны: {far}")

        vague = not place.strip() or any(
            marker in _norm(place) for marker in VAGUE_ADDRESS_MARKERS
        )
        if vague:
            return GeoDecision(GEO_UNKNOWN, reason="адрес поставки не конкретный")
        return GeoDecision(GEO_UNKNOWN, reason="населённый пункт не распознан")

    # -- profile -------------------------------------------------------------
    def _material_match(self, title: str | None) -> bool:
        text = _norm(title)
        return any(keyword in text for keyword in self._material_keywords)

    def _okrb_maybe_profile(self, okrb: str) -> bool:
        """Codes that can still be our profile after a closer look."""
        return (
            any(okrb.startswith(prefix) for prefix in self._okrb)
            or any(okrb.startswith(prefix) for prefix in self._railway_okrb)
            or any(okrb.startswith(prefix) for prefix in self._material_okrb)
        )

    def profile_strength(self, tender: Tender) -> tuple[int, str]:
        okrb = re.sub(r"\D", "", tender.okrb or "")
        if okrb:
            # The machine-readable code is authoritative: an explicit subject
            # outside the whitelist is rejected even if the wording sounds
            # like construction (materials, equipment, design).
            if any(okrb.startswith(prefix) for prefix in self._okrb):
                return 3, f"ОКРБ {tender.okrb}"
            if any(
                okrb.startswith(prefix) for prefix in self._railway_okrb
            ) and is_railway_work(tender.title, tender.industry):
                return 3, f"ОКРБ {tender.okrb}; железнодорожные работы"
            if any(
                okrb.startswith(prefix) for prefix in self._material_okrb
            ) and self._material_match(tender.title):
                return 2, f"ОКРБ {tender.okrb}; наш материал"
            return 0, f"ОКРБ {tender.okrb}"
        industry = _norm(tender.industry)
        for stem in self._industries:
            if stem in industry:
                return 2, f"отрасль «{tender.industry}»"
        title = _norm(tender.title)
        # Materials we haul may be worded as «закупка/поставка», not only as
        # «доставка/перевозка». Restrict this to our material list so that
        # «поставка погрузчика» does not become a profile match.
        if self._material_match(title) and any(
            marker in title for marker in MATERIAL_SUPPLY_MARKERS
        ):
            return 1, "наш материал в поставке"
        if any(marker in title for marker in WORK_MARKERS):
            for stem in self._keywords:
                if stem in title:
                    return 1, f"ключевое слово «{stem}»"
        return 0, ""

    def _blacklisted(self, tender: Tender) -> str:
        title = _norm(tender.title)
        for stem in self._blacklist:
            if stem in title:
                return stem
        return ""

    # -- evaluation ----------------------------------------------------------
    @staticmethod
    def _priority(days_left: int, price: float | None, strength: int) -> float:
        urgency = max(0.0, 30.0 - float(days_left))
        value = min(30.0, (price or 0.0) / 15_000.0)
        return round(urgency + value + strength * 5.0, 2)

    def _run_scope(self, tender: Tender):
        if self.scope_judge is None or self.scope_mode == "off":
            return None
        try:
            return self.scope_judge.judge(tender)
        except Exception as exc:  # noqa: BLE001 - the gate must never crash here
            log.warning(
                "ИИ-классификатор профиля недоступен для %s: %s",
                tender.external_id,
                exc,
            )
            return None

    def _scope_candidate(
        self, tender: Tender, decision: GateDecision, strength: int
    ) -> bool:
        """Only ask the model where its answer can change something.

        Running one call per collected tender is too slow: a two-day window has
        ~4 000 rows.  The model is asked for gate survivors, for plausible
        missed-profile work (a work marker plus no/adjacent ОКРБ) and for
        geography rejects, where it may identify a real railway job.
        """
        if decision.state in (PASS, CHECK):
            return True
        if decision.state != REJECT:
            return False
        if decision.reason.startswith("география:"):
            return True
        if "не наш профиль" not in decision.reason or strength > 0:
            return False
        title = _norm(tender.title)
        if not any(marker in title for marker in WORK_MARKERS):
            return False
        okrb = re.sub(r"\D", "", tender.okrb or "")
        return not okrb or self._okrb_maybe_profile(okrb)

    @staticmethod
    def _decision_with_scope(decision: GateDecision, scope) -> GateDecision:
        return replace(
            decision,
            scope=scope.scope,
            scope_kind=scope.kind,
            scope_reason=scope.reason,
            scope_source=scope.source,
        )

    def _geo_decision(
        self,
        tender: Tender,
        *,
        strength: int,
        profile_reason: str,
        days_left: int,
        railway_override: bool = False,
    ) -> GateDecision:
        geo = self.resolve_geo(tender, railway_override=railway_override)
        if geo.state == GEO_UNKNOWN and self.geo_resolver is not None:
            geo = self.reconcile_geo(self.geo_resolver(tender))
        if geo.state == GEO_OUT:
            return GateDecision(
                REJECT,
                f"география: {geo.reason}",
                geo=geo,
                days_left=days_left,
                profile_strength=strength,
            )
        if geo.state == GEO_UNKNOWN:
            return GateDecision(
                CHECK,
                f"проверить географию: {geo.reason}",
                priority=self._priority(days_left, tender.price_byn, strength),
                geo=geo,
                days_left=days_left,
                profile_strength=strength,
            )
        return GateDecision(
            PASS,
            f"{profile_reason}; {geo.reason}",
            priority=self._priority(days_left, tender.price_byn, strength),
            geo=geo,
            days_left=days_left,
            profile_strength=strength,
        )

    def evaluate(self, tender: Tender, *, today: date | None = None) -> GateDecision:
        today = today or date.today()
        status = _norm(tender.status)
        if not any(marker in status for marker in self.rules.active_status_markers):
            return GateDecision(REJECT, f"статус «{tender.status or '—'}»")

        deadline = parse_date(tender.deadline)
        if deadline is None:
            return GateDecision(CHECK, "не указан срок подачи")
        days_left = (deadline - today).days
        if days_left < self.rules.min_days_left:
            return GateDecision(
                REJECT, f"до подачи {days_left} дн.", days_left=days_left
            )

        strength, profile_reason = self.profile_strength(tender)

        banned = self._blacklisted(tender)
        if banned:
            return GateDecision(REJECT, f"исключено: «{banned}»", days_left=days_left)

        if strength == 0:
            detail = f": {profile_reason}" if profile_reason else ""
            decision = GateDecision(
                REJECT, f"не наш профиль{detail}", days_left=days_left
            )
        else:
            decision = self._geo_decision(
                tender,
                strength=strength,
                profile_reason=profile_reason,
                days_left=days_left,
            )

        if not self._scope_candidate(tender, decision, strength):
            return decision

        scope = self._run_scope(tender)
        if scope is None:
            return decision
        if self.scope_mode != "on":
            # shadow: store the verdict but keep the deterministic decision
            return self._decision_with_scope(decision, scope)

        if scope.scope == SCOPE_NO:
            return replace(
                self._decision_with_scope(decision, scope),
                state=REJECT,
                reason=f"не наш профиль (ИИ: {scope.reason})",
                priority=0.0,
            )

        railway_override = scope.scope == SCOPE_YES and scope.kind == "railway"
        okrb = re.sub(r"\D", "", tender.okrb or "")
        may_rescue = not okrb or self._okrb_maybe_profile(okrb)

        if scope.scope == SCOPE_YES and strength == 0 and may_rescue:
            # The AI may rescue a no-ОКРБ or adjacent-ОКРБ case, but it must
            # not override a clearly foreign code (food, fuel, equipment,
            # design services).
            decision = self._geo_decision(
                tender,
                strength=1,
                profile_reason=f"ИИ: {scope.reason}",
                days_left=days_left,
                railway_override=railway_override,
            )
        elif (
            scope.scope == SCOPE_YES
            and railway_override
            and decision.state == REJECT
            and decision.reason.startswith("география:")
        ):
            decision = self._geo_decision(
                tender,
                strength=strength,
                profile_reason=profile_reason,
                days_left=days_left,
                railway_override=True,
            )
        elif scope.scope == SCOPE_BORDERLINE and strength == 0:
            decision = GateDecision(
                CHECK,
                f"проверить профиль (ИИ: {scope.reason})",
                priority=self._priority(days_left, tender.price_byn, 0),
                days_left=days_left,
                profile_strength=0,
            )

        return self._decision_with_scope(decision, scope)


@dataclass
class SyncResult:
    total: int = 0
    passed: int = 0
    checks: int = 0
    rejected: int = 0
    queued: int = 0
    already_queued: int = 0
    reject_reasons: dict[str, int] = field(default_factory=dict)
    scope_yes: int = 0
    scope_no: int = 0
    scope_borderline: int = 0
    scope_unknown: int = 0
    scope_would_pass: int = 0
    scope_would_reject: int = 0


def _count_scope(result, decision: GateDecision, scope_mode: str) -> None:
    if not decision.scope:
        return
    if decision.scope == SCOPE_YES:
        result.scope_yes += 1
    elif decision.scope == SCOPE_NO:
        result.scope_no += 1
    elif decision.scope == SCOPE_BORDERLINE:
        result.scope_borderline += 1
    else:
        result.scope_unknown += 1
    if scope_mode == "shadow":
        if decision.scope == SCOPE_YES and decision.state == REJECT:
            result.scope_would_pass += 1
        elif decision.scope == SCOPE_NO and decision.state in (PASS, CHECK):
            result.scope_would_reject += 1


def sync_pass(
    db,
    *,
    gate: TenderGate,
    window_days: int = 2,
    today: date | None = None,
) -> SyncResult:
    """Evaluate tenders, persist the verdict and fill the review queue."""
    today = today or date.today()
    since = (today - timedelta(days=window_days)).isoformat()
    rows = db.conn.execute(
        "SELECT * FROM tenders WHERE source = 'goszakupki' AND last_seen_at >= ?",
        (since,),
    ).fetchall()

    result = SyncResult()
    checked_at = now_iso()
    for row in rows:
        tender = db._row_to_tender(row)
        decision = gate.evaluate(tender, today=today)
        db.save_gate_decision(
            tender.source,
            tender.external_id,
            state=decision.state,
            reason=decision.reason,
            priority=decision.priority,
            checked_at=checked_at,
        )
        if decision.scope:
            db.save_scope_decision(
                tender.source,
                tender.external_id,
                scope=decision.scope,
                kind=decision.scope_kind,
                reason=decision.scope_reason,
                origin=decision.scope_source,
                checked_at=checked_at,
            )
        _count_scope(result, decision, gate.scope_mode)
        result.total += 1
        if decision.state == PASS:
            result.passed += 1
            status = db.enqueue_review(
                tender.source,
                tender.external_id,
                priority=decision.priority,
                reason=decision.reason,
            )
            if status == "queued":
                result.queued += 1
            else:
                result.already_queued += 1
        elif decision.state == CHECK:
            result.checks += 1
        else:
            result.rejected += 1
            key = decision.reason.split(":")[0]
            result.reject_reasons[key] = result.reject_reasons.get(key, 0) + 1
    db.set_state("pass_gate_at", checked_at)
    db.set_state("pass_gate_checked", str(result.total))
    db.set_state("pass_gate_passed", str(result.passed))
    db.conn.commit()
    return result


@dataclass
class DryRunResult:
    total: int = 0
    passed: list[tuple[Tender, GateDecision]] = field(default_factory=list)
    checks: list[tuple[Tender, GateDecision]] = field(default_factory=list)
    rejected: list[tuple[Tender, GateDecision]] = field(default_factory=list)
    reject_reasons: dict[str, int] = field(default_factory=dict)
    agent_needed: int = 0
    scope_yes: int = 0
    scope_no: int = 0
    scope_borderline: int = 0
    scope_unknown: int = 0
    scope_would_pass: int = 0
    scope_would_reject: int = 0

    @property
    def daily_passed(self) -> int:
        return len(self.passed) + len(self.checks)


def dry_run(
    db,
    *,
    gate: TenderGate,
    window_days: int = 2,
    today: date | None = None,
    now_iso: str | None = None,
) -> DryRunResult:
    """Evaluate stored tenders without touching the queue or the model."""
    today = today or date.today()
    since = (today - timedelta(days=window_days)).isoformat()
    rows = db.conn.execute(
        "SELECT * FROM tenders WHERE source = 'goszakupki' AND last_seen_at >= ? "
        "ORDER BY deadline, price_byn DESC",
        (since,),
    ).fetchall()

    result = DryRunResult()
    for row in rows:
        tender = db._row_to_tender(row)
        decision = gate.evaluate(tender, today=today)
        _count_scope(result, decision, gate.scope_mode)
        result.total += 1
        if decision.state == PASS:
            result.passed.append((tender, decision))
        elif decision.state == CHECK:
            result.checks.append((tender, decision))
            if decision.geo is not None and decision.geo.state == GEO_UNKNOWN:
                result.agent_needed += 1
        else:
            result.rejected.append((tender, decision))
            key = decision.reason.split(":")[0]
            result.reject_reasons[key] = result.reject_reasons.get(key, 0) + 1

    result.passed.sort(key=lambda item: item[1].priority, reverse=True)
    result.checks.sort(key=lambda item: item[1].priority, reverse=True)
    return result
