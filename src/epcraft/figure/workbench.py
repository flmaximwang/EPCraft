#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Workbench 模型：用户在 VectorCraft 里改的那块「整胶 + 线」，与它的读回与校验（spec §4）。

模型是纯数据，单位 cm，原点 = 裁切后胶面左上角（与 record 同一口径，gel-prior §7）：

    {"gel":    {"width_cm", "height_cm"},
     "lanes":  [{"left_points", "right_points",             按中心从左到右；第 i 条 = 泳道 i+1；
                 "left_cm", "right_cm",                     left/right_points = 该道左/右边界折线（cm，y 递增）
                 "warped", "trimmed"}],                     相邻泳道首尾相接（泳道 i 的 right = 泳道 i+1 的 left）
     "bands":  [{"mw", "y_cm"}],                             marker 条带线，自上而下
     "marker_lane": n,                                       1 起；由条带线落在哪条泳道里决定
                                                             （0 条线时取 ep-meta 记的那个）
     "meta":   {...}}                                        ep-meta 文字对象里的运行元数据

**没有全局积分窗**（2026-12 起，spec `curved-lane-rectification.md` §2）：每条泳道的 analysis 参考线由它
左右两条分隔线的**所有锚点**给出 —— 两侧锚点数相同则逐对连接（2 点即顶边 left_points[0] → right_points[0]、
底边末锚点连线）；不同则按归一化纵向站位并集补点，任何锚点都不落单。用户想改某一道的分析范围就把那条
分隔线的锚点拖到新位置；相邻泳道共用的分隔线被拖动时，两边一起变（这正是胶面真实变形的样子）。`left_cm` / `right_cm` 只是 left/right_points[0] 的 x
（版式、拼缝、标签都按胶顶那一行排），保留它们是为了让只关心顶行的调用方不必解包折线。

`left_points` / `right_points` 都是 **≥ 2 个锚点的开放折线**（y 严格递增），两侧锚点数**不必相等**。
两个锚点 = 一条直线边（矩形或梯形）；三个及以上 = 弯曲边（凝胶 smile / 拍摄透视 / 边缘卷曲）。
只要任一侧 ≥ 3 个锚点，或顶 / 底边左右端点不等高，这条泳道就标 `warped = True`：

    warped=False  两条 2 点直线 + 顶底水平 → Figure 用 clip / clip_quad 直接剪原图，剖面走线性插值
    warped=True   交给 gel/warp.py 做 2D 像素拉直（曲边 Coons 映射 + 逐行 Jacobian 面积因子）

两侧锚点数不同也合法：`t ∈ [0, 1]` 先各自在左右折线上按**归一化纵向进度**取点，再按 `u` 线性混合
（`P(u, t) = (1-u)·P_L(t) + u·P_R(t)`，见 `gel/warp.py`）。纵坐标取横截面中点守恒，让弯曲的 marker
道与旁边直道在同一水平线上对齐（分子量标定靠它）。

文档里的绑定靠**图层**，不靠对象名（用户新画的线没有名字也算）：
    lanes 图层里的开放折线 → 按**顶锚点 x** 排序，相邻两条夹一条泳道（相邻泳道共用中间那条分隔线：
                             n 道 = n+1 条线）；折线上所有锚点都读，不只看首末两点；
    trimmed 图层里的短线 → 中点落在哪条泳道里，那条泳道就不进 Figure（trim 标记）；
    marker bands 图层里的横线 → 名字必须是 `band <MW>`；
    sample bands 图层里的线 → 样品带刻度（名字 `peak n.k`；读回时按中点 x 判泳道，名字不参与，spec §7.5）；
    gel 图层里顶层的 image `gel` → Workbench 上胶面的位置与比例（pt ↔ cm 就从它的 xf 来）。
分隔线必须是**无 live 的纯锚点路径**（`vc.polyline` / 控制口 `path.create`）：带 `live.shape == "line"`
的活直线在 VectorCraft 里只能沿直线拖端点 / 旋转，没法在中间加锚点。横线取两端 y 的中点。

