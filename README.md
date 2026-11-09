# orchestrator

Оркестратор ИИ-агентов для разработки ADAS: читает реальные GitLab / Jira / Mattermost,
гоняет локальную модель (qwen на gmktec) и выполняет рутину вокруг MR — ревью, ответы на
ревью-комменты с правкой и сборкой, доводку пайплайнов, чат-ассистента, дайджесты.

## Запуск

```bash
cd /home/anatoly/atom                                          # каталог с пакетом orchestrator
python3 -m unittest discover -s orchestrator/tests -t .   # 47 тестов, <0.1с, без сети

python3 -m orchestrator.cli list                          # реестр: пайплайны + агенты
python3 -m orchestrator.cli run mr_review                 # live (деф.): боевые бэкенды, пишет
python3 -m orchestrator.cli run fix_comments --mr <URL>   # боевой таргет одного MR
python3 -m orchestrator.cli daemon                        # демон-планировщик (прод)
python3 -m orchestrator.cli --dry daemon                  # демон, но все джобы форсированы в dry
python3 -m orchestrator.cli runs | audit                 # история прогонов / журнал эффектов
```

Путь по умолчанию — **live**: боевые бэкенды (qwen/aider/GitLab/Jira/MM) и запись наружу.
Флаг `--dry` (до подкоманды) — сухой прогон: вычисляем намерение, наружу ничего; для `daemon`
форсит dry по всем джобам.

## Движок исполнения: opencode

Весь ИИ-слой — [opencode](https://opencode.ai) (headless `opencode run`) на локальном qwen
(`~/.config/opencode/opencode.json`: provider `local-server` → `localhost:8080`); агенты `orc-reader`/`orc-dev`/`orc-coder` с правами — копия в `deploy/opencode-agents.json`, раздел `agent` переносится в `opencode.json` как есть). Свой tool-loop,
парсер tool-call, parts-сессии и кодер (aider) УДАЛЕНЫ — их даёт opencode. Адаптер — сервис
`ctx.services.opencode` (`services/opencode.py`):

```python
final, sid = ctx.services.opencode.run(prompt, cwd=worktree, resume=ses, stream_path=…)  # агентный: read/grep/edit/bash + MCP
text      = ctx.services.opencode.ask(prompt)                                             # чистый трансформ (triage/decide)
md        = ctx.services.opencode.dump_session(sid, cwd, dest)                            # транскрипт сессии → md
```

Наши GitLab/Jira-примитивы отданы opencode как **MCP-сервер** (`services/mcp_gitlab.py`,
зарегистрирован `opencode mcp add orcgitlab`): `ci_health`, `ci_trace`, `mr_diff`,
`gitlab_file`/`gitlab_grep` (код зависимости в ПРАВИЛЬНОЙ версии по ref — кросс-репо),
`mrs_for_ticket`, `jira_search`, `create_mr`. Код репы opencode читает/грепает сам по чекауту
и соседним репам в `~/atom` + conan-кэшу `~/.conan2`.

Разделение диагноз→кодер: сначала read-only прогон локализует причину (`file:/cause:/fix:` по
трейсу + MR-диффу + зависимости в запиненной версии), затем кодер в ТОЙ ЖЕ сессии применяет фикс
(сам находит include/типы), затем **fail-closed verify** (сборка/тест) — без зелёного не пушим.

## Сессии и подключение к агенту вручную

Сессия = тикет: id реальной opencode-сессии (`ses_…`) хранится в ledger
(`opencode.session.<ticket>`), переиспользуется между прогонами. Транскрипт любого прогона —
`var/traces/oc-session-*.md` или:

```bash
opencode session export <ses_id>           # JSON транскрипта
python3 -m orchestrator.cli audit --run <id>   # что делал прогон (ses_id в журнале)
```

Так как сессии настоящие, можно **вмешаться руками**: подключиться к той же сессии агента,
посмотреть/перехватить управление, донаправить —

```bash
opencode -s <ses_id> --continue            # <ses_id> из ledger/traces/audit
```

## Промпты и рунбуки

Все тексты для модели — в `config/prompts/`, **один файл на юзкейс** (7 файлов): `session.md`,
`fix_comments.md`, `review.md`, `chat.md`, `task.md`, `fix_pipeline.md`, `digest.md`. Ход и его блоки —
секции, открываются строкой `<!-- prompt: имя -->`. Код только подставляет данные:
`prompts.render("fix_comments.triage", mr=..., threads=...)` (файл `fix_comments.md`, секция `triage`).
В секции `{имя}` — данные (необязательный блок — готовый текст или пусто), `{p[файл.секция]}` — вставка
другой секции (`session.tools_resume`, `chat.sys`); литеральные `{ }` удвоены. Файлы читаются на
каждом вызове — правка промпта работает без перезапуска демона. Тест не даёт оставить секцию, на
которую никто не ссылается, или ссылку на несуществующую. Карта кода проекта —
`config/runbooks/<repo>.md`, блоком `{runbook}` в триаж, ревью и кодеру.

