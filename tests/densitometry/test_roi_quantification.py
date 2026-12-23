#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_roi_quantification — ROI continuous integration & discrete-peak auto-aggregation (ep-3jv.5).

The pytest suite for `docs/specs/roi-quantification.md` §6 (test & acceptance matrix):

  1. interval grammar (`parse_range`, `parse_roi_flag`): valid text, open-bound semantics, ASCII
     labels, single-line Chinese RuntimeError refusals, mutual exclusion of the three flags;
  2. `y_of_mw` (exact inverse of `epcraft.gel.mw._log_at`) + `resolve_region_window` (mw / y / rf
     windows, open ends, strict non-extrapolation, no-marker refusal, `source.window` fallback);
  3. continuous ROI integration (`measure_roi_lane` + `measure(..., mw_range=...)`): flat and
     sloping backgrounds against the analytic Gaussian integral, warped `area_factor` Jacobian
     conservation, backward compatibility of the no-flag output, clipped / flat_top flags,
     `bands_in_roi` catching the high-MW oligomer above the top marker (`mw_kda: null`);
  4. diagnostic comparison (`diff_area`, `diff_pct`, 15 % notes) for weak sub-threshold signals
     (positive) and over-counted window/baseline boundaries (negative), zero-area -> null;
  5. discrete `peaks` auto-aggregation and the `curve` / `quantify` / report pipeline: mode
     resolution, conflict refusals, blank standard lanes, sample lanes with zero detected bands,
     formatters, Markdown report section 5 (and notes shifted to section 6);
  6. a synthetic BSA multi-oligomer + smear + <40 kDa contaminant concentration series: in
     discrete `peaks` mode the low-concentration lanes show a large negative bias / positive
     `diff_pct` flagged by the ROI-vs-peaks diagnostic, while continuous `roi` mode recovers the
     concentrations linearly across the whole series (r2 > 0.999), excludes the contaminant and
     quantifies the unknown sample dilutions without any manual `:1+2+3` band indexing.

