#!/usr/bin/env bash
# verify-гейт adas/replay — только сборка, как cpp_build CI (тестов в репе нет): conan build с теми же
# флагами CMake, что CI передаёт через CMAKE_EXTRA_ARGS (BUILD_TESTING=ON — у рецепта нет своей опции).
set -euo pipefail
recipe=conan
[ -f conan/conanfile.py ] || recipe=.
exec conan build "$recipe" --build=missing -s build_type=Release \
  -c "&:tools.cmake.cmaketoolchain:extra_variables={'BUILD_TESTING': 'ON'}"
