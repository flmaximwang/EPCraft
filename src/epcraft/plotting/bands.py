"""
bands — plot-bands: local band-peak traces of a dens.json (spec §4.7).

``plot_bands(dens, out, baseline="flank", lanes=None, cols=2, width=1120, *, groups=None, roi=None)``
    Local band-peak traces, one tile per lane (or per named group).  The x axis is the true
    migration distance from the dens.json profile (``y_cm``), the y axis is the flank
    baseline minus the raw gray value (a signed ink trace).  All traces in the figure share a
    zero line and one y scale, so a standard peak and a sample peak can be compared directly.
    Single-lane tiles show all bands in the lane palette and shade each signed integration
    window. Group tiles overlay the selected ``(lane, band)`` traces and mark the window
    endpoints. A third tuple item supplies a concentration for the group's coolwarm scale.
    A member naming a lane without detected bands (a blank standard lane, §4.5) is drawn on
    that lane's own profile through the window the group's measured members share, and its
    legend row reads ``(blank)`` — it has no local peak to name.

ROI mode (``docs/specs/roi-quantification.md`` §5.1-§5.2): ``roi=None`` inherits ``dens["roi"]``
when the dens was measured with an interval; ``roi=False`` forces the classic per-band picture
even when ``dens["roi"]`` exists (``--no-roi``); a region dict (``parse_roi_flag`` /
``dens["roi"]`` / ``curve["region"]``) resolves the gel-level window ``[y0, y1]`` and draws the
continuous ``ink_roi = roi_ramp - gray`` trace in each tile: a translucent ``axvspan`` over the
window, a fill between zero and the trace inside ``[y0, y1]``, dashed boundary rules with an
ASCII edge label, solid dots for bands inside the window and hollow/muted dots for bands in
view but outside it.  Grouped tiles draw the span and the boundary rules once, overlay each
member's continuous trace (coolwarm by concentration, dark backing stroke), and add the window
label to the tile title.

The renderer is importable without matplotlib: the Figure classes are loaded lazily by
``plot_bands`` itself, and ``band_layout`` only computes geometry.  Output validation (a
``.png`` path in an existing directory) and the one-per-lane ``LaneLabelWarning`` are the
contracts described in :mod:`epcraft.plotting.render`.

"""

import math
import numbers
import warnings

from .. import densitometry

from .render import (BAND_CONTEXT_MAX, BAND_CONTEXT_MIN, COL_GAP, DPI, FLANK_RGB,
                    GAP_ROWS, GRID_RGB, GUTTER, HEADER_FONT,
                    LANE_PALETTE, LEGEND_FONT, LEGEND_HEADER_H, LEGEND_LINE_H,
                    LEGEND_PAD, LaneLabelWarning, MARGIN, MUTED_RGB, PARAMS_FONT,
                    RIGHT_PAD, SEQUENTIAL_RGB, SUB_GAP, TEXT_RGB, TILE_HEADER_H,
                    TITLE_FONT, TITLE_H, TRACE_AXIS_FONT, TRACE_MIN_WIDTH,
                    TRACE_PANEL_FONT, TRACE_TICK_FONT, TraceAxes, XLABEL_H,
                    ZERO_RGB, _check_out, _display_label, _eqnum, _fig_rect,
                    _fig_text, _font, _font_prop, _is_english_label, _load_mpl,
                    _mcolor, _safe_ascii, _save_png, _text_width, _ticks, _trim_num)

BASELINES = ("flank",)            # flank is the only baseline (ep-30o): global / both are gone
KIND = densitometry.KIND


# ------------------------------------------------------------- dens validation / lanes


def _lane_numbers(dens):
    """[(lane number, lane dict)] in dens order, validating the parts the plot needs."""
    if not isinstance(dens, dict) or dens.get("kind") != KIND:
        raise RuntimeError("不是 %s 文件（kind=%r）"
                           % (KIND, dens.get("kind") if isinstance(dens, dict) else None))
    lanes = dens.get("lanes")
    if not isinstance(lanes, list) or not lanes:
        raise RuntimeError("dens 里没有泳道（先跑 measure）")
    out = []
    for ln in lanes:
        if not isinstance(ln, dict):
            raise RuntimeError("dens 的 lanes 里有不是对象的条目")
        try:
            no = int(ln.get("lane"))
        except (TypeError, ValueError):
            raise RuntimeError("dens 的泳道条目缺少整数 lane（收到 %r）" % (ln.get("lane"),))
        prof = ln.get("profile")
        if not isinstance(prof, dict):
            raise RuntimeError("dens 的泳道 %d 没有 profile" % no)
        arrays = []
        for key in ("y_cm", "gray", "baseline_global"):
            vals = prof.get(key)
            if not isinstance(vals, list) or not vals:
                raise RuntimeError("dens 的泳道 %d 的 profile 缺少 %s 数组" % (no, key))
            try:
                [float(v) for v in vals]
            except (TypeError, ValueError):
                raise RuntimeError("dens 的泳道 %d 的 profile.%s 不是数字数组" % (no, key))
            arrays.append(vals)
        if len(arrays[0]) != len(arrays[1]) or len(arrays[0]) != len(arrays[2]):
            raise RuntimeError("dens 的泳道 %d 的 profile 三条数组长度不一致（%d / %d / %d）"
                               % (no, len(arrays[0]), len(arrays[1]), len(arrays[2])))
        out.append((no, ln))
    return out


def _select(dens, lanes):
    """Lane numbers to plot: None = every lane in dens order, else those lanes in dens order."""
    pairs = _lane_numbers(dens)
    available = [no for no, _ln in pairs]
    if lanes is None:
        return pairs
    try:
        wanted = [int(v) for v in lanes]
    except (TypeError, ValueError):
        raise RuntimeError("lanes 必须是泳道号列表（收到 %r）" % (lanes,))
    missing = [v for v in wanted if v not in available]
    if missing:
        raise RuntimeError("dens 里没有泳道 %s（dens 有 %s）"
                           % (", ".join(str(v) for v in missing),
                              ", ".join(str(v) for v in available)))
    if not wanted:
        raise RuntimeError("lanes 是空的，没有可画的泳道（省略它 = 画全部）")
    return [(no, ln) for no, ln in pairs if no in set(wanted)]


def _check_options(baseline, cols, width):
    """plot-bands' option contract (ValueError, per §4.7)."""
    if baseline not in BASELINES:
        raise ValueError("baseline 只能是 flank（global / both 已移除；收到 %r）" % (baseline,))
    try:
        c = int(cols)
        w = int(width)
    except (TypeError, ValueError):
        raise ValueError("cols / width 必须是整数（收到 %r / %r）" % (cols, width))
    if c < 1:
        raise ValueError("cols 必须 ≥ 1（收到 %d）" % c)
    if w < 600:
        raise ValueError("width 必须 ≥ 600 像素（收到 %d）" % w)
    return c, w


def _lane_header(lane, display=None):
    """`Lane 2: S1`; a missing or non-English label prints just the lane number."""
    no = int(lane.get("lane"))
    text = "Lane %d" % no
    if display:
        text += ": " + display
    return text


def _band_index(band):
    """The integer band index, or None (a malformed dens is a RuntimeError)."""
    try:
        idx = band.get("index")
        if isinstance(idx, bool) or idx is None:
            raise TypeError
        return int(idx)
    except (AttributeError, TypeError, ValueError):
        raise RuntimeError("dens 的带缺少整数 index（收到 %r）"
                           % (band.get("index") if isinstance(band, dict) else None,))


def _bands(lane):
    """The lane's bands as dicts, with validated unique integer indices."""
    bands = lane.get("bands")
    if bands is None:
        bands = []
    if not isinstance(bands, list):
        raise RuntimeError("dens 的泳道 %r 的 bands 不是列表" % lane.get("lane"))
    out = []
    seen = set()
    for band in bands:
        if not isinstance(band, dict):
            raise RuntimeError("dens 的泳道 %r 的 bands 里有不是对象的条目" % lane.get("lane"))
        idx = _band_index(band)
        if idx in seen:
            raise RuntimeError("dens 的泳道 %r 的带 index %d 重复" % (lane.get("lane"), idx))
        seen.add(idx)
        out.append((idx, band))
    return out


def _window(band, baseline, lane_no):
    """A validated (y0, y1) integration window (flank is the only baseline)."""
    key = "window_" + baseline
    win = band.get(key)
    if (not isinstance(win, (list, tuple)) or len(win) != 2):
        raise RuntimeError("dens 的泳道 %d 的带 %r 缺少 %s"
                           % (lane_no, band.get("index"), key))
    try:
        a, b = float(win[0]), float(win[1])
    except (TypeError, ValueError):
        raise RuntimeError("dens 的泳道 %d 的带 %r 的 %s 不是两个数字"
                           % (lane_no, band.get("index"), key))
    if b < a:
        a, b = b, a
    if b - a <= 1e-12:
        b = a + 1e-9
    return a, b


def _area(band, baseline, lane_no):
    """The stored flank area of one band, as a float."""
    key = "area_" + baseline
    try:
        return float(band[key])
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("dens 的泳道 %d 的带 %r 缺少数字 %s"
                           % (lane_no, band.get("index"), key))


