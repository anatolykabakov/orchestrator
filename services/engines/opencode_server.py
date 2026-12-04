"""Постоянный сервер opencode для ходов демона (`opencode serve` внутри контейнера).

23.11: каждый ход был отдельным `opencode run --standalone` — свой сервер на ход, MCP (orcgitlab, orcbags)
подключался заново, и каталог инструментов приходил модели 5–8 раз за сессию (24–37% контекста, ревью сессий),
плюс «Unknown tool» на первом вызове. Через один постоянный сервер (`run --server`) на трёх ходах: каталог 1 раз
вместо 5, «Unknown tool» 0 вместо 3, 26 с вместо 43.

Отличие, которое надо держать: клиент `run`, убитый по таймауту, НЕ останавливает ход на сервере — модель
дописывала 19,6 тыс. знаков впустую. Поэтому на таймауте — `interrupt(sid)` (session.interrupt; проверено).

Сервер общий для процессов в контейнере (демон, ручные прогоны cli): состояние — `~/.local/state/orc-opencode-
server.json` (порт, пароль, pid, отпечаток конфига; 0600). Жив и конфиг не менялся — переиспользуем; иначе
поднимаем заново. Конфиг (opencode.json, агенты, плагины) сервер читает только на старте — при его смене
сервер перезапускается, когда на нём нет ходов (active() == 0). Свой порт, не 49374: там opencode хоста, путей
контейнера он не знает («Location not found»).
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import socket
import subprocess
import threading
import time

_LOCK = threading.Lock()
_STATE = os.path.expanduser("~/.local/state/orc-opencode-server.json")
_LOG = os.path.expanduser("~/.local/state/orc-opencode-server.log")
# 26.11: конфиг opencode оркестратора — свой каталог (XDG_CONFIG_HOME=~/.config/orc → ~/.config/orc/opencode):
# агенты orc-*, плагин, MCP, инструкции демона мешали ручной работе с opencode на хосте (общий home-маунт).
# Нет своего каталога (не запускали deploy/install.sh) — как раньше, ~/.config/opencode.
ORC_XDG = os.path.expanduser(os.environ.get("ORC_OPENCODE_XDG", "~/.config/orc"))


def config_dir() -> str:
    """Каталог конфига opencode, с которым ходит оркестратор."""
    own = os.path.join(ORC_XDG, "opencode")
    return own if os.path.isfile(os.path.join(own, "opencode.json")) else os.path.expanduser("~/.config/opencode")


def xdg_env() -> dict:
    """Переменные окружения для opencode оркестратора: свой XDG_CONFIG_HOME, если каталог есть, и свои данные
    (сессии) — XDG_DATA_HOME (data_home)."""
    if not config_dir().startswith(ORC_XDG):
        return {}
    return {"XDG_CONFIG_HOME": ORC_XDG, "XDG_DATA_HOME": data_home()}


ORC_DATA = os.path.expanduser(os.environ.get("ORC_OPENCODE_DATA", "~/.local/share/orc"))
SHARED_DATA = os.path.expanduser("~/.local/share")


def data_home() -> str:
    """Каталог данных opencode оркестратора. В общем ~/.local/share/opencode его сессии видел и принимал ввод
    opencode web человека (26.11 ADAS-55566: «jd» из веба посреди хода правок — ход ответил на него, итога не
    было). Первый раз база общих данных копируется сюда (sqlite backup — согласованно при живом сервере), чтобы
    сессии задач из ledger продолжились; дальше демон пишет только в свой каталог."""
    import fcntl
    import shutil
    import sqlite3

    own = os.path.join(ORC_DATA, "opencode")
    db = os.path.join(own, "opencode.db")
    if os.path.exists(db):
        return ORC_DATA
    os.makedirs(own, exist_ok=True)
    with open(os.path.join(ORC_DATA, ".migrate.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # процессы демона стартуют ходы параллельно
        if os.path.exists(db):
            return ORC_DATA
        shared = os.path.join(SHARED_DATA, "opencode")
        src = os.path.join(shared, "opencode.db")
        if os.path.exists(src):
            for sub in ("snapshot", "tool-output"):  # на них ссылается история сессий
                if os.path.isdir(os.path.join(shared, sub)):
                    shutil.copytree(os.path.join(shared, sub), os.path.join(own, sub), dirs_exist_ok=True)
            tmp = db + ".tmp"
            with sqlite3.connect(f"file:{src}?mode=ro", uri=True) as a, sqlite3.connect(tmp) as b:
                a.backup(b)
            os.replace(tmp, db)
    return ORC_DATA


def _fingerprint() -> str:
    """Отпечаток конфига opencode: opencode.json и плагины (ссылки — по цели)."""
    h = hashlib.sha1()
    for root, _dirs, files in os.walk(config_dir(), followlinks=True):
        if "node_modules" in root:
            continue
        for f in sorted(files):
            if f.endswith((".json", ".jsonc", ".js", ".ts", ".md")):
                p = os.path.join(root, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                h.update(f"{p}:{st.st_mtime_ns}:{st.st_size}".encode())
    return h.hexdigest()[:16]


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def _responds(port: int, timeout: float = 5) -> bool:
    """Сервер отвечает по HTTP — любым кодом (401 без пароля, 404 — тоже ответ). Нет ответа / таймаут — лёг."""
    import urllib.error
    import urllib.request

    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=timeout).read(1)
        return True
    except urllib.error.HTTPError:
        return True
    except (OSError, ValueError):
        return False


_PROCS: dict[int, subprocess.Popen] = {}  # свои serve: poll() прибирает зомби (демон — PID 1 без init)


def _alive(pid: int) -> bool:
    p = _PROCS.get(pid)
    if p is not None:
        return p.poll() is None
    try:
        os.kill(pid, 0)
    except (OSError, TypeError):
        return False
    try:  # зомби (вышел, но не прибран) — не живой
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return True


def _read() -> dict:
    try:
        with open(_STATE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write(d: dict) -> None:
    os.makedirs(os.path.dirname(_STATE), exist_ok=True)
    fd = os.open(_STATE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(d, f)


def _is_serve(pid: int, port) -> bool:
    """pid — именно наш `opencode serve --port <port>`: состояние лежит в общем доме и переживает рестарт контейнера,
    pid в нём — чужой процесс нового контейнера (27.11, ревью: killpg по нему бил сборку или git)."""
    if pid in _PROCS:
        return True
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmd = f.read().split(b"\0")
    except OSError:
        return False
    return b"serve" in cmd and str(port).encode() in cmd


def _stop(d: dict) -> None:
    pid = int(d.get("pid") or 0)
    if pid and _alive(pid) and _is_serve(pid, d.get("port") or ""):
        try:
            os.killpg(pid, 15)
        except OSError:
            try:
                os.kill(pid, 15)
            except OSError:
                pass
        for _ in range(50):
            if not _alive(pid):
                break
            time.sleep(0.1)
        else:  # 26.11 (ревью): не умер за 5 с — порт держит старый, новый не поднимется, а пароль в состоянии новый
            try:
                os.killpg(pid, 9)
            except OSError:
                try:
                    os.kill(pid, 9)
                except OSError:
                    pass
            for _ in range(30):
                if not _alive(pid) or not _port_open(int(d.get("port") or 0)):
                    break
                time.sleep(0.1)


PASSWORD_FILE = os.path.join(ORC_XDG, "opencode-server.password")


def _password() -> str:
    """Пароль сервера — постоянный (файл 600 в каталоге конфига оркестратора): веб-страница сессий демона (Caddy
    orc-web) подставляет его сама; раньше пароль менялся при каждом старте serve."""
    try:
        with open(PASSWORD_FILE, encoding="utf-8") as f:
            pw = f.read().strip()
        if pw:
            return pw
    except OSError:
        pass
    pw = secrets.token_urlsafe(24)
    os.makedirs(os.path.dirname(PASSWORD_FILE), exist_ok=True)
    fd = os.open(PASSWORD_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(pw)
    return pw


def session_api(srv: dict | None, method: str, path: str, body: dict | None = None):
    """Вызов HTTP API сервера opencode (сессии: заголовок, архив) → ответ или None (сервера нет / ошибка)."""
    import base64
    import urllib.request

    if not srv:
        return None
    auth = base64.b64encode(f"opencode:{srv['password']}".encode()).decode()
    req = urllib.request.Request(
        srv["url"] + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read()
        return json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001 — оформление сессии вторично
        return None


def _start(binary: str, env: dict, port: int, log=None) -> dict:
    if _port_open(port):
        # порт занят чужим (старый serve не умер, второй процесс поднял свой) — иначе в состояние лёг бы наш pid и
        # пароль при чужом сервере: каждый ход «requires a password» → --standalone (ревью 26.11)
        raise RuntimeError(f"порт {port} уже занят — не мой opencode serve")
    password = _password()
    env = {**env, "OPENCODE_SERVER_PASSWORD": password}
    env.pop("PWD", None)
    os.makedirs(os.path.dirname(_LOG), exist_ok=True)
    with open(_LOG, "ab") as out:
        p = subprocess.Popen(
            [binary, "serve", "--port", str(port), "--hostname", "127.0.0.1"],
            cwd=os.path.expanduser("~"),
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,  # своя группа: останов демона не рвёт ход посреди, останов сервера — вся группа
        )
    _PROCS[p.pid] = p
    for _ in range(200):
        if p.poll() is not None:  # сначала «жив ли наш»: открытый порт мог оказаться чужим
            raise RuntimeError(f"opencode serve вышел сразу (rc={p.returncode}), лог {_LOG}")
        if _port_open(port):
            break
        time.sleep(0.1)
    else:
        raise RuntimeError(f"opencode serve не открыл порт {port} за 20 с")
    d = {
        "pid": p.pid,
        "port": port,
        "password": password,
        "fp": _fingerprint(),
        "at": time.time(),
        "owner": os.getpid(),
    }
    _write(d)
    if log:
        log.info(f"opencode serve: поднят на 127.0.0.1:{port} (pid {p.pid})")
    return d


def ensure(binary: str, env: dict, port: int = 49480, log=None) -> dict | None:
    """→ {url, password} живого сервера (поднимет / перезапустит при смене конфига, если на нём нет ходов);
    None — сервер недоступен (вызывающий идёт по-старому, --standalone)."""
    import fcntl

    os.makedirs(os.path.dirname(_STATE), exist_ok=True)
    with _LOCK, open(_STATE + ".lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)  # демон и ручной cli — не поднимают два сервера разом (ревью 26.11)
        d = _read()
        ok = d and _alive(int(d.get("pid") or 0)) and _port_open(int(d.get("port") or 0))
        stale = ok and d.get("fp") != _fingerprint()
        try:
            # перезапуск по смене конфига — только когда ни один процесс (демон, ручной cli) не ведёт ход на сервере
            if stale and _idle():
                if log:
                    log.info("opencode serve: конфиг opencode изменился — перезапуск")
                _stop(d)
                ok = False
            if not ok:
                _stop(d) if d else None
                d = _start(binary, env, port, log)
        except Exception as e:  # noqa: BLE001 — сервер — оптимизация, не условие хода
            if log:
                log.warn(f"opencode serve: не поднялся ({e}) — ход по-старому (--standalone)")
            return None
        return {"url": f"http://127.0.0.1:{d['port']}", "password": d["password"]}


def mark_bad(srv: dict | None = None, log=None) -> None:
    """Ход через сервер упал на связи — следующий ensure поднимет сервер заново. Только тот сервер, на котором шёл
    ход (27.11, ревью: слот ждал модель часами, за это время сервер уже перезапустили — гасили новый), и под тем же
    flock, что ensure (демон и cli)."""
    import fcntl

    with _LOCK, open(_STATE + ".lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        d = _read()
        if srv and d.get("password") != srv.get("password"):
            return  # уже другой сервер — его не трогаем
        # аудит 28.11: «socket hang up» / «fetch failed» бывают разовыми — сервер жив, а killpg убивал ход второго
        # слота и ручного cli. Отвечает — не трогаем: упавший ход и так повторится standalone
        if d.get("port") and _responds(int(d["port"])):
            if log:
                log.warn("opencode serve: ход упал на связи, но сервер отвечает — не останавливаю")
            return
        _stop(d)
        try:
            os.remove(_STATE)
        except OSError:
            pass
    if log:
        log.warn("opencode serve: сервер не отвечает — остановлен, следующий ход поднимет заново")


_TURNS = _STATE + ".turns"  # LOCK_SH на время хода; LOCK_EX|NB удался — ходов нет ни в одном процессе


def _idle() -> bool:
    import fcntl

    os.makedirs(os.path.dirname(_TURNS), exist_ok=True)
    with open(_TURNS, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(f, fcntl.LOCK_UN)
        return True


class active:
    """Ход на сервере: пока такие есть (в любом процессе), перезапуск по смене конфига откладывается. 27.11 (ревью):
    счётчик был на процесс — демон перезапускал сервер посреди хода ручного cli."""

    def __enter__(self):
        import fcntl

        os.makedirs(os.path.dirname(_TURNS), exist_ok=True)
        self._f = open(_TURNS, "a")
        fcntl.flock(self._f, fcntl.LOCK_SH)
        return self

    def __exit__(self, *exc):
        self._f.close()


def interrupt(binary: str, env: dict, srv: dict, session_id: str) -> bool:
    """Остановить ход сессии на сервере (клиент убит по таймауту — сервер сам не остановится)."""
    if not session_id.startswith("ses_"):
        return False
    try:
        r = subprocess.run(
            [
                binary,
                "api",
                "session.interrupt",
                "--param",
                f"sessionID={session_id}",
                "--server",
                srv["url"],
                "-d",
                "{}",
            ],
            env={**env, "OPENCODE_PASSWORD": srv["password"]},
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return '"interrupted":true' in (r.stdout or "").replace(" ", "")


def warm(srv: dict, directory: str, timeout_s: float = 20.0, log=None) -> bool:
    """Прогреть инстанс директории на сервере: MCP-серверы подключаются ОТДЕЛЬНО для каждой директории и только после
    первого обращения к ней (~1 с). 24.11: ход в новой директории стартовал до подключения — инструменты MCP не
    попадали в набор хода, первый вызов tools.orcgitlab.* падал «Unknown tool» (ожидание в плагине перед execute не
    спасало: набор инструментов хода уже собран). GET /api/mcp?location[directory]=… — до всех connected.
    → True — готово (или MCP нет в конфиге); False — не дождались (ход идёт как раньше)."""
    import base64
    import urllib.parse
    import urllib.request

    url = f"{srv['url']}/api/mcp?" + urllib.parse.urlencode({"location[directory]": directory})
    auth = base64.b64encode(f"opencode:{srv['password']}".encode()).decode()
    deadline = time.time() + timeout_s
    seen_any = False
    while time.time() < deadline:
        try:
            req = urllib.request.Request(url, headers={"Authorization": f"Basic {auth}"})
            with urllib.request.urlopen(req, timeout=10) as r:
                data = (json.loads(r.read() or b"{}") or {}).get("data") or []
        except Exception:  # noqa: BLE001 — нет API / сервер не ответил: не мешаем ходу
            return False
        states = [((d.get("status") or {}).get("status") or "") for d in data]
        if data:
            seen_any = True
            if all(st in ("connected", "failed", "disabled", "needs_auth") for st in states):
                return True
        elif seen_any or time.time() > deadline - timeout_s + 3:  # MCP в конфиге нет — не ждём все 20 с
            return True
        time.sleep(0.25)
    if log:
        log.info(f"opencode serve: MCP в {directory} не подключился за {timeout_s:.0f} с — ход как есть")
    return False
