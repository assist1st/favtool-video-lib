"""Round 2 targeted fix regression tests (pure stdlib, mock ASR counter, synthetic media).

Covers review findings + cache migration + conflicts + presentation-vs-transcript
immutability + video path fingerprint re-check + model content fingerprint.
"""
import hashlib
import json
import shutil
import unittest
from pathlib import Path
from unittest import mock

from app import local_flow
from app.ingest import Store, model_fingerprint, validate_note, _resolve_verified_video_path
from app.provenance import FlowError, sha256_file, sha256_text

try:
    from test_round2 import Round2Base, FakeTranscriber, fake_probe, ID_A, ID_B, ID_C, CSV_COLS
except ImportError:
    from tests.test_round2 import Round2Base, FakeTranscriber, fake_probe, ID_A, ID_B, ID_C, CSV_COLS


class TestBindingAndPending(Round2Base):
    def run_sub(self, cfg, **flags):
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            return local_flow.run_one(cfg, flags)

    def test_foreign_text_pending_isolated_no_summary_and_current_untouched(self):
        # First produce a verified baseline for ID_A
        good = self.sub_dir / f"{ID_A}.srt"
        good.write_text("1\n00:00:01,000 --> 00:00:02,500\n正确绑定的好字幕\n", encoding="utf-8")
        r_good = self.run_sub(self.cfg(manifest_path=self.make_text_manifest(good)), kind="author")
        self.assertTrue(r_good["ok"] and r_good["source_verified"])
        cur_before = json.loads((self.out_dir / "items/douyin" / ID_A / "current.json").read_text(encoding="utf-8"))
        ver_count_before = len(list((self.out_dir / "items/douyin" / ID_A / "versions").iterdir()))
        cache_before = (self.out_dir / "cache_index.json").read_text(encoding="utf-8")

        # Foreign non-ID filename text without confirmation
        foreign = self.root / "foreign.txt"
        foreign.write_text("甲视频的内容被错放进乙\n第二段\n", encoding="utf-8")
        r_bad = self.run_sub(self.cfg(text_path=foreign))
        self.assertFalse(r_bad["ok"])
        self.assertEqual(r_bad["status"], "pending_source_check")
        self.assertFalse(r_bad["source_verified"])
        self.assertTrue(r_bad["has_text"], "有文本与来源已核对分开表达")
        self.assertIsNone(r_bad["version_id"])
        pdir = Path(r_bad["version_dir"])
        self.assertIn("pending", pdir.parts, "待核对版本必须隔离到 pending 目录")

        # Current / verified versions / cache index untouched
        cur_after = json.loads((self.out_dir / "items/douyin" / ID_A / "current.json").read_text(encoding="utf-8"))
        self.assertEqual(cur_after["version_id"], cur_before["version_id"], "待核不得覆盖原有效结果")
        self.assertEqual(len(list((self.out_dir / "items/douyin" / ID_A / "versions").iterdir())), ver_count_before)
        self.assertEqual((self.out_dir / "cache_index.json").read_text(encoding="utf-8"), cache_before)

        ptr = json.loads(Path(r_bad["transcript_json"]).read_text(encoding="utf-8"))
        self.assertFalse(ptr["source_verified"])
        self.assertFalse(ptr["provenance"]["source_verified"])
        self.assertNotIn("subtitle_matched_by_id", json.dumps(ptr["provenance"]["association_basis"], ensure_ascii=False))
        html = Path(r_bad["reader_html"]).read_text(encoding="utf-8")
        self.assertIn("待核对", html)
        self.assertIn("source_verified=false", html)
        self.assertNotIn("一、观点", html, "待核对材料不展示摘要结论")
        self.assertNotIn('id="player"', html, "待核对文本不挂视频播放器")

        # Pending cannot be attached a note
        with self.assertRaises(FlowError):
            Store(self.out_dir).attach_note("douyin", ID_A, None, {})
        with self.assertRaises(FlowError) as cx:
            validate_note({"transcript_version_id": "x"}, ptr)
        self.assertEqual(cx.exception.code, "pending_not_verified_summary")

        # For item ID_B which has no prior verified current, pending must NOT create current.json
        r_b = self.run_sub(self.cfg(row=2, text_path=foreign))
        self.assertFalse(r_b["source_verified"])
        self.assertIsNone(Store(self.out_dir).get_current("douyin", ID_B))

    def test_media_verified_does_not_prove_unrelated_subtitle(self):
        fn = FakeTranscriber()
        foreign = self.root / "foreign.txt"
        foreign.write_text("无关文本内容\n", encoding="utf-8")
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r = local_flow.run_one(self.cfg(text_path=foreign), {"transcribe_fn": fn})
        self.assertFalse(r["source_verified"])
        self.assertEqual(r["status"], "pending_source_check")
        self.assertEqual(fn.calls, 0, "显式指定文本时不静默改用其他字幕或转写")

    def test_explicit_wrong_text_never_falls_back_to_good_auto_subtitle(self):
        good = self.sub_dir / f"{ID_A}.srt"
        good.write_text("1\n00:00:01,000 --> 00:00:02,000\n自动好字幕\n", encoding="utf-8")
        other_num = self.root / f"{ID_B}.srt"
        other_num.write_text("1\n00:00:01,000 --> 00:00:02,000\n乙的字幕\n", encoding="utf-8")
        r1 = self.run_sub(self.cfg(text_path=other_num))
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["error"]["code"], "subtitle_id_mismatch")
        self.assertFalse(r1["source_verified"])
        r2 = self.run_sub(self.cfg(text_path=self.root / "nonexistent.srt"))
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error"]["code"], "subtitle_file_missing")
        r3 = self.run_sub(self.cfg(text_path=good, manifest_path=self.make_text_manifest(good)))
        self.assertTrue(r3["ok"], "路径正确且 ID 匹配的字幕仍可正常使用")

    def test_text_upgrade_via_confirmation_and_via_manifest(self):
        foreign = self.root / "custom_notes.txt"
        raw = "这是人工核对后确认属于该条收藏的文本\n第二行补充\n"
        foreign.write_text(raw, encoding="utf-8")
        r_conf = self.run_sub(self.cfg(text_path=foreign), confirm_source=True, confirm_note="人工核对确认")
        self.assertTrue(r_conf["ok"] and r_conf["source_verified"])
        tr = json.loads(Path(r_conf["transcript_json"]).read_text(encoding="utf-8"))
        assoc = tr["provenance"]["association_basis"]
        self.assertIn("human_confirmed_text_sha256", assoc)
        self.assertNotIn("subtitle_matched_by_id", json.dumps(assoc, ensure_ascii=False))
        self.assertNotIn("corroborated_by_filename_id_and_report_record", assoc)

        # Manifest upgrade in a fresh store, without confirm_source
        from app.provenance import sha256_text as s2t
        raw_on_disk = foreign.read_bytes().decode("utf-8-sig")
        man = self.root / "text_manifest.json"
        man.write_text(json.dumps({"text_sha256": {ID_A: s2t(raw_on_disk)}}), encoding="utf-8")
        store2 = self.root / "store_manifest"
        r_man = self.run_sub(self.cfg(text_path=foreign, out_dir=store2, manifest_path=man))
        self.assertTrue(r_man["ok"] and r_man["source_verified"])
        self.assertTrue(r_man["transcript_json"])

        # Wrong manifest hash rejected
        man.write_text(json.dumps({"text_sha256": {ID_A: "0" * 64}}), encoding="utf-8")
        r_wrong = self.run_sub(self.cfg(text_path=foreign, out_dir=self.root / "store_m2", manifest_path=man))
        self.assertFalse(r_wrong["ok"])
        self.assertEqual(r_wrong["error"]["code"], "subtitle_manifest_hash_mismatch")

    def test_multiple_conflicting_auto_subtitles_and_report_conflict(self):
        (self.sub_dir / f"{ID_A}.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\n版本甲\n", encoding="utf-8")
        (self.sub_dir / f"{ID_A}.txt").write_text("内容完全不同的乙版本\n", encoding="utf-8")
        r1 = self.run_sub(self.cfg())
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["error"]["code"], "subtitle_conflict")
        self.assertFalse(r1["source_verified"])
        self.assertIsNone(Store(self.out_dir).get_current("douyin", ID_A))

        # Identical content duplicates are NOT a content conflict
        sub2 = self.root / "sub2"
        sub2.mkdir()
        shutil.copyfile(self.sub_dir / f"{ID_A}.srt", sub2 / f"{ID_A}.srt")
        (self.sub_dir / f"{ID_A}.txt").unlink()
        r_dup = self.run_sub(self.cfg(subtitle_dirs=[self.sub_dir, sub2], manifest_path=self.make_text_manifest(self.sub_dir / f"{ID_A}.srt")))
        self.assertTrue(r_dup["ok"])

        # Report conflict cannot be washed by auto subtitle
        rep = json.loads(self.report_path.read_text(encoding="utf-8"))
        rep.append(dict(self.rep_entry(ID_A)))
        self.report_path.write_text(json.dumps(rep), encoding="utf-8")
        r_rc = self.run_sub(self.cfg(subtitle_dirs=[self.sub_dir]))
        self.assertFalse(r_rc["ok"])
        self.assertFalse(r_rc["source_verified"])
        self.assertEqual(r_rc["error"]["code"], "report_conflict")

    def test_subtitle_filename_only_with_missing_report_stays_pending_until_upgraded(self):
        (self.sub_dir / f"{ID_A}.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\n按ID命名的字幕\n", encoding="utf-8")
        # No media in this dir scenario? media exists by default in setUp; use media_dirs=[] so media absent
        cfg = self.cfg(media_dirs=[])
        r1 = self.run_sub(cfg)
        # Strict rule (round2b): MP4 report does NOT prove subtitle text; filename+MP4 report stays pending
        self.assertFalse(r1["source_verified"])
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["status"], "pending_source_check")
        # Upgrade with trusted text manifest even with report present
        r1m = self.run_sub(self.cfg(media_dirs=[], manifest_path=self.make_text_manifest(self.sub_dir / f"{ID_A}.srt")))
        self.assertTrue(r1m["source_verified"] and r1m["ok"])

        # report_path=None -> filename only -> pending
        r2 = self.run_sub(self.cfg(media_dirs=[], report_path=None))
        self.assertFalse(r2["source_verified"])
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["status"], "pending_source_check")

        # report file missing path -> also pending
        r3 = self.run_sub(self.cfg(media_dirs=[], report_path=self.root / "no_such_report.json"))
        self.assertFalse(r3["source_verified"])

        # --confirm-source upgrades
        r4 = self.run_sub(self.cfg(media_dirs=[], report_path=None), confirm_source=True)
        self.assertTrue(r4["ok"] and r4["source_verified"])

    def test_manual_video_no_report_all_entries_consistent(self):
        clip = self.root / f"{ID_A}.mp4"
        clip.write_bytes(b"manual-fixture-bytes-12000" + b"0" * (12000 - 26))
        # 1) metadata-only -> source_verified False
        with mock.patch("app.provenance.probe_media", return_value={"media_seconds": 12.0, "audio_streams": 1, "video_streams": 1}):
            rm = local_flow.run_one(self.cfg(video_path=clip, report_path=None), {"metadata_only": True})
        self.assertEqual(rm["status"], "metadata_only")
        self.assertFalse(rm["source_verified"])
        self.assertFalse(rm["media_source_verified"])

        # 2) normal flow -> pending, transcribe NEVER called, current untouched
        fn = FakeTranscriber()
        with mock.patch("app.provenance.probe_media", return_value={"media_seconds": 12.0, "audio_streams": 1, "video_streams": 1}):
            rn = local_flow.run_one(self.cfg(video_path=clip, report_path=None, media_dirs=[]), {"transcribe_fn": fn})
        self.assertFalse(rn["ok"])
        self.assertEqual(rn["status"], "pending_source_check")
        self.assertFalse(rn["source_verified"])
        self.assertFalse(rn["has_text"])
        self.assertEqual(fn.calls, 0)
        self.assertIsNone(Store(self.out_dir).get_current("douyin", ID_A))

        # 3) confirm_source=True upgrades manual video -> ASR allowed from confirmed media
        with mock.patch("app.provenance.probe_media", return_value={"media_seconds": 12.0, "audio_streams": 1, "video_streams": 1}):
            rc = local_flow.run_one(self.cfg(video_path=clip, report_path=None, media_dirs=[]), {"transcribe_fn": fn, "confirm_source": True})
        self.assertTrue(rc["ok"] and rc["source_verified"])
        self.assertEqual(fn.calls, 1)
        self.assertEqual(fn.last_video, clip)