def _row_at(lane, y_cm):
    """Profile row nearest to a band's y_cm."""
    y = lane["profile"]["y_cm"]
    return min(range(len(y)), key=lambda k: abs(float(y[k]) - float(y_cm)))


def _ramp_at(band, y_cm):
    """The flank ramp value at a depth (linear between endpoints, clamped outside)."""
    ramp = band.get("ramp")
    if not isinstance(ramp, dict):
        raise RuntimeError("dens 的带 %r 缺少 ramp" % (band.get("index"),))
    try:
        (yl, gl), (yr, gr) = ramp["left"], ramp["right"]
        yl, gl, yr, gr = float(yl), float(gl), float(yr), float(gr)
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("dens 的带 %r 的 ramp 端点不完整" % (band.get("index"),))
    if yr <= yl:
        return gl
    t = (float(y_cm) - yl) / (yr - yl)
    t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    return gl + (gr - gl) * t


def _rows(lane, window):
    """Row indices of the profile inside a closed window."""
    y = lane["profile"]["y_cm"]
    a, b = float(window[0]) - 1e-9, float(window[1]) + 1e-9
    return [k for k, v in enumerate(y) if a <= float(v) <= b]


# ---------------------------------------------------------------- ROI context (§5)

ROI_WINDOW_FUZZ = 1e-4            # stored `roi["window_cm"]` matches the resolved window


def _region_active_roi(dens, roi):
    """The region dict to draw for `plot_bands` / `band_layout`, or None for the classic view.

    `roi=None` inherits `dens["roi"]` when the dens carries one; `roi=False` (or any other
    non-dict sentinel) explicitly disables the ROI view; a dict (``parse_roi_flag`` ||
    ``dens["roi"]`` / ``curve["region"]``) is normalised and returned.
    """
    if roi is False:
        return None
    if roi is None:
        stored = dens.get("roi") if isinstance(dens, dict) else None
        if not isinstance(stored, dict):
            return None
        region = densitometry.normalize_region(stored)
    elif isinstance(roi, dict):
        region = densitometry.normalize_region(roi)
    else:
        raise ValueError("roi 必须是 region dict、None（继承 dens.roi）或 False（禁用；收到 %r）"
                         % (roi,))
    return region


def _region_window(dens, region):
    """Region dict → gel-level (y0, y1) in cm for this dens (§2.3; window_cm if already stored)."""
    stored = region.get("window_cm")
    if isinstance(stored, (list, tuple)) and len(stored) == 2:
        try:
            a, b = float(stored[0]), float(stored[1])
        except (TypeError, ValueError):
            a, b = 0.0, 0.0
        if math.isfinite(a) and math.isfinite(b) and a < b:
            return a, b
    source = dens.get("source") if isinstance(dens.get("source"), dict) else {}
    calibration = source.get("calibration") if isinstance(source.get("calibration"), dict) \
        else None
    profile_y = None
    for ln in dens.get("lanes") or []:
        prof = ln.get("profile") if isinstance(ln, dict) else None
        if isinstance(prof, dict) and isinstance(prof.get("y_cm"), list) and prof["y_cm"]:
            profile_y = prof["y_cm"]
            break
    return densitometry.resolve_region_window(region, calibration=calibration,
                                              window=source.get("window"), y=profile_y)


def _roi_span_ends(region):
    """The two boundary labels of a region window, in drawn data units (ASCII).

    `mw`: the finite MW bound(s) printed as ``40 kDa`` (an open side shows the profile edge in
    cm); `y`: cm values; `rf`: Rf values.  An open y end (the gel top / bottom) falls back to
    the window's own resolved cm value.  Returns ``(y0_label, y1_label)``.
    """
    kind = region.get("kind")
    lo, hi = region.get("lo"), region.get("hi")

    def _mw_text(value):
        return "%s kDa" % densitometry.roi._fmt_bound(value)

    def _cm_text(value):
        return "%s cm" % densitometry.roi._fmt_bound(value)

    if kind == "mw":
        # top boundary (small y) is the high-MW side; bottom boundary is the low-MW side
        top = _mw_text(hi) if hi is not None else None
        bottom = _mw_text(lo) if lo is not None else None
        return top, bottom
    if kind == "y":
        top = _cm_text(lo) if lo is not None else None
        bottom = _cm_text(hi) if hi is not None else None
        return top, bottom
    if kind == "rf":
        top = "Rf %s" % densitometry.roi._fmt_bound(lo) if lo is not None else None
        bottom = "Rf %s" % densitometry.roi._fmt_bound(hi) if hi is not None else None
        return top, bottom
    return None, None


def _roi_regions_match(a, b):
    """Two stored windows [y0, y1] agree within ROI_WINDOW_FUZZ."""
    try:
        return (abs(float(a[0]) - float(b[0])) <= ROI_WINDOW_FUZZ
                and abs(float(a[1]) - float(b[1])) <= ROI_WINDOW_FUZZ)
    except (TypeError, ValueError, IndexError):
        return False


def _roi_flank_cm(dens):
    """The flank width the integral uses: dens.params.flank_cm (default FLANK_CM)."""
    params = dens.get("params") if isinstance(dens.get("params"), dict) else {}
    try:
        value = float(params.get("flank_cm"))
    except (TypeError, ValueError):
        value = densitometry.FLANK_CM
    return value if value > 0.0 else densitometry.FLANK_CM


def _roi_window_for(dens, lane, y0, y1, flank_cm):
    """`measure_roi_lane` for one lane over [y0, y1], reusing a matching stored `lane["roi"]`."""
    stored = lane.get("roi")
    if isinstance(stored, dict) and _roi_regions_match(stored.get("window_flank") or [], (y0, y1)):
        return stored
    return densitometry.measure_roi_lane(lane, y0, y1, flank_cm)


def _roi_trace(lane, lane_no, roi_result, y0, y1, x_min, x_max):
    """The continuous ``ink_roi = ramp(y) - gray`` trace of one lane across the panel x range.

    The ramp is the ROI window's own flank ramp (`roi_result["ramp"]`); the trace runs over the
    whole local panel (not just [y0, y1]) so adjacent bands stay visible for visual QC.  All
    detected bands in view are marked: ``dots_in`` are solid (inside [y0, y1]), ``dots_out``
    are hollow/muted (in view, outside the window).  Returns the trace dict.
    """
    prof = lane["profile"]
    ys = [float(v) for v in prof["y_cm"]]
    gray = [float(v) for v in prof["gray"]]
    ramp = roi_result.get("ramp") if isinstance(roi_result.get("ramp"), dict) else {}
    if not ramp:
        ramp = {"left": [y0, 0.0], "right": [y1, 0.0], "source": "global"}
    rows = [k for k, y in enumerate(ys) if x_min - 1e-9 <= y <= x_max + 1e-9]
    if len(rows) < 2:                                  # a window outside the profile: nearest rows
        centre = 0.5 * (y0 + y1)
        rows = sorted(sorted(range(len(ys)), key=lambda k: abs(ys[k] - centre))[:2])
    rows = sorted(rows, key=lambda k: ys[k])
    xs = [ys[k] for k in rows]
    ink = [densitometry._ramp_at(ramp, ys[k]) - gray[k] for k in rows]
    dots_in, dots_out = [], []
    for idx, band in _bands(lane):
        try:
            yb = float(band.get("y_cm"))
        except (TypeError, ValueError):
            continue
        if not (x_min - 1e-9 <= yb <= x_max + 1e-9):
            continue
        k = min(range(len(ys)), key=lambda j: abs(ys[j] - yb))
        point = (ys[k], densitometry._ramp_at(ramp, ys[k]) - gray[k])
        if y0 - 1e-9 <= yb <= y1 + 1e-9:
            dots_in.append(point)
        else:
            dots_out.append(point)
    # The flank baseline itself (the ramp the ROI integral subtracts): the trace above is
    # `ramp(y) - gray`, so raw - ramp is that same trace relative to zero.  It is a straight
    # line between its two flank endpoints, drawn over the window's span so a sloped flank
    # baseline is visible as a slope (not a horizontal zero line).
    try:
        (yl, gl), (yr, gr) = ramp["left"], ramp["right"]
        yl, gl, yr, gr = float(yl), float(gl), float(yr), float(gr)
    except (KeyError, TypeError, ValueError):
        yl = yr = y0
        gl = gr = 0.0
    notes = [_safe_ascii(n, 48)
             for n in (roi_result.get("notes") or []) if isinstance(n, str) and n.strip()]
    return {
        "lane": lane_no, "band": "roi",
        "window": (y0, y1), "x": xs, "ink": ink,
        "peak": None,                       # no single local peak: the window edges are marked
        "dots_in": dots_in, "dots_out": dots_out,
        "flank_line": [((yl, gl), (yr, gr))] if yr > yl else [],
        "area": float(roi_result.get("area_flank") or 0.0),
        "mw": None,
        "clipped": bool(roi_result.get("clipped")),
        "flat_top": bool(roi_result.get("flat_top")),
        "notes": notes, "baseline": "flank",
        "deconv": None,
        "bands_in_roi": list(roi_result.get("bands_in_roi") or []),
        "peaks_area": float(roi_result.get("peaks_area") or 0.0),
        "diff_pct": roi_result.get("diff_pct"),
        "roi": True,
    }


