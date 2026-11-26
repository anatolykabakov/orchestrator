"""Факты для ответов в чате — одним вызовом инструмента (этап 1 плана docs/archive/plan-2026-11.md: A1, A2, A4, A5).

Модель понимает вопрос свободным языком и выбирает инструмент; инструмент — код: версии, «есть / нет»,
цепочка до машины. Раньше модель собирала такие ответы десятком вызовов (7–11 мин на «мои задачи») и
ошибалась в версиях бэгов (ADAS-54813).

Сборка (ref) — прошивка adcu_soc_sw: коммит, ветка, тег, пайплайн или джоба (номер или URL), бэг
(BAG_…: коммит из git_info на момент записи). Всё — через GitLab API, без локальных клонов.
"""

from __future__ import annotations

import re
from urllib.parse import quote

ADCU = "adas/mw/adcu/adcu_soc_sw"
_PIN = re.compile(r'"([A-Za-z0-9_.+-]+)/([^"@#%]+)@([^"#%]+)')
from orchestrator.services.bags import BAG_RE as _BAG  # noqa: E402


def _enc(p: str) -> str:
    return quote(p, safe="")


def _settings():
    from . import identity

    return identity.settings()


def packages() -> dict:
    """пакет conan → репо GitLab (fix_pipeline.packages)."""
    return dict(_settings().get("fix_pipeline.packages", {}) or {})


def _ver(v: str) -> tuple:
    """«0.14.1» / «0.14.1-26-gec907d2f» / «v2.7.0-rc.2» → кортеж для сравнения (−1 у rc, чтобы rc < релиз)."""
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)(?:-rc\.?(\d+))?(?:-(\d+)-g[0-9a-f]+)?", v or "")
    if not m:
        return ()
    a, b, c, rc, n = m.groups()
    return (int(a), int(b), int(c), -1000 + int(rc) if rc else 0, int(n or 0))


# --- сборка → коммит adcu ----------------------------------------------------------------------------
def resolve(gl, ref: str) -> tuple[str, str]:
    """ref → (sha коммита adcu_soc_sw, откуда взят). ('', причина) — не определить."""
    ref = (ref or "").strip()
    bag = _BAG.search(ref)
    if bag:
        try:
            from orchestrator.services.bags.read import env_root
            from .bags import BagStore, build_info

            text = build_info(BagStore(env_root()), bag.group(0))
        except Exception as e:  # noqa: BLE001
            return "", f"паспорт бэга не собрался: {type(e).__name__}: {e}"
        m = re.search(r"СБОРКА[^:]*: adcu_soc_sw ([0-9a-f]{7,40})", text)
        return (
            (m.group(1), f"бэг {bag.group(0)} (git_info на момент записи)") if m else ("", "сборку бэга не определить")
        )
    m = re.search(r"/jobs/(\d+)", ref) or re.match(r"(?i)job\s*#?(\d+)$", ref)
    if m:
        j = gl.cli.json("GET", f"/api/v4/projects/{_enc(ADCU)}/jobs/{m.group(1)}") or {}
        sha = (j.get("commit") or {}).get("id", "")
        return (
            (sha, f"джоба {m.group(1)} ({j.get('name', '')}, ветка {j.get('ref', '')})")
            if sha
            else ("", "джоба не найдена")
        )
    m = re.search(r"/pipelines/(\d+)", ref) or re.match(r"(?i)(?:pipeline|пайплайн)\s*#?(\d+)$", ref)
    if m:
        p = gl.cli.json("GET", f"/api/v4/projects/{_enc(ADCU)}/pipelines/{m.group(1)}") or {}
        return (
            (p.get("sha", ""), f"пайплайн {m.group(1)} (ветка {p.get('ref', '')})")
            if p.get("sha")
            else ("", "пайплайн не найден")
        )
    try:
        c = (
            gl.cli.json("GET", f"/api/v4/projects/{_enc(ADCU)}/repository/commits/{quote(ref or 'master', safe='')}")
            or {}
        )
    except Exception:  # noqa: BLE001
        c = {}
    return (
        (c.get("id", ""), f"{ref or 'master'} → {c.get('short_id', '')} «{(c.get('title') or '')[:60]}»")
        if c.get("id")
        else ("", f"не нашёл в adcu_soc_sw: {ref}")
    )


