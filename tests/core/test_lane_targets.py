#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""目标线读取 / 标准化 / 编号联动（离线；不碰 VectorCraft）。"""

import copy

from epcraft.gel import lane_mapping, warp
from epcraft.vc import file as vc_file
from epcraft.workflow import lane_targets as lt

PT = vc_file.PT_PER_CM
GX, GY = 12.0, 34.0
W_CM, H_CM = 3.0, 5.0
ROWS = (0.15, 1.35, 2.70, 4.03, 5.2423)


def _check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def _lanes(k=5, width=W_CM, height=H_CM):
    xs = [0.0, width / 2.0, width]
    out = []
    for i in range(2):
        left = [(xs[i], height * j / (k - 1)) for j in range(k)]
        right = [(xs[i + 1], height * j / (k - 1)) for j in range(k)]
        out.append({"left_points": left, "right_points": right})
    return out


def _builder(rows=ROWS, *, slant=None, missing=None, xshift=None, dup=False):
    b = vc_file.new_doc("targets")
    vc_file.add_artboard(b, "Lanes", 0, 0, 300, 300)
    tlay = vc_file.add_layer(b, lt.TARGET_LAYER, printable=False)
    vc_file.add_layer(b, lt.LABEL_LAYER, printable=False, locked=True)
    k = len(rows)
    for j, row in enumerate(rows, 1):
        if missing and j in missing:
            continue
        pts = lt.target_line_points({"gel": {"width_cm": W_CM}}, GX, GY, row)
        if xshift:
            pts = [[pts[0][0] + xshift, pts[0][1]], [pts[1][0] - xshift, pts[1][1]]]
        if slant and j in slant:
            pts[1][1] += slant[j]
        vc_file.lay_children(tlay).append(
            vc_file.polyline(b, "%s%d" % (lt.TARGET_PREFIX, j), pts, lt.TARGET_RGB, lt.TARGET_WIDTH))
        if dup and j == 1:
            vc_file.lay_children(tlay).append(
                vc_file.polyline(b, "%s1" % lt.TARGET_PREFIX, pts, lt.TARGET_RGB, lt.TARGET_WIDTH))
    model = {"gel": {"width_cm": W_CM, "height_cm": H_CM},
             "meta": {"lane_mapping": lane_mapping.new_mapping(k, rows)},
             "frame": {"gel_x": GX, "gel_y": GY},
             "lanes": _lanes(k)}
    return b, model


def _read(b, model):
    return lt.read_rows(b["top"]["document"], model)


def test_round_trip_exact():
    b, model = _builder()
    d = _read(b, model)
    _check(d.rows_cm == tuple(ROWS), "规范行应逐位等于 committed：%r" % (d.rows_cm,))
    _check(all(d.canonical), "规范线应命中 canonical：%r" % (d.canonical,))
    _check(d.complete and d.missing == (), "应完整")


def test_horizontal_legal_and_normalized():
    b, model = _builder(xshift=17.0)
    d = _read(b, model)
    _check(d.rows_cm == tuple(ROWS), "水平移动不影响高度")
    ops = lt.standardize_ops(b["top"]["document"], model, d)
    _check(len(ops) == len(ROWS), "每条水平移动的线都要标准化：%d" % len(ops))
    _check(all(o["op"] == "anchors" for o in ops), "标准化用 anchors op")
    for op in ops:
        anchors = op["subpaths"][0]["anchors"]
        _check(anchors[0]["x"] == GX, "左端回到胶面左边")
        _check(anchors[1]["x"] == GX + W_CM * PT, "右端回到胶面右边")


def test_slant_rejected_by_strict():
    b, model = _builder(slant={2: 0.01})
    try:
        _read(b, model)
    except lt.LaneTargetError as e:
        _check("倾斜" in str(e) and "target 2" in str(e), "倾角错误应点名：%s" % e)
    else:
        raise AssertionError("倾斜线应拒绝")


