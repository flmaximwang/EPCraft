"""
roi — continuous ROI (region-of-interest) interval integration and peak-sum diagnostics.

Spec `docs/specs/roi-quantification.md` §2-§3.  Everything here is pure: no I/O, no matplotlib:
the interval grammar (`--mw-range` / `--y-range` / `--rf-range`), the exact inverse of
`gel/mw.py::_log_at` (`y_of_mw`), the gel-level window resolution (`resolve_region_window`), the
continuous integral of one lane over a window on the flank ramp (`measure_roi_lane`) and the
diagnostic comparison against the sum of the detected bands inside that window
(`region_diagnostic_note`).

Interval dicts are JSON-safe: an open bound is `None` (`lo` / `hi`), never `Infinity` or `NaN`;
the human-readable original text is kept in `spec` (e.g. `"40:inf"`).
"""

import math

from .bands import _flank_levels, _ramp_at, _ramp_dict, area_of
from .contracts import FLANK_CM, FUZZ, MIN_INK, ROI_DIFF_WARN_PCT, ROI_KINDS
from .values import _num, _one_line, _rows_in

MW_RANGE_FLAG = "--mw-range"
Y_RANGE_FLAG = "--y-range"
RF_RANGE_FLAG = "--rf-range"
ROI_FLAGS = (MW_RANGE_FLAG, Y_RANGE_FLAG, RF_RANGE_FLAG)

_FLAG_FOR_KIND = {"mw": MW_RANGE_FLAG, "y": Y_RANGE_FLAG, "rf": RF_RANGE_FLAG}


# ---------------------------------------------------------------- interval grammar (§2.1)

def _number(text, flag, side, token):
    """One interval bound → float (or math.inf for `inf`, None for empty); refuse anything else."""
    text = text.strip()
    if text == "":
        return None
    if text.lower() == "inf":
        return math.inf
    try:
        value = float(text)
    except ValueError:
        raise RuntimeError("%s 的%s不是数字：%r（收到 %r；写成 LO:HI 这种，如 --mw-range 40:inf）"
                           % (flag, side, text, token))
    if math.isnan(value) or math.isinf(value):
        raise RuntimeError("%s 的%s只能是有限数或 inf（收到 %r）" % (flag, side, token))
    if value < 0.0:
        raise RuntimeError("%s 的%s不能是负数：%r（收到 %r）" % (flag, side, text, token))
    return value


def _fmt_bound(value):
    """A finite bound printed back in notes/labels: 40, 40.5 (4 dp, trailing zeros trimmed)."""
    if value is None:
        return "inf"
    text = ("%.4f" % float(value)).rstrip("0").rstrip(".")
    return text if text not in ("", "-0") else "0"


def _split(text, flag):
    """`A:B` → (token, raw_lo, raw_hi) with whitespace tolerated; exactly one colon required."""
    token = ("" if text is None else str(text)).strip()
    if not token:
        raise RuntimeError("%s 是空的（写成 LO:HI 这种，如 --mw-range 40:inf）" % flag)
    if token.count(":") != 1:
        raise RuntimeError("%s 的语法是 LO:HI（恰好一个冒号，收到 %r；如 --mw-range 40:inf）"
                           % (flag, token))
    lo_text, hi_text = token.split(":", 1)
    return token, lo_text.strip(), hi_text.strip()


def _spec_text(lo_text, hi_text):
    """Canonical user text for `spec`: lower-case `inf`, original numeric spelling preserved."""
    lo_part = "inf" if lo_text.lower() == "inf" else lo_text
    hi_part = "inf" if hi_text.lower() == "inf" else hi_text
    return "%s:%s" % (lo_part, hi_part)


