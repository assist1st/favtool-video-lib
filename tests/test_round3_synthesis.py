"""Round 3 cross-video synthesis tests (pure stdlib, synthetic fixtures only, no network)."""
import csv
import json
import shutil
import unittest
from pathlib import Path
from unittest import mock

from app import local_flow, synthesis
from app.ingest import Store
from app.provenance import FlowError, sha256_text
from app.reader import write_reader

T1_ID, T2_ID, T3_ID = "7400000000000000201", "7400000000000000202", "7400000000000000203"


class SynthesisBase(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_obj.cleanup)
        self.root = Path(self.tmp_obj.name)
        self.store_dir = self.root / "store"
        self.fix = self.root / "fx"
        self.sub_dir = self.fix / "subtitles"
        self.sub_dir.mkdir(parents=True)

        self.texts = {
            T1_ID: ["甲说浇水先看土壤湿度再决定", "甲建议早上九点前完成浇水", "甲独有提到用竹签插入五厘米测试干湿", "甲认为两周不用的花盆可以直接扔掉"],
            T2_ID: ["乙同样强调先检查土壤湿度再浇水", "乙反对九点前浇水主张傍晚浇水", "乙提醒陶盆和塑料盆保水差异很大", "乙认为旧花盆留着备用更有价值"],
            T3_ID: ["丙主张先记录植物品种再制定浇水计划", "丙提醒正午强光下浇水容易伤叶", "丙用表格记录每次浇水日期", "丙说施肥过量比缺水更难补救"],
        }
        self.raw_map = {}
        for pid, lines in self.texts.items():
            p = self.sub_dir / f"{pid}.txt"
            p.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
            self.raw_map[pid] = p.read_bytes().decode("utf-8-sig")

        csv_lines = ["序号,aweme_id,分享链接,简介,作者,时长(秒)"]
        for i, pid in enumerate((T1_ID, T2_ID, T3_ID), 1):
            csv_lines.append(f"{i},{pid},https://www.douyin.com/video/{pid},合成植物测试{pid},合成测试账号,0")
        self.csv_path = self.fix / "links.csv"
        self.csv_path.write_bytes(("\n".join(csv_lines) + "\n").encode("utf-8-sig"))
        self.man_path = self.fix / "manifest.json"
        self.write_manifest()
        self.vids = self.ingest_all()

    def write_manifest(self):
        self.man_path.write_text(json.dumps({"text_sha256": {pid: sha256_text(raw) for pid, raw in self.raw_map.items()}}), encoding="utf-8")

    def ingest_all(self, usage_basis="own"):
        vids = {}
        for row, pid in enumerate((T1_ID, T2_ID, T3_ID), 1):
            cfg = {
                "csv_path": self.csv_path, "row": row, "media_dirs": [], "report_path": None,
                "subtitle_dirs": [self.sub_dir], "manifest_path": self.man_path,
                "out_dir": self.store_dir, "usage_basis": usage_basis, "visual_dependent": "否",
                "asr_params": {"beam_size": 5},
            }
            r = local_flow.run_one(cfg, {"no_asr": True})
            self.assertTrue(r["ok"] and r["source_verified"], r)
            vids[pid] = r["version_id"]
        return vids

    def make_spec(self, vids=None, topic="阳台盆栽怎样科学浇水？"):
        vids = vids or self.vids
        return {
            "schema_version": 1, "topic_question": topic,
            "direct_answer": "先按土壤湿度和植物品种判断需不需要浇水，再结合时间窗口执行；具体浇水量与盆器材质强相关。",
            "direct_answer_claim_ids": ["c_common", "c_unique"],
            "questions": [{"id": "q1", "title": "怎么判断该不该浇"}, {"id": "q2", "title": "时间与盆器差异"}],
            "sources": [
                {"source_key": "s1", "label": "来源甲", "platform": "douyin", "platform_item_id": T1_ID, "version_id": vids[T1_ID],
                 "rights_basis": "合成测试文本（执行者自有）", "relevance_reason": "讨论浇水判断", "evidence_limitations": "纯文本合成"},
                {"source_key": "s2", "label": "来源乙", "platform": "douyin", "platform_item_id": T2_ID, "version_id": vids[T2_ID],
                 "rights_basis": "合成测试文本（执行者自有）", "relevance_reason": "讨论浇水时间", "evidence_limitations": "纯文本合成"},
                {"source_key": "s3", "label": "来源丙", "platform": "douyin", "platform_item_id": T3_ID, "version_id": vids[T3_ID],
                 "rights_basis": "合成测试文本（执行者自有）", "relevance_reason": "讨论记录法", "evidence_limitations": "纯文本合成"},
            ],
            "claims": [
                {"id": "c_common", "category": "common", "question_id": "q1",
                 "statement": "两位来源都主张先看土壤湿度再浇水", "detail": "避免凭固定日历盲浇。",
                 "citations": [{"source_key": "s1", "segment_id": 1, "quote": "先看土壤湿度"},
                               {"source_key": "s2", "segment_id": 1, "quote": "先检查土壤湿度"}]},
                {"id": "c_cond", "category": "conditional_diff", "question_id": "q2",
                 "statement": "浇水时间建议不同：甲偏上午、乙偏傍晚", "condition_label": "时间偏好不同需结合温度条件",
                 "citations": [{"source_key": "s1", "segment_id": 2, "quote": "早上九点前"},
                               {"source_key": "s2", "segment_id": 2, "quote": "傍晚浇水"}]},
                {"id": "c_unique", "category": "unique", "question_id": "q1",
                 "statement": "只有甲提到竹签插入测试法", "unique_to": "s1",
                 "citations": [{"source_key": "s1", "segment_id": 3, "quote": "竹签插入五厘米测试干湿"}]},
                {"id": "c_num", "category": "numeric_scope", "question_id": "q2",
                 "statement": "竹签深度五厘米只是测试位置参考", "numeric": {"value": "5", "unit": "厘米", "scope": "竹签插入深度", "condition": "普通花盆测试参考"},
                 "citations": [{"source_key": "s1", "segment_id": 3, "quote": "五厘米"}]},
                {"id": "c_unans", "category": "unanswered", "question_id": "q2",
                 "statement": "冬季暖气房里的具体浇水间隔天数是多少？",
                 "why_unanswered": "三份材料都没提室内湿度与冬季蒸发量", "needed_evidence": "室内湿度实测与盆重变化记录",
                 "citations": []},
                {"id": "c_infer", "category": "editor_inference", "question_id": "q2",
                 "statement": "若读者在北向阳台，傍晚方案可能更稳", "detail": "编辑个人组合推论，非原文结论。",
                 "citations": [{"source_key": "s2", "segment_id": 2, "quote": "傍晚浇水"}]},
            ],
            "provenance_meta": {"writer_label": "测试数据由测试脚本生成", "material_kind_label": "合成测试"},
        }


