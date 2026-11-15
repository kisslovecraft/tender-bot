from __future__ import annotations

import hashlib
import logging
import re

from ..config import Config
from ..models import Analysis, Tender
from ..textutils import contains_any, is_expired, normalize_text, now_iso
from .ollama import OllamaClient, OllamaError
from .prompts import build_system_prompt, build_user_prompt

log = logging.getLogger(__name__)

# Bump this whenever the deterministic guardrails below change. Analyses store
# the version so the service can re-evaluate tenders automatically after a fix.
GUARDRAILS_VERSION = "5"

OTHER_REGION_MARKERS = (
    "минск",
    "гомель",
    "гродн",
    "брест",
    "могилев",
    "могилёв",
)
RAILWAY_STRONG_PATTERNS = (
    re.compile(r"(?<![а-яa-z])рельс"),
    re.compile(r"(?<![а-яa-z])шпал(?!ер)"),
    re.compile(r"(?<![а-яa-z])стрелочн"),
    re.compile(r"(?<![а-яa-z])верхнее строение(?![а-яa-z])"),
    re.compile(r"(?<![а-яa-z])верхнего строения(?![а-яa-z])"),
    re.compile(r"(?<![а-яa-z])рихтовк"),
    re.compile(r"(?:под)?кранов(?:о(?:го|й|ых)|ых|ый|ой|ые) пут(?:и|ей|ь)"),
    re.compile(r"подвижн(?:ого|ой|ый|ые|ых) состав"),
    re.compile(r"(?<![а-яa-z])автосцепк"),
    re.compile(r"колесн(?:ая|ой|ые|ых) пар"),
)
NON_RAILWAY_RAIL_MARKERS = (
    "интерактивн",
    "панел",
    "штор",
    "мебел",
    "шкаф",
    "направляющ",
)
RAILWAY_CONTEXT_KEYWORDS = (
    "пут",
    "переезд",
    "настил",
    "ветк",
    "жби",
    "железобетон",
)
RAILWAY_GENERIC = "железнодорож"
RAILWAY_TOKEN = re.compile(r"(?<![а-яa-z])жд(?![а-яa-z])")
# Признаки чистой поставки ЖД-материалов/запчастей без выполняемой работы.
RAILWAY_SUPPLY_MARKERS = (
    "поставк",
    "закупк",
    "приобретен",
    "продаж",
)
RAILWAY_MATERIAL_MARKERS = (
    "настил",
    "плит",
    "шпал",
    "рельс",
    "балласт",
    "автосцепк",
    "колес",
    "колёс",
    "шестерн",
    "запчаст",
    "материал",
    "комплект",
    "издели",
)
RAILWAY_WORK_MARKERS = (
    "ремонт",
    "замен",
    "укладк",
    "монтаж",
    "установк",
    "строительств",
    "рихтовк",
    "устранен",
    "ликвидац",
    "устройств",
    "работ",
    "сварк",
    "наплавк",
    "содержан",
    "обслуживан",
    "реконструкц",
    "капитальн",
)
_EQUIPMENT_WORDS = (
    r"(?:авто)?погрузчик",
    r"экскаватор",
    r"(?:авто)?самосвал",
    r"автомобил(?!ьн)",
    r"автобус(?!н)",
    r"(?:авто)?кран",
    r"(?:авто)?манипулятор",
    r"(?:авто)?бетоносмеситель",
    r"миксер",
    r"прицеп",
)
EQUIPMENT_PATTERNS = tuple(
    re.compile(rf"(?<![а-яa-z]){word}") for word in _EQUIPMENT_WORDS
)
REPAIR_EQUIPMENT_RE = re.compile(
    r"(?:ремонт|обслуживан|диагностик)[а-яa-z]*\s+"
    r"(?:[а-яa-z-]+\s+)?"
    rf"(?<![а-яa-z])(?:{'|'.join(_EQUIPMENT_WORDS)})"
)
RENTAL_WORDS = ("услуг", "наём", "наем")
BULK_WORDS = ("пес", "щеб", "грави", "пгс", "грунт", "керамз", "отсев", "инертн", "сыпуч")
NON_PROFILE_MARKERS = (
    "технический надзор",
    "технического надзора",
    "техническому надзору",
    "технадзор",
    "инженерная организация",
    "инженерной организации",
    "инженерные услуги",
    "инженерных услуг",
    "авторский надзор",
    "авторского надзора",
    "проектные работы",
    "проектных работ",
    "изыскательск",
    "гидрогеолог",
    "эксплуатационных запасов",
    "оценка запасов",
    "оценке запасов",
    "артезианск",
    "транспортно-экспедицион",
    "геодез",
    "в натуру",
    "обследование фундаментов",
    "обследования фундаментов",
    "экспертиза",
    "экспертизы",
)
NON_PROFILE_PATTERNS = tuple(
    re.compile(rf"(?<![а-яa-z]){re.escape(marker)}")
    for marker in NON_PROFILE_MARKERS
)
PASSENGER_MARKERS = (
    "пассажир",
    "перевозка людей",
    "перевозки людей",
    "перевозка детей",
    "перевозки детей",
    "автобусные перевозки",
    "подвоз детей",
    "подвоз учащихся",
)
PASSENGER_CONTEXT = (
    "дюсш",
    "детско-юношеск",
    "школ",
    "детский сад",
    "детского сада",
    "гимнази",
    "колледж",
    "образовани",
)
CARGO_MARKERS = (
    "груз",
    "доставк",
    "материал",
    "пес",
    "щеб",
    "грави",
    "пгс",
    "жби",
    "оборудован",
    "товар",
)
# Детерминированный кап для очевидных НЕ-профильных поставок/услуг, которые
# маленькая 7B-модель иногда путает с нашими работами (ремонт помещений
# медучреждений и т.п.). Проверки идут по полному тексту (title + procedure +
# лоты + detail_text + категория ИИ), поэтому фразы намеренно конкретные —
# чтобы не срезать ремонт зданий или стройматериалы для наших работ.
_MEDICAL_TECH_MARKERS = (
    "ремонт и обслуживание медицинской техники",
    "обслуживание медицинской техники",
    "ремонт медицинской техники",
    "медицинской техники",
    "медтехник",
    "медицинского оборудования",
    "медицинское оборудование",
    "оборудование для медицинск",
    "лампа люминесцентная",
)
_MEDICAL_TECH_STRONG = (
    "медицинск",
    "медтехник",
)
_SUPPLY_OF_BUILDING_MATERIALS = (
    "сантехн",
    "умывальн",
    "смесител",
    "рулонные материалы",
    "строительные материалы",
    "строительных материалов",
    "краск",
    "плитк",
    "линолеум",
    "светильник",
    "люстр",
    "мебел",
    "шкаф",
)
# Сыпучие и ЖБИ — наоборот, наш профиль: мы доставляем их своей техникой.
_PROFILE_LOOSE_MATERIALS = (
    "песок",
    "песк",
    "щеб",
    "грави",
    "пгс",
    "грунт",
    "керамзит",
    "отсев",
    "жби",
    "железобетон",
)
_SUPPLY_WORK_WORDS = (
    "ремонт",
    "монтаж",
    "строительств",
    "замен",
    "установк",
    "устройств",
    "доставк",
    "перевозк",
    "изготовлен",
    "выполнение работ",
    "производство работ",
    "строительные работы",
    "ремонтные работы",
    "работы по",
)
# TEMPORARY: the 7B model phrases mismatches inconsistently. This list is a
# stop-gap until the labeled goldset baseline is evaluated; revisit it then.
# Do not extend it without evidence from the goldset.
MISMATCH_REASON_MARKERS = (
    "не соответствует профилю",
    "не соответствуют профилю",
    "не соответствует деятельности",
    "не соответствуют деятельности",
    "не соответствует специализации",
    "не соответствует нашей специализации",
    "не входит в профиль",
    "не входят в профиль",
    "не входит в специализацию",
    "не относятся к профилю",
    "не относится к профилю",
    "не наша специализация",
)
GEOGRAPHY_PENALTY_MARKERS = (
    "не витебск",
    "вне витебск",
    "могилев",
    "могилёв",
    "минск",
    "гомель",
    "гродн",
    "брест",
)


