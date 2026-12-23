"""
quantify — series concentration quantification with sample_standard_ratio (ep-srz).

Evaluates the stored standard curve forward (area → equivalent concentration C_equiv in
`curve["unit"]`), divides each member by its `sample_standard_ratio` (default 1.0), and merges
active (`used: true`) members per declared sample series:

    single (n_used == 1):  point estimate only (`conc_sd = None`, `sem = None`), plus `common_pct`
    mean   (n_used >= 2):  normalized inverse-variance weighted mean, sample SD, and SEM
    ratio  (n_used >= 2, >= 2 distinct ratios):
        sample_fit="linear":  through-origin WLS slope C_equiv = conc * ratio,
                              with free-intercept linearity check when n_used >= 3
        sample_fit="power":   2-parameter weighted NLS C_equiv = scale * ratio^exponent
                              (conc = scale at ratio = 1)
        sample_fit="log-log": log10-log10 OLS log10(C_equiv) = log10(scale) + exponent * log10(ratio)
                              (conc = scale at ratio = 1)

Common-mode relative uncertainty (`common_pct`) combines the shared calibration-line uncertainty
(which does NOT shrink with replicate count) and optional `--load-cv` in quadrature.
"""

import math
import re

from .contracts import (
    BASELINES,
    FITS,
    FLANK_CM,
    FUZZ,
    NO_SCATTER_NOTE,
    QUANT_KIND,
    REGION_MODES,
    REPORT_KIND,
    ROI_DIFF_WARN_PCT,
    SKIP_NOTE,
    VERSION,
    _SKIP_NOTE_RE,
)
from .curve import _linfit, _parse_band_spec, _power_nls_fit, _sig_or_none
from .layout import _fmt_eq, _fmt_fixed, _fmt_sig, _fmt_signed, _fmt_trim, _fmt_value
from .values import _area_of, _finite_number, _num, _num_or_none, _runs
from .roi import (diagnostic_subset, inherit_dens_roi, measure_roi_lane, normalize_region,
                  parse_roi_flag, region_diagnostic_note, region_for_output,
                  resolve_region_window)


# ------------------------------------------------------------------ parsers

_MEMBER_RE = re.compile(r"^\s*([0-9]+)(?::([^@,\s]*))?(?:@([^\s@:]+))?\s*$")


def _member_indices(band_spec):
    """A `--sample` member's band spec → the 1-based indices it names (`[]` for `None`).

    `None` means "pick the band" (strongest / `--sample-band` window / largest area); an `int` is
    one band; a canonical `'2+3'` string — or a list/tuple of ints — is a multi-band sum.
    """
    if band_spec is None:
        return []
    try:
        if isinstance(band_spec, (list, tuple)):
            return [int(part) for part in band_spec]
        if isinstance(band_spec, str):
            return [int(part) for part in band_spec.split("+")]
        return [int(band_spec)]
    except (TypeError, ValueError):
        raise RuntimeError("quantify：多带和的每一段都必须是正整数（收到 %r）" % (band_spec,))


def _member_band_key(band_spec, bands):
    """The `members[].band` value: a single band's index (`int`) or the canonical `'2+3'` sum."""
    if band_spec is not None and isinstance(band_spec, (str, list, tuple)):
        if band_spec in ("roi", "peaks"):
            return band_spec
        return "+".join(str(index) for index in sorted(_member_indices(band_spec)))
    return bands[0].get("index")


def parse_sample(text):
    """Parse `--sample NAME=LANE[:BAND][@RATIO],...` into `{"name": str, "members": [...]}`.

    `:BAND` is one 1-based index (`:2`) or a multi-band sum (`:2+3`), stored canonically as
    `'2+3'` only when it really sums several bands; the same grammar as `--std` (`*` is not a
    sample selector).  ep-3jv also accepts the region tokens `:roi` (that lane's continuous ROI
    integral) and `:peaks` (auto-merge of the bands inside the ROI window), single tokens never
    mixed with `+`; `quantify` validates that a region is active for them.  Within a series,
    `@RATIO` (`sample_standard_ratio > 0`) must be either omitted for every member (defaulting to
    `1.0`) or given for every member; mixing is refused.  Duplicate lanes in the same series are
    refused.
    """
    raw = "" if text is None else str(text).strip()
    if not raw or "=" not in raw:
        raise RuntimeError("--sample 格式应为 NAME=LANE[:BAND][@RATIO],...（收到 %r）" % (text,))
    name, _, body = raw.partition("=")
    name = name.strip()
    if not name:
        raise RuntimeError("--sample 缺少样品名：%r" % (text,))
    if not body.strip():
        raise RuntimeError("--sample %s 没有成员泳道" % name)

    members = []
    seen_lanes = set()
    has_ratio = []
    for raw_tok in body.split(","):
        tok = raw_tok.strip()
        if not tok:
            raise RuntimeError("--sample %s 里有空成员：%r" % (name, text))
        m = _MEMBER_RE.match(tok)
        if not m:
            raise RuntimeError("--sample %s 的成员格式不对：%r（应为 LANE[:BAND][@RATIO]，"
                               "多带写成 LANE:2+3）" % (name, tok))
        lane = int(m.group(1))
        if lane < 1:
            raise RuntimeError("--sample %s 的泳道号必须 ≥ 1：%r" % (name, tok))
        if lane in seen_lanes:
            raise RuntimeError("--sample %s 里泳道 %d 出现了两次" % (name, lane))
        seen_lanes.add(lane)

        band = None
        if m.group(2) is not None:
            band = _parse_band_spec(m.group(2), "--sample %s" % name, tok)
            if band == "*":
                raise RuntimeError("--sample %s 不支持 *（那条是整条泳道；要合计多个带写成 "
                                   "LANE:2+3）：%r" % (name, tok))

        ratio = None
        if m.group(3) is not None:
            try:
                ratio = float(m.group(3))
            except ValueError:
                raise RuntimeError("--sample %s 里 %r 的 ratio 不是数字" % (name, tok))
            if not math.isfinite(ratio) or ratio <= 0.0:
                raise RuntimeError("--sample %s 里 %r 的 ratio 必须是正有限数" % (name, tok))
            has_ratio.append(True)
        else:
            has_ratio.append(False)

        members.append({"lane": lane, "band": band, "ratio": ratio})

    if any(has_ratio) and not all(has_ratio):
        raise RuntimeError("--sample %s 不能混用省略与显式 @RATIO（要么全写，要么全省略）" % name)
    for member in members:
        if member["ratio"] is None:
            member["ratio"] = 1.0
    return {"name": name, "members": members}


def parse_sample_band(text):
    """Parse `--sample-band LO,HI` (kDa window) → `(lo, hi)` or `None`."""
    if text is None or not str(text).strip():
        return None
    raw = str(text).strip()
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 2:
        raise RuntimeError("--sample-band 格式应为 LO,HI（kDa 窗口，收到 %r）" % (text,))
    try:
        lo, hi = float(parts[0]), float(parts[1])
    except ValueError:
        raise RuntimeError("--sample-band 需要两个数字（收到 %r）" % (text,))
    if not (math.isfinite(lo) and math.isfinite(hi)) or lo <= 0.0 or hi < lo:
        raise RuntimeError("--sample-band 范围无效（需要 0 < LO <= HI，收到 %r）" % (text,))
    return (lo, hi)


def parse_drop_sample(values):
    """Parse repeatable `--drop-sample` (single int or comma-separated ints) → `set[int]`."""
    out = set()
    if not values:
        return out
    items = [values] if isinstance(values, (str, int)) else list(values)
    for item in items:
        for tok in str(item).split(","):
            s = tok.strip()
            if not s:
                continue
            if not re.fullmatch(r"[0-9]+", s) or int(s) < 1:
                raise RuntimeError("--drop-sample 需要正整数泳道号（收到 %r）" % (tok,))
            out.add(int(s))
    return out


