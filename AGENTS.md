# AGENTS.md

Windows-first Python 3.12 bot: collects tenders from goszakupki.by/icetrade.by, filters them with deterministic rules, deep-reviews survivors with an LLM, and sends one Telegram digest. Cloud is the default; the local model is a separately sold add-on. Version 1.6.0, **806 tests**. No CI, no `opencode.json`, no formatter/typechecker.

## Commands

- Use the repo venv, not system Python (it lacks `winsdk`/`pywin32`): `.venv\Scripts\python.exe`.
- Tests: `.venv\Scripts\python.exe -m pytest` (`pytest.ini` adds `-q`). One file `... -m pytest tests/test_review.py -q`, one test `... tests/test_review.py::test_name -q`.
- Lint: `.venv\Scripts\python.exe -m ruff check .` — only `F` rules, line length 100.
- Tests are hermetic: `tests/conftest.py::build_config` builds a `Config` in `tmp_path`. No `config.env`, network, llama-server or Telegram — keep them that way.
- Set `$env:PYTHONUTF8='1'; $env:PYTHONIOENCODING='utf-8'` before printing Russian. Logs are UTF-8; in PowerShell 5.1 read them with `Get-Content -Encoding utf8`.
- Redirecting with `>` in PowerShell 5.1 writes **UTF-16**; use `| Out-File -Encoding utf8` for logs you plan to parse.
- Release tools: `tools/make_license.py` (issue keys), `tools/make_update.py` (signed update + `version.json`), `tools/make_control.py` (suspension list), `build_installer.bat` (Inno Setup 6, `dist\TenderBotSetup-<version>.exe`). `docs/RELEASE.md` is the checklist.
- Local model add-on: `local_model\install.bat` (llama.cpp + Gemma/Qwen + `MODEL_MODE=local`), `local_model\disable.bat` (back to cloud), `tools/enable_local_model.py --enable|--disable [--qwen4]`. It is not installed by default.

## Pipeline (v2 is the production path)

