"""dep_pin — правка задачи пинит пакет, чья stable-версия ещё не выпущена, а MR этого пакета в той же задаче уже есть.

26.11 ADAS-55566: шаг adcu ставил `rc/1.0.0@atom/stable`, тега v1.0.0 нет — lock не собрался, правка откатилась, хотя
пайплайн rc!1 уже опубликовал `rc/…@atom/mr-1`. Теперь до сборки: stable-пин на невыпущенную версию пакета (нет
публикации пайплайном тега) → пин на сборку MR пакета из той же задачи (тикет в заголовке/ветке). На stable его потом
переводит bump_deps (MR пакета влит и тег выпущен). Сборки MR ещё нет — шаг ждёт (пререквизит build в open_items) и
продолжается задачей, когда пакет опубликован.

07.12 adcu!3047: пин стоял на сборке tsr!82 ДО правки в tsr (`tsr/2.4.0-5-g80955d8@atom/mr-82`), правка adcu под новый
tsr собиралась против старого — тест красный, к человеку. Теперь и пин на сборку MR пакета задачи, собранную не с
head этого MR, переводится на сборку head (mr_pins); её ещё нет — задание ждёт (Later), а не правит вслепую.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from orchestrator.core.services.conan.bump import build_sha, from_head, pins, replace_pin, split_ref
from orchestrator.core.services.facts import packages
from orchestrator.core.errors import Later
from orchestrator.core.services.vcs.repo import git as run_git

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
    у старых тегов пайплайны удалены по сроку — 26.11 ldw 0.2.1, tsr 2.3.6 и ещё шесть выпущенных сочлись невыпущенными.
    """
    if gl.has_tag(project, f"v{ver}") or gl.has_tag(project, ver):
        return True
    pub = gl.tag_published(project, f"v{ver}", names)
    return (pub or {}).get("status") == "success"


def _head_text(wt: str, rel: str) -> str:
    r = run_git(wt, "show", f"HEAD:{rel}")
    return r.stdout if r.returncode == 0 else ""


def unreleased(ctx, wt: str) -> list[Unreleased]:
    """Stable-пины, которые ЭТА правка поставила или поменяла (относительно HEAD), на ещё не выпущенные версии.
    Пины, что уже стояли, не наши: 26.11 ADAS-55566 — вся линейка adcu (ldw, LMB, tsr…) ушла «ждать сборку»."""
    rel = _conanfile(wt)
    if not rel:
        return []
    path, gl, out = os.path.join(wt, rel), ctx.services.gitlab, []
    text, head = _read(path), _head_text(wt, rel)
    for name, project in packages().items():
        before = set(pins(head, name))
        for ver, chan in pins(text, name):
            if (ver, chan) in before or not chan.endswith("/stable") or ver.startswith("["):  # [..] — диапазон
                continue
            if not _released(gl, project, ver, _names(ctx)):
                out.append(Unreleased(name, ver, chan, project, path))
    return out


def _conanfile(wt: str) -> str:
    return next((rel for rel in CONANFILES if os.path.isfile(os.path.join(wt, rel))), "")


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


_MR_CHAN = re.compile(r"^\w+/mr-(\d+)$")


def mr_pins(ctx, key: str, wt: str) -> list[tuple[Unreleased, str, str]]:
    """Пины на сборку MR пакета этой задачи (`tsr/…-g80955d8@atom/mr-82`), собранную не с head MR →
    [(пин, MR, сборка head или '' — ещё не опубликована)]."""
    rel = _conanfile(wt)
    if not (rel and key):
        return []
    path, out = os.path.join(wt, rel), []
    text = _read(path)
    for name, project in packages().items():
        for ver, chan in pins(text, name):
            m = _MR_CHAN.match(chan)
            if not (m and build_sha(ver)):
                continue
            mr = _task_mr(ctx, key, project)
            head = (mr or {}).get("sha") or ""
            if not head or mr["id"].rsplit("!", 1)[-1] != m.group(1) or from_head(ver, head):
                continue  # не MR задачи или пин уже на сборке head
            out.append((Unreleased(name, ver, chan, project, path), mr["id"], head_build(ctx, mr["id"], head, name)))
    return out


