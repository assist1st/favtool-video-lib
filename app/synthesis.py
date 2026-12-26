"""Cross-video structured knowledge synthesis (Round 3, pure stdlib, offline).

Generic local entry: takes verified versions from Store plus an independent claims/
citations JSON spec and produces a verifiable synthesis article page, Markdown export,
structured evidence table and source reader pages with return links.

Automation boundary (explicit by design):
- Software does: source/rights/integrity gates, citation & freshness validation,
  consensus multi-source checks, HTML/Markdown/CSV rendering and link verification.
- Software does NOT do: local semantic claim extraction by itself (claims & prose in
  spec are supplied by an AI executor or human with recorded writer_type; templates
  contain NO sample topic sentences).
"""
from __future__ import annotations

import csv
import html
import io
import json
import os
import re
import time
from pathlib import Path

from app.ingest import (
    Store, has_strong_subtitle_basis, transcript_integrity_status, write_integrity_sidecar,
    _segments_digest,
)
from app.provenance import FlowError, canonical_json, sha256_text, save_json_atomic, load_json_file, make_rights
from app.reader import write_reader

CATEGORIES = {
    "common": ("共同观点（多源共识）", "cat-common"),
    "conditional_diff": ("条件差异型分歧", "cat-cond"),
    "real_divergence": ("真实取向分歧", "cat-div"),
    "unique": ("单源独有信息", "cat-uniq"),
    "numeric_scope": ("数字与口径提示", "cat-num"),
    "unanswered": ("材料未回答的问题", "cat-unans"),
    "editor_inference": ("编辑推论（非原稿直接陈述）", "cat-infer"),
}

CATEGORY_ORDER = ["common", "conditional_diff", "real_divergence", "unique", "numeric_scope", "editor_inference", "unanswered"]

_CSS = """
:root { --bg:#f6f7f9; --card:#fff; --ink:#1f2328; --muted:#646a73; --line:#e5e7eb; --brand:#1d4ed8; }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--ink); font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif; line-height:1.75; overflow-wrap:anywhere; }
.wrap { max-width:980px; margin:0 auto; padding:20px 16px 48px; }
.topbar { margin-bottom:12px; font-size:.92rem; }
.topbar a { color:var(--brand); text-decoration:none; margin-right:14px; font-weight:600; }
.card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:18px 20px; margin:14px 0; box-shadow:0 1px 2px rgba(0,0,0,.03); }
h1 { font-size:1.55rem; line-height:1.35; margin:4px 0 10px; }
h2 { font-size:1.2rem; margin:0 0 12px; padding-bottom:8px; border-bottom:2px solid #eef2ff; }
h3 { font-size:1.02rem; margin:12px 0 6px; }
p { margin:8px 0; }
.meta { color:var(--muted); font-size:.86rem; }
.lead { font-size:1.08rem; font-weight:500; line-height:1.8; }
.answer-box { background:linear-gradient(135deg,#eef4ff,#f8faff); border-color:#c7d7fe; }
.badges { display:flex; flex-wrap:wrap; gap:8px; margin:8px 0; }
.badge { display:inline-block; font-size:.78rem; padding:2px 9px; border-radius:999px; background:#f1f5f9; color:#334155; border:1px solid #e2e8f0; }
.nav-pills { display:flex; flex-wrap:wrap; gap:8px; }
.nav-pills a { display:inline-block; padding:5px 12px; border-radius:8px; background:#fff; border:1px solid #d7e0f5; color:var(--brand); text-decoration:none; font-size:.88rem; }
.claim { border:1px solid var(--line); border-left:5px solid #94a3b8; border-radius:10px; padding:14px 16px; margin:12px 0; background:#fff; }
.cat-common { border-left-color:#16a34a; }
.cat-cond { border-left-color:#d97706; }
.cat-div { border-left-color:#dc2626; }
.cat-uniq { border-left-color:#2563eb; }
.cat-num { border-left-color:#7c3aed; }
.cat-unans { border-left-color:#64748b; background:#f8fafc; }
.cat-infer { border-left:5px dashed #9333ea; background:#fdfaff; }
.claim-head { display:flex; flex-wrap:wrap; align-items:center; gap:8px; margin-bottom:4px; }
.cat-tag { font-size:.78rem; font-weight:700; padding:2px 9px; border-radius:6px; background:#f1f5f9; }
.cat-common .cat-tag { background:#dcfce7; color:#166534; }
.cat-cond .cat-tag { background:#fef3c7; color:#92400e; }
.cat-div .cat-tag { background:#fee2e2; color:#991b1b; }
.cat-uniq .cat-tag { background:#dbeafe; color:#1e40af; }
.cat-num .cat-tag { background:#ede9fe; color:#5b21b6; }
.cat-unans .cat-tag { background:#e2e8f0; color:#334155; }
.cat-infer .cat-tag { background:#f3e8ff; color:#6b21a8; }
.cid-tag { font-size:.75rem; color:#94a3b8; font-family:ui-monospace,monospace; }
.claim-text { font-weight:600; font-size:1rem; }
.claim-detail { font-size:.95rem; color:#2d3436; }
.cond { margin:8px 0; padding:8px 10px; background:#fffbeb; border-radius:6px; font-size:.9rem; }
.num-meta { margin:8px 0; padding:10px 12px; background:#f5f3ff; border-radius:8px; font-size:.92rem; }
.unans-box { margin:8px 0; font-size:.93rem; background:#f1f5f9; padding:10px 12px; border-radius:8px; }
.cites { display:flex; flex-wrap:wrap; gap:6px; margin-top:10px; align-items:center; }
.cites-label { font-size:.8rem; color:var(--muted); margin-right:2px; }
.cite { display:inline-block; font-size:.82rem; padding:2px 9px; border-radius:6px; background:#eff6ff; color:#1d4ed8; border:1px solid #bfdbfe; text-decoration:none; font-weight:600; white-space:normal; }
.cite:hover { background:#dbeafe; }
details.quote-detail { margin-top:8px; font-size:.85rem; color:#475569; }
details.quote-detail summary { cursor:pointer; color:#475569; }
.qquote { margin:6px 0; padding:6px 10px; border-left:3px solid #cbd5e1; background:#f8fafc; }
.notice { padding:10px 12px; border-radius:8px; background:#fff8e1; border:1px solid #f0d48a; color:#6b4700; font-size:.9rem; margin:8px 0; }
.table-scroll { width:100%; max-width:100%; overflow-x:auto; }
table { width:100%; border-collapse:collapse; font-size:.85rem; }
th, td { text-align:left; padding:8px 9px; border-bottom:1px solid var(--line); vertical-align:top; }
th { background:#f8fafc; font-weight:600; }
.abc-grid { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:12px; }
.abc-col { min-width:0; background:#fff; border:1px solid var(--line); border-radius:10px; padding:14px; }
@media (max-width:860px) { .abc-grid { grid-template-columns:1fr; } }
@media (max-width:600px) { .wrap { padding:12px 10px 36px; } .card { padding:14px 12px; } h1 { font-size:1.28rem; } }
"""

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")


def esc(s) -> str:
    return html.escape("" if s is None else str(s), quote=True)


def fmt_mmss(sec: float) -> str:
    s = int(round(float(sec)))
    return f"{s // 60:02d}:{s % 60:02d}"


def _norm_text_digest(raw: str) -> str:
    return sha256_text(re.sub(r"\s+", "", raw or "").lower())


def _tr_usage_basis(store: Store, platform: str, pid: str, tr: dict) -> str:
    pres = store.load_presentation(platform, pid) or {}
    if pres.get("usage_basis"):
        return pres["usage_basis"]
    return ((tr.get("provenance") or {}).get("content_rights") or {}).get("usage_basis", "unverified")