# ---------------------------------------------------------------- group normalisation


def _blank_band(dens, lane, lane_no, measured, baseline):
    """The virtual band a blank group member is traced with (§4.7, §4.5).

    A blank standard lane has no detected band, so `measure` wrote no window, ramp or area.  The
    member inherits the average flank window of the group's measured members (clamped to the
    blank lane's own profile) and its ink is rebuilt on the blank lane's own profile with the
    same flank definition `measure` uses.  The returned dict carries every key `_window`,
    `_area`, `_ramp_at` and `_trace_for` read, so a blank draws like any other trace.
    """
    y, gray, base = densitometry._profile_arrays(lane, lane_no)
    spans = []
    for other in measured:
        band = other.get("band") if isinstance(other.get("band"), dict) else {}
        win = band.get("window_flank")
        try:
            spans.append((float(win[0]), float(win[1])))
        except (TypeError, ValueError, IndexError):
            continue
    if not spans:
        spans = [(float(y[0]), float(y[-1]))]
    mean_c = sum(0.5 * (a + b) for a, b in spans) / len(spans)
    mean_w = sum(abs(b - a) for a, b in spans) / len(spans)
    lo, hi = float(y[0]), float(y[-1])
    y0, y1 = min(hi, max(lo, mean_c - 0.5 * mean_w)), min(hi, max(lo, mean_c + 0.5 * mean_w))
    if y1 < y0:
        y0, y1 = y1, y0
    flank_cm = float((dens.get("params") or {}).get("flank_cm") or densitometry.FLANK_CM)
    left, right = densitometry._flank_levels(y, gray, y0, y1, y[0], y[-1], flank_cm, base)
    ramp = densitometry._ramp_dict(left, right)
    ink_f = [densitometry._ramp_at(ramp, value) - g for value, g in zip(y, gray)]
    return {
        "index": None,
        "blank": True,
        "y_cm": round(0.5 * (y0 + y1), 4),
        "mw_kda": None,
        "strongest": False,
        "window_flank": [round(y0, 4), round(y1, 4)],
        "area_flank": round(densitometry.area_of(y, ink_f, y0, y1), 3),
        "ramp": ramp,
        "clipped": False,
        "flat_top": False,
        "notes": ["blank"],
    }


def _pick_band(lane, lane_no, band_index, baseline, group_name):
    """Resolve ``None`` to the strongest flank band; validate an explicit index.

    In ROI mode (``roi_active``) ``None`` keeps the lane's own ROI trace (it needs no local
    band), and the explicit ``"roi"`` token asks for the same continuous trace (§5.2).
    """
    bands = _bands(lane)
    if isinstance(band_index, str):
        if band_index.strip().lower() == "roi":
            return None, None
        raise ValueError("group %r 的带号必须是整数、2+3 这种多带和或 roi（收到 %r）"
                         % (group_name, band_index))
    if not bands:
        if band_index is None:
            return None, None                # ROI mode: a lane without bands still has a trace
        raise ValueError("group %r 的泳道 %d 没有带，不能画局部峰" % (group_name, lane_no))
    if band_index is None:
        key = "area_" + baseline
        best = None
        for idx, band in bands:
            try:
                area = float(band.get(key))
            except (TypeError, ValueError):
                raise RuntimeError("dens 的泳道 %d 的带 %r 缺少数字 %s"
                                   % (lane_no, idx, key))
            # max area; a tie goes to the lower band index
            rank = (area, -idx)
            if best is None or rank > best[0]:
                best = (rank, idx, band)
        return best[1], best[2]
    if isinstance(band_index, bool):
        raise ValueError("group %r 的带号必须是整数（收到 %r）" % (group_name, band_index))
    try:
        want = int(band_index)
    except (TypeError, ValueError):
        raise ValueError("group %r 的带号必须是整数（收到 %r）" % (group_name, band_index))
    for idx, band in bands:
        if idx == want:
            return idx, band
    raise ValueError("group %r 的泳道 %d 没有带 %d（有 %s）"
                     % (group_name, lane_no, want,
                        ", ".join(str(i) for i, _b in bands) or "无"))


def _normalize_groups(dens, groups, baseline, lanes, roi_active=False):
    """Validate `groups` / `lanes` into ordered tile specifications.

    Each group is ``(english_name, [(lane_no, band_index_or_None), ...])``.  Members are
    resolved and validated against the report; duplicate members inside one group are rejected.
    With ``roi_active`` (ROI mode, §5.2) a member band may be ``None`` or ``"roi"`` even on a
    lane with no detected bands: it draws that lane's continuous ROI trace.  A lane tile in ROI
    mode holds one member per lane (or one per explicitly listed band) — never "no bands".
    """
    if groups is not None and lanes is not None:
        raise ValueError("lanes 与 groups 不能同时使用（groups 自己指定泳道和带）")
    by_no = {no: lane for no, lane in _lane_numbers(dens)}
    if groups is None:
        selected = _select(dens, lanes)
        tiles = []
        for no, lane in selected:
            bands = _bands(lane)
            if roi_active:
                members = [{"lane": no, "lane_dict": lane, "band": band, "index": idx}
                           for idx, band in bands] or [
                    {"lane": no, "lane_dict": lane, "band": None, "index": None}]
            else:
                members = [{"lane": no, "lane_dict": lane, "band": band, "index": idx}
                           for idx, band in bands]
            tiles.append({"kind": "lane", "name": None, "lane": no,
                          "lane_dict": lane, "members": members})
        return tiles

    if not isinstance(groups, (list, tuple)) or not groups:
        raise ValueError("groups 必须是非空序列（省略它 = 按泳道画）")
    tiles = []
    for entry in groups:
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            raise ValueError("每个 group 必须是 (name, members) 两元组（收到 %r）" % (entry,))
        raw_name, raw_members = entry
        if not isinstance(raw_name, str):
            raise ValueError("group 名称必须是字符串（收到 %r）" % (raw_name,))
        name = raw_name.strip()
        if not name or any(not (32 <= ord(ch) < 127) for ch in name):
            raise ValueError("group 名称必须是可打印 ASCII 英文（收到 %r）" % (raw_name,))
        if not isinstance(raw_members, (list, tuple)) or not raw_members:
            raise ValueError("group %r 的成员不能为空" % name)
        members = []
        seen = set()
        for token in raw_members:
            if not isinstance(token, (list, tuple)) or len(token) not in (2, 3):
                raise ValueError("group %r 的成员必须是 (lane, band) 或 "
                                 "(lane, band, concentration)（收到 %r）" % (name, token))
            raw_lane, raw_band = token[0], token[1]
            raw_conc = token[2] if len(token) == 3 else None
            if isinstance(raw_lane, bool):
                raise ValueError("group %r 的泳道号必须是整数（收到 %r）" % (name, raw_lane))
            try:
                lane_no = int(raw_lane)
            except (TypeError, ValueError):
                raise ValueError("group %r 的泳道号必须是整数（收到 %r）" % (name, raw_lane))
            if len(token) == 3:
                if isinstance(raw_conc, bool) or not isinstance(raw_conc, numbers.Real):
                    raise ValueError("group %r 的浓度必须是 0 或正有限数（收到 %r）"
                                     % (name, raw_conc))
                conc = float(raw_conc)
                if not math.isfinite(conc) or conc < 0.0:
                    raise ValueError("group %r 的浓度必须是 0 或正有限数（收到 %r）"
                                     % (name, raw_conc))
            else:
                conc = None
            lane = by_no.get(lane_no)
            if lane is None:
                raise ValueError("group %r 要求泳道 %d，但 dens 只有 %s"
                                 % (name, lane_no, ", ".join(str(n) for n in by_no) or "无"))
            roi_token = isinstance(raw_band, str) and raw_band.strip().lower() == "roi"
            if roi_active and (raw_band is None or roi_token):
                # ROI mode: any lane is a valid member — its own continuous ROI trace is the
                # trace; a lane with no detected band is not a "blank" in the false sense.
                idx, band, blank = None, None, False
            elif roi_token:
                raise ValueError("group %r 的 :roi 只在 ROI 模式下可用（先带区间旗标或 dens.roi）"
                                 % (name,))
            elif raw_band is None and not _bands(lane):
                # A blank standard lane (§4.5): no detected band and no band selector.  It is a
                # real member — its own profile is integrated inside the window its measured
                # peers in this group provide — so the virtual band is filled in after the loop.
                idx, band, blank = None, None, True
            else:
                idx, band = _pick_band(lane, lane_no, raw_band, baseline, name)
                blank = False
            key = (lane_no, idx)
            if key in seen:
                if roi_active:
                    raise ValueError("group %r 重复选择了泳道 %d 的 ROI 轨迹" % (name, lane_no))
                if blank:
                    raise ValueError("group %r 重复选择了泳道 %d 的空白标准道" % (name, lane_no))
                raise ValueError("group %r 重复选择了泳道 %d 的带 %d" % (name, lane_no, idx))
            seen.add(key)
            members.append({"lane": lane_no, "lane_dict": lane, "band": band,
                            "index": idx, "concentration": conc, "blank": blank})
        if not roi_active and all(m["blank"] for m in members):
            raise ValueError("group %r 的成员全是空白标准道（没有检出带），没有可画的峰" % name)
        measured = [m for m in members if not m["blank"]]
        for member in members:
            if member["blank"]:
                member["band"] = _blank_band(dens, member["lane_dict"], member["lane"],
                                             measured, baseline)
        with_conc = sum(1 for m in members if m["concentration"] is not None)
        if with_conc and with_conc != len(members):
            raise ValueError("group %r 的浓度必须全部给出或全部省略（%d/%d 个成员有值）"
                             % (name, with_conc, len(members)))
        tiles.append({"kind": "group", "name": name, "lane": None,
                      "members": members})
    return tiles


