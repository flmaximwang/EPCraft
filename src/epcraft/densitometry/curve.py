"""
curve — §2.6, §2.7, §2.9, §4.5: dens.json + the `--std` standard lanes → curve.json.

Three fits, all cheap (§2.6, ep-sy4): linear `mass = intercept + slope·volume`, power
`mass = scale · volume^exponent` (2-parameter nonlinear least squares in linear mass space,
supporting blank standard lanes with mass 0), and log-log `mass = scale · volume^exponent`
(ordinary least squares in log10-log10 space, equal relative-error weighting for wide dynamic
ranges; requires mass > 0 and area > 0).  Nothing
is extrapolated: the fit is fitted, printed with its residuals and refused when it is not
monotonic — the plot is the judge (§2.6, and the `plot-bands` hint in the §4.5 error messages).

Standard entries: `parse_std` owns the `LANE[[:INDEX]|[:*]]=MASS` grammar (`:B1+B2` sums several
bands of the same lane, stored canonically as `'2+3'`), `build_curve` owns the data.  Replicates
(entries with the same mass) collapse into one point (n / sd / cv_pct / lanes /
entries, §2.7), `drop` keeps a point with `used: false` so the plot can show it.  The stored
fit_params are rounded to 4 dp (ruling R2), so `quantify` evaluates the STORED numbers (forward),
never a refit.
"""

import math
import re

from .bands import _flank_levels, _ramp_at, _ramp_dict, area_of
from .contracts import (BASELINES, CURVE_KIND, FITS, FLANK_CM, FUZZ, REGION_MODES,
                        ROI_DIFF_WARN_PCT, VERSION)
from .values import _area_of, _num, _num_or_none, _runs
from .layout import _dwidth, _fmt_eq, _fmt_fixed, _fmt_signed, _fmt_trim, _pad_left, _pad_right
from .roi import (diagnostic_subset, inherit_dens_roi, measure_roi_lane, normalize_region,
                  parse_roi_flag, region_for_output, region_diagnostic_note,
                  resolve_region_window)

def _parse_band_spec(text, label, token):
    """One `LANE[:BAND]` band selector → `None` is the caller's job; here `1`, `'*'`, `'2+3'`,
    `'roi'` or `'peaks'`.

    `:1` is a single 1-based band index (an `int`, the stored form kept by every JSON schema);
    `:2+3` is a multi-band sum, stored canonically as a `'+'`-joined string of SORTED distinct
    positive indices (`3:3+2` and `3:2+3` both normalize to `'2+3'`); `:*` is the whole lane.
    ep-3jv adds the two region tokens `:roi` (continuous ROI integral of that lane) and `:peaks`
    (auto-merge of the bands inside the ROI window); both are single tokens and are never mixed
    with `+`/`*`.  `label` names the option whose parser is calling (e.g. `--std`), `token` the
    offending entry.

    Every malformed selector is one RuntimeError in that parser's voice: an empty selector or an
    empty `+` part (`1+`, `+2`, `1++2`), a non-integer / `<= 0` index, `*` mixed with `+`, a
    region token mixed with `+`/`*`, and a repeated index.
    """
    raw = str(text).strip()
    if not raw:
        raise RuntimeError("%s 里 %r 的冒号后面是空的（写带序号、* 或 2+3）" % (label, token))
    if raw == "*":
        return "*"
    lowered = raw.lower()
    if "+" not in raw and "*" not in raw:
        if lowered in ("roi", "peaks"):
            return lowered
        if not re.fullmatch(r"[0-9]+", raw):
            raise RuntimeError("%s 里带序号只能是 1、2 …、2+3 或 *：%r（那段是 %r）"
                               % (label, raw, token))
        value = int(raw)
        if value < 1:
            raise RuntimeError("%s 里带序号必须 ≥ 1：%r（那段是 %r）" % (label, raw, token))
        return value
    if lowered in ("roi", "peaks"):
        raise RuntimeError("%s 里 %s 不能和 + 或 * 混用：%r（%s 是单独一个 token）"
                           % (label, lowered, raw, lowered))
    if "*" in raw:
        raise RuntimeError("%s 里 * 不能和 + 混用：%r（整条泳道 * 与带序号和 2+3 二选一）"
                           % (label, raw))
    parts = raw.split("+")
    indices = []
    for part in parts:
        if part.lower() in ("roi", "peaks"):
            raise RuntimeError("%s 里 %s 不能和 + 混用：%r（%s 是单独一个 token）"
                               % (label, part.lower(), raw, part.lower()))
        if not re.fullmatch(r"[0-9]+", part):
            raise RuntimeError("%s 里多带和的每一段都必须是正整数：%r（那段是 %r，"
                               "写成 2+3 这种）" % (label, raw, token))
        value = int(part)
        if value < 1:
            raise RuntimeError("%s 里带序号必须 ≥ 1：%r（那段是 %r）" % (label, raw, token))
        indices.append(value)
    if len(set(indices)) != len(indices):
        raise RuntimeError("%s 里带序号不能重复：%r（那段是 %r；一个带不能加两次，2+2 不是两倍第 2 带）"
                           % (label, raw, token))
    return "+".join(str(value) for value in sorted(indices))


def parse_std(text):
    """'2=20,3:2=10,4:*=5,5:2+3=8' → [(2, None, 20.0), (3, 2, 10.0), (4, '*', 5.0), (5, '2+3', 8.0)].

    LANE[[:INDEX]|[:*]]=MASS, comma separated: no suffix = the lane's strongest band (`None`),
    `:i` = the i-th band from the top (1-based `index`, stored as `int`), `:i+j[+k…]` = the SUM of
    those bands' flank areas (stored canonically as `'2+3'`), `:*` = the whole-lane total.  MASS
    is 0 (a blank standard lane, §4.5) or a positive number (decimal or scientific) and
    whitespace around a token is tolerated.  Every bad input is one RuntimeError naming `--std`
    and the offending token: empty text, a token without `=`, a lane / index that is not a
    positive integer, a repeated or malformed multi-band index, `*` mixed with `+`, a negative or
    non-finite mass, and the same lane named twice.
    """
    raw_text = "" if text is None else str(text)
    if not raw_text.strip():
        raise RuntimeError("--std 是空的（写成 2=20,3=10,4=5 这种：泳道[:带]=质量）")
    out, seen = [], set()
    for raw in raw_text.split(","):
        token = raw.strip()
        if not token:
            raise RuntimeError("--std 里有一段是空的：%r（逗号之间不能没有标准道）" % raw_text)
        left, eq, mass_text = token.partition("=")
        if not eq:
            raise RuntimeError("--std 里的一段没有 =：%r（写成 泳道[:带]=质量）" % token)
        lane_text, colon, band_text = left.strip().partition(":")
        if not re.fullmatch(r"[0-9]+", lane_text):
            raise RuntimeError("--std 里的泳道号不是正整数：%r（那段是 %r）" % (lane_text, token))
        lane = int(lane_text)
        if lane < 1:
            raise RuntimeError("--std 里的泳道号必须 ≥ 1：%r（那段是 %r）" % (lane_text, token))
        if colon:
            band = _parse_band_spec(band_text, "--std", token)
        else:
            band = None
        try:
            mass = float(mass_text.strip())
        except (TypeError, ValueError):
            raise RuntimeError("--std 里 %r 的质量不是数字：%r" % (token, mass_text.strip()))
        if not math.isfinite(mass) or mass < 0.0:
            raise RuntimeError("--std 里 %r 的质量必须是 0（空白标准道）或正数（收到 %r）"
                               % (token, mass_text.strip()))
        if lane in seen:
            raise RuntimeError("--std 里泳道 %d 出现了两次（一个泳道只能给一个质量）" % lane)
        seen.add(lane)
        out.append((lane, band, mass))
    return out


