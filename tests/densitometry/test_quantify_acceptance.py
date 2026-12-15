"""
test_quantify_acceptance — acceptance suite for ep-srz series concentration quantification.

Covers:
  * Parsers: `parse_sample` (`NAME=LANE[:BAND][@RATIO],...`, mixed-ratio & duplicate-lane refusals),
    `parse_sample_band` (`LO,HI` kDa window), `parse_drop_sample`.
  * Direct concentration math: `conc_i = C_equiv_i / ratio_i`, `conc_sd_i = equiv_sd_i / ratio_i`.
  * Series merge modes:
      - `single` (n_used == 1): point estimate only (`conc_sd = None`, `sem = None`), plus `common_pct`.
      - `mean`   (n_used >= 2, same ratio): normalized inverse-variance weighted mean, SD, SEM.
      - `ratio`  (n_used >= 2, >= 2 distinct ratios): through-origin WLS slope + `k >= 3` intercept
        linearity check, with fallback to `mean` when intercept is significantly non-zero.
  * Refusals & guards: out-of-range / non-positive active members withhold merge until `--drop-sample`,
    standard lanes cannot be declared as samples, unknown `--drop-sample` refused, missing scatter
    stats emit `NO_SCATTER_NOTE`, `--load-cv` folds into `common_pct` in quadrature.
  * Output formatters & CLI: `format_quant`, `format_quant_report` (`ep-craft-densitometry-report`),
    `epcraft dens quantify` (`--sample`, `--sample-band`, `--drop-sample`, `--load-cv`, `--report`),
    and `plotting.plot_curve` compatibility with `quant["samples"]`.
"""

import io
import json
import math
import os
import tempfile
from contextlib import redirect_stderr, redirect_stdout

from epcraft import cli as gel_photo
from epcraft import densitometry, plotting


def _band(index, y_cm, mw_kda, area_flank, *, strongest=True):
    return {
        "index": index,
        "y_cm": y_cm,
        "mw_kda": mw_kda,
        "area_flank": area_flank,
        "strongest": strongest,
    }


def _dens():
    """Synthetic dens.json: lanes 1-4 are standards, 5-15 are samples."""
    return {
        "kind": densitometry.KIND,
        "version": densitometry.VERSION,
        "y_cm": [0.0, 1.0, 2.0, 3.0],
        "lanes": [
            # Standards: 0.25, 0.50, 1.00, 2.00 mg/mL -> areas ~10, 20, 40, 80 (C ~ 0.025 * area)
            {"lane": 1, "label": "S1", "bands": [_band(1, 1.5, 66.0, 10.2)]},
            {"lane": 2, "label": "S2", "bands": [_band(1, 1.5, 66.0, 19.8)]},
            {"lane": 3, "label": "S3", "bands": [_band(1, 1.5, 66.0, 40.3)]},
            {"lane": 4, "label": "S4", "bands": [_band(1, 1.5, 66.0, 79.7)]},
            # Single sample (lane 5)
            {"lane": 5, "label": "Single", "bands": [_band(1, 1.5, 66.0, 30.0)]},
            # Replicate pair (lanes 6, 7, default ratio=1)
            {"lane": 6, "label": "RepA1", "bands": [_band(1, 1.5, 66.0, 38.0)]},
            {"lane": 7, "label": "RepA2", "bands": [_band(1, 1.5, 66.0, 42.0)]},
            # Linear dilution series (lanes 8, 9, 10 at ratios 1, 2, 3 -> equiv ~ 0.6, 1.2, 1.8 -> conc ~ 0.6)
            {"lane": 8, "label": "Dil1", "bands": [_band(1, 1.5, 66.0, 24.0)]},
            {"lane": 9, "label": "Dil2", "bands": [_band(1, 1.5, 66.0, 48.0)]},
            {"lane": 10, "label": "Dil3", "bands": [_band(1, 1.5, 66.0, 72.0)]},
            # Multi-band lane (lane 11): band 1 at 120 kDa, band 2 at 66.5 kDa
            {"lane": 11, "label": "Multi", "bands": [
                _band(1, 0.8, 120.0, 50.0, strongest=True),
                _band(2, 1.5, 66.5, 32.0, strongest=False),
            ]},
            # Out-of-range lane (lane 12: area 120 > vmax 79.7)
            {"lane": 12, "label": "OOR", "bands": [_band(1, 1.5, 66.0, 120.0)]},
            # Non-linear dilution series (lanes 13, 14, 15 at ratios 1, 2, 4 -> equiv ~ 0.6, 0.8, 1.0 -> big intercept)
            {"lane": 13, "label": "NL1", "bands": [_band(1, 1.5, 66.0, 24.0)]},
            {"lane": 14, "label": "NL2", "bands": [_band(1, 1.5, 66.0, 32.0)]},
            {"lane": 15, "label": "NL4", "bands": [_band(1, 1.5, 66.0, 40.0)]},
            # Low out-of-range lane (lane 16: area 5.0 < vmin 10.2)
            {"lane": 16, "label": "LowOOR", "bands": [_band(1, 1.5, 66.0, 5.0)]},
        ],
    }


