import json
import tempfile
import unittest
from pathlib import Path

from app.transcript import from_csv, parse, save, source


class TestTranscript(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.url = "https://www.douyin.com/video/12345678901"
        self.meta = source(self.url)

    def test_identity(self):
        yt = source("https://youtu.be/12345678901?t=30")
        self.assertEqual(source(yt["canonical_url"])["platform_item_id"], yt["platform_item_id"])
        paths = [save(x, "a", ".txt", "author", self.root) for x in [yt, self.meta]]
        self.assertNotEqual(paths[0].parent, paths[1].parent)

    def test_csv(self):
        p = self.root / "links.csv"
        p.write_text("aweme_id,分享链接\n12345678901,"+self.url+"\n2,"+self.url, encoding="utf-8-sig")
        self.assertEqual(from_csv(p, 1), self.meta)
        for row in [2, 3]:
            with self.assertRaises(ValueError):
                from_csv(p, row)

    def test_bad_link(self):
        for url in ["", "https://youtu.be/", "https://www.douyin.com.example/video/1"]:
            with self.assertRaises(ValueError):
                source(url)

    def test_srt(self):
        x = parse("1\r\n00:00:01,500 --> 00:00:02,000\r\nA\r\nB", ".srt")[0]
        self.assertEqual((x["start"], x["text"]), (1.5, "A\nB"))

    def test_vtt(self):
        self.assertEqual(parse("WEBVTT\n\nid\n00:01.000 --> 00:02.200 align:start\nA", ".vtt")[0]["end"], 2.2)

    def test_txt(self):
        self.assertEqual(parse("[  1.0- 2.0] A", ".txt")[0]["start"], 1)
        self.assertIsNone(parse("A\nB", ".txt")[1]["start"])

    def test_bad_input(self):
        for raw in ["", "[  3-2] A", "[0-1] A\nB"]:
            with self.assertRaises(ValueError):
                parse(raw, ".txt")

    def test_retry(self):
        def write(raw):
            return save(self.meta, raw, ".txt", "auto", self.root)
        missing = write(None)
        self.assertEqual(json.loads(missing.read_text())["status"], "missing_transcript")
        ready = write("a")
        self.assertEqual(ready, write("a"))
        self.assertNotEqual(ready, write("b"))
        self.assertTrue(ready.exists())
