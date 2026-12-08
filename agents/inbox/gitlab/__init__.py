"""inbox/gitlab — ревью-треды моих MR (пайплайн gitlab_comments, оглавление — pipelines/gitlab_comments.py).

Модули — по стадиям, в порядке потока:
  queue    — что брать: мои MR с открытыми тредами (wake / полный обход), треды, ждущие меня;
  triage   — reader: вердикт на тред (fix / fixes / answer / split / hold / human / ignore), кэш на сутки, рамки;
  fix      — dev по fix-тредам, git rm --cached для .gitignore, сообщение коммита, посадка work.land;
  describe — описание MR вслед за кодом;
  reply    — ответы по тредам («Поправил в sha», fixes → очередь, hold, human), ответы после обрыва хода;
  report   — «❗ к тебе» и итог прогона;
  one      — цепочка стадий для одного MR и её правила;
  models / threads — словарь, итог правки (Outcome), адресация треда и общие помощники.

Два хода ОДНОЙ сессии задачи (ledger opencode.session.<тикет>): триаж (orc-reader, без правок) и фикс (orc-dev,
только fix, минимально; неверное или небезопасное без решения по дизайну — пропустить; отчёт addressed / skipped).
dry (--dry-live): ходы и сборка идут, патч → traces, чекаут откатывается; ответы и описание — в лог, наружу ничего.
Дедуп: fc_seen (вердикт на этом состоянии треда — last_note_id), fc_handled (журнал).
Реплики «@qwen …» в тредах MR — inbox/gitlab_chat.
"""
