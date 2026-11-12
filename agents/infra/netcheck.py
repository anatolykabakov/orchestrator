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

from ...core import Produce, registry

def _targets():
    from ...services import identity

    return (("GitLab", identity.gitlab_url() + "/api/v4/version"), ("Jira", identity.jira_url() + "/status"))
FIX = ("на gmktec: `netbird status`; `sudo netbird up -m https://vpn.e-kama.com:443` "
       "(если напечатал ссылку SSO — открыть, войти, дождаться Connected); README «NetBird»")


def _http(url: str, timeout: float = 8.0) -> str:
    """'' — достижим (любой HTTP-ответ), иначе причина."""
    req = urllib.request.Request(url, headers={"User-Agent": "orc-netcheck"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                         urllib.request.HTTPSHandler(context=ssl.create_default_context()))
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
    if not os.path.exists("/sys/class/net/wt0"):
        problems.append("интерфейса wt0 нет (NetBird не поднят)")
    try:
        socket.getaddrinfo(_targets()[0][1].split("/")[2], 443)
    except OSError as e:
        problems.append(f"DNS gitlab.int: {e}")
    for name, url in _targets():
        err = _http(url)
        if err:
            problems.append(f"{name}: {err}")
    return {"ok": not problems, "problems": problems}


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M")


def _post(ctx, text: str) -> bool:
    mm = getattr(ctx.services, "mattermost", None)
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
            st["notified"] = _post(ctx, f"❗ корп-сеть недоступна с {st['since']} UTC: {'; '.join(p['problems'])}. {FIX}")
    elif not st.get("ok", True):
        until = _now()
        if _post(ctx, f"корп-сеть восстановилась: недоступна была {st.get('since', '?')} – {until[11:]} UTC"):
            st = {"ok": True}
    else:
        st = {"ok": True}
    if not ctx.dry_run:
        ctx.ledger.set_state("netcheck.state", json.dumps(st))
    return {"ok": p["ok"], "problems": p["problems"]}


netcheck = registry.pipeline("netcheck", [Produce(lambda ctx: None), run])
