"""
test_multiband_sum — acceptance suite for the `LANE:B1+B2` multi-band sum grammar (ep-adl.3).

Covers, end to end:
  * `parse_std` / `parse_sample` grammar: `3:2+3=4`, `7:1+2+3@1`, canonical normalisation
    (`3:3+2` → `'2+3'`), and every malformed selector (empty part, non-integer, `<= 0`, `*`
    mixed with `+`, duplicate index, `*` in `--sample`).
  * `build_curve`: a summed standard point's area is the EXACT sum of its bands' `area_flank`,
    the linear fit / r² / residuals / replicate collapsing / `format_curve` still work, a
    missing band index is refused, and `points[].entries` carries `[lane, "2+3"]`.
  * `quantify`: a summed sample member is quantified through the curve on its summed area
    (`equiv` / `equiv_sd` / `conc` / `conc_sd`), stored as `band: "2+3"` with `mw_kda: None`,
    and both formatters render `'1+2'` cleanly.
  * the CLI helpers `_parse_plot_group`, `_expand_plot_members`, `_standards_members`,
    `_selected_bands`, and `plotting.curve._selected_pairs` / `_select_quant` with the
    canonical string key; `dens plot` renders both PNGs; `plot_curve(selected_bands=...)`
    draws the summed sample markers.
  * backward compatibility: `LANE`, `LANE:B`, `LANE:*` are unchanged (single band stays `int`).
"""

import io
import os
import tempfile
from contextlib import redirect_stderr, redirect_stdout

os.environ.setdefault("MPLBACKEND", "Agg")

from epcraft import cli as gel_photo
from epcraft import densitometry, plotting
from epcraft.cli import densitometry as dens_cli
from epcraft.plotting import curve as plot_curve_mod
from tests.densitometry import test_densitometry


# ---------------------------------------------------------------- fixtures

def _bands(areas, mw=45.0, mw_step=10.0):
    """`bands` for one synthetic lane: the i-th band sits lower and carries `areas[i]`."""
    out = []
    for i, area in enumerate(areas, 1):
        out.append({"y_cm": 1.0 + 0.9 * i, "prominence": 20.0 - 2.0 * i, "snr": 4.0,
                    "width_cm": 0.12, "mw_kda": mw - mw_step * i, "extrapolated": False,
                    "manual": False, "strongest": i == 1})
    return out


def _curve_dens():
    """A curve-only dens: lanes 1-4 are standards with 3 bands, 5-6 are summed samples.

    The multi-band sums of the standards are exactly 10 / 20 / 40 / 80, so mass = 0.025·area.
    """
    lanes = []
    for no, areas in ((1, (10.0, 4.0, 6.0)), (2, (20.0, 8.0, 12.0)),
                      (3, (40.0, 16.0, 24.0)), (4, (80.0, 32.0, 48.0)),
                      (5, (12.0, 8.0)), (6, (25.0, 15.0))):
        lane = {"lane": no, "label": "L%d" % no,
                "bands": [{"index": i, "y_cm": b["y_cm"], "mw_kda": b["mw_kda"],
                           "area_flank": area, "strongest": b["strongest"],
                           "window_flank": [b["y_cm"] - 0.3, b["y_cm"] + 0.3]}
                          for i, (b, area) in enumerate(zip(_bands(areas), areas), 1)]}
        lanes.append(lane)
    return {"kind": densitometry.KIND, "version": densitometry.VERSION,
            "y_cm": [0.0, 1.0, 2.0, 3.0, 4.0, 5.0], "lanes": lanes}


_CURVE_STD = "1:2+3=0.25,2:2+3=0.5,3:2+3=1.0,4:2+3=2.0"


def _curve(dens):
    return densitometry.build_curve(dens, densitometry.parse_std(_CURVE_STD), unit="mg/mL")


