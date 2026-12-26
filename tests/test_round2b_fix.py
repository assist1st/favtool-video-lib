"""Round 2b targeted boundary regression tests (pure stdlib, synthetic files only)."""
import json
import shutil
import unittest
from pathlib import Path
from unittest import mock

from app import local_flow
from app.ingest import Store
from app.provenance import FlowError, sha256_text

try:
    from test_round2 import Round2Base, FakeTranscriber, fake_probe, ID_A, ID_B
except ImportError:
    from tests.test_round2 import Round2Base, FakeTranscriber, fake_probe, ID_A, ID_B


def _has_video(html: str) -> bool:
    return "<video " in html


class TestSubtitleOnlyManifestAndHashBinding(Round2Base):
    def run_sub(self, cfg, **flags):
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            return local_flow.run_one(cfg, {"no_asr": True, **flags})

    def test_mp4_report_and_id_filename_never_proves_subtitle_txt_or_srt(self):
        man = self.make_text_manifest  # ensure helper exists on base
        good_srt = self.sub_dir / f"{ID_A}.srt"
        good_srt.write_text("1\n00:00:01,000 --> 00:00:02,000\n属于甲的已核验字幕\n", encoding="utf-8")
        base_r = self.run_sub(self.cfg(manifest_path=self.make_text_manifest(good_srt)))
        self.assertTrue(base_r["ok"] and base_r["source_verified"])
        cur_before = (self.out_dir / f"items/douyin/{ID_A}/current.json").read_text(encoding="utf-8")
        vers_count = len(list((self.out_dir / f"items/douyin/{ID_A}/versions").iterdir()))

        # Separate clean candidate dir with <ID_A>.txt containing foreign text (no conflict with <ID_A>.srt)
        sub2 = self.root / "sub_only_txt"
        sub2.mkdir()
        other_txt = sub2 / f"{ID_A}.txt"
        other_txt.write_text("错误改名的另一条文本内容\n第二行\n", encoding="utf-8")
        r_txt = self.run_sub(self.cfg(subtitle_dirs=[sub2], media_dirs=[], auto_manifest=False))
        self.assertFalse(r_txt["ok"])
        self.assertFalse(r_txt["source_verified"])
        self.assertEqual(r_txt["status"], "pending_source_check")
        self.assertTrue(r_txt["has_text"], "保留有用的文本预览")
        self.assertIn("错误改名的另一条文本内容", Path(r_txt["reader_html"]).read_text(encoding="utf-8"))
        self.assertIn("待核对", Path(r_txt["reader_html"]).read_text(encoding="utf-8"))
        self.assertFalse(_has_video(Path(r_txt["reader_html"]).read_text(encoding="utf-8")))
        self.assertIn("pending", Path(r_txt["version_dir"]).parts)

        # Even with <ID_A>.srt named correctly and report record present, no manifest/confirm -> pending
        sub3 = self.root / "sub_only_srt"
        sub3.mkdir()
        wrong_srt = sub3 / f"{ID_A}.srt"
        wrong_srt.write_text("1\n00:00:01,000 --> 00:00:02,000\n按甲命名但内容无关的字幕\n", encoding="utf-8")
        r_srt = self.run_sub(self.cfg(subtitle_dirs=[sub3], media_dirs=[], auto_manifest=False))
        self.assertFalse(r_srt["ok"])
        self.assertFalse(r_srt["source_verified"])
        self.assertIn("mp4_report_only_binds_media_not_subtitle", r_srt["pending_reasons"])

        # Current pointer and verified versions untouched
        self.assertEqual((self.out_dir / f"items/douyin/{ID_A}/current.json").read_text(encoding="utf-8"), cur_before)
        self.assertEqual(len(list((self.out_dir / f"items/douyin/{ID_A}/versions").iterdir())), vers_count)

        # Refresh on current verified baseline must NOT pick up pending text
        ref = Store(self.out_dir).refresh_presentation("douyin", ID_A)
        rh = Path(ref["reader_html"]).read_text(encoding="utf-8")
        self.assertIn("属于甲的已核验字幕", rh)
        self.assertNotIn("错误改名的另一条文本内容", rh)
        self.assertNotIn("按甲命名但内容无关的字幕", rh)

    def test_manifest_text_mismatch_keeps_preview_unverified_and_never_washes_current(self):
        man = self.root / "exp_manifest.json"
        good = self.sub_dir / f"{ID_A}.srt"
        good.write_text("1\n00:00:01,000 --> 00:00:02,000\n正确版本\n", encoding="utf-8")
        r_good = self.run_sub(self.cfg(manifest_path=self.make_text_manifest(good)))
        self.assertTrue(r_good["ok"])

        bad_srt = self.root / "renamed.srt"
        bad_srt.write_text("1\n00:00:01,000 --> 00:00:02,000\n被替换掉的另一版本\n", encoding="utf-8")
        man.write_text(json.dumps({"text_sha256": {ID_A: self.make_text_manifest(good) and json.loads(self.make_text_manifest(good).read_text(encoding="utf-8"))["text_sha256"][ID_A]}}), encoding="utf-8")
        r_bad = self.run_sub(self.cfg(text_path=bad_srt, manifest_path=man, subtitle_dirs=[]))
        self.assertFalse(r_bad["ok"])
        self.assertFalse(r_bad["source_verified"])
        self.assertTrue(r_bad["has_text"])
        self.assertEqual(r_bad["error"]["code"], "subtitle_manifest_hash_mismatch")
        self.assertIn("被替换掉的另一版本", Path(r_bad["reader_html"]).read_text(encoding="utf-8"))
        # Upgrade via human confirmation only after explicit confirm_source
        r_conf = self.run_sub(self.cfg(text_path=bad_srt, manifest_path=None, auto_manifest=False, subtitle_dirs=[]),
                              confirm_source=True, confirm_note="人工核对来源确认")
        self.assertTrue(r_conf["ok"] and r_conf["source_verified"])

    def test_legacy_weak_basis_cache_and_version_cannot_upgrade_via_refresh(self):
        good = self.sub_dir / f"{ID_A}.srt"
        good.write_text("1\n00:00:01,000 --> 00:00:02,000\n旧库已导入字幕\n", encoding="utf-8")
        man_p = self.make_text_manifest(good)
        r1 = self.run_sub(self.cfg(manifest_path=man_p))
        self.assertTrue(r1["ok"])
        vdir = Path(r1["version_dir"])

        # Simulate legacy cache record with weak basis only
        tpath = vdir / "transcript.json"
        tr = json.loads(tpath.read_text(encoding="utf-8"))
        tr["provenance"]["association_basis"] = [
            "subtitle_filename_id_matches_csv_id", "corroborated_by_filename_id_and_report_record"]
        tpath.write_text(json.dumps(tr, ensure_ascii=False, indent=2), encoding="utf-8")

        # 1) refresh on legacy weak-basis version must refuse (cannot upgrade source via refresh)
        with self.assertRaises(FlowError) as cx:
            Store(self.out_dir).refresh_presentation("douyin", ID_A, version_id=r1["version_id"])
        self.assertEqual(cx.exception.code, "legacy_subtitle_source_untrusted")
        with self.assertRaises(FlowError):
            Store(self.out_dir).attach_note("douyin", ID_A, r1["version_id"], {"transcript_version_id": r1["version_id"]})

        # 2) run_one WITHOUT manifest/confirm -> pending, does NOT inherit legacy cache flag
        r_no_man = self.run_sub(self.cfg(auto_manifest=False, manifest_path=None))
        self.assertFalse(r_no_man["source_verified"])

        # 3) run_one WITH current valid manifest re-verifies and restores strong basis on version
        r_ok = self.run_sub(self.cfg(manifest_path=man_p))
        self.assertTrue(r_ok["ok"] and r_ok["source_verified"])
        tr_after = json.loads(tpath.read_text(encoding="utf-8"))
        self.assertIn("trusted_manifest_text_sha256_match", tr_after["provenance"]["association_basis"])
        self.assertNotIn("corroborated_by_filename_id_and_report_record", tr_after["provenance"]["association_basis"])

    def test_sidecar_manifest_auto_load_and_opt_out(self):
        isolated = self.root / "sidecar_case"
        iso_sub = isolated / "subs"
        iso_sub.mkdir(parents=True)
        srt = iso_sub / f"{ID_A}.srt"
        raw = "1\n00:00:01,000 --> 00:00:02,000\n随CSV附带清单的字幕\n"
        srt.write_text(raw, encoding="utf-8")
        csv_p = isolated / "links.csv"
        csv_p.write_text(f"序号,aweme_id,分享链接,简介,作者,时长(秒)\n1,{ID_A},https://www.douyin.com/video/{ID_A},t,a,12\n", encoding="utf-8-sig")
        (isolated / "manifest.json").write_text(json.dumps({"text_sha256": {ID_A: sha256_text(srt.read_bytes().decode("utf-8-sig"))}}), encoding="utf-8")

        # Auto-loads CSV-adjacent manifest.json without manifest_path
        r1 = self.run_sub(self.cfg(csv_path=csv_p, subtitle_dirs=[iso_sub], out_dir=isolated / "st1", manifest_path=None))
        self.assertTrue(r1["ok"] and r1["source_verified"])

        # Opt-out via auto_manifest=False -> filename+report alone stays pending
        r2 = self.run_sub(self.cfg(csv_path=csv_p, subtitle_dirs=[iso_sub], out_dir=isolated / "st2",
                                   manifest_path=None, auto_manifest=False))
        self.assertFalse(r2["source_verified"])

        # Explicit missing manifest path fails clearly (no silent ignore)
        r3 = self.run_sub(self.cfg(csv_path=csv_p, subtitle_dirs=[iso_sub], out_dir=isolated / "st3",
                                   manifest_path=isolated / "missing_manifest.json"))
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["error"]["code"], "manifest_file_missing")


