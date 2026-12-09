"""Аудит 28.11 №6: ветка orc/<KEY> есть на GitLab, а открытого MR нет — задача не зацикливается на отказе push."""

import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.shared import land as W
from orchestrator.agents.task import checkout as L


def _ctx(gl):
    return SimpleNamespace(
        services=SimpleNamespace(gitlab=gl),
        settings={},
        log=SimpleNamespace(info=lambda *a: None, warn=lambda *a: None),
    )


class Gl:
    def __init__(self, branches, history):
        self.branches, self.history = branches, history

    def mrs_for_ticket(self, key, repo):
        return []

    def branch_sha(self, repo, branch):
        return "sha" if branch in self.branches else ""

    def mrs_of_branch(self, repo, branch):
        return self.history

    def default_branch(self, repo):
        return "master"


class TestCheckoutExistingBranch(unittest.TestCase):
    def _run(self, gl):
        with (
            mock.patch.object(L, "repo_style", return_value={"branch": "orc/{key}"}),
            mock.patch.object(L, "ensure_repo", return_value="/wt-ensure") as ens,
            mock.patch.object(L, "fresh_worktree", return_value="/wt-fresh") as fresh,
        ):
            out = L._checkout(_ctx(gl), "ADAS-1", "g/p")
        return out, ens, fresh

    def test_orphan_branch_without_any_mr_is_continued(self):
        (wt, branch, mr), ens, fresh = self._run(Gl({"orc/ADAS-1"}, []))
        self.assertEqual((wt, branch, mr), ("/wt-ensure", "orc/ADAS-1", ""))
        fresh.assert_not_called()

    def test_branch_of_closed_mr_gets_new_name(self):
        (wt, branch, _), ens, fresh = self._run(Gl({"orc/ADAS-1", "orc/ADAS-1-2"}, [{"iid": 5, "state": "closed"}]))
        self.assertEqual((wt, branch), ("/wt-fresh", "orc/ADAS-1-3"))
        ens.assert_not_called()

    def test_no_branch_is_fresh_as_before(self):
        (wt, branch, _), _ens, fresh = self._run(Gl(set(), []))
        self.assertEqual((wt, branch), ("/wt-fresh", "orc/ADAS-1"))


class TestCreateMrFailure(unittest.TestCase):
    def test_push_counts_when_create_mr_fails(self):
        def boom(*a, **k):
            raise RuntimeError("HTTP Error 502: Bad Gateway")

        heads = iter(["a", "b", "b", "b"])
        gl = SimpleNamespace(create_mr=boom, default_branch=lambda r: "master")
        ctx = SimpleNamespace(
            services=SimpleNamespace(gitlab=gl),
            log=SimpleNamespace(warn=lambda *a: None),
            effect=lambda action, target, fn, **kw: fn(),
        )
        with (
            mock.patch.object(W, "stage_all"),
            mock.patch.object(W, "_git", side_effect=lambda wt, *a: next(heads)),
            mock.patch.object(W, "push_branch", return_value=True),
            mock.patch.object(W, "git_authurl"),
            mock.patch.object(W, "remember_push"),
        ):
            how, mr = W.push_branch_mr(ctx, "g/p", "/wt", "orc/ADAS-1", "msg", ref="g/p (ADAS-1)")
        self.assertEqual((how, mr), ("pushed", ""))


if __name__ == "__main__":
    unittest.main()