def _measured_dens():
    """A real synthetic report through `measure` so `dens plot` has lane profiles to draw."""
    specs = [
        {"label": "Std 0.25", "bands": [(1.2, 30, .05), (2.2, 18, .05), (3.2, 10, .05)]},
        {"label": "Std 0.5", "bands": [(1.2, 28, .05), (2.2, 16, .05), (3.2, 9, .05)]},
        {"label": "Std 1.0", "bands": [(1.2, 26, .05), (2.2, 14, .05), (3.2, 8, .05)]},
        {"label": "Std 2.0", "bands": [(1.2, 24, .05), (2.2, 12, .05), (3.2, 7, .05)]},
        {"label": "SampleA", "bands": [(1.6, 20, .05), (2.8, 12, .05)]},
        {"label": "SampleB", "bands": [(1.6, 22, .05), (2.8, 14, .05)]},
    ]
    dens = densitometry.measure(test_densitometry._synthetic_report(lanes=specs))
    areas = {1: (10.0, 4.0, 6.0), 2: (20.0, 8.0, 12.0), 3: (40.0, 16.0, 24.0),
             4: (80.0, 32.0, 48.0), 5: (12.0, 8.0), 6: (25.0, 15.0)}
    for lane in dens["lanes"]:
        wanted = areas.get(int(lane["lane"]))
        if wanted is None:
            continue
        for band, area in zip(lane["bands"], wanted):
            band["area_flank"] = area
    return dens


def _raises(fn, needle):
    try:
        fn()
    except (RuntimeError, ValueError) as exc:
        text = str(exc)
        assert needle in text, "expected %r in %r" % (needle, text)
        return text
    raise AssertionError("expected an error containing %r, got none" % (needle,))


def _run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            rc = gel_photo.main(argv)
        except SystemExit as exc:
            rc = exc.code
    return rc, out.getvalue(), err.getvalue()


# ---------------------------------------------------------------- grammar: --std

def test_parse_std_multiband_sum():
    assert densitometry.parse_std("3:2+3=4") == [(3, "2+3", 4.0)]
    assert densitometry.parse_std("3:1+2+3=10") == [(3, "1+2+3", 10.0)]
    # canonical: a sorted join makes `3+2` and `2+3` the same stored spec
    assert densitometry.parse_std("3:3+2=4") == [(3, "2+3", 4.0)]
    assert densitometry.parse_std("3:2+3=4,4:1=2") == [(3, "2+3", 4.0), (4, 1, 2.0)]
    # a single band stays an int (all existing JSON schemas / tests unchanged)
    assert densitometry.parse_std("3:2=4") == [(3, 2, 4.0)]


def test_parse_std_multiband_rejections():
    cases = [
        ("3:1+=4", "正整数"),
        ("3:+2=4", "正整数"),
        ("3:1++2=4", "正整数"),
        ("3:a+2=4", "正整数"),
        ("3:0+1=4", "≥ 1"),
        ("3:*+1=4", "不能和 + 混用"),
        ("3:1+*=4", "不能和 + 混用"),
        ("3:2+2=4", "不能重复"),
    ]
    for text, needle in cases:
        _raises(lambda text=text: densitometry.parse_std(text), needle)


def test_parse_std_backward_compatible():
    assert densitometry.parse_std("2=20,3:2=10,4:*=5") == [
        (2, None, 20.0), (3, 2, 10.0), (4, "*", 5.0)]
    assert densitometry.parse_std("5=0") == [(5, None, 0.0)]


# ---------------------------------------------------------------- --std area / curve

def test_build_curve_multiband_sum():
    dens = _curve_dens()
    curve = _curve(dens)

    by_lane = {int(lane["lane"]): lane for lane in dens["lanes"]}
    for point in curve["points"]:
        lane_no = point["entries"][0][0]
        band = point["entries"][0][1]
        expected = sum(band_dict["area_flank"] for band_dict in by_lane[lane_no]["bands"]
                       if str(band_dict["index"]) in band.split("+"))
        assert point["volume"] == expected, "volume %r != summed area %r" % (point["volume"], expected)
        assert point["entries"] == [[lane_no, band]]
        assert isinstance(band, str) and "+" in band

    params = curve["fit_params"]
    assert params["r2"] > 0.999999
    assert abs(params["slope"] - 0.025) < 1e-9 and abs(params["intercept"]) < 1e-9
    for residual in curve["residuals"]:
        assert abs(residual["rel_pct"]) < 1e-6
    assert curve["range"] == {"volume_min": 10.0, "volume_max": 80.0,
                             "mass_min": 0.25, "mass_max": 2.0}

    text = densitometry.format_curve(curve)
    assert "r²" in text and "2" in text and "0.25" in text
    assert "Traceback" not in text and "None" not in text


