# -*- coding: utf-8 -*-
"""ep-adl.2：重叠峰簇的多高斯解卷积（`split="gaussian"`，纯标准库）。

两层验证：

1. 直接对**解析**高斯叠成的墨量调用 `densitometry.deconv.fit_gaussians`，检查 μ / σ /
   振幅 / 面积 / r² 的回收精度（面积对照 A·σ·√(2π)，双峰、三峰、大峰 + 小肩峰）。
2. 走公开的 `densitometry.measure(..., split="gaussian")`，检查 dens.json 的
   `deconv` 元数据、`deconv_gaussian` / `deconv_fallback` 标签、面积因子缩放、坏拟合
   回退，以及默认 `split="valley"` 的完全向后兼容；最后在真实报告上用
   `profiles.call_bands` 重叫带，对比 lane 1–5 的谷底 / 高斯面积。

合成 report 的 fixture 与 ep-adl.1 的 `test_peak_cluster_auc.py` 共用（同一套 y 网格 /
灰度量化），断言只看公开字段。
"""
import copy
import json
import math
import os
import warnings

import pytest

os.environ.setdefault("MPLBACKEND", "Agg")

from epcraft import densitometry
from epcraft.densitometry.bands import smooth
from epcraft.densitometry.deconv import fit_gaussians
from epcraft.gel import profiles

from .test_peak_cluster_auc import DY, _report

ANALYTIC = math.sqrt(2.0 * math.pi)   # A·σ·√(2π)

# 真实报告（不在仓库里；本机没有时跳过，不伪造成可通过）。
REAL_REPORT = ("/Users/maxim/Documents/Lab/zsqlab_10_gammaPFD-Fiber_2026.06.25/"
               "Docs_zsqlab_10/Logs/2026/11/26/Purification-022/assets/"
               "Purification-022_wb-sample.mw.json")


# ---------------------------------------------------------------- helpers

def _trace(components, y0=2.4, y1=4.2, step=0.005):
    """解析墨量：components = [(amplitude, mu_cm, sigma_cm)]，无基线、无量化。"""
    n = int(round((y1 - y0) / step)) + 1
    y = [y0 + k * step for k in range(n)]
    ink = [sum(a * math.exp(-0.5 * ((yy - m) / s) ** 2) for a, m, s in components)
           for yy in y]
    return y, ink


def _bands_of(dens, lane_no=0):
    return dens["lanes"][lane_no]["bands"]


def _analytic_error(area, amp, sigma):
    return area / (amp * sigma * ANALYTIC) - 1.0


# ---------------------------------------------------------------- 1) 直接拟合：精确回收

def test_fit_doublet_recovers_parameters_and_areas():
    comps = [(40.0, 3.00, 0.09), (26.0, 3.26, 0.11)]
    y, ink = _trace(comps)
    fit = fit_gaussians(y, ink, 2.55, 3.85,
                        [c[1] for c in comps], [2.3548 * c[2] for c in comps])
    assert fit["model"] == "gaussian"
    assert fit["converged"] is True
    assert fit["r2"] > 0.999999 and fit["rmse"] < 1e-3, fit
    assert len(fit["components"]) == 2
    for comp, (amp, mu, sig) in zip(fit["components"], comps):
        assert abs(comp["amplitude"] - amp) <= 0.005 * amp, comp
        assert abs(comp["mu_cm"] - mu) <= 1e-3, comp
        assert abs(comp["sigma_cm"] - sig) <= 0.002, comp
        assert abs(_analytic_error(comp["area"], amp, sig)) <= 0.002, comp
    # 两分量面积之和 = 拟合曲线在扩展网格上的积分（守恒，误差只来自 ±4σ 尾部）
    total = sum(c["area"] for c in fit["components"])
    assert abs(total - sum(a * s * ANALYTIC for a, _m, s in comps)) <= 0.01 * total


def test_fit_triple_with_shoulder_recovers_parameters():
    comps = [(35.0, 3.00, 0.08), (30.0, 3.20, 0.09), (20.0, 3.42, 0.10)]
    y, ink = _trace(comps)
    fit = fit_gaussians(y, ink, 2.70, 3.80,
                        [c[1] for c in comps], [2.3548 * c[2] for c in comps])
    assert fit["converged"] is True and fit["r2"] > 0.999999, fit
    for comp, (amp, mu, sig) in zip(fit["components"], comps):
        assert abs(comp["amplitude"] - amp) <= 0.01 * amp, comp
        assert abs(comp["mu_cm"] - mu) <= 2e-3, comp
        assert abs(comp["sigma_cm"] - sig) <= 0.003, comp
        assert abs(_analytic_error(comp["area"], amp, sig)) <= 0.005, comp


