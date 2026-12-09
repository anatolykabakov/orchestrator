"""Факты о моей работе: MR и CI, уборка, инкремент наката, каскад тегов, ожидание ревью, гигиена Jira."""

from __future__ import annotations

import re
from urllib.parse import quote
from orchestrator.core.services.facts.common import ADCU, _enc, _ver, packages, pins, resolve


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
    from orchestrator.core.services.conan.bump import build_sha

    if build_sha(v):
        return build_sha(v)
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
