"""Issue and inspect offline TenderBot licenses (seller-side tool).

Examples::

    python tools/make_license.py --init-keys
    python tools/make_license.py --company "ООО Ромашка" --machine 1A2B3C4D5E6F7788 --months 12 --out license.key
    python tools/make_license.py --inspect license.key

The private key never ships with the product: keep ``license_private.pem``
outside the repository and back it up. If it is lost, a new keypair must be
generated and every customer needs a new license.
"""

from __future__ import annotations

import argparse
import calendar
import hashlib
import os
import secrets
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tender_bot import __version__
from tender_bot.licensing import (
    PUBLIC_KEY_PATH,
    LicenseError,
    LicenseInfo,
    machine_id,
    sign_license,
    verify_license,
)

DEFAULT_PRIVATE_KEY = Path("license_private.pem")


def add_months(start: date, months: int) -> date:
    year = start.year + (start.month - 1 + months) // 12
    month = (start.month - 1 + months) % 12 + 1
    day = min(start.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _write_keys(private_path: Path, public_path: Path, force: bool) -> None:
    if private_path.exists() and not force:
        raise SystemExit(
            f"{private_path} уже существует. Укажите другой путь или --force."
        )
    key = Ed25519PrivateKey.generate()
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    private_path.write_bytes(private_pem)
    public_path.parent.mkdir(parents=True, exist_ok=True)
    public_path.write_bytes(public_pem)
    fingerprint = hashlib.sha256(public_pem).hexdigest()[:16].upper()
    print(f"Приватный ключ: {private_path.resolve()}")
    print(f"Публичный ключ: {public_path.resolve()}")
    print(f"Отпечаток: {fingerprint}")
    print()
    print("Сохраните приватный ключ в надёжном месте и не коммитьте его.")
    print("Потеря ключа = новые лицензии для всех клиентов.")


def _build(args) -> LicenseInfo:
    issued = date.fromisoformat(args.issued) if args.issued else date.today()
    if args.months and args.days:
        raise SystemExit("Укажите либо --months, либо --days, не оба.")
    if args.days:
        expires = issued + timedelta(days=args.days)
    else:
        expires = add_months(issued, args.months or 12)
    machine = "" if args.any_machine else (args.machine or "").strip().upper()
    if not machine and not args.any_machine:
        raise SystemExit(
            "Укажите --machine <ID> или --any-machine. "
            "ID клиент видит в выводе `run.py --license`."
        )
    license_id = args.license_id or (
        f"TB-{issued.year}-{secrets.token_hex(3).upper()}"
    )
    return LicenseInfo(
        company=args.company or "",
        machine=machine,
        issued=issued.isoformat(),
        expires=expires.isoformat(),
        edition=args.edition,
        license_id=license_id,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=f"Генератор лицензий TenderBot {__version__}"
    )
    parser.add_argument("--init-keys", action="store_true", help="создать пару ключей")
    parser.add_argument(
        "--private-key",
        default=os.getenv("TENDERBOT_LICENSE_PRIVATE_KEY", str(DEFAULT_PRIVATE_KEY)),
    )
    parser.add_argument("--public-key", default=str(PUBLIC_KEY_PATH))
    parser.add_argument("--force", action="store_true", help="перезаписать ключи")
    parser.add_argument("--company", default="", help="название клиента")
    parser.add_argument("--machine", default="", help="ID компьютера клиента")
    parser.add_argument("--any-machine", action="store_true", help="без привязки к ПК")
    parser.add_argument("--months", type=int, default=12, help="срок, месяцев")
    parser.add_argument("--days", type=int, default=0, help="срок, дней")
    parser.add_argument("--issued", default="", help="дата выдачи YYYY-MM-DD")
    parser.add_argument("--edition", default="standard", help="редакция")
    parser.add_argument("--license-id", default="", help="номер лицензии")
    parser.add_argument("--out", default="license.key", help="куда сохранить ключ")
    parser.add_argument("--inspect", default="", help="проверить файл лицензии")
    parser.add_argument(
        "--machine-id", action="store_true", help="показать ID этого компьютера"
    )
    args = parser.parse_args(argv)

    if args.init_keys:
        _write_keys(Path(args.private_key), Path(args.public_key), args.force)
        return 0

    if args.machine_id:
        print(machine_id())
        return 0

    if args.inspect:
        try:
            token = Path(args.inspect).read_text(encoding="utf-8")
            info = verify_license(token, Path(args.public_key).read_bytes())
        except (OSError, LicenseError) as exc:
            print(f"Ошибка: {exc}")
            return 2
        print(f"Компания: {info.company or '—'}")
        print(f"Компьютер: {info.machine or 'любой'}")
        print(f"Выдана: {info.issued}")
        print(f"Действует до: {info.expires or 'бессрочно'}")
        print(f"Редакция: {info.edition}")
        print(f"Номер: {info.license_id or '—'}")
        print(f"Осталось дней: {info.days_left if info.days_left is not None else '—'}")
        print("Статус: " + ("истекла" if info.expired else "действует"))
        return 0 if not info.expired else 3

    private_path = Path(args.private_key)
    try:
        private_pem = private_path.read_bytes()
    except OSError as exc:
        raise SystemExit(
            f"Нет приватного ключа {private_path}. Сначала --init-keys."
        ) from exc
    info = _build(args)
    token = sign_license(info, private_pem)
    out = Path(args.out)
    out.write_text(token + "\n", encoding="utf-8")
    print(f"Лицензия: {out.resolve()}")
    print(f"Компания: {info.company or '—'}")
    print(f"Компьютер: {info.machine or 'любой'}")
    print(f"Действует до: {info.expires}")
    print(f"Номер: {info.license_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
