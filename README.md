# orchestrator

Личный демон-ассистент разработчика ADAS (один пользователь — владелец аккаунта). Читает реальные
GitLab / Jira / Mattermost под его аккаунтом, гоняет локальную модель (qwen на gmktec через
[opencode](https://opencode.ai); опционально Claude Code) и делает рутину вокруг MR: отвечает на ревью
правкой со сборкой, доводит пайплайны до мержабл, поднимает пины пакетов, ревьюит чужие MR, отвечает в
чате, присылает дайджест. Всё, что уходит людям, подписано как ответ ИИ-ассистента; что и при каких
условиях демон пишет — [`docs/safety.md`](docs/safety.md).

## Юзкейсы

Устройство — [`docs/archive/inbox_restructure_plan.md`](docs/archive/inbox_restructure_plan.md) (схема). «Мои MR» — где я
автор **или** в Assignees (`GitlabLive.open_mrs`). Расписание — `config/jobs.yaml`.

**Inbox — всё, что пишут люди** (`agents/inbox/`: ядро `core.py` + адаптеры; промпт у каждого источника свой).
Тикет есть → ход в сессии задачи, нет → в сессии треда. Вердикты: ответить / сделать (`work`) / ❗ к тебе / пропустить.

| Пайплайн (джоба) | Адаптер | Что делает | Триггер |
|---|---|---|---|
| `gitlab_comments` (`gitlab-comments`) | `inbox/gitlab.py` | ревью-треды моих MR → триаж (fix / answer / human / ignore) → правка кодером → verify-сборка → push → ответы в треды, описание MR | 30 мин |
| `gitlab_chat` (`gitlab-chat`) | `inbox/gitlab.py` | `@qwen …` в тредах моих MR → свободный ход (в MR с тикетом — сессия задачи; занята — форк) → ответ в тред; просят правку — `fix` в очереди `work`, коммит ответом в тот же тред | 5 мин |
| `jira_comments` (`jira-comments`) | `inbox/jira.py` | комментарии людей в моих тикетах → answer / work (в очередь `work`: правка в MR задачи или анализ на чтение — беги, CI, код; итог «Сделал: …» в тикет) / human / ignore → ответ в тикет с `[~автор]` | 15 мин |
| `chat` (`chat`) | `inbox/mm.py`, `inbox/mention.py`, `inbox/sessions.py`, `inbox/act.py` | `@qwen` в Mattermost, упоминания меня другими и личные сообщения мне (`chat.dms`). Ход — в сессии нужной работы (MR / задача): ссылка в сообщении или треде, привязка треда, иначе выбор по каталогу моих сессий по смыслу; холодная сессия — тред с подсказкой «связано с», занятая задачей — форк. `@qwen`: ответ всегда + блок действий в конце (`ticket` — тикет на меня из треда; `do` — пайплайн `task` по моему тикету; `fix` — правка в моём MR через очередь `work`, сборка, push; `background` — долгая работа в очереди), несколько за ход. Упоминание: молчит, если не поможет; ответ / `fix` в моём MR / работа на чтение / `task` по моему тикету / «❗ к тебе» (новые тикеты и чужие MR — мне) | 1 мин |
| `work` (`work`) | `inbox/queue.py` | фоновая очередь в ledger (виды `mm.chat` — фоновый ход чата, `act.work` — правка в моём MR / работа на чтение по просьбе из MM, GitLab, Jira (`inbox/act.run_work`), `task.run`, `task.resume`), без приоритета на модель; незавершённое после перезапуска — заново | 1 мин |
| `mm_follow` (`mm-follow`) | `inbox/follow.py` | треды MM по моей работе (где отвечал чат, со ссылкой на мой MR/тикет): новое без @ — факт в карточку работы (меняет план — «❗ к тебе»), вопрос ко мне — как упоминание; треды-каналы — только сообщения с ссылкой на работу / моим именем | 5 мин |
| `watch` (`watch`) | `care/watch.py` | снимок моих MR и тикетов → события (`core/events`): новый head, CI, мерж, влит/закрыт, статус тикета; каждое — в журнал карточки | 10 мин |
| `events` (`events`) | `care/watch.py` | диспетчер событий → обработчики: откат пина сабмодуля по `mr.head` (`care/scenarios`, report / fix — рамки `autonomy.pin_rollback`), продолжение ждущих задач по `mr.merged`, пересчёт «до закрытия»; «падает у всех» — в `fix_pipeline` | 1 мин |
| `open_items` (`open-items`) | `care/open_items.py` | открытые пункты работы: каждое «❗ к тебе» (треды ревью, CI, precheck, ревью задачи, анализ, «закрыть?», упоминания), шаги «до закрытия» и пререквизиты (мерж, выпуск, пин, ревьюер, апрув, заезд, ответ) — с правилом закрытия по типу; демон сам берёт свои шаги (`autonomy.self_steps`, ≤ 2 попыток), «дождались» → продолжение задачи, висит — напоминание; видно в дайджесте «⏳ ВИСИТ», `orc_status`, `@qwen что висит` | 30 мин |
| `close_plan` (`close-plan`) | `care/close_plan.py` | шаги до закрытия моих задач и эпиков с исполнителем (я / демон / другие): по MR, состоянию задачи, без MR — ход модели по описанию; → `orc_status` и раздел дайджеста «🎯 ЧТОБЫ ЗАКРЫТЬ» | 08:40 |
| `interventions` (`interventions`) | `reports/interventions.py` | журнал моих ручных вмешательств за неделю (коммиты не от демона, комментарии, просьбы @qwen) + кандидаты в сценарии → сообщение мне | 7 дн |
| `session_archive` (`session-archive`) | `care/session_archive.py` | сессии влитых MR и закрытых тикетов → архив (карточка остаётся) | 07:30 |

Общая механика «сделай» — `agents/work.py`: ход в сессии, разбор отчёта, посадка правки в MR (lock-файлы →
стиль → сборка/verify → коммит → push с lease). Все коммиты и пуши демона (inbox, task, care) — через его
хелперы `commit` / `merge_commit` / `push` / `commit_push` / `push_branch_mr`.

**Сам находит работу** (`agents/care/`: `pipeline.py`, `bump_deps.py`, `review.py`; задача — `agents/task.py`;
отчёты — `agents/reports/`; здоровье демона — `agents/infra/`):

| Пайплайн | Что делает | Триггер |
|---|---|---|
| `fix_pipeline` | мои MR до мержабл: ребейз (серверный, провал → локальный; конфликт в коде — merge target моделью), бампы пинов и сабмодулей (`bump_deps`), нажатие ручных джоб (`play_manual`), перезапуск упавших HIL-джоб (`retry_jobs`), retry инфраструктуры, clang-format, правка кода по трейсу, lock-update | 20 мин |
| `mr_review` | MR, где я ревьюер (и мои): одно исчерпывающее ревью → фильтр → замечания на строки; сопровождение своих тредов (снимать — только после ответа автора) и апрув по полям GitLab | 1 ч |
| `task` | тикет Jira → план → правка по шагам → MR + комментарий в тикет; открывает сессию задачи | вручную |
| `digest` | статус задач и MR → Mattermost | 09:00 |
| `selfcheck` / `netcheck` | тесты, бэг, сеть, версии / корп-сеть NetBird | 08:50 / 5 мин |

Каждый прогон (кроме `notify.skip_jobs`: чаты, дайджест) шлёт одно сообщение «что сделал» в
`notify.channel` (`~orchestrator`), длинное — частями «(1/N)»; ❗ — к человеку, один раз на head/тред.

## Как запущено

Демон живёт в docker-контейнере `orchestrator` на gmktec (образ `docker-dev_container`: ubuntu 22.04 +
conan + cmake + clang; `restart: always`, host-сеть, `HOME=/workspace` — смонтированная домашняя). Пакет
лежит в `~/atom/orchestrator`, запуск — из родителя: `python3 -m orchestrator.cli daemon`
(`deploy/entrypoint.sh`).

**Контейнер не удаляется и не пересоздаётся** (`docker rm`, `docker compose down`, `up --force-recreate`):
в нём локальные зависимости. Перезапуск — только `deploy/restart.sh`.

```bash
cd ~/atom
python3 -m unittest discover -s orchestrator/tests -t .    # ~285 тестов, офлайн (со снимками промптов)
python3 -m orchestrator.cli list                           # пайплайны и агенты
python3 -m orchestrator.cli run gitlab_comments --mr <URL>    # один MR, live (по умолчанию пишет!)
python3 -m orchestrator.cli --dry run mr_review            # dry: наружу ничего
python3 -m orchestrator.cli --dry-live run task --ticket ADAS-NNNNN  # боевые чтения, правка — патчем в var/traces
python3 -m orchestrator.cli run task --ticket ADAS-NNNNN [--fresh]   # задача; --fresh — сессия заново
python3 -m orchestrator.cli tick | daemon | --dry daemon   # один тик / демон / демон с dry у всех джоб
```

`cli run` по умолчанию **live**; `--dry` и `--dry-live` ставятся до подкоманды. Ручной прогон в
контейнере: `docker exec -it orchestrator zsh`, дальше те же команды из `/workspace/atom`.

Зависимости: ядро — только стандартная библиотека Python ≥ 3.10 (`pyproject.toml`). Живые адаптеры
GitLab/Jira/Mattermost — через приватный `atom_services_suite` (берётся из `~/atom/atom_services_suite/src`,
PAT — `~/.services_data_cache/tokens.json`); бэги — приватные `player_api_py`, `adas_spec` и `numpy`,
`protobuf` (extra `bags`). Бинарники: `opencode` (`OPENCODE_BIN`), опционально `claude`; `git`,
`pre-commit`, conan.

## Движок: opencode и Claude Code

ИИ-слой — headless `opencode run` на локальном qwen (`~/.config/opencode/opencode.json`: provider
`local-server` → `localhost:8080`). У модели в `opencode.json` — `"options": {"chat_template_kwargs":
{"preserve_thinking": false}}`: рассуждения прошлых ходов не возвращаются в окно (−17…36% промпта к концу
сессии, проверено eval-ом 22.11); описание модели — целиком (частичный оверрайд opencode не применяет). Агенты с правами — `deploy/opencode-agents.json` (раздел `agent`
переносится в `opencode.json`): `orc-reader` (чтение, git на чтение, MCP), `orc-dev` (+ правка),
`orc-chat` (чат: чтение и безопасный bash). Адаптер — `services/engines/opencode.py` (`ctx.services.opencode`: `run` — агентный ход в рабочем
дереве, `ask` — чистый трансформ, `dump_session` — транскрипт).

Свои примитивы отданы модели MCP-серверами: `orcgitlab` (`services/mcp/gitlab.py`: `ci_health`, `ci_trace`,
`mr_diff`, `mr_info`, `mr_discussions`, `gitlab_file`/`gitlab_grep`/`gitlab_tree` по ref, `gitlab_mrs`,
`mrs_for_ticket`, `git_read`, `jira_issue`, `jira_search`, `create_mr`) и `orcbags` (ниже).

Роутер `agents/taskctx.py engine`: движок юзкейса — `engines.<юзкейс>`, иначе `engines.default`
(`opencode`). `claude` — Claude Code (`claude -p`) по подписке, модель — `claude.model`; те же MCP, роли
через `--allowedTools`. Юзкейс целиком на одном движке. Разово:
`ORC_ENGINES__TASK=claude python3 -m orchestrator.cli --dry-live run task --ticket ADAS-NNNNN`.

## Сессии и голоса

**Задача = сессия.** Ключ — тикет из ветки или заголовка MR (`taskctx.parent_ticket`, `session_key`); id
настоящей сессии (`ses_…`) хранится в ledger как `opencode.session.<тикет>` (у Claude Code —
`claude.session.<тикет>`). `task`, `gitlab_comments`, `fix_pipeline`, `gitlab_chat` по MR с тикетом,
`jira_comments` и задачи `work` из очереди продолжают одну сессию — агент помнит, что и почему менял. Свой MR
без тикета и чужой MR — сессия по MR (`opencode.session.mr-…`), чат MM — сессия нужной работы
(`inbox/sessions.py`: ссылка → тред → привязка треда → выбор по каталогу), иначе — по треду (`thread-<root_id>`);
«оформи задачей» в треде делает сессию треда сессией нового тикета. Сессия занята цепочкой задачи — чат ходит в
её форк (`slots.session_busy`). Выбор сессии для MR/Jira — `agents/inbox/core.py session_for`. Ход начинается с дельты: в ветку пушил
человек — «появились коммиты не от тебя»; сессии нет — сначала ход восстановления контекста. Сжатие
истории — сам opencode (`compaction.auto`).

```bash
python3 -m orchestrator.cli audit --run <run_id>   # что делал прогон (ses_id в журнале)
python3 -m orchestrator.cli trace [<run_id>]       # транскрипт: промпт, ходы, тулзы, финал
opencode -s <ses_id> --continue                    # подключиться к сессии агента руками
```

**Голоса.** Под одним аккаунтом говорят владелец (без подписи) и ассистенты юзкейсов. Подпись —
`services/disclosure.py`: `🤖: ` в начале ответа и невидимая метка роли — в GitLab тег `<!-- orc:role:<роль> -->`,
в Jira пустой макрос `{anchor:orc-role-<роль>}`, в Mattermost без метки (там различаем только «ассистент или
человек»). Прежний футер `🤖 Ответ подготовлен: <роль> · AI-generated` в конце по-прежнему распознаётся.

| Роль | Имя роли (прежний футер) | Где |
|---|---|---|
| `review` | ИИ-ассистент ревью | замечания, ответы и закрытие своих тредов, комментарий к апруву |
| `fix_comments` | ИИ-ассистент правок по ревью | ответы на ревью-треды, описание MR (юзкейс `gitlab_comments`; имя роли — прежнее: тег уже стоит в репликах GitLab) |
| `jira` | ИИ-ассистент задачи (Jira) | ответы на комментарии в тикетах (`jira_comments`, `work`) |
| `chat` | ИИ-ассистент (чат) | ответы `@qwen` в Mattermost (и итоги фоновых задач) и в тредах GitLab |
| `task` | ИИ-ассистент задачи | MR задачи, комментарий в Jira |
| `pipeline`, `assistant` | ИИ-ассистент пайплайна / ИИ-ассистент | заведены, сейчас не используются / по умолчанию |

По метке роли (тег GitLab, anchor Jira; в MM — по префиксу «🤖:») юзкейсы разводят реплики (`disclosure.voice`, `role_of`): ассистент
правок отвечает людям, самому владельцу и ассистенту ревью; ассистент ревью сопровождает только свои треды и
снимает своё замечание только после ответа автора; ассистент не отвечает сам себе. Отчёты в канал
оркестратора и коммиты — без подписи.

## Жизненный цикл MR

```
тикет ──task──► сессия opencode.session.<тикет> ──► ветка + MR (тикет в ветке/заголовке)
                      ▲ resume той же сессии                    │
     gitlab_comments ◄───┤◄──── ревью-комменты ◄───────────── MR открыт
     jira_comments ◄─────┤◄──── комменты тикета (work — через очередь)
     fix_pipeline ◄───┘◄──── отстал / красный CI / HIL упал / ручная джоба / свежий пакет / сабмодуль
```

| Событие на MR | Юзкейс | Действие | Гейт перед push |
|---|---|---|---|
| новый ревью-коммент | `gitlab_comments` | триаж → правка (orc-dev, не больше `max_fixes_per_mr` за ход, минимальная) → ответ в тред | verify обязателен (`config/verify/<repo>.sh`) |
| комментарий в тикете просит правку | `jira_comments` → `work` | триаж → очередь → правка в MR задачи → ответ в тикет | тот же verify |
| отстал и (конфликт / красный CI / GitLab требует ребейз; `fix_pipeline.rebase: always` — всегда) | `fix_pipeline` | без конфликта — ребейз GitLab API (ждём результат; провал → локально); lockfile — механически; ссылка на сабмодуль — потомок, разошлись — к человеку; код — merge target, конфликты решает модель (пины зависимостей — новее из target) | после merge — verify; push с lease |
| красный CI | `fix_pipeline` | infra — retry; lint — clang-format версии CI; lock-check — нажать lock-update; код — кодер | verify, если есть скрипт |
| ручная джоба активна | `fix_pipeline` | нажать (`play_manual`, раз на head) | — |
| упала HIL-джоба на стенде | `fix_pipeline` | перезапустить по порядку `retry_jobs` (auto_tests, затем гейт test-status), не больше `max_job_retries` на head | — |
| мой MR опубликовал пакет / MR-источник влит и вышел тег / вышел релиз rc | `bump_deps` | пин в `conanfile.py` (+ зависимости, которых требует релиз) → lock скриптом `config/lock/<repo>.sh` (старое разрешение из базы убирается) → push | `.lock` в репе без скрипта — не пушим; сборку проверяет CI |
| ветка MR сабмодуля ушла вперёд | `bump_deps` | ссылка на сабмодуль → голова ветки (`fix_pipeline.submodules`) → push | сборку проверяет CI |

Инварианты: не уверен — к человеку (❗ в канал, в GitLab не пишется); один ход на одно состояние (дедуп по
head-sha и треду; проваленная попытка — не чаще `fix_pipeline.retry_after`, 4 ч); пустой MR не трогаем;
демон правит свой клон `<workspace>/.orc/<имя>`, ручные чекауты в `~/atom` не трогает. Цикл кончается,
когда MR влит или закрыт.

## Промпты, рунбуки, скиллы

Тексты для модели — `config/prompts/<юзкейс>.md` (файл на юзкейс, ходы — секции `<!-- prompt: имя -->`);
код только подставляет данные: `prompts.render("gitlab_comments.triage", …)`. Читаются на каждом вызове —
правка без перезапуска; тест не даёт оставить висячую секцию или ссылку, снимки `tests/snapshots/` — изменить
текст хода незаметно. Рунбуки юзкейсов —
`config/runbooks/usecases/*.md`; рунбук репы — скилл `config/skills/runbook-<репа>` (модель открывает
сама). Скиллы — `config/skills/<имя>/SKILL.md`; `~/.config/opencode/skills` — симлинк на этот каталог
(`ln -sfn ../../atom/orchestrator/config/skills ~/.config/opencode/skills`).

## Бэги проездов (MCP orcbags)

`bag_find`, `bag_topics` (из индекса архива, без скачивания), `bag_fetch` (нужные топики и окно), `bag_read`,
`bag_grep` (кадры по условию), `bag_stats`, `bag_build`, `bag_nodehealth`. Бэг (3–7 ГБ tar в S3) целиком не
качается: индекс tar — Range-запросами (`~/atom/bags/.index/`), дальше только нужные члены архива. Кэш —
`~/atom/bags/<BAG>/` (открывает `player_api_py.BinaryBag`); типы сообщений бэг несёт сам (`params.json`).
Порядок разбора — скилл `bag-analysis`.

Попросить разбор бегов можно и без задачи: «@qwen проанализируй беги …» в MM (действие `background` —
сразу «взял», итог позже в тред) или комментарием в тикете (`jira_comments` → `work`, итог — в тикет).

## Эксплуатация

**Перезапуск** — `~/atom/orchestrator/deploy/restart.sh [--no-wait]`: ждёт конца ручных прогонов
`orchestrator.cli` в контейнере, затем `docker stop -t 3600` (демон по SIGTERM не начинает новых джоб и
дорабатывает текущую) и `docker start`. Голый `docker restart` убивает джобу через 10 с.

**Сторож на хосте** — `deploy/watchdog.py`, systemd user timer `deploy/orc-watchdog.{service,timer}` раз в
10 мин (установка — в шапке `.service`): контейнер остановлен → `docker start` + строка в канал; лог молчит
дольше 90 мин → строка в канал (без перезапуска); идёт `restart.sh` — не вмешивается. Сообщения — раз на
событие (`~/.cache/orc-watchdog.json`).

**NetBird (корп-доступ).** gmktec в меше `vpn.e-kama.com`, интерфейс `wt0`; демон ходит в GitLab/Jira
напрямую (`ORC_NO_PROXYCHAINS=1`). Внутри контейнера `netcheck` пишет ❗ при падении. Сторож на хосте при
отключённом NetBird сам запускает `netbird up --no-browser` и присылает в канал **SSO-ссылку** — открыть,
войти (почта atom.team + 2ФА); подключился — строка в канал. Вручную:

```bash
netbird status                                  # NeedsLogin → переподнять
sudo netbird up -m https://vpn.e-kama.com:443   # ссылка SSO — открыть, команду не прерывать до «Connected»
curl -s -o /dev/null -w "%{http_code}\n" https://gitlab.int.e-kama.com/api/v4/version   # 401 = достижим (ping закрыт)
```

**Установка и проверка.** `deploy/install.sh [--watchdog]` — идемпотентно: агенты из
`deploy/opencode-agents.json` в `~/.config/opencode/opencode.json` (с бэкапом), заготовка
`config/settings.local.yaml` (CHANGE_ME), с `--watchdog` — сторож; в конце `orc health`. Контейнер не трогает.
`python3 -m orchestrator.cli [--state DIR] health` — конфиг, GitLab, Jira, Mattermost, модель, свежесть
демона (последний прогон не старше `--stale`, 30 мин); код выхода 1 — что-то красное.

**Логи и журнал.**

```bash
docker logs -f orchestrator                     # или ~/atom/orchestrator/var/orchestrator.log
python3 -m orchestrator.cli runs [--limit N]    # прогоны: run_id, статус, джоба, dry
python3 -m orchestrator.cli audit [--run ID] [--llm]   # журнал эффектов; --run — целиком
python3 -m orchestrator.cli trace [ID]          # транскрипт хода (var/traces/*.md)
```

**Git в контейнере** — свой глобальный конфиг `~/.orc_gitconfig` (entrypoint: `~/.gitconfig` хоста без
SOCKS-прокси и credential-хелпера); fetch/push — по HTTPS+PAT, при сетевой ошибке через прокси — повтор
напрямую.

**Вне gmktec** — туннель к qwen (порт 8080 закрыт NAT):
`ssh -N -o ExitOnForwardFailure=no -L 8080:localhost:8080 gmktec-wan`.

## Где что лежит

| Путь | Что |
|---|---|
| `config/settings.yaml` | настройки (справочник — [`docs/settings.md`](docs/settings.md)) |
| `config/settings.local.yaml` | личное поверх (git-ignored) |
| `config/secrets.env` | пароли для headless-релогина Jira/MM (git-ignored, `env_file` compose) |
| `config/jobs.yaml` | расписание джоб (формат — в `docs/settings.md`) |
| `config/prompts/`, `config/runbooks/`, `config/skills/` | промпты, рунбуки, скиллы |
| `config/verify/<group__proj>.sh` | verify-гейт перед push (сборка + тесты) |
| `config/lock/<group__proj>.sh` | перегенерация conan lock |
| `var/` | состояние: `ledger.sqlite3` (прогоны, аудит, дедуп, id сессий), `orchestrator.log`, `traces/`, `locks/` |
| `deploy/` | Dockerfile, compose, entrypoint, `restart.sh`, сторож |
| `agents/` | юзкейсы по слоям: `inbox/` (входящие: gitlab, jira, mm, очередь `work`), `work.py` (ход, посадка, все коммиты и push), `care/` (review, pipeline, bump_deps), `task.py`, `reports/` (digest, backlog), `infra/` (selfcheck, netcheck); `taskctx.py`, `prompts.py` — общие. `core/`, `runtime/` — реестр, контекст, ledger, планировщик; `services/` — адаптеры |
| `tests/snapshots/` | снимки промптов: тексты ходов модели по юзкейсам, сверяются побайтно (`ORC_UPDATE_SNAPSHOTS=1` — осознанно обновить) |
| `docs/` | [`safety.md`](docs/safety.md), [`settings.md`](docs/settings.md), [`inbox_restructure_plan.md`](docs/archive/inbox_restructure_plan.md) (схема юзкейсов), дизайн-заметки |