def test_fit_area_factor_scales_areas_not_shape():
    comps = [(40.0, 3.00, 0.09), (26.0, 3.26, 0.11)]
    y, ink = _trace(comps)
    plain = fit_gaussians(y, ink, 2.55, 3.85, [3.0, 3.26], [2.3548 * 0.09, 2.3548 * 0.11])
    warped = fit_gaussians(y, ink, 2.55, 3.85, [3.0, 3.26], [2.3548 * 0.09, 2.3548 * 0.11],
                           area_factor=[2.0] * len(y))
    assert warped["r2"] == pytest.approx(plain["r2"], abs=1e-12)
    assert warped["rmse"] == pytest.approx(plain["rmse"], abs=1e-12)
    for a, b in zip(plain["components"], warped["components"]):
        assert b["amplitude"] == pytest.approx(a["amplitude"], rel=1e-12)
        assert b["mu_cm"] == pytest.approx(a["mu_cm"], abs=1e-12)
        assert b["sigma_cm"] == pytest.approx(a["sigma_cm"], rel=1e-12)
        assert b["area"] == pytest.approx(2.0 * a["area"], rel=1e-9)


# ---------------------------------------------------------------- 2) measure 集成：比谷底准

def test_measure_gaussian_beats_valley_on_big_peak_plus_shoulder():
    bands = [(3.00, 60.0, 0.10), (3.22, 12.0, 0.08)]
    rep = _report([{"label": "S1", "bands": bands}])
    valley = densitometry.measure(rep)
    gauss = densitometry.measure(rep, split="gaussian")
    assert gauss["params"]["split"] == "gaussian"
    vb, gb = _bands_of(valley), _bands_of(gauss)
    assert any("deconv_gaussian" in b["notes"] for b in gb)
    for k, ((_c, amp, sig), bv, bg) in enumerate(zip(bands, vb, gb)):
        assert bg["cluster"]["id"] == bv["cluster"]["id"] == 1
        dec = bg["deconv"]
        assert dec["model"] == "gaussian"
        assert dec["r2"] >= 0.999, dec
        assert abs(dec["amplitude"] - amp) <= 0.02 * amp, dec
        assert abs(dec["mu_cm"] - _c) <= 0.005, dec
        assert abs(dec["sigma_cm"] - sig) <= 0.01 * sig, dec
        # 高斯面积比谷底竖直分割更接近解析值（肩峰处谷底会吃掉主峰尾巴）
        g_err = _analytic_error(bg["area_flank"], amp, sig)
        v_err = _analytic_error(bv["area_flank"], amp, sig)
        assert abs(g_err) <= 0.02, (k, g_err, bg)
        assert abs(g_err) <= 0.5 * abs(v_err), (k, g_err, v_err)
        assert abs(v_err) >= 0.05, (k, v_err)
    # 每条带面积 = 分量积分；车道总面积 = 各带面积之和
    assert gauss["lanes"][0]["area_flank"] == pytest.approx(
        sum(b["area_flank"] for b in gb), abs=2e-3)
    # 同一个峰簇里两带共享一份 r² 与同一条外侧 flank 基线
    assert gb[0]["deconv"]["r2"] == gb[1]["deconv"]["r2"]
    assert gb[0]["ramp"] == gb[1]["ramp"]
    notes = " ".join(gauss["notes"])
    assert "r²" in notes and "高斯解卷积" in notes
    # 峰顶被现有启发式判成 flat_top → 必须给出"高斯假定未饱和"的中文提醒
    assert any("饱和" in n for n in gauss["notes"])


def test_measure_gaussian_triplet_area_conservation():
    bands = [(3.00, 35.0, 0.08), (3.20, 30.0, 0.09), (3.42, 20.0, 0.10)]
    rep = _report([{"label": "S1", "bands": bands}])
    valley = densitometry.measure(rep)
    gauss = densitometry.measure(rep, split="gaussian")
    vb, gb = _bands_of(valley), _bands_of(gauss)
    assert [b["cluster"]["size"] for b in gb] == [3, 3, 3]
    assert all(b["deconv"]["r2"] >= 0.999 for b in gb)
    for (_c, amp, sig), bg in zip(bands, gb):
        assert abs(_analytic_error(bg["area_flank"], amp, sig)) <= 0.02, bg
    # 三条带的面积之和 = 车道面积；且每个面积都是正的
    assert all(b["area_flank"] > 0.0 for b in gb)
    assert gauss["lanes"][0]["area_flank"] == pytest.approx(
        sum(b["area_flank"] for b in gb), abs=2e-3)
    # 谷底面积在同一峰簇里通常明显偏（三峰重叠更糟），高斯面积不改变车道总墨量太多
    assert abs(gauss["lanes"][0]["area_flank"] - valley["lanes"][0]["area_flank"]) \
        <= 0.05 * valley["lanes"][0]["area_flank"]


