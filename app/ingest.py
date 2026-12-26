"""Transcript ingest: trusted subtitles first, offline ASR fallback, versioned cache.

Key guarantees:
- Cache is checked BEFORE any transcription runs.
- Versions are immutable folders committed atomically; failures never overwrite
  ``current.json`` and never produce a fake ready transcript.
- ``has_text`` (there is text) and ``source_verified`` (source binding verified)
  are separate fields, as are ``source_verified`` and ``usage_basis``.
- No network access; faster-whisper runs with ``local_files_only=True``.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from app.provenance import (FlowError, Registry, build_subtitle_only_prov,
                            canonical_json, evaluate_text_trust, load_json_file,
                            report_status_for_id, save_json_atomic, sha256_file,
                            sha256_text)
from app.transcript import parse

PIPELINE_VERSION = "0.2.0-round2"

DEFAULT_ASR_PARAMS = {
    "language": "zh",
    "vad_filter": True,
    "beam_size": 5,
    "compute_type": "int8",
    "cpu_threads": 8,
    "prompt": None,  # never inherit job-hunting or other sample-specific prompts
}

_MODEL_CACHE: dict = {}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def decode_audio_pcm(video: Path, ffmpeg: str = "ffmpeg") -> tuple[bytes, float]:
    """Decode any local video to mono 16 kHz s16le PCM bytes via FFmpeg."""
    try:
        proc = subprocess.run(
            [ffmpeg, "-nostdin", "-v", "error", "-i", str(video),
             "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=1800)
    except FileNotFoundError as e:
        raise FlowError("ffmpeg_missing", "找不到 FFmpeg，无法抽取音频",
                        ["在配置中指定正确的 ffmpeg 可执行文件路径"], stage="asr") from e
    except subprocess.TimeoutExpired as e:
        raise FlowError("audio_decode_timeout", "音频解码超时",
                        ["检查视频文件是否损坏"], stage="asr") from e
    stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
    if proc.returncode != 0:
        low = stderr.lower()
        if "does not contain any stream" in low or "matches no streams" in low:
            raise FlowError("no_audio_track", "视频不含可解码音轨（FFmpeg 未找到音频流）",
                            ["确认视频带有口播音轨；纯画面素材不适合语音转写，请标记画面依赖"],
                            stage="asr", details={"ffmpeg_stderr_tail": stderr[-400:]})
        raise FlowError("audio_decode_failed", "FFmpeg 音频解码失败",
                        ["确认本地 MP4 完整可读、FFmpeg 可执行文件有效"],
                        stage="asr", details={"ffmpeg_stderr_tail": stderr[-400:]})
    pcm = proc.stdout or b""
    if not pcm:
        raise FlowError("no_audio_track", "解码后音频为空（无音轨或纯静音容器）",
                        ["换一条带有人声口播的素材，或如实记录为无口播素材"], stage="asr")
    seconds = round(len(pcm) / 2 / 16000.0, 3)
    return pcm, seconds


def whisper_transcribe(video: Path, model: Path, ffmpeg: str, params: dict,
                       pcm_provider: Callable[[Path, str], tuple[bytes, float]] = decode_audio_pcm,
                       ) -> tuple[list[dict], dict]:
    """Offline faster-whisper transcription from FFmpeg PCM (avoids PyAV metadata errors)."""
    import importlib
    np = importlib.import_module("numpy")
    fw = importlib.import_module("faster_whisper")
    ct2 = importlib.import_module("ctranslate2")

    t_dec = time.perf_counter()
    pcm, audio_sec = pcm_provider(video, ffmpeg)
    decode_sec = round(time.perf_counter() - t_dec, 3)
    audio = np.frombuffer(pcm, dtype="<i2").astype("float32") / 32768.0
    mkey = (str(Path(model).resolve()), params["compute_type"], int(params["cpu_threads"]))
    t0 = time.perf_counter()
    if mkey not in _MODEL_CACHE:
        _MODEL_CACHE[mkey] = fw.WhisperModel(
            str(model), device="cpu", compute_type=params["compute_type"],
            cpu_threads=int(params["cpu_threads"]), local_files_only=True)
    engine = _MODEL_CACHE[mkey]
    load_sec = round(time.perf_counter() - t0, 3)
    t1 = time.perf_counter()
    seg_iter, info = engine.transcribe(
        audio, language=params["language"], vad_filter=params["vad_filter"],
        beam_size=int(params["beam_size"]), initial_prompt=params.get("prompt"))
    segments = []
    for s in seg_iter:
        txt = (s.text or "").strip()
        if not txt:
            continue
        st = round(float(s.start), 3)
        en = round(float(s.end), 3)
        if en <= st:
            en = round(st + 0.05, 3)
        if segments and st < segments[-1]["start"]:
            st = segments[-1]["start"]
        seg = {"id": len(segments) + 1, "start": st, "end": en, "text": txt}
        if hasattr(s, "avg_logprob"):
            seg["avg_logprob"] = round(float(s.avg_logprob), 4)
        segments.append(seg)
    asr_sec = round(time.perf_counter() - t1, 3)
    extra = {
        "engine": "faster-whisper",
        "faster_whisper_version": getattr(fw, "__version__", "unknown"),
        "ctranslate2_version": getattr(ct2, "__version__", "unknown"),
        "audio_pcm_seconds": audio_sec,
        "decode_sec": decode_sec,
        "model_load_sec": load_sec,
        "asr_infer_sec": asr_sec,
        "detected_language": getattr(info, "language", None),
    }
    return segments, extra


_FP_CACHE: dict = {}


def model_fingerprint(model_dir: Path | None) -> dict:
    """Content-addressed fingerprint covering weights, tokenizer/vocab and config.

    Always hashes actual file bytes (no mtime-only memoization), so same-size content
    replacement always changes the fingerprint and invalidates cache.
    """
    if model_dir is None:
        return {"model_dir_name": None, "model_fingerprint": "no-model", "files": []}
    m = Path(model_dir)
    if not m.is_dir():
        return {"model_dir_name": m.name, "model_fingerprint": "missing-model-dir", "files": []}
    files_meta = []
    for f in sorted(m.iterdir(), key=lambda x: x.name):
        if f.is_file():
            files_meta.append({"name": f.name, "size": f.stat().st_size, "sha256": sha256_file(f)})
    cfg_sha = next((x["sha256"] for x in files_meta if x["name"] == "config.json"), None)
    fp_src = {"files": files_meta}
    return {"model_dir_name": m.name,
            "model_fingerprint": sha256_text(canonical_json(fp_src))[:24],
            "config_sha256": cfg_sha, "files": files_meta, "hash_method": "sha256_of_all_model_files"}


def find_subtitle(pid: str, subtitle_dirs: list[Path], explicit_text: Path | None = None) -> dict | None:
    """Return chosen subtitle descriptor or None (meaning: try offline ASR)."""
    exts = (".srt", ".vtt", ".txt")

    def load_candidate(p: Path, binding: str, explicit_kind: str | None) -> dict:
        try:
            raw = p.read_bytes().decode("utf-8-sig")
        except UnicodeDecodeError as e:
            raise FlowError("subtitle_decode_error",
                            f"字幕文件不是有效 UTF-8 编码：{p.name}",
                            ["用文本编辑器将字幕另存为 UTF-8 编码后重试"],
                            stage="subtitle") from e
        try:
            segs = parse(raw, p.suffix.lower())
        except ValueError as e:
            raise FlowError("subtitle_invalid", f"字幕解析失败（{p.name}）：{e}",
                            ["检查 SRT/VTT 时间轴或 TXT 段落格式；也可去掉 --text 改用离线转写"],
                            stage="subtitle") from e
        fmt = p.suffix.lower()
        default_kind = explicit_kind if explicit_kind else "unknown"
        return {
            "path": p, "format": fmt, "raw": raw, "segments": segs,
            "kind": default_kind, "sha256": sha256_text(raw),
            "method": {".srt": "subtitle_srt", ".vtt": "subtitle_vtt", ".txt": "subtitle_txt"}[fmt],
            "binding": binding,
            "binding_basis": ("filename_id_matches_aweme_id" if binding == "auto_id_filename"
                              else "user_explicit_text_path"),
        }

    if explicit_text is not None:
        p = Path(explicit_text)
        if not p.is_file():
            raise FlowError("subtitle_file_missing", f"指定的字幕文件不存在：{p.name}",
                            ["核对 --text 文件路径"], stage="subtitle")
        if p.suffix.lower() not in exts:
            raise FlowError("subtitle_ext_invalid", "字幕仅支持 .srt / .vtt / .txt",
                            ["转换字幕为 SRT、VTT 或 TXT"], stage="subtitle")
        if p.stem.isdigit() and p.stem != pid:
            raise FlowError("subtitle_id_mismatch",
                            f"字幕文件名 ID（{p.stem}）与收藏 ID（{pid}）不一致，疑似拿错字幕",
                            ["核对字幕文件是否属于该条收藏；不要使用其他视频的字幕"], stage="subtitle")
        return load_candidate(p, "explicit_user_path", None)

    for ext in exts:
        for d in subtitle_dirs:
            cand = Path(d) / f"{pid}{ext}"
            if cand.is_file():
                return load_candidate(cand, "auto_id_filename", None)
    return None


_UNSET = object()
STRONG_TEXT_BASIS = ("trusted_manifest_text_sha256_match", "human_confirmed_text_sha256")


def _segments_digest(segments: list) -> str:
    slim = [{"id": x.get("id"), "start": x.get("start"), "end": x.get("end"), "text": x.get("text")}
            for x in (segments or [])]
    return sha256_text(canonical_json(slim))


def _is_asr_record(tr: dict) -> bool:
    return tr.get("kind") == "asr" or tr.get("method") == "asr_offline"


def _asr_raw_from_segments(segments: list) -> str:
    return "\n".join(f"[{x['start']:.3f}-{x['end']:.3f}] {x['text']}" for x in (segments or []))


def has_strong_subtitle_basis(tr: dict) -> bool:
    if _is_asr_record(tr):
        return (tr.get("provenance") or {}).get("media_source_verified") is not False
    basis = set((tr.get("provenance") or {}).get("association_basis") or [])
    return any(b in basis for b in STRONG_TEXT_BASIS)


def write_integrity_sidecar(vdir: Path, tr_doc: dict) -> None:
    side = {
        "schema_version": 1, "version_id": tr_doc.get("version_id"),
        "platform": tr_doc.get("platform"), "platform_item_id": tr_doc.get("platform_item_id"),
        "method": tr_doc.get("method"), "format": tr_doc.get("format"),
        "raw_sha256": tr_doc.get("raw_sha256"),
        "segments_sha256": _segments_digest(tr_doc.get("segments") or []),
        "written_at": utc_now_iso(),
    }
    save_json_atomic(Path(vdir) / "integrity.json", side)


def transcript_integrity_status(tr: dict, version_dir: Path, platform: str | None = None,
                                pid: str | None = None, version_id: str | None = None) -> dict:
    """Verify actual content, identity and segments (not merely trusting self-reported JSON fields).

    Subtitles: raw SHA must match, raw re-parsed via exact parser must equal segments, and
    independent integrity.json sidecar (when present) must match both raw and segments.
    ASR: raw is a deterministic rendering of segments (checked both ways) + sidecar check.
    """
    if platform is not None and tr.get("platform") not in (None, platform):
        return {"ok": False, "reason": "platform_identity_mismatch", "rebuildable": False}
    if pid is not None and tr.get("platform_item_id") is not None and str(tr.get("platform_item_id")) != str(pid):
        return {"ok": False, "reason": "item_id_identity_mismatch", "rebuildable": False}
    if version_id is not None and tr.get("version_id") not in (None, version_id):
        return {"ok": False, "reason": "version_id_identity_mismatch", "rebuildable": False}
    raw = tr.get("raw")
    segs = tr.get("segments")
    if not isinstance(raw, str) or not isinstance(segs, list):
        return {"ok": False, "reason": "missing_raw_or_segments", "rebuildable": False}
    raw_sha_now = sha256_text(raw)
    if raw_sha_now != tr.get("raw_sha256"):
        return {"ok": False, "reason": "raw_sha256_mismatch", "rebuildable": False}
    side = load_json_file(Path(version_dir) / "integrity.json", None)
    if side is not None and (side.get("raw_sha256") != raw_sha_now
                             or side.get("version_id") not in (None, tr.get("version_id"))):
        # raw itself disagrees with independent record: do NOT repair from altered raw
        return {"ok": False, "reason": "integrity_sidecar_raw_mismatch", "rebuildable": False}
    seg_digest = _segments_digest(segs)
    if _is_asr_record(tr):
        side_seg_ok = (side is None or side.get("segments_sha256") == seg_digest)
        ok = (_asr_raw_from_segments(segs) == raw and side_seg_ok)
        return {"ok": ok, "reason": None if ok else "asr_segments_or_sidecar_mismatch", "rebuildable": False}
    try:
        reseg = parse(raw, tr.get("format") or ".txt")
    except Exception as e:
        return {"ok": False, "reason": f"raw_reparse_failed:{type(e).__name__}", "rebuildable": False}
    reseg_digest = _segments_digest(reseg)
    if seg_digest != reseg_digest or (side is not None and side.get("segments_sha256") != reseg_digest):
        rebuildable = (side is None or side.get("segments_sha256") == reseg_digest)
        return {"ok": False, "reason": "segments_differ_from_reparsed_raw",
                "rebuildable": rebuildable, "reseg_segments": reseg}
    return {"ok": True, "reason": None, "rebuildable": False, "segments_digest": seg_digest}


class Store:
    """Immutable version store with content-addressed cache and atomic current pointer.

    Verified versions live under items/<platform>/<id>/versions/<vid>/.
    Pending (unverified) previews live under pending/... and NEVER touch current.json
    or cache_index.json. Mutable presentation/rights live in items/<p>/<id>/presentation.json.
    """

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.cache_index_path = self.root / "cache_index.json"
        self.attempts_path = self.root / "attempts.jsonl"
        self.runs_dir = self.root / "runs"
        self.items_dir = self.root / "items"
        self.pending_root = self.root / "pending"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.items_dir.mkdir(parents=True, exist_ok=True)
        self.registry = Registry(self.root)

    def item_dir(self, platform: str, item_id: str) -> Path:
        return self.items_dir / platform / str(item_id)

    def version_dir(self, platform: str, item_id: str, version_id: str) -> Path:
        return self.item_dir(platform, item_id) / "versions" / version_id

    def get_current(self, platform: str, item_id: str) -> dict | None:
        p = self.item_dir(platform, item_id) / "current.json"
        if not p.is_file():
            return None
        cur = json.loads(p.read_text(encoding="utf-8"))
        td = self.version_dir(platform, item_id, cur["version_id"]) / "transcript.json"
        if not td.is_file():
            return None
        cur["transcript"] = json.loads(td.read_text(encoding="utf-8"))
        cur["version_dir"] = str(td.parent)
        return cur

    def _append_attempt(self, rec: dict) -> None:
        with self.attempts_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}-{time.time_ns() % 1000000}"
        save_json_atomic(self.runs_dir / f"{run_id}.json", rec)

    def load_presentation(self, platform: str, item_id: str) -> dict | None:
        p = self.item_dir(platform, item_id) / "presentation.json"
        if not p.is_file():
            return None
        return json.loads(p.read_text(encoding="utf-8"))

    def save_presentation(self, platform: str, item_id: str, pres: dict) -> None:
        save_json_atomic(self.item_dir(platform, item_id) / "presentation.json", pres)

    def commit_version(self, platform: str, item_id: str, cache_key: str,
                       payload: dict, subtitle_src: Path | None, pres: dict | None = None) -> tuple[str, Path, bool]:
        from app.reader import write_reader

        vid = "v" + sha256_text(canonical_json({"cache_key": cache_key, "raw": payload["raw"]}))[:16]
        versions_root = self.item_dir(platform, item_id) / "versions"
        versions_root.mkdir(parents=True, exist_ok=True)
        final_dir = versions_root / vid
        need_repair = False
        if final_dir.exists():
            ex_p = final_dir / "transcript.json"
            ok_exist = False
            if ex_p.is_file():
                try:
                    ex = json.loads(ex_p.read_text(encoding="utf-8"))
                    st_ex = transcript_integrity_status(ex, final_dir, platform=platform, pid=item_id, version_id=vid)
                    ok_exist = (ex.get("raw_sha256") == payload["raw_sha256"]
                                and ex.get("cache_key") == cache_key
                                and (ex.get("provenance") or {}).get("source_verified", False)
                                    == (payload.get("provenance") or {}).get("source_verified", False)
                                and _segments_digest(ex.get("segments") or []) == _segments_digest(payload.get("segments") or [])
                                and st_ex.get("ok") and has_strong_subtitle_basis(ex))
                except Exception:
                    ok_exist = False
            need_repair = not ok_exist
        created = not final_dir.exists()
        if created:
            tmp_dir = versions_root / f".tmp-{vid}-{os.getpid()}"
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir)
            tmp_dir.mkdir(parents=True)
            try:
                doc = dict(payload)
                doc["version_id"] = vid
                (tmp_dir / "transcript.json").write_text(
                    json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
                write_integrity_sidecar(tmp_dir, doc)
                if subtitle_src is not None and Path(subtitle_src).is_file():
                    shutil.copyfile(subtitle_src, tmp_dir / f"source{doc['format']}")
                os.rename(tmp_dir, final_dir)
            except Exception:
                if tmp_dir.exists():
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                raise
        if need_repair:
            # Atomic file-level repair of a corrupted/tampered transcript.json for this content address
            # (does not touch note.json or source subtitle copy in the same version folder).
            doc = dict(payload)
            doc["version_id"] = vid
            save_json_atomic(final_dir / "transcript.json", doc)
            write_integrity_sidecar(final_dir, doc)
        pres_doc = dict(pres or build_presentation_from_transcript(payload))
        pres_doc["updated_at"] = utc_now_iso()
        self.save_presentation(platform, item_id, pres_doc)
        write_reader(final_dir / "transcript.json", final_dir / "reader.html", state=pres_doc)
        if created:
            cache_index = load_json_file(self.cache_index_path, {})
            cache_index[cache_key] = vid
            save_json_atomic(self.cache_index_path, cache_index)
        save_json_atomic(self.item_dir(platform, item_id) / "current.json", {
            "version_id": vid, "cache_key": cache_key, "status": payload["status"],
            "updated_at": utc_now_iso(),
            "usage_basis": pres_doc.get("usage_basis"),
            "visual_dependent": pres_doc.get("visual_dependent"), "visual_note": pres_doc.get("visual_note", ""),
            "source_verified": True,
        })
        return vid, final_dir, created

    def commit_pending(self, platform: str, item_id: str, payload: dict,
                       subtitle_src: Path | None, pres: dict | None = None) -> tuple[Path, Path]:
        """Write a quarantined pending preview. Never updates verified store/cache/current."""
        from app.reader import write_reader
        digest = sha256_text(canonical_json({"raw": payload["raw"], "prov": payload.get("provenance", {}).get("pending_reasons")}))
        pdir = self.pending_root / platform / str(item_id) / ("p" + digest[:16])
        tmp_dir = pdir.parent / f".tmp-{pdir.name}-{os.getpid()}"
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            doc = dict(payload)
            doc["version_id"] = None
            doc["pending_id"] = pdir.name
            (tmp_dir / "transcript.json").write_text(
                json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
            if subtitle_src is not None and Path(subtitle_src).is_file():
                shutil.copyfile(subtitle_src, tmp_dir / f"source{doc['format']}")
            if pdir.exists():
                shutil.rmtree(pdir, ignore_errors=True)
            os.rename(tmp_dir, pdir)
        except Exception:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)
            raise
        write_reader(pdir / "transcript.json", pdir / "reader.html", state=pres)
        return pdir, pdir / "reader.html"

    def rewrite_verified_from_payload(self, platform: str, item_id: str, version_id: str,
                                      payload: dict) -> Path:
        """Atomically restore clean transcript.json + integrity sidecar from fresh trusted input.

        Preserves note.json and original subtitle copy in the version directory; re-renders reader.
        """
        from app.reader import write_reader
        vdir = self.version_dir(platform, item_id, version_id)
        if not vdir.is_dir():
            raise FlowError("version_not_found", f"待修复版本目录不存在：{version_id}", [], stage="ingest")
        doc = dict(payload)
        doc["version_id"] = version_id
        save_json_atomic(vdir / "transcript.json", doc)
        write_integrity_sidecar(vdir, doc)
        pres = self.load_presentation(platform, item_id)
        write_reader(vdir / "transcript.json", vdir / "reader.html", state=pres)
        return vdir / "transcript.json"

    def _verified_media_info(self, tr: dict) -> dict | None:
        prov = tr.get("provenance") or {}
        m = prov.get("media") or {}
        m_flag = prov.get("media_source_verified")
        if m_flag is None:
            m_flag = bool(m.get("path") and (prov.get("source_verified") or tr.get("source_verified")))
        if m_flag and m.get("sha256"):
            return m
        return None

    def _match_media_candidate(self, cand, m_info: dict | None) -> str | None:
        """Return candidate path string ONLY if file exists and sha256/size matches verified media."""
        if not cand or not m_info or not m_info.get("sha256"):
            return None
        p = Path(str(cand))
        if not p.is_file():
            return None
        try:
            if m_info.get("bytes") is not None and p.stat().st_size != m_info["bytes"]:
                return None
            if sha256_file(p) != m_info["sha256"]:
                return None
        except OSError:
            return None
        return str(p)

    def _check_version_integrity(self, tr: dict, vdir: Path, platform: str, pid: str, vid: str,
                                 context: str) -> None:
        st = transcript_integrity_status(tr, vdir, platform=platform, pid=pid, version_id=vid)
        if not st["ok"]:
            self._append_attempt({
                "type": "integrity_anomaly", "recorded_at": utc_now_iso(), "context": context,
                "platform": platform, "platform_item_id": str(pid), "version_id": vid,
                "ok": False, "source_verified": False, "reason": st["reason"],
            })
            raise FlowError("transcript_integrity_mismatch",
                            f"版本 {vid} 原稿内容/分段/身份完整性校验未通过（{st['reason']}），拒绝展示、附摘要或刷新",
                            ["重新从可信字幕清单或原始来源重建该版本，勿使用被改动的本地文件"],
                            stage="ingest")
        if not has_strong_subtitle_basis(tr):
            self._append_attempt({
                "type": "integrity_anomaly", "recorded_at": utc_now_iso(), "context": context,
                "platform": platform, "platform_item_id": str(pid), "version_id": vid,
                "ok": False, "source_verified": False, "reason": "legacy_or_weak_text_basis",
            })
            raise FlowError("legacy_subtitle_source_untrusted",
                            f"版本 {vid} 仅具旧式文件名+MP4报告等弱文本依据，刷新或附笔记不能升级来源",
                            ["提供含 text_sha256 的可信清单或 --confirm-source 重新运行核验"], stage="provenance")

    def _resolve_display_video_for_tr(self, tr: dict, old_rvp: str | None, pid: str,
                                      media_dirs: list | None = None, explicit: object = _UNSET) -> tuple[str | None, str | None]:
        """Shared media fingerprint check for attach_note / refresh_presentation."""
        m_info = self._verified_media_info(tr)
        if explicit is not _UNSET:
            if explicit is None:
                return None, None
            matched = self._match_media_candidate(explicit, m_info)
            if matched:
                return matched, None
            return None, ("本次指定或传入的视频未通过已核验媒体指纹匹配（文件缺失、大小或内容已改变、无已核验媒体记录），已移除播放器；文字原稿未改动。")
        cands = [old_rvp, (m_info or {}).get("path")] + [str(Path(d) / f"{pid}.mp4") for d in (media_dirs or [])]
        for c in cands:
            matched = self._match_media_candidate(c, m_info)
            if matched:
                return matched, None
        had_ref = bool(old_rvp or (m_info or {}).get("path") or media_dirs)
        if had_ref:
            return None, ("本机视频缺失、内容已被替换或指纹与已核验记录不一致，已移除本页播放器；文字原稿未改动，仍可正常阅读。")
        return None, None

    def refresh_presentation(self, platform: str, pid: str, usage_basis: str | None = None,
                             usage_note: str | None = None, declared_by: str = "local_flow_refresh",
                             visual_dependent: str | None = None, visual_note: str | None = None,
                             version_id: str | None = None, resolved_video_path=_UNSET,
                             media_dirs: list | None = None) -> dict:
        """Update ONLY presentation.json / current.json / reader.html (no ASR, no transcript rewrite).

        Verifies transcript content integrity and media fingerprint before attaching any video.
        """
        from app.provenance import make_rights
        from app.reader import write_reader
        cur = self.get_current(platform, pid)
        vid = version_id or (cur or {}).get("version_id")
        if not vid:
            raise FlowError("no_current_version", f"{platform}/{pid} 尚无已核验当前版本，无法刷新展示信息",
                            ["先完成一次已核验的字幕或视频处理"], stage="presentation")
        vdir = self.version_dir(platform, pid, vid)
        tpath = vdir / "transcript.json"
        if not tpath.is_file():
            raise FlowError("version_not_found", f"找不到版本 {vid} 的 transcript.json", [], stage="presentation")
        tr = json.loads(tpath.read_text(encoding="utf-8"))
        self._check_version_integrity(tr, vdir, platform, pid, vid, context="refresh_presentation")

        old_pres = self.load_presentation(platform, pid) or {}
        ub = usage_basis if usage_basis is not None else old_pres.get("usage_basis", "unverified")
        unote = usage_note if usage_note is not None else (old_pres.get("usage_note") or "")
        rights = make_rights(ub, declared_by=old_pres.get("declared_by") or declared_by, note=unote)
        vis = visual_dependent if visual_dependent is not None else old_pres.get("visual_dependent", "未知")
        vnote = visual_note if visual_note is not None else (old_pres.get("visual_note") or "")
        rvp, det_notice = self._resolve_display_video_for_tr(
            tr, old_pres.get("resolved_video_path"), pid, media_dirs=media_dirs, explicit=resolved_video_path)
        pres = make_presentation_doc(rights, vis, vnote, rvp)
        pres["media_detached_notice"] = det_notice
        pres["updated_at"] = utc_now_iso()
        self.save_presentation(platform, pid, pres)
        if cur and cur.get("version_id") == vid:
            cur_doc = dict(cur)
            cur_doc["usage_basis"] = pres["usage_basis"]
            cur_doc["visual_dependent"] = vis
            cur_doc["visual_note"] = vnote
            save_json_atomic(self.item_dir(platform, pid) / "current.json", cur_doc)
        rp = vdir / "reader.html"
        write_reader(tpath, rp, note=None, state=pres)
        return {"ok": True, "version_id": vid, "usage_basis": pres["usage_basis"],
                "visual_dependent": vis, "visual_note": vnote, "presentation": pres,
                "reader_html": str(rp), "asr_calls_this_run": 0,
                "media_attached": rvp is not None, "media_detached_notice": det_notice,
                "resolved_video_path": rvp}

    def attach_note(self, platform: str, item_id: str, version_id: str, note: dict) -> Path:
        from app.reader import write_reader

        if not version_id or not str(version_id).startswith("v"):
            raise FlowError("pending_not_verified_summary", "待核对或空版本不能附加摘要结论",
                            ["先完成来源核验生成已核验版本，再附摘要"], stage="summary")
        vdir = self.version_dir(platform, item_id, version_id)
        if self.items_dir.resolve() not in vdir.resolve().parents:
            raise FlowError("version_outside_verified_store", "目标目录不在已核验版本库内",
                            ["仅对已核验版本附加摘要"], stage="summary")
        tpath = vdir / "transcript.json"
        if not tpath.is_file():
            raise FlowError("version_not_found", "找不到指定的原稿版本，无法附加摘要",
                            ["先确认原稿版本已生成成功"], stage="summary")
        tr = json.loads(tpath.read_text(encoding="utf-8"))
        prov_src_ok = (tr.get("provenance") or {}).get("source_verified", tr.get("source_verified", False))
        if not prov_src_ok:
            raise FlowError("pending_not_verified_summary", "来源未核验版本不能附加已核验摘要",
                            ["先核验来源"], stage="summary")
        self._check_version_integrity(tr, vdir, platform, item_id, version_id, context="attach_note")
        validate_note(note, tr)
        save_json_atomic(vdir / "note.json", note)
        old_pres = self.load_presentation(platform, item_id) or build_presentation_from_transcript(tr)
        rvp, det_notice = self._resolve_display_video_for_tr(
            tr, old_pres.get("resolved_video_path"), item_id, media_dirs=None, explicit=_UNSET)
        state = dict(old_pres, resolved_video_path=rvp, media_detached_notice=det_notice)
        write_reader(tpath, vdir / "reader.html", state=state)
        return vdir / "note.json"


def build_presentation_from_transcript(payload: dict) -> dict:
    prov = payload.get("provenance") or {}
    rights = prov.get("content_rights") or {}
    qf = payload.get("quality_flags") or {}
    vis = qf.get("visual_dependent", "未知")
    media_path = (prov.get("media") or {}).get("path") if prov.get("media_source_verified") else None
    return {
        "usage_basis": rights.get("usage_basis", prov.get("usage_basis", "unverified")),
        "usage_note": rights.get("note", ""),
        "declared_by": rights.get("declared_by", "record"),
        "content_rights": rights,
        "visual_dependent": vis,
        "visual_note": qf.get("visual_dependence_note", ""),
        "resolved_video_path": media_path,
    }


def evidence_sufficient_default(visual_dependent: str) -> bool:
    """Only explicit '否' may default to sufficient; '未知' is NEVER sufficient by default."""
    return visual_dependent == "否"


def _norm(s: str) -> str:
    return "".join(str(s).split())


def validate_note(note: dict, transcript: dict) -> None:
    if not isinstance(note, dict):
        raise FlowError("note_invalid", "摘要笔记必须是 JSON 对象", stage="summary")
    prov_src_ok = (transcript.get("provenance") or {}).get("source_verified",
                                                       transcript.get("source_verified", False))
    if transcript.get("status") == "pending_source_check" or not prov_src_ok:
        raise FlowError("pending_not_verified_summary", "待核对原稿未通过来源核验，不能生成已核验摘要结论",
                        ["先完成来源核验（报告/可信清单/人工确认）"], stage="summary")
    if transcript.get("status") != "ready" or not transcript.get("segments"):
        raise FlowError("no_transcript_no_summary", "该版本无有效文稿（无稿不生成结论）",
                        ["先获得可用字幕或离线转写原稿，再撰写摘要"], stage="summary")
    if note.get("transcript_version_id") != transcript.get("version_id"):
        raise FlowError("note_version_mismatch",
                        "摘要引用的原稿版本号与当前版本不一致，拒绝错配绑定",
                        ["为该原稿版本重新核对并生成 note.json，不要跨版本复用旧摘要"], stage="summary")
    if not str(note.get("author") or "").strip() or not str(note.get("method") or "").strip():
        raise FlowError("note_missing_author", "摘要必须记录撰写者与撰写方式（author / method）",
                        ["填写真实撰写者、撰写方式及是否自动生成"], stage="summary")
    if not isinstance(note.get("auto_generated"), bool) or not isinstance(note.get("human_involved"), bool):
        raise FlowError("note_missing_flags", "摘要必须明确 auto_generated 与 human_involved 布尔值",
                        ["如实标注是否自动生成、是否有人工参与"], stage="summary")
    for key in ("viewpoints", "evidence", "limitations", "review_points"):
        if not isinstance(note.get(key), list):
            raise FlowError("note_structure_invalid", f"摘要结构缺少数组字段 {key}（观点/证据/限定/回看位置）",
                            ["按通用模板补齐 viewpoints/evidence/limitations/review_points"], stage="summary")

    segs = {s["id"]: s for s in transcript["segments"]}
    ordered_ids = [s["id"] for s in transcript["segments"]]

    def check_cite(c: dict, where: str) -> None:
        sid = c.get("segment_id")
        if not isinstance(sid, int) or sid not in segs:
            raise FlowError("note_cite_missing_segment", f"{where} 引用了不存在的段落号 {sid}",
                            ["核对 segment_id 必须来自当前原稿版本"], stage="summary")
        eid = c.get("end_segment_id", sid)
        if not isinstance(eid, int) or eid not in segs or eid < sid:
            raise FlowError("note_cite_range_invalid", f"{where} 的 end_segment_id 不合法",
                            ["end_segment_id 应为同版本内不小于 segment_id 的段落号"], stage="summary")
        if "start" in c and c["start"] is not None and segs[sid].get("start") is not None:
            if abs(float(c["start"]) - float(segs[sid]["start"])) > 0.5:
                raise FlowError("note_cite_time_mismatch", f"{where} 的时间点与原稿段落不一致",
                                ["使用原稿 segment 的起始秒数"], stage="summary")
        if c.get("quote"):
            i1, i2 = ordered_ids.index(sid), ordered_ids.index(eid)
            span_text = "".join(segs[i]["text"] for i in ordered_ids[i1:i2 + 1])
            if _norm(c["quote"]) not in _norm(span_text):
                raise FlowError("note_quote_not_verbatim",
                                f"{where} 的引文不是所引原稿段落的原文子串：{str(c['quote'])[:40]}",
                                ["逐字摘录原稿文本作为 quote，不要改写后冒充原文"], stage="summary")

    for v in note["viewpoints"]:
        if not str(v.get("text") or "").strip():
            raise FlowError("note_viewpoint_empty", "观点 text 不能为空", stage="summary")
        cites = v.get("citations")
        if not isinstance(cites, list) or not cites:
            raise FlowError("note_viewpoint_no_cite", "每条观点必须至少带一条原稿引用 citations",
                            ["为观点附上 segment_id 与原稿 quote"], stage="summary")
        for c in cites:
            check_cite(c, "观点引用")

    for e in note["evidence"]:
        if not str(e.get("claim") or e.get("text") or "").strip():
            raise FlowError("note_evidence_empty", "证据条目需要 claim 或 text 说明",
                            ["写明该证据支持什么事实"], stage="summary")
        check_cite(e, "证据")

    for r in note["review_points"]:
        if not isinstance(r.get("segment_id"), int) or r["segment_id"] not in segs:
            raise FlowError("note_review_bad_segment", "回看位置的 segment_id 不在当前原稿中",
                            ["使用当前原稿真实段落号"], stage="summary")

    spots = note.get("verification", {}).get("spot_checks", [])
    if spots:
        for sp in spots:
            if sp.get("position") not in ("开头", "中间", "结尾"):
                raise FlowError("note_spot_position_invalid", "抽查位置须为 开头/中间/结尾",
                                ["按开头、中间、结尾标注抽查位置"], stage="summary")
            if sp.get("segment_id") not in segs:
                raise FlowError("note_spot_bad_segment", "抽查记录的 segment_id 不存在",
                                ["核对抽查段落号"], stage="summary")


def attach_spotchecks_default() -> dict:
    return {"method": "executor_spotcheck_start_middle_end", "spot_checks": []}


def estimate_cloud_cost(audio_seconds: float, input_tokens: int | float, output_tokens: int | float,
                        asr_price_per_sec: float = 0.00008,
                        input_price_per_mtok: float = 0.8,
                        output_price_per_mtok: float = 2.0) -> dict:
    """Pure-arithmetic cloud scenario estimate. Never calls or uploads anything.

    Two scenarios are always reported separately: existing transcript vs ASR needed.
    """
    audio_seconds = max(0.0, float(audio_seconds))
    in_tok = max(0.0, float(input_tokens))
    out_tok = max(0.0, float(output_tokens))
    asr_full = audio_seconds * asr_price_per_sec
    text_full = (in_tok / 1_000_000.0) * input_price_per_mtok + (out_tok / 1_000_000.0) * output_price_per_mtok
    rates = {"asr_price_per_sec": asr_price_per_sec, "input_price_per_mtok": input_price_per_mtok,
             "output_price_per_mtok": output_price_per_mtok, "currency": "CNY"}
    return {
        "mode": "scenario_estimate_only_no_upload",
        "inputs": {"audio_seconds": round(audio_seconds, 3), "input_tokens": in_tok,
                   "output_tokens": out_tok},
        "rates": rates,
        "scenario_with_existing_transcript": {
            "label": "现成稿（无需云转写，仅文本摘要）",
            "asr_cost": 0.0, "text_cost": round(text_full, 6),
            "total_cost": round(text_full, 6)},
        "scenario_missing_transcript": {
            "label": "缺稿（需云转写 + 文本摘要）",
            "asr_cost": round(asr_full, 6), "text_cost": round(text_full, 6),
            "total_cost": round(asr_full + text_full, 6)},
    }


def make_presentation_doc(rights: dict, visual_dependent: str, visual_note: str,
                          resolved_video_path: str | None) -> dict:
    return {
        "usage_basis": rights["usage_basis"],
        "usage_note": rights.get("note", ""),
        "declared_by": rights.get("declared_by", "local_config"),
        "content_rights": rights,
        "visual_dependent": visual_dependent,
        "visual_note": visual_note or "",
        "evidence_sufficient_by_default": evidence_sufficient_default(visual_dependent),
        "resolved_video_path": resolved_video_path,
        "updated_at": utc_now_iso(),
    }


def _resolve_verified_video_path(store: Store, platform: str, item_id: str,
                                expected_sha: str | None, expected_bytes: int | None,
                                old_path: str | None, media_dirs: list[Path],
                                prov: dict) -> str | None:
    """Pick a currently verified video path by re-hashing; never link an unverified file."""
    if prov.get("media_source_verified") and prov.get("media", {}).get("sha256"):
        p = prov["media"]["path"]
        exp = expected_sha or prov["media"]["sha256"]
        if p and Path(p).is_file() and (expected_bytes is None or Path(p).stat().st_size == expected_bytes) and sha256_file(Path(p)) == exp:
            return str(Path(p))
    if not expected_sha:
        return None
    cands = []
    for d in media_dirs or []:
        cp = Path(d) / f"{item_id}.mp4"
        if cp.is_file():
            cands.append(cp)
    if old_path and Path(old_path).is_file() and Path(old_path) not in cands:
        cands.append(Path(old_path))
    for c in cands:
        if expected_bytes is not None and c.stat().st_size != expected_bytes:
            continue
        if sha256_file(c) == expected_sha:
            return str(c)
    return None


def process_item(
    store: Store,
    csv_meta: dict,
    prov: dict,
    model: Path | None,
    ffmpeg: str = "ffmpeg",
    subtitle_dirs: list[Path] | None = None,
    explicit_text: Path | None = None,
    kind: str | None = None,
    asr_params_override: dict | None = None,
    asr_enabled: bool = True,
    transcribe_fn: Callable | None = None,
    pcm_provider: Callable | None = None,
    visual_dependent: str = "未知",
    visual_note: str = "",
    media_dirs: list[Path] | None = None,
    report_path: Path | None = None,
    upstream_manifest: dict | None = None,
    confirm_source: bool = False,
    confirm_note: str = "",
    declared_by: str = "local_config",
) -> dict:
    """Run one item end-to-end with consistent trust checks on fresh and cached paths."""
    t_start = time.perf_counter()
    pid = str(csv_meta["platform_item_id"])
    platform = csv_meta["platform"]
    model = Path(model) if model else None
    rights_now = prov["content_rights"]
    usage_basis_now = rights_now["usage_basis"]
    sub_dirs = list(subtitle_dirs or [])

    # 1) Subtitle resolution: explicit errors raise (never silently switch files).
    rejected_subtitles = []
    sub = None
    auto_hashes: set[str] = set()
    if explicit_text is not None:
        sub = find_subtitle(pid, [], explicit_text=explicit_text)
        sub["binding"] = "explicit_user_path"
        if kind:
            sub["kind"] = kind
        # still count distinct decodable auto subtitles to detect ambiguity for unconfirmed text
        for ext in (".srt", ".vtt", ".txt"):
            for d in sub_dirs:
                cand = Path(d) / f"{pid}{ext}"
                if cand.is_file():
                    try:
                        c_sub = find_subtitle(pid, [], explicit_text=cand)
                        auto_hashes.add(c_sub["sha256"])
                    except FlowError:
                        pass
    else:
        valid_auto = []
        for ext in (".srt", ".vtt", ".txt"):
            for d in sub_dirs:
                cand = Path(d) / f"{pid}{ext}"
                if cand.is_file():
                    try:
                        c_sub = find_subtitle(pid, [], explicit_text=cand)
                        c_sub["binding"] = "auto_id_filename"
                        c_sub["binding_basis"] = "filename_id_matches_aweme_id"
                        valid_auto.append(c_sub)
                        auto_hashes.add(c_sub["sha256"])
                    except FlowError as e:
                        rejected_subtitles.append({"file_name": cand.name, "error": e.to_dict()})
        if valid_auto:
            from app.provenance import manifest_text_sha
            man_sha = manifest_text_sha(upstream_manifest, pid)
            man_matches = [c for c in valid_auto if c["sha256"] == man_sha] if man_sha is not None else []
            if man_sha is not None and len(man_matches) == 1:
                sub = man_matches[0]
                auto_hashes = {sub["sha256"]}
            else:
                sub = valid_auto[0]
            if kind:
                sub["kind"] = kind

    # 2) Subtitle branch: evaluate CURRENT text trust on every call (fresh and cached).
    if sub is not None:
        text_trust = evaluate_text_trust(
            sub, pid, report_status_for_id(report_path, pid),
            upstream_manifest=upstream_manifest, confirm_source=confirm_source,
            confirm_note=confirm_note, declared_by=declared_by,
            auto_distinct_hashes=len(auto_hashes))
        prov_sub = build_subtitle_only_prov(
            csv_meta, usage_basis=usage_basis_now, usage_note=rights_now.get("note", ""),
            declared_by=declared_by, report_path=report_path,
            media_conflict=prov.get("media_conflict"), text_trust=text_trust)
        prov_sub["content_rights"] = rights_now
        prov_sub["canonical_url"] = prov.get("canonical_url")
        prov_sub["csv_ref"] = prov.get("csv_ref")
        prov_sub["rejected_subtitles"] = rejected_subtitles

        media_ok_now = bool(prov.get("media_source_verified") and prov.get("media", {}).get("path")
                            and Path(prov["media"]["path"]).is_file())
        if media_ok_now:
            prov_sub["media"] = prov["media"]
            prov_sub["media_source_verified"] = True
            prov_sub["media"]["media_source_verified"] = True
            prov_sub["media_conflict"] = None

        if not text_trust["subtitle_source_verified"]:
            pres = make_presentation_doc(rights_now, visual_dependent, visual_note, None)
            is_man_mismatch = bool(text_trust.get("manifest_text_mismatch"))
            pend_code = "subtitle_manifest_hash_mismatch" if is_man_mismatch else "source_pending_text"
            pend_msg = ("字幕内容哈希与可信清单 text_sha256 不匹配：不判已核验，隔离保留文本预览供核对"
                        if is_man_mismatch else
                        "文本仅有文件名或未获人工确认/可信清单佐证，标为待核对，不进入已核验版本库")
            payload = {
                "schema_version": 1, "pipeline_version": PIPELINE_VERSION,
                "platform": platform, "platform_item_id": pid,
                "status": "pending_source_check", "has_text": True,
                "source_verified": False, "verified_result": False,
                "subtitle_source_verified": False, "media_source_verified": media_ok_now,
                "kind": sub["kind"],
                "kind_label": {"author": "作者原稿", "auto": "平台自动字幕", "asr": "机器转写", "unknown": "未知"}[sub["kind"]],
                "method": sub["method"], "format": sub["format"],
                "raw": sub["raw"], "raw_sha256": sub["sha256"], "segments": sub["segments"],
                "title": csv_meta.get("title") or "", "author_name": csv_meta.get("author") or "",
                "provenance": prov_sub,
                "processing": {"engine": "subtitle", "asr_params": None},
                "quality_flags": {
                    "visual_dependent": visual_dependent, "visual_dependence_note": visual_note,
                    "evidence_sufficient_by_default": False,
                },
                "timing": {"created_at": utc_now_iso(), "decode_sec": 0.0, "asr_sec": 0.0},
                "failure": {"code": pend_code,
                            "message": pend_msg,
                            "recovery": ["核对文本归属后加 --confirm-source 显式确认，或提供含 text_sha256 的可信清单"],
                            "details": {"pending_reasons": text_trust["pending_reasons"]}},
            }
            pdir, phtml = store.commit_pending(platform, pid, payload, sub["path"], pres)
            elapsed = round(time.perf_counter() - t_start, 4)
            rec = {
                "type": "run", "recorded_at": utc_now_iso(), "status": "pending_source_check",
                "ok": False, "pending": True, "has_text": True, "source_verified": False,
                "media_source_verified": media_ok_now, "subtitle_source_verified": False,
                "cache_hit": False, "asr_calls_this_run": 0, "version_id": None,
                "pending_dir": str(pdir), "version_dir": str(pdir), "reader_html": str(phtml),
                "transcript_json": str(pdir / "transcript.json"), "elapsed_sec": elapsed,
                "platform": platform, "platform_item_id": pid,
                "method": sub["method"], "kind": sub["kind"],
                "usage_basis": usage_basis_now,
                "output_chars": sum(len(s["text"]) for s in sub["segments"]),
                "pending_reasons": text_trust["pending_reasons"],
                "error": payload["failure"],
            }
            store._append_attempt(rec)
            return rec

        # Trusted subtitle path: version payload (immutable) + separate mutable presentation.
        params = dict(DEFAULT_ASR_PARAMS)
        params.update(asr_params_override or {})
        cache_material = {
            "pipeline_version": PIPELINE_VERSION, "platform": platform, "item_id": pid,
            "media_sha256": prov_sub["media"]["sha256"] if media_ok_now else None,
            "subtitle_sha256": sub["sha256"], "kind": sub["kind"],
            "model_fingerprint": "subtitle-only", "asr_params": None,
        }
        cache_key = sha256_text(canonical_json(cache_material))
        resolved_vid = (prov_sub["media"]["path"] if media_ok_now else None)
        pres = make_presentation_doc(rights_now, visual_dependent, visual_note, resolved_vid)

        payload = {
            "schema_version": 1, "pipeline_version": PIPELINE_VERSION, "cache_key": cache_key,
            "platform": platform, "platform_item_id": pid, "status": "ready", "has_text": True,
            "source_verified": True, "verified_result": True,
            "subtitle_source_verified": True, "media_source_verified": media_ok_now,
            "kind": sub["kind"],
            "kind_label": {"author": "作者原稿", "auto": "平台自动字幕", "asr": "机器转写", "unknown": "未知"}[sub["kind"]],
            "method": sub["method"], "format": sub["format"],
            "raw": sub["raw"], "raw_sha256": sub["sha256"], "segments": sub["segments"],
            "title": csv_meta.get("title") or "", "author_name": csv_meta.get("author") or "",
            "provenance": prov_sub,
            "processing": {"engine": "subtitle", "asr_params": None, "ffmpeg_name": Path(str(ffmpeg)).name},
            "quality_flags": {
                "visual_dependent": visual_dependent, "visual_dependence_note": visual_note,
                "machine_text_unproofread": False,
                "evidence_sufficient_by_default": evidence_sufficient_default(visual_dependent),
            },
            "timing": {"created_at": utc_now_iso(), "decode_sec": 0.0, "asr_sec": 0.0, "model_load_sec": 0.0},
            "failure": None,
        }
        kind_used = sub["kind"]

        cache_index = load_json_file(store.cache_index_path, {})
        hit_vid = cache_index.get(cache_key)
        if hit_vid:
            vdir = store.version_dir(platform, pid, hit_vid)
            tpath = vdir / "transcript.json"
            if tpath.is_file():
                tr = json.loads(tpath.read_text(encoding="utf-8"))
                cached_prov = tr.get("provenance") or {}
                if (tr.get("status") == "ready" and tr.get("cache_key") == cache_key
                        and tr.get("raw_sha256") == sub["sha256"]
                        and cached_prov.get("source_verified") is True
                        and has_strong_subtitle_basis(tr)):
                    st = transcript_integrity_status(tr, vdir, platform=platform, pid=pid, version_id=hit_vid)
                    if st["ok"]:
                        if not (vdir / "integrity.json").is_file():
                            write_integrity_sidecar(vdir, tr)
                        resolved_vid = _resolve_verified_video_path(
                            store, platform, pid,
                            (tr["provenance"].get("media") or {}).get("sha256") if media_ok_now else None,
                            (tr["provenance"].get("media") or {}).get("bytes") if media_ok_now else None,
                            tr["provenance"].get("media", {}).get("path") if media_ok_now else None,
                            media_dirs, prov)
                        pres["resolved_video_path"] = resolved_vid
                        return _finish_cache_hit(store, platform, pid, hit_vid, vdir, tpath,
                                                 cache_key, pres, t_start, prov_sub, sub["method"], sub["kind"], rights_now)
                    # Integrity mismatch detected on cache reuse
                    if st.get("rebuildable") and tr.get("raw") == sub["raw"] and tr.get("raw_sha256") == sub["sha256"]:
                        store.rewrite_verified_from_payload(platform, pid, hit_vid, payload)
                        store._append_attempt({
                            "type": "integrity_repair", "recorded_at": utc_now_iso(),
                            "platform": platform, "platform_item_id": pid, "version_id": hit_vid,
                            "reason": st["reason"], "action": "rebuilt_transcript_from_verified_source",
                            "asr_calls_this_run": 0, "source_verified": True,
                        })
                        pres["resolved_video_path"] = _resolve_verified_video_path(
                            store, platform, pid,
                            (tr["provenance"].get("media") or {}).get("sha256") if media_ok_now else None,
                            (tr["provenance"].get("media") or {}).get("bytes") if media_ok_now else None,
                            tr["provenance"].get("media", {}).get("path") if media_ok_now else None,
                            media_dirs, prov)
                        return _finish_cache_hit(store, platform, pid, hit_vid, vdir, tpath,
                                                 cache_key, pres, t_start, prov_sub, sub["method"], sub["kind"], rights_now)
                    store._append_attempt({
                        "type": "integrity_anomaly", "recorded_at": utc_now_iso(), "context": "subtitle_cache_hit",
                        "platform": platform, "platform_item_id": pid, "version_id": hit_vid,
                        "ok": False, "source_verified": False, "reason": st["reason"],
                    })
                    raise FlowError("transcript_integrity_mismatch",
                                    f"缓存原稿内容/分段完整性校验未通过（{st['reason']}），已拒绝作为已核验原稿展示",
                                    ["检查本地字幕源文件是否变动；重新从可信来源导入，旧异常目录不再沿用"],
                                    stage="ingest")

        vid, final_dir, _ = store.commit_version(platform, pid, cache_key, payload, sub["path"], pres)
        return _fresh_run_record(store, platform, pid, vid, final_dir, t_start,
                                 sub["method"], kind_used, payload["segments"], rights_now, prov_sub, media_ok_now, visual_dependent)

    # 3) ASR branch: requires verified media; never transcribe unverified manual files into verified store.
    if not prov.get("media_source_verified") or not prov.get("media"):
        elapsed = round(time.perf_counter() - t_start, 4)
        err = {"code": "source_pending_media", "stage": "provenance",
               "message": "媒体来源未经报告、可信清单或显式确认核验，拒绝转写为已核验结果",
               "recovery": ["提供匹配的下载报告或 --manifest 哈希清单，或核对后显式加 --confirm-source"],
               "details": {"pending_reasons": prov.get("pending_reasons") or []}}
        rec = {
            "type": "run", "recorded_at": utc_now_iso(), "status": "pending_source_check",
            "ok": False, "pending": True, "has_text": False, "source_verified": False,
            "cache_hit": False, "asr_calls_this_run": 0, "version_id": None, "reader_html": None,
            "elapsed_sec": elapsed, "platform": platform, "platform_item_id": pid,
            "usage_basis": usage_basis_now, "output_chars": 0, "error": err, "failure": err,
        }
        store._append_attempt(rec)
        return rec

    params = dict(DEFAULT_ASR_PARAMS)
    params.update(asr_params_override or {})
    mf = model_fingerprint(model)

    cache_material = {
        "pipeline_version": PIPELINE_VERSION, "platform": platform, "item_id": pid,
        "media_sha256": prov["media"]["sha256"], "subtitle_sha256": None, "kind": "asr",
        "model_fingerprint": mf["model_fingerprint"], "asr_params": params,
    }
    cache_key = sha256_text(canonical_json(cache_material))
    pres_base = make_presentation_doc(rights_now, visual_dependent, visual_note, prov["media"]["path"])

    cache_index = load_json_file(store.cache_index_path, {})
    hit_vid = cache_index.get(cache_key)
    if hit_vid:
        vdir = store.version_dir(platform, pid, hit_vid)
        tpath = vdir / "transcript.json"
        if tpath.is_file():
            tr = json.loads(tpath.read_text(encoding="utf-8"))
            cached_prov = tr.get("provenance") or {}
            cached_media = cached_prov.get("media") or {}
            if (tr.get("status") in ("ready", "no_speech") and tr.get("cache_key") == cache_key
                    and cached_prov.get("source_verified", True) is not False
                    and cached_media.get("sha256") == prov["media"]["sha256"]):
                st_asr = transcript_integrity_status(tr, vdir, platform=platform, pid=pid, version_id=hit_vid)
                if not st_asr["ok"] or not has_strong_subtitle_basis(tr):
                    store._append_attempt({
                        "type": "integrity_anomaly", "recorded_at": utc_now_iso(), "context": "asr_cache_hit",
                        "platform": platform, "platform_item_id": pid, "version_id": hit_vid,
                        "ok": False, "source_verified": False, "reason": st_asr.get("reason") or "weak_media_basis",
                    })
                    raise FlowError("transcript_integrity_mismatch",
                                    f"ASR 缓存原稿分段/完整性校验未通过（{st_asr.get('reason') or 'weak_basis'}），拒绝沿用错误目录展示",
                                    ["核对媒体是否被替换；在可信副本上重新处理，原异常记录已留存"],
                                    stage="ingest")
                if not (vdir / "integrity.json").is_file():
                    write_integrity_sidecar(vdir, tr)
                # Re-hash media file before updating video source in case path moved
                resolved_vid = _resolve_verified_video_path(
                    store, platform, pid, cached_media.get("sha256"), cached_media.get("bytes"),
                    cached_media.get("path"), media_dirs, prov)
                pres = dict(pres_base, resolved_video_path=resolved_vid)
                method = tr.get("method", "asr_offline")
                kind_used = tr.get("kind", "asr")
                return _finish_cache_hit(store, platform, pid, hit_vid, vdir, tpath,
                                         cache_key, pres, t_start, prov, method, kind_used, rights_now)

    try:
        if not asr_enabled:
            raise FlowError("missing_transcript", "未找到可用字幕且当前关闭了离线转写",
                            ["提供匹配 ID 的可信 SRT/VTT/TXT 字幕，或开启离线 ASR"], stage="ingest")
        if model is None or not model.is_dir():
            raise FlowError("model_missing", "缺少本地 faster-whisper 模型目录，无法离线转写",
                            ["在配置 model_dir 中指向本地模型目录（含 config.json/model.bin），或提供可信字幕"],
                            stage="asr")
        if prov.get("media", {}).get("audio_streams") == 0:
            raise FlowError("no_audio_track", "媒体探测显示无音轨（audio_streams=0）",
                            ["换带有口播音轨的素材；无口播视频不编造文稿"], stage="asr")
        if not ffmpeg or (ffmpeg == "ffmpeg" and not shutil.which("ffmpeg")):
            ffmpeg = _fallback_ffmpeg()
        asr_calls = 1
        if transcribe_fn is not None:
            res = transcribe_fn(Path(prov["media"]["path"]), model, ffmpeg, params)
        else:
            res = whisper_transcribe(Path(prov["media"]["path"]), model, ffmpeg, params,
                                     pcm_provider or decode_audio_pcm)
        if isinstance(res, tuple):
            segments_raw = res[0]
            extra_proc = res[1] if len(res) > 1 and isinstance(res[1], dict) else {}
        else:
            segments_raw, extra_proc = res, {}

        clean = []
        for s in segments_raw or []:
            txt = str(s.get("text") or "").strip()
            if not txt:
                continue
            st = round(float(s["start"]), 3) if s.get("start") is not None else None
            en = round(float(s["end"]), 3) if s.get("end") is not None else None
            if st is not None:
                if en is None or en <= st:
                    en = round(st + 0.05, 3)
                if clean and st < clean[-1]["start"]:
                    st = clean[-1]["start"]
            item = {"id": len(clean) + 1, "start": st, "end": en, "text": txt}
            if "avg_logprob" in s:
                item["avg_logprob"] = s["avg_logprob"]
            clean.append(item)

        status = "ready" if clean else "no_speech"
        raw = "\n".join(f"[{s['start']:.3f}-{s['end']:.3f}] {s['text']}" for s in clean)
        prov_copy = json.loads(json.dumps(prov, ensure_ascii=False))
        prov_copy["rejected_subtitles"] = rejected_subtitles
        prov_copy["source_verified"] = True
        prov_copy["media_source_verified"] = True
        prov_copy["subtitle_source_verified"] = None
        prov_copy["content_rights"] = rights_now

        payload = {
            "schema_version": 1, "pipeline_version": PIPELINE_VERSION, "cache_key": cache_key,
            "platform": platform, "platform_item_id": pid, "status": status,
            "has_text": status == "ready", "source_verified": True, "verified_result": True,
            "subtitle_source_verified": None, "media_source_verified": True,
            "kind": "asr", "kind_label": "机器转写", "method": "asr_offline", "format": ".txt",
            "raw": raw, "raw_sha256": sha256_text(raw), "segments": clean,
            "title": csv_meta.get("title") or "", "author_name": csv_meta.get("author") or "",
            "provenance": prov_copy,
            "processing": {
                "engine": extra_proc.get("engine", "faster-whisper"), **mf,
                "asr_params": params, "ffmpeg_name": Path(str(ffmpeg)).name,
            },
            "quality_flags": {
                "visual_dependent": visual_dependent, "visual_dependence_note": visual_note,
                "machine_text_unproofread": True,
                "evidence_sufficient_by_default": evidence_sufficient_default(visual_dependent),
            },
            "timing": {
                "created_at": utc_now_iso(),
                "decode_sec": round(float(extra_proc.get("decode_sec") or 0.0), 3),
                "asr_sec": round(float(extra_proc.get("asr_infer_sec") or 0.0), 3),
                "model_load_sec": round(float(extra_proc.get("model_load_sec") or 0.0), 3),
            },
            "failure": None,
        }
        vid, final_dir, _ = store.commit_version(platform, pid, cache_key, payload, None, pres_base)
        return _fresh_run_record(store, platform, pid, vid, final_dir, t_start,
                                 "asr_offline", "asr", clean, rights_now, prov_copy, True, visual_dependent)
    except FlowError as e:
        setattr(e, "logged", True)
        elapsed = round(time.perf_counter() - t_start, 4)
        run_rec = {
            "type": "run", "recorded_at": utc_now_iso(), "status": "failed", "ok": False,
            "has_text": False, "source_verified": False, "cache_hit": False,
            "asr_calls_this_run": locals().get("asr_calls", 0), "version_id": None,
            "elapsed_sec": elapsed, "cache_key": cache_key,
            "platform": platform, "platform_item_id": str(pid),
            "usage_basis": usage_basis_now, "output_chars": 0, "error": e.to_dict(), "failure": e.to_dict(),
        }
        store._append_attempt(run_rec)
        raise
    except Exception as e:
        err = FlowError("asr_runtime_error", f"离线转写运行异常：{type(e).__name__}: {e}",
                        ["检查模型目录完整性、内存/CPU 资源与 FFmpeg 依赖；补齐后重试不会覆盖旧有效版本"],
                        stage="asr")
        elapsed = round(time.perf_counter() - t_start, 4)
        store._append_attempt({
            "type": "run", "recorded_at": utc_now_iso(), "status": "failed", "ok": False,
            "has_text": False, "source_verified": False, "cache_hit": False,
            "asr_calls_this_run": locals().get("asr_calls", 0),
            "version_id": None, "elapsed_sec": elapsed, "cache_key": cache_key,
            "platform": platform, "platform_item_id": str(pid),
            "usage_basis": usage_basis_now, "output_chars": 0, "error": err.to_dict(), "failure": err.to_dict(),
        })
        raise err from e


def _finish_cache_hit(store: Store, platform: str, pid: str, hit_vid: str, vdir: Path,
                      tpath: Path, cache_key: str, pres: dict, t_start: float,
                      prov: dict, method: str, kind_used: str, rights_now: dict) -> dict:
    from app.reader import write_reader
    tr = json.loads(tpath.read_text(encoding="utf-8"))
    pres["updated_at"] = utc_now_iso()
    store.save_presentation(platform, pid, pres)
    write_reader(tpath, vdir / "reader.html", state=pres)
    save_json_atomic(store.item_dir(platform, pid) / "current.json", {
        "version_id": hit_vid, "cache_key": cache_key, "status": tr["status"],
        "updated_at": utc_now_iso(), "usage_basis": pres["usage_basis"],
        "visual_dependent": pres["visual_dependent"], "visual_note": pres.get("visual_note", ""), "source_verified": True,
    })
    elapsed = round(time.perf_counter() - t_start, 4)
    run_rec = {
        "type": "run", "recorded_at": utc_now_iso(), "status": tr["status"], "ok": True,
        "has_text": tr["has_text"], "source_verified": True,
        "media_source_verified": prov.get("media_source_verified", False),
        "cache_hit": True, "asr_calls_this_run": 0, "version_id": hit_vid,
        "version_dir": str(vdir), "reader_html": str(vdir / "reader.html"),
        "transcript_json": str(tpath), "elapsed_sec": elapsed, "cache_key": cache_key,
        "platform": platform, "platform_item_id": pid,
        "usage_basis": pres["usage_basis"], "visual_dependent": pres["visual_dependent"],
        "method": method, "kind": kind_used,
        "output_chars": sum(len(s["text"]) for s in tr.get("segments", [])),
        "resolved_video_path": pres.get("resolved_video_path"),
    }
    store._append_attempt(run_rec)
    return run_rec


def _fresh_run_record(store: Store, platform: str, pid: str, vid: str, final_dir: Path,
                      t_start: float, method: str, kind_used: str, segments: list,
                      rights_now: dict, prov: dict, media_ok: bool, visual_dependent_arg: str = "未知") -> dict:
    elapsed = round(time.perf_counter() - t_start, 4)
    status = "ready" if segments else "no_speech"
    run_rec = {
        "type": "run", "recorded_at": utc_now_iso(), "status": status, "ok": True,
        "has_text": bool(segments), "source_verified": True, "media_source_verified": media_ok,
        "cache_hit": False, "asr_calls_this_run": 0 if method != "asr_offline" else 1,
        "version_id": vid, "version_dir": str(final_dir),
        "reader_html": str(final_dir / "reader.html"),
        "transcript_json": str(final_dir / "transcript.json"), "elapsed_sec": elapsed,
        "platform": platform, "platform_item_id": pid,
        "usage_basis": rights_now["usage_basis"],
        "visual_dependent": visual_dependent_arg,
        "method": method, "kind": kind_used,
        "output_chars": sum(len(s["text"]) for s in segments),
    }
    store._append_attempt(run_rec)
    return run_rec


def _fallback_ffmpeg() -> str:
    try:
        import imageio_ffmpeg  # type: ignore
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"