def test_missing_and_duplicate_rejected():
    b, model = _builder(missing={3})
    try:
        _read(b, model)
    except lt.LaneTargetError as e:
        _check("缺第 3" in str(e), "缺线应点名：%s" % e)
    else:
        raise AssertionError("缺线应拒绝")
    b, model = _builder(dup=True)
    try:
        _read(b, model)
    except lt.LaneTargetError as e:
        _check("两条" in str(e), "重名应拒绝：%s" % e)
    else:
        raise AssertionError("重名应拒绝")


def test_explicit_recovers_slant_and_missing():
    b, model = _builder(slant={2: 0.01}, missing={4})
    d = lt.read_explicit_rows(b["top"]["document"], model, ROWS)
    _check(d.rows_cm == tuple(ROWS), "显式数组优先")
    _check(d.missing == (4,), "缺第 4 行的 path")
    ops = lt.standardize_ops(b["top"]["document"], model, d)
    ops4 = [o for o in ops if o["op"] == "create" and o["spec"]["name"] == "target 4"]
    _check(len(ops4) == 1, "缺失行应创建")
    ops2 = [o for o in ops if o.get("id") == d.paths[1]["id"]]
    _check(len(ops2) == 1 and ops2[0]["op"] == "anchors", "斜行应按显式值替换")


def test_standardize_zero_ops_when_canonical():
    b, model = _builder()
    d = _read(b, model)
    _check(lt.standardize_ops(b["top"]["document"], model, d) == [], "规范线重跑 0 ops")


def test_small_true_drag_changes_digest_inputs():
    b, model = _builder()
    doc = b["top"]["document"]
    node = lt.target_nodes(doc)[2]
    anchors = node["kind"]["path"]["subpaths"][0]["anchors"]
    for a in anchors:
        a["p"][1] += 0.02
    d = _read(b, model)
    _check(not d.canonical[1], "微小真实拖动不应被当成 committed")
    _check(d.rows_cm[1] != ROWS[1], "微小拖动必须改变行值")
    # 线本身已经是全宽水平线：拖动只改行值/摘要，不需要几何 op。
    _check(d.rows_cm[1] != ROWS[1], "微小拖动要进入行值，驱动新摘要")


def test_source_highlight_by_ordinal():
    b, model = _builder()
    pts = lt.source_anchor_points(model, 3)
    _check(len(pts) == 3, "三条共享分隔线各一个锚点")
    _check(pts[1][0] == 1.5 and pts[1][1] == 2.5, "中间分隔线第 3 锚点坐标：%r" % (pts[1],))
    crosses = lt.highlight_points(model, 3, GX, GY)
    _check(len(crosses) == 3 and len(crosses[0]) == 2, "每个源锚点一个十字（两段子路径）")
    mid = (crosses[1][0][0][0] + crosses[1][0][1][0]) / 2.0
    _check(abs(mid - (GX + vc_file.PT_PER_CM * 1.5)) < 1e-9,
           "高亮必须把 cm 源坐标换算到文档 pt：%r" % (crosses[1][0],))


def test_board_extends_for_tall_targets():
    b, model = _builder()
    _check(lt.target_board_height_cm(model, (1.0, 2.0)) == 5.0, "不超过胶面时保持胶面高")
    _check(abs(lt.target_board_height_cm(model, (1.0, 7.5)) - 7.5) < 1e-12, "超过胶面时向下延伸")


def test_labels_and_layers():
    b, model = _builder()
    doc = b["top"]["document"]
    tlay, llay = lt.ensure_layers(b)
    vc_file.lay_children(tlay).clear()
    vc_file.lay_children(llay).clear()
    lt.write_targets(b, model, GX, GY)
    _check(len(vc_file.lay_children(tlay)) == len(ROWS), "目标线数量")
    _check(len(vc_file.lay_children(llay)) == len(ROWS), "标签数量")
    first = vc_file.lay_children(llay)[0]
    _check(vc_file.text_info(first)["text"] == "目标 1 · 0.1500 cm", "标签文本：%r" % vc_file.text_info(first))
    _check(tlay.get("locked") is None, "目标层未锁定")
    _check(llay.get("locked") is True, "标签层锁定")


def run():
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    print("lane-targets: %d tests ok" % n)
    return n


if __name__ == "__main__":
    run()
