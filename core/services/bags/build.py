"""Сборка ПО, на которой записан бэг (паспорт): git_info из params.json, meta/versions_adas, старт сеанса,
пины пакетов из conan.lock коммита, конфиги прошивки."""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

from orchestrator.core.services.bags.names import seg_utc, zone_h
from orchestrator.core.services.vcs.repo import git as run_git

_KEY_TOPICS = (
    "navigation_api/PlanningMode",
    "navigation_api/VehicleControlsStatus",
    "node_health/NodeHealth",
    "LinuxStats",
    "PerfStats",
)


def _utc(ts: str, zone_h: float = 0.0) -> dt.datetime | None:
    """«2026_11_10_11_04_16» / «2026-11-10T14:01:10» (местное, zone_h) → UTC."""
    t = seg_utc(ts, zone_h) if re.fullmatch(r"\d{4}(?:_\d\d){5}", ts or "") else None
    if t is not None:
        return dt.datetime.fromtimestamp(t, dt.timezone.utc)
    try:
        return dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc) - dt.timedelta(
            hours=zone_h
        )
    except (ValueError, TypeError):
        return None


_CFG_RE = re.compile(r"(?i)(^|/)(config|configs|etc)/.*(da_|navigation|tinyware|control|node_run).*\.(json|cfg|ya?ml)$")
PASSPORT_PKGS = ("navigation", "appware", "adas-spec", "local_map_builder", "parking_node", "ldw")


def lock_pins(text: str, pkgs=PASSPORT_PKGS) -> dict:
    """conan.lock / conanfile → {пакет: версия@канал} для ключевых пакетов (ревизия и время — отброшены)."""
    out = {}
    for name in pkgs:
        m = re.search(rf'"{re.escape(name)}/([^"#%]+)', text or "")
        if m:
            out[name] = m.group(1)
    return out


def passport(store: "BagStore", bag: str, repo: str = "") -> str:
    """Паспорт бэга = build_info с пинами пакетов; кэш в каталоге бэга (meta бэга не меняется). Не кэшируем,
    если сборку не определить или коммита нет в локальной репе — следующий раз репа может догнать."""
    cache = store.root / bag / "passport.txt"
    if cache.exists():
        return cache.read_text()
    text = build_info(store, bag, repo)
    if "пакеты (conan.lock коммита)" in text:
        try:
            cache.write_text(text)
        except OSError:
            pass
    return text


