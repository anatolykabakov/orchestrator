# Настройки

Слои (низко → высоко): значение по умолчанию в коде < `config/settings.yaml` < `config/settings.local.yaml`
(git-ignored, личное и секреты) < переменные `ORC_*` (`ORC_REVIEW__MAX_MRS_PER_RUN=7` → `review.max_mrs_per_run`,
`__` — уровень вложенности). Разбор — свой YAML-поднабор (`core/settings.py parse_yaml`): вложенные мапы,
списки скаляров **блоком** (`- item`), скаляры, комментарии. Списков `[a, b]` и списков мап нет.

При старте `core/settings.py validate` пишет в лог предупреждение о неизвестной верхней секции (список —
`KNOWN_SECTIONS`) и о пустом `user.login`. Ключи внутри секций не проверяются: опечатка в ключе молча даёт
значение по умолчанию.

Личные значения (логин, канал, автор коммитов, хосты) читаются ещё и без контекста демона —
`services/identity.py` (MCP-серверы и сторож на хосте — отдельные процессы).

Колонка «Деф.» — значение в коде, если ключа нет; «—» — значения по умолчанию нет.

## Секции `config/settings.yaml`

### `user`, `git`, `jira`, `gitlab` — кто я и куда ходим

| Ключ | Деф. | Смысл | Читает |
|---|---|---|---|
| `user.login` | `""` | Логин в GitLab/Jira/Mattermost; пусто — предупреждение при старте | `services/identity.py login` → `services/integrations/jira.py` |
| `git.author_name` | `orchestrator` | Автор коммитов демона в продуктовых репах | `services/identity.py git_author` → `services/vcs/repo.py _set_identity`, `services/vcs/git.py`, `services/vcs/ci_verify.py` |
| `git.author_email` | `orc@atom.team` | То же, почта | то же |
| `jira.url` | `https://jira.e-kama.com` | База Jira (ссылки на тикеты, netcheck) | `services/identity.py jira_url` → `agents/infra/netcheck.py`, `agents/mcp/gitlab.py` |
| `gitlab.host` | `gitlab.int.e-kama.com` | Хост GitLab | `services/identity.py gitlab_url` → `services/gitlab_api/live.py`, `agents/infra/netcheck.py` |

Логин GitLab для «мои MR» берётся из токена (`GitlabLive.me()`), а не из `user.login`.

### `review` — ревью и общие лимиты по MR

| Ключ | Деф. | Смысл | Читает |
|---|---|---|---|
| `review.projects` | — | Нет в `settings.yaml`. Охват — все открытые MR, где я автор, исполнитель или ревьюер, в любых проектах. Живой GitLab-адаптер параметр игнорирует, фильтр работает только в фейках тестов | `agents/care/mr/review/queue.py`, `agents/inbox/gitlab/queue.py`, `agents/care/mr/pipeline/` |
| `review.max_mrs_per_run` | `3` (в yaml 10) | Сколько MR за прогон: `mr_review`, `gitlab_comments`; `fix_pipeline` | `agents/care/mr/review/queue.py take_turn`, `pipelines/` |
| `review.approve` | `true` | Выключатель апрува | `agents/care/mr/review/approve.py blockers` |
| `review.effort` | `high` | Уровень `/code-review <effort>`, если `engine: claude` | `agents/care/mr/review/turn.py review_pass` |
| `review.max_comments_per_mr` | `6` | Замечаний на MR за всю его жизнь | `agents/care/mr/review/findings.py filter_findings` |
| `review.max_nits_per_mr` | `3` | Некритичных замечаний в первом проходе (в повторных — 0) | `agents/care/mr/review/findings.py filter_findings` |
| `review.max_rounds` | `1` | Моих ответов в треде, дальше — к владельцу аккаунта (handoff) | `agents/care/mr/review/threads.py settle_threads` |

### `gitlab_comments`

