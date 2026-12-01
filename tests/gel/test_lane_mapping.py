"""`ep-meta.lane_mapping`（目标行映射）的数据模型 / 校验 / 重采样 / 摘要（spec nonuniform §1、§3.1、§4）。"""
from epcraft.gel import lane_mapping as lm


def _seps(k=3, width_cm=9.0, top=0.5, bottom=5.5):
    """三条竖直分隔线（等距 x），每条 k 个锚点（等距 y）。"""
    out = []
    for x in (1.0, 4.0, 7.0):
        out.append([(x, top + (bottom - top) * j / (k - 1)) for j in range(k)])
    return out


def test_absent_key_is_legacy_but_null_is_corrupt():
    assert lm.has_mapping({}) is False
    assert lm.mapping_of({}) is None and lm.problems({}, []) == []
    meta = {"lane_mapping": None}
    assert lm.has_mapping(meta) is True
    try:
        lm.mapping_of(meta)
    except lm.LaneMappingError as e:
        assert "null" in str(e)
    else:
        raise AssertionError("字段存在但为 null 该报错，不能当旧工程")
    assert lm.problems(meta, []) and "null" in lm.problems(meta, [])[0]


def test_new_mapping_default_k3_and_build_from_separators():
    m = lm.new_mapping(3, [1.0, 2.0, 3.0])
    assert m["mode"] == lm.MODE and m["anchor_count"] == 3 and len(m["target_y_cm"]) == 3
    try:
        lm.new_mapping(3)                    # 没有目标高度就没有“目标行”可言：明确报错
    except lm.LaneMappingError as e:
        assert "target_y_cm" in str(e), str(e)
    else:
        raise AssertionError("new_mapping 缺 target_y_cm 该报错")
    seps = _seps(3)
    y_bot = 5.5
    built = lm.build_mapping(seps, anchor_count=None, target_y_cm=None)
    assert built["anchor_count"] == 3
    assert abs(built["target_y_cm"][-1] - y_bot) < 1e-12, built
    rows = built["target_y_cm"]
    assert all(b > a for a, b in zip(rows, rows[1:]))
    assert abs(rows[1] - (rows[0] + rows[2]) / 2.0) < 1e-9
    # 显式目标高度原样保留（校验后）
    m2 = lm.build_mapping(seps, 2, [1.0, 4.0])
    assert m2["anchor_count"] == 2 and m2["target_y_cm"] == [1.0, 4.0]


def test_check_targets_rejects_bad_arrays():
    cases = [([1.0], "1 个"), ([1.0, 0.5], "严格递增"), ([-0.1, 1.0], "不能为负"),
             ([1.0, float("nan")], "有限"), ([1.0, True], "有限"), ([1.0, 1.0], "严格递增")]
    for values, needle in cases:
        try:
            lm.check_targets(values, 2)
        except lm.LaneMappingError as e:
            assert needle in str(e), (values, needle, str(e))
        else:
            raise AssertionError("%r 该被拒绝" % (values,))
    assert lm.check_targets([1, 2, 3.0], 3) == [1.0, 2.0, 3.0]


def test_resample_keeps_endpoints_and_is_idempotent_at_k():
    seps = _seps(2)
    out = lm.resample_separators(seps, 3)
    for old, new in zip(seps, out):
        assert len(new) == 3 and new[0] == old[0] and new[-1] == old[-1]
        assert new[1][1] == (old[0][1] + old[1][1]) / 2.0
        assert old[0][1] < new[1][1] < old[1][1]
    again = lm.resample_separators(out, 3)
    assert again == out, "K 个锚点重采样到同一个 K 必须逐点不变（幂等）"
    k2 = lm.resample_separators(out, 2)
    for old, new in zip(out, k2):
        assert new == [old[0], old[-1]]


def test_resample_rejects_short_or_unordered_source_lines():
    for seps, needle in (([[(1.0, 1.0)]], "锚点"),
                         ([[(1.0, 1.0), (1.0, 0.5)]], "递增"),
                         ([[(1.0, 1.0), (float("inf"), 2.0)]], "有限")):
        try:
            lm.resample_separators(seps, 3)
        except lm.LaneMappingError as e:
            assert needle in str(e), (needle, str(e))
        else:
            raise AssertionError("%r 该被拒绝" % (seps,))