def _raw(gl, project: str, path: str, ref: str) -> str:
    try:
        return gl.cli.raw(
            "GET", f"/api/v4/projects/{_enc(project)}/repository/files/{_enc(path)}/raw?ref={quote(ref, safe='')}"
        )
    except Exception:  # noqa: BLE001
        return ""


def pins(gl, sha: str) -> dict:
    """{пакет: версия@канал} из conan.lock (иначе conanfile.py) коммита adcu."""
    text = _raw(gl, ADCU, "conan/conan.lock", sha) or _raw(gl, ADCU, "conan/conanfile.py", sha)
    return {n: f"{v}@{ch}" for n, v, ch in _PIN.findall(text)}


def build_contents(gl, ref: str) -> str:
    """Что в сборке: коммит adcu, ветки и теги с ним, версии всех пакетов, коммит аддона."""
    sha, how = resolve(gl, ref)
    if not sha:
        return how
    c = gl.cli.json("GET", f"/api/v4/projects/{_enc(ADCU)}/repository/commits/{sha}") or {}
    refs = gl.cli.json("GET", f"/api/v4/projects/{_enc(ADCU)}/repository/commits/{sha}/refs?per_page=50") or []
    br = [r["name"] for r in refs if r.get("type") == "branch"][:6]
    tags = [r["name"] for r in refs if r.get("type") == "tag"][:3]
    p = pins(gl, sha)
    out = [
        f"Сборка: {how}",
        f"adcu_soc_sw {sha[:10]} ({(c.get('committed_date') or '')[:16]}) «{(c.get('title') or '')[:80]}»",
        f"ветки: {', '.join(br) or 'нет (MR/ребейз)'}" + (f"; теги: {', '.join(tags)}" if tags else ""),
    ]
    addon = _addon_sha(gl, sha)
    if addon:
        out.append(f"atom_addon {addon[:10]}")
    out.append("пакеты:")
    out += [f"  {n} {v}" for n, v in sorted(p.items())] or ["  (conan.lock не прочитан)"]
    return "\n".join(out)


def _addon_sha(gl, sha: str) -> str:
    t = gl.cli.json("GET", f"/api/v4/projects/{_enc(ADCU)}/repository/tree?path=depend&ref={sha}&per_page=100") or []
    return next((x["id"] for x in t if x.get("name") == "atom_addon" and x.get("type") == "commit"), "")


# --- где фикс ----------------------------------------------------------------------------------------
def _contains(gl, project: str, fix_sha: str, pin: str) -> str:
    """Есть ли коммит фикса в версии пина: «да» / «нет» / «?» (по тегам или по merge-base для сборок -g<hash>)."""
    ver, _, _ch = pin.partition("@")
    m = re.search(r"-g([0-9a-f]{7,40})$", ver)
    if m:  # сборка из ветки: коммит фикса — предок коммита сборки?
        try:
            mb = (
                gl.cli.json(
                    "GET",
                    f"/api/v4/projects/{_enc(project)}/repository/merge_base?" f"refs[]={fix_sha}&refs[]={m.group(1)}",
                )
                or {}
            )
        except Exception:  # noqa: BLE001
            return "?"
        return "да" if (mb.get("id") or "").startswith(fix_sha[:10]) else "нет"
    return ""  # по версии — решает вызывающий (первый тег с фиксом)


