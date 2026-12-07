#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Figure 与 Profiles 两块画板、整份文档的生成，以及 sync 的增量计划（spec §4、§7、§9）。

一份「目标」描述，两个写入口：
    targets()        模型 + 报告 + 当前标签文字 → 全部 agent 管的对象的规格（spec dict 列表）+ 画板矩形
    build_document() render：新文档，Workbench（用户改的线）+ targets() 的全部对象，一次写成
    plan_sync()      sync：活文档（document.json）+ 新模型 → 最少的操作列表（ops）
    apply_ops_json() 把 ops 落到文档 JSON 上（tests 用来验 plan_sync；离线也能用）
V7 再把同一套 ops 翻成控制口命令。render 与 sync 因此不会各算各的。

所有权（spec §4.4，plan_sync 的硬规则）：
    标签（labels 层里 `label lane n` / `label band <MW>`）：agent 只动位置、改名、新建、删除，
        **从不写文字与样式**（文字、字体、字号、颜色归用户）；labels 层里别的名字的对象一律不碰；
    analysis / sample bands / profiles 三层：每次整层重建（sample bands 的 override 在 plan_sync 之前读，
        这里只负责把最终的刻度列表 peak n.k 写回去）；
    gel 层：Figure 上的 `gel seg k`（剪切组）由 agent 管；Workbench 那张 `gel` 图不动；
    Workbench 的线（lanes / trimmed / window / marker bands）归用户，agent 只给 trimmed 里的 trim 标记换灰色、
        lanes 里的分隔线换回青色；
    ep-meta：每次改写。

坐标：pt，y 向下。Workbench 画板在 (0, 0) 起，Figure 画板在它**下面**（这样 Figure 变宽变高不会压到
Workbench），Profiles 在 Workbench 右边，Crop 在 Workbench 左边。画板顺序固定：0 = Figure（导出 fig.png
的那块）、1 = Workbench、2 = Profiles、3 = Crop（照片 + 裁切框；旧文档没有）。
"""
import copy
import json

from ..gel import crop as crop_geom
from ..gel import lane_mapping
from ..gel import profiles
from ..gel import warp
from ..vc import file as vc_file
from ..workflow import layout as wlayout
from . import workbench
from ..gel.lanes import layout as strips_layout, strips as lane_strips
from ..gfx.text_layout import CAP as TEXT_CAP, box_offsets, anchor_for, pick_font, text_extent, window_deg


PT = vc_file.PT_PER_CM
MARGIN_MIN_CM = 0.43     # 页面最小留白（旧口径 margin_frac 0.05 × 胶面长边 8.6 cm）
PAD_CM = 0.17            # 文字越界之外再留的白（旧口径 margin × 0.4）
SPLICE_GAP_CM = 0.15     # 不连续的保留段之间留白（拼缝披露，gel-prior §6b；与 --splice-gap-cm 默认一致）
LANE_SIZE, LANE_GAP_PT = 8.0, 4.0
MARKER_SIZE, MARKER_GAP_PT = 8.0, 4.0
# 标签的默认角度（度，逆时针）：泳道名默认 90°（从下往上读，与 text_layout / vc.file 的约定一致），
# 分子量标签（label band <MW>）留在水平 0°。显式 0.0 是合法值，读取时必须用 `is not None` 判断。
DEFAULT_LANE_LABEL_ANGLE = 90.0
DEFAULT_MARKER_LABEL_ANGLE = 0.0
CAP = TEXT_CAP           # Arial 大写字高 / 字号（text_layout.CAP 的别名，测试与排字用）
BOARD_GAP = wlayout.BOARD_GAP   # 画板之间的间隔（pt，与 layout.BOARD_GAP 统一为 36.0）
GREY = (0.6, 0.6, 0.6)
CROP_RGB, CROP_W = (0.0, 0.75, 0.25), 0.75   # Crop 画板上的裁切框：绿、0.75 pt
UNNAMED = "?"            # 新泳道（用户加的线）的占位名：agent 去问名字；读回时仍算「没有名字」

# Profiles 两种版式（V-D3，待用户选）：
#   stack  每道一行横向曲线，横轴 = 胶上的 y（上方标 MW 刻度），行高 ROW_PT
#   strips 每道一条竖向曲线，与胶同比例（纵轴就是胶上的 y），按泳道顺序并排
PROFILE_LAYOUT = "stack"
ROW_PT, PLOT_W_PT, LABEL_W_PT = 34.0, 320.0, 46.0
STRIP_W_PT = 30.0

_MEASURE = {}


def measure(text, size_pt):
    """文字框宽高（pt）：magick 在 100 pt 下量一次再按字号缩放（与 scene 的 ink box 同一来源）。"""
    key = text
    if key not in _MEASURE:
        _MEASURE[key] = text_extent(pick_font(), 100, text) if text else (0, 0)
    w, h = _MEASURE[key]
    return w * size_pt / 100.0, h * size_pt / 100.0


# ---------------------------------------------------------------- 目标

def trans_meta(model):
    """模型 → 03 - Transformation 几何元数据：(y_top, y_bot, x_intervals, w_out_cm, h_out_cm, warped_lanes)。

    新模式（ep-meta.lane_mapping 存在，spec `nonuniform-lane-rectification.md` §3）：目标帧的
    y 上下界就是 K 个**物理**目标高度的首末值，不再由源锚点 y 的中位数推出；每条道纵向比例
    都可能不是 1:1，所以每条道都要 2D 像素拉直（warped = 全部道）。旧工程（字段不存在）走原口径。
    """
    lanes = model["lanes"]
    seps = warp.separators_of(lanes)
    mapping = lane_mapping.mapping_of(model.get("meta") or {})
    if mapping is not None:
        rows = mapping["target_y_cm"]
        y_top, y_bot = rows[0], rows[-1]
        warped = list(range(1, len(lanes) + 1))
    else:
        y_top, y_bot = warp.global_span(seps)
        warped = [i for i, ln in enumerate(lanes, 1) if warp.is_warped(ln)]
    x_ints = warp.lane_x_intervals(lanes)
    w_out = sum(xb - xa for xa, xb in x_ints)
    return y_top, y_bot, x_ints, w_out, y_bot, warped


def gel_plan(model, out_px_per_cm):
    """模型 + 实际输出分辨率 → 目标行拉直计划（新模式）；旧工程 → None。

    渲染（warp.rectify_plan_rgb）与剖面面积因子（warp.plan_area_factors）都必须用**同一张**
    计划：输出栅格的 out_h 由 lane_mapping.check_output_grid 按标称分辨率定（spec §3.1），
    计划里的 ppc_x / ppc_y 才是实际比例 —— 两个消费者各算一遍就会在 1 px 上错开。
    """
    meta = model.get("meta") or {}
    if not lane_mapping.has_mapping(meta):
        return None
    mapping = lane_mapping.mapping_of(meta)
    seps = warp.separators_of(model["lanes"])
    ppc = float(out_px_per_cm)
    out_h, _ppc_y = lane_mapping.check_output_grid(mapping["target_y_cm"], ppc)
    return warp.target_rows_plan(seps, mapping["target_y_cm"], ppc,
                                 out_height_px=out_h,
                                 gel_width_cm=model["gel"]["width_cm"])


def gel_mapping_record(model, png, out_w, out_h):
    """Version fields for a transformed raster built at the source's nominal density."""
    mapping = lane_mapping.mapping_of(model["meta"])
    if mapping is None:
        return {}
    gel = model["gel"]
    width, _ = vc_file.png_size(png)
    version = lane_mapping.mapping_version(
        mapping, warp.separators_of(model["lanes"]), photo_sha1=vc_file.blob_key(png),
        gel_width_cm=gel["width_cm"], gel_height_cm=gel["height_cm"],
        out_w_px=out_w, out_h_px=out_h, out_px_per_cm=width / gel["width_cm"],
    )
    return {"mapping_version": version, "anchor_count": mapping["anchor_count"],
            "target_y_cm": mapping["target_y_cm"]}


def trans_frame(w_out_cm, h_out_cm, x0=0.0, y0=0.0):
    """03 - Transformation 画板矩形与 transformed gel 左上角（pt）。"""
    m = workbench.MARGIN_CM * PT
    return {
        "artboard": (x0, y0, w_out_cm * PT + 2 * m, h_out_cm * PT + 2 * m),
        "gel_x": x0 + m,
        "gel_y": y0 + m,
    }


