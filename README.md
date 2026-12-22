# Cowork Bench

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](./LICENSE)

**EN:** Cowork Bench is a multi-tool agent benchmark: **496 end-to-end tasks** that mirror real office workflows — pull data from a mock database, build Excel/Word/PPTX artifacts, schedule calendar events, send emails — executed through **MCP (Model Context Protocol) servers** (~120 tools visible per task). Evaluation is **fully deterministic** (programmatic checks + SQL side-effect verification, no LLM-as-judge) and runs entirely locally: one Docker Compose, a seeded PostgreSQL, zero external API calls at eval time. All task statements and system prompts are in **Russian** (identifiers stay Latin for exact matching), with Russia-specific domains (railways, MosBirzha, 1C HR, e-commerce). Requirements: Docker + bash; see the Quick Start below (in Russian). Built on top of [Toolathlon](https://github.com/hkust-nlp/Toolathlon) (Apache 2.0).

## This fork

This branch is two open pull requests of [`cowork-bench/cowork_bench`](https://github.com/cowork-bench/cowork_bench) merged, so the benchmark can run on Harbor in a remote sandbox with the repaired checkers:

- **pull request 5**, head `a3291b8` — every task packaged as a Harbor task (`harbor_adapter/`);
- **pull request 4**, head `5367249` — the checker repairs, the artifact guards and the evaluator hardening (`docs/EVALUATION_INTEGRITY.md`).

Nothing else of upstream is changed: task texts, fixtures, checkers' logic and the PostgreSQL seed are theirs. What the merge itself changed:

- **One grading contract — pull request 5's.** A content verdict is exactly one `Pass: True` or `Pass: False` line with the matching exit code; anything else is a technical failure with no reward. The three conflicting files (`Dockerfile`, `scripts/run_eval.py`, `utils/evaluation/evaluator.py`) are resolved to it: the evaluator keeps pull request 4's rule that a command found in a trajectory is never run, and reads the verdict as pull request 5 does.
- **The guards end as a content failure.** `utils/evaluation/artifact_guards.py` prints `Pass: False` before it exits 1 on a missing or unreadable required file and on a missing or empty shared sheet — a bare exit would be read as technical and dropped from the score. The shared-sheet guard takes the database user and password from `PGUSER` and `PGPASSWORD` where they are set.
- **Two more checkers are under the file guard.** `academic-rag-lit-review-ru-arxiv-word-memory` and `kulinar-terminal-menu-generator` ended on a missing or unreadable document with a bare exit the generator's classifier reads as technical; they now call `require_task_artifacts` first, as the other fifty-eight do.
- **Two checkers end in a form the generator's classifier reads.** `academic-llm-reasoning-ru-arxiv-word-pptx` ends with `sys.exit` in place of `raise SystemExit`; `canvas-grade-summary` names its error list `all_errors`. What they check is unchanged.
- **Pull request 4's evaluator tests assert pull request 5's contract** (`tests/test_runner_integrity.py`, `tests/test_runner_review2.py`), and pull request 5's tests no longer plant a command in a trajectory to reach a fixture checker.
- **`--assembled`.** `scripts/run_eval.py --assembled` says the trajectory was written by the Harbor verifier from the grader-only contract, so its workspace and log paths are used as written. Without the flag pull request 4's rule holds: the paths are re-derived from where the log is, and an output link that leaves the workspace fails the task. The generated `tests/test.sh` passes the flag, so that link check does not run on the Harbor path.
- **The grader's files travel inside `environment/`.** A remote sandbox (Daytona) is given a task's `environment/` folder alone and runs Docker Compose from it, so a database task carries a copy of its `tests/` tree as `environment/grader_tests`, mounted into the `grader` service and nowhere else. `tests/` itself stays: Harbor finds a task by it and uploads it for the verifier phase. The validator checks the copy file for file and that the compose file names it once, in the grader's mount.
- **A reader for Berkut's ending** (`harbor_adapter/native_mcp/completion.py`). A Berkut run whose `events.jsonl` ends in `run_end` with a status of the model's own (`done`, `timeout`, a limit) is confirmed, and the checker grades what the workspace holds; a run that ended on its provider, its session or a stop, or wrote no `run_end`, is not. For a run cut by a limit this is more lenient than the original rule.
- **Pull request 5's frozen versions.** Both pull requests fix the crash a newer `mcp` package causes in `hr1c-mcp-server` and `mcp-clickhouse-server` — pull request 4 by requiring `mcp==1.23.1`, pull request 5 by constraining `mcp==1.26.0` — and together they do not resolve. The two servers keep pull request 5's requirement and constraint. `moex-finance-mcp` keeps pull request 4's declared `psycopg2-binary`, locked at the version pull request 5 constrains (2.9.12).
- **A task's setup and its checker are given the launch time.** The original runner passes one timestamp to both; the Harbor packaging passed neither, so the 83 setups that read it seeded their data around a fixed date in March 2026 or none, and the 16 checkers that read it computed the dates they expect from an empty string — a correct calendar entry failed, or a date check was skipped. `prepare_workspace.py` now takes the time before the setup runs and passes it on, and the trajectory the checker reads carries it as `launch_time`.
- **A task's memory and disk requests can be set.** The generator wrote 12 GB and 20 GB into every task; a Daytona sandbox allows 8 GB and 10 GB by default and refuses the task. `--memory-mb` and `--storage-mb` set them, with upstream's values the default; three trials (a mock web server, a database with Excel, the browser) ran and were solved within 8 GB and 10 GB.
- **`teamly-fetch-competitor` is packaged with the fixture it serves.** Its setup serves `files/mock_api` (the JSON API under `/api/` its instruction names); the generator packaged `mock_pages.tar.gz`, which that task also ships and never opens, so every endpoint answered 404. Of the 128 tasks with a mock web server it is the only one whose packaged fixture differed from the served one.
- **The image build fails when a step fails.** The base `Dockerfile` no longer runs `playwright install` (no Playwright is installed there; `harbor_adapter/Dockerfile.main` installs the browser), and copies the root `tsconfig.json` the filesystem server extends. `harbor_adapter/Dockerfile.main` no longer preinstalls OpenHands: its unpinned dependencies do not import on a fresh build, and no step of ours could vouch for a repair.

Left as upstream has it: four task texts (`canvas-faculty-workload-review`, `canvas-scholarly-curriculum-excel-teamly`, `fetch-arxiv-conference-schedule-gcal-teamly`, `moex-portfolio-gsheet-pdf-gcal-email`) name a file under the literal placeholder `!!<<<<||||workspace_dir||||>>>>!!`, which no runner fills in a task text; the workspace is named at the end of every generated instruction. The oracle path (`solve.sh`) still gives its checker no launch time and grades by exit code; it is not what a measurement runs.

Under pull request 5's contract the source checkers print no `Pass:` line — the Harbor generator adds it to each packaged copy — so the original runner (`run_parallel.sh`, `main.py`) gets no verdicts from this branch. Run it through Harbor: [`harbor_adapter/README.md`](./harbor_adapter/README.md).

Generate the dataset outside this directory, or under `datasets/`, which the images now leave out (they copy the rest of the directory, and a dataset there would put the answers into the agent's image). Fix `--pg-password` when checksums must stay the same between generations.

---

— мультитул-бенчмарк для LLM-агентов: задачи реальных рабочих процессов, локальная PostgreSQL, без внешних API на этапе прогона.

Обучать и оценивать LLM-агентов на реальном использовании инструментов сложно: существующие датасеты либо узки по покрытию инструментов, либо малы по масштабу, либо зависят от живых внешних API, которые меняются со временем. **Cowork Bench** — большой самодостаточный набор задач с богатой мок-базой, который целиком работает локально: на этапе оценки не требуется ни одного внешнего вызова. Все задания и системные промпты — на **русском языке**; идентификаторы (имена файлов, листов, колонок, email, тикеры, статус-слаги) сохранены на латинице для детерминированной проверки.

Каждая задача просит агента выполнить сквозную цель — например, вытащить данные из мок-базы, собрать Excel-отчёт, поставить событие в календарь и отправить письмо — пользуясь фиксированным набором MCP-серверов (Model Context Protocol) как инструментами.

Каждая задача полностью автоматизирована: `preprocess/main.py` готовит исходное состояние воркспейса, агент исполняет задачу доступными инструментами, а `evaluation/main.py` сверяет результат с эталоном (`groundtruth_workspace/`). Ни ручной разметки, ни живых внешних сервисов.

Бенчмарк нагружает способности, важные на практике: многошаговое планирование по разнородным инструментам, чтение и запись структурированных форматов, синхронизацию данных между системами и доведение длинных задач до конца под фиксированным бюджетом шагов.

## Раннер

В репозитории два раннера:

- **CAMEL** (`main.py`) — дефолт: контейнерный запуск разделяет агента и оценку; прямой запуск поддерживает `--phase all` для разработки.
- **Strands** (`main_strands.py`) — phase-aware раннер с изоляцией эталона (агент не видит `groundtruth_workspace/` и `evaluation/`), устойчивым стримингом и ретраями. Включение: `AGENT_ENTRY=main_strands.py`, `AGENT_PHASE_AWARE=1` + переменные `LLM_*` — см. [`docs/STRANDS.md`](./docs/STRANDS.md).

Дефолтный раннер — **CAMEL-агент** (`main.py`). Завершение задачи определяется по тому, что модель закончила ход (перестала вызывать инструменты) — **служебный инструмент `claim_done` не требуется**: статус `SUCCESS` ставится, когда агент завершил ход без новых tool-call'ов (см. `utils/roles/task_agent.py`). Оценка делается эвалуатором задачи по сайд-эффектам, а не по факту вызова сигнального тула.

Модель и провайдер для CAMEL-раннера задаются (в порядке приоритета):
1. переменными окружения `MODEL_NAME` и `MODEL_PROVIDER` (их читает `main.py`);
2. аргументами `--model_name` / `--provider`;
3. файлом `scripts/eval_config.json` (fallback).

Ключ и эндпоинт берутся из `MODEL_API_KEY` / `MODEL_API_URL`. Допустимые значения `MODEL_PROVIDER`: `openai`, `anthropic`, `gemini`, `deepseek`, `aihubmix`, `openai_compatible`.

## Quick Start

Требуется только **Docker** и **bash**. Всё остальное (Python, MCP-серверы, миграции) — внутри контейнеров.

```bash
cp .env.example .env                  # вписать MODEL_* (см. ниже)
docker build -t cowork-pack:latest .  # собрать образ (один раз, ~10–15 мин)

./cowork_bench up                     # поднять Postgres (cowork_pg) + сеть cowork_net
./cowork_bench test-db                # smoke миграций db/* на свежем PG
./cowork_bench run <task-name>        # один прогон одной задачи (агент + оценка)
./cowork_bench stability <task> 5     # 5 прогонов подряд, сводка PASS/FAIL
./cowork_bench bench 3                # параллельный прогон всех задач (concurrency=3)
./cowork_bench tasks [pattern]        # список задач (опционально по подстроке)
./cowork_bench stop                   # аварийная зачистка контейнеров + lock
./cowork_bench help                   # полный список команд
```

`./cowork_bench up` запускает `docker compose up -d` (Postgres `cowork_pg`, сеть `cowork_net` и опциональный dev-shell-контейнер `cowork`). Для одиночного прогона задачи (`run`) достаточно, чтобы `cowork_pg` был healthy, а сеть `cowork_net` существовала — `scripts/run_containerized.sh` сам поднимает эфемерные контейнеры агента под каждую задачу. `cowork_bench` source-ит `.env` и по умолчанию использует CAMEL-раннер (`AGENT_FRAMEWORK=camel`, `IMAGE=cowork-pack:latest`); любой дефолт переопределяется через `.env`/env. Грабли окружения — в [`docs/ENVIRONMENT_QUIRKS.md`](./docs/ENVIRONMENT_QUIRKS.md).

### Минимальный `.env` для CAMEL-раннера

```bash
MODEL_PROVIDER=openai_compatible          # openai | anthropic | gemini | deepseek | aihubmix | openai_compatible
MODEL_NAME=your-model-name
MODEL_API_KEY=sk-REPLACE_ME
MODEL_API_URL=https://your-llm-endpoint/v1   # нужен для openai_compatible / aihubmix
```

### Оценка результата

Контейнерные раннеры автоматически выполняют две фазы для CAMEL и Strands: агент с санитизированным деревом задач, затем `scripts/run_eval.py` в отдельном контейнере с эталоном. Отдельную команду запускать не нужно. Прямой запуск `main.py` сохраняет прежний режим `--phase all`; для изолированного замера используйте контейнерный раннер.

`eval_res.json` содержит `pass: true|false` только для выполненной проверки. Ошибки грейдера получают `pass: null`, `status: evaluation_error`; такой прогон нельзя считать полным валидным замером. Подробности и регрессионные тесты — в [EVALUATION_INTEGRITY.md](docs/EVALUATION_INTEGRITY.md).

### Где смотреть результат

```
dumps/<task>/<timestamp>/.../SingleUserTurn-<task>/
├── traj_log.json     # config + status прогона
├── traj.json         # полная траектория (messages + tool_calls)
├── eval_res.json     # {"pass": true|false, "details": "..."}
└── workspace/        # файлы, которые сделал агент
```

Агрегат параллельного прогона — `benchmark_logs/fully_parallel_<timestamp>/summary.csv`; артефакты каждой задачи находятся в `artifacts/<task>/` внутри того же каталога прогона.

## Подключение своего раннера

`scripts/run_containerized.sh` выбирает entrypoint агента так:
- `AGENT_ENTRY=<path>` — явный путь к вашему скрипту-раннеру (высший приоритет);
- иначе `AGENT_FRAMEWORK=strands` → `main_strands.py`;
- иначе дефолт → `main.py` (CAMEL).

Контракт движка:
- принимает `--task_dir <task>` и `--max_steps <N>`;
- пишет `traj_log.json` и каталог `workspace/` под `/workspace/dumps` — оттуда их находит грейдер `scripts/run_eval.py`.

**Изоляция эталона.** Контейнерные раннеры требуют две фазы: агент с санитизированным деревом задач, затем оценка отдельно. CAMEL и Strands поддерживаются автоматически. Пользовательский раннер должен принимать `--phase agent` и выставлять `AGENT_PHASE_AWARE=1`; иначе запуск завершается с ошибкой.

```bash
# свой раннер с изоляцией эталона
AGENT_ENTRY=my_runner.py AGENT_PHASE_AWARE=1 \
  bash scripts/run_containerized.sh <task-name> 100
```

Код раннера и грейдера запекается в образ (`Dockerfile: COPY . .`), поэтому собранный из этого репозитория образ работает без host-mount'ов. Для быстрой итерации над кодом раннера — `DEV_MOUNTS=1` (оверлей host-кода).

---

## Архитектура: MCP-серверы

`configs/mcp_servers/*.yaml` регистрирует MCP-сервер, `local_servers/<name>/` содержит его код. Бэкенд для «SQL-подобных» MCP — общий PostgreSQL `cowork_pg`, схема per-MCP (например `canvas`, `moex`, `wc`, `hr1c_data`).

Данные грузятся детерминированно: **`db/init.sql.gz`** — полный дамп (все схемы, включая русские данные `rzd`, `teamly`, `moex`, `hr1c`, `gform`, релейблинг `canvas`, `wc`), автоматически применяется docker-entrypoint'ом Postgres при первом старте.

Добавить новый домен → форкнуть MCP в `local_servers/`, написать post-init миграцию `db/zzz_<name>_after_init.sql` (префикс `zzz_` гарантирует загрузку **после** `init.sql.gz` — entrypoint сортирует файлы по алфавиту), зарегистрировать её в `docker-compose.yml` (volume в `/docker-entrypoint-initdb.d/`) и сервер в `configs/mcp_servers/<name>.yaml`. Готовый рецепт — [`docs/RUSSIFICATION.md`](./docs/RUSSIFICATION.md).

---

## Структура задачи

Все задачи лежат в `tasks/finalpool/`. Каждая директория задачи имеет единый layout:

```
<task-name>/
├── task_config.json         # какие MCP-серверы и локальные тулы доступны агенту
├── docs/
│   ├── task.md              # описание задачи (показывается агенту)
│   └── agent_system_prompt.md
├── evaluation/main.py       # автоматический эвалуатор
├── preprocess/main.py       # подготовка состояния БД (запускается перед задачей)
├── initial_workspace/       # входные файлы в воркспейсе агента
└── groundtruth_workspace/   # эталонные выходы для проверки
```

Описания задач (`task.md`) написаны **без брендовых имён инструментов** — сервисы вроде базы знаний, общего календаря или LMS описаны обобщённо. Это та же конвенция обфускации, что и в исходном проекте Toolathlon: она мешает агенту срезать углы по узнаванию ключевых слов и заставляет рассуждать о реальном использовании инструментов.

## Мок-база

**Подключение**: БД `cowork_gym` на контейнере `cowork_pg` (внутри сети — `cowork_pg:5432`, с хоста — `localhost:15433`; пользователь `eigent`, пароль `camel`).

Все данные отдаёт локальный PostgreSQL, инициализируемый из сжатого дампа (`db/init.sql.gz`) плюс post-init миграции. Внешних вызовов в рантайме нет — окружение полностью контролируемо, без лимитов API, смены схем или дрейфа данных.

Данные выведены или симулированы по реальным источникам: **Kaggle OULAD** (Open University Learning Analytics) для LMS, **Kaggle HR Analytics** для корпоративного HR, биржевые ряды для финансов, комбинация **Kaggle Amazon** и **DummyJSON** для e-commerce, плюс русские форки (РЖД, база знаний, формы).

### Богатые данными схемы

| Домен | Описание | Схема |
|-------|----------|-------|
| **canvas** | LMS — курсы, пользователи, записи, задания, сдачи, тесты, рубрики, объявления (русифицированные имена/реалии) | `canvas` |
| **moex** | Биржа — котировки, финансовая отчётность, новости, опционы, держатели | `moex` |
| **woocommerce/insales** | E-commerce — товары, заказы, клиенты, купоны, отзывы | `wc` |
| **rzd** | Ж/д — станции, поезда, маршруты, места | `rzd` |
| **teamly** | База знаний (российский аналог Confluence) | `teamly` |
| **forms** | Опросы/формы на PG-бэкенде | `gform` |
| **hr1c** | Корпоративный HR | `hr1c_data` |
| **youtube** | Видеоплатформа — каналы, плейлисты, видео, транскрипты | `youtube` |

## Что отличает Cowork Bench

- **Масштаб и разнообразие.** Сотни задач по десяткам MCP-серверов и нескольким доменам данных; задачи требуют настоящей кросс-системной координации, а не одиночных lookup'ов.
- **Полностью локально и воспроизводимо.** Всё окружение поднимается из одного Docker Compose. Ключи к внешним сервисам на этапе оценки не нужны. Дамп PostgreSQL версионируется и детерминирован — результаты воспроизводимы между машинами и во времени.
- **Реалистичная сложность.** Задачи списаны с реальных рабочих процессов: HR-аналитика в Excel, сверка сдач LMS с дедлайнами в календаре, генерация презентаций из собранных данных и подобные многошаговые цели. Большинству задач нужно 4–7 инструментов.

## Harbor packaging

`harbor_adapter/` packages the same 496 tasks as self-contained
[Harbor](https://github.com/laude-institute/harbor) tasks. Task texts, fixtures,
evaluators, and the PostgreSQL seed are unchanged; MCP is exposed over HTTP so
any stock Harbor agent can run the benchmark from `task.toml` without a
benchmark-specific agent class.

```bash
python3 harbor_adapter/generate_harbor_canonical.py \
  --output datasets/cowork_harbor_canonical_v1 --all
python3 harbor_adapter/validate_harbor_canonical.py \
  datasets/cowork_harbor_canonical_v1
```

See [`docs/HARBOR_CANONICAL_PACKAGING.md`](./docs/HARBOR_CANONICAL_PACKAGING.md)
and [`harbor_adapter/README.md`](./harbor_adapter/README.md).

## Acknowledgements

Cowork Bench построен на инфраструктуре и исходных пайплайнах данных проекта:

> **Toolathlon: Benchmarking LLM Agents on Real-World Tool-Use Tasks**
> HKUST-NLP — https://github.com/hkust-nlp/Toolathlon

Дизайн схемы мок-базы, интерфейсы MCP-серверов и фреймворк оценки происходят из проекта Toolathlon (Apache License 2.0, см. [`LICENSE`](./LICENSE)). Cowork Bench локализует пул задач на русский язык, заменяет ряд внешних сервисов на российские форки и расширяет набор данных.

Каталог `local_servers/` содержит vendored-форки сторонних open-source MCP-серверов (filesystem, excel, word, powerpoint, playwright, fetch и др.) — авторство и лицензии указаны в их собственных манифестах внутри соответствующих подкаталогов.