def ride_with_fix(gl, ref: str, rows: list[dict]) -> str:
    """Заезд со сборкой, где есть фикс тикета/MR: бег каталога (rows — строки bag-navigator) с коммитом прошивки
    (adas_root_commit), в котором фикс есть. → «BAG_… (машина, дата)» или ''. Фикс в прошивке — merge_sha предок
    коммита бега; фикс в пакете — пин пакета в conan.lock коммита бега содержит фикс (сборка -g<hash> — по
    merge-base, версия — не раньше первого тега с фиксом).
    26.11 (ревью сессий ADAS-55323): «фикс в ветке заезда» принимался за заезд — пункт закрывался без бега."""
    ref = (ref or "").strip()
    pk = {v: k for k, v in packages().items()}
    if re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", ref):
        mrs = [m for m in gl.mrs_for_ticket(ref, state="all") if m.get("state") == "merged"]
    else:
        m = gl.get_mr(ref) or {}
        mrs = [m] if m else []
    fixes = []
    for m in mrs:
        proj = m.get("project") or m["id"].split("!")[0]
        st = gl.mr_state(proj, int(m["id"].split("!")[1])) if hasattr(gl, "mr_state") else {}
        if st.get("merge_sha"):
            tags = sorted((t for t in gl.tags_containing(proj, st["merge_sha"]) if _ver(t)), key=_ver) if proj != ADCU else []
            fixes.append((proj, st["merge_sha"], st.get("merged_at") or "", tags[0] if tags else ""))
    if not fixes:
        return ""
    since = min((f[2] for f in fixes if f[2]), default="")[:10]
    cache: dict = {}
    for row in sorted(rows, key=lambda r: r.get("record_date", ""), reverse=True):
        commit = str(row.get("adas_root_commit") or "")
        if not commit or (since and str(row.get("record_date", ""))[:10] < since):
            continue
        if commit not in cache:
            ok = True
            for proj, fix, _at, first in fixes:
                if proj == ADCU:
                    has = _contains(gl, ADCU, fix, f"0.0.0-g{commit}@x") == "да"
                else:
                    pin = pins(gl, commit).get(pk.get(proj, ""), "")
                    has = bool(pin) and (_contains(gl, proj, fix, pin) == "да" or bool(
                        first and _ver(pin.split("@")[0])[:4] >= _ver(first)[:4]))
                ok = ok and has
            cache[commit] = ok
        if cache[commit]:
            return f"{row.get('bag_name') or row.get('name') or '?'} ({row.get('vehicle', '')}, {str(row.get('record_date', ''))[:10]})"
    return ""


def where_fix(gl, ref: str, jira=None) -> str:
    """Тикет (ADAS-N) или MR → по каждому смерженному MR: первый тег пакета с фиксом и есть ли он в пине
    adcu master и в свежих ветках заездов/наката."""
    ref = (ref or "").strip()
    pk = {v: k for k, v in packages().items()}
    if re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", ref):
        mrs = [m for m in gl.mrs_for_ticket(ref, state="all") if m.get("state") == "merged"]
        head = f"{ref}: смерженных MR {len(mrs)}"
    else:
        m = gl.get_mr(ref) or {}
        mrs = [m] if m else []
        head = f"{ref}: {m.get('title', 'MR не найден')[:80]}"
    if jira is not None and re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", ref):
        try:
            row = (jira.search(f"key = {ref}", limit=1) or [{}])[0]
            head += f"; FixVersion в Jira: {', '.join(row.get('fix_versions') or []) or 'не задан'}"
        except Exception:  # noqa: BLE001
            pass
    if not mrs:
        return head + " — смерженных MR нет, на машину нечего везти"
    targets = [("adcu master", "master")] + _ride_branches(gl)
    tpins = {name: pins(gl, b) for name, b in targets}
    out = [head]
    for m in mrs:
        proj = m.get("project") or m["id"].split("!")[0]
        st = gl.mr_state(proj, int(m["id"].split("!")[1])) if hasattr(gl, "mr_state") else {}
        fix = st.get("merge_sha") or ""
        pkg = pk.get(proj, "")
        line = f"- {m['id'].split('/')[-1]} «{m.get('title', '')[:60]}»"
        if not fix:
            out.append(line + ": нет merge-коммита (не смержен?)")
            continue
        if proj == ADCU:
            br = (
                gl.cli.json(
                    "GET", f"/api/v4/projects/{_enc(ADCU)}/repository/commits/{fix}/refs?type=branch&per_page=100"
                )
                or []
            )
            names = [b["name"] for b in br]
            out.append(
                line
                + f": правка в самой прошивке; ветки с ней: "
                + ", ".join(n for n in names if n == "master" or n.startswith(("test/", "temp/", "Release")))[:300]
            )
            continue
        if not pkg:
            out.append(line + f": репо {proj} — не пакет из fix_pipeline.packages, цепочку до прошивки не знаю")
            continue
        tags = sorted((t for t in gl.tags_containing(proj, fix) if _ver(t)), key=_ver)
        first = tags[0] if tags else ""
        out.append(line + f": пакет {pkg}, первый тег с фиксом {first or '— ещё не выпущен'}")
        for name, _b in targets:
            pin = tpins[name].get(pkg, "")
            if not pin:
                out.append(f"    {name}: пакета {pkg} в conan.lock нет")
                continue
            has = _contains(gl, proj, fix, pin)
            if not has:
                has = "да" if first and _ver(pin.split("@")[0])[:4] >= _ver(first)[:4] else "нет"
            out.append(f"    {name}: {pkg} {pin} — фикс {'есть' if has == 'да' else 'НЕТ' if has == 'нет' else '?'}")
    return "\n".join(out)