- `run.py` is the only CLI. `--collect` = collection only (no AI); `--gate-sync [--gate-agent]` = rules + geo agent, fills `review_queue`; `--review [--review-limit N]` = deep review; `--digest [--digest-hours N] [--digest-send] [--no-protocols]`; `--digest-live`; `--gate-dry-run`; `--price-check URL` / `--price-scan`; `--search-check QUERY`; `--doctor` (support zip, secrets masked); `--backup`; `--demo-digest`; `--init-client`; `--license` / `--license-install FILE`; `--control-check`; `--gui`; `--update-check` / `--update` / `--update-auto` / `--update-rollback`. `install_all.bat` chains the whole install (`/dry-run` for a plan).
- Licensing (`tender_bot/licensing.py`): Ed25519-signed JSON in `config/license.key`, machine-bound, `expires` optional. Public key ships in `tender_bot/license_public.pem`; the seller's private key is `license_private.pem` (gitignored) and is used by `tools/make_license.py`. Without a key the 14-day trial runs (`data/license_trial.json`); after it only `--review`, `--deep` and `--gate-sync --gate-agent` are blocked, collection/rules/digest keep working. `LICENSE_MODE=off` disables the check on the seller machine.
- Remote suspension (`tender_bot/control.py`, `tools/make_control.py`): signed `control.json` (`mode` active/read_only/suspended, lists of license IDs and machine IDs) fetched before tasks via `--update-auto`, verified with Ed25519, cached in `data/control_state.json`; the client checks locally and sends nothing. `suspended` blocks all but `--license`, `--doctor`, `--backup`, `--version` and updates; `read_only` blocks AI. Stale cache fails open after `grace_days`.
- GUI (`tender_bot/gui.py`, `run.py --gui`, `setup_gui.bat`): Tkinter tabs for company/gate, Telegram (getMe + test), license, search keys, model mode (local/cloud), updates, component launchers; writes `config/client.json`, `config/gate.json`, `config.env`.
- Installer (`build_installer.bat`, `installer/tenderbot.iss`, `tools/stage_install.py`): stages a runtime-only tree (no config.env, tests, data, `.venv`, keys, `criteria.txt`) and builds a per-user Inno Setup installer; `install.bat` creates `criteria.txt` from `criteria.example.txt`.
- Updates (`tender_bot/updates.py`, `tools/make_update.py`): signed `version.json` (same Ed25519 key) + runtime-only zip; `--update-auto` runs before the v2 scheduled tasks with a cooldown and skips while `ai.lock`/`deep.lock`/`bot.lock` is held. Applying snapshots the source to `backups/source_before_*.zip`; `config/`, `data/`, `logs/`, `reports/`, `.venv/`, `config.env` and the license are never touched. `update.bat` stops tasks, applies, pip, `--check`, restarts tasks; rollback is `--update-rollback`.
- The digest is a working list, not a delta: active + unresolved geography + a 120-day archive. Each card embeds its deep report in `<details>` (no `file://` links, works on a phone). Tabs («Все», railway, construction, equipment, «Удачные тендеры») are radio inputs + CSS `:checked`, so they work without JavaScript; all categories are in every copy, a topic copy opens on its tab. The archive is a separate closed `<details>` block, not filtered by tabs.
- Bid protocols (`tender_bot/protocols.py`): link from the tender page (`wprotocol`, `bprotocol`, real `lot_id`; multi-lot auctions often use `lot_id=3`, not 1), fallback `protocol_url`. Auction tables parse `Код участника`/`Ценовое предложение`; winner data goes to `winner_name`/`winner_reg`/`winner_price_byn` and shows in the card and bids (🏆). 404 or «Файл не найден» → `state='pending'` («протокол не опубликован»); published with zero bids → `state='empty'` («N участн. · ставок нет»); 500 is retried and not cached. Active cache 6 h, archive rechecked daily so late winners appear. A deadline-only gate reject with verdict `participate` goes to `⏰ Срочные`.
- Live digest (`--digest-live`, task every 30 min): rebuilds the file, refreshes active protocols (`DIGEST_LIVE_CACHE_HOURS`, 1 h) and edits the latest message per topic via `editMessageMedia`. `digest_v2.live_signature` hashes cards/verdicts/document statuses/bids but not the timestamp; unchanged runs skip. Caption starts `🔄 обновлено` and `📊 Заявки: X из Y`. On edit failure delete the old live message and send a new one.
- `--digest-send` is silent when there are no new items and `digest_v2_last_at` is younger than `--digest-hours` (24 h); `--digest-force` overrides. A slow review that sends after 04:20 can make the next morning's digest skip.
- Forum topics: `TELEGRAM_TOPICS_ENABLED=true` sends one file per topic to `TELEGRAM_THREAD_RAILWAY/_CONSTRUCTION/_EQUIPMENT` via `topics.topic_for_text` (title keywords; deep review does not choose a topic). `--digest-all` / disabling the flag = one combined file to ALERT; `--digest-topics` forces the split.
- Legacy `--once`/`--daemon` (LLM scoring) still exist, but tasks `TenderBot`/`TenderBotRepass` are **disabled**. Do not re-enable without asking.
- Scheduled tasks: `TenderBotCollect` (4 h), `TenderBotReview` (04:20, after the 04:00 collection; gate-sync → review → digest-send), `TenderBotDigestLive` (30 min), `TenderBotWorker` (buttons). The three v2 task batches call `--update-auto` first; the worker/repass batches do not (a long-running worker must not replace its own files). Register with `install_v2_tasks.bat`; launch through `wscript.exe` + `scripts/hidden_run.vbs`.
- Gate (`config/gate.json`): status → deadline (`min_days_left=3`) → profile → blacklist → geography. ОКРБ is authoritative, with two exceptions: `52.21.19` only for real railway work; `08.12`/`23` only when the title names a material we haul (sand, gravel, ПГС, soil, expanded clay, screenings, ЖБИ). No-ОКРБ construction passes via industry or work marker + profile keyword. Geography is Vitebsk city + district; the object in the title beats the customer address in `delivery_place`; all case forms of «Витебская область» are stripped before matching.
- `tender_bot/railway.py::is_railway_work` is the single meaning-aware railway test for gate and topics. It must not treat a district, street, station address, «шпалерные столбы», «вагон-бытовка», «автобус-вагон», «труба-переезд» or «в связи с переездом» as track work.
- `SCOPE_MODE=off|shadow|on` (`tender_bot/scope.py`) is a narrow local-LLM classifier `{scope, kind, object_place, reason}` for gate survivors, plausible missed-profile rejects and geography rejects — never all rows. Cached in `scope_cache`; `shadow` stores only, `on` lets `no` veto a false positive, `yes` rescue a no-ОКРБ/adjacent code, `borderline` become `check`; it cannot override a clearly foreign ОКРБ. Production uses `on`. Railway work is always `yes/railway`; electrical installation (ВЛ/КЛ, КТП) is `construction`; rented equipment or material supply without work is `no`.
- Deep verdict maps to `participate`/`check`/`decline`: `decline` requires a computed loss; profitable tenders with only legal risks become `check`; margin >60% is treated as missing costs.
- No estimate document → `DeepAgents.synthesize_smeta` builds a preliminary one (measurable units only), marked `estimate_source=ai` / «смета ИИ»; `participate` only if every position is priced and the material share is plausible.
- Mini-agents (`deep/distill.py`) read ТЗ/договор/аукционную документацию/заявку, chunked ~5k chars; positions become `line_items` with `price_source="документ"`. If a resource table already gave ≥20 positions, project sections are not sent (duplicates, costs an hour). `DEEP_DISTILL=false` disables.
- `deep/playbook.py` holds facts the model cannot look up: С-2а/НРР-2022 layout, «100 МЗ» is a unit denominator, «Общая стоимость» is the row total, «Итого» is `document_total`, tender price/предмет закупки is revenue not cost. Guards: positions from a digest called unreadable are skipped; positions exceeding `document_total` by 30% are dropped; a subject line equal to the tender price is not a cost; a no_go built on an unreadable смета becomes `check`.
- Old BIFF `.xls` (1С) is read with `xlrd`; `.xlsx` failing OOXML is retried as `.xls`. Rows from resource tables (`deep/tables.py::parse_resource_rows`) become `line_items` deterministically — never retype a 200-row ведомость. Tariff sheets have no unit column, so the parser requires a letter in the name and a unit; a line costing >3× the tender price is dropped (`deep/prices.py`), and a total cost >3× the price becomes `check` in `review.py` («расчёт похож на ошибку»), never `decline`.
- Extraction never drops an attachment silently: when `DEEP_MAX_TOTAL_CHARS` is spent, `extract_all` still reads 2 000 chars of every remaining file and marks it `partial`. `ExtractedDocument` has `purpose` and `status` (`read`, `partial`, `ocr`, `binary`, `ocr_failed`, `empty`, `unsupported`, `too_large`, `not_cached`, `error`). `.fdb/.ibd/.baz/.arx` are 1C/Firebird binaries: printable strings + original URL, labelled as a 1C database. `tools/reindex_documents.py` re-extracts cached files without an LLM after changing limits.
- PDF text is read with `pypdf`; OCR pages are rendered with `pypdfium2`. PyMuPDF was removed (AGPL). Scanned pages use Tesseract (`scripts/install_tesseract.ps1`, models in `data/tessdata`) or Windows OCR (`winsdk`).
- `MODEL_MODE=cloud` (new installs) or `local` (add-on); a missing value is `auto` so old configs keep working. Cloud calls an OpenAI-compatible `DEEP_AI_URL` with `DEEP_AI_KEY`/`DEEP_MODEL_NAME`; the same endpoint serves the gate unless `LLAMACPP_URL`/`LLAMACPP_API_KEY`/`LLAMACPP_MODEL_NAME` override it. Cloud mode **forces** `DEEP_AUTOSTART`/`LLAMACPP_AUTOSTART`/`OLLAMA_AUTOSTART` to false even if an old config says true, and `DeepLLM` refuses to fall back to the gate URL. `local` expects Gemma on 8080 and Qwen on 8081; `local_model\install.bat` fills the paths. `--gate-sync --gate-agent` falls back to rules-only if its endpoint is down; `--gate-sync` skips while `data/deep.lock` is held so two models never share VRAM.

