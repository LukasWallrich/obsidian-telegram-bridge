import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).parent))
import poller  # noqa: E402


class PollerGuardTests(unittest.TestCase):
    def test_context_only_session_is_not_saveable(self):
        session = [{"update_id": 1, "message": {"voice": {"file_id": "test"}}}]
        with (
            patch.object(poller, "transcribe_voice", return_value="Reflect on the missing resource."),
            patch.object(poller, "search_vault", return_value=[]),
            patch.object(poller, "collect_vault_tags", return_value=[]),
        ):
            prompt, _, _, _, has_source = poller.build_prompt(
                session, "Resources/Saved", "/tmp/test-vault"
            )

        self.assertFalse(has_source)
        self.assertIn("context-only note", prompt)

    def test_failed_url_with_context_is_not_saveable(self):
        session = [
            {
                "update_id": 2,
                "message": {"text": "https://example.test/article Read this in context."},
            }
        ]
        with (
            patch.object(poller, "fetch_url", return_value=(None, True)),
            patch.object(poller, "search_vault", return_value=[]),
            patch.object(poller, "collect_vault_tags", return_value=[]),
        ):
            _, _, _, _, has_source = poller.build_prompt(
                session, "Resources/Saved", "/tmp/test-vault"
            )

        self.assertFalse(has_source)

    def test_placeholder_note_is_rejected_but_normal_note_is_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            placeholder = root / "placeholder.md"
            placeholder.write_text(
                "# Untitled Resource No Content Retrieved\n\n"
                "No content was available for this resource.\n"
            )
            normal = root / "normal.md"
            normal.write_text("# A Real Resource\n\nA substantive summary.\n")

            self.assertIsNotNone(poller.placeholder_note_reason(placeholder))
            self.assertIsNone(poller.placeholder_note_reason(normal))


if __name__ == "__main__":
    unittest.main()
