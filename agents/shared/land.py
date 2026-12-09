"""work — общий исполнитель «сделай» для юзкейсов: ход в сессии задачи и посадка правки.

Им пользуются gitlab_comments (правки по тредам ревью), jira_comments (`work` из комментариев тикета) и
дальше inbox (docs/archive/inbox_restructure_plan.md). Промпты остаются у юзкейсов: сюда приходит уже готовый текст,
work отвечает только за механику —
  turn          — ход модели в сессии (run_json), ответ — dict или None, если не разобран;
  parse_report  — {addressed, skipped} хода правки → ({n: {summary, result}}, {n: reason});
  land          — правка в чекауте ветки MR → lock-файлы → стиль → сборка → коммит → push с lease
                  (dry: патч в traces и откат);
  execute       — работа целиком по одному MR (лок репы, чекаут, ход orc-dev, посадка) или на чтение
                  без MR (ход orc-reader).
Запись в git — только здесь (у всех юзкейсов, docs/safety.md): гейты (сборка, lock-файлы, стиль) остаются
у юзкейса, сюда приходит готовое решение «коммитим/пушим»:
  commit        — коммит всей правки в чекауте демона (opencode не коммитит);
  merge_commit  — коммит слияния target в ветку MR (fix_pipeline, конфликты разрешила модель);
  push          — acting-гейт → push с lease в ветку MR → (seen) «сессия знает новый head»;
  push_branch_mr — задача (task): коммит в ветке задачи → push ветки → MR, если его ещё нет.
"""

from __future__ import annotations

import os
from contextlib import ExitStack


from orchestrator.core.errors import Later, SkipItem
from orchestrator.core.services.vcs.repo import git_authurl, push_branch, repo_lock, stage_all
from orchestrator.core.services.vcs.repo import INFRA_PREFIX, discard, dry_patch, land_check, save_patch
from orchestrator.agents.shared import prompts
from orchestrator.agents.shared.session import (
    DEV,
    READER,
    lockdir,
    mark_seen,
    repo_dir,
    session_key,
    tracedir,
    workspace,
)
from orchestrator.core.services.vcs.repo import git_out as _git
from orchestrator.core.services.vcs.run import git_ok as _git_ok


def finish(ctx, eng, sid: str, agent: str, tag: str, timeout: int = 900):
    """Ход оборвался без итога — короткий ход «итог сейчас» в той же сессии по собранному, без новых поисков
    (21.11 триаж !2948: 50 мин и таймаут — паттерн уже найден, но всё пропало; ADAS-52487 — 115 вызовов и 400)."""
    ctx.log.info(f"{tag}: ход без итога — прошу итог по собранному в той же сессии")
    return turn(ctx, eng, prompts.text("task.finish_now"), sid, agent, f"{tag}-finish", timeout=timeout)


def turn(ctx, eng, prompt: str, sid: str, agent: str, tag: str, timeout: int | None = None, finish_now: bool = False):
    """Ход модели в сессии → (dict | None, sid). None — ответ не JSON-объект (ход сорвался).
    finish_now — сорвался, а сессия есть: «итог сейчас» (finish) в ней же."""
    kw = {"fork": True} if ctx.dry_run and sid else {}  # dry — ход в форке: живая сессия не помнит откатанное (H6)
    if timeout:
        kw["timeout"] = timeout
    data, new = eng.run_json(
        prompt,
        cwd=workspace(ctx),
        resume=sid,
        agent=agent,
        stream_path=os.path.join(tracedir(ctx), f"oc-{tag}-{ctx.run_id}.jsonl"),
        **kw,
    )
    # пустой {} — тоже «не разобран» (_extract_json даёт {}): иначе «итог сейчас» у вызывающих не срабатывал (ревью 26.11)
    data, sid = (data if isinstance(data, dict) and data else None), (new or sid)
    if finish_now and data is None and sid and not ctx.dry_run:
        return finish(ctx, eng, sid, agent, tag)
    return data, sid


