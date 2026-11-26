"""replay.stand — стенды: сборка replay под пины пакетов/лок adcu, список, фоновое состояние сборок, чистка старого."""

from __future__ import annotations
import csv
import datetime as dt
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path
from orchestrator.services.bags import BagError, BagStore, fmt_ms, parse_time
from orchestrator.services.replay.table import (  # noqa: F401 — аналитика таблицы прогона (replay/table)
    _pick,
    _short,
    _FUNCS,
    _FORMULA,
    _split_cols,
    _resolve_col,
    _compile,
    _formulas,
    _window,
    SPAN_GAP_S,
    _over,
    _col_stats,
    _fmt_over,
    _fmt_stats,
    _on_grid,
    _fmt_diff,
)
from orchestrator.services.replay.common import RUNS, SRC, STANDS, _alive, _store  # noqa: F401


# --- стенды ------------------------------------------------------------------------------------
def _bag_pins(store: BagStore, bag: str) -> dict:
    """Пакеты сборки, на которой записан бэг (паспорт: «пакеты (conan.lock коммита): name ver@chan, …»)."""
    from orchestrator.services.bags import passport

    text = passport(store, bag)
    line = next((ln for ln in text.splitlines() if "пакеты (conan.lock коммита)" in ln), "")
    return {m.group(1): f"{m.group(1)}/{m.group(2)}" for m in re.finditer(r"([\w.+-]+) (\S+@[\w/.-]+)", line)}


def _resolve(spec: str, store: BagStore | None, bag: str) -> str:
    """«pkg/ver@chan» — как есть; «pkg@bag» — версия из сборки бэга; «pkg@mr-N» — пакет, опубликованный
    пайплайном MR (лог conan upload его последнего пайплайна)."""
    spec = spec.strip()
    name, _, how = spec.partition("@")
    if "/" in name:
        return spec
    if how == "bag":
        if not bag or store is None:
            raise BagError(f"{spec}: нужен bag")
        pins = _bag_pins(store, bag)
        if name not in pins:
            raise BagError(f"{spec}: в паспорте бэга нет {name} (есть: {', '.join(pins) or '—'})")
        return pins[name]
    m = re.fullmatch(r"mr-?(\d+)", how)
    if m:
        from orchestrator.services import facts
        from orchestrator.services.gitlab_api.live import GitlabLive

        project = facts.packages().get(name)
        if not project:
            raise BagError(f"{spec}: репо пакета {name} не знаю (fix_pipeline.packages)")
        pubs = GitlabLive().published(f"{project}!{m.group(1)}", ["publish", "cpp_publish"])
        ref = next((p["ref"] for p in pubs if p["ref"].startswith(f"{name}/")), "")
        if not ref:
            raise BagError(f"{spec}: пайплайн {project}!{m.group(1)} не опубликовал {name} (ещё идёт или упал)")
        return ref
    raise BagError(f"пин «{spec}»: нужен pkg/ver@chan, pkg@bag или pkg@mr-N")


LOCKS = STANDS / "locks"


ALIASES = {"adcu": "adas/mw/adcu/adcu_soc_sw"}


def _lock_of(spec: str) -> tuple[str, Path]:
    """«lock@<project>!N» (adcu!2830 — сокращение) → (метка с head-sha, путь к conan.lock MR на его head);
    «lock@<project>» без !N — лок головы master (стенд A для проверки MR adcu на регресс).
    Версии из лока берутся только для пакетов, которые replay вообще требует (build_with.sh --from-lock)."""
    from orchestrator.services.gitlab_api.live import GitlabLive

    ref = spec.partition("@")[2]
    m = re.fullmatch(r"([\w./-]+?)(?:!(\d+))?(?:@([0-9a-f]{7,40}))?", ref)
    if not m:
        raise BagError(f"«{spec}»: нужен lock@<project>[!N][@sha], например lock@adcu!2830 или lock@adcu")
    project = ALIASES.get(m.group(1), m.group(1))
    gl = GitlabLive()
    if m.group(3):  # закреплённый коммит (fix_check: A и B — с одного head, повтор — тот же стенд)
        sha, what = m.group(3), f"{project}@{m.group(3)[:8]}"
    elif m.group(2):
        sha = gl.mr_state(project, int(m.group(2))).get("sha") or ""
        what = f"{project}!{m.group(2)}"
    else:
        import urllib.parse as up

        br = gl.cli.json("GET", f"/api/v4/projects/{up.quote(project, safe='')}/repository/branches/master") or {}
        sha = (br.get("commit") or {}).get("id", "")
        what = f"{project}@master"
    if not sha:
        raise BagError(f"{what}: не нашёл head")
    text = ""
    for path in ("conan/conan.lock", "conan.lock"):
        text = gl.raw_file(project, path, sha) or ""
        if text:
            break
    if not text:
        raise BagError(f"{what}: conan.lock не нашёл")
    LOCKS.mkdir(parents=True, exist_ok=True)
    path = LOCKS / f"{project.replace('/', '__')}_{m.group(2) or 'master'}_{sha[:10]}.lock"
    path.write_text(text)
    return f"lock {what}@{sha[:8]}", path


