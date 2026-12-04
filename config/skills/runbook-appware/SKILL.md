---
name: runbook-appware
description: Карта репы appware (фреймворк нод ADAS на C++17) — навигатор по её docs/ и что кусается на ADCU: execution manager и пулы потоков, нода (таймеры, подписки, параметры, aw::per), messaging (ITC/ZMQ/MQTT, QoS), Health Monitor и метрики нод, сборка, версии. Открой, когда задача или MR касаются appware или поведения нод, таймеров, публикации, тайминга на ADCU.
---

# appware — рунбук

> Ориентир, не истина: сверено с master 08412f38. При расхождении с кодом — верь коду и скажи об этом.
> Первоисточник в репе — `AGENTS.md` (корень и по каталогам) и `docs/` (архитектура, ADR); читай их по
> пути к файлам, которые трогаешь.

## Что читать по вопросу (документация репы, master dc414833)
| Вопрос | Документ |
|---|---|
| написать ноду с нуля, pub/sub, таймеры по шагам | `docs/tutorials/01-hello-node.md` … `05-timers.md`, `06-multi-node-app.md` |
| конфиг `.cfg`: протоколы, маршрутизация, пулы, `renaming_rules` | `docs/configuration.md`, `docs/tutorials/07-config-and-routing.md`, ADR-AW-009 |
| тест ноды (`ScopedAwManager`, захват публикаций) | `docs/tutorials/10-testing-your-node.md`, ADR-AW-007 |
| перевод легаси-ноды на appware: порядок и DoD | `docs/migration/Appware Migration User Guide.md`, `docs/migration/checklist.md`, скилл репы `.claude/skills/appware-migration` |
| QoS и переход на него | `docs/user-guide/qos.md`, `qos-migration.md`, `docs/tutorials/17-qos.md` |
| MQTT: retain, hello / last will, accessible MQTT | `docs/user-guide/mqtt-retain-migration.md`, `mqtt-hello-and-last-will.md`, `accessible-mqtt.md` |
| health monitor, логирование, персистентность, ошибки | `docs/user-guide/{health-monitor,logging,persistence,error-handling}.md` |
| потоки, жизненный цикл ноды, messaging изнутри | `docs/architecture/{threading-model,node-lifecycle,messaging}.md` |
| сигнатуры API | `docs/api-reference.md`, заголовки `src/aw-cpp/include/aw/` |
| симптом → причина | `docs/troubleshooting.md` |
| сборка, подключение пакетом, окружение разработчика | `docs/getting-started/{building,using-as-dependency}.md`, скилл репы `.claude/skills/cpp-dev-env` |

Ниже — то, чего в docs нет или что легко пропустить: где в коде и как ведёт себя на ADCU.

## Что это
C++17-фреймворк асинхронных распределённых приложений: ноды на strand'ах `boost::asio`, messaging
ITC / ZMQ / MQTT, логирование, Health Monitor, персистентность (`aw::per`). Цель — ADCU (aarch64,
TDA4VH); публичные заголовки потребляют `adcu_soc_sw` и navigation (AW-ноды DA/ACC).

## Где что (`src/aw-cpp/`)
- Публичный API — `include/aw/` (правила — `include/aw/AGENTS.md`), реализация — `src/`.
- Execution manager: `include/aw/execution_manager.h`, `src/execution_manager.cpp` — запуск нод, пулы
  потоков, `Startup()`.
- Нода: `include/aw/node.h` — `ScheduleTimer` (`:504`; колбэк `void()` или `(now, since_previous)`),
  подписки, `CreateParam`, `OpenKeyValueStorage`/`OpenFileStorage` (aw::per); контекст —
  `node_context.h`, исполнитель — `node_executor.h`.
- Пулы потоков: `thread_pool.h`, `thread_pool_setup.h`, конфиг — `configs/README.md:129-144`
  (`pool_thread_parameters`, `<name>_thread_parameters`, `<name>_nodes`), устаревший `thread_pool_size`
  (`config.h:125`, `:192`), дефолт 8 потоков — `defaults.h:7`.
- Messaging: `include/aw/messaging/` — `publisher.h`, `subscription.h`, `qos.h` (KEEP_LAST / KEEP_ALL),
  `qos_config.h`, `endpoint_options.h`, `defaults.h`, `protocols.h`; правила — `src/messaging/AGENTS.md`,
  контракт — ADR-AW-006 (`docs/adr/ADR-AW-006-messaging-qos.md`), ITC — ADR-AW-005.