def parse_report(data: dict) -> tuple[dict, dict]:
    """{addressed: [{n, summary, result}], skipped: [{n, reason}], partial: [{n, summary, result, left}]} →
    ({n: {summary, result[, left]}}, {n: reason}). partial — пункт из независимых частей, сделана законченная часть:
    правка сажается, в summary — «Не сделано: <left>» (27.11 lmb!195: тесты готовы, A/B заблокирован — в skipped,
    и демон откатил всё)."""
    done, skipped = {}, {}
    for it in (data or {}).get("addressed") or []:
        try:
            done[int(str(it.get("n", "")).lstrip("#"))] = {
                "summary": str(it.get("summary") or "").strip(),
                "result": str(it.get("result") or "").strip(),
            }
        except ValueError:
            continue
    for it in (data or {}).get("skipped") or []:
        try:
            skipped[int(str(it.get("n", "")).lstrip("#"))] = str(it.get("reason") or "").strip()
        except ValueError:
            continue
    # пункт и в addressed, и в skipped — сделан не целиком: не «Поправил» ревьюеру (26.11 ревью сессий adcu!2970 —
    # «Поправил», а файлы остались в ветке), а пропуск с причиной
    for n in set(done) & set(skipped):
        done.pop(n)
    for it in (data or {}).get("partial") or []:
        try:
            n = int(str(it.get("n", "")).lstrip("#"))
        except ValueError:
            continue
        summary, left = str(it.get("summary") or "").strip(), str(it.get("left") or "").strip()
        if not summary or n in done or n in skipped:
            continue
        done[n] = {
            "summary": f"{summary.rstrip('.')}. Не сделано: {left}" if left else summary,
            "result": str(it.get("result") or "").strip(),
            "left": left,
        }
    return done, skipped


def repair_once(ctx, why: str, repair, check, ref: str, dirty=None) -> str:
    """Красная сборка → один ход починки той же сессией (repair(why); False — не правил) → land_check заново.
    Общая часть посадки правки (work.land и task/land.land_repo: 20.11 SteadyNow, ADAS-52713 — упали тесты, которые кодер
    сам же дописал; это чинится, а не к человеку). check() — land_check вызывающего; dirty() — правка в дереве
    осталась (иначе проверять нечего). → итоговая причина ('' — зелёная)."""
    if not (why.startswith("сборка красная") and repair is not None):
        return why
    ctx.log.info(f"{ref}: {why[:160]} — ход починки")
    if repair(why) is False or (dirty is not None and not dirty()):
        return why
    again = check()
    ctx.log.info(f"{ref}: после починки — {'зелёная' if not again else again[:160]}")
    return again if not again else f"{again} (после хода починки)"


def drop_red(path: str, dest: str, dirty, undo, save=None) -> str:
    """Красная правка: патч в трассы (dirty() — есть что сохранять) и откат дерева (undo()) → путь патча или ''.
    Правка не теряется (ADAS-52713: navigation красная, дифф пропал)."""
    saved = ""
    if dest and dirty():
        try:
            (save or save_patch)(path, dest)
            saved = dest
        except Exception:  # noqa: BLE001 — патч вспомогательный, откат важнее
            pass
    undo()
    return saved


