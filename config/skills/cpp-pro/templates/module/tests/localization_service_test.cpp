// Юзкейс с моками портов (gmock): время задаёт MockClock, выход ловит MockPoseSink. Проверяется поведение
// сервиса на границе — что и когда он отдаёт наружу, — а не внутренности фильтра.
#include "mocks/mocks.hpp"
#include "module/localization_service.hpp"

#include <gmock/gmock.h>
#include <gtest/gtest.h>

using module_test::MockClock;
using module_test::MockPoseSink;
using testing::_;
using testing::AllOf;
using testing::DoubleNear;
using testing::Field;
using testing::NiceMock;
using testing::Return;

namespace {

constexpr std::int64_t kNowUs = 10'000'000;

module::GnssFix FixAt(std::int64_t timestamp_us, double x, double y)
{
    module::GnssFix fix;
    fix.timestamp_us = timestamp_us;
    fix.x = x;
    fix.y = y;
    fix.variance = 0.01;
    return fix;
}

// Фикстура: сервис с моками; NiceMock — неинтересные вызовы не шумят, интересные задаёт EXPECT_CALL
class LocalizationServiceTest : public testing::Test {
protected:
    void SetUp() override { ON_CALL(clock_, nowUs()).WillByDefault(Return(kNowUs)); }

    module::KfParams params_{};
    NiceMock<MockClock> clock_;
    NiceMock<MockPoseSink> sink_;
    module::LocalizationService service_{params_, clock_, sink_};
};

}  // namespace

TEST_F(LocalizationServiceTest, NoPoseBeforeFirstGnssFix)
{
    EXPECT_CALL(sink_, publish(_)).Times(0);
    service_.addOdometry({kNowUs, 1.0, 0.0});
    EXPECT_FALSE(service_.currentPose().has_value());
}

TEST_F(LocalizationServiceTest, FreshFixIsPublishedNearMeasurement)
{
    EXPECT_CALL(
        sink_,
        publish(AllOf(Field(&module::Pose::x, DoubleNear(5.0, 0.1)), Field(&module::Pose::y, DoubleNear(-3.0, 0.1))))
    );
    EXPECT_TRUE(service_.addGnss(FixAt(kNowUs, 5.0, -3.0)));
}

TEST_F(LocalizationServiceTest, StaleFixIsIgnored)
{
    EXPECT_CALL(sink_, publish(_)).Times(0);
    const auto stale = FixAt(kNowUs - params_.max_fix_age_us - 1, 5.0, -3.0);
    EXPECT_FALSE(service_.addGnss(stale));
    EXPECT_FALSE(service_.currentPose().has_value());
}

TEST_F(LocalizationServiceTest, OdometryAfterFixMovesPose)
{
    service_.addGnss(FixAt(kNowUs, 0.0, 0.0));
    service_.addOdometry({kNowUs + 1'000'000, 2.0, 0.0});
    service_.addOdometry({kNowUs + 2'000'000, 2.0, 0.0});
    const auto pose = service_.currentPose();
    ASSERT_TRUE(pose.has_value());
    EXPECT_GT(pose->x, 1.0);  // ехала по X — оценка ушла вперёд
    EXPECT_NEAR(pose->y, 0.0, 0.1);
}

TEST_F(LocalizationServiceTest, ImuAccelerationDrivesPoseBetweenCorrections)
{
    service_.addGnss(FixAt(kNowUs, 0.0, 0.0));
    service_.addImu({kNowUs, 1.0, 0.0});              // разгон 1 м/с^2 по X
    service_.addImu({kNowUs + 1'000'000, 1.0, 0.0});  // через 1 с: v ≈ 1, x ≈ 0.5
    const auto pose = service_.currentPose();
    ASSERT_TRUE(pose.has_value());
    EXPECT_NEAR(pose->vx, 1.0, 0.1);
    EXPECT_NEAR(pose->x, 0.5, 0.1);
}

TEST_F(LocalizationServiceTest, ImuIsPublishedOnlyAfterFirstFix)
{
    EXPECT_CALL(sink_, publish(_)).Times(0);
    service_.addImu({kNowUs, 1.0, 0.0});
    testing::Mock::VerifyAndClearExpectations(&sink_);

    service_.addGnss(FixAt(kNowUs + 10'000, 0.0, 0.0));
    EXPECT_CALL(sink_, publish(Field(&module::Pose::timestamp_us, kNowUs + 20'000)));
    service_.addImu({kNowUs + 20'000, 1.0, 0.0});
}

TEST_F(LocalizationServiceTest, OutOfOrderImuIsIgnored)
{
    service_.addGnss(FixAt(kNowUs, 0.0, 0.0));
    EXPECT_CALL(sink_, publish(_)).Times(0);
    service_.addImu({kNowUs - 1, 100.0, 0.0});
}

TEST_F(LocalizationServiceTest, OutOfOrderOdometryIsIgnored)
{
    service_.addGnss(FixAt(kNowUs, 0.0, 0.0));
    EXPECT_CALL(sink_, publish(_)).Times(0);
    service_.addOdometry({kNowUs - 1, 100.0, 0.0});
}

TEST_F(LocalizationServiceTest, EachAcceptedMeasurementIsPublishedOnce)
{
    EXPECT_CALL(sink_, publish(_)).Times(3);
    service_.addGnss(FixAt(kNowUs, 0.0, 0.0));
    service_.addOdometry({kNowUs + 100'000, 1.0, 0.0});
    service_.addOdometry({kNowUs + 200'000, 1.0, 0.0});
}
