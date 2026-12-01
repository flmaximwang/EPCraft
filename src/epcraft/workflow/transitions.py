#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""transitions —— 两个派生过渡：`canvas transform-to-profile` 与 `canvas transform-to-figure`。

两者都读活文档里的 `02 - Lanes` / `03 - Transformation`（用户改过的分隔线或拉直后的胶面），
然后用 `figure.plan_sync` 的**增量计划**只落地属于目标画板的操作（别的画板原样不动）：

    transform-to-profile   写 05 - Profiles 的 `profiles` 图层 + `<stem>.mw.json`
    transform-to-figure    写 04 - Figure 的胶段（`gel seg`）、标签与画板尺寸

plan_sync 在一份**画板顺序规范化**的文档副本上计划，落地前按名字把 artboard 操作的下标
映射回活文档（用户拖过画板顺序也对）。
`_stage_filter` 按 (画板名, 图层名) 过滤，确保只改目标画板。
"""
import copy
import os

from ..figure import figure
from ..gel import session as gel_session
from ..gel import profiles
from ..gel.mw import write_v2
from ..vc import file as vc_file
from ..vc import sync as sync_exec
from ..vc import control as vc_control
from . import config as wconfig
from . import document as wdoc


_CANON_BOARDS = ("Crop", "Lanes", "Transformation", "Figure", "Profiles")

# 每个派生阶段能落地的对象归属
_STAGE_BOARDS = {"profile": {"Profiles"}, "figure": {"Figure"}}
_STAGE_LAYERS = {"profile": {"profiles"}, "figure": {"gel", "labels"}}


# ---------------------------------------------------------------- 读回

def _load(port, path):
    """读活文档 → (client, document, blobs, model, png, layout)。**不跑剖面分析**，Figure 阶段用。"""
    client, document, blobs = wdoc.live_document(port, path)
    _gel, png = wdoc.gel_png(document, blobs)
    model, notes = wdoc.model_from(document)
    for n in notes:
        print("[i] %s" % n)
    meta = model["meta"]
    layout = meta.get("profiles_layout") or figure.PROFILE_LAYOUT
    if layout not in ("stack", "strips"):
        layout = figure.PROFILE_LAYOUT
    return client, document, blobs, model, png, layout


def _stub_report(model):
    """只给 Figure 用的最小报告：Figure 的胶段与标签不依赖剖面。

    `report.lanes` 为空 —— sample bands / Profiles 本来就不归 Figure 阶段落地（`_stage_filter`），
    所以这里省掉整条 `profiles.analyze`。"""
    spans = [profiles.lane_span_cm(ln) for ln in model["lanes"]] or [(0.0, model["gel"]["height_cm"])]
    return {"lanes": [], "notes": [],
            "window": {"top_cm": min(sp[0] for sp in spans), "bottom_cm": max(sp[1] for sp in spans)},
            "calibration": {"points": [], "marker_lane": model["marker_lane"]}}


def _common(port, path, args=None):
    """读活文档并在 03 - Transformation 上做剖面分析 → (client, document, model, report, layout, png)。

    检峰边距走 `config.peak_margins`：pipeline 显式传的 --top/--bottom-margin 优先，其次
    ep-meta.peak_margins，最后默认值 —— 让 transform-to-profile 与导出报告口径一致。
    """
    client, document, blobs, model, png, layout = _load(port, path)
    if vc_file.transformed_gel_node(document) is None:
        raise RuntimeError("03 - Transformation 缺 transformed gel —— 先跑 `epcraft canvas lanes-to-transform %s`" % path)
    _tgel, t_png = wdoc.transformed_gel_png(document, blobs)
    meta = model["meta"]
    top_cm, bottom_cm = wconfig.peak_margins(args, meta)
    raw = {}
    report = gel_session.mark_low_confidence(
        model, profiles.analyze(model, png, [None] * len(model["lanes"]),
                                overrides=meta.get("peak_overrides"), raw=raw,
                                transformed_png=t_png,
                                top_margin_cm=top_cm, bottom_margin_cm=bottom_cm))
    meta.update(gel_session.meta_state(model, raw))
    names = meta.get("lane_names") or []
    report = dict(report, lanes=[dict(ln, label=names[ln["lane"] - 1] if ln["lane"] - 1 < len(names) else None)
                                 for ln in report["lanes"]])
    return client, document, model, report, layout, png


# ---------------------------------------------------------------- 计划

def _canonical(document):
    """画板顺序规范化的副本：Crop / Lanes / Transformation / Figure / Profiles 按这个顺序排前面，其余照原顺序。"""
    doc = copy.deepcopy(document)
    by = {}
    for ab in doc["artboards"]:
        by.setdefault(ab.get("name"), []).append(ab)
    head = [by[n].pop(0) for n in _CANON_BOARDS if by.get(n)]
    head_ids = {id(ab) for ab in head}
    rest = [ab for ab in doc["artboards"] if id(ab) not in head_ids]
    doc["artboards"] = head + rest
    return doc


def _stale_gel_segs(document):
    """Figure 里对不上当前胶面图（优先 03 - Transformation）的 `gel seg ` 剪切组 → [(id, 名字)]。"""
    t_gel = vc_file.transformed_gel_node(document)
    gel = t_gel or vc_file.gel_node(document)
    if gel is None:
        return []
    k = gel["kind"]
    out = []
    lay = vc_file.layer_by_name(document, "gel")
    for n in (vc_file.lay_children(lay) if lay else []):
        if not (n.get("name") or "").startswith("gel seg "):
            continue
        if n["kind"].get("type") == "image":
            if t_gel is not None:
                out.append((n["id"], n.get("name")))
            continue
        img = next((c for c in n["kind"].get("children") or [] if c["kind"].get("type") == "image"), None)
        if img is None:
            out.append((n["id"], n.get("name")))
            continue
        ik = img["kind"]
        # Figure 有自己的目标比例，由 plan_sync 与 Figure 规格比较。
        same = (ik.get("key") == k.get("key") and ik.get("width") == k.get("width")
                and ik.get("height") == k.get("height"))
        if not same:
            out.append((n["id"], n.get("name")))
    return out


def _plan(document, model, report, layout, rebuild_stale_gel=False, png=None):
    """→ (ops, meta)：plan_sync 的计划，artboard 下标已换成活文档里的名字下标。"""
    base = _canonical(document)
    deletes = []
    if rebuild_stale_gel:
        stale = _stale_gel_segs(document)
        if stale:
            lay = vc_file.layer_by_name(base, "gel")
            kids = vc_file.lay_children(lay)
            kids[:] = [n for n in kids if n["id"] not in {i for i, _nm in stale}]
            deletes = [{"op": "delete", "id": i} for i, _nm in stale]
            print("[i] Figure 里有 %d 个胶段嵌着旧的胶面图（%s）—— 按当前 03 - Transformation 重建"
                  % (len(stale), "、".join(nm for _i, nm in stale)))
    planned, meta = figure.plan_sync(base, model, report, layout=layout, png=png)
    canon_names = {i: ab.get("name") for i, ab in enumerate(base["artboards"])}
    live = {ab.get("name"): i for i, ab in enumerate(document["artboards"])}
    out = list(deletes)
    for op in planned:
        if op["op"] == "artboard":
            name = canon_names.get(op["index"])
            if name is None or name not in live:
                continue
            out.append(dict(op, index=live[name]))
        else:
            out.append(op)
    return out, meta


def _layer_of(document):
    """对象 id → 所在顶层图层名。"""
    out = {}
    for lay in document.get("layers") or []:
        for _l, n in vc_file.walk({"layers": [lay]}):
            out[n["id"]] = lay.get("name")
    return out


def _stage_filter(ops, document, stage):
    """只留目标画板 / 目标图层的操作（别的画布原样不动）。"""
    where = _layer_of(document)
    boards, layers = _STAGE_BOARDS[stage], _STAGE_LAYERS[stage]
    keep = []
    for op in ops:
        kind = op["op"]
        if kind == "artboard":
            if op.get("index") in {i for i, ab in enumerate(document["artboards"])
                                   if ab.get("name") in boards}:
                keep.append(op)
        elif kind == "create":
            if op.get("layer") in layers:
                keep.append(op)
        elif kind in ("delete", "reshape", "move", "rename", "stroke"):
            if where.get(op.get("id")) in layers:
                keep.append(op)
        elif kind == "set_text" and where.get(op.get("id")) in layers:
            keep.append(op)
        elif kind == "retire":
            keep.append(op)                  # 旧 window 层的退休与画板无关：两个阶段都落地
        # layer / relink / backfill 不属于单个画板：丢掉
    return keep


# ---------------------------------------------------------------- 命令

def _apply(client, document, ops, path, label, title):
    """落地 + 存盘（一个撤销步）。返回是否真有改动。"""
    if not ops:
        print("[i] %s 已经是最新的（0 个改动）" % title)
        return False
    done = sync_exec.apply_ops_live(client, ops, document, label=label)
    print("[i] %s：%s（一个撤销步「%s」，⌘Z 可撤回）" % (title, sync_exec.describe(done), label))
    client.save(path)
    return True


def _run_figure(path, port, args):
    """Figure 阶段：从 03 - Transformation 重画 Figure 的胶段 / 标签，不跑剖面分析、不写报告。"""
    client, document, _blobs, model, png, layout = _load(port, path)
    if vc_file.transformed_gel_node(document) is None:
        raise RuntimeError("03 - Transformation 缺 transformed gel —— 先跑 `epcraft canvas lanes-to-transform %s`" % path)
    report = _stub_report(model)
    ops, _meta = _plan(document, model, report, layout, rebuild_stale_gel=True, png=png)
    ops = _stage_filter(ops, document, "figure")
    if wconfig.peak_margins_explicit(args):
        top_cm, bottom_cm = wconfig.peak_margins(args, model["meta"])
        patch = {"peak_margins": wconfig.peak_margins_record(top_cm, bottom_cm)}
        meta_op = wdoc.meta_op(document, patch)
        if meta_op is not None:
            ops.append(meta_op)
    _apply(client, document, ops, path, "epcraft figure", "Figure")
    kept = [i for i, ln in enumerate(model["lanes"], 1) if not ln["trimmed"]]
    if any(right - left > 1 for left, right in zip(kept, kept[1:])):
        print("[i] Figure 拼接了不相邻的泳道，请在图注中披露 %.2f cm 拼缝。" % figure.SPLICE_GAP_CM)
    print("[i] 确认 Figure 后跑 `epcraft canvas transform-to-profile %s` 出剖面与 MW 报告" % path)
    return 0


def _run(path, port, stage, title, args=None):
    client, document, model, report, layout, png = _common(port, path, args)
    report_path = os.path.splitext(path)[0] + ".mw.json"
    wdoc.check_outputs([report_path], [path, model["meta"].get("photo")])
    ops, _meta = _plan(document, model, report, layout, rebuild_stale_gel=False, png=png)
    ops = _stage_filter(ops, document, stage)
    _apply(client, document, ops, path, "epcraft %s" % stage, title)
    write_v2(report, report_path)
    print("[i] MW 报告：%s。导出 PNG：`epcraft export %s --canvas figure`"
          % (report_path, os.path.basename(path)))
    return 0


def cmd_transform_to_profile(args):
    """`epcraft canvas transform-to-profile DOC`：从 03 - Transformation 重建 05 - Profiles（+ 报告）。

    显式边距用于本次分析；pipeline 同时把它们传给随后的 export。
    要保存边距，可在检带阶段或 transform-to-figure 设置。
    """
    path = wdoc.require_path(args.doc, "transform-to-profile")
    return _run(path, int(getattr(args, "port", vc_control.DEFAULT_PORT)), "profile", "Profiles",
                args)


def cmd_transform_to_figure(args):
    """`epcraft canvas transform-to-figure DOC`：从 03 - Transformation 重建 04 - Figure（简单矩形剪切）。"""
    path = wdoc.require_path(args.doc, "transform-to-figure")
    return _run_figure(path, int(getattr(args, "port", vc_control.DEFAULT_PORT)), args)
