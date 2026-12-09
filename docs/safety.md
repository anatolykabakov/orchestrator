# Что демон пишет от имени владельца и чем это ограничено

Демон работает под аккаунтом владельца (GitLab PAT, Jira/Mattermost по куки-SSO). Всё, что уходит
наружу, проходит через гейты ниже. Ссылки — `файл:функция`.

## Что пишет

| Куда | Что | Кто |
|---|---|---|
| GitLab, ветки **моих** MR | коммиты правок, ребейз/слияние target, пины пакетов, clang-format | `gitlab_comments`, `fix_pipeline`, `bump_deps` |
| GitLab, новые ветки + MR | правка по задаче | `task` (вручную, `cli run task`) |
| GitLab, треды и заметки | ответы на ревью, замечания ревью, закрытие своих тредов, апрув, ответы `@qwen`, описание MR | `gitlab_comments`, `mr_review`, `gitlab_chat` |
| GitLab, пайплайны | retry, нажатие ручных джоб из `fix_pipeline.play_manual`, lock-update | `fix_pipeline` |
| Jira | комментарий-итог в тикет; ответы на комментарии (`work` — из очереди: «Сделал: …») | `task`, `jira_comments`, `work` |
| Mattermost | ответы `@qwen` тредом; отчёт «что сделал» и дайджест в канал `notify.channel` | `chat`, `core/runtime/runner.py _notify`, `digest`, `netcheck`, сторож |

## Гейты

**Dry-run.** Каждый побочный эффект обёрнут в `ctx.acting(действие, цель)` (`core/context.py
Context.acting`): в dry пишет в лог `[dry] would …` и возвращает `False`. Dry включают `cli --dry`,
`cli --dry-live` (боевые бэкенды на чтение, правка — патчем в `var/traces/*.patch` и откат),
`dry_run: true` джобы в `jobs.yaml`, `cli --dry daemon` (все джобы). Леджер помечает эффект только после
факта — повторный прогон не делает то же дважды.

**Push только после зелёной проверки.** `core/services/vcs/repo.py build_ok`: скрипт `config/verify/<group__proj>.sh`,
иначе `settings.builds.<проект>`. С `require=True` нет команды = не проверено = не пушим:
- `agents/shared/land.py land` (из `agents/autofix/one.py`) — `require=True`; красная/не настроена — откат, тред человеку;
- `agents/task/` (приземление правки по репе) — `require=True`;
- `agents/ci/merge.py merge_resolve` (слияние target с разрешением конфликтов моделью) — `require=True`.

Исключения (по коду, а не по замыслу):
- `agents/ci/code_fix.py code_fix` — `build_ok` **без** `require`: для репы без verify-скрипта правка
  кодера по красному CI пушится без локальной сборки (проверяет CI);
- `agents/ci/ci.py` lint-фикс — только `clang-format` версии из `.pre-commit-config.yaml`, без сборки;
- `agents/ci/bump_deps.py apply` — замена пина + lock скриптом, без сборки (сборку проверяет CI нового head);
- серверный ребейз без конфликтов — `gl.rebase` (GitLab API), сборки нет.

**Все коммиты и пуши — через `agents/shared/land.py`** (`commit`, `merge_commit`, `push`, `commit_push`,
`push_branch_mr`): в одном месте acting-гейт и push; гейты сборки/lock-файлов — у юзкейса до вызова.

**Force-push — только своя переписанная история и только с lease.** Все пуши в ветку MR из
`gitlab_comments`/`jira_comments`/`fix_pipeline`/`bump_deps` идут через `agents/shared/land.py push` →
`core/services/vcs/git.py GitService.push_with_lease`:
`--force-with-lease=refs/heads/<ветка>:<sha, зафетченный при подготовке чекаута>`. Без ребейза это
обычный fast-forward; после локального ребейза (`agents/ci/rebase.py rebase_branch`) — замена ветки, но
только если в ней с момента fetch ничего не появилось (иначе отказ «ветку двигали?», к человеку).
Конфликт в коде решается не ребейзом, а `merge` target в ветку — чужая история не переписывается.
`task` пушит новую ветку обычным `git push` (`agents/shared/land.py push_branch_mr` → `core/services/vcs/repo.py push_branch`). Голого `--force` в коде нет;
MCP `git_read` запрещает `--force` и флаги записи (`core/mcp/gitlab.py _git_read`).

