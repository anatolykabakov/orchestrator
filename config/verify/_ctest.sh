#!/usr/bin/env bash
# ctest для verify-гейтов: прогон как обычно; упали тесты — перезапуск ТОЛЬКО упавших по одному (-j1).
# Тесты с общими файлами в /tmp и портами (логгер appware, ZMQ, da_full_cycle navigation) под параллельным
# прогоном и нагрузкой сборок демона гоняются друг с другом. Прошли по одному — гонка, verify зелёный;
# упали и по одному — сломала правка, verify красный.
# Подключение: source "$(dirname "$0")/_ctest.sh"; ctest_retry <каталог> [аргументы ctest…]
# ORC_TEST_FILTER — регэксп имён тестов (ctest -R; у gtest — Suite.Test): build_check модели гоняет только их, чтобы
# итерироваться по одному тесту без полного прогона (28.11, ревью сессий: build_check ×6 по ~15 мин за сессию).
# Гейт перед push фильтр не ставит никогда — там всегда все тесты.
ctest_retry() {
  local dir=$1; shift
  if [ -n "${ORC_TEST_FILTER:-}" ]; then
    echo "verify: только тесты по фильтру ORC_TEST_FILTER='$ORC_TEST_FILTER' (ctest -R)" >&2
    set -- "$@" -R "$ORC_TEST_FILTER"
    if [ -z "$(ctest --test-dir "$dir" -N "$@" | grep -E '^ +Test +#')" ]; then
      echo "verify: под фильтр не попал ни один тест — проверь имя (ctest -N)" >&2
      return 1
    fi
  fi
  if ctest --test-dir "$dir" --output-on-failure "$@"; then
    return 0
  fi
  echo "verify: упавшие тесты — перезапуск по одному (-j1)" >&2
  local args=() skip=0
  for a in "$@"; do  # -j N из первого прогона не переносим
    if [ "$skip" = 1 ]; then skip=0; continue; fi
    case "$a" in -j) skip=1 ;; -j*) ;; *) args+=("$a") ;; esac
  done
  ctest --test-dir "$dir" --output-on-failure --rerun-failed -j 1 "${args[@]}"
}
