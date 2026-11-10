---
name: runbook-appware
description: Карта репы appware: фреймворк нод (execution manager, таймеры, подписки, QoS, NodeHealth), сборка и версии. Открой, когда задача или MR касаются appware или поведения нод/таймеров.
---

# appware (DA/ACC на ADCU) — рунбук ревью/диагностики

> Ориентир, не истина. При расхождении с кодом — верь коду и скажи об этом.

## Где что
- `da_node.cpp` — нода DriverAssist: приём EPS/LCA, переходы состояний, `deactivateDriverAssist()`.
- `safety_monitor.cpp` — мониторинг фолтов; тоже дёргает `deactivateDriverAssist()`.

## Симптом → куда смотреть
- «DA срывается на срыве EPS / LCA» → `da_node.cpp` (обработчик EPS): по чему гейтится деактивация.

## Подводные камни
- `deactivateDriverAssist(by_user=true)` на НЕ-пользовательском событии (срыв EPS, фолт) ложно
  атрибутирует причину «by user» и съедает боковой контроль. Гейтить по хендшейку, не синтетическим user-off.
- Функция вызывается из нескольких мест (`da_node`, `safety_monitor`) — правка в одном не покрывает все;
  всегда проверяй callers.
