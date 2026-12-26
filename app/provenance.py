"""Source association, rights-basis separation and media verification.

Round 2 scope: local Douyin flow only. Association of a cached file proves a
technical link, never commercial permission. Content usage basis is recorded
separately as ``own`` / ``licensed`` / ``unverified``.
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Callable

from app.transcript import source

USAGE_BASES = ("own", "licensed", "unverified")


class FlowError(Exception):
    """Classified, recoverable processing error."""

    def __init__(self, code: str, message: str, recovery: list[str] | None = None,
                 stage: str = "provenance", details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.stage = stage
        self.message = message
        self.recovery = list(recovery or [])
        self.details = dict(details or {})

    def to_dict(self) -> dict:
        return {"code": self.code, "stage": self.stage, "message": self.message,
                "recovery": self.recovery, "details": self.details}


def sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        while True:
            block = f.read(chunk_size)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def parse_duration_field(value: Any) -> float | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    return round(v, 3) if v > 0 else None


def read_csv_rows(csv_path: Path) -> list[tuple[int, dict]]:
    path = Path(csv_path)
    if not path.is_file():
        raise FlowError("csv_missing", f"CSV 文件不存在：{path.name}",
                        ["确认 CSV 路径正确后重试"], stage="csv")
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames or "分享链接" not in reader.fieldnames:
            raise FlowError("csv_columns_invalid", "CSV 缺少「分享链接」列",
                            ["使用旧工具导出的收藏 CSV，或补充「分享链接」与 aweme_id 列"],
                            stage="csv")
        return [(i, dict(r)) for i, r in enumerate(reader, 1)]


def select_csv(csv_path: Path, row: int | None = None,
               item_id: str | None = None) -> dict:
    """Select a data row (1-based) or by platform ID, always returning string IDs."""
    if (row is None) == (item_id is None):
        raise FlowError("csv_selector_invalid", "必须且只能指定 --row 或 --id 之一",
                        ["例如 --csv links.csv --row 1 或 --id 19位数字ID"], stage="csv")
    rows = read_csv_rows(csv_path)
    chosen = None
    chosen_index = None
    if row is not None:
        if row < 1 or row > len(rows):
            raise FlowError("csv_row_out_of_range", f"数据行号 {row} 超出范围（共 {len(rows)} 行）",
                            [f"选择 1 到 {len(rows)} 之间的数据行号（不含表头）"], stage="csv")
        chosen_index, chosen = rows[row - 1]
    else:
        target = str(item_id).strip()
        if not target.isdigit():
            raise FlowError("csv_id_invalid", "抖音平台 ID 应为纯数字字符串", stage="csv")
        hits = []
        for idx, r in rows:
            rid = str(r.get("aweme_id") or "").strip()
            if rid == target:
                hits.append((idx, r))
                continue
            link = str(r.get("分享链接") or "").strip()
            try:
                s = source(link)
                if s["platform"] == "douyin" and s["platform_item_id"] == target:
                    hits.append((idx, r))
            except ValueError:
                pass
        if not hits:
            raise FlowError("csv_id_not_found", f"CSV 中未找到平台 ID 为 {target} 的行",
                            ["检查 CSV 是否完整，或改用 --row 指定数据行"], stage="csv")
        if len(hits) > 1:
            raise FlowError("csv_duplicate_id", f"CSV 中 ID {target} 出现 {len(hits)} 次，无法唯一定位",
                            ["清理重复行后再按行号选择"], stage="csv")
        chosen_index, chosen = hits[0]

    link = str(chosen.get("分享链接") or "").strip()
    try:
        s = source(link)
    except ValueError as e:
        raise FlowError("csv_link_invalid", f"分享链接无效：{e}",
                        ["核对 CSV 该行「分享链接」是否为完整抖音长链接"], stage="csv") from e
    if s["platform"] != "douyin":
        raise FlowError("unsupported_platform", "本轮仅处理抖音本机流程",
                        ["请选择抖音收藏行"], stage="csv")
    pid = str(s["platform_item_id"])
    csv_id = str(chosen.get("aweme_id") or "").strip()
    if csv_id and csv_id != pid:
        raise FlowError("csv_link_id_mismatch",
                        f"CSV 内 aweme_id（{csv_id}）与分享链接 ID（{pid}）不一致",
                        ["不要混用不同行的列；重新导出或核对原始 CSV 行"], stage="csv")
    title = str(chosen.get("简介") or "")
    author = str(chosen.get("作者") or "")
    return {
        **s,
        "csv_path_name": Path(csv_path).name,
        "csv_sha256": sha256_file(csv_path),
        "csv_row_index": chosen_index,
        "csv_total_rows": len(rows),
        "csv_serial_no": str(chosen.get("序号") or ""),
        "csv_aweme_id": csv_id or pid,
        "title": title,
        "author": author,
        "csv_duration_sec": parse_duration_field(chosen.get("时长(秒)")),
    }


def match_report(records: list[dict], item_id: str) -> dict:
    """Match download report strictly by ID; never by list position."""
    target = str(item_id)
    hits = [r for r in records if str(r.get("aweme_id") or "").strip() == target]
    if not hits:
        raise FlowError("report_not_found", "下载报告中没有该 ID 的记录",
                        ["确认下载报告包含该收藏，或改用自有/已许可本地素材"], stage="report")
    if len(hits) > 1:
        raise FlowError("report_conflict", f"报告中该 ID 出现 {len(hits)} 条记录，存在冲突",
                        ["清理或拆分下载报告，保证每个 ID 只有一条明确结果"], stage="report")
    r = hits[0]
    ctype = str(r.get("ctype") or "").lower()
    b = r.get("bytes")
    if r.get("status") != 200 or not ctype.startswith("video/mp4"):
        raise FlowError("report_failed_record",
                        f"报告记录不是成功的 MP4 下载（status={r.get('status')}, ctype={ctype}）",
                        ["仅使用 status=200 且 ctype=video/mp4 的本地下载记录"], stage="report")
    if not isinstance(b, int) or isinstance(b, bool) or b <= 0:
        raise FlowError("report_bytes_invalid", "报告记录缺少有效的字节数 bytes",
                        ["重新核对下载报告中的字节数字段"], stage="report")
    # Only expose non-sensitive fields. Never propagate url_head or play URLs.
    return {"aweme_id": target, "status": 200, "ctype": ctype, "bytes": b}


def load_report(report_path: Path | None) -> list[dict]:
    if report_path is None:
        return []
    p = Path(report_path)
    if not p.is_file():
        raise FlowError("report_file_missing", f"下载报告文件不存在：{p}",
                        ["核对 --report 路径"], stage="report")
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise FlowError("report_unreadable", f"下载报告无法解析：{e}",
                        ["确认报告为 UTF-8 JSON 数组"], stage="report") from e
    if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
        raise FlowError("report_unreadable", "下载报告顶层应为对象数组",
                        ["确认使用旧工具 dl-probe-report.json 格式的数组"], stage="report")
    return data


def probe_media(path: Path, ffmpeg: str = "ffmpeg") -> dict:
    """Read container duration and stream presence via ffmpeg stderr (no ffprobe needed)."""
    import subprocess

    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-nostdin", "-i", str(path)],
            capture_output=True, timeout=120)
    except FileNotFoundError as e:
        raise FlowError("ffmpeg_missing", "找不到 FFmpeg 可执行文件",
                        ["在配置中指定 imageio_ffmpeg 的 ffmpeg 可执行文件或系统 ffmpeg 路径"],
                        stage="probe") from e
    except subprocess.TimeoutExpired as e:
        raise FlowError("probe_timeout", "读取媒体信息超时",
                        ["检查文件是否损坏或被其他程序独占"], stage="probe") from e
    stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
    dur_m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", stderr)
    duration = None
    if dur_m:
        duration = round(int(dur_m.group(1)) * 3600 + int(dur_m.group(2)) * 60
                         + float(dur_m.group(3)), 3)
    audio_streams = len(re.findall(r"Stream #.*Audio:", stderr))
    video_streams = len(re.findall(r"Stream #.*Video:", stderr))
    invalid_markers = ("moov atom not found", "Invalid data found when processing input",
                       "End of file", "is not a media file")
    if duration is None and any(k in stderr for k in invalid_markers):
        raise FlowError("media_unreadable", "媒体文件损坏或不是有效容器（FFmpeg 无法解析）",
                        ["更换完整可播放的本地 MP4 文件"], stage="probe")
    return {"media_seconds": duration, "audio_streams": audio_streams,
            "video_streams": video_streams, "probe_returncode": proc.returncode}


def load_json_file(path: Path, default: Any) -> Any:
    p = Path(path)
    if not p.exists():
        return default
    return json.loads(p.read_text(encoding="utf-8"))


def save_json_atomic(path: Path, data: Any) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".tmp.{id(data)}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    import os
    os.replace(tmp, p)


def make_rights(usage_basis: str = "unverified", declared_by: str = "default",
                note: str = "") -> dict:
    if usage_basis not in USAGE_BASES:
        raise FlowError("usage_basis_invalid",
                        f"usage_basis 必须为 own / licensed / unverified，收到 {usage_basis}",
                        ["自有原创素材用 own，有明确授权凭证用 licensed 并在 note 写明依据，否则用 unverified"],
                        stage="rights")
    default_notes = {
        "unverified": "内容使用依据未核实。仅限本机个人离线技术核对；禁止公众演示、云处理或商业使用。",
        "own": "声明为自有原创材料（内容使用依据由声明者提供，商业权利不由文件哈希证明）。",
        "licensed": "声明为已许可材料（需保留授权范围、期限与凭证说明）。",
    }
    return {
        "usage_basis": usage_basis,
        "usage_basis_label": {"own": "自有", "licensed": "已许可", "unverified": "未核实"}[usage_basis],
        "declared_by": declared_by,
        "note": note or default_notes[usage_basis],
        "commercial_rights_verified": False,
        "public_demo_allowed": usage_basis in ("own", "licensed"),
        "cloud_allowed": usage_basis in ("own", "licensed"),
    }


def manifest_media_sha(manifest: dict | None, pid: str) -> str | None:
    """Media sha256 from a trusted manifest. Flat {pid: sha} maps to MEDIA sha only."""
    if not isinstance(manifest, dict):
        return None
    items = manifest.get("items") if isinstance(manifest.get("items"), dict) else manifest
    entry = items.get(str(pid))
    if isinstance(entry, dict):
        v = entry.get("media_sha256") or entry.get("sha256")
        return str(v).lower() if v else None
    if isinstance(entry, str):
        return entry.lower()
    return None


def manifest_text_sha(manifest: dict | None, pid: str) -> str | None:
    """Text raw_sha256 from an explicit text_sha256 section (never reuse media sha)."""
    if not isinstance(manifest, dict):
        return None
    ts = manifest.get("text_sha256")
    if isinstance(ts, dict) and str(pid) in ts:
        return str(ts[str(pid)]).lower()
    items = manifest.get("items")
    if isinstance(items, dict) and isinstance(items.get(str(pid)), dict):
        v = items[str(pid)].get("text_sha256")
        return str(v).lower() if v else None
    return None


def report_status_for_id(report_path: Path | None, pid: str) -> dict:
    """Inspect report non-destructively for text-binding evaluation.

    Returns dict with keys: record (dict|None), error_code (str|None), error (FlowError|None),
    configured_missing (bool).
    """
    if report_path is None:
        return {"record": None, "error_code": "no_report_configured", "error": None,
                "configured_missing": False}
    rp = Path(report_path)
    if not rp.is_file():
        return {"record": None, "error_code": "report_file_missing", "error": None,
                "configured_missing": True}
    try:
        rec = match_report(load_report(rp), pid)
        return {"record": rec, "error_code": None, "error": None, "configured_missing": False}
    except FlowError as e:
        return {"record": None, "error_code": e.code, "error": e, "configured_missing": False}


def evaluate_text_trust(sub: dict, pid: str, report_info: dict,
                        upstream_manifest: dict | None = None,
                        confirm_source: bool = False, confirm_note: str = "",
                        declared_by: str = "local_config",
                        auto_distinct_hashes: int = 1) -> dict:
    """Decide whether chosen subtitle text is source-verified for this CSV item.

    Rules (round2b strict):
    - MP4 download report ONLY binds media; subtitle filename ONLY selects a candidate file.
    - Verified ONLY by trusted manifest text_sha256 match OR explicit human confirmation.
    - Manifest text_sha256 mismatch -> NOT verified (pending preview with mismatch flag, no silent fallback).
    - Report conflicts / multiple conflicting auto subtitles still raise hard FlowError.
    """
    stem = Path(sub["path"]).stem
    filename_id_match = (stem == str(pid))
    man_sha = manifest_text_sha(upstream_manifest, pid)
    manifest_text_ok = False
    manifest_text_mismatch = False
    if man_sha is not None:
        if sub["sha256"] != man_sha:
            manifest_text_mismatch = True
        else:
            manifest_text_ok = True

    err_code = report_info.get("error_code")
    if err_code in ("report_conflict", "report_failed_record", "report_bytes_invalid"):
        raise report_info["error"]

    if auto_distinct_hashes > 1 and sub.get("binding") != "explicit_user_path" and not confirm_source:
        raise FlowError("subtitle_conflict",
                        f"同一平台 ID 在字幕目录中找到 {auto_distinct_hashes} 份内容不同的字幕，无法确定权威稿",
                        ["清理多余同名前缀字幕，或用 --text 明确指定并附 --confirm-source / 可信清单确认"],
                        stage="provenance")

    assoc = []
    if filename_id_match:
        assoc.append("subtitle_filename_id_matches_csv_id")
    else:
        assoc.append("text_filename_has_no_platform_id")
    if report_info.get("record") is not None:
        assoc.append(f"report_unique_200_for_id_bytes_{report_info['record']['bytes']}_media_only")

    pending_reasons = []
    confirmation = None
    verified = False
    if manifest_text_ok:
        verified = True
        assoc.append("trusted_manifest_text_sha256_match")
    elif confirm_source:
        verified = True
        assoc.append("human_confirmed_text_sha256")
        confirmation = {
            "type": "human_confirmation", "declared_by": declared_by,
            "note": confirm_note or "操作者显式确认该文本属于此平台 ID",
            "confirmed_sha256": sub["sha256"], "target": "subtitle_text",
            "at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
        }

    if not verified:
        pending_reasons.append("mp4_report_only_binds_media_not_subtitle")
        if not filename_id_match:
            pending_reasons.append("text_filename_not_platform_id")
        else:
            pending_reasons.append("filename_id_only_selects_candidate_not_proof")
        if manifest_text_mismatch:
            pending_reasons.append("manifest_text_sha256_mismatch")
        if auto_distinct_hashes > 1:
            pending_reasons.append("multiple_distinct_subtitles_for_id")
        pending_reasons.append("needs_manifest_text_sha_or_human_confirmation")

    return {
        "subtitle_source_verified": verified,
        "association_basis": assoc,
        "pending_reasons": pending_reasons,
        "confirmation": confirmation,
        "manifest_text_verified": manifest_text_ok,
        "manifest_text_mismatch": manifest_text_mismatch,
        "filename_id_match": filename_id_match,
    }


def build_subtitle_only_prov(csv_meta: dict, usage_basis: str = "unverified",
                             usage_note: str = "", declared_by: str = "local_config",
                             report_path: Path | None = None,
                             media_conflict: dict | None = None,
                             text_trust: dict | None = None) -> dict:
    """Provenance for a subtitle-derived record when media is absent, unverified or quarantined.

    Never defaults to verified: source_verified strictly follows text_trust.
    """
    pid = csv_meta["platform_item_id"]
    trust = text_trust or {"subtitle_source_verified": False, "association_basis": [],
                           "pending_reasons": ["missing_text_trust_evaluation"], "confirmation": None}
    sub_ok = bool(trust["subtitle_source_verified"])
    assoc = ["platform==douyin", "share_link_id"] + list(trust["association_basis"])
    if report_path is not None and Path(report_path).is_file():
        info = report_status_for_id(report_path, pid)
        rep_bytes = info["record"]["bytes"] if info["record"] else None
    else:
        rep_bytes = None
    media_info = {
        "file_name": None, "path": None, "sha256": None,
        "bytes": rep_bytes, "media_seconds": None,
        "csv_duration_sec": csv_meta.get("csv_duration_sec"), "duration_diff_sec": None,
        "audio_streams": None, "video_streams": None,
        "upstream_hash_verified": False,
        "hash_scope_note": "本条按字幕核验结果处理，未绑定可播放的本机视频；字幕原始内容与哈希已留存。",
        "media_source_verified": False,
    }
    return {
        "platform": "douyin", "platform_item_id": pid,
        "source_status": ("verified" if sub_ok else "pending_source_check"),
        "source_verified": sub_ok,
        "verified_result": sub_ok,
        "subtitle_source_verified": sub_ok,
        "media_source_verified": False,
        "association_basis": assoc,
        "pending_reasons": list(trust.get("pending_reasons") or []),
        "confirmation": trust.get("confirmation"),
        "media": media_info,
        "media_conflict": media_conflict,
        "content_rights": make_rights(usage_basis, declared_by=declared_by, note=usage_note),
    }


class Registry:
    """Local registration of media fingerprints so replaced or cross-bound files are caught."""

    def __init__(self, root: Path):
        self.path = Path(root) / "registry.json"
        self.data = load_json_file(self.path, {"schema_version": 1, "items": {}})

    def get(self, platform: str, item_id: str) -> dict | None:
        return self.data["items"].get(f"{platform}:{item_id}")

    def find_sha_owner(self, sha256: str) -> list[str]:
        return [k for k, v in self.data["items"].items() if v.get("sha256") == sha256]

    def register(self, platform: str, item_id: str, info: dict) -> None:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        key = f"{platform}:{item_id}"
        prev = self.data["items"].get(key)
        entry = dict(info)
        entry["first_registered_at"] = (prev or {}).get("first_registered_at", now)
        entry["last_registered_at"] = now
        self.data["items"][key] = entry
        save_json_atomic(self.path, self.data)


def verify_source_binding(
    csv_meta: dict,
    report_path: Path | None,
    media_dirs: list[Path],
    ffmpeg: str = "ffmpeg",
    duration_tolerance_sec: float = 1.5,
    usage_basis: str = "unverified",
    usage_note: str = "",
    declared_by: str = "user_config",
    manual_video: Path | None = None,
    upstream_manifest: dict | None = None,
    registry: Registry | None = None,
    accept_media_change: bool = False,
    media_probe: Callable[[Path, str], dict] | None = None,
    confirm_source: bool = False,
    confirm_note: str = "",
) -> dict:
    """Verify CSV row <-> media file binding. Returns prov with explicit media_source_verified.

    Hard conflicts (byte mismatch vs report, duration mismatch, manifest mismatch, media
    replaced, cross-ID duplicate file) raise FlowError. Lack of trusted corroboration
    (filename + duration alone) returns source_verified=False / pending, never verified.
    """
    pid = csv_meta["platform_item_id"]
    if csv_meta.get("platform") != "douyin":
        raise FlowError("unsupported_platform", "仅支持抖音平台 ID 核验", stage="provenance")

    probe = media_probe or (lambda p, ff: probe_media(p, ff))

    if manual_video is not None:
        actual_path = Path(manual_video)
        if not actual_path.is_file():
            raise FlowError("media_file_missing", f"手工指定的媒体文件不存在：{actual_path.name}",
                            ["检查 --video 路径后重试"], stage="provenance")
        is_manual = True
    else:
        is_manual = False
        if not media_dirs:
            raise FlowError("media_file_missing", "未配置本地媒体目录（media_dirs 为空）",
                            ["配置媒体目录并放入 <ID>.mp4，或提供可信字幕"], stage="provenance",
                            details={"source_status": "missing_media"})
        candidates = [Path(d) / f"{pid}.mp4" for d in media_dirs]
        existing = [p for p in candidates if p.is_file()]
        if not existing:
            raise FlowError("media_file_missing",
                            f"媒体目录中未找到以平台 ID 命名的文件 {pid}.mp4",
                            [f"把对应视频放到配置媒体目录并命名为 {pid}.mp4"],
                            stage="provenance", details={"searched_dir_count": len(candidates)})
        actual_path = existing[0]
        if len(existing) > 1 and len({p.stat().st_size for p in existing}) > 1:
            raise FlowError("media_duplicate_conflict",
                            "多个媒体目录存在同名但字节数不同的文件，无法确定使用哪一个",
                            ["清理多余目录中的冲突副本，只保留一份"], stage="provenance")

    stem_matches = (actual_path.stem == pid)
    if is_manual and not stem_matches and not confirm_source and manifest_media_sha(upstream_manifest, pid) is None:
        raise FlowError(
            "source_pending_manual",
            f"手工文件「{actual_path.name}」的文件名与 CSV 平台 ID 不一致，且无上游清单哈希核验，标为待核对",
            ["核对文件归属后加 --confirm-source 显式确认，或提供可信 --manifest 哈希清单"],
            stage="provenance",
            details={"source_status": "pending", "source_verified": False, "file_name": actual_path.name})
    actual_bytes = actual_path.stat().st_size
    rinfo = report_status_for_id(report_path, pid)
    if rinfo["error_code"] in ("report_conflict", "report_failed_record", "report_bytes_invalid"):
        raise rinfo["error"]
    rec = rinfo["record"]
    if rec is not None and actual_bytes != rec["bytes"]:
        raise FlowError(
            "media_bytes_mismatch",
            f"文件字节数（{actual_bytes}）与报告中该 ID 记录字节数（{rec['bytes']}）不一致，疑似错片",
            ["不要按报告行序或猜测文件名匹配；换回本 ID 对应的原始下载文件"],
            stage="provenance", details={"actual_bytes": actual_bytes, "report_bytes": rec["bytes"]})

    probe_info = probe(actual_path, ffmpeg)
    media_sec = probe_info.get("media_seconds")
    csv_sec = csv_meta.get("csv_duration_sec")
    diff = None
    if media_sec is not None and csv_sec is not None:
        diff = round(media_sec - csv_sec, 3)
        if abs(diff) > duration_tolerance_sec:
            raise FlowError(
                "media_duration_mismatch",
                f"实测媒体时长（{media_sec}s）与 CSV 标注时长（{csv_sec}s）相差 {diff}s，超出容差 ±{duration_tolerance_sec}s",
                ["该文件内容与 CSV 该条收藏不符（如改名错配）；重新核对素材来源"],
                stage="provenance", details={"media_seconds": media_sec, "csv_duration_sec": csv_sec})

    digest = sha256_file(actual_path)
    m_sha = manifest_media_sha(upstream_manifest, pid)
    manifest_ok = (m_sha is not None and digest == m_sha)
    if m_sha is not None and not manifest_ok:
        raise FlowError("upstream_hash_mismatch",
                        "文件 SHA-256 与可信上游清单不一致",
                        ["使用上游清单对应的原始文件"], stage="provenance")

    # Manual file with a different filename must have manifest hash proof (or confirmation + note).
    if is_manual and not stem_matches and not manifest_ok:
        if not confirm_source:
            raise FlowError(
                "source_pending_manual",
                f"手工文件「{actual_path.name}」的文件名与 CSV 平台 ID 不一致，且无上游清单哈希核验，标为待核对",
                ["核对文件归属后加 --confirm-source 显式确认，或提供可信 --manifest 哈希清单"],
                stage="provenance",
                details={"source_status": "pending", "source_verified": False, "file_name": actual_path.name})
        if not confirm_note:
            raise FlowError(
                "source_pending_manual",
                "文件名 ID 不一致的手工媒体需人工确认说明（--confirm-note / usage_note）写明归属依据",
                ["补充确认说明后再执行"], stage="provenance",
                details={"source_status": "pending", "source_verified": False})

    if registry is not None:
        prev = registry.get(csv_meta["platform"], pid)
        owners = registry.find_sha_owner(digest)
        other_owners = [k for k in owners if k != f"{csv_meta['platform']}:{pid}"]
        if other_owners:
            raise FlowError("media_shared_across_ids",
                            "该文件哈希已被登记在另一个平台 ID 名下，同一文件不能同时绑定两个收藏",
                            ["检查是否把同一份媒体复制到了两个 ID 文件名"], stage="provenance")
        if prev and prev.get("sha256") and prev["sha256"] != digest and not accept_media_change:
            raise FlowError(
                "media_replaced",
                "该 ID 已登记的媒体文件 SHA-256 发生变化（已登记文件被替换）",
                ["核对文件是否被误覆盖；若确认是新的合法素材，加 --accept-media-change 显式重新登记（旧稿仍保留）"],
                stage="provenance", details={"previous_sha256": prev["sha256"], "current_sha256": digest})

    # Trusted media binding rule: report(200+bytes match + filename ID) OR manifest SHA-256 OR explicit confirmation.
    media_ok = False
    confirmation = None
    pending_reasons = []
    association = [
        "csv_aweme_id==share_link_id" if csv_meta.get("csv_aweme_id") == pid else "share_link_id",
        "platform==douyin",
        "filename_id_matches_csv_id" if stem_matches else "manual_filename_differs_from_id",
    ]
    if manifest_ok:
        media_ok = True
        association.append("upstream_manifest_sha256_match")
    elif rec is not None and stem_matches:
        media_ok = True
        association.append("report_matched_by_id_not_position")
        association.append(f"report_unique_200_mp4_bytes={rec['bytes']}")
    elif confirm_source and (stem_matches or bool(confirm_note)):
        media_ok = True
        association.append("human_confirmed_media_sha256")
        from datetime import datetime, timezone
        confirmation = {
            "type": "human_confirmation", "declared_by": declared_by,
            "note": confirm_note or "操作者显式确认该媒体文件归属此平台 ID",
            "confirmed_sha256": digest, "target": "media",
            "at": datetime.now(timezone.utc).isoformat(),
        }
    else:
        if not stem_matches:
            pending_reasons.append("filename_id_differs")
        if rec is None:
            pending_reasons.append(f"no_trusted_report_record:{rinfo.get('error_code')}")
        pending_reasons.append("filename_and_duration_alone_not_sufficient")

    if csv_sec is not None and media_sec is not None:
        association.append(f"duration_check_within_{duration_tolerance_sec}s")

    rights = make_rights(usage_basis, declared_by=declared_by, note=usage_note)
    media_info = {
        "file_name": actual_path.name,
        "path": str(actual_path),
        "sha256": digest,
        "bytes": actual_bytes,
        "media_seconds": media_sec,
        "csv_duration_sec": csv_sec,
        "duration_diff_sec": diff,
        "audio_streams": probe_info.get("audio_streams"),
        "video_streams": probe_info.get("video_streams"),
        "upstream_hash_verified": bool(manifest_ok),
        "media_source_verified": media_ok,
        "hash_scope_note": "首次计算的 SHA-256 只证明之后内容是否改变，不能单独证明来源或授权；报告核验也不含播放地址。",
    }
    prov = {
        "platform": "douyin",
        "platform_item_id": pid,
        "source_status": ("verified" if media_ok else "pending_source_check"),
        "source_verified": media_ok,
        "verified_result": media_ok,
        "media_source_verified": media_ok,
        "association_basis": association,
        "pending_reasons": pending_reasons,
        "confirmation": confirmation,
        "media": media_info,
        "content_rights": rights,
    }
    if registry is not None:
        registry.register("douyin", pid, {
            "sha256": digest, "bytes": actual_bytes, "media_seconds": media_sec,
            "usage_basis": usage_basis,
        })
    return prov
