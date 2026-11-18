# Проверка пакета глазами потребителя (как conan/test_package у adas-spec / navigation / appware): conan create
# собирает пакет и сразу этот проект против него — заголовки, библиотека, цель CMake и конфиг на месте.
import os

from conan import ConanFile
from conan.tools.build import can_run
from conan.tools.cmake import CMake, cmake_layout


class ModuleTestConan(ConanFile):
    settings = "os", "compiler", "build_type", "arch"
    generators = "CMakeDeps", "CMakeToolchain"

    def requirements(self):
        self.requires(self.tested_reference_str)

    def layout(self):
        cmake_layout(self)

    def build(self):
        cmake = CMake(self)
        cmake.configure()
        cmake.build()

    def test(self):
        if not can_run(self):
            return
        # конфиг пакета там, где его возьмёт деплоер atom_assets: <package>/share/atom/module/
        share = os.path.join(self.dependencies["module"].package_folder, "share", "atom", "module")
        cmd = os.path.join(self.cpp.build.bindir, "test_package")
        self.run(f'{cmd} "{share}"', env="conanrun")
