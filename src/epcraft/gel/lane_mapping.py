#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""lane_mapping —— `ep-meta.lane_mapping`（目标行映射）的数据模型、校验、迁移与版本摘要。

新工程进入 `02 - Lanes` 时写入::

    "lane_mapping": {
        "mode": "target_rows",
        "anchor_count": K,                 # 文档级整数，首尾计入，K ≥ 2（新建默认 3）
        "target_y_cm": [y_1, …, y_K]       # 绝对目标高度，从源胶面左上角量起
    }

几何口径（spec `nonuniform-lane-rectification.md` §1/§3）：

    源：n+1 条共享分隔线，每条 K 个源锚点，自上而下编号 1…K；相邻泳道共用同一条线。
        左右两条源折线的锚点 y 可以不同（各按各的折线取点）。
    目标：K 条编号目标行 y_1 < … < y_K；第 j 片 = 锚点 j→j+1 之间的源四边形。
    输出：Y_top = y_1，Y_bot = y_K，图高 = max(1, round(Y_bot · px/cm))。

这个模块只管**数据**：读 / 写 / 校验 / 沿源折线重采样 / 版本摘要。不碰图像（像素映射在
`gel/warp.py`），不碰 CLI（`workflow/workbench.py` 负责参数与落盘）。

旧工程没有 `lane_mapping` 字段：`mapping_of()` 返回 None，调用方保持旧路径（左右源站点并集 +
线性目标高度、保留已有锚点数与旧结果）。**只有显式迁移**（`--rebuild-lane-anchors`）才写这个字段。
"""
import bisect
import hashlib
import json
import math

# ---------------------------------------------------------------- 常量

MODE = "target_rows"
SCHEME = "target_rows:v1"
#: 影响像素映射的几何规则代号；规则本身变了（不是数据变了）就要换这个串，摘要跟着换。
GEOMETRY_RULE = "shared_edge_quads_v1"
DEFAULT_ANCHOR_COUNT = 3
MIN_ANCHOR_COUNT = 2
#: 全体分隔线首 / 末锚点 y 中位数的跨度下限（cm）——比这更近就没有可映射的主体。
MIN_SPAN_CM = 0.05
#: 相邻分隔线之间任何一片的宽度下限（cm），与 Workbench 既有的窄道阈值一致。
MIN_SLICE_CM = 0.02
#: 输出网格的像素高上限（与常见 32 位图像库的单边上限一致），超过就整组拒绝。
_MAX_OUT_H = 2 ** 31 - 1
#: 胶面边界容差（cm）：覆盖 4 位小数舍入的最大半步 5e-5 cm（300 dpi 下约 0.012 px）。
#: 只用于「舍入造成的差一点点」——真正越出胶面（> 边界 + 本容差）依然报错拒绝。
BOUNDARY_TOL_CM = 1e-4


class LaneMappingError(ValueError):
    """`ep-meta.lane_mapping` 不合法 / 无法迁移。消息点名分隔线、锚点号或片号。"""


# ---------------------------------------------------------------- 小工具

def _is_num(value):
    """真数字（bool 不算），且有限。"""
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(float(value)))


def _num(value):
    """摘要用的确定性数值：负零统一成 0.0，其余照原样 float。"""
    v = float(value)
    return 0.0 if v == 0.0 else v


def _median(values):
    xs = sorted(float(v) for v in values)
    n = len(xs)
    if n == 0:
        raise LaneMappingError("没有分隔线，算不出目标首尾高度")
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2.0


def _raise_all(errs, head):
    if errs:
        raise LaneMappingError("%s（什么都没动）：\n- %s" % (head, "\n- ".join(errs)))


# ---------------------------------------------------------------- 读 / 建

def check_anchor_count(value, where="lane_mapping.anchor_count"):
    """K 必须是 ≥ 2 的整数（允许 JSON 里的 3.0 这种等价写法）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LaneMappingError("%s 必须是 ≥ %d 的整数（收到 %r）" % (where, MIN_ANCHOR_COUNT, value))
    if not math.isfinite(float(value)) or float(value) != int(value):
        raise LaneMappingError("%s 必须是 ≥ %d 的整数（收到 %r）" % (where, MIN_ANCHOR_COUNT, value))
    k = int(value)
    if k < MIN_ANCHOR_COUNT:
        raise LaneMappingError("%s 必须 ≥ %d（首尾计入，至少两条目标行；收到 %d）"
                               % (where, MIN_ANCHOR_COUNT, k))
    return k


def check_targets(values, anchor_count=None, where="lane_mapping.target_y_cm"):
    """K 个绝对目标高度：有限、y_1 ≥ 0、严格递增。返回 float 列表。"""
    if not isinstance(values, (list, tuple)):
        raise LaneMappingError("%s 要是按行编号排列的绝对高度数组（收到 %r）" % (where, values))
    rows = list(values)
    if anchor_count is not None:
        k = check_anchor_count(anchor_count)
        if len(rows) != k:
            raise LaneMappingError("%s 要 %d 个高度（lane_mapping.anchor_count = %d），收到 %d 个"
                                   % (where, k, k, len(rows)))
    elif len(rows) < MIN_ANCHOR_COUNT:
        raise LaneMappingError("%s 至少要 %d 个高度（收到 %d 个）" % (where, MIN_ANCHOR_COUNT, len(rows)))
    out = []
    for j, v in enumerate(rows, 1):
        if not _is_num(v):
            raise LaneMappingError("%s 的第 %d 个目标高度不是有限数字（%r）" % (where, j, v))
        out.append(float(v))
    if out[0] < 0:
        raise LaneMappingError("%s 的第 1 个目标高度 y1 = %.6f cm 不能为负（目标高度从源胶面顶边量起）"
                               % (where, out[0]))
    for j in range(len(out) - 1):
        if not out[j] < out[j + 1]:
            raise LaneMappingError("%s 必须严格递增（第 %d→%d 个高度：%.6f → %.6f cm）"
                                   % (where, j + 1, j + 2, out[j], out[j + 1]))
    return out


