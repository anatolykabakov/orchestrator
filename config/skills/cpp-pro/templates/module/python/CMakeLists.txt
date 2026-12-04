# pybind11-модуль (опция BUILD_PYTHON_BINDINGS) — как в replay: pybind11 приходит conan-зависимостью.
# Модуль кладётся в <build>/python; запуск: PYTHONPATH=<build>/python python3 python/examples/simulate.py
find_package(Python3 COMPONENTS Interpreter Development REQUIRED)
find_package(pybind11 REQUIRED CONFIG)

pybind11_add_module(module_py module_py.cpp)
target_link_libraries(module_py PRIVATE module_lib)

set_target_properties(
  module_py
  PROPERTIES LIBRARY_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/python"
)

install(TARGETS module_py LIBRARY DESTINATION lib/python)