# ---------------------------------------------------------- plot-bands: traces / layout


def _context_span(band, lane_no, baseline):
    """One band's stored window plus the short local context used by traces and axes."""
    w0, w1 = _window(band, baseline, lane_no)
    span = max(w1 - w0, 1e-6)
    context = max(BAND_CONTEXT_MIN, min(BAND_CONTEXT_MAX, 0.25 * span))
    return (w0 - context, w1 + context)


def _trace_for(lane, lane_no, band, idx, baseline, x_min, x_max, domain=None):
    """Extract one local ink trace (true migration on x, flank baseline minus gray on y).

    `domain` is the shared sampling range for this band.  A grouped tile passes the tile's full
    local x range; a single-lane tile passes the union of that member's own window contexts
    only, so a trace neither stops at its own narrower window nor runs through another band.
    """
    prof = lane["profile"]
    ys = [float(v) for v in prof["y_cm"]]
    gray = [float(v) for v in prof["gray"]]
    base = [_ramp_at(band, y) for y in ys]
    ink = [b - g for b, g in zip(base, gray)]
    w0, w1 = _window(band, baseline, lane_no)
    a0, a1 = domain if domain is not None else (w0, w1)
    a, b = max(x_min, a0), min(x_max, a1)
    rows = [k for k, y in enumerate(ys) if a - 1e-9 <= y <= b + 1e-9]
    if len(rows) < 2:                              # a window outside the profile: nearest rows
        near = sorted(range(len(ys)), key=lambda k: abs(ys[k] - 0.5 * (w0 + w1)))[:2]
        rows = sorted(near)
    rows = sorted(rows, key=lambda k: ys[k])
    xs = [ys[k] for k in rows]
    vals = [ink[k] for k in rows]
    inside = [k for k in rows if w0 - 1e-9 <= ys[k] <= w1 + 1e-9]
    peak_k = max(inside, key=lambda k: ink[k]) if inside else max(rows, key=lambda k: ink[k])
    mw = band.get("mw_kda")
    try:
        mw = float(mw) if mw is not None else None
    except (TypeError, ValueError):
        mw = None
    notes = [_safe_ascii(n, 48)
             for n in (band.get("notes") or []) if isinstance(n, str) and n.strip()]
    y_cm = band.get("y_cm")
    try:
        y_cm = float(y_cm)
    except (TypeError, ValueError):
        y_cm = 0.5 * (w0 + w1)
    return {
        "lane": lane_no, "band": idx, "y_cm": y_cm,
        "window": (w0, w1), "x": xs, "ink": vals,
        "peak": (ys[peak_k], ink[peak_k]),
        "area": _area(band, baseline, lane_no),
        "mw": mw,
        "clipped": bool(band.get("clipped")),
        "flat_top": bool(band.get("flat_top")),
        "notes": notes, "baseline": baseline,
        # §4.5: a band measured with split="gaussian" carries its fitted component; single-lane
        # tiles overlay it, grouped overlays stay untouched.
        "deconv": band.get("deconv") if isinstance(band.get("deconv"), dict) else None,
        "flank_line": _flank_line(band, w0, w1),
    }


def _flank_line(band, w0, w1):
    """The band's flank ramp as a sloped baseline segment across its window, if it has one.

    The trace is `ramp(y) - gray`; the ramp itself (flank gray level at the window edges) is
    what the integral subtracts.  Drawn as a thin segment over the window it makes a sloped
    flank baseline visible — a flat ramp is horizontal, a rising one shows its slope.
    """
    ramp = band.get("ramp") if isinstance(band, dict) else None
    if not isinstance(ramp, dict):
        return []
    try:
        (yl, gl), (yr, gr) = ramp["left"], ramp["right"]
        yl, gl, yr, gr = float(yl), float(gl), float(yr), float(gr)
    except (KeyError, TypeError, ValueError):
        return []
    if not (math.isfinite(yl) and math.isfinite(yr) and math.isfinite(gl) and math.isfinite(gr)):
        return []
    if yr <= yl:
        return [((w0, gl), (w1, gl))]
    lo = max(min(w0, w1), yl)
    hi = min(max(w0, w1), yr)
    if hi <= lo:
        lo, hi = yl, yr
    return [((lo, densitometry._ramp_at(ramp, lo)), (hi, densitometry._ramp_at(ramp, hi)))]


def _lane_color_map(lane_numbers):
    """Stable lane → colour mapping, in numeric lane order."""
    numbers = sorted(set(int(n) for n in lane_numbers))
    return {no: LANE_PALETTE[k % len(LANE_PALETTE)] for k, no in enumerate(numbers)}


def _sequential_color(t):
    """RGB from Matplotlib's actual coolwarm colormap at 0 ≤ t ≤ 1.

    The embedded table is only a fallback for the pure-geometry path when the optional
    matplotlib extra cannot be imported; normal renders ask the real colormap.
    """
    t = max(0.0, min(1.0, float(t)))
    try:
        from matplotlib import colormaps
        r, g, b, _a = colormaps["coolwarm"](t)
        return (int(round(r * 255.0)), int(round(g * 255.0)), int(round(b * 255.0)))
    except Exception:
        pass
    pos = t * (len(SEQUENTIAL_RGB) - 1)
    i = int(min(len(SEQUENTIAL_RGB) - 2, math.floor(pos)))
    f = pos - i
    a, b = SEQUENTIAL_RGB[i], SEQUENTIAL_RGB[i + 1]
    return tuple(int(round(a[k] + (b[k] - a[k]) * f)) for k in range(3))


def _assign_group_colors(tile):
    """Color a group tile: numeric concentration if present, else member order.

    A group has either a concentration on every member or on none (validated in
    ``_normalize_groups``).  Numeric values are normalized to this group only; equal values
    all get the middle stop rather than implying a range.  Without values, colors follow the
    member order and no numerical scale is claimed.
    """
    if tile.get("kind") != "group":
        return
    members = tile["members"]
    values = [m.get("concentration") for m in members]
    numeric = bool(values) and all(v is not None for v in values)
    if numeric:
        lo, hi = min(values), max(values)
        if hi == lo:
            stops = [0.5] * len(members)
        else:
            stops = [(float(v) - lo) / (hi - lo) for v in values]
    else:
        stops = [0.5 if len(members) == 1 else i / float(len(members) - 1)
                 for i in range(len(members))]
    for member, t in zip(members, stops):
        member["color_t"] = t
        member["color"] = _sequential_color(t)


def _fmt_conc(value):
    """Compact concentration text for the table (4 significant digits)."""
    if value is None:
        return ""
    text = "%.4g" % float(value)
    if "e" in text or "E" in text:
        return text
    return _trim_num(text)


def _roi_legend_row(member, display, baseline, roi_label):
    """One ROI legend row (all ASCII): lane, label, [conc], ROI area, peaks (d%), flags.

    A member with no band inside the window and mass 0 is a blank standard lane: its label
    reads ``(blank)`` and the peaks cell is ``(blank)``.
    """
    lane_no = int(member["lane"])
    trace = member["traces"][baseline]
    is_blank = member.get("blank") or (not trace.get("bands_in_roi")
                                       and member.get("concentration") == 0.0)
    if is_blank:
        label = "(blank)"
        peaks_text = "(blank)"
    elif display and display != "Lane %d" % lane_no:
        label = display
        peaks_text = "-"
    else:
        label = "Lane %d" % lane_no
        peaks_text = "-"
    area_text = "%.1f" % float(trace.get("area") or 0.0)
    flags = []
    if trace.get("flat_top"):
        flags.append("flat")
    if trace.get("clipped"):
        flags.append("clip")
    if not is_blank:
        peaks_area = float(trace.get("peaks_area") or 0.0)
        diff_pct = trace.get("diff_pct")
        if diff_pct is None:
            peaks_text = "%.1f (-)" % peaks_area
        else:
            peaks_text = "%.1f (%+.1f%%)" % (peaks_area, float(diff_pct))
    conc_text = _fmt_conc(member.get("concentration"))
    # `lane.roi`: the member's band key within the window (`1+2`, or `roi` when empty)
    in_roi = trace.get("bands_in_roi") or []
    lane_band = "%d.%s" % (lane_no, ("+".join(str(i) for i in in_roi) if in_roi else "roi"))
    text = "%s  %s  %s  %s  %s  %s" % (lane_band, label, conc_text, area_text, peaks_text,
                                      ",".join(flags))
    return {"lane_band": lane_band, "label": label, "conc": conc_text,
            "mw": peaks_text, "area": area_text, "flags": ",".join(flags), "text": text,
            "color": member.get("color"), "linestyle": member.get("linestyle"),
            "roi": True, "peaks": peaks_text, "roi_label": roi_label}


