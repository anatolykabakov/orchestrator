# orchestrator_mvp

Оркестратор ИИ-агентов для разработки ADAS: читает реальные GitLab / Jira / Mattermost,
гоняет локальную модель (qwen на gmktec) и выполняет рутину вокруг MR — ревью, ответы на
ревью-комменты с правкой и сборкой, доводку пайплайнов, чат-ассистента, дайджесты.

Вырос из вертикального среза дизайна ([`../orchestrator_redesign_plan.md`](../orchestrator_redesign_plan.md)):
**zero-dep** (только stdlib Python 3.10+), **offline-first** (всё тестируется без сети на
детерминированном `ScriptedBackend`), **граница MVP↔прод в трёх адаптерах** (см. ниже).
Боевой режим работает как демон в docker на gmktec.

## Запуск

```bash
cd /home/anatoly/atom/tmp                                     # каталог с пакетом orchestrator_mvp
python3 -m unittest discover -s orchestrator_mvp/tests -t .   # 88 тестов, ~0.3с, без сети

python3 -m orchestrator_mvp.cli list                          # реестр: пайплайны + агенты
python3 -m orchestrator_mvp.cli run mr_review                 # dry (деф.) — наружу 0
python3 -m orchestrator_mvp.cli run fix_comments --live --mr <URL>   # боевой таргет одного MR
python3 -m orchestrator_mvp.cli run fix_comments --live --mr <URL> --write  # с записью наружу
python3 -m orchestrator_mvp.cli daemon --live                # демон-планировщик (прод)
python3 -m orchestrator_mvp.cli daemon --live --dry          # демон, но все джобы форсированы в dry
python3 -m orchestrator_mvp.cli runs | audit                 # история прогонов / журнал эффектов
```

Два независимых флага: `--live` = боевые бэкенды (qwen/aider/GitLab/Jira/MM) вместо фейков;
`--write` = писать наружу (без него — dry: вычисляем намерение, наружу ничего).

## Пайплайны (джобы)

| Пайплайн | Что делает | Боевой триггер |
|---|---|---|
| `fix_comments` | нерешённые ревью-комменты на МОИХ MR → решение в ЕДИНОМ контексте задачи (covered/fix/discuss) → covered отвечает ссылкой, fix правит кодером и пушит **только после зелёного verify** | 30м |
| `mr_review` | MR, где я ревьюер → ReAct-анализ с read-only инструментами → подтверждённые findings инлайн (дедуп по head-sha) | 1ч |
| `fix_pipeline` | мои MR → rebase / retry-флейка / lint-fix / код-фикс до мёржабл | 20м |
| `chat` | мои `@qwen` в любом канале Mattermost → ответ тредом (дедуп по post_id) | 1м |
| `task` | тикет → план → правка кодером с self-correction+judge → MR (один MR на репо) | — |
| `digest` | статус-дайджест → Mattermost | 09:00 |

Все джобы — под `ctx.acting`-гейтом (dry/live один код) и дедупом через SQLite-леджер:
эффект помечается ПОСЛЕ факта, повторный прогон не делает то же дважды.

## Ключевая идея fix_comments (почему работает на слабой модели)

Урок эксперимента: локальная модель слепа на изолированном комменте, но с **полным
контекстом задачи** (тикет + все MR задачи с диффами + рунбуки репо) решает верно. Поэтому
агент собирает единый контекст один раз на MR и спрашивает по каждому треду:
`covered` (уже сделано в другом MR задачи → ответ-ссылка), `fix` (чинится тут → кодер →
сборка+тесты → push), `discuss`/`ignore` (человеку). Триаж — структура orchestra, надёжность
даёт контекст. verify обязателен: нет зелёной сборки → НЕ пушим, тред отдаём человеку.

## Verify-гейт (сборка+тесты перед пушем)

`services/repo.build_ok` запускает сборку+тесты репо **обычными командами** — оркестратор
живёт внутри сборочного контейнера (conan/cmake/ninja/clang), отдельный docker-раннер не
нужен. Per-repo команды — в `config/verify/<project-slug>.sh` (напр. local_map_builder:
conan install → cmake → ctest, без тяжёлых bag-тестов). `require=True` (как orchestra
autofix): нет зелёной сборки → `False` → пуша нет. Перед работой с репо — чистый чекаут
(`ensure_repo`: `git checkout -- .` + `rm -rf build` + fetch + checkout ветки MR).

## Прод-деплой (docker на gmktec)

Демон работает в контейнере `orchestrator` (образ `docker-dev_container` — ubuntu+conan+
cmake+ninja+clang), docker держит его `restart: always`.

```bash
cd ~/orchestrator_mvp/deploy && docker compose up -d        # поднять демон
docker compose logs -f                                       # или: tail -f ~/orchestrator_mvp/var/orchestrator.log
```