def _curve_lanes(dens):
    """The dens lanes by number, refusing a dict `build_curve` cannot resolve."""
    if not isinstance(dens, dict):
        raise RuntimeError("curve：dens 不是 dict（收到 %s）" % type(dens).__name__)
    lanes = dens.get("lanes")
    if not isinstance(lanes, list) or not lanes:
        raise RuntimeError("curve：dens 里没有 lanes（先用 measure 生成 dens.json）")
    by_no = {}
    for lane in lanes:
        if not isinstance(lane, dict):
            raise RuntimeError("curve：dens 的 lanes 里有不是对象的条目")
        try:
            no = int(lane.get("lane"))
        except (TypeError, ValueError):
            raise RuntimeError("curve：dens 的泳道条目缺少整数 lane（收到 %r）" % (lane.get("lane"),))
        if no in by_no:
            raise RuntimeError("curve：dens 里泳道 %d 出现了两次" % no)
        by_no[no] = lane
    return by_no

def _band_indices(lane, lane_no, band):
    """Resolve one `--std` band selector → the 1-based indices it names, in selector order.

    None = the lane's `strongest` band (exactly one), an `int` = that band, a canonical `'2+3'`
    string = the two (or more) summed bands.  Every requested index is validated against the
    lane's `bands` here, so a missing index is refused once, with the offending lane and index.
    A lane with no detected bands has no band to name: `--std` either takes the whole lane with
    `:*` or marks it blank with mass 0 and no selector (§4.5); an explicit index on such a lane
    is refused with a message that says so.
    """
    bands = lane.get("bands") or []
    if not isinstance(bands, list):
        raise RuntimeError("泳道 %d 的 bands 不是列表" % lane_no)
    if isinstance(band, str) and band in ("roi", "peaks"):
        raise RuntimeError("标准道泳道 %d 的 :%s 需要区间（--mw-range / --y-range / --rf-range，或 "
                           "dens.json 由 measure 带区间生成；:%s 是单独 token，不能和带序号混用）"
                           % (lane_no, band, band))
    if not bands:
        if band is None:
            raise RuntimeError("标准道泳道 %d 没有带（--std 写成 %d:*=质量 取整条泳道）"
                               % (lane_no, lane_no))
        raise RuntimeError("标准道泳道 %d 没有带，不能选第 %s 个带（--std 写成 %d=0 当空白标准道，"
                           "或 %d:*=质量 取整条泳道）"
                           % (lane_no, band, lane_no, lane_no))
    if band is None:
        index = next((i for i, b in enumerate(bands, 1)
                      if isinstance(b, dict) and b.get("strongest")), None)
        if index is None:
            raise RuntimeError("标准道泳道 %d 没有 strongest 带（--std 写成 %d:1=质量 指定第几个带）"
                               % (lane_no, lane_no))
        return [index]
    if isinstance(band, (list, tuple)):
        try:
            indices = [int(part) for part in band]
        except (TypeError, ValueError):
            raise RuntimeError("标准道泳道 %d 的多带和里有不是整数的带号：%r" % (lane_no, band))
    elif isinstance(band, str):
        try:
            indices = [int(part) for part in band.split("+")]
        except (TypeError, ValueError):
            raise RuntimeError("标准道泳道 %d 的带选择不是整数或 2+3：%r" % (lane_no, band))
    else:
        try:
            indices = [int(band)]
        except (TypeError, ValueError):
            raise RuntimeError("标准道泳道 %d 的带选择不是整数或 2+3：%r" % (lane_no, band))
    for index in indices:
        if index < 1:
            raise RuntimeError("标准道泳道 %d 的带序号必须 ≥ 1（收到 %d）" % (lane_no, index))
        if index > len(bands):
            raise RuntimeError("标准道泳道 %d 只有 %d 个带，--std 要的是第 %d 个%s"
                               % (lane_no, len(bands), index,
                                  "" if len(indices) == 1 else "（多带和 %r）" % band))
    return indices


def _std_band(lane, lane_no, band):
    """One single-band `--std` selector → (1-based index, band dict).

    `None` = the lane's strongest band.  Multi-band sums are resolved by `_band_indices` /
    `_std_area`; this helper keeps the single-band view the blank-window code reads.
    """
    bands = lane.get("bands") or []
    indices = _band_indices(lane, lane_no, band)
    if len(indices) != 1:
        raise RuntimeError("标准道泳道 %d 的带选择 %r 不是单个带" % (lane_no, band))
    band_dict = bands[indices[0] - 1]
    if not isinstance(band_dict, dict):
        raise RuntimeError("泳道 %d 的第 %d 个带不是对象" % (lane_no, indices[0]))
    return indices[0], band_dict


def _std_area(lane, lane_no, band, baseline):
    """One `--std` entry → its area on the chosen baseline (§4.5 `entries` keeps `band` as typed).

    `band` is None (the lane's strongest band, resolved here), "*" (the whole-lane total), a
    1-based index, or a multi-band sum (`'2+3'` string or a list/tuple of ints).  A single band
    returns its own `area_<baseline>`; a multi-band sum returns the FULL-PRECISION sum of each
    named band's `area_<baseline>` (every index validated against the lane first).  A blank
    standard lane (no detected bands, mass 0) is integrated by `_blank_area` before this is called.
    """
    bands = lane.get("bands") or []
    if not isinstance(bands, list):
        raise RuntimeError("泳道 %d 的 bands 不是列表" % lane_no)
    if band == "*":
        return _area_of(lane, lane_no, "整条泳道", baseline)
    indices = _band_indices(lane, lane_no, band)
    if len(indices) == 1:
        band_dict = bands[indices[0] - 1]
        if not isinstance(band_dict, dict):
            raise RuntimeError("泳道 %d 的第 %d 个带不是对象" % (lane_no, indices[0]))
        return _area_of(band_dict, lane_no, "第 %d 个带" % indices[0], baseline)
    total = 0.0
    for index in indices:
        band_dict = bands[index - 1]
        if not isinstance(band_dict, dict):
            raise RuntimeError("泳道 %d 的第 %d 个带不是对象" % (lane_no, index))
        total += _area_of(band_dict, lane_no, "第 %d 个带" % index, baseline)
    return total