# ------------------------------------------------------------------ curve & dens checks

def _quant_range(curve):
    rng = curve.get("range")
    if not isinstance(rng, dict):
        raise RuntimeError("quantify：curve 里没有 range（先用 curve 生成 curve.json）")
    bounds = []
    for key in ("volume_min", "volume_max"):
        value = rng.get(key)
        if not _finite_number(value):
            raise RuntimeError("quantify：curve 的 range 缺少数值 %s（重跑 curve）" % key)
        bounds.append(float(value))
    if bounds[1] < bounds[0]:
        raise RuntimeError("quantify：curve 的 range 反了（volume_min %.3f > volume_max %.3f）"
                           % (bounds[0], bounds[1]))
    return bounds[0], bounds[1]


def _quant_fit(curve):
    fit = curve.get("fit")
    if fit not in FITS:
        raise RuntimeError("quantify：curve 的 fit 不是 linear、power 或 log-log（收到 %r）" % (fit,))
    params = curve.get("fit_params")
    if not isinstance(params, dict):
        raise RuntimeError("quantify：curve 缺少 fit_params（重跑 curve）")
    required = ("intercept", "slope") if fit == "linear" else ("scale", "exponent")
    for key in required:
        if not _finite_number(params.get(key)):
            raise RuntimeError("quantify：curve 的 fit_params 缺少数值 %s（重跑 curve）" % key)
    return params, fit


def _quant_std_lanes(curve):
    points = curve.get("points")
    if not isinstance(points, list):
        raise RuntimeError("quantify：curve 里没有 points 列表（先用 curve 生成 curve.json）")
    lanes = set()
    for pos, point in enumerate(points, 1):
        if not isinstance(point, dict):
            raise RuntimeError("quantify：curve 的 points 里有不是对象的条目")
        entries = point.get("entries")
        if not isinstance(entries, list):
            raise RuntimeError("quantify：curve 的 points 第 %d 个点缺少 entries（重跑 curve）" % pos)
        for entry in entries:
            if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                raise RuntimeError("quantify：curve 的 points 第 %d 个点的 entries 条目不是 [泳道, 带]：%r"
                                   % (pos, entry))
            lane = entry[0]
            if isinstance(lane, bool) or not isinstance(lane, int) or lane < 1:
                raise RuntimeError("quantify：curve 的 entries 里的泳道号不是正整数：%r" % (lane,))
            lanes.add(lane)
    return lanes


def _quant_dens_lanes(dens):
    lanes = dens.get("lanes")
    if not isinstance(lanes, list) or not lanes:
        raise RuntimeError("quantify：dens 里没有 lanes（先用 measure 生成 dens.json）")
    by_no = {}
    for lane in lanes:
        if not isinstance(lane, dict):
            raise RuntimeError("quantify：dens 的 lanes 里有不是对象的条目")
        no = lane.get("lane")
        if isinstance(no, bool) or not isinstance(no, int) or no < 1:
            raise RuntimeError("quantify：dens 的泳道条目缺少正整数 lane（收到 %r）" % (no,))
        if no in by_no:
            raise RuntimeError("quantify：dens 里泳道 %d 出现了两次" % no)
        if not isinstance(lane.get("bands"), list):
            raise RuntimeError("quantify：dens 的泳道 %d 没有 bands 列表（重跑 measure）" % no)
        by_no[no] = lane
    return by_no


def _equiv_from_area(area, curve, fit_params):
    """Evaluate the stored curve forward: area → equivalent concentration in `curve['unit']`."""
    fit = curve.get("fit")
    if fit == "linear":
        val = float(fit_params["intercept"]) + float(fit_params["slope"]) * float(area)
    else:
        exponent = float(fit_params["exponent"])
        if area < 0.0 or (area == 0.0 and exponent < 0.0):
            raise RuntimeError("quantify：幂律标曲不能算负面积的 %r 次方（面积 %r）" % (exponent, area))
        val = float(fit_params["scale"]) * (float(area) ** exponent)
    if not _finite_number(val):
        raise RuntimeError("quantify：面积 %r 按标曲算出的浓度不是有限数（%r）" % (area, val))
    return float(val)


def _quant_stats(fit_params):
    """Stored fit statistics for uncertainty propagation, or `None` when unavailable.

    Supports both OLS (`space: "linear"` or legacy power `space: "log10"` with `sxx`/`mean_x`)
    and 2-parameter power NLS (`space: "nls"` with Gauss-Newton covariance in `(scale, exponent)`).
    """
    n = fit_params.get("n")
    if isinstance(n, bool) or not isinstance(n, int) or n <= 2:
        return None
    if fit_params.get("space") == "nls":
        values = (fit_params.get("residual_sd"), fit_params.get("scale_sd"),
                  fit_params.get("exponent_sd"), fit_params.get("cov_scale_exponent"),
                  fit_params.get("scale"), fit_params.get("exponent"))
        if not all(_finite_number(v) for v in values):
            return None
        s, sk, sb, cov_kb, scale, exponent = (float(v) for v in values)
        if s < 0.0 or sk < 0.0 or sb < 0.0:
            return None
        if abs(cov_kb) > sk * sb * (1.0 + 1e-4) + 1e-15:
            return None
        return {"mode": "nls", "s": s, "n": n, "scale_sd": sk, "exponent_sd": sb,
                "cov_kb": cov_kb, "scale": scale, "exponent": exponent}
    values = (fit_params.get("residual_sd"), fit_params.get("mean_x"), fit_params.get("sxx"))
    if not all(_finite_number(v) for v in values):
        return None
    s, mx, sxx = (float(v) for v in values)
    if s < 0.0 or sxx <= 0.0:
        return None
    return {"mode": "ols", "s": s, "n": n, "mx": mx, "sxx": sxx}


def _nls_line_var(x, stats):
    """Delta-method calibration-line variance g(x)^T Σ g(x) for power NLS at `x >= 0`."""
    if x < 0.0:
        return None
    if x == 0.0:
        return 0.0
    k, b = stats["scale"], stats["exponent"]
    xb = x ** b
    gk = xb
    gb = k * xb * math.log(x)
    sk, sb, cov = stats["scale_sd"], stats["exponent_sd"], stats["cov_kb"]
    var = gk * gk * sk * sk + 2.0 * gk * gb * cov + gb * gb * sb * sb
    return max(0.0, var) if math.isfinite(var) else None


def _prediction_sd(area, equiv, fit, stats):
    """1-sigma prediction SD of a single sample measurement at `area`."""
    x = float(area)
    if stats.get("mode") == "nls":
        var_line = _nls_line_var(x, stats)
        if var_line is None:
            return None
        sd = math.sqrt(stats["s"] ** 2 + var_line)
    elif fit in ("power", "log-log"):
        if x <= 0.0:
            return None
        u = math.log10(x)
        sd_log = stats["s"] * math.sqrt(1.0 + 1.0 / stats["n"] + (u - stats["mx"]) ** 2 / stats["sxx"])
        sd = float(equiv) * math.log(10.0) * sd_log
    else:
        sd = stats["s"] * math.sqrt(1.0 + 1.0 / stats["n"] + (x - stats["mx"]) ** 2 / stats["sxx"])
    return float(sd) if (_finite_number(sd) and sd >= 0.0) else None


def _line_sd(area, equiv, fit, stats):
    """1-sigma shared calibration-line SD at `area` (no leading `1`, does NOT shrink with sample n)."""
    x = float(area)
    if stats.get("mode") == "nls":
        var_line = _nls_line_var(x, stats)
        if var_line is None:
            return None
        sd = math.sqrt(var_line)
    elif fit in ("power", "log-log"):
        if x <= 0.0:
            return None
        u = math.log10(x)
        sd_log = stats["s"] * math.sqrt(1.0 / stats["n"] + (u - stats["mx"]) ** 2 / stats["sxx"])
        sd = float(equiv) * math.log(10.0) * sd_log
    else:
        sd = stats["s"] * math.sqrt(1.0 / stats["n"] + (x - stats["mx"]) ** 2 / stats["sxx"])
    return float(sd) if (_finite_number(sd) and sd >= 0.0) else None