class TestSynthesisBuildAndGeneric(SynthesisBase):
    def test_valid_package_generic_templates_md_csv_and_links(self):
        spec = self.make_spec(topic="测试专属主题：多肉盆栽怎么浇水？")
        ab = {
            "a_items": [{"source_key": "s1", "heading": "甲摘要", "paragraphs": [
                {"text": "甲主张先看湿度。", "citations": [{"source_key": "s1", "segment_id": 1, "quote": "土壤湿度"}]}]}],
            "b_text": "这是B基线原文第一段。\n\nB第二段保持原样。",
            "rubric": [{"dimension": "测试维度", "A": "覆盖", "B": "覆盖", "C": "覆盖+引用", "evidence": "单测核对"}],
        }
        out = self.root / "out"
        res = synthesis.build_synthesis_package(Store(self.store_dir), spec, out, ab_bundle=ab)
        self.assertTrue(res["ok"])
        html_txt = Path(res["index_html"]).read_text(encoding="utf-8")
        # Generic template check: contains test topic, NOT round-3 demo fixed phrases
        self.assertIn("多肉盆栽怎么浇水", html_txt)
        self.assertNotIn("30 秒筛选闸", html_txt)
        self.assertNotIn("每天只有半小时", html_txt)
        self.assertIn("编辑推论（非原稿直接陈述）", html_txt)
        self.assertIn("共同观点（多源共识）", html_txt)

        # Markdown & CSV
        md = Path(res["markdown"]).read_text(encoding="utf-8")
        for cl in spec["claims"]:
            self.assertIn(cl["statement"], md)
            self.assertIn(cl["statement"], html_txt)
        with (out / "证据表.csv").open(encoding="utf-8-sig", newline="") as f:
            rdr = list(csv.DictReader(f))
        self.assertEqual(len(rdr), res["citations_count"])

        # Source readers exist with anchors and back link; untimed sources have NO fake time buttons
        for m_sk in ("s1", "s2", "s3"):
            sh = (out / "sources" / m_sk / "reader.html").read_text(encoding="utf-8")
            self.assertIn("id=\"backArticle\"", sh)
            self.assertIn("返回合稿文章", sh)
            self.assertNotIn('class="ts"', sh, "纯段落材料不得伪造时间点按钮")
            for seg in range(1, 5):
                self.assertIn(f'id="seg-{seg}"', sh)

        # Citation hrefs are internal & carry back anchor param
        self.assertIn('href="sources/s1/reader.html?back=claim-c_common#seg-1"', html_txt)

    def test_xss_escaped_in_claim_and_back_url_safe(self):
        spec = self.make_spec()
        spec["claims"][0]["statement"] = '恶意<script>window.__x=1</script><img src=x onerror=alert(1)>'
        out = self.root / "out_xss"
        res = synthesis.build_synthesis_package(Store(self.store_dir), spec, out)
        h = Path(res["index_html"]).read_text(encoding="utf-8")
        self.assertNotIn("<script>window.__x", h)
        self.assertIn("&lt;script&gt;", h)

        # back_url attribute breakout test on reader.py directly
        tpath = next((self.store_dir / f"items/douyin/{T1_ID}/versions").glob("*/transcript.json"))
        write_reader(tpath, self.root / "r_back.html", back_url='x" onmouseover="alert(1)')
        rb = (self.root / "r_back.html").read_text(encoding="utf-8")
        self.assertIn('href="x&quot; onmouseover=&quot;alert(1)"', rb)
        self.assertNotIn('href="x" onmouseover="alert(1)"', rb)

        # Default reader without back_url stays free of back bar (round-2 default untouched)
        write_reader(tpath, self.root / "r_plain.html")
        self.assertNotIn("backArticle", (self.root / "r_plain.html").read_text(encoding="utf-8"))


