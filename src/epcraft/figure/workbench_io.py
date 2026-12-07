#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Workbench 数据交换：`workbench export` / `workbench import`（公开 epcraft 命令组）。

导出（JSON，版本化）只含**用户在 Workbench 上改得动的那组几何**，单位 cm、原点 = 胶面左上角
（与 workbench.from_document / figure.plan_sync 同一口径）：

    {"schema": "ep-craft-workbench-lanes", "version": 2,
     "doc": "/abs/fig.vectorcraft",                  # 只作说明，import 不拿它做绑定
     "gel": {"width_cm", "height_cm"},
     "lanes": [{"left_points": [[x, y], …],          # 左边界折线（cm，y 严格递增，≥ 2 个锚点）
                "right_points": [[x, y], …],         # 右边界折线；相邻泳道共用同一条分隔线
                                                     # （泳道 i 的 right_points 逐点 = 泳道 i+1 的
                                                     # left_points），两侧锚点数不必相等
                "trimmed": false,
                "name": "M" | null}],               # 从左到右；name 取 label lane n 的当前文字
     "marker_lane": n,
     "bands": [{"mw", "y_cm"}],                      # marker 条带线，y 升序、MW 严格降序
     "low_confidence": bool,                         # 当前 ep-meta 的低置信标记（marker_confidence.ok = false）
     "sample_bands": [{"lane": n, "y_cm"}]}          # 有 sample bands 图层时才出现

**没有全局积分窗**（version 2 起，spec `curved-lane-rectification.md` §2.2）：每条泳道的分析范围由它
左右折线的**所有锚点**自己给出 —— 两侧锚点数相同则逐对连接（2 点即顶边 = 首锚点连线、底边 = 末锚点连线）；
不同则按归一化纵向站位并集补点，任何锚点都不落单。折线保留**全部**
锚点：2 个锚点 = 一条直边（矩形 / 梯形），3 个及以上 = 曲边（凝胶 smile / 边缘卷曲）；两侧锚点数
可以不同（各按 y 递增取值，再按归一化纵向进度配对）。

导出读**活文档**（VectorCraft 里没存的改动也算），泳道名取 label lane n 的当前文字
（doc_edit.current_names；占位 "?" 导出为 null）。不导出胶面图/画板/Figure/Profiles、
ep-meta 的 photo/dpi/preset/crop、peak_auto 等内部状态 —— import 只动上面这些键，其余原样保留。

导入先校验（schema/version、所有数字有限、胶面尺寸与目标文档一致、每条折线 ≥ 2 个锚点且 y 严格
递增、锚点在胶面内、相邻泳道逐点共用同一条分隔线、顶 / 底边宽 ≥ 0.02 cm、分隔线不相交、带序、
sample 道号）—— 任何一处不对就**什么都不改**。通过后：
- 按导入数据重建 lanes 层：每条分隔线都是**纯锚点折线**（无 live；2 个锚点 = 直边，N 个锚点原样
  保留）；旧文档里的活直线（`live.shape = "line"`，改不了锚点数）删掉重建成折线；
  trim 标记、marker band 线、sample band 刻度一并就位；全部包在一个撤销组
  `epcraft workbench import` 里（sync_exec）；
- 把 ep-meta 的 lane_names / prev_centres_cm / bands 重定到导入后的泳道（现有 label lane n 直接改文字），
  这样随后的 sync 不会用旧映射覆盖导入的名字；
- 源导出 low_confidence=true 会把低置信标记带到目标文档；导入本身永远不“证明”标定，也不会清掉已有的低置信标记；
- sample_bands 改了且旧文档没有 peak_auto（无法保证 sync 后刻度不丢）时明确拒绝；
- --no-sync 只落到活文档（不存盘），否则调用 args.sync（由 canvas_cli.add_commands 注入的 sync 处理函数，
  见 gel_photo.cmd_sync）刷新 Figure / Profiles / fig.png / fig.mw.json —— 本模块因此不 import gel_photo。