Compose (`deploy/docker-compose.yml`) минимально отличается от dev-контейнера: `HOME=/workspace`
(тогда PAT из `~/.services_data_cache/tokens.json`, conan из `~/.conan2`, secrets — всё из
смонтированной домашней), `command: … daemon --live`, host-сеть (qwen на localhost:8080,
резолв gitlab.int/nexus). conan-home с remote `atom` лежит в `~/.conan2` на хосте.
Расписание — `config/jobs.yaml`; `deploy/orchestrator.service` — systemd-вариант (не используется, docker сам рестартит).

## Граница MVP ↔ прод

Заменить ровно три вещи, остальное (ядро/рантайм/агенты/леджер) неизменно:
- `services/fakes.FakeGitlab` → **`services/gitlab_live.GitlabLive`** (PAT, по контракту FakeGitlab).
- `services/llm.ScriptedBackend` → **`services/qwen_backend.QwenBackend`** (HTTP к qwen).
- `services/llm.Coder` → **`services/aider_coder.AiderCoder`** (aider+qwen в чекауте; порт `implement(wt,prompt,system)`).

Боевой режим: `build_environment(..., live=True)`. Jira/Mattermost — `JiraLive`/`MattermostLive`
(password-login из `config/secrets.env`, git-ignored; без него деградируют).

## Архитектура (маппинг на план)

| Пункт плана | Где в коде |
|---|---|
| §2 Модель `(ctx,value)->value` + комбинаторы | `core/agent.py` (Pipeline/ForEach/Branch/Filter/Limit/Tap/Produce/Parallel/Retry) |
| §2 Реестр имя→агент; уровни agent/pipeline/job | `core/registry.py`, `agents/*`, `config/jobs.yaml` |
| §3 Scheduler(что/когда) отдельно от Runner(один триггер) | `runtime/loop.py`, `runtime/runner.py` |
| §3 Триггеры (interval/at/daily/manual/after) + per-job flock | `runtime/triggers.py`, `runtime/lock.py` |
| §4 SQLite-леджер: mark-after-effect + audit + runs | `core/ledger.py`, `runtime/runner.py` |
| §5 Два LLM-порта (Control+Coder), markdown НЕ JSON | `services/llm.py`, `agents/prompts.py` |
| §6 Read-only ReAct-цикл анализа + песочница пути | `services/agentloop.py`, `services/tools.py`, `agents/review.py` |
| §7 dry-гейт `ctx.acting` (один код, два режима) | `core/context.py`, виден в `audit` |
| §8 Grounded self-correction (edit→build→feedback) + judge | `agents/task.py`, `services/repo.py` |
| §10 Слоёный конфиг (yaml < env < params) + jobs.yaml | `core/settings.py`, `config/*.yaml` |
| единый контекст задачи для fix_comments | `agents/taskctx.py`, `agents/fix_comments.py` |
| задача = сессия (память по тикету + компактизация) | `core/session.py` (`TaskSession`), план в [`ROADMAP.md`](ROADMAP.md) |

## Память: 3 плоскости (см. ROADMAP)

Разные законы записи → разные дома, не слить:
- **Session** (контекст) — `core/session.py`: полный нарратив задачи по тикету (обмены с моделью
  + `event` план/решение/действие/результат), снапшот `var/sessions/{TICKET}.json`, компактизация
  при переполнении окна (два бюджета: `recall_tokens` входит в промпт, `threshold/keep` сжимают
  хранимый транскрипт). Переписывается при сжатии. Это «память, которую читает модель».
- **Ledger** (control) — `core/ledger.py`: `done`/`mark` (идемпотентность), `audit` (эффекты),
  `runs` (история), `state` (`set_state/get_state` — вотермарки/sig-дедуп). Append-only. Это
  «делали ли X / менялся ли контент».
- **FactMemory** (долговременная) — межзадачные факты репо/проекта, append-only. Пока не сделано.

Песочница `store/` (items/issues/seen) ретайрнута: items→Session, seen→Ledger.state/done,
issues→JIT из GitLab/Jira (`select_*`) + `agents/backlog.py`.

## Туннель к qwen (локальная разработка)

Боевой кодер ходит в qwen (`halogen-flash-server`, OpenAI-совместимый, `halogen-qwen3.8-flash-next`)
на gmktec. Порт 8080 наружу закрыт NAT (WAN форвардит только ssh:2222). Для локального запуска —
SSH-туннель (в самом контейнере на gmktec он не нужен: host-сеть):

```bash
ssh -N -o ExitOnForwardFailure=no -L 8080:localhost:8080 gmktec-wan
curl -s localhost:8080/v1/models                # проверка
```

`ExitOnForwardFailure=no` обязателен: в ssh-конфиге `gmktec-wan` висит reverse-форвард 1080,
его сбой иначе роняет туннель. Эндпоинт/модель — `config/settings.yaml` (`qwen.base_url`, `qwen.model`).

Намеренно НЕ реализовано (план §11): свой JSON tool-loop кодер, агентный планировщик,
JSON в control-plane, мульти-агентный debate, вектор-БД/RAG.
