"""Сторож демона на хосте (systemd user timer, раз в 10 мин): контейнер оркестратора жив и пишет лог.

Снаружи контейнера — netcheck/selfcheck живут внутри и падают вместе с ним (ночь на 12.11: restart.sh
убили посреди перезапуска, контейнер 12 ч стоял остановленным, тревоги не было).
- контейнер не запущен → `docker start` (не пересоздаём: в контейнере локальные зависимости) + строка в канал;
- запущен, но лог молчит дольше ORC_WATCHDOG_SILENT_MIN (деф. 90) → строка в канал, без перезапуска
  (долгая джоба — сборка в CI — законно молчит);
- идёт deploy/restart.sh (его stop ждёт джобу до часа) — не вмешиваемся.
- NetBird (VPN к корпу): не подключён (NeedsLogin / Management не Connected) → хранитель входа (тот же файл,
  `--netbird-keeper`, отдельный процесс): держит `netbird up --no-browser` живым (сокет демона NetBird открыт
  пользователю, sudo не нужен), SSO-ссылка — в одном посте канала, правится на свежую, пока не войдёшь;
  подключился — пост удаляется. Mattermost доступен и без VPN (time.e-kama.com — напрямую).
Сообщения — один раз на событие (состояние в ~/.cache/orc-watchdog.json).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import subprocess
import sys

NAME = os.environ.get("ORC_CONTAINER", "orchestrator")
SILENT_MIN = int(os.environ.get("ORC_WATCHDOG_SILENT_MIN", "90"))
STATE = pathlib.Path.home() / ".cache" / "orc-watchdog.json"
CHANNEL = os.environ.get("ORC_NOTIFY_CHANNEL", "")  # пусто — из settings (notify.channel)
NETBIRD_AUTO = (
    os.environ.get("ORC_WATCHDOG_NETBIRD", "0") == "1"
)  # 30.11: авто-вход выключен — keeper'ский netbird up ронял ручной device-flow (context canceled)


def _sh(*cmd) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120)


def _post(text: str) -> str:
    """Строка в канал → id поста ('' — не ушло; True-подобно, если ушло, а id не узнали)."""
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))  # ~/atom — пакет orchestrator
    try:
        from orchestrator.core.services.integrations.mattermost import MattermostLive

        from orchestrator.core.services.identity import notify_channel

        return MattermostLive().post(CHANNEL or notify_channel(), f"**watchdog**\n• {text}") or "?"
    except Exception as e:  # noqa: BLE001 — нет сети: повторим на следующем запуске
        print(f"watchdog: в канал не ушло ({type(e).__name__}: {e})", file=sys.stderr)
        return ""


def _drop(post_id: str) -> None:
    """Удалить свой прошлый пост (устаревшая ссылка входа). Не вышло — не страшно, пост просто останется."""
    if not post_id or post_id == "?":
        return
    try:
        from orchestrator.core.services.integrations.mattermost import MattermostLive

        MattermostLive().delete(post_id)
    except Exception as e:  # noqa: BLE001
        print(f"watchdog: старый пост {post_id} не удалён ({type(e).__name__}: {e})", file=sys.stderr)


NB_LOG = pathlib.Path.home() / ".cache" / "orc-netbird-up.log"


# 28.11: ссылка входа живёт, пока ждёт её `netbird up` — несколько минут, потом «context canceled». Сторож раз в
# 10 мин постил новую ссылку: к клику она почти всегда была мёртвой («не удаётся получить доступ к сайту»), а в
# канале копились посты (57 за полдня). Ссылка из чата работала — её открывали сразу. Теперь, пока VPN не
# поднят, вход держит отдельный процесс на хосте (хранитель): кончилось ожидание — сразу новый `netbird up`, и
# ссылка в ОДНОМ посте канала правится на свежую; подключился — пост удаляется, строка «подключён».
KEEPER = pathlib.Path.home() / ".cache" / "orc-netbird-keeper.json"  # {post, since}
KEEPER_ARG = "--netbird-keeper"
KEEPER_MAX_S = 24 * 3600


def _keeper_running() -> bool:
    return _sh("pgrep", "-f", f"watchdog.py {KEEPER_ARG}").returncode == 0


def _keeper_state() -> dict:
    try:
        return json.loads(KEEPER.read_text())
    except (OSError, ValueError):
        return {}


def _netbird(st: dict, now: str) -> None:
    """VPN не подключён → хранитель входа (ссылка в канал, всегда свежая); подключился — хранитель сам убирает
    пост. Логика входа — core/services/integrations/netbird (та же, что у MCP orcgitlab.netbird для чата).
    """
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))  # ~/atom — пакет orchestrator
    from orchestrator.core.services.integrations import netbird

    if netbird.is_connected(netbird._status_text()):
        if not _keeper_running() and _keeper_state().get("post"):  # хранитель умер (перезагрузка) с постом
            _drop(_keeper_state()["post"])
            KEEPER.unlink(missing_ok=True)
        st["nb_down"] = False
        return
    st["nb_down"] = True
    if not _keeper_running():
        with open(NB_LOG.with_suffix(".keeper.log"), "a") as f:
            subprocess.Popen(
                [sys.executable, str(pathlib.Path(__file__).resolve()), KEEPER_ARG],
                stdout=f,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )


def keeper() -> int:
    """Держит вход в NetBird, пока не подключились: ссылка в одном посте канала всегда от живого `netbird up`."""
    import time

    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
    from orchestrator.core.services.integrations import netbird
    from orchestrator.core.services.integrations.mattermost import MattermostLive

    ks = _keeper_state()
    since = ks.get("since") or dt.datetime.now().strftime("%d.%m %H:%M")
    post, last, t0, no_link = ks.get("post", ""), "", time.time(), 0
    while time.time() - t0 < KEEPER_MAX_S:
        d = netbird.login(wait_link_s=15)  # ожидание кончилось — запускает новый `netbird up`
        if d["connected"]:
            _drop(post)
            _post(f"NetBird подключён ({dt.datetime.now().strftime('%d.%m %H:%M')})")
            KEEPER.unlink(missing_ok=True)
            return 0
        link = d.get("link", "")
        no_link = 0 if link else no_link + 1
        text = ""
        if link and link != last:
            text = (
                f"❗ NetBird требует входа (с {since}) — открой ссылку и подтверди вход: {link}\n"
                "Ссылка в этом посте обновляется сама, пока не войдёшь. Демон ходит в GitLab/Jira через VPN — "
                "до входа джобы падают по таймаутам."
            )
        elif no_link == 8 and not last:  # ~2 мин без ссылки — сказать, что вход не запускается
            text = (
                f"❗ NetBird не подключён (с {since}), ссылку на вход получить не удалось: "
                f"`netbird status` / `netbird up` на gmktec; вывод: {NB_LOG}"
            )
        if text:
            try:
                if post and post != "?":
                    MattermostLive().update_post(post, f"**watchdog**\n• {text}")
                else:
                    post = _post(text)
            except Exception as e:  # noqa: BLE001 — пост удалили руками / сеть: новый пост
                print(f"keeper: правка поста {post} — {type(e).__name__}: {e}", file=sys.stderr)
                post = _post(text)
            if post:
                last = link or last
                KEEPER.write_text(json.dumps({"post": post, "since": since}))
        time.sleep(5)
    return 1


def _restarting() -> bool:
    return _sh("pgrep", "-f", "deploy/restart.sh").returncode == 0


def main() -> int:
    st = json.loads(STATE.read_text()) if STATE.exists() else {}
    now0 = dt.datetime.now().strftime("%d.%m %H:%M")
    if NETBIRD_AUTO:
        try:
            _netbird(st, now0)
        except Exception as e:  # noqa: BLE001 — сторож демона не должен падать из-за NetBird
            print(f"watchdog: netbird — {type(e).__name__}: {e}", file=sys.stderr)
    running = _sh("docker", "inspect", "-f", "{{.State.Running}}", NAME).stdout.strip() == "true"
    now = dt.datetime.now().strftime("%d.%m %H:%M")
    if not running:
        if _restarting():
            return 0
        r = _sh("docker", "start", NAME)
        ok = r.returncode == 0
        msg = (
            f"❗ демон был остановлен — поднял контейнер `{NAME}` ({now})"
            if ok
            else f"❗ демон остановлен и не поднимается: {(r.stderr or r.stdout).strip()[:200]}"
        )
        st["down_reported"] = bool(_post(msg)) or st.get("down_reported", False)
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(st))
        return 0 if ok else 1
    if _restarting():
        return 0  # stop в restart.sh ждёт джобу — тишина ожидаема
    last = _sh("docker", "logs", "--since", f"{SILENT_MIN}m", NAME)
    silent = not (last.stdout.strip() or last.stderr.strip())
    if silent and not st.get("silent_reported"):
        st["silent_reported"] = bool(
            _post(
                f"❗ демон молчит больше {SILENT_MIN} мин ({now}): контейнер запущен, "
                "лога нет — посмотри `docker logs orchestrator`"
            )
        )
    elif not silent and st.get("silent_reported"):
        _post(f"демон снова пишет лог ({now})")
        st["silent_reported"] = False
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(st))
    return 0


if __name__ == "__main__":
    sys.exit(keeper() if KEEPER_ARG in sys.argv[1:] else main())