def verify_sources_gate(store: Store, sources: list, allowed_usage_bases: tuple = ("own", "licensed")) -> dict:
    """Gate check before multi-source synthesis: version, verification, integrity, rights, distinctness."""
    if not isinstance(sources, list) or len(sources) < 2:
        raise FlowError("synthesis_sources_too_few", "跨视频合稿至少需要两条不同来源",
                        ["提供至少 2 条已核验且权利允许的版本"], stage="synthesis_gate")
    ctx = {}
    seen_keys, seen_items, seen_norm_text = set(), set(), set()
    for idx, src in enumerate(sources):
        sk = src.get("source_key") or f"src{idx + 1}"
        if not _SAFE_ID.match(str(sk)):
            raise FlowError("invalid_source_key", f"非法 source_key：{sk!r}", ["source_key 仅允许字母、数字、下划线与连字符"], stage="synthesis_gate")
        if sk in seen_keys:
            raise FlowError("duplicate_source_key", f"重复 source_key：{sk}", [], stage="synthesis_gate")
        seen_keys.add(sk)
        platform = src.get("platform") or "douyin"
        pid = src.get("platform_item_id")
        vid = src.get("version_id")
        if pid is None or not vid or not str(vid).startswith("v"):
            raise FlowError("pending_source_in_synthesis", f"来源 {sk} 缺少有效已核验 version_id（待核对材料不能进入合稿）",
                            ["先通过可信文本清单或人工确认完成核验"], stage="synthesis_gate")
        pid_s = str(pid)
        if (platform, pid_s) in seen_items:
            raise FlowError("duplicate_platform_item_as_multiple_sources",
                            f"平台 ID {pid_s} 被重复当作多条独立来源传入",
                            ["同一作品的多份副本或重复选取不构成多方共识，移除重复项"], stage="synthesis_gate")
        seen_items.add((platform, pid_s))

        vdir = store.version_dir(platform, pid_s, str(vid))
        if store.items_dir.resolve() not in vdir.resolve().parents:
            raise FlowError("version_outside_verified_store", f"版本目录越出已核验库：{vid}", [], stage="synthesis_gate")
        tpath = vdir / "transcript.json"
        if not tpath.is_file():
            raise FlowError("version_not_found", f"找不到版本 {vid} 的原稿文件", ["核对 version_id 是否正确"], stage="synthesis_gate")
        tr = json.loads(tpath.read_text(encoding="utf-8"))
        prov = tr.get("provenance") or {}
        src_ok = bool(prov.get("source_verified", tr.get("source_verified", False)))
        if tr.get("status") != "ready" or not tr.get("has_text") or not src_ok:
            raise FlowError("source_not_verified_or_pending",
                            f"版本 {vid} 不是来源已核验的可用稿（status={tr.get('status')}, source_verified={src_ok}）",
                            ["待核对、冲突或无正文版本不得进入可信合稿"], stage="synthesis_gate")
        if not has_strong_subtitle_basis(tr):
            raise FlowError("legacy_subtitle_source_untrusted", f"版本 {vid} 仅有弱来源依据（如仅文件名+MP4报告）",
                            ["使用可信文本清单或人工确认重新核验"], stage="synthesis_gate")
        st = transcript_integrity_status(tr, vdir, platform=platform, pid=pid_s, version_id=str(vid))
        if not st["ok"]:
            raise FlowError("source_transcript_integrity_failed",
                            f"版本 {vid} 原稿内容/分段完整性校验失败（{st['reason']}）",
                            ["先从可信源重建该版本再合稿"], stage="synthesis_gate")
        ub = _tr_usage_basis(store, platform, pid_s, tr)
        if ub not in allowed_usage_bases:
            raise FlowError("source_rights_not_cleared_for_synthesis",
                            f"版本 {vid} 的内容使用依据为「{ub}」，不在允许的合稿权利范围 {list(allowed_usage_bases)} 内",
                            ["仅将自有（own）或有明确许可（licensed）的材料纳入合稿；未核实第三方作品不得合稿"],
                            stage="synthesis_gate")
        nd = _norm_text_digest(tr.get("raw") or "")
        if nd in seen_norm_text:
            raise FlowError("duplicate_transcript_content_disguised",
                            f"来源 {sk} 的正文去空白后与另一条材料完全相同，疑似同一视频/同一文稿伪装多方来源",
                            ["去除重复文本来源；同一文稿的多份拷贝不能算多方印证"], stage="synthesis_gate")
        seen_norm_text.add(nd)
        ctx[sk] = {
            "source_key": sk, "platform": platform, "pid": pid_s, "vid": str(vid),
            "tr": tr, "vdir": vdir, "tpath": tpath, "usage_basis": ub,
            "segs_by_id": {s["id"]: s for s in (tr.get("segments") or [])},
            "raw_sha256": tr["raw_sha256"],
            "norm_sha": nd,
            "segments_digest": _segments_digest(tr.get("segments") or []),
            "has_time_segments": any(s.get("start") is not None for s in (tr.get("segments") or [])),
            "short_label": (src.get("short_label") or ""),
        }
    return ctx


def validate_citation(c: dict, ctx: dict) -> dict:
    """Validate one citation: source exists, segment exists, exact quote substring, no fake time."""
    sk = c.get("source_key")
    if sk not in ctx:
        raise FlowError("citation_unknown_source", f"引文指向未声明的来源：{sk!r}", [], stage="citation_check")
    info = ctx[sk]
    sid = c.get("segment_id")
    seg = info["segs_by_id"].get(sid)
    if seg is None:
        raise FlowError("citation_segment_not_found", f"来源 {sk} 不存在段落 segment_id={sid}",
                        ["核对 segment_id 是否属于该版本"], stage="citation_check")
    q = str(c.get("quote") or "").strip()
    if not q or q not in str(seg.get("text") or ""):
        raise FlowError("citation_quote_not_found", f"引文 quote 不是来源 {sk} 第 {sid} 段原文的子串：{q[:40]!r}",
                        ["quote 必须与该版本该段原文完全一致"], stage="citation_check")

    # Untimed paragraph material must never carry fabricated time.
    if seg.get("start") is None:
        for bad_key in ("start", "time_label", "time"):
            if c.get(bad_key) is not None and c.get(bad_key) != "":
                raise FlowError("untimed_segment_fake_time",
                                f"纯段落无时间材料（{sk} 第 {sid} 段）被附带了伪时间点 {bad_key}={c.get(bad_key)!r}",
                                ["无 start 的段落材料只能按段落号定位，不得伪造时间点"], stage="citation_check")
    elif c.get("start") is not None and c.get("start") != "":
        if abs(float(c["start"]) - float(seg["start"])) > 0.01:
            raise FlowError("citation_start_mismatch",
                            f"引文 start={c['start']} 与段落起点 {seg['start']} 不一致",
                            ["start 省略或与该段起点一致"], stage="citation_check")

    out = {
        "source_key": sk, "segment_id": sid, "quote": q,
        "label": str(c.get("label") or "").strip(),
        "start": seg.get("start"),  # ONLY segment's own start (None for untimed)
        "seg_text": str(seg.get("text") or ""),
        "timed": seg.get("start") is not None,
    }
    return out


def _distinct_source_count(cites: list) -> int:
    return len({c["source_key"] for c in cites})


