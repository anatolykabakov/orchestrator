"""Правка (dev) по fix-тредам и всё вокруг коммита: git rm --cached для .gitignore, сообщение коммита, посадка work.land."""

from __future__ import annotations

import re

from orchestrator.agents import prompts, work
from orchestrator.agents.taskctx import DEV
from orchestrator.agents.inbox.gitlab.models import FIX, HUMAN
from orchestrator.agents.inbox.gitlab.threads import short, turn, who_where


def fix_turn(ctx, mr, threads, verdicts, repo, sid, eng=None):
    eng = eng or ctx.services.engine
    """Ход 2 (та же сессия): правки по fix → ({n: summary} addressed, {n: reason} skipped, sid)."""
    tasks = "\n".join(
        f"#{n} [{t['path']}:{t.get('line', 0)}] {v['task']}" if t.get("path") else f"#{n} {v['task']}"
        for n, (t, v) in enumerate(zip(threads, verdicts), 1)
        if v["verdict"] == FIX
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


def untrack_ignored(ctx, path: str, verdicts: list[dict]) -> dict[int, str]:
    """Задание «git rm --cached <файл>» (файл есть в .gitignore, но закоммичен) делает сам оркестратор: у кодера в
    песочнице git не запускается, а правкой файлов индекс не изменить (08.12 tlr!61: CMakeUserPresets.json — «запуск
    команды не одобрен» → к человеку). Только отслеживаемые и игнорируемые файлы — иначе задание остаётся кодеру.
    Кодеру — пометка, что сделано. Human-тред — команда из why (смешанный тред: остальное владельцу, с пометкой).
    → {n: что сделано}."""
    from orchestrator.services.vcs.repo import git as run_git

    if ctx.dry_run:
        return {}
    done: dict[int, str] = {}
    for n, v in enumerate(verdicts, 1):
        if v["verdict"] not in (FIX, HUMAN):  # human: тред смешанный — остальное владельцу, git rm сделаю тут
            continue
        gone = []
        text = (v.get("task") if v["verdict"] == FIX else v.get("why")) or ""
        for f in dict.fromkeys(_RM_CACHED.findall(text)):
            tracked = run_git(path, "ls-files", "--error-unmatch", "--", f).returncode == 0
            ignored = run_git(path, "check-ignore", "-q", "--no-index", "--", f).returncode == 0
            if tracked and ignored and run_git(path, "rm", "-q", "--cached", "--", f).returncode == 0:
                gone.append(f)
        if gone:
            names = ", ".join(gone)
            ctx.log.info(f"фикс #{n}: git rm --cached {names} — сделал оркестратор")
            done[n] = f"убрал из репы {names} (он в .gitignore, на диске остался)"
            if v["verdict"] == FIX:
                v[
                    "task"
                ] += f"\n(git rm --cached {names} уже сделал оркестратор — не повторяй; остальное — как в задании.)"
    return done


def commit_files(path: str) -> list[str]:
    """Файлы последнего коммита в чекауте."""
    from orchestrator.services.vcs.repo import git as run_git

    return run_git(path, "diff", "--name-only", "HEAD~1", "HEAD").stdout.split()


def commit_msg(threads, addressed) -> str:
    """Сообщение коммита правок: заголовок + пункт на тред (где, кто — что сделано). Пункт целиком (до 600
    симв.), перенос по 72: обрезка на 100 давала «процесс, о которо…» — по истории не понять, что поменялось."""
    import textwrap

    lines = [
        "\n".join(
            textwrap.wrap(
                f"- {who_where(threads[n - 1])}: {short(addressed[n], 600)}",
                72,
                subsequent_indent="  ",
                break_long_words=False,
                break_on_hyphens=False,
            )
        )
        for n in sorted(addressed)
        if 0 < n <= len(threads)
    ]
    head = f"fix: review comments ({len(lines)})" if lines else "fix: address review comments"
    return head + ("\n\n" + "\n".join(lines) if lines else "")


land = work.land  # посадка правки — общая (agents/work.py)
