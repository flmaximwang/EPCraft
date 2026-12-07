# -*- coding: utf-8 -*-
"""ep-adl.1：重叠相邻峰 → 峰簇共享外侧 flank 基线 + 真实谷底分割（AUC 回归）。

被测量的实现是纯标准库的 `epcraft.densitometry.measure`；绘图用可选的 matplotlib
（`epcraft.plotting.plot_bands`），渲染测试用 Agg 后端。

fixture 直接构造 report v2 字典：y 网格 0.01 cm / 6 cm，gray = 平背景 + 斜率 − Σ Gauss，
top-hat 基线刻意在峰簇下方"塌陷"（模拟形态学 top-hat 在密集多峰区域比真实背景暗
25–40 灰度），这样共享外侧 flank 基线必须依赖两侧真实背景，而不能用塌陷的 top-hat。

断言只读公开的 dens.json 字段（area_flank / window_flank / ramp / notes / cluster），
不复制实现里的任何私有函数。
"""
import importlib
import json
import math
import os
import warnings
from unittest import mock

import pytest

os.environ.setdefault("MPLBACKEND", "Agg")

from epcraft import densitometry
from epcraft.densitometry.bands import smooth
from epcraft.gel import profiles

# `epcraft.densitometry.measure` 是 facade 上的同名函数，模块本身要用 importlib 取。
_MM = importlib.import_module("epcraft.densitometry.measure")

SIGMA_K = 2.3548          # width_cm = 2.3548 σ（半高全宽 / σ）
DY = 0.01                 # cm / 行
HEIGHT = 6.0              # cm


# ---------------------------------------------------------------- fixture

def _report(lanes):
    """内存 report v2：lanes 为 dict 列表。

    spec 键：bands [(y_cm, 振幅, σ)]；bg（默认 200）；slope（灰度/cm，默认 0）；
    sag / sag_width（top-hat 塌陷深度与宽度，默认 0 / 0.30）、area_factor（默认 1.0）。
    gray = bg + slope·y − Σ Gauss；top-hat 基线 = bg + slope·y − sag·max(峰包络)。
    """
    y = [round(k * DY, 4) for k in range(int(round(HEIGHT / DY)))]
    out = []
    for no, spec in enumerate(lanes, 1):
        spec = dict(spec)
        bands = spec.get("bands") or []
        bg = float(spec.get("bg", 200.0))
        slope = float(spec.get("slope", 0.0))
        sag = float(spec.get("sag", 0.0))
        sag_w = float(spec.get("sag_width", 0.30))
        af = spec.get("area_factor", 1.0)
        af_list = None if af is None else ([float(af)] * len(y) if isinstance(af, (int, float))
                                          else [float(v) for v in af])
        gray, base, ink = [], [], []
        for yy in y:
            g = bg + slope * yy
            tot = 0.0
            dip = 0.0
            for c, amp, sig in bands:
                tot += amp * math.exp(-0.5 * ((yy - c) / sig) ** 2)
                dip = max(dip, math.exp(-0.5 * ((yy - c) / sag_w) ** 2))
            gray.append(round(g - tot, 2))
            base.append(round(g - sag * dip, 2))
            ink.append(round(tot, 2))
        profile = {"y_cm": y, "gray": gray, "baseline": base, "ink": ink}
        if af_list is not None:
            profile["area_factor"] = af_list
        out.append({
            "lane": no,
            "label": spec.get("label", ""),
            "marker": False,
            "trimmed": False,
            "notes": [],
            "profile": profile,
            "bands": [{"index": k + 1, "y_cm": c, "width_cm": round(SIGMA_K * s, 4),
                       "prominence": amp, "strongest": k == 0, "mw_kda": None}
                      for k, (c, amp, s) in enumerate(bands)],
        })
    return {"version": 2, "kind": "ep-craft-gel-report", "units": {},
            "gel": {"px_per_cm": 1.0 / DY, "height_cm": HEIGHT}, "lanes": out}


def _truth(bands):
    """解析面积 Σ A·σ·√(2π)。"""
    return sum(a * s * math.sqrt(2.0 * math.pi) for _c, a, s in bands)


def _ramp_at(ramp, x):
    (x0, g0), (x1, g1) = ramp["left"], ramp["right"]
    if x <= x0:
        return g0
    if x >= x1:
        return g1
    return g0 + (g1 - g0) * (x - x0) / (x1 - x0)


def _cluster_window_area(lane, ramp, lo, hi, af=None):
    """共享 ramp 在 [lo, hi] 上的 ink 积分（独立复算，用于面积守恒）。"""
    y, gray = lane["profile"]["y_cm"], lane["profile"]["gray"]
    total = 0.0
    for k, yy in enumerate(y):
        if lo - 1e-9 <= yy <= hi + 1e-9:
            w = max(0.0, _ramp_at(ramp, yy) - gray[k])
            total += w * (af[k] if af else 1.0)
    return total * DY


