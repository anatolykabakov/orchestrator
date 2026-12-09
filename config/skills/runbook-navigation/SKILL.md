---
name: runbook-navigation
description: Карта репы navigation (DA/ACC): control, ACC-солверы, local_planner, state machine, мост TW/AW, потоки и таймеры, топики, симптом → куда смотреть, сборка и тесты. Открой, когда задача или MR касаются navigation или поведения DA/ACC.
---

# navigation (DA/ACC: control · planner · state machine · bridge) — рунбук

> Ориентир, не истина. При расхождении с кодом — верь коду и скажи об этом.
> Ветка feature/aw (!254): TW-граф (`DANode`, tinyware) и AW-ноды (`src/adas_bridge/src/nodes/*`, appware) живут рядом.

## Где что (модуль → файл → ключевые функции)
- **control/**: `src/control/src/control.cpp` `calculateChassisCommand()` **:217** (нет свежих данных → `nullopt`,
  без публикации **:219-224**; пороги chassis 200 ms / traj 500 ms — `control.hpp:145-146`); yaw-damp band-pass
  **:497-501** (фиксированный `DT_S=1/TIMER_HZ`); rate-limit руля по реальному dt **:562-571**. Латераль —
  PurePursuit (`USE_STANLEY_DEFAULT=false`, `control.hpp:164`); Stanley при несошедшейся оптимизации → PP.
- **ACC-солверы (OSQP)**: `src/control/src/acc_controller.cpp` — CC **:209-221**, ACC **:272-285**: не `Solved` →
  `u=min(0, prev_u)` + reset MPC (`cc_mpc_reset`/`acc_mpc_reset`); `SolvedInaccurate` у predictive = Solved (**:140**).
  Свои фолбэки: `acc_mpc.cpp:440`, `cc_mpc.cpp:187`, `predictive_acc.cpp:987-1010`; бюджет
  `solver_time_limit=0.010` s (`predictive_acc.hpp:50`).
- **local_planner/**: `acc_planner.cpp` `executePlanning()` **:794**; статус солвера → slow-exit **:1333-1334** и
  `InternalState.acc_lon_solution` **:1344**. `slow_exit_evaluator.cpp` `evaluate()` **:101**
  (SolverFail > ObjectsTimeout > NarrowLane), `isSolverInvalidTimeout()` **:146** (при lon_active,
  ≥ `solver_invalid_duration_us`=500 ms). `lateral_nudge.cpp:802` — сбой QP → `nullopt` молча.
- **da_acc_state_machine/**: `assistant_logic.cpp` `tick()` **:152** → `onTimer()` **:1045** (нет сигналов 500 ms →
  `disable()`); `handleInput(SlowExitRequest)` **:426**, `handleInput(Trajectory)` **:832**. `Assistant.cpp`:
  `handleLongitudinalOverride` **:276**, `handleSteering` **:1477** (lateral override по `EPS_TorsionBarTorque`
  **:1513**), `handleLaneCrossing` → SlowExit **:559**. `DAStateMachine.cpp`: `switchToAccOverride` **:383**,
  `switchToOverrideLateral` **:418**, `switchToOverrideLongitudinal` **:452**, `switchToSlowExit` **:587**.
- **adas_bridge/**: `da_node.cpp` (TW-мост): `addNode` **:308**, `em_.start` **:520-526**, `publishToGraph`
  **:555-642**; `da_topic_adapter.cpp` TW→AW **:101-145**. AW-ноды: `nodes/control_aw_node.cpp`,
  `acc_planner_aw_node.cpp`, `data_processor_aw_node.cpp`, `assistant_aw_node.cpp`. `conversions.cpp`:
  ChassisCommand **:1117/1139**, Trajectory **:898/1007**, ACCPlannerState **:1587/1758** (solver_status **:1783**).
- **data_processing/**: `bias_calibrator.cpp` `update()` **:34**, stationary **:167**, moving steering **:219**;
  bias руля/yaw потребляет `control.cpp:304-307, 488`.

## Потоки/таймеры/QoS (TW vs AW) — ключ к регрессам после миграции
- Частоты: Control 100 Hz (`control.hpp:150`), ACCPlanner 50, DataProcessor 50, Assistant 50 + debug 10.
- **TW** (`src/common/include/atom/tinyware/tinyware.hpp`): поток на ноду, `SCHED_RR` prio 98 (**:580-583**, rc не
  проверяется — без CAP_SYS_NICE молча не применится); цикл messages→timers→params→`sleep 1ms` (**:600-606**);
  очередь неограниченная; таймер `next += interval` — после затыка тики **догоняются пачкой** (~1 ms шаг).
- **AW**: `ScheduleTimer` (`control_aw_node.cpp:138`, `acc_planner_aw_node.cpp:197`, `data_processor_aw_node.cpp:98`,
  `assistant_aw_node.cpp:106/111`). Приоритеты/число потоков в репе не задаются; пул appware по умолчанию
  **8 потоков** (`aw/execution_manager.h` `DEFAULT_NUMBER_OF_THREADS_IN_THREAD_POOL`, conan-кэш appware).
  Семантика skip/catch-up AW-таймера не проверена. `KEEP_LAST(1)+DROP_OLDEST` только на 4 подписках Control
  (`control_aw_node.cpp:41-47`); AW-Control ставит chassis `timestamp_us = nowMicros` при приёме (**:69**).
- Код, создающий AW-ноды и пул (main/executor), — вне репы (adcu_soc_sw / appware).

## Симптом → куда смотреть
- руль раскачивается → yaw-damp (`control.cpp:497`: фиксированный DT ломается при джиттере/пачках тиков),
  rate-limit по dt (**:562**), bias руля/yaw.
- рывок/пропуск команды → шаг `ChassisCommand.timestamp_us` (норма 10 ms); дыра = `nullopt` (устаревшие входы);
  пачка шагов ~1 ms = догон TW-таймера.
- провалы ACC / slow exit «SolverFail» → `ACCPlannerState.acc_lon_solution.solver_status` ≠ Solved,
  `acc_mpc_reset`/`cc_mpc_reset`; ≥500 ms подряд → SlowExitRequest.
- DA ушёл в override/slow exit → `DADebugMessages`, `/metrics/features/acc_da`, `Assistant.cpp:1477/276`.

## Топики и бэги
- В бэгах (ZMQ-зеркало): `/engineering/adcu/debug/ZMQ/navigation_api/{ChassisCommand,Trajectory,ACCPlannerState,
  VehicleControlsStatus,PlanningMode,NavigationProcessedData,NavigationSlowExitRequest,LaneDepartureStatus}`,
  `/engineering/adcu/debug/ZMQ/navigation/{DaDebug,DALaneCurvature}`, `/engineering/adcu/debug/ZMQ/DADebugMessages`,
  `/metrics/features/acc_da`. В коде AW-топики — `/vehicle/atom/adcu/navigation_api/<Type>` (`da_config.hpp:133-176`).
- Входы: `/vehicle/atom/adcu/ChassisPacket`, `…/LocalMapBuilder/LocalMap`, `…/Localization/{Odometry,FusedOdometry}`.
- Внутренние TW-топики (`navigation/chassis_command` и т.п.) в бэг не попадают.
- `navigation/DaDebug` (10 Гц) — сырая структура `DaDebugSnapshot` (`da_debug_snapshot.hpp`), `bag_read`/`bag_grep`/
  `bag_stats` её разбирают (`core/services/bags/raw.py`, 240 байт — rides, 232 — eebca02): `da_status`, `acc_status`,
  `controls.lon_active/lat_active`, `gates.*` (почему нельзя включить), `hmi.*`, `can.ADCU_DA_Mode`/`ADCU_ACC_Mode`/
  `ADCU_ACC_Ax_Req` (что ушло в CAN), `cipv_exists/cipv_distance_m`, `vehicle_speed_kmh`, `target_speed_kmh`,
  `vehicle_signal_count/age_ms`. Покадровая разметка «DA активен» и причин отказа — по нему.
  Переходы состояний DA/ACC — текстом в `/engineering/adcu/debug/ZMQ/DADebugMessages` (поле `text`,
  «[DA] Switched to Active…»).
- `/engineering/adcu/debug/ZMQ/node_health/NodeHealth` (AW) — по нодам и подпискам: `p95_cb_us`,
  `window_max_cb_us`, `max_interval_misses_total`, `dropped_total`, `conflated_total` — прямые метрики
  тайминга/перегрузки AW-нод.

## Сборка и тесты
- `conan build conan --build=missing -o "&:build_testing=True" -s build_type=Release`,
  `ctest --output-on-failure --test-dir build/release` (каталог — `release` в нижнем регистре).
- Тесты: `tests/<модуль>/`; AW — `tests/adas_bridge/da_node_aw_test.cpp`, `da_full_cycle_test.cpp`.

## Грабли
- Replay: солверы ограничены wall-clock (`disable_solver_time_limit`, `acc_mpc.hpp:58`) — статусы солвера в
  replay могут отличаться от машины; сравнивать по бэгам, не по реплею.
- Пакеты `…@atom/mr-254` собираются из merge-ref MR (`refs/merge-requests/254/merge`) — хеша может не быть в ветке.
- Если реплеится planner state, `DANode` не запускает Assistant (`da_node.cpp:290`).
- `da_topic_adapter` публикует AW-сообщения из TW-потока (`da_node.cpp:541`).

## Грабли из задач

- Отладочные поля /navigation/DaDebug едут в бэг через protobuf adas-spec (DaDebugSnapshot): поле, которого нет в navigation_api.proto или которое не перенесено в convertToPOD/convertFromPOD (src/adas_bridge/src/conversions.cpp), молча теряется и в бэге всегда показывает дефолт. Проверка — round-trip тест DaDebugSnapshotConversion.RoundTripsThroughProtobufWire, ctest -R conversions. (ADAS-54775)
- Версия conan-пакета adas-spec берётся из git-тега репы: после мержа в main пакет ещё не опубликован, и бампить пин в navigation (conanfile.py) не на что, пока не выпущен тег. Порядок: MR в adas-spec → тег/релиз → бамп пина и заполнение конверсии в navigation. (ADAS-54775)
- Ноды DA/ACC в appware тикают полную частоту независимо от активности функции (Control 100 Гц, ACCPlanner/DataProcessor/Assistant 50 Гц при lon_active=False и lat_active ни разу) — их CPU на парковке это тактовая стоимость нод, а не стоимость манёвра; проверяй по NodeHealth (частота тиков, пропуски, p95), а не по статусу функции. (ADAS-55753)
