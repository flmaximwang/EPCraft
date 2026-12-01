#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""2D 曲边泳道拉直：正向映射 P(u, t)、双线性重采样、逐行 Jacobian 面积因子（spec §3/§4）。

坐标口径（与 workbench / profiles 完全一致）：单位 cm，原点 = **未裁切**胶面左上角，x 向右、
y 向下。一条泳道由左右两条开放折线给出（left_points / right_points），锚点 y 严格递增，
两侧锚点数**可以不同**（m ≠ n）：顶边 = 左首 → 右首，底边 = 左末 → 右末。

映射：t ∈ [0, 1] 是**归一化纵向进度**，不是弧长 ——

    y_L(t) = L[0].y + t·(L[-1].y − L[0].y)，P_L(t) = (L 上 y = y_L(t) 处的 x, y_L(t))
    P_R(t) 同理；P(u, t) = (1 − u)·P_L(t) + u·P_R(t)

所以 t = 0 / 1 正好落在顶边 / 底边的直线段上；两侧锚点数不同也不影响（各自按自己的 y 求 x，
中间锚点不必等距）。t 越界时沿**首 / 末段自身**的斜率线性外推 —— Figure 要画满 0..H（spec §3.4）。

目标纵坐标取「横截面中点守恒」：y_top_mid = (L[0].y + R[0].y)/2，
y_bot_mid = (L[-1].y + R[-1].y)/2，t(y) = (y − y_top_mid)/(y_bot_mid − y_top_mid)。
这样弯曲的 marker 道与旁边的直道在同一水平线上对齐，分子量标定才对得上（spec §3.3）。
注意：底边倾斜时窗口只到 y_bot_mid，底边右端再往下的那一小块不在采样区内 —— 这是中点守恒
本身的定义，不是截断误差。

面积因子：目标图上一行高 dy、宽 W_out = |R[0].x − L[0].x| 的条带，映射回源胶是一块微四边形。
把一行切成 ncols 个格子，每格的源面积 dA 用两条对角线叉积算（双线性块上这是精确面积），

    A_src(y) = Σ dA，      J(y) = A_src(y) / (W_out · dy)

于是（spec §4.2 的质量守恒恒等式）

    ∫ ink_rect(y)·J(y) dy = (1 / W_out) ∬_Ω ink_src(x, y) dx dy

任意弯曲、倾斜、宽度变化下总墨量都不变；**矩形泳道** J ≡ 1。平顶平底但两侧斜的 2 点梯形
虽然 is_warped = False，按定义却有 J = W(y)/W_out ≠ 1 —— 这种泳道在管线里走
profiles.sample_lane（不经过本模块的重采样），这里保留真实的 Jacobian，不硬凑 1。