def test_measure_gaussian_scales_with_area_factor():
    bands = [(3.00, 40.0, 0.09), (3.26, 26.0, 0.11)]
    plain = densitometry.measure(_report([{"label": "S1", "bands": bands}]),
                                 split="gaussian")
    doubled = densitometry.measure(_report([{"label": "S1", "area_factor": 2.0,
                                             "bands": bands}]), split="gaussian")
    for a, b in zip(_bands_of(plain), _bands_of(doubled)):
        assert b["area_flank"] == pytest.approx(2.0 * a["area_flank"], abs=2e-2)
        assert b["deconv"]["area_valley"] == pytest.approx(
            2.0 * a["deconv"]["area_valley"], abs=2e-2)
        # 拟合本身在未加权的墨量上做，形状参数与 r² 不随 Jacobian 改变
        assert b["deconv"]["amplitude"] == pytest.approx(a["deconv"]["amplitude"], abs=0.01)
        assert b["deconv"]["mu_cm"] == pytest.approx(a["deconv"]["mu_cm"], abs=1e-4)
        assert b["deconv"]["sigma_cm"] == pytest.approx(a["deconv"]["sigma_cm"], abs=1e-4)
        assert b["deconv"]["r2"] == pytest.approx(a["deconv"]["r2"], abs=1e-4)
        assert "warped" in b["notes"]
    assert doubled["lanes"][0]["area_flank"] == pytest.approx(
        2.0 * plain["lanes"][0]["area_flank"], abs=2e-2)


# ---------------------------------------------------------------- 3) 坏拟合安全回退

def _ripple_report():
    """峰簇区间内是一条方波似的振荡墨量：两个高斯不可能拟合 → r² 远低于 0.80。"""
    rep = _report([{"label": "S1", "bands": [(2.90, 40.0, 0.08), (3.30, 40.0, 0.08)]}])
    lane = rep["lanes"][0]
    y, gray = lane["profile"]["y_cm"], lane["profile"]["gray"]
    for k, yy in enumerate(y):
        if 2.80 <= yy <= 3.50:
            ink = 32.0 + 25.0 * math.sin(2.0 * math.pi * (yy - 2.80) / 0.12)
            gray[k] = round(200.0 - ink, 2)
    return rep


def test_poor_fit_falls_back_to_valley_area():
    rep = _ripple_report()
    valley = densitometry.measure(rep)
    gauss = densitometry.measure(rep, split="gaussian")
    vb, gb = _bands_of(valley), _bands_of(gauss)
    assert [b["area_flank"] for b in gb] == [b["area_flank"] for b in vb]
    assert gauss["lanes"][0]["area_flank"] == valley["lanes"][0]["area_flank"]
    for b in gb:
        assert "deconv_fallback" in b["notes"]
        assert "deconv_gaussian" not in b["notes"]
        assert "deconv" not in b
        assert "split_valley_down" in b["notes"] or "split_valley_up" in b["notes"]
    note = [n for n in gauss["notes"] if "回退" in n]
    assert note, gauss["notes"]
    assert "r²" in note[0] and "0.80" in note[0], note


def test_invalid_split_raises_value_error():
    rep = _report([{"label": "S1", "bands": [(3.0, 20.0, 0.08)]}])
    with pytest.raises(ValueError, match="split"):
        densitometry.measure(rep, split="quadratic")
    with pytest.raises(ValueError, match="split"):
        densitometry.measure(rep, split=None)


# ---------------------------------------------------------------- 4) 向后兼容

def test_default_split_is_unsplit_valley_output():
    rep = _report([
        {"label": "S1", "slope": 8.0, "sag": 6.0, "sag_width": 0.22,
         "bands": [(3.00, 40.0, 0.09), (3.26, 26.0, 0.11)]},
        {"label": "S2", "bands": [(1.40, 18.0, 0.06)]},
    ])
    default = densitometry.measure(rep)
    explicit = densitometry.measure(rep, split="valley")
    assert json.dumps(default, sort_keys=True) == json.dumps(explicit, sort_keys=True)
    assert "split" not in default["params"]
    for lane in default["lanes"]:
        for band in lane["bands"]:
            assert "deconv" not in band
            assert not [n for n in band["notes"] if n.startswith("deconv_")]


