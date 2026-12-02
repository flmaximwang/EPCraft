#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""整胶拉直：全局对齐 + 锚点并集切四边形 + 逐格 3×3 单应矩阵（homography）反采样。

坐标口径（与 workbench / profiles 完全一致）：单位 cm，原点 = **未裁切**胶面左上角，x 向右、
y 向下。n 条泳道由 n+1 条**共享**分隔线给出（第 i 道 = lanes[i-1].right_points，第 1 道左边 =
lanes[0].left_points），锚点 y 严格递增，左右两侧锚点数可以不同。

全局目标帧（spec `five-canvas-quad-rectification.md` §2.2）：y_top / y_bot 取所有分隔线首 / 末
锚点 y 的**中位数** —— 直道占多数时直道保持 1:1 纵向比例，弯曲的边缘道被拉平到同一条水平线。
目标图高 = y_bot（顶部 y ∈ [0, y_top] 是加样孔帽区，源上边沿首段上延到 y = 0），目标图宽 =
Σ W_i（W_i = 该道顶边宽度，按道顺序累加，道与道紧贴）。**没有 t > 1 外推**：拉直图在 y_bot 的
水平线上干净收尾。

站位与切分（spec §2.3）：每条分隔线自己的锚点按 y 归一化成 t_j = (y_j − y_0)/(y_m − y_0)；
一道两侧站位的并集（差值 < 1e-6 合并）把泳道切成 K 个小四边形。两侧锚点数不同也不会错位：
同一条折线在它自己的线性段内，任何两组站位插出来的点都在同一条直线上，所以相邻两道在共享
分隔线上的源点逐点相同（C0 连续），不再出现「各自取左右底锚点中点求平均」的白锯齿。

映射（spec §2.4）：每个四边形用一个闭式 3×3 单应矩阵把**单位正方形** (u, v) ∈ [0, 1]² 映到源
四边形，逐输出像素反算源点 (x_s, y_s)、换算成源像素后双线性采样；源点先 clamp 到
[0, w−1] × [0, h−1]，**alpha 恒为 255**（不再有落到源图外就写透明的白三角）。

面积因子（spec §2.5）：单位正方形上 (x_s, y_s) = (N_x/w, N_y/w) 的雅可比行列式是 det(H)/w³，
除以目标四边形的物理面积 W_i·Δy_k 得到局部面积膨胀系数，按目标行取列平均即 J_area(y)。
矩形 / 平行四边形 J ≡ 1；任意弯曲、收窄、被拉平的道按真实面积膨胀给值，
∫ ink_rect·J dy 守恒到源胶上的二维积分。

旧接口（is_warped / lane_span_cm / lane_width_cm / eval_side / point_at / sample_warped_lane /
rectify_lane_rgb / lane_area_factor_at）保持原语义，供 profiles / Figure 的既有调用方使用；
新管线改用 rectify_gel_rgb / lane_area_factors 一次拉直整张胶。

