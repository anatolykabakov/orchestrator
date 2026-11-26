"""replay.tap — tap: окно бэга через pyreplay → CSV полей сообщений любых топиков (биндинги стенда собираются в фоне)."""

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
from orchestrator.services.replay.common import LIVE, RECORDED, RUNS, STANDS, _alive, _params_tag, _store, node_flags  # noqa: F401
from orchestrator.services.replay.stand import stands  # noqa: F401
from orchestrator.services.replay.run import _prepare  # noqa: F401
from orchestrator.services.replay.results import _load  # noqa: F401


# --- tap: полные сообщения выхода нод ---------------------------------------------------------------
# CSV plotjuggler — пробы и скаляры: полоса видна в нескольких точках, отсутствие стороны — только как «строки нет».
# Tap (pyreplay + TapNode) отдаёт сообщение целиком: valid/статусы сторон, дуга (коэффициенты, start_x, length).
# Выбранные поля пишутся CSV прогона (строка = сообщение), дальше — те же replay_read/stats/diff, формулы и over.
TAP_TOPICS = (
    "LocalMap",
    "VisionLaneMarkList",
    "FusedObjectList/acc",
    "ACCPlannerState",
    "odom",
    "fused_odom",
    "localization",
    "ldw",
    "tsr",
    "tlr",
    "sea",
    "ta",
    "blis",
    "rcta",
    "ahb",
)


TAP_RUNNER = Path(__file__).with_name("tap_run.py")


DEFAULT_CALIB = "config/share/atom/calibrations/configs/15_PT-1011/calibrations"


def _pyreplay(d: Path) -> bool:
    return any((d / "build/Release/pyreplay").glob("core*.so"))


_PY_ERR = re.compile(r"\berror:|CMake Error|^ERROR:|ninja: build stopped|make(?:\[\d+\])?: \*\*\*")


def _python_build(stand_id: str) -> str:
    """Биндинги pyreplay на готовом стенде, в фоне (~2–3 мин). Два шага: conan build с build_python_bindings —
    рецепт переводит зависимости на fPIC (иначе модуль не линкуется: статическая калибровка без -fPIC); затем
    BUILD_PYTHON_BINDINGS=ON в кэше CMake явно — тулчейн conan пишет ON без FORCE, а кэш первой сборки держит OFF."""
    d, log, pid = STANDS / stand_id, STANDS / f"{stand_id}.py.log", STANDS / f"{stand_id}.py.building"
    if _alive(pid):
        return f"стенд {stand_id}: биндинги pyreplay собираются (лог {log}); повтори replay_tap через пару минут"
    if log.exists() and not _pyreplay(d):
        # 26.11 (ревью): подстрока «error» есть в каждом успешном логе (absl::strerror) — прерванная сборка (рестарт
        # контейнера) навсегда считалась упавшей. Ошибка — строки компилятора/CMake/conan; иначе пересобираем
        err = [ln for ln in log.read_text(errors="replace").splitlines() if _PY_ERR.search(ln)][-3:]
        if err:
            return f"стенд {stand_id}: биндинги pyreplay не собрались (лог {log}):\n" + "\n".join(e[:300] for e in err)
    from orchestrator.services.vcs.heavy import wrap

    cmd = (
        'conan build conan -s build_type=Release -o "&:build_python_bindings=True" --lockfile=conan/conan.lock '
        "--lockfile-partial --build=missing --deployer=atom_assets --deployer-folder=config && "
        "cmake -DBUILD_PYTHON_BINDINGS=ON build/Release && cmake --build build/Release -j8"
    )
    with open(log, "w") as f:
        # 27.11 (ревью): под .run.lock стенда (порядок как у run/tap: run.lock, затем тяжёлый слот) — сборка перелинковывает
        # replay и разворачивает config/share; без лока она шла под идущим прогоном A/B, и prune её не видел
        p = subprocess.Popen(
            ["flock", str(STANDS / f"{stand_id}.run.lock"), *wrap(["bash", "-c", cmd])],
            stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True, cwd=str(d),
        )
    pid.write_text(str(p.pid))
    return (
        f"стенд {stand_id}: собираю биндинги pyreplay для tap (2–3 мин, разово); повтори replay_tap. ❗ conan заново "
        "развернёт config/share стенда — ручные правки конфигов нод (lmb.json и т.п.) пропадут, верни их после сборки"
    )


