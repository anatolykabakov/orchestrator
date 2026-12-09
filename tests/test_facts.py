"""facts: версии, «есть ли фикс в пине», разбор сборки — без сети (заглушка GitLab API)."""

import unittest
from unittest import mock

from orchestrator.core.services import facts as F
from orchestrator.core.services.facts import build as FB, work as FW  # подменяем там, где зовут


class Cli:
    def __init__(self, routes):
        self.routes = routes

    def json(self, method, path, body=None):
        for k, v in self.routes.items():
            if k in path:
                return v
        return None

    def raw(self, method, path):
        return self.json(method, path) or ""


class G:
    def __init__(self, routes, ticket_mrs=None, merge_sha="fix1"):
        self.cli, self._t, self._m = Cli(routes), ticket_mrs or [], merge_sha

    def mrs_for_ticket(self, key, state="opened"):
        return self._t

    def mr_state(self, proj, iid):
        return {"merge_sha": self._m}

    def tags_containing(self, proj, sha):
        return ["v0.15.0", "v0.15.1", "nightly"]


LOCK = '"navigation/0.14.1@atom/stable#r%1", "local_map_builder/0.4.13-5-gabc1234@atom/mr-9#r%2"'


class TestFacts(unittest.TestCase):
    def test_ver(self):
        self.assertLess(F._ver("0.15.0-rc.2"), F._ver("0.15.0"))
        self.assertLess(F._ver("0.14.1-26-gec907d2f"), F._ver("0.15.0"))
        self.assertEqual(F._ver("garbage"), ())

    def test_pins(self):
        g = G({"conan.lock": LOCK})
        self.assertEqual(
            F.pins(g, "s"), {"navigation": "0.14.1@atom/stable", "local_map_builder": "0.4.13-5-gabc1234@atom/mr-9"}
        )

    def test_where_fix_by_tag_and_by_merge_base(self):
        routes = {"conan.lock": LOCK, "repository/branches": [], "merge_base": {"id": "fix1"}}
        g = G(
            routes,
            ticket_mrs=[
                {"id": "adas/software/navigation/navigation!5", "state": "merged", "title": "fix"},
                {
                    "id": "adas/software/calibration-and-mapping/local_map_builder!7",
                    "state": "merged",
                    "title": "lmb fix",
                },
            ],
        )
        pk = {
            "navigation": "adas/software/navigation/navigation",
            "local_map_builder": "adas/software/calibration-and-mapping/local_map_builder",
        }
        with mock.patch.object(FB, "packages", return_value=pk):
            out = F.where_fix(g, "ADAS-1")
        self.assertIn("первый тег с фиксом v0.15.0", out)
        self.assertIn("navigation 0.14.1@atom/stable — фикс НЕТ", out)  # 0.14.1 < 0.15.0
        self.assertIn("local_map_builder 0.4.13-5-gabc1234@atom/mr-9 — фикс есть", out)  # merge-base = фикс


if __name__ == "__main__":
    unittest.main()


class TestCleanup(unittest.TestCase):
    def test_idle_drafts_and_dupes(self):
        rows = [
            {
                "iid": 1,
                "title": "Draft: ADAS-1: old thing",
                "draft": True,
                "updated_at": "2026-01-01T00:00:00Z",
                "web_url": "u1",
                "project_id": 7,
            },
            {
                "iid": 2,
                "title": "ADAS-2: same title here",
                "draft": False,
                "updated_at": "2099-01-01T00:00:00Z",
                "web_url": "u2",
                "project_id": 7,
            },
            {
                "iid": 3,
                "title": "ADAS-3: same title here",
                "draft": False,
                "updated_at": "2099-01-01T00:00:00Z",
                "web_url": "u3",
                "project_id": 7,
            },
        ]
        g = G({"merge_requests?author_username": rows})
        g.me = lambda: "me"
        out = "\n".join(F.cleanup(g))
        self.assertIn("[!1](u1) черновик", out)
        self.assertIn("дубли: [!2](u2), [!3](u3)", out)