def test_build_curve_multiband_replicate_collapse():
    dens = _curve_dens()
    std = densitometry.parse_std("1:2+3=0.5,2:2+3=0.5,3:2+3=1.0")
    curve = densitometry.build_curve(dens, std, unit="mg/mL")
    assert len(curve["points"]) == 2
    point = curve["points"][0]
    assert point["n"] == 2 and point["lanes"] == [1, 2]
    assert point["entries"] == [[1, "2+3"], [2, "2+3"]]
    assert point["volume"] == 15.0          # mean of the two summed areas (10 and 20)


def test_build_curve_multiband_missing_band():
    dens = _curve_dens()
    std = densitometry.parse_std("5:1+3=0.5,1:2+3=0.25,3:2+3=1.0")
    text = _raises(lambda: densitometry.build_curve(dens, std), "只有 2 个带")
    assert "第 3 个" in text


def test_build_curve_multiband_with_blank_standard():
    """A multi-band standard provides the blank lane's window; the mass-0 point still anchors."""
    specs = [
        {"label": "Std 0.25", "bands": [(1.2, 30, .05), (2.2, 18, .05)]},
        {"label": "Std 0.5", "bands": [(1.2, 28, .05), (2.2, 16, .05)]},
        {"label": "Std 1.0", "bands": [(1.2, 26, .05), (2.2, 14, .05)]},
        {"label": "Std 2.0", "bands": [(1.2, 24, .05), (2.2, 12, .05)]},
        {"label": "Blank", "bands": []},
    ]
    dens = densitometry.measure(test_densitometry._synthetic_report(lanes=specs))
    for lane, areas in ((1, (10.0, 4.0)), (2, (20.0, 8.0)),
                        (3, (40.0, 16.0)), (4, (80.0, 32.0))):
        for band, area in zip(dens["lanes"][lane - 1]["bands"], areas):
            band["area_flank"] = area
    std = densitometry.parse_std("1:1+2=0.25,2:1+2=0.5,3:1+2=1.0,4:1+2=2.0,5=0")
    curve = densitometry.build_curve(dens, std, unit="mg/mL")
    assert len(curve["points"]) == 5
    blank = curve["points"][0]
    assert blank["mass"] == 0.0 and blank["entries"] == [[5, None]]
    assert blank["used"] is True and blank["volume"] >= 0.0
    assert curve["fit_params"]["r2"] > 0.99
    assert "None" not in densitometry.format_curve(curve)


def test_build_curve_multiband_list_spec():
    dens = _curve_dens()
    curve = densitometry.build_curve(dens, [(1, [2, 3], 0.25), (2, ("2", "3"), 0.5),
                                            (3, "2+3", 1.0), (4, "2+3", 2.0)])
    assert [point["volume"] for point in curve["points"]] == [10.0, 20.0, 40.0, 80.0]


# ---------------------------------------------------------------- grammar: --sample

def test_parse_sample_multiband_sum():
    sample = densitometry.parse_sample("SampleA=7:1+2@1,8:1+2@0.5")
    assert sample["name"] == "SampleA"
    assert sample["members"] == [
        {"lane": 7, "band": "1+2", "ratio": 1.0},
        {"lane": 8, "band": "1+2", "ratio": 0.5},
    ]
    assert densitometry.parse_sample("A=7:3+2@1")["members"][0]["band"] == "2+3"
    assert densitometry.parse_sample("A=7:1+2+3")["members"][0]["band"] == "1+2+3"
    # single band and plain lane unchanged
    assert densitometry.parse_sample("A=7:2@1")["members"][0]["band"] == 2
    assert densitometry.parse_sample("A=7,8")["members"][0]["band"] is None


