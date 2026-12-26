"""One-shot executable comprehensive check separating citation freshness from usage clearance.

Usage:
  python scripts/check_synthesis.py --out <demo_out_dir>
  python scripts/check_synthesis.py --store <store_dir> --manifest <synthesis_manifest.json>

Prints a two-section report (引用仍匹配 vs 可以继续使用) plus full JSON.
Exit code 0 iff can_continue_use is True (and require_current satisfied unless --allow-historical).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.ingest import Store
from app.synthesis import evaluate_synthesis_snapshot


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="合成阅读包综合检查：区分「引用仍匹配」与「可以继续使用」")
    ap.add_argument("--out", type=Path, help="含 synthesis_manifest.json 与 _store 的演示输出目录")
    ap.add_argument("--store", type=Path, help="已核验 store 目录")
    ap.add_argument("--manifest", type=Path, help="synthesis_manifest.json 路径")
    ap.add_argument("--allow-historical", action="store_true", help="允许历史版本（只核对引用与旧快照一致，不要求当前最新指针）")
    ap.add_argument("--json-out", type=Path, default=None, help="可选：将完整报告另存为 JSON 文件")
    a = ap.parse_args(argv)

    store_dir = a.store
    manifest_path = a.manifest
    if a.out is not None:
        store_dir = store_dir or (a.out / "_store")
        manifest_path = manifest_path or (a.out / "synthesis_manifest.json")
    if not store_dir or not manifest_path or not Path(manifest_path).is_file():
        print(json.dumps({"ok": False, "code": "missing_store_or_manifest", "message": "需提供 --out 或同时提供 --store 与有效 --manifest"}, ensure_ascii=False))
        return 2

    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    require_current = not (a.allow_historical or manifest.get("snapshot_mode") == "historical")
    rep = evaluate_synthesis_snapshot(Store(store_dir), manifest, require_current=require_current)

    cit = rep["引用匹配核验_citation_freshness"]
    use = rep["使用依据核验_usage_clearance"]
    print("=== 综合检查：两个维度分开判定 ===")
    print(f"1. 引用仍匹配（版本与原文哈希一致）：{'是' if cit['ok'] else '否'}  {cit.get('message') or ''}")
    print(f"2. 使用依据合规（当前内容使用许可）：{'是' if use['ok'] else '否'}  {'；'.join(use['reasons']) if use['reasons'] else '全部来源使用依据在允许范围内'}")
    print(f"=> 可以继续使用（can_continue_use）：{rep['can_continue_use']}")
    print(f"快照提示：{rep['snapshot_notice']}")
    print("--- JSON 完整报告 ---")
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    if a.json_out is not None:
        Path(a.json_out).write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if rep["can_continue_use"] else 1


if __name__ == "__main__":
    sys.exit(main())
