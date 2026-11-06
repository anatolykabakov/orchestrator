#include "module/module.hpp"

#include <gtest/gtest.h>

// Стиль (как в atom-проектах): TEST(ModuleUnit, ПоведениеОднимПредложением).
// Общие билдеры — в анонимном namespace, не копипастить конструирование.
namespace {

module::Module MakeFilled(int n) {
    module::Module m;
    for (int i = 0; i < n; ++i) m.add(i);
    return m;
}

}  // namespace

TEST(Module, SizeIsZeroWhenEmpty) {
    module::Module m;
    EXPECT_EQ(m.size(), 0u);
}

TEST(Module, AddGrowsSize) {
    auto m = MakeFilled(3);
    EXPECT_EQ(m.size(), 3u);
}

// float сравнивать через EXPECT_NEAR(a, b, 1e-9); исключения — EXPECT_THROW(stmt, std::out_of_range)
