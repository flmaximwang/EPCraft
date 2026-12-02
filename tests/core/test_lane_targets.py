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
    _check(vc_file.text_info(first)["text"] == "1", "标签文本：%r" % vc_file.text_info(first))
    _check(tlay.get("locked") is None, "目标层未锁定")
    _check(llay.get("locked") is True, "标签层锁定")


def test_standardize_prunes_out_of_range_targets():
    b, model = _builder()
    doc = b["top"]["document"]
    draft = lt.read_explicit_rows(doc, model, ROWS)
    tlay = vc_file.layer_by_name(doc, lt.TARGET_LAYER)
    for name in ("target 0", "target 6"):
        vc_file.lay_children(tlay).append(
            vc_file.polyline(b, name, lt.target_line_points(model, GX, GY, 0.5),
                             lt.TARGET_RGB, lt.TARGET_WIDTH))
    extra = {n["id"] for n in vc_file.lay_children(tlay)
             if n.get("name") in ("target 0", "target 6")}
    ops = lt.standardize_ops(doc, model, draft)
    _check(all(o["op"] == "delete" for o in ops), "只该删多余编号：%r" % ops)
    _check({o["id"] for o in ops} == extra, "删掉的应是 target 0/6：%r" % ops)


def _add_gel(b, gx=GX, gy=GY):
    lay = vc_file.add_layer(b, "gel")
    vc_file.lay_children(lay).append(
        {"id": 990001, "name": "gel",
         "kind": {"type": "image", "key": "imgtest", "width": 1, "height": 1,
                  "xf": [1.0, 0.0, 0.0, 1.0, gx, gy]}})
    return lay


def _add_guide_label(b, name, y):
    doc = b["top"]["document"]
    lay = vc_file.layer_by_name(doc, lt.LABEL_LAYER)
    node = vc_file.polyline(b, name, [(GX, y), (GX + 20.0, y)], lt.LABEL_RGB, 0.5)
    node["kind"]["guide"] = True
    vc_file.lay_children(lay).append(node)
    return node


def _names_by_id(doc):
    return {n["id"]: n.get("name") for _lid, n in vc_file.walk(doc)}


def test_sync_targets_creates_layer_and_lines():
    b = vc_file.new_doc("targets")
    vc_file.add_artboard(b, "Lanes", 0, 0, 300, 300)
    model = {"gel": {"width_cm": W_CM, "height_cm": H_CM},
             "frame": {"gel_x": GX, "gel_y": GY}}
    ops = lt.sync_target_ops(b["top"]["document"], model, ROWS)
    _check(ops and ops[0]["op"] == "layer" and ops[0]["name"] == lt.TARGET_LAYER,
           "缺层时先补 layer op：%r" % (ops[:1],))
    creates = [o for o in ops if o["op"] == "create"]
    _check(len(creates) == len(ROWS), "每行建一条：%d" % len(creates))
    _check([o["spec"]["name"] for o in creates] == ["target %d" % j for j in range(1, len(ROWS) + 1)],
           "编号顺序")
    for o, row in zip(creates, ROWS):
        _check(o["spec"]["points"] == lt.target_line_points(model, GX, GY, row),
               "创建点是胶面全宽：%r" % (o["spec"]["points"],))


def test_sync_targets_idempotent():
    b, model = _builder()
    _check(lt.sync_target_ops(b["top"]["document"], model, ROWS) == [], "几何未变 0 ops")


def test_sync_targets_prunes_extra_ordinals():
    b, model = _builder()
    doc = b["top"]["document"]
    names = _names_by_id(doc)
    ops = lt.sync_target_ops(doc, model, ROWS[:3])
    _check(all(o["op"] == "delete" for o in ops), "缩 K 只删线：%r" % ops)
    _check({names[o["id"]] for o in ops} == {"target 4", "target 5"},
           "应删 target 4/5：%r" % [names[o["id"]] for o in ops])


