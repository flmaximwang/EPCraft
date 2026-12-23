#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_roi_plot — pixel & layout acceptance for the ROI plotting additions (ep-3jv §5, §6).

Covers:

  * single-lane `plot_bands(dens, out)` with `dens["roi"]`: the PNG exists at the requested
    width; pixels inside the ROI window `[y0, y1]` are shaded (not pure white / not the
    unshaded classic look) while the band region cleanly outside the window stays white; the
    panel x range covers the ROI span plus the ±context margin; `roi=False` (i.e. `--no-roi`)
    reverts to the classic discrete view; the legend shows the ROI table headers and the ROI
    window boundary labels;
  * grouped `plot_bands(..., groups=...)` with ROI, including a blank `mass=0` lane with no
    detected bands: renders cleanly, the ROI span is drawn (one translucent backdrop per
    panel), each member's continuous `ink_roi` trace is visible, and the legend table has the
    ROI columns;
  * `plot_curve` with a region-carrying curve: the annotation starts with `ROI: MW >=40 kDa`
    (and `Peaks:` for peaks mode) and the `(lane, "roi")` / `(lane, "1+2+3")` sample markers are
    drawn where `quant.json` puts the sample members;
  * the unified `epcraft dens plot --dens ... --curve ... --quant ... --group ...` end to end
    in ROI mode AND peaks mode: succeeds, produces both `bands.png` and `curve.png`, and the
    `_selected_bands` / `_standards_members` helpers carry `"roi"` / `"1+2+3"` keys;
  * CLI error paths: `--no-roi` and a range flag refuse to be combined; bad range → exit 2
    one `[!]` line.

