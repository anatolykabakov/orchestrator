"""Ядро «здоровья ноды по требованиям»: общее для всех нод — выбор бегов, годность, скачивание, оценка требований,
снимки окон, отчёт, состояние. Что специфично для ноды — в профиле (`Node`, см. lmb.py). Архитектура —
docs/node_health.md.

Поток на бэг (`one`): годность бега (bag_fitness, общий кэш) → профиль: load (скачать топики, декодировать) →
precheck (покрытие входа) → measure (метрики + окна-интервалы) → `evaluate` (требования реестра ноды + критерии
оркестратора) → evidence (снимки кадров вокруг окон нарушенных метрик) → ledger `node_health.<нода>.<бэг>`.
Отчёт: тред «📈 Здоровье <нода> · накат …» на версию; корень — одна строка, ответы — по бегам.
"""

from __future__ import annotations

import json
import os
import time

from ....core import registry

BUILD = "сборка "  # метка бэгов не из наката (группа по коммиту прошивки)
GAP_MS = 250  # разрыв во времени между плохими кадрами больше этого рвёт окно (нет кадров на входе)
FRAME_MS = 40  # длительность кадра для длины окна (J3 ~25 Гц); профиль может задать свой

NODES: dict[str, "Node"] = {}


class Node:
    """Профиль ноды. Обязательное: name, title, load, measure, requirements. Остальное — по умолчанию.

    load(ctx, bag, motion) → data | str  — скачать и декодировать нужные топики; строка — причина пропуска бэга;
    measure(data) → {"metrics": {}, "windows": {метрика: [[t0, t1, кадров]]}, "t_start": мс, "info": str}
    requirements(ctx) → [требование в схеме реестра (lmb_requirements.json, schema 1)];
    thresholds(ctx) → {метрика: (op, limit, support_key, support_min)} — для op "parity" реестра;
    overlay(ctx) → {id требования: [check]} — критерии оркестратора (config/node_health/<name>.json);
    snapshot(data, window) → {… "suspect": bool} — кадры вокруг окна: похоже на ошибку замера / сбой входа
      (только для метрик из snapshot_metrics);
    version(ctx, sha) → версия ноды в сборке (для отчёта).
    """

    name = ""
    title = ""
    frame_ms = FRAME_MS
    snapshot_metrics: set | None = None  # окна каких метрик снимать (снимок осмыслен не для всех); None — всех
    needs_motion = True  # бег годен, только если машина ехала (LMB); функциям (SEA на стоянке) — не нужно

    def load(self, ctx, bag: str, motion: dict):
        raise NotImplementedError

    def measure(self, data) -> dict:
        raise NotImplementedError

    def requirements(self, ctx) -> list[dict]:
        return []

    def thresholds(self, ctx) -> dict:
        return {}

    def overlay(self, ctx) -> dict:
        return load_overlay(self.name)

    def snapshot(self, data, window: list) -> dict:
        return {"t0": window[0], "t1": window[1], "suspect": False}

    def version(self, ctx, sha: str) -> str:
        return ""

    def info_line(self, res: dict) -> str:
        return res.get("info", "") if isinstance(res.get("info"), str) else ""

    def describe(self, metric: str) -> str:
        """Человеческое описание метрики для отчёта ('' — имя метрики само говорит)."""
        return ""


def node(cls):
    """Декоратор профиля: регистрирует ноду в NODES."""
    inst = cls()
    NODES[inst.name] = inst
    return cls


def enabled(ctx) -> list[Node]:
    """node_health.nodes — список; не задан — LMB и функции с "enabled": true в config/node_health/fn_*.json
    (функция включается после сверки её критериев на бегах — иначе в канал уйдут непроверенные «нарушения»)."""
    names = ctx.settings.get("node_health.nodes", None) or sorted(
        n for n, nd in NODES.items() if getattr(nd, "enabled", True)
    )
    return [NODES[n] for n in names if n in NODES]


# --- ключи состояния (LMB — исторические имена, данные с 21.11) -------------------------------------------------
def k_run(n: str, bag: str) -> str:
    return f"node_health.{n}.{bag}"


def k_done(n: str) -> str:
    return "node_health_bag" if n == "lmb" else f"node_health_bag.{n}"


