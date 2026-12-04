r"""Блок действий чата с обратными косыми Doxygen (\brief, \param) разбирается, а не теряется (02.12 adas-aw:
«заведи задачу …doxygen» — json.loads упал на \p, в тред ушло «заведу задачу» без задачи)."""

import unittest

from orchestrator.agents.inbox.mm_actions import _loads_lenient, actions

FENCE = "`" * 3


def _reply(block: str) -> str:
    return f"Понял — заведу.\n\n{FENCE}json\n{block}\n{FENCE}"


class LenientActionsTest(unittest.TestCase):
    def test_doxygen_backslashes_kept_literally(self):
        text, acts, broken = actions(_reply(r'{"actions": [{"ticket": "стиль \brief + \param/\return, \file"}]}'))
        self.assertFalse(broken)
        self.assertEqual(text, "Понял — заведу.")
        self.assertEqual(acts, [{"ticket": r"стиль \brief + \param/\return, \file"}])

    def test_valid_escapes_untouched_in_fallback(self):
        # в одной строке и битая \p, и правильные \\ \n \" \u — правильные не портятся
        got = _loads_lenient(r'{"a": "\param C:\\dir \"q\" \u0041 x\ny \note"}')
        self.assertEqual(got, {"a": '\\param C:\\dir "q" A x\ny \\note'})

    def test_still_broken_reported(self):
        _text, acts, broken = actions(_reply('{"actions": [{"ticket": "x" "y"}]}'))
        self.assertEqual((acts, broken), ([], True))


if __name__ == "__main__":
    unittest.main()