def land(ctx, mr, wt, want_fix, message="fix: address review comments", repair=None):
    """Единый путь правки (тред, act.work, task_review, починка CI): правка модели в чекауте → push.
    Правила — в порядке проверки; на них держится то, что демон пушит без меня:

      * дерево чистое — сажать нечего (None); правил, но ничего не addressed — откат, патч в traces;
      * пины пакетов задачи — на сборку head их MR (dep_pin.sync); сборки нет — откат и Later (ждём);
      * lock-файл правил кодер — откат: lock пишет скрипт или CI (land_check);
      * lock для сборки — local_lock; стиль — pre-commit и clang-format версии CI;
      * нет config/verify для репы — не пушим: без проверки сборки нельзя;
      * сборка и тесты красные — одна попытка кодера по логу (repair), снова проверка; красная — откат,
        патч в traces, к человеку; сбой среды — не вина правки, повтор;
      * коммит пуст (только сабмодуль / исключённые пути) — к человеку;
      * push с lease на sha, с которого начали: ветку двигали — отказ, а не перезапись; двинул только CI-коммит
        lock-файлов (conan-lock-update) — правка поверх него и push ещё раз.

    dry: всё до push, правка — патчем. repair(why) → bool — ход кодера на красную сборку (одна попытка, та же
    сессия): 20.11 перевод детектора LMB на SteadyNow() упал «no member SteadyNow» и откатился без попытки.
    → (pushed, sha); pushed=None — в дереве нет изменений (нечего сажать: пункт без кода или кодер ничего не правил).
    dry: sha='<sha>' при непустой зелёной правке — для показа ответов."""
    git = ctx.services.git
    if not git.dirty(wt.path):
        if want_fix:
            ctx.log.info(f"{mr['id']}: кодер отчитался о сделанном, файлы не изменены")
        return None, ""
    if not want_fix:  # правил, но ничего не addressed — не пушим непрошеное; правку — патчем в трассы, не в никуда
        dest = drop_red(
            wt.path,
            os.path.join(tracedir(ctx), f"oc-unasked-{str(mr['id']).rsplit('!', 1)[-1]}-{ctx.run_id}.patch"),
            dirty=lambda: git.dirty(wt.path),
            undo=lambda: discard(wt.path, "HEAD"),
        )
        ctx.log.info(f"{mr['id']}: правки без addressed — откатываю" + (f" (патч {dest})" if dest else ""))
        return False, ""
    if not ctx.dry_run:  # пины пакетов задачи — на сборки head их MR (dep_pin); сборки нет — Later
        from orchestrator.agents.ci import dep_pin

        try:
            for note in dep_pin.sync(ctx, mr, wt.path):  # кодер мог поставить невыпущенный stable
                ctx.log.info(f"{mr['id']}: {note}")
        except Later:
            drop_red(
                wt.path,
                os.path.join(tracedir(ctx), f"oc-wait-{str(mr['id']).rsplit('!', 1)[-1]}-{ctx.run_id}.patch"),
                dirty=lambda: git.dirty(wt.path),
                undo=lambda: discard(wt.path, "HEAD"),
            )
            raise
    from orchestrator.agents.shared.verify import ensure_verify

    ensure_verify(ctx, mr["project"], wt.path)  # нет verify — собрать из .gitlab-ci.yml (не вышло — land_check откажет)
    check = lambda: land_check(ctx.settings, mr["project"], wt.path, ctx.log)  # noqa: E731
    why = repair_once(ctx, check(), repair, check, mr["id"], dirty=lambda: git.dirty(wt.path))
    if why.startswith("кодер правил lock"):
        ctx.log.info(f"{mr['id']}: {why}, к человеку")
        return False, ""
    if ctx.dry_run:
        dest = os.path.join(tracedir(ctx), f"oc-fixdiff-{ctx.run_id}.patch")
        dry_patch(wt.path, dest)
        ctx.log.info(f"[dry] правка → {dest}; сборка {'КРАСНАЯ' if why else 'зелёная'}; откатил")
        return False, ("" if why else "<sha>")
    if why:
        dest = drop_red(
            wt.path,
            os.path.join(tracedir(ctx), f"oc-red-{str(mr['id']).rsplit('!', 1)[-1]}-{ctx.run_id}.patch"),
            dirty=lambda: git.dirty(wt.path),
            undo=lambda: discard(wt.path, "HEAD"),
        )
        if why.startswith(INFRA_PREFIX):
            # 25.11 (ревью сессий ADAS-52774): окружение сборки упало и после повторов — правка модели цела, её
            # не чинят и не теряют: патч в трассы, мне — что повторить
            ctx.ledger.set_state(f"land.infra.{mr['id']}", why[:300])  # run_work: отказ среды, не провал задачи
            ctx.report(
                mr["id"],
                f"❗ к тебе: {mr['id']} — {why[:240]}; правка не запушена" + (f", патч: {dest}" if dest else ""),
                once=f"infra:{mr['id']}:{why[:60]}",
            )
        ctx.log.info(f"{mr['id']}: {why} — НЕ пушу, откатил (патч: {dest or 'нет'}), к человеку")
        return False, ""
    files = commit(ctx, wt, message)
    if not files:  # dirty, а коммитить нечего (только сабмодуль/исключённый путь) — не «Поправил в <старый sha>»
        ctx.log.info(f"{mr['id']}: правка не попала в коммит (только сабмодуль/исключённые пути) — к человеку")
        discard(wt.path, "HEAD")
        return False, ""
    pushed = push(ctx, mr, wt, seen=session_key(mr))  # свой пуш — не «коммиты не от тебя»
    if pushed is None:
        return False, ""
    if not pushed:
        raise SkipItem(f"{mr['id']}: push не удался")
    return True, git.rev_parse(wt.path, "HEAD")[:12]


