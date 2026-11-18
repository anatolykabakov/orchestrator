#pragma once

/**
 * \file
 * \brief Adapter: reads filter tuning from the package config (JSON) into domain values.
 *
 * Adapter layer: knows the file format, the domain does not. Missing keys keep defaults, so an older
 * config still loads after a new parameter is added.
 */

#include "module/types.hpp"

#include <filesystem>
#include <optional>
#include <string>

namespace module {

/**
 * \brief Loads KfParams from a JSON file.
 *
 * \param path Path to the config (in the package: share/atom/module/module.json).
 * \param error Receives the reason when loading fails; may be null.
 * \return The parameters, or empty if the file is missing or not valid JSON.
 */
std::optional<KfParams> loadParams(const std::filesystem::path& path, std::string* error = nullptr);

}  // namespace module
