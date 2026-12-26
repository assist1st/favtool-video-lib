"""Local static reader page generator (offline, XSS-escaped, no external assets)."""
from __future__ import annotations

import html
import json
from pathlib import Path
from urllib.parse import urlsplit

from app.provenance import load_json_file
from app.ingest import validate_note


def esc(x) -> str:
    return html.escape("" if x is None else str(x), quote=True)


def safe_href(url: str) -> str | None:
    try:
        u = urlsplit(str(url))
        if u.scheme in ("http", "https") and u.netloc:
            return esc(url)
    except ValueError:
        pass
    return None


def fmt_time(sec: float) -> str:
    m = int(sec // 60)
    s = sec - m * 60
    return f"{m:02d}:{s:05.2f}"


def cite_html(c: dict, segs_by_id: dict) -> str:
    sid = c["segment_id"]
    seg = segs_by_id.get(sid, {})
    start = seg.get("start")
    label_seg = f"段 {sid}" if start is None else f"{fmt_time(start)} · 段 {sid}"
    attrs = f'class="cite" href="#seg-{sid}" data-seg="{sid}"'
    if start is not None:
        attrs += f' data-start="{esc(start)}"'
    title_attr = f' title="定位到原稿第 {sid} 段"' if not c.get("label") else f' title="{esc(c["label"])}"'
    badge = ""
    if c.get("evidence_sufficient") is False or c.get("needs_visual"):
        badge = ' <span class="badge badge-warn">画面证据不足</span>'
    quote = f' <span class="quote">「{esc(c["quote"])}」</span>' if c.get("quote") else ""
    return f'<a {attrs}{title_attr}>{esc(label_seg)}</a>{quote}{badge}'


CSS = """
:root { color-scheme: light; --bg:#f5f6f8; --card:#fff; --ink:#1f2328; --muted:#656d76; --line:#d8dee4; --accent:#0b5fff; }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--ink); font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif; line-height:1.65; overflow-wrap:anywhere; }
.wrap { max-width:1040px; margin:0 auto; padding:16px; }
.card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:16px 18px; margin-bottom:14px; }
h1 { font-size:1.35rem; margin:0 0 8px; }
h2 { font-size:1.1rem; margin:0 0 10px; }
.meta { color:var(--muted); font-size:.9rem; margin:2px 0; }
.badges { display:flex; flex-wrap:wrap; gap:8px; margin:10px 0 4px; }
.badge { display:inline-block; padding:2px 9px; border-radius:999px; font-size:.8rem; background:#eef2f6; border:1px solid var(--line); }
.badge-ok { background:#e6f4ea; color:#137333; border-color:#b7dfc0; }
.badge-warn { background:#fef7e0; color:#8a5300; border-color:#f0d48a; }
.badge-bad { background:#fce8e6; color:#b3261e; border-color:#f3b8b3; }
a { color:var(--accent); text-decoration:none; }
a:hover { text-decoration:underline; }
video { display:block; width:100%; max-width:520px; max-height:60vh; background:#111; border-radius:8px; margin:10px 0; }
.notice { padding:10px 12px; border-radius:8px; background:#fff8e1; border:1px solid #f0d48a; color:#6b4700; font-size:.9rem; margin:8px 0; }
.notice.hidden { display:none; }
.notice-bad { background:#fce8e6; border-color:#f3b8b3; color:#8e1c13; }
.cite { font-weight:600; margin-right:6px; white-space:nowrap; }
.quote { color:#3d444d; font-size:.88rem; }
.vp { border-left:3px solid var(--accent); padding:6px 10px; margin:8px 0; background:#f8fbff; }
.ev { padding:8px 10px; border:1px solid var(--line); border-radius:8px; margin:8px 0; }
.seg { display:flex; flex-wrap:wrap; align-items:flex-start; gap:8px; padding:8px 10px; border-bottom:1px solid #eef0f2; border-radius:6px; }
.seg.active { background:#e8f0fe; outline:2px solid #b3ccf9; }
.ts { font-variant-numeric:tabular-nums; white-space:nowrap; cursor:pointer; border:1px solid #c8d6f0; background:#f2f6ff; color:#0b4fd6; border-radius:6px; padding:2px 8px; font-size:.82rem; flex:0 0 auto; }
.para { flex:0 0 auto; font-size:.82rem; color:var(--muted); background:#f0f2f5; padding:2px 8px; border-radius:6px; }
.seg-text { flex:1 1 240px; min-width:0; }
.annot { flex-basis:100%; background:#fff8e1; border-left:3px solid #e6a800; padding:5px 10px; font-size:.88rem; color:#5c4300; }
code, .mono { font-family:Consolas,monospace; font-size:.84rem; word-break:break-all; }
details summary { cursor:pointer; font-weight:600; margin-bottom:6px; }
ul { margin:6px 0; padding-left:20px; }
table { width:100%; border-collapse:collapse; font-size:.86rem; display:block; overflow-x:auto; }
td, th { border:1px solid var(--line); padding:5px 8px; text-align:left; vertical-align:top; }
@media (max-width:480px) { .wrap { padding:10px; } .card { padding:12px; } h1 { font-size:1.15rem; } }
"""

JS = """
(function(){
  var video = document.getElementById('player');
  var notice = document.getElementById('videoNotice');
  function showNotice(msg){ if(notice){ notice.textContent = msg; notice.classList.remove('hidden'); } }
  function jump(segId, start){
    var target = document.getElementById('seg-' + segId);
    if(!target) return false;
    var old = document.querySelectorAll('.seg.active');
    for(var i=0;i<old.length;i++) old[i].classList.remove('active');
    target.classList.add('active');
    target.scrollIntoView({block:'center'});
    try { history.replaceState(null, '', '#seg-' + segId); } catch(e) {}
    if(start !== undefined && start !== null && start !== '' && video){
      var sec = parseFloat(start);
      var doSeek = function(){
        try { video.pause(); video.currentTime = sec; } catch(e) {}
      };
      if(video.readyState >= 1){ doSeek(); }
      else { video.addEventListener('loadedmetadata', function once(){ video.removeEventListener('loadedmetadata', once); doSeek(); }); try{ video.load(); }catch(e){} }
    }
    return true;
  }
  window.__jumpToSeg = jump;
  document.addEventListener('click', function(ev){
    var el = ev.target.closest ? ev.target.closest('.cite, .ts') : null;
    if(!el) return;
    ev.preventDefault();
    var segId = el.getAttribute('data-seg');
    var start = el.getAttribute('data-start');
    if(!start){
      var segEl = document.getElementById('seg-' + segId);
      var btn = segEl ? segEl.querySelector('.ts') : null;
      if(btn) start = btn.getAttribute('data-start');
    }
    jump(segId, start);
  });
  if(video){
    if(video && location.protocol !== 'file:' && video.getAttribute('data-http-src')){
      var curSrc = video.getAttribute('src') || '';
      if(curSrc.indexOf('file:') === 0){ video.setAttribute('src', video.getAttribute('data-http-src')); video.load(); }
    }
    video.addEventListener('error', function(){ showNotice('本机视频当前不可访问（可能已移动或路径失效）。文字原稿、时间点和摘要仍可正常阅读。'); });
    video.addEventListener('loadedmetadata', function(){ if(notice) notice.classList.add('hidden'); });
  }
  var picker = document.getElementById('localVideoPicker');
  if(picker){ picker.addEventListener('change', function(){
    if(picker.files && picker.files[0] && video){
      video.src = URL.createObjectURL(picker.files[0]);
      video.load();
    }
  }); }
  if(location.hash && location.hash.indexOf('#seg-') === 0){
    var id = location.hash.slice(5);
    var seg = document.getElementById('seg-' + id);
    var btn = seg ? seg.querySelector('.ts') : null;
    jump(id, btn ? btn.getAttribute('data-start') : null);
  }
})();
"""


def write_reader(transcript_path: Path, out_html_path: Path | None = None,
                 video_src: str | None = None, note: dict | None = None,
                 public_safe: bool = False, state: dict | None = None,
                 back_url: str | None = None, back_label: str = "返回合稿文章") -> Path:
    """Render a version's reader.html using current presentation `state` for mutable fields.

    Immutable transcript.json is never modified by this function. ``state`` (presentation.json)
    overrides usage_basis/rights, visual dependence and resolved video path for display only.
    """
    from app.provenance import make_rights

    tpath = Path(transcript_path)
    tr = json.loads(tpath.read_text(encoding="utf-8"))
    vdir = tpath.parent
    out = Path(out_html_path) if out_html_path else vdir / "reader.html"

    prov = tr.get("provenance") or {}
    prov_src_ok = bool(prov.get("source_verified", tr.get("source_verified", False)))
    is_pending = (tr.get("status") == "pending_source_check") or (not prov_src_ok)

    media = prov.get("media") or {}
    media_ok_flag = prov.get("media_source_verified")
    if media_ok_flag is None:
        media_ok_flag = bool(media.get("path") and prov_src_ok)

    if state is not None and state.get("content_rights"):
        rights = state["content_rights"]
    else:
        rights = prov.get("content_rights") or make_rights("unverified")
    usage_basis = rights.get("usage_basis") or "unverified"
    usage_label = rights.get("usage_basis_label") or {"own": "自有", "licensed": "已许可", "unverified": "未核实"}.get(usage_basis, usage_basis)

    qf = tr.get("quality_flags") or {}
    visual_dep = (state.get("visual_dependent") if state and "visual_dependent" in state else qf.get("visual_dependent", "未知")) or "未知"
    visual_note = (state.get("visual_note") if state and "visual_note" in state else qf.get("visual_dependence_note", "")) or ""

    note_warning = ""
    if not is_pending and tr.get("status") == "ready":
        if note is None and (vdir / "note.json").is_file():
            note = load_json_file(vdir / "note.json", None)
        if note is not None:
            try:
                validate_note(note, tr)
            except Exception as e:
                note_warning = f"摘要未通过当前版本原稿校验，已不展示（原因：{esc(str(e))}）。"
                note = None
    else:
        note = None

    segs = tr.get("segments") or []
    segs_by_id = {s["id"]: s for s in segs}

    # Resolve video URI: presentation's verified resolved_video_path takes precedence.
    vsrc = video_src
    resolved_for_display = None
    if vsrc is None and not public_safe:
        if state is not None and "resolved_video_path" in state:
            resolved_for_display = state.get("resolved_video_path")
        else:
            resolved_for_display = media.get("path") if media_ok_flag else None
        if resolved_for_display and Path(resolved_for_display).is_file():
            try:
                vsrc = Path(resolved_for_display).as_uri()
            except ValueError:
                vsrc = None
    elif vsrc:
        resolved_for_display = vsrc
    has_timed_video = vsrc is not None and any(s.get("start") is not None for s in segs)

    parts = []
    parts.append("<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">")
    parts.append('<meta name="viewport" content="width=device-width, initial-scale=1">')
    parts.append(f"<title>{esc(tr.get('title') or '收藏原稿核对')}</title><style>{CSS}</style></head><body><div class=\"wrap\">")

    if back_url is not None:
        parts.append('<style>.back-bar{position:sticky;top:0;z-index:10;margin:0 0 12px 0;padding:10px 14px;background:#eef2ff;border:1px solid #c7d2fe;border-radius:8px}.back-bar a{color:#1e40af;font-weight:700;text-decoration:none;font-size:1rem}</style>')
        parts.append(f'<div class="back-bar"><a id="backArticle" href="{esc(back_url)}">← {esc(back_label)}</a></div>')
    parts.append('<section class="card"><h1>' + esc(tr.get("title") or "未命名条目（无标题时使用原稿核对）") + "</h1>")
    meta_bits = [f"作者：{esc(tr.get('author_name') or '未知')}",
                 f"平台/ID：{esc(tr.get('platform'))} / {esc(tr.get('platform_item_id'))}"]
    parts.append('<p class="meta">' + " ｜ ".join(meta_bits) + "</p>")
    chref = safe_href(prov.get("canonical_url") or "")
    if chref:
        parts.append(f'<p class="meta">规范链接：<a href="{chref}" target="_blank" rel="noopener noreferrer">{chref}</a></p>')

    status_label = ("待核对（pending_source_check）" if tr.get("status") == "pending_source_check"
                    else ("有可用文稿" if tr.get("status") == "ready" else esc(tr.get("status"))))
    parts.append('<div class="badges">')
    parts.append(f'<span class="badge {"badge-ok" if tr.get("status")=="ready" and not is_pending else "badge-warn"}">文稿状态：{status_label}</span>')
    parts.append(f'<span class="badge {"badge-ok" if (prov_src_ok and not is_pending) else "badge-warn"}">文稿来源核对：{"已核验（技术归属）" if (prov_src_ok and not is_pending) else "未核对 / 待核对"}</span>')
    m_label = "已核验" if media_ok_flag else ("未关联视频" if resolved_for_display is None and not vsrc else "未核验 / 待核对")
    parts.append(f'<span class="badge {"badge-ok" if media_ok_flag else "badge-warn"}">媒体来源：{esc(m_label)}</span>')
    parts.append(f'<span class="badge {"badge-ok" if usage_basis in ("own","licensed") else "badge-warn"}">内容使用依据：{esc(usage_label)}</span>')
    parts.append('<span class="badge badge-warn">商业使用权限：未核验</span>')
    parts.append(f'<span class="badge">稿件性质：{esc(tr.get("kind_label") or tr.get("kind"))}（{esc(tr.get("method"))}）</span>')
    if visual_dep in ("是", "部分", "未知"):
        parts.append(f'<span class="badge badge-warn">画面依赖：{esc(visual_dep)}</span>')
    parts.append("</div>")

    if is_pending:
        preasons = "；".join(str(x) for x in (prov.get("pending_reasons") or []))
        parts.append(f'<div class="notice notice-bad">来源状态：待核对（source_verified=false）。以下文本仅为待核对材料，未通过来源核验，不作为已核验结论；请补充可信报告、上游清单或人工确认后升级。{("原因：" + esc(preasons)) if preasons else ""}</div>')
    if usage_basis == "unverified":
        parts.append('<div class="notice">本材料内容使用依据为「未核实」。仅限本机个人离线核对；不得用于公众演示、云处理或商业用途。技术归属匹配不等于获得商业授权。</div>')
    if visual_dep == "未知":
        extra = f" 画面说明：{esc(visual_note)}" if visual_note else ""
        parts.append(f'<div class="notice">画面依赖标注为「未知」，未默认认定证据充分：相关结论证据不足，需回看原片确认是否依赖画面。{extra}</div>')
    elif visual_dep in ("是", "部分"):
        extra = f" 说明：{esc(visual_note)}" if visual_note else ""
        parts.append(f'<div class="notice">画面依赖标注为「{esc(visual_dep)}」：{esc(visual_note)}。纯文字证据不足，手势、动作示范、指认与画面信息需回看原片并听原声核对，未回看处不作已证实结论。{extra}</div>')
    parts.append("</section>")

    parts.append('<section class="card"><details open><summary>来源、版本与核对信息</summary><ul>')
    parts.append(f"<li>原稿版本号：<code>{esc(tr.get('version_id') or tr.get('pending_id'))}</code>（流水线 {esc(tr.get('pipeline_version'))}）</li>")
    parts.append(f"<li>段落数：{len(segs)}；稿件格式：{esc(tr.get('format'))}；原文 SHA-256：<code>{esc(tr.get('raw_sha256'))}</code></li>")
    if prov.get("association_basis"):
        parts.append("<li>关联依据：" + "；".join(esc(x) for x in prov["association_basis"]) + "</li>")
    if prov.get("confirmation"):
        cf = prov["confirmation"]
        parts.append(f"<li>人工确认记录：{esc(cf.get('declared_by'))} 于 {esc(cf.get('at'))} 确认（{esc(cf.get('target'))} 哈希 {esc(str(cf.get('confirmed_sha256'))[:16])}…）：{esc(cf.get('note'))}</li>")
    if prov.get("subtitle_binding"):
        sb = prov["subtitle_binding"]
        parts.append(f"<li>字幕对应关系：{esc(sb.get('binding'))}（{esc(sb.get('binding_basis'))}），字幕 SHA-256：<code>{esc(sb.get('sha256'))}</code></li>")
    if media:
        parts.append(f"<li>媒体字节：{esc(media.get('bytes'))}；实测时长：{esc(media.get('media_seconds'))} 秒；CSV 标注时长：{esc(media.get('csv_duration_sec'))} 秒</li>")
        parts.append(f"<li>媒体 SHA-256：<code>{esc(media.get('sha256'))}</code></li>")
    shown_path = resolved_for_display if (state is not None and vsrc) else (media.get("path") if media_ok_flag else None)
    if not public_safe and shown_path and not str(shown_path).startswith("http"):
        parts.append(f"<li>本机媒体路径（已复核指纹后用于播放）：<span class=\"mono\">{esc(shown_path)}</span></li>")
    if rights.get("note"):
        parts.append(f"<li>使用依据说明：{esc(rights['note'])}</li>")
    if prov.get("media_conflict"):
        parts.append(f'<li>视频隔离说明：本机视频与核验记录存在冲突（{esc(prov["media_conflict"].get("code"))}），已从本页隔离，防止错片配错稿。</li>')
    if media.get("hash_scope_note"):
        parts.append(f"<li class=\"meta\">{esc(media['hash_scope_note'])}</li>")
    if qf.get("machine_text_unproofread"):
        parts.append("<li>提示：以下为离线机器转写原稿，未做逐字人工纠错；关键数字、专名与限定词请结合下方校注与时间点核对。</li>")
    parts.append("</ul></details></section>")

    if state and state.get("media_detached_notice") and not vsrc:
        parts.append(f'<div class="notice notice-bad" id="mediaDetachedNotice">{esc(state["media_detached_notice"])}</div>')
    if vsrc and not public_safe:
        parts.append('<section class="card"><h2>本机视频核对</h2>')
        http_src_attr = ' data-http-src="video.mp4"' if str(vsrc).lower().endswith(".mp4") or (resolved_for_display and str(resolved_for_display).lower().endswith(".mp4")) else ''
        parts.append(f'<video id="player" controls preload="metadata" src="{esc(vsrc)}"{http_src_attr}></video>')
        parts.append('<div id="videoNotice" class="notice hidden">本机视频暂不可播放。文字原稿不受影响。</div>')
        if not has_timed_video:
            parts.append('<p class="meta">本稿为无时间戳文稿：点击段落只定位段落号，不虚构视频时间点。</p>')
        parts.append('<p class="meta">视频文件移动后，可在下方重新选择本机文件（纯本地读取，不上传）： <input type="file" id="localVideoPicker" accept="video/*"></p>')
        parts.append("</section>")
    else:
        parts.append('<section class="card"><h2>本机视频核对</h2><p class="meta">未关联可播放的本机视频文件（可能缺失、移动、未通过指纹复核或文件与核验记录冲突已隔离），当前仅展示原稿文字与时间信息；文字原稿照常可读。</p></section>')

    parts.append('<section class="card"><h2>摘要与核对结论</h2>')
    if note_warning:
        parts.append(f'<div class="notice">{note_warning}</div>')
    if is_pending:
        parts.append('<div class="notice notice-bad">当前材料来源待核对，按规则不生成已核验摘要结论；下方仅展示待核对全文供人工核对。</div>')
    elif tr.get("status") != "ready":
        parts.append(f'<div class="notice">当前无可用正文（状态：{esc(tr.get("status"))}）。按规则「无稿就不生成结论」，此处不提供内容摘要。</div>')
    elif note is None:
        parts.append('<p class="meta">本版本暂未附摘要笔记。模板支持「观点 / 证据 / 限定 / 回看位置」四块结构；手写或 AI 生成均须如实标注撰写方式并链接到本版本原稿。</p>')
    else:
        auto = bool(note.get("auto_generated"))
        method_label = "自动生成" if auto else "人工阅读后撰写（非自动摘要生成）"
        parts.append(f'<p class="meta">撰写方式：{esc(method_label)} ｜ 撰写者：{esc(note.get("author"))} ｜ 撰写方式说明：{esc(note.get("method"))}</p>')
        parts.append(f'<p class="meta">对应原稿版本：<code>{esc(note.get("transcript_version_id"))}</code> ｜ 有人工参与：{"是" if note.get("human_involved") else "否"} ｜ {esc(note.get("human_note") or "")}</p>')
        parts.append("<h3>一、观点</h3>")
        for v in note["viewpoints"]:
            cites = " ".join(cite_html(c, segs_by_id) for c in v.get("citations", []))
            parts.append(f'<div class="vp"><div>{esc(v["text"])}</div><div>{cites}</div></div>')
        parts.append("<h3>二、证据</h3>")
        for e in note["evidence"]:
            claim = esc(e.get("claim") or e.get("text"))
            parts.append(f'<div class="ev"><div><strong>主张/事实：</strong>{claim}</div><div>{cite_html(e, segs_by_id)}</div></div>')
        parts.append("<h3>三、限定与不确定</h3><ul>")
        for lim in note["limitations"]:
            parts.append(f"<li>{esc(lim)}</li>")
        parts.append("</ul>")
        parts.append("<h3>四、回看位置</h3><ul>")
        for r in note["review_points"]:
            link = cite_html({"segment_id": r["segment_id"], "label": r.get("reason")}, segs_by_id)
            parts.append(f"<li>{link} <span class=\"meta\">— {esc(r.get('reason') or '')}</span></li>")
        spots = (note.get("verification") or {}).get("spot_checks") or []
        if spots:
            parts.append("<h3>开头 / 中间 / 结尾 抽查与人工校注</h3><ul>")
            for sp in spots:
                segid = sp.get("segment_id")
                parts.append(f'<li><strong>{esc(sp.get("position"))}</strong> {cite_html({"segment_id": segid}, segs_by_id)} '
                             f'｜核对结果：{esc(sp.get("result"))} ｜校注（人工补充，非机器原文）：{esc(sp.get("note"))}</li>')
            parts.append("</ul>")
    parts.append("</section>")

    parts.append(f'<section class="card"><h2>原稿全文（{len(segs)} 段）</h2>')
    annots = {}
    if note is not None and not note_warning and not is_pending:
        for sp in ((note.get("verification") or {}).get("spot_checks") or []):
            if sp.get("note") and sp.get("segment_id") in segs_by_id:
                annots.setdefault(sp["segment_id"], []).append(sp["note"])
    for s in segs:
        parts.append(f'<div class="seg" id="seg-{s["id"]}">')
        if s.get("start") is not None:
            label = fmt_time(s["start"])
            parts.append(f'<button type="button" class="ts" data-seg="{s["id"]}" data-start="{esc(s["start"])}" data-end="{esc(s.get("end"))}">{esc(label)}</button>')
        else:
            parts.append(f'<span class="para">段落 {s["id"]}</span>')
        parts.append(f'<span class="seg-text">{esc(s.get("text"))}</span>')
        for a in annots.get(s["id"], []):
            parts.append(f'<div class="annot">校注（人工补充，非机器原文）：{esc(a)}</div>')
        parts.append("</div>")
    parts.append("</section>")

    parts.append('<p class="meta" style="text-align:center">本地静态阅读页 · 零外部请求 · 生成模板为通用代码</p>')
    back_js = ""
    if back_url is not None:
        back_js = ("try{var _u=new URL(location.href);var _b=_u.searchParams.get('back');"
                   "if(_b&&/^claim-[A-Za-z0-9_-]+$/.test(_b)){var _a=document.getElementById('backArticle');"
                   "if(_a){_a.setAttribute('href',_a.getAttribute('href').split('#')[0]+'#'+_b);}}}catch(e){}")
    parts.append(f"</div><script>{JS}{back_js}</script></body></html>")
    out.write_text("".join(parts), encoding="utf-8")
    return out