def test_check_source_names_line_slice_and_anchor_count():
    seps = _seps(3)
    lm.check_source(seps, 3, 9.0, 6.0)
    bad = [list(s) for s in seps]
    bad[1][1] = (bad[1][1][0], bad[1][0][1])            # y 不再严格递增
    try:
        lm.check_source(bad, 3, 9.0, 6.0)
    except lm.LaneMappingError as e:
        assert "第 2 条分隔线" in str(e) and "递增" in str(e), str(e)
    else:
        raise AssertionError("y 不递增该被拒绝")
    short = [[s[0], s[-1]] for s in seps]
    try:
        lm.check_source(short, 3, 9.0, 6.0)
    except lm.LaneMappingError as e:
        assert "anchor_count = 3" in str(e) and "2 个源锚点" in str(e), str(e)
    else:
        raise AssertionError("锚点数不对该被拒绝")


def test_check_source_rejects_collapsed_and_folded_slices():
    seps = _seps(3)
    flat = [list(s) for s in seps]
    flat[1][1] = (flat[0][1][0] + 0.005, flat[1][1][1])  # 中间线贴到左边线：第 1 片几乎没宽
    try:
        lm.check_source(flat, 3, 9.0, 6.0)
    except lm.LaneMappingError as e:
        assert "源宽只有" in str(e) and "第 2 片" in str(e), str(e)
    else:
        raise AssertionError("退化的片该被拒绝")
    bow = [list(s) for s in seps]
    bow[1][1] = (0.0, bow[1][1][1])                      # 中段拖过左边线 → 折返 / 四边形翻面
    try:
        lm.check_source(bow, 3, 9.0, 6.0)
    except lm.LaneMappingError as e:
        assert "不凸或自交" in str(e) and "第 1 片" in str(e), str(e)
    else:
        raise AssertionError("折返的四边形该被拒绝")


def test_output_grid_uses_renderer_formula_at_boundaries():
    # lead 的 fuzz 复现：中间目标正好比第一行像素中心高一个 ulp —— 必须接受
    rows = [0.0, 0.17759008676904428, 9.94504485906648]
    out_h, ppc_y = lm.check_output_grid(rows, 2.8105182256695582)
    assert out_h == 28 and abs(ppc_y - 28 / rows[-1]) < 1e-12
    assert lm.check_output_grid([0.0, 2.0, 6.0], 10.0) == (60, 10.0)
    # 表面上一片窄到占不到一行：拒绝，并点名片号与分辨率
    try:
        lm.check_output_grid([0.0, 0.1, 10.0], 1.0)
    except lm.LaneMappingError as e:
        assert "第 1 片" in str(e) and "没有完整分配一行" in str(e), str(e)
    else:
        raise AssertionError("空片该被拒绝")
    # 给定输出高必须与 nominal 公式一致（不许悄悄换网格）
    try:
        lm.check_output_grid([0.0, 2.0, 6.0], 10.0, out_height_px=61)
    except lm.LaneMappingError as e:
        assert "60" in str(e)
    else:
        raise AssertionError("输出高与公式不符该被拒绝")


def test_anchor_capacity_rejects_impossible_k_before_allocation():
    seps = _seps(2, bottom=5.5)
    lm.check_anchor_capacity(seps, 3, 10.0)
    try:
        lm.check_anchor_capacity(seps, 100, 10.0)
    except lm.LaneMappingError as e:
        assert "K−1 = 99" in str(e) and "55 行" in str(e), str(e)
    else:
        raise AssertionError("K 片装不进输出网格该被拒绝")


def test_row_quads_pair_anchor_j_to_j_plus_one():
    seps = _seps(3)
    quads = lm.row_quads(seps)          # 每条泳道（两条相邻分隔线）一组，每组 K−1 片
    assert len(quads) == len(seps) - 1 and all(len(rows) == 2 for rows in quads)
    left = seps[0]
    assert quads[0][0] == (left[0], seps[1][0], seps[1][1], left[1])
    assert quads[0][1] == (left[1], seps[1][1], seps[1][2], left[2])