def k_meta(n: str, what: str) -> str:
    """thread.<версия>, agg.<версия>, last_version, prev_version."""
    if n == "lmb":
        return {"last_version": "node_health.lmb_last_version", "prev_version": "node_health.lmb_prev_version"}.get(
            what, f"node_health.{what}"
        )
    return f"node_health_meta.{n}.{what}"


def load_overlay(name: str) -> dict:
    """config/node_health/<нода>.json → {id: [check]} (поле "requirements"; служебные ключи с "_" — комментарии)."""
    p = os.path.join(os.path.dirname(__file__), "..", "..", "..", "config", "node_health", f"{name}.json")
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    return {k: v.get("checks") or [] for k, v in (d.get("requirements") or {}).items() if isinstance(v, dict)}


# --- интервалы ---------------------------------------------------------------------------------------------------
def _episodes(ts: list[int], bad: list[bool], min_ms: int, frame_ms: int = FRAME_MS) -> list[tuple[int, int]]:
    """Подряд идущие плохие кадры дольше min_ms → [(t0, t1)]. Разрыв во времени больше GAP_MS рвёт окно:
    23.11 BAG_2026_11_22_11_39_56 — ts только кадры «пара на входе», на участке без разметки их нет, и два одиночных
    кадра молчания (+24,5 с и +144,6 с) склеились в «окно 120 с»."""
    out, start, last = [], None, None
    for t, b in zip(ts, bad):
        if b and start is not None and t - last > GAP_MS:
            if last - start + frame_ms >= min_ms:
                out.append((start, last))
            start = None
        if b:
            start = t if start is None else start
            last = t
        elif start is not None:
            if last - start + frame_ms >= min_ms:
                out.append((start, last))
            start = None
    if start is not None and last - start + frame_ms >= min_ms:
        out.append((start, last))
    return out


def _windows(ts: list[int], bad: list[bool]) -> list[list[int]]:
    """Все интервалы плохих кадров (разрыв > GAP_MS рвёт) → [[t0, t1, кадров]], самые длинные первыми."""
    out, start, last, n = [], None, None, 0
    for t, b in zip(ts, bad):
        if b and start is not None and t - last > GAP_MS:
            out.append([start, last, n])
            start = None
        if b:
            start, n = (t, 0) if start is None else (start, n)
            last, n = t, n + 1
        elif start is not None:
            out.append([start, last, n])
            start = None
    if start is not None:
        out.append([start, last, n])
    return sorted(out, key=lambda w: (w[0] - w[1], w[0]))


def _span_s(frames, secs: float) -> float | None:
    """Сколько секунд бега покрывают кадры {timestamp: …} (единицы штампа — мкс или мс, по масштабу)."""
    ts = sorted(t for t in frames if isinstance(t, (int, float)))
    if len(ts) < 2 or not secs:
        return None
    d = ts[-1] - ts[0]
    return d / 1e6 if d > 1e4 * secs else d / 1e3 if d > 10 * secs else float(d)


# --- оценка требований -------------------------------------------------------------------------------------------
_NORM = {">=": "≥ {}", "<=": "≤ {}", "==": "= {}"}
UNMET = ("unmet", "unmet_model")  # статус требования в реестре: не выполнено — нарушение известно


