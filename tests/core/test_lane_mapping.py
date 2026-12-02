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


# ---------------------------------------------------------------- 新函数：解析 / 局部贴合 / 插线

def _expect_error(fn, *needles):
    try:
        fn()
    except lm.LaneMappingError as e:
        text = str(e)
        for needle in needles:
            assert needle in text, "错误消息缺 %r：%s" % (needle, text)
        return e
    raise AssertionError("应当抛 LaneMappingError")


def _approx(a, b, tol=1e-9):
    assert abs(a - b) <= tol, "%r != %r" % (a, b)


def test_parse_target_ordinals_accepts_forms():
    assert lm.parse_target_ordinals("2", 5) == (2,)
    assert lm.parse_target_ordinals("2,4", 5) == (2, 4)
    assert lm.parse_target_ordinals("2-4,6", 6) == (2, 3, 4, 6)
    assert lm.parse_target_ordinals(" 5 , 2-3 , 2 ", 5) == (2, 3, 5)
    assert lm.parse_target_ordinals("1-3,2-4", 4) == (1, 2, 3, 4), "重叠区间要去重"
    assert lm.parse_target_ordinals("1", 2) == (1,)
    assert lm.parse_target_ordinals("2", 2) == (2,)


def test_parse_target_ordinals_rejects_bad_spec():
    for spec in (None, "", "   ", "2,,3", "2,", ",2", "a", "2-a", "1.5", "2.0",
                 "3-2", "0", "6", "-1", "2-6", "1-2-3"):
        _expect_error(lambda s=spec: lm.parse_target_ordinals(s, 5), "1..5")
    _expect_error(lambda: lm.parse_target_ordinals("3-2", 5), "大于终点")
    _expect_error(lambda: lm.parse_target_ordinals("2-6", 5), "不在 1..5")
    _expect_error(lambda: lm.parse_target_ordinals("0", 5), "不在 1..5")


def test_parse_new_target_heights_accepts_string_and_sequence():
    assert lm.parse_new_target_heights("1.85") == (1.85,)
    assert lm.parse_new_target_heights("1.85,3.40") == (1.85, 3.40)
    assert lm.parse_new_target_heights(["1.85", "2.4,3.1"]) == (1.85, 2.4, 3.1)
    assert lm.parse_new_target_heights(["1.0 ", " 2.0"]) == (1.0, 2.0)
    assert lm.parse_new_target_heights(["0"]) == (0.0,)
    assert lm.parse_new_target_heights([1, 2.5]) == (1.0, 2.5)
    assert lm.parse_new_target_heights("1，2") == (1.0, 2.0), "中文逗号也应接受"


def test_parse_new_target_heights_rejects_bad_values():
    for values in (None, "", [], ["1.0", ""], "1.0,,2", "1.0,",
                   ["nan"], ["inf"], ["-inf"], ["-0.1"], ["x"], [True], "  "):
        _expect_error(lambda v=values: lm.parse_new_target_heights(v), "--y")
    _expect_error(lambda: lm.parse_new_target_heights(["-0.1"]), "不能为负")


def test_x_at_clamped_interpolates_and_clamps_width():
    pts = [(0.0, 0.0), (2.0, 2.0), (4.0, 4.0)]
    _approx(lm._x_at_clamped(pts, 1.0), 1.0)
    _approx(lm._x_at_clamped(pts, 3.0), 3.0)
    # 末段外推：y=4.5 → x=4.5，给 W=4.0 就钳到右边
    _approx(lm._x_at_clamped(pts, 4.5), 4.5)
    _approx(lm._x_at_clamped(pts, 4.5, width_cm=4.0), 4.0)
    # 首段外推：y=-0.5 → x=-0.5，钳到 0
    _approx(lm._x_at_clamped(pts, -0.5), -0.5)
    assert lm._x_at_clamped(pts, -0.5, width_cm=4.0) == 0.0
    # 折线（非直线）按所在分段插值
    broken = [(0.0, 0.0), (1.0, 2.0), (5.0, 4.0)]
    _approx(lm._x_at_clamped(broken, 1.0), 0.5)
    _approx(lm._x_at_clamped(broken, 3.0), 3.0)


