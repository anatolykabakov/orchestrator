# Примеры использования (опция BUILD_EXAMPLES): собираются против module_lib, как у потребителя.
add_executable(module_simulate simulate.cpp)
target_link_libraries(module_simulate PRIVATE module_lib)

# Пример — ещё и дымовой тест: ошибка позиции на синтетической поездке в пределах нормы
if(BUILD_TESTING)
  add_test(NAME module_simulate COMMAND module_simulate ${PROJECT_SOURCE_DIR}/config/module.json)
endif()
