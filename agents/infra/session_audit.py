"""session_audit — внешний аудит сессий моделей: где контекст потрачен впустую.

21.11 ADAS-55323 (AW-миграция GNSS): сессия набрала ~500 тыс. знаков и сжалась (compaction) ровно перед ходом,
где надо было понять ошибку сборки. Внутри: каталог инструментов 8 раз (57 тыс.), AGENTS.md appware дважды
(35 тыс.), скилл шаблонов пакета на ступени, где он не нужен (49 тыс.), один git_read на 59 тыс., паспорт ноды
в промпте дважды. Модель этого не видит — смотрит код: экспорт сессии → счёт по источникам → находки с
рекомендацией. Метрика — в ledger (`audit.session.<sid>`), находки — строкой в канал (раз на сессию и набор).

Запуск руками: python3 -m orchestrator.agents.infra.session_audit <sid> [<sid> …]
"""

from __future__ import annotations

import collections
import hashlib
import json
import re
import sys
import time

from orchestrator.core import ForEach, Produce, registry

DEFAULTS = {
    "total_chars": 250_000,  # больше — «перегружено» (qwen ~128k токенов ≈ 400 тыс. знаков с ответами)
    "tool_output_chars": 20_000,  # один вызов инструмента
    "skill_chars": 20_000,  # один скилл
    "catalog_share": 0.25,  # доля каталогов инструментов в контексте
    "reread_chars": 10_000,
    "model_share": 0.35,  # доля рассуждений/ответов модели в контексте  # один файл прочитан повторно — сколько знаков потрачено
    "days": 2,  # какие сессии смотреть (обновлённые за N дней)
}


def _limits(ctx) -> dict:
    return {**DEFAULTS, **(ctx.settings.get("session_audit") or {})} if ctx else dict(DEFAULTS)


def _text(x: dict) -> str:
    t = x.get("text")
    if t is None:
        t = "".join(p.get("text", "") for p in (x.get("parts") or []) if isinstance(p, dict))
    return t or ""


def _tool_out(st: dict) -> str:
    return "".join(p.get("text", "") for p in (st.get("content") or []) if isinstance(p, dict)) or str(
        st.get("output") or ""
    )


def _key_of(inp: dict) -> str:
    for k in ("filePath", "path", "id", "name", "pattern"):
        if inp.get(k):
            return str(inp[k])
    code = str(inp.get("code") or inp.get("command") or "")
    m = re.search(r"tools\.(\w+)\.(\w+)", code)
    return f"{m.group(1)}.{m.group(2)}" if m else code[:60]


_LINE_NO = re.compile(r"^\s*(\d+): ", re.M)


def _shown_lines(out: str) -> set[int]:
    """Номера строк, которые read реально показал (формат «N: текст»); обрезанный ответ — только показанные."""
    return {int(n) for n in _LINE_NO.findall(out)}


class _Rereads:
    """Сколько знаков read отдал повторно: по пересечению показанных строк, а не по пути.

    26.11 (проверка ревью сессий 25.11): счёт по пути записывал «впустую» дочитывание после обрезки (read с
    offset дальше) и чтения разных участков большого файла — в 55526 «~69 тыс. впустую» при нуле одинаковых
    ответов. Правка файла (edit/write) сбрасывает показанное — перечитать после своей правки законно."""

    def __init__(self):
        self.lines: dict[str, set[int]] = collections.defaultdict(set)
        self.sigs: dict[str, set[str]] = collections.defaultdict(set)
        self.wasted = collections.Counter()

    def read(self, key: str, inp: dict, out: str) -> None:
        shown = _shown_lines(out)
        if shown:
            again = shown & self.lines[key]
            if again:
                self.wasted[key] += len(out) * len(again) // len(shown)
            self.lines[key] |= shown
            return
        sig = f"{inp.get('offset')}:{inp.get('limit')}"  # без номеров строк — повтор только тот же вызов
        if sig in self.sigs[key]:
            self.wasted[key] += len(out)
        self.sigs[key].add(sig)

    def changed(self, key: str) -> None:
        self.lines.pop(key, None)
        self.sigs.pop(key, None)