def _band_legend_row(member, display, baseline, roi_label=None):
    """One compact legend-table row: lane.band, label, MW, flank area, flags."""
    if roi_label is not None:
        return _roi_legend_row(member, display, baseline, roi_label)
    lane_no = int(member["lane"])
    index = member.get("index")
    lane_band = str(lane_no) if index is None else "%d.%d" % (lane_no, int(index))
    if member.get("blank"):
        label = "(blank)"
    elif display and display != "Lane %d" % lane_no:
        label = display
    else:
        label = "Lane %d" % lane_no
    band = member.get("band") or {}
    mw = band.get("mw_kda")
    mw_text = "-" if mw is None else "%.1f" % float(mw)
    value = band.get("area_" + baseline)
    area_text = "-" if value is None else "%.1f" % float(value)
    flags = []
    if band.get("flat_top"):
        flags.append("flat")
    if band.get("clipped"):
        flags.append("clip")
    conc_text = _fmt_conc(member.get("concentration"))
    text = "%s  %s  %s  %s  %s  %s" % (lane_band, label, conc_text, mw_text,
                                      area_text, ",".join(flags))
    return {"lane_band": lane_band, "label": label, "conc": conc_text,
            "mw": mw_text, "area": area_text, "flags": ",".join(flags), "text": text,
            "color": member.get("color"), "linestyle": member.get("linestyle")}


def _legend_text(member, display, baseline):
    """One legend line: lane, band, English label, MW, area and notable flags."""
    trace = member["traces"][baseline]
    if member.get("blank"):
        text = "Lane %d (blank)" % member["lane"]
    else:
        text = "Lane %d b%d" % (member["lane"], member["index"])
    if display and not member.get("blank"):
        text += " (%s)" % display
    if trace.get("mw") is not None:
        text += " · %.1f kDa" % trace["mw"]
    value = trace.get("area")
    text += " · flank %s gray·cm" % ("-" if value is None else "%.1f" % value)
    flags = []
    if trace.get("clipped"):
        flags.append("!clipped")
    if trace.get("flat_top"):
        flags.append("flat top")
    if flags:
        text += " · " + ", ".join(flags)
    if trace.get("notes") and not member.get("blank"):
        text += " · " + trace["notes"][0]
    return text


def _tile_subtitle(tile, baseline):
    if tile["kind"] == "group":
        lanes = len({m["lane"] for m in tile["members"]})
        text = "%d trace%s · %d lane%s" % (
            len(tile["members"]), "" if len(tile["members"]) == 1 else "s",
            lanes, "" if lanes == 1 else "s")
    else:
        count = len(tile["members"])
        text = "%d band%s" % (count, "" if count == 1 else "s") if count else "no bands"
    text += " · baseline flank"
    if isinstance(tile.get("roi"), dict):
        text += " · ROI %s" % tile["roi"]["label"]
    return text


def band_layout(dens, baseline="flank", lanes=None, cols=2, width=1120, groups=None, *,
                roi=None):
    """Geometry and trace data for plot-bands.

    Returns a dict with the canvas size, one entry per *tile* (a lane or a named group), the
    pixel box of the tile's flank sub-panel and the extracted local traces.  A tile contains
    exactly one plot (flank is the only baseline since ep-30o).

    ``roi`` (§5.1): ``None`` inherits ``dens["roi"]``; ``False`` forces the classic per-band
    view; a region dict switches every tile to the continuous ROI trace over the resolved
    ``[y0, y1]`` window.
    """
    cols, width = _check_options(baseline, cols, width)
    region = _region_active_roi(dens, roi)
    roi_active = region is not None
    roi_win = None
    roi_span = None
    if roi_active:
        win = _region_window(dens, region)
        roi_win = win
        y0, y1 = win
        context = max(0.20, min(0.45, 0.25 * (y1 - y0)))
        roi_span = (y0 - context, y1 + context)
        top_label, bottom_label = _roi_span_ends(region)
        if top_label is None:
            top_label = densitometry.roi._fmt_bound(y0) + " cm"
        if bottom_label is None:
            bottom_label = densitometry.roi._fmt_bound(y1) + " cm"
        roi_span = {"window": (y0, y1), "context": context, "clip": roi_span,
                    "labels": (_safe_ascii(top_label, 24),
                               _safe_ascii(bottom_label, 24)),
                    "label": _safe_ascii(region.get("label") or "", 40),
                    "mode": region.get("mode")}
    tiles = _normalize_groups(dens, groups, baseline, lanes, roi_active=roi_active)
    n_tiles = len(tiles)
    rows = (n_tiles + cols - 1) // cols

    tile_w = (width - 2.0 * MARGIN - (cols - 1) * COL_GAP) / float(cols)
    axes_w = tile_w - GUTTER - RIGHT_PAD
    if axes_w < TRACE_MIN_WIDTH:
        raise ValueError("width %d 下无法绘制 %d 列（每列只剩 %.0f px，请增大 --width "
                         "或减少 --cols）" % (width, cols, axes_w))

    # one y scale for every trace: comparing standards with samples only means something when
    # the zero line and the vertical scale are shared.
    all_lane_numbers = []
    for tile in tiles:
        for m in tile["members"]:
            if m["lane"] not in all_lane_numbers:
                all_lane_numbers.append(m["lane"])
    colors = _lane_color_map(all_lane_numbers)
    flank_cm = _roi_flank_cm(dens) if roi_active else None

    def _tile_x_range(tile):
        """Local x limits: union of this tile's band contexts, no full profile."""
        if roi_active:
            # §5.2: [y0 - ctx, y1 + ctx] clamped to the tile's lane profile span, so adjacent
            # non-target bands and the dye front outside the window stay visible for visual QC.
            ys = []
            for member in tile["members"]:
                ys.extend(float(v) for v in member["lane_dict"]["profile"]["y_cm"])
            lo, hi = (min(ys), max(ys)) if ys else roi_span["clip"]
            a, b = max(lo, roi_span["clip"][0]), min(hi, roi_span["clip"][1])
            if b <= a:                           # window outside every profile: show the window
                a, b = roi_span["clip"]
            return (a, b)
        xs = []
        for member in tile["members"]:
            xs.extend(_context_span(member["band"], member["lane"], baseline))
        if not xs:
            xs = [float(v) for v in tile["lane_dict"]["profile"]["y_cm"]]
        if not xs:
            return (0.0, 1.0)
        lo, hi = min(xs), max(xs)
        if hi <= lo:
            hi = lo + 0.01
        pad = max(0.005, 0.02 * (hi - lo))
        return (max(0.0, lo - pad), hi + pad)

    for tile in tiles:
        tile["x_range"] = _tile_x_range(tile)
        if roi_active:
            tile["roi"] = roi_span
    x_range = (min(t["x_range"][0] for t in tiles), max(t["x_range"][1] for t in tiles))

    # resolve members and traces before fixing the y range
    loose = []
    for tile in tiles:
        _assign_group_colors(tile)
        lane_seen = {}
        for m in tile["members"]:
            lane_no = m["lane"]
            lane = m["lane_dict"]
            display = _display_label(lane.get("label"))
            m["display"] = display
            if not m.get("color"):
                m["color"] = colors.get(lane_no, LANE_PALETTE[0])
            busy = lane_seen.get(lane_no, 0)
            lane_seen[lane_no] = busy + 1
            m["linestyle"] = ("-", "--", "-.", ":")[busy % 4]
            m["traces"] = {}
            if roi_active:
                roi_result = _roi_window_for(dens, lane, roi_win[0], roi_win[1], flank_cm)
                tr = _roi_trace(lane, lane_no, roi_result, roi_win[0], roi_win[1],
                                tile["x_range"][0], tile["x_range"][1])
            elif tile.get("kind") == "group":
                # Every member shares the tile-local x domain so no trace is cut short.
                trace_domain = tile["x_range"]
                tr = _trace_for(lane, lane_no, m["band"], m["index"], baseline,
                                tile["x_range"][0], tile["x_range"][1], domain=trace_domain)
            else:
                # Per member, not per band window: the trace does not wander through this
                # lane's other bands.
                span = _context_span(m["band"], lane_no, baseline)
                tr = _trace_for(lane, lane_no, m["band"], m["index"], baseline,
                                tile["x_range"][0], tile["x_range"][1], domain=span)
            tr["color"] = m["color"]
            tr["linestyle"] = m["linestyle"]
            m["traces"][baseline] = tr
            loose.append(tr)
    values = [v for tr in loose for v in tr["ink"]] or [0.0, 1.0]
    lo, hi = min(values), max(values)
    if hi - lo < 1e-9:
        lo, hi = lo - 1.0, hi + 1.0
    span = hi - lo
    y_lo, y_hi = lo - 0.06 * span, hi + 0.06 * span
    if y_lo > 0.0:
        y_lo = 0.0
    if y_hi < 0.0:
        y_hi = 0.0
    if y_hi - y_lo < 1e-9:
        y_hi = y_lo + 1.0
    y_range = (y_lo, y_hi)

    n_plots = 1
    sub_h = 200.0
    max_members = max([len(t["members"]) for t in tiles] + [1])
    legend_h = (LEGEND_PAD + LEGEND_HEADER_H + max_members * LEGEND_LINE_H + 6)
    tile_h = (TILE_HEADER_H + n_plots * sub_h + (n_plots - 1) * SUB_GAP
              + XLABEL_H + legend_h)
    height = int(round(2 * MARGIN + rows * tile_h + (rows - 1) * GAP_ROWS))

    plot_x0 = MARGIN + GUTTER
    plot_x1 = MARGIN + tile_w - RIGHT_PAD
    roi_label = roi_span["label"] if roi_active else None
    for k, tile in enumerate(tiles):
        col, row = k % cols, k // cols
        cx = MARGIN + col * (tile_w + COL_GAP)
        cy = MARGIN + row * (tile_h + GAP_ROWS)
        tile["cell"] = (cx, cy, tile_w, tile_h)
        tile["title"] = (tile["name"] if tile["kind"] == "group"
                         else _lane_header(tile["lane_dict"], _display_label(
                             tile["lane_dict"].get("label"))))
        if roi_active:
            tile["title"] += "  ·  ROI %s" % roi_label
        tile["subtitle"] = ""
        tile["legend_box"] = (cx + 4.0,
                              cy + TILE_HEADER_H + n_plots * sub_h
                              + (n_plots - 1) * SUB_GAP + XLABEL_H,
                              cx + tile_w - 4.0, cy + tile_h - 2.0)
        tile["plots"] = []
        top = cy + TILE_HEADER_H
        box = (plot_x0 + col * (tile_w + COL_GAP), top,
               plot_x1 + col * (tile_w + COL_GAP), top + sub_h)
        axes = TraceAxes(box, tile["x_range"], y_range)
        plot = {"baseline": baseline, "box": box, "axes": axes,
                "title": baseline, "x_range": tile["x_range"],
                "traces": [m["traces"][baseline] for m in tile["members"]]}
        if roi_active:
            plot["roi"] = roi_span
        tile["plots"].append(plot)
        tile["legend_rows"] = [_band_legend_row(m, m["display"], baseline, roi_label)
                               for m in tile["members"]]
        # Both names carry the SAME dict rows: _draw_band_legend reads row["color"] /
        # row["linestyle"]; `legend_text` is the flat-string view for callers that want text.
        tile["legend_lines"] = list(tile["legend_rows"])
        tile["legend_text"] = [row["text"] for row in tile["legend_rows"]]
        tile["traces"] = [m["traces"] for m in tile["members"]]

    title = ""
    params_line = ""
    legend = ""
    panels = {}
    axes_list = []
    for t_idx, tile in enumerate(tiles):
        for p_idx, plot in enumerate(tile["plots"]):
            panels[(t_idx, plot["baseline"])] = plot["axes"]
            axes_list.append(plot["axes"])
    return {
        "width": width, "height": height, "cols": cols, "rows": rows,
        "tile_w": tile_w, "tile_h": tile_h, "sub_h": sub_h,
        "margin": MARGIN, "title_h": TITLE_H, "baseline": baseline,
        "tiles": tiles, "panels": panels, "axes": axes_list,
        "x_range": x_range, "y_range": y_range,
        "lane_order": [m["lane"] for tile in tiles for m in tile["members"]],
        "title": title, "params_line": params_line, "legend": legend,
        "roi": roi_span if roi_active else None,
        "roi_region": region,
        "font": _font(),
    }