def _curve(dens, *, fit="linear"):
    std = densitometry.parse_std("1=0.25,2=0.5,3=1.0,4=2.0")
    return densitometry.build_curve(dens, std, unit="mg/mL", baseline="flank", fit=fit)


def _assert_raises_msg(fn, needle, desc):
    try:
        fn()
    except (RuntimeError, ValueError) as exc:
        if needle and needle not in str(exc):
            raise AssertionError("%s: expected %r in %r" % (desc, needle, str(exc)))
        return
    raise AssertionError("%s: expected error containing %r, got no error" % (desc, needle))


def _run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            rc = gel_photo.main(argv)
        except SystemExit as exc:
            rc = exc.code
    return rc, out.getvalue(), err.getvalue()


def check_parsers():
    s = densitometry.parse_sample("SampleA=8:2@1, 9:2@2, 10:2@3")
    assert s["name"] == "SampleA"
    assert s["members"] == [
        {"lane": 8, "band": 2, "ratio": 1.0},
        {"lane": 9, "band": 2, "ratio": 2.0},
        {"lane": 10, "band": 2, "ratio": 3.0},
    ]

    s2 = densitometry.parse_sample("Rep=6,7")
    assert s2["members"] == [
        {"lane": 6, "band": None, "ratio": 1.0},
        {"lane": 7, "band": None, "ratio": 1.0},
    ]

    _assert_raises_msg(lambda: densitometry.parse_sample("bad"), "=", "missing =")
    _assert_raises_msg(lambda: densitometry.parse_sample("=6,7"), "缺少样品名", "empty name")
    _assert_raises_msg(lambda: densitometry.parse_sample("A="), "没有成员泳道", "empty body")
    _assert_raises_msg(lambda: densitometry.parse_sample("A=6,6"), "出现了两次", "dup lane")
    _assert_raises_msg(lambda: densitometry.parse_sample("A=6@1,7"), "混用", "mixed ratio")
    _assert_raises_msg(lambda: densitometry.parse_sample("A=6@0"), "正有限数", "zero ratio")
    _assert_raises_msg(lambda: densitometry.parse_sample("A=6@-2"), "正有限数", "neg ratio")

    assert densitometry.parse_sample_band("55,80") == (55.0, 80.0)
    assert densitometry.parse_sample_band(None) is None
    _assert_raises_msg(lambda: densitometry.parse_sample_band("80,55"), "范围无效", "inverted band")
    _assert_raises_msg(lambda: densitometry.parse_sample_band("0,55"), "范围无效", "zero lo")

    assert densitometry.parse_drop_sample(["12", "13, 14"]) == {12, 13, 14}
    _assert_raises_msg(lambda: densitometry.parse_drop_sample(["0"]), "正整数", "zero drop")
    return 1


def check_single_and_mean_and_ratio():
    dens = _dens()
    curve = _curve(dens)
    samples = [
        densitometry.parse_sample("Single=5"),
        densitometry.parse_sample("Rep=6,7"),
        densitometry.parse_sample("Dil=8@1,9@2,10@3"),
    ]
    q = densitometry.quantify(dens, curve, samples, load_cv=5.0)
    assert q["kind"] == densitometry.QUANT_KIND
    assert q["unit"] == "mg/mL"
    assert q["load_cv_pct"] == 5.0

    by_name = {s["name"]: s for s in q["samples"]}

    # 1. Single lane: no ± (conc_sd/sem are None), common_pct present
    s_est = by_name["Single"]["est"]
    assert s_est["method"] == "single"
    assert s_est["conc_sd"] is None and s_est["sem"] is None
    assert s_est["conc"] is not None and 0.70 < s_est["conc"] < 0.80
    assert s_est["common_pct"] is not None and s_est["common_pct"] >= 5.0

    # 2. Replicate pair: method == "mean", conc ~ 1.0, sem > 0
    r_est = by_name["Rep"]["est"]
    assert r_est["method"] == "mean"
    assert r_est["n"] == 2 and r_est["n_used"] == 2
    assert 0.95 < r_est["conc"] < 1.05
    assert r_est["sem"] > 0 and r_est["conc_sd"] == r_est["sem"]
    assert r_est["ratio"] is None

    # 3. Linear dilution series: method == "ratio", conc ~ 0.60, r2 > 0.999
    d_est = by_name["Dil"]["est"]
    assert d_est["method"] == "ratio"
    assert d_est["n"] == 3 and d_est["n_used"] == 3
    assert 0.58 < d_est["conc"] < 0.62
    assert d_est["ratio"] is not None
    assert d_est["ratio"]["r2"] > 0.999
    assert d_est["ratio"]["nonlinear"] is False
    assert d_est["ratio"]["intercept"] is not None
    assert d_est["ratio"]["intercept_sd"] is not None
    return 1


def check_nonlinear_ratio_fallback():
    dens = _dens()
    curve = _curve(dens)
    samples = [densitometry.parse_sample("NL=13@1,14@2,15@4")]
    q = densitometry.quantify(dens, curve, samples)
    est = q["samples"][0]["est"]
    assert est["ratio"] is not None
    assert est["ratio"]["nonlinear"] is True, "expected non-linear intercept flag: %r" % (est,)
    assert est["method"] == "mean", "expected fallback to mean when non-linear"
    assert any("不线性" in n for n in est["notes"])
    return 1