def _shared_ink_min_row(lane, ramp, lo, hi):
    """共享校正 ink 的平滑最小值行（6·half+1=7 行均值，与 measure 的 smooth_cm 一致）。"""
    y, gray = lane["profile"]["y_cm"], lane["profile"]["gray"]
    af = lane["profile"].get("area_factor")
    ink = [_ramp_at(ramp, yy) - gray[k] for k, yy in enumerate(y)]
    if af:
        ink = [ink[k] * af[k] for k in range(len(ink))]
    half = max(1, int(round(densitometry.SMOOTH_CM / DY)))
    sm = smooth(ink, half)
    rows = [i for i, yy in enumerate(y) if lo - 1e-9 <= yy <= hi + 1e-9]
    iv = min(rows, key=lambda i: sm[i])
    return y[iv]


def _legacy_measure(report):
    """把实现里的峰簇发现降级为"每条带单独一簇"= 旧版逐带中点行为。"""
    identity = lambda y, band_ys, sm, min_ink: [[i] for i in range(len(band_ys))]
    with mock.patch.object(_MM, "peak_clusters", identity):
        return densitometry.measure(report)


def _bands_of(dens, lane_no=0):
    return dens["lanes"][lane_no]["bands"]


# ---------------------------------------------------------------- 1) 单峰 / 分离峰完全向后兼容

def test_single_band_matches_legacy_exactly():
    rep = _report([{"label": "S1", "slope": 8.0, "bands": [(3.0, 30.0, 0.03)]}])
    new = densitometry.measure(rep)
    old = _legacy_measure(rep)
    assert json.dumps(new, sort_keys=True) == json.dumps(old, sort_keys=True)
    band = _bands_of(new)[0]
    assert "cluster" not in band, band
    assert "cluster_baseline" not in band["notes"], band["notes"]
    assert abs(band["area_flank"] - 2.249) < 0.01, band["area_flank"]
    assert band["window_flank"] == [2.91, 3.09], band["window_flank"]


def test_well_separated_bands_match_legacy_and_each_other():
    rep = _report([{"label": "S1", "slope": 8.0,
                    "bands": [(2.6, 30.0, 0.03), (3.0, 30.0, 0.03)]}])
    new = densitometry.measure(rep)
    old = _legacy_measure(rep)
    assert json.dumps(new, sort_keys=True) == json.dumps(old, sort_keys=True)
    b1, b2 = _bands_of(new)
    for band in (b1, b2):
        assert "cluster" not in band, band
        assert abs(band["area_flank"] - 2.249) < 0.01, band["area_flank"]
    assert b1["window_flank"] == [2.51, 2.69], b1["window_flank"]
    assert b2["window_flank"] == [2.91, 3.09], b2["window_flank"]
    assert b1["window_flank"][1] < b2["window_flank"][0], (b1, b2)


# ---------------------------------------------------------------- 2) 重叠双峰：共享外侧 flank + 真实谷底

def test_overlapping_doublet_shared_flank_and_valley_split():
    bands = [(3.0, 40.0, 0.09), (3.26, 26.0, 0.09)]
    rep = _report([{"label": "S1", "slope": 8.0, "sag": 6.0,
                    "sag_width": 0.22, "bands": bands}])
    dens = densitometry.measure(rep)
    lane = rep["lanes"][0]
    b1, b2 = _bands_of(dens)
    assert b1["cluster"]["size"] == 2 and b2["cluster"]["size"] == 2
    assert b1["cluster"]["id"] == b2["cluster"]["id"] == 1
    for band in (b1, b2):
        assert "cluster_baseline" in band["notes"], band["notes"]
        assert band.get("cluster"), band
    assert "split_valley_down" in b1["notes"], b1["notes"]
    assert "split_valley_up" in b2["notes"], b2["notes"]
    assert b1["window_flank"][1] == b2["window_flank"][0], (b1["window_flank"], b2["window_flank"])
    assert b1["cluster"]["window"] == b2["cluster"]["window"], (b1["cluster"], b2["cluster"])
    assert abs(b1["cluster"]["window"][0] - 2.76) <= 0.02, b1["cluster"]
    assert abs(b1["cluster"]["window"][1] - 3.47) <= 0.02, b1["cluster"]

    # 共享 ramp 贴近两侧真实背景（斜率 8/cm），而不是塌陷 6 灰度的 top-hat 基线
    ramp = b1["ramp"]
    for point in ("left", "right"):
        x, g = ramp[point]
        assert abs(g - (200.0 + 8.0 * x)) <= 1.5, (point, ramp)
    sagged = 200.0 + 8.0 * 3.16 - 6.0        # 谷底处 top-hat 塌陷基线
    assert _ramp_at(ramp, 3.16) - sagged >= 3.0, (ramp, sagged)

    # 分割在共享校正 ink 的真实最低行（3.16），不是几何中点（3.13）
    split = b1["window_flank"][1]
    valley = _shared_ink_min_row(lane, ramp, 3.0, 3.26)
    assert abs(split - valley) <= 1e-9, (split, valley)
    assert abs(split - 3.13) > 0.01, split
    assert b1["cluster"]["valley_ratio_down"] == b2["cluster"]["valley_ratio_up"]

    # 严格面积守恒：Σ 各带 area_flank == 共享 ramp 在簇窗口上的积分
    total = b1["area_flank"] + b2["area_flank"]
    area = _cluster_window_area(lane, ramp, *b1["cluster"]["window"])
    assert abs(total - area) < 1e-2, (total, area)
    # 与解析面积相比只少掉窗口外的尾部（< 6 %）
    assert abs(total - _truth(bands)) / _truth(bands) < 0.06, (total, _truth(bands))

    # 中文峰簇注释：共享外侧基线 + 谷底竖直分割
    notes = [n for n in dens["notes"] if "峰簇" in n]
    assert len(notes) == 1, dens["notes"]
    assert "共用" in notes[0] and "谷底" in notes[0] and "3.16" in notes[0], notes[0]