def rectify_gel(png, model, out_px_per_cm=None):
    """02 - Lanes 原胶图 + 模型 → 整胶分段单应拉直后的确定性 PNG 字节、(w, h) 与 blob_key。

    新模式走 warp.target_rows_plan / rectify_plan_rgb（目标行是物理高度，片按锚点序号配对）；
    旧工程仍然走原来的 rectify_gel_rgb —— 那条路径逐字节不变（spec §1）。
    """
    w, h, rgb = profiles.gel_rgb(png)
    ppc = w / float(model["gel"]["width_cm"])
    out_ppc = ppc if out_px_per_cm is None else float(out_px_per_cm)
    plan = gel_plan(model, out_ppc)
    if plan is None:
        out_w, out_h, rgba = warp.rectify_gel_rgb(
            rgb, w, h, ppc, model["lanes"], out_ppc, float(model["gel"]["height_cm"]))
    else:
        out_w, out_h, rgba = warp.rectify_plan_rgb(rgb, w, h, ppc, plan)
    t_png = warp.rgba_to_png(rgba, out_w, out_h)
    return t_png, (out_w, out_h), vc_file.blob_key(t_png)


def trans_specs(x_ints, tx, ty):
    """03 - Transformation 上的 analysis 泳道号标注（t-tag n）。"""
    return [{"kind": "text", "layer": "analysis", "name": "t-tag %d" % i, "text": str(i),
             "size": 6.0, "x": tx + ((xa + xb) / 2.0) * PT, "y": ty - 4,
             "justify": "Center", "rgb": (0.35, 0.35, 0.35)}
            for i, (xa, xb) in enumerate(x_ints, 1)]


def _trans_from_doc(document, model):
    """从文档读取 03 - Transformation 的 transformed gel 状态；没有则返回 None。"""
    t_img = vc_file.transformed_gel_node(document)
    if t_img is None:
        return None
    ab = wlayout.board_rect(document, "Transformation")
    y_top, y_bot, x_ints, w_out, h_out, warped = trans_meta(model)
    xf = t_img["kind"]["xf"]
    return {
        "key": t_img["kind"]["key"],
        "px": (int(t_img["kind"]["width"]), int(t_img["kind"]["height"])),
        "out_size_cm": (w_out, h_out),
        "ref_span_cm": (y_top, y_bot),
        "x_intervals": x_ints,
        "warped_lanes": warped,
        "gel_x": float(xf[4]),
        "gel_y": float(xf[5]),
        "artboard": ab,
        # 目标行模式的宽高各自取整，贴图要分横纵两个比例；旧路径只用一个等比（字节不变）
        "target_rows": _target_rows_mode(model),
    }


def _rectify_strip(png, model, lane_nos, out_px_per_cm):
    """旧单段兜底（仅当无 03 - Transformation 且调用方未传 trans 时）。"""
    w, h, rgb = profiles.gel_rgb(png)
    ppc = w / float(model["gel"]["width_cm"])
    H = float(model["gel"]["height_cm"])
    parts = [warp.rectify_lane_rgb(rgb, w, h, ppc, model["lanes"][k - 1], out_px_per_cm, H)
             for k in lane_nos]
    out_h = max(p[1] for p in parts)
    out_w = sum(p[0] for p in parts)
    buf = bytearray(out_w * out_h * 4)
    x0 = 0
    for pw, _ph, rgba in parts:
        for y in range(out_h):
            off = (y * pw) * 4
            dst = (y * out_w + x0) * 4
            buf[dst:dst + pw * 4] = rgba[off:off + pw * 4]
        x0 += pw
    return warp.rgba_to_png(bytes(buf), out_w, out_h), out_w, out_h


def _target_rows_mode(model):
    """是否目标行模式（spec §1）：ep-meta.lane_mapping 存在且合法；旧工程 → False。"""
    return lane_mapping.mapping_of(model.get("meta") or {}) is not None


def gel_image_scale(trans):
    """03 - Transformation 的贴图比例 → (s_t, s_t_y)；横纵比例相同时 s_t_y = None（旧行为）。

    目标行模式的出图宽高**各自取整**：实际 ppc_x = out_w / W_out、ppc_y = out_h / H_out 可以差
    不到 1 px。显示时若只用等比 s_t = W_out·PT / px_x，图高 px_y·s_t 与剪切框高 H_out·PT 会差
    一个分数像素，底边漏一条白缝 —— 所以纵向单独给一个比例（旧规格不带这个字段，行为不变）。
    """
    W_out, H_out = trans["out_size_cm"]
    px_x, px_y = int(trans["px"][0]), int(trans["px"][1])
    s_t = W_out * PT / float(px_x)
    if not trans.get("target_rows") or not px_y:
        return s_t, None                  # 旧路径：等比，和原来逐字节一致
    s_t_y = H_out * PT / float(px_y)
    return s_t, (s_t_y if abs(s_t_y - s_t) > 1e-12 else None)


