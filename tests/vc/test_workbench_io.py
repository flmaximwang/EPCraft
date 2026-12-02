#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_workbench_io：Workbench export/import 的纯数据回归测试（不开 VectorCraft、不读用户文件）。

覆盖：v2 导出字段（left_points / right_points，没有 window）、活标签名、schema 与有限数字校验、
折线锚点（≥ 2 点、y 严格递增、在胶面内）、相邻泳道逐点共用分隔线、胶面尺寸绑定、泳道计数变化、
2 锚点直边的逐字节幂等、4 锚点曲边 roundtrip 保留全部锚点、band/trim/sample band 的真实几何
roundtrip、lane 名重定、低置信标记跨文档传播，以及旧文档缺 peak_auto 时拒绝无法保证的 sample band
导入。导入计划用 figure.apply_ops_json（与活文档执行器一一对应）落到内存文档上，再用
workbench.from_document 读回，因此测的是真正的几何改动。
"""
import copy
import json
import os
import struct
import tempfile
import zlib


from epcraft.vc import doc_edit
from epcraft.figure import figure
from epcraft.vc import file as vc_file
from epcraft.figure import workbench
from epcraft.figure import workbench_io
from epcraft.gel import lane_mapping


TOP_CM, BOTTOM_CM = 0.15, 3.3
CURVED_SEPS = [
    [(0.10, TOP_CM), (0.16, 1.00), (0.12, 2.20), (0.10, BOTTOM_CM)],
    [(1.20, TOP_CM), (1.26, 1.00), (1.22, 2.20), (1.20, BOTTOM_CM)],
    [(2.40, TOP_CM), (2.46, 1.00), (2.42, 2.20), (2.40, BOTTOM_CM)],
    [(3.60, TOP_CM), (3.66, 1.00), (3.62, 2.20), (3.60, BOTTOM_CM)],
]


def _png(w, h, rgb=(128, 128, 128)):
    def chunk(tag, body):
        return (struct.pack(">I", len(body)) + tag + body
                + struct.pack(">I", zlib.crc32(tag + body) & 0xffffffff))
    rows = b"".join(b"\0" + bytes(rgb) * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def _lane(left, right, trimmed=False):
    """一对折线 → 模型泳道（left_cm / right_cm 只是首锚点 x，版式调用方用）。"""
    ln = {"left_points": [[x, y] for x, y in left],
          "right_points": [[x, y] for x, y in right],
          "left_cm": round(float(left[0][0]), 4), "right_cm": round(float(right[0][0]), 4),
          "trimmed": bool(trimmed)}
    ln["warped"] = workbench.lane_is_warped(ln)
    return ln


def _top_centre(ln):
    """胶顶那一行的泳道中心 cm（与 plan_import 的 prev_centres_cm 同口径）。"""
    return (ln["left_points"][0][0] + ln["right_points"][0][0]) / 2.0


def _build(lanes=None, bands=None, marker_lane=1, names=None, low_confidence=None,
           peaks=(), labels=None, meta_extra=None, gel=None):
    """内存 .vectorcraft 文档 + 模型：Workbench 画板、全部图层、gel 图、ep-meta、label lane n。"""
    lanes = lanes or [_lane([(0.1, TOP_CM), (0.1, BOTTOM_CM)], [(1.2, TOP_CM), (1.2, BOTTOM_CM)]),
                      _lane([(1.2, TOP_CM), (1.2, BOTTOM_CM)], [(2.4, TOP_CM), (2.4, BOTTOM_CM)]),
                      _lane([(2.4, TOP_CM), (2.4, BOTTOM_CM)], [(3.6, TOP_CM), (3.6, BOTTOM_CM)])]
    bands = bands or [{"mw": 250.0, "y_cm": 0.8}, {"mw": 100.0, "y_cm": 1.5},
                      {"mw": 50.0, "y_cm": 2.4}]
    names = names or ["M", "1", "2"]
    gel = gel or {"width_cm": 5.0, "height_cm": 3.5}
    meta = {"lane_names": list(names), "prev_centres_cm": [round(_top_centre(ln), 4) for ln in lanes],
            "bands": [[float(b["mw"]), float(b["y_cm"])] for b in bands], "dpi": 127}
    if low_confidence:
        meta["marker_confidence"] = {"ok": False, "picked": 3, "need": 3, "gate": "断崖不够", "notes": []}
    if meta_extra:
        meta.update(meta_extra)
    model = {"gel": dict(gel),
             "lanes": [copy.deepcopy(ln) for ln in lanes], "bands": [dict(b) for b in bands],
             "marker_lane": int(marker_lane), "meta": meta}
    assert not workbench.validate(model), workbench.validate(model)

    doc = vc_file.new_doc("selftest-io")
    png = _png(60, 42)                                  # 5.0 : 3.5 = 60 : 42
    key, w, h = vc_file.add_image(doc, png)
    layers = workbench.make_layers(doc)
    workbench.add_workbench(doc, layers, model, key, w, h, x0=14.0, peaks=peaks)
    texts = labels if labels is not None else [("" if n == "" else n) for n in names]
    for j, text in enumerate(texts, 1):
        vc_file.lay_children(layers["labels"]).append(
            vc_file.text(doc, "label lane %d" % j, 20.0 + 20.0 * j, 4.0, text, size=6))
    return doc, doc["top"]["document"], model


def _export(document, model=None):
    data = workbench_io.build_export(document, model)
    return json.loads(json.dumps(data))                 # 走一遍 JSON，确保可序列化


def _apply(document, ops):
    top = {"document": copy.deepcopy(document)}
    figure.apply_ops_json(top, ops)
    return top["document"]


def _import(document, model, data):
    """与 cmd_import 同一条纯数据路径：validate → plan → apply（文档本身永远不被就地改）。"""
    clean = workbench_io.validate_export(data, model)
    ops, meta, _lines, _warns = workbench_io.plan_import(document, model, clean)
    return _apply(document, ops), meta, ops


def _expect(fn, frag):
    try:
        fn()
    except (RuntimeError, ValueError) as e:
        assert frag in str(e), "%r 不在错误里：%s" % (frag, e)
    else:
        raise AssertionError("应当报错（含 %r）" % frag)


def _tick_sets(document, model):
    return sorted((lane, y) for lane, y, _x in workbench_io._valid_ticks(document, model))


# ---------------------------------------------------------------- 用例

def test_export_shape():
    doc, document, model = _build(labels=["WT", "?", "2"],
                                  peaks=[(2, 1.6), (2, 2.7), (3, 2.0)])
    data = _export(document, model)
    assert data["schema"] == workbench_io.SCHEMA and data["version"] == 2
    assert data["gel"] == {"width_cm": 5.0, "height_cm": 3.5}
    assert "window" not in data                                   # v2：没有全局积分窗
    assert data["marker_lane"] == 1 and len(data["bands"]) == 3
    assert set(data["lanes"][0]) == {"left_points", "right_points", "trimmed", "name"}
    assert data["lanes"][0]["left_points"] == [[0.1, TOP_CM], [0.1, BOTTOM_CM]]
    assert data["lanes"][0]["right_points"] == [[1.2, TOP_CM], [1.2, BOTTOM_CM]]
    assert [ln["name"] for ln in data["lanes"]] == ["WT", None, "2"]   # 活标签（未存）+ "?" → null
    assert data["lanes"][2]["trimmed"] is False
    assert data["sample_bands"] == [{"lane": 2, "y_cm": 1.6}, {"lane": 2, "y_cm": 2.7},
                                    {"lane": 3, "y_cm": 2.0}]
    assert data["low_confidence"] is False
    # 没有 sample bands 图层的文档：键应当缺席（import 不碰刻度）
    lay = vc_file.layer_by_name(document, "sample bands")
    document["layers"] = [l for l in document["layers"] if l["id"] != lay["id"]]
    data2 = _export(document, workbench.from_document(document)[0])
    assert "sample_bands" not in data2


def test_validate_rules():
    _doc, document, model = _build()
    good = workbench_io.validate_export(_export(document, model), model)
    assert len(good["lanes"]) == 3 and len(good["bands"]) == 3 and "window" not in good

    bad = copy.deepcopy(good)
    bad["version"] = 2
    assert workbench_io.validate_export(bad, model)["version"] == 2

    bad = copy.deepcopy(good)
    bad["version"] = 1
    _expect(lambda: workbench_io.validate_export(bad, model), "只认 version 2")

    bad = copy.deepcopy(good)
    bad["lanes"][0]["left_points"][0][0] = float("nan")
    _expect(lambda: workbench_io.validate_export(bad, model), "有限数字")

    bad = copy.deepcopy(good)
    bad["lanes"][0]["left_points"] = [[0.1, TOP_CM]]              # 只有 1 个锚点
    _expect(lambda: workbench_io.validate_export(bad, model), "至少要 2 个锚点")

    bad = copy.deepcopy(good)
    bad["lanes"][0]["left_points"][0][0] = 5.5                    # 超出胶面宽
    _expect(lambda: workbench_io.validate_export(bad, model), "超出胶面")

    bad = copy.deepcopy(good)
    bad["gel"]["width_cm"] = 6.0
    _expect(lambda: workbench_io.validate_export(bad, model), "与目标文档")

    bad = copy.deepcopy(good)
    bad["lanes"][1]["left_points"] = [[1.3, TOP_CM], [1.3, BOTTOM_CM]]
    _expect(lambda: workbench_io.validate_export(bad, model), "不连续")

    bad = copy.deepcopy(good)
    bad["lanes"][0]["right_points"] = [[0.1, TOP_CM], [0.1, BOTTOM_CM]]   # 顶底边宽 0
    _expect(lambda: workbench_io.validate_export(bad, model), "几乎重合")

    bad = copy.deepcopy(good)
    bad["bands"][1]["mw"] = 300.0
    _expect(lambda: workbench_io.validate_export(bad, model), "分子量")

    bad = copy.deepcopy(good)
    bad["marker_lane"] = 9
    _expect(lambda: workbench_io.validate_export(bad, model), "超出")

    bad = copy.deepcopy(good)
    bad["sample_bands"] = [{"lane": 1, "y_cm": 2.0}]
    _expect(lambda: workbench_io.validate_export(bad, model), "marker 泳道")

    bad = copy.deepcopy(good)
    del bad["lanes"]
    _expect(lambda: workbench_io.validate_export(bad, model), "缺少 'lanes'")


def test_unmodified_roundtrip_is_noop():
    _doc, document, model = _build(peaks=[(2, 1.6), (2, 2.7)])
    data = workbench_io.validate_export(_export(document, model), model)
    ops, _meta, _lines, _warns = workbench_io.plan_import(document, model, data)
    assert ops == [], ops
    after = _apply(document, ops)
    model2, _notes = workbench.from_document(after)
    assert _export(after, model2) == _export(document, model)


def test_two_anchor_export_import_export_is_byte_identical():
    """2 锚点直边：export → import → export 的 JSON 文本逐字节相同（幂等）。

    先把中间那条分隔线挪 0.15 cm（两侧同步，仍是 2 锚点直边），保证 import 真的改了几何，
    而不是靠「零操作」混过去。"""
    _doc, document, model = _build(peaks=[(3, 2.0)])       # 刻度在没被挪动的第 3 道
    data = _export(document, model)
    data["lanes"][0]["right_points"] = [[1.35, TOP_CM], [1.35, BOTTOM_CM]]
    data["lanes"][1]["left_points"] = [[1.35, TOP_CM], [1.35, BOTTOM_CM]]
    text1 = json.dumps(data, ensure_ascii=False, indent=1)
    after, _meta, ops = _import(document, model, data)
    assert any(op["op"] == "reshape" for op in ops), ops       # 真的写了 2 锚点的新位置
    m2, _notes = workbench.from_document(after)
    text2 = json.dumps(_export(after, m2), ensure_ascii=False, indent=1)
    assert text2 == text1, "\n--- 导出 1 ---\n%s\n--- 导出 2 ---\n%s" % (text1, text2)
    assert all(len(ln["left_points"]) == len(ln["right_points"]) == 2 for ln in m2["lanes"])


def test_curved_lane_roundtrip_keeps_all_anchors():
    """4 锚点曲边：导入必须保留全部锚点（不是压回顶 / 底两点）。"""
    lanes = [_lane(CURVED_SEPS[i], CURVED_SEPS[i + 1]) for i in range(3)]
    assert all(ln["warped"] and len(ln["left_points"]) == 4 for ln in lanes)
    _doc, document, model = _build(lanes=lanes)
    data = _export(document, model)
    assert [len(ln["left_points"]) for ln in data["lanes"]] == [4, 4, 4]

    # 把每条分隔线的第 2 个锚点往右挪 0.03 cm（相邻泳道同步挪，共用边界仍逐点相同）
    moved = copy.deepcopy(data)
    for i in range(3):
        moved["lanes"][i]["right_points"][1][0] = round(moved["lanes"][i]["right_points"][1][0] + 0.03, 4)
        if i + 1 < 3:
            moved["lanes"][i + 1]["left_points"][1][0] = round(
                moved["lanes"][i + 1]["left_points"][1][0] + 0.03, 4)

    after, _meta, _ops = _import(document, model, moved)
    m2, _notes = workbench.from_document(after)
    assert len(m2["lanes"]) == 3
    for i, (got, want) in enumerate(zip(m2["lanes"], moved["lanes"]), 1):
        for side in ("left_points", "right_points"):
            assert len(got[side]) == 4, (i, side, got[side])       # 四个锚点一个不少
            for k, (p, q) in enumerate(zip(got[side], want[side])):
                assert abs(p[0] - q[0]) <= workbench_io.CM_TOL and \
                       abs(p[1] - q[1]) <= workbench_io.CM_TOL, (i, side, k, p, q)
    # 中间那个锚点确实被写进去了（不是原样剩下旧的 4 点）
    assert abs(m2["lanes"][0]["right_points"][1][0] - (CURVED_SEPS[1][1][0] + 0.03)) <= workbench_io.CM_TOL
    # 再导出一次：与导入数据逐字段相同（锚点数、坐标都不丢）
    assert _export(after, m2)["lanes"] == moved["lanes"]


def test_legacy_live_lane_lines_become_polylines():
    """旧文档的 lanes 是活直线（live.shape = line，加不了锚点）：导入把它们换成纯锚点折线。"""
    doc, document, model = _build()
    lay = vc_file.layer_by_name(document, "lanes")
    old = list(vc_file.lay_children(lay))
    lay["kind"]["children"] = []
    for n in old:
        ps = vc_file.path_points(n)
        lay["kind"]["children"].append(
            vc_file.line(doc, "lane", ps[0], ps[-1], workbench.RGB["lane"], workbench.LINE_W))
    assert all((n.get("kind") or {}).get("live") for n in vc_file.lay_children(lay))

    data = _export(document, model)
    clean = workbench_io.validate_export(data, model)
    ops, _meta, _lines, _w = workbench_io.plan_import(document, model, clean)
    assert any(op["op"] == "delete" for op in ops), ops
    assert any(op["op"] == "create" and op["layer"] == "lanes" and op["spec"]["kind"] == "polyline"
               for op in ops), ops
    after = _apply(document, ops)
    lns = sorted(workbench_io._path_nodes(after, "lanes"), key=workbench_io._top_x)
    assert len(lns) == 4 and all((n.get("kind") or {}).get("live") is None for n in lns)
    m2, _notes = workbench.from_document(after)
    assert _export(after, m2)["lanes"] == data["lanes"]
    # 换成折线之后，再导一次就是零操作（不会每次 import 都重建）
    clean2 = workbench_io.validate_export(_export(after, m2), m2)
    assert workbench_io.plan_import(after, m2, clean2)[0] == []


def test_import_rejects_broken_shared_separator_without_writing():
    """相邻泳道公共边界差 > CM_TOL：整份导入拒绝，消息点名那条泳道，文档一个字节都没动。"""
    _doc, document, model = _build()
    data = _export(document, model)
    bad = copy.deepcopy(data)
    bad["lanes"][1]["left_points"][0][0] = round(bad["lanes"][1]["left_points"][0][0] + 0.01, 4)
    before = json.dumps(document, sort_keys=True)
    try:
        _import(document, model, bad)
    except RuntimeError as e:
        assert "泳道 1 与泳道 2" in str(e), e
        assert "不连续" in str(e), e
        assert "什么都没改" in str(e), e
    else:
        raise AssertionError("应当拒绝公共边界不一致的导入")
    assert json.dumps(document, sort_keys=True) == before
    # 同样的数据（共用边界一致）就能导入 —— 拒绝的是那一个点，不是整类曲边
    good = copy.deepcopy(bad)
    good["lanes"][0]["right_points"][0][0] = good["lanes"][1]["left_points"][0][0]
    _import(document, model, good)


def test_import_rejects_non_monotonic_left_points():
    """left_points 的 y 不是严格递增：拒绝（折线折回去会让 y → x 的插值没有唯一解）。"""
    _doc, document, model = _build()
    data = _export(document, model)
    bad = copy.deepcopy(data)
    bad["lanes"][0]["left_points"] = [[0.1, TOP_CM], [0.1, 2.9], [0.1, 1.0], [0.1, BOTTOM_CM]]
    _expect(lambda: workbench_io.validate_export(bad, model), "严格递增")
    before = json.dumps(document, sort_keys=True)
    try:
        _import(document, model, bad)
    except RuntimeError as e:
        assert "严格递增" in str(e), e
    else:
        raise AssertionError("应当拒绝 y 非单调的折线")
    assert json.dumps(document, sort_keys=True) == before


def test_import_rejects_version_1():
    """version 1（window + 4-key 梯形）是旧 schema：明确说只接受 version 2。"""
    _doc, document, model = _build()
    data = _export(document, model)
    bad = copy.deepcopy(data)
    bad["version"] = 1
    _expect(lambda: workbench_io.validate_export(bad, model), "只认 version 2")


def test_geometry_and_names_roundtrip():
    _doc, document, model = _build(peaks=[(2, 1.6), (2, 2.7), (3, 2.0)],
                                  meta_extra={"peak_auto": {"2": [1.6, 2.7], "3": [2.0]}})
    data = _export(document, model)
    data["lanes"][0]["right_points"] = [[1.4, TOP_CM], [1.4, BOTTOM_CM]]
    data["lanes"][1]["left_points"] = [[1.4, TOP_CM], [1.4, BOTTOM_CM]]
    data["bands"][1] = {"mw": 90.0, "y_cm": 1.7}
    data["marker_lane"] = 2
    data["lanes"][2]["trimmed"] = True
    data["lanes"][1]["name"] = "A"
    data["sample_bands"] = [{"lane": 1, "y_cm": 1.9}, {"lane": 3, "y_cm": 2.0}]
    clean = workbench_io.validate_export(data, model)
    ops, merged_meta, lines, _warns = workbench_io.plan_import(document, model, clean)
    assert ops and any(op["op"] in ("reshape", "create", "delete") for op in ops), [o["op"] for o in ops]
    after = _apply(document, ops)
    m2, _notes = workbench.from_document(after)

    assert "window" not in m2
    # 顶边宽度（左右首锚点 x 差）就是导入的泳道宽
    assert [round(ln["right_points"][0][0] - ln["left_points"][0][0], 3) for ln in m2["lanes"]] == [1.3, 1.0, 1.2]
    assert m2["lanes"][2]["trimmed"] is True
    assert m2["marker_lane"] == 2
    assert [b["mw"] for b in m2["bands"]] == [250.0, 90.0, 50.0]
    assert [round(b["y_cm"], 3) for b in m2["bands"]] == [0.8, 1.7, 2.4]
    assert doc_edit.current_names(after, m2) == ["M", "A", "2"], doc_edit.current_names(after, m2)
    assert merged_meta["lane_names"] == ["M", "A", "2"]
    assert merged_meta["prev_centres_cm"] == workbench.centres(m2)
    assert set(i for i, ln in enumerate(m2["lanes"], 1) if ln["trimmed"]) == {3}
    assert _tick_sets(after, m2) == [(1, 1.9), (3, 2.0)]
    # 缺 peak_auto 的旧文档会拒绝；这份有 peak_auto → override 保证 sync 复现导入刻度
    m2_meta = doc_edit._meta(after)[1]
    assert m2_meta["peak_overrides"]["1"] == {"add": [1.9]}, m2_meta["peak_overrides"]
    assert "marker_confidence" not in m2_meta
    # 再导一次应当完全等值
    data2 = _export(after, m2)
    assert data2["marker_lane"] == data["marker_lane"]
    assert data2["lanes"] == data["lanes"] and data2["bands"] == data["bands"]
    assert data2["sample_bands"] == data["sample_bands"]


def test_lane_count_change_rebases_names():
    _doc, document, model = _build(peaks=[(2, 1.6), (2, 2.7)],
                                   meta_extra={"peak_auto": {"2": [1.6, 2.7]}})
    data = _export(document, model)

    def lane(a, b, name):
        return {"left_points": [[a, TOP_CM], [a, BOTTOM_CM]],
                "right_points": [[b, TOP_CM], [b, BOTTOM_CM]],
                "trimmed": False, "name": name}

    data["lanes"] = [lane(0.1, 1.0, "M"), lane(1.0, 1.9, "A"),
                     lane(1.9, 2.8, "B"), lane(2.8, 3.6, "C")]
    data["marker_lane"] = 2
    data["sample_bands"] = []
    clean = workbench_io.validate_export(data, model)
    ops, merged_meta, lines, _warns = workbench_io.plan_import(document, model, clean)
    assert any(op["op"] == "create" and op["layer"] == "lanes" for op in ops), ops
    after = _apply(document, ops)
    m2, _notes = workbench.from_document(after)
    assert len(m2["lanes"]) == 4 and m2["marker_lane"] == 2
    assert all(len(ln["left_points"]) == 2 for ln in m2["lanes"])
    assert doc_edit.current_names(after, m2) == ["M", "A", "B", "C"], doc_edit.current_names(after, m2)
    assert merged_meta["lane_names"] == ["M", "A", "B", "C"]
    assert merged_meta["prev_centres_cm"] == workbench.centres(m2)
    # 再导一次：不应再增删线 / 改名
    clean2 = workbench_io.validate_export(_export(after, m2), m2)
    ops2, _m2, _l2, _w2 = workbench_io.plan_import(after, m2, clean2)
    assert ops2 == [], ops2


def test_low_confidence_flag_propagation():
    _sdoc, sdoc, smodel = _build(low_confidence=True)
    source = _export(sdoc, smodel)
    assert source["low_confidence"] is True

    _tdoc, tdoc, tmodel = _build(low_confidence=False)
    clean = workbench_io.validate_export(source, tmodel)
    ops, merged, lines, _w = workbench_io.plan_import(tdoc, tmodel, clean)
    assert merged["marker_confidence"]["ok"] is False        # 源低置信 → 目标也是低置信
    assert merged["bands"] == [[b["mw"], b["y_cm"]] for b in clean["bands"]]
    after = _apply(tdoc, ops)
    assert doc_edit._meta(after)[1]["marker_confidence"]["ok"] is False

    # 反过来：导入非低置信永远不“证明”已有低置信标记（false 不清除）
    _tdoc2, tdoc2, tmodel2 = _build(low_confidence=True)
    clean2 = workbench_io.validate_export(source, tmodel2)
    clean2["low_confidence"] = False
    ops2, merged2, _l, _w = workbench_io.plan_import(tdoc2, tmodel2, clean2)
    assert merged2["marker_confidence"]["ok"] is False
    assert doc_edit._meta(_apply(tdoc2, ops2))[1]["marker_confidence"]["ok"] is False


def test_legacy_without_peak_auto_refuses_sample_edits():
    _doc, document, model = _build(peaks=[(2, 1.6), (2, 2.7)], meta_extra={"peak_auto": None})
    # add_workbench 写出的 meta 里 peak_auto 为 None；删掉键模拟旧版 render
    m = dict(model)
    m["meta"] = {k: v for k, v in model["meta"].items() if k != "peak_auto"}
    data = _export(document, m)
    clean = workbench_io.validate_export(data, m)
    ops, _meta, _lines, _w = workbench_io.plan_import(document, m, clean)
    assert ops == [] or not any(o["op"] == "create" and o["layer"] == "sample bands" for o in ops), ops

    data2 = copy.deepcopy(clean)
    data2["sample_bands"] = [{"lane": 2, "y_cm": 1.9}]
    _expect(lambda: workbench_io.plan_import(document, m, workbench_io.validate_export(data2, m)), "peak_auto")


def test_import_file_is_valid_json_only():
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "bad.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{not json")
        _expect(lambda: workbench_io._load_json(path), "合法 JSON")
        _expect(lambda: workbench_io._load_json(os.path.join(td, "missing.json")), "找不到")


def _k3(x, k=3):
    """一条竖直分隔线的 K 个源锚点（目标行映射模式）。"""
    return [(x, TOP_CM + (BOTTOM_CM - TOP_CM) * j / (k - 1)) for j in range(k)]


def test_import_keeps_target_rows_mode_and_validates_quads():
    """导入保持接收工程的目标行模式与 K；锚点数、切片宽、四边形有效性都按精确坐标现算。"""
    lanes = [_lane(_k3(0.1 + 1.2 * i), _k3(0.1 + 1.2 * (i + 1))) for i in range(3)]
    mapping = {"mode": lane_mapping.MODE, "anchor_count": 3, "target_y_cm": [0.3, 1.8, 3.3]}
    _doc, document, model = _build(lanes=lanes, meta_extra={"lane_mapping": mapping})
    data = _export(document, model)
    clean = workbench_io.validate_export(data, model)                # 数量 / 形状都对：通过
    assert all(len(ln["left_points"]) == 3 and len(ln["right_points"]) == 3
               for ln in clean["lanes"])
    merged = dict(model["meta"], **clean.get("demo", {}))
    assert lane_mapping.mapping_of(merged)["anchor_count"] == 3      # 导入不导出、也不改 K

    # 少一个锚点：点名泳道与分隔线编号（泳道 1 的右边界就是分隔线 2）
    bad = copy.deepcopy(clean)
    bad["lanes"][0]["right_points"] = bad["lanes"][0]["right_points"][:2]
    _expect(lambda: workbench_io.validate_export(bad, model), "分隔线 2")
    _expect(lambda: workbench_io.validate_export(bad, model), "正好 3 个")

    # 中间锚点贴到另一边：切片源宽不成立（只查上下边宽的旧规则放得过）
    bad = copy.deepcopy(clean)
    bad["lanes"][0]["left_points"][1][0] = bad["lanes"][0]["right_points"][1][0] - 0.005
    _expect(lambda: workbench_io.validate_export(bad, model), "源宽只有")
    _expect(lambda: workbench_io.validate_export(bad, model), "目标行映射模式不接受")

    # 折返（中间锚点越过对边）：四边形校验拒绝，而不是只数锚点
    bad = copy.deepcopy(clean)
    bad["lanes"][0]["left_points"][1][0] = bad["lanes"][0]["right_points"][1][0] + 0.2
    _expect(lambda: workbench_io.validate_export(bad, model), "不凸或自交")

    # 合法导入：落盘后仍是 K 个锚点、精确坐标（导出 → 导入 → 读回逐点一致）
    document2, meta2, _ops = _import(document, model, clean)
    assert lane_mapping.mapping_of(meta2)["target_y_cm"] == mapping["target_y_cm"]
    model2, _notes = workbench.from_document(document2)
    for old, new in zip(lanes, model2["lanes"]):
        for side in ("left_points", "right_points"):
            for a, b in zip(old[side], new[side]):
                assert abs(a[0] - b[0]) < 1e-9 and abs(a[1] - b[1]) < 1e-9, (a, b)
        assert len(new["left_points"]) == 3 and len(new["right_points"]) == 3


def test_transformed_export_and_roundtrip_does_not_shift_sample_bands():
    """带 transformed gel + 左侧胶边留白 + 斜边泳道时，export/import 不得把 sample_bands 左移。"""
    from epcraft.gel import warp

    # 左侧留白 0.65 cm（超过半条泳道宽），右侧泳道带倾斜：漏传 transformed=True 时全道左移 1 道
    lanes = [
        _lane([(0.65, TOP_CM), (0.72, BOTTOM_CM)], [(1.35, TOP_CM), (1.42, BOTTOM_CM)]),
        _lane([(1.35, TOP_CM), (1.42, BOTTOM_CM)], [(2.10, TOP_CM), (2.22, BOTTOM_CM)]),
        _lane([(2.10, TOP_CM), (2.22, BOTTOM_CM)], [(2.90, TOP_CM), (3.08, BOTTOM_CM)]),
        _lane([(2.90, TOP_CM), (3.08, BOTTOM_CM)], [(3.75, TOP_CM), (4.00, BOTTOM_CM)]),
    ]
    peaks = [(2, 1.4), (2, 2.5), (3, 1.9), (4, 1.6), (4, 2.8)]
    peak_auto = {"2": [1.4, 2.5], "3": [1.9], "4": [1.6, 2.8]}
    bands = [{"mw": 250.0, "y_cm": 0.8}, {"mw": 100.0, "y_cm": 1.6}, {"mw": 50.0, "y_cm": 2.6}]
    names = ["M", "S1", "S2", "S3"]
    gel = {"width_cm": 5.0, "height_cm": 3.5}
    meta = {
        "lane_names": list(names),
        "prev_centres_cm": [round(_top_centre(ln), 4) for ln in lanes],
        "bands": [[float(b["mw"]), float(b["y_cm"])] for b in bands],
        "dpi": 127,
        "peak_auto": peak_auto,
    }
    model = {
        "gel": dict(gel),
        "lanes": [copy.deepcopy(ln) for ln in lanes],
        "bands": [dict(b) for b in bands],
        "marker_lane": 1,
        "meta": meta,
    }
    assert not workbench.validate(model), workbench.validate(model)

    doc = vc_file.new_doc("selftest-io-transformed")
    png = _png(60, 42)
    key, w, h = vc_file.add_image(doc, png)
    layers = workbench.make_layers(doc)
    x_ints = warp.lane_x_intervals(lanes)
    tx, ty = 220.0, 20.0
    tpng = _png(40, 40)
    tkey, tw, th = vc_file.add_image(doc, tpng)
    scale = (x_ints[-1][1] * workbench.PT) / float(tw)
    vc_file.lay_children(layers["transformed"]).append(
        vc_file.image(doc, workbench.TRANSFORMED_NAME, tkey, tw, th, tx, ty, scale)
    )
    workbench.add_workbench(
        doc, layers, model, key, w, h, x0=14.0, peaks=peaks,
        transformed_origin=(tx, ty), x_intervals=x_ints,
    )
    for j, text in enumerate(names, 1):
        vc_file.lay_children(layers["labels"]).append(
            vc_file.text(doc, "label lane %d" % j, 20.0 + 20.0 * j, 4.0, text, size=6)
        )
    document = doc["top"]["document"]

    # 1) 导出：L2 不可掉进 marker 道 L1，L4 不可被左移到 L3 而清零
    exported = _export(document, model)
    expected = [{"lane": ln, "y_cm": y} for ln, y in peaks]
    assert exported["sample_bands"] == expected, (exported["sample_bands"], expected)

    # 2) 不改内容直接导入：0 ops、不生成 peak_overrides
    clean = workbench_io.validate_export(exported, model)
    ops, merged_meta, _lines, _warns = workbench_io.plan_import(document, model, clean)
    assert ops == [], ops
    assert "peak_overrides" not in merged_meta, merged_meta

    # 3) 只改泳道名再导入：不碰 sample bands、不写入 peak_overrides
    renamed = copy.deepcopy(exported)
    renamed["lanes"][3]["name"] = "BSA-final"
    clean_r = workbench_io.validate_export(renamed, model)
    ops_r, merged_r, _lines_r, _warns_r = workbench_io.plan_import(document, model, clean_r)
    assert not any(op.get("layer") == "sample bands" for op in ops_r), ops_r
    assert "peak_overrides" not in merged_r, merged_r
    after = _apply(document, ops_r)
    m2, _ = workbench.from_document(after)
    assert _export(after, m2)["sample_bands"] == expected


def test_lane_at_requires_explicit_transformed():
    """workbench.lane_at 必须显式传 transformed，省略时立刻抛 TypeError。"""
    _doc, _document, model = _build()
    try:
        workbench.lane_at(model, 1.5, 1.0)
    except TypeError:
        pass
    else:
        raise AssertionError("workbench.lane_at(model, x, y) 省略 transformed 却没有抛 TypeError")
    assert workbench.lane_at(model, 1.5, 1.0, transformed=False) == 2
    assert workbench.lane_at(model, 1.5, 1.0, transformed=True) == 2


def test_foolproofing_and_error_messages():
    """呆测试回归：非数组 lanes 不抛 TypeError、y_cm 越界拦截、NaN/bool/目录/dpi/flank_cm 防呆。"""
    from epcraft.densitometry import measure as dens_measure
    from epcraft.gel import crop as gel_crop
    from epcraft.gel import session as gel_session
    from epcraft.workflow import workbench as wf_wb

    _doc, document, model = _build(peaks=[(2, 1.6)], meta_extra={"peak_auto": {"2": [1.6]}})
    base = _export(document, model)

    # F1: lanes 非数组（例如 int）→ 聚合 RuntimeError，不是原始 TypeError
    bad_lanes = copy.deepcopy(base)
    bad_lanes["lanes"] = 3
    _expect(lambda: workbench_io.validate_export(bad_lanes, model), "lanes 必须是非空数组")

    # F2: bands / sample_bands y_cm 超出胶面高度 → 拦截
    bad_band = copy.deepcopy(base)
    bad_band["bands"][-1]["y_cm"] = 99.0
    _expect(lambda: workbench_io.validate_export(bad_band, model), "超出胶面")
    bad_sample = copy.deepcopy(base)
    bad_sample["sample_bands"] = [{"lane": 2, "y_cm": -1.0}]
    _expect(lambda: workbench_io.validate_export(bad_sample, model), "超出胶面")

    # M5: _load_json 传入目录 → 清晰中文 RuntimeError
    with tempfile.TemporaryDirectory() as td:
        _expect(lambda: workbench_io._load_json(td), "目录")

    # F4 / F5 / F6 / F7: norm_overrides 过滤 NaN/Inf/bool；peak_override_state 强制 transformed 且对坏数据不崩
    assert gel_session.norm_overrides({"2": {"add": [float("nan"), float("inf"), True, 1.5]}}) == {2: {"add": [1.5]}}
    try:
        gel_session.peak_override_state(model, [])
    except TypeError:
        pass
    else:
        raise AssertionError("peak_override_state 省略 transformed 应抛 TypeError")
    m_bad_auto = copy.deepcopy(model)
    m_bad_auto["meta"]["peak_auto"] = {"2": 1.6}
    m_bad_auto["meta"]["peak_overrides"] = {"2": {"suppress": [1.0]}}
    ov, warns = gel_session.peak_override_state(m_bad_auto, [(1.8, "bad", None), (1.8, 1.6, None)], transformed=False)
    assert ov == {"2": {"suppress": [1.0]}}, ov
    assert any("格式无效" in w for w in warns) and any("坐标无效" in w for w in warns), warns

    # F4: vc_file.dumps 拒绝 NaN
    nan_doc = vc_file.new_doc("nan-test")
    nan_doc["top"]["document"]["bad"] = float("nan")
    _expect(lambda: vc_file.dumps(nan_doc), "NaN/Infinity")

    # F8 / M3: workflow/workbench 位置参数防呆与编号提示
    _expect(lambda: wf_wb._positions_spec("[true, 1.0]"), "收到 True")
    _expect(lambda: wf_wb._positions_spec("[[true, 1.0], [2.0, 2.0]]"), "有限数字")
    _expect(lambda: wf_wb._parse_move("0=1"), "从 1 开始")
    _expect(lambda: wf_wb._parse_move("1=nan"), "有限数字")
    _expect(lambda: wf_wb._parse_line("1=inf"), "有限数字")

    # F8: crop_face 拒绝 <=0 / NaN dpi；densitometry.measure 拒绝 NaN flank_cm
    _expect(lambda: gel_crop.crop_face("unused.png", 0.0, (0, 0, 10, 10), 5.0, 3.5, -300), "dpi 必须是正数")
    _expect(lambda: gel_crop.crop_face("unused.png", 0.0, (0, 0, 10, 10), 5.0, 3.5, float("nan")), "dpi 必须是正数")
    _expect(lambda: dens_measure({}, flank_cm=float("nan")), "有限正数")


# ---------------------------------------------------------------- 入口

TESTS = (test_export_shape, test_validate_rules, test_unmodified_roundtrip_is_noop,
         test_two_anchor_export_import_export_is_byte_identical,
         test_curved_lane_roundtrip_keeps_all_anchors,
         test_legacy_live_lane_lines_become_polylines,
         test_import_rejects_broken_shared_separator_without_writing,
         test_import_rejects_non_monotonic_left_points,
         test_import_rejects_version_1,
         test_geometry_and_names_roundtrip, test_lane_count_change_rebases_names,
         test_low_confidence_flag_propagation, test_legacy_without_peak_auto_refuses_sample_edits,
         test_import_file_is_valid_json_only, test_import_keeps_target_rows_mode_and_validates_quads,
         test_transformed_export_and_roundtrip_does_not_shift_sample_bands,
         test_lane_at_requires_explicit_transformed,
         test_foolproofing_and_error_messages)


def run():
    """→ 通过的用例数；任何断言失败都抛出去（tests 聚合入口靠异常判失败）。"""
    passed = 0
    for fn in TESTS:
        fn()
        passed += 1
    print("Workbench IO tests: %d/%d passed" % (passed, len(TESTS)))
    return passed


if __name__ == "__main__":
    run()
