# orchestrator

Личный демон-ассистент разработчика ADAS. Работает под аккаунтом владельца в GitLab, Jira и Mattermost,
думает локальной моделью qwen через [opencode](https://opencode.ai) и делает рутину вокруг задач и MR.
Всё, что уходит людям, подписано как ответ ИИ-ассистента; что и когда демон пишет — [`docs/safety.md`](docs/safety.md).

## Что делает

Расписание — `config/jobs.yaml`.

- **Отвечает людям:** `@qwen`, упоминания и личка в Mattermost (`chat`); ревью-треды и `@qwen` в моих MR
  (`gitlab-comments`, `gitlab-chat`); комментарии в моих тикетах (`jira-comments`). Ответ, правка в MR со
  сборкой и push, работа в фоне (очередь `work`) или «❗ к тебе».
- **Ведёт MR и задачи:** `fix-pipeline` доводит мои MR до мержабл (ребейз, пины, ручные джобы, ретраи,
  clang-format, правка по трейсу); `mr-review` ревьюит MR, где я ревьюер; `task` — тикет → план → правка → MR.
- **Следит:** `watch` + `events` — новые head, CI, мержи, статусы тикетов → реакции; `open-items`,
  `close-plan` — что висит и что осталось до закрытия.
- **Отчитывается:** `digest` в 09:00, итог каждого прогона — в канал `~orchestrator`.

**Задача = сессия.** У каждого тикета (или MR без тикета, или треда чата) своя сессия opencode; id хранится в
ledger (`opencode.session.<ключ>`), так модель помнит, что и почему меняла. Сессии влитых MR и закрытых
задач уходят в архив (`session-archive`).

## Как запущено

Docker-контейнер `orchestrator` на gmktec (`deploy/`), запуск — `python3 -m orchestrator.cli daemon` из `~/atom`.

- **Перезапуск — только `deploy/restart.sh`**: дожидается текущей джобы. Голый `docker restart` убивает её.
- Контейнер не пересоздаём без нужды: после пересоздания зависимости ставит `deploy/ensure_deps.sh`.
- Сборка и пересоздание — только `deploy/compose.sh build` / `deploy/compose.sh up -d`: голый `docker compose`
  собирает пользователя с uid 1000 вместо моего (UID в bash не экспортируется) — демон не читает токены и `~/.ssh`.
- Сторож на хосте — `deploy/watchdog.py` (systemd timer): поднимает контейнер, пишет в канал, если демон молчит.

**NetBird** (корп-сеть, меш `vpn.e-kama.com`): отвалился — сторож сам запускает `netbird up` и присылает
SSO-ссылку в канал; открыть, войти. Вручную:

```bash
netbird status                                  # NeedsLogin → переподнять
sudo netbird up -m https://vpn.e-kama.com:443   # открыть ссылку SSO, ждать «Connected»
```

## Команды

```bash
cd ~/atom
python3 -m unittest discover -s orchestrator/tests -t .        # тесты, офлайн
python3 -m orchestrator.cli list                               # пайплайны и агенты
python3 -m orchestrator.cli --dry run mr_review                # dry: наружу ничего
python3 -m orchestrator.cli run task --ticket ADAS-NNNNN       # live (по умолчанию пишет!)
python3 -m orchestrator.cli health                             # конфиг, сервисы, модель, свежесть демона
python3 -m orchestrator.cli runs | audit --run ID | trace ID   # прогоны, журнал эффектов, транскрипт
docker logs -f orchestrator                                    # лог (или var/orchestrator.log)
```

## Где что

| Путь | Что |
|---|---|
| `config/settings.yaml`, `settings.local.yaml` | настройки (справочник — [`docs/settings.md`](docs/settings.md)) |
| `config/jobs.yaml` | расписание |
| `config/prompts/`, `runbooks/`, `skills/` | тексты для модели (правка без перезапуска) |
| `config/verify/`, `config/lock/` | сборка перед push, перегенерация conan lock по репам |
| `agents/` | юзкейсы: `inbox/` (входящие), `care/` (MR, тикеты, события), `task/`, `reports/`, `infra/`; `work.py` — правка, коммит, push |
| `core/`, `runtime/`, `services/` | реестр, ledger, планировщик; адаптеры GitLab/Jira/MM, opencode, MCP (`orcgitlab`, `orcbags`) |
| `var/` | состояние: `ledger.sqlite3`, лог, `traces/` |
| `deploy/` | Dockerfile, compose, entrypoint, restart, сторож |
