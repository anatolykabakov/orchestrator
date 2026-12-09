"""mrs_for_ticket: ключ целиком (ADAS-123 ≠ ADAS-1234), признак «мой MR» (ревью кода H5)."""

import unittest

from orchestrator.core.services.gitlab_api.queries import MrQueriesMixin


class Cli:
    def __init__(self, rows):
        self.rows = rows

    def json(self, method, path, body=None):
        return self.rows


class G(MrQueriesMixin):
    def __init__(self, rows):
        self.cli = Cli(rows)

    def me(self):
        return "me"


def row(iid, title, branch, author):
    return {
        "web_url": f"https://gl/g/p/-/merge_requests/{iid}",
        "title": title,
        "source_branch": branch,
        "author": {"username": author},
        "state": "opened",
        "sha": "s",
    }


class TestMatch(unittest.TestCase):
    def test_exact_key_and_mine(self):
        g = G(
            [
                row(1, "ADAS-123: fix", "b1", "me"),
                row(2, "ADAS-1234: other", "b2", "me"),
                row(3, "x", "fix/ADAS-123-y", "ivan"),
                row(4, "XADAS-123", "b4", "me"),
            ]
        )
        got = g.mrs_for_ticket("ADAS-123")
        self.assertEqual([m["iid"] for m in got], [1, 3])
        self.assertEqual([m["mine"] for m in got], [True, False])