def check_sample_band_and_drop_sample():
    dens = _dens()
    curve = _curve(dens)

    # Multi-band lane 11: select 66.5 kDa band via --sample-band 55,80
    q = densitometry.quantify(
        dens, curve,
        [densitometry.parse_sample("Target=11")],
        sample_band=(55.0, 80.0),
    )
    m = q["samples"][0]["members"][0]
    assert m["band"] == 2 and abs(m["area"] - 32.0) < 1e-6

    # Window matching 0 bands refuses
    _assert_raises_msg(
        lambda: densitometry.quantify(dens, curve, [densitometry.parse_sample("Target=11")], sample_band=(10.0, 20.0)),
        "没有匹配条带", "no band in kDa window"
    )
    # Window matching 2 bands refuses
    _assert_raises_msg(
        lambda: densitometry.quantify(dens, curve, [densitometry.parse_sample("Target=11")], sample_band=(50.0, 150.0)),
        "有 2 条带", "multiple bands in kDa window"
    )

    # OOR lane 12 withholds merge unless dropped
    q_oor = densitometry.quantify(dens, curve, [densitometry.parse_sample("WithOOR=6,7,12")])
    assert q_oor["samples"][0]["est"]["conc"] is None
    assert q_oor["samples"][0]["est"]["method"] is None

    q_rescued = densitometry.quantify(
        dens, curve,
        [densitometry.parse_sample("WithOOR=6,7,12")],
        drop_sample={12},
    )
    est = q_rescued["samples"][0]["est"]
    assert est["method"] == "mean"
    assert est["n"] == 3 and est["n_used"] == 2
    assert est["conc"] is not None

    # Refusals: standard lane as sample, unknown drop_sample
    _assert_raises_msg(
        lambda: densitometry.quantify(dens, curve, [densitometry.parse_sample("Bad=1")]),
        "标曲泳道", "standard lane in --sample"
    )
    _assert_raises_msg(
        lambda: densitometry.quantify(dens, curve, [densitometry.parse_sample("Rep=6,7")], drop_sample={99}),
        "不在任何 --sample 中", "unknown --drop-sample"
    )

    # ep-30o: flank is the only baseline — a curve carrying "global" / "both" is refused.
    for bad in ("global", "both"):
        bad_curve = dict(curve, baseline=bad)
        _assert_raises_msg(
            lambda c=bad_curve: densitometry.quantify(
                dens, c, [densitometry.parse_sample("S=5")]),
            "flank", "curve baseline %r" % (bad,)
        )
    assert curve["baseline"] == "flank", curve["baseline"]
    return 1


def check_no_scatter_and_reports_and_cli():
    dens = _dens()
    curve = _curve(dens)
    bare_curve = dict(curve)
    bare_curve["fit_params"] = {
        k: v for k, v in curve["fit_params"].items()
        if k not in ("residual_sd", "sxx", "mean_x", "slope_sd", "intercept_sd", "cov_slope_intercept")
    }
    q_bare = densitometry.quantify(dens, bare_curve, [densitometry.parse_sample("S=5")])
    assert densitometry.NO_SCATTER_NOTE in q_bare["notes"]
    assert q_bare["samples"][0]["members"][0]["conc_sd"] is None

    # CLI end-to-end with --report and plot_curve compatibility
    with tempfile.TemporaryDirectory() as td:
        dens_path = os.path.join(td, "fig.dens.json")
        curve_path = os.path.join(td, "fig.curve.json")
        densitometry.write_json(dens, dens_path)
        densitometry.write_json(curve, curve_path)

        rc, out, err = _run_cli([
            "dens", "quantify",
            "--dens", dens_path,
            "--curve", curve_path,
            "--sample", "Single=5",
            "--sample", "Dil=8@1,9@2,10@3",
            "--load-cv", "4.0",
            "--report",
        ])
        assert rc == 0, "CLI failed rc=%r stderr=%r" % (rc, err)
        quant_path = os.path.join(td, "fig.quant.json")
        report_path = os.path.join(td, "fig.report.md")
        assert os.path.isfile(quant_path), "missing default quant.json"
        assert os.path.isfile(report_path), "missing default report.md"

        with open(quant_path, encoding="utf-8") as fh:
            q_disk = json.load(fh)
        with open(report_path, encoding="utf-8") as fh:
            md_disk = fh.read()
        assert densitometry.REPORT_KIND in md_disk
        assert "Single" in md_disk and "Dil" in md_disk
        assert "ratio" in out

        # Verify plot_curve accepts the new quant.json format
        import importlib.util
        if importlib.util.find_spec("matplotlib") is not None:
            png_path = os.path.join(td, "fig.curve.png")
            w, h = plotting.plot_curve(curve, png_path, quant=q_disk)
            assert w == 1020 and h > 0 and os.path.isfile(png_path)
    return 1


