"""Беги по сборке (MCP orcbags.bag_by_build): какие беги каталога записаны на прошивке, в которой есть версия наката,
коммит adcu, MR или задача. «Найди беги с этой прошивкой / по этой задаче» — 09.12, ADAS-55840 (addon!346): замер
загрузки до/после разделения пула da искали руками по 77 бегам.

Коммит прошивки бега — из каталога (adas_root_commit), бег не качается; проверка — одна на сборку, не на бег:
- версия наката (2026.49.4, test/2026.49.4) — сборка из ветки наката: коммит в ветке, но не в master;
- коммит adcu — сборка его содержит;
- MR adcu — голова (или мерж-коммит) в сборке; MR сабмодуля (atom_addon…) — в коммите сабмодуля сборки;
  MR пакета — сборка MR (`<пакет>/…@atom/mr-N`) запинена в conan/conan.lock или conan/conanfile.py;
- задача (ADAS-NNNNN) — любой её MR по правилам выше.
"""

from __future__ import annotations

import datetime as dt
import re

from orchestrator.core.services.gitlab_api.base import parse_ref

ADCU = "adas/mw/adcu/adcu_soc_sw"
_VERSION = re.compile(r"(?:test/)?(\d{4}\.\d+\.\d+)")
_SHA = re.compile(r"[0-9a-f]{7,40}")
_KEY = re.compile(r"[A-Z][A-Z0-9]+-\d+")
_PIN = "{name}/[^\"'@\\s]+@atom/mr-{iid}\\b"
_LOCKS = ("conan/conan.lock", "conan/conanfile.py")
SHOW = 60


def find(gl, what: str, rows: list[dict]) -> str:
    """what — версия наката / коммит adcu / MR / задача; rows — строки каталога. → беги по сборкам, текстом."""
    test = matcher(gl, what.strip())
    rows = [r for r in rows if r.get("adas_root_commit")]
    why, foreign = {}, 0
    for sha in dict.fromkeys(r["adas_root_commit"] for r in rows):
        try:
            why[sha] = test(sha)
        except Exception as e:  # noqa: BLE001
            # 09.12: в каталоге беги со сборок не из adcu_soc_sw (коммита нет в репе) — merge_base 400/404 ронял
            # весь запрос чата «найди беги по ADAS-55840»; такую сборку просто не считаем
            if not re.search(r"\b40[04]\b", str(e)):
                raise
            why[sha], foreign = "", foreign + 1
    hits = [r for r in rows if why[r["adas_root_commit"]]]
    head = f"сборок проверено {len(why)}, бегов {len(rows)}; совпало: сборок {sum(map(bool, why.values()))}, бегов {len(hits)}"
    head += f"; сборок не из adcu_soc_sw (пропущены): {foreign}" if foreign else ""
    lines = [
        f"{r.get('bag_name')}  {r.get('vehicle', '')}  {r.get('start_time', '')}  {int(r.get('duration') or 0)} с"
        f"  сборка {r['adas_root_commit'][:9]} — {why[r['adas_root_commit']]}"
        for r in hits[:SHOW]
    ]
    more = [f"… ещё {len(hits) - SHOW}: сузь since/until или vehicle"] if len(hits) > SHOW else []
    return "\n".join([head, *lines, *more])


def matcher(gl, what: str):
    """what → функция «коммит сборки → почему подходит ('' — не подходит)»."""
    m = _VERSION.fullmatch(what)
    if m:
        return _ride(gl, f"test/{m.group(1)}")
    if _KEY.fullmatch(what):
        mrs = gl.mrs_for_ticket(what, state="all")
        if not mrs:
            raise ValueError(f"у {what} нет MR в GitLab")
        tests = [_mr(gl, x["id"]) for x in mrs]
        return lambda sha: next((w for t in tests if (w := t(sha))), "")
    if _SHA.fullmatch(what):
        full = (gl.cli.json("GET", f"/api/v4/projects/{gl._enc(ADCU)}/repository/commits/{what}") or {}).get("id")
        if not full:
            raise ValueError(f"нет коммита {what} в adcu_soc_sw")
        return lambda sha: "содержит коммит" if gl.is_ancestor(ADCU, full, sha) else ""
    return _mr(gl, what)


def _ride(gl, branch: str):
    tip, master = gl.branch_sha(ADCU, branch), gl.branch_sha(ADCU, "master")
    if not tip:
        raise ValueError(f"нет ветки {branch} в adcu_soc_sw")

    def test(sha):
        if gl.is_ancestor(ADCU, sha, tip) and not gl.is_ancestor(ADCU, sha, master):
            return f"сборка ветки {branch}"
        return ""

    return test


def _mr(gl, ref: str):
    proj, iid = _mr_ref(gl, ref)
    st = gl.mr_state(proj, iid)
    heads = [h for h in (st.get("sha"), st.get("merge_sha")) if h]
    mid = f"{proj.rsplit('/', 1)[-1]}!{iid}"
    if proj == ADCU:
        return lambda sha: f"{mid} в сборке" if any(gl.is_ancestor(ADCU, h, sha) for h in heads) else ""
    path = _sub_path(gl, proj)
    if path:

        def in_sub(sha):
            link = _gitlink(gl, path, sha)
            return f"{mid} в {path} ({link[:9]})" if link and any(gl.is_ancestor(proj, h, link) for h in heads) else ""

        return in_sub
    pin = re.compile(_PIN.format(name=re.escape(proj.rsplit("/", 1)[-1]), iid=iid))

    def pinned(sha):
        text = "".join(gl.raw_file(ADCU, p, sha) or "" for p in _LOCKS)
        return f"сборка {mid} запинена в conan" if pin.search(text) else ""

    return pinned


def _mr_ref(gl, ref: str) -> tuple[str, int]:
    """URL / «группа/проект!N» / «проект!N» (adcu_soc_sw или имя её сабмодуля) → (проект, iid)."""
    proj, iid = parse_ref(ref)
    if proj == ADCU.rsplit("/", 1)[-1]:
        return ADCU, iid
    if "/" not in proj:
        subs = [s["project"] for s in gl.submodules(ADCU, "master") if s["project"].rsplit("/", 1)[-1] == proj]
        if not subs:
            raise ValueError(f"не знаю проект {proj}: дай полный путь (группа/проект!N) или ссылку на MR")
        proj = subs[0]
    return proj, iid


def _sub_path(gl, proj: str) -> str:
    """Путь сабмодуля adcu для проекта ('' — не сабмодуль: пакет conan)."""
    return next((s["path"] for s in gl.submodules(ADCU, "master") if s["project"] == proj), "")


def _gitlink(gl, path: str, sha: str) -> str:
    """Коммит сабмодуля path в сборке sha ('' — нет)."""
    try:
        info = gl.cli.json("GET", f"/api/v4/projects/{gl._enc(ADCU)}/repository/files/{gl._enc(path)}?ref={sha}")
    except Exception:  # noqa: BLE001 — 404: в этой сборке сабмодуля нет
        return ""
    return (info or {}).get("blob_id") or ""


def window(since: str, until: str, days: int = 14) -> tuple[dt.date, dt.date]:
    """Даты окна каталога: пусто — последние days дней; until включительно."""
    end = dt.date.fromisoformat(until) if until else dt.date.today()
    start = dt.date.fromisoformat(since) if since else end - dt.timedelta(days=days)
    return start, end + dt.timedelta(days=1)