# ------------------------------------------------------------------ band selection

def _select_band(lane, band_index, sample_band, baseline):
    """Pick the target band dict(s) in `lane` by explicit index(es), MW window, or max area.

    Always a list: one band for a single selector, one per summed index for a canonical
    ``'2+3'`` spec.  A multi-band spec never falls back to the window: every named index must
    exist in that lane, or the member is refused with the same voice as the single-band case.
    """
    no = lane["lane"]
    bands = [b for b in lane["bands"] if isinstance(b, dict)]
    if not bands:
        raise RuntimeError("quantify：泳道 %d 没有检测到任何条带" % no)

    if band_index is not None:
        wanted = _member_indices(band_index)
        by_index = {}
        for band in bands:
            index = band.get("index")
            if isinstance(index, int) and not isinstance(index, bool):
                by_index.setdefault(index, band)
        missing = [index for index in wanted if index not in by_index]
        if missing:
            if len(wanted) == 1:
                raise RuntimeError("quantify：泳道 %d 没有第 %d 号带" % (no, missing[0]))
            raise RuntimeError("quantify：泳道 %d 没有第 %s 号带（多带和 %r 的每个带都要在这条泳道里）"
                               % (no, _runs(missing), band_index))
        return [by_index[index] for index in wanted]

    if sample_band is not None:
        lo, hi = sample_band
        hits = []
        for b in bands:
            mw = b.get("mw_kda")
            if _finite_number(mw) and lo <= float(mw) <= hi:
                hits.append(b)
        if not hits:
            raise RuntimeError("quantify：泳道 %d 在 %.1f–%.1f kDa 窗口内没有匹配条带" % (no, lo, hi))
        if len(hits) > 1:
            raise RuntimeError("quantify：泳道 %d 在 %.1f–%.1f kDa 窗口内有 %d 条带（请用 LANE:BAND 指定）"
                               % (no, lo, hi, len(hits)))
        return [hits[0]]

    area_key = "area_" + baseline
    return [max(bands, key=lambda b: (float(b.get(area_key, 0.0)), -int(b.get("index", 0))))]


# ------------------------------------------------------------------ series estimators

def _weighted_mean(active):
    """Normalized inverse-variance weighted mean, weighted sample SD, and SEM."""
    k = len(active)
    concs = [m["_conc"] for m in active]
    sds = [m["_conc_sd"] for m in active]
    if all(sd is not None and sd > 0.0 for sd in sds):
        raw_w = [1.0 / (sd * sd) for sd in sds]
        w_sum = sum(raw_w)
        weights = [w / w_sum for w in raw_w]
    else:
        weights = [1.0 / k] * k

    mean_c = sum(w * c for w, c in zip(weights, concs))
    var = (k / (k - 1.0)) * sum(w * (c - mean_c) ** 2 for w, c in zip(weights, concs))
    sd = math.sqrt(max(0.0, var))
    sem = sd / math.sqrt(k)
    return {
        "conc": _num(mean_c, 3),
        "sd": _num(sd, 3),
        "sem": _num(sem, 3),
        "_conc": mean_c,
        "_sem": sem,
    }


def _round_conc_sd(sd):
    """Round regression conc_sd to 3 dp without collapsing small positive SDs to 0.0."""
    if sd is None or not _finite_number(sd):
        return None
    val = float(sd)
    if val == 0.0:
        return 0.0
    if abs(val) >= 0.005:
        return _num(val, 3)
    return _sig_or_none(val, 3)


def _ratio_regression(active, sample_fit="linear"):
    """Fit a multi-ratio dilution series (`linear`, `power`, or `log-log`).

    Returns `None` when fewer than 2 distinct ratios exist.  Otherwise returns the fit summary
    dict for `est["ratio"]` with internal `_conc` / `_conc_sd` fields stripped before saving.
    """
    ratios = [m["_ratio"] for m in active]
    if len({round(r, 9) for r in ratios}) < 2:
        return None
    equivs = [m["_equiv"] for m in active]
    sds = [m["_equiv_sd"] for m in active]
    has_sd_weights = all(sd is not None and sd > 0.0 for sd in sds)
    if has_sd_weights:
        weights = [1.0 / (sd * sd) for sd in sds]
    else:
        weights = [1.0] * len(active)

    k = len(active)
    if sample_fit == "power":
        nls = _power_nls_fit(ratios, equivs, weights=weights)
        scale = nls["scale"]
        exponent = nls["exponent"]
        r2 = nls["r2"]
        nonmonotonic = (
            not _finite_number(scale)
            or not _finite_number(exponent)
            or scale <= 0.0
            or exponent <= 0.0
        )
        return {
            "fit": "power",
            "space": "nls",
            "conc": _num(scale, 3) if _finite_number(scale) else None,
            "scale": _num(scale, 3) if _finite_number(scale) else None,
            "exponent": _num(exponent, 4) if _finite_number(exponent) else None,
            "scale_sd": _sig_or_none(nls["scale_sd"], 6),
            "exponent_sd": _sig_or_none(nls["exponent_sd"], 6),
            "cov_scale_exponent": _sig_or_none(nls["cov_kb"], 6),
            "residual_sd": _sig_or_none(nls["s"], 6),
            "r2": _num(r2, 4) if _finite_number(r2) else None,
            "nonlinear": False,
            "nonmonotonic": nonmonotonic,
            "_conc": scale,
            "_conc_sd": nls["scale_sd"],
        }

    if sample_fit == "log-log":
        line = _linfit([math.log10(r) for r in ratios], [math.log10(y) for y in equivs])
        exponent = line["b"]
        log_c = line["a"]
        r2 = line["r2"]
        scale = (10.0 ** log_c) if (-300.0 <= log_c <= 300.0) else math.inf
        nonmonotonic = (
            not _finite_number(scale)
            or not _finite_number(exponent)
            or scale <= 0.0
            or exponent <= 0.0
        )
        scale_sd = (
            None
            if (line["se_a"] is None or not _finite_number(scale))
            else scale * math.log(10.0) * line["se_a"]
        )
        stats_ok = line["s"] is not None
        return {
            "fit": "log-log",
            "space": "log10",
            "conc": _num(scale, 3) if _finite_number(scale) else None,
            "scale": _num(scale, 3) if _finite_number(scale) else None,
            "exponent": _num(exponent, 4) if _finite_number(exponent) else None,
            "scale_sd": _num_or_none(scale_sd, 4),
            "exponent_sd": _num_or_none(line["se_b"], 4),
            "residual_sd": _num_or_none(line["s"], 4),
            "sxx": _num_or_none(line["sxx"], 4) if stats_ok else None,
            "mean_x": _num_or_none(line["mx"], 4) if stats_ok else None,
            "r2": _num(r2, 4) if _finite_number(r2) else None,
            "nonlinear": False,
            "nonmonotonic": nonmonotonic,
            "_conc": scale,
            "_conc_sd": scale_sd,
        }

    s_xx = sum(w * r * r for w, r in zip(weights, ratios))
    s_xy = sum(w * r * y for w, r, y in zip(weights, ratios, equivs))
    s_yy = sum(w * y * y for w, y in zip(weights, equivs))
    if s_xx <= 0.0:
        return None

    slope = s_xy / s_xx
    res = [y - slope * r for r, y in zip(ratios, equivs)]
    rss = sum(w * e * e for w, e in zip(weights, res))
    s2 = rss / (k - 1.0)
    slope_sd = math.sqrt(max(0.0, s2 / s_xx))
    r2 = 1.0 - (rss / s_yy) if s_yy > 0.0 else 1.0

    intercept = None
    intercept_sd = None
    nonlinear = False
    if k >= 3:
        w_sum = sum(weights)
        r_bar = sum(w * r for w, r in zip(weights, ratios)) / w_sum
        y_bar = sum(w * y for w, y in zip(weights, equivs)) / w_sum
        d_rr = sum(w * (r - r_bar) ** 2 for w, r in zip(weights, ratios))
        d_ry = sum(w * (r - r_bar) * (y - y_bar) for w, r, y in zip(weights, ratios, equivs))
        if d_rr > 0.0:
            b1 = d_ry / d_rr
            b0 = y_bar - b1 * r_bar
            rss_free = sum(w * (y - (b0 + b1 * r)) ** 2 for w, r, y in zip(weights, ratios, equivs))
            s2_free = rss_free / (k - 2.0)
            scale_var = max(1.0, s2_free) if has_sd_weights else s2_free
            se_b0 = math.sqrt(max(0.0, scale_var * (1.0 / w_sum + (r_bar * r_bar) / d_rr)))
            intercept = _num(b0, 3)
            intercept_sd = _num(se_b0, 3)
            max_y = max(abs(y) for y in equivs)
            if se_b0 > 0.0 and abs(b0) > 2.5 * se_b0 and abs(b0) > 0.05 * max_y:
                nonlinear = True

    return {
        "fit": "linear",
        "conc": _num(slope, 3),
        "slope_sd": _num(slope_sd, 3),
        "r2": _num(r2, 4),
        "intercept": intercept,
        "intercept_sd": intercept_sd,
        "nonlinear": nonlinear,
        "_conc": slope,
        "_slope_sd": slope_sd,
    }


