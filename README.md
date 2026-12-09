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
    EV["events (1м) + watch (10м): поллинг GitLab / Jira / MM → wake.‹джоба›"] --> GC & FP & JC

    subgraph IN_["входы · один словарь решений: answer / fix / fixes / read / task / human / ignore"]
        GC["gitlab-comments (5м): треды, ждущие меня"] --> GC1(["reader · триаж тредов<br/>+ split / hold (только MR)"])
        CH["chat (1м) · gitlab-chat (5м): @qwen"] --> CH1(["reader · ответ + действия"])
        JC["jira-comments (5м)"] --> JC1(["reader · разбор комментария"])
    end

    subgraph Q_["очередь work (1м) · задание + условие «ждём» (Later: ждёт без счёта попыток)"]
        A0["act.work: fixes — правка в соседнем MR<br/>ждёт сборку head пакетов задачи"]
        T0["task.run / task.resume<br/>ждёт пререквизиты open-items"]
        R0["ride.merge: накат<br/>ждёт пост наката и, «когда готов», гейт формулы (≤72 ч)"]
    end

    GC1 -->|fix| GC3(["dev · fix_turn: правки по тредам"])
    GC1 -->|fixes| A0
    GC1 -.split.-> GC6(["dev · split_fix"])
    CH1 --> T0 & R0 & A0
    JC1 -->|fix / read| A0

    subgraph LAND_["единый путь правки · land.land"]
        L1["dep_pin.sync: пины задачи → сборка head (нет → Later)"] --> L2["land_check: local_lock → pre-commit / clang-format → сборка verify"]
        L2 -.красная.-> L2r(["dev · repair"]) --> L2
        L2 --> L3["commit → push (lease, догон CI-lock) → отчёт по адресу задания"]
    end

    GC3 --> L1
    A0 --> A1(["dev · правка"]) --> L1

    subgraph FP_["fix-pipeline (5м): детерминированно, модель — только на код"]
        FP["assess: отстал / конфликт / красный CI / пины"]
        FP --> FP1["ребейз API; конфликт → merge target → сборка (local_lock)"]
        FP1 -.конфликт в коде.-> FP1c(["dev · merge"])
        FP1 -.красная после слияния.-> FP1r(["dev · merge-fix → land_check"])
        FP --> FP2["bump_deps: пин @atom/mr-N → сборка head источника"]
        FP --> FP3["CI: lock-check → conan-lock-update · линт → code-style-apply · инфра → retry"]
        FP3 -.код.-> FP3c(["dev · fix CI"]) --> L1
    end

    T0 --> T1(["reader · plan: шаги по репам"]) --> T3(["dev · implement"])
    T3 --> T4["dep_pin.repin → land_check (+ repair) → push, новый MR · итог в Jira"]
    R0 --> R1["squash в ветку наката, lock ветки, «чужое не тронуто», сборка+тесты → MR в накат"]
    R1 -.конфликт.-> R1c(["dev · ride-conflict"])

    MR["mr-review (10м)"] --> MR1(["reader · ревью"])
    OI["open-items (30м) · land (1м)"] --> OI1["пререквизиты задач: проверка, закрытие → task.resume / посадка шага по патчу"]
    OI1 --> T0

    classDef llm fill:#dbeafe,stroke:#2563eb,color:#1e3a8a;
    classDef coder fill:#fee2e2,stroke:#dc2626,color:#7f1d1d;
    class GC1,CH1,JC1,T1,MR1 llm;
    class GC3,GC6,A1,L2r,FP1c,FP1r,FP3c,T3,R1c coder;
