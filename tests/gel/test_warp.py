#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_warp — gel/warp.py 的独立自检：旧 2D 拉直接口 + 新「全局对齐 + 四边形单应」管线。

旧接口（1–8 段，与 spec `curved-lane-rectification.md` §3/§4 对应）：
1. is_warped 真值表：2 点平顶平底 → False；底边 / 顶边倾斜、任一侧 3 锚点 → True；
   1e-4 cm 以内的倾斜按「等高」处理。
2. eval_side 在**非等距**锚点上的分段线性：手算每个 t 的期望值，并证明「按等距假设」会算错。
3. 左右锚点数不等（m=5 / n=2）：eval_point 有限，且落在该 t 的两条边界之间。
4. point_at_y 与 eval_point 互逆：P(u,t) 的 y 只由 t 决定（与 u 无关）。
5. 外推：t < 0 沿首段、t > 1 沿末段自身斜率，而不是竖直 / 水平地乱延。
6. 质量守恒：合成一条 4 点曲边 + 底边倾斜 20° 的泳道，胶面灰度 = 背景 200 − 20° 倾斜的
   各向异性高斯带（二维积分有闭式 2π·A·σa·σb）；还验矩形泳道 J ≡ 1、rectify_lane_rgb 的
   out_w/out_h 与逐像素双线性恒等、越界 → 全透明。
7. rgba_to_png：PNG 签名 + IHDR 宽高 + depth=8 / color type=6，解码回裸 RGBA 逐字节相同。
8. 退化输入：锚点少于 2 个、y 非严格递增、零宽泳道都抛 RuntimeError。

新管线（9–15 段，与 spec `five-canvas-quad-rectification.md` §2/§4.1 对应）：
9. homography：单位正方形四角精确落到 (q00, q10, q11, q01)（误差 < 1e-12 cm），边中点落在
   对应边的直线上、中心在四边形内部；平行四边形走仿射分支，h20 == h21 == 0（精确 0）。
10. 矩形 / 剪切平行四边形：lane_quads 只切一格、h20 == h21 == 0，lane_area_factors 每行
    abs(J − 1) ≤ 1e-9（矩形泳道 J ≡ 1）。
11. 左右锚点数不等（左 4 / 右 2）：station_union 收下所有归一化站位并把缺的插到另一侧；
    相邻两道共享分隔线时，共享锚点站位上的接缝点逐点相同（C0，偏差 < 1e-9），任意目标 y
    也都落在同一条接缝线上（沿线透视参数化逐格不同，是 spec §2.4 逐格单应的固有性质）；
    rectify_gel_rgb 渲染出来的接缝两侧没有白缝 / 错位（两列都压在同一条源线上）。
12. separators_of：n 道 → n+1 条共享分隔线（第 1 道左边 + 每道右边），lane_x_intervals 紧贴
    累加、总宽 = 各道顶边宽度之和。
13. 微笑胶整胶拉直：最外两条分隔线下垂（2 条弯曲道 + 2 条直道）、0 个透明像素
    （min alpha == 255），顶边平齐 y_top（上方帽区保留到 y = 0）、底边平齐 y_bot，
    同一条斜带在四道上对齐到 < 1 px。
14. 质量守恒（新接口）：左右镜像的对称曲边道（每格 h20 == 0，逐行列平均 J 严格成立）+
    20° 倾斜宽高斯带，Σ ink_rect·J·dy 与源胶二维积分相差 < 0.5%。
15. 退化 / 自交 / 凹四边形：lane_quads 点名第几格、rectify_gel_rgb 补上第几道；
    global_span 跨度不足、separators_of 不共用分隔线也抛 RuntimeError。

不读用户文件、不开 app；合成图在内存里现算。run() 成功时只返回检查段数，失败抛 AssertionError。
MASS_REPORT 留住第 6 / 14 段的实测数字，供人工核对。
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

# 新管线用的对称曲边道：两侧锚点 y 相同、x 关于 x = 2 镜像 → 每个切片 h20 == 0，
# 逐行列平均 J 与墨量加权 J 相同，质量守恒恒等式严格成立（见第 14 段）。
SYM_LEFT = [[1.00, 0.60], [1.15, 1.70], [1.25, 2.90], [1.40, 4.40]]
SYM_RIGHT = [[3.00, 0.60], [2.85, 1.70], [2.75, 2.90], [2.60, 4.40]]
SYM_LANE = {"left_points": SYM_LEFT, "right_points": SYM_RIGHT}

# 微笑胶：5 条分隔线 / 4 道；中间三条底锚点 y = 4.40（直道），外面两条下垂到 4.90 / 5.10。
# 首锚点全在 y = 0.80，所以 y_top = 0.80、y_bot = median(4.90, 4.40, 4.40, 4.40, 5.10) = 4.40。
SMILE_SEPS = [
    [[0.30, 0.80], [0.85, 2.60], [0.75, 4.90]],
    [[1.75, 0.80], [1.80, 2.60], [1.78, 4.40]],
    [[3.20, 0.80], [3.20, 2.60], [3.20, 4.40]],
    [[4.65, 0.80], [4.62, 2.60], [4.63, 4.40]],
    [[6.10, 0.80], [5.60, 2.60], [5.55, 5.10]],
]
SMILE_W_CM, SMILE_H_CM = 6.5, 6.0
SMILE_PPC = 50.0
SMILE_W, SMILE_H = int(round(SMILE_W_CM * SMILE_PPC)), int(round(SMILE_H_CM * SMILE_PPC))
SMILE_OUT_PPC = 40.0
SMILE_BAND_T = 0.45                            # 斜带在归一化纵向进度上的位置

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


# ---------------------------------------------------------------- 新管线的测试辅助

def _rgb_of(gray, w, h):
    """任意尺寸的灰度 → 等通道 RGB 裸字节。"""
    rgb = bytearray(w * h * 3)
    j = 0
    for i in range(w * h):
        v = gray[i]
        rgb[j] = rgb[j + 1] = rgb[j + 2] = v
        j += 3
    return bytes(rgb)


def _map_h(h, u, v):
    """单应矩阵作用在单位正方形上 → 源点（cm）：(x_s, y_s) = ((h00u+h01v+h02)/w, …)。"""
    w = h[6] * u + h[7] * v + 1.0
    return ((h[0] * u + h[1] * v + h[2]) / w, (h[3] * u + h[4] * v + h[5]) / w)


def _polyline_point(points, t):
    """测试自己的折线求值（不借 warp.eval_side）：y = y0 + t·(y_last − y0) 处线性插值 x。"""
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    y = ys[0] + t * (ys[-1] - ys[0])
    i = 0
    while i < len(ys) - 2 and y > ys[i + 1]:
        i += 1
    f = (y - ys[i]) / (ys[i + 1] - ys[i])
    return (xs[i] + f * (xs[i + 1] - xs[i]), y)


def _lane_point(lane, u, t):
    """测试自己的 P(u, t) = (1 − u)·P_L(t) + u·P_R(t)。"""
    ax, ay = _polyline_point(lane["left_points"], t)
    bx, by = _polyline_point(lane["right_points"], t)
    return ((1.0 - u) * ax + u * bx, (1.0 - u) * ay + u * by)


def _seam_point(quads, at_right, y_cm):
    """在 lane_quads 的某一格上取接缝点：目标 y → 该格 → 左（u=0）/ 右（u=1）边的源点。"""
    for src, (_x0, _x1, yk, yk1) in quads:
        if y_cm < yk1:
            break
    else:
        src, (_x0, _x1, yk, yk1) = quads[-1]
    v = (y_cm - yk) / (yk1 - yk)
    return _map_h(warp.homography(src), 1.0 if at_right else 0.0, v)


