# Каталог сценариев

Что из рутины разработчика демон берёт на себя. Одна строка — один сценарий в одном формате:

**триггер → ждём → решение → действие → гейт → отчёт**, плюс рамка автономии (`core/autonomy`: auto / notify / ask / off).

- **триггер** — что запускает: событие `watch`/`events`, реплика человека, расписание;
- **ждём** — условие, без которого не начинаем (задание откладывается `Later`, пункт open-items);
- **решение** — кто решает, что делать: 🟦 reader (модель, только читает) или код;
- **действие** — 🟥 dev (кодер в чекауте) или детерминированно;
- **гейт** — что проверяется до записи наружу;
- **отчёт** — куда уходит итог.

Схема потоков — [README](../README.md#схема-потока-и-вызовы-llm), план упрощения — [pipelines-proposal](pipelines-proposal.md).
Аналоги — ближайшее у других (ссылки внизу); «—» — аналога не нашли.

## A. Ревью моего MR

| # | Сценарий | Триггер → решение | Действие → гейт | Рамка | Аналоги |
|---|---|---|---|---|---|
| A1 | Правка по треду ревью | новая реплика в треде моего MR (`mr.note`) → 🟦 триаж `fix` | 🟥 fix_turn → `work.land`: пины, local_lock, стиль, сборка verify, repair → push → «Поправил в sha» в тред | `fix_my_mr` | ReviewerAgent, agent-reviews, OpenHands, Augment |
| A2 | Ответ на вопрос в треде | то же → `answer` | ответ фактами (код, MR, беги) в тред | `answer` | ReviewerAgent, agent-reviews |
| A3 | Правка нужна в другом моём MR | то же → `fixes` | задание `act.work` в MR-цель (ждёт сборку head пакетов задачи) → `work.land` → итог в исходный тред | `fix_my_mr` | — (у всех один PR) |
| A4 | Разделить MR по просьбе | то же → `split` | вынос путей в новый MR, 🟥 split_fix, сборка обеих частей | `fix_my_mr` | — |
| A5 | «Пока не правьте» | то же → `hold` / команда `pause` | MR на паузе: правки, ребейз и CI не трогаем до `resume` | `mr_hold` | — |
| A6 | Решать владельцу | то же → `human` | «❗ к тебе» с причиной; файлы из `.gitignore` — `git rm --cached` сам | — | Augment (эскалация автору) |
| A7 | Описание MR отстало от кода | правка легла / `desc` в триаже | правка описания MR | `fix_my_mr` | — |

## B. Доводка MR до мержа (fix-pipeline)

| # | Сценарий | Триггер → решение | Действие → гейт | Рамка | Аналоги |
|---|---|---|---|---|---|
| B1 | MR отстал от target | `mr.merge_status` / полный обход 60м → код | ребейз API GitLab | auto | Augment, Three-Body, Nori |
| B2 | Конфликт слияния | ребейз не прошёл → код | merge target; 🟥 merge по конфликтным файлам; lock — скриптом; сборка (local_lock); красная → 🟥 merge-fix → `land_check` → push | auto | atomic-agent, Three-Body; датасет AgenticFlict |
| B3 | lock не сходится с CI | CI: `conan-lock-check` красный → код | кнопка `conan-lock-update` (раз на head) | auto | — |
| B4 | Стиль | CI: lint красный (и allow_failure) → код | кнопка `code-style-apply`, иначе clang-format локально → push | auto | — |
| B5 | Инфра-сбой CI | лог джобы похож на сеть/раннер → код | retry джобы | auto | Nori, GitLab Fix Pipeline |
| B6 | Красный CI по коду | остальное → 🟥 fix CI в сессии задачи | откат части MR → к человеку; `work.land` (repair, push) | auto | ReviewerAgent, pr-shepherd, GitLab Fix Pipeline flow; бенчмарк CI-Repair-Bench |
| B7 | Ручные джобы | джоба `manual` из `fix_pipeline.play_manual` | нажать раз на head (сборка, публикация пакета) | auto | — |
| B8 | Указатель подмодуля | MR подмодуля сдвинулся / влит (`subfollow`); бот CI откатил указатель назад (`subdrift`) | указатель за MR подмодуля / вернуть к развилке, без чекаута → push | auto | — |

## C. Зависимости между MR (conan)

| # | Сценарий | Триггер → решение | Действие → гейт | Рамка | Аналоги |
|---|---|---|---|---|---|
| C1 | Пин на сборку head пакета задачи | перед ходом кодера и сборкой (`dep_pin.sync`) | пин → сборка head MR пакета; сборки нет → `Later` | auto | бенчмарки DepBench, SWE-Chain |
| C2 | Невыпущенный stable в правке | кодер поставил `@atom/stable` без тега | пин на сборку MR пакета задачи | auto | — |
| C3 | Новая сборка источника | `mr.bump` / полный обход → код (`bump_deps`) | пин канала `@atom/mr-N` → сборка head; lock (local_lock) → push | auto | Renovate / Dependabot (по релизам, не по MR) |
| C4 | Источник влит → stable | MR пакета смержен, тег вышел | пин на релиз тега; тега нет — строка «поставь тег» | auto / к тебе | Renovate |
| C5 | Откат пинов сабмодулей чужим push | `mr.head` (`scenarios.check`) | вернуть пины → push | auto | — |

## D. Задача из тикета

| # | Сценарий | Триггер → решение | Действие → гейт | Рамка | Аналоги |
|---|---|---|---|---|---|
| D1 | Сделать задачу | «@qwen сделай ADAS-N» / `do` → 🟦 plan: шаги по репам | на репу: 🟥 implement → `land_check` + repair → push, новый MR (зависимые — Draft) → итог в Jira и тред | `task_my_ticket` | OpenHands resolver (issue → PR, одна репа); SWE-Cycle |
| D2 | Продолжить после ожидания | пререквизит закрыт (`mr.merged`, сборка, ответ) → `task.resume` | тот же план, без нового хода plan | auto | — |
| D3 | Посадить шаг по патчу | дождались сборки пакета (джоба `land`, опрос 2м) | патч → перепин → сборка → push | auto | — |
| D4 | Ждём ревью / апрув / мерж / релиз | `needs` плана → пункты open-items | проверка раз в 30м; «напомнить» мне после 2 дн. | — | — |
| D5 | Ревью задачи целиком | новый head / MR задачи → 🟦 тикет против всех MR | пробелы → `work` / к тебе | *выключено* | — |
| D6 | Закрыть тикет | все MR задачи смержены | комментарий и «Готово» / вопрос «закрыть?» | `close_ticket` · *jira-close выключена* | — |

## E. Входящие от людей

| # | Сценарий | Триггер → решение | Действие → гейт | Рамка | Аналоги |
|---|---|---|---|---|---|
| E1 | @qwen в чате | упоминание в MM → 🟦 ответ + действия (≤3) | действия — возможности: `do`, `fix`, `pin`, `ride_merge`, `wait`, `pause`, `close`… | по возможности | OpenHands `@openhands`, Nori |
| E2 | @qwen в треде GitLab | упоминание в треде MR → то же | то же, вход `gl` (+ `restore` файла) | по возможности | OpenHands, Nori |
| E3 | Комментарий в моём тикете | новый комментарий Jira → 🟦 `answer / fix / read / human / ignore` | ответ в тикет / задание в `work` | `answer` / `fix_my_mr` / `read` | — |
| E4 | Треды MM по моей работе | новое без @ в треде, где отвечал чат | в карточку работы / как упоминание | — | — |
| E5 | Работа на чтение | `read` / `background` | 🟦 фоновый ход: беги, CI, код → итог в тред | `read` | — |

## F. Накат

| # | Сценарий | Триггер → решение | Действие → гейт | Рамка | Аналоги |
|---|---|---|---|---|---|
| F1 | Закинуть MR в накат | «@qwen закинь в накат» → `ride_merge` | задание `ride.merge`: нет поста — ждёт пост (≤72 ч), «когда готов» — и гейт формулы; squash в ветку наката, «чужое не тронуто», сборка + тесты → MR в накат, ответ в тред бота | `ride_merge` | — |
| F2 | Конфликт с правками дня | squash не лёг | 🟥 ride-conflict (если до дедлайна ≥ 2 сборок) | `ride_merge` | — |
| F3 | Пин / обновление в накате | `pin`, `ride_update` в треде бота | пин пакета в ветке наката / подтянуть MR | `ride_pin` / `ride_update` | — |
| F4 | Накат по готовности сам | пост бота → готовые работы | *джоба ride-bot выключена* | `ride_auto` | — |

## G. Моё ревью чужих MR

| # | Сценарий | Триггер → решение | Действие → гейт | Рамка | Аналоги |
|---|---|---|---|---|---|
| G1 | Ревью, где я ревьюер | новый head (`mr.review`) → 🟦 ревью | подтверждённые замечания в MR (дедуп по head), закрытие своих тредов | — | GitLab Code Review flow, CodeRabbit-класс |

## Дыры, которые видно из каталога

1. **Ревьюер молчит.** D4 напоминает только мне (через 2 дня). Сам демон ревьюеру не пишет — и рамки для этого нет.
2. **MR без ревьюера / без апрува** перед мержем — не сценарий: B-шаги доводят до зелёного, а не до «можно влить».
3. **Влить готовый MR** — делает человек. Нигде нет «зелёный + апрувы → merge» даже в режиме ask.
4. **Ожидание в двух механизмах:** пункты open-items (задачи) и `Later` в очереди (правки, накат) — см. pipelines-proposal, шаг 3.
5. **Выключенные сценарии (D5, D6, F4)** описаны кодом, но не работают; каталог — место решить, включать или удалять.
6. **Нет замера.** Ни по одному сценарию не считается доля успеха (как в DepBench: 49%). Минимум — из ledger: сколько A1 /
   B6 / C3 дошли до push без человека.

## Аналоги

- [ReviewerAgent](https://github.com/AsoSunag/ReviewerAgent) — CI и ревью, GitHub и GitLab MR;
  [agent-reviews](https://github.com/pbakaus/agent-reviews) — цикл триаж → правка → ответ;
  [pr-shepherd](https://gist.github.com/dfed/38189db88bce59599707ecdd9c5725d9) — PR до готовности;
  [atomic-agent PR #2049](https://github.com/AtomicBot-ai/atomic-agent/pull/2049) — ревью, конфликты, фоновый watch;
  [Kōan #1941](https://github.com/Anantys-oss/koan/issues/1941) — ограниченный цикл fix → reply → recheck.
- [OpenHands resolver](https://docs.all-hands.dev/modules/usage/cloud/cloud-github-resolver) — `@openhands` в issue / PR.
- [Augment: PR auto-maintenance](https://www.augmentcode.com/workflows/coding/pr-auto-maintenance),
  [Three-Body Agent](https://leocardz.com/2026/04/08/orchestrating-agents-with-github-actions),
  [Nori](https://noriagentic.com/github-pr-comment-agent).
- GitLab Duo [foundational flows](https://docs.gitlab.com/user/duo_agent_platform/flows/foundational_flows/):
  [Fix CI/CD Pipeline](https://docs.gitlab.com/ee/user/duo_agent_platform/flows/foundational_flows/fix_pipeline.html), Code Review.
- Бенчмарки: [DepBench](https://arxiv.org/html/2608.30300) (зависимости), [SWE-Cycle](https://arxiv.org/pdf/2605.13139)
  (цикл issue), [AgenticFlict](https://arxiv.org/pdf/2604.03551) (конфликты), [BulkPR-Bench](https://arxiv.org/pdf/2608.02685)
  (взаимосвязанные PR).
- Таксономии: [DAnTE](https://www.researchgate.net/publication/406485210_What_do_Software_Developers_Think_about_the_Automation_of_Their_Work_and_Its_Limits_Findings_from_a_Large-scale_International_Survey)
  (степени автоматизации), [режимы делегирования](https://arxiv.org/html/2610.34317v1) (≈ наши рамки автономии),
  [Today was a Good Day](https://microsoft.com/en-us/research/?p=578803) (из чего состоит день).