def has_mapping(meta):
    """ep-meta 里**存在** `lane_mapping` 键 → True（即使值是 null）。"""
    return bool(meta) and "lane_mapping" in meta


def mapping_of(meta):
    """ep-meta → 规范化的 lane_mapping dict；旧工程（没有字段）→ None；有字段但坏 → 报错。

    “字段不存在”是旧工程；“字段存在但为 null / 不是对象 / mode 不认识”是数据损坏——两种
    情况必须分开（spec §1：字段存在但模式不认识或数据损坏时点名报错，不能悄悄当旧工程）。
    """
    if not has_mapping(meta):
        return None
    raw = meta["lane_mapping"]
    if raw is None:
        raise LaneMappingError(
            "ep-meta.lane_mapping 存在但是 null（字段在、数据没了）——旧工程请删掉这个键；"
            "新模式要写 {\"mode\": \"%s\", \"anchor_count\": K, \"target_y_cm\": [...]}" % MODE)
    if not isinstance(raw, dict):
        raise LaneMappingError("ep-meta.lane_mapping 不是对象（收到 %r）" % (raw,))
    mode = raw.get("mode")
    if mode != MODE:
        raise LaneMappingError("ep-meta.lane_mapping.mode = %r 不认识（只支持 %r）"
                               % (mode, MODE))
    k = check_anchor_count(raw.get("anchor_count"), "ep-meta.lane_mapping.anchor_count")
    rows = check_targets(raw.get("target_y_cm"), k, "ep-meta.lane_mapping.target_y_cm")
    out = dict(raw)
    out.update(mode=MODE, anchor_count=k, target_y_cm=rows)
    return out


def check_mapping(mapping):
    """一个独立的 lane_mapping dict → 规范化；坏就报错（不读 ep-meta）。"""
    return mapping_of({"lane_mapping": mapping})


def new_mapping(anchor_count=DEFAULT_ANCHOR_COUNT, target_y_cm=None):
    """建一个校验通过的 lane_mapping dict（`target_y_cm` 给 K 个高度）。"""
    k = check_anchor_count(anchor_count)
    rows = check_targets(target_y_cm, k)
    return {"mode": MODE, "anchor_count": k, "target_y_cm": rows}


def build_mapping(seps, anchor_count=None, target_y_cm=None):
    """按分隔线建映射：不给目标高度就按全体首 / 末锚点 y 的中位数等距起种子。"""
    k = DEFAULT_ANCHOR_COUNT if anchor_count is None else check_anchor_count(anchor_count)
    rows = seed_target_heights(seps, k) if target_y_cm is None else check_targets(target_y_cm, k)
    return new_mapping(k, rows)


# ---------------------------------------------------------------- 目标高度种子

def seed_target_heights(seps, anchor_count):
    """全体分隔线首锚点 y 的中位数 / 末锚点 y 的中位数为首尾，中间等距 → K 个目标高度。"""
    k = check_anchor_count(anchor_count)
    if not seps:
        raise LaneMappingError("没有分隔线，建不了目标行")
    tops, bots = [], []
    for i, sep in enumerate(seps, 1):
        if len(sep) < 2:
            raise LaneMappingError("第 %d 条分隔线只有 %d 个锚点 —— 至少要两个" % (i, len(sep)))
        if not _is_num(sep[0][1]) or not _is_num(sep[-1][1]):
            raise LaneMappingError("第 %d 条分隔线的首 / 末锚点 y 不是有限数字" % (i,))
        tops.append(sep[0][1])
        bots.append(sep[-1][1])
    y0, y1 = _median(tops), _median(bots)
    if y1 - y0 < MIN_SPAN_CM:
        raise LaneMappingError(
            "全体分隔线的首锚点 y 中位数 %.6f cm 与末锚点 y 中位数 %.6f cm 跨度不足 %.2f cm "
            "—— 没法建立目标行" % (y0, y1, MIN_SPAN_CM))
    return [y0 + (y1 - y0) * j / float(k - 1) for j in range(k)]


# ---------------------------------------------------------------- 源折线：重采样

def _check_points(points, what):
    if not isinstance(points, (list, tuple)) or len(points) < 2:
        raise LaneMappingError("%s 至少要有两个锚点（收到 %r）" % (what, points))
    pts = []
    for j, pt in enumerate(points, 1):
        if not isinstance(pt, (list, tuple)) or len(pt) != 2 or not _is_num(pt[0]) or not _is_num(pt[1]):
            raise LaneMappingError("%s的第 %d 个锚点坐标不是有限数（%r）" % (what, j, pt))
        pts.append((float(pt[0]), float(pt[1])))
    for j in range(len(pts) - 1):
        if not pts[j][1] < pts[j + 1][1]:
            raise LaneMappingError("%s的源 y 没有严格递增（第 %d→%d 个锚点：%.6f → %.6f）"
                                   % (what, j + 1, j + 2, pts[j][1], pts[j + 1][1]))
    return pts


