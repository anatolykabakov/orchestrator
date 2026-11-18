// pybind11-модуль: домен и адаптер конфига из Python (анализ бегов, подбор параметров, реплей). Порты IClock и
// IPoseSink реализуются на стороне Python — trampoline-классы ниже; это тот же приём, что адаптер на C++.
#include "module/localization_service.hpp"
#include "module/params_loader.hpp"

#include <pybind11/pybind11.h>
#include <pybind11/stl.h>
#include <pybind11/stl/filesystem.h>

namespace py = pybind11;

namespace {

class PyClock : public module::IClock {
public:
    std::int64_t nowUs() const override { PYBIND11_OVERRIDE_PURE_NAME(std::int64_t, module::IClock, "now_us", nowUs); }
};

class PyPoseSink : public module::IPoseSink {
public:
    void publish(const module::Pose& pose) override
    {
        PYBIND11_OVERRIDE_PURE_NAME(void, module::IPoseSink, "publish", publish, pose);
    }
};

}  // namespace

PYBIND11_MODULE(module_py, m)
{
    m.doc() = "Localization from IMU, odometry and GNSS on a Kalman filter (template module)";

    py::class_<module::Pose>(m, "Pose")
        .def(py::init<>())
        .def_readwrite("timestamp_us", &module::Pose::timestamp_us)
        .def_readwrite("x", &module::Pose::x)
        .def_readwrite("y", &module::Pose::y)
        .def_readwrite("vx", &module::Pose::vx)
        .def_readwrite("vy", &module::Pose::vy)
        .def_readwrite("position_variance", &module::Pose::position_variance)
        .def("__repr__", [](const module::Pose& p) {
            return "Pose(t=" + std::to_string(p.timestamp_us) + ", x=" + std::to_string(p.x) +
                   ", y=" + std::to_string(p.y) + ")";
        });

    py::class_<module::ImuSample>(m, "ImuSample")
        .def(py::init([](std::int64_t t, double ax, double ay) { return module::ImuSample{t, ax, ay}; }),
             py::arg("timestamp_us"), py::arg("ax"), py::arg("ay"));

    py::class_<module::Odometry>(m, "Odometry")
        .def(py::init([](std::int64_t t, double vx, double vy) { return module::Odometry{t, vx, vy}; }),
             py::arg("timestamp_us"), py::arg("vx"), py::arg("vy"));

    py::class_<module::GnssFix>(m, "GnssFix")
        .def(py::init([](std::int64_t t, double x, double y, double variance) {
                 return module::GnssFix{t, x, y, variance};
             }),
             py::arg("timestamp_us"), py::arg("x"), py::arg("y"), py::arg("variance") = 1.0);

    py::class_<module::KfParams>(m, "KfParams")
        .def(py::init<>())
        .def_readwrite("process_noise", &module::KfParams::process_noise)
        .def_readwrite("imu_accel_variance", &module::KfParams::imu_accel_variance)
        .def_readwrite("odometry_variance", &module::KfParams::odometry_variance)
        .def_readwrite("initial_variance", &module::KfParams::initial_variance)
        .def_readwrite("max_fix_age_us", &module::KfParams::max_fix_age_us);

    m.def(
        "load_params",
        [](const std::filesystem::path& path) {
            std::string error;
            auto params = module::loadParams(path, &error);
            if (!params) {
                throw std::runtime_error(error);
            }
            return *params;
        },
        py::arg("path"), "Loads KfParams from the package config (JSON); raises RuntimeError on failure.");

    py::class_<module::IClock, PyClock>(m, "Clock").def(py::init<>()).def("now_us", &module::IClock::nowUs);
    py::class_<module::IPoseSink, PyPoseSink>(m, "PoseSink").def(py::init<>()).def("publish", &module::IPoseSink::publish);

    // Сервис держит ссылки на часы и приёмник — Python-объекты живут, пока жив сервис (keep_alive)
    py::class_<module::LocalizationService>(m, "LocalizationService")
        .def(py::init<const module::KfParams&, const module::IClock&, module::IPoseSink&>(),
             py::arg("params"), py::arg("clock"), py::arg("sink"), py::keep_alive<1, 3>(), py::keep_alive<1, 4>())
        .def("add_imu", &module::LocalizationService::addImu, py::arg("imu"))
        .def("add_odometry", &module::LocalizationService::addOdometry, py::arg("odometry"))
        .def("add_gnss", &module::LocalizationService::addGnss, py::arg("fix"))
        .def("current_pose", &module::LocalizationService::currentPose);
}
