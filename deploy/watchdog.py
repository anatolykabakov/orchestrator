"""Сторож демона на хосте (systemd user timer, раз в 10 мин): контейнер оркестратора жив и пишет лог.

Снаружи контейнера — netcheck/selfcheck живут внутри и падают вместе с ним (ночь на 12.11: restart.sh
убили посреди перезапуска, контейнер 12 ч стоял остановленным, тревоги не было).
- контейнер не запущен → `docker start` (не пересоздаём: в контейнере локальные зависимости) + строка в канал;
- запущен, но лог молчит дольше ORC_WATCHDOG_SILENT_MIN (деф. 90) → строка в канал, без перезапуска
  (долгая джоба — сборка в CI — законно молчит);
- идёт deploy/restart.sh (его stop ждёт джобу до часа) — не вмешиваемся.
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
CHANNEL = os.environ.get("ORC_NOTIFY_CHANNEL", "oec8yhx4s78ifqnzzaw7dqz3pr")


def _sh(*cmd) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120)


def _post(text: str) -> bool:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))  # ~/atom — пакет orchestrator
    try:
        from orchestrator.services.mattermost_live import MattermostLive

        MattermostLive().post(CHANNEL, f"**watchdog**\n• {text}")
        return True
    except Exception as e:  # noqa: BLE001 — нет сети: повторим на следующем запуске
        print(f"watchdog: в канал не ушло ({type(e).__name__}: {e})", file=sys.stderr)
        return False


def _restarting() -> bool:
    return _sh("pgrep", "-f", "deploy/restart.sh").returncode == 0


def main() -> int:
    st = json.loads(STATE.read_text()) if STATE.exists() else {}
    running = _sh("docker", "inspect", "-f", "{{.State.Running}}", NAME).stdout.strip() == "true"
    now = dt.datetime.now().strftime("%d.%m %H:%M")
    if not running:
        if _restarting():
            return 0
        r = _sh("docker", "start", NAME)
        ok = r.returncode == 0
        msg = (f"❗ демон был остановлен — поднял контейнер `{NAME}` ({now})" if ok else
               f"❗ демон остановлен и не поднимается: {(r.stderr or r.stdout).strip()[:200]}")
        st["down_reported"] = _post(msg) or st.get("down_reported", False)
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(st))
        return 0 if ok else 1
    if _restarting():
        return 0  # stop в restart.sh ждёт джобу — тишина ожидаема
    last = _sh("docker", "logs", "--since", f"{SILENT_MIN}m", NAME)
    silent = not (last.stdout.strip() or last.stderr.strip())
    if silent and not st.get("silent_reported"):
        st["silent_reported"] = _post(f"❗ демон молчит больше {SILENT_MIN} мин ({now}): контейнер запущен, "
                                      "лога нет — посмотри `docker logs orchestrator`")
    elif not silent and st.get("silent_reported"):
        _post(f"демон снова пишет лог ({now})")
        st["silent_reported"] = False
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(st))
    return 0


if __name__ == "__main__":
    sys.exit(main())