def _x_at(points, y):
    """折线在 y 处的 x（分段线性；y 在首末锚点之间）。"""
    ys = [p[1] for p in points]
    i = bisect.bisect_right(ys, y) - 1
    i = min(max(i, 0), len(ys) - 2)
    y0, y1 = ys[i], ys[i + 1]
    f = (y - y0) / (y1 - y0)
    return points[i][0] + f * (points[i + 1][0] - points[i][0])


def resample_separator(points, anchor_count, what="分隔线"):
    """沿一条源折线按**源 y 等距**重采样成 K 个锚点；首末锚点原样保留（x、y 都不动）。"""
    k = check_anchor_count(anchor_count)
    pts = _check_points(points, what)
    if len(pts) == 1:
        raise LaneMappingError("%s只有一个锚点" % what)
    y0, y1 = pts[0][1], pts[-1][1]
    out = [pts[0]]
    for j in range(1, k - 1):
        y = y0 + (y1 - y0) * j / float(k - 1)
        out.append((_x_at(pts, y), y))
    out.append(pts[-1])
    return out


def _clamp_boundary(value, upper, tol=BOUNDARY_TOL_CM):
    """把舍入造成的「差一点点出界」贴回边界：[-tol, 0) → 0，(upper, upper+tol] → upper。

    真正越界（< -tol 或 > upper+tol）原样返回，交给 `check_source` 点名报错——钳位只能
    修 4 位小数舍入，不能掩盖用户把锚点拖出胶面的真实错误。
    """
    if -tol <= value < 0.0:
        return 0.0
    if upper is not None and upper < value <= upper + tol:
        return float(upper)
    return value


def _x_at_clamped(points, y, width_cm=None):
    """折线在 y 处的 x；给 `width_cm` 时把首 / 末段外推结果钳位到 `[0, W]`。

    `_x_at` 本身在 `[y_0, y_{K-1}]` 内分段线性插值，区间外沿首 / 末段直线外推；
    外推可能把 x 推到胶面外，所以插入 / 贴合新锚点时要钳位（只钳 x，y 由调用方钳）。
    """
    x = _x_at(points, y)
    if _is_num(width_cm):
        w = float(width_cm)
        if x < 0.0:
            x = 0.0
        elif x > w:
            x = w
    return x


def resample_separators(seps, anchor_count, *, width_cm=None, height_cm=None):
    """n+1 条分隔线一起重采样到 K 个源锚点（逐条保留自己的首末点）。

    给了 `width_cm` / `height_cm` 时，把落在 `[-BOUNDARY_TOL_CM, 0)` / `(W, W+容差]`
    （`y` 同理 `(H, H+容差]`）的坐标贴齐到 `0` / `W` / `H`——导入 / 落盘锚点按 4 位小数
    舍入后可能比胶面宽高多出不到 `5e-5 cm`，贴齐后严格落在 `[0, W] × [0, H]` 内，
    不再触发「出了胶面」的假阳性；真正越界的值不动，仍由校验拒绝。
    """
    k = check_anchor_count(anchor_count)
    w = float(width_cm) if _is_num(width_cm) else None
    h = float(height_cm) if _is_num(height_cm) else None
    out = [resample_separator(sep, k, "第 %d 条分隔线" % i)
           for i, sep in enumerate(seps, 1)]
    if w is None and h is None:
        return out
    return [[(_clamp_boundary(x, w), _clamp_boundary(y, h)) for x, y in sep] for sep in out]


# ---------------------------------------------------------------- 局部贴合 / 插入锚点

def _check_target_ordinals(targets, anchor_count):
    """1 起的目标行序号集合：去重、保持首次出现顺序；越界整组拒绝。"""
    k = check_anchor_count(anchor_count)
    if isinstance(targets, (str, bytes)):
        raise LaneMappingError("目标行序号要是整数序列（收到 %r）" % (targets,))
    try:
        raw = list(targets)
    except TypeError:
        raise LaneMappingError("目标行序号要是整数序列（收到 %r）" % (targets,)) from None
    if not raw:
        raise LaneMappingError("至少要选一个目标行（有效 1..%d）" % k)
    out = []
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not math.isfinite(float(value)) or float(value) != int(value):
            raise LaneMappingError("目标行序号 %r 不是 1..%d 的整数" % (value, k))
        j = int(value)
        if not 1 <= j <= k:
            raise LaneMappingError("目标行序号 %d 不在 1..%d" % (j, k))
        if j not in out:
            out.append(j)
    return tuple(out)


def _check_separator_count(seps, anchor_count):
    """每条分隔线都必须有 K 个锚点，且自身 y 严格递增；返回规范化的点列。"""
    k = check_anchor_count(anchor_count)
    if not isinstance(seps, (list, tuple)) or not seps:
        raise LaneMappingError("至少要有一条分隔线（收到 %r）" % (seps,))
    out = []
    for i, sep in enumerate(seps, 1):
        pts = _check_points(sep, "第 %d 条分隔线" % i)
        if len(pts) != k:
            raise LaneMappingError("第 %d 条分隔线有 %d 个锚点，目标行有 %d 个（要一一对应）"
                                   % (i, len(pts), k))
        out.append(pts)
    return out


