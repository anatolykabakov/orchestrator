"""NetBird (корп-VPN vpn.e-kama.com) — статус и вход по SSO-ссылке без терминала.

Корп-доступ (GitLab/Jira) идёт через NetBird на хосте (интерфейс wt0). Слетел (NeedsLogin) — нужен вход по
SSO: `netbird up` печатает ссылку и ЖДЁТ входа; процесс нельзя прерывать до «Connected», иначе вход не
применится (README, «NetBird»). Поэтому `netbird up --no-browser` запускается отделённым процессом
(start_new_session) — живёт сам, пока человек не войдёт; ссылка — из его вывода. Сокет демона NetBird открыт
пользователю — sudo не нужен.

Где можно — на хосте (бинарь и /var/run/netbird.sock). В контейнере демона их нет, а пересоздавать его нельзя:
там заявка — файл в общем home (~/.cache/orc-netbird-request), на хосте её подхватывает systemd path-юнит
(deploy/orc-netbird.path → serve-request) и пишет статус в ~/.cache/orc-netbird-status.json.

Руками: python3 -m orchestrator.services.integrations.netbird [status|login|serve-request]
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time

CACHE = os.path.expanduser("~/.cache")
NB_LOG = os.path.join(CACHE, "orc-netbird-up.log")
REQUEST = os.path.join(CACHE, "orc-netbird-request")
STATUS = os.path.join(CACHE, "orc-netbird-status.json")
SOCK = "/var/run/netbird.sock"


def local() -> bool:
    """NetBird доступен здесь (хост): бинарь и сокет демона."""
    return bool(shutil.which("netbird")) and os.path.exists(SOCK)


def _status_text() -> str:
    r = subprocess.run(["netbird", "status"], capture_output=True, text=True, timeout=30)
    return (r.stdout or "") + (r.stderr or "")


def is_connected(out: str) -> bool:
    return "Management: Connected" in out and "NeedsLogin" not in out


def _link() -> str:
    try:
        text = open(NB_LOG, encoding="utf-8", errors="replace").read()
    except OSError:
        return ""
    m = re.search(r"https://\S+", text)
    return m.group(0) if m else ""


def _waiting() -> bool:
    return subprocess.run(["pgrep", "-f", "netbird up --no-browser"], capture_output=True).returncode == 0


def login(wait_link_s: float = 10) -> dict:
    """Хост: подключён — {connected}; нет — запустить вход (если ещё не ждёт) и вернуть ссылку."""
    out = _status_text()
    if is_connected(out):
        return {"connected": True, "link": "", "at": time.time()}
    started = False
    import fcntl

    os.makedirs(CACHE, exist_ok=True)
    # сторож (таймер) и заявка из чата одновременно видели «не ждёт» — две `netbird up` перетирали лог со ссылкой,
    # одна из двух ссылок в канале была недействительна (ревью 26.11): запуск — под flock
    with open(os.path.join(CACHE, "orc-netbird.lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        if not _waiting():
            with open(NB_LOG, "w") as f:  # процесс ждёт входа сам — не прерывать до Connected
                subprocess.Popen(
                    ["netbird", "up", "--no-browser"], stdout=f, stderr=subprocess.STDOUT, start_new_session=True
                )
            started = True
    t0 = time.time()
    link = _link()
    while not link and time.time() - t0 < wait_link_s:
        time.sleep(0.5)
        link = _link()
    state = "NeedsLogin" if "NeedsLogin" in out else "не подключён"
    return {"connected": False, "link": link, "started": started, "state": state, "at": time.time()}


def serve_request() -> dict:
    """Хост, по заявке из контейнера (systemd path-юнит): login() → файл статуса."""
    d = login()
    os.makedirs(CACHE, exist_ok=True)
    tmp = STATUS + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, STATUS)
    return d


def request(timeout_s: float = 25) -> dict:
    """Контейнер: заявка хосту и ожидание свежего статуса (новее заявки)."""
    os.makedirs(CACHE, exist_ok=True)
    t0 = time.time()
    with open(REQUEST, "w") as f:
        f.write(str(t0))
    while time.time() - t0 < timeout_s:
        try:
            d = json.load(open(STATUS, encoding="utf-8"))
            if float(d.get("at", 0)) >= t0:
                return d
        except (OSError, ValueError):
            pass
        time.sleep(1)
    return {"connected": None, "link": "", "error": "хост не ответил на заявку (не установлен orc-netbird.path?)"}


def check(wait_s: float = 0) -> dict:
    """Статус и, если нужно, вход; wait_s > 0 — ждать подключения (после входа по ссылке) до wait_s секунд."""
    get = login if local() else request
    d = get()
    t0 = time.time()
    while d.get("connected") is False and wait_s and time.time() - t0 < wait_s:
        time.sleep(10)
        d = get()
    return d


# 28.11: ссылка входа — PKCE с redirect_uri=http://localhost:53000: после подтверждения браузер человека идёт на
# localhost СВОЕЙ машины («не удаётся получить доступ к сайту»), а код ждёт `netbird up` на gmktec. Флага
# --use-device-code в NetBird 0.81.5 нет. Довести вход: адрес той страницы (с ?code=&state=) прислать в чат —
# finish() отдаёт его ожидающему `netbird up` на localhost хоста (контейнер демона — network_mode: host).
FINISH_HINT = (
    "Если после подтверждения браузер открыл http://localhost:53000/… с ошибкой «не удаётся получить доступ» — это "
    "нормально: скопируй адрес из строки браузера целиком и пришли в чат с @qwen («@qwen netbird <адрес>»), вход "
    "завершится на gmktec. Ссылка живёт несколько минут."
)
CALLBACK = re.compile(r"^http://(?:localhost|127\.0\.0\.1):53000/?\?(?=.*\bcode=)(?=.*\bstate=)[\w\-.~%&=+/]+$")


def finish(callback: str, wait_s: float = 30) -> dict:
    """Адрес страницы, куда SSO вернул браузер (http://localhost:53000/?code=…&state=…) → тому же адресу на
    localhost хоста, где его ждёт `netbird up`; затем ждать подключения до wait_s."""
    import urllib.error
    import urllib.request

    url = (callback or "").strip().strip("<>`'\"")
    if not CALLBACK.match(url):
        return {"connected": None, "link": "", "error": "нужен адрес вида http://localhost:53000/?code=…&state=… целиком"}
    try:
        urllib.request.urlopen("http://127.0.0.1:53000/" + url.split("/", 3)[3].lstrip("/"), timeout=15).read()
    except urllib.error.HTTPError:
        pass  # netbird отвечает своей страницей — код принят или нет, решит статус
    except OSError as e:
        return {
            "connected": None,
            "link": "",
            "error": f"на gmktec вход уже не ждёт ({type(e).__name__}) — ссылка устарела, нужна новая: этот же вызов без callback",
        }
    return check(wait_s)


def render(d: dict) -> str:
    if d.get("connected"):
        return "NetBird подключён: корп-сеть (GitLab, Jira) доступна."
    if d.get("connected") is None:
        return f"NetBird: статус не получен — {d.get('error', '')}"
    if d.get("link"):
        return (
            f"NetBird не подключён ({d.get('state', '')}). Открой ссылку и войди (почта atom.team + 2ФА): {d['link']}\n"
            "Вход ждёт сам — после входа сеть поднимется через несколько секунд; проверить — этот же вызов ещё раз.\n"
            + FINISH_HINT
        )
    return f"NetBird не подключён ({d.get('state', '')}), ссылку получить не удалось — вывод: {NB_LOG}"


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "serve-request":
        print(render(serve_request()))
    elif cmd == "login":
        print(render(check()))
    else:
        print("подключён" if local() and is_connected(_status_text()) else render(check()))
