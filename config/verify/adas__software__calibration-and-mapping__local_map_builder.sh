#!/usr/bin/env bash
# verify-гейт LMB: conan build с тестами + ctest (общий _conan.sh), затем корпус — как CI dataset_check
# (гейты gates.json; A/B против origin/master — в лог). Корпус красный — гейт красный, как в CI.
set -euo pipefail
here="$(dirname "$0")"
bash "$here/_conan.sh" "$@"
exec bash "$here/_lmb_dataset.sh"