def snap_separators_to_targets(seps, target_y_cm, targets, *,
                               width_cm=None, height_cm=None):
    """只把 `targets` 里列出的第 j 个源锚点贴到目标行 y_j，其余锚点原样不动。

    对每条分隔线**始终沿修改前的原折线**插值（同一调用里多处贴合互不影响）：
    目标高度先按 `BOUNDARY_TOL_CM` 对胶底 `H` 贴边，再沿原折线求 x（区间外沿
    首 / 末段外推并钳位到 `[0, W]`）。返回的折线可能因贴边而 y 不再严格递增，
    由调用方 `check_source` / `_validate_seps` 一次性点名报告。
    """
    if not isinstance(target_y_cm, (list, tuple)):
        raise LaneMappingError("目标行要是按编号排列的绝对高度数组（收到 %r）" % (target_y_cm,))
    k = len(target_y_cm)
    k = check_anchor_count(k)
    rows = check_targets(target_y_cm, k, "目标行")
    ordinals = _check_target_ordinals(targets, k)
    pts_list = _check_separator_count(seps, k)
    w = float(width_cm) if _is_num(width_cm) else None
    h = float(height_cm) if _is_num(height_cm) else None
    out = []
    for pts in pts_list:
        line = list(pts)
        for j in ordinals:                                   # 始终对原 pts 插值
            y = _clamp_boundary(float(rows[j - 1]), h) if h is not None else float(rows[j - 1])
            line[j - 1] = (_x_at_clamped(pts, y, w), y)
        out.append(line)
    return out


def insert_targets_into_separators(seps, base_rows_cm, new_ys_cm, *,
                                   width_cm=None, height_cm=None):
    """在不改动任何已有源锚点的前提下，按新增目标高度插入新锚点。

    返回 `(new_seps, next_rows)`：`next_rows` 是 `base_rows_cm` 与 `new_ys_cm` 合并
    升序后的长度 `K + M` 目标行元组；每条新折线里，原 `K` 个锚点按原序号逐位照抄
    （坐标一个 bit 都不动），新增高度沿原折线插值 / 外推（x 钳位 `[0, W]`）。
    新增 y 与现有目标行重复、或合并后不严格递增 → `check_targets` 整组拒绝。
    """
    if not isinstance(base_rows_cm, (list, tuple)):
        raise LaneMappingError("当前目标行要是按编号排列的绝对高度数组（收到 %r）" % (base_rows_cm,))
    k = check_anchor_count(len(base_rows_cm))
    base_rows = check_targets(base_rows_cm, k, "当前目标行")
    if isinstance(new_ys_cm, (str, bytes)):
        raise LaneMappingError("新增目标高度要是数字序列（收到 %r）" % (new_ys_cm,))
    try:
        raw_new = list(new_ys_cm)
    except TypeError:
        raise LaneMappingError("新增目标高度要是数字序列（收到 %r）" % (new_ys_cm,)) from None
    if not raw_new:
        raise LaneMappingError("至少要给一个新增目标高度（--y）")
    w = float(width_cm) if _is_num(width_cm) else None
    h = float(height_cm) if _is_num(height_cm) else None
    new_ys = []
    for i, value in enumerate(raw_new, 1):
        if not _is_num(value):
            raise LaneMappingError("第 %d 个新增目标高度不是有限数字（%r）" % (i, value))
        y = float(value)
        if h is not None:
            y = _clamp_boundary(y, h)
        new_ys.append(y)
    pts_list = _check_separator_count(seps, k)
    merged = ([(y, False, idx) for idx, y in enumerate(base_rows)]
              + [(y, True, None) for y in new_ys])
    merged.sort(key=lambda item: item[0])
    next_rows = [item[0] for item in merged]
    check_targets(next_rows, k + len(new_ys), "新增后的目标行")
    out = []
    for pts in pts_list:
        line = []
        for y, is_new, idx in merged:
            if is_new:
                line.append((_x_at_clamped(pts, y, w), y))
            else:
                line.append(pts[idx])                        # 原锚点逐位照抄，绝不算 x
        out.append(line)
    return out, tuple(next_rows)


# ---------------------------------------------------------------- 校验：源 / 片 / 目标网格

