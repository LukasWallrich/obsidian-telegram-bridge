"""The inbox keeps every received Telegram update until it has been handled."""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import poller  # noqa: E402

USER = poller.settings.telegram_allowed_user_id


def message(update_id, date=None, **fields):
    msg = {
        "message_id": update_id + 1000,
        "date": int(date if date is not None else time.time() - 3600),
        "chat": {"id": USER},
        "from": {"id": USER},
    }
    msg.update(fields)
    return {"update_id": update_id, "message": msg}


class InboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.state_file = root / "state.json"
        self.state_file.write_text(json.dumps({"last_offset": 100}))
        self.sent = []
        self.telegram = []  # updates Telegram still holds
        patches = [
            patch.object(poller, "STATE_FILE", self.state_file),
            patch.object(poller, "INBOX_DIR", root / "inbox"),
            patch.object(poller, "PENDING_DIR", root / "inbox" / "pending"),
            patch.object(poller, "DONE_DIR", root / "inbox" / "done"),
            patch.object(poller, "FAILED_DIR", root / "inbox" / "failed"),
            patch.object(poller, "get_updates", side_effect=self.fake_get_updates),
            patch.object(poller, "send_message", side_effect=lambda *a, **k: self.sent.append(a) or {}),
            patch.object(poller, "drain_parked_reflections", side_effect=lambda s, *a, **k: s),
            patch.object(poller, "check_and_send_reflections", side_effect=lambda s, *a, **k: s),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def fake_get_updates(self, offset):
        # Telegram drops everything below the offset it is asked for.
        self.telegram = [u for u in self.telegram if u["update_id"] >= offset]
        return list(self.telegram)

    def state(self):
        return json.loads(self.state_file.read_text())

    def ids(self, directory):
        return sorted(int(p.stem) for p in directory.glob("*.json")) if directory.exists() else []

    def expire_retry_wait(self):
        for path in poller.PENDING_DIR.glob("*.json"):
            record = json.loads(path.read_text())
            if "last_failed_at" in record:
                record["last_failed_at"] -= poller.RETRY_SECONDS + 1
                path.write_text(json.dumps(record))

    def test_failed_voice_reflection_reply_is_kept_and_retried(self):
        reply = message(101, voice={"file_id": "f"}, reply_to_message={"message_id": 7})
        self.telegram = [reply]
        pending_reflection = {"chain_id": "weekly"}
        with (
            patch.object(poller, "match_pending_reflection", return_value=pending_reflection),
            patch.object(poller, "transcribe_voice", side_effect=RuntimeError("Transcription failed (cohere/transcribe-2): HTTP 401")),
            patch.object(poller, "process_reflection_response") as process,
        ):
            poller.run_poll()
            process.assert_not_called()

        # Acknowledged to Telegram, but kept locally; user told once.
        self.assertEqual(self.state()["last_offset"], 101)
        self.assertEqual(self.ids(poller.PENDING_DIR), [101])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("saved and will be retried", self.sent[0][1])

        # Inside the retry wait nothing is attempted.
        with patch.object(poller, "transcribe_voice") as transcribe:
            poller.run_poll()
            transcribe.assert_not_called()

        self.expire_retry_wait()
        with (
            patch.object(poller, "match_pending_reflection", return_value=pending_reflection),
            patch.object(poller, "transcribe_voice", return_value="My reflection"),
            patch.object(poller, "process_reflection_response") as process,
        ):
            poller.run_poll()
            self.assertEqual(process.call_args.args[1], "My reflection")
        self.assertEqual(self.ids(poller.PENDING_DIR), [])
        self.assertEqual(self.ids(poller.DONE_DIR), [101])

    def test_failed_session_survives_a_later_command_in_the_same_batch(self):
        # Previously the /find's update_id moved the offset past the failed note.
        self.telegram = [message(101, voice={"file_id": "f"}), message(102, text="/find x")]
        with (
            patch.object(poller, "search_vault", return_value=[]),
            patch.object(poller, "process_session", side_effect=RuntimeError("Transcription failed (cohere/transcribe-2): HTTP 401")),
        ):
            with self.assertRaises(RuntimeError):
                poller.run_poll()
        self.assertEqual(self.state()["last_offset"], 102)
        self.assertEqual(self.ids(poller.PENDING_DIR), [101])
        self.assertEqual(self.ids(poller.DONE_DIR), [102])

        self.expire_retry_wait()
        with patch.object(poller, "process_session") as process:
            poller.run_poll()
            self.assertEqual([u["update_id"] for u in process.call_args.args[0]], [101])
        self.assertEqual(self.ids(poller.DONE_DIR), [101, 102])
        # The /find ran once, not again on the retry.
        self.assertEqual(sum("No results" in s[1] for s in self.sent), 1)

    def test_transcription_failure_in_a_real_session_is_kept_with_backoff(self):
        # The 2026-12-09 incident: a dead OpenAI key made every voice note fail.
        self.telegram = [message(101, voice={"file_id": "f"})]
        with patch.object(poller, "transcribe_voice", side_effect=RuntimeError("Transcription failed (cohere/transcribe-2): HTTP 401")):
            with self.assertRaises(RuntimeError):
                poller.run_poll()
        self.assertEqual(self.ids(poller.PENDING_DIR), [101])
        self.assertGreater(self.state()["backoff_until"], time.time())
        self.assertEqual(self.state()["last_offset"], 101)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("401", self.sent[0][1])

    def test_unready_session_is_held_locally(self):
        self.telegram = [message(101, date=time.time(), text="https://example.test")]
        with patch.object(poller, "process_session") as process:
            poller.run_poll()
            process.assert_not_called()
        self.assertEqual(self.state()["last_offset"], 101)
        self.assertEqual(self.ids(poller.PENDING_DIR), [101])

    def test_clear_does_not_discard_a_previously_failed_session(self):
        self.telegram = [message(101, voice={"file_id": "f"})]
        with patch.object(poller, "process_session", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                poller.run_poll()
        self.expire_retry_wait()
        self.telegram = [message(102, text="/clear")]
        with patch.object(poller, "process_session") as process:
            poller.run_poll()
            process.assert_called_once()
        self.assertEqual(self.ids(poller.DONE_DIR), [101, 102])

    def test_long_failing_update_is_returned_to_the_user(self):
        self.telegram = [message(101, voice={"file_id": "f"})]
        with patch.object(poller, "process_session", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                poller.run_poll()
        path = poller.PENDING_DIR / "101.json"
        record = json.loads(path.read_text())
        record["first_failed_at"] -= poller.GIVE_UP_SECONDS + 1
        path.write_text(json.dumps(record))
        with (
            patch.object(poller, "tg_post") as tg_post,
            patch.object(poller, "process_session") as process,
        ):
            poller.run_poll()
            process.assert_not_called()
            self.assertEqual(tg_post.call_args.args[0], "copyMessage")
        self.assertEqual(self.ids(poller.FAILED_DIR), [101])
        self.assertIn("Gave up", self.sent[-1][1])


if __name__ == "__main__":
    unittest.main()