"""
import argparse
import json
import math
import os
import sys

from ..vc import doc_edit
from ..vc import control as vc_control
from ..vc import locks
from . import figure
from ..gel import lane_mapping
from ..gel import session as gel_session
from ..vc import file as vc_file
from . import workbench

SCHEMA = "ep-craft-workbench-lanes"
VERSION = 2                           # v2：lanes 自带 left_points / right_points，没有 window
GEL_TOL_CM = 0.01                     # 导出与目标文档的胶面尺寸容差（from_document 两位/四位小数口径）
CM_TOL = 0.0005                       # 几何比较容差（0.5 µm，远小于任何可画出来的移动）
MIN_LANE_CM = 0.02                    # 与 workbench.validate 同一条：两边界几乎重合 = 不是泳道
PT = vc_file.PT_PER_CM
LABEL = "epcraft workbench import"
_MISSING = object()


# ---------------------------------------------------------------- 读活文档

def _abs_doc(doc):
    path = os.path.abspath(doc)
    if not os.path.exists(path):
        raise RuntimeError("找不到 %s" % path)
    return path


def _live_document(path, port, launch=True):
    """让 VectorCraft 打开/激活 path，返回 (client, document)。与 cmd_sync / cmd_edit 同一套。"""
    from ..vc import control as vc_control
    client, _launched = vc_control.connect(port, path=path, launch=launch)
    gel_session.ensure_open(client, path)
    return client, client.document_json()


def _read_model(document):
    model, notes = workbench.from_document(document)
    return model, notes


# ---------------------------------------------------------------- 导出

def _json_name(text):
    """label lane n 的当前文字 → JSON 里的 name：占位 "?" = 还没起名 → null。"""
    return None if text == figure.UNNAMED else text


def _low_confidence(meta):
    """ep-meta → 导出的 low_confidence：marker_confidence.ok = false 即低置信（没有置信信息 = 不算低置信）。"""
    mc = meta.get("marker_confidence")
    return bool(isinstance(mc, dict) and not mc.get("ok", True))


def _export_points(ln, side):
    """泳道某一侧的折线 → JSON 锚点：[[x, y], …]，4 位小数（与胶面尺寸同一口径）。"""
    return [[round(x, 4), round(y, 4)] for x, y in workbench.side_points(ln, side)]


def build_export(document, model=None):
    """活文档 → 导出 dict（纯数据，不摸文件）。"""
    if model is None:
        model, _notes = workbench.from_document(document)
    names = doc_edit.current_names(document, model)
    lanes = []
    for i, ln in enumerate(model["lanes"]):
        lanes.append({
            "left_points": _export_points(ln, "left"),
            "right_points": _export_points(ln, "right"),
            "trimmed": bool(ln["trimmed"]),
            "name": _json_name(names[i] if i < len(names) else ""),
        })
    meta = model.get("meta") or {}
    data = {
        "schema": SCHEMA,
        "version": VERSION,
        "doc": os.path.abspath(document.get("path") or "") if document.get("path") else "",
        "gel": {"width_cm": round(float(model["gel"]["width_cm"]), 4),
                "height_cm": round(float(model["gel"]["height_cm"]), 4)},
        "lanes": lanes,
        "marker_lane": None if model["marker_lane"] is None else int(model["marker_lane"]),
        "bands": [{"mw": float(b["mw"]), "y_cm": round(float(b["y_cm"]), 4)} for b in model["bands"]],
        "low_confidence": _low_confidence(meta),
    }
    # sample bands：只有文档里真有这个图层时才导出（缺键 = import 不碰刻度）
    # 复用 _valid_ticks，确保存在 transformed gel 时按 03 - Transformation 坐标归道。
    if vc_file.layer_by_name(document, "sample bands") is not None:
        data["sample_bands"] = [
            {"lane": int(lane), "y_cm": float(y)}
            for lane, y, _x in _valid_ticks(document, model)
        ]
    return data


def _write_json(path, text, doc_path):
    out = os.path.abspath(path)
    if os.path.isdir(out):
        raise ValueError("--out 是目录（要给文件路径）：%s" % out)
    if os.path.realpath(out) == os.path.realpath(doc_path):
        raise ValueError("--out 不能覆盖源文档 %s（JSON 不能写回 .vectorcraft）" % doc_path)
    tmp = out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, out)
    return out


def cmd_export(args):
    """`epcraft workbench export DOC [--out PATH] [--port PORT]`：活文档 → JSON（省略 --out 打 stdout）。"""
    path = _abs_doc(args.doc)
    with locks.document_lock(path):
        return _export_locked(args, path)


def _export_locked(args, path):
    client, document = _live_document(path, getattr(args, "port", None) or vc_control.default_port(), launch=True)
    model, notes = _read_model(document)
    data = build_export(document, model)
    data["doc"] = path
    text = json.dumps(data, ensure_ascii=False, indent=1) + "\n"
    out = getattr(args, "out", None)
    quiet = sys.stderr if not out else sys.stdout
    for n in notes:
        print("[i] %s" % n, file=quiet)
    if out:
        dest = _write_json(out, text, path)
        print("[i] 导出 %d 条泳道、%d 条 marker 带 → %s" % (len(data["lanes"]), len(data["bands"]), dest))
    else:
        sys.stdout.write(text)
    return 0


# ---------------------------------------------------------------- 校验

def _num(value, where, errors, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        errors.append("%s 必须是有限数字（收到 %r）" % (where, value))
        return None
    v = float(value)
    if not math.isfinite(v):
        errors.append("%s 必须是有限数字（收到 %r）" % (where, value))
        return None
    if positive and v <= 0:
        errors.append("%s 必须大于 0（收到 %r）" % (where, value))
        return None
    return v


def _int(value, where, errors):
    if isinstance(value, bool) or not isinstance(value, int):
        errors.append("%s 必须是整数（收到 %r）" % (where, value))
        return None
    return value


def _require(obj, key, where, errors):
    if key not in obj:
        errors.append("%s 缺少 %r" % (where, key))
        return _MISSING
    return obj[key]


def _raise(errors, what="Workbench 导出数据不合法（什么都没改）"):
    raise RuntimeError("%s：\n- %s" % (what, "\n- ".join(errors)))


def _point(value, where, errors):
    """JSON 里的一个锚点 [x, y] → [x, y]（float）；不是两个有限数字 → None（错误已记）。"""
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        errors.append("%s 必须是 [x, y] 两个数字（收到 %r）" % (where, value))
        return None
    out = []
    for k, v in zip(("x", "y"), value):
        n = _num(v, "%s.%s" % (where, k), errors)
        out.append(n)
    if any(n is None for n in out):
        return None
    return [out[0], out[1]]


def _points(value, where, errors, width_cm, height_cm):
    """一条边界折线 → [[x, y], …]：≥ 2 个锚点、y 严格递增、锚点都在胶面内（容差 CM_TOL）。

    不合法 → None（错误已逐条记下）。返回 None 的泳道不再参与相邻泳道 / 相交检查 —— 错误已经够多了。"""
    if not isinstance(value, list):
        errors.append("%s 必须是 [[x, y], …] 数组（收到 %r）" % (where, value))
        return None
    if len(value) < 2:
        errors.append("%s 至少要 2 个锚点（收到 %d）" % (where, len(value)))
        return None
    pts, ok = [], True
    for k, raw in enumerate(value, 1):
        p = _point(raw, "%s[%d]" % (where, k), errors)
        if p is None:
            ok = False
        else:
            pts.append(p)
    if not ok:
        return None
    for k in range(1, len(pts)):
        if pts[k][1] - pts[k - 1][1] <= 1e-9:
            errors.append("%s 的 y 必须严格递增（第 %d 个锚点 y=%.4f 不大于上一个 %.4f）"
                          % (where, k + 1, pts[k][1], pts[k - 1][1]))
            ok = False
    for k, (x, y) in enumerate(pts, 1):
        if x < -CM_TOL or x > width_cm + CM_TOL:
            errors.append("%s[%d] 的 x %.4f cm 超出胶面 0–%.4f cm" % (where, k, x, width_cm))
            ok = False
        if y < -CM_TOL or y > height_cm + CM_TOL:
            errors.append("%s[%d] 的 y %.4f cm 超出胶面 0–%.4f cm" % (where, k, y, height_cm))
            ok = False
    return pts if ok else None


def _lane_widths(left, right):
    """折线泳道在胶顶 / 胶底两行的宽度 cm → (上, 下)；左右首 / 末锚点 x 差。"""
    return right[0][0] - left[0][0], right[-1][0] - left[-1][0]


def _valid_peak_auto(meta):
    return isinstance(meta.get("peak_auto"), dict)


def validate_export(data, target_model):
    """导入 JSON + 目标文档模型 → 规范化后的 dict；任何错误一次列全，绝不部分接受。"""
    if not isinstance(data, dict):
        raise RuntimeError("Workbench 导出必须是一个 JSON 对象（收到 %s）" % type(data).__name__)
    if data.get("schema") != SCHEMA:
        raise RuntimeError("不是 epcraft Workbench 导出：schema = %r，要 %r" % (data.get("schema"), SCHEMA))
    version = data.get("version")
    if isinstance(version, bool) or version != VERSION:
        raise RuntimeError("不支持的 Workbench 导出版本 %r；这个脚本只认 version %d"
                           "（lanes 自带 left_points / right_points，没有 window）" % (version, VERSION))

    errs = []
    for key in ("gel", "lanes", "bands", "marker_lane"):
        _require(data, key, "导出", errs)
    if errs:
        _raise(errs)

    target = target_model["gel"]
    gel = data.get("gel")
    if not isinstance(gel, dict):
        errs.append("gel 必须是对象（width_cm / height_cm）")
        gw = gh = None
    else:
        gw = _num(_require(gel, "width_cm", "gel", errs), "gel.width_cm", errs, positive=True)
        gh = _num(_require(gel, "height_cm", "gel", errs), "gel.height_cm", errs, positive=True)
    if gw is not None and abs(gw - float(target["width_cm"])) > GEL_TOL_CM:
        errs.append("导出的胶面宽 %.4f cm 与目标文档的 %.4f cm 不同 —— 这份导出是另一块胶做的，"
                    "先从目标文档 export" % (gw, float(target["width_cm"])))
    if gh is not None and abs(gh - float(target["height_cm"])) > GEL_TOL_CM:
        errs.append("导出的胶面高 %.4f cm 与目标文档的 %.4f cm 不同 —— 这份导出是另一块胶做的，"
                    "先从目标文档 export" % (gh, float(target["height_cm"])))
    w_chk = gw if gw is not None else 1e9                      # gel 不合法时错误已经记了，范围检查只求不炸
    h_chk = gh if gh is not None else 1e9

    raw_lanes = data.get("lanes")
    lanes = []
    geom_ok = True
    if not isinstance(raw_lanes, list) or not raw_lanes:
        errs.append("lanes 必须是非空数组")
        geom_ok = False
    else:
        for i, raw in enumerate(raw_lanes, 1):
            where = "lanes[%d]" % i
            if not isinstance(raw, dict):
                errs.append("%s 必须是对象" % where)
                geom_ok = False
                continue
            left_raw = _require(raw, "left_points", where, errs)
            right_raw = _require(raw, "right_points", where, errs)
            left = None if left_raw is _MISSING else _points(
                left_raw, where + ".left_points", errs, w_chk, h_chk)
            right = None if right_raw is _MISSING else _points(
                right_raw, where + ".right_points", errs, w_chk, h_chk)
            if left is None or right is None:
                geom_ok = False
            if left is not None and right is not None:
                for side, w in zip(("上", "下"), _lane_widths(left, right)):
                    if w < MIN_LANE_CM:
                        errs.append("泳道 %d 的%s边几乎重合（%.4f cm < %.4f）" % (i, side, w, MIN_LANE_CM))
            trimmed = raw.get("trimmed")
            if not isinstance(trimmed, bool):
                errs.append("%s.trimmed 必须是 true/false（收到 %r）" % (where, trimmed))
                trimmed = False
            name = raw.get("name", _MISSING)
            if name is not _MISSING and name is not None and not isinstance(name, str):
                errs.append("%s.name 必须是字符串或 null（收到 %r）" % (where, name))
                name = None
            lanes.append({"left_points": left, "right_points": right, "trimmed": trimmed,
                          "name": None if name is _MISSING or name is None else name,
                          "name_given": name is not _MISSING})
        if lanes and all(ln["trimmed"] for ln in lanes):
            errs.append("所有泳道都在 trimmed 里 —— Figure 至少要留一条")

    # 目标行映射模式：导入保持接收工程的 K，按该模式验证每条分隔线的锚点数（spec §5）
    try:
        kmap = lane_mapping.mapping_of((target_model or {}).get("meta") or {})
    except lane_mapping.LaneMappingError as e:
        kmap = None
        errs.append(str(e))
    if kmap is not None:
        k = kmap["anchor_count"]
        for i, ln in enumerate(lanes, 1):
            for side, label, sep_no in (("left_points", "左", i), ("right_points", "右", i + 1)):
                pts = ln[side]
                if pts is not None and len(pts) != k:
                    errs.append("泳道 %d 的%s边界（分隔线 %d）有 %d 个锚点 —— 接收工程是目标行"
                                "映射模式（K = %d），每条分隔线必须正好 %d 个（自上而下编号 1…%d）；"
                                "请先按 K = %d 重采样分隔线 %d 再导入"
                                % (i, label, sep_no, len(pts), k, k, k, k, sep_no))

    # 相邻泳道共用同一条分隔线：泳道 i 的 right_points 必须逐点等于泳道 i+1 的 left_points
    for i in range(1, len(lanes)):
        prev, cur = lanes[i - 1]["right_points"], lanes[i]["left_points"]
        if prev is None or cur is None:
            continue
        if len(prev) != len(cur):
            errs.append("泳道 %d 与泳道 %d 的公共边界不连续：相邻泳道必须逐点共用同一条分隔线"
                        "（上一道右边 %d 个锚点，这一道左边 %d 个）" % (i, i + 1, len(prev), len(cur)))
            continue
        for k, (p, q) in enumerate(zip(prev, cur), 1):
            if abs(p[0] - q[0]) > CM_TOL or abs(p[1] - q[1]) > CM_TOL:
                errs.append("泳道 %d 与泳道 %d 的公共边界不连续：第 %d 个锚点差 (%.4f, %.4f) cm，"
                            "超过容差 %.4f cm（相邻泳道必须共用同一条分隔线）"
                            % (i, i + 1, k, p[0] - q[0], p[1] - q[1], CM_TOL))
                break

    if geom_ok and lanes:
        # 分隔线相交：整条折线两两求交，不只比顶 / 底两行
        seps = [lanes[0]["left_points"]] + [ln["right_points"] for ln in lanes]
        for a, b, y in workbench._separator_crossings(seps)[:5]:
            if b == a + 1:
                errs.append("泳道 %d 的两条边线在胶面内相交（第 %d 与第 %d 条分隔线，y≈%.2f cm）"
                            % (a, a, b, y))
            else:
                errs.append("第 %d 与第 %d 条分隔线在胶面内相交（y≈%.2f cm）—— 它们框住的泳道交错了"
                            % (a, b, y))
        # 目标行映射模式：不只是锚点数——切片宽度与四边形的凸性 / 投影有效性也按导入的
        # 精确浮点坐标现算（与 crop-to-lanes / lanes-to-transform 共用同一套校验）。
        if kmap is not None:
            k = kmap["anchor_count"]
            if all(len(s_pts) == k for s_pts in seps):
                try:
                    lane_mapping.check_source(seps, k)
                except lane_mapping.LaneMappingError as e:
                    errs.append("目标行映射模式不接受这组源几何：%s" % e)

    n_lanes = len(raw_lanes) if isinstance(raw_lanes, list) else 0
    raw_ml = _require(data, "marker_lane", "导出", errs)
    if raw_ml is None:
        marker_lane = None
    else:
        marker_lane = _int(raw_ml, "marker_lane", errs)
    if marker_lane is not None and n_lanes > 0 and not 1 <= marker_lane <= n_lanes:
        errs.append("marker_lane %d 超出 1–%d" % (marker_lane, n_lanes))

    raw_bands = data.get("bands")
    bands = []
    if not isinstance(raw_bands, list):
        errs.append("bands 必须是数组")
    else:
        # 0 / 1 / 2 条 band 线都合法（ep-bdt）：标定点少 → 分子量估不出，报告标低置信，不是导出错误。
        if marker_lane is None and raw_ml is None and raw_bands:
            errs.append("marker_lane 为 null 时 bands 必须为空")
        prev_y = prev_mw = None
        for i, raw in enumerate(raw_bands, 1):
            if not isinstance(raw, dict):
                errs.append("bands[%d] 必须是对象" % i)
                continue
            mw = _num(_require(raw, "mw", "bands[%d]" % i, errs), "bands[%d].mw" % i, errs, positive=True)
            y = _num(_require(raw, "y_cm", "bands[%d]" % i, errs), "bands[%d].y_cm" % i, errs)
            if y is not None and gh is not None and (y < -CM_TOL or y > gh + CM_TOL):
                errs.append("bands[%d].y_cm %.4f cm 超出胶面 0–%.4f cm" % (i, y, gh))
            if y is not None and prev_y is not None and y <= prev_y + 1e-9:
                errs.append("bands 必须按 y 严格升序（band %d 的 y=%.4f 不大于上一条 %.4f）" % (i, y, prev_y))
            if mw is not None and prev_mw is not None and mw >= prev_mw:
                errs.append("band %d（MW %s）与上一条（MW %s）不满足自上而下分子量严格减小"
                            % (i, ("%g" % mw), ("%g" % prev_mw)))
            if y is not None:
                prev_y = y
            if mw is not None:
                prev_mw = mw
            bands.append({"mw": mw, "y_cm": y})

    # 旧导出里这一项叫 draft（布尔）：兼容读入，输出永远只写 low_confidence。
    # 旧文档的 ep-meta 里 draft 是字典，压到导出时也只当「有标记」= true。
    if "low_confidence" in data:
        low = data["low_confidence"]
    else:
        legacy = data.get("draft", False)
        low = bool(legacy) if isinstance(legacy, dict) else legacy
    if not isinstance(low, bool):
        errs.append("low_confidence 必须是 true/false（收到 %r）" % (low,))

    sample = data.get("sample_bands", _MISSING)
    sample_out = None
    if sample is not _MISSING:
        sample_out = []
        if not isinstance(sample, list):
            errs.append("sample_bands 必须是数组（{lane, y_cm}）")
        else:
            for i, raw in enumerate(sample, 1):
                if not isinstance(raw, dict):
                    errs.append("sample_bands[%d] 必须是对象" % i)
                    continue
                lane = _int(_require(raw, "lane", "sample_bands[%d]" % i, errs), "sample_bands[%d].lane" % i, errs)
                y = _num(_require(raw, "y_cm", "sample_bands[%d]" % i, errs), "sample_bands[%d].y_cm" % i, errs)
                if y is not None and gh is not None and (y < -CM_TOL or y > gh + CM_TOL):
                    errs.append("sample_bands[%d].y_cm %.4f cm 超出胶面 0–%.4f cm" % (i, y, gh))
                if lane is not None and n_lanes > 0 and not 1 <= lane <= n_lanes:
                    errs.append("sample_bands[%d].lane %d 超出 1–%d" % (i, lane, n_lanes))
                elif lane is not None and marker_lane is not None and lane == marker_lane:
                    errs.append("sample_bands[%d] 落在 marker 泳道 %d 里（marker 带由 band <MW> 线表示）"
                                % (i, marker_lane))
                if lane is not None and y is not None:
                    sample_out.append({"lane": lane, "y_cm": round(y, 4)})
        sample_out = sorted({(t["lane"], t["y_cm"]) for t in sample_out})
        sample_out = [{"lane": lane, "y_cm": y} for lane, y in sample_out]

    if errs:
        _raise(errs)
    return {"schema": SCHEMA, "version": VERSION,
            "gel": {"width_cm": gw, "height_cm": gh},
            "lanes": lanes, "marker_lane": marker_lane,
            "bands": [{"mw": float(b["mw"]), "y_cm": round(float(b["y_cm"]), 4)} for b in bands],
            "low_confidence": bool(low), "sample_bands": sample_out}


# ---------------------------------------------------------------- 计划导入（纯函数）

def _path_nodes(document, layer_name):
    """图层里能当折线读的对象（开放、单子路径；与 workbench.from_document 的 paths() 同口径，含组内对象）。

    泳道分隔线可以是任意锚点数的折线（曲边泳道），所以这里不按「两条线」筛。"""
    lay = vc_file.layer_by_name(document, layer_name)
    if lay is None:
        return []
    out = []
    for _top, n in vc_file.walk({"layers": [lay]}):
        k = n.get("kind") or {}
        subs = (k.get("path") or {}).get("subpaths") or []
        if k.get("type") == "path" and len(subs) == 1 and not subs[0].get("closed") and subs[0].get("anchors"):
            out.append(n)
    return out


def _top_x(node):
    """折线节点的顶锚点 x（pt）：泳道分隔线按胶顶从左往右排，与 workbench._shared_lanes 同一键。"""
    pts = vc_file.path_points(node)
    return pts[0][0] if pts else 0.0


def _mid(n):
    (x0, y0), (x1, y1) = vc_file.line_ends(n)
    return ((x0 + x1) / 2.0, (y0 + y1) / 2.0, abs(x1 - x0) <= abs(y1 - y0), n)


def _same_pt(a, b, tol=CM_TOL * PT):
    return abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol


def _reshape_path(node, points, ops):
    """折线节点 → 目标锚点（pt）；逐点相同就什么都不做。锚点数可以变（2 → N → 2 都行）。"""
    got = [tuple(p) for p in vc_file.path_points(node)]
    want = [(float(x), float(y)) for x, y in points]
    if len(got) == len(want) and all(_same_pt(a, b) for a, b in zip(got, want)):
        return False
    ops.append({"op": "reshape", "id": node["id"], "points": [[p[0], p[1]] for p in want],
                "closed": False})
    return True


def _line_spec(layer, name, a, b, rgb, width):
    return {"kind": "line", "layer": layer, "name": name, "a": [a[0], a[1]], "b": [b[0], b[1]],
            "rgb": list(rgb), "width": float(width)}


def _path_spec(layer, name, points, rgb, width):
    """折线对象的建对象规格（纯锚点路径，没有 live）：points = 胶面 cm。"""
    return {"kind": "polyline", "layer": layer, "name": name,
            "points": [[float(x), float(y)] for x, y in points],
            "rgb": list(rgb), "width": float(width)}


def _valid_ticks(document, model):
    """文档里归 agent 管的 sample band 刻度 → [(lane, y_cm, x_cm)]（marker / 道外的由 foreign 保留）。

    若文档已有 `03 - Transformation` 上的 `transformed gel`，按直列 x_interval 归道；否则按 02 - Lanes 归道。"""
    out = []
    transformed = vc_file.transformed_gel_node(document) is not None
    for x, y, _node in workbench.sample_ticks(document):
        lane = workbench.lane_at(model, x, y, transformed=transformed)
        if lane is not None and lane != model["marker_lane"]:
            out.append((lane, round(float(y), 4), round(float(x), 4)))
    return sorted(out)


def _tick_specs(lanes, ticks, height_cm=None, x_intervals=None):
    specs = []
    by_lane = {}
    for lane, y in ticks:
        by_lane.setdefault(lane, []).append(y)
    for lane in sorted(by_lane):
        ln = lanes[lane - 1]
        for k, y in enumerate(sorted(by_lane[lane]), 1):
            cx = ((x_intervals[lane - 1][0] + x_intervals[lane - 1][1]) / 2.0
                  if x_intervals is not None else workbench.lane_centre_at(ln, y, height_cm))
            specs.append(_line_spec("sample bands", "peak %d.%d" % (lane, k),
                                    (cx - 0.08, y), (cx + 0.08, y), (0.1, 0.6, 0.1), workbench.LINE_W))
    return specs


def _trim_specs(lanes, height_cm=None):
    specs = []
    for i, ln in enumerate(lanes, 1):
        if not ln["trimmed"]:
            continue
        # trim 标记画在胶顶那一行：取左右折线的首锚点（与 add_workbench 同一几何，不按 y=0 外推）
        a = workbench.side_points(ln, "left")[0][0]
        b = workbench.side_points(ln, "right")[0][0]
        q = (b - a) / 4.0
        specs.append(_line_spec("trimmed", "trim", (a + q, -workbench.TRIM_Y_CM),
                                (b - q, -workbench.TRIM_Y_CM), workbench.RGB["trimmed"], 1.5))
    return specs


def _trim_equal(current, lanes, X, Y, height_cm=None):
    want = _trim_specs(lanes, height_cm)
    if len(current) != len(want):
        return False
    cur = sorted((vc_file.line_ends(n) for n in current), key=lambda e: min(p[0] for p in e))
    for (a, b), sp in zip(cur, want):
        if not (_same_pt(tuple(a), (X(sp["a"][0]), Y(sp["a"][1])))
                and _same_pt(tuple(b), (X(sp["b"][0]), Y(sp["b"][1])))):
            return False
    return True


def _band_specs(lanes, marker_lane, bands, height_cm=None, x_interval=None):
    if marker_lane is None or not bands:
        return []
    ml = lanes[marker_lane - 1]
    out = []
    for b in bands:
        y = b["y_cm"]
        a, z = x_interval if x_interval is not None else workbench.lane_bounds(ml, y, height_cm)
        out.append(_line_spec("marker bands", "band %g" % b["mw"],
                              (a - workbench.GRAB_CM, y), (z + workbench.GRAB_CM, y),
                              workbench.RGB["band"], workbench.LINE_W))
    return out


def _lane_separators(lanes):
    """导入的泳道 → n+1 条分隔线（相邻泳道共用一条：第 i 条 = lanes[i-1].right）。"""
    if not lanes:
        return []
    return [lanes[0]["left_points"]] + [ln["right_points"] for ln in lanes]


def plan_import(document, model, data):
    """(ops, 新 ep-meta, 摘要行, 警告行)。纯函数；planning 完之后才允许碰文档。"""
    ops, lines, warns = list(workbench.legacy_window_ops(document)), [], []
    if ops:
        lines.append("旧版本的 window 图层（两条橙色横线）已退休：一道的参考线现在就是它两条分隔线对应锚点的连线")
    # 分隔线相交 = 没法画成泳道：导出的数据先自检一次，错误的话在产生任何 op 之前就抛（什么都不改）
    seps = _lane_separators(data["lanes"])
    crossings = workbench._separator_crossings(seps)
    if crossings:
        raise RuntimeError("导入的泳道分隔线在胶面内相交（%s）—— 什么都没改；把这几条线拖直或删掉再来"
                           % "，".join("第 %d 与第 %d 条 y≈%.2f cm" % (a, b, y) for a, b, y in crossings[:5]))
    gx, gy = vc_file.doc_origin(document)
    X = lambda cm: gx + cm * PT                             # noqa: E731
    Y = lambda cm: gy + cm * PT                             # noqa: E731
    t_origin = (vc_file.transformed_origin(document)
                if vc_file.transformed_gel_node(document) is not None else None)
    if t_origin is not None:
        tx, ty = t_origin
        TX = lambda cm: tx + cm * PT                        # noqa: E731
        TY = lambda cm: ty + cm * PT                        # noqa: E731
    else:
        TX, TY = X, Y
    lanes = data["lanes"]
    bands = data["bands"]
    marker_lane = data["marker_lane"]
    GH = data["gel"]["height_cm"]
    x_ints = None
    if t_origin is not None:
        from ..gel import warp
        x_ints = warp.lane_x_intervals(lanes)

    # ---- 分隔线：按顶锚点 x 排序；每条都写成纯锚点折线（无 live），锚点数原样保留
    lnodes = sorted(_path_nodes(document, "lanes"), key=_top_x)
    targets = [[(float(x), float(y)) for x, y in sep] for sep in seps]
    relived = 0
    for n, pts in zip(lnodes, targets):
        if (n.get("kind") or {}).get("live"):
            # 旧文档的分隔线是活直线（只能沿直线拖端点 / 旋转，加不了锚点）：删掉换成折线
            ops.append({"op": "delete", "id": n["id"]})
            ops.append({"op": "create", "layer": "lanes",
                        "spec": _spec_pt(_path_spec("lanes", "lane", pts,
                                                    workbench.RGB["lane"], workbench.LINE_W), X, Y)})
            relived += 1
        else:
            _reshape_path(n, [(X(x), Y(y)) for x, y in pts], ops)
    for n in lnodes[len(targets):]:
        ops.append({"op": "delete", "id": n["id"]})
    for pts in targets[len(lnodes):]:
        ops.append({"op": "create", "layer": "lanes",
                    "spec": _spec_pt(_path_spec("lanes", "lane", pts,
                                                workbench.RGB["lane"], workbench.LINE_W), X, Y)})
    if len(lnodes) != len(targets) or relived:
        parts = []
        if len(targets) > len(lnodes):
            parts.append("%d 条新建" % (len(targets) - len(lnodes)))
        if len(lnodes) > len(targets):
            parts.append("%d 条删除" % (len(lnodes) - len(targets)))
        if relived:
            parts.append("%d 条活直线换成折线" % relived)
        lines.append("泳道分隔线：%d → %d 条（%s）"
                     % (len(lnodes), len(targets), "，".join(parts)))

    # ---- marker 带线：位置或 MW 变了就整组重建（线很短，重建比逐条配对稳）
    bnodes = sorted(_path_nodes(document, "marker bands"), key=lambda n: _mid(n)[1])
    want_b = _band_specs(
        lanes, marker_lane, bands, GH,
        x_interval=(x_ints[marker_lane - 1]
                    if (x_ints is not None and marker_lane is not None) else None))
    same_b = len(bnodes) == len(want_b)
    if same_b:
        for n, sp in zip(bnodes, want_b):
            ((ax, ay), (bx, by)) = vc_file.line_ends(n)
            if n.get("name") != sp["name"] or not (
                    _same_pt((ax, ay), (TX(sp["a"][0]), TY(sp["a"][1])))
                    and _same_pt((bx, by), (TX(sp["b"][0]), TY(sp["b"][1])))):
                same_b = False
                break
    if not same_b:
        ops += [{"op": "delete", "id": n["id"]} for n in bnodes]
        for sp in want_b:
            ops.append({"op": "create", "layer": "marker bands", "spec": _spec_pt(sp, TX, TY)})
        lines.append("marker 带：%d 条（重建：%s）" % (len(bands), "，".join(
            "band %g @ %.2f" % (b["mw"], b["y_cm"]) for b in bands)))

    # ---- trim 标记：位置/集合变了就重建
    layer_trim = vc_file.layer_by_name(document, "trimmed")
    trim_nodes = _path_nodes(document, "trimmed")
    if not _trim_equal(trim_nodes, lanes, X, Y, GH):
        if layer_trim is not None:
            for n in vc_file.lay_children(layer_trim):
                ops.append({"op": "delete", "id": n["id"]})
        if _trim_specs(lanes, GH):
            if layer_trim is None:
                ops.append(dict(workbench.layer_props("trimmed"), op="layer"))
            for sp in _trim_specs(lanes, GH):
                ops.append({"op": "create", "layer": "trimmed", "spec": _spec_pt(sp, X, Y)})
        lines.append("trim 标记：%s" % ([i for i, ln in enumerate(lanes, 1) if ln["trimmed"]] or "无"))

    # ---- sample bands：有 key 才动；旧文档没有 peak_auto 时，只允许“不改刻度”的导入
    sample = data["sample_bands"]
    if sample is not None:
        desired = [(t["lane"], t["y_cm"]) for t in sample]
        current = _valid_ticks(document, model)
        centres = ([(xa + xb) / 2.0 for xa, xb in x_ints] if x_ints is not None
                   else [_top_centre(ln) for ln in lanes])
        want = [(lane, y) for lane, y in desired]
        have = [(lane, y) for lane, y, _x in current]
        changed = sorted(want) != sorted(have) or any(
            abs(x - centres[lane - 1]) > CM_TOL for lane, _y, x in current)
        if changed and not _valid_peak_auto(model.get("meta") or {}):
            raise RuntimeError("这份文档是旧版 render 的，ep-meta 里没有 peak_auto —— 导入新的 sample bands 后，"
                               "默认 sync 会把刻度按检测器重算，无法保证你导入的刻度不丢。\n"
                               "先在 app 里跑一次 sync 让 ep-meta 补上 peak_auto，再 import；或这份导出不要改 sample_bands。")
        if changed:
            layer_sb = vc_file.layer_by_name(document, "sample bands")
            if desired and layer_sb is None:
                ops.append(dict(workbench.layer_props("sample bands"), op="layer"))
            if layer_sb is not None:
                foreign = figure._foreign_tick_ids(document, model)
                for n in vc_file.lay_children(layer_sb):
                    if n["id"] not in foreign:
                        ops.append({"op": "delete", "id": n["id"]})
            for sp in _tick_specs(lanes, desired, GH, x_intervals=x_ints):
                ops.append({"op": "create", "layer": "sample bands", "spec": _spec_pt(sp, TX, TY)})
            lines.append("样品带刻度：%d 条" % len(desired))
        if _valid_peak_auto(model.get("meta") or {}):
            smodel = {"gel": data["gel"], "lanes": lanes, "bands": bands,
                      "marker_lane": marker_lane, "meta": dict(model.get("meta") or {})}
            ticks = [(((x_ints[lane - 1][0] + x_ints[lane - 1][1]) / 2.0) if x_ints is not None
                      else workbench.lane_centre_at(lanes[lane - 1], float(y), GH), float(y), None)
                     for lane, y in desired]
            overrides, _w = gel_session.peak_override_state(
                smodel, ticks, reset_lanes=(), transformed=x_ints is not None)
            data = dict(data, _peak_overrides=overrides)

    # ---- 名字 / ep-meta：重定 lane_names、prev_centres_cm、bands（低置信只进不出）
    cur_names = doc_edit.current_names(document, model)
    names = []
    for j, ln in enumerate(lanes):
        if ln.get("name_given"):
            names.append(ln["name"])
        else:
            names.append(cur_names[j] if j < len(cur_names) else None)
    label_layer = vc_file.layer_by_name(document, "labels")
    by_name = {}
    for n in (vc_file.lay_children(label_layer) if label_layer else []):
        if n.get("name") and n.get("kind", {}).get("type") == "text":
            by_name.setdefault(n["name"], n)
    renamed = []
    marker_lane = int(model.get("marker_lane") or 0)
    for j, name in enumerate(names, 1):
        node = by_name.get("label lane %d" % j)
        if name is None and j == marker_lane:
            # Marker 道默认不标泳道名：没有标签对象就别建占位 "?"；有对象而这次显式清空
            # （name = null 且 name_given）就写成空串，随后的 sync 会把它删掉
            if node is None:
                continue
            text = ""
        else:
            text = figure.UNNAMED if name is None else name
        if node is not None and vc_file.text_info(node)["text"] != text:
            ops.append({"op": "set_text", "id": node["id"], "text": text})
            renamed.append("%d=%s" % (j, name if name is not None else "?"))
    if renamed:
        lines.append("泳道名：%s" % "，".join(renamed))

    meta_node, old_meta = vc_file.doc_meta(document)
    merged = dict(old_meta or {})
    merged["lane_names"] = names
    merged["prev_centres_cm"] = [round(_top_centre(ln), 4) for ln in lanes]
    merged["bands"] = [[float(b["mw"]), float(b["y_cm"])] for b in bands]
    if data["marker_lane"] is None:
        merged["no_marker"] = True
        merged["marker_lane"] = None
    elif merged.get("no_marker"):
        merged.pop("no_marker", None)
        merged["marker_lane"] = int(data["marker_lane"])
    if data["low_confidence"]:
        # 源导出是低置信：目标也标低置信；导入永远不“证明”标定，false 也不清除目标已有的标记
        mc = dict(merged.get("marker_confidence") or {})
        mc.update(ok=False, gate=mc.get("gate") or "workbench import：源导出标低置信")
        mc.setdefault("picked", None)
        mc.setdefault("need", None)
        mc.setdefault("notes", [])
        merged["marker_confidence"] = mc
    overrides = data.get("_peak_overrides") if isinstance(data.get("_peak_overrides"), dict) else None
    if overrides is not None:
        if overrides:
            merged["peak_overrides"] = overrides
        else:
            merged.pop("peak_overrides", None)
    if merged != old_meta:
        if meta_node is None:
            raise RuntimeError("文档没有 ep-meta 文字对象 —— 无法重定泳道名 / 低置信标记；先 render 或 sync 一次")
        ops.append({"op": "set_text", "id": meta_node["id"],
                    "text": json.dumps(merged, ensure_ascii=False, separators=(",", ":"))})
    return ops, merged, lines, warns


def _top_centre(ln):
    """泳道在胶顶那一行（左右首锚点）的中点 x（cm）：与 add_workbench / _assemble 的 prev_centres 同口径。"""
    return (workbench.side_points(ln, "left")[0][0] + workbench.side_points(ln, "right")[0][0]) / 2.0


def _spec_pt(sp, X, Y):
    """plan 里的厘米 spec → sync_exec 用的 pt spec（折线逐点换算）。"""
    if sp["kind"] == "polyline":
        return dict(sp, points=[[X(x), Y(y)] for x, y in sp["points"]])
    return dict(sp, a=[X(sp["a"][0]), Y(sp["a"][1])], b=[X(sp["b"][0]), Y(sp["b"][1])])


# ---------------------------------------------------------------- 导入命令

def _load_json(path):
    if not os.path.exists(path):
        raise RuntimeError("找不到导入文件 %s" % path)
    if os.path.isdir(path):
        raise RuntimeError("导入路径是目录，不是 JSON 文件：%s" % path)
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except ValueError as e:
        raise ValueError("导入文件不是合法 JSON：%s（%s）" % (path, e))


def cmd_import(args):
    """`epcraft workbench import DOC --input PATH [--no-sync] [--dpi DPI] [--port PORT]`。"""
    no_sync = getattr(args, "no_sync", False)
    sync = getattr(args, "sync", None)
    if not no_sync and not callable(sync):
        raise RuntimeError("workbench import 需要 sync 处理函数（由 canvas_cli.add_commands 注入 args.sync）")
    path = _abs_doc(args.doc)
    with locks.document_lock(path):
        return _import_locked(args, path, no_sync, sync)


def _import_locked(args, path, no_sync, sync):
    data = _load_json(os.path.abspath(args.input))
    client, document = _live_document(path, getattr(args, "port", None) or vc_control.default_port(), launch=True)
    model, notes = _read_model(document)
    for n in notes:
        print("[i] %s" % n)
    clean = validate_export(data, model)
    ops, _meta, lines, warns = plan_import(document, model, clean)
    for w in warns:
        print("[!] %s" % w)
    for line in lines:
        print("[i] %s" % line)
    if ops:
        from ..vc import sync as sync_exec
        done = sync_exec.apply_ops_live(client, ops, document, label=LABEL)
        print("[i] 已写入：%s（一个撤销步「%s」，⌘Z 可整体撤回）" % (sync_exec.describe(done), LABEL))
    else:
        print("[i] 文档已经是最新的（0 个改动）")
    if no_sync:
        print("[i] 未 sync（--no-sync）：改动在 VectorCraft 里还没存盘")
        return 0
    return sync(argparse.Namespace(doc=path, port=getattr(args, "port", None) or vc_control.default_port(),
                                   dpi=getattr(args, "dpi", 300), dry_run=False, reset_peaks=None))


# ---------------------------------------------------------------- CLI（canvas_cli 负责注册；这里给旧式/自检用）
def add_parsers(lanes_sub, sync=None):
    """旧式路径的注册入口（canvas_cli 不用它）；sync 同 cmd_import 的 args.sync。"""
    we = lanes_sub.add_parser("export", help="把 02 - Lanes 的泳道/带数据导出为带版本的 JSON")
    we.add_argument("doc")
    we.add_argument("--out", help="JSON 输出路径（省略 = stdout）")
    we.add_argument("--port", type=int, default=vc_control.default_port())
    we.set_defaults(func=cmd_export)
    wi = lanes_sub.add_parser("import", help="从 JSON 恢复 02 - Lanes 数据并校验后再写入")
    wi.add_argument("doc")
    wi.add_argument("--input", required=True)
    wi.add_argument("--no-sync", action="store_true")
    wi.add_argument("--dpi", type=int, default=300)
    wi.add_argument("--port", type=int, default=vc_control.default_port())
    wi.set_defaults(func=cmd_import, sync=sync)
    return lanes_sub
