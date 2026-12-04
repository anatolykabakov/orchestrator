"""netcheck — корп-доступ gmktec через NetBird (wt0) жив: каждые 5 мин, сообщает только смену состояния.

Демон ходит в GitLab/Jira/Mattermost напрямую через wt0 (ORC_NO_PROXYCHAINS=1); NetBird иногда
отваливается (NeedsLogin) — тогда все джобы молча падают таймаутами. Проверяем: интерфейс wt0, DNS
GitLab, HTTPS GitLab и Jira (любой HTTP-ответ — достижим). Упало → ❗ с командой починки на хосте
(переподнять из контейнера нельзя: netbird up — на хосте, бывает SSO). Mattermost тоже за wt0 — если
сообщение не ушло, повторяем каждый тик до доставки. Поднялось → «восстановилась, простой с … по …».
"""

from __future__ import annotations

import datetime as dt
import json
import os
import socket
import ssl
import urllib.error
import urllib.request

from orchestrator.core import Produce, registry


def _targets():
    from orchestrator.services import identity

    return (("GitLab", identity.gitlab_url() + "/api/v4/version"), ("Jira", identity.jira_url() + "/status"))


FIX = (
    "на gmktec: `netbird status`; `sudo netbird up -m https://vpn.e-kama.com:443` "
    "(если напечатал ссылку SSO — открыть, войти, дождаться Connected); README «NetBird»"
)


def _http(url: str, timeout: float = 8.0) -> str:
    """'' — достижим (любой HTTP-ответ), иначе причина."""
    req = urllib.request.Request(url, headers={"User-Agent": "orc-netcheck"})
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ssl.create_default_context())
    )
    try:
        opener.open(req, timeout=timeout).close()
        return ""
    except urllib.error.HTTPError:
        return ""  # 401/403/404 — сервер ответил, сеть есть
    except Exception as e:  # noqa: BLE001
        return f"{type(e).__name__}: {str(getattr(e, 'reason', e))[:80]}"


def probe() -> dict:
    """→ {ok, problems: [..]}."""
    problems = []
    try:
        socket.getaddrinfo(_targets()[0][1].split("/")[2], 443)
    except OSError as e:
        problems.append(f"DNS gitlab.int: {e}")
    for name, url in _targets():
        err = _http(url)
        if err:
            problems.append(f"{name}: {err}")
    # wt0 — только подсказка к реальной недоступности: хост с прямым корп-доступом (adas-zomb-4, 04.12) живёт без
    # NetBird, и безусловное «wt0 нет» модель чата принимала за упавшую сеть («подними NetBird на gmktec»)
    if problems and not os.path.exists("/sys/class/net/wt0"):
        problems.insert(0, "интерфейса wt0 нет (NetBird не поднят)")
    return {"ok": not problems, "problems": problems}


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M")


def _post(ctx, text: str) -> bool:
    mm = ctx.services.mattermost
    target = ctx.settings.get("notify.channel")
    if ctx.dry_run or not mm or not target:
        ctx.log.info(f"[netcheck] {text}")
        return ctx.dry_run
    try:
        mm.post(target, f"**netcheck**\n• {text}")
        return True
    except Exception as e:  # noqa: BLE001 — Mattermost тоже за wt0: повторим на следующем тике
        ctx.log.warn(f"netcheck: в канал не ушло ({type(e).__name__}) — повторю")
        return False


@registry.agent("netcheck.run")
def run(ctx, _v):
    st = json.loads(ctx.ledger.get_state("netcheck.state", "") or '{"ok": true}')
    p = probe()
    if not p["ok"]:
        ctx.log.warn("netcheck: корп недоступен — " + "; ".join(p["problems"]))
        if st.get("ok", True):
            st = {"ok": False, "since": _now(), "notified": False}
        if not st.get("notified"):
            st["notified"] = _post(
                ctx, f"❗ корп-сеть недоступна с {st['since']} UTC: {'; '.join(p['problems'])}. {FIX}"
            )
    elif not st.get("ok", True):
        # Сеть есть — сразу «ok», сообщение о восстановлении best-effort: 24.11 Mattermost отвечал 503 после
        # 5-минутного провала сети, «восстановилась» не уходило, и очередь work стояла ещё 20 мин.
        until = _now()
        _post(ctx, f"корп-сеть восстановилась: недоступна была {st.get('since', '?')} – {until[11:]} UTC")
        st = {"ok": True}
    else:
        st = {"ok": True}
    if not ctx.dry_run:
        ctx.ledger.set_state("netcheck.state", json.dumps(st))
    auth = _auth_check(ctx) if p["ok"] else {}
    return {"ok": p["ok"], "problems": p["problems"], "auth": auth}


def _auth_check(ctx) -> dict:
    """Токены Jira / GitLab / Mattermost живы: протухший токен раньше всплывал в чате ответом «по данным
    прошлого запроса» (план, этап 1, A5). Сообщает только смену состояния, как сеть."""
    res = {}
    for name, fn in (
        ("Jira", lambda: ctx.services.jira.search("assignee = currentUser()", limit=1)),
        ("GitLab", lambda: ctx.services.gitlab.cli.json("GET", "/api/v4/user")),
        ("Mattermost", lambda: ctx.services.mattermost.me()),
    ):
        try:
            svc, meth = {"Jira": ("jira", "search"), "GitLab": ("gitlab", "cli"), "Mattermost": ("mattermost", "me")}[
                name
            ]
            if not hasattr(getattr(ctx.services, svc, None), meth):  # сервиса нет (офлайн/тест) — не проверяем
                continue
            fn()
            res[name] = ""
        except Exception as e:  # noqa: BLE001
            # 5xx — сбой самого сервиса, а не токена (20.11: GitLab 500 дважды за ночь писал «обнови токен»):
            # состояние не меняем, сеть/сервис — не наша авторизация
            if 500 <= int(getattr(e, "code", 0) or getattr(e, "status", 0) or 0) < 600:
                continue
            res[name] = f"{type(e).__name__}: {str(e)[:120]}"
    prev = ctx.ledger.get_json("netcheck.auth", {})
    res = {**{k: v for k, v in prev.items() if k not in res}, **res}  # пропущенный (5xx) — как было
    for name, err in res.items():
        if err and not prev.get(name):
            _post(
                ctx,
                f"❗ {name}: авторизация не проходит — {err}. Чат по {name} отвечать не сможет; обнови токен/сессию",
            )
        elif not err and prev.get(name):
            _post(ctx, f"{name}: авторизация снова работает")
    if not ctx.dry_run:
        ctx.ledger.set_state("netcheck.auth", json.dumps(res))
    return res


netcheck = registry.pipeline("netcheck", [Produce(lambda ctx: None), run])
