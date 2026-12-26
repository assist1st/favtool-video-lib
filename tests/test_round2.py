"""Round 2 unit tests: pure Python stdlib, no network, no ffmpeg/model required.

Mock transcribers / media probes are injected so CI can run without third-party
packages while asserting real behaviour (including call counts, not file names).
"""
import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import local_flow
from app.ingest import Store, decode_audio_pcm, estimate_cloud_cost
from app.provenance import FlowError, sha256_file
from app.transcript import save, source
from app.transcript import main as legacy_main

ID_A = "7100000000000000001"
ID_B = "7100000000000000002"
ID_C = "7100000000000000003"

CSV_COLS = ["序号", "aweme_id", "分享链接", "简介", "作者", "时长(秒)"]


class FakeTranscriber:
    def __init__(self, empty=False):
        self.calls = 0
        self.empty = empty
        self.last_video = None

    def __call__(self, video, model, ffmpeg, params):
        self.calls += 1
        self.last_video = Path(video)
        if self.empty:
            return []
        tag = Path(video).stem  # text derived from media filename ID, proving binding
        return [{"start": 0.5, "end": 3.0, "text": f"{tag} 第一句口播，关键数字 42"},
                {"start": 3.1, "end": 6.5, "text": f"{tag} 第二句补充，限定条件是样本"}]


def fake_probe(path, ffmpeg):
    b = Path(path).read_bytes()
    # duration derived deterministically from byte length unless overridden by tests
    return {"media_seconds": round(len(b) / 1000.0, 3), "audio_streams": 1, "video_streams": 1}


class Round2Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.media_dir = self.root / "media"
        self.sub_dir = self.root / "subs"
        self.model_dir = self.root / "model-small"
        for d in (self.media_dir, self.sub_dir, self.model_dir):
            d.mkdir(parents=True, exist_ok=True)
        (self.model_dir / "config.json").write_text('{"model_type":"whisper"}', encoding="utf-8")
        (self.model_dir / "model.bin").write_bytes(b"dummy-model-bytes")

        # Distinct synthetic byte sizes -> distinct durations under fake_probe.
        self.contents = {ID_A: b"A" * 12000, ID_B: b"B" * 30000, ID_C: b"C" * 5000}
        for k, v in self.contents.items():
            (self.media_dir / f"{k}.mp4").write_bytes(v)

        self.csv_path = self.root / "links.csv"
        self.write_csv([(ID_A, 12.0), (ID_B, 30.0), (ID_C, 5.0)])
        report = [
            # deliberately NOT in CSV order: proves order-independence
            self.rep_entry(ID_C), self.rep_entry(ID_A), self.rep_entry(ID_B),
        ]
        self.report_path = self.root / "report.json"
        self.report_path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        self.out_dir = self.root / "store"

    def rep_entry(self, pid):
        return {"aweme_id": pid, "status": 200, "ctype": "video/mp4",
                "bytes": len(self.contents[pid]), "url_head": "SENSITIVE_PATH_HEAD_MUST_NOT_LEAK"}

    def write_csv(self, items):
        with self.csv_path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(CSV_COLS)
            for i, (pid, dur) in enumerate(items, 1):
                w.writerow([i, pid, f"https://www.douyin.com/video/{pid}", f"标题{pid}", "测试作者", dur])

    def cfg(self, **kw):
        cfg = {
            "csv_path": self.csv_path, "row": 1, "item_id": None,
            "media_dirs": [self.media_dir], "report_path": self.report_path,
            "subtitle_dirs": [self.sub_dir], "model_dir": self.model_dir,
            "ffmpeg": "ffmpeg", "out_dir": self.out_dir,
            "usage_basis": "unverified", "usage_note": "",
            "declared_by": "unit_test", "duration_tolerance_sec": 1.5,
            "visual_dependent": "否", "visual_note": "",
            "asr_params": {"beam_size": 5, "cpu_threads": 8},
        }
        cfg.update(kw)
        return cfg

    def make_text_manifest(self, *items):
        """Build a trusted text-hash manifest JSON (explicit path, NOT CSV sidecar name)."""
        from app.provenance import sha256_text
        tmap = {}
        for it in items:
            pid, p = (it if isinstance(it, tuple) else (Path(it).stem, Path(it)))
            raw = Path(p).read_bytes().decode("utf-8-sig")
            tmap[str(pid)] = sha256_text(raw)
        mp = self.root / "trusted_text_manifest_for_test.json"
        mp.write_text(json.dumps({"text_sha256": tmap}, ensure_ascii=False, indent=2), encoding="utf-8")
        return mp