def targets(model, report, gel_key, gel_px, wb, labels=None, layout=None, measure_fn=None,
            png=None, trans=None, board_sizes=None):
    """→ {"artboards": {五块画板名: rect}, "specs": [对象规格…]}。

    trans = 03 - Transformation 状态（由 build_document / plan_sync 传入）；存在时 Figure 直接矩形
    剪切 transformed gel（`gel seg k` 为简单矩形 clip，不再做二次拉直或四点梯形剪切），
    `analysis` 的 `t-tag n` 与 `sample bands` 的 `peak n.k` 也落在 03 - Transformation 上。
    """
    measure_fn = measure_fn or measure
    layout = layout or PROFILE_LAYOUT
    labels = labels or {}
    specs = []
    W, H = model["gel"]["width_cm"], model["gel"]["height_cm"]
    lanes = model["lanes"]
    kept = [i for i, ln in enumerate(lanes, 1) if not ln["trimmed"]]
    if not kept:
        raise workbench.WorkbenchError("所有泳道都在 trimmed 里 —— Figure 上至少要留一条")

    if trans is not None:
        x_ints = trans["x_intervals"]
        W_out, H_fig = trans["out_size_cm"]
        cs_fig = [(xa + xb) / 2.0 for xa, xb in x_ints]
        edges_top = [xa for xa, _xb in x_ints] + ([x_ints[-1][1]] if x_ints else [])
        segs, gel_w_cm = strips_layout(
            lane_strips(kept, cs_fig, W_out, edges_cm=edges_top), SPLICE_GAP_CM)
        cs = workbench.centres(model)
    else:
        slanted = any(workbench.lane_is_quad(ln) for ln in lanes)
        H_fig = H
        cs = workbench.centres(model)
        cs_fig = cs
        cb = workbench.centres(model, H) if slanted else None
        edges_top, edges_bottom = _lane_edges_cm(model, H if slanted else None)
        segs, gel_w_cm = strips_layout(
            lane_strips(kept, cs, W, cb, edges_cm=edges_top, edges_bottom_cm=edges_bottom),
            SPLICE_GAP_CM)

    def fig_x_cm(lane):
        x = cs_fig[lane - 1]
        for sg in segs:
            if lane in sg["lanes"]:
                return sg["dst_x0_cm"] + (x - sg["src_x0_cm"])
        return None

    meta = model["meta"]
    names = meta.get("lane_names") or []
    defaults = meta.get("label_angle") or {}
    # 显式 0.0 是合法角度，不能被 `or` 当成「没设」；只在键缺失/为 None 时用默认值
    lane_default = defaults.get("lane")
    lane_default = float(DEFAULT_LANE_LABEL_ANGLE if lane_default is None else lane_default)
    marker_default = defaults.get("marker")
    marker_default = float(DEFAULT_MARKER_LABEL_ANGLE if marker_default is None else marker_default)
    lane_angles = meta.get("lane_angles") or []
    ml = model["marker_lane"]
    lane_items = []                                      # {name, text, size, angle, x_cm, box}
    for i in kept:
        nm = "label lane %d" % i
        cur = labels.get(nm)
        if cur is not None and cur["text"] == "":
            continue                                     # 被显式清空的标签 = 没有名字（sync 顺手删掉空对象）
        if cur is not None:
            text, size = cur["text"], cur["size"]
        else:
            default = names[i - 1] if i - 1 < len(names) else None
            if default == "":
                continue                                 # 空道：不写名字（与 lanes.json 的 "" 同义）
            if default is None and i == ml:
                # Marker 道默认不标泳道名：用户显式起名（或文档里已有该标签）才画，否则连 "?" 都不出
                continue
            text, size = (UNNAMED if default is None else default), LANE_SIZE
        # ep-meta 用 None 表示「这条泳道没有单独的角度，跟全局」；0 是显式角度，不能当成空值
        stored_angle = lane_angles[i - 1] if i - 1 < len(lane_angles) else None
        fallback = lane_default if stored_angle is None else stored_angle
        angle = _label_angle(cur, fallback)
        lane_items.append({"name": nm, "text": text, "size": size, "angle": angle, "x_cm": fig_x_cm(i),
                           "justify": "Center",
                           "box": box_offsets(measure_fn(text, size)[0], size, angle, "Center")})

    marker_items = []                                    # {name, text, size, angle, y_cm, rgb}
    if ml is not None and 1 <= ml <= len(lanes) and not lanes[ml - 1]["trimmed"]:
        by_mw = {b["mw"]: b["y_cm"] for b in model["bands"]}
        for e in meta.get("marker_labels") or []:
            active_mws = [m for m in e["mws"] if m in by_mw]
            ys = [by_mw[m] for m in active_mws]
            if not ys:
                continue                                 # 这条标签的带线全被删了 → 标签也不要
            mw_text = "/".join("%g" % m for m in active_mws)
            nm = "label band %s" % mw_text
            cur = labels.get(nm)
            default_text = e["text"] if active_mws == e["mws"] else mw_text + " kD"
            text, size = (cur["text"], cur["size"]) if cur is not None else (default_text, MARKER_SIZE)
            stored_angle = e.get("angle")                        # None = 跟全局 marker 角度
            marker_items.append({"name": nm, "text": text, "size": size,
                                 "angle": _label_angle(cur, marker_default if stored_angle is None
                                                       else stored_angle),
                                 "y_cm": sum(ys) / len(ys), "rgb": _hex_rgb(e.get("color"))})
        # 用户改名（band 35 → band 36）或新画的 band 线：配置里没有对应标签 → 给它一个默认的 "<MW> kD"，
        # 否则它照样参与标定、Figure 上却没有字（spec §2.6：改名就是改值）。
        covered = {m for e in meta.get("marker_labels") or [] for m in e["mws"]}
        for b in model["bands"]:
            if b["mw"] in covered:
                continue
            nm = "label band %g" % b["mw"]
            cur = labels.get(nm)
            text, size = (cur["text"], cur["size"]) if cur is not None else ("%g kD" % b["mw"], MARKER_SIZE)
            marker_items.append({"name": nm, "text": text, "size": size,
                                 "angle": _label_angle(cur, marker_default),
                                 "y_cm": b["y_cm"], "rgb": (0.0, 0.0, 0.0)})
        marker_items.sort(key=lambda it: it["y_cm"])      # spread 要按 y 排好的顺序
    left_side = (fig_x_cm(ml) or 0.0) < gel_w_cm / 2.0 if marker_items else True
    justify = "Right" if left_side else "Left"
    for it in marker_items:
        # 已有的标签按它**自己的**对齐量框（对齐归用户，sync 不改）：marker 泳道换到胶的另一侧时
        # （edit --marker-lane、拖 band 线），旧的左对齐标签按右对齐摆会整个压到胶上
        cur = labels.get(it["name"])
        own = (cur or {}).get("justify")
        it["justify"] = own if own in ("Left", "Center", "Right") else justify
        it["box"] = box_offsets(measure_fn(it["text"], it["size"])[0], it["size"], it["angle"], it["justify"])

    # ---- 标签落位：按**墨迹框**摆，角度只改框的形状；页边距也从框算
    def overflow(box, ax, ay):
        """框（相对锚点的 pt 偏移）放在胶面坐标系里 → 四边越界量（cm，0 = 没越界）。"""
        x0, y0 = (ax + box[0]) / PT, (ay + box[1]) / PT
        x1, y1 = (ax + box[2]) / PT, (ay + box[3]) / PT
        return max(0.0, -x0), max(0.0, x1 - gel_w_cm), max(0.0, -y0), max(0.0, y1 - H_fig)

    need = {"left": 0.0, "right": 0.0, "top": 0.0, "bottom": 0.0}

    def grow(ax, ay, box):
        l, r, t, b = overflow(box, ax, ay)
        need["left"], need["right"] = max(need["left"], l), max(need["right"], r)
        need["top"], need["bottom"] = max(need["top"], t), max(need["bottom"], b)

    for it in lane_items:                                # 泳道名：框的下边离胶顶 LANE_GAP，左右居中在泳道上
        ax, ay = anchor_for(it["box"], centre_x=it["x_cm"] * PT, bottom=-LANE_GAP_PT)
        it["anchor_cm"] = (ax / PT, ay / PT)
        grow(ax, ay, it["box"])
    ys_pt = spread([it["y_cm"] * PT for it in marker_items],
                   [it["box"][3] - it["box"][1] for it in marker_items])   # 挨得近的带：上下让开、保持顺序
    for it, yc in zip(marker_items, ys_pt):              # marker 标签：框的竖直中心对准带，内侧边离胶 MARKER_GAP
        inner = -MARKER_GAP_PT if left_side else gel_w_cm * PT + MARKER_GAP_PT
        ax, ay = anchor_for(it["box"], centre_y=yc, inner=inner, side="left" if left_side else "right")
        it["anchor_cm"] = (ax / PT, ay / PT)
        grow(ax, ay, it["box"])
    mg = {k: max(MARGIN_MIN_CM, v + PAD_CM) if v > 0 else MARGIN_MIN_CM for k, v in need.items()}
    fig_wh = ((gel_w_cm + mg["left"] + mg["right"]) * PT, (H_fig + mg["top"] + mg["bottom"]) * PT)
    sizes = dict(board_sizes or {})
    sizes.setdefault("Crop", wlayout.DEFAULT_SIZE)
    sizes["Lanes"] = wb["artboard"][2:]
    if trans is not None:
        sizes["Transformation"] = trans["artboard"][2:]
    else:
        sizes.setdefault("Transformation", wlayout.DEFAULT_SIZE)
    sizes["Figure"] = fig_wh
    _prof_fn = _profiles_stack if layout == "stack" else _profiles_strips
    _p_specs0, prof_wh = _prof_fn(model, report, 0.0, 0.0, measure_fn)
    sizes["Profiles"] = prof_wh
    rects = wlayout.layout_rects(sizes)
    fx0, fy0 = rects["Figure"][:2]
    px0, py0 = rects["Profiles"][:2]
    gx, gy = fx0 + mg["left"] * PT, fy0 + mg["top"] * PT       # Figure 上胶面左上角

    if trans is not None:
        W_out, H_out = trans["out_size_cm"]
        s_t, s_t_y = gel_image_scale(trans)
        for k, sg in enumerate(segs, 1):
            x = gx + sg["dst_x0_cm"] * PT
            t0, t1 = sg["src_x0_cm"], sg["src_x1_cm"]
            wcm = t1 - t0
            sp = {"kind": "clip", "layer": "gel", "name": "gel seg %d" % k,
                  "rect": (x, gy, wcm * PT, H_out * PT),
                  "image": (x - t0 * PT, gy, s_t),
                  "key": trans["key"], "px": tuple(trans["px"])}
            if s_t_y is not None:
                sp["image_scale_y"] = s_t_y
            specs.append(sp)
    else:
        s = W * PT / float(gel_px[0])
        for k, sg in enumerate(segs, 1):
            x = gx + sg["dst_x0_cm"] * PT
            t0, t1 = sg["src_x0_cm"], sg["src_x1_cm"]
            b0, b1 = sg.get("src_x0_bottom_cm", t0), sg.get("src_x1_bottom_cm", t1)
            wcm = t1 - t0
            run = list(sg["lanes"])
            warped_run = any(workbench.lane_is_warped(lanes[k2 - 1]) for k2 in run)
            if warped_run:
                if png is None:
                    raise ValueError("Figure 段 %d 含曲边 / 斜边泳道（%s），但没把胶面图字节传进来 —— "
                                     "拉直后的段图没法生成" % (k, run))
                seg_png, seg_w, seg_h = _rectify_strip(png, model, run, gel_px[0] / float(W))
                specs.append({"kind": "clip_image", "layer": "gel", "name": "gel seg %d" % k,
                              "rect": (x, gy, seg_w / (gel_px[0] / float(W)) * PT, H * PT),
                              "png": seg_png, "px": (seg_w, seg_h),
                              "key": vc_file.blob_key(seg_png)})
                continue
            sp = {"kind": "clip", "layer": "gel", "name": "gel seg %d" % k,
                  "rect": (x, gy, wcm * PT, H * PT), "image": (x - t0 * PT, gy, s), "key": gel_key,
                  "px": tuple(gel_px)}
            if abs(b0 - t0) > 1e-9 or abs(b1 - t1) > 1e-9:    # 梯形：真四边形（上宽 ≠ 下宽）
                sp["quad"] = [(x, gy), (x + (t1 - t0) * PT, gy),
                              (x + (b1 - t0) * PT, gy + H * PT), (x + (b0 - t0) * PT, gy + H * PT)]
            specs.append(sp)
    for it in lane_items:
        specs.append({"kind": "text", "layer": "labels", "name": it["name"], "text": it["text"],
                      "size": it["size"], "angle": it["angle"], "justify": it["justify"], "rgb": (0, 0, 0),
                      "x": gx + it["anchor_cm"][0] * PT, "y": gy + it["anchor_cm"][1] * PT})
    for it in marker_items:
        specs.append({"kind": "text", "layer": "labels", "name": it["name"], "text": it["text"],
                      "size": it["size"], "angle": it["angle"], "justify": it["justify"], "rgb": it["rgb"],
                      "x": gx + it["anchor_cm"][0] * PT, "y": gy + it["anchor_cm"][1] * PT})

    # ---- 02 - Lanes 与 03 - Transformation 的分析层与 sample bands
    wgx, wgy = wb["gel_x"], wb["gel_y"]
    for i, c in enumerate(cs, 1):
        specs.append({"kind": "text", "layer": "analysis", "name": "tag %d" % i, "text": str(i), "size": 6.0,
                      "x": wgx + c * PT, "y": wgy - 4, "justify": "Center", "rgb": (0.35, 0.35, 0.35)})
    specs.extend(workbench.edge_specs(model, wgx, wgy))      # 每道每个锚点的参考线（02 - Lanes）
    if trans is not None:
        tx, ty = trans["gel_x"], trans["gel_y"]
        specs.extend(trans_specs(trans["x_intervals"], tx, ty))
        bx0, by0 = tx, ty
        centre_for = lambda ln_no, _y: cs_fig[ln_no - 1]
    else:
        bx0, by0 = wgx, wgy
        centre_for = lambda ln_no, y_cm: workbench.lane_centre_at(lanes[ln_no - 1], y_cm, H)
    for ln in report["lanes"]:
        if ln["marker"]:
            continue
        for k, b in enumerate(sorted(ln["bands"], key=lambda x: x["y_cm"]), 1):   # k = 道内自上而下
            y = by0 + b["y_cm"] * PT
            c = centre_for(ln["lane"], b["y_cm"])
            specs.append({"kind": "line", "layer": "sample bands", "name": "peak %d.%d" % (ln["lane"], k),
                          "a": (bx0 + (c - 0.08) * PT, y), "b": (bx0 + (c + 0.08) * PT, y),
                          "rgb": (0.1, 0.6, 0.1), "width": 0.5})

    # ---- Profiles
    prof_specs, _ = _prof_fn(model, report, px0, py0, measure_fn)
    specs += prof_specs
    return {"artboards": rects, "specs": specs}