def _source_errors(seps, anchor_count, gel_width_cm=None, gel_height_cm=None):
    k = check_anchor_count(anchor_count)
    w = float(gel_width_cm) if _is_num(gel_width_cm) else None
    h = float(gel_height_cm) if _is_num(gel_height_cm) else None
    errs = []
    for i, sep in enumerate(seps, 1):
        if not isinstance(sep, (list, tuple)) or len(sep) != k:
            errs.append("第 %d 条分隔线有 %s 个源锚点，lane_mapping.anchor_count = %d"
                        "（每条要正好 %d 个：自上而下 1…%d）"
                        % (i, len(sep) if isinstance(sep, (list, tuple)) else "非数组", k, k, k))
            continue
        coords = []
        for j, pt in enumerate(sep, 1):
            if not isinstance(pt, (list, tuple)) or len(pt) != 2 or not _is_num(pt[0]) or not _is_num(pt[1]):
                errs.append("第 %d 条分隔线的第 %d 个锚点坐标不是有限数（%r）" % (i, j, pt))
                coords.append(None)
            else:
                coords.append((float(pt[0]), float(pt[1])))
        for j in range(len(coords) - 1):
            a, b = coords[j], coords[j + 1]
            if a is None or b is None:
                continue
            if not b[1] > a[1]:
                errs.append("第 %d 条分隔线的源 y 没有严格递增（第 %d→%d 个锚点：%.6f → %.6f cm）"
                            % (i, j + 1, j + 2, a[1], b[1]))
        for j, pt in enumerate(coords, 1):
            if pt is None:
                continue
            if w is not None and not (-BOUNDARY_TOL_CM <= pt[0] <= w + BOUNDARY_TOL_CM):
                errs.append("第 %d 条分隔线的第 %d 个锚点 x = %.4f cm 出了胶面（0–%.3f cm）"
                            % (i, j, pt[0], w))
            if h is not None and not (-BOUNDARY_TOL_CM <= pt[1] <= h + BOUNDARY_TOL_CM):
                errs.append("第 %d 条分隔线的第 %d 个锚点 y = %.4f cm 出了胶面（0–%.3f cm）"
                            % (i, j, pt[1], h))
    return errs


def _slice_errors(seps, anchor_count, min_cm=MIN_SLICE_CM):
    k = check_anchor_count(anchor_count)
    errs = []
    for i in range(len(seps) - 1):
        left, right = seps[i], seps[i + 1]
        if not isinstance(left, (list, tuple)) or not isinstance(right, (list, tuple)):
            continue
        if len(left) != k or len(right) != k:
            continue                                   # 锚点数已经单独报过
        for j in range(k):
            try:
                xl, y = float(left[j][0]), float(left[j][1])
                if right[0][1] <= y <= right[-1][1]:
                    xr = _x_at([(float(p[0]), float(p[1])) for p in right], y)
                else:
                    xr = float(right[j][0])
            except (TypeError, ValueError, IndexError, ZeroDivisionError):
                continue
            if xr - xl < min_cm:
                errs.append("第 %d 与 %d 条分隔线之间的第 %d 片源宽只有 %.4f cm（< %.2f cm）"
                            % (i + 1, i + 2, j + 1, xr - xl, min_cm))
    return errs


def _quad_errors(seps, anchor_count):
    """每一片 (L_j, R_j, R_{j+1}, L_{j+1}) 的投影矩阵是否有效（自交 / 塌陷 / 折叠）。

    一层：四条有向边的相邻叉积必须同号且非零（凸 + 定向一致）。warp._quad_matrix 在
    |det| < 1e-12 时会退回仿射，三点共线 / 凹四边形也可能拿到正的仿射 det，所以不能只靠它。
    二层：再用 warp._quad_matrix 校同一套 w > 0 且 det > 0 的投影有效性（射线折叠 / 退化）。
    分隔线相交由调用方用 Workbench 的 `_separator_crossings` 检查（见 figure.workbench.validate）。
    """
    from . import warp
    k = check_anchor_count(anchor_count)
    errs = []
    for i in range(len(seps) - 1):
        left, right = seps[i], seps[i + 1]
        if not isinstance(left, (list, tuple)) or not isinstance(right, (list, tuple)):
            continue
        if len(left) != k or len(right) != k:
            continue                                   # 锚点数已经单独报过
        for j in range(k - 1):
            where = "第 %d 与 %d 条分隔线之间泳道的第 %d 片" % (i + 1, i + 2, j + 1)
            quad = [(float(left[j][0]), float(left[j][1])),
                    (float(right[j][0]), float(right[j][1])),
                    (float(right[j + 1][0]), float(right[j + 1][1])),
                    (float(left[j + 1][0]), float(left[j + 1][1]))]
            crosses = []
            for q in range(4):
                x0, y0 = quad[q]
                x1, y1 = quad[(q + 1) % 4]
                x2, y2 = quad[(q + 2) % 4]
                crosses.append((x1 - x0) * (y2 - y1) - (y1 - y0) * (x2 - x1))
            if not (all(c > 0 for c in crosses) or all(c < 0 for c in crosses)):
                errs.append("%s的源四边形不凸或自交（四点相邻叉积不同号）；"
                            "分隔线被拖成折返或三点共线，整组拒绝" % where)
                continue
            try:
                warp._quad_matrix(quad, where)
            except (TypeError, ValueError, IndexError, ZeroDivisionError, RuntimeError) as e:
                errs.append(str(e))
    return errs


def _source_problems(seps, anchor_count, gel_width_cm=None, gel_height_cm=None):
    """源锚点校验的全部问题（只算一遍；check_source / problems 共用）。"""
    return (_source_errors(seps, anchor_count, gel_width_cm, gel_height_cm)
            + _slice_errors(seps, anchor_count)
            + _quad_errors(seps, anchor_count))


def check_source(seps, anchor_count, gel_width_cm=None, gel_height_cm=None):
    """源锚点数 / 有限坐标 / y 严格递增 / 在胶面内 / 切片不退化 / 四边形不折叠。整组拒绝。"""
    errs = _source_problems(seps, anchor_count, gel_width_cm, gel_height_cm)
    _raise_all(errs, "分隔线的源锚点有 %d 处要改" % len(errs))


