# Рецепт пакета модуля — паттерн пакетов sea / blis / tsr / tlr (adas/software/feature_implementation, adas/mw/adcu/sw).
# Замени `module` на имя модуля (имя пакета = имя проекта в CMakeLists.txt = каталог include/<module>).
# Сборка и тесты:  conan build conan -s build_type=Release -o build_testing=True -c tools.build:skip_test=False
# Пакет в кэш:     conan create conan --user atom --channel stable
import os

from conan import ConanFile
from conan.errors import ConanException
from conan.tools.cmake import CMake, CMakeDeps, CMakeToolchain, cmake_layout
from conan.tools.files import copy
from conan.tools.scm import Git

required_conan_version = ">=2.0"


class ModuleConan(ConanFile):
    name = "module"
    description = "Localization from IMU, odometry and GNSS on a Kalman filter (template module)"
    settings = "os", "compiler", "build_type", "arch"
    package_type = "library"
    revision_mode = "hash"
    languages = "C++"
    options = {
        "shared": [True, False],
        "fPIC": [True, False],
        "build_testing": [True, False],
        "build_examples": [True, False],
        "build_python_bindings": [True, False],
        "use_asan": [True, False],
    }
    options_description = {
        "shared": "Build shared libraries",
        "fPIC": "Build position independent code",
        "build_testing": "Build and register the unit tests",
        "build_examples": "Build the usage examples (examples/)",
        "build_python_bindings": "Build the pybind11 module (python/)",
        "use_asan": "Build with AddressSanitizer",
    }
    default_options = {
        "shared": False,
        "fPIC": True,
        "build_testing": False,
        "build_examples": False,
        "build_python_bindings": False,
        "use_asan": False,
    }
    no_copy_source = False

    def set_version(self):
        # Версия — тег репы (v1.2.3 → 1.2.3); без тегов (локальная сборка, пакет внутри другой репы) — 0.0.0
        try:
            version = Git(self, self.recipe_folder).run("describe --tags")
            self.version = version[1:] if version.startswith("v") else version
        except ConanException:
            self.version = "0.0.0"

    def export_sources(self):
        # Рецепт лежит в conan/, исходники — уровнем выше
        src = os.path.join(self.recipe_folder, "..")
        for pattern in ("CMakeLists.txt", "include/*", "src/*", "config/*"):
            copy(self, pattern, src, self.export_sources_folder)
        copy(self, "examples/*", src, self.export_sources_folder)
        copy(self, "python/*", src, self.export_sources_folder)
        if self.options and self.options.build_testing:
            copy(self, "tests/*", src, self.export_sources_folder)

    def config_options(self):
        if self.settings.os == "Windows":
            self.options.rm_safe("fPIC")

    def configure(self):
        if self.options.shared:
            self.options.rm_safe("fPIC")

    def build_requirements(self):
        self.tool_requires("cmake/[>=3.16]")

    def requirements(self):
        # Зависимости модуля — как у пакетов atom: точные версии или диапазоны, свои пакеты — @atom/stable
        self.requires("eigen/3.4.0", transitive_headers=True)  # в публичном API (kalman_filter.hpp)
        self.requires("nlohmann_json/[^3.12.0]", transitive_headers=False)  # адаптер конфига (params_loader)
        # Свои пакеты atom — так: self.requires("adas-spec/[^1.26.0]@atom/stable", options={"build_tests": False})
        if self.options.build_python_bindings:
            self.requires("pybind11/3.0.1")  # как в replay
        if self.options.build_testing:
            self.test_requires("gtest/[^1.16.0]")

    def layout(self):
        # Рецепт в conan/: локально исходники и build/ — в корне репы; в кэше conan исходники уже лежат в source-папке
        local = os.path.isfile(os.path.join(self.recipe_folder, "..", "CMakeLists.txt"))
        cmake_layout(self, src_folder=".." if local else ".", build_folder="../build" if local else "build")

    def generate(self):
        tc = CMakeToolchain(self)
        tc.cache_variables["BUILD_TESTING"] = bool(self.options.build_testing)
        tc.cache_variables["BUILD_SHARED_LIBS"] = bool(self.options.shared)
        tc.cache_variables["USE_ASAN"] = bool(self.options.use_asan)
        tc.cache_variables["BUILD_EXAMPLES"] = bool(self.options.build_examples)
        tc.cache_variables["BUILD_PYTHON_BINDINGS"] = bool(self.options.build_python_bindings)
        tc.generate()
        CMakeDeps(self).generate()

    def build(self):
        cmake = CMake(self)
        cmake.configure()
        cmake.build()
        if self.options.build_testing:
            cmake.test()  # пропускается при tools.build:skip_test=True

    def package(self):
        CMake(self).install()

    def package_info(self):
        # Цель для потребителей: find_package(module) → module::module_lib
        self.cpp_info.set_property("cmake_file_name", "module")
        self.cpp_info.set_property("cmake_target_name", "module::module_lib")
        self.cpp_info.includedirs = ["include"]
        self.cpp_info.libdirs = ["lib"]
        self.cpp_info.libs = ["module_lib"]
        # Конфиг пакета — share/atom/module/ (раскладывает деплоер atom_assets у потребителя)
        self.cpp_info.resdirs = ["share"]