本模块只依赖标准库和 gfx.magick（PAM → PNG 外呼），不引第三方依赖。
"""
import math
import os
import tempfile

from ..gfx.magick import MAGICK, _run


QUAD_TOL_CM = 1e-4          # 顶 / 底边「左右端点等高」的判定容差（cm，spec §3.1）
MIN_GEL_SPAN_CM = 0.05      # 全局 y_top..y_bot 的下限（cm，spec §2.2）
_EPS_Y = 1e-9               # 相邻锚点 y 的最小间隔：再小就当折返，按 y 求 x 会炸
_EPS_SPAN = 1e-9            # 分析窗高（cm）的下限：低于它 t(y) 没有定义
_EPS_STATION = 1e-6         # 两侧站位并集的合并容差（spec §2.3）
_CAP_EPS_CM = 1e-6          # 顶部加样孔帽区的触发阈值（cm，spec §2.3）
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


# ---------------------------------------------------------------- 站位与全局对齐

def _stations(xs, ys):
    """已校验折线 → 归一化纵向站位：t_j = (y_j − y_0)/(y_m − y_0)，首 0 末 1。

    站位是**每条分隔线自己的**纵向进度，只由锚点 y 决定；锚点间距不必等距。
    """
    y0, y1 = ys[0], ys[-1]
    span = y1 - y0
    if span <= _EPS_Y:
        raise RuntimeError("折线的纵向跨度为 0（y_0 = y_m = %.6f）：无法归一化站位" % y0)
    return [(y - y0) / span for y in ys]


def anchor_stations(points):
    """一条分隔线折线的归一化纵向站位 [t_0, …, t_m]（spec §2.1）。

    t_j = (y_j − y_0)/(y_m − y_0)：首锚点 0、末锚点 1；锚点 y 必须严格递增。
    两条锚点数不同的分隔线因此可以在**同一个 t** 上求值、比较、拼共享边。
    """
    xs, ys = _check_points(points, "折线 points")
    return _stations(xs, ys)


def station_union(left_points, right_points, eps=_EPS_STATION):
    """一道两侧锚点站位的并集（排序 + 差值 < eps 合并），首 0 末 1（spec §2.3）。

    左右锚点数不同时并集把另一侧的内部站位**插进来**（左 3 / 右 2 → 右边界在 t = 0.5 处
    自动补一个点）。之后两侧都按这个并集切四边形：共享分隔线在任意 t 上的点都由同一条
    折线给出，相邻两道不会各自用一套纵向网格。
    """
    lxs, lys = _check_points(left_points, "左边界 left_points")
    rxs, rys = _check_points(right_points, "右边界 right_points")
    ts = sorted(_stations(lxs, lys) + _stations(rxs, rys))
    out = [ts[0]]
    for t in ts[1:]:
        if t - out[-1] >= eps:
            out.append(t)
    out[0] = 0.0
    out[-1] = 1.0
    return out


def _median(values):
    """中位数（偶数个取中间两个的平均）：直道占多数时正好落在直道的值上（spec §2.2）。"""
    s = sorted(values)
    n = len(s)
    m = n // 2
    return s[m] if n % 2 else 0.5 * (s[m - 1] + s[m])


def global_span(separators):
    """整胶的全局目标纵向区间 (y_top, y_bot)（cm，spec §2.2）。

    y_top = median(分隔线首锚点 y)、y_bot = median(末锚点 y)：直道占多数时直道保持 1:1
    纵向比例，弯曲的边缘道被拉平到同一条水平线。跨度 < MIN_GEL_SPAN_CM 说明锚点几乎重合、
    没有可拉直的内容，直接抛 RuntimeError（不硬算出 0 高的图）。
    """
    if not isinstance(separators, (list, tuple)) or not separators:
        raise RuntimeError("separators 不能为空：整胶至少要有 1 条分隔线")
    tops, bots = [], []
    for k, sep in enumerate(separators, 1):
        xs, ys = _check_points(sep, "第 %d 条分隔线" % k)
        tops.append(ys[0])
        bots.append(ys[-1])
    y_top = _median(tops)
    y_bot = _median(bots)
    if y_bot - y_top < MIN_GEL_SPAN_CM:
        raise RuntimeError("整胶的全局纵向跨度只有 %.4f cm（y_top = %.4f，y_bot = %.4f）："
                           "低于 %.2f cm，没有可拉直的内容"
                           % (y_bot - y_top, y_top, y_bot, MIN_GEL_SPAN_CM))
    return y_top, y_bot


def separators_of(lanes):
    """n 条泳道 → n+1 条**共享**分隔线（折线，cm）：第 1 道左边 + 每道的右边。

    相邻两道必须真的共用同一条分隔线：第 i 道的 right_points 与第 i+1 道的 left_points
    锚点一一对应、坐标逐点相差 ≤ 1e-6 cm；否则报错点名是哪两道、第几个锚点。
    返回的折线可以原样塞回 lane_quads / global_span / lane_x_intervals。
    """
    if not isinstance(lanes, (list, tuple)) or not lanes:
        raise RuntimeError("lanes 不能为空：整胶至少要有 1 条泳道")
    sides = []
    for i, lane in enumerate(lanes):
        try:
            lxs, lys, rxs, rys = _lane_sides(lane)
        except RuntimeError as exc:
            raise RuntimeError("第 %d 道：%s" % (i + 1, exc))
        sides.append((list(zip(lxs, lys)), list(zip(rxs, rys))))
    for i in range(1, len(sides)):
        prev = sides[i - 1][1]
        left = sides[i][0]
        if len(prev) != len(left):
            raise RuntimeError("第 %d 道与第 %d 道没有共用分隔线：左边 %d 个锚点、左邻道的右边 %d 个"
                               "（共享分隔线的锚点必须一一对应）"
                               % (i, i + 1, len(left), len(prev)))
        for j, ((px, py), (lx, ly)) in enumerate(zip(prev, left), 1):
            if abs(px - lx) > _EPS_STATION or abs(py - ly) > _EPS_STATION:
                raise RuntimeError("第 %d 道与第 %d 道没有共用分隔线：第 %d 个锚点 "
                                   "right = (%.6f, %.6f)、下一道 left = (%.6f, %.6f)（容差 %.0e cm）"
                                   % (i, i + 1, j, px, py, lx, ly, _EPS_STATION))
    seps = [sides[0][0]]
    seps.extend(right for _left, right in sides)
    return [[[float(x), float(y)] for x, y in sep] for sep in seps]


def lane_x_intervals(lanes):
    """n 条泳道 → 目标 x 区间 [(x0, x1), …]（cm）：W_i = |R_i[0].x − L_i[0].x|，按道累加。

    道与道紧贴（x_{i+1,0} = x_{i,1}），总宽 = Σ W_i，正好是拉直图 out_w / out_px_per_cm。
    """
    if not isinstance(lanes, (list, tuple)) or not lanes:
        raise RuntimeError("lanes 不能为空：整胶至少要有 1 条泳道")
    out = []
    x = 0.0
    for i, lane in enumerate(lanes):
        try:
            lxs, lys, rxs, rys = _lane_sides(lane)
            w = _width(lxs, lys, rxs, rys)
        except RuntimeError as exc:
            raise RuntimeError("第 %d 道：%s" % (i + 1, exc))
        out.append((x, x + w))
        x += w
    return out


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


# ---------------------------------------------------------------- 四边形与单应

def homography(src_quad):
    """单位正方形 → 源四边形 (q00, q10, q11, q01) 的闭式 3×3 单应矩阵（spec §2.4）。

    角点顺序：左上、右上、右下、左下 —— H(0, 0) = q00、H(1, 0) = q10、H(1, 1) = q11、
    H(0, 1) = q01。返回 (h00, h01, h02, h10, h11, h12, h20, h21)（h22 恒为 1，不进 tuple），
    不建类：下游只要 unpack 就能算 (x_s, y_s) = ((h00·u + h01·v + h02)/w,
    (h10·u + h11·v + h12)/w)，w = h20·u + h21·v + 1。

    |Σx| + |Σy| < 1e-12（真正的平行四边形）或 |D| < 1e-12（三点共线）时走仿射分支，
    h20 = h21 = 0 —— 退化成精确的 2×3 仿射矩阵，不靠浮点除法硬凑。
    """
    if not isinstance(src_quad, (list, tuple)) or len(src_quad) != 4:
        raise RuntimeError("src_quad 必须是 4 个 (x, y) 角点（左上、右上、右下、左下），收到 %r"
                           % (src_quad,))
    q = []
    for i, p in enumerate(src_quad):
        try:
            q.append((float(p[0]), float(p[1])))
        except (TypeError, IndexError, ValueError):
            raise RuntimeError("src_quad 的第 %d 个角点不是 (x, y) 数对：%r" % (i, p))
    (x00, y00), (x10, y10), (x11, y11), (x01, y01) = q
    dx1 = x10 - x11
    dx2 = x01 - x11
    sx = x00 - x10 + x11 - x01
    dy1 = y10 - y11
    dy2 = y01 - y11
    sy = y00 - y10 + y11 - y01
    det_abcd = dx1 * dy2 - dx2 * dy1
    if abs(sx) + abs(sy) < 1e-12 or abs(det_abcd) < 1e-12:
        h20 = h21 = 0.0
    else:
        h20 = (sx * dy2 - dx2 * sy) / det_abcd
        h21 = (dx1 * sy - sx * dy1) / det_abcd
    h02 = x00
    h12 = y00
    h00 = x10 * (1.0 + h20) - x00
    h10 = y10 * (1.0 + h20) - y00
    h01 = x01 * (1.0 + h21) - x00
    h11 = y01 * (1.0 + h21) - y00
    return (h00, h01, h02, h10, h11, h12, h20, h21)


def _det3(h):
    """3×3 单应矩阵的行列式（h22 = 1 不在 tuple 里，展开式见 spec §2.5）。"""
    h00, h01, h02, h10, h11, h12, h20, h21 = h
    return h00 * (h11 - h12 * h21) - h01 * (h10 - h12 * h20) + h02 * (h10 * h21 - h11 * h20)


def _quad_matrix(src_quad, label):
    """一个四边形的 H + 有效性校验（spec §2.4.5）：四角 w > 0 且 det(H) > 0。

    任一条件不满足（自交 / 塌陷 / 折叠的四边形）抛 RuntimeError，消息点名是哪一格。
    """
    h = homography(src_quad)
    h00, h01, h02, h10, h11, h12, h20, h21 = h
    ws = (1.0, 1.0 + h20, 1.0 + h21, 1.0 + h20 + h21)
    bad = [name for name, w in zip(("左上", "右上", "右下", "左下"), ws) if w <= 0.0]
    if bad:
        raise RuntimeError("%s：投影分母 w 在 %s 角点 ≤ 0（四边形自交或折叠，四角 w = %s）"
                           % (label, "、".join(bad), "、".join("%.6g" % v for v in ws)))
    det = _det3(h)
    if det <= 0.0:
        raise RuntimeError("%s：det(H) = %.6g ≤ 0（四边形自交或塌陷，角点 %r）"
                           % (label, det, src_quad))
    return h


def _top_extrapolation(xs, ys, width_cm=None):
    """分隔线首段上延到 y = 0 的 x（spec §2.3）：x_0 − y_0·(x_1 − x_0)/(y_1 − y_0)。

    给了 width_cm 就 clamp 到 [0, width_cm]（源胶宽度）—— 上延点跑出胶面会把帽区四边形
    拧成自交，clamp 之后帽区目标 [0, y_top] 仍然齐平。首锚点已在 y ≤ 0 时直接取 x_0。
    """
    if ys[0] <= 0.0 or len(ys) < 2:
        x = xs[0]
    else:
        x = xs[0] - ys[0] * (xs[1] - xs[0]) / (ys[1] - ys[0])
    if width_cm is not None:
        w = float(width_cm)
        if x < 0.0:
            x = 0.0
        elif x > w:
            x = w
    return x


def _lane_body_quads(lxs, lys, rxs, rys, stations, y_top, y_bot, width):
    """站位并集切出的 body 小四边形（不含顶部帽区）：[(src_quad, (0, W, y_k, y_k1)), …]。"""
    y_top = float(y_top)
    span = float(y_bot) - y_top
    quads = []
    for k in range(len(stations) - 1):
        t0, t1 = stations[k], stations[k + 1]
        src = (_eval_side(lxs, lys, t0), _eval_side(rxs, rys, t0),
               _eval_side(rxs, rys, t1), _eval_side(lxs, lys, t1))
        _quad_matrix(src, "第 %d 格（t = %.4f → %.4f）" % (k + 1, t0, t1))
        quads.append((src, (0.0, width, y_top + t0 * span, y_top + t1 * span)))
    return quads


def lane_quads(lane, y_top, y_bot, width_cm=None):
    """一条泳道 → [(src_quad, (x0, x1, y_k, y_k1)), …]（cm，spec §2.3）。

    目标 x 是**道内局部坐标** [0, W_i]（W_i = 该道顶边宽度 |R[0].x − L[0].x|）；整图排版时
    用 lane_x_intervals 拿到该道的全局 x 起点再加偏移。目标 y 是全局帧里的绝对高度。

    顶部加样孔帽区只在 y_top > 1e-6 时出现：源上边 = 两条分隔线首段上延到 y = 0（给了
    width_cm 就 clamp 到源胶宽度），目标 = [0, W_i] × [0, y_top]。之后是站位并集切出的
    K 个 body 四边形，目标纵向按 t 线性铺满 [y_top, y_bot]。

    每个四边形都校验 det(H) > 0 且四角 w > 0；退化时报错点名是第几格（帽区单独点名），
    调用方（rectify_gel_rgb）再补上第几道。
    """
    lxs, lys, rxs, rys = _lane_sides(lane)
    width = _width(lxs, lys, rxs, rys)
    y_top, y_bot = float(y_top), float(y_bot)
    if y_bot - y_top <= 0.0:
        raise RuntimeError("全局目标区间无效：y_top = %.6f、y_bot = %.6f（必须 y_bot > y_top）"
                           % (y_top, y_bot))
    stations = station_union(lane["left_points"], lane["right_points"])
    quads = []
    if y_top > _CAP_EPS_CM:
        src = ((_top_extrapolation(lxs, lys, width_cm), 0.0),
               (_top_extrapolation(rxs, rys, width_cm), 0.0),
               (rxs[0], rys[0]),
               (lxs[0], lys[0]))
        _quad_matrix(src, "顶部加样孔帽区")
        quads.append((src, (0.0, width, 0.0, y_top)))
    quads.extend(_lane_body_quads(lxs, lys, rxs, rys, stations, y_top, y_bot, width))
    return quads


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


def _body_rows(y_top, y_bot, px_per_cm):
    """输出图 body 区的行范围 (out_h, iy0)：行中心 (iy + 0.5)/px_per_cm 落进 [y_top, y_bot]。

    out_h = round(y_bot·ppc) 是整图高度；iy0 是第一个行中心 ≥ y_top 的行号。拉直与面积因子
    共用这一个口径，两边的 body 行才能逐行对上（同一套 (iy + 0.5)/ppc）。
    """
    out_h = max(1, int(round(float(y_bot) * px_per_cm)))
    iy0 = int(math.ceil(float(y_top) * px_per_cm - 0.5))
    if iy0 < 0:
        iy0 = 0
    elif iy0 > out_h - 1:
        iy0 = out_h - 1
    return out_h, iy0


def _quad_index_at(y_edges, y_cm):
    """覆盖目标高度 y_cm 的那一格（0 基）：第一个满足 y_cm < y_{k+1} 的格，末端夹到最后一格。

    拉直与面积因子共用同一个选择规则，避免浮点毛刺让两边各挑一格（缝上的行）。
    """
    for k, y1 in enumerate(y_edges):
        if y_cm < y1:
            return k
    return len(y_edges) - 1


def lane_area_factors(lane, y_top, y_bot, px_per_cm, ncols=_JAC_NCOLS):
    """一条泳道在拉直图 body 区逐行的 Jacobian 面积因子 [J…]（spec §2.5）。

    行与 rectify_gel_rgb 的 body 行**逐行对齐**：行中心 y = (iy + 0.5)/px_per_cm，从第一个
    行中心 ≥ y_top 的那行起、到 y_bot 为止（行数 = 输出图 body 区的行数，正常情况就是
    round((y_bot − y_top)·px_per_cm)）。这样下游把拉直图 [x0, x1] × [y_top, y_bot] 的逐行
    墨量乘以本函数同一顺序的 J，就是守恒的那一对。

    每行对 ncols 个列中心 u_c = (c + 0.5)/ncols 取平均：
    J = (1/ncols)·Σ |det(H_k)| / (W_i·Δy_k·w(u_c, v)³)，v 由该行在那一格里的相对高度给出。
    矩形 / 平行四边形 w ≡ 1、|det(H_k)| = W_i·Δy_k，J ≡ 1。
    """
    lxs, lys, rxs, rys = _lane_sides(lane)
    width = _width(lxs, lys, rxs, rys)
    ppc = float(px_per_cm)
    if ppc <= 0.0:
        raise RuntimeError("px_per_cm 必须 > 0（收到 %r）" % (px_per_cm,))
    ncols = int(ncols)
    if ncols <= 0:
        raise RuntimeError("ncols 必须 > 0（收到 %r）" % (ncols,))
    y_top, y_bot = float(y_top), float(y_bot)
    if y_bot - y_top <= 0.0:
        raise RuntimeError("全局目标区间无效：y_top = %.6f、y_bot = %.6f（必须 y_bot > y_top）"
                           % (y_top, y_bot))
    stations = station_union(lane["left_points"], lane["right_points"])
    slices = []
    for k, (src, (_qx0, _qx1, yk, yk1)) in enumerate(
            _lane_body_quads(lxs, lys, rxs, rys, stations, y_top, y_bot, width)):
        h = homography(src)
        slices.append((h, abs(_det3(h)) / (width * (yk1 - yk)), yk, yk1))
    edges = [s[3] for s in slices]
    us = [(c + 0.5) / ncols for c in range(ncols)]
    out_h, iy0 = _body_rows(y_top, y_bot, ppc)
    js = []
    for iy in range(iy0, out_h):
        y = (iy + 0.5) / ppc
        h, scale, yk, yk1 = slices[_quad_index_at(edges, y)]
        h20, h21 = h[6], h[7]
        v = (y - yk) / (yk1 - yk)
        if v < 0.0:
            v = 0.0
        elif v > 1.0:
            v = 1.0
        b21 = h21 * v
        acc = 0.0
        for u in us:
            w = h20 * u + b21 + 1.0
            acc += 1.0 / (w * w * w)
        js.append(scale * acc / ncols)
    return js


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


def _bilinear_rgb_clamped(rgb, w, h, x, y):
    """RGB 图的双线性采样 → (r, g, b)：越界按最近边缘钳制（新管线不允许透明像素）。

    x / y 是像素中心坐标系（0 = 第一个像素中心）。钳制在换算像素下标之前做，
    所以 [0, w−1] × [0, h−1] 外的源点取边缘像素，不会丢成透明。
    """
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


def rectify_gel_rgb(rgb, w, h, px_per_cm, lanes, out_px_per_cm, height_cm=None):
    """整张胶一次拉直：全局对齐 + 逐格单应矩阵反采样（spec §2.2–§2.4）。

    rgb 是 w·h·3 的 P6 PPM 裸字节。lanes 是 n 条泳道（左右折线，相邻道共用分隔线）；
    输出是高 = round(y_bot·out_px_per_cm)、宽 = round(Σ W_i·out_px_per_cm) 的 RGBA：

      * y ∈ [0, y_top]：顶部加样孔帽区（y_top > 1e-6 时），目标上边贴 y = 0；
      * y ∈ [y_top, y_bot]：body 区，t = 0 / 1 的锚点分别落在 y_top / y_bot 的**同一条水平线**上，
        所以直道与弯曲道在同一行对齐，底边不再有锯齿；
      * 每道占 [x0, x1) 一段像素列（lane_x_intervals 累加，道与道紧贴）。

    每个输出像素用它所在那一格（帽区或第 k 个 body 四边形）的 H 反算源点：
    u = (x − x0)/W_i、v 由该行在目标矩形里的相对高度给出，(x_s, y_s) =
    ((h00u + h01v + h02)/w, (h10u + h11v + h12)/w)，w = h20u + h21v + 1；换算成源像素
    (x_s·px_per_cm − 0.5, y_s·px_per_cm − 0.5) 后**先 clamp 再双线性采样**，alpha 恒为 255
    —— 任何输出像素都不会透明，也不会有源点落在胶外。

    height_cm 只为兼容旧调用方保留（旧 rectify_lane_rgb 用它覆盖整胶高）；新口径的输出高度
    由全局 y_bot 决定，这个参数被忽略。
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
    seps = separators_of(lanes)
    y_top, y_bot = global_span(seps)
    # 用共享分隔线重建道：相邻两道的接缝取自**同一条**折线，接缝坐标逐位相同（C0）
    canon = [{"left_points": seps[i], "right_points": seps[i + 1]}
             for i in range(len(seps) - 1)]
    intervals = lane_x_intervals(canon)
    src_w_cm = w / ppc
    out_w = max(1, int(round(intervals[-1][1] * out_ppc)))
    out_h = max(1, int(round(y_bot * out_ppc)))
    # 每道一像素列区间：cm 边界换算成像素后强制单调（每道至少 1 px），末位钉在 out_w
    px = [0]
    for _x0, x1 in intervals[:-1]:
        px.append(int(round(x1 * out_ppc)))
    px.append(out_w)
    for i in range(1, len(px) - 1):
        if px[i] <= px[i - 1]:
            px[i] = px[i - 1] + 1
    if px[-2] >= out_w:
        raise RuntimeError("输出宽度 %d px 装不下 %d 条泳道（每条至少要 1 px）：请提高 out_px_per_cm"
                           % (out_w, len(canon)))
    lanes_quads = []
    for i, lane in enumerate(canon):
        try:
            quads = lane_quads(lane, y_top, y_bot, src_w_cm)
        except RuntimeError as exc:
            raise RuntimeError("第 %d 道：%s" % (i + 1, exc))
        lanes_quads.append([(homography(src), x0, x1, yk, yk1)
                            for src, (x0, x1, yk, yk1) in quads])
    rgba = bytearray(out_w * out_h * 4)
    for iy in range(out_h):
        y_cm = (iy + 0.5) / out_ppc
        row = iy * out_w * 4
        for i, quads in enumerate(lanes_quads):
            k = _quad_index_at([q[4] for q in quads], y_cm)
            mat, qx0, qx1, qy0, qy1 = quads[k]
            h00, h01, h02, h10, h11, h12, h20, h21 = mat
            v = (y_cm - qy0) / (qy1 - qy0) if qy1 > qy0 else 0.0
            if v < 0.0:
                v = 0.0
            elif v > 1.0:
                v = 1.0
            # 固定 v 之后，源点沿 u 是 (h00u + A)/(h20u + C) 形式：先把 v 项并进常数
            a02 = h01 * v + h02
            a12 = h11 * v + h12
            a22 = h21 * v + 1.0
            lane_x0 = intervals[i][0]
            dqx = qx1 - qx0
            o = row + px[i] * 4
            for ix in range(px[i], px[i + 1]):
                u = ((ix + 0.5) / out_ppc - lane_x0 - qx0) / dqx
                wq = h20 * u + a22
                sx = (h00 * u + a02) / wq
                sy = (h10 * u + a12) / wq
                r, g, b = _bilinear_rgb_clamped(rgb, w, h, sx * ppc - 0.5, sy * ppc - 0.5)
                rgba[o] = r
                rgba[o + 1] = g
                rgba[o + 2] = b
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
        # 不写 date:create / date:modify / date:timestamp / mime:type / tIME：PNG 必须**逐字节确定**，
        # 否则每次 sync 都算出新 key（内容寻址），Figure 的拉直段会被判成过期而反复重建、幂等性失效。
        return _run([MAGICK, path, "-strip", "-depth", "8", "-define", "png:color-type=6",
                     "-define", "png:exclude-chunk=tEXt,zTXt,iTXt,tIME",
                     "+set", "date:create", "+set", "date:modify",
                     "+set", "date:timestamp", "+set", "mime:type", "png:-"])
    finally:
        os.unlink(path)


