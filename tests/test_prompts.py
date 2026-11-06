import unittest

from orchestrator_mvp.agents import prompts
from orchestrator_mvp.agents.prompts import DIAGNOSE_SYS, JUDGE_SYS, REVIEW_SYS


class TestSourceOrder(unittest.TestCase):
    def test_list_is_ordered_runbook_code_data(self):
        s = prompts.SOURCE_ORDER
        self.assertLess(s.index("1. рунбук"), s.index("2. код"))
        self.assertLess(s.index("2. код"), s.index("3. дифф"))

    def test_trust_code_rule_present(self):
        self.assertIn("верь коду", prompts.SOURCE_ORDER)

    def test_all_three_sys_prompts_carry_the_list(self):
        for sysp in (REVIEW_SYS, JUDGE_SYS, DIAGNOSE_SYS):
            self.assertIn("СТРОГО в этом порядке", sysp)
            self.assertIn("3. дифф", sysp)


if __name__ == "__main__":
    unittest.main()