def parse_range(kind, text):
    """Parse one interval flag (`kind` ∈ {"mw", "y", "rf"}) → the §2.4 region dict.

    `{"kind": kind, "spec": "40:inf", "lo": 40.0, "hi": None, "label": "MW >=40 kDa"}`.
    Open bounds are `None` (never Infinity in JSON); `spec` keeps the human-readable text.
    Every user error is one Chinese RuntimeError.
    """
    if kind not in ROI_KINDS:
        raise RuntimeError("未知的区间类型 %r（只能是 mw、y 或 rf）" % (kind,))
    flag = _FLAG_FOR_KIND[kind]
    token, lo_text, hi_text = _split(text, flag)
    if lo_text == "" and hi_text == "":
        raise RuntimeError("%s 两端都开放（%r）；只能开放一端，如 --mw-range 40:inf，整胶请用 "
                           "--rf-range 0:1 或 :*（整道合计）" % (flag, token))

    if kind == "mw":
        lo = _number(lo_text, flag, "LO", token)
        hi = _number(hi_text, flag, "HI", token)
        if lo is not None and math.isinf(lo):
            raise RuntimeError("%s 的 LO 不能是 inf（收到 %r；LO 必须是有限数或留空）" % (flag, token))
        if lo == 0.0:
            lo = None                                   # LO = 0 is "bottom, no lower bound"
        if hi is not None and math.isinf(hi):
            hi = None                                   # HI = inf is "top, no upper bound"
        if lo is None and hi is None:
            raise RuntimeError("%s 两端都开放（%r）；至少一端写有限数值，如 --mw-range 40:inf"
                               % (flag, token))
        if lo is not None and hi is not None and lo >= hi:
            raise RuntimeError("%s 的 LO 必须小于 HI（收到 %r；如 --mw-range 20:80）" % (flag, token))
        if lo is not None and hi is not None:
            label = "MW %s-%s kDa" % (_fmt_bound(lo), _fmt_bound(hi))
        elif lo is not None:
            label = "MW >=%s kDa" % _fmt_bound(lo)
        else:
            label = "MW <=%s kDa" % _fmt_bound(hi)
        lo_out = None if lo is None else _num(lo, 4)
        hi_out = None if hi is None else _num(hi, 4)
    elif kind == "y":
        lo = _number(lo_text, flag, "Y0", token)
        hi = _number(hi_text, flag, "Y1", token)
        if lo is not None and math.isinf(lo):
            raise RuntimeError("%s 的 Y0 不能是 inf（收到 %r；上界留空即可）" % (flag, token))
        if lo == 0.0:
            lo = None                                   # Y0 = 0 is the gel-face top
        if hi is not None and math.isinf(hi):
            hi = None
        if lo is None and hi is None:
            raise RuntimeError("%s 两端都开放（%r）；至少一端写有限数值，如 --y-range :3.5 或 0.5:inf"
                               % (flag, token))
        if lo is not None and hi is not None and lo >= hi:
            raise RuntimeError("%s 的 Y0 必须小于 Y1（收到 %r；如 --y-range 1.2:3.4）"
                               % (flag, token))
        if lo is not None and hi is not None:
            label = "%s-%s cm" % (_fmt_bound(lo), _fmt_bound(hi))
        elif lo is not None:
            label = ">=%s cm" % _fmt_bound(lo)
        else:
            label = "<=%s cm" % _fmt_bound(hi)
        lo_out = None if lo is None else _num(lo, 4)
        hi_out = None if hi is None else _num(hi, 4)
    else:  # rf: both sides finite, 0 <= R0 < R1 <= 1
        lo = _number(lo_text, flag, "R0", token)
        hi = _number(hi_text, flag, "R1", token)
        if lo is None or hi is None or math.isinf(lo) or math.isinf(hi):
            raise RuntimeError("%s 两端都必须写有限数值（0 ≤ R0 < R1 ≤ 1，收到 %r）" % (flag, token))
        if lo >= hi:
            raise RuntimeError("%s 的 R0 必须小于 R1（收到 %r；如 --rf-range 0.2:0.8）" % (flag, token))
        if hi > 1.0:
            raise RuntimeError("%s 的 R1 不能大于 1（收到 %r；Rf 在 0–1 之间）" % (flag, token))
        label = "Rf %.2f-%.2f" % (lo, hi)
        lo_out = _num(lo, 4)
        hi_out = _num(hi, 4)

    return {"kind": kind, "spec": _spec_text(lo_text, hi_text),
            "lo": lo_out, "hi": hi_out, "label": label}


def _region_from_dict(region):
    """A stored region dict (dens/curve `roi`/`region`) → a clean copy of the §2.4 dict."""
    if not isinstance(region, dict):
        raise RuntimeError("区间不是 dict（收到 %r）" % (region,))
    kind = region.get("kind")
    if kind not in ROI_KINDS:
        raise RuntimeError("区间 kind 只能是 mw、y 或 rf（收到 %r）" % (kind,))
    spec = region.get("spec")
    if not isinstance(spec, str) or not spec.strip():
        raise RuntimeError("区间缺少 spec（收到 %r）" % (region,))
    out = parse_range(kind, spec)
    for key in ("lo", "hi"):
        if region.get(key) is not None:
            out[key] = region[key]
    if region.get("label"):
        out["label"] = str(region["label"])
    return out


