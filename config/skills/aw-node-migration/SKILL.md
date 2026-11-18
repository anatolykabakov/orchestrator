---
name: aw-node-migration
description: Перевод ноды atom_app (adcu_soc_sw) с легаси-цикла atomApptoCAN_node на Appware (aw::node::Node, AddNode, подписки на шину вместо ручных вызовов). Открой, когда задача — AW-миграция ноды (эпики «AW-миграция: X», метка aw-node-migration, инициатива ADAS-52330) или хвосты AW-ноды в легаси-цикле.
---

# AW-миграция ноды atom_app — как делать

> Ориентир, не истина. При расхождении с кодом — верь коду ветки.
> ROADMAP и критерий: инициатива ADAS-52330. Статус всех нод — MCP `aw_status`.

## Референс пакета — скилл appware-migration
Шаблоны и API — не придумывать и не искать grep'ом, а брать из скилла **appware-migration** (копия из репы appware,
эталон — репа `ahb`):
- «Reference templates»: `conan/conanfile.py`, `CMakeLists.txt`, `tests/CMakeLists.txt`, `include/atom/<x>/node.h`,
  `src/node.cpp` — копировать и переименовывать `myfeature`;
- «Consumer integration (in adcu_soc_sw)» — как adcu подключает пакет и создаёт ноду в `makeNodes()`;
- «Appware & ADAS SPEC API reference»: `Node`, `Publisher`, `AppContext`, `ExecutionManager`, `.cfg` (маршрутизация
  MQTT/ITC), POD vs proto и `GenerateTopic` — для кода ноды и для обвязки контракт-теста;
- «Definition of done» и «Anti-patterns».
Отличия для пакета внутри adcu (`app/atom/<нода>`): `version = "0.0.0"`, канал `atom/adcu` (не `x.y.z@atom/stable`),
рецепт экспортирует `script/conan.sh` (`export_inrepo_packages`), CI — общий пайплайн adcu, а не свой
`.gitlab-ci.yml`; «мигрировать за один MR» из appware-migration — у нас формула: контракт → реализация → накат.

## Формула миграции — один MR, легаси не трогаем
1 тест паритета в adcu на легаси → 2 AW-нода пакетом рядом с нетронутым легаси, по умолчанию AW, откат флагом
`<нода>_legacy` (как DA) → 3 накат и разбор заездов → 4 после N чистых заездов (`aw.clean_rides`, 3, не раньше
`aw.legacy_days`, 14 дней от первого) — удаление легаси. Ступени 1–2 — разными заданиями: сначала только тест, потом
нода. Гейты между ступенями проверяет оркестратор кодом, до push.

## Нода в app/atom (по умолчанию) — пакет внутри adcu
Каталог `app/atom/<нода>/` — полноценный conan-пакет, adcu и replay берут его **как остальные пакеты** — через
`requires` в conanfile. Раскладку не придумывать: шаблон — скилл cpp-pro, `templates/module` (README, рецепт,
CMake, тесты GTest/GMock, слои чистой архитектуры); готовый пакет внутри adcu — `app/atom/rc` (ADAS-54976, !2918).
Отличия от шаблона — ниже:
```
app/atom/<нода>/conanfile.py      name=<нода>, version="0.0.0" (фиксированная: ревизию держит lock), user/channel
                                  atom/adcu, exports_sources;
                                  package() — cmake.install(); package_info() — libs, includedirs
app/atom/<нода>/CMakeLists.txt    цели ноды; install(TARGETS …); конфиг —
                                  install(DIRECTORY config/ DESTINATION share/atom/<нода>)  (деплоер atom_assets)
app/atom/<нода>/include/atom/<нода>/node.h   AWNodeConfig + AWNode
app/atom/<нода>/src/, config/<нода>.json (если у ноды есть конфиг), tests/ (нодовый тест)
conan/conanfile.py (adcu)         self.requires("<нода>/0.0.0@atom/adcu") — рядом с sea и др.
script/conan.sh                   функция export_inrepo_packages: conan export app/atom/*/ --user atom --channel adcu
                                  — из временной копии каталога ВНЕ git: хук conan-config hook_atom_git_metadata
                                  иначе включает revision_mode=scm (ревизия = коммит; незакоммиченная правка —
                                  «dirty repository» при локальной сборке); вне git — hash, ревизия = содержимое
                                  (только рецепт); её вызывают И generate_conan_lockfile, И conan install — иначе lock
                                  не найдёт пакет; бинарник собирает обычный install --build=missing
                                  Пакетов репы в закоммиченном conan.lock НЕТ: inrepo_lockfile после экспорта
                                  дописывает их точную ссылку из кэша (#rev%timestamp, conan list …#latest →
                                  conan lock add) во временную копию lock — её берут generate (итог — conan lock
                                  remove --requires="*@atom/adcu"), check и КАЖДЫЙ conan install (install_conan_deps
                                  ×3, upload_conan_deps) явным --lockfile: без него conan сам берёт conan/conan.lock
                                  рядом с рецептом — «not in lockfile». Иначе lock устаревает после
                                  любой правки пакета (ревизия — хеш исходников, стиль CI Robot), а метка времени
                                  меняется на каждый export и строгий atom:lock check не проходит (ADAS-54976)
conan/conan.lock                  НЕ править и не коммитить: lock в MR пишет CI-джоба conan-lock-update (коммит
                                  CI Robot); оркестратор перегенерирует его скриптом (config/lock) только для
                                  локальной сборки перед push и в коммит не кладёт
```
Replay пока не подключаем в задаче миграции (решение 18.11): главная проверка — контракт-тест полного цикла и
нодовый тест; пакет в replay выкладывается вручную позже. Никакого `add_subdirectory`: прод и тесты берут ноду пакетом; конфиг раскладывает `atom_assets` в
`share/atom/<нода>`; на master `upload_conan_deps` выгружает пакет вместе с остальными. Вынос в свою репу потом —
перенос каталога и канал `atom/stable`, потребители не меняются.