def _lane_edges_cm(model, height_cm=None):
    """模型的 n+1 条分隔线 → (胶顶那行的 x 列表, 胶底那行的 x 列表或 None)。

    梯形泳道（哪怕四个端点相等）都要给胶底那一行的 x：于是零斜度的梯形与纯矩形算出来的段
    边界一致（b0 == t0、b1 == t1 → 剪切还是矩形，文档逐字节相同）。height_cm=None = 当矩形
    泳道处理，只给胶顶那一行（旧行为）。
    """
    H = height_cm if height_cm is not None else model["gel"]["height_cm"]
    edges = workbench.lane_edges(model, 0.0, H, H)
    top = [float(a) for a, _b in edges]
    bottom = [float(b) for _a, b in edges] if height_cm is not None else None
    return top, bottom


def full_scale(ln, report):
    """一条曲线的满幅（灰度级）= max(曲线最高点, 本胶最强样品道的 1/4, 10 × 该道噪声)。

    只按各道自己的最高点缩放时，空道的背景纹理（~3 灰度级）会被放大成满幅、看着像一排带
    （IMG_1496 的 2/3/7/8 道）；全胶统一刻度又会把淡带（3–4 级）压成一条线。折中：每道至少按
    最强样品道的 1/4 画 —— 空道落在底部，淡带（IMG_1496 第 5 道 11 级）仍然顶到半幅以上。
    marker 道照自己的最高点画。满幅值写在曲线旁边。"""
    peak = max(ln["profile"]["ink"] + [0.0])
    if ln["marker"]:
        return max(peak, 1.0)
    strongest = max([max(o["profile"]["ink"] + [0.0]) for o in report["lanes"] if not o["marker"]] + [0.0])
    return max(peak, 0.25 * strongest, 10.0 * ln.get("noise", 0.0), 1.0)


def _profiles_stack(model, report, x0, y0, measure_fn):
    """每道一行：横轴 = 积分窗内的 y（cm → PLOT_W_PT），曲线 = ink（每道各自满幅，右侧注明满幅灰度级）。"""
    specs = []
    top, bot = report["window"]["top_cm"], report["window"]["bottom_cm"]
    X = lambda y: x0 + LABEL_W_PT + (y - top) / max(1e-9, bot - top) * PLOT_W_PT
    head = 22.0
    cal = report["calibration"]
    xs = spread([X(y) for y, _m in cal["points"]], [measure_fn("%g" % mw, 5.0)[0] for _y, mw in cal["points"]])
    for (y, mw), xl in zip(cal["points"], xs):                       # MW 刻度（来自 band 线），字横向让开
        specs.append({"kind": "line", "layer": "profiles", "name": "axis tick", "a": (X(y), y0 + head - 4),
                      "b": (X(y), y0 + head + ROW_PT * len(report["lanes"])), "rgb": (0.85, 0.85, 0.85), "width": 0.3})
        specs.append({"kind": "text", "layer": "profiles", "name": "axis mw", "text": "%g" % mw, "size": 5.0,
                      "x": xl, "y": y0 + head - 6, "justify": "Center", "rgb": (0.4, 0.4, 0.4)})
    for r, ln in enumerate(report["lanes"]):
        base = y0 + head + ROW_PT * (r + 1) - 4
        ink = ln["profile"]["ink"]
        peak = full_scale(ln, report)
        pts = [(X(y), base - max(0.0, v) / peak * (ROW_PT - 8)) for y, v in zip(ln["profile"]["y_cm"], ink)]
        rgb = (0.75, 0.0, 0.45) if ln["marker"] else GREY if ln["trimmed"] else (0.1, 0.3, 0.8)
        if len(pts) >= 2:
            specs.append({"kind": "polyline", "layer": "profiles", "name": "curve %d" % ln["lane"],
                          "points": _thin(pts), "rgb": rgb, "width": 0.6})
        specs.append({"kind": "text", "layer": "profiles", "name": "caption %d" % ln["lane"],
                      "text": "%d %s" % (ln["lane"], ln["label"] or ""), "size": 6.0,
                      "x": x0 + 2, "y": base - 2, "justify": "Left", "rgb": (0, 0, 0)})
        specs.append({"kind": "text", "layer": "profiles", "name": "scale %d" % ln["lane"],
                      "text": "%.0f" % peak, "size": 4.5, "x": X(bot) + 3, "y": base - (ROW_PT - 8),
                      "justify": "Left", "rgb": (0.5, 0.5, 0.5)})
        for b in ln["bands"]:
            specs.append({"kind": "text", "layer": "profiles", "name": "band %d" % ln["lane"],
                          "text": "-" if b["mw_kda"] is None else "%.0f%s" % (b["mw_kda"], "*" if b["extrapolated"] else ""),
                          "size": 4.5, "x": X(b["y_cm"]), "y": base - (ROW_PT - 8) - 1, "justify": "Center",
                          "rgb": rgb})
    return specs, (LABEL_W_PT + PLOT_W_PT + 30.0, head + ROW_PT * len(report["lanes"]) + 10.0)