本模块只依赖标准库和 gfx.magick（PAM → PNG 外呼），不引第三方依赖。
"""
import math
import os
import tempfile

from ..gfx.magick import MAGICK, _run


QUAD_TOL_CM = 1e-4          # 顶 / 底边「左右端点等高」的判定容差（cm，spec §3.1）
_EPS_Y = 1e-9               # 相邻锚点 y 的最小间隔：再小就当折返，按 y 求 x 会炸
_EPS_SPAN = 1e-9            # 分析窗高（cm）的下限：低于它 t(y) 没有定义
_JAC_DY_CM = 1e-3           # lane_area_factor_at 的单行厚度（J 与 dy 只差 O(dy²) 的相对量）
_JAC_NCOLS = 64             # lane_area_factor_at 的行内列数（行面积对列数不敏感，见 _row_cells）


# ---------------------------------------------------------------- 校验

def _check_points(points, name):
    """一条分隔线 → (xs, ys)；顺带校验「≥ 2 个锚点 + y 严格递增」。"""
    if points is None:
        raise RuntimeError("%s 缺失：泳道要有 left_points / right_points 两条折线（cm，y 递增）" % name)
    if not isinstance(points, (list, tuple)) or len(points) < 2:
        raise RuntimeError("%s 至少要有 2 个锚点（收到 %r）" % (name, points))
    xs, ys = [], []
    for i, p in enumerate(points):
        try:
            x, y = float(p[0]), float(p[1])
        except (TypeError, IndexError, ValueError):
            raise RuntimeError("%s 的第 %d 个锚点不是 [x, y] 数对：%r" % (name, i, p))
        xs.append(x)
        ys.append(y)
    for i in range(1, len(ys)):
        if ys[i] - ys[i - 1] <= _EPS_Y:
            raise RuntimeError("%s 的 y 必须严格递增：第 %d 个锚点 y=%.6f 没有大于前一个 y=%.6f"
                               "（折返 / 水平的边界线没法按 y 求 x）" % (name, i, ys[i], ys[i - 1]))
    return xs, ys


def _lane_sides(lane):
    """泳道 dict → (lxs, lys, rxs, rys)；左右两侧都校验，错误信息点名是哪一侧。"""
    if not isinstance(lane, dict):
        raise RuntimeError("泳道必须是 dict（含 left_points / right_points），收到 %r" % (lane,))
    lxs, lys = _check_points(lane.get("left_points"), "左边界 left_points")
    rxs, rys = _check_points(lane.get("right_points"), "右边界 right_points")
    return lxs, lys, rxs, rys


def _width(lxs, lys, rxs, rys):
    """顶边宽度（cm）；为 0 时两条分隔线在胶顶重合，泳道无从谈起。"""
    w = abs(rxs[0] - lxs[0])
    if w <= _EPS_SPAN:
        raise RuntimeError("泳道宽度为 0：顶边 left x=%.6f、right x=%.6f（两条分隔线在胶顶重合）"
                           % (lxs[0], rxs[0]))
    return w


def _span(lys, rys):
    """分析窗 (y_top_mid, y_bot_mid)；跨度为 0（左右首末锚点整体等高）时报错。"""
    y_top = (lys[0] + rys[0]) / 2.0
    y_bot = (lys[-1] + rys[-1]) / 2.0
    if y_bot - y_top <= _EPS_SPAN:
        raise RuntimeError("泳道的纵向跨度为 0（y_top_mid=%.6f，y_bot_mid=%.6f）：无法建立 y→t 参数化"
                           % (y_top, y_bot))
    return y_top, y_bot


# ---------------------------------------------------------------- 几何

def is_warped(lane):
    """这条泳道要不要 2D 像素拉直（spec §3.1）。

    任一侧 ≥ 3 个锚点，或顶 / 底边左右端点不等高（> QUAD_TOL_CM）→ True；
    纯 2 点直线 + 平顶平底（矩形、平顶平底梯形）→ False，Figure 继续走 clip / clip_quad。
    """
    lxs, lys, rxs, rys = _lane_sides(lane)
    if len(lxs) >= 3 or len(rxs) >= 3:
        return True
    return (abs(lys[0] - rys[0]) > QUAD_TOL_CM
            or abs(lys[-1] - rys[-1]) > QUAD_TOL_CM)


def lane_span_cm(lane):
    """泳道的分析窗 (y_top_mid, y_bot_mid)：顶边 / 底边各自的中点 y（横截面中点守恒）。"""
    lxs, lys, rxs, rys = _lane_sides(lane)
    return (lys[0] + rys[0]) / 2.0, (lys[-1] + rys[-1]) / 2.0


def lane_width_cm(lane):
    """目标泳道宽度（cm）= 顶边宽度 |R[0].x − L[0].x|（Figure 按胶顶那一行排版）。"""
    lxs, lys, rxs, rys = _lane_sides(lane)
    return _width(lxs, lys, rxs, rys)


def _eval_side(xs, ys, t):
    """已校验折线的求值：y = y0 + t·(y_last − y0)，再按 y 分段线性求 x。

    t < 0 / t > 1 时 y 落在首 / 末段之外，同一段公式自然给出沿该段自身斜率的外推 ——
    不需要另外写分支，也不受锚点间距是否均匀影响。
    """
    y = ys[0] + t * (ys[-1] - ys[0])
    i = 0
    n = len(ys)
    while i < n - 2 and y > ys[i + 1]:
        i += 1
    y0, y1 = ys[i], ys[i + 1]
    f = (y - y0) / (y1 - y0)
    return xs[i] + f * (xs[i + 1] - xs[i]), y


def eval_side(points, t):
    """折线上归一化纵向参数 t 处的点 (x_cm, y_cm)；t 越界沿首 / 末段自身斜率线性外推。

    points 是 [[x, y], ...]（y 严格递增，cm）；t 只决定 y，x 由折线在该 y 处线性插值。
    """
    xs, ys = _check_points(points, "折线 points")
    return _eval_side(xs, ys, float(t))


def _eval_point(lxs, lys, rxs, rys, u, t):
    """P(u, t) = (1 − u)·P_L(t) + u·P_R(t)（已校验的数组版）。"""
    ax, ay = _eval_side(lxs, lys, t)
    bx, by = _eval_side(rxs, rys, t)
    return (1.0 - u) * ax + u * bx, (1.0 - u) * ay + u * by


def eval_point(lane, u, t):
    """泳道上的点 P(u, t)（cm）：u 是横向、t 是归一化纵向进度。"""
    lxs, lys, rxs, rys = _lane_sides(lane)
    return _eval_point(lxs, lys, rxs, rys, float(u), float(t))


def eval_lane_point(lane, u, t):
    """eval_point 的别名（spec §4.1 用的名字）：两条分隔线按 t 取点后按 u 线性混合。"""
    return eval_point(lane, u, t)


def point_at(lane, u, y_cm):
    """目标纵坐标 y_cm（胶面 cm）→ 源胶上的点 (x_cm, y_cm)。

    先按中点守恒反解 t = (y − y_top_mid)/(y_bot_mid − y_top_mid)，再 eval_point。
    分析窗高为 0 时抛 RuntimeError（这种泳道没有可用的纵向参数化）。
    """
    lxs, lys, rxs, rys = _lane_sides(lane)
    y_top, y_bot = _span(lys, rys)
    t = (float(y_cm) - y_top) / (y_bot - y_top)
    return _eval_point(lxs, lys, rxs, rys, float(u), t)


def point_at_y(lane, u, y_cm):
    """point_at 的显式别名（契约里两个名字并存）：目标 y → 源胶点 (x_cm, y_cm)。"""
    return point_at(lane, u, y_cm)


# ---------------------------------------------------------------- 面积因子

def _row_cells(lxs, lys, rxs, rys, t0, t1, ncols):
    """一行 ncols 个格子 → [(dA, cx, cy)]：dA 是源胶里的微四边形面积（cm²），(cx, cy) 是格心。

    四个角是 P(u0,t0)、P(u1,t0)、P(u1,t1)、P(u0,t1)，面积 = 两条对角线叉积的一半。
    对双线性块这是**精确面积**（叉积按 t 线性，正好等于 ∫∫|det| du dt），不是近似。
    P 对 u 是线性的，所以四个角由两端的 P_L(t)、P_R(t) 直接插值，不必逐角调 eval_point。
    """
    ax0, ay0 = _eval_side(lxs, lys, t0)
    bx0, by0 = _eval_side(rxs, rys, t0)
    ax1, ay1 = _eval_side(lxs, lys, t1)
    bx1, by1 = _eval_side(rxs, rys, t1)
    tm = 0.5 * (t0 + t1)
    amx, amy = _eval_side(lxs, lys, tm)
    bmx, bmy = _eval_side(rxs, rys, tm)
    dx0, dy0 = bx0 - ax0, by0 - ay0
    dx1, dy1 = bx1 - ax1, by1 - ay1
    cells = []
    for ix in range(ncols):
        u0 = ix / ncols
        u1 = (ix + 1) / ncols
        p00x, p00y = ax0 + u0 * dx0, ay0 + u0 * dy0
        p10x, p10y = ax0 + u1 * dx0, ay0 + u1 * dy0
        p11x, p11y = ax1 + u1 * dx1, ay1 + u1 * dy1
        p01x, p01y = ax1 + u0 * dx1, ay1 + u0 * dy1
        d1x, d1y = p11x - p00x, p11y - p00y
        d2x, d2y = p10x - p01x, p10y - p01y
        dA = 0.5 * abs(d1x * d2y - d1y * d2x)
        um = 0.5 * (u0 + u1)
        cells.append((dA, amx + um * (bmx - amx), amy + um * (bmy - amy)))
    return cells


def lane_area_factor_at(lane, y_cm):
    """单行的 Jacobian 面积因子 J(y)（无量纲）：与 sample_warped_lane 同一公式。

    行厚取 dy = 1e-3 cm —— J 与 dy 只差 O(dy²)（行内宽度的变化），所以这是逐行因子的连续极限。
    与 sample_warped_lane（源像素行厚）相比，绝大多数行相对差 < 1e-6；只有行带正好跨过某个
    锚点（折线拐点）时，拐点两侧斜率不同，四角叉积的带宽面积本身是近似，差可达千分之几 ——
    这是逐行公式的固有性质，不是这里换了行厚。y 越界时同 eval_point 一样沿首 / 末段线性外推。
    """
    lxs, lys, rxs, rys = _lane_sides(lane)
    width = _width(lxs, lys, rxs, rys)
    y_top, y_bot = _span(lys, rys)
    span = y_bot - y_top
    dy = _JAC_DY_CM
    y = float(y_cm)
    t0 = (y - 0.5 * dy - y_top) / span
    t1 = (y + 0.5 * dy - y_top) / span
    area = sum(dA for dA, _cx, _cy in _row_cells(lxs, lys, rxs, rys, t0, t1, _JAC_NCOLS))
    return area / (width * dy)


# ---------------------------------------------------------------- 采样

def _rows_in_span(y_top, y_bot, px_per_cm, h):
    """分析窗内的源图行号；行中心口径与 profiles.sample_lane / profiles._span 相同。

    只取行中心 ((row+0.5)/px_per_cm) 落进 [y_top, y_bot] 的行；窗比一个像素还窄时取窗中点
    最近的一行。整窗落在图外则报错（否则会悄悄拿图外行当背景）。
    """
    lo = int(math.ceil(y_top * px_per_cm - 0.5))
    hi = int(math.floor(y_bot * px_per_cm - 0.5))
    if hi < lo:                                    # 窗比一个源像素还窄：取窗中点最近的一行
        lo = hi = int(round(0.5 * (y_top + y_bot) * px_per_cm - 0.5))
    if hi < 0 or lo > h - 1:
        raise RuntimeError("泳道分析窗 y ∈ [%.4f, %.4f] cm 落在源图 [0, %.4f] cm 之外"
                           % (y_top, y_bot, h / float(px_per_cm)))
    return range(max(0, lo), min(h - 1, hi) + 1)


def _bilinear_gray(gray, w, h, x, y):
    """灰度图的双线性采样（x / y 是像素中心坐标系的下标）；越界按最近边缘钳制。"""
    if x < 0.0:
        x = 0.0
    elif x > w - 1.0:
        x = w - 1.0
    if y < 0.0:
        y = 0.0
    elif y > h - 1.0:
        y = h - 1.0
    x0 = int(x)
    y0 = int(y)
    fx = x - x0
    fy = y - y0
    x1 = x0 + 1 if x0 + 1 < w else x0
    y1 = y0 + 1 if y0 + 1 < h else y0
    i00 = y0 * w + x0
    i10 = y0 * w + x1
    i01 = y1 * w + x0
    i11 = y1 * w + x1
    return (gray[i00] * (1.0 - fx) * (1.0 - fy) + gray[i10] * fx * (1.0 - fy)
            + gray[i01] * (1.0 - fx) * fy + gray[i11] * fx * fy)


def sample_warped_lane(gray, w, h, px_per_cm, lane):
    """曲边泳道在分析窗内的逐行剖面 + Jacobian 面积因子 → (ys_cm, grays, area_factors)。

    gray 是 w·h 的 8 位灰度裸字节（to_gray 的返回）；行号口径与 profiles.sample_lane 相同：
    y_cm = (row + 0.5)/px_per_cm，只取落进 [y_top_mid, y_bot_mid] 的行（边界行钳到窗内）。

    每一行切 ncols = round(W_out·px_per_cm) 个横向格子；格子覆盖的源胶面积 dA 用四角叉积算，
    灰度取格心的双线性采样，gray_row = Σ(g·dA)/ΣdA（面积加权平均，ΣdA 退化为 0 时退回
    算术平均）。J = ΣdA /(W_out·dy) 就是该行源面积与目标条带面积之比 —— 见模块头的守恒恒等式。
    """
    w, h = int(w), int(h)
    ppc = float(px_per_cm)
    if w <= 0 or h <= 0:
        raise RuntimeError("源图尺寸必须为正：w=%r h=%r" % (w, h))
    if ppc <= 0:
        raise RuntimeError("px_per_cm 必须 > 0（收到 %r）" % (px_per_cm,))
    if len(gray) < w * h:
        raise RuntimeError("灰度缓冲区长度 %d < w*h = %d（需要 8 位灰度裸数据）" % (len(gray), w * h))
    lxs, lys, rxs, rys = _lane_sides(lane)
    width = _width(lxs, lys, rxs, rys)
    y_top, y_bot = _span(lys, rys)
    span = y_bot - y_top
    dy = 1.0 / ppc
    ncols = max(1, int(round(width * ppc)))
    ys, gs, js = [], [], []
    for row in _rows_in_span(y_top, y_bot, ppc, h):
        y_cm = (row + 0.5) / ppc
        if y_cm < y_top:                       # 只可能是浮点毛刺（行中心本就在窗内）
            y_cm = y_top
        elif y_cm > y_bot:
            y_cm = y_bot
        t0 = (y_cm - 0.5 * dy - y_top) / span
        t1 = (y_cm + 0.5 * dy - y_top) / span
        cells = _row_cells(lxs, lys, rxs, rys, t0, t1, ncols)
        area = 0.0
        acc = 0.0
        plain = 0.0
        for dA, cx, cy in cells:
            g = _bilinear_gray(gray, w, h, cx * ppc - 0.5, cy * ppc - 0.5)
            area += dA
            acc += g * dA
            plain += g
        ys.append(y_cm)
        gs.append(acc / area if area > 1e-18 else plain / ncols)
        js.append(area / (width * dy))
    if not ys:
        raise RuntimeError("泳道分析窗 y ∈ [%.4f, %.4f] cm 在源图里一行都取不到"
                           % (y_top, y_bot))
    return ys, gs, js


# ---------------------------------------------------------------- 拉直成图

def _bilinear_rgb(rgb, w, h, x, y):
    """RGB 图的双线性采样 → (r, g, b) 或 None（落在源图外）；x / y 是像素中心坐标系。"""
    if x < 0.0 or y < 0.0 or x > w - 1.0 or y > h - 1.0:
        return None
    x0 = int(x)
    y0 = int(y)
    fx = x - x0
    fy = y - y0
    x1 = x0 + 1 if x0 + 1 < w else x0
    y1 = y0 + 1 if y0 + 1 < h else y0
    i00 = (y0 * w + x0) * 3
    i10 = (y0 * w + x1) * 3
    i01 = (y1 * w + x0) * 3
    i11 = (y1 * w + x1) * 3
    w00 = (1.0 - fx) * (1.0 - fy)
    w10 = fx * (1.0 - fy)
    w01 = (1.0 - fx) * fy
    w11 = fx * fy
    return (int(rgb[i00] * w00 + rgb[i10] * w10 + rgb[i01] * w01 + rgb[i11] * w11 + 0.5),
            int(rgb[i00 + 1] * w00 + rgb[i10 + 1] * w10 + rgb[i01 + 1] * w01 + rgb[i11 + 1] * w11 + 0.5),
            int(rgb[i00 + 2] * w00 + rgb[i10 + 2] * w10 + rgb[i01 + 2] * w01 + rgb[i11 + 2] * w11 + 0.5))


def rectify_lane_rgb(rgb, w, h, px_per_cm, lane, out_px_per_cm, height_cm=None):
    """把整条胶高 0..height_cm 拉直成宽 lane_width_cm(lane) 的 RGBA 条带。

    rgb 是 w·h·3 的 P6 PPM 裸字节（gfx.magick.read_ppm 的返回）。输出每个像素
    (ix, iy)：u = (ix+0.5)/out_w，y_cm = (iy+0.5)/out_px_per_cm，源点 = point_at(lane, u, y_cm)，
    再换算成源像素 (x·px_per_cm − 0.5, y·px_per_cm − 0.5) 做双线性采样。
    源点落在源图 [0, w−1]×[0, h−1] 之外 → 全透明 (0,0,0,0)，否则 alpha = 255。
    height_cm 省略时取 h/px_per_cm（整张源图的高度）。
    """
    w, h = int(w), int(h)
    ppc = float(px_per_cm)
    out_ppc = float(out_px_per_cm)
    if w <= 0 or h <= 0:
        raise RuntimeError("源图尺寸必须为正：w=%r h=%r" % (w, h))
    if ppc <= 0:
        raise RuntimeError("px_per_cm 必须 > 0（收到 %r）" % (px_per_cm,))
    if out_ppc <= 0:
        raise RuntimeError("out_px_per_cm 必须 > 0（收到 %r）" % (out_px_per_cm,))
    if len(rgb) < w * h * 3:
        raise RuntimeError("RGB 缓冲区长度 %d < w*h*3 = %d（需要 P6 PPM 的裸数据）"
                           % (len(rgb), w * h * 3))
    lxs, lys, rxs, rys = _lane_sides(lane)
    width = _width(lxs, lys, rxs, rys)
    y_top, y_bot = _span(lys, rys)
    span = y_bot - y_top
    hg = float(height_cm) if height_cm is not None else h / ppc
    if hg <= 0.0:
        raise RuntimeError("height_cm 必须 > 0（收到 %r）" % (height_cm,))
    out_w = max(1, int(round(width * out_ppc)))
    out_h = max(1, int(round(hg * out_ppc)))
    rgba = bytearray(out_w * out_h * 4)
    o = 0
    for iy in range(out_h):
        y_cm = (iy + 0.5) / out_ppc
        t = (y_cm - y_top) / span
        ax, ay = _eval_side(lxs, lys, t)
        bx, by = _eval_side(rxs, rys, t)
        ddx, ddy = bx - ax, by - ay
        for ix in range(out_w):
            u = (ix + 0.5) / out_w
            # 源点（cm）；y 也随 u 变 —— 顶 / 底边倾斜时同一目标行在源图里是斜的
            sx_cm = ax + u * ddx
            sy_cm = ay + u * ddy
            px = sx_cm * ppc - 0.5
            py = sy_cm * ppc - 0.5
            rgbpx = _bilinear_rgb(rgb, w, h, px, py)
            if rgbpx is not None:
                rgba[o] = rgbpx[0]
                rgba[o + 1] = rgbpx[1]
                rgba[o + 2] = rgbpx[2]
                rgba[o + 3] = 255
            o += 4
    return out_w, out_h, bytes(rgba)


def rgba_to_png(rgba, w, h):
    """RGBA 裸字节 → PNG 字节：写 PAM(P7) 临时文件，交给 magick 编码，finally 里删临时文件。

    不在 Python 里写 PNG 编码器（spec：零新增依赖，PNG 交给 ImageMagick）。强制
    `png:color-type=6`（真彩 + alpha）：否则 magick 会把颜色少的图优化成调色板 PNG（color-type 3，
    alpha 走 tRNS），真实胶面图也可能被量化到 ≤256 色 —— 拉直后的渐变经不起这一刀。
    """
    w, h = int(w), int(h)
    if w <= 0 or h <= 0:
        raise RuntimeError("图像尺寸必须为正：w=%r h=%r" % (w, h))
    if len(rgba) != w * h * 4:
        raise RuntimeError("RGBA 缓冲区长度 %d ≠ w*h*4 = %d" % (len(rgba), w * h * 4))
    fd, path = tempfile.mkstemp(suffix=".pam")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(("P7\nWIDTH %d\nHEIGHT %d\nDEPTH 4\nMAXVAL 255\n"
                     "TUPLTYPE RGB_ALPHA\nENDHDR\n" % (w, h)).encode("ascii"))
            f.write(rgba)
        # 不写 date:create / date:modify / tIME：PNG 必须**逐字节确定**，否则每次 sync 都算出
        # 新 key（内容寻址），Figure 的拉直段会被判成过期而反复重建、幂等性失效。
        return _run([MAGICK, path, "-depth", "8", "-define", "png:color-type=6",
                     "+set", "date:create", "+set", "date:modify", "png:-"])
    finally:
        os.unlink(path)
