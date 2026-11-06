---
name: doxygen
description: Документирование C++ кода комментариями Doxygen по стилю atom/doxygen-example — \brief + подробное описание, \param/\return, документирование классов, методов, полей, enum'ов, структур и макросов. Применять при написании публичных заголовков.
---

# Doxygen-документация C++

Стиль — как в `atom/doxygen-example` (`src/dog.hpp`, `src/utility.hpp`): блочные комментарии
`/** ... */`, команды через **бэкслеш** (`\brief`, `\param`, `\return`), краткое описание +
пустая строка + развёрнутое. Документируется ПУБЛИЧНЫЙ контракт в заголовке.

## Железные правила

1. **Свой блок `/** */` — для:** класса/структуры (сам тип), каждого метода (включая
   protected/private, если поведение неочевидно), enum и его значений, именованных
   `#define`/констант, и полей с неочевидным поведением (напр. поле-состояние автомата).
   **Простые поля-члены** (смещения, скорости, флаги, счётчики) — трейлером `///<` одной
   строкой, не блоком (см. пример ниже).
2. **Формат блока:** первая строка — `\brief` одним предложением; затем ПУСТАЯ строка; затем
   1–3 предложения подробностей (что делает, предусловия, крайние случаи). Не дублировать имя
   метода — объяснять смысл и поведение.
3. **`\param <имя> <описание>`** — на каждый параметр, в порядке объявления.
4. **`\return <описание>`** — если функция что-то возвращает (для `void` — не писать).
5. **Крайние случаи — в описании:** что при пустом/некорректном входе, повторном вызове,
   в каком состоянии метод работает (для автоматов — в каком состоянии он осмыслен).
6. Файл-заголовок можно открыть `\file` + `\brief` одной строкой (назначение модуля).

## Команды (бэкслеш-стиль, как в примере)

| Команда | Назначение |
|---|---|
| `\brief` | одно предложение-резюме (затем пустая строка) |
| `\param <имя>` | описание параметра |
| `\return` | описание возвращаемого значения |
| `\note` / `\warning` | важные оговорки/предупреждения |
| `@{ \name <группа>` … `@}` | группировка связанных констант/членов |

Все описания в комментариях — ТОЛЬКО на английском (всегда). Пояснительная проза этого
скилла — для человека, но САМИ doxygen-блоки в коде пишутся по-английски, как ниже.

## Образец (класс, метод, автомат-поле, plain-структура, константы)

Блок `/** */` — на сам тип, на методы, и на поля с неочевидным поведением (напр. состояние
автомата). Простые данные (смещения, скорости, флаги) — трейлером `///<` в конце строки, НЕ
блоком: простыня из `\brief` + пустая строка + абзац на `double lateral_offset_m` — антипаттерн.

```cpp
/**
 * \brief Safe Exit Assist (SEA).
 *
 * Tracks objects approaching from the side and raises a warning when a door is
 * opened. Warnings are computed independently for the left and right sides.
 */
class SeaModule {
  public:
    /**
     * \brief Warning level for a side.
     *
     * Returns the hazard level for the requested door. Outside the ACTIVE state
     * it is always NONE. The LEFT side does not affect the RIGHT result and vice
     * versa.
     *
     * \param side The door side to query.
     *
     * \return NONE, LOW or CRITICAL based on the time to collision.
     */
    WarningLevel getWarning(DoorSide side) const;

  private:
    /**
     * \brief Current state-machine state.
     *
     * One of OFF/STANDBY/ACTIVE/ERROR; changes only through state transitions.
     */
    ModuleState state_;
};

/**
 * \brief Side object relevant to door-open warning.
 */
struct SideObject {
    double lateral_offset_m;   ///< Perpendicular distance from the vehicle side, m; non-negative.
    double closing_speed_mps;  ///< Closing speed to the door, m/s; >0 approaching, <=0 ignored.
    bool   is_active;          ///< Whether the track is currently confirmed.
};

/**
 * @{ \name Default thresholds.
 */
#define SEA_TTC_LOW      3.0f  ///< LOW threshold, seconds
#define SEA_TTC_CRITICAL 1.5f  ///< CRITICAL threshold, seconds
/**
 * @}
 */
```

## Антипаттерны

- Пустой `\brief`, повторяющий имя метода («\brief getWarning»).
- Параметр без `\param` или `\param` на несуществующий аргумент.
- Документация в `.cpp` вместо заголовка (контракт описывается там, где объявление).
- Смешение `@brief` и `\brief` в одном проекте — держать один стиль (здесь — бэкслеш).