def test_snap_moves_only_selected_anchors_along_original_polyline():
    # 第 2、3 个锚点一起贴：两处都必须基于「修改前」的折线插值。
    sep = [(0.0, 0.0), (4.0, 2.0), (4.0, 4.0)]
    rows = (0.0, 1.0, 3.0)
    out = lm.snap_separators_to_targets([sep], rows, (2, 3))
    assert len(out) == 1
    line = out[0]
    assert line[0] == (0.0, 0.0), "未选中的第 1 个锚点必须逐位不动：%r" % (line[0],)
    assert line[1] == (2.0, 1.0), "第 2 个锚点沿首段插值：%r" % (line[1],)
    assert line[2] == (4.0, 3.0), "第 3 个锚点必须沿原末段插值（不能受第 2 点已改动影响）"

    # 只贴中间一条，左右两条原样
    a = [(0.0, 0.0), (1.0, 2.0), (3.0, 4.0)]
    b = [(2.0, 0.0), (2.5, 2.0), (2.0, 4.0)]
    out = lm.snap_separators_to_targets([a, b], (0.5, 2.5, 3.5), (2,))
    assert out[0] == [(0.0, 0.0), (1.5, 2.5), (3.0, 4.0)], out[0]
    _approx(out[1][1][0], 2.375)
    assert out[1][0] == b[0] and out[1][2] == b[2]


def test_snap_clamps_target_height_and_extrapolated_x():
    # 目标高度 4.00004 = H + 4e-5，在容差内应贴回 4.0
    sep = [(0.0, 0.0), (1.0, 2.0), (2.0, 4.0)]
    out = lm.snap_separators_to_targets([sep], (0.5, 4.0 + 4e-5, 5.0), (2,),
                                        height_cm=4.0)
    assert out[0][1] == (2.0, 4.0), "目标高度要贴齐胶底：%r" % (out[0][1],)

    # 底部外推：y=3.5 超过末锚点 2.0，x 从 3.5 钳到 W=3.2
    sep = [(0.0, 0.0), (1.0, 1.0), (2.0, 2.0)]
    out = lm.snap_separators_to_targets([sep], (0.0, 1.0, 3.5), (3,), width_cm=3.2)
    assert out[0][2] == (3.2, 3.5), out[0][2]

    # 顶部外推：首锚点 y=1.0，目标 y=0.0 在它上方 → 沿首段外推后钳位
    sep = [(-0.2, 1.0), (0.8, 2.0), (1.8, 3.0)]
    out = lm.snap_separators_to_targets([sep], (0.0, 1.0, 2.0), (1,), width_cm=3.2)
    assert out[0][0] == (0.0, 0.0), out[0][0]


def test_snap_validates_inputs():
    seps = [[(0.0, 0.0), (1.0, 1.0), (2.0, 2.0)]]
    rows = (0.0, 1.0, 2.0)
    _expect_error(lambda: lm.snap_separators_to_targets(seps, rows, ()), "至少要选一个")
    _expect_error(lambda: lm.snap_separators_to_targets(seps, rows, (0,)), "不在 1..3")
    _expect_error(lambda: lm.snap_separators_to_targets(seps, rows, (4,)), "不在 1..3")
    _expect_error(lambda: lm.snap_separators_to_targets(seps, rows, (1.5,)), "整数")
    _expect_error(lambda: lm.snap_separators_to_targets(seps, rows, "2"), "整数序列")
    _expect_error(lambda: lm.snap_separators_to_targets(seps, (0.0, 2.0, 1.0), (2,)), "严格递增")
    _expect_error(lambda: lm.snap_separators_to_targets([], rows, (1,)), "至少要有")
    _expect_error(lambda: lm.snap_separators_to_targets([[(0.0, 0.0), (1.0, 1.0)]],
                                                        rows, (1,)), "要一一对应")
    _expect_error(lambda: lm.snap_separators_to_targets([[(0.0, 0.0), (0.0, 0.0), (0.0, 1.0)]],
                                                        rows, (1,)), "严格递增")


def test_snap_drifted_anchor_order_caught_by_check_source():
    # 第 2 个目标行 y=3.5 高于本线原第 3 锚点 3.0 → 贴合后 y 不再递增
    sep = [(0.0, 0.0), (0.0, 2.0), (0.0, 3.0)]
    rows = (0.0, 3.5, 4.0)
    out = lm.snap_separators_to_targets([sep], rows, (2,), height_cm=5.0)
    assert out[0][1] == (0.0, 3.5)
    _expect_error(lambda: lm.check_source(out, 3, 1.0, 5.0), "没有严格递增")