def normalize_region(region):
    """Accept `None`, a region dict or a raw `--std`-style text dict → §2.4 dict or None."""
    if region is None:
        return None
    if isinstance(region, dict):
        return _region_from_dict(region)
    raise RuntimeError("区间必须是 dict（parse_range / parse_roi_flag 的结果）或 None（收到 %r）"
                       % (region,))


def parse_roi_flag(mw_range=None, y_range=None, rf_range=None):
    """The three mutually exclusive interval flags → region dict or None (§2.1).

    More than one non-empty flag → RuntimeError; all empty → None; else `parse_range` of it.
    An already-parsed region dict is accepted (returned as a clean copy).
    """
    given = [(MW_RANGE_FLAG, mw_range), (Y_RANGE_FLAG, y_range), (RF_RANGE_FLAG, rf_range)]
    values = [(flag, text) for flag, text in given if text is not None and str(text).strip() != ""]
    if len(values) > 1:
        raise RuntimeError("区间旗标互斥：%s 只能给一条（收到 %s）"
                           % (" / ".join(ROI_FLAGS), "、".join(flag for flag, _ in values)))
    if not values:
        return None
    flag, text = values[0]
    if isinstance(text, dict):
        return _region_from_dict(text)
    kind = "mw" if flag == MW_RANGE_FLAG else ("y" if flag == Y_RANGE_FLAG else "rf")
    return parse_range(kind, text)


# ---------------------------------------------------------------- MW → y (§2.2)

def _cal_points(calibration):
    """calibration dict (or dens `source`) → sorted [(y_cm, mw_kda), ...] (only finite, MW > 0)."""
    pts = None
    if isinstance(calibration, dict):
        pts = calibration.get("points")
        if pts is None and isinstance(calibration.get("calibration"), dict):
            pts = calibration["calibration"].get("points")
    if not isinstance(pts, list):
        return []
    out = []
    for p in pts:
        if not isinstance(p, (list, tuple)) or len(p) != 2:
            continue
        try:
            y = float(p[0])
            mw = float(p[1])
        except (TypeError, ValueError):
            continue
        if math.isfinite(y) and math.isfinite(mw) and mw > 0.0:
            out.append((y, mw))
    out.sort(key=lambda pair: pair[0])
    return out


def y_of_mw(calibration, mw_kda):
    """Exact inverse of `gel/mw.py::_log_at`: MW (kDa) → y_cm on the bracketing marker pair.

    `calibration` is a dict with `points: [[y_cm, mw_kda], ...]`.  Piecewise linear interpolation
    of log10(MW) between the two marker points bracketing the MW (never a global fit, ep-bdt):
    `t = (log10(mw) − log10(m0)) / (log10(m1) − log10(m0)); y = y0 + t·(y1 − y0)`.  A marker value
    itself returns that marker's y (within FUZZ).  Strictly no extrapolation: a finite MW outside
    [min_mw, max_mw] is refused (suggesting `inf` for the upper tail); fewer than 2 calibration
    points is refused (suggesting --y-range / --rf-range).  One-line Chinese RuntimeError.
    """
    pts = _cal_points(calibration)
    if len(pts) < 2:
        raise RuntimeError("没有 marker 标定（calibration.points < 2），--mw-range 无法换算；"
                           "请用 --y-range 或 --rf-range")
    try:
        mw = float(mw_kda)
    except (TypeError, ValueError):
        raise RuntimeError("--mw-range 的分子量不是数字（收到 %r）" % (mw_kda,))
    if not math.isfinite(mw) or mw <= 0.0:
        raise RuntimeError("--mw-range 的有限边界必须是正数（收到 %r）" % (mw_kda,))
    mws = [m for _y, m in pts]
    lo_mw, hi_mw = min(mws), max(mws)
    if mw < lo_mw - FUZZ or mw > hi_mw + FUZZ:
        if mw > hi_mw:
            raise RuntimeError("--mw-range 的上界 %s 超出 marker 标定范围 %s–%s kDa（不外推）；"
                               "要含顶端写 %s:inf"
                               % (_fmt_bound(mw), _fmt_bound(lo_mw), _fmt_bound(hi_mw),
                                  _fmt_bound(lo_mw)))
        raise RuntimeError("--mw-range 的下界 %s 超出 marker 标定范围 %s–%s kDa（不外推）"
                           % (_fmt_bound(mw), _fmt_bound(lo_mw), _fmt_bound(hi_mw)))
    log_mw = math.log10(mw)
    for y, m in pts:                                  # exact marker hit
        if abs(math.log10(m) - log_mw) <= FUZZ:
            return y
    for (y0, m0), (y1, m1) in zip(pts, pts[1:]):
        l0, l1 = math.log10(m0), math.log10(m1)
        low, high = (l1, l0) if l0 >= l1 else (l0, l1)
        if low - FUZZ <= log_mw <= high + FUZZ:
            if abs(l1 - l0) <= FUZZ:
                return 0.5 * (y0 + y1)
            t = (log_mw - l0) / (l1 - l0)
            return y0 + t * (y1 - y0)
    # only reachable at a floating-point fringe: clamp to the nearest marker row
    return pts[0][0] if abs(log_mw - math.log10(mws[0])) <= abs(log_mw - math.log10(mws[-1])) \
        else pts[-1][0]