def check_anchor_capacity(seps, anchor_count, px_per_cm):
    """K 片必须装得进输出网格：K−1 片 > 输出行数就是物理上不可能，先拒绝（不做无上限的 K 上限）。

    每条分隔线 K 个锚点、主体 K−1 片、每片至少占一行；输出行数 = max(1, round(Y_bot·px/cm))。
    在**分配** K 个重采样点之前就查，避免一个荒唐的 `--anchor-count` 把数组撑爆。
    """
    k = check_anchor_count(anchor_count)
    if not _is_num(px_per_cm) or float(px_per_cm) <= 0:
        raise LaneMappingError("px_per_cm 必须是正的有限数字（收到 %r）" % (px_per_cm,))
    ys = [float(p[-1][1]) for p in seps
          if isinstance(p, (list, tuple)) and p and _is_num(p[-1][1])]
    if len(ys) != len(seps) or not ys:
        return                                         # 源点本身坏了：交给 check_source 点名
    y_bot = _median(ys)
    if y_bot <= 0:
        return
    out_h = max(1, int(round(y_bot * float(px_per_cm))))
    if k - 1 > out_h:
        raise LaneMappingError(
            "K = %d 需要至少 K−1 = %d 个输出行，但目标底边 %.4f cm × %.4f px/cm 只有 %d 行 —— "
            "减小 --anchor-count 或提高输出分辨率" % (k, k - 1, y_bot, float(px_per_cm), out_h))


def _out_height(target_y_cm, out_px_per_cm, out_height_px=None, where="输出网格"):
    """输出高 = max(1, round(Y_bot·nominal px/cm))；给定了就核对整数 / 范围 / 与公式一致。"""
    span_px = float(target_y_cm[-1]) * float(out_px_per_cm)
    if not math.isfinite(span_px):
        raise LaneMappingError(
            "%s：目标底边 %.6f cm × %.6f px/cm 溢出，算不出输出高度"
            % (where, target_y_cm[-1], out_px_per_cm))
    derived = max(1, int(round(span_px)))
    if derived > _MAX_OUT_H:
        raise LaneMappingError("%s：输出高度 %d px 超出可渲染上限 %d px（目标高度或分辨率太大）"
                               % (where, derived, _MAX_OUT_H))
    if out_height_px is None:
        return derived
    value = out_height_px
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(float(value)) or float(value) != int(value)
            or value < 1 or value > _MAX_OUT_H):
        raise LaneMappingError("%s：输出高度必须是 1…%d 的整数 px（收到 %r）"
                               % (where, _MAX_OUT_H, out_height_px))
    out_h = int(value)
    if out_h != derived:
        raise LaneMappingError(
            "%s：输出高 %d px 与 max(1, round(Y_bot·px/cm)) = max(1, round(%.6f·%.6f)) = %d px 不符"
            % (where, out_h, target_y_cm[-1], out_px_per_cm, derived))
    return out_h


def check_output_grid(target_y_cm, px_per_cm, out_height_px=None):
    """目标行在**实际**输出网格上能否每片至少分到一行；→ (out_h_px, 实际 ppc_y)。

    输出高先按 nominal `max(1, round(Y_bot·px/cm))` 定（spec §3.1）；真正渲染 / 算剖面用的是
    占据 `[0, Y_bot]` 的实际比例 `ppc_y = out_h / Y_bot`，所以行中心按 (r + 0.5)/ppc_y 判，
    最后一行中心一定落在 Y_bot 内（与 .4 的渲染 / Jacobian 同一套网格）。

    不做 O(高度) 的枚举：每片只在 `y_j·ppc_y − 0.5` 附近取 ±2 个整数候选行。判定用渲染器
    逐字的 `y_j <= (r + 0.5)/ppc_y < y_{j+1}` —— 不能先乘 ppc_y 再比，两条式子的浮点舍入
    不同，边界上会误拒（行中心恰好贴着 y_j·ppc_y−0.5 的整数时）。
    """
    rows = check_targets(target_y_cm)
    if not _is_num(px_per_cm) or float(px_per_cm) <= 0:
        raise LaneMappingError("px_per_cm 必须是正的有限数字（收到 %r）" % (px_per_cm,))
    nominal = float(px_per_cm)
    out_h = _out_height(rows, nominal, out_height_px)
    ppc_y = out_h / rows[-1]                            # 实际物理比例：像素中心全部落在 [0, Y_bot]
    for j in range(len(rows) - 1):
        y0, y1 = rows[j], rows[j + 1]
        a = y0 * ppc_y - 0.5
        b = y1 * ppc_y - 0.5
        if not math.isfinite(a) or not math.isfinite(b):
            raise LaneMappingError(
                "第 %d 片目标区间 [%.6f, %.6f) cm 的行号计算溢出（实际 %.6f px/cm）"
                % (j + 1, y0, y1, ppc_y))
        r0 = int(math.floor(a))
        ok = any(0 <= r < out_h and y0 <= (r + 0.5) / ppc_y < y1
                 for r in (r0 - 1, r0, r0 + 1, r0 + 2))
        if not ok:
            raise LaneMappingError(
                "第 %d 片目标区间 [%.6f, %.6f) cm 在 %d px 输出（实际 %.6f px/cm = %.6f px / "
                "%.6f cm）里没有完整分配一行 —— 相邻目标高度太近，整组目标高度被拒绝"
                % (j + 1, y0, y1, out_h, ppc_y, out_h, rows[-1]))
    return out_h, ppc_y


