"""수집 실패 재시도와 종료 코드 회귀 테스트 (네트워크, 실제 대기 없이 실행)."""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import fetch


class TestCollectionRetry(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "config.json").write_text(
            json.dumps({"keywords": ["a", "b"], "hours": 24}), encoding="utf-8"
        )
        self.addCleanup(patch.stopall)
        patch.object(fetch, "ROOT", self.root).start()
        self.sleep = patch.object(fetch.time, "sleep").start()
        self.request = patch.object(fetch, "fetch_keyword").start()

    def article(self):
        return {"title": "A", "source": "source", "link": "https://example.com/a",
                "published": datetime.now(timezone.utc).isoformat()}

    def raw(self):
        return list((self.root / "data" / "raw").glob("*.json"))

    def test_success_no_retry(self):
        self.request.side_effect = [[self.article()], []]
        self.assertEqual(fetch.main(), 0)
        self.sleep.assert_not_called()
        self.assertEqual(self.request.call_count, 2)
        self.assertEqual(len(json.loads(self.raw()[0].read_text())["articles"]), 1)

    def test_total_failure_recovers(self):
        self.request.side_effect = [OSError("503"), OSError("429"), [self.article()], []]
        self.assertEqual(fetch.main(), 0)
        self.sleep.assert_called_once_with(600)
        self.assertEqual(self.request.call_count, 4)
        self.assertEqual(len(self.raw()), 1)

    def test_total_failure_stops_no_file(self):
        self.request.side_effect = OSError("503")
        self.assertEqual(fetch.main(), 1)
        self.sleep.assert_called_once_with(600)
        self.assertEqual(self.request.call_count, 4)
        self.assertEqual(self.raw(), [])

    def test_empty_success_responses_retry_then_stop(self):
        self.request.return_value = []
        self.assertEqual(fetch.main(), 1)
        self.sleep.assert_called_once_with(600)
        self.assertEqual(self.request.call_count, 4)
        self.assertEqual(self.raw(), [])

    def test_partial_data_preserves_existing_behavior(self):
        self.request.side_effect = [OSError("503"), [self.article()]]
        self.assertEqual(fetch.main(), 0)
        self.sleep.assert_not_called()
        self.assertEqual(len(self.raw()), 1)

    def test_previous_raw_not_overwritten_on_failure(self):
        date = datetime.now(timezone.utc).astimezone(
            timezone(fetch.timedelta(hours=9))).date().isoformat()
        raw = self.root / "data" / "raw" / f"{date}.json"
        raw.parent.mkdir(parents=True)
        raw.write_text("previous", encoding="utf-8")
        self.request.side_effect = OSError("503")
        self.assertEqual(fetch.main(), 1)
        self.assertEqual(raw.read_text(encoding="utf-8"), "previous")


if __name__ == "__main__":
    unittest.main()