# ---------------------------------------------------------------- 目标行拉直（nonuniform lane rectification）
#
# spec `nonuniform-lane-rectification.md` §3：锚点按序号配对（L_j / R_j 的源 y 可以不同），
# 第 k 片源四边形 (L_j, R_j, R_{j+1}, L_{j+1}) 映到目标矩形 [x_i0, x_i1] × [y_j, y_{j+1})
# （y_j 是**物理**目标高度，不再是源归一化高度的线性函数）。四个角仍然由闭式 3×3 单应矩阵
# 精确定位；片与片之间、道与道之间的共享边不靠「采样看起来接上了」来保证 —— 见下面的校正与定向
# 证书：每片共享边改用同一条仿射弦（两端点 = 同一对共享端点），片内用连续边界修正把闭式单应
# 矩阵平移到这条公共弦上（四角不动）。边上的点只由共享边端点决定，所以两条相邻片在同一条边上
# 逐点**位相同**（不是「接近」）。

_TARGET_EPS_CM = 1e-6       # 帽区触发阈值（cm），与 _CAP_EPS_CM 同口径
_EDGE_SAME_CM = 1e-12       # 两片在同一条共享边上参数化「相同」的判定（cm）
_CERT_MAX_DEPTH = 8         # 定向证书的二分深度上限（最深 2^8 × 2^8 个子块）
_CERT_MAX_BOXES = 4096      # 定向证书 evaluate 的块数上限（超过即拒绝，不猜）


