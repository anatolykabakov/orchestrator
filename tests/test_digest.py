import tempfile
import unittest

from orchestrator.agents.digest import classify_mr, extract_key, urgency
from orchestrator.bootstrap import build_environment
from orchestrator.core import registry
from orchestrator.runtime import Runner


def _sig(**kw):
    base = dict(
        draft=False,
        ci="success",
        unresolved=0,
        last_by_me=False,
        approved=0,
        approvals_required=1,
        reviewers=1,
        has_conflicts=False,
        updated_days=1,
    )
    base.update(kw)
    return base


class TestClassify(unittest.TestCase):
    def test_draft(self):
        self.assertEqual(classify_mr(_sig(draft=True)), "draft")

    def test_red_ci_or_conflict_is_waiting_author(self):
        self.assertEqual(classify_mr(_sig(ci="failed")), "waiting_author")
        self.assertEqual(classify_mr(_sig(has_conflicts=True)), "waiting_author")

    def test_unresolved_ball_in_court(self):
        self.assertEqual(classify_mr(_sig(unresolved=1, last_by_me=False)), "waiting_author")
        self.assertEqual(classify_mr(_sig(unresolved=1, last_by_me=True)), "waiting_rereview")

    def test_stuck_no_reviewer_no_approvals(self):
        self.assertEqual(classify_mr(_sig(reviewers=0, approved=0, updated_days=4)), "stuck")

    def test_ready_when_approved_and_green(self):
        self.assertEqual(classify_mr(_sig(approved=1, approvals_required=1, ci="success")), "ready")

    def test_waiting_review_default(self):
        self.assertEqual(
            classify_mr(_sig(reviewers=1, approved=0, updated_days=1)), "waiting_review"
        )

    def test_stale(self):
        self.assertEqual(classify_mr(_sig(reviewers=1, approved=0, updated_days=30)), "stale")


class TestLink(unittest.TestCase):
    def test_extract_key(self):
        self.assertEqual(extract_key("ADAS-52486: foo"), "ADAS-52486")
        self.assertEqual(extract_key("no key", "feature/ADAS-99/x"), "ADAS-99")
        self.assertEqual(extract_key("nothing"), "")

    def test_urgency_order(self):
        self.assertLess(urgency("waiting_author"), urgency("waiting_review"))
        self.assertLess(urgency("waiting_review"), urgency("draft"))


class TestDigestPipeline(unittest.TestCase):
    def test_renders_on_fakes(self):
        env = build_environment(tempfile.mkdtemp(prefix="dig_"), quiet=True)
        out = Runner(env.ctx_factory, env.ledger).run(registry.resolve("digest"), dry_run=True)
        self.assertEqual(out.status, "ok")
        self.assertIn("СТАТУС", out.value["digest"])
        self.assertIn("counts", out.value)


if __name__ == "__main__":
    unittest.main()
