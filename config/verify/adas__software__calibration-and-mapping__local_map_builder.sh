#!/usr/bin/env bash
# verify-гейт: conan build с тестами + ctest (общий для conan-реп — _conan.sh).
exec bash "$(dirname "$0")/_conan.sh"
