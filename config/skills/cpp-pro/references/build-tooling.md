# Сборка и инструменты (CMake, санитайзеры, GTest)

Каноничная структура проекта и команды сборки — в `skills/project-infra/SKILL.md` (главный
источник). Здесь — дополнения по инструментам.

## Флаги качества
```cmake
add_compile_options(-Wall -Wextra -Wpedantic)
# Предупреждение = ошибка в коде. Чини код, а не глуши флаг.
```

## Санитайзеры (отдельная Debug-сборка)
```bash
cmake -S . -B build-asan -G Ninja -DCMAKE_BUILD_TYPE=Debug \
      -DCMAKE_CXX_FLAGS="-fsanitize=address,undefined -fno-omit-frame-pointer"
cmake --build build-asan -j && ctest --test-dir build-asan --output-on-failure
```
- ASan: use-after-free, heap overflow, утечки. UBSan: переполнения, null-деref, UB.
- TSan (гонки): отдельная сборка с `-fsanitize=thread`, несовместим с ASan.
- Правило: нетривиальная логика/указатели/потоки → прогнать и починить ВСЁ найденное.

## GTest — паттерны
```cpp
TEST(Suite, Name) { EXPECT_EQ(f(2), 4); }

class MapTest : public ::testing::Test {            // фикстура с общим сетапом
protected:
    void SetUp() override { m_.insert("k", 1); }
    Map m_;
};
TEST_F(MapTest, Finds) { EXPECT_TRUE(m_.contains("k")); }
```
- EXPECT_* — проверка продолжается; ASSERT_* — прервать тест (для предусловий).
- Числа с плавающей точкой: `EXPECT_NEAR(a, b, 1e-9)`, НЕ EXPECT_EQ.
- Исключения: `EXPECT_THROW(stmt, std::out_of_range)`.
- Один тест — одно поведение; имя говорит, что проверяется (Insert_OverwritesExisting).

## Отладка падающего теста
```bash
ctest --test-dir build --output-on-failure          # всегда первый шаг
./build/run_tests --gtest_filter='Suite.Name'       # прогнать один тест
gdb --args ./build/run_tests --gtest_filter=...     # bt после падения
```

## clang-format
Если в проекте есть .clang-format — прогоняй по изменённым файлам. Если нет — не изобретай
стиль, соблюдай стиль соседнего кода.