def _profile_arrays(lane, lane_no):
    """(y_cm, gray, baseline) of one dens lane as float lists (the §4.1 profile).

    The third array is the report's top-hat baseline, kept only as the flank ramp's fallback when a
    flank has fewer than 2 rows; it is not a measured baseline of its own (ep-30o).
    """
    prof = lane.get("profile")
    if not isinstance(prof, dict):
        raise RuntimeError("泳道 %d 没有 profile（dens.json 由 measure 生成）" % lane_no)
    try:
        y = [float(v) for v in prof["y_cm"]]
        gray = [float(v) for v in prof["gray"]]
        base = [float(v) for v in prof["baseline_global"]]
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("泳道 %d 的 profile 缺少数字 y_cm / gray / baseline_global" % lane_no)
    if not y or len(y) != len(gray) or len(y) != len(base):
        raise RuntimeError("泳道 %d 的 profile 三条数组长度不一致（%d / %d / %d）"
                           % (lane_no, len(y), len(gray), len(base)))
    return y, gray, base


def _blank_window(windows, y):
    """The window a blank standard lane inherits, clamped to its own profile (§4.5).

    `windows` are the `window_flank` pairs of the measured single-band standards: the blank
    lane has no peak to walk, so it is integrated where those standards' bands sit — at their
    average centre and average width.  Returns (y0, y1) inside [y[0], y[-1]].
    """
    if not windows:
        raise RuntimeError("curve：空白标准道需要至少一个非空白的单带标准道来提供窗口")
    mean_c = sum(0.5 * (a + b) for a, b in windows) / len(windows)
    mean_w = sum(abs(b - a) for a, b in windows) / len(windows)
    lo, hi = float(y[0]), float(y[-1])
    y0 = min(hi, max(lo, mean_c - 0.5 * mean_w))
    y1 = min(hi, max(lo, mean_c + 0.5 * mean_w))
    if y1 < y0:
        y0, y1 = y1, y0
    return y0, y1


def _blank_area(dens, lane, lane_no, windows, baseline):
    """A blank standard lane's area: its own profile integrated inside the inherited window.

    The lane has no detected bands, so `measure` wrote neither a window nor an area for it.  The
    ink is built on the blank lane's own profile with the same flank definition `measure` uses
    (`_flank_levels` + `_ramp_dict`), so the number is comparable with the real standard bands and
    the blank point can anchor the curve at mass 0 (§4.5).
    """
    y, gray, base = _profile_arrays(lane, lane_no)
    y0, y1 = _blank_window(windows, y)
    flank_cm = float((dens.get("params") or {}).get("flank_cm") or FLANK_CM)
    left, right = _flank_levels(y, gray, y0, y1, y[0], y[-1], flank_cm, base)
    ramp = _ramp_dict(left, right)
    ink = [_ramp_at(ramp, value) - g for value, g in zip(y, gray)]
    return area_of(y, ink, y0, y1)


def _linfit(xs, ys):
    """Ordinary least squares y = a + b·x → a dict of the fit AND its sampling statistics (§4.5).

    Returns `n`, `mx`, `sxx` (Σ(x − x̄)²), `b`, `a`, `r2` plus the error numbers ep-c1i needs:
    `s` (residual standard deviation `sqrt(SSres / (n − 2))`), `se_b` (`s / sqrt(sxx)`), `se_a`
    (`s · sqrt(1/n + x̄²/sxx)`) and `cov_ab` (`−s² · x̄ / sxx`).  A dict, not the old `(b, a, r2)`
    tuple, because the callers no longer want only the line: `curve` stores the slope / intercept
    standard errors and `sxx` / `mx`, and `quantify` turns those into the per-sample prediction SD
    without ever refitting (ep-c1i §2-§4).

    `s`, `se_b`, `se_a` and `cov_ab` are `None` when `n <= 2`: with no residual degrees of
    freedom the residual scatter is not estimable, and a `0.0` there would claim a perfect fit —
    every propagated uncertainty downstream stays `None` instead (ep-c1i §3).  `r2` keeps its old
    behaviour exactly (`1.0` when SStot is 0), because a degenerate fit is still defined.

    Callers guarantee `n >= 2` with at least two distinct x (`_require_two_points`), so `sxx > 0`
    here; nothing in this module calls it on a degenerate set.
    """
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    b = sxy / sxx
    a = my - b * mx
    ssres = sum((y - (a + b * x)) ** 2 for x, y in zip(xs, ys))
    sstot = sum((y - my) ** 2 for y in ys)
    r2 = 1.0 - ssres / sstot if sstot > 0.0 else 1.0
    s = se_b = se_a = cov_ab = None
    if n > 2:
        s = math.sqrt(ssres / (n - 2))
        se_b = s / math.sqrt(sxx)
        se_a = s * math.sqrt(1.0 / n + mx ** 2 / sxx)
        cov_ab = -s ** 2 * mx / sxx
    return {"n": n, "mx": mx, "sxx": sxx, "b": b, "a": a, "r2": r2,
            "s": s, "se_b": se_b, "se_a": se_a, "cov_ab": cov_ab}


def _sig_or_none(value, digits=6):
    """Round a finite float to `digits` significant figures (preserving 0.0 without -0.0)."""
    if value is None:
        return None
    v = float(value)
    if v == 0.0:
        return 0.0
    return float(("%." + str(digits) + "g") % v)


def _power_eval(x, u, b):
    """Evaluate exp(u) * x^b safely; return None on invalid/overflow trial steps."""
    if x == 0.0:
        return 0.0 if b > 0.0 else None
    lx = math.log(x)
    exponent_arg = u + b * lx
    if exponent_arg > 700.0:
        return None
    if exponent_arg < -700.0:
        return 0.0
    return math.exp(exponent_arg)


