#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_layout：五画板布局（workflow.layout）的纯数学、reflow 幂等与缺板报错。"""
from epcraft.vc import file as vc_file
from epcraft.workflow import document as wdoc
from epcraft.workflow import layout


def _check(cond, msg):
    """失败就抛 AssertionError —— 单跑与 python -m tests 都必须变红。"""
    if not cond:
        raise AssertionError(msg)
    return 1


def _doc_with(rects):
    """造一个只有画板的文档 builder（rects: {name: (x, y, w, h)}，按 dict 顺序加）。"""
    builder = vc_file.new_doc("layout")
    for name, (x, y, w, h) in rects.items():
        vc_file.add_artboard(builder, name, x, y, w, h)
    return builder


def run():
    ok = 0

    # 1) 左列四块竖排：x 全为 0，y 依次是 0、h0+gap、h0+gap+h1+gap、…
    sizes = {"Crop": (300.0, 240.0), "Lanes": (320.0, 200.0),
             "Transformation": (280.0, 260.0), "Figure": (300.0, 220.0),
             "Profiles": (260.0, 180.0)}
    rects = layout.layout_rects(sizes)
    y, left_ok, left_err = 0.0, True, ""
    for name in ("Crop", "Lanes", "Transformation", "Figure"):
        w, h = sizes[name]
        if rects[name] != (0.0, y, w, h):
            left_ok, left_err = False, "%s = %r，应为 %r" % (name, rects[name], (0.0, y, w, h))
        y += h + layout.BOARD_GAP
    ok += _check(left_ok, "左列四块没有按 x=0 自上而下叠：%s；全部 rect = %r" % (left_err, rects))

    # 2) Profiles 在左列最宽画板右侧（max(widths) + gap）、y = 0
    x_prof = max(sizes[n][0] for n in ("Crop", "Lanes", "Transformation", "Figure")) + layout.BOARD_GAP
    ok += _check(rects["Profiles"] == (x_prof, 0.0, 260.0, 180.0),
                 "Profiles 摆位不对：%r（应为 (x=%r, y=0, 260, 180)）" % (rects["Profiles"], x_prof))

    # 3) 任意两块画板不重叠；重叠的输入必须被抓到
    ok += _check(layout.assert_no_overlap(rects) is None, "自算的五块画板有重叠：%r" % (rects,))
    try:
        layout.assert_no_overlap({"A": (0.0, 0.0, 10.0, 10.0), "B": (5.0, 5.0, 10.0, 10.0)})
    except AssertionError as e:
        ok += _check("A" in str(e) and "B" in str(e), "重叠断言没点名两块画板：%s" % e)
    else:
        raise AssertionError("assert_no_overlap 没抓到重叠的 A / B")

    # 4) 缺省尺寸用 DEFAULT_SIZE；默认布局 y 依次 0 / 276 / 552 / 828，Profiles 贴最右
    rects = layout.layout_rects({})
    ok += _check(all(rects[n][2:] == layout.DEFAULT_SIZE for n in layout.BOARDS),
                 "缺省尺寸不是 DEFAULT_SIZE：%r" % (rects,))
    ys = [rects[n][1] for n in ("Crop", "Lanes", "Transformation", "Figure")]
    ok += _check(ys == [0.0, 276.0, 552.0, 828.0], "默认布局的 y 不对：%r" % (ys,))
    ok += _check(rects["Profiles"] == (layout.DEFAULT_SIZE[0] + layout.BOARD_GAP, 0.0) + layout.DEFAULT_SIZE,
                 "默认布局的 Profiles 摆位不对：%r" % (rects["Profiles"],))
    ok += _check(layout.assert_no_overlap(rects) is None, "默认布局有重叠：%r" % (rects,))

    # 5) reflow：先打乱五块画板的位置，按名字找回、保持各自尺寸重排
    scrambled = {
        "Profiles": (700.0, 500.0, 260.0, 180.0),
        "Figure": (120.0, 900.0, 300.0, 220.0),
        "Transformation": (40.0, 300.0, 280.0, 260.0),
        "Lanes": (500.0, 40.0, 320.0, 200.0),
        "Crop": (900.0, 700.0, 300.0, 240.0),
    }
    doc = _doc_with(scrambled)
    got = layout.reflow(doc)
    want = layout.layout_rects({n: scrambled[n][2:] for n in layout.BOARDS})
    ok += _check(got == want, "reflow 返回的 rect 不对：%r（应为 %r）" % (got, want))
    actual = {n: wdoc.board_rect(doc, n) for n in layout.BOARDS}
    ok += _check(actual == want, "reflow 没把 rect 写回文档：%r（应为 %r）" % (actual, want))

    # 6) 幂等：再调一次，返回值与文档里的 rect 都不变
    again = layout.reflow(doc)
    after = {n: wdoc.board_rect(doc, n) for n in layout.BOARDS}
    ok += _check(again == got and after == want,
                 "reflow 不幂等：%r / %r（第一次 %r / %r）" % (again, after, got, want))

    # 7) 缺画板：RuntimeError，消息里点名缺的那块并提示 init-canvas
    broken = _doc_with(scrambled)
    broken["top"]["document"]["artboards"] = [
        ab for ab in broken["top"]["document"]["artboards"] if ab["name"] != "Figure"]
    try:
        layout.reflow(broken)
    except RuntimeError as e:
        ok += _check("Figure" in str(e) and "init-canvas" in str(e),
                     "缺画板的报错没点名 Figure / 下一步：%s" % e)
    else:
        raise AssertionError("缺 Figure 画板时 reflow 没抛 RuntimeError")

    # 8) document.BOARDS 与 layout.BOARDS 是同一份（顺序即文件里的编号）
    ok += _check(wdoc.BOARDS == layout.BOARDS,
                 "document.BOARDS 与 layout.BOARDS 不一致：%r / %r" % (wdoc.BOARDS, layout.BOARDS))
    ok += _check(layout.BOARDS == ("Crop", "Lanes", "Transformation", "Figure", "Profiles"),
                 "BOARDS 顺序不对：%r" % (layout.BOARDS,))

    print("test_layout %d/%d 通过" % (ok, ok))
    return ok


if __name__ == "__main__":
    run()
