#!/usr/bin/env bash
# verify-гейт adas/replay — как cpp_build + cpp_test CI: conan build с BUILD_TESTING=ON (у рецепта нет своей
# опции — флаг через extra_variables, как CMAKE_EXTRA_ARGS в CI), затем стенд на мини-бэге из LFS
# (tests/data) и ctest. 22.11: раньше гейт только собирал («тестов в репе нет») — 13 правок stand_test.cpp в
# ADAS-55182 проверил лишь CI.
set -euo pipefail
recipe=conan
[ -f conan/conanfile.py ] || recipe=.
conan build "$recipe" --build=missing -s build_type=Release \
  -c "&:tools.cmake.cmaketoolchain:extra_variables={'BUILD_TESTING': 'ON'}"
git lfs pull -I "tests/data/**"
conan atom:install   # общие зависимости туда, где их слинковал cpp_build (как в CI)
for d in build/Release build/release build; do
  if [ -f "$d/CTestTestfile.cmake" ]; then
    source "$(dirname "$0")/_ctest.sh"
    ctest_retry "$d"
    exit $?
  fi
done
echo "verify: CTestTestfile.cmake не найден (build/Release, build/release, build) — тесты не прогнаны" >&2
exit 1