def compute_criteria_hash(criteria: str) -> str:
    """Return a stable SHA-256 hash of the criteria text.

    Line endings and leading/trailing whitespace are normalized so the same
    criteria file produces the same hash on Windows and Linux.
    """
    normalized = criteria.replace("\r\n", "\n").replace("\r", "\n").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _region_status(tender: Tender) -> str:
    """Return 'vitebsk', 'other' or 'unknown' based on known geography.

    The region field takes priority; the delivery place is used when the
    region is missing or does not name a known area (for example, just
    "Республика Беларусь").
    """
    for value in (tender.region, tender.delivery_place):
        text = normalize_text(value)
        if not text:
            continue
        if "витебск" in text:
            return "vitebsk"
        if any(marker in text for marker in OTHER_REGION_MARKERS):
            return "other"
    return "unknown"


def _is_railway(tender: Tender) -> bool:
    parts = [tender.title, tender.procedure, tender.industry]
    for lot in tender.lots:
        parts.extend(str(value) for value in lot.values())
    text = normalize_text(" ".join(parts))
    strong_patterns = RAILWAY_STRONG_PATTERNS
    if "рельс" in text and any(
        marker in text for marker in NON_RAILWAY_RAIL_MARKERS
    ):
        # "рельсовые системы" for panels, curtains or furniture are not railway.
        strong_patterns = RAILWAY_STRONG_PATTERNS[1:]
    if any(pattern.search(text) for pattern in strong_patterns):
        return True
    has_context = any(keyword in text for keyword in RAILWAY_CONTEXT_KEYWORDS)
    has_railway_word = RAILWAY_GENERIC in text or bool(RAILWAY_TOKEN.search(text))
    return has_context and has_railway_word


