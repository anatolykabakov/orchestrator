# План: перевод слоя ИСПОЛНЕНИЯ на opencode (кодер/агент-луп/сессии)

## Зачем
Мы вручную построили агент-луп (`run_analysis`), реестр тулзов, parts-сессии и компактизацию
— это по сути переизобретённый кусок opencode. opencode v2.2.5 **уже настроен на наш локальный
qwen** (`~/.config/opencode/opencode.json`: provider `local-server` → `http://…:8080/v1`,
model `local-server/halogen-qwen3.8-flash-next`, compaction.auto) и в headless-режиме
(`opencode run`) умеет: тул-кодинг (read/grep/edit/bash), сессии (`-s/--continue/--fork`),
`--format json`, `--thinking`, `--agent` (скоуп тулзов), MCP-серверы для кастомных тулзов.

Урок прогонов на !2841: слепой aider угадал `#include` (не скомпилилось); тул-способный
кодер нашёл бы его сам. opencode — зрелая замена, не «выдумывать своё».

## Что делегируем opencode / что оставляем себе
Делегировать (слой исполнения):
- КОДЕР (вместо aider) — `opencode run` в worktree, тул-кодинг, сам грепает include/типы.
- Диагностический tool-loop (вместо `run_analysis` + кастомных fs-тулзов) — позже.
- Сессии/parts/компактизация/reasoning — стор opencode, ключ `-s <ticket>` (кросс-репо память).

Оставляем себе (этого opencode/aider не дают):
- Оркестрация: триггеры, scheduler, ledger, трекинг MR/цепочек фиксов.
- Гейты: fail-closed verify перед push (урок orchestra autofix).
- Политика решений: triage covered/fix/discuss, отбор что чинить.
- Сервисы GitLab/Jira/Mattermost, publish/reply, push-with-lease, runbooks.

Мост для кастомных тулзов: наши GitLab-тулзы (`ci_health`, `mr_diff`, grep по ветке MR) →
stdio-MCP-сервер, подключённый в конфиг opencode (`opencode mcp add` / `mcp` в opencode.json).
Мультирепо-доступ кодеру — через каталоги чекаутов (permissions/add-dir) или MCP-grep.

## Инкрементальные шаги
1. **Кодер на opencode** (этот заход): сервис `OpencodeCoder.implement(wt, prompt, system,
   session)` — drop-in вместо `AiderCoder` (тот же интерфейс, возвращает ok/files/diff_summary).
   opencode правит дерево, затем OpencodeCoder коммитит (opencode сам не коммитит, а
   `push_branch` пушит HEAD). Ключ сессии `fix-<ticket>` → память по задаче.
   Включается `coder.engine: opencode` в settings.
2. **Диагностика на opencode** (`--agent diagnose`, read-only тулзы) — ретайрим `run_analysis`
   и хрупкий tool-loop; GitLab-тулзы через MCP.
3. **Ретайр `session.py`** → сессии opencode по тикету; тонкий map ticket→session в ledger.
4. **Чат** (MM/gitlab_chat) → `opencode run -s <ticket> --continue`.
5. **Кастомные тулзы → MCP** (`services/mcp_gitlab.py`): ci_health/mr_diff/gitlab_grep.

## Fail-closed verify (параллельно, урок autofix)
`build_ok(require=True)` + `config/verify/<slug>.sh` (сборка И тест). Для adcu локальная
сборка TDA4 непрактична в этой среде → для текущей проверки гейтом выступает GitLab CI
(`build eng TDA4 SOC`): пушим, смотрим пайплайн. Это осознанный компромисс; в проде —
docker-verify таргета `da_full_cycle_test_exe`.

## Проверка на !2841 (этот заход)
- Удалить коммиты прошлого прогона (`182bb0332`, `21f46d9f7`), ветка → `fa15a253a`.
- Прогнать fix_pipeline с `coder.engine: opencode`.
- Критерий «лучше»: opencode-кодер сам находит правильный `#include
  <atom/messages/pod/vehicle/atom/adcu/local_map.pod.h>` и делает полную миграцию
  (`LocalMap{relevant_lanes=lanes}` на `lmb_local_map_topic`) — то, на чём слепой aider
  спотыкался. Сверяем дифф с эталоном navigation + смотрим GitLab CI.