def stands() -> str:
    STANDS.mkdir(parents=True, exist_ok=True)
    rows = []
    for meta in sorted(STANDS.glob("s-*.json")):
        m = json.loads(meta.read_text())
        sid = meta.stem
        state = (
            "готов"
            if (STANDS / sid / "build/Release/replay").exists()
            else "собирается" if _alive(STANDS / f"{sid}.building") else "не собран (см. лог)"
        )
        rows.append(
            f"{sid}: {', '.join(m['pins']) or 'пины replay'} — {state}; {m.get('replay') or 'replay ' + m['src'][:8]}"
        )
    return "\n".join(rows) or "стендов нет"


def _replay_ref(spec: str) -> tuple[str, str]:
    """Версия самого replay для стенда: «replay@master» (по умолчанию), «replay@!71» (ветка MR), «replay@<ветка>»,
    «replay@<sha>» → (метка, sha). Раньше версию задавал ручной checkout SRC на ветку (стенды для !2830 —
    на неслитом !71). Сеть недоступна — ошибка (не HEAD клона: стенды A/B разъезжались по версии replay)."""
    ref = spec.partition("@")[2].strip() or "master"
    branch, label = ref, f"replay@{ref}"
    if ref.startswith("!"):
        from orchestrator.services.gitlab_api.live import GitlabLive

        m = GitlabLive().get_mr(f"adas/replay{ref}") or {}
        branch = m.get("branch") or m.get("source_branch") or ""
        if not branch:
            raise BagError(f"{spec}: MR adas/replay{ref} не найден")
    if re.fullmatch(r"[0-9a-f]{7,40}", branch):
        sha = subprocess.run(
            ["git", "-C", str(SRC), "rev-parse", branch], capture_output=True, text=True
        ).stdout.strip()
    else:
        # 27.11 (ревью): в свою ссылку, не в общий FETCH_HEAD (демон и cli читали sha друг друга); fetch не прошёл —
        # ошибка, а не тихий откат на HEAD клона (B собирался на replay от 15.11, разница списывалась на MR)
        mine = f"refs/orc-replay/{re.sub(r'[^A-Za-z0-9._/-]', '-', branch)}"
        f = subprocess.run(
            ["git", "-C", str(SRC), "fetch", "-q", "origin", f"+refs/heads/{branch}:{mine}"],
            capture_output=True,
            text=True,
        )
        if f.returncode != 0:
            raise BagError(f"{spec}: fetch adas/replay {branch} не прошёл — {(f.stderr or '').strip()[-160:]}")
        sha = subprocess.run(["git", "-C", str(SRC), "rev-parse", mine], capture_output=True, text=True).stdout.strip()
    if not sha:
        raise BagError(f"{spec}: версию replay не нашёл")
    return f"{label}@{sha[:8]}", sha


