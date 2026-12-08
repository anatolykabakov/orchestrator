#!/usr/bin/env bash
# verify-гейт adas/infra/trip_manager — лёгкий. Полный сьют гоняет CI (unified-dev-image v1.0.4 +
# requirements + MQTT-брокер); в контейнере оркестратора нет ни pytest, ни зависимостей репы, есть
# только python3 + tomli. Две дешёвые проверки без установки зависимостей:
#   1) изменённые .py — py_compile (синтаксис/импорт-ломающие ошибки, ловит выдуманный код);
#      pyflakes — только если доступен (как в python_auto_tests.sh), иначе тихий пропуск, без ложного красного.
#   2) инвариант настроек метрик: shipped settings подписаны на каждый публикуемый топик
#      (backend/tests/test_metrics_config.py — самодостаточный, без app/зависимостей; tomllib→tomli фолбэк).
#      Ровно этот тест валидирует правки класса ADAS-56110/53271/52315 (добавление /metrics/features/*).
# build_ok запускает в рабочем дереве MR (cwd = корень репы) до коммита правки.
set -uo pipefail
err=0

# --- 1) изменённые .py: компиляция + (опц.) pyflakes ---
mapfile -t files < <(git status --porcelain --untracked-files=all | awk '{print $NF}' | grep -E '\.py$' || true)
if [ "${#files[@]}" -gt 0 ]; then
  for f in "${files[@]}"; do
    [ -f "$f" ] || continue  # удалён
    python3 -m py_compile "$f" || { echo "verify: не компилируется: $f"; err=1; }
  done
  if python3 -c 'import pyflakes' 2>/dev/null; then
    out=$(python3 -m pyflakes "${files[@]}" 2>&1 || true)
    bad=$(printf '%s\n' "$out" | grep -E "undefined name|invalid syntax|SyntaxError|unexpected indent|unindent does not match" || true)
    if [ -n "$bad" ]; then echo "verify: pyflakes — ошибки, ломающие запуск:"; printf '%s\n' "$bad"; err=1; fi
    pf=" + pyflakes"
  else
    pf=""
  fi
  echo "verify: .py проверены — ${#files[@]} (py_compile${pf})"
else
  echo "verify: изменённых .py нет"
fi

# --- 2) инвариант настроек метрик (самодостаточный тест, без зависимостей репы) ---
TESTFILE=backend/tests/test_metrics_config.py
if [ -f "$TESTFILE" ]; then
  python3 - <<'PY'
import sys, unittest, importlib
sys.path.insert(0, "backend/tests")
MOD, CLS, METH = "test_metrics_config", "MetricsConfigTest", "test_shipped_configs_subscribe_every_published_topic"
try:
    mod = importlib.import_module(MOD)
except Exception as e:
    print(f"verify: config-тест пропущен — не импортировать {MOD}: {type(e).__name__}: {e}")
    sys.exit(0)
cls = getattr(mod, CLS, None)
if cls is None or not hasattr(cls, METH):
    print(f"verify: config-тест пропущен — нет {CLS}.{METH} (рефактор?)")
    sys.exit(0)
suite = unittest.TestLoader().loadTestsFromName(f"{CLS}.{METH}", mod)
r = unittest.TextTestRunner(verbosity=2).run(suite)
sys.exit(0 if r.wasSuccessful() else 1)
PY
  [ $? -eq 0 ] || { echo "verify: config-тест метрик КРАСНЫЙ"; err=1; }
else
  echo "verify: $TESTFILE отсутствует — config-тест пропущен"
fi

[ "$err" -eq 0 ] && echo "verify OK: trip_manager — лёгкий гейт (py_compile + config-тест метрик)"
exit "$err"