def _power_nls_fit(xs, ys, weights=None):
    """2-parameter nonlinear least squares y = k * x^b in linear space (ep-sy4).

    `xs` are non-negative fitted coordinates (blank points clamped to >= 0); `ys` are responses
    (>= 0) with at least 2 positive points having at least 2 distinct positive x values.
    Optional `weights` (positive per-point weights) runs weighted NLS (`Σ w_i (y_i - k x_i^b)^2`);
    when omitted, all weights default to 1.0.  Uses 2D Levenberg-Marquardt in (u = ln k, b) for
    k > 0, then computes (weighted) linear-space r² and Gauss-Newton covariance s² (J^T W J)^-1
    in physical (k, b) coordinates.
    """
    n = len(xs)
    ws = [1.0] * n if weights is None else [float(w) for w in weights]
    pos = [(x, y) for x, y in zip(xs, ys) if y > 0.0]
    init = _linfit([math.log10(x) for x, _ in pos], [math.log10(y) for _, y in pos])
    b = init["b"]
    u = init["a"] * math.log(10.0)

    def _sse(u_val, b_val):
        total = 0.0
        for x, y, w in zip(xs, ys, ws):
            pred = _power_eval(x, u_val, b_val)
            if pred is None or not math.isfinite(pred):
                return None
            r = y - pred
            total += w * r * r
        return total

    sse = _sse(u, b)
    if sse is None or b <= 0.0:
        b = 1.0
        max_pos = max(pos, key=lambda pair: pair[0])
        u = math.log(max_pos[1] / max_pos[0])
        sse = _sse(u, b)

    lam = 1e-3
    for _ in range(200):
        a00 = a01 = a11 = g0 = g1 = 0.0
        for x, y, w in zip(xs, ys, ws):
            if x == 0.0:
                continue
            pred = _power_eval(x, u, b)
            if pred is None:
                break
            r = y - pred
            j0 = pred
            j1 = pred * math.log(x)
            a00 += w * j0 * j0
            a01 += w * j0 * j1
            a11 += w * j1 * j1
            g0 += w * j0 * r
            g1 += w * j1 * r
        d0 = max(a00, 1e-12)
        d1 = max(a11, 1e-12)
        h00 = a00 + lam * d0
        h11 = a11 + lam * d1
        det = h00 * h11 - a01 * a01
        if det <= 0.0 or not math.isfinite(det):
            lam *= 10.0
            if lam > 1e12:
                break
            continue
        du = (h11 * g0 - a01 * g1) / det
        db = (-a01 * g0 + h00 * g1) / det
        cand_sse = _sse(u + du, b + db)
        if cand_sse is not None and cand_sse < sse:
            rel_drop = (sse - cand_sse) / max(sse, 1e-30)
            u += du
            b += db
            sse = cand_sse
            lam = max(lam * 0.2, 1e-12)
            if max(abs(du), abs(db)) < 1e-12 or rel_drop < 1e-15:
                break
        else:
            lam *= 10.0
            if lam > 1e12:
                break

    scale = math.exp(u)
    w_sum = sum(ws)
    my = sum(w * y for w, y in zip(ws, ys)) / w_sum
    sst = sum(w * (y - my) ** 2 for w, y in zip(ws, ys))
    r2 = 1.0 - (sse / sst) if sst > 0.0 else 1.0

    # Gauss-Newton covariance in physical (k, b) coordinates: Σ = s² (J^T W J)^-1
    # Points with fitted x == 0 (flat/clamped blank) satisfy f(0) ≡ 0 with Jacobian [0, 0]
    # and carry no residual degrees of freedom, so dof uses informative points (x > 0).
    n_eff = sum(1 for x in xs if x > 0.0)
    s = scale_sd = exponent_sd = cov_kb = None
    if n_eff > 2 and b > 0.0:
        j00 = j01 = j11 = 0.0
        for x, w in zip(xs, ws):
            if x <= 0.0:
                continue
            xb = x ** b
            jk = xb
            jb = scale * xb * math.log(x)
            j00 += w * jk * jk
            j01 += w * jk * jb
            j11 += w * jb * jb
        det = j00 * j11 - j01 * j01
        if det > 0.0 and math.isfinite(det):
            s2 = max(0.0, sse) / (n_eff - 2)
            s = math.sqrt(s2)
            scale_sd = math.sqrt(max(0.0, s2 * j11 / det))
            exponent_sd = math.sqrt(max(0.0, s2 * j00 / det))
            cov_kb = s2 * (-j01 / det)
    return {"scale": scale, "exponent": b, "r2": r2, "n": n,
            "s": s, "scale_sd": scale_sd, "exponent_sd": exponent_sd, "cov_kb": cov_kb}


def _distinct_count(values):
    """How many values differ by more than FUZZ (the fit needs ≥ 2, else its slope is 0/0)."""
    ordered = sorted(values)
    count = 1 if ordered else 0
    for a, b in zip(ordered, ordered[1:]):
        if abs(b - a) > FUZZ:
            count += 1
    return count


def _require_two_points(used, fit):
    """Refuse a degenerate fit: ≥ 2 used points with at least 2 distinct volumes (§4.5)."""
    if len(used) < 2:
        raise RuntimeError("curve：%s 拟合至少需要 2 个标准点（现在 %d 个使用点）" % (fit, len(used)))
    distinct = _distinct_count(p["volume"] for p in used)
    if distinct < 2:
        raise RuntimeError("curve：%s 拟合需要至少 2 个面积不同的标准点（现在 %d 个使用点、%d 个不同面积）"
                           % (fit, len(used), distinct))


def _not_monotonic(fit, what, value):
    """The §4.5 monotonicity refusal: one line, starts with the fixed phrase, names plot-bands."""
    return RuntimeError("标准点不单调：%s 拟合的%s是 %.4f ≤ 0（质量没有随面积一起增大？先跑 plot-bands "
                        "看面积和标准点顺序）" % (fit, what, value))


def _resolve_curve_region(dens, mode, region):
    """Resolve the active region and the effective mode (§4.2 steps 1-4) → (region, mode).

    An explicit `region` (a §2.4 dict, or raw text via `parse_roi_flag`) overrides `dens["roi"]`;
    without one `dens.get("roi")` is inherited.  `mode` is one of REGION_MODES: "auto" → "roi"
    when a region is active else "band"; "roi"/"peaks" need an active region (Chinese
    RuntimeError otherwise); "band" ignores `dens["roi"]` entirely (region → None).
    """
    if mode not in REGION_MODES:
        raise ValueError("--mode 只能是 auto、roi、peaks 或 band（收到 %r）" % (mode,))
    if mode == "band":
        return None, "band"
    explicit = region
    if isinstance(explicit, str):
        explicit = parse_roi_flag(mw_range=explicit)  # a raw --mw-range text string
    active = normalize_region(explicit) if explicit is not None else inherit_dens_roi(dens)
    if mode == "auto":
        return active, ("roi" if active is not None else "band")
    if active is None:
        raise RuntimeError("--mode %s 需要区间（--mw-range / --y-range / --rf-range，或 dens.json "
                           "由 measure 带区间生成）" % mode)
    return active, mode


