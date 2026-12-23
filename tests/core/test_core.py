#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_core：不读用户文件的核心算法与文档回归测试。"""
import ast
import base64
import contextlib
import copy
import gzip
import io
import json
import os
import re
import shutil
import subprocess
import time

from epcraft import data_dir, package_root
from epcraft.config import load_gel_size
from epcraft.gel.area import compute, estimate_pitch_px
from epcraft.gfx.magick import MAGICK, _run, read_ppm, to_gray
from epcraft.gel.detect import bg_plane, components, detect_gel, ink_mask
from epcraft.gel.lanes import layout as lane_layout, parse_keep, strips as lane_strips
from epcraft.gfx.geometry import load_dims_after, rotate_pt, rotated_rect_bbox
from epcraft.gel.mw import build_cal, estimate, expand_marker_mws, format_report_v2, parse_mw, split_peak_note, write_v2
from epcraft.vc import file as vc_file
from epcraft.vc import control as vc_control
from epcraft.figure import workbench
from epcraft.gel import profiles
from epcraft.gel import wells as well_grid
from epcraft.figure import figure
from epcraft.vc import doc_edit
from epcraft.figure import workbench_io
from epcraft.workflow import layout as wlayout


def _import_direction_errors():
    """包内模块只许用相对 import，且不许 import 管线里更靠后的模块。

    用 ast 解析真正的 import 语句（不 grep 文本：注释/文档里提到模块名不算依赖）。
    返回违规列表，每条写明「哪个模块 import 了哪个」。
    """
    package = package_root()
    sources = {}
    for path in sorted(package.rglob("*.py")):
        parts = path.relative_to(package).with_suffix("").parts
        name = ".".join(parts[:-1] if path.name == "__init__.py" else parts)
        sources[name] = path
    local = {name.split(".")[0] for name in sources}
    # 管线：stage 1（gel.area）→ 泳道种子（gel.wells）→ 剖面/条带（gel.profiles）→ 模型（figure.workbench）
    #       → 会话与域状态（gel.session）→ 文档与 sync 计划（figure.figure）→ 控制口执行（vc.sync）
    #       → 画板过渡（workflow.document / config / detect / canvases / workbench / transitions / export /
    #         pipeline）→ CLI 胶水层（figure.workbench_io / cli.stages / cli.canvas）→ 入口（cli.gel_photo）。
    #       只许依赖前面的；sync 与各阶段流程的共同工具都从 gel.session 取。
    # densitometry 是离线定量链的第一段（报告 v2 → dens.json），只吃 gel.profiles 的报告、不碰画板；
    # 链的其余模块（plotting 渲染、cli.densitometry 参数）排在管线末尾：数学不许依赖它们。
    later = [
        "gel.wells", "gel.profiles", "densitometry", "figure.workbench",
        "gel.marker_redetect", "gel.session", "figure.figure",
        "vc.doc_edit", "vc.sync", "plotting", "cli.densitometry",
        "figure.workbench_io",
        "workflow.document", "workflow.config", "workflow.detect", "workflow.canvases",
        "workflow.workbench", "workflow.transitions", "workflow.export", "workflow.pipeline",
        "cli.stages", "cli.canvas", "cli.gel_photo",
    ]
    rules = {"gel.area": set(later), "gel.detect": set(later)}
    for i, mod in enumerate(later):
        rules[mod] = set(later[i + 1:])

    def _layer_key(m):
        top = m.split(".")[0]
        return top if top in ("densitometry", "plotting") else m

    trees = {name: ast.parse(path.read_text(encoding="utf-8"), str(path))
             for name, path in sources.items()}
    exports = {node.name for node in trees[""].body if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
    bad = []
    for mod, tree in trees.items():
        owner = mod if sources[mod].name == "__init__.py" else mod.rpartition(".")[0]
        context = ("epcraft" + ("." + owner if owner else "")).split(".")
        mod_layer = _layer_key(mod)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                absolute = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level:
                absolute = [node.module]
            elif isinstance(node, ast.ImportFrom):
                absolute = []
                if node.level > len(context):
                    bad.append(f"{mod}:{node.lineno} imports outside epcraft")
                    continue
                parts = context[1:len(context) - node.level + 1]
                parent = ".".join(parts + ([node.module] if node.module else []))
                names = [".".join(filter(None, (parent, alias.name))) for alias in node.names]
                targets = names if node.module is None else [parent, *(name for name in names if name in sources)]
                for name in targets:
                    if name not in sources and name not in exports:
                        bad.append(f"{mod}:{node.lineno} imports unknown local name {name!r}")
                    if _layer_key(name) in rules.get(mod_layer, set()):
                        bad.append(f"{mod}:{node.lineno} imports later module {name}")
            else:
                continue
            for name in absolute:
                top = name.split(".")[0]
                if top == "epcraft" or top in local:
                    bad.append(f"{mod}:{node.lineno} uses absolute local import {name}")
    return bad


def test_import_direction():
    bad = _import_direction_errors()
    assert not bad, "stage import 方向错了：" + "；".join(bad)


def run():
    import tempfile
    ok = 0

    # 1) PPM 解析
    d = b"P6\n# c\n3 1\n255\n" + bytes([1, 2, 3, 4, 5, 6, 7, 8, 9])
    w, h, body = _parse_ppm_for_test(d)
    assert (w, h, len(body)) == (3, 1, 9), (w, h, len(body))
    ok += 1

    # 2) magick -rotate 方向 + 本项目 rotate_pt 的矩阵一致（实测锚定，不是猜的）
    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "s.png")
        _run([MAGICK, "-size", "200x100", "xc:white", "-fill", "black",
              "-draw", "rectangle 0,0 20,10", src])
        rot = os.path.join(td, "r.png")
        _run([MAGICK, src, "-rotate", "10", rot])
        w, h, rgb = read_ppm(rot, None)
        g = to_gray(w, h, rgb)
        xs = [i % w for i in range(w * h) if g[i] < 100]
        ys = [i // w for i in range(w * h) if g[i] < 100]
        cxm, cym = sum(xs) / len(xs), sum(ys) / len(ys)
        # 原图中心 (100,50)、(20,10) 矩形中心 (10,5)；新画布中心 = (w/2, h/2)
        ex, ey = rotate_pt(10, 5, 100, 50, 10)
        ex, ey = ex + (w / 2.0 - 100.0), ey + (h / 2.0 - 50.0)
        assert abs(cxm - ex) < 2.0 and abs(cym - ey) < 2.0, ("rotate 方向/矩阵不符", (cxm, cym), (ex, ey))
        ok += 1

    # 4) 平面背景 + 暗度判据：亮背景上的暗块进 mask，块外不进；块大到块内没有背景像素也要成立
    w, h = 300, 300
    gray = bytearray([205] * (w * h))
    for y in range(60, 240):
        for x in range(60, 240):
            gray[y * w + x] = 180          # 假胶：比背景暗 25 灰阶
    blue = bytearray(w * h)
    plane = bg_plane(w, h, gray)[:3]
    m = ink_mask(w, h, gray, blue, plane, "dark")
    assert m[150 * w + 150] == 1 and m[10 * w + 10] == 0, (plane, m[150 * w + 150], m[10 * w + 10])
    assert m[62 * w + 62] == 1 and m[58 * w + 150] == 0
    # 蓝度判据：灰胶的蓝度≈0 ⇒ chroma 通道不该选中它
    m2 = ink_mask(w, h, gray, blue, plane, "chroma")
    assert m2[150 * w + 150] == 0
    ok += 1

    # 5) 连通域：最大的块胜出、贴边的不算、像素表对得上面积
    m = bytearray(w * h)
    for y in range(30, 70):
        for x in range(30, 70):
            m[y * w + x] = 1
    for x in range(0, 40):
        m[0 * w + x] = 1          # 贴边
    comps = components(m, w, h)
    assert comps[0][1] == (30, 30, 69, 69) and comps[0][0] == len(comps[0][2]) == 1600, comps[0][:2]
    ok += 1

    # 6) 旋转框 bbox 里 → 裁切后胶面仍是正的（用 magick 实跑校验：旋转 8° 的黑框 bbox 与预测差 < 3 px）
    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "s2.png")
        _run([MAGICK, "-size", "400x300", "xc:white", "-fill", "gray(40)",
              "-draw", "rectangle 120,90 320,240", src])
        info = detect_gel(src, 400)
        (W0, H0), (W1, H1) = load_dims_after(src, info["angle_vertical"])
        bb, _ = rotated_rect_bbox(info["rect_orig"], info["angle_vertical"], (W0, H0), (W1, H1))
        out = os.path.join(td, "o.png")
        cmd = [MAGICK, src, "-rotate", "%.4f" % info["angle_vertical"],
               "-crop", "%dx%d+%d+%d" % (int(bb[2] - bb[0]), int(bb[3] - bb[1]), int(bb[0]), int(bb[1])),
               "+repage", "-colorspace", "gray", "-depth", "8", "pgm:-"]
        d = _run(cmd)
        parts = d.split(b"\n", 3)
        cw, ch = map(int, parts[1].split())
        px = parts[3]
        dark = [i for i in range(cw * ch) if px[i] < 200]  # noqa: E501
        ys = [i // cw for i in dark]
        assert abs((min(ys) - 0) - 0) <= 3, "裁切上边留白异常 %s" % min(ys)
        assert abs((ch - 1 - max(ys)) - 0) <= 3, "裁切下边留白异常 %s" % (ch - 1 - max(ys))
        ok += 1

    # 17) 分子量：只在**相邻两条 marker 带之间**插值（禁止全局拟合）。
    #     marker 点上的值必须严格等于标签值；区间外不给数字；弯曲的梯子按局部斜率走，不被一条直线抹平。
    assert parse_mw("21/20 kD") == [21.0, 20.0] and parse_mw("250 kD") == [250.0] and parse_mw("M") == []
    # 17b) 出生即 MW（ep-bdt）：标签展开成 MW 槽位序列，数字按序填；数字不够 →
    #      尾部槽 None（不落线）+ 一条提示；数字有余 → 只用前 n 个。
    ents = [{"text": "100 kD"}, {"text": "21/20 kD", "rows": 2}, {"text": "10 kD"}]
    mws, notes = expand_marker_mws(ents, lambda e, d: dict(e))
    assert mws == [100.0, 21.0, 20.0, 10.0] and not notes, (mws, notes)
    mws, notes = expand_marker_mws([{"text": "100 kD"}, {"text": "50 kD", "rows": 3}], lambda e, d: dict(e))
    assert mws == [100.0, 50.0, None, None] and len(notes) == 1 and "只有 1 个" in notes[0], (mws, notes)
    mws, notes = expand_marker_mws([{"text": "21/20 kD"}], lambda e, d: dict(e))
    assert mws == [21.0] and notes and "只占 1 行" in notes[0], (mws, notes)
    # 17c) 劈峰提示：最小相邻间距 < 0.4 × 中位数 → 点名最可疑的一对；不并峰、不拦截。
    assert split_peak_note([1.0, 1.6, 2.3, 3.1]) is None
    note = split_peak_note([1.0, 1.1, 1.7, 2.4, 3.1])
    assert note and "识别条带偏多" in note and "y≈1.00" in note and "y≈1.10" in note, note
    assert split_peak_note([1.0, 1.1]) is None                    # 少于 3 条不比间距
    cal = build_cal([(y, 10 ** (2.0 - 0.05 * (y - 10))) for y in (10, 20, 30, 40)])
    assert "fit" not in cal, cal                                   # 标定里没有任何拟合曲线
    for y in (10, 20, 30, 40):                                     # 标记点上 = 标签值
        mw, ex = estimate(y, 100.0, [(100.0, cal)])
        assert abs(mw / 10 ** (2.0 - 0.05 * (y - 10)) - 1) < 1e-12 and not ex, (y, mw, ex)
    mw, ex = estimate(25, 100.0, [(100.0, cal)])                   # 两点之间 = 两点的 log 线性
    assert abs(mw - 10 ** (2.0 - 0.75)) < 1e-9 and not ex, (mw, ex)
    mw, ex = estimate(50, 100.0, [(100.0, cal)])                   # 范围外：不给数字
    assert mw is None and ex
    curve = build_cal([(1.0, 250.0), (2.0, 100.0), (4.0, 30.0), (5.0, 10.0)])   # 弯曲的梯子
    mw, _ = estimate(3.0, 100.0, [(100.0, curve)])
    assert abs(mw / (100.0 * 30.0) ** 0.5 - 1) < 1e-9, mw          # 100↔30 之间走它们自己的斜率
    mw, _ = estimate(4.5, 100.0, [(100.0, curve)])
    assert abs(mw / (30.0 * 10.0) ** 0.5 - 1) < 1e-9, mw           # 30↔10 之间同理
    ok += 1

    # 18) 强制预设闸门：crop probe 没给 --gel-size 必须在**跑检测之前**就失败。
    #     用一张不存在的图：真跑到 detect_gel 会报别的错，只有先过闸门才会是 spec 那一行。
    from epcraft.cli.gel_photo import main as gp_main
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        rc = gp_main(["crop", "probe", "/nonexistent/t1-gate-no-preset.png"])
    msg = err.getvalue()
    assert rc != 0 and "gel preset required (--gel-size FILE)" in msg, (rc, msg)
    ok += 1

    # 19) --gel-cm 不再是 --gel-size 的替代：只给 --gel-cm 同样被闸门挡下
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        rc = gp_main(["crop", "probe", "/nonexistent/t1-gate-gel-cm.png", "--gel-cm", "8x7"])
    msg = err.getvalue()
    assert rc != 0 and "gel preset required (--gel-size FILE)" in msg, (rc, msg)
    ok += 1

    # 20) 预设 schema：缺 lane_count 报错、不变式破坏报偏差、合法预设返回 dict 且 anchor 默认 bottom
    with tempfile.TemporaryDirectory() as td:
        good = {"name": "t", "width_cm": 8.6, "height_cm": 6.9,
                "lane_count": 15, "lane_pitch_cm": 0.565}
        p_good = os.path.join(td, "good.json")
        with open(p_good, "w", encoding="utf-8") as f:
            json.dump(good, f)
        gel = load_gel_size(p_good)
        assert isinstance(gel, dict) and gel["lane_count"] == 15 and gel["anchor"] == "bottom", gel

        bad = {k: v for k, v in good.items() if k != "lane_count"}
        p_bad = os.path.join(td, "no_lane_count.json")
        with open(p_bad, "w", encoding="utf-8") as f:
            json.dump(bad, f)
        try:
            load_gel_size(p_bad)
            raise AssertionError("缺 lane_count 没报错")
        except RuntimeError as e:
            assert "lane_count" in str(e), str(e)

        bad2 = dict(good, lane_pitch_cm=0.3)
        p_bad2 = os.path.join(td, "bad_pitch.json")
        with open(p_bad2, "w", encoding="utf-8") as f:
            json.dump(bad2, f)
        try:
            load_gel_size(p_bad2)
            raise AssertionError("不变式破坏没报错")
        except RuntimeError as e:
            s = str(e)
            assert "偏差" in s and "15" in s and "0.300" in s and "8.600" in s, s

        bad3 = dict(good, anchor="middle")
        p_bad3 = os.path.join(td, "bad_anchor.json")
        with open(p_bad3, "w", encoding="utf-8") as f:
            json.dump(bad3, f)
        try:
            load_gel_size(p_bad3)
            raise AssertionError("非法 anchor 没报错")
        except RuntimeError as e:
            assert "anchor" in str(e), str(e)

        # 随包预设自身必须过 schema/不变式（lane_count=15）
        shipped = data_dir() / "gel_size.json"
        if os.path.isfile(shipped):
            sg = load_gel_size(shipped)
            assert sg["lane_count"] == 15 and sg["anchor"] == "bottom", sg
    ok += 1

    # 21) stage 1：预设高比探测框高 3% / 8% → 胶面都按**预设**定高（不是照抄探测框）。
    #     高度容差 HEIGHT_TOL = 5%（spec §4.4）：+3% 不该有 warning（「只警告、不静默改图」的另一半），
    #     +8% 必须打 height warning（spec §8），两档一起钉住「形状跟预设」和「>5% 才警告」。
    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "stage1_gel.png")
        _run([MAGICK, "-size", "400x300", "xc:white", "-fill", "gray(40)",
              "-draw", "rectangle 120,90 320,240", src])
        info = detect_gel(src, 400)
        (W0, H0), (W1, H1) = load_dims_after(src, 0.0)
        bb, _ = rotated_rect_bbox(info["rect_orig"], 0.0, (W0, H0), (W1, H1))
        w_px, h_px = bb[2] - bb[0], bb[3] - bb[1]
        ppc = w_px / 6.0                              # 整块宽 6 cm 的定标（画布 px / cm）
        p3 = _t2_preset(6.0, h_px / ppc * 1.03)       # 预设高 = 探测框高 × 1.03
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ga3 = compute(info, p3, 0.0, pitch_px=ppc * p3["lane_pitch_cm"])
        got_h = ga3["gel_box"][3] - ga3["gel_box"][1]
        want_h = p3["height_cm"] * ppc
        assert abs(got_h - want_h) <= 0.01 * want_h, (got_h, want_h)
        assert abs(got_h / h_px - 1.03) <= 0.01, ("框高没跟着预设走", got_h, h_px)
        assert ga3["source"] == {"px_per_cm": "width", "height_cm": "preset", "box": "detect"}, \
            ga3["source"]
        assert "[!]" not in out.getvalue(), ("3% 在 5% 容差内，不该警告", out.getvalue())
        # +8%：超出 5% ⇒ 必须打 height warning（两个数都打出来），且形状仍跟预设（spec §8）
        p8 = _t2_preset(6.0, h_px / ppc * 1.08)
        out2 = io.StringIO()
        with contextlib.redirect_stdout(out2):
            ga8 = compute(info, p8, 0.0, pitch_px=ppc * p8["lane_pitch_cm"])
        msg = out2.getvalue()
        assert "[!]" in msg and "height" in msg and "%.2f" % p8["height_cm"] in msg, msg
        assert abs((ga8["gel_box"][3] - ga8["gel_box"][1]) - p8["height_cm"] * ppc) <= 0.01 * ppc
        ok += 1

        # 21b) 胶顶的齿：胶板上方立着一排高低不齐的齿（上样孔之间的胶，常被压弯）。
        #      探测框上缘必须落在胶板（孔底）上，不能落在齿中间；左右、下缘不受齿影响。
        src_t = os.path.join(td, "stage1_teeth.png")
        cmd = [MAGICK, "-size", "400x300", "xc:white", "-fill", "gray(40)",
               "-draw", "rectangle 100,120 300,260"]
        for i, x in enumerate(range(104, 296, 16)):
            top = (60, 90, 75, 105)[i % 4]               # 齿高参差 15~60 px
            cmd += ["-draw", "rectangle %d,%d %d,120" % (x, top, x + 11)]   # 齿占 3/4 宽
        cmd += [src_t]
        _run(cmd)
        it = detect_gel(src_t, 400)
        bt = it["bbox_analysis"]
        assert abs(bt[1] - 120) <= 2, ("上缘落在齿里了", bt)
        assert abs(bt[3] - 260) <= 2 and abs(bt[0] - 100) <= 2 and abs(bt[2] - 300) <= 2, bt
        ok += 1

        # 22) anchor：同一条探测框，bottom 保下边 / top 保上边 / center 保中心（±1 px）
        base = _t2_preset(6.0, h_px / ppc * 0.8)      # 比探测框矮 20%，三条边才分得开
        boxes = {}
        for anc in ("bottom", "top", "center"):
            with contextlib.redirect_stdout(io.StringIO()):
                boxes[anc] = compute(info, dict(base, anchor=anc), 0.0,
                                     pitch_px=ppc * base["lane_pitch_cm"])["gel_box"]
        face = base["height_cm"] * ppc
        for b in boxes.values():
            assert abs(b[0] - bb[0]) <= 1e-6 and abs(b[2] - bb[2]) <= 1e-6, (b, bb)   # x 不动
            assert abs((b[3] - b[1]) - face) <= 0.01 * face, (b, face)
        assert abs(boxes["bottom"][3] - bb[3]) <= 1, (boxes["bottom"], bb)
        assert abs(boxes["top"][1] - bb[1]) <= 1, (boxes["top"], bb)
        assert abs((boxes["center"][1] + boxes["center"][3]) / 2.0
                   - (bb[1] + bb[3]) / 2.0) <= 1, (boxes["center"], bb)
        ok += 1

        # 23) trim：bottom anchor、trim_top=0.3 → 高 = (height_cm − 0.3) × px_per_cm；下边不动
        p22 = _t2_preset(6.0, 6.0, trim_top=0.3)
        with contextlib.redirect_stdout(io.StringIO()):
            ga22 = compute(info, p22, 0.0, pitch_px=ppc * p22["lane_pitch_cm"])
        got22 = ga22["gel_box"][3] - ga22["gel_box"][1]
        want22 = (p22["height_cm"] - 0.3) * ppc
        assert abs(got22 - want22) <= 0.01 * want22, (got22, want22)
        assert abs(ga22["gel_box"][3] - bb[3]) <= 1, (ga22["gel_box"], bb)
        assert abs(ga22["height_cm"] - 5.7) < 1e-6, ga22["height_cm"]
        ok += 1

    # 24) 裁过的照片：gel_lanes=8 → 定标用 8 × lane_pitch_cm（不用整块 width_cm）；
    #     并验 estimate_pitch_px 的廉价估计（stage 1 的预估值，精度由 T3 的格点拟合复核）
    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "stage1_crop.png")
        _run([MAGICK, "-size", "400x300", "xc:white", "-fill", "gray(40)",
              "-draw", "rectangle 120,90 320,240", src])
        info = detect_gel(src, 400)
        (W0, H0), (W1, H1) = load_dims_after(src, 0.0)
        bb, _ = rotated_rect_bbox(info["rect_orig"], 0.0, (W0, H0), (W1, H1))
        w_px, h_px = bb[2] - bb[0], bb[3] - bb[1]
        vis_cm = 8 * 0.6
        ppc_lane = w_px / vis_cm
        # 高按「探测框高在泳道定标下对应的 cm」给，免得 height 核对先报一个假的偏差
        p23 = _t2_preset(8.6, h_px / ppc_lane, lane_count=8, lane_pitch_cm=0.6)
        with contextlib.redirect_stdout(io.StringIO()):
            ga23 = compute(info, p23, 0.0, gel_lanes=8, pitch_px=ppc_lane * 0.6)
        assert abs(ga23["px_per_cm"] - ppc_lane) <= 0.01 * ppc_lane, (ga23["px_per_cm"], ppc_lane)
        assert abs(ga23["px_per_cm"] - w_px / 8.6) > 0.5, ("用了整块 width_cm 定标？", ga23["px_per_cm"])
        assert ga23["source"]["px_per_cm"] == "lane_pitch", ga23["source"]
        assert abs(ga23["width_cm"] - vis_cm) < 1e-9, ga23["width_cm"]
        assert abs((ga23["gel_box"][3] - ga23["gel_box"][1]) - p23["height_cm"] * ppc_lane) <= 0.03 * ppc_lane
        assert all(c["ok"] for c in ga23["checks"]), ga23["checks"]

        # 竖向暗条纹（间距 30 px，分析尺度 = 原图）→ estimate_pitch_px ≈ 30
        src2 = os.path.join(td, "stage1_stripes.png")
        cmd = [MAGICK, "-size", "400x300", "xc:white", "-fill", "gray(180)",
               "-draw", "rectangle 100,80 340,260"]
        for x in (120, 150, 180, 210, 240):
            cmd += ["-fill", "gray(120)", "-draw", "rectangle %d,80 %d,260" % (x - 1, x + 1)]
        cmd += [src2]
        _run(cmd)
        est = estimate_pitch_px(detect_gel(src2, 400), 0.0)
        assert 27.0 <= est <= 33.0, est
        ok += 1

    # 25) import 方向：stage 只许依赖前面的 stage（用 ast，不听注释/文档里的模块名）
    test_import_direction()
    ok += 1

    # 30) stage 4 段边界：15 条、pitch 1.0 cm、胶 15 cm 的合成中心（1..15）。
    #     边界必须是**相邻中心的中点**（不是带边、不是固定半间距）；两端到胶缘。
    xs15 = [float(i) for i in range(1, 16)]
    seg = lane_strips([3, 4, 5], xs15, 15.0)
    assert len(seg) == 1 and seg[0]["lanes"] == [3, 4, 5], seg
    assert abs(seg[0]["src_x0_cm"] - 2.5) < 1e-9, seg      # (2+3)/2
    assert abs(seg[0]["src_x1_cm"] - 5.5) < 1e-9, seg      # (5+6)/2
    assert abs((seg[0]["src_x1_cm"] - seg[0]["src_x0_cm"]) - 3.0) < 1e-9, seg
    s12 = lane_strips([1, 2], xs15, 15.0)[0]
    assert abs(s12["src_x0_cm"] - 0.0) < 1e-9 and abs(s12["src_x1_cm"] - 2.5) < 1e-9, s12
    s1415 = lane_strips([14, 15], xs15, 15.0)[0]
    assert abs(s1415["src_x0_cm"] - 13.5) < 1e-9 and abs(s1415["src_x1_cm"] - 15.0) < 1e-9, s1415
    s15 = lane_strips([15], xs15, 15.0)[0]
    assert abs(s15["src_x1_cm"] - 15.0) < 1e-9, s15         # 最后一条 → 胶宽
    assert lane_strips([5, 3, 4, 4], xs15, 15.0)[0]["lanes"] == [3, 4, 5]
    ok += 1

    # 31) stage 4 两段版式：keep=[1,2,8,9] → 两段，第二段 dst = 第一段宽 + gap；总宽 = Σ段宽 + gap
    st2 = lane_strips([1, 2, 8, 9], xs15, 15.0)
    assert len(st2) == 2, st2
    assert abs((st2[0]["src_x1_cm"] - st2[0]["src_x0_cm"]) - 2.5) < 1e-9, st2
    assert abs((st2[1]["src_x1_cm"] - st2[1]["src_x0_cm"]) - 2.0) < 1e-9, st2
    st2, total2 = lane_layout(st2, 0.15)
    assert abs(st2[0]["dst_x0_cm"] - 0.0) < 1e-9, st2
    assert abs(st2[1]["dst_x0_cm"] - (2.5 + 0.15)) < 1e-9, st2
    assert abs(total2 - (2.5 + 2.0 + 0.15)) < 1e-9, total2
    # 单段：没有 gap
    st1, total1 = lane_layout(lane_strips([3, 4, 5], xs15, 15.0), 0.15)
    assert len(st1) == 1 and abs(st1[0]["dst_x0_cm"]) < 1e-9 and abs(total1 - 3.0) < 1e-9, (st1, total1)
    ok += 1

    # 32) --trim-lanes 语法：逗号/区间、去重升序；越界/空/反向区间/乱写都报错
    assert parse_keep("1,2,8-10", 15) == [1, 2, 8, 9, 10]
    assert parse_keep("3", 15) == [3]
    assert parse_keep(" 8 - 10 , 2 ", 15) == [2, 8, 9, 10]
    assert parse_keep("5,5,1", 15) == [1, 5]
    for bad in ("0", "16", "5-3", "", ",", "1,,2", "a", "1-"):
        try:
            parse_keep(bad, 15)
            raise AssertionError("--keep-lanes 非法却没报错：%r" % bad)
        except RuntimeError:
            pass
    ok += 1

    # 51) .vectorcraft 往返（V1）：三画板、四图层（含隐藏+锁定+不打印）、两条线、两段文字、
    #     同一张图被两个对象引用（其中一个在剪切组里）→ write → read：名字/旗标/几何/字节都不变，
    #     图片只存一份，next_id 大于所有 id，全文没有 link 键（内嵌，不链接）。
    with tempfile.TemporaryDirectory() as td:
        doc, png = _synth_vc_doc()
        path = vc_file.write(doc, os.path.join(td, "t.vectorcraft"))
        top, blobs = vc_file.read(path)
        d = top["document"]
        assert [a["name"] for a in d["artboards"]] == ["Figure", "Lanes", "Profiles"], d["artboards"]
        assert d["artboards"][1]["rect"] == {"x0": 340.0, "y0": 0.0, "x1": 640.0, "y1": 200.0}
        assert [l["name"] for l in d["layers"]] == ["gel", "lanes", "labels", "ep-meta"]
        assert vc_file.layer_flags(vc_file.layer_by_name(d, "gel")) == (True, True, True)
        assert vc_file.layer_flags(vc_file.layer_by_name(d, "lanes")) == (True, False, False)
        assert vc_file.layer_flags(vc_file.layer_by_name(d, "ep-meta")) == (False, True, False)
        lanes = vc_file.lay_children(vc_file.layer_by_name(d, "lanes"))
        assert [vc_file.line_ends(n) for n in lanes] == [((385.0, 30.0), (385.0, 180.0)),
                                                         ((400.0, 30.0), (400.0, 180.0))]
        assert all(n["kind"]["live"]["a"]["x"] == vc_file.line_ends(n)[0][0] for n in lanes)
        lab = vc_file.text_info(vc_file.lay_children(vc_file.layer_by_name(d, "labels"))[0])
        assert lab == {"text": "M", "x": 52.0, "y": 25.0, "angle": 0.0, "font": "Arial", "size": 8.0,
                       "color": "#ff0000", "justify": "Center"}, lab
        meta = vc_file.text_info(vc_file.lay_children(vc_file.layer_by_name(d, "ep-meta"))[0])
        assert json.loads(meta["text"]) == {"skill": "ep-craft", "px_per_cm": 47.2}, meta
        imgs = [n for _l, n in vc_file.walk(d) if n["kind"]["type"] == "image"]
        assert len(imgs) == 2 and len({n["kind"]["key"] for n in imgs}) == 1, imgs
        assert list(blobs) == [imgs[0]["kind"]["key"]] and blobs[imgs[0]["kind"]["key"]] == png
        grp = vc_file.lay_children(vc_file.layer_by_name(d, "gel"))[0]
        assert grp["name"] == "gel seg 1" and grp["kind"]["clip"] is True
        assert grp["kind"]["children"][0]["kind"]["clipping"] is True
        ids = [n["id"] for _l, n in vc_file.walk(d)] + [l["id"] for l in d["layers"]]
        assert len(ids) == len(set(ids)) and d["next_id"] > max(ids), (ids, d["next_id"])
        assert "link" not in set(_walk_keys(top)), "内嵌图不该带 link"
        assert not os.path.exists(path + ".tmp"), "原子写留下了临时文件"
    ok += 1

    # 52) 读三种编码（V1）：同一份内容分别存成 inline / \0VCBLOBS\0 容器 / gzip → loads 全相等；
    #     blob 区间越界要报错，不是静默截断。
    raw = vc_file.dumps(doc)
    top_i, blobs_i = vc_file.loads(raw)
    blob_top = json.loads(raw.decode("utf-8"))
    tail, off = b"", 0
    for k in sorted(blob_top["images"]):
        b = base64.b64decode(blob_top["images"][k].pop("data"))
        blob_top["images"][k]["blob"] = [off, len(b)]
        tail += b
        off += len(b)
    blob_raw = json.dumps(blob_top).encode() + b"\n" + vc_file.BLOB_MARK + tail
    for enc, r in (("blobs", blob_raw), ("gzip", gzip.compress(raw)), ("gzip+blobs", gzip.compress(blob_raw))):
        t2, b2 = vc_file.loads(r, enc)
        assert t2["document"] == top_i["document"], enc
        assert b2 == blobs_i, enc
    k0 = sorted(blob_top["images"])[0]
    blob_top["images"][k0]["blob"] = [0, len(tail) + 1]
    try:
        vc_file.loads(json.dumps(blob_top).encode() + b"\n" + vc_file.BLOB_MARK + tail)
        raise AssertionError("blob 越界没报错")
    except RuntimeError as e:
        assert "超出" in str(e), e
    ok += 1

    # 53) 字段齐全（V1，防 app 的严格加载器）：写出的每种对象的键路径 ⊇ 模板里同种对象的键路径
    #     （缺一个字段 app 就整份拒开，见 references/vectorcraft.md §1）。
    tpl = vc_file._template(vc_file.TEMPLATE)
    d = top_i["document"]
    lanes = vc_file.lay_children(vc_file.layer_by_name(d, "lanes"))
    pairs = [("line", lanes[0], tpl["line"]),
             ("text", vc_file.lay_children(vc_file.layer_by_name(d, "labels"))[0], tpl["text"]),
             ("clip", vc_file.lay_children(vc_file.layer_by_name(d, "gel"))[0], tpl["clip"]),
             ("artboard", d["artboards"][0], tpl["artboard"]),
             ("polyline", vc_file.polyline(vc_file.new_doc("p"), "c", [(0, 0), (1, 1), (2, 0)]), tpl["polyline"])]
    lay_w = dict(vc_file.layer_by_name(d, "labels"), kind=dict(vc_file.layer_by_name(d, "labels")["kind"], children=[]))
    pairs.append(("layer", lay_w, tpl["layer"]))
    for what, got, want in pairs:
        miss = _key_paths(want) - _key_paths(got)
        miss = {m for m in miss if not m.startswith(("kind.children.", "kind.para.justify_auto"))}
        assert not miss, ("%s 比模板少了字段" % what, sorted(miss))
    assert set(d) >= set(tpl["document"]) - {"last_view", "layers_open"}, \
        sorted(set(tpl["document"]) - set(d))
    ok += 1

    # 54) 写入闸（V1）：重复 id、引用了没有字节的图、非 PNG、非法 justify、越界颜色都必须报错。
    def raises(fn, frag):
        try:
            fn()
        except RuntimeError as e:
            assert frag in str(e), (frag, str(e))
            return True
        return False
    bad = vc_file.new_doc("bad")
    lay = vc_file.add_layer(bad, "x")
    n = vc_file.line(bad, "a", (0, 0), (1, 1))
    vc_file.lay_children(lay).extend([n, copy.deepcopy(n)])
    assert raises(lambda: vc_file.dumps(bad), "id 重复"), "重复 id 没报错"
    bad2 = vc_file.new_doc("bad2")
    lay2 = vc_file.add_layer(bad2, "x")
    vc_file.lay_children(lay2).append({"id": 99, "name": "i", "kind": {"type": "image", "key": "imgnope",
                                                                      "width": 1, "height": 1,
                                                                      "xf": [1, 0, 0, 1, 0, 0]}})
    assert raises(lambda: vc_file.dumps(bad2), "没有字节"), "悬空图片没报错"
    assert raises(lambda: vc_file.add_image(bad2, b"GIF89a...."), "不是 PNG")
    assert raises(lambda: vc_file.text(bad2, "t", 0, 0, "x", justify="middle"), "justify")
    assert raises(lambda: vc_file.line(bad2, "l", (0, 0), (1, 1), rgb=(0, 0, 255)), "0–1")
    assert raises(lambda: vc_file.loads(b'{"format": "svg"}'), "不是 .vectorcraft")
    ok += 1

    # 54a) JPEG 内嵌（crop 画板的照片预览）：magick 造基线（SOF0）与渐进（SOF2）两张 JPEG →
    #      add_image 读出的像素尺寸对；write → read 字节不变、images[key].mime 仍是 image/jpeg；
    #      非 JPEG 字节 / 不认识的 mime 要报错。
    with tempfile.TemporaryDirectory() as td:
        jd = vc_file.new_doc("jpeg")
        jlay = vc_file.add_layer(jd, "photo")
        jpgs = {}
        for tag, extra in (("base", []), ("prog", ["-interlace", "JPEG"])):
            jpg = _run([MAGICK, "-size", "37x23", "gradient:red-blue"] + extra + ["-quality", "85", "jpg:-"])
            assert jpg[:2] == b"\xff\xd8", tag
            key, w, h = vc_file.add_image(jd, jpg, "image/jpeg")
            assert (w, h) == (37, 23), (tag, w, h)
            jpgs[key] = jpg
            vc_file.lay_children(jlay).append(vc_file.image(jd, tag, key, w, h, 0, 0, 0.5))
        assert vc_file.jpeg_size(jpgs[list(jpgs)[1]]) == (37, 23)
        top_j, blobs_j = vc_file.read(vc_file.write(jd, os.path.join(td, "j.vectorcraft")))
        assert blobs_j == jpgs, "JPEG 字节往返变了"
        assert {k: v["mime"] for k, v in top_j["images"].items()} == {k: "image/jpeg" for k in jpgs}, top_j["images"]
        assert raises(lambda: vc_file.add_image(jd, b"\x89PNG\r\n\x1a\n", "image/jpeg"), "不是 JPEG")
        assert raises(lambda: vc_file.add_image(jd, jpg, "image/gif"), "只收 PNG / JPEG")
    ok += 1

    # 54b) 矩形对象（crop 框）：按 TL TR BR BL 在 0° 与逆时针 17° 各写一个 → 读回四角不变（≤ 1e-6 pt），
    #      live.w/h/xf 与锚点一致（xf 把 (0,0)(w,0)(w,h)(0,h) 映到四角，与 app 实测
    #      [cos, −sin, sin, cos, TL] 同式）；绿色 0.75 pt 描边、无填充、不是剪切路径；字段 ⊇ 模板的矩形路径；
    #      不是矩形 / 镜像顺序 → 报错。
    import math
    tpl = vc_file._template(vc_file.TEMPLATE)
    tpl_rect = next(c for c in tpl["clip"]["kind"]["children"] if c["kind"].get("clipping"))
    rd = vc_file.new_doc("rect")
    rlay = vc_file.add_layer(rd, "crop", printable=False)
    want = {}
    for deg in (0.0, 17.0):
        t = math.radians(deg)
        cx, cy, w, h = 120.0, 80.0, 200.0, 100.0
        ux, uy, vx, vy = math.cos(t), -math.sin(t), math.sin(t), math.cos(t)
        tl = (cx - ux * w / 2 - vx * h / 2, cy - uy * w / 2 - vy * h / 2)
        cs = [(tl[0] + ux * u + vx * v, tl[1] + uy * u + vy * v) for u, v in ((0, 0), (w, 0), (w, h), (0, h))]
        want["r%g" % deg] = (cs, deg, w, h)
        vc_file.lay_children(rlay).append(vc_file.rect(rd, "r%g" % deg, cs, (0, 0.75, 0.25), 0.75))
    top_r, _b = vc_file.loads(vc_file.dumps(rd))
    for n in vc_file.lay_children(vc_file.layer_by_name(top_r["document"], "crop")):
        cs, deg, w, h = want[n["name"]]
        got = vc_file.rect_corners(n)
        assert max(math.hypot(g[0] - c[0], g[1] - c[1]) for g, c in zip(got, cs)) <= 1e-6, (n["name"], got, cs)
        lv = n["kind"]["live"]
        assert lv["shape"] == "rectangle" and abs(lv["w"] - w) < 1e-9 and abs(lv["h"] - h) < 1e-9, lv
        a, b, c, d, e, f = lv["xf"]
        for (u, v), g in zip(((0, 0), (lv["w"], 0), (lv["w"], lv["h"]), (0, lv["h"])), got):
            assert math.hypot(a * u + c * v + e - g[0], b * u + d * v + f - g[1]) <= 1e-6, (n["name"], lv)
        assert abs(vc_file.angle_of_xf(lv["xf"]) - deg) < 1e-6, (deg, lv["xf"])
        # app 的检查器/选择框读的是节点上的 bbox_angle（0 时 app 自己也不写）
        assert n.get("bbox_angle") == (vc_file.angle_of_xf(lv["xf"]) or None), (n["name"], n.get("bbox_angle"), lv["xf"])
        assert n["kind"]["path"]["subpaths"][0]["closed"] is True and "clipping" not in n["kind"]
        app = {it["kind"]: it for it in n["appearance"]["items"]}
        assert app["fill"]["paint"] == {"type": "none"}, app
        assert app["stroke"]["paint"]["color"] == {"model": "rgb", "r": 0.0, "g": 0.75, "b": 0.25}
        assert app["stroke"]["width"] == 0.75, app
        miss = _key_paths(tpl_rect) - _key_paths(n) - {"kind.clipping"}
        assert not miss, ("rect 比模板少了字段", sorted(miss))
    sq = [(0, 0), (10, 0), (10, 5), (0, 5)]
    assert raises(lambda: vc_file.rect(rd, "x", [(0, 0), (10, 0), (11, 5), (0, 5)]), "不是矩形")
    assert raises(lambda: vc_file.rect(rd, "x", [(0, 0), (0, 5), (10, 5), (10, 0)]), "镜像")
    assert raises(lambda: vc_file.rect(rd, "x", sq[:3]), "4 个角")
    ok += 1

    # 55) 控制口协议（V2，假服务器）：一行请求一行回包；回包分两段到也要拼齐；ok=false 的错误信息
    #     要写出是哪条命令；空包 / 非 JSON → VCError；请求 id 递增。
    with _FakeVC() as fv:
        c = vc_control.Client(fv.port, timeout=5)
        fv.on["ui.inspect"] = lambda p: {"documents": []}
        assert c.call("ui.inspect") == {"documents": []}
        fv.on["document.json"] = lambda p: {"layers": [], "pad": "x" * 300000}
        fv.split = True
        assert len(c.document_json()["pad"]) == 300000, "分段回包没拼齐"
        fv.split = False
        fv.on["text.setText"] = lambda p: _FakeVC.Err("no such object: 99")
        try:
            c.execute("text.setText", {"id": 99, "text": "x"})
            raise AssertionError("ok=false 没抛错")
        except vc_control.VCError as e:
            assert "text.setText" in str(e) and "no such object" in str(e), e
        for raw in (b"\n", b"not json\n"):
            fv.raw = raw
            try:
                c.call("ui.inspect")
                raise AssertionError("坏回包 %r 没抛错" % raw)
            except vc_control.VCError:
                pass
        fv.raw = None
        ids = [r["id"] for r in fv.log]
        assert ids == sorted(ids) and len(set(ids)) == len(ids), ids
        assert fv.log[-1]["method"] == "ui.inspect"
        assert fv.log[2] == {"id": ids[2], "method": "engine.execute",
                             "params": {"command": "text.setText", "params": {"id": 99, "text": "x"}}}, fv.log[2]
    ok += 1

    # 56) 对话框（V2）：open 之后有对话框就 ui.dialog.cancel，直到没有；一直关不掉 → 报错，不死循环。
    with _FakeVC() as fv:
        c = vc_control.Client(fv.port, timeout=5)
        dialogs = [{"kind": "missingLinks"}, {"kind": "fontProblems"}]
        fv.on["file.open"] = lambda p: {"warnings": [], "index": 0}
        fv.on["ui.inspect"] = lambda p: {"ui": {"dialog": dialogs[0] if dialogs else None}}
        fv.on["ui.dialog.cancel"] = lambda p: dialogs.pop(0) and None
        assert c.open("/x/fig.vectorcraft") == {"warnings": [], "index": 0}
        assert [r["method"] for r in fv.log].count("ui.dialog.cancel") == 2
        opened = [r for r in fv.log if r["method"] == "engine.execute"
                  and r["params"].get("command") == "file.open"]
        assert opened and opened[0]["params"]["params"]["path"] == "/x/fig.vectorcraft", fv.log
        fv.on["ui.inspect"] = lambda p: {"ui": {"dialog": {"kind": "stuck"}}}
        fv.on["ui.dialog.cancel"] = lambda p: None
        try:
            c.clear_dialogs(tries=3)
            raise AssertionError("关不掉的对话框没报错")
        except vc_control.VCError as e:
            assert "stuck" in str(e), e
    ok += 1

    # 57) 存盘轮询（V2）：app 先写半截再写全 → save 只在能解析之后返回；老文件（mtime 没变）不算；
    #     一直不写 → 超时报错。
    with _FakeVC() as fv, tempfile.TemporaryDirectory() as td:
        c = vc_control.Client(fv.port, timeout=5)
        full = vc_file.dumps(_synth_vc_doc()[0])
        target = os.path.join(td, "fig.vectorcraft")
        with open(target, "wb") as f:
            f.write(full)                       # 旧文件已经在：没变就不能当成这次的结果
        os.utime(target, ns=(1, 1))

        def slow_save(p):
            _later(0.05, lambda: _write(p["path"], full[:len(full) // 2]))
            _later(0.40, lambda: _write(p["path"], full))
            return {"bytes": len(full)}
        fv.on["document.save"] = slow_save
        t0 = time.time()
        top, blobs = c.save(target, timeout=5)
        assert time.time() - t0 >= 0.35, "半截文件就返回了"
        assert top["document"]["title"] == "selftest" and len(blobs) == 1
        fv.on["document.save"] = lambda p: {"bytes": 0}
        os.utime(target, ns=(1, 1))
        try:
            c.save(target, timeout=0.5)
            raise AssertionError("没写文件却没超时")
        except vc_control.VCError as e:
            assert "存盘" in str(e), e
    ok += 1

    # 58) 导出核对（V2）：pHYs 换算成 dpi；尺寸 = 画板 pt × dpi/72（±1 px）；dpi 或尺寸不对 → 报错；
    #     画板下标越界 → 报错（不发 export）。
    with _FakeVC() as fv, tempfile.TemporaryDirectory() as td:
        c = vc_control.Client(fv.port, timeout=5)
        fv.on["document.inspect"] = lambda p: {"artboards": [{"name": "Figure", "width": 72.0, "height": 36.0}]}
        out = os.path.join(td, "fig.png")
        png = {"w": 300, "h": 150, "dpi": 300}

        def export(p):
            assert p["artboard"] == 0 and p["ppi"] == 300 and p["format"] == "png", p
            _later(0.1, lambda: _write(p["path"], _tiny_png(png["w"], png["h"], dpi=png["dpi"])))
            return {"bytes": 1}
        fv.on["document.export"] = export
        w, h, dpi = c.export_png(out, 0, 300, timeout=5)
        assert (w, h) == (300, 150) and abs(dpi - 300) < 0.01, (w, h, dpi)
        assert vc_control.png_info(_tiny_png(2, 2))[2] is None, "没有 pHYs 应读成 None"
        for bad, frag in (({"dpi": 72}, "dpi"), ({"w": 280}, "尺寸")):
            png.update({"w": 300, "h": 150, "dpi": 300}, **bad)
            try:
                c.export_png(out, 0, 300, timeout=5)
                raise AssertionError("坏导出 %r 没报错" % bad)
            except vc_control.VCError as e:
                assert frag in str(e), (bad, e)
        n_export = [r.get("params", {}).get("command") for r in fv.log].count("document.export")
        try:
            c.export_png(out, 3, 300, timeout=5)
            raise AssertionError("画板越界没报错")
        except vc_control.VCError:
            pass
        assert [r.get("params", {}).get("command") for r in fv.log].count("document.export") == n_export
    ok += 1

    # 59) 撤销组 / batch / connect（V2）：成功 = begin…end{}；块里出错 = end{cancel:true} 并把原错抛出；
    #     batch 参数形状；端口没人听时（即使有未受控实例）launch=True 直接带 --control 起新进程并等到监听；
    #     require_new=True 且端口在听 → 报错含 --new；launch=False 永不启动 app。
    with _FakeVC() as fv:
        c = vc_control.Client(fv.port, timeout=5)
        cmds = lambda: [(r["params"]["command"], r["params"]["params"]) for r in fv.log
                        if r["method"] == "engine.execute"]
        with c.undo_group("epcraft sync"):
            c.execute("text.setText", {"id": 1, "text": "A"})
        assert cmds() == [("edit.undoGroup.begin", {"label": "epcraft sync"}),
                          ("text.setText", {"id": 1, "text": "A"}),
                          ("edit.undoGroup.end", {})], cmds()
        fv.log.clear()
        try:
            with c.undo_group():
                raise KeyError("boom")
        except KeyError:
            pass
        else:
            raise AssertionError("撤销组吞掉了异常")
        assert cmds()[-1] == ("edit.undoGroup.end", {"cancel": True}), cmds()
        fv.log.clear()
        c.batch([("object.move", {"ids": [3], "dx": 1, "dy": 0}), ("edit.clear", {"ids": [4]})], label="L")
        assert cmds() == [("command.batch", {"label": "L", "commands": [
            {"command": "object.move", "params": {"ids": [3], "dx": 1, "dy": 0}},
            {"command": "edit.clear", "params": {"ids": [4]}}]})], cmds()
        cl, launched = vc_control.connect(fv.port, _running=lambda: True)
        assert launched is False and cl.port == fv.port, "端口在听却没复用"
        try:
            vc_control.connect(fv.port, require_new=True, _running=lambda: True)
            raise AssertionError("require_new=True 在听端口没报错")
        except vc_control.VCError as e:
            assert "--new" in str(e) and str(fv.port) in str(e), e
    free = _free_port()
    try:
        vc_control.connect(free, launch=False, _running=lambda: True)
        raise AssertionError("launch=False 没报错")
    except vc_control.VCError as e:
        assert "--control %d" % free in str(e), e
    started = []
    with tempfile.TemporaryDirectory() as td:
        app = os.path.join(td, "VectorCraft.app")
        os.makedirs(os.path.join(app, "Contents", "MacOS"))
        _write(vc_control.app_exe(app), b"#!/bin/sh\n")

        def fake_popen(cmd, **kw):
            started.append(cmd)
            started.append(_FakeVC(port=free).__enter__())
        # 未受控实例在跑（_running=lambda: True）也不再拒绝：照常带 --control 起新进程
        cl, launched = vc_control.connect(free, path="fig.vectorcraft", app=app, wait=5,
                                          _running=lambda: True, _popen=fake_popen)
        try:
            assert launched is True and cl.port == free
            assert started[0] == [vc_control.app_exe(app), "--control", str(free),
                                  os.path.abspath("fig.vectorcraft")], started[0]
        finally:
            started[1].__exit__(None, None, None)
    ok += 1

    # 60) Workbench 建模（V3）：record → 模型。相邻泳道首尾相接，分隔线在两中心的中点；最外两条在首/末道中心 ± 宽/2，
    #     marker 条带线按标签配 MW（rows:2 的并带出两条线），trim 进 trimmed，默认窗下沿让开 3%；
    #     条带数与标签行数对不上 → 拒绝；标签里没数字 → 拒绝。
    _preset, rec = _synth_record()
    names = ["M"] + [str(i) for i in range(1, 15)]
    mdl = workbench.from_record(rec, names, ["250 kD", "100 kD", "50 kD"], 1, trim=[14, 15],
                                meta={"skill": "ep-craft"})
    assert len(mdl["lanes"]) == 15 and mdl["marker_lane"] == 1
    assert [ln["trimmed"] for ln in mdl["lanes"]][-3:] == [False, True, True]
    xs_r = [src["x_cm"] for src in rec["lanes"]]
    for a_, b_ in zip(mdl["lanes"], mdl["lanes"][1:]):
        assert a_["right_cm"] == b_["left_cm"], (a_, b_)
    for i, ln in enumerate(mdl["lanes"][:-1]):
        assert abs(ln["right_cm"] - (xs_r[i] + xs_r[i + 1]) / 2) < 1e-3, (i, ln)
    assert abs(mdl["lanes"][0]["left_cm"] - (xs_r[0] - rec["lanes"][0]["width_cm"] / 2)) < 1e-3
    assert abs(mdl["lanes"][-1]["right_cm"] - (xs_r[-1] + rec["lanes"][-1]["width_cm"] / 2)) < 1e-3
    ys = [b["y_cm"] for b in rec["bands"]["1"]]
    assert [(b["mw"], b["y_cm"]) for b in mdl["bands"]] == list(zip([250.0, 100.0, 50.0], ys)), mdl["bands"]
    for ln in mdl["lanes"]:                                   # 没有全局积分窗：每道自己的起止锚点就是窗
        assert abs(ln["left_points"][0][1] - workbench.TOP_GUARD_CM) < 1e-6
        assert abs(ln["right_points"][0][1] - workbench.TOP_GUARD_CM) < 1e-6
        assert abs(ln["left_points"][-1][1] - round(6.6 * 0.97, 4)) < 1e-3, ln
    assert mdl["meta"]["lane_names"] == names and len(mdl["meta"]["prev_centres_cm"]) == 15
    pair = workbench.from_record(rec, names, ["250 kD", {"text": "21/20 kD", "rows": 2}], 1)
    assert [b["mw"] for b in pair["bands"]] == [250.0, 21.0, 20.0], pair["bands"]
    # 数量错配不拒绝（ep-bdt）：4 个标签、3 条带 → 只挂前 3 个 MW，记进 marker_confidence
    more = workbench.from_record(rec, names, ["250", "100", "50", "10"], 1)
    assert [b["mw"] for b in more["bands"]] == [250.0, 100.0, 50.0], more["bands"]
    conf = more["meta"]["marker_confidence"]
    assert conf["picked"] == 3 and conf["need"] == 4 and conf["ok"] is False, conf
    assert any("只挂前 3 个" in n for n in conf["notes"]), conf["notes"]
    try:                                                            # 标签里没数字 → 仍是配置错误
        workbench.from_record(rec, names, ["250", "ladder", "50"], 1)
        raise AssertionError("坏 marker 标签没报错")
    except workbench.WorkbenchError as e:
        assert "没有分子量" in str(e), e
    ok += 1

    # 61) Workbench 往返（V3）：模型 → 文档 → 文件字节 → 读回 == 原模型（cm 误差 < 1e-3）；
    #     胶面图的位置/比例只从文档里那张 gel 图的 xf 来（不靠元数据）。
    doc_wb, png_wb = _synth_wb_doc(mdl)
    top_wb, _blobs = vc_file.loads(vc_file.dumps(doc_wb))
    back, notes = workbench.from_document(top_wb["document"])
    assert not notes, notes
    _assert_model_close(back, mdl)
    assert back["meta"] == mdl["meta"]
    names_in = {l["name"] for l in top_wb["document"]["layers"]}
    assert names_in == {n for n, *_r in workbench.LAYERS}, names_in
    ok += 1

    # 62) 读回用户的改动（V3）：泳道 3 的两条分隔线右移 0.2 cm（且线有点斜）、删 band 100、在泳道 7 正中
    #     新画一条**没有名字**的线（劈成两道）、在 trimmed 里给泳道 2 放一条 trim 标记、积分窗上沿下移
    #     → 全部按几何读出来。
    mdl4 = workbench.from_record(rec, names, ["250 kD", "100 kD", "50 kD", "10 kD"], 1,
                                 marker_rows_cm=ys + [ys[-1] + 0.5], trim=[14, 15])
    d = vc_file.loads(vc_file.dumps(_synth_wb_doc(mdl4)[0]))[0]["document"]
    L = {l["name"]: l for l in d["layers"]}
    gx, s_pt = _wb_origin(d)
    cm = lambda pt: (pt - gx) / vc_file.PT_PER_CM
    lane_lines = vc_file.lay_children(L["lanes"])
    assert len(lane_lines) == 16                         # 15 道 = 16 条分隔线
    assert len(vc_file.lay_children(L["trimmed"])) == 2  # 泳道 14、15 各一条 trim 标记
    by_x = sorted(lane_lines, key=lambda n: vc_file.line_ends(n)[0][0])
    for n in by_x[2:4]:                                  # 泳道 3 的两条分隔线（也是泳道 2 的右线、泳道 4 的左线）
        for a_ in n["kind"]["path"]["subpaths"][0]["anchors"]:
            a_["p"][0] += 0.2 * vc_file.PT_PER_CM
        n["kind"]["path"]["subpaths"][0]["anchors"][1]["p"][0] += 0.6     # 下端斜 0.6 pt：两端都保留
    mark = json.loads(json.dumps(vc_file.lay_children(L["trimmed"])[0]))   # 泳道 2 → trimmed
    mark["id"] = 91000
    dx = (mdl4["lanes"][1]["left_cm"] + mdl4["lanes"][1]["right_cm"]) / 2 * vc_file.PT_PER_CM + gx \
        - sum(p_[0] for p_ in vc_file.line_ends(mark)) / 2
    for a_ in mark["kind"]["path"]["subpaths"][0]["anchors"]:
        a_["p"][0] += dx
    vc_file.lay_children(L["trimmed"]).append(mark)
    bands_l = vc_file.lay_children(L["marker bands"])
    bands_l[:] = [n for n in bands_l if n["name"] != "band 100"]
    x_new = (mdl4["lanes"][6]["left_cm"] + mdl4["lanes"][6]["right_cm"]) / 2
    n = json.loads(json.dumps(by_x[0]))
    n.pop("name")
    n["id"] = 90000
    for a_ in n["kind"]["path"]["subpaths"][0]["anchors"]:
        a_["p"][0] = gx + x_new * vc_file.PT_PER_CM
    lane_lines.append(n)
    got, notes = workbench.from_document(d)
    assert len(got["lanes"]) == 16, len(got["lanes"])
    assert [i for i, ln in enumerate(got["lanes"], 1) if ln["trimmed"]] == [2, 15, 16], got["lanes"]
    c3 = (got["lanes"][2]["left_cm"] + got["lanes"][2]["right_cm"]) / 2   # 顶锚点那一行的中心
    c3_0 = (mdl4["lanes"][2]["left_cm"] + mdl4["lanes"][2]["right_cm"]) / 2
    want = c3_0 + 0.2                                    # 斜的是下端，顶行不动
    assert abs(c3 - want) < 2e-3, (c3, want)
    # 下端斜了 0.6 pt，两端都留着 → 泳道是平顶平底梯形：两条边各自沿自己的线走，
    # 宽度不变（两条线平行平移），底边边界比顶边的多出同一个小量。
    l3 = got["lanes"][2]
    assert abs(l3["left_points"][0][0] - l3["left_cm"]) < 1e-9
    assert abs(l3["right_points"][0][0] - l3["right_cm"]) < 1e-9
    assert l3["left_points"][-1][0] > l3["left_points"][0][0]
    assert l3["right_points"][-1][0] > l3["right_points"][0][0]
    assert abs((l3["right_points"][-1][0] - l3["left_points"][-1][0])
               - (l3["right_points"][0][0] - l3["left_points"][0][0])) < 1e-3   # 平行斜线 → 上下同宽
    assert l3["warped"] is False                        # 2 点直线 + 平顶平底 = 直边梯形，不用像素拉直
    assert got["lanes"][1]["right_points"][-1][0] == l3["left_points"][-1][0]  # 共用那条线，底行也共用
    assert got["lanes"][1]["right_cm"] == got["lanes"][2]["left_cm"]           # 共用那条线
    assert abs(got["lanes"][6]["right_cm"] - x_new) < 1e-3 and abs(got["lanes"][7]["left_cm"] - x_new) < 1e-3
    assert [b["mw"] for b in got["bands"]] == [250.0, 50.0, 10.0]
    ok += 1

    # 63) 校验（V3）：所有问题一次报完、什么都不读出来 —— 删掉最右的分隔线（泳道 15 的 trim 标记落空）、
    #     一条分隔线的锚点 y 倒序（折线必须自上而下）、band 名字不合规；trimmed 里放竖线；
    #     另一份：条带线横跨两条泳道、MW 不单调、条带不足 3 条。
    bad = json.loads(json.dumps(top_wb["document"]))
    B = {l["name"]: l for l in bad["layers"]}
    lanes_b = vc_file.lay_children(B["lanes"])
    lanes_b.remove(max(lanes_b, key=lambda n: vc_file.line_ends(n)[0][0]))  # 最右那条
    fold = sorted(lanes_b, key=lambda n: vc_file.line_ends(n)[0][0])[4]
    anch_ = fold["kind"]["path"]["subpaths"][0]["anchors"]
    anch_.insert(1, {"p": [anch_[0]["p"][0], anch_[0]["p"][1] - 5.0]})   # 中间锚点跑到首锚点上方
    vc_file.lay_children(B["marker bands"])[0]["name"] = "250kD band"
    try:
        workbench.from_document(bad)
        raise AssertionError("坏 Workbench 没报错")
    except workbench.WorkbenchError as e:
        msg = str(e)
        assert "处要改（什么都没动）" in msg, msg                             # 一次报完
        for frag in ("不在任何泳道里", "y 不是严格递增", "band <分子量>"):
            assert frag in msg, (frag, msg)
    bad3 = json.loads(json.dumps(top_wb["document"]))
    B3 = {l["name"]: l for l in bad3["layers"]}
    moved = sorted(vc_file.lay_children(B3["lanes"]), key=lambda n: vc_file.line_ends(n)[0][0])[6:8]
    for n in moved:                                                         # 旧习惯：把泳道的线挪进 trimmed
        vc_file.lay_children(B3["lanes"]).remove(n)
        vc_file.lay_children(B3["trimmed"]).append(n)
    try:
        workbench.from_document(bad3)
        raise AssertionError("trimmed 里的竖线没报错")
    except workbench.WorkbenchError as e:
        assert "trimmed 图层里有竖着画的线" in str(e), e
    bad2 = json.loads(json.dumps(top_wb["document"]))
    B2 = {l["name"]: l for l in bad2["layers"]}
    bl = sorted(vc_file.lay_children(B2["marker bands"]), key=lambda n: vc_file.line_ends(n)[0][1])
    a0 = bl[0]["kind"]["path"]["subpaths"][0]["anchors"]
    for shift, frag in ((4 * 0.565, "横跨了泳道"), (-2.0, "不在任何泳道里")):  # 落到泳道 5 上 / 落到最左分隔线外
        for a_ in a0:
            a_["p"][0] += shift * vc_file.PT_PER_CM
        try:
            workbench.from_document(bad2)
            raise AssertionError("条带线挪 %.2f cm 没报错" % shift)
        except workbench.WorkbenchError as e:
            assert frag in str(e), (frag, e)
            assert frag != "不在任何泳道里" or bl[0]["name"] in str(e), e        # 点名是哪条线
        for a_ in a0:
            a_["p"][0] -= shift * vc_file.PT_PER_CM
    bl[0]["name"], bl[1]["name"] = "band 50", "band 100"                   # MW 随 y 变大
    vc_file.lay_children(B2["marker bands"]).remove(bl[2])                 # 只剩 2 条（2 条本身合法）
    try:
        workbench.from_document(bad2)
        raise AssertionError("MW 不单调没报错")
    except workbench.WorkbenchError as e:
        assert "分子量不更小" in str(e) and "至少要 3 条" not in str(e), e
    ok += 1

    # 64) 泳道名按**序号**跟着泳道走（V11）：第 i 格的标签属于第 i 格，不做位置/容差配对 ——
    #     拖线、调宽窄、把某条线拖到胶边都不改名字；中间插一条 → 后面的名字整体后移一格，
    #     多出来的最后一格是 None；删一条 → 后面的名字前移一格，尾巴的名字消失。
    prev = [0.5, 1.0, 1.5, 2.0, 2.5]
    nm = ["M", "A", "B", "C", "D"]
    assert workbench.match_lanes(prev, [0.5, 1.0, 1.25, 1.5, 2.0, 2.5]) == [0, 1, 2, 3, 4, None]
    assert workbench.match_lanes(prev, [0.5, 1.0, 2.0, 2.5]) == [0, 1, 2, 3]
    assert workbench.match_lanes(prev, [0.6, 1.1, 1.4, 2.0, 2.5]) == [0, 1, 2, 3, 4]
    assert workbench.match_lanes(prev, [0.5, 1.0, 1.5, 2.0, 3.4]) == [0, 1, 2, 3, 4]
    fake = {"lanes": [_lane(c - 0.1, c + 0.1) for c in (0.5, 1.0, 1.25, 1.5, 2.0, 2.5)]}
    assert workbench.lane_names_after(fake, prev, nm) == ["M", "A", "B", "C", "D", None]
    ok += 1

    # 65) 剖面像素口径（V4）：只取「中心落在 [L, R] / [top, bottom] 里」的像素做平均；
    #     窄到一列都不含时取最近一列；y 是行中心的胶面 cm。
    W_, H_, ppc_ = 10, 6, 2.0                                   # 5 × 3 cm，2 px/cm
    g = bytearray(W_ * H_)
    for y in range(H_):
        for x in range(W_):
            g[y * W_ + x] = 10 * x + y
    ys_, gs_ = profiles.lane_profile(g, W_, H_, ppc_, 1.0, 2.0, 0.5, 2.5)
    assert ys_ == [0.75, 1.25, 1.75, 2.25], ys_                 # 行 1..4（中心 0.75..2.25 cm）
    assert gs_ == [(20 + 30) / 2.0 + y for y in (1, 2, 3, 4)], gs_    # 列 2、3（中心 1.25、1.75）
    ys_, gs_ = profiles.lane_profile(g, W_, H_, ppc_, 1.30, 1.40, 0.0, 3.0)   # 窄于一列 → 列 2
    assert gs_ == [20.0 + y for y in range(H_)], gs_
    ok += 1

    # 66) 条带判定（V4）：门槛按本道背景噪声，不设绝对墨量下限 ——
    #     背景纹理（染色不匀的低频起伏 + 逐行噪声，噪声量级同 IMG_1496 的 0.4–0.7）上一条
    #     只深 3 级的淡带要叫出来，空道一条都不叫，剖面下端的渐变（胶底）不当带；位置误差 < 1 行。
    import math
    ppc_ = 100.0
    n_ = 600
    rnd = _lcg(7)
    tex = [0.6 * math.sin(2 * math.pi * i / 23.0) + 0.4 * math.sin(2 * math.pi * i / 57.0 + 1)
           + 0.5 * (2 * next(rnd) - 1) for i in range(n_)]
    flat = [200.0 + t for t in tex]
    faint = [v - 3.0 * _gauss(i, 250, 3.0) - 40.0 * _gauss(i, 400, 3.0) for i, v in enumerate(flat)]
    ramp = [v - max(0, i - 560) * 1.5 for i, v in enumerate(flat)]
    ys_ = [(i + 0.5) / ppc_ for i in range(n_)]
    def calls(gs):
        _b, _ink, sm = profiles.ink_trace(gs, ppc_)
        return profiles.call_bands(ys_, gs, sm, ppc_)[0]
    got = calls(faint)
    assert [int(round(b["y_cm"] * ppc_ - 0.5)) for b in got] == [250, 400], got    # 行号（行中心 = (i+0.5)/ppc）
    assert got[0]["snr"] >= profiles.K_NOISE and got[1]["prominence"] > 10 * got[0]["prominence"], got
    assert calls(flat) == [], calls(flat)
    assert calls(ramp) == [], calls(ramp)
    ok += 1

    # 67) 密集泳道（V4）：照 IMG_1496 的梯子（11 条带的实测位置与显著度 7–87）造一条剖面 →
    #     11 条全叫出来、不多叫（两条浓带之间 top-hat 鼓起的假峰不算）。两处修正护着它：
    #     噪声迭代剔除条带行与负瓣后量背景（一次性 MAD 时 IMG_1496 只叫出 8/11，见下面的反证）；
    #     显著度取「比两侧低点高多少」（250 kD 泡在 150 kD 的负瓣里，绝对高度为负）。
    ladder = [(1.054, 7.0), (1.215, 35.0), (1.367, 49.0), (1.672, 78.0), (1.951, 31.0), (2.222, 62.0),
              (2.391, 87.0), (2.848, 74.0), (2.975, 72.0), (3.449, 45.0), (4.084, 41.0)]
    dense = [200.0 + t for t in tex]
    for y, depth in ladder:
        c = y * ppc_ - 0.5
        dense = [v - depth * 1.2 * _gauss(i, c, 3.0) for i, v in enumerate(dense)]
    got = calls(dense)
    assert len(got) == len(ladder) and all(abs(b["y_cm"] - y) <= 0.015 for b, (y, _d) in zip(got, ladder)), \
        [b["y_cm"] for b in got]
    _b, _ink, sm = profiles.ink_trace(dense, ppc_)
    srt = sorted(sm)
    one_shot = 1.4826 * sorted(abs(v - srt[len(srt) // 2]) for v in sm)[len(sm) // 2]
    weak = [b for b in got if b["prominence"] < profiles.K_NOISE * one_shot]
    assert weak, "反证失效：一次性 MAD 也能叫全，这条测试就护不住迭代"
    ok += 1

    # 67b) marker 道不靠噪声门槛（ep-9ji）：梯子道的噪声量的是条带自己（IMG_1586 第 3 道 σ = 17.2，
    #      门槛 4σ = 68.9，11 条带只有 1 条过线），所以带数改由标签给（need）、取显著度前 need 名，
    #      能不能信交给「断崖 + 下限」两条闸门：
    #      · 真梯子（fixtures/marker-lane-img1586.json，IMG_1586 第 3 道实测剖面）→ 11 条，与用户手放的
    #        band 线相差 ≤ 0.03 cm（含 20 kD，显著度只有 7.4）；第 12 名是 1.01，断崖 7.3×。
    #      · 同一张胶的空道剖面（只有纹理）→ 闸门不过（下限），调用方换下一条道或整体标低置信。
    #      · 要 12 条 → 第 12 名是纹理，下限挡住；要 100 条 → 候选不够。
    #      · 合成梯子（67 的 IMG_1496 剖面）→ 11 条，断崖 3.8×，比 IMG_1586 紧，GAP_RATIO 不能高过它。
    with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "fixtures", "marker-lane-img1586.json")) as f:
        fx = json.load(f)
    nfx = len(fx["gray"])
    yfx = [fx["y0_cm"] + i * (fx["y1_cm"] - fx["y0_cm"]) / (nfx - 1) for i in range(nfx)]
    rows, info = profiles.pick_marker(yfx, fx["gray"], fx["px_per_cm"], 11)
    assert info["ok"] and len(rows) == 11, info
    cal = fx["calibration_cm"]
    assert all(abs(r["y_cm"] - y) <= 0.03 for r, y in zip(rows, cal)), [(r["y_cm"], y) for r, y in zip(rows, cal)]
    weakest = min(r["prominence"] for r in rows)
    assert 6.5 < weakest < 8.5 and abs(rows[8]["y_cm"] - cal[8]) <= 0.03, (weakest, rows[8])   # 20 kD 那对里的一条
    _b, _ink, sm = profiles.ink_trace(fx["gray"], fx["px_per_cm"])
    old_thr = profiles.K_NOISE * profiles.noise_of(sm)
    assert old_thr > 4 * weakest, (old_thr, weakest)          # 老门槛会把它否掉 —— 这条夹具护的就是这个差
    assert info["ratio"] > profiles.GAP_RATIO and info["next"] < 1.5, info
    assert split_peak_note(cal) is None, "真梯子（间距比 0.46）不该报「识别条带偏多」"
    assert profiles.pick_marker(yfx, fx["gray"], fx["px_per_cm"], 12)[1]["ok"] is False
    many, minfo = profiles.pick_marker(yfx, fx["gray"], fx["px_per_cm"], 100)
    assert not minfo["ok"] and len(many) == minfo["n_cands"] < 100 and "局部极小" in minfo["reason"], minfo
    for ln in fx["other_lanes"]:                              # 空道/样品道上的纹理：一律不过
        ny = len(ln["gray"])
        yr = [ln["y0_cm"] + i * (ln["y1_cm"] - ln["y0_cm"]) / (ny - 1) for i in range(ny)]
        rs, inf = profiles.pick_marker(yr, ln["gray"], fx["px_per_cm"], 11)
        assert len(rs) == 11 and not inf["ok"] and "下限" in inf["reason"], (ln["lane"], inf)
    srow, sinfo = profiles.pick_marker(ys_, dense, ppc_, len(ladder))
    assert len(srow) == len(ladder) and all(abs(r["y_cm"] - y) <= 0.015 for r, (y, _d) in zip(srow, ladder)), srow
    assert profiles.GAP_RATIO < sinfo["ratio"], sinfo       # 闸门要落在两张胶的断崖之下
    ok += 1

    # 67c) marker 道的报告不叫峰（ep-9ji D4）：marker 道的带 = `band <MW>` 线，吸附到 ±SNAP_CM 内最近的
    #      局部极小补 prominence / width_cm；线本身不动（y 记在 line_y_cm，标定仍用线）——
    #      否则 render 后第一次 sync 会生成移动操作。吸附不上（线在平地上、或两条线抢同一个极小）→
    #      按线的位置量、snapped=False、notes 里说明。样品道照旧叫峰（band_source=called）。
    with tempfile.TemporaryDirectory() as td:
        gl = os.path.join(td, "gel.png")
        lrows = [1.0, 1.6, 2.3, 3.1]
        _synth_wells(gl, first_cm=0.70, pitch_cm=0.52, ladder_rows_cm=lrows)
        pngl = open(gl, "rb").read()
        namesl = ["M"] + [""] * 14
        mlab = ["100", "70", "50", "25", "15", "10"][:4]
        wm, _sd = workbench.from_image(pngl, 8.6, 6.25, 15, 0.565, namesl, mlab, 1)

        def marker_lane(mdl):
            rep = profiles.analyze(mdl, pngl, namesl)
            ml_ = [o for o in rep["lanes"] if o["marker"]][0]
            return rep, ml_, sorted(ml_["bands"], key=lambda b: b["y_cm"])

        rep, ml_, bd = marker_lane(wm)
        assert ml_["band_source"] == "lines" and [b["mw_kda"] for b in bd] == [100.0, 70.0, 50.0, 25.0], bd
        assert all(b["snapped"] and abs(b["y_cm"] - b["line_y_cm"]) < 1e-9 for b in bd), bd
        assert all(o["band_source"] == "called" for o in rep["lanes"] if not o["marker"])
        assert all("snr" in b for o in rep["lanes"] if not o["marker"] for b in o["bands"])

        m2 = copy.deepcopy(wm)                                    # 线偏 0.02 cm → 仍吸附，报告 y 回到极小
        m2["bands"][1]["y_cm"] = round(m2["bands"][1]["y_cm"] + 0.02, 4)
        _r, _l, bd2 = marker_lane(m2)
        assert bd2[1]["snapped"] and abs(bd2[1]["y_cm"] - wm["bands"][1]["y_cm"]) < 0.005, bd2[1]
        assert abs(bd2[1]["line_y_cm"] - m2["bands"][1]["y_cm"]) < 1e-9, bd2[1]

        m3 = copy.deepcopy(wm)                                    # 两条线抢一个极小：离得远的那条让出
        m3["bands"][0]["y_cm"] = round(m3["bands"][0]["y_cm"] + 0.04, 4)
        m3["bands"][1]["y_cm"] = round(m3["bands"][0]["y_cm"] - 0.005, 4)
        rep3, _l, bd3 = marker_lane(m3)
        assert sum(b["snapped"] for b in bd3) == 3, bd3
        assert any("抢同一个" in n for n in rep3["notes"]), rep3["notes"]

        m4 = copy.deepcopy(wm)                                    # 线落在平地上（3.695 / 3.835 两个极小之间）
        m4["bands"][2]["y_cm"] = 3.77
        rep4, _l, bd4 = marker_lane(m4)
        flat = [b for b in bd4 if b["mw_kda"] == 50.0][0]
        assert not flat["snapped"] and abs(flat["y_cm"] - 3.77) < 1e-9, flat
        assert any("没有局部极小" in n for n in rep4["notes"]), rep4["notes"]
    ok += 1

    # 68) 报告 v2 端到端（V4）：magick 造一张 4 条 marker 带 + 一条淡样品带的胶面 →
    #     gray 与独立求平均一致；标定点 = band 线；样品带 MW 落在两条 marker 之间且符合内插；
    #     删一条 band 线改变拟合；v2 键齐全、坐标是 cm、没有照片/像素口径的禁键。
    with tempfile.TemporaryDirectory() as td:
        gpath = os.path.join(td, "gel.png")
        rows_cm = [1.0, 2.0, 3.0, 4.0]
        mws = [100.0, 50.0, 25.0, 12.5]
        draw = []
        for y in rows_cm:
            draw += ["-fill", "gray(60)", "-draw", "rectangle 40,%d 80,%d" % (y * 100 - 3, y * 100 + 2)]
        draw += ["-fill", "gray(196)", "-draw", "rectangle 140,%d 180,%d" % (250 - 3, 250 + 2)]
        _run([MAGICK, "-size", "860x625", "xc:gray(200)"] + draw + ["-depth", "8", gpath])
        png_b = open(gpath, "rb").read()
        mdl5 = {"gel": {"width_cm": 8.6, "height_cm": 6.25},
                "lanes": [_lane(0.35, 0.85), _lane(1.35, 1.85), _lane(2.35, 2.85, trimmed=True)],
                "bands": [{"mw": m, "y_cm": y} for m, y in zip(mws, rows_cm)],
                "marker_lane": 1, "meta": {}}
        rep = profiles.analyze(mdl5, png_b, ["M", "S1", None])
        w5, h5, g5 = profiles.gel_gray(png_b)
        ln1 = rep["lanes"][1]
        k = 250
        indep = sum(g5[k * w5 + x] for x in range(135, 185)) / 50.0      # 列中心 1.355..1.845 cm
        assert abs(ln1["profile"]["gray"][k] - indep) < 1e-6, (ln1["profile"]["gray"][k], indep)
        assert len(ln1["profile"]["y_cm"]) == 600 and ln1["profile"]["y_cm"][0] == 0.005
        assert rep["calibration"]["points"] == [[y, m] for y, m in zip(rows_cm, mws)], rep["calibration"]
        assert rep["calibration"]["method"] == "interp" and rep["calibration"]["marker_lane"] == 1
        assert "r2" not in rep["calibration"] and "fit" not in rep["calibration"], rep["calibration"]
        sb = ln1["bands"]
        assert len(sb) == 1 and abs(sb[0]["y_cm"] - 2.5) < 0.02, sb
        assert abs(sb[0]["mw_kda"] - 50.0 / 2 ** 0.5) < 1.0 and not sb[0]["extrapolated"], sb
        assert sb[0]["strongest"] is True
        assert [round(b["y_cm"], 1) for b in rep["lanes"][0]["bands"]] == rows_cm
        assert rep["lanes"][2]["trimmed"] is True and rep["lanes"][2]["bands"] == []
        assert rep["notes"] == ["泳道 3 还没有名字"], rep["notes"]
        bad_keys = {k for k in _walk_keys(rep) if re.search(r"rect|bbox|angle|scale|_px$", k)}
        assert not bad_keys, bad_keys
        mdl5b = json.loads(json.dumps(mdl5))
        mdl5b["bands"][1]["y_cm"] = 2.2                                # 拖动一条 band 线
        rep_b = profiles.analyze(mdl5b, png_b, ["M", "S1", None])
        assert rep_b["lanes"][1]["bands"][0]["mw_kda"] != sb[0]["mw_kda"]      # 拖线后插值跟着变
        out = os.path.join(td, "fig.mw.json")
        write_v2(rep, out)
        assert json.load(open(out, encoding="utf-8")) == json.loads(json.dumps(rep))
        table = format_report_v2(rep)
        assert "interp" in table and "R²" not in table and "S1" in table and \
            "%.1f kDa" % sb[0]["mw_kda"] in table, table
        assert "外推" not in table, table          # 插值不外推：范围外的带写「超出 marker 范围」，没有脚注
    ok += 1

    # 69) 泳道种子 = 等距梳子、按加样孔定相（V8）：合成胶面顶上画 15 个 U 形孔（间距 0.52 cm、
    #     首孔 0.70 cm、两侧各留无孔边距）→ 间距与每道中心误差 < 1 px；预设间距错 9%（0.565，
    #     DGC 预设的老值）也照样找到 0.52；胶面上没有孔 → 退回「预设间距、整排居中」并说明。
    with tempfile.TemporaryDirectory() as td:
        wells = os.path.join(td, "wells.png")
        _synth_wells(wells, first_cm=0.70, pitch_cm=0.52)
        w9, h9, g9 = profiles.gel_gray(open(wells, "rb").read())
        for prior in (0.52, 0.565):
            sd = well_grid.seed(g9, w9, h9, 100.0, 15, prior)
            assert sd["source"] == "wells" and sd["depth"] >= well_grid.MIN_WELL_DEPTH, sd
            assert abs(sd["pitch_cm"] - 0.52) <= 0.004, (prior, sd["pitch_cm"])
            cs = [(a + b) / 2 for a, b in sd["lanes"]]
            assert max(abs(c - (0.70 + 0.52 * k)) for k, c in enumerate(cs)) <= 0.01, (prior, cs)
            assert all(abs((b - a) - well_grid.WIDTH_FRAC * sd["pitch_cm"]) < 1e-3 for a, b in sd["lanes"])
        blank = os.path.join(td, "blank.png")
        _run([MAGICK, "-size", "860x625", "xc:gray(200)", "-seed", "7", "-attenuate", "0.25",
              "+noise", "Gaussian", "-depth", "8", blank])
        wb_, hb_, gb_ = profiles.gel_gray(open(blank, "rb").read())
        sd = well_grid.seed(gb_, wb_, hb_, 100.0, 15, 0.52)
        assert sd["source"] == "even" and "看不清加样孔" in sd["note"], sd
        cs = [(a + b) / 2 for a, b in sd["lanes"]]
        assert abs((cs[0] + cs[-1]) / 2 - 4.3) < 1e-3 and abs(sd["pitch_cm"] - 0.52) < 1e-9, cs
    ok += 1

    # 70) from_image（V8）：只用胶面图建 Workbench —— 泳道来自孔，marker 线来自 marker 泳道剖面上
    #     显著度最高的 N 个局部极小（ep-9ji：不再用噪声门槛；位置比老 stage 3 的行准 —— 老行在
    #     DGC 照片上一律偏下 0.13–0.5 mm）；剖面不像梯子（闸门不过）→ 拒绝，并取出的 y 列给用户看。
    with tempfile.TemporaryDirectory() as td:
        gel9 = os.path.join(td, "gel.png")
        rows_cm = [1.0, 1.6, 2.3, 3.1]
        _synth_wells(gel9, first_cm=0.70, pitch_cm=0.52, ladder_rows_cm=rows_cm)
        png9 = open(gel9, "rb").read()
        names9 = ["M"] + [""] * 14
        m9, sd9 = workbench.from_image(png9, 8.6, 6.25, 15, 0.565, names9, ["100", "50", "25", "10"], 1,
                                       meta={"skill": "ep-craft"})
        assert sd9["source"] == "wells" and m9["meta"]["seed"]["source"] == "wells", sd9
        assert [b["mw"] for b in m9["bands"]] == [100.0, 50.0, 25.0, 10.0]
        assert all(abs(b["y_cm"] - y) < 0.02 for b, y in zip(m9["bands"], rows_cm)), m9["bands"]
        assert m9["marker_lane"] == 1 and len(m9["lanes"]) == 15
        # 闸门只管置信度（ep-bdt）：要 5 条、第 5 条是纹理 → 照样出模型，marker_confidence 标 ok=False
        m70, _sd70 = workbench.from_image(png9, 8.6, 6.25, 15, 0.52, names9, ["100", "50", "25", "10", "5"], 1)
        c70 = m70["meta"]["marker_confidence"]
        assert c70["ok"] is False and c70["picked"] == 5 and c70["need"] == 5 and c70["gate"], c70
        assert [b["mw"] for b in m70["bands"]] == [100.0, 50.0, 25.0, 10.0, 5.0], m70["bands"]
        # 要的条数比剖面能给的还多：叫出几条挂几条，不抛错
        m71, _sd71 = workbench.from_image(png9, 8.6, 6.25, 15, 0.52, names9, [str(k) for k in range(30, 0, -1)], 1)
        c71 = m71["meta"]["marker_confidence"]
        # 30 个槽，剖面里噪声峰够 30 个 → 照样挂满，但下限闸门不过 → 低置信（不抛错、不冒充可信）
        assert c71["need"] == 30 and c71["picked"] == 30 and c71["ok"] is False and "下限" in c71["gate"], c71
    ok += 1

    # 71) 一维排字 spread（V5）：保持顺序、相邻中心距 ≥ 半尺寸之和 + gap、孤立的不动、
    #     挤在一起的一簇以目标均值为中心对称展开（总位移最小）。
    got = figure.spread([0.0, 1.0, 2.0, 10.0], [3.0] * 4)
    assert got == [-3.0, 1.0, 5.0, 10.0], got
    got = figure.spread([5.0, 5.0], [2.0, 4.0], gap=0.0)
    assert abs((got[1] - got[0]) - 3.0) < 1e-9 and abs(sum(got) / 2 - 5.0) < 1e-9, got
    rnd = _lcg(3)
    ts = sorted(10 * next(rnd) for _ in range(30))
    got = figure.spread(ts, [1.0] * 30, gap=0.5)
    assert all(b - a >= 1.5 - 1e-9 for a, b in zip(got, got[1:])), got
    ok += 1

    # 72) render 出的文档（five-canvas spec §2）：画板固定五块、顺序 Crop/Lanes/Transformation/Figure/Profiles；
    #     左列 Crop/Lanes/Transformation/Figure 全在 x=0、依次向下隔 BOARD_GAP 不重叠，Profiles 贴着最宽的
    #     左列右边；crop=None 时 Crop 照样在 (0,0)、大小是 DEFAULT_SIZE；03 - Transformation 的 transformed
    #     图层里是拉直图 transformed gel、analysis 里再有 t-tag n，刻度也在它上面；Figure 的 gel seg k 是
    #     引用同一张拉直图的简单矩形 clip（高 = H_out）；每条有名字的泳道一条标签、居中在泳道上；marker
    #     标签不互相压、各贴在自己的带旁；页边 ≥ 最小留白；从文档读回的模型再 plan_sync → 0 个操作
    #     （幂等）；两种 Profiles 版式都能出。
    with tempfile.TemporaryDirectory() as td:
        gp = os.path.join(td, "gel.png")
        rows5 = [1.0, 1.2, 1.4, 2.3, 3.1]
        _synth_wells(gp, first_cm=0.70, pitch_cm=0.52, ladder_rows_cm=rows5)
        png5 = open(gp, "rb").read()
        names5 = ["M", "A", "B"] + [""] * 9 + ["X", "Y", "Z"]
        mk5 = ["100 kD", "70 kD", "50 kD", "35 kD", "10 kD"]
        m5, _sd = workbench.from_image(png5, 8.6, 6.25, 15, 0.52, names5, mk5, 1, meta={"skill": "ep-craft"})
        rep5 = profiles.analyze(m5, png5, names5)
        for lay in ("strips", "stack"):
            doc5 = figure.build_document(m5, rep5, png5, "t", layout=lay)
            top5, _b = vc_file.loads(vc_file.dumps(doc5))
            d5 = top5["document"]
            ab5 = {a["name"]: a["rect"] for a in d5["artboards"]}
            assert list(ab5) == list(wlayout.BOARDS), list(ab5)
            stack = [ab5[nm] for nm in wlayout.BOARDS[:-1]]
            assert all(r["x0"] == 0.0 for r in stack), stack
            for up, down in zip(stack, stack[1:]):
                assert abs(down["y0"] - (up["y1"] + wlayout.BOARD_GAP)) < 1e-6, (up, down)
            assert abs(ab5["Profiles"]["x0"] - (max(r["x1"] for r in stack) + wlayout.BOARD_GAP)) < 1e-6
            assert ab5["Profiles"]["y0"] == 0.0, ab5["Profiles"]
            assert figure.BOARD_GAP == wlayout.BOARD_GAP
            crop_r = stack[0]
            assert (crop_r["x1"] - crop_r["x0"], crop_r["y1"] - crop_r["y0"]) == wlayout.DEFAULT_SIZE, \
                "crop=None 时 Crop 画板不在 (0,0) 的默认大小"
            # 03 - Transformation：transformed 图层里是拉直图 transformed gel；analysis 里再有 t-tag n
            tgel = vc_file.transformed_gel_node(d5)
            assert tgel is not None and tgel["kind"]["key"] in top5["images"], tgel
            assert [n["name"] for n in vc_file.lay_children(vc_file.layer_by_name(d5, "transformed"))] == \
                ["transformed gel"]
            an5 = vc_file.lay_children(vc_file.layer_by_name(d5, "analysis"))
            assert [n["name"] for n in an5 if (n.get("name") or "").startswith("t-tag ")] == \
                ["t-tag %d" % i for i in range(1, 16)], [n["name"] for n in an5]
            tr_r = ab5["Transformation"]
            for n in an5 + vc_file.lay_children(vc_file.layer_by_name(d5, "sample bands")):
                nm = n.get("name") or ""
                if nm.startswith("t-tag "):
                    xs = [vc_file.text_info(n)["x"]]
                elif nm.startswith("peak "):
                    xs = [p[0] for p in vc_file.line_ends(n)]
                else:
                    continue
                assert all(tr_r["x0"] <= x <= tr_r["x1"] for x in xs), "分析/刻度没落在 03 - Transformation 上：%s" % nm
            meta5 = json.loads(vc_file.text_info(
                next(n for n in vc_file.lay_children(vc_file.layer_by_name(d5, "ep-meta"))
                     if n["name"] == "ep-meta"))["text"])
            ints5, acc5 = [], 0.0                          # 03 的拉直坐标：道宽累加（不是源胶上的中心）
            for wcm5 in meta5["transform"]["lane_widths_cm"]:
                ints5.append((acc5, acc5 + wcm5))
                acc5 += wcm5
            # Figure：gel seg k 是引用拉直图的矩形 clip（高 = H_out），整段在图版内
            H_out = meta5["transform"]["out_size_cm"][1]
            segs5 = [n for n in vc_file.lay_children(vc_file.layer_by_name(d5, "gel"))
                     if (n.get("name") or "").startswith("gel seg ")]
            assert segs5, "Figure 上没有胶段"
            for sg in segs5:
                img = next(c for c in sg["kind"]["children"] if c["kind"].get("type") == "image")
                assert img["kind"]["key"] == tgel["kind"]["key"], "胶段引用的不是 03 上的拉直图"
                rect = next(c for c in sg["kind"]["children"] if c["kind"].get("clipping"))
                pts5 = [a["p"] for a in rect["kind"]["path"]["subpaths"][0]["anchors"]]
                assert abs(max(p[1] for p in pts5) - min(p[1] for p in pts5) - H_out * vc_file.PT_PER_CM) < 1e-6, sg["name"]
                assert ab5["Figure"]["x0"] - 1e-6 <= min(p[0] for p in pts5) and \
                    max(p[0] for p in pts5) <= ab5["Figure"]["x1"] + 1e-6, sg["name"]
            back5, _n5 = workbench.from_document(d5)                  # sync 的口径：模型从文档读回
            ops5, _meta = figure.plan_sync(d5, back5, profiles.analyze(back5, png5, [None] * 15), layout=lay)
            assert ops5 == [], ops5[:5]
        labs = {n["name"]: vc_file.text_info(n) for n in vc_file.lay_children(vc_file.layer_by_name(d5, "labels"))}
        lane_labs = sorted(k for k in labs if k.startswith("label lane "))
        assert lane_labs == sorted("label lane %d" % i for i in (1, 2, 3, 13, 14, 15)), lane_labs
        seg = vc_file.lay_children(vc_file.layer_by_name(d5, "gel"))
        seg = [n for n in seg if n["name"] == "gel seg 1"][0]
        gx = seg["kind"]["children"][0]["kind"]["path"]["subpaths"][0]["anchors"][0]["p"][0]
        gx_cm = _fig_seg_origin(seg)[1]                     # 段左边缘对应的源胶面 cm（spec §7 真实边界）
        for i in (1, 2, 13):
            want_x = gx + ((ints5[i - 1][0] + ints5[i - 1][1]) / 2 - gx_cm) * vc_file.PT_PER_CM
            assert abs(labs["label lane %d" % i]["x"] - want_x) < 0.01, (i, labs["label lane %d" % i]["x"], want_x)
        mys = sorted(v["y"] for k, v in labs.items() if k.startswith("label band "))
        assert len(mys) == 5 and all(b - a >= figure.CAP * figure.MARKER_SIZE + 1.0 - 1e-6 for a, b in zip(mys, mys[1:])), mys
        assert labs["label band 10"]["text"] == "10 kD" and labs["label band 10"]["justify"] == "Right"
        assert gx - ab5["Figure"]["x0"] >= figure.MARGIN_MIN_CM * vc_file.PT_PER_CM - 1e-6
    ok += 1

    # 72a) render 的 Crop 画板（crop-artboard spec §3/§5 + five-canvas spec §2）：2401×1601 的合成照片
    #      （预览 2000×1334，横竖比例差一点点 —— 框照样是真矩形）、框转 3° → 五块画板里的第一块叫 Crop、
    #      左上在 (0, 0)、Lanes 在它下面隔 BOARD_GAP；photo 层锁定不打印、crop 层不锁不打印；照片
    #      image/jpeg、等比到 0.5 % 以内；框四角 = crop_layout 的 frame_pt 且整框在 Crop 画板内；
    #      read_frame 读回 frame_px（≤ 0.01 px）无错；render 完第一次 sync = 0 个操作（ep-meta 带着 crop）；
    #      crop=None 仍是五画板（Crop 用默认大小）、没有 photo / crop 层、没有 JPEG。
    from epcraft.gel import crop as crop_geom
    with tempfile.TemporaryDirectory() as td:
        ph = os.path.join(td, "photo.jpg")
        _run([MAGICK, "-size", "2401x1601", "xc:gray(210)", "-fill", "gray(90)",
              "-draw", "rectangle 400,300 1900,1300", "-quality", "90", ph])
        size0 = (2401, 1601)
        W5, H5 = m5["gel"]["width_cm"], m5["gel"]["height_cm"]
        gw = 1500.0
        box = (500.0, 300.0, 500.0 + gw, 300.0 + gw * H5 / W5)
        frame_c = crop_geom.frame_from_stage1(box, 3.0, size0, load_dims_after(ph, 3.0)[1])
        jpeg, psize, _k = crop_geom.preview(ph)
        assert psize == (2000, 1334), psize
        m5c = copy.deepcopy(m5)
        m5c["meta"]["crop"] = {"photo_size": list(size0), "photo_sha1": crop_geom.photo_sha1(ph),
                               "frame_px": frame_c, "stage1": {"cue": "dark"}}
        spec = {"jpeg": jpeg, "preview_size": psize, "photo_size": size0, "frame_px": frame_c}
        top_c, blobs_c = vc_file.loads(vc_file.dumps(figure.build_document(m5c, rep5, png5, "t", crop=spec)))
    d_c = top_c["document"]
    assert [a["name"] for a in d_c["artboards"]] == list(wlayout.BOARDS), [a["name"] for a in d_c["artboards"]]
    r_c = d_c["artboards"][0]["rect"]
    assert r_c["x0"] == 0.0 and r_c["y0"] == 0.0, r_c
    assert d_c["artboards"][1]["rect"]["y0"] >= r_c["y1"] + wlayout.BOARD_GAP - 1e-6, d_c["artboards"][1]
    assert vc_file.layer_flags(vc_file.layer_by_name(d_c, "photo")) == (True, True, False)
    assert vc_file.layer_flags(vc_file.layer_by_name(d_c, "crop")) == (True, False, False)
    ph_n = vc_file.lay_children(vc_file.layer_by_name(d_c, "photo"))
    assert len(ph_n) == 1 and ph_n[0]["name"] == "photo" and ph_n[0]["kind"]["type"] == "image"
    assert top_c["images"][ph_n[0]["kind"]["key"]]["mime"] == "image/jpeg"
    assert blobs_c[ph_n[0]["kind"]["key"]] == jpeg
    xf_c = ph_n[0]["kind"]["xf"]
    assert xf_c[1] == xf_c[2] == 0.0 and abs(xf_c[0] - xf_c[3]) / xf_c[0] < 0.005, xf_c
    fr_n = vc_file.lay_children(vc_file.layer_by_name(d_c, "crop"))
    assert len(fr_n) == 1 and fr_n[0]["name"] == "crop" and fr_n[0]["kind"]["live"]["shape"] == "rectangle"
    lo_c = figure.crop_layout(frame_c, size0, psize, W5)
    assert all(abs(a - b) < 1e-6 for p, q in zip(vc_file.rect_corners(fr_n[0]), lo_c["frame_pt"]) for a, b in zip(p, q))
    st_c = next(it for it in fr_n[0]["appearance"]["items"] if it["kind"] == "stroke")
    assert st_c["width"] == figure.CROP_W and st_c["paint"]["color"]["g"] == 0.75
    assert abs(math.hypot(lo_c["frame_pt"][1][0] - lo_c["frame_pt"][0][0],
                          lo_c["frame_pt"][1][1] - lo_c["frame_pt"][0][1]) - W5 * vc_file.PT_PER_CM) < 1e-6
    back_c, _n = workbench.from_document(d_c)
    assert back_c["meta"]["crop"]["frame_px"] == frame_c
    got_c, errs_c = crop_geom.read_frame(d_c, back_c["meta"], H5 / W5)
    assert not errs_c and max(abs(a - b) for p, q in zip(got_c, frame_c) for a, b in zip(p, q)) <= 0.01, (errs_c, got_c)
    assert crop_geom.frame_delta(frame_c, got_c, W5) is None
    ops_c, _meta = figure.plan_sync(d_c, back_c, profiles.analyze(back_c, png5, [None] * len(back_c["lanes"])))
    assert ops_c == [], ops_c[:4]
    assert figure.plan_sync(d_c, back_c, rep5)[0] == []               # 沿用 render 时的报告也一样：0 个操作
    d_n = vc_file.loads(vc_file.dumps(figure.build_document(copy.deepcopy(m5), rep5, png5, "t")))[0]
    ab_n = {a["name"]: a["rect"] for a in d_n["document"]["artboards"]}
    assert list(ab_n) == list(wlayout.BOARDS), list(ab_n)
    assert (ab_n["Crop"]["x1"] - ab_n["Crop"]["x0"], ab_n["Crop"]["y1"] - ab_n["Crop"]["y0"]) == wlayout.DEFAULT_SIZE
    assert ab_n["Crop"]["x0"] == 0.0 and ab_n["Crop"]["y0"] == 0.0, ab_n["Crop"]
    assert [l["name"] for l in d_n["document"]["layers"]] == [n for n, *_r in workbench.LAYERS if n not in ("photo", "crop")]
    assert {v["mime"] for v in d_n["images"].values()} == {"image/png"}
    assert crop_geom.read_frame(d_n["document"], {}, H5 / W5) == (None, []), "crop=None 的文档不该有裁切"
    ok += 1

    # 73) sync 往返（V5，spec §11 的脚本版，不需要 app）：在 render 的文档上模拟用户 ——
    #     泳道 3 的两条分隔线右移 0.2 cm、删 band 50 线、在泳道 4 里偏右加一条没名字的线（劈出新泳道 5）、
    #     在 trimmed 里给泳道 14 放一条 trim 标记（青色，sync 后变灰）、
    #     把泳道 2 的标签改成 "WT" 并改成红色 → 读回 → plan_sync → apply_ops_json：
    #     "WT" 文字与颜色原样、跟着泳道走（改名为新泳道号）并重新居中；新泳道得到 "?" 标签；
    #     trimmed 的泳道标签删掉、Figure 拆成两段（中间有拼缝）、trimmed 的线变灰；50 kD 标签随线删除；
    #     任何操作都不写标签文字/样式；再跑一次 plan_sync → 0 个操作。
    d6 = json.loads(json.dumps(d5))
    top6 = {"format": "vectorcraft", "version": 4, "document": d6, "images": top5["images"]}
    L6 = {l["name"]: l for l in d6["layers"]}
    gx_wb, _s = _wb_origin(d6)
    PTc = vc_file.PT_PER_CM
    lines6 = sorted(vc_file.lay_children(L6["lanes"]), key=lambda n: vc_file.line_ends(n)[0][0])
    assert len(lines6) == 16
    for n in lines6[2:4]:
        for a_ in n["kind"]["path"]["subpaths"][0]["anchors"]:
            a_["p"][0] += 0.2 * PTc
    c14 = (m5["lanes"][13]["left_cm"] + m5["lanes"][13]["right_cm"]) / 2   # 原泳道 14（"Y"）→ trimmed：中间一段被拿掉
    mark = json.loads(json.dumps(lines6[0]))
    mark["id"], mark["name"] = 70100, "trim"
    for a_, dx in zip(mark["kind"]["path"]["subpaths"][0]["anchors"], (-0.1, 0.1)):
        a_["p"] = [gx_wb + (c14 + dx) * PTc, 20.0]
    vc_file.lay_children(L6["trimmed"]).append(mark)
    x_split = (m5["lanes"][3]["left_cm"] + m5["lanes"][3]["right_cm"]) / 2 + 0.1
    n = json.loads(json.dumps(lines6[0]))
    n.pop("name")
    n["id"] = 70000
    for a_ in n["kind"]["path"]["subpaths"][0]["anchors"]:
        a_["p"][0] = gx_wb + x_split * PTc
    vc_file.lay_children(L6["lanes"]).append(n)
    bl6 = vc_file.lay_children(L6["marker bands"])
    bl6[:] = [n for n in bl6 if n["name"] != "band 50"]
    wt = [n for n in vc_file.lay_children(L6["labels"]) if n["name"] == "label lane 2"][0]
    wt["kind"]["runs"][0]["text"] = "WT"
    wt["kind"]["runs"][0]["style"]["fill"] = {"type": "solid", "color": {"model": "rgb", "r": 1.0, "g": 0.0, "b": 0.0}}
    wt_style = json.loads(json.dumps(wt["kind"]["runs"][0]["style"]))
    m6, _notes = workbench.from_document(d6)
    assert len(m6["lanes"]) == 16 and m6["lanes"][14]["trimmed"] and m6["marker_lane"] == 1
    rep6 = profiles.analyze(m6, png5, [None] * 16)
    ops6, meta6 = figure.plan_sync(d6, m6, rep6, layout="stack")
    label_ids = {n["id"] for n in vc_file.lay_children(L6["labels"])}
    for op in ops6:
        if op.get("id") in label_ids:
            assert op["op"] in ("move", "rename", "delete"), op           # 标签只动位置/名字/删
    assert {"op": "rename", "id": wt["id"], "name": "label lane 2"} not in ops6   # 泳道 2 还是 2（新道在 4/5 之间）
    figure.apply_ops_json(top6, ops6)
    L7 = {l["name"]: l for l in d6["layers"]}
    labs7 = {n["name"]: n for n in vc_file.lay_children(L7["labels"])}
    assert labs7["label lane 2"]["kind"]["runs"][0]["text"] == "WT"
    assert labs7["label lane 2"]["kind"]["runs"][0]["style"] == wt_style, "用户改的样式被动了"
    assert vc_file.text_info(labs7["label lane 16"])["text"] == "?", "多出来的最后一格没得到 ? 标签"
    assert vc_file.text_info(labs7["label lane 13"])["text"] == "X"   # 名字按序号留在第 13 格
    assert vc_file.text_info(labs7["label lane 14"])["text"] == "Y"
    assert "label lane 15" not in labs7, "trimmed 的泳道标签没删"
    assert "label band 50" not in labs7 and "label band 35" in labs7
    assert meta6["lane_names"][1] == "WT" and meta6["lane_names"][15] is None
    segs7 = sorted(n["name"] for n in vc_file.lay_children(L7["gel"]) if n["name"].startswith("gel seg"))
    assert segs7 == ["gel seg 1", "gel seg 2"], segs7
    for n in vc_file.lay_children(L7["trimmed"]):
        st = [it for it in n["appearance"]["items"] if it["kind"] == "stroke"][0]["paint"]["color"]
        assert abs(st["r"] - figure.GREY[0]) < 1e-6, st
    m7, _n = workbench.from_document(d6)
    rep7 = profiles.analyze(m7, png5, [None] * 16)
    ops7, _meta = figure.plan_sync(d6, m7, rep7, layout="stack")
    assert ops7 == [], ops7[:6]
    c2 = vc_file.text_info(labs7["label lane 3"])["x"]
    seg1 = [n for n in vc_file.lay_children(L7["gel"]) if n["name"] == "gel seg 1"][0]
    fx, fx_cm = _fig_seg_origin(seg1)
    xi7 = figure.trans_meta(m7)[2]                     # 03 的拉直坐标（用户挪过分隔线 → 以读回模型为准）
    assert abs(c2 - (fx + ((xi7[2][0] + xi7[2][1]) / 2 - fx_cm) * PTc)) < 0.01, "改过的泳道 3 标签没重新居中"
    ok += 1

    # 74) 去掉的输出与参数（V6）：--keep-lanes / --svg / --no-editor / --debug / --record 与旧 export
    #     都报「已经去掉了：用什么代替」并非 0 退出（不静默忽略）；孔距核对只在偏差 > 10% 时警告。
    #     旧 render 上已经去掉的参数改挂在新入口 pipeline 上（spec §9 要求仍拒绝）。
    from epcraft.cli.gel_photo import main as gp_main
    from epcraft.gel import session as gel_session
    for extra in (["--keep-lanes", "1-3"], ["--svg"], ["--no-editor"], ["--debug", "d.png"], ["--record", "r.json"]):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            rc = gp_main(["pipeline", "/nonexistent/x.jpg", "--out", "/tmp/x.vectorcraft",
                          "--gel-size", "/nonexistent/g.json"] + extra)
        assert rc == 2 and "已经去掉了" in buf.getvalue() and extra[0] in buf.getvalue(), (extra, buf.getvalue())
    # 旧扁平 export 已删除；新顶层 export 只认 --canvas / --format，老旗标在 argparse 就是用法错误
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        try:
            gp_main(["export", "fig.scene.json", "--png", "x.png"])
        except SystemExit as e:
            rc = e.code
        else:
            raise AssertionError("旧 export 参数却被接受了")
    assert rc == 2 and "--png" in buf.getvalue(), (rc, buf.getvalue())
    for pitch, warn in ((0.515, False), (0.40, True)):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            gel_session.check_pitch({"source": "wells", "pitch_cm": pitch}, {"lane_pitch_cm": 0.52})
        assert ("[!] scale" in buf.getvalue()) == warn, (pitch, buf.getvalue())
    ok += 1

    # 76) render → 第一次 sync = 0 个操作（V7 实测出的回归）：胶面图是整像素（8.6×6.25 cm 在 300 dpi 下是
    #     1016×738 px，高其实是 6.2469 cm）。sync 的模型是从文档**读回**的（高按图量），所以 render 的模型
    #     也必须按图的宽高比定高，否则刚 render 完的文档第一次 sync 就会去改 Figure 画板和剪切框。
    with tempfile.TemporaryDirectory() as td:
        gp = os.path.join(td, "gel.png")
        _run([MAGICK, "-size", "1016x738", "xc:gray(200)", "-seed", "5", "-attenuate", "0.25", "+noise", "Gaussian",
              "-fill", "gray(80)"] + sum((["-draw", "rectangle 80,%d 115,%d" % (y, y + 5)] for y in (150, 230, 330, 460)), [])
             + ["-fill", "none", "-stroke", "gray(70)", "-strokewidth", "2"]
             + sum((["-draw", "polyline %.1f,0 %.1f,8 %.1f,8 %.1f,0" % (c - 21, c - 21, c + 21, c + 21)]
                    for c in [97.6 + 61.4 * k for k in range(15)]), [])
             + ["-depth", "8", gp])
        png8 = open(gp, "rb").read()
        m8, _sd = workbench.from_image(png8, 8.6, 6.25, 15, 0.52, ["M"] + [""] * 14, ["100", "50", "25", "10"], 1,
                                       marker_rows_cm=[1.29, 1.97, 2.82, 3.92],   # 本测只验高的口径，不验叫带
                                       meta={"skill": "ep-craft"})
        assert abs(m8["gel"]["height_cm"] - 738 * 8.6 / 1016) < 1e-9, m8["gel"]
        rep8 = profiles.analyze(m8, png8, ["M"] + [""] * 14)
        d8 = vc_file.loads(vc_file.dumps(figure.build_document(m8, rep8, png8, "t")))[0]["document"]
        back8, _n = workbench.from_document(d8)                       # sync 的口径：模型从文档读回
        ops8, _meta = figure.plan_sync(d8, back8, profiles.analyze(back8, png8, [None] * 15))
        assert ops8 == [], ops8[:4]
    ok += 1

    # 77) 改名 / 新画的 band 线也有 Figure 标签（spec §2.6「改名就是改值」）：band 35 改成 band 36 →
    #     35 的标签删掉、新建 "36 kD"；新画一条 band 8 → 新建 "8 kD"；标定点随之变化；再 sync 一次 0 操作。
    d9 = json.loads(json.dumps(d5))
    top9 = {"format": "vectorcraft", "version": 4, "document": d9, "images": top5["images"]}
    L9 = {l["name"]: l for l in d9["layers"]}
    bl9 = vc_file.lay_children(L9["marker bands"])
    [n for n in bl9 if n["name"] == "band 35"][0]["name"] = "band 36"
    n8 = json.loads(json.dumps(bl9[-1]))
    n8["name"], n8["id"] = "band 8", 60001
    for a_ in n8["kind"]["path"]["subpaths"][0]["anchors"]:
        a_["p"][1] += 0.5 * vc_file.PT_PER_CM
    bl9.append(n8)
    m9b, _n = workbench.from_document(d9)
    assert [b["mw"] for b in m9b["bands"]][-3:] == [36.0, 10.0, 8.0], m9b["bands"]
    rep9 = profiles.analyze(m9b, png5, [None] * 15)
    ops9, _meta = figure.plan_sync(d9, m9b, rep9)
    figure.apply_ops_json(top9, ops9)
    labs9 = {n["name"]: vc_file.text_info(n)["text"] for n in vc_file.lay_children(L9["labels"])}
    assert "label band 35" not in labs9 and labs9.get("label band 36") == "36 kD" and labs9.get("label band 8") == "8 kD", labs9
    m9c, _n = workbench.from_document(d9)
    assert figure.plan_sync(d9, m9c, profiles.analyze(m9c, png5, [None] * 15))[0] == []
    ok += 1

    # 75+) 活文档执行器（V7，sync_exec；假控制口，不开 app）：每种 op 的命令序列、锁定层先解锁后锁回、
    #      新对象起名、剪切组、失败 → 撤销组 cancel 并抛原错、收尾恢复当前层与默认颜色。
    from ..vc import test_sync
    ok += test_sync.run()
    from ..gel import test_crop
    ok += test_crop.run()

    # 77+) 定量链第一段（densitometry；纯数学，假报告）：flank / global 双基线面积、窗口走墨量与
    #     相邻带中点夹紧、flank 斜坡与 fallback、饱和/平顶标记、--lanes 语法、JSON 往返与幂等。
    from ..densitometry import test_densitometry
    ok += test_densitometry.run()

    # 77++) Check the headless band and curve renderers when the plotting extra is installed.
    from importlib.util import find_spec
    if find_spec("matplotlib") is None:
        print("Densitometry plot tests skipped — install 'epcraft[plot]' to run them")
    else:
        from ..plotting import test_dens_plot
        from ..plotting import test_plot_curve_acceptance
        from ..plotting import test_plot_quant_acceptance
        ok += test_dens_plot.run()
        ok += test_plot_curve_acceptance.run()
        ok += test_plot_quant_acceptance.run()

    # 77++++) Quantify acceptance: areas to masses with the stored fit, the out-of-range and
    #      non-positive-mass refusals, --load, lane shares, the terminal block and the CLI. Written
    #      independently from the spec and the ticket.
    from ..densitometry import test_quantify_acceptance
    ok += test_quantify_acceptance.run()

    # 77+++) Lane-quad acceptance (ep-t27): independent suite for trapezoid lanes — read-back keeps
    #      both ends of a slanted separator, per-row integration, true quad clips with the old seam
    #      rule, crossing refusal, backwards-compatible Workbench IO, fig.mw.json quad lanes, and the
    #      rectangular-output regression captured from the pre-change implementation.
    from ..gel import test_lane_quad_acceptance
    ok += test_lane_quad_acceptance.run()

    # 78) 标签角度（V9）：角度是逆时针度（90 = 从下往上读），写进点文字的 xf（绕锚点）；读回同值；
    #     旋转后按**墨迹框**摆位与量页边（竖排的泳道名框底离胶顶 4 pt、框中线=泳道中心，页顶留白
    #     装得下整条字）；marker 标签也能竖排（框内边离胶 4 pt）；render 完 plan_sync = 0（幂等）；
    #     sync 读到用户转过的标签 → 只挪位置、不改角度，并把角度记进 ep-meta。
    import types
    from epcraft.gfx import text_layout
    with tempfile.TemporaryDirectory() as td:
        # (a) 框几何 + xf 往返
        b0 = text_layout.box_offsets(20.0, 8.0, 0.0, "Center")
        assert all(abs(a - b) < 1e-9 for a, b in zip(b0, (-10.0, -text_layout.CAP * 8, 10.0, 0.0))), b0
        b90 = text_layout.box_offsets(20.0, 8.0, 90.0, "Center")
        assert all(abs(a - b) < 1e-9 for a, b in
                   zip(b90, (-text_layout.CAP * 8, -10.0, 0.0, 10.0))), b90        # 字往上走、框在锚点左边
        bl = text_layout.box_offsets(20.0, 8.0, 90.0, "Left")
        assert abs(bl[1] + 20.0) < 1e-9 and abs(bl[3]) < 1e-9, bl                  # 左对齐从锚点往上
        assert abs(text_layout.anchor_for(b90, centre_x=100.0, bottom=50.0)[0] - (100.0 + text_layout.CAP * 4)) < 1e-9
        assert text_layout.window_deg(450.0) == 90.0 and text_layout.window_deg(-270.0) == 90.0
        for bad in ("x", float("nan")):
            try:
                text_layout.window_deg(bad)
                raise AssertionError("非法角度没报错：%r" % (bad,))
            except RuntimeError as e:
                assert "角度" in str(e), e
        doc_rot = vc_file.new_doc("t")
        vc_file.add_layer(doc_rot, "labels")
        n_rot = vc_file.text(doc_rot, "t", 40, 60, "ABCD", size=20, justify="Left", angle=90)
        assert [round(v, 6) for v in n_rot["kind"]["xf"]] == [0.0, -1.0, 1.0, 0.0, 40.0, 60.0], n_rot["kind"]["xf"]
        assert vc_file.text_info(n_rot)["angle"] == 90.0
        assert n_rot.get("bbox_angle") == 90.0, n_rot.get("bbox_angle")   # app 的检查器读它
        assert "bbox_angle" not in vc_file.text(doc_rot, "t0", 40, 60, "AB", size=20), "0° 不该写 bbox_angle"
        n_rot["kind"]["xf"] = vc_file.rot_xf(40, 60, -30)
        assert abs(vc_file.text_info(n_rot)["angle"] + 30.0) < 1e-9

        # (b) render：泳道名与 marker 标签都竖排
        gp_c = os.path.join(td, "gel.png")
        rows_c = [1.0, 1.2, 1.4, 2.3, 3.1]
        _synth_wells(gp_c, first_cm=0.70, pitch_cm=0.52, ladder_rows_cm=rows_c)
        png_c = open(gp_c, "rb").read()
        names_c = ["M", "A", "B"] + [""] * 9 + ["X", "Y", "Z"]
        mk_c = ["100 kD", "70 kD", "50 kD", "35 kD", "10 kD"]
        m_c, _sd = workbench.from_image(png_c, 8.6, 6.25, 15, 0.52, names_c, mk_c, 1,
                                        meta={"skill": "ep-craft", "label_angle": {"lane": 90.0, "marker": 90.0}})
        rep_c = profiles.analyze(m_c, png_c, names_c)
        d_c = vc_file.loads(vc_file.dumps(figure.build_document(m_c, rep_c, png_c, "t")))[0]["document"]
        lab_c = {n["name"]: vc_file.text_info(n) for n in vc_file.lay_children(vc_file.layer_by_name(d_c, "labels"))}
        assert lab_c["label lane 2"]["angle"] == 90.0 and lab_c["label band 100"]["angle"] == 90.0, lab_c
        seg_c = [n for n in vc_file.lay_children(vc_file.layer_by_name(d_c, "gel")) if n["name"] == "gel seg 1"][0]
        gx_c, gy_c = (seg_c["kind"]["children"][0]["kind"]["path"]["subpaths"][0]["anchors"][0]["p"])
        w_c = figure.measure("A", figure.LANE_SIZE)[0]
        bc = text_layout.box_offsets(w_c, figure.LANE_SIZE, 90.0, "Center")
        xi_c = figure.trans_meta(m_c)[2]                       # 03 的拉直坐标（道宽累加）
        seg_c_cm = _fig_seg_origin(seg_c)[1]
        cx_c = ((xi_c[1][0] + xi_c[1][1]) / 2.0 - seg_c_cm) * vc_file.PT_PER_CM
        assert abs(lab_c["label lane 2"]["y"] + bc[3] - (gy_c - figure.LANE_GAP_PT)) < 0.01, "竖排泳道名的框底不在胶顶上方 4 pt"
        assert abs(lab_c["label lane 2"]["x"] + (bc[0] + bc[2]) / 2.0 - (gx_c + cx_c)) < 0.01, "竖排泳道名没在泳道中心"
        fig_c = next(a["rect"] for a in d_c["artboards"] if a["name"] == "Figure")
        assert gy_c - fig_c["y0"] >= w_c + figure.LANE_GAP_PT + figure.PAD_CM * vc_file.PT_PER_CM - 1e-6, "页顶没装下竖排的字"
        wm_c = figure.measure("100 kD", figure.MARKER_SIZE)[0]
        bm_c = text_layout.box_offsets(wm_c, figure.MARKER_SIZE, 90.0, "Right")
        assert abs(lab_c["label band 100"]["x"] + bm_c[2] - (gx_c - figure.MARKER_GAP_PT)) < 0.01, "竖排 marker 标签的内边不在胶左 4 pt"
        assert fig_c["x0"] <= gx_c - figure.MARKER_GAP_PT + bm_c[0] + 1e-6, "竖排 marker 标签越出页面左边"
        assert fig_c["y0"] <= lab_c["label band 100"]["y"] + bm_c[1] + 1e-6, "竖排 marker 标签越出页面上边"
        back_c, _n = workbench.from_document(d_c)          # sync 的口径：模型从文档读回（含 transform）
        assert figure.plan_sync(d_c, back_c, rep_c)[0] == [], "竖排 render 完第一次 sync 却有改动"

        # (c) sync：用户在 app 里把 label lane 2 转 90° → 只挪位置（不改角度），角度记进 ep-meta
        m0, _sd = workbench.from_image(png_c, 8.6, 6.25, 15, 0.52, names_c, mk_c, 1, meta={"skill": "ep-craft"})
        rep0 = profiles.analyze(m0, png_c, names_c)
        d_u = vc_file.loads(vc_file.dumps(figure.build_document(m0, rep0, png_c, "t")))[0]["document"]
        top_u = {"format": "vectorcraft", "version": 4, "document": d_u, "images": {}}
        lab_u = vc_file.lay_children(vc_file.layer_by_name(d_u, "labels"))
        n2 = [n for n in lab_u if n["name"] == "label lane 2"][0]
        n2["kind"]["xf"] = vc_file.rot_xf(n2["kind"]["xf"][4], n2["kind"]["xf"][5], 90.0)
        m_u, _notes = workbench.from_document(d_u)
        rep_u = profiles.analyze(m_u, png_c, [None] * 15)
        ops_u, meta_u = figure.plan_sync(d_u, m_u, rep_u)
        touched = [op for op in ops_u if op.get("id") == n2["id"]]
        assert touched and all(op["op"] == "move" for op in touched), touched
        assert abs(meta_u["lane_angles"][1] - 90.0) < 1e-9 and meta_u["lane_angles"][0] is None, meta_u["lane_angles"]
        figure.apply_ops_json(top_u, ops_u)
        assert vc_file.text_info(n2)["angle"] == 90.0, "sync 把用户转的角度改回去了"
        seg_u = [n for n in vc_file.lay_children(vc_file.layer_by_name(d_u, "gel")) if n["name"] == "gel seg 1"][0]
        gxu, gyu = (seg_u["kind"]["children"][0]["kind"]["path"]["subpaths"][0]["anchors"][0]["p"])
        bu = text_layout.box_offsets(w_c, figure.LANE_SIZE, 90.0, "Center")
        assert abs(n2["kind"]["xf"][5] + bu[3] - (gyu - figure.LANE_GAP_PT)) < 0.01, "转过的标签没按竖排重新落位"
        m_u2, _n = workbench.from_document(d_u)
        assert figure.plan_sync(d_u, m_u2, profiles.analyze(m_u2, png_c, [None] * 15))[0] == [], "第二次 sync 不幂等"

        # (d) 配置入口：lanes.json 每项 {text, angle}；markers.json 每项 angle
        from epcraft.gel import session as gel_session
        p_lanes = os.path.join(td, "lanes.json")
        with open(p_lanes, "w", encoding="utf-8") as f:
            json.dump({"labels": ["M", {"text": "A", "angle": 90}, ""], "marker_lanes": [1, 2]}, f)
        p_mk = os.path.join(td, "mk.json")
        with open(p_mk, "w", encoding="utf-8") as f:
            json.dump({"labels": [{"text": "100 kD", "angle": -90}, "10 kD"]}, f)
        assert gel_session.lanes_and_markers(types.SimpleNamespace(markers=p_mk, preset=None, lanes=p_lanes), 15)[:2] == \
            (["M", "A", ""] + [""] * 12, [None, 90.0, None] + [None] * 12)
        m_cfg, _sd = workbench.from_image(png_c, 8.6, 6.25, 15, 0.52, ["M", "A"] + [""] * 13,
                                          [{"text": "100 kD", "angle": -90}, "10 kD", "5 kD"], 1,
                                          marker_rows_cm=rows_c[:3], meta={"skill": "ep-craft"})
        assert m_cfg["meta"]["marker_labels"][0]["angle"] == -90.0 and "angle" not in m_cfg["meta"]["marker_labels"][1], \
            m_cfg["meta"]["marker_labels"]
    ok += 1

    # 80) 泳道匹配 = 从左往右数（V11，Issue #1 的最终口径）：第 i 条新泳道就是第 i 条旧泳道，不看距离、
    #     不设容差 —— 把最外侧那条线拖到胶边（中心 0.660 → 0.3949，正好半个孔距）名字不变；
    #     删一条 → 后面的名字前移；多一条 → 尾巴是 None；`tol` 参数已无效。
    prev15 = [0.660 + 0.520 * k for k in range(15)]
    assert workbench.match_lanes(prev15, prev15) == list(range(15))
    moved = [0.3949] + prev15[1:]                          # 第 1 条线拖到胶边：中心 0.660 → 0.3949
    assert workbench.match_lanes(prev15, moved) == list(range(15)), "拖边把名字弄丢了"
    assert workbench.match_lanes(prev15, prev15[1:]) == list(range(14))            # 删第 1 道 → 前移
    assert workbench.match_lanes(prev15, prev15 + [prev15[-1] + 0.52]) == list(range(15)) + [None]
    assert workbench.match_lanes([], [1.0, 2.0]) == [None, None]
    assert workbench.match_lanes([0.0, 1.0], []) == []
    assert workbench.match_lanes([0.0, 1.0], [0.90], tol=0.05) == [0]             # tol 不再起作用
    names15 = ["M"] + ["L%d" % i for i in range(1, 15)]
    fake_m = {"lanes": [_lane(0.0, 0.7898)]
                        + [_lane(prev15[i] - 0.26, prev15[i] + 0.26)
                           for i in range(1, 15)]}
    assert workbench.lane_names_after(fake_m, prev15, names15) == names15, "拖边后名字没留住"
    ok += 1

    # 120) 数量错配 + 闸门失败不再是错误（ep-bdt）：k<N → 只挂前 k 个 MW、picked<need 记进
    #      marker_confidence；多出来的带不落线；尾部空槽不落线；劈峰只提示、不并峰。
    assert workbench.rows_needed(["250", {"text": "21/20 kD", "rows": 2}, "10"]) == 4
    with tempfile.TemporaryDirectory() as td:
        gd = os.path.join(td, "gel.png")
        _synth_wells(gd, first_cm=0.70, pitch_cm=0.52, ladder_rows_cm=[1.0, 1.6, 2.3, 3.1])
        pngd = open(gd, "rb").read()
        namesd = ["M"] + [""] * 14
        # 6 个 MW 槽、只给 4 条带 → 前 4 个槽按序落线，后 2 个不落线（不是错误）
        md, _sd = workbench.from_image(pngd, 8.6, 6.25, 15, 0.52, namesd, ["100", "70", "50", "25", "15", "10"],
                                       1, marker_rows_cm=[1.0, 1.6, 2.3, 3.1])
        assert [b["mw"] for b in md["bands"]] == [100.0, 70.0, 50.0, 25.0], md["bands"]
        conf = md["meta"]["marker_confidence"]
        assert conf["picked"] == 4 and conf["need"] == 6 and conf["ok"] is False, conf
        assert any("只挂前 4 个" in n for n in conf["notes"]), conf["notes"]
        assert not workbench.validate(md), workbench.validate(md)
        # 带比槽多：多出的不落线
        mo, _sd = workbench.from_image(pngd, 8.6, 6.25, 15, 0.52, namesd, ["100", "50", "10"], 1,
                                       marker_rows_cm=[1.0, 1.6, 2.3, 3.1])
        assert [b["mw"] for b in mo["bands"]] == [100.0, 50.0, 10.0], mo["bands"]
        mco = mo["meta"]["marker_confidence"]
        assert mco["picked"] == 3 and mco["need"] == 3 and mco["ok"] is False, mco
        assert any("多 1 条" in n for n in mco["notes"]), mco["notes"]
        # rows 2 但只有一个数字：第 2 个槽是 None —— 不落线，后面的槽不会因此挪位
        mk_rows = [{"text": "100", "rows": 2}, "70", "50"]
        mr, _sd = workbench.from_image(pngd, 8.6, 6.25, 15, 0.52, namesd, mk_rows, 1,
                                       marker_rows_cm=[1.0, 1.6, 2.3, 3.1])
        assert [b["mw"] for b in mr["bands"]] == [100.0, 70.0, 50.0], mr["bands"]
        mcr = mr["meta"]["marker_confidence"]
        assert mcr["picked"] == 3 and mcr["need"] == 4, mcr
        assert any("后面 1 行没有 MW" in n for n in mcr["notes"]), mcr["notes"]
    # 低置信标记：marker_confidence.ok = false → fig.mw.json 的 calibration.low_confidence = true，
    # 报告首注换成「低置信，可人工核对」；ok 的报告不带这个键（旧文档 sync 后逐字节不变）
    from epcraft.gel import session as _gs
    rep_low = _gs.mark_low_confidence({"meta": {"marker_confidence": {"ok": False, "gate": "断崖不够"}}},
                                      {"calibration": {"method": "interp", "marker_lane": 1, "points": []},
                                       "notes": ["别的提示"]})
    assert rep_low["calibration"]["low_confidence"] is True
    assert "置信度低" in rep_low["notes"][0] and "别的提示" in rep_low["notes"], rep_low["notes"]
    rep_ok = _gs.mark_low_confidence({"meta": {"marker_confidence": {"ok": True}}},
                                     {"calibration": {"method": "interp", "marker_lane": 1, "points": []},
                                      "notes": []})
    assert "low_confidence" not in rep_ok["calibration"] and not rep_ok["notes"], rep_ok
    # 劈峰：两条带挨得只有相邻带距的 1/6 → 提示「识别条带偏多」，两条带照样各占一个槽（不并峰、不拦截）
    with tempfile.TemporaryDirectory() as td:
        gs = os.path.join(td, "gel.png")
        _synth_wells(gs, first_cm=0.70, pitch_cm=0.52, ladder_rows_cm=[1.0, 1.1, 1.7, 2.4, 3.1])
        pngs = open(gs, "rb").read()
        ms, _sds = workbench.from_image(pngs, 8.6, 6.25, 15, 0.52, namesd, ["100", "70", "50", "25", "10"], 1,
                                        marker_rows_cm=[1.0, 1.1, 1.7, 2.4, 3.1])
        assert len(ms["bands"]) == 5, ms["bands"]
        assert any("识别条带偏多" in n for n in ms["meta"]["marker_confidence"]["notes"]), \
            ms["meta"]["marker_confidence"]["notes"]
    ok += 1

    # 121) edit（doc_edit.plan_edit）：在 render 出的文档上改 trim / marker 泳道 / 泳道名 → ops 落到文件 JSON
    #      （apply_ops_json，与控制口执行器一一对应）后读回就是要的样子；同样的改动再规划一次 = 0 个操作；
    #      没有标签对象的空道改名 → 写进 ep-meta，随后的 sync 按 lane_angles 新建（90° 的胶上新标签也是 90°）。
    with tempfile.TemporaryDirectory() as td:
        ge = os.path.join(td, "gel.png")
        _synth_wells(ge, first_cm=0.70, pitch_cm=0.52, ladder_rows_cm=[1.0, 1.6, 2.3, 3.1])
        pnge = open(ge, "rb").read()
        names_e = ["M", "A", "B"] + [""] * 12
        mk_e = ["100 kD", "50 kD", "25 kD", "10 kD"]
        me, _sd = workbench.from_image(pnge, 8.6, 6.25, 15, 0.52, names_e, mk_e, 1,
                                       meta={"skill": "ep-craft", "label_angle": {"lane": 90.0, "marker": 0.0}})
        repe = profiles.analyze(me, pnge, names_e)
        tope, _b = vc_file.loads(vc_file.dumps(figure.build_document(me, repe, pnge, "t")))
        de = tope["document"]
        m0, _n = workbench.from_document(de)
        assert doc_edit.current_names(de, m0) == names_e, doc_edit.current_names(de, m0)
        ops, lines = doc_edit.plan_edit(de, m0, trim=[1] + list(range(8, 16)), marker_lane=2,
                                        names={2: "WT", 4: "KO"})
        assert lines and any(o["op"] == "create" for o in ops), ops
        figure.apply_ops_json(tope, ops)
        m1, _n = workbench.from_document(tope["document"])
        assert [i for i, ln in enumerate(m1["lanes"], 1) if ln["trimmed"]] == [1] + list(range(8, 16))
        assert m1["marker_lane"] == 2, m1["marker_lane"]
        assert [b["y_cm"] for b in m1["bands"]] == [b["y_cm"] for b in m0["bands"]]
        assert doc_edit.current_names(tope["document"], m1)[:4] == ["M", "WT", "B", "KO"]
        assert doc_edit.plan_edit(tope["document"], m1, trim=[1] + list(range(8, 16)), marker_lane=2,
                                  names={2: "WT", 4: "KO"}) == ([], [])
        rep1 = profiles.analyze(m1, pnge, [None] * 15)
        ops_s, meta_s = figure.plan_sync(tope["document"], m1, rep1)
        made = [o["spec"] for o in ops_s if o["op"] == "create" and o["spec"]["name"] == "label lane 4"]
        assert len(made) == 1 and made[0]["text"] == "KO" and abs(made[0]["angle"] - 90.0) < 1e-9, made
        assert meta_s["lane_names"][:4] == ["M", "WT", "B", "KO"], meta_s["lane_names"][:4]
        # marker 泳道换到胶的另一侧（左 → 右）：已有的右对齐 marker 标签按它自己的对齐落位，整个框在胶右边外面
        figure.apply_ops_json(tope, ops_s)
        m2, _n = workbench.from_document(tope["document"])
        ops2, _l = doc_edit.plan_edit(tope["document"], m2, marker_lane=7)
        figure.apply_ops_json(tope, ops2)
        m3, _n = workbench.from_document(tope["document"])
        ops3, _meta3 = figure.plan_sync(tope["document"], m3, profiles.analyze(m3, pnge, [None] * 15))
        figure.apply_ops_json(tope, ops3)
        d3 = tope["document"]
        clips = [c for n in vc_file.lay_children(vc_file.layer_by_name(d3, "gel")) if n["name"].startswith("gel seg ")
                 for c in n["kind"]["children"] if c["kind"].get("clipping")]
        gel_r = max(a["p"][0] for c in clips for a in c["kind"]["path"]["subpaths"][0]["anchors"])
        bl = [vc_file.text_info(n) for n in vc_file.lay_children(vc_file.layer_by_name(d3, "labels"))
              if n["name"].startswith("label band ")]
        assert len(bl) == 4 and all(t["justify"] == "Right" for t in bl), [t["justify"] for t in bl]
        for t in bl:
            left = t["x"] - figure.measure(t["text"], t["size"])[0]
            assert left >= gel_r + figure.MARKER_GAP_PT - 0.01, (t["text"], left, gel_r)
        for bad in ({"trim": [16]}, {"trim": list(range(1, 16))}, {"marker_lane": 0}, {"names": {16: "x"}}):
            try:
                doc_edit.plan_edit(de, m0, **bad)
                raise AssertionError("越界没拒绝：%r" % bad)
            except workbench.WorkbenchError:
                pass
    assert doc_edit.shifted(["", "M", "A", "B"], 1) == ["", "", "M", "A"]
    assert doc_edit.shifted(["", "M", "A", "B"], -1) == ["M", "A", "B", ""]
    ok += 1

    # 122) 样品带刻度（ep-xfu.2，spec §4.2/§4.4 + five-canvas §2）：render 的刻度都在 sample bands 图层
    #      （紧挨 analysis 上面、解锁、不打印）、名字 peak n.k（k = 道内自上而下）、绿色 0.5 pt、位置在
    #      03 - Transformation 的拉直图上、仍以道中心 ±0.08 cm；marker 道没有刻度；analysis 层 = tag n
    #      + t-tag n（03 上的泳道号）+ 每道每个锚点一条 edge n.k 参考线（这个 2 锚点 fixture 就是
    #      首 / 末两条；没有 window 层了）。add_workbench 的 peaks 入口同样按新图层与新名字写。
    L5 = {l["name"]: l for l in d5["layers"]}
    lay_names5 = [l["name"] for l in d5["layers"]]
    assert lay_names5.index("sample bands") == lay_names5.index("analysis") + 1, lay_names5
    assert vc_file.layer_flags(L5["sample bands"]) == (True, False, False)
    an5 = vc_file.lay_children(L5["analysis"])
    tags5 = [n for n in an5 if (n.get("name") or "").startswith("tag ")]
    ttags5 = [n for n in an5 if (n.get("name") or "").startswith("t-tag ")]
    edges5 = [n for n in an5 if (n.get("name") or "").startswith("edge ")]
    assert [n["name"] for n in tags5] == ["tag %d" % i for i in range(1, 16)], [n["name"] for n in tags5]
    assert [n["name"] for n in ttags5] == ["t-tag %d" % i for i in range(1, 16)], [n["name"] for n in ttags5]
    assert all(n["kind"]["type"] == "text" for n in tags5 + ttags5)
    assert [n["name"] for n in edges5] == ["edge %d.%d" % (i, k) for i in range(1, 16) for k in (1, 2)]
    assert len(an5) == len(tags5) + len(ttags5) + len(edges5), [n["name"] for n in an5]
    ticks5 = vc_file.lay_children(L5["sample bands"])
    assert all(re.match(r"^peak \d+\.\d+$", n["name"] or "") for n in ticks5), [n["name"] for n in ticks5]
    by5 = {}
    for n in ticks5:
        lane, k = [int(v) for v in n["name"].split()[1].split(".")]
        (x0, y0), (x1, y1) = vc_file.line_ends(n)
        by5.setdefault(lane, []).append((k, (y0 + y1) / 2.0, x0, x1))
        st = next(it for it in n["appearance"]["items"] if it["kind"] == "stroke")
        assert st["width"] == 0.5 and abs(st["paint"]["color"]["g"] - 0.6) < 1e-9, st
    want5 = {ln["lane"]: [b["y_cm"] for b in ln["bands"]]
             for ln in rep5["lanes"] if not ln["marker"] and ln["bands"]}
    assert set(by5) == set(want5), (sorted(by5), sorted(want5))
    assert m5["marker_lane"] not in by5, "marker 道不该有样品带刻度"
    PT5 = vc_file.PT_PER_CM
    tx5, ty5 = vc_file.transformed_origin(d5)                  # 刻度贴在 03 的拉直图上，不是 02 原胶
    tr5 = json.loads(vc_file.text_info(
        vc_file.lay_children(L5["ep-meta"])[0])["text"])["transform"]
    ints5, acc5 = [], 0.0
    for wcm5 in tr5["lane_widths_cm"]:
        ints5.append((acc5, acc5 + wcm5))
        acc5 += wcm5
    centres5 = [(a + b) / 2.0 for a, b in ints5]
    for lane, rows in by5.items():
        rows.sort()
        assert [k for k, *_ in rows] == list(range(1, len(rows) + 1)), rows       # 道内自上而下编号
        ys = [y for _k, y, _x0, _x1 in rows]
        assert all(a < b for a, b in zip(ys, ys[1:])), ys
        assert all(abs(a - (ty5 + y * PT5)) < 1e-6 for a, y in zip(ys, want5[lane])), (lane, ys)
        cx5 = tx5 + centres5[lane - 1] * PT5
        for _k, _y, x0, x1 in rows:
            assert abs(x0 - (cx5 - 0.08 * PT5)) < 1e-6 and abs(x1 - (cx5 + 0.08 * PT5)) < 1e-6, (lane, x0, x1)
    doc_w = vc_file.new_doc("w")
    key_w, wpx_w, hpx_w = vc_file.add_image(doc_w, png5)
    layers_w = workbench.make_layers(doc_w)
    workbench.add_workbench(doc_w, layers_w, m5, key_w, wpx_w, hpx_w, x0=0.0,
                            peaks=[(6, 3.0), (6, 2.0), (1, 2.5), (4, 2.685)], tags=False)
    assert [n["name"] for n in vc_file.lay_children(layers_w["sample bands"])] == \
        ["peak 4.1", "peak 6.1", "peak 6.2"], [n["name"] for n in vc_file.lay_children(layers_w["sample bands"])]
    assert vc_file.lay_children(layers_w["analysis"]) == [], "analysis 层不该再有刻度"
    ok += 1

    # 123) ep-meta 的 peak_auto（spec §4.6）：render 与 sync 写刻度时都记「这一轮检测器叫出的样品带」
    #      （id 键是泳道号字符串、自上而下、四位小数；marker 道与空道不列）；其它 ep-meta 键原样；
    #      render 写出的文档第一次 sync 仍是 0 个操作，peak_auto 原样留着。
    from epcraft.gel import session as gel_session
    raw5 = {}
    profiles.analyze(m5, png5, names5, overrides={}, raw=raw5)    # 与 pipeline 首跑同一句（无 override）
    pa5 = gel_session.peak_auto(raw5, m5["marker_lane"])
    want_pa = {str(ln["lane"]): [b["y_cm"] for b in ln["bands"]]
               for ln in rep5["lanes"] if not ln["marker"] and ln["bands"]}
    assert pa5 == want_pa, (pa5, want_pa)
    assert str(m5["marker_lane"]) not in pa5
    assert gel_session.peak_auto({1: [0.5], 2: [1.234567, 0.23454], 3: []}, 1) == \
        {"2": [0.2345, 1.2346]}, "cm 要四位小数、marker/空道不列"
    m5r = copy.deepcopy(m5)
    m5r["meta"].update(gel_session.meta_state(m5r, raw5))         # 与 pipeline 首跑同一句
    assert m5r["meta"]["peak_auto"] == pa5
    assert {k: v for k, v in m5r["meta"].items() if k not in ("bands", "peak_auto")} == m5["meta"], "其它键被动了"
    top_r, _b = vc_file.loads(vc_file.dumps(figure.build_document(m5r, rep5, png5, "t")))
    d_r = top_r["document"]
    meta_r = json.loads(vc_file.text_info(
        vc_file.lay_children(vc_file.layer_by_name(d_r, "ep-meta"))[0])["text"])
    assert meta_r["peak_auto"] == pa5 and meta_r["bands"] == m5r["meta"]["bands"], meta_r
    back_r, _n = workbench.from_document(d_r)                     # sync 的口径：模型从文档读回
    raw_r = {}
    rep_r = profiles.analyze(back_r, png5, [None] * 15, raw=raw_r)
    back_r["meta"].update(gel_session.meta_state(back_r, raw_r))   # 与后续阶段同一句
    ops_r, meta_r2 = figure.plan_sync(d_r, back_r, rep_r)
    assert ops_r == [], ops_r[:5]
    assert meta_r2["peak_auto"] == pa5 and meta_r2["bands"] == meta_r["bands"], meta_r2
    ok += 1

    # 124) 旧文档（刻度还在 analysis 层、名字 peak <lane>，ep-meta 没有 peak_auto）：sync 时先建 sample bands
    #      层、删掉 analysis 里的旧刻度、在同一个撤销组里按 peak n.k 重建；peak_auto 记上、其它键原样；
    #      再 sync 一次 0 个操作。
    from epcraft.gel import session as _gs
    d_old = json.loads(json.dumps(d5))
    L_old = {l["name"]: l for l in d_old["layers"]}
    old_ids = []
    for n in list(vc_file.lay_children(L_old["sample bands"])):
        n["name"] = "peak %d" % int(n["name"].split()[1].split(".")[0])   # 旧版：同道所有刻度同名
        old_ids.append(n["id"])
        vc_file.lay_children(L_old["analysis"]).append(n)
    d_old["layers"] = [l for l in d_old["layers"] if l["name"] != "sample bands"]
    mt_old = [n for n in vc_file.lay_children(vc_file.layer_by_name(d_old, "ep-meta")) if n["name"] == "ep-meta"][0]
    mo = json.loads(vc_file.text_info(mt_old)["text"])
    mo.pop("peak_auto", None)
    mt_old["kind"]["runs"][0]["text"] = json.dumps(mo, ensure_ascii=False, separators=(",", ":"))
    assert "sample bands" not in {l["name"] for l in d_old["layers"]}
    m_old, _n = workbench.from_document(d_old)
    raw_old = {}
    rep_old = profiles.analyze(m_old, png5, [None] * 15, raw=raw_old)
    m_old["meta"].update(_gs.meta_state(m_old, raw_old))
    top_old = {"format": "vectorcraft", "version": 4, "document": d_old, "images": top5["images"]}
    ops_old, meta_old = figure.plan_sync(d_old, m_old, rep_old)
    add_lay = [op for op in ops_old if op["op"] == "layer"]
    assert len(add_lay) == 1 and add_lay[0]["name"] == "sample bands", add_lay
    assert set(old_ids) <= {op["id"] for op in ops_old if op["op"] == "delete"}, "旧刻度没删"
    made = [op["spec"] for op in ops_old if op["op"] == "create" and op["layer"] == "sample bands"]
    assert made and all(re.match(r"^peak \d+\.\d+$", sp["name"]) for sp in made), [sp["name"] for sp in made]
    made_an = [op["spec"] for op in ops_old if op["op"] == "create" and op["layer"] == "analysis"]
    assert all((sp["kind"] == "text") == (sp["name"].startswith(("tag ", "t-tag "))) for sp in made_an), made_an
    assert [sp["name"] for sp in made_an if sp["kind"] == "text"] == \
        ["tag %d" % i for i in range(1, 16)] + ["t-tag %d" % i for i in range(1, 16)]
    assert [sp["name"] for sp in made_an if sp["kind"] == "line"] == \
        ["edge %d.%d" % (i, k) for i in range(1, 16) for k in (1, 2)]
    assert meta_old["peak_auto"] == pa5, meta_old.get("peak_auto")
    figure.apply_ops_json(top_old, ops_old)
    L_new = {l["name"]: l for l in d_old["layers"]}
    assert "sample bands" in L_new
    assert [n["name"] for n in vc_file.lay_children(L_new["sample bands"])] == [sp["name"] for sp in made]
    an_new = vc_file.lay_children(L_new["analysis"])
    assert [n["name"] for n in an_new if (n.get("name") or "").startswith("tag ")] == \
        ["tag %d" % i for i in range(1, 16)] and \
        not ({n["id"] for n in an_new} & set(old_ids)), "analysis 里还有旧刻度"
    meta_old_txt = json.loads(vc_file.text_info(
        [n for n in vc_file.lay_children(L_new["ep-meta"]) if n["name"] == "ep-meta"][0])["text"])
    assert meta_old_txt["peak_auto"] == pa5, meta_old_txt.get("peak_auto")
    keep_old = lambda m: {k: v for k, v in m.items() if k not in ("bands", "peak_auto")}   # noqa: E731
    assert keep_old(meta_old_txt) == keep_old(mo), "其它 ep-meta 键被动了"
    m_new, _n = workbench.from_document(d_old)                    # 迁移后：再 sync 一次 0 个操作
    raw_new = {}
    rep_new = profiles.analyze(m_new, png5, [None] * 15, raw=raw_new)
    m_new["meta"].update(_gs.meta_state(m_new, raw_new))
    ops_new, meta_new = figure.plan_sync(d_old, m_new, rep_new)
    assert ops_new == [], ops_new[:5]
    assert meta_new["peak_auto"] == pa5
    ok += 1

    # 124b) 旧文档还留着 window 层（两条橙色横线）：第一次 sync 把它退休（删线 + 改名 + 隐藏），
    #       之后再也找不到 `window`，所以再 sync 一次 0 个操作（幂等）。
    def _add_legacy_window(doc):
        """往文档里塞一个旧版的 window 层（两条橙色横线），返回 (图层, 两条线的 id)。"""
        lay = copy.deepcopy(vc_file.layer_by_name(doc, "trimmed"))    # 借现成图层当壳，省得拼模板
        lay["id"] = max([l["id"] for l in doc["layers"]] + [0]) + 1
        lay["name"] = "window"
        lay["visible"] = True
        lay.pop("locked", None)
        lay["kind"]["children"] = [
            vc_file.line({"tpl": vc_file._template(vc_file.TEMPLATE), "next": 0, "top": {"document": doc}},
                         nm, (0.0, 20.0 + 40.0 * i), (300.0, 20.0 + 40.0 * i), (1.0, 0.55, 0.0), 0.5)
            for i, nm in enumerate(("top", "bottom"))]
        for c, i in zip(lay["kind"]["children"], (1, 2)):
            c["id"] = lay["id"] + i
        doc["layers"].append(lay)
        return lay, [c["id"] for c in lay["kind"]["children"]]

    d_win = json.loads(json.dumps(d5))
    wl, win_ids = _add_legacy_window(d_win)
    m_win, _n = workbench.from_document(d_win)
    raw_win = {}
    rep_win = profiles.analyze(m_win, png5, [None] * 15, raw=raw_win)
    m_win["meta"].update(_gs.meta_state(m_win, raw_win))
    top_win = {"format": "vectorcraft", "version": 4, "document": d_win, "images": top5["images"]}
    ops_win, _meta_win = figure.plan_sync(d_win, m_win, rep_win)
    ret = [op for op in ops_win if op["op"] == "retire"]
    assert len(ret) == 1, [op["op"] for op in ops_win][:5]
    assert ret[0]["id"] == wl["id"] and ret[0]["kids"] == win_ids, ret[0]
    assert ret[0]["name"] == workbench.RETIRED_WINDOW, ret[0]
    figure.apply_ops_json(top_win, ops_win)
    L_win = {l["name"]: l for l in d_win["layers"]}
    assert "window" not in L_win and workbench.RETIRED_WINDOW in L_win, sorted(L_win)
    assert vc_file.lay_children(L_win[workbench.RETIRED_WINDOW]) == [], "旧横线没删干净"
    assert L_win[workbench.RETIRED_WINDOW].get("visible") is False, "退休的 window 层没藏起来"
    m_win2, _n = workbench.from_document(d_win)
    raw_win2 = {}
    rep_win2 = profiles.analyze(m_win2, png5, [None] * 15, raw=raw_win2)
    m_win2["meta"].update(_gs.meta_state(m_win2, raw_win2))
    ops_win2, _meta_win2 = figure.plan_sync(d_win, m_win2, rep_win2)
    assert [op for op in ops_win2 if op["op"] == "retire"] == [], "退休不是幂等的"

    # 重建 Workbench（crop-to-workbench 的 _clear_workbench）也要把旧 window 层退休，
    # 否则重裁之后那两条旧横线还留在画布上。
    from epcraft.workflow import workbench as _wfwb
    d_re = json.loads(json.dumps(d5))
    _add_legacy_window(d_re)
    _wfwb._clear_workbench({"top": {"document": d_re}}, d_re)
    L_re = {l["name"]: l for l in d_re["layers"]}
    assert "window" not in L_re and workbench.RETIRED_WINDOW in L_re, sorted(L_re)
    assert vc_file.lay_children(L_re[workbench.RETIRED_WINDOW]) == [], "重建 Workbench 时旧横线没清掉"
    assert L_re[workbench.RETIRED_WINDOW].get("visible") is False
    ok += 1

    # 125–129) 样品带 override（ep-xfu.4，spec §4.6 / §7.5）：analyze 认 {道: {suppress, add}}，
    #      suppress 只去掉 MIN_SEP_CM 以内的检测器带、add 在画出的 y 上按 call_bands 的同一口径量
    #      （manual=True、显著度 ≤ 0 记 0、MW 按 y 换算、参与 strongest 与排序）；无 override 时报告与
    #      改动前逐字段相同；raw / peak_auto 始终是**抑制之前**的检测器叫带，手加带不混进去；
    #      mw_report 给手加带标 ✎；Profiles 画板与 sample bands 刻度跟着报告走。
    from epcraft.gel import session as _gs_ov
    with tempfile.TemporaryDirectory() as td:
        gp_ov = os.path.join(td, "gel.png")
        rows_ov = [1.0, 2.0, 3.0, 4.0]
        draw_ov = []
        for y in rows_ov:                                                  # marker 道 1
            draw_ov += ["-fill", "gray(60)", "-draw", "rectangle 40,%d 80,%d" % (y * 100 - 3, y * 100 + 2)]
        draw_ov += ["-fill", "gray(60)", "-draw", "rectangle 140,247 180,252"]    # 样品道 2：浓带 y≈2.495
        draw_ov += ["-fill", "gray(150)", "-draw", "rectangle 140,347 180,352"]   # 样品道 2：淡带 y≈3.495
        _run([MAGICK, "-size", "860x625", "xc:gray(200)"] + draw_ov + ["-depth", "8", gp_ov])
        png_ov = open(gp_ov, "rb").read()
        mdl_ov = {"gel": {"width_cm": 8.6, "height_cm": 6.25},          # 相邻泳道共用分隔线（拉直的要求）
                  "lanes": [_lane(0.35, 0.85), _lane(0.85, 1.85), _lane(1.85, 2.35)],
                  "bands": [{"mw": m, "y_cm": y} for m, y in zip((100.0, 50.0, 25.0, 12.5), rows_ov)],
                  "marker_lane": 1, "meta": {}}
        names_ov = ["M", "S", "X"]

        # 125) 无 override（None 与 {} 一样）：样品道的报告等于改动前的老公式（基线在测试里重算），只多出
        #      manual=False；raw 记样品道抑制之前的检测器叫带（marker 道的带来自 band 线，不进 raw）。
        rep_none = profiles.analyze(mdl_ov, png_ov, names_ov)
        assert rep_none == profiles.analyze(mdl_ov, png_ov, names_ov, overrides={})
        baseline = _baseline_bands(mdl_ov, png_ov)
        others = [ln for ln in rep_none["lanes"] if not ln["marker"]]
        assert [[{k: v for k, v in b.items() if k != "manual"} for b in ln["bands"]] for ln in others] == \
            [baseline[ln["lane"] - 1] for ln in others], "无 override 时样品道报告变了"
        mk = rep_none["lanes"][0]                              # marker 道按 ep-9ji：带 = band 线
        assert mk["band_source"] == "lines" and mk["bands"] and all(b["manual"] is False for b in mk["bands"]), \
            mk["bands"]
        assert all("line_y_cm" in b and "snapped" in b for b in mk["bands"]), mk["bands"]
        assert all(b["manual"] is False for ln in others for b in ln["bands"])
        assert all(set(b) == {"y_cm", "prominence", "snr", "width_cm", "mw_kda", "extrapolated",
                              "strongest", "manual"} for ln in others for b in ln["bands"])
        raw_none = {}
        profiles.analyze(mdl_ov, png_ov, names_ov, raw=raw_none)
        assert raw_none == {ln["lane"]: [b["y_cm"] for b in baseline[ln["lane"] - 1]] for ln in others}
        auto2 = rep_none["lanes"][1]["bands"]
        assert len(auto2) == 2 and abs(auto2[0]["y_cm"] - 2.5) < 0.02 and abs(auto2[1]["y_cm"] - 3.5) < 0.02, auto2
        assert [b["manual"] for b in auto2] == [False, False] and auto2[0]["strongest"] is True
        ok += 1

        # 126) suppress：只去掉落在 MIN_SEP_CM（0.05 cm）以内的检测器带，邻带与别的道不动；
        #      恰好 0.05 cm 记「以内」、0.10 cm 不算；raw 仍是抑制之前的两条。
        y0, y1 = auto2[0]["y_cm"], auto2[1]["y_cm"]
        raw_s = {}
        rep_s = profiles.analyze(mdl_ov, png_ov, names_ov, overrides={2: {"suppress": [y0]}}, raw=raw_s)
        assert [b["y_cm"] for b in rep_s["lanes"][1]["bands"]] == [y1], rep_s["lanes"][1]["bands"]
        assert [b["manual"] for b in rep_s["lanes"][1]["bands"]] == [False]
        assert rep_s["lanes"][0]["bands"] == rep_none["lanes"][0]["bands"], "marker 道被动了"
        assert rep_s["lanes"][2]["bands"] == [], "空道被动了"
        assert raw_s[2] == [y0, y1], raw_s
        for dy, gone in ((0.05, True), (0.10, False)):
            rep_t = profiles.analyze(mdl_ov, png_ov, names_ov,
                                     overrides={"2": {"suppress": [round(y0 + dy, 4)]}})
            ys_t = [b["y_cm"] for b in rep_t["lanes"][1]["bands"]]
            assert (y0 not in ys_t) == gone and y1 in ys_t, (dy, ys_t)
        ok += 1

        # 127) add：在浓带自己的 y 上（先 suppress 再 add，= 拖动语义）量出的指标与自动带**逐值相同**
        #      （同一套口径）；manual=True、MW 按 y 换算、按 y 插进排序；空白处补的带照列，显著度/SNR 记 0。
        raw_d = {}
        rep_d = profiles.analyze(mdl_ov, png_ov, names_ov,
                                 overrides={"2": {"suppress": [y0], "add": [y0]}}, raw=raw_d)
        bands_d = rep_d["lanes"][1]["bands"]
        assert [b["y_cm"] for b in bands_d] == [y0, y1], "手加带没按 y 排序"
        assert [b["manual"] for b in bands_d] == [True, False]
        man, auto1 = bands_d[0], bands_d[1]
        assert man["prominence"] == auto2[0]["prominence"] and man["snr"] == auto2[0]["snr"] and \
            man["width_cm"] == auto2[0]["width_cm"], (man, auto2[0])
        assert man["mw_kda"] == auto2[0]["mw_kda"] and man["extrapolated"] == auto2[0]["extrapolated"]
        assert man["strongest"] is True and auto1["strongest"] is False, "手加带该是最强带（画得比另一条深）"
        assert raw_d[2] == [y0, y1], "手加带混进了 raw"
        rep_x = profiles.analyze(mdl_ov, png_ov, names_ov, overrides={"3": {"add": [2.5]}})
        b3 = rep_x["lanes"][2]["bands"]
        assert len(b3) == 1 and b3[0]["manual"] is True and b3[0]["y_cm"] == 2.5, b3
        assert b3[0]["prominence"] == 0.0 and b3[0]["snr"] == 0.0 and b3[0]["width_cm"] > 0, b3[0]
        assert b3[0]["mw_kda"] is not None and not b3[0]["extrapolated"] and b3[0]["strongest"] is True, b3[0]
        ok += 1

        # 128) peak_auto：抑制掉的带仍在（检测器原始叫带），手加带不在；marker 道 / 空道不列；
        #      mw_report 给手加带标 ✎，[主] 与 SNR 格式不变。
        pa_s = _gs_ov.peak_auto(raw_s, mdl_ov["marker_lane"])
        assert pa_s == {"2": [y0, y1]}, pa_s
        assert _gs_ov.peak_auto(raw_d, mdl_ov["marker_lane"]) == {"2": [y0, y1]}, "手加带进了 peak_auto"
        assert "1" not in pa_s and "3" not in pa_s
        assert _gs_ov.meta_state(mdl_ov, raw_s)["peak_auto"] == pa_s
        table_s = format_report_v2(rep_s)
        assert "✎" not in table_s, table_s
        table_d = format_report_v2(rep_d)
        line2 = next(x for x in table_d.splitlines() if x.strip().startswith("泳道  2 "))
        assert "[主] ✎ " in line2 and "(SNR" in line2, line2
        assert "✎" not in next(x for x in table_d.splitlines() if x.strip().startswith("泳道  3 "))
        line3 = next(x for x in format_report_v2(rep_x).splitlines() if x.strip().startswith("泳道  3 "))
        assert "[主] ✎ " in line3 and "SNR 0)" in line3, line3
        ok += 1

        # 129) Profiles 画板与 sample bands 刻度都从报告出带：道 3 空白处手加的带在 Profiles 上有
        #      一条 band 3 标记、在 03 - Transformation 上有一条 peak 3.1 刻度（y = 画出的 2.5 cm）。
        d_ov = vc_file.loads(vc_file.dumps(
            figure.build_document(mdl_ov, rep_x, png_ov, "t", layout="stack")))[0]["document"]
        L_ov = {l["name"]: l for l in d_ov["layers"]}
        t3 = [n for n in vc_file.lay_children(L_ov["sample bands"]) if (n.get("name") or "").startswith("peak 3.")]
        assert len(t3) == 1, [n.get("name") for n in vc_file.lay_children(L_ov["sample bands"])]
        (_x0_ov, ya_ov), (_x1_ov, yb_ov) = vc_file.line_ends(t3[0])
        _tx_ov, ty_ov = vc_file.transformed_origin(d_ov)        # 刻度画在 03 的拉直图上
        assert abs((ya_ov + yb_ov) / 2.0 - (ty_ov + 2.5 * vc_file.PT_PER_CM)) < 1e-6, "手加带的刻度不在 03 的 2.5 cm"
        assert len([n for n in vc_file.lay_children(L_ov["profiles"]) if n.get("name") == "band 3"]) == 1, "Profiles 没画手加带"
        ok += 1

    # 130) sync 读 sample bands 刻度出 override（ep-xfu.3，spec §4.6 / §7.5）：删一条刻度 → 该道
    #      suppress 恰好多这一个 y、邻带与别的道不动；报告 / MW 表不再列它，peak_auto 仍记着（抑制之前）；
    #      摘要写「道 2 删 y=…」；再 sync 一次 0 个操作、peak_overrides 逐字节不变。
    with tempfile.TemporaryDirectory() as td:
        top, png = _peak_doc(td)
        m0, rep0, ops0, meta0, s0, w0 = _peak_sync(top, png)
        assert ops0 == [] and w0 == [], (ops0[:5], w0)          # render 出来的文档第一次 sync 不动
        assert "peak_overrides" not in meta0, "没 override 却写了空对象"
        # 旧文档还没有 peak_auto：刻度是检测器自己写的，不差分，已有 override 原样保留
        legacy = {"lanes": m0["lanes"], "marker_lane": 1,
                  "meta": {"peak_overrides": {"2": {"suppress": [1.0]}}}}
        assert gel_session.peak_override_state(legacy, [(1.85, 3.0, None)], transformed=False)[0] == {"2": {"suppress": [1.0]}}
        y0, y1 = meta0["peak_auto"]["2"]
        assert abs(y0 - 2.495) < 0.01 and set(meta0["peak_auto"]) == {"2", "3"}, meta0["peak_auto"]
        t = _peak_tick(top, 2, 0)                                # 删掉道 2 的第一条刻度
        figure.apply_ops_json(top, [{"op": "delete", "id": t[2]["id"]}])
        m1, rep1, ops1, meta1, s1, opts1 = _peak_sync(top, png)
        assert meta1["peak_overrides"] == {"2": {"suppress": [round(y0, 4)]}}, meta1["peak_overrides"]
        assert s1 == "样品带：道 2 删 y=%.2f" % y0, s1
        assert opts1 == []
        bands1 = rep1["lanes"][1]["bands"]                       # 抑制的带没了，另一条还在
        assert [b["y_cm"] for b in bands1] == [y1], bands1
        assert meta1["peak_auto"] == meta0["peak_auto"], "peak_auto 不该被 suppress 掉"
        old_mw = next(b["mw_kda"] for b in rep0["lanes"][1]["bands"] if abs(b["y_cm"] - y0) < 1e-9)
        line2 = next(x for x in format_report_v2(rep1).splitlines() if x.strip().startswith("泳道  2 "))
        assert ("%.1f" % old_mw) not in line2 and ("%.1f" % bands1[0]["mw_kda"]) in line2, (old_mw, line2)
        assert rep1["lanes"][2]["bands"] == rep0["lanes"][2]["bands"], "别的道被动了"
        m2, rep2, ops2, meta2, s2, _w2 = _peak_sync(top, png)    # 二次 sync：0 个操作、override 不变
        assert ops2 == [], ops2[:5]
        assert json.dumps(meta2["peak_overrides"]) == json.dumps(meta1["peak_overrides"])
        assert s2 is None, s2
    ok += 1

    # 131) 画一条刻度 → add 多一个 y；拖一条 → 旧 y 进 suppress、新 y 进 add（同一次 sync 里）；
    #      没碰过的道不写 override，检测器输入变了也照常自动更新（override 不冻结别的道）。
    with tempfile.TemporaryDirectory() as td:
        top, png = _peak_doc(td)
        _peak_sync(top, png)
        tx, ty = vc_file.transformed_origin(top["document"])     # 道 4（空道）空白处画一条 y = 2.2
        x, y = tx + 3.85 * vc_file.PT_PER_CM, ty + 2.2 * vc_file.PT_PER_CM
        figure.apply_ops_json(top, [{"op": "create", "layer": "sample bands", "spec": {
            "kind": "line", "layer": "sample bands", "name": "mine",
            "a": (x - 0.08 * vc_file.PT_PER_CM, y), "b": (x + 0.08 * vc_file.PT_PER_CM, y),
            "rgb": (0.1, 0.6, 0.1), "width": 0.5}}])
        m1, rep1, _ops1, meta1, s1, _w1 = _peak_sync(top, png)
        assert meta1["peak_overrides"] == {"4": {"add": [2.2]}}, meta1["peak_overrides"]
        assert s1 == "样品带：道 4 补 y=2.20", s1
        b4 = rep1["lanes"][3]["bands"]
        assert len(b4) == 1 and b4[0]["manual"] is True and b4[0]["y_cm"] == 2.2, b4
        t = _peak_tick(top, 2, 0)                                # 拖道 2 的第一条到 2.8
        figure.apply_ops_json(top, [{"op": "move", "id": t[2]["id"], "dx": 0.0,
                                     "dy": (2.8 - t[1]) * vc_file.PT_PER_CM}])
        p2 = os.path.join(td, "gel2.png")                        # 道 3 的检测器输出也变了（带挪到窗下部）
        _peak_gel(p2, lane3_py=397)
        png2 = open(p2, "rb").read()
        m2, rep2, _ops2, meta2, s2, _w2 = _peak_sync(top, png2)
        assert meta2["peak_overrides"]["2"] == {"suppress": [round(t[1], 4)], "add": [2.8]}, meta2["peak_overrides"]
        assert meta2["peak_overrides"]["4"] == {"add": [2.2]}, "没碰过的道 override 变了"
        assert "3" not in meta2["peak_overrides"], "没碰过的道被写了 override"
        b3 = rep2["lanes"][2]["bands"]
        assert len(b3) == 1 and b3[0]["y_cm"] > 3.5 and b3[0]["manual"] is False, b3   # 新位置、仍全自动
        assert s2 is not None and "道 2 删" in s2 and "道 2 补" in s2, s2
        assert json.dumps(meta2["peak_overrides"]["4"]) == json.dumps(meta1["peak_overrides"]["4"])
    ok += 1

    # 132) marker 道 / 所有泳道之外的刻度（spec §4.3）：警告并忽略、不改 override；别的道照常 sync 时
    #      sample bands 整层重建，这两条误画的线也不能被删；再 sync 一次 0 个操作。
    with tempfile.TemporaryDirectory() as td:
        top, png = _peak_doc(td)
        _peak_sync(top, png)
        tx, ty = vc_file.transformed_origin(top["document"])
        fy = ty + 5.0 * vc_file.PT_PER_CM
        ids = []
        for cx_cm in (0.5, 5.0):                                 # marker 道中心；拉直图里但所有泳道之外
            before = {n["id"] for n in vc_file.lay_children(vc_file.layer_by_name(top["document"], "sample bands"))}
            figure.apply_ops_json(top, [{"op": "create", "layer": "sample bands", "spec": {
                "kind": "line", "layer": "sample bands", "name": "stray",
                "a": (tx + (cx_cm - 0.08) * vc_file.PT_PER_CM, fy),
                "b": (tx + (cx_cm + 0.08) * vc_file.PT_PER_CM, fy),
                "rgb": (0.1, 0.6, 0.1), "width": 0.5}}])
            ids.append(({n["id"] for n in vc_file.lay_children(
                vc_file.layer_by_name(top["document"], "sample bands"))} - before).pop())
        t = _peak_tick(top, 2, 0)                                # 同时删一条真刻度：重建真的发生
        figure.apply_ops_json(top, [{"op": "delete", "id": t[2]["id"]}])
        m1, rep1, ops1, meta1, s1, warns1 = _peak_sync(top, png)
        assert len(warns1) == 2 and any("marker 泳道" in w for w in warns1) and \
            any("不在任何泳道" in w for w in warns1), warns1
        assert meta1["peak_overrides"] == {"2": {"suppress": [round(t[1], 4)]}}, meta1["peak_overrides"]
        left = {n["id"] for n in vc_file.lay_children(vc_file.layer_by_name(top["document"], "sample bands"))}
        assert set(ids) <= left, "误画的刻度被 sync 删掉了"
        assert ops1, "删了一条真刻度却没重建"
        m2, rep2, ops2, meta2, s2, _warns2 = _peak_sync(top, png)
        assert ops2 == [], ops2[:5]
        assert s2 is None and meta2["peak_overrides"] == meta1["peak_overrides"]
    ok += 1

    # 133) 道数减少（spec §4.4）：超出新道数的 override 丢掉、摘要说明；落在没了的那条道里的刻度
    #      变成「道外」，按 §4.3 忽略并原样保留。
    with tempfile.TemporaryDirectory() as td:
        top, png = _peak_doc(td)
        _peak_sync(top, png)
        tx, ty = vc_file.transformed_origin(top["document"])     # 刻度画在 03 的拉直图上，cm 原点在那边
        x, y = tx + 3.85 * vc_file.PT_PER_CM, ty + 2.2 * vc_file.PT_PER_CM
        figure.apply_ops_json(top, [{"op": "create", "layer": "sample bands", "spec": {
            "kind": "line", "layer": "sample bands", "name": "peak 4.1",
            "a": (x - 0.08 * vc_file.PT_PER_CM, y), "b": (x + 0.08 * vc_file.PT_PER_CM, y),
            "rgb": (0.1, 0.6, 0.1), "width": 0.5}}])
        m1, rep1, _ops1, meta1, s1, _w1 = _peak_sync(top, png)
        assert meta1["peak_overrides"] == {"4": {"add": [2.2]}}, meta1["peak_overrides"]
        d = top["document"]                                      # 删掉最右那条泳道分隔线 → 4 道变 3 道
        sep = vc_file.lay_children(vc_file.layer_by_name(d, "lanes"))
        last = max(sep, key=lambda n: vc_file.line_ends(n)[0][0] + vc_file.line_ends(n)[1][0])
        figure.apply_ops_json(top, [{"op": "delete", "id": last["id"]}])
        m2, rep2, _ops2, meta2, s2, warns2 = _peak_sync(top, png)
        assert len(m2["lanes"]) == 3
        assert "4" not in (meta2.get("peak_overrides") or {}), meta2.get("peak_overrides")
        assert s2 is not None and "道 4" in s2 and "消失" in s2, s2
        assert any("不在任何泳道" in w for w in warns2), warns2
        assert len(workbench.sample_ticks(d)) == 4, "被删泳道里的刻度没保住"   # 3 条报告刻度 + 1 条误画
    ok += 1

    # 134) --reset-peaks N（ep-xfu.5，spec §7.5 / §9）：只清点名道；这一轮不拿文档里那批旧刻度差分
    #      （不然刚清掉的会立刻写回来），该道按纯自动重叫带并重建刻度：手加的那条刻度消失、被抑制的
    #      自动带以 peak n.k 回来；别的道的 override 原样保留；摘要一句话。
    with tempfile.TemporaryDirectory() as td:
        top, png = _peak_doc(td)
        _peak_sync(top, png)
        tx, ty = vc_file.transformed_origin(top["document"])     # 刻度画在 03 的拉直图上，cm 原点在那边
        x, y = tx + 3.85 * vc_file.PT_PER_CM, ty + 2.2 * vc_file.PT_PER_CM
        figure.apply_ops_json(top, [{"op": "create", "layer": "sample bands", "spec": {
            "kind": "line", "layer": "sample bands", "name": "mine",
            "a": (x - 0.08 * vc_file.PT_PER_CM, y), "b": (x + 0.08 * vc_file.PT_PER_CM, y),
            "rgb": (0.1, 0.6, 0.1), "width": 0.5}}])
        t = _peak_tick(top, 2, 0)                                # 道 2：拖第一条到 2.8（= suppress + add）
        figure.apply_ops_json(top, [{"op": "move", "id": t[2]["id"], "dx": 0.0,
                                     "dy": (2.8 - t[1]) * vc_file.PT_PER_CM}])
        _m1, _rep1, _ops1, meta1, _s1, w1 = _peak_sync(top, png)
        assert w1 == []
        assert meta1["peak_overrides"] == {"2": {"suppress": [round(t[1], 4)], "add": [2.8]},
                                           "4": {"add": [2.2]}}, meta1["peak_overrides"]
        auto2 = meta1["peak_auto"]["2"]
        _m2, rep2, ops2, meta2, s2, w2 = _peak_sync(top, png, reset=[2])
        assert w2 == [] and ops2, (w2, ops2[:5])
        assert meta2["peak_overrides"] == {"4": {"add": [2.2]}}, meta2["peak_overrides"]
        assert s2 == "样品带：清掉道 2 的 override", s2
        b2 = rep2["lanes"][1]["bands"]                           # 道 2 = 纯自动的两条带
        assert len(b2) == 2 and [b["manual"] for b in b2] == [False, False], b2
        assert [round(b["y_cm"], 3) for b in b2] == [round(a, 3) for a in auto2], (b2, auto2)
        b4 = rep2["lanes"][3]["bands"]                           # 道 4 的手加带还在
        assert len(b4) == 1 and b4[0]["manual"] is True and b4[0]["y_cm"] == 2.2, b4
        ticks2 = sorted((n for n in workbench.sample_ticks(top["document"]) if 1.0 <= n[0] <= 2.0),
                        key=lambda n: n[1])
        assert [n[2].get("name") for n in ticks2] == ["peak 2.1", "peak 2.2"], ticks2
        assert [round(n[1], 3) for n in ticks2] == [round(a, 3) for a in auto2], ticks2
        assert all(abs(n[1] - 2.8) > 0.1 for n in ticks2), "手加的刻度没被清掉"
        assert len([n for n in workbench.sample_ticks(top["document"]) if 3.0 <= n[0] <= 4.0]) == 1, \
            "道 4 的 override 被清掉了"
        _m3, _rep3, ops3, meta3, s3, w3 = _peak_sync(top, png)   # 再 sync（不 reset）：0 个操作
        assert ops3 == [] and w3 == [], (ops3[:5], w3)
        assert meta3["peak_overrides"] == meta2["peak_overrides"]
        assert s3 is None, s3
    ok += 1

    # 135) --reset-peaks 不带道号 = 全部道：清完 ep-meta 不再有 peak_overrides，有的道回纯自动、
    #      没有的道仍空；摘要说明清掉几条泳道；再 sync 一次 0 个操作。
    with tempfile.TemporaryDirectory() as td:
        top, png = _peak_doc(td)
        _peak_sync(top, png)
        tx, ty = vc_file.transformed_origin(top["document"])     # 刻度画在 03 的拉直图上，cm 原点在那边
        x, y = tx + 3.85 * vc_file.PT_PER_CM, ty + 2.2 * vc_file.PT_PER_CM
        figure.apply_ops_json(top, [{"op": "create", "layer": "sample bands", "spec": {
            "kind": "line", "layer": "sample bands", "name": "mine",
            "a": (x - 0.08 * vc_file.PT_PER_CM, y), "b": (x + 0.08 * vc_file.PT_PER_CM, y),
            "rgb": (0.1, 0.6, 0.1), "width": 0.5}}])
        t = _peak_tick(top, 2, 0)                                # 道 2：删第一条 → suppress
        figure.apply_ops_json(top, [{"op": "delete", "id": t[2]["id"]}])
        _m1, _rep1, _ops1, meta1, _s1, _w1 = _peak_sync(top, png)
        assert set(meta1["peak_overrides"]) == {"2", "4"}, meta1["peak_overrides"]
        _m2, rep2, ops2, meta2, s2, w2 = _peak_sync(top, png, reset=[])
        assert w2 == [] and ops2
        assert "peak_overrides" not in meta2, meta2.get("peak_overrides")
        assert s2 == "样品带：清掉全部 override（2 条泳道）", s2
        assert [b["manual"] for b in rep2["lanes"][1]["bands"]] == [False, False], rep2["lanes"][1]["bands"]
        assert rep2["lanes"][3]["bands"] == []
        _m3, _rep3, ops3, meta3, s3, _w3 = _peak_sync(top, png)
        assert ops3 == [], ops3[:5]
        assert "peak_overrides" not in meta3
        assert s3 is None, s3
    ok += 1

    # 136) --reset-peaks 给不存在的道号：警告并忽略（说清现在几条泳道），不清任何 override、不崩；
    #      这一轮照常差分。
    with tempfile.TemporaryDirectory() as td:
        top, png = _peak_doc(td)
        _peak_sync(top, png)
        t = _peak_tick(top, 2, 0)
        figure.apply_ops_json(top, [{"op": "delete", "id": t[2]["id"]}])
        _m1, _rep1, _ops1, meta1, _s1, _w1 = _peak_sync(top, png)
        assert meta1["peak_overrides"] == {"2": {"suppress": [round(t[1], 4)]}}
        ticks_before = len(workbench.sample_ticks(top["document"]))
        _m2, _rep2, ops2, meta2, s2, w2 = _peak_sync(top, png, reset=[9])
        assert len(w2) == 1 and "9" in w2[0] and "4 条泳道" in w2[0], w2
        assert meta2["peak_overrides"] == meta1["peak_overrides"], meta2["peak_overrides"]
        assert ops2 == [] and s2 is None, (ops2[:5], s2)
        assert len(workbench.sample_ticks(top["document"])) == ticks_before
    ok += 1

    # 137) --dry-run（spec §9）：只算出要做的 ops，不写 ep-meta、不动刻度；真跑才变。
    #      --reset-peaks 的解析：不给 = None、不带道号 = []（全部）、带道号 = [3, 12]；--help 里有它。
    with tempfile.TemporaryDirectory() as td:
        top, png = _peak_doc(td)
        _peak_sync(top, png)
        t = _peak_tick(top, 2, 0)
        figure.apply_ops_json(top, [{"op": "delete", "id": t[2]["id"]}])
        _m1, _rep1, _ops1, meta1, _s1, _w1 = _peak_sync(top, png)
        d = top["document"]
        meta_before = json.dumps(workbench.from_document(d)[0]["meta"], sort_keys=True)
        ticks_before = [(round(x, 4), round(y, 4), n.get("name")) for x, y, n in workbench.sample_ticks(d)]
        _m, _rep, ops, _meta, s, _w = _peak_sync(top, png, reset=[2], apply=False)
        assert ops, "dry-run 没算出 ops"
        assert s == "样品带：清掉道 2 的 override", s
        assert json.dumps(workbench.from_document(d)[0]["meta"], sort_keys=True) == meta_before, \
            "dry-run 写了 ep-meta"
        assert [(round(x, 4), round(y, 4), n.get("name")) for x, y, n in workbench.sample_ticks(d)] == ticks_before, \
            "dry-run 动了刻度"
        _m2, _rep2, ops2, meta2, _s2, _w2 = _peak_sync(top, png, reset=[2])
        assert ops2 and "peak_overrides" not in meta2, meta2.get("peak_overrides")
        assert json.dumps(workbench.from_document(d)[0]["meta"], sort_keys=True) != meta_before

    from epcraft.cli import gel_photo as _gp_arg
    from epcraft.cli import stages as _stage_cli
    seen = {}
    orig_sample = _stage_cli.cmd_sample_band_detect
    _stage_cli.cmd_sample_band_detect = lambda a: (seen.update(reset_peaks=a.reset_peaks) or 0)
    try:
        assert _gp_arg.main(["transform", "sample-band-detect", "fig.vectorcraft",
                             "--reset-peaks", "3", "12"]) == 0
        assert seen["reset_peaks"] == [3, 12], seen
        assert _gp_arg.main(["transform", "sample-band-detect", "fig.vectorcraft", "--reset-peaks"]) == 0
        assert seen["reset_peaks"] == [], seen
        assert _gp_arg.main(["transform", "sample-band-detect", "fig.vectorcraft"]) == 0
        assert seen["reset_peaks"] is None, seen
    finally:
        _stage_cli.cmd_sample_band_detect = orig_sample
    help_buf = io.StringIO()
    with contextlib.redirect_stdout(help_buf):
        try:
            _gp_arg.main(["transform", "sample-band-detect", "--help"])
        except SystemExit as e:
            assert e.code == 0, e.code
    assert "--reset-peaks" in help_buf.getvalue(), help_buf.getvalue()
    ok += 1

    # 138) suppress 对不上这一轮自动叫带时的摘要（spec §7.5）：检测器把被删的那条带挪走了 → 旧 suppress
    #      保留、新位置也进 suppress，摘要把失配说出来。比的是**这一轮**的 call（不是上一轮 peak_auto）。
    with tempfile.TemporaryDirectory() as td:
        top, png = _peak_doc(td)
        _peak_sync(top, png)
        t = _peak_tick(top, 3, 0)
        figure.apply_ops_json(top, [{"op": "delete", "id": t[2]["id"]}])
        old_y = round(t[1], 4)
        _m1, _rep1, _ops1, meta1, s1, _w1 = _peak_sync(top, png)
        assert meta1["peak_overrides"] == {"3": {"suppress": [old_y]}}, meta1["peak_overrides"]
        assert s1 == "样品带：道 3 删 y=%.2f" % old_y, s1
        p2 = os.path.join(td, "gel2.png")                       # 检测器把这条带挪到窗下部
        _peak_gel(p2, lane3_py=397)
        _m2, rep2, _ops2, meta2, s2, _w2 = _peak_sync(top, open(p2, "rb").read())
        assert meta2["peak_overrides"] == {"3": {"suppress": [old_y]}}, meta2["peak_overrides"]
        b3 = rep2["lanes"][2]["bands"]                          # 检测器在新位置叫出的带照常出图
        assert len(b3) == 1 and b3[0]["manual"] is False and b3[0]["y_cm"] > 3.5, b3
        assert s2 and "已经对不上这一轮的自动叫带" in s2, s2
    ok += 1

    # 139) 0 / 1 / 2 条 band 线都能交付（ep-blz 验收）：0 条 = 空白图（pick_marker 的 ranked 为空也不能崩，
    #      整条链 build_document → from_document（marker 泳道靠 ep-meta 回退）→ export/import 往返都要通）；
    #      1 条 = 唯一标定点留在报告里但插不出值、样品 mw_kda 全 None；2 条 = 正常两点插值（范围内给 MW、
    #      范围外 None）。不补造带：带数就是用户给的条数。
    with tempfile.TemporaryDirectory() as td:
        gb = os.path.join(td, "blank.png")
        _run([MAGICK, "-size", "860x625", "xc:gray(200)", "-depth", "8", gb])
        pngb = open(gb, "rb").read()
        namesb = ["M"] + [""] * 14
        _rows0, info0 = profiles.pick_marker(*_blank_profile(), px_per_cm=100.0, need=3)
        assert _rows0 == [] and info0["ok"] is False and "局部极小只有 0 个" in info0["reason"], info0

        from epcraft.gel import session as _gs_rt

        def _roundtrip(m, png, names, nb, low):
            """建文档 → 读回 → 导出/导入，断言带数不变、marker 泳道靠 ep-meta 回退。
            low = 这份文档是不是应该带低置信标记（带数 < 2 → 是）。"""
            raw = {}
            rep = profiles.analyze(m, png, names, raw=raw)
            m = json.loads(json.dumps(m))
            m["meta"].update(_gs_rt.meta_state(m, raw))          # 真 render 会把 peak_auto 写进 ep-meta
            doc = vc_file.loads(vc_file.dumps(figure.build_document(m, rep, png, "t")))[0]["document"]
            back, _note = workbench.from_document(doc)
            assert back["marker_lane"] == 1 and len(back["bands"]) == nb, back
            data = json.loads(json.dumps(workbench_io.build_export(doc, back)))
            assert len(data["bands"]) == nb, data["bands"]
            good = workbench_io.validate_export(data, back)
            assert len(good["bands"]) == nb, good["bands"]
            low_doc = vc_file.loads(vc_file.dumps(figure.build_document(
                m, _gs_rt.mark_low_confidence(m, rep), png, "t")))[0]["document"]
            data_low = json.loads(json.dumps(workbench_io.build_export(low_doc, workbench.from_document(low_doc)[0])))
            assert data_low["low_confidence"] is low, data_low
            assert workbench_io.plan_import(low_doc, workbench.from_document(low_doc)[0], data_low)[0] is not None
            return rep

        for rows, nb in (([], 0), ([1.6], 1)):
            mb, _sdb = workbench.from_image(pngb, 8.6, 6.25, 15, 0.52, namesb, ["100", "50"], 1,
                                            marker_rows_cm=rows)
            assert len(mb["bands"]) == nb, mb["bands"]
            assert mb["meta"]["marker_lane"] == 1, mb["meta"]
            assert mb["meta"]["marker_confidence"]["ok"] is False, mb["meta"]["marker_confidence"]
            repb = _roundtrip(mb, pngb, namesb, nb, low=True)                    # 带数 < 2 → 低置信文档照样导出
            assert len(repb["calibration"]["points"]) == nb, repb["calibration"]
            assert any("标定点不足 2 条" in n for n in repb["notes"]), repb["notes"]
            for ln in repb["lanes"]:
                if ln["marker"]:
                    continue                       # marker 道的带是线，MW 就是标签值，不靠插值
                assert all(b["mw_kda"] is None for b in ln["bands"]), ln["bands"]

        # 2 条：换成有 marker 带和样品带的合成胶（空白图上没有样品带，验证不了「范围内有值」）
        g2 = os.path.join(td, "gel2.png")
        _synth_wells(g2, first_cm=0.70, pitch_cm=0.52, ladder_rows_cm=[1.0, 2.4])
        png2 = open(g2, "rb").read()
        m2b, _s2b = workbench.from_image(png2, 8.6, 6.25, 15, 0.52, namesb, ["100", "50"], 1,
                                        marker_rows_cm=[1.0, 2.4])
        assert [b["mw"] for b in m2b["bands"]] == [100.0, 50.0], m2b["bands"]
        assert m2b["meta"]["marker_confidence"]["ok"] is True, m2b["meta"]["marker_confidence"]
        rep2 = _roundtrip(m2b, png2, namesb, 2, low=False)
        assert len(rep2["calibration"]["points"]) == 2, rep2["calibration"]
        inb = [b["mw_kda"] for ln in rep2["lanes"] if not ln["marker"] for b in ln["bands"]
               if 1.0 <= b["y_cm"] <= 2.4]
        assert any(v is not None for v in inb), inb                         # 两点之间：插得出值
        assert all(b["mw_kda"] is None for ln in rep2["lanes"] if not ln["marker"] for b in ln["bands"]
                   if b["y_cm"] < 1.0 or b["y_cm"] > 2.4)                     # 区间外：不外推
    ok += 1

    # 140) 拖 band 线**不认证**标定（ep-bdt 契约）：低置信文档把 band 线挪 0.1 cm 后读回，
    #      marker_confidence.ok 仍是 false、报告仍带 low_confidence 与具体提示 —— 没有「改过线就清标记」的自动分支。
    with tempfile.TemporaryDirectory() as td:
        gd_ = os.path.join(td, "gel.png")
        _synth_wells(gd_, first_cm=0.70, pitch_cm=0.52, ladder_rows_cm=[1.0, 1.6, 2.3])
        pngd_ = open(gd_, "rb").read()
        md_, _sd_ = workbench.from_image(pngd_, 8.6, 6.25, 15, 0.52, namesd, ["100", "70", "50"], 1,
                                         marker_rows_cm=[1.0, 1.6, 2.3])
        md_["meta"]["marker_confidence"] = {"ok": False, "picked": 3, "need": 3, "gate": "断崖不够",
                                            "notes": ["marker 泳道 1 的剖面上叫出 4 条带，比标签的 3 个 MW 槽多 1 条"]}
        repd_ = profiles.analyze(md_, pngd_, namesd)
        docd_ = vc_file.loads(vc_file.dumps(figure.build_document(md_, repd_, pngd_, "t")))[0]
        bl_ = [n for n in vc_file.lay_children(vc_file.layer_by_name(docd_["document"], "marker bands"))
               if n["name"] == "band 70"]
        for a_ in bl_[0]["kind"]["path"]["subpaths"][0]["anchors"]:
            a_["p"][1] += 0.1 * vc_file.PT_PER_CM                          # 用户把这条线往下拖 0.1 cm
        mback, _nbk = workbench.from_document(docd_["document"])
        confd_ = mback["meta"]["marker_confidence"]
        assert confd_["ok"] is False and confd_["gate"] == "断崖不够", confd_
        rep_low_ = _gs_rt.mark_low_confidence(mback, profiles.analyze(mback, pngd_, namesd))
        assert rep_low_["calibration"]["low_confidence"] is True
        assert "置信度低" in rep_low_["notes"][0]
        assert any("多 1 条" in n for n in rep_low_["notes"]), rep_low_["notes"]   # 具体提示也进报告
        assert rep_low_["notes"].count(rep_low_["notes"][0]) == 1                   # 去重
    ok += 1

    # 141) 旧字段兼容（ep-blz 验收）：旧文档 ep-meta 只有 draft=true → 读回转成 marker_confidence.ok=false
    #      （不静默丢置信），导出只写 low_confidence；旧导出里叫 draft 的布尔值也认，输出仍只写新键。
    with tempfile.TemporaryDirectory() as td:
        gx_ = os.path.join(td, "gel.png")
        _synth_wells(gx_, first_cm=0.70, pitch_cm=0.52, ladder_rows_cm=[1.0, 1.6, 2.3])
        pngx_ = open(gx_, "rb").read()
        mx_, _sx_ = workbench.from_image(pngx_, 8.6, 6.25, 15, 0.52, namesd, ["100", "70", "50"], 1,
                                         marker_rows_cm=[1.0, 1.6, 2.3])
        repx_ = profiles.analyze(mx_, pngx_, namesd)
        topx_ = vc_file.loads(vc_file.dumps(figure.build_document(mx_, repx_, pngx_, "t")))[0]
        mt_ = [n for n in vc_file.lay_children(vc_file.layer_by_name(topx_["document"], "ep-meta"))
               if n["name"] == "ep-meta"][0]
        mo_ = json.loads(vc_file.text_info(mt_)["text"])
        mo_.pop("marker_confidence", None)
        mo_["draft"] = True
        mt_["kind"]["runs"][0]["text"] = json.dumps(mo_, ensure_ascii=False, separators=(",", ":"))
        mleg, _nl = workbench.from_document(topx_["document"])
        assert mleg["meta"].get("marker_confidence", {}).get("ok") is False, mleg["meta"]
        assert "draft" not in mleg["meta"], mleg["meta"]
        # main 上的真实旧格式是字典：draft = {picked, need, gate}，三个值都要搬过来
        mo_["draft"] = {"picked": 2, "need": 3, "gate": "断崖不够"}
        mt_["kind"]["runs"][0]["text"] = json.dumps(mo_, ensure_ascii=False, separators=(",", ":"))
        mdict, _nd = workbench.from_document(topx_["document"])
        cdict = mdict["meta"].get("marker_confidence") or {}
        assert cdict.get("ok") is False and cdict.get("picked") == 2 and cdict.get("need") == 3, cdict
        assert cdict.get("gate") == "断崖不够" and "draft" not in mdict["meta"], mdict["meta"]
        data_leg = json.loads(json.dumps(workbench_io.build_export(topx_["document"], mleg)))
        assert data_leg["low_confidence"] is True and "draft" not in data_leg, data_leg
        old_exp = {"schema": workbench_io.SCHEMA, "version": workbench_io.VERSION,
                   "gel": {"width_cm": 8.6, "height_cm": 6.25},
                   "marker_lane": 1, "lanes": data_leg["lanes"], "bands": data_leg["bands"], "draft": True}
        good_leg = workbench_io.validate_export(old_exp, mleg)
        assert good_leg["low_confidence"] is True and "draft" not in good_leg, good_leg
        old_exp_dict = dict(old_exp, draft={"picked": 2, "need": 3, "gate": "断崖不够"})   # 字典也认
        good_leg2 = workbench_io.validate_export(old_exp_dict, mdict)
        assert good_leg2["low_confidence"] is True and "draft" not in good_leg2, good_leg2
        for invalid in (dict(old_exp, draft="true"), dict(old_exp, low_confidence=None)):
            try:
                workbench_io.validate_export(invalid, mleg)
            except RuntimeError as exc:
                assert "low_confidence 必须是 true/false" in str(exc), str(exc)
            else:
                raise AssertionError("旧字段兼容不应放过无效的置信字段类型")
        _ops_leg, meta_leg, _l, _w = workbench_io.plan_import(topx_["document"], mleg, good_leg)
        assert meta_leg["marker_confidence"]["ok"] is False, meta_leg
    ok += 1

    # 142) 集成：真实空白图自动检测为零带；成组 Figure 标签只派生自实际存在的 band 线。
    with tempfile.TemporaryDirectory() as td:
        names_g = ["M"] + [""] * 14
        blank_path = os.path.join(td, "blank.png")
        _run([MAGICK, "-size", "860x625", "xc:gray(200)", "-depth", "8", blank_path])
        with open(blank_path, "rb") as f:
            blank_png = f.read()
        zero, _ = workbench.from_image(blank_png, 8.6, 6.25, 15, 0.52, names_g, ["100", "50"], 1)
        assert zero["bands"] == [], zero["bands"]
        zero_rep = _gs_rt.mark_low_confidence(zero, profiles.analyze(zero, blank_png, names_g))
        zero_doc = vc_file.loads(vc_file.dumps(figure.build_document(zero, zero_rep, blank_png, "t")))[0]["document"]
        assert workbench.from_document(zero_doc)[0]["marker_lane"] == 1

        gel_path = os.path.join(td, "grouped.png")
        _synth_wells(gel_path, first_cm=0.70, pitch_cm=0.52, ladder_rows_cm=[1.0, 2.4])
        with open(gel_path, "rb") as f:
            grouped_png = f.read()
        grouped, _ = workbench.from_image(grouped_png, 8.6, 6.25, 15, 0.52, names_g,
                                          [{"text": "100/50/25 kD", "rows": 2}], 1,
                                          marker_rows_cm=[1.0, 2.4])
        for remaining, expected in (([100, 50], ["100/50 kD"]), ([50], ["50 kD"]), ([], [])):
            current = copy.deepcopy(grouped)
            current["bands"] = [b for b in current["bands"] if b["mw"] in remaining]
            report_g = _gs_rt.mark_low_confidence(current, profiles.analyze(current, grouped_png, names_g))
            assert set(current["meta"]["marker_confidence"]["notes"]) <= set(report_g["notes"])
            doc_g = vc_file.loads(vc_file.dumps(figure.build_document(current, report_g, grouped_png, "t")))[0]["document"]
            band_labels = [n for n in vc_file.lay_children(vc_file.layer_by_name(doc_g, "labels"))
                           if n.get("name", "").startswith("label band ")]
            assert [vc_file.text_info(n)["text"] for n in band_labels] == expected, band_labels
            assert all("25" not in n["name"] for n in band_labels), band_labels
    ok += 1

    # 检峰边距（spec peak-detection-margins）：默认 / 贴边 / 校验 / 吃光窗口 / IMG_1586 / 超大有限值
    for _fn in (test_peak_margins_bottom_and_top_bands, test_peak_margins_validation,
                test_peak_margins_cropped_away_window, test_peak_margins_img1586_unchanged,
                test_peak_margins_huge_finite, test_peak_margin_keywords_are_optional,
                test_doc_state_matches_converted_title):
        _fn()
        ok += 1

    print("test_core %d/%d 通过" % (ok, ok))
    return 0


def _blank_profile():
    """空白胶面（平灰 200）的一维剖面：profiles.pick_marker 的空图用例（ranked = []）。"""
    ys = [k / 100.0 for k in range(int(6.25 * 100))]
    gs = [200.0] * len(ys)
    return ys, gs


def _walk_keys(o):
    """递归收集 dict 的所有键名（record 键集测试用）。"""
    if isinstance(o, dict):
        for k, v in o.items():
            yield k
            yield from _walk_keys(v)
    elif isinstance(o, (list, tuple)):
        for v in o:
            yield from _walk_keys(v)


def _baseline_bands(model, png):
    """ep-xfu.4 之前的 analyze 的带 = 测试基线：同一套 profiles 公式，不认识 override、带里没有 manual。

    返回 [[{y_cm, prominence, snr, width_cm, mw_kda, extrapolated, strongest}, …], …]，与 model["lanes"] 对齐。
    """
    w, h, gray = profiles.gel_gray(png)
    ppc = w / float(model["gel"]["width_cm"])
    cal = build_cal([(b["y_cm"], b["mw"]) for b in model["bands"]])
    out = []
    for ln in model["lanes"]:
        top, bottom = profiles.lane_span_cm(ln)
        ys, gs = profiles.lane_profile(gray, w, h, ppc, ln["left_cm"], ln["right_cm"], top, bottom)
        _base, _ink, sm = profiles.ink_trace(gs, ppc)
        called, _noise = profiles.call_bands(ys, gs, sm, ppc)
        cx = (ln["left_cm"] + ln["right_cm"]) / 2.0
        bands = []
        for bd in called:
            mw, ex = estimate(bd["y_cm"], cx, [(cx, cal)])
            bands.append(dict(bd, mw_kda=None if mw is None else round(mw, 2), extrapolated=bool(ex)))
        if bands:
            max(bands, key=lambda x: x["prominence"])["strongest"] = True
        out.append([dict(b, strongest=b.get("strongest", False)) for b in bands])
    return out


PEAK_LANES_CM = (0.35, 1.35, 2.35, 3.35)          # 样品带测试的 4 条相邻泳道（第 i 条 = [a, a+1]）


def _peak_gel(path, lane3_py=197):
    """selftest 的样品带胶面图：marker 道（第 1 道）4 条带，第 2 道 2 条，第 3 道 1 条（位置可挪），第 4 道空。"""
    draw = []
    for y in (1.0, 2.0, 3.0, 4.0):
        draw += ["-fill", "gray(60)", "-draw", "rectangle 40,%d 80,%d" % (y * 100 - 3, y * 100 + 2)]
    draw += ["-fill", "gray(60)", "-draw", "rectangle 140,247 180,252"]          # 道 2：y≈2.495
    draw += ["-fill", "gray(60)", "-draw", "rectangle 140,347 180,352"]          # 道 2：y≈3.495
    draw += ["-fill", "gray(60)", "-draw", "rectangle 240,%d 280,%d" % (lane3_py - 3, lane3_py + 2)]
    _run([MAGICK, "-size", "860x625", "xc:gray(200)"] + draw + ["-depth", "8", path])


def _peak_doc(td):
    """selftest：render 出的一份 4 道样品带文档（ep-meta 有 peak_auto，刻度已按报告写好）→ (top, png)。"""
    from epcraft.gel import session as gel_session
    p = os.path.join(td, "gel.png")
    _peak_gel(p)
    png = open(p, "rb").read()
    lanes = [_lane(a, a + 1.0) for a in PEAK_LANES_CM]
    mdl = {"gel": {"width_cm": 8.6, "height_cm": 6.25},
           "lanes": lanes,
           "bands": [{"mw": mw, "y_cm": y}
                     for mw, y in zip((100.0, 50.0, 25.0, 12.5), (1.0, 2.0, 3.0, 4.0))],
           "marker_lane": 1,
           "meta": {"profiles_layout": "stack", "lane_names": ["M", "S1", "S2", "S3"],
                    "prev_centres_cm": workbench.centres({"lanes": lanes})}}
    raw = {}
    rep = profiles.analyze(mdl, png, ["M", "S1", "S2", "S3"], raw=raw)
    mdl["meta"].update(gel_session.meta_state(mdl, raw))
    top, _b = vc_file.loads(vc_file.dumps(figure.build_document(mdl, rep, png, "t", layout="stack")))
    return top, png


def _peak_tick(top, lane, k):
    """selftest：该道第 k 条（自上而下）样品带刻度 → (x_cm, y_cm, 节点)。"""
    lo = lane - 1                                            # sample_ticks 的 x 是 03 拉直坐标：第 i 道 = [i-1, i]
    ticks = sorted((t for t in workbench.sample_ticks(top["document"]) if lo <= t[0] <= lo + 1.0),
                   key=lambda t: t[1])
    return ticks[k]


def _peak_sync(top, png, reset=None, apply=True):
    """selftest：按旧 sync 的顺序（现为 transform sample-band-detect + plan_sync）跑一次（读模型 → --reset-peaks 清道 → 读刻度差分 override →
    analyze → 记 peak_auto → plan_sync → 落 op）。reset 同 --reset-peaks：None = 没给、[] = 全部道、
    [道号…] = 指定道；apply=False = --dry-run（算出 ops 但不改文档）。
    返回 (模型, 报告, ops, ep-meta, 样品带摘要行, 警告行)。"""
    from epcraft.cli import gel_photo
    from epcraft.gel import session as gel_session
    d = top["document"]
    m, _notes = workbench.from_document(d)
    old = dict(m["meta"])
    reset_lanes, reset_all, warns = gel_session.peak_reset_lanes(m, reset)
    overrides, more_warns = gel_session.peak_override_state(m, workbench.sample_ticks(d), reset_lanes, transformed=False)
    warns += more_warns
    if overrides:
        m["meta"]["peak_overrides"] = overrides
    else:
        m["meta"].pop("peak_overrides", None)
    raw = {}
    rep = profiles.analyze(m, png, [None] * len(m["lanes"]),
                           overrides=m["meta"].get("peak_overrides"), raw=raw)
    m["meta"].update(gel_session.meta_state(m, raw))
    ops, meta = figure.plan_sync(d, m, rep, layout=m["meta"].get("profiles_layout") or figure.PROFILE_LAYOUT)
    summary = gel_photo._peak_summary(old, m, reset_lanes, reset_all)
    names = meta["lane_names"]                                   # 与 sample-band-detect 一样：报告用文档里的泳道名
    rep = dict(rep, lanes=[dict(ln, label=names[ln["lane"] - 1]) for ln in rep["lanes"]])
    if apply:
        figure.apply_ops_json(top, ops)
    return m, rep, ops, meta, summary, warns


def _synth_record():
    """selftest 用的「探测记录」形状的输入（workbench.from_record 吃它）：15 条泳道、每条 3 条带，胶面 cm。

    老 record 模块已随 stage 2/3 一起去掉；from_record 仍是「给定泳道几何 + marker 行」的建模入口。
    """
    preset = _t2_preset(8.6, 6.6)
    lanes = [{"index": i, "x_cm": round((i - 0.5) * 0.565, 4), "width_cm": 0.2} for i in range(1, 16)]
    bands = {str(i): [{"y_cm": y} for y in (2.0, 2.8, 3.6)] for i in range(1, 16)}
    return preset, {"gel": {"width_cm": 8.6, "height_cm": 6.6}, "lanes": lanes, "bands": bands}


def _t2_preset(width_cm, height_cm, trim_top=0.0, trim_bottom=0.0, anchor="bottom",
               lane_count=15, lane_pitch_cm=0.565):
    """selftest 用的胶体预设 dict（不落盘：stage 1 只读字段，schema 校验在 config 那边测）。"""
    return {"name": "selftest", "width_cm": width_cm, "height_cm": height_cm,
            "lane_count": lane_count, "lane_pitch_cm": lane_pitch_cm,
            "trim_top_cm": trim_top, "trim_bottom_cm": trim_bottom, "anchor": anchor}


def _parse_ppm_for_test(d):
    import io
    i, toks = 0, []
    while len(toks) < 4:
        while d[i : i + 1].isspace():
            i += 1
        if d[i : i + 1] == b"#":
            while d[i : i + 1] not in (b"\n", b""):
                i += 1
            continue
        j = i
        while not d[j : j + 1].isspace():
            j += 1
        toks.append(d[i:j])
        i = j
    return int(toks[1]), int(toks[2]), d[i + 1 :]


def _tiny_png(w, h, rgb=(128, 128, 128), dpi=None):
    """stdlib 造一张纯色 RGB PNG（selftest 专用，不依赖 magick）；给 dpi 就写 pHYs（单位=米）。"""
    import struct
    import zlib

    def chunk(tag, body):
        return (struct.pack(">I", len(body)) + tag + body
                + struct.pack(">I", zlib.crc32(tag + body) & 0xffffffff))
    rows = b"".join(b"\0" + bytes(rgb) * w for _ in range(h))
    phys = b""
    if dpi:
        ppm = int(round(dpi / 0.0254))
        phys = chunk(b"pHYs", struct.pack(">IIB", ppm, ppm, 1))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + phys + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def _synth_vc_doc():
    """selftest 用的 .vectorcraft builder：spec §4 的三画板 + 四图层缩影。返回 (doc, png 字节)。"""
    doc = vc_file.new_doc("selftest")
    vc_file.add_artboard(doc, "Figure", 0, 0, 260, 200)
    vc_file.add_artboard(doc, "Lanes", 340, 0, 300, 200)
    vc_file.add_artboard(doc, "Profiles", 680, 0, 260, 200)
    png = _tiny_png(40, 30)
    key, w, h = vc_file.add_image(doc, png)
    gel = vc_file.add_layer(doc, "gel", locked=True)
    seg = vc_file.clip(doc, "gel seg 1", (30, 30, 100, 150),
                       vc_file.image(doc, "gel", key, w, h, 30, 30, 5.0))
    vc_file.lay_children(gel).extend([seg, vc_file.image(doc, "gel", key, w, h, 370, 30, 5.0)])
    lanes = vc_file.add_layer(doc, "lanes", printable=False, color=1)
    vc_file.lay_children(lanes).extend([vc_file.line(doc, "lane", (385, 30), (385, 180), (0, .7, 1)),
                                        vc_file.line(doc, "lane", (400, 30), (400, 180), (0, .7, 1))])
    labels = vc_file.add_layer(doc, "labels", color=2)
    vc_file.lay_children(labels).append(vc_file.text(doc, "label lane 1", 52, 25, "M", rgb=(1, 0, 0)))
    meta = vc_file.add_layer(doc, "ep-meta", printable=False, visible=False, locked=True, color=3)
    vc_file.lay_children(meta).append(vc_file.text(
        doc, "ep-meta", 340, 220, json.dumps({"skill": "ep-craft", "px_per_cm": 47.2}),
        size=4, justify="Left"))
    return doc, png


def _key_paths(o, pre=""):
    """嵌套 dict/list 的键路径集合（list 下标统一记成 *）。"""
    out = set()
    if isinstance(o, dict):
        for k, v in o.items():
            p = pre + k
            out.add(p)
            out |= _key_paths(v, p + ".")
    elif isinstance(o, list):
        for v in o:
            out |= _key_paths(v, pre + "*.")
    return out


class _FakeVC:
    """selftest 用的假 VectorCraft 控制口：每连接一行请求一行回包（与真 app 同）。

    on[method 或 engine.execute 的 command] = fn(params) → result（或 _FakeVC.Err(msg)）；
    没登记的一律回 ok/None。log 记下每个请求；split=True 时回包拆两段发；raw 非空时原样回它。
    """
    class Err:
        def __init__(self, msg):
            self.msg = msg

    def __init__(self, port=0):
        import socketserver
        import threading
        fake = self
        self.on, self.log, self.split, self.raw = {}, [], False, None

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline()
                if not line:
                    return
                req = json.loads(line)
                fake.log.append(req)
                if fake.raw is not None:
                    self.wfile.write(fake.raw)
                    return
                key = req["method"]
                params = req.get("params") or {}
                if key == "engine.execute":
                    key, params = params["command"], params.get("params") or {}
                fn = fake.on.get(key)
                res = fn(params) if fn else None
                if isinstance(res, _FakeVC.Err):
                    out = {"id": req["id"], "ok": False, "error": res.msg}
                else:
                    out = {"id": req["id"], "ok": True, "result": res}
                data = (json.dumps(out) + "\n").encode()
                if fake.split:
                    self.wfile.write(data[:len(data) // 2])
                    self.wfile.flush()
                    time.sleep(0.05)
                    self.wfile.write(data[len(data) // 2:])
                else:
                    self.wfile.write(data)

        socketserver.ThreadingTCPServer.allow_reuse_address = True
        self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", port), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        self.th = threading.Thread(target=self.srv.serve_forever, daemon=True)

    def __enter__(self):
        self.th.start()
        return self

    def __exit__(self, *exc):
        self.srv.shutdown()
        self.srv.server_close()
        return False


def _free_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _later(delay, fn):
    import threading
    t = threading.Timer(delay, fn)
    t.daemon = True
    t.start()


def _write(path, data):
    with open(path, "wb") as f:
        f.write(data)


def _lane(a, b, top=0.0, bottom=6.0, trimmed=False):
    """测试用泳道：两条 2 锚点折线（等价于旧的 left_cm / right_cm + 积分窗）。"""
    return {"left_points": [[a, top], [a, bottom]], "right_points": [[b, top], [b, bottom]],
            "left_cm": a, "right_cm": b, "warped": False, "trimmed": trimmed}


def _synth_wb_doc(model):
    """selftest：模型 → 只有 Workbench 的 vc_file 文档（胶面图是 _tiny_png，宽高比与胶面一致）。"""
    doc = vc_file.new_doc("wb")
    w_px = 172
    h_px = int(round(w_px * model["gel"]["height_cm"] / model["gel"]["width_cm"]))
    png = _tiny_png(w_px, h_px)
    key, w, h = vc_file.add_image(doc, png)
    layers = workbench.make_layers(doc)
    workbench.add_workbench(doc, layers, model, key, w, h, x0=340.0)
    return doc, png


def _fig_seg_origin(seg):
    """Figure 段 → (段左边缘 pt, 它在源胶面上对应的 cm)。

    自 canvas-pipeline spec §7 起，段的边界是该段第一条泳道自己的 `left_cm`（不再是 0 / 相邻中心
    中点），所以「段左边缘 = 胶面 x=0」不再成立。这里从段内图对象的 xf 反推源起点：
    image.xf[4] = 段左边缘 − src_x0 × PT。"""
    path = next(c for c in seg["kind"]["children"] if c["kind"].get("clipping"))
    gx = path["kind"]["path"]["subpaths"][0]["anchors"][0]["p"][0]
    img = next(c for c in seg["kind"]["children"] if c["kind"].get("type") == "image")
    return gx, (gx - img["kind"]["xf"][4]) / vc_file.PT_PER_CM


def _wb_origin(document):
    img = [n for n in vc_file.lay_children(vc_file.layer_by_name(document, "gel")) if n.get("name") == "gel"][0]
    return img["kind"]["xf"][4], img["kind"]["xf"][0]


def _assert_model_close(a, b, tol=1e-3):
    assert a["marker_lane"] == b["marker_lane"], (a["marker_lane"], b["marker_lane"])
    for k in ("width_cm", "height_cm"):
        assert abs(a["gel"][k] - b["gel"][k]) < tol, (k, a["gel"], b["gel"])
    assert len(a["lanes"]) == len(b["lanes"]), (len(a["lanes"]), len(b["lanes"]))
    for x, y in zip(a["lanes"], b["lanes"]):
        assert x["trimmed"] == y["trimmed"], (x, y)
        for side in ("left_points", "right_points"):
            assert len(x[side]) == len(y[side]), (side, x, y)
            for p_, q_ in zip(x[side], y[side]):
                assert abs(p_[0] - q_[0]) < tol and abs(p_[1] - q_[1]) < tol, (side, p_, q_, x, y)
    assert [x["mw"] for x in a["bands"]] == [y["mw"] for y in b["bands"]]
    assert all(abs(x["y_cm"] - y["y_cm"]) < tol for x, y in zip(a["bands"], b["bands"]))


def _lcg(seed):
    """确定性伪随机 [0, 1)（selftest 不用 random，结果不随 Python 版本变）。"""
    x = seed
    while True:
        x = (1103515245 * x + 12345) % (1 << 31)
        yield x / float(1 << 31)


def _gauss(i, c, sd):
    import math
    return math.exp(-0.5 * ((i - c) / sd) ** 2)


def _synth_wells(path, first_cm, pitch_cm, n=15, ladder_rows_cm=()):
    """selftest 用的胶面图（8.6 × 6.25 cm，100 px/cm）：顶上 n 个 U 形加样孔轮廓（孔宽 0.36 cm），
    可选在第 1 道画一列 marker 带；整张加固定种子的高斯纹理。"""
    draw = ["-fill", "none", "-stroke", "gray(70)", "-strokewidth", "2"]
    for k in range(n):
        c = (first_cm + k * pitch_cm) * 100
        a, b = c - 18, c + 18
        draw += ["-draw", "polyline %.1f,0 %.1f,8 %.1f,8 %.1f,0" % (a, a, b, b)]
    for y in ladder_rows_cm:
        c = first_cm * 100
        draw += ["-stroke", "none", "-fill", "gray(80)",
                 "-draw", "rectangle %.1f,%d %.1f,%d" % (c - 15, y * 100 - 3, c + 15, y * 100 + 2)]
    # 加一层固定种子的纹理：纯色合成图的噪声为 0，会让 top-hat 在带间鼓出的假峰也过门槛（真胶不会这样）
    _run([MAGICK, "-size", "860x625", "xc:gray(200)"] + draw
         + ["-seed", "7", "-attenuate", "0.25", "+noise", "Gaussian", "-depth", "8", path])


# ---------------------------------------------------------------- 检峰边距（spec peak-detection-margins）

def _margin_profile(height_cm=6.0, px_per_cm=100.0, bands=(), bg=235.0):
    """合成一维灰度剖面：带 = 矩形芯（half）+ 线性软边（soft），与 `gel_png` 的合成口径同形。

    列恒定、背景纯色 → 局部极小就是带的中心，可直接对「带在不在」下断言，不依赖 ImageMagick。
    """
    n = int(round(height_cm * px_per_cm))
    out = []
    for i in range(n):
        y = (i + 0.5) / px_per_cm
        value = bg
        for y0, depth, half, soft in bands:
            d = abs(y - y0)
            if d <= half:
                f = 1.0
            elif d < half + soft:
                f = 1.0 - (d - half) / soft
            else:
                continue
            value = min(value, bg - depth * f)
        out.append(value)
    return out


def _peak_near(gs, y_cm, px_per_cm=100.0, **kwargs):
    """这条剖面里有没有落在 y_cm ± 0.02 cm 的局部极小。"""
    dark, raw = profiles._peaks(gs, px_per_cm, **kwargs)
    assert len(dark) == len(gs)
    return any(abs((i + 0.5) / px_per_cm - y_cm) <= 0.02 for i, _prom in raw)


def test_peak_margins_bottom_and_top_bands():
    """默认 0.15 / 0.05：贴底的 0.08 cm 带留得住，旧 0.30 cm 会截掉；0 合法且能取到更贴边的带。"""
    gs = _margin_profile(bands=[(1.0, 60, .03, .02), (2.0, 60, .03, .02),
                                (3.0, 60, .03, .02), (5.92, 55, .03, .02)])
    assert _peak_near(gs, 5.92), "默认底边距 0.05 没取到贴底的带"
    assert not _peak_near(gs, 5.92, bottom_margin_cm=0.30), "底边距 0.30 仍取到了贴底的带"
    assert _peak_near(gs, 5.92, bottom_margin_cm=0.0), "底边距 0 不合法或被当成缺省"

    top = _margin_profile(bands=[(0.03, 60, .03, .02), (3.0, 60, .03, .02)])
    assert not _peak_near(top, 0.03), "默认顶边距 0.15 没让开加样孔底缘"
    assert _peak_near(top, 0.03, top_margin_cm=0.0), "顶边距 0 不合法或被当成缺省"

    # 缺省 = 模块常量 = 显式传常量：同一条剖面逐值一致（默认值没有走另一条代码路径）
    assert profiles._peaks(gs, 100.0) == profiles._peaks(
        gs, 100.0, top_margin_cm=profiles.PEAK_TOP_MARGIN_CM,
        bottom_margin_cm=profiles.PEAK_BOTTOM_MARGIN_CM)
    assert profiles.PEAK_TOP_MARGIN_CM == 0.15 and profiles.PEAK_BOTTOM_MARGIN_CM == 0.05


def test_peak_margins_validation():
    """负数 / NaN / ±inf 一律 ValueError（两侧都校验）；0 合法。"""
    gs = _margin_profile(bands=[(1.0, 60, .03, .02)])
    for bad in (-0.1, -1e-9, float("nan"), float("inf"), float("-inf")):
        for kw in ("top_margin_cm", "bottom_margin_cm"):
            try:
                profiles._peaks(gs, 100.0, **{kw: bad})
            except ValueError:
                pass
            else:
                raise AssertionError("%s=%r 没有被拒绝" % (kw, bad))
    profiles._peaks(gs, 100.0, top_margin_cm=0.0, bottom_margin_cm=0.0)   # 0 不抛


def test_peak_margins_cropped_away_window():
    """边距吃光整条剖面 → 空结果、不崩溃：_peaks / call_bands / pick_marker / snap_lines。"""
    gs = _margin_profile(bands=[(3.0, 60, .03, .02)])
    ys = [(i + 0.5) / 100.0 for i in range(len(gs))]
    dark, raw = profiles._peaks(gs, 100.0, top_margin_cm=100.0, bottom_margin_cm=100.0)
    assert len(dark) == len(gs) and raw == []
    called, noise = profiles.call_bands(ys, gs, gs, 100.0,
                                        top_margin_cm=100.0, bottom_margin_cm=100.0)
    assert called == [] and noise >= 0.0
    rows, info = profiles.pick_marker(ys, gs, 100.0, 3,
                                      top_margin_cm=100.0, bottom_margin_cm=100.0)
    assert rows == [] and info["ok"] is False and "局部极小" in info["reason"], info
    bands, notes = profiles.snap_lines([{"mw": 100.0, "y_cm": 3.0}], ys, gs, 100.0,
                                       top_margin_cm=100.0, bottom_margin_cm=100.0)
    assert len(bands) == 1 and bands[0]["snapped"] is False and notes
    assert bands[0]["y_cm"] == 3.0 and bands[0]["line_y_cm"] == 3.0


def test_peak_margins_img1586_unchanged():
    """IMG_1586 第 3 道：显式传默认常量与缺省完全一致（默认 .15/.05 不改变既有基线）。"""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "fixtures", "marker-lane-img1586.json")
    with open(path) as f:
        fx = json.load(f)
    n = len(fx["gray"])
    ys = [fx["y0_cm"] + i * (fx["y1_cm"] - fx["y0_cm"]) / (n - 1) for i in range(n)]
    base_rows, base_info = profiles.pick_marker(ys, fx["gray"], fx["px_per_cm"], 11)
    rows, info = profiles.pick_marker(
        ys, fx["gray"], fx["px_per_cm"], 11,
        top_margin_cm=profiles.PEAK_TOP_MARGIN_CM,
        bottom_margin_cm=profiles.PEAK_BOTTOM_MARGIN_CM)
    assert base_info["ok"] and len(base_rows) == 11, base_info
    assert rows == base_rows and info == base_info
    assert all(abs(r["y_cm"] - y) <= 0.03
               for r, y in zip(rows, fx["calibration_cm"])), rows


def test_peak_margins_huge_finite():
    """1e308 cm 是合法有限值，但乘 px_per_cm 会溢出成 inf：必须安全返回空峰列，不抛 OverflowError。"""
    gs = _margin_profile(bands=[(3.0, 60, .03, .02)])
    ys = [(i + 0.5) / 100.0 for i in range(len(gs))]
    for kwargs in ({"top_margin_cm": 1e308}, {"bottom_margin_cm": 1e308},
                   {"top_margin_cm": 1e308, "bottom_margin_cm": 1e308}):
        dark, raw = profiles._peaks(gs, 100.0, **kwargs)
        assert len(dark) == len(gs) and raw == [], kwargs
        called, noise = profiles.call_bands(ys, gs, gs, 100.0, **kwargs)
        assert called == [] and noise >= 0.0, kwargs
        rows, info = profiles.pick_marker(ys, gs, 100.0, 1, **kwargs)
        assert rows == [] and info["ok"] is False, (kwargs, info)


def test_peak_margin_keywords_are_optional():
    """公开入口都收 top_margin_cm / bottom_margin_cm，缺省 None（交给模块常量 / ep-meta）。"""
    import inspect
    for fn in (profiles._peaks, profiles.pick_marker, profiles.snap_lines,
               profiles.call_bands, profiles.analyze):
        params = inspect.signature(fn).parameters
        for name in ("top_margin_cm", "bottom_margin_cm"):
            assert name in params, "%s 缺 %s" % (fn.__name__, name)
            assert params[name].default is None, (fn.__name__, name, params[name].default)


def test_doc_state_matches_converted_title():
    """VectorCraft 0.25.3 打开 format v4 文档时标题为 `<stem> [Converted]`：doc_state / ensure_open 必须认得出。"""
    from epcraft.gel import session as gel_session

    class _FakeClient:
        def __init__(self, docs, paths):
            self.docs = list(docs)
            self.paths = list(paths)
            self.active = None
            self.activated = []
            self.opened = []

        def call(self, method, params=None):
            assert method == "ui.inspect"
            return {"documents": list(self.docs)}

        def execute(self, cmd, params=None):
            assert cmd == "document.activate"
            idx = params["index"]
            self.active = idx
            self.activated.append(idx)
            return {}

        def inspect(self, depth=0):
            return {"path": self.paths[self.active]}

        def open(self, path):
            self.opened.append(path)
            stem = os.path.splitext(os.path.basename(path))[0]
            self.docs.append({"title": stem + " [Converted]", "dirty": False})
            self.paths.append(path)
            return {}

    target = "/tmp/dir_a/IMG_1935.vectorcraft"
    c = _FakeClient(
        docs=[
            {"title": "other.vectorcraft", "dirty": False},
            {"title": "IMG_1935_2 [Converted]", "dirty": False},
            {"title": "IMG_1935 [Converted]", "dirty": False},
            {"title": "IMG_1935 [Converted]", "dirty": True},
        ],
        paths=[
            "/tmp/dir_a/other.vectorcraft",
            "/tmp/dir_a/IMG_1935_2.vectorcraft",
            "/tmp/dir_b/IMG_1935.vectorcraft",
            target,
        ],
    )
    idx, dirty = gel_session.doc_state(c, target)
    assert (idx, dirty) == (3, True), (idx, dirty)
    assert c.activated == [2, 3], c.activated

    c2 = _FakeClient(docs=[], paths=[])
    idx2 = gel_session.ensure_open(c2, target)
    assert idx2 == 0 and c2.opened == [target], (idx2, c2.opened)
    assert gel_session._title_matches_path("IMG_1935.vectorcraft", target)
    assert gel_session._title_matches_path("IMG_1935", target)
    assert gel_session._title_matches_path("IMG_1935 [Converted]", target)
    assert gel_session._title_matches_path("IMG_1935.vectorcraft [Converted]", target)
    assert not gel_session._title_matches_path("IMG_1935_2 [Converted]", target)
    assert not gel_session._title_matches_path("", target)
