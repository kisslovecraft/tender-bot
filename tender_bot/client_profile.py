"""Per-client branding and geography for a sellable installation.

The bot started as one company's tool: «ООО «АЛДЕН-КОРП» and Vitebsk were
written into the model prompts and reports. A customer installation must be
able to say who it works for without editing Python files, so those strings
now come from ``config/client.json`` (or ``CLIENT_PROFILE``).

The defaults keep the current production installation working unchanged.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, fields
from pathlib import Path

DEFAULT_COMPANY = "ООО «АЛДЕН-КОРП»"
DEFAULT_CITY = "Витебск"
DEFAULT_CITY_GENITIVE = "Витебска"
DEFAULT_CITY_PREPOSITIONAL = "Витебске"
DEFAULT_DISTRICT = "Витебский"
DEFAULT_DISTRICT_ADJECTIVE = "Витебский"
DEFAULT_DISTRICT_GENITIVE = "Витебского"
DEFAULT_REGION = "Витебская область"
DEFAULT_REGION_GENITIVE = "Витебской области"

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROFILE_PATH = REPO_ROOT / "config" / "client.json"


def _as_text(value) -> str:
    return str(value).strip() if value is not None else ""


@dataclass(frozen=True)
class ClientProfile:
    """Who the digest and the model prompts work for."""

    company: str = DEFAULT_COMPANY
    city: str = DEFAULT_CITY
    city_genitive: str = DEFAULT_CITY_GENITIVE
    city_prepositional: str = DEFAULT_CITY_PREPOSITIONAL
    district: str = DEFAULT_DISTRICT
    district_adjective: str = DEFAULT_DISTRICT_ADJECTIVE
    district_genitive: str = DEFAULT_DISTRICT_GENITIVE
    region: str = DEFAULT_REGION
    region_genitive: str = DEFAULT_REGION_GENITIVE
    product_name: str = "TenderBot"
    digest_title: str = "Тендеры"
    price_region: str = DEFAULT_REGION
    price_region_genitive: str = DEFAULT_REGION_GENITIVE
    # Business profile for the quick AI classifier. Empty keeps the built-in
    # construction profile (the current installation). A customer installation
    # fills it via --init-client so the prompt describes *its* equipment.
    scope_profile: str = ""
    scope_exclusions: str = ""
    railway_works: bool = True

    @classmethod
    def load(cls, path: Path | str | None = None) -> "ClientProfile":
        """Read the profile, falling back to the current company defaults."""
        values: dict[str, object] = {}
        profile_path = _profile_path(path)
        if profile_path is not None and profile_path.exists():
            try:
                raw = json.loads(profile_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for field_ in fields(cls):
                        value = raw.get(field_.name)
                        if field_.name == "railway_works" and value is not None:
                            if isinstance(value, bool):
                                values[field_.name] = value
                            else:
                                values[field_.name] = (
                                    str(value).strip().lower()
                                    not in ("0", "false", "no", "нет")
                                )
                            continue
                        text = _as_text(value)
                        if text:
                            values[field_.name] = text
            except (OSError, ValueError):
                values = {}
        for field_, env_name in (
            ("company", "CLIENT_COMPANY"),
            ("city", "CLIENT_CITY"),
            ("district", "CLIENT_DISTRICT"),
            ("region", "CLIENT_REGION"),
            ("product_name", "PRODUCT_NAME"),
        ):
            env_value = os.getenv(env_name, "").strip()
            if env_value:
                values[field_] = env_value
        return cls(**values)

    def localize(self, text: str, *, prices: bool = False) -> str:
        """Replace the built-in company and Vitebsk wording with this client.

        ``prices=True`` swaps only the price benchmark region (the estimator
        may quote prices for a wider area than the working zone).
        """
        if not text:
            return text
        region = self.price_region if prices else self.region
        region_genitive = (
            self.price_region_genitive if prices else self.region_genitive
        )
        replacements = (
            (DEFAULT_COMPANY, self.company),
            ("АЛДЕН-КОРП", self.company.removeprefix("ООО ").strip(" «»")),
            (DEFAULT_REGION_GENITIVE, region_genitive),
            (DEFAULT_REGION, region),
            (DEFAULT_DISTRICT_GENITIVE, self.district_genitive),
            (f"{DEFAULT_DISTRICT_ADJECTIVE} район", f"{self.district_adjective} район"),
            (DEFAULT_CITY_PREPOSITIONAL, self.city_prepositional),
            (DEFAULT_CITY_GENITIVE, self.city_genitive),
            (DEFAULT_CITY, self.city),
        )
        result = text
        for old, new in replacements:
            if old and new and old != new:
                result = result.replace(old, new)
        return result


def _profile_path(path: Path | str | None) -> Path | None:
    if path:
        return Path(path)
    env_path = os.getenv("CLIENT_PROFILE", "").strip()
    if env_path:
        return Path(env_path)
    return DEFAULT_PROFILE_PATH


def client_profile(path: Path | str | None = None) -> ClientProfile:
    """Convenience accessor used at call time, not at import time."""
    return ClientProfile.load(path)
