#!/usr/bin/env bash
# Безопасный перезапуск демона (контейнер НЕ пересоздаётся — в нём локальные зависимости).
#   1. ждёт конца ручных прогонов в контейнере (`orchestrator.cli … run …`, docker exec) — их убил бы stop;
#   2. docker stop с большим таймаутом: демон по SIGTERM не берёт новых тиков и дорабатывает текущую
#      джобу (ход модели, сборка, push), а не умирает через 10 с посреди неё;
#   3. docker start.
# Запуск: ~/atom/orchestrator/deploy/restart.sh [--no-wait] [--now]
#   --no-wait — не ждать ручные прогоны в контейнере (они оборвутся);
#   --now     — не ждать и текущую джобу демона: stop -t 30 (джоба прервётся, незаконченный merge/rebase
#               в чекауте демон снимет сам — core/services/vcs/repo.abort_unfinished).
set -euo pipefail
C=orchestrator
# Один перезапуск за раз: второй docker stop поверх идущего (13.11, 20:01) оборвал gitlab-comments между
# push и ответами в треды — правка в ветке, «Поправил» не написан.
exec 9>"/tmp/orc-restart.lock"
if ! flock -n 9; then
  echo "[restart] уже идёт другой перезапуск — жду его…"; flock 9; echo "[restart] он закончился — демон уже перезапущен"; exit 0
fi
WAIT_MANUAL=1
STOP_T=3600
for a in "$@"; do
  case "$a" in
    --no-wait) WAIT_MANUAL=0 ;;
    --now) WAIT_MANUAL=0; STOP_T=30 ;;
    *) echo "[restart] неизвестный флаг: $a" >&2; exit 2 ;;
  esac
done

# Ручные прогоны — всё, что запущено через docker exec (у таких процессов PPID 0 в контейнере), а не
# потомки демона (PID 1): orchestrator.cli run, прогоны replay, сборки verify. Раньше ловился только
# orchestrator.cli, а A/B replay и сборка в /tmp обрывались молча (15.11).
# Не считаются: VS Code Server и пустые оболочки (подключённый терминал/IDE живут часами).
manual() { docker exec "$C" sh -c 'ps -eo pid,ppid,etime,args | awk "\$2 == 0 && \$1 != 1" \
  | grep -vE "ps -eo|vscode-server|Watch (installed|machine)|[0-9:-]+ +(/bin/|/usr/bin/)?(ba|z)?sh$" || true'; }

if [ "$WAIT_MANUAL" = 1 ]; then
  while [ -n "$(manual)" ]; do
    echo "[restart] идут ручные прогоны — жду (Ctrl-C чтобы прервать, --no-wait чтобы не ждать):"
    manual | sed 's/^/    /'
    sleep 30
  done
fi

busy=$(docker logs --since 2h "$C" 2>&1 | grep -E "tick: job=|готово|loop tick:" | grep -v "job=chat\|job=gitlab-chat" | tail -1 || true)
echo "[restart] последнее в логе: ${busy:-—}"
if [ "$STOP_T" -gt 60 ]; then
  echo "[restart] stop (демон дорабатывает текущую джобу, до 60 мин)…"
else
  echo "[restart] stop --now: текущая джоба прерывается через ${STOP_T} с"
fi
t0=$(date +%s)
docker stop -t "$STOP_T" "$C" >/dev/null
echo "[restart] остановлен за $(( $(date +%s) - t0 )) с; start…"
docker start "$C" >/dev/null
sleep 3
docker logs --since 10s "$C" 2>&1 | grep -E "entrypoint|loop: старт" || true
docker ps --filter name="$C" --format '[restart] {{.Names}}: {{.Status}}'
