#!/usr/bin/env bash
# verify-гейт python_auto_tests — лёгкий: сами тесты гоняет HIL в пайплайне adcu (auto_tests::neo-*),
# а зависимостей репы (canmatrix и др.) в контейнере нет, поэтому pytest --collect-only не запустить.
# Проверяем изменённые .py рабочего дерева: компиляция (синтаксис) и pyflakes — только ошибки, которые
# сломают импорт/запуск (неопределённое имя, синтаксис); «импорт не используется» и прочий шум не валит.
# build_ok запускает в рабочем дереве MR (cwd = корень репы) до коммита правки.
set -uo pipefail
mapfile -t files < <(git status --porcelain --untracked-files=all | awk '{print $NF}' | grep -E '\.py$' || true)
if [ "${#files[@]}" -eq 0 ]; then
  echo "verify: изменённых .py нет — проверять нечего"
  exit 0
fi
err=0
for f in "${files[@]}"; do
  [ -f "$f" ] || continue  # удалён
  python3 -m py_compile "$f" || { echo "verify: не компилируется: $f"; err=1; }
done
out=$(python3 -m pyflakes "${files[@]}" 2>&1 || true)
bad=$(printf '%s\n' "$out" | grep -E "undefined name|invalid syntax|SyntaxError|unexpected indent|unindent does not match" || true)
if [ -n "$bad" ]; then
  echo "verify: pyflakes — ошибки, ломающие запуск:"; printf '%s\n' "$bad"; err=1
fi
[ "$err" -eq 0 ] && echo "verify OK: ${#files[@]} .py — компиляция и pyflakes (без неопределённых имён)"
exit "$err"
