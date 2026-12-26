"""Zero-dependency offline replay on synthetic fixtures (no private data, no network, no media).

Run from project root after extracting the source package:
    python scripts/replay_example.py --out ./replay_out

Produces real immutable transcript versions (via trusted SRT and untimed TXT subtitle paths),
reader pages, a human-written structured sample note (clearly labelled), and a cache-hit proof.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import local_flow  # noqa: E402
from app.ingest import Store  # noqa: E402

FIXTURES = Path(__file__).resolve().parent.parent / "examples" / "synthetic"


def main() -> int:
    ap = argparse.ArgumentParser(description="纯标准库合成夹具离线重放（不含私人数据/媒体/模型）")
    ap.add_argument("--out", type=Path, default=None, help="输出目录（默认新建临时目录并打印路径）")
    args = ap.parse_args()
    out_base = Path(args.out).resolve() if args.out else Path(tempfile.mkdtemp(prefix="favtool-r2-demo-"))
    out_base.mkdir(parents=True, exist_ok=True)

    store_root = out_base / "store"
    base_cfg = {
        "media_dirs": [out_base / "no_media_dir"],  # deliberately empty: subtitle-only flow works offline
        "report_path": FIXTURES / "report.json",
        "subtitle_dirs": [FIXTURES / "subtitles"],
        "model_dir": None, "ffmpeg": "ffmpeg", "out_dir": store_root,
        "usage_basis": "own", "usage_note": "合成示例文本：本项目原创并发布于 MIT/CC0 示例夹具，无第三方作品权利。",
        "declared_by": "replay_example", "duration_tolerance_sec": 1.5,
        "visual_dependent": "否", "visual_note": "纯文本示例",
        "asr_params": {"beam_size": 5},
    }
    results = {}
    # Row 1: trusted SRT, own basis
    r1 = local_flow.run_one(dict(base_cfg, csv_path=FIXTURES / "links.csv", row=1), {"kind": "author"})
    results["row1_srt"] = r1
    assert r1["ok"] and r1["method"] == "subtitle_srt" and r1["asr_calls_this_run"] == 0, r1

    # Repeat row 1 -> proves cache hit with zero new transcriber calls (from run record)
    r1b = local_flow.run_one(dict(base_cfg, csv_path=FIXTURES / "links.csv", row=1), {"kind": "author"})
    results["row1_srt_repeat_cache"] = r1b
    assert r1b["cache_hit"] and r1b["asr_calls_this_run"] == 0, r1b

    # Row 2: untimed plain TXT -> paragraph numbers only
    r2 = local_flow.run_one(dict(base_cfg, csv_path=FIXTURES / "links.csv", row=2), {})
    results["row2_txt"] = r2
    assert r2["ok"] and r2["method"] == "subtitle_txt", r2

    # Row 3: no subtitle and no media -> truthful classified failure with recovery steps
    r3 = local_flow.run_one(dict(base_cfg, csv_path=FIXTURES / "links.csv", row=3), {})
    results["row3_missing"] = r3
    assert not r3["ok"] and r3["error"]["code"] == "media_file_missing", r3

    # Attach human-written structured sample note (independent JSON data, not template-hardcoded)
    note_src = FIXTURES / "sample_note.json"
    note_data = json.loads(note_src.read_text(encoding="utf-8"))
    note_data["transcript_version_id"] = r1["version_id"]
    Store(store_root).attach_note("douyin", r1["platform_item_id"], r1["version_id"], note_data)

    # Extra trust demo (synthetic manifest): non-ID filename SRT -> pending quarantine -> manifest upgrade.
    custom_srt = out_base / "custom_notes.srt"
    custom_srt.write_bytes((FIXTURES / "subtitles" / "7100000000000000001.srt").read_bytes())
    r_custom_pend = local_flow.run_one(dict(base_cfg, csv_path=FIXTURES / "links.csv", row=1,
                                           subtitle_dirs=[], text_path=custom_srt, manifest_path=None, auto_manifest=False), {})
    assert not r_custom_pend["ok"] and not r_custom_pend["source_verified"] and r_custom_pend["status"] == "pending_source_check", r_custom_pend
    man_cfg = dict(base_cfg, csv_path=FIXTURES / "links.csv", row=1, subtitle_dirs=[],
                   text_path=custom_srt, manifest_path=FIXTURES / "manifest.json", out_dir=out_base / "store_manifest")
    r_custom_ok = local_flow.run_one(man_cfg, {})
    assert r_custom_ok["ok"] and r_custom_ok["source_verified"], r_custom_ok

    manifest = {
        "demo_type": "synthetic_offline_replay_real_code_paths_no_simulated_transcript",
        "out_dir": str(out_base), "results": results,
        "trust_upgrade_demo": {
            "without_manifest": {"status": r_custom_pend["status"], "source_verified": r_custom_pend["source_verified"], "pending_dir": r_custom_pend["version_dir"]},
            "with_synthetic_manifest": {"ok": r_custom_ok["ok"], "source_verified": r_custom_ok["source_verified"], "version_id": r_custom_ok["version_id"], "reader_html": r_custom_ok["reader_html"]},
        },
        "reader_row1": str(Path(r1["reader_html"])),
        "reader_row2": str(Path(r2["reader_html"])),
    }
    (out_base / "replay_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: (v if k != "results" else {
        kk: {x: vv[x] for x in ("ok", "status", "method", "cache_hit", "asr_calls_this_run", "version_id") if x in vv}
        for kk, vv in v.items()}) for k, v in manifest.items()}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
