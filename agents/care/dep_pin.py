"""dep_pin — правка задачи пинит пакет, чья stable-версия ещё не выпущена, а MR этого пакета в той же задаче уже есть.

26.11 ADAS-55566: шаг adcu ставил `rc/1.0.0@atom/stable`, тега v1.0.0 нет — lock не собрался, правка откатилась, хотя
пайплайн rc!1 уже опубликовал `rc/…@atom/mr-1`. Теперь до сборки: stable-пин на невыпущенную версию пакета (нет
публикации пайплайном тега) → пин на сборку MR пакета из той же задачи (тикет в заголовке/ветке). На stable его потом
переводит bump_deps (MR пакета влит и тег выпущен). Сборки MR ещё нет — шаг ждёт (пререквизит build в open_items) и
продолжается задачей, когда пакет опубликован.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass

from orchestrator.services.conan.bump import pins, replace_pin, split_ref
from orchestrator.services.facts import packages

CONANFILES = ("conan/conanfile.py", "conanfile.py")


@dataclass
class Unreleased:
    name: str
    ver: str
    chan: str
    project: str
    path: str  # conanfile в рабочем дереве


def _names(ctx) -> list[str]:
    return ctx.settings.get("fix_pipeline.publish_jobs", ["publish", "cpp_publish"]) or []


def _released(gl, project: str, ver: str, names) -> bool:
    """Версия выпущена: есть тег (v<ver> или <ver>) или пайплайн тега её опубликовал. Только по пайплайну нельзя:
    у старых тегов пайплайны удалены по сроку — 26.11 ldw 0.2.1, tsr 2.3.6 и ещё шесть выпущенных сочлись невыпущенными."""
    if hasattr(gl, "has_tag") and (gl.has_tag(project, f"v{ver}") or gl.has_tag(project, ver)):
        return True
    pub = gl.tag_published(project, f"v{ver}", names) if hasattr(gl, "tag_published") else {}
    return (pub or {}).get("status") == "success"


def _head_text(wt: str, rel: str) -> str:
    r = subprocess.run(["git", "-C", wt, "show", f"HEAD:{rel}"], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def unreleased(ctx, wt: str) -> list[Unreleased]:
    """Stable-пины, которые ЭТА правка поставила или поменяла (относительно HEAD), на ещё не выпущенные версии.
    Пины, что уже стояли, не наши: 26.11 ADAS-55566 — вся линейка adcu (ldw, LMB, tsr…) ушла «ждать сборку»."""
    out = []
    for rel in CONANFILES:
        path = os.path.join(wt, rel)
        if not os.path.isfile(path):
            continue
        gl = ctx.services.gitlab
        with open(path, encoding="utf-8") as f:
            text = f.read()
        head = _head_text(wt, rel)
        for name, project in packages().items():
            before = set(pins(head, name))
            for ver, chan in pins(text, name):
                if (ver, chan) in before or not chan.endswith("/stable") or ver.startswith("["):  # [..] — диапазон
                    continue
                if not _released(gl, project, ver, _names(ctx)):
                    out.append(Unreleased(name, ver, chan, project, path))
        break
    return out


def source_mr(ctx, key: str, project: str) -> str:
    """Мой открытый MR пакета по задаче (ключ тикета в заголовке или ветке) → id или ''."""
    gl = ctx.services.gitlab
    for m in (gl.open_mrs([project]) if hasattr(gl, "open_mrs") else None) or []:
        if m.get("project") == project and re.search(rf"(?<![\w-]){re.escape(key)}(?!\d)",
                                                      f"{m.get('title', '')} {m.get('branch', '')}"):
            return m["id"]
    return ""


def mr_build(ctx, mr_id: str, name: str) -> str:
    """Ссылка на сборку пакета, опубликованную последним пайплайном MR (`rc/0.0.0-3-gabc@atom/mr-1`) или ''."""
    refs = [p["ref"] for p in ctx.services.gitlab.published(mr_id, _names(ctx)) or [] if p.get("ref")]
    refs = [r for r in refs if split_ref(r)[0] == name]
    return refs[-1] if refs else ""


_WAIT = re.compile(r"мерж|тег|выпуск|релиз|опубликов|публикац", re.I)


def task_packages(ctx, unit: str, text: str) -> list[tuple[str, str, str]]:
    """Ожидание из needs/пункта («ждём мержа MR шага 1 и тега v1.0.0 → rc/1.0.0@atom/stable») про пакет, у которого
    есть мой открытый MR этой задачи → [(пакет, проект, MR)]. Не про мерж/тег/выпуск — пусто."""
    text = text or ""
    out = []
    for name, project in packages().items():
        stable = re.search(rf"(?<![\w-]){re.escape(name)}/[\w.+-]+@[\w]+/stable", text)  # «пин rc/1.0.0@atom/stable»
        mention = re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text, re.I)
        if stable or (mention and _WAIT.search(text)):
            mr = source_mr(ctx, unit, project)
            if mr:
                out.append((name, project, mr))
    return out


def built_dependency(ctx, unit: str, text: str) -> str:
    # 26.11 (ревью): «ждём ответа Ивана по формату rc, потом мерж» закрывалось сборкой — только stable-пин пакета
    if not re.search(r"[\w.-]+/[\w.+-]+@[\w]+/stable", text or ""):
        return ""
    return _built_dependency(ctx, unit, text)


def _built_dependency(ctx, unit: str, text: str) -> str:
    """Ожидание про пакет MR задачи, а сборка этого MR уже опубликована → «сборка …» (можно продолжать с пином на неё);
    иначе ''. 26.11 ADAS-55566: «ждём мержа и тега» — пункт manual, его закрывала только команда, хотя пин на
    сборку rc!1 уже был возможен."""
    for name, _project, mr in task_packages(ctx, unit, text):
        built = mr_build(ctx, mr, name)
        if built:
            return f"сборка {built} опубликована — продолжаю с пином на неё"
    return ""


def repin(ctx, key: str, wt: str, fresh=()) -> tuple[list[str], list[tuple[Unreleased, str]]]:
    """Невыпущенные stable-пины → на сборку MR пакета задачи. → (заметки о перепиновке, [(ждём, MR или '')]).
    fresh — проекты, запушенные в этом же прогоне: их найденная сборка — со старого head, ждём новую."""
    notes, waiting = [], []
    for u in unreleased(ctx, wt):
        mr = source_mr(ctx, key, u.project)
        if not mr:
            continue  # пакета нет среди MR задачи — не наш: решает обычная сборка (land_check)
        ref = "" if u.project in fresh else mr_build(ctx, mr, u.name)
        if not ref:
            waiting.append((u, mr))
            continue
        _, ver, chan = split_ref(ref)
        with open(u.path, encoding="utf-8") as f:
            text = f.read()
        with open(u.path, "w", encoding="utf-8") as f:
            f.write(replace_pin(text, u.name, u.ver, u.chan, ver, chan))
        notes.append(
            f"{u.name}/{u.ver}@{u.chan} ещё не выпущен — пин на сборку {mr} ({u.name}/{ver}@{chan}); на stable "
            "переведётся после мержа и тега"
        )
    return notes, waiting
