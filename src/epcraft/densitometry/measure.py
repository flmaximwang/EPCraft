"""
measure — §4.2-§4.4: report v2 (fig.mw.json) → dens.json.

One measured lane carries the profile it came from, the flank baseline's area and window, and the
flags (§4.3); `measure` only selects the lanes and builds the file around them.  The report's
top-hat `baseline` is still what seeds the window, but it is no longer a second measured baseline.
"""

import math

from .contracts import FLANK_CM, KIND, MIN_INK, REPORT_PATH_KEY, SMOOTH_CM, UNITS, VERSION, WINDOW_TEXT
from .values import _dy, _nearest, _num, _rows_in, _runs
from .bands import (_flank_levels, _peak_in, _ramp_at, _ramp_dict, _valley_index, _walk,
                    _walk_down, _walk_up, area_of, peak_clusters, smooth)
from .deconv import fit_gaussians
from .roi import (measure_roi_lane, parse_roi_flag, region_for_output, resolve_region_window,
                  round_roi_result)

def _select_lanes(lanes_all, by_no, lanes, include_marker, include_trimmed):
    """Lane numbers to measure (ruling R8): --lanes replaces the default, the flags extend it."""
    if lanes is not None:
        wanted = sorted({int(v) for v in lanes})
        if not wanted:
            raise RuntimeError("measure：lanes 列表是空的（省略它 = 用默认选择）")
        missing = [v for v in wanted if v not in by_no]
        if missing:
            raise RuntimeError("measure：报告里没有泳道 %s（报告有 1–%d）" % (_runs(missing), max(by_no)))
        return wanted
    default = [int(ln["lane"]) for ln in lanes_all if not ln.get("marker") and not ln.get("trimmed")]
    extra = []
    if include_marker:
        extra += [int(ln["lane"]) for ln in lanes_all if ln.get("marker")]
    if include_trimmed:
        extra += [int(ln["lane"]) for ln in lanes_all if ln.get("trimmed")]
    selected = sorted(set(default) | set(extra))
    if not selected:
        raise RuntimeError("measure：没有可测的泳道（默认跳过 marker 与 trimmed）；"
                           "用 --lanes 指定，或加 --include-marker / --include-trimmed")
    return selected


def _lanes_text(selected, lanes_all):
    """Derive params.lanes from what was measured vs the report — it cannot disagree with the array."""
    all_nos = sorted(int(ln["lane"]) for ln in lanes_all)
    sample = sorted(int(ln["lane"]) for ln in lanes_all if not ln.get("marker") and not ln.get("trimmed"))
    if selected == all_nos:
        return "all lanes"
    if selected == sample:
        return "all sample lanes, trimmed and marker excluded"
    return "lanes " + _runs(selected)


def _invisible_note(no, index, min_ink):
    """One Chinese sentence per invisible case (R7); the ASCII tag stays in band.notes."""
    return ("泳道 %d 的带 %d 的平滑墨量在 flank 基线上 ≤ min_ink（%g 灰度级），窗口按带宽取"
            % (no, index, min_ink))


def _cm(value):
    """A y position for a Chinese note: 4 dp, trailing zeros trimmed (0.7413, 1.131, 0.9)."""
    return ("%.4f" % value).rstrip("0").rstrip(".")


def _cluster_note(no, first, last, left_y, right_y, valleys):
    """One Chinese sentence per multi-band peak cluster (shared outer flank + valley split)."""
    where = "、".join("%s" % _cm(v) for v in valleys)
    return ("泳道 %d 的 %d 带峰簇（带 %d–%d）共用一条外侧 flank 基线（窗口 %s–%s cm），"
            "在谷底 %s cm 处竖直分割"
            % (no, last - first + 1, first + 1, last + 1, _cm(left_y), _cm(right_y), where))


def _deconv_note(no, size, r2):
    """One Chinese sentence per cluster whose areas come from the Gaussian fit (§4.5)."""
    return ("泳道 %d 的 %d 带峰簇用多高斯解卷积拟合（r² = %.3f），各带面积取拟合分量在"
            "同一积分网格上的梯形积分" % (no, size, r2))