class TestIncrement(unittest.TestCase):
    def test_mrs_between_versions(self):
        routes = {
            "repository/commits/old": {"id": "a", "short_id": "a", "title": "t"},
            "repository/commits/new": {"id": "b", "short_id": "b", "title": "t"},
            "conan.lock/raw?ref=a": '"navigation/0.14.0@atom/stable#r%1"',
            "conan.lock/raw?ref=b": '"navigation/0.15.0@atom/stable#r%1"',
            "repository/tags/v0.14.0": {"name": "v0.14.0"},
            "repository/tags/v0.15.0": {"name": "v0.15.0"},
            "repository/compare": {
                "commits": [
                    {
                        "message": "Merge branch 'x' into 'dev'\n\nADAS-1: fix lanes\n\nSee merge request adas/nav!413",
                        "title": "Merge",
                    }
                ]
            },
            "/api/v4/projects/adas%2Fsoftware%2Fnavigation%2Fnavigation": {"web_url": "https://gl/nav"},
        }
        g = G(routes)
        with mock.patch.object(FW, "packages", return_value={"navigation": "adas/software/navigation/navigation"}):
            out = F.increment(g, "old", "new")
        self.assertIn("navigation: 0.14.0@atom/stable → 0.15.0@atom/stable", out)
        self.assertIn("[!413](https://gl/nav/-/merge_requests/413) ADAS-1: fix lanes", out)


class TestStage3(unittest.TestCase):
    def test_jira_hygiene(self):
        tickets = [
            {"id": "ADAS-1", "status": "Backlog", "title": "a", "messages": [{"text": "есть"}]},
            {"id": "ADAS-2", "status": "Сделать", "title": "b", "messages": [{"text": ""}]},
            {"id": "ADAS-3", "status": "В работе", "title": "c", "messages": [{"text": "x"}]},
        ]
        tm = {"ADAS-1": [{"state": "merged"}], "ADAS-2": [{"state": "opened"}], "ADAS-3": [{"state": "merged"}]}
        out = "\n".join(F.jira_hygiene(tickets, tm))
        self.assertIn("ADAS-1 в «Backlog», а MR смержены", out)
        self.assertIn("ADAS-2 в «Сделать», а MR открыт", out)
        self.assertIn("ADAS-2 без описания", out)
        self.assertNotIn("ADAS-3", out)

    def test_untagged_merge(self):
        rows = [
            {
                "references": {"full": "adas/software/navigation/navigation!5"},
                "merge_commit_sha": "m1",
                "title": "fix",
                "web_url": "u",
                "merged_at": "2026-11-13T10:00:00Z",
            }
        ]
        g = G({"state=merged": rows})
        g.me = lambda: "me"
        g.tags_containing = lambda p, s: []
        with mock.patch.object(FW, "packages", return_value={"navigation": "adas/software/navigation/navigation"}):
            out = "\n".join(F.untagged_merges(g))
        self.assertIn("тега с ним нет: пакет navigation не выпущен", out)


class TestRideWithFix(unittest.TestCase):
    """Ревью 26.11 п.72: заезд — бег на сборке с фиксом (коммит прошивки бега), не «фикс есть в ветке заезда»."""

    def _gl(self, proj):
        from types import SimpleNamespace

        return SimpleNamespace(
            mrs_for_ticket=lambda key, state="all": [{"id": f"{proj}!5", "project": proj, "state": "merged"}],
            mr_state=lambda p, iid: {"merge_sha": "fixsha", "merged_at": "2026-11-24T10:00:00Z"},
            tags_containing=lambda p, s: ["v0.4.15"],
        )

    ROWS = [
        {"bag_name": "BAG_OLD", "adas_root_commit": "c_old", "record_date": "2026-11-25T08:00:00", "vehicle": "v1"},
        {"bag_name": "BAG_NEW", "adas_root_commit": "c_new", "record_date": "2026-11-26T08:00:00", "vehicle": "v1"},
        {"bag_name": "BAG_BEFORE", "adas_root_commit": "c_new", "record_date": "2026-11-20T08:00:00", "vehicle": "v1"},
    ]

    def test_package_fix_needs_bag_with_fixed_pin(self):
        gl = self._gl("g/lmb")
        pins = {
            "c_old": {"local_map_builder": "0.4.14@atom/stable"},
            "c_new": {"local_map_builder": "0.4.15@atom/stable"},
        }
        with (
            mock.patch.object(FB, "packages", return_value={"local_map_builder": "g/lmb"}),
            mock.patch.object(FB, "pins", side_effect=lambda g, c: pins.get(c, {})),
        ):
            self.assertIn("BAG_NEW", F.ride_with_fix(gl, "ADAS-1", self.ROWS))
            self.assertEqual(F.ride_with_fix(gl, "ADAS-1", self.ROWS[:1]), "")  # только бег без фикса

    def test_firmware_fix_by_ancestry(self):
        gl = self._gl(F.ADCU)
        with (
            mock.patch.object(FB, "packages", return_value={}),
            mock.patch.object(FB, "_contains", side_effect=lambda g, p, fix, pin: "да" if "c_new" in pin else "нет"),
        ):
            self.assertIn("BAG_NEW", F.ride_with_fix(gl, "ADAS-1", self.ROWS))
            self.assertEqual(F.ride_with_fix(gl, "ADAS-1", self.ROWS[:1]), "")