def _splat(gray, w, h, x_cm, y_cm, ink, ppc, rad=1):
    """在 (x_cm, y_cm) 附近 rad 像素内把灰度压到 200 − ink（取最暗，不做平均）。"""
    px = int(round(x_cm * ppc - 0.5))
    py = int(round(y_cm * ppc - 0.5))
    v = int(round(200.0 - ink))
    for yy in range(py - rad, py + rad + 1):
        if yy < 0 or yy >= h:
            continue
        row = yy * w
        for xx in range(px - rad, px + rad + 1):
            if 0 <= xx < w and gray[row + xx] > v:
                gray[row + xx] = v


def _smile_gel():
    """微笑胶的源图：背景 200 + 顶边线（y = 0.80）+ 每道底边线 + t = 0.45 的斜带。

    带和底边都按**测试自己**的 P 映射画：这样源图里的带就是「沿胶面同一个迁移进度」的
    等 t 曲线，拉直后四道必须落在同一行上 —— 与实现无关的独立构造。
    """
    gray = bytearray(b"\xc8") * (SMILE_W * SMILE_H)
    lanes = [{"left_points": SMILE_SEPS[i], "right_points": SMILE_SEPS[i + 1]}
             for i in range(len(SMILE_SEPS) - 1)]
    step = 0.5 / SMILE_PPC
    # 顶边：所有分隔线首锚点都在 y = 0.80，画成一条横线（拉直后应压在第一行 body 上）
    x = 0.20
    while x <= 6.20:
        _splat(gray, SMILE_W, SMILE_H, x, 0.80, 90.0, SMILE_PPC)
        x += step
    for lane in lanes:
        # 底边：本道左右末锚点的连线（下垂道是一段斜线，拉直后应压在最后一行上）
        a = lane["left_points"][-1]
        b = lane["right_points"][-1]
        m = max(2, int((abs(b[0] - a[0]) + abs(b[1] - a[1])) * 2.0 * SMILE_PPC))
        for k in range(m + 1):
            f = k / m
            _splat(gray, SMILE_W, SMILE_H, a[0] + f * (b[0] - a[0]),
                   a[1] + f * (b[1] - a[1]), 90.0, SMILE_PPC)
        # 斜带：沿 t = 0.45 的一串等 t 线，墨量按 t 的高斯剖面叠（跨带 σ_t = 0.015）
        for j in range(-60, 61):
            tt = SMILE_BAND_T + j * 0.0005
            ink = 150.0 * math.exp(-((tt - SMILE_BAND_T) ** 2) / (2.0 * 0.015 * 0.015))
            if ink < 2.0 or tt < 0.0 or tt > 1.0:
                continue
            m = max(2, int(2.0 * SMILE_PPC))
            for k in range(m + 1):
                px, py = _lane_point(lane, k / m, tt)
                _splat(gray, SMILE_W, SMILE_H, px, py, ink, SMILE_PPC, 0)
    return gray, lanes


def _sym_ink(x, y):
    """第 14 段的宽高斯带：20° 倾斜、沿带很宽（跨满泳道）、跨带很窄。"""
    dx, dy = x - 2.0, y - 2.6
    a = dx * math.cos(THETA) + dy * math.sin(THETA)
    b = -dx * math.sin(THETA) + dy * math.cos(THETA)
    return AMP * math.exp(-(a * a / (2.0 * 1.2 * 1.2) + b * b / (2.0 * 0.12 * 0.12)))


def _sym_gel():
    """对称道整张胶的灰度：200 − _sym_ink。"""
    g = bytearray(W * H)
    for py in range(H):
        y = (py + 0.5) / PPC
        row = py * W
        for px in range(W):
            v = 200.0 - _sym_ink((px + 0.5) / PPC, y)
            g[row + px] = 0 if v < 0.0 else (255 if v > 255.0 else int(round(v)))
    return g


def _ref_sym_mass(lane, nu=120, nt=800):
    """(1/W)·∬_Ω _sym_ink dA：测试自己的 (u, t) 细网格 + 四角叉积，独立于 warp 的实现。"""
    left = [_polyline_point(lane["left_points"], j / nt) for j in range(nt + 1)]
    right = [_polyline_point(lane["right_points"], j / nt) for j in range(nt + 1)]
    total = 0.0
    for j in range(nt):
        (a0x, a0y), (a1x, a1y) = left[j], left[j + 1]
        (b0x, b0y), (b1x, b1y) = right[j], right[j + 1]
        for i in range(nu):
            u0, u1 = i / nu, (i + 1) / nu
            p00 = (a0x + u0 * (b0x - a0x), a0y + u0 * (b0y - a0y))
            p10 = (a0x + u1 * (b0x - a0x), a0y + u1 * (b0y - a0y))
            p11 = (a1x + u1 * (b1x - a1x), a1y + u1 * (b1y - a1y))
            p01 = (a1x + u0 * (b1x - a1x), a1y + u0 * (b1y - a1y))
            d1 = (p11[0] - p00[0], p11[1] - p00[1])
            d2 = (p10[0] - p01[0], p10[1] - p01[1])
            total += _sym_ink((p00[0] + p11[0]) / 2.0, (p00[1] + p11[1]) / 2.0) * 0.5 * abs(
                d1[0] * d2[1] - d1[1] * d2[0])
    return total / warp.lane_width_cm(lane)


# ---------------------------------------------------------------- 目标行拉直（nonuniform）的测试辅助

TARGETS3 = [0.15, 2.35, 5.24]          # 非等距目标行（cm）：第 1 片被压、第 2 片被拉


def _tr_seps(k, nlanes=3, amp=0.06, lane_w=1.0, x0=1.0, ys=None, phase=0.9):
    """合成 n+1 条分隔线：x 按道等距 + 轻微蛇形，锚点 y 逐行相同（K 个）。"""
    if ys is None:
        ys = [0.55 + (4.30 - 0.55) * j / float(k - 1) for j in range(k)]
    seps = []
    for i in range(nlanes + 1):
        bx = x0 + i * lane_w
        pts = []
        for j in range(k):
            x = bx + (amp * math.sin(phase * i + 0.7 * j) if 0 < i < nlanes else 0.0)
            pts.append([x, ys[j]])
        seps.append(pts)
    return seps


def _tr_lanes(seps):
    """分隔线 → 泳道（相邻道共用分隔线）。"""
    return [{"left_points": seps[i], "right_points": seps[i + 1], "trimmed": False}
            for i in range(len(seps) - 1)]


def _tr_model(seps, targets, gel_w=6.0, gel_h=5.0, mapping=None):
    """最小 model（figure.trans_meta / gel_plan 只读这些字段）。"""
    return {"gel": {"width_cm": gel_w, "height_cm": gel_h},
            "lanes": _tr_lanes(seps),
            "meta": {"lane_mapping": mapping} if mapping is not None else {}}


def _shared_pairs(plan):
    """→ [(key, [cell…])]：同一把共享边被两片引用（片数 ≥ 2 的键）。"""
    out = {}
    for cell in plan["cells"]:
        for e, _b in cell["edges"]:
            out.setdefault(e.key, []).append(cell)
    return [(k, v) for k, v in out.items() if len(v) >= 2]


