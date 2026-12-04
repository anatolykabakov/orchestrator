---
name: runbook-adcu_soc_sw
description: Карта репы adcu_soc_sw (ADCU, TI TDA4VH) — навигатор по готовой документации (doc/claude_generated, doc/mqtt, docs appware) и дельта после миграции на AW: слой нод atom_app (makeNodes, легаси-цикл, BSW/камерный/J3-адаптеры), пакеты в репе (app/atom, conan, lock), тесты полного цикла, IVI/MQTT, потоки, топики в бэгах, версии. Открой, когда задача или MR касаются adcu_soc_sw.
---

# adcu_soc_sw (ADCU, TI TDA4VH) — рунбук

> Ориентир, не истина. При расхождении с кодом — верь коду и скажи об этом.
> Выжимка из `doc/claude_generated/adcu_soc_sw/*.md` (подробности там; baseline 2026-07 — ДО миграции
> на appware 2.7 / AW-ноды navigation, сверяй с кодом ветки).
> Справочник по нодам `atom_app` ДО миграции (TW, в т.ч. старый `da_node`) — `docs/atom/<нода>.md` в ветке
> `ai-docs` (MR !1317, март 2026, не влит; в master нет): `gitlab_file` с ref `ai-docs`.

## Что читать по вопросу (сначала документ, потом код)
Дистиллят v3 (`doc/claude_generated/adcu_soc_sw/`, июль 2026) — ДО миграции на AW: устройство платформы, сборки и
диагностики верно; про слой нод atom_app — смотри дельту ниже.

| Вопрос | Документ |
|---|---|
| карта репы, сборочные системы, тулчейны, компоненты | `doc/claude_generated/adcu_soc_sw/00_repo_map.md` |
| слои, зависимости, god-модули, точки отказа | `doc/claude_generated/adcu_soc_sw/10_architecture.md` |
| boot, процессы, потоки, периоды, IPC, память | `doc/claude_generated/adcu_soc_sw/20_runtime_model.md` |
| сенсорные цепочки, пороги устаревания, дедлайны | `doc/claude_generated/adcu_soc_sw/30_sensors_and_chains.md` |
| DTC, дебаунс, логирование | `doc/claude_generated/adcu_soc_sw/40_diagnostics_logging.md` |
| что едет в образ, профили сборки, автозапуск | `doc/claude_generated/adcu_soc_sw/50_build_deploy_image.md` |
| известные находки и открытые вопросы «только на плате» | `doc/claude_generated/FINDINGS.md`, `doc/claude_generated/NEEDS_LIVE.md` |
| MQTT на ADCU: брокер, отладка | `doc/mqtt/HowToMQTT.md`, `doc/mqtt/Troubleshooting.md` |
| appware: ноды, pub/sub, таймеры, QoS, `.cfg`, тесты нод, миграция | скилл runbook-appware → `docs/` репы appware |
| пере-дистилляция репы (обновить v3) | `doc/claude_generated/PROMPT_full_rescan.md` — протокол ре-скана |

## Слой нод atom_app после миграции на AW (дельты нет в v3)
- `app/common/src/TDA4VH/A72/atom_app/atomApptoCAN_node.cpp` — сборка процесса `atom_app`:
  - `makeNodes()` — каждая нода создаётся в лямбде `makeNodeFromConfigOrDefault(confDoc, "<ключ>", <по умолчанию>,
    …)`; AW-нода регистрируется `aw_manager->AddNode(...)`; `aw_manager->Startup()` — в `Start()`;
  - легаси-цикл: `Start()` (ручные `->Start()` нод), `Process()`, хендлеры BSW/Fuze: `FT_DBC_*_Recv`,
    `FT_DBC_Chassis_ADC23_Rx_Tx`, `*_ImplReceived` (J3 `S_Vision*`, GNSS, IMU, USS, радары `FT_FVC3_*`),
    камеры `*CameraImage_Received`. Нода мигрирована, когда здесь не осталось её ручных вызовов (критерий ADAS-52330);
  - статус всех нод кодом — MCP `aw_status`, по ноде — `aw_node_passport`.
