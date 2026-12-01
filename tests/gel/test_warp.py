#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_warp — gel/warp.py 的独立自检：触发规则、折线求值、逆参数化、外推、质量守恒、RGBA→PNG。

覆盖（与 spec curved-lane-rectification §3/§4 一一对应）：
1. is_warped 真值表：2 点平顶平底 → False；2 点底边倾斜 → True；左 3 点 / 右 2 点 → True，
   以及 1e-4 cm 的容差边界。
2. eval_side 在**非等距**锚点上的分段线性：手算每个 t 的期望值，并证明「按等距假设」会算错。
3. 左右锚点数不等（m=5 / n=2）：eval_point 有限，且落在该 t 的两条边界之间。
4. point_at_y 与 eval_point 互逆：P(u,t) 的 y 只由 t 决定（与 u 无关），反解回来是同一点。
5. 外推：t < 0 沿首段、t > 1 沿末段自身斜率，而不是竖直/水平地乱延。
6. 质量守恒：合成一条 4 点曲边 + 底边倾斜 20° 的泳道，胶面灰度 = 背景 200 − 20° 倾斜的
   各向异性高斯带（二维积分有闭式 2π·A·σa·σb）。断言
       sum(ink_row·J)·dy  ≈  (1/W)∬_Ω ink dA   （细网格参考积分，相对误差 < 3%）
   平面闭式积分也在 1% 内；矩形泳道 J ≡ 1；rectify_lane_rgb 的 out_w/out_h 与逐像素
   双线性恒等（对齐的矩形泳道，输出像素 = 源像素，≤ 1 灰度级）；越界 → 全透明。
7. rgba_to_png：PNG 签名 + IHDR 宽高（大端），depth=8 / color type=6（真彩 RGBA），
   再解码回裸 RGBA 验逐字节相同（alpha 不能被调色板化吃掉）。
8. 退化输入：锚点少于 2 个、y 非严格递增（点名左侧 / 右侧）、零宽泳道都抛 RuntimeError。