def _warn_lane_labels(tiles):
    """One LaneLabelWarning per affected lane in this render."""
    seen = set()
    for tile in tiles:
        for m in tile["members"]:
            lane_no = m["lane"]
            if lane_no in seen:
                continue
            seen.add(lane_no)
            label = m["lane_dict"].get("label")
            if isinstance(label, str) and label.strip() and not _is_english_label(label):
                msg = ("lane %d label %r is not English; drawn as 'Lane %d'"
                       % (lane_no, label, lane_no))
                warnings.warn_explicit(msg, LaneLabelWarning, __file__, 0, registry=None)


# --------------------------------------------------------------- plot-bands: drawing


def _style_trace_axes(ax, geo, show_y_label, show_x_label):
    """Common frame/ticks/grid styling for one local trace panel (readable at 1120 px)."""
    font = geo["font"]
    for spine in ax.spines.values():
        spine.set_color(_mcolor(GRID_RGB))
        spine.set_linewidth(0.8)
    ax.set_facecolor("white")
    ax.grid(True, axis="both", color=_mcolor(GRID_RGB), alpha=0.18,
            linewidth=0.5, linestyle=":")
    ax.set_axisbelow(True)
    ax.tick_params(axis="both", colors=_mcolor(MUTED_RGB), width=0.7,
                   length=3.0, labelsize=10, pad=3.0)
    for label in ax.get_xticklabels() + ax.get_yticklabels():
        label.set_fontproperties(_font_prop(TRACE_TICK_FONT, font))
        label.set_color(_mcolor(MUTED_RGB))
    if show_y_label:
        ax.set_ylabel("Baseline - gray (gray units)", color=_mcolor(MUTED_RGB),
                      fontproperties=_font_prop(TRACE_AXIS_FONT, font), labelpad=6)
    if show_x_label:
        ax.set_xlabel("Migration (cm)", color=_mcolor(MUTED_RGB),
                      fontproperties=_font_prop(TRACE_AXIS_FONT, font), labelpad=5)


def _draw_gaussian_component(ax, tr, color, x_range):
    """Overlay one fitted Gaussian component on a single-lane trace (§4.5).

    The trace's y values are the shared flank ramp minus gray — the very ink the fit was made
    on — so the component is drawn directly in trace coordinates.  Its ±3.5σ span is clipped to
    the panel's x range; a malformed user-edited ``deconv`` dict is skipped, never raised.
    """
    dec = tr.get("deconv")
    if not isinstance(dec, dict) or dec.get("model") != "gaussian":
        return
    try:
        amp = float(dec.get("amplitude"))
        mu = float(dec.get("mu_cm"))
        sd = float(dec.get("sigma_cm"))
    except (TypeError, ValueError):
        return
    if not (amp > 0.0 and sd > 0.0) or not math.isfinite(mu):
        return
    lo = max(x_range[0], mu - 3.5 * sd)
    hi = min(x_range[1], mu + 3.5 * sd)
    if hi <= lo:
        return
    steps = max(24, min(200, int(round((hi - lo) / (sd / 10.0))) + 1))
    gx = [lo + (hi - lo) * k / (steps - 1.0) for k in range(steps)]
    gy = [amp * math.exp(-0.5 * ((x - mu) / sd) ** 2) for x in gx]
    ax.plot(gx, gy, color=color, linewidth=1.15, linestyle=(0, (4, 2)), alpha=0.95, zorder=3.4)


def _draw_roi_overlay(ax, geo, roi):
    """The once-per-panel ROI backdrop: translucent span over [y0, y1] plus boundary rules.

    Drawn in every tile (lane or group): the span shading marks the integrated window from zero
    to the trace; the dashed rules mark its exact edges with compact ASCII edge labels at the
    top of the panel (the white label plate keeps them readable over traces).
    """
    y0, y1 = roi["window"]
    ax.axvspan(y0, y1, color=_mcolor(FLANK_RGB), alpha=0.08, zorder=1.1, linewidth=0)
    for boundary, label, align in ((y0, roi["labels"][0], "left"),
                                   (y1, roi["labels"][1], "right")):
        ax.axvline(boundary, color=_mcolor(FLANK_RGB), linestyle="--", linewidth=1.1,
                   alpha=0.85, zorder=2.6)
        ax.text(boundary, 0.985, " %s " % label, transform=ax.get_xaxis_transform(),
                ha=align, va="top", color=_mcolor(TEXT_RGB),
                fontproperties=_font_prop(TRACE_TICK_FONT, geo["font"]), zorder=7,
                bbox={"facecolor": "white", "edgecolor": "none", "alpha": 0.78, "pad": 0.6})