def evaluate(reqs: list[dict], m: dict, parity: dict, overlay: dict | None = None) -> list[dict]:
    """Требование → ok / нарушено / нет данных / известно. Проверки: критерий реестра (check: dataset) и критерии
    оркестратора (overlay: для требований, которые реестр проверяет только по коду, — то, что видно по записи).
    Проверка: (метрика, статус, значение, норма, источник «реестр» | «оркестратор»)."""
    overlay = overlay or {}
    out = []
    for r in reqs:
        checks = []
        if r.get("check") == "dataset" and isinstance(r.get("criterion"), dict):
            checks += [(c, "реестр") for c in r["criterion"].get("checks") or []]
        checks += [(c, "оркестратор") for c in overlay.get(r["id"]) or []]
        if not checks:
            continue
        res = []
        for c, src in checks:
            name, op = c.get("metric"), c.get("op")
            if op == "parity":
                spec = parity.get(name)
                if not spec:
                    res.append((name, "нет порога", None, "", src))
                    continue
                op, limit, sup_key, sup_min = spec
            else:
                limit = c.get("value")
                sup_key, sup_min = (c.get("support") or ["frames", 1])[:2]
            v = m.get(name)
            if v is None and name not in m:
                res.append((name, "по записи не считается", None, "", src))
                continue
            if v is None or (m.get(sup_key) or 0) < sup_min:
                res.append((name, "мало данных", v, "", src))
                continue
            if op == ">=":
                ok = v >= limit
            elif op == "<=":
                ok = v <= limit
            elif op == "==":
                ok = v == limit
            elif op == "range":
                ok = limit[0] <= v <= limit[1]
            elif op == "rel_raw":
                ok = v <= (m.get(f"{name}_raw") or 0) + limit
            else:
                res.append((name, f"op {op}", v, "", src))
                continue
            norm = (
                f"{limit[0]}…{limit[1]}" if op == "range" else f"≤ вход + {limit}" if op == "rel_raw"
                else _NORM.get(op, "{}").format(limit)
            )
            res.append((name, "ok" if ok else "нарушено", v, norm, src))
        states = {c[1] for c in res}
        verdict = "нарушено" if "нарушено" in states else "ok" if "ok" in states else "нет данных"
        dev = r.get("deviation") or {}
        why = f"{dev.get('ticket', '')}: {dev.get('what', '')}".strip(": ") if dev else ""
        if verdict == "нарушено" and dev.get("ticket"):
            # 23.11: GEO.REQ.002 — горизонт режется константой, ADAS-50723 (свип отклонён): не новость, а принятое
            verdict = "известно"
        elif verdict == "нарушено" and r.get("status") in UNMET:
            # 23.11: реестр сам пишет «не выполнено» (TIME.002/003/004, OBS.001) — каждый бег это не новость
            verdict, why = "известно", f"в реестре: {r['status']}"
        out.append({"id": r["id"], "title": r.get("title", ""), "verdict": verdict, "checks": res, "deviation": why})
    return out


def evidence(nd: Node, data, res: dict, top: int = 3) -> dict:
    """{id требования: [снимки кадров по самым длинным окнам его нарушенных метрик]}."""
    out = {}
    for q in res.get("reqs") or []:
        if q["verdict"] not in ("нарушено", "известно"):
            continue
        snaps = []
        for c in q["checks"]:
            if c[1] == "нарушено" and (nd.snapshot_metrics is None or c[0] in nd.snapshot_metrics):
                snaps += [nd.snapshot(data, w) for w in (res.get("windows") or {}).get(c[0], [])[:top]]
        out[q["id"]] = snaps
    return out


# --- джоба -------------------------------------------------------------------------------------------------------
@registry.agent("node_health.select")
def select(ctx, _p):
    """Свежие бэги (каталог за node_health.days) × включённые ноды, ещё не измеренные; версии — по коммиту прошивки."""
    import datetime as dt

    from ....services import bag_fitness
    from ....services.bags import DEFAULT_API, catalog
    from ..ride_review import ride_versions

    today = dt.date.today()
    rows = catalog(DEFAULT_API, today - dt.timedelta(days=int(ctx.settings.get("node_health.days", 2))), today, limit=500)
    # 23.11: на выходных катали сборки не из наката (pt-1045, 4 сборки) — замера не было ни одного; все бэги
    # (node_health.all_bags) — не из наката группируются по сборке «сборка <sha>». Годность по каталогу (длина,
    # распакован, не ноутбук) — services/bag_fitness; движение по GNSS — в one(), до скачивания топиков.
    all_bags = bool(ctx.settings.get("node_health.all_bags", True))
    nodes = enabled(ctx)
    out, by_sha = [], {}
    for r in rows:
        bag = r.get("bag_name")
        todo = [n.name for n in nodes if bag and not ctx.ledger.done(k_done(n.name), bag)]
        if not todo or bag_fitness.catalog_check(r, ctx.settings):
            continue
        sha = str(r.get("adas_root_commit") or "")
        if sha not in by_sha:
            try:
                by_sha[sha] = ride_versions(ctx, bag, sha)
            except Exception as e:  # noqa: BLE001 — GitLab не ответил: наката не знаем, бэг — в следующий прогон
                ctx.log.info(f"node_health: сборка {sha[:9]} — ветки наката не прочитаны ({type(e).__name__})")
                by_sha[sha] = None
        vers = by_sha[sha]
        if vers is None:
            continue
        if not vers and all_bags:
            vers = [f"{BUILD}{sha[:9]}"]
        if vers:
            for n in todo:
                out.append({"bag": bag, "node": n, "versions": vers, "vehicle": str(r.get("vehicle") or ""), "sha": sha})
    # прогон раз в 6 ч: бэгов на ноду — node_health.per_run (LMB 1–2 мин на бэг; функции — секунды, MQTT мал)
    per, cnt, kept = int(ctx.settings.get("node_health.per_run", 8)), {}, []
    for it in out:
        cnt[it["node"]] = cnt.get(it["node"], 0) + 1
        if cnt[it["node"]] <= per:
            kept.append(it)
    ctx.log.info(f"node_health: к замеру {len(kept)} (бэг × нода: {', '.join(f'{k} {min(v, per)}' for k, v in sorted(cnt.items()))})")
    return kept