def _band_gray(theta_y, sigma, amp=120.0, ppc=PPC, w=W, h=H):
    """水平高斯带（只有 y 方向变化）的灰度胶面：200 − ink(y)。"""
    g = bytearray(w * h)
    for py in range(h):
        y = (py + 0.5) / ppc
        v = 200.0 - amp * math.exp(-((y - theta_y) ** 2) / (2.0 * sigma * sigma))
        v = 0 if v < 0.0 else (255 if v > 255.0 else int(round(v)))
        row = py * w
        for px in range(w):
            g[row + px] = v
    return g


def _target_rows_tests():
    ok = 0

    # 16) 目标行计划的基本几何：K=3 非等距目标行、3 道；四角精确落到源四边形角点（位相同）、
    #     每片的 y 区间就是 [y_j, y_{j+1})、锚点按**序号**配对（左右源 y 可以不同）、
    #     输出高与 lane_mapping.check_output_grid 的判定一致、道列边界含头不含尾。
    from epcraft.gel import lane_mapping as lm
    seps = _tr_seps(3)
    plan = warp.target_rows_plan(seps, TARGETS3, PPC, gel_width_cm=GEL_W_CM)
    out_h, ppc_y = lm.check_output_grid(TARGETS3, PPC)
    assert plan["out_h_px"] == out_h and abs(plan["ppc_y"] - ppc_y) <= 1e-15
    assert plan["y_top"] == TARGETS3[0] and plan["y_bot"] == TARGETS3[-1]
    assert plan["h_out_cm"] == TARGETS3[-1]
    assert plan["out_w_px"] == int(round(plan["w_out_cm"] * PPC))
    assert abs(plan["ppc_x"] - plan["out_w_px"] / plan["w_out_cm"]) <= 1e-15
    assert plan["cap"] is True                       # 0.15 cm 的帽区
    assert len(plan["cells"]) == 3 * 3               # 3 道 ×（帽区 + 2 片）
    for lane in plan["lanes"]:
        assert lane["px0"] < lane["px1"] and lane["px1"] <= plan["out_w_px"]
        for cell in lane["cells"]:
            q00, q10, q11, q01 = cell["quad"]
            assert warp.plan_point(cell, 0.0, 0.0) == q00
            assert warp.plan_point(cell, 1.0, 0.0) == q10
            assert warp.plan_point(cell, 1.0, 1.0) == q11
            assert warp.plan_point(cell, 0.0, 1.0) == q01
            assert q00[1] <= q01[1]                  # 源 y 向下增大（不许翻）
        # 片在目标 y 上连续铺满 [0, y_bot]，每片就是一行一段
        assert lane["cells"][0]["y0"] == 0.0
        assert lane["cells"][-1]["y1"] == TARGETS3[-1]
        for a, b in zip(lane["cells"], lane["cells"][1:]):
            assert a["y1"] == b["y0"]
    for i in range(3):
        left = seps[i]
        right = seps[i + 1]
        for k in range(1, 3):
            cell = [c for c in plan["lanes"][i]["cells"]
                    if c["kind"] == "body" and c["slice"] == k][0]
            # 按序号配对：第 k 片的下边 = 两侧第 k−1 个锚点，上边 = 两侧第 k 个锚点
            assert warp.plan_point(cell, 0.0, 0.0) == (left[k - 1][0], left[k - 1][1])
            assert warp.plan_point(cell, 1.0, 0.0) == (right[k - 1][0], right[k - 1][1])
            assert warp.plan_point(cell, 0.0, 1.0) == (left[k][0], left[k][1])
            assert cell["y0"] == TARGETS3[k - 1] and cell["y1"] == TARGETS3[k]
    ok += 1

    # 17) 共享边逐点**位相同**（不是「接近」）：同一条目标边被两片引用时，两片给出的点完全相等；
    #     离边 ε 的片内点与边点的差是 O(ε)（连续，不留缝）；底片在 v = 1 落到底行。
    live = 0
    slots = ((0.0, 0.0), (0.0, 1.0), (0.0, 0.0), (1.0, 0.0))   # 边序号 → (u, v) 的走向
    for key, cells in _shared_pairs(plan):
        for s in (0.0, 0.125, 0.5, 0.75, 1.0):
            pts = []
            for cell in cells:
                idx = [i for i, (e, _b) in enumerate(cell["edges"]) if e.key == key][0]
                du, dv = slots[idx]
                uv = (s, dv) if idx < 2 else (du, s)
                pts.append(warp.plan_point(cell, uv[0], uv[1]))
            assert pts[0] == pts[1], (key, pts)
        if any(e.live for e, _b in cells[0]["edges"] if e.key == key):
            live += 1
    assert live >= 3, live                            # 这条几何确实触发了活校正边
    cell = plan["lanes"][0]["cells"][-1]              # body 最后一片
    for u in (0.1, 0.5, 0.9):
        pe = warp.plan_point(cell, u, 1.0)
        pin = warp.plan_point(cell, u, 1.0 - 1e-9)
        assert abs(pin[0] - pe[0]) + abs(pin[1] - pe[1]) < 1e-5
    assert warp.plan_point(cell, 0.5, 1.0)[1] is not None
    ok += 1

    # 18) 帽区与 Y_top = 0：帽区存在时 [0, y_top) 是独立一片、上边源 y 精确为 0（首段外推 + clamp）；
    #     第一个目标高度 = 0 时没有帽区，第一片的 v = 0 就是图顶（第一个源锚点贴图顶）。
    cap_cells = [c for c in plan["cells"] if c["kind"] == "cap"]
    assert len(cap_cells) == 3
    for cell in cap_cells:
        assert cell["y0"] == 0.0 and cell["y1"] == TARGETS3[0]
        assert warp.plan_point(cell, 0.0, 0.0)[1] == 0.0
        assert warp.plan_point(cell, 1.0, 0.0)[1] == 0.0
        # 源 x 在 [0, gel_width] 内（外推点被 clamp 到胶面里）
        for u in (0.0, 1.0):
            assert 0.0 <= warp.plan_point(cell, u, 0.0)[0] <= GEL_W_CM
    flat = warp.target_rows_plan(seps, [0.0, 2.35, 5.24], PPC, gel_width_cm=GEL_W_CM)
    assert flat["cap"] is False
    assert all(c["kind"] != "cap" for c in flat["cells"])
    assert warp.plan_rows(flat)[0] == 0
    first = flat["lanes"][0]["cells"][0]
    assert first["y0"] == 0.0
    assert warp.plan_point(first, 0.5, 0.0)[1] == seps[0][0][1]     # 第一个源锚点贴图顶
    ok += 1

    # 19) 定向证书：15 道 / 16 条分隔线的真实感几何，K = 5 与 K = 6 都逐片证明正定向；
    #     det_min 是**下界**（不超过任何采样值），不是随手给个大数；强行改一条边的 β
    #     让映射折叠时，拒绝消息点名该片与共享边；深度不足时按 spec 拒绝（不猜）。
    for k, targets in ((5, [0.15, 1.35, 2.70, 4.03, 5.2423]),
                       (6, [0.15, 1.10, 2.19, 3.19, 4.20, 5.2423])):
        s15 = _tr_seps(k, nlanes=15, amp=0.05, lane_w=0.80, x0=0.30,
                       ys=[0.40 + 4.5 * j / float(k - 1) for j in range(k)])
        p15 = warp.target_rows_plan(s15, targets, 300.0, gel_width_cm=12.0)
        rep = warp.plan_certify(p15)
        assert rep["ok"] is True, (k, rep)
        assert rep["det_min"] > 0.0
        assert len(rep["cells"]) == 15 * k
        for cell in p15["cells"]:
            sampled = [warp.plan_det(cell, (i + 0.5) / 7.0, (j + 0.5) / 7.0)
                       for i in range(7) for j in range(7)]
            r = [q for q in rep["cells"] if q["label"] == cell["label"]][0]
            assert min(sampled) > 0.0, cell["label"]
            # 证书下界必须**不超过**任何采样值（否则它就不是下界）；主体片还应贴得够近
            assert r["det_min"] <= min(sampled) + 1e-12, (r["det_min"], min(sampled))
            if cell["kind"] == "body":
                assert r["det_min"] >= 0.05 * min(sampled), (r["det_min"], min(sampled))
        # 单独一片细分到 min_depth = 4 时，下界收紧到真实最小值的 90% 以上
        cell = p15["lanes"][3]["cells"][2]
        tight = warp._certify_cell(cell, min_depth=4)
        fine = min(warp.plan_det(cell, (i + 0.5) / 41.0, (j + 0.5) / 41.0)
                   for i in range(41) for j in range(41))
        assert tight["det_min"] >= 0.9 * fine, (tight["det_min"], fine)
    #     强行让某条边使用一个离谱的公共参数化 → 校正项把映射拧过 0
    bad = warp.target_rows_plan(_tr_seps(3), TARGETS3, PPC, gel_width_cm=GEL_W_CM)
    victim = [c for c in bad["cells"] if c["kind"] == "cap"][0]
    edge = victim["edges"][2][0]
    edge.live = True
    edge.beta_c = 200.0                                # 校正项的量级远超声明的片厚 → 必然拧坏
    msg = _raises(lambda: warp.plan_certify(bad, raise_on_error=True), "定向")
    assert victim["label"] in msg and edge.label in msg, msg
    assert "折叠" in msg or "无法证明" in msg, msg
    #     深度不足：真实感强弯曲几何在根区间的 det 区间跨 0，深度 0 时必须拒绝
    harsh = _tr_seps(5, amp=0.55)
    harsh_plan = warp.target_rows_plan(harsh, [0.15, 1.35, 2.70, 4.03, 5.2423], 120.0,
                                       gel_width_cm=GEL_W_CM)
    assert warp.plan_certify(harsh_plan)["ok"] is True
    msg = _raises(lambda: warp.plan_certify(harsh_plan, max_depth=0, raise_on_error=True), "定向")
    assert "无法证明" in msg, msg
    ok += 1

    # 20) 解析雅可比 = 数值差分（含活校正边，相对误差 < 1e-6）；「行剖面 × J」与源胶二维积分
    #     守恒（< 0.5%）：这条几何的片边界参数化不一致（有活边），正好是 spec 要的那一档。
    cell = [c for c in plan["cells"] if c["kind"] == "body" and c["slice"] == 2][0]
    assert any(e.live for e, _b in cell["edges"])
    for (u, v) in ((0.31, 0.42), (0.62, 0.18), (0.87, 0.73)):
        hh = 1e-6
        p_up, p_um = warp.plan_point(cell, u + hh, v), warp.plan_point(cell, u - hh, v)
        p_vp, p_vm = warp.plan_point(cell, u, v + hh), warp.plan_point(cell, u, v - hh)
        xu = (p_up[0] - p_um[0]) / (2 * hh)
        yu = (p_up[1] - p_um[1]) / (2 * hh)
        xv = (p_vp[0] - p_vm[0]) / (2 * hh)
        yv = (p_vp[1] - p_vm[1]) / (2 * hh)
        num = xu * yv - xv * yu
        ana = warp.plan_det(cell, u, v)
        assert abs(ana - num) <= 1e-6 * abs(num), (ana, num)
    yc, sigma, amp = 2.05, 0.12, 120.0
    gray = _band_gray(yc, sigma, amp)
    out_w, out_h, rgba = warp.rectify_plan_rgb(_rgb_of(gray, W, H), W, H, PPC, plan)
    ppc_x, ppc_y = plan["ppc_x"], plan["ppc_y"]
    acc = 0.0
    for lane in plan["lanes"]:
        iy0, _ = warp.plan_rows(plan)
        js = warp.plan_area_factors(plan, plan["lanes"].index(lane) + 1)
        for iy in range(iy0, out_h):
            ink_sum = 0.0
            n = lane["px1"] - lane["px0"]
            for ix in range(lane["px0"], lane["px1"]):
                o = (iy * out_w + ix) * 4
                ink_sum += 200.0 - rgba[o]
            acc += (ink_sum / n) * js[iy - iy0] * (1.0 / ppc_y)
    ref = amp * sigma * math.sqrt(2.0 * math.pi) * plan["w_out_cm"]
    rel = abs(acc - ref) / ref
    MASS_REPORT["target_rows"] = {"computed": acc, "reference": ref, "rel": rel}
    assert rel < 0.005, MASS_REPORT["target_rows"]
    ok += 1

    # 21) 渲染：恒等灰度场 → 出图仍是同一个常数（接缝处没有白缝 / 没有透明像素 / 没有错位采样）；
    #     已知源 y 的带落在目标行上（误差 ≤ 1 输出 px）；底行一直铺到图底。
    flat_gray = bytearray([128] * (W * H))
    out_w, out_h, rgba = warp.rectify_plan_rgb(_rgb_of(flat_gray, W, H), W, H, PPC, plan)
    alphas = rgba[3::4]
    assert min(alphas) == 255 and max(alphas) == 255
    reds = rgba[0::4]
    assert min(reds) >= 127 and max(reds) <= 129, (min(reds), max(reds))
    # 源胶上画在第 2 个**源锚点行**（y = 2.45）的带，必须落到目标第 2 行（y = 2.35）上
    band = _band_gray(seps[0][1][1], 0.10, 120.0)
    out_w, out_h, rgba = warp.rectify_plan_rgb(_rgb_of(band, W, H), W, H, PPC, plan)
    for lane in plan["lanes"]:
        best, best_row = 1e9, 0
        for iy in range(out_h):
            v = 0.0
            n = lane["px1"] - lane["px0"]
            for ix in range(lane["px0"], lane["px1"]):
                v += rgba[(iy * out_w + ix) * 4]
            if v / n < best:
                best, best_row = v / n, iy
        err_cm = abs((best_row + 0.5) / plan["ppc_y"] - TARGETS3[1])
        assert err_cm <= 1.0 / plan["ppc_y"] + 1e-9, (best_row, err_cm)
    for ix in range(out_w):
        assert rgba[((out_h - 1) * out_w + ix) * 4 + 3] == 255
    ok += 1

    # 22) 新模式接进 Figure：trans_meta 用目标行定上下界、全部道都算 warped；gel_plan 与
    #     check_output_grid 同一张网格；出图横纵比例各算各的（image_scale_y），node 写进 xf[3]；
    #     旧工程（没有 lane_mapping）仍走原口径 —— 字节路径不变。
    from epcraft.figure import figure as fig
    from epcraft.vc import file as vc_file
    model = _tr_model(seps, TARGETS3, mapping={"mode": "target_rows", "anchor_count": 3,
                                               "target_y_cm": TARGETS3})
    y_top, y_bot, x_ints, w_out, h_out, warped = fig.trans_meta(model)
    assert (y_top, y_bot, h_out) == (TARGETS3[0], TARGETS3[-1], TARGETS3[-1])
    assert warped == [1, 2, 3] and abs(w_out - sum(b - a for a, b in x_ints)) <= 1e-12
    gp = fig.gel_plan(model, PPC)
    assert gp["out_h_px"] == lm.check_output_grid(TARGETS3, PPC)[0]
    assert gp["ppc_y"] == gp["out_h_px"] / TARGETS3[-1]
    s_t, s_t_y = fig.gel_image_scale({"out_size_cm": (gp["w_out_cm"], gp["h_out_cm"]),
                                      "px": (gp["out_w_px"], gp["out_h_px"]),
                                      "target_rows": True})
    assert s_t_y is not None
    assert abs(gp["out_h_px"] * s_t_y - gp["h_out_cm"] * fig.PT) <= 1e-9
    assert abs(gp["out_w_px"] * s_t - gp["w_out_cm"] * fig.PT) <= 1e-9
    assert fig.gel_image_scale({"out_size_cm": (3.0, 4.0), "px": (300, 400)})[1] is None
    assert fig.gel_image_scale({"out_size_cm": (3.0, 4.0), "px": (300, 399),
                                "target_rows": True})[1] is not None
    png4 = warp.rgba_to_png(bytes([200] * (4 * 4 * 4)), 4, 4)
    doc = vc_file.new_doc("t")
    key, pw, ph = vc_file.add_image(doc, png4)
    grp = fig.node(doc, {"kind": "clip", "name": "gel seg 1", "key": key, "px": (pw, ph),
                         "rect": (0.0, 0.0, 40.0, 40.0), "image": (0.0, 0.0, 1.0),
                         "image_scale_y": 1.25})
    img = [c for c in grp["kind"]["children"] if c["kind"]["type"] == "image"][0]
    assert img["kind"]["xf"][3] == 1.25 and img["kind"]["xf"][0] == 1.0
    grp2 = fig.node(doc, {"kind": "clip", "name": "gel seg 2", "key": key, "px": (pw, ph),
                          "rect": (0.0, 0.0, 40.0, 40.0), "image": (0.0, 0.0, 1.0)})
    img2 = [c for c in grp2["kind"]["children"] if c["kind"]["type"] == "image"][0]
    assert img2["kind"]["xf"][3] == 1.0                    # 旧规格：等比，不写第三个字段
    #     旧工程：没有 lane_mapping → trans_meta 仍按源锚点中位数，warped 按 is_warped
    legacy = _tr_model(seps, TARGETS3, mapping=None)
    ly_top, ly_bot, _xi, _wo, _ho, lwarped = fig.trans_meta(legacy)
    ls = warp.separators_of(legacy["lanes"])
    assert (ly_top, ly_bot) == warp.global_span(ls)
    assert lwarped == [i for i, ln in enumerate(legacy["lanes"], 1) if warp.is_warped(ln)]
    assert fig.gel_plan(legacy, PPC) is None
    #     旧字节路径：rectify_gel 对旧模型 == 直接调 rectify_gel_rgb（逐字节相同）
    gw, gh = 60, 50
    gray_small = bytearray([180] * (gw * gh))
    small_png = warp.rgba_to_png(bytes(bytearray([180, 180, 180, 255]) * (gw * gh)), gw, gh)
    legacy_model = {"gel": {"width_cm": gw / PPC, "height_cm": gh / PPC},
                    "lanes": [{"left_points": [[0.2, 0.3], [0.2, 1.0]],
                               "right_points": [[0.8, 0.3], [0.8, 1.0]], "trimmed": False}],
                    "meta": {}}
    png_a, size_a, key_a = fig.rectify_gel(small_png, legacy_model)
    ww, hh, rgb_small = 0, 0, b""
    import epcraft.gel.profiles as prof
    ww, hh, rgb_small = prof.gel_rgb(small_png)
    ow, oh, rgba_direct = warp.rectify_gel_rgb(rgb_small, ww, hh, ww / float(
        legacy_model["gel"]["width_cm"]), legacy_model["lanes"], ww / float(
        legacy_model["gel"]["width_cm"]), float(legacy_model["gel"]["height_cm"]))
    assert size_a == (ow, oh) and png_a == warp.rgba_to_png(rgba_direct, ow, oh)
    assert key_a == vc_file.blob_key(png_a)
    ok += 1

    # 23) 剖面 / Jacobian 与分析栅格对齐（ep-7mo.4）：按**解码出来的**拉直图宽高重建计划，
    #     ppc_x / ppc_y / 每道像素列 / 每片行区间与 Figure 出图逐项相同；analyze 只建一次计划，
    #     目标行模式下三道全部 warped，面积因子就是 plan_area_factors；marker 直采同一剖面；
    #     检峰边距吃光窗口时报告补原因（且样品道没有带）。
    from epcraft.gel import marker_redetect as mred
    amodel = _tr_model(seps, TARGETS3, mapping={"mode": "target_rows", "anchor_count": 3,
                                                "target_y_cm": TARGETS3})
    amodel.update({"marker_lane": 1,
                   "bands": [{"y_cm": 0.40, "mw": 250.0}, {"y_cm": 4.60, "mw": 20.0}]})
    gray_a = bytearray([220]) * (W * H)
    for py in range(H):
        if abs((py + 0.5) / PPC - 2.45) <= 0.06:            # 源胶面上的横带
            gray_a[py * W:(py + 1) * W] = bytes([40]) * W
    for k in range(3):                                       # 每道中心一条竖线，列采样错位就会看出来
        cx = 1.5 + k
        for px in range(W):
            if abs((px + 0.5) / PPC - cx) <= 0.03:
                for py in range(H):
                    gray_a[py * W + px] = 50
    rgba_a = bytearray(W * H * 4)
    for i, v in enumerate(gray_a):
        rgba_a[4 * i:4 * i + 4] = bytes((v, v, v, 255))
    src_png = warp.rgba_to_png(bytes(rgba_a), W, H)
    t_png, (tw, th), _tk = fig.rectify_gel(src_png, amodel)
    gp = fig.gel_plan(amodel, PPC)
    assert (tw, th) == (gp["out_w_px"], gp["out_h_px"])
    tp = prof.transformed_plan(amodel, tw, th)               # 解码宽高重建，不是按标称反推
    for key in ("out_w_px", "out_h_px", "ppc_x", "ppc_y", "y_top", "y_bot",
                "h_out_cm", "w_out_cm", "x_intervals"):
        assert tp[key] == gp[key], (key, tp[key], gp[key])
    for la, lb in zip(tp["lanes"], gp["lanes"]):
        assert (la["x0"], la["x1"], la["px0"], la["px1"]) == (lb["x0"], lb["x1"], lb["px0"], lb["px1"])
        assert [(c["y0"], c["y1"], c["h"]) for c in la["cells"]] == \
               [(c["y0"], c["y1"], c["h"]) for c in lb["cells"]]
    #     analyze：全部道 warped（K=2/3 都一样），面积因子逐行 == 计划自己算的
    rep = prof.analyze(amodel, src_png, ["M", "1", "2"], transformed_png=t_png)
    assert len(rep["lanes"]) == 3
    iy0, out_h = warp.plan_rows(tp)
    for ld in rep["lanes"]:
        assert ld["warped"] is True, ld["lane"]
        assert (ld["top_cm"], ld["bottom_cm"]) == (TARGETS3[0], TARGETS3[-1])
        hs = ld["profile"]["y_cm"]
        assert len(hs) == out_h - iy0, (ld["lane"], len(hs), out_h - iy0)
        assert abs(hs[0] - (iy0 + 0.5) / tp["ppc_y"]) < 5e-5
        assert abs(hs[-1] - (out_h - 0.5) / tp["ppc_y"]) < 5e-5
        want_af = [round(v, 6) for v in warp.plan_area_factors(tp, ld["lane"])]
        assert ld["profile"]["area_factor"] == want_af, ld["lane"]
    #     采样列 / 行中心就是计划里的 [px0, px1) 与 (iy + 0.5)/ppc_y
    wt_a, ht_a, gt_a = prof.gel_gray(t_png)
    for lane_no in (1, 2, 3):
        li = tp["lanes"][lane_no - 1]
        ys_a, gs_a, ppc_y_a, yt_a, yb_a, ncols_a = prof.transformed_lane_profile(t_png, amodel, lane_no)
        assert (yt_a, yb_a, ppc_y_a) == (tp["y_top"], tp["y_bot"], tp["ppc_y"])
        assert ncols_a == li["px1"] - li["px0"]
        step = 1 if lane_no == 2 else 7                     # 第 2 道逐行验，其余抽样
        for j in range(0, len(ys_a), step):
            assert abs(ys_a[j] - (iy0 + j + 0.5) / tp["ppc_y"]) < 1e-12
            row = (iy0 + j) * wt_a
            want = sum(gt_a[row + x] for x in range(li["px0"], li["px1"])) / float(ncols_a)
            assert abs(gs_a[j] - want) < 1e-12, (lane_no, j)
    #     marker 直采也走同一张计划（不需要 analyze 传 plan）
    ys_m, gs_m, (mw_, mh_, mppc), _note = mred.profile(amodel, src_png, 1, transformed_png=t_png)
    ys_p, gs_p, ppc_p, _t, _b, _nc = prof.transformed_lane_profile(t_png, amodel, 1)
    assert (mw_, mh_) == (tw, th) and mppc == tp["ppc_y"]
    assert ys_m == ys_p and gs_m == gs_p
    #     边距（20 + 20 cm）吃光 5.09 cm 的窗口：样品道不叫峰，并写明原因
    rep2 = prof.analyze(amodel, src_png, ["M", "1", "2"], transformed_png=t_png,
                        top_margin_cm=20.0, bottom_margin_cm=20.0)
    for ld in rep2["lanes"]:
        if ld["marker"]:
            continue
        assert ld["bands"] == [], (ld["lane"], ld["bands"])
        assert any(("泳道 %d" % ld["lane"]) in n and "吃光" in n for n in rep2["notes"]), rep2["notes"]
    #     K=2 也只有帽区 + 一个 body 片：同样整道 warped、面积因子按计划
    k2_targets = [0.30, 4.60]
    amodel2 = _tr_model(_tr_seps(2), k2_targets,
                        mapping={"mode": "target_rows", "anchor_count": 2,
                                 "target_y_cm": k2_targets})
    amodel2.update({"marker_lane": 1,
                    "bands": [{"y_cm": 0.40, "mw": 250.0}, {"y_cm": 4.60, "mw": 20.0}]})
    t2_png, (tw2, th2), _tk2 = fig.rectify_gel(src_png, amodel2)
    tp2 = prof.transformed_plan(amodel2, tw2, th2)
    assert tp2["anchor_count"] == 2 and len(tp2["lanes"][0]["cells"]) == 2
    rep3 = prof.analyze(amodel2, src_png, ["M", "1", "2"], transformed_png=t2_png)
    for ld in rep3["lanes"]:
        assert ld["warped"] is True, ld["lane"]
        assert ld["profile"]["area_factor"] == \
               [round(v, 6) for v in warp.plan_area_factors(tp2, ld["lane"])], ld["lane"]
    ok += 1

    return ok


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

    # 9) homography：单位正方形四角精确落到 q00/q10/q11/q01（< 1e-12 cm）；边中点落在对应
    #    边的直线上；中心在四边形内部。换一组角点再验一次（不是只对某一种形状成立）。
    quad = ((0.30, 0.40), (2.10, 0.55), (2.45, 3.60), (0.05, 3.30))
    hq = warp.homography(quad)
    assert len(hq) == 8
    for (u, v), want in zip(((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)), quad):
        got = _map_h(hq, u, v)
        assert _near(got, want, 1e-12), (u, v, got, want)
    for (u, v), (pa, pb) in (((0.5, 0.0), (quad[0], quad[1])),
                             ((1.0, 0.5), (quad[1], quad[2])),
                             ((0.5, 1.0), (quad[2], quad[3])),
                             ((0.0, 0.5), (quad[3], quad[0]))):
        mx, my = _map_h(hq, u, v)
        assert abs((pb[0] - pa[0]) * (my - pa[1]) - (pb[1] - pa[1]) * (mx - pa[0])) < 1e-12, (u, v)
    cx, cy = _map_h(hq, 0.5, 0.5)
    assert min(p[0] for p in quad) < cx < max(p[0] for p in quad), cx
    assert min(p[1] for p in quad) < cy < max(p[1] for p in quad), cy
    #    平行四边形（含剪切）：|Σ| = 0 → 仿射分支，h20 = h21 = 0（精确 0.0，不是 1e-17 的近似）
    para = ((1.0, 0.5), (3.0, 0.5), (3.4, 4.5), (1.4, 4.5))
    hp = warp.homography(para)
    assert hp[6] == 0.0 and hp[7] == 0.0, hp
    for (u, v), want in zip(((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)), para):
        assert _near(_map_h(hp, u, v), want, 1e-12), (u, v)
    _raises(lambda: warp.homography(((0.0, 0.0), (1.0, 0.0), (1.0, 1.0))), "4 个")
    ok += 1

    # 10) 矩形 / 剪切平行四边形：lane_quads 只切一格、h20 == h21 == 0，lane_area_factors
    #     每一行 abs(J − 1) ≤ 1e-9（目标条带与源四边形面积相等，w ≡ 1）。
    quads = warp.lane_quads(RECT_LANE, 0.5, 4.5)
    assert len(quads) == 2, len(quads)                 # 顶部帽区（0..0.5）+ 1 个 body
    assert quads[0][1] == (0.0, 2.0, 0.0, 0.5), quads[0][1]
    src, tgt = quads[1]
    assert tgt == (0.0, 2.0, 0.5, 4.5), tgt
    hr = warp.homography(src)
    assert hr[6] == 0.0 and hr[7] == 0.0, hr
    rect_js = warp.lane_area_factors(RECT_LANE, 0.5, 4.5, 25.0, 16)
    assert len(rect_js) > 90, len(rect_js)
    assert all(abs(j - 1.0) <= 1e-9 for j in rect_js), (min(rect_js), max(rect_js))
    #    两侧同斜率斜边（剪切平行四边形）：仍然仿射、面积不变 → J ≡ 1
    shear = {"left_points": [[1.0, 0.5], [1.4, 4.5]],
             "right_points": [[3.0, 0.5], [3.4, 4.5]]}
    sq = warp.lane_quads(shear, 0.5, 4.5)
    assert len(sq) == 2, len(sq)                       # 帽区 + 1 个 body
    hs = warp.homography(sq[1][0])
    assert hs[6] == 0.0 and hs[7] == 0.0, hs
    shear_js = warp.lane_area_factors(shear, 0.5, 4.5, 20.0, 8)
    assert all(abs(j - 1.0) <= 1e-9 for j in shear_js), (min(shear_js), max(shear_js))
    ok += 1

    # 11) 左右锚点数不等（左 4 / 右 2）：station_union 收下所有归一化站位，并把右边界缺的
    #     站位插进来；相邻两道共享分隔线时，接缝在 lane_quads 上是同一条折线（C0 < 1e-9），
    #     rectify_gel_rgb 渲染出来的接缝两侧也没有缝 / 台阶。
    ua_left = [[0.90, 0.50], [1.15, 1.55], [1.00, 3.05], [1.10, 4.50]]
    ua_right = [[2.70, 0.50], [2.60, 4.50]]
    assert len(ua_left) == 4 and len(ua_right) == 2
    want_ts = [0.0, (1.55 - 0.50) / 4.0, (3.05 - 0.50) / 4.0, 1.0]
    assert _near(warp.anchor_stations(ua_left), want_ts, 1e-15), warp.anchor_stations(ua_left)
    assert _near(warp.anchor_stations(ua_right), [0.0, 1.0], 1e-15)
    uni = warp.station_union(ua_left, ua_right)
    assert _near(uni, want_ts, 1e-15), uni          # 右侧 2 点：左侧三个站位一个不少
    assert _near(warp.station_union(ua_right, ua_left), want_ts, 1e-15)   # 顺序无关
    #    两侧锚点数不同也切成同样的格数：左 4 锚点 → 3 个 body 小四边形
    ua_quads = warp.lane_quads({"left_points": ua_left, "right_points": ua_right}, 0.5, 4.5)
    assert len(ua_quads) == 4, len(ua_quads)           # 帽区 + 3 个 body

    #    相邻两道共用同一条分隔线：接缝在两道里必须是**同一条折线**，共享锚点站位上逐点相同。
    #    接缝做成竖直直线（x = 1.90），便于在像素上直接验证；中间锚点 y = 2.60 让两道的
    #    站位并集都含 t = 0.5（真正的三处共享顶点，不是只有首末两点）。
    c0_seps = [
        [[0.40, 0.80], [0.60, 2.60], [0.50, 4.40]],
        [[1.90, 0.80], [1.90, 2.60], [1.90, 4.40]],
        [[3.20, 0.80], [3.25, 1.60], [3.30, 4.40]],
    ]
    c0_lanes = [{"left_points": c0_seps[0], "right_points": c0_seps[1]},
                {"left_points": c0_seps[1], "right_points": c0_seps[2]}]
    c0_top, c0_bot = warp.global_span(c0_seps)
    assert abs(c0_top - 0.80) < 1e-12 and abs(c0_bot - 4.40) < 1e-12, (c0_top, c0_bot)
    qa = warp.lane_quads(c0_lanes[0], c0_top, c0_bot)
    qb = warp.lane_quads(c0_lanes[1], c0_top, c0_bot)
    assert len(qa) == 3 and len(qb) == 4, (len(qa), len(qb))     # 帽区 + 2 / 3 格
    c0_report = {"max_vertex": 0.0, "max_line": 0.0}
    for t in (0.0, 0.5, 1.0):                                   # 两道共享的锚点站位
        y = c0_top + t * (c0_bot - c0_top)
        pa = _seam_point(qa, True, y)
        pb = _seam_point(qb, False, y)
        want = _polyline_point(c0_seps[1], t)
        c0_report["max_vertex"] = max(c0_report["max_vertex"],
                                      max(abs(pa[0] - pb[0]), abs(pa[1] - pb[1]),
                                          abs(pa[0] - want[0]), abs(pa[1] - want[1])))
    #    任意目标 y 上两道都落在同一条接缝线上：竖直分界线 → 源点 x 必须都是 1.90
    #    （沿线方向的透视参数化逐格不同，是 spec §2.4 逐格单应的固有性质，接缝曲线本身不分叉）
    for f in (0.01, 0.2, 0.37, 0.63, 0.9, 0.99):
        y = c0_top + f * (c0_bot - c0_top)
        pa = _seam_point(qa, True, y)
        pb = _seam_point(qb, False, y)
        c0_report["max_line"] = max(c0_report["max_line"],
                                    abs(pa[0] - 1.90), abs(pb[0] - 1.90))
        assert c0_top - 1e-9 <= pa[1] <= c0_bot + 1e-9, (f, pa)
        assert c0_top - 1e-9 <= pb[1] <= c0_bot + 1e-9, (f, pb)
    assert c0_report["max_vertex"] < 1e-9, c0_report
    assert c0_report["max_line"] < 1e-9, c0_report

    #    渲染路径：源图上画一条压着接缝的竖直暗线（x = 1.90），拉直后接缝两侧的那两列
    #    必须都压在这条线上（没有白缝、没有错位），而离接缝两像素外仍是背景。
    c0_w_cm, c0_h_cm = 4.0, 5.0
    c0_ppc = 40.0
    c0_w, c0_h = int(round(c0_w_cm * c0_ppc)), int(round(c0_h_cm * c0_ppc))
    c0_gray = bytearray(b"\xc8") * (c0_w * c0_h)
    for py in range(c0_h):
        for dx in (-1, 0, 1):
            px = int(round(1.90 * c0_ppc - 0.5)) + dx
            if 0 <= px < c0_w:
                c0_gray[py * c0_w + px] = 30
    c0_ow, c0_oh, c0_rgba = warp.rectify_gel_rgb(_rgb_of(c0_gray, c0_w, c0_h), c0_w, c0_h,
                                                 c0_ppc, c0_lanes, c0_ppc)
    assert (c0_ow, c0_oh) == (112, 176), (c0_ow, c0_oh)     # 1.5 + 1.3 cm 宽、4.4 cm 高
    seam_px = int(round(1.5 * c0_ppc))
    assert min(c0_rgba[3::4]) == 255
    for iy in (10, 60, 140):
        o = (iy * c0_ow) * 4
        left_edge = c0_rgba[o + (seam_px - 1) * 4]
        right_edge = c0_rgba[o + seam_px * 4]
        far_left = c0_rgba[o + (seam_px - 4) * 4]
        far_right = c0_rgba[o + (seam_px + 3) * 4]
        assert left_edge < 120 and right_edge < 120, (iy, left_edge, right_edge)
        assert far_left > 180 and far_right > 180, (iy, far_left, far_right)
    ok += 1

    # 12) separators_of：n 道 → n+1 条共享分隔线（第 1 道左边 + 每道右边）；lane_x_intervals
    #     按道紧贴累加，总宽 = 各道顶边宽度之和。
    seps = warp.separators_of(c0_lanes)
    assert len(seps) == 3, len(seps)
    for got, want in zip(seps, c0_seps):
        assert len(got) == len(want), (got, want)
        for g, w in zip(got, want):
            assert _near(g, w, 1e-12), (g, w)
    xs = warp.lane_x_intervals(c0_lanes)
    assert _near(xs[0], (0.0, 1.5), 1e-12) and _near(xs[1], (1.5, 2.8), 1e-12), xs
    assert abs(xs[-1][1] - sum(abs(l["right_points"][0][0] - l["left_points"][0][0])
                               for l in c0_lanes)) < 1e-12
    one = warp.separators_of([c0_lanes[0]])
    assert len(one) == 2, len(one)
    ok += 1

    # 13) 微笑胶整胶拉直：左 1–3 道下垂弯曲、右道直；0 个透明像素、顶边平齐 y_top（帽区保留
    #     到 y = 0）、底边平齐 y_bot、同一条斜带在四道上对齐到 < 1 px。
    smile_gray, smile_lanes = _smile_gel()
    s_top, s_bot = warp.global_span(SMILE_SEPS)
    assert abs(s_top - 0.80) < 1e-12 and abs(s_bot - 4.40) < 1e-12, (s_top, s_bot)
    s_ow, s_oh, s_rgba = warp.rectify_gel_rgb(_rgb_of(smile_gray, SMILE_W, SMILE_H),
                                              SMILE_W, SMILE_H, SMILE_PPC,
                                              smile_lanes, SMILE_OUT_PPC)
    assert (s_ow, s_oh) == (232, 176), (s_ow, s_oh)       # 4 × 1.45 cm × 40 ppc、4.40 cm
    assert len(s_rgba) == s_ow * s_oh * 4
    assert min(s_rgba[3::4]) == 255, "拉直图出现了透明像素"
    #    帽区：y_top 之上（0..y_top）仍保留，第一行 body 正好在 y_top，最后一行在 y_bot 之内
    iy0 = int(math.ceil(s_top * SMILE_OUT_PPC - 0.5))
    assert iy0 == 32, iy0
    assert (s_oh - 0.5) / SMILE_OUT_PPC <= s_bot + 1e-12
    #    每道的像素列：按顶边宽度累加（1.45 cm → 58 px）
    cols = [0, 58, 116, 174, 232]
    want_row = s_top + SMILE_BAND_T * (s_bot - s_top)     # 2.42 cm
    want_px = want_row * SMILE_OUT_PPC - 0.5
    peaks = []
    for k in range(len(cols) - 1):
        best, best_v = -1, 1e9
        for iy in range(iy0, s_oh):
            o = iy * s_ow * 4
            acc = 0
            for ix in range(cols[k], cols[k + 1]):
                acc += s_rgba[o + ix * 4]
            m = acc / float(cols[k + 1] - cols[k])
            if m < best_v:
                best, best_v = iy, m
        peaks.append(best)
        assert abs(best - want_px) <= 1.0, (k + 1, best, want_px, best_v)
    assert max(peaks) - min(peaks) <= 1, peaks        # 四道上的斜带落在同一行
    #    顶 / 底对齐：第一条 body 行压在顶边线（y = 0.80）上，最后一行压在各道底边线上
    #    （下垂道的底边在源图里是斜的，拉直后仍落在同一行）。
    for k in range(len(cols) - 1):
        for iy in (iy0, s_oh - 1):
            o = iy * s_ow * 4
            acc = 0
            for ix in range(cols[k], cols[k + 1]):
                acc += s_rgba[o + ix * 4]
            assert acc / float(cols[k + 1] - cols[k]) < 140.0, (k + 1, iy)
    MASS_REPORT["smile"] = {"out": (s_ow, s_oh), "iy0": iy0, "peaks": peaks,
                            "want_px": want_px, "min_alpha": min(s_rgba[3::4])}
    ok += 1

    # 14) 质量守恒（新接口）：对称曲边道（每格 h20 == 0 → 逐行列平均 J 严格成立）+
    #     20° 倾斜宽高斯带；Σ ink_rect·J·dy 与源胶二维积分相差 < 0.5%。
    sym_top, sym_bot = warp.global_span([SYM_LEFT, SYM_RIGHT])
    sym_quads = warp.lane_quads(SYM_LANE, sym_top, sym_bot)
    assert len(sym_quads) == 4, len(sym_quads)          # 帽区 + 3 个 body
    assert sym_quads[0][1][2] == 0.0 and abs(sym_quads[0][1][3] - sym_top) < 1e-12
    for qsrc, _qtgt in sym_quads:
        assert warp.homography(qsrc)[6] == 0.0, warp.homography(qsrc)[6]   # h20 精确为 0
    sym_gray = _sym_gel()
    sym_ow, sym_oh, sym_rgba = warp.rectify_gel_rgb(_rgb_of(sym_gray, W, H), W, H, PPC,
                                                    [SYM_LANE], PPC)
    sym_js = warp.lane_area_factors(SYM_LANE, sym_top, sym_bot, PPC, 64)
    sym_iy0 = int(math.ceil(sym_top * PPC - 0.5))
    assert sym_oh == int(round(sym_bot * PPC)), (sym_oh, sym_bot * PPC)
    #    面积因子的行与拉直图 body 行逐行对齐：行数、行中心两边同一套 (iy + 0.5)/ppc
    body_rows = [iy for iy in range(sym_oh) if (iy + 0.5) / PPC >= sym_top]
    assert len(sym_js) == len(body_rows), (len(sym_js), len(body_rows))
    assert sym_ow == int(round(warp.lane_width_cm(SYM_LANE) * PPC)), sym_ow
    comp = 0.0
    for j, J in enumerate(sym_js):
        o = (sym_iy0 + j) * sym_ow * 4
        acc = 0
        for ix in range(sym_ow):
            acc += 200 - sym_rgba[o + ix * 4]
        comp += (acc / float(sym_ow)) * J
    comp /= PPC
    ref2 = _ref_sym_mass(SYM_LANE)
    rel2 = abs(comp - ref2) / ref2
    MASS_REPORT["quad"] = {"rows": len(sym_js), "iy0": sym_iy0, "computed": comp,
                           "reference": ref2, "rel": rel2,
                           "J_min": min(sym_js), "J_max": max(sym_js)}
    assert rel2 < 0.005, MASS_REPORT["quad"]
    assert min(sym_js) < 0.8 < max(sym_js), (min(sym_js), max(sym_js))   # J 真的偏离 1
    ok += 1

    # 15) 退化 / 自交 / 凹四边形：lane_quads 点名第几格、rectify_gel_rgb 再补上第几道；
    #     global_span 跨度不足、separators_of 不共用分隔线也抛 RuntimeError。
    crossed = {"left_points": [[3.0, 0.5], [3.0, 4.5]], "right_points": [[1.0, 0.5], [1.0, 4.5]]}
    msg = _raises(lambda: warp.lane_quads(crossed, 0.0, 4.5), "det(H)")
    assert "第 1 格" in msg, msg                                 # 左右翻过来 → det(H) < 0
    msg = _raises(lambda: warp.rectify_gel_rgb(bytes(W * H * 3), W, H, PPC, [crossed], PPC), "第 1 道")
    assert "帽区" in msg or "第 1 格" in msg, msg                 # 帽区先塌，报错也要点名第几道
    #    凹（自交）四边形：第 2 格的下边翻了过来
    bow = {"left_points": [[1.0, 0.5], [1.0, 2.6], [1.2, 4.6]],
           "right_points": [[2.0, 0.5], [1.9, 2.6], [0.5, 4.6]]}
    msg = _raises(lambda: warp.lane_quads(bow, 0.5, 4.6), "第 2 格")
    assert "det(H)" in msg or "w" in msg, msg
    #    全局跨度不足 0.05 cm：两条几乎重合的分隔线没有可拉直的内容
    flat_seps = [[[1.0, 0.80], [1.0, 0.83]], [[2.0, 0.80], [2.0, 0.83]]]
    _raises(lambda: warp.global_span(flat_seps), "跨度")
    #    相邻两道没有共用分隔线（右边与下一道的左边坐标不同）
    bad_pair = [{"left_points": c0_seps[0], "right_points": c0_seps[1]},
                {"left_points": [[1.95, 0.80], [1.95, 4.40]], "right_points": c0_seps[2]}]
    msg = _raises(lambda: warp.separators_of(bad_pair), "没有共用分隔线")
    assert "第 1 道" in msg and "第 2 道" in msg, msg
    #    锚点数对不上也不能悄悄当成同一条线
    bad_len = [{"left_points": c0_seps[0], "right_points": c0_seps[1]},
               {"left_points": [[1.90, 0.80], [1.90, 4.40]],
                "right_points": c0_seps[2]}]
    _raises(lambda: warp.separators_of(bad_len), "一一对应")
    ok += 1

    ok += _target_rows_tests()

    return ok


if __name__ == "__main__":
    print("test_warp %d 项通过" % run())