def _draw_band_plot(fig, geo, tile, plot, show_y_label, show_x_label):
    """Draw one tile's flank sub-panel.

    Individual lane tiles keep the signed window fill; grouped overlays deliberately drop
    fills so several concentration traces stay readable, but keep the lines, peak dots,
    same-colour integration endpoint ticks and zero line.  Coolwarm's midpoint is nearly
    white, so grouped lines/ticks get a thin dark backing stroke; the actual colormap colour
    stays on top and the table swatch uses the same colour.

    ROI mode (§5.2) replaces the per-band fill/dots/ticks with one span + dashed boundary
    rules per panel, the continuous ``ink_roi`` trace (filled inside [y0, y1] on lane tiles),
    and solid/hollow band dots inside/outside the window.
    """
    ax = fig.add_axes(_fig_rect(plot["box"], geo["width"], geo["height"]))
    ax.set_xlim(plot["x_range"])
    ax.set_ylim(geo["y_range"])
    ax.set_autoscale_on(False)
    _style_trace_axes(ax, geo, show_y_label, show_x_label)
    ax.text(0.010, 0.96, "Flank", transform=ax.transAxes, ha="left", va="top",
            color=_mcolor(FLANK_RGB),
            fontproperties=_font_prop(TRACE_PANEL_FONT, geo["font"]), zorder=6,
            bbox={"facecolor": "white", "edgecolor": "none", "alpha": 0.68, "pad": 1.0})
    ax.axhline(0.0, color=_mcolor(ZERO_RGB), linewidth=1.0, zorder=1.4)
    grouped = tile.get("kind") == "group"
    roi = plot.get("roi")
    if isinstance(roi, dict):
        _draw_roi_overlay(ax, geo, roi)
        w0, w1 = roi["window"]
        for tr in plot["traces"]:
            color = _mcolor(tr["color"])
            xs, ys = tr["x"], tr["ink"]
            if not grouped:
                inside = [(w0 - 1e-9 <= x <= w1 + 1e-9) for x in xs]
                ax.fill_between(xs, 0.0, ys,
                                where=[inside[k] and v >= 0.0 for k, v in enumerate(ys)],
                                interpolate=True, color=color, alpha=0.26, linewidth=0,
                                zorder=1.8)
                ax.fill_between(xs, 0.0, ys,
                                where=[inside[k] and v < 0.0 for k, v in enumerate(ys)],
                                interpolate=True, color=color, alpha=0.12, linewidth=0,
                                zorder=1.7)
            if grouped:
                ax.plot(xs, ys, color=_mcolor((38, 38, 38)), linewidth=3.5,
                        alpha=0.42, linestyle=tr["linestyle"], solid_capstyle="round",
                        zorder=2.9)
            ax.plot(xs, ys, color=color, linewidth=1.7, linestyle=tr["linestyle"],
                    solid_capstyle="round", zorder=3)
            for (ax0, ay0), (ax1, ay1) in tr.get("flank_line") or []:
                ax.plot([ax0, ax1], [ay0, ay1], color=_mcolor(FLANK_RGB),
                        linewidth=1.3, linestyle=(0, (4, 2)), alpha=0.9, zorder=2.2)
            for px, py in tr.get("dots_in") or []:
                ax.plot([px], [py], marker="o", markersize=4.5, color=color,
                        markeredgecolor=_mcolor((42, 42, 42)) if grouped else "white",
                        markeredgewidth=0.9 if grouped else 0.7, zorder=4)
            for px, py in tr.get("dots_out") or []:
                ax.plot([px], [py], marker="o", markersize=4.2,
                        markerfacecolor="none", markeredgecolor=_mcolor(MUTED_RGB),
                        markeredgewidth=0.9, alpha=0.85, zorder=4)
        # tick sets: always include zero in the y ticks.
        yticks = sorted(set([0.0] + [v for v in _ticks(geo["y_range"][0], geo["y_range"][1], 4)]))
        yticks = [v for v in yticks if geo["y_range"][0] - 1e-9 <= v <= geo["y_range"][1] + 1e-9]
        ax.set_yticks(yticks)
        ax.set_yticklabels([_eqnum(v, 0 if abs(v) >= 10 else 1) for v in yticks])
        xticks = _ticks(plot["x_range"][0], plot["x_range"][1], 5)
        ax.set_xticks(xticks)
        if show_x_label:
            ax.set_xticklabels([_eqnum(v, 2 if (plot["x_range"][1] - plot["x_range"][0]) < 10
                                       else 1) for v in xticks])
        else:
            ax.tick_params(axis="x", labelbottom=False)
        for label in ax.get_xticklabels() + ax.get_yticklabels():
            label.set_fontproperties(_font_prop(TRACE_TICK_FONT, geo["font"]))
            label.set_color(_mcolor(MUTED_RGB))
        ax.set_xlim(plot["x_range"])
        return
    if not grouped:
        # Peak clusters share one outer-flank ramp and split at the real valley (ep-adl.1): mark
        # the shared valley row with a faint vertical rule, once per boundary even though the two
        # neighbouring bands both carry a split tag (window end of the left band, start of the right).
        seen = set()
        for tr in plot["traces"]:
            bounds = []
            if "split_valley_down" in tr["notes"]:
                bounds.append(tr["window"][1])
            if "split_valley_up" in tr["notes"]:
                bounds.append(tr["window"][0])
            for x in bounds:
                key = round(x, 6)
                if key in seen:
                    continue
                seen.add(key)
                ax.vlines([x], geo["y_range"][0], geo["y_range"][1],
                          color=_mcolor(MUTED_RGB), linewidth=0.8, linestyles=(0, (2, 3)),
                          alpha=0.55, zorder=1.2)
    for tr in plot["traces"]:
        color = _mcolor(tr["color"])
        w0, w1 = tr["window"]
        xs, ys = tr["x"], tr["ink"]
        if not grouped:
            inside = [(w0 - 1e-9 <= x <= w1 + 1e-9) for x in xs]
            ax.fill_between(xs, 0.0, ys,
                            where=[inside[k] and v >= 0.0 for k, v in enumerate(ys)],
                            interpolate=True, color=color, alpha=0.24, linewidth=0, zorder=1.8)
            ax.fill_between(xs, 0.0, ys,
                            where=[inside[k] and v < 0.0 for k, v in enumerate(ys)],
                            interpolate=True, color=color, alpha=0.12, linewidth=0, zorder=1.7)
        if grouped:
            # A coolwarm midpoint is ~RGB(221,220,220): nearly invisible on white.  The
            # dark backing is only a visibility aid; the visible stroke remains the true
            # colormap colour.
            ax.plot(xs, ys, color=_mcolor((38, 38, 38)), linewidth=3.5,
                    alpha=0.42, linestyle=tr["linestyle"], solid_capstyle="round",
                    zorder=2.9)
        ax.plot(xs, ys, color=color, linewidth=1.7, linestyle=tr["linestyle"],
                solid_capstyle="round", zorder=3)
        for (ax0, ay0), (ax1, ay1) in tr.get("flank_line") or []:
            ax.plot([ax0, ax1], [ay0, ay1], color=_mcolor(FLANK_RGB),
                    linewidth=1.3, linestyle=(0, (4, 2)), alpha=0.9, zorder=2.2)
        if not grouped:
            _draw_gaussian_component(ax, tr, color, plot["x_range"])
        tick_h = max(0.35, 0.035 * (geo["y_range"][1] - geo["y_range"][0]))
        if grouped:
            ax.vlines([w0, w1], -tick_h, tick_h, color=_mcolor((38, 38, 38)),
                      linewidth=2.4, linestyles=(0, (3, 2)), alpha=0.38, zorder=2.4)
        ax.vlines([w0, w1], -tick_h, tick_h, color=color, linewidth=1.0,
                  linestyles=(0, (3, 2)), alpha=0.85, zorder=2.5)
        px, py = tr["peak"]
        ax.plot([px], [py], marker="o", markersize=4.5, color=color,
                markeredgecolor=_mcolor((42, 42, 42)) if grouped else "white",
                markeredgewidth=0.9 if grouped else 0.7, zorder=4)
    # tick sets: always include zero in the y ticks.
    yticks = sorted(set([0.0] + [v for v in _ticks(geo["y_range"][0], geo["y_range"][1], 4)]))
    yticks = [v for v in yticks if geo["y_range"][0] - 1e-9 <= v <= geo["y_range"][1] + 1e-9]
    ax.set_yticks(yticks)
    ax.set_yticklabels([_eqnum(v, 0 if abs(v) >= 10 else 1) for v in yticks])
    xticks = _ticks(plot["x_range"][0], plot["x_range"][1], 5)
    ax.set_xticks(xticks)
    if show_x_label:
        ax.set_xticklabels([_eqnum(v, 2 if (plot["x_range"][1] - plot["x_range"][0]) < 10 else 1)
                            for v in xticks])
    else:
        ax.tick_params(axis="x", labelbottom=False)
    for label in ax.get_xticklabels() + ax.get_yticklabels():
        label.set_fontproperties(_font_prop(TRACE_TICK_FONT, geo["font"]))
        label.set_color(_mcolor(MUTED_RGB))
    # Keep the published pixel layout exact even if a tick sits just outside the range.
    ax.set_xlim(plot["x_range"])


def _draw_band_header(fig, geo, tile):
    """One group/lane heading above a tile; no filename or explanatory page header."""
    cx, cy, tw, _th = tile["cell"]
    _fig_text(fig, cx + 4.0, cy + 24.0, tile["title"], HEADER_FONT, TEXT_RGB,
              va="center", font=geo["font"], clip_width=tw - 10.0)