def test_sync_targets_replaces_broken_and_duplicate():
    b, model = _builder(dup=True)
    doc = b["top"]["document"]
    dup_ids = {n["id"] for n in vc_file.lay_children(vc_file.layer_by_name(doc, lt.TARGET_LAYER))
               if n.get("name") == "target 1"}
    ops = lt.sync_target_ops(doc, model, ROWS)
    deletes = [o for o in ops if o["op"] == "delete"]
    creates = [o for o in ops if o["op"] == "create"]
    _check({o["id"] for o in deletes} == dup_ids, "重复编号的两条都删：%r" % deletes)
    _check([o["spec"]["name"] for o in creates] == ["target 1"], "重复后重建一条")
    _check(len(ops) == len(dup_ids) + 1, "重复只影响 target 1：%r" % ops)

    b, model = _builder()
    doc = b["top"]["document"]
    node = lt.target_nodes(doc)[3]
    node["kind"]["path"]["subpaths"][0]["anchors"].append({"p": [GX, GY]})
    ops = lt.sync_target_ops(doc, model, ROWS)
    _check([o["op"] for o in ops] == ["delete", "create"], "坏形状删旧重建：%r" % ops)
    _check(ops[0]["id"] == node["id"] and ops[1]["spec"]["name"] == "target 3", "点名 target 3")


def test_sync_targets_reshapes_moved_line():
    b, model = _builder()
    doc = b["top"]["document"]
    node = lt.target_nodes(doc)[2]
    for a in node["kind"]["path"]["subpaths"][0]["anchors"]:
        a["p"][1] += 2.5
    ops = lt.sync_target_ops(doc, model, ROWS)
    _check(len(ops) == 1 and ops[0]["op"] == "anchors" and ops[0]["id"] == node["id"],
           "只 reshape 移动的 target 2：%r" % ops)
    anchors = ops[0]["subpaths"][0]["anchors"]
    pts = lt.target_line_points(model, GX, GY, ROWS[1])
    _check([(a["x"], a["y"]) for a in anchors] == [tuple(p) for p in pts], "reshape 回全宽水平")


def test_label_ops_prev_rows_marks_guide_stale():
    b, model = _builder()
    _add_gel(b)
    l2 = _add_guide_label(b, "label 2", GY + PT * ROWS[1])
    l2b = _add_guide_label(b, "label 2.1", GY + PT * ROWS[1] + 1.0)
    doc = b["top"]["document"]
    new_rows = ROWS[:1] + (ROWS[1] + 0.5,) + ROWS[2:]
    ops = lt.label_ops(doc, model, rows=new_rows, prev_rows=ROWS)
    deletes = {o["id"] for o in ops if o["op"] == "delete"}
    _check(deletes == {l2["id"], l2b["id"]}, "过期的 label 2 / 2.1 整组删：%r" % deletes)
    made = [o for o in ops if o["op"] == "create" and o["spec"]["name"] == "label 2"]
    _check(len(made) == 1, "重建 label 2 文本")
    _check(made[0]["spec"]["text"] == lt.label_text(2, new_rows[1]), "文本跟着新行")
    _check(abs(made[0]["spec"]["y"] - (GY + PT * new_rows[1] - 2.0)) < 1e-9, "y 也跟着新行")

    ops = lt.label_ops(doc, model, rows=ROWS)
    _check(not [o for o in ops if o["op"] == "delete"], "未拖动时 guide 标签不动：%r" % ops)


def test_label_ops_prunes_when_k_shrinks():
    b, model = _builder()
    _add_gel(b)
    l5 = _add_guide_label(b, "label 5", GY + PT * ROWS[4])
    l5b = _add_guide_label(b, "label 5.1", GY + PT * ROWS[4] + 1.0)
    l0 = _add_guide_label(b, "label 0", GY + 1.0)
    doc = b["top"]["document"]
    ops = lt.label_ops(doc, model, rows=ROWS[:3], prev_rows=ROWS)
    deletes = {o["id"] for o in ops if o["op"] == "delete"}
    _check(deletes == {l5["id"], l5b["id"], l0["id"]}, "label 5 / 5.1 / 0 都应剪掉：%r" % deletes)
    made = [o["spec"]["name"] for o in ops if o["op"] == "create"]
    _check(made == ["label 1", "label 2", "label 3"], "只补 1..3：%r" % made)