@registry.agent("node_health.one")
def one(ctx, item):
    from ....services import bag_fitness
    from ....services.bagread import env_root

    nd = NODES[item.get("node") or "lmb"]
    done = k_done(nd.name)
    why, mov = bag_fitness.motion_check(ctx.ledger, env_root(), item["bag"], ctx.settings)
    if why and not nd.needs_motion and mov:  # функции: стоянка — тоже поведение; не годен только без GNSS-ответа
        why = ""
    if why:  # стоял / нет GNSS — топики (гигабайты) не качаем
        ctx.log.info(f"node_health {nd.name} {item['bag']}: не годен — {why}")
        if not ctx.dry_run and mov:  # причина посчитана (не сбой скачивания) — больше не берём
            ctx.ledger.mark(done, item["bag"])
        return {**item, "skipped": why}
    data = nd.load(ctx, item["bag"], mov)
    if isinstance(data, str):  # нет топиков ноды / рваная запись входа
        if not ctx.dry_run:
            ctx.ledger.mark(done, item["bag"])
        return {**item, "skipped": data}
    res = nd.measure(data)
    res["motion"] = mov
    res["reqs"] = evaluate(nd.requirements(ctx), res.get("metrics") or {}, nd.thresholds(ctx), nd.overlay(ctx))
    res["evidence"] = evidence(nd, data, res)
    res.update(bag=item["bag"], node=nd.name, versions=item["versions"], vehicle=item.get("vehicle", ""), at=time.time(),
               sha=item.get("sha", ""), node_version=nd.version(ctx, item.get("sha", "")))
    if not ctx.dry_run:
        ctx.ledger.set_state(k_run(nd.name, item["bag"]), json.dumps(res, ensure_ascii=False))
        ctx.ledger.mark(done, item["bag"])
    return res


# --- отчёт -------------------------------------------------------------------------------------------------------
def _clock(ms: int) -> str:
    import datetime as dt

    return dt.datetime.fromtimestamp(ms / 1000, tz=dt.timezone.utc).strftime("%H:%M:%S")


def _win_line(ws: list, t0: int, frame_ms: int = FRAME_MS, top: int = 5) -> str:
    if not ws:
        return "интервалов нет (метрика по всему бегу)"
    total = sum((w[1] - w[0]) / 1000 + frame_ms / 1000 for w in ws)
    if all(w[0] == w[1] for w in ws):  # события (перестроение и т.п.), а не интервалы
        pts = " · ".join(f"+{(w[0] - t0) / 1000:.1f} с ({_clock(w[0])} UTC)" for w in ws[:top])
        return f"событий {len(ws)}: {pts}" + (f" · ещё {len(ws) - top}" if len(ws) > top else "")
    parts = [
        f"+{(w[0] - t0) / 1000:.1f}…+{(w[1] - t0) / 1000:.1f} с ({(w[1] - w[0]) / 1000 + frame_ms / 1000:.1f} с, {_clock(w[0])} UTC)"
        for w in ws[:top]
    ]
    more = f" · ещё {len(ws) - top}" if len(ws) > top else ""
    return f"интервалов {len(ws)}, всего {total:.1f} с: " + " · ".join(parts) + more


