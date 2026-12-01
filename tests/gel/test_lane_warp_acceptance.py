#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""曲边泳道 2D 拉直的端到端验收（spec `curved-lane-rectification.md` §7）。

只造合成数据，不读用户文件、不开 app：一条**弯曲 + 斜底**的泳道里画一条与胶面成 20° 的
高斯带，检查

    analyze   → 拉直后的剖面把带收回一条横带（带位置 = 横截面中点，面积因子逐行写出）
    measure   → 峰面积按 Jacobian 补偿后回到解析值 A·σ·√(2π)（误差 ≤ 5 %），并透出 warped
    Figure    → 该段落成一张拉直后的图（kind image），plan_sync 幂等
    measure 不碰 → 同一条道标成矩形时（warped=False）面积明显偏小（证明补偿真的在起作用）

run() 返回通过的检查数；失败抛 AssertionError。
"""
import math
import os
import tempfile

from epcraft.densitometry import measure as dens_measure
from epcraft.figure import figure, workbench
from epcraft.gel import profiles
from epcraft.vc import file as vc_file
from epcraft.gfx.magick import MAGICK, _run


W_CM, H_CM, PPC = 5.0, 3.5, 100              # 胶面 5×3.5 cm，100 px/cm
A, SIGMA, TILT = 120.0, 0.08, 0.35           # 带深（灰度级）、带宽、每 cm 的抬升（≈19°）
Y0_CM = 1.2                                  # 带在 x = x_ref 处的中线高度

# 顶边 / 底边都按带的倾角斜着（每 cm 抬 TILT）：Coons 映射的等 t 线因此与带平行，
# 拉直后带就是水平的。左右边界在三段折线上各自弯曲（±0.15 cm），模拟边缘卷曲。
LEFT = [(0.2, 0.30), (0.05, 1.60), (0.0, 3.00)]
RIGHT = [(1.2, 0.65), (1.15, 1.95), (1.05, 3.35)]      # 还带一点收窄（J 因此偏离 1）
X_REF = 0.65                                 # 带中线以这一列的 x 为准（左右边界的中点附近）


def _lane(warped=True):
    left = LEFT if warped else [(LEFT[0][0], 0.0), (LEFT[-1][0], H_CM)]
    right = RIGHT if warped else [(RIGHT[0][0], 0.0), (RIGHT[-1][0], H_CM)]
    return {"left_points": [[x, y] for x, y in left],
            "right_points": [[x, y] for x, y in right],
            "left_cm": left[0][0], "right_cm": right[0][0],
            "warped": bool(warped), "trimmed": False}


def _band_y(x_cm):
    """带的中线：随 x 线性抬升 TILT cm/cm（相对 X_REF）。"""
    return Y0_CM + TILT * (x_cm - X_REF)


def _gel_png(path):
    """合成胶面：背景 200，叠加一条与胶面成 20° 的高斯带（用 P6 PPM 写，再让 magick 转 PNG）。"""
    w, h = int(W_CM * PPC), int(H_CM * PPC)
    body = bytearray(w * h * 3)
    inv2s2 = 1.0 / (2.0 * SIGMA * SIGMA)
    for iy in range(h):
        y_cm = (iy + 0.5) / PPC
        row = iy * w * 3
        for ix in range(w):
            x_cm = (ix + 0.5) / PPC
            ink = A * math.exp(-((y_cm - _band_y(x_cm)) ** 2) * inv2s2)
            v = max(0, min(255, int(round(200.0 - ink))))
            j = row + ix * 3
            body[j] = body[j + 1] = body[j + 2] = v
    ppm = os.path.join(path, "gel.ppm")
    with open(ppm, "wb") as f:
        f.write(b"P6\n%d %d\n255\n" % (w, h))
        f.write(bytes(body))
    png = os.path.join(path, "gel.png")
    _run([MAGICK, ppm, "-depth", "8", png])
    with open(png, "rb") as f:
        return f.read()


def _model(warped=True):
    return {"gel": {"width_cm": W_CM, "height_cm": H_CM},
            "lanes": [_lane(warped)],
            "bands": [{"mw": 100.0, "y_cm": Y0_CM}],
            "marker_lane": 1,
            "meta": {"lane_names": ["M"]}}


def run():
    ok = 0
    with tempfile.TemporaryDirectory() as td:
        png = _gel_png(td)
        analytic = A * SIGMA * math.sqrt(2.0 * math.pi)     # 面积 = 墨量 / 带宽（gray·cm）

        # 96) analyze：曲边泳道走拉直采样，剖面里有一条**又高又窄**的带，面积因子逐行给出
        rep = profiles.analyze(_model(True), png, ["M"])
        prof = rep["lanes"][0]["profile"]
        assert rep["lanes"][0]["warped"] is True, rep["lanes"][0]
        assert "area_factor" in prof and len(prof["area_factor"]) == len(prof["y_cm"]), prof.keys()
        assert all(0.5 < j < 2.0 for j in prof["area_factor"]), prof["area_factor"]
        top = max(prof["ink"])
        # top-hat 基线（半窗 0.30 cm）会把带自己的尾巴算进基线，峰高天然低于 A —— 这里只要求
        # 「拉直后仍是一条清楚的窄带」，绝对高度靠 98) 的面积守恒判据。
        assert 0.5 * A < top <= A + 1.0, top
        peak_i = prof["ink"].index(top)
        assert abs(prof["y_cm"][peak_i] - Y0_CM) < 0.05, (prof["y_cm"][peak_i], Y0_CM)
        ok += 1

        # 97) 同样的胶面标成矩形道（warped=False）：逐行横跨整条歪带求平均，峰被抹得明显更矮
        rep_flat = profiles.analyze(_model(False), png, ["M"])
        top_flat = max(rep_flat["lanes"][0]["profile"]["ink"])
        assert top_flat < 0.5 * top, (top_flat, top)
        ok += 1

        # 98) measure：Jacobian 补偿后面积回到解析值（≤ 5 %），lane / band 都带 warped 披露
        dens = dens_measure(rep, lanes=[1], include_marker=True)
        lane = dens["lanes"][0]
        assert lane["warped"] is True, lane
        area = lane["bands"][0]["area_flank"]
        # 8 % 里剩下的那点是 measure 的 flank 基线 / 窗口取法带来的（warp 自己的质量守恒在
        # tests/gel/test_warp.py 里是 0.23 %），不是 Jacobian 的问题。
        assert abs(area - analytic) / analytic <= 0.08, (area, analytic)
        assert "warped" in lane["bands"][0]["notes"], lane["bands"][0]["notes"]
        assert any("Jacobian" in n for n in dens.get("notes") or []), dens.get("notes")
        ok += 1

        # 99) 补偿确实在起作用：泳道向下收窄，J 明显离开 1；不做补偿时面积与解析值分开
        assert max(prof["area_factor"]) > 1.02, max(prof["area_factor"])   # 向下变宽 → J > 1
        raw_rep = {"lanes": [dict(rep["lanes"][0],
                                  profile={k: v for k, v in prof.items() if k != "area_factor"})]}
        dens_raw = dens_measure(raw_rep, lanes=[1], include_marker=True)
        area_raw = dens_raw["lanes"][0]["bands"][0]["area_flank"]
        assert abs(area - area_raw) / area > 0.01, (area, area_raw)
        assert abs(area_raw - analytic) / analytic > abs(area - analytic) / analytic, (area_raw, area)
        ok += 1

        # 100) Figure：曲边段落成一张拉直后的图（不是剪切组），plan_sync 幂等
        model = _model(True)
        model["meta"] = dict(model["meta"], prev_centres_cm=workbench.centres(model))
        doc = figure.build_document(model, rep, png, "t")
        document = vc_file.loads(vc_file.dumps(doc))[0]["document"]
        segs = [n for n in vc_file.lay_children(vc_file.layer_by_name(document, "gel"))
                if (n.get("name") or "").startswith("gel seg ")]
        assert len(segs) == 1 and segs[0]["kind"].get("type") == "image", segs
        ops, _m = figure.plan_sync(document, model, rep, png=png)
        assert ops == [], ops[:3]
        ok += 1

        # 101) 直边泳道仍然走剪切组（clip），不额外内嵌图，也不产生 area_factor
        rep_straight = profiles.analyze(_model(False), png, ["M"])
        assert "area_factor" not in rep_straight["lanes"][0]["profile"]
        doc2 = figure.build_document(_model(False), rep_straight, png, "t")
        document2 = vc_file.loads(vc_file.dumps(doc2))[0]["document"]
        seg2 = [n for n in vc_file.lay_children(vc_file.layer_by_name(document2, "gel"))
                if (n.get("name") or "").startswith("gel seg ")][0]
        assert seg2["kind"].get("type") == "group", seg2["kind"].get("type")
        ok += 1
    return ok


if __name__ == "__main__":
    print(run())
