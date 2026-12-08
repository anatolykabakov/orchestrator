# Упрощение пайплайнов: один путь правки, одно ожидание, один триаж

Текущая схема — в [README](../README.md#схема-потока-и-вызовы-llm). Пайплайны по отдельности разумны, но у правки
кода нет одного пути: «чекаут → пины → ход кодера → lock → сборка → push» собран заново в каждом. Сбои 08.12
почти все — расхождения копий.

## Что дублируется

| Что | Где сейчас | Сбой 08.12 |
|---|---|---|
| посадка правки (push + сборка) | gitlab-comments, act.work, task/land, fix-pipeline `_code_fix`, merge, split, bump_deps, ride_pin, lint | merge без локального lock (`ccb1273`); догон CI-lock только в `work.push` |
| пины пакетов задачи | `dep_pin` (gitlab-comments, task), `bump_deps` (fix-pipeline), `ride_pin` | `bump_deps` по устаревшему плану, lock в коммите adcu (`391baaf`); `+g` appware в 5 местах (`c14b283`) |
| перегенерация lock | `land_check`, `merge` ×2, `bump_deps`, `pipeline` | разные правила «коммитить ли lock» |
| ожидание | `Later` (сборка), open-items `needs`, `task_wait`, `ride.want/when_ready`, текст «после сборки» в elsewhere | `ride.want` без джобы `ride-bot`; «после выпуска сборки» — текст, задания упали |
| вход и триаж | gitlab-comments (fix/answer/human/elsewhere/split/hold/ignore), chat и gitlab-chat (task/ride_merge/pin/wait…), jira-comments | — |

Лишнее: `ride-bot` выключен, а пометки «катать позже» живут; `land` — отдельная джоба под один вид задания;
`events` и `watch` — два наблюдателя за одним состоянием MR.

## Цель: три слоя

```mermaid
flowchart LR
    subgraph IN["Входы: только приём и дедуп"]
        S1["MM @qwen"] & S2["треды GitLab"] & S3["Jira"] & S4["события: head, CI, сборка, мерж"]
    end
    IN --> TR(["reader · один триаж: ответ / правка(MR, что) / задача / накат / ждать / человеку"])
    TR --> Q[("очередь: задание + условие «ждём»<br/>сборка head · мерж · тег · согласование · время")]
    S4 -->|условие выполнено| Q

    Q --> CH["change(MR, что, сессия задачи)"]
    subgraph CHG["единый путь правки"]
        C1["чекаут ветки + pins.sync"] --> C2(["dev · правка"]) --> C3["with local_lock: стиль → сборка"]
        C3 -.красная.-> C4(["dev · repair"]) --> C3
        C3 --> C5["push(lease, догон CI) → отчёт по адресу задания"]
    end
    CH --> CHG

    Q --> RB["детерминированные: ребейз, CI-кнопки, retry, ride-squash"]
    RB -.конфликт / код.-> CH
    TR -->|задача| PL(["reader · plan"]) -->|шаги = задания change| Q

    classDef llm fill:#dbeafe,stroke:#2563eb,color:#1e3a8a;
    classDef coder fill:#fee2e2,stroke:#dc2626,color:#7f1d1d;
    class TR,PL llm;
    class C2,C4 coder;
```

- **`local_lock(project, wt)`** — единственное место перегенерации lock для локальной сборки; политика «lock в MR
  пишет CI» (`lock_by_ci`) — здесь же.
- **`pins.sync(wt)`** — пины пакетов задачи на сборку head их MR или «ждём»; пины двигает только она.
- **`change()`** — fix по треду, elsewhere, шаг задачи, починка CI, конфликт слияния и наката отличаются только
  текстом «что» и адресом отчёта.
- **Ожидание — данные задания** (`waits: {build: "appware!399@d866eb1a"}`), события будят. open-items — отчёт
  «что висит», не исполнитель; отдельной джобы `land` нет.
- **Один словарь триажа** для всех входов; elsewhere — «правка(другой MR)» с условием.

## Шаги

1. `local_lock` и `pins.sync` — механика без модели, покрыта тестами.
2. `change()`: сначала act.work и gitlab-comments, потом fix-pipeline и merge, потом task.
3. Ожидание в очереди: убрать `ride.want/when_ready`, `task_wait`, джобу `land`.
4. Общий словарь триажа — последним: трогает промпты и поведение для людей.