def measure(export: dict) -> dict:
    """Экспорт сессии opencode → метрики: знаки по источникам, крупнейшие вызовы, повторы, сжатия."""
    msgs = export.get("messages") or []
    by = collections.Counter()
    calls = []
    skills = []
    synthetic = collections.Counter()
    rereads = _Rereads()
    catalogs = 0
    turns = compactions = 0
    cum = collections.Counter()  # всё за сессию (by — то, что сейчас в окне модели)
    peak = collections.Counter()  # самый большой отрезок окна между сжатиями
    turn_think = 0
    for x in msgs:
        t = x.get("type")
        if t == "user":
            turns += 1
            # 22.11: preserve_thinking=false — рассуждения прошлых ходов сервер модели в окно не кладёт
            by["рассуждения модели"] -= turn_think
            turn_think = 0
            by["промпты"] += len(_text(x))
        elif t == "system":
            n = len(_text(x))
            by["каталог инструментов" if "tool catalog" in _text(x)[:200] else "system"] += n
            catalogs += "tool catalog" in _text(x)[:200]
        elif t == "synthetic":
            body = _text(x)
            by["подставлено автоматически (AGENTS.md…)"] += len(body)
            synthetic[body.splitlines()[0][:120] if body else "?"] += 1
        elif t == "compaction":
            compactions += 1
            cum.update(by)
            if sum(v for v in by.values() if v > 0) > sum(peak.values()):
                peak = collections.Counter({k: v for k, v in by.items() if v > 0})
            by = collections.Counter()  # после сжатия в окне — сводка и то, что после неё
            turn_think = 0
        elif t == "assistant":
            for c in x.get("content") or []:
                if c.get("type") == "tool":
                    st = c.get("state") or {}
                    out = _tool_out(st)
                    inp = st.get("input") or {}
                    name, key = c.get("name", "?"), _key_of(inp)
                    if name == "skill":
                        skills.append((key, len(out)))
                        by["скиллы"] += len(out)
                    else:
                        by[f"инструмент {name}"] += len(out)
                    calls.append((len(out), name, key))
                    if name == "read":
                        rereads.read(key, inp, out)
                    elif name in ("edit", "write", "multiedit", "patch"):
                        rereads.changed(key)
                elif c.get("type") == "reasoning":
                    n = len(c.get("text") or "")
                    by["рассуждения модели"] += n
                    cum["рассуждения модели (всего)"] += n
                    turn_think += n
                elif c.get("type") == "text":
                    by["ответы модели"] += len(c.get("text") or "")
    cum.update(by)
    by = collections.Counter({k: v for k, v in by.items() if v > 0})
    if sum(peak.values()) > sum(by.values()):
        by = peak
    total = sum(by.values())
    written = cum["рассуждения модели (всего)"]
    reread = {k: n for k, n in rereads.wasted.items() if n}
    return {
        "total": total,
        "by": dict(by.most_common()),
        "think_all": written,
        # 26.11: всё, что прошло через сессию, с ВСЕМИ рассуждениями — раньше рассуждения прошлых ходов (их нет в окне)
        # были в числителе доли, но не в знаменателе: «123% всего» у !130 при честных 62%
        "all": sum(v for k, v in cum.items() if not k.startswith("рассуждения модели")) + written,
        "turns": turns,
        "tool_calls": len(calls),
        "compactions": compactions,
        "catalogs": catalogs,
        "top_calls": [list(c) for c in sorted(calls, reverse=True)[:8]],
        "skills": skills,
        "synthetic_repeats": {k: n for k, n in synthetic.items() if n > 1},
        "reread": dict(sorted(reread.items(), key=lambda kv: -kv[1])[:8]),
    }


def _k(n: int) -> str:
    return f"{n / 1000:.0f} тыс."


def _short(key: str) -> str:
    """Путь/вызов → коротко для человека: файл без каталогов, инструмент без префикса сервера."""
    key = key.strip()
    if "/" in key and " " not in key:
        return key.rstrip("/").rsplit("/", 1)[-1]
    return key.split(".", 1)[-1] if key.startswith(("orcgitlab.", "orcbags.")) else key[:50]