依赖 vc_file（文档读写）、mw_report（分子量数字与 MW 槽位展开）；from_image 另用 well_grid（泳道种子）与
profiles（marker 行）。marker 带「出生即 MW」：第 k 条检出带 = 第 k 个 MW 槽（ep-bdt），没有配对步骤。
"""
import json
import re

from ..gel import lane_mapping
from ..gel import profiles
from ..gel import warp
from ..vc import file as vc_file
from ..gel import wells as well_grid
from ..config import as_entry
from ..gel.mw import expand_marker_mws, parse_mw, split_peak_note
from ..gfx.text_layout import window_deg


PT = vc_file.PT_PER_CM
# 图层：列表顺序 = 文件里自下而上（spec §4.2）。(名字, printable, visible, locked, 颜色预设)
# 颜色预设只用 0–8（打得开的文档里用过的值；更大的没验过）
LAYERS = [
    ("gel", True, True, True, 0),
    ("transformed", False, True, True, 1),        # Transformation 画板：拉直后的整胶 PNG "transformed gel"
    ("analysis", False, True, True, 5),           # 泳道号 tag n / t-tag n 与锚点参考线 edge n.*
    ("sample bands", False, True, False, 5),      # 样品带刻度 peak n.k：用户可删 / 拖 / 补（spec §7.5）
    ("lanes", False, True, False, 2),             # n+1 条纯锚点折线（无 live；y 递增；相邻泳道共用）
    ("trimmed", False, True, False, 6),
    ("marker bands", False, True, False, 3),
    ("labels", True, True, False, 4),
    ("profiles", True, True, True, 7),
    ("ep-meta", False, False, True, 8),
    ("photo", False, True, True, 0),              # Crop 画板（crop-artboard spec §3）：照片预览，锁定
    ("crop", False, True, False, 2),              # Crop 画板：裁切框，用户可移动 / 旋转 / 等比缩放
]
TRANSFORMED_NAME = "transformed gel"
RGB = {"lane": (0.0, 0.7, 1.0), "trimmed": (0.6, 0.6, 0.6),
       "band": (0.9, 0.0, 0.6), "edge": (0.55, 0.85, 0.95)}
TRIM_Y_CM = 0.35                   # trim 标记画在胶面上沿之上多少 cm（泳道号在 0.14 cm 处）
LINE_W = 0.5                       # pt
MARGIN_CM = 0.6                    # Workbench 画板四周留白（放泳道号）
GRAB_CM = 0.15                     # 横线伸出胶边/泳道边的长度，方便抓
BOTTOM_GUARD = 0.03                # 默认积分窗下沿避开胶底渐变（失效报告 §4：97.7% 处的假结构）
TOP_GUARD_CM = 0.15                # 默认积分窗上沿避开加样孔：孔底的 U 形轮廓在胶面最上 0.12 cm 里，
                                   # 不让开时每条剖面开头都是一根大尖峰（V5 在 IMG_1496 上看到），还会撑大每道的满幅
_BAND_NAME = re.compile(r"^\s*band\s+(\d+(?:\.\d+)?)\s*$", re.I)


class WorkbenchError(RuntimeError):
    """Workbench 读不通：消息逐条写「在 VectorCraft 里改什么」。"""


def rows_needed(marker_labels):
    """markers 配置的 labels → 要几条 band 线（rows 求和）。"""
    return sum(max(1, int(as_entry(e, {}).get("rows", 1))) for e in marker_labels)


# ---------------------------------------------------------------- 从探测结果建模

def from_record(rec, lane_names, marker_labels, marker_lane, marker_rows_cm=None,
                trim=(), window=None, meta=None):
    """record（stage 1–3 的 cm 输出）→ Workbench 模型。

    lane_names    = 每条泳道的名字（从左到右，"" = 空道），长度 = record 的泳道数；
    marker_labels = markers 配置的 labels（字符串或 {text, rows}），自上而下；
    marker_lane   = marker 泳道号（1 起）；
    marker_rows_cm= 手工标定的 marker 行（cm）；省略 = 用 record 里该泳道探到的条带；
    trim          = 要放进 trimmed 图层的泳道号；
    window        = (top_cm, bottom_cm)；省略 = 上沿让开加样孔 0.15 cm、下沿让开 3%。
    标定行按 y 升序直接挂 MW 槽（ep-bdt）：0/1/2 行都收，数量对不上只记进 marker_confidence。
    """
    gel = {"width_cm": float(rec["gel"]["width_cm"]), "height_cm": float(rec["gel"]["height_cm"])}
    src = sorted(rec["lanes"], key=lambda ln: ln["x_cm"])
    n = len(src)
    if len(lane_names) != n:
        raise WorkbenchError("lanes 配置有 %d 个名字，胶上是 %d 条泳道" % (len(lane_names), n))
    if not 1 <= int(marker_lane) <= n:
        raise WorkbenchError("marker 泳道 %s 超出 1–%d" % (marker_lane, n))
    xs = [float(ln["x_cm"]) for ln in src]
    top, bottom = window if window else (TOP_GUARD_CM, gel["height_cm"] * (1.0 - BOTTOM_GUARD))
    lanes = _cells(xs, gel["width_cm"], trim,
                   float(src[0]["width_cm"]) / 2.0, float(src[-1]["width_cm"]) / 2.0, top, bottom)

    if marker_rows_cm is None:
        idx = src[int(marker_lane) - 1]["index"]
        marker_rows_cm = [b["y_cm"] for b in rec["bands"][str(idx)]]
    return _assemble(gel, lanes, marker_rows_cm, lane_names, marker_labels, marker_lane, meta, "探到")


def from_image(png, gel_width_cm, gel_height_cm, lane_count, pitch_prior_cm, lane_names, marker_labels,
               marker_lane, marker_rows_cm=None, trim=(), window=None, meta=None):
    """胶面图（stage 1 的产物，PNG 字节）→ Workbench 模型。不用老 stage 2/3（V8）：

    泳道 = well_grid 的等距梳子（相位与间距由胶面顶上的加样孔定）；
    marker 条带线 = marker 泳道剖面上**显著度最高的 need 个局部极小**（profiles.pick_marker，spec ep-9ji）：
    带数由标签给（MW 槽位之和），不用噪声门槛 —— 梯子道的噪声量的是条带自己（IMG_1586 第 3 道 σ = 17.2，
    11 条带只过 1 条）。位置比老 stage 3 的行准：老行在 5 张 DGC 照片上一律偏下 0.13–0.5 mm（V4 实测）。
    第 k 条检出带（y 升序）直接挂第 k 个 MW 槽（ep-bdt「出生即 MW」）—— 没有配对步骤，数量对不上也不拒绝：
    叫出几条放几条线，少了只挂前 k 个 MW，多了不落线。
    pick_marker 的闸门（断崖 + 下限 + 候选数）**只决定置信度**：不抛错，结果写进 meta["marker_confidence"]
    = {ok, picked, need, gate, notes}（gate = None 或没过闸门的原因）。render 用它挑候选道 / 标低置信。
    返回 (模型, 种子信息 dict：pitch_cm / first_cm / source / depth / note)。
    """
    w, h, gray = profiles.gel_gray(png)
    ppc = w / float(gel_width_cm)
    if abs(h / ppc - gel_height_cm) > max(0.02, 2.0 / ppc):
        raise WorkbenchError("胶面图 %dx%d px 与胶面 %.3f×%.3f cm 不成比例" % (w, h, gel_width_cm, gel_height_cm))
    if len(lane_names) != lane_count:
        raise WorkbenchError("lanes 配置有 %d 个名字，胶上是 %d 条泳道" % (len(lane_names), lane_count))
    if not 1 <= int(marker_lane) <= lane_count:
        raise WorkbenchError("marker 泳道 %s 超出 1–%d" % (marker_lane, lane_count))
    sd = well_grid.seed(gray, w, h, ppc, lane_count, pitch_prior_cm)
    # 胶面高取**图本身**的宽高比（整像素）：预设高 6.25 cm 在 300 dpi 下是 738 px = 6.2469 cm。
    # 读回（from_document）只能从图量高，两边口径不一致时，刚 render 完的文档第一次 sync 就会「改」画板与剪切框。
    gel = {"width_cm": float(gel_width_cm), "height_cm": h * float(gel_width_cm) / w}
    top, bottom = window if window else (TOP_GUARD_CM, gel["height_cm"] * (1.0 - BOTTOM_GUARD))
    lanes = _cells([sd["first_cm"] + k * sd["pitch_cm"] for k in range(lane_count)], float(gel_width_cm), trim,
                   sd["pitch_cm"] / 2.0, sd["pitch_cm"] / 2.0, top, bottom)
    need = rows_needed(marker_labels)
    m = dict(meta or {})
    gate = None
    if marker_rows_cm is None:
        ml = lanes[int(marker_lane) - 1]
        ys, gs = profiles.lane_profile(gray, w, h, ppc, ml["left_cm"], ml["right_cm"], top, bottom)
        picked_rows, info = profiles.pick_marker(ys, gs, ppc, need)
        marker_rows_cm = [r["y_cm"] for r in picked_rows]
        gate = info                                           # 断崖倍数 / 闸门结果 → meta.marker_confidence
    m["seed"] = {k: sd[k] for k in ("pitch_cm", "first_cm", "source", "depth")}
    model = _assemble(gel, lanes, marker_rows_cm, lane_names, marker_labels, marker_lane, m,
                      "的剖面上叫出", gate)
    return model, sd


def _cells(xs, width_cm, trim, half_first, half_last, top_cm, bottom_cm):
    """泳道中心 → 首尾相接的矩形泳道：相邻两道的分隔线在两中心的中点；最外两条线在首/末道中心外 half_*。

    每条泳道写成两条 **2 锚点**折线（`[[x, top], [x, bottom]]`）：新文档的分隔线一律是纯锚点路径，
    用户可以在 VectorCraft 里往中间加锚点把它折弯（spec `curved-lane-rectification.md` §2.1）。
    """
    n = len(xs)
    cuts = ([max(0.0, xs[0] - half_first)] + [(a + b) / 2.0 for a, b in zip(xs, xs[1:])]
            + [min(width_cm, xs[-1] + half_last)])
    y0, y1 = round(float(top_cm), 4), round(float(bottom_cm), 4)
    lanes = []
    for i in range(n):
        a, b = round(cuts[i], 4), round(cuts[i + 1], 4)
        lanes.append({"left_points": [[a, y0], [a, y1]], "right_points": [[b, y0], [b, y1]],
                      "left_cm": a, "right_cm": b, "warped": False,
                      "trimmed": (i + 1) in set(trim)})
    return lanes


# ---------------------------------------------------------------- 折线泳道的几何

QUAD_TOL_CM = profiles.QUAD_TOL_CM  # 顶边 / 底边左右端点的高差超过它 = 斜边（触发 2D 拉直）


def side_points(ln, side):
    """泳道某一侧的折线锚点 [(x, y), …]（cm，y 递增）。缺键 / 少于 2 点 → WorkbenchError。"""
    key = "left_points" if side == "left" else "right_points"
    pts = ln.get(key)
    if not pts or len(pts) < 2:
        raise WorkbenchError("泳道缺 %s（至少要 2 个锚点）—— 重新 render" % key)
    return [(float(p[0]), float(p[1])) for p in pts]


_seg_x = profiles._seg_x
_interp_x = profiles._interp_x


def lane_bounds(ln, y_cm=0.0, height_cm=None):
    """泳道在 y 处的两条边界 x（cm）→ (L, R)。折线按 y 分段线性插值。

    height_cm 只为旧签名兼容保留：折线自带 y，不再需要胶面高才能插值。"""
    return _interp_x(side_points(ln, "left"), y_cm), _interp_x(side_points(ln, "right"), y_cm)


def lane_centre_at(ln, y_cm=0.0, height_cm=None):
    """泳道在 y 处的中点 x（cm）；标签 / 刻度落位用（胶顶那行就是泳道中心）。"""
    l, r = lane_bounds(ln, y_cm, height_cm)
    return (l + r) / 2.0


def lane_span_cm(ln):
    """泳道的分析窗 (top_cm, bottom_cm)：顶边 / 底边各自的中点 y（横截面中点守恒）。"""
    left, right = side_points(ln, "left"), side_points(ln, "right")
    return ((left[0][1] + right[0][1]) / 2.0, (left[-1][1] + right[-1][1]) / 2.0)


def lane_is_warped(ln):
    """这条泳道要不要 2D 像素拉直：任一侧 ≥ 3 个锚点，或顶 / 底边左右端点不等高。

    纯 2 点直线 + 水平顶底（矩形、平顶平底梯形）→ False：Figure 继续用 clip / clip_quad。"""
    left, right = side_points(ln, "left"), side_points(ln, "right")
    if len(left) >= 3 or len(right) >= 3:
        return True
    return (abs(left[0][1] - right[0][1]) > QUAD_TOL_CM
            or abs(left[-1][1] - right[-1][1]) > QUAD_TOL_CM)


def lane_is_quad(ln):
    """旧名字（版式调用方用）：这条泳道不是纯矩形 —— 顶底两行边界不同，或已标 warped。"""
    if ln.get("warped") or lane_is_warped(ln):
        return True
    left, right = side_points(ln, "left"), side_points(ln, "right")
    return abs(left[0][0] - left[-1][0]) > 1e-9 or abs(right[0][0] - right[-1][0]) > 1e-9


def lane_corners(ln):
    """泳道四角 [TL, TR, BR, BL]（cm）：左 / 右折线的首末锚点。"""
    left, right = side_points(ln, "left"), side_points(ln, "right")
    return [left[0], right[0], right[-1], left[-1]]


def lane_separators(model):
    """模型的 n+1 条分隔线 → 折线锚点列表 [[(x, y), …], …]（下标 + 1 = 分隔线号）。

    相邻泳道共用一条：泳道 i 的右边界就是泳道 i+1 的左边界（validate 校验两者逐点相等）。"""
    lanes = model["lanes"]
    if not lanes:
        return []
    return [side_points(lanes[0], "left")] + [side_points(ln, "right") for ln in lanes]


def lane_edges(model, y0_cm=None, y1_cm=None, height_cm=None):
    """旧接口（只取分隔线在两条横线上的 x）→ [(x_at_y0, x_at_y1)]。

    新版几何请用 `lane_separators`（保留全部锚点）。这里只为还按「两行 x」取值的调用方保留，
    默认 y0 / y1 = 各条线自己的首 / 末锚点 y。"""
    seps = lane_separators(model)
    if not seps:
        return []
    y0 = seps[0][0][1] if y0_cm is None else float(y0_cm)
    y1 = seps[0][-1][1] if y1_cm is None else float(y1_cm)
    return [(_interp_x(sep, y0), _interp_x(sep, y1)) for sep in seps]


def _seg_intersect(a, b, c, d):
    """线段 ab 与 cd 是否相交 → 交点在线段 ab 上的参数 t（0..1），否则 None。"""
    (x1, y1), (x2, y2) = a, b
    (x3, y3), (x4, y4) = c, d
    den = (x2 - x1) * (y4 - y3) - (y2 - y1) * (x4 - x3)
    if abs(den) < 1e-12:
        return None
    t = ((x3 - x1) * (y4 - y3) - (y3 - y1) * (x4 - x3)) / den
    u = ((x3 - x1) * (y2 - y1) - (y3 - y1) * (x2 - x1)) / den
    if -1e-9 <= t <= 1 + 1e-9 and -1e-9 <= u <= 1 + 1e-9:
        return max(0.0, min(1.0, t))
    return None


def _separator_crossings(seps, height_cm=None):
    """分隔线两两相交 → [(i, j, y_cm)]（i、j 是 1 起的线号，i < j；y 是交点所在的胶面行）。

    每条线都是分段折线，所以逐段两两求交。只报**两条线 y 范围重叠**那段里的交点（相邻分隔线在
    泳道顶 / 底之外本来就不会同时存在）。端点处相碰不算（那是「边宽几乎为 0」那条检查的事）。"""
    out, seen = [], set()
    for i in range(len(seps)):
        for j in range(i + 1, len(seps)):
            a, b = seps[i], seps[j]
            lo, hi = max(a[0][1], b[0][1]), min(a[-1][1], b[-1][1])
            if hi - lo <= 1e-9:
                continue
            for p, q in zip(a, a[1:]):
                for r, s in zip(b, b[1:]):
                    t = _seg_intersect(p, q, r, s)
                    if t is None:
                        continue
                    y = p[1] + (q[1] - p[1]) * t
                    if not (lo + 1e-9 < y < hi - 1e-9):
                        continue
                    key = (i + 1, j + 1, round(y, 3))
                    if key not in seen:
                        seen.add(key)
                        out.append(key)
    return sorted(out)




def marker_mws(marker_labels):
    """marker 标签 → (MW 槽序列, 提示)。每个标签占 max(1, rows) 个槽（并带 = 两个槽）。"""
    entries = [as_entry(e, {}) for e in marker_labels]
    for e in entries:
        if not parse_mw(e.get("text", "")):
            raise WorkbenchError("marker 标签 %r 里没有分子量数字，没法做成 band 线" % e.get("text"))
    return expand_marker_mws(entries, as_entry)


def bands_from_rows(marker_rows_cm, mws, marker_lane, how, gate=None, notes=None):
    """marker 行 + MW 槽 → (bands, notes, marker_confidence)。「出生即 MW」的唯一实现（ep-bdt）。

    第 k 条带（y 升序）挂第 k 个 MW 槽，没有配对步骤；叫出几条放几条线，数量对不上不拒绝 ——
    少了只挂前 k 个槽，多了不落线，两者都进 notes；劈峰只提示、不并峰。
    gate = profiles.pick_marker 的 info（闸门只决定置信度，不影响这里挂几条线）。
    notes = 调用方已有的提示（marker 标签展开时产生的那几条），接在后面。
    render（from_image / from_record）与 `sync --reset-marker` 重检都走这里：MW 顺序语义只有一份。
    """
    notes = list(notes or [])
    rows = sorted(float(y) for y in marker_rows_cm)
    bands = [{"mw": float(mw), "y_cm": round(float(y), 4)}
             for y, mw in zip(rows, mws) if mw is not None]
    if len(rows) < len(mws):
        notes.append("marker 泳道 %d %s %d 条带，标签要 %d 个 MW 槽：只挂前 %d 个"
                     % (int(marker_lane), how, len(rows), len(mws), len(rows)))
    elif len(rows) > len(mws):
        notes.append("marker 泳道 %d %s %d 条带，比标签的 %d 个 MW 槽多 %d 条：多出的不落线"
                     % (int(marker_lane), how, len(rows), len(mws), len(rows) - len(mws)))
    split = split_peak_note(rows)
    if split:
        notes.append(split)
    # 置信信息：闸门（pick_marker）只决定这里，不决定成败。picked = 真落线的条数。
    # ratio / nth / next 是断崖诊断（render 全不过闸门时拿 ratio 挑道、终端打印用），不影响语义。
    g = gate or {}
    # ok = 闸门过 + 每个 MW 槽都挂上了 + 没有劈峰提示。只比 len(rows) == len(mws) 不够：
    # rows 多于数字时计数可能相等，而槽里有 None → 实际落线更少。
    full = len(rows) == len(mws) and all(mw is not None for mw in mws)
    ok = bool(g.get("ok", True)) and full and not split
    gate_reason = None if g.get("ok", True) else g.get("reason")
    if not full and not gate_reason:
        gate_reason = "检出 %d 条带、MW 槽 %d 个、实际落线 %d 条" % (len(rows), len(mws), len(bands))
    if split and not gate_reason:
        gate_reason = split
    conf = {"ok": ok, "picked": len(bands), "need": len(mws), "gate": gate_reason,
            "ratio": g.get("ratio"), "nth": g.get("nth"), "next": g.get("next"), "notes": notes}
    return bands, notes, conf


def fit_bands(marker_rows_cm, marker_labels, marker_lane, how, gate=None):
    """marker 行 + 标签 → (bands, notes, marker_confidence)（render 两个入口用的那层）。"""
    mws, notes = marker_mws(marker_labels)
    return bands_from_rows(marker_rows_cm, mws, marker_lane, how, gate, notes)


def _assemble(gel, lanes, marker_rows_cm, lane_names, marker_labels, marker_lane, meta, how, gate=None):
    """两个建模入口的共同后半段：MW 槽按序直挂、置信信息、元数据、校验。

    积分窗不再是模型级的一个值：每条泳道的起止边就是它左右折线的首 / 末锚点（spec §2.2）。"""
    entries = [as_entry(e, {}) for e in marker_labels]
    bands, notes, conf = fit_bands(marker_rows_cm, entries, marker_lane, how, gate)

    m = dict(meta or {})
    # 与 figure.DEFAULT_MARKER_LABEL_ANGLE 同值（本模块在管线里排 figure 之前，不能 import 它）
    marker_angle = (m.get("label_angle") or {}).get("marker")
    marker_angle = 0.0 if marker_angle is None else float(marker_angle)

    def _label_meta(e):
        """一条 marker 标签的元数据。角度 0 不写（旧文档 sync 后逐字节不变 → 幂等）。"""
        d = {"text": e.get("text", ""), "mws": parse_mw(e.get("text", ""))}
        a = window_deg(e.get("angle", marker_angle))
        if abs(a) > 1e-9:
            d["angle"] = a
        if e.get("color"):
            d["color"] = e["color"]
        return d

    m.update(lane_names=list(lane_names),
             marker_labels=[_label_meta(e) for e in entries],
             prev_centres_cm=[round((ln["left_cm"] + ln["right_cm"]) / 2.0, 4) for ln in lanes],
             # ep-meta 记一份 marker 泳道：0 条 band 线时文档里没有线可量，读回只能靠它
             marker_lane=int(marker_lane))
    m["marker_confidence"] = conf
    model = {"gel": gel, "lanes": lanes, "bands": bands,
             "marker_lane": int(marker_lane), "meta": m}
    errs = validate(model)
    if errs:
        raise WorkbenchError("探测结果建出的 Workbench 不合法：\n- " + "\n- ".join(errs))
    return model


# ---------------------------------------------------------------- 写进文档

def make_layers(doc, skip=()):
    """按 spec §4.2 的顺序建全部图层（Figure / Profiles 的东西以后也放进这些层）。→ {名字: 图层}
    skip = 不建的图层名（没有 Crop 画板的文档不建 photo / crop）。"""
    return {name: vc_file.add_layer(doc, name, printable=p, visible=v, locked=lk, color=col)
            for name, p, v, lk, col in LAYERS if name not in skip}


def layer_props(name):
    """LAYERS 里的一行 → 建图层用的属性（旧文档 sync 时补 sample bands 用）。"""
    for nm, printable, visible, locked, color in LAYERS:
        if nm == name:
            return {"name": nm, "printable": printable, "visible": visible, "locked": locked, "color": color}
    raise WorkbenchError("LAYERS 里没有图层 %r" % name)


def frame(model, x0, y0=0.0):
    """Workbench 画板与胶面在文档里的位置（pt）：{"artboard": (x, y, w, h), "gel_x", "gel_y"}。"""
    m = MARGIN_CM * PT
    w = model["gel"]["width_cm"] * PT + 2 * m
    h = model["gel"]["height_cm"] * PT + 2 * m
    return {"artboard": (x0, y0, w, h), "gel_x": x0 + m, "gel_y": y0 + m}


def lane_span_pt(gx, lane, y_cm=0.0, height_cm=None, x_interval=None):
    """band 横线在文档里的两端 x（pt）：泳道左右边各伸出 GRAB_CM（与 add_workbench / doc_edit 同一几何）。"""
    xl, xr = x_interval if x_interval is not None else lane_bounds(lane, y_cm, height_cm)
    return (gx + (xl - GRAB_CM) * PT, gx + (xr + GRAB_CM) * PT)


def band_name(mw):
    """band 线在文档里的名字：`band <MW>`（`%g`；from_document 用 _BAND_NAME 读回）。"""
    return "band %s" % _fmt_mw(mw)


def band_mw(name):
    """`band <MW>` 线名 → MW（不是 band 线 → None）。_BAND_NAME 的公开读法。"""
    m = _BAND_NAME.match(name or "")
    return float(m.group(1)) if m else None


def band_spec(band, lane, gx, gy, layer="marker bands", height_cm=None, x_interval=None):
    """一条 band 线的建对象规格（横跨 marker 泳道的洋红线）：几何与样式只此一份。

    x_interval 给定时画在 Transformation 画板拉直后的 x 区间上；否则按 Lanes 泳道在该行插值。
    """
    x0, x1 = lane_span_pt(gx, lane, band["y_cm"], height_cm, x_interval=x_interval)
    y = gy + float(band["y_cm"]) * PT
    return {"kind": "line", "layer": layer, "name": band_name(band["mw"]),
            "a": [x0, y], "b": [x1, y], "rgb": list(RGB["band"]), "width": LINE_W}


LEGACY_WINDOW = "window"                 # 旧版（ep-ggg 之前）的共用积分窗图层
RETIRED_WINDOW = "window（旧，已废弃）"     # 改名后下次 sync 就找不到它，ops 自然为空


def legacy_window_ops(document):
    """旧文档的 `window` 层（两条橙色横线）→ 一条 retire 操作。

    没有全局 window 之后，一道的参考线就是它两条分隔线对应锚点连起来的那一段
    （`edge_specs`），旧横线只会误导。第一次 sync / import 把线删掉、图层改名并隐藏；
    改名后 `legacy_window_ops` 再也找不到 `window`，所以这一步是幂等的。"""
    lay = vc_file.layer_by_name(document, LEGACY_WINDOW)
    if lay is None:
        return []
    return [{"op": "retire", "id": lay["id"], "name": RETIRED_WINDOW,
             "kids": [n["id"] for n in vc_file.lay_children(lay)]}]


def edge_pairs(left, right):
    """一道左右分隔线上成对的锚点（cm）：第 k 对就是第 k 条参考线的两端。

    两侧锚点数相同时（`target_rows` 模式与等锚点曲边泳道）按序号逐对连接，K = 2 即旧版的
    「首 / 末锚点」；不同时（旧式非对称曲边泳道）按归一化纵向站位的并集取点 —— 与
    `gel/warp.py` 的 `station_union` / `eval_side` 同口径，左右两侧每一个锚点的站位都在并集里，
    因此没有锚点会落单。"""
    if len(left) == len(right):
        return list(zip(left, right))
    return [(warp.eval_side(left, t), warp.eval_side(right, t))
            for t in warp.station_union(left, right)]


def edge_specs(model, gx, gy, layer="analysis"):
    """每道**每一个锚点**的浅色横向参考线规格（pt）。

    没有全局 `window` 层之后，这些线就是用户看清「这一道从哪开始、到哪结束、各切片边界在哪」的
    东西（spec §2.3）。左右分隔线锚点数相同则逐对连接（K = 2 时即首 / 末锚点）；锚点数不同则按
    归一化纵向站位并集补点，保证每个锚点都有参考线。Workbench 的 render / lane-label 与 Figure 的
    analysis 层都从这里取，几何只此一份。"""
    out = []
    for i, ln in enumerate(model["lanes"], 1):
        left, right = side_points(ln, "left"), side_points(ln, "right")
        for k, (a, b) in enumerate(edge_pairs(left, right), 1):
            out.append({"kind": "line", "layer": layer, "name": "edge %d.%d" % (i, k),
                        "a": [gx + a[0] * PT, gy + a[1] * PT],
                        "b": [gx + b[0] * PT, gy + b[1] * PT],
                        "rgb": list(RGB["edge"]), "width": LINE_W})
    return out


def add_workbench(doc, layers, model, gel_key, gel_w_px, gel_h_px, x0, y0=0.0, peaks=(), tags=True,
                  transformed_origin=None, x_intervals=None):
    """把模型画到 doc 上：Lanes 画板、整胶图、线、泳道号、ep-meta。返回 frame()。

    transformed_origin=(tx, ty) 给出时，marker bands 与 sample bands 画在 Transformation 画板上
    （按 x_intervals 横向定位）；否则画在 Lanes 上（旧/独立测试口径）。
    """
    fr = frame(model, x0, y0)
    existing = next((a for a in doc["top"]["document"]["artboards"] if a.get("name") == "Lanes"), None)
    if existing is not None:
        ax, ay, aw, ah = fr["artboard"]
        existing["rect"] = {"x0": float(ax), "y0": float(ay), "x1": float(ax + aw), "y1": float(ay + ah)}
    else:
        vc_file.add_artboard(doc, "Lanes", *fr["artboard"])
    gx, gy = fr["gel_x"], fr["gel_y"]
    W, H = model["gel"]["width_cm"], model["gel"]["height_cm"]
    s = W * PT / float(gel_w_px)
    if abs(gel_h_px * s - H * PT) > max(1.0, 0.01 * H * PT):
        raise WorkbenchError("胶面图 %dx%d px 与胶面 %.3f×%.3f cm 的宽高比不符"
                             % (gel_w_px, gel_h_px, W, H))
    X = lambda cm: gx + cm * PT
    Y = lambda cm: gy + cm * PT
    kids = vc_file.lay_children
    kids(layers["gel"]).append(vc_file.image(doc, "gel", gel_key, gel_w_px, gel_h_px, gx, gy, s))

    lanes = model["lanes"]
    for sep in lane_separators(model):
        kids(layers["lanes"]).append(vc_file.polyline(
            doc, "lane", [(X(x), Y(y)) for x, y in sep], RGB["lane"], LINE_W))
    if tags:
        for sp in edge_specs(model, gx, gy):
            kids(layers["analysis"]).append(vc_file.line(doc, sp["name"], tuple(sp["a"]), tuple(sp["b"]),
                                                         tuple(sp["rgb"]), sp["width"]))
    for i, ln in enumerate(lanes, 1):
        left = side_points(ln, "left")
        if ln["trimmed"]:
            a, b = ln["left_cm"], ln["right_cm"]
            q = (b - a) / 4.0
            kids(layers["trimmed"]).append(vc_file.line(doc, "trim", (X(a + q), Y(-TRIM_Y_CM)), (X(b - q), Y(-TRIM_Y_CM)),
                                                        RGB["trimmed"], 1.5))
        if tags:
            kids(layers["analysis"]).append(vc_file.text(
                doc, "tag %d" % i, X(lane_centre_at(ln, left[0][1], H)), gy - 4, str(i), size=6,
                rgb=(0.35, 0.35, 0.35)))
    bx0, by0 = transformed_origin if transformed_origin is not None else (gx, gy)
    ml = model.get("marker_lane")
    if model["bands"] and ml is not None:
        mk_idx = ml - 1
        mk = model["lanes"][mk_idx]
        mk_iv = x_intervals[mk_idx] if x_intervals is not None else None
        for b in model["bands"]:
            sp = band_spec(b, mk, bx0, by0, height_cm=H, x_interval=mk_iv)
            kids(layers["marker bands"]).append(vc_file.line(doc, sp["name"], tuple(sp["a"]), tuple(sp["b"]),
                                                             RGB["band"], LINE_W))
    by_lane = {}
    for lane, y_cm in peaks:
        if int(lane) != model["marker_lane"]:
            by_lane.setdefault(int(lane), []).append(float(y_cm))
    for lane in sorted(by_lane):
        ln = model["lanes"][lane - 1]
        for k, y_cm in enumerate(sorted(by_lane[lane]), 1):
            if x_intervals is not None:
                cx = (x_intervals[lane - 1][0] + x_intervals[lane - 1][1]) / 2.0
            else:
                cx = lane_centre_at(ln, y_cm, H)
            kids(layers["sample bands"]).append(vc_file.line(
                doc, "peak %d.%d" % (lane, k),
                (bx0 + (cx - 0.08) * PT, by0 + y_cm * PT),
                (bx0 + (cx + 0.08) * PT, by0 + y_cm * PT),
                (0.1, 0.6, 0.1), LINE_W))
    kids(layers["ep-meta"]).append(vc_file.text(
        doc, "ep-meta", fr["artboard"][0], fr["artboard"][1] + fr["artboard"][3] + 12,
        json.dumps(model["meta"], ensure_ascii=False, separators=(",", ":")), size=4, justify="Left"))
    return fr


# ---------------------------------------------------------------- 从文档读回

def _paths_in(document, name, ox, oy, notes, errs=None, anchor_count=None):
    """该图层里的开放路径 → [(点列表 [(x, y)] cm, 节点)]。**保留全部锚点**。

    泳道分隔线可以是多段折线（弯曲泳道），不能只看首末两点；闭合路径 / 非路径对象在旧模式里
    记提示后跳过。目标行映射模式（`errs` 非 None）**不能静默少一条分隔线**：坏对象 / 锚点太少
    都是错误，并点名对象 id（`anchor_count` 给出时说明该有的 K 个锚点）。"""
    strict = errs is not None
    l = vc_file.layer_by_name(document, name)
    out = []
    for _top, n in vc_file.walk({"layers": [l]} if l else {"layers": []}):
        k = n.get("kind", {})
        subs = (k.get("path") or {}).get("subpaths") or []
        if k.get("type") != "path" or len(subs) != 1 or subs[0].get("closed"):
            if k.get("type") not in ("group",):
                msg = "%s 图层里有一个不是开放路径的对象（id %s）" % (name, n.get("id"))
                (errs if strict else notes).append(
                    (msg + "—— 目标行映射模式的每条分隔线必须是一条开放折线，不能跳过")
                    if strict else (msg + "，忽略"))
            continue
        pts = [(ox(p["p"][0]), oy(p["p"][1])) for p in subs[0].get("anchors") or []]
        if len(pts) < 2:
            msg = "%s 图层里有一条只有 %d 个锚点的路径（id %s）" % (name, len(pts), n.get("id"))
            if strict:
                errs.append(msg + "—— 目标行映射模式不能少一条分隔线（每条要 %s 个锚点，"
                            "自上而下编号；只有 1 个锚点没法参与切片）"
                            % ("K = %d" % anchor_count if anchor_count else "K"))
            else:
                notes.append(msg + "，忽略")
            continue
        out.append((pts, n))
    return out


def exact_geometry(document, anchor_count=None):
    """迁移 / 激活用的**未四舍五入**几何：分隔线源点 + 胶面物理尺寸 + 原点 + 实际 px/cm。

    → {"separators": [[(x, y), …], …], "width_cm": W, "height_cm": H,
       "origin": (gx, gy), "px_per_cm": px / W}

    只读 gel 图与 lanes / trimmed 图层，**不校验** bands / marker / 变换元数据：迁移要能在这些
    下游数据过期（源宽变了、旧 marker x 不再落道）时照常读出真实旧端点。读不通抛 WorkbenchError。
    """
    gel_img = vc_file.gel_node(document)
    if gel_img is None:
        raise WorkbenchError("找不到 Workbench 的胶面图（gel 图层里名叫 gel 的图片，应恰好一张）")
    a, _b, _c, d_, gx, gy = gel_img["kind"]["xf"]
    if abs(a - d_) > 1e-6 * max(1.0, abs(a)):
        raise WorkbenchError("Workbench 胶面图被非等比缩放过（gel 图层应是锁定的）")
    W = gel_img["kind"]["width"] * a / PT
    H = gel_img["kind"]["height"] * a / PT
    cx = lambda pt: (pt - gx) / PT
    cy = lambda pt: (pt - gy) / PT
    errs, notes = [], []
    lanes = _shared_lanes(_paths_in(document, "lanes", cx, cy, notes, errs, anchor_count),
                          _paths_in(document, "trimmed", cx, cy, notes), errs, exact=True)
    if errs:
        raise WorkbenchError("02 - Lanes 的源分隔线读不通（什么都没动）：\n- %s" % "\n- ".join(errs))
    if not lanes:
        raise WorkbenchError("02 - Lanes 里没有成对的分隔线 —— 迁移至少要两条")
    return {"separators": lane_separators({"lanes": lanes}), "width_cm": W, "height_cm": H,
            "origin": (gx, gy), "px_per_cm": gel_img["kind"]["width"] / W}


def from_document(document, check_mapping=True, exact=False):
    """document.json 的结果（或 vc_file.read 的 top["document"]）→ (模型, 提示列表)。

    `check_mapping=False` 只跳过 ep-meta.lane_mapping 的校验（迁移修复坏 mapping 时用）；
    `exact=True` 强制源坐标 / 胶面尺寸不四舍五入（迁移读旧端点用；新模式本来就走 exact）。

    读不通 → WorkbenchError，消息列出全部要改的地方（一次说完，不让用户改一处跑一次）。
    """
    errs, notes = [], []
    gel_img = vc_file.gel_node(document)
    if gel_img is None:
        raise WorkbenchError("找不到 Workbench 的胶面图（gel 图层里名叫 gel 的图片，应恰好一张）—— "
                             "这不是本 skill 写的文档，或 gel 图层被改过；请重新 render")
    a, _b, _c, d_, gx, gy = gel_img["kind"]["xf"]
    if abs(a - d_) > 1e-6 * max(1.0, abs(a)):
        raise WorkbenchError("Workbench 胶面图被非等比缩放过（gel 图层应是锁定的）；请重新 render")
    W = gel_img["kind"]["width"] * a / PT
    H = gel_img["kind"]["height"] * a / PT
    cx = lambda pt: (pt - gx) / PT
    cy = lambda pt: (pt - gy) / PT

    t_img = vc_file.transformed_gel_node(document)
    bx0, by0 = (t_img["kind"]["xf"][4], t_img["kind"]["xf"][5]) if t_img is not None else (gx, gy)
    bcx = lambda pt: (pt - bx0) / PT
    bcy = lambda pt: (pt - by0) / PT

    target_mode = exact

    def paths(name, ox=cx, oy=cy):
        if name == "lanes" and target_mode:
            k = (meta.get("lane_mapping") or {}).get("anchor_count") if isinstance(meta, dict) else None
            return _paths_in(document, name, ox, oy, notes, errs, k)
        return _paths_in(document, name, ox, oy, notes)

    def lines(name, ox=cx, oy=cy):
        """路径 → [(x0, y0, x1, y1, 是否竖, 节点)]（首末两点口径；band / trim 这种横线用）。"""
        return [(pts[0][0], pts[0][1], pts[-1][0], pts[-1][1],
                 abs(pts[-1][0] - pts[0][0]) <= abs(pts[-1][1] - pts[0][1]), n)
                for pts, n in paths(name, ox, oy)]

    meta = {}
    node, parsed = vc_file.doc_meta(document)
    if node is None:
        notes.append("没有 ep-meta 文字对象 —— 泳道名匹配退回按顺序")
    elif parsed is not None:
        meta = parsed
    else:
        notes.append("ep-meta 文字不是 JSON（被改过？）—— 泳道名匹配退回按顺序")

    # 旧文档的草稿标定（meta.draft）就是旧版的低置信标记：换成新键，不静默丢掉置信信息。
    # 旧格式有两种：`draft = true`（布尔）和 `draft = {"picked","need","gate"}`（字典，main 上的实际形状）。
    if "marker_confidence" not in meta:
        legacy = meta.get("draft")
        if legacy:
            picked = need = gate = None
            if isinstance(legacy, dict):
                picked, need = legacy.get("picked"), legacy.get("need")
                gate = legacy.get("gate") or "旧文档的草稿标定"
            else:
                gate = "旧文档的草稿标定"
            meta["marker_confidence"] = {"ok": False, "picked": picked, "need": need,
                                         "gate": gate, "notes": []}
    meta.pop("draft", None)

    # 泳道（n+1 条折线；相邻两条夹一道）
    exact = exact or lane_mapping.has_mapping(meta)     # 目标行模式：源坐标 / 胶面尺寸不四舍五入
    target_mode = exact
    lanes = _shared_lanes(paths("lanes"), paths("trimmed"), errs, exact=exact)

    # marker 条带线（有 transformed gel 时坐标相对 Transformation 画板，否则相对 Lanes）
    bands, band_x, band_y, band_nm = [], [], [], []
    for x0, y0, x1, y1, vert, n in lines("marker bands", bcx, bcy):
        m = _BAND_NAME.match(n.get("name") or "")
        x, y = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        if vert:
            errs.append("marker bands 图层里有竖线（id %s）—— 条带线应是横线" % n.get("id"))
        elif not m:
            errs.append("marker bands 图层里有一条线名叫 %r（id %s）—— 改名为「band <分子量>」，如 band 35"
                        % (n.get("name"), n.get("id")))
        else:
            bands.append({"mw": float(m.group(1)), "y_cm": round(y, 4)})
            band_x.append(x)
            band_y.append(y)
            band_nm.append(n.get("name"))
    bands.sort(key=lambda b: b["y_cm"])

    model = {"gel": {"width_cm": W if exact else round(W, 4),
                     "height_cm": H if exact else round(H, 4)},
             "lanes": lanes, "bands": bands, "marker_lane": None, "meta": meta}
    if not errs and band_x:
        if t_img is not None:
            from ..gel import warp
            x_ints = warp.lane_x_intervals(lanes)
            where = [next((i for i, (xa, xb) in enumerate(x_ints, 1) if xa <= x <= xb), None)
                     for x in band_x]
        else:
            where = [next((i for i, ln in enumerate(lanes, 1)
                           if lane_bounds(ln, by, H)[0] <= x <= lane_bounds(ln, by, H)[1]), None)
                     for x, by in zip(band_x, band_y)]
        stray = [nm for nm, w in zip(band_nm, where) if w is None]
        hits = sorted({w for w in where if w is not None})
        if stray:
            errs.append("条带线 %s 的中点不在任何泳道里 —— 把它们拖回 marker 泳道上，或把那条泳道的边线拉宽"
                        % ", ".join(stray))
        elif len(hits) > 1:
            errs.append("marker 条带线横跨了泳道 %s —— 它们应当都落在 marker 那一条泳道里" % hits)
        else:
            model["marker_lane"] = hits[0]
    elif not errs:
        # 一条 band 线都没有：无 marker 模式允许 marker_lane=None；否则只能来自 ep-meta。
        ml_meta = meta.get("marker_lane")
        if isinstance(ml_meta, int) and not isinstance(ml_meta, bool) and 1 <= ml_meta <= len(lanes):
            model["marker_lane"] = ml_meta
        elif meta.get("no_marker"):
            model["marker_lane"] = None
        else:
            errs.append("marker bands 图层里一条 band 线都没有，ep-meta 也没记 marker 泳道 —— "
                        "重新 render，或在 ep-meta 里补 marker_lane")
    errs += validate(model, structural_only=bool(errs), check_mapping=check_mapping)
    if errs:
        raise WorkbenchError("Workbench 有 %d 处要改（什么都没动）：\n- %s" % (len(errs), "\n- ".join(errs)))
    return model, notes


def _ordered(pts, exact=False):
    """分隔线锚点规范化：按 y 升序（用户可能从胶底往上画）。

    `exact=True`（目标行映射模式）保留完整源坐标——版本摘要要能吃出极小的真实拖动；旧模式
    仍取 6 位小数，与历史结果逐位一致。"""
    if exact:
        seq = [(float(x), float(y)) for x, y in pts]
    else:
        seq = [(round(float(x), 6), round(float(y), 6)) for x, y in pts]
    return list(reversed(seq)) if seq[-1][1] < seq[0][1] else seq


def _shared_lanes(seps_raw, trims_raw, errs, exact=False):
    """lanes 层的开放折线 → 泳道：**相邻两条线夹一道**。

    排序按**顶锚点 x**（用户在胶顶看到的左右顺序就是泳道号顺序）。每条线保留**全部锚点**：
    两侧锚点数不必相等，各自按 y 递增即可；两条 2 点线 = 矩形泳道，把线中段拖弯就是曲边泳道。
    trim 标记（横着画的短线）按它所在那一行判道：折线按 y 插值，斜边 / 弯边也一样落对。
    """
    seps = [(_ordered(pts, exact), n) for pts, n in seps_raw]
    if len(seps) < 2:
        errs.append("lanes 图层里只有 %d 条分隔线 —— 至少两条才夹得出一条泳道" % len(seps))
        return []
    seps.sort(key=lambda e: (e[0][0][0], e[0][0][1]))
    lanes = []
    for (a, _na), (b, _nb) in zip(seps, seps[1:]):
        ln = {"left_points": [list(pt) for pt in a], "right_points": [list(pt) for pt in b],
              "left_cm": float(a[0][0]) if exact else round(a[0][0], 4),
              "right_cm": float(b[0][0]) if exact else round(b[0][0], 4), "trimmed": False}
        ln["warped"] = lane_is_warped(ln)
        lanes.append(ln)
    for pts, n in trims_raw:
        pp = _ordered(pts)
        (x0, y0), (x1, y1) = pp[0], pp[-1]
        if abs(x1 - x0) <= abs(y1 - y0):
            errs.append("trimmed 图层里有竖着画的线（id %s）—— 泳道分隔线都留在 lanes 里；要拿掉一条泳道，"
                        "在 trimmed 里画一条短横线落在那条泳道里" % n.get("id"))
            continue
        xm, ym = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        hit = next((ln for ln in lanes
                    if lane_bounds(ln, ym)[0] < xm < lane_bounds(ln, ym)[1]), None)
        if hit is None:
            errs.append("trimmed 图层里的线（id %s）中点不在任何泳道里 —— 把它拖进要拿掉的那条泳道上方"
                        % n.get("id"))
        else:
            hit["trimmed"] = True
    return lanes


def lane_at(model, x_cm, y_cm=None, *, transformed):
    """点 (x, y) 落在哪条泳道（1 起）：闭区间、从左往右第一条；道外 → None。y 省略 = 胶顶那一行。

    `transformed` 必填（无默认值），防止把拉直图坐标误按 02 - Lanes 归道：
    transformed=True 时按拉直胶面图上的横向区间 [x_0, x_1] 归道；False 时按 Lanes 折线在该行的
    L(y)..R(y) 判。"""
    if transformed:
        from ..gel import warp
        return next((i for i, (xa, xb) in enumerate(warp.lane_x_intervals(model["lanes"]), 1)
                     if xa <= x_cm <= xb), None)
    H = model.get("gel", {}).get("height_cm")
    return next((i for i, ln in enumerate(model["lanes"], 1)
                 if (lambda lr: lr[0] <= x_cm <= lr[1])(
                     lane_bounds(ln, 0.0 if y_cm is None else y_cm, H))), None)


def sample_ticks(document):
    """sample bands 图层的线 → [(中点 x_cm, 中点 y_cm, 节点)]（spec §7.5：名字不参与，按中点 x 归道）。

    有 transformed gel 时相对 Transformation 画板取 cm；否则相对 Lanes 胶图。图层不在 → []；
    组里的线也读；不是单条直线的对象跳过（组、文字都不是刻度）。"""
    lay = vc_file.layer_by_name(document, "sample bands")
    gel = vc_file.transformed_gel_node(document) or vc_file.gel_node(document)
    if not lay or gel is None:
        return []
    gx, gy = gel["kind"]["xf"][4], gel["kind"]["xf"][5]
    out = []
    for _top, n in vc_file.walk({"layers": [lay]}):
        k = n.get("kind", {})
        subs = (k.get("path") or {}).get("subpaths") or []
        if k.get("type") != "path" or len(subs) != 1:
            continue
        (x0, y0), (x1, y1) = vc_file.line_ends(n)
        out.append((((x0 + x1) / 2.0 - gx) / PT, ((y0 + y1) / 2.0 - gy) / PT, n))
    return out


def _quad_w(ln, where):
    """泳道在顶边 / 底边（where = "上" / "下"）的宽度 cm：左右两个端点的 x 差。"""
    left, right = side_points(ln, "left"), side_points(ln, "right")
    if where == "上":
        return right[0][0] - left[0][0]
    return right[-1][0] - left[-1][0]


def _monotonic_y(points):
    """折线的 y 是否严格递增（空 / 单点视为不合法）。"""
    return len(points) >= 2 and all(b[1] - a[1] > 1e-9 for a, b in zip(points, points[1:]))


def _station_ys(ln):
    """一条泳道要检查宽度的那些行：顶边、底边，以及左右折线的每个中间锚点（落在跨度内时）。"""
    left, right = side_points(ln, "left"), side_points(ln, "right")
    y0, y1 = min(left[0][1], right[0][1]), max(left[-1][1], right[-1][1])
    ys = {y0, y1}
    for pts in (left, right):
        for _x, y in pts[1:-1]:
            if y0 < y < y1:
                ys.add(y)
    return sorted(ys)


def validate(model, structural_only=False, check_mapping=True):
    """模型的不变式 → 错误列表；空 = 合法。structural_only 时跳过依赖 marker 泳道的检查。

    泳道由左右两条折线界定（锚点数可以不同，各自 y 严格递增）。检查顺序：
    两侧折线合法性（≥2 锚点、y 递增）→ 顶 / 底边宽度 → 整条在胶面外 → 各锚点行上的最小宽度 →
    分隔线两两相交（最多列 5 对）→ 相邻泳道边界逐点连续（共用同一条分隔线）。
    矩形 / 梯形泳道的消息尽量与旧版一致（用户的报错记忆不变）。"""
    errs = []
    lanes = model["lanes"]
    if not lanes:
        errs.append("一条泳道都没有")
        return errs
    W = model["gel"]["width_cm"]
    for i, ln in enumerate(lanes, 1):
        try:
            left, right = side_points(ln, "left"), side_points(ln, "right")
        except WorkbenchError as e:
            errs.append("泳道 %d：%s" % (i, e))
            continue
        for name, pts in (("左", left), ("右", right)):
            if not _monotonic_y(pts):
                errs.append("泳道 %d 的%s边界折线 y 不是严格递增（%s）—— 锚点要自上而下排"
                            % (i, name, " → ".join("%.3f" % p[1] for p in pts)))
        try:
            w_top, w_bot = _quad_w(ln, "上"), _quad_w(ln, "下")
            ys = _station_ys(ln)
            widths = [(y, lane_bounds(ln, y)[1] - lane_bounds(ln, y)[0]) for y in ys]
        except WorkbenchError as e:
            errs.append("泳道 %d：%s" % (i, e))
            continue
        for where, w in (("上", w_top), ("下", w_bot)):
            if w < 0.02:
                errs.append("泳道 %d 的%s边几乎重合（%.3f cm）—— 删掉多出来的那条线" % (i, where, w))
        narrow = [(y, w) for y, w in widths if w < 0.02]
        if narrow and (w_top >= 0.02 and w_bot >= 0.02):   # 上下边够宽、中间窄：折线拐进去夹住了
            y, w = min(narrow, key=lambda p: p[1])
            errs.append("泳道 %d 在 y≈%.2f cm 处宽度只有 %.3f cm —— 两条边界折线靠太近了" % (i, y, w))
        xs = [p[0] for p in left + right]
        if max(xs) <= 0 or min(xs) >= W:
            errs.append("泳道 %d 整个在胶面外（x %.2f–%.2f cm）" % (i, min(xs), max(xs)))
    cross = _separator_crossings(lane_separators(model))
    for a, b, y in cross[:5]:
        if b == a + 1:
            errs.append("泳道 %d 的两条边线在胶面内相交（第 %d 与第 %d 条分隔线，y≈%.2f cm）—— "
                        "删掉多出来的那条线" % (a, a, b, y))
        else:
            errs.append("第 %d 与第 %d 条分隔线在胶面内相交（y≈%.2f cm）—— 它们框住的泳道交错了：拖直或删掉其中一条"
                        % (a, b, y))
    if len(cross) > 5:
        errs.append("分隔线相交的地方还有 %d 对，只列前 5 对" % (len(cross) - 5))
    for i in range(1, len(lanes)):
        a, b = lanes[i - 1], lanes[i]
        prev = side_points(a, "right")
        cur = side_points(b, "left")
        same = (len(prev) == len(cur)
                and all(abs(p[0] - q[0]) <= 1e-6 and abs(p[1] - q[1]) <= 1e-6 for p, q in zip(prev, cur)))
        if not same:
            errs.append("泳道 %d 与泳道 %d 的公共边界不一致：相邻泳道必须共用同一条分隔线"
                        "（上一道右边 %d 个锚点，这一道左边 %d 个）—— 删掉多余的那条线"
                        % (i, i + 1, len(prev), len(cur)))
    if check_mapping:                                  # 目标行映射（旧工程无字段 → 什么都不查）
        meta = model.get("meta") or {}
        if lane_mapping.has_mapping(meta):
            try:
                lane_mapping.mapping_of(meta)           # 字段在但坏（null / mode / K / 高度）：先点名
            except lane_mapping.LaneMappingError as e:
                errs.append(str(e))
            else:
                if not errs:                            # 泳道本身读不通时先报结构问题，不级联
                    errs += lane_mapping.problems(meta, lane_separators(model), W,
                                                  model["gel"]["height_cm"])
    if structural_only:
        return errs
    bands = model["bands"]
    # 0/1/2 条 band 线也能交付（低置信、样品 MW 无法估计）：标定条数不是结构性问题（ep-blz 验收）。
    for a, b in zip(bands, bands[1:]):
        if b["mw"] >= a["mw"]:
            errs.append("条带线 band %s（y=%.2f cm）在 band %s（y=%.2f cm）下面，但分子量不更小 —— "
                        "检查名字或位置" % (_fmt_mw(b["mw"]), b["y_cm"], _fmt_mw(a["mw"]), a["y_cm"]))
    # marker 泳道可以在 trimmed 里：不进 Figure，标定照样用（同 --marker-policy calibrate-only）
    # 无 marker 模式（meta.no_marker=True 且无 band 线）允许 marker_lane=None。
    ml = model.get("marker_lane")
    if ml is None:
        if not (model.get("meta") or {}).get("no_marker") or bands:
            errs.append("找不到 marker 泳道")
    elif not 1 <= ml <= len(lanes):
        errs.append("找不到 marker 泳道")
    return errs


# ---------------------------------------------------------------- 泳道名跟着泳道走

def match_lanes(prev_centres, new_centres, tol=None):
    """新泳道 → 旧泳道下标（0 起）或 None：**只按从左往右的序号**，不看位置、不设容差。

    用户的语义是「名字属于第几个格子」：第 i 条新泳道就是第 i 条旧泳道，多出来的（序号超出旧道数）
    → None（agent 去问名字）。所以拖线、调宽窄、把最外侧那条线拖到胶边（泳道中心挪半个孔距）都
    不动名字；删掉一条分隔线时，它右边那些格子的名字整体前移一格。
    `tol` 只为兼容旧调用保留，已不再使用。Issue #1 里「半个孔距被判成新道」的根因就是容差本身，
    这里把容差整个去掉。
    """
    prev = list(prev_centres)
    new = list(new_centres)
    return [i if i < len(prev) else None for i in range(len(new))]


def centres(model, y_cm=0.0, height_cm=None):
    """泳道中心 x（cm）列表：默认取**胶顶那一行**（y = 0），与旧版 `(left+right)/2` 逐位相同。

    y_cm 给出来时按该行的 L(y)..R(y) 取中点（梯形泳道的刻度 / 落位用）；height_cm 默认取模型的胶面高。"""
    H = height_cm
    if H is None and "gel" in model:
        H = model["gel"]["height_cm"]
    return [round(lane_centre_at(ln, y_cm, H), 4) for ln in model["lanes"]]


def lane_names_after(model, prev_centres, prev_names):
    """按 match_lanes 把旧名字搬到新泳道上；新出现的泳道 → None（agent 去问用户）。"""
    m = match_lanes(prev_centres, centres(model))
    return [prev_names[i] if i is not None and i < len(prev_names) else None for i in m]


def _fmt_mw(mw):
    return ("%g" % float(mw))