class TestSourceAndFlow(Round2Base):
    def run_asr(self, cfg, fn):
        # patch probe_media to deterministic fake so no real ffmpeg needed
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            return local_flow.run_one(cfg, {"transcribe_fn": fn})

    def test_trusted_subtitle_preferred(self):
        srt = self.sub_dir / f"{ID_A}.srt"
        srt.write_text("1\n00:00:01,000 --> 00:00:02,500\n作者自己的口播稿\n", encoding="utf-8")
        fn = FakeTranscriber()
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r = local_flow.run_one(self.cfg(manifest_path=self.make_text_manifest(srt)), {"transcribe_fn": fn, "kind": "author"})
        self.assertTrue(r["ok"])
        self.assertTrue(r["source_verified"])
        self.assertEqual(r["method"], "subtitle_srt")
        self.assertEqual(r["kind"], "author")
        self.assertEqual(r["asr_calls_this_run"], 0)
        self.assertEqual(fn.calls, 0, "有可信字幕时绝不能调用转写器")
        tr = json.loads(Path(r["transcript_json"]).read_text(encoding="utf-8"))
        self.assertEqual(tr["segments"][0]["text"], "作者自己的口播稿")
        self.assertEqual(tr["segments"][0]["start"], 1.0)
        self.assertTrue((Path(r["version_dir"]) / "source.srt").is_file(), "保留原始字幕可校验副本")

    def test_untimed_txt_no_fake_timestamp(self):
        txt = self.sub_dir / f"{ID_B}.txt"
        txt.write_text("第一段没有时间点。\n第二段仍按段落号。\n", encoding="utf-8")
        fn = FakeTranscriber()
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r = local_flow.run_one(self.cfg(row=2, manifest_path=self.make_text_manifest(txt)), {"transcribe_fn": fn})
        self.assertTrue(r["ok"])
        self.assertTrue(r["source_verified"])
        self.assertEqual(r["method"], "subtitle_txt")
        tr = json.loads(Path(r["transcript_json"]).read_text(encoding="utf-8"))
        self.assertIsNone(tr["segments"][0]["start"])
        html_txt = Path(r["reader_html"]).read_text(encoding="utf-8")
        self.assertIn("段落 1", html_txt)
        self.assertNotIn('class="ts"', html_txt)
        # note with paragraph citations renders anchor links without data-start
        note = {
            "transcript_version_id": r["version_id"], "author": "测试撰写者",
            "method": "executor_manual", "auto_generated": False, "human_involved": True,
            "viewpoints": [{"text": "分段清楚", "citations": [{"segment_id": 1, "quote": "第一段没有时间点"}]}],
            "evidence": [{"claim": "段落号定位", "segment_id": 2}], "limitations": ["无时间戳"],
            "review_points": [{"segment_id": 2, "reason": "查看第二段"}],
        }
        Store(self.out_dir).attach_note("douyin", ID_B, r["version_id"], note)
        html2 = Path(r["reader_html"]).read_text(encoding="utf-8")
        self.assertIn('href="#seg-1"', html2)
        self.assertNotIn('data-start="None"', html2)

    def test_reordered_csv_matches_by_id_not_row(self):
        fn = FakeTranscriber()
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r1 = local_flow.run_one(self.cfg(row=1), {"transcribe_fn": fn})
        self.assertEqual(r1["platform_item_id"], ID_A)
        # Reorder rows: now row 1 holds ID_C, row 3 holds ID_A
        self.write_csv([(ID_C, 5.0), (ID_B, 30.0), (ID_A, 12.0)])
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r_new1 = local_flow.run_one(self.cfg(row=1), {"transcribe_fn": fn})
            r_byid_a = local_flow.run_one(self.cfg(row=None, item_id=ID_A), {"transcribe_fn": fn})
        self.assertEqual(r_new1["platform_item_id"], ID_C)
        self.assertEqual(r_new1["version_id"] != r1["version_id"], True)
        tr_new = json.loads(Path(r_new1["transcript_json"]).read_text(encoding="utf-8"))
        self.assertTrue(all(ID_C in s["text"] for s in tr_new["segments"]),
                        "重排行序后，新第 1 行的文稿必须来自新第 1 行的视频内容")
        self.assertTrue(r_byid_a["cache_hit"], "按 ID 选择已处理条目应命中缓存")
        self.assertEqual(r_byid_a["version_id"], r1["version_id"])
        self.assertEqual(fn.calls, 2)

    def test_missing_file_then_supply_and_failure_keeps_old_current(self):
        (self.media_dir / f"{ID_A}.mp4").unlink()
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            miss = local_flow.run_one(self.cfg(), {"transcribe_fn": FakeTranscriber()})
        self.assertFalse(miss["ok"])
        self.assertEqual(miss["error"]["code"], "media_file_missing")
        self.assertTrue(miss["error"]["recovery"], "失败必须给出恢复步骤")
        self.assertIsNone(Store(self.out_dir).get_current("douyin", ID_A))

        (self.media_dir / f"{ID_A}.mp4").write_bytes(self.contents[ID_A])
        fn = FakeTranscriber()
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            ok1 = local_flow.run_one(self.cfg(), {"transcribe_fn": fn})
        self.assertTrue(ok1["ok"])
        # now break ASR at runtime (model/runtime failure): current must stay old good version
        def boom(video, model, ffmpeg, params):
            raise RuntimeError("simulated mid-run crash")
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe), \
                mock.patch("app.ingest.model_fingerprint", return_value={"model_fingerprint": "changed-x", "model_dir_name": "m"}):
            bad = local_flow.run_one(self.cfg(), {"transcribe_fn": boom})
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"]["code"], "asr_runtime_error")
        cur = Store(self.out_dir).get_current("douyin", ID_A)
        self.assertEqual(cur["version_id"], ok1["version_id"], "中途失败不能留下假成功或顶掉旧有效版本")
        # supply valid retry again -> cache finds existing current valid version
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            retry = local_flow.run_one(self.cfg(), {"transcribe_fn": fn})
        self.assertTrue(retry["ok"])
        self.assertEqual(retry["version_id"], ok1["version_id"])

    def test_renamed_wrong_file_and_manual_pending(self):
        # Rename B's content into A's filename -> byte mismatch
        (self.media_dir / f"{ID_A}.mp4").write_bytes(self.contents[ID_B])
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r = local_flow.run_one(self.cfg(), {"transcribe_fn": FakeTranscriber()})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "media_bytes_mismatch")

        # Manual --video of B supplied for A -> pending, never verified result
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r2 = local_flow.run_one(self.cfg(video_path=self.media_dir / f"{ID_B}.mp4"),
                                    {"transcribe_fn": FakeTranscriber()})
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error"]["code"], "source_pending_manual")
        self.assertEqual(r2["error"]["details"]["source_status"], "pending")
        self.assertFalse(r2["has_text"])

    def test_report_conflict_and_position(self):
        rep = json.loads(self.report_path.read_text(encoding="utf-8"))
        rep.append(dict(rep[1], bytes=len(self.contents[ID_A]) + 1))
        self.report_path.write_text(json.dumps(rep), encoding="utf-8")
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r = local_flow.run_one(self.cfg(), {"transcribe_fn": FakeTranscriber()})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "report_conflict")

    def test_registered_media_replaced(self):
        fn = FakeTranscriber()
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r1 = local_flow.run_one(self.cfg(), {"transcribe_fn": fn})
        # Same-size replacement passes bytes & duration, must be caught by SHA-256 registry
        new_bytes = b"Z" * len(self.contents[ID_A])
        (self.media_dir / f"{ID_A}.mp4").write_bytes(new_bytes)
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            blocked = local_flow.run_one(self.cfg(), {"transcribe_fn": fn})
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["error"]["code"], "media_replaced")
        cur = Store(self.out_dir).get_current("douyin", ID_A)
        self.assertEqual(cur["version_id"], r1["version_id"], "未确认的替换不得顶掉旧稿")
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            acc = local_flow.run_one(self.cfg(), {"transcribe_fn": fn, "accept_media_change": True})
        self.assertTrue(acc["ok"])
        self.assertNotEqual(acc["version_id"], r1["version_id"])
        self.assertTrue((Path(r1["version_dir"]) / "transcript.json").is_file(), "旧版本原稿可追溯")
        self.assertEqual(fn.calls, 2, "素材变化不得静默沿用旧缓存")

    def test_same_file_bound_to_two_ids_blocked(self):
        # Copy A bytes into B filename AND fake B's report bytes + CSV duration to match A
        (self.media_dir / f"{ID_B}.mp4").write_bytes(self.contents[ID_A])
        self.write_csv([(ID_A, 12.0), (ID_B, 12.0), (ID_C, 5.0)])
        rep = json.loads(self.report_path.read_text(encoding="utf-8"))
        for item in rep:
            if str(item["aweme_id"]) == ID_B:
                item["bytes"] = len(self.contents[ID_A])
        self.report_path.write_text(json.dumps(rep), encoding="utf-8")
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            local_flow.run_one(self.cfg(row=1), {"transcribe_fn": FakeTranscriber()})
            r_b = local_flow.run_one(self.cfg(row=2), {"transcribe_fn": FakeTranscriber()})
        self.assertFalse(r_b["ok"])
        self.assertEqual(r_b["error"]["code"], "media_shared_across_ids")


