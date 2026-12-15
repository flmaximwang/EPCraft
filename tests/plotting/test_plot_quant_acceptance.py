#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_plot_quant_acceptance — independent acceptance tests for `plot-quant`."""

import contextlib
import json
import os
import tempfile
import unittest.mock
import warnings

os.environ.setdefault("MPLBACKEND", "Agg")

from epcraft import cli, densitometry


def _mpl():
    import matplotlib
    matplotlib.use("Agg", force=True)
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    return Figure, FigureCanvasAgg


@contextlib.contextmanager
def _capture_figures():
    Figure, FigureCanvasAgg = _mpl()
    captured = []
    orig = Figure.savefig

    def spy(self, fname, *args, **kwargs):
        captured.append((self, str(fname)))
        return orig(self, fname, *args, **kwargs)

    with unittest.mock.patch.object(Figure, "savefig", spy):
        yield captured


def _fig_texts(fig):
    return [t.get_text() for t in fig.texts]


def _ratio_quant():
    return {
        "kind": densitometry.QUANT_KIND,
        "version": 1,
        "baseline": "flank",
        "fit": "linear",
        "unit": "mg/mL",
        "load_cv_pct": 3.0,
        "samples": [
            {
                "name": "gPFD_HisProbe",
                "band_mw": None,
                "members": [
                    {
                        "lane": 12, "band": 2, "ratio": 1.0, "area": 1.03,
                        "equiv": 0.313, "equiv_sd": 0.098,
                        "conc": 0.313, "conc_sd": 0.098,
                        "out_of_range": False, "used": True,
                    },
                    {
                        "lane": 13, "band": 2, "ratio": 2.0, "area": 1.922,
                        "equiv": 0.691, "equiv_sd": 0.095,
                        "conc": 0.346, "conc_sd": 0.048,
                        "out_of_range": False, "used": False,
                    },
                    {
                        "lane": 14, "band": 3, "ratio": 3.0, "area": 2.476,
                        "equiv": 0.927, "equiv_sd": 0.096,
                        "conc": 0.309, "conc_sd": 0.032,
                        "out_of_range": False, "used": True,
                    },
                ],
                "est": {
                    "method": "ratio",
                    "conc": 0.309,
                    "conc_sd": 0.001,
                    "sem": 0.001,
                    "common_pct": 8.49,
                    "n": 3,
                    "n_used": 2,
                    "mean": {"conc": 0.309, "sd": 0.002, "sem": 0.001},
                    "ratio": {
                        "conc": 0.309, "slope_sd": 0.001, "r2": 1.0,
                        "intercept": None, "intercept_sd": None, "nonlinear": False,
                    },
                    "notes": [],
                },
            }
        ],
    }


def _mean_and_single_quant():
    return {
        "kind": densitometry.QUANT_KIND,
        "version": 1,
        "baseline": "flank",
        "fit": "linear",
        "unit": "mg/mL",
        "load_cv_pct": 3.0,
        "samples": [
            {
                "name": "gPFD_wt",
                "band_mw": None,
                "members": [
                    {
                        "lane": 11, "band": 1, "ratio": 1.0, "area": 1.3,
                        "equiv": 0.423, "equiv_sd": 0.061,
                        "conc": 0.423, "conc_sd": 0.061,
                        "out_of_range": False, "used": True,
                    },
                    {
                        "lane": 12, "band": 1, "ratio": 1.0, "area": 2.1,
                        "equiv": 0.745, "equiv_sd": 0.059,
                        "conc": 0.745, "conc_sd": 0.059,
                        "out_of_range": False, "used": True,
                    },
                ],
                "est": {
                    "method": "mean",
                    "conc": 0.584,
                    "conc_sd": 0.161,
                    "sem": 0.161,
                    "common_pct": 4.84,
                    "n": 2,
                    "n_used": 2,
                    "mean": {"conc": 0.584, "sd": 0.228, "sem": 0.161},
                    "ratio": None,
                    "notes": [],
                },
            },
            {
                "name": "SingleLane",
                "band_mw": None,
                "members": [
                    {
                        "lane": 15, "band": 1, "ratio": 1.0, "area": 1.5,
                        "equiv": 0.510, "equiv_sd": 0.055,
                        "conc": 0.510, "conc_sd": 0.055,
                        "out_of_range": False, "used": True,
                    },
                ],
                "est": {
                    "method": "single",
                    "conc": 0.510,
                    "conc_sd": None,
                    "sem": None,
                    "common_pct": 4.84,
                    "n": 1,
                    "n_used": 1,
                    "mean": None,
                    "ratio": None,
                    "notes": [],
                },
            },
        ],
    }


