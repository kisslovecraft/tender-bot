"""Issue a signed control list (pause a license or a machine).

Examples::

    python tools/make_control.py --mode suspended --suspend-license TB-2026-ABC123 --message "Не оплачен счёт №12"
    python tools/make_control.py --mode active
    python tools/make_control.py --inspect control.json

Upload ``control.json`` next to ``version.json``; clients check it before every
scheduled task and cache the result for ``grace_days``.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tender_bot.control import ControlError, verify_control
from tender_bot.updates import sign_manifest

DEFAULT_PRIVATE_KEY = ROOT / "license_private.pem"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Подписанный список приостановки TenderBot"
    )
    parser.add_argument(
        "--mode",
        choices=("active", "read_only", "suspended"),
        default="active",
        help="active — всё работает; read_only — без AI; suspended — всё остановлено",
    )
    parser.add_argument("--message", default="", help="текст для клиента")
    parser.add_argument(
        "--suspend-license",
        action="append",
        default=[],
        metavar="ID",
        help="номер лицензии (можно повторять)",
    )
    parser.add_argument(
        "--suspend-machine",
        action="append",
        default=[],
        metavar="ID",
        help="ID компьютера (можно повторять)",
    )
    parser.add_argument("--grace-days", type=int, default=14)
    parser.add_argument(
        "--private-key", default=str(DEFAULT_PRIVATE_KEY), help="ключ подписи"
    )
    parser.add_argument("--out", default="control.json", help="куда сохранить")
    parser.add_argument("--inspect", default="", help="проверить файл")
    args = parser.parse_args(argv)

    if args.inspect:
        try:
            document = json.loads(Path(args.inspect).read_text(encoding="utf-8"))
            payload = verify_control(document)
        except (OSError, ValueError, ControlError) as exc:
            print(f"Ошибка: {exc}")
            return 2
        print(f"Режим: {payload.get('mode')}")
        print(f"Обновлено: {payload.get('updated_at', '—')}")
        print(f"Сообщение: {payload.get('message') or '—'}")
        print(
            "Лицензии: "
            + (", ".join(payload.get("suspended_licenses", [])) or "нет")
        )
        print(
            "Компьютеры: "
            + (", ".join(payload.get("suspended_machines", [])) or "нет")
        )
        return 0

    private_key = Path(args.private_key)
    if not private_key.exists():
        raise SystemExit(f"Нет приватного ключа {private_key}")
    payload = {
        "version": 1,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "mode": args.mode,
        "message": args.message,
        "suspended_licenses": [
            item.strip().upper() for item in args.suspend_license if item.strip()
        ],
        "suspended_machines": [
            item.strip().upper() for item in args.suspend_machine if item.strip()
        ],
        "grace_days": max(1, int(args.grace_days)),
    }
    document = sign_manifest(payload, private_key.read_bytes())
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Список управления: {out.resolve()}")
    print(f"Режим: {args.mode}")
    if payload["suspended_licenses"]:
        print("Лицензии: " + ", ".join(payload["suspended_licenses"]))
    if payload["suspended_machines"]:
        print("Компьютеры: " + ", ".join(payload["suspended_machines"]))
    print()
    print("Загрузите файл рядом с version.json:")
    print("  https://<сайт>/<путь>/control.json")
    print("Клиенты берут адрес из CONTROL_URL или из UPDATE_URL (замена имени файла).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
