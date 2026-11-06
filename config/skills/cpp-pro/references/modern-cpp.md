# Возможности C++17 — что использовать

## Structured bindings
```cpp
auto [it, inserted] = map.emplace(key, value);
for (const auto& [k, v] : map) { ... }
auto [min, max] = std::minmax_element(v.begin(), v.end());
```

## std::optional — «значение может отсутствовать»
```cpp
std::optional<User> findUser(int id);
if (auto u = findUser(42)) { greet(*u); }          // проверка + доступ
int age = findUser(42).value_or(User{}).age;       // дефолт
```
Не возвращай "магические" значения (-1, "") — возвращай optional.

## std::variant — закрытый набор альтернатив
```cpp
using Shape = std::variant<Circle, Rect>;
double area(const Shape& s) {
    return std::visit([](const auto& x) { return x.area(); }, s);
}
```
Плюс `std::holds_alternative<T>(v)` и `std::get_if<T>(&v)`.

## std::string_view — невладеющий взгляд на строку
```cpp
bool starts(std::string_view s, std::string_view prefix);  // без копий
```
ТОЛЬКО как параметр/локальная переменная. НЕ хранить в полях — висячая ссылка.

## if constexpr — ветвление в компайл-тайме
```cpp
template <typename T>
auto norm(const T& v) {
    if constexpr (std::is_floating_point_v<T>) return std::abs(v);
    else return v.norm();   // ветка даже не компилируется для float
}
```

## CTAD — вывод шаблонных аргументов
```cpp
std::pair p{1, 2.0};              // pair<int, double>
std::lock_guard lock(mutex_);     // без <std::mutex>
```

## Прочее полезное
- `[[nodiscard]]` на функции, возвращающие статус/ресурс; `[[maybe_unused]]`
- inline-переменные: `inline constexpr double kEps = 1e-9;` в заголовке
- `std::filesystem`: `fs::path`, `fs::exists`, `fs::directory_iterator`
- `std::clamp(v, lo, hi)`, `std::size(container)`
- init-statement в if: `if (auto it = m.find(k); it != m.end()) { ... }`

## Чего НЕТ в C++17 (не писать!)
concepts/requires, ranges (`std::views::...`), coroutines (co_await), `std::span`,
`std::format`, designated initializers `{.x=1}` — это C++20+. Замены:
requires → static_assert/enable_if; span → `const T*, size_t` или `string_view`;
format → snprintf/ostringstream.