def head_built(ctx, key: str, project: str, name: str) -> str:
    """Сборка пакета name с текущего head моего MR задачи (или '' — MR нет / сборки с head ещё нет)."""
    mr = _task_mr(ctx, key, project) or {}
    head = mr.get("sha") or ""
    return head_build(ctx, mr["id"], head, name) if head else ""


def _task_mr(ctx, key: str, project: str) -> dict | None:
    """Мой открытый MR пакета по задаче (ключ тикета в заголовке или ветке)."""
    for m in ctx.services.gitlab.open_mrs([project]) or []:
        if m.get("project") == project and re.search(
            rf"(?<![\w-]){re.escape(key)}(?!\d)", f"{m.get('title', '')} {m.get('branch', '')}"
        ):
            return m
    return None


def source_mr(ctx, key: str, project: str) -> str:
    return (_task_mr(ctx, key, project) or {}).get("id", "")


def published(ctx, mr_id: str, sha: str = "") -> list[dict]:
    """Публикации последнего пайплайна MR (из лога conan upload) — одно место для dep_pin и bump_deps.
    С head sha — кэш в ledger: лог читается раз на head."""
    import json

    key = f"bump.pub.{mr_id}@{sha[:12]}"
    cached = ctx.ledger.get_state(key, "") if sha and hasattr(ctx.ledger, "get_state") else ""
    if cached:
        return json.loads(cached)
    pubs = ctx.services.gitlab.published(mr_id, _names(ctx)) or []
    # кэш — только сборки с этого head: сразу после push «последний пайплайн» ещё старый, и его сборка под ключом
    # нового head держалась бы до следующего push
    if sha and not ctx.dry_run and any(from_head(split_ref(p.get("ref", ""))[1], sha) for p in pubs):
        ctx.ledger.set_state(key, json.dumps(pubs))
    return pubs


def mr_build(ctx, mr_id: str, name: str, sha: str = "") -> str:
    """Ссылка на сборку пакета, опубликованную последним пайплайном MR (`rc/0.0.0-3-gabc@atom/mr-1`) или ''."""
    refs = [p["ref"] for p in published(ctx, mr_id, sha) if p.get("ref")]
    refs = [r for r in refs if split_ref(r)[0] == name]
    return refs[-1] if refs else ""


def head_build(ctx, mr_id: str, head: str, name: str) -> str:
    """Сборка пакета name, опубликованная с head MR (`…-g<head>@atom/mr-N`), или '' — ещё не вышла."""
    ref = mr_build(ctx, mr_id, name, head)
    return ref if ref and from_head(split_ref(ref)[1], head) else ""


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
        _set_pin(u, ref)
        notes.append(
            f"{u.name}/{u.ver}@{u.chan} ещё не выпущен — пин на сборку {mr} ({ref}); на stable "
            "переведётся после мержа и тега"
        )
    for u, mr, ref in mr_pins(ctx, key, wt):
        if not ref or u.project in fresh:
            waiting.append((u, mr))
            continue
        _set_pin(u, ref)
        notes.append(f"{u.name}: пин на сборку head {mr} ({ref}) вместо {u.ver}")
    return notes, waiting


def _set_pin(u: Unreleased, ref: str) -> None:
    _, ver, chan = split_ref(ref)
    text = _read(u.path)
    with open(u.path, "w", encoding="utf-8") as f:
        f.write(replace_pin(text, u.name, u.ver, u.chan, ver, chan))


def sync(ctx, mr: dict, wt: str) -> list[str]:
    """Пины пакетов задачи — единственное место, где их двигает правка MR задачи (до хода кодера и перед сборкой):
    невыпущенный stable и сборка не с head MR пакета → на сборку head (repin). → заметки; сборки head ещё нет —
    Later (очередь отложит задание: правка против старой сборки — красная сборка и к человеку). Сбой GitLab —
    как есть (сборка решит)."""
    from orchestrator.agents.shared.session import parent_ticket

    key = parent_ticket(mr)
    if not key:
        return []
    try:
        notes, waiting = repin(ctx, key, wt)
    except Exception as e:  # noqa: BLE001
        ctx.log.warn(f"{mr['id']}: перепин пакетов не проверен ({type(e).__name__}: {e}) — как есть")
        return []
    if waiting:
        raise Later("ждём сборку head: " + ", ".join(f"{u.name} в {src or u.project}" for u, src in waiting))
    return notes