def _dn(x):
    """朝 −inf 挪一格（区间运算的下界外扩）。"""
    return math.nextafter(x, -math.inf)


def _up(x):
    """朝 +inf 挪一格（区间运算的上界外扩）。"""
    return math.nextafter(x, math.inf)


class _Iv(object):
    """闭区间 + 外扩舍入；只实现「检测目标定向」需要的四则运算。

    每个运算结束都用 math.nextafter 朝 ±inf 各走一格，保证区间**一定**包住真值；分母区间含 0
    时退回 (−inf, inf)，让上层当成「包不住」处理，而不是猜一个值。
    """
    __slots__ = ("lo", "hi")

    def __init__(self, lo, hi):
        self.lo = lo
        self.hi = hi

    def add(self, o):
        return _Iv(_dn(self.lo + o.lo), _up(self.hi + o.hi))

    def sub(self, o):
        return _Iv(_dn(self.lo - o.hi), _up(self.hi - o.lo))

    def mul(self, o):
        p = (self.lo * o.lo, self.lo * o.hi, self.hi * o.lo, self.hi * o.hi)
        return _Iv(_dn(min(p)), _up(max(p)))

    def div(self, o):
        if o.lo <= 0.0 <= o.hi:
            return _Iv(-math.inf, math.inf)
        p = (self.lo / o.lo, self.lo / o.hi, self.hi / o.lo, self.hi / o.hi)
        return _Iv(_dn(min(p)), _up(max(p)))

    def neg(self):
        return _Iv(-self.hi, -self.lo)

    def straddles_zero(self):
        return self.lo <= 0.0 <= self.hi

    def __repr__(self):
        return "[%.17g, %.17g]" % (self.lo, self.hi)


def _iv(x):
    """float → 点区间（本身也是外扩一格的，防止 x 自己就是舍入结果）。"""
    x = float(x)
    if x != x:
        return _Iv(-math.inf, math.inf)
    return _Iv(_dn(x), _up(x))


# ---------------------------------------------------------------- 边参数化与校正

def _edge_rho(beta, s):
    """边参数化 ρ(s)：w(s) = C·(1 + β·s) 下「沿边按弧长线性」的参数。

    s·(1+β)/(1+β·s)：ρ(0) = 0、ρ(1) = 1（x/x 精确 1），两点共线时 β = 0 退化成 s。
    """
    if beta == 0.0:
        return s
    return s * (1.0 + beta) / (1.0 + beta * s)


def _edge_rho_iv(beta, s):
    one = _Iv(1.0, 1.0)
    den = one.add(_iv(beta).mul(s))
    return s.mul(one.add(_iv(beta))).div(den)


def _edge_gap(beta_self, beta_common, s):
    """Δ(s) = ρ_common(s) − ρ_self(s)：0 在边两端，s = 1/2 附近最大。"""
    d = beta_common - beta_self
    if d == 0.0:
        return 0.0
    return d * (s * (1.0 - s)) / ((1.0 + beta_self * s) * (1.0 + beta_common * s))


def _edge_dgap(beta_self, beta_common, s):
    """dΔ/ds（闭式）：ρ'(s) = (1+β)/(1+βs)²，Δ' = ρ'_c − ρ'_self。"""
    d = beta_common - beta_self
    if d == 0.0:
        return 0.0
    a, b = beta_self, beta_common
    den = ((1.0 + a * s) * (1.0 + b * s)) ** 2
    return d * ((1.0 - 2.0 * s) * (1.0 + a * s) * (1.0 + b * s)
                - (s - s * s) * (a * (1.0 + b * s) + b * (1.0 + a * s))) / den


def _edge_gap_iv(beta_self, beta_common, s):
    """Δ(s) 的区间版（u、v 是区间 → 先算标量再包，θ 由 s 组成就够用）。"""
    d = beta_common - beta_self
    if d == 0.0:
        return _Iv(0.0, 0.0)
    one = _Iv(1.0, 1.0)
    num = s.mul(one.sub(s))
    den = one.add(_iv(beta_self).mul(s)).mul(one.add(_iv(beta_common).mul(s)))
    return _iv(d).mul(num).div(den)


def _edge_dgap_iv(beta_self, beta_common, s):
    """dΔ/ds 的区间版。"""
    d = beta_common - beta_self
    if d == 0.0:
        return _Iv(0.0, 0.0)
    a, b = beta_self, beta_common
    one = _Iv(1.0, 1.0)
    sa = one.add(_iv(a).mul(s))
    sb = one.add(_iv(b).mul(s))
    num = one.sub(_iv(2.0).mul(s)).mul(sa).mul(sb) \
        .sub(s.sub(s.mul(s)).mul(_iv(a).mul(sb).add(_iv(b).mul(sa))))
    den = sa.mul(sb)
    return _iv(d).mul(num).div(den.mul(den))


def _edge_gap_bound_cm(beta_a, beta_b, length):
    """sup_{s∈[0,1]} |Δ(s)| 的**解析上界**（用于判定两条边参数化是否已相同）。"""
    d = abs(beta_a - beta_b)
    if d == 0.0:
        return 0.0
    if beta_a * beta_b >= 0.0:
        gmin = min(1.0, (1.0 + beta_a) * (1.0 + beta_b))
    else:
        gmin = 1.0
    if gmin <= 0.0:
        return math.inf
    return d / (4.0 * gmin) * length


class _Edge(object):
    """一条**共享边**的公共参数化：两端点 a / b 由相邻两片共用，ρ 用同一条 β_c。

    单片自己那条单应矩阵的边参数化 β_self 记在引用它的片里（同一个 key 的两片 β 可能不同）；
    β_c 相同 → 两边已经逐点同参（无需校正，live False）；否则公共边 = 仿射弦（β_c = 0），
    两片各自用 Δ = ρ_c − ρ_self 把闭式单应矩阵搬到这条弦上（live True）。
    """
    __slots__ = ("key", "a", "b", "d", "beta_c", "live", "label")

    def __init__(self, key, a, b, beta_c, label):
        self.key = key
        self.a = a
        self.b = b
        self.d = (b[0] - a[0], b[1] - a[1])
        self.beta_c = beta_c
        self.live = False
        self.label = label


def _edge_length(edge):
    return math.hypot(edge.d[0], edge.d[1])


def _edge_point(edge, s):
    """公共边上的点（目标 u/v → 源 cm）。s = 0 / 1 时**精确**返回两端点。"""
    if s == 0.0:
        return edge.a
    if s == 1.0:
        return edge.b
    r = _edge_rho(edge.beta_c, s)
    return (edge.a[0] + r * edge.d[0], edge.a[1] + r * edge.d[1])


