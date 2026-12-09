"""Хранитель входа NetBird (deploy/watchdog.py --netbird-keeper): одна ссылка в канале, всегда от живого входа.

28.11: сторож раз в 10 мин постил новую ссылку — к клику она была мёртвой (ожидание входа живёт минуты), в канале
57 постов за полдня."""

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("orc_watchdog", ROOT / "deploy" / "watchdog.py")
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)


class FakeMM:
    def __init__(self):
        self.posts, self.updates, self.deleted, self.n = [], [], [], 0

    def __call__(self):  # MattermostLive() → тот же объект
        return self

    def post(self, channel, text):
        self.n += 1
        self.posts.append(text)
        return f"p{self.n}"

    def update_post(self, pid, text):
        self.updates.append((pid, text))

    def delete(self, pid):
        self.deleted.append(pid)


class TestKeeper(unittest.TestCase):
    def test_one_post_refreshed_then_removed_on_connect(self):
        d = tempfile.mkdtemp()
        mm = FakeMM()
        seq = iter(
            [
                {"connected": False, "link": "https://sso/A"},
                {"connected": False, "link": "https://sso/A"},  # тот же вход ещё ждёт — пост не трогаем
                {"connected": False, "link": "https://sso/B"},  # ожидание кончилось — новая ссылка в тот же пост
                {"connected": True, "link": ""},
            ]
        )
        from orchestrator.core.services.integrations import mattermost, netbird

        with (
            mock.patch.object(W, "KEEPER", Path(d) / "k.json"),
            mock.patch.object(netbird, "login", side_effect=lambda **k: next(seq)),
            mock.patch.object(mattermost, "MattermostLive", mm),
            mock.patch("orchestrator.core.services.identity.notify_channel", return_value="c1"),
            mock.patch("time.sleep"),
        ):
            self.assertEqual(W.keeper(), 0)
            self.assertFalse(os.path.exists(Path(d) / "k.json"))
        self.assertEqual(len(mm.posts), 2)  # ссылка и «подключён»
        self.assertIn("https://sso/A", mm.posts[0])
        self.assertEqual([(p, "https://sso/B" in t) for p, t in mm.updates], [("p1", True)])
        self.assertEqual(mm.deleted, ["p1"])
        self.assertIn("NetBird подключён", mm.posts[1])


if __name__ == "__main__":
    unittest.main()
