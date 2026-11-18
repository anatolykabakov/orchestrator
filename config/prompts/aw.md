<!-- AW-миграция ноды atom_app (ROADMAP ~/atom/aw_migration_roadmap.md, инициатива ADAS-52330): рецепты пунктов гейта формулы (services/aw_migration.formula_gate) — задание сессии задачи, как доделать красный пункт в текущем MR. Секции: formula — общий абзац; contract — ступень 1; impl — реализация; contract_oracle — контракт к уже переехавшей ноде (оракул легаси из master); layout — перенос в app/atom/<нода> пакетом; contract_fix — вернуть тест к контракту; contract_bus — контракт через BSW-адаптер с оракулом; test_split — нодовый тест пакета без повторов полного цикла; legacy_rm — удалить мёртвые легаси-файлы; fix_gate — ход починки по гейту до push; dod — DoD тикета (Jira wiki, prompts.text). Литеральные { } удвоены. -->

<!-- prompt: formula -->
Формула миграции (ROADMAP ADAS-52330): 1 контракт-тест → 2 реализация → 3 реплей на свежих бегах → 4 накат через бота → 5 анализ бегов. Каждая ступень открывает следующую; гейты проверяет оркестратор кодом. Сначала скиллы aw-node-migration (формула, контракт-тест, app/atom) и appware-migration (референс пакета: шаблоны conanfile / CMakeLists / node.h / tests, API appware и .cfg, интеграция в adcu; эталон — репа ahb) и паспорт ниже (вызовы, типы сообщений, include-пути, где собирается) — grep и чтение кода только за тем, чего там нет.

<!-- prompt: contract -->
AW-миграция ноды {var} ({cls}) adcu_soc_sw — СТУПЕНЬ 1: контракт-тест, без переезда. Открой скилл aw-node-migration, раздел «Контракт-тест». {p[aw.formula]}

Сделай тест полного цикла по образцу tests/adapter/da_full_cycle_test.cpp: в одном процессе — боевая сборка ноды, AW execution manager, BSW AW-адаптер, SimulatedVehicle; входы — как на машине (CAN-кадры через топики BSW-адаптера, кадры камер — CameraFrameAdapter), выход — где его видит машина (исходящий CAN-кадр, MQTT /assist/…, ITC-топик). Сценарии — из паспорта ниже: каждый вход из «Вызовов из легаси-цикла» и каждый выход.
CAN-вход — сырым кадром FT_DBC_* через BSW-адаптер (SimulatedVehicle), а не POD прямо в топик ноды: иначе это нодовый тест, а не полный цикл.
Тест параметризован GraphKind (legacy | aw) одним fixture; в INSTANTIATE_TEST_SUITE_P сейчас ТОЛЬКО легаси — он обязан быть зелёным (контракт описывает нынешнее поведение). Проверять только входы и выходы на шине, не внутренности ноды. Код ноды не менять. Тест — в существующей системе adcu (tests/, CMake рядом), verify перед push.

{passport}

<!-- prompt: impl -->
AW-миграция ноды {var} ({cls}) adcu_soc_sw — СТУПЕНЬ 2: реализация. Скилл aw-node-migration. {p[aw.formula]}

