// Пакет собран для потребителя: заголовки по путям с префиксом пакета, библиотека слинковалась, конфиг лежит в
// share/atom/<module>/ и читается адаптером. Не юнит-тест логики — те в tests/.
#include "module/localization_service.hpp"
#include "module/params_loader.hpp"

#include <filesystem>
#include <iostream>
#include <string>

namespace {

// Простейшие адаптеры портов — так их пишет потребитель (узел, утилита, реплей)
class FixedClock final : public module::IClock {
public:
    std::int64_t nowUs() const override { return 1'000'000; }
};

class CountingSink final : public module::IPoseSink {
public:
    void publish(const module::Pose&) override { ++published; }
    int published{0};
};

}  // namespace

int main(int argc, char** argv)
{
    if (argc < 2) {
        std::cerr << "usage: test_package <share/atom/module>\n";
        return 1;
    }
    std::string error;
    const auto params = module::loadParams(std::filesystem::path(argv[1]) / "module.json", &error);
    if (!params) {
        std::cerr << "конфиг пакета: " << error << "\n";
        return 1;
    }
    FixedClock clock;
    CountingSink sink;
    module::LocalizationService service(*params, clock, sink);
    module::GnssFix fix;
    fix.timestamp_us = 1'000'000;
    fix.x = 1.0;
    if (!service.addGnss(fix) || sink.published != 1) {
        std::cerr << "module_lib: фикс не принят\n";
        return 1;
    }
    std::cout << "module: пакет в порядке\n";
    return 0;
}
