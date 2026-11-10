---
name: runbook-local_map_builder
description: Карта репы local_map_builder (LMB): построение LocalMap из детекций J3 и одометрии, полосы, горизонт, конфиги, тесты, грабли. Открой, когда задача или MR касаются LMB или LocalMap.
---

# local_map_builder (LMB) — рунбук

> Ориентир, не истина. При расхождении с кодом — верь коду и скажи об этом.
> LMB строит LocalMap (полосы/знаки/светофоры) из детекций J3 + ego-одометрии и отдаёт в DA.

## Где что (модуль → файл → ключевые функции)
- **lane_tracker/** ⭐ ядро: трек полос, фит дуги, гистерезис.
  - `cpp/lane_tracker/src/lane_tracking.cpp` — `LaneTracker::update()` **:570** (главный цикл: наблюдения+поза → UpdateResult);
    `selectBorder()` **:1645**, `predictLane()` **:1621** (одометрический прогноз), `initFromSingleBorder()` **:1573**, `recordSideSupport()` **:1428**.
  - `cpp/lane_tracker/src/lane_fitting.cpp` — `verifyAndFitLane()` **:213** (прогрессивно короче горизонты → самый длинный, прошедший RMS/sign-check); `fitLane()` **:135** (Ceres: кривизна/смещение/угол + angle-prior из J3 a₁); `enum LaneFittingStatus` (NO_INPUT/BAD_FIT/BAD_WIDTH/BAD_CURVATURE/VALID/VALID_WIDE).
- **localmapbuilder/** фасад: `cpp/localmapbuilder/src/local_map_service.cpp` — `LocalMapService::buildMap()` **:256**, `addPose()` **:177** (детект телепорта **:189-205** → `reset()`).
- **node/** AppWare-нода (`LocalMapNode : atom::aw::node::Node`, `AppContext`; НЕ ROS): `CreateSubscription<T>(topic, Protocol::ITC, cb)` на j3-топики → `On*()`-колбэки → `service_.add*()` → `buildMap()` → паблишеры из config (`out_lanes_topic`/`out_tlr_topic`/`out_tsr_topic`/`out_local_map_topic`/`out_tracker_debug_topic`, ITC + MQTT для внешних); `cpp/node/src/convert.cpp` — `ParseRoadLine()` **:131** (J3→LMB), `FillPodHostLine()` **:325** (LMB→J3, provenance origin/status/age — output-only, см. коммент **:139**).
- **host_lane_estimator/** резервный эстиматор (если `ego_lane_estimation_algorithm != lane_tracker`) — центр из пары + гистерезис ширины.
- **common/** — `Arc`, `PolyLine`, `RoadLine/RoadLane` (types.hpp), `TemporalFilter` (N/M/K окно), `LocalMap::Builder`.
- **tlr_processor/ · tsr_processor/** — релевантный светофор / кластеры знаков + `TemporalFilter`.

## Симптом → куда смотреть
- полоса теряется / молчит при живом J3 → `lane_tracking.cpp` `selectBorder`/`update`; есть ли fallback на одну валидную границу (AVAIL.REQ.002).
- полоса прыгает по центру → `verifyAndFitLane` (:213): фит не прошёл RMS/sign-check → вернулась старая дуга.
- кривизна занижена/спрямляется → `fitLane` (:135) angle-prior (`fit_verification.angle_prior_weight`) тянет угол, теряя кривизну; `sign_check_*`.
- приор курса / одиночная граница → `initFromSingleBorder` (:1573), `single_border_weights`, `apply_curvature_gate`.
- залипание на соседней полосе → гистерезис `n_observations_to_switch_to_other_border` (велик — ~100 кадров).
- таймстемпы/свежесть/телепорт позы → `local_map_service.cpp` `addPose` (:189), `pose_jump_threshold_m`/`pose_staleness_threshold_ms`.
- знаки/светофоры не фильтруются → `tsr_processor.cpp`/`tlr_processor.cpp` + `TemporalFilter` (задержка на кадры).

## Ручки config/lmb.json (парсятся в `*::Config::loadFromJson`)
- верх: `ego_lane_estimation_algorithm` (lane_tracker|host_lane_estimator), `consistent_timestamps`, `pose_staleness_threshold_ms`, `pose_jump_threshold_m`, `lane/pose_timestamp_threshold_ms`, `raw_fallback_min_confidence`.
- `lane_tracker`: `max_prediction_interval_ms`/`max_uncorrected_interval_ms` (dead-reckoning), `border_verification`{span/x_max}, `fit_verification`{`max_postfit_rms`, `min/max_lane_width`, `max_lane_curvature`, `min_offset_from_border`, `sign_check_*`, `angle_prior_weight`, `wide_lane_*`}, `two_border_weights`/`single_border_weights`{prediction/observation/width}, `degraded_observation_prediction_weight`, relabel/wide-lane streak-ручки.

## Контракт LMB→DA
`docs/lmb_da_contract.md` — источник. Выход собирается в `buildMap()` (:256, свежесть слоёв + телепорт-гейт) → `node.cpp` публикует в ITC-топики. host_line поля (`type`/`color`/`track_status`/`life_time`, origin MARKING/ROAD_EDGE/WIDTH) заполняет `FillPodHostLine` (:325). Инвариант v1: граница с реальной разметкой НЕ должна быть достройкой от ширины.

## Требования и тесты
- `docs/requirements.md` + `docs/testing/requirements/lmb_requirements.json`; ID — `LMB.{DOMAIN}.REQ.{N}` (SYS/TIME/AVAIL/SEM/GEO/ROB/OBS/TMLY), критерий→предикат→окна. Прогон — `docs/neuroslope/tools/`.
- тесты: `cpp/tests/<модуль>/test_*.cpp` (lane_tracking, lane_fitting, host_lane_estimator, tlr/tsr_processor, localmapbuilder, node, arc, temporal_filter); `ctest -R LaneTracker -V`. Сборка — docker.

## Грабли
- fallback на одну границу/«клин» (пара сходится под бампером) — трек молчит (AVAIL.REQ.002, TMLY.REQ.003, в работе ADAS-52488).
- регресс кривизны на одиночном фите (кривые) — angle-prior vs кривизна.
- достроенная сторона (WIDTH) всё ещё публикуется, помечена VIRTUAL — v2 должен слот пустить (SEM.REQ.005/006).
- адвекция: J3-полиномы не компенсируются одометрией (TIME.REQ.002) — рассинхрон на скорости.
- clang-format: версия как в CI (pre-commit хук `clang-format -i`), локальная может расходиться.
