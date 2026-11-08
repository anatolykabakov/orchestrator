# Редизайн: opencode-движок + зрелые паттерны orchestra, минимум своего кода

## Принципы
1. **opencode — слой исполнения** (кодинг, tool-loop, сессии, компактизация, reasoning).
   Уже настроен на наш локальный qwen; зрелый, не переизобретаем.
2. **Сессии opencode — настоящие `ses_<id>`**, хранятся по тикету в ledger. Приятное
   СЛЕДСТВИЕ (не отдельная цель, получается бесплатно): можно `opencode -s <ses_id> --continue`
   в консоли — подключиться к сессии агента, посмотреть/вмешаться/перехватить управление.
3. **Наши тулзы → MCP** (ci_health/mr_diff/gitlab_grep/jira): opencode-агент их вызывает.
4. **Переиспользуем ПАТТЕРНЫ orchestra** (зрелый проект), меняя движок claude→opencode:
   stages triage/implement/verify/publish, fail-closed verify, одноразовый worktree, safety в
   one.py, resume-сессии с watermark (mention/handle.py).
5. **Минимум своего кода**: оставить только оркестрацию, сервисы-источники и гейты. Весь
   самодельный ИИ-слой (agentloop, parts-session, кастомные analysis-тулзы) — удалить.
6. Код лаконичный, читаемый человеком; каждый модуль — одна ответственность.

## Целевая архитектура (слои)
- **Оркестрация (наше):** scheduler/triggers/loop, ledger, registry, pipeline-комбинаторы,
  трекинг MR/цепочек фиксов, политика отбора «что чинить».
- **Источники (наше):** GitLab/Jira/Mattermost, git (worktree/rebase/push-with-lease), runbooks.
- **Гейты (наше, паттерн orchestra):** fail-closed verify (build+test в docker) перед push.
- **Исполнение (opencode):** `opencode run` — diagnose (read-only+MCP) и implement (edit+bash+MCP);
  сессии/транскрипт/компактизация внутри opencode.
- **Тулзы (MCP):** stdio-сервер с нашими GitLab/Jira-примитивами.
- **Память/наблюдаемость:** ledger хранит `ticket → ses_id + watermark`; транскрипт читаем через
  `opencode session export` → md (уже реализовано в services/opencode_coder.py).

## Что УДАЛИТЬ (самодельный ИИ-слой — заменяется opencode)
- `services/agentloop.py` — run_analysis/Trajectory/parse_tool_call/loop-guard → opencode.
- `services/aider_coder.py` — слепой кодер → opencode.
- `services/qwen_backend.py` — оставить ТОЛЬКО тонкий клиент для «чистых» JSON-трансформов
  (triage/decide/judge/digest), либо и их отдать `opencode run` без тулзов. Решаем на спайке.
- `core/session.py` — наш parts-стор/transcript_md/to_messages/Sessions/компактизация →
  сессии opencode. Остаётся лишь тонкий map `ticket→ses_id` в ledger.
- `services/tools.py` analysis-билдеры (build_analysis_tools/api/multirepo, FakeWorkspace),
  `services/real_workspace.py` — opencode читает/грепает сам; GitLab-тулзы уходят в MCP.
- Промпты: оставить 3-4 (triage, diagnose, implement); остальные `config/prompts/*` удалить.
- В `agents/*` вычистить всё про наш agentloop/session/recall/digest-подмешивание.
- Тесты удалённого: test_agentloop, test_session, test_session_routing, test_multirepo,
  test_session_pilot, test_digest(session-часть) — переписать под новый тонкий слой.

## Что ОСТАВИТЬ / АДАПТИРОВАТЬ ИЗ orchestra
Оставить наше: `core/agent.py` (комбинаторы), registry, context, ledger, settings, errors;
`runtime/*` (с фиксами краша тика из первого ревью); `services/gitlab_live|jira_live|
mattermost_live|repo|runbooks`; `config/verify/*` + `build_ok(require=True)`.

Адаптировать из orchestra (портировать форму, движок — opencode):
- `autofix/one.py` — safety (свой MR/ветка, не форк, rebase-first/abort, одноразовый worktree
  `git.temporary`, push-with-lease, на сбое — выбросить дерево).
- `autofix/stages.py` — triage/implement как тонкие обёртки над движком.
- `autofix/verify.py` — fail-closed (нет команды → не verified → не пушим).
- `autofix/publish.py` — commit_and_push / reply_and_resolve.
- `mention/handle.py` — resume-сессия по id + watermark «что нового с прошлого раза».

## Что ДОБАВИТЬ (тонкие модули)
- `services/opencode.py` — единый сервис: `run(prompt, cwd, agent, resume, model) → (final,
  session_id)`; `ask(prompt)` (без тулзов, pure); `export_session/render_session_md/dump_session`
  (наблюдаемость). Коммит правок — здесь (opencode не коммитит; push пушит HEAD).
- `services/mcp_gitlab.py` — stdio-MCP: ci_health, mr_diff, gitlab_grep, jira_search. Регистрируем
  в конфиге opencode (`opencode mcp add` / mcp в opencode.json).
- `.opencode/agent/diagnose.md` (read-only+MCP), `.opencode/agent/coder.md` (edit+bash+MCP) —
  скоуп тулзов и системный промпт per роль (вместо наших CODER_FIX_CI и т.п.).
- ledger: `opencode.session.<ticket>` = {session_id, watermark}; helper get/set.

## Подключение к сессии (следствие, не цель)
Раз сессии — реальные `ses_<id>` (в ledger: тикет→id), бесплатно получаем: `opencode -s
<ses_id> --continue` в консоли → подключиться к сессии агента, посмотреть/вмешаться/перехватить
управление. Специально под это ничего не проектируем; просто фиксируем id в ledger и пишем в
README одну строку «как подключиться».

## Go/No-Go спайк ПЕРЕД удалением (убедиться, что opencode справляется)
Не удаляем старое, пока не зелено:
1. opencode-кодер на !2841 даёт ПРАВИЛЬНЫЙ фикс (верный `#include .../local_map.pod.h` +
   `LocalMap{relevant_lanes=lanes}`), т.е. тул-кодер сам находит то, на чём спотыкался aider.
2. Диагноз через `opencode run --agent diagnose` + MCP (ci_health/mr_diff) даёт file/cause/fix.
3. Resume по `ses_id` работает; человек может подключиться в консоли и донаправить.
4. Транскрипт читается (`session export` → md), id хранится в ledger.
Известная ловушка (уже найдена): `-s <произвольная строка>` ломает прогон — резюмить ТОЛЬКО по
реальному `ses_<id>`, захваченному из stdout первого запуска.

## Фазы
0. Спайк (выше) — go/no-go.
1. `services/opencode.py` + `mcp_gitlab.py` + opencode-агенты; `fix_pipeline` на них
   (diagnose+implement+fail-closed verify+publish), ledger-сессии по тикету.
2. Перевести fix_comments / review / chat(gitlab_chat,mm) на opencode run (chat = `-s <ticket>
   --continue`, человек-в-контуре).
3. Удаление мёртвого кода (список выше) + переписать тесты под тонкий слой.
4. README: архитектура, «как подключиться к сессии агента руками».

## Критерий готовности
Весь ИИ-луп/сессии — в opencode; наш код = оркестрация+источники+гейты+тонкий opencode/MCP
адаптер; строк кода существенно меньше; читаемо; человек может вмешаться в любую сессию.