def check_accept_extrapolation():
    dens = _dens()
    curve = _curve(dens)

    # 1. Default refuses OOR on both ends and sets flags false
    q_default = densitometry.quantify(
        dens, curve,
        [densitometry.parse_sample("High=12"), densitometry.parse_sample("Low=16")],
    )
    assert q_default["accept_extrapolation"] is False
    for s in q_default["samples"]:
        assert s["est"]["conc"] is None
        assert s["est"]["extrapolated"] is False
        assert s["members"][0]["out_of_range"] is True
        assert s["members"][0]["equiv"] is None
    txt_def = densitometry.format_quant(q_default, curve=curve)
    assert "超标曲范围" in txt_def and "[含外推]" not in txt_def
    md_def = densitometry.format_quant_report(q_default, curve=curve)
    assert "默认拒绝外推" in md_def and "| 超范围 |" in md_def

    # 2. accept_extrapolation=True allows both low and high ends, single / mean / ratio
    samples = [
        densitometry.parse_sample("HighSingle=12"),
        densitometry.parse_sample("LowSingle=16"),
        densitometry.parse_sample("MixMean=6,7,12"),
        densitometry.parse_sample("MixRatio=16@0.25,8@1.2,12@6"),
        densitometry.parse_sample("DropOOR=6,7,12"),
    ]
    q = densitometry.quantify(dens, curve, samples[:4])
    assert q["accept_extrapolation"] is False

    q_ex = densitometry.quantify(dens, curve, samples[:4], accept_extrapolation=True)
    assert q_ex["accept_extrapolation"] is True
    by_name = {s["name"]: s for s in q_ex["samples"]}

    hs = by_name["HighSingle"]
    assert hs["members"][0]["out_of_range"] is True
    assert hs["members"][0]["equiv"] is not None and hs["members"][0]["equiv"] > 2.5
    assert hs["members"][0]["equiv_sd"] is not None and hs["members"][0]["equiv_sd"] > 0
    assert hs["members"][0]["conc"] == hs["members"][0]["equiv"]
    assert hs["members"][0]["conc_sd"] == hs["members"][0]["equiv_sd"]
    assert hs["est"]["method"] == "single"
    assert hs["est"]["extrapolated"] is True
    assert any("高于标曲范围" in n and "结果含外推" in n for n in hs["est"]["notes"])

    ls = by_name["LowSingle"]
    assert ls["members"][0]["out_of_range"] is True
    assert ls["members"][0]["equiv"] is not None and 0 < ls["members"][0]["equiv"] < 0.25
    assert ls["members"][0]["equiv_sd"] is not None and ls["members"][0]["equiv_sd"] > 0
    assert ls["members"][0]["conc"] == ls["members"][0]["equiv"]
    assert ls["members"][0]["conc_sd"] == ls["members"][0]["equiv_sd"]
    assert ls["est"]["method"] == "single"
    assert ls["est"]["extrapolated"] is True
    assert any("低于标曲范围" in n and "结果含外推" in n for n in ls["est"]["notes"])

    mm = by_name["MixMean"]
    assert mm["est"]["method"] == "mean"
    assert mm["est"]["extrapolated"] is True
    assert mm["est"]["n_used"] == 3 and mm["est"]["conc"] is not None

    mr = by_name["MixRatio"]
    assert mr["est"]["method"] == "ratio"
    assert mr["est"]["extrapolated"] is True
    assert any("低于标曲范围" in n and "高于标曲范围" in n for n in mr["est"]["notes"])

    # 3. Dropped OOR lane still gets its value, but does not mark series extrapolated
    q_drop = densitometry.quantify(
        dens, curve, [densitometry.parse_sample("DropOOR=6,7,12")],
        drop_sample={12}, accept_extrapolation=True,
    )
    est_drop = q_drop["samples"][0]["est"]
    m12 = [m for m in q_drop["samples"][0]["members"] if m["lane"] == 12][0]
    assert m12["used"] is False and m12["out_of_range"] is True
    assert m12["equiv"] is not None and m12["conc"] is not None
    assert est_drop["extrapolated"] is False
    assert est_drop["method"] == "mean" and est_drop["n_used"] == 2

    # 4. Non-positive hard guard stays enforced even with accept_extrapolation=True
    neg_curve = dict(curve)
    neg_curve["fit_params"] = dict(curve["fit_params"], intercept=-0.5, slope=0.025)
    q_nonpos = densitometry.quantify(
        dens, neg_curve, [densitometry.parse_sample("NegLow=16")],
        accept_extrapolation=True,
    )
    assert q_nonpos["samples"][0]["members"][0]["out_of_range"] is True
    assert q_nonpos["samples"][0]["members"][0]["equiv"] is None
    assert q_nonpos["samples"][0]["est"]["conc"] is None
    assert q_nonpos["samples"][0]["est"]["extrapolated"] is False
    assert "拟合值非正（超标曲范围）" in densitometry.format_quant(q_nonpos, curve=neg_curve)
    assert "| 超范围/非正 |" in densitometry.format_quant_report(q_nonpos, curve=neg_curve)

    # 5. Power fit negative area hard guard still raises RuntimeError
    p_curve = _curve(dens, fit="power")
    bad_dens = dict(dens)
    bad_dens["lanes"] = list(dens["lanes"]) + [
        {"lane": 17, "label": "NegArea", "bands": [_band(1, 1.5, 66.0, -2.0)]},
    ]
    _assert_raises_msg(
        lambda: densitometry.quantify(
            bad_dens, p_curve, [densitometry.parse_sample("BadPow=17")],
            accept_extrapolation=True,
        ),
        "幂律标曲不能算负面积", "power negative area",
    )

    # 6. CLI --accept-extrapolation + --report end-to-end
    with tempfile.TemporaryDirectory() as td:
        dens_path = os.path.join(td, "fig.dens.json")
        curve_path = os.path.join(td, "fig.curve.json")
        densitometry.write_json(dens, dens_path)
        densitometry.write_json(curve, curve_path)
        rc, out, err = _run_cli([
            "dens", "quantify",
            "--dens", dens_path,
            "--curve", curve_path,
            "--sample", "Mix=6,7,12",
            "--accept-extrapolation",
            "--report",
        ])
        assert rc == 0, "CLI failed rc=%r stderr=%r" % (rc, err)
        assert "[含外推]" in out and "[外推]" in out
        with open(os.path.join(td, "fig.quant.json"), encoding="utf-8") as fh:
            q_disk = json.load(fh)
        with open(os.path.join(td, "fig.report.md"), encoding="utf-8") as fh:
            md_disk = fh.read()
        assert q_disk["accept_extrapolation"] is True
        assert q_disk["samples"][0]["est"]["extrapolated"] is True
        assert "允许外推" in md_disk
        assert "mean（含外推）" in md_disk
        assert "| 外推（超范围） |" in md_disk
    return 1


