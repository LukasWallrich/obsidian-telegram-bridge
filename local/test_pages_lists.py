import sys
import unittest
from pathlib import Path

import markdown

sys.path.insert(0, str(Path(__file__).parent))
from pages import normalise_lists  # noqa: E402


def render(md):
    return markdown.markdown(normalise_lists(md), extensions=["extra"])


class ListTests(unittest.TestCase):
    def test_list_directly_after_paragraph(self):
        html = render("Evidence for this:\n- one\n- two\n\nAfter.")
        self.assertIn("<ul>", html)
        self.assertEqual(html.count("<li>"), 2)
        self.assertIn("<p>Evidence for this:</p>", html)

    def test_numbered_list_after_paragraph(self):
        html = render("Steps:\n1. a\n2. b")
        self.assertIn("<ol>", html)

    def test_two_space_and_tab_nesting(self):
        for nested in ("  - child", "\t- child"):
            html = render(f"- parent\n{nested}\n- sibling")
            self.assertEqual(html.count("<ul>"), 2, nested)

    def test_four_space_nesting_unchanged(self):
        html = render("- parent\n    - child\n        - grandchild")
        self.assertEqual(html.count("<ul>"), 3)

    def test_code_fences_untouched(self):
        md = "Code:\n```\nx\n- not a list\n  - still not\n```"
        self.assertIn("\n- not a list\n  - still not\n", normalise_lists(md))

    def test_year_at_line_start_is_not_a_list(self):
        md = "The study ran in\n2026. It found more."
        self.assertEqual(normalise_lists(md), md)

    def test_rules_and_bold_paragraphs_untouched(self):
        md = "Text\n\n---\n\n**Bold** start\nmore text"
        self.assertEqual(normalise_lists(md), md)


class SlugMapTests(unittest.TestCase):
    def test_undated_link_keeps_earliest_note(self):
        import json, tempfile
        from pages import SlugMap
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "_mapping.json").write_text(json.dumps({
                "2026-05-31 Coding Agents": "old", "2026-12-09 Coding Agents": "new"}))
            m = SlugMap(Path(tmp))
            self.assertEqual(m.resolve("Coding Agents"), "old")
            self.assertEqual(m.resolve("2026-12-09 Coding Agents"), "new")


if __name__ == "__main__":
    unittest.main()