```

Итого на прогон: `gitlab-comments` — 1 триаж на MR (кэш, пока нет новых реплик) + 1 ход кодера на правки
(+1–2 на починку сборки); `fix-pipeline` — 0 на ребейз / пины / lock / линт, 1 ход кодера на конфликт в коде
или красный CI по коду (+1 repair); `chat` — 1 ход reader на упоминание, работа — в очередь; `task` — 1 план +
по ходу кодера на репу (продолжение — без нового плана); `act.work` — 1 ход кодера на MR; `ride.merge` — 0, при
конфликте 1 ход кодера; `mr-review`, `jira-comments` — по 1 ходу reader. Ожидание (сборка, пост наката, гейт)
моделью не тратится: задание откладывается и проверяется снова. Что было до упрощения и почему так —
[`docs/pipelines-proposal.md`](docs/pipelines-proposal.md).

## Джобы

Расписание — `config/jobs.yaml`, планировщик — `core/runtime/loop` (до 4 джоб параллельно, 2 слота модели: фоновым — 1,
`chat` и `gitlab-chat` — вне очереди). Джобы MR без события ходят только в свои ключи из `wake.*`; полный обход —
раз в `event_jobs` (мин).

```mermaid
flowchart LR
    subgraph SRC["внешнее"]
        GL[(GitLab)] ~~~ JR[(Jira)] ~~~ MM[(Mattermost)]
    end

    subgraph OBS["наблюдение"]
        W["watch · 10м<br/>снимок моих MR и тикетов → события"] --> E["events · 1м<br/>диспетчер: mr.head / CI / merged / bump"]
        NC["netcheck · 5м<br/>NetBird, GitLab/Jira достижимы"]
    end
    GL & JR --> W
    E -->|wake.‹джоба›| GCJ & FPJ & JCJ & MRJ
    E -->|mr.merged → task.resume| WQ

    subgraph INB["входящие от людей"]
        CHJ["chat · 1м ⚡<br/>@qwen в MM"]
        GCH["gitlab-chat · 5м ⚡<br/>@qwen в тредах GitLab"]
        GCJ["gitlab-comments · 5м (полный 120м)<br/>ревью-треды моих MR"]
        JCJ["jira-comments · 5м (полный 120м)<br/>комментарии в моих тикетах"]
        MMF["mm-follow · 5м<br/>треды MM по моей работе"]
    end
    MM --> CHJ & MMF
    GL --> GCH

    subgraph MRS["доводка MR"]
        FPJ["fix-pipeline · 5м (полный 60м)<br/>ребейз · пины · CI-кнопки · retry · код"]
        MRJ["mr-review · 10м (полный 180м)<br/>ревью, где я ревьюер"]
    end

    subgraph QUE["очереди заданий (ledger: work)"]
        WQ["work · 1м<br/>task.run/resume · act.work · ride.merge · read<br/>Later → отложено, ждёт условия"]
        LQ["land · 1м<br/>task.land: посадка шага по патчу,<br/>опрос пунктов «сборка» раз в 2м"]
    end
    CHJ & GCH & GCJ & JCJ & MMF -->|задания| WQ

    OIJ["open-items · 30м<br/>пререквизиты, «к тебе», напоминания"] -->|дождались| WQ
    OIJ -->|сборка вышла| LQ

    subgraph SVC["служебные"]
        SA["session-archive · 07:30<br/>сессии влитых MR → архив"]
        HK["housekeeping · 04:30<br/>трейсы, прогоны, ротация лога"]
    end

    subgraph OFF["выключены в jobs.yaml"]
        direction TB
        X1["ride-bot · aw-ride · ride-review"] ~~~ X2["task-review · precheck · jira-close"] ~~~ X3["digest · close-plan · interventions · lessons"] ~~~ X4["selfcheck · session-review(-week) · backlog(-daily) · node-health"]
    end

    classDef off fill:#f3f4f6,stroke:#9ca3af,color:#6b7280;
    classDef pri fill:#fef3c7,stroke:#d97706,color:#78350f;
    classDef q fill:#dcfce7,stroke:#16a34a,color:#14532d;
    class X1,X2,X3,X4 off;
    class CHJ,GCH pri;
    class WQ,LQ q;
```

⚡ — приоритетные (`loop.priority_jobs`): слот модели им не занимают фоновые ходы. Кто ходит в модель и как —
схема выше; накат по просьбе без поста — задание `ride.merge` в `work` (ждёт пост), не джоба `ride-bot`.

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
python3 -m orchestrator.core.services.health                     # конфиг, сервисы, модель, свежесть демона
docker logs -f orchestrator                                    # лог (или var/orchestrator.log)
```

## Где что

| Путь | Что |
|---|---|
| `config/settings.yaml`, `settings.local.yaml` | настройки (справочник — [`docs/settings.md`](docs/settings.md)) |
| `config/jobs.yaml` | расписание |
| `config/prompts/`, `runbooks/`, `skills/` | тексты для модели (правка без перезапуска) |
| `config/verify/`, `config/lock/` | сборка перед push, перегенерация conan lock по репам |
| `pipelines/` | пайплайны джоб — по модулю-оглавлению: строка потока, порядок, шаги из `agents/` |
| `docs/style.md` | стиль кода: оглавление → сценарий → стадии, правила в шапке, dataclass со статусом |
| `agents/` | сценарии по смыслу: `autofix/` (треды ревью моих MR), `review/` (ревью чужих MR), `ci/` (довести MR до мёржабл), `task/`, `chat/`, `jira/`, `follow/`, `events/`, `open_items/`, `tickets/`, `precheck/`, `ride/`, `node_health/`, `work/` (очередь), `reports/`, `infra/`; `shared/` — общее: посадка правки (`land`), сессия задачи (`session`), промпты, вход от людей |
| `core/`, `core/runtime/`, `core/services/`, `core/mcp/` | реестр, ledger, планировщик; адаптеры GitLab/Jira/MM, opencode; MCP-серверы (`orcgitlab`, `orcbags`) |
| `var/` | состояние: `ledger.sqlite3`, лог, `traces/` |
| `deploy/` | Dockerfile, compose, entrypoint, restart, сторож |
