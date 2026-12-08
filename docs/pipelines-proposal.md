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

## Шаги — сделано 09.12

1. **lock и пины** — `build_gate.local_lock` (`558d636`): одна точка lock для локальной сборки у правки,
   слияния target и бампа. `conan.bump.build_sha/from_head` (`e3f1318`): разбор `-g`/`+g` в одном месте.
   `dep_pin.sync` (`fc77be5`): пины задачи двигает одна функция, до хода кодера и перед сборкой; бамп поднимает
   пин канала `@atom/mr-N` только на сборку head (`dep_pin.head_build`).
2. **путь правки** (`ea5bab9`): `change()` — это `work.land` (тред, act.work, task_review, теперь и починка CI в
   fix-pipeline); правка после слияния проверяется тем же `land_check`. Своё оставлено там, где поток другой:
   задача (`task/land`: несколько реп, новые MR, патч на ожидание), разрешение конфликта слияния и наката,
   детерминированные push (rebase, bump, split, lint).
3. **ожидание** (`39f025d`): просьба катать без поста / «когда будет готов» — задание `ride.merge` с условием
   (`Later` с горизонтом `wait_h`), а не пометка для выключенной `ride-bot`. Оставлены: пререквизиты open-items
   у задачи (`task_wait`) — это и есть данные ожидания с проверкой и отчётом «что висит»; джоба `land` —
   отдельная полоса, чтобы посадка по дождавшейся сборке не стояла в `work` за часовой задачей (04.12).
4. **триаж** (`d8cd8c8`): один словарь `answer / fix / fixes / read / task / human / ignore` у чата, тредов
   GitLab и Jira; у тредов вдобавок `split` и `hold`. Прежние слова (`elsewhere`, `work`) принимаются.
