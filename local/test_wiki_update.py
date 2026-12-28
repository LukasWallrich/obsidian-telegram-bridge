import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import wiki_fetch  # noqa: E402
import wiki_update  # noqa: E402

TEXT = "word " * 400


class WikiUpdateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.vault, state = Path(tmp.name) / "vault", Path(tmp.name) / "state"
        for folder in ("wiki/sources", "Attachments/wiki-sources", "Resources/Saved"):
            (self.vault / folder).mkdir(parents=True)
        state.mkdir()
        self.queue = state / "queue.txt"
        for module in (wiki_update, wiki_fetch):
            patcher = patch.object(module, "state_dir", return_value=state)
            patcher.start()
            self.addCleanup(patcher.stop)

    def update(self, new, broken):
        """Run an update in which fetching adds `new` and ingesting `broken` fails."""
        tried = []

        def step(script, *args):
            if script == "wiki_fetch.py":
                with self.queue.open("a") as f:
                    f.writelines(f"{line}\n" for line in new)
                return True, "staged"
            tried.append(args[0])
            if args[0] in broken:
                return False, "Traceback\nlimit reached\n"
            (self.vault / f"wiki/sources/{args[0]}.md").write_text("page")
            return True, "lint: clean"

        with patch.object(wiki_update, "step", step):
            message, ok = wiki_update.update(self.vault)
        self.assertEqual(ok, "failed" not in message)
        return tried, message

    def test_a_failure_waits_behind_new_sources(self):
        tried, message = self.update(["a-2026|Note A", "b-2026|Note B"], {"a-2026"})
        self.assertEqual(tried, ["a-2026", "b-2026"])
        self.assertIn("- Note B", message)
        self.assertIn("- Note A: limit reached", message)
        self.assertEqual(self.queue.read_text(), "a-2026|Note A\n")
        tried, message = self.update(["c-2026|Note C"], set())
        self.assertEqual(tried, ["c-2026", "a-2026"])
        self.assertEqual(self.queue.read_text(), "")
        self.assertNotIn("waiting", message)
        self.assertEqual(self.update([], set()), ([], ""))

    def test_two_failures_in_a_row_end_the_run(self):
        lines = [f"{x}-2026|Note {x}" for x in "abcd"]
        tried, message = self.update(lines, {"b-2026", "c-2026", "d-2026"})
        self.assertEqual(tried, ["a-2026", "b-2026", "c-2026"])
        self.assertIn("3 source(s) are waiting", message)
        self.assertEqual(self.queue.read_text().splitlines(), [lines[3], lines[1], lines[2]])

    def test_fetch_keeps_the_queue_and_remembers_what_it_turned_down(self):
        for name in ("Good", "Receipt"):
            (self.vault / f"Attachments/{name}.md").write_text(f"{name} {TEXT}")
            (self.vault / f"Resources/Saved/{name}.md").write_text(
                f"---\nsource: attachment\n---\n![[Attachments/{name}.md]]\n")
        verdict = lambda title, url, text: {"include": title == "Good", "reason": "a receipt", "slug": "good-2026"}
        argv = ["wiki_fetch.py", "--batch", str(self.queue), "--vault", str(self.vault)]
        with patch.object(sys, "argv", argv), patch.object(wiki_fetch, "classify", side_effect=verdict) as classify:
            wiki_fetch.main()
            self.assertEqual(classify.call_count, 2)
            wiki_fetch.main()
            self.assertEqual(classify.call_count, 2)
        self.assertEqual(self.queue.read_text(), "good-2026|Good\n")
        self.assertEqual(list(json.loads((self.queue.parent / "rejected.json").read_text()).values()), ["a receipt"])

    def test_short_and_abstract_pages_are_fetched_in_full(self):
        paper, page = "https://arxiv.org/abs/2612.00001v1", "https://example.org/post"
        with patch.object(wiki_fetch, "fetch_url", return_value=("full " * 900, False)) as fetch:
            self.assertEqual(wiki_fetch.fuller_text(TEXT, paper), "full " * 900)
            fetch.assert_called_with("https://arxiv.org/pdf/2612.00001v1")
            self.assertEqual(wiki_fetch.fuller_text("Blocked", page), "full " * 900)
            self.assertEqual(wiki_fetch.fuller_text(TEXT, page), TEXT)
        with patch.object(wiki_fetch, "fetch_url", return_value=(None, True)):
            self.assertEqual(wiki_fetch.fuller_text("Blocked", page), "Blocked")


if __name__ == "__main__":
    unittest.main()
