#include "module/kalman_filter.hpp"

#include <Eigen/LU>

namespace module {

namespace {

// Наблюдения: GNSS видит [x, y], одометрия — [vx, vy]
Eigen::Matrix<double, 2, 4> PositionObservation()
{
    Eigen::Matrix<double, 2, 4> h = Eigen::Matrix<double, 2, 4>::Zero();
    h(0, 0) = 1.0;
    h(1, 1) = 1.0;
    return h;
}

Eigen::Matrix<double, 2, 4> VelocityObservation()
{
    Eigen::Matrix<double, 2, 4> h = Eigen::Matrix<double, 2, 4>::Zero();
    h(0, 2) = 1.0;
    h(1, 3) = 1.0;
    return h;
}

}  // namespace

KalmanFilter::KalmanFilter(double initial_variance)
{
    covariance_.diagonal().setConstant(initial_variance);
}

void KalmanFilter::predict(double dt_s, const Eigen::Vector2d& acceleration, double accel_variance)
{
    if (dt_s <= 0.0) {
        return;
    }
    Covariance f = Covariance::Identity();
    f(0, 2) = dt_s;
    f(1, 3) = dt_s;

    // Ускорение — управляющий вход: B = [[dt^2/2, 0], [0, dt^2/2], [dt, 0], [0, dt]]
    Eigen::Matrix<double, 4, 2> b = Eigen::Matrix<double, 4, 2>::Zero();
    b(0, 0) = b(1, 1) = dt_s * dt_s / 2.0;
    b(2, 0) = b(3, 1) = dt_s;

    // Белый шум ускорения, по каждой оси: q * [[dt^4/4, dt^3/2], [dt^3/2, dt^2]]
    const double dt2 = dt_s * dt_s;
    Covariance q = Covariance::Zero();
    q(0, 0) = q(1, 1) = dt2 * dt2 / 4.0;
    q(0, 2) = q(2, 0) = q(1, 3) = q(3, 1) = dt2 * dt_s / 2.0;
    q(2, 2) = q(3, 3) = dt2;

    state_ = f * state_ + b * acceleration;
    covariance_ = f * covariance_ * f.transpose() + accel_variance * q;
}

void KalmanFilter::updatePosition(const Eigen::Vector2d& position, double variance)
{
    update(PositionObservation(), position, variance);
}

void KalmanFilter::updateVelocity(const Eigen::Vector2d& velocity, double variance)
{
    update(VelocityObservation(), velocity, variance);
}

void KalmanFilter::update(const Observation& h, const Eigen::Vector2d& measurement, double variance)
{
    const Eigen::Matrix2d s = h * covariance_ * h.transpose() + variance * Eigen::Matrix2d::Identity();
    const Eigen::Matrix<double, 4, 2> gain = covariance_ * h.transpose() * s.inverse();
    state_ += gain * (measurement - h * state_);
    covariance_ = (Covariance::Identity() - gain * h) * covariance_;
    covariance_ = 0.5 * (covariance_ + covariance_.transpose());  // убрать накопленную несимметричность
}

}  // namespace module