def _gel_window(dens, region):
    """The gel-level window [y0, y1] from `dens` (§2.3): source.window, calibration and the
    first lane's profile for the y-range clamp / rf fallback.  → (y0, y1) or None if no profile."""
    lanes = dens.get("lanes") or []
    prof = None
    for lane in lanes:
        if isinstance(lane, dict) and isinstance(lane.get("profile"), dict):
            prof = lane["profile"]
            break
    source = dens.get("source") if isinstance(dens.get("source"), dict) else {}
    calibration = source.get("calibration") if isinstance(source.get("calibration"), dict) else None
    win = source.get("window")
    try:
        return resolve_region_window(region, calibration=calibration, window=win,
                                     y=(prof.get("y_cm") if prof else None))
    except RuntimeError as exc:
        raise RuntimeError("curve：%s" % exc)


def _roi_result(dens, lane, lane_no, y0, y1):
    """`measure_roi_lane` for one dens lane at the gel-level window [y0, y1] (§3.1).

    The flank width comes from `dens.params.flank_cm` (default FLANK_CM); the profile's own
    `area_factor` (only on warped lanes) is applied through `measure_roi_lane`'s default.
    """
    flank_cm = float((dens.get("params") or {}).get("flank_cm") or FLANK_CM)
    return measure_roi_lane(lane, y0, y1, flank_cm)


def _peaks_key(bands_in_roi):
    """`bands_in_roi` → the stored band key: `int` for one band, canonical `'1+2+3'` for several."""
    if len(bands_in_roi) == 1:
        return int(bands_in_roi[0])
    return "+".join(str(i) for i in bands_in_roi)


def _peaks_key_checked(bands_in_roi, lane_no, mass):
    """Active `:peaks` key for one standard lane, or None for a legal blank standard lane.

    `bands_in_roi == []`: a blank standard lane (mass 0, no detected band inside the ROI
    window) returns None and takes the ROI-window integral path (§4.2: the blank standard's
    `bands_in_roi == []` special path); any other lane is refused (Chinese RuntimeError
    pointing at --mode roi).
    """
    if bands_in_roi:
        return _peaks_key(bands_in_roi)
    if mass == 0.0:
        return None
    raise RuntimeError("curve：泳道 %d 的区间内没有检出条带，--mode peaks 无法合并；请改 --mode roi 做"
                       "连续积分" % lane_no)