def test_label_ops_idempotent_and_moves_text_y():
    b, model = _builder()
    _add_gel(b)
    doc = b["top"]["document"]
    llay = vc_file.layer_by_name(doc, lt.LABEL_LAYER)
    made = {}
    for j, row in enumerate(ROWS, 1):
        node = vc_file.text(b, "label %d" % j, GX + 1.0, GY + PT * row - 2.0,
                            lt.label_text(j, row), size=lt.LABEL_SIZE, rgb=lt.LABEL_RGB,
                            justify="Left")
        vc_file.lay_children(llay).append(node)
        made[j] = node
    _check(lt.label_ops(doc, model) == [], "已就位时 0 ops")
    moved = ROWS[:1] + (ROWS[1] + 0.5,) + ROWS[2:]
    ops = lt.label_ops(doc, model, rows=moved, prev_rows=ROWS)
    deletes = [o for o in ops if o["op"] == "delete"]
    _check([o["id"] for o in deletes] == [made[2]["id"]], "文本 y 变化要删掉重建：%r" % ops)
    made2 = [o for o in ops if o["op"] == "create"]
    _check(len(made2) == 1 and abs(made2[0]["spec"]["y"] - (GY + PT * moved[1] - 2.0)) < 1e-9,
           "重建到新 y：%r" % made2)


# ---------------------------------------------------------------- 新增：读新增线 / 清理

def _target_layer(b):
    return vc_file.layer_by_name(b["top"]["document"], lt.TARGET_LAYER)


def _add_line(b, model, name, row):
    """往 ``lane targets`` 追加一条水平线（模拟用户在画布上新画 / 复制）。"""
    node = vc_file.polyline(b, name, lt.target_line_points(model, GX, GY, row),
                            lt.TARGET_RGB, lt.TARGET_WIDTH)
    vc_file.lay_children(_target_layer(b)).append(node)
    return node


def _expect_target_error(fn, *needles):
    try:
        fn()
    except lt.LaneTargetError as e:
        text = str(e)
        for needle in needles:
            _check(needle in text, "错误消息缺 %r：%s" % (needle, text))
        return e
    raise AssertionError("应当抛 LaneTargetError")


def _approx(a, b, tol=1e-9):
    _check(abs(a - b) <= tol, "%r != %r" % (a, b))


def test_extra_target_lines_unnumbered_out_of_range_and_duplicates():
    b, model = _builder()
    doc = b["top"]["document"]
    normal = lt.target_nodes(doc)
    unnamed = _add_line(b, model, "Path 1", 4.5)
    zero = _add_line(b, model, "target 0", 0.1)
    six = _add_line(b, model, "target 6", 5.5)
    dup2 = _add_line(b, model, "target 2", ROWS[1] + 0.5)
    got = {n["id"] for n in lt.extra_target_lines(doc, 5)}
    _check(got == {unnamed["id"], zero["id"], six["id"],
                   normal[2]["id"], dup2["id"]},
           "未编号 / 越界 / 重复编号（两条都算）都要列出：%r" % got)
    _check(lt.extra_target_lines(doc, 5) ==
           [n for n in vc_file.lay_children(_target_layer(b)) if n["id"] in got],
           "返回顺序按图层子对象顺序")
    clean_b, _clean_model = _builder()
    _check(lt.extra_target_lines(clean_b["top"]["document"], 5) == [], "干净文档没有多余线")


def test_read_rows_with_additions_unnamed_and_k_plus_one():
    b, model = _builder()
    doc = b["top"]["document"]
    _add_line(b, model, "Path 1", 4.5)
    _add_line(b, model, "target 6", 5.5)
    d, extras = lt.read_rows_with_additions(doc, model)
    _check(d.anchor_count == 5 and d.complete, "应完整读到 K=5")
    for got, want in zip(d.rows_cm, ROWS):
        _approx(got, want)
    _check(tuple(p["id"] for p in d.paths) ==
           tuple(lt.target_nodes(doc)[j]["id"] for j in range(1, 6)),
           "原 1..K 的 path 按编号返回")
    _check(len(extras) == 2, "两条新增线：%r" % (extras,))
    _approx(extras[0], 4.5)
    _approx(extras[1], 5.5)
    _check(d.origin_pt == (GX, GY), "origin 取自 model.frame")


