"""mm_facts: упоминания без ответа и бэги из MM (заглушка клиента)."""

import time
import unittest

from orchestrator.core.services.integrations import mm_facts as M


class MM:
    def __init__(self, posts, threads):
        self.posts, self.threads = posts, threads

    def me(self):
        return {"username": "me"}

    def search(self, q, limit=30):
        return [
            p
            for p in self.posts
            if (q.startswith("@") and q in p["text"]) or (q.startswith("BAG_") and "BAG_" in p["text"])
        ]

    def thread(self, pid):
        return self.threads.get(pid, [])

    def permalink(self, pid):
        return f"https://mm/pl/{pid}"


class TestMMFacts(unittest.TestCase):
    def test_mentions_and_bags(self):
        now = time.time()
        posts = [
            {"post_id": "a", "author": "ivan", "at": now - 100, "text": "@me посмотри бэг BAG_2026_11_13_10_52_37"},
            {"post_id": "b", "author": "dan", "at": now - 50, "text": "@me ответь"},
            {"post_id": "c", "author": "cp_adasbot-bot", "at": now - 10, "text": "@me отчёт BAG_2026_11_13_11_00_00"},
            {"post_id": "d", "author": "old", "at": now - 3 * 86400, "text": "@me давно"},
        ]
        threads = {"a": [{"author": "me", "at": now - 90, "text": "смотрю"}]}
        mm = MM(posts, threads)
        ment = "\n".join(M.unanswered_mentions(mm))
        self.assertIn("dan: [@me ответь](https://mm/pl/b)", ment)
        self.assertNotIn("ivan", ment)  # ответил в треде
        self.assertNotIn("cp_adasbot", ment)  # бот
        self.assertNotIn("давно", ment)  # старше суток
        self.assertEqual([b["bag"] for b in M.recent_bags(mm)], ["BAG_2026_11_13_10_52_37"])
