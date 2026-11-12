---
name: runbook-ldw
description: Карта репы ldw (Lane Departure Warning): стейт-машина и appware-нода, источник линий (LocalMap / сырая камера), интеграция в adcu_soc_sw. Открой, когда задача или MR касаются ldw.
---

# ldw (LDW) — рунбук репозитория (ориентир; при расхождении верь коду)

LDW - Lane Departure Warning: стейт-машина + Appware-нода (`src/node.cpp`). Берёт линии из `LocalMap.relevant_lanes` при живом LMB, фолбэк на сырую камеру при выключенном LMB.

## Кросс-репо (важно)
Включённость ноды LMB и интеграция - НЕ в ldw, а в `adcu_soc_sw`:
`app/common/src/TDA4VH/A72/atom_app/lmb_node/lmb_bridge_node.{cpp,h}`, инстанцируется в `atomApptoCAN_node.cpp` (`lmb::LMBBridgeNode`). Устроено как у DA. Нода LMB включена по дефолту.
В самом ldw НЕТ `node_run_config.json` и `IsNodeRunning` - не выдумывай их; вопрос включённости ноды решается в `adcu_soc_sw`.
