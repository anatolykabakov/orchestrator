# Шаблон модуля. Замени `module` на имя своего модуля (каталог include/module тоже).
cmake_minimum_required(VERSION 3.14)
project(module CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
add_compile_options(-Wall -Wextra)

find_package(GTest REQUIRED)
# find_package(Eigen3 REQUIRED)   # раскомментируй, если нужна Eigen
enable_testing()
include(GoogleTest)

# Вариант А: обычный класс (есть .cpp)
add_library(module_lib src/module.cpp)
target_include_directories(module_lib PUBLIC include)
# target_link_libraries(module_lib PUBLIC Eigen3::Eigen)

add_executable(run_tests tests/module_test.cpp)
target_link_libraries(run_tests PRIVATE module_lib GTest::gtest_main)
gtest_discover_tests(run_tests)

# Вариант Б: header-only/шаблонный класс — БЕЗ add_library:
#   add_executable(run_tests tests/module_test.cpp)
#   target_include_directories(run_tests PRIVATE include)
#   target_link_libraries(run_tests PRIVATE GTest::gtest_main)
#   gtest_discover_tests(run_tests)
