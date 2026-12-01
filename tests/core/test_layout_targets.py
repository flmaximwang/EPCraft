#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""五画板内容随画板重排（离线）。"""

from epcraft.vc import file as vc_file
from epcraft.workflow import layout as wlayout

PT = vc_file.PT_PER_CM


def _check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def _doc():
    b = vc_file.new_doc("layout")
    for name in wlayout.BOARDS:
        w, h = (300.0, 240.0)
        if name == "Lanes":
            h = 400.0
        vc_file.add_artboard(b, name, 0, 0, w, h)
    # 先按当前尺寸排一遍，保证旧 rect 一致。
    wlayout.reflow(b)

    gel = vc_file.add_layer(b, "gel", printable=False)
    vc_file.lay_children(gel).append(vc_file.polyline(b, "gel", [(10, 10), (20, 10)]))
    vc_file.lay_children(gel).append(vc_file.polyline(b, "gel seg 1", [(30, 30), (40, 30)]))
    labels = vc_file.add_layer(b, "labels", printable=False)
    vc_file.lay_children(labels).append(vc_file.text(b, "label 1", 10, 10, "目标 1"))
    vc_file.lay_children(labels).append(vc_file.text(b, "L1", 10, 10, "L1"))
    analysis = vc_file.add_layer(b, "analysis", printable=False)
    vc_file.lay_children(analysis).append(vc_file.text(b, "tag 1", 10, 10, "1"))
    vc_file.lay_children(analysis).append(vc_file.text(b, "t-tag 1", 10, 10, "1"))
    meta = vc_file.add_layer(b, "ep-meta", printable=False, locked=True)
    vc_file.lay_children(meta).append(vc_file.text(b, "ep-meta", 0, 0, "{}"))
    return b


def test_reflow_ops_moves_owned_objects_only():
    b = _doc()
    doc = b["top"]["document"]
    old = {n: wlayout.board_rect(doc, n) for n in wlayout.BOARDS}
    # Lanes 加高 100 pt：下面四块画板下移 100，Lanes 内对象不动（原点仍在左上）。
    sizes = {"Lanes": (old["Lanes"][2], old["Lanes"][3] + 100.0)}
    ops = wlayout.reflow_ops(doc, sizes=sizes, has_transformed=False)
    arts = {o["name"]: o["rect"] for o in ops if o["op"] == "artboard"}
    _check(arts["Lanes"][3] == old["Lanes"][3] + 100, "Lanes artboard 加高")
    _check(arts["Transformation"][1] == old["Transformation"][1] + 100, "Transformation 下移")
    moves = {(o["id"], round(o["dx"], 6), round(o["dy"], 6)) for o in ops if o["op"] == "move"}
    by_name = {n.get("name"): n["id"] for _, n in vc_file.walk(doc)}
    _check((by_name["gel"], 0.0, 0.0) not in moves, "Lanes 内 gel 不动")
    _check((by_name["gel seg 1"], 0.0, 100.0) in moves, "Figure 胶段下移")
    _check((by_name["L1"], 0.0, 100.0) in moves, "Figure 标签下移")
    _check((by_name["label 1"], 0.0, 0.0) not in moves, "目标标签不动")
    _check((by_name["t-tag 1"], 0.0, 100.0) in moves, "Transformation 标签下移")
    _check((by_name["tag 1"], 0.0, 0.0) not in moves, "Lanes 分析标签不动")
    _check((by_name["ep-meta"], 0.0, 100.0) in moves, "ep-meta 跟 Lanes 底边")


def test_reflow_ops_idempotent():
    b = _doc()
    doc = b["top"]["document"]
    _check(wlayout.reflow_ops(doc, has_transformed=False) == [], "已排好 → 0 ops")


def run():
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    print("layout-targets: %d tests ok" % n)
    return n


if __name__ == "__main__":
    run()