def test_mapping_version_is_deterministic_and_sensitive():
    seps = _seps(3)
    m = lm.new_mapping(3, [1.0, 2.0, 3.0])   # Y_bot = 3 cm × 100 px/cm = 300 行
    kw = dict(photo_sha1="a" * 64, gel_width_cm=9.0, gel_height_cm=6.0,
              out_w_px=900, out_h_px=300, out_px_per_cm=100.0)
    v1 = lm.mapping_version(m, seps, **kw)
    assert v1.startswith("target_rows:v1:") and len(v1.split(":")[-1]) == 64
    assert lm.mapping_version({k: m[k] for k in ("anchor_count", "target_y_cm", "mode")},
                              [[tuple(p) for p in s] for s in seps], **kw) == v1
    moved = [list(s) for s in seps]
    moved[1][1] = (moved[1][1][0] + 1e-9, moved[1][1][1])
    assert lm.mapping_version(m, moved, **kw) != v1, "极小真实拖动也必须改变摘要"
    rows = [m["target_y_cm"][0], m["target_y_cm"][1] + 1e-9, m["target_y_cm"][2]]
    assert lm.mapping_version(dict(m, target_y_cm=rows), seps, **kw) != v1
    kw2 = dict(kw, out_h_px=301, out_px_per_cm=100.0)
    try:
        lm.mapping_version(m, seps, **kw2)
    except lm.LaneMappingError as e:
        assert "输出网格" in str(e) or "300" in str(e)
    else:
        raise AssertionError("输出高与目标高度不符该被拒绝")
    for bad in ({"out_w_px": 900.5}, {"out_h_px": float("nan")}):
        try:
            lm.mapping_version(m, seps, **dict(kw, **bad))
        except lm.LaneMappingError as e:
            assert "整数" in str(e) or "有限" in str(e), str(e)
        else:
            raise AssertionError("%r 该被拒绝" % (bad,))


def test_mapping_version_unifies_negative_zero():
    seps = _seps(3)
    m = lm.new_mapping(3, [1.0, 2.0, 3.0])
    kw = dict(photo_sha1="b" * 64, gel_width_cm=9.0, gel_height_cm=6.0,
              out_w_px=900, out_h_px=300, out_px_per_cm=100.0)
    seps_neg = [[(p[0], -0.0) if j == 0 else p for j, p in enumerate(s)] for s in seps]
    seps_pos = [[(p[0], 0.0) if j == 0 else p for j, p in enumerate(s)] for s in seps]
    assert lm.mapping_version(m, seps_neg, **kw) == lm.mapping_version(m, seps_pos, **kw)


def test_parse_target_heights():
    assert lm.parse_target_heights("1,2,3") == [1.0, 2.0, 3.0]
    assert lm.parse_target_heights(" 1.5 、 2.5 ") == [1.5, 2.5]
    for bad in ("", "1,x", "1,2,"):
        try:
            lm.parse_target_heights(bad)
        except lm.LaneMappingError:
            pass
        else:
            raise AssertionError("%r 该被拒绝" % (bad,))


def test_figure_validate_reports_bad_mapping_key_with_structural_errors():
    """坏 mapping 必须和结构问题一起报（字段在但坏了不能当旧工程放过）。"""
    from epcraft.figure import workbench as wb

    model = {"gel": {"width_cm": 9.0, "height_cm": 6.0},
             "lanes": [{"left_points": [(1.0, 0.5), (1.0, 5.5)],
                        "right_points": [(4.0, 0.5), (4.0, 5.5)],
                        "left_cm": 1.0, "right_cm": 4.0, "trimmed": False}],
             "bands": [], "marker_lane": 1,
             "meta": {"lane_mapping": {"mode": "target_rows", "anchor_count": 3,
                                       "target_y_cm": [1.0, 2.0]}}}
    errs = wb.validate(model, structural_only=True)
    assert any("target_y_cm" in e and "3" in e for e in errs), errs
    model["meta"]["lane_mapping"] = None
    errs = wb.validate(model, structural_only=True)
    assert any("null" in e for e in errs), errs


def test_exact_ordering_keeps_full_precision_for_mapping_documents():
    from epcraft.figure import workbench as wb

    raw = [(1.0, 5.5), (1.0, 0.123456789123)]
    assert wb._ordered(raw, exact=True)[0][1] == 0.123456789123
    assert wb._ordered(raw)[0][1] == 0.123457


def run():
    """旧聚合入口（tests/__main__.py）：返回通过的用例数。"""
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in tests:
        fn()
    return len(tests)


if __name__ == "__main__":
    print("test_lane_mapping %d 项通过" % run())