class TestSynthesisNegativeCases(SynthesisBase):
    def test_gate_rejects_pending_and_unverified_rights(self):
        # Pending version (foreign non-ID text without manifest/confirm)
        foreign = self.root / "foreign_unconfirmed.txt"
        foreign.write_text("未核对来源的外来文字内容\n第二行\n", encoding="utf-8")
        rp = local_flow.run_one({
            "csv_path": self.csv_path, "row": 1, "media_dirs": [], "report_path": None,
            "subtitle_dirs": [], "text_path": foreign, "manifest_path": self.man_path,
            "out_dir": self.root / "pend_store", "usage_basis": "unverified",
        }, {"no_asr": True})
        self.assertFalse(rp["source_verified"])
        self.assertIsNone(rp["version_id"])
        # Pass None version_id -> gate rejects
        spec = self.make_spec()
        spec["sources"][0]["version_id"] = rp["version_id"]
        with self.assertRaises(FlowError) as cx:
            synthesis.build_synthesis_package(Store(self.store_dir), spec, self.root / "o1")
        self.assertEqual(cx.exception.code, "pending_source_in_synthesis")

        # Rights unverified version -> rights gate rejects
        unv_store = self.root / "unv_store"
        cfg = {
            "csv_path": self.csv_path, "row": 1, "media_dirs": [], "report_path": None,
            "subtitle_dirs": [self.sub_dir], "manifest_path": self.man_path,
            "out_dir": unv_store, "usage_basis": "unverified",
        }
        ru = local_flow.run_one(cfg, {"no_asr": True})
        self.assertTrue(ru["ok"])
        # Even though text source_verified=True, rights unverified must not enter synthesis with default policy
        Store(unv_store).save_presentation("douyin", T1_ID, dict(Store(unv_store).load_presentation("douyin", T1_ID) or {}, usage_basis="unverified", content_rights={"usage_basis": "unverified"}))
        spec2 = self.make_spec()
        # Also a non-existent version id is rejected (not mistaken for verified current)
        spec2 = self.make_spec()
        spec2["sources"][0]["version_id"] = "v0000000000000001"
        with self.assertRaises(FlowError) as cx2:
            synthesis.verify_sources_gate(Store(self.store_dir), spec2["sources"])
        self.assertEqual(cx2.exception.code, "version_not_found")

    def test_rights_gate_directly_on_all_three_unverified(self):
        unv_store = self.root / "unv3"
        for row in (1, 2, 3):
            cfg = {"csv_path": self.csv_path, "row": row, "media_dirs": [], "report_path": None,
                   "subtitle_dirs": [self.sub_dir], "manifest_path": self.man_path,
                   "out_dir": unv_store, "usage_basis": "unverified"}
            local_flow.run_one(cfg, {"no_asr": True})
        vids_unv = {pid: Store(unv_store).get_current("douyin", pid)["version_id"] for pid in (T1_ID, T2_ID, T3_ID)}
        spec = self.make_spec(vids=vids_unv)
        with self.assertRaises(FlowError) as cx:
            synthesis.verify_sources_gate(Store(unv_store), spec["sources"])
        self.assertEqual(cx.exception.code, "source_rights_not_cleared_for_synthesis")

    def test_duplicate_video_id_and_duplicate_content_disguised(self):
        spec = self.make_spec()
        # Same platform ID twice
        spec["sources"][1] = dict(spec["sources"][1], platform_item_id=T1_ID, version_id=self.vids[T1_ID])
        with self.assertRaises(FlowError) as cx:
            synthesis.verify_sources_gate(Store(self.store_dir), spec["sources"])
        self.assertEqual(cx.exception.code, "duplicate_platform_item_as_multiple_sources")

        # Different ID whose content is identical modulo whitespace -> normalized duplicate
        dup_id = "7400000000000000209"
        dup_p = self.sub_dir / f"{dup_id}.txt"
        t1_raw = self.raw_map[T1_ID]
        dup_p.write_bytes(("\n\n  " + t1_raw.replace("\n", "\n\n") + "  \n").encode("utf-8"))
        csv_lines = self.csv_path.read_text(encoding="utf-8-sig").splitlines()
        csv_lines.append(f"4,{dup_id},https://www.douyin.com/video/{dup_id},dup,test,0")
        self.csv_path.write_bytes(("\n".join(csv_lines) + "\n").encode("utf-8-sig"))
        tmap = json.loads(self.man_path.read_text(encoding="utf-8"))["text_sha256"]
        tmap[dup_id] = sha256_text(dup_p.read_bytes().decode("utf-8-sig"))
        self.man_path.write_text(json.dumps({"text_sha256": tmap}), encoding="utf-8")
        rd = local_flow.run_one({"csv_path": self.csv_path, "row": 4, "media_dirs": [], "report_path": None,
                                 "subtitle_dirs": [self.sub_dir], "manifest_path": self.man_path,
                                 "out_dir": self.store_dir, "usage_basis": "own"}, {"no_asr": True})
        self.assertTrue(rd["ok"])
        spec2 = self.make_spec()
        spec2["sources"][2] = dict(spec2["sources"][2], platform_item_id=dup_id, version_id=rd["version_id"])
        with self.assertRaises(FlowError) as cx2:
            synthesis.verify_sources_gate(Store(self.store_dir), spec2["sources"])
        self.assertEqual(cx2.exception.code, "duplicate_transcript_content_disguised")

    def test_consensus_same_source_rejected_and_divergence_needs_two(self):
        spec = self.make_spec()
        spec["claims"][0]["citations"] = [
            {"source_key": "s1", "segment_id": 1, "quote": "土壤湿度"},
            {"source_key": "s1", "segment_id": 2, "quote": "九点前"},
        ]
        with self.assertRaises(FlowError) as cx:
            synthesis.build_synthesis_package(Store(self.store_dir), spec, self.root / "o")
        self.assertEqual(cx.exception.code, "consensus_needs_distinct_sources")

        spec2 = self.make_spec()
        for cl in spec2["claims"]:
            if cl["category"] == "conditional_diff":
                cl["category"] = "real_divergence"
                cl["citations"] = [{"source_key": "s1", "segment_id": 2, "quote": "九点前"}]
        with self.assertRaises(FlowError) as cx2:
            synthesis.build_synthesis_package(Store(self.store_dir), spec2, self.root / "o2")
        self.assertEqual(cx2.exception.code, "divergence_needs_two_sources")

    def test_invalid_quote_segment_and_source_rejected(self):
        for bad_cite, expected in (
            ({"source_key": "s1", "segment_id": 1, "quote": "原文里根本不存在的引句"}, "citation_quote_not_found"),
            ({"source_key": "s1", "segment_id": 999, "quote": "湿度"}, "citation_segment_not_found"),
            ({"source_key": "nope", "segment_id": 1, "quote": "湿度"}, "citation_unknown_source"),
        ):
            spec = self.make_spec()
            spec["claims"][0]["citations"][0] = bad_cite
            with self.assertRaises(FlowError) as cx:
                synthesis.build_synthesis_package(Store(self.store_dir), spec, self.root / "o_inv")
            self.assertEqual(cx.exception.code, expected)

    def test_untimed_fake_time_rejected(self):
        for extra in ({"start": 12.0}, {"time_label": "00:12"}, {"time": "12秒"}):
            spec = self.make_spec()
            spec["claims"][0]["citations"][0].update(extra)
            with self.assertRaises(FlowError) as cx:
                synthesis.build_synthesis_package(Store(self.store_dir), spec, self.root / "o_ft")
            self.assertEqual(cx.exception.code, "untimed_segment_fake_time")

    def test_timed_srt_sources_supported_and_start_checked(self):
        # Build two verified SRT sources with timestamps
        sdir = self.root / "srt_fx"
        sdir.mkdir()
        sids = ("7400000000000000301", "7400000000000000302")
        sraws = {}
        for pid, txt in ((sids[0], "视频甲首句结论"), (sids[1], "视频乙不同结论")):
            sraws[pid] = f"1\n00:00:05,000 --> 00:00:09,000\n{txt}\n\n2\n00:00:10,000 --> 00:00:12,000\n第二句补充\n"
            (sdir / f"{pid}.srt").write_bytes(sraws[pid].encode("utf-8"))
        scsv = sdir / "links.csv"
        scsv.write_bytes(("序号,aweme_id,分享链接,简介,作者,时长(秒)\n" +
                          f"1,{sids[0]},https://www.douyin.com/video/{sids[0]},a,b,12\n" +
                          f"2,{sids[1]},https://www.douyin.com/video/{sids[1]},c,d,12\n").encode("utf-8-sig"))
        sman = sdir / "manifest.json"
        sman.write_text(json.dumps({"text_sha256": {pid: sha256_text(r) for pid, r in sraws.items()}}), encoding="utf-8")
        sstore = self.root / "srt_store"
        vids = {}
        for i, pid in enumerate(sids, 1):
            r = local_flow.run_one({"csv_path": scsv, "row": i, "media_dirs": [], "report_path": None,
                                    "subtitle_dirs": [sdir], "manifest_path": sman, "out_dir": sstore,
                                    "usage_basis": "own"}, {"no_asr": True})
            self.assertTrue(r["ok"])
            vids[pid] = r["version_id"]
        spec = self.make_spec(vids=self.vids)
        spec["sources"] = [
            {"source_key": "v1", "platform": "douyin", "platform_item_id": sids[0], "version_id": vids[sids[0]], "label": "视频甲"},
            {"source_key": "v2", "platform": "douyin", "platform_item_id": sids[1], "version_id": vids[sids[1]], "label": "视频乙"},
        ]
        spec["claims"] = [
            {"id": "k1", "category": "common", "question_id": "q1", "statement": "两条视频都讲了结论",
             "citations": [{"source_key": "v1", "segment_id": 1, "quote": "视频甲首句结论"},
                           {"source_key": "v2", "segment_id": 1, "quote": "视频乙不同结论"}]}
        ]
        spec["direct_answer_claim_ids"] = ["k1"]
        res = synthesis.build_synthesis_package(Store(sstore), spec, self.root / "out_timed")
        h = Path(res["index_html"]).read_text(encoding="utf-8")
        self.assertIn("00:05", h, "有时间轴材料正常显示时间标签")

        # Wrong explicit start mismatch rejected
        spec["claims"][0]["citations"][0]["start"] = 3.5
        with self.assertRaises(FlowError) as cx:
            synthesis.build_synthesis_package(Store(sstore), spec, self.root / "out_timed2")
        self.assertEqual(cx.exception.code, "citation_start_mismatch")

    def test_wrong_version_and_cross_item_version_rejected(self):
        spec = self.make_spec()
        spec["sources"][0]["version_id"] = "vffffffffffffffff"
        with self.assertRaises(FlowError) as cx:
            synthesis.build_synthesis_package(Store(self.store_dir), spec, self.root / "o_w")
        self.assertEqual(cx.exception.code, "version_not_found")

        # Version of item 2 pasted under item 1
        spec2 = self.make_spec()
        spec2["sources"][0]["version_id"] = self.vids[T2_ID]
        with self.assertRaises(FlowError):
            synthesis.build_synthesis_package(Store(self.store_dir), spec2, self.root / "o_w2")

    def test_integrity_corruption_blocks_gate(self):
        vdir = Store(self.store_dir).version_dir("douyin", T1_ID, self.vids[T1_ID])
        tpath = vdir / "transcript.json"
        tr = json.loads(tpath.read_text(encoding="utf-8"))
        tr["segments"][0]["text"] = "被篡改的字幕段落"
        tpath.write_text(json.dumps(tr, ensure_ascii=False), encoding="utf-8")
        spec = self.make_spec()
        with self.assertRaises(FlowError) as cx:
            synthesis.build_synthesis_package(Store(self.store_dir), spec, self.root / "o_cor")
        self.assertEqual(cx.exception.code, "source_transcript_integrity_failed")

    def test_stale_citations_after_new_version_and_raw_change(self):
        spec = self.make_spec()
        out = self.root / "out_stale"
        res = synthesis.build_synthesis_package(Store(self.store_dir), spec, out)
        manifest = json.loads(Path(res["manifest"]).read_text(encoding="utf-8"))
        store = Store(self.store_dir)
        chk = synthesis.assert_citations_fresh(store, manifest, require_current=True)
        self.assertTrue(chk["ok"])

        # Produce a new verified current version for T1 with changed text and updated manifest
        p1 = self.sub_dir / f"{T1_ID}.txt"
        new_lines = list(self.texts[T1_ID])
        new_lines[0] = "甲更正：先测土壤湿度十次再浇水"
        p1.write_bytes(("\n".join(new_lines) + "\n").encode("utf-8"))
        raw_new = p1.read_bytes().decode("utf-8-sig")
        tmap = json.loads(self.man_path.read_text(encoding="utf-8"))["text_sha256"]
        tmap[T1_ID] = sha256_text(raw_new)
        self.man_path.write_text(json.dumps({"text_sha256": tmap}), encoding="utf-8")
        r_new = local_flow.run_one({"csv_path": self.csv_path, "row": 1, "media_dirs": [], "report_path": None,
                                    "subtitle_dirs": [self.sub_dir], "manifest_path": self.man_path,
                                    "out_dir": self.store_dir, "usage_basis": "own"}, {"no_asr": True})
        self.assertTrue(r_new["ok"])
        self.assertNotEqual(r_new["version_id"], self.vids[T1_ID])
        with self.assertRaises(FlowError) as cx:
            synthesis.assert_citations_fresh(store, manifest, require_current=True)
        self.assertEqual(cx.exception.code, "stale_citation_source_version")

        # Also raw file altered under pinned version directory -> caught
        vdir_old = store.version_dir("douyin", T1_ID, self.vids[T1_ID])
        tj = json.loads((vdir_old / "transcript.json").read_text(encoding="utf-8"))
        tj["raw"] = "完全不同的原文"
        (vdir_old / "transcript.json").write_text(json.dumps(tj, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(FlowError) as cx2:
            synthesis.assert_citations_fresh(store, manifest, require_current=False)
        self.assertEqual(cx2.exception.code, "stale_citation_source_version")

    def test_unanswered_unique_numeric_rules(self):
        # Unanswered with citations -> rejected
        spec = self.make_spec()
        for cl in spec["claims"]:
            if cl["category"] == "unanswered":
                cl["citations"] = [{"source_key": "s1", "segment_id": 1, "quote": "浇水"}]
        with self.assertRaises(FlowError) as c1:
            synthesis.build_synthesis_package(Store(self.store_dir), spec, self.root / "o_u")
        self.assertEqual(c1.exception.code, "unanswered_cannot_cite_as_answer")

        # Unique citing other source -> rejected
        spec2 = self.make_spec()
        for cl in spec2["claims"]:
            if cl["category"] == "unique":
                cl["citations"] = [{"source_key": "s2", "segment_id": 3, "quote": "陶盆"}]
        with self.assertRaises(FlowError) as c2:
            synthesis.build_synthesis_package(Store(self.store_dir), spec2, self.root / "o_un")
        self.assertEqual(c2.exception.code, "unique_citations_not_single_source")

        # Numeric missing unit -> rejected
        spec3 = self.make_spec()
        for cl in spec3["claims"]:
            if cl["category"] == "numeric_scope":
                cl["numeric"]["unit"] = ""
        with self.assertRaises(FlowError) as c3:
            synthesis.build_synthesis_package(Store(self.store_dir), spec3, self.root / "o_num")
        self.assertEqual(c3.exception.code, "numeric_missing_unit_scope")

    def test_compare_length_ratios_reported_and_disclaimer_present(self):
        ab = {
            "a_items": [{"source_key": "s1", "heading": "A", "paragraphs": [{"text": "摘要甲" * 30, "citations": []}]}],
            "b_text": "基线正文" * 40,
        }
        spec = self.make_spec()
        res = synthesis.build_synthesis_package(Store(self.store_dir), spec, self.root / "o_cmp", ab_bundle=ab)
        self.assertTrue(Path(res["markdown"]).is_file())
        cmp_html = (self.root / "o_cmp/compare.html").read_text(encoding="utf-8")
        self.assertIn("不得用字数推算节约时间比例", cmp_html)


    def test_round3_demo_replay_script_runs_cleanly(self):
        import subprocess, sys
        repo_root = Path(__file__).resolve().parents[1]
        out_dir = self.root / "demo_replay"
        cp = subprocess.run([sys.executable, str(repo_root / "scripts/run_round3_demo.py"), "--out", str(out_dir)],
                            cwd=str(self.root), capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(cp.returncode, 0, cp.stderr)
        summ = json.loads((out_dir / "重放汇总.json").read_text(encoding="utf-8"))
        self.assertTrue(summ["ok"] and summ["freshness_check"]["ok"])
        self.assertEqual(summ["asr_calls_total"], 0)
        self.assertTrue((out_dir / "index.html").is_file())
        self.assertTrue((out_dir / "compare.html").is_file())


if __name__ == "__main__":
    unittest.main()
