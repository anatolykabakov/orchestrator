# Шаблоны в C++17 (без концептов)

Главное правило: шаблонные определения живут в .hpp. Никогда не выноси их в .cpp —
будет undefined reference.

## Ограничение шаблона: static_assert (читаемая ошибка)
```cpp
template <typename T>
T average(const std::vector<T>& v) {
    static_assert(std::is_arithmetic_v<T>, "average требует числовой тип");
    ...
}
```
Предпочитай static_assert как первый вариант — ошибки понятнее, чем у SFINAE.

## SFINAE / enable_if — когда нужна перегрузка по свойству типа
```cpp
template <typename T, std::enable_if_t<std::is_integral_v<T>, int> = 0>
std::string repr(T v) { return std::to_string(v); }

template <typename T, std::enable_if_t<!std::is_integral_v<T>, int> = 0>
std::string repr(const T& v) { return v.toString(); }
```
Но часто проще одна функция с `if constexpr` (см. modern-cpp.md).

## Детект «есть ли метод» (void_t)
```cpp
template <typename, typename = void>
struct has_size : std::false_type {};
template <typename T>
struct has_size<T, std::void_t<decltype(std::declval<T>().size())>> : std::true_type {};
// has_size<std::vector<int>>::value == true
```

## Fold expressions — вариадики без рекурсии
```cpp
template <typename... Ts> auto sum(Ts... xs) { return (xs + ... + 0); }
template <typename... Ts> void printAll(const Ts&... xs) { ((std::cout << xs << ' '), ...); }
```

## Tag dispatch
```cpp
template <typename It>
void advanceImpl(It& it, int n, std::random_access_iterator_tag) { it += n; }
template <typename It>
void advanceImpl(It& it, int n, std::input_iterator_tag) { while (n--) ++it; }
template <typename It>
void advance(It& it, int n) {
    advanceImpl(it, n, typename std::iterator_traits<It>::iterator_category{});
}
```

## CRTP — статический полиморфизм без виртуальности
```cpp
template <typename Derived>
struct Printable {
    void print() const { std::cout << static_cast<const Derived&>(*this).str(); }
};
struct Point : Printable<Point> { std::string str() const { return "..."; } };
```

## Deduction guides (CTAD для своих классов)
```cpp
template <typename T> struct Wrapper { Wrapper(T v); T v_; };
template <typename T> Wrapper(T) -> Wrapper<T>;   // Wrapper w{42} → Wrapper<int>
```
