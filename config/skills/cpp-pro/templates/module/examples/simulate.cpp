// Пример использования модуля из C++: синтетическая поездка с разгоном и поворотом, IMU 100 Гц, одометрия
// 50 Гц, GNSS 1 Гц с шумом. Порты — простые адаптеры в этом файле (так их пишет узел или утилита реплея).
// Запуск: ./build/Release/examples/module_simulate [путь к config/module.json]
#include "module/localization_service.hpp"
#include "module/params_loader.hpp"

#include <cmath>
#include <cstdio>
#include <random>

namespace {

// Часы симуляции: «сейчас» — время последнего события
class SimClock final : public module::IClock {
public:
    std::int64_t nowUs() const override { return now_us; }
    std::int64_t now_us{0};
};

// Приёмник: считает позы и копит ошибку относительно истины
class ErrorSink final : public module::IPoseSink {
public:
    void publish(const module::Pose& pose) override
    {
        last = pose;
        ++count;
    }
    module::Pose last{};
    int count{0};
};

struct Truth {
    double x, y, vx, vy, ax, ay;
};

// Истина: разгон по X первые 5 с, затем движение по дуге
Truth TruthAt(double t)
{
    if (t < 5.0) {
        return {0.5 * t * t, 0.0, t, 0.0, 1.0, 0.0};
    }
    const double w = 0.2;  // рад/с
    const double r = 5.0 / w;
    const double a = w * (t - 5.0);
    return {12.5 + r * std::sin(a), r * (1.0 - std::cos(a)), 5.0 * std::cos(a), 5.0 * std::sin(a),
            -5.0 * w * std::sin(a), 5.0 * w * std::cos(a)};
}

}  // namespace

int main(int argc, char** argv)
{
    module::KfParams params;
    if (argc > 1) {
        std::string error;
        if (auto loaded = module::loadParams(argv[1], &error)) {
            params = *loaded;
        } else {
            std::fprintf(stderr, "конфиг: %s — беру значения по умолчанию\n", error.c_str());
        }
    }
    SimClock clock;
    ErrorSink sink;
    module::LocalizationService service(params, clock, sink);

    std::mt19937 rng(42);
    std::normal_distribution<double> imu_noise(0.0, 0.1), odo_noise(0.0, 0.1), gnss_noise(0.0, 1.0);

    double max_error = 0.0;
    for (std::int64_t t_us = 0; t_us <= 30'000'000; t_us += 10'000) {  // шаг 10 мс
        clock.now_us = t_us;
        const double t = static_cast<double>(t_us) / 1e6;
        const Truth truth = TruthAt(t);
        service.addImu({t_us, truth.ax + imu_noise(rng), truth.ay + imu_noise(rng)});
        if (t_us % 20'000 == 0) {
            service.addOdometry({t_us, truth.vx + odo_noise(rng), truth.vy + odo_noise(rng)});
        }
        if (t_us % 1'000'000 == 0) {
            service.addGnss({t_us, truth.x + gnss_noise(rng), truth.y + gnss_noise(rng), 1.0});
        }
        if (auto pose = service.currentPose(); pose && t > 2.0) {
            max_error = std::max(max_error, std::hypot(pose->x - truth.x, pose->y - truth.y));
        }
    }
    const auto pose = service.currentPose();
    const Truth end = TruthAt(30.0);
    std::printf("поз опубликовано: %d\n", sink.count);
    std::printf("конец: оценка (%.2f, %.2f), истина (%.2f, %.2f)\n", pose->x, pose->y, end.x, end.y);
    std::printf("максимальная ошибка позиции после 2 с: %.2f м\n", max_error);
    return max_error < 3.0 ? 0 : 1;  // GNSS шумит на 1 м — фильтр должен держать ошибку в пределах пары метров
}