def check_power_nls_and_legacy_log10():
    """ep-sy4: quantify propagates Gauss-Newton covariance for `space: "nls"` power curves,
    accepts samples between blank (0) and lowest positive standard as in-range without
    `--accept-extrapolation`, and remains backward-compatible with legacy `space: "log10"` curves."""
    def _mk_lane(no, label, area):
        b = _band(1, 3.0, 55.0, area)
        b["window_flank"] = [2.0, 4.0]
        return {
            "lane": no, "label": label, "marker": False, "trimmed": False,
            "area_flank": area, "bands": [b],
        }

    # Blank standard (lane 1, slightly negative noise area clamped to 0 in fit),
    # 3 positive standards (lanes 2,3,4), and a low sample (lane 5) between 0 and lowest positive std.
    dens = {
        "version": 1,
        "kind": "ep-craft-densitometry-measure",
        "lanes": [
            {
                "lane": 1, "label": "Blank", "marker": False, "trimmed": False,
                "area_flank": 0.0, "bands": [],
                "profile": {
                    "y_cm": [0.0, 1.0, 2.0, 3.0, 4.0, 5.0],
                    "gray": [200.0, 200.0, 200.0, 200.5, 200.0, 200.0],
                    "baseline_global": [200.0, 200.0, 200.0, 200.0, 200.0, 200.0],
                },
            },
            _mk_lane(2, "Std 0.25", 2.0),
            _mk_lane(3, "Std 0.55", 4.0),
            _mk_lane(4, "Std 1.25", 8.0),
            _mk_lane(5, "Low", 0.8),
        ],
    }

    curve = densitometry.build_curve(
        dens, [(1, None, 0.0), (2, None, 0.25), (3, None, 0.55), (4, None, 1.25)],
        unit="mg/mL", fit="power", baseline="flank",
    )
    fp = curve["fit_params"]
    assert fp["space"] == "nls" and fp["n"] == 4, fp
    assert curve["points"][0]["mass"] == 0.0 and curve["points"][0]["volume"] < 0.0
    assert curve["range"]["volume_min"] < 0.0

    # Lane 5 (area 0.8) lies between blank (<0) and lowest positive std (2.0): in-range!
    q = densitometry.quantify(dens, curve, [densitometry.parse_sample("LowSample=5")])
    m = q["samples"][0]["members"][0]
    assert m["out_of_range"] is False, m
    assert m["equiv"] is not None and 0.0 < m["equiv"] < 0.25, m
    assert m["equiv_sd"] is not None and m["equiv_sd"] > 0.0, m
    assert q["samples"][0]["est"]["extrapolated"] is False
    assert q["samples"][0]["est"]["common_pct"] is not None and q["samples"][0]["est"]["common_pct"] > 0.0

    # Check exact delta-method formula match
    x = 0.8
    k, b = fp["scale"], fp["exponent"]
    xb = x ** b
    gk, gb = xb, k * xb * math.log(x)
    var_line = max(0.0, gk * gk * fp["scale_sd"] ** 2
                   + 2.0 * gk * gb * fp["cov_scale_exponent"]
                   + gb * gb * fp["exponent_sd"] ** 2)
    expected_sd = math.sqrt(fp["residual_sd"] ** 2 + var_line)
    assert abs(m["equiv_sd"] - round(expected_sd, 3)) <= 1e-3, (m["equiv_sd"], expected_sd)

    # Legacy `space: "log10"` curve.json backward compatibility
    legacy_curve = {
        "version": 1,
        "kind": "ep-craft-densitometry-curve",
        "unit": "mg/mL",
        "baseline": "flank",
        "fit": "power",
        "points": [
            {"mass": 0.25, "volume": 2.0, "n": 1, "sd": None, "cv_pct": None,
             "lanes": [2], "entries": [[2, None]], "used": True},
            {"mass": 0.55, "volume": 4.0, "n": 1, "sd": None, "cv_pct": None,
             "lanes": [3], "entries": [[3, None]], "used": True},
            {"mass": 1.25, "volume": 8.0, "n": 1, "sd": None, "cv_pct": None,
             "lanes": [4], "entries": [[4, None]], "used": True},
        ],
        "fit_params": {
            "exponent": 1.161, "scale": 0.1112, "r2": 0.9995, "n": 3, "space": "log10",
            "exponent_sd": 0.02, "scale_sd": 0.005, "residual_sd": 0.015,
            "sxx": 0.1812, "mean_x": 0.6021,
        },
        "range": {"volume_min": 2.0, "volume_max": 8.0, "mass_min": 0.25, "mass_max": 1.25},
        "residuals": [],
        "notes": [],
    }
    dens_mid = {
        "version": 1,
        "kind": "ep-craft-densitometry-measure",
        "lanes": [
            _mk_lane(2, "Std 0.25", 2.0),
            _mk_lane(3, "Std 0.55", 4.0),
            _mk_lane(4, "Std 1.25", 8.0),
            _mk_lane(5, "Mid", 3.0),
        ],
    }
    q_leg = densitometry.quantify(dens_mid, legacy_curve, [densitometry.parse_sample("Mid=5")])
    m_leg = q_leg["samples"][0]["members"][0]
    assert m_leg["equiv"] is not None and m_leg["equiv_sd"] is not None and m_leg["equiv_sd"] > 0.0

    # 1) 2 positive standards + 1 flat zero-area blank -> n_eff == 2 -> no fake ±0 uncertainty
    dens_2pos_blank = {
        "version": 1,
        "kind": "ep-craft-densitometry",
        "source": {"report": "test.mw.json", "flank_cm": 0.15, "min_ink": 0.5},
        "lanes": [
            {"lane": 1, "name": "Blank", "marker": False, "trimmed": False,
             "profile": {"y_cm": [1.0, 2.0, 3.0], "gray": [250.0, 250.0, 250.0],
                         "baseline_global": [250.0, 250.0, 250.0]},
             "bands": []},
            {"lane": 2, "name": "Std 0.5", "marker": False, "trimmed": False,
             "bands": [{"index": 1, "mw_kda": 66.0, "strongest": True,
                        "area_flank": 2.0,
                        "window_flank": [1.2, 1.8]}]},
            {"lane": 3, "name": "Std 1.5", "marker": False, "trimmed": False,
             "bands": [{"index": 1, "mw_kda": 66.0, "strongest": True,
                        "area_flank": 5.0,
                        "window_flank": [1.2, 1.8]}]},
            _mk_lane(4, "Sample", 3.0),
        ],
    }
    c_2pos = densitometry.build_curve(
        dens_2pos_blank, [(1, None, 0.0), (2, None, 0.5), (3, None, 1.5)],
        fit="power", unit="mg/mL",
    )
    fp_2pos = c_2pos["fit_params"]
    assert fp_2pos["n"] == 3
    for k in ("residual_sd", "scale_sd", "exponent_sd", "cov_scale_exponent"):
        assert fp_2pos[k] is None, (k, fp_2pos)
    q_2pos = densitometry.quantify(dens_2pos_blank, c_2pos, [densitometry.parse_sample("S=4")])
    assert q_2pos["samples"][0]["members"][0]["equiv"] is not None
    assert q_2pos["samples"][0]["members"][0]["equiv_sd"] is None

    # 2) Blank point + negative log-log initial slope still falls back to positive init
    dens_fb = {
        "version": 1,
        "kind": "ep-craft-densitometry",
        "source": {"report": "test.mw.json", "flank_cm": 0.15, "min_ink": 0.5},
        "lanes": [
            {"lane": 1, "name": "Blank", "marker": False, "trimmed": False,
             "profile": {"y_cm": [1.0, 2.0, 3.0], "gray": [250.0, 250.0, 250.0],
                         "baseline_global": [250.0, 250.0, 250.0]},
             "bands": []},
            {"lane": 2, "name": "S1", "marker": False, "trimmed": False,
             "bands": [{"index": 1, "mw_kda": 66.0, "strongest": True,
                        "area_flank": 39.685,
                        "window_flank": [1.2, 1.8]}]},
            {"lane": 3, "name": "S2", "marker": False, "trimmed": False,
             "bands": [{"index": 1, "mw_kda": 66.0, "strongest": True,
                        "area_flank": 62.648,
                        "window_flank": [1.2, 1.8]}]},
            {"lane": 4, "name": "S3", "marker": False, "trimmed": False,
             "bands": [{"index": 1, "mw_kda": 66.0, "strongest": True,
                        "area_flank": 71.992,
                        "window_flank": [1.2, 1.8]}]},
        ],
    }
    c_fb = densitometry.build_curve(
        dens_fb, [(1, None, 0.0), (2, None, 5.185), (3, None, 1.909), (4, None, 6.974)],
        fit="power", unit="mg/mL",
    )
    assert c_fb["fit_params"]["exponent"] > 0.0, c_fb["fit_params"]

    # 3) Non-PSD hand-edited NLS covariance triple is rejected cleanly
    bad_cov_curve = dict(c_2pos)
    bad_cov_curve["fit_params"] = dict(
        c_2pos["fit_params"],
        residual_sd=0.01, scale_sd=1e-6, exponent_sd=1.0, cov_scale_exponent=5.0,
    )
    q_bad_cov = densitometry.quantify(dens_2pos_blank, bad_cov_curve, [densitometry.parse_sample("S=4")])
    assert q_bad_cov["samples"][0]["members"][0]["equiv_sd"] is None
    return 1