def findings(m: dict, lim: dict) -> list[str]:
    """Что неоптимально — короткими фразами для человека. Пусто — сессия в норме."""
    out = []
    if m["total"] > lim["total_chars"]:
        out.append(f"контекст {_k(m['total'])} знаков — больше нормы ({_k(lim['total_chars'])})")
    if m["compactions"]:
        out.append(f"контекст сжимался {m['compactions']} раз — модель теряла начало работы")
    cat = m["by"].get("каталог инструментов", 0)
    if m["total"] and cat / m["total"] > lim["catalog_share"]:
        out.append(f"список инструментов пришёл {m['catalogs']} раз ({cat * 100 // m['total']}% контекста)")
    think, allc = m.get("think_all", m["by"].get("рассуждения модели", 0)), m.get("all") or m["total"]
    if allc and think / allc > lim["model_share"]:
        out.append(f"модель долго рассуждала: {think * 100 // allc}% всего, что прошло через сессию")
    for name, n in m["skills"]:
        if n > lim["skill_chars"]:
            out.append(f"скилл {name} целиком — {_k(n)}")
    for n, name, key in m["top_calls"]:
        if name != "skill" and n > lim["tool_output_chars"]:
            what = {"read": "прочитан целиком", "grep": "grep по", "shell": "команда", "execute": "вызов"}.get(name, name)
            out.append(f"{what} `{_short(key)}` — {_k(n)} за раз")
    for head, n in m["synthetic_repeats"].items():
        out.append(f"одно и то же подставлено {n} раз: {head[:60]}")
    for path, n in m["reread"].items():
        if n > lim["reread_chars"]:
            out.append(f"повторно читал `{_short(path)}` — {_k(n)} впустую")
    return out


def _sessions(ctx, days: float) -> dict[str, str]:
    """sid → имя сессии (ключ ledger без префикса), обновлённые за days."""
    since = time.time() - days * 86400
    out = {}
    try:
        rows = ctx.ledger._q("SELECT key, val, at FROM state WHERE key LIKE 'opencode.session.%' AND at > ?", (since,))
    except Exception:  # noqa: BLE001
        return out
    for key, val, _at in rows:
        if val and str(val).startswith("ses_"):
            out[str(val)] = key[len("opencode.session.") :]
    return out


def _export(ctx, sid: str) -> dict:
    from orchestrator.services.engines.opencode import OpencodeService
    from orchestrator.agents.taskctx import workspace

    eng = getattr(ctx.services, "opencode", None)
    eng = eng if hasattr(eng, "export_session") else OpencodeService()
    return eng.export_session(sid, workspace(ctx)) or {}


def line(name: str, sid: str, m: dict, fs: list[str]) -> str:
    top = ", ".join(f"{k} {v // 1000} тыс." for k, v in list(m["by"].items())[:4])
    return (
        f"сессия {name} ({sid[:14]}…): {m['total'] // 1000} тыс. знаков, ходов {m['turns']}, вызовов {m['tool_calls']}"
        + (f", сжатий {m['compactions']}" if m["compactions"] else "")
        + f" — {top}\n  "
        + "\n  ".join(fs[:6])
    )


@registry.agent("session_audit.select")
def select(ctx, _p):
    lim = _limits(ctx)
    out = []
    for sid, name in _sessions(ctx, lim["days"]).items():
        prev = ctx.ledger.get_state(f"audit.session.{sid}", "")
        out.append({"sid": sid, "name": name, "prev": prev})
    return out


@registry.agent("session_audit.one")
def one(ctx, item):
    sid, name = item["sid"], item["name"]
    exp = _export(ctx, sid)
    if not exp.get("messages"):
        return None
    m = measure(exp)
    old = json.loads(item.get("prev") or "{}")
    if old.get("total") == m["total"]:  # сессия не росла с прошлого аудита
        return None
    fs = findings(m, _limits(ctx))
    if not ctx.dry_run:
        ctx.ledger.set_state(f"audit.session.{sid}", json.dumps({**m, "findings": fs, "name": name, "at": time.time()}))
    out = {"sid": sid, "name": name, "total": m["total"], "findings": len(fs)}
    if fs:
        fp = hashlib.sha1("|".join(sorted(re.sub(r"\d+", "N", f) for f in fs)).encode()).hexdigest()[:10]
        key = f"session_audit:{sid}:{fp}"
        if not ctx.ledger.done("notify", key):  # тот же набор находок по сессии — второй раз не пишем
            out.update(m=m, fs=fs, once=key)
    return out