def build_info(store: "BagStore", bag: str, repo: str = "") -> str:
    """Сборка ПО, на которой записан бэг, — с доказательствами. meta/versions_adas пишется при выгрузке
    и бывает от следующей установки; верная — записанная до начала бэга и после старта сеанса ПО
    (старт bev по имени лога в meta/logs/*/tmp_logs/redirected, имя — местное время)."""
    store.fetch(bag, [])  # params.json + meta/
    root = store.root / bag
    p = store.params(bag)
    zone = zone_h(p)
    t0 = dt.datetime.fromtimestamp(int(p["start_time"]) / 1e9, dt.timezone.utc) if p.get("start_time") else None
    t1 = dt.datetime.fromtimestamp(int(p["stop_time"]) / 1e9, dt.timezone.utc) if p.get("stop_time") else None
    hm = lambda t: t.strftime("%H:%M:%S") if t else "?"  # noqa: E731
    lines = [f"{bag}: запись {hm(t0)}–{hm(t1)} UTC"]

    starts: dict[str, set] = {}
    for f in root.glob("meta/logs/*/tmp_logs/redirected/*.log"):
        m = re.match(r"(.+?)_(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", f.stem)
        if m and (t := _utc(m.group(2), zone)):
            starts.setdefault(m.group(1), set()).add(t)
    bev = sorted(starts.get("bev", set()))
    session = max((t for t in bev if not t0 or t <= t0), default=None)
    restart = [t for t in bev if t0 and t1 and t0 < t <= t1]
    lines.append(
        f"сеанс ПО: bev стартовал {hm(session)} UTC"
        + (f"; перезапуск во время записи: {', '.join(map(hm, restart))}" if restart else "; без перезапусков")
        if session
        else "сеанс ПО: логов старта bev нет"
    )

    vers = []
    for f in sorted(root.glob("meta/versions_adas/*.json")):
        try:
            c = json.loads(f.read_text()).get("root") or {}
        except (OSError, json.JSONDecodeError):
            continue
        vers.append((_utc(f.stem), c.get("commit", ""), c.get("date", ""), c.get("message", "")))
    av = p.get("adas_version") or {}
    src = Path(av.get("source_fname") or "").stem
    if (av.get("root") or {}).get("commit") and src not in {f.stem for f in root.glob("meta/versions_adas/*.json")}:
        r = av["root"]  # снимок в params.json — на момент записи (сам файл в meta мог не сохраниться)
        vers.append((_utc(src), r.get("commit", ""), r.get("date", ""), (r.get("message") or "") + " [params.json]"))
    vers.sort(key=lambda v: v[0] or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
    pick, weak = None, None
    for t, commit, date, msg in vers:
        before = bool(t and (not t0 or t <= t0))
        in_session = bool(t and session and t >= session - dt.timedelta(minutes=5))
        lines.append(
            f"  versions_adas {hm(t)} UTC: {commit[:10]} ({date}) «{msg[:60]}»"
            + (
                "  ← до начала бэга, в текущем сеансе"
                if before and (in_session or not session)
                else (
                    "  — до старта сеанса (ПО могло смениться при перезапуске)"
                    if before
                    else "  — после начала бэга (от следующей установки)"
                )
            )
        )
        if before and (in_session or not session):
            pick = (t, commit)
        elif before:
            weak = (t, commit)
    gi = (av.get("root") or {}).get("commit", "")
    if gi:
        # params.json.adas_version — копия /atom/etc/git_info.json (apmhelper.sh кладёт её в пакет при сборке),
        # снятая рекордером на момент записи: источник правды о прошивке. meta/versions_adas — снимки на момент
        # выгрузки, бывают от следующей установки (BAG_2026_11_13_10_09_24: 12:09 после бэга 10:09)
        other = pick[1] if pick and pick[1] != gi else (weak[1] if not pick and weak and weak[1] != gi else "")
        pick = (_utc(src), gi)
        lines.append(
            f"СБОРКА: adcu_soc_sw {gi} (git_info.json на момент записи — params.json, снимок {src})"
            + (f"; meta/versions_adas до бэга называет {other[:10]} — верь git_info" if other else "")
        )
    elif pick:
        lines.append(f"СБОРКА: adcu_soc_sw {pick[1]} (versions_adas {hm(pick[0])} — до начала бэга, после старта bev)")
    elif weak:
        pick = weak
        lines.append(
            f"СБОРКА (не точно): adcu_soc_sw {weak[1]} — снимок {hm(weak[0])} до старта сеанса {hm(session)}; "
            "подтверди набором топиков и строками логов"
        )
    else:
        lines.append("СБОРКА: не определить по meta — снимков до начала бэга нет; сверяй набор топиков и строки логов")

    have = {t["topic"] for t in store.topics(bag)}
    lines.append(
        "топики: " + ", ".join(f"{k} {'есть' if any(h.endswith(k) for h in have) else 'нет'}" for k in _KEY_TOPICS)
    )
    rnc = (p.get("run_node_config_history") or [{}])[-1].get("config", {}).get("etc", {}).get("config", {})
    if rnc:
        on = sorted(k for k, v in rnc.items() if v is True)
        lines.append("ноды включены (node_run_config): " + ", ".join(on))
        da = {k: rnc[k] for k in sorted(rnc) if k == "da" or k.startswith("da_")}
        if da:  # смысл флагов зависит от сборки: da_legacy в 2.6.x — legacy-нода adcu, в 2.7 — мост navigation
            lines.append("режим DA (node_run_config): " + ", ".join(f"{k}={str(v).lower()}" for k, v in da.items()))
    if pick and repo and Path(repo, ".git").exists():
        g = lambda *a: run_git(repo, *a).stdout.strip()  # noqa: E731
        info = g("show", "-s", "--format=%cI %s", pick[1])
        if info:
            br = [b.strip() for b in g("branch", "-r", "--contains", pick[1]).splitlines()][:4]
            lines.append(f"коммит {pick[1][:10]}: {info[:90]}; ветки: {', '.join(br) or 'ни в одной (MR/ребейз)'}")
            tag = g("describe", "--tags", pick[1])
            if tag:
                lines.append(f"ближайший тег: {tag}")
            pins = lock_pins(g("show", f"{pick[1]}:conan/conan.lock") or g("show", f"{pick[1]}:conan/conanfile.py"))
            if pins:
                lines.append("пакеты (conan.lock коммита): " + ", ".join(f"{k} {v}" for k, v in pins.items()))
            # конфиги прошивки на этом коммите: blob — чтобы два паспорта сравнивались «тот же файл / другой»
            cfg = [ln.split(None, 3) for ln in g("ls-tree", "-r", pick[1]).splitlines()]
            cfg = [(c[3], c[2][:8]) for c in cfg if len(c) == 4 and _CFG_RE.search(c[3])][:15]
            if cfg:
                lines.append("конфиги DA/навигации в adcu: " + ", ".join(f"{path} @{blob}" for path, blob in cfg))
            subs = av.get("submodules") if gi else None
            addon = next(
                (
                    x.get("commit", "")
                    for x in subs or []
                    if isinstance(x, dict) and x.get("path") == "depend/atom_addon"
                ),
                "",
            )
            if addon and Path(repo, "depend/atom_addon").exists():
                ga = lambda *a: g("-C", "depend/atom_addon", *a)  # noqa: E731
                etc = [ln.split(None, 3) for ln in ga("ls-tree", "-r", addon, "addon/atom/etc").splitlines()]
                etc = [
                    (c[3].removeprefix("addon/atom/etc/"), c[2][:8])
                    for c in etc
                    if len(c) == 4 and re.search(r"\.(json|cfg|ya?ml)$", c[3])
                ]
                lines.append(
                    f"atom_addon {addon[:10]}: "
                    + (", ".join(f"{n} @{b}" for n, b in etc) or "коммита нет в локальном сабмодуле (git fetch)")
                )
        else:
            lines.append(f"коммит {pick[1][:10]} в локальной репе не найден (git_read подтянет)")
    return "\n".join(lines)