- Health Monitor: `include/aw/health/{health_monitor.h,types.h}`, метрики — `src/health/registry.h`;
  контракт — ADR-AW-003.
- Параметры: `include/aw/parameters/{parameter_registry.h,parameter_manager.h}`; персистентность —
  `include/aw/per/`, ADR-AW-002.
- Время: `time_manager.h`, `core/simulated_clock.h` (replay), ADR-AW-008.
- Python-биндинги — `src/aw-py/`, `docs/python-bindings.md`.

## Поведение, которое кусается (проверено на ADCU и в MR navigation !254)
- **Таймер пропускает просроченные периоды** — не догоняет пачкой, как tinyware (`tm.next += interval`).
  Колбэк видит один длинный реальный dt; логика с фиксированным `1/TIMER_HZ` ошибается на этом шаге.
  Сколько пропущено — NodeHealth `timer.missed_total`, `timer.max_drift_us`.
- **Таймеры на steady-часах** с 2.7.0-rc.1 (раньше `system_clock`: сдвиг настенных часов сбивал период).
- **Ноды делят пул потоков.** По умолчанию один пул `pool` на 8 потоков (`SCHED_OTHER`): нода не имеет
  своего потока, тяжёлый колбэк соседа задерживает её тик. Свой пул и приоритет — `<name>_thread_parameters`
  + `<name>_nodes` (ADAS-54089, appware !345…!360). Назначение имени, которое не использовала ни одна нода,
  — warning на `Startup()`.
- **Параметры по умолчанию не персистентны** (`parameter_registry.h:65`: `Meta::persistent{false}`, с
  2.7.0-rc.1, appware!345): тюнинг живёт в памяти, рестарт — снова firmware JSON. Включать `persistent`
  — продуктовое решение, не правка «под комментарий».
- **QoS очереди подписки:** KEEP_LAST(depth) — старое перезаписывается (кадровые топики, вход Control),
  KEEP_ALL — издатель блокируется/получает `MESSAGING_WOULD_DROP`. `dropped_total` — потери, которых
  подписка не просила; `conflated_total` — ожидаемая перезапись KEEP_LAST.
- **Публикация trivially copyable типа без `ToProto` уходит сырой копией памяти**
  (`messaging/base_impl_publisher.h:251`); на `ITC_ZMQ` даже POD adas-spec с `ToProto` — сырой копией
  (`:150`). В бэге такой топик — байты C++-структуры конкретной сборки, protobuf-разбор не работает.

## Симптом → куда смотреть
- Колбэк ноды «запаздывает» / тики пачками или пропусками → NodeHealth ноды (`timer.*`, p95/max колбэка)
  и LinuxStats потоков `aw_pool_*`; кто ещё в пуле — конфиг `<name>_nodes`.
- Подписка теряет сообщения → `dropped_total` / `max_interval_misses_total` (`src/health/registry.h`),
  QoS подписки и издателя (`qos.h`, `endpoint_options.h`).
- Значение параметра «возвращается» после рестарта или наоборот «залипает» → `Meta::persistent` и стор
  ноды (`parameter_registry.h:191`, `:291`).
- Топик не декодируется в бэге → что публикуется: protobuf, POD adas-spec или своя структура
  (`base_impl_publisher.h`).

## Сборка, тесты, версии
- CMake 3.23+, Conan 2, Ninja; `just setup` / `just dev` / `just test` (`justfile`, `CMakePresets.json`).
  Библиотека пакетом: `conan build conan --build=missing`. ADCU — профиль `tda4vh`
  (`docs/getting-started/building.md`).
- Тесты — один бинарь `appware_tests` (GoogleTest/GMock), MQTT-тесты нужен брокер; правила —
  `src/aw-cpp/tests/AGENTS.md`.
- Код под `#if ENABLE_MQTT` — собери и `-o enable_mqtt=False`.
- Версии — теги `vX.Y.Z` (`v2.6.5`, `v2.6.6`, `v2.7.0-rc.1`, `v2.7.0-rc.2`, `v2.7.0`); пакет
  `appware/<версия>@atom/stable` публикует пайплайн тега, сборки MR — `@atom/mr-<N>`. Заметки к версиям —
  `changelog/<версия>`.

## Грабли из задач

- Однопоточный пул НЕ сохраняет порядок сообщений разных ITC-подписок одной ноды: у каждой подписки своя очередь, в strand уходит задача «разобрать очередь», публикует поток-издатель, не поток пула. Детерминированный порядок даёт только барьер после каждого сообщения (часы стенда = время записи следующего сообщения). (ADAS-55514)