def bag_detail(nd: Node, r: dict) -> str:
    """Отчёт по бегу: кто, когда, что катали — затем каждое нарушенное требование: метрика против нормы и интервалы
    бега, где нарушается (23.11: «окна-нарушения» общим списком не давали понять, что к какому требованию)."""
    t0 = r.get("t_start") or 0
    mov = r.get("motion") or {}
    head = [f"**{r['bag']}**"]
    if r.get("vehicle"):
        head.append(r["vehicle"])
    if t0:
        head.append(f"{_clock(t0)} UTC")
    if mov.get("seconds"):
        head.append(f"{mov['seconds'] / 60:.0f} мин, трек {mov.get('track_m', 0) / 1000:.1f} км")
    what = [v if v.startswith(BUILD) else f"накат {v}" for v in r.get("versions") or []]
    if r.get("sha") and not any(v.startswith(BUILD) for v in r.get("versions") or []):  # «сборка X» уже есть
        what.append(f"сборка {r['sha'][:8]}")
    ver = r.get("node_version") or r.get("lmb_version")
    if ver:
        what.append(f"{nd.title} {ver}")
    if nd.name != "lmb":  # тред функций общий — в ответе видно, какая функция
        head.insert(0, f"**{nd.title}**")
    lines = [" · ".join(head) + (f"\n{' · '.join(what)}" if what else "")]
    info = nd.info_line(r)
    if info:
        lines.append(info)
    wins = r.get("windows") or {}
    bad = [q for q in r.get("reqs") or [] if q["verdict"] == "нарушено"]
    known = [q for q in r.get("reqs") or [] if q["verdict"] == "известно"]
    if not bad:
        lines.append("🟢 новых нарушений нет")
    for q in bad:
        lines.append(f"🔴 **{q['id']}** «{q['title']}»")
        for c in q["checks"]:
            if c[1] != "нарушено":
                continue
            norm = c[3] if len(c) > 3 and c[3] else ""
            src = " · критерий оркестратора" if len(c) > 4 and c[4] == "оркестратор" else ""
            desc = nd.describe(c[0])
            lines.append(f"  {desc + ' — ' if desc else ''}{c[0]} = {c[2]}" + (f" (норма {norm}{src})" if norm else ""))
            lines.append(f"  {_win_line(wins.get(c[0]) or [], t0, nd.frame_ms)}")
    for q in known:
        lines.append(f"⚪ **{q['id']}** «{q['title']}» — известное отклонение ({q.get('deviation') or 'тикет в реестре'})")
    return "\n".join(lines)


def agg_of(runs: list[dict]) -> dict:
    """По требованиям: в скольких бегах проверено (ok/нарушено) и нарушено — база динамики версий."""
    agg: dict[str, dict] = {}
    for r in runs:
        for q in r.get("reqs") or []:
            a = agg.setdefault(q["id"], {"title": q["title"], "bad": 0, "n": 0})
            if q["verdict"] in ("ok", "нарушено"):
                a["n"] += 1
                a["bad"] += q["verdict"] == "нарушено"
    return agg


def _bad(r: dict) -> list[str]:
    return [q["id"] for q in r.get("reqs") or [] if q["verdict"] == "нарушено"]


def _short(rid: str) -> str:
    return rid.split(".", 2)[-1] if rid.count(".") >= 2 else rid  # ADAS.DA.SM.REQ.131 → SM.REQ.131


def node_line(nd: Node, runs: list[dict]) -> str:
    """«ACC/DA — бегов 8: 🔴 3 (SM.REQ.131 ×3, SM.REQ.105 ×2) · 🟢 5»."""
    bad = [r for r in runs if _bad(r)]
    cnt: dict[str, int] = {}
    for r in bad:
        for rid in _bad(r):
            cnt[rid] = cnt.get(rid, 0) + 1
    reqs = ", ".join(f"{_short(k)} ×{v}" for k, v in sorted(cnt.items(), key=lambda x: -x[1])[:5])
    parts = [f"🔴 {len(bad)} ({reqs})"] if bad else []
    if len(runs) - len(bad):
        parts.append(f"🟢 {len(runs) - len(bad)}")
    return f"**{nd.title}** — бегов {len(runs)}: " + " · ".join(parts)


