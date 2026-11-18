// Домен без моков: чистая математика проверяется напрямую. Стиль: TEST(Класс, ПоведениеОднимПредложением),
// общие билдеры — в анонимном namespace; double — EXPECT_NEAR, матрицы Eigen — isApprox / норма разности.
#include "module/kalman_filter.hpp"

#include <Eigen/LU>
#include <gtest/gtest.h>

namespace {

constexpr double kTolerance = 1e-9;

module::KalmanFilter MakeMoving(double vx, double vy)
{
    module::KalmanFilter filter(1.0);
    filter.updateVelocity({vx, vy}, 1e-9);  // почти точная скорость
    return filter;
}

}  // namespace

TEST(KalmanFilter, PredictMovesPositionByVelocity)
{
    auto filter = MakeMoving(2.0, -1.0);
    filter.predict(0.5, Eigen::Vector2d::Zero(), 0.0);
    EXPECT_NEAR(filter.state()(0), 1.0, 1e-6);
    EXPECT_NEAR(filter.state()(1), -0.5, 1e-6);
}

TEST(KalmanFilter, ImuAccelerationIntegratesIntoVelocityAndPosition)
{
    auto filter = MakeMoving(0.0, 0.0);
    filter.predict(2.0, Eigen::Vector2d(1.0, 0.0), 0.0);
    EXPECT_NEAR(filter.state()(2), 2.0, 1e-6);  // v = a*dt
    EXPECT_NEAR(filter.state()(0), 2.0, 1e-6);  // x = a*dt^2/2
    EXPECT_NEAR(filter.state()(1), 0.0, 1e-9);
}

TEST(KalmanFilter, PredictGrowsPositionUncertainty)
{
    module::KalmanFilter filter(1.0);
    const double before = filter.covariance()(0, 0);
    filter.predict(1.0, Eigen::Vector2d::Zero(), 0.5);
    EXPECT_GT(filter.covariance()(0, 0), before);
}

TEST(KalmanFilter, NonPositiveStepIsIgnored)
{
    auto filter = MakeMoving(2.0, 0.0);
    const auto state = filter.state();
    filter.predict(-1.0, Eigen::Vector2d(1.0, 1.0), 0.5);
    EXPECT_TRUE(filter.state().isApprox(state));
}

TEST(KalmanFilter, PositionUpdateMovesTowardMeasurementAndShrinksVariance)
{
    module::KalmanFilter filter(100.0);
    filter.updatePosition({10.0, -4.0}, 1.0);
    EXPECT_GT(filter.state()(0), 9.0);  // начальная неопределённость велика — почти верит измерению
    EXPECT_LT(filter.state()(0), 10.0);
    EXPECT_LT(filter.state()(1), -3.6);
    EXPECT_LT(filter.covariance()(0, 0), 1.0);
}

TEST(KalmanFilter, CovarianceStaysSymmetricPositiveDefinite)
{
    module::KalmanFilter filter(5.0);
    for (int i = 0; i < 20; ++i) {
        filter.predict(0.1, Eigen::Vector2d(0.2, -0.1), 0.5);
        filter.updateVelocity({1.0, 0.5}, 0.05);
        filter.updatePosition({0.1 * i, 0.05 * i}, 2.0);
    }
    const auto& p = filter.covariance();
    EXPECT_LT((p - p.transpose()).norm(), kTolerance);
    EXPECT_GT(p.determinant(), 0.0);
}