def _is_railway_material_supply(tender: Tender) -> bool:
    """Detect pure supply of railway materials/parts, without performed works.

    We repair tracks and buy rails, sleepers or crossing decks ourselves when
    a job needs them; we do not trade those materials. A title such as
    «Закупка комплекта настила из железобетонных плит» is therefore not our
    profile even though it mentions railway context.
    """
    if not _is_railway(tender):
        return False
    title = normalize_text(tender.title)
    if not any(marker in title for marker in RAILWAY_SUPPLY_MARKERS):
        return False
    if not any(marker in title for marker in RAILWAY_MATERIAL_MARKERS):
        return False
    # «Поставка рельсов для ремонта пути» is still supply: the repair is the
    # buyer's purpose, not our scope. Only a work word before «для» counts.
    head = title.split(" для ", 1)[0]
    if any(marker in head for marker in RAILWAY_WORK_MARKERS):
        return False
    return True


def _subject_text(tender: Tender) -> str:
    """Join the tender title, procedure and lot subjects.

    Lot values can contain delivery addresses and payment terms, so only the
    procurement subject is included to avoid false matches.
    """
    parts = [tender.title, tender.procedure]
    for lot in tender.lots:
        subject = lot.get("Предмет закупки")
        if subject:
            parts.append(str(subject))
    return normalize_text(" ".join(parts))


def _is_equipment_purchase(tender: Tender) -> bool:
    """Detect buying/repairing equipment instead of renting it with a crew."""
    title = normalize_text(tender.title)
    text = _subject_text(tender)
    if any(word in text for word in BULK_WORDS):
        return False
    if "аренд" in text or "экипаж" in text:
        return False
    # Путевые ЖД-работы («ремонт кранового пути», «рихтовка пути») — это работы
    # по рельсовому пути, а не покупка/ремонт техники. Не путать со словом «кран»,
    # которое встречается внутри «кранового пути».
    if _is_railway(tender):
        return False
    if REPAIR_EQUIPMENT_RE.search(title):
        return True
    if any(word in title for word in RENTAL_WORDS):
        return False
    first_words = title.split()[:3]
    return any(
        any(pattern.search(word) for pattern in EQUIPMENT_PATTERNS)
        for word in first_words
    )


def _is_non_profile_service(tender: Tender) -> bool:
    """Detect supervision, design, survey and similar services."""
    text = _subject_text(tender)
    return any(pattern.search(text) for pattern in NON_PROFILE_PATTERNS)


def _is_passenger_transport(tender: Tender) -> bool:
    """Detect passenger transport, including school runs described generically."""
    text = _subject_text(tender)
    if any(marker in text for marker in PASSENGER_MARKERS):
        return True
    if any(marker in text for marker in CARGO_MARKERS):
        return False
    return "транспортн" in text and any(
        marker in text for marker in PASSENGER_CONTEXT
    )


def _full_text(tender: Tender) -> str:
    """Title + procedure + lot values + detail text (lowercased)."""
    parts = [tender.title, tender.procedure, tender.detail_text]
    for lot in tender.lots:
        for value in lot.values():
            if value:
                parts.append(str(value))
    return normalize_text(" ".join(parts))