def _cell_point(cell, u, v):
    """校正后的反采样映射：目标单位正方形 (u, v) → 源 (x_cm, y_cm)。

    四角直接返回共享端点（位相同）；在边上返回该边公共参数化的点（也是位相同）；内部 =
    闭式单应矩阵 + 四条边的连续修正。修正项在边端点处系数为 0，四角固定不动。
    """
    eb, et, el, er = cell["edges"]
    if u == 0.0:
        if v == 0.0:
            return eb[0].a
        if v == 1.0:
            return et[0].a
    elif u == 1.0:
        if v == 0.0:
            return eb[0].b
        if v == 1.0:
            return et[0].b
    if v == 0.0:
        return _edge_point(eb[0], u)
    if v == 1.0:
        return _edge_point(et[0], u)
    if u == 0.0:
        return _edge_point(el[0], v)
    if u == 1.0:
        return _edge_point(er[0], v)
    h00, h01, h02, h10, h11, h12, h20, h21 = cell["h"]
    wq = h20 * u + h21 * v + 1.0
    sx = (h00 * u + h01 * v + h02) / wq
    sy = (h10 * u + h11 * v + h12) / wq
    for idx, edge, beta_self in cell["live"]:
        if idx == 0:
            wgt, s = 1.0 - v, u
        elif idx == 1:
            wgt, s = v, u
        elif idx == 2:
            wgt, s = 1.0 - u, v
        else:
            wgt, s = u, v
        g = _edge_gap(beta_self, edge.beta_c, s)
        dx, dy = edge.d
        sx += wgt * g * dx
        sy += wgt * g * dy
    return (sx, sy)


def _cell_jacobian(cell, u, v):
    """(∂x/∂u, ∂x/∂v, ∂y/∂u, ∂y/∂v)：校正映射的解析雅可比（cm / 目标单位正方形）。

    修正项 (1−v)·Δ(u)·d 的导数：u 方向 (1−v)·Δ'(u)·d、v 方向 −Δ(u)·d（上边同理，权重 v）；
    竖直边按 (1−u)·Δ(v)·d / u·Δ(v)·d 展开 —— 权重跟着它依赖的那个坐标走。
    """
    h00, h01, h02, h10, h11, h12, h20, h21 = cell["h"]
    wq = h20 * u + h21 * v + 1.0
    nx = h00 * u + h01 * v + h02
    ny = h10 * u + h11 * v + h12
    w2 = wq * wq
    xu = (h00 * wq - nx * h20) / w2
    xv = (h01 * wq - nx * h21) / w2
    yu = (h10 * wq - ny * h20) / w2
    yv = (h11 * wq - ny * h21) / w2
    eb, et, el, er = cell["edges"]
    e, b_self = eb                        # 下边：s = u，权重 1 − v
    if e.live:
        g = _edge_gap(b_self, e.beta_c, u)
        gp = _edge_dgap(b_self, e.beta_c, u)
        xu += (1.0 - v) * gp * e.d[0]
        yu += (1.0 - v) * gp * e.d[1]
        xv -= g * e.d[0]
        yv -= g * e.d[1]
    e, b_self = et                        # 上边：s = u，权重 v
    if e.live:
        g = _edge_gap(b_self, e.beta_c, u)
        gp = _edge_dgap(b_self, e.beta_c, u)
        xu += v * gp * e.d[0]
        yu += v * gp * e.d[1]
        xv += g * e.d[0]
        yv += g * e.d[1]
    e, b_self = el                        # 左边：s = v，权重 1 − u
    if e.live:
        g = _edge_gap(b_self, e.beta_c, v)
        gp = _edge_dgap(b_self, e.beta_c, v)
        xu -= g * e.d[0]
        yu -= g * e.d[1]
        xv += (1.0 - u) * gp * e.d[0]
        yv += (1.0 - u) * gp * e.d[1]
    e, b_self = er                        # 右边：s = v，权重 u
    if e.live:
        g = _edge_gap(b_self, e.beta_c, v)
        gp = _edge_dgap(b_self, e.beta_c, v)
        xu += g * e.d[0]
        yu += g * e.d[1]
        xv += u * gp * e.d[0]
        yv += u * gp * e.d[1]
    return (xu, xv, yu, yv)


def _cell_det(cell, u, v):
    """局部雅可比行列式（cm² / 目标单位正方形）：正 = 定向保持。"""
    xu, xv, yu, yv = _cell_jacobian(cell, u, v)
    return xu * yv - xv * yu


def plan_det(cell, u, v):
    """对外别名：校正映射在 (u, v) 的雅可比行列式。"""
    return _cell_det(cell, float(u), float(v))


def plan_point(cell, u, v):
    """对外别名：校正映射 (u, v) → 源 (x_cm, y_cm)。"""
    return _cell_point(cell, float(u), float(v))


def plan_edge_point(edge_slot, s):
    """对外别名：共享边上参数 s ∈ [0, 1] 的点（相邻两片拿到的点逐位相同）。"""
    return _edge_point(edge_slot[0], float(s))


# ---------------------------------------------------------------- 区间版（定向证书）

def _cell_jacobian_iv(cell, ub, vb):
    one = _Iv(1.0, 1.0)
    h = cell["h"]
    h20, h21 = _iv(h[6]), _iv(h[7])
    wq = h20.mul(ub).add(h21.mul(vb)).add(one)
    nx = _iv(h[0]).mul(ub).add(_iv(h[1]).mul(vb)).add(_iv(h[2]))
    ny = _iv(h[3]).mul(ub).add(_iv(h[4]).mul(vb)).add(_iv(h[5]))
    w2 = wq.mul(wq)
    xu = _iv(h[0]).mul(wq).sub(nx.mul(h20)).div(w2)
    xv = _iv(h[1]).mul(wq).sub(nx.mul(h21)).div(w2)
    yu = _iv(h[3]).mul(wq).sub(ny.mul(h20)).div(w2)
    yv = _iv(h[4]).mul(wq).sub(ny.mul(h21)).div(w2)
    eb, et, el, er = cell["edges"]
    e, b_self = eb
    if e.live:
        g = _edge_gap_iv(b_self, e.beta_c, ub)
        gp = _edge_dgap_iv(b_self, e.beta_c, ub)
        w = one.sub(vb)
        xu = xu.add(w.mul(gp).mul(_iv(e.d[0])))
        yu = yu.add(w.mul(gp).mul(_iv(e.d[1])))
        xv = xv.sub(g.mul(_iv(e.d[0])))
        yv = yv.sub(g.mul(_iv(e.d[1])))
    e, b_self = et
    if e.live:
        g = _edge_gap_iv(b_self, e.beta_c, ub)
        gp = _edge_dgap_iv(b_self, e.beta_c, ub)
        xu = xu.add(vb.mul(gp).mul(_iv(e.d[0])))
        yu = yu.add(vb.mul(gp).mul(_iv(e.d[1])))
        xv = xv.add(g.mul(_iv(e.d[0])))
        yv = yv.add(g.mul(_iv(e.d[1])))
    e, b_self = el
    if e.live:
        g = _edge_gap_iv(b_self, e.beta_c, vb)
        gp = _edge_dgap_iv(b_self, e.beta_c, vb)
        w = one.sub(ub)
        xu = xu.sub(g.mul(_iv(e.d[0])))
        yu = yu.sub(g.mul(_iv(e.d[1])))
        xv = xv.add(w.mul(gp).mul(_iv(e.d[0])))
        yv = yv.add(w.mul(gp).mul(_iv(e.d[1])))
    e, b_self = er
    if e.live:
        g = _edge_gap_iv(b_self, e.beta_c, vb)
        gp = _edge_dgap_iv(b_self, e.beta_c, vb)
        xu = xu.add(g.mul(_iv(e.d[0])))
        yu = yu.add(g.mul(_iv(e.d[1])))
        xv = xv.add(ub.mul(gp).mul(_iv(e.d[0])))
        yv = yv.add(ub.mul(gp).mul(_iv(e.d[1])))
    return (xu, xv, yu, yv)


def _cell_det_iv(cell, ub, vb):
    xu, xv, yu, yv = _cell_jacobian_iv(cell, ub, vb)
    return xu.mul(yv).sub(xv.mul(yu))


def _homography_det_bound(cell):
    """纯单应（无活校正边）的 det 下界：det(H)/w³，w 在四角取最大（w 是 (u, v) 的仿射正函数）。"""
    h = cell["h"]
    det = _det3(h)
    ws = (1.0, 1.0 + h[6], 1.0 + h[7], 1.0 + h[6] + h[7])
    wmax = max(ws)
    if det <= 0.0 or wmax <= 0.0:
        return -math.inf
    return det / (wmax * wmax * wmax)