def _draw_band_legend(fig, geo, tile, baseline="flank"):
    """Compact table under a tile: lane.band, label, MW, flank area, flags."""
    lx0, ly0, lx1, _ly1 = tile["legend_box"]
    from matplotlib.lines import Line2D
    rule = Line2D([lx0 / geo["width"], lx1 / geo["width"]],
                  [1.0 - ly0 / geo["height"], 1.0 - ly0 / geo["height"]],
                  transform=fig.transFigure, color=_mcolor(GRID_RGB),
                  linewidth=0.7, zorder=5)
    fig.add_artist(rule)
    rows = tile.get("legend_rows") or tile.get("legend_lines") or []
    roi_mode = bool(rows) and all(isinstance(row, dict) and row.get("roi") for row in rows)
    if not rows:
        _fig_text(fig, lx0 + 4.0, ly0 + LEGEND_PAD + 10.0,
                  "no ROI traces" if isinstance(tile.get("roi"), dict) else "no bands measured",
                  TRACE_TICK_FONT, MUTED_RGB, va="center", font=geo["font"])
        return
    width = max(1.0, lx1 - lx0)
    has_conc = all(bool(row.get("conc")) for row in rows)
    x_lane = lx0 + 18.0
    x_label = lx0 + (58.0 if has_conc else 72.0)
    x_conc = lx0 + 0.40 * width
    x_mw = lx0 + (0.51 if has_conc else 0.50) * width
    x_area = lx0 + 0.69 * width
    x_flags = lx0 + 0.92 * width
    if roi_mode:
        # ROI table: lane, label, [conc], peaks (d%), ROI area, flags
        x_lane = lx0 + 16.0
        x_label = lx0 + (60.0 if has_conc else 74.0)
        x_conc = lx0 + 0.27 * width
        x_mw = lx0 + (0.40 if has_conc else 0.44) * width
        x_area = lx0 + (0.68 if has_conc else 0.72) * width
        x_flags = lx0 + 0.895 * width
    hy = ly0 + LEGEND_PAD + 10.0
    header_size = 16
    area_header = "area (gray·cm)"
    if _text_width(geo["font"], header_size, area_header) > x_flags - x_area - 4.0:
        area_header = "area"
    header_cells = [("lane", x_lane, 38.0),
                    ("label", x_label, (x_conc if has_conc else x_mw) - x_label - 6.0)]
    if has_conc:
        header_cells.append(("conc", x_conc, x_mw - x_conc - 4.0))
    if roi_mode:
        roi_header = "ROI area"
        peaks_header = "peaks (d%)"
        if _text_width(geo["font"], header_size, roi_header) > x_flags - x_area - 4.0:
            roi_header = "ROI"
        header_cells.extend([
            (peaks_header, x_mw, x_area - x_mw - 4.0),
            (roi_header, x_area, x_flags - x_area - 4.0),
            ("flags", x_flags, lx1 - x_flags)])
    else:
        header_cells.extend([
            ("MW (kDa)", x_mw, x_area - x_mw - 4.0),
            (area_header, x_area, x_flags - x_area - 4.0),
            ("flags", x_flags, lx1 - x_flags)])
    for text, x, clip in header_cells:
        _fig_text(fig, x, hy, text, header_size, MUTED_RGB, va="center",
                  font=geo["font"], clip_width=max(0.0, clip))
    first = ly0 + LEGEND_PAD + LEGEND_HEADER_H + LEGEND_LINE_H / 2.0
    grouped = tile.get("kind") == "group"
    for i, row in enumerate(rows):
        cy = first + i * LEGEND_LINE_H
        if grouped:
            backing = Line2D([lx0 / geo["width"], (lx0 + 13.0) / geo["width"]],
                             [1.0 - cy / geo["height"], 1.0 - cy / geo["height"]],
                             transform=fig.transFigure, color=_mcolor((38, 38, 38)),
                             linewidth=3.6, alpha=0.42, linestyle=row["linestyle"],
                             zorder=5.5)
            fig.add_artist(backing)
        swatch = Line2D([lx0 / geo["width"], (lx0 + 13.0) / geo["width"]],
                        [1.0 - cy / geo["height"], 1.0 - cy / geo["height"]],
                        transform=fig.transFigure, color=_mcolor(row["color"]),
                        linewidth=2.2, linestyle=row["linestyle"], zorder=6)
        fig.add_artist(swatch)
        _fig_text(fig, x_lane, cy, row["lane_band"], TRACE_TICK_FONT, TEXT_RGB,
                  va="center", font=geo["font"])
        if has_conc:
            _fig_text(fig, x_conc, cy, row["conc"], TRACE_TICK_FONT, TEXT_RGB,
                      va="center", font=geo["font"],
                      clip_width=max(0.0, x_mw - x_conc - 4.0))
        if roi_mode:
            label_right = (x_conc if has_conc else x_mw) - 8.0
            _fig_text(fig, x_label, cy, row["label"], TRACE_TICK_FONT, TEXT_RGB,
                      va="center", font=geo["font"],
                      clip_width=max(0.0, label_right - x_label))
            _fig_text(fig, x_mw, cy, row["peaks"], TRACE_TICK_FONT, TEXT_RGB,
                      va="center", font=geo["font"], clip_width=max(0.0, x_area - x_mw - 6.0))
            _fig_text(fig, x_area, cy, row["area"], TRACE_TICK_FONT, TEXT_RGB,
                      va="center", font=geo["font"], clip_width=max(0.0, x_flags - x_area - 6.0))
        else:
            _fig_text(fig, x_label, cy, row["label"], TRACE_TICK_FONT, TEXT_RGB,
                      va="center", font=geo["font"],
                      clip_width=max(0.0, (x_conc if has_conc else x_mw) - x_label - 8.0))
            _fig_text(fig, x_mw, cy, row["mw"], TRACE_TICK_FONT, TEXT_RGB,
                      va="center", font=geo["font"], clip_width=max(0.0, x_area - x_mw - 6.0))
            _fig_text(fig, x_area, cy, row["area"], TRACE_TICK_FONT, TEXT_RGB,
                      va="center", font=geo["font"], clip_width=max(0.0, x_flags - x_area - 6.0))
        _fig_text(fig, x_flags, cy, row["flags"], TRACE_TICK_FONT, MUTED_RGB,
                  va="center", font=geo["font"], clip_width=max(0.0, lx1 - x_flags))


def _draw_bands_title(fig, geo):
    """Title, run parameters and the general legend in the top margin."""
    _fig_text(fig, MARGIN, MARGIN + 2.0, geo["title"], TITLE_FONT, TEXT_RGB,
              va="top", font=geo["font"], clip_width=geo["width"] - 2 * MARGIN)
    _fig_text(fig, MARGIN, MARGIN + 34.0, geo["params_line"], PARAMS_FONT, MUTED_RGB,
              va="top", font=geo["font"], clip_width=geo["width"] - 2 * MARGIN)
    _fig_text(fig, MARGIN, MARGIN + 60.0, geo["legend"], LEGEND_FONT, MUTED_RGB,
              va="top", font=geo["font"], clip_width=geo["width"] - 2 * MARGIN)


def plot_bands(dens, out, baseline="flank", lanes=None, cols=2, width=1120, *, groups=None,
               roi=None):
    """Render dens.json as local band-peak traces → (width, height).

    ``groups=None`` preserves the lane view: one tile per selected lane, all of that lane's
    bands.  ``groups`` is an ordered sequence of ``(english_name, members)`` and overlays the
    selected bands in one tile per group.  A member is ``(lane, band_or_None)`` or
    ``(lane, band_or_None, concentration)``; concentrations must be nonnegative finite
    numbers given for every member of a group or for none of them.  Numeric concentrations
    use Matplotlib's actual ``coolwarm`` colour map normalized within that group and shown
    in the compact table's ``conc`` column; groups without values use member order and make
    no numerical scale claim.  Group overlays keep the traces, peak dots, same-colour
    integration endpoint ticks and AUC table, but no area fill; individual lane tiles keep
    the signed area shading.  ``baseline`` must be ``"flank"`` (the only baseline since
    ep-30o); ``--cols`` counts tiles.

    ``roi`` (§5.1): ``None`` inherits ``dens["roi"]`` when the dens was measured with an
    interval; ``False`` forces the classic per-band picture even when ``dens["roi"]`` exists
    (``--no-roi``); a region dict (``parse_roi_flag`` / ``dens["roi"]`` / ``curve["region"]``)
    draws the continuous ROI view over its resolved ``[y0, y1]`` window (§5.2).  In ROI mode
    a member band may be ``None`` or ``"roi"`` on any lane, including one with no detected
    bands.

    The returned tuple is the actual PNG size.  Output validation and the non-English lane
    warning follow the module docstring; no report file is read or written.
    """
    Figure, FigureCanvasAgg = _load_mpl()
    target = _check_out(out)
    geo = band_layout(dens, baseline=baseline, lanes=lanes, cols=cols, width=width,
                      groups=groups, roi=roi)
    _warn_lane_labels(geo["tiles"])
    fig = Figure(figsize=(geo["width"] / float(DPI), geo["height"] / float(DPI)), dpi=DPI)
    FigureCanvasAgg(fig)
    fig.patch.set_facecolor("white")
    for tile in geo["tiles"]:
        _draw_band_header(fig, geo, tile)
        for p_idx, plot in enumerate(tile["plots"]):
            _draw_band_plot(fig, geo, tile, plot,
                            show_y_label=(p_idx == 0),
                            show_x_label=(p_idx == len(tile["plots"]) - 1))
        _draw_band_legend(fig, geo, tile, baseline)
    w, h = _save_png(fig, geo["width"], geo["height"], target)
    fig.clear()
    return w, h
