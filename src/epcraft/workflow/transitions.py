#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""transitions —— 两个派生过渡：`canvas workbench-to-profile` 与 `canvas workbench-to-figure`。

两者都读活文档里的 Workbench（用户改过的线），重算剖面 / 报告，然后用 `figure.plan_sync` 的**增量计划**
只落地属于目标画板的操作（别的画板原样不动，spec §6 的 Never touches 列）：

    workbench-to-profile   写 Profiles 的 `profiles` 图层
    workbench-to-figure    写 Figure 的胶段（`gel seg`）、标签与画板尺寸

plan_sync 把画板下标写死成 0 = Figure / 2 = Profiles，所以计划在一份**画板顺序规范化**的文档副本上做，
落地前再把 artboard 操作的下标换成活文档里按名字找到的下标（用户拖过画板顺序也对）。
`_stage_filter` 按 (画板名, 图层名) 过滤 —— plan_sync 顺手会重建 analysis / sample bands、给 Workbench
的线重新上色、改 profiles 图层，那些属于 Workbench 的阶段，这里一律不落。

两个过渡都写 `<stem>.mw.json`（spec §6：它们都要重算分析，报告必须跟着走），但**不导 PNG**
（导出是顶层 `epcraft export` 的事）。改完统一 `client.save`：一个撤销步，⌘Z 可整体撤回。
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
from . import document as wdoc


# plan_sync 写死的画板下标 → 画板名（它只发这两个画板的 artboard 操作）
_PLAN_INDEX_NAMES = {0: "Figure", 2: "Profiles"}
_CANON_BOARDS = ("Figure", "Workbench", "Profiles", "Crop")

# 每个派生阶段能落地的对象归属
_STAGE_BOARDS = {"profile": {"Profiles"}, "figure": {"Figure"}}
_STAGE_LAYERS = {"profile": {"profiles"}, "figure": {"gel", "labels"}}


# ---------------------------------------------------------------- 读回

def _load(port, path):
    """读活文档 → (client, document, model, png, layout)。**不跑剖面分析**，Figure 阶段用。"""
    client, document, blobs = wdoc.live_document(port, path)
    _gel, png = wdoc.gel_png(document, blobs)
    model, notes = wdoc.model_from(document)
    for n in notes:
        print("[i] %s" % n)
    meta = model["meta"]
    layout = meta.get("profiles_layout") or figure.PROFILE_LAYOUT
    if layout not in ("stack", "strips"):
        layout = figure.PROFILE_LAYOUT
    return client, document, model, png, layout


def _stub_report(model):
    """只给 Figure 用的最小报告：Figure 的胶段与标签不依赖剖面。

    `report.lanes` 为空 —— Workbench 的刻度层 / Profiles 本来就不归 Figure 阶段落地（`_stage_filter`），
    所以这里省掉整条 `profiles.analyze`，用户改完分隔线能立刻看到拉直后的 Figure（spec §5.2）。"""
    spans = [profiles.lane_span_cm(ln) for ln in model["lanes"]] or [(0.0, model["gel"]["height_cm"])]
    return {"lanes": [], "notes": [],
            "window": {"top_cm": min(sp[0] for sp in spans), "bottom_cm": max(sp[1] for sp in spans)},
            "calibration": {"points": [], "marker_lane": model["marker_lane"]}}


def _common(port, path):
    """读活文档 → (client, document, model, report, layout)。"""
    client, document, model, png, layout = _load(port, path)
    meta = model["meta"]
    raw = {}
    report = gel_session.mark_low_confidence(
        model, profiles.analyze(model, png, [None] * len(model["lanes"]),
                                overrides=meta.get("peak_overrides"), raw=raw))
    meta.update(gel_session.meta_state(model, raw))
    names = meta.get("lane_names") or []
    report = dict(report, lanes=[dict(ln, label=names[ln["lane"] - 1] if ln["lane"] - 1 < len(names) else None)
                                 for ln in report["lanes"]])
    return client, document, model, report, layout, png


# ---------------------------------------------------------------- 计划