def test_gaussian_split_leaves_single_band_lanes_untouched():
    rep = _report([
        {"label": "S1", "bands": [(1.40, 18.0, 0.06)]},
        {"label": "S2", "bands": [(3.00, 40.0, 0.09), (3.26, 26.0, 0.11)]},
    ])
    valley = densitometry.measure(rep)
    gauss = densitometry.measure(rep, split="gaussian")
    assert gauss["lanes"][0] == valley["lanes"][0]      # 单带泳道逐位不变
    assert "deconv" not in _bands_of(gauss, 0)[0]
    assert any("deconv" in b for b in _bands_of(gauss, 1))


# ---------------------------------------------------------------- 5) 可视化

def test_plot_bands_overlays_gaussian_component(tmp_path):
    dens_plot = pytest.importorskip("epcraft.plotting")
    rep = _report([
        {"label": "S1", "slope": 8.0, "sag": 6.0, "sag_width": 0.22,
         "bands": [(3.00, 40.0, 0.09), (3.26, 26.0, 0.11)]},
        {"label": "S2", "bands": [(3.00, 35.0, 0.08), (3.20, 30.0, 0.09), (3.42, 20.0, 0.10)]},
    ])
    dens = densitometry.measure(rep, split="gaussian")
    assert all("deconv" in b for b in _bands_of(dens, 0))
    out = tmp_path / "bands-deconv.png"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        dens_plot.plot_bands(dens, str(out))
    assert out.is_file() and out.stat().st_size > 0
    assert not [w for w in caught if issubclass(w.category, (UserWarning, RuntimeWarning))], \
        [str(w.message) for w in caught]
    from matplotlib import image as mpimg
    img = mpimg.imread(str(out))
    assert img.ndim == 3 and img.shape[0] > 100 and img.shape[1] > 100, img.shape
    # 分组叠加里不画分量曲线，但仍要能渲染（同一峰簇逐带）
    out2 = tmp_path / "bands-deconv-grouped.png"
    dens_plot.plot_bands(dens, str(out2), groups=[("cluster", [(1, 1), (1, 2)])])
    assert out2.is_file() and out2.stat().st_size > 0


def test_gaussian_overlay_curve_follows_fitted_component():
    """单带面板里的虚线分量曲线 = A·exp(-(y-μ)²/(2σ²))，跨 [μ-3.5σ, μ+3.5σ] 且被面板裁切。"""
    from epcraft.plotting.bands import _draw_gaussian_component
    dec = {"model": "gaussian", "amplitude": 26.0, "mu_cm": 3.26, "sigma_cm": 0.11}
    calls = []

    class _Ax(object):
        def plot(self, xs, ys, **kw):
            calls.append((list(xs), list(ys), kw))

    tr = {"deconv": dec}
    _draw_gaussian_component(_Ax(), tr, "#123456", (2.4, 4.2))
    assert len(calls) == 1
    gx, gy, kw = calls[0]
    assert kw["linestyle"] == (0, (4, 2)) and kw["linewidth"] == 1.15
    assert gx[0] == pytest.approx(3.26 - 3.5 * 0.11, abs=1e-9)
    assert gx[-1] == pytest.approx(3.26 + 3.5 * 0.11, abs=1e-9)
    for x, v in zip(gx, gy):
        assert v == pytest.approx(26.0 * math.exp(-0.5 * ((x - 3.26) / 0.11) ** 2), rel=1e-12)
    assert max(gy) == pytest.approx(26.0, rel=1e-3)
    # 面板比 ±3.5σ 更窄时按面板裁切
    calls[:] = []
    _draw_gaussian_component(_Ax(), tr, "#123456", (3.25, 3.27))
    assert calls[0][0][0] == pytest.approx(3.25) and calls[0][0][-1] == pytest.approx(3.27)
    # 残缺 / 非高斯 deconv 一律跳过，不抛异常
    for bad in ({}, {"model": "lorentz"}, {"model": "gaussian", "amplitude": "x"},
                {"model": "gaussian", "amplitude": 0.0, "mu_cm": 3.2, "sigma_cm": 0.1},
                {"model": "gaussian", "amplitude": 5.0, "mu_cm": float("nan"),
                 "sigma_cm": 0.1}):
        calls[:] = []
        _draw_gaussian_component(_Ax(), {"deconv": bad}, "#000000", (2.4, 4.2))
        assert calls == [], bad


# ---------------------------------------------------------------- 6) 真实报告（lane 1–5）

