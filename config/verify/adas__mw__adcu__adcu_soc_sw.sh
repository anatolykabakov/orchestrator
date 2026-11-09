#!/usr/bin/env bash
# verify-гейт adcu_soc_sw: как джоба .unit_tests в .gitlab/adcu.yml — apmhelper -b all, -b tests,
# ctest в out/tests. Не script/build_wrapper.py: он после сборки собирает rootfs и пакеты для Nexus.
# apmhelper после сборки зовёт python-скрипт, и его код возврата — от python, а не от make: упавшая
# сборка может вернуть 0. Поэтому вывод сборки дополнительно проверяется на ошибки make/CMake.
set -uo pipefail
export MAKEOPTS="-j$(nproc)"  # как в CI
log=$(mktemp)
trap 'rm -f "$log"' EXIT
for target in all tests; do
  ./apmhelper.sh -b "$target" 2>&1 | tee -a "$log"
  rc=${PIPESTATUS[0]}
  if [ "$rc" -ne 0 ] || grep -qE '^make(\[[0-9]+\])?: \*\*\* .*Error|CMake Error' "$log"; then
    echo "verify: apmhelper -b $target — ошибка сборки (rc=$rc)" >&2
    exit 1
  fi
done
exec ctest --test-dir out/tests --output-on-failure
