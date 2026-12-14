import contextlib
import io
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import generate_feed as feed


def page(number, license_name):
    return {"pageid": number, "imageinfo": [{
        "mime": "image/jpeg", "url": "https://example.org/image.jpg",
        "width": 800, "height": 600, "extmetadata": {
            "LicenseShortName": {"value": license_name},
        },
    }]}


class GenerationTests(unittest.TestCase):
    def test_search_api_error_uses_category_and_keeps_license_filter(self):
        error = {"error": {"code": "cirrussearch-too-busy-error", "info": "Busy"}}
        fallback = {"query": {"pages": [
            page(1, "Copyrighted"), page(2, "CC BY-SA 4.0"), page(2, "CC BY-SA 4.0")
        ]}}
        diagnostics = []
        with patch.object(feed, "get_json", side_effect=[error, fallback]) as api:
            with contextlib.redirect_stdout(io.StringIO()):
                items = list(feed.candidates("Big Cats", "lion", 1, {}, diagnostics))
        self.assertEqual([(source["id"], tag) for source, tag in items], [("2", "Nature")])
        self.assertIn("cirrussearch-too-busy-error", diagnostics[0])
        self.assertIn("3 returned, 2 eligible", diagnostics[1])
        self.assertEqual(api.call_args_list[1].kwargs["generator"], "categorymembers")

    def test_failure_does_not_change_existing_feed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "feed"
            day = root / date.today().isoformat()
            day.mkdir(parents=True)
            (day / "previous").write_text("still here")
            (root / "current.json").write_text("last good manifest")
            with patch.object(feed, "OUT", root), patch.object(feed, "candidates", return_value=iter([])):
                with self.assertRaisesRegex(RuntimeError, "Could not build slot 1"):
                    feed.main()
            self.assertEqual((root / "current.json").read_text(), "last good manifest")
            self.assertEqual((day / "previous").read_text(), "still here")

    def test_publish_five_unique_images(self):
        def all_candidates(*args):
            return (({"id": str(i)}, "Nature") for i in range(5))

        def convert(source, target, *args):
            target.mkdir(parents=True)
            (target / "blank.png").write_text(source["id"])
            return {"id": source["id"], "path": target.name}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "feed"
            with patch.object(feed, "OUT", root), patch.object(feed, "candidates", all_candidates), patch.object(feed, "convert", convert):
                feed.main()
            manifest = json.loads((root / "current.json").read_text())
            self.assertEqual({x["id"] for x in manifest["pictures"]}, {"0", "1", "2", "3", "4"})
            day = root / manifest["date"]
            self.assertEqual(json.loads((day / "manifest.json").read_text()), manifest)
            for item in manifest["pictures"]:
                self.assertTrue((day / item["path"] / "blank.png").is_file())


if __name__ == "__main__":
    unittest.main()