## Prices

- Chain: tender document > `data/prices.json` catalog > supplier pages (`config/price_sources.json`) > search API > model range.
- Supplier pages honor `robots.txt`; `/search` is never scraped where disallowed. Modes: `discover`, `sitemap`+`keywords`, `search_url` with `{query}`. Verify a page with `--price-check URL` before adding it.
- Rows cache in `price_web_cache` (`DEEP_PRICE_CACHE_HOURS`, 24 h); disabling a source purges it next refresh.
- Search fallback (`deep/search_api.py`): `SEARCH_PROVIDER=auto` tries Yandex → Serper → SerpApi via `FallbackSearchClient`; a failing provider is disabled for the run. Opens up to `SEARCH_WEB_MAX_RESULTS` `.by` pages under `robots.txt`, caches queries in `search_cache` (`SEARCH_WEB_CACHE_HOURS`). `.ru` is dropped; a searched price needs **two different sites** (regional subdomains count as one), and a 25 kg bag is rescaled to the 50 kg pack named in the position. Contradictory quotes are refused and the model range is used. `--search-check "..."` is the diagnostic.

## Concurrency and locks

- Lock order: `data/ai.lock` then `data/deep.lock` (`run.py::_run_deep`, `DeepWorker._process_job`). `bot.lock` guards collection, `worker.lock` the Telegram worker, `update.lock` an update.
- `run.py --once` exits 2 when `bot.lock` is held; scheduled `--skip-if-locked` exits 0 and logs «Пропуск цикла» — normal.
- A killed `--review` leaves its job `running`; `recover_stale_review_jobs` flips it to `error` after `DEEP_JOB_STALE_HOURS` (6 h), not back to `pending` — reset the row manually before re-running. A review still running at the next 04:20 makes that day's task skip (`IgnoreNew`).
- Model lifecycle stops only servers it started. A killed run can leave `llama-server` alive (VRAM occupied) — check `Get-Process llama*`.