def _certify_cell(cell, max_depth=_CERT_MAX_DEPTH, max_boxes=_CERT_MAX_BOXES, min_depth=0):
    """一片的**定向证书**：自适应区间细分证明 det(∂S/∂(u,v)) 在整片上 > 0。

    返回 dict(ok, status, det_min, boxes, depth, label)。status：
      * "ok" / "ok_homography"：整片保定向，det_min 是拿到的下界；
      * "fold"：某个子块 det 上界 ≤ 0（该块整体反向，必然折叠）；
      * "unknown"：细分到 max_depth 仍有子块区间跨 0（无法证明，按 spec 拒绝）；
      * "budget"：块数超过 max_boxes。
    """
    label = cell["label"]
    live = [e for e, _b in cell["edges"] if e.live]
    if not live:
        d = _homography_det_bound(cell)
        if d <= 0.0:
            return {"ok": False, "status": "fold", "det_min": d, "boxes": 0,
                    "depth": 0, "label": label}
        return {"ok": True, "status": "ok_homography", "det_min": d, "boxes": 0,
                "depth": 0, "label": label}
    stack = [(0.0, 0.0, 1.0, 1.0, 0)]
    boxes = 0
    best = math.inf
    deepest = 0
    while stack:
        u0, v0, u1, v1, depth = stack.pop()
        boxes += 1
        if boxes > max_boxes:
            return {"ok": False, "status": "budget", "det_min": best, "boxes": boxes,
                    "depth": deepest, "label": label}
        det = _cell_det_iv(cell, _Iv(u0, u1), _Iv(v0, v1))
        if det.lo > 0.0 and depth >= min_depth:
            if det.lo < best:
                best = det.lo
            if depth > deepest:
                deepest = depth
            continue
        if det.hi <= 0.0:
            return {"ok": False, "status": "fold", "det_min": det.hi, "boxes": boxes,
                    "depth": max(depth, deepest), "label": label}
        if depth >= max_depth:
            return {"ok": False, "status": "unknown", "det_min": det.lo, "boxes": boxes,
                    "depth": depth, "label": label}
        um = 0.5 * (u0 + u1)
        vm = 0.5 * (v0 + v1)
        d1 = depth + 1
        stack.append((u0, v0, um, vm, d1))
        stack.append((um, v0, u1, vm, d1))
        stack.append((u0, vm, um, v1, d1))
        stack.append((um, vm, u1, v1, d1))
    # det_min 是**保守下界**：区间算术在可分性差的片（薄帽区、跨片的活校正边）上会比真实最小值
    # 小 3–5 倍。要更紧的诊断值，用 min_depth=4 之类再跑一次（块数按 4^depth 涨）。
    return {"ok": True, "status": "ok", "det_min": best, "boxes": boxes,
            "depth": deepest, "label": label}


def _live_edge_names(cell):
    names = []
    for e, _b in cell["edges"]:
        if e.live:
            names.append(e.label)
    return names


def plan_certify(plan, max_depth=_CERT_MAX_DEPTH, max_boxes=_CERT_MAX_BOXES,
                 min_depth=0, raise_on_error=False):
    """整张拉直计划的定向证书（spec §3 共享边条款）：逐片证明校正后的反采样映射保定向。

    raise_on_error=True 时第一个失败片直接抛 RuntimeError，消息点名该片与它的活共享边。
    """
    report = []
    ok = True
    det_min = math.inf
    boxes = 0
    for cell in plan["cells"]:
        r = _certify_cell(cell, max_depth=max_depth, max_boxes=max_boxes,
                          min_depth=min_depth)
        boxes += r["boxes"]
        report.append(r)
        if not r["ok"]:
            ok = False
            if raise_on_error:
                hint = {"fold": "反采样映射在该片上折叠（det 处处 ≤ 0）",
                        "unknown": "细分到第 %d 层仍有子块 det 区间跨 0，无法证明保定向" % max_depth,
                        "budget": "定向证书的评估块数超过 %d" % max_boxes}[r["status"]]
                raise RuntimeError(
                    "%s 的目标定向无法保证：%s；共享边 %s。目标行拉直要求反采样映射在整片"
                    "（含共享边）上保持正定向（spec §3），请检查该片的源锚点 / 目标行高度。"
                    % (cell["label"], hint, "、".join(_live_edge_names(cell)) or "无"))
        else:
            if r["det_min"] < det_min:
                det_min = r["det_min"]
    return {"ok": ok, "cells": report, "det_min": det_min if ok else -math.inf,
            "boxes": boxes}


def _plan_rows_in(y0, y1, ppc):
    """目标区间 [y0, y1) 占的输出行号区间 [r0, r1)：行中心 (r + 0.5)/ppc ∈ [y0, y1)。"""
    r0 = int(math.ceil(y0 * ppc - 0.5))
    r1 = int(math.ceil(y1 * ppc - 0.5))
    return r0, r1


def _lane_columns(intervals, out_w):
    """道的目标 x 区间 → 像素列边界（末位钉在 out_w，每道至少 1 px）。"""
    px = [0]
    for _x0, x1 in intervals[:-1]:
        px.append(int(round(x1 * out_w / intervals[-1][1])))
    px.append(out_w)
    for i in range(1, len(px) - 1):
        if px[i] <= px[i - 1]:
            px[i] = px[i - 1] + 1
    if px[-2] >= out_w:
        raise RuntimeError("输出宽度 %d px 装不下 %d 条泳道（每条至少要 1 px）：请提高 out_px_per_cm"
                           % (out_w, len(intervals)))
    return px


def _bind_edge(reg, key, a, b, beta_self, label, cell_label):
    """把一片的一条边登记到共享边表：端点必须逐位相同；两边参数化不同就改用公共仿射弦。"""
    e = reg.get(key)
    if e is None:
        e = _Edge(key, a, b, beta_self, label)
        reg[key] = e
        return e
    if (abs(e.a[0] - a[0]) > _EDGE_SAME_CM or abs(e.a[1] - a[1]) > _EDGE_SAME_CM
            or abs(e.b[0] - b[0]) > _EDGE_SAME_CM or abs(e.b[1] - b[1]) > _EDGE_SAME_CM):
        raise RuntimeError("%s 与 %s 共用同一条目标边，但端点不一致：%r…%r / %r…%r"
                           % (cell_label, e.label, e.a, e.b, a, b))
    if not e.live:
        gap = _edge_gap_bound_cm(e.beta_c, beta_self, _edge_length(e))
        if gap > _EDGE_SAME_CM:
            e.beta_c = 0.0             # 公共边 = 仿射弦，两片各自做边界修正
            e.live = True
    return e


def _make_cell(lane_idx, kind, slice_no, y0, y1, quad, label, reg, key_v0, key_v1,
               seg, edge_labels):
    """一片（帽区或 body 第 k 片）→ cell dict；四条边登记进共享边表（同一条边只有一份）。"""
    h = _quad_matrix(quad, label)
    q00, q10, q11, q01 = quad
    h20, h21 = h[6], h[7]
    l_v0, l_v1, l_u0, l_u1 = edge_labels
    e_v0 = _bind_edge(reg, ("h", lane_idx, key_v0), q00, q10, h20 / 1.0, l_v0, label)
    e_v1 = _bind_edge(reg, ("h", lane_idx, key_v1), q01, q11, h20 / (1.0 + h21), l_v1, label)
    e_u0 = _bind_edge(reg, ("v", lane_idx, seg), q00, q01, h21 / 1.0, l_u0, label)
    e_u1 = _bind_edge(reg, ("v", lane_idx + 1, seg), q10, q11,
                      h21 / (1.0 + h20), l_u1, label)
    edges = ((e_v0, h20 / 1.0), (e_v1, h20 / (1.0 + h21)),
             (e_u0, h21 / 1.0), (e_u1, h21 / (1.0 + h20)))
    return {"lane": lane_idx + 1, "kind": kind, "slice": slice_no,
            "y0": y0, "y1": y1, "quad": quad, "h": h, "label": label,
            "edges": edges}


def _refresh_live(cells):
    """把每片的活校正边缓存成 (边序号, 边, 本片参数 β) —— 逐像素循环里不再现搭元组。

    一条共享边要等**两侧**的片都绑好才知道要不要活校正（参数化不一致才活），所以这个缓存
    必须在所有片建完之后统一刷一次；之后改 edge.live 的话也要再调它。
    """
    for cell in cells:
        cell["live"] = tuple((i, e, b) for i, (e, b) in enumerate(cell["edges"]) if e.live)
    return cells