# ---------------------------------------------------------------- region → y window (§2.3)

def _profile_bounds(values):
    """A y list (in row order) or `{"y_cm": [...]}` → (y_first, y_last), or None.

    The row-order ends are kept verbatim: profiles are y-ascending in every real report, and the
    §2.3 open bounds are defined as `y[0]` (top) / `y[-1]` (bottom) literally.
    """
    if isinstance(values, (list, tuple)):
        y = values
    elif isinstance(values, dict):
        y = values.get("y_cm")
    else:
        return None
    if not isinstance(y, (list, tuple)) or not y:
        return None
    try:
        a, b = float(y[0]), float(y[-1])
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(a) and math.isfinite(b)) or a == b:
        return None
    return a, b


def _window_numbers(window):
    """`source.window` `{top_cm, bottom_cm}` → (top, bottom) when usable, else None."""
    if not isinstance(window, dict):
        return None
    try:
        top = float(window.get("top_cm"))
        bottom = float(window.get("bottom_cm"))
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(top) and math.isfinite(bottom)) or bottom <= top:
        return None
    return top, bottom


def _cal_bounds(calibration):
    """[y0, y1] span of the calibration points (ascending), or None."""
    pts = _cal_points(calibration)
    if len(pts) < 2:
        return None
    return pts[0][0], pts[-1][0]


def _window_cm(region, window=None, y=None, calibration=None):
    """Core of §2.3: region → gel-level [y0, y1] (y0 < y1).

    `y` is a profile's y array (any order) or a profile dict; its span only serves the `y`
    clamp and the `rf` fallback.  When no profile is at hand (`y=None`) the calibration span
    stands in for open `mw` ends and for the `rf` fallback, in that order.
    """
    region = normalize_region(region)
    kind = region["kind"]
    lo, hi = region.get("lo"), region.get("hi")
    bounds = _profile_bounds(y)
    if bounds is None:
        bounds = _cal_bounds(calibration)
    flag = _FLAG_FOR_KIND[kind]

    if kind == "mw":
        pts = _cal_points(calibration)
        if len(pts) < 2:
            raise RuntimeError("没有 marker 标定（calibration.points < 2），--mw-range 无法换算；"
                               "请用 --y-range 或 --rf-range")
        y_top = y_of_mw(calibration, hi) if hi is not None else None
        y_bot = y_of_mw(calibration, lo) if lo is not None else None
        span = bounds if bounds is not None else (pts[0][0], pts[-1][0])
        y0 = span[0] if y_top is None else y_top
        y1 = span[1] if y_bot is None else y_bot
        if not (y0 < y1):
            raise RuntimeError("%s %s 换算出的窗口反了（y %.4f ≥ %.4f）"
                               % (flag, region["spec"], y0, y1))
        return y0, y1

    if kind == "y":
        if bounds is None:
            bounds = (0.0, 0.0)
        p0, p1 = bounds
        y0 = p0 if lo is None else max(p0, float(lo))
        y1 = p1 if hi is None else min(p1, float(hi))
        if not (y0 < y1):
            raise RuntimeError("%s %s 与剖面区间 %.4f–%.4f cm 没有交集（剖面行范围 %.4f–%.4f）"
                               % (flag, region["spec"], p0, p1, p0, p1))
        return y0, y1

    # rf: both finite, mapped through source.window (or the profile fallback)
    r0, r1 = float(lo), float(hi)
    win = _window_numbers(window)
    if win is None and bounds is None:
        raise RuntimeError("%s %s 无法换算：dens 没有 source.window 也没有可用的剖面区间"
                           % (flag, region["spec"]))
    top, bottom = win if win is not None else bounds
    y0 = top + r0 * (bottom - top)
    y1 = top + r1 * (bottom - top)
    if not (y0 < y1):
        raise RuntimeError("%s %s 换算出的窗口反了（y %.4f ≥ %.4f）" % (flag, region["spec"], y0, y1))
    return y0, y1