def stand(pins: list[str], root=None, bag: str = "") -> str:
    """Стенд под пины: готов — его id; нет — запускает сборку в фоне (минуты–десятки минут). Версия replay —
    пин replay@… (по умолчанию master), не ручной checkout клона."""
    if not (SRC / ".git").exists():
        return f"нет клона adas/replay в {SRC}"
    store = _store(root) if root else None
    rp = [p.strip() for p in pins if p.strip().startswith("replay@")]
    rlabel, src = _replay_ref(rp[0] if rp else "replay@master")
    pins = [p for p in pins if not p.strip().startswith("replay@")]
    locks = [_lock_of(p.strip()) for p in pins if p.strip().startswith("lock@")]
    refs = sorted(_resolve(p, store, bag) for p in pins if p.strip() and not p.strip().startswith("lock@"))
    refs = [label for label, _ in locks] + refs  # метка лока — в id и в списке стендов
    sid = "s-" + hashlib.sha1((src + "|" + "|".join(refs)).encode()).hexdigest()[:10]
    what_replay = rlabel
    STANDS.mkdir(parents=True, exist_ok=True)
    d, log, pid = STANDS / sid, STANDS / f"{sid}.log", STANDS / f"{sid}.building"
    what = ", ".join(refs + [what_replay])
    # проверка «готов/собирается» и запуск сборки — под flock стенда: два stand() с одинаковыми пинами (два
    # fix_check разом) оба запускали build_with.sh в один --out (ревью 26.11)
    with open(STANDS / f"{sid}.build.lock", "w") as _lk:
        fcntl.flock(_lk, fcntl.LOCK_EX)
        if (d / "build/Release/replay").exists() and not _alive(pid):
            return f"стенд {sid} готов: {what}"
        if _alive(pid):
            tail = log.read_text(errors="replace").strip().splitlines()[-1:] if log.exists() else []
            return f"стенд {sid} собирается ({what}); последняя строка лога: {tail[0][:200] if tail else '—'}"
        if log.exists() and "REPLAY_BIN=" not in log.read_text(errors="replace") and d.exists():
            err = [
                ln
                for ln in log.read_text(errors="replace").splitlines()
                if re.search(r"error:|CMake Error|ERROR:|ConanException", ln)
            ][-5:]
            # без ошибок в логе — сборку оборвали (перезапуск контейнера убил фоновый процесс): собрать заново
            if err and not os.environ.get("ORC_REPLAY_REBUILD"):
                return f"стенд {sid} ({what}) не собрался; лог {log}:\n" + "\n".join(e[:300] for e in err)
        (STANDS / f"{sid}.json").write_text(
            json.dumps({"pins": refs, "src": src, "replay": rlabel, "started": time.time()})
        )
        if not d.exists():
            prune()  # новый стенд — повод убрать давно не нужные (место: стенды по ~300 МБ, rrd по сотням МБ)
        if (
            not d.exists()
        ):  # рабочая копия нужной версии replay; build_with.sh из неё же и существующий --out переиспользует
            subprocess.run(["git", "-C", str(SRC), "worktree", "prune"], capture_output=True)
            w = subprocess.run(
                ["git", "-C", str(SRC), "worktree", "add", "-q", "--detach", str(d), src], capture_output=True, text=True
            )
            if w.returncode != 0:
                return f"стенд {sid}: не создал рабочую копию replay {rlabel}: {w.stderr[-300:]}"
        args = ["bash", str(d / "scripts/build_with.sh"), "--out", str(d)]
        for _, path in locks[:1]:  # build_with.sh принимает один лок; --set применяются поверх него
            args += ["--from-lock", str(path)]
        for r in refs[len(locks) :]:
            args += ["--set", r]
        from orchestrator.services.vcs.heavy import wrap

        args = wrap(args)  # сборка стенда — тоже тяжёлая работа: ждёт слот (services/vcs/heavy.py)
        with open(log, "w") as f:
            p = subprocess.Popen(
                args, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True, cwd=str(d)
            )
        pid.write_text(str(p.pid))
        return f"стенд {sid} ({what}) — сборка запущена, обычно 5–20 мин; повтори replay_stand с теми же пинами"


# --- состояние фона по id (стенд s-…, задание ab-…) -------------------------------------------
# Чат запускает сборку стенда / A/B и отвечает «запущено» — итог приходит позже. agents/inbox/bg_watch по этим id
# возвращается в тред сам (24.11: оба стенда A/B navigation!426 упали через 5 мин, тред висел на «запущен»).
BG_ID = re.compile(r"\b(s-[0-9a-f]{10}|ab-[0-9a-f]{8})\b")


def _build_errors(log: Path, n: int = 6) -> list[str]:
    if not log.exists():
        return []
    lines = log.read_text(errors="replace").splitlines()
    err = [ln for ln in lines if re.search(r"error:|CMake Error|ERROR:|undefined reference", ln)]
    return [e[:300] for e in err[:n]]  # первые: последние — эхо conan о той же ошибке


