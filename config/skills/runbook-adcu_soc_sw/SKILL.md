---
name: runbook-adcu_soc_sw
description: Карта репы adcu_soc_sw (ADCU, TI TDA4VH): atom_app и ноды, потоки и планирование, топики в бэгах, сборка бэга и версии пакетов (conan, lock), сборка/тесты, грабли appware 2.7. Открой, когда задача или MR касаются adcu_soc_sw.
---

# adcu_soc_sw (ADCU, TI TDA4VH) — рунбук

> Ориентир, не истина. При расхождении с кодом — верь коду и скажи об этом.
> Выжимка из `doc/claude_generated/adcu_soc_sw/*.md` (подробности там; baseline 2026-07 — ДО миграции
> на appware 2.7 / AW-ноды navigation, сверяй с кодом ветки).
> Справочник по нодам `atom_app` ДО миграции (TW, в т.ч. старый `da_node`) — `docs/atom/<нода>.md` в ветке
> `ai-docs` (MR !1317, март 2026, не влит; в master нет): `gitlab_file` с ref `ai-docs`.

## Где что
- **A72/Linux** — ADAS-приложения (~19 процессов под execution-manager), **R5F** — сенсоры/CAN (FreeRTOS),
  **C7X** — TIDL. Карта и сборки — `doc/claude_generated/adcu_soc_sw/00_repo_map.md`.
- `app/common/src/TDA4VH/A72/atom_app/` — процесс `atom_app`:
  - `atomApptoCAN_node.cpp` — CAN TX/RX: chassis/entertainment/CAN_Receive **20 мс**, body **50 мс**
    (`create_instance`, ~:2830-2860 на ветке !2841); crash_handler только здесь.
  - `da_node.cpp` — DA/ACC на TW-мосте (tinyware). **В !2841 удалён**: DA/ACC/Control/Planner — appware-ноды
    пакета navigation (`src/adas_bridge/src/nodes/*` в репе navigation).
- `app/atom/adapter/` — адаптеры AW (`AppContext`): `can_adapter.cpp` (шасси ↔ POD), `can_arbitrator`, `bsw_aw`,
  `dof`, `dtc`, `imu`, `j3`, `rcta`, `sea`.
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
- **Lockfile** правит CI: джоба «Update conan lockfile via CI» (`.gitlab/conan_lock.yml`,
  `script/conan.sh` → `generate_conan_lockfile`/`check_conan_lockfile`). В `.gitattributes`
  `conan.lock merge=binary` — при конфликте git молча оставляет одну сторону.
- **Сборка/тесты (как CI `.unit_tests`):** `./apmhelper.sh -b all`, `./apmhelper.sh -b tests`,
  `ctest --test-dir out/tests --output-on-failure`. В релиз едет legacy Make (tinyconcerto), CMake-подсистемы
  в CI не подключены. Нужны сабмодули `depend/{sdk,fuze,app_cbb,package,…}` (вне git).
- Тесты DA: `tests/adapter/da_full_cycle_test.cpp`, `tests/adapter/simulated_vehicle.hpp`.

## Грабли
- Ветки на appware 2.7 локально не линкуют `bev` (неразрешённые символы appware) — в CI зелёные; не путать
  с поломкой MR.
- Доки `doc/claude_generated` — до миграции на AW: про da_node/TW верно для старых сборок, не для !2841+.
- Флаги: `TARGET_BUILD=release`, `-O2 -g`, warnings as errors; `BUILD_TYPE=eng/prod` на флаги не влияет (F2).
