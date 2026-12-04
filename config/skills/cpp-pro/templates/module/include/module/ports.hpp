#pragma once

/**
 * \file
 * \brief Ports of the use case — interfaces the domain needs from the outside world.
 *
 * Ports exist where there is real IO behind the boundary or more than one implementation: time comes
 * from the system clock, the appware clock or a test; the pose goes to MQTT, ITC, a log or a test.
 * Adapters implement them; tests substitute gmock mocks (tests/mocks/mocks.hpp).
 */

#include "module/types.hpp"

#include <cstdint>

namespace module {

/**
 * \brief Source of the current time.
 */
class IClock {
public:
    virtual ~IClock() = default;

    /** \return Current time, microseconds (same time base as measurement timestamps). */
    virtual std::int64_t nowUs() const = 0;
};

/**
 * \brief Destination of pose estimates.
 */
class IPoseSink {
public:
    virtual ~IPoseSink() = default;

    /**
     * \brief Delivers a new pose estimate.
     *
     * \param pose The estimate; called once per accepted measurement.
     */
    virtual void publish(const Pose& pose) = 0;
};

}  // namespace module