def _common_pct(active, fit, stats, load_cv):
    """Common-mode relative uncertainty (%) that does NOT shrink with replicate count."""
    curve_pct = None
    if stats is not None and active:
        rel_list = []
        for m in active:
            lsd = _line_sd(m["_area"], m["_equiv"], fit, stats)
            if lsd is not None and m["_equiv"] > 0.0:
                rel_list.append(100.0 * lsd / m["_equiv"])
        if len(rel_list) == len(active):
            curve_pct = sum(rel_list) / len(rel_list)

    if curve_pct is None and load_cv is None:
        return None
    total_sq = (curve_pct or 0.0) ** 2 + (load_cv or 0.0) ** 2
    return _num(math.sqrt(total_sq), 2)


# ------------------------------------------------------------------ region / mode (§4.3)

def _curve_region_key(region):
    """Comparable identity of a region for the inheritance conflict check: (kind, lo, hi)."""
    return (region.get("kind"), region.get("lo"), region.get("hi"))


def _resolve_quant_region(dens, curve, mode, region):
    """Resolve the active region + effective mode for `quantify` (§4.3 items 1-4).

    → (active_region or None, eff_mode ∈ {"band", "roi", "peaks"}, notes).

    * `curve["region"]` (a roi/peaks curve) is inherited automatically; an explicit flag/mode
      that disagrees with it is refused (single-line Chinese RuntimeError).
    * Without a curve region: `--mode auto` + no flag → classic band; a flag with `--mode
      peaks` (or auto) uses peaks; `--mode roi` without a curve region is allowed but carries an
      explicit warning note (standards and samples use different scales); `--mode peaks`/`roi`
      with no region at all is refused like `curve`.
    """
    if mode not in REGION_MODES:
        raise RuntimeError("quantify：--mode 只能是 auto、roi、peaks 或 band（收到 %r）" % (mode,))
    explicit_region = region
    if explicit_region is not None and not isinstance(explicit_region, dict):
        explicit_region = parse_roi_flag(mw_range=explicit_region)
    explicit_region = normalize_region(explicit_region) if explicit_region is not None else None

    curve_region = None
    curve_region_mode = None
    if isinstance(curve.get("region"), dict):
        cr = curve["region"]
        curve_region = normalize_region(cr)
        curve_region_mode = cr.get("mode") if cr.get("mode") in ("roi", "peaks") else "roi"

    if curve_region is not None and curve_region_mode is not None:
        # 1. inherit the curve's region and mode; refuse any disagreement
        if explicit_region is not None and _curve_region_key(explicit_region) != _curve_region_key(curve_region):
            raise RuntimeError(
                "curve 已用区间 %s / 模式 %s；标准道与样品道必须用同一区间和模式"
                "（去掉区间旗标/--mode，或重新 curve）"
                % (curve_region.get("label") or curve_region.get("spec"), curve_region_mode))
        if mode not in ("auto", curve_region_mode):
            raise RuntimeError(
                "curve 已用区间 %s / 模式 %s；标准道与样品道必须用同一区间和模式"
                "（去掉区间旗标/--mode，或重新 curve）"
                % (curve_region.get("label") or curve_region.get("spec"), curve_region_mode))
        return curve_region, curve_region_mode, []

    # no roi/peaks region on the curve (classic band curve, or a curve without region)
    if mode == "band":
        return None, "band", []
    if explicit_region is not None:
        eff = "roi" if mode == "auto" else mode
        if eff == "band":  # unreachable, kept for clarity
            return None, "band", []
        notes = []
        if eff == "roi":
            notes.append("标曲是单带模式而样品按 ROI 连续积分：标准与样品口径不同，仅作参考；"
                         "建议用同一区间重新 curve")
        return explicit_region, eff, notes
    if mode == "roi":
        raise RuntimeError("--mode roi 需要区间（--mw-range / --y-range / --rf-range，或 dens.json "
                           "由 measure 带区间生成）")
    if mode == "peaks":
        raise RuntimeError("--mode peaks 需要区间（--mw-range / --y-range / --rf-range，或 dens.json "
                           "由 measure 带区间生成）")
    return None, "band", []


def _roi_result_for_lane(dens, lane, lane_no, y0, y1):
    """`measure_roi_lane` at the gel-level window [y0, y1] for one dens lane (§3.1)."""
    flank_cm = float((dens.get("params") or {}).get("flank_cm") or FLANK_CM)
    return measure_roi_lane(lane, y0, y1, flank_cm)


def _peaks_bands(lane, y0, y1, lane_no):
    """The bands of `lane` inside [y0 − FUZZ, y1 + FUZZ] (dicts, by index) → list."""
    bands = [b for b in lane.get("bands") or [] if isinstance(b, dict)]
    hits = []
    for band in bands:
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


def _peaks_member_key(hits, lane_no):
    """`:peaks` auto-merge key: `int` for one band, canonical `'1+2+3'` for several."""
    if not hits:
        raise RuntimeError("quantify：泳道 %d 的区间内没有检出条带，--mode peaks 无法合并；"
                           "请改 --mode roi 做连续积分" % lane_no)
    if len(hits) == 1:
        return int(hits[0]["index"])
    return "+".join(str(int(b["index"])) for b in hits)


# ------------------------------------------------------------------ main quantify