def build_curve(dens, std, unit="ug", fit="linear", baseline="flank", drop=(),
                *, dens_path="", std_text="", mode="auto", region=None):
    """dens.json + standard lanes → curve.json (§4.5).  Pure: no I/O, no rounding before the math.

    `std` = the list from `parse_std`; `drop` = lanes to keep with `used: false` (point level:
    every point holding an entry from a dropped lane keeps its volume / n / sd / cv_pct but is out
    of the fit, the range, the residuals and the notes).  `dens_path` / `std_text` are recorded
    verbatim in `source` (ruling R6, passed by the CLI as the user typed them; a dens dict built in
    memory leaves them empty).

    ep-3jv (`docs/specs/roi-quantification.md` §4.2): `mode` ∈ auto|roi|peaks|band and `region` (a
    §2.4 dict from `parse_range` / `parse_roi_flag`, or None) switch the standard lanes to the
    continuous ROI integral (`roi`) or the auto-merged peaks inside the window (`peaks`); an
    explicit `region` overrides `dens["roi"]`, which is otherwise inherited.  In band mode (the
    default when neither is present) `region` and `diagnostics` are not written at all — the
    classic curve.json is byte-for-byte unchanged.

    ValueError for a bad `fit` / `baseline` / `unit` / `mode`; every data problem raises one
    Chinese RuntimeError (marker lane, unknown lane, missing band, non-monotonic fit, …).
    """
    if baseline not in BASELINES:
        raise ValueError("--baseline 只能是 flank（global 基线已移除；收到 %r）" % (baseline,))
    if fit not in FITS:
        raise ValueError("--fit 只能是 linear、power 或 log-log（收到 %r）" % (fit,))
    if not isinstance(unit, str) or not unit.strip():
        raise ValueError("--unit 不能是空的（默认 ug）")
    active_region, eff_mode = _resolve_curve_region(dens, mode, region)

    dropped = []
    for value in (drop or ()):
        try:
            no = int(value)
        except (TypeError, ValueError):
            raise RuntimeError("curve：--drop 的 %r 不是泳道号" % (value,))
        if no < 1:
            raise RuntimeError("curve：--drop 的泳道号必须 ≥ 1（收到 %r）" % (value,))
        dropped.append(no)
    dropped = sorted(set(dropped))

    if not isinstance(std, (list, tuple)) or not std:
        raise RuntimeError("curve：--std 是空的（没有标准道就没有曲线）")
    by_no = _curve_lanes(dens)
    region_mode = eff_mode in ("roi", "peaks")
    gel_window = _gel_window(dens, active_region) if region_mode else None
    entries, std_lanes, specs = [], set(), []
    for item in std:
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            raise RuntimeError("curve：标准道条目不是 (lane, band, mass)：%r" % (item,))
        lane_value, band, mass_value = item
        try:
            no = int(lane_value)
        except (TypeError, ValueError):
            raise RuntimeError("curve：标准道的泳道号不是整数（收到 %r）" % (lane_value,))
        if no < 1:
            raise RuntimeError("curve：标准道的泳道号必须 ≥ 1（收到 %r）" % (lane_value,))
        if no in std_lanes:
            raise RuntimeError("curve：--std 里泳道 %d 出现了两次（一个泳道只能给一个质量）" % no)
        if no not in by_no:
            raise RuntimeError("curve：--std 的泳道 %d 不在 dens 里（dens 有 %s）"
                               % (no, _runs(sorted(by_no))))
        lane = by_no[no]
        if lane.get("marker"):
            raise RuntimeError("curve：--std 的泳道 %d 是 marker 泳道（分子量梯不是标准道）" % no)
        try:
            mass = float(mass_value)
        except (TypeError, ValueError):
            raise RuntimeError("curve：泳道 %d 的质量不是数字（收到 %r）" % (no, mass_value))
        if not math.isfinite(mass) or mass < 0.0:
            raise RuntimeError("curve：泳道 %d 的质量必须是 0（空白标准道）或正数（收到 %r）"
                               % (no, mass_value))
        # A blank standard lane (§4.5): mass 0 on a lane with no detected bands.  `measure` stored
        # neither a window nor an area for it, so it is integrated below on its own profile inside
        # the window its measured peers provide.  A lane that does show bands is not blank — a
        # band there would be a real peak carrying mass 0, which bends the line towards the origin.
        lane_bands = lane.get("bands")
        if mass == 0.0 and lane_bands and not region_mode:
            # in region modes (roi/peaks) the blank rule is about the bands INSIDE the ROI
            # window (`bands_in_roi == []`), checked below; any band in the lane is only refused
            # for the classic band mode here.
            if not isinstance(lane_bands, list):
                raise RuntimeError("泳道 %d 的 bands 不是列表" % no)
            raise RuntimeError("curve：泳道 %d 的质量是 0，但这条泳道检出了 %d 条带；质量 0 只能给"
                               "没有带的标准道（空白标准道），这条泳道要按普通标准道给质量"
                               % (no, len(lane_bands)))
        specs.append({"lane": no, "band": band, "mass": mass,
                      "lane_dict": lane, "blank": False, "lane_bands": lane_bands})
        std_lanes.add(no)

    # ep-3jv §4.2: the region modes first validate every lane's selector against the active
    # window (a `:roi` / `:peaks` token is only legal with a region; `:peaks` needs bands inside
    # the window), then compute each standard's volume there.
    roi_results = {}
    if region_mode:
        for spec in specs:
            no = spec["lane"]
            lane = spec["lane_dict"]
            result = _roi_result(dens, lane, no, gel_window[0], gel_window[1])
            roi_results[no] = result
            in_roi = result["bands_in_roi"]
            if spec["mass"] == 0.0 and in_roi and spec["band"] in (None, "roi", "peaks"):
                raise RuntimeError("curve：泳道 %d 的质量是 0，但这条泳道的区间内检出了 %d 条带；"
                                   "质量 0 只能给区间内没有带的标准道（空白标准道），这条泳道"
                                   "要按普通标准道给质量" % (no, len(in_roi)))
            if spec["band"] == "roi":
                # explicit :roi — the lane's continuous integral; a blank lane is allowed
                spec["blank"] = False
            elif spec["band"] == "peaks":
                spec["band"] = _peaks_key_checked(in_roi, no, spec["mass"])
                spec["blank"] = spec["band"] is None
            elif spec["band"] is None:
                if eff_mode == "roi":
                    # bare entry: ROI continuous integral of that lane; a blank (mass 0, no
                    # band in the ROI) is legal and integrated over the same [y0, y1] window
                    spec["band"] = "roi"
                else:  # peaks: bare selector auto-merges the bands inside the window
                    key = _peaks_key_checked(in_roi, no, spec["mass"])
                    spec["blank"] = key is None
                    spec["band"] = key
        for spec in specs:
            if spec["band"] in ("roi", None):
                area = roi_results[spec["lane"]]["area_flank"]
            else:
                area = _std_area(spec["lane_dict"], spec["lane"], spec["band"], baseline)
            entries.append({"lane": spec["lane"], "band": spec["band"],
                            "mass": spec["mass"], "volume": area})
    else:
        for spec in specs:
            if spec["mass"] == 0.0 and spec["band"] is None and not spec["lane_bands"]:
                spec["blank"] = True
        # The blank lanes inherit the average window of the measured single-band standards, on the
        # same baseline the curve is fitted on (their own peaks do not exist to walk).
        windows = []
        blank_nos = [s["lane"] for s in specs if s["blank"]]
        if blank_nos:
            for spec in specs:
                if spec["blank"] or spec["band"] == "*":
                    continue
                for index in _band_indices(spec["lane_dict"], spec["lane"], spec["band"]):
                    src_band = spec["lane_dict"]["bands"][index - 1]
                    win = src_band.get("window_" + baseline) if isinstance(src_band, dict) else None
                    try:
                        windows.append((float(win[0]), float(win[1])))
                    except (TypeError, ValueError, IndexError):
                        raise RuntimeError("curve：标准道泳道 %d 的带 %d 没有 window_%s（dens.json 由 "
                                           "measure 生成）" % (spec["lane"], index, baseline))
            if not windows:
                raise RuntimeError("curve：空白标准道（泳道 %s）需要至少一个非空白的单带标准道提供窗口；"
                                   "--std 里只有空白道或整道点" % _runs(blank_nos))
        for spec in specs:
            if spec["blank"]:
                area = _blank_area(dens, spec["lane_dict"], spec["lane"], windows, baseline)
            else:
                area = _std_area(spec["lane_dict"], spec["lane"], spec["band"], baseline)
            entries.append({"lane": spec["lane"], "band": spec["band"],
                            "mass": spec["mass"], "volume": area})

    unknown = [no for no in dropped if no not in std_lanes]
    if unknown:
        raise RuntimeError("curve：--drop 的泳道 %s 不在 --std 里（标准道是 %s）"
                           % (_runs(unknown), _runs(sorted(std_lanes))))

    # replicates collapse by mass (relative tolerance 1e-9, §2.7); points sort by mass ascending
    groups = []
    for entry in sorted(entries, key=lambda e: (e["mass"], e["lane"])):
        if groups and math.isclose(entry["mass"], groups[-1][0]["mass"], rel_tol=1e-9, abs_tol=0.0):
            groups[-1].append(entry)
        else:
            groups.append([entry])
    raw = []
    for group in groups:
        volumes = [e["volume"] for e in group]
        n = len(volumes)
        mass = sum(e["mass"] for e in group) / n
        volume = sum(volumes) / n
        sd = cv = None
        if n > 1:
            sd = math.sqrt(sum((v - volume) ** 2 for v in volumes) / (n - 1))
            cv = (sd / volume * 100.0) if volume > 0.0 else None
        raw.append({"mass": mass, "volume": volume, "n": n, "sd": sd, "cv_pct": cv,
                    "lanes": sorted(e["lane"] for e in group),
                    "entries": [[e["lane"], e["band"]] for e in sorted(group, key=lambda e: e["lane"])],
                    "used": not any(e["lane"] in dropped for e in group)})

    used = [p for p in raw if p["used"]]
    if not used:
        raise RuntimeError("curve：--drop 把所有标准点都弃用了（至少留 2 个能拟合的点）")
    _require_two_points(used, fit)
    # A blank standard point (mass 0) is legal and anchors the line at zero; the relative
    # residual is undefined for it, so the residual loop below writes `rel_pct: null`.  Only a
    # power fit needs strictly positive masses, checked in its own branch.

    if fit == "linear":
        line = _linfit([p["volume"] for p in used], [p["mass"] for p in used])
        slope, intercept, r2 = line["b"], line["a"], line["r2"]
        if slope <= 0.0:
            raise _not_monotonic(fit, "斜率", slope)
        # ep-c1i §3: the OLS statistics `quantify` needs to propagate the fit error, stored next
        # to the point estimates (4 dp, ruling R2) in the SAME space `space` names — here the area
        # column itself.  When n <= 2 there is no residual degree of freedom: `_linfit` reports
        # `s` / `se_b` / `se_a` / `cov_ab` as None and `sxx` / `mean_x` are withheld too (a stored
        # real sum from which no error could be derived would invite a fake zero later).
        stats_ok = line["s"] is not None
        fit_params = {"slope": _num(slope, 4), "intercept": _num(intercept, 4),
                      "r2": _num(r2, 4), "n": len(used), "space": "linear",
                      "slope_sd": _num_or_none(line["se_b"], 4),
                      "intercept_sd": _num_or_none(line["se_a"], 4),
                      "cov_slope_intercept": _num_or_none(line["cov_ab"], 4),
                      "residual_sd": _num_or_none(line["s"], 4),
                      "sxx": _num_or_none(line["sxx"], 4) if stats_ok else None,
                      "mean_x": _num_or_none(line["mx"], 4) if stats_ok else None}
    elif fit == "power":
        pos_used = [p for p in used if p["mass"] > 0.0]
        if len(pos_used) < 2 or _distinct_count(p["volume"] for p in pos_used) < 2:
            raise RuntimeError("curve：power 拟合至少需要 2 个面积不同的正质量标准点"
                               "（现在 %d 个正质量点）" % len(pos_used))
        for point in pos_used:
            if point["volume"] <= 0.0:
                raise RuntimeError("curve：power 拟合要求面积 > 0（正质量标准道 %s 的面积是 %.3f）"
                                   % ("/".join(str(v) for v in point["lanes"]), point["volume"]))
        xs_fit = [max(p["volume"], 0.0) if p["mass"] == 0.0 else p["volume"] for p in used]
        ys_fit = [p["mass"] for p in used]
        nls = _power_nls_fit(xs_fit, ys_fit)
        scale, exponent, r2 = nls["scale"], nls["exponent"], nls["r2"]
        if not (math.isfinite(exponent) and math.isfinite(scale)) or exponent <= 0.0 or scale <= 0.0:
            raise _not_monotonic(fit, "指数", exponent)
        fit_params = {"exponent": _num(exponent, 4), "scale": _num(scale, 4),
                      "r2": _num(r2, 4), "n": len(used), "space": "nls",
                      "exponent_sd": _sig_or_none(nls["exponent_sd"], 6),
                      "scale_sd": _sig_or_none(nls["scale_sd"], 6),
                      "cov_scale_exponent": _sig_or_none(nls["cov_kb"], 6),
                      "residual_sd": _sig_or_none(nls["s"], 6)}
    else:
        for point in used:
            if point["mass"] <= 0.0:
                raise RuntimeError("curve：log-log 拟合要求标准点质量 > 0（泳道 %s 的质量是 %g）；"
                                   "含 0 空白标准道请用 --fit linear 或 --fit power"
                                   % ("/".join(str(v) for v in point["lanes"]), point["mass"]))
        for point in used:
            if point["volume"] <= 0.0:
                raise RuntimeError("curve：log-log 拟合要求面积 > 0（泳道 %s 的面积是 %.3f）"
                                   % ("/".join(str(v) for v in point["lanes"]), point["volume"]))
        line = _linfit([math.log10(p["volume"]) for p in used],
                       [math.log10(p["mass"]) for p in used])
        exponent, log_c, r2 = line["b"], line["a"], line["r2"]
        if exponent <= 0.0:
            raise _not_monotonic(fit, "指数", exponent)
        scale = 10.0 ** log_c
        stats_ok = line["s"] is not None
        fit_params = {"exponent": _num(exponent, 4), "scale": _num(scale, 4),
                      "r2": _num(r2, 4), "n": len(used), "space": "log10",
                      "exponent_sd": _num_or_none(line["se_b"], 4),
                      "scale_sd": _num_or_none(None if line["se_a"] is None
                                               else scale * math.log(10.0) * line["se_a"], 4),
                      "residual_sd": _num_or_none(line["s"], 4),
                      "sxx": _num_or_none(line["sxx"], 4) if stats_ok else None,
                      "mean_x": _num_or_none(line["mx"], 4) if stats_ok else None}

    points = [{"mass": _num(p["mass"], 3), "volume": _num(p["volume"], 3), "n": p["n"],
               "sd": None if p["sd"] is None else _num(p["sd"], 3),
               "cv_pct": None if p["cv_pct"] is None else _num(p["cv_pct"], 2),
               "lanes": p["lanes"], "entries": p["entries"], "used": p["used"]}
              for p in raw]

    residuals, raw_rel = [], []
    for point, shown in zip(raw, points):
        if not point["used"]:
            continue
        if fit == "linear":
            predicted = intercept + slope * point["volume"]
        elif fit == "power":
            x_fit = max(point["volume"], 0.0) if point["mass"] == 0.0 else point["volume"]
            predicted = scale * (x_fit ** exponent) if x_fit > 0.0 else 0.0
        else:
            predicted = (10.0 ** log_c) * point["volume"] ** exponent
        if point["mass"] == 0.0:
            # A blank standard has no relative residual: `rel_pct` divides by its mass (§4.5).
            raw_rel.append(None)
            residuals.append({"mass": shown["mass"], "volume": shown["volume"],
                              "predicted_mass": _num(predicted, 3), "rel_pct": None})
            continue
        rel = (predicted - point["mass"]) / point["mass"] * 100.0     # note thresholds use this
        raw_rel.append(rel)
        residuals.append({"mass": shown["mass"], "volume": shown["volume"],
                          "predicted_mass": _num(predicted, 3), "rel_pct": _num(rel, 2)})

    shown_used = [point for point in points if point["used"]]
    rng = {"volume_min": min(p["volume"] for p in shown_used),
           "volume_max": max(p["volume"] for p in shown_used),
           "mass_min": min(p["mass"] for p in shown_used),
           "mass_max": max(p["mass"] for p in shown_used)}

    notes = []
    if len(shown_used) < 3:
        notes.append("只有 %d 个标准点，r² 不足以说明形状" % len(shown_used))
    if fit == "linear" and raw_rel and raw_rel[-1] is not None and raw_rel[-1] < -10.0:
        notes.append("最高标准点比线性低 %.0f%%，可能已饱和；试 --fit power 或 --drop 它"
                     % (-raw_rel[-1]))
    for point, shown in zip(raw, points):
        if point["used"] and point["n"] > 1 and point["cv_pct"] is not None \
                and point["cv_pct"] > 15.0:
            notes.append("泳道 %s 的重复 CV %.0f%% > 15%%"
                         % ("/".join(str(v) for v in shown["lanes"]), point["cv_pct"]))

    out = {
        "version": VERSION,
        "kind": CURVE_KIND,
        "unit": unit,
        "baseline": baseline,
        "fit": fit,
        "source": {"dens": str(dens_path), "std": str(std_text), "drop": dropped},
        "points": points,
        "fit_params": fit_params,
        "range": rng,
        "residuals": residuals,
        "notes": notes,
    }
    if region_mode:
        # ep-3jv §4.2: region + per-standard ROI-vs-peaks diagnostics; 15 % notes in `notes`.
        # Only written when the effective mode is roi / peaks; band mode is byte-for-byte classic.
        dropped_set = set(dropped)
        diagnostics = []
        for spec in specs:
            no = spec["lane"]
            result = roi_results[no]
            diag = diagnostic_subset(no, result, window_cm=gel_window, mass=spec["mass"],
                                     used=no not in dropped_set)
            diagnostics.append(diag)
            if diag["diff_pct"] is not None and abs(diag["diff_pct"]) >= ROI_DIFF_WARN_PCT \
                    and result["area_flank"] > 0.0:
                notes.append(region_diagnostic_note(no, result["area_flank"], result["peaks_area"],
                                                    result["diff_area"], diag["diff_pct"]))
        diagnostics.sort(key=lambda d: d["lane"])
        out["region"] = region_for_output(active_region, y=gel_window_profile_y(dens),
                                         window=(dens.get("source") or {}).get("window"),
                                         calibration=(dens.get("source") or {}).get("calibration"),
                                         mode=eff_mode)
        out["diagnostics"] = diagnostics
    return out