class TestPresentationCacheAndFingerprint(Round2Base):
    def run_it(self, cfg, fn):
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            return local_flow.run_one(cfg, {"transcribe_fn": fn})

    def test_presentation_without_note_immutable_transcript_and_all_fields_sync(self):
        (self.sub_dir / f"{ID_A}.srt").write_text(
            "1\n00:00:01,000 --> 00:00:03,000\n第一段测试文本\n\n2\n00:00:03,000 --> 00:00:05,000\n第二段测试文本\n",
            encoding="utf-8")
        man_sub = self.make_text_manifest(self.sub_dir / f"{ID_A}.srt")
        cfg1 = self.cfg(usage_basis="own", visual_dependent="未知", manifest_path=man_sub)
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r1 = local_flow.run_one(cfg1, {})
        self.assertTrue(r1["ok"])
        tpath = Path(r1["transcript_json"])
        sha_t1 = sha256_file(tpath)
        h1 = Path(r1["reader_html"]).read_text(encoding="utf-8")
        self.assertIn("内容使用依据：自有", h1)
        self.assertIn("证据不足", h1, "未知不能默认认定证据充分")

        # change usage_basis only -> cache hit, transcript.json byte-identical, HTML & current updated
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r2 = local_flow.run_one(self.cfg(usage_basis="unverified", visual_dependent="未知", manifest_path=man_sub), {})
        self.assertTrue(r2["ok"])
        self.assertTrue(r2["cache_hit"])
        self.assertEqual(r2["asr_calls_this_run"], 0)
        self.assertEqual(r2["usage_basis"], "unverified")
        self.assertEqual(sha256_file(tpath), sha_t1, "展示信息变化不得改写不可变 transcript.json")
        h2 = Path(r2["reader_html"]).read_text(encoding="utf-8")
        self.assertIn("内容使用依据：未核实", h2)
        self.assertNotIn("内容使用依据：自有", h2)
        cur = json.loads((self.out_dir / "items/douyin" / ID_A / "current.json").read_text(encoding="utf-8"))
        self.assertEqual(cur["usage_basis"], "unverified")

        # visual change to 是 -> 证据不足 notice and note shown; back to 否 -> notice gone
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r3 = local_flow.run_one(self.cfg(usage_basis="unverified", visual_dependent="是", visual_note="需要核对口型手势", manifest_path=man_sub), {})
        self.assertTrue(r3["cache_hit"])
        h3 = Path(r3["reader_html"]).read_text(encoding="utf-8")
        self.assertIn("证据不足", h3)
        self.assertIn("需要核对口型手势", h3)
        self.assertIn("画面依赖：是", h3)
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r4 = local_flow.run_one(self.cfg(usage_basis="licensed", usage_note="授权编号L-001", visual_dependent="否", manifest_path=man_sub), {})
        self.assertTrue(r4["ok"])
        h4 = Path(r4["reader_html"]).read_text(encoding="utf-8")
        self.assertIn("内容使用依据：已许可", h4)
        self.assertNotIn("纯文字证据不足", h4)
        self.assertNotIn("未默认认定证据充分", h4)
        self.assertEqual(sha256_file(tpath), sha_t1)

    def test_presentation_change_with_note_and_attach_note_order(self):
        fn = FakeTranscriber()
        r1 = self.run_it(self.cfg(usage_basis="own", visual_dependent="否"), fn)
        self.assertTrue(r1["ok"])
        store = Store(self.out_dir)
        note = {
            "transcript_version_id": r1["version_id"], "author": "测试人工", "method": "人工阅读撰写",
            "auto_generated": False, "human_involved": True,
            "viewpoints": [{"text": "含数字42的观点", "citations": [{"segment_id": 1, "quote": "关键数字 42"}]}],
            "evidence": [{"claim": "数字42", "segment_id": 1, "quote": "关键数字 42"}],
            "limitations": ["限定甲"], "review_points": [{"segment_id": 2, "reason": "复核"}],
        }
        store.attach_note("douyin", ID_A, r1["version_id"], note)
        tpath = Path(r1["transcript_json"])
        sha_t = sha256_file(tpath)

        # cache hit presentation update with note present
        r2 = self.run_it(self.cfg(usage_basis="unverified", visual_dependent="部分", visual_note="口型示范"), fn)
        self.assertTrue(r2["cache_hit"])
        self.assertEqual(fn.calls, 1, "改展示信息绝不能重跑ASR")
        h2 = Path(r2["reader_html"]).read_text(encoding="utf-8")
        self.assertIn("一、观点", h2)
        self.assertIn("含数字42的观点", h2)
        self.assertIn("内容使用依据：未核实", h2)
        self.assertNotIn("内容使用依据：自有", h2)
        self.assertIn("口型示范", h2)

        # reverse order: attach_note AFTER presentation change must keep current presentation
        store.attach_note("douyin", ID_A, r1["version_id"], note)
        h3 = Path(r2["reader_html"]).read_text(encoding="utf-8")
        self.assertIn("内容使用依据：未核实", h3)
        self.assertIn("画面依赖：部分", h3)
        self.assertEqual(sha256_file(tpath), sha_t)

    def test_legacy_or_untrusted_cache_entry_not_served_as_verified(self):
        foreign = self.root / "foreign_cache.txt"
        foreign.write_text("内容 X\n内容 Y\n", encoding="utf-8")
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r1 = local_flow.run_one(self.cfg(text_path=foreign), {"confirm_source": True})
        self.assertTrue(r1["ok"])
        # Tamper cached version to mark provenance.source_verified=False (simulate untrusted legacy cache)
        tpath = Path(r1["transcript_json"])
        tr = json.loads(tpath.read_text(encoding="utf-8"))
        tr["provenance"]["source_verified"] = False
        tpath.write_text(json.dumps(tr, ensure_ascii=False, indent=2), encoding="utf-8")
        # Now run with valid report+confirmation trust context -> cache lookup attempted, must NOT return tampered version
        with mock.patch("app.provenance.probe_media", side_effect=fake_probe):
            r2 = local_flow.run_one(self.cfg(text_path=foreign), {"confirm_source": True})
        self.assertTrue(r2["ok"])
        self.assertFalse(r2["cache_hit"], "来源核验字段为False的旧缓存不能被当作已核验命中")
        # content-addressed version id is idempotent; tampered transcript.json must be repaired on disk
        repaired = json.loads(tpath.read_text(encoding="utf-8"))
        self.assertTrue(repaired["provenance"]["source_verified"])
        self.assertIn("文稿来源核对：已核验", Path(r2["reader_html"]).read_text(encoding="utf-8"))

    def test_video_path_move_rehash_and_unverified_path_not_linked(self):
        fn = FakeTranscriber()
        r1 = self.run_it(self.cfg(), fn)
        self.assertTrue(r1["ok"])
        dir1 = self.media_dir
        dir2 = self.root / "moved_media"
        dir2.mkdir()
        target = dir2 / f"{ID_A}.mp4"
        shutil.move(str(dir1 / f"{ID_A}.mp4"), str(target))

        r2 = self.run_it(self.cfg(media_dirs=[dir2]), fn)
        self.assertTrue(r2["cache_hit"])
        self.assertEqual(fn.calls, 1)
        self.assertEqual(Path(r2["resolved_video_path"]), target)
        html = Path(r2["reader_html"]).read_text(encoding="utf-8")
        self.assertIn(target.as_uri(), html)
        self.assertNotIn(str(dir1 / f"{ID_A}.mp4").replace("\\", "/"), html)

        # helper rejects wrong-hash file in candidate dirs
        bad_sha_file = self.root / "other_dir"
        bad_sha_file.mkdir()
        (bad_sha_file / f"{ID_A}.mp4").write_bytes(b"different-content")
        res = _resolve_verified_video_path(Store(self.out_dir), "douyin", ID_A,
                                           sha256_file(target), target.stat().st_size,
                                           str(bad_sha_file / f"{ID_A}.mp4"), [bad_sha_file], {})
        self.assertIsNone(res, "新位置文件哈希不符时不能作为播放来源")

    def test_model_fingerprint_all_files_and_cache_invalidation(self):
        mdir = self.root / "model_full"
        mdir.mkdir()
        (mdir / "model.bin").write_bytes(b"AAA111")
        (mdir / "tokenizer.json").write_text('{"a":1}', encoding="utf-8")
        (mdir / "vocabulary.txt").write_text("tok1", encoding="utf-8")
        (mdir / "config.json").write_text('{"beam":1}', encoding="utf-8")
        base_fp = model_fingerprint(mdir)["model_fingerprint"]
        for fname, new_bytes in (
            ("model.bin", b"BBB222"), ("tokenizer.json", '{"a":2}'),
            ("vocabulary.txt", "tok2"), ("config.json", '{"beam":9}'),
        ):
            orig = (mdir / fname).read_bytes()
            nb = new_bytes.encode("utf-8") if isinstance(new_bytes, str) else new_bytes
            self.assertEqual(len(nb), len(orig), "测试必须保证同字节长度替换")
            (mdir / fname).write_bytes(nb)
            self.assertNotEqual(model_fingerprint(mdir)["model_fingerprint"], base_fp, f"{fname} 内容变化须改变指纹")
            (mdir / fname).write_bytes(orig)

        # End-to-end cache invalidation on same-size model.bin change (using mock transcriber)
        m2 = self.root / "m2"
        m2.mkdir()
        (m2 / "model.bin").write_bytes(b"111222")
        fn = FakeTranscriber()
        r1 = self.run_it(self.cfg(model_dir=m2), fn)
        r2 = self.run_it(self.cfg(model_dir=m2), fn)
        self.assertEqual(fn.calls, 1)
        self.assertTrue(r2["cache_hit"])
        (m2 / "model.bin").write_bytes(b"333444")  # same size!
        r3 = self.run_it(self.cfg(model_dir=m2), fn)
        self.assertTrue(r3["ok"])
        self.assertFalse(r3["cache_hit"])
        self.assertEqual(fn.calls, 2, "同大小模型文件内容替换必须使缓存失效重转写")
        self.assertNotEqual(r3["version_id"], r1["version_id"])
        # Repeat again with unchanged model -> cache hit again, no extra call
        r4 = self.run_it(self.cfg(model_dir=m2), fn)
        self.assertTrue(r4["cache_hit"])
        self.assertEqual(fn.calls, 2)

    def test_refresh_presentation_cli_entry_without_asr(self):
        fn = FakeTranscriber()
        r1 = self.run_it(self.cfg(), fn)
        self.assertTrue(r1["ok"])
        tpath = Path(r1["transcript_json"])
        sha_before = sha256_file(tpath)
        # Simulate model fingerprint upgrade changing cache_key: run_one would miss cache, but refresh_presentation must not touch ASR
        r2 = local_flow.refresh_presentation_entry(
            self.cfg(row=None, item_id=ID_A, usage_basis="licensed", usage_note="授权编号C-9", visual_dependent="是", visual_note="手势回看"))
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["asr_calls_this_run"], 0)
        self.assertEqual(fn.calls, 1)
        self.assertEqual(sha256_file(tpath), sha_before)
        self.assertEqual(r2["usage_basis"], "licensed")
        self.assertEqual(r2["visual_dependent"], "是")
        html = Path(r2["reader_html"]).read_text(encoding="utf-8")
        self.assertIn("内容使用依据：已许可", html)
        self.assertIn("手势回看", html)
        cur = json.loads((self.out_dir / "items/douyin" / ID_A / "current.json").read_text(encoding="utf-8"))
        self.assertEqual(cur["usage_basis"], "licensed")
        self.assertEqual(cur["visual_dependent"], "是")

    def test_legacy_cli_cannot_self_verify_foreign_text(self):
        import subprocess, sys
        meta_url = f"https://www.douyin.com/video/{ID_A}"
        foreign = self.root / "custom_legacy.txt"
        foreign.write_text("手工导入文本\n", encoding="utf-8")
        out_dir = self.root / "leg_out"
        cp = subprocess.run([sys.executable, "-m", "app.transcript", "--url", meta_url, "--text", str(foreign), "--out", str(out_dir)],
                            cwd=str(Path(__file__).resolve().parents[1]), capture_output=True, text=True)
        self.assertEqual(cp.returncode, 0, cp.stderr)
        saved = next((out_dir / "douyin" / ID_A).glob("*.json"))
        d = json.loads(saved.read_text(encoding="utf-8"))
        self.assertFalse(d["source_verified"])
        self.assertEqual(d["usage_basis"], "unverified")


if __name__ == "__main__":
    unittest.main()
