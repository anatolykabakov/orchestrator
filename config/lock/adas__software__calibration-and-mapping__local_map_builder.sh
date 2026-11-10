#!/usr/bin/env bash
# Перегенерация lockfile'ов local_map_builder после смены пина (bump_deps, слияние).
# Два lock: conan/conan.lock (по умолчанию) и conan/conan-bag-tests.lock (сборка CI cpp_build:
# build_aw_node, build_testing, build_bag_tests). От старых lock: меняется только то, что потянул
# новый пин; неиспользуемое вычищается.
set -eo pipefail
upd() {
  local lock=$1; shift
  conan lock create conan -s build_type=Release "$@" \
    --lockfile="$lock" --lockfile-partial --lockfile-clean --lockfile-out="$lock"
}
upd conan/conan.lock
upd conan/conan-bag-tests.lock -o '&:build_aw_node=True' -o '&:build_testing=True' -o '&:build_bag_tests=True'