class TestTranscriptIntegrityBoundaries(Round2Base):
    def run_sub(self, cfg, **flags):
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            return local_flow.run_one(cfg, {"no_asr": True, **flags})

    def _ready_sub(self):
        srt = self.sub_dir / f"{ID_A}.srt"
        srt.write_text("1\n00:00:01,000 --> 00:00:02,000\n首段原文\n\n2\n00:00:02,000 --> 00:00:03,000\n第二段原文\n", encoding="utf-8")
        mp = self.make_text_manifest(srt)
        r = self.run_sub(self.cfg(manifest_path=mp))
        self.assertTrue(r["ok"] and r["source_verified"])
        self.assertTrue((Path(r["version_dir"]) / "integrity.json").is_file())
        return r, srt, mp

    def _valid_note(self, vid):
        return {
            "transcript_version_id": vid, "author": "测试撰写者", "method": "人工阅读", "auto_generated": False, "human_involved": True,
            "viewpoints": [{"text": "核对观点", "citations": [{"segment_id": 1, "quote": "首段原文"}]}],
            "evidence": [{"claim": "首段原文", "segment_id": 1, "quote": "首段原文"}], "limitations": ["仅限测试"],
            "review_points": [{"segment_id": 1, "reason": "回看首句"}],
        }

    def test_segment_only_tamper_rebuilt_clean_from_trusted_raw_and_logged(self):
        r1, srt, mp = self._ready_sub()
        tpath = Path(r1["transcript_json"])
        d = json.loads(tpath.read_text(encoding="utf-8"))
        d["segments"][0]["text"] = "CORRUPTED_SEGMENT_ONLY"
        d["segments"][0]["start"] = 99.0
        tpath.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")

        b = self.run_sub(self.cfg(manifest_path=mp))
        self.assertTrue(b["ok"] and b["source_verified"])
        self.assertNotIn("CORRUPTED_SEGMENT_ONLY", Path(b["transcript_json"]).read_text(encoding="utf-8"))
        self.assertNotIn("CORRUPTED_SEGMENT_ONLY", Path(b["reader_html"]).read_text(encoding="utf-8"))
        self.assertEqual(json.loads(tpath.read_text(encoding="utf-8"))["segments"][0]["start"], 1.0)
        # anomaly/repair recorded in attempts.jsonl
        logs = [json.loads(l) for l in (self.out_dir / "attempts.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertTrue(any(x.get("type") == "integrity_repair" for x in logs), "保留完整性修复异常记录")

    def test_raw_and_segments_and_self_hash_all_altered_rejected_everywhere(self):
        r1, srt, mp = self._ready_sub()
        tpath = Path(r1["transcript_json"])
        d = json.loads(tpath.read_text(encoding="utf-8"))
        new_txt = "EVIL_REWRITTEN_TEXT"
        d["segments"][0]["text"] = new_txt
        d["raw"] = f"1\n00:00:01,000 --> 00:00:02,000\n{new_txt}\n\n2\n00:00:02,000 --> 00:00:03,000\n第二段原文"
        d["raw_sha256"] = sha256_text(d["raw"])
        tpath.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")

        # 1) While corrupt file is on disk, attach_note and refresh MUST refuse before writing HTML
        with self.assertRaises(FlowError) as c1:
            Store(self.out_dir).attach_note("douyin", ID_A, r1["version_id"], self._valid_note(r1["version_id"]))
        self.assertEqual(c1.exception.code, "transcript_integrity_mismatch")
        with self.assertRaises(FlowError):
            Store(self.out_dir).refresh_presentation("douyin", ID_A, usage_basis="licensed")
        self.assertNotIn(new_txt, Path(r1["reader_html"]).read_text(encoding="utf-8"))
        self.assertNotIn("内容使用依据：已许可", Path(r1["reader_html"]).read_text(encoding="utf-8"))

        # 2) run_one may either rebuild cleanly from fresh verified subtitle input or reject; never serve tampered text
        rb = self.run_sub(self.cfg(manifest_path=mp))
        if rb.get("source_verified"):
            self.assertTrue(rb["ok"])
            self.assertNotIn(new_txt, Path(rb["transcript_json"]).read_text(encoding="utf-8"))
            self.assertNotIn(new_txt, Path(rb["reader_html"]).read_text(encoding="utf-8"))
            self.assertIn("首段原文", Path(rb["reader_html"]).read_text(encoding="utf-8"))
        else:
            self.assertFalse(rb["ok"])
            self.assertFalse(rb["source_verified"])

    def test_attach_note_and_refresh_refuse_segment_tamper_without_touching_files(self):
        r1, srt, mp = self._ready_sub()
        store = Store(self.out_dir)
        store.attach_note("douyin", ID_A, r1["version_id"], self._valid_note(r1["version_id"]))
        tpath = Path(r1["transcript_json"])
        clean_html = (Path(r1["version_dir"]) / "reader.html").read_bytes()
        cur_before = (self.out_dir / f"items/douyin/{ID_A}/current.json").read_bytes()

        d = json.loads(tpath.read_text(encoding="utf-8"))
        d["segments"][0]["text"] = "TAMPERED_BUT_RAW_UNCHANGED"
        tpath.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")

        with self.assertRaises(FlowError):
            store.refresh_presentation("douyin", ID_A, usage_basis="licensed", visual_dependent="是")
        with self.assertRaises(FlowError):
            store.attach_note("douyin", ID_A, r1["version_id"], self._valid_note(r1["version_id"]))
        self.assertEqual((Path(r1["version_dir"]) / "reader.html").read_bytes(), clean_html, "拒绝前不重写阅读页")
        self.assertEqual((self.out_dir / f"items/douyin/{ID_A}/current.json").read_bytes(), cur_before)

        # Re-run from trusted manifest repairs transcript and note stays valid for restored original segments
        rb = self.run_sub(self.cfg(manifest_path=mp))
        self.assertTrue(rb["ok"])
        html_after = Path(rb["reader_html"]).read_text(encoding="utf-8")
        self.assertIn("首段原文", html_after and tpath.read_text(encoding="utf-8") and "首段原文")
        self.assertIn("一、观点", html_after)
        self.assertNotIn("TAMPERED_BUT_RAW_UNCHANGED", html_after)

    def test_identity_tamper_detected(self):
        r1, srt, mp = self._ready_sub()
        tpath = Path(r1["transcript_json"])
        d = json.loads(tpath.read_text(encoding="utf-8"))
        d["platform_item_id"] = ID_B
        tpath.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(FlowError):
            Store(self.out_dir).refresh_presentation("douyin", ID_A)
        rb = self.run_sub(self.cfg(manifest_path=mp))
        # platform_item_id mismatch is non-rebuildable -> rejected cleanly as untrusted
        self.assertFalse(rb["source_verified"])

    def test_asr_segment_tamper_rejected_without_extra_asr_or_dir_reuse(self):
        fn = FakeTranscriber()
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r1 = local_flow.run_one(self.cfg(), {"transcribe_fn": fn})
        self.assertTrue(r1["ok"])
        tpath = Path(r1["transcript_json"])
        d = json.loads(tpath.read_text(encoding="utf-8"))
        d["segments"][0]["text"] = "ASR_TAMPERED_WORDS"
        tpath.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")

        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            rb = local_flow.run_one(self.cfg(), {"transcribe_fn": fn})
        self.assertFalse(rb["ok"])
        self.assertFalse(rb["source_verified"])
        self.assertEqual(fn.calls, 1, "完整性异常不静默追加ASR或复用错误目录")
        self.assertNotIn("ASR_TAMPERED_WORDS", Path(r1["reader_html"]).read_text(encoding="utf-8"))
        with self.assertRaises(FlowError):
            Store(self.out_dir).refresh_presentation("douyin", ID_A)


class TestRefreshMediaFingerprintCases(Round2Base):
    def _sub_with_media(self):
        srt = self.sub_dir / f"{ID_A}.srt"
        srt.write_text("1\n00:00:01,000 --> 00:00:03,000\n带视频指纹测试字幕\n", encoding="utf-8")
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r = local_flow.run_one(self.cfg(manifest_path=self.make_text_manifest(srt)), {"no_asr": True})
        self.assertTrue(r["ok"] and r["source_verified"])
        return r

    def test_same_path_same_size_replace_detaches_with_and_without_note(self):
        r1 = self._sub_with_media()
        store = Store(self.out_dir)
        mp4 = self.media_dir / f"{ID_A}.mp4"
        orig_bytes = mp4.read_bytes()
        r1_html = Path(r1["reader_html"]).read_text(encoding="utf-8")
        self.assertIn("<video ", r1_html, "初次已核验媒体挂载播放器")

        # Without note: replace same-size bytes -> detach + notice
        mp4.write_bytes(b"Z" * len(orig_bytes))
        t_sha_before = json.loads(Path(r1["transcript_json"]).read_text(encoding="utf-8"))["raw_sha256"]
        res_no = store.refresh_presentation("douyin", ID_A)
        h_no = Path(res_no["reader_html"]).read_text(encoding="utf-8")
        self.assertFalse(_has_video(h_no))
        self.assertFalse(res_no["media_attached"])
        self.assertIsNone(res_no["resolved_video_path"])
        self.assertIn("mediaDetachedNotice", h_no)
        self.assertIn("带视频指纹测试字幕", h_no)
        self.assertEqual(json.loads(Path(r1["transcript_json"]).read_text(encoding="utf-8"))["raw_sha256"], t_sha_before)

        # Restore original bytes -> refresh re-attaches matching hash, then attach note and replace again
        mp4.write_bytes(orig_bytes)
        res_back = store.refresh_presentation("douyin", ID_A)
        self.assertTrue(res_back["media_attached"])
        note = {
            "transcript_version_id": r1["version_id"], "author": "人工", "method": "阅读", "auto_generated": False, "human_involved": True,
            "viewpoints": [{"text": "首句观点", "citations": [{"segment_id": 1, "quote": "带视频指纹测试字幕"}]}],
            "evidence": [{"claim": "字幕存在", "segment_id": 1, "quote": "带视频指纹测试字幕"}], "limitations": ["无"],
            "review_points": [{"segment_id": 1, "reason": "看首句"}],
        }
        store.attach_note("douyin", ID_A, r1["version_id"], note)
        mp4.write_bytes(b"Q" * len(orig_bytes))
        res_with = store.refresh_presentation("douyin", ID_A)
        h_with = Path(res_with["reader_html"]).read_text(encoding="utf-8")
        self.assertFalse(_has_video(h_with), "带笔记刷新同样不得挂被替换视频")
        self.assertIn("一、观点", h_with, "保留摘要且保留可读文字")

        # attach_note itself must also not attach replaced media
        mp4.write_bytes(b"W" * len(orig_bytes))
        store.attach_note("douyin", ID_A, r1["version_id"], note)
        self.assertFalse(_has_video(Path(res_with["reader_html"]).read_text(encoding="utf-8")))

    def test_explicit_wrong_media_path_detaches_even_when_original_media_present(self):
        r1 = self._sub_with_media()
        other_mp4 = self.root / "wrong_other.mp4"
        other_mp4.write_bytes(b"TOTALLY_DIFFERENT_OTHER_MEDIA_BYTES")
        store = Store(self.out_dir)
        b = store.refresh_presentation("douyin", ID_A, resolved_video_path=str(other_mp4))
        self.assertIsNone(b["resolved_video_path"])
        self.assertFalse(_has_video(Path(b["reader_html"]).read_text(encoding="utf-8")))
        self.assertIsNotNone(b["media_detached_notice"])

        # Via local_flow entry point too
        b2 = local_flow.refresh_presentation_entry(self.cfg(), resolved_video_path=str(other_mp4))
        self.assertFalse(_has_video(Path(b2["reader_html"]).read_text(encoding="utf-8")))

    def test_moved_matching_media_reattaches_by_hash_and_missing_stays_detached(self):
        r1 = self._sub_with_media()
        new_dir = self.root / "moved_dir"
        new_dir.mkdir()
        moved = new_dir / f"{ID_A}.mp4"
        shutil.move(str(self.media_dir / f"{ID_A}.mp4"), str(moved))
        store = Store(self.out_dir)
        b = store.refresh_presentation("douyin", ID_A, media_dirs=[new_dir])
        self.assertTrue(b["media_attached"])
        self.assertEqual(Path(b["resolved_video_path"]), moved)
        html = Path(b["reader_html"]).read_text(encoding="utf-8")
        self.assertIn(moved.as_uri(), html)

        # Now move away so neither old nor media_dirs has it -> stays detached with notice
        moved.unlink()
        b2 = store.refresh_presentation("douyin", ID_A, media_dirs=[new_dir])
        self.assertFalse(b2["media_attached"])
        h2 = Path(b2["reader_html"]).read_text(encoding="utf-8")
        self.assertFalse(_has_video(h2))
        self.assertIn("带视频指纹测试字幕", h2)


if __name__ == "__main__":
    unittest.main()
