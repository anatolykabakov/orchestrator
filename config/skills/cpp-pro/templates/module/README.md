# module

Шаблон модуля-пакета: раскладка и сборка — как у пакетов sea / blis / tsr / tlr (conan + CMake), устройство кода —
чистая архитектура (скилл clean-arch). Пример предметной области — локализация на фильтре Калмана (Eigen) по IMU,
одометрии и GNSS. Для своего модуля замени `module` на имя (пакет conan, проект CMake, каталог `include/module`,
namespace) и предметную часть — на свою, сохранив слои.

## Слои

```
домен (без IO)                     include/module/, src/
  types.hpp                        Pose, ImuSample, Odometry, GnssFix, KfParams — простые значения
  kalman_filter.hpp                KalmanFilter [x, y, vx, vy] на Eigen: predict (IMU — управляющий вход),
                                   updatePosition (GNSS), updateVelocity (одометрия). Конкретный класс БЕЗ
                                   интерфейса: реализация одна, IO нет — проверяется напрямую, не мокается
  ports.hpp                        IClock, IPoseSink — порты: за ними реальный IO, реализаций больше одной
  localization_service.hpp         ILocalizationService (юзкейс) + LocalizationService: порты — через конструктор
адаптер (IO на границе)
  params_loader.hpp                config/module.json → KfParams (nlohmann_json; отсутствующие ключи — по умолчанию)
```

Зависимости направлены внутрь: адаптеры знают про домен, домен про них — нет. Узел appware, утилита реплея,
Python-скрипт — такие же адаптеры: реализуют порты и вызывают юзкейс.

## Состав

| Путь | Что |
|---|---|
| `include/module/`, `src/` | домен и адаптер конфига, цель `module_lib` |
| `config/module.json` | параметры фильтра; в пакете — `share/atom/module/` |
| `tests/` | GTest/GMock, каждый тест — отдельный кейс ctest (см. ниже) |
| `examples/simulate.cpp` | пример из C++: синтетическая поездка, порты — простые адаптеры; ещё и дымовой тест |
| `python/` | pybind11-модуль `module_py`; порты реализуются на Python; `python/examples/simulate.py` |
| `conan/conanfile.py` | рецепт пакета |
| `conan/test_package/` | проверка пакета глазами потребителя: `find_package`, линковка, конфиг в `share/atom/module/` |

## Тесты — три вида по слоям

| Файл | Слой | Приём |
|---|---|---|
| `tests/kalman_filter_test.cpp` | домен | чистая математика напрямую, без моков; Eigen — `isApprox`, норма разности |
| `tests/localization_service_test.cpp` | юзкейс | порты подменены gmock-моками (`tests/mocks/mocks.hpp`): `NiceMock`, `ON_CALL`, `EXPECT_CALL(...).Times`, матчеры `Field` / `DoubleNear` / `AllOf`, `Mock::VerifyAndClearExpectations` |
| `tests/params_loader_test.cpp` | адаптер | настоящий IO на временных файлах (`testing::TempDir()`) и на `config/` пакета |

Мокаются только порты. Конкретную логику (фильтр) мокать незачем — её проверяют напрямую.

## Сборка и тесты

Разовая настройка conan на новой машине:

```bash
conan config install git@gitlab.int.e-kama.com:adas/software/conan/conan-config.git -t git
conan atom:setup
```

Собрать с тестами и прогнать их (сборка — в `build/` в корне):

```bash
conan build conan -s build_type=Release -o build_testing=True -c tools.build:skip_test=False
```

Опции рецепта: `build_testing`, `build_examples`, `build_python_bindings`, `use_asan`, `shared`.

Повторить тесты без пересборки:

```bash
ctest --test-dir build/Release --output-on-failure
ctest --test-dir build/Release -R "LocalizationService"                 # часть тестов
./build/Release/tests/module_test_exe --gtest_filter='KalmanFilter.*'
```

С AddressSanitizer:

```bash
conan build conan -s build_type=Debug -o use_asan=True -o build_testing=True -c tools.build:skip_test=False
```

## Примеры

```bash
conan build conan -s build_type=Release -o build_examples=True -o build_python_bindings=True
./build/Release/examples/module_simulate config/module.json
PYTHONPATH=build/Release/python python3 python/examples/simulate.py config/module.json
```

Оба печатают число опубликованных поз и максимальную ошибку позиции на синтетической поездке (IMU 100 Гц, одометрия
50 Гц, GNSS 1 Гц с шумом 1 м); ошибка должна быть меньше 3 м.

## Подключение

Положить пакет в локальный кэш (заодно собирается и запускается `conan/test_package`):

```bash
conan create conan --user atom --channel stable
```

У потребителя — `conanfile.py`:

```python
self.requires("module/<версия>@atom/stable")
```

и `CMakeLists.txt`:

```cmake
find_package(module REQUIRED CONFIG)
target_link_libraries(<цель> PRIVATE module::module_lib)
```

Eigen приходит потребителю транзитивно (он в публичных заголовках); nlohmann_json — нет (только у адаптера).
Конфиг пакета деплоер `atom_assets` раскладывает у потребителя в `share/atom/module/`.

## Версии

Версия пакета — git-тег репы (`v1.2.3` → `1.2.3`); без тегов (локальная сборка, модуль внутри другой репы) — `0.0.0`.
Выпуск — тег на master.