## Telegram

- `DeepWorker` polls `getUpdates` with `allowed_updates=["callback_query"]` and deletes the webhook at startup. Never set a webhook; it blocks polling.
- Callback payload `deep:<source>:<external_id>`; the progress indicator reuses `deep_status:...` and must edit the original message keyboard.
- Manual `--deep-send` goes to ALERT; button jobs answer in the thread where pressed.
- Digest captions cap at 1024 chars: use the short caption and cut on line boundaries so an HTML tag is never split.

## Data and schema

- SQLite (WAL) at `data/tender_bot.sqlite3`, created by `Database.init()`.
- Migrations are additive: add the column to the `CREATE TABLE` constant **and** the matching map (`REQUIRED_COLUMNS`, `REQUIRED_DEEP_QUEUE_COLUMNS`, `REQUIRED_REVIEW_QUEUE_COLUMNS`, `REQUIRED_TENDER_PROPOSALS_COLUMNS`) in `tender_bot/db.py`.
- Customer branding/geography: `config/client.json` (`ClientProfile`, env `CLIENT_PROFILE`); `client_profile.localize()` replaces the built-in «АЛДЕН-КОРП»/Витебск in scope/deep prompts and titles. `--init-client` writes it plus a region-aware `config/gate.json`; `REGION_ID`/`REGION_NAME` replace `VITEBSK_REGION_ID`.
- v2 state: `review_queue`, `price_web_cache`, `search_cache`, `scope_cache`, `tender_proposals` (one row per source/tender/lot: participants, min/max/winner price, `winner_reg`/`winner_name`, bids JSON); `bot_state` holds `telegram_update_offset`, digest hashes, `digest_v2_last_at`. `tender_outcomes` is a SQL view (asked vs closed price + participants/bids); export with `--export-outcomes [PATH]` (JSONL or `.csv`). `gate_state='check'` rows are never queued; the digest lists them in «География не определена».
- JSON can be truncated by `max_tokens`; `LlamaCppClient` repairs cut JSON. Raise `DEEP_NUM_PREDICT` rather than lowering item counts (default 4000).
- Prompt text is budgeted in **tokens** (`DEEP_MAX_PROMPT_TOKENS`, 9k; window 16k in `DEFAULT_DEEP_LLAMA_ARGS`, 32k on the production box, answer up to 4k). `DEEP_MAX_TOTAL_CHARS` (600k) is the extraction ceiling, `DEEP_MAX_CHARS_PER_DOC` (60k) caps one file; remaining files still get a 2 000-char head. `prompts._smart_truncate` keeps the head plus numeric table rows.
- The request timeout is `DEEP_TIMEOUT_SECONDS` (default 3600); `DEEP_TIMEOUT` is the old spelling and works only as a fallback. The docs used the wrong name, so 900 s silently cut 4000-token answers (~26 min at 2.6 tok/s) for a whole night.

## Windows / scheduled tasks

- `install.bat` auto-installs Python 3.12 via `winget`; `install_llama.bat` installs VCRedist (UAC) and copies runtime DLLs next to `llama-server.exe`; `install_models.bat` downloads Gemma/Qwen to `data/models`.
- Tasks must launch through `wscript.exe` + `scripts/hidden_run.vbs`; a direct `.bat` shows a console.
- The button worker logs to `logs/worker.log` (not `tender_bot.log`) so midnight rotation never collides; `SafeTimedRotatingFileHandler` tolerates a locked file.
- `TenderBotWorker` uses `-MultipleInstances IgnoreNew`: stop the old `python.exe run.py --worker` before re-registering.
- Scanned PDFs: Tesseract via `scripts/install_tesseract.ps1` (models in gitignored `data/tessdata`), Windows OCR as fallback; junk OCR is dropped when the Cyrillic share is too low.

## Docs

- `README.md` is the operator manual. Keep its config tables in sync with `tender_bot/config.py`, `config.example.env`, `config/gate.json`, `config/price_sources.json`.
- Product/sales: `docs/PRODUCT.md`, `docs/PRICING.md`, `docs/ROADMAP.md`, `docs/DEMO.md`.
- Legal: `docs/LEGAL.md`, `docs/EULA.md`, `docs/CONTRACT.md`, `docs/PRIVACY.md`, `docs/THIRD_PARTY.md`.
- Operations: `docs/SUPPORT.md`, `docs/RELEASE.md`, `docs/CONTROL.md`, `docs/QWEN4.md`.
