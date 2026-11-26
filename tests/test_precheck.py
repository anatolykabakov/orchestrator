"""precheck: правила по памяти ревьюеров на синтетическом диффе."""

import unittest

from orchestrator.agents.care.mr.precheck import rules

DIFF = """--- a/conan/conanfile.py
+++ b/conan/conanfile.py
@@ -1,2 +1,2 @@
-            "navigation/0.14.1@atom/stable",
+            "navigation/0.14.1-26-gec907d2f@atom/mr-254",
--- a/config/lmb.json
+++ b/config/lmb.json
@@ -1,3 +1,2 @@
-  "width_memory_tau_s": 2.0,
   "keep": 1,
--- a/src/node.cpp
+++ b/src/node.cpp
@@ -1,1 +1,4 @@
+#include <spdlog/spdlog.h>
+auto t = std::chrono::steady_clock::now();
+std::mutex m_;
+// TEST(Foo, Bar)
-  pub("/vehicle/atom/adcu/LocalMap");
+  pub("/vehicle/atom/adcu/LocalMapV2");
"""


class TestPrecheck(unittest.TestCase):
    def test_rules(self):
        out = "\n".join(rules(DIFF, {"id": "g/p!1", "draft": False, "description": ""}))
        for s in (
            "лок не перегенерирован",
            "navigation/0.14.1-26-gec907d2f@atom/mr-254",
            "width_memory_tau_s",
            "/vehicle/atom/adcu/LocalMap",
            "spdlog",
            "свои часы",
            "сырые примитивы",
            "закомментированный тест",
            "опиши g/p!1",
        ):
            self.assertIn(s, out)

    def test_draft_allows_test_channel_pins(self):
        out = "\n".join(rules(DIFF, {"id": "g/p!1", "draft": True, "description": "x" * 200}))
        self.assertNotIn("тестовом канале", out)
        self.assertNotIn("опиши", out)