def quantify(dens, curve, samples, *, sample_fit="linear", drop_sample=(), sample_band=None,
             load_cv=None, accept_extrapolation=False, dens_path="", curve_path="",
             mode="auto", region=None, mw_range=None, y_range=None, rf_range=None):
    """dens.json + curve.json + sample series → quant.json (ep-srz).

    ep-3jv (`docs/specs/roi-quantification.md` §4.3): `mode` ∈ auto|roi|peaks|band and the three
    mutually exclusive interval flags (`mw_range` / `y_range` / `rf_range` as typed text, or an
    already-parsed `region` dict) switch the sample members to the same ROI window as the curve.
    A `curve` carrying `region` is inherited; a conflicting flag/mode is refused; `--sample-band`
    conflicts with the three interval flags.
    """
    accept_extrapolation = bool(accept_extrapolation)
    if sample_fit not in FITS:
        raise RuntimeError("quantify：--sample-fit 只能是 linear、power 或 log-log（收到 %r）"
                           % (sample_fit,))
    if not isinstance(dens, dict):
        raise RuntimeError("quantify：dens 不是 dict（收到 %s）" % type(dens).__name__)
    if not isinstance(curve, dict):
        raise RuntimeError("quantify：curve 不是 dict（收到 %s）" % type(curve).__name__)
    if not samples:
        raise RuntimeError("quantify：至少需要一个 --sample 系列")
    if load_cv is not None:
        if not _finite_number(load_cv) or float(load_cv) < 0.0:
            raise RuntimeError("quantify：--load-cv 必须是非负数字（收到 %r）" % (load_cv,))
        load_cv = float(load_cv)
    region_dict = region
    if region_dict is not None and not isinstance(region_dict, dict):
        region_dict = parse_roi_flag(mw_range=region_dict)
    flag_region = parse_roi_flag(mw_range=mw_range, y_range=y_range, rf_range=rf_range)
    if flag_region is not None and region_dict is not None:
        raise RuntimeError("区间旗标互斥：--mw-range / --y-range / --rf-range 只能给一条")
    effective_region = flag_region if flag_region is not None else region_dict
    if sample_band is not None and effective_region is not None:
        raise RuntimeError("quantify：--sample-band 与 --mw-range / --y-range / --rf-range 互斥"
                           "（--sample-band 是按 kDa 窗口选带，不是积分区间）")
    active_region, eff_mode, region_notes = _resolve_quant_region(
        dens, curve, mode, effective_region)
    region_mode = eff_mode in ("roi", "peaks")
    gel_window = None
    region_out = None
    if region_mode:
        # The gel-level window from dens (§2.3), then every member integrates/sums inside it.
        source = dens.get("source") if isinstance(dens.get("source"), dict) else {}
        y_arr = None
        for lane0 in dens.get("lanes") or []:
            if isinstance(lane0, dict) and isinstance(lane0.get("profile"), dict):
                y_arr = lane0["profile"].get("y_cm")
                break
        try:
            gel_window = resolve_region_window(active_region, calibration=source.get("calibration"),
                                               window=source.get("window"), y=y_arr)
        except RuntimeError as exc:
            raise RuntimeError("quantify：%s" % exc)
        region_out = region_for_output(active_region, calibration=source.get("calibration"),
                                       window=source.get("window"), y=y_arr, mode=eff_mode)

    baseline = curve.get("baseline")
    if baseline not in BASELINES:
        raise RuntimeError("quantify：curve 的 baseline 必须是 flank（global 基线已移除；收到 %r）"
                           % (baseline,))
    fit_params, fit = _quant_fit(curve)
    unit = curve.get("unit")
    if not isinstance(unit, str) or not unit.strip():
        raise RuntimeError("quantify：curve 里没有 unit（先用 curve 生成 curve.json）")
    vmin, vmax = _quant_range(curve)
    std_lanes = _quant_std_lanes(curve)
    by_lane = _quant_dens_lanes(dens)
    stats = _quant_stats(fit_params)

    drop_set = parse_drop_sample(drop_sample)
    declared_lanes = set()
    for series in samples:
        for member in series["members"]:
            no = member["lane"]
            if no not in by_lane:
                raise RuntimeError("quantify：样品 %s 引用的泳道 %d 不在 dens 里（dens 有 %s）"
                                   % (series["name"], no, _runs(sorted(by_lane))))
            if no in std_lanes:
                raise RuntimeError("quantify：泳道 %d 是标曲泳道，不能作为样品（样品 %s）"
                                   % (no, series["name"]))
            if member.get("band") in ("roi", "peaks") and not region_mode:
                raise RuntimeError("quantify：--sample %s 的泳道 %d 用了 :%s，需要区间（--mw-range / "
                                   "--y-range / --rf-range，或 curve 由区间生成）"
                                   % (series["name"], no, member["band"]))
            declared_lanes.add(no)
    unknown_drops = sorted(drop_set - declared_lanes)
    if unknown_drops:
        raise RuntimeError("quantify：--drop-sample 指定的泳道不在任何 --sample 中：%s"
                           % _runs(unknown_drops))

    notes = list(region_notes)
    skipped_nos = sorted(no for no in by_lane if no in std_lanes)
    if skipped_nos:
        notes.append(SKIP_NOTE % (len(skipped_nos), _runs(skipped_nos)))
    if drop_set:
        notes.append("已剔除样品泳道 %s（原因：待补充）" % _runs(sorted(drop_set)))

    out_samples = []
    any_withheld = False
    diag_notes = []

    for series in samples:
        sname = series["name"]
        members_out = []
        internal = []
        for spec in series["members"]:
            no = spec["lane"]
            ratio = float(spec["ratio"])
            lane = by_lane[no]
            band_spec = spec["band"]
            diagnostic = None
            roi_result = None
            if region_mode and band_spec in ("roi", "peaks"):
                roi_result = _roi_result_for_lane(dens, lane, no, gel_window[0], gel_window[1])
                diagnostic = diagnostic_subset(no, roi_result, window_cm=gel_window, with_lane=False)
                if band_spec == "roi":
                    index = "roi"
                    y_cm = None
                    mw_kda = None
                    area = roi_result["area_flank"]
                    bands = []
                else:
                    hits = _peaks_bands(lane, gel_window[0], gel_window[1], no)
                    index = _peaks_member_key(hits, no)
                    y_cm = None
                    mw_kda = None
                    area = 0.0
                    for band in hits:
                        area += _area_of(band, no, "第 %s 个带" % band.get("index"), baseline)
                    bands = hits
            elif region_mode and band_spec is None:
                roi_result = _roi_result_for_lane(dens, lane, no, gel_window[0], gel_window[1])
                diagnostic = diagnostic_subset(no, roi_result, window_cm=gel_window, with_lane=False)
                if eff_mode == "roi":
                    index = "roi"
                    y_cm = None
                    mw_kda = None
                    area = roi_result["area_flank"]
                    bands = []
                else:  # peaks: auto-merge the bands inside the window
                    hits = _peaks_bands(lane, gel_window[0], gel_window[1], no)
                    index = _peaks_member_key(hits, no)
                    y_cm = None
                    mw_kda = None
                    area = 0.0
                    for band in hits:
                        area += _area_of(band, no, "第 %s 个带" % band.get("index"), baseline)
                    bands = hits
            else:
                bands = _select_band(lane, band_spec, sample_band, baseline)
                index = _member_band_key(band_spec, bands)
                # A multi-band member measures the SUM of its bands' flank areas (one peak's worth
                # of signal split across them); the curve is then evaluated on that sum exactly as
                # on a single band.  y_cm / mw_kda belong to one peak only, so a sum leaves them
                # empty.
                y_cm = bands[0].get("y_cm") if len(bands) == 1 else None
                mw_kda = bands[0].get("mw_kda") if len(bands) == 1 else None
                area = 0.0
                for band in bands:
                    area += _area_of(band, no, "第 %s 个带" % band.get("index"), baseline)
                if region_mode:
                    # explicit :BAND in a region mode keeps the classic band area, but the
                    # diagnostic still reports the window's ROI vs peaks numbers
                    roi_result = _roi_result_for_lane(dens, lane, no, gel_window[0], gel_window[1])
                    diagnostic = diagnostic_subset(no, roi_result, window_cm=gel_window,
                                                   with_lane=False)

            below = area < vmin - FUZZ
            above = area > vmax + FUZZ
            oor = bool(below or above)
            used = no not in drop_set

            equiv, equiv_sd, conc, conc_sd = None, None, None, None
            nonpos = False
            if not oor or accept_extrapolation:
                val = _equiv_from_area(area, curve, fit_params)
                if val <= 0.0:
                    nonpos = True
                else:
                    equiv = val
                    if stats is not None:
                        equiv_sd = _prediction_sd(area, equiv, fit, stats)
                    else:
                        any_withheld = True
                    conc = equiv / ratio
                    conc_sd = None if equiv_sd is None else (equiv_sd / ratio)

            member = {
                "lane": no,
                "band": index,
                "y_cm": None if y_cm is None else _num(y_cm, 4),
                "mw_kda": mw_kda,
                "ratio": _num(ratio, 4),
                "area": _num(area, 3),
                "equiv": None if equiv is None else _num(equiv, 3),
                "equiv_sd": None if equiv_sd is None else _num(equiv_sd, 3),
                "conc": None if conc is None else _num(conc, 3),
                "conc_sd": None if conc_sd is None else _num(conc_sd, 3),
                "out_of_range": oor,
                "used": used,
            }
            if diagnostic is not None:
                member["diagnostic"] = diagnostic
                diag = diagnostic
                if diag["diff_pct"] is not None and abs(diag["diff_pct"]) >= ROI_DIFF_WARN_PCT \
                        and roi_result["area_flank"] > 0.0:
                    diag_notes.append(region_diagnostic_note(no, roi_result["area_flank"],
                                                             roi_result["peaks_area"],
                                                             roi_result["diff_area"],
                                                             diag["diff_pct"]))
            members_out.append(member)
            internal.append({
                "lane": no,
                "band": index,
                "ratio": ratio,
                "_ratio": ratio,
                "_area": area,
                "_equiv": equiv,
                "_equiv_sd": equiv_sd,
                "_conc": conc,
                "_conc_sd": conc_sd,
                "oor": oor,
                "below": bool(below),
                "above": bool(above),
                "nonpos": nonpos,
                "used": used,
            })

        active = [m for m in internal if m["used"]]
        series_notes = []
        n_total = len(internal)
        n_used = len(active)

        bad_oor = [m["lane"] for m in active if m["oor"]] if not accept_extrapolation else []
        bad_nonpos = [m["lane"] for m in active if m["nonpos"]]

        if n_used == 0:
            est = {
                "method": None, "conc": None, "conc_sd": None, "sem": None,
                "common_pct": None, "n": n_total, "n_used": 0,
                "extrapolated": False,
                "mean": None, "ratio": None, "notes": ["所有成员均已剔除，无法合并"],
            }
            notes.append("样品 %s：所有成员均已剔除，不给合并浓度" % sname)
        elif bad_oor or bad_nonpos:
            reasons = []
            if bad_oor:
                reasons.append("泳道 %s 超出标曲范围（%s–%s）" % (_runs(bad_oor), _fmt_sig(vmin), _fmt_sig(vmax)))
            if bad_nonpos:
                reasons.append("泳道 %s 拟合值不为正" % _runs(bad_nonpos))
            msg = "；".join(reasons) + "，不给合并浓度（可 --drop-sample 剔除后重算）"
            series_notes.append(msg)
            notes.append("样品 %s：%s" % (sname, msg))
            est = {
                "method": None, "conc": None, "conc_sd": None, "sem": None,
                "common_pct": None, "n": n_total, "n_used": n_used,
                "extrapolated": False,
                "mean": None, "ratio": None, "notes": series_notes,
            }
        else:
            extrap_active = [m for m in active if m["oor"]]
            is_extrap = bool(accept_extrapolation and extrap_active)
            if is_extrap:
                low_lanes = [m["lane"] for m in extrap_active if m["below"]]
                high_lanes = [m["lane"] for m in extrap_active if m["above"]]
                parts = []
                if low_lanes:
                    parts.append("泳道 %s 低于标曲范围（%s–%s）" % (_runs(low_lanes), _fmt_sig(vmin), _fmt_sig(vmax)))
                if high_lanes:
                    parts.append("泳道 %s 高于标曲范围（%s–%s）" % (_runs(high_lanes), _fmt_sig(vmin), _fmt_sig(vmax)))
                warn = "；".join(parts) + "，结果含外推"
                series_notes.append(warn)
                notes.append("样品 %s：%s" % (sname, warn))

            if n_used == 1:
                m0 = active[0]
                cpct = _common_pct(active, fit, stats, load_cv)
                est = {
                    "method": "single",
                    "conc": _num(m0["_conc"], 3),
                    "conc_sd": None,
                    "sem": None,
                    "common_pct": cpct,
                    "n": n_total,
                    "n_used": 1,
                    "extrapolated": is_extrap,
                    "mean": {"conc": _num(m0["_conc"], 3), "sd": None, "sem": None},
                    "ratio": None,
                    "notes": series_notes,
                }
            else:
                mean_est = _weighted_mean(active)
                ratio_est = _ratio_regression(active, sample_fit=sample_fit)
                ratio_bad = False
                if ratio_est is not None and ratio_est.get("nonmonotonic"):
                    warn = "该系列稀释响应不单调（%s 拟合指数 ≤ 0），ratio 合并不可信" % sample_fit
                    series_notes.append(warn)
                    notes.append("样品 %s：%s" % (sname, warn))
                    ratio_bad = True
                elif ratio_est is not None and ratio_est.get("nonlinear"):
                    warn = "该系列上样比例不线性（截距显著偏离原点），ratio 合并不可信"
                    series_notes.append(warn)
                    notes.append("样品 %s：%s" % (sname, warn))
                    ratio_bad = True
                use_ratio = ratio_est is not None and not ratio_bad
                method = "ratio" if use_ratio else "mean"
                conc_val = ratio_est["conc"] if use_ratio else mean_est["conc"]
                if use_ratio:
                    if sample_fit == "linear":
                        conc_sd_val = ratio_est["slope_sd"]
                    else:
                        conc_sd_val = _round_conc_sd(ratio_est.get("_conc_sd"))
                else:
                    conc_sd_val = mean_est["sem"]
                cpct = _common_pct(active, fit, stats, load_cv)
                est = {
                    "method": method,
                    "conc": conc_val,
                    "conc_sd": conc_sd_val,
                    "sem": mean_est["sem"],
                    "common_pct": cpct,
                    "n": n_total,
                    "n_used": n_used,
                    "extrapolated": is_extrap,
                    "mean": {k: v for k, v in mean_est.items() if not k.startswith("_")},
                    "ratio": None if ratio_est is None else {k: v for k, v in ratio_est.items() if not k.startswith("_")},
                    "notes": series_notes,
                }

        out_samples.append({
            "name": sname,
            "band_mw": list(sample_band) if sample_band is not None else None,
            "members": members_out,
            "est": est,
        })

    if stats is None and any_withheld:
        notes.append(NO_SCATTER_NOTE)
    if diag_notes:
        notes.extend(diag_notes)

    out = {
        "kind": QUANT_KIND,
        "version": VERSION,
        "baseline": baseline,
        "fit": fit,
        "sample_fit": sample_fit,
        "unit": unit,
        "load_cv_pct": None if load_cv is None else _num(load_cv, 2),
        "accept_extrapolation": accept_extrapolation,
        "source": {
            "dens": dens_path,
            "curve": curve_path,
            "samples": [s["name"] for s in samples],
            "sample_fit": sample_fit,
            "drop_sample": sorted(drop_set),
            "sample_band": list(sample_band) if sample_band is not None else None,
        },
        "samples": out_samples,
        "uncertainty": {"basis": "ols_prediction_and_series", "k": 1, "unit": unit},
        "notes": notes,
    }
    if region_out is not None:
        out["region"] = region_out
    return out