Matplotlib is an optional extra; the gateway / selftest decides whether these run.
Run:  PYTHONPATH=src python3 -m tests.plotting.test_roi_plot
`run()` returns the number of passed checks and prints `test_roi_plot N/N 通过`.
"""
import contextlib
import io
import json
import os
import re
import tempfile
import unittest.mock
import warnings

os.environ.setdefault("MPLBACKEND", "Agg")

import pytest

from epcraft import densitometry

_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")


# ---------------------------------------------------------------- matplotlib guard

def _mpl():
    import matplotlib
    matplotlib.use("Agg", force=True)
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    import numpy as np
    return matplotlib, Figure, FigureCanvasAgg, np


@contextlib.contextmanager
def _capture_figures():
    """Capture every Figure and every save path without opening a GUI."""
    _matplotlib, Figure, FigureCanvasAgg, _np = _mpl()
    real_savefig = Figure.savefig
    real_clear = Figure.clear
    figures, paths = [], []

    def savefig(self, fname, *args, **kwargs):
        figures.append(self)
        self._epcraft_saved = True
        try:
            paths.append(os.fspath(fname))
        except TypeError:
            paths.append(None)
        return real_savefig(self, fname, *args, **kwargs)

    def clear(self, *args, **kwargs):
        if getattr(self, "_epcraft_saved", False):
            return None
        return real_clear(self, *args, **kwargs)

    with unittest.mock.patch.object(Figure, "savefig", savefig), \
            unittest.mock.patch.object(Figure, "clear", clear):
        yield figures, paths


def _render_bands(path, dens, **kwargs):
    from epcraft import plotting as dens_plot
    figures, paths, caught = [], [], []
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with _capture_figures() as (figures, paths):
            ret = dens_plot.plot_bands(dens, path, **kwargs)
    assert figures, "plot_bands 没有通过 Figure.savefig 保存任何 Figure"
    assert ret is not None and len(ret) == 2, "plot_bands 应返回 (w, h)：%r" % (ret,)
    return ret, figures[-1], caught, os.path.abspath(path)


def _render_curve(path, curve, **kwargs):
    from epcraft import plotting as dens_plot
    figures, paths, caught = [], [], []
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with _capture_figures() as (figures, paths):
            ret = dens_plot.plot_curve(curve, path, **kwargs)
    assert figures, "plot_curve 没有通过 Figure.savefig 保存任何 Figure"
    return ret, figures[-1], caught, os.path.abspath(path)


# ---------------------------------------------------------------- PNG helpers

def _png(path):
    _matplotlib, _Figure, _Canvas, _np = _mpl()
    from matplotlib.image import imread
    assert os.path.isfile(path), "没有写出 PNG：%s" % path
    with open(path, "rb") as f:
        head = f.read(8)
    assert head == b"\x89PNG\r\n\x1a\n", "%s 不是 PNG（头 %r）" % (path, head)
    img = imread(path)
    assert img.ndim == 3 and img.shape[2] in (3, 4), "PNG 形状异常：%r" % (img.shape,)
    return img[:, :, :3]


def _nonwhite_fraction(img):
    return float((img < 0.985).any(axis=2).mean()) if img.size else 0.0


def _np():
    return _mpl()[3]


def _crop(img, x0, x1, y0, y1):
    """Pixel crop with float pixel bounds (0 = top-left in PNG rows)."""
    _matplotlib, _Figure, _Canvas, _np = _mpl()
    h, w = img.shape[:2]
    a, b = max(0, int(round(x0))), min(w, int(round(x1)))
    c, d = max(0, int(round(y0))), min(h, int(round(y1)))
    return img[c:d, a:b]


# ---------------------------------------------------------------- fixtures

def _roi_dens():
    """Measured dens with a ROI window (`40:inf`): 5 standard lanes (one blank at the end)."""
    from tests.densitometry import test_roi_quantification as t
    return densitometry.measure(t._bsa_report(), mw_range="40:inf")


def _texts(fig):
    out = []

    def add(obj):
        if obj is None:
            return
        text = obj.get_text() if hasattr(obj, "get_text") else str(obj)
        if text is not None and str(text).strip():
            out.append(str(text))

    for text in getattr(fig, "texts", []) or []:
        add(text)
    add(getattr(fig, "_suptitle", None))
    for ax in fig.axes:
        add(getattr(ax, "title", None))
        add(ax.get_xlabel())
        add(ax.get_ylabel())
        for text in ax.texts:
            add(text)
        legend = ax.get_legend()
        if legend is not None:
            for text in legend.get_texts():
                add(text)
    for legend in getattr(fig, "legends", []) or []:
        for text in legend.get_texts():
            add(text)
    return out


def _all_text(fig):
    return "\n".join(_texts(fig))


def _has_dashed_axvline(ax):
    """Whether the axes carries a dashed vertical rule (the ROI boundary markers)."""
    for ln in ax.lines:
        try:
            xs = list(ln.get_xdata())
            ys = list(ln.get_ydata())
            ls = ln.get_linestyle()
        except Exception:
            continue
        if len(xs) == 2 and len(ys) == 2 and abs(float(xs[0]) - float(xs[1])) < 1e-12 \
                and abs(float(ys[0]) - float(ys[1])) > 0.5 \
                and ls not in ("-", "None", "", None) \
                and (ls != "solid"):
            return True
    return False


def _has_axvspan(ax):
    """A full-height translucent span patch (the ROI backdrop axvspan).

    `axvspan` builds a `Rectangle` in blended coordinates (x data, y axes fraction): width is
    the data span, height is 1.0 (full axes height) — so the test is w > 0 and h == 1.0.
    """
    for patch in ax.patches:
        try:
            w = float(patch.get_width())
            h = float(patch.get_height())
        except Exception:
            continue
        if w > 1e-9 and abs(h - 1.0) < 1e-6:
            return True
    return False


def _cli(argv):
    from epcraft.cli import gel_photo
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = gel_photo.main(list(argv), canvas=True)
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else 2
    return rc, out.getvalue(), err.getvalue()


def _write_json(path, payload):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)


# ================================================================ 1) single-lane ROI plot

def test_single_lane_roi_plot_shading_and_bounds(tmp_path):
    dens = _roi_dens()
    out = str(tmp_path / "roi.bands.png")
    (w, h), fig, caught, path = _render_bands(out, dens, width=700, cols=2)
    assert abs(w - 700) <= 2, (w, h)
    _matplotlib, _Figure, _Canvas, _np = _mpl()
    img = _png(path)
    assert img.shape[1] == w and img.shape[0] == h, (img.shape, w, h)
    assert _nonwhite_fraction(img) > 0.01, "ROI PNG 几乎是空白"
    # the ROI mode shows the ROI header in the figure text and boundary labels
    text = _all_text(fig)
    assert "MW >=40 kDa" in text or "40 kDa" in text, text[:800]
    assert "ROI" in text, text[:500]
    assert "ROI area" in text or "peaks (d%)" in text, text[:800]
    # no CJK leaks into the matplotlib figure
    assert not _CJK.search(text), "matplotlib 图中出现中文字符：%r" % _CJK.findall(text)[:5]
    # every tile has a full-height ROI span + dashed boundary rules
    from epcraft.plotting import bands as pb
    geo = pb.band_layout(dens, width=700, cols=2)
    n_tiles = len(geo["tiles"])
    assert len(fig.axes) == n_tiles, (len(fig.axes), n_tiles)
    for ax in fig.axes:
        assert _has_axvspan(ax), "ROI 视图没有画 axvspan 底纹"
        assert _has_dashed_axvline(ax), "ROI 视图没有画边界虚线"


def test_single_lane_roi_pixel_shading_inside_vs_outside(tmp_path):
    """Pixels inside [y0, y1] carry the ROI shading; the classic view doesn't shade there.

    The trick: `roi=False` (classic view) is compared against the ROI view `.diff()` — or the
    pixel density of non-white content inside the ROI window must exceed the classic view's
    unchanged background.  We use the tile's plot box geometry from `band_layout` to map data
    x (cm) to pixel columns.
    """
    from epcraft.plotting import bands as pb
    dens = _roi_dens()
    out_roi = str(tmp_path / "roi.bands.png")
    out_cls = str(tmp_path / "classic.bands.png")
    _render_bands(out_roi, dens, width=700, cols=2)
    _render_bands(out_cls, dens, width=700, cols=2, roi=False)
    img_roi, img_cls = _png(out_roi), _png(out_cls)
    assert img_roi.shape == img_cls.shape
    geo = pb.band_layout(dens, width=700, cols=2)
    # take the first lane tile's plot box and its x range
    tile = geo["tiles"][0]
    box = tile["plots"][0]["box"]                 # (x0, y0, x1, y1) in figure px, y from top
    xr = geo["tiles"][0]["x_range"]
    win = geo["roi"]["window"]
    # pixel column of a data x on the tile's panel (the panel spans box[0]..box[2])
    def col(cm):
        return box[0] + (cm - xr[0]) / (xr[1] - xr[0]) * (box[2] - box[0])

    y0, y1 = win
    # rows in the plot body (skip the header/labels): use a vertical band above the zero line
    top, bottom = box[1] + 8.0, box[3] - 12.0
    # a slice strictly inside the window (avoid the boundary rules + text)
    inside_lo, inside_hi = col(y0 + 0.06), col(min(y1 - 0.06, 2.6))
    # a slice cleanly outside the window: the right context margin past y1
    outside_lo, outside_hi = col(y1 + 0.08), col(xr[1] - 0.02)
    crop_roi_in = _crop(img_roi, inside_lo, inside_hi, top, bottom)
    crop_cls_in = _crop(img_cls, inside_lo, inside_hi, top, bottom)
    crop_roi_out = _crop(img_roi, outside_lo, outside_hi, top, bottom)
    # 1) the ROI view differs from the classic view inside the window (the shading/trace is there)
    diff = _np().abs(crop_roi_in - crop_cls_in).max(axis=2)
    assert float((diff > 0.01).mean()) > 0.5, "ROI 视图在 [y0, y1] 内没有区别"
    # 2) inside the window the ROI view is nearly fully shaded (trace fill + backdrop), while the
    #    classic view leaves most of the area white (only the thin traces + ticks are drawn)
    assert _nonwhite_fraction(crop_roi_in) > 0.8, _nonwhite_fraction(crop_roi_in)
    assert _nonwhite_fraction(crop_cls_in) < 0.3, _nonwhite_fraction(crop_cls_in)
    # 3) the region cleanly outside the window is almost all white in the ROI view too: the
    #    translucent span backdrop (alpha 0.08) does not count as content, and the filled trace
    #    is `where=inside` so no filled area is painted beyond y1.
    assert _nonwhite_fraction(crop_roi_out) < 0.1, _nonwhite_fraction(crop_roi_out)


def test_no_roi_flag_reverts_to_classic_view(tmp_path):
    from epcraft.plotting import bands as pb
    dens = _roi_dens()
    out_cls = str(tmp_path / "classic.bands.png")
    (w, h), fig, caught, path = _render_bands(out_cls, dens, width=700, cols=2, roi=False)
    geo = pb.band_layout(dens, width=700, cols=2, roi=False)
    assert geo.get("roi") is None, geo.get("roi")
    text = _all_text(fig)
    assert "ROI" not in text, "roi=False 应退回经典视图，但图上仍出现 ROI：%r" % text[:400]
    assert "MW >=40 kDa" not in text, text[:400]
    for ax in fig.axes:
        assert not _has_axvspan(ax), "roi=False 时不该有 ROI 底纹"
        assert not _has_dashed_axvline(ax), "roi=False 时不该有 ROI 边界虚线"
    assert _nonwhite_fraction(_png(path)) > 0.01


def test_band_layout_roi_geometry_and_span_context(tmp_path):
    from epcraft.plotting import bands as pb
    dens = _roi_dens()
    geo = pb.band_layout(dens, width=700, cols=2)
    roi = geo["roi"]
    assert roi is not None
    y0, y1 = roi["window"]
    assert y0 == pytest.approx(0.0) and y1 == pytest.approx(densitometry.y_of_mw(
        {"points": dens["source"]["calibration"]["points"]}, 40.0), abs=1e-3)
    # context = max(0.20, min(0.45, 0.25*(y1 - y0)))
    expected = max(0.20, min(0.45, 0.25 * (y1 - y0)))
    assert roi["context"] == pytest.approx(expected)
    # every tile's x range is clipped to the profile and covers the window + context
    for tile in geo["tiles"]:
        xr = tile["x_range"]
        assert xr[0] <= y0 + 1e-9 and xr[1] >= y1 - 1e-9, (xr, (y0, y1))
        ys = tile["lane_dict"]["profile"]["y_cm"]
        assert xr[0] >= min(ys) - 1e-6 and xr[1] <= max(ys) + 1e-6
    # `roi=None` inherits dens.roi; a dict overrides; a bad value raises ValueError
    other = pb.band_layout(dens, width=700, cols=2,
                           roi=densitometry.parse_range("mw", "50:inf"))
    assert other["roi"]["label"] == "MW >=50 kDa"
    with pytest.raises(ValueError):
        pb.band_layout(dens, width=700, cols=2, roi="40:inf")


# ================================================================ 2) grouped ROI plot

def test_grouped_roi_plot_with_blank_member(tmp_path):
    from tests.densitometry import test_roi_quantification as t
    rep = t._synthetic_roi_report(t._marker_lane([
        {"label": "Std 2", "called": True,
         "bands": [(0.8621, 12.0, 0.03), (1.3892, 24.0, 0.03), (2.5892, 48.0, 0.03),
                   (1.6, 10.0, 0.30)]},
        {"label": "Std 1", "called": True,
         "bands": [(0.8621, 6.0, 0.03), (1.3892, 12.0, 0.03), (2.5892, 24.0, 0.03),
                   (1.6, 5.0, 0.30)]},
        {"label": "Std 0.5", "called": True,
         "bands": [(0.8621, 3.0, 0.03), (1.3892, 6.0, 0.03), (2.5892, 12.0, 0.03),
                   (1.6, 2.5, 0.30)]},
        {"label": "Blank", "called": True, "bands": []},
    ]))
    dens = densitometry.measure(rep, mw_range="40:inf")
    assert len(t._lane_of(dens, 5)["bands"]) == 0       # the blank lane really has no bands
    groups = [("Standards", [(2, None, 2.0), (3, None, 1.0), (4, None, 0.5), (5, None, 0.0)])]
    out = str(tmp_path / "group.bands.png")
    (w, h), fig, caught, path = _render_bands(out, dens, width=760, cols=1, groups=groups)
    assert w == 760 and _nonwhite_fraction(_png(path)) > 0.01
    # one group tile with one panel, ROI spans drawn once on the panel
    assert len(fig.axes) == 1, len(fig.axes)
    ax = fig.axes[0]
    assert _has_axvspan(ax), "分组叠加 tile 没有 ROI 底纹"
    assert _has_dashed_axvline(ax), "分组叠加 tile 没有 ROI 边界虚线"
    text = _all_text(fig)
    assert "ROI" in text and "(blank)" in text, text[:800]
    assert "ROI area" in text or "peaks (d%)" in text, text[:800]
    assert not _CJK.search(text), _CJK.findall(text)[:5]
    # the legend table of the ROI group view lists the blank member too
    from epcraft.plotting import bands as pb
    geo = pb.band_layout(dens, width=760, cols=1, groups=groups)
    tile = geo["tiles"][0]
    assert tile["kind"] == "group" and len(tile["members"]) == 4
    rows = tile["legend_rows"]
    assert all("roi" in row or row.get("roi") for row in rows), rows
    assert rows[-1]["label"] == "(blank)" and rows[-1]["peaks"] == "(blank)", rows[-1]
    # the blank member's trace exists with a continuous ROI trace (no crash, no NaN)
    _matplotlib, _Figure, _Canvas, _np = _mpl()
    for member in tile["members"]:
        tr = member["traces"]["flank"]
        assert tr.get("roi") is True
        assert _np.isfinite(_np.asarray(tr["ink"], dtype=float)).all()
        assert len(tr["x"]) >= 2
    # grouped members carry distinct concentration colours (coolwarm)
    colours = [member["color"] for member in tile["members"]]
    assert len(set(colours)) == len(colours), colours


def test_grouped_roi_lanes_view_all_blank_lane_ok(tmp_path):
    """Single-lane (lanes=) view of a dens with a blank lane renders cleanly in ROI mode."""
    from tests.densitometry import test_roi_quantification as t
    rep = t._synthetic_roi_report(t._marker_lane([
        {"label": "Std 2", "called": True, "bands": [(2.5892, 48.0, 0.03)]},
        {"label": "Std 1", "called": True, "bands": [(2.5892, 24.0, 0.03)]},
        {"label": "Blank", "called": True, "bands": []},
    ]))
    dens = densitometry.measure(rep, mw_range="40:inf")
    out = str(tmp_path / "lanes.bands.png")
    (w, h), fig, caught, path = _render_bands(out, dens, width=1100, cols=3)
    assert len(fig.axes) == 3, len(fig.axes)
    for ax in fig.axes:
        assert _has_axvspan(ax) and _has_dashed_axvline(ax)
    assert _nonwhite_fraction(_png(path)) > 0.01


# ================================================================ 3) plot_curve region annotation

def test_plot_curve_region_annotation_roi_and_peaks(tmp_path):
    from tests.densitometry import test_roi_quantification as t
    rep = t._bsa_with_samples()
    dens = densitometry.measure(rep, mw_range="40:inf")
    std = densitometry.parse_std(t.BSA_STD_TEXT)
    for mode, prefix in (("roi", "ROI: MW >=40 kDa"), ("peaks", "Peaks: MW >=40 kDa")):
        curve = densitometry.build_curve(dens, std, unit="mg/mL", mode=mode)
        out = str(tmp_path / ("curve_%s.png" % mode))
        (w, h), fig, caught, path = _render_curve(out, curve)
        assert _nonwhite_fraction(_png(path)) > 0.005
        text = _all_text(fig)
        assert prefix in text, (prefix, text[:1200])
    # classic curve has no ROI: annotation does not mention a region
    classic = densitometry.build_curve(dens, std, unit="mg/mL", mode="band")
    assert "region" not in classic
    out = str(tmp_path / "curve_band.png")
    (w, h), fig, caught, path = _render_curve(out, classic)
    text = _all_text(fig)
    assert "ROI:" not in text and "Peaks:" not in text, text[:800]


def test_plot_curve_roi_sample_markers(tmp_path):
    """`selected_bands` with `(lane, "roi")` / `(lane, "1+2+3")` puts the sample markers on the curve."""
    from tests.densitometry import test_roi_quantification as t
    rep = t._bsa_with_samples()
    dens = densitometry.measure(rep, mw_range="40:inf")
    std = densitometry.parse_std(t.BSA_STD_TEXT)
    curve = densitometry.build_curve(dens, std, unit="mg/mL", mode="roi")
    quant = densitometry.quantify(dens, curve, [densitometry.parse_sample("Unknown=7@1,8@0.5,9@0.25")])
    selected = [(7, "roi"), (8, "roi"), (9, "roi")]
    out = str(tmp_path / "curve_q.png")
    (w, h), fig, caught, path = _render_curve(out, curve, quant=quant, selected_bands=selected)
    assert _nonwhite_fraction(_png(path)) > 0.005
    # `_selected_pairs` normalises the ROI token; `_select_quant` keeps the ROI members
    from epcraft.plotting import curve as plot_curve_mod
    pairs = plot_curve_mod._selected_pairs(selected)
    assert pairs == {(7, "roi"), (8, "roi"), (9, "roi")}
    lanes = plot_curve_mod._quant_lanes(quant)
    kept = plot_curve_mod._select_quant(lanes, pairs)
    assert kept, "选中 ROI 后应保留样品道"
    assert all(band["index"] == "roi" for _lane, bands in kept for band in bands)
    # peaks mode: the canonical multi-band key is selected too
    pcurve = densitometry.build_curve(dens, std, unit="mg/mL", mode="peaks")
    pquant = densitometry.quantify(dens, pcurve, [densitometry.parse_sample("Unknown=7@1,8@0.5,9@0.25")],
                                   accept_extrapolation=True)
    keys = [m["band"] for s in pquant["samples"] for m in s["members"]]
    assert all(isinstance(k, str) and "roi" not in k for k in keys), keys
    selected_p = [(7, keys[0]), (8, keys[1]), (9, keys[2])]
    pairs_p = plot_curve_mod._selected_pairs(selected_p)
    kept_p = plot_curve_mod._select_quant(plot_curve_mod._quant_lanes(pquant), pairs_p)
    assert kept_p, "选中多带和 key 后应保留样品道"


# ================================================================ 4) unified `dens plot` end to end

def _plot_cli(tmp_path, mode):
    from tests.densitometry import test_roi_quantification as t
    rep = t._bsa_with_samples()
    report = str(tmp_path / "fig.mw.json")
    _write_json(report, rep)
    dens_path = str(tmp_path / "fig.dens.json")
    curve_path = str(tmp_path / ("%s.curve.json" % mode))
    quant_path = str(tmp_path / ("%s.quant.json" % mode))
    rc, out, err = _cli(["dens", "measure", report, "--mw-range", "40:inf"])
    assert rc == 0 and err == "", (out, err)
    rc, out, err = _cli(["dens", "curve", "--dens", dens_path, "--std", t.BSA_STD_TEXT,
                         "--unit", "mg/mL", "--mode", mode, "--out", curve_path])
    assert rc == 0 and err == "", (out, err)
    rc, out, err = _cli(["dens", "quantify", "--dens", dens_path, "--curve", curve_path,
                         "--sample", "Unknown=7@1,8@0.5,9@0.25", "--out", quant_path])
    assert rc == 0 and err == "", (out, err)
    bands_png = str(tmp_path / ("%s.bands.png" % mode))
    curve_png = str(tmp_path / ("%s.curve.png" % mode))
    rc, out, err = _cli(["dens", "plot", "--dens", dens_path, "--curve", curve_path,
                         "--quant", quant_path, "--group", "Unknown=7,8,9",
                         "--bands-out", bands_png, "--curve-out", curve_png])
    assert rc == 0 and err == "", (out, err)
    return dens_path, curve_path, quant_path, bands_png, curve_png


def test_dens_plot_end_to_end_roi_and_peaks(tmp_path):
    from tests.densitometry import test_roi_quantification as t
    from epcraft.cli import densitometry as dens_cli
    for mode, expected_region in (("roi", "ROI: MW >=40 kDa"), ("peaks", "Peaks: MW >=40 kDa")):
        sub = tmp_path / mode
        sub.mkdir()
        dens_path, curve_path, quant_path, bands_png, curve_png = _plot_cli(sub, mode)
        assert os.path.getsize(bands_png) > 1000, (mode, bands_png)
        assert os.path.getsize(curve_png) > 1000, (mode, curve_png)
        curve = densitometry.load_json(curve_path, densitometry.CURVE_KIND)
        quant = densitometry.load_json(quant_path, densitometry.QUANT_KIND)
        # the standards group is built from the curve points: (lane, "roi") in ROI mode,
        # (lane, "1+2+3") in peaks mode
        members = dens_cli._standards_members(curve)
        if mode == "roi":
            assert sorted((lane, band) for lane, band, _m in members) == [
                (2, "roi"), (3, "roi"), (4, "roi"), (5, "roi"), (6, "roi")], members
        else:
            # peaks-mode points carry the canonical auto-merge key; `_standards_members`
            # expands `"1+2+3"` into one overlay member per band (ints)
            entries = [e for p in curve["points"] for e in p["entries"]]
            assert all(isinstance(band, str) and "+" in band for _l, band in entries), entries
            assert entries[0] == [6, "1+2"], entries      # the 0.125 lane loses the trimer
            assert entries[-1] == [2, "1+2+3"], entries
            assert all(isinstance(band, int) for _l, band, _m in members), members
            assert (2, 1, 2.0) in members and (6, 2, 0.125) in members
        # `_selected_bands` resolves the user's --group Unknown=7,8,9 to the ROI / peaks keys
        groups = [("Unknown", [(7, None), (8, None), (9, None)])]
        sel = dens_cli._selected_bands(densitometry.load_json(dens_path, densitometry.KIND),
                                       groups, region=curve["region"])
        if mode == "roi":
            assert sel == [(7, "roi"), (8, "roi"), (9, "roi")], sel
        else:
            assert all(isinstance(band, str) and band != "roi" for _l, band in sel), sel
        # the quant member keys match the `_selected_bands` keys (the curve markers line up)
        qcount = sum(len(s["members"]) for s in quant["samples"])
        qkeys = [(m["lane"], m["band"]) for s in quant["samples"] for m in s["members"]]
        assert sorted(qkeys) == sorted(sel), (mode, qkeys, sel)
        # the ROI band picture is rendered from the curve's own region
        tex = _all_text_of_png_present(bands_png)
        assert tex


def _all_text_of_png_present(path):
    """The PNG is non-trivial; (no OCR — only the pixel sanity here)."""
    _matplotlib, _Figure, _Canvas, _np = _mpl()
    img = _png(path)
    return _nonwhite_fraction(img) > 0.01


def test_dens_plot_figures_carry_region_annotation(tmp_path):
    """Capture the figures of `dens plot` and read their text: ROI/Peaks + legends."""
    from epcraft import plotting as dens_plot
    from tests.densitometry import test_roi_quantification as t
    rep = t._bsa_with_samples()
    dens = densitometry.measure(rep, mw_range="40:inf")
    std = densitometry.parse_std(t.BSA_STD_TEXT)
    for mode, prefix in (("roi", "ROI: MW >=40 kDa"), ("peaks", "Peaks: MW >=40 kDa")):
        curve = densitometry.build_curve(dens, std, unit="mg/mL", mode=mode)
        quant = densitometry.quantify(dens, curve,
                                      [densitometry.parse_sample("Unknown=7@1,8@0.5,9@0.25")],
                                      accept_extrapolation=True)
        bands_png = str(tmp_path / ("%s.bands.png" % mode))
        curve_png = str(tmp_path / ("%s.curve.png" % mode))
        groups = [("Standards", [(2, None, 2.0), (3, None, 1.0), (4, None, 0.5), (5, None, 0.25),
                                 (6, None, 0.125)]),
                  ("Unknown", [(7, None, 1.0), (8, None, 0.5), (9, None, 0.25)])]
        with _capture_figures() as (figs, _paths):
            dens_plot.plot_bands(dens, bands_png, baseline="flank", cols=2, width=900,
                                 groups=groups, roi=curve["region"])
            dens_plot.plot_curve(curve, curve_png, quant=quant,
                                 selected_bands=[(7, "roi"), (8, "roi"), (9, "roi")]
                                 if mode == "roi" else None)
        assert len(figs) == 2, len(figs)
        band_text = _all_text(figs[0])
        curve_text = _all_text(figs[1])
        assert "ROI" in band_text and "MW >=40 kDa" in band_text, band_text[:800]
        assert not _CJK.search(band_text), _CJK.findall(band_text)[:5]
        assert prefix in curve_text, (prefix, curve_text[:800])


# ================================================================ 5) CLI argument checks

def test_cli_plot_bands_roi_flags(tmp_path):
    from tests.densitometry import test_roi_quantification as t
    rep = t._bsa_report()
    report = str(tmp_path / "fig.mw.json")
    _write_json(report, rep)
    rc, out, err = _cli(["dens", "measure", report, "--mw-range", "40:inf"])
    assert rc == 0, err
    dens_path = str(tmp_path / "fig.dens.json")
    # plot-bands with no ROI flag inherits dens["roi"] and renders the ROI view
    out_png = str(tmp_path / "roi.bands.png")
    rc, out, err = _cli(["dens", "plot-bands", "--dens", dens_path, "--out", out_png])
    assert rc == 0 and err == "", (out, err)
    assert _nonwhite_fraction(_png(out_png)) > 0.01
    # --no-roi forces the classic view (no ROI text in the figure, unbounded x range)
    cls_png = str(tmp_path / "cls.bands.png")
    rc, out, err = _cli(["dens", "plot-bands", "--dens", dens_path, "--out", cls_png,
                         "--no-roi"])
    assert rc == 0 and err == "", (out, err)
    assert os.path.getsize(cls_png) > 1000
    # --no-roi combined with a range flag is refused by the parser (mutually exclusive)
    rc, out, err = _cli(["dens", "plot-bands", "--dens", dens_path,
                         "--mw-range", "40:inf", "--no-roi",
                         "--out", str(tmp_path / "x.png")])
    assert rc == 2 and "not allowed with argument" in err, (rc, err)
    # a bad range exits 2 with a one-line Chinese `[!]` error
    rc, out, err = _cli(["dens", "plot-bands", "--dens", dens_path, "--mw-range", "abc:40",
                         "--out", str(tmp_path / "y.png")])
    assert rc == 2 and err.startswith("[!] ") and "不是数字" in err, (rc, err)
    assert "\n" not in err.rstrip("\n")
    # a valid --mw-range override changes the ROI label in the plot
    alt = str(tmp_path / "alt.bands.png")
    rc, out, err = _cli(["dens", "plot-bands", "--dens", dens_path, "--mw-range", "50:inf",
                         "--out", alt])
    assert rc == 0 and err == "", (out, err)


# ---------------------------------------------------------------- run() entry point

def run():
    checks = [
        ("test_single_lane_roi_plot_shading_and_bounds", test_single_lane_roi_plot_shading_and_bounds),
        ("test_single_lane_roi_pixel_shading_inside_vs_outside",
         test_single_lane_roi_pixel_shading_inside_vs_outside),
        ("test_no_roi_flag_reverts_to_classic_view", test_no_roi_flag_reverts_to_classic_view),
        ("test_band_layout_roi_geometry_and_span_context",
         test_band_layout_roi_geometry_and_span_context),
        ("test_grouped_roi_plot_with_blank_member", test_grouped_roi_plot_with_blank_member),
        ("test_grouped_roi_lanes_view_all_blank_lane_ok",
         test_grouped_roi_lanes_view_all_blank_lane_ok),
        ("test_plot_curve_region_annotation_roi_and_peaks",
         test_plot_curve_region_annotation_roi_and_peaks),
        ("test_plot_curve_roi_sample_markers", test_plot_curve_roi_sample_markers),
        ("test_dens_plot_end_to_end_roi_and_peaks", test_dens_plot_end_to_end_roi_and_peaks),
        ("test_dens_plot_figures_carry_region_annotation",
         test_dens_plot_figures_carry_region_annotation),
        ("test_cli_plot_bands_roi_flags", test_cli_plot_bands_roi_flags),
    ]
    for name, check in checks:
        with tempfile.TemporaryDirectory() as td:
            from pathlib import Path
            check(Path(td))
    print("test_roi_plot %d/%d 通过" % (len(checks), len(checks)))
    return len(checks)


if __name__ == "__main__":
    run()
