"""Round-3 targeted fix regression tests (pure stdlib, offline, synthetic fixtures only).

Never deletes or weakens prior tests; covers:
1. Default build rejects stale (non-current) sources before writing any files.
2. Explicit allow_historical mode labels snapshots clearly and never auto-rebinds version_id.
3. Citation freshness vs current usage rights separated; comprehensive check & CLI exit codes.
4. Demo entry refuses to silently map old claims onto changed input text.
5. Unified reader-facing character count (includes numeric/condition/unanswered fields)
   verified independently from rendered HTML via data-rfield, plus demo A/B/C parity.
6. Frozen A/B prompts/outputs and original v1 claims JSON hashes preserved; v2 semantics & independence.
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from app import local_flow, synthesis
from app.ingest import Store
from app.local_flow import run_one
from app.provenance import FlowError

REPO = Path(__file__).resolve().parents[1]
FIX = REPO / "examples/round3_synthetic"
PIDS = ["7300000000000000101", "7300000000000000102", "7300000000000000103"]


def clean_env():
    import os
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


class Round3FixBase(unittest.TestCase):
    def setUp(self):
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_obj.cleanup)
        self.root = Path(self.tmp_obj.name)
        self.store_dir = self.root / "store"
        self.spec_v1 = json.loads((FIX / "synthesis_claims.json").read_text("utf-8"))
        self.spec_v2 = json.loads((FIX / "synthesis_claims_v2.json").read_text("utf-8"))
        for row in (1, 2, 3):
            cfg = {"csv_path": FIX / "links.csv", "row": row, "media_dirs": [], "report_path": None,
                   "subtitle_dirs": [FIX / "subtitles"], "manifest_path": FIX / "manifest.json",
                   "out_dir": self.store_dir, "usage_basis": "own", "visual_dependent": "否",
                   "asr_params": {"beam_size": 5}}
            r = local_flow.run_one(cfg, {"no_asr": True})
            self.assertTrue(r["ok"] and r["source_verified"], r)

    def bump_s3_version(self):
        """Import modified text for row 3 exactly like reviewer probe (text_path + confirm_source)."""
        s = FIX / "subtitles"
        pid = PIDS[2]
        new = self.root / f"{pid}.txt"
        new.write_text((s / f"{pid}.txt").read_text("utf-8") + "\n新增一段，复核旧版。\n", encoding="utf-8")
        cfg = dict(csv_path=FIX / "links.csv", row=3, out_dir=self.store_dir, media_dirs=[], subtitle_dirs=[],
                   text_path=new, usage_basis="own", auto_manifest=False, report_path=FIX / "report.json")
        r = run_one(cfg, {"no_asr": True, "confirm_source": True})
        self.assertEqual("ready", r["status"])
        return r["version_id"]


class TestFreshnessAndHistoricalGates(Round3FixBase):
    def test_01_default_build_rejects_stale_and_writes_nothing(self):
        old_vid = self.spec_v2["sources"][2]["version_id"]
        new_vid = self.bump_s3_version()
        self.assertNotEqual(old_vid, new_vid)
        out = self.root / "stale_default_out"
        with self.assertRaises(FlowError) as err:
            synthesis.build_synthesis_package(Store(self.store_dir), self.spec_v2, out)
        self.assertEqual(err.exception.code, "stale_citation_source_version")
        self.assertFalse((out / "index.html").exists())
        self.assertFalse(out.exists(), "预检失败时不应创建输出目录")

        # Also legacy explicit require_current_version=False still cannot silently build ordinary output
        out2 = self.root / "stale_legacy_flag_out"
        with self.assertRaises(FlowError) as err2:
            synthesis.build_synthesis_package(Store(self.store_dir), self.spec_v2, out2, require_current_version=False)
        self.assertEqual(err2.exception.code, "stale_citation_source_version")

    def test_02_allow_historical_labels_snapshot_and_never_rebinds(self):
        old_vid = self.spec_v2["sources"][2]["version_id"]
        new_vid = self.bump_s3_version()
        spec_copy = json.loads(json.dumps(self.spec_v2))
        out = self.root / "hist_out"
        res = synthesis.build_synthesis_package(Store(self.store_dir), spec_copy, out, allow_historical=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["snapshot_mode"], "historical")
        # Input spec version_id untouched (no auto-rebind)
        self.assertEqual(spec_copy["sources"][2]["version_id"], old_vid)
        mani = json.loads(Path(res["manifest"]).read_text("utf-8"))
        self.assertEqual(mani["bound_sources"][2]["version_id"], old_vid)
        h = Path(res["index_html"]).read_text("utf-8")
        self.assertIn("历史版本快照", h)
        self.assertIn(old_vid, h)
        self.assertIn(new_vid, h)
        self.assertIn("不自动换绑", h)
        # Freshness against historical snapshot passes with require_current=False, fails with True
        st = Store(self.store_dir)
        self.assertTrue(synthesis.assert_citations_fresh(st, mani, require_current=False)["citation_matches"])
        with self.assertRaises(FlowError):
            synthesis.assert_citations_fresh(st, mani, require_current=True)
        # Snapshot eligibility respects historical flag for citation part and notices rights
        rep_hist = synthesis.evaluate_synthesis_snapshot(st, mani, require_current=False)
        self.assertTrue(rep_hist["引用匹配核验_citation_freshness"]["ok"])
        self.assertTrue(rep_hist["can_continue_use"])

    def test_03_citation_match_vs_usage_clearance_and_cli(self):
        res = synthesis.build_synthesis_package(Store(self.store_dir), self.spec_v2, self.root / "ok_demo")
        mani = json.loads(Path(res["manifest"]).read_text("utf-8"))
        st = Store(self.store_dir)
        cli = REPO / "scripts/check_synthesis.py"

        # Baseline CLI passes
        p0 = subprocess.run([sys.executable, str(cli), "--store", str(self.store_dir), "--manifest", res["manifest"]],
                            capture_output=True, text=True, encoding="utf-8", env=clean_env())
        self.assertEqual(p0.returncode, 0, p0.stdout + p0.stderr)

        # Change current content usage basis to unverified (text & version unchanged)
        st.save_presentation("douyin", PIDS[0], dict(st.load_presentation("douyin", PIDS[0]) or {},
                             usage_basis="unverified", content_rights={"usage_basis": "unverified"}))

        # Citation match function alone still matches content, but explicitly says it did NOT check usage
        f = synthesis.assert_citations_fresh(st, mani, require_current=True)
        self.assertTrue(f["ok"] and f["citation_matches"])
        self.assertFalse(f["usage_basis_checked"])
        self.assertIsNone(f["can_continue_use"])

        # Comprehensive report separates both and refuses continuation
        rep = synthesis.evaluate_synthesis_snapshot(st, mani, require_current=True)
        self.assertTrue(rep["引用匹配核验_citation_freshness"]["ok"])
        self.assertFalse(rep["使用依据核验_usage_clearance"]["ok"])
        self.assertFalse(rep["can_continue_use"])
        self.assertIn("不承诺自动撤回", rep["snapshot_notice"])

        # Default build refuses unverified usage basis
        with self.assertRaises(FlowError) as ce:
            synthesis.build_synthesis_package(st, self.spec_v2, self.root / "rights_fail_out")
        self.assertEqual(ce.exception.code, "source_rights_not_cleared_for_synthesis")
        self.assertFalse((self.root / "rights_fail_out/index.html").exists())

        # CLI exits non-zero
        p1 = subprocess.run([sys.executable, str(cli), "--store", str(self.store_dir), "--manifest", res["manifest"]],
                            capture_output=True, text=True, encoding="utf-8", env=clean_env())
        self.assertEqual(p1.returncode, 1, p1.stdout + p1.stderr)
        self.assertIn("引用仍匹配", p1.stdout)

    def test_04_demo_script_refuses_auto_rebind_on_changed_input(self):
        fx_copy = self.root / "fx_modified"
        shutil.copytree(FIX, fx_copy)
        sub = fx_copy / "subtitles" / f"{PIDS[2]}.txt"
        raw = sub.read_bytes().decode("utf-8-sig") + "\n补充一段改变原稿内容的新段落。\n"
        sub.write_bytes(raw.encode("utf-8"))
        from app.provenance import sha256_text
        mpath = fx_copy / "manifest.json"
        m = json.loads(mpath.read_text("utf-8"))
        m["text_sha256"][PIDS[2]] = sha256_text(raw)
        mpath.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")

        out2 = self.root / "demo_changed_input_out"
        cp = subprocess.run([sys.executable, str(REPO / "scripts/run_round3_demo.py"), "--out", str(out2),
                             "--fixture-dir", str(fx_copy)],
                            capture_output=True, text=True, encoding="utf-8", env=clean_env(), cwd=str(self.root))
        self.assertEqual(cp.returncode, 3, cp.stdout + cp.stderr)
        self.assertIn("demo_input_changed_claims_not_auto_rebound", cp.stdout)
        self.assertFalse((out2 / "index.html").exists(), "输入变更且未确认新主张时不得生成新 index.html")


class TestCharCountingAndV2Content(Round3FixBase):
    def test_05_all_reader_fields_counted_and_html_independent_recount(self):
        spec = self.spec_v2
        res = synthesis.build_synthesis_package(Store(self.store_dir), spec, self.root / "count_ok")
        h = Path(res["index_html"]).read_text("utf-8")
        c_info = synthesis.compute_reader_char_counts(spec)
        self.assertEqual(res["c_main_reader_chars"], c_info["main_reader_chars"])
        self.assertEqual(synthesis.count_html_reader_chars(h)["html_reader_chars"], c_info["main_reader_chars"])
        # Numeric fields + unanswered fields explicitly included in total
        nm_sum = 0
        for cl in spec["claims"]:
            for k in ("value", "unit", "scope", "condition"):
                nm_sum += len((cl.get("numeric") or {}).get(k, "").strip())
            nm_sum += len((cl.get("why_unanswered") or "").strip()) + len((cl.get("needed_evidence") or "").strip())
        self.assertEqual(c_info["main_reader_chars"],
                         len(spec["direct_answer"].strip()) + sum(len(c["statement"].strip()) for c in spec["claims"]) + nm_sum)
        self.assertTrue(c_info["included_items"] and c_info["excluded_items"])

        # Generic spec with detail + condition_label also counted, changing them changes HTML count by exact delta
        # Build a small custom citation-safe spec directly from the store's verified segments
        st = Store(self.store_dir)
        tr1 = json.loads((st.version_dir("douyin", PIDS[0], st.get_current("douyin", PIDS[0])["version_id"]) / "transcript.json").read_text("utf-8"))
        tr2 = json.loads((st.version_dir("douyin", PIDS[1], st.get_current("douyin", PIDS[1])["version_id"]) / "transcript.json").read_text("utf-8"))
        q1 = tr1["segments"][0]["text"][:10]
        q2 = tr2["segments"][0]["text"][:10]
        base_claim = {"id": "k1", "category": "common", "question_id": "q1", "statement": "两家都谈测试话题",
                      "detail": "补充细节四个字", "condition_label": "条件甲乙",
                      "citations": [{"source_key": "a", "segment_id": 1, "quote": q1},
                                    {"source_key": "b", "segment_id": 1, "quote": q2}]}
        s_custom = {
            "topic_question": "测试主题", "direct_answer": "直接答十个字符呀", "direct_answer_claim_ids": ["k1"],
            "questions": [{"id": "q1", "title": "标题不计"}],
            "sources": [{"source_key": "a", "platform_item_id": PIDS[0], "version_id": tr1["version_id"]},
                        {"source_key": "b", "platform_item_id": PIDS[1], "version_id": tr2["version_id"]}],
            "claims": [base_claim, {"id": "u1", "category": "unanswered", "question_id": "q1",
                                    "statement": "未知问题", "why_unanswered": "原因十个字左右呀", "needed_evidence": "证据三个", "citations": []}],
        }
        o1 = synthesis.build_synthesis_package(st, s_custom, self.root / "c1")
        cnt1 = o1["c_main_reader_chars"]
        self.assertEqual(cnt1, synthesis.count_html_reader_chars(Path(o1["index_html"]).read_text("utf-8"))["html_reader_chars"])
        # Expected manual sum
        expect1 = len("直接答十个字符呀") + len("两家都谈测试话题") + len("补充细节四个字") + len("条件甲乙") + len("未知问题") + len("原因十个字左右呀") + len("证据三个")
        self.assertEqual(cnt1, expect1)
        s_custom["claims"][0]["numeric"] = {}  # non-numeric category detail edits:
        s_custom["claims"][0]["condition_label"] = "条件甲乙丙丁新增"
        o2 = synthesis.build_synthesis_package(st, s_custom, self.root / "c2")
        self.assertEqual(o2["c_main_reader_chars"] - cnt1, len("条件甲乙丙丁新增") - len("条件甲乙"))
        self.assertEqual(o2["c_main_reader_chars"], synthesis.count_html_reader_chars(Path(o2["index_html"]).read_text("utf-8"))["html_reader_chars"])

    def test_06_demo_build_ab_parity_hashes_and_archive(self):
        out = self.root / "demo_main"
        cp = subprocess.run([sys.executable, str(REPO / "scripts/run_round3_demo.py"), "--out", str(out)],
                            capture_output=True, text=True, encoding="utf-8", env=clean_env(), cwd=str(self.root))
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
        summ = json.loads((out / "重放汇总.json").read_text("utf-8"))
        self.assertTrue(summ["ok"] and summ["freshness_check"]["ok"] and summ["comprehensive_check_can_continue_use"])
        # A=1087 B=1193 unchanged
        self.assertEqual(summ["a_prose_chars"], 1087)
        self.assertEqual(summ["b_prose_chars"], 1193)
        c_n = summ["c_main_reader_chars"]
        self.assertAlmostEqual(c_n / 1087, 1.0, delta=0.05)
        self.assertAlmostEqual(c_n / 1193, 1.0, delta=0.05)
        self.assertIn(f"= {c_n} 字", (out / "compare.html").read_text("utf-8"))
        self.assertEqual(summ["c_prose_chars"], c_n)

        # Frozen A/B files hash equality with original round-3 zip baseline
        import hashlib, zipfile
        expected_sha = {
            "A_提示词.txt": "3c9c2f43720b87df3dcfaad1ffa62132c2bfabd4bdebaada698e6daef51a6db9",
            "B_提示词.txt": "301a7e2a381bccf9e3723f0e9cbd44bbe7aca2b42992f9ad2370ab314181bf54",
            "A_原始输出.md": "65f68f3298434a80bf2ee7ec4ef600e3cfce243665c2f6ed0a1db47a276ea36a",
            "B_原始输出.md": "42a7d5830468ded2a93bb5ea9dff30d5a92197827041fbd590781c19ae4d069e",
        }
        for fn, exp in expected_sha.items():
            self.assertEqual(hashlib.sha256((FIX / "ab_prompts" / fn).read_bytes()).hexdigest(), exp)

        # a_items & b_text identical to v1 bundle; original v1 spec untouched hash
        ab_old = json.loads((FIX / "historical_v1/ab_bundle_v1.json").read_text("utf-8"))
        ab_new = json.loads((FIX / "ab_prompts/ab_bundle.json").read_text("utf-8"))
        self.assertEqual(ab_old["a_items"], ab_new["a_items"])
        self.assertEqual(ab_old["b_text"], ab_new["b_text"])
        hv_meta = json.loads((FIX / "historical_v1/原始文件SHA256.json").read_text("utf-8"))
        self.assertEqual(hashlib.sha256((FIX / "synthesis_claims.json").read_bytes()).hexdigest(), hv_meta["synthesis_claims.json"])
        # Archived v1 index byte-identical to archived source
        self.assertEqual(hashlib.sha256((out / "历史版本_C初版/index.html").read_bytes()).hexdigest(), hv_meta["C_初版_index.html"])
        self.assertTrue((out / "历史版本_C初版/sources/s1/reader.html").is_file())

        # Replay determinism for main four deliverables
        out_r = self.root / "demo_main_replay"
        cp2 = subprocess.run([sys.executable, str(REPO / "scripts/run_round3_demo.py"), "--out", str(out_r)],
                             capture_output=True, text=True, encoding="utf-8", env=clean_env(), cwd=str(self.root))
        self.assertEqual(cp2.returncode, 0)
        for rel in ("index.html", "compare.html", "C_跨视频整合.md", "证据表.csv"):
            self.assertEqual((out / rel).read_bytes(), (out_r / rel).read_bytes(), f"non-deterministic {rel}")

    def test_07_v2_semantic_rules_and_independent_of_demo_sample(self):
        spec = self.spec_v2
        all_prose = spec["direct_answer"] + "".join(c["statement"] for c in spec["claims"])
        self.assertNotIn("他", all_prose)
        self.assertNotIn("她", all_prose)
        self.assertNotIn("混合陌生", all_prose)
        self.assertNotIn("消化不完", all_prose)

        # Reviewer's sample article distinctive sentences NOT copied
        sample_sentences = ["今天先别打开收藏夹", "只需要选出值得细看的内容", "别用讲稿中的数字选赢家",
                            "留下哪一条笔记", "留下这三样够不够", "想想你希望半小时后能做什么"]
        for s in sample_sentences:
            self.assertNotIn(s, all_prose)

        by_id = {c["id"]: c for c in spec["claims"]}
        # Uncommon copying habits assigned ONLY to 甲, conditions/notes ONLY 甲乙, same-topic ONLY 甲丙
        self.assertEqual(by_id["v2_notes_jia"]["unique_to"], "s1")
        self.assertEqual({c["source_key"] for c in by_id["v2_notes_common"]["citations"]}, {"s1", "s2"})
        self.assertEqual({c["source_key"] for c in by_id["v2_focus"]["citations"]}, {"s1", "s3"})
        # Only 甲 explicitly opposes sequential list browsing (reviewer attribution rule)
        self.assertIn("反对按收藏顺序刷的是甲", by_id["v2_problem"]["statement"])
        self.assertNotIn("都主张先定具体问题再挑片，不顺", by_id["v2_problem"]["statement"])
        # Speed schemes separated per source, no cross-30s+5min stitching
        self.assertEqual({c["source_key"] for c in by_id["v2_q2_screen"]["citations"]}, {"s1"})
        self.assertEqual({c["source_key"] for c in by_id["v2_q2_learn"]["citations"]}, {"s2"})
        self.assertEqual({c["source_key"] for c in by_id["v2_q2_density"]["citations"]}, {"s3"})
        # Editor budget inference cites 甲 seg6, states 35 min & unverified
        eb = by_id["v2_edit_budget"]
        self.assertEqual(eb["category"], "editor_inference")
        self.assertEqual([(c["source_key"], c["segment_id"]) for c in eb["citations"]], [("s1", 6)])
        self.assertIn("35 分钟", eb["statement"])
        self.assertIn("未经三份原稿验证", eb["statement"])
        # Unanswered has no citations; numeric non-binding note present
        self.assertEqual(by_id["v2_edge_unans"]["citations"], [])
        self.assertIn("未显式绑定", by_id["v2_n3"]["numeric"]["condition"])

        # Direct answer claims cover all three numeric sources for incomparability statement
        self.assertIn("不能互比", spec["direct_answer"])
        da_ids = spec["direct_answer_claim_ids"]
        for nid in ("v2_n1", "v2_n2", "v2_n3"):
            self.assertIn(nid, da_ids)

        out = self.root / "sem_check"
        synthesis.build_synthesis_package(Store(self.store_dir), spec, out)
        h = (out / "index.html").read_text("utf-8")
        # In the 开头依据 block specifically, verify s1 seg3, s2 seg6, s3 seg5 all linked
        lead_block = h.split('class="lead-p"')[1].split('</section>')[0]
        self.assertIn('data-source="s1" data-seg="3"', lead_block)
        self.assertIn('data-source="s2" data-seg="6"', lead_block)
        self.assertIn('data-source="s3" data-seg="5"', lead_block)
        # Appendix details collapsed by default (no open attribute on appendix)
        self.assertIn('<details class="appx" id="evidence">', h)


if __name__ == "__main__":
    unittest.main()
