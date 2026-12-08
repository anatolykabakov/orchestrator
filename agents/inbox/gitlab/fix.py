"""Правка (dev) по fix-тредам и всё вокруг коммита: git rm --cached для .gitignore, сообщение коммита, посадка work.land."""

from __future__ import annotations

import re

from orchestrator.agents import prompts, work
from orchestrator.agents.taskctx import DEV
from orchestrator.agents.inbox.gitlab.models import FIX, HUMAN, Verdict
from orchestrator.agents.inbox.gitlab.threads import short, turn, who_where


def fix_turn(ctx, mr, verdicts: list[Verdict], repo, sid, eng=None):
    """Ход 2 (та же сессия): правки по fix → ({n: summary} addressed, {n: reason} skipped, sid)."""
    eng = eng or ctx.services.engine
    tasks = "\n".join(
        (
            f"#{v.n} [{v.thread['path']}:{v.thread.get('line', 0)}] {v.task}"
            if v.thread.get("path")
            else f"#{v.n} {v.task}"
        )
        for v in verdicts
        if v.verdict == FIX
    )
    rules, sent = prompts.rules(ctx, sid, "gitlab_comments.fix_rules", "Правила правки по ревью")
    data, sid = turn(
        ctx,
        prompts.render("gitlab_comments.fix", repo=repo, tasks=tasks, rules=rules),
        sid=sid,
        agent=DEV,
        tag="fix",
        eng=eng,
    )
    prompts.mark_sent(ctx, sid, sent)
    if not isinstance(data, dict) or not ("addressed" in data or "skipped" in data):
        return None, {}, sid  # ход кодера сорвался (таймаут, останов демона) — не «решать человеку»

    done, skipped = work.parse_report(data)
    return {n: d["summary"] for n, d in done.items()}, skipped, sid


_TASK_PATH = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w-]+\.[A-Za-z]{1,5})(?::\d+(?:-\d+)?)?(?=[\s:,;)»]|$)")


def not_in_commit(task: str, files: list) -> list[str]:
    """Файлы из задания правки, ни один из которых не изменён в коммите → их список ([] — есть хоть один или
    коммит неизвестен). Задание может назвать путь короче репо-пути — сравнение по хвосту."""
    named = list(dict.fromkeys(_TASK_PATH.findall(task or "")))
    if not files or not named:
        return []
    hit = any(f == p or f.endswith("/" + p) or p.endswith("/" + f) for p in named for f in files)
    return [] if hit else named


_RM_CACHED = re.compile(r"git rm (?:-\w+ )*--cached(?: -\w+)*\s+(?:--\s+)?`?([\w./-]+)`?")


def untrack_ignored(ctx, path: str, verdicts: list[Verdict]) -> dict[int, str]:
    """Задание «git rm --cached <файл>» (файл есть в .gitignore, но закоммичен) делает сам оркестратор: у кодера в
    песочнице git не запускается, а правкой файлов индекс не изменить (08.12 tlr!61: CMakeUserPresets.json — «запуск
    команды не одобрен» → к человеку). Только отслеживаемые и игнорируемые файлы — иначе задание остаётся кодеру.
    Кодеру — пометка, что сделано. Human-тред — команда из why (смешанный тред: остальное владельцу, с пометкой).
    → {n: что сделано}."""
    from orchestrator.services.vcs.repo import git as run_git

    if ctx.dry_run:
        return {}
    done: dict[int, str] = {}
    for v in verdicts:
        n = v.n
        if v.verdict not in (FIX, HUMAN):  # human: тред смешанный — остальное владельцу, git rm сделаю тут
            continue
        gone = []
        text = (v.task if v.verdict == FIX else v.why) or ""
        for f in dict.fromkeys(_RM_CACHED.findall(text)):
            tracked = run_git(path, "ls-files", "--error-unmatch", "--", f).returncode == 0
            ignored = run_git(path, "check-ignore", "-q", "--no-index", "--", f).returncode == 0
            if tracked and ignored and run_git(path, "rm", "-q", "--cached", "--", f).returncode == 0:
                gone.append(f)
        if gone:
            names = ", ".join(gone)
            ctx.log.info(f"фикс #{n}: git rm --cached {names} — сделал оркестратор")
            done[n] = f"убрал из репы {names} (он в .gitignore, на диске остался)"
            if v.verdict == FIX:
                v.task += (
                    f"\n(git rm --cached {names} уже сделал оркестратор — не повторяй; остальное — как в задании.)"
                )
    return done