def bg_state(bid: str) -> tuple[str, str]:
    """→ (running | ready | failed | gone, текст итога). gone — такого фона нет (чужой id в тексте, почищен)."""
    if bid.startswith("s-"):
        meta = STANDS / f"{bid}.json"
        if not meta.exists():
            return "gone", ""
        if _alive(STANDS / f"{bid}.building"):
            return "running", ""
        m = json.loads(meta.read_text())
        what = ", ".join(m.get("pins") or []) + (f", {m['replay']}" if m.get("replay") else "")
        if (STANDS / bid / "build/Release/replay").exists():
            return "ready", f"стенд {bid} собран ({what})"
        err = _build_errors(STANDS / f"{bid}.log")
        body = "\n".join(err) or "ошибок в логе нет — сборку оборвали (перезапуск контейнера?)"
        return "failed", f"стенд {bid} не собрался ({what}); лог {STANDS / f'{bid}.log'}:\n```\n{body}\n```"
    if bid.startswith("ab-"):
        if (RUNS / f"{bid}.txt").exists():
            text = (RUNS / f"{bid}.txt").read_text()
            return ("failed" if text.startswith("❗") else "ready"), text
        if not (RUNS / f"{bid}.json").exists():
            return "gone", ""
        if _alive(RUNS / f"{bid}.pid"):
            return "running", ""
        return "failed", f"A/B {bid}: фон завершился без итога (лог {RUNS / f'{bid}.log'})"
    return "gone", ""


# --- чистка ----------------------------------------------------------------------------------------
def _busy(sid: str) -> bool:
    """На стенде идёт прогон (держит flock .run.lock) — не удалять из-под работающего бинарника."""
    p = STANDS / f"{sid}.run.lock"
    if not p.exists():
        return False
    with open(p, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(f, fcntl.LOCK_UN)
    return False


def prune(days: float = 7.0, dry: bool = False) -> str:
    """Прогоны старше days и стенды, которыми не пользовались days (нет свежих прогонов и сборка не идёт),
    удаляются: стенд ~300 МБ, rrd прогона — сотни МБ (15.11 за день набралось 12 стендов и 2.5 ГБ rrd)."""
    import shutil

    cutoff = time.time() - days * 86400
    gone, freed = [], 0

    def size(p: Path) -> int:
        return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.exists() else 0

    def fresh(p: Path) -> float:  # свежесть каталога — по самому новому файлу (перезапись mtime каталога не меняет)
        return max([p.stat().st_mtime] + [f.stat().st_mtime for f in p.iterdir()]) if p.exists() else 0.0

    used = set()
    for run_dir in RUNS.glob("*") if RUNS.exists() else []:
        if not run_dir.is_dir():
            if run_dir.name.startswith("ab-") and run_dir.stat().st_mtime < cutoff and not dry:
                run_dir.unlink(missing_ok=True)  # итоги/логи/pid заданий A/B
            continue
        if fresh(run_dir) < cutoff:
            freed += size(run_dir)
            gone.append(run_dir.name)
            if not dry:
                shutil.rmtree(run_dir, ignore_errors=True)
        else:
            # id стенда где угодно в имени: «s-xxxxxxxxxx-2026_…», ручные «e0-loc-s-xxxxxxxxxx» (27.11, ревью)
            m = re.search(r"s-[0-9a-f]{10}", run_dir.name)
            if m:
                used.add(m.group(0))
    for meta in STANDS.glob("s-*.json"):
        sid = meta.stem
        d = STANDS / sid
        building = _alive(STANDS / f"{sid}.building") or _alive(STANDS / f"{sid}.py.building")
        if sid in used or building or meta.stat().st_mtime >= cutoff or _busy(sid):
            continue
        freed += size(d)
        gone.append(sid)
        if not dry:
            subprocess.run(["git", "-C", str(SRC), "worktree", "remove", "--force", str(d)], capture_output=True)
            shutil.rmtree(d, ignore_errors=True)
            for ext in (".json", ".log", ".building", ".run.lock", ".build.lock", ".py.log", ".py.building"):
                (STANDS / f"{sid}{ext}").unlink(missing_ok=True)
    for lk in LOCKS.glob("*.lock") if LOCKS.exists() else []:  # конан-локи стендов: по файлу на sha (27.11, ревью)
        if lk.stat().st_mtime < cutoff:
            gone.append(lk.name)
            if not dry:
                lk.unlink(missing_ok=True)
    if not dry:
        subprocess.run(["git", "-C", str(SRC), "worktree", "prune"], capture_output=True)
    return (
        f"{'удалю' if dry else 'удалено'} {len(gone)} (стендов и прогонов старше {days:g} дн.), "
        f"{freed / 2**30:.1f} ГБ" + (f": {', '.join(gone[:20])}" if gone else "")
    )