def resolve_region_window(region, *, calibration=None, window=None, y=None):
    """Region dict → the gel-level y window [y0, y1] in cm (§2.3), y0 < y1.

    `calibration` is a calibration dict (`{points: [[y_cm, mw_kda], ...]}` — report-level or
    dens `source`), `window` the `source.window` object, `y` a profile's y array (or a profile
    dict) for the `y`-range clamp, the `rf` fallback and the `mw` open-end fallback.

    * `mw`: LO finite → y(LO); LO open → bottom of the profile; HI finite → y(HI); HI open → top
      of the profile.  High MW sits at small y (gel top), so `40:inf` → [y[0], y(40)].
    * `y`: finite bounds are clamped to the profile interval; a window that does not overlap the
      profile is refused.
    * `rf`: `y = top_cm + rf·(bottom_cm − top_cm)` with `source.window.top_cm/bottom_cm`; falls
      back to `[y[0], y[-1]]` when that object is missing or not numeric.
    """
    return _window_cm(region, window=window, y=y, calibration=calibration)


def region_window_cm(region, *, calibration=None, window=None, y=None):
    """The stored `window_cm` pair: `resolve_region_window` rounded to 4 dp."""
    y0, y1 = resolve_region_window(region, calibration=calibration, window=window, y=y)
    return [_num(y0, 4), _num(y1, 4)]


def region_for_output(region, *, calibration=None, window=None, y=None, mode=None):
    """Region dict → the stored shape (§2.4 + `window_cm`, + `mode` for curve/quant)."""
    out = normalize_region(region)
    if mode is not None:
        out["mode"] = mode
    out["window_cm"] = region_window_cm(region, calibration=calibration, window=window, y=y)
    return out


def inherit_dens_roi(dens):
    """`dens.get("roi")` (the §2.5 stored region) → the §2.4 base dict when present, else None.

    The stored dict also carries `window_cm`; that key is dropped so the curve/quant region is
    rebuilt from the dens profile/window with fresh numbers.
    """
    if not isinstance(dens, dict):
        return None
    roi = dens.get("roi")
    if not isinstance(roi, dict):
        return None
    return _region_from_dict(roi)


# ---------------------------------------------------------------- continuous integral (§3)

def _saturation(gray, y, y0, y1, min_ink):
    """§4.4 saturation flags of one integration window → (clipped, flat_top); same rule as
    `measure._saturation` (window rows: gray ≤ 8 → clipped; ≥ 3 rows within min + 1 → flat_top)."""
    a, b = _rows_in(y, y0, y1)
    rows = gray[a:b + 1] if b >= a else []
    clipped = any(v <= 8.0 for v in rows)
    flat_top = len(rows) >= 3 and sum(1 for v in rows if v <= min(rows) + 1.0) >= 3
    return clipped, flat_top


def _bands_in_window(bands, y0, y1):
    """Bands (dicts with integer `index` and `y_cm`) inside `[y0 − FUZZ, y1 + FUZZ]`, by index."""
    hits = []
    for band in bands:
        if not isinstance(band, dict):
            continue
        index = band.get("index")
        if not isinstance(index, int) or isinstance(index, bool):
            continue
        try:
            yb = float(band.get("y_cm"))
        except (TypeError, ValueError):
            continue
        if y0 - FUZZ <= yb <= y1 + FUZZ:
            hits.append(band)
    hits.sort(key=lambda b: b["index"])
    return hits