def problems(meta, seps, gel_width_cm=None, gel_height_cm=None, px_per_cm=None,
             out_height_px=None):
    """→ 这个工程的 lane_mapping + 分隔线所有问题；旧工程（没有字段）→ []。

    字段存在但为 null / mode 不认识 / 数据损坏 → 一条点名错误（不能当旧工程放过）。
    `px_per_cm` 是**名义**输出分辨率（`round(Y_bot·px_per_cm)` 定图高）；给了 `out_height_px`
    就用它与实际 `ppc_y = out_height_px / Y_bot` 校验网格（.4 的真实输出尺寸）。
    """
    if not has_mapping(meta):
        return []
    try:
        mapping = mapping_of(meta)
    except LaneMappingError as e:
        return [str(e)]
    errs = _source_problems(seps, mapping["anchor_count"], gel_width_cm, gel_height_cm)
    if px_per_cm is not None:
        try:
            check_output_grid(mapping["target_y_cm"], px_per_cm, out_height_px)
        except LaneMappingError as e:
            errs.append(str(e))
    return errs


def validate(meta, seps, gel_width_cm=None, gel_height_cm=None, px_per_cm=None,
             out_height_px=None):
    """校验通过 → 规范化 mapping（旧工程 None）；有问题 → LaneMappingError 列全部问题。"""
    errs = problems(meta, seps, gel_width_cm, gel_height_cm, px_per_cm, out_height_px)
    if errs:
        raise LaneMappingError("ep-meta.lane_mapping 有 %d 处要改（什么都没动）：\n- %s"
                               % (len(errs), "\n- ".join(errs)))
    return mapping_of(meta)


# ---------------------------------------------------------------- 目标行 ↔ 片

def target_intervals(mapping):
    """→ [(y_1, y_2), …, (y_{K-1}, y_K)]（K−1 个目标区间）。"""
    m = check_mapping(mapping)
    rows = m["target_y_cm"]
    return [(rows[j], rows[j + 1]) for j in range(len(rows) - 1)]


def row_quads(seps):
    """相邻两条分隔线 → 每条泳道 K−1 片源四边形的四角顺序 (L_j, R_j, R_{j+1}, L_{j+1})。"""
    k = len(seps[0]) if seps else 0
    out = []
    for left, right in zip(seps, seps[1:]):
        if len(left) != k or len(right) != k:
            raise LaneMappingError("相邻两条分隔线的源锚点数不一致（%d / %d）—— 没法按编号配对"
                                   % (len(left), len(right)))
        out.append([(left[j], right[j], right[j + 1], left[j + 1]) for j in range(k - 1)])
    return out


# ---------------------------------------------------------------- 版本摘要

def mapping_version(mapping, separators, *, photo_sha1, gel_width_cm, gel_height_cm,
                    out_w_px, out_h_px, out_px_per_cm):
    """`target_rows:v1:<sha256>`：源图标识 + 物理尺寸 + 按编号排的源坐标 + K + 目标高度 + 输出网格。

    确定性数值编码（负数零统一、JSON 键排序、不允许 NaN），**不**用显示文字或四舍五入值。

    `photo_sha1` 是**烘进 `02 - Lanes` 的胶面 PNG 的内容标识**——调用方传
    `vc.file.blob_key(胶面 PNG 字节)`（与 `ep-meta.transform.blob_key` 同一套），不是画布节点
    的 `kind.key`（原生 VC 工程的节点键可能和字节摘要不同）。源图拍完、裁剪后、拉直前，
    以这张 baked PNG 为准。
    """
    m = check_mapping(mapping)
    k = m["anchor_count"]
    check_source(separators, k)
    if not isinstance(photo_sha1, str) or not photo_sha1:
        raise LaneMappingError("mapping_version 需要源胶面 PNG 的内容标识 photo_sha1"
                               "（vc.file.blob_key(烘进 02 的胶面 PNG 字节)，不是节点 kind.key）")
    for name, value in (("gel_width_cm", gel_width_cm), ("gel_height_cm", gel_height_cm),
                        ("out_px_per_cm", out_px_per_cm)):
        if not _is_num(value) or float(value) <= 0:
            raise LaneMappingError("mapping_version 的 %s 必须是正的有限数字（收到 %r）"
                                   % (name, value))
    for name, value in (("out_w_px", out_w_px), ("out_h_px", out_h_px)):
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(float(value)) or float(value) != int(value)
                or value < 1 or value > _MAX_OUT_H):
            raise LaneMappingError("mapping_version 的 %s 必须是 1…%d 的整数 px（收到 %r）"
                                   % (name, _MAX_OUT_H, value))
    ppc = float(out_px_per_cm)
    out_h = _out_height(m["target_y_cm"], ppc, int(out_h_px), "mapping_version 输出网格")
    check_output_grid(m["target_y_cm"], ppc, out_h)
    payload = {
        "geometry": GEOMETRY_RULE,
        "source": {"sha1": photo_sha1,
                   "width_cm": _num(gel_width_cm), "height_cm": _num(gel_height_cm)},
        "anchor_count": int(k),
        "separators": [[[_num(x), _num(y)] for x, y in sep] for sep in separators],
        "target_y_cm": [_num(v) for v in m["target_y_cm"]],
        "grid": {"width_px": int(out_w_px), "height_px": int(out_h_px),
                 "px_per_cm": _num(out_px_per_cm)},
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False)
    return "%s:%s" % (SCHEME, hashlib.sha256(blob.encode("utf-8")).hexdigest())