Скиллы opencode — `config/skills/<имя>/SKILL.md` (ticket-fix, bag-analysis, cpp-pro, clean-arch,
doxygen, spec-writer); opencode берёт их из `~/.config/opencode/skills` — это симлинк на каталог репо:
`ln -sfn ../../atom/orchestrator/config/skills ~/.config/opencode/skills` (относительный — работает и
в контейнере). Агентам `orc-reader`/`orc-dev` разрешены только наши скиллы (`permission.skill`).

## Движки ходов: opencode (qwen) и Claude Code

Тонкий роутер `agents/taskctx.engine(ctx, usecase)`: движок юзкейса — `settings.yaml engines.<юзкейс>`
(по умолчанию `opencode` — qwen локально). `claude` — Claude Code (`claude -p`) по подписке, под которой
залогинен `claude` в контейнере; модель — `claude.model`. Юзкейс целиком на одном движке: ходы задачи
остаются одной сессией (`claude.session.<тикет>` отдельно от `opencode.session.<тикет>`). У Claude Code —
те же MCP (`orcgitlab`, `orcbags`, через `--mcp-config`), роли через `--allowedTools`, скиллы — из
`~/atom/.claude/skills` (симлинк на `config/skills`). Разово, без правки конфига:
`ORC_ENGINES__TASK=claude python3 -m orchestrator.cli --dry-live run task --ticket ADAS-NNNNN`.

## Бэги проездов (MCP orcbags)

Агенты читают реальные проезды инструментами `orcbags` (`services/mcp_bags.py`): `bag_find`, `bag_topics`
(без скачивания, из индекса архива), `bag_fetch` (только нужные топики и окно), `bag_read`, `bag_grep`
(кадры по условию: `abs(d('поле'))>0.3`), `bag_stats`. Бэг (3–7 ГБ tar в S3 через bag-navigator)
целиком не качается: индекс tar обходится Range-запросами один раз (`~/atom/bags/.index/`), дальше —
отдельные члены архива: `params.json`, `meta/` и сегменты топиков, пересекающие окно (по именам
сегментов). Кэш — `~/atom/bags/<BAG>/` в формате бэга (открывает `player_api_py.BinaryBag`); окно
инцидента — единицы МБ, ~30 с. Типы сообщений бэг несёт сам (`params.json`: тип топика и
дескрипторы proto его версии adas-spec). Время — UTC «ЧЧ:ММ:СС.ммм», «+сек» от первого сообщения или
epoch. Скилл `bag-analysis` — порядок разбора. Регистрация в opencode — как `orcgitlab`:
`mcp.servers.orcbags = {type: local, command: [python3, {env:HOME}/atom/orchestrator/services/mcp_bags.py]}`.

## Пайплайны (джобы)

| Пайплайн | Что делает | Боевой триггер |
|---|---|---|
| `fix_comments` | нерешённые ревью-комменты на МОИХ MR → решение в ЕДИНОМ контексте задачи (covered/fix/discuss) → covered отвечает ссылкой, fix правит opencode-агентом и пушит **только после зелёного verify** | 30м |
| `mr_review` | MR, где я ревьюер → opencode-анализ (read-only) → подтверждённые findings инлайн (дедуп по head-sha) | 1ч |
| `fix_pipeline` | мои MR → rebase / retry-флейка / lint-fix / код-фикс до мёржабл | 20м |
| `chat` | мои `@qwen` в любом канале Mattermost → ответ тредом (дедуп по post_id) | 1м |
| `task` | тикет → план (opencode.ask) → правка opencode-агентом → MR (один MR на репо) | — |
| `digest` | статус-дайджест → Mattermost | 09:00 |

Все джобы — под `ctx.acting`-гейтом (dry/live один код) и дедупом через SQLite-леджер:
эффект помечается ПОСЛЕ факта, повторный прогон не делает то же дважды.

## Прод-деплой (docker на gmktec)

Демон работает в контейнере `orchestrator` (образ `docker-dev_container` — ubuntu+conan+
cmake+ninja+clang), docker держит его `restart: always`.

```bash
cd ~/atom/orchestrator/deploy && docker compose up -d     # поднять демон
docker compose logs -f                                       # или: tail -f ~/atom/orchestrator/var/orchestrator.log
```

Пересборка образа — `docker build`, не `docker compose build` (compose собирает через bake, а
`network: host` в bake требует `--allow` — сборка молча не происходит):

