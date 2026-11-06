#!/usr/bin/env bash
# verify-гейт local_map_builder: КОМПИЛЯЦИЯ (без тяжёлых bag/python тестов) — ловит сломанный
# код перед пушем фикса. build_ok запускает это в рабочем дереве MR (cwd=wt), поэтому
# делегируем родному scripts/build.sh репо (conan install --build=missing + cmake + ninja).
set -euo pipefail
exec bash scripts/build.sh
