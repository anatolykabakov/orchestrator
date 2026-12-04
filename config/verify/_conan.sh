#!/usr/bin/env bash
# verify-гейт conan-реп (local_map_builder, navigation, appware): conan build с тестами + ctest.
# build_ok запускает в рабочем дереве MR (cwd = корень репы). Рецепт — conan/conanfile.py или
# conanfile.py в корне (appware). conan build тесты не гоняет — их запускает ctest по каталогу сборки
# (cmake_layout → build/Release). Метка flaky исключена — как в CI local_map_builder (-LE flaky:
# lmb_node_test ждёт сообщений appware по таймауту).
set -euo pipefail
recipe=conan
[ -f conan/conanfile.py ] || recipe=.
conan build "$recipe" --build=missing -o "&:build_testing=True" -s build_type=Release
for d in build/Release build/release build; do
  if [ -f "$d/CTestTestfile.cmake" ]; then
    source "$(dirname "$0")/_ctest.sh"
    ctest_retry "$d" -j 4 -LE flaky "$@"  # доп. аргументы ctest от скрипта репы (appware: -E без брокера)
    exit $?
  fi
done
echo "verify: CTestTestfile.cmake не найден (build/Release, build/release, build) — тесты не прогнаны" >&2
exit 1
