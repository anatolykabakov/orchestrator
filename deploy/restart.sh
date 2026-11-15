#!/usr/bin/env bash
# Безопасный перезапуск демона (контейнер НЕ пересоздаётся — в нём локальные зависимости).
#   1. ждёт конца ручных прогонов в контейнере (`orchestrator.cli … run …`, docker exec) — их убил бы stop;
#   2. docker stop с большим таймаутом: демон по SIGTERM не берёт новых тиков и дорабатывает текущую
#      джобу (ход модели, сборка, push), а не умирает через 10 с посреди неё;
#   3. docker start.
# Запуск: ~/atom/orchestrator/deploy/restart.sh [--no-wait]   (--no-wait — не ждать ручные прогоны)
set -euo pipefail
C=orchestrator
# Один перезапуск за раз: второй docker stop поверх идущего (13.11, 20:01) оборвал gitlab-comments между
# push и ответами в треды — правка в ветке, «Поправил» не написан.
exec 9>"/tmp/orc-restart.lock"
if ! flock -n 9; then
  echo "[restart] уже идёт другой перезапуск — жду его…"; flock 9; echo "[restart] он закончился — демон уже перезапущен"; exit 0
fi
WAIT_MANUAL=1
[ "${1:-}" = "--no-wait" ] && WAIT_MANUAL=0

manual() { docker exec "$C" sh -c 'ps -eo pid,etime,args | grep "[o]rchestrator.cli" | grep -v " daemon" || true'; }

if [ "$WAIT_MANUAL" = 1 ]; then
  while [ -n "$(manual)" ]; do
    echo "[restart] идут ручные прогоны — жду (Ctrl-C чтобы прервать, --no-wait чтобы не ждать):"
    manual | sed 's/^/    /'
    sleep 30
  done
fi

busy=$(docker logs --since 2h "$C" 2>&1 | grep -E "tick: job=|готово|loop tick:" | grep -v "job=chat\|job=gitlab-chat" | tail -1 || true)
echo "[restart] последнее в логе: ${busy:-—}"
echo "[restart] stop (демон дорабатывает текущую джобу, до 60 мин)…"
t0=$(date +%s)
docker stop -t 3600 "$C" >/dev/null
echo "[restart] остановлен за $(( $(date +%s) - t0 )) с; start…"
docker start "$C" >/dev/null
sleep 3
docker logs --since 10s "$C" 2>&1 | grep -E "entrypoint|loop: старт" || true
docker ps --filter name="$C" --format '[restart] {{.Names}}: {{.Status}}'