def _is_medical_equipment(tender: Tender, category: str = "") -> bool:
    """Deterministic cap: repair/service/supply of medical equipment.

    A tiny 7B model sometimes scores tender like 'ремонт медицинской техники'
    or 'лампа люминесцентная для медучреждения' as 10/10, confusing an
    equipment supplier with our works. These are clearly not our profile.
    """
    full = _full_text(tender)
    if not full:
        return False
    if any(marker in full for marker in _MEDICAL_TECH_MARKERS):
        return True
    # «медицинск» встречается в ремонте зданий медучреждений (наша работа);
    # реагируем только когда рядом явная техника/оборудование.
    if any(marker in full for marker in _MEDICAL_TECH_STRONG) and any(
        word in full for word in ("оборудован", "оборудование")
    ):
        return True
    return False


def _is_building_materials_supply(tender: Tender, category: str = "") -> bool:
    """Deterministic cap: supply of building materials/sanitary ware without works.

    We are a contractor, not a shop: supplying tiles, sanitary ware, lamps,
    paints or furniture without doing any work is not our profile. Only the
    procurement subject of each lot is checked (address and deadline fields
    contain boilerplate like 'Место выполнения работ' that would mask supply).
    """
    # Проверяем по лотам, но только поле «Предмет закупки» (без шаблонного
    # адреса/срока), и отбрасываем если в предмете есть слова работ/транспорта.
    lot_subjects = []
    for lot in tender.lots:
        subj = lot.get("Предмет закупки")
        if subj:
            lot_subjects.append(str(subj))
    subjects = " ".join(lot_subjects).lower()
    title_cat = " ".join(filter(None, [tender.title, category])).lower()
    # Песок, щебень, гравий, ПГС, грунт, керамзит, отсев и ЖБИ мы доставляем
    # своей техникой — это профиль, а не «магазин».
    if any(
        marker in f"{subjects} {title_cat}"
        for marker in _PROFILE_LOOSE_MATERIALS
    ):
        return False
    if any(marker in subjects for marker in _SUPPLY_OF_BUILDING_MATERIALS):
        if not any(
            word in f"{tender.title or ''} {subjects}".lower()
            for word in _SUPPLY_WORK_WORDS
        ):
            return True
    # Fallback по названию + категории ИИ (без типовых лот-шаблонов).
    if any(marker in title_cat for marker in _SUPPLY_OF_BUILDING_MATERIALS):
        if not any(word in title_cat for word in _SUPPLY_WORK_WORDS):
            return True
    return False


def apply_guardrails(tender: Tender, analysis: Analysis) -> Analysis:
    """Enforce hard company rules that a small local model may ignore.

    The model is good at semantic matching but inconsistent with strict
    geography and mismatch rules. These deterministic caps protect report
    quality without hiding the model's reasoning.
    """
    score = analysis.score
    relevant = analysis.relevant
    notes: list[str] = []
    region = _region_status(tender)
    railway = _is_railway(tender)
    non_profile = _is_non_profile_service(tender)
    passenger = _is_passenger_transport(tender)
    equipment = _is_equipment_purchase(tender)
    medical = _is_medical_equipment(tender, analysis.category)
    supply = _is_building_materials_supply(tender, analysis.category)
    railway_supply = _is_railway_material_supply(tender)
    hard_capped = (
        non_profile or passenger or equipment or medical or supply or railway_supply
    )

    if medical or supply or railway_supply:
        # Очевидные поставки медтехники/стройматериалов-сантехники/ЖД-материалов
        # без работ — это не наш профиль (мы подрядчик, не магазин). Модель может
        # давать по ним 10: жёстко режем, но не до нуля, чтобы причина осталась
        # видна.
        if score > 2:
            score = 2
            relevant = False
            if medical:
                note = "медицинская техника — не профиль"
            elif railway_supply:
                note = "ЖД-материалы/запчасти без работ — не профиль"
            else:
                note = "поставка стройматериалов/сантехники без работ — не профиль"
            notes.append(note)

    if not railway and region == "other" and score > 5:
        score = 5
        relevant = False
        notes.append("регион вне Витебской области")

    if not railway and region == "unknown" and score > 6:
        score = 6
        relevant = score >= 6
        notes.append("география не подтверждена")

    if non_profile and score > 5:
        score = 5
        relevant = False
        notes.append("услуга вне профиля (надзор/проектирование/изыскания)")

    if passenger and score > 5:
        score = 5
        relevant = False
        notes.append("пассажирские перевозки вне профиля")

    if equipment and score > 5:
        score = 5
        relevant = False
        notes.append("покупка/ремонт техники, а не аренда с экипажем")

    reason_text = normalize_text(analysis.reason)
    mismatch_capped = False
    if score >= 6 and any(marker in reason_text for marker in MISMATCH_REASON_MARKERS):
        score = 5
        relevant = False
        mismatch_capped = True
        notes.append("причина указывает на несоответствие профилю")

    if railway and score <= 5 and not mismatch_capped and not hard_capped:
        geography_penalty = any(
            marker in reason_text for marker in GEOGRAPHY_PENALTY_MARKERS
        )
        not_railway = any(
            marker in reason_text
            for marker in (
                "не является железнодорож",
                "не железнодорож",
                "не относится к железнодорож",
            )
        )
        if geography_penalty and not not_railway:
            score = 7
            relevant = True
            notes.append("ЖД-работы рассматриваются по всей Беларуси")

    if railway and score == 5 and not mismatch_capped and not hard_capped:
        # ЖД-лот, который модель оценила как 5 без явного «не профиль»:
        # показать как «требует проверки» (6), а не прятать. Это покрывает
        # путевые работы типа «ремонт кранового пути», «рихтовка пути»,
        # где техника не упомянута явно.
        score = 6
        relevant = True
        notes.append("ЖД-работа с неопределённостью — проверить вручную")

    reason = analysis.reason
    if notes:
        reason = (reason + " [Автоограничение: " + "; ".join(notes) + "]")[:600]

    return Analysis(
        score=score,
        relevant=relevant,
        category=analysis.category,
        reason=reason,
        signals=analysis.signals,
        model=analysis.model,
        criteria_hash=analysis.criteria_hash,
        guardrails_version=analysis.guardrails_version,
        error=analysis.error,
        analyzed_at=analysis.analyzed_at,
    )