def repairer(ctx, eng, box: dict, repo: str, tag: str, project: str, path: str = ""):
    """→ repair(why) для land: ход кодера в сессии box["sid"] с хвостом лога красной сборки; box["sid"] обновляется."""
    from orchestrator.core.services.vcs.repo import last_build_log, last_build_log_path
    from orchestrator.agents.shared import prompts

    def repair(why: str) -> bool:
        if not box.get("sid"):
            return False
        log = last_build_log(project)[-3500:]
        msg = prompts.render(
            "session.repair",
            repo=repo,
            why=why,
            log=log,
            log_path=last_build_log_path(project) or "(нет)",
            repo_abs=path or repo,
        )
        data, box["sid"] = turn(ctx, eng, msg, box["sid"], DEV, tag)
        return isinstance(data, dict) and bool(str(data.get("done") or "").strip())

    return repair


# --- запись в git: все коммиты и пуши юзкейсов ------------------------------------------------------
def commit(ctx, wt, message: str) -> list[str]:
    """Коммит всей правки в чекауте демона (--no-verify). → изменённые файлы ([] — коммитить нечего)."""
    return ctx.services.git.commit_all(wt, message)


def merge_commit(ctx, wt, message: str, remove=()) -> bool:
    """Коммит слияния (merge target в ветку MR): удалить `remove`, add -A, commit."""
    return ctx.services.git.merge_finish(wt, message, remove=remove)


FOREIGN_WINDOW_S = 2 * 3600


def remember_push(ctx, sha: str):
    """Коммит, который запушил демон: по ним автоправка отличает свою ветку от той, где сейчас работает
    человек или другая сессия (foreign_recent)."""
    if sha and not ctx.dry_run:
        ctx.ledger.set_state(f"pushed.{sha[:40]}", "1")