def test_triplet_two_valleys_and_conservation():
    bands = [(2.9, 30.0, 0.09), (3.14, 26.0, 0.09), (3.38, 20.0, 0.09)]
    rep = _report([{"label": "S1", "slope": 8.0, "sag": 6.0,
                    "sag_width": 0.22, "bands": bands}])
    dens = densitometry.measure(rep)
    lane = rep["lanes"][0]
    b1, b2, b3 = _bands_of(dens)
    assert [b["cluster"]["size"] for b in (b1, b2, b3)] == [3, 3, 3]
    assert b1["window_flank"][1] == b2["window_flank"][0]
    assert b2["window_flank"][1] == b3["window_flank"][0]
    assert abs(b1["window_flank"][1] - 3.03) <= 1e-9, b1["window_flank"]
    assert abs(b2["window_flank"][1] - 3.28) <= 1e-9, b2["window_flank"]
    for band, up, down in ((b1, None, 0.859), (b2, 0.859, 0.916), (b3, 0.916, None)):
        got_up, got_down = band["cluster"]["valley_ratio_up"], band["cluster"]["valley_ratio_down"]
        if up is None:
            assert got_up is None, band["cluster"]
        else:
            assert abs(got_up - up) <= 0.01, band["cluster"]
        if down is None:
            assert got_down is None, band["cluster"]
        else:
            assert abs(got_down - down) <= 0.01, band["cluster"]
        assert "cluster_baseline" in band["notes"], band["notes"]
    for band in (b2, b3):
        assert "split_valley_up" in band["notes"], band["notes"]
    for band in (b1, b2):
        assert "split_valley_down" in band["notes"], band["notes"]

    total = sum(b["area_flank"] for b in (b1, b2, b3))
    area = _cluster_window_area(lane, b1["ramp"], *b1["cluster"]["window"])
    assert abs(total - area) < 1e-2, (total, area)
    assert abs(total - _truth(bands)) / _truth(bands) < 0.08, (total, _truth(bands))
    notes = [n for n in dens["notes"] if "峰簇" in n]
    assert notes and "3.03" in notes[0] and "3.28" in notes[0], notes


def test_unresolved_pair_splits_at_ink_minimum_gracefully():
    """1σ 间距：峰间 ink 不回落，谷底就是 [两带行] 内 ink 最低行（端点），不崩、不丢面积。"""
    bands = [(3.0, 30.0, 0.06), (3.06, 30.0, 0.06)]
    rep = _report([{"label": "S1", "bands": bands}])
    dens = densitometry.measure(rep)
    lane = rep["lanes"][0]
    b1, b2 = _bands_of(dens)
    assert b1["cluster"]["size"] == b2["cluster"]["size"] == 2
    split = b1["window_flank"][1]
    assert split == b2["window_flank"][0], (b1, b2)
    ramp = b1["ramp"]
    assert abs(split - _shared_ink_min_row(lane, ramp, 3.0, 3.06)) <= 1e-9, split
    total = b1["area_flank"] + b2["area_flank"]
    area = _cluster_window_area(lane, ramp, *b1["cluster"]["window"])
    assert abs(total - area) < 1e-2, (total, area)


# ---------------------------------------------------------------- 3) 相邻非簇带不被侵入