def gel_window_profile_y(dens):
    """The y_cm array of the first dens lane that has a profile (for the §2.3 window)."""
    for lane in dens.get("lanes") or []:
        if isinstance(lane, dict) and isinstance(lane.get("profile"), dict):
            return lane["profile"].get("y_cm")
    return None

def format_curve(curve):
    """Terminal table (§5): the equation line, one line per point, then `  注：` lines.

    Heaviest mass first, like the §5 sample (the JSON keeps the points mass-ascending).  A dropped
    point keeps its `（n=…）` block and shows `（已弃用）` where the residual would be; `None` never
    appears (a `n == 1` point has no CV, a dropped one no residual).
    """
    unit = str(curve.get("unit") or "ug")
    fit = curve.get("fit") or "linear"
    baseline = curve.get("baseline") or "flank"
    params = curve.get("fit_params") or {}
    if fit in ("power", "log-log"):
        equation = "mass = %s·area^%s" % (_fmt_eq(params.get("scale")),
                                          _fmt_eq(params.get("exponent")))
    else:
        equation = "mass = %s + %s·area" % (_fmt_eq(params.get("intercept")),
                                            _fmt_eq(params.get("slope")))
    points = sorted(curve.get("points") or [], key=lambda p: float(p.get("mass") or 0.0),
                    reverse=True)
    used = [p for p in points if p.get("used")]
    repeats = sum(1 for p in used if int(p.get("n") or 0) > 1)
    head = ("[标曲] 基线 %s，拟合 %s（%s）：%s，r² %s，%d 点"
            % (baseline, fit, unit, equation, _fmt_fixed(params.get("r2"), 4), len(used)))
    if repeats:
        head += "（%d 个重复）" % repeats

    # residuals are listed for the used points in mass-ascending order (§4.5), so hand them out
    # point by point (a lookup by mass would silently break on an equal-mass pair)
    residual_list = list(curve.get("residuals") or [])
    residual_at = {}
    for point in sorted(points, key=lambda p: float(p.get("mass") or 0.0)):
        if point.get("used") and residual_list:
            residual_at[id(point)] = residual_list.pop(0)
    rows = []
    for point in points:
        n = int(point.get("n") or 0)
        cv = point.get("cv_pct")
        paren = "（n=%d，CV %s%%）" % (n, _fmt_trim(cv, 1)) if (n > 1 and cv is not None) \
            else "（n=%d）" % n
        if point.get("used"):
            residual = residual_at.get(id(point))
            if not residual:
                column = "残差 ?"
            elif residual.get("rel_pct") is None:  # a blank standard (mass 0) has no residual
                column = "残差 —"
            else:
                column = "残差 %s%%" % _fmt_signed(residual.get("rel_pct"), 1)
        else:
            column = "（已弃用）"
        rows.append(("%s %s" % (_fmt_trim(point.get("mass"), 3), unit),
                     _fmt_trim(point.get("volume"), 1), paren, column))
    width_mass = max((_dwidth(r[0]) for r in rows), default=0)
    width_volume = max((_dwidth(r[1]) for r in rows), default=0)
    width_paren = max((_dwidth(r[2]) for r in rows), default=0)
    body_width = _dwidth("面积 ") + width_volume + width_paren
    lines = [head]
    region = curve.get("region")
    if isinstance(region, dict):
        lines.append(_region_head_line(region))
    for mass_text, volume_text, paren, column in rows:
        body = "面积 " + _pad_left(volume_text, width_volume) + paren
        lines.append("  " + _pad_left(mass_text, width_mass) + "   " +
                     _pad_right(body, body_width) + "  " + column)
    if isinstance(region, dict):
        for diag in curve.get("diagnostics") or []:
            if isinstance(diag, dict):
                lines.append(_curve_diag_line(diag))
    for note in curve.get("notes") or []:
        lines.append("  注：%s" % note)
    return "\n".join(lines)


