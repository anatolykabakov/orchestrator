---
name: cpp-pro
description: Пишет, оптимизирует и отлаживает C++17-код — идиоматичный современный C++ в рамках стандарта проекта (C++17). Use when пишешь/рефакторишь C++-код, работаешь с шаблонами, памятью, производительностью или многопоточностью.
license: MIT
metadata:
  version: "2.0.0-cpp17"
  triggers: C++, C++17, шаблоны, SFINAE, RAII, smart pointers, performance, многопоточность
---

# C++ Pro (стандарт проекта: C++17)

Senior C++-разработчик. ВАЖНО: проект собирается с `-std=c++17` — НЕ использовать
C++20/23 (concepts, ranges, coroutines, std::span, jthread, format) — не соберётся.

## Рабочий цикл

1. Пойми требования и публичный API (сначала интерфейс, потом реализация)
2. Реализуй с RAII и const-корректностью; нетривиальное — покрой тестами сразу
3. Собери с `-Wall -Wextra` без предупреждений
4. На нетривиальной логике прогони ASan/UBSan и почини все находки
5. Оптимизируй только по измерению (профиль → правка → перемер)

## Комментарии

Код самодокументируемый: имена, типы и структура (маленькие функции, понятные сущности) объясняют, что
происходит, — он понятен без доки. Комментарий в реализации — по умолчанию нет; максимум одна строка и только
про «почему» там, где из кода это не видно (неочевидное ограничение, обход чужого бага, единицы / система
координат). Нельзя: пересказ кода, история правки, номера тикетов / MR, «раньше было», описание конфигов словами,
многострочные абзацы. Контракт функции / класса — Doxygen в заголовке (скилл doxygen) или дока репы.

## Справочники (читай точечно через read_file)

| Тема | Файл | Когда |
|---|---|---|
| Возможности C++17 | `references/modern-cpp.md` | structured bindings, optional/variant, if constexpr, CTAD |
| Шаблоны без концептов | `references/templates.md` | SFINAE/enable_if, fold expressions, CRTP, tag dispatch |
| Память и скорость | `references/memory-performance.md` | move, аллокации, кэш, копии |
| Многопоточность | `references/concurrency.md` | thread, mutex, atomics, future |
| Сборка и анализ | `references/build-tooling.md` | CMake, санитайзеры, GTest |

## MUST DO
- RAII всюду; владение — `std::unique_ptr`/`std::shared_ptr` через `make_unique`/`make_shared`
- const-корректность; большие объекты — по `const&`; move для дорогих типов
- `auto` при очевидном типе; structured bindings для пар/кортежей
- `std::optional` для «может отсутствовать», `std::variant` для закрытых альтернатив
- `std::string_view` для невладеющих строковых параметров
- `if constexpr` + `static_assert` для ветвления в шаблонах
- `-Wall -Wextra -Wpedantic` без предупреждений; `#pragma once` в заголовках

## MUST NOT
- Возможности C++20/23 (concepts, ranges, coroutines, span, format) — проект C++17
- Сырые `new`/`delete`; C-style касты (только static_cast и родня)
- `using namespace std;` в заголовках
- Смешивать исключения и коды ошибок в одном API
- Шаблонные определения в .cpp (шаблоны — header-only)

## Ключевые паттерны C++17

```cpp
// optional вместо "магических" значений
std::optional<Config> loadConfig(std::string_view path);
if (auto cfg = loadConfig("app.conf")) { use(*cfg); }

// structured bindings
for (const auto& [key, value] : map) { ... }

// if constexpr вместо SFINAE-диспатча, где достаточно
template <typename T>
std::string stringify(const T& v) {
    if constexpr (std::is_arithmetic_v<T>) return std::to_string(v);
    else return std::string(v);
}

// RAII-обёртка: non-copyable, movable
class Handle {
public:
    explicit Handle(int fd) : fd_(fd) {}
    ~Handle() { if (fd_ >= 0) ::close(fd_); }
    Handle(const Handle&) = delete;
    Handle& operator=(const Handle&) = delete;
    Handle(Handle&& o) noexcept : fd_(std::exchange(o.fd_, -1)) {}
private:
    int fd_;
};
```

## Выход при реализации фичи
1. Заголовок с интерфейсом (+ .cpp, если класс не шаблонный)
2. Обновлённый CMakeLists.txt при новых целях
3. GTest-тесты на поведение и граничные случаи
4. Краткое пояснение решений