def _ride_branches(gl, n: int = 3) -> list[tuple[str, str]]:
    """Свежие ветки заездов и наката adcu (temp/da_*, test/*) — по дате коммита."""
    rows = []
    for q in ("temp/da_", "test/"):
        for b in (
            gl.cli.json("GET", f"/api/v4/projects/{_enc(ADCU)}/repository/branches?search=^{quote(q)}&per_page=50")
            or []
        ):
            rows.append((b.get("commit", {}).get("committed_date", ""), b["name"]))
    return [(name, name) for _d, name in sorted(rows, reverse=True)[:n]]


# --- конфиг сборки --------------------------------------------------------------------------------------
ADDON = "adas/mw/adcu/ft_project_atom_addon"


def _nodes(gl, ref: str) -> tuple[dict, str]:
    """node_run_config сборки: у бэга — фактический из params.json, иначе addon/atom/etc на коммите аддона."""
    import json

    bag = _BAG.search(ref or "")
    if bag:
        try:
            from orchestrator.services.bags.read import env_root
            from .bags import BagStore

            p = BagStore(env_root()).params(bag.group(0))
            cfg = (p.get("run_node_config_history") or [{}])[-1].get("config", {}).get("etc", {}).get("config", {})
            if cfg:
                return cfg, "бэг (фактический на момент записи)"
        except Exception:  # noqa: BLE001
            pass
    sha, how = resolve(gl, ref)
    addon = _addon_sha(gl, sha) if sha else ""
    if not addon:
        return {}, how or "аддон не найден"
    try:
        return (
            json.loads(_raw(gl, ADDON, "addon/atom/etc/node_run_config.json", addon) or "{}"),
            f"atom_addon {addon[:10]}",
        )
    except ValueError:
        return {}, "node_run_config.json не разобрался"


def config_at(gl, ref: str) -> str:
    cfg, how = _nodes(gl, ref)
    if not cfg:
        return f"{ref}: конфиг нод не получил ({how})"
    flat = {k: v for k, v in cfg.items() if isinstance(v, bool)}
    on = sorted(k for k, v in flat.items() if v)
    off = sorted(k for k, v in flat.items() if not v)
    other = {k: v for k, v in cfg.items() if not isinstance(v, bool)}
    return f"{ref}: node_run_config ({how})\nвключены: {', '.join(on) or '—'}\nвыключены: {', '.join(off) or '—'}" + (
        f"\nпрочее: {other}" if other else ""
    )


def config_diff(gl, a: str, b: str) -> str:
    """Разница двух сборок: пакеты, ноды, файлы конфигов аддона (по blob)."""
    sa, ha = resolve(gl, a)
    sb, hb = resolve(gl, b)
    if not sa or not sb:
        return f"не определил сборку: {ha if not sa else hb}"
    pa, pb = pins(gl, sa), pins(gl, sb)
    out = [f"A: {ha}", f"B: {hb}", "пакеты (A → B):"]
    diff = [f"  {n}: {pa.get(n, '—')} → {pb.get(n, '—')}" for n in sorted(set(pa) | set(pb)) if pa.get(n) != pb.get(n)]
    out += diff or ["  одинаковые"]
    na, _ = _nodes(gl, a)
    nb, _ = _nodes(gl, b)
    nd = [f"  {k}: {na.get(k)} → {nb.get(k)}" for k in sorted(set(na) | set(nb)) if na.get(k) != nb.get(k)]
    out += ["ноды (A → B):"] + (nd or ["  одинаковые"])
    xa, xb = _addon_sha(gl, sa), _addon_sha(gl, sb)
    if xa and xb and xa != xb:

        def blobs(x):
            t = (
                gl.cli.json(
                    "GET",
                    f"/api/v4/projects/{_enc(ADDON)}/repository/tree?path=addon/atom/etc&recursive=true"
                    f"&ref={x}&per_page=100",
                )
                or []
            )
            return {e["path"].removeprefix("addon/atom/etc/"): e["id"] for e in t if e.get("type") == "blob"}

        ba, bb = blobs(xa), blobs(xb)
        fd = [
            f"  {k}: {'нет' if k not in ba else 'есть'} → {'нет' if k not in bb else 'другой' if k in ba else 'есть'}"
            for k in sorted(set(ba) | set(bb))
            if ba.get(k) != bb.get(k)
        ]
        out += [f"конфиги аддона ({xa[:10]} → {xb[:10]}):"] + (fd or ["  одинаковые"])
    elif xa == xb:
        out.append("аддон: тот же коммит")
    return "\n".join(out)