def label(ctx, name: str) -> str:
    """Имя сессии → читаемая ссылка: тикет — Jira, тред — Mattermost, MR — GitLab; #prev / archive. — пометкой."""
    tail = ""
    if name.endswith("#prev"):
        name, tail = name[:-5], " (до ротации)"
    if name.startswith("archive."):
        name, tail = name[8:], " (архив)"
    if re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", name):
        base = str(ctx.settings.get("jira.url", "https://jira.e-kama.com")).rstrip("/")
        return f"[{name}]({base}/browse/{name}){tail}"
    if name.startswith("thread-"):
        pid = name[7:]
        mm = getattr(ctx.services, "mattermost", None)
        url = mm.permalink(pid) if hasattr(mm, "permalink") else f"https://time.e-kama.com/atom/pl/{pid}"
        return f"[тред в чате]({url}){tail}"
    if name.startswith("mr-"):
        mr = _mr_of_slug(ctx, name[3:])
        if mr:
            proj, iid = mr.rsplit("!", 1)
            host = ctx.settings.get("gitlab.host", "gitlab.int.e-kama.com")
            return f"[{proj.rsplit('/', 1)[-1]}!{iid}](https://{host}/{proj}/-/merge_requests/{iid}){tail}"
    return name + tail


def _mr_of_slug(ctx, slug: str) -> str:
    """«adas-software-…-local_map_builder-151» → «adas/software/…/local_map_builder!151» по ключам ledger."""
    m = re.search(r"-(\d+)$", slug)
    if not m:
        return ""
    try:
        rows = ctx.ledger._q("SELECT key FROM state WHERE key LIKE ? LIMIT 200", (f"%!{m.group(1)}%",))
    except Exception:  # noqa: BLE001
        return ""
    for (key,) in rows:
        for cand in re.findall(r"((?:[\w.-]+/)+[\w.-]+)!" + m.group(1) + r"\b", key):
            first = cand.split("/", 1)[0]
            for c in (cand, cand[len(first) - len(first.rsplit(".", 1)[-1]) :]):  # «fc.pending.adas/…» → «adas/…»
                if re.sub(r"[^\w.-]+", "-", f"{c}!{m.group(1)}") == slug:
                    return f"{c}!{m.group(1)}"
    return ""


def _detail(m: dict, fs: list[str]) -> str:
    top = ", ".join(f"{k} {_k(v)}" for k, v in list(m["by"].items())[:3])
    return f"ходов: {m['turns']}, вызовов инструментов: {m['tool_calls']}; больше всего: {top}\n" + "\n".join(f"- {f}" for f in fs)


@registry.agent("session_audit.report")
def report(ctx, results):
    """Один пост «🔎 Аудит сессий» со ссылками на работы; подробности по каждой — ответами в его треде."""
    res = [r for r in results or [] if r]
    hot = sorted((r for r in res if r.get("fs")), key=lambda r: -r["total"])
    ctx.log.info(f"session_audit: сессий {len(res)}, с новыми находками {len(hot)}")
    mm, target = getattr(ctx.services, "mattermost", None), ctx.settings.get("notify.channel")
    if not hot or ctx.dry_run or not target or not hasattr(mm, "post_thread"):
        return {"audited": len(res), "reported": 0}
    lines = [f"🔎 **Аудит сессий** — {len(hot)} с перерасходом контекста"]
    lines += [f"- {label(ctx, r['name'])} — {_k(r['total'])} знаков, ходов: {r['m']['turns']}" for r in hot]
    root = mm.post_thread(target, "\n".join(lines))
    for r in hot:
        mm.post_thread(target, f"**{label(ctx, r['name'])}**\n{_detail(r['m'], r['fs'])}", root)
        ctx.ledger.mark("notify", r["once"])
    return {"audited": len(res), "reported": len(hot)}


session_audit = registry.pipeline(
    "session_audit", [Produce(lambda ctx: None), select, ForEach(one, on_error="collect"), report]
)


def main(argv=None):
    from orchestrator.services.engines.opencode import OpencodeService

    for sid in argv if argv is not None else sys.argv[1:]:
        exp = OpencodeService().export_session(sid, "/workspace")
        m = measure(exp)
        print(line(sid, sid, m, findings(m, DEFAULTS) or ["находок нет"]))


if __name__ == "__main__":
    main()
