#!/usr/bin/env bash
# verify для adas/sys/architecture/reqs (docs/requirements): КОМПИЛЯЦИИ НЕТ — только sanity,
# что изменённые реестры (JSON) валидны. Ловит мусор от кодера; markdown правится свободно.
# build_ok запускает это в рабочем дереве MR (cwd=wt).
set -uo pipefail
err=0
while IFS= read -r f; do
  [ -f "$f" ] || continue
  python3 -c "import json,sys; json.load(open(sys.argv[1], encoding='utf-8'))" "$f" \
    || { echo "НЕВАЛИДНЫЙ JSON: $f"; err=1; }
done < <(git ls-files '*.json')
[ "$err" -eq 0 ] && echo "reqs verify OK (docs: JSON валиден)"
exit "$err"