def _tap_fields(topics: list[str], fields: str) -> dict[str, list[str]] | str:
    """«LocalMap.host_lane.left.valid, LocalMap.host_lane.left.line@20» → {топик: [пути]}; топик можно не писать,
    если он один."""
    out: dict[str, list[str]] = {t: [] for t in topics}
    for f in [x.strip() for x in fields.split(",") if x.strip()]:
        t = next((t for t in sorted(topics, key=len, reverse=True) if f.startswith(t + ".")), None)
        if t is None and len(topics) == 1:
            t, f = topics[0], topics[0] + "." + f
        if t is None:
            return f"поле «{f}»: начни с топика ({', '.join(topics)}), например {topics[0]}.<путь>"
        out[t].append(f[len(t) + 1 :])
    return out


def _tap_runner(d: Path, spec: dict, out: Path, timeout: float) -> tuple[int, str]:
    (out / "tap.json").write_text(json.dumps(spec))
    env = {**os.environ, "PYTHONPATH": f"{d / 'build/Release'}:{d / 'scripts'}"}
    with open(out / "replay.log", "w") as log:
        r = subprocess.run(
            [sys.executable, str(TAP_RUNNER), str(out / "tap.json")],
            cwd=d, stdout=subprocess.PIPE, stderr=log, stdin=subprocess.DEVNULL, text=True, env=env, timeout=timeout,
        )
    return r.returncode, r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""


