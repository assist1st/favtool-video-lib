"""Documented single-item local entry: select CSV + row (or ID) -> verified source ->
trusted subtitle or offline ASR -> immutable transcript version + local reader page.

Usage (after one-time config):
    python -m app.local_flow --init-config my-config.json
    # edit my-config.json (media_dirs / report_path / model_dir / ffmpeg / out_dir)
    python -m app.local_flow --config my-config.json --csv links.csv --row 1
    python -m app.local_flow --config my-config.json --csv links.csv --id 12345678901

No URL, video path or output filename needs to be typed by the user in normal flow.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from app.ingest import (PIPELINE_VERSION, Store, estimate_cloud_cost, find_subtitle,
                        process_item, utc_now_iso)
from app.provenance import (FlowError, load_json_file, make_rights, select_csv,
                            verify_source_binding)


def example_config() -> dict:
    """Relative-path template. Never contains personal paths or private IDs."""
    return {
        "schema_version": 1,
        "platform": "douyin",
        "media_dirs": ["./media"],
        "report_path": "./reports/dl-probe-report.json",
        "subtitle_dirs": ["./subtitles"],
        "model_dir": "./models/faster-whisper-small",
        "ffmpeg": "ffmpeg",
        "out_dir": "./data/local_flow_store",
        "usage_basis": "unverified",
        "usage_note": "",
        "declared_by": "local_config_user",
        "duration_tolerance_sec": 1.5,
        "visual_dependent": "未知",
        "visual_note": "",
        "confirm_source": False,
        "confirm_note": "",
        "asr_params": {"language": "zh", "vad_filter": True, "beam_size": 5, "cpu_threads": 8, "prompt": None},
        "rights_reminder": "usage_basis 默认 unverified（未核实）。own=自有原创，licensed=有明确许可凭证；三者分开记录，技术归属匹配不等于商业授权。",
    }


def load_config(config_path: Path | None, cli_overrides: dict) -> tuple[dict, Path]:
    base = Path.cwd()
    cfg = example_config()
    if config_path is not None:
        cp = Path(config_path).resolve()
        base = cp.parent
        loaded = json.loads(cp.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise FlowError("config_invalid", "配置文件顶层必须是 JSON 对象", ["检查 --config JSON 格式"], stage="config")
        cfg.update(loaded)

    def is_set(v):
        return v is not None and v != [] and v != ""

    mapping = {
        "csv": "csv_path", "row": "row", "item_id": "item_id",
        "media_dir": "media_dirs", "report": "report_path",
        "subtitle_dir": "subtitle_dirs", "model": "model_dir", "ffmpeg": "ffmpeg",
        "out": "out_dir", "usage_basis": "usage_basis", "usage_note": "usage_note",
        "declared_by": "declared_by", "visual_dependent": "visual_dependent",
        "visual_note": "visual_note", "confirm_note": "confirm_note",
    }
    for ck, cfg_k in mapping.items():
        v = cli_overrides.get(ck)
        if is_set(v):
            cfg[cfg_k] = v

    def rpath(val):
        p = Path(str(val)).expanduser()
        return p if p.is_absolute() else (base / p).resolve()

    cfg["media_dirs"] = [rpath(x) for x in (cfg.get("media_dirs") or [])]
    cfg["subtitle_dirs"] = [rpath(x) for x in (cfg.get("subtitle_dirs") or [])]
    cfg["report_path"] = rpath(cfg["report_path"]) if cfg.get("report_path") else None
    cfg["model_dir"] = rpath(cfg["model_dir"]) if cfg.get("model_dir") else None
    cfg["out_dir"] = rpath(cfg["out_dir"]) if cfg.get("out_dir") else rpath("./data/local_flow_store")
    cfg["csv_path"] = rpath(cfg["csv_path"]) if cfg.get("csv_path") else None
    cfg["text_path"] = rpath(cli_overrides["text"]) if cli_overrides.get("text") else None
    cfg["video_path"] = rpath(cli_overrides["video"]) if cli_overrides.get("video") else None
    cfg["manifest_path"] = rpath(cli_overrides["manifest"]) if cli_overrides.get("manifest") else None
    cfg["note_path"] = rpath(cli_overrides["note"]) if cli_overrides.get("note") else None
    return cfg, base


def refresh_presentation_entry(cfg: dict, usage_basis: str | None = None,
                               visual_dependent: str | None = None,
                               resolved_video_path=None) -> dict:
    """Programmatic/CLI entry to refresh display state of an existing version without ASR."""
    from app.ingest import _UNSET
    row = select_csv(Path(cfg["csv_path"]), row=cfg.get("row"), item_id=cfg.get("item_id"))
    store = Store(cfg["out_dir"])
    pid = str(row["platform_item_id"])
    platform = row.get("platform", cfg.get("platform", "douyin"))
    rvp_arg = resolved_video_path if resolved_video_path is not None else _UNSET
    return store.refresh_presentation(
        platform, pid, usage_basis=usage_basis if usage_basis is not None else cfg.get("usage_basis"),
        usage_note=cfg.get("usage_note") if cfg.get("usage_note") is not None else None,
        declared_by=cfg.get("declared_by") or "local_flow_refresh",
        visual_dependent=visual_dependent if visual_dependent is not None else cfg.get("visual_dependent"),
        visual_note=cfg.get("visual_note"),
        resolved_video_path=rvp_arg,
        media_dirs=[Path(d) for d in (cfg.get("media_dirs") or [])],
    )


def resolve_manifest_for_cfg(cfg: dict, flags: dict | None = None) -> dict | None:
    """Manifest precedence: explicit manifest_path > flags upstream_manifest > CSV sidecar manifest.json.

    Sidecar convention: a trusted text/media hash manifest placed next to the CSV file
    named manifest.json is loaded by default unless cfg['auto_manifest'] is False.
    """
    flags = flags or {}
    if cfg.get("manifest_path"):
        mp = Path(cfg["manifest_path"])
        if not mp.is_file():
            raise FlowError("manifest_file_missing", f"指定的可信清单文件不存在：{mp.name}",
                            ["核对 --manifest 路径是否正确"], stage="provenance")
        m = load_json_file(mp, None)
        if not isinstance(m, dict):
            raise FlowError("manifest_invalid", "可信清单 JSON 顶层必须是对象", [], stage="provenance")
        return m
    if flags.get("upstream_manifest") is not None:
        return flags.get("upstream_manifest")
    if cfg.get("auto_manifest", True) and cfg.get("csv_path"):
        sp = Path(cfg["csv_path"]).resolve().parent / "manifest.json"
        if sp.is_file():
            m = load_json_file(sp, None)
            if isinstance(m, dict):
                return m
    return None


def run_one(cfg: dict, flags: dict | None = None) -> dict:
    flags = flags or {}
    t0 = time.perf_counter()
    store = Store(cfg["out_dir"])
    row = cfg.get("row")
    item_id = cfg.get("item_id")
    usage_basis = cfg.get("usage_basis") or "unverified"
    declared_by = cfg.get("declared_by") or "local_config"
    confirm_source = bool(flags.get("confirm_source", cfg.get("confirm_source", False)))
    confirm_note = flags.get("confirm_note") or cfg.get("confirm_note") or ""

    csv_meta = None
    try:
        if not cfg.get("csv_path"):
            raise FlowError("csv_required", "请通过 --csv 指定收藏 CSV（或写入配置文件）",
                            ["提供 CSV 路径并配合 --row 数据行号或 --id 平台 ID"], stage="csv")
        csv_meta = select_csv(cfg["csv_path"], row=int(row) if row is not None else None,
                              item_id=str(item_id) if item_id is not None else None)
        manifest = resolve_manifest_for_cfg(cfg, flags)
        sub_dirs = [Path(d) for d in (cfg.get("subtitle_dirs") or [])]
        pid0 = str(csv_meta["platform_item_id"])

        # Explicit --text errors are checked FIRST and never silently replaced by another file.
        if cfg.get("text_path"):
            find_subtitle(pid0, sub_dirs, explicit_text=Path(cfg["text_path"]))

        has_sub_cand = bool(cfg.get("text_path")) or any(
            (d / f"{pid0}{ext}").is_file() for d in sub_dirs for ext in (".srt", ".vtt", ".txt"))

        bind_kw = dict(
            report_path=cfg.get("report_path"), media_dirs=cfg.get("media_dirs") or [],
            ffmpeg=cfg.get("ffmpeg") or "ffmpeg",
            duration_tolerance_sec=float(cfg.get("duration_tolerance_sec", 1.5)),
            usage_basis=usage_basis, usage_note=cfg.get("usage_note") or "",
            declared_by=declared_by,
            manual_video=cfg.get("video_path"), upstream_manifest=manifest,
            registry=store.registry,
            accept_media_change=bool(flags.get("accept_media_change")),
            confirm_source=confirm_source, confirm_note=confirm_note,
        )
        rights_now = make_rights(usage_basis, declared_by=declared_by, note=cfg.get("usage_note") or "")

        def fill_prov_meta(p):
            p = dict(p)
            p["canonical_url"] = csv_meta["canonical_url"]
            p["csv_ref"] = {
                "row_index": csv_meta["csv_row_index"], "total_rows": csv_meta["csv_total_rows"],
                "serial_no": csv_meta.get("csv_serial_no"), "csv_sha256": csv_meta["csv_sha256"],
                "csv_name": csv_meta["csv_path_name"],
            }
            return p

        try:
            prov = verify_source_binding(csv_meta, **bind_kw)
        except FlowError as be:
            if be.code == "source_pending_manual":
                store._append_attempt({
                    "type": "run", "recorded_at": utc_now_iso(), "status": "pending_source_check",
                    "has_text": False, "source_verified": False, "cache_hit": False, "asr_calls_this_run": 0,
                    "version_id": None, "elapsed_sec": round(time.perf_counter() - t0, 4),
                    "platform": "douyin", "platform_item_id": pid0, "usage_basis": usage_basis,
                    "output_chars": 0, "error": be.to_dict(),
                })
                return {"ok": False, "status": "pending_source_check", "pending": True,
                        "has_text": False, "source_verified": False, "media_source_verified": False,
                        "version_id": None, "reader_html": None,
                        "error": be.to_dict(), "elapsed_sec": round(time.perf_counter() - t0, 4),
                        "platform": "douyin", "platform_item_id": pid0, "usage_basis": usage_basis}
            quarantinable = {"media_file_missing", "media_bytes_mismatch", "media_duration_mismatch",
                             "media_replaced", "media_shared_across_ids", "media_duplicate_conflict"}
            # Only subtitle branch may bypass missing/bad media, never explicit --video or report conflict.
            if has_sub_cand and be.code in quarantinable and cfg.get("video_path") is None and not flags.get("metadata_only"):
                prov = {
                    "platform": "douyin", "platform_item_id": pid0,
                    "media_source_verified": False, "source_verified": False,
                    "media": None, "media_conflict": be.to_dict() if be.code != "media_file_missing" else None,
                    "content_rights": rights_now, "pending_reasons": [be.code],
                }
            else:
                raise
        prov = fill_prov_meta(prov)
        prov.setdefault("content_rights", rights_now)

        if flags.get("metadata_only"):
            src_ok = bool(prov.get("media_source_verified"))
            elapsed = round(time.perf_counter() - t0, 4)
            rec = {
                "type": "metadata_only", "recorded_at": utc_now_iso(),
                "status": "metadata_only", "ok": True, "has_text": False, "cache_hit": False,
                "asr_calls_this_run": 0, "version_id": None, "elapsed_sec": elapsed,
                "platform": "douyin", "platform_item_id": csv_meta["platform_item_id"],
                "source_verified": src_ok, "media_source_verified": src_ok,
                "source_status": "verified" if src_ok else "pending_source_check",
                "usage_basis": usage_basis, "visual_dependent": cfg.get("visual_dependent") or "未知",
                "provenance": prov, "title": csv_meta.get("title"),
                "author_name": csv_meta.get("author"),
                "metadata_note": ("元数据核验通过" if src_ok else "已记录元数据，但媒体来源未获可信报告/清单/确认佐证，source_verified=false"),
            }
            store._append_attempt(rec)
            return {k: v for k, v in rec.items() if k != "type"}

        # Explicit manual --video that is not verified must not be transcribed or washed via subtitle.
        if cfg.get("video_path") is not None and not prov.get("media_source_verified"):
            err = {"code": "source_pending_manual", "stage": "provenance",
                   "message": "手工视频缺少可信报告、上游清单哈希或人工确认，不能进入已核验结果",
                   "recovery": ["补充匹配报告或 --manifest，或人工核对归属后显式加 --confirm-source"],
                   "details": {"source_status": "pending", "source_verified": False,
                               "pending_reasons": prov.get("pending_reasons") or []}}
            store._append_attempt({
                "type": "run", "recorded_at": utc_now_iso(), "status": "pending_source_check",
                "has_text": False, "source_verified": False, "cache_hit": False, "asr_calls_this_run": 0,
                "version_id": None, "elapsed_sec": round(time.perf_counter() - t0, 4),
                "platform": "douyin", "platform_item_id": pid0, "usage_basis": usage_basis,
                "output_chars": 0, "error": err,
            })
            return {"ok": False, "status": "pending_source_check", "pending": True,
                    "has_text": False, "source_verified": False, "media_source_verified": False,
                    "version_id": None, "reader_html": None, "error": err,
                    "elapsed_sec": round(time.perf_counter() - t0, 4),
                    "platform": "douyin", "platform_item_id": pid0, "usage_basis": usage_basis,
                    "asr_calls_this_run": 0}

        run = process_item(
            store, csv_meta, prov,
            model=cfg.get("model_dir"), ffmpeg=cfg.get("ffmpeg") or "ffmpeg",
            subtitle_dirs=sub_dirs,
            explicit_text=cfg.get("text_path"), kind=flags.get("kind"),
            asr_params_override=cfg.get("asr_params"),
            asr_enabled=not flags.get("no_asr"),
            transcribe_fn=flags.get("transcribe_fn"),
            pcm_provider=flags.get("pcm_provider"),
            visual_dependent=cfg.get("visual_dependent") or "未知",
            visual_note=cfg.get("visual_note") or "",
            media_dirs=[Path(d) for d in (cfg.get("media_dirs") or [])],
            report_path=cfg.get("report_path"), upstream_manifest=manifest,
            confirm_source=confirm_source, confirm_note=confirm_note, declared_by=declared_by,
        )

        if run.get("status") == "pending_source_check":
            return {
                "ok": False, "pending": True, "status": "pending_source_check",
                "has_text": run.get("has_text", False), "source_verified": False,
                "media_source_verified": run.get("media_source_verified", False),
                "version_id": None, "pending_id": (run.get("pending_dir") or "").split("\\")[-1].split("/")[-1],
                "version_dir": run.get("version_dir"), "reader_html": run.get("reader_html"),
                "transcript_json": run.get("transcript_json"),
                "cache_hit": False, "asr_calls_this_run": run.get("asr_calls_this_run", 0),
                "elapsed_sec": round(time.perf_counter() - t0, 4), "pipeline_version": PIPELINE_VERSION,
                "platform": "douyin", "platform_item_id": csv_meta["platform_item_id"],
                "csv_row_index": csv_meta["csv_row_index"], "usage_basis": run.get("usage_basis", usage_basis),
                "visual_dependent": cfg.get("visual_dependent") or "未知",
                "method": run.get("method"), "kind": run.get("kind"), "pending_reasons": run.get("pending_reasons"),
                "output_chars": run.get("output_chars", 0),
                "error": run.get("error") or {"code": "source_pending", "recovery": ["提供报告、清单或 --confirm-source"]},
            }

        note_attached = False
        if cfg.get("note_path"):
            note_data = load_json_file(cfg["note_path"], None)
            store.attach_note("douyin", csv_meta["platform_item_id"], run["version_id"], note_data)
            note_attached = True
            # attach_note re-renders reader using current presentation.json

        pres = store.load_presentation("douyin", csv_meta["platform_item_id"]) or {}
        elapsed = round(time.perf_counter() - t0, 4)
        return {
            "ok": True, "status": run["status"], "has_text": run["has_text"],
            "version_id": run["version_id"], "version_dir": run["version_dir"],
            "reader_html": run.get("reader_html") or str(Path(run["version_dir"]) / "reader.html"),
            "transcript_json": run.get("transcript_json") or str(Path(run["version_dir"]) / "transcript.json"),
            "cache_hit": run["cache_hit"], "asr_calls_this_run": run["asr_calls_this_run"],
            "elapsed_sec": elapsed, "pipeline_version": PIPELINE_VERSION,
            "platform": "douyin", "platform_item_id": csv_meta["platform_item_id"],
            "csv_row_index": csv_meta["csv_row_index"],
            "source_verified": True, "media_source_verified": prov.get("media_source_verified", False),
            "usage_basis": pres.get("usage_basis", run.get("usage_basis", usage_basis)),
            "visual_dependent": pres.get("visual_dependent", cfg.get("visual_dependent") or "未知"),
            "resolved_video_path": pres.get("resolved_video_path"),
            "method": run["method"], "kind": run["kind"],
            "output_chars": run["output_chars"], "note_attached": note_attached,
        }
    except FlowError as e:
        elapsed = round(time.perf_counter() - t0, 4)
        if not getattr(e, "logged", False):
            store._append_attempt({
                "type": "run", "recorded_at": utc_now_iso(), "status": "failed",
                "has_text": False, "source_verified": False, "cache_hit": False, "asr_calls_this_run": 0,
                "version_id": None, "elapsed_sec": elapsed,
                "platform": csv_meta["platform"] if csv_meta else None,
                "platform_item_id": csv_meta["platform_item_id"] if csv_meta else None,
                "usage_basis": usage_basis, "output_chars": 0, "error": e.to_dict(), "failure": e.to_dict(),
            })
        return {"ok": False, "status": "failed", "has_text": False, "source_verified": False,
                "version_id": None, "error": e.to_dict(),
                "elapsed_sec": elapsed, "pipeline_version": PIPELINE_VERSION,
                "platform": csv_meta["platform"] if csv_meta else "douyin",
                "platform_item_id": csv_meta["platform_item_id"] if csv_meta else None}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m app.local_flow",
        description="抖音本地单条取稿入口：选 CSV 行自动核验素材并优先字幕、否则离线转写，产出可核对阅读页。")
    p.add_argument("--init-config", type=Path, metavar="PATH", help="生成一份相对路径配置模板（不覆盖已有文件）")
    p.add_argument("--config", type=Path, help="本地配置文件（一次配置目录、模型与 FFmpeg）")
    p.add_argument("--csv", type=Path, help="收藏 CSV 路径")
    sel = p.add_mutually_exclusive_group()
    sel.add_argument("--row", type=int, help="数据行号（从 1 开始，不含表头）")
    sel.add_argument("--id", dest="item_id", type=str, help="抖音平台 ID（字符串，按 ID 匹配不受行序影响）")
    p.add_argument("--media-dir", dest="media_dir", action="append", help="本地媒体目录（可多次指定）")
    p.add_argument("--report", type=Path, help="历史下载报告 JSON")
    p.add_argument("--subtitle-dir", dest="subtitle_dir", action="append", help="字幕目录（按 <ID>.srt/vtt/txt 查找）")
    p.add_argument("--text", type=Path, help="显式指定字幕文件（SRT/VTT/TXT）")
    p.add_argument("--kind", choices=["author", "auto", "unknown"], default=None, help="字幕稿件性质")
    p.add_argument("--video", type=Path, help="手工指定本地视频文件（文件名 ID 不一致时标为待核对，不进已核验结果）")
    p.add_argument("--model", type=Path, help="本地 faster-whisper 模型目录")
    p.add_argument("--ffmpeg", help="FFmpeg 可执行文件路径")
    p.add_argument("--out", type=Path, help="版本库输出目录")
    p.add_argument("--manifest", type=Path, help="可选可信上游哈希清单 JSON（{平台ID: sha256}）")
    p.add_argument("--usage-basis", choices=["own", "licensed", "unverified"], default=None,
                   help="内容使用依据（默认 unverified；与技术归属核验分开）")
    p.add_argument("--usage-note", default=None, help="许可凭证/自有说明文字")
    p.add_argument("--declared-by", default=None, help="声明 usage_basis 的人或配置来源")
    p.add_argument("--visual-dependent", choices=["是", "部分", "否", "未知"], default=None,
                   help="是否依赖画面理解")
    p.add_argument("--visual-note", default=None, help="画面依赖说明")
    p.add_argument("--metadata-only", action="store_true", help="仅核对元数据与来源，不转写正文")
    p.add_argument("--refresh-presentation", action="store_true", help="仅刷新已有当前版本的展示与画面说明并重建阅读页，绝不调用ASR或改写原稿")
    p.add_argument("--no-asr", action="store_true", help="无字幕时不做 ASR，如实报缺稿")
    p.add_argument("--accept-media-change", action="store_true", help="确认已登记素材变更并重新登记（旧稿保留）")
    p.add_argument("--note", type=Path, help="可选：经校验的摘要笔记 JSON（段落引用必须对应该版本原稿）")
    p.add_argument("--confirm-source", action="store_true", help="人工显式确认当前材料归属（记录确认人与文本/媒体哈希后升级待核状态）")
    p.add_argument("--confirm-note", default=None, help="人工确认归属的依据说明（文件名与ID不一致时必填）")
    return p


def main(argv: list[str] | None = None) -> int:
    p = build_parser()
    a = p.parse_args(argv)
    if a.init_config:
        out = Path(a.init_config)
        try:
            with out.open("x", encoding="utf-8") as f:
                json.dump(example_config(), f, ensure_ascii=False, indent=2)
        except FileExistsError:
            print(json.dumps({"ok": False, "error": f"文件已存在，未覆盖：{out}"}, ensure_ascii=False))
            return 3
        print(json.dumps({"ok": True, "created_config": str(out.resolve())}, ensure_ascii=False))
        return 0
    overrides = {k: getattr(a, k) for k in (
        "csv", "row", "item_id", "media_dir", "report", "subtitle_dir", "text",
        "model", "ffmpeg", "out", "usage_basis", "usage_note", "declared_by",
        "visual_dependent", "visual_note", "manifest", "note", "video", "confirm_note")}
    cfg, _ = load_config(a.config, overrides)
    flags = {
        "kind": a.kind, "metadata_only": a.metadata_only, "no_asr": a.no_asr,
        "accept_media_change": a.accept_media_change, "confirm_source": a.confirm_source,
    }
    if a.refresh_presentation:
        result = refresh_presentation_entry(cfg)
    else:
        result = run_one(cfg, flags)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