def test_insert_preserves_existing_anchors_verbatim_top_middle_bottom():
    base = (1.25, 2.5, 4.0)
    sep = [(0.1, 1.25), (3.3, 2.5), (7.7, 4.0)]
    new_seps, next_rows = lm.insert_targets_into_separators(
        [sep], base, (5.0, 0.5, 3.0), width_cm=9.0, height_cm=6.0)
    assert next_rows == (0.5, 1.25, 2.5, 3.0, 4.0, 5.0), next_rows
    line = new_seps[0]
    # 原锚点在新折线里逐位出现，坐标一个 bit 都不变
    assert line[1] == (0.1, 1.25) and line[2] == (3.3, 2.5) and line[4] == (7.7, 4.0), line
    # 顶部新增在首段外推后钳到 0
    assert line[0] == (0.0, 0.5), line[0]
    # 中间新增在第二段插值
    _approx(line[3][0], 3.3 + (3.0 - 2.5) / (4.0 - 2.5) * (7.7 - 3.3))
    assert line[3][1] == 3.0
    # 底部新增在末段外推，x 超出 W=9 后钳位
    assert line[5] == (9.0, 5.0), line[5]


def test_insert_keeps_requested_order_and_clamps_boundary():
    sep = [(0.0, 0.0), (1.0, 1.0), (2.0, 2.0)]
    out, rows = lm.insert_targets_into_separators(
        [sep], (0.0, 1.0, 2.0), (3.0, 0.5), width_cm=2.0, height_cm=2.0)
    assert rows == (0.0, 0.5, 1.0, 2.0, 3.0), "新增行应按 y 升序合并：%r" % (rows,)
    # 3.0 超出 H=2.0 超过容差：不贴边，留给 check_source 报「出了胶面」
    assert out[0][-1] == (2.0, 3.0), out[0][-1]
    _expect_error(lambda: lm.check_source(out, 5, 2.0, 2.0), "出了胶面")

    # H + 4e-5 在容差内 → 贴边（base 只到 1.0，贴边后的 2.0 才不重复）
    low = [(0.0, 0.0), (1.0, 1.0)]
    out, rows = lm.insert_targets_into_separators(
        [low], (0.0, 1.0), (2.0 + 4e-5,), height_cm=2.0)
    assert rows[-1] == 2.0 and out[0][-1][1] == 2.0


def test_insert_validates_inputs():
    sep = [(0.0, 0.0), (1.0, 1.0), (2.0, 2.0)]
    base = (0.0, 1.0, 2.0)
    _expect_error(lambda: lm.insert_targets_into_separators([sep], base, ()), "至少要给")
    _expect_error(lambda: lm.insert_targets_into_separators([sep], base, (2.0,)), "新增后的目标行")
    _expect_error(lambda: lm.insert_targets_into_separators([sep], base, ("1.5",)), "不是有限数字")
    _expect_error(lambda: lm.insert_targets_into_separators([sep], base, (float("nan"),)),
                  "不是有限数字")
    _expect_error(lambda: lm.insert_targets_into_separators([sep], base, "1.5"), "数字序列")
    _expect_error(lambda: lm.insert_targets_into_separators([], base, (1.5,)), "至少要有")
    _expect_error(lambda: lm.insert_targets_into_separators(
        [[(0.0, 0.0), (1.0, 1.0)]], base, (1.5,)), "要一一对应")
    _expect_error(lambda: lm.insert_targets_into_separators([sep], (0.0, 2.0, 1.0), (1.5,)),
                  "严格递增")


def test_insert_drifted_anchor_order_caught_by_check_source():
    # 源线第 2 锚点 y=2.0，但 base_rows 认为它在 3.0：插入 2.5 后新折线 y 会回折
    sep = [(0.0, 1.0), (0.0, 2.0), (0.0, 5.0)]
    base = (1.0, 3.0, 5.0)
    new_seps, next_rows = lm.insert_targets_into_separators(
        [sep], base, (2.5,), width_cm=2.0, height_cm=6.0)
    assert next_rows == (1.0, 2.5, 3.0, 5.0), next_rows
    assert [p[1] for p in new_seps[0]] == [1.0, 2.5, 2.0, 5.0], new_seps[0]
    _expect_error(lambda: lm.check_source(new_seps, 4, 2.0, 6.0), "没有严格递增")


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
