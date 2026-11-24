#!/usr/bin/env bash
# Перегенерация conan/conan.lock appware после смены пина (bump_deps, слияние target). У appware нет CI-джобы
# lock; lock держит зависимости всех опций и профилей (gtest, benchmark, pybind11; libiconv/libbsd/autotools — не с этого
# хоста) — строим со всеми опциями и БЕЗ --lockfile-clean: только добавляется то, что потянули новые пины (старую версию
# бампнутого пакета bump_deps вычищает сам, drop_from_lock). 24.11: скрипта не было — bump adas-spec
# в appware!378 и !375 уходил человеку («нет скрипта lock»).
set -eo pipefail
conan lock create conan -s build_type=Release \
  -o "&:build_testing=True" -o "&:build_benchmarks=True" -o "&:build_health_stats_node=True" -o "&:build_python_bindings=True" \
  --lockfile=conan/conan.lock --lockfile-partial --lockfile-out=conan/conan.lock