def _check_ratio_mode():
    from epcraft import plotting as dens_plot
    q = _ratio_quant()
    with tempfile.TemporaryDirectory() as td:
        out = os.path.join(td, "fig.quant.png")
        with _capture_figures() as cap:
            w, h = dens_plot.plot_quant(q, out, width=1020)
        assert w == 1020 and h > 400, f"unexpected size {(w, h)}"
        assert os.path.isfile(out)
        assert [f for f in os.listdir(td) if f.startswith(".dens-plot-")] == []
        fig, _ = cap[0]
        ax = fig.axes[0]
        # Errorbar collections + fit line + 3 sample points
        assert len(ax.collections) >= 3, f"expected errorbars, got {len(ax.collections)} collections"
        texts = "\n".join(_fig_texts(fig))
        assert "±" in texts, f"missing ± in texts: {texts}"
        assert "0.309 ± 0.001" in texts, f"missing fitted conc ± err: {texts}"
        assert "r² = 1.0000" in texts, f"missing r²: {texts}"
        assert "common ±8.49%" in texts, f"missing common_pct: {texts}"
        leg_texts = [t.get_text() for t in ax.get_legend().get_texts()]
        assert "dropped sample" in leg_texts and "±1 SD" in leg_texts, leg_texts


def _check_mean_and_grid_mode():
    from epcraft import plotting as dens_plot
    q = _mean_and_single_quant()
    with tempfile.TemporaryDirectory() as td:
        out = os.path.join(td, "multi.quant.png")
        with _capture_figures() as cap:
            w, h = dens_plot.plot_quant(q, out, width=1200, cols=2)
        assert w == 1200 and h > 400
        fig, _ = cap[0]
        assert len(fig.axes) == 2, f"expected 2 panels, got {len(fig.axes)}"
        texts = "\n".join(_fig_texts(fig))
        assert "0.584 ± 0.161" in texts, texts
        assert "SD = ±0.228" in texts, texts
        assert "0.51 ± 0.055" in texts, texts


def _check_legacy_lanes_and_non_ascii_warning():
    from epcraft import plotting as dens_plot
    legacy = {
        "kind": densitometry.QUANT_KIND,
        "baseline": "flank",
        "fit": "linear",
        "unit": "ug",
        "lanes": [
            {"lane": 5, "label": "样品A", "bands": [{"index": 1, "area": 1.2, "mass": 0.45, "mass_sd": 0.04, "out_of_range": False}]}
        ],
    }
    with tempfile.TemporaryDirectory() as td:
        out = os.path.join(td, "legacy.quant.png")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            w, h = dens_plot.plot_quant(legacy, out, width=800)
        assert w == 800 and h > 300
        assert any(issubclass(w.category, dens_plot.LaneLabelWarning) for w in caught), caught


def _check_cli_and_errors():
    from epcraft import plotting as dens_plot
    q = _ratio_quant()
    with tempfile.TemporaryDirectory() as td:
        qpath = os.path.join(td, "fig.quant.json")
        with open(qpath, "w", encoding="utf-8") as fh:
            json.dump(q, fh)
        rc = cli.main(["dens", "plot-quant", "--quant", qpath])
        assert rc == 0
        default_png = os.path.join(td, "fig.quant.png")
        assert os.path.isfile(default_png)

        bad_out = os.path.join(td, "out.jpg")
        try:
            dens_plot.plot_quant(q, bad_out)
        except ValueError:
            pass
        else:
            raise AssertionError("expected ValueError for non-.png out")


