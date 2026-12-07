# Миграция leads-bot на Codex CLI по подписке

Актуально: 23 ноября 2026. **Весь ИИ переводится на официальный Codex CLI по подписке.
OpenAI API / Responses API и Anthropic API в целевой схеме не используются.**
Пользователь уточнил это во время шага 1; прежний проект плана с Responses API
отменён. `OPENAI_API_KEY` отсутствует в `.env` и для выбранной схемы не запрашивается.
Секреты и боевые настройки на шаге 1 не изменялись.

Каждый этап выполняется в новой сессии; следующую создаёт координирующий чат.
Самостоятельно переходить к следующему этапу в текущей сессии не следует.
Обязательный контекст: [AGENTS.md](../AGENTS.md), [project-context.md](project-context.md).

## Исходное состояние

- Git: настоящий репозиторий `/Users/onlajngimnazia/Documents/leads-bot/leads`,
  ветка `master`; много существующих изменений, включая untracked-файлы.
  HEAD и начальный status записаны в manifest/status baseline. Чужие изменения сохранены.
- Ловец использует Claude Code CLI по подписке, `llm.py` — Anthropic Messages API,
  `agent_bot.py` — отдельный AsyncAnthropic tool loop. Это ещё работающий старый код.
- `ru.og1.leads` настроен как launchd KeepAlive, один `.venv/bin/python main.py`.
  CRM `127.0.0.1:8080`; журнал `~/Library/Logs/og1-leads.log`.
  `.env`: `DRY_RUN=0`, `GROUP_REPLY_MODE=off`, `SCHEDULER_ENABLED=0`, VK sales включён.
- Codex: `/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex`,
  `0.171.0-alpha.13` (проверен `--version`). Команда вывела предупреждение о невозможности
  создать PATH aliases (`Operation not permitted`), но завершилась с кодом 0.
  Это не проверка авторизации или модельного запроса.
- По переданному предварительному аудиту CLI поддерживает `exec`, `--ephemeral`,
  `--output-schema`, `-o`, `--ignore-user-config`, `--sandbox read-only`,
  `--skip-git-repo-check`. Повторно проверить фактическую совместимость при адаптере.
  Реальный вызов модели, вход по подписке, доступные модели и лимиты ещё не проверены.
  Нельзя обещать безлимитность или гарантированную работу 24/7.

## Baseline и частные данные

Новый каталог (игнорируется правилом `backups/`):
[backups/openai-migration-baseline-20261123T085647Z](../backups/openai-migration-baseline-20261123T085647Z/).
Время снимка — 2026-11-23 08:56:47 UTC (00:56:47 America/Los_Angeles).

- `sources.tar.gz`: 102 файла исходников/доков/тестов/шаблонов/static и текстовых specs;
  выбранные корневые файлы конфигурации, включая `.env.example`, без `.env`.
  Исключены `.git`, secrets, сессии, логи, старые backups и учебные `materials/`.
  Новые инструкции/документы шага 1 создавались уже после снимка.
- `working-tree.patch`: текущий diff к HEAD для выбранных tracked-файлов.
  Содержимое выбранных untracked-файлов есть в архиве, не только в status.
- `git-status.txt`, `manifest.json`: начальный status, HEAD, SHA-256 файлов и артефактов,
  область снимка, способ открытия SQLite, счётчики и проверка БД.
- `og1_leads.sqlite3`: отдельная **частная копия бизнес-данных**, не для git/публикации.
  Создана `sqlite3.Connection.backup` из `mode=ro`; fallback immutable не потребовался.
  `PRAGMA quick_check` → `ok`. Есть `database-schema.json` без строк переписки.
- `baseline-tests.py`, `verification.json`: воспроизводимый изолированный запуск тестов
  и итоговая проверка снимка/границ изменений. Каталог 0700, файлы 0600.

Выбранные исходники и patch проверены на совпадения с текущими значениями секретов
из `.env` и характерные форматы ключей/токенов/приватных ключей; совпадений нет.
Пути к файлам credentials не считались самими credentials. Это ограниченная проверка,
а не доказательство отсутствия неизвестного формата секрета. БД содержит частные
сообщения и служебные идентификаторы; её нельзя трактовать как публичный архив.

Старый backup `/Users/onlajngimnazia/Documents/leads-bot-backup-20261122-215420/`
не изменялся. Его `project.tar.gz` включает .git и secrets; не распаковывать в репозиторий
целиком и не публиковать. Ранее проверено совпадение 121 исходного/docs-файла; на этом
шаге тот аудит не повторялся. Живая БД с тех пор менялась.

## Этапы и критерии передачи

| № | Этап | Статус | Результат / проверка перед handoff |
| --- | --- | --- | --- |
| 1 | Baseline + постоянный контекст | Завершён | Снимок файлов/patch/SQLite, AGENTS и контекст, 242 изолированных теста; отчёт ниже |
| 2 | Настройки и единый адаптер Codex CLI | Завершён | Общий адаптер без tools/API fallback; нейтральный ChatGPT subscription smoke успешен; 282 изолированных теста; live не переключён |
| 3 | Ловец через Codex CLI | Завершён | Явный backend codex_cli, строгие object envelopes, priority=catcher; 305 изолированных тестов; legacy default и live сохранены |
| 4 | Продавец + guard через Codex CLI | Завершён | Явный LLM_BACKEND, строгие guard/score/KP schemas, async adapter и task-local errors, per-lead lock; 343 изолированных теста; legacy default/live сохранены |
| 5 | Агент оператора через CLI | Завершён | Явный AGENT_LLM_BACKEND, строгий JSON action envelope, allowlist/валидация всей пачки, дедупликация действий, per-chat lock и /new; 396 изолированных тестов; legacy default/live сохранены |
| 6 | Replay и качество | Завершён, runtime GO после ремонта | 70 реальных subscription inference; ловец 20/20 известных родителей без лишних, seller/guard/agent и гонки на временных данных; 402 isolated tests. Исторический NO-GO ниже сохранён. После ремонта официальный npm pin 0.172.0 проверен по registry ECDSA/SHA-512/exact SHA-256; 18 новых subscription inference и 404 теста прошли; см. дополнение о runtime |
| 7 | Rollout | Завершён, Deploy GO | 24.11.2026: private backup code/env/SQLite, pin verifier и launchd-like ChatGPT smoke успешны; только 13 LLM-настроек .env; штатный SIGTERM/KeepAlive restart, один main PID 27043, CRM/heartbeat/TG polling работают, обычный цикл VK без ошибок; очереди сохранены. Границы live-проверок и rollback — в отчёте 7 ниже |
| 8 | Удаление Anthropic + end-to-end | Завершён; Cleanup/Deploy GO с ограничением VK | 413 isolated tests без SDK, 55 real inference/20 checks; controlled restart и 3 health samples, один PID 28960, CRM 200/fresh heartbeat; VK challenge-пауза сохранена, матрица ниже |

Шаг 2: не добавлять зависимость `openai` и не просить API-ключ. Выбирать модели только
после проверки доступности, не переносить названия haiku/sonnet как имена Codex-моделей.
Вызовы CLI должны исключать API-credentials/случайный API backend и наследование
опасных локальных инструментов, MCP и инструкций проекта; передавать вход как данные,
с минимумом доступа, без секретов в argv/логах. Конкретные флаги проверить по CLI help.
Глобальные лимиты вызовов и приоритет живых ответов перед пакетами ловца спроектировать
в адаптере; старые workers сами по себе не доказывают пригодность новых лимитов.

Шаг 5: инструменты исполняет приложение, не агент CLI с доступом к машине. Проверять
JSON envelope, имя инструмента, типы/допустимость аргументов, повторные действия,
ошибки и остановку цикла. Сохранить whitelist операторов, MAX_TOOL_ROUNDS и отдельный
учёт долгих задач. Системный prompt и README исправить по актуальному контексту:
кассир выключен; VK first message идёт по кнопке через очередь.

Каждая сессия обновляет статус и отчёт: изменённые файлы, команды проверок и результаты,
непроверенные живые интеграции, известные ограничения, точный следующий шаг и rollback.
При сбое авторизации/лимита CLI не переключаться на платный API скрытно: сохранить
очередь и сообщить состояние оператору предусмотренным механизмом.

## Обязательная проверка всей миграции

- Unit/regression: отдельно проверить text/JSON, schema/parse errors, пустой ответ,
  ненулевой exit, таймаут/завершение subprocess, отсутствие авторизации, лимит подписки,
  ошибку сети, параллельные вызовы и отсутствие смешивания состояния.
- Ловец: все три прохода, overlap и порядок; сбой одного прохода не помечает потерянные
  сообщения обработанными; high-only, родители 3–11, география, один автор/карточка.
  Текущие 10 306 unprocessed не сбрасывать.
- Продажи: guard → score → reply/contact; «только переписка», приветствие, цена по вопросу,
  доверие/возражение/отказ, 80+/согласие/самостоятельный контакт, manual handoff без дублей.
  При сбое — тишина, последующий retry и предупреждения, а не шаблон.
- Агент: валидные/невалидные действия и аргументы, unknown tool, tool errors, предел циклов,
  история и завершение фонового задания; не исполнять tool side effects на replay.
- Интеграции: TG/VK (включая общий lock, рабочие часы и first_outbox), ready_bot,
  Megabitra, Google Docs, CRM, site_prices, launchd/reconnect и независимые расписания.
  Тестовые отправки и обходы допускаются только в назначенной контролируемой проверке,
  с явно определёнными получателями/данными, не настоящим лидам на этапе разработки.
- В тестах обнулять реальные credentials, задавать временные БД/профили/Google token files,
  блокировать сеть и реальные CLI; `DRY_RUN=0` использовать только внутри этой изоляции.
  Не объявлять живую интеграцию проверенной по mock-тесту.

## Отчёт шага 1

Созданы корневой workspace pointer `../AGENTS.md` относительно репозитория,
репозиторный `AGENTS.md`, `docs/project-context.md` и этот план. Боевой код, `.env`,
служба и очереди не изменялись; новые чаты, сообщения, лиды и обходы не запускались.
Все изначальные изменения сохранены, коммитов/stash/reset/checkout не выполнялось.

Проверки:

- `git check-ignore` подтвердил правило `backups/`; приватные копии отсутствуют в git status.
- Сохранены все 31 исходные строки git status; добавлены только три новых файла
  внутри репозитория и workspace pointer снаружи него. `git diff --check` прошёл;
  локальные ссылки и отсутствие завершающих пробелов в новых документах проверены.
- Архив содержит 102 выбранных файла; SHA-256 и точное совпадение с исходным снимком
  проверены, patch сохранён. База проверена `quick_check=ok`; read-only backup успешен.
- Счётчики копии: sources 681 (активны TG 588, VK 29), raw 1 309 133,
  unprocessed 10 306, candidates 392 (все contacted), leads 201, orders 21,
  contacts 18, Megabitra ID 17. Содержимое сообщений/контактов в отчёт не выводилось.
- `.venv/bin/python /private/tmp/leads_baseline_tests.py` → **242 passed in 2.91s**.
  Его сохраняемая копия: `backups/.../baseline-tests.py`; запускать из корня репозитория
  через `.venv/bin/python`. Пустые credentials/реальные сессии, временные DB/VK/Google
  пути, блокировка socket connect/connect_ex/create_connection/sendto; существующие
  заглушки Claude CLI/Megabitra. В этом изолированном процессе `DRY_RUN=0`.
- `codex --version` → `0.171.0-alpha.13`, exit 0; ограничение PATH aliases отмечено выше.
  Живые OpenAI/Codex, Anthropic, Telegram, VK, Megabitra и Google не проверялись.

Проблемы для следующего этапа: реальная авторизация/лимиты и модели Codex неизвестны;
служба launchd должна иметь доступ к нужному binary/auth без интерактивного shell;
ошибки CLI должны подключиться к текущему retry/alerts; fixtures пока блокируют только
Claude CLI, будущий Codex нужно блокировать отдельно. API-ключ не нужен и не запрашивается.

**Handoff:** начать только шаг 2 в новой сессии. Прочитать контекст и этот отчёт,
проверить начальный status, построить общий адаптер и его изолированные тесты. Не
менять бизнес-логику, не включать backend в live и не перезапускать службу на этом шаге.

## Безопасный rollback

Шаг 1 добавил только четыре текстовых файла (включая workspace pointer); откат этого
шага — удалить только их после проверки, что в них нет последующих нужных правок.
Базу и код для такого отката восстанавливать не требуется. Baseline оставить.

Для будущего отката кода сначала сравнить текущие файлы с выбранными файлами из
`sources.tar.gz` во временном каталоге; восстанавливать адресно только изменения
миграции с сохранением исходных пользовательских правок. Patch уже включён в snapshot,
его нельзя повторно накладывать на те же файлы. Не использовать массовый git reset
и не разворачивать старый секретный архив поверх working tree.

Live-БД обычно не откатывать: это потеряет новых лидов/сообщения и может повторить
отправки. Если отдельный этап действительно требует восстановления БД, сначала
остановить писателей с учётом KeepAlive, сделать новый sqlite backup, проверить
целостность восстанавливаемой копии и совместимость схемы, согласовать судьбу новых
данных/очередей. Не подменять файл работающей SQLite обычным cp и не удалять WAL вслепую.
Никакие действия этого абзаца на шаге 1 не выполнялись.

## Справочные материалы

