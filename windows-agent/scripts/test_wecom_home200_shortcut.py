"""Synthetic 5.0.13 toolbar pair with a separate selector for the plus."""
from dataclasses import replace
import unittest

import wecom_invite_preview as w
from test_wecom_invite_preview import PHONE, frame


PLUS = w.PACKAGE + ":id/o7c"
SEARCH = w.PACKAGE + ":id/o7n"


def synthetic_paired_toolbar():
    return frame("消息", "工作台", "通讯录",
                 w.Node("android.widget.TextView", name=SEARCH, position=(.80, .07), size=(.13, .06)),
                 w.Node("android.widget.TextView", name=PLUS, position=(.93, .07), size=(.13, .06)))


class Home200ShortcutTests(unittest.TestCase):
    def test_matching_pair_selects_only_the_plus(self):
        selected = w.resolve_action("open_menu", synthetic_paired_toolbar(), PHONE)
        self.assertEqual(selected.name, PLUS)

    def test_missing_or_modified_pair_stops_before_any_click(self):
        page = synthetic_paired_toolbar()
        plus = next(n for n in page.nodes if n.name == PLUS)
        search = next(n for n in page.nodes if n.name == SEARCH)
        variants = (
            tuple(n for n in page.nodes if n != plus),
            tuple(n for n in page.nodes if n != search),
            tuple(replace(n, enabled=False) if n == search else n for n in page.nodes),
            tuple(replace(n, position=(.8, .11)) if n == search else n for n in page.nodes),
            tuple(replace(n, desc="搜索，按钮") if n == plus else n for n in page.nodes),
            page.nodes + (replace(plus, position=(.94, .07)),),
            page.nodes + (replace(search, position=(.81, .07)),),
        )
        for nodes in variants:
            with self.subTest(nodes=nodes):
                with self.assertRaises(w.SelectionRejected):
                    w.resolve_action("open_menu", w.Screen(w.PACKAGE, nodes), PHONE)

    def test_unverified_nonhome_does_not_use_the_pair(self):
        page = synthetic_paired_toolbar()
        without_tab = replace(page, nodes=tuple(n for n in page.nodes if n.text != "通讯录"))
        with self.assertRaisesRegex(w.StopPreview, "action_not_allowed"):
            w.resolve_action("open_menu", without_tab, PHONE)
