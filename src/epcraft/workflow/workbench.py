#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""workbench —— Workbench 画板的四个原子阶段 + `canvas crop-to-workbench`。

每个命令**只写自己那一层**（spec `canvas-pipeline.md` §6 的 Write 列），所以从任何 `--entry` 续跑都安全：

    canvas crop-to-workbench   Crop 框 → 胶面图、泳道分隔线种子（纯锚点折线）、ep-meta
                               （不画泳道号 / trim / band 线 / 刻度 —— 它们归下面四条）
    workbench lane-position    只重建 lanes 图层（auto = 重新种子；manual = --positions/--move/--line）
    workbench lane-label       只重建 analysis（泳道号）与 trimmed（灰短线），+ ep-meta 的泳道名/角度
    workbench marker-band-detect  只重建 marker bands 图层（重叫梯子）+ ep-meta.marker_lane/confidence
    workbench sample-band-detect  只重建 sample bands（刻度）+ ep-meta 的 peak_auto / peak_overrides / bands

前一条走磁盘重播种（结构全换，最稳）；后四条走活文档的撤销组（`vc.sync.apply_ops_live`），
所以 `⌘Z` 能整体撤回，而且**没动的图层一个对象都不会变**（§10.3 的隔离断言就靠这个）。
"""
import argparse
import json
import math
import os

from ..gel import crop as crop_geom
from ..gel import lane_mapping
from ..gel import profiles
from ..gel import session as gel_session
from ..gel import warp
from ..gel import wells as well_grid
from ..gel import marker_redetect
from ..figure import figure
from ..figure import workbench as wb
from ..gfx.geometry import load_dims_after
from ..vc import control as vc_control
from ..vc import file as vc_file
from ..vc import sync as sync_exec
from . import config as wconfig
from . import document as wdoc
from . import lane_targets
from . import layout as wlayout
from . import versions


PT = vc_file.PT_PER_CM
_WB_LAYERS = ("gel", "lanes", "trimmed", "analysis", "transformed", "sample bands", "marker bands",
              lane_targets.TARGET_LAYER, lane_targets.LABEL_LAYER)


# ---------------------------------------------------------------- 线工具的共用小件

def _layer_nodes(document, layer_name):
    lay = vc_file.layer_by_name(document, layer_name)
    if lay is None:
        return []
    return [n for _l, n in vc_file.walk({"layers": [lay]})]


def _line_nodes(document, layer_name):
    """图层里能当直线读的对象（与 workbench.from_document 的 lines() 同口径，含组内对象）。"""
    out = []
    for n in _layer_nodes(document, layer_name):
        k = n.get("kind") or {}
        subs = (k.get("path") or {}).get("subpaths") or []
        if k.get("type") == "path" and len(subs) == 1 and not subs[0].get("closed"):
            out.append(n)
    return out


def _mid(n):
    (x0, y0), (x1, y1) = vc_file.line_ends(n)
    return (x0 + x1) / 2.0, (y0 + y1) / 2.0, abs(x1 - x0) <= abs(y1 - y0), n


def _same_pt(a, b, tol=0.01):
    return abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol


def _reshape(node, a, b, ops):
    got = list(vc_file.line_ends(node))
    if _same_pt(tuple(got[0]), a) and _same_pt(tuple(got[1]), b):
        return False
    ops.append({"op": "reshape", "id": node["id"], "points": [list(a), list(b)], "closed": False})
    return True


def _line_spec(layer, name, a, b, rgb, width):
    return {"kind": "line", "layer": layer, "name": name,
            "a": [float(a[0]), float(a[1])], "b": [float(b[0]), float(b[1])],
            "rgb": list(rgb), "width": float(width)}


def _spec_pt(sp, gx, gy):
    """厘米线的规格 → 文档 pt 的规格（create 走 sync_exec）。"""
    return dict(sp, a=[gx + sp["a"][0] * PT, gy + sp["a"][1] * PT],
                b=[gx + sp["b"][0] * PT, gy + sp["b"][1] * PT])


def _path_spec(layer, name, pts, rgb, width):
    """文档 pt 的开放折线规格（不带 live，纯锚点路径；用户可在 VectorCraft 里继续加锚点）。"""
    return {"kind": "polyline", "layer": layer, "name": name,
            "points": [[float(x), float(y)] for x, y in pts],
            "rgb": list(rgb), "width": float(width)}


def _node_points(node):
    """文档里一条开放路径的全部锚点（pt）→ [(x, y), …]。"""
    return vc_file.path_points(node)


def _same_points(got, want, tol=0.01):
    return (len(got) == len(want)
            and all(_same_pt(tuple(g), tuple(w)) for g, w in zip(got, want)))


def _separator_ops(document, seps, gx, gy):
    """把 lanes 图层的 n+1 条分隔线摆成 seps（cm 折线，按从左到右排好；多删少补）。

    折线保留全部锚点：只有条数变化或锚点真的挪了才动对象（跑两次 = 0 个改动）。"""
    nodes = sorted(_line_nodes(document, "lanes"),
                   key=lambda n: (_node_points(n) or [(0.0, 0.0)])[0][0])
    targets = [[(gx + x * PT, gy + y * PT) for x, y in sep] for sep in seps]
    ops = []
    for n, want in zip(nodes, targets):
        if not _same_points(_node_points(n), want):
            ops.append({"op": "reshape", "id": n["id"], "points": [list(p) for p in want], "closed": False})
    for n in nodes[len(targets):]:
        ops.append({"op": "delete", "id": n["id"]})
    for want in targets[len(nodes):]:
        ops.append({"op": "create", "layer": "lanes",
                    "spec": _path_spec("lanes", "lane", want, wb.RGB["lane"], wb.LINE_W)})
    return ops


# ---------------------------------------------------------------- 活文档：读 → 计划 → 落 → 存

def live(path, port, what="这一步", check_mapping=True):
    """打开/激活该文档并读回（文档, 模型, 胶面图, client）。

    `check_mapping=False` 只跳过 ep-meta.lane_mapping 的校验（迁移修复坏 mapping 时用）。"""
    client, document, blobs = wdoc.live_document(port, path)
    gel, png = wdoc.gel_png(document, blobs)
    model, notes = wdoc.model_from(document, check_mapping=check_mapping)
    return {"client": client, "document": document, "model": model, "notes": notes,
            "gel": gel, "png": png, "blobs": blobs}


def commit(ctx, ops, path, label, quiet_empty=True):
    """把 ops 落进活文档、存盘。返回摘要 dict（空 → {}）。

    0 个改动时不发撤销组、不存盘：各阶段的「跑两次不变」是**字节级** no-op（spec §10.1 / §10.3），
    存一次盘也会改写文件（时间戳、对象 id 分配都算改动）。
    """
    if not ops:
        if quiet_empty:
            print("[i] 已经是最新的（0 个改动）")
        return {}
    with wdoc.active_tab(ctx["client"], path):
        done = sync_exec.apply_ops_live(ctx["client"], ops, ctx["document"], label=label)
        print("[i] 已更新：%s（一个撤销步「%s」，⌘Z 可整体撤回）" % (sync_exec.describe(done), label))
        ctx["client"].save(path)
    return done


def _meta_ops(ctx, patch=None, delete=()):
    """ep-meta 的一次性 set_text op：合并 patch、删掉 delete 里的键；值没变 → []。

    直接复用 `wdoc.meta_op` 只能合并、不能删键；`--reset-peaks` 清空 override 时需要真的把旧
    `peak_overrides` 从文本里拿掉（合并一个 pop 过的 dict 不会删掉旧键）。
    """
    document = ctx["document"]
    node = vc_file.meta_node(document)
    if node is None:
        raise RuntimeError("文档没有 ep-meta 文字对象 —— 先跑 `epcraft canvas init-canvas <doc>`")
    old = wdoc.load_meta(document)
    merged = dict(old, **(patch or {}))
    for key in delete:
        merged.pop(key, None)
    if merged == old:
        return []
    return [{"op": "set_text", "id": node["id"],
             "text": json.dumps(merged, ensure_ascii=False, separators=(",", ":"))}]


def meta_patch(ctx, patch):
    """→ [set_text op] 或 []（ep-meta 合并 patch，值没变就不发）。"""
    return _meta_ops(ctx, patch)


def _dpi(args, meta):
    return wconfig.dpi(args, meta)


def _warning_lines(notes):
    for n in notes or []:
        print("[i] %s" % n)


# ---------------------------------------------------------------- canvas crop-to-workbench

def _seed_geometry(png, preset, lane_count, pitch_cm, height_cm=None, anchor_count=None):
    """胶面图 → (泳道几何, 种子信息)：加样孔定相位 / 等距梳子（wells.seed）。

    `anchor_count` 给了：目标行映射模式，把每条分隔线沿源 y 等距重采样成 K 个源锚点
    （首末锚点原样保留）。None = 旧模式，仍是 2 锚点直线。
    """
    w, h, gray = profiles.gel_gray(png)
    ppc = w / float(preset["width_cm"])
    sd = well_grid.seed(gray, w, h, ppc, lane_count, float(pitch_cm))
    centres = [sd["first_cm"] + k * sd["pitch_cm"] for k in range(lane_count)]
    top = wb.TOP_GUARD_CM
    bottom = height_cm * (1.0 - wb.BOTTOM_GUARD)
    lanes = wb._cells(centres, float(preset["width_cm"]), (), sd["pitch_cm"] / 2.0, sd["pitch_cm"] / 2.0,
                      top, bottom)
    if anchor_count is not None:
        seps = lane_mapping.resample_separators(wb.lane_separators({"lanes": lanes}), anchor_count)
        lanes = _lanes_from_seps(seps)
    return lanes, sd


_NO_MARKER_DROP = ("marker_config", "marker_lanes", "marker_confidence", "marker_mapping_version")


def _workbench_model(preset, lanes, marker_lane, marker_labels, meta, trim, lane_names, height_cm):
    """建一个「只有几何」的 Workbench 模型（0 条 band 线、0 个刻度）。"""
    width_cm = float(preset["width_cm"])
    for ln in lanes:
        ln["trimmed"] = ln["trimmed"] if "trimmed" in ln else False
    m = dict(meta)
    m["lane_names"] = list(lane_names)
    ml = None if marker_lane is None else int(marker_lane)
    m["marker_lane"] = ml
    m["marker_labels"] = ([{"text": _entry_text(e), "mws": list(mw)} for e, mw in _label_mws(marker_labels)]
                          if marker_labels else [])
    m["prev_centres_cm"] = [round((ln["left_cm"] + ln["right_cm"]) / 2.0, 4) for ln in lanes]
    m.pop("marker_confidence", None)                      # 这一阶段还没检 band 线，置信交给 marker-band-detect
    return {"gel": {"width_cm": width_cm, "height_cm": height_cm},
            "lanes": lanes, "bands": [], "marker_lane": ml, "meta": m}


def _entry_text(e):
    return e if isinstance(e, str) else (e or {}).get("text", "")


def _label_mws(marker_labels):
    """marker 标签 → [(entry, mws)]；MW 槽序列由 workbench.marker_mws 展开（并带 = 两个槽）。"""
    mws, _notes = wb.marker_mws(marker_labels)
    entries = [e if isinstance(e, dict) else {"text": e} for e in marker_labels]
    out, i = [], 0
    for e in entries:
        rows = max(1, int(e.get("rows", 1)))
        out.append((e, mws[i:i + rows]))
        i += rows
    return out


def _clear_workbench(builder, document):
    """清空 Workbench 管的内容层（gel 保留 Figure 的 `gel seg `；ep-meta 由 set_meta 重写）。"""
    for name in _WB_LAYERS:
        lay = vc_file.layer_by_name(document, name)
        if lay is None:
            continue
        kids = vc_file.lay_children(lay)
        if name == "gel":
            kids[:] = [n for n in kids if (n.get("name") or "").startswith("gel seg ")]
        else:
            kids.clear()
    # 旧版文档的 window 层（两条橙色横线）：新模型没有全局积分窗了，重建 Workbench 时一起退休，
    # 否则重裁之后那两条旧横线还留在画布上（用户看到「原来的上下水平线还在」就是这个）。
    legacy = vc_file.layer_by_name(document, wb.LEGACY_WINDOW)
    if legacy is not None:
        vc_file.lay_children(legacy).clear()
        legacy["name"] = wb.RETIRED_WINDOW
        legacy["visible"] = False


def _write_shell(builder, model, gel_key, w_px, h_px):
    """把「几何 + 胶面图」写进 builder：02 - Lanes 画板（并 reflow 五画板）、gel 图、分隔线、ep-meta。"""
    document = builder["top"]["document"]
    fr0 = wb.frame(model, 0.0, 0.0)
    rows = lane_targets.target_rows(model)
    # 目标行超过胶面底边时，Lanes 板向下延伸；gel 原点仍在板内 0.6 cm 处。
    h_cm = lane_targets.target_board_height_cm(model, rows)
    ab = fr0["artboard"]
    fr0["artboard"] = (ab[0], ab[1], ab[2], h_cm * PT + 2 * wb.MARGIN_CM * PT)
    wdoc.set_board_rect(builder, "Lanes", fr0["artboard"])
    rects = wlayout.reflow(builder)
    fr = wb.frame(model, *rects["Lanes"][:2])
    gx, gy = fr["gel_x"], fr["gel_y"]
    W, H = model["gel"]["width_cm"], model["gel"]["height_cm"]
    s = W * PT / float(w_px)
    if abs(h_px * s - H * PT) > max(1.0, 0.01 * H * PT):
        raise wb.WorkbenchError("胶面图 %dx%d px 与胶面 %.3f×%.3f cm 的宽高比不符"
                               % (w_px, h_px, W, H))
    X = lambda cm: gx + cm * PT          # noqa: E731
    Y = lambda cm: gy + cm * PT          # noqa: E731
    kids = vc_file.lay_children
    kids(vc_file.layer_by_name(document, "gel")).append(
        vc_file.image(builder, "gel", gel_key, w_px, h_px, gx, gy, s))
    for sep in wb.lane_separators(model):
        kids(vc_file.layer_by_name(document, "lanes")).append(
            vc_file.polyline(builder, "lane", [(X(x), Y(y)) for x, y in sep], wb.RGB["lane"], wb.LINE_W))
    if rows:
        lane_targets.write_targets(builder, model, gx, gy, rows)
    wdoc.set_meta(builder, model["meta"])
    return fr


def _seed_state(photo, frame, dpi, gel, preset):
    """把「这张 Workbench 胶面图是拿什么输入烘出来的」记成一份可比较的快照。

    只比 Crop 框 / 照片 / dpi / 胶体几何 / 预设不够：`crop detect` 会先把检测结果写进
    ep-meta.crop.frame_px，之后 crop-to-workbench 再拿它跟自己比永远是「同一条框」。所以真正
    代表「已经烘过」的是这份快照，而不是 ep-meta 里当前那份（可能刚被前一个阶段改过）。
    """
    return {"photo_sha1": crop_geom.photo_sha1(photo),
            "frame_px": [[round(float(x), 6), round(float(y), 6)] for x, y in frame],
            "dpi": int(dpi),
            "gel": {k: gel.get(k) for k in ("width_cm", "height_cm", "lane_count", "lane_pitch_cm")},
            "preset": {k: preset.get(k) for k in
                       ("width_cm", "height_cm", "trim_top_cm", "trim_bottom_cm", "anchor")}}


def _seed_matches(seed, baked):
    """两份烘焙快照是否等价（app 存读一轮会把 tuple 变 list、int 变 float）。"""
    if not isinstance(baked, dict):
        return False
    try:
        return (json.loads(json.dumps(seed, sort_keys=True))
                == json.loads(json.dumps(baked, sort_keys=True)))
    except (TypeError, ValueError):
        return False


def _mapping_from_seps(seps, anchor_count, width_cm, height_cm, px_per_cm):
    """K 锚点分隔线 → 校验通过的新 lane_mapping（目标高度按源首 / 末 y 等距起种子）。"""
    k = lane_mapping.check_anchor_count(anchor_count, "目标行锚点数")
    try:
        lane_mapping.check_anchor_capacity(seps, k, px_per_cm)
        lane_mapping.check_source(seps, k, width_cm, height_cm)
        rows = lane_mapping.seed_target_heights(seps, k)
        mapping = lane_mapping.new_mapping(k, rows)
        lane_mapping.check_output_grid(rows, px_per_cm)
    except lane_mapping.LaneMappingError as e:
        raise RuntimeError("目标行映射校验不过（什么都没动）：\n- %s" % e) from None
    return mapping


def _kept_mapping(mapping, seps, width_cm, height_cm, px_per_cm):
    """非重建重裁：保留已保存的目标高度数组，只按新网格 / 新源点重新校验（不重新种子化）。

    网格装不下就整组拒绝（spec §3.1：不许钳位 / 排序）—— 用户该调分辨率或显式重建。
    """
    k = mapping["anchor_count"]
    try:
        lane_mapping.check_anchor_capacity(seps, k, px_per_cm)
        lane_mapping.check_source(seps, k, width_cm, height_cm)
        lane_mapping.check_output_grid(mapping["target_y_cm"], px_per_cm)
    except lane_mapping.LaneMappingError as e:
        raise RuntimeError("已保存的目标高度换到新网格上不成立（什么都没动）：\n- %s\n"
                           "提高 dpi / 改分辨率，或显式 --rebuild-lane-anchors 重新起种子" % e) from None
    return dict(mapping)


def _target_mapping(seps, anchor_count, width_cm, height_cm, px_per_cm):
    """现行分隔线 → (K 锚点重采样后的分隔线, 校验通过的新 lane_mapping)。

    目标高度按全体分隔线首 / 末锚点 y 的中位数等距起种子（spec §2「首次生成或显式重建」）。
    任何一步不合格都整组拒绝（RuntimeError，什么都没写）。
    """
    k = lane_mapping.check_anchor_count(anchor_count, "目标行锚点数")
    try:
        lane_mapping.check_anchor_capacity(seps, k, px_per_cm)
        new_seps = lane_mapping.resample_separators(seps, k, width_cm=width_cm,
                                                    height_cm=height_cm)
    except lane_mapping.LaneMappingError as e:
        raise RuntimeError("旧分隔线的源锚点读不通（什么都没动）：\n- %s" % e) from None
    return new_seps, _mapping_from_seps(new_seps, k, width_cm, height_cm, px_per_cm)


def _lanes_reflow_ops(document, model, rows):
    """目标行超过胶面底边时把 02 - Lanes 画板拉高并重排五块画板（0-op 幂等）。"""
    want_h = lane_targets.target_board_height_cm(model, rows) * PT + 2 * wb.MARGIN_CM * PT
    _x, _y, cur_w, cur_h = wlayout.board_rect(document, "Lanes")
    if abs(want_h - cur_h) <= 1e-3:
        return []
    return wlayout.reflow_ops(document, sizes={"Lanes": (cur_w, want_h)})


def _sync_target_labels_and_guides(ctx, path, model, rows, prev_rows, did_commit):
    """同步 lane target labels 并转 guide；返回 labels / targets / labels-guide 是否有改动。

    `did_commit` 为真时刚存过盘，要从磁盘重读（活文档里的 Python dict 不一定带着新 op）；
    标签提交是独立撤销组，失败不会回滚已经写好的几何。
    """
    fresh = vc_file.read(path)[0]["document"] if did_commit else ctx["document"]
    changed = False
    labels = lane_targets.label_ops(fresh, model, rows=rows, prev_rows=prev_rows)
    if labels:
        commit(ctx, labels, path, "epcraft lane labels")
        changed = True
    if lane_targets.install_targets(ctx["client"], path):
        changed = True
    if lane_targets.install_labels(ctx["client"], path):
        changed = True
    return changed


def _migrate_lane_mapping(path, port, meta, patch, anchor_count, delete=()):
    """显式迁移 / 改 K：**就地**把已有分隔线重采样成 K 个源锚点，重建目标行数组。

    只动 `lanes` 图层的分隔线与 ep-meta（配置 patch + lane_mapping）；胶面图、拉直图、检带结果、
    版本字段一个都不碰，所以旧产物仍在（下游版本校验会提示过期，由 lanes-to-transform 重做）。
    同时在 02 - Lanes 上同步所有锚点的 `edge ` 参考线、`lane targets` / 画板重排 /
    `lane target labels` 并转 guide。
    失败时什么都不写（校验先于落盘）。
    """
    patch = {key: value for key, value in patch.items()
             if key not in ("crop", "dpi", "workbench_seed") or meta.get(key) == value}
    client, document, _blobs = wdoc.live_document(port, path)
    ctx = {"client": client, "document": document}
    try:
        geo = wb.exact_geometry(document)               # 未四舍五入的旧端点（legacy 也读真的）
    except wb.WorkbenchError as e:
        raise RuntimeError("旧分隔线读不出来（什么都没动）：\n- %s" % e) from None
    seps = geo["separators"]
    if len(seps) < 2:
        raise RuntimeError("02 - Lanes 只有 %d 条分隔线 —— 至少要两条才能分片" % len(seps))
    if geo["px_per_cm"] <= 0 or not geo["width_cm"]:
        raise RuntimeError("胶面图的像素宽 / 物理宽读不出来 —— 让 VectorCraft 存盘后再跑")
    k = lane_mapping.check_anchor_count(anchor_count, "目标行锚点数")
    new_seps, mapping = _target_mapping(seps, k, geo["width_cm"], geo["height_cm"],
                                        geo["px_per_cm"])
    rows = list(mapping["target_y_cm"])
    merged = dict(meta, **patch)
    for key in delete:
        merged.pop(key, None)
    merged["lane_mapping"] = mapping
    model = {"gel": {"width_cm": geo["width_cm"], "height_cm": geo["height_cm"]}, "meta": merged}
    lanes = _lanes_from_seps(new_seps)
    gx, gy = geo["origin"]
    ops = _separator_ops(document, new_seps, gx, gy)
    ops += _replace_prefix_ops(ctx, "analysis",
                               wb.edge_specs(dict(model, lanes=lanes), gx, gy), ("edge ",))
    ops += _meta_ops(ctx, merged, delete=delete)
    ops += _lanes_reflow_ops(document, model, rows)
    ops += lane_targets.sync_target_ops(document, model, rows, gx=gx, gy=gy)
    did_commit = bool(ops)
    if did_commit:
        commit(ctx, ops, path, "epcraft lane-mapping")
    try:
        prev_rows = lane_targets.target_rows({"meta": meta})     # 提交前的旧行（坏 mapping → 空）
    except lane_mapping.LaneMappingError:
        prev_rows = ()
    aux_changed = _sync_target_labels_and_guides(ctx, path, model, rows, prev_rows, did_commit)
    if not did_commit and not aux_changed:
        print("[i] 目标行映射已是最新（0 个改动）")
        return 0
    print("[i] 目标行映射：K = %d，目标高度 %s cm（源锚点沿原线按 y 等距重采样）"
          % (k, "、".join("%.4f" % v for v in rows)))
    return 0


@wdoc.write_locked
def cmd_crop_to_lanes(args):
    """`epcraft canvas crop-to-lanes DOC`：按 Crop 框裁胶 → 重播种 02 - Lanes 的几何层。

    Crop 框与上次落盘的框一致时**整个阶段是 no-op**：用户随后在 02 - Lanes 上手工挪的泳道、
    trim 等原样保留。只有显式旗标带来的配置变化会写回 ep-meta，不碰任何内容层。
    """
    path = wdoc.require_path(args.doc, "crop-to-lanes")
    port = int(getattr(args, "port", None) or vc_control.default_port())
    client = wdoc.prepare_write(port, path)
    builder = wdoc.load_builder(path)
    document = builder["top"]["document"]
    wdoc.require_init(builder)
    meta = wdoc.load_meta(document)
    # 0) 目标行映射：旧工程（没有字段）= 旧路径；字段坏 → 只有显式重建才修（读源点先于信旧 K）
    mapping0, mapping_err = None, None
    if lane_mapping.has_mapping(meta):
        try:
            mapping0 = lane_mapping.mapping_of(meta)
        except lane_mapping.LaneMappingError as e:
            mapping_err = e
    anchor_arg = getattr(args, "anchor_count", None)
    if anchor_arg is not None:
        anchor_arg = lane_mapping.check_anchor_count(anchor_arg, "--anchor-count")
    rebuild = bool(getattr(args, "rebuild_lane_anchors", False))
    had_lanes = bool(_line_nodes(document, "lanes")) or bool(meta.get("workbench_seed"))
    if mapping_err is not None and not rebuild:
        raise RuntimeError(
            "ep-meta.lane_mapping 坏了，不能拿它继续（什么都没动）：\n- %s\n"
            "要按现有分隔线重建映射，加 --rebuild-lane-anchors（可用 --anchor-count K 指定锚点数）"
            % mapping_err)
    if (mapping0 is not None and anchor_arg is not None
            and anchor_arg != mapping0["anchor_count"] and not rebuild):
        raise RuntimeError("要把锚点数从 %d 改成 %d，得同时给 --rebuild-lane-anchors"
                           "（会沿原线按源 y 等距重采样）"
                           % (mapping0["anchor_count"], anchor_arg))
    if (mapping0 is None and mapping_err is None and anchor_arg is not None
            and had_lanes and not rebuild):
        raise RuntimeError("这个工程还是旧模式（没有 ep-meta.lane_mapping）—— 要迁移 / 加锚点，"
                           "得显式给 --rebuild-lane-anchors")
    if mapping_err is not None:
        want_k = anchor_arg or lane_mapping.DEFAULT_ANCHOR_COUNT
    elif mapping0 is not None:
        want_k = mapping0["anchor_count"] if anchor_arg is None else anchor_arg
    elif anchor_arg is not None:
        want_k = anchor_arg
    elif rebuild or not had_lanes:
        want_k = lane_mapping.DEFAULT_ANCHOR_COUNT
    else:
        want_k = None
    migrate = bool(want_k) and had_lanes and (mapping_err is not None or mapping0 is None or rebuild)
    dpi = _dpi(args, meta)
    preset = wconfig.preset_of(args, meta)
    gel = meta.get("gel") or {}
    free_crop = bool(preset.get("free_crop"))
    required = ("width_cm", "lane_count", "lane_pitch_cm")
    if not free_crop:
        required += ("height_cm",)
    for key in required:
        if key not in gel:
            raise RuntimeError("ep-meta 的 gel 缺 %s —— 先跑 `epcraft canvas img-to-crop`" % key)
    width_cm = float(gel["width_cm"])
    lane_count = int(gel["lane_count"])
    pitch = float(gel["lane_pitch_cm"])
    if free_crop:
        # 自由尺寸：胶面高由 Crop 框的实际高宽比定（读框之后才算），这里允许 gel.height_cm 缺失 / None
        height_cm = None
        face_aspect = None
    else:
        height_cm = float(gel["height_cm"])
        face_aspect = height_cm / width_cm

    # 2) 泳道配置记忆（重建、迁移与「只更新配置」三条路径共用；不读照片 / Crop 框）
    lane_names, names_from_cfg = wconfig.lane_names(args, meta, lane_count)
    angles = wconfig.lane_angles(args, meta, lane_count, names_from_config=names_from_cfg)
    trim, trim_explicit = wconfig.trim_lanes(args, meta, lane_count)
    no_marker = wconfig.is_no_marker(args, meta)
    if no_marker:
        mk, mk_labels, mk_note, cand = None, [], None, []
        drop_keys = _NO_MARKER_DROP
    else:
        mk = wconfig.marker_config(args, meta)
        from ..config import load_markers
        _mcfg, mk_labels, mk_note = load_markers(mk["path"], mk["preset"])
        cand = wconfig.marker_lanes(args, meta, lane_count, lanes_path=getattr(args, "lanes", None), marker_cfg=mk)
        drop_keys = ("no_marker",) if meta.get("no_marker") else ()
    label_angles = wconfig.label_angles(args, meta)
    layout = wconfig.profiles_layout(args, meta)
    patch = {"dpi": dpi,
             "profiles_layout": layout, "label_angle": label_angles,
             "lane_angles": angles,
             "trim_lanes": trim, "lane_names": [_named(name) for name in lane_names]}
    if no_marker:
        patch.update({"no_marker": True, "marker_lane": None, "marker_labels": []})
    else:
        patch.update({"marker_config": dict(mk), "marker_lanes": list(cand)})
    if (getattr(args, "label_angle", None) is None
            and getattr(args, "marker_label_angle", None) is None and not meta.get("label_angle")):
        patch.pop("label_angle")
    if not names_from_cfg and not any(a is not None for a in angles):
        patch.pop("lane_angles")

    # 3) 显式迁移 / 改 K：只读现行分隔线，不重裁、不需要源照片或未变的 Crop 框
    if migrate:
        return _migrate_lane_mapping(path, port, meta, patch, want_k, delete=drop_keys)

    # 迁移之后才碰源照片：显式重建 / 改 K 只读现行分隔线，不要求照片文件还在
    photo = wconfig.photo_of(meta)
    crop = meta.get("crop") or {}
    want_sha = meta.get("photo_sha1") or crop.get("photo_sha1")
    if want_sha and crop_geom.photo_sha1(photo) != want_sha:
        raise RuntimeError("照片 %s 换过了（sha1 与 img-to-crop 时不同 —— Crop 框是相对旧照片画的）"
                           "—— 把旧照片放回去，或重跑 `epcraft canvas img-to-crop`" % photo)

    frame, errs = crop_geom.read_frame(document, meta, face_aspect)
    if errs:
        raise RuntimeError("Crop 画板有 %d 处要改（什么都没动）：\n- %s" % (len(errs), "\n- ".join(errs)))
    if frame is None:
        raise RuntimeError("读不到 Crop 裁切框 —— 先跑 `epcraft crop detect` 或在 VectorCraft 里放好它")
    size0 = (meta.get("crop") or {}).get("photo_size")
    if not size0 or len(size0) != 2:
        raise RuntimeError("ep-meta 的 crop 缺 photo_size —— 重跑 `epcraft canvas img-to-crop`")
    patch["crop"] = dict(crop, frame_px=[list(p) for p in frame])
    if free_crop:
        # 自由尺寸：胶面高 = Crop 框实际高宽比 × 宽；再对齐到胶面图的像素网格，让
        # gel / seed / 裁出的 PNG 用同一个高度，二次运行不会被「像素取整」误判成框变了。
        raw_h = round(width_cm * crop_geom.frame_aspect(frame), 4)
        if raw_h <= 0:
            raise RuntimeError("Crop 框换算出的胶面高 %.4f cm 非正数 —— 重新拉一个有效的框" % raw_h)
        px0 = (int(round(width_cm / 2.54 * dpi)), int(round(raw_h / 2.54 * dpi)))
        if px0[0] < 1 or px0[1] < 1:
            raise RuntimeError("Crop 框按 %d dpi 裁出的胶面只有 %dx%d px（太小），请调大 dpi 或框" % ((dpi,) + px0))
        height_cm = round(px0[1] * width_cm / float(px0[0]), 4)
        gel_eff = dict(gel, width_cm=width_cm, height_cm=height_cm)
        if meta.get("gel") != gel_eff:
            patch["gel"] = dict(gel_eff)
        seed = _seed_state(photo, frame, dpi, gel_eff, preset)
    else:
        seed = _seed_state(photo, frame, dpi, gel, preset)
    seed_ok = _seed_matches(seed, meta.get("workbench_seed"))
    patch["workbench_seed"] = seed
    if seed_ok:
        patch["crop"] = dict(crop)                        # 同一条框不重写（int/float 往返也算改动）
    want_px = (int(round(width_cm / 2.54 * dpi)), int(round(height_cm / 2.54 * dpi)))
    gel_node = vc_file.gel_node(document)
    up_to_date = bool(
        seed_ok and gel_node is not None
        and int(gel_node["kind"].get("width") or 0) == want_px[0]
        and int(gel_node["kind"].get("height") or 0) == want_px[1]
        and int(meta.get("dpi") or 0) == dpi)
    if up_to_date:
        changed = {k: v for k, v in patch.items() if meta.get(k) != v}
        dropped = [k for k in drop_keys if k in meta]
        if changed or dropped:
            meta.update(changed)
            for k in dropped:
                meta.pop(k, None)
            wdoc.set_meta(builder, meta)
            wdoc.commit_document(client, builder, path)
            names_changed = sorted(set(changed) | set(dropped))
            print("[i] Crop 框没变，02 - Lanes 保持原样；只更新配置：%s" % "、".join(names_changed))
        else:
            print("[i] 02 - Lanes 已按当前 Crop 框建好（0 个改动；手工调整原样保留）")
        return 0

    # 3) Crop 框变了（或第一次跑）：按新框重裁并重建 02 - Lanes 的几何层
    ang, box = crop_geom.stage1_from_frame(frame, size0, lambda a: load_dims_after(photo, a)[1], face_aspect)
    png = crop_geom.crop_face(photo, ang, box, width_cm, height_cm, dpi)
    if vc_file.png_size(png) != want_px:
        raise RuntimeError("裁出的胶面图 %dx%d px，期望 %dx%d（%d dpi）—— 检查 preset 宽高与 dpi"
                           % (vc_file.png_size(png) + want_px + (dpi,)))
    if not free_crop:
        height_cm = vc_file.png_size(png)[1] * width_cm / float(vc_file.png_size(png)[0])
    # 自由尺寸的 height_cm 已对齐到同一像素网格（见上），不再用 PNG 反推，保证 seed / gel / model 一致。
    print("[i] 按 Crop 框重新裁切：转 %.3f°、%d×%d px（%d dpi）" % (ang, want_px[0], want_px[1], dpi))
    face = dict(preset, width_cm=width_cm)
    lanes, sd = _seed_geometry(png, face, lane_count, pitch, height_cm, anchor_count=want_k)
    for i, ln in enumerate(lanes):
        ln["trimmed"] = (i + 1) in set(trim)
    # 重裁 / 换几何后旧的检测与拉直缓存全部失效
    for key in ("peak_auto", "peak_overrides", "bands", "marker_confidence", "transform") + tuple(drop_keys):
        meta.pop(key, None)
    meta.update(patch)
    mapping = None
    if want_k is not None:
        seps_now = wb.lane_separators({"lanes": lanes})
        if mapping0 is not None and not rebuild:
            mapping = _kept_mapping(mapping0, seps_now, width_cm, height_cm,
                                    want_px[0] / float(width_cm))
        else:
            mapping = _mapping_from_seps(seps_now, want_k, width_cm, height_cm,
                                         want_px[0] / float(width_cm))
        meta["lane_mapping"] = mapping
    model = _workbench_model(face, lanes, None if no_marker else cand[0], mk_labels, meta, trim, lane_names, height_cm)
    model["meta"].update(patch)
    for key in drop_keys:
        model["meta"].pop(key, None)

    # 4) 写盘：清空 02 - Lanes / 03 - Transformation 内容层 → 胶面图 + 泳道折线 + ep-meta
    key, w_px, h_px = vc_file.add_image(builder, png)
    _clear_workbench(builder, document)
    _write_shell(builder, model, key, w_px, h_px)
    wdoc.commit_document(client, builder, path)
    # 目标线 / 文本标签 → guide paths；这是独立的可撤销步骤，不影响 crop 的原子写盘。
    if mapping is not None:
        lane_targets.install_targets(client, path)
        lane_targets.install_labels(client, path)

    print("[i] 泳道种子：%s，%d 道，孔距 %.3f cm，首道中心 %.3f cm（孔深 %.0f 灰度级）%s" % (
        {"wells": "按加样孔定相", "even": "看不清孔，预设间距居中"}.get(sd["source"], sd["source"]),
        lane_count, sd["pitch_cm"], sd["first_cm"], sd["depth"], ("；" + sd["note"]) if sd["note"] else ""))
    if no_marker:
        print("[i] 无 marker 模式：跳过 marker 标定（所有泳道按样品道出剖面）")
    else:
        print("[i] marker 配置：%s；泳道 %s 候选；要 %d 条梯子"
              % (mk_note, cand, wb.rows_needed(mk_labels)))
    if mapping is not None:
        print("[i] 目标行映射：K = %d，目标高度 %s cm"
              % (mapping["anchor_count"], "、".join("%.4f" % v for v in mapping["target_y_cm"])))
    print("02 - Lanes 已按 Crop 框重建：%d 条泳道，%d dpi；泳道号 / trim / 拉直 / 检带留给后续阶段"
          % (len(lanes), dpi))
    print("下一步：`epcraft lanes lane-label %s`" % path)
    return 0

def cmd_lanes_targets_watch(args):
    """前台轮询：当前活动文档若是 DOC，就在临时 guide 层高亮同编号源锚点。"""
    try:
        return lane_targets.watch(args.doc, port=args.port, interval=args.interval,
                                  once=getattr(args, "once", False))
    except KeyboardInterrupt:
        print("[i] 停止目标行高亮")
        return 0


# ================================================================ lanes label-targets

@wdoc.write_locked
def cmd_label_targets(args):
    """`epcraft lanes label-targets DOC`：只同步 `02 - Lanes` 的参考水平线与序号标签。

    不进入下一步：`03 - Transformation`、`ep-meta.transform` 与 `lanes` 分隔线一个对象都不动；
    只把用户拖斜 / 拖偏的 `target 1…K` 规整回胶面全宽水平线、刷新编号标签并写回目标高度数组。
    """
    path = wdoc.require_path(args.doc, "lanes label-targets")
    port = int(getattr(args, "port", None) or vc_control.default_port())
    ctx = live(path, port)
    document, model, meta = ctx["document"], ctx["model"], ctx["model"]["meta"]
    _warning_lines(ctx["notes"])
    if not lane_mapping.has_mapping(meta):
        raise RuntimeError(
            "这个工程还没有目标行映射（ep-meta.lane_mapping）—— 先跑 "
            "`epcraft canvas crop-to-lanes %s --anchor-count K --rebuild-lane-anchors`，"
            "或 `epcraft lanes lane-position %s --anchor-count K` 启用目标行"
            % (path, path))
    mapping = lane_mapping.mapping_of(meta)
    k = mapping["anchor_count"]
    explicit = lane_mapping.parse_target_heights(getattr(args, "target_heights_cm", None))
    if explicit is not None:
        draft = lane_targets.read_explicit_rows(document, model, explicit)
    else:
        draft = lane_targets.read_rows(document, model)
    rows = list(draft.rows_cm)
    try:
        lane_mapping.check_targets(rows, k, "lane targets")
        lane_mapping.check_output_grid(rows, _source_ppc(model, ctx["png"]))
    except lane_mapping.LaneMappingError as e:
        raise RuntimeError("目标行不成立（什么都没动）：\n- %s" % e) from None

    prev_rows = list(mapping["target_y_cm"])
    next_mapping = dict(mapping, target_y_cm=rows)
    next_model = dict(model, meta=dict(meta, lane_mapping=next_mapping))
    ops = []
    ops += _lanes_reflow_ops(document, next_model, rows)
    ops += lane_targets.standardize_ops(document, next_model, draft)
    if prev_rows != rows:
        ops += meta_patch(ctx, {"lane_mapping": next_mapping})
    did_commit = bool(ops)
    if did_commit:
        commit(ctx, ops, path, "epcraft label-targets")
    aux = _sync_target_labels_and_guides(ctx, path, next_model, rows,
                                         prev_rows=prev_rows, did_commit=did_commit)
    if not did_commit and not aux:
        print("[i] 参考水平线与序号标签已经是这样了（0 个改动）")
    print("[i] 02 - Lanes 参考水平线（K = %d）：%s cm"
          % (k, "、".join("%.4f" % v for v in rows)))
    print("下一步：继续调整泳道，或跑 epcraft canvas lanes-to-transform %s" % path)
    return 0


# ================================================================ lanes snap-anchors / add-target

def _target_draft(document, model, explicit):
    """`--target-heights-cm` 给了走显式行，否则从 `02 - Lanes` 的 target 1…K 读取。"""
    if explicit is not None:
        return lane_targets.read_explicit_rows(document, model, explicit)
    return lane_targets.read_rows(document, model)


@wdoc.write_locked
def cmd_snap_anchors(args):
    """`epcraft lanes snap-anchors DOC --targets SPEC [--target-heights-cm …]`。

    只把 `--targets` 点名的**第 j 个源锚点**沿修改前的原折线贴到目标行 `y_j`：其它锚点 /
    分隔线形状、`trimmed`、`03 - Transformation` 与 `ep-meta.transform` 一个都不动；
    `analysis` 层只按新锚点刷新 `edge ` 参考线（`tag ` / `t-tag ` 不碰）。
    校验全部先于落盘（源 y 严格递增、胶面边界、切片宽度、相交、四边形非退化）。
    """
    path = wdoc.require_path(args.doc, "lanes snap-anchors")
    port = int(getattr(args, "port", None) or vc_control.default_port())
    ctx = live(path, port)
    document, model, meta = ctx["document"], ctx["model"], ctx["model"]["meta"]
    _warning_lines(ctx["notes"])
    if not lane_mapping.has_mapping(meta):
        raise RuntimeError(
            "这个工程还没有目标行映射（ep-meta.lane_mapping）—— 先跑 "
            "`epcraft canvas crop-to-lanes %s --anchor-count K --rebuild-lane-anchors`，"
            "或 `epcraft lanes lane-position %s --anchor-count K` 启用目标行"
            % (path, path))
    mapping = lane_mapping.mapping_of(meta)
    k = mapping["anchor_count"]
    try:
        targets = lane_mapping.parse_target_ordinals(getattr(args, "targets", None), k)
    except lane_mapping.LaneMappingError as e:
        raise RuntimeError("目标行参数有误（什么都没动）：\n- %s" % e) from None
    explicit = lane_mapping.parse_target_heights(getattr(args, "target_heights_cm", None))
    try:
        draft = _target_draft(document, model, explicit)
    except lane_targets.LaneTargetError as e:
        raise RuntimeError("读取 02 - Lanes 的目标行失败（什么都没动）：\n- %s" % e) from None
    rows = list(draft.rows_cm)
    ppc = _source_ppc(model, ctx["png"])
    try:
        lane_mapping.check_targets(rows, k, "lane targets")
        lane_mapping.check_output_grid(rows, ppc)
    except lane_mapping.LaneMappingError as e:
        raise RuntimeError("目标行不成立（什么都没动）：\n- %s" % e) from None

    W, H = float(model["gel"]["width_cm"]), float(model["gel"]["height_cm"])
    try:
        new_seps = lane_mapping.snap_separators_to_targets(
            wb.exact_geometry(document)["separators"], rows, targets,
            width_cm=W, height_cm=H)
    except lane_mapping.LaneMappingError as e:
        raise RuntimeError("锚点对齐目标行失败（什么都没动）：\n- %s" % e) from None
    new_seps = _validate_seps(new_seps, model, anchor_count=k)

    lanes = _lanes_from_seps(new_seps)
    for lane, old in zip(lanes, model["lanes"]):
        lane["trimmed"] = bool(old.get("trimmed"))
    prev_rows = list(mapping["target_y_cm"])
    next_mapping = dict(mapping, target_y_cm=rows)
    next_model = dict(model, lanes=lanes, meta=dict(meta, lane_mapping=next_mapping))

    gx, gy = vc_file.doc_origin(document)
    ops = _lanes_reflow_ops(document, next_model, rows)
    ops += lane_targets.standardize_ops(document, next_model, draft)
    ops += _separator_ops(document, new_seps, gx, gy)
    ops += _replace_prefix_ops(ctx, "analysis",
                               wb.edge_specs(next_model, gx, gy), ("edge ",))
    patch = {"prev_centres_cm": [round((ln["left_cm"] + ln["right_cm"]) / 2.0, 4) for ln in lanes],
             "lane_geometry": {"edges": [[round(sep[0][0], 4), round(sep[-1][0], 4)]
                                         for sep in new_seps]}}
    if prev_rows != rows:
        patch["lane_mapping"] = next_mapping
    ops += meta_patch(ctx, patch)
    did_commit = bool(ops)
    if did_commit:
        commit(ctx, ops, path, "epcraft snap-anchors")
    aux = _sync_target_labels_and_guides(ctx, path, next_model, rows,
                                         prev_rows=prev_rows, did_commit=did_commit)
    if not ops and not aux:
        print("[i] 源锚点已经贴在这几条目标行上了（0 个改动）")
        return 0
    print("[i] 源锚点已贴合目标行：%s（目标高度 %s cm）"
          % ("、".join("第 %d 行" % j for j in targets),
             "、".join("%.4f" % rows[j - 1] for j in targets)))
    print("[i] 其余源锚点 / lanes 分隔线形状保持不变；03 - Transformation 未动")
    return 0


@wdoc.write_locked
def cmd_add_target(args):
    """`epcraft lanes add-target DOC [--y Y[,Y2…]]`：插入新目标行而不重采样已有源锚点。

    新增锚点后同步重采样分隔线、目标行与 `analysis` 层的 `edge ` 参考线（所有锚点）。"""
    path = wdoc.require_path(args.doc, "lanes add-target")
    port = int(getattr(args, "port", None) or vc_control.default_port())
    ctx = live(path, port)
    document, model, meta = ctx["document"], ctx["model"], ctx["model"]["meta"]
    _warning_lines(ctx["notes"])
    if not lane_mapping.has_mapping(meta):
        raise RuntimeError(
            "这个工程还没有目标行映射（ep-meta.lane_mapping）—— 先跑 "
            "`epcraft canvas crop-to-lanes %s --anchor-count K --rebuild-lane-anchors`，"
            "或 `epcraft lanes lane-position %s --anchor-count K` 启用目标行"
            % (path, path))
    mapping = lane_mapping.mapping_of(meta)
    k = mapping["anchor_count"]
    explicit = getattr(args, "y", None)
    try:
        if explicit is not None:
            new_ys = lane_mapping.parse_new_target_heights(explicit)
            extras = lane_targets.extra_target_lines(document, k)
            if extras:
                raise RuntimeError(
                    "lane targets 图层已经有 %d 条未编号 / 重复水平线，不能和 --y 混用"
                    "（什么都没动）—— 删掉画布多余线条后再传 --y，或直接不传 --y "
                    "让命令读取画布新增线" % len(extras))
            draft = lane_targets.read_rows(document, model)
            base_rows = list(draft.rows_cm)
        else:
            draft, new_ys = lane_targets.read_rows_with_additions(document, model)
            base_rows = list(draft.rows_cm)
    except lane_mapping.LaneMappingError as e:
        raise RuntimeError("新增目标高度有误（什么都没动）：\n- %s" % e) from None
    except lane_targets.LaneTargetError as e:
        raise RuntimeError("读取 02 - Lanes 的目标行失败（什么都没动）：\n- %s" % e) from None

    W, H = float(model["gel"]["width_cm"]), float(model["gel"]["height_cm"])
    ppc = _source_ppc(model, ctx["png"])
    try:
        new_seps, next_rows = lane_mapping.insert_targets_into_separators(
            wb.exact_geometry(document)["separators"], base_rows, new_ys,
            width_cm=W, height_cm=H)
    except lane_mapping.LaneMappingError as e:
        raise RuntimeError("新增目标行不成立（什么都没动）：\n- %s" % e) from None
    next_k = k + len(new_ys)
    try:
        lane_mapping.check_output_grid(next_rows, ppc)
    except lane_mapping.LaneMappingError as e:
        raise RuntimeError("新增后的目标行装不进输出网格（什么都没动）：\n- %s" % e) from None
    new_seps = _validate_seps(new_seps, model, anchor_count=next_k)

    lanes = _lanes_from_seps(new_seps)
    for lane, old in zip(lanes, model["lanes"]):
        lane["trimmed"] = bool(old.get("trimmed"))
    rows = list(next_rows)
    prev_rows = list(mapping["target_y_cm"])
    next_mapping = dict(mapping, anchor_count=next_k, target_y_cm=rows)
    next_model = dict(model, lanes=lanes, meta=dict(meta, lane_mapping=next_mapping))

    gx, gy = vc_file.doc_origin(document)
    ops = _lanes_reflow_ops(document, next_model, rows)
    ops += lane_targets.sync_target_ops(document, next_model, rows, gx=gx, gy=gy,
                                        prune_extra=True)
    ops += _separator_ops(document, new_seps, gx, gy)
    ops += _replace_prefix_ops(ctx, "analysis",
                               wb.edge_specs(next_model, gx, gy), ("edge ",))
    patch = {"prev_centres_cm": [round((ln["left_cm"] + ln["right_cm"]) / 2.0, 4) for ln in lanes],
             "lane_geometry": {"edges": [[round(sep[0][0], 4), round(sep[-1][0], 4)]
                                         for sep in new_seps]},
             "lane_mapping": next_mapping}
    ops += meta_patch(ctx, patch)
    did_commit = bool(ops)
    if did_commit:
        commit(ctx, ops, path, "epcraft add-target")
    aux = _sync_target_labels_and_guides(ctx, path, next_model, rows, prev_rows=prev_rows,
                                         did_commit=did_commit)
    if not ops and not aux:
        print("[i] 目标行已经是这样了（0 个改动）")
        return 0
    print("[i] 目标行：K = %d → %d（新增 %s cm）；已有源锚点一个都没动"
          % (k, next_k, "、".join("%.4f" % y for y in new_ys)))
    print("[i] 目标高度 %s cm；target / label 已按新顺序重编号并转 guide"
          % "、".join("%.4f" % v for v in rows))
    print("下一步：epcraft canvas lanes-to-transform %s" % path)
    return 0


# ================================================================ lane-position

def _finite_cm(value, what):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuntimeError("%s 必须是有限数字（收到 %r）" % (what, value))
    v = float(value)
    if not math.isfinite(v):
        raise RuntimeError("%s 必须是有限数字（收到 %r）" % (what, value))
    return v


def _positions_spec(value):
    """--positions：JSON 文件路径或内联 JSON → [x | [x_top, x_bottom]]（cm）。"""
    text = value
    if os.path.isfile(str(value)):
        with open(str(value), "r", encoding="utf-8") as f:
            text = f.read()
    try:
        data = json.loads(text)
    except ValueError as e:
        raise RuntimeError("--positions 不是合法 JSON（%s）：%s" % (e, str(value)[:120]))
    lanes = data.get("lanes") if isinstance(data, dict) else data
    if isinstance(lanes, dict):
        lanes = lanes.get("positions") or lanes.get("lanes")
    if not isinstance(lanes, list) or len(lanes) < 2:
        raise RuntimeError("--positions 要是 n+1 条分隔线的数组（每项 x，或 [x_top, x_bottom]）")
    out = []
    for item in lanes:
        if not isinstance(item, bool) and isinstance(item, (int, float)):
            x = _finite_cm(item, "--positions 坐标")
            out.append((x, x))
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            out.append((_finite_cm(item[0], "--positions 顶部 x"),
                        _finite_cm(item[1], "--positions 底部 x")))
        elif isinstance(item, dict) and "x" in item:
            x = _finite_cm(item["x"], "--positions.x")
            xb = _finite_cm(item.get("x_bottom", x), "--positions.x_bottom")
            out.append((x, xb))
        else:
            raise RuntimeError("--positions 的每一项要是数字、[x_top, x_bottom] 或 {\"x\": …}（收到 %r）" % (item,))
    return out


def _parse_index(value, what, count=None):
    """`IDX=X` / `IDX=X_TOP,X_BOTTOM` → (idx, payload)。idx 是 1 起的分隔线号。"""
    key, sep, rest = str(value).partition("=")
    if not sep or not key.strip().isdigit():
        raise RuntimeError("%s 要写成 %s（收到 %r）" % (what, "IDX=…", value))
    idx = int(key)
    if idx < 1:
        raise RuntimeError("%s 的编号从 1 开始（收到 %d）" % (what, idx))
    if count is not None and idx > count:
        raise RuntimeError("%s 的第 %d 条越界：本胶只有 1–%d 条分隔线" % (what, idx, count))
    return idx, rest.strip()


def _parse_move(value):
    """`--move 4=+0.03` → (4, 0.03)。"""
    idx, rest = _parse_index(value, "--move")
    try:
        dx = float(rest)
    except ValueError:
        raise RuntimeError("--move 的位移要是数字（收到 %r）" % (rest,))
    if not math.isfinite(dx):
        raise RuntimeError("--move 的位移必须是有限数字（收到 %r）" % (rest,))
    return idx, dx


def _parse_line(value):
    """`--line 4=1.20` 或 `--line 4=1.20,1.24` → (4, (x_top, x_bottom))。"""
    idx, rest = _parse_index(value, "--line")
    parts = [p for p in rest.replace(" ", ",").split(",") if p]
    try:
        xs = [float(p) for p in parts]
    except ValueError:
        raise RuntimeError("--line 的 x 要是数字（收到 %r）" % (rest,))
    if not all(math.isfinite(x) for x in xs):
        raise RuntimeError("--line 的 x 必须是有限数字（收到 %r）" % (rest,))
    if len(xs) == 1:
        return idx, (xs[0], xs[0])
    if len(xs) == 2:
        return idx, (xs[0], xs[1])
    raise RuntimeError("--line 要写 x 或 x_top,x_bottom（收到 %r）" % (rest,))


def _validate_seps(seps, model, anchor_count=None):
    """n+1 条分隔线折线：条数对、锚点都在胶面里、顶行与底行严格从左到右、两两不相交。

    `anchor_count` 给了（目标行映射工程）就要求每条线**恰好** K 个锚点，并按同一套源几何规则
    校验（y 严格递增、切片不退化、四边形不折叠）—— 手调 / 读回 / 导入都走这一处。
    """
    W = float(model["gel"]["width_cm"])
    n = len(model["lanes"])
    if len(seps) != n + 1:
        raise RuntimeError("要给 %d 条分隔线（%d 条泳道），收到 %d 条" % (n + 1, n, len(seps)))
    for i, sep in enumerate(seps, 1):
        if len(sep) < 2:
            raise RuntimeError("第 %d 条分隔线只有 %d 个锚点 —— 至少要两个" % (i, len(sep)))
        for x, y in sep:
            if not (-1e-9 <= x <= W + 1e-9):
                raise RuntimeError("第 %d 条分隔线的锚点 x = %.4f cm 出了胶面（0–%.3f cm）" % (i, x, W))
    for row, where in ((0, "顶"), (-1, "底")):
        xs = [sep[row][0] for sep in seps]
        if any(b <= a for a, b in zip(xs, xs[1:])):
            raise RuntimeError("分隔线在胶%s那一行没有严格从左到右排好 —— 检查顺序（第 1 条最左）" % where)
    if anchor_count is not None:
        k = lane_mapping.check_anchor_count(anchor_count, "目标行锚点数")
        for i, sep in enumerate(seps, 1):
            if len(sep) != k:
                raise RuntimeError("第 %d 条分隔线有 %d 个锚点 —— 这个工程的目标行映射是 K = %d，"
                                   "每条分隔线必须正好 %d 个" % (i, len(sep), k, k))
        try:
            lane_mapping.check_source(seps, k, W, float(model["gel"]["height_cm"]))
        except lane_mapping.LaneMappingError as e:
            raise RuntimeError(str(e)) from None
    crossings = wb._separator_crossings(seps)
    if crossings:
        raise RuntimeError("分隔线在胶面内相交（%s）—— 把它们摆直或删掉一条"
                           % "，".join("第 %d 与第 %d 条 y≈%.2f cm" % (a, b, y) for a, b, y in crossings[:5]))
    return seps


def _lanes_from_seps(seps):
    """n+1 条分隔线折线 → 泳道 dict（相邻两条夹一道，共用同一条线）。"""
    lanes = []
    for a, b in zip(seps, seps[1:]):
        ln = {"left_points": [[round(x, 4), round(y, 4)] for x, y in a],
              "right_points": [[round(x, 4), round(y, 4)] for x, y in b],
              "left_cm": round(a[0][0], 4), "right_cm": round(b[0][0], 4), "trimmed": False}
        ln["warped"] = wb.lane_is_warped(ln)
        lanes.append(ln)
    if seps[1][0][0] - seps[0][0][0] < 0.02 or seps[-1][0][0] - seps[-2][0][0] < 0.02:
        raise RuntimeError("首道或末道的顶边宽不足 0.02 cm —— 分隔线摆得太近了")
    return lanes


def _auto_edges(name, model, png, args, meta):
    """auto 模式：按当前胶面图重新种子（加样孔定相，看不清孔就按预设间距居中）。"""
    preset = wconfig.preset_of(args, meta) if getattr(args, "gel_size", None) else (meta.get("preset") or {})
    lane_count = len(model["lanes"])
    pitch = float((meta.get("gel") or {}).get("lane_pitch_cm")
                  or preset.get("lane_pitch_cm") or 0.0)
    if pitch <= 0:
        raise RuntimeError("ep-meta 里没有 lane_pitch_cm 也没有 --gel-size —— 给一个预设")
    lanes, sd = _seed_geometry(png, {"width_cm": model["gel"]["width_cm"]}, lane_count, pitch,
                               float(model["gel"]["height_cm"]))
    edges = [(ln["left_cm"], ln["left_cm"]) for ln in lanes] + [(lanes[-1]["right_cm"], lanes[-1]["right_cm"])]
    print("[i] 泳道种子（auto）：%s，孔距 %.3f cm，首道中心 %.3f cm%s"
          % ({"wells": "按加样孔定相", "even": "看不清孔，预设间距居中"}.get(sd["source"], sd["source"]),
             sd["pitch_cm"], sd["first_cm"], ("；" + sd["note"]) if sd["note"] else ""))
    return edges


def _k_sep(sep, k, xt=None, xb=None):
    """一条分隔线 → K 个锚点的**直线**：y 沿它自己的首 / 末锚点等分，x 在顶 / 底 x 间线性插值。

    源锚点只在 y 方向参与“第 j 片”的配对（spec §1）；同一条线上的锚点等距排开，用户随后可以
    单独拖动任何一个（拖动只改源取样，不改目标高度）。
    """
    xt = sep[0][0] if xt is None else xt
    xb = sep[-1][0] if xb is None else xb
    yt, yb = sep[0][1], sep[-1][1]
    return [(xt + (xb - xt) * (j / float(k - 1)), yt + (yb - yt) * (j / float(k - 1)))
            for j in range(k)]


@wdoc.write_locked
def cmd_lane_position(args):
    """`epcraft lanes lane-position DOC [--mode auto|manual] [--anchor-count K]`：重建 lanes 图层。

    分隔线是**纯锚点折线**：`--move` 平移整条折线的全部锚点（保住用户已经拖弯的形状）；
    `--positions` / `--line` / `--mode auto` 是明确要求「摆成直的」，会把对应分隔线重建为直线。
    无论是否启用目标行映射，都会按新锚点刷新 `02 - Lanes` 的 `analysis` 层 `edge ` 参考线
    （每道每个锚点一条，`tag ` / `t-tag ` 不碰）。给了 `--anchor-count` 或文档已有
    `lane_mapping` 时，同时同步目标行参考线 / 标签并转 guide；纯旧工程、没给 `--anchor-count`
    时保持映射原样（不悄悄启用映射）。
    """
    path = wdoc.require_path(args.doc, "lanes lane-position")
    port = int(getattr(args, "port", None) or vc_control.default_port())
    anchor_arg = getattr(args, "anchor_count", None)
    if anchor_arg is not None:
        anchor_arg = lane_mapping.check_anchor_count(anchor_arg, "--anchor-count")
    ctx = live(path, port, check_mapping=(anchor_arg is None))
    document, model, meta = ctx["document"], ctx["model"], ctx["model"]["meta"]
    _warning_lines(ctx["notes"])
    n = len(model["lanes"])
    mapping0 = None
    if lane_mapping.has_mapping(meta):
        try:
            mapping0 = lane_mapping.mapping_of(meta)
        except lane_mapping.LaneMappingError:
            if anchor_arg is None:                    # 没给新 K：坏 mapping 不能拿来做任何事
                raise
    k = anchor_arg if anchor_arg is not None else (
        mapping0["anchor_count"] if mapping0 is not None else None)
    if anchor_arg is not None and mapping0 is None:
        seps = wb.exact_geometry(document)["separators"]   # 旧工程：读未四舍五入的真端点
    else:
        seps = wb.lane_separators(model)                   # 现行 n+1 条折线（cm）
    y0 = min(sep[0][1] for sep in seps)
    y1 = max(sep[-1][1] for sep in seps)
    mode = getattr(args, "mode", "auto")
    if mode == "manual":
        want_straight = bool(getattr(args, "positions", None)) or bool(getattr(args, "line", None))
        if want_straight:
            edges = [(sep[0][0], sep[-1][0]) for sep in seps]
            if getattr(args, "positions", None):
                edges = _positions_spec(args.positions)
            for value in getattr(args, "line", None) or []:
                idx, xy = _parse_line(value)
                if idx > n + 1:
                    raise RuntimeError("--line 的第 %d 条越界：本胶只有 1–%d 条分隔线" % (idx, n + 1))
                edges[idx - 1] = xy
            if k is not None:
                seps = [_k_sep(sep, k, xt, xb) for sep, (xt, xb) in zip(seps, edges)]
            else:
                seps = [[(xt, y0), (xb, y1)] for xt, xb in edges]
        else:
            # 没要求拉直：保住用户拖弯的中间锚点（旧实现这里会把 seps 覆盖成直线）。
            seps = [list(sep) for sep in seps]
            if k is not None and any(len(sep) != k for sep in seps):
                lane_mapping.check_anchor_capacity(seps, k, _source_ppc(model, ctx["png"]))
                seps = lane_mapping.resample_separators(
                    seps, k, width_cm=float(model["gel"]["width_cm"]),
                    height_cm=float(model["gel"]["height_cm"]))
        for value in getattr(args, "move", None) or []:
            idx, dx = _parse_move(value)
            if idx > n + 1:
                raise RuntimeError("--move 的第 %d 条越界：本胶只有 1–%d 条分隔线" % (idx, n + 1))
            seps[idx - 1] = [(x + dx, y) for x, y in seps[idx - 1]]
    else:
        if getattr(args, "positions", None) or getattr(args, "move", None) or getattr(args, "line", None):
            raise RuntimeError("--positions / --move / --line 只配 --mode manual（现在 mode=auto）")
        edges = _auto_edges(path, model, ctx["png"], args, meta)
        if k is not None:
            seps = [_k_sep(sep, k, xt, xb) for sep, (xt, xb) in zip(seps, edges)]
        else:
            seps = [[(xt, y0), (xb, y1)] for xt, xb in edges]
    _validate_seps(seps, model, anchor_count=k)
    W, H = float(model["gel"]["width_cm"]), float(model["gel"]["height_cm"])
    ppc = _source_ppc(model, ctx["png"])
    mapping, rows = None, None
    if k is not None:
        if mapping0 is not None and mapping0["anchor_count"] == k:
            mapping = _kept_mapping(mapping0, seps, W, H, ppc)
        else:
            mapping = _mapping_from_seps(seps, k, W, H, ppc)
        rows = list(mapping["target_y_cm"])
    gx, gy = vc_file.doc_origin(document)
    lanes = _lanes_from_seps(seps)
    for lane, old in zip(lanes, model["lanes"]):
        lane["trimmed"] = bool(old.get("trimmed"))
    next_model = dict(model, lanes=lanes)
    patch = {"prev_centres_cm": [round((ln["left_cm"] + ln["right_cm"]) / 2.0, 4) for ln in lanes],
             "lane_geometry": {"edges": [[round(sep[0][0], 4), round(sep[-1][0], 4)] for sep in seps]}}
    if mapping is not None:
        patch["lane_mapping"] = mapping
    ops = _separator_ops(document, seps, gx, gy)
    ops += _replace_prefix_ops(ctx, "analysis",
                               wb.edge_specs(next_model, gx, gy), ("edge ",))
    ops += meta_patch(ctx, patch)
    render_model = next_model
    if mapping is not None:
        render_model = dict(next_model, meta=dict(meta, lane_mapping=mapping))
        ops += _lanes_reflow_ops(document, render_model, rows)
        ops += lane_targets.sync_target_ops(document, render_model, rows, gx=gx, gy=gy)
    did_commit = bool(ops)
    if did_commit:
        commit(ctx, ops, path, "epcraft lane-position")
    aux_changed = False
    if mapping is not None:
        try:
            prev_rows = lane_targets.target_rows(model)
        except lane_mapping.LaneMappingError:
            prev_rows = ()
        aux_changed = _sync_target_labels_and_guides(
            ctx, path, render_model, rows, prev_rows, did_commit)
    if not did_commit and not aux_changed:
        print("[i] 泳道分隔线已经是这样了（0 个改动）")
        return 0
    print("[i] 泳道分隔线：%d 条（%s）" % (len(seps), "直边" if all(
        len(sep) == 2 for sep in seps) else "有弯曲边（折线锚点已保留）"))
    if mapping is not None:
        print("[i] 目标行映射：K = %d，参考水平线 %s cm（已画在 02 - Lanes）"
              % (k, "、".join("%.4f" % v for v in rows)))
    return 0


# ================================================================ lane-label

def _tag_specs(model, gx, gy):
    """analysis 层的 `tag <i>` 规格（胶顶上沿 4 pt）。"""
    out = []
    for i, ln in enumerate(model["lanes"], 1):
        left, right = wb.side_points(ln, "left"), wb.side_points(ln, "right")
        y_top = (left[0][1] + right[0][1]) / 2.0
        out.append({"kind": "text", "layer": "analysis", "name": "tag %d" % i, "text": str(i),
                    "size": 6.0, "x": gx + wb.lane_centre_at(ln, y_top) * PT, "y": gy - 4,
                    "justify": "Center", "rgb": (0.35, 0.35, 0.35)})
    out += wb.edge_specs(model, gx, gy)          # 每道每个锚点的参考线（没有 window 层了，spec §2.3）
    return out


def _trim_specs(model, trim, gx, gy):
    """trimmed 层的灰短线（画在胶顶那一行的边宽上，位置与 add_workbench 逐点一致）。"""
    H = float(model["gel"]["height_cm"])
    out = []
    for i in sorted(set(int(t) for t in trim)):
        if not 1 <= i <= len(model["lanes"]):
            raise RuntimeError("要拿掉的泳道 %d 超出 1–%d" % (i, len(model["lanes"])))
        ln = model["lanes"][i - 1]
        a, b = ln["left_cm"], ln["right_cm"]
        q = (b - a) / 4.0
        out.append(_line_spec("trimmed", "trim", (gx + (a + q) * PT, gy - wb.TRIM_Y_CM * PT),
                              (gx + (b - q) * PT, gy - wb.TRIM_Y_CM * PT),
                              wb.RGB["trimmed"], 1.5))
    return out


def _same_specs_like(current, want, layer):
    """图层里的对象与目标规格是否一一对上（名字 + 几何/文字），用来判「要不要重建」。"""
    if len(current) != len(want):
        return False
    cur = sorted(current, key=lambda n: (n.get("name") or "", n["id"]))
    tgt = sorted(want, key=lambda sp: (sp.get("name") or "", str(sp.get("a")) + str(sp.get("b")) + str(sp.get("text"))))
    if [n.get("name") for n in cur] != [sp.get("name") for sp in tgt]:
        return False
    for n, sp in zip(cur, tgt):
        if sp["kind"] == "text":
            info = vc_file.text_info(n)
            if abs(info["x"] - sp["x"]) > 0.01 or abs(info["y"] - sp["y"]) > 0.01 or info["text"] != sp["text"]:
                return False
        else:
            (x0, y0), (x1, y1) = vc_file.line_ends(n)
            if not (_same_pt((x0, y0), sp["a"]) and _same_pt((x1, y1), sp["b"])):
                return False
    return True


def _replace_prefix_ops(ctx, layer, want, prefixes=None):
    """按前缀逐组重建图层里的对象 → [delete…, create…]（每组内容一样就跳过）。

    传入多个前缀（如 `("tag ", "edge ", "t-tag ")`）时按前缀各自比对与替换，
    避免新增或更新某一组（例如 `tag ` / `t-tag `）时把另一组未变的对象（例如 `edge `
    锚点连线）一并删掉重画。
    """
    document = ctx["document"]
    all_cur = _lane_children(document, layer)
    if prefixes is None:
        if _same_specs_like(all_cur, want, layer):
            return []
        ops = [{"op": "delete", "id": n["id"]} for n in all_cur]
        ops += [{"op": "create", "layer": layer, "spec": sp} for sp in want]
        return ops
    matched_cur = {p: [] for p in prefixes}
    for n in all_cur:
        name = n.get("name") or ""
        for p in prefixes:
            if name.startswith(p):
                matched_cur[p].append(n)
                break
    matched_want = {p: [] for p in prefixes}
    unmatched_want = []
    for sp in want:
        name = sp.get("name") or ""
        for p in prefixes:
            if name.startswith(p):
                matched_want[p].append(sp)
                break
        else:
            unmatched_want.append(sp)
    ops = []
    for p in prefixes:
        cur_p = matched_cur[p]
        want_p = matched_want[p]
        if _same_specs_like(cur_p, want_p, layer):
            continue
        ops += [{"op": "delete", "id": n["id"]} for n in cur_p]
        ops += [{"op": "create", "layer": layer, "spec": sp} for sp in want_p]
    if unmatched_want:
        ops += [{"op": "create", "layer": layer, "spec": sp} for sp in unmatched_want]
    return ops


def _replace_layer_ops(ctx, layer, want):
    """整层重建 → [delete…, create…]（内容一样就 []）。"""
    return _replace_prefix_ops(ctx, layer, want, prefixes=None)


def _lane_children(document, layer):
    lay = vc_file.layer_by_name(document, layer)
    return list(vc_file.lay_children(lay)) if lay else []


@wdoc.write_locked
def cmd_lane_label(args):
    """`epcraft lanes lane-label DOC`：泳道号 / 名字 / trimmed；**不动** lanes 分隔线。"""
    path = wdoc.require_path(args.doc, "lanes lane-label")
    port = int(getattr(args, "port", None) or vc_control.default_port())
    ctx = live(path, port)
    model, meta = ctx["model"], ctx["model"]["meta"]
    _warning_lines(ctx["notes"])
    n = len(model["lanes"])
    gx, gy = vc_file.doc_origin(ctx["document"])

    # 泳道名：命令行 --lanes / --label / --shift-labels，其次 ep-meta
    names, names_from_cfg = wconfig.lane_names(args, meta, n)
    names = list(names)
    from ..vc import doc_edit
    cur = doc_edit.current_names(ctx["document"], model)
    explicit_lanes = set(range(1, n + 1)) if names_from_cfg else set()
    if getattr(args, "shift_labels", 0):
        names = doc_edit.shifted([names[i] if i < len(names) else (cur[i] if i < len(cur) else "")
                                  for i in range(n)], int(args.shift_labels))
        names = [v or "" for v in names]
        explicit_lanes = set(range(1, n + 1))
    if getattr(args, "labels", None) is not None:
        lab = [t.strip() for t in args.labels.split(",")]
        if len(lab) > n:
            raise RuntimeError("--labels 有 %d 个名字，Workbench 上只有 %d 条泳道" % (len(lab), n))
        names = lab + [""] * (n - len(lab))
        explicit_lanes = set(range(1, n + 1))
    for item in getattr(args, "label", None) or []:
        k, sep, t = item.partition("=")
        if not sep or not k.strip().isdigit():
            raise RuntimeError("--label 要写成 泳道号=名字，如 --label 9=M（收到 %r）" % item)
        idx = int(k)
        if not 1 <= idx <= n:
            raise RuntimeError("--label 的泳道号 %d 超出 1–%d" % (idx, n))
        names[idx - 1] = t
        explicit_lanes.add(idx)

    trim, trim_explicit = wconfig.trim_lanes(args, meta, n)
    if len(trim) == n:
        raise wb.WorkbenchError("所有泳道都在 trimmed 里 —— Figure 至少要留一条")
    angles = wconfig.lane_angles(args, meta, n, names_from_config=names_from_cfg)
    label_angles = wconfig.label_angles(args, meta)

    want_analysis = _tag_specs(model, gx, gy)
    if vc_file.transformed_gel_node(ctx["document"]) is not None:
        want_analysis += figure.trans_specs(warp.lane_x_intervals(model["lanes"]),
                                            *vc_file.transformed_origin(ctx["document"]))
    ops = []
    ops += _replace_prefix_ops(ctx, "analysis", want_analysis, ("tag ", "edge ", "t-tag "))
    ops += _replace_layer_ops(ctx, "trimmed", _trim_specs(model, trim, gx, gy))
    if explicit_lanes:
        # 显式改名时同步更新 Figure 上已有的 `label lane n` 文字对象，避免下游
        # plan_sync / export 优先读到旧的占位 "?" 把 ep-meta.lane_names 覆盖回去。
        match, by_name, _old = doc_edit._labels(ctx["document"], model)
        marker_lane = int(model.get("marker_lane") or 0)
        for j in sorted(explicit_lanes):
            i = match[j - 1] if j - 1 < len(match) else None
            node = by_name.get("label lane %d" % (i + 1)) if i is not None else None
            if node is None:
                continue
            if names[j - 1] is None and j == marker_lane:
                # Marker 道默认不标泳道名：显式清空 = 回到「没有标签」，不要写出占位 "?"
                text = ""
            else:
                text = figure.UNNAMED if names[j - 1] is None else str(names[j - 1]).strip()
            if vc_file.text_info(node)["text"] != text:
                ops.append({"op": "set_text", "id": node["id"], "text": text})
    patch = {"lane_names": [_named(v) for v in names], "trim_lanes": trim}
    if getattr(args, "lanes", None) and not wconfig.is_no_marker(args, meta):
        lcfg, _ = wconfig.load_cfg(args.lanes, "泳道配置")
        if lcfg.get("marker_lanes"):
            saved_mk = meta.get("marker_config")
            mk_cfg = saved_mk if isinstance(saved_mk, dict) and saved_mk.get("path") else None
            cand = wconfig.marker_lanes(args, meta, n, lanes_path=args.lanes, marker_cfg=mk_cfg)
            patch["marker_lanes"] = list(cand)
            if not model["bands"] and not meta.get("marker_confidence"):
                patch["marker_lane"] = cand[0]
    if names_from_cfg or any(a is not None for a in angles):
        patch["lane_angles"] = angles
    if (getattr(args, "label_angle", None) is not None
            or getattr(args, "marker_label_angle", None) is not None or meta.get("label_angle")):
        patch["label_angle"] = label_angles
    ops += meta_patch(ctx, patch)
    if ops:
        commit(ctx, ops, path, "epcraft lane-label")
    else:
        print("[i] 泳道号 / 名字 / trimmed 已经是这样了（0 个改动）")
    print("[i] 泳道名：%s；trimmed（不进 Figure）：%s"
          % ("，".join("%d=%s" % (i, v or "（空）") for i, v in enumerate(names, 1)) or "（无）",
             trim or "无"))
    return 0


def _named(value):
    """ep-meta 的 lane_names：没名字 = None，不是空串。

    Figure 上新建标签时样品道写成占位 "?"；Marker 道例外（默认不标泳道名，None 就是不画）。
    """
    return None if value is None else str(value).strip()


# ================================================================ lanes-to-transform

def _source_ppc(model, png):
    """源胶面图的标称像素密度（px/cm）—— 与 `figure.rectify_gel` 推输出栅格的口径一致。"""
    return vc_file.png_size(png)[0] / float(model["gel"]["width_cm"])


def _batch_targets(args, mapping, model, path):
    """`--target-heights-cm` → K 个目标高度（cm）；没给 → None（用 ep-meta 里已提交的数组）。

    只做解析：数值校验（K 个、有限、严格递增、首值 ≥ 0）与输出网格校验在调用处按
    `lane_mapping` 的同一套函数做，这样批量值与拖动草稿走的是同一条路。
    """
    text = getattr(args, "target_heights_cm", None)
    if text is None:
        return None
    if mapping is None:
        raise RuntimeError("这个工程没有目标行映射（ep-meta.lane_mapping）：先跑 "
                           "`epcraft canvas crop-to-lanes %s --rebuild-lane-anchors` 启用目标行，"
                           "再用 --target-heights-cm 给高度" % path)
    values = lane_mapping.parse_target_heights(text)
    if len(values) != mapping["anchor_count"]:
        raise ValueError("--target-heights-cm 给了 %d 个高度，映射有 K=%d 个目标行：必须一一对应"
                         % (len(values), mapping["anchor_count"]))
    return values


@wdoc.write_locked
def cmd_lanes_to_transform(args):
    """`epcraft canvas lanes-to-transform DOC`：按 02 - Lanes 分隔线分段单应拉直，写入 03 - Transformation。"""
    path = wdoc.require_path(args.doc, "lanes-to-transform")
    port = int(getattr(args, "port", None) or vc_control.default_port())
    ctx = live(path, port)
    document, model, meta = ctx["document"], ctx["model"], ctx["model"]["meta"]
    _warning_lines(ctx["notes"])
    mapping = lane_mapping.mapping_of(meta)
    batch = _batch_targets(args, mapping, model, path)
    draft = None
    rows = None
    render_model = model
    if mapping is not None:
        # 显式数组 > 已提交数组 > 精确拖动草稿。目标行是 transform 的输入：
        # 先整组验证，任何错误都在 append 第一个 op 之前抛出，旧图 / 旧版本不动。
        draft = lane_targets.read_for_commit(
            document, model, explicit=batch, anchor_count=mapping["anchor_count"])
        rows = list(draft.rows_cm)
        lane_mapping.check_targets(rows, mapping["anchor_count"], where="lane targets")
        lane_mapping.check_output_grid(rows, _source_ppc(model, ctx["png"]))
        render_model = dict(model, meta=dict(
            meta, lane_mapping=dict(mapping, target_y_cm=rows)))
    y_top, y_bot, x_ints, w_out, h_out, warped = figure.trans_meta(render_model)
    if mapping is None:
        w_out, h_out = round(w_out, 4), round(h_out, 4)

    t_png, (out_w, out_h), t_key = figure.rectify_gel(ctx["png"], render_model)
    sizes = {}
    for ab in document.get("artboards") or []:
        nm = ab.get("name")
        if nm:
            sizes[nm] = wlayout.board_rect(document, nm)[2:]
    if rows is not None and "Lanes" in sizes:
        # 目标行在胶面底下也要画出来：02 - Lanes 的高度跟着 K 个目标行走。
        sizes["Lanes"] = (sizes["Lanes"][0],
                          lane_targets.target_board_height_cm(render_model, rows) * PT
                          + 2 * wb.MARGIN_CM * PT)
    tr_fr0 = figure.trans_frame(w_out, h_out)
    sizes["Transformation"] = tr_fr0["artboard"][2:]
    rects = wlayout.layout_rects(sizes)
    tr_rect = rects["Transformation"]
    tr_fr = figure.trans_frame(w_out, h_out, tr_rect[0], tr_rect[1])
    tx, ty = tr_fr["gel_x"], tr_fr["gel_y"]

    ops = []
    if vc_file.layer_by_name(document, "transformed") is None:
        ops.append(dict(wb.layer_props("transformed"), op="layer"))
    ops += wlayout.reflow_ops(
        document, sizes=sizes, has_transformed=vc_file.transformed_gel_node(document) is not None)

    t_img = vc_file.transformed_gel_node(document)
    prev_meta = meta.get("transform") or {}
    s_t = w_out * PT / float(out_w)
    s_t_y = s_t if mapping is None else h_out * PT / out_h
    same_img = (
        t_img is not None
        and prev_meta.get("blob_key") == t_key
        and (mapping is None or ctx["blobs"].get(t_img["kind"]["key"]) == t_png)
        and int(t_img["kind"].get("width") or 0) == out_w
        and int(t_img["kind"].get("height") or 0) == out_h
        and abs(t_img["kind"]["xf"][4] - tx) <= 0.01
        and abs(t_img["kind"]["xf"][5] - ty) <= 0.01
        and abs(t_img["kind"]["xf"][0] - s_t) <= 1e-4
        and abs(t_img["kind"]["xf"][3] - s_t_y) <= 1e-4
    )
    if not same_img:
        for node in _layer_nodes(document, "transformed"):
            ops.append({"op": "delete", "id": node["id"]})
        ops.append({
            "op": "create", "layer": "transformed",
            "spec": {
                "kind": "clip_image", "layer": "transformed", "name": wb.TRANSFORMED_NAME,
                "rect": (tx, ty, w_out * PT, out_h * s_t_y),
                "png": t_png, "px": (out_w, out_h), "key": t_key,
            },
        })

    gx, gy = vc_file.doc_origin(document)
    want_analysis = _tag_specs(render_model, gx, gy) + figure.trans_specs(x_ints, tx, ty)
    ops += _replace_prefix_ops(ctx, "analysis", want_analysis, ("tag ", "edge ", "t-tag "))
    want_tmeta = {
        "ref_span_cm": [round(y_top, 4), round(y_bot, 4)] if mapping is None else [y_top, y_bot],
        "lane_widths_cm": [round(xb - xa, 4) for xa, xb in x_ints],
        "out_size_cm": [w_out, h_out],
        "warped_lanes": warped,
        "blob_key": t_key,
    }
    want_tmeta.update(figure.gel_mapping_record(render_model, ctx["png"], out_w, out_h))
    if draft is not None:
        # 目标控制线标准化与图像 / 版本同组：一次 ⌘Z 回到拖动前。
        ops += lane_targets.standardize_ops(document, render_model, draft)
    patch = {"transform": want_tmeta}
    if rows is not None and list(mapping["target_y_cm"]) != rows:
        patch["lane_mapping"] = dict(mapping, target_y_cm=rows)
    ops += meta_patch(ctx, patch)
    if ops:
        commit(ctx, ops, path, "epcraft lanes-to-transform")
        print("[i] 03 - Transformation：%d×%d px（%.2f×%.2f cm，参考跨度 %.2f–%.2f cm，%d 道变形）"
              % (out_w, out_h, w_out, h_out, y_top, y_bot, len(warped)))
    else:
        print("[i] 03 - Transformation 已经是最新的（0 个改动）")
    if draft is not None:
        # 标签与 guide 化必须与「本次有没有几何改动」无关：老工程第一次启用目标行映射时，
        # 几何可能已经是最新的（0 个改动），但目标线/标签还没转成 guide。
        # 标签是注释层：转 guide 单独成组，失败不回滚已经写好的 03 几何。
        fresh = vc_file.read(path)[0]["document"]
        labels = lane_targets.label_ops(
            fresh, render_model, rows=rows, prev_rows=lane_targets.target_rows(model))
        if labels:
            commit(ctx, labels, path, "epcraft lane labels")
        lane_targets.install_targets(ctx["client"], path)
        lane_targets.install_labels(ctx["client"], path)
    print("下一步：`epcraft transform marker-band-detect %s`" % path)
    return 0


# ================================================================ marker-band-detect

def _peak_margins(args, meta):
    """→ (top_cm, bottom_cm, 是否显式给过)；显式给过才把合并后的值写回 ep-meta。"""
    top_cm, bottom_cm = wconfig.peak_margins(args, meta)
    if (abs(top_cm - profiles.PEAK_TOP_MARGIN_CM) > 1e-9
            or abs(bottom_cm - profiles.PEAK_BOTTOM_MARGIN_CM) > 1e-9):
        print("[i] 检峰边距：顶 %.2f cm，底 %.2f cm" % (top_cm, bottom_cm))
    return top_cm, bottom_cm, wconfig.peak_margins_explicit(args)


def _marker_model(model, labels):
    """显式 --markers / --preset：把 ep-meta.marker_labels 换成新配置展开的 MW 槽。

    marker_redetect.plan 从 meta.marker_labels[].mws 取槽序列（并带的 rows 当时已展开）；只换
    检测用的标签而不换它，会出现「这次按新标签落线、下一次又按旧 meta 重算」，永远不收敛。
    """
    entries = [{"text": _entry_text(e), "mws": list(mw)} for e, mw in _label_mws(labels)]
    return dict(model, meta=dict(model["meta"], marker_labels=entries))


@wdoc.write_locked
def cmd_marker_band_detect(args):
    """`epcraft transform marker-band-detect DOC`：在 03 - Transformation 上重检 marker 梯子。"""
    path = wdoc.require_path(args.doc, "transform marker-band-detect")
    port = int(getattr(args, "port", None) or vc_control.default_port())
    ctx = live(path, port)
    model, meta = ctx["model"], ctx["model"]["meta"]
    _warning_lines(ctx["notes"])
    if vc_file.transformed_gel_node(ctx["document"]) is None:
        raise RuntimeError("03 - Transformation 缺 transformed gel —— 先跑 `epcraft canvas lanes-to-transform %s`" % path)
    state = versions.require_transform(ctx["document"], model, ctx["blobs"], path)
    _tgel, t_png = wdoc.transformed_gel_png(ctx["document"], ctx["blobs"])
    n = len(model["lanes"])
    if wconfig.is_no_marker(args, meta):
        raise RuntimeError(
            "当前文档处于无 marker 模式，不需要检 marker 梯子；"
            "请直接跑 `epcraft transform sample-band-detect %s` 或 `epcraft canvas transform-to-profile %s`"
            "（若要切回有 marker 模式，请显式传入 --markers <json>）" % (path, path))
    was_no_marker = bool(meta.get("no_marker"))
    top_cm, bottom_cm, margins_explicit = _peak_margins(args, meta)
    cfg = wconfig.marker_config(args, meta)
    from ..config import load_markers
    _mcfg, labels, mk_note = load_markers(cfg["path"], cfg["preset"])
    lanes_path = getattr(args, "lanes", None)
    explicit_marker_lanes = []
    if lanes_path:
        lcfg, _ = wconfig.load_cfg(lanes_path, "泳道配置")
        explicit_marker_lanes = [int(v) for v in (lcfg.get("marker_lanes") or []) if 1 <= int(v) <= n]
    cand = wconfig.marker_lanes(args, meta, n, lanes_path=lanes_path, marker_cfg=cfg)
    mws, mnotes = wb.marker_mws(labels)
    if not mws:
        raise RuntimeError("marker 标签里没有 MW 数字 —— 检查 %s" % cfg["path"])
    explicit = getattr(args, "markers", None) is not None or getattr(args, "preset", None) is not None
    if explicit:
        model = _marker_model(model, labels)
    first_detect = model.get("marker_lane") is None or (not model["bands"] and not meta.get("marker_confidence"))
    lanes_override = bool(explicit_marker_lanes and getattr(args, "lane", None) is None
                          and (model.get("marker_lane") is None or int(model["marker_lane"]) not in explicit_marker_lanes))
    if first_detect or lanes_override:
        model = dict(model, marker_lane=cand[0], meta=dict(model["meta"], marker_lanes=list(cand)))
    rk = marker_redetect.plan(model, ctx["png"], lane=getattr(args, "lane", None),
                              document=ctx["document"], transformed_png=t_png,
                              top_margin_cm=top_cm, bottom_margin_cm=bottom_cm,
                              force_candidates=lanes_override)
    for line in marker_redetect.format_plan(rk):
        print(line)
    for note in list(mnotes) + list(rk.get("notes") or []):
        print("[i] %s" % note)
    patch = {"marker_lane": rk["lane"], "marker_confidence": rk["confidence"],
             "marker_config": dict(cfg), "marker_lanes": list(cand)}
    if state is not None:
        # 这组 band 线是在哪张拉直图上检的：下游据此判断能不能拿它们的 y 做标定（spec §4）。
        patch.update(versions.stamp("marker", state["version"]))
    if margins_explicit:
        patch["peak_margins"] = wconfig.peak_margins_record(top_cm, bottom_cm)
    if explicit:
        patch["marker_labels"] = list(model["meta"]["marker_labels"])
    ops = list(rk.get("ops") or [])
    ops += _meta_ops(ctx, patch, delete=("no_marker",) if was_no_marker else ())
    commit(ctx, ops, path, "epcraft marker-band-detect")
    print("[i] marker 泳道 %d：%d 条 band 线（%s）" % (rk["lane"], len(rk["bands"]), mk_note))
    return 0


# ================================================================ sample-band-detect

@wdoc.write_locked
def cmd_sample_band_detect(args):
    """`epcraft transform sample-band-detect DOC`：在 03 - Transformation 上重叫样品带。"""
    path = wdoc.require_path(args.doc, "transform sample-band-detect")
    port = int(getattr(args, "port", None) or vc_control.default_port())
    ctx = live(path, port)
    model, meta = ctx["model"], ctx["model"]["meta"]
    _warning_lines(ctx["notes"])
    if vc_file.transformed_gel_node(ctx["document"]) is None:
        raise RuntimeError("03 - Transformation 缺 transformed gel —— 先跑 `epcraft canvas lanes-to-transform %s`" % path)
    state = versions.require_transform(ctx["document"], model, ctx["blobs"], path)
    _tgel, t_png = wdoc.transformed_gel_png(ctx["document"], ctx["blobs"])
    n = len(model["lanes"])
    top_cm, bottom_cm, margins_explicit = _peak_margins(args, meta)
    no_marker = bool(meta.get("no_marker"))
    calibrated = (not no_marker) and (state is None or versions.marker_ok(meta, state["version"]))
    if not no_marker and state is not None and not calibrated:
        print("[!] marker band 线不是在当前映射上检的（%s ≠ %s）：本次不拿它们做 MW 标定，"
              "只记样品带位置（mw_kda 为 null）；重跑 `epcraft transform marker-band-detect %s` 可恢复"
              % (versions.short(meta.get("marker_mapping_version")), state["version"], path))
    # 样品带刻度/override 也是拉直图坐标：映射一换，旧的 y 指的就是别的行了。刻度对象留在
    # 画板上（看得见、可辨认），但这次不读它们的 override，也不因为「没 override」去删旧记录。
    stale_ticks = state is not None and not versions.sample_ok(meta, state["version"])
    reset_lanes, reset_all, warns = gel_session.peak_reset_lanes(model, getattr(args, "reset_peaks", None))
    for w in warns:
        print("[!] %s" % w)
    overrides, drop_overrides = None, False
    if stale_ticks:
        print("[!] 样品带刻度是在旧映射上记的（%s ≠ %s）：画布上 %s 条旧刻度保留，"
              "本次不读它们的 override；重跑 `epcraft canvas lanes-to-transform %s` 后重新检带可恢复"
              % (versions.short(meta.get("sample_mapping_version")), state["version"],
                 len(wb.sample_ticks(ctx["document"])), path))
        if getattr(args, "reset_peaks", None) is not None:
            drop_overrides = True
            print("[!] --reset-peaks 直接清掉 ep-meta.peak_overrides（旧刻度不参与本次分析）")
    else:
        overrides, more = gel_session.peak_override_state(
            model, wb.sample_ticks(ctx["document"]), reset_lanes, transformed=True)
        for w in more:
            print("[!] %s" % w)
    raw = {}
    report = gel_session.mark_low_confidence(
        model, profiles.analyze(versions.calibration_model(model, calibrated), ctx["png"],
                                [None] * n, overrides=overrides or None,
                                raw=raw, transformed_png=t_png,
                                top_margin_cm=top_cm, bottom_margin_cm=bottom_cm))
    bands_patch = gel_session.meta_state(model, raw)
    if overrides:
        bands_patch["peak_overrides"] = overrides
    if state is not None:
        # 这组刻度的映射来源（下次从这里判断旧 override 还能不能用）。
        bands_patch.update(versions.stamp("sample", state["version"]))
    if margins_explicit:
        bands_patch["peak_margins"] = wconfig.peak_margins_record(top_cm, bottom_cm)

    tx, ty = vc_file.transformed_origin(ctx["document"])
    x_ints = warp.lane_x_intervals(model["lanes"])
    want = []
    for ln in report["lanes"]:
        if ln["marker"]:
            continue
        xa, xb = x_ints[ln["lane"] - 1]
        cx = (xa + xb) / 2.0
        for k, b in enumerate(sorted(ln["bands"], key=lambda x: x["y_cm"]), 1):
            want.append(_line_spec("sample bands", "peak %d.%d" % (ln["lane"], k),
                                   (tx + (cx - 0.08) * PT, ty + b["y_cm"] * PT),
                                   (tx + (cx + 0.08) * PT, ty + b["y_cm"] * PT), (0.1, 0.6, 0.1), wb.LINE_W))
    ops = _replace_layer_ops(ctx, "sample bands", want)
    # 旧 override 只在「这次确实读到了刻度」或「刻度过期但保留可辨认」时留着；
    # 过期 + --reset-peaks 是用户明确要清，直接删记录。
    if drop_overrides:
        ops += _meta_ops(ctx, bands_patch, delete=("peak_overrides",))
    else:
        keep_overrides = bool(overrides) or stale_ticks
        ops += _meta_ops(ctx, bands_patch,
                         delete=() if keep_overrides else ("peak_overrides",))
    commit(ctx, ops, path, "epcraft sample-band-detect")
    print("[i] 样品带刻度：%d 条%s" % (len(want),
          "（--reset-peaks 清了%s的 override）" % ("全部道" if reset_all else "道 %s " % "、".join(
              str(v) for v in sorted(reset_lanes)) if reset_lanes else " 0 道") if reset_lanes or reset_all else ""))
    return 0
