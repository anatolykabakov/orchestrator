# Шаблон модуля-пакета — паттерн sea / blis / tsr / tlr. Замени `module` на имя модуля (каталог include/module тоже,
# имя в conan/conanfile.py — то же). Сборка через conan: conan build conan -o build_testing=True ...
cmake_minimum_required(VERSION 3.16)
project(module LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

option(BUILD_TESTING "Build tests" OFF)
option(USE_ASAN "Use address sanitizer" OFF)
option(BUILD_EXAMPLES "Build usage examples (examples/)" OFF)
option(BUILD_PYTHON_BINDINGS "Build the pybind11 module (python/)" OFF)

if(USE_ASAN)
  add_compile_options(-fsanitize=address -g -fno-omit-frame-pointer)
  add_link_options(-fsanitize=address)
endif()

# Зависимости — find_package по тем, что в requirements() рецепта
find_package(Eigen3 REQUIRED CONFIG)
find_package(nlohmann_json REQUIRED CONFIG)

add_subdirectory(src)

if(BUILD_TESTING)
  include(CTest)
  enable_testing()
  add_subdirectory(tests)
endif()

if(BUILD_EXAMPLES)
  add_subdirectory(examples)
endif()

if(BUILD_PYTHON_BINDINGS)
  add_subdirectory(python)
endif()

# Конфиг модуля — в пакет, share/atom/<module>/ (у потребителя его раскладывает деплоер atom_assets).
# Нет конфига — убери каталог config/ и этот install.
install(
  DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}/config/
  DESTINATION share/atom/${PROJECT_NAME}
)

install(
  EXPORT ${PROJECT_NAME}Config
  NAMESPACE ${PROJECT_NAME}::
  DESTINATION lib/cmake/${PROJECT_NAME}
)
