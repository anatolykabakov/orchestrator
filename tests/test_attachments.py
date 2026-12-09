"""Вложения MM → скачать, распаковать, посмотреть; перф-трейсы прошивки → сводка (03.12, архив Тимура в треде)."""

import io
import os
import tarfile
import tempfile
import unittest
import zipfile
from unittest import mock

from orchestrator.core.services import files, perf
from orchestrator.core.services.fakes import FakeMattermost

STAT = """
 Performance counter stats for process id '558':

        2959251522      cache-references                 #  116.543 M/sec                    (86.91%)
         153059724      cache-misses                     #    5.172 % of all cache refs      (87.43%)
       46834004975      cycles                           #    1.844 GHz                      (87.42%)
          25386.07 msec task-clock                       #    2.530 CPUs utilized
        6896123658      instructions                     #    0.15  insn per cycle           (87.78%)
            235289      context-switches                 #    9.266 K/sec
             61739      cpu-migrations                   #    2.431 K/sec
       25622868344      cycles:u                         #    1.009 GHz                      (88.62%)

      10.035791044 seconds time elapsed
"""


def _tar(path: str, members: dict, mode: str = "w") -> None:
    with tarfile.open(path, mode) as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))


def _write(path: str, text: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class UnpackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_nested_tar_and_marker(self):
        inner = os.path.join(self.tmp, "perf_traces.tar")
        _tar(inner, {"out/perf.stat.atom_app": STAT.encode()})
        outer = os.path.join(self.tmp, "all.tar.xz")
        with open(inner, "rb") as f:
            _tar(outer, {"run/0/perf_traces.tar": f.read(), "run/readme.txt": b"hi"}, "w:xz")
        r = files.unpack(outer)
        self.assertEqual(len(r["archives"]), 2)
        stat = os.path.join(r["dir"], "run/0/perf_traces.tar.d/out/perf.stat.atom_app")
        self.assertTrue(os.path.exists(stat))
        self.assertIn("файлов 3", files.listing(r["dir"]))  # tar, вложенный stat, readme; метка не считается
        self.assertIn("распакован раньше", files.unpack(outer)["archives"][0])

    def test_traversal_rejected(self):
        bad = os.path.join(self.tmp, "bad.tar")
        _tar(bad, {"../escape.txt": b"x"})
        with self.assertRaises(ValueError):
            files.unpack(bad)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "escape.txt")))

    def test_symlink_skipped(self):
        arc = os.path.join(self.tmp, "l.tar")
        with tarfile.open(arc, "w") as tf:
            link = tarfile.TarInfo("etc")
            link.type, link.linkname = tarfile.SYMTYPE, "/etc"
            tf.addfile(link)
        r = files.unpack(arc)
        self.assertEqual(r["skipped"], ["etc (не файл)"])
        self.assertFalse(os.path.lexists(os.path.join(r["dir"], "etc")))

    def test_zip_and_limit(self):
        arc = os.path.join(self.tmp, "a.zip")
        with zipfile.ZipFile(arc, "w") as zf:
            zf.writestr("a/b.txt", "1234")
        with mock.patch.object(files, "MAX_BYTES", 2):
            with self.assertRaises(ValueError):
                files.unpack(arc, os.path.join(self.tmp, "lim"))
        self.assertTrue(os.path.exists(os.path.join(files.unpack(arc)["dir"], "a/b.txt")))


class PerfTest(unittest.TestCase):
    def test_parse_stat(self):
        m = perf.parse_stat(STAT)
        self.assertAlmostEqual(m["cpus"], 2.53, places=2)
        self.assertAlmostEqual(m["ghz"], 1.84, places=2)
        self.assertAlmostEqual(m["ipc"], 0.147, places=3)
        self.assertAlmostEqual(m["cache_miss_pct"], 5.17, places=2)
        self.assertAlmostEqual(m["ctxsw_s"], 23445, delta=1)

    def test_summary_runs_dedup_and_version(self):
        root = tempfile.mkdtemp()
        for run, stat in (
            ("0", STAT),
            ("1", STAT.replace("25386.07", "30000.00")),
            ("10", STAT.replace("235289", "1")),
        ):
            d = os.path.join(root, run, "perf_traces")
            os.makedirs(os.path.join(d, "app_info"))
            _write(os.path.join(d, "perf.stat.atom_app"), stat)
            _write(
                os.path.join(d, "app_info", "git_info.json"),
                '{"root": {"commit": "31e01addffff", "message": "m", "author": "a", "date": "2026-12-02T12:30"}}',
            )
        dup = os.path.join(root, "0", "perf_traces.tar.d")  # тот же прогон ещё и из .tar
        os.makedirs(dup)
        _write(os.path.join(dup, "perf.stat.atom_app"), STAT)
        with mock.patch.object(perf, "perf_bin", return_value=""):
            text = perf.summary(root)
        self.assertIn("adcu_soc_sw 31e01add", text)
        self.assertIn("прогонов: 3", text)
        rows = [ln.split(" | ")[0] for ln in text.splitlines() if " | " in ln][1:]
        self.assertEqual(rows, ["0", "1", "10", "медиана"])
        self.assertIn("perf.stat.* не найден", perf.summary(tempfile.mkdtemp()))


