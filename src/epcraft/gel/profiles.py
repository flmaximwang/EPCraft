#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 Workbench 出分析：每条泳道的一维灰度剖面、条带、marker 标定、分子量（spec §7）。

输入只有两样：workbench 模型（cm，胶面左上角为原点）和文档里那张胶面图（PNG 字节）。
render（探测出来的线）和 sync（用户改过的线）走同一份代码。

1. 剖面：积分窗 [top, bottom] 内每一像素行，取 x ∈ [L(y), R(y)] 的平均灰度（列中心落在区间里的像素）。
   泳道通常是矩形（L、R 是全窗常数），也可以是梯形：分隔线不竖直时，L/R 随 y 线性变化
   （sample_lane 逐行插值；矩形泳道退回同一次 span，算术与旧版逐位相同）。
2. 基线与墨量：沿用 stage 3 实测调好的 top-hat —— 基线 = 宽窗滑动均值，ink = 基线 − 灰度
   （越暗越大）；窗宽、平滑、最小峰距改用 cm 表示，所以与胶面图的分辨率无关。
3. 条带：平滑后原始灰度的局部变暗，**局部**显著度（比两侧浅点深多少）≥ K_NOISE × 该泳道背景噪声，
   **没有绝对墨量下限**（失效报告 §6 P2-2：本批样品带只深 3–4 灰度级，绝对阈值会把整条淡道丢掉）。
   两端留一段不取峰：top-hat 的基线在剖面端点被截断（conventions §2c 的老坑）。
4. 标定：`band <MW>` 线的 y ↔ MW，**只做相邻两点之间的 log10(MW) 线性插值**（不做全局拟合），与 mw_report 同一套数学。

