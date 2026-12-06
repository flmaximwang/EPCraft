"""ep-7mo.5：新文档默认 K=3、普通重跑 0 改动、旧工程显式迁移（就地重采样 + 目标行）。"""
import argparse
import copy
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from epcraft.figure import workbench as fwb
from epcraft.gel import lane_mapping
from epcraft.vc import control, file as vc_file
from epcraft.workflow import document, lane_targets
from epcraft.workflow import layout as wlayout
from epcraft.workflow import workbench as wworkbench
from ..gel.test_marker_redetect import DPI, H_CM, LANES, MARK_PASS, PAD_CM, PPC, W_CM, _marker_cfg, gel_png
from .test_pipeline import _Tabs, _cli, _run


def _scene(root):
    """跑一遍合成全流程 → (doc, photo, preset, tabs 的磁盘文档)。"""
    photo = root / "photo.png"
    photo.write_bytes(gel_png(MARK_PASS, pad_cm=PAD_CM))
    preset = root / "gel.json"
    preset.write_text(json.dumps({"name": "synthetic", "width_cm": W_CM, "height_cm": H_CM,
                                  "lane_count": len(LANES),
                                  "lane_pitch_cm": W_CM / len(LANES)}), encoding="utf-8")
    markers = _marker_cfg(str(root / "test"))["path"]
    offsets = round(PAD_CM * PPC)
    bbox = f"{offsets},{offsets},{offsets + round(W_CM * PPC)},{offsets + round(H_CM * PPC)}"
    doc = root / "result.vectorcraft"
    tabs = _Tabs()
    with patch.object(control, "listening", return_value=True), patch.object(control, "Client", return_value=tabs):
        _run("pipeline", photo, "--out", doc, "--gel-size", preset, "--markers", markers,
             "--rect", bbox, "--no-rotate", "--dpi", DPI)
    return doc, photo, preset, tabs


def _seps(document_json):
    lay = vc_file.layer_by_name(document_json, "lanes")
    out = []
    for n in vc_file.lay_children(lay):
        assert n["kind"]["type"] == "path", n
        out.append([tuple(a["p"]) for a in n["kind"]["path"]["subpaths"][0]["anchors"]])
    return out


def _layer_children(document_json, layer_name):
    layer = vc_file.layer_by_name(document_json, layer_name)
    return vc_file.lay_children(layer) if layer is not None else []


def _label_nodes(document_json):
    out = {}
    for node in _layer_children(document_json, "lane target labels"):
        head = (node.get("name") or "").split(".")[0]
        if not head.startswith("label "):
            continue
        ordinal = int(head.split()[1])
        assert ordinal not in out, "label %d 重名" % ordinal
        out[ordinal] = node
    return out


def _assert_lane_targets(document_json, meta):
    """spec §3.1：02 - Lanes 上 K 条全宽水平 guide 线 + K 个 guide 标签。"""
    mapping = lane_mapping.mapping_of(meta)
    k = mapping["anchor_count"]
    rows = mapping["target_y_cm"]
    assert len(rows) == k, (k, rows)
    geometry = fwb.exact_geometry(document_json)
    gx, gy = (float(v) for v in geometry["origin"])
    full_width = float(geometry["width_cm"]) * fwb.PT

    targets = lane_targets.target_nodes(document_json)
    assert sorted(targets) == list(range(1, k + 1)), sorted(targets)
    lane_rect = wlayout.board_rect(document_json, "Lanes")
    transformation = wlayout.board_rect(document_json, "Transformation")
    for j in range(1, k + 1):
        node = targets[j]
        assert (node.get("kind") or {}).get("guide"), "target %d 不是 guide" % j
        points = vc_file.path_points(node)
        assert len(points) == 2, (j, points)
        (x0, y0), (x1, y1) = points
        assert abs(x0 - gx) < 1e-6 and abs(x1 - (gx + full_width)) < 1e-6, (j, points)
        assert abs(y0 - y1) < 1e-6, (j, points)
        want_y = gy + float(rows[j - 1]) * fwb.PT
        assert abs(y0 - want_y) < 1e-6, (j, y0, want_y)
        assert lane_rect[1] <= y0 <= lane_rect[1] + lane_rect[3], (j, lane_rect, y0)
        assert not (transformation[1] < y0 < transformation[1] + transformation[3]), \
            "target %d 画到 03 - Transformation 上了" % j

    labels = _label_nodes(document_json)
    assert sorted(labels) == list(range(1, k + 1)), sorted(labels)
    for j in range(1, k + 1):
        node = labels[j]
        assert (node.get("kind") or {}).get("guide"), "label %d 不是 guide" % j
        points = vc_file.path_points(node)
        assert points, "label %d 没有轮廓" % j
        top = min(p[1] for p in points)
        want_y = gy + float(rows[j - 1]) * fwb.PT
        assert 0.0 < want_y - top < 12.0, (j, top, want_y)

    # 水平线 / 标签只属于 lane targets / lane target labels 两层，绝不在拉直图里
    names = [node.get("name") or "" for node in _layer_children(document_json, "transformed")]
    assert not [name for name in names if name.startswith(("target ", "label "))], names


def _run_cli(*argv):
    tabs = _Tabs()
    with patch.object(control, "listening", return_value=True), \
            patch.object(control, "Client", return_value=tabs):
        return _run(*argv)