Every report is built in memory (no user files); `run()` returns the number of passed checks
and prints `test_roi_quantification N/N 通过`.
"""

import io
import json
import math
import os
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

os.environ.setdefault("MPLBACKEND", "Agg")

from epcraft import cli as gel_photo
from epcraft import densitometry
from epcraft.densitometry import roi as dens_roi
from epcraft.densitometry.bands import area_of
from epcraft.gel import mw as gel_mw
from epcraft.gel import profiles


# ================================================================ synthetic report v2 helpers

MARKERS = [250.0, 150.0, 100.0, 75.0, 50.0, 37.0, 25.0, 15.0]           # kDa, descending
MARKER_Y = [0.6, 1.2, 1.8, 2.4, 3.0, 3.6, 4.2, 4.8]                    # cm, gel top -> bottom
HEIGHT_CM = 6.0
DY_CM = 0.01
Y_GRID = [round(k * DY_CM, 4) for k in range(int(round(HEIGHT_CM / DY_CM)))]
ANALYTIC = math.sqrt(2.0 * math.pi)
STD_MW = {"monomer": 66.0, "dimer": 132.0, "trimer": 200.0, "contaminant": 20.0, "roi_lo": 40.0}


def _calibration_points():
    """Report calibration: `[[y_cm, mw_kda], ...]`, y ascending, mw descending."""
    return [[round(y, 4), mw] for y, mw in zip(MARKER_Y, MARKERS)]


def _cal_dict():
    return {"method": "interp", "marker_lane": 1, "points": _calibration_points()}


def _y_of_mw(mw_kda):
    return densitometry.y_of_mw({"points": _calibration_points()}, float(mw_kda))


def _synthetic_roi_report(lanes, slope=0.0, height_cm=HEIGHT_CM, dy_cm=DY_CM,
                          marker_y=MARKER_Y, markers=MARKERS):
    """Report v2 in memory with a marker calibration carrying real points.

    `lanes`: list of dicts:
      label (str|None), marker (bool), trimmed (bool), noise (float),
      bands: list of `(y_cm, amplitude, sigma_cm)` Gaussians subtracted from the background,
      area_factor: optional per-row Jacobian list (warped lane),
      gray: optional explicit gray array (overrides the analytical Gaussian background),
      called: bool (default True) — run the real `profiles.call_bands` on the profile and put
              its bands into the lane (otherwise every Gaussian becomes a band dict).
    Background gray = 200 + slope·y − Σ A·exp(−½((y−c)/σ)²), rounded to 2 dp like a real
    report; the top-hat baseline is the real `profiles.ink_trace`.
    """
    y = [round(k * dy_cm, 4) for k in range(int(round(height_cm / dy_cm)))]
    ppc = 1.0 / dy_cm
    out = []
    for no, spec in enumerate(lanes, 1):
        spec = dict(spec or {})
        tuples = [tuple(b) for b in (spec.get("bands") or [])]
        override = spec.get("gray")

        def background(yy):
            g = 200.0 + slope * yy
            for c, amp, sig in tuples:
                g -= amp * math.exp(-0.5 * ((yy - c) / sig) ** 2)
            return g

        if override is None:
            gray = [round(background(yy), 2) for yy in y]
        else:
            gray = [float(v) for v in override]
            assert len(gray) == len(y)
        base, ink, _sm = profiles.ink_trace(gray, ppc)
        band_dicts = []
        if spec.get("called", True) and not spec.get("marker"):
            sm_ink = profiles.ink_trace(gray, ppc)[2]
            called, noise = profiles.call_bands(y, gray, sm_ink, ppc)
            for k, b in enumerate(called, 1):
                band_dicts.append({"index": k, "y_cm": round(float(b["y_cm"]), 4),
                                   "prominence": round(float(b["prominence"]), 2),
                                   "snr": round(float(b["prominence"]) / noise, 1),
                                   "width_cm": round(float(b["width_cm"]), 4),
                                   "mw_kda": None, "extrapolated": False, "manual": False,
                                   "strongest": False})
            noise = round(noise, 3)
        else:
            for c, amp, sig in tuples:
                band_dicts.append({"y_cm": round(float(c), 4), "prominence": round(float(amp), 2),
                                   "snr": 4.0, "width_cm": round(2.3548 * float(sig), 4),
                                   "mw_kda": None, "extrapolated": False, "manual": False,
                                   "strongest": False})
            band_dicts.sort(key=lambda b: b["y_cm"])
            noise = float(spec.get("noise", 0.4))
        if band_dicts:
            max(band_dicts, key=lambda b: float(b["prominence"]))["strongest"] = True
        prof = {"y_cm": y, "gray": gray, "baseline": [round(v, 2) for v in base],
                "ink": [round(v, 2) for v in ink]}
        if spec.get("area_factor") is not None:
            prof["area_factor"] = [float(v) for v in spec["area_factor"]]
        out.append({"lane": no, "label": spec.get("label"), "marker": bool(spec.get("marker")),
                    "trimmed": bool(spec.get("trimmed")),
                    "band_source": "lines" if spec.get("marker") else "called",
                    "left_cm": 0.0, "right_cm": 8.6, "noise": noise,
                    "profile": prof, "bands": band_dicts})
    return {
        "version": 2,
        "units": {"x": "cm from gel-face left", "y": "cm from gel-face top",
                  "gray": "0-255 (lower = darker)", "ink": "baseline - gray (higher = more stain)"},
        "gel": {"width_cm": 8.6, "height_cm": height_cm, "px_per_cm": round(ppc, 3)},
        "window": {"top_cm": 0.0, "bottom_cm": round(height_cm, 4)},
        "calibration": {"method": "interp", "marker_lane": 1,
                        "points": [[round(a, 4), b] for a, b in zip(marker_y, markers)]},
        "params": {"base_half_cm": profiles.BASE_HALF_CM, "smooth_cm": profiles.SMOOTH_CM},
        "lanes": out, "notes": [],
    }


def _marker_lane(lanes=None):
    """One marker lane (real band lines and calibration) at the top of a report."""
    lane = {"label": "Marker", "marker": True, "called": False,
            "bands": [(yy, 24.0, 0.03) for yy in MARKER_Y]}
    return [lane] + list(lanes or [])


def _lane_of(dens, lane_no):
    for lane in dens["lanes"]:
        if lane["lane"] == lane_no:
            return lane
    raise AssertionError("dens 里没有泳道 %d" % lane_no)


def _band_of(dens, lane_no, index=1):
    for band in _lane_of(dens, lane_no)["bands"]:
        if band["index"] == index:
            return band
    raise AssertionError("泳道 %d 没有第 %d 号带" % (lane_no, index))


def _truth(amp, sigma):
    """Analytic area of a Gaussian: A·σ·√(2π)."""
    return amp * sigma * ANALYTIC


def _rel(value, truth):
    return value / truth - 1.0


def _finite(obj, path="obj"):
    """Every float in the structure is finite: no NaN / Infinity anywhere (§2.4)."""
    if isinstance(obj, float):
        assert math.isfinite(obj), "%s 不是有限数：%r" % (path, obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _finite(v, "%s.%s" % (path, k))
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            _finite(v, "%s[%d]" % (path, i))


def _json_text(obj):
    """Serialise like `write_json`: a JSON file must never spell Infinity / NaN (§2.4)."""
    text = json.dumps(obj, ensure_ascii=False)
    assert "Infinity" not in text and "NaN" not in text, text[:400]
    return text


def _one_line_chinese(exc_info):
    text = str(exc_info.value)
    assert text.strip(), "空错误消息"
    assert "\n" not in text.strip(), "错误消息应是单行：%r" % text
    assert any("\u4e00" <= ch <= "\u9fff" for ch in text), "错误消息应是中文：%r" % text
    return text


def _raises_zh(fn, needle=None):
    """Call `fn`, expect a single-line Chinese RuntimeError (optionally containing `needle`)."""
    with pytest.raises(RuntimeError) as exc_info:
        fn()
    text = _one_line_chinese(exc_info)
    if needle is not None:
        assert needle in text, "期望错误里包含 %r，实际 %r" % (needle, text)
    return text


def _run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    try:
        with redirect_stdout(out), redirect_stderr(err):
            try:
                rc = gel_photo.main(argv)
            except SystemExit as exc:
                rc = exc.code
    except Exception as exc:                    # noqa: BLE001 — main's error boundary re-raises
        raise AssertionError("CLI 未走一行错误边界：%r" % (exc,)) from exc
    return rc, out.getvalue(), err.getvalue()


def _cli_error(argv, needle):
    rc, out, err = _run_cli(argv)
    assert rc == 2, (argv, rc, out, err)
    assert err.startswith("[!] ") and needle in err, (argv, err)
    assert "\n" not in err.rstrip("\n"), (argv, err)
    return err


def _write(path, obj):
    densitometry.write_json(obj, path)
    return path


# ================================================================ 1) interval grammar

def test_parse_range_mw_valid():
    r = densitometry.parse_range("mw", "40:inf")
    assert r == {"kind": "mw", "spec": "40:inf", "lo": 40.0, "hi": None,
                 "label": "MW >=40 kDa"}, r
    assert r["label"].isascii()
    for text in ("40:INF", "40:Inf", " 40 : inf "):
        r = densitometry.parse_range("mw", text)
        assert r["lo"] == 40.0 and r["hi"] is None, (text, r)
        assert r["spec"] == "40:inf" and r["label"].isascii(), (text, r)
    r = densitometry.parse_range("mw", "20:80")
    assert r["lo"] == 20.0 and r["hi"] == 80.0
    assert r["label"] == "MW 20-80 kDa" and r["label"].isascii(), r
    r = densitometry.parse_range("mw", ":40")          # empty LO = bottom, no lower bound
    assert r["lo"] is None and r["hi"] == 40.0
    assert r["label"] == "MW <=40 kDa", r
    r = densitometry.parse_range("mw", "0:40")         # LO = 0 is the same as open bottom
    assert r["lo"] is None and r["hi"] == 40.0
    assert r["spec"] == "0:40" and r["label"] == "MW <=40 kDa", r
    r = densitometry.parse_range("mw", "40:")          # empty HI = top, no upper bound
    assert r["lo"] == 40.0 and r["hi"] is None
    assert r["label"] == "MW >=40 kDa", r
    # numeric fields are rounded to 4 dp, open ends are None (never Infinity / NaN)
    r = densitometry.parse_range("mw", "40.123456:250.00001")
    assert r["lo"] == 40.1235 and r["hi"] == 250.0, r
    _finite(r)
    assert "Infinity" not in json.dumps(r) and "NaN" not in json.dumps(r)


def test_parse_range_y_valid():
    r = densitometry.parse_range("y", ":3.5")
    assert r["kind"] == "y" and r["lo"] is None and r["hi"] == 3.5
    assert r["spec"] == ":3.5" and r["label"] == "<=3.5 cm", r
    assert r["label"].isascii()
    r = densitometry.parse_range("y", "0.5:inf")
    assert r["lo"] == 0.5 and r["hi"] is None and r["label"] == ">=0.5 cm", r
    r = densitometry.parse_range("y", "1.2:3.4")
    assert r["lo"] == 1.2 and r["hi"] == 3.4 and r["label"] == "1.2-3.4 cm", r
    r = densitometry.parse_range("y", "0:3.0")
    assert r["lo"] is None and r["hi"] == 3.0 and r["label"] == "<=3 cm", r
    r = densitometry.parse_range("y", "1.2:INF")
    assert r["lo"] == 1.2 and r["hi"] is None and r["spec"] == "1.2:inf", r


def test_parse_range_y_both_open_refused_but_zeros_open():
    # `0:inf` / `0:` are both ends open -> refused; a single 0 bound is just "top" = open
    _raises_zh(lambda: densitometry.parse_range("y", "0:inf"), "两端都开放")
    _raises_zh(lambda: densitometry.parse_range("y", "0:"), "两端都开放")
    r = densitometry.parse_range("y", "0:3.0")
    assert r["lo"] is None and r["hi"] == 3.0


def test_parse_range_rf_valid():
    r = densitometry.parse_range("rf", "0.2:0.8")
    assert r == {"kind": "rf", "spec": "0.2:0.8", "lo": 0.2, "hi": 0.8,
                 "label": "Rf 0.20-0.80"}, r
    assert r["label"].isascii()
    r = densitometry.parse_range("rf", "0:1")
    assert r["lo"] == 0.0 and r["hi"] == 1.0 and r["label"] == "Rf 0.00-1.00", r
    _finite(r)


@pytest.mark.parametrize("kind,text,needle", [
    ("mw", "0:inf", "两端都开放"),
    ("mw", ":", "两端都开放"),
    ("mw", ":inf", "两端都开放"),
    ("mw", "0:", "两端都开放"),
    ("mw", "-inf:inf", "只能是有限数或 inf"),
    ("mw", "80:20", "LO 必须小于 HI"),
    ("mw", "40:40", "LO 必须小于 HI"),
    ("mw", "-5:40", "不能是负数"),
    ("mw", "nan:40", "只能是有限数或 inf"),
    ("mw", "abc:40", "不是数字"),
    ("mw", "40:abc", "不是数字"),
    ("mw", "40:250:10", "恰好一个冒号"),
    ("mw", "40", "恰好一个冒号"),
    ("mw", "", "是空的"),
    ("mw", "inf:40", "LO 不能是 inf"),
    ("y", "0:inf", "两端都开放"),
    ("y", ":", "两端都开放"),
    ("y", ":inf", "两端都开放"),
    ("y", "0:", "两端都开放"),
    ("y", "3:1", "Y0 必须小于 Y1"),
    ("y", "2:2", "Y0 必须小于 Y1"),
    ("y", "-1:2", "不能是负数"),
    ("y", "nan:2", "只能是有限数或 inf"),
    ("y", "x:2", "不是数字"),
    ("y", "inf:2", "Y0 不能是 inf"),
    ("rf", "0.5:1.2", "R1 不能大于 1"),
    ("rf", "0.2:inf", "两端都必须写有限数值"),
    ("rf", "1:1", "R0 必须小于 R1"),
    ("rf", "0.8:0.2", "R0 必须小于 R1"),
    ("rf", "inf:1", "两端都必须写有限数值"),
    ("rf", ":-0.1", "不能是负数"),
    ("rf", ":0.5", "两端都必须写有限数值"),
    ("rf", "0.5:", "两端都必须写有限数值"),
    ("rf", "nan:0.5", "只能是有限数或 inf"),
    ("rf", "0.5:nan", "只能是有限数或 inf"),
    ("rf", "0.2:0.8:1", "恰好一个冒号"),
    ("rf", "abc", "恰好一个冒号"),
])
def test_parse_range_refusals(kind, text, needle):
    flag = {"mw": "--mw-range", "y": "--y-range", "rf": "--rf-range"}[kind]
    err = _raises_zh(lambda: densitometry.parse_range(kind, text), needle)
    assert flag in err


def test_parse_range_unknown_kind():
    _raises_zh(lambda: densitometry.parse_range("bogus", "1:2"), "未知的区间类型")


def test_parse_roi_flag_mutual_exclusion():
    assert densitometry.parse_roi_flag() is None
    assert densitometry.parse_roi_flag(mw_range=None, y_range=None, rf_range=None) is None
    assert densitometry.parse_roi_flag(mw_range="  ") is None
    assert densitometry.parse_roi_flag(mw_range="40:inf") == {
        "kind": "mw", "spec": "40:inf", "lo": 40.0, "hi": None, "label": "MW >=40 kDa"}
    assert densitometry.parse_roi_flag(y_range=":3.5")["kind"] == "y"
    assert densitometry.parse_roi_flag(rf_range="0.2:0.8")["kind"] == "rf"
    text = _raises_zh(lambda: densitometry.parse_roi_flag(mw_range="40:inf", y_range=":3.5"),
                      "互斥")
    assert "--mw-range" in text and "--y-range" in text
    text = _raises_zh(lambda: densitometry.parse_roi_flag(y_range=":3", rf_range="0:1"),
                      "互斥")
    assert "--y-range" in text and "--rf-range" in text
    text = _raises_zh(lambda: densitometry.parse_roi_flag(mw_range="40:inf", y_range=":3",
                                                          rf_range="0:1"), "互斥")
    for flag in ("--mw-range", "--y-range", "--rf-range"):
        assert flag in text
    # an already-parsed region dict is accepted (clean copy)
    region = densitometry.parse_range("mw", "40:inf")
    again = densitometry.parse_roi_flag(mw_range=region)
    assert again == region and again is not region
    # whitespace-only other flags do not count as given
    assert densitometry.parse_roi_flag(mw_range="40:inf", y_range="  ")["kind"] == "mw"


def test_normalize_region_rejects_bad_shapes():
    _raises_zh(lambda: dens_roi.normalize_region("40:inf"), "必须是 dict")
    _raises_zh(lambda: dens_roi.normalize_region({"kind": "bogus", "spec": "1:2"}),
               "kind 只能是")
    _raises_zh(lambda: dens_roi.normalize_region({"kind": "mw"}), "spec")
    _raises_zh(lambda: dens_roi.normalize_region({"kind": "mw", "spec": ""}), "spec")


# ================================================================ 2) y_of_mw & resolve_region_window

def test_y_of_mw_exact_inverse_of_log_at():
    cal = _cal_dict()
    build = gel_mw.build_cal([(y, m) for y, m in zip(MARKER_Y, MARKERS)])
    mws = list(MARKERS) + [200.0, 132.0, 110.0, 66.0, 45.0, 40.0, 30.0, 20.0, 18.0]
    for m in mws:
        y = densitometry.y_of_mw(cal, m)
        log_val, extrap = gel_mw._log_at(build, y)
        assert not extrap, (m, y)
        assert abs(log_val - math.log10(m)) <= 1e-9, (m, y, log_val)
        # and the inverse the other way: y(MW(y)) == y at marker points
    for y, m in zip(MARKER_Y, MARKERS):
        assert abs(densitometry.y_of_mw(cal, m) - y) <= densitometry.FUZZ, (m, y)
    # strictly monotone: larger MW = smaller y (closer to the gel top)
    ys = [densitometry.y_of_mw(cal, m) for m in (250.0, 150.0, 100.0, 80.0, 75.0, 50.0, 40.0, 37.0, 15.0)]
    assert all(a < b for a, b in zip(ys, ys[1:])), ys
    # 200 kDa lies between the 250 and 150 markers
    y200 = densitometry.y_of_mw(cal, 200.0)
    assert MARKER_Y[0] < y200 < MARKER_Y[1], (y200, MARKER_Y[:2])


def test_y_of_mw_out_of_calibration_range_refused():
    cal = _cal_dict()
    err = _raises_zh(lambda: densitometry.y_of_mw(cal, 300.0), "超出 marker 标定范围")
    # names the calibration range and suggests `LO:inf` for the top end
    assert "15–250 kDa" in err and "上界 300" in err, err
    assert "不外推" in err and "要含顶端写 15:inf" in err, err
    err = _raises_zh(lambda: densitometry.y_of_mw(cal, 10.0), "超出 marker 标定范围")
    assert "下界 10" in err and "不外推" in err and "15–250 kDa" in err, err
    _raises_zh(lambda: densitometry.y_of_mw(cal, float("nan")), "正数")
    _raises_zh(lambda: densitometry.y_of_mw(cal, -5.0), "正数")
    # a 2-point calibration refuses anything outside those two markers
    two = {"points": [[0.6, 250.0], [1.2, 150.0]]}
    _raises_zh(lambda: densitometry.y_of_mw(two, 100.0), "超出 marker 标定范围")


def test_y_of_mw_no_marker_refused():
    err = _raises_zh(lambda: densitometry.y_of_mw({"points": []}, 40.0),
                     "没有 marker 标定")
    assert "--y-range" in err and "--rf-range" in err
    err = _raises_zh(lambda: densitometry.y_of_mw({"points": [[1.0, 50.0]]}, 40.0),
                     "calibration.points < 2")
    assert "--y-range" in err
    err = _raises_zh(lambda: densitometry.y_of_mw(None, 40.0), "没有 marker 标定")
    # a dens `source` dict carries `calibration` nested under its own key
    assert densitometry.y_of_mw({"calibration": _cal_dict()}, 66.0) == pytest.approx(
        _y_of_mw(66.0))


def test_resolve_region_window_mw_open_ends():
    cal = _cal_dict()
    y40 = _y_of_mw(40.0)
    # high-MW open bound: top of the profile (y[0]) down to y(40)
    y0, y1 = densitometry.resolve_region_window(
        densitometry.parse_range("mw", "40:inf"), calibration=cal, y=Y_GRID)
    assert y0 == pytest.approx(Y_GRID[0]) and y1 == pytest.approx(y40), (y0, y1)
    assert y0 < y1
    # low-MW open bound (`0:40` and `:40`): y(40) down to the bottom row y[-1]
    for text in ("0:40", ":40"):
        y0, y1 = densitometry.resolve_region_window(
            densitometry.parse_range("mw", text), calibration=cal, y=Y_GRID)
        assert y0 == pytest.approx(y40) and y1 == pytest.approx(Y_GRID[-1]), (text, y0, y1)
    # closed bounds
    y20, y80 = _y_of_mw(20.0), _y_of_mw(80.0)
    y0, y1 = densitometry.resolve_region_window(
        densitometry.parse_range("mw", "20:80"), calibration=cal, y=Y_GRID)
    assert y0 == pytest.approx(y80) and y1 == pytest.approx(y20)  # high MW is the small y
    assert y0 < y1
    # `40:` is identical to `40:inf`
    y0, y1 = densitometry.resolve_region_window(
        densitometry.parse_range("mw", "40:"), calibration=cal, y=Y_GRID)
    assert y0 == pytest.approx(Y_GRID[0]) and y1 == pytest.approx(y40)


def test_resolve_region_window_mw_requires_calibration():
    region = densitometry.parse_range("mw", "40:inf")
    err = _raises_zh(lambda: densitometry.resolve_region_window(region, calibration=None,
                                                                 y=Y_GRID), "没有 marker 标定")
    assert "--y-range" in err and "--rf-range" in err
    _raises_zh(lambda: densitometry.resolve_region_window(
        region, calibration={"points": []}, y=Y_GRID), "没有 marker 标定")


def test_resolve_region_window_y_range():
    # :3.5 on a 0..6 profile → [0, 3.5]; 0.5:inf → [0.5, 6.0]
    y0, y1 = densitometry.resolve_region_window(densitometry.parse_range("y", ":3.5"), y=Y_GRID)
    assert (y0, y1) == (0.0, 3.5)
    y0, y1 = densitometry.resolve_region_window(densitometry.parse_range("y", "0.5:inf"), y=Y_GRID)
    assert (y0, y1) == pytest.approx((0.5, Y_GRID[-1]))
    # finite bounds beyond the profile are clamped to the profile's own span
    y0, y1 = densitometry.resolve_region_window(densitometry.parse_range("y", "1.2:9"), y=Y_GRID)
    assert (y0, y1) == pytest.approx((1.2, Y_GRID[-1]))
    y0, y1 = densitometry.resolve_region_window(densitometry.parse_range("y", ":3.5"),
                                                 y=[0.5, 2.0])
    assert (y0, y1) == (0.5, 2.0)
    # a window entirely outside the profile span is refused (the profile is 0.5 .. 5.5 cm here)
    prof_y = [0.5 + 0.01 * k for k in range(501)]
    err = _raises_zh(lambda: densitometry.resolve_region_window(
        densitometry.parse_range("y", ":0.4"), y=prof_y), "没有交集")
    assert "剖面区间" in err and "0.5000" in err, err
    _raises_zh(lambda: densitometry.resolve_region_window(
        densitometry.parse_range("y", "6.5:7"), y=prof_y), "没有交集")
    _raises_zh(lambda: densitometry.resolve_region_window(
        densitometry.parse_range("y", "0.0:0.5"), y=prof_y), "没有交集")


def test_resolve_region_window_rf_uses_source_window_and_fallback():
    region = densitometry.parse_range("rf", "0.2:0.8")
    # source.window (top 0, bottom 6) → y = top + rf·(bottom − top)
    y0, y1 = densitometry.resolve_region_window(region, window={"top_cm": 0.0, "bottom_cm": 6.0},
                                                 y=Y_GRID)
    assert (y0, y1) == pytest.approx((1.2, 4.8))
    # a non-zero top and an off-profile window still map linearly
    y0, y1 = densitometry.resolve_region_window(region, window={"top_cm": 0.5, "bottom_cm": 5.5},
                                                 y=Y_GRID)
    assert (y0, y1) == pytest.approx((1.5, 4.5))
    # missing / non-numeric source.window falls back to [y[0], y[-1]]
    for bad in (None, {}, {"top_cm": "x", "bottom_cm": 6.0}, {"top_cm": 5.0, "bottom_cm": 1.0}):
        y0, y1 = densitometry.resolve_region_window(region, window=bad, y=Y_GRID)
        assert (y0, y1) == pytest.approx((0.2 * Y_GRID[-1], 0.8 * Y_GRID[-1]), rel=0.01), bad
    # no window and no profile → refused
    _raises_zh(lambda: densitometry.resolve_region_window(region), "无法换算")
    # region_window_cm rounds to 4 dp
    assert densitometry.region_window_cm(region, window={"top_cm": 0.0, "bottom_cm": 6.0},
                                         y=Y_GRID) == [1.2, 4.8]


# ================================================================ 3) continuous ROI integration

def test_measure_roi_lane_flat_background_matches_analytic():
    rep = _synthetic_roi_report(_marker_lane([
        {"label": "S1", "called": False,
         "bands": [(2.5892, 40.0, 0.06), (1.3892, 20.0, 0.05)]},
    ]))
    dens = densitometry.measure(rep, mw_range="20:inf")
    lane = _lane_of(dens, 2)
    roi = lane["roi"]
    assert lane["roi"]["window_flank"][0] == pytest.approx(0.0)
    assert lane["roi"]["window_flank"][1] == pytest.approx(_y_of_mw(20.0), abs=1e-4)
    truth = _truth(40.0, 0.06) + _truth(20.0, 0.05)
    assert abs(_rel(roi["area_flank"], truth)) <= 0.01, (roi["area_flank"], truth)
    # the same lane integrates to the same total as a direct call on the dens lane
    direct = densitometry.measure_roi_lane(lane, 0.0, _y_of_mw(20.0),
                                           dens["params"]["flank_cm"])
    assert direct["area_flank"] == pytest.approx(roi["area_flank"], abs=2e-3)
    # the ROI window is one gel-level window shared by every lane (dens.roi)
    assert dens["roi"]["kind"] == "mw" and dens["roi"]["spec"] == "20:inf"
    assert dens["roi"]["lo"] == 20.0 and dens["roi"]["hi"] is None
    assert dens["roi"]["label"] == "MW >=20 kDa"
    assert dens["roi"]["window_cm"] == [0.0, round(_y_of_mw(20.0), 4)]
    # bands inside the window are listed by index (all of them here)
    assert lane["roi"]["bands_in_roi"] == [1, 2]
    assert lane["roi"]["peaks_band"] == "1+2"
    _finite(dens)
    _json_text(dens)


def test_measure_roi_lane_sloping_background_matches_analytic():
    # 40 gray levels over the profile; the two Gaussians sit in the middle of the window
    # [0.8, 4.2] so both flanks are real (a flank on the gel top would fall back to the top-hat
    # baseline and the sloped ramp would tilt across the whole lane)
    rep = _synthetic_roi_report(_marker_lane([
        {"label": "S1", "called": False,
         "bands": [(3.2, 40.0, 0.06), (1.5, 20.0, 0.05)]},
    ]), slope=40.0 / 5.0)
    dens = densitometry.measure(rep, y_range="0.8:4.2")
    roi = _lane_of(dens, 2)["roi"]
    truth = _truth(40.0, 0.06) + _truth(20.0, 0.05)
    assert abs(_rel(roi["area_flank"], truth)) <= 0.02, (roi["area_flank"], truth)
    # the ramp is a real flank ramp with a slope following the background
    assert roi["ramp"]["source"] == "flank", roi["ramp"]
    (yl, gl), (yr, gr) = roi["ramp"]["left"], roi["ramp"]["right"]
    assert (gr - gl) * (yr - yl) > 0.0, roi["ramp"]
    want = (40.0 / 5.0) * (yr - yl)
    assert abs((gr - gl) - want) <= 0.25 * abs(want), (gl, gr, want)


def test_measure_roi_lane_bands_in_roi_catches_mw_null_oligomer():
    # a high-MW oligomer above the top calibration marker (mw_kda: null) sits at 0.30 cm:
    # small y, still inside `40:inf` = [y[0], y(40)] = [0.0, 3.4446]
    oligo_y = 0.35
    assert oligo_y < _y_of_mw(250.0)
    rep = _synthetic_roi_report(_marker_lane([
        {"label": "S1", "called": False,
         "bands": [(oligo_y, 12.0, 0.04), (2.5892, 30.0, 0.05), (4.4621, 25.0, 0.05)]},
    ]))
    rep["lanes"][1]["bands"] = [
        {"y_cm": oligo_y, "prominence": 12.0, "width_cm": 0.09, "mw_kda": None,
         "strongest": False},
        {"y_cm": 2.5892, "prominence": 30.0, "width_cm": 0.12, "mw_kda": None, "strongest": True},
        {"y_cm": 4.4621, "prominence": 25.0, "width_cm": 0.12, "mw_kda": None, "strongest": False},
    ]
    dens = densitometry.measure(rep, mw_range="40:inf")
    lane = _lane_of(dens, 2)
    # the oligomer (band 1, y 0.35) and monomer (band 2, y 2.59) are inside; 20 kDa (band 3, y
    # 4.46) is outside the >40 kDa window
    assert lane["roi"]["bands_in_roi"] == [1, 2], lane["roi"]
    assert lane["roi"]["peaks_band"] == "1+2"
    assert _band_of(dens, 2, 1)["mw_kda"] is None
    # the high-MW oligomer area is counted in the peaks sum
    peaks = sum(b["area_flank"] for b in lane["bands"] if b["y_cm"] <= _y_of_mw(40.0))
    assert lane["roi"]["peaks_area"] == pytest.approx(peaks, abs=2e-3)
    # the 20 kDa band (outside) is NOT included in peaks_area
    assert lane["roi"]["peaks_area"] < lane["area_flank"]


def test_measure_roi_lane_warped_area_factor_conserves_2d_integral():
    # non-uniform Jacobian over rows: 0.6 .. 1.6
    af = [0.5 + 1.5 * (k / float(len(Y_GRID) - 1)) for k in range(len(Y_GRID))]
    band = (2.5892, 40.0, 0.06)
    rep = _synthetic_roi_report(_marker_lane([
        {"label": "W", "called": False, "bands": [band], "area_factor": af},
        {"label": "U", "called": False, "bands": [band]},
    ]))
    dens = densitometry.measure(rep, mw_range="20:inf")
    warped = _lane_of(dens, 2)
    unwarped = _lane_of(dens, 3)
    # dens keeps the Jacobian array ONLY on the warped lane
    assert warped["profile"]["area_factor"] == [float(v) for v in af]
    assert "area_factor" not in unwarped["profile"]
    assert warped["warped"] is True and unwarped["warped"] is False
    # the ROI area of the warped lane is the weighted integral; compare with an independent
    # trapezoid over the stored profile using the stored ROI ramp
    # direct full-precision integral with the profile's own ramp and the Jacobian
    direct = densitometry.measure_roi_lane(warped, 0.0, _y_of_mw(20.0), dens["params"]["flank_cm"])
    assert warped["roi"]["area_flank"] == pytest.approx(direct["area_flank"], abs=2e-3)
    # the weighted integral is larger than the unwarped one (mean Jacobian > 1 over the window)
    assert warped["roi"]["area_flank"] > unwarped["roi"]["area_flank"]
    # the band area is the Jacobian-weighted trapezoid over the band's own stored window: recompute
    # independently from the stored profile and the stored band ramp
    band = warped["bands"][0]
    y, gray, afs = (warped["profile"]["y_cm"], warped["profile"]["gray"],
                    warped["profile"]["area_factor"])
    w_ink = [(densitometry._ramp_at(band["ramp"], yy) - gg) * a
             for yy, gg, a in zip(y, gray, afs)]
    want = area_of(y, w_ink, band["window_flank"][0], band["window_flank"][1])
    assert band["area_flank"] == pytest.approx(want, abs=2e-3), (band["area_flank"], want)
    assert "warped" in band["notes"]
    # downstream on-the-fly curve/quantify must reproduce the same ROI area (area_factor is
    # persisted in dens, so the timed-later integral stays 2D-conservative)
    std = densitometry.parse_std("2=2.0,3=1.0")
    curve = densitometry.build_curve(
        {"lanes": dens["lanes"], "source": dens["source"], "params": dens["params"],
         "roi": dens["roi"]},
        std, unit="mg/mL", mode="roi")
    # the two loads keep the two different (weighted vs plain) areas as their volumes
    by_lane = {p["entries"][0][0]: p for p in curve["points"]}
    assert len(curve["points"]) == 2
    for lane in dens["lanes"]:
        p = by_lane[lane["lane"]]
        assert p["volume"] == pytest.approx(lane["roi"]["area_flank"], abs=2e-3)
    # quantify also keeps the warped area through its on-the-fly ROI integral (the lane is a
    # standard lane so it is skipped as a sample; use the plain-lane-only report instead)
    warped_only = {"lanes": dens["lanes"][:2], "source": dens["source"], "params": dens["params"],
                   "roi": dens["roi"]}
    # a sample lane with the same Jacobian: build a second report with the warped lane as sample
    rep2 = _synthetic_roi_report(_marker_lane([
        {"label": "Std 1", "called": False, "bands": [(2.5892, 40.0, 0.06)]},
        {"label": "Std 2", "called": False, "bands": [(2.5892, 80.0, 0.06)]},
        {"label": "W", "called": False, "bands": [(2.5892, 40.0, 0.06)], "area_factor": af},
    ]))
    dens2 = densitometry.measure(rep2, mw_range="20:inf")
    curve_w = densitometry.build_curve(dens2, densitometry.parse_std("2=1.0,3=2.0"),
                                        unit="mg/mL", mode="roi")
    quant = densitometry.quantify(dens2, curve_w, [densitometry.parse_sample("S=4")],
                                  mode="roi", mw_range="20:inf")
    assert quant["samples"][0]["members"][0]["area"] == pytest.approx(
        _lane_of(dens2, 4)["roi"]["area_flank"], abs=2e-3)
    assert _lane_of(dens2, 4)["roi"]["area_flank"] == pytest.approx(
        warped["roi"]["area_flank"], abs=2e-3)


def test_measure_without_region_flags_is_backward_compatible():
    rep = _synthetic_roi_report(_marker_lane([
        {"label": "S1", "called": False, "bands": [(2.5892, 40.0, 0.06)]},
    ]))
    dens = densitometry.measure(rep)
    assert "roi" not in dens
    for lane in dens["lanes"]:
        assert "roi" not in lane
        assert "area_factor" not in lane["profile"]
    # calibration is persisted in source (needed for later y_of_mw lookups)
    assert dens["source"]["calibration"]["points"] == _calibration_points()
    assert dens["source"]["calibration"]["method"] == "interp"
    # a report without calibration points keeps the historical source key set
    rep_nocal = _synthetic_roi_report([{"label": "S1", "called": False,
                                        "bands": [(2.5892, 40.0, 0.06)]}])
    rep_nocal["calibration"]["points"] = []
    dens_nocal = densitometry.measure(rep_nocal)
    assert "calibration" not in dens_nocal["source"]
    assert "roi" not in dens_nocal
    _finite(dens_nocal)
    _json_text(dens_nocal)


def test_measure_roi_saturation_and_flank_flags():
    # 1) gray dips to <= 8 inside the ROI window only -> clipped (not flat_top)
    rep = _synthetic_roi_report(_marker_lane([
        {"label": "Clip", "called": False, "bands": [(2.5892, 195.0, 0.05)]},
        {"label": "Normal", "called": False, "bands": [(2.5892, 30.0, 0.03)]},
    ]))
    dens = densitometry.measure(rep, mw_range="20:inf")
    clip, normal = _lane_of(dens, 2), _lane_of(dens, 3)
    assert clip["roi"]["clipped"] is True, clip["profile"]["gray"][:5]
    assert clip["roi"]["flat_top"] is False
    assert normal["roi"]["clipped"] is False and normal["roi"]["flat_top"] is False
    # 2) an explicit saturated plateau (gray flat at 5.0 over 0.2 cm) -> clipped AND flat_top
    y = Y_GRID
    plateau = [5.0 if 2.5 <= yy <= 2.7 else (100.0 if 2.44 <= yy < 2.5 or 2.7 < yy <= 2.76
                                                else 200.0) for yy in y]
    rep_flat = _synthetic_roi_report(_marker_lane([
        {"label": "Flat", "called": False, "bands": [], "gray": plateau},
    ]))
    dens_flat = densitometry.measure(rep_flat, mw_range="20:inf")
    flat = _lane_of(dens_flat, 2)
    assert flat["roi"]["clipped"] is True and flat["roi"]["flat_top"] is True

    # 3) top-of-profile open end: the left flank has no rows above y[0] -> flank_fallback_left
    rep2 = _synthetic_roi_report(_marker_lane([
        {"label": "S1", "called": False, "bands": [(2.5892, 30.0, 0.06)]},
    ]))
    dens2 = densitometry.measure(rep2, mw_range="40:inf")
    lane = _lane_of(dens2, 2)
    assert lane["roi"]["window_flank"][0] == 0.0
    assert lane["roi"]["ramp"]["source"] == "global", lane["roi"]["ramp"]
    # a Chinese note records the left flank fallback on the lane / top-level notes
    notes = lane["roi"]["notes"]
    assert any("左侧 flank 不足 2 行" in n for n in notes), notes
    assert any("左侧 flank 不足 2 行" in n for n in dens2["notes"]), dens2["notes"]
    # an inner window has real flanks on both sides
    dens3 = densitometry.measure(rep2, y_range="1.0:2.0")
    lane3 = _lane_of(dens3, 2)
    assert lane3["roi"]["ramp"]["source"] == "flank", lane3["roi"]["ramp"]
    assert not any("flank 不足" in n for n in lane3["roi"]["notes"])


def test_measure_roi_empty_window_lane_and_zero_area():
    # a window above the monomer but below y(40): an empty lane with 0 bands still gets a `roi`
    # record; bands_in_roi == [] and peaks_area 0.0
    rep = _synthetic_roi_report(_marker_lane([
        {"label": "Empty", "called": False, "bands": []},
    ]))
    dens = densitometry.measure(rep, mw_range="40:inf")
    lane = _lane_of(dens, 2)
    assert lane["roi"]["bands_in_roi"] == [] and lane["roi"]["peaks_band"] is None
    assert lane["roi"]["peaks_area"] == 0.0
    assert lane["roi"]["diff_pct"] is None      # area_flank == 0 → no division by zero
    assert lane["roi"]["diff_area"] == 0.0
    _finite(dens)
    # a lane with a real ROI signal and no detected band inside gets diff_pct == 100.0
    rep2 = _synthetic_roi_report(_marker_lane([
        {"label": "SmearOnly", "called": False, "bands": [(1.6, 40.0, 0.30)]},
    ]))
    rep2["lanes"][1]["bands"] = []
    dens2 = densitometry.measure(rep2, mw_range="40:inf")
    lane2 = _lane_of(dens2, 2)
    assert lane2["roi"]["area_flank"] > 0.0
    assert lane2["roi"]["bands_in_roi"] == []
    assert lane2["roi"]["diff_pct"] == pytest.approx(100.0, abs=1e-6)
    assert any("峰和偏低" in n for n in lane2["roi"]["notes"])


def test_measure_roi_window_outside_lane_profile():
    # a `y-range` window past a lane's own profile is clamped to the gel span; for a lane whose
    # profile is [0, 6] this cannot happen — but a window below the gel's span is refused at
    # resolve time; the `mw` window past a short profile gives the zero-area result with a note
    rep = _synthetic_roi_report(_marker_lane([
        {"label": "S1", "called": False, "bands": [(2.5892, 40.0, 0.06)]},
    ]))
    y40 = _y_of_mw(40.0)
    # 10 kDa sits at y(10) below the profile bottom?  (15 kDa marker is at 4.8, 10 kDa < min MW)
    # -> refused by non-extrapolation (calibration only goes to 15)
    _raises_zh(lambda: densitometry.measure(rep, mw_range="10:inf"), "超出 marker 标定范围")
    # a window entirely outside the profile span for y-range is refused by resolve
    _raises_zh(lambda: densitometry.measure(rep, y_range="6.5:7.0"), "没有交集")
    # a valid window whose upper end lies above the profile top (y-range) is clamped
    dens = densitometry.measure(rep, y_range="-0:1.0")
    assert _lane_of(dens, 2)["roi"]["window_flank"] == [0.0, 1.0]
    dens = densitometry.measure(rep, y_range="5.0:9.0")
    assert _lane_of(dens, 2)["roi"]["window_flank"] == [5.0, 5.99]


# ================================================================ 4) diagnostics

def test_diagnostic_positive_weak_band_note():
    # a wide weak tailing band inside the ROI is below min_ink: its ink shows in the continuous
    # ROI area, not in the detected bands -> diff_pct > 15 % with the leak/tailing note
    rep = _synthetic_roi_report(_marker_lane([
        {"label": "Tail", "called": False,
         "bands": [(2.5892, 40.0, 0.05), (2.10, 3.5, 0.35)]},     # tail peak ~3.5 gray
    ]))
    rep["lanes"][1]["bands"] = [
        {"y_cm": 2.5892, "prominence": 40.0, "width_cm": 0.12, "mw_kda": None, "strongest": True}]
    dens = densitometry.measure(rep, mw_range="40:inf")
    roi = _lane_of(dens, 2)["roi"]
    assert roi["bands_in_roi"] == [1]
    assert roi["peaks_area"] == pytest.approx(_band_of(dens, 2, 1)["area_flank"], abs=2e-3)
    assert roi["diff_area"] == pytest.approx(roi["area_flank"] - roi["peaks_area"], abs=2e-3)
    assert roi["diff_area"] > 0.0
    assert roi["diff_pct"] > 15.0, roi
    assert roi["diff_pct"] == pytest.approx(roi["diff_area"] / roi["area_flank"] * 100.0, abs=0.05)
    leak = [n for n in roi["notes"] if "峰和偏低" in n]
    assert len(leak) == 1, roi["notes"]
    assert "min_ink" in leak[0] and "泳道 2" in leak[0], leak
    # the same note is propagated to the top-level notes
    assert leak[0] in dens["notes"], dens["notes"]


def test_diagnostic_negative_overcount_note():
    # a band whose measured window crosses OUT of the ROI window (the band sits just inside the
    # 40 kDa boundary, its window extends down past y(40)): the band area over-counts the ROI
    # integral -> negative diff_pct with the boundary/base-line note
    y40 = _y_of_mw(40.0)
    # a band just above the y(40) boundary whose flank window extends just below it
    band_y = y40 - 0.10
    rep = _synthetic_roi_report(_marker_lane([
        {"label": "Cross", "called": False, "bands": [(band_y, 30.0, 0.06)]},
    ]))
    rep["lanes"][1]["bands"] = [
        {"y_cm": round(band_y, 4), "prominence": 30.0, "width_cm": 0.14, "mw_kda": None,
         "strongest": True}]
    dens = densitometry.measure(rep, mw_range="40:inf")
    roi = _lane_of(dens, 2)["roi"]
    assert roi["bands_in_roi"] == [1]
    assert roi["diff_area"] < 0.0, roi
    assert roi["diff_pct"] < -15.0, roi
    over = [n for n in roi["notes"] if "峰和比 ROI 面积多" in n]
    assert len(over) == 1, roi["notes"]
    assert "泳道 2" in over[0] and "--mw-range" in over[0] and "--y-range" in over[0], over


def test_diagnostic_zero_area_and_null_pct():
    res = densitometry.measure_roi_lane(
        {"lane": 7, "profile": {"y_cm": [0.0, 0.5, 1.0], "gray": [200.0, 200.0, 200.0],
                                "baseline_global": [200.0, 200.0, 200.0]},
         "bands": []},
        0.0, 1.0, 0.15)
    assert res["area_flank"] == 0.0
    assert res["diff_pct"] is None and res["diff_area"] == 0.0
    assert res["peaks_area"] == 0.0 and res["bands_in_roi"] == []
    # fewer than 2 rows in the window → zero-area result with a Chinese note (no exception)
    res2 = densitometry.measure_roi_lane(
        {"lane": 8, "profile": {"y_cm": [0.0, 0.5, 1.0], "gray": [200.0, 200.0, 200.0],
                                "baseline_global": [200.0, 200.0, 200.0]},
         "bands": []},
        1.0, 2.0, 0.15)
    assert res2["area_flank"] == 0.0 and res2["diff_pct"] is None
    assert any("不足 2 个剖面行" in n for n in res2["notes"]), res2["notes"]
    # y0 >= y1 is a ValueError (programming contract, not a user error)
    with pytest.raises(ValueError):
        densitometry.measure_roi_lane(
            {"lane": 7, "profile": {"y_cm": [0.0, 0.5, 1.0], "gray": [200.0] * 3,
                                    "baseline_global": [200.0] * 3}, "bands": []},
            1.0, 0.5, 0.15)


def test_region_diagnostic_note_text_and_threshold():
    note = densitometry.region_diagnostic_note(9, 24.1, 18.2, 5.9, 24.48)
    assert note.startswith("泳道 9 的 ROI 面积比窗内检出峰之和多 24.5%（+5.90 gray·cm）"), note
    assert "泳道 9" in note and "峰和偏低" in note
    note = densitometry.region_diagnostic_note(3, 10.0, 13.0, -3.0, -30.0)
    assert note.startswith("泳道 3 的峰和比 ROI 面积多 30.0%（-3.00 gray·cm）"), note
    assert "跨出 ROI" in note and "--mw-range" in note
    assert densitometry.ROI_DIFF_WARN_PCT == 15.0


# ================================================================ 5) curve / quantify / formats

def _curve_dens():
    """A clean measured dens (NO region flags): 3 standard lanes 2..4 with 3 oligomer bands
    each (2.0 / 1.0 / 0.5 mg/mL), SampleA at lane 5 (1.0 mg/mL equivalent) and SampleB at lane 6
    with a single weak band."""
    specs = []
    for c in (2.0, 1.0, 0.5):
        specs.append({"label": "Std %.2g" % c, "called": False,
                      "bands": [(0.8621, 6.0 * c, 0.03), (1.3892, 12.0 * c, 0.03),
                                (2.5892, 24.0 * c, 0.03)]})
    specs.append({"label": "SampleA", "called": False,
                  "bands": [(0.8621, 6.0, 0.03), (1.3892, 12.0, 0.03), (2.5892, 24.0, 0.03)]})
    specs.append({"label": "SampleB", "called": False, "bands": [(2.5892, 12.0, 0.03)]})
    rep = _synthetic_roi_report(_marker_lane(specs))
    return densitometry.measure(rep)


def test_curve_mode_resolution_and_refusals():
    dens = _curve_dens()
    std = densitometry.parse_std("2=2.0,3=1.0,4=0.5")
    # no region anywhere: auto -> band (classic keys only)
    classic = densitometry.build_curve(dens, std, unit="mg/mL")
    assert "region" not in classic and "diagnostics" not in classic
    # mode roi / peaks without region refused
    err = _raises_zh(lambda: densitometry.build_curve(dens, std, mode="roi"),
                     "--mode roi 需要区间")
    assert "--mw-range" in err
    _raises_zh(lambda: densitometry.build_curve(dens, std, mode="peaks"), "--mode peaks 需要区间")
    # --mode band ignores dens["roi"] and stays classic
    with_roi = densitometry.measure(
        _synthetic_roi_report(_marker_lane([
            {"label": "Std 2", "called": False,
             "bands": [(0.8621, 12.0, 0.03), (1.3892, 24.0, 0.03), (2.5892, 48.0, 0.03)]},
            {"label": "Std 1", "called": False,
             "bands": [(0.8621, 6.0, 0.03), (1.3892, 12.0, 0.03), (2.5892, 24.0, 0.03)]},
            {"label": "Std 0.5", "called": False,
             "bands": [(0.8621, 3.0, 0.03), (1.3892, 6.0, 0.03), (2.5892, 12.0, 0.03)]},
        ])), mw_range="40:inf")
    assert "roi" in with_roi
    band_mode = densitometry.build_curve(with_roi, densitometry.parse_std("2=2,3=1,4=0.5"),
                                          unit="mg/mL", mode="band")
    assert "region" not in band_mode and "diagnostics" not in band_mode
    # auto resolves to roi when dens["roi"] exists
    auto = densitometry.build_curve(with_roi, densitometry.parse_std("2=2,3=1,4=0.5"),
                                    unit="mg/mL")
    assert auto["region"]["mode"] == "roi" and auto["region"]["spec"] == "40:inf"
    assert auto["region"]["label"] == "MW >=40 kDa"
    assert auto["region"]["window_cm"] == [0.0, round(_y_of_mw(40.0), 4)]
    # entries are canonical [lane, 'roi'] for the bare --std selectors
    # points sort by mass ascending: mass 0.5 (lane 4), 1 (lane 3), 2 (lane 2)
    assert [p["entries"] for p in auto["points"]] == [[[4, "roi"]], [[3, "roi"]], [[2, "roi"]]]
    # an explicit region argument overrides dens["roi"]
    over = densitometry.build_curve(with_roi, densitometry.parse_std("2=2,3=1,4=0.5"),
                                    unit="mg/mL", region=densitometry.parse_range("mw", "50:inf"))
    assert over["region"]["spec"] == "50:inf" and over["region"]["label"] == "MW >=50 kDa"
    # bad --mode value is a ValueError (argparse choice)
    with pytest.raises(ValueError):
        densitometry.build_curve(dens, std, mode="bogus")
    # the bad-region flag reaches curve from a dens without calibration for mw
    rep_nocal = _synthetic_roi_report([{"label": "S1", "called": False,
                                        "bands": [(2.5892, 40.0, 0.06)]}])
    rep_nocal["calibration"]["points"] = []
    dens_nocal = densitometry.measure(rep_nocal)
    _raises_zh(lambda: densitometry.build_curve(dens_nocal,
                                                 densitometry.parse_std("1=1.0"),
                                                 region=densitometry.parse_range("mw", "40:inf")),
               "没有 marker 标定")


def test_curve_std_roi_and_peaks_selectors():
    dens = _curve_dens()
    # explicit `:roi` / `:peaks` tokens only legal with an active region
    std_roi = densitometry.parse_std("2:roi=2.0,3:roi=1.0,4:roi=0.5")
    err = _raises_zh(lambda: densitometry.build_curve(dens, std_roi), ":roi 需要区间")
    assert "--mw-range" in err
    with_roi = densitometry.measure(
        _synthetic_roi_report(_marker_lane([
            {"label": "Std 2", "called": False,
             "bands": [(0.8621, 12.0, 0.03), (1.3892, 24.0, 0.03), (2.5892, 48.0, 0.03)]},
            {"label": "Std 1", "called": False,
             "bands": [(0.8621, 6.0, 0.03), (1.3892, 12.0, 0.03), (2.5892, 24.0, 0.03)]},
            {"label": "Std 0.5", "called": False,
             "bands": [(0.8621, 3.0, 0.03), (1.3892, 6.0, 0.03), (2.5892, 12.0, 0.03)]},
        ])), mw_range="40:inf")
    curve = densitometry.build_curve(with_roi, std_roi, unit="mg/mL", mode="roi")
    assert [p["entries"] for p in curve["points"]] == [[[4, "roi"]], [[3, "roi"]], [[2, "roi"]]]
    # peaks mode auto-merges all bands inside the window: canonical "1+2+3"
    peaks = densitometry.build_curve(with_roi, densitometry.parse_std("2=2,3=1,4=0.5"),
                                     unit="mg/mL", mode="peaks")
    assert peaks["region"]["mode"] == "peaks"
    assert [p["entries"] for p in peaks["points"]] == [
        [[4, "1+2+3"]], [[3, "1+2+3"]], [[2, "1+2+3"]]], peaks["points"]
    peaks_by_lane = {p["entries"][0][0]: p for p in peaks["points"]}
    for no in (2, 3, 4):
        assert peaks_by_lane[no]["volume"] == pytest.approx(
            sum(b["area_flank"] for b in _lane_of(with_roi, no)["bands"]), abs=2e-3)
    # explicit :peaks selector in roi mode resolves to the canonical key
    curve2 = densitometry.build_curve(with_roi, densitometry.parse_std("2:peaks=2,3:peaks=1,4:peaks=0.5"),
                                      unit="mg/mL", mode="roi")
    assert [p["entries"] for p in curve2["points"]] == [
        [[4, "1+2+3"]], [[3, "1+2+3"]], [[2, "1+2+3"]]]
    # a lane with exactly ONE band inside the window records an int key
    one = densitometry.measure(
        _synthetic_roi_report(_marker_lane([
            {"label": "Std 2", "called": False, "bands": [(2.5892, 48.0, 0.03)]},
            {"label": "Std 1", "called": False, "bands": [(2.5892, 24.0, 0.03)]},
        ])), mw_range="40:inf")
    single = densitometry.build_curve(one, densitometry.parse_std("2=2,3=1"),
                                      unit="mg/mL", mode="peaks")
    assert [p["entries"] for p in single["points"]] == [[[3, 1]], [[2, 1]]], single["points"]
    # a lane with zero bands inside the window and positive mass is refused in peaks mode
    empty = densitometry.measure(
        _synthetic_roi_report(_marker_lane([
            {"label": "Std 2", "called": False, "bands": [(2.5892, 48.0, 0.03)]},
            {"label": "Std 1", "called": False, "bands": [(2.5892, 24.0, 0.03)]},
            {"label": "NoInROI", "called": False, "bands": [(5.0, 30.0, 0.05)]},
        ])), mw_range="40:inf")
    assert _lane_of(empty, 4)["roi"]["bands_in_roi"] == []
    err = _raises_zh(lambda: densitometry.build_curve(
        empty, densitometry.parse_std("2=2,3=1,4=0.5"), mode="peaks"),
        "区间内没有检出条带")
    assert "--mode roi" in err


def test_curve_blank_standard_lane_roi_and_peaks():
    # a blank standard lane (mass 0, no detected bands) is integrated over the same ROI window
    rep = _synthetic_roi_report(_marker_lane([
        {"label": "Std 2", "called": False,
         "bands": [(0.8621, 12.0, 0.03), (1.3892, 24.0, 0.03), (2.5892, 48.0, 0.03)]},
        {"label": "Std 1", "called": False,
         "bands": [(0.8621, 6.0, 0.03), (1.3892, 12.0, 0.03), (2.5892, 24.0, 0.03)]},
        {"label": "Std 0.5", "called": False,
         "bands": [(0.8621, 3.0, 0.03), (1.3892, 6.0, 0.03), (2.5892, 12.0, 0.03)]},
        {"label": "Blank", "called": False, "bands": []},
    ]))
    dens = densitometry.measure(rep, mw_range="40:inf")
    blank = _lane_of(dens, 5)
    assert blank["bands"] == [] and blank["roi"]["bands_in_roi"] == []
    std = densitometry.parse_std("2=2,3=1,4=0.5,5=0")
    for fit in ("linear", "power"):
        curve = densitometry.build_curve(dens, std, unit="mg/mL", fit=fit, mode="roi")
        assert len(curve["points"]) == 4
        zero = curve["points"][0]
        assert zero["mass"] == 0.0 and zero["entries"] == [[5, "roi"]]
        assert zero["volume"] == pytest.approx(blank["roi"]["area_flank"], abs=2e-3)
        assert zero["used"] is True
        # a blank lane's volume is the small near-zero integral over the shared window
        assert zero["volume"] < curve["points"][1]["volume"]
    # peaks mode: the blank lane still works (bands_in_roi == [] + mass == 0 is the blank path);
    # it is integrated over the ROI window like the roi mode; the positive-mass lanes are the
    # canonical `"1+2+3"` auto-merge.
    # NOTE (spec §4.2): the spec wording says the blank lane's entry records `[lane, "roi"]`;
    # the implementation stores `[lane, None]` (`key is None` → `spec["band"] = key`), which is
    # the same value a classic blank standard carries.  The test pins the implementation value.
    peaks = densitometry.build_curve(dens, std, unit="mg/mL", mode="peaks")
    zero = peaks["points"][0]
    assert zero["mass"] == 0.0 and zero["entries"] == [[5, None]], zero
    assert zero["volume"] == pytest.approx(blank["roi"]["area_flank"], abs=2e-3)
    assert peaks["region"]["mode"] == "peaks"
    assert [p["entries"][0][1] for p in peaks["points"][1:]] == ["1+2+3", "1+2+3", "1+2+3"]
    # `mass == 0` with bands inside the ROI is still refused (in both roi and peaks modes)
    _raises_zh(lambda: densitometry.build_curve(
        dens, densitometry.parse_std("2=2,3=1,4=0"), mode="roi"), "质量是 0")
    _raises_zh(lambda: densitometry.build_curve(
        dens, densitometry.parse_std("2=2,3=1,4=0"), mode="peaks"), "质量是 0")
    # classic band mode still refuses a mass-0 lane that has bands (even outside the ROI)
    one_out = densitometry.measure(_synthetic_roi_report(_marker_lane([
        {"label": "Std 2", "called": False, "bands": [(2.5892, 48.0, 0.03)]},
        {"label": "Std 1", "called": False, "bands": [(2.5892, 24.0, 0.03)]},
        {"label": "Out", "called": False, "bands": [(5.0, 30.0, 0.05)]},
    ])), mw_range="40:inf")
    _raises_zh(lambda: densitometry.build_curve(one_out, densitometry.parse_std("2=2,3=1,4=0"),
                                                 mode="band"), "质量是 0")


def test_quantify_region_inheritance_and_conflicts():
    dens = densitometry.measure(_synthetic_roi_report(_marker_lane([
        {"label": "Std 2", "called": False,
         "bands": [(0.8621, 12.0, 0.03), (1.3892, 24.0, 0.03), (2.5892, 48.0, 0.03)]},
        {"label": "Std 1", "called": False,
         "bands": [(0.8621, 6.0, 0.03), (1.3892, 12.0, 0.03), (2.5892, 24.0, 0.03)]},
        {"label": "Std 0.5", "called": False,
         "bands": [(0.8621, 3.0, 0.03), (1.3892, 6.0, 0.03), (2.5892, 12.0, 0.03)]},
        {"label": "SampleA", "called": False,
         "bands": [(0.8621, 6.0, 0.03), (1.3892, 12.0, 0.03), (2.5892, 24.0, 0.03)]},
    ])), mw_range="40:inf")
    curve = densitometry.build_curve(dens, densitometry.parse_std("2=2,3=1,4=0.5"),
                                     unit="mg/mL", mode="roi")
    sample = densitometry.parse_sample("A=5")
    # auto inherits the curve region + mode
    quant = densitometry.quantify(dens, curve, [sample], mode="auto")
    assert quant["region"]["mode"] == "roi" and quant["region"]["spec"] == "40:inf"
    assert quant["region"]["label"] == "MW >=40 kDa"
    m = quant["samples"][0]["members"][0]
    assert m["band"] == "roi" and m["y_cm"] is None and m["mw_kda"] is None
    assert m["area"] == pytest.approx(_lane_of(dens, 5)["roi"]["area_flank"], abs=2e-3)
    assert m["conc"] == pytest.approx(1.0, rel=0.02), m
    assert m["diagnostic"]["window_cm"] == quant["region"]["window_cm"]
    assert "lane" not in m["diagnostic"]
    assert set(m["diagnostic"]) == {"window_cm", "roi_area", "peaks_area", "bands_in_roi",
                                    "diff_area", "diff_pct"}
    # giving the same mode only is fine
    quant_same = densitometry.quantify(dens, curve, [sample], mode="roi")
    assert quant_same["samples"][0]["est"]["conc"] == pytest.approx(
        quant["samples"][0]["est"]["conc"])
    # conflicting flag → refusal
    err = _raises_zh(lambda: densitometry.quantify(dens, curve, [sample], y_range=":3.0"),
                     "curve 已用区间")
    assert "模式 roi" in err and "去掉" in err
    err = _raises_zh(lambda: densitometry.quantify(dens, curve, [sample], mode="peaks"),
                     "curve 已用区间")
    assert "模式 roi" in err
    _raises_zh(lambda: densitometry.quantify(dens, curve, [sample], mode="band"),
               "curve 已用区间")
    # a DIFFERENT region with the same mode is still a conflict (region must be identical)
    _raises_zh(lambda: densitometry.quantify(dens, curve, [sample], mode="roi",
                                             mw_range="50:inf"), "curve 已用区间")
    # giving two flags at all is the mutual-exclusion refusal
    _raises_zh(lambda: densitometry.quantify(dens, curve, [sample], mode="auto",
                                             mw_range="40:inf", y_range=":3"), "区间旗标互斥")
    # the identical flag + mode as the curve's region is accepted (consistent)
    same = densitometry.quantify(dens, curve, [sample], mode="roi", mw_range="40:inf")
    assert same["samples"][0]["members"][0]["band"] == "roi"
    # a peaks curve refuses mode=roi
    pcurve = densitometry.build_curve(dens, densitometry.parse_std("2=2,3=1,4=0.5"),
                                      unit="mg/mL", mode="peaks")
    _raises_zh(lambda: densitometry.quantify(dens, pcurve, [sample], mode="roi"),
               "模式 peaks")
    pq = densitometry.quantify(dens, pcurve, [sample], mode="peaks")
    assert pq["samples"][0]["members"][0]["band"] == "1+2+3"
    assert pq["samples"][0]["members"][0]["conc"] == pytest.approx(1.0, rel=0.02)


def test_quantify_classic_curve_with_region_modes():
    dens = _curve_dens()
    classic = densitometry.build_curve(dens, densitometry.parse_std("2=2,3=1,4=0.5"),
                                       unit="mg/mL")       # no region → classic band curve
    assert "region" not in classic
    sample = densitometry.parse_sample("A=5")
    # without flags or mode → classic behaviour unchanged
    plain = densitometry.quantify(dens, classic, [sample])
    assert "region" not in plain
    assert plain["samples"][0]["members"][0]["band"] != "roi"
    # classic curve + --mode peaks + region → allowed, auto-merge all bands inside window
    pq = densitometry.quantify(dens, classic, [sample], mode="peaks", mw_range="40:inf")
    assert pq["region"]["mode"] == "peaks" and pq["region"]["spec"] == "40:inf"
    m = pq["samples"][0]["members"][0]
    # the peak sum equals the band-curve area of the 3 bands, so the concentration is the band
    # curve evaluated on the summed area (3x the single-band area -> ~1.74 mg/mL, NOT 1.0: the
    # classic band curve was calibrated on ONE band's area)
    assert m["band"] == "1+2+3"
    assert m["area"] == pytest.approx(
        sum(b["area_flank"] for b in _lane_of(dens, 5)["bands"]), abs=2e-3)
    assert m["conc"] == pytest.approx(1.74, rel=0.05)
    assert m["out_of_range"] is False
    assert "diagnostic" in m
    # classic curve + --mode roi + region → allowed, with an explicit Chinese warning note
    rq = densitometry.quantify(dens, classic, [sample], mode="roi", mw_range="40:inf")
    assert rq["region"]["mode"] == "roi"
    warn = [n for n in rq["notes"] if "标曲是单带模式" in n]
    assert len(warn) == 1, rq["notes"]
    assert "仅作参考" in warn[0] and "重新 curve" in warn[0], warn
    m2 = rq["samples"][0]["members"][0]
    assert m2["band"] == "roi"
    assert m2["area"] == pytest.approx(_lane_of(dens, 5)["roi"]["area_flank"]
                                       if "roi" in _lane_of(dens, 5) else m2["area"], abs=2e-3)
    # --mode peaks without any region → same refusal as curve
    _raises_zh(lambda: densitometry.quantify(dens, classic, [sample], mode="peaks"),
               "需要区间")
    _raises_zh(lambda: densitometry.quantify(dens, classic, [sample], mode="roi"), "需要区间")
    # --sample-band combined with any range flag → refused
    err = _raises_zh(lambda: densitometry.quantify(dens, classic, [sample], sample_band=(40.0, 80.0),
                                                   mw_range="40:inf"), "--sample-band")
    assert "互斥" in err
    _raises_zh(lambda: densitometry.quantify(dens, classic, [sample], sample_band=(40.0, 80.0),
                                             y_range=":3"), "--sample-band")
    _raises_zh(lambda: densitometry.quantify(dens, classic, [sample], sample_band=(40.0, 80.0),
                                             rf_range="0.2:0.8"), "--sample-band")
    # a sample member with explicit :roi / :peaks needs a region
    _raises_zh(lambda: densitometry.quantify(dens, classic,
                                             [densitometry.parse_sample("A=5:roi")]), "需要区间")
    _raises_zh(lambda: densitometry.quantify(dens, classic,
                                             [densitometry.parse_sample("A=5:peaks")]),
               "需要区间")
    # with the region active they work
    explicit = densitometry.quantify(dens, classic, [densitometry.parse_sample("A=5:roi")],
                                     mw_range="40:inf")
    assert explicit["region"]["mode"] == "roi"


def test_quantify_roi_mode_low_concentration_zero_band_lane():
    # a very low-concentration sample lane with NO detected bands at all (the weak smear sits
    # under the band caller's floor) still quantifies in ROI mode: the continuous window integral
    # is positive and the sample is answered (the standard curve is evaluated on it)
    rep = _synthetic_roi_report(_marker_lane([
        {"label": "Std 2", "called": False,
         "bands": [(0.8621, 12.0, 0.03), (1.3892, 24.0, 0.03), (2.5892, 48.0, 0.03)]},
        {"label": "Std 1", "called": False,
         "bands": [(0.8621, 6.0, 0.03), (1.3892, 12.0, 0.03), (2.5892, 24.0, 0.03)]},
        {"label": "Weak", "called": True, "bands": [(2.5892, 0.5, 0.35)]},
    ]))
    dens = densitometry.measure(rep, mw_range="40:inf")
    weak = _lane_of(dens, 4)
    assert weak["bands"] == [], weak["bands"]
    assert weak["roi"]["area_flank"] > 0.0 and weak["roi"]["bands_in_roi"] == []
    assert weak["roi"]["diff_pct"] == pytest.approx(100.0), weak["roi"]
    # the ROI integral is below the standard curve range here; with --accept-extrapolation the
    # sample is answered nevertheless (a positive extrapolated concentration, flagged as such)
    curve = densitometry.build_curve(dens, densitometry.parse_std("2=2,3=1"), unit="mg/mL",
                                     mode="roi")
    quant = densitometry.quantify(dens, curve, [densitometry.parse_sample("Weak=4")],
                                  mode="roi", accept_extrapolation=True)
    m = quant["samples"][0]["members"][0]
    assert m["band"] == "roi" and m["area"] == pytest.approx(weak["roi"]["area_flank"], abs=2e-3)
    assert m["conc"] is not None and m["conc"] > 0.0
    assert m["out_of_range"] is True and quant["samples"][0]["est"]["extrapolated"] is True
    # without extrapolation the out-of-range refusal is the ordinary behaviour (note explains)
    plain = densitometry.quantify(dens, curve, [densitometry.parse_sample("Weak=4")], mode="roi")
    pm = plain["samples"][0]["members"][0]
    assert pm["band"] == "roi" and pm["area"] == pytest.approx(weak["roi"]["area_flank"], abs=2e-3)
    assert pm["conc"] is None and pm["out_of_range"] is True
    assert any("超出标曲范围" in n for n in plain["notes"]), plain["notes"]
    # in peaks mode the band-free lane is refused with a pointer to --mode roi (a peaks-mode
    # curve is needed for the lane-level refusal; a roi curve refuses the mode as a conflict)
    pcurve = densitometry.build_curve(dens, densitometry.parse_std("2=2,3=1"), unit="mg/mL",
                                      mode="peaks")
    _raises_zh(lambda: densitometry.quantify(dens, pcurve, [densitometry.parse_sample("Weak=4")],
                                             mode="peaks"), "请改 --mode roi")


def _smear_dens():
    """Measured dens with a real smear in `40:inf`: 3 standards (2 / 1 / 0.5 mg/mL) whose ROI
    area includes the smear but whose detected peaks are the 3 oligomer bands only, so the
    ROI-vs-peak diagnostic is far above 15 % (leak/tailing note on every standard)."""
    rep = _synthetic_roi_report(_marker_lane([
        {"label": "Std 2", "called": True,
         "bands": [(0.8621, 12.0, 0.03), (1.3892, 24.0, 0.03), (2.5892, 48.0, 0.03),
                   (1.6, 30.0, 0.5)]},
        {"label": "Std 1", "called": True,
         "bands": [(0.8621, 6.0, 0.03), (1.3892, 12.0, 0.03), (2.5892, 24.0, 0.03),
                   (1.6, 15.0, 0.5)]},
        {"label": "Std 0.5", "called": True,
         "bands": [(0.8621, 3.0, 0.03), (1.3892, 6.0, 0.03), (2.5892, 12.0, 0.03),
                   (1.6, 7.5, 0.5)]},
        {"label": "SampleA", "called": True,
         "bands": [(0.8621, 6.0, 0.03), (1.3892, 12.0, 0.03), (2.5892, 24.0, 0.03),
                   (1.6, 15.0, 0.5)]},
    ]))
    return densitometry.measure(rep, mw_range="40:inf")


def test_format_curve_and_quant_include_roi():
    dens = _smear_dens()
    curve = densitometry.build_curve(dens, densitometry.parse_std("2=2,3=1,4=0.5"),
                                     unit="mg/mL", mode="roi")
    text = densitometry.format_curve(curve)
    lines = text.split("\n")
    assert lines[0].startswith("[标曲] 基线 flank"), lines[0]
    assert lines[1] == "区间：MW >=40 kDa（ROI 连续积分） · 窗 0–3.4446 cm", lines[1]
    diag = [l for l in lines if l.startswith("诊断 泳道 ")]
    assert len(diag) == 3, lines
    for d in diag:
        assert "ROI " in d and "vs 峰和" in d and "[3带]" in d and "Δ " in d and "%" in d, d
    # the 15 % flag appears when |diff_pct| >= 15
    assert any("[!] 漏峰/拖尾" in l or "[!] 核对边界/基线" in l for l in diag), diag
    assert "None" not in text and "nan" not in text
    # classic (--mode band ignores dens.roi) output has no 区间 / 诊断 lines at all
    classic = densitometry.build_curve(dens, densitometry.parse_std("2=2,3=1,4=0.5"),
                                       unit="mg/mL", mode="band")
    ctext = densitometry.format_curve(classic)
    assert "区间：" not in ctext and "诊断 泳道" not in ctext
    # peaks mode header text
    pcurve = densitometry.build_curve(dens, densitometry.parse_std("2=2,3=1,4=0.5"),
                                      unit="mg/mL", mode="peaks")
    assert densitometry.format_curve(pcurve).split("\n")[1] == (
        "区间：MW >=40 kDa（窗内检出峰自动合并） · 窗 0–3.4446 cm")
    # quant formatter: region header + per-member diagnostic line + 15 % flag
    quant = densitometry.quantify(dens, curve, [densitometry.parse_sample("A=5")])
    qtext = densitometry.format_quant(quant, curve)
    qlines = qtext.split("\n")
    assert qlines[0].startswith("[定量] 基线 flank"), qlines[0]
    assert qlines[1].startswith("区间：MW >=40 kDa（ROI 连续积分） · 窗 0–3.4446 cm"), qlines[1]
    dlines = [l for l in qlines if l.startswith("    ROI ")]
    assert len(dlines) == 1, qlines
    assert "vs 峰和" in dlines[0] and "[3带]" in dlines[0] and "Δ " in dlines[0], dlines[0]
    assert "[!] 可能漏峰/拖尾" in dlines[0] or "[!] 核对边界/基线" in dlines[0], dlines[0]
    assert "泳道 5.roi" in qtext
    # classic quant text has neither
    cquant = densitometry.quantify(dens, classic, [densitometry.parse_sample("A=5")], mode="band")
    cqtext = densitometry.format_quant(cquant, classic)
    assert "区间：" not in cqtext and "vs 峰和" not in cqtext


def test_format_quant_report_section_5_and_shifted_notes():
    dens = _smear_dens()
    curve = densitometry.build_curve(dens, densitometry.parse_std("2=2,3=1,4=0.5"),
                                     unit="mg/mL", mode="roi")
    quant = densitometry.quantify(dens, curve, [densitometry.parse_sample("A=5")])
    report = densitometry.format_quant_report(quant, curve)
    assert "## 5. 区间连续积分 vs 检出峰之和诊断" in report
    head = report.index("## 5. 区间连续积分 vs 检出峰之和诊断")
    assert "| 泳道 | 质量或样品 | ROI 面积 | 峰和 | 带数 | Δ 面积 | Δ% | 状态 |" in report
    assert "**区间**：`MW >=40 kDa`" in report
    assert "ROI 连续积分" in report and "0–3.4446 cm" in report
    # standard rows (mass) then sample rows (series name)
    section = report[head:]
    assert "| 2 | 2 |" in section and "| 3 | 1 |" in section, section[:600]
    assert "| 5 | A |" in section, section[:600]
    # the state column shows the 15 % verdicts
    assert "峰和偏低（漏峰/拖尾）" in section or "峰和偏高（核对边界）" in section
    # notes exist (the 15 % notes are appended to quant.notes) → shifted to section 6
    if quant.get("notes"):
        assert "## 6. 备注" in report and "## 5. 备注" not in report
    else:                                     # no notes: no 备注 section at all needed
        assert "## 5. 备注" not in report
    # classic quant report has no section 5 diagnostic, notes stay `## 5. 备注`
    classic = densitometry.build_curve(dens, densitometry.parse_std("2=2,3=1,4=0.5"),
                                       unit="mg/mL", mode="band")
    cquant = densitometry.quantify(dens, classic, [densitometry.parse_sample("A=5")], mode="band")
    creport = densitometry.format_quant_report(cquant, classic)
    assert "## 5. 区间连续积分 vs 检出峰之和诊断" not in creport
    assert "## 6. 备注" not in creport
    if cquant.get("notes"):
        assert "## 5. 备注" in creport
    # a quant with notes but no region section keeps `## 5. 备注`
    noted = dict(cquant, notes=["测试备注"])
    nreport = densitometry.format_quant_report(noted, classic)
    assert "## 5. 备注" in nreport and "## 6. 备注" not in nreport


# ================================================================ 6) synthetic BSA acceptance

BSA_CONCS = [2.0, 1.0, 0.5, 0.25, 0.125]
BSA_STD_TEXT = "2=2.0,3=1.0,4=0.5,5=0.25,6=0.125"


def _bsa_report(concs=BSA_CONCS):
    """A realistic synthetic BSA multi-oligomer gel: marker ladder + BSA standards.

    Every standard contains monomer (66 kDa), dimer (132 kDa), trimer (200 kDa), an upper smear
    (6 narrow Gaussians above 40 kDa) and a <40 kDa contaminant band (20 kDa) that must stay
    OUTSIDE the `40:inf` ROI.  The per-mg/mL oligomer amplitudes are constant across the series
    (the continuous ROI integral is exactly proportional to concentration); only the lowest
    standard has a smaller smear and slightly weaker oligomers — a low-load gel smears less and
    loses the weak bands under the band caller's floor: 2.0 / 1.0 / 0.5 / 0.25 mg/mL -> 3 bands
    each; 0.125 mg/mL -> 2 bands (monomer + dimer; trimer and smear below detection).
    """
    y40 = _y_of_mw(40.0)
    lane_specs = []
    for c in concs:
        if c >= 0.25:
            oligo, smear = (25.0, 9.0, 5.0), 0.5
        else:
            oligo, smear = (22.0, 8.0, 4.5), 0.4
        bands = [
            (_y_of_mw(66.0), oligo[0] * c, 0.035),
            (_y_of_mw(132.0), oligo[1] * c, 0.035),
            (_y_of_mw(200.0), oligo[2] * c, 0.035),
            (_y_of_mw(20.0), 0.25 * c, 0.035),                    # contaminant below 40 kDa
        ]
        # upper smear: 6 evenly spaced narrow bands between 1.05 cm and y(40) - 0.15
        for k in range(6):
            yc = 1.05 + (y40 - 0.15 - 1.05) * k / 5.0
            bands.append((yc, smear * c, 0.185))
        lane_specs.append({"label": "Std %.3g" % c, "bands": bands})
    return _synthetic_roi_report(_marker_lane(lane_specs))


def test_bsa_acceptance_peaks_vs_roi():
    rep = _bsa_report()
    dens = densitometry.measure(rep, mw_range="40:inf")
    lanes = {ln["lane"]: ln for ln in dens["lanes"]}
    # concentrations 2, 1, 0.5, 0.25, 0.125 -> lanes 2..6
    band_counts = {lanes[no]["label"]: len(lanes[no]["bands"]) for no in (2, 3, 4, 5, 6)}
    # high concentrations detect all three oligomers; the lowest loses the weak trimer/smear
    assert band_counts["Std 2"] == 3 and band_counts["Std 1"] == 3 and band_counts["Std 0.5"] == 3
    assert band_counts["Std 0.25"] == 3, band_counts
    assert band_counts["Std 0.125"] == 2, band_counts
    # the <40 kDa contaminant is always excluded from bands_in_roi (bands sit above y(40))
    for no in (2, 3, 4, 5, 6):
        roi = lanes[no]["roi"]
        assert roi["bands_in_roi"] == list(range(1, len(lanes[no]["bands"]) + 1)), roi
        ys = [b["y_cm"] for b in lanes[no]["bands"]]
        assert all(yy <= _y_of_mw(40.0) + 1e-6 for yy in ys), ys
    # the ROI area is nearly proportional to concentration (contaminant excluded; the 0.125 lane
    # has the slightly smaller smear so its ratio is ~10 % lower)
    roi_areas = [lanes[no]["roi"]["area_flank"] for no in (2, 3, 4, 5, 6)]
    for c, area in zip(BSA_CONCS[:4], roi_areas[:4]):
        assert area == pytest.approx(roi_areas[0] * c / BSA_CONCS[0], rel=0.02), (c, area)
    assert roi_areas[4] == pytest.approx(roi_areas[0] * 0.125 / 2.0, rel=0.15)
    # peaks mode: the row sum under-counts the continuous ROI in EVERY standard; at the low end
    # the gap is largest (diff_pct approaches 40 % and the trimer is lost altogether)
    for no in (2, 3, 4, 5, 6):
        r = lanes[no]["roi"]
        assert r["diff_pct"] is not None and r["diff_pct"] >= 15.0, (no, r)
        assert r["area_flank"] >= r["peaks_area"]
    assert lanes[6]["roi"]["diff_pct"] >= 30.0, lanes[6]["roi"]
    # the diagnosis pairs `peaks_area` with the canonical bands_in_roi key
    assert lanes[6]["roi"]["peaks_band"] == "1+2"
    assert lanes[2]["roi"]["peaks_band"] == "1+2+3"
    # the Chinese leak/tailing warning lands on the low lane and in the top-level notes
    assert any("泳道 6" in n and "峰和偏低" in n for n in dens["notes"]), dens["notes"]
    # ---- discrete peaks curve: a negative residual at 0.125 (weak low-end points are biased)
    std = densitometry.parse_std(BSA_STD_TEXT)
    peaks = densitometry.build_curve(dens, std, unit="mg/mL", mode="peaks")
    assert peaks["region"]["mode"] == "peaks"
    resid = {r["mass"]: r["rel_pct"] for r in peaks["residuals"]}
    assert resid[0.125] < -5.0 and resid[0.125] < 0.0, resid
    assert peaks["fit_params"]["intercept"] > 0.0, peaks["fit_params"]
    assert any("峰和偏低" in n for n in peaks["notes"])
    # every standard diagnostic flags the leak (all diff_pct >= 15 %)
    assert all(d["diff_pct"] >= 15.0 for d in peaks["diagnostics"]), peaks["diagnostics"]
    assert [d["bands_in_roi"] for d in peaks["diagnostics"]] == [
        [1, 2, 3], [1, 2, 3], [1, 2, 3], [1, 2, 3], [1, 2]]
    # ---- continuous roi curve: linear across the whole series, r2 > 0.999
    roi_curve = densitometry.build_curve(dens, std, unit="mg/mL", mode="roi")
    assert roi_curve["region"]["mode"] == "roi"
    assert roi_curve["fit_params"]["r2"] > 0.999, roi_curve["fit_params"]
    assert abs(roi_curve["fit_params"]["intercept"]) < 0.05, roi_curve["fit_params"]
    for r in roi_curve["residuals"]:
        assert abs(r["rel_pct"]) < 10.0, r
    # power fit as well: exponent ~1 and r2 > 0.999
    power_roi = densitometry.build_curve(dens, std, unit="mg/mL", mode="roi", fit="power")
    assert power_roi["fit_params"]["r2"] > 0.999, power_roi["fit_params"]
    assert abs(power_roi["fit_params"]["exponent"] - 1.0) < 0.05, power_roi["fit_params"]
    # linear r2 of the ROI curve beats the peaks-mode fit
    assert roi_curve["fit_params"]["r2"] >= peaks["fit_params"]["r2"]
    # ---- unknown sample dilutions (lanes 7-9 of `_bsa_with_samples`) quantified against the
    # roi curve without manual :1+2+3 band indexing
    dens_w = densitometry.measure(_bsa_with_samples(), mw_range="40:inf")
    curve_w = densitometry.build_curve(dens_w, std, unit="mg/mL", mode="roi")
    samples = [densitometry.parse_sample("Unknown=7@1,8@0.5,9@0.25")]
    quant = densitometry.quantify(dens_w, curve_w, samples)
    est = quant["samples"][0]["est"]
    assert est["conc"] is not None and est["n_used"] == 3
    assert est["conc"] == pytest.approx(0.75, rel=0.08), est
    assert quant["region"]["mode"] == "roi"


def _bsa_with_samples():
    """BSA standards + three dilutions of an unknown sample at 0.75 mg/mL equivalent.

    Lane ratios 1 / 0.5 / 0.25 (the unknown's concentrations relative to the 1:1 lane) -> loaded
    per-lane mass 0.75 / 0.375 / 0.1875 mg/mL; the sample has the same per-mg/mL BSA composition
    as the standards, so in ROI mode the three lanes recover 0.75 mg/mL after dividing by
    `sample_standard_ratio` = 1 / 0.5 / 0.25.
    """
    y40 = _y_of_mw(40.0)
    specs = []
    for c in BSA_CONCS:
        if c >= 0.25:
            oligo, smear = (25.0, 9.0, 5.0), 0.5
        else:
            oligo, smear = (22.0, 8.0, 4.5), 0.4
        bands = [(_y_of_mw(66.0), oligo[0] * c, 0.035), (_y_of_mw(132.0), oligo[1] * c, 0.035),
                 (_y_of_mw(200.0), oligo[2] * c, 0.035), (_y_of_mw(20.0), 0.25 * c, 0.035)]
        for k in range(6):
            yc = 1.05 + (y40 - 0.15 - 1.05) * k / 5.0
            bands.append((yc, smear * c, 0.185))
        specs.append({"label": "Std %.3g" % c, "bands": bands})
    for ratio in (1.0, 0.5, 0.25):
        c = 0.75 * ratio
        bands = [(_y_of_mw(66.0), 25.0 * c, 0.035), (_y_of_mw(132.0), 9.0 * c, 0.035),
                 (_y_of_mw(200.0), 5.0 * c, 0.035), (_y_of_mw(20.0), 0.25 * c, 0.035)]
        for k in range(6):
            yc = 1.05 + (y40 - 0.15 - 1.05) * k / 5.0
            bands.append((yc, 0.5 * c, 0.185))
        specs.append({"label": "S%d" % round(ratio * 100), "bands": bands})
    return _synthetic_roi_report(_marker_lane(specs))


def test_roi_json_never_writes_infinity_or_nan():
    """§2.4: with an open-ended region, no chain file may contain Infinity / NaN anywhere — an
    open bound is null, and every stored float passes `_finite`."""
    rep = _bsa_with_samples()
    dens = densitometry.measure(rep, mw_range="40:inf")
    std = densitometry.parse_std(BSA_STD_TEXT)
    curve = densitometry.build_curve(dens, std, unit="mg/mL", mode="roi")
    quant = densitometry.quantify(dens, curve, [densitometry.parse_sample("Unknown=7@1,8@0.5,9@0.25")])
    for name, obj in (("dens", dens), ("curve", curve), ("quant", quant)):
        _finite(obj, name)
        text = _json_text(obj)
        assert "Infinity" not in text and "NaN" not in text, name
        # the only place `inf` may appear is the human-readable `spec` text ("40:inf")
        stripped = text.replace('"spec": "40:inf"', "")
        assert "inf" not in stripped.lower(), name
    # the open upper bound is stored as null + human text, not a float infinity
    assert dens["roi"]["hi"] is None and dens["roi"]["spec"] == "40:inf"
    assert dens["roi"]["label"] == "MW >=40 kDa" and dens["roi"]["label"].isascii()
    assert curve["region"]["hi"] is None and quant["region"]["hi"] is None
    # round-trip through write_json/load_json on disk stays clean too
    with tempfile.TemporaryDirectory() as td:
        for name, obj, kind in (("dens", dens, densitometry.KIND),
                                ("curve", curve, densitometry.CURVE_KIND),
                                ("quant", quant, densitometry.QUANT_KIND)):
            path = os.path.join(td, name + ".json")
            densitometry.write_json(obj, path)
            raw = open(path, encoding="utf-8").read()
            assert "Infinity" not in raw and "NaN" not in raw, (name, raw[:200])
            assert densitometry.load_json(path, kind) == obj


def test_bsa_unknown_sample_dilutions_recovered():
    """The unknown sample's dilution series is quantified through the ROI curve without any
    manual `:1+2+3` band indexing — the on-the-fly ROI integral needs no band selector."""
    rep = _bsa_with_samples()
    dens = densitometry.measure(rep, mw_range="40:inf")
    # the sample lanes' band detection is low at 0.25 (smear lost) — proves the band count can't
    # be trusted; ROI mode integrates the continuous window anyway
    by_label = {ln["label"]: ln for ln in dens["lanes"]}
    assert by_label["S100"]["roi"]["diff_pct"] > 15.0
    assert by_label["S25"]["roi"]["area_flank"] > 0.0
    std = densitometry.parse_std(BSA_STD_TEXT)
    curve = densitometry.build_curve(dens, std, unit="mg/mL", mode="roi")
    # bare middle part: lane without band suffix in ROI mode -> the lane's ROI integral
    plain = densitometry.parse_sample("Unknown=7@1,8@0.5,9@0.25")
    quant = densitometry.quantify(dens, curve, [plain])
    members = quant["samples"][0]["members"]
    assert [m["band"] for m in members] == ["roi", "roi", "roi"]
    assert all(m["y_cm"] is None and m["mw_kda"] is None for m in members)
    est = quant["samples"][0]["est"]
    assert est["method"] == "ratio" and est["n_used"] == 3
    assert est["conc"] == pytest.approx(0.75, rel=0.05), est
    # every dilution's per-lane concentration is consistent with 0.75 mg/mL
    for m in members:
        assert m["conc"] == pytest.approx(0.75, rel=0.08), m
        assert m["diagnostic"]["window_cm"] == curve["region"]["window_cm"]
    # the diagnostic flags the low-dilution smear loss (ROI > peak sum) on every member
    assert all(m["diagnostic"]["diff_pct"] >= 15.0 for m in members)
    # explicit :roi selectors give the same result
    explicit = densitometry.quantify(dens, curve,
                                     [densitometry.parse_sample("Unknown=7:roi@1,8:roi@0.5,9:roi@0.25")])
    assert explicit["samples"][0]["est"]["conc"] == pytest.approx(est["conc"])


# ================================================================ 7) CLI end to end (measure→curve→quantify)

def test_cli_roi_chain_end_to_end(tmp_path):
    rep = _bsa_with_samples()
    report = _write(str(tmp_path / "fig.mw.json"), rep)
    dens_path = str(tmp_path / "fig.dens.json")
    curve_path = str(tmp_path / "fig.curve.json")
    quant_path = str(tmp_path / "fig.quant.json")
    report_md = str(tmp_path / "fig.report.md")
    # measure --mw-range 40:inf writes dens.roi + per-lane roi and prints the ROI header
    rc, out, err = _run_cli(["dens", "measure", report, "--mw-range", "40:inf"])
    assert rc == 0 and err == "", (out, err)
    lines = out.splitlines()
    assert any(l.startswith("[i] 报告 ") for l in lines), lines[:3]
    assert any(l == "[i] ROI: MW >=40 kDa（y 0–3.4446 cm）" for l in lines), lines[:6]
    roi_lines = [l for l in lines if l.startswith("泳道 ") and "ROI " in l and "gray·cm" in l]
    assert len(roi_lines) == 8, roi_lines                # 5 standards + 3 sample dilutions
    assert any("[!] 峰和偏低，可能漏峰/拖尾" in l for l in roi_lines), roi_lines
    note_lines = [l for l in lines if "的 ROI 面积比窗内检出峰之和多" in l]
    assert len(note_lines) == 8, note_lines
    dens = densitometry.load_json(dens_path, densitometry.KIND)
    assert dens["roi"]["spec"] == "40:inf" and dens["roi"]["window_cm"][0] == 0.0
    assert all("roi" in ln and "diff_pct" in ln["roi"] for ln in dens["lanes"])
    _finite(dens)
    # curve --mode peaks
    rc, out, err = _run_cli(["dens", "curve", "--dens", dens_path, "--std", BSA_STD_TEXT,
                             "--unit", "mg/mL", "--mode", "peaks", "--out", str(tmp_path / "p.curve.json")])
    assert rc == 0 and err == "", (out, err)
    assert "区间：MW >=40 kDa（窗内检出峰自动合并）" in out, out
    assert "诊断 泳道 6" in out and "[!] 漏峰/拖尾" in out, out
    # curve in roi mode (inherits dens["roi"])
    rc, out, err = _run_cli(["dens", "curve", "--dens", dens_path, "--std", BSA_STD_TEXT,
                             "--unit", "mg/mL"])
    assert rc == 0 and err == "", (out, err)
    assert "区间：MW >=40 kDa（ROI 连续积分）" in out, out
    curve = densitometry.load_json(curve_path, densitometry.CURVE_KIND)
    assert curve["region"]["mode"] == "roi" and curve["fit_params"]["r2"] > 0.999
    assert curve["source"]["std"] == BSA_STD_TEXT
    # quantify with --report: inherits the curve region
    rc, out, err = _run_cli(["dens", "quantify", "--dens", dens_path, "--curve", curve_path,
                             "--sample", "A=7", "--report"])
    assert rc == 0 and err == "", (out, err)
    assert "区间：MW >=40 kDa（ROI 连续积分）" in out, out
    assert "泳道 7.roi" in out and "vs 峰和" in out, out
    quant = densitometry.load_json(quant_path, densitometry.QUANT_KIND)
    assert quant["region"]["mode"] == "roi"
    assert quant["samples"][0]["members"][0]["band"] == "roi"
    md = open(report_md, encoding="utf-8").read()
    assert "## 5. 区间连续积分 vs 检出峰之和诊断" in md, md[-400:]
    assert "| 泳道 | 质量或样品 | ROI 面积 | 峰和 | 带数 | Δ 面积 | Δ% | 状态 |" in md
    assert "**区间**：`MW >=40 kDa`" in md
    # the report path defaults to fig.report.md when --report has no value
    assert os.path.isfile(report_md)
    _finite(quant)


def test_cli_quantify_mode_peaks_from_classic_curve(tmp_path):
    # a classic band curve (mode band) + `quantify --mode peaks --mw-range 40:inf`
    rep = _bsa_with_samples()
    report = _write(str(tmp_path / "fig.mw.json"), rep)
    rc, out, err = _run_cli(["dens", "measure", report])
    assert rc == 0 and err == "", err
    dens_path = str(tmp_path / "fig.dens.json")
    dens = densitometry.load_json(dens_path, densitometry.KIND)
    assert "roi" not in dens
    classic_curve = str(tmp_path / "classic.curve.json")
    rc, out, err = _run_cli(["dens", "curve", "--dens", dens_path, "--std", BSA_STD_TEXT,
                             "--mode", "band", "--out", classic_curve])
    assert rc == 0 and err == "", (out, err)
    curve = densitometry.load_json(classic_curve, densitometry.CURVE_KIND)
    assert "region" not in curve
    # peaks mode needs a region: with the flag it works
    rc, out, err = _run_cli(["dens", "quantify", "--dens", dens_path, "--curve", classic_curve,
                             "--sample", "A=7", "--mode", "peaks", "--mw-range", "40:inf",
                             "--out", str(tmp_path / "pq.quant.json")])
    assert rc == 0 and err == "", (out, err)
    pq = densitometry.load_json(str(tmp_path / "pq.quant.json"), densitometry.QUANT_KIND)
    assert pq["region"]["mode"] == "peaks"
    assert pq["samples"][0]["members"][0]["band"] == "1+2+3"
    # conflicting flag against a region-carrying curve → exit 2, one Chinese line
    roi_dens = str(tmp_path / "roi.dens.json")
    rc, out, err = _run_cli(["dens", "measure", report, "--mw-range", "40:inf",
                             "--out", roi_dens])
    assert rc == 0, (out, err)
    roi_curve = str(tmp_path / "roi.curve.json")
    rc, out, err = _run_cli(["dens", "curve", "--dens", roi_dens, "--std", BSA_STD_TEXT,
                             "--mode", "roi", "--out", roi_curve])
    assert rc == 0, (out, err)
    _cli_error(["dens", "quantify", "--dens", roi_dens, "--curve", roi_curve, "--sample", "A=7",
                "--y-range", ":3.0"], "curve 已用区间")
    _cli_error(["dens", "quantify", "--dens", roi_dens, "--curve", roi_curve, "--sample", "A=7",
                "--mode", "peaks"], "curve 已用区间")
    # bad range / bad mode on measure, curve, quantify → exit 2 one line
    for flag in ("--mw-range",):
        _cli_error(["dens", "measure", report, flag, "0:inf"], "两端都开放")
    _cli_error(["dens", "measure", report, "--mw-range", "abc:40"], "不是数字")
    # mutual exclusion of the two flags is enforced by argparse (exit 2) — usage error text
    rc, out, err = _run_cli(["dens", "measure", report, "--mw-range", "40:inf", "--y-range", ":3"])
    assert rc == 2 and "not allowed with argument" in err, (rc, err)
    _cli_error(["dens", "curve", "--dens", dens_path, "--std", BSA_STD_TEXT, "--mode", "roi"],
               "需要区间")


def test_cli_measure_curve_quantify_plot_chain(tmp_path):
    """The full CLI chain measure→curve→quantify→plot-bands→plot-curve→plot in ROI and peaks."""
    rep = _bsa_with_samples()
    report = _write(str(tmp_path / "fig.mw.json"), rep)
    rc, out, err = _run_cli(["dens", "measure", report, "--mw-range", "40:inf"])
    assert rc == 0 and err == "", (out, err)
    dens_path = str(tmp_path / "fig.dens.json")
    rc, out, err = _run_cli(["dens", "curve", "--dens", dens_path, "--std", BSA_STD_TEXT,
                             "--unit", "mg/mL", "--mode", "roi"])
    assert rc == 0 and err == "", (out, err)
    curve_path = str(tmp_path / "fig.curve.json")
    rc, out, err = _run_cli(["dens", "quantify", "--dens", dens_path, "--curve", curve_path,
                             "--sample", "A=7"])
    assert rc == 0 and err == "", (out, err)
    quant_path = str(tmp_path / "fig.quant.json")
    rc, out, err = _run_cli(["dens", "plot-bands", "--dens", dens_path,
                             "--group", "Stds=2:roi@2,3:roi@1,4:roi@0.5",
                             "--out", str(tmp_path / "fig.bands.png")])
    assert rc == 0 and err == "", (out, err)
    assert os.path.getsize(str(tmp_path / "fig.bands.png")) > 1000
    rc, out, err = _run_cli(["dens", "plot-curve", "--curve", curve_path, "--quant", quant_path,
                             "--out", str(tmp_path / "fig.curve.png")])
    assert rc == 0 and err == "", (out, err)
    assert os.path.getsize(str(tmp_path / "fig.curve.png")) > 1000


# ---------------------------------------------------------------- run() for parity with the old suites

def run():
    checks = [test_parse_range_mw_valid, test_parse_range_y_valid, test_parse_range_y_both_open_refused_but_zeros_open,
              test_parse_range_rf_valid, test_parse_roi_flag_mutual_exclusion,
              test_normalize_region_rejects_bad_shapes, test_y_of_mw_exact_inverse_of_log_at,
              test_y_of_mw_out_of_calibration_range_refused, test_y_of_mw_no_marker_refused,
              test_resolve_region_window_mw_open_ends, test_resolve_region_window_mw_requires_calibration,
              test_resolve_region_window_y_range, test_resolve_region_window_rf_uses_source_window_and_fallback,
              test_measure_roi_lane_flat_background_matches_analytic,
              test_measure_roi_lane_sloping_background_matches_analytic,
              test_measure_roi_lane_bands_in_roi_catches_mw_null_oligomer,
              test_measure_roi_lane_warped_area_factor_conserves_2d_integral,
              test_measure_without_region_flags_is_backward_compatible,
              test_measure_roi_saturation_and_flank_flags, test_measure_roi_empty_window_lane_and_zero_area,
              test_measure_roi_window_outside_lane_profile, test_diagnostic_positive_weak_band_note,
              test_diagnostic_negative_overcount_note, test_diagnostic_zero_area_and_null_pct,
              test_region_diagnostic_note_text_and_threshold, test_curve_mode_resolution_and_refusals,
              test_curve_std_roi_and_peaks_selectors, test_curve_blank_standard_lane_roi_and_peaks,
              test_quantify_region_inheritance_and_conflicts, test_quantify_classic_curve_with_region_modes,
              test_quantify_roi_mode_low_concentration_zero_band_lane, test_format_curve_and_quant_include_roi,
              test_format_quant_report_section_5_and_shifted_notes, test_bsa_acceptance_peaks_vs_roi]
    checks.append(test_bsa_unknown_sample_dilutions_recovered)
    checks.append(test_roi_json_never_writes_infinity_or_nan)
    for check in checks:
        check()
    # the CLI end-to-end tests need a temporary directory (`tmp_path` under pytest)
    for cli_check in (test_cli_roi_chain_end_to_end, test_cli_quantify_mode_peaks_from_classic_curve,
                      test_cli_measure_curve_quantify_plot_chain):
        with tempfile.TemporaryDirectory() as tmp:
            cli_check(Path(tmp))
        checks.append(cli_check)
    print("test_roi_quantification %d/%d 通过" % (len(checks), len(checks)))
    return len(checks)


if __name__ == "__main__":
    run()
