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

## Схема потока и вызовы LLM

Движок один (`ctx.services.engine`: opencode, `engine` в settings), агенты — по ролям: 🟦 **`orc-reader`**
(READER, только читает: триаж тредов, план задачи, ответ в чат, ревью, разбор Jira) и 🟥 **`orc-dev`** (DEV,
кодер в чекауте MR: правка, починка красной сборки, конфликт слияния — основной расход). Остальное — обычный
Python: события и дедуп, ребейз через API GitLab, пины, lock для локальной сборки, clang-format/pre-commit,
сборка `config/verify`, push с lease, кнопки CI (`conan-lock-update`, `code-style-apply`), ответы.

```mermaid
flowchart TD
    EV["events (1м) + watch (10м): поллинг GitLab / Jira / MM → wake.‹джоба›: список MR"] --> GC & FP & JC

    subgraph GC_["gitlab-comments (5м + по событиям)"]
        GC["треды, ждущие меня: fc_seen-дедуп, команда владельца, head сдвинулся"]
        GC --> GC1(["reader · триаж: fix / answer / human / elsewhere / split / hold / ignore"])
        GC1 --> GC2["dep_pin: пины пакетов задачи на сборку head (нет сборки → Later)<br/>git rm --cached для файлов из .gitignore"]
        GC2 --> GC3(["dev · fix_turn: правки по fix-тредам (≤5 за ход)"])
        GC3 --> GC4["land_check: lock локально → pre-commit / clang-format → сборка verify"]
        GC4 -.красная.-> GC4r(["dev · repair: лог сборки → правка"])
        GC4 --> GC5["push (lease, догон CI-lock) → ответы в треды, описание MR<br/>elsewhere → очередь work · human → мне"]
        GC3 -.split.-> GC6(["dev · split_fix"])
    end

    subgraph FP_["fix-pipeline (5м + по событиям)"]
        FP["assess: отстал / конфликт / красный CI / устаревшие пины"]
        FP --> FP1["ребейз API GitLab; конфликт → merge target + сборка (lock локально)"]
        FP1 -.конфликт в коде / красная.-> FP1c(["dev · merge / merge-fix"])
        FP --> FP2["bump_deps: новая сборка пакета задачи → пин, push"]
        FP --> FP3["красный CI: lock-check → conan-lock-update<br/>линт → code-style-apply или clang-format · инфра → retry"]
        FP3 -.код.-> FP3c(["dev · _code_fix в сессии задачи"])
    end

    subgraph CH_["chat (1м, @qwen в MM) · gitlab-chat (5м, @qwen в GitLab)"]
        CH["упоминание + тред + контекст: тикет, MR, карточка работы"]
        CH --> CH1(["reader · ответ + блок действий"])
        CH1 --> CH2["действия: task / ride_merge / pin / ride_update / wait …<br/>→ очередь work, статус-заметка в треде"]
    end

    subgraph WK_["work (1м): очередь заданий"]
        T0["task.run / task.resume"] --> T1(["reader · plan: тикет → шаги по репам"])
        T1 --> T2["на репу: ветка orc/ADAS-N, dep_pin"]
        T2 --> T3(["dev · implement → коммиты"])
        T3 --> T4["land_check (+ dev repair) → push, MR (зависимые → Draft) → итог в Jira / тред"]
        A0["act.work (elsewhere из треда)"] --> A1(["dev · правка в соседнем MR"])
        A1 --> A2["land_check → push → ответ в исходный тред"]
        R0["ride.merge (накат)"] --> R1["squash MR в ветку наката, lock ветки"]
        R1 -.конфликт.-> R1c(["dev · ride-conflict"])
        R1 --> R2["«чужое не тронуто» → сборка + тесты → MR в накат, ответ в тред бота"]
    end

    GC5 --> A0
    CH2 --> T0 & R0

    JC["jira-comments (5м)"] --> JC1(["reader · разбор комментария"]) --> JC2["ответ в Jira / задача в work"]
    MR["mr-review (10м)"] --> MR1(["reader · ревью: замечания, закрытие тредов"])
    OI["open-items (30м) · land (1м)"] --> OI1["правила закрытия, шаги демона → work, посадка отложенного шага"]

    classDef llm fill:#dbeafe,stroke:#2563eb,color:#1e3a8a;
    classDef coder fill:#fee2e2,stroke:#dc2626,color:#7f1d1d;
    class GC1,CH1,T1,JC1,MR1 llm;
    class GC3,GC4r,GC6,FP1c,FP3c,T3,A1,R1c coder;
```

Итого на прогон: `gitlab-comments` — 1 триаж на MR (кэш, пока нет новых реплик) + 1 ход кодера на правки
(+1–2 на починку сборки); `fix-pipeline` — 0 на ребейз / пины / lock / линт, 1 ход кодера на конфликт в коде
или красный CI по коду; `chat` — 1 ход reader на упоминание, работа — в очередь; `task` — 1 план + по ходу
кодера на репу (продолжение — без нового плана); `act.work` — 1 ход кодера на MR (ждёт сборку
пакета-источника); `ride.merge` — 0, при конфликте с правками дня 1 ход кодера; `mr-review`,
`jira-comments` — по 1 ходу reader.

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
python3 -m orchestrator.services.health                     # конфиг, сервисы, модель, свежесть демона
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
