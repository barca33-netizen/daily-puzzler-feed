import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
import requests

import generate_feed as feed
from test_generate_feed import page

def response(status, data=None, retry=None):
    r = Mock()
    r.status_code = status
    r.headers = {} if retry is None else {"Retry-After": retry}
    r.json.return_value = data
    if status >= 400:
        r.raise_for_status.side_effect = requests.HTTPError(str(status))
    return r

class RateLimitTests(unittest.TestCase):
    def call(self, replies):
        return patch.object(feed.SESSION, "get", side_effect=replies)

    def test_429_respects_retry_after_and_recovers(self):
        fail = response(429, retry="45")
        ok = response(200, {"query": {"pages": [page(1, "CC BY-SA 4.0")]}})
        with self.call([fail, ok]) as get, patch.object(feed, "pace"), patch.object(feed.time, "sleep") as sleep:
            pages, _ = feed.commons_pages(generator="categorymembers")
        self.assertEqual(pages[0]["pageid"], 1)
        sleep.assert_called_once_with(45)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args.kwargs["params"]["maxlag"], 5)
        fail.close.assert_called_once()

    def test_maxlag_then_success(self):
        lag = response(200, {"error": {"code": "maxlag"}}, retry="7")
        ok = response(200, {"query": {"pages": []}})
        with self.call([lag, ok]), patch.object(feed, "pace"), patch.object(feed.time, "sleep") as sleep:
            self.assertEqual(feed.commons_pages(), ([], {}))
        sleep.assert_called_once_with(15)

    def test_exhaustion_stops_instead_of_hammering_other_categories(self):
        replies = [response(429) for _ in range(4)]
        with self.call(replies) as get, patch.object(feed, "pace"), patch.object(feed.time, "sleep") as sleep:
            with self.assertRaises(feed.CommonsThrottled):
                list(feed.candidates("Ocean Life", "underwater animal", 1, {}, []))
        self.assertEqual(get.call_count, 4)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [15,30,60])

    def test_long_retry_after_stops_without_retrying_early(self):
        with self.call([response(429, retry="3600")]) as get, patch.object(feed, "pace"), patch.object(feed.time, "sleep") as sleep:
            with self.assertRaises(feed.CommonsThrottled):
                feed.get_json(feed.API)
        get.assert_called_once()
        sleep.assert_not_called()

    def test_failed_empty_category_not_cached(self):
        busy = {"error": {"code": "cirrussearch-too-busy-error"}}
        good = {"query": {"pages": [page(2, "CC BY-SA 4.0")]}}
        cache = {}
        with patch.object(feed, "get_json", side_effect=[busy, requests.Timeout(), busy, good]):
            self.assertEqual(list(feed.candidates("Big Cats", "lion", 1, cache, [])), [])
            self.assertNotIn(feed.GENERAL_CATEGORY, cache)
            self.assertEqual([x[0]["id"] for x in feed.candidates("Big Cats", "lion", 1, cache, [])], ["2"])

    def test_rate_limited_image_keeps_old_feed(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "feed"
            target.mkdir()
            (target / "current.json").write_text("old")
            with patch.object(feed, "OUT", target), patch.object(feed, "candidates", return_value=iter([({"id": "one"}, "Nature")])), patch.object(feed, "convert", side_effect=feed.CommonsThrottled()) as convert:
                with self.assertRaises(feed.CommonsThrottled):
                    feed.main()
            self.assertEqual((target / "current.json").read_text(), "old")
            convert.assert_called_once()

    def test_five_slots_after_429_with_source_metadata(self):
        def fake_convert(source, output, *args):
            output.mkdir(parents=True)
            (output / "blank.png").write_text(source["id"])
            return {"id": source["id"], "path": output.name, "source": source}
        replies = []
        for i in range(5):
            if i == 4:
                replies.append(response(429, retry="30"))
            replies.append(response(200, {"query": {"pages": [page(i, "CC BY-SA 4.0"), page(100 + i, "Copyrighted")]}}))
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "feed"
            with self.call(replies) as get, patch.object(feed, "pace"), patch.object(feed.time, "sleep"), patch.object(feed, "OUT", target), patch.object(feed, "convert", side_effect=fake_convert):
                feed.main()
            manifest = json.loads((target / "current.json").read_text())
            self.assertEqual(len(manifest["pictures"]), 5)
            self.assertEqual({x["id"] for x in manifest["pictures"]}, set(map(str, range(5))))
            self.assertTrue(all(p["source"]["license"] == "CC BY-SA 4.0" for p in manifest["pictures"]))
            self.assertEqual(get.call_count, 6)

if __name__ == "__main__":
    unittest.main()