def _check_extrapolated_styling_and_footer():
    from epcraft import plotting as dens_plot
    from epcraft.plotting.render import DROP_SAMPLE_RGB, OOR_RGB, _mcolor
    q = {
        "kind": densitometry.QUANT_KIND,
        "version": 1,
        "baseline": "flank",
        "fit": "linear",
        "unit": "mg/mL",
        "load_cv_pct": 3.0,
        "accept_extrapolation": True,
        "samples": [
            {
                "name": "ExRatio",
                "band_mw": None,
                "members": [
                    {
                        "lane": 12, "band": 1, "ratio": 1.0, "area": 0.4,
                        "equiv": 0.08, "equiv_sd": 0.02,
                        "conc": 0.08, "conc_sd": 0.02,
                        "out_of_range": True, "used": True,
                    },
                    {
                        "lane": 13, "band": 1, "ratio": 2.0, "area": 1.2,
                        "equiv": 0.16, "equiv_sd": 0.02,
                        "conc": 0.08, "conc_sd": 0.01,
                        "out_of_range": False, "used": True,
                    },
                    {
                        "lane": 14, "band": 1, "ratio": 3.0, "area": 0.2,
                        "equiv": 0.04, "equiv_sd": 0.02,
                        "conc": 0.013, "conc_sd": 0.007,
                        "out_of_range": True, "used": False,
                    },
                ],
                "est": {
                    "method": "ratio", "conc": 0.08, "conc_sd": 0.002, "sem": 0.002,
                    "common_pct": 5.0, "n": 3, "n_used": 2, "extrapolated": True,
                    "mean": {"conc": 0.08, "sd": 0.0, "sem": 0.0},
                    "ratio": {"conc": 0.08, "slope_sd": 0.002, "r2": 1.0,
                              "intercept": None, "intercept_sd": None, "nonlinear": False},
                    "notes": [],
                },
            },
            {
                "name": "ExMean",
                "band_mw": None,
                "members": [
                    {
                        "lane": 15, "band": 1, "ratio": 1.0, "area": 0.4,
                        "equiv": 0.08, "equiv_sd": 0.02,
                        "conc": 0.08, "conc_sd": 0.02,
                        "out_of_range": True, "used": True,
                    },
                    {
                        "lane": 16, "band": 1, "ratio": 1.0, "area": 1.2,
                        "equiv": 0.16, "equiv_sd": 0.02,
                        "conc": 0.16, "conc_sd": 0.02,
                        "out_of_range": False, "used": True,
                    },
                ],
                "est": {
                    "method": "mean", "conc": 0.12, "conc_sd": 0.04, "sem": 0.04,
                    "common_pct": 5.0, "n": 2, "n_used": 2, "extrapolated": True,
                    "mean": {"conc": 0.12, "sd": 0.0566, "sem": 0.04},
                    "ratio": None, "notes": [],
                },
            },
        ],
    }
    with tempfile.TemporaryDirectory() as td:
        out = os.path.join(td, "extrap.quant.png")
        with _capture_figures() as cap:
            w, h = dens_plot.plot_quant(q, out, width=1200, cols=2)
        assert w == 1200 and h > 400
        fig, _ = cap[0]
        assert len(fig.axes) == 2
        texts = "\n".join(_fig_texts(fig))
        assert texts.count("· extrapolated") == 2, f"expected 2 footer extrapolated markers: {texts}"
        oor_color = _mcolor(OOR_RGB)
        drop_color = _mcolor(DROP_SAMPLE_RGB)
        for ax in fig.axes:
            leg_texts = [t.get_text() for t in ax.get_legend().get_texts()]
            assert "extrapolated sample" in leg_texts, leg_texts
            # Check that at least one marker is hollow red OOR_RGB
            markers = [ln for ln in ax.lines if ln.get_marker() == "s"]
            assert any(
                ln.get_markerfacecolor() == "white" and ln.get_markeredgecolor() == oor_color
                for ln in markers
            ), "expected hollow red extrapolated sample marker"
        # First panel also has a dropped OOR member -> must stay orange cross DROP_SAMPLE_RGB
        ratio_crosses = [ln for ln in fig.axes[0].lines if ln.get_marker() == "x"]
        assert any(
            ln.get_markeredgecolor() == drop_color
            for ln in ratio_crosses
        ), "dropped OOR member should stay orange cross"


