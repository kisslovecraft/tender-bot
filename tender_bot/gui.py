"""Tkinter setup wizard for a customer installation.

Covers what the CLI wizard does (company profile and gate rules) plus the parts
that are painful to edit by hand: Telegram token/chat/topics, the license key,
search API keys, the update URL, and one-click launchers for the native
installers. No extra dependencies: Tkinter ships with Windows Python.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import tkinter as tk
from dataclasses import replace
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .client_profile import client_profile
from .config import Config
from .licensing import (
    LicenseError,
    install_license,
    license_status,
)
from .onboarding import (
    BELARUS_REGIONS,
    DEFAULT_SCOPE_PROFILE,
    build_client_profile,
    build_gate_rules,
    parse_csv,
    update_env_file,
    write_client_files,
)
from .textutils import now_iso

log = logging.getLogger(__name__)


def gate_defaults(path: Path) -> dict:
    """Existing gate.json values, or an empty dict."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


class SetupWizard(tk.Tk):
    def __init__(self, config: Config):
        super().__init__()
        self.config = config
        self.root_dir = Path(config.root)
        self.title("TenderBot — настройка")
        self.geometry("920x820")
        self.minsize(780, 680)
        self._build()
        self._load_values()

    # -- layout ----------------------------------------------------------
    def _build(self) -> None:
        header = ttk.Frame(self, padding=(16, 12, 16, 4))
        header.pack(fill="x")
        ttk.Label(
            header,
            text="Настройка TenderBot",
            font=("Segoe UI", 16, "bold"),
        ).pack(side="left")
        ttk.Label(
            header,
            text="Заполните и нажмите «Сохранить»",
            foreground="#666",
        ).pack(side="left", padx=12)

        # Bottom bars first, so the notebook never pushes them off-screen.
        buttons = ttk.Frame(self, padding=(16, 0, 16, 12))
        buttons.pack(side="bottom", fill="x")
        ttk.Button(buttons, text="Сохранить", command=self.save).pack(side="left")
        ttk.Button(
            buttons, text="Проверить (--doctor)", command=self._run_doctor
        ).pack(side="left", padx=8)
        ttk.Button(buttons, text="Закрыть", command=self.destroy).pack(side="right")

        log_frame = ttk.LabelFrame(self, text="Журнал", padding=6)
        log_frame.pack(side="bottom", fill="x", padx=16, pady=(0, 8))
        self.log = tk.Text(log_frame, height=5, wrap="word", state="disabled")
        self.log.pack(fill="both", expand=True)

        self.notebook = ttk.Notebook(self)
        self.notebook.pack(side="top", fill="both", expand=True, padx=16, pady=8)
        self._build_company()
        self._build_telegram()
        self._build_model()
        self._build_license()
        self._build_search()
        self._build_updates()
        self._build_components()
        self._log(f"Папка: {self.root_dir}")

    def _entry(
        self, parent, row: int, label: str, *, width: int = 46, show: str = ""
    ) -> tk.StringVar:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=4)
        var = tk.StringVar()
        entry = ttk.Entry(parent, textvariable=var, width=width, show=show)
        entry.grid(row=row, column=1, sticky="we", pady=4, padx=(8, 0))
        return var

    def _build_company(self) -> None:
        frame = ttk.Frame(self.notebook, padding=12)
        frame.columnconfigure(1, weight=1)
        self.notebook.add(frame, text="Компания")

        self.company = self._entry(frame, 0, "Компания")
        self.city = self._entry(frame, 1, "Город")
        self.district = self._entry(frame, 2, "Район (прилагательное)")
        ttk.Label(frame, text="Область").grid(row=3, column=0, sticky="w", pady=4)
        self.region = tk.StringVar()
        ttk.Combobox(
            frame,
            textvariable=self.region,
            values=list(BELARUS_REGIONS),
            width=43,
        ).grid(row=3, column=1, sticky="we", pady=4, padx=(8, 0))
        self.region_id = self._entry(frame, 4, "ID региона на goszakupki.by")
        self.product = self._entry(frame, 5, "Название продукта")
        self.places = self._entry(frame, 6, "Рабочая зона (через запятую)")
        self.far_places = self._entry(frame, 7, "Города вне зоны (через запятую)")
        self.okrb = self._entry(frame, 8, "ОКРБ-префиксы (через запятую)")
        self.min_days = self._entry(frame, 9, "Минимум дней до подачи")

        self.railway = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            frame,
            text="ЖД-работы выполняем по всей Беларуси",
            variable=self.railway,
        ).grid(row=10, column=0, columnspan=2, sticky="w", pady=6)

        ttk.Label(frame, text="Профиль компании (техника, работы, материалы)").grid(
            row=11, column=0, columnspan=2, sticky="w", pady=(8, 2)
        )
        self.scope = tk.Text(frame, height=5, wrap="word")
        self.scope.grid(row=12, column=0, columnspan=2, sticky="we")
        self.exclusions = self._entry(frame, 13, "Что точно не наше")

    def _build_telegram(self) -> None:
        frame = ttk.Frame(self.notebook, padding=12)
        frame.columnconfigure(1, weight=1)
        self.notebook.add(frame, text="Telegram")

        self.token = self._entry(frame, 0, "Токен бота", show="*")
        self.chat_id = self._entry(frame, 1, "ID чата")
        self.topics = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            frame, text="Разделять по темам форума", variable=self.topics
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=4)
        self.thread_railway = self._entry(frame, 3, "Тема: железка")
        self.thread_construction = self._entry(frame, 4, "Тема: стройка")
        self.thread_equipment = self._entry(frame, 5, "Тема: техника")

        buttons = ttk.Frame(frame)
        buttons.grid(row=6, column=0, columnspan=2, sticky="w", pady=10)
        ttk.Button(buttons, text="Проверить токен", command=self._check_token).pack(
            side="left"
        )
        ttk.Button(
            buttons, text="Отправить тест", command=self._send_test
        ).pack(side="left", padx=8)

    def _build_model(self) -> None:
        frame = ttk.Frame(self.notebook, padding=12)
        frame.columnconfigure(1, weight=1)
        self.notebook.add(frame, text="Модель")

        self.model_mode = tk.StringVar(value="cloud")
        modes = ttk.Frame(frame)
        modes.grid(row=0, column=0, columnspan=2, sticky="w", pady=4)
        ttk.Radiobutton(
            modes,
            text="Облако (рекомендуется)",
            value="cloud",
            variable=self.model_mode,
            command=self._toggle_model_fields,
        ).pack(side="left")
        ttk.Radiobutton(
            modes,
            text="Локальный модуль (отдельно)",
            value="local",
            variable=self.model_mode,
            command=self._toggle_model_fields,
        ).pack(side="left", padx=12)

        self.local_url = self._entry(frame, 1, "Локальный DEEP_AI_URL")
        self.cloud_url = self._entry(frame, 2, "Облачный URL (без /v1)")
        self.cloud_key = self._entry(frame, 3, "Ключ облака", show="*")
        self.cloud_model = self._entry(frame, 4, "Имя модели в облаке")
        self.model_check = ttk.Button(
            frame, text="Проверить endpoint", command=self._check_model
        )
        self.model_check.grid(row=5, column=0, sticky="w", pady=10)
        self._cloud_widgets = [
            frame.grid_slaves(row=row, column=1)[0] for row in (2, 3, 4)
        ] + [self.model_check]

        ttk.Label(
            frame,
            text=(
                "Облако — основной режим: укажите URL, ключ и имя модели, "
                "локальный сервер не запускается. Локальный модуль продаётся "
                "отдельно и включается через local_model\\install.bat; ему нужно "
                "8+ ГБ VRAM или 32 ГБ RAM. В локальном режиме данные не уходят "
                "с компьютера."
            ),
            wraplength=640,
            foreground="#555",
        ).grid(row=6, column=0, columnspan=2, sticky="w", pady=6)

    def _toggle_model_fields(self) -> None:
        cloud = self.model_mode.get() == "cloud"
        state = "normal" if cloud else "disabled"
        for widget in getattr(self, "_cloud_widgets", []):
            try:
                widget.configure(state=state)
            except tk.TclError:
                pass

    def _build_license(self) -> None:
        frame = ttk.Frame(self.notebook, padding=12)
        frame.columnconfigure(1, weight=1)
        self.notebook.add(frame, text="Лицензия")

        self.license_status = tk.StringVar(value="—")
        ttk.Label(frame, text="Статус").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Label(
            frame, textvariable=self.license_status, font=("Segoe UI", 10, "bold")
        ).grid(row=0, column=1, sticky="w", padx=8)

        self.machine = self._entry(frame, 1, "ID компьютера")
        ttk.Button(frame, text="Копировать ID", command=self._copy_machine).grid(
            row=1, column=2, padx=6
        )
        ttk.Button(
            frame, text="Установить ключ…", command=self._install_key
        ).grid(row=2, column=0, sticky="w", pady=10)
        ttk.Label(
            frame,
            text=(
                "Ключ выдаёт продавец на этот ID. Без ключа 14 дней работает "
                "пробный период, затем глубокий разбор приостанавливается; "
                "сбор и дайджест продолжают работать."
            ),
            wraplength=620,
            foreground="#555",
        ).grid(row=3, column=0, columnspan=3, sticky="w", pady=8)

    def _build_search(self) -> None:
        frame = ttk.Frame(self.notebook, padding=12)
        frame.columnconfigure(1, weight=1)
        self.notebook.add(frame, text="Поиск цен")

        self.search_enabled = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            frame,
            text="Искать цены в интернете, если каталог и поставщики не дали",
            variable=self.search_enabled,
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=4)
        self.serper = self._entry(frame, 1, "Serper API key", show="*")
        self.serpapi = self._entry(frame, 2, "SerpApi key", show="*")
        self.yandex_key = self._entry(frame, 3, "Yandex Search API key", show="*")
        self.yandex_folder = self._entry(frame, 4, "Yandex folder id")
        ttk.Button(frame, text="Проверить поиск", command=self._check_search).grid(
            row=5, column=0, sticky="w", pady=10
        )

    def _build_updates(self) -> None:
        frame = ttk.Frame(self.notebook, padding=12)
        frame.columnconfigure(1, weight=1)
        self.notebook.add(frame, text="Обновления")

        self.update_url = self._entry(frame, 0, "UPDATE_URL (version.json)")
        self.update_minutes = self._entry(frame, 1, "Проверять не чаще, минут")
        buttons = ttk.Frame(frame)
        buttons.grid(row=2, column=0, columnspan=2, sticky="w", pady=10)
        ttk.Button(
            buttons, text="Проверить обновления", command=self._check_update
        ).pack(side="left")
        ttk.Button(
            buttons, text="Открыть update.bat", command=lambda: self._launch("update.bat")
        ).pack(side="left", padx=8)
        ttk.Label(
            frame,
            text=(
                "Перед каждой задачей бот сам проверяет обновление; "
                "update.bat останавливает задачи, ставит версию и запускает их."
            ),
            wraplength=620,
            foreground="#555",
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=6)

    def _build_components(self) -> None:
        frame = ttk.Frame(self.notebook, padding=12)
        self.notebook.add(frame, text="Компоненты")

        ttk.Label(
            frame,
            text="Эти шаги открывают консоль и выполняются отдельно.",
        ).pack(anchor="w", pady=(0, 8))
        grid = ttk.Frame(frame)
        grid.pack(anchor="w")
        for index, (label, target) in enumerate(
            (
                ("llama.cpp / VCRedist", "install_llama.bat"),
                ("Модели: Gemma", "install_models.bat"),
                ("Модели: Gemma + Qwen", "install_models.bat -WithQwen"),
                ("Задачи Windows", "install_v2_tasks.bat"),
                ("Проверка --check", "__check__"),
            )
        ):
            ttk.Button(
                grid,
                text=label,
                width=26,
                command=lambda t=target: self._launch(t),
            ).grid(
                row=index // 2, column=index % 2, sticky="w", padx=4, pady=4
            )
        ttk.Button(frame, text="Открыть папку логов", command=self._open_logs).pack(
            anchor="w", pady=10
        )

    # -- data ------------------------------------------------------------
    def _load_values(self) -> None:
        profile = client_profile()
        gate = gate_defaults(self.root_dir / "config" / "gate.json")
        self.company.set(profile.company)
        self.city.set(profile.city)
        self.district.set(profile.district_adjective)
        self.region.set(profile.region or BELARUS_REGIONS[0])
        self.region_id.set(str(self.config.vitebsk_region_id))
        self.product.set(profile.product_name)
        self.places.set(", ".join(str(item) for item in gate.get("places", [])))
        self.far_places.set(
            ", ".join(str(item) for item in gate.get("far_places", []))
        )
        self.okrb.set(
            ", ".join(str(item) for item in gate.get("okrb_prefixes", []))
        )
        self.min_days.set(str(gate.get("min_days_left", 3)))
        self.railway.set(bool(profile.railway_works))
        self.scope.delete("1.0", "end")
        self.scope.insert("1.0", profile.scope_profile or DEFAULT_SCOPE_PROFILE)
        self.exclusions.set(profile.scope_exclusions)

        self.token.set(self.config.telegram_bot_token)
        self.chat_id.set(self.config.telegram_chat_id)
        self.topics.set(self.config.telegram_topics_enabled)
        self.thread_railway.set(str(self.config.telegram_thread_railway or ""))
        self.thread_construction.set(
            str(self.config.telegram_thread_construction or "")
        )
        self.thread_equipment.set(
            str(self.config.telegram_thread_equipment or "")
        )

        self.search_enabled.set(self.config.search_web)
        self.serper.set(self.config.serper_api_key)
        self.serpapi.set(self.config.serpapi_key)
        self.yandex_key.set(self.config.yandex_search_api_key)
        self.yandex_folder.set(self.config.yandex_search_folder_id)
        self.update_url.set(self.config.update_url)
        self.update_minutes.set(str(self.config.update_check_minutes))

        current_url = (self.config.deep_ai_url or "").strip()
        cloud = self.config.effective_model_mode == "cloud"
        self.model_mode.set("cloud" if cloud else "local")
        self.local_url.set(
            "" if cloud else (current_url or "http://127.0.0.1:8081")
        )
        self.cloud_url.set(current_url if cloud else "")
        self.cloud_key.set(self.config.deep_ai_key)
        self.cloud_model.set(self.config.deep_model_name)
        self._toggle_model_fields()

        status = license_status(self.config)
        self.machine.set(status.machine)
        self.license_status.set(status.message)

    @staticmethod
    def _to_int(value: str, default: int = 0) -> int:
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return default

    def _save_values(self) -> bool:
        company = self.company.get().strip()
        city = self.city.get().strip()
        if not company or not city:
            messagebox.showerror("Настройка", "Заполните компанию и город.")
            return False
        profile = build_client_profile(
            company=company,
            city=city,
            district=self.district.get().strip(),
            region=self.region.get().strip(),
            product_name=self.product.get().strip() or "TenderBot",
            scope_profile=self.scope.get("1.0", "end").strip(),
            scope_exclusions=self.exclusions.get().strip(),
            railway_works=bool(self.railway.get()),
        )
        try:
            min_days = int(self.min_days.get().strip() or "3")
        except ValueError:
            min_days = 3
        rules = build_gate_rules(
            profile,
            places=parse_csv(self.places.get()),
            far_places=parse_csv(self.far_places.get()),
            okrb_prefixes=parse_csv(self.okrb.get()),
            min_days_left=min_days,
        )
        existing = gate_defaults(self.root_dir / "config" / "gate.json")
        for key in ("industry_stems", "profile_keywords", "blacklist"):
            if existing.get(key):
                rules[key] = existing[key]
        write_client_files(
            profile, rules, config_dir=self.root_dir / "config"
        )

        token = self.token.get().strip()
        chat_id = self.chat_id.get().strip()
        values = {
            "REGION_ID": self.region_id.get().strip() or "2",
            "VITEBSK_REGION_ID": self.region_id.get().strip() or "2",
            "REGION_NAME": self.region.get().strip(),
            "TELEGRAM_BOT_TOKEN": token,
            "TELEGRAM_CHAT_ID": chat_id,
            "TELEGRAM_ENABLED": "true" if token and chat_id else "false",
            "TELEGRAM_TOPICS_ENABLED": "true" if self.topics.get() else "false",
            "TELEGRAM_THREAD_RAILWAY": self.thread_railway.get().strip(),
            "TELEGRAM_THREAD_CONSTRUCTION": self.thread_construction.get().strip(),
            "TELEGRAM_THREAD_EQUIPMENT": self.thread_equipment.get().strip(),
            "SEARCH_WEB_ENABLED": "true" if self.search_enabled.get() else "false",
            "SERPER_API_KEY": self.serper.get().strip(),
            "SERPAPI_KEY": self.serpapi.get().strip(),
            "YANDEX_SEARCH_API_KEY": self.yandex_key.get().strip(),
            "YANDEX_SEARCH_FOLDER_ID": self.yandex_folder.get().strip(),
            "UPDATE_URL": self.update_url.get().strip(),
            "UPDATE_CHECK_MINUTES": self.update_minutes.get().strip() or "60",
        }

        cloud_model = self.model_mode.get() == "cloud"
        cloud_url = self.cloud_url.get().strip()
        if cloud_model and cloud_url and not cloud_url.startswith(
            ("http://", "https://")
        ):
            messagebox.showerror(
                "Модель", "Укажите облачный URL, начиная с http:// или https://."
            )
            return False
        local_url = self.local_url.get().strip() or "http://127.0.0.1:8081"
        values.update(
            {
                "MODEL_MODE": "cloud" if cloud_model else "local",
                "LLAMACPP_AUTOSTART": "false" if cloud_model else "true",
                "OLLAMA_AUTOSTART": "false" if cloud_model else "true",
                "DEEP_AUTOSTART": "false" if cloud_model else "true",
                "DEEP_AI_URL": cloud_url if cloud_model else local_url,
                "DEEP_AI_KEY": self.cloud_key.get().strip() if cloud_model else "",
                "DEEP_MODEL_NAME": (
                    self.cloud_model.get().strip() if cloud_model else ""
                ),
                "DEEP_MODEL_HINT": "" if cloud_model else "qwen",
            }
        )
        update_env_file(self.root_dir / "config.env", values)
        self.config = replace(
            self.config,
            vitebsk_region_id=self._to_int(values["REGION_ID"], 2),
            region_name=values["REGION_NAME"],
            telegram_bot_token=token,
            telegram_chat_id=chat_id,
            telegram_enabled=bool(token and chat_id),
            telegram_topics_enabled=bool(self.topics.get()),
            telegram_thread_railway=self._to_int(
                values["TELEGRAM_THREAD_RAILWAY"]
            ),
            telegram_thread_construction=self._to_int(
                values["TELEGRAM_THREAD_CONSTRUCTION"]
            ),
            telegram_thread_equipment=self._to_int(
                values["TELEGRAM_THREAD_EQUIPMENT"]
            ),
            search_web=bool(self.search_enabled.get()),
            serper_api_key=values["SERPER_API_KEY"],
            serpapi_key=values["SERPAPI_KEY"],
            yandex_search_api_key=values["YANDEX_SEARCH_API_KEY"],
            yandex_search_folder_id=values["YANDEX_SEARCH_FOLDER_ID"],
            update_url=values["UPDATE_URL"],
            update_check_minutes=self._to_int(
                values["UPDATE_CHECK_MINUTES"], 60
            ),
            model_mode=values["MODEL_MODE"],
            llamacpp_autostart=not cloud_model,
            ollama_autostart=not cloud_model,
            deep_autostart=not cloud_model,
            deep_ai_url=values["DEEP_AI_URL"],
            deep_ai_key=values["DEEP_AI_KEY"],
            deep_model_name=values["DEEP_MODEL_NAME"],
            deep_model_hint=values["DEEP_MODEL_HINT"],
        )
        self._load_values()
        self._log(f"Сохранено: {profile.company}, {profile.city}")
        return True

    def save(self) -> None:
        if self._save_values():
            messagebox.showinfo("Настройка", "Настройки сохранены.")

    # -- actions ---------------------------------------------------------
    def _log(self, text: str) -> None:
        def append() -> None:
            self.log.configure(state="normal")
            self.log.insert("end", f"[{now_iso()}] {text}\n")
            self.log.see("end")
            self.log.configure(state="disabled")

        self.after(0, append)

    def _background(self, title: str, func) -> None:
        self._log(title)

        def worker() -> None:
            try:
                result = func()
            except Exception as exc:  # noqa: BLE001 - show the error, keep the UI
                self._log(f"Ошибка: {exc}")
            else:
                if result:
                    self._log(str(result))

        threading.Thread(target=worker, daemon=True).start()

    def _check_token(self) -> None:
        token = self.token.get().strip()
        if not token:
            messagebox.showwarning("Telegram", "Введите токен бота.")
            return

        def check() -> str:
            import requests

            response = requests.get(
                f"https://api.telegram.org/bot{token}/getMe", timeout=10
            )
            data = response.json()
            if data.get("ok"):
                return f"Бот @{(data.get('result') or {}).get('username', '?')} — токен рабочий."
            return f"Токен не принят: {data.get('description', '?')}"

        self._background("Проверка токена…", check)

    def _send_test(self) -> None:
        token = self.token.get().strip()
        chat_id = self.chat_id.get().strip()
        if not token or not chat_id:
            messagebox.showwarning("Telegram", "Введите токен и ID чата.")
            return

        def send() -> str:
            import requests

            response = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": "TenderBot: проверка связи."},
                timeout=10,
            )
            data = response.json()
            return "Сообщение отправлено." if data.get("ok") else str(data.get("description"))

        self._background("Отправка теста…", send)

    def _copy_machine(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(self.machine.get())
        self._log(f"ID скопирован: {self.machine.get()}")

    def _install_key(self) -> None:
        path = filedialog.askopenfilename(
            title="Файл лицензии",
            filetypes=[("Лицензия", "*.key"), ("Все файлы", "*.*")],
        )
        if not path:
            return

        def worker() -> None:
            try:
                info = install_license(self.config, path)
            except (LicenseError, OSError) as exc:
                self._log(f"Лицензия не установлена: {exc}")
                return
            self._log(
                f"Лицензия установлена: {info.company}, "
                f"до {info.expires or 'бессрочно'}."
            )
            self.after(0, self._refresh_license)

        self._log("Установка лицензии…")
        threading.Thread(target=worker, daemon=True).start()

    def _refresh_license(self) -> None:
        status = license_status(self.config)
        self.license_status.set(status.message)

    def _check_search(self) -> None:
        if not self._save_values():
            return
        config = self.config

        def check() -> str:
            from .deep.search_api import build_search_client

            client = build_search_client(config)
            if client is None:
                return "Поисковые ключи не заданы."
            results = client.search("цемент М500 50 кг цена Беларусь")
            return f"Поиск работает: {len(results)} ссылок."

        self._background("Проверка поиска…", check)

    def _check_update(self) -> None:
        if not self._save_values():
            return
        url = self.update_url.get().strip()

        def check() -> str:
            from .updates import check_for_update

            status = check_for_update(self.config, url)
            return status.message

        self._background("Проверка обновлений…", check)

    def _check_model(self) -> None:
        cloud = self.model_mode.get() == "cloud"
        url = (self.cloud_url if cloud else self.local_url).get().strip()
        if not url:
            messagebox.showwarning("Модель", "Укажите URL endpoint.")
            return
        key = self.cloud_key.get().strip() if cloud else ""
        name = self.cloud_model.get().strip() if cloud else ""

        def check() -> str:
            from .ai.llamacpp import LlamaCppClient

            temp = replace(
                self.config,
                llamacpp_url=url,
                llamacpp_model_path="",
                llamacpp_api_key=key,
                llamacpp_model_name=name,
            )
            try:
                models = LlamaCppClient(temp).list_models()
            except Exception as exc:  # noqa: BLE001 - show the reason to the operator
                return f"Endpoint недоступен: {exc}"
            return "Модели: " + (", ".join(models[:5]) or "сервер не вернул моделей")

        self._background("Проверка модели…", check)

    def _run_doctor(self) -> None:
        def report() -> str:
            from .doctor import build_report

            return build_report(self.config).text()

        self._background("Диагностика…", report)

    def _open_logs(self) -> None:
        path = self.root_dir / "logs"
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(str(path))  # noqa: S606 - local folder for the operator

    def _launch(self, target: str) -> None:
        python = self.root_dir / ".venv" / "Scripts" / "python.exe"
        if target == "__check__":
            command = f'"{python}" run.py --check'
        elif target.startswith("install_models.bat"):
            extra = target[len("install_models.bat"):]
            command = f'"{self.root_dir / "install_models.bat"}"{extra}'
        else:
            command = f'"{self.root_dir / target}"'
        try:
            subprocess.Popen(
                ["cmd.exe", "/c", "start", "TenderBot", "cmd.exe", "/k", command],
                cwd=str(self.root_dir),
            )
            self._log(f"Запущено: {command}")
        except OSError as exc:
            self._log(f"Не удалось запустить {command}: {exc}")


def run_gui(config: Config) -> int:
    try:
        app = SetupWizard(config)
    except Exception as exc:  # noqa: BLE001 - a GUI must explain itself
        log.exception("Не удалось открыть мастер")
        try:
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror("TenderBot", f"Не удалось открыть мастер: {exc}")
            root.destroy()
        except Exception:  # noqa: BLE001 - no display at all
            print(f"Не удалось открыть мастер: {exc}")
        return 1
    app.mainloop()
    return 0
