#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""认胶面：背景建模 → 多线索/多阈值候选 → 三边稳健倾角 → 旋转正交投影修边 → 4-DOF 精修。

坐标 / 角度口径（与 gel_area / gel_crop 同一套，别改）
    - 分析尺度：magick `--auto-orient` 后把原图缩到长边 `longest`，本模块全在这个尺度上算；
      原图 px = 分析 px × scale（scale = 原图宽 / 分析宽）。
    - 角度 = magick `-rotate` 语义（正 = 顺时针）。图像 x 向右、y 向下：
        * 胶体顺时针倾斜 θ → 左右竖边 dx/dy = −tanθ，把它扶正要转 +atan(dx/dy)；
        * 底边 dy/dx = +tanθ，把它扶正要转 −atan(dy/dx)。
      旧版 left/right 用了 `-atan`，正倾角的胶越转越歪（ep-j35 的 2.688° 就是这么来的）。

为什么必须「先估计角度、再把轮廓转到正交坐标系里修边」（ep-j35 Phase 1）
    - 未旋转时按行/列覆盖率修边，倾斜胶的左右斜边会被竖直的 x0/x1 截平：拟合斜率被腰斩，
      修出来的框也不贴着胶；
    - 修出来的轴对齐框再经 rotated_rect_bbox 旋转 → 二次 AABB 膨胀 W·cosθ + H·sinθ，
      定标 px_per_cm 偏大，anchor=bottom 直接把 y0 顶出画布。
      现在返回 quad_orig（原图 4 角点）；area.compute 用 rotated_quad_bbox 旋转它，
      当 angle == angle_vertical 时严格轴对齐，既不膨胀也不出画布。

常量（性能 / 稳健性的折中）
    CAND_LONGEST = 200  候选连通域在缩小图上生成（纯 Python 形态学的成本 ∝ 像素数）
    ANGLE_SNAP  = 0.25° 近 0° 吸附（0° 的胶必须报 0.0，不能报 0.17° 让下游去转）