def foreign_commits(ctx, mr_id: str, window_s: float, per_page: int = 20) -> list[dict]:
    """Коммиты MR за последние window_s, которых демон не пушил (ledger pushed.<sha>) → строки API GitLab.
    Общее у «в ветке сейчас работает человек» (foreign_recent) и отчёта вмешательств (reports/interventions)."""
    import datetime as dt
    import urllib.parse as up

    gl = ctx.services.gitlab
    proj, _, iid = str(mr_id or "").rpartition("!")
    if not gl.live or not proj or not iid:
        return []
    try:
        rows = (
            gl.cli.json(
                "GET", f"/api/v4/projects/{up.quote(proj, safe='')}/merge_requests/{iid}/commits?per_page={per_page}"
            )
            or []
        )
    except Exception:  # noqa: BLE001 — не знаем — не мешаем
        return []
    now = dt.datetime.now(dt.timezone.utc)
    out = []
    for c in rows:
        try:
            at = dt.datetime.fromisoformat(str(c.get("committed_date", "")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if (now - at).total_seconds() <= window_s and not ctx.ledger.get_state(
            f"pushed.{str(c.get('id', ''))[:40]}", ""
        ):
            out.append(c)
    return out


def foreign_recent(ctx, mr: dict, window_s: int = FOREIGN_WINDOW_S) -> list[str]:
    """Недавние (window_s) коммиты MR, которых демон не пушил → [sha:автор:заголовок]. Не пусто — в ветке
    сейчас работает человек или другая сессия: автоправку не делать, отдать «к тебе». 15.11: доработка по
    ревью задачи вернула в replay!70 то, что параллельно чинили руками (/acc под флагом, #if 0)."""
    return [
        f"{str(c.get('id', ''))[:8]}:{c.get('author_name', '?')}:{str(c.get('title', ''))[:60]}"
        for c in foreign_commits(ctx, str(mr.get("id", "")), window_s)
    ]


def _new_commits(wt) -> list[str]:
    """Коммиты, которых не было в ветке до push (remote_sha..HEAD). После rebase у коммитов MR новые sha — без этого
    foreign_recent счёл бы их чужими и 2 ч не давал автоправку (ревью 09.12)."""
    base = getattr(wt, "remote_sha", "")
    if not base or not os.path.isdir(getattr(wt, "path", "") or ""):
        return []
    return _git_ok(wt.path, "rev-list", "--max-count=200", f"{base}..HEAD").split()


def _push_lease(git, wt, branch: str) -> bool:
    """push с lease; отклонён из-за коммита CI в lockfile'ах — правка поверх него и ещё раз (git.catch_up_locks)."""
    if git.push_with_lease(wt, branch):
        return True
    catch_up = getattr(git, "catch_up_locks", None)  # фейки тестов его не знают
    return bool(catch_up and catch_up(wt, branch) and git.push_with_lease(wt, branch))


def push(ctx, mr, wt, what: str = "push branch", *, ref: str = "", seen: str = "") -> bool | None:
    """acting-гейт → push с lease в ветку MR. → True запушено, False push отклонён, None — acting не пустил
    (dry). seen — ключ сессии задачи: после пуша сессия знает новый head (свой пуш — не «коммиты не от тебя»)."""
    git = ctx.services.git
    ok = ctx.effect(
        what,
        ref or mr["id"],
        lambda: _push_lease(git, wt, mr.get("branch", "")),
        audit="git.push",
        audit_target=mr["id"],
        detail=lambda ok: f"{mr.get('branch', '')}" if ok else f"{mr.get('branch', '')}: push отклонён (lease/права)",
    )
    if ok is None:
        return None
    if not ok:
        return False
    if hasattr(git, "rev_parse"):
        head = git.rev_parse(wt.path, "HEAD")
        for sha in {head, *_new_commits(wt)}:
            remember_push(ctx, sha)
        if seen:
            mark_seen(ctx, seen, mr["id"], head)
    return True


def push_branch_mr(
    ctx,
    repo: str,
    wt: str,
    branch: str,
    message: str,
    *,
    ref: str,
    mr_ref: str = "",
    mr_title: str = "",
    mr_body: str = "",
    seen: str = "",
    target: str = "",
) -> tuple[str, str]:
    """Посадка задачи (task): коммит в ветке задачи (--no-verify) → acting-гейт → push ветки (HTTPS+PAT) →
    MR в дефолтную ветку, если его ещё нет → (seen) «сессия знает head». wt — путь чекаута.
    → (итог, mr_ref): итог 'pushed' | 'dry' (acting не пустил) | 'failed' (push не удался) | 'empty' (коммита нет)."""
    before = _git(wt, "rev-parse", "HEAD").strip()
    stage_all(wt)
    _git(wt, "commit", "-q", "-m", message, "--no-verify")
    if _git(wt, "rev-parse", "HEAD").strip() == before:  # коммитить нечего — пушить и заводить MR не с чем
        return "empty", mr_ref
    gl = ctx.services.gitlab
    ok = ctx.effect(
        "push branch",
        ref,
        lambda: bool(push_branch(wt, branch, ctx.log, remote=git_authurl(gl, repo))),
        audit="git.push",
        audit_target=repo,
        detail=lambda ok: (
            f"{branch} → {_git(wt, 'rev-parse', 'HEAD').strip()[:12]}" if ok else f"{branch}: push не удался"
        ),
    )
    if ok is None:
        return "dry", mr_ref
    if not ok:
        return "failed", mr_ref
    remember_push(ctx, _git(wt, "rev-parse", "HEAD").strip())
    if not mr_ref:
        # target — ветка базового MR (цепочка задач); иначе дефолтная. Сбой создания (502/таймаут/409) — push засчитан,
        # MR создастся следующим прогоном: _checkout продолжит ветку без MR (аудит 28.11: исключение уходило наружу)
        try:
            mr_ref = gl.create_mr(repo, branch, target or gl.default_branch(repo), mr_title, mr_body) or ""
        except Exception as e:  # noqa: BLE001
            ctx.log.warn(f"{ref}: ветка {branch} запушена, MR не создан ({type(e).__name__}: {str(e)[:160]})")
            mr_ref = ""
    if mr_ref and seen:
        mark_seen(ctx, seen, mr_ref, _git(wt, "rev-parse", "HEAD").strip())
    return "pushed", mr_ref


def execute(ctx, eng, sid: str, mr: dict | None, prompt_for, tag: str, message_for=None, ns=()):
    """Работа по одному MR (правка) или на чтение (mr=None).
    prompt_for(repo|None) → текст хода (repo — каталог чекаута относительно workspace, None — без MR).
    message_for(done) → сообщение коммита. → (done, skipped, sha, pushed, sid, failed)."""
    with ExitStack() as stack:
        wt = None
        if mr is not None:
            stack.enter_context(repo_lock(lockdir(ctx), mr["project"]))
            git = ctx.services.git
            wt = git.prepared_checkout(mr["project"], mr.get("branch", "")) if git else None
            if wt is None:
                return {}, {n: "нет чекаута ветки MR" for n in ns}, "", False, sid, False
        from orchestrator.agents.shared.session import protected_check, protected_snapshot

        if wt is not None and not ctx.dry_run:  # пакет соседнего MR задачи ещё собирается — правка подождёт
            from orchestrator.agents.ci import dep_pin

            try:
                for note in dep_pin.sync(ctx, mr, wt.path):
                    ctx.log.info(f"{mr['id']}: {note}")
            except Later:
                discard(wt.path, "HEAD")
                raise
        guard = protected_snapshot(ctx) if wt is not None else None
        data, sid = turn(
            ctx,
            eng,
            prompt_for(repo_dir(ctx, wt.path) if wt is not None else None),
            sid,
            DEV if wt is not None else READER,
            tag,
        )
        if guard is not None:
            try:
                protected_check(ctx, guard, f"{tag} {mr['id']}", allow=wt.path)
            except Exception:
                discard(wt.path, "HEAD")  # свою правку тоже не несём — сначала человек
                raise
        if data is None and sid and not ctx.dry_run:  # после проверки защищённых путей — «итог сейчас»
            data, sid = finish(ctx, eng, sid, DEV if wt is not None else READER, tag)
        if data is None:
            if wt is not None and ctx.services.git.dirty(wt.path):
                discard(wt.path, "HEAD")
            return {}, {}, "", False, sid, True  # ход сорвался — не помечаем, следующий прогон повторит
        done, skipped = parse_report(data)
        pushed, sha = False, ""
        if wt is not None:
            msg = message_for(done) if message_for else "fix: address review comments"
            box = {"sid": sid}
            repair = repairer(ctx, eng, box, repo_dir(ctx, wt.path), f"{tag}-repair", mr["project"], wt.path)
            pushed, sha = land(ctx, mr, wt, bool(done), msg, repair=repair)
            sid = box["sid"]
        return done, skipped, sha, pushed, sid, False