# ------------------------------------------------------------------ formatters

def _skipped_count(quant):
    for note in quant.get("notes") or []:
        match = _SKIP_NOTE_RE.match(str(note))
        if match:
            return int(match.group(1))
    return 0


def _curve_summary_bits(curve):
    if not isinstance(curve, dict):
        return []
    bits = []
    rng = curve.get("range")
    params = curve.get("fit_params")
    unit = curve.get("unit") or ""
    if isinstance(rng, dict) and _finite_number(rng.get("mass_min")) and _finite_number(rng.get("mass_max")):
        bits.append("标曲 %s–%s %s" % (_fmt_trim(rng["mass_min"], 3), _fmt_trim(rng["mass_max"], 3), unit))
    if isinstance(params, dict):
        n = params.get("n")
        if isinstance(n, int) and not isinstance(n, bool):
            bits.append("%d 点" % n)
        if _finite_number(params.get("r2")):
            bits.append("r² %s" % _fmt_fixed(params["r2"], 4))
    return bits


def format_quant(quant, curve=None):
    """Terminal summary table for series-based quantification."""
    baseline = quant.get("baseline") or "flank"
    fit = quant.get("fit") or "linear"
    sample_fit = quant.get("sample_fit") or "linear"
    unit = str(quant.get("unit") or "ug")
    if sample_fit == "linear":
        head = "[定量] 基线 %s · %s · %s" % (baseline, fit, unit)
    else:
        head = "[定量] 基线 %s · 标曲 %s · 样品 %s · %s" % (baseline, fit, sample_fit, unit)
    bits = _curve_summary_bits(curve)
    if bits:
        head += "（%s）" % "，".join(bits)
    skipped = _skipped_count(quant)
    if skipped:
        head += "；跳过 %d 条标准道" % skipped

    lines = [head]
    region = quant.get("region")
    if isinstance(region, dict):
        lines.append(_quant_region_line(region))
    accept_extrap = bool(quant.get("accept_extrapolation"))
    for s in quant.get("samples") or []:
        est = s.get("est") or {}
        method = est.get("method")
        n_used = est.get("n_used", 0)
        n_tot = est.get("n", 0)
        if est.get("conc") is None:
            summary = "—（无法合并）"
        elif method == "single":
            summary = "%s %s（single, n=1）" % (_fmt_value(est["conc"]), unit)
        else:
            sd = est.get("conc_sd")
            sd_txt = (" ± %s" % _fmt_sig(sd)) if _finite_number(sd) else ""
            ratio_info = est.get("ratio")
            rfit = (ratio_info.get("fit") if isinstance(ratio_info, dict) else None) or sample_fit
            method_lbl = ("%s %s" % (method, rfit)) if (method == "ratio" and rfit != "linear") else method
            summary = "%s%s %s（%s, n=%d/%d）" % (_fmt_value(est["conc"]), sd_txt, unit, method_lbl, n_used, n_tot)
            if isinstance(ratio_info, dict):
                if rfit in ("power", "log-log") and _finite_number(ratio_info.get("exponent")):
                    summary += "，exponent=%s" % _fmt_fixed(ratio_info["exponent"], 3)
                if _finite_number(ratio_info.get("r2")):
                    summary += "，ratio r²=%s" % _fmt_fixed(ratio_info["r2"], 4)
        cpct = est.get("common_pct")
        if _finite_number(cpct):
            summary += "，共同模 ±%s%%" % _fmt_trim(cpct, 2)
        if est.get("extrapolated"):
            summary += " [含外推]"
        lines.append("样品 %s：%s" % (s["name"], summary))

        for m in s.get("members") or []:
            tags = []
            if m.get("out_of_range"):
                if m.get("conc") is not None:
                    sd_txt = (" ± %s" % _fmt_sig(m["conc_sd"])) if _finite_number(m.get("conc_sd")) else ""
                    val_txt = "%s%s %s" % (_fmt_value(m["conc"]), sd_txt, unit)
                    tags.append("[外推]")
                elif accept_extrap:
                    val_txt = "拟合值非正（超标曲范围）"
                else:
                    val_txt = "超标曲范围"
            elif m.get("conc") is None:
                val_txt = "拟合值非正"
            else:
                sd_txt = (" ± %s" % _fmt_sig(m["conc_sd"])) if _finite_number(m.get("conc_sd")) else ""
                val_txt = "%s%s %s" % (_fmt_value(m["conc"]), sd_txt, unit)
            if not m.get("used", True):
                tags.append("[已剔除]")
            tag = (" " + " ".join(tags)) if tags else ""
            mw_txt = ("%.1f kDa" % m["mw_kda"]) if _finite_number(m.get("mw_kda")) else "— kDa"
            lines.append("  泳道 %d.%s（%s，ratio=%s，面积 %.1f）：%s%s"
                         % (m["lane"], m.get("band") or "?", mw_txt, _fmt_trim(m["ratio"], 3),
                            m["area"], val_txt, tag))
            diag = m.get("diagnostic")
            if isinstance(diag, dict):
                lines.append("    " + _quant_diag_text(diag, "ROI 24.1 vs 峰和 18.2 [2带], Δ +5.9/+24.5%"))

    for note in quant.get("notes") or []:
        lines.append("[i] %s" % note)
    return "\n".join(lines)


