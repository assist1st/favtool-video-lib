"""Round 3 offline replay entry (Round-3 fix, pure stdlib, zero network, zero model).

Default builds the revised independent claims data (`synthesis_claims_v2.json`) and
frozen A/B raw outputs, while archiving the untouched Round-3 v1 C pages alongside.

Anti-silent-rebind guarantee: this script NEVER overwrites a spec's version_id to match
changed input text. If input .txt files change and produce a different current version_id
than the claims were authored/verified against, the script refuses by default.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import local_flow
from app.ingest import Store
from app.synthesis import (
    build_synthesis_package, assert_citations_fresh, evaluate_synthesis_snapshot,
)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="第 3 轮合成材料跨视频整合离线重放（默认生成修订版 C 并保留初版存档）")
    ap.add_argument("--out", type=Path, required=True, help="输出目录（新阅读页 index.html 在其中）")
    ap.add_argument("--claims", type=Path, default=None,
                    help="独立主张数据 JSON（默认 examples/round3_synthetic/synthesis_claims_v2.json）；不自动改绑其中 version_id")
    ap.add_argument("--fixture-dir", type=Path, default=None,
                    help="自定义输入材料目录（默认包内 examples/round3_synthetic；用于测试改动输入后的防自动换绑）")
    a = ap.parse_args(argv)

    out = a.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    fix = (a.fixture_dir.resolve() if a.fixture_dir else (ROOT / "examples/round3_synthetic"))

    claims_path = a.claims.resolve() if a.claims else (fix / "synthesis_claims_v2.json")
    if not claims_path.is_file():
        print(json.dumps({"ok": False, "code": "claims_file_missing", "claims_path": str(claims_path)}, ensure_ascii=False))
        return 3
    spec = json.loads(claims_path.read_text(encoding="utf-8"))

    t_ing0 = time.perf_counter()
    store_dir = out / "_store"
    if store_dir.exists():
        shutil.rmtree(store_dir)
    ingest = []
    for row in (1, 2, 3):
        cfg = {
            "csv_path": fix / "links.csv", "row": row,
            "media_dirs": [], "report_path": None, "subtitle_dirs": [fix / "subtitles"],
            "manifest_path": fix / "manifest.json", "model_dir": None, "ffmpeg": "ffmpeg",
            "out_dir": store_dir, "usage_basis": "own",
            "usage_note": "执行者原创合成文本（CC0 1.0），非真实第三方作品；纯文本无配套视频。",
            "declared_by": "round3_executor_original_author", "duration_tolerance_sec": 1.5,
            "visual_dependent": "否", "visual_note": "纯文字合成讲稿，无视觉画面依赖",
            "asr_params": {"beam_size": 5},
        }
        r = local_flow.run_one(cfg, {"no_asr": True})
        if not (r.get("ok") and r.get("source_verified")):
            print(json.dumps({"ok": False, "stage": "ingest", "row": row, "result": r}, ensure_ascii=False, indent=2))
            return 2
        ingest.append(r)
    ingest_elapsed = round(time.perf_counter() - t_ing0, 4)

    store = Store(store_dir)
    # NEVER auto-overwrite s["version_id"]. If fresh import produced a different version than the
    # claims were verified against (i.e. source text changed), refuse to map old claims onto new text.
    mismatches = []
    for s in spec["sources"]:
        pid = str(s["platform_item_id"])
        cur = store.get_current("douyin", pid)
        cur_vid = (cur or {}).get("version_id")
        if s.get("version_id") != cur_vid:
            mismatches.append({"source_key": s.get("source_key"), "platform_item_id": pid,
                               "claims_pinned_version": s.get("version_id"), "imported_current_version": cur_vid})
    if mismatches:
        msg = {
            "ok": False, "code": "demo_input_changed_claims_not_auto_rebound",
            "message": "输入原稿已变化并导入为新当前版本，演示入口拒绝把旧主张未经确认自动套到新文本上；请显式提供基于新文本重新核对过的 --claims 文件。",
            "mismatches": mismatches,
        }
        print(json.dumps(msg, ensure_ascii=False, indent=2))
        return 3

    ab_bundle = json.loads((fix / "ab_prompts/ab_bundle.json").read_text(encoding="utf-8"))
    res = build_synthesis_package(store, spec, out, ab_bundle=ab_bundle)
    manifest = json.loads(Path(res["manifest"]).read_text(encoding="utf-8"))
    fresh_chk = assert_citations_fresh(store, manifest, require_current=True)
    comp_chk = evaluate_synthesis_snapshot(store, manifest, require_current=True)
    (out / "综合检查报告.json").write_text(json.dumps(comp_chk, ensure_ascii=False, indent=2), encoding="utf-8")

    # Copy prompt/raw/provenance records next to pages for full transparency (byte-identical frozen)
    rec_dir = out / "ab_记录"
    rec_dir.mkdir(exist_ok=True)
    for rel in ("ab_prompts/A_提示词.txt", "ab_prompts/B_提示词.txt", "ab_prompts/A_原始输出.md", "ab_prompts/B_原始输出.md",
                "ab_prompts/输入原稿_带段落号.txt", "核对基准_预登记.json"):
        src = fix / rel
        if src.is_file():
            shutil.copyfile(src, rec_dir / src.name)

    # Preserve claims data & revision provenance snapshot
    pdata = out / "主张数据记录"
    pdata.mkdir(exist_ok=True)
    shutil.copyfile(claims_path, pdata / claims_path.name)
    if (fix / "synthesis_claims.json").is_file():
        shutil.copyfile(fix / "synthesis_claims.json", pdata / "synthesis_claims_v1_原始保留.json")

    # Export verbatim original .txt source copies alongside package (CC0 original)
    orig_txt_dir = out / "原稿TXT副本"
    orig_txt_dir.mkdir(exist_ok=True)
    for f in (fix / "subtitles").glob("*.txt"):
        shutil.copyfile(f, orig_txt_dir / f.name)
    shutil.copyfile(fix / "manifest.json", orig_txt_dir / "manifest.json")

    # Self-contained clickable archive of untouched Round-3 initial C page (verbatim bytes from historical_v1)
    hv = fix / "historical_v1"
    arc = out / "历史版本_C初版"
    if arc.exists():
        shutil.rmtree(arc)
    arc.mkdir(parents=True, exist_ok=True)
    if (hv / "C_初版_index.html").is_file():
        shutil.copyfile(hv / "C_初版_index.html", arc / "index.html")
        shutil.copyfile(hv / "C_初版_compare.html", arc / "compare.html")
        shutil.copyfile(hv / "C_初版_跨视频整合.md", arc / "C_跨视频整合.md")
        if (hv / "C_初版_证据表.csv").is_file():
            shutil.copyfile(hv / "C_初版_证据表.csv", arc / "证据表.csv")
        # Copy sources readers so relative source links & back links inside archive work unchanged
        if (out / "sources").is_dir():
            shutil.copytree(out / "sources", arc / "sources")
        shutil.copyfile(hv / "原始文件SHA256.json", arc / "初版SHA256记录.json")
        (arc / "只读存档说明.txt").write_text(
            "本目录为第 3 轮首次交付 C 初版的原样存档（HTML/MD/CSV 字节未改动），仅作历史对照与修订溯源，不代表最新结论。返回新版请打开上级目录 index.html。\n",
            encoding="utf-8",
        )

    summary = {
        "ok": True, "demo_kind": "synthetic_controlled_demo_not_real_video_validation",
        "claims_file_used": claims_path.name, "revision": spec.get("revision", "v1_or_custom"),
        "ingest_system_elapsed_sec": ingest_elapsed,
        "c_build_system_elapsed_sec": res["build_system_elapsed_sec"],
        "asr_calls_total": sum(x.get("asr_calls_this_run", 0) for x in ingest),
        "external_paid_api_calls": 0, "network_requests_made": 0,
        "freshness_check": fresh_chk,
        "comprehensive_check_can_continue_use": comp_chk["can_continue_use"],
        "snapshot_notice": manifest["snapshot_notice"],
        "citations_count": res["citations_count"], "claims_count": res["claims_count"],
        "c_prose_chars": res["c_prose_chars"], "c_main_reader_chars": res["c_main_reader_chars"],
        "a_prose_chars": res["a_prose_chars"], "b_prose_chars": res["b_prose_chars"],
        "length_ratios_to_c": res["length_ratios_to_c"], "c_ratios_to_ab": res["c_ratios_to_ab"],
        "reader_char_counting": res["reader_char_counting"],
        "version_ids": [s["version_id"] for s in spec["sources"]],
        "index_html": "index.html", "compare_html": "compare.html",
        "archive_v1_index": "历史版本_C初版/index.html",
        "replay_boundary_note": "C 修订版页/导出由本地程序从独立主张 JSON 实时生成；A/B 文案为冻结提示词产出原样排版未改，重放未重新调用模型；C 经额外一轮定向修订，未做盲测。",
    }
    (out / "重放汇总.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