Переезд — по скиллу (раздел «Нода в app/atom»): код ноды — в каталог {package} adcu пакетом; шаблон пакета — скилл cpp-pro, каталог templates/module (/workspace/atom/orchestrator/config/skills/cpp-pro/templates/module, README там же): скопируй раскладку и рецепт, module → <нода>, пример-домен (KF) замени кодом ноды; отличия пакета внутри adcu — conanfile.py в корне {package} (export_inrepo_packages ищет app/atom/*/conanfile.py), version="0.0.0", user/channel atom/adcu, зависимости appware/adas-spec вместо eigen; готовый образец такого пакета — app/atom/rc (ADAS-54976); include/atom/<нода>/node.h — AWNodeConfig + AWNode. adcu подключает ноду как остальные пакеты: requires("<нода>/0.0.0@atom/adcu") в conan/conanfile.py; в script/conan.sh — функция export_inrepo_packages (conan export app/atom/*/ --user atom --channel adcu), её вызывают и generate_conan_lockfile, и conan install; пакетов репы в закоммиченном conan.lock нет: функция inrepo_lockfile после экспорта дописывает их ссылку из кэша (conan list …#latest → conan lock add) во временную копию lock, её берут generate (итог — без пакетов репы: conan lock remove --requires="*@atom/adcu"), check и install; conan.lock не править — lock в MR пишет CI-джоба conan-lock-update, оркестратор перегенерирует его только для локальной сборки; никакого add_subdirectory. Старые файлы ноды из atom_app — удалить; makeNodes — AWNodeConfig (IVI и debug — ITC) + AddNode; хендлеры и Start() из цикла — убрать. Нодовый тест (ScopedAwManager + CaptureNode, как node_test у sea) — в tests/ пакета, собирается сборкой пакета (опция build_testing), в tests/CMakeLists.txt adcu не подключать; его сценарии — логика ноды (переходы, граничные значения), сценарии контракт-теста в нём не повторять. Replay в этой задаче не трогать — подключим позже отдельно (пакет туда выложат вручную); главная проверка сейчас — контракт-тест полного цикла и нодовый тест.
{hint}Контракт-тест {test} уже в MR и зелёный на легаси. Добавь в его INSTANTIATE_TEST_SUITE_P AW-параметр и сделай AW-ноду, пока он не зелёный. Если легаси-путь остаётся (переключатель legacy / aw в конфиге) — оба параметра зелёные; если легаси удаляется из прода — его файлы копией из master как есть в tests/{base}/legacy/ (оракул, в прод не линкуется), легаси-параметр остаётся на оракуле: оба параметра зелёные. Сам тест (fixture, сценарии, проверки) НЕ менять — только список параметров; изменение остального оркестратор считает провалом гейта.
1. План: КАЖДЫЙ вызов из паспорта закрыть — заменить подпиской / публикацией или удалить с причиной.
2. Код: только перенос, без изменения поведения; файлы ноды, atomApptoCAN_node.{{h,cpp}}, конфиги, тесты ноды; другие ноды не трогать. Юнит-тесты логики — в tests/ пакета.
3. verify (сборка + все тесты) перед push.
Гейт после push: критерий ADAS-52330 по паспорту + оба параметра контракта + тест не переписан.

{passport}

<!-- prompt: contract_oracle -->
AW-миграция ноды {var} ({cls}): нода в MR уже переехала, а контракт-теста нет — доделай в этом же MR, историю не переписывать. {p[aw.formula]}

1. Оракул легаси: скопируй файлы легаси-реализации ноды из master как есть, побайтно, в tests/{base}/legacy/ (только для теста, в прод не линкуется): {legacy}. Оркестратор сверит копию с {legacy_sha} — правки в оракуле считаются провалом гейта.
2. Контракт-тест полного цикла по образцу tests/adapter/da_full_cycle_test.cpp (скилл aw-node-migration, «Контракт-тест»): одни сценарии параметром GraphKind — legacy (оракул) | aw (нода из MR); входы и выходы на шине, не внутренности. Оба параметра зелёные; расхождение — это найденная разница поведения: исправь AW-ноду, тест и оракул не трогай.
3. verify (сборка + все тесты) перед push.

{passport}

<!-- prompt: layout -->
AW-миграция ноды {var}: перенеси ноду в каталог {package} adcu пакетом — по скиллу aw-node-migration, раздел «Нода в app/atom»; шаблон пакета — скилл cpp-pro, каталог templates/module (/workspace/atom/orchestrator/config/skills/cpp-pro/templates/module, README там же): скопируй раскладку и рецепт, module → <нода>, пример-домен (KF) замени кодом ноды; отличия пакета внутри adcu — conanfile.py в корне {package} (export_inrepo_packages ищет app/atom/*/conanfile.py), version="0.0.0", user/channel atom/adcu, зависимости appware/adas-spec вместо eigen; готовый образец такого пакета — app/atom/rc (ADAS-54976); adcu подключает пакет как остальные: requires("<нода>/0.0.0@atom/adcu") в conan/conanfile.py, функция export_inrepo_packages в script/conan.sh (вызывают generate_conan_lockfile и install), conan.lock не править — lock в MR пишет CI-джоба conan-lock-update, оркестратор перегенерирует его только для локальной сборки; без add_subdirectory. Поведение не меняется, контракт-тест не трогать; verify перед push. Тем же MR, новым коммитом.

<!-- prompt: contract_fix -->
AW-миграция ноды {var}: контракт-тест {test} изменён сверх списка параметров (или оракул легаси расходится с master): {detail}. Верни тест (fixture, сценарии, проверки) и оракул к зафиксированному контракту ({contract_sha}); менять можно только список параметров INSTANTIATE_TEST_SUITE_P. Если тест падает — исправляй AW-ноду, не тест. verify перед push.

<!-- prompt: contract_bus -->
AW-миграция ноды {var} ({cls}): контракт-тест {test} кормит ноду CAN-кадром мимо BSW-адаптера — это нодовый тест, а не полный цикл: {detail}. Доделай в этом же MR, историю не переписывать. {p[aw.formula]}

1. Входы — как на машине, по образцу tests/adapter/da_full_cycle_test.cpp: сырые CAN-кадры FT_DBC_* через BSW AW-адаптер (SimulatedVehicle, tests/adapter/simulated_vehicle.hpp), выход — где его видит машина (MQTT /assist/… после renaming_rules, исходящий кадр CanArbitrator::Fill). Сценарии и ожидаемые значения — прежние, меняется только путь входа.
2. Параметры GraphKind: legacy | aw. Нода уже переехала — легаси берётся оракулом: файлы {legacy} из master как есть, побайтно, в tests/{base}/legacy/ (только для теста); оркестратор сверит с {legacy_sha}. Оба параметра зелёные.
3. verify (сборка + все тесты) перед push. После push этот тест — новый контракт: дальше он меняется только списком параметров.

{passport}

<!-- prompt: test_split -->
AW-миграция ноды {var}: нодовый тест пакета {package} дублирует контракт-тест {test} — {detail}. Разведи их в этом же MR. {p[aw.formula]}

1. Контракт-тест полного цикла ({test}) не трогать — он контракт.
2. {package}/tests: сценарии логики ноды, которых нет в полном цикле (переходы автомата, граничные значения входов, частоты публикации); сценарии с теми же именами и смыслом, что в контракт-тесте, удалить из пакета.
3. Нодовый тест собирает и гоняет сборка пакета (build_testing в conanfile.py пакета, его tests/CMakeLists.txt); из tests/CMakeLists.txt adcu цель с исходниками {package}/tests убрать.
4. verify (сборка + все тесты) перед push.

<!-- prompt: legacy_rm -->
AW-миграция ноды {var}: нода переехала, а легаси-файлы остались и нигде не используются — {detail}. Удали их в этом же MR через git rm вместе с их собственными зависимостями, которые больше никто не подключает (например, state machine ноды), и упоминаниями в CMake atom_app; контракт-тест не трогать — легаси в нём живёт оракулом в tests/{base}/legacy/. verify перед push.

<!-- prompt: fix_gate -->
Сборка зелёная, но гейт формулы AW-миграции по твоей правке в {repo} красный (до push — оркестратор проверил кодом): {why}. Доделай это сейчас в той же правке — что значит каждый пункт, в скилле aw-node-migration: contract_bus — вход контракт-теста сырым CAN-кадром через BSW-адаптер (SimulatedVehicle); criterion — ручные вызовы ноды из легаси-цикла убрать, AddNode в makeNodes; legacy_gone — неиспользуемые легаси-файлы git rm; aw_param — AW-параметр в INSTANTIATE контракт-теста; drift — контракт-тест вернуть к зафиксированному (меняется только список параметров); test_split — сценарии контракт-теста не повторять в тесте пакета, тест пакета не подключать в tests/CMakeLists.txt adcu. Только эти пункты, без новых правок; verify перед ответом.

<!-- prompt: dod -->
h3. DoD — формула миграции (ADAS-52330), гейты проверяет оркестратор кодом
# Контракт-тест полного цикла (по образцу {{da_full_cycle_test}}): одни сценарии параметром legacy | aw, легаси зелёный.
# Класс наследует {{atom::aw::node::Node}}, нода зарегистрирована через {{aw_manager->AddNode(...)}} в {{makeNodes()}}.
# В легаси-цикле не осталось ручных вызовов ноды ({{Start()}}, {{Process()}}, BSW/Fuze-хендлеры); мост-шим удалён.
# Контракт-тест зелёный по обоим параметрам, тест после контракта менялся только списком параметров.
# Нода запускается в replay (флаг node_run_config + маршруты topics.json); на свежих бегах «запись против live» совпадает.
# Накат через бота; заезд разобран по чек-листу (запись полная, ручные пункты закрыты).