不读用户文件、不开 app；合成图在内存里现算。run() 成功时不打印任何东西（只返回检查段数），
失败抛 AssertionError。MASS_REPORT 留住第 6 段的实测数字，供人工核对。
"""
import math
import os
import struct
import tempfile

from epcraft.gel import warp
from epcraft.gfx.magick import MAGICK, _run


# 合成胶面：6.0 × 5.0 cm，40 px/cm；泳道顶边 y=0.6，底边左 4.10 / 右 4.10+2·tan20°。
PPC = 40.0
GEL_W_CM, GEL_H_CM = 6.0, 5.0
W, H = int(round(GEL_W_CM * PPC)), int(round(GEL_H_CM * PPC))
THETA = math.radians(20.0)
SIG_A, SIG_B, AMP = 0.32, 0.10, 160.0          # 沿带 / 跨带 σ 与峰值墨量（灰度级）
BLOB_C = (2.0, 2.6)                            # 带中心（cm）

LEFT_POINTS = [[1.00, 0.60], [1.06, 1.55], [1.02, 2.90], [0.95, 4.10]]
RIGHT_POINTS = [[3.00, 0.60], [2.96, 1.75], [3.04, 3.05], [2.95, 4.10 + 2.0 * math.tan(THETA)]]
WARPED_LANE = {"left_points": LEFT_POINTS, "right_points": RIGHT_POINTS}
RECT_LANE = {"left_points": [[1.0, 0.5], [1.0, 4.5]], "right_points": [[3.0, 0.5], [3.0, 4.5]]}

MASS_REPORT = {}


def _near(a, b, tol):
    return all(abs(x - y) <= tol for x, y in zip(a, b))


def _ink(x, y):
    """倾斜 20° 的各向异性高斯带 → 墨量（灰度级，背景 200 减它）。"""
    dx, dy = x - BLOB_C[0], y - BLOB_C[1]
    a = dx * math.cos(THETA) + dy * math.sin(THETA)
    b = -dx * math.sin(THETA) + dy * math.cos(THETA)
    return AMP * math.exp(-(a * a / (2.0 * SIG_A * SIG_A) + b * b / (2.0 * SIG_B * SIG_B)))


def _gel_gray():
    """合成胶面灰度：200 − ink，8 位。"""
    g = bytearray(W * H)
    for py in range(H):
        y = (py + 0.5) / PPC
        row = py * W
        for px in range(W):
            v = 200.0 - _ink((px + 0.5) / PPC, y)
            g[row + px] = 0 if v < 0.0 else (255 if v > 255.0 else int(round(v)))
    return g


def _ref_mass(lane, nu=60, nt=240):
    """(1/W)·∬_Ω ink dA 的参考值：在 (u, t) 上细网格，逐格用四角叉积算源面积、格心取 ink。

    与 sample_warped_lane 用的是同一张映射，但网格密得多、也不经过逐行 J 的公式 ——
    用来独立检验「行剖面 + J」这条路有没有把面积算错。
    """
    total = 0.0
    for i in range(nu):
        u0, u1 = i / nu, (i + 1) / nu
        for j in range(nt):
            t0, t1 = j / nt, (j + 1) / nt
            p00 = warp.eval_point(lane, u0, t0)
            p10 = warp.eval_point(lane, u1, t0)
            p11 = warp.eval_point(lane, u1, t1)
            p01 = warp.eval_point(lane, u0, t1)
            d1 = (p11[0] - p00[0], p11[1] - p00[1])
            d2 = (p10[0] - p01[0], p10[1] - p01[1])
            total += _ink((p00[0] + p11[0]) / 2.0, (p00[1] + p11[1]) / 2.0) * 0.5 * abs(
                d1[0] * d2[1] - d1[1] * d2[0])
    return total / warp.lane_width_cm(lane)


def _raises(fn, needle):
    """fn() 必须抛 RuntimeError，且消息里含 needle（中文报错要能指到病灶）。"""
    try:
        fn()
    except RuntimeError as exc:
        assert needle in str(exc), (needle, str(exc))
        return str(exc)
    raise AssertionError("应当抛 RuntimeError（消息含 %r）" % needle)


def _rgb_gel(gray):
    """灰度胶面 → 等通道 RGB 裸字节（P6 口径）。"""
    rgb = bytearray(W * H * 3)
    for i in range(W * H):
        j = i * 3
        rgb[j] = rgb[j + 1] = rgb[j + 2] = gray[i]
    return rgb


def run():
    ok = 0

    # 1) is_warped 真值表：两条 2 点直线 + 平顶平底 = 矩形 → False；底边（或顶边）倾斜 → True；
    #    任一侧 3 个锚点 → True；倾斜量在 1e-4 cm 以内按「等高」处理（浮点毛刺不算弯曲）。
    flat = {"left_points": [[1.0, 0.6], [1.0, 4.4]], "right_points": [[3.0, 0.6], [3.0, 4.4]]}
    assert warp.is_warped(flat) is False
    tilt_bottom = {"left_points": [[1.0, 0.6], [1.0, 4.4]], "right_points": [[3.0, 0.6], [3.0, 4.6]]}
    assert warp.is_warped(tilt_bottom) is True
    tilt_top = {"left_points": [[1.0, 0.6], [1.0, 4.4]], "right_points": [[3.0, 0.55], [3.0, 4.4]]}
    assert warp.is_warped(tilt_top) is True
    three_left = {"left_points": [[1.0, 0.6], [1.05, 2.5], [1.0, 4.4]],
                  "right_points": [[3.0, 0.6], [3.0, 4.4]]}
    assert warp.is_warped(three_left) is True
    three_right = {"left_points": [[1.0, 0.6], [1.0, 6.4]],
                   "right_points": [[3.0, 0.6], [3.0, 2.5], [3.0, 6.4]]}
    assert warp.is_warped(three_right) is True
    just_inside = {"left_points": [[1.0, 0.6], [1.0, 4.4]],
                   "right_points": [[3.0, 0.6], [3.0, 4.4 + 5e-5]]}
    assert warp.is_warped(just_inside) is False
    ok += 1

    # 2) eval_side 非等距锚点：y 由 t 线性给出，x 在 y 所在的那一段里插值。
    #    t=0.5 → y=4.5，落在第 2 段 (y=2..5) 上，x = 1 + (2.5/3)·0.5；等距假设会给出 1.25。
    pts = [[0.0, 0.0], [1.0, 2.0], [1.5, 5.0], [0.5, 9.0]]
    assert _near(warp.eval_side(pts, 0.0), (0.0, 0.0), 1e-12)
    assert _near(warp.eval_side(pts, 0.1), (0.45, 0.9), 1e-12)
    assert _near(warp.eval_side(pts, 0.5), (1.0 + 2.5 / 3.0 * 0.5, 4.5), 1e-12)
    assert _near(warp.eval_side(pts, 0.8), (1.5 + 2.2 / 4.0 * (0.5 - 1.5), 7.2), 1e-12)
    assert _near(warp.eval_side(pts, 1.0), (0.5, 9.0), 1e-12)
    #    y 正好落在内部锚点上：取锚点本身（t = 5/9），不能跳段
    assert _near(warp.eval_side(pts, 5.0 / 9.0), (1.5, 5.0), 1e-12)
    #    非等距与等距假设差得足够远，这条断言让「假设等距」的实现必定失败
    assert abs(warp.eval_side(pts, 0.5)[0] - 1.25) > 0.1
    ok += 1

    # 3) 左右锚点数不等（m=5 / n=2）：t=0.5 时两边各自按 y 求 x，u=0.5 取中点，必须有限且夹在两侧之间。
    m5 = [[0.90, 0.5], [1.10, 1.4], [0.95, 2.3], [1.15, 3.2], [1.00, 4.5]]
    n2 = [[3.00, 0.5], [3.00, 4.5]]
    uneven = {"left_points": m5, "right_points": n2}
    assert len(uneven["left_points"]) == 5 and len(uneven["right_points"]) == 2
    for t in (0.0, 0.25, 0.5, 0.75, 1.0):
        x, y = warp.eval_point(uneven, 0.5, t)
        assert math.isfinite(x) and math.isfinite(y)
        lx, ly = warp.eval_side(m5, t)
        rx, ry = warp.eval_side(n2, t)
        assert min(lx, rx) <= x <= max(lx, rx), (t, x, lx, rx)
        assert abs(y - (ly + ry) / 2.0) < 1e-12, (t, y, ly, ry)
    #    u=0 / u=1 就是两条边界本身
    assert _near(warp.eval_point(uneven, 0.0, 0.37), warp.eval_side(m5, 0.37), 1e-12)
    assert _near(warp.eval_point(uneven, 1.0, 0.37), warp.eval_side(n2, 0.37), 1e-12)
    ok += 1

    # 4) point_at_y 与 eval_point 互逆：目标行按**横截面中点**守恒，t = (y−y_top)/(y_bot−y_top)；
    #    对同一 t 取 y = y_top + t·span，两条路径必须回到同一点。注意 u=0/1 的源点 y 与目标行不同 ——
    #    顶 / 底边倾斜时同一目标行在源图里是斜的（剪切），只有 u=0.5 正好落在目标行上。
    y_top, y_bot = warp.lane_span_cm(WARPED_LANE)
    assert y_top == (LEFT_POINTS[0][1] + RIGHT_POINTS[0][1]) / 2.0
    assert y_bot == (LEFT_POINTS[-1][1] + RIGHT_POINTS[-1][1]) / 2.0
    span = y_bot - y_top
    for u in (0.0, 0.25, 0.5, 0.75, 1.0):
        for f in (0.0, 0.13, 0.5, 0.87, 1.0):
            y_mid = y_top + f * span
            p = warp.eval_point(WARPED_LANE, u, f)
            q = warp.point_at_y(WARPED_LANE, u, y_mid)
            assert _near(p, q, 1e-12), (u, f, p, q)
            assert _near(warp.point_at(WARPED_LANE, u, y_mid), q, 1e-15)
    for f in (0.0, 0.35, 1.0):
        y_mid = y_top + f * span
        assert abs(warp.point_at_y(WARPED_LANE, 0.5, y_mid)[1] - y_mid) < 1e-12
        xl, yl = warp.eval_side(LEFT_POINTS, f)
        xr, yr = warp.eval_side(RIGHT_POINTS, f)
        assert abs(warp.point_at_y(WARPED_LANE, 0.0, y_mid)[1] - yl) < 1e-12
        assert abs(warp.point_at_y(WARPED_LANE, 1.0, y_mid)[1] - yr) < 1e-12
        assert min(yl, yr) <= y_mid <= max(yl, yr), (f, y_mid, yl, yr)
    ok += 1

    # 5) 外推：t<0 沿首段 (0,0)→(1,2) 的斜率；t>1 沿末段 (1.5,5)→(0.5,9) 的斜率。
    assert _near(warp.eval_side(pts, -0.2), (-0.9, -1.8), 1e-12)      # y=-1.8, x=0.5·y
    assert _near(warp.eval_side(pts, 1.2), (0.05, 10.8), 1e-12)       # y=10.8, x=0.5-0.25·(y-9)
    a, b = warp.eval_side(pts, -0.2), warp.eval_side(pts, 0.0)
    c = warp.eval_side(pts, 1.2)
    d = warp.eval_side(pts, 1.0)
    assert abs((a[0] - b[0]) * (b[1] - 0.0) - (a[1] - b[1]) * (b[0] - 0.0)) < 1e-12   # 与原点是同一条线
    assert abs((c[0] - d[0]) * (9.0 - 5.0) - (c[1] - d[1]) * (0.5 - 1.5)) < 1e-12     # 与末段共线
    ok += 1

    # 6) 质量守恒 + 矩形 J + 拉直输出
    gray = _gel_gray()
    ys, gs, js = warp.sample_warped_lane(gray, W, H, PPC, WARPED_LANE)
    assert len(ys) == len(gs) == len(js) and len(ys) > 100
    dy = 1.0 / PPC
    computed = sum((200.0 - g) * j for g, j in zip(gs, js)) * dy
    ref = _ref_mass(WARPED_LANE)
    plane = 2.0 * math.pi * AMP * SIG_A * SIG_B / warp.lane_width_cm(WARPED_LANE)
    MASS_REPORT.update({
        "rows": len(ys), "dy_cm": dy, "computed": computed, "reference": ref,
        "analytic_plane": plane, "rel_vs_reference": abs(computed - ref) / ref,
        "rel_vs_plane": abs(computed - plane) / plane, "rel_ref_vs_plane": abs(ref - plane) / plane,
        "J_min": min(js), "J_max": max(js),
    })
    assert abs(computed - ref) / ref < 0.03, MASS_REPORT
    assert abs(ref - plane) / plane < 0.01, MASS_REPORT      # 泳道边界裁掉的高斯尾巴 < 1%

    #    矩形泳道 J ≡ 1（每行、以及单行口径都在 1e-9 内）
    rys, rgs, rjs = warp.sample_warped_lane(gray, W, H, PPC, RECT_LANE)
    assert all(abs(j - 1.0) <= 1e-9 for j in rjs), (min(rjs), max(rjs))
    assert abs(warp.lane_area_factor_at(RECT_LANE, 2.3) - 1.0) <= 1e-9
    #    曲边泳道：单行 J 与逐行采样同式。避开拐点（y=2.0 附近没有锚点）时只差 O(dy²)；
    #    跨过锚点的行带两侧斜率不同，四角叉积的带宽面积是近似，差可到千分之几 —— 所以再用
    #    中位数断言「整条道同一公式」，不拿最坏行当门槛。
    mid = min(ys, key=lambda v: abs(v - 2.0))
    j_row = js[ys.index(mid)]
    j_at = warp.lane_area_factor_at(WARPED_LANE, mid)
    assert abs(j_at - j_row) <= 1e-3 * j_row, (mid, j_at, j_row)
    diffs = sorted(abs(warp.lane_area_factor_at(WARPED_LANE, y) - j) / j for y, j in zip(ys, js))
    assert diffs[len(diffs) // 2] <= 1e-6, diffs[len(diffs) // 2]

    #    拉直：warped 泳道按 W_out/height 出图；直矩形 + 对齐分辨率 → 逐像素等于源像素
    out_w, out_h, rgba = warp.rectify_lane_rgb(bytes(_rgb_gel(gray)), W, H, PPC,
                                               WARPED_LANE, 25.0, height_cm=GEL_H_CM)
    assert (out_w, out_h) == (50, 125), (out_w, out_h)
    assert len(rgba) == out_w * out_h * 4
    assert rgba[3] == 255                     # 顶行仍在图内，不该透明
    #    6.0×5.0 cm 的源图，20 px/cm；泳道 x ∈ [1,3] cm、y ∈ [0.5,4.5] cm。
    #    ix → 源 px 20+ix，iy → 源 py iy：像素中心刚好对齐整数下标，双线性退化为恒等。
    rgb = bytearray(W * H * 3)
    for py in range(H):
        for px in range(W):
            i = (py * W + px) * 3
            rgb[i] = (px * 7 + py * 3) % 256
            rgb[i + 1] = (px * 13 + 5) % 256
            rgb[i + 2] = (py * 11 + 9) % 256
    ow, oh, out = warp.rectify_lane_rgb(bytes(rgb), W, H, 20.0, RECT_LANE, 20.0, height_cm=5.0)
    assert (ow, oh) == (40, 100), (ow, oh)
    maxdiff = 0
    for iy in range(oh):
        for ix in range(ow):
            o = (iy * ow + ix) * 4
            s = (iy * W + 20 + ix) * 3
            assert out[o + 3] == 255, (iy, ix)
            for c in range(3):
                maxdiff = max(maxdiff, abs(out[o + c] - rgb[s + c]))
    assert maxdiff <= 1, maxdiff
    #    出图：源点落在 [0,w−1]×[0,h−1] 之外 → (0,0,0,0)；边界内 alpha=255
    off = {"left_points": [[-0.5, 0.5], [-0.5, 4.5]], "right_points": [[0.5, 0.5], [0.5, 4.5]]}
    ow2, oh2, out2 = warp.rectify_lane_rgb(bytes(rgb), W, H, 20.0, off, 20.0, height_cm=5.0)
    assert (ow2, oh2) == (20, 100), (ow2, oh2)
    assert out2[0:4] == b"\x00\x00\x00\x00" and out2[9 * 4 + 3] == 0
    assert out2[10 * 4 + 3] == 255 and out2[19 * 4 + 3] == 255
    ok += 1

    # 7) rgba_to_png：PNG 签名 + IHDR（大端宽高）+ depth=8 / color type=6（RGBA）；
    #    长度对不上就报错，不悄悄截断。
    w3, h3 = 3, 2
    rgba3 = bytes([255, 0, 0, 255, 0, 255, 0, 255, 0, 0, 255, 128,
                   10, 20, 30, 0, 40, 50, 60, 255, 70, 80, 90, 255])
    png = warp.rgba_to_png(rgba3, w3, h3)
    assert isinstance(png, bytes) and png[:8] == b"\x89PNG\r\n\x1a\n", png[:8]
    assert struct.unpack(">I", png[8:12])[0] == 13 and png[12:16] == b"IHDR"
    iw, ih = struct.unpack(">II", png[16:24])
    assert (iw, ih) == (w3, h3), (iw, ih)
    assert png[24] == 8 and png[25] == 6, (png[24], png[25])
    #    解码回裸 RGBA 必须逐字节相同（alpha=128 / 0 都保住；调色板 PNG 在这一步会掉链子）
    fd, tmp = tempfile.mkstemp(suffix=".png")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(png)
        back = _run([MAGICK, tmp, "-depth", "8", "rgba:-"])
    finally:
        os.unlink(tmp)
    assert back == rgba3, (list(back), list(rgba3))
    _raises(lambda: warp.rgba_to_png(b"\x00" * 3, 2, 2), "≠")
    ok += 1

    # 8) 退化输入：报错要指名道姓（哪一侧、哪一条规则），不能静默算出一个数。
    bad_y = {"left_points": [[1.0, 2.0], [1.0, 1.0]], "right_points": [[3.0, 0.5], [3.0, 4.5]]}
    msg = _raises(lambda: warp.eval_point(bad_y, 0.5, 0.5), "left_points")
    assert "严格递增" in msg, msg
    bad_y2 = {"left_points": [[1.0, 0.5], [1.0, 1.5], [1.0, 1.5]],
              "right_points": [[3.0, 0.5], [3.0, 4.5]]}
    msg = _raises(lambda: warp.is_warped(bad_y2), "left_points")
    assert "严格递增" in msg, msg
    _raises(lambda: warp.eval_side([[1.0, 0.5]], 0.5), "至少")
    zero_w = {"left_points": [[2.0, 0.5], [2.0, 4.5]], "right_points": [[2.0, 0.5], [2.0, 4.5]]}
    _raises(lambda: warp.lane_width_cm(zero_w), "宽度为 0")
    _raises(lambda: warp.sample_warped_lane(gray, W, H, PPC, zero_w), "宽度为 0")
    _raises(lambda: warp.sample_warped_lane(b"", 4, 4, PPC, WARPED_LANE), "缓冲区")
    ok += 1

    return ok


if __name__ == "__main__":
    print("test_warp %d 项通过" % run())
