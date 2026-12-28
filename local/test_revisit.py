import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from revisit import format_revisit_telegram_message, parse_note_sections  # noqa: E402

NOTE = """---
source: https://example.org
tags: [resource, methods]
---

# A Title

> [!note] Why I saved this
> To prepare a seminar.

## Key Takeaways
{gap}- The trial found **no effect** on *finished* papers.
- A second point.

## Summary

Text.
"""


class TakeawayTests(unittest.TestCase):
    def test_found_with_and_without_a_blank_line_after_the_heading(self):
        for gap in ("\n", ""):
            with tempfile.TemporaryDirectory() as tmp:
                note = Path(tmp) / "note.md"
                note.write_text(NOTE.replace("{gap}", gap))
                takeaways = parse_note_sections(note)["takeaways"]
            self.assertEqual(
                takeaways,
                "- The trial found **no effect** on *finished* papers.\n- A second point.",
            )

    def test_telegram_message_has_no_markdown_asterisks(self):
        message = format_revisit_telegram_message({
            "note_title": "A Title", "why_saved": "", "related_notes": [], "provocations": [],
            "takeaways": "- The trial found **no effect** on *finished* papers.\n* A second point.",
        })
        self.assertIn("- The trial found no effect on finished papers.\n* A second point.", message)


if __name__ == "__main__":
    unittest.main()