**Lock-файлы — только скрипт или CI.** `core/services/vcs/repo.py touched_locks` — изменённые `*.lock` в рабочем
дереве после хода кодера. `agents/shared/land.py land` (gitlab_comments, jira_comments) и `fix_pipeline code_fix` при непустом списке откатывают
правку целиком и отдают человеку. Lock перегенерирует `config/lock/<repo>.sh` (`core/services/vcs/repo.py
lock_update`) или ручная CI-джоба lock-update (`fix_pipeline._lock_update`). `bump_deps.apply`: в репе есть
`.lock`, а скрипта нет — не пушит (❗ в канал).

**Указатели сабмодулей не коммитятся.** `core/services/vcs/repo.py stage_all` — `git add -A` с `:(exclude)` путей
сабмодулей из `.gitmodules` и чужого неотслеживаемого, которое лежало в чекауте до нас (`remember_foreign`).
После каждого отката сабмодули возвращаются на коммиты HEAD (`reset_submodules`, `discard`).

**Свой клон.** Демон правит только свой клон `<workspace>/.orc/<имя>` (`core/services/vcs/repo.py daemon_path`),
ручные чекауты в `~/atom` не переключает и не коммитит из них.

**Подпись ИИ на всём, что читают люди.** `core/services/disclosure.py mark` ставится в сервисах на выходе:
`core/services/gitlab_api/live.py` (`reply_thread`, `post_comment`, `post_note`, `set_description`, `create_mr`),
`core/services/integrations/jira.py add_comment`, `core/services/integrations/mattermost.py reply`. Видимая подпись
`🤖: ` в начале ответа + метка роли: в GitLab невидимый тег `<!-- orc:role:<роль> -->`, в Jira пустой макрос
`{anchor:orc-role-<роль>}` (прежний футер «Ответ подготовлен: … · AI-generated» по-прежнему распознаётся).
Отчёты в канал оркестратора (`MattermostLive.post`) и коммиты — без подписи; автор коммитов —
`git.author_name/author_email` (по умолчанию `orchestrator <orc@atom.team>`).

**Апрув — только по полям GitLab.** `agents/review/approve.py blockers` — апрув, только если список пуст:
`review.approve` включён; в этом проходе 0 замечаний; не «rebase с неизвестным содержанием»; не черновик;
нет конфликтов; блокирующие обсуждения решены; мои треды закрыты; пайплайн `success` и на текущем head;
GitLab вернул состояние апрувов, я ещё не апрувил и мне разрешено. Свой MR (`mine`) не апрувится никогда
(`_approve`). Состояние MR перечитывается перед решением (`gl.get_mr`).

**Не уверен — к человеку.** Вердикт `human`, красная сборка, конфликт, отказ push — в GitLab не пишется,
а приходит строкой ❗ в `notify.channel`, один раз на head/тред (`ctx.report(..., once=...)`). В ревью —
не больше `review.max_rounds` моих ответов в треде, дальше handoff.

## Чьи MR

«Мой MR» — я автор **или** в Assignees: `core/services/gitlab_api/live.py open_mrs` (два запроса
`author_username` и `assignee_username`) и `_mr_dict` (`mine = me in {author, *assignees}`).

- `gitlab_comments` — только `mine` (`agents/autofix/queue.py select_my_mrs`).
- `fix_pipeline` и `bump_deps` — только `mine`; исключение — явный `cli run fix_pipeline --mr <URL>`
  (`agents/ci/queue.py select_mrs`, `targeted`). Сессия чужого MR — по MR, не по тикету (`taskctx.session_key`).
- `gitlab_chat` — команды `@qwen` в тредах моих MR, где первое сообщение моё, и мои же `@qwen` в чужих MR: там
  только ответ текстом, правка (fix) — лишь в моих MR (`core/services/gitlab_api/queries.py`, `check_fix`).
- Чужие MR (где я ревьюер, `review_queue`) — только ревью: замечания, сопровождение своих тредов, апрув.
  Код чужих веток демон не правит и не пушит.

## Известные пробелы

- MCP-тул `create_mr` (`core/mcp/gitlab.py _create_mr`) создаёт MR напрямую, вне `ctx.acting`. Агентам
  пайплайнов (`orc-reader`, `orc-dev`) он выключен (`deploy/opencode-agents.json`: `orcgitlab_create_mr: false`);
  остаётся только чату — MR по прямой просьбе пользователя.
- `build_ok` вызывается и в dry (чтобы показать «сборка зелёная/красная»); при `ORC_ADCU_VERIFY=ci`
  verify adcu пушит временную ветку `orc/verify/<sha>` (`core/services/vcs/ci_verify.py`) — это запись в GitLab
  и в dry. По умолчанию verify adcu локальный.