def measure_roi_lane(lane, y0, y1, flank_cm, *, warped_af=None, ramp=None, min_ink=MIN_INK):
    """Continuous ROI integral of one dens lane over [y0, y1] on the flank ramp (§3.1) → dict.

    `lane` is a dens lane (`profile.y_cm/gray/baseline_global/area_factor`, `bands`, `lane`).
    `flank_cm` is the flank width; `warped_af` overrides the profile's `area_factor` (the warped
    Jacobian: `w_ink = ink·af`, keeping 2D stain conserved).  `ramp` lets the caller reuse a
    pre-built flank ramp; when omitted it is built from `_flank_levels` + `_ramp_dict`.
    `y0 < y1`, else ValueError.  A window holding fewer than 2 profile rows yields a zero-area
    result with a Chinese note (no exception: the lane is outside the window).  Full precision —
    the caller rounds (`round_roi_result`) when it builds the stored dict (ruling R2).
    """
    y0 = float(y0)
    y1 = float(y1)
    if not (y0 < y1):
        raise ValueError("measure_roi_lane：y0 必须小于 y1（收到 %r, %r）" % (y0, y1))
    no = int(lane.get("lane", 0))
    prof = lane.get("profile")
    if not isinstance(prof, dict):
        raise RuntimeError("泳道 %d 没有 profile" % no)
    try:
        y = [float(v) for v in (prof.get("y_cm") or [])]
        gray = [float(v) for v in (prof.get("gray") or [])]
        base = [float(v) for v in (prof.get("baseline_global") or [])]
    except (TypeError, ValueError):
        raise RuntimeError("泳道 %d 的 profile 缺少数字 y_cm / gray / baseline_global" % no)
    if not y or len(y) != len(gray) or len(y) != len(base):
        raise RuntimeError("泳道 %d 的 profile 数组为空或长度不一致（y %d / gray %d / baseline %d）"
                           % (no, len(y), len(gray), len(base)))
    af = [float(v) for v in (warped_af if warped_af else (prof.get("area_factor") or []))]
    if af and len(af) != len(y):
        raise RuntimeError("泳道 %d 的 profile.area_factor 长度 %d 与 y_cm %d 不一致"
                           % (no, len(af), len(y)))

    bands = lane.get("bands") or []
    if not isinstance(bands, list):
        raise RuntimeError("泳道 %d 的 bands 不是列表" % no)
    hits = _bands_in_window(bands, y0, y1)
    bands_in_roi = [b["index"] for b in hits]
    peaks_band = "+".join(str(i) for i in bands_in_roi) if bands_in_roi else None
    try:
        peaks_area = sum(float(b.get("area_flank") or 0.0) for b in hits)
    except (TypeError, ValueError):
        raise RuntimeError("泳道 %d 的窗内带 area_flank 不是数字" % no)

    notes = []
    a_win, b_win = _rows_in(y, y0, y1)
    if b_win - a_win < 1:
        notes.append("泳道 %d 的区间 %.4f–%.4f cm 内不足 2 个剖面行（剖面 %.4f–%.4f cm），面积记 0"
                     % (no, y0, y1, y[0], y[-1]))
        diff_area = -peaks_area
        return {"window_flank": [y0, y1], "area_flank": 0.0,
                "ramp": {"left": [y0, 0.0], "right": [y1, 0.0], "source": "global"},
                "clipped": False, "flat_top": False,
                "bands_in_roi": bands_in_roi, "peaks_band": peaks_band,
                "peaks_area": peaks_area, "diff_area": diff_area, "diff_pct": None,
                "notes": notes}

    fc = FLANK_CM if flank_cm is None else float(flank_cm)
    left = right = None
    if ramp is None:
        left, right = _flank_levels(y, gray, y0, y1, y[0], y[-1], fc, base)
        ramp = _ramp_dict(left, right)
    ink = [_ramp_at(ramp, value) - gray[k] for k, value in enumerate(y)]
    w_ink = [ink[k] * af[k] for k in range(len(y))] if af else ink
    area = area_of(y, w_ink, y0, y1)
    clipped, flat_top = _saturation(gray, y, y0, y1, min_ink)

    if left is not None and not left[2]:
        notes.append("泳道 %d 的区间左侧 flank 不足 2 行，取报告 top-hat 基线" % no)
    if right is not None and not right[2]:
        notes.append("泳道 %d 的区间右侧 flank 不足 2 行，取报告 top-hat 基线" % no)
    diff_area = area - peaks_area
    diff_pct = (diff_area / area * 100.0) if abs(area) > FUZZ else None
    if diff_pct is not None and abs(diff_pct) >= ROI_DIFF_WARN_PCT and area > 0.0:
        notes.append(region_diagnostic_note(no, area, peaks_area, diff_area, diff_pct))
    return {"window_flank": [y0, y1], "area_flank": area, "ramp": ramp,
            "clipped": clipped, "flat_top": flat_top,
            "bands_in_roi": bands_in_roi, "peaks_band": peaks_band,
            "peaks_area": peaks_area, "diff_area": diff_area, "diff_pct": diff_pct,
            "notes": notes}


