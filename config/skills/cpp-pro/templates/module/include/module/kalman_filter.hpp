#pragma once

/**
 * \file
 * \brief Planar constant-velocity Kalman filter on Eigen — pure domain math.
 *
 * Deliberately a concrete class WITHOUT an interface: there is one implementation, no IO and nothing to
 * substitute in tests (clean-arch: "not every dependency is a port"). Tested directly, without mocks.
 */

#include <Eigen/Core>

namespace module {

/**
 * \brief Kalman filter over the state [x, y, vx, vy].
 *
 * Model: position integrates velocity, velocity integrates the measured acceleration (IMU, control input)
 * plus white acceleration noise. Odometry observes velocity, GNSS observes position. Invariant: the
 * covariance stays symmetric positive definite.
 */
class KalmanFilter {
public:
    using State = Eigen::Vector4d;       ///< [x, y, vx, vy]
    using Covariance = Eigen::Matrix4d;  ///< covariance of the state

    /**
     * \brief Creates a filter at rest at the origin.
     *
     * \param initial_variance Variance of every state component before the first measurement.
     */
    explicit KalmanFilter(double initial_variance);

    /**
     * \brief Propagates the state by dt with the measured acceleration as control input.
     *
     * x += v*dt + a*dt^2/2, v += a*dt; uncertainty grows with the acceleration noise.
     *
     * \param dt_s Time step, seconds; non-positive steps are ignored.
     * \param acceleration Acceleration [ax, ay] over the step, m/s^2 (zero without IMU).
     * \param accel_variance Noise of that acceleration, (m/s^2)^2.
     */
    void predict(double dt_s, const Eigen::Vector2d& acceleration, double accel_variance);

    /**
     * \brief Corrects the position with an absolute measurement (GNSS).
     *
     * \param position Measured [x, y], meters.
     * \param variance Measurement variance per axis, m^2; must be positive.
     */
    void updatePosition(const Eigen::Vector2d& position, double variance);

    /**
     * \brief Corrects the velocity with a measurement (odometry).
     *
     * \param velocity Measured [vx, vy], m/s.
     * \param variance Measurement variance per axis, (m/s)^2; must be positive.
     */
    void updateVelocity(const Eigen::Vector2d& velocity, double variance);

    /** \return Current state estimate. */
    const State& state() const { return state_; }

    /** \return Current covariance. */
    const Covariance& covariance() const { return covariance_; }

private:
    /** \brief Observation model: which two state components a measurement sees. */
    using Observation = Eigen::Matrix<double, 2, 4>;

    /** \brief Generic linear update with observation H and isotropic noise. */
    void update(const Observation& h, const Eigen::Vector2d& measurement, double variance);

    State state_{State::Zero()};
    Covariance covariance_{Covariance::Zero()};
};

}  // namespace module