def test_cluster_outer_limit_never_enters_neighbour_band():
    rep = _report([{"label": "S1", "slope": 6.0, "sag": 3.0,
                    "bands": [(2.2, 30.0, 0.06), (3.0, 40.0, 0.09), (3.26, 26.0, 0.09)]}])
    dens = densitometry.measure(rep)
    lone, b1, b2 = _bands_of(dens)
    mid = (2.2 + 3.0) / 2.0
    assert "cluster" not in lone, lone
    assert "cluster_baseline" not in lone["notes"], lone["notes"]
    assert lone["window_flank"][1] <= mid + 1e-9, lone["window_flank"]
    assert b1["cluster"]["window"][0] >= mid - 1e-9, b1["cluster"]
    assert b1["cluster"]["size"] == 2
    assert abs((b1["area_flank"] + b2["area_flank"])
               - _cluster_window_area(rep["lanes"][0], b1["ramp"], *b1["cluster"]["window"])) < 1e-2


# ---------------------------------------------------------------- 4) 浓度序列：主峰面积严格单调

def test_concentration_series_main_peak_area_strictly_monotonic():
    lanes = []
    scales = (1, 2, 4, 8, 16)
    for scale in scales:
        sig = 0.085 * (1.0 + 0.02 * math.log2(scale))    # 上样越多，峰略展宽
        lanes.append({"label": "%dx" % scale, "slope": 6.0, "sag": 4.0, "sag_width": 0.25,
                      "bands": [(3.0, 20.0 * scale, sig), (3.26, 13.0 * scale, sig)]})
    dens = densitometry.measure(_report(lanes))
    mains = []
    for lane in dens["lanes"]:
        bands = lane["bands"]
        assert [b["cluster"]["size"] for b in bands] == [2, 2], bands
        for band in bands:
            ratio = band["cluster"]["valley_ratio_down"]
            if ratio is None:
                ratio = band["cluster"]["valley_ratio_up"]
            assert ratio is None or 0.0 <= ratio <= 1.0, band["cluster"]
        mains.append(max(b["area_flank"] for b in bands))
    assert all(a < b for a, b in zip(mains, mains[1:])), mains
    # 16x 主峰面积应接近 16 倍 1x（同一基线族，允许 < 15 % 偏差）
    assert 13.0 < mains[-1] / mains[0] < 19.0, mains


# ---------------------------------------------------------------- 5) area_factor 参与峰簇积分

def test_cluster_areas_scale_with_area_factor():
    bands = [(3.0, 40.0, 0.09), (3.26, 26.0, 0.09)]
    base = _bands_of(densitometry.measure(_report([{"label": "S1", "bands": bands}])))
    doubled = _bands_of(densitometry.measure(_report([{"label": "S1", "area_factor": 2.0,
                                                       "bands": bands}])))
    for plain, scaled in zip(base, doubled):
        assert abs(scaled["area_flank"] - 2.0 * plain["area_flank"]) <= 2e-2, (plain, scaled)
        assert abs(scaled["peak_ink_flank"] - 2.0 * plain["peak_ink_flank"]) <= 0.05, (plain, scaled)
        assert "warped" in scaled["notes"], scaled["notes"]


# ---------------------------------------------------------------- 6) plot-bands 渲染

def test_plot_bands_clustered_report_renders_png(tmp_path):
    dens_plot = pytest.importorskip("epcraft.plotting")
    rep = _report([
        {"label": "S1", "slope": 8.0, "sag": 6.0, "sag_width": 0.22,
         "bands": [(3.0, 40.0, 0.09), (3.26, 26.0, 0.09)]},
        {"label": "S2", "slope": 8.0, "sag": 6.0, "sag_width": 0.22,
         "bands": [(2.9, 30.0, 0.09), (3.14, 26.0, 0.09), (3.38, 20.0, 0.09)]},
    ])
    dens = densitometry.measure(rep)
    assert any("split_valley_down" in b["notes"] for b in _bands_of(dens, 0))
    out = tmp_path / "bands-clustered.png"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        dens_plot.plot_bands(dens, str(out))
    assert out.is_file() and out.stat().st_size > 0
    assert not [w for w in caught if issubclass(w.category, (UserWarning, RuntimeWarning))], \
        [str(w.message) for w in caught]
    from matplotlib import image as mpimg
    img = mpimg.imread(str(out))
    assert img.ndim == 3 and img.shape[0] > 100 and img.shape[1] > 100, img.shape
    # 分组叠加（同一峰簇内逐带）仍可渲染
    out2 = tmp_path / "bands-grouped.png"
    dens_plot.plot_bands(dens, str(out2),
                         groups=[("cluster", [(1, 1), (1, 2)])])
    assert out2.is_file() and out2.stat().st_size > 0