class TestCacheAndConfig(Round2Base):
    def test_repeat_zero_calls_and_config_change(self):
        fn = FakeTranscriber()
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r1 = local_flow.run_one(self.cfg(), {"transcribe_fn": fn})
            r2 = local_flow.run_one(self.cfg(), {"transcribe_fn": fn})
        self.assertEqual(r1["asr_calls_this_run"], 1)
        self.assertFalse(r1["cache_hit"])
        self.assertTrue(r2["cache_hit"])
        self.assertEqual(r2["asr_calls_this_run"], 0)
        self.assertEqual(fn.calls, 1, "第二次相同输入绝不能再次调用转写器（计数器证明，非文件名）")
        self.assertEqual(r1["version_id"], r2["version_id"])
        # verify attempts.jsonl records zero calls on the cached run
        lines = [json.loads(x) for x in (self.out_dir / "attempts.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(lines[-1]["asr_calls_this_run"], 0)
        self.assertTrue(lines[-1]["cache_hit"])

        # config change -> reprocess, new version, old version untouched
        old_raw = json.loads(Path(r1["transcript_json"]).read_text(encoding="utf-8"))["raw"]
        cfg3 = self.cfg(asr_params={"beam_size": 1, "cpu_threads": 8})
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r3 = local_flow.run_one(cfg3, {"transcribe_fn": fn})
        self.assertTrue(r3["ok"])
        self.assertFalse(r3["cache_hit"])
        self.assertEqual(fn.calls, 2)
        self.assertNotEqual(r3["version_id"], r1["version_id"])
        self.assertEqual(json.loads(Path(r1["transcript_json"]).read_text(encoding="utf-8"))["raw"], old_raw)
        self.assertEqual(Store(self.out_dir).get_current("douyin", ID_A)["version_id"], r3["version_id"])
        versions = list((self.out_dir / "items" / "douyin" / ID_A / "versions").iterdir())
        self.assertEqual(len([p for p in versions if p.is_dir() and not p.name.startswith(".tmp")]), 2)


class TestFailuresAndLegacy(Round2Base):
    def test_no_speech_and_no_summary(self):
        fn = FakeTranscriber(empty=True)
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r = local_flow.run_one(self.cfg(), {"transcribe_fn": fn})
        self.assertTrue(r["ok"])
        self.assertEqual(r["status"], "no_speech")
        self.assertFalse(r["has_text"])
        html_txt = Path(r["reader_html"]).read_text(encoding="utf-8")
        self.assertIn("无稿就不生成结论", html_txt)
        self.assertNotIn("一、观点", html_txt)
        with self.assertRaises(FlowError) as ctx:
            Store(self.out_dir).attach_note("douyin", ID_A, r["version_id"], {})
        self.assertEqual(ctx.exception.code, "no_transcript_no_summary")

    def test_audio_decode_failure_codes(self):
        from subprocess import CompletedProcess
        with mock.patch("subprocess.run", return_value=CompletedProcess([], 1, stdout=b"", stderr=b"Output file does not contain any stream")):
            with self.assertRaises(FlowError) as c1:
                decode_audio_pcm(Path("fake.mp4"), "ffmpeg")
        self.assertEqual(c1.exception.code, "no_audio_track")
        with mock.patch("subprocess.run", return_value=CompletedProcess([], 0, stdout=b"", stderr=b"")):
            with self.assertRaises(FlowError) as c2:
                decode_audio_pcm(Path("fake.mp4"), "ffmpeg")
        self.assertEqual(c2.exception.code, "no_audio_track")

    def test_subtitle_errors_and_fallback(self):
        bad_srt = self.sub_dir / "custom.srt"
        bad_srt.write_bytes(b"\xff\xfe invalid \x80")  # invalid UTF-8
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r = local_flow.run_one(self.cfg(text_path=bad_srt), {"transcribe_fn": FakeTranscriber()})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "subtitle_decode_error")
        # mismatched numeric subtitle ID rejected
        other_srt = self.sub_dir / f"{ID_B}.srt"
        other_srt.write_text("1\n00:00:01,000 --> 00:00:02,000\n别的视频字幕\n", encoding="utf-8")
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r2 = local_flow.run_one(self.cfg(text_path=other_srt), {"transcribe_fn": FakeTranscriber()})
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error"]["code"], "subtitle_id_mismatch")
        # auto-discovered broken srt is logged in rejected_subtitles and falls back to ASR
        broken_auto = self.sub_dir / f"{ID_C}.srt"
        broken_auto.write_text("1\n这不是合法时间轴 --> xx\n", encoding="utf-8")
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r3 = local_flow.run_one(self.cfg(row=3), {"transcribe_fn": FakeTranscriber()})
        self.assertTrue(r3["ok"])
        self.assertEqual(r3["method"], "asr_offline")
        tr3 = json.loads(Path(r3["transcript_json"]).read_text(encoding="utf-8"))
        self.assertEqual(len(tr3["provenance"]["rejected_subtitles"]), 1)
        self.assertEqual(tr3["provenance"]["rejected_subtitles"][0]["error"]["code"], "subtitle_invalid")

    def test_legacy_interface_compatible_but_cannot_self_verify(self):
        meta = source(f"https://www.douyin.com/video/{ID_A}")
        p = save(meta, "正文内容", ".txt", "author", self.root / "legacy")
        self.assertIsInstance(p, Path)
        d = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(d["status"], "ready")  # has text
        self.assertFalse(d["source_verified"])  # but source NOT verified
        self.assertEqual(d["usage_basis"], "unverified")
        # subprocess legacy --text
        tfile = self.root / "manual.txt"
        tfile.write_text("手工导入文本", encoding="utf-8")
        cp = subprocess.run([sys.executable, "-m", "app.transcript", "--url", meta["canonical_url"],
                             "--text", str(tfile), "--out", str(self.root / "leg_cli")],
                            cwd=str(Path(__file__).resolve().parents[1]), capture_output=True, text=True)
        self.assertEqual(cp.returncode, 0, cp.stderr)
        # legacy CLI mismatched numeric filename refused
        wrong = self.root / f"{ID_B}.txt"
        wrong.write_text("别人的稿子", encoding="utf-8")
        cp2 = subprocess.run([sys.executable, "-m", "app.transcript", "--url", meta["canonical_url"],
                              "--text", str(wrong), "--out", str(self.root / "leg_cli2")],
                             cwd=str(Path(__file__).resolve().parents[1]), capture_output=True, text=True)
        self.assertNotEqual(cp2.returncode, 0)
        # legacy --video with patched ASR: still source_verified=False
        vfile = self.root / "clip.mp4"
        vfile.write_bytes(b"fake")
        fake_segs = ([{"id": 1, "start": 0.0, "end": 1.0, "text": "旧接口转写"}], {})
        argv = ["app.transcript", "--url", meta["canonical_url"], "--video", str(vfile),
                "--model", str(self.model_dir), "--out", str(self.root / "leg_v")]
        with mock.patch("sys.argv", argv), \
                mock.patch("app.ingest.whisper_transcribe", return_value=fake_segs):
            legacy_main()
        saved = list((self.root / "leg_v" / "douyin" / ID_A).glob("*.json"))[0]
        self.assertFalse(json.loads(saved.read_text(encoding="utf-8"))["source_verified"])


class TestReaderNotesRightsCost(Round2Base):
    def _make_ready(self, extra_text="", visual="部分", basis="unverified"):
        if extra_text:
            (self.media_dir / f"{ID_A}.mp4").write_bytes(self.contents[ID_A])
        fn = FakeTranscriber()
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r = local_flow.run_one(self.cfg(visual_dependent=visual, usage_basis=basis),
                                   {"transcribe_fn": fn})
        self.assertTrue(r["ok"])
        return r

    def test_malicious_html_escaped_and_reader_contract(self):
        evil = '<script>alert(1)</script><img src=x onerror=alert(2)>'
        with self.csv_path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(CSV_COLS)
            w.writerow([1, ID_A, f"https://www.douyin.com/video/{ID_A}", f"标题{evil}", f'作者"><svg onload=alert(3)>', 12.0])
        fn = FakeTranscriber()
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r = local_flow.run_one(self.cfg(), {"transcribe_fn": fn})
        # also inject evil into a segment via explicit subtitle text (non-numeric filename)
        evil_txt = self.sub_dir / "evil.txt"
        evil_txt.write_text(f"{evil}\n第二行\n", encoding="utf-8")
        # 未附人工确认/可信清单时：非ID文件名 evil.txt 必须为待核对（新增负向断言）
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r2_un = local_flow.run_one(self.cfg(text_path=evil_txt), {"transcribe_fn": fn, "kind": "author"})
        self.assertFalse(r2_un["source_verified"])
        self.assertFalse(r2_un["ok"])
        # 补可信依据（显式人工确认该测试字幕）后，验证原测试意图：恶意文本渲染被完整转义
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r2 = local_flow.run_one(self.cfg(text_path=evil_txt), {"transcribe_fn": fn, "kind": "author", "confirm_source": True, "confirm_note": "单测确认 evil.txt 测试夹具"})
        self.assertTrue(r2["ok"], r2)
        for hp in (r["reader_html"], r2["reader_html"]):
            txt = Path(hp).read_text(encoding="utf-8")
            self.assertNotIn("<script>alert(1)", txt)
            self.assertNotIn("<img src=x", txt)
            self.assertNotIn("<svg onload", txt)
            self.assertEqual(txt.count("<script>"), 1, "页面只能有模板自身唯一 <script> 标签")
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", txt)

    def test_note_validation_and_four_sections(self):
        r = self._make_ready()
        tr = json.loads(Path(r["transcript_json"]).read_text(encoding="utf-8"))
        seg0 = tr["segments"][0]
        base_note = {
            "transcript_version_id": r["version_id"], "author": "执行者甲",
            "method": "阅读离线转写后人工撰写", "auto_generated": False, "human_involved": True,
            "human_note": "已抽查开头中间结尾",
            "viewpoints": [{"text": "提出关键数字 42", "citations": [{"segment_id": seg0["id"], "quote": seg0["text"]}]}],
            "evidence": [{"claim": "口播提及数字", "segment_id": seg0["id"], "quote": "关键数字 42", "evidence_sufficient": True}],
            "limitations": ["机器转写可能有误字", "画面演示部分证据不足"],
            "review_points": [{"segment_id": seg0["id"], "reason": "复核数字 42"}],
            "verification": {"spot_checks": [
                {"position": "开头", "segment_id": seg0["id"], "result": "一致", "note": "开头抽查无误"},
                {"position": "结尾", "segment_id": tr["segments"][-1]["id"], "result": "一致", "note": "结尾抽查"},
            ]},
        }
        store = Store(self.out_dir)
        store.attach_note("douyin", ID_A, r["version_id"], base_note)
        html_txt = Path(r["reader_html"]).read_text(encoding="utf-8")
        for k in ("一、观点", "二、证据", "三、限定与不确定", "四、回看位置", "校注（人工补充，非机器原文）",
                  "人工阅读后撰写（非自动摘要生成）"):
            self.assertIn(k, html_txt)
        # bad quote rejected
        bad = dict(base_note)
        bad["viewpoints"] = [{"text": "伪造", "citations": [{"segment_id": 1, "quote": "原稿里根本没这句话"}]}]
        with self.assertRaises(FlowError) as e1:
            store.attach_note("douyin", ID_A, r["version_id"], bad)
        self.assertEqual(e1.exception.code, "note_quote_not_verbatim")
        # wrong version rejected
        bad2 = dict(base_note, transcript_version_id="vdeadbeef")
        with self.assertRaises(FlowError) as e2:
            store.attach_note("douyin", ID_A, r["version_id"], bad2)
        self.assertEqual(e2.exception.code, "note_version_mismatch")
        # viewpoint without citation rejected
        bad3 = dict(base_note, viewpoints=[{"text": "无引用观点", "citations": []}])
        with self.assertRaises(FlowError):
            store.attach_note("douyin", ID_A, r["version_id"], bad3)

    def test_rights_separation_and_metadata_only(self):
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r_unv = local_flow.run_one(self.cfg(usage_basis="unverified"), {"metadata_only": True})
        self.assertTrue(r_unv["ok"])
        self.assertEqual(r_unv["status"], "metadata_only")
        self.assertFalse(r_unv["has_text"])
        self.assertEqual(r_unv["asr_calls_this_run"], 0)
        self.assertFalse(r_unv["provenance"]["content_rights"]["public_demo_allowed"])
        self.assertFalse(r_unv["provenance"]["content_rights"]["cloud_allowed"])
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r_own = local_flow.run_one(self.cfg(usage_basis="own"), {"transcribe_fn": FakeTranscriber()})
        self.assertTrue(r_own["ok"])
        tr = json.loads(Path(r_own["transcript_json"]).read_text(encoding="utf-8"))
        self.assertTrue(tr["provenance"]["content_rights"]["public_demo_allowed"])
        self.assertFalse(tr["provenance"]["content_rights"]["commercial_rights_verified"])
        # raw URLs from report never leaked into transcript
        self.assertNotIn("SENSITIVE_PATH_HEAD_MUST_NOT_LEAK", json.dumps(tr, ensure_ascii=False))

    def test_upstream_manifest_and_cloud_cost_formula(self):
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r = local_flow.run_one(self.cfg(manifest_path=None), {"transcribe_fn": FakeTranscriber()})
        # bad manifest
        mpath = self.root / "manifest.json"
        mpath.write_text(json.dumps({ID_A: "0" * 64}), encoding="utf-8")
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r2 = local_flow.run_one(self.cfg(manifest_path=mpath), {"transcribe_fn": FakeTranscriber()})
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error"]["code"], "upstream_hash_mismatch")

        est = estimate_cloud_cost(1616.2, 30000, 5000)
        self.assertAlmostEqual(est["scenario_missing_transcript"]["asr_cost"], 0.129296, places=6)
        self.assertAlmostEqual(est["scenario_with_existing_transcript"]["text_cost"], 0.034, places=6)
        self.assertAlmostEqual(est["scenario_missing_transcript"]["total_cost"], 0.163296, places=6)
        self.assertEqual(est["scenario_with_existing_transcript"]["asr_cost"], 0.0)


if __name__ == "__main__":
    unittest.main()
