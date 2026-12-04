#!/usr/bin/env bash
# docker compose для контейнера оркестратора с uid/gid владельца — сборку и пересоздание делать через него:
#   deploy/compose.sh build        # образ с пользователем под мой uid/gid
#   deploy/compose.sh up -d        # пересоздать контейнер (обычный перезапуск — deploy/restart.sh)
# Зачем: docker-compose.yml берёт ${UID}/${GID}, а в bash UID — readonly и не экспортируется, GID нет вовсе →
# compose подставлял 1000. Пользователь контейнера с чужим uid не читает ~/.services_data_cache/tokens.json и
# ~/.ssh (0600) и не пишет в смонтированный HOME (04.12, adas-zomb-4: uid 1040). env — мимо readonly в bash.
set -euo pipefail
cd "$(dirname "$0")"
exec env UID="$(id -u)" GID="$(id -g)" USER="$(id -un)" docker compose "$@"