def target_rows_plan(separators, target_y_cm, out_px_per_cm=None,
                     out_height_px=None, out_width_px=None, gel_width_cm=None,
                     certify=True):
    """目标行拉直计划（spec §3）：n 条泳道 + n+1 条共享分隔线 + K 个物理目标高度。

    返回 dict：
      * y_top / y_bot / h_out_cm：目标行首 / 末（cm），h_out_cm = y_bot；
      * x_intervals / w_out_cm：按道累加的 [x0, x1)（cm），W_i 取道顶边宽度；
      * out_w_px / out_h_px：实际输出栅格；nominal_ppc 是**标称** px/cm（mapping_version 用它
        推 out_h，见 lane_mapping._out_height）；ppc_x = out_w_px / w_out_cm、ppc_y = out_h_px /
        y_bot 是实际栅格比例（两者因取整而略不同 —— 渲染与面积因子都必须用实际值）；
      * lanes[i]：{x0, x1, px0, px1, cells, y1s}（px0 含、px1 不含；cells 按目标 y 连续排好）；
      * cells：所有片（含帽区），逐片带 h / 四条边 / 定向证书所需的全部信息；
      * edges：共享边表 {key: _Edge}。

    certify=True（默认）时逐片跑定向证书（见 plan_certify），任何一片折叠或证不出来都抛
    RuntimeError 并点名该片与共享边 —— 不猜、不 clamp、不部分提交。
    """
    if not isinstance(separators, (list, tuple)) or len(separators) < 2:
        raise RuntimeError("separators 至少要有 2 条分隔线（1 条泳道），收到 %r"
                           % (separators,))
    seps = []
    k_anchors = None
    for i, sep in enumerate(separators):
        xs, ys = _check_points(sep, "第 %d 条分隔线" % (i + 1))
        if k_anchors is None:
            k_anchors = len(xs)
        elif len(xs) != k_anchors:
            raise RuntimeError("第 %d 条分隔线有 %d 个锚点，第 1 条有 %d 个：目标行拉直要求"
                               "所有分隔线锚点数一致（按序号配对）"
                               % (i + 1, len(xs), k_anchors))
        seps.append((xs, ys))
    if k_anchors < 2:
        raise RuntimeError("分隔线至少要有 2 个锚点（收到 %d）" % k_anchors)
    rows = []
    for i, v in enumerate(target_y_cm):
        try:
            v = float(v)
        except (TypeError, ValueError):
            raise RuntimeError("target_y_cm[%d] 不是数字：%r" % (i, target_y_cm[i]))
        if v != v or v in (math.inf, -math.inf):
            raise RuntimeError("target_y_cm[%d] 不是有限值：%r" % (i, target_y_cm[i]))
        rows.append(v)
    if len(rows) != k_anchors:
        raise RuntimeError("target_y_cm 有 %d 个高度，分隔线有 %d 个锚点：必须一一对应"
                           % (len(rows), k_anchors))
    if rows[0] < 0.0:
        raise RuntimeError("第一个目标高度必须 ≥ 0（收到 %.6f cm）：目标图从 y = 0 开始" % rows[0])
    for j in range(1, len(rows)):
        if rows[j] <= rows[j - 1]:
            raise RuntimeError("目标高度必须严格递增：第 %d 个 %.6f ≥ 第 %d 个 %.6f"
                               % (j + 1, rows[j], j, rows[j - 1]))
    y_top, y_bot = rows[0], rows[-1]
    if y_bot <= 0.0:
        raise RuntimeError("最后一个目标高度必须 > 0（收到 %.6f cm）" % y_bot)
    intervals = []
    x_acc = 0.0
    for i in range(len(seps) - 1):
        wid = abs(seps[i + 1][0][0] - seps[i][0][0])
        if wid <= 0.0:
            raise RuntimeError("第 %d 道的顶边宽度 %.6f cm ≤ 0：相邻两条分隔线在首个锚点重合"
                               % (i + 1, wid))
        intervals.append((x_acc, x_acc + wid))
        x_acc += wid
    w_out = x_acc
    if out_px_per_cm is None:
        if out_height_px is None or out_width_px is None:
            raise RuntimeError("out_px_per_cm 省略时必须同时给 out_height_px 与 out_width_px")
        nominal = float(out_height_px) / y_bot
    else:
        nominal = float(out_px_per_cm)
        if nominal != nominal or nominal <= 0.0 or nominal == math.inf:
            raise RuntimeError("out_px_per_cm 必须 > 0（收到 %r）" % (out_px_per_cm,))
    out_h = max(1, int(round(y_bot * nominal))) if out_height_px is None else int(out_height_px)
    out_w = max(1, int(round(w_out * nominal))) if out_width_px is None else int(out_width_px)
    if out_h <= 0 or out_w <= 0:
        raise RuntimeError("输出栅格尺寸必须为正：%d × %d px" % (out_w, out_h))
    if nominal <= 0.0:
        raise RuntimeError("由输出高度反推的标称分辨率 %.9g px/cm ≤ 0" % nominal)
    ppc_y = out_h / y_bot
    ppc_x = out_w / w_out
    for j in range(1, k_anchors):
        r0, r1 = _plan_rows_in(rows[j - 1], rows[j], ppc_y)
        if r1 <= r0:
            raise RuntimeError("第 %d 片目标区间 [%.6f, %.6f) 在 %d px 输出（%.6f px/cm）里"
                               "没有完整分配一行：请调整目标高度或提高输出分辨率"
                               % (j, rows[j - 1], rows[j], out_h, ppc_y))
    cap = y_top > _TARGET_EPS_CM
    if cap:
        r0, r1 = _plan_rows_in(0.0, y_top, ppc_y)
        if r1 <= r0:
            raise RuntimeError("帽区目标区间 [0, %.6f) 在 %d px 输出（%.6f px/cm）里没有"
                               "完整分配一行" % (y_top, out_h, ppc_y))
    cols = _lane_columns(intervals, out_w)
    reg = {}
    lanes = []
    cells = []
    for i in range(len(seps) - 1):
        lxs, lys = seps[i]
        rxs, rys = seps[i + 1]
        lane_cells = []
        if cap:
            lx = _top_extrapolation(lxs, lys, gel_width_cm)
            rx = _top_extrapolation(rxs, rys, gel_width_cm)
            quad = ((lx, 0.0), (rx, 0.0), (rxs[0], rys[0]), (lxs[0], lys[0]))
            label = "第 %d 道帽区（y ∈ [0, %.6f)）" % (i + 1, y_top)
            cell = _make_cell(i, "cap", 0, 0.0, y_top, quad, label, reg,
                              -1, 0, 0,
                              ("第 %d 道目标图上边" % (i + 1),
                               "第 %d 道第 1 行锚点横边" % (i + 1),
                               "分隔线 %d 帽区段" % (i + 1),
                               "分隔线 %d 帽区段" % (i + 2)))
            lane_cells.append(cell)
        for k in range(1, k_anchors):
            quad = ((lxs[k - 1], lys[k - 1]), (rxs[k - 1], rys[k - 1]),
                    (rxs[k], rys[k]), (lxs[k], lys[k]))
            label = "第 %d 道第 %d 片（y ∈ [%.6f, %.6f)）" % (i + 1, k, rows[k - 1], rows[k])
            cell = _make_cell(i, "body", k, rows[k - 1], rows[k], quad, label, reg,
                              k - 1, k, k,
                              ("第 %d 道第 %d 行锚点横边" % (i + 1, k),
                               "第 %d 道第 %d 行锚点横边" % (i + 1, k + 1),
                               "分隔线 %d 第 %d 段" % (i + 1, k),
                               "分隔线 %d 第 %d 段" % (i + 2, k)))
            lane_cells.append(cell)
        lanes.append({"x0": intervals[i][0], "x1": intervals[i][1],
                      "px0": cols[i], "px1": cols[i + 1],
                      "cells": lane_cells,
                      "y1s": [c["y1"] for c in lane_cells]})
        cells.extend(lane_cells)
    _refresh_live(cells)                       # 共享边的 liveness 要等两侧都绑完才知道
    plan = {"y_top": y_top, "y_bot": y_bot, "h_out_cm": y_bot,
            "x_intervals": intervals, "w_out_cm": w_out,
            "out_w_px": out_w, "out_h_px": out_h,
            "nominal_ppc": nominal, "ppc_x": ppc_x, "ppc_y": ppc_y,
            "anchor_count": k_anchors, "target_y_cm": rows,
            "cap": cap, "lanes": lanes, "cells": cells, "edges": reg}
    if certify:
        plan_certify(plan, raise_on_error=True)
    return plan


def _cell_at(lane, y_cm):
    """目标行 y_cm 落在该道的哪一片（片按 y 连续排好；最后一格兜住底行）。"""
    cells = lane["cells"]
    for cell in cells:
        if y_cm < cell["y1"]:
            return cell
    return cells[-1]


def _uv_in(cell, lane, x_px, y_cm, ppc_x, ppc_y):
    """像素列 + 目标行 → 该片的 (u, v)；u 用实际栅格比例（ppc_x），与渲染逐位一致。"""
    u = ((x_px + 0.5) / ppc_x - lane["x0"]) / (lane["x1"] - lane["x0"])
    y0, y1 = cell["y0"], cell["y1"]
    v = (y_cm - y0) / (y1 - y0)
    if v < 0.0:
        v = 0.0
    elif v > 1.0:
        v = 1.0
    return u, v


