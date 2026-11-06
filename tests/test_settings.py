import os
import unittest

from orchestrator_mvp.core.settings import Settings, parse_yaml, load_settings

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
        self.assertEqual(d["review"]["projects"],
                         ["adas/software/appware", "adas/software/local_map_builder"])

    def test_empty_value_is_none(self):
        self.assertIsNone(parse_yaml(YAML)["empty"])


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