def check_sample_fit_power_and_log_log():
    """Sample dilution series supports `sample_fit='power'` and `sample_fit='log-log'`."""
    dens = {
        "kind": densitometry.KIND,
        "version": densitometry.VERSION,
        "y_cm": [0.0, 1.0, 2.0, 3.0],
        "lanes": [
            # Exact linear standard curve: C_equiv = 0.025 * area (area = 40 * C)
            {"lane": 1, "label": "S1", "bands": [_band(1, 1.5, 66.0, 8.0)]},
            {"lane": 2, "label": "S2", "bands": [_band(1, 1.5, 66.0, 20.0)]},
            {"lane": 3, "label": "S3", "bands": [_band(1, 1.5, 66.0, 40.0)]},
            {"lane": 4, "label": "S4", "bands": [_band(1, 1.5, 66.0, 80.0)]},
            # Sub-linear power dilution series: C_equiv = 0.60 * ratio^0.80 (ratios 0.5, 1, 2, 4)
            {"lane": 5, "label": "P05", "bands": [_band(1, 1.5, 66.0, 40.0 * 0.60 * (0.5 ** 0.80))]},
            {"lane": 6, "label": "P10", "bands": [_band(1, 1.5, 66.0, 40.0 * 0.60 * (1.0 ** 0.80))]},
            {"lane": 7, "label": "P20", "bands": [_band(1, 1.5, 66.0, 40.0 * 0.60 * (2.0 ** 0.80))]},
            {"lane": 8, "label": "P40", "bands": [_band(1, 1.5, 66.0, 40.0 * 0.60 * (4.0 ** 0.80))]},
            # Equal-ratio replicate pair (lanes 9, 10)
            {"lane": 9, "label": "R1", "bands": [_band(1, 1.5, 66.0, 38.0)]},
            {"lane": 10, "label": "R2", "bands": [_band(1, 1.5, 66.0, 42.0)]},
            # Non-monotonic dilution series (area drops with increasing ratio)
            {"lane": 11, "label": "NM1", "bands": [_band(1, 1.5, 66.0, 60.0)]},
            {"lane": 12, "label": "NM2", "bands": [_band(1, 1.5, 66.0, 30.0)]},
            {"lane": 13, "label": "NM3", "bands": [_band(1, 1.5, 66.0, 15.0)]},
        ],
    }
    std = densitometry.parse_std("1=0.2,2=0.5,3=1.0,4=2.0")
    curve = densitometry.build_curve(dens, std, unit="mg/mL", baseline="flank", fit="linear")

    samples = [
        densitometry.parse_sample("Dil=5@0.5,6@1,7@2,8@4"),
        densitometry.parse_sample("Rep=9,10"),
    ]

    # 1. Power fit on 4-point dilution series
    q_pow = densitometry.quantify(dens, curve, samples, sample_fit="power")
    assert q_pow["sample_fit"] == "power"
    assert q_pow["source"]["sample_fit"] == "power"
    by_pow = {s["name"]: s for s in q_pow["samples"]}
    dil_pow = by_pow["Dil"]["est"]
    assert dil_pow["method"] == "ratio"
    assert abs(dil_pow["conc"] - 0.60) < 0.005, dil_pow
    assert dil_pow["conc_sd"] is not None and dil_pow["conc_sd"] > 0.0, dil_pow
    assert dil_pow["ratio"]["fit"] == "power"
    assert dil_pow["ratio"]["space"] == "nls"
    assert abs(dil_pow["ratio"]["scale"] - 0.60) < 0.005
    assert abs(dil_pow["ratio"]["exponent"] - 0.80) < 0.005
    assert dil_pow["ratio"]["r2"] > 0.9999
    assert dil_pow["ratio"]["scale_sd"] is not None
    assert dil_pow["ratio"]["exponent_sd"] is not None
    assert dil_pow["ratio"]["cov_scale_exponent"] is not None
    assert dil_pow["ratio"]["residual_sd"] is not None
    assert dil_pow["ratio"]["nonmonotonic"] is False
    # Equal-ratio replicates still use weighted mean
    assert by_pow["Rep"]["est"]["method"] == "mean"
    assert by_pow["Rep"]["est"]["ratio"] is None

    # 2. Log-log fit on 4-point dilution series
    q_ll = densitometry.quantify(dens, curve, samples, sample_fit="log-log")
    assert q_ll["sample_fit"] == "log-log"
    by_ll = {s["name"]: s for s in q_ll["samples"]}
    dil_ll = by_ll["Dil"]["est"]
    assert dil_ll["method"] == "ratio"
    assert abs(dil_ll["conc"] - 0.60) < 0.005, dil_ll
    assert dil_ll["conc_sd"] is not None and dil_ll["conc_sd"] > 0.0, dil_ll
    assert dil_ll["ratio"]["fit"] == "log-log"
    assert dil_ll["ratio"]["space"] == "log10"
    assert abs(dil_ll["ratio"]["scale"] - 0.60) < 0.005
    assert abs(dil_ll["ratio"]["exponent"] - 0.80) < 0.005
    assert dil_ll["ratio"]["r2"] > 0.9999
    assert dil_ll["ratio"]["sxx"] is not None and dil_ll["ratio"]["mean_x"] is not None

    # 3. 2-point dilution series (dof == 0): conc estimated, regression SD withheld (None)
    two_pt = [densitometry.parse_sample("Two=5@0.5,8@4")]
    for sf in ("power", "log-log"):
        q_2 = densitometry.quantify(dens, curve, two_pt, sample_fit=sf)
        est_2 = q_2["samples"][0]["est"]
        assert est_2["method"] == "ratio"
        assert abs(est_2["conc"] - 0.60) < 0.005, (sf, est_2)
        assert est_2["conc_sd"] is None
        assert est_2["ratio"]["scale_sd"] is None
        assert est_2["ratio"]["exponent_sd"] is None
        assert est_2["ratio"]["residual_sd"] is None

    # 4. Non-monotonic series (exponent <= 0) falls back to mean with warning
    nm = [densitometry.parse_sample("NM=11@1,12@2,13@4")]
    for sf in ("power", "log-log"):
        q_nm = densitometry.quantify(dens, curve, nm, sample_fit=sf)
        est_nm = q_nm["samples"][0]["est"]
        assert est_nm["method"] == "mean", (sf, est_nm)
        assert est_nm["ratio"]["nonmonotonic"] is True
        assert any("不单调" in note for note in est_nm["notes"])

    # 5. Invalid sample_fit refused
    _assert_raises_msg(
        lambda: densitometry.quantify(dens, curve, samples, sample_fit="quadratic"),
        "--sample-fit", "invalid sample_fit",
    )

    # 6. CLI (--sample-fit and --fit alias), format_quant, format_quant_report, and plot_quant
    txt_pow = densitometry.format_quant(q_pow, curve=curve)
    assert "样品 power" in txt_pow and "ratio power" in txt_pow and "exponent=0.800" in txt_pow, txt_pow
    md_ll = densitometry.format_quant_report(q_ll, curve=curve)
    assert "样品稀释拟合" in md_ll and "`log-log`" in md_ll and "ratio (log-log)" in md_ll, md_ll

    with tempfile.TemporaryDirectory() as td:
        dens_path = os.path.join(td, "fig.dens.json")
        curve_path = os.path.join(td, "fig.curve.json")
        densitometry.write_json(dens, dens_path)
        densitometry.write_json(curve, curve_path)

        rc, out, err = _run_cli([
            "dens", "quantify",
            "--dens", dens_path,
            "--curve", curve_path,
            "--sample", "Dil=5@0.5,6@1,7@2,8@4",
            "--sample-fit", "power",
            "--report",
        ])
        assert rc == 0, "CLI --sample-fit power failed rc=%r stderr=%r" % (rc, err)
        assert "ratio power" in out
        with open(os.path.join(td, "fig.quant.json"), encoding="utf-8") as fh:
            q_disk = json.load(fh)
        assert q_disk["sample_fit"] == "power"

        rc2, out2, err2 = _run_cli([
            "dens", "quantify",
            "--dens", dens_path,
            "--curve", curve_path,
            "--sample", "Dil=5@0.5,6@1,7@2,8@4",
            "--fit", "log-log",
        ])
        assert rc2 == 0, "CLI --fit log-log failed rc=%r stderr=%r" % (rc2, err2)
        assert "ratio log-log" in out2
        with open(os.path.join(td, "fig.quant.json"), encoding="utf-8") as fh:
            q_disk2 = json.load(fh)
        assert q_disk2["sample_fit"] == "log-log"
    return 1


def run():
    checks = [
        check_parsers,
        check_single_and_mean_and_ratio,
        check_nonlinear_ratio_fallback,
        check_sample_band_and_drop_sample,
        check_no_scatter_and_reports_and_cli,
        check_accept_extrapolation,
        check_power_nls_and_legacy_log10,
        check_sample_fit_power_and_log_log,
    ]
    passed = 0
    for fn in checks:
        passed += fn()
    print("test_quantify_acceptance %d/%d 通过" % (passed, len(checks)))
    return passed


if __name__ == "__main__":
    run()