def test_parse_sample_multiband_rejections():
    cases = [
        ("A=7:1+@1", "正整数"),
        ("A=7:+1@1", "正整数"),
        ("A=7:1++2@1", "正整数"),
        ("A=7:0+1@1", "≥ 1"),
        ("A=7:1+1@1", "不能重复"),
        ("A=7:*+1@1", "不能和 + 混用"),
        ("A=7:*@1", "不支持 *"),
    ]
    for text, needle in cases:
        _raises(lambda text=text: densitometry.parse_sample(text), needle)


# ---------------------------------------------------------------- quantify

def test_quantify_multiband_sum():
    dens = _curve_dens()
    curve = _curve(dens)
    samples = [densitometry.parse_sample("SampleA=5:1+2@1,6:1+2@2")]
    quant = densitometry.quantify(dens, curve, samples, load_cv=5.0)

    series = quant["samples"][0]
    assert [member["band"] for member in series["members"]] == ["1+2", "1+2"]
    assert [member["area"] for member in series["members"]] == [20.0, 40.0]
    assert all(member["mw_kda"] is None for member in series["members"])
    assert all(member["conc"] is not None and abs(member["conc"] - 0.5) < 1e-9
               for member in series["members"])

    est = series["est"]
    assert est["method"] == "ratio", est
    assert est["n"] == 2 and est["n_used"] == 2
    assert abs(est["conc"] - 0.5) < 1e-9
    assert est["extrapolated"] is False

    text = densitometry.format_quant(quant, curve)
    assert "泳道 5.1+2" in text and "泳道 6.1+2" in text
    assert "None" not in text and "%d" not in text
    report = densitometry.format_quant_report(quant, curve)
    assert "1+2" in report and "None" not in report


def test_quantify_multiband_missing_band():
    dens = _curve_dens()
    curve = _curve(dens)
    samples = [densitometry.parse_sample("A=5:1+3@1")]
    text = _raises(lambda: densitometry.quantify(dens, curve, samples), "没有第 3 号带")
    bad = [{"name": "A", "members": [{"lane": 5, "band": "1+x", "ratio": 1.0}]}]
    _raises(lambda: densitometry.quantify(dens, curve, bad), "正整数")


# ---------------------------------------------------------------- plot helpers

def test_parse_plot_group_multiband():
    assert dens_cli._parse_plot_group("Std=3:2+3@4") == ("Std", [(3, "2+3", 4.0)])
    assert dens_cli._parse_plot_group("Std=3:3+2@4") == ("Std", [(3, "2+3", 4.0)])
    assert dens_cli._parse_plot_group("Std=3:2+3") == ("Std", [(3, "2+3")])
    assert dens_cli._parse_plot_group("Std=3:2@4,4:1+2@4") == (
        "Std", [(3, 2, 4.0), (4, "1+2", 4.0)])
    assert dens_cli._expand_plot_members([(3, "2+3", 4.0)]) == [(3, 2, 4.0), (3, 3, 4.0)]
    assert dens_cli._expand_plot_members([(3, 2, 4.0)]) == [(3, 2, 4.0)]

    _raises(lambda: dens_cli._parse_plot_group("Std=3:2+2@4"), "不能重复")


def test_standards_members_multiband():
    dens = _curve_dens()
    curve = _curve(dens)
    members = dens_cli._standards_members(curve)
    assert len(members) == 8, members            # 4 points × 2 bands
    assert (1, 2, 0.25) in members and (1, 3, 0.25) in members
    assert (4, 2, 2.0) in members and (4, 3, 2.0) in members
    assert len(set((lane, band) for lane, band, _mass in members)) == len(members)


