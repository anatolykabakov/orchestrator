#pragma once

/**
 * \file
 * \brief Use case: localization from IMU, odometry and GNSS.
 *
 * ILocalizationService is what the domain offers to adapters (an appware node, a pybind module, a replay
 * tool). LocalizationService implements it on top of the Kalman filter and two ports — the clock and the
 * pose sink — received by constructor injection.
 */

#include "module/kalman_filter.hpp"
#include "module/ports.hpp"
#include "module/types.hpp"

#include <optional>

namespace module {

/**
 * \brief Localization use case.
 */
class ILocalizationService {
public:
    virtual ~ILocalizationService() = default;

    /**
     * \brief Propagates the estimate to the IMU sample and takes its acceleration as the control input
     * until the next sample (zero-order hold).
     *
     * \param imu The sample; out-of-order samples are ignored.
     */
    virtual void addImu(const ImuSample& imu) = 0;

    /**
     * \brief Propagates the estimate with an odometry sample and corrects velocity.
     *
     * \param odometry The sample; out-of-order samples (older than the last one) are ignored.
     */
    virtual void addOdometry(const Odometry& odometry) = 0;

    /**
     * \brief Corrects the position with a GNSS fix.
     *
     * \param fix The fix; stale fixes (older than KfParams::max_fix_age_us by the clock) are ignored.
     * \return True if the fix was applied.
     */
    virtual bool addGnss(const GnssFix& fix) = 0;

    /** \return Current estimate, empty before the first GNSS fix. */
    virtual std::optional<Pose> currentPose() const = 0;
};

/**
 * \brief Kalman-filter localization: IMU acceleration drives the prediction, odometry corrects velocity,
 * GNSS corrects position; each accepted measurement is published to the pose sink.
 */
class LocalizationService final : public ILocalizationService {
public:
    /**
     * \brief Creates the service.
     *
     * \param params Filter tuning.
     * \param clock Time source (port); must outlive the service.
     * \param sink Pose destination (port); must outlive the service.
     */
    LocalizationService(const KfParams& params, const IClock& clock, IPoseSink& sink);

    void addImu(const ImuSample& imu) override;
    void addOdometry(const Odometry& odometry) override;
    bool addGnss(const GnssFix& fix) override;
    std::optional<Pose> currentPose() const override;

private:
    /**
     * \brief Propagates the filter to `timestamp_us` with the held IMU acceleration.
     *
     * \return False if the time is older than the last applied measurement (out of order).
     */
    bool advanceTo(std::int64_t timestamp_us);

    /** \brief Current state as a domain value. */
    Pose makePose(std::int64_t timestamp_us) const;

    KfParams params_;
    const IClock& clock_;
    IPoseSink& sink_;
    KalmanFilter filter_;
    std::optional<Eigen::Vector2d> acceleration_;     ///< last IMU acceleration (held until the next sample)
    std::optional<std::int64_t> last_timestamp_us_;  ///< time of the last applied measurement
    bool initialized_{false};                         ///< a GNSS fix has been applied
};

}  // namespace module