# ---------------------------------------------------------------- CLI 批量值

def parse_target_heights(text):
    """`--target-heights-cm 1.2,3.0,4.8` → [1.2, 3.0, 4.8]（形状 / 排序由 check_targets 校验）。"""
    if text is None:
        return None
    raw = str(text)
    for sep_ in ("，", "、"):
        raw = raw.replace(sep_, ",")
    parts = [p.strip() for p in raw.split(",")]
    if not parts or any(not p for p in parts):
        raise LaneMappingError("--target-heights-cm 要写成逗号分隔的 K 个高度（收到 %r）" % raw)
    rows = []
    for j, part in enumerate(parts, 1):
        try:
            v = float(part)
        except ValueError:
            raise LaneMappingError("--target-heights-cm 的第 %d 个高度不是数字：%r"
                                   % (j, part)) from None
        if not math.isfinite(v):
            raise LaneMappingError("--target-heights-cm 的第 %d 个高度不是有限数字：%r" % (j, part))
        rows.append(v)
    return rows


def parse_target_ordinals(spec, anchor_count):
    """`--targets 2-4,6` → `(2, 3, 4, 6)`：1 起序号 / 闭区间，去重升序。

    空串、非整数、`a > b`、`< 1`、`> K` 一律整组拒绝，消息点名有效范围 `1..K`。
    """
    k = check_anchor_count(anchor_count)
    if spec is None:
        raise LaneMappingError("--targets 必填：1 起的目标行序号，可写 2、2,4 或 2-4,6（有效 1..%d）"
                               % k)
    raw = str(spec)
    for sep_ in ("，", "、"):
        raw = raw.replace(sep_, ",")
    if not raw.strip():
        raise LaneMappingError("--targets 不能为空：要写 1 起的目标行序号，"
                               "如 2、2,4 或 2-4,6（有效 1..%d）" % k)
    parts = [part.strip() for part in raw.split(",")]
    out = set()
    for idx, part in enumerate(parts, 1):
        if not part:
            raise LaneMappingError("--targets 的第 %d 段是空的（收到 %r）：要写逗号分隔的序号或 "
                                   "a-b 闭区间（有效 1..%d）" % (idx, raw, k))
        bits = part.split("-")
        if len(bits) > 2:
            raise LaneMappingError("--targets 的第 %d 段 %r 不是整数或 a-b 闭区间"
                                   "（有效 1..%d）" % (idx, part, k))
        try:
            lo = int(bits[0])
            hi = int(bits[1]) if len(bits) == 2 else lo
        except ValueError:
            raise LaneMappingError("--targets 的第 %d 段 %r 不是整数或 a-b 闭区间"
                                   "（有效 1..%d）" % (idx, part, k)) from None
        for value in (lo, hi):
            if value < 1 or value > k:
                raise LaneMappingError("--targets 的 %r 里的 %d 不在 1..%d"
                                       % (part, value, k))
        if lo > hi:
            raise LaneMappingError("--targets 的第 %d 段 %r 起点 %d 大于终点 %d（有效 1..%d）"
                                   % (idx, part, lo, hi, k))
        out.update(range(lo, hi + 1))
    return tuple(sorted(out))


def parse_new_target_heights(values):
    """`--y`（可重复 / 逗号分隔）→ 去重前的有限非负高度元组。

    `values` 可以是字符串，也可以是字符串序列（`["1.85", "2.4,3.1"]`）。空串、
    空 token、非数字、NaN / Inf、负值一律 `LaneMappingError`。
    """
    if values is None:
        raise LaneMappingError("--y 至少要给一个非负高度（如 1.85 或 1.85,3.40）")
    if isinstance(values, str):
        items = [values]
    elif isinstance(values, (list, tuple)):
        items = list(values)
    else:
        raise LaneMappingError("--y 要写成字符串或字符串序列（收到 %r）" % (values,))
    if not items:
        raise LaneMappingError("--y 至少要给一个非负高度（如 1.85 或 1.85,3.40）")
    out = []
    for i, item in enumerate(items, 1):
        if isinstance(item, str):
            raw = item
            for sep_ in ("，", "、"):
                raw = raw.replace(sep_, ",")
            tokens = raw.split(",")
            for token in tokens:
                part = token.strip()
                if not part:
                    raise LaneMappingError("--y 的第 %d 个参数里有空值（收到 %r）" % (i, item))
                try:
                    v = float(part)
                except ValueError:
                    raise LaneMappingError("--y 的第 %d 个参数里的 %r 不是数字"
                                           % (i, part)) from None
                if not math.isfinite(v):
                    raise LaneMappingError("--y 的第 %d 个参数里的 %r 不是有限数字"
                                           % (i, part))
                if v < 0.0:
                    raise LaneMappingError("--y 的第 %d 个参数里的 %r 不能为负"
                                           % (i, part))
                out.append(v)
        elif _is_num(item):
            v = float(item)
            if v < 0.0:
                raise LaneMappingError("--y 的第 %d 个高度 %r 不能为负" % (i, item))
            out.append(v)
        else:
            raise LaneMappingError("--y 的第 %d 个高度不是有限数字（%r）" % (i, item))
    if not out:
        raise LaneMappingError("--y 至少要给一个非负高度（如 1.85 或 1.85,3.40）")
    return tuple(out)