def test_selected_bands_multiband():
    dens = _curve_dens()
    groups = [("Std", [(3, "2+3", 4.0)])]
    assert dens_cli._selected_bands(dens, groups) == [(3, "2+3")]
    # a single band keeps its int key; an omitted band resolves to the largest area's band
    lane1 = dens["lanes"][0]
    strongest = max(lane1["bands"], key=lambda band: band["area_flank"])
    assert dens_cli._selected_bands(dens, [("S", [(1, 2, 1.0)])]) == [(1, 2)]
    assert dens_cli._selected_bands(dens, [("S", [(1, None, 1.0)])]) == [
        (1, strongest["index"])]


# ---------------------------------------------------------------- plotting

def test_plot_curve_selected_bands_string_key():
    dens = _curve_dens()
    curve = _curve(dens)
    quant = densitometry.quantify(dens, curve, [densitometry.parse_sample("A=5:1+2@1")])

    pairs = plot_curve_mod._selected_pairs([(5, "1+2"), (6, "2+3")])
    assert pairs == {(5, "1+2"), (6, "2+3")}
    assert plot_curve_mod._selected_pairs([(5, 2)]) == {(5, 2)}

    lanes = plot_curve_mod._quant_lanes(quant)
    kept = plot_curve_mod._select_quant(lanes, pairs)
    assert kept and [band["index"] for _lane, bands in kept for band in bands] == ["1+2"]

    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "curve.png")
        width, height = plotting.plot_curve(curve, out, quant=quant, selected_bands=[(5, "1+2")])
        assert os.path.getsize(out) > 0 and width > 0 and height > 0


# ---------------------------------------------------------------- CLI end to end

def test_cli_end_to_end_multiband():
    dens = _measured_dens()
    with tempfile.TemporaryDirectory() as tmp:
        dens_path = os.path.join(tmp, "fig.dens.json")
        curve_path = os.path.join(tmp, "fig.curve.json")
        quant_path = os.path.join(tmp, "fig.quant.json")
        bands_png = os.path.join(tmp, "fig.bands.png")
        curve_png = os.path.join(tmp, "fig.curve.png")
        densitometry.write_json(dens, dens_path)

        rc, out, err = _run_cli(["dens", "curve", "--dens", dens_path,
                                 "--std", _CURVE_STD, "--out", curve_path, "--unit", "mg/mL"])
        assert rc == 0, (out, err)
        assert os.path.getsize(curve_path) > 0
        curve = densitometry.load_json(curve_path, densitometry.CURVE_KIND)
        assert curve["points"][0]["entries"] == [[1, "2+3"]]
        assert curve["fit_params"]["r2"] > 0.999999

        rc, out, err = _run_cli(["dens", "quantify", "--dens", dens_path, "--curve", curve_path,
                                 "--sample", "SampleA=5:1+2@1,6:1+2@2",
                                 "--out", quant_path])
        assert rc == 0, (out, err)
        quant = densitometry.load_json(quant_path, densitometry.QUANT_KIND)
        assert quant["samples"][0]["members"][0]["band"] == "1+2"
        assert abs(quant["samples"][0]["est"]["conc"] - 0.5) < 1e-9

        rc, out, err = _run_cli(["dens", "plot", "--dens", dens_path, "--curve", curve_path,
                                 "--quant", quant_path, "--group", "Std=3:2+3@4",
                                 "--bands-out", bands_png, "--curve-out", curve_png])
        assert rc == 0, (out, err)
        assert os.path.getsize(bands_png) > 1000
        assert os.path.getsize(curve_png) > 1000


def test_backward_compatible_plot_helpers():
    dens = _curve_dens()
    # `:*` / omitted band still expand to the lane's strongest band in the Standards overlay
    curve = densitometry.build_curve(dens, densitometry.parse_std("1=0.25,2=0.5,3=1.0,4=2.0"))
    members = dens_cli._standards_members(curve)
    assert members and all(band is None for _lane, band, _mass in members)


if __name__ == "__main__":
    import sys
    failures = 0
    for name, value in sorted(globals().items()):
        if name.startswith("test_") and callable(value):
            try:
                value()
            except Exception as exc:            # noqa: BLE001 — a standalone runner
                failures += 1
                print("FAIL %s: %s" % (name, exc))
            else:
                print("ok   %s" % name)
    sys.exit(1 if failures else 0)