def test_new_document_default_k3_and_plain_rerun_changes_nothing():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, preset, tabs = _scene(root)
        top, _blobs = vc_file.read(doc)
        meta = document.load_meta(top["document"])
        mapping = lane_mapping.mapping_of(meta)
        assert mapping["anchor_count"] == 3 and len(mapping["target_y_cm"]) == 3
        seps = fwb.exact_geometry(top["document"])["separators"]      # cm 口径（未四舍五入）
        assert len(seps) == len(LANES) + 1 and all(len(s) == 3 for s in seps), seps
        # 首末目标高度 = 全体分隔线首 / 末锚点 y 的中位数，中间等距
        top_y = sorted(s[0][1] for s in seps)
        bot_y = sorted(s[-1][1] for s in seps)
        rows = mapping["target_y_cm"]
        assert abs(rows[0] - top_y[len(top_y) // 2]) < 1e-9
        assert abs(rows[-1] - bot_y[len(bot_y) // 2]) < 1e-9
        assert abs(rows[1] - (rows[0] + rows[-1]) / 2.0) < 1e-9

        before = doc.read_bytes()
        tabs2 = _Tabs()
        with patch.object(control, "listening", return_value=True), \
                patch.object(control, "Client", return_value=tabs2):
            out = _run("canvas", "crop-to-lanes", doc, "--gel-size", preset)
        assert "0 个改动" in out, out
        assert doc.read_bytes() == before, "普通重跑必须 0 改动（不碰源点 / 目标数组）"


def _make_legacy(doc, legacy, clear_targets=False):
    """把合成文档退回旧工程：去掉 lane_mapping、分隔线压回 2 锚点（端点保留）。

    `clear_targets=True` 连 `lane targets` / `lane target labels` 一起清空，得到
    “还没有参考水平线”的旧工程（spec §3.4）。
    """
    top, blobs = vc_file.read(doc)
    document_json = top["document"]
    meta = document.load_meta(document_json)
    node, _parsed = vc_file.doc_meta(document_json)
    lang = meta.pop("lane_mapping")
    node["kind"]["runs"][0]["text"] = json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
    del node["kind"]["runs"][1:]
    lay = vc_file.layer_by_name(document_json, "lanes")
    for n in vc_file.lay_children(lay):
        anchors = n["kind"]["path"]["subpaths"][0]["anchors"]
        anchors[:] = [anchors[0], anchors[-1]]
    if clear_targets:
        for layer_name in ("lane targets", "lane target labels"):
            layer = vc_file.layer_by_name(document_json, layer_name)
            if layer is not None:
                vc_file.lay_children(layer).clear()
    vc_file.write({"top": top, "blobs": blobs}, str(legacy))
    return lang, fwb.exact_geometry(document_json)["separators"]


def test_explicit_migration_from_legacy_keeps_endpoints_and_downstream():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, preset, _tabs = _scene(root)
        legacy = root / "legacy.vectorcraft"
        _lang, old_seps = _make_legacy(doc, legacy)
        top_before, _blobs = vc_file.read(legacy)
        meta_before = document.load_meta(top_before["document"])
        assert "lane_mapping" not in meta_before
        gel_before = vc_file.gel_node(top_before["document"])["kind"]["key"]
        bands_before = json.dumps(vc_file.lay_children(
            vc_file.layer_by_name(top_before["document"], "marker bands")), sort_keys=True)
        assert all(len(s) == 2 for s in old_seps)

        tabs = _Tabs()
        with patch.object(control, "listening", return_value=True), \
                patch.object(control, "Client", return_value=tabs):
            wworkbench.cmd_crop_to_lanes(argparse.Namespace(
                doc=str(legacy), port=1, rebuild_lane_anchors=True))

        top, _blobs = vc_file.read(legacy)
        meta = document.load_meta(top["document"])
        mapping = lane_mapping.mapping_of(meta)
        assert mapping["anchor_count"] == 3 and len(mapping["target_y_cm"]) == 3
        assert mapping["target_y_cm"] == sorted(mapping["target_y_cm"])
        seps = fwb.exact_geometry(top["document"])["separators"]
        assert len(seps) == len(old_seps) and all(len(s) == 3 for s in seps)
        for old, new in zip(old_seps, seps):
            assert abs(old[0][0] - new[0][0]) < 1e-6 and abs(old[0][1] - new[0][1]) < 1e-6
            assert abs(old[-1][0] - new[-1][0]) < 1e-6 and abs(old[-1][1] - new[-1][1]) < 1e-6
            assert old[0][1] < new[1][1] < old[-1][1], "中间锚点必须落在旧首末之间"
        # 迁移只碰 lanes 层 + ep-meta：拉直图 / 检带结果原样保留
        assert vc_file.gel_node(top["document"])["kind"]["key"] == gel_before
        assert json.dumps(vc_file.lay_children(
            vc_file.layer_by_name(top["document"], "marker bands")), sort_keys=True) == bands_before
        assert "transform" in meta and meta["transform"] == meta_before["transform"]

        # 迁移之后再普通跑：目标数组与源点都不许被重算
        rows = list(mapping["target_y_cm"])
        seps_now = [list(s) for s in seps]
        before = legacy.read_bytes()
        tabs2 = _Tabs()
        with patch.object(control, "listening", return_value=True), \
                patch.object(control, "Client", return_value=tabs2):
            out = _run("canvas", "crop-to-lanes", legacy, "--gel-size", preset)
        assert "0 个改动" in out, out
        assert legacy.read_bytes() == before
        top, _blobs = vc_file.read(legacy)
        assert lane_mapping.mapping_of(document.load_meta(top["document"]))["target_y_cm"] == rows
        assert fwb.exact_geometry(top["document"])["separators"] == seps_now


def test_legacy_without_rebuild_is_never_migrated():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, preset, _tabs = _scene(root)
        legacy = root / "legacy.vectorcraft"
        _make_legacy(doc, legacy)
        before = legacy.read_bytes()
        tabs = _Tabs()
        with patch.object(control, "listening", return_value=True), \
                patch.object(control, "Client", return_value=tabs):
            _run("canvas", "crop-to-lanes", legacy, "--gel-size", preset)
        assert legacy.read_bytes() == before, "旧工程没有 --rebuild-lane-anchors 必须逐字节不变"
        assert "lane_mapping" not in document.load_meta(vc_file.read(legacy)[0]["document"])


def test_anchor_count_change_requires_explicit_rebuild():
    """改 K 必须同时显式重建（CLI 旗标在 .2 接；这里直接测 cmd 的校验）。"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)
        before = doc.read_bytes()
        tabs = _Tabs()
        try:
            with patch.object(control, "listening", return_value=True), \
                    patch.object(control, "Client", return_value=tabs):
                wworkbench.cmd_crop_to_lanes(argparse.Namespace(
                    doc=str(doc), port=1, anchor_count=2))
        except RuntimeError as e:
            assert "--rebuild-lane-anchors" in str(e), str(e)
        else:
            raise AssertionError("改 K 不给 --rebuild-lane-anchors 该被拒绝")
        assert doc.read_bytes() == before, "拒绝时什么都不写"


def test_manual_anchor_count_five_draws_targets_and_labels_on_lanes():
    """spec §3.1：5 锚点 + 02 - Lanes 上 5 条全宽水平 guide 线 / 5 个 guide 标签。"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)
        out = _run_cli("lanes", "lane-position", doc, "--mode", "manual",
                       "--anchor-count", "5")
        assert "K = 5" in out, out

        top, _blobs = vc_file.read(doc)
        document_json = top["document"]
        meta = document.load_meta(document_json)
        mapping = lane_mapping.mapping_of(meta)
        assert mapping["anchor_count"] == 5 and len(mapping["target_y_cm"]) == 5
        seps = _seps(document_json)
        assert len(seps) == len(LANES) + 1
        assert all(len(sep) == 5 for sep in seps), [len(sep) for sep in seps]
        _assert_lane_targets(document_json, meta)


def test_auto_anchor_count_two_prunes_and_rerun_is_byte_identical():
    """spec §3.2：缩回 K=2 修剪 target/label 3..5；同参数重跑 0 改动且逐字节不变。"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)
        _run_cli("lanes", "lane-position", doc, "--mode", "manual", "--anchor-count", "5")

        out = _run_cli("lanes", "lane-position", doc, "--mode", "auto", "--anchor-count", "2")
        assert "K = 2" in out, out
        top, _blobs = vc_file.read(doc)
        document_json = top["document"]
        meta = document.load_meta(document_json)
        mapping = lane_mapping.mapping_of(meta)
        assert mapping["anchor_count"] == 2 and len(mapping["target_y_cm"]) == 2
        assert all(len(sep) == 2 for sep in _seps(document_json))
        assert sorted(lane_targets.target_nodes(document_json)) == [1, 2]
        assert sorted(_label_nodes(document_json)) == [1, 2]
        _assert_lane_targets(document_json, meta)

        before = doc.read_bytes()
        again = _run_cli("lanes", "lane-position", doc, "--mode", "auto",
                         "--anchor-count", "2")
        assert "0 个改动" in again, again
        assert doc.read_bytes() == before, "同参数重跑必须逐字节不变"


def test_manual_move_on_curved_separator_keeps_curvature():
    """spec §3.3：--move 只平移锚点，不把弯边拉直。"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)

        top, blobs = vc_file.read(doc)
        document_json = top["document"]
        lanes = vc_file.layer_by_name(document_json, "lanes")
        separator = vc_file.lay_children(lanes)[1]
        anchors = separator["kind"]["path"]["subpaths"][0]["anchors"]
        assert len(anchors) == 3
        anchors[1]["p"][0] = float(anchors[1]["p"][0]) + 0.4 * fwb.PT   # 把边拖弯
        vc_file.write({"top": top, "blobs": blobs}, str(doc))

        top, _blobs = vc_file.read(doc)
        meta_before = document.load_meta(top["document"])
        rows_before = list(lane_mapping.mapping_of(meta_before)["target_y_cm"])
        before = _seps(top["document"])

        _run_cli("lanes", "lane-position", doc, "--mode", "manual", "--move", "2=+0.05")

        top, _blobs = vc_file.read(doc)
        document_json = top["document"]
        after = _seps(document_json)
        shift = 0.05 * fwb.PT
        assert len(after[1]) == 3, "弯边被拉直了：%r" % (after[1],)
        for old, new in zip(before[1], after[1]):
            assert abs(new[0] - (old[0] + shift)) < 1e-6, (old, new)
            assert abs(new[1] - old[1]) < 1e-6, (old, new)
        assert after[1][1][0] - after[1][0][0] > 5.0, "中间锚点仍应明显偏离首末弦"
        for index in (0, 2, 3):                     # 没点名的分隔线原样不动
            assert after[index] == before[index], index

        meta = document.load_meta(document_json)
        assert lane_mapping.mapping_of(meta)["target_y_cm"] == rows_before
        _assert_lane_targets(document_json, meta)


def test_legacy_move_without_anchor_count_stays_legacy_then_anchor_count_migrates():
    """spec §3.4：旧工程不给 K 保持原样；给 K=4 才启用 lane_mapping 并画参考线。"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)
        legacy = root / "legacy.vectorcraft"
        _lang, old_seps = _make_legacy(doc, legacy, clear_targets=True)

        top_before, _blobs = vc_file.read(legacy)
        document_json = top_before["document"]
        assert "lane_mapping" not in document.load_meta(document_json)
        assert _layer_children(document_json, "lane targets") == []
        assert _layer_children(document_json, "lane target labels") == []
        assert all(len(sep) == 2 for sep in old_seps)
        before_seps = _seps(document_json)

        _run_cli("lanes", "lane-position", legacy, "--mode", "manual", "--move", "2=+0.02")

        top, _blobs = vc_file.read(legacy)
        document_json = top["document"]
        meta = document.load_meta(document_json)
        assert "lane_mapping" not in meta, "旧工程没给 --anchor-count 不该被悄悄迁移"
        assert _layer_children(document_json, "lane targets") == []
        assert _layer_children(document_json, "lane target labels") == []
        seps = _seps(document_json)
        assert all(len(sep) == 2 for sep in seps), [len(sep) for sep in seps]
        for old, new in zip(before_seps[1], seps[1]):
            assert abs(new[0] - (old[0] + 0.02 * fwb.PT)) < 1e-6
            assert abs(new[1] - old[1]) < 1e-6

        _run_cli("lanes", "lane-position", legacy, "--mode", "manual", "--anchor-count", "4")

        top, _blobs = vc_file.read(legacy)
        document_json = top["document"]
        meta = document.load_meta(document_json)
        mapping = lane_mapping.mapping_of(meta)
        assert mapping["anchor_count"] == 4 and len(mapping["target_y_cm"]) == 4
        assert all(len(sep) == 4 for sep in _seps(document_json))
        _assert_lane_targets(document_json, meta)


def test_crop_to_lanes_rebuild_anchor_count_syncs_targets_and_labels():
    """spec §3.4/§3.5：crop-to-lanes --rebuild-lane-anchors --anchor-count 同步 02 - Lanes。"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)
        legacy = root / "legacy.vectorcraft"
        _make_legacy(doc, legacy, clear_targets=True)

        out = _run_cli("canvas", "crop-to-lanes", doc,
                       "--rebuild-lane-anchors", "--anchor-count", "5")
        assert "K = 5" in out, out
        top, _blobs = vc_file.read(doc)
        document_json = top["document"]
        meta = document.load_meta(document_json)
        assert lane_mapping.mapping_of(meta)["anchor_count"] == 5
        assert all(len(sep) == 5 for sep in _seps(document_json))
        _assert_lane_targets(document_json, meta)

        # 旧工程同样能从 0 条参考线直接建出 4 条
        legacy_out = _run_cli("canvas", "crop-to-lanes", legacy,
                              "--rebuild-lane-anchors", "--anchor-count", "4")
        assert "K = 4" in legacy_out, legacy_out
        top, _blobs = vc_file.read(legacy)
        document_json = top["document"]
        meta = document.load_meta(document_json)
        assert lane_mapping.mapping_of(meta)["anchor_count"] == 4
        assert all(len(sep) == 4 for sep in _seps(document_json))
        _assert_lane_targets(document_json, meta)


def test_pipeline_crop_to_lanes_rebuild_keeps_curved_separators():
    """spec §2.3：pipeline 的 --mode 是标签规则（"label"），不能漏进 lane-position 触发 auto 重种子。

    `--entry=crop-to-lanes --anchor-count 5 --rebuild-lane-anchors` 之后紧接的 `lane-position`
    必须按 manual 保留刚重采样出来的弯边，而不是把分隔线拉直；02 - Lanes 仍要有 5 条目标线。
    """
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)

        top, blobs = vc_file.read(doc)
        document_json = top["document"]
        separator = vc_file.lay_children(vc_file.layer_by_name(document_json, "lanes"))[1]
        anchors = separator["kind"]["path"]["subpaths"][0]["anchors"]
        assert len(anchors) == 3
        anchors[1]["p"][0] = float(anchors[1]["p"][0]) + 0.4 * fwb.PT       # 把第二条分隔线拖弯
        vc_file.write({"top": top, "blobs": blobs}, str(doc))

        out = _run_cli("pipeline", doc, "--entry", "crop-to-lanes",
                       "--anchor-count", "5", "--rebuild-lane-anchors")
        assert "K = 5" in out, out

        top, _blobs = vc_file.read(doc)
        document_json = top["document"]
        meta = document.load_meta(document_json)
        assert lane_mapping.mapping_of(meta)["anchor_count"] == 5
        seps = _seps(document_json)
        assert all(len(sep) == 5 for sep in seps), [len(sep) for sep in seps]
        middle = seps[1][2]
        chord = (seps[1][0][0] + seps[1][-1][0]) / 2.0
        assert abs(middle[0] - chord) > 5.0, "弯边被 lane-position 的 auto 分支拉直了：%r" % (seps[1],)
        targets = lane_targets.target_nodes(document_json)
        assert sorted(targets) == [1, 2, 3, 4, 5], sorted(targets)
        assert len(_layer_children(document_json, "lane targets")) == 5
        _assert_lane_targets(document_json, meta)


def test_lanes_to_transform_refreshes_label_and_extends_lanes_board():
    """spec §3.5：拖动 target j 刷新 label j；目标超出胶面时延伸 Lanes 板且不重叠。"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)

        top, blobs = vc_file.read(doc)
        document_json = top["document"]
        rows_before = list(lane_mapping.mapping_of(document.load_meta(document_json))["target_y_cm"])
        label_tops = {j: min(p[1] for p in vc_file.path_points(node))
                      for j, node in _label_nodes(document_json).items()}

        target_2 = lane_targets.target_nodes(document_json)[2]
        for anchor in target_2["kind"]["path"]["subpaths"][0]["anchors"]:
            anchor["p"][1] = float(anchor["p"][1]) + 0.3 * fwb.PT
        vc_file.write({"top": top, "blobs": blobs}, str(doc))

        _run_cli("canvas", "lanes-to-transform", doc)

        top, _blobs = vc_file.read(doc)
        document_json = top["document"]
        meta = document.load_meta(document_json)
        rows = lane_mapping.mapping_of(meta)["target_y_cm"]
        assert abs(rows[1] - (rows_before[1] + 0.3)) < 1e-4, (rows_before, rows)
        new_tops = {j: min(p[1] for p in vc_file.path_points(node))
                    for j, node in _label_nodes(document_json).items()}
        for j, node in _label_nodes(document_json).items():
            assert (node.get("kind") or {}).get("guide"), "label %d 不是 guide" % j
        assert abs((new_tops[2] - label_tops[2]) - 0.3 * fwb.PT) < 1e-4, (label_tops, new_tops)
        assert abs(new_tops[1] - label_tops[1]) < 1e-6, (label_tops, new_tops)
        assert abs(new_tops[3] - label_tops[3]) < 1e-6, (label_tops, new_tops)
        _assert_lane_targets(document_json, meta)

        # 目标 K=6.5 cm > 胶面 3.5 cm：Lanes 板向下延伸，五块画板仍互不重叠
        _run_cli("canvas", "lanes-to-transform", doc,
                 "--target-heights-cm", "0.15,1.7725,6.5")

        top, _blobs = vc_file.read(doc)
        document_json = top["document"]
        meta = document.load_meta(document_json)
        rows = lane_mapping.mapping_of(meta)["target_y_cm"]
        assert abs(rows[-1] - 6.5) < 1e-6, rows
        lane_rect = wlayout.board_rect(document_json, "Lanes")
        assert abs(lane_rect[3] - (6.5 + 2 * fwb.MARGIN_CM) * fwb.PT) < 1e-6, lane_rect
        rects = {name: wlayout.board_rect(document_json, name) for name in wlayout.BOARDS}
        wlayout.assert_no_overlap(rects)
        _assert_lane_targets(document_json, meta)



def _layer_snapshot(document_json, name):
    return json.dumps(_layer_children(document_json, name), sort_keys=True, ensure_ascii=False)


def _drag_target(document_json, ordinal, dy_cm, dx_pt=0.0):
    """在磁盘文档上拖 target ordinal：竖直挪 dy_cm，可带水平漂移（x 不参与目标行校验）。"""
    node = lane_targets.target_nodes(document_json)[ordinal]
    for anchor in node["kind"]["path"]["subpaths"][0]["anchors"]:
        anchor["p"][0] = float(anchor["p"][0]) + dx_pt
        anchor["p"][1] = float(anchor["p"][1]) + dy_cm * fwb.PT


def _add_canvas_line(document_json, name, y_cm, dx_pt=0.0):
    """在 lane targets 图层手画一条全宽水平线（普通路径，不是 guide），返回该节点。"""
    layer = vc_file.layer_by_name(document_json, "lane targets")
    kids = vc_file.lay_children(layer)
    node = copy.deepcopy(kids[0])
    node["id"] = max(int(n["id"]) for _layer, n in vc_file.walk(document_json)) + 1
    node["name"] = name
    node["kind"].pop("guide", None)
    gx, gy = vc_file.doc_origin(document_json)
    width = float(fwb.exact_geometry(document_json)["width_cm"]) * fwb.PT
    node["kind"]["path"]["subpaths"] = [{"anchors": [
        {"p": [gx + dx_pt, gy + y_cm * fwb.PT]},
        {"p": [gx + width + dx_pt, gy + y_cm * fwb.PT]}], "closed": False}]
    kids.append(node)
    return node


def _move_separator_anchor(document_json, index, ordinal, dx_cm=0.0, y_cm=None):
    """把第 index 条分隔线（0 起）的第 ordinal 个锚点水平挪 dx_cm / 竖直放到 y_cm。"""
    sep = vc_file.lay_children(vc_file.layer_by_name(document_json, "lanes"))[index]
    anchor = sep["kind"]["path"]["subpaths"][0]["anchors"][ordinal - 1]
    gx, gy = vc_file.doc_origin(document_json)
    anchor["p"][0] = float(anchor["p"][0]) + dx_cm * fwb.PT
    if y_cm is not None:
        anchor["p"][1] = gy + y_cm * fwb.PT


def _refuse(*argv):
    """在模拟客户端上跑一条命令，返回 (status, stdout, stderr)（不做成功断言）。"""
    tabs = _Tabs()
    with patch.object(control, "listening", return_value=True), \
            patch.object(control, "Client", return_value=tabs):
        return _cli(*argv)


def _transform_state(document_json):
    """03 - Transformation 的图层内容 + ep-meta.transform（snap-anchors / add-target 都不许动）。"""
    meta = document.load_meta(document_json)
    return (_layer_snapshot(document_json, "transformed"),
            json.dumps(meta.get("transform"), sort_keys=True))


def test_label_targets_snaps_dragged_line_and_label_without_touching_downstream():
    """spec lanes-label-targets §3.1：拖 target 2（含水平漂移）→ 只规整 02 - Lanes。"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)

        top, blobs = vc_file.read(doc)
        document_json = top["document"]
        meta_before = document.load_meta(document_json)
        rows_before = list(lane_mapping.mapping_of(meta_before)["target_y_cm"])
        seps_before = _seps(document_json)
        transform_before = json.dumps(meta_before["transform"], sort_keys=True)
        snapshots = {name: _layer_snapshot(document_json, name)
                     for name in ("lanes", "transformed", "marker bands", "sample bands",
                                  "gel", "analysis", "trimmed")}
        label_tops = {j: min(p[1] for p in vc_file.path_points(node))
                      for j, node in _label_nodes(document_json).items()}

        _drag_target(document_json, 2, 0.3, dx_pt=-2.5)
        vc_file.write({"top": top, "blobs": blobs}, str(doc))

        out = _run_cli("lanes", "label-targets", doc)
        assert "K = 3" in out and "参考水平线" in out, out
        assert "lanes-to-transform" in out, out

        top, _blobs = vc_file.read(doc)
        document_json = top["document"]
        meta = document.load_meta(document_json)
        rows = lane_mapping.mapping_of(meta)["target_y_cm"]
        assert abs(rows[1] - (rows_before[1] + 0.3)) < 1e-9, (rows_before, rows)
        assert rows[0] == rows_before[0] and rows[2] == rows_before[2], (rows_before, rows)

        # target 2 回到胶面全宽水平线，落在拖动后的新 y
        geometry = fwb.exact_geometry(document_json)
        gx, gy = (float(v) for v in geometry["origin"])
        full_width = float(geometry["width_cm"]) * fwb.PT
        node = lane_targets.target_nodes(document_json)[2]
        assert (node.get("kind") or {}).get("guide"), "target 2 不是 guide"
        points = vc_file.path_points(node)
        assert len(points) == 2, points
        assert abs(points[0][0] - gx) < 1e-6, points
        assert abs(points[1][0] - (gx + full_width)) < 1e-6, points
        assert abs(points[0][1] - points[1][1]) < 1e-6, points
        assert abs(points[0][1] - (gy + rows[1] * fwb.PT)) < 1e-6, points

        # 标签 2 跟着新 y 走并保持 guide；其余标签不动
        labels = _label_nodes(document_json)
        assert (labels[2].get("kind") or {}).get("guide"), "label 2 不是 guide"
        new_top_2 = min(p[1] for p in vc_file.path_points(labels[2]))
        assert abs((new_top_2 - label_tops[2]) - 0.3 * fwb.PT) < 1e-4, (label_tops, new_top_2)
        for j in (1, 3):
            assert (labels[j].get("kind") or {}).get("guide"), "label %d 不是 guide" % j
            assert abs(min(p[1] for p in vc_file.path_points(labels[j])) - label_tops[j]) < 1e-6

        # lanes 分隔线 / 03 - Transformation（含 ep-meta.transform）完全未动
        assert _seps(document_json) == seps_before, "label-targets 改了 lanes 分隔线"
        for name, before in snapshots.items():
            assert _layer_snapshot(document_json, name) == before, "%s 图层被改动了" % name
        assert meta["transform"] == json.loads(transform_before), "ep-meta.transform 被改动了"
        _assert_lane_targets(document_json, meta)


def test_label_targets_rerun_is_zero_change_and_byte_identical():
    """spec §3.2：同步一次后再原样重跑 → 「0 个改动」，文档逐字节不变。"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)

        top, blobs = vc_file.read(doc)
        _drag_target(top["document"], 2, 0.25, dx_pt=1.7)
        vc_file.write({"top": top, "blobs": blobs}, str(doc))

        first = _run_cli("lanes", "label-targets", doc)
        assert "0 个改动" not in first, first
        before = doc.read_bytes()

        again = _run_cli("lanes", "label-targets", doc)
        assert "0 个改动" in again, again
        assert "K = 3" in again, again
        assert doc.read_bytes() == before, "无改动重跑必须逐字节不变"


def test_label_targets_explicit_heights_updates_rows_and_labels():
    """spec §3.3：--target-heights-cm 数值调整目标行，标签跟着走。"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)

        top, _blobs = vc_file.read(doc)
        label_tops = {j: min(p[1] for p in vc_file.path_points(node))
                      for j, node in _label_nodes(top["document"]).items()}

        out = _run_cli("lanes", "label-targets", doc, "--target-heights-cm", "0.2,1.7,2.9")
        assert "0.2000、1.7000、2.9000 cm" in out, out

        top, _blobs = vc_file.read(doc)
        document_json = top["document"]
        meta = document.load_meta(document_json)
        assert lane_mapping.mapping_of(meta)["target_y_cm"] == [0.2, 1.7, 2.9]
        labels = _label_nodes(document_json)
        geometry = fwb.exact_geometry(document_json)
        gy = float(geometry["origin"][1])
        for j, row in enumerate((0.2, 1.7, 2.9), 1):
            assert (labels[j].get("kind") or {}).get("guide"), "label %d 不是 guide" % j
            top_y = min(p[1] for p in vc_file.path_points(labels[j]))
            # 标签在新行上方（与 standardize 的 -2 pt 偏移一致），且相对旧位置确实移动了
            assert abs((gy + row * fwb.PT) - top_y) < 12.0, (j, row, top_y)
            assert abs(top_y - label_tops[j]) > 1e-6, (j, label_tops[j], top_y)
        _assert_lane_targets(document_json, meta)


def test_label_targets_legacy_without_mapping_is_rejected_with_zero_changes():
    """spec §3.4：未启用 lane_mapping 的旧工程报错拒绝（exit 2），文档逐字节不变。"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)
        legacy = root / "legacy.vectorcraft"
        _make_legacy(doc, legacy)
        assert "lane_mapping" not in document.load_meta(vc_file.read(legacy)[0]["document"])
        before = legacy.read_bytes()

        tabs = _Tabs()
        with patch.object(control, "listening", return_value=True), \
                patch.object(control, "Client", return_value=tabs):
            status, stdout, stderr = _cli("lanes", "label-targets", legacy)
        assert status == 2, (status, stdout, stderr)
        assert "--rebuild-lane-anchors" in stderr and "lane-position" in stderr, stderr
        assert "0 个改动" not in stdout, stdout
        assert legacy.read_bytes() == before, "拒绝时什么都不写"


# ---------------------------------------------------------------- snap-anchors

def test_snap_anchors_moves_only_the_named_target_row():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)

        # 先把两条中间分隔线掰弯（竖直 y 不变，只有中间的 x 偏一点）
        top, blobs = vc_file.read(doc)
        document_json = top["document"]
        _move_separator_anchor(document_json, 1, 2, dx_cm=0.45)
        _move_separator_anchor(document_json, 2, 2, dx_cm=-0.35)
        vc_file.write({"top": top, "blobs": blobs}, str(doc))

        top, blobs = vc_file.read(doc)
        document_json = top["document"]
        meta_before = document.load_meta(document_json)
        rows_before = list(lane_mapping.mapping_of(meta_before)["target_y_cm"])
        seps_before = _seps(document_json)
        seps_cm = fwb.exact_geometry(document_json)["separators"]
        transform_before = _transform_state(document_json)

        # 拖 target 2 往 +0.3 cm（故意带一点水平漂移：x 不参与目标行校验）
        _drag_target(document_json, 2, 0.3, dx_pt=-2.5)
        vc_file.write({"top": top, "blobs": blobs}, str(doc))

        out = _run_cli("lanes", "snap-anchors", doc, "--targets", "2")
        assert "第 2 行" in out, out
        assert "%.4f" % (rows_before[1] + 0.3) in out, out

        top, _blobs = vc_file.read(doc)
        document_json = top["document"]
        meta = document.load_meta(document_json)
        mapping = lane_mapping.mapping_of(meta)
        rows = mapping["target_y_cm"]
        assert mapping["anchor_count"] == 3
        assert rows[0] == rows_before[0] and rows[2] == rows_before[2]
        assert abs(rows[1] - (rows_before[1] + 0.3)) < 1e-9, (rows, rows_before)

        gx, gy = vc_file.doc_origin(document_json)
        seps_after = _seps(document_json)
        assert len(seps_after) == len(seps_before)
        moved = 0
        for i, (before, after) in enumerate(zip(seps_before, seps_after)):
            assert len(after) == 3, i
            # 非指定序号的锚点逐位相同；两端的锚点也一个都没动
            assert after[0] == before[0], (i, after[0], before[0])
            assert after[2] == before[2], (i, after[2], before[2])
            assert abs(after[1][1] - (gy + rows[1] * fwb.PT)) < 1e-9, (i, after[1])
            want_x = lane_mapping._x_at_clamped(seps_cm[i], rows[1], width_cm=W_CM)
            assert abs(after[1][0] - (gx + want_x * fwb.PT)) < 1e-9, (i, after[1])
            if after[1] != before[1]:
                moved += 1
        assert moved == len(seps_after), "每条分隔线都只挪了第 2 个锚点"

        # 弯曲的那两条：x 是沿折线插值，而不是拉直的线性插值
        curved = [i for i in (1, 2)
                  if abs(seps_cm[i][1][0] - (seps_cm[i][0][0] + seps_cm[i][2][0]) / 2.0) > 0.01]
        assert curved, seps_cm
        for i in curved:
            straight = (seps_before[i][0][0] + seps_before[i][2][0]) / 2.0
            assert abs(seps_after[i][1][0] - straight) > 0.05 * fwb.PT, i

        _assert_lane_targets(document_json, meta)
        assert abs(mapping["target_y_cm"][1] - rows[1]) < 1e-9
        assert _transform_state(document_json) == transform_before

        # 幂等：重跑 0 个改动，文件一个字节都不变
        once = doc.read_bytes()
        out = _run_cli("lanes", "snap-anchors", doc, "--targets", "2")
        assert "0 个改动" in out, out
        assert doc.read_bytes() == once, "幂等重跑不应写文件"


def test_snap_anchors_refuses_crossing_or_out_of_height_and_leaves_file_untouched():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)
        top, blobs = vc_file.read(doc)
        document_json = top["document"]
        _drag_target(document_json, 2, 1.9)          # 0.175 → 2.075 > 第 3 行（≈3.325）? 不，是压过第 3 行
        vc_file.write({"top": top, "blobs": blobs}, str(doc))

        before = doc.read_bytes()
        status, stdout, stderr = _refuse("lanes", "snap-anchors", doc, "--targets", "2")
        assert status == 2, (status, stdout, stderr)
        assert "什么都没动" in stderr and "严格递增" in stderr, stderr
        assert "0 个改动" not in stdout, stdout
        assert doc.read_bytes() == before, "拒绝时什么都不写"

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)
        before = doc.read_bytes()
        # 第 2、3 行都顶到胶底 3.5 cm：行参本身递增，但锚点折线 y 会不严格递增
        status, stdout, stderr = _refuse("lanes", "snap-anchors", doc,
                                         "--targets", "2,3",
                                         "--target-heights-cm", "0.2,3.55,3.6")
        assert status == 2, (status, stdout, stderr)
        assert "什么都没动" in stderr, stderr
        assert doc.read_bytes() == before, "拒绝时什么都不写"


# ---------------------------------------------------------------- add-target

def test_add_target_with_explicit_y_keeps_existing_anchors_byte_exact():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)
        top, _blobs = vc_file.read(doc)
        document_json = top["document"]
        meta_before = document.load_meta(document_json)
        rows_before = list(lane_mapping.mapping_of(meta_before)["target_y_cm"])
        seps_before = _seps(document_json)
        seps_cm = fwb.exact_geometry(document_json)["separators"]
        transform_before = _transform_state(document_json)

        out = _run_cli("lanes", "add-target", doc, "--y", "2.5")
        assert "K = 3 → 4" in out, out
        assert "2.5000" in out and "lanes-to-transform" in out, out

        top, _blobs = vc_file.read(doc)
        document_json = top["document"]
        meta = document.load_meta(document_json)
        mapping = lane_mapping.mapping_of(meta)
        assert mapping["anchor_count"] == 4, mapping
        rows = mapping["target_y_cm"]
        assert rows == [rows_before[0], rows_before[1], 2.5, rows_before[2]], rows
        assert len(rows) == 4

        gx, gy = vc_file.doc_origin(document_json)
        seps_after = _seps(document_json)
        for i, (before, after) in enumerate(zip(seps_before, seps_after)):
            assert len(after) == 4, (i, after)
            # 老锚点原样保留：前两个位置不变，原第 3 个锚点顺位到第 4
            assert after[0] == before[0], i
            assert after[1] == before[1], i
            assert after[3] == before[2], i
            assert abs(after[2][1] - (gy + 2.5 * fwb.PT)) < 1e-9, (i, after[2])
            want_x = lane_mapping._x_at_clamped(seps_cm[i], 2.5, width_cm=W_CM)
            assert abs(after[2][0] - (gx + want_x * fwb.PT)) < 1e-9, (i, after[2])

        # target / label 按新顺序 1..4 重编号，且都转成 guide；没有未编号线残留
        assert len(_layer_children(document_json, "lane targets")) == 4
        _assert_lane_targets(document_json, meta)
        assert _transform_state(document_json) == transform_before


def test_add_target_reads_and_prunes_an_unnamed_canvas_line():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)
        top, blobs = vc_file.read(doc)
        document_json = top["document"]
        rows_before = list(lane_mapping.mapping_of(document.load_meta(document_json))["target_y_cm"])
        seps_before = _seps(document_json)
        extra = _add_canvas_line(document_json, "line 1", 2.6)
        extra_id = int(extra["id"])
        vc_file.write({"top": top, "blobs": blobs}, str(doc))

        out = _run_cli("lanes", "add-target", doc)
        assert "K = 3 → 4" in out and "2.6000" in out, out

        top, _blobs = vc_file.read(doc)
        document_json = top["document"]
        meta = document.load_meta(document_json)
        rows = lane_mapping.mapping_of(meta)["target_y_cm"]
        assert abs(rows[2] - 2.6) < 1e-9, rows
        assert abs(rows[0] - rows_before[0]) < 1e-9, rows
        assert abs(rows[1] - rows_before[1]) < 1e-9, rows
        assert abs(rows[3] - rows_before[2]) < 1e-9, rows
        seps_after = _seps(document_json)
        for i, (before, after) in enumerate(zip(seps_before, seps_after)):
            assert after[0] == before[0] and after[1] == before[1] and after[3] == before[2], i
        ids = [int(node["id"]) for node in _layer_children(document_json, "lane targets")]
        assert extra_id not in ids, "画布上那条未编号线应该被删掉"
        assert len(ids) == 4, ids
        _assert_lane_targets(document_json, meta)


def test_add_target_treats_an_extra_duplicate_target_as_a_new_row():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)
        top, blobs = vc_file.read(doc)
        document_json = top["document"]
        rows_before = list(lane_mapping.mapping_of(document.load_meta(document_json))["target_y_cm"])
        seps_before = _seps(document_json)
        dupe = _add_canvas_line(document_json, "target 2", 2.4)
        dupe_id = int(dupe["id"])
        vc_file.write({"top": top, "blobs": blobs}, str(doc))

        out = _run_cli("lanes", "add-target", doc)
        assert "K = 3 → 4" in out and "2.4000" in out, out

        top, _blobs = vc_file.read(doc)
        document_json = top["document"]
        meta = document.load_meta(document_json)
        rows = lane_mapping.mapping_of(meta)["target_y_cm"]
        assert abs(rows[2] - 2.4) < 1e-9, rows
        assert abs(rows[0] - rows_before[0]) < 1e-9, rows
        assert abs(rows[1] - rows_before[1]) < 1e-9, rows
        assert abs(rows[3] - rows_before[2]) < 1e-9, rows
        seps_after = _seps(document_json)
        for i, (before, after) in enumerate(zip(seps_before, seps_after)):
            assert after[0] == before[0] and after[1] == before[1] and after[3] == before[2], i
        ids = [int(node["id"]) for node in _layer_children(document_json, "lane targets")]
        assert dupe_id not in ids, "重复的 target 2 应该被吸收 / 删掉"
        assert len(ids) == 4, ids
        _assert_lane_targets(document_json, meta)


def test_add_target_refusals_leave_file_untouched():
    # --y 和画布上多余的水平线混用
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)
        top, blobs = vc_file.read(doc)
        _add_canvas_line(top["document"], "line 1", 2.5)
        vc_file.write({"top": top, "blobs": blobs}, str(doc))
        before = doc.read_bytes()
        status, stdout, stderr = _refuse("lanes", "add-target", doc, "--y", "2.5")
        assert status == 2, (status, stdout, stderr)
        assert "不能和 --y 混用" in stderr and "什么都没动" in stderr, stderr
        assert doc.read_bytes() == before

    # 画布上没有任何新增线，也没传 --y
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)
        before = doc.read_bytes()
        status, stdout, stderr = _refuse("lanes", "add-target", doc)
        assert status == 2, (status, stdout, stderr)
        assert "没有看到新增的水平线" in stderr and "什么都没动" in stderr, stderr
        assert doc.read_bytes() == before

    # --y 与已有目标行重复 → 排序后不严格递增
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)
        top, _blobs = vc_file.read(doc)
        rows = lane_mapping.mapping_of(document.load_meta(top["document"]))["target_y_cm"]
        before = doc.read_bytes()
        status, stdout, stderr = _refuse("lanes", "add-target", doc, "--y", "%.6f" % rows[1])
        assert status == 2, (status, stdout, stderr)
        assert "什么都没动" in stderr and "严格递增" in stderr, stderr
        assert doc.read_bytes() == before


def test_add_target_refuses_a_drifted_separator_that_would_reorder_anchors():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)
        top, blobs = vc_file.read(doc)
        document_json = top["document"]
        rows = lane_mapping.mapping_of(document.load_meta(document_json))["target_y_cm"]
        # 第 2 个源锚点漂到 2.9 cm（高于新行 2.5）：新锚点会插到它之前 → 顺序冲突
        _move_separator_anchor(document_json, 1, 2, y_cm=2.9)
        _add_canvas_line(document_json, "line 1", 2.5)
        vc_file.write({"top": top, "blobs": blobs}, str(doc))

        before = doc.read_bytes()
        status, stdout, stderr = _refuse("lanes", "add-target", doc)
        assert status == 2, (status, stdout, stderr)
        assert "什么都没动" in stderr and "严格递增" in stderr, stderr
        assert doc.read_bytes() == before


def run():
    """旧聚合入口（tests/__main__.py）：返回通过的用例数。"""
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in tests:
        fn()
    return len(tests)


if __name__ == "__main__":
    print("test_lane_mapping_workflow %d 项通过" % run())


# ---------------------------------------------------------------- ep-e42: 每锚点 edge 参考线

def _edge_map(document_json):
    """`analysis` 层所有 `edge i.k` → (左端点, 右端点)，按名字索引。"""
    out = {}
    for node in _layer_children(document_json, "analysis"):
        name = node.get("name") or ""
        if not name.startswith("edge "):
            continue
        assert node["kind"]["type"] == "path", node
        a, b = vc_file.line_ends(node)
        out[name] = (a, b)
    return out


def _assert_edge_guides_cover_all_anchors(document_json, k_expected):
    """每道 K 条 `edge i.k`，第 k 条精确连接左右分隔线的第 k 个锚点（pt 坐标，容差 0.02）。"""
    seps = _seps(document_json)
    lanes = len(seps) - 1
    edges = _edge_map(document_json)
    assert sorted(edges) == sorted("edge %d.%d" % (i, k)
                                   for i in range(1, lanes + 1)
                                   for k in range(1, k_expected + 1)), sorted(edges)
    for i in range(1, lanes + 1):
        left, right = seps[i - 1], seps[i]
        assert len(left) == len(right) == k_expected, (i, len(left), len(right))
        for k in range(k_expected):
            a, b = edges["edge %d.%d" % (i, k + 1)]
            assert abs(a[0] - left[k][0]) < 0.02 and abs(a[1] - left[k][1]) < 0.02, \
                (i, k, a, left[k])
            assert abs(b[0] - right[k][0]) < 0.02 and abs(b[1] - right[k][1]) < 0.02, \
                (i, k, b, right[k])


def test_new_document_edge_guides_cover_every_anchor():
    """新建 K=3 文档：每道 3 条 edge，中间锚点不再缺席。"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)
        top, _blobs = vc_file.read(doc)
        document_json = top["document"]
        seps = _seps(document_json)
        assert len(seps) == len(LANES) + 1
        assert all(len(sep) == 3 for sep in seps), [len(sep) for sep in seps]
        _assert_edge_guides_cover_all_anchors(document_json, 3)


def test_lane_position_rewrites_edge_guides_for_every_anchor_idempotently():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)
        top, _blobs = vc_file.read(doc)
        transform_before = _transform_state(top["document"])

        out = _run_cli("lanes", "lane-position", doc, "--mode", "manual",
                       "--anchor-count", "5")
        assert "K = 5" in out, out
        top, _blobs = vc_file.read(doc)
        document_json = top["document"]
        assert all(len(sep) == 5 for sep in _seps(document_json))
        _assert_edge_guides_cover_all_anchors(document_json, 5)
        assert _transform_state(document_json) == transform_before

        once = doc.read_bytes()
        again = _run_cli("lanes", "lane-position", doc, "--mode", "manual",
                        "--anchor-count", "5")
        assert "0 个改动" in again, again
        assert doc.read_bytes() == once, "同参数重跑必须逐字节不变"


def test_add_target_extends_edge_guides_and_rerun_is_idempotent():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, preset, _tabs = _scene(root)
        top, _blobs = vc_file.read(doc)
        transform_before = _transform_state(top["document"])

        out = _run_cli("lanes", "add-target", doc, "--y", "2.5")
        assert "K = 3 → 4" in out, out
        top, _blobs = vc_file.read(doc)
        document_json = top["document"]
        assert all(len(sep) == 4 for sep in _seps(document_json))
        _assert_edge_guides_cover_all_anchors(document_json, 4)
        assert _transform_state(document_json) == transform_before

        once = doc.read_bytes()
        again = _run_cli("canvas", "crop-to-lanes", doc, "--gel-size", preset)
        assert "0 个改动" in again, again
        assert doc.read_bytes() == once, "幂等重跑不应写文件"


def test_snap_anchors_rewrites_edge_guides_after_moving_one_anchor():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)
        top, blobs = vc_file.read(doc)
        document_json = top["document"]
        _drag_target(document_json, 2, 0.3)          # 目标 2 下移 0.3 cm
        vc_file.write({"top": top, "blobs": blobs}, str(doc))
        top, _blobs = vc_file.read(doc)
        transform_before = _transform_state(top["document"])

        out = _run_cli("lanes", "snap-anchors", doc, "--targets", "2")
        assert "第 2 行" in out, out
        top, _blobs = vc_file.read(doc)
        document_json = top["document"]
        seps = _seps(document_json)
        assert all(len(sep) == 3 for sep in seps)
        _assert_edge_guides_cover_all_anchors(document_json, 3)
        assert _transform_state(document_json) == transform_before

        once = doc.read_bytes()
        again = _run_cli("lanes", "snap-anchors", doc, "--targets", "2")
        assert "0 个改动" in again, again
        assert doc.read_bytes() == once, "幂等重跑不应写文件"


def test_rebuild_lane_anchors_writes_edge_guides_for_the_new_anchors():
    """旧工程 2 锚点 → crop-to-lanes --rebuild-lane-anchors 重采样成 3 锚点，edge 同步为 3 条。"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, preset, _tabs = _scene(root)
        legacy = root / "legacy.vectorcraft"
        _make_legacy(doc, legacy)
        top, _blobs = vc_file.read(legacy)
        assert all(len(sep) == 2 for sep in _seps(top["document"]))
        transform_before = _transform_state(top["document"])

        _run_cli("canvas", "crop-to-lanes", legacy, "--gel-size", preset,
                 "--rebuild-lane-anchors")
        top, _blobs = vc_file.read(legacy)
        document_json = top["document"]
        assert all(len(sep) == 3 for sep in _seps(document_json))
        _assert_edge_guides_cover_all_anchors(document_json, 3)
        assert _transform_state(document_json) == transform_before

        once = legacy.read_bytes()
        again = _run_cli("canvas", "crop-to-lanes", legacy, "--gel-size", preset)
        assert "0 个改动" in again, again
        assert legacy.read_bytes() == once, "迁移后普通重跑必须逐字节不变"


def test_asymmetric_anchors_leave_no_anchor_without_an_edge_guide():
    """旧工程左 3 右 2（无 lane_mapping）：按站位并集出 3 条，3 个锚点全部连出参考线。"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        doc, _photo, _preset, _tabs = _scene(root)
        legacy = root / "legacy.vectorcraft"
        _make_legacy(doc, legacy)                    # 所有分隔线压回 2 锚点、删 lane_mapping
        top, blobs = vc_file.read(legacy)
        document_json = top["document"]
        sep = vc_file.lay_children(vc_file.layer_by_name(document_json, "lanes"))[1]
        anchors = sep["kind"]["path"]["subpaths"][0]["anchors"]
        (x0, y0), (x1, y1) = anchors[0]["p"], anchors[-1]["p"]
        mid = {"p": [float(x0), (float(y0) + float(y1)) / 2.0], "in": [0.0, 0.0], "out": [0.0, 0.0]}
        anchors.insert(1, mid)                       # 中间那条分隔线 3 锚点，其它仍是 2
        vc_file.write({"top": top, "blobs": blobs}, str(legacy))

        out = _run_cli("lanes", "lane-position", legacy, "--mode", "manual")
        assert "0 个改动" not in out, out
        top, _blobs = vc_file.read(legacy)
        document_json = top["document"]
        seps = _seps(document_json)
        assert len(seps[1]) == 3 and len(seps[0]) == 2 and len(seps[2]) == 2, \
            [len(s) for s in seps]
        edges = _edge_map(document_json)
        # 左 2 右 3 的第一道、左 3 右 2 的第二道都出 3 条；第三道 2/2 出 2 条
        assert len([n for n in edges if n.startswith("edge 1.")]) == 3, sorted(edges)
        assert len([n for n in edges if n.startswith("edge 2.")]) == 3, sorted(edges)
        assert len([n for n in edges if n.startswith("edge 3.")]) == 2, sorted(edges)
        for i in (1, 2):
            sides = set()
            for name, (a, b) in edges.items():
                if name.startswith("edge %d." % i):
                    sides.add((round(a[0], 3), round(a[1], 3)))
                    sides.add((round(b[0], 3), round(b[1], 3)))
            for anchor in seps[i - 1]:
                want = (round(anchor[0], 3), round(anchor[1], 3))
                assert want in sides, (i, "左锚点落单", want, sides)
            for anchor in seps[i]:
                want = (round(anchor[0], 3), round(anchor[1], 3))
                assert want in sides, (i, "右锚点落单", want, sides)