```bash
cd ~/atom/orchestrator/deploy && docker build --network=host -t docker-dev_container \
  --build-arg USERNAME=$USER --build-arg USER_UID=$(id -u) --build-arg USER_GID=$(id -g) .
docker compose up -d --no-build                              # пересоздать контейнер на новом образе
```

Оболочка в контейнере — zsh + oh-my-zsh + powerlevel10k (`docker exec -it orchestrator zsh`);
конфиг темы — `~/.p10k.zsh` на хосте (`p10k configure` переживает пересоздание контейнера).

Compose (`deploy/docker-compose.yml`) минимально отличается от dev-контейнера: `HOME=/workspace`
(тогда PAT из `~/.services_data_cache/tokens.json`, conan из `~/.conan2`, secrets — всё из
смонтированной домашней), `command: … daemon`, host-сеть (qwen на localhost:8080,
резолв gitlab.int/nexus). conan-home с remote `atom` лежит в `~/.conan2` на хосте.
Verify-гейт (сборка+тесты перед пушем правки бота) — `config/verify/<group__proj>.sh`, запуск в рабочем
дереве MR: conan-репы (local_map_builder, navigation, appware) — `_conan.sh` (`conan build … -o
build_testing=True` + `ctest -LE flaky`), adcu_soc_sw — как джоба `.unit_tests` CI (`apmhelper.sh -b all`,
`-b tests`, `ctest` в `out/tests`). Образ несёт `time` и CMake ≥ 3.25 для сборки adcu.
Расписание — `config/jobs.yaml`; `deploy/orchestrator.service` — systemd-вариант (не используется, docker сам рестартит).

## NetBird (корп-доступ gmktec) — переподключить руками

gmktec сам в корп-меше NetBird (`vpn.e-kama.com`): интерфейс `wt0` даёт прямой маршрут+DNS
до `gitlab.int.e-kama.com` / `jira.e-kama.com`, без туннеля с ноута. Автозапуск включён, после
ребута поднимается сам. Если отвалилось (демон на gmktec стал отвечать таймаутами на GitLab/Jira):

```bash
ssh gmktec
netbird status                                    # Daemon status: NeedsLogin → надо переподнять
sudo netbird up -m https://vpn.e-kama.com:443     # обычно сразу "Connected" (по сохранённым кредам)
```

Если вместо «Connected» печатает ссылку SSO — открой её в браузере, войди (почта atom.team + 2ФА),
подтверди код; **команду не прерывай**, пока не станет «Connected». Код «Invalid code» → сбрось
и повтори: `netbird down && sudo netbird up -m https://vpn.e-kama.com:443` (даст свежий код).

Проверка (curl'ом, НЕ ping — ICMP закрыт; DNS применяется пару секунд после `up`):
```bash
netbird status | grep -E "Management|Peers"       # Connected, пиры в сети
curl -s -o /dev/null -w "%{http_code}\n" https://gitlab.int.e-kama.com/api/v4/version   # 401 = достижим
```

Демон корп дёргает прямо через `wt0` (`ORC_NO_PROXYCHAINS=1` в compose) — как только NetBird
«Connected», джобы заработают сами (контейнер в host-сети). Для «вечного» headless без SSO —
reusable setup-key из дашборда: `sudo netbird up -m https://vpn.e-kama.com:443 -k <KEY>`.

## Туннель к qwen (локальная разработка)

opencode ходит в qwen (`halogen-flash-server`, OpenAI-совместимый, `halogen-qwen3.8-flash-next`)
на gmktec. Порт 8080 наружу закрыт NAT (WAN форвардит только ssh:2222). Для локального запуска —
SSH-туннель (в самом контейнере на gmktec он не нужен: host-сеть):

```bash
ssh -N -o ExitOnForwardFailure=no -L 8080:localhost:8080 gmktec-wan
curl -s localhost:8080/v1/models                # проверка
```

`ExitOnForwardFailure=no` обязателен: в ssh-конфиге `gmktec-wan` висит reverse-форвард 1080,
его сбой иначе роняет туннель. Эндпоинт/модель — `config/settings.yaml` (`qwen.base_url`, `qwen.model`).

Движок (tool-loop, сессии, компактизация, кодер) — opencode, не своё. Архитектура редизайна: `docs/opencode_redesign_plan.md`.

## Авторизация (куки-SSO через дебаг-браузер)
```
pkill chrome; sleep 2
cp -r ~/.config/google-chrome ~/.chrome-debug   # один раз: профиль с логином/историей/куками
google-chrome --remote-debugging-port=9222 --user-data-dir="$HOME/.chrome-debug" https://gitlab.int.e-kama.com &
```