def region_diagnostic_note(lane_no, roi_area, peaks_area, diff_area, diff_pct):
    """The §3.2 one-line Chinese 15 % warning note (leak / over-count) for one lane."""
    if diff_pct is not None and diff_pct > 0:
        return ("泳道 %d 的 ROI 面积比窗内检出峰之和多 %.1f%%（+%.2f gray·cm）：窗内有低于 min_ink 的"
                "弱带、拖尾或检出漏掉的肩峰，峰和偏低" % (lane_no, diff_pct, diff_area))
    return ("泳道 %d 的峰和比 ROI 面积多 %.1f%%（%.2f gray·cm）：窗内检出峰的积分窗口或 flank 基线"
            "跨出 ROI，窗内外带可能被多算，请核对 --mw-range/--y-range 边界"
            % (lane_no, abs(diff_pct), diff_area))


def format_region_label(region):
    """ASCII label of a region dict ("" when it has none)."""
    if not isinstance(region, dict):
        return ""
    return str(region.get("label") or "")


def round_roi_result(result):
    """Round one `measure_roi_lane` result for the stored dict (§3.3 precision, ruling R2)."""
    ramp = result["ramp"]
    return {
        "window_flank": [_num(result["window_flank"][0], 4), _num(result["window_flank"][1], 4)],
        "area_flank": _num(result["area_flank"], 3),
        "ramp": {"left": [_num(ramp["left"][0], 4), _num(ramp["left"][1], 2)],
                 "right": [_num(ramp["right"][0], 4), _num(ramp["right"][1], 2)],
                 "source": ramp["source"]},
        "clipped": bool(result["clipped"]),
        "flat_top": bool(result["flat_top"]),
        "bands_in_roi": list(result["bands_in_roi"]),
        "peaks_band": result["peaks_band"],
        "peaks_area": _num(result["peaks_area"], 3),
        "diff_area": _num(result["diff_area"], 3),
        "diff_pct": None if result["diff_pct"] is None else _num(result["diff_pct"], 2),
        "notes": list(result["notes"]),
    }


def diagnostic_subset(lane_no, result, *, window_cm=None, mass=None, used=None, with_lane=True):
    """The curve/quant `diagnostic` subset (§4.2/§4.3) built from a roi result.

    `with_lane=True` → the curve `diagnostics` entry (starts with `lane` + optional `mass` /
    `used`); `with_lane=False` → the quant member `diagnostic` (no `lane`: the member already
    carries it, §4.3).  Shared fields: `window_cm`, `roi_area`, `peaks_area`, `bands_in_roi`,
    `diff_area`, `diff_pct`.
    """
    entry = {"lane": int(lane_no)} if with_lane else {}
    if mass is not None and with_lane:
        entry["mass"] = _num(mass, 3)
    if used is not None and with_lane:
        entry["used"] = bool(used)
    win = window_cm if window_cm is not None else result["window_flank"]
    entry.update({
        "window_cm": [_num(win[0], 4), _num(win[1], 4)],
        "roi_area": _num(result["area_flank"], 3),
        "peaks_area": _num(result["peaks_area"], 3),
        "bands_in_roi": list(result["bands_in_roi"]),
        "diff_area": _num(result["diff_area"], 3),
        "diff_pct": None if result["diff_pct"] is None else _num(result["diff_pct"], 2),
    })
    return entry
