#!/usr/bin/env bash
# Перегенерация lockfile replay после смены пина (bump_deps, слияние target): conan/conan.lock.
# От старого lock меняется только то, что потянули новые пины; неиспользуемое вычищается.
set -eo pipefail
conan lock create conan -s build_type=Release \
  --lockfile=conan/conan.lock --lockfile-partial --lockfile-clean --lockfile-out=conan/conan.lock
