# Локальная модель: отдельный модуль

По умолчанию TenderBot работает с облачным OpenAI-совместимым endpoint.
Этот модуль возвращает полностью локальный контур: Gemma для шлюза на порту
8080 и Qwen для глубокого разбора на порту 8081. Данные и документы не уходят
с компьютера.

Модуль продаётся отдельно. В облачной поставке он выключен и ничего не
скачивает.

## Требования

- Windows 10/11, Python 3.12 (ставит `install_all.bat`);
- 16 ГБ RAM для шлюза;
- для глубокого разбора: GPU с 8+ ГБ VRAM или 32 ГБ RAM;
- около 40 ГБ свободного диска на Gemma + Qwen.

## Включить на новом компьютере

1. Поставьте облачную версию: `install_all.bat`.
2. Запустите:

   ```bat
   local_model\install.bat
   ```

   Скрипт поставит `llama.cpp`, скачает Gemma и Qwen, пропишет пути в
   `config.env` и переключит `MODEL_MODE=local`.

3. Проверьте:

   ```bat
   .venv\Scripts\python.exe run.py --check
   .venv\Scripts\python.exe run.py --review
   ```

Если Qwen4 уже скачан отдельно, включите его:

```bat
.venv\Scripts\python.exe tools\enable_local_model.py --enable --qwen4
```

## Выключить и вернуться в облако

```bat
local_model\disable.bat
```

Скрипт ставит `MODEL_MODE=cloud`, выключает автозапуск и очищает локальные
URL. Файлы моделей не удаляются.

## Вручную (минимум параметров)

В `config.env`:

```ini
MODEL_MODE=local
LLAMACPP_AUTOSTART=true
DEEP_AUTOSTART=true
DEEP_AI_URL=http://127.0.0.1:8081
DEEP_LLAMA_EXECUTABLE=C:\путь\к\llama-server.exe
DEEP_LLAMA_ARGS=-m C:\путь\к\qwen.gguf -ngl all -c 16384
```

`LLAMACPP_MODEL_PATH` и `LLAMACPP_EXECUTABLE` — путь к Gemma и llama-server.
Готовый пример со всеми параметрами: `local_model\config.example.env`.
Рабочий конфиг Qwen4 с этой машины сохранён в `local_model\config.qwen4.env`.

## Что важно

- `MODEL_MODE=cloud` принудительно выключает `LLAMACPP_AUTOSTART` и
  `DEEP_AUTOSTART`, даже если в старом конфиге осталось `true`.
- `MODEL_MODE=local` ничего не скачивает сам: файлы должны быть на диске.
- Локальный режим — единственный, где документы не отправляются облачному
  провайдеру. Если клиенту нужна изоляция данных, продавайте этот модуль.
