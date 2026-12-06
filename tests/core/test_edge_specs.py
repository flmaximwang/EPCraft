"""ep-e42：`edge_specs` 为**每一个锚点**连出参考线（不再只连首 / 末锚点）。

口径与 `01 - Lanes` 上看到的一致：一段泳道的左右分隔线锚点数相同就按序号逐对连接
（`K = 2` 时正是旧版的首 / 末锚点对），不同就按归一化纵向站位的并集补点（与
`gel/warp.py` 的 `station_union` / `eval_side` 同口径），任何锚点都不落单。
"""
from epcraft.figure import workbench as wb

PT = wb.PT


def _lane(left, right):
    return {"left_points": [list(p) for p in left],
            "right_points": [list(p) for p in right],
            "left_cm": left[0][0], "right_cm": right[0][0], "top_cm": left[0][1],
            "bottom_cm": left[-1][1], "trimmed": False, "warped": False}


def _model(*lanes):
    return {"gel": {"width_cm": 10.0, "height_cm": 8.0},
            "lanes": list(lanes), "meta": {}}


def _xy(spec):
    return spec["a"], spec["b"]


def _near(a, b):
    return abs(a - b) < 1e-9


def _assert_specs(specs, gx, gy, pairs):
    assert len(specs) == len(pairs), (len(specs), len(pairs))
    for k, (sp, (a, b)) in enumerate(zip(specs, pairs), 1):
        assert sp["layer"] == "analysis"
        assert sp["kind"] == "line"
        assert sp["name"] == "edge 1.%d" % k, sp["name"]
        got_a, got_b = _xy(sp)
        assert _near(got_a[0], gx + a[0] * PT) and _near(got_a[1], gy + a[1] * PT), (k, got_a)
        assert _near(got_b[0], gx + b[0] * PT) and _near(got_b[1], gy + b[1] * PT), (k, got_b)


def test_edge_specs_two_anchors_is_the_old_top_and_bottom_pair():
    """K = 2 与旧版逐点一致：`edge i.1` = 首锚点，`edge i.2` = 末锚点。"""
    left = [(1.0, 2.0), (1.5, 6.0)]
    right = [(4.0, 2.2), (4.5, 6.2)]
    model = _model(_lane(left, right))
    specs = wb.edge_specs(model, 100.0, 200.0)
    _assert_specs(specs, 100.0, 200.0,
                  [(left[0], right[0]), (left[-1], right[-1])])


def test_edge_specs_three_and_four_anchors_connect_every_pair():
    """K = 3 / K = 4：每对同名锚点一条，坐标精确，中间锚点不再缺席。"""
    for k in (3, 4):
        left = [(1.0, 2.0 + i * 1.5) for i in range(k)]
        right = [(4.0, 2.1 + i * 1.6) for i in range(k)]
        model = _model(_lane(left, right))
        specs = wb.edge_specs(model, 0.0, 50.0)
        assert [sp["name"] for sp in specs] == \
            ["edge 1.%d" % i for i in range(1, k + 1)], specs
        _assert_specs(specs, 0.0, 50.0, list(zip(left, right)))


def test_edge_specs_names_lanes_from_one_and_keeps_all_anchors_per_lane():
    """多道 + 多锚点：命名 `edge i.k` 按道号，每道 K 条。"""
    model = _model(
        _lane([(0.0, 1.0), (0.0, 3.0), (0.0, 5.0)],
              [(2.0, 1.0), (2.0, 3.0), (2.0, 5.0)]),
        _lane([(2.0, 1.0), (2.0, 3.0), (2.0, 5.0)],
              [(4.0, 1.0), (4.0, 3.0), (4.0, 5.0)]),
    )
    specs = wb.edge_specs(model, 10.0, 20.0)
    assert [sp["name"] for sp in specs] == \
        ["edge 1.%d" % k for k in (1, 2, 3)] + \
        ["edge 2.%d" % k for k in (1, 2, 3)], specs
    assert len({(round(sp["a"][0], 6), round(sp["a"][1], 6)) for sp in specs}) == 6


def test_edge_specs_asymmetric_anchors_leave_no_anchor_behind():
    """左 3 右 2：按归一化站位并集取 3 条，左侧三个锚点全部出场，右侧中点插值。"""
    left = [(1.0, 1.0), (1.3, 4.0), (1.6, 7.0)]
    right = [(5.0, 1.0), (5.4, 7.0)]
    model = _model(_lane(left, right))
    specs = wb.edge_specs(model, 0.0, 0.0)
    assert [sp["name"] for sp in specs] == ["edge 1.1", "edge 1.2", "edge 1.3"], specs
    for k, lhs in enumerate(left, 1):
        got = specs[k - 1]["a"]
        assert _near(got[0], lhs[0] * PT) and _near(got[1], lhs[1] * PT), (k, got, lhs)
    # 右 2 点（y = 1、7 cm）：t = 0 / 0.5 / 1 → 5.0 / 5.2 / 5.4 cm（x 关于 y 线性）
    for k, want_x in enumerate((5.0, 5.2, 5.4), 1):
        got = specs[k - 1]["b"]
        assert _near(got[1], (1.0 + 3.0 * (k - 1)) * PT), (k, got)
        assert _near(got[0], want_x * PT), (k, got)


def test_edge_specs_layer_is_parametric():
    model = _model(_lane([(0.0, 0.0), (0.0, 2.0)], [(1.0, 0.0), (1.0, 2.0)]))
    assert all(sp["layer"] == "analysis" for sp in wb.edge_specs(model, 0.0, 0.0))
    assert all(sp["layer"] == "lanes" for sp in wb.edge_specs(model, 0.0, 0.0, layer="lanes"))
