"""Parameterized cloud cost scenario CLI (pure arithmetic, zero network/upload).

Examples:
    python -m app.cost_model --audio-sec 1616.2 --input-tokens 30000 --output-tokens 5000
    python -m app.cost_model --batch records.json   # JSON array of {label, audio_seconds, input_tokens, output_tokens}
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from app.ingest import estimate_cloud_cost


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="按音频秒与输入/输出 token 参数化的云端情景测算（纯计算，不上传任何数据）")
    p.add_argument("--audio-sec", type=float, default=None)
    p.add_argument("--input-tokens", type=float, default=None)
    p.add_argument("--output-tokens", type=float, default=None)
    p.add_argument("--asr-rate", type=float, default=0.00008, help="元/音频秒，默认对照 0.00008")
    p.add_argument("--in-price", type=float, default=0.8, help="元/百万输入 token，默认对照 0.8")
    p.add_argument("--out-price", type=float, default=2.0, help="元/百万输出 token，默认对照 2.0")
    p.add_argument("--batch", type=Path, help="批量 JSON 数组文件，每项含 label/audio_seconds/input_tokens/output_tokens")
    a = p.parse_args(argv)
    kw = dict(asr_price_per_sec=a.asr_rate, input_price_per_mtok=a.in_price,
              output_price_per_mtok=a.out_price)
    out = {"disclaimer": "情景估算，未实际调用任何云接口，未上传任何数据；实际费率启用前复核。"}
    if a.batch:
        rows = json.loads(a.batch.read_text(encoding="utf-8-sig"))
        out["records"] = [{"label": r.get("label"), **estimate_cloud_cost(
            r["audio_seconds"], r["input_tokens"], r["output_tokens"], **kw)} for r in rows]
        tot_ready = sum(x["scenario_with_existing_transcript"]["total_cost"] for x in out["records"])
        tot_missing = sum(x["scenario_missing_transcript"]["total_cost"] for x in out["records"])
        out["total_with_existing_transcript"] = round(tot_ready, 6)
        out["total_missing_transcript"] = round(tot_missing, 6)
    else:
        for k in ("audio_sec", "input_tokens", "output_tokens"):
            if getattr(a, k) is None:
                p.error(f"--{k.replace('_', '-')} 必填（或使用 --batch）")
        out["single"] = estimate_cloud_cost(a.audio_sec, a.input_tokens, a.output_tokens, **kw)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