def validate_claims_and_citations(store: Store, spec: dict, ctx: dict) -> list:
    """Validate whole spec & return flattened evidence rows (one row per claim-citation link)."""
    if not str(spec.get("topic_question") or "").strip():
        raise FlowError("missing_topic_question", "必须填写读者实际问题 topic_question", [], stage="synthesis_check")
    if not str(spec.get("direct_answer") or "").strip():
        raise FlowError("missing_direct_answer", "C 稿开头必须直接回答问题 direct_answer", [], stage="synthesis_check")

    questions = spec.get("questions") or []
    qids = [q.get("id") for q in questions]
    if not questions or any(not qid or not _SAFE_ID.match(str(qid)) for qid in qids) or len(set(qids)) != len(qids):
        raise FlowError("invalid_questions_list", "问题清单 questions 必须非空、id 合法且不重复", [], stage="synthesis_check")
    qid_set = set(qids)

    claim_ids = [c.get("id") for c in (spec.get("claims") or [])]
    if not claim_ids or any(not cid or not _SAFE_ID.match(str(cid)) for cid in claim_ids) or len(set(claim_ids)) != len(claim_ids):
        raise FlowError("invalid_claim_ids", "主张 id 必须非空、合法且不重复", [], stage="synthesis_check")

    by_id = {c["id"]: c for c in spec["claims"]}
    for dcid in spec.get("direct_answer_claim_ids") or []:
        if dcid not in by_id:
            raise FlowError("direct_answer_unknown_claim", f"direct_answer 引用了不存在的主张 {dcid}", [], stage="synthesis_check")
    if not spec.get("direct_answer_claim_ids"):
        raise FlowError("direct_answer_needs_claims", "direct_answer 必须声明支撑它的主张 ID（direct_answer_claim_ids）",
                        ["确保开头结论本身也能追溯证据"], stage="synthesis_check")

    rows = []
    for cl in spec["claims"]:
        cid = cl["id"]
        cat = cl.get("category")
        if cat not in CATEGORIES:
            raise FlowError("invalid_claim_category", f"主张 {cid} 分类不合法：{cat}", [], stage="synthesis_check")
        if cl.get("question_id") not in qid_set:
            raise FlowError("claim_unknown_question", f"主张 {cid} 的 question_id 不在问题清单内", [], stage="synthesis_check")
        if not str(cl.get("statement") or "").strip():
            raise FlowError("claim_empty_statement", f"主张 {cid} 缺少正文 statement", [], stage="synthesis_check")

        raw_cites = cl.get("citations") or []
        cites = [validate_citation(c, ctx) for c in raw_cites]

        if cat == "common":
            if _distinct_source_count(cites) < 2:
                raise FlowError("consensus_needs_distinct_sources",
                                f"共同观点 {cid} 的引用少于两条不同来源（可能把同一条视频的多个段落当成多方共识）",
                                ["共同观点必须至少引用两条不同的 platform_item_id 来源"], stage="synthesis_check")
            # Defense in depth: distinct raw contents among cited sources
            cited_norms = {ctx[s]["norm_sha"] for s in {c["source_key"] for c in cites}}
            if len(cited_norms) < 2:
                raise FlowError("consensus_same_content_sources",
                                f"共同观点 {cid} 所引来源正文内容相同，不能算多方独立印证",
                                ["去除同源重复稿"], stage="synthesis_check")
        elif cat == "real_divergence":
            if _distinct_source_count(cites) < 2:
                raise FlowError("divergence_needs_two_sources", f"分歧主张 {cid} 至少需要两个不同来源的主张作为依据",
                                ["注明哪两份来源持不同主张"], stage="synthesis_check")
        elif cat == "unique":
            uto = cl.get("unique_to")
            if not uto or uto not in ctx:
                raise FlowError("unique_missing_source", f"独有信息 {cid} 必须指定唯一归属来源 unique_to", [], stage="synthesis_check")
            if not cites or any(c["source_key"] != uto for c in cites):
                raise FlowError("unique_citations_not_single_source",
                                f"独有信息 {cid} 的引用必须全部来自其归属来源 {uto}",
                                ["独有信息指向唯一提到它的来源；跨源共识请放入 common"], stage="synthesis_check")
        elif cat == "unanswered":
            if cites:
                raise FlowError("unanswered_cannot_cite_as_answer",
                                f"未回答问题 {cid} 不允许附作答案引文（不能把别的段落硬凑成答案）",
                                ["把背景线索写入 detail 并明确标注非答案，citations 留空"], stage="synthesis_check")
            if not str(cl.get("why_unanswered") or "").strip() or not str(cl.get("needed_evidence") or "").strip():
                raise FlowError("unanswered_missing_reason",
                                f"未回答问题 {cid} 必须说明缺口原因 why_unanswered 与所需证据 needed_evidence", [], stage="synthesis_check")
        elif cat == "numeric_scope":
            nm = cl.get("numeric") or {}
            if not cites or any(not str(nm.get(k) or "").strip() for k in ("value", "unit", "scope", "condition")):
                raise FlowError("numeric_missing_unit_scope",
                                f"数字类主张 {cid} 必须提供引用及 numeric.value/unit/scope/condition（数值、单位、口径、适用条件）",
                                ["数字必须注明单位、统计口径与适用条件"], stage="synthesis_check")
        elif cat in ("conditional_diff", "editor_inference"):
            if cat == "conditional_diff" and not cites:
                raise FlowError("conditional_diff_needs_citation", f"条件差异主张 {cid} 必须有来源引用", [], stage="synthesis_check")

        # Mechanical overlap flag (only existence-level; semantic uniqueness judged separately)
        for c in cites:
            other_has = any(quote_in_other_source(c["quote"], sk_other, ctx) for sk_other in ctx if sk_other != c["source_key"])
            src_disp = ctx[c["source_key"]].get("short_label") or f"来源{sk_label_index(ctx, c['source_key'])}"
            label_default = f"{src_disp}·段{c['segment_id']}" if not c["timed"] else f"{src_disp}·{fmt_mmss(c['start'])}(段{c['segment_id']})"
            rows.append({
                "claim_id": cid, "question_id": cl["question_id"], "category": cat,
                "category_label": CATEGORIES[cat][0],
                "statement": cl["statement"], "source_key": c["source_key"],
                "segment_id": c["segment_id"], "start": c["start"], "quote": c["quote"],
                "label": c["label"] or label_default,
                "mechanical_quote_also_in_other_source": other_has,
                "source_version_id": ctx[c["source_key"]]["vid"],
                "source_raw_sha256": ctx[c["source_key"]]["raw_sha256"],
            })
    return rows


def quote_in_other_source(quote: str, other_sk: str, ctx: dict) -> bool:
    q = re.sub(r"\s+", "", quote or "")
    if len(q) < 6:
        return False
    return q in re.sub(r"\s+", "", ctx[other_sk]["tr"].get("raw") or "")


def sk_label_index(ctx: dict, sk: str) -> int:
    keys = list(ctx.keys())
    return keys.index(sk) + 1 if sk in keys else 1

_CSS = _CSS + r"""
:root { --bg:#fbfaf8; --ink:#24292f; --muted:#6b7280; --line:#ece9e2; }
body { background:var(--bg); line-height:1.88; }
.wrap { max-width:800px; padding-top:24px; }
.topbar { display:flex; flex-wrap:wrap; gap:14px; font-size:.88rem; margin-bottom:16px; }
.topbar a { margin-right:0; color:#3b62a8; font-weight:600; }
.hero h1 { font-size:1.75rem; margin:4px 0 8px; letter-spacing:.01em; }
.lead-sec { margin:18px 0 26px; padding:16px 20px; background:#fff; border:1px solid var(--line); border-radius:10px; }
.lead-h { border:none !important; font-size:.95rem !important; color:#4b5563; margin:0 0 6px !important; padding:0 !important; }
.lead-p { font-size:1.12rem; font-weight:500; line-height:1.85; margin:4px 0 10px; }
.flow-sec { margin:26px 0; }
.flow-sec h2 { font-size:1.26rem; border-bottom:1px solid var(--line); padding-bottom:8px; margin-bottom:12px; color:#111827; }
.flow-pblk { padding:4px 0 10px 14px; margin:10px 0; border-left:2px solid transparent; }
.flow-pblk.cat-infer { border-left:2px dashed #9333ea; background:#fdfaff; border-radius:0 8px 8px 0; padding:10px 12px 10px 16px; }
.flow-p { font-size:1.04rem; font-weight:400; color:#24292f; margin:6px 0; line-height:1.9; }
.numline { background:#faf9f6; padding:8px 12px; border-radius:6px; font-size:.97rem; }
.lbl { color:#6b7280; font-size:.9rem; }
.cites { display:flex; flex-wrap:wrap; gap:6px; align-items:center; margin:6px 0 2px; }
.cite { background:transparent; border:none; color:#2b5cb8; font-size:.85rem; font-weight:500; padding:1px 6px; text-decoration:underline; text-underline-offset:3px; }
.cite:hover { background:#eef4ff; }
.mini-meta { margin-top:4px; }
.cat-chip { display:inline-block; font-size:.75rem; color:#8a8f98; background:#f3f2ee; padding:0 8px; border-radius:4px; }
.cat-infer .cat-chip { color:#7e22ce; background:#f5efff; }
details.quote-detail { margin-top:2px; font-size:.82rem; }
details.quote-detail summary { color:#9aa0a6; }
details.audit-fold { margin-top:2px; font-size:.76rem; }
details.audit-fold summary { color:#b0b4bb; }
details.appx { background:#fff; border:1px solid var(--line); border-radius:10px; padding:12px 16px; margin:12px 0; }
details.appx summary { cursor:pointer; font-weight:600; color:#374151; font-size:.95rem; }
.notice-inline { color:#7c5a17; background:#fffbeb; border-radius:6px; padding:8px 12px; font-size:.85rem; }
.hist-banner { background:#fef2f2; border-color:#fca5a5; color:#991b1b; }
article:target { background:#fff7d6; border-radius:8px; padding:8px 12px; }
.fold-hint { margin-left:8px; font-size:.8rem; color:#9aa0a6; font-weight:400; }
.meta-fold summary { display:flex; flex-wrap:wrap; align-items:center; gap:4px; }
@media (max-width:600px) { .hero h1 { font-size:1.42rem; } .lead-p { font-size:1.05rem; } .flow-p { font-size:1rem; } }
"""