## Три MR: пакет + adcu + replay (отдельная репа — когда нода станет общим пакетом)
Переезд по шаблону sea / blis / rcta / ta / tsr / ahb — три репо (подробно — ROADMAP, «Шаблон переезда»):
- **пакет** `<нода>`: `conan/conanfile.py` (опции build_aw_node, build_testing, enable_debug_topics; requires
  adas-spec, appware ^2.7, metrics_helpers), `include/atom/<нода>/node.h` (`AWNodeConfig` с топиками и протоколами +
  `AWNode : atom::metrics::MeteredNode`), `src/`, `config/<нода>.json`, `tests/node_test.cpp` (ScopedAwManager +
  CaptureNode), общий CI. Образец раскладки — копируй с sea или ta, не придумывай;
- **adcu** (образец — TA, 0ec2359b3): удалить код ноды, тесты, сабмодуль; пакет в conanfile + lock (канал
  `@atom/mr-N` на время MR); `makeNodes()` — `AWNodeConfig` (IVI, debug — ITC) + `AddNode`; хендлеры и `Start()` из
  цикла — вон; контракт-тест полного цикла — здесь;
- **replay** (образец — ADAS-48508): пакет в conanfile + lock; `src/replay.cpp` — флаг `enable_<нода>_node` и
  `AddNode` с `AWNodeConfig` (ITC); путь конфига в `main.cpp` / `utils.cpp`; `tests/node_run_config.json`,
  `tests/share/atom/<пакет>/…`; интеграционный тест — `tests/zmq_can_feed.py` + `tests/test_on_off_mqtt.py`.
Репы ещё нет — каталог `atom_app/<нода>/` с той же раскладкой, перенос в репу потом без переписывания (но в replay
такая нода не попадёт).

## Контракт-тест (ступень 1)
Образец — `tests/adapter/da_full_cycle_test.cpp`: одни сценарии параметром по двум сборкам (`GraphKind::Bridge` —
легаси, `GraphKind::AwNodes` — AW), расхождение — падение одного параметра.
- В одном процессе: боевая сборка ноды, `atom::aw::execution_manager`, BSW AW-адаптер, `SimulatedVehicle`
  (`tests/adapter/simulated_vehicle.hpp`); кадровый цикл — AW-нода с таймером (`FrameLoopNode` в образце).
- Входы — как на машине: сырые CAN-кадры `FT_DBC_*` через BSW-адаптер, кадры камер — `CameraFrameAdapter`, J3 —
  `J3Adapter`. POD кадра прямо в топик ноды — это нодовый тест, не полный цикл: гейт `contract_bus` красный
  (ADAS-54976: `rc_full_cycle_test` и `node_test` пакета гоняли одно и то же).