def _deconv_fallback_note(no, size, r2, converged):
    """The safe fallback: poor / non-converged fit keeps the valley drop (§4.5)."""
    why = "拟合未收敛" if not converged else "r² < 0.80"
    return ("泳道 %d 的 %d 带峰簇的高斯解卷积拟合欠佳（r² = %.3f，%s），已回退到谷底竖直"
            "分割面积" % (no, size, r2, why))


def _deconv_saturation_note(no, size):
    """Saturation caution: a clipped / flat-topped peak is not Gaussian (§4.5)."""
    return ("泳道 %d 的 %d 带峰簇含饱和带（clipped / flat_top），高斯解卷积假定峰形未饱和，"
            "解卷积面积可能偏低" % (no, size))



def _saturation(gray, y, y0, y1, min_ink):
    """§4.4 saturation flags of one integration window → (clipped, flat_top)."""
    a_win, b_win = _rows_in(y, y0, y1)
    rows = gray[a_win:b_win + 1] if b_win >= a_win else []
    clipped = any(v <= 8.0 for v in rows)
    flat_top = len(rows) >= 3 and sum(1 for v in rows if v <= min(rows) + 1.0) >= 3
    return clipped, flat_top


def _measure_single(lane_no, bands, band_ys, index, y, gray, base, sm_g, dy, half, af, warped,
                    flank_cm, min_ink, notes):
    """One band measured on its OWN flank ramp — the pre-cluster code, kept bit for bit (§4.2-§4.3).

    A singleton peak cluster takes exactly this path, so every single-peak / well-separated lane
    keeps its old windows and areas.
    """
    b = bands[index - 1]
    y_band = band_ys[index - 1]
    y_up = (band_ys[index - 2] + y_band) / 2.0 if index >= 2 else y[0]
    y_dn = (y_band + band_ys[index]) / 2.0 if index < len(bands) else y[-1]
    i = _nearest(y, y_band)
    width = max(float(b.get("width_cm") or 0.0), 2.0 * dy)

    # (1) seed window: walk on the report's top-hat ink (§4.2, R7 order).  This window no
    # longer has an area of its own — it only feeds _flank_levels and the flank fallback.
    inv = []
    if sm_g[i] <= min_ink:
        y0g, y1g = y_band - width / 2.0, y_band + width / 2.0
    else:
        i0g, i1g, _up_g, _dn_g = _walk(y, sm_g, i, y_up, y_dn, min_ink)
        y0g, y1g = y[i0g], y[i1g]

    # (2) flank ramp from the seed window, then its own walk on ink_flank (§4.3)
    left, right = _flank_levels(y, gray, y0g, y1g, y_up, y_dn, flank_cm, base)
    ramp = _ramp_dict(left, right)
    ink_f = [_ramp_at(ramp, value) - gray[k] for k, value in enumerate(y)]
    sm_f = smooth(ink_f, half)
    w_ink_f = [ink_f[k] * af[k] for k in range(len(y))] if af else ink_f
    if sm_f[i] <= min_ink:
        y0f, y1f = y_band - width / 2.0, y_band + width / 2.0
        up_f = dn_f = None
        inv.append("flank")
    else:
        i0f, i1f, up_f, dn_f = _walk(y, sm_f, i, y_up, y_dn, min_ink)
        y0f, y1f = y[i0f], y[i1f]
    area_f = area_of(y, w_ink_f, y0f, y1f)
    peak_f = _peak_in(y, w_ink_f, y0f, y1f)

    # (3) tags (fixed ASCII vocabulary, R7) and their Chinese sentences — flank window only
    tags = ["warped"] if warped else []
    if inv:
        tags.append("invisible")
        notes.append(_invisible_note(lane_no, index, min_ink))
    up_stop = "end" if up_f == "end" else ("mid" if up_f == "mid" else None)
    dn_stop = "end" if dn_f == "end" else ("mid" if dn_f == "mid" else None)
    if up_stop == "end":
        tags.append("clamped_top")
        notes.append("泳道 %d 的带 %d 窗口贴到剖面上端" % (lane_no, index))
    elif up_stop == "mid":
        tags.append("clamped_mid_up")
        notes.append("泳道 %d 的带 %d 窗口贴到上方相邻带的中点" % (lane_no, index))
    if dn_stop == "end":
        tags.append("clamped_bottom")
        notes.append("泳道 %d 的带 %d 窗口贴到剖面下端" % (lane_no, index))
    elif dn_stop == "mid":
        tags.append("clamped_mid_down")
        notes.append("泳道 %d 的带 %d 窗口贴到下方相邻带的中点" % (lane_no, index))
    if not left[2]:
        tags.append("flank_fallback_left")
        notes.append("泳道 %d 的带 %d 左侧 flank 不足 2 行，取报告 top-hat 基线" % (lane_no, index))
    if not right[2]:
        tags.append("flank_fallback_right")
        notes.append("泳道 %d 的带 %d 右侧 flank 不足 2 行，取报告 top-hat 基线" % (lane_no, index))

    # (4) saturation flags: notes, never errors (§4.4)
    clipped, flat_top = _saturation(gray, y, y0f, y1f, min_ink)
    entry = {
        "index": index,
        "y_cm": _num(y_band, 4),
        "mw_kda": b.get("mw_kda"),
        "strongest": bool(b.get("strongest", False)),
        "peak_ink_flank": _num(peak_f, 2),
        "window_flank": [_num(y0f, 4), _num(y1f, 4)],
        "area_flank": _num(area_f, 3),
        "ramp": {"left": [_num(left[0], 4), _num(left[1], 2)],
                 "right": [_num(right[0], 4), _num(right[1], 2)],
                 "source": ramp["source"]},
        "clipped": clipped,
        "flat_top": flat_top,
        "notes": tags,
    }
    return entry, area_f


