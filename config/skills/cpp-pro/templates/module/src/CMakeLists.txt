# Библиотека модуля: домен (types, kalman_filter, ports, localization_service) + адаптер (params_loader).
# Домен знает только математику (Eigen); nlohmann_json — только у адаптера конфига, потребителям не нужен.
add_library(
  module_lib
  kalman_filter.cpp
  localization_service.cpp
  params_loader.cpp
)

target_include_directories(
  module_lib
  PUBLIC $<BUILD_INTERFACE:${PROJECT_SOURCE_DIR}/include>
         $<INSTALL_INTERFACE:include>
)

# Eigen — в публичных заголовках (PUBLIC), nlohmann_json — только у адаптера конфига (PRIVATE)
target_link_libraries(
  module_lib
  PUBLIC Eigen3::Eigen
  PRIVATE nlohmann_json::nlohmann_json
)

install(
  TARGETS module_lib
  EXPORT ${PROJECT_NAME}Config
  LIBRARY DESTINATION lib
  ARCHIVE DESTINATION lib
)

install(
  DIRECTORY ${PROJECT_SOURCE_DIR}/include/
  DESTINATION include
)
