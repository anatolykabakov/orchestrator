<!-- verify-скрипт новой репы из её CI (agents/shared/verify). Секции — маркером «prompt: имя»; в коде — prompts.render("verify.имя", ...). -->

<!-- prompt: from_ci -->
Для репы {project} нет скрипта проверки сборки (verify). Собери его из CI репы — .gitlab-ci.yml ниже. Ты в чекауте
репы (cwd): смотри README, рецепт (conan/conanfile.py, package.json, pyproject.toml), CMakeLists. Подключённые
`include:` из других проектов читай gitlab_file. Ничего не меняй — только ответ.

Что делает verify: демон запускает его в корне чекаута перед push правки (bash, cwd = репа). Код выхода 0 — сборка
и тесты зелёные, иначе правку не пушим. Поэтому:
- повтори джобы CI, которые СОБИРАЮТ и ТЕСТИРУЮТ код (build, test, unit), теми же командами и флагами; деплой,
  публикацию пакетов, docker push, релизы, линт-only и ручные (when: manual) джобы — не бери;
- переменные CI ($CI_*, секреты) не нужны: подставь то, что нужно для локальной сборки, или убери;
- `set -euo pipefail`; тесты обязательны, если они в репе есть; тестов нет — только сборка и строка
  `echo "verify: тестов в репе нет — только сборка" >&2`;
- ctest — через ctest_retry из _ctest.sh, conan-сборка с тестами — как в _conan.sh; хелперы подключай так:
  `source "${{ORC_VERIFY:-$(dirname "$0")}}/_ctest.sh"` (ORC_VERIFY — каталог хелперов);
- поддержи ORC_TEST_FILTER (фильтр тестов по имени), если раннер это умеет (ctest -R, pytest -k, jest -t).

# .gitlab-ci.yml
{ci}

# ХЕЛПЕРЫ config/verify
{helpers}

# ОБРАЗЕЦ — verify adas/replay
{example}

Строго JSON, без markdown:
{{"script": "<весь скрипт, начиная с #!/usr/bin/env bash>", "covers": "<какие джобы CI повторяет, одной строкой>"}}
