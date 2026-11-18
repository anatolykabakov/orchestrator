// Адаптер с настоящим IO: временные файлы и конфиг пакета (MODULE_CONFIG_DIR из tests/CMakeLists.txt).
#include "module/params_loader.hpp"

#include <gtest/gtest.h>

#include <filesystem>
#include <fstream>
#include <string>

namespace {

std::filesystem::path WriteTemp(const std::string& name, const std::string& text)
{
    const auto path = std::filesystem::path(testing::TempDir()) / name;
    std::ofstream(path) << text;
    return path;
}

}  // namespace

TEST(LoadParams, ReadsPackageConfig)
{
    const auto params = module::loadParams(std::filesystem::path(MODULE_CONFIG_DIR) / "module.json");
    ASSERT_TRUE(params.has_value());
    EXPECT_GT(params->process_noise, 0.0);
    EXPECT_GT(params->imu_accel_variance, 0.0);
    EXPECT_GT(params->max_fix_age_us, 0);
}

TEST(LoadParams, MissingKeysKeepDefaults)
{
    const auto params = module::loadParams(WriteTemp("partial.json", R"({"process_noise": 2.0})"));
    ASSERT_TRUE(params.has_value());
    EXPECT_DOUBLE_EQ(params->process_noise, 2.0);
    EXPECT_EQ(params->max_fix_age_us, module::KfParams{}.max_fix_age_us);
}

TEST(LoadParams, InvalidJsonReportsError)
{
    std::string error;
    EXPECT_FALSE(module::loadParams(WriteTemp("broken.json", "{not json"), &error).has_value());
    EXPECT_NE(error.find("not a JSON object"), std::string::npos);
}

TEST(LoadParams, MissingFileReportsError)
{
    std::string error;
    EXPECT_FALSE(module::loadParams("/nonexistent/module.json", &error).has_value());
    EXPECT_NE(error.find("cannot open"), std::string::npos);
}