# Tail appended after line 349 (sk_label_index) of original app/synthesis.py


_SNAPSHOT_NOTICE = (
    "静态导出为生成时快照：只反映生成时刻的版本与使用依据状态，不承诺联网追踪后续权利变化，"
    "也不承诺自动撤回已保存的静态页面；再次使用前请重新运行 scripts/check_synthesis.py 综合检查。"
)


def assert_citations_fresh(store: Store, manifest: dict, require_current: bool = True) -> dict:
    """Only verify that citations still match the bound version content/segments (and current pointer if required).

    Does NOT check content usage rights (usage_basis). Never treat its success as permission to continue using
    the material; use evaluate_synthesis_snapshot / scripts/check_synthesis.py for combined eligibility.
    """
    if not manifest or "bound_sources" not in manifest:
        raise FlowError("invalid_synthesis_manifest", "缺少 synthesis_manifest 版本绑定信息", [], stage="freshness_check")
    for b in manifest["bound_sources"]:
        sk, platform, pid, vid = b["source_key"], b["platform"], b["platform_item_id"], b["version_id"]
        vdir = store.version_dir(platform, pid, vid)
        tpath = vdir / "transcript.json"
        if not tpath.is_file():
            raise FlowError("stale_citation_source_version", f"来源 {sk} 绑定版本 {vid} 的原稿文件已不存在",
                            ["原稿已删除或移动，重新生成合稿"], stage="freshness_check")
        tr = json.loads(tpath.read_text(encoding="utf-8"))
        st = transcript_integrity_status(tr, vdir, platform=platform, pid=pid, version_id=vid)
        if not st["ok"] or tr.get("raw_sha256") != b.get("raw_sha256") or _segments_digest(tr.get("segments") or []) != b.get("segments_sha256"):
            raise FlowError("stale_citation_source_version",
                            f"来源 {sk} 版本 {vid} 的实际分段或原文哈希已偏离生成时快照，原引用已过期",
                            ["禁止沿用旧引用结论，基于新原稿重新生成合稿"], stage="freshness_check")
        if require_current:
            cur = store.get_current(platform, pid)
            if not cur or cur.get("version_id") != vid:
                raise FlowError("stale_citation_source_version",
                                f"来源 {sk} 当前有效版本已更新为 {(cur or {}).get('version_id')}，而合稿仍基于历史版本 {vid}",
                                ["确认是否改用新版本重新生成合稿；历史合稿不可冒充最新版本"], stage="freshness_check")
    return {
        "ok": True, "citation_matches": True, "require_current": require_current,
        "checked_sources": len(manifest["bound_sources"]),
        "usage_basis_checked": False, "can_continue_use": None,
        "meaning_zh": "引用仍匹配（仅证明引文与绑定版本原文/分段哈希一致），未核查当前使用依据，不代表允许继续使用",
    }


def check_usage_clearance(store: Store, manifest: dict, allowed_usage_bases=("own", "licensed")) -> dict:
    """Non-raising check of CURRENT content usage basis per bound source item."""
    per = []
    reasons = []
    for b in (manifest or {}).get("bound_sources", []):
        platform, pid, sk = b["platform"], b["platform_item_id"], b["source_key"]
        vdir = store.version_dir(platform, pid, b["version_id"])
        tpath = vdir / "transcript.json"
        tr = json.loads(tpath.read_text(encoding="utf-8")) if tpath.is_file() else {}
        ub = _tr_usage_basis(store, platform, pid, tr)
        ok = ub in allowed_usage_bases
        per.append({"source_key": sk, "platform_item_id": pid, "usage_basis": ub, "cleared": ok})
        if not ok:
            reasons.append(f"来源 {sk} 当前使用依据为 {ub}，不在允许范围 {list(allowed_usage_bases)} 内")
    ok = bool(per) and not reasons
    return {
        "ok": ok, "usage_basis_checked": True, "per_source": per, "reasons": reasons,
        "allowed_usage_bases": list(allowed_usage_bases),
        "meaning_zh": "可以继续使用的权利条件核验（核查当前内容使用依据是否仍在许可范围）",
    }


def evaluate_synthesis_snapshot(store: Store, manifest: dict, require_current: bool = True,
                                allowed_usage_bases=("own", "licensed")) -> dict:
    """Comprehensive non-raising report separating citation match from usage eligibility."""
    cit = {"ok": False, "error_code": "", "message": ""}
    try:
        r = assert_citations_fresh(store, manifest, require_current=require_current)
        cit = {"ok": True, "error_code": "", "message": r["meaning_zh"]}
    except FlowError as e:
        cit = {"ok": False, "error_code": e.code, "message": e.message}
    use = check_usage_clearance(store, manifest, allowed_usage_bases=allowed_usage_bases)
    can = bool(cit["ok"] and use["ok"])
    return {
        "引用匹配核验_citation_freshness": {
            **cit, "中文含义": "引用仍匹配（绑定版本原文/分段哈希未变，且按参数要求核对是否仍为当前版本）",
        },
        "使用依据核验_usage_clearance": use,
        "can_continue_use": can,
        "可以继续使用": can,
        "结论说明": ("引用仍匹配且当前使用依据允许使用" if can else
                     f"不可作为当前可用合稿继续使用：引用匹配={'是' if cit['ok'] else '否'}（{cit['error_code'] or '通过'}），"
                     f"使用依据合规={'是' if use['ok'] else '否'}"),
        "snapshot_notice": _SNAPSHOT_NOTICE,
        "require_current": require_current,
    }


def assert_synthesis_usable(store: Store, manifest: dict, require_current: bool = True,
                            allowed_usage_bases=("own", "licensed")) -> dict:
    rep = evaluate_synthesis_snapshot(store, manifest, require_current=require_current,
                                      allowed_usage_bases=allowed_usage_bases)
    if not rep["引用匹配核验_citation_freshness"]["ok"]:
        raise FlowError(rep["引用匹配核验_citation_freshness"]["error_code"] or "stale_citation_source_version",
                        rep["引用匹配核验_citation_freshness"]["message"], [], stage="freshness_check")
    if not rep["使用依据核验_usage_clearance"]["ok"]:
        raise FlowError("source_rights_not_cleared_for_synthesis",
                        "；".join(rep["使用依据核验_usage_clearance"]["reasons"]), [], stage="synthesis_gate")
    return rep


def compute_reader_char_counts(spec: dict) -> dict:
    """Unified reader-facing character count (reviewer-aligned formula).

    Counts len(str(value).strip()) for EVERY reader-facing field value rendered in <main>:
    direct_answer + statement + detail (if present) + condition_label (if present)
    + numeric value/unit/scope/condition + why_unanswered/needed_evidence.
    Excludes headings, labels/tags, navigation, citation links & quote excerpts, source/evidence tables,
    and collapsible audit metadata (listed explicitly in excluded_items).
    """
    pairs = [("direct_answer", str(spec.get("direct_answer") or "").strip())]
    for cl in spec.get("claims") or []:
        pairs.append(("statement", str(cl.get("statement") or "").strip()))
        if str(cl.get("detail") or "").strip():
            pairs.append(("detail", str(cl.get("detail") or "").strip()))
        if str(cl.get("condition_label") or "").strip():
            pairs.append(("condition_label", str(cl.get("condition_label") or "").strip()))
        if cl.get("category") == "numeric_scope":
            nm = cl.get("numeric") or {}
            for k in ("value", "unit", "scope", "condition"):
                pairs.append((f"numeric_{k}", str(nm.get(k) or "").strip()))
        if cl.get("category") == "unanswered":
            pairs.append(("why_unanswered", str(cl.get("why_unanswered") or "").strip()))
            pairs.append(("needed_evidence", str(cl.get("needed_evidence") or "").strip()))
    total = sum(len(v) for _, v in pairs)
    by_field = {}
    for k, v in pairs:
        by_field[k] = by_field.get(k, 0) + len(v)
    return {
        "main_reader_chars": total,
        "counting_rule": "sum(len(str(value).strip())) 对主阅读区全部面向读者的字段值求和（与负责人复核公式一致）",
        "included_items": [
            "开头直接回答 direct_answer", "每条主张正文 statement", "若展示的条件/细节 detail 与 condition_label",
            "数字主张展示的 numeric.value（数值）、unit（单位）、scope（统计口径）、condition（适用条件）",
            "未答问题展示的 why_unanswered（未答原因）与 needed_evidence（所需证据）",
        ],
        "excluded_items": [
            "文章标题与小节标题（h1/h2）", "分类标签与固定字段标签词（如「适用条件：」「出处：」）",
            "导航链接、引文链接文字及折叠附录中的原文引句", "来源权利表与完整结构化证据表（折叠附录）",
            "主张内部编号、版本 ID/哈希等审计元数据（折叠附录）", "页顶材料性质提示与快照警示横幅（元信息）",
        ],
        "by_field_chars": by_field,
    }


