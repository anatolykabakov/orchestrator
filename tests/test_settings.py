import os
import unittest

from orchestrator.core.settings import Settings, parse_yaml, load_settings

YAML = """
# comment
user:
  name: anatoly
  admin: true
review:
  projects:
    - adas/software/appware
    - adas/software/local_map_builder
  max_mrs_per_run: 3
  ratio: 0.5
empty:
"""


class TestYaml(unittest.TestCase):
    def test_nested_maps_and_scalars(self):
        d = parse_yaml(YAML)
        self.assertEqual(d["user"]["name"], "anatoly")
        self.assertIs(d["user"]["admin"], True)
        self.assertEqual(d["review"]["max_mrs_per_run"], 3)
        self.assertEqual(d["review"]["ratio"], 0.5)

    def test_list_of_scalars(self):
        d = parse_yaml(YAML)
        self.assertEqual(d["review"]["projects"], ["adas/software/appware", "adas/software/local_map_builder"])

    def test_empty_value_is_none(self):
        self.assertIsNone(parse_yaml(YAML)["empty"])

    def test_inline_list_and_map(self):
        """09.12: `new_ticket: {other: notify}` читалось строкой — рамка автономии не действовала."""
        d = parse_yaml("autonomy:\n  new_ticket: {other: notify, owner: auto}\nskip: []\nwhere: [gitlab, jira]\n")
        self.assertEqual(d["autonomy"]["new_ticket"], {"other": "notify", "owner": "auto"})
        self.assertEqual(d["skip"], [])
        self.assertEqual(d["where"], ["gitlab", "jira"])
        self.assertEqual(Settings(d).get("autonomy.new_ticket.other"), "notify")


class TestSettings(unittest.TestCase):
    def test_dotted_get(self):
        s = Settings(parse_yaml(YAML))
        self.assertEqual(s.get("review.max_mrs_per_run"), 3)
        self.assertEqual(s.get("review.nope", "def"), "def")

    def test_layering_overrides(self):
        base = Settings({"review": {"max_mrs_per_run": 3, "projects": ["a"]}})
        merged = base.merged({"review": {"max_mrs_per_run": 1}})
        self.assertEqual(merged.get("review.max_mrs_per_run"), 1)
        self.assertEqual(merged.get("review.projects"), ["a"])  # не затёрт

    def test_env_overlay(self):
        os.environ["ORC_REVIEW__MAX_MRS_PER_RUN"] = "7"
        try:
            s = load_settings(YAML, env_prefix="ORC_")
            self.assertEqual(s.get("review.max_mrs_per_run"), 7)
        finally:
            del os.environ["ORC_REVIEW__MAX_MRS_PER_RUN"]


if __name__ == "__main__":
    unittest.main()


class TestValidate(unittest.TestCase):
    def test_nested_key_typo(self):
        """O5: опечатка во вложенном ключе — в списке проблем; свободные секции (checkouts) — нет."""
        from orchestrator.core.settings import Settings, validate

        out = validate(
            Settings(
                {
                    "user": {"login": "x"},
                    "jira_close": {"stauts": "Готово", "status": "Готово"},
                    "inbox": {"work_attempts": 2},
                    "checkouts": {"adas/x/y": "~/y"},
                }
            )
        )
        self.assertEqual(
            out, ["settings: неизвестный ключ `jira_close.stauts` — опечатка? (известные: config/settings.yaml)"]
        )

    def test_unknown_section_and_missing_login(self):
        from orchestrator.core.settings import Settings, validate

        probs = validate(Settings({"reveiw": {}, "user": {}}))
        self.assertTrue(any("reveiw" in p for p in probs))
        self.assertTrue(any("user.login" in p for p in probs))
        self.assertEqual(validate(Settings({"review": {}, "user": {"login": "x"}})), [])

    def test_shipped_settings_are_clean(self):
        import os
        from orchestrator.core.settings import load_settings, validate

        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.assertEqual(validate(load_settings(open(os.path.join(here, "config", "settings.yaml")).read())), [])

    def test_env_flags_are_not_sections(self):
        from unittest import mock
        from orchestrator.core.settings import load_settings, validate

        with mock.patch.dict("os.environ", {"ORC_NO_PROXYCHAINS": "1", "ORC_REVIEWW__MAX": "2"}):
            out = validate(load_settings("user:\n  login: me\n"))
        self.assertEqual(len(out), 1)  # флаг окружения — не секция; ORC_REVIEWW__… — опечатка секции
        self.assertIn("revieww", out[0])


class TestInlineComments(unittest.TestCase):
    def test_comment_after_quoted_value_is_stripped(self):
        from orchestrator.core.settings import parse_yaml

        got = parse_yaml(
            'a:\n  status: "Готово"   # имя статуса\n  url: "http://x/#frag"  # c\n  h: "#tag"\n  n: 5 # x\n'
        )
        self.assertEqual(got, {"a": {"status": "Готово", "url": "http://x/#frag", "h": "#tag", "n": 5}})