def _has_member_diag(quant):
    for s in quant.get("samples") or []:
        for m in s.get("members") or []:
            if isinstance(m.get("diagnostic"), dict):
                return True
    return False


def _quant_region_md(region):
    """One-line Markdown description of the active region for the report section 5."""
    label = str(region.get("label") or "")
    mode = region.get("mode")
    mode_txt = "ROI 连续积分" if mode == "roi" else ("窗内检出峰自动合并" if mode == "peaks" else "")
    win = region.get("window_cm")
    text = "- **区间**：`%s`" % label
    if mode_txt:
        text += "（%s）" % mode_txt
    if isinstance(win, (list, tuple)) and len(win) == 2:
        text += "，窗 `%s–%s cm`" % (_fmt_trim(win[0], 4), _fmt_trim(win[1], 4))
    return text


def _diag_md_row(lane, who, diag):
    """One Markdown table row of the section 5 diagnostic table (§4.3)."""
    bands = diag.get("bands_in_roi") or []
    pct = diag.get("diff_pct")
    pct_txt = "—" if pct is None else "%s%%" % _fmt_signed(pct, 1)
    diff_txt = "—" if diag.get("diff_area") is None else _fmt_signed(diag.get("diff_area"), 1)
    if pct is None:
        status = "—"
    elif abs(float(pct)) >= ROI_DIFF_WARN_PCT:
        status = "峰和偏低（漏峰/拖尾）" if float(pct) > 0 else "峰和偏高（核对边界）"
    else:
        status = "OK"
    return ("| %s | %s | %s | %s | %d | %s | %s | %s |"
            % ("—" if lane is None else lane, who, _fmt_trim(diag.get("roi_area"), 1),
               _fmt_trim(diag.get("peaks_area"), 1), len(bands), diff_txt, pct_txt, status))


def _quant_region_line(region):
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


def _quant_diag_text(diag, _template=None):
    """`ROI 24.1 vs 峰和 18.2 [2带], Δ +5.9/+24.5%` + 15 % flags (§4.3 format_quant)."""
    bands = diag.get("bands_in_roi") or []
    text = ("ROI %s vs 峰和 %s [%d带]" % (_fmt_trim(diag.get("roi_area"), 1),
                                         _fmt_trim(diag.get("peaks_area"), 1), len(bands)))
    pct = diag.get("diff_pct")
    if pct is None:
        text += ", Δ %s/—" % _fmt_signed(diag.get("diff_area"), 1)
    else:
        text += ", Δ %s/%s%%" % (_fmt_signed(diag.get("diff_area"), 1), _fmt_signed(pct, 1))
        tol = float(pct)
        if abs(tol) >= ROI_DIFF_WARN_PCT:
            text += " [!] 可能漏峰/拖尾" if tol > 0 else " [!] 核对边界/基线"
    return text