def _measure_cluster(lane_no, bands, band_ys, members, cluster_id, y, gray, base, sm_g, dy, half,
                     af, warped, flank_cm, min_ink, split, notes):
    """One multi-band peak cluster → entries sharing ONE outer-flank ramp, split at real valleys.

    The cluster's outer flanks are seeded on the report's top-hat ink (same walk as before, but
    clamped to the cluster's outer midpoints), one straight ramp is fitted through those flanks,
    the outer edges are re-walked on the resulting ink, and the interior boundaries are the actual
    minima of that ink — never the geometric midpoint.  The splits are exact rows, so the band
    areas add up to the cluster window's area.  Returns (entries, total_area).

    `split="gaussian"` additionally fits M Gaussian components on that same ink (§4.5) and
    replaces each band's valley area by its component's integral; a poor fit falls back to the
    valley drop unchanged.
    """
    first, last = members[0], members[-1]
    n = len(bands)

    def width_of(k):
        return max(float(bands[k].get("width_cm") or 0.0), 2.0 * dy)

    cluster_y_up = (band_ys[first - 1] + band_ys[first]) / 2.0 if first > 0 else y[0]
    cluster_y_dn = (band_ys[last] + band_ys[last + 1]) / 2.0 if last + 1 < n else y[-1]
    i_first = _nearest(y, band_ys[first])
    i_last = _nearest(y, band_ys[last])

    # (1) seed window: the cluster's OUTER flanks only, on the report's top-hat ink.
    inv_left = inv_right = False
    if sm_g[i_first] <= min_ink:
        y0_seed = band_ys[first] - width_of(first) / 2.0
        inv_left = True
    else:
        a, _stop = _walk_up(y, sm_g, i_first, cluster_y_up, min_ink)
        y0_seed = y[a]
    if sm_g[i_last] <= min_ink:
        y1_seed = band_ys[last] + width_of(last) / 2.0
        inv_right = True
    else:
        b, _stop = _walk_down(y, sm_g, i_last, cluster_y_dn, min_ink)
        y1_seed = y[b]

    # (2) ONE shared outer-flank ramp for the whole cluster, then the outer re-walk on its ink.
    left, right = _flank_levels(y, gray, y0_seed, y1_seed, cluster_y_up, cluster_y_dn, flank_cm, base)
    ramp = _ramp_dict(left, right)
    ink_f = [_ramp_at(ramp, value) - gray[k] for k, value in enumerate(y)]
    sm_f = smooth(ink_f, half)
    w_ink_f = [ink_f[k] * af[k] for k in range(len(y))] if af else ink_f
    if sm_f[i_first] <= min_ink:
        y0_c = band_ys[first] - width_of(first) / 2.0
        up_stop = None
        inv_left = True
    else:
        i0_c, up_stop = _walk_up(y, sm_f, i_first, cluster_y_up, min_ink)
        y0_c = y[i0_c]
    if sm_f[i_last] <= min_ink:
        y1_c = band_ys[last] + width_of(last) / 2.0
        dn_stop = None
        inv_right = True
    else:
        i1_c, dn_stop = _walk_down(y, sm_f, i_last, cluster_y_dn, min_ink)
        y1_c = y[i1_c]

    # (3) interior boundaries: the actual minima of the shared ink, on exact rows.
    valleys = []
    for pos in range(len(members) - 1):
        ia = _nearest(y, band_ys[members[pos]])
        ib = _nearest(y, band_ys[members[pos + 1]])
        iv = _valley_index(sm_f, ia, ib)
        peak_l = max(sm_f[ia:iv + 1]) if iv >= ia else sm_f[ia]
        peak_r = max(sm_f[iv:ib + 1]) if ib >= iv else sm_f[ib]
        floor = min(peak_l, peak_r)
        ratio = None if floor <= 0.0 else max(0.0, min(1.0, sm_f[iv] / floor))
        valleys.append((iv, ratio))

    notes.append(_cluster_note(lane_no, first, last, y0_c, y1_c, [y[iv] for iv, _r in valleys]))

    # (4) optional Gaussian deconvolution on that same shared ink (§4.5).  The valley areas stay
    #     the safe default: a fit that is not clearly good falls back to them unchanged.
    good = False
    deconv = None
    if split == "gaussian" and len(members) >= 2:
        try:
            deconv = fit_gaussians(y, ink_f, y0_c, y1_c,
                                   [band_ys[k] for k in members],
                                   [width_of(k) for k in members],
                                   area_factor=af if af else None)
        except ValueError:
            deconv = None
        if deconv is None:
            notes.append("泳道 %d 的 %d 带峰簇的样本不足以做高斯解卷积，已回退到谷底竖直"
                         "分割面积" % (lane_no, len(members)))
        else:
            good = bool(deconv["converged"] and deconv["r2"] >= 0.80
                        and all(math.isfinite(c["area"]) for c in deconv["components"]))
            if good:
                notes.append(_deconv_note(lane_no, len(members), deconv["r2"]))
            else:
                notes.append(_deconv_fallback_note(lane_no, len(members), deconv["r2"],
                                                   deconv["converged"]))
    saturated = False

    entries = []
    total = 0.0
    for pos, k in enumerate(members):
        index = k + 1
        left_y = y0_c if pos == 0 else y[valleys[pos - 1][0]]
        right_y = y1_c if pos == len(members) - 1 else y[valleys[pos][0]]
        area_valley = area_of(y, w_ink_f, left_y, right_y)
        area_f = area_valley
        comp = None
        if deconv is not None:
            comp = deconv["components"][pos]
            if good:
                area_f = comp["area"]
        peak_f = _peak_in(y, w_ink_f, left_y, right_y)
        tags = ["warped"] if warped else []
        tags.append("cluster_baseline")
        if deconv is not None:
            tags.append("deconv_gaussian" if good else "deconv_fallback")
        if pos > 0:
            tags.append("split_valley_up")
        if pos < len(members) - 1:
            tags.append("split_valley_down")
        if pos == 0 and inv_left:
            tags.append("invisible")
            notes.append(_invisible_note(lane_no, index, min_ink))
        if pos == len(members) - 1 and inv_right:
            if "invisible" not in tags:
                tags.append("invisible")
            notes.append(_invisible_note(lane_no, index, min_ink))
        if pos == 0 and up_stop == "end":
            tags.append("clamped_top")
            notes.append("泳道 %d 的带 %d 窗口贴到剖面上端" % (lane_no, index))
        elif pos == 0 and up_stop == "mid":
            tags.append("clamped_mid_up")
            notes.append("泳道 %d 的带 %d 窗口贴到上方相邻带的中点" % (lane_no, index))
        if pos == len(members) - 1 and dn_stop == "end":
            tags.append("clamped_bottom")
            notes.append("泳道 %d 的带 %d 窗口贴到剖面下端" % (lane_no, index))
        elif pos == len(members) - 1 and dn_stop == "mid":
            tags.append("clamped_mid_down")
            notes.append("泳道 %d 的带 %d 窗口贴到下方相邻带的中点" % (lane_no, index))
        if pos == 0 and not left[2]:
            tags.append("flank_fallback_left")
            notes.append("泳道 %d 的带 %d 左侧 flank 不足 2 行，取报告 top-hat 基线" % (lane_no, index))
        if pos == len(members) - 1 and not right[2]:
            tags.append("flank_fallback_right")
            notes.append("泳道 %d 的带 %d 右侧 flank 不足 2 行，取报告 top-hat 基线" % (lane_no, index))
        clipped, flat_top = _saturation(gray, y, left_y, right_y, min_ink)
        saturated = saturated or clipped or flat_top
        cluster = {
            "id": cluster_id,
            "size": len(members),
            "window": [_num(y0_c, 4), _num(y1_c, 4)],
            "valley_ratio_up": None if pos == 0 or valleys[pos - 1][1] is None
                                else _num(valleys[pos - 1][1], 3),
            "valley_ratio_down": None if pos == len(members) - 1 or valleys[pos][1] is None
                                 else _num(valleys[pos][1], 3),
        }
        entry = {
            "index": index,
            "y_cm": _num(band_ys[k], 4),
            "mw_kda": bands[k].get("mw_kda"),
            "strongest": bool(bands[k].get("strongest", False)),
            "peak_ink_flank": _num(peak_f, 2),
            "window_flank": [_num(left_y, 4), _num(right_y, 4)],
            "area_flank": _num(area_f, 3),
            "ramp": {"left": [_num(left[0], 4), _num(left[1], 2)],
                     "right": [_num(right[0], 4), _num(right[1], 2)],
                     "source": ramp["source"]},
            "clipped": clipped,
            "flat_top": flat_top,
            "notes": tags,
            "cluster": cluster,
        }
        if good:
            entry["deconv"] = {
                "model": "gaussian",
                "r2": _num(deconv["r2"], 4),
                "amplitude": _num(comp["amplitude"], 2),
                "mu_cm": _num(comp["mu_cm"], 4),
                "sigma_cm": _num(comp["sigma_cm"], 4),
                "area_valley": _num(area_valley, 3),
            }
        entries.append(entry)
        total += area_f
    if good and saturated:
        notes.append(_deconv_saturation_note(lane_no, len(members)))
    return entries, total


