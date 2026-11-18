#include "module/localization_service.hpp"

namespace module {

namespace {

constexpr double kUsPerSecond = 1e6;

}  // namespace

LocalizationService::LocalizationService(const KfParams& params, const IClock& clock, IPoseSink& sink)
    : params_(params)
    , clock_(clock)
    , sink_(sink)
    , filter_(params.initial_variance)
{
}

bool LocalizationService::advanceTo(std::int64_t timestamp_us)
{
    if (last_timestamp_us_ && timestamp_us < *last_timestamp_us_) {
        return false;  // out of order
    }
    if (last_timestamp_us_) {
        const double dt_s = static_cast<double>(timestamp_us - *last_timestamp_us_) / kUsPerSecond;
        // Есть IMU — его ускорение и его шум; нет — модель постоянной скорости с шумом процесса
        filter_.predict(
            dt_s,
            acceleration_.value_or(Eigen::Vector2d::Zero()),
            acceleration_ ? params_.imu_accel_variance : params_.process_noise
        );
    }
    last_timestamp_us_ = timestamp_us;
    return true;
}

void LocalizationService::addImu(const ImuSample& imu)
{
    if (!advanceTo(imu.timestamp_us)) {
        return;
    }
    acceleration_ = Eigen::Vector2d(imu.ax, imu.ay);  // держится до следующего сэмпла
    if (initialized_) {
        sink_.publish(makePose(imu.timestamp_us));
    }
}

void LocalizationService::addOdometry(const Odometry& odometry)
{
    if (!advanceTo(odometry.timestamp_us)) {
        return;
    }
    filter_.updateVelocity({odometry.vx, odometry.vy}, params_.odometry_variance);
    if (initialized_) {
        sink_.publish(makePose(odometry.timestamp_us));
    }
}

bool LocalizationService::addGnss(const GnssFix& fix)
{
    if (clock_.nowUs() - fix.timestamp_us > params_.max_fix_age_us) {
        return false;  // stale: the vehicle has moved since
    }
    // Фикс старше последнего применённого (пришёл с задержкой, но не устарел) — коррекция без продвижения
    if (!last_timestamp_us_ || fix.timestamp_us >= *last_timestamp_us_) {
        advanceTo(fix.timestamp_us);
    }
    filter_.updatePosition({fix.x, fix.y}, fix.variance);
    initialized_ = true;
    sink_.publish(makePose(*last_timestamp_us_));
    return true;
}

std::optional<Pose> LocalizationService::currentPose() const
{
    if (!initialized_) {
        return std::nullopt;
    }
    return makePose(last_timestamp_us_.value_or(0));
}

Pose LocalizationService::makePose(std::int64_t timestamp_us) const
{
    const auto& x = filter_.state();
    const auto& p = filter_.covariance();
    Pose pose;
    pose.timestamp_us = timestamp_us;
    pose.x = x(0);
    pose.y = x(1);
    pose.vx = x(2);
    pose.vy = x(3);
    pose.position_variance = (p(0, 0) + p(1, 1)) / 2.0;
    return pose;
}

}  // namespace module