def _profiles_strips(model, report, x0, y0, measure_fn):
    """每道一条竖向曲线，纵轴与胶同比例（1 cm = 1 cm），曲线向右 = ink 越大；左边一列 MW 刻度。"""
    specs = []
    head, axis_w = 22.0, 30.0
    Y = lambda ycm: y0 + head + ycm * PT
    H = model["gel"]["height_cm"]
    n = len(report["lanes"])
    pts_ = report["calibration"]["points"]
    ys = spread([Y(y) for y, _m in pts_], [CAP * 5.0] * len(pts_))
    for (y, mw), yl in zip(pts_, ys):
        specs.append({"kind": "line", "layer": "profiles", "name": "axis tick", "a": (x0 + axis_w - 4, Y(y)),
                      "b": (x0 + axis_w + STRIP_W_PT * n, Y(y)), "rgb": (0.85, 0.85, 0.85), "width": 0.3})
        specs.append({"kind": "text", "layer": "profiles", "name": "axis mw", "text": "%g" % mw, "size": 5.0,
                      "x": x0 + axis_w - 6, "y": yl + CAP * 5.0 / 2.0, "justify": "Right", "rgb": (0.4, 0.4, 0.4)})
    for r, ln in enumerate(report["lanes"]):
        left = x0 + axis_w + STRIP_W_PT * r
        ink = ln["profile"]["ink"]
        peak = full_scale(ln, report)
        pts = [(left + 2 + max(0.0, v) / peak * (STRIP_W_PT - 6), Y(y)) for y, v in zip(ln["profile"]["y_cm"], ink)]
        rgb = (0.75, 0.0, 0.45) if ln["marker"] else GREY if ln["trimmed"] else (0.1, 0.3, 0.8)
        if len(pts) >= 2:
            specs.append({"kind": "polyline", "layer": "profiles", "name": "curve %d" % ln["lane"],
                          "points": _thin(pts), "rgb": rgb, "width": 0.6})
        specs.append({"kind": "text", "layer": "profiles", "name": "caption %d" % ln["lane"],
                      "text": str(ln["lane"]), "size": 6.0, "x": left + STRIP_W_PT / 2, "y": y0 + head - 6,
                      "justify": "Center", "rgb": (0, 0, 0)})
        for b in ln["bands"]:
            specs.append({"kind": "line", "layer": "profiles", "name": "band %d" % ln["lane"],
                          "a": (left + 1, Y(b["y_cm"])), "b": (left + STRIP_W_PT - 2, Y(b["y_cm"])),
                          "rgb": rgb, "width": 0.3})
    return specs, (axis_w + STRIP_W_PT * n + 10.0, head + H * PT + 10.0)


def spread(targets, sizes, gap=1.0):
    """一维排字：把中心 targets（已按顺序）挪成互不重叠（相邻中心距 ≥ 两者半尺寸之和 + gap），
    保持顺序、总位移平方最小（相邻违例的合并成簇，簇整体放在其成员目标的均值上）。→ 新中心。"""
    if not targets:
        return []
    off = [0.0]
    for a, b in zip(sizes, sizes[1:]):
        off.append(off[-1] + (a + b) / 2.0 + gap)
    clusters = []                                             # [起, 止, 基准]
    for i, t in enumerate(targets):
        clusters.append([i, i, t - off[i]])
        while len(clusters) > 1:
            a, b = clusters[-2], clusters[-1]
            if a[2] + off[a[1]] + (sizes[a[1]] + sizes[b[0]]) / 2.0 + gap <= b[2] + off[b[0]] + 1e-9:
                break
            lo, hi = a[0], b[1]
            base = sum(targets[k] - off[k] for k in range(lo, hi + 1)) / (hi - lo + 1)
            clusters[-2:] = [[lo, hi, base]]
    out = [0.0] * len(targets)
    for lo, hi, base in clusters:
        for k in range(lo, hi + 1):
            out[k] = base + off[k]
    return out


def _thin(pts, tol=0.15):
    """去掉与前后两点共线（偏差 < tol pt）的中间点：剖面 ~700 点 → 文档小、app 画得快。"""
    if len(pts) <= 2:
        return pts
    out = [pts[0]]
    for i in range(1, len(pts) - 1):
        (ax, ay), (bx, by), (cx, cy) = out[-1], pts[i], pts[i + 1]
        dx, dy = cx - ax, cy - ay
        d = abs(dy * (bx - ax) - dx * (by - ay)) / max(1e-9, (dx * dx + dy * dy) ** 0.5)
        if d >= tol:
            out.append(pts[i])
    out.append(pts[-1])
    return [(round(x, 2), round(y, 2)) for x, y in out]


def _hex_rgb(h):
    if not h:
        return (0.0, 0.0, 0.0)
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))


def _label_angle(cur, fallback):
    """标签的角度：文档里现有的（用户改过的）优先，没有才用配置/上次记下的。"""
    if cur is not None and cur.get("angle") is not None:
        return window_deg(cur["angle"])
    return window_deg(fallback)


# ---------------------------------------------------------------- 规格 → 文档节点

def node(doc, spec):
    """一条规格 → vc_file 节点（id 由 doc 分配）。"""
    k = spec["kind"]
    if k == "text":
        return vc_file.text(doc, spec["name"], spec["x"], spec["y"], spec["text"], size=spec["size"],
                            rgb=spec["rgb"], justify=spec["justify"], angle=spec.get("angle", 0.0))
    if k == "line":
        return vc_file.line(doc, spec["name"], spec["a"], spec["b"], spec["rgb"], spec["width"])
    if k == "polyline":
        return vc_file.polyline(doc, spec["name"], spec["points"], spec["rgb"], spec["width"])
    if k == "clip_image":
        x, y, w, h = spec["rect"]
        key2, pw, ph = vc_file.add_image(doc, spec["png"])
        return vc_file.image(doc, spec["name"], key2, pw, ph, x, y, w / float(spec["px"][0]))
    if k == "clip":
        ix, iy, s = spec["image"]
        img = vc_file.image(doc, "gel", spec["key"], spec["px"][0], spec["px"][1], ix, iy, s)
        sy = spec.get("image_scale_y")
        if sy is not None:
            # vc_file.image 只收等比缩放；目标行模式的纵向比例单独写进 xf[3]
            img["kind"]["xf"][3] = float(sy)
        if spec.get("quad"):
            return vc_file.clip_quad(doc, spec["name"], spec["quad"], img)
        return vc_file.clip(doc, spec["name"], spec["rect"], img)
    raise RuntimeError("未知规格 kind=%r" % k)


def _meta_angles(model, tg):
    """把算好的标签角度写回 model["meta"]（lane_angles / marker_labels[].angle；0 不写）。

    render 与 sync 共用：写出的 ep-meta 因此总和布局一致，刚 render 完的文档第一次 sync = 0 个操作。
    lane_angles 按泳道顺序存（增删泳道时由 plan_sync 先按上一次的泳道匹配重排）。

    None = 这条泳道没有单独的角度、跟全局 `label_angle.lane`；写回时也要保留 None，否则第一次
    render 会把全局角度固化到每条泳道上，之后改全局角度就不再跟着变。0 是显式角度，照常保留
    （全局 ≠ 0 时尤其不能把 0 当成「没设」）。"""
    meta = model["meta"]
    specs = {sp["name"]: sp for sp in tg["specs"] if sp["layer"] == "labels"}
    old = meta.get("lane_angles") or []
    default_lane = (meta.get("label_angle") or {}).get("lane")
    default_lane = float(DEFAULT_LANE_LABEL_ANGLE if default_lane is None else default_lane)
    default_norm = window_deg(default_lane)
    idx = [int(k.split()[-1]) for k in specs if k.startswith("label lane ")]
    n = max(idx + [len(old)])
    final = []
    for j in range(1, n + 1):
        sp = specs.get("label lane %d" % j)
        prev = old[j - 1] if j - 1 < len(old) else None
        if sp is None:                                    # trimmed / 无名道：原样留着槽位
            final.append(None if prev is None else prev)
        elif prev is None and abs(sp["angle"] - default_norm) <= 1e-9:
            final.append(None)                            # 继承全局：继续保持「跟全局」
        else:
            final.append(sp["angle"])
    overridden = any(v is not None and abs(v) > 1e-9 for v in final)
    zero_override = abs(default_norm) > 1e-9 and any(
        v is not None and abs(v) <= 1e-9 for v in final)
    if overridden or zero_override:
        meta["lane_angles"] = final
    else:
        meta.pop("lane_angles", None)
    for e in meta.get("marker_labels") or []:
        sp = specs.get("label band %s" % "/".join("%g" % m for m in e["mws"]))
        if sp is not None:
            if abs(sp["angle"]) > 1e-9:
                e["angle"] = sp["angle"]
            else:
                e.pop("angle", None)