def _measure_lane(lane, flank_cm, min_ink, smooth_cm, split, notes, roi_window=None):
    """One report lane → one dens lane; clusters share a baseline, singletons keep the old path.

    `roi_window` = the gel-level `[y0, y1]` when a region flag was given: the measured lane also
    carries its continuous ROI integral under `roi` (§3.1/§3.3, rounded like the stored dict).
    """
    no = int(lane["lane"])
    prof = lane.get("profile")
    if not isinstance(prof, dict):
        raise RuntimeError("泳道 %d 没有 profile" % no)
    y = [float(v) for v in (prof.get("y_cm") or [])]
    gray = [float(v) for v in (prof.get("gray") or [])]
    base = [float(v) for v in (prof.get("baseline") or [])]
    if not y or len(y) != len(gray) or len(y) != len(base):
        raise RuntimeError("泳道 %d 的 profile 数组为空或长度不一致（y %d / gray %d / baseline %d）"
                           % (no, len(y), len(gray), len(base)))
    try:
        dy = _dy(y)
    except RuntimeError as e:
        raise RuntimeError("泳道 %d：%s" % (no, e))
    half = max(1, int(round(smooth_cm / dy))) if dy > 0 else 1
    ink_g = [base[k] - gray[k] for k in range(len(y))]
    sm_g = smooth(ink_g, half)
    # 非刚性拉直过的泳道带逐行面积因子 J（spec §4.2）：窗口行走仍用未加权的 smoothed ink
    # （min_ink 的灰度级语义不变），**积分**才乘 J，保证二维墨量守恒。
    af = [float(v) for v in (prof.get("area_factor") or [])]
    if af and len(af) != len(y):
        raise RuntimeError("泳道 %d 的 profile.area_factor 长度 %d 与 y_cm %d 不一致"
                           % (no, len(af), len(y)))
    warped = bool(af)

    raw_bands = lane.get("bands") or []
    if not isinstance(raw_bands, list):
        raise RuntimeError("泳道 %d 的 bands 不是列表" % no)
    bands = []
    for b in raw_bands:
        if not isinstance(b, dict) or "y_cm" not in b:
            raise RuntimeError("泳道 %d 里有带缺少 y_cm" % no)
        bands.append(b)
    bands.sort(key=lambda b: float(b["y_cm"]))
    band_ys = [float(b["y_cm"]) for b in bands]

    out_bands = []
    total_f = 0.0
    cluster_id = 0
    for members in peak_clusters(y, band_ys, sm_g, min_ink):
        if len(members) == 1:
            entry, area_f = _measure_single(no, bands, band_ys, members[0] + 1, y, gray, base,
                                           sm_g, dy, half, af, warped, flank_cm, min_ink, notes)
            out_bands.append(entry)
            total_f += area_f
        else:
            cluster_id += 1
            entries, area_f = _measure_cluster(no, bands, band_ys, members, cluster_id, y, gray,
                                               base, sm_g, dy, half, af, warped, flank_cm,
                                               min_ink, split, notes)
            out_bands.extend(entries)
            total_f += area_f

    label = lane.get("label")
    if warped:
        notes.append("泳道 %d 经过 2D 非刚性拉直重采样，峰面积已按逐行 Jacobian 面积因子补偿"
                     % no)
    profile = {"y_cm": list(prof.get("y_cm") or []),
               "gray": list(prof.get("gray") or []),
               "baseline_global": list(prof.get("baseline") or [])}
    # ep-3jv: a warped lane keeps its per-row Jacobian area factor so downstream ROI integrals
    # stay conservative (w_ink = ink·af); an unwarped profile keeps its exact old keys.
    if af:
        profile["area_factor"] = list(prof.get("area_factor") or [])
    out = {
        "lane": no,
        "label": label,
        "marker": bool(lane.get("marker")),
        "trimmed": bool(lane.get("trimmed")),
        "warped": warped,
        "noise": lane.get("noise"),
        "profile": profile,
        "bands": out_bands,
        "area_flank": _num(total_f, 3),
    }
    if roi_window is not None:
        y0, y1 = roi_window
        roi = measure_roi_lane(out, y0, y1, flank_cm, min_ink=min_ink)
        out["roi"] = round_roi_result(roi)
        for note in roi["notes"]:
            notes.append(note)
    return out