- `app/atom/adapter/` — AW-адаптеры: `bsw_aw_adapter.h` (вход: CAN-кадры `FT_DBC_*`, радары `FT_TDA4_*Radar*`,
  IMU, GNSS, USS → поды adas-spec на ITC; выход: `Fill(*Tx)` в исходящие кадры), `can_adapter.h`,
  `can_arbitrator.h` (кто пишет в общий TX-кадр), `camera_frame_adapter.h` (`CameraFrame` zero-copy через
  `FrameManager`, кабинная — `DccCameraFrameTopic`), `j3_adapter.h` (`CamObjectsList`, `VisionLaneMarkList`, TSR/TLR,
  freespace), `dof_adapter.h`, `dtc_adapter.h`, `gnss_adapter.h`, `imu_adapter.h`, `radar_adapter.h`,
  `uss_adapter.h`, `uss_pmb_aw_bridge.h` (мост USS/PMB → parking_node).
- Конфиг нод: какие включены — `addon*/atom/etc/node_run_config.json` в репе atom_addon (сабмодуль
  `depend/atom_addon`), переопределение при сборке — `script/override_node_run_config.py` (`BUILD_NODE_RUN_CONFIG`);
  appware-конфиг процесса — `addon*/atom/etc/aw/config.atom_app.cfg` (пулы потоков `<pool>_thread_parameters` +
  `<pool>_nodes`, `renaming_rules`, debug fan-out ITC → TCP_ZMQ в eng-профиле `addon/`).
- Пакеты функций (sea, blis, rcta, tsr, tlr, ahb, ta, ldw, lmb, navigation, parking_node, dms…) — conan-зависимости
  в `conan/conanfile.py`; нода создаётся в `makeNodes()` с `AWNodeConfig` (IVI и debug — ITC внутри atom_app).
- Нода внутри репы пакетом (схема переезда, пилот RC ADAS-54976 / !2918; на master 64b523dc5 ещё нет):
  `app/atom/<нода>/` (раскладка — шаблон cpp-pro `templates/module`), подключается как остальные —
  `requires("<нода>/0.0.0@atom/adcu")`; рецепты `app/atom/*/` экспортирует `script/conan.sh` перед lock и install.

## Тесты
- Каталоги `tests/<модуль>/` (AHB, FuSa, adapter, cbd, fcw, pmb_node, tlr, tsr, dof_navigation_bridge,
  mqtt_topic_routing, sys_metrics, …), регистрация — `tests/CMakeLists.txt`; запуск — `./apmhelper.sh -b tests`,
  `ctest --test-dir out/tests --output-on-failure`.
- Полный цикл: `tests/adapter/da_full_cycle_test.cpp` — боевая сборка + AW execution manager + `CanArbitrator` +
  `SimulatedVehicle` (`tests/adapter/simulated_vehicle.hpp`), одни сценарии параметром по двум сборкам
  (`GraphKind`) — образец контракт-теста переезда (скилл aw-node-migration).
- Нодовые тесты пакетов (у sea / tsr): `ScopedAwManager` + `CaptureNode` + `AppContext("<имя>", nullopt)`, IVI в ITC.

## IVI и MQTT
- `MQTTNodeSingleton` (`app/common/src/TDA4VH/A72/common/mqtt_client.cpp`) — НЕ самописный клиент: тонкая обёртка
  легаси-нод над AW, `mqtt_subscibe` → `AppContext::AccessibleMqttSubscribe` (`mqtt_client.cpp:219`) →
  `AccessibleMqttNode::Subscribe` → `CreateSubscription(..., Protocol::MQTT)` на глобальном `atom::aw::zmq::GetContext()`.
  Значит `subscription_rules` / `renaming_rules` из `.cfg` действуют и на подписки легаси-нод (так тесты полного цикла
  переносят MQTT-вход легаси в ITC). В AW-ноде вместо обёртки — прямой `CreateSubscription(topic, Protocol::MQTT, …)`.
- Публикации ADCU в `/assist/...` — профиль шины `app/common/src/TDA4VH/A72/common/aw_mqtt_bus.h` (QoS 1, retain,
  без дублей), обёртка `common/aw_publisher.h`; снаружи топик — `vehicle/<VIN>/assist/...` (`renaming_rules`).
