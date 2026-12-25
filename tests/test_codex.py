"""
Unit tests for relay/codex.py helpers that read Codex's `--json` event stream.
Run with `python3 -m unittest discover -s tests` from the repo root; the steward
and anyone changing relay/codex.py rely on them.
"""
import json
import tempfile
import unittest
from pathlib import Path

from relay import codex


class FailuresTest(unittest.TestCase):
    def test_collects_distinct_refusal_messages(self):
        # A usage-limit refusal arrives twice: once as an error event and once
        # inside turn.failed. The job summary should carry it once.
        limit = "You've hit your usage limit. Try again at 12:58 PM."
        rows = [
            {"type": "thread.started", "thread_id": "x"},
            {"type": "error", "message": limit},
            {"type": "turn.failed", "error": {"message": limit}},
            {"type": "turn.completed", "usage": {}},
        ]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "events.jsonl"
            path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
            self.assertEqual(codex.failures(path), [limit])

    def test_missing_stream_has_no_failures(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(codex.failures(Path(folder) / "events.jsonl"), [])


if __name__ == "__main__":
    unittest.main()