- Выход — где его видит машина: исходящий кадр (`CanArbitrator::Fill`), MQTT `/assist/...`, ITC-топик.
- Сценарии — из паспорта: каждый вызов `Handle_*` — вход, каждая публикация — выход; плюс крайние случаи.
- Проверять только входы и выходы на шине, не внутренности ноды (иначе тест повторит реализацию легаси).
- Ступень 1: в `INSTANTIATE_TEST_SUITE_P` только легаси — он зелёный, это контракт нынешнего поведения.
- Ступень 2: добавить AW-параметр в список; fixture, сценарии и проверки не менять — оркестратор сверяет дифф теста
  с коммитом контракта.
- Тест — в существующей системе adcu: `tests/adapter/` (CMake там же), ctest гоняет verify.

## Сначала — паспорт, не grep
`aw_node_passport(node)` (MCP orcgitlab) даёт КАЖДЫЙ вызов ноды из легаси-цикла `atomApptoCAN_node.cpp` со строкой и
функцией (`Start`, `Process`, BSW/Fuze-хендлер), входные кадры и есть ли они на шине, мосты, файлы, тесты. Файл ~3000
строк: вручную вызовы пропускают (DOF: 3 по grep `dof_node->`, на деле 14 — через `detail::PushData(dof_node, …)`).
План закрывает **каждый** вызов из паспорта: заменён подпиской / публикацией или удалён с причиной.
Чего нет в паспорте — сначала рунбуки (навигаторы по готовой документации): runbook-adcu_soc_sw (слой нод atom_app,
адаптеры, conan/lock, тесты полного цикла, IVI/MQTT) и runbook-appware (нода, `.cfg`, тест ноды, QoS); grep — последним.

## Критерий «мигрирована» (ADAS-52330) — для пути AW, проверяется кодом (гейт criterion)
1. AW-класс наследует `atom::aw::node::Node`, зарегистрирован `aw_manager->AddNode(...)` в `makeNodes()`.
2. У AW-ноды 0 ручных вызовов из легаси-цикла: жизненный цикл ведёт `aw_manager`, входы — подписки.
3. Ключ `<нода>` (по умолчанию true) строит AW-ноду; легаси-нода не тронута и переехала на `<нода>_legacy`
   (по умолчанию false) — её вызовы в легаси-цикле остаются, под её указателем.
4. Взаимоисключение: фабрика AW возвращает false, если легаси построен (обе пишут в одни топики / кадры).
5. Мост-шим AW-ноды удалён.

## Шаблон
- Конструктор: `(atom::aw::context::AppContext& context, Config config)` как у AW-нод в `makeNodes()`; создаётся
  в той же лямбде `makeNodeFromConfigOrDefault(confDoc, "<ключ>", …)`, ключ конфига не менять.
- **Входы CAN** — BSW AW-адаптер уже публикует: `FT_DBC_VehicleData`, `Chassis_ADC23`, `Chassis_TX_ADC23`,
  `Entertainment_ADC23`, `Powertrain_ADC23`, радары (`FT_TDA4_FrontRadarObjectData`, `CornerRadarObjectData`[_R]),
  IMU, GNSS, USS (`app/atom/adapter/bsw_aw_adapter.h`). Нода подписывается на его топик вместо `Handle_*` из
  хендлера цикла. Топик и тип — смотри, как публикует адаптер (`can_adapter`, `radar_adapter`).
- **Кадры камер** — `CameraFrameAdapter` (`app/atom/adapter/camera_frame_adapter.h`) публикует `CameraFrame` в ITC
  без копирования (через `FrameManager`), кабинную — `DccCameraFrameTopic()`. Вместо `PushImage` / `HandleImage` /
  `SendFrame` по `ch_id` из колбэка камеры — подписка; канал камеры — из кадра.
- **J3** — `J3Adapter` публикует `CamObjectsList`, `VisionLaneMarkList`, TSR/TLR, freespace… вместо
  `S_Vision*_ImplReceived`.
- **Выходы** — публикация в ITC; наружу (MQTT `/assist/...`) — профиль шины `common/aw_mqtt_bus.h` (QoS 1, retain,
  без дублей), как у остальных ADCU-нод. Если нода писала в исходящий CAN-кадр (`Fill*Tx`) — публикует, а
  BSW-адаптер пишет в TX (`BswAwAdapter::Fill`); порядок записи в общий кадр с DA/FCW/AEB не менять.