# --- мои задачи и MR, CI -------------------------------------------------------------------------------------
def my_mrs(gl) -> str:
    me = gl.me()
    rows = gl.cli.json("GET", f"/api/v4/merge_requests?author_username={me}&state=opened&scope=all&per_page=100") or []
    if not rows:
        return "открытых MR нет"
    human = {
        "mergeable": "можно мержить",
        "not_approved": "нужен апрув",
        "discussions_not_resolved": "открытые треды",
        "ci_must_pass": "CI не зелёный",
        "ci_still_running": "CI идёт",
        "conflict": "конфликт с target",
        "draft_status": "черновик",
        "need_rebase": "нужен ребейз",
        "blocked_status": "заблокирован",
        "checking": "GitLab проверяет",
        "unchecked": "не проверен",
    }
    out = [f"Мои открытые MR ({len(rows)}):"]
    for m in sorted(rows, key=lambda r: r.get("updated_at", ""), reverse=True):
        ref = m.get("references", {}).get("full", "").split("/")[-1] or f"!{m['iid']}"
        st = human.get(m.get("detailed_merge_status", ""), m.get("detailed_merge_status", ""))
        out.append(f"- [{ref}]({m['web_url']}) {m['title'][:70]} — {st}; обновлён {(m.get('updated_at') or '')[:10]}")
    return "\n".join(out)


def my_tasks(led=None) -> str:
    from orchestrator.services.mcp.orc_state import status

    return status("", led)


def ci_jobs(gl, mr: str) -> str:
    """Стадии и джобы head-пайплайна MR: статус, длительность, ссылка (раньше — только агрегат)."""
    m = gl.get_mr(mr) or {}
    if not m:
        return "MR не найден"
    proj, iid = m["id"].split("!")
    raw = gl.cli.json("GET", f"/api/v4/projects/{_enc(proj)}/merge_requests/{iid}") or {}
    pl = raw.get("head_pipeline") or {}
    if not pl:
        return f"{m['id']}: пайплайна нет"
    jobs = (
        gl.cli.json(
            "GET", f"/api/v4/projects/{_enc(proj)}/pipelines/{pl['id']}/jobs?per_page=100&include_retried=false"
        )
        or []
    )
    out = [
        f"{m['id']} пайплайн {pl['id']}: {pl.get('status')} ({pl.get('web_url', '')})",
        f"мержабельность: {raw.get('detailed_merge_status', '?')}; конфликты: {'да' if raw.get('has_conflicts') else 'нет'}",
    ]
    try:
        ap = gl.cli.json("GET", f"/api/v4/projects/{_enc(proj)}/merge_requests/{iid}/approvals") or {}
        who = [a["user"]["username"] for a in ap.get("approved_by") or []]
        out.append(f"апрувы: {', '.join(who) or 'нет'} (нужно ещё {ap.get('approvals_left', '?')})")
    except Exception:  # noqa: BLE001
        pass
    by: dict = {}
    for j in jobs:
        by.setdefault(j.get("stage", "?"), []).append(j)
    for stage, js in by.items():
        out.append(f"{stage}:")
        out += [
            f"  {j['name']}: {j['status']}"
            + (f", {int(j['duration'])} с" if j.get("duration") else "")
            + (f" — {j['web_url']}" if j["status"] in ("failed", "manual", "running") else "")
            for j in js
        ]
    return "\n".join(out)


