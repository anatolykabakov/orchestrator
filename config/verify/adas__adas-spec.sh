#!/usr/bin/env bash
# verify-гейт adas/adas-spec — шаги CI (gen_proto → cpp_build → cpp_test) в рабочем дереве MR:
# conan install (тесты включены, protoc из tool_requires) → gen_proto.sh (proto/POD/python из messages/)
# → cmake + сборка → ctest. Общий _conan.sh не подходит: опция тут build_tests, и сборке нужен
# сгенерированный generated/ (build() проверяет его через _validate_generated_tree).
set -euo pipefail
git submodule update --init --recursive >/dev/null
# gen_proto перезаписывает закоммиченные артефакты кодогенерации (список — _codegen_tracked_* в
# conan/conanfile.py). После прогона возвращаем их к состоянию ДО verify: в коммит уходит только
# правка кодера, а не перегенерация.
codegen=(src/adas_spec/__init__.py messages/vehicle/atom/vehicle_api.proto messages/vehicle/atom/can)
snap=$(mktemp -d)
tar -cf "$snap/codegen.tar" "${codegen[@]}" 2>/dev/null || true
restore() {
  git checkout -q -- "${codegen[@]}" 2>/dev/null || true
  git clean -qfd -- "${codegen[@]}" 2>/dev/null || true
  tar -xf "$snap/codegen.tar" 2>/dev/null || true
  rm -rf "$snap"
}
trap restore EXIT
conan install conan -of . --build=missing -o "&:build_tests=True" -s build_type=Release
# shellcheck disable=SC1091
source build/Release/generators/conanbuild.sh
bash scripts/gen_proto.sh
cmake . -G Ninja -B build/Release \
  -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_TOOLCHAIN_FILE=build/Release/generators/conan_toolchain.cmake \
  -DBUILD_TESTS=ON
cmake --build build/Release --parallel "${CMAKE_BUILD_PARALLEL:-4}"
source "$(dirname "$0")/_ctest.sh"
ctest_retry build/Release -j 4