def build_document(model, report, png, title="fig", layout=None, crop=None):
    """render：整份五画板新文档（Crop / Lanes / Transformation / Figure / Profiles，spec §1）。"""
    doc = vc_file.new_doc(title)
    key, w, h = vc_file.add_image(doc, png)
    t_png, (tw_px, th_px), _t_blob = rectify_gel(png, model)
    t_key, tw2, th2 = vc_file.add_image(doc, t_png)
    y_top, y_bot, x_ints, w_out, h_out, warped_lanes = trans_meta(model)

    crop_lo = crop_layout(crop["frame_px"], crop["photo_size"], crop["preview_size"], model["gel"]["width_cm"]) if crop else None
    wb0 = workbench.frame(model, 0.0, 0.0)
    tr0 = trans_frame(w_out, h_out, 0.0, 0.0)
    board_sizes = {
        "Crop": crop_lo["artboard"][2:] if crop_lo else wlayout.DEFAULT_SIZE,
        "Lanes": wb0["artboard"][2:],
        "Transformation": tr0["artboard"][2:],
    }
    pre = wlayout.layout_rects(board_sizes)
    wb = workbench.frame(model, *pre["Lanes"][:2])
    tr_fr = trans_frame(w_out, h_out, *pre["Transformation"][:2])
    trans = {
        "key": t_key,
        "px": (tw2, th2),
        "out_size_cm": (w_out, h_out),
        "ref_span_cm": (y_top, y_bot),
        "x_intervals": x_ints,
        "warped_lanes": warped_lanes,
        "gel_x": tr_fr["gel_x"],
        "gel_y": tr_fr["gel_y"],
        "artboard": tr_fr["artboard"],
        "target_rows": _target_rows_mode(model),
    }
    model = copy.deepcopy(model)
    model["meta"]["transform"] = {
        "ref_span_cm": [round(y_top, 6), round(y_bot, 6)],
        "lane_widths_cm": [round(xb - xa, 6) for xa, xb in x_ints],
        "out_size_cm": [round(w_out, 6), round(h_out, 6)],
        "warped_lanes": list(warped_lanes),
        "blob_key": t_key,
        **gel_mapping_record(model, png, tw_px, th_px),
    }
    tg = targets(model, report, key, (w, h), wb, layout=layout, png=png, trans=trans, board_sizes=board_sizes)
    _meta_angles(model, tg)                              # ep-meta 与标签角度一起写（sync 幂等的前提）
    for nm in wlayout.BOARDS:
        vc_file.add_artboard(doc, nm, *tg["artboards"][nm])
    layers = workbench.make_layers(doc, skip=() if crop else ("photo", "crop"))
    s_t, s_t_y = gel_image_scale(trans)
    t_img = vc_file.image(doc, workbench.TRANSFORMED_NAME, t_key, tw2, th2,
                          tr_fr["gel_x"], tr_fr["gel_y"], s_t)
    if s_t_y is not None:                                 # 目标行模式：横向 / 纵向各自的比例
        t_img["kind"]["xf"][3] = s_t_y
    vc_file.lay_children(layers["transformed"]).append(t_img)
    workbench.add_workbench(doc, layers, model, key, w, h,
                            x0=pre["Lanes"][0], y0=pre["Lanes"][1], tags=False,
                            transformed_origin=(tr_fr["gel_x"], tr_fr["gel_y"]),
                            x_intervals=x_ints)
    for sp in tg["specs"]:
        vc_file.lay_children(layers[sp["layer"]]).append(node(doc, sp))
    if crop:
        _add_crop(doc, layers, model, crop, crop_lo)
    return doc


def _add_crop(doc, layers, model, crop, lo=None):
    """Crop 画板（位于 (0, 0)）：锁定的照片预览 + 绿色裁切框。"""
    jpeg, (Wp, Hp) = crop["jpeg"], crop["preview_size"]
    key, w, h = vc_file.add_image(doc, jpeg, "image/jpeg")
    if (w, h) != (int(Wp), int(Hp)):
        raise RuntimeError("预览 JPEG 是 %dx%d px，crop 规格说 %dx%d" % (w, h, Wp, Hp))
    if lo is None:
        lo = crop_layout(crop["frame_px"], crop["photo_size"], (w, h), model["gel"]["width_cm"])
    sx, _b, _c, sy, X, Y = lo["image_xf"]
    img = vc_file.image(doc, "photo", key, w, h, X, Y, sx)
    img["kind"]["xf"][3] = sy
    vc_file.lay_children(layers["photo"]).append(img)
    vc_file.lay_children(layers["crop"]).append(vc_file.rect(doc, "crop", lo["frame_pt"], CROP_RGB, CROP_W))


def crop_layout(frame_px, size0, preview_size, width_cm, x0=0.0, y0=0.0):
    """crop_geom.layout，但 pt 与**原图** px 严格等比（pt = 原点 + s × 原图 px，横竖同一个 s）。"""
    lo = crop_geom.layout(frame_px, size0, preview_size, width_cm, x0=x0, y0=y0)
    (W0, H0), (Wp, Hp) = size0, preview_size
    s = lo["s"]
    m = crop_geom.MARGIN_CM * PT
    ab = lo["artboard"]
    X, Y = ab[0] + m, ab[1] + m
    return {"artboard": (ab[0], ab[1], ab[2], H0 * s + 2 * m),
            "image_xf": [s * W0 / float(Wp), 0.0, 0.0, s * H0 / float(Hp), X, Y],
            "frame_pt": [[X + s * x, Y + s * y] for x, y in frame_px], "s": s}


# ---------------------------------------------------------------- sync 计划

def wb_frame(document):
    """从文档读 Workbench 画板与胶面位置（与 workbench.frame 同形）。"""
    ab = next(a for a in document["artboards"] if a["name"] == "Lanes")
    r = ab["rect"]
    gx, gy = vc_file.doc_origin(document)
    return {"artboard": (r["x0"], r["y0"], r["x1"] - r["x0"], r["y1"] - r["y0"]),
            "gel_x": gx, "gel_y": gy}


def _foreign_tick_ids(document, model):
    """sample bands 图层里不归 agent 管的顶层对象 → id 集合（spec §4.3 / §7.5）。

    两类：中点落在 marker 道或所有泳道之外的刻度（用户误画，gel_photo 差分忽略并打警告）；
    读不成单条直线的对象（组、文字、多段路径 —— gel_photo 也不认）。plan_sync 整层重建 sample bands
    时不删它们：用户画错的线 / 组不能因为一次 sync 就没了。坐标随 sample_ticks 自动跟随
    transformed gel（03 - Transformation）或回落到 gel（02 - Lanes）。"""
    lay = vc_file.layer_by_name(document, "sample bands")
    if not lay:
        return set()
    transformed = vc_file.transformed_gel_node(document) is not None
    tick_xy = {n["id"]: (x, y) for x, y, n in workbench.sample_ticks(document)}
    out = set()
    for n in vc_file.lay_children(lay):
        if n["id"] not in tick_xy:
            out.add(n["id"])
            continue
        lane = workbench.lane_at(model, *tick_xy[n["id"]], transformed=transformed)
        if lane is None or lane == model.get("marker_lane"):
            out.add(n["id"])
    return out


