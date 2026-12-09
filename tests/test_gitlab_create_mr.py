"""create_mr: assignee — я (в проектах без автоназначения MR висел без assignee, adcu-smoke-test-deploy!33)."""

import unittest

from orchestrator.core.services.gitlab_api.base import GitlabBase
from orchestrator.core.services.gitlab_api.write import WriteMixin


class _Cli:
    def __init__(self, user_fails=False):
        self.calls, self.user_fails = [], user_fails

    def json(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path == "/api/v4/user":
            if self.user_fails:
                raise OSError("401")
            return {"id": 42, "username": "me"}
        return {"iid": 7}


class _Gl(WriteMixin, GitlabBase):
    def __init__(self, cli):
        self.cli, self._me = cli, None


class TestCreateMr(unittest.TestCase):
    def test_assignee_is_me(self):
        gl = _Gl(_Cli())
        self.assertEqual(gl.create_mr("g/p", "b", "master", "t", "d"), "g/p!7")
        self.assertEqual(gl.cli.calls[-1][2]["assignee_id"], 42)

    def test_no_user_no_assignee(self):
        gl = _Gl(_Cli(user_fails=True))
        self.assertEqual(gl.create_mr("g/p", "b", "master", "t"), "g/p!7")
        self.assertNotIn("assignee_id", gl.cli.calls[-1][2])


if __name__ == "__main__":
    unittest.main()