def prefilter(
    tender: Tender,
    config: Config,
    *,
    check_status: bool = True,
    check_expiry: bool = True,
) -> tuple[bool, str]:
    """Cheap local filter for obviously unsuitable or expired tenders.

    ``check_status`` and ``check_expiry`` default to the production behavior.
    The goldset evaluation turns them off to measure relevance, but negative
    keywords are always applied.
    """
    if not config.prefilter_enabled:
        return False, ""

    if check_status:
        status = normalize_text(tender.status)
        for bad_status in config.skip_status_keywords:
            if normalize_text(bad_status) in status:
                return True, f"статус «{tender.status}»"

    if check_expiry and is_expired(tender.deadline):
        return True, f"срок подачи истёк ({tender.deadline})"

    text = " ".join([tender.title, tender.procedure])
    negative_hits = contains_any(text, config.negative_keywords)
    if negative_hits:
        positive_hits = contains_any(text, config.positive_keywords)
        if not positive_hits:
            return True, "исключено предфильтром: " + ", ".join(negative_hits[:3])
    return False, ""


def normalize_analysis(data: dict, model: str) -> Analysis:
    score = data.get("score", 0)
    try:
        score = int(score)
    except (TypeError, ValueError):
        score = 0
    score = max(0, min(10, score))

    relevant = bool(data.get("relevant", score >= 6))
    category = str(data.get("category", "")).strip()[:120]
    reason = str(data.get("reason", "")).strip()[:600]

    signals_raw = data.get("signals", [])
    if isinstance(signals_raw, str):
        signals_raw = [signals_raw]
    signals: list[str] = []
    if isinstance(signals_raw, list):
        for item in signals_raw[:8]:
            text = str(item).strip()
            if text:
                signals.append(text[:120])

    return Analysis(
        score=score,
        relevant=relevant,
        category=category,
        reason=reason,
        signals=signals,
        model=model,
    )


class TenderAnalyzer:
    def __init__(self, ollama: OllamaClient, config: Config, criteria: str):
        self.ollama = ollama
        self.config = config
        self.system_prompt = build_system_prompt(criteria)
        self.criteria_hash = compute_criteria_hash(criteria)

    def analyze(self, tender: Tender, include_detail: bool = True) -> Analysis:
        user_prompt = build_user_prompt(tender, include_detail=include_detail)
        try:
            data = self.ollama.chat_json(self.system_prompt, user_prompt)
            analysis = normalize_analysis(data, self.config.ollama_model)
            analysis = apply_guardrails(tender, analysis)
        except (OllamaError, ValueError, KeyError, TypeError) as exc:
            log.error("Не удалось проанализировать %s: %s", tender.external_id, exc)
            analysis = Analysis(
                score=0,
                relevant=False,
                category="Ошибка ИИ",
                reason=str(exc)[:600],
                model=self.config.ollama_model,
                error=str(exc),
            )
        analysis.criteria_hash = self.criteria_hash
        analysis.guardrails_version = GUARDRAILS_VERSION
        analysis.analyzed_at = now_iso()
        return analysis
