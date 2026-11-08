import os
import re
import unittest

from orchestrator.agents import prompts


class TestSourceOrder(unittest.TestCase):
    def test_list_is_ordered_runbook_code_data(self):
        s = prompts.SOURCE_ORDER
        self.assertLess(s.index("1. рунбук"), s.index("2. код"))
        self.assertLess(s.index("2. код"), s.index("3. дифф"))

    def test_trust_code_rule_present(self):
        self.assertIn("верь коду", prompts.SOURCE_ORDER)

    def test_review_sys_carries_the_list(self):
        self.assertIn("СТРОГО в этом порядке", prompts.REVIEW_SYS)
        self.assertIn("3. дифф", prompts.REVIEW_SYS)


class TestPromptFiles(unittest.TestCase):
    """Каждый md в config/prompts кем-то загружается — мёртвых промптов нет."""

    def test_no_dead_prompt_files(self):
        src = open(prompts.__file__, encoding="utf-8").read()
        loaded = set(re.findall(r'_p\("([\w.]+)"\)', src)) | {"runbook.head"}
        files = {f[:-3] for f in os.listdir(prompts._DIR) if f.endswith(".md")}
        self.assertEqual(files - loaded, set(), "лишние md в config/prompts")
        self.assertEqual(loaded - files, set(), "загружаются несуществующие md")

    def test_templates_format(self):
        prompts.FC_TRIAGE.format(
            mr="m", ticket="", branch="b", repo="r", resume="", title="t", description="d", threads="#1"
        )
        prompts.FC_FIX.format(repo="r", tasks="#1 x")
        prompts.FC_DESCRIPTION.format(mr="m", notes="-", done="-", body="b")
        prompts.CHAT_THREAD.format(mr="m", url="u", ticket="", resume="")


if __name__ == "__main__":
    unittest.main()