def cleanup(gl, draft_days: int = 14, idle_days: int = 21) -> list[str]:
    """Уборка моих MR (план, D2): черновики без движения, открытые без движения, дубли по заголовку."""
    import datetime as dt

    me = gl.me()
    rows = gl.cli.json("GET", f"/api/v4/merge_requests?author_username={me}&state=opened&scope=all&per_page=100") or []
    now = dt.datetime.now(dt.timezone.utc)

    def idle(m):
        try:
            return (now - dt.datetime.fromisoformat(m["updated_at"].replace("Z", "+00:00"))).days
        except (KeyError, ValueError):
            return 0

    def link(m):
        ref = m.get("references", {}).get("full", "").split("/")[-1] or f"!{m['iid']}"
        return f"[{ref}]({m['web_url']})"

    out = []
    for m in rows:
        d = idle(m)
        if m.get("draft") and d >= draft_days:
            out.append(f"  {link(m)} черновик, {d} дн. без движения — закрыть или довести")
        elif not m.get("draft") and d >= idle_days:
            out.append(f"  {link(m)} {d} дн. без движения — напомнить ревьюерам или закрыть")
    seen: dict = {}
    for m in rows:
        key = re.sub(r"^(draft:\s*)?([a-z]+-\d+:?\s*)?", "", m.get("title", "").lower()).strip()[:40]
        if key:
            seen.setdefault((m.get("project_id"), key), []).append(m)
    for ms in seen.values():
        if len(ms) > 1:
            out.append("  дубли: " + ", ".join(link(m) for m in ms) + " — оставить один")
    return out


# --- инкремент наката -----------------------------------------------------------------------------------
def _ver_ref(gl, project: str, ver: str) -> str:
    """Версия пакета → git-ref в его репо: «-g<hash>» → hash; иначе тег v<ver> или <ver>."""
    v = ver.split("@")[0]
    m = re.search(r"-g([0-9a-f]{7,40})$", v)
    if m:
        return m.group(1)
    for t in (f"v{v}", v):
        try:
            if gl.cli.json("GET", f"/api/v4/projects/{_enc(project)}/repository/tags/{quote(t, safe='')}"):
                return t
        except Exception:  # noqa: BLE001
            continue
    return ""


def increment(gl, ref_from: str, ref_to: str, only: str = "") -> str:
    """Что едет в сборке ref_to по сравнению с ref_from (план, B4): пакеты с другой версией и смерженные MR
    в репо каждого пакета между версиями — факты для changelog «1–2 предложения»."""
    a, ha = resolve(gl, ref_from)
    b, hb = resolve(gl, ref_to)
    if not a or not b:
        return f"не определил сборку: {ha if not a else hb}"
    pa, pb = pins(gl, a), pins(gl, b)
    want = {x.strip() for x in only.replace(",", " ").split() if x.strip()}
    pk = packages()
    out = [f"Было: {ha}", f"Стало: {hb}"]
    changed = [n for n in sorted(set(pa) | set(pb)) if pa.get(n) != pb.get(n) and (not want or n in want)]
    if not changed:
        return "\n".join(out + ["пакеты не менялись" + (f" ({', '.join(sorted(want))})" if want else "")])
    for n in changed:
        out.append(f"{n}: {pa.get(n, '—')} → {pb.get(n, '—')}")
        proj = pk.get(n)
        if not proj or n not in pa or n not in pb:
            continue
        fr, to = _ver_ref(gl, proj, pa[n]), _ver_ref(gl, proj, pb[n])
        if not fr or not to:
            out.append("  (версии не нашёл в репо — MR не перечислить)")
            continue
        try:
            cmp = (
                gl.cli.json(
                    "GET",
                    f"/api/v4/projects/{_enc(proj)}/repository/compare?from={quote(fr, safe='')}"
                    f"&to={quote(to, safe='')}",
                )
                or {}
            )
        except Exception as e:  # noqa: BLE001
            out.append(f"  (сравнение не вышло: {type(e).__name__})")
            continue
        mrs = []
        for c in cmp.get("commits") or []:
            m = re.search(r"See merge request \S*?!(\d+)", c.get("message") or "")
            if m:
                title = re.sub(
                    r"^Merge branch .*$",
                    "",
                    (c.get("message") or "").split("\n\n")[1] if "\n\n" in (c.get("message") or "") else "",
                )
                mrs.append((int(m.group(1)), (title or c.get("title", "")).strip()[:90]))
        if mrs:
            base = gl.cli.json("GET", f"/api/v4/projects/{_enc(proj)}") or {}
            url = base.get("web_url", "")
            out += [f"  [!{i}]({url}/-/merge_requests/{i}) {t}" for i, t in sorted(set(mrs))]
        else:  # сборка из ветки (temp/*): коммиты прямо в ветке — их заголовки
            cs = cmp.get("commits") or []
            out.append(f"  коммитов {len(cs)} без merge-коммитов MR" + ("" if cs else " (откат или та же версия?)"))
            out += [f"  - {c.get('short_id', '')} {(c.get('title') or '')[:90]}" for c in cs[-8:]]
    return "\n".join(out)


