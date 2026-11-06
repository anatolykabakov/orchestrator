import unittest

from orchestrator_mvp.services.tools import (
    FakeWorkspace, PathEscape, build_analysis_tools,
)

TREES = {
    "proj": {
        "a.cpp": "void foo(int x) {\n  bar(x);\n}\nvoid baz() {\n  foo(1);\n}\n",
        "b.cpp": "void other() {\n  foo(2);  // another caller\n}\n",
    }
}


class TestWorkspace(unittest.TestCase):
    def setUp(self):
        self.ws = FakeWorkspace(TREES)

    def test_read_file_with_lines(self):
        out = self.ws.read_file("proj", "a.cpp", 1, 1)
        self.assertEqual(out, "1: void foo(int x) {")

    def test_read_missing_file_is_text_not_crash(self):
        out = self.ws.read_file("proj", "nope.cpp")
        self.assertTrue(out.startswith("ERROR"))
        self.assertIn("a.cpp", out)

    def test_path_sandbox_rejects_escape(self):
        with self.assertRaises(PathEscape):
            self.ws.read_file("proj", "../../.ssh/id_rsa")
        with self.assertRaises(PathEscape):
            self.ws.read_file("proj", "/etc/passwd")

    def test_grep(self):
        hits = self.ws.grep("proj", r"foo\s*\(")
        paths = {p for p, _, _ in hits}
        self.assertIn("a.cpp", paths)
        self.assertIn("b.cpp", paths)


class TestReviewTools(unittest.TestCase):
    def setUp(self):
        self.tools = build_analysis_tools(FakeWorkspace(TREES), "proj")

    def test_callers_excludes_definition(self):
        out = self.tools["callers"].handler({"symbol": "foo"})
        self.assertIn("a.cpp:5", out)         # вызов foo(1)
        self.assertIn("b.cpp:2", out)         # вызов foo(2)
        self.assertNotIn("void foo", out)     # определение отфильтровано

    def test_tool_validate_missing_arg(self):
        t = self.tools["read_file"]
        self.assertIsNotNone(t.validate({}))         # нет path
        self.assertIsNone(t.validate({"path": "a.cpp"}))

    def test_all_read_only(self):
        self.assertTrue(all(t.read_only for t in self.tools.values()))


if __name__ == "__main__":
    unittest.main()