def tap(
    root,
    stand_id: str,
    bag: str,
    t0: str,
    t1: str,
    topics: str,
    fields: str = "",
    live: str = "",
    lead_s: float = 5.0,
    calib: str = "",
) -> str:
    """Окно бэга через pyreplay с tap → CSV выбранных полей сообщений (id прогона для replay_read/stats/diff).
    Без fields — список путей полей топиков (что можно выбрать). DA через tap не включается (pyreplay не умеет
    --da-on-at): выход DA (ACCPlannerState) — с выключенным DA; для модулей до DA (LMB, локализация) не важно."""
    d = STANDS / stand_id
    if not (d / "build/Release/replay").exists():
        return f"стенда {stand_id} нет или не собран; есть:\n{stands()}"
    want = [t.strip() for t in topics.split(",") if t.strip()]
    bad = [t for t in want if t not in TAP_TOPICS]
    if not want or bad:
        return f"topics: {', '.join(bad) or 'пусто'} — tap умеет только: {', '.join(TAP_TOPICS)}"
    if not _pyreplay(d):
        return _python_build(stand_id)
    tmp = RUNS / f"tap-schema-{stand_id}"
    prefixes = [f.strip().rstrip("*") for f in fields.split(",") if f.strip()]
    if not fields.strip() or all(f.strip().endswith("*") for f in fields.split(",") if f.strip()):
        tmp.mkdir(parents=True, exist_ok=True)
        spec = {"topics": want, "schema_out": str(tmp / "schema.json")}
        rc, _ = _tap_runner(d, spec, tmp, 300)
        if rc != 0 or not (tmp / "schema.json").exists():
            return f"схема полей не получилась (лог {tmp / 'replay.log'})"
        sch = json.loads((tmp / "schema.json").read_text())
        lines = ["fields — пути полей через запятую (Топик.путь; [i] — элемент, без [i] — число элементов, "
                 "линия@x — y полинома на x м). Поля топиков:"]
        for t, paths in sch.items():
            if paths and prefixes:  # «LocalMap.host_lane.*» — только эта ветка
                paths = [x for x in paths if any((t + "." + x).startswith(pre) for pre in prefixes)]
            more = f" … ещё {len(paths) - 150} (сузь: fields=<Топик.ветка>.*)" if paths and len(paths) > 150 else ""
            lines.append(f"{t}: " + (", ".join(paths[:150]) + more if paths else "тип не найден / ветки нет"))
        return "\n".join(lines)
    fmap = _tap_fields(want, fields)
    if isinstance(fmap, str):
        return fmap
    mods = [m.strip() for m in live.split(",") if m.strip()]
    flags = node_flags(json.loads((d / "config/node_run_config.json").read_text()))
    if [m for m in mods if m not in LIVE and m not in flags]:
        return f"live: такой ноды в стенде нет; можно: {', '.join(sorted(set(LIVE) | set(flags)))}"
    w = _prepare(root, d, bag, t0, t1, lead_s, 2.0)
    if isinstance(w, str):
        return w
    store, zone, a, b, _topics, bag_dir, p0 = w
    calib_path = DEFAULT_CALIB
    if calib:
        found = sorted((d / "config/share/atom/calibrations/configs").glob(f"*_{calib}"))
        if not found:
            return f"калибровки машины {calib} нет"
        calib_path = str(found[0] / "calibrations")
    cfg = json.loads((d / "config/node_run_config.json").read_text())
    cfg.update(RECORDED)
    for m in mods:
        cfg.update(LIVE.get(m) or {m: True})
    rid = (f"{stand_id}-{bag[4:]}-{fmt_ms(int(a * 1000))[:8].replace(':', '')}-tap-{'+'.join(mods) or 'rec'}-"
           + _params_tag(t1, lead_s, calib, topics, fields))
    out = RUNS / rid
    out.mkdir(parents=True, exist_ok=True)
    os.utime(out)
    (out / "node_run_config.json").write_text(json.dumps(cfg, indent=2))
    start, end = max(0.0, a - lead_s - p0), b + 2.0 - p0
    spec = {
        "config": "config",
        "node_config": str(out / "node_run_config.json"),
        "calibration": calib_path,
        "bag_dir": str(bag_dir),
        "start": start,
        "end": end,
        "topics": want,
        "fields": fmap,
        "out": str(out / "out.csv"),
    }
    from orchestrator.services.vcs.heavy import slot

    lock = open(STANDS / f"{stand_id}.run.lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX)  # стенд один на прогон (run и tap делят build/Release и config)
    t_wall = time.time()
    try:
        with slot(f"replay tap {stand_id} {bag} {t0}"):
            rc, res = _tap_runner(d, spec, out, max(600, 6 * (end - start) + 120))
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    try:
        info = json.loads(res)
    except ValueError:
        tail = (out / "replay.log").read_text(errors="replace").strip().splitlines()[-5:]
        return f"❗ tap {rid}: код {rc}; лог {out / 'replay.log'}:\n" + "\n".join(x[:300] for x in tail)
    meta = {"stand": stand_id, "bag": bag, "t0": a, "t1": b, "lead": lead_s, "live": mods, "abs0": 0.0,
            "zone": zone, "rc": rc, "tap": want, "calib": calib or "PT-1011", "start_ms": _store(root).start_ms(bag),
            "pins": json.loads((STANDS / f"{stand_id}.json").read_text())["pins"]}
    (out / "run.json").write_text(json.dumps(meta))
    _, header, rows = _load(rid)
    inside = [r for r in rows if r and a <= float(r[0]) <= b]
    empty = [_short(c) for i, c in enumerate(header) if i and not any(i < len(r) and r[i] != "" for r in inside)]
    lines = [f"tap {rid}: код {rc}, {time.time() - t_wall:.0f} с; сообщений в окне {len(inside)} (строка CSV = сообщение)",
             "  по топикам (весь прогон с разгоном): " + ", ".join(f"{t} {n}" for t, n in info["counts"].items())]
    if info.get("types_missing"):
        lines.append(f"  ❗ типов нет в adas_spec Python: {', '.join(info['types_missing'])} — их поля пусты")
    if info.get("unmatched"):
        lines.append("  ❗ сообщения с топиков, не сопоставленных ни с одним из topics (не в CSV): "
                     + ", ".join(f"{k} {v}" for k, v in info["unmatched"].items()))
    if any(info.get("unparsed", {}).values()):
        lines.append("  ❗ не разобрались: " + ", ".join(f"{t} {n}" for t, n in info["unparsed"].items() if n))
    if empty:
        lines.append(f"  пусты во всём окне: {', '.join(empty)} — поле не заполнено или нет в этой версии adas-spec")
    lines.append(f"  колонки: {', '.join(_short(c) for c in header[1:])}")
    lines.append(f"  читать: replay_read / replay_stats run={rid} (маски, формулы «имя=…», over)")
    return "\n".join(lines)
