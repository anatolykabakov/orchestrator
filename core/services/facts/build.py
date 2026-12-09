"""Факты о сборке: что в сборке (build_contents), где фикс (where_fix, ride_with_fix), конфиг нод сборки
(config_at, config_diff)."""

from __future__ import annotations

import re
from orchestrator.core.services.bags import BAG_RE as _BAG
from urllib.parse import quote
from orchestrator.core.services.facts.common import ADCU, ADDON, _addon_sha, _enc, _raw, _ver, packages, pins, resolve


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


# --- где фикс ----------------------------------------------------------------------------------------
def _contains(gl, project: str, fix_sha: str, pin: str) -> str:
    """Есть ли коммит фикса в версии пина: «да» / «нет» / «?» (по тегам или по merge-base для сборок -g<hash>)."""
    ver, _, _ch = pin.partition("@")
    from orchestrator.core.services.conan.bump import build_sha

    built = build_sha(ver)
    if built:  # сборка из ветки: коммит фикса — предок коммита сборки?
        try:
            mb = (
                gl.cli.json(
                    "GET",
                    f"/api/v4/projects/{_enc(project)}/repository/merge_base?" f"refs[]={fix_sha}&refs[]={built}",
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
        st = gl.mr_state(proj, int(m["id"].split("!")[1]))
        if st.get("merge_sha"):
            tags = (
                sorted((t for t in gl.tags_containing(proj, st["merge_sha"]) if _ver(t)), key=_ver)
                if proj != ADCU
                else []
            )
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
                    has = bool(pin) and (
                        _contains(gl, proj, fix, pin) == "да"
                        or bool(first and _ver(pin.split("@")[0])[:4] >= _ver(first)[:4])
                    )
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
        st = gl.mr_state(proj, int(m["id"].split("!")[1]))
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


def _nodes(gl, ref: str) -> tuple[dict, str]:
    """node_run_config сборки: у бэга — фактический из params.json, иначе addon/atom/etc на коммите аддона."""
    import json

    bag = _BAG.search(ref or "")
    if bag:
        try:
            from orchestrator.core.services.bags.read import env_root
            from orchestrator.core.services.bags import BagStore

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