def _canonical(document):
    """画板顺序规范化的副本：Figure / Workbench / Profiles / Crop 按这个顺序排前面，其余照原顺序。"""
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
    """Figure 里对不上当前 Workbench 胶面图的 `gel seg ` 剪切组 → [(id, 名字)]。

    plan_sync 只会移动已有胶段的图对象，从不换 key / 尺寸 / 比例；Crop 框改过并重播种后，Figure
    里的胶段可能还嵌着旧胶面图。判据：内嵌图与 Workbench 那张 gel 图的 key、像素尺寸、每像素 pt
    全对上才算新鲜；对不上就整段删掉，让 plan_sync 按当前图重建。
    """
    gel = vc_file.gel_node(document)
    if gel is None:
        return []
    k = gel["kind"]
    out = []
    lay = vc_file.layer_by_name(document, "gel")
    for n in (vc_file.lay_children(lay) if lay else []):
        if not (n.get("name") or "").startswith("gel seg "):
            continue
        if n["kind"].get("type") == "image":        # 拉直段的图（clip_image）：新鲜度由 plan_sync 按 key 比
            continue
        img = next((c for c in n["kind"].get("children") or [] if c["kind"].get("type") == "image"), None)
        if img is None:
            out.append((n["id"], n.get("name")))
            continue
        ik = img["kind"]
        same = (ik.get("key") == k.get("key") and ik.get("width") == k.get("width")
                and ik.get("height") == k.get("height")
                and abs(float(ik["xf"][0]) - float(k["xf"][0])) <= 1e-6 * max(1.0, abs(float(k["xf"][0])))
                and all(abs(a - b) <= 1e-6 * max(1.0, abs(b))
                         for a, b in zip(ik["xf"][1:4], k["xf"][1:4])))
        if not same:
            out.append((n["id"], n.get("name")))
    return out


def _plan(document, model, report, layout, rebuild_stale_gel=False, png=None):
    """→ (ops, meta)：plan_sync 的计划，artboard 下标已换成活文档里的名字下标。

    png = 胶面图字节：含曲边泳道的段要在 Figure 里重采样成拉直图（spec §5.2）。"""
    base = _canonical(document)
    deletes = []
    if rebuild_stale_gel:
        stale = _stale_gel_segs(document)
        if stale:
            lay = vc_file.layer_by_name(base, "gel")
            kids = vc_file.lay_children(lay)
            kids[:] = [n for n in kids if n["id"] not in {i for i, _nm in stale}]
            deletes = [{"op": "delete", "id": i} for i, _nm in stale]
            print("[i] Figure 里有 %d 个胶段嵌着旧的胶面图（%s）—— 按当前 Workbench 重建"
                  % (len(stale), "、".join(nm for _i, nm in stale)))
    planned, meta = figure.plan_sync(base, model, report, layout=layout)
    live = {ab.get("name"): i for i, ab in enumerate(document["artboards"])}
    out = list(deletes)
    for op in planned:
        if op["op"] == "artboard":
            name = _PLAN_INDEX_NAMES.get(op["index"])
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


def _run_figure(path, port):
    """Figure 阶段：只重画 Figure 的胶段 / 标签，**不跑剖面分析、不写报告**（spec §5.2）。"""
    client, document, model, png, layout = _load(port, path)
    report = _stub_report(model)
    ops, _meta = _plan(document, model, report, layout, rebuild_stale_gel=True, png=png)
    ops = _stage_filter(ops, document, "figure")
    _apply(client, document, ops, path, "epcraft figure", "Figure")
    kept = [i for i, ln in enumerate(model["lanes"], 1) if not ln["trimmed"]]
    if any(right - left > 1 for left, right in zip(kept, kept[1:])):
        print("[i] Figure 拼接了不相邻的泳道，请在图注中披露 %.2f cm 拼缝。" % figure.SPLICE_GAP_CM)
    print("[i] 确认拉直效果后跑 `epcraft canvas workbench-to-profile %s` 出剖面与 MW 报告" % path)
    return 0


def _run(path, port, stage, title):
    client, document, model, report, layout, png = _common(port, path)
    report_path = os.path.splitext(path)[0] + ".mw.json"
    wdoc.check_outputs([report_path], [path, model["meta"].get("photo")])
    ops, _meta = _plan(document, model, report, layout, rebuild_stale_gel=False, png=png)
    ops = _stage_filter(ops, document, stage)
    _apply(client, document, ops, path, "epcraft %s" % stage, title)
    write_v2(report, report_path)
    print("[i] MW 报告：%s。导出 PNG：`epcraft export %s --canvas figure`"
          % (report_path, os.path.basename(path)))
    return 0


def cmd_workbench_to_profile(args):
    """`epcraft canvas workbench-to-profile DOC`：只重建 Profiles 画板（+ 报告）。"""
    path = wdoc.require_path(args.doc, "workbench-to-profile")
    return _run(path, int(getattr(args, "port", vc_control.DEFAULT_PORT)), "profile", "Profiles")


def cmd_workbench_to_figure(args):
    """`epcraft canvas workbench-to-figure DOC`：只重建 Figure 画板（不跑剖面、不写 MW 报告）。"""
    path = wdoc.require_path(args.doc, "workbench-to-figure")
    return _run_figure(path, int(getattr(args, "port", vc_control.DEFAULT_PORT)))
