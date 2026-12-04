#pragma once

/**
 * \file
 * \brief Domain values of the module: plain data, no IO, no behavior beyond trivial helpers.
 *
 * Domain layer (clean architecture): nothing here knows about MQTT, files or JSON. Adapters convert
 * their formats into these values at the boundary.
 */

#include <cstdint>

namespace module {

/**
 * \brief Estimated planar pose of the vehicle.
 */
struct Pose {
    std::int64_t timestamp_us{0};  ///< time of the estimate, microseconds
    double x{0.0};                 ///< position along X, meters
    double y{0.0};                 ///< position along Y, meters
    double vx{0.0};                ///< velocity along X, m/s
    double vy{0.0};                ///< velocity along Y, m/s
    double position_variance{0.0}; ///< mean variance of x and y, m^2 (filter uncertainty)
};

/**
 * \brief Odometry sample: velocity measured by the vehicle over the last period.
 */
struct Odometry {
    std::int64_t timestamp_us{0};  ///< time of the sample, microseconds
    double vx{0.0};                ///< velocity along X, m/s
    double vy{0.0};                ///< velocity along Y, m/s
};

/**
 * \brief IMU sample: planar acceleration in the localization frame.
 *
 * Used as the control input of the filter: drives position and velocity between corrections.
 */
struct ImuSample {
    std::int64_t timestamp_us{0};  ///< time of the sample, microseconds
    double ax{0.0};                ///< acceleration along X, m/s^2
    double ay{0.0};                ///< acceleration along Y, m/s^2
};

/**
 * \brief Absolute position fix from GNSS.
 */
struct GnssFix {
    std::int64_t timestamp_us{0};  ///< time of the fix, microseconds
    double x{0.0};                 ///< position along X, meters
    double y{0.0};                 ///< position along Y, meters
    double variance{1.0};          ///< position variance reported by the receiver, m^2
};

/**
 * \brief Tuning of the Kalman filter and of the service around it.
 *
 * Loaded from config/module.json by the params adapter; defaults are safe for tests.
 */
struct KfParams {
    double process_noise{0.5};         ///< acceleration noise of the model without IMU, (m/s^2)^2
    double imu_accel_variance{0.02};   ///< acceleration noise when the IMU drives the prediction, (m/s^2)^2
    double odometry_variance{0.05};    ///< variance of odometry velocity, (m/s)^2
    double initial_variance{100.0};    ///< position variance before the first GNSS fix, m^2
    std::int64_t max_fix_age_us{500'000};  ///< GNSS fix older than this (by the clock) is ignored
};

}  // namespace module
