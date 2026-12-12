# Как выпустить обновление

Короткий чек-лист продавца. Все команды — из папки проекта, с `.venv`.

## 1. Подготовка

- [ ] изменения проверены: `python -m pytest`, `python -m ruff check .`;
- [ ] версия поднята в `tender_bot/__init__.py` и `pyproject.toml`;
- [ ] `docs/ROADMAP.md` и `README.md` отражают изменения;
- [ ] проверено, что `install_all.bat` ставит облачный режим и не качает модели
      без `/local-model`; локальный модуль — `local_model\install.bat`;
- [ ] `git status` чистый, коммит и тег `vX.Y.Z` созданы;
- [ ] `license_private.pem` на месте (без него не подписать лицензии и обновления).

## 2. Сборка

```bat
build_installer.bat
python tools/make_update.py --version X.Y.Z --notes "что изменилось"
```

Появятся:

- `dist\TenderBotSetup-X.Y.Z.exe` — установщик для новых клиентов;
- `dist\tenderbot-X.Y.Z.zip` — архив обновления;
- `dist\version.json` — подписанный манифест.

Если ещё не публиковали список управления, создайте нейтральный (режим
`active`) рядом с манифестом:

```bat
python tools/make_control.py --mode active --out dist\control.json
```

Проверка манифеста:

```bat
python tools/make_update.py --inspect dist\version.json
```

В архив не должны попадать `config.env`, `data`, `logs`, `tests`, `.venv`,
`license_private.pem`, `criteria.txt`. `stage_install.py` и `make_update.py`
это проверяют.

## 3. Публикация

1. Загрузить `version.json`, `tenderbot-X.Y.Z.zip` и `control.json` в одну папку
   на хостинге (например, `https://example.by/tenderbot/`).
2. Убедиться, что `version.json` открывается по HTTPS и внутри `url` —
   относительное имя архива или полный URL.
3. У клиентов в `config.env`:

   ```ini
   UPDATE_URL=https://example.by/tenderbot/version.json
   UPDATE_CHECK_MINUTES=60
   # необязательно: CONTROL_URL=https://example.by/tenderbot/control.json
   ```

   Если `CONTROL_URL` пуст, клиент ищет `control.json` рядом с `version.json`.

## 4. Проверка на копии

На тестовой машине (не на рабочей):

```bat
python run.py --update-check
update.bat
python run.py --version
python run.py --license
python run.py --control-check
```

Убедиться, что версия новая, лицензия и база на месте. Откат:

```bat
python run.py --update-rollback
```

## 5. После публикации

- клиенты обновятся сами перед следующей задачей (сбор, разбор, дайджест);
- изменения `control.json` подхватываются перед следующей задачей; если файл
  недоступен дольше `grace_days`, клиент продолжает работу (fail-open);
- если обновление сломало сбор, вернуть прошлый `version.json` с прошлой
  версией — клиенты увидят «обновлений нет» и останутся на рабочей версии;
- старые версии установщика не удалять: они нужны для отката вручную.

## 6. Если что-то пошло не так

- `run.py --update-rollback` — вернуть исходники;
- `doctor.bat` — собрать диагностику;
- проверить `logs/task_*.log` и `updates/`;
- не менять `version.json` у клиентов вручную без причины.