"""
import math

from ..gfx.magick import identify, read_ppm, to_gray

CAND_LONGEST = 200        # 候选生成尺度（长边上限）
ANGLE_SNAP = 0.25         # |倾角| < 0.25° → 0.0
MIN_EDGE_POINTS = 8       # 一条边至少这么多像素才参与拟合
MIN_INLIER_RATIO = 0.5    # 内点率低于这个值的边视为退化（大缺口 / 凸起）
PAIR_ANGLE_TOL = 1.2      # 三条有效边里「角度最接近的一对」的容差
THIRD_ANGLE_TOL = 1.0     # 第三条边离这一对多远算离群
TWO_EDGE_TOL = 1.5        # 只有两条有效边且分歧超过这个 → 不平均，选质量好的那条
TOP_RATIO = 0.82          # 顶边：行覆盖率稳定达到主体中位数的 82% 才算胶板上缘
TOP_RUN = 3               # 顶边：连续稳定这么多行才认（容忍抗锯齿 / 小切角）
TOP_MAX_GAPS = 1          # 顶边：胶板上缘行内允许的 ≥2px 内部空洞上限（倒伏加样孔齿缝会有多处镂空）
TOP_GAP_STEP = 3          # u 坐标相邻差 ≥3 才算 ≥2px 空洞（跳过旋转离散采样带来的 1px 空洞）


# ---------------------------------------------------------------- 基础判据

def blue_cue(w, h, rgb):
    """蓝度 = max(0, B-R)。染色胶在偏蓝光下比中性背景蓝得多；中性胶这条通道≈0。"""
    b = bytearray(w * h)
    for i in range(w * h):
        j = i * 3
        v = rgb[j + 2] - rgb[j]
        b[i] = v if 0 < v < 255 else 0
    return b


def _median(vals):
    n = len(vals)
    if not n:
        return 0.0
    s = sorted(vals)
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


def _band_bounds(n, inset, band):
    a = int(round(inset * n))
    b = int(round((inset + band) * n))
    a = max(0, min(n - 1, a))
    b = max(a + 1, min(n, b))
    return a, b


def _ring_points(w, h, gray, inset, band, step=2):
    """四边环带里的 (x, y, gray)。按行取区间，不扫全图；step 抽样（统计量够用，省一半时间）。"""
    xa, xb = _band_bounds(w, inset, band)
    ya, yb = _band_bounds(h, inset, band)
    out = []
    for y in range(0, h, step):
        if ya <= y < yb or (h - yb) <= y < (h - ya):
            xs = range(0, w, step)
        else:
            xs = list(range(xa, xb, step)) + list(range(w - xb, w - xa, step))
        row = y * w
        for x in xs:
            out.append((x, y, gray[row + x]))
    return out


def _plane_sums(pts):
    n = len(pts)
    sx = sy = sz = sxx = syy = sxy = sxz = syz = 0
    for x, y, z in pts:
        sx += x
        sy += y
        sz += z
        sxx += x * x
        syy += y * y
        sxy += x * y
        sxz += x * z
        syz += y * z
    return n, sx, sy, sz, sxx, syy, sxy, sxz, syz


def _fit_plane(pts):
    n, sx, sy, sz, sxx, syy, sxy, sxz, syz = _plane_sums(pts)
    M = [[n, sx, sy, sz], [sx, sxx, sxy, sxz], [sy, sxy, syy, syz]]
    for c in range(3):
        piv = max(range(c, 3), key=lambda r: abs(M[r][c]))
        M[c], M[piv] = M[piv], M[c]
        for r in range(3):
            if r != c and M[c][c]:
                f = M[r][c] / M[c][c]
                for k in range(c, 4):
                    M[r][k] -= f * M[c][k]
    return [M[k][3] / M[k][k] if M[k][k] else 0.0 for k in range(3)]


def _refit_plane(pts, coef, drop=25, rounds=2):
    for _ in range(rounds):
        kept = [p for p in pts if p[2] - (coef[0] + coef[1] * p[0] + coef[2] * p[1]) > -drop]
        if len(kept) < 20:
            break
        coef = _fit_plane(kept)
    return coef


def _block_quantiles(pts, w, h, nb=8, q=0.8):
    """把环带点按 nb×nb 分块，每块取 q 分位（块里只要有一小半背景，就拿到背景亮部）。"""
    blocks = {}
    for x, y, v in pts:
        k = (min(nb - 1, x * nb // max(1, w)), min(nb - 1, y * nb // max(1, h)))
        blocks.setdefault(k, []).append(v)
    out = []
    for (bx, by), vals in blocks.items():
        if len(vals) < 6:
            continue
        vals.sort()
        out.append(((bx + 0.5) * w / nb, (by + 0.5) * h / nb, vals[min(len(vals) - 1, int(len(vals) * q))]))
    return out


def _fit_plane_robust(pts, w, h, drop=25):
    """先用分块高分位定初值（避开胶体污染），再用「比平面暗 drop 以上就丢」的残差门限精修。"""
    blocks = _block_quantiles(pts, w, h)
    coef = None
    if len(blocks) >= 4:
        vmax = max(b[2] for b in blocks)
        init = [b for b in blocks if b[2] >= vmax - 40]
        if len(init) >= 4:
            coef = _fit_plane(init)
            kept = [p for p in pts if p[2] - (coef[0] + coef[1] * p[0] + coef[2] * p[1]) > -drop]
            if len(kept) >= 20:
                coef = _fit_plane(kept)
    if coef is None:
        coef = _fit_plane(pts)
    return _refit_plane(pts, coef, drop)


def bg_plane(w, h, gray, inset=0.08, band=0.06, drop=25):
    """用 8%~14% 环带的亮样本拟一个平面当灯箱背景；紧凑构图时自动改看最外圈。

    返回 (a, b, c, info)：bg(x,y) = a + b*x + c*y。

    紧凑构图（胶占画面 84%~92%）里 8%~14% 环带整圈落进胶内：照旧拟合会把**胶**当背景，胶内
    浅色区被判成背景、轮廓碎掉，甚至整张图被当成一块胶。两道防线：
      1) 拟合本身抗污染：分块取 80 分位当初值 + 「比平面暗 25 灰阶以上就丢」的残差门限；
      2) 兜底：同时看最外圈 1%~6% 环带（那里一定还有背景），标准环带的亮部（p90）或中位数
         明显比外圈暗（p90 差 > 12 或中位数差 > 10 灰阶）时整片换成外圈拟合——后一条兜住
         「紧构图 + 浅色胶 + 顶部齿缝透出灯箱」把 p90 顶高却仍有大半环带落在胶里的情况。
    """
    pts = _ring_points(w, h, gray, inset, band)
    if len(pts) < 20:
        pts = [(x, y, gray[y * w + x]) for y in range(0, h, 2) for x in range(0, w, 2)]
    if not pts:
        return 0.0, 0.0, 0.0, {"samples": 0, "ring_median": 0, "center": 0.0, "source": "empty"}
    coef = _fit_plane_robust(pts, w, h, drop)
    vals = sorted(p[2] for p in pts)
    ring_median = vals[len(vals) // 2]
    ring_bright = vals[min(len(vals) - 1, int(len(vals) * 0.9))]
    info = {"samples": len(pts), "ring_median": ring_median, "ring_bright": ring_bright,
            "source": "ring"}

    outer = _ring_points(w, h, gray, 0.01, 0.05)
    if len(outer) >= 40:
        ov = sorted(p[2] for p in outer)
        outer_bright = ov[min(len(ov) - 1, int(len(ov) * 0.9))]
        outer_median = ov[len(ov) // 2]
        info["outer_bright"] = outer_bright
        info["outer_median"] = outer_median
        if ring_bright < outer_bright - 12 or ring_median < outer_median - 10:
            coef = _fit_plane_robust(outer, w, h, drop)
            info["source"] = "outer"
    info["center"] = round(coef[0] + coef[1] * w / 2.0 + coef[2] * h / 2.0, 1)
    return coef[0], coef[1], coef[2], info


def ink_mask(w, h, gray, blue, plane, cue="dark", thr=None, blue_thr=22):
    """cue: dark = 比背景暗；chroma = 蓝度；union = 两者取或。

    thr=None → 逐像素自适应 max(6, 背景/20)；显式给 thr 就尊重它（--ink-thr）。
    """
    a, b, c = plane
    m = bytearray(w * h)
    dark_on = cue != "chroma"
    blue_on = cue != "dark"
    for y in range(h):
        row = y * w
        bg_y = a + c * y
        for x in range(w):
            p = row + x
            hit = False
            if dark_on:
                bgv = bg_y + b * x
                t = thr if thr is not None else max(6, int(bgv) // 20)
                hit = gray[p] < bgv - t
            if not hit and blue_on:
                hit = blue[p] > blue_thr
            if hit:
                m[p] = 1
    return m


def _dilate_bits(M, n, w):
    """位运算膨胀：每像素 1 字节（0/1），横竖各 OR 三次平移 = 3×3 膨胀，C 速度。"""
    span = (1 << (8 * n)) - 1
    D = M | ((M << 8) & span) | (M >> 8)
    stride = 8 * w
    return D | ((D << stride) & span) | (D >> stride)


def morph(m, w, h, op, r=1):
    """方形结构元的腐蚀/膨胀，可分离，O(w*h)。op: 'erode' | 'dilate'。

    越界邻居按「不参与」处理（与旧版 3×3 内联实现一致）：膨胀只看得到 1，腐蚀只看得到 0。
    r=1 时走大整数位运算（一行像素 = 8*w bit），纯 Python 也够快；其余 r 用慢速通用实现。
    """
    if r != 1:
        return _morph_slow(m, w, h, op, r)
    n = w * h
    M = int.from_bytes(bytes(m), "little")
    if op == "dilate":
        return bytearray(_dilate_bits(M, n, w).to_bytes(n, "little"))
    ones = int.from_bytes(b"\x01" * n, "little")
    D = _dilate_bits(M ^ ones, n, w)      # 腐蚀 = 反色膨胀再反色
    return bytearray((D ^ ones).to_bytes(n, "little"))


def _morph_slow(m, w, h, op, r):
    tmp = bytearray(w * h)
    want = 1 if op == "dilate" else 0
    for y in range(h):
        row = y * w
        for x in range(w):
            lo = x - r if x > r else 0
            hi = x + r if x + r < w - 1 else w - 1
            v = 1 - want
            for xx in range(lo, hi + 1):
                if m[row + xx] == want:
                    v = want
                    break
            tmp[row + x] = v
    out = bytearray(w * h)
    for x in range(w):
        for y in range(h):
            lo = y - r if y > r else 0
            hi = y + r if y + r < h - 1 else h - 1
            v = 1 - want
            for yy in range(lo, hi + 1):
                if tmp[yy * w + x] == want:
                    v = want
                    break
            out[y * w + x] = v
    return out


def close_mask(m, w, h, r=1):
    """闭运算：dilate → erode（填胶内浅色区 / 条带之间的小空隙）。"""
    return morph(morph(m, w, h, "dilate", r), w, h, "erode", r)


def open_mask(m, w, h, r=1):
    """开运算：erode → dilate（去掉 1~2 px 的细碎噪点，矩形胶的 bbox 不变）。"""
    return morph(morph(m, w, h, "erode", r), w, h, "dilate", r)


def components(m, w, h, border_ok=False):
    """4 连通；return [(area, bbox, pixels)]，按面积降序。"""
    seen = bytearray(w * h)
    comps = []
    for start in range(w * h):
        if not m[start] or seen[start]:
            continue
        stack = [start]
        seen[start] = 1
        area = 0
        pixels = []
        x0 = x1 = start % w
        y0 = y1 = start // w
        touches = False
        while stack:
            p = stack.pop()
            area += 1
            pixels.append(p)
            x, y = p % w, p // w
            if x < x0: x0 = x
            if x > x1: x1 = x
            if y < y0: y0 = y
            if y > y1: y1 = y
            if x == 0 or y == 0 or x == w - 1 or y == h - 1:
                touches = True
            for q in (p - 1 if x else -1, p + 1 if x < w - 1 else -1, p - w if y else -1, p + w if y < h - 1 else -1):
                if q >= 0 and m[q] and not seen[q]:
                    seen[q] = 1
                    stack.append(q)
        if touches and not border_ok:
            continue
        comps.append((area, (x0, y0, x1, y1), pixels))
    comps.sort(key=lambda c: -c[0])
    return comps


def comp_mask(w, h, pixels):
    out = bytearray(w * h)
    for p in pixels:
        out[p] = 1
    return out


# ---------------------------------------------------------------- 稳健直线拟合

def _robust_line(pts, max_pairs=600):
    """Theil-Sen（采样配对斜率中位数）+ MAD 内点筛选 + OLS 精修。

    pts = [(t, v)]，拟合 v = slope*t + intercept。
    → (slope, intercept, inlier_count, total_count, mad_px)，点不够 → None。
    """
    n = len(pts)
    if n < 2:
        return None
    pairs = []
    total = n * (n - 1) // 2
    if total <= max_pairs:
        for i in range(n - 1):
            ti, vi = pts[i]
            for j in range(i + 1, n):
                pairs.append((ti, vi, pts[j][0], pts[j][1]))
    else:
        seed = 20261207
        while len(pairs) < max_pairs:
            seed = (1103515245 * seed + 12345) & 0x7FFFFFFF
            i = seed % n
            seed = (1103515245 * seed + 12345) & 0x7FFFFFFF
            j = seed % n
            if i != j:
                pairs.append((pts[i][0], pts[i][1], pts[j][0], pts[j][1]))
    slopes = []
    for t1, v1, t2, v2 in pairs:
        dt = t2 - t1
        if dt:
            slopes.append((v2 - v1) / float(dt))
    if not slopes:
        return None
    a = _median(slopes)
    b = _median([v - a * t for t, v in pts])
    inl = pts
    for _ in range(3):
        res = [v - (a * t + b) for t, v in pts]
        med = _median(res)
        mad = _median([abs(r - med) for r in res])
        lim = max(1.2, 3.0 * 1.4826 * mad)
        inl = [p for p, r in zip(pts, res) if abs(r - med) <= lim]
        if len(inl) < max(4, n // 3):
            inl = pts
            break
        m = len(inl)
        st = sum(p[0] for p in inl)
        sv = sum(p[1] for p in inl)
        stt = sum(p[0] * p[0] for p in inl)
        stv = sum(p[0] * p[1] for p in inl)
        den = m * stt - st * st
        if not den:
            break
        a2 = (m * stv - st * sv) / den
        b2 = (sv - a2 * st) / m
        done = abs(a2 - a) < 1e-9 and abs(b2 - b) < 1e-9
        a, b = a2, b2
        if done:
            break
    res = [v - (a * t + b) for t, v in inl]
    return a, b, len(inl), n, _median([abs(r) for r in res]) if res else 0.0


def fit_edge(m, w, h, bbox, side, frac=(0.2, 0.8)):
    """在 bbox 的 frac 段里逐行/逐列取边像素，做稳健直线拟合。

    side = "left"/"right"：竖边，t = y、v = x（逐行取最左/最右像素）→ slope = dx/dy；
    side = "bottom"：底边，t = x、v = y（逐列从下往上取最下像素）→ slope = dy/dx。
    → (slope, intercept, inlier_count, total_count, mad_px) 或 None。
    注意：bbox 必须是**未裁剪的原始连通域**外接框（先 trim 会把斜边截平，斜率被腰斩）。
    """
    x0, y0, x1, y1 = [int(round(v)) for v in bbox]
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(w - 1, x1), min(h - 1, y1)
    pts = []
    if side in ("left", "right"):
        ya = int(round(y0 + (y1 - y0) * frac[0]))
        yb = int(round(y0 + (y1 - y0) * frac[1]))
        for y in range(max(0, ya), min(h - 1, yb) + 1):
            row = y * w
            if side == "left":
                for x in range(x0, x1 + 1):
                    if m[row + x]:
                        pts.append((y, x))
                        break
            else:
                for x in range(x1, x0 - 1, -1):
                    if m[row + x]:
                        pts.append((y, x))
                        break
    elif side == "bottom":
        xa = int(round(x0 + (x1 - x0) * frac[0]))
        xb = int(round(x0 + (x1 - x0) * frac[1]))
        for x in range(max(0, xa), min(w - 1, xb) + 1):
            for y in range(y1, y0 - 1, -1):
                if m[y * w + x]:
                    pts.append((x, y))
                    break
    else:
        raise ValueError("fit_edge: side 只接受 left / right / bottom（收到 %r）" % (side,))
    if len(pts) < MIN_EDGE_POINTS:
        return None
    return _robust_line(pts)


def fit_edges(m, w, h, bbox, fracs=None):
    """三边拟合 + 换算成「转正角」（magick 语义）。

    → {side: {slope, intercept, inliers, total, mad, angle, span}}
      angle：left/right = +atan(dx/dy)，bottom = −atan(dy/dx)。
    """
    fr = {"left": (0.15, 0.85), "right": (0.15, 0.85), "bottom": (0.12, 0.88)}
    if fracs:
        fr.update(fracs)
    x0, y0, x1, y1 = bbox
    out = {}
    for side in ("left", "right", "bottom"):
        f = fr[side]
        got = fit_edge(m, w, h, bbox, side, f)
        if not got:
            continue
        slope, intercept, nin, ntot, mad = got
        ang = -math.degrees(math.atan(slope)) if side == "bottom" else math.degrees(math.atan(slope))
        span = (x1 - x0) * (f[1] - f[0]) if side == "bottom" else (y1 - y0) * (f[1] - f[0])
        out[side] = {"slope": slope, "intercept": intercept, "inliers": nin, "total": ntot,
                     "mad": mad, "angle": ang, "span": max(0.0, span)}
    return out


def _edge_quality(e):
    """一条边的可信度：内点率高、残差小、跨度长。"""
    return (e["inliers"] / float(max(1, e["total"]))) * (1.0 + math.log1p(max(0.0, e["span"]))) \
        / (0.5 + e["mad"])


def _weighted_angle(edges):
    tw = 0.0
    ta = 0.0
    for e in edges:
        wgt = e["inliers"] / (0.5 + e["mad"])
        tw += wgt
        ta += wgt * e["angle"]
    return ta / tw if tw else 0.0


def combine_angle(edges):
    """边间一致性校验 + 加权融合 + 近 0° 吸附。→ (angle, debug)。"""
    valid = [e for e in edges.values()
             if e and e["total"] >= MIN_EDGE_POINTS
             and e["inliers"] / float(e["total"]) >= MIN_INLIER_RATIO]
    if not valid:
        return 0.0, {"valid": 0, "chosen": [], "dropped": [], "spread": None}
    chosen = list(valid)
    dropped = []
    if len(valid) >= 3:
        best = None
        for i in range(len(valid)):
            for j in range(i + 1, len(valid)):
                d = abs(valid[i]["angle"] - valid[j]["angle"])
                if best is None or d < best[0]:
                    best = (d, i, j)
        d, i, j = best
        if d <= PAIR_ANGLE_TOL:
            pair = [valid[i], valid[j]]
            mean = _weighted_angle(pair)
            third = [e for k, e in enumerate(valid) if k not in (i, j)]
            keep = [e for e in third if abs(e["angle"] - mean) <= THIRD_ANGLE_TOL]
            dropped = [e for e in third if e not in keep]
            chosen = pair + keep
        else:
            chosen = [max(valid, key=_edge_quality)]
            dropped = [e for e in valid if e is not chosen[0]]
    elif len(valid) == 2:
        a, b = valid
        if abs(a["angle"] - b["angle"]) > TWO_EDGE_TOL:
            chosen = [max(valid, key=_edge_quality)]
            dropped = [e for e in valid if e is not chosen[0]]
    ang = _weighted_angle(chosen)
    if abs(ang) < ANGLE_SNAP:
        ang = 0.0
    return ang, {"valid": len(valid), "chosen": list(chosen), "dropped": dropped,
                 "spread": max(e["angle"] for e in chosen) - min(e["angle"] for e in chosen)}


# ---------------------------------------------------------------- 旋转正交投影修边

def _quad_from_rect(rect, cx, cy, angle):
    """正交坐标 (u, v) 里的矩形 → 原图 4 角点（TL TR BR BL）。"""
    a = math.radians(angle)
    ca, sa = math.cos(a), math.sin(a)
    u0, v0, u1, v1 = rect

    def inv(u, v):
        return (cx + u * ca + v * sa, cy - u * sa + v * ca)

    return [inv(u0, v0), inv(u1, v0), inv(u1, v1), inv(u0, v1)]


def _row_gaps(us, u_left, u_right):
    """一行前景在 [u_left, u_right] 内的内部空洞数（相邻 u 间隔 ≥ TOP_GAP_STEP 计 1 个）。"""
    su = sorted(u for u in us if u_left <= u <= u_right)
    if len(su) < 2:
        return 0
    gaps = 0
    prev = su[0]
    for u in su[1:]:
        if u - prev >= TOP_GAP_STEP:
            gaps += 1
        prev = u
    return gaps


def project_trim(pixels, w, h, angle, cov=0.5, top_ratio=TOP_RATIO):
    """把连通域投到绕 (w/2, h/2) 旋转后的正交 (u, v) 坐标系里投影修边。

    - 左右边：列投影，覆盖率 >= cov·max；底边：行投影 >= cov·max；
    - 顶边：不以硬阈值切齿。参考覆盖率取主体中段行的中位数，从上往下找**连续 TOP_RUN 行**
      稳定达到 top_ratio·ref 且行内内部空洞数 <= TOP_MAX_GAPS 的第一行 —— 既跳过倒伏密集的
      上样孔齿区（覆盖率可达 85%~95% 但仍有多处齿缝镂空），又容忍顶角小缺口（缺口在侧边、
      内部无空洞）；若找不到则回退到纯覆盖率判据；
    - 结果逆旋转回原图 → quad（4 角点，TL TR BR BL）+ 正交坐标里的 rect。
    """
    if not pixels:
        return None
    a = math.radians(angle)
    ca, sa = math.cos(a), math.sin(a)
    cx, cy = w / 2.0, h / 2.0
    cols, rows, row_us = {}, {}, {}
    for p in pixels:
        x = p % w
        y = p // w
        dx = x - cx
        dy = y - cy
        # 别用 int(round())：h 为奇数时 dy 全是半整数，Python 的银行家舍入会把相邻两行
        # 舍到同一个 v、下一行空过去（行投影出现空洞，顶边平台检测直接失效）。
        u = int(math.floor(dx * ca - dy * sa + 0.5))
        v = int(math.floor(dx * sa + dy * ca + 0.5))
        cols[u] = cols.get(u, 0) + 1
        rows[v] = rows.get(v, 0) + 1
        ru = row_us.get(v)
        if ru is None:
            row_us[v] = [u]
        else:
            ru.append(u)
    if not cols or not rows:
        return None
    cmax = max(cols.values())
    rmax = max(rows.values())
    us = sorted(cols)
    u_left = min(u for u in us if cols[u] >= cov * cmax)
    u_right = max(u for u in us if cols[u] >= cov * cmax)
    vs = sorted(rows)
    v_lo, v_hi = vs[0], vs[-1]
    lo_mid = v_lo + 0.30 * (v_hi - v_lo)
    hi_mid = v_lo + 0.70 * (v_hi - v_lo)
    mid = [rows[v] for v in range(int(lo_mid), int(hi_mid) + 1) if v in rows]
    ref = _median(mid) if mid else rmax
    v_top = None
    run = 0
    for v in range(v_lo, v_hi + 1):
        if rows.get(v, 0) >= top_ratio * ref and _row_gaps(row_us.get(v, ()), u_left, u_right) <= TOP_MAX_GAPS:
            run += 1
            if run >= TOP_RUN:
                v_top = v - (TOP_RUN - 1)
                break
        else:
            run = 0
    if v_top is None:
        run = 0
        for v in range(v_lo, v_hi + 1):
            if rows.get(v, 0) >= top_ratio * ref:
                run += 1
                if run >= TOP_RUN:
                    v_top = v - (TOP_RUN - 1)
                    break
            else:
                run = 0
    if v_top is None:
        v_top = min(v for v in vs if rows[v] >= cov * rmax)
    v_bot = max(v for v in vs if rows[v] >= cov * rmax)
    rect = (u_left - 0.5, v_top - 0.5, u_right + 0.5, v_bot + 0.5)
    return _quad_from_rect(rect, cx, cy, angle), rect


def trim_quad(cm, w, h, bbox, angle, cov=0.5, top_ratio=TOP_RATIO):
    """mask 版 project_trim：扫描 bbox 里的连通域像素。→ (quad, rect) 或 None。"""
    x0, y0, x1, y1 = [int(round(v)) for v in bbox]
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(w - 1, x1), min(h - 1, y1)
    pixels = [y * w + x for y in range(y0, y1 + 1) for x in range(x0, x1 + 1) if cm[y * w + x]]
    return project_trim(pixels, w, h, angle, cov, top_ratio)


def trim_bbox(cm, w, h, bbox, cov=0.5, top_cov=0.9):
    """向后兼容的轴对齐修边（无倾角）：返回 (x0, y0, x1, y1)。

    新管线走 trim_quad / project_trim；这个入口留给直接 import 的旧代码。
    """
    got = trim_quad(cm, w, h, bbox, 0.0, cov=cov, top_ratio=top_cov)
    if not got:
        return bbox
    quad = got[0]
    xs = [p[0] for p in quad]
    ys = [p[1] for p in quad]
    return (min(xs), min(ys), max(xs), max(ys))


# ---------------------------------------------------------------- 边缘梯度 / 打分

def _edge_score(gray, w, h, quad, n=18, reach=2.2):
    """沿四边法向采样「外亮内暗」的灰度对比（dark 胶为正）。→ 平均灰阶差。"""
    tot = 0.0
    cnt = 0
    for i in range(4):
        x0, y0 = quad[i]
        x1, y1 = quad[(i + 1) % 4]
        ex, ey = x1 - x0, y1 - y0
        long = math.hypot(ex, ey)
        if long < 6:
            continue
        nx, ny = ey / long, -ex / long
        for j in range(1, n):
            t = j / float(n)
            px = x0 + ex * t
            py = y0 + ey * t
            xo = int(round(px + nx * reach))
            yo = int(round(py + ny * reach))
            xi = int(round(px - nx * reach))
            yi = int(round(py - ny * reach))
            if not (0 <= xo < w and 0 <= yo < h and 0 <= xi < w and 0 <= yi < h):
                continue
            tot += gray[yo * w + xo] - gray[yi * w + xi]
            cnt += 1
    return tot / cnt if cnt else 0.0


def _bbox_iou(a, b):
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    iw = min(ax1, bx1) - max(ax0, bx0) + 1
    ih = min(ay1, by1) - max(ay0, by0) + 1
    if iw <= 0 or ih <= 0:
        return 0.0
    inter = iw * ih
    ua = (ax1 - ax0 + 1) * (ay1 - ay0 + 1) + (bx1 - bx0 + 1) * (by1 - by0 + 1) - inter
    return inter / float(ua) if ua else 0.0


def _score(cand, quad, sw, sh, aspect, gray, cross_bbox):
    """候选打分：矩形填充度 × 尺寸先验 × 边缘梯度 × 跨线索一致性。"""
    rw = math.hypot(quad[1][0] - quad[0][0], quad[1][1] - quad[0][1])
    rh = math.hypot(quad[2][0] - quad[1][0], quad[2][1] - quad[1][1])
    if rw <= 2 or rh <= 2:
        return -1.0
    af = (rw * rh) / float(sw * sh)
    if not 0.02 <= af <= 0.995:
        return -1.0
    fill = min(1.0, cand["area"] / (rw * rh))
    s = 0.35 + 0.65 * fill
    if aspect:
        ratio = rh / rw
        s *= math.exp(-0.5 * (math.log(max(ratio, 1e-9) / aspect) / 0.30) ** 2)
    grad = _edge_score(gray, sw, sh, quad, n=12, reach=1.8)
    s *= 1.0 + 0.5 * max(0.0, min(1.0, grad / 40.0))
    if cross_bbox is not None and _bbox_iou(cand["bbox"], cross_bbox) > 0.2:
        s *= 1.12
    return s * (0.6 + 0.4 * min(1.0, math.sqrt(af)))


# ---------------------------------------------------------------- 候选生成（小尺度）

def _downsample_u8(a, w, h, longest):
    """最近邻缩小到长边 <= longest（bytearray 的 1 字节/像素灰度或蓝度）。"""
    if max(w, h) <= longest:
        return w, h, a
    f = max(w, h) / float(longest)
    sw = max(1, int(round(w / f)))
    sh = max(1, int(round(h / f)))
    out = bytearray(sw * sh)
    for y in range(sh):
        sy = min(h - 1, int(y * f))
        row = sy * w
        o = y * sw
        for x in range(sw):
            out[o + x] = a[row + min(w - 1, int(x * f))]
    return sw, sh, out


def _collect(sw, sh, sg, sblue, plane, name, thr, blue_thr, out, seen):
    m = close_mask(ink_mask(sw, sh, sg, sblue, plane, name, thr, blue_thr), sw, sh)
    m = open_mask(m, sw, sh)
    comps = components(m, sw, sh)
    if not comps or comps[0][0] < 0.15 * sw * sh:
        comps = components(m, sw, sh, border_ok=True) or comps
    for area, bbox, pixels in comps[:4]:
        if area < 0.01 * sw * sh:
            continue
        key = bbox
        dup = False
        for prev in seen:
            if _bbox_iou(prev, key) > 0.92:
                dup = True
                break
        if dup:
            continue
        seen.append(key)
        out.append({"area": area, "bbox": bbox, "pixels": pixels, "cue": name, "thr": thr})


def _candidates(sw, sh, sg, sblue, plane, cue, thr, base_thr):
    """多线索 × 多阈值 + 闭运算的连通域候选。"""
    out, seen = [], []
    if cue == "chroma":
        for bt in (22, 14):
            _collect(sw, sh, sg, sblue, plane, "chroma", None, bt, out, seen)
    elif cue == "union":
        for t in ([thr] if thr is not None else [None, base_thr - 5]):
            _collect(sw, sh, sg, sblue, plane, "union", t, 22, out, seen)
    else:
        thrs = [thr] if thr is not None else [None, base_thr + 8, base_thr - 5]
        for t in thrs:
            _collect(sw, sh, sg, sblue, plane, "dark", t, 22, out, seen)
    return out


# ---------------------------------------------------------------- 分析尺度局部精修

def _local_measure(gray, blue, plane, w, h, cand, f):
    """把小区候选映射到分析尺度：只在该窗口里建 mask / 三边拟合 / 旋转投影修边。

    窗口里不再做第二次连通域标记：候选的 bbox 已经是小尺度上那个连通域的外接框，映射到分析
    尺度后 ±2 px 内就是同一条胶（省掉 18 万像素的 labeling，占原来 1/4 的耗时）。

    返回 {angle, quad(分析坐标), rect, center, bbox, teeth} 或 None。
    """
    x0, y0, x1, y1 = cand["bbox"]
    pad_x = 0.08 * (x1 - x0 + 1) + 6
    pad_y = 0.08 * (y1 - y0 + 1) + 6
    bx0 = max(0, int(math.floor(x0 * f - pad_x)))
    bx1 = min(w - 1, int(math.ceil(x1 * f + pad_x)))
    by0 = max(0, int(math.floor(y0 * f - pad_y)))
    by1 = min(h - 1, int(math.ceil(y1 * f + pad_y)))
    lw, lh = bx1 - bx0 + 1, by1 - by0 + 1
    if lw < 12 or lh < 12:
        return None
    a, b, c = plane
    cue, thr = cand["cue"], cand["thr"]
    lmask = bytearray(lw * lh)
    for y in range(lh):
        gy = by0 + y
        row = gy * w
        bg_y = a + c * gy
        o = y * lw
        for x in range(lw):
            gx = bx0 + x
            p = row + gx
            hit = False
            if cue != "chroma":
                bgv = bg_y + b * gx
                t = thr if thr is not None else max(6, int(bgv) // 20)
                hit = gray[p] < bgv - t
            if not hit and cue != "dark":
                hit = blue[p] > 22
            if hit:
                lmask[o + x] = 1
    lmask = close_mask(lmask, lw, lh)
    # 连通域外接框 = 候选 bbox 映射过来（±2 px 容差）
    cb = (max(0, int(math.floor(x0 * f)) - bx0 - 2), max(0, int(math.floor(y0 * f)) - by0 - 2),
          min(lw - 1, int(math.ceil((x1 + 1) * f)) - bx0 + 2), min(lh - 1, int(math.ceil((y1 + 1) * f)) - by0 + 2))
    if cb[2] - cb[0] < 10 or cb[3] - cb[1] < 10:
        return None
    pixels = [y * lw + x for y in range(cb[1], cb[3] + 1) for x in range(cb[0], cb[2] + 1) if lmask[y * lw + x]]
    if len(pixels) < 0.01 * lw * lh:
        return None
    edges = fit_edges(lmask, lw, lh, cb)
    ang, _dbg = combine_angle(edges)
    got = project_trim(pixels, lw, lh, ang)
    if not got:
        return None
    quad_l, rect = got
    cxw = bx0 + lw / 2.0
    cyw = by0 + lh / 2.0
    quad = [(x + bx0, y + by0) for x, y in quad_l]
    # 顶部齿区：原始连通域比修出来的上缘还高 → 精修时不许顶边向外漂进齿里
    min_y = min(p[1] for p in quad)
    teeth = (by0 + cb[1]) < min_y - 4
    return {"angle": ang, "quad": quad, "rect": rect, "center": (cxw, cyw),
            "bbox": (cb[0] + bx0, cb[1] + by0, cb[2] + bx0, cb[3] + by0),
            "teeth": teeth, "edges": edges}


def _refine(gray, w, h, rect, center, angle, teeth=False):
    """4-DOF (cx, cy, w, angle) 的轻量局部精修：角度粗→细，再逐边回调。

    只沿四边稀疏采 18 点做灰度法向梯度；总成本 < 0.1 s。
    顶边有齿（teeth）时只允许向内收，防止裁进上样孔齿区。
    """
    cx, cy = center

    def quad(r, a):
        return _quad_from_rect(r, cx, cy, a)

    def sc(r, a):
        return _edge_score(gray, w, h, quad(r, a), n=18, reach=2.2)

    def inside(r, a):
        for px, py in quad(r, a):
            if px < -2 or py < -2 or px > w + 1 or py > h + 1:
                return False
        return True

    base = sc(rect, angle)
    best_a, best_s = angle, base
    for d in (-1.5, -1.0, -0.5, 0.5, 1.0, 1.5):
        s = sc(rect, angle + d)
        if s > best_s + 1e-9:
            best_s, best_a = s, angle + d
    coarse = best_a
    for d in (-0.3, -0.2, -0.1, 0.1, 0.2, 0.3):
        s = sc(rect, coarse + d)
        if s > best_s + 1e-9:
            best_s, best_a = s, coarse + d
    # 近 0° 且梯度没有显著增益 → 保持 0°（0° 的胶不能被噪声推成 0.1°）
    if abs(angle) < 0.30:
        s0 = sc(rect, 0.0)
        if best_s - s0 < 1.5:
            best_a = 0.0
    rect = list(rect)

    def try_edge(idx, deltas):
        best_s2 = sc(rect, best_a)
        best_d = 0
        for d in deltas:
            r = list(rect)
            r[idx] += d
            if r[2] - r[0] < 10 or r[3] - r[1] < 10:
                continue
            s = sc(r, best_a)
            if s > best_s2 + 0.25 and inside(r, best_a):
                best_s2, best_d = s, d
        if best_d:
            rect[idx] += best_d

    try_edge(0, (-4, -3, -2, -1, 1, 2, 3, 4))
    try_edge(1, (1, 2, 3, 4) if teeth else (1, 2, 3, 4, -1, -2))
    try_edge(2, (-4, -3, -2, -1, 1, 2, 3, 4))
    try_edge(3, (-4, -3, -2, -1, 1, 2, 3, 4))
    return tuple(rect), best_a


# ---------------------------------------------------------------- 入口

def detect_gel(path, longest=700, cue="dark", rect=None, thr=None, aspect=None):
    """→ dict：原图坐标下的胶面 4 角点 / 外接矩形 + 转正角 + 分析尺度信息。

    aspect = 期望的 高/宽（height_cm / width_cm）；None = 自由尺寸（不加强长宽比先验）。
    """
    W0, H0 = identify(path)
    w, h, rgb = read_ppm(path, longest)
    gray = to_gray(w, h, rgb)
    blue = blue_cue(w, h, rgb)
    plane_info = bg_plane(w, h, gray)
    plane, binfo = plane_info[:3], plane_info[3]
    s = W0 / float(w)

    sw, sh, sg = _downsample_u8(gray, w, h, CAND_LONGEST)
    _sw2, _sh2, sblue = _downsample_u8(blue, w, h, CAND_LONGEST)
    fs = w / float(sw)
    small_plane = (plane[0], plane[1] * fs, plane[2] * fs)
    base_thr = max(6, int(plane[0] + plane[1] * w / 2.0 + plane[2] * h / 2.0) // 20)

    # 跨线索对照（诊断 + 打分用）：两种判据各自的连通域
    cross = {}
    cross_small = {}
    for name in ("dark", "chroma"):
        cc = components(close_mask(ink_mask(sw, sh, sg, sblue, small_plane, name), sw, sh), sw, sh)
        if not cc:
            cc = components(close_mask(ink_mask(sw, sh, sg, sblue, small_plane, name), sw, sh),
                            sw, sh, border_ok=True)
        if cc:
            bb = cc[0][1]
            cross_small[name] = bb
            cross[name] = (round(bb[0] * fs, 1), round(bb[1] * fs, 1),
                           round(bb[2] * fs, 1), round(bb[3] * fs, 1))
            cross[name + "_area_frac"] = round(cc[0][0] / float(sw * sh), 4)
        else:
            cross_small[name] = None
            cross[name] = None
            cross[name + "_area_frac"] = None

    if rect is not None:
        return {"path": path, "image": (W0, H0), "analysis": (w, h), "scale": s, "cross_cue": cross,
                "bbox_analysis": tuple(int(round(v / s)) for v in rect), "rect_orig": rect,
                "quad_orig": None, "angle_vertical": 0.0, "edge_fits": {},
                "bg_plane": [round(v, 4) for v in plane], "bg_source": binfo.get("source", "ring"),
                "override": True}

    cands = _candidates(sw, sh, sg, sblue, small_plane, cue, thr, base_thr)
    if not cands:
        cands = _collect_border_fallback(sw, sh, sg, sblue, small_plane, cue, thr)
    if not cands:
        raise RuntimeError("没找到胶面：没有非背景的连通区域（换 --cue chroma / 调 --ink-thr / 给 --rect）")

    chroma_bbox = cross_small.get("chroma")
    measured = []
    for cand in cands[:10]:
        cm = comp_mask(sw, sh, cand["pixels"])
        edges = fit_edges(cm, sw, sh, cand["bbox"])
        ang, _dbg = combine_angle(edges)
        got = project_trim(cand["pixels"], sw, sh, ang)
        if not got:
            continue
        quad, _r = got
        sc = _score(cand, quad, sw, sh, aspect, sg, chroma_bbox)
        if sc <= 0:
            continue
        cand["score"] = sc
        cand["angle"] = ang
        measured.append(cand)
    if not measured:
        raise RuntimeError("没找到胶面：候选连通域都不像胶体（换 --cue chroma / 调 --ink-thr / 给 --rect）")

    best = max(measured, key=lambda c: c["score"])
    f = w / float(sw)
    loc = _local_measure(gray, blue, plane, w, h, best, f)
    if loc is None:
        # 局部窗口失败（极薄/极碎）→ 退回小尺度结果，等比放大
        quad = [(x * f, y * f) for x, y in project_trim(best["pixels"], sw, sh, best["angle"])[0]]
        ang = best["angle"]
        bbox_a = best["bbox"]
    else:
        rect, ang = _refine(gray, w, h, loc["rect"], loc["center"], loc["angle"], loc["teeth"])
        quad = _quad_from_rect(rect, loc["center"][0], loc["center"][1], ang)
        bbox_a = loc["bbox"]
    if abs(ang) < ANGLE_SNAP:
        ang = 0.0
    quad_orig = [(round(x * s, 3), round(y * s, 3)) for x, y in quad]
    xs = [p[0] for p in quad_orig]
    ys = [p[1] for p in quad_orig]
    rect_orig = (min(xs), min(ys), max(xs), max(ys))
    edges = loc["edges"] if loc else {}
    return {
        "path": path,
        "image": (W0, H0),
        "analysis": (w, h),
        "scale": s,
        "area_frac": round(best["area"] / float(sw * sh), 4),
        "bbox_analysis": (int(round(min(xs) / s)), int(round(min(ys) / s)),
                          int(round(max(xs) / s)), int(round(max(ys) / s))),
        "cue": cue,
        "bg_plane": [round(v, 4) for v in plane],
        "bg_source": binfo.get("source", "ring"),
        "cross_cue": cross,
        "rect_orig": rect_orig,
        "quad_orig": quad_orig,
        "angle_vertical": round(ang, 4) if ang else 0.0,
        "edge_fits": {k: (round(v["slope"], 5), round(v["intercept"], 2), v["inliers"], v["total"])
                      for k, v in edges.items()},
        "candidates_tried": [{"cue": c["cue"], "thr": c["thr"], "score": round(c["score"], 4),
                              "angle": round(c["angle"], 3)} for c in measured],
        "score": round(best["score"], 4),
        "bbox_raw_analysis": bbox_a,
    }


def _collect_border_fallback(sw, sh, sg, sblue, plane, cue, thr):
    """贴边（照片裁到胶本身）的兜底候选：允许连通域碰画面边。"""
    out, seen = [], []
    name = "chroma" if cue == "chroma" else cue
    _collect(sw, sh, sg, sblue, plane, name, thr, 22, out, seen)
    return out
