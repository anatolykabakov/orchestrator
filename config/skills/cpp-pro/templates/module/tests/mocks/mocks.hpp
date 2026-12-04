#pragma once

// gmock-моки портов — подменяют внешний мир в тестах юзкейса. Мокаются только порты (IClock, IPoseSink):
// фильтр Калмана — конкретная логика, её проверяют напрямую, а не мокают.

#include "module/ports.hpp"

#include <gmock/gmock.h>

namespace module_test {

class MockClock : public module::IClock {
public:
    MOCK_METHOD(std::int64_t, nowUs, (), (const, override));
};

class MockPoseSink : public module::IPoseSink {
public:
    MOCK_METHOD(void, publish, (const module::Pose& pose), (override));
};

}  // namespace module_test
