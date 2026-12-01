#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""layout —— 五块画板的纯几何布局与离线重排（不碰 CLI、不启动 VectorCraft）。

    BOARDS                   五块画板的名字与顺序（文件里的顺序就是编号 01–05）
    BOARD_GAP                左列相邻画板之间的间距（pt）
    DEFAULT_SIZE             画板缺省尺寸 (300, 240) pt
    layout_rects(sizes)      {name: (w, h)} → {name: (x, y, w, h)}
    reflow(document)         按名字找回五块画板、保持尺寸就地重排（幂等）
    board_rect / set_board_rect     与 workflow.document 的同名函数口径一致
    assert_no_overlap(rects)        任意两块画板不重叠（测试用）

布局来自 spec `docs/specs/five-canvas-quad-rectification.md` §1.1 / §1.2：左列 x = 0，
自上而下 Crop → Lanes → Transformation → Figure（两两间隔 BOARD_GAP）；Profiles 放在左列
最宽画板的右侧、与 Crop 一样从 y = 0 起。坐标单位 pt，y 向下增大。

本模块不 import workflow 里的其它模块 —— `workflow.document` 反过来依赖这里的 BOARDS /
画板工具，避免循环 import。
"""


BOARDS = ("Crop", "Lanes", "Transformation", "Figure", "Profiles")
BOARD_GAP = 36.0
DEFAULT_SIZE = (300.0, 240.0)


def _document(doc):
    """document 或 builder → document。"""
    return doc["top"]["document"] if "top" in doc else doc


def board_rect(document, name):
    """画板 rect → (x, y, w, h)；文档或 builder 都收，没有这块画板 → RuntimeError。"""
    for ab in _document(document).get("artboards") or []:
        if ab.get("name") == name:
            r = ab["rect"]
            return (r["x0"], r["y0"], r["x1"] - r["x0"], r["y1"] - r["y0"])
    raise RuntimeError("文档里没有 %s 画板" % name)


def set_board_rect(doc, name, rect):
    """改画板矩形（pt），返回画板 dict；只动这一块。文档或 builder 都收。"""
    document = _document(doc)
    for ab in document.get("artboards") or []:
        if ab.get("name") == name:
            x, y, w, h = (float(v) for v in rect)
            ab["rect"] = {"x0": x, "y0": y, "x1": x + w, "y1": y + h}
            return ab
    raise RuntimeError("文档里没有 %s 画板" % name)


def layout_rects(sizes):
    """按 §1.2 算五块画板的 rect：{name: (w, h)} → {name: (x, y, w, h)}。

    sizes 里缺的名字用 DEFAULT_SIZE；左列四块按 BOARDS 顺序自上而下叠，Profiles 放在
    左列最宽画板的右侧、y = 0。尺寸原样保留（不裁剪、不缩放）。
    """
    sizes = sizes or {}
    rects = {}
    y = 0.0
    widths = []
    for name in BOARDS[:-1]:
        w, h = (float(v) for v in sizes.get(name, DEFAULT_SIZE))
        rects[name] = (0.0, y, w, h)
        widths.append(w)
        y += h + BOARD_GAP
    w, h = (float(v) for v in sizes.get(BOARDS[-1], DEFAULT_SIZE))
    rects[BOARDS[-1]] = (max(widths) + BOARD_GAP, 0.0, w, h)
    return rects


def reflow(document):
    """把文档里的五块画板就地重排（保持各自当前尺寸），返回 {name: (x, y, w, h)}。

    画板按**名字**找，不看文件里的先后顺序；缺一块就抛 RuntimeError 点名，并提示先跑
    `epcraft canvas init-canvas`。已经排好时写回的 rect 与原来相同（幂等）。
    """
    doc = _document(document)
    names = [ab.get("name") for ab in doc.get("artboards") or []]
    missing = [name for name in BOARDS if name not in names]
    if missing:
        raise RuntimeError("文档缺 %s 画板 —— 先跑 `epcraft canvas init-canvas <doc>`"
                           % " / ".join(missing))
    sizes = {name: board_rect(doc, name)[2:] for name in BOARDS}
    rects = layout_rects(sizes)
    for name in BOARDS:
        set_board_rect(doc, name, rects[name])
    return rects


def assert_no_overlap(rects):
    """任意两块画板都不重叠（只许边界相贴）；重叠就 AssertionError 点名这两块。"""
    items = list(rects.items())
    for i, (name_a, a) in enumerate(items):
        for name_b, b in items[i + 1:]:
            if (a[0] < b[0] + b[2] and b[0] < a[0] + a[2]
                    and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]):
                raise AssertionError("画板 %s 与 %s 重叠：%r / %r" % (name_a, name_b, a, b))


# ---------------------------------------------------------------- 内容随画板移动
#
# 只改画板 rect 不够：Figure 的胶段/标签、Transformation 的带/标签、Profiles 的曲线都
# 还在旧坐标上。这里按「图层 + 名字」把顶层对象归到五块画板，画板平移多少就跟着平移
# 多少；ep-meta 按 Lanes 底边重新落位（目标行把板拉高时尤其重要）。
#
# 已知边界：对象必须是顶层节点（组会整体移动）；跨画板的用户自画对象按图层归属，
# 不按几何中点猜——名字/图层才是本项目的绑定。

def _owner(layer_name, node, *, has_transformed=False):
    """顶层对象 → 画板名；None 表示不归布局管。"""
    name = node.get("name") or ""
    typ = (node.get("kind") or {}).get("type")
    if layer_name == "photo":
        return "Crop"
    if layer_name == "crop":
        return "Crop"
    if layer_name in ("lanes", "trimmed", "lane targets", "lane target labels"):
        return "Lanes"
    if layer_name == "transformed":
        return "Transformation"
    if layer_name == "profiles":
        return "Profiles"
    if layer_name == "ep-meta":
        return "Lanes"
    if layer_name == "gel":
        if name == "gel":
            return "Lanes"
        if name.startswith("gel seg "):
            return "Figure"
        return None
    if layer_name == "analysis":
        if name.startswith("t-tag"):
            return "Transformation"
        return "Lanes"
    if layer_name == "labels":
        # target 标签是 "label <数字>"；Figure 的泳道名标签不是这个形状。
        rest = name[len("label "):] if name.startswith("label ") else ""
        return "Lanes" if rest.isdigit() else "Figure"
    if layer_name in ("sample bands", "marker bands"):
        return "Transformation" if has_transformed else "Lanes"
    if layer_name == "figure":
        return "Figure"
    return None


def content_moves(document, old_rects, new_rects, *, has_transformed=None):
    """→ sync `move` ops：顶层对象按所属画板的 (dx, dy) 平移；ep-meta 跟 Lanes 底边。"""
    doc = _document(document)
    if has_transformed is None:
        has_transformed = any(n.get("name") == "transformed gel"
                              for lay in doc.get("layers") or []
                              for n in (lay.get("kind", {}).get("children") or []))
    deltas = {name: (new_rects[name][0] - old_rects[name][0],
                     new_rects[name][1] - old_rects[name][1]) for name in BOARDS}
    lane_dy = new_rects["Lanes"][1] + new_rects["Lanes"][3] - (old_rects["Lanes"][1] + old_rects["Lanes"][3])
    ops = []
    for lay in doc.get("layers") or []:
        lname = lay.get("name")
        for node in lay.get("kind", {}).get("children") or []:
            owner = _owner(lname, node, has_transformed=has_transformed)
            if owner is None:
                continue
            if lname == "ep-meta":
                dx = new_rects["Lanes"][0] - old_rects["Lanes"][0]
                dy = lane_dy
            else:
                dx, dy = deltas[owner]
            if abs(dx) < 1e-3 and abs(dy) < 1e-3:
                continue
            ops.append({"op": "move", "id": node["id"], "dx": dx, "dy": dy})
    return ops


def reflow_ops(document, *, sizes=None, has_transformed=None):
    """重排五块画板并把内容一起搬走 → sync ops（artboard + move），幂等。

    ``sizes`` 可覆盖某几块画板的尺寸（例如目标行把 Lanes 拉高）；缺省保持当前尺寸。
    调用方负责把这些 ops 放进一个 undo group；本函数不碰文件。
    """
    doc = _document(document)
    old = {name: board_rect(doc, name) for name in BOARDS}
    new_sizes = {name: old[name][2:] for name in BOARDS}
    if sizes:
        new_sizes.update({k: (float(v[0]), float(v[1])) for k, v in sizes.items()})
    new = layout_rects(new_sizes)
    ops = []
    for name in BOARDS:
        if any(abs(float(a) - float(b)) > 1e-3 for a, b in zip(new[name], old[name])):
            ops.append({"op": "artboard", "name": name, "rect": [float(v) for v in new[name]]})
    ops.extend(content_moves(doc, old, new, has_transformed=has_transformed))
    return ops
