import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx


sys.path.insert(0, str(Path(__file__).parent))
import tts  # noqa: E402
from tts import MAX_CHUNK_CHARACTERS, _chunks, spoken_text  # noqa: E402

NOTE = """---
tags: [resource]
---

# A Title

> [!note] Why I saved this
> A reason.

## Key Takeaways

- **First** point from [[Other Note]].

## Summary

### Subheading

A paragraph.

## Implications

An idea.

## Related Notes

- [[Other Note]]
"""


class SpokenTextTests(unittest.TestCase):
    def test_keeps_title_and_marks_the_two_sections(self):
        self.assertEqual(
            spoken_text(NOTE),
            "# A Title\n\n## Key Takeaways\n\n- First point from Other Note.\n\n"
            "## Summary\n\n### Subheading\n\nA paragraph.\n\n## Implications\n\nAn idea.",
        )

    def test_note_without_content_gives_nothing(self):
        self.assertEqual(spoken_text("# A Title\n\n## Summary\n\n## Related Notes\n\n- x"), "")


class ChunkTests(unittest.TestCase):
    def test_short_text_keeps_its_paragraph_breaks(self):
        self.assertEqual(_chunks("One.\n\nTwo."), ["One.\n\nTwo."])

    def test_long_text_is_cut_between_paragraphs(self):
        paragraphs = [f"{letter * 700}." for letter in "abcde"]
        chunks = _chunks("\n\n".join(paragraphs))
        self.assertEqual("\n\n".join(chunks), "\n\n".join(paragraphs))
        self.assertEqual([c.count("\n\n") + 1 for c in chunks], [2, 2, 1])

    def test_oversized_paragraph_is_cut_at_sentence_ends(self):
        sentence = "This sentence is repeated to make a long paragraph."
        chunks = _chunks(" ".join([sentence] * 100))
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= MAX_CHUNK_CHARACTERS and c.endswith(".") for c in chunks))
        self.assertEqual(" ".join(chunks), " ".join([sentence] * 100))

    def test_no_chunk_exceeds_the_limit_without_sentence_ends(self):
        for text in ("word " * 600, "a" * 2500):
            self.assertTrue(all(len(c) <= MAX_CHUNK_CHARACTERS for c in _chunks(text)))

    def test_sentence_may_end_in_a_quotation_mark(self):
        chunks = _chunks('He said "hello." ' * 150)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(c.endswith('"') for c in chunks))


class FallbackTests(unittest.TestCase):
    def test_unreachable_voice_moves_to_the_next(self):
        tried = []

        def post(self, url, *, json, **kwargs):
            tried.append(json["model"])
            if len(tried) == 1:
                raise httpx.ReadTimeout("timed out")
            return httpx.Response(200, content=b"audio")

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(tts.settings, "openrouter_api_key", "test"),
            patch.object(httpx.Client, "post", post),
            patch.object(tts, "audio_duration", return_value=5.0),
            patch.object(tts, "_concatenate", return_value=True),
        ):
            used = tts.synthesize("Some text to speak.", Path(tmp) / "note.mp3")
        self.assertEqual(used, tts.VOICES[1][0])
        self.assertEqual(tried, [tts.VOICES[0][0], tts.VOICES[1][0]])


if __name__ == "__main__":
    unittest.main()