Из предварительного аудита (не повторная online-проверка шага 1):
[неинтерактивный Codex](https://learn.chatgpt.com/docs/non-interactive-mode),
[AGENTS.md](https://learn.chatgpt.com/docs/agent-configuration/agents-md).
Документация Responses API из прежнего плана не является целевой архитектурой.

## Отчёт шага 2 — общий Codex CLI адаптер

Выполнен только этап 2, 23 ноября 2026. Новые файлы:
`codex_cli.py`, `codex_models.json`, `tests/test_codex_cli.py`,
`scripts/run_tests_isolated.py`, `scripts/codex_smoke.py`. Адресно дополнены
`config.py`, `requirements.txt`, `tests/conftest.py` и этот отчёт. Добавлена зависимость
`jsonschema>=4.23,<5` (в .venv установлена 4.26.0); зависимости OpenAI API не добавлены.
Исходные пользовательские правки сохранены. Код бизнес-модулей относительно baseline
не изменён, `.env` совпадает с baseline; служба не перезапускалась. БД, auth.json,
очереди, клиентские данные и реальные внешние интеграции не использовались.

### Фактически проверенные возможности CLI и изоляция

- Бинарь приложения: `/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex`,
  `--version` → `codex-cli 0.171.0-alpha.13`; `exec --help`, `features list`,
  `debug prompt-input --help`, `debug models --help`, `login status` проверены локально.
  `login status` → **Logged in using ChatGPT**, без вывода учётной записи/секретов.
- `--ignore-user-config` существует у `exec`, но не у `debug prompt-input`.
  `--json` — JSONL событий, итог модели читается только из отдельного `-o answer.json`
  и проверяется JSON Schema. `--output-schema` поддерживает object envelope;
  списки передавать как свойство объекта. Аналоги Claude `--tools`/`--system-prompt`
  не переносились. `max_tokens` не имитируется: лимиты адаптера заданы в байтах.
- Одних `read-only` и выключения feature flags недостаточно: каталог моделей
  может навязать Code Mode, clock и apply_patch. `codex_models.json` получен из
  **bundled** каталога этого бинаря (`debug models --bundled`), с сохранением имён
  моделей и их основных свойств; изменены только возможности/инструкции:
  `shell_type=disabled`, `apply_patch_tool_type=null`, `experimental_supported_tools=[]`,
  `supports_search_tool=false`, `node_repl_disabled=true`, `tool_mode=direct`,
  убраны встроенные длинные `model_messages`/`base_instructions`, добавлена короткая
  базовая инструкция. Standing prompt приложения заменяет её через отдельный
  `model_instructions_file`. Это явный локальный каталог для классификации, а не
  изменение файлов приложения или пользовательского Codex config.
- Перед **каждым** модельным вызовом проверяются точная версия и `debug prompt-input`:
  нет ни `additional_tools`, ни иных блоков кроме заданного developer boundary
  и нейтрального user probe. Фактически получено **0 tools**, ни project instructions,
  ни skills instructions. Неожиданные инструменты/контекст → `isolation`, смена
  версии → `version`, без запроса модели. Debug проверяет ту же конфигурацию в
  пустом временном CODEX_HOME, так как своего ignore-user-config у него нет;
  настоящий exec использует subscription HOME с `--ignore-user-config`.
- Реальный exec: `--no-daemon`, `--ignore-user-config`, `--ignore-rules`, `--ephemeral`,
  `--skip-git-repo-check`, `--sandbox read-only`, `approval_policy=never`;
  `model_provider=openai`, `forced_login_method=chatgpt`. Выключены hooks,
  plugins/apps/MCP, web search, shell, browser/computer, image/view_image,
  multi-agent, memories, skills instructions и вспомогательные tools.
  Во временную папку копируются только безопасный каталог, схема и standing prompt;
  туда же направлены log_dir/sqlite_home. Клиентский текст — отдельный stdin JSON
  `{"untrusted_input": ...}`; его нет в argv или standing instructions.
- Environment allowlist сохраняет HOME для авторизации подписки, локаль/TZ,
  задаёт ограниченный PATH и явный CODEX_HOME; исключает API credentials, provider URLs,
  API proxies, унаследованные Codex/app-server настройки и ключи TG/VK/Google/CRM.
  `CODEX_HOME` извне намеренно не наследуется: нужный home задаётся отдельным
  `CODEX_SUBSCRIPTION_HOME`. Адаптер не читает/копирует auth.json, и API fallback нет.
  Предел изоляции: сам доверенный CLI остаётся процессом владельца и использует
  его subscription auth; это не OS chroot. Модель не имеет инструментов для чтения
  repo/secrets. После обновления CLI или изменения managed policy изоляцию нужно
  перепроверить, не снимать version guard ради запуска.

Основания для выбора параметров: фактическая справка и debug вывод установленного CLI;
дополнительно сверены официальные
[config reference](https://learn.chatgpt.com/docs/config-file/config-reference),
[config schema](https://github.com/openai/codex/blob/main/codex-rs/core/config.schema.json) и
[формирование tools](https://github.com/openai/codex/blob/main/codex-rs/core/src/tools/spec_plan.rs).
Текущий upstream не считается доказательством поведения установленной alpha-версии;
для неё выполняется локальный preflight. Навык openai-docs использован для выбора
официальной документации; правила изоляции проверены самим CLI.

### Контракты и ограничения для следующих этапов

- Sync: `call_text(system_prompt, user_message, *, model=None, priority="live", timeout=None)`
  → непустой `str` или `None`; `call_json(..., schema, ...)` → `dict` или `None`.
  JSON schema обязательна, корень `object`, `additionalProperties=false`;
  `$ref`/`$dynamicRef` запрещены, чтобы валидатор не ходил по внешним URL.
  Использовать строгие вложенные схемы с required/типами/enum и объектную обёртку
  списков. Пустой валидный `{"items":[]}` отличается от ошибки `None`.
- `acall_text`/`acall_json` не блокируют event loop. Использовать их для новых async
  call sites; sync API пригоден для существующих рабочих потоков ловца.
  Обычный `asyncio.to_thread(call_text, ...)` не даёт обратного переноса ContextVar
  ошибок и отмены дочернего процесса: новые async call sites так не строить.
- Ошибка привязана к потоку/async task через ContextVar:
  `thread_call_failed()`, `last_call_error()` (`code`, безопасный `message`),
  `describe_last_error()`, `reset_thread_state()`. Каждое начало/успех сбрасывают
  прошлую ошибку. Сырые stderr/events/ответы не попадают в сообщения оператора.
  Refusal, incomplete/нет turn.completed, empty, nonzero, malformed/schema-invalid
  JSON, дубли JSON-полей/NaN, tools, auth/subscription/network errors не считаются
  успешным пустым списком. Нет автоматического API fallback и шаблонного ответа.
- Общий процессный limiter: по умолчанию **5** активных вызовов, **1 резервный live**;
  ловец занимает максимум **4**, ожидающие live идут раньше новых catcher.
  Уже работающие вызовы не прерываются ради приоритета. Для async live/catcher
  отдельные очереди рабочих потоков: забитый catcher executor не задерживает live
  до входа в limiter. Sync и async используют один бюджет. Это инженерный предел,
  не измеренный лимит подписки. На шаге 3 не менять 3 прохода/4 workers/3 sources.
- Общий timeout включает ожидание executor/limiter, preflight и ответ.
  На timeout/cancel/output limit уничтожается POSIX process group и ожидается parent;
  это работает и когда parent уже завершился, а child держит pipes.
  stdout+stderr читаются с ограничением памяти, итоговый файл также ограничен;
  временные файлы удаляются при любом исходе. У async отмена пробрасывается как
  CancelledError после cleanup; у sync можно передать cancel_event.

Новые настройки (пока **ни один рабочий call site не переключён**):

| Настройка | Дефолт / назначение |
| --- | --- |
| `LLM_BACKEND` | `anthropic`, будущий явный выбор backend; пока не подключён в llm.py |
| `CODEX_PROVIDER` | только `chatgpt_subscription`; иной provider отклоняется |
| `CODEX_BIN` | явный путь при необходимости; иначе абсолютный app binary, затем PATH fallback |
| `CODEX_SUBSCRIPTION_HOME` | пусто → `$HOME/.codex`; subscription auth остаётся у CLI |
| `CODEX_MODEL` | `gpt-6.2-sol`, подтверждён нейтральным запросом |
| `CODEX_CATCHER_MODEL`, `CODEX_CATCHER_PREFILTER_MODEL`, `CODEX_AGENT_MODEL` | все `gpt-6.2-sol`; подключить на соответствующих этапах, экономичность не утверждается |
| `CODEX_REASONING_EFFORT` | `low` |
| `CODEX_TIMEOUT_SECONDS` | 180, включая все очереди |
| `CODEX_MAX_CONCURRENCY`, `CODEX_LIVE_RESERVE` | 5 / 1; total >= 2, 1 <= reserve < total |
| `CODEX_MAX_INPUT_BYTES`, `CODEX_MAX_OUTPUT_BYTES`, `CODEX_MAX_EVENT_BYTES` | 1 MiB / 256 KiB / 4 MiB |

Другие 10 видимых имён в bundled каталоге конфигурируемы, но **не проверены реальным
запросом этого аккаунта**. Не считать bundled list разрешениями подписки.
Реального автоматического соответствия haiku/sonnet не вводилось. Исчерпание лимита,
устойчивость 24/7, доступ из реального launchd окружения, throughput/качество на пачках
и все live интеграции остаются задачами последующих этапов. Absolute binary fallback
решает отличие PATH, но сам по себе не доказывает launchd auth/network доступ.

### Выполненные проверки

- Обычные pytest теперь блокируют реальный Codex в общем subprocess seam
  `tests/conftest.py`; тесты адаптера подменяют его только локальным Python fake.
  Fake создаёт настоящие pipes/process groups, без модельных запросов.
- `scripts/run_tests_isolated.py` запускает pytest в отдельном процессе с пустыми
  credentials/сессиями, временными HOME/Codex/DB/Google/VK путями, блокировкой socket
  connect/connect_ex/create_connection/sendto и внешних subprocess. Разрешён только
  локальный тестовый `fake_codex.py` под временным pytest каталогом. `DRY_RUN=0`
  сохранён внутри этой изоляции; live .env не меняется.
- `.venv/bin/python scripts/run_tests_isolated.py --tb=short` → **282 passed**:
  исходные 242 + 40 новых. Проверены запрос/stdin/argv/cwd/env, preflight/version/tools,
  strict JSON/текст, ошибки и reset/изоляция потоков/async tasks, timeout/cancel,
  убийство parent+child (включая уже вышедший parent), output limits,
  резерв/приоритет live, заполненный catcher executor и отмена/таймаут его очереди.
- Реальный `.venv/bin/python scripts/codex_smoke.py`: только нейтральный connectivity
  probe, ChatGPT subscription, модель `gpt-6.2-sol`, JSON `{"status":"ok"}`.
  Первая успешная проверка: **5.437 с**, без API credentials, с preflight 0 tools.
  Обычный sandbox запретил инициализацию in-process app-server (`Operation not permitted`);
  использована штатная escalation, одобренная пользователем, без обхода ограничений.
  Итоговая проверка после завершения адаптера: **5.284 с**, `ok=true`,
  `auth_confirmed_by_cli=chatgpt`, тот же JSON и пустая ошибка. Это два нейтральных
  запроса за этап, не нагрузочный тест. CLI принял запрошенную `gpt-6.2-sol`;
  отдельное server-reported поле model в финальном JSON CLI не предоставляет,
  поэтому независимая проверка внутреннего маршрута модели не заявляется.
- Установка jsonschema из sandbox сначала упёрлась в DNS/network; повторена через
  штатную одобренную escalation. Другие зависимости проекта не обновлялись.
- Сравнение содержимого `sources.tar.gz` baseline с текущими файлами подтвердило:
  из существовавших на baseline файлов изменены только config.py, requirements.txt,
  tests/conftest.py. Все чужие бизнес-изменения и `.env` сохранились.
  `git diff --check` прошёл; новых секретных артефактов в git status нет.

**Handoff этапа 3:** в новой сессии подключить `catcher_pipeline` к общему адаптеру
с `priority="catcher"`, `CODEX_CATCHER_MODEL`/`CODEX_CATCHER_PREFILTER_MODEL`.
Задать схемы для предфильтра/экстракции/прочих JSON-результатов и явно развернуть
object envelope в прежний формат; не подменять ошибки на `[]`. Сохранить retry,
100/30/5, три прохода, processed/dedup/high-only, текущие worker/source настройки.
Фикстуры ошибок обновить под новый adapter seam, regression запускать только
постоянным isolated runner. `.env`/действующий backend не переключать и реальные
обходы не запускать. Следующую сессию создаёт координатор.

Rollback этапа 2: убрать только добавленные блоки config/requirements/conftest
и перечисленные новые файлы после проверки последующих изменений; обновление отчёта
откатывать адресно. Бизнес-файлы, .env и БД для этого восстанавливать не требуется.
Не использовать массовый reset/checkout и не перезаписывать пользовательский patch.

## Отчёт шага 3 — ловец через общий Codex CLI адаптер

Выполнен только этап 3, 23 ноября 2026. Изменены `catcher_pipeline.py`, комментарии
в `config.py`, `.env.example` и этот отчёт. Добавлен `tests/test_catcher_codex.py`.
Общий адаптер `codex_cli.py`, каталог моделей, зависимости, runner и существующие тесты
не изменялись. Все исходные пользовательские изменения сохранены; коммитов,
reset/stash/checkout не было. Действующий `.env` не менялся, backend по умолчанию
остаётся `claude_code`; служба не перезапускалась. Реальные CLI-инференсы, обходы,
TG/VK-сообщения, Google-отчёты и Megabitra push на этом этапе не запускались.

### Подключение и контракты

- При явном `CATCHER_LLM_BACKEND=codex_cli` вызовы `_llm` направляются только в общий
  адаптер по подписке ChatGPT с `priority="catcher"`. Предфильтр использует
  `CODEX_CATCHER_PREFILTER_MODEL`, П1 и заготовки — `CODEX_CATCHER_MODEL`.
  Дефолты обеих настроек остаются `gpt-6.2-sol`. API fallback при ошибке Codex нет.
  `describe_last_error` выбирает состояние Codex для этого backend.
- Предфильтр возвращает `{"items": [1, 4, 7]}`; П1 — `{"items": [{"n": 1,
  "reason": "повод", "confidence": "high", "from_ukraine": false}]}`; заготовки —
  `{"items": [{"n": 1, "opener_text": "текст"}]}`. У корня и вложенных объектов
  заданы `required` и `additionalProperties=false`; номера — положительные integer,
  confidence — enum high/maybe, from_ukraine — boolean. Только проверенный адаптером
  `items` преобразуется в прежний JSON-список для существующих обработчиков.
  Валидный `{"items": []}` считается успешным пустым результатом; ошибка `None`
  не превращается в `[]`.
- Формат ответа в Codex-промптах теперь объектный, без конфликтующего требования
  корневого массива. ICP, правила родителей/школьников, географии и стиль заготовок
  сохранены. Legacy-промпты после форматирования дословно совпадают со снимком
  начала этапа. `max_tokens` остаётся параметром старого API; лимиты Codex задаются
  в байтах общим адаптером, новое ограничение токенов не имитируется.
- `invalid_json` от строгого валидатора П1 получает прежнюю одну повторную попытку;
  повторный неуспех возвращает `([], False)`. Лимит подписки, timeout и auth failure
  сразу дают ошибку прохода без API/legacy fallback. Сбой предфильтра по-прежнему
  пропускает всю пачку к П1 с `ok=False`; обработанной её может сделать полноценный
  успешный П1. Сбой одного из трёх проходов П1 оставляет его пачку в очереди даже
  при сохранении находок других проходов. Ошибка заготовки сохраняет кандидата
  с пустым текстом, который дописывается следующим обходом.
- Сохранены 100 сообщений предфильтра, 30 основного разбора, overlap 5, три порядка
  direct/reverse/shuffled, 4 catcher workers и 3 sources. Общий limiter адаптера
  остаётся 5 slots / 1 live reserve. Сами функции merge, processed, author dedup,
  high-only и географического отсева не изменялись.

### Проверки и границы достоверности

- Фактический runner: **`scripts/run_tests_isolated.py`** (не
  `run_isolated_tests.py`). Финальная команда:
  `.venv/bin/python scripts/run_tests_isolated.py --tb=short` → **305 passed in 7.99s**
  (282 прежних + 23 новых). Внутри runner временные HOME/DB/Codex/Google/VK пути,
  пустые credentials/сессии, заблокированные sockets и внешние subprocess,
  `DRY_RUN=0`; рабочие настройки не переключаются.
- Новые интеграционные тесты проходят цепочку catcher → настоящий общий адаптер,
  его object schema validation/error state → явно подменённый `_run` transport.
  Fake возвращает version/preflight и модельный JSON, не запускает реальный CLI;
  общий запрет `_spawn` из conftest сохранён. Legacy CLI/API seams дополнительно
  падают при любой попытке fallback. Проверены запросы двух **разных тестовых**
  моделей (gpt-6.2-sol / gpt-6.2-astra), catcher priority, все три схемы и unwrap,
  reply context, успешный пустой ответ, неверные типы/поля/envelope, один JSON retry,
  лимит/timeout/auth, merge трёх порядков, обратное сопоставление номеров,
  повтор без дублей после частичного сбоя, author dedup между источниками с учётом
  contacted, high-only/география и retry заготовки без повторного П1.
  Отдельный сценарий на 105 синтетических сообщениях проверяет предфильтр 100+5,
  четыре основные пачки по 30 с overlap 5 и все 12 проходов.
- Сравнение SHA-256 всех существовавших неигнорируемых файлов со стартовым снимком
  подтвердило изменения только перечисленных четырёх существующих файлов;
  отдельно проверено точное совпадение `.env`. AST-сравнение подтвердило неизменность
  бизнес-функций ловца вне provider call sites. `git diff --check` прошёл;
  существующие тесты не переписывались ради новой структуры.
- Это изолированная проверка интеграционного кода, **не доказательство живого
  качества/throughput на подписке**. В частности gpt-6.2-astra использована только
  как отличимый тестовый параметр, а не новая проверенная модель аккаунта.
  Реальный smoke gpt-6.2-sol остаётся результатом этапа 2. Replay ловца, качество
  отбора/заготовок и лимиты подписки проверяются на этапе 6; launchd — на rollout.

**Handoff этапа 4:** в новой сессии подключить продавца и guard (`llm.py` и нужные
call sites) к общему `codex_cli.py`, прочитав его контракты из отчёта шага 2.
Использовать явный `LLM_BACKEND=codex_cli`, пока сохранить legacy default до rollout.
Весь новый ИИ только через подписку, без API fallback. Для async-кода использовать
`acall_text`/`acall_json`, не терять ContextVar ошибок через простой to_thread.
Сохранить guard → score → reply/contact, retry/тишину при сбое и manual handoff,
правила цены/приветствия/«только переписка»/80+ и отсутствие дублей заявки.
Общие схемы ловца и priority catcher уже подключены — не переписывать их.
Не менять `.env`, не перезапускать службу и не выполнять реальных отправок/обходов.
Тесты — только через `scripts/run_tests_isolated.py`, meaningful новые scenarios
плюс полный regression. Следующую сессию создаёт координатор.

Rollback этапа 3: стартовые адресные копии четырёх изменённых файлов и manifest
сохранены в игнорируемом `backups/openai-migration-stage3-start/`; `.env` туда
не копировался, сохранён только его hash. Сравнить текущие файлы с этими копиями,
убрать только изменения этапа 3 и новый `tests/test_catcher_codex.py`, сохранив
последующие нужные правки. Не восстанавливать целые файлы без сравнения.
Общий адаптер этапа 2, рабочие `.env`, БД, очередь и службу для этого не трогать.


## Отчёт шага 4 — продавец, guard, скоринг и КП через подписку

Выполнен только этап 4, 23 ноября 2026. Изменены `llm.py`, `guard.py`, `pipeline.py`,
`kp.py`, `alerts.py`, `main.py`, `agent_menu.py`, `codex_cli.py`, комментарии `config.py`,
`.env.example` и этот отчёт. Добавлен `tests/test_sales_codex.py` (38 тестовых случаев).
Существующие тесты, ловец, prompts, каталог/цены и зависимости не переписывались.
Все исходные чужие изменения сохранены; reset/stash/checkout и коммитов не было.
Рабочий `.env` не менялся, default `LLM_BACKEND=anthropic` сохранён до этапа 7.
Служба не перезапускалась, `main.py` как приложение не запускался. Реальных запросов
Codex/Anthropic, обходов, TG/VK-сообщений, Google-отчётов и Megabitra push не было.

### Подключение и контракты

- `llm.py` сохраняет sync `call_text`/`call_json`/`available`/`reset_thread_state`/
  `thread_call_failed`/`describe_last_error`, добавляет async `acall_text`/`acall_json`.
  При явном `LLM_BACKEND=codex_cli` они вызывают только общий subscription adapter,
  `priority="live"`, модель **CONFIG.codex_model** (`CODEX_MODEL`, default gpt-6.2-sol).
  Legacy `model`/`max_tokens` не переносятся в CLI; Anthropic client даже не создаётся.
  При ошибке, неизвестном backend или отсутствующем CLI нет API/legacy fallback.
  API-ключ не нужен: `available`/`alerts.llm_configured` означают настроенный backend,
  а не подтверждённую связность/auth. Codex остаётся configured и при сбое binary,
  чтобы ошибка привела к очереди retry, а не включила эвристические автоответы.
- Все JSON call sites проверены: `guard.check`/`acheck` используют **GUARD_SCHEMA**
  (`is_injection`: boolean, `reasoning`: string); `pipeline.score_message`/
  `ascore_message` — **SCORE_SCHEMA** (integer 0..100, band enum, reasoning string,
  обязательные boolean refusal/trust_doubt/greeting); `kp.estimate_from_dialog`/
  `aestimate_from_dialog` — **KP_SCHEMA** (subjects/weeks: положительный integer|null,
  hours_per_week: положительный number|null). Все поля required, корень object,
  additionalProperties=false. В Codex JSON без явной схемы отклоняется до запуска.
  Временный legacy JSON путь сохранён совместимым до cleanup.
- Преобразование в прежние GuardResult/ScoreResult/KpEstimate централизовано и общее
  для sync/async. Успешный скоринг сохраняет **source="llm"**; band вычисляется
  только по числу, включая порог 80 даже при неверной метке band от модели.
  Валидные null-параметры КП сохраняют needs_estimator; ошибка структуры/вызова
  возвращает None и не создаёт заявку/ориентировочную цену из дефолтов.
  `extract_order` не имел отдельного LLM JSON-вызова: выбор тарифа/отдела/цены остаётся
  детерминированным каталогом; для репетитора проверенная KP_SCHEMA преобразуется
  в прежний ExtractedOrder. Новую модельную классификацию тарифа не добавляли.
- В общем `codex_cli.py` исправлена коллизия поля **refusal**: schema-declared boolean
  в скоринге означает отказ клиента, а не технический отказ модели. Настоящий refusal
  event и незаявленный refusal payload по-прежнему отклоняются; неверный тип
  заявленного поля отклоняется валидатором. Существующие adapter tests сохранены.
- Ошибка фасада — immutable StepError в ContextVar текущего worker/task, с кодом,
  безопасным описанием и категорией outage. `thread_call_failed` видит также
  invalid_json/refusal/incomplete/empty. `alerts.run_llm_step` возвращает прежнюю
  пару (result, outage), отделяя эти непригодные ответы от сетевого/лимитного сбоя.
  При sync-вызове описание нужно читать в том же worker; новый `arun_llm_step`
  явно переносит legacy error snapshot в owning async task. Для Codex он вызывает
  async бизнес-шаг прямо в этой task через cancellable `codex_cli.acall_*`.
  Глобальный `last_error` оставлен лишь для legacy compatibility, Codex в него
  не пишет и не читает его для оповещений. Сырые ответы, prompts и stderr не логируются
  фасадом; legacy ошибки тоже очищены от payload/traceback перед логом.
- `main.process_lead_text` использует `arun_llm_step` для guard/score/touch/closing/
  trust/extract. Сеть/auth/лимит → тишина + очередь + безопасное уведомление;
  invalid_json/refusal/incomplete/empty → тишина + очередь без outage-уведомления.
  Очередь повторяется штатным `retry_missed_replies`. В Codex режиме touch и КП
  не заменяются шаблоном/ценой по умолчанию при сбое. Каталог/получение цен в async
  ветках вынесены в worker отдельно от inference, чтобы не блокировать event loop.
- UI `agent_menu.system_status` показывает выбранный provider и configured без
  проверки Anthropic key; собственный LLM агента пока остаётся задачей этапа 5.
  `.env.example` поясняет явный выбор backend и независимость от legacy модели/ключа.

### Конкурентная обработка одного лида

Дополнительная проверка по уточнению координатора **воспроизвела две заявки вместо
одной** в двух сценариях: два быстрых входящих TG-сообщения одного лида и входящее
вместе с retry, когда первый запрос завис на извлечении параметров репетитора.
Оба теста сначала упали на COUNT(orders)=2, затем прошли после исправления.

`main.process_lead_text` теперь владеет per-lead asyncio.Lock на весь шаг обработки,
общим для TG/VK/retry. После ожидания заново читает запись из БД: следующий входящий
использует историю с предыдущим ответом и актуальные manual/block flags. Retry
дополнительно сверяет роль последнего хода, текст и весь snapshot: уже отвеченный
или заменённый новым входящим снимок повторно не обрабатывается. Idle locks освобождаются
через WeakValueDictionary; разные лиды сохраняют параллельность. Проверены одна заявка,
один KP-вызов, отсутствие повторного ответа от устаревшего retry и свежий контекст
следующего скоринга. Это сериализация отдельных реплик, без изменения бизнес-правил
и без объединения нескольких входящих в один ответ. Блокировка действует в одном
asyncio-процессе текущей архитектуры; multi-process deployment здесь не заявляется.

### Проверки и границы достоверности

- Новые 38 случаев: реальная цепочка sales → общий адаптер → jsonschema validator,
  с fake `_run` transport для version/preflight/inference. Настоящий CLI, сеть и
  внешние отправки запрещены общим runner/conftest. Попытка Anthropic fallback
  дополнительно падает локальным seam. Проверены модели/priority, schemas/source,
  guard-before-score/injection, 80+/контакт/manual/без кассира/одна заявка,
  «только переписка» в TG и VK, contact-unasked, согласие при низком score,
  приветствие без дублей/спам, trust/refusal/objection, invalid schema/JSON → retry,
  incomplete/refusal events, network/auth/subscription errors, missing CLI,
  no-template/no-default-price, null КП, task/thread isolation, legacy error bridge,
  отмена async с cleanup, независимые лиды и обе гонки одного лида, feature defaults.
- Точечные проверки после изменений прошли. Финальный полный regression один раз:
  **`.venv/bin/python scripts/run_tests_isolated.py --tb=short` → 343 passed in 8.12s**
  (305 прежних + 38 новых). Runner использовал временные HOME/DB/Codex/Google/VK,
  пустые credentials/сессии, блокировку sockets/внешних subprocess и DRY_RUN=0.
- `git diff --check` прошёл. Сверка SHA-256 всех существовавших неигнорируемых файлов
  со стартовым manifest подтверждает изменения только перечисленных 11 существующих
  файлов; отдельно проверено точное совпадение `.env`. Новый файл только тестовый.
  Backup остаётся ignored; секретные артефакты в git status не добавлялись.
- Это проверка кода, **не живой модели или интеграций**. Отличимая gpt-6.2-astra
  используется только как параметр fake transport; проверенной моделью подписки
  остаётся gpt-6.2-sol из нейтрального smoke этапа 2. Качество интерпретации, реальные
  schema responses, полный latency guard+score+reply и лимиты проверит этап 6.

**Handoff этапа 5:** новая сессия только для `agent_bot.py` и связанных agent call sites.
Заменить AsyncAnthropic/tool_use на application-driven строгий JSON action envelope
через общий `codex_cli.acall_json`, `CODEX_AGENT_MODEL`, priority live. Инструменты
исполняет приложение по allowlist с проверкой аргументов/повторов/MAX_TOOL_ROUNDS;
Codex остаётся tool-free. Сохранить историю, фоновые задачи, whitelist операторов и
текущую логику отчётов; fake tools без отправок. В системном prompt/README исправить
устаревшие кассир/VK first-message инструкции. Схемы/error bridge и ловец этапов 2–4
не переписывать. Boolean refusal в schema — business flag, настоящий model refusal
остаётся ошибкой. Не менять `.env`, не перезапускать службу. Проверки — через
`scripts/run_tests_isolated.py`; новую сессию создаёт координатор.

Для **replay этапа 6** отдельно измерить три последовательных inference guard+score+
reply, качество score flags и KP nullable полей на gpt-6.2-sol. Воспроизвести на
безопасных копиях с задержкой модели два быстрых TG-входящих одному лиду и concurrent
retry во время KP extraction: одна заявка/карточка, без устаревшего повторного ответа,
следующая реплика видит свежую историю. Отдельно проверить, что очередь одного лида
не задерживает другого и что subscription limit оставляет лидов на retry. Во внешние
сервисы при replay не отправлять; launchd/auth/контролируемые интеграции — этапы 7–8.

Rollback этапа 4: сравнивать адресные копии перечисленных файлов в ignored
`backups/openai-migration-stage4-start/` со свежим кодом и убирать только правки этапа 4.
Стартовые manifest/status и копия адаптера проверены по hash; `.env` сохранён только
как hash. Новый `tests/test_sales_codex.py` убирать лишь с учётом последующих нужных
правок. Не делать массового reset/checkout и не восстанавливать весь файл поверх
чужих изменений. `.env`, БД, очереди, ловец и службу для rollback кода не трогать.

## Отчёт шага 5 — агент оператора через подписку Codex CLI

Выполнен только этап 5, 23 ноября 2026. Изменены `agent_bot.py`, `agent_menu.py`,
`config.py`, `README.md`, `.env.example` и этот отчёт. Добавлен
`tests/test_agent_codex.py` (53 тестовых случая). Сохранены все исходные чужие правки;
reset/stash/checkout и коммитов не было. Рабочий `.env` не менялся, служба не
перезапускалась, `main.py` как приложение не запускался. Реальных запросов к модели,
обходов, TG/VK-сообщений, Google-документов и Megabitra push не выполнялось.

### Выбор backend и протокол

- В исходном `config.py` был `codex_agent_model`, но **не было** настройки backend
  агента. Добавлен независимый `AGENT_LLM_BACKEND`, default **anthropic** до rollout.
  При явном `codex_cli` `answer` вызывает непосредственно `codex_cli.acall_json`,
  модель **CONFIG.codex_agent_model**, priority **live**. Настройка продавца
  `LLM_BACKEND` на выбор агента не влияет; legacy `AGENT_MODEL`/API-ключ не нужны
  Codex-ветке. Неизвестное значение — безопасная ошибка до любого inference.
  AsyncAnthropic/tool_use остаётся только в явной legacy-ветке для переходного
  периода; удалить её вместе с зависимостями нужно на этапе 8. API fallback нет.
- `AGENT_RESPONSE_SCHEMA` — строгий object envelope с обязательным `response`.
  Внутренний anyOf разрешает **либо** `{kind: "final", text: непустая строка}`,
  **либо** `{kind: "tools", calls: [...]}`; совместить финал с действиями нельзя.
  Каждый call содержит обязательные id/name/arguments; варианты name/arguments
  строятся из существующих `TOOLS`, additionalProperties=false на каждом объекте.
  Пустые/пробельные финалы, неизвестные инструменты, пропущенные/лишние поля,
  неверные типы/enum, недопустимые границы аргументов отклоняются.
  Границы limit/source_ids/since_days/query соответствуют описаниям инструментов;
  сами бизнес-функции и их прежние ограничения сохранены.
- Общий адаптер действительно проверяет ответ через jsonschema. Дополнительно
  агент проверяет **всю пачку** и соответствие повторных id до первого действия.
  Инструменты выполняет существующий `_execute_tool`, CLI built-in tools не
  используются. Максимум 8 вызовов в пачке и прежние MAX_TOOL_ROUNDS=8 inference
  rounds, включая конечный ответ; при исчерпании нет подстановки «Готово».
- В каждый следующий inference передаются полная provider-neutral история,
  исходный user_text, все model_action и application_tool_result текущего вопроса
  с call_id/name/content/is_error. Они сериализуются только во входные данные
  адаптера, не в standing instructions. Аргументы, тексты лидов и полученные
  результаты не получают новых привилегий. Модель не получает машину, сеть,
  файлы или коннекторы; доступ к внешним сервисам остаётся в коде приложения.

### Повторы, ошибки, история и конкурентность

- В пределах одного вопроса результаты повторного id переиспользуются. Для
  **start_catcher_run/export_leads** дополнительно кешируется семантическая пара
  name/arguments независимо от id и порядка/дублей source_ids. Повторное сообщение
  модели с тем же действием не запускает второй обход/Google-экспорт. Изменённые
  аргументы того же id останавливают весь новый batch до его выполнения.
- Ошибка CLI/подписки/schema, отказ/незавершённый ответ, использование встроенного
  инструмента или ошибка приложения останавливают вопрос без записи успешной
  пары в историю. Tool errors (и is_error=true, и JSON с error) завершают цикл
  сразу: дальнейшего inference/автоматического повтора действия нет. Оператору
  предлагается проверить результат в меню перед новым вопросом.
  Ошибки исполнения инструментов очищены от сырого exception payload в ответе
  и логе. Codex-ветка **не вызывает llm._remember** и не смешивает её ошибки с
  Anthropic.APIError; используется безопасное описание task-local ошибки адаптера
  либо AgentFailure. Непредвиденная ошибка сообщает об общем сбое без payload.
- Дедупликация действует только внутри текущего вопроса в одном процессе. Она
  **не является** постоянным exactly-once журналом между отдельными вопросами,
  отменой/рестартом или независимыми действиями через меню. Уже выполненное
  приложение не откатывается при последующем сбое модели; фоновый обход может
  продолжаться. Отмена ожидания thread-based Google-экспорта также не гарантирует
  отмену уже начатого внешнего действия. Поэтому уведомление требует сначала
  проверить меню, а не обещает, что ничего не произошло.
- `answer` сериализован per-chat asyncio.Lock на весь load → inference/tools →
  атомарное сохранение user+assistant. Следующий вопрос видит предыдущий ответ;
  разные чаты остаются параллельными. Idle locks убираются WeakValueDictionary.
  `/new` использует тот же lock через `reset_history`, ждёт текущий вопрос и
  очищает историю после его завершения; поздняя запись старого вопроса её не
  восстанавливает. В постоянную `agent_history` не пишутся provider-specific
  action/result blocks, неуспешные вопросы и технические ошибки.
- Whitelist операторов и меню с подтверждениями сохранены. Фоновые задания,
  общий учёт занятых платформ, экспорт через worker и итоговое уведомление не
  переписаны. Typing task при завершении/отмене отменяется и дожидается cleanup;
  отмена CLI дожидается cleanup общего адаптера и освобождает lock.
- `agent_menu.system_status`/render показывают продавца и агента отдельно;
  configured означает выбранный backend, **не** подтверждённую авторизацию/связность.
  SYSTEM_PROMPT/README исправлены: кассир выключен, горячий лид → сбор контакта и
  специалист, «только переписка», manual_mode, VK first message через операторскую
  кнопку/vk_first_outbox, независимые расписания и Codex без API-ключа.
  README и `.env.example` показывают явный выбор трёх backend и CODEX_AGENT_MODEL,
  сохраняя legacy defaults до назначенного rollout.

### Проверки и границы достоверности

- Новые **53 случая** используют fake `_run` transport общего адаптера с настоящей
  проверкой схемы и fake application tools; реальный CLI, сеть и внешние действия
  блокируются runner/conftest. Попытки `_anthropic` и llm._remember в Codex-ветке
  дополнительно запрещены тестовыми seams. Проверены прямой финал; все 9 tools →
  результат → финал; данные и корреляция в контексте следующих rounds; invalid
  envelope/unknown tool/тип/enum/границы/лишние и пропущенные поля; отказ всего batch;
  subscription/auth/timeout/schema/unavailable; refusal/incomplete/built-in tool
  events; безопасные tool exceptions/JSON errors; предел циклов; повторы в пачке,
  следующем round, с новым id и переставленными source_ids; конфликт id;
  история только успешных пар, независимый backend/model/priority, legacy history,
  whitelist; разные операторы и свежая история одного; отмена worker/typing,
  ожидающего вопроса и освобождение lock; /new во время inference.
- Отдельный тест проходит настоящий start_catcher_job → _catcher_job с fake
  run_sources и Google writer: answer возвращается до завершения задачи, duplicate
  не запускает её снова, после завершения один экспорт/уведомление и cleanup jobs.
  Также проверены параллельные успешный/ошибочный вопросы разных операторов без
  смешивания error state и отдельный статус backend агента без API-ключа.
- Targeted: `.venv/bin/python scripts/run_tests_isolated.py tests/test_agent_codex.py --tb=short`
  → 50 passed, затем 52 passed после добавления фоновой/task-local проверок.
  Финальный полный regression после последнего теста статуса:
  **`.venv/bin/python scripts/run_tests_isolated.py --tb=short` → 396 passed in 8.64s**
  (343 прежних + 53 новых). Предыдущий полный прогон до дополнительных проверок —
  393 passed; повтор обоснован новыми сценариями/изменением status UI.
  Runner: временные HOME/DB/Codex/Google/VK, пустые credentials/сессии,
  заблокированные sockets и внешние subprocess, DRY_RUN=0 внутри изоляции.
- SHA-256 manifest стартового снимка подтверждает изменения только шести
  перечисленных существовавших файлов; новый файл только tests/test_agent_codex.py.
  `.env` совпадает точно. AST-сверка подтверждает неизменность инструментов/фоновых
  бизнес-функций, кроме безопасного описания исключения в `_execute_tool`.
  Из прежних определений agent_menu менялись только system_status/render_system/cmd_new.
  `git diff --check` прошёл. Стартовые копии находятся в ignored backup, секретные
  файлы не добавлялись в git status.
- Это **не проверка живой модели/интеграций**. gpt-6.2-astra — отличимый параметр
  fake transport; проверенной нейтральным smoke этапа 2 остаётся gpt-6.2-sol.
  Поддержку этого конкретного nested-anyOf envelope живой моделью/CLI, трактовку
  операторских просьб, качество финалов и реальную задержку нескольких rounds
  должен проверить replay этапа 6. Тесты не подтверждают реальные TG/VK/Google,
  launchd environment, доступность подписки или её лимиты.

**Handoff этапа 6:** координатор создаёт новую сессию для безопасного replay всех
ролей на частных копиях и фиксированных примерах. Код миграции готов для явного
codex_cli, но runtime/defaults ещё legacy. Не менять рабочую `.env`, не запускать
main.py/службу/обходы/отправки/Google/Megabitra. Реальный inference — только через
подписку, с обычным sandbox escalation при отказе, без API/fallback; все application
side effects при replay подменить безопасными fake/record-only реализациями.

Для агента отдельно проверить живой nested-anyOf schema: прямой вопрос, list_sources
→ выбор источника → запрошенный запуск с **fake** application result → финал,
повторное действие, tool error, пустой/неподходящий ответ, лимит rounds, новая реплика
со свежей историей и /new; измерить суммарную задержку нескольких CLI calls.
Убедиться, что данные из сообщений не превращаются в команды, а неудачный вопрос
не утверждает успеха. Подтвердить качество описания manual/кассир/VK-кнопка/расписания.
Для ловца/продавца сохранить все требования handoff этапов 3–4, включая три прохода,
high-only/географию, guard+score+reply/KP nullable, пропуски для retry, обе гонки
одного лида без дубля заявки и независимый прогресс разных лидов. Снять обезличенный
отчёт качества/latency/лимитов и только затем передавать rollout этапу 7.

Rollback этапа 5: адресные копии шести существовавших файлов и manifest/status
сохранены в `backups/openai-migration-stage5-start/`, `.env` — только hash.
Сравнить с текущим кодом и убирать только правки этапа 5; tests/test_agent_codex.py
удалять лишь с учётом дальнейших нужных изменений. Не восстанавливать целые файлы
поверх чужих правок. Общий адаптер, ловец/продавец, рабочая `.env`, БД, очереди и
служба на этом этапе не менялись и для rollback кода их трогать не требуется.

## Отчёт шага 6 — настоящая подписка, replay, latency и handoff

Выполнен только этап 6. Полный обезличенный отчёт с исходными JSON-ответами,
ошибками ранних попыток, метриками и границами доказательств:
[codex-replay-stage6-report.md](codex-replay-stage6-report.md),
[машиночитаемый итог](codex-replay-stage6-summary.json).

### Файлы и минимальные исправления

- Добавлен `scripts/codex_replay.py`: explicit `--allow-live-codex`, временные
  HOME/DB, чистый env с тремя backend=codex_cli до config import, application
  sockets/external subprocess/SQLite вне temp запрещены; настоящий CLI получает
  только subscription auth. `main` используется библиотечно; FakeEvent,
  record-only alerts/cards, fake `_execute_tool`, запрет API/Claude/Megabitra.
  Части: catcher, sales, agent, concurrency, races; адресные opener_style,
  contact_completion, boundary_smoke. Бюджет одного запуска ограничен 60.
- Fixtures: `scripts/fixtures/codex_replay.json` — 40 вручную размеченных
  синтетических сообщений; `codex_replay_prices.json` — неизменённый публичный
  прайс из baseline `meta.site_prices`, без чтения людей/переписок из live БД.
- `catcher_pipeline.py`: только OPENER_STYLE и примеры, явные «Вы/Ваш» с заглавной
  буквы после наблюдаемого отклонения в 15 openers. Отбор/три прохода не менялись.
- `agent_bot.py`: `_CODEX_PROTOCOL` поясняет JSON-заявки приложения и порядок
  stats/list_sources/start. Самостоятельно этого уточнения оказалось недостаточно.
- `codex_cli.py`: `_BOUNDARY` различает запрещённые built-in CLI tools и допустимый
  schema-declared JSON application action. Все отключения capabilities, schemas,
  allowlist, preflight и отказ на реальные tool events сохранены. После этой правки
  агент действительно начал выдавать actions вместо ссылок на меню. API fallback нет.
- `tests/test_codex_replay.py`: 5 meaningful тестов opt-in, env/audit/socket/DB
  ограничений, бюджета, неполного отчёта и точного recovery без live fallback.
  Recovery fingerprint включает standing, schema, **общую boundary**, модель,
  effort, priority и CLI version; fixture hashes обязательны, все записи должны
  быть потреблены. Исторические ранние записи без fingerprint текущий runner
  намеренно не принимает. `tests/test_agent_codex.py`: новый тест запрещает
  выполнение application action при CLI command_execution event даже с валидным JSON.
- В `docs/codex-replay-stage6-*.json` сохранены sanitized raw reports, включая
  неудачные ранние attempts; последующий успешный отчёт их не скрывает. Report
  recovery ловца — восстановление исторической проверки, не новый inference.

### Что действительно проверено

- **70 реальных inference** по ChatGPT subscription, запрошенная gpt-6.2-sol,
  0 API/Claude. Выше ориентировочных 40–60 из-за двух неудачных agent-итераций и
  адресных проверок исправлений; полный повтор всего корпуса не делался. Каждый
  inference включает version + offline prompt-input + exec: 210 CLI subprocess,
  не считая отдельных login-status probes. Ошибок реального transport/schema не было.
- Ловец: предфильтр 25/40, три прохода, **20/20 известных родителей, 0 лишних**, 20
  карточек/40 processed, author dedup, openers, повтор без новых вызовов. Ошибка SQL
  сборщика отчёта после 6 inference исправлена на `catch_candidates`; проверка на
  temp DB восстановлена из точных сохранённых результатов до prompt edits, без
  дополнительных запросов. Исходный дамп сохранён. Это не оценка полноты вне выборки.
- Sales: реальный guard → score → reply, greeting once, цена из фиксированного
  кэша только по вопросу, format objection отдельно от refusal=true/declined,
  trust + fake alert без выдуманного номера лицензии, KP nullable/needs_estimator,
  model-detected injection blocked. Phone → name → одна карточка/manual_mode;
  VK text-only → текущий контакт без номера; кассир выключен.
- Два быстрых TG-входящих одному лиду: второй score видит свежий ответ. Concurrent
  retry + входящее во время настоящего KP extraction: одна заявка/карточка,
  устаревшего повторного ответа нет. Другой лид продвинулся до снятия искусственной
  задержки после inference. Перекрывающиеся turn spans не суммировать как число calls.
- Агент после boundary fix: get_stats → fake result с injection → финал; list_sources
  → один fake start([71], tg, без документа) → финал; unknown source без запуска;
  свежая история и /new. Успешный повтор — 8 inference. Предыдущие 8 agent inference
  возвращали final без действий и считаются неуспехом, а не доказательством интеграции.
- 4 catcher + 1 live через настоящий адаптер: все завершились, общее окно 12,456 с,
  live 7,335 с. Последовательные guard+score+reply примерно 17,6–19,9 с. Нет обещания
  p95/p99, 24/7, безлимитности или работы launchd. Реальные TG/VK/Google/Megabitra
  не вызывались. Duplicate actions/tool error/round limit/timeout/subscription/auth
  failures проверены детерминированно regression, реальная квота не исчерпывалась.
- После общей boundary правки — узкий живой guard+score+reply и injection smoke
  (4 inference), без полного повторного анализа ловца. Финальный regression после
  всех изменений: **`.venv/bin/python scripts/run_tests_isolated.py tests --tb=short`
  → 402 passed in 8.36s** (396 прежних + 6 новых). Предыдущий полный — 402/8,62 с;
  финальный повтор обоснован изменениями runner. `git diff --check` прошёл.
  Промежуточная ошибка collection из-за `.py` backup исправлена переименованием
  его в `.py.before`, без удаления данных.

### Постоянный CLI и решение

App-bundled CLI 0.171.0-alpha.13, executable SHA-256
`3b6d00deea5fabc50ad34be1872b8e4ead1638d23c68fabb7837edc07f0cf1e0`.
Простой copy executable: SIGKILL (-9) на login status, 0 inference; причина не
установлена. Полная временная копия `CodexCLI.app`, сохраняющая layout/resources/
signature files, прошла ChatGPT auth и 20 настоящих inference. Это функционально
работающий кандидат независимого pin, но **подпись не подтверждена**:
`codesign --verify --deep --strict <original bundle>` и
`codesign --verify --strict <original executable>` оба вернули invalid signature
(code or signature have been modified), arm64. Результат не объявляется причиной
SIGKILL. Runtime не устанавливался; macOS security/quarantine/подписи не менялись,
глобального обновления ChatGPT не было. App-bundled путь остаётся подвержен
автообновлению; существующий version check должен fail closed.

**Handoff этапа 7: NO-GO для боевого переключения сейчас.** Функциональные проверки
приложения прошли; нерешённый блокер — постоянный проверяемый CLI artifact и
provenance/signature исходного bundle. Сначала подготовить постоянный независимый
pin: выяснить причину strict-signature failure либо получить официальный совместимый
artifact с проверяемой подписью/целостностью. Кандидат по функциональности — полный
bundle, не loose executable. Не отключать защиту и не обновлять глобально приложение.
На постоянном пути проверить hash/version, 0-tools preflight и нейтральный
subscription smoke, затем доступность в launchd environment. Изменение версии
требует повторной проверки capabilities/flags/schemas. Только после разрешения
блокера и проверок этапа 7 готовить свежий backup/rollback, переключение настроек
и контролируемый рестарт. Этап 8 и внешние интеграции здесь не выполнялись.

Воспроизводимый live runner command и адресные результаты — в полном отчёте.
Исторический recovery ловца не следует запускать текущим runner как проверку новых
prompts: его неполные fingerprint и изменившаяся boundary должны вызвать отказ.
Для нового полного replay использовать explicit opt-in, до 60 calls на запуск,
или только нужную упавшую часть; не анализировать raw/backlog целиком.

Rollback этапа 6: `backups/openai-migration-stage6-start/` содержит manifest/status,
адресные исходные `codex_cli.py`, `agent_bot.py`, `catcher_pipeline.py`,
`test_agent_codex.py.before`, копию этого плана; `.env` — только hash. Сравнение
manifest перед handoff подтвердило изменения только этих четырёх исходных файлов
и плана; `.env` точно совпадает. Убирать лишь правки этапа 6, учитывая дальнейшую
работу; новые runner/fixtures/reports/tests удалять только при ненужности и после
проверки зависимостей. Чужие изменения сохранены, reset/stash/checkout/коммитов нет.
Служба, live БД/очереди и конфигурация не менялись.


## Дополнение к шагу 6 — постоянный официальный runtime, Runtime GO

24 ноября 2026. Исторический NO-GO выше относится к app-bundled alpha и не
переписан. Блокер постоянного artifact теперь устранён отдельным ремонтом.
**Runtime GO для перехода к этапу 7; это ещё не Deploy GO.** Рабочая `.env`,
launchd, бизнес-БД/очереди и внешние действия при ремонте не изменялись.

### Происхождение и критерий доверия

Официальная [документация CLI](https://learn.chatgpt.com/docs/codex/cli) указывает
npm-пакет `@openai/codex` и репозиторий `openai/codex`. Из официального npm HTTPS
загружены [wrapper 0.172.0](https://registry.npmjs.org/@openai/codex/0.172.0) и
[darwin-arm64 0.172.0](https://registry.npmjs.org/@openai/codex/0.172.0-darwin-arm64).
Архивы/метаданные/публичные ключи сохранены в ignored `secrets/codex-runtime/0.172.0/`;
родитель runtime и каталог версии имеют режим 0700. Глобальная ChatGPT.app и другие
проекты не менялись. Runtime не зависит от автообновления приложения.

`codesign --verify --strict` сообщает invalid signature и у **точных байтов
официального npm archive**, хотя macOS запускает этот binary. Это не доказательство
локальной порчи относительно поставки. Причину Apple-signature failure внутри
официальной поставки не установили; причина SIGKILL прежней loose alpha также не
установлена. Developer ID / notarization не объявляются подтверждёнными.
Доверие этому standalone CLI установлено иначе: официальный npm namespace по HTTPS,
ECDSA registry signatures (по две у обоих пакетов), SHA-512 integrity архивов,
побайтовое совпадение установленного binary с архивом и закреплённый SHA-256.
Публичный ключ npm получен по HTTPS и закреплён в verifier; это доверие реестру,
не независимая проверка личности издателя. SLSA/Sigstore attestation сохранена для
аудита, её цепочка отдельно криптографически не проверялась.

Никакие подписи, quarantine или Gatekeeper не удалялись/не отключались, ad-hoc
resign не выполнялся. Apple-проверка не была скрыто подавлена: её результат выше
явно сохранён, а целостность официальной поставки проверена независимо.

Воспроизводимая offline проверка: `.venv/bin/python scripts/verify_codex_runtime.py`.
[Публичный manifest](codex-runtime-manifest.json) содержит версии, источники,
archive hashes и binary hash. Executable:
`secrets/codex-runtime/0.172.0/platform/package/vendor/aarch64-apple-darwin/bin/codex`,
SHA-256 `f30a99714dc984876864239ef60563949b1e21421a7c9180422f51fd39186bc6`.

### Совместимость и защита

`codex_cli.py` закреплён на 0.172.0 и указанный hash; перед **каждым настоящим
subprocess** проверяет binary, несовпадение → `artifact` fail closed. Даже явный
CODEX_BIN обязан совпасть. Default использует только project-private pin, без
PATH/app fallback. Version check и offline `debug prompt-input` сохранены:
0 tools, только ожидаемые developer/user blocks. Local --help подтвердил
--no-daemon, --ignore-user-config (auth сохраняется), --ignore-rules, --ephemeral,
--output-schema, --sandbox read-only и JSON event protocol. Конфигурация отключения
tools/MCP/hooks/skills/project docs/чужих инструкций и allowlist env не ослаблялась.
Локальный каталог моделей и бизнес-prompts/правила не изменялись. API/Claude нет.

`scripts/codex_replay.py` теперь по умолчанию использует pin, добавляет neutral_smoke,
CLI version и source hashes в evidence. Новые regression checks подтверждают отказ
изменённого binary и отсутствие PATH fallback. Весь код/чужие uncommitted сохранены;
исходные адресные копии и `.env` hash: `backups/codex-runtime-repair-start/`.

### Проверки и границы

- Offline verifier: SHA-512 архивов, ECDSA signatures и exact binary прошли.
- Offline preflight на реальном CLI 0.172.0 прошёл, tools=0, посторонних blocks=0.
- Первый обычный sandbox exec был запрещён ОС (`failed to initialize in-process
  app-server client: Operation not permitted`), inference не выполнился. Штатный
  require_escalated разрешил изолированные проверки; защита macOS не менялась.
- Отдельный [neutral smoke](codex-replay-runtime-neutral.json): ChatGPT auth,
  один реальный structured inference, ответ {items:[42]}, 5.676 с, без ошибок.
- [Узкий replay](codex-replay-runtime-verified.json): **17 новых real inference**,
  guard→score→reply (обычный ответ), injection blocked без ответа; agent get_stats
  → fake injected result → final, list_sources → ровно один fake start([71], tg,
  export=false) → честный final об имитации; unknown source без start; fresh history
  и /new. Все семь проверок прошли. Built-in tool events не было.
- 4 catcher + 1 live одновременно: пять правильных ответов, окно 7.071 с,
  live inference 5.653 с. Seller turn 21.023 с, три inference; это маленькая выборка,
  не p95/p99 и не гарантия 24/7/лимитов. Квота намеренно не исчерпывалась.
- `.venv/bin/python scripts/run_tests_isolated.py tests --tb=short`:
  **404 passed in 8.26s**. До полного прогона targeted 47 passed. `git diff --check`
  прошёл. `.env` SHA-256 точно совпадает со стартом ремонта.
- Итого ремонта: 18 успешных real ChatGPT inference, 0 API/Claude. Прежние 70
  остаются историей предыдущей alpha; полный корпус ловца/продавца на новой версии
  не повторялся. TG/VK/Google/Megabitra/launchd здесь не проверялись live;
  application side effects fake/blocked, временная БД, настоящие лиды не читались.

Команды успешных real проверок (с обычным sandbox escalation при отказе):

```sh
.venv/bin/python scripts/codex_replay.py --allow-live-codex --parts neutral_smoke --max-calls 1 --output docs/codex-replay-runtime-neutral.json
.venv/bin/python scripts/codex_replay.py --allow-live-codex --parts boundary_smoke,agent,concurrency --max-calls 25 --output docs/codex-replay-runtime-verified.json
```

**Handoff 7:** использовать уже установленный pin и explicit CODEX_BIN/модели;
сначала свежий private backup code/env и SQLite backup API, проверить auth/neutral
в launchd-like окружении, затем авторизованный controlled restart существующей
ru.og1.leads и безопасные read-only live health checks. Не начинать cleanup до Deploy
GO. Runtime rollback требует согласованной пары adapter/hash/artifact; alpha больше
не пройдёт новый hash check. Прежние копии не удалять. Бизнес-БД при rollback кода
никогда не восстанавливать поверх новых сообщений. Последующий cleanup — этап 8
в ещё одной новой сессии; текущий ремонт live не переключал.

## Отчёт шага 7 — боевое переключение, Deploy GO

24 ноября 2026, переключение **09:18:38 UTC / 01:18:38 America/Los_Angeles**.
В этой сессии выполнен только этап 7. Основание — новое прямое разрешение человека
«Да, переключить и завершить миграцию» на вопрос о переключении рабочего бота на
Codex по подписке, рестарте существующей службы и последующей очистке в отдельных
сессиях. Старые auto-review отказы предшествовали этому подтверждению; разрешённый
рестарт в данной сессии успешно прошёл штатную escalation. Новые чаты не создавались.

### Снимок и изменения

Private backup: `backups/openai-migration-stage7-start-20261124T091554Z/`, каталог
0700, файлы 0600, ignored. `sources.tar.gz` содержит 126 выбранных файлов текущего
кода, тестов, docs, scripts, templates/static; сохранены текущий patch/status/HEAD,
manifest с SHA-256, `.env.before` и launchd plist. Секреты и runtime не включались
в архив кода; `.env.before` хранится отдельно внутри private backup.
`og1_leads.sqlite3` получена через `sqlite3.Connection.backup` из `mode=ro`,
`quick_check=ok`. Сохранён private `rollout.json` с настройками и health evidence.

Изменены только `.env` и этот отчёт. До редактирования отчёта все 126 исходных
файлов побайтово совпадали с manifest снимка. Никакие прежние uncommitted changes
не откатывались, коммиты/reset/stash/checkout не выполнялись.

В `.env` добавлены/заменены ровно 13 ключей:

- `CATCHER_LLM_BACKEND`, `LLM_BACKEND`, `AGENT_LLM_BACKEND` → `codex_cli`.
- `CODEX_PROVIDER=chatgpt_subscription`; explicit absolute `CODEX_BIN` указывает
  на private официальный pin 0.172.0, описанный в дополнении Runtime GO.
- `CODEX_SUBSCRIPTION_HOME=/Users/onlajngimnazia/.codex`; auth не читался и не выводился,
  его проверял сам CLI.
- `CODEX_MODEL`, `CODEX_CATCHER_MODEL`, `CODEX_CATCHER_PREFILTER_MODEL`,
  `CODEX_AGENT_MODEL` → `gpt-6.2-sol`; `CODEX_REASONING_EFFORT=low`.
- `CODEX_MAX_CONCURRENCY=5`, `CODEX_LIVE_RESERVE=1`.

Сравнение parsed env подтвердило отсутствие других изменений. `DRY_RUN=0`,
`SCHEDULER_ENABLED=0`, отключённый кассир, credentials, бизнес-лимиты и очереди
сохранены. Legacy code/ключи оставлены для этапа 8 и rollback. API fallback нет.
Проверка в `env -i` подтвердила фактическое чтение всех трёх backend, моделей,
лимитов, private binary hash и allowlist окружения CLI без бизнес/API credentials.

### Проверки и наблюдение

| Проверка | Фактический результат | Граница доказательства |
| --- | --- | --- |
| Официальный runtime | `scripts/verify_codex_runtime.py` успешно перепроверил registry ECDSA, SHA-512 архивов и exact binary SHA-256 | Ранее документированный invalid Apple strict signature не скрыт; security/quarantine/signature не менялись |
| Подписка в launchd-like env | `scripts/codex_smoke.py` при `env -i`, минимальном PATH/HOME и explicit pin/home: ChatGPT login подтверждён CLI; один реальный structured inference `{status:ok}`, 11.977 с, gpt-6.2-sol, CLI 0.172.0, error=null | Это отдельный нейтральный процесс, не обращение реального лида и не доказательство лимитов/24×7 |
| Спокойный момент | Один main PID 89008, дочерних jobs перед сигналом нет; вторник исключён из daily catcher; pending обеих VK outbox=0; TG уже восстановился до рестарта | In-memory catcher task напрямую не инспектировался; решение основано на процессах, расписании, журнале и неизменных счётчиках |
| Контролируемый рестарт | `launchctl kill SIGTERM gui/501/ru.og1.leads`; старый uvicorn/боты/TG штатно завершились, exit=0; KeepAlive запустил PID 27043, runs 13→14 | Второй main вручную не запускался, plist и параметры launchd не менялись |
| CRM | GET `/login` → HTTP 200 до рестарта и в семи health samples после; startup complete, порт 8080 | Только read-only доступность login, без авторизованных бизнес-операций |
| TG и heartbeat | Userbot подключился 09:18:42 UTC, два бота начали polling; CATCH-UP=0. Heartbeat обновлялся каждую минуту, финальный 09:24:42 UTC | Ручных сообщений клиентам/операторам не отправляли; доставка пользовательского диалога не проверялась |
| Стабильность | Семь samples 09:19:23–09:22:24 UTC, один PID 27043, CRM 200; финальный read-only контроль 09:25:16 UTC | В 09:21:52 был один Telegram polling timeout; Connection established в 09:22:03, retry=1. Таймауты существовали до rollout и не связаны с новым LLM по имеющимся данным |
| VK | Штатный поллер инициализирован; в первом обычном цикле наблюдалось одно дерево Playwright/Chromium, принадлежащее main; к следующему sample дочерние процессы завершились, ошибок VK не было | Второй browser не открывали; успешность авторизации/read-list нельзя независимо подтвердить по тихому журналу. Ручных отправок/обходов не было |
| БД/очереди | Финальный live `mode=ro` quick_check=ok; source_chats 681, raw_messages 1 309 133, unprocessed 10 306, candidates 392, leads 201, orders 21, vk_first_outbox 21 — точно как в backup; обе pending outbox=0 | Содержимое сообщений/контактов не выводилось; live БД не восстанавливали и processed-флаги не сбрасывали |
| Ошибки LLM | После нового startup нет Codex CLI/Anthropic/claude -p/JSON ошибок, crash/restart loop не наблюдался | Реальных production LLM-запросов в тихом окне не наблюдали; рабочие backend подтверждены config, pin и нейтральным real inference |
| Regression | Код не менялся; `git diff --check` прошёл. Последние 404 isolated tests и 18 real inference на этом pin — результат предыдущего runtime repair | Полный replay/regression без новых изменений не повторяли; fake/temp DB evidence не выдано за live integration |

### Решение и rollback

**Deploy GO:** существующая `ru.og1.leads` переведена на Codex CLI по подписке,
запущена и прошла ограниченные live health checks. API/Claude не используются
выбранными backend. Нет обещания бесперебойной сети, безлимитности или 24/7.
Реальные TG/VK отправки, ready_bot delivery, Megabitra и Google Docs end-to-end
в этой сессии специально не инициировались; предыдущие application effects были fake.

Для rollback именно этапа 7 исходный код восстанавливать не требуется — он не
менялся. До новых изменений `.env` сверить текущий SHA-256 с `env_after_sha256`
в private `rollout.json`, восстановить `.env.before` атомарной заменой с правами
0600 и выполнить такой же controlled SIGTERM/KeepAlive restart в спокойный момент.
Если этап 8 или пользователь уже изменили env/code, сначала адресно согласовать
последующие изменения, не затирать весь файл старым снимком. Старые legacy настройки
в snapshot возвращают прежние backend; это аварийный rollback, не API fallback
целевого режима. **Live бизнес-БД не откатывать**, не подменять SQLite/WAL и не терять
сообщения после snapshot. Для runtime сохранить согласованную пару adapter/hash/pin;
alpha не пройдёт текущую проверку. Backup/baseline/repair artifacts не удалять.

**Handoff 8:** в новой отдельной сессии убрать legacy Anthropic/Claude адаптеры,
зависимости, активные ключи/настройки и устаревшие инструкции после проверки всех
references; сохранить provenance/pin и guards адаптера. Выполнить полный isolated
regression и финальную честную live/fake/unverified матрицу. Эта сессия очистку
не начинала; service health позволяет переходить к этапу 8. Не создавать тестовые
лиды/документы и не отправлять сообщения реальным клиентам без конкретного поручения.


## Отчёт шага 8 — cleanup, Codex defaults и end-to-end

24 ноября 2026. Перед любым изменением через `wait_threads` с `hostId=local`,
`timeoutMs<=50000` и актуальным afterCursor дождался успешного финала этапа 7
`01a20cd9-f072-7d02-bdb4-0d089518146d`: **Deploy GO независимо подтверждён**, блокеров
для cleanup не обнаружено. До этого читал только инструкции и ожидал; файлы/env/
службу не менял. Новые чаты не создавались, пользователю и внешним получателям
тестовые сообщения/лиды/Google-документы не отправлялись.

### Приватные снимки и область изменений

`backups/openai-migration-stage8-start-20261124T092803Z/` (0700, файлы 0600, ignored):
156 неигнорируемых файлов, `sources.tar.gz`, полный исходный working diff/status/HEAD,
manifest SHA-256, `.env.before`, launchd plist, `og1_leads.sqlite3` через
`sqlite3.Connection.backup` из `mode=ro`, quick_check=ok. Отдельно сохранены 1543 файла
**проектной** установленной Anthropic 1.8.0 (`anthropic-sdk.tar.gz`, manifest), затем
`uv pip uninstall --python .venv/bin/python anthropic --no-cache` удалил только SDK.
Обратных зависимостей Anthropic не было; остальные пакеты/глобальные приложения,
авторизации и другие проекты не менялись. Старые backups/runtime artifacts сохранены.

Перед рестартом создана ещё одна fresh `pre-restart.sqlite3` через backup API,
quick_check=ok, и `.env.after`. Живая БД не восстанавливалась, processed/cursors/
дедупликация не сбрасывались. Все первоначальные uncommitted сохранены в snapshot;
reset/stash/checkout/коммитов не было. Старый ключ остаётся только в закрытых
исторических snapshots; его отзыв у провайдера не выполнялся.

Удалены `claude_code.py`, Anthropic sync/async client и tool_use loop в `llm.py`/
`agent_bot.py`, старые ветки ловца и `anthropic>=0.34` из requirements.
`config.py`/`.env.example` теперь имеют Codex defaults для всех трёх ролей;
API-key/base-url/старые модели/CLAUDE_BIN из Config удалены. В live `.env` удалены
**ровно** `ANTHROPIC_API_KEY`, `LLM_MODEL`, `AGENT_MODEL`; parsed comparison не нашёл
других изменений. Telegram/VK/Google/Megabitra credentials и все бизнес-настройки
совпадают со стартом. Неизвестный/старый backend отклоняется без inference/fallback;
ошибка продавца сохраняет тишину и retry, ошибка ловца сохраняет очередь.

Адресно упрощены `alerts.arun_llm_step`, `_touch_result`, KP error guard и status UI.
Сохранены async task-local errors, cancellation, per-lead/per-chat locks,
приоритет live и limiter 5/1, очереди/manual handoff, 100/30/5, три прохода,
4 workers/3 sources. AST comparison со snapshot подтвердил: все функции main.py
и весь codex_cli.py неизменны; в бизнес-модулях менялись только provider/helper
границы, перечисленные в private `ast-changes.json`. Codex prompts ловца и schemas
сохранены по содержанию; удалены только legacy array formats. README изменён
содержательно и входит в prompt агента, поэтому agent replay повторён.

Обновлены README, AGENTS, project-context: действующая схема, private pin 0.172.0,
проверка/запуск, безопасное обновление согласованной пары artifact/hash/adapter,
лимиты и адресный rollback. Учебный `CLAUDE.md` и исторические отчёты сохранены как
данные, не рабочие инструкции. Тесты с fake SDK/Claude заменены содержательными
Codex сценариями; бизнес-тесты TG/VK используют async fake boundaries, тесты
адаптера/гонок — настоящую async реализацию и fake transport.

### Проверки и границы доказательств

| Уровень | Проверено на этапе 8 | Ограничение |
| --- | --- | --- |
| Runtime offline | `scripts/verify_codex_runtime.py`: registry ECDSA (по 2 signatures), SHA-512 обоих npm archives, exact binary/hash 0.172.0 прошли | Apple strict-signature invalid в точных official bytes остаётся известным; security/quarantine/signatures не менялись |
| Полный regression | `.venv/bin/python scripts/run_tests_isolated.py tests --tb=short` → **413 passed in 8.97s**, уже без установленного Anthropic SDK | Temp HOME/DB/VK/Google/Codex, пустые credentials, заблокированные network/CLI/external effects, DRY_RUN=0; это mocked проверки |
| Дополнительный handoff end-to-end | Две новые цепочки main → реальный ready_bot → fake feed; fake Megabitra ok/error, реальный payload builder, сохранение result/manual/ready_msgs, одна заявка, без дублей/потери карточки при ошибке | БД временная; никакой настоящий лид в Megabitra и сообщения в Telegram не создавались |
| Ошибки/legacy selectors | Снят SDK, нет runtime imports/API clients; старые/неизвестные backend не вызывают модель, сохраняют queue/history/retry | Реальный лимит подписки намеренно не исчерпывался; auth/timeout/errors детерминированы regression |
| Настоящая подписка | [Полный replay](codex-replay-stage8-live.json): **55 успешных inference**, ChatGPT auth, requested gpt-6.2-sol/low, CLI 0.172.0, **20/20 checks**, 0 transport/schema errors | Только synthetic inputs/temp DB; application TG/VK/Megabitra/Google effects fake/blocked; не production диалоги |
| Ловец real model | 40 сообщений, 21 размеченное сообщение/20 родителей, 20/20 unique parents, 0 лишних, все 40 processed только в temp DB; три прохода, author dedup, повтор без inference; 20 openers <=282 символов, без цен/строчных «вы/ваш» | Маленький фиксированный корпус, не population recall; окно 51.548 с |
| Продавец real model | guard→score→reply, greeting once, цена только по вопросу из fixed fixture, objection/refusal/trust/injection, nullable KP, phone→name→manual и VK text-only без запроса номера | Обычные тройки guard/score/reply 17.415–18.540 с; номер лицензии не выдуман. Это не p95/p99/24×7 |
| Агент real model | stats→fake injected result→final, list_sources→один fake start([71],tg,export=false)→final, unknown source без start, fresh history и /new | 8 inference; job указан тестовым. Реальные tools/schedules/export/Google здесь не вызывались |
| Конкурентность real model | 4 catcher+1 live, 5 корректных ответов, окно 4.893 с; два быстрых входящих видят свежую историю; concurrent retry/KP+incoming дают одну заявку/карточку без устаревшего повтора, другой лид продвигается | Уже работающие вызовы не прерывались; это маленькая выборка, не доказательство квоты/непрерывной доступности |

Первый full regression после cleanup был остановлен после массовых ошибок старых
fixtures/пустого CODEX_PROVIDER в runner. Исправлен runner: явные безопасные Codex
settings не зависят от присутствия live ключей в `.env`; legacy seams перенесены
на async/fake transport. Затем 399 passed/12 failures выявили оставшиеся старые
business stubs; после их переноса 411 passed (8.29 и 8.25 с), targeted новых цепочек
42 passed; финальный полный — 413/8.97 с. Старые проверки не выдаются за успех.

Обычный sandbox допустил login-status, но [первая попытка replay](codex-replay-stage8.json)
дала 14 `cli` errors, 0 успешных inference; успешное выполнение модели/расход квоты
этих попыток не подтверждены. Повтор через штатный `require_escalated` прошёл.
`/bin/ps` для read-only health был запрещён sandbox; штатная escalation разрешила
проверку. macOS protection не обходилась и не менялась.

Успешная команда:

```sh
.venv/bin/python scripts/codex_replay.py --allow-live-codex --parts catcher,sales,agent,concurrency,races --max-calls 60 --output docs/codex-replay-stage8-live.json
```

### Live restart и состояние интеграций

После полного regression/replay существующая служба получила
`launchctl kill SIGTERM gui/501/ru.og1.leads` через штатную escalation. KeepAlive
сменил PID 27043→28960, runs 14→15; старый процесс завершился с exit=0.
Вручную второй main.py не запускался. Перед сигналом: один main, без дочерних
CLI/browser jobs, обе pending VK outbox=0, CRM 200, fresh backup сохранён.
In-memory catcher tasks напрямую не инспектировались: штатная выгрузка добавляла
raw-сообщения; её уже сохранённые данные/необработанная очередь пережили рестарт.

Первый sample 09:41:44 UTC / 01:41:44 America/Los_Angeles: один PID 28960,
CRM `/login` HTTP 200, quick_check=ok, новый heartbeat 09:41:38 UTC; shutdown/startup
complete, userbot на связи, два polling bot и VK loop инициализированы.
В срезе 0 LLM/VK errors/traceback. Один TelegramNetworkError в 09:41:34 UTC
относится к shutdown старого процесса **до** startup PID 28960; после нового startup
в финальном журнале 0 ERROR/WARNING/traceback. Это не гарантия будущей сети.

Важное live ограничение обнаружено **до рестарта**: штатный VK-обход в 01:34:13
America/Los_Angeles получил `vk_browser.AccessDenied` из-за challenge/«слишком много
запросов». Код сохранил `vk_check_pause_until=2026-11-24T21:34:13.265361+00:00`
(**13:34:13 America/Los_Angeles / 00:34:13 МСК 25 ноября**). Это текущая защитная
пауза VK, не ошибка Codex и не доказательство выхода из аккаунта. Пауза сохранена
через рестарт, профиль вторым браузером не открывали, challenge не обходили.
Нельзя объявлять VK авторизацию/чтение/доставку live успешными по тихому журналу.
Если после паузы проверка останется, владелец проходит её через `vk_browser_login.py`
при закрытом общем профиле; повторный обход ради проверки не запускался.

Счётчики initial stage8 → первый post-restart: raw **1 309 133→1 315 633**,
unprocessed **10 306→16 806** (оба +6500 от штатного сбора), candidates 392,
leads 201, orders 21, sources 681; pending обеих outbox=0. Это сохранение **новых**
данных, а не требование совпадения со старым snapshot. Показатели людей/контакты
не печатались. Google Docs, Megabitra и доставка TG/VK/ready_bot во внешние сервисы
на этом этапе не инициировались; их прикладные цепочки проверены только fake/mocked.

### Rollback этапа 8

Адресно сравнить актуальный код с `sources.tar.gz`/manifest стартового снимка,
вернуть только свои cleanup-правки и `claude_code.py`, если откат действительно нужен.
Не раскатывать весь архив поверх чужих последующих правок. При необходимости
восстановить только Anthropic SDK из private `anthropic-sdk.tar.gz` в проектную
`.venv` по его file manifest; глобальные пакеты не трогать. Удалённые env-строки
брать из `.env.before`, сверяя `.env.after` и более поздние изменения, без вывода
секретов. Stage8 snapshot уже выбирает **Codex для всех ролей**; не переключать
автоматически backend на старый API. Runtime pin/hash/adapter/verifier сохранять
согласованными. После адресного rollback — regression и controlled restart.
**Живую SQLite/WAL не восстанавливать**, новые 6500 raw и последующие сообщения
нельзя терять. Все snapshots и старые результаты сохранить.

**Cleanup/Deploy GO этапа 8:** миграция завершена, рабочие LLM-пути только Codex CLI
по подписке, runtime 0.172.0. Три read-only samples **09:41:44, 09:43:46, 09:44:41 UTC**
(01:41:44–01:44:41 America/Los_Angeles) подтвердили один PID 28960, runs=15,
CRM 200, quick_check=ok, прежние counts/pending и VK pause; heartbeat вырос с
09:41:38 до **09:44:38 UTC** (финальный возраст 2.814 с). Crash/restart loop нет;
оба бота начали polling, TG userbot подключён. CATCH-UP прошёл; ручных проверочных
отправок не было. После startup нет наблюдаемых LLM errors, но production inference
в этом тихом окне не наблюдали — настоящий model path доказан отдельным replay.

**Ограничение эксплуатации остаётся:** VK на сохранённой challenge-паузе до 13:34:13
24 ноября America/Los_Angeles. Его live авторизация/доставки сейчас не подтверждены;
автоматическая пауза/повтор работают по прежней политике, пользовательская проверка
может понадобиться после неё. Это не блокер удаления неиспользуемого LLM API и
не исправляется откатом Codex. Непрерывная доступность/безлимитность/реальные
TG/VK/Google/Megabitra end-to-end доставки не объявляются подтверждёнными.

Финальные `git diff --check` и сравнение SHA/AST со snapshot прошли. Из 156 стартовых
неигнорируемых файлов удалён только `claude_code.py`; изменены только указанные
provider/config/docs/test seams, добавлены два sanitized stage8 replay reports.
Неизменные исходные файлы/foreign changes проверены по manifest. Проверка новых
публичных правок против текущих значений секретов не нашла **новых** совпадений;
исходный тестовый MEGABITRA_NO_PHONE совпадал до этапа и сохранён без изменения.
Это ограниченный scan, не доказательство отсутствия любого неизвестного формата.
Private `verification.json` содержит scope/hashes/results; private health JSON/log
slices — фактические evidence рестарта. Следующий этап миграции не требуется;
дальнейшая работа — обычное наблюдение и восстановление доступа VK по его политике.


## Исправление восстановления сохранённой очереди — 24 ноября 2026

Назначенная отдельная сессия после миграции; новые чаты не создавались. Причина:
`run_platform` делал fetch всех источников, затем анализ. Рестарт прервал эту связку,
в `main` не было worker для сохранённой очереди; `catcher_daily_last_date` защищал
от повторного fetch, но ошибочно воспринимался как завершение работы. Кроме того,
`skipped` при VK challenge/сетевом отказе исключал уже сохранённые сообщения из анализа.
На старте было **1 315 633 raw, 16 806 pending** (TG 16 579 в 296 источниках,
VK 227 в двух), 392 contacted-кандидата, новых high=0, leads=201, orders=21.

### Исправление и сохранность

- `main.py` до старта задач готовит аддитивную схему и помечает старые in-flight
  статусы interrupted; всегда запускает `catcher_service.analysis_worker`.
  Он читает сохранённую SQLite, не вызывает fetch/TG/VK и не зависит от расписания.
- Worker и обычный обход используют один `_analyze` с lock на источник и общим
  semaphore на три источника. Lock освобождается только после завершения sync
  pipeline и cleanup CLI. Обычный обход анализирует также skipped источники.
  Неизменны общий Codex limiter 5/1 live reserve, catcher workers=4, private pin 0.172.0.
- Аддитивная `catcher_analysis`: фаза, pending/candidates, attempts/retry_at,
  безопасная ошибка и время. Checkpoint после каждого успешного prefilter batch и
  после обычных P1 chunks фиксируется в SQLite и start/progress/finish логах.
  Fetch отдельно виден в `meta.catcher_fetch:tg/vk`; daily отдельно хранит attempt,
  результат и completed_date. Ошибка fetch не превращает успешный анализ в paused.
- ProcessingControl явно переносит ошибку из вложенного model ThreadPoolExecutor;
  ContextVar после `to_thread` не используется как источник результата. Cancel event
  доходит до настоящего CLI; уже сохранённые processed/candidates остаются.
- Источник повторяется с backoff 60/120/240… максимум 3600 секунд. При явном глобальном
  subscription_limit/auth/network/runtime отказе circuit breaker сразу блокирует новые
  calls остальных источников и сохраняет общую паузу в `meta.catcher_queue_state`.
  Перезапуск паузу не обнуляет; live ответы этот breaker не блокирует. Уже активные
  inference могут завершиться, их результат сохраняется. API fallback не добавлен.
- Не менялись prompts/география/high-only/три прохода/overlap/author dedup/manual handoff.
  Успешный prefilter может отметить отклонённый офтоп processed; остальные сообщения
  требуют успешных P1 проходов. Ошибки не скрываются отметками, processed=1 не сбрасывается.

Private snapshot `backups/catcher-resume-20261124T101103Z/` (0700/0600): все исходные
uncommitted code/docs, manifest/status/diff/HEAD, .env/plist; snapshot.sqlite3,
pre-restart.sqlite3 и pre-final-restart.sqlite3 созданы через Connection.backup из
read-only URI с uri=True, quick_check=ok. Live SQLite/WAL не подменялись.
Сверка с исходным snapshot: raw_lost=0, old_candidates_lost=0, processed_reverted=0.
.env, README (standing prompt), adapter/hash/runtime и остальные чужие файлы не менялись.
В ходе работы появился чужой `docs/lead-chats-tg-2026-11-24.md`; он сохранён без правок.
Изменены только catcher_db/pipeline/service/daily, main, эти два контекстных документа;
добавлен tests/test_catcher_resume.py. Reset/stash/checkout/коммитов не было.

### Проверки и реальный прогресс

Полный `.venv/bin/python scripts/run_tests_isolated.py tests --tb=short`:
**422 passed in 9.28s**. Девять новых сценариев: fetch→analysis, crash/restart без сети
и без переразбора processed=1, успешный анализ после ошибки fetch, limit/network через
настоящие вложенные threads/адаптер с fake transport, общая quota-пауза для 20 источников
через рестарт, конкурирующие worker/обход без двойного inference, VK pause с анализом
сохранённых сообщений, cancel CLI после успешного prefilter checkpoint и resume.
Сеть/CLI/внешние отправки в regression заблокированы; это mocked inference, не live.
`git diff --check` прошёл, сравнение файлов со snapshot подтвердило адресную область правок.

В production только существующая launchd-служба получила SIGTERM/KeepAlive:
PID 28960→30794 (runs 15→16), после финальной поправки статуса fetch/analysis
30794→31337 (runs 16→17), оба прежних процесса вышли exit=0. Второй main или отдельный
обработчик не запускались. Второй рестарт проходил при активном разборе: реальные
source=23/25/28 записали interrupted/checkpoint, новый процесс автоматически продолжил
эти же источники без fetch; четыре найденных к тому времени кандидата сохранились.

| UTC / America/Los_Angeles | Main | Pending | Новые high | Активные model exec |
| --- | --- | --- | --- | --- |
| 10:18:52 / 02:18:52, до изменений процесса | 28960 | 16 806 | 0 | 0 |
| 10:19:28 / 02:19:28 | 30794 | 16 627 | 0 | 4 |
| 10:20:02 / 02:20:02 | 30794 | 16 231 | 0 | 4 |
| 10:21:11 / 02:21:11 | 30794 | 15 659 | 4 | 4 |
| 10:21:45 / 02:21:45, финальная версия | 31337 | 15 589 | 4 | 4 |
| **10:22:29 / 02:22:29, финальная версия** | **31337** | **14 434** | **6** | **4** |

Зафиксировано **2372 обработанных сообщения из начальных 16 806**, очередь продолжает
работать в фоне; **14 434 ещё не завершены**, это не отчёт об обработке всей очереди.
На финальной выборке raw неизменно 1 315 633, кандидатов 398 (392 contacted + 6 новых
high), дубли raw_message_id=0 и группы дублей с новыми карточками по platform+username
и platform+TG ID=0. Finished источников 22, analyzing=3. CRM HTTP 200, quick_check=ok,
один main, четыре project-private model exec, orphan model processes=0; heartbeat
10:21:39 UTC (штатный интервал 60 секунд). После последнего startup 0 ERROR/WARNING,
0 fetch starts, 0 catcher pauses; shutdown TelegramNetworkError относится к остановке
старого polling, до нового startup. Обе реальные pending outbox (sent_at/error NULL)=0;
семь старых VK first outbox ошибок не являются pending и не сбрасывались.

VK challenge-пауза **не изменилась**: до 2026-11-24 21:34:13 UTC / **13:34:13
America/Los_Angeles**. Профиль/проверка не обходились. Новых чтений ловца TG/VK,
ручных клиентских сообщений, тестовых Megabitra/Google объектов не создавалось.
Leads/orders остались 201/21. Результаты не доказывают 24×7/безлимитную подписку,
live VK доступ или доставку во внешние сервисы. Реальный лимит здесь не возникал;
его сохранение/retry доказаны изолированными transport-тестами.

Rollback — только адресные изменения этого исправления из private snapshot с учётом
чужих поздних правок; затем regression и restart существующей службы. **Не откатывать
live БД**, не сбрасывать processed/очередь/VK pause. Private health samples,
preservation.json и tests.json сохранены рядом со snapshot. Дальнейшее действие:
обычное наблюдение за работающим analysis_worker; новый fetch для разбора не нужен.

## Устаревшие статусы ловца и диагностика VK — 25 ноября 2026

Прямое поручение пользователя после read-only проверки: исправить статусы и разобраться
со сбоями VK. Миграция провайдера не менялась; новые чаты и внешние тестовые объекты
не создавались. Private snapshot `backups/catcher-status-vk-20261126T062530Z/` содержит
адресные исходные файлы/manifest/status и before/pre-restart SQLite через backup API,
quick_check=ok; режим каталога 0700, файлов 0600. Живая БД не восстанавливалась.

Причина статусов: общий circuit breaker записывал paused даже пустым источникам;
analysis_sources выбирал только реальную работу, поэтому эти статусы оставались
навсегда. Worker также не пересчитывал итоговые pending в fetch/daily meta.
Теперь пустой источник завершается до проверки circuit breaker, а периодическая
сверка закрывает только пустые paused/interrupted. Активный analyzing, реальная
очередь и недописанные заготовки не закрываются. Статусы fetch/analysis разделены,
сохраняются scope и дата исходного обхода. Исчезновение pending само по себе не
доказывает успешную выгрузку: legacy итоги получают fetch_phase=unknown и
phase=incomplete, analysis_phase=finished/pending=0. Для новых известных успешных
fetch завершение worker обновляет completed_date исходного дня, включая retry после полуночи.

VK: реальные причины в журнале — challenge/hash429 в 06:00 25 ноября
America/Los_Angeles и отдельный Page.goto timeout при открытии /im в 22:01.
В 08:45 оператор уже нажал resume; в этой работе pause/resume не сбрасывались.
DNS/TLS probe без аккаунта успешно установил соединение (HTTP 418 для unauth curl
не является доказательством доступности аккаунта). Точную причину внешней задержки
Page.goto и правила срабатывания антибота по журналу установить нельзя.

В коде исправлены независимые дефекты наблюдаемости: успешный redirect на challenge
теперь сразу становится AccessDenied без URL-параметров; отсутствие списка диалогов
больше не игнорируется и не превращается в успешный пустой poll. Пока UI не готов,
отсутствие window.vk не объявляется logout. Временный timeout не включает challenge
паузу: штатный повтор на следующем тике. Сохраняются проверка профиля/общий lock,
cleanup браузера после неудачного open, рабочие часы и лимиты. Новый vk_sales_health
различает checking/ok/timeout/not_ready/blocked/partial; успех очищает старую ошибку,
ошибка отдельного диалога не скрывается. В системе видны попытка и последний успех,
зелёного статуса нет при ошибке или ещё не подтверждённом чтении.

Изменены catcher_db/service/daily, vk_browser/messenger, agent_menu, два контекстных
документа; добавлены тесты статусов в test_catcher_resume и tests/test_vk_health.py.
У существующего теста порядка fetch→analysis фейковый fetch теперь действительно
сохраняет сообщение: пустая очередь больше намеренно не запускает pipeline.
README/standing prompt, модели/runtime, env, ключи, бизнес-правила, processed/cursors,
очереди отправок и profile не редактировались; reset/stash/checkout/коммитов не было.

Проверки:

- Первый targeted: 95 passed/1 failed (фикстура объявляла fetched=1 без записи в БД).
  После исправления фикстуры полный — 435 passed; дополнительная проверка частичного
  VK poll потребовала поправки учёта ошибки диалога, финальный полный —
  **436 passed in 8.78s** через scripts/run_tests_isolated.py, сеть/CLI/эффекты заблокированы.
- На согласованной копии production 627 старых пауз закрыты за 0,031 с;
  все 936 анализов finished, business counts неизменны, повтор идемпотентен.
- Перед rollout один main PID 31337, активных дочерних browser/model задач нет,
  pending=0, обе outbox pending=0. Штатный launchctl SIGTERM/KeepAlive:
  **PID 31337→2928, runs 17→18, старый exit=0**, второй main не запускался.
- Live startup применил сверку автоматически: finished=936, paused=0, pending=0.
  CRM /login HTTP 200, свежий heartbeat. Обычный VK poll в **06:32:20 UTC 26 ноября /
  22:32:20 America/Los_Angeles 25 ноября** завершился phase=ok/error=null;
  это реальное открытие авторизованного мессенджера и чтение списка, не mock.
- Срез 06:33:04 UTC: quick_check=ok, sources=1000, raw=1 481 730, candidates=480,
  leads=252, orders=22. Сравнение с pre-restart: raw_lost=0, processed_reverted=0,
  candidates_lost=0, source_cursors_changed=0; обе pending outbox=0, новых vk_sent=0,
  fetch starts=0. После startup 0 ERROR/WARNING; shutdown старого процесса имел
  Telegram disconnect/unclosed session, новые polling и userbot работают.

Это подтверждает исправление статусов и успешное чтение VK в текущем срезе,
не реальную доставку, отсутствие будущих challenge или непрерывность сети.
Private verification.json содержит evidence без вывода контактов/переписки.
Rollback — адресно сравнить перечисленные файлы со snapshot, сохранить последующие
правки, regression и restart существующей службы; **live SQLite не откатывать**.
Handoff: исправление применено, дополнительных этапов нет; при новой проверке VK
сохранить штатную паузу, владелец проходит проверку через существующий login workflow.

## Сетевые сбои Telegram/Codex и восстановление очереди — 26 ноября 2026

Поручение: исправить timeout ИИ и Telegram, обеспечить разбор сохранённой очереди,
VK pause пока не трогать. Private backup `backups/catcher-network-20261127T070036Z/`
содержит исходные Python/test/context файлы с SHA-256, исходный status, согласованные
before/pre-restart/pre-final-restart SQLite через backup API (quick_check=ok), real replay
и private health samples. Live БД не подменялась, processed не сбрасывались.

Диагностика: журнал предыдущих суток содержит DNS failures, обрывы MTProto/Bot API и
реальные Codex network failures. Контрольные DNS/TCP probes без сообщений прошли
за 0,2–0,3 с, четыре catcher+один live model call прошли за 5,8–7,9 с. Это означает
нестабильность во времени, а не доказанную постоянную нехватку модели. В production
новая телеметрия записала stage=inference/code=network/54 с, при queue=0 и preflight
около 0,4 с. Защитные version/hash/0-tools guards, модели и 5/1 limiter неизменны;
AST comparison подтвердил неизменность _run/_verify_binary/_preflight/_config/_env/_parse_events.

Изменения:

- Codex CallError сохраняет stage queue/preflight/inference/executor. Логи содержат
  только приоритет/длительности/коды, без stderr, prompts или пользовательских текстов.
  Локальное ожидание слота не считается общей сетевой аварией ловца.
- Network/timeout пауза и source retry ограничены 300 с; subscription/auth имеют прежний
  backoff до 3600 с. Старые часовые сетевые паузы при startup сокращаются адресно,
  без снятия auth/quota/VK пауз. После истечения один запрос проверяет восстановление,
  остальные ждут; успех возвращает нормальную конкурентность, неуспех продляет паузу.
- Новый telegram_transport.TelegramSession: connect budget 10 с, DNS cache 60 с,
  keepalive 15 с; сетевой отказ пересоздаёт pool при отсутствии активных запросов.
  Никакого auto retry send. Polling сохраняет штатный retry; стартовый getMe теперь
  также повторяется внутри poll_bot и не останавливает main. Закрытие сессии — finally,
  SIGTERM обслуживает существующий uvicorn/supervisor.
- Telethon имеет ограниченные retries; catcher receive_updates=false, connect/read/
  disconnect ограничены по времени. Cleanup выполняется даже при неудачном connect.
  У продавца backoff не сбрасывается после краткого неустойчивого handshake, heartbeat
  task отменяется с ожиданием cleanup. Перед сетевым get_sender закрывается write transaction.
- Текущий TG fetch был завершён только примерно наполовину. Перед rollout сохранён
  исходный scope=907/started_at в catcher_tg_fetch_resume. После restart продолжение
  выбирает лишь remaining (408 при первом запуске) по last_checked_at, не сбрасывая
  daily date и не затрагивая VK. Fetch continuation не ждёт длинный pipeline;
  analysis_worker независимо обрабатывает commits. Повтор сетевого отказа — через 5 мин.

Изменены codex_cli, catcher_pipeline/service/tg, main, bot/agent_bot (фабрики транспорта),
тесты и эти два контекстных файла; добавлены telegram_transport.py и его тесты.
README/standing prompt, runtime artifact/catalog, env/credentials, бизнес-prompts,
три прохода/100/30/5/high-only/dedup/manual handoff не менялись. Код VK не менялся.
Новые чаты, проверочные сообщения/лиды/Megabitra/Google-объекты не создавались.

Проверки: targeted 160 passed, полный 450 passed; после добавления продолжения fetch
и startup retry — **455 passed in 9.88s** в isolated runner. Промежуточные новые тесты
поймали ошибочную тестовую assertion и InvalidStateError на отменённой очереди executor;
они исправлены, предыдущие failed прогоны не выдаются за успешные. Проверены half-open
success/failure, queue timeout без общего circuit, сохранение quota/VK пауз, cleanup
failed/hung connect, отсутствие write lock при RPC, pool recovery без повторной отправки
и без закрытия чужого in-flight запроса, getMe startup retry, resume scope после shutdown.

Real replay до final rollout: 11 successful ChatGPT inference/4 checks, временная БД,
fake внешние эффекты; корпус 40 сообщений, 20/20 родителей, 0 лишних, все 40 processed,
20 заготовок, три прохода; 4 catcher+1 live также успешны. Никакие реальные доставки
не проверялись. Reports real-baseline.json/real-fixed.json находятся в private backup.

Rollout: исходный PID 2928/runs=18 получил штатный SIGTERM. На runs 19 и 20 начальный
getMe попал в connect timeout: aiogram не повторял его до запуска polling, а supervisor
штатно завершал main. Это реальный дефект, проявленный меньшим connect budget, не
скрытый успех. После проверки причины добавлен poll_bot с getMe retry и session cleanup.
Промежуточный PID 62883/runs=21 продолжал анализ, затем final controlled restart:
**PID 64092/runs=22**, старый exit=0; один main, CRM 200, два polling, userbot на связи.
Исходная выгрузка продолжилась без повторного полного обхода.

Срез **07:33:50 UTC 27 ноября / 23:33:50 LA 26 ноября**: PID/runs стабильны,
после final startup нет ERROR/WARNING/LLM failures, slot queue=0, preflight ~0,35 с,
последние inference 5–9 с. Обработано **1988 из исходных 10 031 pending перед rollout**.
Raw вырос на 22 167 от продолжения ранее начатой выгрузки, поэтому общий pending=30 210, worker активно
продолжает разбор. Не утверждать, что вся очередь уже разобрана. Все семь старых
ошибок vk_first_outbox остаются историческими, pending outbox=0 перед rollout.
VK pause **2026-11-27T18:35:24.839247+00:00** сохранена точно; профиль не открывали.
Финальная сверка с pre-restart: quick_check=ok, raw_lost=0, processed_reverted=0,
candidates_lost=0, tg_cursors_reverted=0, foreign_key_violations=0, обе pending outbox=0,
новых vk_sent=0. Исходные uncommitted сохранены; новых status только bot.py modified
(раньше clean), telegram_transport.py и tests/test_telegram_transport.py; коммитов нет.

Не обещать устранение внешних DNS/интернет outages. Исправлены их обработка и
восстановление; текущая реальная очередь продвигается. Rollback — адресно из private
snapshot с сохранением поздних изменений, regression и restart только существующей
службы. Live SQLite/processed/cursors/VK pause не откатывать. Handoff: рабочий worker
продолжает разбирать уже сохранённые и поступающие сообщения; дополнительный fetch
для этого не нужен. При последующем контроле смотреть progress commits и stage timings.

## Исправления эксплуатации и «Не подходит» — 1 декабря 2026, America/Los_Angeles

Поручение пользователя: исправить найденные сбои, добавить кнопку отклонения в карточку
кандидата; отдельное уточнение — без выбора причины. Изменения применены в текущем checkout,
все исходные uncommitted сохранены, reset/stash/checkout/коммитов нет. Private snapshot:
`backups/repairs-rejection-20261202T071730Z/` (0700; исходные файлы/env/manifest/status
0600, before/pre-restart SQLite через backup API). Live SQLite не подменялась.

- `catcher_db`, `catcher_pipeline`, `agent_menu`, `agent_bot`, CRM/VK: «❌ Не подходит»
  скрывает кандидата через additive rejected_at, показывает следующего, сохраняет полный
  исходный текст/прежний повод/платформу/дату/оператора в private catcher_rejections.
  Причина отклонения не запрашивается и не выдумывается. Обратная связь остаётся после
  удаления источника. Это удаление из выдачи, физические данные нужны для дальнейшего отбора.
  List/export/count/openers/queue не включают отклонённых, старые кнопки не оживляют их.
  Pending VK opener отменяется; enqueue/sender проверяют rejected_at. Реальные leads/orders
  и уже доставленная переписка не удаляются. SHA-256 нормализованного текста отсекает
  повтор до ИИ и при добавлении кандидата. 20 ограниченных примеров идут данными в П1,
  5 видны агенту через get_stats. Новая потребность того же автора допустима; дедупликация
  остальных high/contacted сохранена. П1 исключает решённые проблемы/обсуждения без
  актуальной потребности; ICP/география/high-only/три прохода/100/30/5/лимиты сохранены.
- `catcher_tg/service/daily`: source timeout 180 с раньше включал общий network_lost
  и оставлял те же 408 чатов в хвосте. SourceFetchTimeout теперь локален, cooldown 5 мин;
  ChannelPrivate/ChatAdminRequired — 24 ч без отключения источника/reset cursor. Давно
  не проверенные источники первыми, ConnectionError сохраняет общий безопасный retry.
  Сводка различает TG/VK skips. `site_prices` поддерживает новые button data-tab/data-class
  и прежние href переключатели; строгая валидация остаётся.
- `alerts/main`: отдельный delivery_worker независимо от клиентских операций, Bot API
  через TelegramSession, fallback Telethon ограничен 45 с. Нового transport auto-retry
  неопределённой отправки нет. `vk_browser/messenger/agent_menu` отражают общую challenge
  паузу как paused вместо старого зелёного poll; исторические даты чтения сохранены.

Проверки: **468 passed in 9.39s** через isolated runner. Добавлены сценарии feedback,
exact repeat без ИИ, свежий запрос прежнего автора, guard/paging, отмена VK pending,
локальный timeout/private cooldown/fair retry, новые кнопки сайта, VK shared pause,
bounded/independent alerts. Первый targeted: 129 passed/1 failed старого timeout-контракта;
assertion исправлена на новый SourceFetchTimeout, затем все regression прошли.
Миграция на копии production дважды сохраняет counts/pending/VK pause, quick_check=ok.
Текущий HTML цен разобран: 9 школьных/7 ученических классов, validate=None.

Real replay: **14 настоящих subscription inference**, synthetic corpus, временная БД,
application network/subprocess/SQLite вне temp и внешние эффекты заблокированы. Baseline
40 сообщений: 20/20 ожидаемых родителей, 0 лишних, все processed, заготовки/дедуп в порядке.
Feedback 7 сообщений: 2 актуальных запроса, 0 лишних, solved/chatter/student исключены;
exact repeat до ИИ. Все 6 checks=true, report real-catcher-feedback.json в private backup.

Rollout существующей службы: штатный launchctl SIGTERM, **PID 64092→94203, runs 22→23**,
один main, CRM 200, оба polling/userbot работают. Рендер текущей карточки подтверждает кнопку
без отправки сообщения. Live цены обновлены 07:41 UTC / 23:41 LA, undelivered_alerts=0,
alert delivered=1. Один операторский send имел Connection reset by peer — доставка всем
операторам и отсутствие будущих сетевых сбоев не заявляются. В 23:44 live журнал впервые
подтвердил локальный SourceFetchTimeout с продолжением остальных источников; затем идут
новые analysis commits и успешные Codex calls. Полный daily fetch ещё не объявлен завершённым.

Срез 07:42:14 UTC / 23:42 LA: heartbeat 14 с, raw 1 597 285/candidates 514/leads 279/orders 23,
pending=0. Сверка с pre-restart: raw_lost/processed_reverted/candidates_lost/TG cursors
reverted/new_vk_sent/foreign_key_violations=0; quick_check=ok. VK health=paused, точная pause
2026-12-02T15:01:59.204599+00:00 (07:01 LA) сохранена, first_outbox pending=1. Env/auth/runtime
pin/catalog/guards/README не менялись; новых проверочных клиентских сообщений, Google или
Megabitra объектов нет. Последующие live counts/verification сохранены в private backup.

Rollback — адресно сравнить файлы со snapshot, сохранить поздние правки, изолированный
regression и restart существующей службы. **Не восстанавливать live SQLite**: additive
поля/таблица остаются, processed/курсор/VK pause/обратную связь не сбрасывать. Handoff:
кнопка и исправления в production, использовать отклонения для дальнейшего отбора,
наблюдать fetch progress. VK ждёт штатного окончания защитной паузы; повторная проверка
аккаунта при необходимости выполняется владельцем через существующий login workflow.

Последний срез 07:51:38 UTC / 23:51 LA: те же PID/runs, CRM 200, 67 источников проверено
после restart. Raw=1 630 037 (+32 752), pending=18 956: 13 796 новых сообщений уже
обработаны; candidates/leads/orders пока 514/279/23. Выгрузка/analysis ещё работают.
SourceFetchTimeout одного чата в 23:44 не остановил оставшиеся источники; в новом
startup нет LLM errors и общего fetch network_lost, последний Codex/commit 23:51:37.
VK pause неизменна, pending VK first=1, undelivered alerts=0. final-health.json и
final-status.txt сохранены в private snapshot; git diff --check прошёл.

## Постоянная Google-аналитика — 2 декабря 2026 (Sheets API включён, работает)

Поручение: восстановить Google OAuth, постоянную ссылку/автообновление, два периода
«всё время» и «месяц», включая все подключённые источники. Private snapshot:
`backups/google-analytics-20261202T115800Z/` (code/env, private копии исходных Google
auth-файлов, before/pre-restart SQLite backup API, manifest/status, проверки). Исходные
uncommitted сохранены. README/standing prompt/Codex pin/бизнес-очереди не менялись.

Причина 60 строк: прежний compute создавал ChatStat только для источников с диалогами
в периоде. Теперь полный инвентарь: 1000 источников, 936 включённых; TG 967/907,
VK 33/29. Отдельные счётчики chats/enabled_chats/chats_with_dialogs; нули/отключённые
показаны. Атрибуция, когорта стартов, определения ответов/лидов не изменены. Две
аналитики используют одну SQLite-копию в памяти, живые таблицы не мигрируют при sync.

Новый analytics_google: импорт проверенного локального XLSX через Drive, сохранение
одного ID в meta.analytics_google_sheet до последующих write/readback, повтор по той же
ссылке. AppProperties позволяют найти существующий файл после прерывания создания;
неоднозначность и удалённый/недоступный ID не приводят к автоматическому пересозданию.
Шесть управляемых вкладок, неизвестные вкладки не удаляются. API пишет типизированные
числа/даты и формулы только в вычисляемые столбцы; названия/URL — текст. Очищается
старый хвост управляемых диапазонов. Перед last_success_at сводка читается обратно,
проверяются числа и вычисленные конверсии. Ошибки Google не останавливают main.

OAuth восстановлен стандартным google_login.py через системный браузер; первая
попытка во встроенном окне была закрыта пользователем после сообщения о блокировке,
точный код не получен. Автоматический refresh свежего токена реально прошёл, scopes
прежние Docs + drive.file. gdocs сохраняет токен атомарно с 0600, refresh ограничен
30 секундами и сериализован. google_login получил --no-browser/--timeout; пароли и
коды не запрашивались в чат. Авторизация других сервисов не менялась.

Template secrets/analytics-template.xlsx построен Artifact Tool, 6 вкладок просмотрены,
формулы пересчитаны/проверены. Реальный Google-файл создан и проверен через Drive
metadata + обратный export: обе вкладки имеют 1000 строк, enabled TG=907, ошибок формул 0.
ID/URL хранятся в SQLite; private Google permissions не расширялись, файл не публиковался.
Начальный импорт содержит данные 2026-12-02T12:14:37Z (04:14 LA).

**Внешний блокер:** Sheets API проекта `og1-agent-509408` выключен. Google возвращает
SERVICE_DISABLED; phase=error/code=api_disabled, last_success_at отсутствует. Владелец
получил ссылку Console на Sheets API и просьбу включить его. Не объявлять Sheets
write/автообновление доказанными до включения и успешного readback. Постоянный файл
с уже загруженными данными доступен; при следующем sync он не будет создан заново.

Служба обновлена штатным SIGTERM: PID 94203→9977/runs 23→24, один main, CRM 200 и
свежий heartbeat. Env изменены только GOOGLE_ANALYTICS_ENABLED=1 и INTERVAL_SECONDS=900;
worker уже делает безопасные попытки каждые 15 минут, после включения API продолжит
автоматически. В меню «Аналитика» есть Google-ссылка и явная ошибка обновления.
Локальный XLSX и меню также показывают полный инвентарь источников.

42 targeted прошли, полный isolated regression **479 passed in 9.50s**, после настройки
locale/freeze дополнительно 11 Google analytics tests passed. Проверены нулевые и
отключённые источники, одинаковый инвентарь обоих периодов, snapshot без live migration,
literal formula-like titles в Google/XLSX, сохранение пользовательских вкладок, очистка
хвоста, постоянный ID после failed write, auth/verification failures без ложного успеха,
атомарный token 0600 и независимый worker. Реальные клиентские отправки не проверялись.

Rollback — адресно код/env по snapshot с сохранением поздних правок; не восстанавливать
live SQLite и не возвращать истёкший Google-токен. Чтобы остановить только sync,
GOOGLE_ANALYTICS_ENABLED=0 и штатный restart существующей службы. Google-файл сохранять.
Handoff: владелец включает Sheets API, затем назначенный sync_once + чтение итогов из
Google; проверить phase=ok/last_success_at и повтор по прежнему ID. Обычный worker
уже настроен, новые файлы/повторная авторизация для этого не нужны.

### Завершение после включения API владельцем — 04:41 LA 2 декабря

Владелец сообщил «включил». Google Sheets API действительно доступен: batch write и
readback прошли. Первая попытка 04:38, одновременно со сменой locale, записала верные
счётчики, но Google вернул Formula parse error в конверсиях; verifier не объявил успех
и сохранил phase=error/code=verification. Чтение FORMULA/effectiveValue подтвердило
реальную ошибку. Повторная запись тем же кодом и по прежнему ID в 04:39:55 завершилась
phase=ok; ошибка не заменялась нулями, verifier не ослаблялся.

**Автоматический worker существующей службы** без restart отработал в 04:40:38 LA:
live log `Google analytics sync ok tg_sources=967 vk_sources=33`. last_success_at=
2026-12-02T12:40:38.204887+00:00. PID 9977/runs=24 остаются прежними. Это подтверждение
штатного 15-минутного цикла, а не только отдельного назначенного sync_once.

Финальная проверка 04:41:09 LA: Sheets readback двух списков — ровно 1000 уникальных
ID в каждом, множества совпадают; enabled TG=907. Повторный export реального файла
через Drive — обе таблицы по 1000 строк, все 6 вкладок, 0 formula errors во всём файле.
URL/ID не изменились, новых файлов при retry не создавалось. Evidence в private backup:
api-enabled-sync.json (включает первый failed), google-final-readback.json,
google-export-success.xlsx. Последнее состояние meta.analytics_google_sheet — ok,
code/error=null. Новых клиентских сообщений, Google permissions или новых restart нет.

Handoff выполнен: авторизация восстановлена, одна постоянная приватная ссылка работает,
оба периода и полный инвентарь обновляются штатным worker. Пользователю достаточно
открывать ту же ссылку или кнопку в «Аналитика»; дата выгрузки указана в сводке.

### 2 декабря, поздний вечер LA — недоступный TG-чат и догрузка большого чата

Назначение: убрать закрытые/удалённые TG-источники, устранить ошибки, проверить VK.
Проверка через аккаунт ловца: source 309 недоступен по cached peer и прежнему username;
source 611 читается, но застревал на большом backlog до записи первого checkpoint.
309 убран из меню/обходов через removed_at, enabled=0. Его 3482 raw и контактированный
кандидат сохранены. Старые toggle не возвращают его в обход; аналитика хранит историю
со статусом «Удалён из обходов». Физический delete_source намеренно не применялся.

TG fetch теперь пишет сообщения потоком, фиксируя данные и курсор вместе. Timeout,
сетевая ошибка или отмена не теряют прогресс; отменённый sender lookup не сдвигает курсор
через несохранённое сообщение. FloodWait продолжает чтение с checkpoint. Частично
сохранённое количество отражается в SourceFetchTimeout.fetched и отчёте service.
Production deadline остался 180 секунд. После первого окна сохранено 16355 новых строк;
разовый catch-up с deadline 600 секунд догрузил ещё 16257, всего **32612**. Cursor 611
дошёл до 2615633, fetch_error/retry сняты, fetch_phase=finished; pending разбирает штатный
worker. Это не подтверждение завершения анализа: перед финальным rollout pending=20743.

VK проверяли через локальную CRM работающего процесса, чтобы сохранить shared profile
lock. Poll лички успешен в 22:35:16 LA, но fetch source 103 при чтении комментариев
в 22:37:22 снова получил challenge/слишком много запросов. Следующую беседу не проверяли:
остановили после первого ограничения. Пауза до 2026-12-03T18:37:22.172465Z сохранена;
не маскировать прошлым успешным poll. Открыт штатный vk_browser_login.py, ожидает ручного
действия владельца; подтверждение входа/Enter ещё не получено. Не переотправлять просроченный
opener и не снимать защитную паузу для smoke. Пользователю отправлен запрос ручной проверки.

Полный isolated regression после финальных правок: **484 passed in 10.72s**, sockets и
реальные credentials/CLI/Megabitra изолированы. Backup: backups/source-repair-20261203T063042Z
(before/pre-restart/pre-final-restart SQLite через backup API, исходный код, source/probe,
catch-up/VK evidence). Первый rollout PID 9977→59020/runs 24→25, финальный назначен
штатным SIGTERM после backup. Финальный rollout выполнен: PID **60300**, runs=26,
один main.py, CRM 200, свежий heartbeat. В 22:44:39 LA quick_check=ok, foreign keys=0,
pending=13893 и снижается; phase анализа 611=analyzing, ошибок нет. Google worker успешен
в 22:42:38 LA; readback обоих периодов подтвердил enabled TG=906, исторический tg_309
со статусом «Удалён из обходов», по 1000 строк и 0 formula errors. Точная VK pause
сверена с pre-final snapshot и сохранена. final-health.json/google-final.json в backup.
VK остаётся внешним блокером до ручной проверки владельца и окончания защитной паузы.
Rollback только кода, не live DB и не OAuth.

### Подтверждение ручной проверки VK — 2 декабря, 23:25 LA

Пользователь сообщил, что прошёл проверку в Chrome. Штатное окно vk_browser_login.py
к этому моменту уже закрыто: отправка ожидавшего Enter завершилась TargetClosedError,
поэтому успех этого процесса не заявлялся. Отдельно открыли сохранённый профиль один
раз на /feed, без стен/комментариев/отправок. В 2026-12-03T07:25:48.996269Z подтверждены
logged_in=true, identity_present=true, access_problem=false; marker сохранён.
Это проверка авторизации, не доказательство снятия VK-лимита на комментарии. Пауза
2026-12-03T18:37:22.172465Z сверена до/после и сохранена. После её штатного окончания
poller сможет продолжить в рабочие часы; преждевременного resume не было.
TG pending_raw=0: весь backlog после catch-up разобран, heartbeat свежий. Никаких
новых restart/первичных отправок/Google permission changes. Evidence:
backups/source-repair-20261203T063042Z/vk-login-confirmed.json.