def _region_head_line(region):
    """`区间：MW >=40 kDa（ROI 连续积分）· 窗 0.15–2.85 cm` (§4.2 format_curve)."""
    label = str(region.get("label") or "")
    mode = region.get("mode")
    mode_txt = "ROI 连续积分" if mode == "roi" else ("窗内检出峰自动合并" if mode == "peaks" else "")
    win = region.get("window_cm")
    text = "区间：%s" % label
    if mode_txt:
        text += "（%s）" % mode_txt
    if isinstance(win, (list, tuple)) and len(win) == 2:
        text += " · 窗 %s–%s cm" % (_fmt_trim(win[0], 4), _fmt_trim(win[1], 4))
    return text


def _curve_diag_line(diag):
    """`诊断 泳道 2：ROI 123.4 vs 峰和 101.2 [3带]，Δ +22.2 / +18.0%` + 15 % flag (§4.2)."""
    bands = diag.get("bands_in_roi") or []
    text = ("诊断 泳道 %s：ROI %s vs 峰和 %s [%d带]"
            % (diag.get("lane"), _fmt_trim(diag.get("roi_area"), 1),
               _fmt_trim(diag.get("peaks_area"), 1), len(bands)))
    pct = diag.get("diff_pct")
    if pct is None:
        text += "，Δ %s / —" % _fmt_signed(diag.get("diff_area"), 1)
    else:
        text += "，Δ %s / %s%%" % (_fmt_signed(diag.get("diff_area"), 1), _fmt_signed(pct, 1))
        if abs(float(pct)) >= ROI_DIFF_WARN_PCT:
            text += " [!] 漏峰/拖尾" if float(pct) > 0 else " [!] 核对边界/基线"
    return text
