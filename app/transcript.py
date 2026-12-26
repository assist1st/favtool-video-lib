"""Offline transcript import. Never infer speech from a title."""
import argparse
import csv
import hashlib
import json
import re
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


def source(url):
    u = urlsplit(url.strip())
    host = u.hostname
    path = u.path.rstrip("/")
    if u.scheme not in ("http", "https") or u.username is not None:
        raise ValueError("缺少有效的分享链接")
    if host in ("www.douyin.com", "douyin.com") and re.fullmatch(r"/video/[0-9]+", path):
        platform, key = "douyin", path.split("/")[-1]
        canonical = "https://www.douyin.com" + path
    elif host in ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"):
        platform = "youtube"
        if host == "youtu.be":
            key = path[1:]
        elif path == "/watch":
            key = parse_qs(u.query).get("v", [""])[0]
        elif path.startswith("/shorts/"):
            key = path[8:]
        else:
            key = ""
        if not re.fullmatch(r"[\w-]{11}", key, re.ASCII):
            raise ValueError("YouTube ID 无效")
        canonical = "https://www.youtube.com/watch?v=" + key
    else:
        raise ValueError("请使用抖音长链接或 YouTube 视频链接")
    return dict(platform=platform, platform_item_id=key, original_url=url, canonical_url=canonical)


def from_csv(path, row):
    with path.open(encoding="utf-8-sig", newline="") as f:
        item = next((r for i, r in enumerate(csv.DictReader(f), 1) if i == row), None)
    if not item:
        raise ValueError("没有这一行")
    data = source(item.get("分享链接") or "")
    if item.get("aweme_id") and (data["platform"] != "douyin" or
                                 item["aweme_id"] != data["platform_item_id"]):
        raise ValueError("导出 ID 与链接不一致")
    return data


def seconds(stamp):
    if not re.fullmatch(r"(?:\d{2,}:)?[0-5]\d:[0-5]\d[.,]\d{3}", stamp):
        raise ValueError("时间戳格式错误")
    total = 0
    for field in stamp.replace(",", ".").split(":"):
        total = total * 60 + float(field)
    return round(total, 3)


def parse(raw, suffix):
    result = []

    def add(start, end, body):
        if not body.strip() or (start is not None and (end <= start or
                (result and start < result[-1]["start"]))):
            raise ValueError("空字幕或时间顺序异常")
        result.append(dict(id=len(result)+1, start=start, end=end, text=body.strip()))

    raw = raw.lstrip("\ufeff").replace("\r\n", "\n").strip()
    if suffix in (".vtt", ".srt"):
        for block in re.split(r"\n[ \t]*\n+", raw):
            lines = block.splitlines()
            if suffix == ".vtt" and block.startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
                continue
            idx = 0 if "-->" in lines[0] else 1
            if idx >= len(lines) or "-->" not in lines[idx] or "-->" in "\n".join(lines[idx+1:]):
                raise ValueError("字幕块不完整")
            a, b = lines[idx].split("-->", 1)
            add(seconds(a.strip()), seconds(b.strip().split(" ")[0]), "\n".join(lines[idx+1:]))
    elif suffix == ".txt":
        timed = bool(re.search(r"^\[\s*\d+(?:\.\d+)?\s*-", raw, re.M))
        for line in raw.splitlines():
            if not line.strip():
                continue
            if timed:
                m = re.fullmatch(r"\[\s*(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\]\s*(.+)", line)
                if not m:
                    raise ValueError("混合时间格式，请检查 TXT")
                add(float(m[1]), float(m[2]), m[3])
            else:
                add(None, None, line)
    else:
        raise ValueError("仅接受 SRT、VTT、TXT")
    if not result:
        raise ValueError("没有有效文稿")
    return result


def transcribe(video, model, ffmpeg, prompt):
    import shutil
    from app.ingest import whisper_transcribe
    if not ffmpeg or (ffmpeg == "ffmpeg" and not shutil.which("ffmpeg")):
        try:
            import imageio_ffmpeg
            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        except ImportError:
            ffmpeg = ffmpeg or "ffmpeg"
    segs, _ = whisper_transcribe(Path(video), Path(model), ffmpeg,
                                 {"language": "zh", "vad_filter": True, "beam_size": 5,
                                  "compute_type": "int8", "cpu_threads": 6, "prompt": prompt})
    return "\n".join(f"[{s['start']:.3f}-{s['end']:.3f}] {s['text']}" for s in segs)


def save(meta, raw, fmt, kind, root):
    chunks = parse(raw, fmt) if raw is not None else []
    data = dict(**meta, status="ready" if chunks else "missing_transcript",
                kind=kind if chunks else None, format=fmt, raw=raw, segments=chunks,
                # Legacy manual entry never self-certifies source ownership or rights.
                source_verified=False, source_status="unverified_manual",
                verified_result=False, usage_basis="unverified",
                source_verification_note="旧手工接口有文本不代表来源已核对；归属与内容使用依据均未独立核验。")
    body = json.dumps(data, ensure_ascii=False, indent=2)
    folder = root / meta["platform"] / meta["platform_item_id"]
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / (hashlib.sha256(body.encode()).hexdigest()[:20] + ".json")
    if not target.exists():
        target.write_text(body, encoding="utf8")
    return target


def main():
    p = argparse.ArgumentParser()
    links = p.add_mutually_exclusive_group(required=True)
    links.add_argument("--url")
    links.add_argument("--csv", type=Path)
    p.add_argument("--row", type=int, default=1)
    inputs = p.add_mutually_exclusive_group()
    inputs.add_argument("--text", type=Path)
    inputs.add_argument("--video", type=Path)
    p.add_argument("--model", type=Path)
    p.add_argument("--prompt")
    p.add_argument("--ffmpeg", default="ffmpeg")
    p.add_argument("--kind", choices=["author", "auto", "asr", "unknown"], default="unknown")
    p.add_argument("--out", type=Path, default=Path("data/transcripts"))
    a = p.parse_args()
    try:
        meta = source(a.url) if a.url else from_csv(a.csv, a.row)
        pid = str(meta["platform_item_id"])
        for manual in (a.text, a.video):
            if manual and manual.stem.isdigit() and manual.stem != pid:
                raise ValueError(f"手工文件 {manual.name} 的文件名 ID 与平台 ID 不一致，拒绝串片")
        raw = fmt = None
        if a.text:
            raw, fmt = a.text.read_bytes().decode("utf-8-sig"), a.text.suffix.lower()
        elif a.video:
            if not a.model or not a.model.is_dir():
                p.error("需要本地 faster-whisper 模型目录")
            raw, fmt, a.kind = transcribe(a.video, a.model, a.ffmpeg, a.prompt), ".txt", "asr"
        print("ready" if raw else "missing_transcript", save(meta, raw, fmt, a.kind, a.out))
    except (ValueError, OSError, UnicodeDecodeError, ImportError, subprocess.CalledProcessError) as e:
        p.error(str(e))


if __name__ == "__main__":
    main()

