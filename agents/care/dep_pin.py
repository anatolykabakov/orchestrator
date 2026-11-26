"""dep_pin — правка задачи пинит пакет, чья stable-версия ещё не выпущена, а MR этого пакета в той же задаче уже есть.

26.11 ADAS-55566: шаг adcu ставил `rc/1.0.0@atom/stable`, тега v1.0.0 нет — lock не собрался, правка откатилась, хотя
пайплайн rc!1 уже опубликовал `rc/…@atom/mr-1`. Теперь до сборки: stable-пин на невыпущенную версию пакета (нет
публикации пайплайном тега) → пин на сборку MR пакета из той же задачи (тикет в заголовке/ветке). На stable его потом
переводит bump_deps (MR пакета влит и тег выпущен). Сборки MR ещё нет — шаг ждёт (пререквизит build в open_items) и
продолжается задачей, когда пакет опубликован.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from ...services.bump import pins, replace_pin, split_ref
from ...services.facts import packages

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


def unreleased(ctx, wt: str) -> list[Unreleased]:
    """Stable-пины conanfile рабочего дерева на версии, которых пайплайн тега ещё не опубликовал."""
    out = []
    for rel in CONANFILES:
        path = os.path.join(wt, rel)
        if not os.path.isfile(path):
            continue
        gl = ctx.services.gitlab
        text = open(path, encoding="utf-8").read()
        for name, project in packages().items():
            for ver, chan in pins(text, name):
                if not chan.endswith("/stable") or ver.startswith("["):  # диапазон версий — не пин, его решает conan
                    continue
                pub = gl.tag_published(project, f"v{ver}", _names(ctx)) if hasattr(gl, "tag_published") else {}
                if (pub or {}).get("status") != "success":
                    out.append(Unreleased(name, ver, chan, project, path))
        break
    return out


def source_mr(ctx, key: str, project: str) -> str:
    """Мой открытый MR пакета по задаче (ключ тикета в заголовке или ветке) → id или ''."""
    for m in ctx.services.gitlab.open_mrs([project]) or []:
        if m.get("project") == project and key in f"{m.get('title', '')} {m.get('branch', '')}":
            return m["id"]
    return ""


def mr_build(ctx, mr_id: str, name: str) -> str:
    """Ссылка на сборку пакета, опубликованную последним пайплайном MR (`rc/0.0.0-3-gabc@atom/mr-1`) или ''."""
    refs = [p["ref"] for p in ctx.services.gitlab.published(mr_id, _names(ctx)) or [] if p.get("ref")]
    refs = [r for r in refs if split_ref(r)[0] == name]
    return refs[-1] if refs else ""


def repin(ctx, key: str, wt: str) -> tuple[list[str], list[tuple[Unreleased, str]]]:
    """Невыпущенные stable-пины → на сборку MR пакета задачи. → (заметки о перепиновке, [(ждём, MR или '')])."""
    notes, waiting = [], []
    for u in unreleased(ctx, wt):
        mr = source_mr(ctx, key, u.project)
        ref = mr_build(ctx, mr, u.name) if mr else ""
        if not ref:
            waiting.append((u, mr))
            continue
        _, ver, chan = split_ref(ref)
        text = open(u.path, encoding="utf-8").read()
        with open(u.path, "w", encoding="utf-8") as f:
            f.write(replace_pin(text, u.name, u.ver, u.chan, ver, chan))
        notes.append(
            f"{u.name}/{u.ver}@{u.chan} ещё не выпущен — пин на сборку {mr} ({u.name}/{ver}@{chan}); на stable "
            "переведётся после мержа и тега"
        )
    return notes, waiting