def measure(report, lanes=None, flank_cm=FLANK_CM, min_ink=MIN_INK, smooth_cm=SMOOTH_CM,
            *, include_marker=False, include_trimmed=False, split="valley",
            mw_range=None, y_range=None, rf_range=None):
    """Report v2 dict → dens.json dict (pure: no I/O; spec §4.4).

    `lanes=None` takes the default selection of ruling R8 (sample lanes: marker and trimmed
    excluded); an explicit list replaces it (those lanes are measured whatever their flags, and a
    lane that is not in the report is a RuntimeError).  `include_marker` / `include_trimmed` extend
    the **default** only — they are keyword-only extensions of the §4.1 signature, needed so the
    CLI flags cannot disagree with `params.lanes`.

    `split` is the cluster split rule (§4.5): "valley" (default, perpendicular drop at the real
    valley minimum — bit-identical to ep-adl.1) or "gaussian" (Levenberg-Marquardt multi-Gaussian
    deconvolution per multi-band cluster, with a safe valley-drop fallback).

  `mw_range` / `y_range` / `rf_range` (ep-3jv, docs/specs/roi-quantification.md §2.1/§4.1) are
  the three mutually exclusive interval flags as typed text (at most one): when given, `dens`
  gains a top-level `roi` (§2.5) and every measured lane a `roi` integral (§3.3), plus the
  flanks/15 % diagnostic notes.  No flag → the stored dict is byte-for-byte the old one.

    Bad parameters raise ValueError (flank_cm <= 0, min_ink < 0, smooth_cm <= 0, split other than
    valley / gaussian).  A bad region flag raises one Chinese RuntimeError.  source.report is the
    path `load_report` recorded (R6); a report dict built in memory carries "".
    """
    if isinstance(flank_cm, bool) or not math.isfinite(float(flank_cm)) or float(flank_cm) <= 0.0:
        raise ValueError("flank_cm 必须是有限正数（收到 %r）" % (flank_cm,))
    if isinstance(min_ink, bool) or not math.isfinite(float(min_ink)) or float(min_ink) < 0.0:
        raise ValueError("min_ink 必须是有限非负数（收到 %r）" % (min_ink,))
    if isinstance(smooth_cm, bool) or not math.isfinite(float(smooth_cm)) or float(smooth_cm) <= 0.0:
        raise ValueError("smooth_cm 必须是有限正数（收到 %r）" % (smooth_cm,))
    if split not in ("valley", "gaussian"):
        raise ValueError("split 只能是 \"valley\" 或 \"gaussian\"（收到 %r）" % (split,))
    if not isinstance(report, dict):
        raise RuntimeError("measure：报告不是 dict（收到 %s）" % type(report).__name__)
    lanes_all = report.get("lanes")
    if not isinstance(lanes_all, list) or not lanes_all:
        raise RuntimeError("measure：报告里没有 lanes 列表")
    by_no = {}
    for ln in lanes_all:
        if not isinstance(ln, dict):
            raise RuntimeError("measure：lanes 里有不是对象的条目")
        try:
            no = int(ln.get("lane"))
        except (TypeError, ValueError):
            raise RuntimeError("measure：泳道条目缺少整数 lane（收到 %r）" % (ln.get("lane"),))
        by_no[no] = ln

    selected = _select_lanes(lanes_all, by_no, lanes, include_marker, include_trimmed)
    region = parse_roi_flag(mw_range=mw_range, y_range=y_range, rf_range=rf_range)
    calibration = report.get("calibration")
    cal_points = calibration.get("points") if isinstance(calibration, dict) else None
    has_cal = isinstance(cal_points, list) and len(cal_points) > 0
    roi_window = None
    roi_out = None
    if region is not None:
        cal_dict = {"points": cal_points} if has_cal else None
        win = report.get("window")
        # One gel-level window for the whole dens (§2.3): all measured lanes share it (the
        # `y`-range overlap check is a gel-level check on the first measured profile, which
        # carries the report's uniform y).  A lane whose own profile misses the window then gets
        # the zero-area result with a note from `measure_roi_lane`, never an error.
        first = by_no[selected[0]] if selected else None
        prof0 = (first or {}).get("profile") or {}
        y0, y1 = resolve_region_window(region, calibration=cal_dict, window=win,
                                       y=prof0.get("y_cm"))
        roi_window = (y0, y1)
        roi_out = region_for_output(region, calibration=cal_dict, window=win,
                                    y=prof0.get("y_cm"))

    notes = []
    out_lanes = [_measure_lane(by_no[no], flank_cm, min_ink, smooth_cm, split, notes,
                               roi_window=roi_window)
                 for no in selected]

    source_report = report.get(REPORT_PATH_KEY)
    # back-compat (§4.5): "split" only appears when it is not the historical valley default, so
    # every dens.json written before the option existed (and every default run) is unchanged.
    params = {"flank_cm": _num(flank_cm, 4), "min_ink": _num(min_ink, 2),
              "smooth_cm": _num(smooth_cm, 4), "window": WINDOW_TEXT,
              "lanes": _lanes_text(selected, lanes_all)}
    if split != "valley":
        params["split"] = split
    source = {"report": source_report if isinstance(source_report, str) else "",
              "gel": dict(report.get("gel") or {}),
              "window": dict(report.get("window") or {}),
              "marker_lane": calibration.get("marker_lane") if isinstance(calibration, dict) else None}
    # ep-3jv §4.1: persist the calibration ONLY when the report carries calibration points; a
    # report without points (points: []) keeps the exact historical source key set.
    if has_cal:
        pts_out = []
        for pair in cal_points:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                continue
            try:
                pts_out.append([_num(pair[0], 4), _num(pair[1], 4)])
            except (TypeError, ValueError):
                continue
        if pts_out:
            source["calibration"] = {"method": calibration.get("method"),
                                     "marker_lane": calibration.get("marker_lane"),
                                     "points": pts_out}
    dens = {
        "version": VERSION,
        "kind": KIND,
        "units": dict(UNITS),
        "source": source,
        "params": params,
        "lanes": out_lanes,
        "notes": notes,
    }
    if roi_out is not None:
        dens["roi"] = roi_out
    return dens