def commit_files(path: str) -> list[str]:
    """Файлы последнего коммита в чекауте."""
    from orchestrator.services.vcs.repo import git as run_git

    return run_git(path, "diff", "--name-only", "HEAD~1", "HEAD").stdout.split()


def commit_msg(verdicts: list[Verdict], addressed) -> str:
    """Сообщение коммита правок: заголовок + пункт на тред (где, кто — что сделано). Пункт целиком (до 600
    симв.), перенос по 72: обрезка на 100 давала «процесс, о которо…» — по истории не понять, что поменялось."""
    import textwrap

    threads = {v.n: v.thread for v in verdicts}
    lines = [
        "\n".join(
            textwrap.wrap(
                f"- {who_where(threads[n])}: {short(addressed[n], 600)}",
                72,
                subsequent_indent="  ",
                break_long_words=False,
                break_on_hyphens=False,
            )
        )
        for n in sorted(addressed)
        if n in threads
    ]
    head = f"fix: review comments ({len(lines)})" if lines else "fix: address review comments"
    return head + ("\n\n" + "\n".join(lines) if lines else "")


land = work.land  # посадка правки — общая (agents/work.py)


def implement(ctx, mr, wt, verdicts, repo, sid, eng) -> tuple[dict, dict, bool, str]:
    """Правка → (addressed, skipped, кодер упал, сессия). git rm --cached для файлов из .gitignore оркестратор делает
    сам, остальные fix — ход dev. Кодер не ответил — addressed пуст, треды на правку повторит следующий прогон."""
    untracked = untrack_ignored(ctx, wt.path, verdicts)
    addressed, skipped, failed = {}, {}, False
    if any(v.verdict == FIX for v in verdicts):
        addressed, skipped, sid = fix_turn(ctx, mr, verdicts, repo, sid, eng)
        if addressed is None:
            failed, addressed = True, {}
            ctx.log.warn(f"{mr['id']}: кодер не ответил — треды на правку повторю в следующий прогон")
        for n, why in skipped.items():
            ctx.log.info(f"фикс #{n} пропущен: {why[:120]}")
    if not failed:
        for n, done in untracked.items():  # git rm --cached сделал оркестратор — пункт закрыт им
            addressed[n] = "; ".join(x for x in (done, addressed.get(n, "")) if x)
            skipped.pop(n, None)
    return addressed, skipped, failed, sid


def land_fix(ctx, mr, wt, verdicts, addressed, repo, sid, eng) -> tuple[bool, str, str, str]:
    """Посадка — work.land (пины, lock, стиль, сборка, ход починки в той же сессии, push с lease)
    → (pushed, sha, причина падения среды сборки, сессия). Среда упала — правка не виновата, повтор позже."""
    box = {"sid": sid}
    repair = work.repairer(ctx, eng, box, repo, "fix-repair", mr["project"], wt.path)
    infra_key = f"land.infra.{mr['id']}"
    if not ctx.dry_run:
        ctx.ledger.set_state(infra_key, "")  # причина красной — только этой посадки
    pushed, sha = land(ctx, mr, wt, bool(addressed), commit_msg(verdicts, addressed), repair=repair)
    env_failed = "" if pushed else ctx.ledger.get_state(infra_key, "") or ""
    return bool(pushed), sha, env_failed, box["sid"]