def _curve_equation_md(curve):
    if not isinstance(curve, dict):
        return "（未提供 curve.json）"
    fit = curve.get("fit")
    fp = curve.get("fit_params") or {}
    unit = curve.get("unit") or ""
    if fit == "linear":
        slope = fp.get("slope", 0.0)
        intercept = fp.get("intercept", 0.0)
        sign = "-" if intercept < 0 else "+"
        eqn = "`C_equiv = %s · area %s %s` (%s)" % (_fmt_eq(slope), sign, _fmt_eq(abs(intercept)), unit)
    else:
        scale = fp.get("scale", 0.0)
        exp = fp.get("exponent", 0.0)
        eqn = "`C_equiv = %s · area^%s` (%s)" % (_fmt_eq(scale), _fmt_eq(exp), unit)
    r2 = fp.get("r2")
    rsd = fp.get("residual_sd")
    parts = [eqn]
    if _finite_number(r2):
        parts.append("r² = %s" % _fmt_fixed(r2, 4))
    if _finite_number(rsd):
        parts.append("residual SD = %s" % _fmt_sig(rsd))
    return "，".join(parts)


def _sample_fit_desc(sample_fit):
    if sample_fit == "power":
        return "非线性最小二乘幂律拟合 `C_equiv = scale · ratio^exponent`（`conc = scale`，即 ratio=1 当量浓度）"
    if sample_fit == "log-log":
        return "双对数线性拟合 `log10(C_equiv) = log10(scale) + exponent · log10(ratio)`（`conc = scale`，即 ratio=1 当量浓度）"
    return "过原点加权线性拟合 `C_equiv = conc · ratio`"


def format_quant_report(quant, curve=None):
    """Standalone Markdown report (kind: ep-craft-densitometry-report) for `quantify --report`."""
    unit = str(quant.get("unit") or "ug")
    baseline = quant.get("baseline") or "flank"
    fit = quant.get("fit") or "linear"
    sample_fit = quant.get("sample_fit") or "linear"
    accept_extrap = bool(quant.get("accept_extrapolation"))
    extrap_txt = "允许外推（`--accept-extrapolation`，超范围数值仅供参考）" if accept_extrap else "默认拒绝外推"

    md = [
        "<!-- kind: %s -->" % REPORT_KIND,
        "# SDS-PAGE 定量报告",
        "",
        "## 1. 标准曲线与口径",
        "",
        "- **基线 / 拟合**：`%s` / `%s`（单位：`%s`）" % (baseline, fit, unit),
        "- **标曲方程**：%s" % _curve_equation_md(curve),
        "- **样品稀释拟合**：`%s`（%s）" % (sample_fit, _sample_fit_desc(sample_fit)),
        "- **换算口径**：`conc_i = C_equiv_i / sample_standard_ratio_i`（当量浓度直算，跳过质量中间步；默认 ratio=1 为等体积当量）",
        "- **外推口径**：%s" % extrap_txt,
        "",
        "## 2. 样品系列汇总",
        "",
        "| 样品 | 有效/总道数 | 口径 | 合并浓度 (%s) | 随机误差 (SEM) | 共同模误差 (%%) | ratio r² |" % unit,
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]

    for s in quant.get("samples") or []:
        est = s.get("est") or {}
        method = est.get("method") or "—"
        rinfo = est.get("ratio")
        rfit = (rinfo.get("fit") if isinstance(rinfo, dict) else None) or sample_fit
        if method == "ratio" and rfit in ("power", "log-log"):
            method_lbl = "ratio (%s)" % rfit
        else:
            method_lbl = method
        if est.get("extrapolated") and method != "—":
            method_lbl = "%s（含外推）" % method_lbl
        conc_txt = _fmt_value(est["conc"]) if _finite_number(est.get("conc")) else "—"
        err_val = est.get("conc_sd") if (method == "ratio" and rfit in ("power", "log-log")) else est.get("sem")
        sem_txt = ("±%s" % _fmt_sig(err_val)) if _finite_number(err_val) else "—"
        cpct_txt = ("±%s%%" % _fmt_trim(est["common_pct"], 2)) if _finite_number(est.get("common_pct")) else "—"
        r2_txt = _fmt_fixed(rinfo["r2"], 4) if isinstance(rinfo, dict) and _finite_number(rinfo.get("r2")) else "—"
        md.append("| %s | %d / %d | %s | %s | %s | %s | %s |"
                  % (s["name"], est.get("n_used", 0), est.get("n", 0), method_lbl,
                     conc_txt, sem_txt, cpct_txt, r2_txt))

    md.extend([
        "",
        "## 3. 各系列成员明细",
        "",
    ])
    for s in quant.get("samples") or []:
        md.append("### %s" % s["name"])
        md.append("")
        md.append("| 泳道 | 带 | MW (kDa) | ratio | 面积 (gray·cm) | 标曲当量 (%s) | 换算浓度 (%s) | 状态 |" % (unit, unit))
        md.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
        for m in s.get("members") or []:
            mw_txt = ("%.1f" % m["mw_kda"]) if _finite_number(m.get("mw_kda")) else "—"
            eq_txt = _fmt_value(m["equiv"]) if _finite_number(m.get("equiv")) else "—"
            c_txt = _fmt_value(m["conc"]) if _finite_number(m.get("conc")) else "—"
            if _finite_number(m.get("conc_sd")) and c_txt != "—":
                c_txt = "%s ± %s" % (c_txt, _fmt_sig(m["conc_sd"]))
            if not m.get("used", True):
                status = "剔除"
            elif m.get("out_of_range"):
                if m.get("conc") is not None:
                    status = "外推（超范围）"
                elif accept_extrap:
                    status = "超范围/非正"
                else:
                    status = "超范围"
            elif m.get("conc") is None:
                status = "非正"
            else:
                status = "有效"
            md.append("| %d | %s | %s | %s | %.3f | %s | %s | %s |"
                      % (m["lane"], m.get("band") or "—", mw_txt, _fmt_trim(m["ratio"], 3),
                         m["area"], eq_txt, c_txt, status))
        md.append("")

    md.extend([
        "## 4. 误差来源说明",
        "",
        "- **随机误差（SEM）**：来自同一样品多泳道之间的离散度，随有效泳道数 `n_used` 增大而缩小（`SD / √n_used`）；单道（`n_used = 1`）不报随机误差。",
        "- **共同模误差（common_pct）**：来自标曲回归线本身的共享不确定度与 `--load-cv` 加样误差的方和根，**不随样本重复次数 `n` 缩小**。",
    ])

    has_diag = isinstance(quant.get("region"), dict) or _has_member_diag(quant) \
        or (isinstance(curve, dict) and bool(curve.get("diagnostics")))
    if has_diag:
        region = quant.get("region") if isinstance(quant.get("region"), dict) else None
        if region is None and isinstance(curve, dict) and isinstance(curve.get("region"), dict):
            region = curve["region"]
        md.extend(["", "## 5. 区间连续积分 vs 检出峰之和诊断", ""])
        if region is not None:
            md.append(_quant_region_md(region))
            md.append("")
        md.extend([
            "| 泳道 | 质量或样品 | ROI 面积 | 峰和 | 带数 | Δ 面积 | Δ% | 状态 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ])
        curve_diags = curve.get("diagnostics") if isinstance(curve, dict) else None
        if isinstance(curve_diags, list):
            for d in curve_diags:
                if isinstance(d, dict):
                    md.append(_diag_md_row(d.get("lane"), _fmt_trim(d.get("mass"), 3), d))
        for s in quant.get("samples") or []:
            for m in s.get("members") or []:
                d = m.get("diagnostic")
                if isinstance(d, dict):
                    md.append(_diag_md_row(m.get("lane"), s.get("name") or "—", d))
        md.append("")

    notes = quant.get("notes") or []
    if notes:
        section = "## 6. 备注" if has_diag else "## 5. 备注"
        md.extend(["", section, ""])
        for note in notes:
            md.append("- %s" % note)
    md.append("")
    return "\n".join(md)
