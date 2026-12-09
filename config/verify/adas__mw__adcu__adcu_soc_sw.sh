#!/usr/bin/env bash
# verify-гейт adcu_soc_sw — по умолчанию локально в контейнере (как CI .unit_tests): apmhelper -b all,
# -b tests, ctest — ~8 мин (проверено 12.11 на !2875: 15/15 тестов, bev линкуется на appware 2.7).
# ORC_ADCU_VERIFY=ci — через CI (раньше по умолчанию, когда локально не линковался `bev`): рабочее дерево
# MR (с незакоммиченной правкой — временным коммитом) пушится во временную ветку orc/verify/<sha> без MR
# → push-пайплайн → нажимаем «build eng TDA4 SOC» → ждём (~25–40 мин) → пайплайн отменяем, ветку удаляем.
set -uo pipefail
ORC_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
if [ "${ORC_ADCU_VERIFY:-local}" = "local" ]; then
  export MAKEOPTS="-j$(nproc)"
  # Чекаут демона один на все ветки, а сборка инкрементальная: out/obj от другой ветки (!2841 с appware 2.7)
  # make не пересобирает (заголовки старого пакета на месте, флаги он не отслеживает) — линковка с другим
  # appware падает undefined reference (!2819, 12.11). Сменились conan-зависимости — out/ с нуля (ccache
  # сохраняется, пересборка быстрая).
  deps=$(cat conan/conanfile.py conan/conan.lock 2>/dev/null | sha256sum | cut -c1-16)
  if [ -d out ] && [ "$(cat out/.orc-deps 2>/dev/null)" != "$deps" ]; then
    echo "verify: conan-зависимости сменились — чищу out/" >&2
    rm -rf out
  fi
  mkdir -p out && echo "$deps" > out/.orc-deps
  # С ADAS-48256 (master 16.11) conanfile.generate() сам раскладывает пакет ft_project_depend в depend/
  # (rmdir + copy). В чекауте демона depend/{sdk,fuze,…} — симлинки на ручной чекаут (checkout_links):
  # rmtree по симлинку conan отказывается делать («Cannot call rmtree on a symbolic link») — сборка падала
  # за минуту. Такой ветке симлинки не нужны: убираем только сами ссылки (каталоги ручного чекаута целы).
  if grep -q "ft_project_depend_dep" conan/conanfile.py 2>/dev/null; then
    for d in depend/*; do
      if [ -L "$d" ]; then rm "$d"; echo "verify: убрал симлинк $d (depend раскладывает conan)" >&2; fi
    done
  fi
  log=$(mktemp); trap 'rm -f "$log"' EXIT
  for target in all tests; do
    ./apmhelper.sh -b "$target" 2>&1 | tee -a "$log"
    rc=${PIPESTATUS[0]}
    if [ "$rc" -ne 0 ] || grep -qE '^make(\[[0-9]+\])?: \*\*\* .*Error|CMake Error' "$log"; then
      echo "verify: apmhelper -b $target — ошибка сборки (rc=$rc)" >&2; exit 1
    fi
  done
  source "$(dirname "$0")/_ctest.sh"
  ctest_retry out/tests
  exit $?
fi
PYTHONPATH="$(dirname "$ORC_ROOT")${PYTHONPATH:+:$PYTHONPATH}" exec python3 -m orchestrator.core.services.vcs.ci_verify \
  --project adas/mw/adcu/adcu_soc_sw --job "build eng TDA4 SOC"