报告 v2 的坐标一律是胶面 cm（与 record 同口径），不存照片像素。
"""
import math
import os
import struct
import tempfile

from ..gfx.magick import read_ppm, to_gray
from . import lane_mapping, warp
from .mw import build_cal, estimate


BASE_HALF_CM = 0.30      # top-hat 基线半窗（stage 3：20 分析 px ≈ 0.33 cm；再宽会吃掉并带的显著度）
SMOOTH_CM = 0.03         # 轻平滑半窗（stage 3：3 行 ≈ 0.03 cm；再重会抹平 2–3 px 高的窄带）
MIN_SEP_CM = 0.05        # 两峰最小间隔（并带 21/20 kD 的两条约隔 0.12 cm）
FLANK_CM = 0.15          # 局部显著度的两侧比较范围（= 基线半窗的一半；IMG_1496 实测比整窗少叫背景纹理）
PEAK_TOP_MARGIN_CM = 0.15   # 检峰时距剖面顶端的禁区（避开加样孔底边缘；原 0.5 * BASE_HALF_CM）
PEAK_BOTTOM_MARGIN_CM = 0.05  # 检峰时距剖面底端的禁区（原 0.30 cm 会把贴底的 10 kD 等低分子量条带截掉）
K_NOISE = 4.0            # 显著度 ≥ K_NOISE × 噪声（只用于样品道；marker 道见 pick_marker）
GAP_RATIO = 2.0          # marker 道：第 N 名显著度 ≥ GAP_RATIO × 第 N+1 名（断崖闸门）。实测真梯子：IMG_1586
                         # 修好裁切框后 2.7×（旧裁剪 7.3×）、合成 IMG_1496 3.8×；非梯子道 ≤ 1.7× —— 取中间偏下
MARKER_MIN_PROM = 1.5    # marker 道：第 N 名显著度 ≥ 这么多灰度级（整道没墨量时别硬凑）
SNAP_CM = 0.06           # marker 道的 band 线吸附半径：线离最近的局部极小 ≤ 这么多就吸过去（用户手放的线偏 0.01–0.03）
NOISE_FLOOR = 0.15       # 噪声估计的下限（灰度级）：合成纯色图噪声为 0，不能让门槛也为 0


# ---------------------------------------------------------------- 图像

def gel_rgb(png):
    """PNG 字节 → (w, h, rgb bytes)。经 magick 解码（PNG 的 5 种行滤波器都得会，不自己写）。

    2D 拉直要按原色重采样（`gel/warp.py`），所以这里额外给一份 RGB 通道。"""
    fd, path = tempfile.mkstemp(suffix=".png")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(png)
        return read_ppm(path, None)
    finally:
        os.unlink(path)


def gel_gray(png):
    """PNG 字节 → (w, h, 灰度 bytearray)。经 magick 解码（PNG 的 5 种行滤波器都得会，不自己写）。"""
    w, h, rgb = gel_rgb(png)
    return w, h, to_gray(w, h, rgb)


# ---------------------------------------------------------------- 剖面与条带

POINT_KEYS = ("left_points", "right_points")   # 泳道左右边界的锚点折线（cm，y 递增）
QUAD_TOL_CM = 1e-4                             # 顶边 / 底边左右端点的高差超过它 = 斜边


def side_points(lane, side):
    """泳道某一侧的折线锚点 [(x, y), …]（cm，y 递增）。缺键 / 少于 2 点 → RuntimeError。"""
    key = "left_points" if side == "left" else "right_points"
    pts = lane.get(key)
    if not pts or len(pts) < 2:
        raise RuntimeError("泳道缺 %s（至少要 2 个锚点）" % key)
    return [(float(p[0]), float(p[1])) for p in pts]


def is_quad(lane):
    """泳道不是纯矩形：任一侧 ≥ 3 个锚点（曲边），或顶 / 底边左右端点不等高（斜边）。

    纯矩形 / 平顶平底的 2 点梯形 → False。名字沿用旧接口（profiles.is_quad）。"""
    left, right = side_points(lane, "left"), side_points(lane, "right")
    if len(left) >= 3 or len(right) >= 3:
        return True
    return (abs(left[0][1] - right[0][1]) > QUAD_TOL_CM
            or abs(left[-1][1] - right[-1][1]) > QUAD_TOL_CM)


def lane_span_cm(lane):
    """泳道的分析窗 (top_cm, bottom_cm)：顶边 / 底边各自的中点 y。"""
    left, right = side_points(lane, "left"), side_points(lane, "right")
    return ((left[0][1] + right[0][1]) / 2.0, (left[-1][1] + right[-1][1]) / 2.0)


def lane_is_warped(lane):
    """曲边 / 斜边 > 容差 → 需要 2D 像素拉直；纯 2 点矩形 / 平顶平底梯形 → False。"""
    return bool(lane.get("warped")) or is_quad(lane)


def _seg_x(a, b, y):
    """线段 a→b 在 y 处的 x（y 可在两端之外 = 直线外推）。"""
    (xa, ya), (xb, yb) = a, b
    if abs(yb - ya) <= 1e-12:
        return xa
    return xa + (xb - xa) * (float(y) - ya) / (yb - ya)


def _interp_x(points, y_cm):
    """折线在 y 处的 x：分段线性，首 / 末锚点之外沿首 / 末段外推。"""
    y = float(y_cm)
    if y <= points[0][1]:
        return _seg_x(points[0], points[1], y)
    if y >= points[-1][1]:
        return _seg_x(points[-2], points[-1], y)
    for a, b in zip(points, points[1:]):
        if a[1] <= y <= b[1]:
            return _seg_x(a, b, y)
    return points[-1][0]


def lane_bounds(lane, y_cm=0.0, height_cm=None):
    """泳道在 y 处的两条边界 x（cm）→ (L, R)。折线按 y 分段线性插值。

    height_cm 只为旧签名兼容保留：折线自带 y，不再需要胶面高。"""
    return _interp_x(side_points(lane, "left"), y_cm), _interp_x(side_points(lane, "right"), y_cm)


def lane_centre_cm(lane, y_cm=0.0, height_cm=None):
    """泳道在 y 处的中点 x（cm）。矩形泳道与 y 无关；曲边 / 斜边按该行插值。"""
    l, r = lane_bounds(lane, y_cm, height_cm)
    return (l + r) / 2.0


def _span(a_cm, b_cm, n, px_per_cm):
    """区间 [a, b] 里列中心落在其中的像素下标 → (lo, hi)；窄到一列都不含时取最近一列。"""
    lo = max(0, int(-(-(a_cm * px_per_cm - 0.5) // 1)))       # ceil(a·ppc − 0.5)
    hi = min(n - 1, int((b_cm * px_per_cm - 0.5) // 1))         # floor(b·ppc − 0.5)
    if hi < lo:
        c = min(n - 1, max(0, int(round((a_cm + b_cm) / 2.0 * px_per_cm - 0.5))))
        lo = hi = c
    return lo, hi


def sample_lane(gray, w, h, px_per_cm, lane, top_cm, bottom_cm, height_cm=None):
    """泳道在积分窗内的灰度剖面 → (y_cm 列表, 平均灰度列表)。**唯一的泳道采样入口**。

    lane 的左右边界是锚点折线（`left_points` / `right_points`，cm）：逐行按该行自己的
    [L(y), R(y)] 求和，列数随宽度变化。2 点直线的矩形 / 梯形与旧版算术逐位相同。
    y 一律取像素中心 ((y+0.5)/px_per_cm)，与旧版一致。
    """
    left, right = side_points(lane, "left"), side_points(lane, "right")
    flat = len(left) == 2 and len(right) == 2 and not is_quad(lane)
    if flat:
        xa, xb = _span(left[0][0], right[0][0], w, px_per_cm)
        ya, yb = _span(top_cm, bottom_cm, h, px_per_cm)
        nx = float(xb - xa + 1)
        ys, gs = [], []
        for y in range(ya, yb + 1):
            row = y * w
            ys.append((y + 0.5) / px_per_cm)
            gs.append(sum(gray[row + x] for x in range(xa, xb + 1)) / nx)
        return ys, gs
    ya, yb = _span(top_cm, bottom_cm, h, px_per_cm)
    ys, gs = [], []
    for y in range(ya, yb + 1):
        y_cm = (y + 0.5) / px_per_cm
        l_cm, r_cm = lane_bounds(lane, y_cm)
        xa, xb = _span(l_cm, r_cm, w, px_per_cm)
        ys.append(y_cm)
        gs.append(sum(gray[y * w + x] for x in range(xa, xb + 1)) / float(xb - xa + 1))
    return ys, gs


def lane_profile(gray, w, h, px_per_cm, left_cm, right_cm, top_cm, bottom_cm, height_cm=None):
    """矩形泳道的剖面（标量口径，旧签名）：→ (y_cm 列表, 平均灰度列表)。sample_lane 的一层壳。"""
    hg = h if height_cm is None else height_cm
    lane = {"left_points": [[left_cm, top_cm], [left_cm, bottom_cm]],
            "right_points": [[right_cm, top_cm], [right_cm, bottom_cm]]}
    return sample_lane(gray, w, h, px_per_cm, lane, top_cm, bottom_cm, hg)


def ink_trace(gs, px_per_cm):
    """top-hat：→ (baseline, ink, ink 平滑)。baseline = 半窗 BASE_HALF_CM 的滑动均值。"""
    n = len(gs)
    win = max(3, int(round(BASE_HALF_CM * px_per_cm)))
    sm_w = max(1, int(round(SMOOTH_CM * px_per_cm)))
    pre = [0.0]
    for v in gs:
        pre.append(pre[-1] + v)
    base, ink = [], []
    for i in range(n):
        a, b = max(0, i - win), min(n, i + win + 1)
        m = (pre[b] - pre[a]) / (b - a)
        base.append(m)
        ink.append(m - gs[i])
    pre = [0.0]
    for v in ink:
        pre.append(pre[-1] + v)
    sm = [(pre[min(n, i + sm_w + 1)] - pre[max(0, i - sm_w)]) / (min(n, i + sm_w + 1) - max(0, i - sm_w))
          for i in range(n)]
    return base, ink, sm


def noise_of(sm):
    """泳道噪声（灰度级）= 平滑 ink 围绕中位数的 MAD × 1.4826。

    量的是「背景纹理」（染色不匀、胶面颗粒），不是像素噪声：IMG_1496 实测，相邻行差分法
    几乎处处掉到下限 0.15，于是 1–2 灰度级的纹理全被当成带；改用本法后，真·淡带
    （泳道 5/6/13/14，显著度 1.6–3.6）的 SNR 为 4.1–8.7，空道/纹理峰 ≤3.7，K=4 正好分开。
    密集泳道（marker）里条带本身会把 MAD 撑大（实测 9.9 → 只叫出 11 条里的 8 条），所以迭代：
    去掉偏离中位数 3σ 的行（条带，以及 top-hat 在带两旁留下的负瓣）再量，最多 5 轮 —— 量的始终是背景。
    """
    vals = list(sm)
    sigma = NOISE_FLOOR
    for _ in range(5):
        if len(vals) < 5:
            break
        s = sorted(vals)
        med = s[len(s) // 2]
        sigma = max(NOISE_FLOOR, 1.4826 * sorted(abs(v - med) for v in vals)[len(vals) // 2])
        kept = [v for v in vals if abs(v - med) <= 3.0 * sigma]     # 两侧都剪：top-hat 在带旁留负瓣
        if len(kept) == len(vals):
            break
        vals = kept
    return sigma


def _peak_margins(top_margin_cm=None, bottom_margin_cm=None):
    """检峰边距 → (top_cm, bottom_cm)；None 取模块常量，负数 / NaN / inf 抛 ValueError。

    边距是「剖面两端各让开多少 cm 不取峰」：顶端避开加样孔底边缘，底端别把贴底的低分子量带截掉。
    允许 0.0（像素换算时仍至少留 1 行，保证 dark[i-1] / dark[i+1] 邻域有效）。
    """
    top = PEAK_TOP_MARGIN_CM if top_margin_cm is None else float(top_margin_cm)
    bottom = PEAK_BOTTOM_MARGIN_CM if bottom_margin_cm is None else float(bottom_margin_cm)
    for name, value in (("top_margin_cm", top), ("bottom_margin_cm", bottom)):
        if not math.isfinite(value) or value < 0.0:
            raise ValueError("%s 必须是有限的非负数（cm）：%r" % (name, value))
    return top, bottom


def _margin_px(margin_cm, px_per_cm, n):
    """边距的像素宽度，封顶为剖面长度 n（>= 全高的边距等价于吃光剖面）。

    1e308 cm 这类合法有限值乘 px_per_cm 会溢出成 inf，round(inf) 会抛 OverflowError；
    封顶后统一走 `(dark, [])` 分支，行为与「边距比剖面还长」一致。
    """
    scaled = margin_cm * px_per_cm
    if not math.isfinite(scaled) or scaled >= n:
        return n
    return max(1, int(round(scaled)))


def _peaks(gs, px_per_cm, top_margin_cm=None, bottom_margin_cm=None):
    """平滑原始灰度的全部局部极小（**不带门槛**）→ (dark, [(i, prominence)])，按 i 升序。

    call_bands 与 pick_marker 共用：样品道按噪声门槛筛，marker 道不筛、按显著度取前 N 名（ep-9ji）。
    平滑、FLANK、端点留白都在这里，两边口径一致。端点留白由 PEAK_TOP_MARGIN_CM /
    PEAK_BOTTOM_MARGIN_CM 决定，也可显式传（None = 取常量）；边距吃光剖面时返回 (dark, [])。
    合法但大到像素换算溢出的边距（如 1e308 cm）按全高处理，不抛 OverflowError。
    """
    n = len(gs)
    top_cm, bottom_cm = _peak_margins(top_margin_cm, bottom_margin_cm)
    if n < 5:
        return [], []
    sm_w = max(1, int(round(SMOOTH_CM * px_per_cm)))
    pre = [0.0]
    for v in gs:
        pre.append(pre[-1] - v)
    dark = [(pre[min(n, i + sm_w + 1)] - pre[max(0, i - sm_w)]) / (min(n, i + sm_w + 1) - max(0, i - sm_w))
            for i in range(n)]                                  # 平滑后的 −灰度：越暗越大
    fw = max(2, int(round(FLANK_CM * px_per_cm)))
    a_margin = _margin_px(top_cm, px_per_cm, n)
    b_margin = _margin_px(bottom_cm, px_per_cm, n)
    if a_margin + b_margin >= n - 1:                            # 边距吃光剖面：没峰，也不崩溃
        return dark, []
    raw = []
    for i in range(a_margin, min(n - 1, n - b_margin)):
        if not (dark[i] >= dark[i - 1] and dark[i] >= dark[i + 1] and (dark[i] > dark[i - 1] or dark[i] > dark[i + 1])):
            continue
        raw.append((i, _prominence(dark, i, fw)))
    return dark, raw


def _prominence(dark, i, fw):
    """局部显著度：dark[i] 比两侧 FLANK_CM 内各自最浅点中**较深**的那个还深多少（与 fw 的算法同源）。"""
    n = len(dark)
    return dark[i] - max(min(dark[max(0, i - fw):i + 1]), min(dark[i:min(n, i + fw + 1)]))


def _merge_peaks(raw, px_per_cm):
    """平台/锯齿 → 把相隔 ≤ MIN_SEP_CM 的候选并成一条（留显著度大的）。"""
    min_sep = max(2, int(round(MIN_SEP_CM * px_per_cm)))
    keep = []
    for i, prom in raw:
        if keep and i - keep[-1][0] <= min_sep:
            if prom > keep[-1][1]:
                keep[-1] = (i, prom)
        else:
            keep.append((i, prom))
    return keep


def _band_row(ys, dark, px_per_cm, i, prom):
    """一条峰 → 报告里的带（y_cm / prominence / width_cm）。宽度 = 半高宽（相对局部显著度的一半）。"""
    n = len(dark)
    half = dark[i] - prom / 2.0
    a, b = i, i
    while a > 0 and dark[a - 1] > half:
        a -= 1
    while b + 1 < n and dark[b + 1] > half:
        b += 1
    return {"y_cm": round(ys[i], 4), "prominence": round(prom, 2),
            "width_cm": round((b - a + 1) / px_per_cm, 4)}


def measure_band(ys, gs, y_cm, px_per_cm, noise):
    """在一个给定 y 上按叫带的同一口径量手加带 → {y_cm, prominence, snr, width_cm}（spec §7.5）。

    y 用画出来的原值（不吸到最近的局部极小），指标在最接近的那一行上量。显著度 ≤ 0 记 0、带照常保留：
    用户在空白处补一条也是他的意思，看得出 SNR 为 0。
    """
    dark, _raw = _peaks(gs, px_per_cm)
    if not ys or not dark:
        return {"y_cm": round(float(y_cm), 4), "prominence": 0.0, "snr": 0.0, "width_cm": 0.0}
    fw = max(2, int(round(FLANK_CM * px_per_cm)))
    i = min(range(len(ys)), key=lambda k: abs(ys[k] - y_cm))
    prom = max(0.0, _prominence(dark, i, fw))
    row = _band_row(ys, dark, px_per_cm, i, prom)
    return {"y_cm": round(float(y_cm), 4), "prominence": row["prominence"],
            "snr": round(prom / noise, 1), "width_cm": row["width_cm"]}


def _override_ys(values):
    """override 里的 y 列表 → float 列表；读坏的非数字整段忽略（ep-meta 是 agent 写的，不该因此崩）。"""
    try:
        return [float(v) for v in (values or [])]
    except (TypeError, ValueError):
        return []


def pick_marker(ys, gs, px_per_cm, need, gap_ratio=GAP_RATIO, min_prom=MARKER_MIN_PROM,
                top_margin_cm=None, bottom_margin_cm=None):
    """marker 道 → (按 y 升序的 need 条带, info)。**不用噪声门槛**（spec ep-9ji D1/D2）。

    梯子道的带数由标签决定（need = 标签 rows 之和），所以不从「噪声 × k」反推「有几条」：
    取局部极小里显著度最高的 need 个。噪声在梯子道上量的是条带本身（IMG_1586 第 3 道
    σ = 17.2，其余道 0.4–2.2），任何 ≥1σ 的门槛都会丢掉淡带（20 kD 显著度只有 7.4）。
    剩下的风险是「取到的不是梯子带」（气泡、污点、坏道），用两条闸门代替原来的带数闸门：

    a) 候选数 ≥ need；
    b) 断崖：第 need 名 ≥ gap_ratio × 第 need+1 名（没有第 need+1 名视为通过）——
       真梯子与纹理之间有数量级的空当（IMG_1586 实测 7.38 / 1.01 = 7.3×）；
    c) 下限：第 need 名 ≥ min_prom 灰度级（整条道几乎没墨量时别硬凑）。

    **不过闸门也照样返回前 need 名**（排好序，可能不足 need 条），由 info["ok"] / info["reason"]
    说明可不可信：**闸门只决定置信度**（ep-bdt）——render 拿 ok 挑候选道，全不过就选断崖比值最好的
    那条道并整体标低置信，从不抛错、也不凑数。
    info 另带 ratio / nth / next（断崖两端的显著度），供终端打印与 ep-meta 的 marker_confidence。
    """
    dark, raw = _peaks(gs, px_per_cm, top_margin_cm=top_margin_cm, bottom_margin_cm=bottom_margin_cm)
    need = int(need)
    ranked = sorted(_merge_peaks(raw, px_per_cm), key=lambda p: -p[1]) if raw else []
    info = {"ok": False, "reason": "", "n_cands": len(ranked), "need": need,
            "ratio": None, "nth": None, "next": None}
    if not dark:
        info["reason"] = "剖面太短"
        return [], info
    if need <= 0:
        info.update(ok=True, reason="need = 0")
        return [], info
    if len(ranked) < need:                                     # 闸门 a
        info["reason"] = "局部极小只有 %d 个，要 %d 个" % (len(ranked), need)
    top = ranked[:need]
    rows = sorted((_band_row(ys, dark, px_per_cm, i, prom) for i, prom in top), key=lambda r: r["y_cm"])
    if top and not info["reason"]:                 # ranked 为空（空白图）时没有 top[-1]：只报 a 闸门的原因
        nth = top[-1][1]
        nxt = ranked[need][1] if len(ranked) > need else None   # 闸门 b：断崖
        info.update(nth=round(nth, 2), next=None if nxt is None else round(nxt, 2),
                    ratio=None if not nxt else round(nth / nxt, 2))
        if nth < min_prom:                                     # 闸门 c：下限
            info["reason"] = "第 %d 名显著度 %.2f < 下限 %.2f 灰度级" % (need, nth, min_prom)
        elif nxt and nth < gap_ratio * nxt:
            info["reason"] = "断崖不够：第 %d 名 %.2f 只有第 %d 名 %.2f 的 %.2f 倍（要 %.1f 倍）" % (
                need, nth, need + 1, nxt, nth / nxt, gap_ratio)
    info["ok"] = not info["reason"]
    return rows, info


def snap_lines(lines, ys, gs, px_per_cm, snap_cm=SNAP_CM, top_margin_cm=None, bottom_margin_cm=None):
    """marker 道的 band 线 → 带有量测值的带（吸附到 ±snap_cm 内最近的局部极小）。

    marker 道的带是**用户（或 render）放好的线**，不再在这个剖面上叫峰（spec ep-9ji D4）：
    带数、MW、y 都由线给，剖面只补 prominence / width_cm 两个画图与报告用的量。
    找到极小 → y = 极小位置、snapped = True；找不到（线落在平地上）、或两条线抢同一个极小
    （离得远的那条让出）→ 在线自己的位置上量、snapped = False。
    **线本身不动**（标定仍用线的 y）—— 否则 render 后第一次 sync 就会生成移动操作。
    返回 (带列表 y 升序, 提示语列表)。
    """
    dark, raw = _peaks(gs, px_per_cm, top_margin_cm=top_margin_cm, bottom_margin_cm=bottom_margin_cm)
    merged = _merge_peaks(raw, px_per_cm)
    fw = max(2, int(round(FLANK_CM * px_per_cm)))
    n = len(ys)
    out, used, notes = [], set(), []
    for ln in sorted(lines, key=lambda b: b["y_cm"]):
        y0, mw = float(ln["y_cm"]), float(ln["mw"])
        # 剖面是 [顶边, 底边] 的切片，ys 的下标不是绝对像素行（ys[0] 未必是 0.5/ppc）：
        # 按 y 找最近的一行，口径与 measure_band 相同。
        i_line = min(range(n), key=lambda k: abs(ys[k] - y0)) if n else 0
        best = None
        for i, prom in merged:
            d = abs(ys[i] - y0)
            if d <= snap_cm and (best is None or (d, -prom) < (best[0], -best[2])):
                best = (d, i, prom)
        if best and best[1] not in used:
            d, i, prom = best
            used.add(i)
            row, y, snapped = _band_row(ys, dark, px_per_cm, i, prom), round(ys[i], 4), True
        else:
            if best:
                notes.append("marker 带 %g kD 与相邻的线抢同一个局部极小，按线的位置量" % mw)
            else:
                notes.append("marker 带 %g kD 在 ±%.2f cm 内没有局部极小，按线的位置量" % (mw, snap_cm))
            row = _band_row(ys, dark, px_per_cm, i_line, _prominence(dark, i_line, fw)) if dark else \
                {"y_cm": round(y0, 4), "prominence": 0.0, "width_cm": 0.0}
            y, snapped = round(y0, 4), False
        out.append({"y_cm": y, "prominence": row["prominence"], "width_cm": row["width_cm"],
                    "mw_kda": round(mw, 2), "extrapolated": False, "line_y_cm": round(y0, 4), "snapped": snapped})
    return out, notes


def call_bands(ys, gs, sm, px_per_cm, k=K_NOISE, top_margin_cm=None, bottom_margin_cm=None):
    """条带 → ([{y_cm, prominence, snr, width_cm}], noise)。

    gs = 原始平均灰度剖面，sm = 平滑后的 ink（只用来量噪声，见 noise_of）。
    峰与显著度都在**平滑后的原始灰度**上量：峰 = 灰度的局部极小（变暗处），显著度 = 比两侧
    FLANK_CM 内各自最浅点中**较深**的那个还深多少；门槛 = k × noise。
    为什么不在 ink 上量：top-hat 的滑动均值基线在浓带处下陷，于是浓带两旁的 ink 是负瓣、
    两条浓带之间的平背景反倒成了「鼓包」—— 合成梯子上 4 条带叫出 7 条（3 条是带间假峰）；
    原始灰度没有基线，没有负瓣也没有鼓包，同一例正好 4 条。也不用「高出 0」：浓带旁的淡带
    在 ink 上是负的（合成梯子的 250 kD 为 −1.8），在原始灰度上它仍是一个清楚的局部变暗。
    慢变化的背景（胶面不匀、胶底渐变）由「只跟 FLANK_CM 以内比」挡掉，两端各留一段不取峰。
    """
    n = len(sm)
    noise = noise_of(sm)
    if n < 5:
        return [], noise
    dark, raw = _peaks(gs, px_per_cm, top_margin_cm=top_margin_cm, bottom_margin_cm=bottom_margin_cm)
    thr = k * noise
    out = []
    for i, prom in _merge_peaks([p for p in raw if p[1] >= thr], px_per_cm):
        r = _band_row(ys, dark, px_per_cm, i, prom)
        out.append({"y_cm": r["y_cm"], "prominence": r["prominence"],
                    "snr": round(prom / noise, 1), "width_cm": r["width_cm"]})
    return out, noise


# ---------------------------------------------------------------- 整份报告

def transformed_plan(model, width_px, height_px):
    """03 拉直图的**实际**像素栅格 → 目标行拉直计划；旧工程（无 `lane_mapping`）→ None。

    宽高必须取解码出来的实际尺寸（不是按标称 px/cm 反推的），这样 `ppc_x` / `ppc_y`、
    每道的像素列和各片的行区间才与渲染那张图逐位一致。新模式的计划由 Figure 用标称分辨率
    生成；这里只按同一套分隔线与目标高度重建，不另算一遍网格（spec §3.1 / §3.2）。
    """
    mapping = lane_mapping.mapping_of(model.get("meta") or {})
    if mapping is None:
        return None
    return warp.target_rows_plan(
        warp.separators_of(model["lanes"]), mapping["target_y_cm"],
        out_width_px=int(width_px), out_height_px=int(height_px),
        gel_width_cm=float(model["gel"]["width_cm"]))


def transformed_lane_profile(transformed_png, model, lane, decoded=None, plan=None):
    """从 03 - Transformation 的 `transformed gel` 上沿直列采样一条泳道 → (ys_cm, grays, ppc_y, y_top, y_bot, ncols)。

    新模式（`ep-meta.lane_mapping`）直接用计划里的像素列 `[px0, px1)` 与行中心 `(iy+0.5)/ppc_y`；
    旧工程保留原来的「按 `global_span` 反推 ppc_y + `_span` 取列」路径，逐位不变。
    `plan` 由 `analyze` 建一次传进来；单独调用（`marker_redetect`）时按解码宽高自建。
    """
    wt, ht, gray_t = decoded if decoded is not None else gel_gray(transformed_png)
    if plan is None:
        plan = transformed_plan(model, wt, ht)
    if plan is not None:
        lane_info = plan["lanes"][int(lane) - 1]
        xa_px, xb_px = lane_info["px0"], lane_info["px1"] - 1
        ncols = xb_px - xa_px + 1
        ppc_y = plan["ppc_y"]
        iy0, out_h = warp.plan_rows(plan)
        nx = float(ncols)
        ys, gs = [], []
        for y in range(iy0, out_h):
            row = y * wt
            ys.append((y + 0.5) / ppc_y)
            gs.append(sum(gray_t[row + xa_px : row + xb_px + 1]) / nx)
        return ys, gs, ppc_y, plan["y_top"], plan["y_bot"], ncols
    lanes = model["lanes"]
    seps = warp.separators_of(lanes)
    y_top, y_bot = warp.global_span(seps)
    x_ints = warp.lane_x_intervals(lanes)
    w_out = sum(xb - xa for xa, xb in x_ints)
    if w_out <= 0 or y_bot <= 0:
        raise RuntimeError("transformed gel 尺寸无效：w_out=%.4f y_bot=%.4f" % (w_out, y_bot))
    ppc_x = wt / float(w_out)
    ppc_y = ht / float(y_bot)
    xa, xb = x_ints[int(lane) - 1]
    xa_px, xb_px = _span(xa, xb, wt, ppc_x)
    ncols = xb_px - xa_px + 1
    iy0 = max(0, min(ht - 1, math.ceil(y_top * ppc_y - 0.5)))
    ys, gs = [], []
    nx = float(ncols)
    for y in range(iy0, ht):
        row = y * wt
        ys.append((y + 0.5) / ppc_y)
        gs.append(sum(gray_t[row + xa_px : row + xb_px + 1]) / nx)
    return ys, gs, ppc_y, y_top, y_bot, ncols


def _png_size(png):
    """从 PNG IHDR 头直读 (w, h)，非 PNG 时退回 gel_gray 解码。"""
    if (isinstance(png, (bytes, bytearray)) and len(png) >= 24
            and png[:8] == b"\x89PNG\r\n\x1a\n" and png[12:16] == b"IHDR"):
        w, h = struct.unpack(">II", png[16:24])
        if w > 0 and h > 0:
            return w, h
    w, h, _g = gel_gray(png)
    return w, h


def analyze(model, png, lane_names, overrides=None, raw=None, transformed_png=None,
            top_margin_cm=None, bottom_margin_cm=None):
    """每条泳道的剖面、叫出的带、marker 标定与分子量 → 报告 dict（v2，cm）。

    当传入 `transformed_png`（03 - Transformation 上的 `transformed gel`）时，每条泳道沿
    `[x_{i,0}, x_{i,1}] × [Y_top, Y_bot]` 直列采样，曲边/斜边泳道附加 `warp.lane_area_factors`；
    未传 `transformed_png` 时保留单道直采 / `sample_warped_lane` 兼容路径（供隔离单测直接调用）。

    **marker 道不叫峰**（spec ep-9ji D4）：它的带 = `band <MW>` 线，吸附到 ±SNAP_CM 内最近的局部极小补
    prominence / width_cm（y_cm = 极小位置、line_y_cm = 线、snapped 标记贴没贴上），MW 就是线自己的标签值。
    样品道照旧按噪声门槛叫（band_source = "called"）；marker 道不收样品带 override（§4.3：画在那里的刻度忽略）。

    检峰边距 `top_margin_cm` / `bottom_margin_cm` 显式透传给 snap_lines 与 call_bands；None = 取
    PEAK_TOP_MARGIN_CM / PEAK_BOTTOM_MARGIN_CM。**这里不读 ep-meta.peak_margins**：解析优先级
    由 workflow.config.peak_margins 决定，调用方把实际要用的值传进来（spec §4.2）。
    """
    H = float(model["gel"]["height_cm"])
    plan = None
    if transformed_png is not None:
        wt, ht, gray_t = gel_gray(transformed_png)
        decoded_t = (wt, ht, gray_t)
        plan = transformed_plan(model, wt, ht)          # 新模式：与渲染同一张目标行计划
        if plan is not None:
            g_top, g_bot = plan["y_top"], plan["y_bot"]
            ppc_t = plan["ppc_y"]
            x_ints = plan["x_intervals"]
        else:                                           # 旧工程：源锚点全局跨度 + 线性映射
            seps = warp.separators_of(model["lanes"])
            g_top, g_bot = warp.global_span(seps)
            x_ints = warp.lane_x_intervals(model["lanes"])
            ppc_t = ht / float(g_bot)
        if png is not None:
            w, h = _png_size(png)
            ppc = w / float(model["gel"]["width_cm"])
            if abs(h / ppc - H) > max(0.02, 2.0 / ppc):
                raise RuntimeError("胶面图 %dx%d px 与胶面 %.3f×%.3f cm 不成比例"
                                   % (w, h, model["gel"]["width_cm"], H))
        else:
            ppc = ppc_t
        top, bottom = g_top, g_bot
        spans = [(g_top, g_bot) for _ in model["lanes"]]
    else:
        decoded_t = None
        w, h, gray = gel_gray(png)
        ppc = w / float(model["gel"]["width_cm"])
        if abs(h / ppc - H) > max(0.02, 2.0 / ppc):
            raise RuntimeError("胶面图 %dx%d px 与胶面 %.3f×%.3f cm 不成比例"
                               % (w, h, model["gel"]["width_cm"], H))
        # 没有全局积分窗（spec §2.2）：每条泳道的起止边就是它左右折线的首 / 末锚点中点。
        spans = [lane_span_cm(ln) for ln in model["lanes"]]
        top = max(0.0, min(sp[0] for sp in spans)) if spans else 0.0
        bottom = min(H, max(sp[1] for sp in spans)) if spans else H
    pairs = [(b["y_cm"], b["mw"]) for b in model["bands"]]
    # 标定点不足也照常出报告（票 ep-blz 验收）：2 条 = 只在两点之间插值；0/1 条 = 插不出值，
    # 样品带 mw_kda 给 None、calibration.points 如实写空/单点，**不补造带**。
    cal = build_cal(pairs) if len(pairs) >= 2 else {"pairs": sorted(pairs)}
    ovs = overrides if isinstance(overrides, dict) else {}
    lanes, notes = [], []
    if len(pairs) < 2:
        if model.get("marker_lane") is None and (model.get("meta") or {}).get("no_marker"):
            notes.append("无 marker 模式：不做分子量标定（样品带 mw_kda 为 null）")
        else:
            notes.append("标定点不足 2 条（%d 条 band 线）：样品分子量无法估计" % len(pairs))
    for i, ln in enumerate(model["lanes"], 1):
        warped_ln = lane_is_warped(ln)
        if transformed_png is not None:
            ys, gs, ppc_prof, l_top, l_bot, ncols = transformed_lane_profile(
                transformed_png, model, i, decoded=decoded_t, plan=plan)
            if plan is not None:                    # 目标行映射：每道都按片的实际映射重采样
                warped_ln = True
                af = warp.plan_area_factors(plan, i)
            else:
                af = warp.lane_area_factors(ln, l_top, l_bot, ppc_prof, ncols=ncols) if warped_ln else None
        else:
            l_top = max(0.0, min(H, spans[i - 1][0]))
            l_bot = min(H, max(l_top + 1e-6, spans[i - 1][1]))
            ppc_prof = ppc
            if warped_ln:                       # 曲边 / 斜边：孤立调用时按单道采样并给逐行面积因子
                ys, gs, af = warp.sample_warped_lane(gray, w, h, ppc, ln)
            else:
                ys, gs = sample_lane(gray, w, h, ppc, ln, l_top, l_bot, H)
                af = None
        base, ink, sm = ink_trace(gs, ppc_prof)
        marker = i == model["marker_lane"]
        if plan is not None and not marker:
            # 目标行把胶面压短后，上下检峰边距可能把整条剖面窗吃光 —— 此时 _peaks 必然返回空，
            # 报告里补一句原因，免得读成「这道真的没带」（spec §4.2）。
            mt, mb = _peak_margins(top_margin_cm, bottom_margin_cm)
            n_rows = len(ys)
            if n_rows >= 5 and _margin_px(mt, ppc_prof, n_rows) + _margin_px(mb, ppc_prof, n_rows) >= n_rows - 1:
                notes.append("泳道 %d：检峰边距 %.2f + %.2f cm 吃光了 %.2f cm 的剖面窗口（%d 行），本道不叫峰"
                             % (i, mt, mb, n_rows / ppc_prof, n_rows))
        if marker:            # 带由 band 线给（吸附最近的极小补量测），不在 marker 道上叫峰（spec ep-9ji D4）
            bands, mnotes = snap_lines(model["bands"], ys, gs, ppc_prof,
                                       top_margin_cm=top_margin_cm, bottom_margin_cm=bottom_margin_cm)
            noise = noise_of(sm)                   # 照旧算、照旧写；它不参与 marker 道的任何判定
            notes.extend(mnotes)
        else:
            called, noise = call_bands(ys, gs, sm, ppc_prof,
                                       top_margin_cm=top_margin_cm, bottom_margin_cm=bottom_margin_cm)
            if raw is not None:
                raw[i] = [b["y_cm"] for b in called]          # 抑制之前：peak_auto 的差分基准
            ov = ovs.get(i, ovs.get(str(i)))
            ov = ov if isinstance(ov, dict) else {}
            suppress = _override_ys(ov.get("suppress"))
            adds = _override_ys(ov.get("add"))
            merged = [(bd, False) for bd in called
                      if not any(abs(bd["y_cm"] - sy) <= MIN_SEP_CM + 1e-9 for sy in suppress)]
            merged += [(measure_band(ys, gs, ay, ppc_prof, noise), True) for ay in adds]
            merged.sort(key=lambda x: x[0]["y_cm"])           # 自上而下（手加带照它的 y 落位）
            bands = []
            for bd, manual in merged:
                cx = (lane_centre_cm(ln, bd["y_cm"], H) if transformed_png is None
                      else (x_ints[i - 1][0] + x_ints[i - 1][1]) / 2.0)
                mw, ex = estimate(bd["y_cm"], cx, [(cx, cal)])
                bands.append(dict(bd, mw_kda=None if mw is None else round(mw, 2),
                                  extrapolated=bool(ex), manual=manual))
        for b in bands:                                       # marker 道的带来自线，不是手加
            b.setdefault("manual", False)
        if bands:
            max(bands, key=lambda x: x["prominence"])["strongest"] = True
        name = lane_names[i - 1] if i - 1 < len(lane_names) else None
        left_pts, right_pts = side_points(ln, "left"), side_points(ln, "right")
        warped = warped_ln
        ld = {"lane": i, "label": name, "marker": marker, "trimmed": bool(ln["trimmed"]),
              "band_source": "lines" if marker else "called",
              "left_cm": round(left_pts[0][0], 4), "right_cm": round(right_pts[0][0], 4),
              "top_cm": round(l_top, 4), "bottom_cm": round(l_bot, 4), "warped": bool(warped)}
        if warped:                                         # 曲边 / 斜边泳道：把边界折线原样写进报告
            ld.update(left_points=[[round(x, 4), round(y, 4)] for x, y in left_pts],
                      right_points=[[round(x, 4), round(y, 4)] for x, y in right_pts])
            if transformed_png is not None:
                if plan is not None:
                    notes.append("泳道 %d 按目标行映射拉直（K = %d，%d / %d 个源锚点）：剖面按 03 - Transformation 的实际栅格列采样，面积因子与渲染共用同一张拉直计划"
                                 % (i, plan["anchor_count"], len(left_pts), len(right_pts)))
                else:
                    notes.append("泳道 %d 是曲边 / 斜边（%d / %d 个锚点）：已在 03 - Transformation 按分段单应拉直，剖面按垂直列采样"
                                 % (i, len(left_pts), len(right_pts)))
            else:
                notes.append("泳道 %d 是曲边 / 斜边（%d / %d 个锚点）：Figure 走 2D 拉直，剖面按拉直图采样"
                             % (i, len(left_pts), len(right_pts)))
        elif is_quad(ln):                                  # 平顶平底梯形：四个端点都写（口径同 workbench）
            ld.update(left_top_cm=round(left_pts[0][0], 4), left_bottom_cm=round(left_pts[-1][0], 4),
                      right_top_cm=round(right_pts[0][0], 4), right_bottom_cm=round(right_pts[-1][0], 4))
        prof = {"y_cm": [round(y, 4) for y in ys], "gray": [round(g, 2) for g in gs],
                "baseline": [round(v, 2) for v in base], "ink": [round(v, 2) for v in ink]}
        if af:                                              # 非刚性重采样：逐行面积因子（spec §4.2）
            prof["area_factor"] = [round(float(v), 6) for v in af]
        lanes.append(dict(ld, **{
            "noise": round(noise, 3),
            "profile": prof,
            "bands": [dict(x, strongest=x.get("strongest", False)) for x in bands]}))
        if name is None and not marker:
            # Marker 道的名字是可选的（默认不标泳道名），不算「还没起名」
            notes.append("泳道 %d 还没有名字" % i)
    return {
        "version": 2,
        "units": {"x": "cm from gel-face left", "y": "cm from gel-face top", "gray": "0-255 (lower = darker)",
                  "ink": "baseline - gray (higher = more stain)"},
        "gel": {"width_cm": model["gel"]["width_cm"], "height_cm": H,
                "px_per_cm": round(ppc, 3)},
        "window": {"top_cm": round(top, 4), "bottom_cm": round(bottom, 4)},
        "calibration": {"method": "interp", "marker_lane": model["marker_lane"],
                        "points": [[round(y, 4), m] for y, m in cal["pairs"]]},
        "params": {"base_half_cm": BASE_HALF_CM, "smooth_cm": SMOOTH_CM, "min_sep_cm": MIN_SEP_CM,
                   "k_noise": K_NOISE, "snap_cm": SNAP_CM},
        "lanes": lanes, "notes": notes}
