"""Ссылки в постах Mattermost: относительные — в код (MM достраивает их своим хостом в битые; 27.11, ADAS-55590)."""

import unittest

from orchestrator.services.integrations.mattermost import mm_links


class MmLinks(unittest.TestCase):
    def test_relative_to_code(self):
        self.assertEqual(
            mm_links("в ([base_types.h](src/aw-cpp/include/aw/messaging/base_types.h), стр. 78)"),
            "в (`base_types.h`, стр. 78)",
        )
        self.assertEqual(mm_links("[`node.cpp`](src/node.cpp:105)"), "`node.cpp`")

    def test_absolute_untouched(self):
        s = "[rc!1](https://gitlab.int.e-kama.com/adas/software/rc/-/merge_requests/1) [x](#note_1) [m](mailto:a@b)"
        self.assertEqual(mm_links(s), s)


if __name__ == "__main__":
    unittest.main()
