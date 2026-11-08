#!/usr/bin/env bash
# verify-гейт local_map_builder: СБОРКА С ТЕСТАМИ + ctest — ловит и сломанный код, и сломанное
# поведение перед пушем фикса (одной компиляции мало: правка кодера идёт с новыми юнит-тестами).
# build_ok запускает это в рабочем дереве MR (cwd=wt). Свой каталог build/Verify (в .gitignore),
# инкрементально — без rm -rf, как в scripts/build.sh; conan/cmake те же, но BUILD_TESTING=ON.
set -euo pipefail
B=build/Verify

conan install conan --output-folder="$B" --build=missing -s build_type=Release \
  -o "&:build_testing=True" -o "&:build_python_bindings=False"

toolchain="$(find "$B" -path '*/generators/conan_toolchain.cmake' -print -quit)"
if [[ -z "${toolchain}" ]]; then
  echo "conan_toolchain.cmake not found under $B" >&2
  exit 1
fi

cmake -S . -B "$B" -G Ninja \
  -DCMAKE_TOOLCHAIN_FILE="${toolchain}" \
  -DCMAKE_BUILD_TYPE=Release \
  -DBUILD_TESTING=ON \
  -DBUILD_PYTHON_BINDINGS=OFF

cmake --build "$B" --parallel 4
ctest --test-dir "$B" --output-on-failure -j 4
