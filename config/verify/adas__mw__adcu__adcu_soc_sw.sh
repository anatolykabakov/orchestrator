#!/usr/bin/env bash
# verify-гейт adcu_soc_sw — через CI: локально ветки на appware 2.7 не линкуют `bev` (в CI зелёные).
# Рабочее дерево MR (с незакоммиченной правкой — временным коммитом) пушится во временную ветку
# orc/verify/<sha> без MR → push-пайплайн → нажимаем «build eng TDA4 SOC» → ждём (~25 мин) →
# пайплайн отменяем, ветку удаляем. Деплой/тесты на стендах в таком пайплайне только ручные.
# Локальная сборка (как CI .unit_tests) — ORC_ADCU_VERIFY=local.
set -uo pipefail
ORC_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
if [ "${ORC_ADCU_VERIFY:-ci}" = "local" ]; then
  export MAKEOPTS="-j$(nproc)"
  log=$(mktemp); trap 'rm -f "$log"' EXIT
  for target in all tests; do
    ./apmhelper.sh -b "$target" 2>&1 | tee -a "$log"
    rc=${PIPESTATUS[0]}
    if [ "$rc" -ne 0 ] || grep -qE '^make(\[[0-9]+\])?: \*\*\* .*Error|CMake Error' "$log"; then
      echo "verify: apmhelper -b $target — ошибка сборки (rc=$rc)" >&2; exit 1
    fi
  done
  exec ctest --test-dir out/tests --output-on-failure
fi
PYTHONPATH="$(dirname "$ORC_ROOT")${PYTHONPATH:+:$PYTHONPATH}" exec python3 -m orchestrator.services.ci_verify \
  --project adas/mw/adcu/adcu_soc_sw --job "build eng TDA4 SOC"