def plan_rows(plan):
    """分析窗 (iy0, out_h)：从第一个行中心 ≥ y_top 的输出行到底行（与 profiles 口径一致）。"""
    out_h = plan["out_h_px"]
    ppc_y = plan["ppc_y"]
    iy0 = int(math.ceil(plan["y_top"] * ppc_y - 0.5))
    if iy0 < 0:
        iy0 = 0
    if iy0 > out_h - 1:
        iy0 = out_h - 1
    return iy0, out_h


def plan_meta(plan):
    """(y_top, y_bot, x_intervals, w_out_cm, h_out_cm, ppc_x, ppc_y, out_w_px, out_h_px)。"""
    return (plan["y_top"], plan["y_bot"], list(plan["x_intervals"]), plan["w_out_cm"],
            plan["h_out_cm"], plan["ppc_x"], plan["ppc_y"], plan["out_w_px"], plan["out_h_px"])


def rectify_plan_rgb(rgb, w, h, src_px_per_cm, plan):
    """按目标行拉直计划把整张胶拉直成 RGBA（spec §3/§3.2：渲染与面积因子共用同一张实际映射）。

    每个输出像素 (ix, iy)：y_cm = (iy + 0.5)/ppc_y，u = ((ix + 0.5)/ppc_x − x_i0)/W_i，
    再取该道该片的 v；源点 = 校正后的反采样映射（plan_point），换算成源像素后**先 clamp
    再双线性采样**，alpha 恒为 255。ppc_x / ppc_y 是**实际**栅格比例（不是标称值）：
    输出宽高由计划给出时，两者可以相差不到 1 px，必须各用各的。
    """
    w, h = int(w), int(h)
    ppc = float(src_px_per_cm)
    if w <= 0 or h <= 0:
        raise RuntimeError("源图尺寸必须为正：w=%r h=%r" % (w, h))
    if ppc <= 0.0:
        raise RuntimeError("src_px_per_cm 必须 > 0（收到 %r）" % (src_px_per_cm,))
    if len(rgb) < w * h * 3:
        raise RuntimeError("RGB 缓冲区长度 %d < w*h*3 = %d（需要 P6 PPM 的裸数据）"
                           % (len(rgb), w * h * 3))
    out_w, out_h = plan["out_w_px"], plan["out_h_px"]
    ppc_x, ppc_y = plan["ppc_x"], plan["ppc_y"]
    rgba = bytearray(out_w * out_h * 4)
    lanes = plan["lanes"]
    for iy in range(out_h):
        y_cm = (iy + 0.5) / ppc_y
        row = iy * out_w * 4
        for lane in lanes:
            cell = _cell_at(lane, y_cm)
            y0, y1 = cell["y0"], cell["y1"]
            v = (y_cm - y0) / (y1 - y0)
            if v < 0.0:
                v = 0.0
            elif v > 1.0:
                v = 1.0
            dw = lane["x1"] - lane["x0"]
            o = row + lane["px0"] * 4
            for ix in range(lane["px0"], lane["px1"]):
                u = ((ix + 0.5) / ppc_x - lane["x0"]) / dw
                sx, sy = _cell_point(cell, u, v)
                r, g, b = _bilinear_rgb_clamped(rgb, w, h, sx * ppc - 0.5, sy * ppc - 0.5)
                rgba[o] = r
                rgba[o + 1] = g
                rgba[o + 2] = b
                rgba[o + 3] = 255
                o += 4
    return out_w, out_h, bytes(rgba)


def plan_area_factors(plan, lane_no):
    """第 lane_no 道逐输出行（y_top 起的分析窗）的面积补偿因子列表（spec §3.2）。

    J(y) = mean_cols[ det(∂S/∂(u,v)) ] / (W_i·Δy_片)：分子是同一片、同一像素中心、同一张
    实际映射的解析雅可比行列式；分母是目标条带的物理面积。纯单应片退化为 |det H|/(W·Δy·w³)。
    """
    n = int(lane_no)
    if n < 1 or n > len(plan["lanes"]):
        raise RuntimeError("lane_no 越界：%d（共 %d 条泳道）" % (n, len(plan["lanes"])))
    lane = plan["lanes"][n - 1]
    iy0, out_h = plan_rows(plan)
    ppc_x, ppc_y = plan["ppc_x"], plan["ppc_y"]
    dw = lane["x1"] - lane["x0"]
    px0, px1 = lane["px0"], lane["px1"]
    ncols = px1 - px0
    us = [((ix + 0.5) / ppc_x - lane["x0"]) / dw for ix in range(px0, px1)]

    out = []
    cur_cell = None
    for iy in range(iy0, out_h):
        y_cm = (iy + 0.5) / ppc_y
        cell = _cell_at(lane, y_cm)
        if cell is not cur_cell:
            cur_cell = cell
            h00, h01, h02, h10, h11, h12, h20, h21 = cell["h"]
            eb, et, el, er = cell["edges"]
            eb_e, eb_b = eb
            et_e, et_b = et
            el_e, el_b = el
            er_e, er_b = er
            eb_live, et_live = eb_e.live, et_e.live
            el_live, er_live = el_e.live, er_e.live
            any_live = eb_live or et_live or el_live or er_live
            if not any_live:
                det_h = (h00 * (h11 - h12 * h21)
                         - h01 * (h10 - h12 * h20)
                         + h02 * (h10 * h21 - h11 * h20))
            else:
                # 水平边（下/上）只依赖 u，按片预计算一次；竖直边（左/右）只依赖 v，按行算一次
                if eb_live:
                    eb_dx, eb_dy = eb_e.d
                    eb_g = [_edge_gap(eb_b, eb_e.beta_c, u) for u in us]
                    eb_gp = [_edge_dgap(eb_b, eb_e.beta_c, u) for u in us]
                if et_live:
                    et_dx, et_dy = et_e.d
                    et_g = [_edge_gap(et_b, et_e.beta_c, u) for u in us]
                    et_gp = [_edge_dgap(et_b, et_e.beta_c, u) for u in us]
                if el_live:
                    el_dx, el_dy = el_e.d
                if er_live:
                    er_dx, er_dy = er_e.d
                b1 = h01 * h20 - h00 * h21
                b0 = h01 - h02 * h21
                d1 = h11 * h20 - h10 * h21
                d0 = h11 - h12 * h21
            cell_y0 = cell["y0"]
            cell_dy = cell["y1"] - cell_y0
            inv_denom = 1.0 / (ncols * dw * cell_dy)

        v = (y_cm - cell_y0) / cell_dy
        if v < 0.0:
            v = 0.0
        elif v > 1.0:
            v = 1.0

        wq0 = h21 * v + 1.0
        if not any_live:
            acc = 0.0
            for u in us:
                wq = h20 * u + wq0
                acc += det_h / (wq * wq * wq)
        else:
            a_num = h00 * wq0 - (h01 * v + h02) * h20
            c_num = h10 * wq0 - (h11 * v + h12) * h20
            xu_v = yu_v = xv_v0 = yv_v0 = xv_vu = yv_vu = 0.0
            if el_live:
                gl = _edge_gap(el_b, el_e.beta_c, v)
                gpl = _edge_dgap(el_b, el_e.beta_c, v)
                xu_v -= gl * el_dx
                yu_v -= gl * el_dy
                xv_v0 += gpl * el_dx
                yv_v0 += gpl * el_dy
                xv_vu -= gpl * el_dx
                yv_vu -= gpl * el_dy
            if er_live:
                gr = _edge_gap(er_b, er_e.beta_c, v)
                gpr = _edge_dgap(er_b, er_e.beta_c, v)
                xu_v += gr * er_dx
                yu_v += gr * er_dy
                xv_vu += gpr * er_dx
                yv_vu += gpr * er_dy
            omv = 1.0 - v
            acc = 0.0
            for idx, u in enumerate(us):
                wq = h20 * u + wq0
                inv_w2 = 1.0 / (wq * wq)
                xu = a_num * inv_w2 + xu_v
                yu = c_num * inv_w2 + yu_v
                xv = (b1 * u + b0) * inv_w2 + xv_v0 + xv_vu * u
                yv = (d1 * u + d0) * inv_w2 + yv_v0 + yv_vu * u
                if eb_live:
                    g, gp = eb_g[idx], eb_gp[idx]
                    xu += omv * gp * eb_dx
                    yu += omv * gp * eb_dy
                    xv -= g * eb_dx
                    yv -= g * eb_dy
                if et_live:
                    g, gp = et_g[idx], et_gp[idx]
                    xu += v * gp * et_dx
                    yu += v * gp * et_dy
                    xv += g * et_dx
                    yv += g * et_dy
                acc += xu * yv - xv * yu
        out.append(acc * inv_denom)
    return out
