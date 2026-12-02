#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""胶面边界容差与重采样贴边（spec fix-anchor-boundary-and-locked-move §2.1 / §3.1）。

4 位小数舍入会把 `height_cm = 6.246850393700787` 的末锚点写成 `6.2469`（差 `4.96e-5 cm`）：
校验要放行这种舍入误差，重采样要把落在容差带里的坐标贴回 `[0, W] × [0, H]`，
而真正拖出胶面的锚点仍然必须报「出了胶面」。
"""

from epcraft.gel import lane_mapping as lm

W_CM = 9.0
H_CM = 6.246850393700787
K = 3
TOP = 0.5


def _seps(xs, bottom_y, k=K, top=TOP):
    """给定每条分隔线的 x 与末锚点 y，按 y 等距生成 k 个锚点。"""
    return [[(x, top + (bottom_y - top) * j / float(k - 1)) for j in range(k)]
            for x in xs]


def test_boundary_tolerance_constant():
    assert lm.BOUNDARY_TOL_CM == 1e-4
    assert lm.BOUNDARY_TOL_CM >= 5e-5, "必须覆盖 4 位小数的最大半步"


def test_rounded_bottom_passes_and_resample_clamps_to_height():
    # 6.246850393700787 + 4.96e-5 = 6.2468999937…，即导入时四舍五入的 6.2469
    bottom = H_CM + 4.96e-5
    seps = _seps((1.0, 4.0, 7.0), bottom)
    lm.check_source(seps, K, W_CM, H_CM)          # 舍入误差放行，不报「出了胶面」

    out = lm.resample_separators(seps, K, width_cm=W_CM, height_cm=H_CM)
    for sep in out:
        assert sep[-1][1] == H_CM, "末锚点要贴齐到 height_cm：%r" % (sep[-1],)
        assert all(0.0 <= x <= W_CM and 0.0 <= y <= H_CM for x, y in sep), sep

    rows = lm.seed_target_heights(out, K)
    assert rows[0] >= 0.0 and rows[-1] <= H_CM, rows
    assert all(b > a for a, b in zip(rows, rows[1:])), rows
    lm.check_targets(rows, K)


def test_bottom_beyond_tolerance_still_rejected_and_not_clamped():
    bottom = H_CM + 5e-3
    seps = _seps((1.0, 4.0, 7.0), bottom)
    try:
        lm.check_source(seps, K, W_CM, H_CM)
    except lm.LaneMappingError as e:
        assert "出了胶面" in str(e), str(e)
    else:
        raise AssertionError("y = height_cm + 5e-3 该被拒绝")

    # 容差带之外的值不许被钳位掩盖：重采样后仍然原样越界，校验照样拒绝
    out = lm.resample_separators(seps, K, width_cm=W_CM, height_cm=H_CM)
    assert out[0][-1][1] == bottom, out[0][-1]
    try:
        lm.check_source(out, K, W_CM, H_CM)
    except lm.LaneMappingError as e:
        assert "出了胶面" in str(e), str(e)
    else:
        raise AssertionError("重采样不能把真正越界的锚点洗白")


def test_rounded_x_edges_pass_and_resample_clamps_to_width():
    seps = _seps((-4e-5, 4.0, W_CM + 4e-5), H_CM - 0.5)
    lm.check_source(seps, K, W_CM, H_CM)

    # 不给尺寸时保持旧行为（不悄悄改坐标）
    raw = lm.resample_separators(seps, K)
    assert raw[0][0][0] == -4e-5 and raw[-1][0][0] == W_CM + 4e-5

    out = lm.resample_separators(seps, K, width_cm=W_CM, height_cm=H_CM)
    assert out[0][0][0] == 0.0, out[0][0]
    assert out[-1][0][0] == W_CM, out[-1][0]
    for sep in out:
        assert all(0.0 <= x <= W_CM and 0.0 <= y <= H_CM for x, y in sep), sep

    too_far = _seps((W_CM + 5e-3,), H_CM - 0.5)
    try:
        lm.check_source(too_far, K, W_CM, H_CM)
    except lm.LaneMappingError as e:
        assert "出了胶面" in str(e), str(e)
    else:
        raise AssertionError("x = width_cm + 5e-3 该被拒绝")


def test_workbench_target_mapping_passes_dimensions_to_resample():
    """`_target_mapping` 必须把胶面宽高传进重采样，落盘锚点才不会越界。"""
    from epcraft.workflow import workbench as wf

    seps = _seps((1.0, 4.0, 7.0), H_CM + 4.96e-5)
    new_seps, mapping = wf._target_mapping(seps, K, W_CM, H_CM, 100.0)
    assert all(sep[-1][1] == H_CM for sep in new_seps), new_seps
    assert mapping["anchor_count"] == K
    assert mapping["target_y_cm"][-1] <= H_CM, mapping["target_y_cm"]


def run():
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    print("test_lane_mapping %d 项通过" % n)
    return n


if __name__ == "__main__":
    run()
