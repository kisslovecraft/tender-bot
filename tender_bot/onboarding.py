"""First-run setup for a customer installation.

``python run.py --init-client`` asks for the company, its working area and its
profile codes, then writes ``config/client.json`` (branding/geography) and
``config/gate.json`` (deterministic filter). Nothing here touches Telegram
tokens: secrets stay in ``config.env``.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from .client_profile import ClientProfile
from .gate import DEFAULT_BLACKLIST, DEFAULT_INDUSTRY_STEMS, DEFAULT_PROFILE_KEYWORDS

BELARUS_REGIONS = (
    "Брестская область",
    "Витебская область",
    "Гомельская область",
    "Гродненская область",
    "Минская область",
    "Могилевская область",
)

DEFAULT_OKRB = ("41", "42", "43", "49.41")

DEFAULT_SCOPE_PROFILE = (
    "Строительная компания: текущий ремонт и строительство зданий (кровля, "
    "фасады, отделка, кладка, монолит, фундаменты, инженерные сети), "
    "электромонтаж, сантехника, благоустройство. Своя техника: самосвал, "
    "мини-экскаватор, манипулятор, мелкая техника. Перевозка песка, щебня, "
    "ПГС, грунта, ЖБИ."
)


def naive_city_forms(city: str) -> tuple[str, str]:
    """Genitive and prepositional forms good enough for the prompt text."""
    city = city.strip()
    if not city:
        return "", ""
    if city.endswith("ь"):
        return city[:-1] + "я", city[:-1] + "е"
    if city.endswith("а"):
        stem = city[:-1]
        ending = "и" if stem.endswith(("ж", "ш", "ч", "щ", "ц", "к", "г", "х")) else "ы"
        return stem + ending, stem + "е"
    if city.endswith("я"):
        return city[:-1] + "и", city[:-1] + "е"
    return city + "а", city + "е"


def naive_adjective_genitive(adjective: str) -> str:
    adjective = adjective.strip()
    if adjective.endswith("ий"):
        return adjective[:-2] + "ого"
    if adjective.endswith("ый"):
        return adjective[:-2] + "ого"
    return adjective


def naive_region_genitive(region: str) -> str:
    region = region.strip()
    if region.endswith("ая область"):
        return region[: -len("ая область")] + "ой области"
    if region.endswith("ая"):
        return region[:-2] + "ой"
    return region


def build_client_profile(
    *,
    company: str,
    city: str,
    district: str,
    region: str,
    product_name: str = "TenderBot",
    digest_title: str = "Тендеры",
    city_genitive: str = "",
    city_prepositional: str = "",
    district_genitive: str = "",
    region_genitive: str = "",
    price_region: str = "",
    scope_profile: str = "",
    scope_exclusions: str = "",
    railway_works: bool = True,
) -> ClientProfile:
    generated_genitive, generated_prepositional = naive_city_forms(city)
    district_adjective = district.strip()
    profile_region = region.strip()
    return ClientProfile(
        company=company.strip(),
        city=city.strip(),
        city_genitive=city_genitive.strip() or generated_genitive,
        city_prepositional=(
            city_prepositional.strip() or generated_prepositional
        ),
        district=district_adjective,
        district_adjective=district_adjective,
        district_genitive=(
            district_genitive.strip()
            or naive_adjective_genitive(district_adjective)
        ),
        region=profile_region,
        region_genitive=(
            region_genitive.strip() or naive_region_genitive(profile_region)
        ),
        product_name=product_name.strip() or "TenderBot",
        digest_title=digest_title.strip() or "Тендеры",
        price_region=(price_region.strip() or profile_region),
        price_region_genitive=(
            naive_region_genitive(price_region.strip() or profile_region)
        ),
        scope_profile=scope_profile.strip(),
        scope_exclusions=scope_exclusions.strip(),
        railway_works=railway_works,
    )


def build_gate_rules(
    profile: ClientProfile,
    *,
    places: list[str] | None = None,
    far_places: list[str] | None = None,
    okrb_prefixes: list[str] | None = None,
    industry_stems: list[str] | None = None,
    profile_keywords: list[str] | None = None,
    blacklist: list[str] | None = None,
    min_days_left: int = 3,
) -> dict:
    """A starting ``gate.json``: the working city/district, no Vitebsk left."""
    zone = [item.strip() for item in (places or []) if item.strip()]
    if not zone:
        zone = [profile.city]
    other_regions = [
        region for region in BELARUS_REGIONS if region != profile.region
    ]
    return {
        "_comment": (
            "Правила шлюза созданы --init-client. Проверьте ОКРБ, ключевые "
            "слова и список городов вне зоны под профиль компании."
        ),
        "min_days_left": int(min_days_left),
        "places": zone,
        "allowed_district_stems": [profile.district] if profile.district else [],
        "far_places": [
            item.strip() for item in (far_places or []) if item.strip()
        ],
        "other_regions": other_regions,
        "okrb_prefixes": okrb_prefixes or list(DEFAULT_OKRB),
        "industry_stems": industry_stems or list(DEFAULT_INDUSTRY_STEMS),
        "profile_keywords": profile_keywords or list(DEFAULT_PROFILE_KEYWORDS),
        "blacklist": blacklist or list(DEFAULT_BLACKLIST),
    }


def write_client_files(
    profile: ClientProfile,
    gate_rules: dict,
    *,
    config_dir: Path,
) -> tuple[Path, Path]:
    config_dir.mkdir(parents=True, exist_ok=True)
    client_path = config_dir / "client.json"
    gate_path = config_dir / "gate.json"
    client_path.write_text(
        json.dumps(asdict(profile), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    gate_path.write_text(
        json.dumps(gate_rules, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return client_path, gate_path


def parse_csv(value: str) -> list[str]:
    return [item.strip() for item in value.replace(";", ",").split(",") if item.strip()]


def describe_hardware(ram_gb: float, gpu: str, vram_gb: float) -> list[str]:
    """Plain-language verdict about the deep-review mode this machine can run."""
    lines = [
        f"  RAM: {ram_gb:.0f} ГБ" if ram_gb else "  RAM: не определена",
        f"  GPU: {gpu}, {vram_gb:.0f} ГБ VRAM" if gpu else "  GPU: NVIDIA не найден",
    ]
    if vram_gb >= 8 or ram_gb >= 32:
        lines.append("  Глубокий разбор: Qwen4 — качественный режим доступен.")
    else:
        lines.append(
            "  [!] Для Qwen4 нужно 8+ ГБ VRAM или 32 ГБ RAM. "
            "Без этого разбор будет очень медленным."
        )
        lines.append(
            "      Варианты: только Gemma (быстро, грубее) или облачный "
            "OpenAI-совместимый endpoint."
        )
    return lines


def update_env_file(path: Path, values: dict[str, str]) -> None:
    """Set keys in config.env without touching unrelated settings or secrets."""
    path = Path(path)
    if not path.exists():
        return
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    seen: set[str] = set()
    output: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip()
        if key in values:
            output.append(f"{key}={values[key]}")
            seen.add(key)
        else:
            output.append(line)
    for key, value in values.items():
        if key not in seen:
            output.append(f"{key}={value}")
    path.write_text("\n".join(output) + "\n", encoding="utf-8-sig")