def _real_report_with_called_bands():
    with open(REAL_REPORT, encoding="utf-8") as fh:
        report = json.load(fh)
    report = copy.deepcopy(report)
    ppc = float(report["gel"]["px_per_cm"])
    for lane in report["lanes"]:
        prof = lane["profile"]
        y = [float(v) for v in prof["y_cm"]]
        gray = [float(v) for v in prof["gray"]]
        base = [float(v) for v in prof["baseline"]]
        half = max(1, int(round(densitometry.SMOOTH_CM / (y[1] - y[0]))))
        sm = smooth([b - g for b, g in zip(base, gray)], half)
        called, _noise = profiles.call_bands(y, gray, sm, ppc)
        lane["bands"] = [{"index": k + 1, "y_cm": c["y_cm"], "width_cm": c["width_cm"],
                          "prominence": c["prominence"], "strongest": k == 0, "mw_kda": None}
                         for k, c in enumerate(called)]
        lane["bands"].sort(key=lambda b: b["y_cm"])
    return report


@pytest.mark.skipif(not os.path.isfile(REAL_REPORT), reason="真实 wb-sample 报告不在本机")
def test_real_wb_sample_lane1to5_valley_vs_gaussian():
    report = _real_report_with_called_bands()
    valley = densitometry.measure(report)
    gauss = densitometry.measure(report, split="gaussian")
    rows = []
    deconvolved_clusters = 0
    for lv, lg in zip(valley["lanes"][:5], gauss["lanes"][:5]):
        rows.append((lv["lane"], lv["area_flank"], lg["area_flank"]))
        for bv, bg in zip(lv["bands"], lg["bands"]):
            size = bv.get("cluster", {}).get("size", 1)
            dec = bg.get("deconv")
            if dec is not None:
                deconvolved_clusters += 1
                assert "deconv_gaussian" in bg["notes"]
                assert dec["r2"] >= 0.95, (bg["index"], dec)
                assert dec["area_valley"] == pytest.approx(bv["area_flank"], abs=1e-3)
            else:
                # 单带（或回退）带区面积必须与谷底完全一致
                assert bg["area_flank"] == bv["area_flank"], (bg["index"], bv, bg)
                if size == 1:
                    assert "deconv_fallback" not in bg["notes"]
        assert lg["area_flank"] == pytest.approx(
            sum(b["area_flank"] for b in lg["bands"]), abs=2e-3)
    # lane 1–3 的 0.8–1.0 cm 双带峰簇应当被解卷积（lane 4–5 是分离单带）
    assert deconvolved_clusters >= 4, rows
    for lane, v_area, g_area in rows:
        assert abs(g_area - v_area) <= 0.05 * max(v_area, 1e-9), (lane, v_area, g_area)
    # 报告数值（pytest -s 可见；失败时也在断言消息里）
    print("\nreal wb-sample lane 1-5: valley vs gaussian areas")
    for lane, v_area, g_area in rows:
        print("  lane %2d  valley %7.3f  gaussian %7.3f" % (lane, v_area, g_area))
    for lane in gauss["lanes"][:5]:
        for band in lane["bands"]:
            if "deconv" in band:
                dec = band["deconv"]
                print("  lane %2d band %d (y=%.4f): r²=%.4f  mu=%.4f  sigma=%.4f  "
                      "area_valley=%.3f -> area=%.3f"
                      % (lane["lane"], band["index"], band["y_cm"], dec["r2"],
                         dec["mu_cm"], dec["sigma_cm"], dec["area_valley"],
                         band["area_flank"]))


def test_cli_measure_split_gaussian(tmp_path):
    """CLI `epcraft dens measure --split gaussian` wires through to measure() and dens.json."""
    from epcraft import cli

    rep_path = tmp_path / "fig.mw.json"
    out_path = tmp_path / "fig.gauss.dens.json"
    report = _report([{"bands": [(3.0, 40.0, 0.10), (3.26, 26.0, 0.09)]}])
    report.setdefault("window", {"top_cm": 0.15, "bottom_cm": 6.0})
    rep_path.write_text(json.dumps(report), encoding="utf-8")

    rc = cli.main(["dens", "measure", str(rep_path), "--split", "gaussian", "--out", str(out_path)])
    assert rc == 0
    dens = json.loads(out_path.read_text(encoding="utf-8"))
    assert dens["params"]["split"] == "gaussian"
    bands = dens["lanes"][0]["bands"]
    assert len(bands) == 2
    assert all("deconv" in b and "deconv_gaussian" in b["notes"] for b in bands)