# --- этап 3: каскад тегов, ожидание ревью, гигиена Jira ------------------------------------------------------
def untagged_merges(gl, days: int = 7) -> list[str]:
    """Мои MR в репо пакетов, смерженные за days, без тега с merge-коммитом: потребители ждут тег (C1,
    ADAS-54775: «ждём тег релиза adas-spec» — день на звено)."""
    import datetime as dt

    me = gl.me()
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = (
        gl.cli.json(
            "GET",
            f"/api/v4/merge_requests?author_username={me}&state=merged&scope=all"
            f"&updated_after={since}&per_page=100",
        )
        or []
    )
    pk = {v: k for k, v in packages().items()}
    out = []
    for m in rows:
        ref = m.get("references", {}).get("full", "")
        proj = ref.split("!")[0]
        sha = m.get("merge_commit_sha") or m.get("squash_commit_sha") or ""
        if proj not in pk or not sha or proj == ADCU:
            continue
        tags = [t for t in gl.tags_containing(proj, sha) if _ver(t)]
        if not tags:
            out.append(
                f"  [{ref.split('/')[-1]}]({m['web_url']}) {m['title'][:60]} — смержен "
                f"{(m.get('merged_at') or '')[:10]}, тега с ним нет: пакет {pk[proj]} не выпущен, потребители ждут"
            )
    return out


def review_waiting(gl, days: int = 2) -> list[str]:
    """Мои MR, которые ждут только апрува дольше days (D1): кому напомнить."""
    import datetime as dt

    me = gl.me()
    rows = gl.cli.json("GET", f"/api/v4/merge_requests?author_username={me}&state=opened&scope=all&per_page=100") or []
    now = dt.datetime.now(dt.timezone.utc)
    out = []
    for m in rows:
        if m.get("detailed_merge_status") != "not_approved" or m.get("draft"):
            continue
        try:
            idle = (now - dt.datetime.fromisoformat(m["updated_at"].replace("Z", "+00:00"))).days
        except (KeyError, ValueError):
            continue
        if idle >= days:
            who = ", ".join(r.get("username", "") for r in m.get("reviewers") or []) or "ревьюеры не назначены"
            ref = m.get("references", {}).get("full", "").split("/")[-1]
            out.append(f"  [{ref}]({m['web_url']}) ждёт апрува {idle} дн. — {who}")
    return out


def jira_hygiene(tickets: list[dict], ticket_mrs: dict) -> list[str]:
    """Статус Jira не по факту и тикеты без описания (D3). tickets — my_tickets, ticket_mrs — {ключ: [MR]}."""
    out = []
    for t in tickets:
        key, st = t.get("id") or t.get("key"), t.get("status", "")
        mrs = ticket_mrs.get(key) or []
        merged = [m for m in mrs if m.get("state") == "merged"]
        opened = [m for m in mrs if m.get("state") == "opened"]
        if merged and not opened and st in ("Backlog", "Сделать", "To Do", "Open", "Открыт"):
            out.append(f"  {key} в «{st}», а MR смержены ({len(merged)}) — перевести статус")
        elif opened and st in ("Backlog", "Сделать", "To Do"):
            out.append(f"  {key} в «{st}», а MR открыт — «В работе»?")
        body = " ".join(m.get("text") or "" for m in t.get("messages") or [])
        if not body.strip():
            out.append(f"  {key} без описания — «{(t.get('title') or '')[:50]}»")
    return out
