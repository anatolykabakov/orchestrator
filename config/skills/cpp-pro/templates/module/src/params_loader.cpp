#include "module/params_loader.hpp"

#include <nlohmann/json.hpp>

#include <fstream>

namespace module {

std::optional<KfParams> loadParams(const std::filesystem::path& path, std::string* error)
{
    std::ifstream file(path);
    if (!file) {
        if (error) {
            *error = "cannot open " + path.string();
        }
        return std::nullopt;
    }
    const auto json = nlohmann::json::parse(file, nullptr, /*allow_exceptions=*/false);
    if (json.is_discarded() || !json.is_object()) {
        if (error) {
            *error = "not a JSON object: " + path.string();
        }
        return std::nullopt;
    }
    KfParams params;  // missing keys keep defaults
    params.process_noise = json.value("process_noise", params.process_noise);
    params.imu_accel_variance = json.value("imu_accel_variance", params.imu_accel_variance);
    params.odometry_variance = json.value("odometry_variance", params.odometry_variance);
    params.initial_variance = json.value("initial_variance", params.initial_variance);
    params.max_fix_age_us = json.value("max_fix_age_us", params.max_fix_age_us);
    return params;
}

}  // namespace module