| Ключ | По умолчанию | Что делает | Кто читает |
|---|---|---|---|
| `gitlab_comments.max_fixes_per_mr` | `5` | Сколько тредов с вердиктом `fix` уходит кодеру за один ход; остальные — без ответа и без дедупа, их берёт следующий прогон | `agents/inbox/gitlab/one.py` |
| `gitlab_comments.rebase` | `true` | Есть fix-треды — до правки ветка MR ребейзится на свежий target: кодер правит и сборка проверяет код таким, каким он вольётся. Конфликт (кроме lockfile'ов) — rebase --abort, правка по ветке как есть | `agents/inbox/gitlab/one.py _rebase` |

### `inbox` — общее у адаптеров входа (`agents/inbox/`)

Лимит адаптера читается из его секции (`gitlab_comments.*`, `jira_comments.*`), нет — из `inbox.<имя>`,
нет и там — умолчание в коде (`agents/inbox/core.py limit`).

| Ключ | По умолчанию | Что делает | Кто читает |
|---|---|---|---|
| `inbox.max_fixes_per_mr` | — | Общий запасной для `gitlab_comments.max_fixes_per_mr` | `agents/inbox/core.py limit` |
| `inbox.max_works` | — | Общий запасной для `jira_comments.max_works` | `agents/inbox/core.py limit` |
| `inbox.work_per_run` | `1` | Задач очереди `work` за прогон джобы `work` | `agents/inbox/queue.py take` |
| `inbox.ticket_project` | `ADAS` | Проект Jira для тикета из треда | `agents/inbox/mm.py _make_ticket` |
| `inbox.ticket_type` | `Task` | Тип тикета из треда | `agents/inbox/mm.py _make_ticket` |
| `inbox.ticket_fields` | `{}` (в yaml: `customfield_10111: "1455"` — Team = ADAS Appware) | Обязательные поля проекта при создании тикета из треда | `agents/inbox/mm.py _make_ticket` |
| `inbox.chat_attempts` | `3` | Сбоев на одном сообщении MM до отказа: дальше сообщение помечено, ошибка — в тред | `agents/inbox/mm.py` |
| `inbox.work_attempts` | `2` | Попыток на задачу очереди; сбой — снова `queued`, после последней — `failed` и «❗ к тебе» | `agents/inbox/queue.py run_one` |

### `jira_comments`

| Ключ | По умолчанию | Что делает | Кто читает |
|---|---|---|---|
| `jira_comments.max_age_days` | `30` | Комментарии людей старше этого не разбираются; неотвеченный (после моего / ассистента ответа) не пропадает месяц | `agents/inbox/jira.py pending` |
| `jira_comments.max_tickets_per_run` | `3` | Тикетов с новыми комментариями за прогон | `agents/inbox/jira.py` |
| `jira_comments.max_works` | `3` | Задач `work` (правка в MR задачи или анализ на чтение) за тикет за прогон — в очередь `work` (`jira.work`, по заданию на MR / на чтение); остальные — следующим прогоном | `agents/inbox/jira.py` |

### `loop`

| Ключ | Деф. | Смысл | Читает |
|---|---|---|---|
| `loop.max_concurrency` | `4` | Сколько фоновых джоб демона идёт одновременно (каждая — свой поток `job:<имя>`); джобы из `priority_jobs` в лимит не входят; идущая джоба повторно не стартует | `runtime/loop.py Scheduler.launch` |
| `loop.model_slots` | `1` | Сколько ходов модели (opencode/Claude Code) идёт одновременно на весь процесс — семафор вокруг хода (в settings.yaml — 2: у сервера qwen 2 слота) | `core/slots.py`, `bootstrap.py` |
| `loop.model_slots_background` | все | Из них — фоновым джобам (в settings.yaml — 1); остальные слоты только приоритетным (чат не ждёт тяжёлых ходов) | `bootstrap.py`, `core/slots.py` |
| `loop.priority_jobs` | `[chat, gitlab-chat]` | Джобы с приоритетом на слот модели: ждущий фоновый ход уступает ждущему ходу чата (идущий ход не прерывается) | `runtime/loop.py`, `core/slots.py` |

### `digest`

| Ключ | Деф. | Смысл | Читает |
|---|---|---|---|
| `digest.sessions` | `true` | Статус задачи с MR — ход в форке её сессии; `false` — только батч-проза | `agents/reports/digest.py` |
| `digest.turn_timeout` | `600` | Секунд на ход сессии (восстановление контекста / статус) | `agents/reports/digest.py` |
| `digest.max_cold_starts` | нет лимита | Сколько холодных стартов сессий за прогон; остальные — батч | `agents/reports/digest.py narrate` |
| `digest.notify_channel` | `notify.channel` | Куда слать дайджест (`self` — ЛС себе) | `agents/reports/digest.py render` |

### `chat` — Mattermost-ассистент (`@qwen`)

| Ключ | Деф. | Смысл | Читает |
|---|---|---|---|
| `chat.trigger` | `@qwen` | Триггер в моих сообщениях (и в тредах GitLab для `gitlab_chat`) | `agents/inbox/mm.py`, `agents/inbox/gitlab_chat.py` |
| `chat.root` | `~` | Рабочая папка сессии (cwd bash/read/write); пусто — дом | `agents/inbox/mm.py` |
| `chat.max_per_run` | `5` | Сообщений за тик | `agents/inbox/mm.py` |
| `chat.poll_limit` | `20` | Сколько последних упоминаний смотреть | `agents/inbox/mm.py` |
| `chat.channel_max_age_h` | `24` | Каналы без активности старше — не опрашиваются | `agents/inbox/mm.py` |
| `chat.max_reply_chars` | `8000` | Обрезка ответа | `agents/inbox/mm.py` |
| `chat.route` | `true` | `@qwen` без явной ссылки на MR/тикет и без привязки треда — ход выбора сессии по каталогу (по смыслу); `false` — сессия треда | `agents/inbox/sessions.py` |
| `chat.mentions` | `all` | Упоминания меня другими в MM: `off` — не смотреть; `answer` — только ответы (правки и работа → «к тебе»); `all` — ещё правка в моём MR / работа на чтение | `agents/inbox/mention.py` |
| `chat.dms` | `on` | Личные сообщения 1:1 от людей — как упоминания (серия после моего последнего ответа — один запрос; ответ — сообщением в личку); `off` — не смотреть | `agents/inbox/mention.py`, `services/integrations/mattermost.py` |
| `chat.mentions_max_age_h` | `6` | Упоминания старше — не берём | `agents/inbox/mention.py` |
| `chat.mentions_per_run` | `2` | Упоминаний за тик (после моих @qwen) | `agents/inbox/mention.py` |
| `chat.follow` | `on` | Слежение за тредами MM по моей работе (`inbox/follow.py`); `off` — выключить | `agents/inbox/follow.py` |
| `chat.follow_per_run` | `10` | Тредов на проверку за тик (давно не проверенные первыми) | `agents/inbox/follow.py` |
| `chat.follow_discover_min` | `10` | Как часто искать новые треды со ссылкой на мой MR/тикет | `agents/inbox/follow.py` |
| `chat.follow_big_thread` | `40` | Тред длиннее — канал команды: берём только сообщения со ссылкой на работу / моим именем | `agents/inbox/follow.py` |
| `prereqs.nudge_days` | `2` | Открытый пункт висит дольше — напоминание (ждём других — один раз, мой ход — и дальше раз в неделю) и шаг «напомнить» в «до закрытия» | `agents/care/tickets/open_items/` |
| `open_items.expire_days` | `14` | Пункт «к тебе» без правила проверки закрывается как истёкший | `agents/care/tickets/open_items/` |
| `scenarios.pin_rollback` | `report` | Откат пина сабмодуля: `report` — «❗ к тебе» с командой; `fix` — сам вернуть как в target (коммит + push в мой MR) | `agents/care/mr/scenarios.py` |
| `scenarios.common_min` | `2` | «Падает у всех»: та же джоба красная минимум в стольких других MR проекта (других авторов) | `agents/care/mr/scenarios.py` |
| `close_plan.model_per_day` | `12` | Ходов модели за сутки на шаги задач без MR и плана — утренний прогон и пересчёт по событиям вместе (кеш до правки тикета) | `agents/care/tickets/close_plan.py` |

### `runbooks`, `usecase_runbooks`

Мапа «проект или короткое имя → путь к файлу» (относительно пакета). `runbooks` — рунбук репы
(скилл `config/skills/runbook-<репа>/SKILL.md`), `usecase_runbooks` — контекст и грабли юзкейса
(`config/runbooks/usecases/*.md`), подмешиваются в первый ход сессии. Читает `bootstrap.py` (сервис
`Runbooks`) и `agents/task/` (список рунбуков в промпте задачи). Деф. — `{}`.

### `engine`, `claude`, `coder` — движок ходов

| Ключ | Деф. | Смысл | Читает |
|---|---|---|---|
| `engine` | `opencode` | Движок ходов модели: `opencode` или `claude` (Claude Code по подписке) — один на весь демон | `bootstrap.py _engine` |
| `claude.model` | пусто → модель CLI по умолчанию | Модель Claude Code | `bootstrap.py` |
| `qwen.model` | `halogen-qwen3.8-flash-next` | Имя модели; из него — деф. `coder.opencode_model` | `bootstrap.py` |
| `coder.opencode_model` | `local-server/<qwen.model>` | Модель opencode (`provider/model`) | `bootstrap.py` |
| `coder.timeout` | `3000` | Секунд на ход opencode и Claude Code | `bootstrap.py` |

Адрес модели — в `~/.config/opencode/opencode.json` (provider `local-server`), не здесь.

### `workspace`, `checkouts`, `checkout_links`, `builds`

| Ключ | Деф. | Смысл | Читает |
|---|---|---|---|
| `workspace` | `~/atom` | Общий каталог реп: cwd сессий задач; клоны демона — `<workspace>/.orc/<имя>` | `services/vcs/repo.py _ws`, `agents/taskctx.py` |
| `checkouts.<проект>` | `<workspace>/<имя>` | Нестандартный путь ручного чекаута (от него строится клон демона) | `services/vcs/repo.py checkout_path`, `agents/task/` |
| `checkout_links.<проект>` | `[]` | Маски путей вне git (игнорируемые), которые симлинкуются из ручного чекаута в клон демона (`depend/*` у adcu) | `services/vcs/repo.py _link_ignored` |
| `builds.<проект>` | — | Команда build-gate, если нет `config/verify/<group__proj>.sh` (скрипт приоритетнее) | `services/vcs/repo.py build_ok` |

### `repo_style` — формат коммита и ветки по правилам репы

`repo_style.<репа>: {commit, branch}` — шаблоны для задач (`agents/task/land.py`): `commit` — заголовок коммита и MR
(`{key}`, `{title}`), `branch` — ветка задачи (`{key}`, `{topic}` — заголовок первого шага, латиницей; кириллица → `change`).
Репы нет в списке — `{key}: {title}` и `orc/{key}`. appware: `[{key}]: {title}`, `{key}/{topic}` (его docs/code-style.md).

### `fix_pipeline`

| Ключ | Деф. | Смысл | Читает |
|---|---|---|---|
| `fix_pipeline.play_manual.<проект или glob>` | `{}` | Имена ручных джоб, которые демон нажимает сам (раз на head, когда кнопка активна); glob — `fnmatch` | `agents/care/mr/pipeline/` |
| `fix_pipeline.packages.<пакет>` | `{}` | Пакет conan → проект GitLab (для пина на сборку MR и стабильный тег) | `agents/care/mr/bump_deps.py` |

### `notify`

| Ключ | Деф. | Смысл | Читает |
|---|---|---|---|
| `notify.channel` | — | Канал «что сделал» (id; `self` — ЛС себе; пусто — не слать) | `runtime/runner.py _notify`, `agents/infra/netcheck.py`, `services/identity.py notify_channel` (сторож) |
| `notify.skip_jobs` | `[]` | Джобы без уведомления (чаты, дайджест) | `runtime/runner.py _notify` |
| `notify.threads` | `true` | Отчёты по уровням: рутина — в лог, работа — тредом на тикет/MR, ❗/✅ — в канал со ссылкой на тред; `false` — всё строками в канал | `runtime/runner.py`, `runtime/notify.py` |

### `opencode` — сервер и усилие модели

| Ключ | Деф. | Смысл | Читает |
|---|---|---|---|
| `opencode.server` | `true` | Ходы через постоянный `opencode serve` демона (свой каталог данных `~/.local/share/orc`), а не сервер на каждый ход | `bootstrap.py`, `services/engines/opencode_server.py` |
| `opencode.server_port` | `49480` | Порт этого сервера (127.0.0.1; пароль — `~/.config/orc/opencode-server.password`) | `bootstrap.py` |
| `opencode.effort.<агент или вид хода>` | `default: xhigh` | reasoning_effort по агенту/виду хода (`triage: medium` — A/B 26.11, `docs/eval/effort_ab.md`; `orc-reader`/`orc-chat: medium` — агенты без правки кода, 28.11); варианты — в `opencode.json` | `bootstrap.py`, `services/engines/opencode.py` |

### `event_jobs` — джобы по событиям

| Ключ | Деф. | Смысл | Читает |
|---|---|---|---|
| `event_jobs.<джоба>` | — | Раз во сколько минут полный обход джобы; между обходами — только MR/тикеты, по которым было событие watch (`wake.gate`) | `agents/care/events/wake.py` |

### `editor` — редактор перед публикацией

| Ключ | Деф. | Смысл | Читает |
|---|---|---|---|
| `editor.enabled` | `true` | Всё, что бот пишет в GitLab/Jira, проходит ход «перепиши для человека» (ссылки, код, path:line, !N, sha, числа — дословно, иначе публикуется исходник) | `agents/editor.py` |
| `editor.where` | `[gitlab, jira]` | Куда применять | `agents/editor.py` |
| `editor.min_chars` / `editor.max_chars` | `160` / `6000` | Короче или длиннее — не трогать | `agents/editor.py` |
| `editor.timeout_s` | `300` | Потолок хода редактора; сбой/таймаут — публикуется исходный текст | `agents/editor.py` |

### `jira_close` — закрытие задач

| Ключ | Деф. | Смысл | Читает |
|---|---|---|---|
| `jira_close.status` | `Готово` | Статус или переход для закрытия (из In Review — Done without release → Готово) | `agents/care/tickets/close.py` |
| `jira_close.auto` | `true` | Задачи демона закрывать без вопроса | `agents/care/tickets/close.py` |
| `jira_close.hint` | `true` | К вопросу «закрыть?» — подсказка модели, не видно ли по описанию работы без MR | `agents/care/tickets/close.py` |
| `jira_close.review_status` | `In Review` | «@qwen в ревью ADAS-N» — задача на анализ с полными выводами | `agents/care/tickets/analysis_review.py` |
| `jira_close.tickets_cache_s` | `300` | Кэш «мои тикеты», общий для jira-comments, ревью, закрытия, дайджеста | `agents/care/tickets/ticket_mrs.py` |
| `jira_close.mrs_cache_s` | `600` | Кэш «тикет → MR» (поиск MR у GitLab с лимитом, иначе 429) | `agents/care/tickets/ticket_mrs.py` |

### `task_review`, `lessons` — ревью задачи и уроки

| Ключ | Деф. | Смысл | Читает |
|---|---|---|---|
| `task_review.enabled` | `true` | Ревью задачи на наборе её MR (пробелы против тикета) перед закрытием | `agents/care/tickets/task_review.py` |
| `task_review.max_per_run` | `2` | Тикетов за прогон | `agents/care/tickets/task_review.py` |
| `task_review.max_diff_chars` | `150000` | Потолок диффа MR в ход ревью | `agents/care/tickets/task_review.py` |
| `task_review.max_autofix` | `1` | Автоправок по пробелам ревью на тикет; дальше — только «❗ к тебе» | `agents/care/tickets/task_review.py` |
| `lessons.auto_accept_h` | `24` | Окно на вето («отклони уроки ADAS-N»); дальше уроки идут в SKILL.md коммитом сами | `agents/care/tickets/lessons.py`, `agents/reports/digest.py` |

## Ключи, которых нет в `settings.yaml`, но код их читает

| Ключ | Деф. | Смысл | Читает |
|---|---|---|---|
| `gitlab_chat.max_per_run` | `2` | Команд `@qwen` в GitLab за тик | `agents/inbox/gitlab_chat.py` |
| `gitlab_chat.poll_limit` | `10` | Сколько тредов смотреть | `agents/inbox/gitlab_chat.py` |
| `gitlab_chat.max_reply_chars` | `8000` | Обрезка ответа | `agents/inbox/gitlab_chat.py` |
| `task.tickets` | `""` | Явные тикеты через запятую (ставит `cli run task --ticket`) | `agents/task/ select` |
| `task.max_nudges` | `1` | Реплик «доделай» той же сессией при незакрытых шагах | `agents/task/` |
| `task.prefetch_bags` | `true` | Индексировать бэги из описания задачи заранее | `agents/task/ _prefetch_bags` |
| `session.fresh` | `false` | Не резюмить сессии задач (как `cli run --fresh` / `ORC_SESSION_FRESH=1`) | `agents/taskctx.py` |
| `fix_pipeline.rebase` | `needed` | `always` — ребейз при любом отставании; иначе только при конфликте, красном CI или требовании GitLab | `agents/care/mr/pipeline/rebase.py rebase_needed` |
| `fix_pipeline.resolve_conflicts` | `true` | Конфликт в коде — merge target, разрешает модель; `false` — сразу к человеку | `agents/care/mr/pipeline/rebase.py rebase_branch` |
| `fix_pipeline.retry_after` | `14400` | Секунд до повтора проваленной попытки | `agents/care/mr/pipeline/` |
| `fix_pipeline.lock_check_job` | `*lock-check*` | Маска джобы проверки lock (упала → нажать lock-update) | `agents/care/mr/pipeline/` |
| `fix_pipeline.lock_update_job` | `*lock-update*` | Маска ручной джобы обновления lock | `agents/care/mr/pipeline/ci.py _lock_update` |
| `fix_pipeline.publish_jobs` | `[publish, cpp_publish]` | Джобы публикации пакета (источник для bump_deps) | `agents/care/mr/bump_deps.py fresh_packages` |
| `fix_pipeline.bump_by_ticket` | `true` | Связывать MR-источник и потребителя по тикету | `agents/care/mr/bump_deps.py` |

## Переменные окружения (не через settings)

| Переменная | Смысл |
|---|---|
| `ORC_SESSION_FRESH=1` | Холодный старт сессий задач |
| `ORC_NO_PROXYCHAINS=1` | Демон ходит в корп напрямую (NetBird), без SOCKS — `deploy/entrypoint.sh` |
| `ORC_WORKSPACE` | Workspace для MCP `git_read` (деф. `~/atom`) — `agents/mcp/gitlab.py` |
| `ORC_BAGS_ROOT`, `ORC_BAGS_MAX_FETCH_MB` | Кэш бэгов (деф. `~/atom/bags`) и лимит скачивания — `services/bags/read.py`, `agents/mcp/bags.py` |
| `ORC_ADCU_REPO` | Чекаут adcu_soc_sw для `bag_build` |
| `ORC_ADCU_VERIFY=ci` | verify adcu через CI вместо локальной сборки — `config/verify/adas__mw__adcu__adcu_soc_sw.sh` |
| `ORC_CONTAINER`, `ORC_WATCHDOG_SILENT_MIN`, `ORC_NOTIFY_CHANNEL` | Сторож на хосте — `deploy/watchdog.py` |
| `OPENCODE_BIN` | Бинарь opencode (деф. `~/.opencode/bin/opencode`) |

## `config/jobs.yaml` — расписание демона

```yaml
defaults:
  dry_run: true            # для джоб без своего dry_run
jobs:
  <имя джобы>:             # имя — в логе, ledger, notify.skip_jobs, локе
    pipeline: <пайплайн>   # имя из `cli list`; деф. = имя джобы
    trigger:               # одно из:
      interval: 30m        #   интервал: 30s / 5m / 2h / 1d
      daily: "09:00"       #   раз в день, локальное время контейнера (TZ=Europe/Moscow)
      after: <джоба>       #   после успешного завершения другой джобы в том же тике
      at: <epoch>          #   разово
    dry_run: false         # false — пишет наружу (под ctx.acting)
    params: {}             # вход первого шага пайплайна (обычно не нужен)
```

Без `trigger` или `trigger: manual` — только `cli run`. Голая строка `trigger: 5m` — интервал.
Разбор — `runtime/loop.py load_jobs`, триггеры — `runtime/triggers.py build_trigger`. Джобы демона идут
параллельно (`loop.max_concurrency`), ходы модели — через семафор (`loop.model_slots`); лок джобы (`var/locks/<джоба>.lock`, `runtime/lock.py`) берёт только планировщик —
ручной `cli run` его не берёт, но checkout→commit→push одной репы сериализует `services/vcs/repo.py repo_lock`
(в `gitlab_comments`, `fix_pipeline`, `task`, `mr_review`, `gitlab_chat`). `cli --dry daemon` форсит `dry_run` у всех джоб.

| `fix_pipeline.retry_jobs` | `{}` | Проект/glob → шаблоны имён упавших джоб, которые демон просто перезапускает (HIL на стенде). Порядок шаблонов — порядок перезапуска: поздние (гейты) ждут ранние. Шаг `retry_job` идёт до разбора CI кодером | `agents/care/mr/pipeline/jobs.py need_retry` |
| `fix_pipeline.max_job_retries` | `2` | Сколько раз перезапускать одну джобу на один head MR | `agents/care/mr/pipeline/jobs.py do_retry` |
| `fix_pipeline.submodules` | `[]` | Проекты сабмодулей, ссылки на которые bump_deps поднимает до головы ветки открытого MR сабмодуля (ссылка стоит на коммите этого MR, ветка ушла вперёд; коммит уже в target сабмодуля или кандидатов несколько — не трогаем). Конфликт ссылки при слиянии снимается для всех сабмодулей: потомок побеждает, разошлись — человеку (`services/vcs/git.py _resolve_gitlink`) | `agents/care/mr/bump_deps.py _submodules` |