class MmToolsTest(unittest.TestCase):
    def setUp(self):
        from orchestrator.core.mcp.gitlab_tools import files as tools

        self.tools = tools
        self.root = tempfile.mkdtemp()
        self.var = os.path.join(self.root, "var", "mm_files", "f" * 26)
        os.makedirs(self.var)
        arc = os.path.join(self.var, "traces.tar.gz")
        _tar(arc, {"0/perf_traces/perf.stat.atom_app": STAT.encode()}, "w:gz")
        post = {
            "post_id": "p" * 26,
            "author": "timur",
            "at": "02.12 14:40",
            "text": "перф",
            "files": [{"id": "f" * 26, "name": "traces.tar.gz", "size": os.path.getsize(arc), "mime": ""}],
        }
        self.mm = FakeMattermost(threads={"p" * 26: [post]})
        self.mm.downloads["f" * 26] = arc
        self.patches = [
            mock.patch.object(tools.C, "_mm", return_value=self.mm),
            mock.patch.object(tools.paths, "ROOT", self.root),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_list_by_permalink(self):
        out = self.tools._list({"post": "https://time.e-kama.com/atom/pl/" + "p" * 26})
        self.assertIn("traces.tar.gz", out)
        self.assertIn("f" * 26, out)

    def test_download_unpacks_and_points_to_perf(self):
        out = self.tools._download({"file": "f" * 26})
        self.assertIn("распаковано: 1", out)
        self.assertIn("perf.stat.atom_app", out)
        self.assertIn("perf_summary", out)
        d = os.path.join(self.var, "traces.tar.gz.d")
        self.assertIn("прогонов: 1", self.tools._perf({"dir": d}))

    def test_paths_outside_downloads_refused(self):
        with self.assertRaises(ValueError):
            self.tools._unpack({"path": "/etc/passwd"})
        with self.assertRaises(ValueError):
            self.tools._perf({"dir": os.path.join(self.var, "..", "..", "..")})


class TaskThreadTest(unittest.TestCase):
    """Тред до просьбы → в задачу (03.12 ADAS-55753: данные Тимура выше просьбы до задачи не доходили)."""

    def _ctx(self, posts, **settings):
        from types import SimpleNamespace

        from orchestrator.core.context import Logger
        from orchestrator.core.settings import Settings

        mm = FakeMattermost(threads={"root": posts})
        return SimpleNamespace(
            settings=Settings(settings), services=SimpleNamespace(mattermost=mm), log=Logger(quiet=True)
        )

    def test_before_request_with_attachments(self):
        from orchestrator.agents.chat.mm_work import _thread_before

        posts = [
            {"post_id": "root", "author": "anatoly", "at": 1.0, "text": "ADAS-55753 замеры", "files": []},
            {
                "post_id": "p2",
                "author": "timur",
                "at": 2.0,
                "text": "вот перф трейсы",
                "files": [{"id": "fid", "name": "perf.tar.xz", "size": 30_800_000}],
            },
            {"post_id": "p3", "author": "timur", "at": 3.0, "text": "x" * 5000, "files": []},
            {"post_id": "req", "author": "anatoly", "at": 4.0, "text": "@qwen проанализируй", "files": []},
            {"post_id": "p5", "author": "timur", "at": 5.0, "text": "после просьбы", "files": []},
        ]
        msg = {"post_id": "req", "root_id": "root"}
        out = _thread_before(self._ctx(posts), msg)
        self.assertIn("timur: вот перф трейсы 📎 perf.tar.xz (30.8 МБ, id fid)", out)
        self.assertIn("anatoly: ADAS-55753 замеры", out)
        self.assertIn("…[обрезано: 3000 из 5000]", out)
        self.assertNotIn("проанализируй", out)
        self.assertNotIn("после просьбы", out)
        capped = _thread_before(self._ctx(posts, task={"thread_chars": 100}), msg)
        self.assertTrue(capped.startswith("…") and capped.endswith("[обрезано: 3000 из 5000]"))

    def test_no_thread(self):
        from orchestrator.agents.chat.mm_work import _thread_before

        self.assertEqual(_thread_before(self._ctx([]), {"post_id": "req", "root_id": ""}), "")


class ThreadContextTest(unittest.TestCase):
    def test_attachment_line(self):
        from orchestrator.agents.chat.mm_context import attached

        line = attached({"files": [{"id": "abc", "name": "x.png", "size": 2048}]})
        self.assertEqual(line, " 📎 x.png (2.0 КБ, id abc)")
        self.assertEqual(attached({}), "")


if __name__ == "__main__":
    unittest.main()