def plan_sync(document, model, report, layout=None, measure_fn=None, tol=0.01, png=None):
    """活文档 + 用户改过之后读回的新模型 + 新报告 → (ops, 新 meta)。

    ops 只含必要的改动；在一份已经同步过的文档上再跑一次 → 空列表（幂等）。
    """
    ops = workbench.legacy_window_ops(document)      # 旧 window 层（两条横线）先退休，别让它混进比较
    L = {l["name"]: l for l in document["layers"]}
    wb = wb_frame(document)
    gel_img = vc_file.gel_node(document)
    key = gel_img["kind"]["key"]
    px = (gel_img["kind"]["width"], gel_img["kind"]["height"])

    # ---- 标签：旧泳道号 → 新泳道号（名字按从左往右的序号搬：第 i 格 ↔ 第 i 格，不看位置）
    old_meta = model["meta"]
    prev = old_meta.get("prev_centres_cm") or []
    new_c = workbench.centres(model)
    match = workbench.match_lanes(prev, new_c) if prev else list(range(len(new_c)))
    by_name = {}
    for n in vc_file.lay_children(L["labels"]):
        if n.get("name") and n["kind"]["type"] == "text":
            by_name.setdefault(n["name"], n)
    old_names = old_meta.get("lane_names") or []
    old_angles = old_meta.get("lane_angles") or []
    lane_names, lane_angles, labels, keep_ids = [], [], {}, {}
    for j, i in enumerate(match, 1):
        node_ = by_name.get("label lane %d" % (i + 1)) if i is not None else None
        # 没有旧槽位的新泳道继承全局角度（None），不要把 default_lane 固化成每道的显式角度
        lane_angles.append(old_angles[i] if i is not None and i < len(old_angles) else None)
        if node_ is not None:
            info = vc_file.text_info(node_)
            meta_name = old_names[i] if i is not None and i < len(old_names) else None
            if info["text"] == UNNAMED and isinstance(meta_name, str) and meta_name.strip() and meta_name.strip() != UNNAMED:
                # 占位 "?" 不得反向覆盖 ep-meta.lane_names 里已经起好的名字（例如刚跑完 lane-label）
                info = dict(info, text=meta_name.strip())
                lane_names.append(info["text"])
            else:
                lane_names.append(None if info["text"] == UNNAMED else info["text"])   # 占位 "?" = 还没起名
            labels["label lane %d" % j] = info
            keep_ids["label lane %d" % j] = node_
        else:
            lane_names.append(old_names[i] if i is not None and i < len(old_names) else None)
    for nm, n in by_name.items():
        if nm.startswith("label band "):
            labels[nm] = vc_file.text_info(n)
            keep_ids[nm] = n
    board_sizes = {ab["name"]: (ab["rect"]["x1"] - ab["rect"]["x0"], ab["rect"]["y1"] - ab["rect"]["y0"])
                   for ab in document["artboards"]}
    trans = _trans_from_doc(document, model)
    model = copy.deepcopy(model)
    if trans is not None and "transform" not in model["meta"]:
        _mnode, _doc_meta = vc_file.doc_meta(document)
        if _doc_meta and "transform" in _doc_meta:
            model["meta"]["transform"] = copy.deepcopy(_doc_meta["transform"])
        else:
            y_top, y_bot = trans["ref_span_cm"]
            w_out, h_out = trans["out_size_cm"]
            model["meta"]["transform"] = {
                "ref_span_cm": [round(y_top, 6), round(y_bot, 6)],
                "lane_widths_cm": [round(xb - xa, 6) for xa, xb in trans["x_intervals"]],
                "out_size_cm": [round(w_out, 6), round(h_out, 6)],
                "warped_lanes": list(trans["warped_lanes"]),
                "blob_key": trans["key"],
            }
    model["meta"]["lane_names"] = lane_names
    model["meta"]["lane_angles"] = lane_angles
    model["meta"]["prev_centres_cm"] = new_c
    report = dict(report, lanes=[dict(ln, label=lane_names[ln["lane"] - 1]) for ln in report["lanes"]])
    tg = targets(model, report, key, px, wb, labels=labels, layout=layout, measure_fn=measure_fn,
                 png=png, trans=trans, board_sizes=board_sizes)

    # ---- 角度回写进 ep-meta：标签的角度以文档为准（用户在 app 里转过的就记下来），
    #      新建标签下次仍按它；没有标签的泳道（trimmed）保留原来的角度。0 不写（旧文档 sync 后不变）。
    _meta_angles(model, tg)

    # ---- 画板（按名称查找，不硬编码索引；五块画板齐全时按 layout_rects 同步位置）
    by_ab = {ab["name"]: (idx, ab["rect"]) for idx, ab in enumerate(document["artboards"])}
    for nm in ("Lanes", "Transformation", "Figure", "Profiles"):
        if nm not in by_ab:
            continue
        idx, cur = by_ab[nm]
        want_r = tg["artboards"][nm]
        if any(abs(a - b) > tol for a, b in zip((cur["x0"], cur["y0"], cur["x1"] - cur["x0"], cur["y1"] - cur["y0"]), want_r)):
            ops.append({"op": "artboard", "index": idx, "name": nm, "rect": [round(v, 3) for v in want_r]})

    want = {}
    for sp in tg["specs"]:
        want.setdefault(sp["layer"], []).append(sp)

    # ---- 整层重建：analysis、sample bands、profiles（内容不变就不动，保证幂等）
    #      旧文档没有 sample bands 层（刻度还在 analysis 里，名叫 peak <lane>）：先建层，再整层重建 ——
    #      旧刻度随 analysis 的重建一起删掉，新刻度在同一个撤销组里建进新层。override 的读取在 plan_sync
    #      之前（spec §7.5），这里只把最终的刻度列表写回去。
    #      sample bands 里落在 marker 道 / 所有泳道之外的刻度是用户的误画：保留原样，不参与比较也不删。
    foreign = _foreign_tick_ids(document, model)
    if "sample bands" not in L:
        ops.append(dict(workbench.layer_props("sample bands"), op="layer"))
    for lay in ("analysis", "sample bands", "profiles"):
        kids = vc_file.lay_children(L[lay]) if lay in L else []
        keep = foreign if lay == "sample bands" else set()
        cur = [_spec_of(n, lay) for n in kids if n["id"] not in keep]
        if not _same_specs(cur, want.get(lay, []), tol):
            ops += [{"op": "delete", "id": n["id"]} for n in kids if n["id"] not in keep]
            ops += [{"op": "create", "layer": lay, "spec": sp} for sp in want.get(lay, [])]

    # ---- Figure 的胶段
    segs = {n["name"]: n for n in vc_file.lay_children(L["gel"]) if (n.get("name") or "").startswith("gel seg ")}
    for sp in want.get("gel", []):
        cur = segs.pop(sp["name"], None)
        if cur is None:
            ops.append({"op": "create", "layer": "gel", "spec": sp})
            continue
        if sp["kind"] == "clip_image":                    # 拉直段：图片字节或位置 / 尺寸变了就整段重建
            img = next((c for c in cur["kind"].get("children") or []
                        if c["kind"].get("type") == "image"), None)
            node_ = cur if cur["kind"].get("type") == "image" else img
            x_r, y_r, w_r, h_r = sp["rect"]
            same = False
            if node_ is not None and node_["kind"].get("key") == sp["key"]:
                xf = node_["kind"]["xf"]
                same = (abs(xf[0] * node_["kind"]["width"] - w_r) <= tol
                        and abs(xf[3] * node_["kind"]["height"] - h_r) <= tol
                        and abs(xf[4] - x_r) <= tol and abs(xf[5] - y_r) <= tol)
            if not same:
                ops.append({"op": "delete", "id": cur["id"]})
                ops.append({"op": "create", "layer": "gel", "spec": sp})
            continue
        is_clip = cur["kind"].get("type") == "group" and cur["kind"].get("clip")
        rect_node = next((c for c in cur["kind"].get("children") or [] if c["kind"].get("clipping")), None) if is_clip else None
        img_node = next((c for c in cur["kind"].get("children") or [] if c["kind"]["type"] == "image"), None) if is_clip else None
        sy_want = sp.get("image_scale_y", sp["image"][2])
        if not is_clip or rect_node is None or img_node is None \
                or img_node["kind"].get("key") != sp["key"] \
                or abs(img_node["kind"]["xf"][0] - sp["image"][2]) > 1e-4 \
                or abs(img_node["kind"]["xf"][3] - sy_want) > 1e-4:
            ops.append({"op": "delete", "id": cur["id"]})
            ops.append({"op": "create", "layer": "gel", "spec": sp})
            continue
        # 剪切多边形按**四个顶点**比，不比外接框：梯形泳道的上下宽不同，外接框相同也说明不了形状对
        if sp.get("quad"):
            pts = [tuple(p) for p in sp["quad"]]
        else:
            x, y, w, h = sp["rect"]
            pts = [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
        got = [tuple(p["p"]) for p in rect_node["kind"]["path"]["subpaths"][0]["anchors"]]
        if len(got) != len(pts) or any(abs(a[0] - b[0]) > tol or abs(a[1] - b[1]) > tol for a, b in zip(got, pts)):
            ops.append({"op": "reshape", "id": rect_node["id"], "points": [list(p) for p in pts], "closed": True})
        ix, iy, _s = sp["image"]
        dx, dy = ix - img_node["kind"]["xf"][4], iy - img_node["kind"]["xf"][5]
        if abs(dx) > tol or abs(dy) > tol:
            ops.append({"op": "move", "id": img_node["id"], "dx": round(dx, 3), "dy": round(dy, 3)})
    ops += [{"op": "delete", "id": n["id"]} for n in segs.values()]

    # ---- 标签：只动位置 / 改名 / 新建 / 删除
    wanted_labels = {sp["name"]: sp for sp in want.get("labels", [])}
    used = set()
    for nm, sp in wanted_labels.items():
        n = keep_ids.get(nm)
        if n is None:
            ops.append({"op": "create", "layer": "labels", "spec": sp})
            continue
        used.add(n["id"])
        if n.get("name") != nm:
            ops.append({"op": "rename", "id": n["id"], "name": nm})
        if vc_file.text_info(n)["text"] != sp["text"]:
            ops.append({"op": "set_text", "id": n["id"], "text": sp["text"]})
        dx, dy = sp["x"] - n["kind"]["xf"][4], sp["y"] - n["kind"]["xf"][5]
        if abs(dx) > tol or abs(dy) > tol:
            ops.append({"op": "move", "id": n["id"], "dx": round(dx, 3), "dy": round(dy, 3)})
    for nm, n in by_name.items():
        if (nm.startswith("label lane ") or nm.startswith("label band ")) and n["id"] not in used:
            ops.append({"op": "delete", "id": n["id"]})

    # ---- Workbench：trimmed 里的 trim 标记变灰、lanes 里的分隔线变青
    for lay, rgb in (("trimmed", GREY), ("lanes", workbench.RGB["lane"])):
        for n in vc_file.lay_children(L[lay]):
            st = next((it for it in n.get("appearance", {}).get("items", []) if it["kind"] == "stroke"), None)
            c = st and st["paint"].get("color")
            if not c or any(abs(c.get(k, -1) - v) > 0.01 for k, v in zip("rgb", rgb)):
                ops.append({"op": "stroke", "id": n["id"], "rgb": list(rgb)})

    # ---- ep-meta
    meta_txt = json.dumps(model["meta"], ensure_ascii=False, separators=(",", ":"))
    mt = next((n for n in vc_file.lay_children(L["ep-meta"]) if n.get("name") == "ep-meta"), None)
    if mt is not None and vc_file.text_info(mt)["text"] != meta_txt:
        ops.append({"op": "set_text", "id": mt["id"], "text": meta_txt})
    return ops, model["meta"]


def _spec_of(n, layer):
    """文档节点 → 可与目标规格比较的最小描述（只比几何与文字）。"""
    k = n["kind"]
    if k["type"] == "text":
        t = vc_file.text_info(n)
        return ("text", n.get("name"), t["text"], round(t["x"], 2), round(t["y"], 2))
    pts = tuple(tuple(round(v, 2) for v in a["p"]) for a in k["path"]["subpaths"][0]["anchors"])
    return ("path", n.get("name"), pts)


def _same_specs(cur, want, tol):
    def key(sp):
        if sp["kind"] == "text":
            return ("text", sp["name"], sp["text"], round(sp["x"], 2), round(sp["y"], 2))
        pts = sp["points"] if sp["kind"] == "polyline" else [sp["a"], sp["b"]]
        return ("path", sp["name"], tuple(tuple(round(v, 2) for v in p) for p in pts))
    return sorted(cur, key=repr) == sorted((key(s) for s in want), key=repr)


# ---------------------------------------------------------------- 把 ops 落到文档 JSON 上

def apply_ops_json(top, ops):
    """把 plan_sync 的 ops 落到 vc_file.read 出来的 top（就地改，返回 top）。V7 的控制口执行器与它一一对应。"""
    d = top["document"]
    L = {l["name"]: l for l in d["layers"]}
    parent = {}
    for lay in d["layers"]:
        for n in vc_file.lay_children(lay):
            parent[n["id"]] = (lay, None)
            for c in n["kind"].get("children") or []:
                parent[c["id"]] = (lay, n)
    nodes = {n["id"]: n for _l, n in vc_file.walk(d)}
    nxt = [max(list(nodes) + [l["id"] for l in d["layers"]] + [0]) + 1]
    shim = {"tpl": vc_file._template(vc_file.TEMPLATE), "next": 0, "blobs": {}}

    def fresh_ids(n):
        n["id"] = nxt[0]
        nxt[0] += 1
        for c in n["kind"].get("children") or []:
            fresh_ids(c)
    for op in ops:
        o = op["op"]
        if o == "artboard":
            x, y, w, h = op["rect"]
            ab = (next((a for a in d["artboards"] if a["name"] == op["name"]), d["artboards"][op["index"]])
                  if op.get("name") else d["artboards"][op["index"]])
            ab["rect"] = {"x0": x, "y0": y, "x1": x + w, "y1": y + h}
        elif o == "layer":
            shim["next"] = nxt[0]
            shim["top"] = {"document": d}                # add_layer 直接往 document["layers"] 追加
            lay = vc_file.add_layer(shim, op["name"], printable=op.get("printable", True),
                                    visible=op.get("visible", True), locked=op.get("locked", False),
                                    color=op.get("color", 0))
            nxt[0] = shim["next"]
            L[op["name"]] = lay
        elif o == "retire":
            # 旧 window 层：删光内容、改名、隐藏（与 sync_exec 的 retire 一一对应）
            lay = next(l for l in d["layers"] if l["id"] == op["id"])
            kids = vc_file.lay_children(lay)
            keep = set(op.get("kids") or [n["id"] for n in kids])
            kids[:] = [n for n in kids if n["id"] not in keep]
            if op.get("name"):
                lay["name"] = op["name"]
            lay["visible"] = False
        elif o == "delete":
            lay, grp = parent[op["id"]]
            kids = grp["kind"]["children"] if grp else vc_file.lay_children(lay)
            kids[:] = [n for n in kids if n["id"] != op["id"]]
        elif o == "create":
            shim["next"] = nxt[0]
            if op["spec"].get("key"):
                shim["blobs"][op["spec"]["key"]] = b""     # 图在文件里已有（images 表），这里只占位
            n = node(shim, op["spec"])
            fresh_ids(n)
            vc_file.lay_children(L[op["layer"]]).append(n)
            nodes[n["id"]] = n
            parent[n["id"]] = (L[op["layer"]], None)
        elif o == "move":
            n = nodes[op["id"]]
            if "xf" in n["kind"]:
                n["kind"]["xf"][4] += op["dx"]
                n["kind"]["xf"][5] += op["dy"]
            else:
                for a in n["kind"]["path"]["subpaths"][0]["anchors"]:
                    a["p"][0] += op["dx"]
                    a["p"][1] += op["dy"]
        elif o == "rename":
            nodes[op["id"]]["name"] = op["name"]
        elif o == "set_text":
            nodes[op["id"]]["kind"]["runs"][0]["text"] = op["text"]
            del nodes[op["id"]]["kind"]["runs"][1:]
        elif o == "stroke":
            st = next(it for it in nodes[op["id"]]["appearance"]["items"] if it["kind"] == "stroke")
            st["paint"] = {"type": "solid", "color": {"model": "rgb", "r": op["rgb"][0], "g": op["rgb"][1], "b": op["rgb"][2]}}
        elif o == "reshape":
            n = nodes[op["id"]]
            pts = [list(p) for p in op["points"]]
            n["kind"]["path"]["subpaths"] = [{"anchors": [{"p": list(p)} for p in pts], "closed": op["closed"]}]
            live = n["kind"].get("live")
            if live and live.get("shape") == "rectangle":
                (x0, y0), (x1, _), (_, y1) = pts[0], pts[1], pts[2]
                if abs(abs(x1 - x0) - abs(pts[2][0] - pts[3][0])) <= 1e-6 \
                        and abs(abs(y1 - y0) - abs(pts[2][1] - pts[1][1])) <= 1e-6:
                    live.update(w=x1 - x0, h=y1 - y0, xf=[1.0, 0.0, 0.0, 1.0, x0, y0])
                else:                                     # 梯形：live 矩形表达不了，只留路径几何
                    n["kind"].pop("live", None)
        else:
            raise RuntimeError("未知 op %r" % o)
    return top