class _RFieldCounter(__import__("html.parser", fromlist=["HTMLParser"]).HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.values = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        if self.skip_depth:
            self.skip_depth += 1
            return
        if tag in ("script", "style"):
            self.skip_depth = 1
            return
        rf = d.get("data-rfield")
        if rf is not None:
            self.stack.append((tag, rf, []))

    def handle_endtag(self, tag):
        if self.skip_depth:
            self.skip_depth -= 1
            return
        if self.stack and self.stack[-1][0] == tag:
            _, rf, buf = self.stack.pop()
            self.values.append((rf, len("".join(buf).strip())))

    def handle_data(self, data):
        if not self.skip_depth and self.stack:
            self.stack[-1][2].append(data)


def count_html_reader_chars(html_text: str) -> dict:
    """Independently recount rendered HTML main-body text via data-rfield spans only."""
    from html.parser import HTMLParser
    main_m = re.search(r'<main\b[^>]*data-reader-body="main"[^>]*>(.*?)</main>', html_text, re.S)
    if not main_m:
        raise FlowError("reader_body_region_missing", "HTML 缺少 data-reader-body=\"main\" 主阅读区", [], stage="synthesis_check")
    p = _RFieldCounter()
    p.feed(main_m.group(1))
    return {"html_reader_chars": sum(n for _, n in p.values), "fields": p.values}


def _citation_html(c_row: dict, sources_rel_dir: str, cid: str, with_quote: bool = False) -> str:
    href = f"{esc(sources_rel_dir)}/{esc(c_row['source_key'])}/reader.html?back=claim-{esc(cid)}#seg-{int(c_row['segment_id'])}"
    start_attr = f' data-start="{c_row["start"]}"' if c_row["start"] is not None else ""
    s_attr = f' data-source="{esc(c_row["source_key"])}"'
    a = f'<a class="cite" href="{href}" data-cid="{esc(cid)}"{s_attr} data-seg="{int(c_row["segment_id"])}"{start_attr} title="{esc(c_row["quote"])}">{esc(c_row["label"])}</a>'
    return a


def _claim_citations_block(c_rows: list, sources_rel_dir: str, cid: str) -> str:
    rows = [r for r in c_rows if r["claim_id"] == cid]
    if not rows:
        return ""
    out = ['<div class="cites"><span class="lbl">出处：</span>']
    for r in rows:
        out.append(_citation_html(r, sources_rel_dir, cid))
    out.append("</div>")
    return "".join(out)


def _claim_audit_fold_html(c_rows: list, cl: dict, cid: str) -> str:
    cat_label = CATEGORIES[cl["category"]][0]
    bound_vids = sorted({r["source_version_id"] for r in c_rows if r["claim_id"] == cid})
    parts = [f'<details class="audit-fold meta-fold"><summary><span class="cat-chip">{esc(cat_label)}</span><span class="fold-hint">引文原文与版本信息</span></summary>']
    for r in [x for x in c_rows if x["claim_id"] == cid]:
        parts.append(f'<div class="qquote"><strong>{esc(r["label"])}</strong>「{esc(r["quote"])}」</div>')
    parts.append(f'<p class="meta">条目 {esc(cid)} ｜ 类别 {esc(cat_label)} ｜ 绑定版本 {esc(", ".join(bound_vids))}</p>')
    parts.append('</details>')
    return "".join(parts)


def _direct_answer_cites_html(da_rows: list, sources_rel_dir: str) -> str:
    if not da_rows:
        return ""
    seen = set()
    out = ['<div class="cites"><span class="lbl">开头依据：</span>']
    for r in da_rows:
        key = (r["source_key"], r["segment_id"])
        if key in seen:
            continue
        seen.add(key)
        out.append(_citation_html(r, sources_rel_dir, r["claim_id"]))
    out.append("</div>")
    return "".join(out)


def _md_link_for_row(r: dict, sources_rel_dir: str, cid: str) -> str:
    href = f"{sources_rel_dir}/{r['source_key']}/reader.html?back=claim-{cid}#seg-{int(r['segment_id'])}"
    return f"[{r['label']}]({href})"


def _count_c_prose_chars(spec: dict) -> int:
    return compute_reader_char_counts(spec)["main_reader_chars"]


def _count_a_prose_chars(a_items: list) -> int:
    return sum(len(p.get("text", "").strip()) for it in a_items for p in it.get("paragraphs", []))


def _numeric_reader_html(nm: dict) -> str:
    # Labels live OUTSIDE data-rfield spans so only actual field values are counted.
    return ('<p class="flow-p numline"><span class="lbl">数值与口径：</span>'
            f'<strong data-rfield="numeric_value">{esc(nm["value"])}</strong>'
            f'（单位：<span data-rfield="numeric_unit">{esc(nm["unit"])}</span>）'
            f'<br><span class="lbl">统计口径：</span><span data-rfield="numeric_scope">{esc(nm["scope"])}</span>'
            f'<br><span class="lbl">适用条件：</span><span data-rfield="numeric_condition">{esc(nm["condition"])}</span></p>')


def _unanswered_reader_html(cl: dict) -> str:
    return (f'<p class="flow-p"><span class="lbl">为什么还没答案：</span><span data-rfield="why_unanswered">{esc(cl["why_unanswered"])}</span></p>'
            f'<p class="flow-p"><span class="lbl">要回答它需要：</span><span data-rfield="needed_evidence">{esc(cl["needed_evidence"])}</span></p>')


def _md_claim_lines(cl: dict, c_rows: list, sources_rel_dir: str) -> list:
    out = [cl["statement"], ""]
    if str(cl.get("detail") or "").strip():
        out += [cl["detail"], ""]
    if str(cl.get("condition_label") or "").strip():
        out += [cl["condition_label"], ""]
    if cl["category"] == "numeric_scope":
        nm = cl["numeric"]
        out += [f'数值与口径：**{nm["value"]}**（单位：{nm["unit"]}）  ', f'统计口径：{nm["scope"]}  ', f'适用条件：{nm["condition"]}', ""]
    if cl["category"] == "unanswered":
        out += [f'为什么还没答案：{cl["why_unanswered"]}  ', f'要回答它需要：{cl["needed_evidence"]}', ""]
    if c_rows:
        out += ["出处：" + "、".join(_md_link_for_row(r, sources_rel_dir, cl["id"]) for r in c_rows), ""]
    return out


def build_synthesis_package(store: Store, spec: dict, out_dir: Path,
                            ab_bundle: dict | None = None,
                            require_current_version: bool | None = None,
                            allow_historical: bool = False,
                            allowed_usage_bases: tuple = ("own", "licensed")) -> dict:
    """Main generic local entry. Default REJECTS stale (non-current) sources before writing anything.

    Explicit historical mode requires allow_historical=True (and require_current_version not forced True);
    it never auto-rebinds version_id to the new current version and labels pages as historical snapshots.
    """
    t0 = time.perf_counter()
    out = Path(out_dir)
    if allow_historical and require_current_version is True:
        raise FlowError("conflicting_historical_flags", "allow_historical=True 与 require_current_version=True 冲突", [], stage="synthesis_gate")
    # Silent stale builds are never allowed by default: only explicit allow_historical=True opens historical mode.
    effective_require_current = not allow_historical

    # ---- PRE-FLIGHT: all gates & checks BEFORE creating out_dir or writing files ----
    ctx = verify_sources_gate(store, spec.get("sources") or [], allowed_usage_bases=allowed_usage_bases)
    rows = validate_claims_and_citations(store, spec, ctx)

    src_meta = []
    bound_sources = []
    any_noncurrent = False
    for idx, src in enumerate(spec["sources"]):
        sk = src["source_key"]
        info = ctx[sk]
        cur = store.get_current(info["platform"], info["pid"])
        cur_vid = (cur or {}).get("version_id")
        is_cur = bool(cur and cur_vid == info["vid"])
        if not is_cur:
            any_noncurrent = True
        if effective_require_current and not is_cur:
            raise FlowError("stale_citation_source_version",
                            f"来源 {sk} 当前最新版本为 {cur_vid}，而合稿请求引用的是历史版本 {info['vid']}；默认模式拒绝以旧稿生成普通合稿",
                            ["基于当前最新原稿重新核对主张与引文后再构建；如确需查看旧快照须显式 allow_historical=True"],
                            stage="synthesis_gate")
        src_meta.append({
            "source_key": sk, "label": src.get("label") or f"来源{sk_label_index(ctx, sk)}",
            "platform": info["platform"], "platform_item_id": info["pid"],
            "version_id": info["vid"], "current_version_id_at_build": cur_vid,
            "segment_count": len(info["segs_by_id"]), "usage_basis": info["usage_basis"],
            "relevance_reason": src.get("relevance_reason") or "",
            "rights_basis": src.get("rights_basis") or "",
            "evidence_limitations": src.get("evidence_limitations") or "",
            "is_current_version": is_cur,
        })
        bound_sources.append({
            "source_key": sk, "platform": info["platform"], "platform_item_id": info["pid"],
            "version_id": info["vid"], "raw_sha256": info["raw_sha256"],
            "segments_sha256": info["segments_digest"],
        })

    snapshot_mode = "historical" if (allow_historical and any_noncurrent) else "current"
    char_info = compute_reader_char_counts(spec)
    spec_sha = sha256_text(canonical_json(spec))
    manifest = {
        "schema_version": 1, "kind": "synthesis_manifest",
        "created_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
        "spec_sha256": spec_sha, "topic_question": spec["topic_question"],
        "bound_sources": bound_sources,
        "provenance_meta": spec.get("provenance_meta") or {},
        "require_current_version": effective_require_current,
        "snapshot_mode": snapshot_mode,
        "snapshot_notice": _SNAPSHOT_NOTICE,
        "reader_char_counting": char_info,
    }

    # ---- Render into memory / temp where possible; all gates already passed ----
    out.mkdir(parents=True, exist_ok=True)
    for m in src_meta:
        sk = m["source_key"]
        sdir = out / "sources" / sk
        sdir.mkdir(parents=True, exist_ok=True)
        info = ctx[sk]
        rel_back = os.path.relpath(out / "index.html", sdir).replace("\\", "/")
        old_pres = store.load_presentation(info["platform"], info["pid"]) or {}
        m_info = store._verified_media_info(info["tr"])
        rvp = store._match_media_candidate(old_pres.get("resolved_video_path"), m_info) or store._match_media_candidate((m_info or {}).get("path"), m_info)
        if old_pres:
            state = dict(old_pres, resolved_video_path=rvp, usage_basis=m["usage_basis"])
        else:
            state = {
                "usage_basis": m["usage_basis"],
                "content_rights": make_rights(m["usage_basis"], declared_by="synthesis_source", note=src_rights_note(src_meta, sk)),
                "resolved_video_path": rvp,
            }
        state.setdefault("visual_dependent", (info["tr"].get("quality_flags") or {}).get("visual_dependent", "否"))
        state.setdefault("visual_note", "")
        sh_path = sdir / "reader.html"
        write_reader(info["tpath"], sh_path, note=None, state=state, back_url=rel_back, back_label="返回合稿文章")
        m["reader_html_rel"] = f"sources/{sk}/reader.html"

    for r in rows:
        sh = (out / m_path_for(out, src_meta, r["source_key"])).read_text(encoding="utf-8")
        if f'id="seg-{r["segment_id"]}"' not in sh:
            raise FlowError("source_reader_anchor_missing", f"来源页缺少锚点 seg-{r['segment_id']}", [], stage="synthesis_render")

    # Evidence CSV (unchanged schema for downstream tooling)
    csv_buf = io.StringIO()
    w = csv.writer(csv_buf, lineterminator="\n")
    w.writerow(["claim_id", "问题ID", "类别", "主张/内容", "来源标签", "来源平台ID", "版本ID", "段落ID", "时间点秒(空为无时间)", "引文原文", "机械重引检测(他源也含同句)"])
    src_by_sk = {m["source_key"]: m for m in src_meta}
    for r in rows:
        w.writerow([r["claim_id"], r["question_id"], r["category_label"], r["statement"], r["label"],
                    src_by_sk[r["source_key"]]["platform_item_id"], r["source_version_id"], r["segment_id"],
                    "" if r["start"] is None else r["start"], r["quote"],
                    "是" if r["mechanical_quote_also_in_other_source"] else "否"])
    (out / "证据表.csv").write_text("﻿" + csv_buf.getvalue(), encoding="utf-8")

    # ---- Markdown export (same main prose values + sources appendix) ----
    art_title = spec.get("article_title") or spec["topic_question"]
    md_lines = [f"# {art_title}", ""]
    md_lines.append("> " + (spec.get("material_disclaimer") or "跨视频结构化知识整合稿（本地生成）"))
    md_lines.append(f"> 快照说明：{_SNAPSHOT_NOTICE}")
    if snapshot_mode == "historical":
        stale_list = [f"{m['label']}：绑定 {m['version_id']}（构建时最新 {m['current_version_id_at_build']}）"
                      for m in src_meta if not m["is_current_version"]]
        md_lines.append("> ⚠ 历史版本快照（非当前最新版本）：" + "；".join(stale_list) + "。不自动换绑到新版本。")
    md_lines += ["", "## 先说结论", "", spec["direct_answer"], ""]
    da_rows = [r for r in rows if r["claim_id"] in (spec.get("direct_answer_claim_ids") or [])]
    if da_rows:
        seen_pairs, links = set(), []
        for r in da_rows:
            key = (r["claim_id"], r["source_key"], r["segment_id"])
            if key not in seen_pairs:
                seen_pairs.add(key)
                links.append(_md_link_for_row(r, "sources", r["claim_id"]))
        md_lines.append("开头依据：" + "、".join(links))
        md_lines.append("")
    for q in spec["questions"]:
        md_lines += [f"## {q['title']}", ""]
        for cl in [c for c in spec["claims"] if c["question_id"] == q["id"]]:
            md_lines += _md_claim_lines(cl, [r for r in rows if r["claim_id"] == cl["id"]], "sources")
    md_lines += ["## 附录：来源权利与证据局限（默认折叠信息）", ""]
    for m in src_meta:
        md_lines.append(f"- **{m['label']}**（版本 `{m['version_id']}`，构建时最新 `{m['current_version_id_at_build']}`）：权利依据：{m['rights_basis']}；相关性：{m['relevance_reason']}；局限：{m['evidence_limitations']}")
    md_lines.append("")
    (out / "C_跨视频整合.md").write_text("\n".join(md_lines), encoding="utf-8")

    # ---- Main HTML article page (fluent reading flow + collapsible audit appendix) ----
    pm = spec.get("provenance_meta") or {}
    parts = ["<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">",
             '<meta name="viewport" content="width=device-width, initial-scale=1">',
             f"<title>{esc(art_title)} · 跨视频整合阅读页</title><style>{_CSS}</style></head><body><div class=\"wrap\">",
             ('<nav class="topbar">' + ('<a href="compare.html">A/B/C 对照</a>' if ab_bundle else '') +
              '<a href="C_跨视频整合.md">Markdown 导出</a><a href="#evidence">证据与来源附录</a></nav>'),
             f'<header class="hero"><h1>{esc(art_title)}</h1>',
             '<p class="meta">基于三份讲稿的跨文本整理（按段落定位，不伪造时间点）'
             + ('｜含时间轴段落' if any(ctx[m["source_key"]]["has_time_segments"] for m in src_meta) else '')
             + '</p>',
             f'<p class="notice-inline">{esc(spec.get("material_disclaimer") or "")}</p>',
             f'<p class="meta">使用依据：{esc(" / ".join(sorted({m["usage_basis"] for m in src_meta})))}（生成时状态）</p>']
    if snapshot_mode == "historical":
        stale_txt = "；".join(f"{m['label']}绑定版本 {m['version_id']}（当前最新为 {m['current_version_id_at_build']}）" for m in src_meta if not m["is_current_version"])
        parts.append(f'<div class="notice hist-banner"><strong>历史版本快照（非当前最新版本）：</strong>{esc(stale_txt)}。本页只呈现绑定的旧版本原文依据，不自动换绑到新版本；若需当前结论请基于新版本重新生成。</div>')
    parts.append('</header>')

    parts.append('<main id="article-main" data-reader-body="main">')
    parts.append('<section class="lead-sec"><h2 class="lead-h">先说结论</h2>')
    parts.append(f'<p class="lead-p" data-rfield="direct_answer">{esc(spec["direct_answer"])}</p>')
    parts.append(_direct_answer_cites_html(da_rows, "sources"))
    parts.append('</section>')

    for q in spec["questions"]:
        parts.append(f'<section class="flow-sec" id="q-{esc(q["id"])}"><h2>{esc(q["title"])}</h2>')
        for cl in [c for c in spec["claims"] if c["question_id"] == q["id"]]:
            cid, cat = cl["id"], cl["category"]
            cat_label, cat_cls = CATEGORIES[cat]
            parts.append(f'<article class="flow-pblk {cat_cls}" id="claim-{esc(cid)}">')
            parts.append(f'<p class="flow-p" data-rfield="statement">{esc(cl["statement"])}</p>')
            if str(cl.get("detail") or "").strip():
                parts.append(f'<p class="flow-p" data-rfield="detail">{esc(cl["detail"])}</p>')
            if str(cl.get("condition_label") or "").strip():
                parts.append(f'<p class="flow-p" data-rfield="condition_label">{esc(cl["condition_label"])}</p>')
            if cat == "numeric_scope":
                parts.append(_numeric_reader_html(cl["numeric"]))
            if cat == "unanswered":
                parts.append(_unanswered_reader_html(cl))
            parts.append(_claim_citations_block(rows, "sources", cid))
            parts.append(_claim_audit_fold_html(rows, cl, cid))
            parts.append('</article>')
        parts.append('</section>')
    parts.append('</main>')

    # Collapsible appendix (excluded from main reader chars, counted & listed separately)
    parts.append('<div id="appendix">')
    parts.append('<details class="appx" id="sources"><summary>附录一：来源权利、版本与证据局限（点击展开）</summary><div class="table-scroll"><table>')
    parts.append("<tr><th>来源</th><th>绑定版本</th><th>权利依据与清单来源</th><th>相关性</th><th>证据局限</th></tr>")
    for m in src_meta:
        parts.append(f'<tr><td><a class="cite" href="{m["reader_html_rel"]}">{esc(m["label"])}</a><div class="meta">{esc(m["platform"])} · {m["segment_count"]} 段</div></td>'
                     f'<td><code>{esc(m["version_id"])}</code><div class="meta">使用依据（生成时）：{esc(m["usage_basis"])}</div></td>'
                     f'<td>{esc(m["rights_basis"])}</td><td>{esc(m["relevance_reason"])}</td><td>{esc(m["evidence_limitations"])}</td></tr>')
    parts.append("</table></div></details>")

    parts.append('<details class="appx" id="evidence"><summary>附录二：完整证据表与版本指纹（点击展开，可下载 CSV）</summary>'
                 '<p class="meta">下载 <a href="证据表.csv">证据表.csv</a>（UTF-8 BOM，' + str(len(rows)) + ' 行引文记录）。</p><div class="table-scroll"><table>')
    parts.append("<tr><th>类别 / 主张</th><th>引用位置（可点击）</th><th>引文原文片段</th><th>版本与机械重引提示</th></tr>")
    for r in rows:
        parts.append(f'<tr><td><strong>{esc(r["category_label"])}</strong><div>{esc(r["statement"])}</div></td>'
                     f'<td>{_citation_html(r, "sources", r["claim_id"])}</td>'
                     f'<td>{esc(r["quote"])}</td><td><span class="meta">{esc(r["source_version_id"])}</span><br>{"他源亦含相同原句" if r["mechanical_quote_also_in_other_source"] else "无原句级重引"}</td></tr>')
    parts.append("</table></div></details>")

    parts.append('<details class="appx" id="audit"><summary>附录三：字数口径、生成方式与快照说明（点击展开）</summary>')
    parts.append(f'<p class="meta">本页主阅读区正文字符实测（统一口径）：{char_info["main_reader_chars"]} 字符。计数规则：{esc(char_info["counting_rule"])}。</p>')
    parts.append('<p class="meta"><strong>计入项：</strong>' + esc("；".join(char_info["included_items"])) + '。</p>')
    parts.append('<p class="meta"><strong>排除项：</strong>' + esc("；".join(char_info["excluded_items"])) + '。</p>')
    parts.append(f'<p class="meta">生成方式：{esc(pm.get("writer_label") or "")} ｜ 主张来源：{esc(pm.get("claims_writer_label") or "")}</p>')
    parts.append(f'<p class="meta">{esc(_SNAPSHOT_NOTICE)}</p>')
    parts.append(f'<p class="meta">主张数据指纹：<code>{esc(spec_sha[:16])}</code> ｜ 快照模式：{esc(snapshot_mode)}</p>')
    parts.append('</details></div>')
    parts.append("</div></body></html>")
    html_text = "".join(parts)
    # Self-verify HTML independent recount matches spec field formula before writing index.html
    recounted = count_html_reader_chars(html_text)["html_reader_chars"]
    if recounted != char_info["main_reader_chars"]:
        raise FlowError("reader_char_html_mismatch", f"HTML 复算字符 {recounted} 与字段统计 {char_info['main_reader_chars']} 不一致", [], stage="synthesis_check")
    (out / "index.html").write_text(html_text, encoding="utf-8")
    (out / "synthesis_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    c_chars = char_info["main_reader_chars"]
    a_chars, b_chars = 0, 0
    if ab_bundle:
        a_chars, b_chars = _write_ab_and_compare(out, ab_bundle, spec, rows, src_meta, ctx, char_info, snapshot_mode)

    elapsed = round(time.perf_counter() - t0, 4)
    return {
        "ok": True, "index_html": str(out / "index.html"), "markdown": str(out / "C_跨视频整合.md"),
        "evidence_csv": str(out / "证据表.csv"), "manifest": str(out / "synthesis_manifest.json"),
        "out_dir": str(out), "citations_count": len(rows), "claims_count": len(spec["claims"]),
        "c_prose_chars": c_chars, "c_main_reader_chars": c_chars, "a_prose_chars": a_chars, "b_prose_chars": b_chars,
        "length_ratios_to_c": {"A/C": round(a_chars / c_chars, 3) if c_chars else None,
                               "B/C": round(b_chars / c_chars, 3) if c_chars else None},
        "c_ratios_to_ab": {"C/A": round(c_chars / a_chars, 3) if a_chars else None,
                           "C/B": round(c_chars / b_chars, 3) if b_chars else None},
        "reader_char_counting": char_info,
        "snapshot_mode": snapshot_mode,
        "build_system_elapsed_sec": elapsed,
        "manifest_sha256": hashlib_sha256_file(out / "synthesis_manifest.json"),
    }


def _write_ab_and_compare(out: Path, ab_bundle: dict, spec: dict, rows: list, src_meta: list, ctx: dict,
                          char_info: dict, snapshot_mode: str) -> tuple[int, int]:
    """Render frozen A summaries & B raw prompt output pages + 3-column compare page (A/B prose untouched)."""
    a_items = ab_bundle["a_items"]
    b_text = ab_bundle["b_text"]
    meta_a = ab_bundle.get("meta_a") or {}
    meta_b = ab_bundle.get("meta_b") or {}

    for it in a_items:
        for p in it.get("paragraphs", []):
            p["_validated_cites"] = [validate_citation(c, ctx) for c in (p.get("citations") or [])]

    a_parts = ["<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">",
               '<meta name="viewport" content="width=device-width, initial-scale=1">',
               f'<title>加工方式 A：逐条摘要 · {esc(spec["topic_question"])}</title><style>{_CSS}</style></head><body><div class="wrap">',
               '<nav class="topbar"><a href="index.html">C 跨视频整合稿</a><a href="B_通用整合基线.html">B 基线</a><a href="compare.html">A/B/C 对照</a></nav>',
               '<div class="card"><h1>加工方式 A：三篇各自逐条摘要</h1>',
               f'<p class="meta">生成方式：{esc(meta_a.get("writer_label") or "按逐条摘要提示词生成")}；原始冻结文案未改动，本页由本地程序排版。</p></div>',
               '<main data-reader-body="main">']
    for i, it in enumerate(a_items):
        a_parts.append(f'<section class="card"><h2>{esc(it.get("heading") or f"摘要 {i+1}")}</h2>')
        for p in it.get("paragraphs", []):
            a_parts.append(f'<p data-rfield="prose">{esc(p.get("text"))}</p>')
            if p.get("_validated_cites"):
                a_parts.append('<div class="cites"><span class="lbl">对应原稿：</span>')
                for c in p["_validated_cites"]:
                    a_parts.append(f'<a class="cite" href="sources/{esc(c["source_key"])}/reader.html#seg-{int(c["segment_id"])}">{esc("段落" + str(c["segment_id"]))}</a>')
                a_parts.append("</div>")
        a_parts.append("</section>")
    a_parts.append("</main></div></body></html>")
    (out / "A_逐条摘要.html").write_text("".join(a_parts), encoding="utf-8")

    b_parts = ["<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">",
               '<meta name="viewport" content="width=device-width, initial-scale=1">',
               f'<title>加工方式 B：普通提示词一次整合基线 · {esc(spec["topic_question"])}</title><style>{_CSS}</style></head><body><div class="wrap">',
               '<nav class="topbar"><a href="index.html">C 跨视频整合稿</a><a href="A_逐条摘要.html">A 逐条摘要</a><a href="compare.html">A/B/C 对照</a></nav>',
               '<div class="card"><h1>加工方式 B：普通提示词一次性整合基线</h1>',
               f'<p class="meta">生成方式：{esc(meta_b.get("writer_label") or "同一可用模型 + 普通提示词一次生成")}；正文与冻结原始输出逐字一致（未做人工润色加工）。</p>',
               '<p class="meta">提示词记录见 B_提示词.txt，原始输出见 B_原始输出.md（本页正文与此逐字对应）。</p></div>',
               '<main data-reader-body="main"><section class="card">']
    for para in b_text.splitlines():
        if para.strip():
            b_parts.append(f'<p data-rfield="prose">{esc(para.strip())}</p>')
    b_parts.append('</section></main></div></body></html>')
    (out / "B_通用整合基线.html").write_text("".join(b_parts), encoding="utf-8")
    (out / "B_原始输出.md").write_text(b_text, encoding="utf-8")

    a_chars = _count_a_prose_chars(a_items)
    b_chars = sum(len(line.strip()) for line in b_text.splitlines() if line.strip())
    c_chars = char_info["main_reader_chars"]

    cmp_parts = ["<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">",
                 '<meta name="viewport" content="width=device-width, initial-scale=1">',
                 f'<title>A / B / C 加工方式对照 · {esc(spec["topic_question"])}</title><style>{_CSS}</style></head><body><div class="wrap">',
                 '<nav class="topbar"><a href="index.html">C 修订版主阅读页</a><a href="A_逐条摘要.html">A 完整页</a><a href="B_通用整合基线.html">B 完整页</a></nav>',
                 '<div class="card"><h1>A / B / C 三种加工方式对照</h1>',
                 f'<p class="meta">统一口径正文净字符：A = {a_chars} 字；B = {b_chars} 字；C（修订版） = {c_chars} 字（C/A = {round(c_chars / a_chars, 3)}，C/B = {round(c_chars / b_chars, 3)}）。<strong>不得用字数推算节约时间比例</strong>。</p>',
                 '<p class="meta">C 计数口径：包含直接回答、各主张正文及展示出的数字（数值/单位/统计口径/适用条件）与未答原因、所需证据；排除标题、标签、导航、引文链接与折叠附录。A、B 为各篇正文段落净字符（不含引文标记、标题与出处链接）。</p>',
                 '<div class="notice">偏差如实说明：A 与 B 均冻结首轮原样文本（一次生成）；C 在初版基础上经负责人独立验收后<strong>额外做了一轮定向修订</strong>（增加了人工/AI 核查修订投入），未做盲测，不据此宣称效率或质量全面领先。B 一次生成但在合成材料上已表现出较好的跨篇综合判断。</div></div>',
                 '<div class="abc-grid">']
    cmp_parts.append('<div class="abc-col"><h2>A · 逐条摘要（冻结原版）</h2><p class="meta">每篇各自成文，跨篇合并由读者自己做</p>')
    for it in a_items:
        cmp_parts.append(f'<h3>{esc(it.get("heading"))}</h3>')
        for p in it.get("paragraphs", []):
            cmp_parts.append(f'<p>{esc(p.get("text"))}</p>')
    cmp_parts.append('</div>')
    cmp_parts.append('<div class="abc-col"><h2>B · 普通提示词整合（冻结原版）</h2><p class="meta">三篇原稿一次交同一模型整理，原样保留</p>')
    for para in b_text.splitlines():
        if para.strip():
            cmp_parts.append(f"<p>{esc(para.strip())}</p>")
    cmp_parts.append('</div>')
    cmp_parts.append('<div class="abc-col"><h2>C · 结构化整合（修订版）</h2><p class="meta">流畅正文 + 版本锁定段落引用（下为正文预览）</p>')
    cmp_parts.append(f'<p class="lead">{esc(spec["direct_answer"])}</p>')
    for q in spec["questions"]:
        cmp_parts.append(f'<h3>{esc(q["title"])}</h3>')
        for cl in [c for c in spec["claims"] if c["question_id"] == q["id"]]:
            cmp_parts.append(f'<p>{esc(cl["statement"])}</p>')
            if str(cl.get("detail") or "").strip():
                cmp_parts.append(f'<p>{esc(cl["detail"])}</p>')
            if str(cl.get("condition_label") or "").strip():
                cmp_parts.append(f'<p>{esc(cl["condition_label"])}</p>')
            if cl["category"] == "numeric_scope":
                nm = cl["numeric"]
                cmp_parts.append(f'<p>数值：{esc(nm["value"])} ｜ 单位：{esc(nm["unit"])} ｜ 统计口径：{esc(nm["scope"])} ｜ 适用条件：{esc(nm["condition"])}</p>')
            if cl["category"] == "unanswered":
                cmp_parts.append(f'<p>{esc(cl["why_unanswered"])}（所需证据：{esc(cl["needed_evidence"])}）</p>')
    cmp_parts.append("</div></div>")

    # Original A/B deviations & historical length record note
    notes = ab_bundle.get("control_notes") or []
    cmp_parts.append('<section class="card"><h2>篇幅口径修正与对照组保留说明</h2>')
    cmp_parts.append(f'<p>首轮 C 曾报 1143 字符，但漏计了页面上直接展示的条件、数字四字段与未答原因/所需证据；按本轮统一口径补回后初版实为 <strong>1536</strong> 字符（比 B 多约 29%、比 A 多约 41%）。初版 C 原样存档保留，本轮展示的是另存独立主张数据生成的新修订版。</p>')
    for n in notes:
        cmp_parts.append(f'<p class="meta">• {esc(n)}</p>')
    cmp_parts.append('</section>')

    rubric = ab_bundle.get("rubric") or []
    if rubric:
        cmp_parts.append('<section class="card"><h2>对照核对维度（基于预登记问题，评核方式如实标注）</h2><div class="table-scroll"><table>')
        cmp_parts.append("<tr><th>核对维度</th><th>A 逐条摘要（冻结）</th><th>B 普通提示词整合（冻结）</th><th>C 修订版</th><th>评定依据</th></tr>")
        for rr in rubric:
            cmp_parts.append(f'<tr><td><strong>{esc(rr.get("dimension"))}</strong></td><td>{esc(rr.get("A"))}</td><td>{esc(rr.get("B"))}</td><td>{esc(rr.get("C"))}</td><td>{esc(rr.get("evidence"))}</td></tr>')
        cmp_parts.append("</table></div></section>")

    cmp_parts.append("</div></body></html>")
    (out / "compare.html").write_text("".join(cmp_parts), encoding="utf-8")
    return a_chars, b_chars


def src_rights_note(src_meta: list, sk: str) -> str:
    for m in src_meta:
        if m["source_key"] == sk:
            return m.get("rights_basis", "")
    return ""


def m_path_for(out: Path, src_meta: list, sk: str) -> str:
    return f"sources/{sk}/reader.html"


def hashlib_sha256_file(p: Path) -> str:
    import hashlib
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()
