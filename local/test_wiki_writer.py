import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import wiki_ingest  # noqa: E402
from wiki_ingest import model_used, newest, prepend_log, snapshot, stamp_writer  # noqa: E402

PAGE = """---
type: concept
title: A page
generated:
  by: claude-code/{by}
  at: 2026-10-01
checked: none
---

# A page

{body}
"""


class WriterModelTests(unittest.TestCase):
    def test_model_used_is_the_one_that_wrote_most(self):
        out = {"modelUsage": {
            "claude-haiku-5-5": {"outputTokens": 40},
            "claude-opus-5-6[1m]": {"outputTokens": 9000, "canonicalModel": "claude-opus-5-6"},
        }}
        self.assertEqual(model_used(out), "claude-opus-5-6")
        self.assertEqual(model_used({}), "opus")

    def test_checker_is_the_newest_listed_version(self):
        models = [{"slug": slug, "visibility": seen} for slug, seen in (
            ("gpt-7-astra", "list"), ("gpt-6.9-sol", "list"), ("gpt-6.10-sol", "list"),
            ("gpt-6-sol", "list"), ("gpt-7-sol", "hide"), ("gpt-8-sol-mini", "list"))]
        self.assertEqual(newest("sol", {"models": models}), "gpt-6.10-sol")
        with self.assertRaises(ValueError):
            newest("sol", {"models": []})

    def test_only_pages_written_in_this_run_are_stamped(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault, pages = Path(tmp), Path(tmp) / "wiki" / "concepts"
            pages.mkdir(parents=True)
            old = PAGE.format(by="claude-opus-5-5", body="Text.")
            for name in ("edited", "linked", "untouched"):
                (pages / f"{name}.md").write_text(old)
            before = snapshot(vault)
            (pages / "edited.md").write_text(old.replace("Text.", "New text, by: a colleague."))
            (pages / "linked.md").write_text(old + "\n## Cited by\n\n- [[edited]]\n")
            (pages / "new.md").write_text(PAGE.format(by="opus", body="First draft."))
            stamp_writer(vault, before, "claude-opus-6")
            after = snapshot(vault)

        for name, writer in (("edited", "claude-opus-6"), ("new", "claude-opus-6"),
                             ("linked", "claude-opus-5-5"), ("untouched", "claude-opus-5-5")):
            self.assertIn(f"\n  by: claude-code/{writer}\n  at: 2026-10-01\n",
                          after[f"wiki/concepts/{name}.md"], name)
        self.assertIn("New text, by: a colleague.", after["wiki/concepts/edited.md"])

    def test_log_entries_go_below_the_archive_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "wiki" / "log.md"
            log.parent.mkdir()
            log.write_text("# Wiki log\n\n- [[log-2026-09]]\n")
            for entry in ("## [2026-10-01] ingest | a", "## [2026-10-02] ingest | b"):
                prepend_log(Path(tmp), entry + "\n\nText.\n")
            self.assertEqual(log.read_text(), "# Wiki log\n\n- [[log-2026-09]]\n\n"
                             "## [2026-10-02] ingest | b\n\nText.\n\n## [2026-10-01] ingest | a\n\nText.\n")

    def test_a_shortened_description_may_have_an_apostrophe(self):
        page = "wiki/sources/a-2026.md"
        replies = [SimpleNamespace(returncode=0, stdout=json.dumps({"result": json.dumps({page: text})}))
                   for text in ("A [[link]].", "A talk: the author's view.")]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "wiki" / "sources").mkdir(parents=True)
            (Path(tmp) / page).write_text(PAGE.format(by="opus", body="Text."))
            (Path(tmp) / "wiki" / "index.md").write_text("- [[a-2026]]: old words\n")
            with patch.object(wiki_ingest, "claude_run", side_effect=replies):
                wiki_ingest.tidy_descriptions(Path(tmp), [f"{page}: description longer than 40 words"])
            written = wiki_ingest.split_page((Path(tmp) / page).read_text())[0]
            self.assertEqual(written["description"], "A talk: the author's view.")
            self.assertEqual((Path(tmp) / "wiki/index.md").read_text(), "- [[a-2026]]: A talk: the author's view.\n")


if __name__ == "__main__":
    unittest.main()
