# Тесты модуля — как у sea / tsr: один исполняемый файл, каждый TEST регистрируется в ctest отдельно.
set(EXE_NAME "module_test_exe")

find_package(GTest REQUIRED CONFIG)
include(GoogleTest)

add_executable(${EXE_NAME})

target_sources(
  ${EXE_NAME}
  PRIVATE
    main.cpp
    kalman_filter_test.cpp            # домен: чистая математика, без моков
    localization_service_test.cpp     # юзкейс: порты подменены gmock-моками (mocks/mocks.hpp)
    params_loader_test.cpp            # адаптер: настоящий IO на временных файлах
)

target_include_directories(
  ${EXE_NAME} BEFORE
  PRIVATE
    ${PROJECT_SOURCE_DIR}/include
    ${CMAKE_CURRENT_SOURCE_DIR}
)

# Путь к конфигу модуля для тестов, читающих config/ — без привязки к рабочему каталогу
target_compile_definitions(
  ${EXE_NAME}
  PRIVATE MODULE_CONFIG_DIR="${PROJECT_SOURCE_DIR}/config"
)

target_link_libraries(
  ${EXE_NAME}
  PRIVATE
    GTest::gtest
    GTest::gmock
    module_lib
)

if(NOT MSVC)
  target_compile_options(${EXE_NAME} PRIVATE -Wall -Wextra -Wpedantic)
endif()

gtest_discover_tests(
  ${EXE_NAME}
  DISCOVERY_MODE PRE_TEST
)
