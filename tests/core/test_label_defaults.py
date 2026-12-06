#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ep-60g / ep-48p：标签默认角度与「Marker 道默认不标泳道名」。

ep-60g：泳道名（label lane n）默认逆时针 90°（从下往上读），分子量标签（label band <MW>）
        仍默认 0°；显式 0.0 必须原样生效（不能被 `or` 当成「没设」），且 sync 幂等；
        旧文档里已经是 0° 的泳道名不会被新默认值强改成 90°。
ep-48p：未命名的 Marker 道默认不出 `label lane <ml>`（连占位 "?" 都不出），
        profiles.analyze / session.ask_names 也不再催它起名；显式命名或文档里已有该标签时照常。
"""
import copy
import io
import contextlib
import json
import struct
import types
import zlib

from epcraft.figure import figure
from epcraft.figure import workbench
from epcraft.gel import profiles
from epcraft.gel import session as gel_session
from epcraft.vc import doc_edit
from epcraft.vc import file as vc_file
from epcraft.workflow import config as wconfig


N = 4
MARKER = 1


def _png(w=120, h=90, rgb=(235, 235, 235)):
    """纯色 RGB PNG（stdlib；不依赖 magick）。"""
    def chunk(tag, body):
        return (struct.pack(">I", len(body)) + tag + body
                + struct.pack(">I", zlib.crc32(tag + body) & 0xffffffff))
    rows = b"".join(b"\0" + bytes(rgb) * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def _record(n=N):
    """workbench.from_record 的输入：n 条等距泳道，每条 3 条带。"""
    W, H = 6.0, 4.5
    lanes = [{"index": i, "x_cm": round(W * (i - 0.5) / n, 4), "width_cm": round(W / n, 4)}
             for i in range(1, n + 1)]
    bands = {str(i): [{"y_cm": y} for y in (1.2, 2.0, 2.8)] for i in range(1, n + 1)}
    return {"gel": {"width_cm": W, "height_cm": H}, "lanes": lanes, "bands": bands}


def _model(names=None, marker_labels=("250", "100", "50"), marker=MARKER, n=N, meta=None):
    # 默认：marker 道没名字（ep-48p 的默认场景），样品道都有名字
    names = list(names if names is not None else [None] + ["A", "B", "C"][: n - 1])
    return workbench.from_record(_record(n), names, list(marker_labels), marker, meta=meta or {})


def _report(model, names=None):
    png = _png()
    return profiles.analyze(model, png, list(names if names is not None else
                                             (model["meta"].get("lane_names") or [])))


def _wb(model):
    """targets() 要的 Workbench 画板帧（与 workbench.frame 同形，位置无所谓）。"""
    return {"artboard": (340.0, 0.0, 300.0, 300.0), "gel_x": 370.0, "gel_y": 20.0}


def _targets(model, report=None, **kw):
    report = report if report is not None else _report(model)
    return figure.targets(model, report, "KEY", (120, 90), _wb(model),
                          measure_fn=lambda t, s: (len(t) * s * 0.6, s), **kw)


def image_box(text, size, angle):
    from epcraft.gfx import text_layout
    return text_layout.box_offsets(figure.measure(text, size)[0], size, angle, "Center")


def _labels(tg):
    return {sp["name"]: sp for sp in tg["specs"] if sp["layer"] == "labels"}


def _renamed(ops):
    return [op for op in ops if op["op"] in ("create", "set_text", "rename", "delete", "move")]


# ---------------------------------------------------------------- ep-60g 默认角度

def test_default_lane_angle_is_90_and_marker_is_0():
    """新建 / 未设 label_angle 的文档：泳道名 90°（竖排），分子量标签仍 0°。"""
    assert figure.DEFAULT_LANE_LABEL_ANGLE == 90.0
    assert figure.DEFAULT_MARKER_LABEL_ANGLE == 0.0
    m = _model()
    assert "label_angle" not in m["meta"]
    lab = _labels(_targets(m))
    assert lab["label lane 2"]["angle"] == 90.0, lab["label lane 2"]
    assert lab["label band 250"]["angle"] == 0.0, lab["label band 250"]
    assert lab["label band 100"]["angle"] == 0.0
    # 竖排：框的高 = 字宽、宽 = 字高（CAP × size），与 text_layout.box_offsets 同一口径
    from epcraft.gfx import text_layout
    b90 = image_box(lab["label lane 2"]["text"], lab["label lane 2"]["size"], 90.0)
    b0 = image_box(lab["label lane 2"]["text"], lab["label lane 2"]["size"], 0.0)
    assert abs((b90[2] - b90[0]) - text_layout.CAP * lab["label lane 2"]["size"]) < 1e-9, b90
    # 竖排后：横向占位 = 字高（CAP×size），纵向占位 = 原来的字宽（阅读方向转成向上）
    assert abs((b90[3] - b90[1]) - (b0[2] - b0[0])) < 1e-9, (b90, b0)
    assert (b90[3] - b90[1]) > 0.0 and (b90[2] - b90[0]) > 0.0


def test_explicit_zero_lane_angle_survives():
    """显式 0.0（ep-meta 或 --label-angle 0）必须生效 —— 不能被 `or` 吞回 90。"""
    for meta in ({"label_angle": {"lane": 0.0}}, {"label_angle": {"lane": 0.0, "marker": 0.0}}):
        m = _model(meta=copy.deepcopy(meta))
        lab = _labels(_targets(m))
        assert lab["label lane 2"]["angle"] == 0.0, (meta, lab["label lane 2"])
        assert lab["label band 250"]["angle"] == 0.0

    # workflow.config.label_angles 的回落链：命令行 > ep-meta > 常量；0.0 不被当成「没给」
    ns = types.SimpleNamespace
    assert wconfig.label_angles(ns(label_angle=None, marker_label_angle=None), {}) == \
        {"lane": 90.0, "marker": 0.0}
    assert wconfig.label_angles(ns(label_angle=0, marker_label_angle=None), {}) == \
        {"lane": 0.0, "marker": 0.0}
    assert wconfig.label_angles(ns(label_angle=None, marker_label_angle=None),
                                {"label_angle": {"lane": 0.0, "marker": -90.0}}) == \
        {"lane": 0.0, "marker": -90.0}
    assert wconfig.label_angles(ns(label_angle=45.0, marker_label_angle=15.0),
                                {"label_angle": {"lane": 0.0, "marker": 0.0}}) == \
        {"lane": 45.0, "marker": 15.0}


def _render(model):
    """模型 → 五画板文档（真 render，然后用 from_document 读回，与 sync 同一口径）。"""
    png = _png()
    rep = profiles.analyze(model, png, model["meta"].get("lane_names") or [])
    top = vc_file.loads(vc_file.dumps(figure.build_document(model, rep, png, "t")))[0]
    return top, png, rep


def test_default_render_then_sync_is_idempotent():
    """默认 90° 渲染出来的文档，第一次 sync 就该是 0 个改动；ep-meta 不固化每道角度。"""
    m = _model()
    top, png, _rep = _render(m)
    doc = top["document"]
    lab = {n["name"]: vc_file.text_info(n)
           for n in vc_file.lay_children(vc_file.layer_by_name(doc, "labels"))}
    assert lab["label lane 2"]["angle"] == 90.0
    assert lab["label band 250"]["angle"] == 0.0
    back, _notes = workbench.from_document(doc)
    rep2 = profiles.analyze(back, png, [None] * len(back["lanes"]))
    ops, meta = figure.plan_sync(doc, back, rep2)
    assert ops == [], ops[:5]
    assert "lane_angles" not in meta, meta.get("lane_angles")


def test_explicit_zero_render_and_sync_idempotent():
    """显式 0° 渲染 → 标签水平 → ep-meta 记 0（不能丢） → 再 sync 0 个改动。"""
    m = _model(meta={"label_angle": {"lane": 0.0}})
    top, png, _rep = _render(m)
    doc = top["document"]
    lab = {n["name"]: vc_file.text_info(n)
           for n in vc_file.lay_children(vc_file.layer_by_name(doc, "labels"))}
    assert lab["label lane 2"]["angle"] == 0.0
    back, _notes = workbench.from_document(doc)
    rep2 = profiles.analyze(back, png, [None] * len(back["lanes"]))
    ops, meta = figure.plan_sync(doc, back, rep2)
    assert ops == [], ops[:5]
    # 默认角与每道角一致（都是 0）→ 不固化 lane_angles
    assert "lane_angles" not in meta, meta.get("lane_angles")
    # 再读回 + 再 sync：仍是 0 个改动（角度已固化在 ep-meta 里也不会引起「改」）
    back2, _n = workbench.from_document(doc)
    assert figure.plan_sync(doc, back2, profiles.analyze(back2, png, [None] * (N - 1)))[0] == []


def test_old_document_zero_degree_labels_stay_zero():
    """旧文档里已有的 0° `label lane n`：新默认 90° 不许把它强改回去。"""
    m = _model()                                   # 走新默认（90°）
    top, png, _rep = _render(m)
    doc = top["document"]
    lab_nodes = {n["name"]: n for n in vc_file.lay_children(vc_file.layer_by_name(doc, "labels"))}
    for nm in ("label lane 2", "label lane 3"):    # 模拟「旧文档」：这两条字是水平的
        node = lab_nodes[nm]
        info = vc_file.text_info(node)
        node["kind"]["xf"] = vc_file.rot_xf(info["x"], info["y"], 0.0)
        node.pop("bbox_angle", None)
    back, _notes = workbench.from_document(doc)
    rep2 = profiles.analyze(back, png, [None] * len(back["lanes"]))
    ops, meta = figure.plan_sync(doc, back, rep2)
    assert not [op for op in ops if op["op"] == "create" and op["layer"] == "labels"], ops[:6]
    assert all(vc_file.text_info(lab_nodes[nm])["angle"] == 0.0 or
               not any(op.get("id") == lab_nodes[nm]["id"] and op["op"] in ("delete", "create")
                       for op in ops) for nm in ("label lane 2", "label lane 3"))
    figure.apply_ops_json(top, ops)
    assert vc_file.text_info(lab_nodes["label lane 2"])["angle"] == 0.0, "旧 0° 标签被强改成竖排"
    assert meta["lane_angles"][1] == 0.0 and meta["lane_angles"][2] == 0.0, meta["lane_angles"]
    # 固化之后仍然幂等
    back2, _n = workbench.from_document(doc)
    assert figure.plan_sync(doc, back2, profiles.analyze(back2, png, [None] * (N - 1)))[0] == []


def test_single_lane_zero_override_on_global_90():
    """全局 90° 但单道显式 angle: 0 → 该道水平，别的道仍 90，且写进 ep-meta 不会回弹。"""
    m = _model(meta={"label_angle": {"lane": 90.0}, "lane_angles": [None, None, 0.0, None]})
    lab = _labels(_targets(m))
    assert lab["label lane 2"]["angle"] == 90.0
    assert lab["label lane 3"]["angle"] == 0.0

    top, png, _rep = _render(m)
    doc = top["document"]
    lab_nodes = {n["name"]: n for n in vc_file.lay_children(vc_file.layer_by_name(doc, "labels"))}
    assert vc_file.text_info(lab_nodes["label lane 3"])["angle"] == 0.0
    back, _n = workbench.from_document(doc)
    ops, meta = figure.plan_sync(doc, back, profiles.analyze(back, png, [None] * N))
    assert ops == [], ops[:5]
    assert meta["lane_angles"][2] == 0.0, meta["lane_angles"]


# ---------------------------------------------------------------- ep-48p Marker 道默认不标

def test_unnamed_marker_lane_gets_no_label():
    """未命名的 Marker 道：Figure 上不生成 `label lane <ml>`（连 "?" 都不出）。"""
    m = _model(names=[None, "", "", ""])
    assert m["meta"]["lane_names"][MARKER - 1] is None
    lab = _labels(_targets(m))
    assert "label lane %d" % MARKER not in lab, sorted(lab)
    assert not [nm for nm in lab if nm.startswith("label lane ")], "样品道都是空的，不该有泳道名"


def test_unnamed_marker_lane_not_nagged():
    """profiles.analyze 与 session.ask_names 都不再把未命名的 marker 道当「还差个名字」。"""
    names = [None, None, "A", None]
    m = _model(names=names)
    rep = profiles.analyze(m, _png(), names)
    notes = rep.get("notes") or []
    assert not any("泳道 %d 还没有名字" % MARKER in n for n in notes), notes
    assert any("泳道 2 还没有名字" in n for n in notes), notes     # 样品道照旧催

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        gel_session.ask_names(m)
    printed = out.getvalue()
    assert printed, "样品道未命名时仍应提示"
    assert "[1]" not in printed and "1]" not in printed, printed


def test_ask_names_silent_when_only_marker_unnamed():
    """只有 Marker 道没名字 → ask_names 完全安静。"""
    m = _model(names=[None, "A", "B", "C"])
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        gel_session.ask_names(m)
    assert out.getvalue() == "", out.getvalue()


def test_named_marker_lane_still_labeled():
    """显式给 Marker 道起名（"M"）→ 照常出标签。"""
    m = _model(names=["M", "", "", ""])
    lab = _labels(_targets(m))
    assert lab["label lane %d" % MARKER]["text"] == "M"
    assert lab["label lane %d" % MARKER]["angle"] == 90.0


def test_existing_marker_label_node_survives():
    """文档里已有 `label lane <ml>`（用户之前起过名）→ 保留，不被「默认不标」删掉。"""
    top, png, _rep = _render(_model(names=["M", "A", "", ""]))
    doc = top["document"]
    lab_layer = vc_file.layer_by_name(doc, "labels")
    ml_node = next(n for n in vc_file.lay_children(lab_layer) if n["name"] == "label lane %d" % MARKER)
    back, _notes = workbench.from_document(doc)
    back["meta"]["lane_names"] = [None, "A", "", ""]          # ep-meta 说没名字，但标签对象在
    labels = {n["name"]: vc_file.text_info(n) for n in vc_file.lay_children(lab_layer)}
    rep = profiles.analyze(back, png, [None] * len(back["lanes"]))
    tg = _targets(back, rep, labels=labels)
    got = _labels(tg)
    assert "label lane %d" % MARKER in got, sorted(got)
    assert got["label lane %d" % MARKER]["text"] == "M"
    # sync 也不删它（文档里有对象 → keep_ids 命中 wanted_labels）
    ops, _meta = figure.plan_sync(doc, back, rep)
    assert not any(op.get("id") == ml_node["id"] and op["op"] == "delete" for op in ops), ops[:5]
    assert figure.plan_sync(doc, back, rep)[0] == []


def test_render_document_has_no_marker_lane_label():
    """整份 render：未命名 Marker 道在 labels 层里根本没有 `label lane 1`。"""
    m = _model(names=[None, "", "", ""])
    top, _png_, _rep = _render(m)
    names = [n["name"] for n in vc_file.lay_children(vc_file.layer_by_name(top["document"], "labels"))]
    assert "label lane %d" % MARKER not in names, names
    assert all(nm.startswith("label band ") for nm in names), names


# ---------------------------------------------------------------- workbench_io 不误写 "?"

def _io_doc(model):
    top, _png_, _rep = _render(model)
    return top, top["document"]


def test_workbench_io_does_not_write_placeholder_for_marker():
    """workbench_io.plan_import 对未命名 marker 道不建 `"?"`；导出里它是 null。"""
    from epcraft.figure import workbench_io
    src_model = _model(names=[None, "A", "", ""])
    top, document = _io_doc(src_model)
    data = workbench_io.build_export(document, src_model)
    # lanes.json 的约定：没标名字的 Marker 道导出成 ""（不是 "?"，也不是 null）
    assert data["lanes"][MARKER - 1]["name"] == "", data["lanes"]
    clean = workbench_io.validate_export(data, src_model)
    ops, meta, _lines, _warns = workbench_io.plan_import(document, src_model, clean)
    assert not [op for op in ops if op["op"] == "create" and op["layer"] == "labels"], ops[:6]
    # 未命名 marker 道在 ep-meta 里落成 ""（空串 = 没名字），不是 None（= 占位 "?"）
    assert meta["lane_names"][MARKER - 1] == ""


def test_workbench_io_clearing_marker_name_removes_placeholder():
    """Marker 道有标签对象时把 name 显式清成 ""：不写 "?"，写成空串（随后 sync 会删掉它）。"""
    from epcraft.figure import workbench_io
    src_model = _model(names=["M", "A", "", ""])
    top, document = _io_doc(src_model)
    data = workbench_io.build_export(document, src_model)
    assert data["lanes"][MARKER - 1]["name"] == "M"
    data["lanes"][MARKER - 1]["name"] = ""
    clean = workbench_io.validate_export(data, document and src_model)
    ops, merged, _lines, _warns = workbench_io.plan_import(document, src_model, clean)
    st = [op for op in ops if op["op"] == "set_text" and "label lane" in
          next((n["name"] for n in vc_file.lay_children(vc_file.layer_by_name(document, "labels"))
                if n["id"] == op["id"]), "")]
    assert st and st[0]["text"] == "", st
    assert merged["lane_names"][MARKER - 1] == ""


def test_clearing_named_marker_lane_removes_label():
    """已命名的 marker 道被显式清空（文字改成 ""）→ sync 删掉标签，ep-meta 记 ""，且不复活 "?"。"""
    m = _model(names=["M", "A", "", ""])
    top, png, _rep = _render(m)
    doc = json.loads(json.dumps(top["document"]))
    lab = vc_file.layer_by_name(doc, "labels")
    node = [n for n in vc_file.lay_children(lab) if n["name"] == "label lane 1"][0]
    node["kind"]["runs"][0]["text"] = ""            # lane-label 清空：set_text → ""
    back, _notes = workbench.from_document(doc)
    back["meta"]["lane_names"] = [None, "A", "", ""]
    rep = profiles.analyze(back, png, ["", "A", "", ""])
    ops, meta = figure.plan_sync(doc, back, rep)
    deleted = {op["id"] for op in ops if op["op"] == "delete"}
    assert node["id"] in deleted, "清空后 marker 的泳道名标签没被删"
    figure.apply_ops_json(top, ops)
    names = [n["name"] for n in vc_file.lay_children(vc_file.layer_by_name(top["document"], "labels"))]
    assert "label lane 1" not in names, names
    assert meta["lane_names"][MARKER - 1] in (None, ""), meta["lane_names"]


def test_unnamed_marker_on_other_side_lane_still_placeholder():
    """只有 Marker 道被免标：未命名的样品道照旧出占位 "?"。"""
    m = _model(names=[None, None, "B", None])
    lab = _labels(_targets(m))
    assert "label lane %d" % MARKER not in lab
    assert lab["label lane 2"]["text"] == figure.UNNAMED
    assert lab["label lane 4"]["text"] == figure.UNNAMED


def test_doc_edit_clear_marker_name_then_sync_removes_label():
    """用户路径：`epcraft edit --name 1=` 把 marker 道清空 → 标签删掉，ep-meta 记 ""，二次 sync 幂等。"""
    m = _model(names=["M", "A", "", ""])
    top, png, _rep = _render(m)
    ops, lines = doc_edit.plan_edit(top["document"], m, names={MARKER: ""})
    assert [op["op"] for op in ops] == ["set_text"] and ops[0]["text"] == "", ops
    assert lines and "1=（空）" in lines[0], lines
    figure.apply_ops_json(top, ops)
    doc = top["document"]
    back, _notes = workbench.from_document(doc)
    rep = profiles.analyze(back, png, back["meta"]["lane_names"])
    ops2, meta = figure.plan_sync(doc, back, rep)
    assert "label lane %d" % MARKER not in [n["name"] for n in
                                            vc_file.lay_children(vc_file.layer_by_name(doc, "labels"))
                                            if n["id"] not in {op["id"] for op in ops2 if op["op"] == "delete"}]
    figure.apply_ops_json(top, ops2)
    names = [n["name"] for n in vc_file.lay_children(vc_file.layer_by_name(top["document"], "labels"))]
    assert "label lane %d" % MARKER not in names, names
    assert meta["lane_names"][MARKER - 1] == "", meta["lane_names"]
    back2, _n = workbench.from_document(top["document"])
    assert figure.plan_sync(top["document"], back2,
                            profiles.analyze(back2, png, back2["meta"]["lane_names"]))[0] == []
