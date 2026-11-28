"""Сторож демона на хосте (systemd user timer, раз в 10 мин): контейнер оркестратора жив и пишет лог.

Снаружи контейнера — netcheck/selfcheck живут внутри и падают вместе с ним (ночь на 12.11: restart.sh
убили посреди перезапуска, контейнер 12 ч стоял остановленным, тревоги не было).
- контейнер не запущен → `docker start` (не пересоздаём: в контейнере локальные зависимости) + строка в канал;
- запущен, но лог молчит дольше ORC_WATCHDOG_SILENT_MIN (деф. 90) → строка в канал, без перезапуска
  (долгая джоба — сборка в CI — законно молчит);
- идёт deploy/restart.sh (его stop ждёт джобу до часа) — не вмешиваемся.
- NetBird (VPN к корпу): не подключён (NeedsLogin / Management не Connected) → `netbird up --no-browser`
  в фоне (сокет демона NetBird открыт пользователю, sudo не нужен), SSO-ссылка из его вывода — в канал;
  Mattermost доступен и без VPN (time.e-kama.com — напрямую). Пока ждёт входа — повторно не запускаем.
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


def _sh(*cmd) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120)


def _post(text: str) -> str:
    """Строка в канал → id поста ('' — не ушло; True-подобно, если ушло, а id не узнали)."""
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))  # ~/atom — пакет orchestrator
    try:
        from orchestrator.services.integrations.mattermost import MattermostLive

        from orchestrator.services.identity import notify_channel

        return MattermostLive().post(CHANNEL or notify_channel(), f"**watchdog**\n• {text}") or "?"
    except Exception as e:  # noqa: BLE001 — нет сети: повторим на следующем запуске
        print(f"watchdog: в канал не ушло ({type(e).__name__}: {e})", file=sys.stderr)
        return ""


def _drop(post_id: str) -> None:
    """Удалить свой прошлый пост (устаревшая ссылка входа). Не вышло — не страшно, пост просто останется."""
    if not post_id or post_id == "?":
        return
    try:
        from orchestrator.services.integrations.mattermost import MattermostLive

        MattermostLive().delete(post_id)
    except Exception as e:  # noqa: BLE001
        print(f"watchdog: старый пост {post_id} не удалён ({type(e).__name__}: {e})", file=sys.stderr)


NB_LOG = pathlib.Path.home() / ".cache" / "orc-netbird-up.log"


def _netbird(st: dict, now: str) -> None:
    """VPN не подключён → вход через SSO: ссылка в канал; подключился — строка «подключён».
    Логика входа — services/integrations/netbird (та же, что у MCP orcgitlab.netbird для чата)."""
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))  # ~/atom — пакет orchestrator
    from orchestrator.services.integrations import netbird

    d = netbird.login()
    if d["connected"]:
        if st.get("nb_down"):
            _drop(st.get("nb_post", ""))  # ссылка входа больше не нужна
            _post(f"NetBird подключён ({now})")
        st.update(nb_down=False, nb_link="", nb_post="")
        return
    st["nb_down"] = True
    link = d.get("link", "")
    if link and link != st.get("nb_link"):
        # 28.11: ссылка новая на каждый запуск входа (раз в 10 мин, пока не войдёшь) — 57 постов за полдня. Новый
        # пост (чтобы пришло уведомление), прошлый — удалить: в канале одна живая ссылка
        pid = _post(
            f"❗ NetBird требует входа ({now}) — открой ссылку и войди: {link}\n"
            "Демон ходит в GitLab/Jira через VPN: пока не войдёшь, джобы падают по таймаутам.\n"
            + netbird.FINISH_HINT
        )
        if pid:
            _drop(st.get("nb_post", ""))
            st.update(nb_link=link, nb_post=pid)
    elif not link and not st.get("nb_link"):
        _post(
            f"❗ NetBird не подключён ({now}), ссылку на вход получить не удалось: "
            f"`netbird status` / `netbird up` на gmktec; вывод: {NB_LOG}"
        )
        st["nb_link"] = "-"


def _restarting() -> bool:
    return _sh("pgrep", "-f", "deploy/restart.sh").returncode == 0


def main() -> int:
    st = json.loads(STATE.read_text()) if STATE.exists() else {}
    now0 = dt.datetime.now().strftime("%d.%m %H:%M")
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
    sys.exit(main())