def vkey(version: str, r: dict) -> str:
    """Ключ треда: версия наката; сборки вне наката — одна на день (24.11: тред на каждый коммит × функцию — 20
    тредов за ночь)."""
    if not version.startswith(BUILD):
        return version
    import datetime as dt

    return BUILD + dt.datetime.fromtimestamp(r.get("at") or time.time(), tz=dt.timezone.utc).strftime("%d.%m")


def group_of(n: str) -> str:
    return "lmb" if n == "lmb" else "fn"  # функции — один общий тред


def summary(group: str, key: str, by_node: dict[str, list[dict]]) -> str:
    what = f"вне наката · {key[len(BUILD):]}" if key.startswith(BUILD) else f"накат {key}"
    title = "LMB" if group == "lmb" else "функций"
    lines = [f"📈 **Здоровье {title} · {what}** (по записи, весь бег, только отчёт; в ответах — беги с новыми 🔴)"]
    for n in sorted(by_node):
        lines.append("- " + node_line(NODES[n], by_node[n]))
    return "\n".join(lines)


def runs_of(ctx, n: str) -> list[dict]:
    out = []
    for _k, v in ctx.ledger.states(f"node_health.{n}.").items():
        try:
            out.append(json.loads(v))
        except ValueError:
            continue
    return out


@registry.agent("node_health.report")
def report(ctx, results):
    """Новые замеры → тред на (LMB | функции) × версию наката (сборки вне наката — тред на день): корень — строка
    на ноду (бегов, 🔴/🟢, какие требования), правится; ответ — только бег с новым нарушением (24.11: ответ на
    каждый чистый бег — 57 строк «🟢 новых нарушений нет» за ночь)."""
    new = [r for r in results or [] if r and r.get("reqs") is not None]
    ctx.log.info(f"node_health: измерено {len(new)}")
    mm, target = getattr(ctx.services, "mattermost", None), ctx.settings.get("notify.channel")
    if not new or ctx.dry_run or not target or not hasattr(mm, "post_thread"):
        return {"measured": len(new)}
    keys = {(group_of(r.get("node") or "lmb"), vkey(v, r)) for r in new for v in r["versions"]}
    all_runs = {n: runs_of(ctx, n) for n in {r.get("node") or "lmb" for r in new} | {n for n in NODES if group_of(n) == "fn"}}
    for group, key in sorted(keys):
        by_node = {
            n: [r for r in rs if any(vkey(v, r) == key for v in r.get("versions") or [])]
            for n, rs in all_runs.items()
            if group_of(n) == group
        }
        by_node = {n: rs for n, rs in by_node.items() if rs}
        text = summary(group, key, by_node)
        meta = k_meta("lmb" if group == "lmb" else "fn", f"thread.{key}")
        root = ctx.ledger.get_state(meta, "")
        if root and hasattr(mm, "update_post"):
            mm.update_post(root, text)
        else:
            root = mm.post_thread(target, text)
            ctx.ledger.set_state(meta, root)
        for r in new:
            n = r.get("node") or "lmb"
            if group_of(n) == group and any(vkey(v, r) == key for v in r["versions"]) and _bad(r):
                mm.post_thread(target, bag_detail(NODES[n], r), root)
    for n in {r.get("node") or "lmb" for r in new}:  # динамика версий наката
        for v in {v for r in new if (r.get("node") or "lmb") == n for v in r["versions"] if not v.startswith(BUILD)}:
            last = ctx.ledger.get_state(k_meta(n, "last_version"), "")
            if v != last:
                ctx.ledger.set_state(k_meta(n, "prev_version"), last)
                ctx.ledger.set_state(k_meta(n, "last_version"), v)
            runs = [r for r in all_runs.get(n, []) if v in (r.get("versions") or [])]
            ctx.ledger.set_state(k_meta(n, f"agg.{v}"), json.dumps(agg_of(runs), ensure_ascii=False))
    return {"measured": len(new)}