def test_read_rows_with_additions_duplicate_picks_closest_to_committed():
    b, model = _builder()
    doc = b["top"]["document"]
    original = lt.target_nodes(doc)[2]
    dup = _add_line(b, model, "target 2", ROWS[1] + 0.5)
    d, extras = lt.read_rows_with_additions(doc, model)
    _check(d.paths[1]["id"] == original["id"], "离 committed 最近的应保留为原 target 2")
    _check(len(extras) == 1, "剩余副本算新增：%r" % (extras,))
    _approx(extras[0], ROWS[1] + 0.5)

    # 原 target 2 被拖走，副本正好落在 committed 上 → 副本胜出
    b, model = _builder()
    doc = b["top"]["document"]
    moved = lt.target_nodes(doc)[2]
    for a in moved["kind"]["path"]["subpaths"][0]["anchors"]:
        a["p"][1] += 0.5 * PT
    dup = _add_line(b, model, "target 2", ROWS[1])
    d, extras = lt.read_rows_with_additions(doc, model)
    _check(d.paths[1]["id"] == dup["id"], "committed 高度上的副本应保留为原 target 2")
    _approx(d.rows_cm[1], ROWS[1])
    _check(len(extras) == 1 and abs(extras[0] - (ROWS[1] + 0.5)) < 1e-9,
           "被拖走的旧线算新增：%r" % (extras,))


def test_read_rows_with_additions_rejects_slant_and_bad_shape():
    b, model = _builder(slant={2: 0.01})
    _expect_target_error(lambda: lt.read_rows_with_additions(b["top"]["document"], model),
                         "倾斜", "target 2")

    b, model = _builder(slant={2: 0.01})
    _add_line(b, model, "Path 1", ROWS[2])
    bad = vc_file.polyline(b, "Path 2", [[GX, GY + 1.0], [GX + 10.0, GY + 2.0],
                                         [GX + 20.0, GY + 3.0]],
                           lt.TARGET_RGB, lt.TARGET_WIDTH)
    vc_file.lay_children(_target_layer(b)).append(bad)
    e = _expect_target_error(lambda: lt.read_rows_with_additions(b["top"]["document"], model),
                             "倾斜", "target 2", "2 锚点开放线", "2 条线")
    _check("Path 2" in str(e), "形状错误要点名节点：%s" % e)


def test_read_rows_with_additions_missing_empty_and_no_extras():
    b, model = _builder(missing={3})
    _expect_target_error(lambda: lt.read_rows_with_additions(b["top"]["document"], model),
                         "缺第 3 行", "共 5 行")

    b, model = _builder()
    vc_file.lay_children(_target_layer(b)).clear()
    _expect_target_error(lambda: lt.read_rows_with_additions(b["top"]["document"], model),
                         "缺第 1、2、3、4、5 行", "K=5")

    b, model = _builder()
    _expect_target_error(lambda: lt.read_rows_with_additions(b["top"]["document"], model),
                         "没有看到新增的水平线", "传 --y")

    b, model = _builder()
    model = {"gel": model["gel"], "frame": model["frame"]}
    _expect_target_error(lambda: lt.read_rows_with_additions(b["top"]["document"], model),
                         "没有 target-rows 映射")


def test_read_rows_with_additions_rejects_non_increasing_base_rows():
    b, model = _builder()
    doc = b["top"]["document"]
    nodes = lt.target_nodes(doc)
    for j, row in ((1, ROWS[1]), (2, ROWS[0])):
        for a in nodes[j]["kind"]["path"]["subpaths"][0]["anchors"]:
            a["p"][1] = GY + PT * row
    _expect_target_error(lambda: lt.read_rows_with_additions(doc, model),
                         "lane targets 必须严格递增", "第 1→2")


def test_sync_target_ops_prune_extra_only_when_asked():
    b, model = _builder()
    doc = b["top"]["document"]
    unnamed = _add_line(b, model, "Path 1", 4.5)
    zero = _add_line(b, model, "target 0", 0.1)
    ops = lt.sync_target_ops(doc, model, ROWS)
    _check([o["id"] for o in ops] == [zero["id"]], "默认只删越界编号：%r" % ops)
    _check(unnamed["id"] not in {o["id"] for o in ops}, "默认可保留未编号线")

    ops = lt.sync_target_ops(doc, model, ROWS, prune_extra=True)
    _check({o["id"] for o in ops} == {unnamed["id"], zero["id"]},
           "prune_extra=True 连未编号线一起删：%r" % ops)
    _check(all(o["op"] == "delete" for o in ops), "只发 delete")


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