def _check_power_and_log_log_ratio_mode():
    from epcraft import plotting as dens_plot
    for sample_fit, space, extra in (
        ("power", "nls", {"cov_scale_exponent": -0.0001, "residual_sd": 0.012}),
        ("log-log", "log10", {"sxx": 0.45, "mean_x": 0.15, "residual_sd": 0.012}),
    ):
        q = {
            "kind": densitometry.QUANT_KIND,
            "version": 1,
            "baseline": "flank",
            "fit": "linear",
            "sample_fit": sample_fit,
            "unit": "mg/mL",
            "load_cv_pct": 3.0,
            "samples": [
                {
                    "name": "DilPower",
                    "band_mw": None,
                    "members": [
                        {
                            "lane": 5, "band": 1, "ratio": 0.5, "area": 13.78,
                            "equiv": 0.345, "equiv_sd": 0.02,
                            "conc": 0.690, "conc_sd": 0.04,
                            "out_of_range": False, "used": True,
                        },
                        {
                            "lane": 6, "band": 1, "ratio": 1.0, "area": 24.0,
                            "equiv": 0.600, "equiv_sd": 0.02,
                            "conc": 0.600, "conc_sd": 0.02,
                            "out_of_range": False, "used": True,
                        },
                        {
                            "lane": 7, "band": 1, "ratio": 2.0, "area": 41.79,
                            "equiv": 1.045, "equiv_sd": 0.02,
                            "conc": 0.522, "conc_sd": 0.01,
                            "out_of_range": False, "used": True,
                        },
                        {
                            "lane": 8, "band": 1, "ratio": 4.0, "area": 72.75,
                            "equiv": 1.819, "equiv_sd": 0.03,
                            "conc": 0.455, "conc_sd": 0.008,
                            "out_of_range": False, "used": True,
                        },
                    ],
                    "est": {
                        "method": "ratio",
                        "conc": 0.600,
                        "conc_sd": 0.015,
                        "sem": 0.050,
                        "common_pct": 4.0,
                        "n": 4,
                        "n_used": 4,
                        "mean": {"conc": 0.567, "sd": 0.100, "sem": 0.050},
                        "ratio": {
                            "fit": sample_fit,
                            "space": space,
                            "conc": 0.600,
                            "scale": 0.600,
                            "exponent": 0.800,
                            "scale_sd": 0.015,
                            "exponent_sd": 0.025,
                            "r2": 0.9998,
                            "nonlinear": False,
                            "nonmonotonic": False,
                            **extra,
                        },
                        "notes": [],
                    },
                }
            ],
        }
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, f"{sample_fit}.quant.png")
            with _capture_figures() as cap:
                w, h = dens_plot.plot_quant(q, out, width=1020)
            assert w == 1020 and h > 400 and os.path.isfile(out)
            fig, _ = cap[0]
            ax = fig.axes[0]
            texts = "\n".join(_fig_texts(fig))
            assert f"Sample series: {sample_fit}" in texts, texts
            assert "ratio^" in texts, texts
            assert f"{sample_fit} ratio" in texts, texts
            assert "0.6 ± 0.015" in texts, texts
            leg_texts = [t.get_text() for t in ax.get_legend().get_texts()]
            assert f"{sample_fit} fit" in leg_texts, leg_texts


def run():
    checks = [
        _check_ratio_mode,
        _check_mean_and_grid_mode,
        _check_legacy_lanes_and_non_ascii_warning,
        _check_cli_and_errors,
        _check_extrapolated_styling_and_footer,
        _check_power_and_log_log_ratio_mode,
    ]
    for fn in checks:
        fn()
    print(f"test_plot_quant_acceptance {len(checks)}/{len(checks)} 通过")
    return len(checks)


if __name__ == "__main__":
    run()