- Тип сообщения топика — `VehicleAssist<Путь в CamelCase>` в adas-spec `messages/vehicle/atom/vehicle_api.proto`
  (`/assist/remoteControlParking/availableState` → `VehicleAssistRemoteControlParkingAvailableState`).
- Чтобы топик попал в бэг: вывод из ITC (eng `config.atom_app.cfg`) + ключ в конфиге рекордера
  atomset_engine_v2 `atomset_engine/configs/base/*.json` (подмножество `adas_full.json`).

## Где что
- **A72/Linux** — ADAS-приложения (~19 процессов под execution-manager), **R5F** — сенсоры/CAN (FreeRTOS),
  **C7X** — TIDL. Карта и сборки — `doc/claude_generated/adcu_soc_sw/00_repo_map.md`.
- `app/common/src/TDA4VH/A72/atom_app/` — процесс `atom_app`:
  - `atomApptoCAN_node.cpp` — CAN TX/RX: chassis/entertainment/CAN_Receive **20 мс**, body **50 мс**
    (`create_instance`, ~:2830-2860 на ветке !2841); crash_handler только здесь.
  - `da_node.cpp` — DA/ACC на TW-мосте (tinyware). **В !2841 удалён**: DA/ACC/Control/Planner — appware-ноды
    пакета navigation (`src/adas_bridge/src/nodes/*` в репе navigation).
- `app/common/src/TDA4VH/R5F3_0/init/safety_node.cpp` — safety на R5F; DBC-код `.../dbcCode/Chassis/`.
- `app/common/src/TDA4VH/A72/sys_metrics/` — метрики CPU: `LinuxStats` (по потокам `atom_app` и `bev`,
  1 Гц, config `linux_stats/node/configs/sys_metrics_linux_stats_config.json`), `PerfStats` (SoC).

## Потоки и планирование (`doc/.../20_runtime_model.md`)
- 18 A72-нод — `SCHED_OTHER`, priority 12, одинаково; affinity/isolcpus/sched_setaffinity в репе нет (F23).
  Реальные приоритеты — только на плате (NEEDS-LIVE).
- ZMQ (atom::aw): HWM не задан → дефолт ~1000, счётчика потерь нет (F29). CAN RX очереди 128/64, при
  переполнении — reject + «lost!!».
- Хотспот конкурентности — `da_node` (24 mutex / 23 atomic) — актуально для сборок до !2841.

## Топики в бэгах (полезные для DA/тайминга)
- navigation: `/engineering/adcu/debug/ZMQ/navigation_api/{ChassisCommand,Trajectory,ACCPlannerState,
  VehicleControlsStatus,PlanningMode,NavigationProcessedData,LaneDepartureStatus,NavigationSlowExitRequest}`,
  `/engineering/adcu/debug/ZMQ/navigation/{DaDebug,DALaneCurvature}`, `/engineering/adcu/debug/ZMQ/DADebugMessages`.
- шасси/CAN: `/engineering/adcu/debug/ZMQ/ChassisPacket`, `/engineering/adcu/debug/ZMQ/ch/{ADCUDA,VCUChassis01,VCUAccPedal}`.
- CPU и здоровье нод: `/engineering/adcu/debug/ZMQ/LinuxStats` (per-thread `atom_app`, 1 Гц),
  `/engineering/adcu/debug/ZMQ/PerfStats` (SoC), `/engineering/adcu/debug/ZMQ/node_health/NodeHealth`.
- Набор топиков зависит от сборки (`navigation_api/PlanningMode`, `VehicleControlsStatus` — только в сборках на
  AW-нодах): сравнивая сборки, бери топики, которые есть в обеих (`bag_topics`).
- метрики: `/metrics/features/acc_da`.

