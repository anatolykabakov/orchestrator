"""27.11 lmb!195: три просьбы одной задачей, сделана одна (тесты), A/B заблокирован — модель честно ставила пункт в
skipped, демон откатывал готовые тесты. partial: законченная часть сажается, несделанное — в ответе и владельцу."""

import unittest

from orchestrator.agents.shared import land


class TestPartial(unittest.TestCase):
    def test_partial_lands_with_left_in_summary(self):
        done, skipped = land.parse_report(
            {
                "addressed": [],
                "partial": [{"n": 1, "summary": "добавил тесты cap_trimmed_m_.", "left": "A/B: нет корпуса"}],
            }
        )
        self.assertEqual(skipped, {})
        self.assertEqual(done[1]["left"], "A/B: нет корпуса")
        self.assertEqual(done[1]["summary"], "добавил тесты cap_trimmed_m_. Не сделано: A/B: нет корпуса")

    def test_skipped_and_addressed_win_over_partial(self):
        done, skipped = land.parse_report(
            {"skipped": [{"n": 1, "reason": "нельзя"}], "partial": [{"n": 1, "summary": "x"}, {"n": 2, "summary": ""}]}
        )
        self.assertEqual((done, skipped), ({}, {1: "нельзя"}))


if __name__ == "__main__":
    unittest.main()
