#!/usr/bin/env bash
# Перегенерация conan/conan.lock — как джоба conan-lock-update (.gitlab/conan_lock.yml):
# generate_conan_lockfile от текущего conanfile с базой — текущим локом. Запускается в корне репы.
set -eo pipefail  # без -u: script/env.sh читает неустановленные переменные
source script/conan.sh
out=$(mktemp)
trap 'rm -f "$out"' EXIT
rm -f "$out"
generate_conan_lockfile conan conan/conan.lock "$out"
cp "$out" conan/conan.lock
check_conan_lockfile conan conan/conan.lock