## Сборка, версии, бэги
- **Сборка бэга:** `bag_build(bag)` — одним вызовом, с доказательствами. Ниже — как он это делает.
  `meta/versions_adas/*.json` → `root.commit` = коммит adcu_soc_sw. **Ненадёжно:** файл
  пишется при выгрузке, а не при записи (имя файла — время выгрузки); бывает коммит, сделанный ПОЗЖЕ начала
  бэга (ADAS-54494: бэги 10:12–10:52 с `0faf0f4b` от 10:40). Сверяй:
  - сеанс ПО — время старта процессов в `meta/logs/*/tmp_logs/redirected/<proc>_<ISO>.log` (бэги одного
    сеанса = одна сборка; перезапуск между бэгами = возможна смена сборки);
  - набор топиков: `navigation_api/PlanningMode`, `VehicleControlsStatus` публикуют только AW-ноды navigation
    (сборки после !2841), в TW-сборках их нет.
  Метаданные приходят с любым `bag_fetch` вместе с `params.json`.
- **Версии пакетов по коммиту:** `conan/conanfile.py` (`self.requires(...)`: navigation, appware, tlr,
  parking_node, …) и `conan/conan.lock` — `git_read show <commit>:conan/conanfile.py` или `gitlab_file` по ref.
  Пины вида `navigation/0.14.1-20-geebca02@atom/mr-254` — `g<hash>` = коммит в репе пакета (сборка MR —
  merge-ref `refs/merge-requests/<iid>/merge`, его может не быть в ветке).
- **Lockfile** руками не правится: CI-джобы `.conan_lock_check` / `.conan_lock_update` (`.gitlab/conan_lock.yml`,
  `script/conan.sh` → `generate_conan_lockfile` / `check_conan_lockfile`); оркестратор после правки conanfile
  перегенерирует его скриптом `config/lock/adas__mw__adcu__adcu_soc_sw.sh`. Функции `script/conan.sh`:
  `install_conan_deps` (install + деплоеры `runtime_deploy`, `atom_assets`), `generate_conan_lockfile`,
  `check_conan_lockfile`, `upload_conan_deps` (master / теги), `build_conan_lock_graph_args`. В `.gitattributes`
  `conan.lock merge=binary` — при конфликте git молча оставляет одну сторону.
- **Сборка/тесты (как CI `.unit_tests`):** `./apmhelper.sh -b all`, `./apmhelper.sh -b tests`,
  `ctest --test-dir out/tests --output-on-failure`. В релиз едет legacy Make (tinyconcerto), CMake-подсистемы
  в CI не подключены. Нужны сабмодули `depend/{sdk,fuze,app_cbb,package,…}` (вне git).
- Тесты DA: `tests/adapter/da_full_cycle_test.cpp`, `tests/adapter/simulated_vehicle.hpp`.

## Грабли
- Доки `doc/claude_generated` — до миграции на AW: про da_node/TW верно для старых сборок, не для !2841+.
- Флаги: `TARGET_BUILD=release`, `-O2 -g`, warnings as errors; `BUILD_TYPE=eng/prod` на флаги не влияет (F2).

## Грабли из задач

- В atomApptoCAN_node.cpp порядок исполнения блоков конфигурации значим: блоки, которые читают указатель на lmb_node для A/B-флага, должны стоять после блока «lmb», где нода создаётся, иначе флаг молча всегда false (подписка на LocalMap не включается). Тот же грабль уже описан для LDW — при добавлении любого нового A/B-переключателя проверять, что нужный узел уже создан. (ADAS-52487)
- Считать ноду работающей на машине можно только если шипаемый конфиг реально её включает: проверять и дефолт ключа, и оба конфига — depend/atom_addon/addon (dev) и addon_prod (prod); отсутствие ключа в конфиге = дефолт. Плюс смотреть блоки взаимоисключения legacy/appware в atom_app: при включённом legacy appware-нода может вообще не конструироваться. (ADAS-52380)
- Источник правды для версий зависимостей стенда и любых A/B-сборок — conan.lock master adcu: пины поднимать pin_requires.py --lock, а не руками и не по текущим пинам replay; расхождение локов (replay: navigation 0.14.1 / LMB 0.4.13 при master 0.16.0) делает сравнение недействительным и ломает сборку на удалённых заголовках (da_ivi_config.hpp → DAIviConfig в da_config.hpp). (ADAS-55182)