- **Потоки** — свой `std::thread` ноды убрать: таймеры и подписки AW на пуле. Нода реального времени — свой пул
  (`<pool>_thread_parameters` + `<pool>_nodes` в `config.atom_app.cfg` atom_addon, как `da` в ADAS-54089).
- **Другие ноды** не трогать: в накат демон кладёт только правку, где меняется ровно эта нода (проверка
  «чужое не тронуто»).

## Переключатель, как DA (da / da_legacy) — для каждой ноды
```
makeNodeFromConfigOrDefault(confDoc, "<нода>_legacy", false, [this] () {   // тело — как было, легаси не трогаем
    this-><нода>_node = std::make_unique<…легаси…>(…);
});
makeNodeFromConfigOrDefault(confDoc, "<нода>", true, [this] () -> bool {
    if (this-><нода>_node != nullptr) { return false; }                     // обе одновременно не работают
    this-><нода>_aw_node = std::make_unique<atom::<нода>::AWNode>(atom::aw::zmq::GetContext(), config);
    this->aw_manager->AddNode(this-><нода>_aw_node.get());
    return true;
});
```
Откат на машине без пересборки — `"<нода>_legacy": true` в `node_run_config.json`. Шипаемый конфиг менять не
нужно: ключа `<нода>_legacy` нет — false, `<нода>` — как было. Легаси удаляется отдельным пунктом формулы
(`aw_legacy_rm`) после N чистых заездов: файлы, фабрика `<нода>_legacy`, её вызовы, параметр `legacy` теста паритета.

## Replay — пятый пункт DoD
Нода должна запускаться в replay (`adas/replay`): флаг в `config/node_run_config.json` и маршруты её входов и
выходов в `config/topics.json` (бег → ITC). Тогда сравнение «запись (легаси) против live=<нода>» на свежих бегах —
до наката, и тот же реплей на беге заезда — после. Нода внутри adcu (не в пакете) в replay не собирается — сначала
свой conan-пакет (DMS — adcu!2807, FCW — fcw!1). В replay уже: ahb, blis, ldw, lmb, localization, parking, rcta,
sea, ta, tlr, tsr, navigation.

## Тесты — паритет в adcu, свои тесты в пакете
| Уровень | Где | Что проверяет | Чем гоняется |
|---|---|---|---|
| юнит и интеграционные пакета | `app/atom/<нода>/tests/` (юнит — логика; интеграционные — нода в `ScopedAwManager` + `CaptureNode`, как `node_test` у sea) | логика AW-ноды: переходы, граничные значения, частоты публикации | ctest adcu: цель в `tests/CMakeLists.txt` и `TEST_TARGETS` — у пакета внутри adcu своего CI нет |
| паритет (полный цикл) | `tests/adapter/<нода>_full_cycle_test.cpp` adcu | на одинаковых входах легаси и AW ведут себя одинаково: сырой CAN-кадр → адаптер → нода из `makeNodes` → шина; `legacy \| aw` — настоящий легаси через переключатель | ctest adcu (verify) |

Сценарий с тем же смыслом — только на одном уровне (гейт `test_split`). Копия легаси в `tests/` не нужна: легаси живёт
в atom_app до удаления. У ноды без пакета (ещё в atom_app) юнит-тесты — `tests/<нода>` adcu.

## Записать в бег
Топик ноды попадёт в бэг, только если (1) atom_addon выводит его наружу (ITC → ZMQ/MQTT, eng-профиль) и (2) он
есть в конфиге рекордера atomset_engine_v2 (`atomset_engine/configs/base/*.json`, `topicsConfig`, подмножество
`adas_full.json`, тест `unit_tests/test_configs.py`). Нет — правка там же, образец atomset_engine_v2!209 (BLIS).

## Примеры (диффы — лучше любого описания)
- adcu!1930 — TLR на Appware; adcu!2724, !2807 — DMS в два этапа (нода из пакета, две AW-ноды);
- adcu!2841 — DA/ACC: четыре AW-ноды вместо TW-моста; adcu!2729 — переключатель `da_tw` / `da_aw`;
- adcu!2645 — LMB `LocalMapNode(ctx, Config)`; adcu!2168 — LDW без адаптера, на ADAS SPEC.

## Грабли из задач
