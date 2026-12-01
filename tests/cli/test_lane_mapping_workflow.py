"""ep-7mo.5：新文档默认 K=3、普通重跑 0 改动、旧工程显式迁移（就地重采样 + 目标行）。"""
import argparse
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from epcraft.figure import workbench as fwb
from epcraft.gel import lane_mapping
from epcraft.vc import control, file as vc_file
from epcraft.workflow import document, workbench as wworkbench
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


def _make_legacy(doc, legacy):
    """把合成文档退回旧工程：去掉 lane_mapping、分隔线压回 2 锚点（端点保留）。"""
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


def run():
    """旧聚合入口（tests/__main__.py）：返回通过的用例数。"""
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in tests:
        fn()
    return len(tests)


if __name__ == "__main__":
    print("test_lane_mapping_workflow %d 项通过" % run())
