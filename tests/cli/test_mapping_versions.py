"""ep-7mo.2：映射版本链 + 下游门禁 + CLI 跳阶段拒绝。

覆盖 spec §4 的三件事：
1. `lanes-to-transform` 写的 `mapping_version` 真的绑住了「源锚点 + 目标高度 + 输出栅格 + 拉直图」，
   手动换一张同尺寸图、或改了目标高度不重画，下游必须点名拒绝；
2. marker / sample 两个版本互相独立：marker 过期不标定但样品照跑，sample 过期不吃旧手工刻度；
3. `--anchor-count` / `--target-heights-cm` 只在各自的阶段生效，`--entry` 从下游起步时点名拒绝。
"""
import argparse
import contextlib
import json
import shutil
import struct
import tempfile
import zlib
from pathlib import Path
from unittest.mock import patch

from epcraft.figure import workbench as fwb
from epcraft.gel import lane_mapping
from epcraft.vc import control, file as vc_file
from epcraft.workflow import document, lane_targets, pipeline, versions
from .test_lane_mapping_workflow import _scene
from .test_pipeline import _Tabs, _cli


def _quiet_labels():
    """.3 的目标线 / 标签安装是原生 VectorCraft 事务（假控制口不实现）；这里只为拿场景。"""
    stack = contextlib.ExitStack()
    for name in ("install_targets", "install_labels"):
        if hasattr(lane_targets, name):
            stack.enter_context(patch.object(lane_targets, name, lambda *a, **k: 0))
    return stack


def _call(*argv):
    tabs = _Tabs()
    with patch.object(control, "listening", return_value=True), \
            patch.object(control, "Client", return_value=tabs):
        return _cli(*argv)


def _sync_target_lines(top, rows):
    """把 `target N` 控制线移到 meta 数组对应的 y（模拟用户拖完线后 line=meta 一致）。"""
    from epcraft.workflow import lane_targets as lt
    if not rows:
        return
    doc = top["document"]
    lay = vc_file.layer_by_name(doc, lt.TARGET_LAYER)
    if lay is None:
        return
    gx, gy = vc_file.doc_origin(doc)
    pt = vc_file.PT_PER_CM
    for node in vc_file.lay_children(lay):
        j = lt._ordinal(node.get("name"), lt.TARGET_PREFIX)
        if j is None or not (1 <= j <= len(rows)):
            continue
        kind = node.get("kind") or {}
        path = kind.get("path") or {}
        for sp in path.get("subpaths") or []:
            for i, p in enumerate(sp.get("anchors") or []):
                p["p"] = [float(p["p"][0]), gy + pt * float(rows[j - 1])]


def _rewrite(path, mutate):
    """按 `mutate(meta, top)` 改 ep-meta 后写回（模拟手工改文档 / 直接拖目标线的结果）。"""
    top, blobs = vc_file.read(path)
    meta = document.load_meta(top["document"])
    mutate(meta, top)
    _sync_target_lines(top, (meta.get("lane_mapping") or {}).get("target_y_cm"))
    node, _parsed = vc_file.doc_meta(top["document"])
    node["kind"]["runs"][0]["text"] = json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
    del node["kind"]["runs"][1:]
    vc_file.write({"top": top, "blobs": blobs}, str(path))
    return top


def _meta(path):
    top, _blobs = vc_file.read(path)
    return document.load_meta(top["document"])


def _rgba_png(width, height, rgba=(11, 22, 33, 255)):
    """同尺寸的合法 PNG（测试手工替换拉直图用；不引入图像库）。"""
    raw = b"".join(b"\x00" + bytes(rgba) * width for _ in range(height))

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


# ------------------------------------------------------------------ 用例

def test_version_records_and_binds_grid(root, base):
    doc = root / "v1.vectorcraft"
    shutil.copy(base, doc)
    top, blobs = vc_file.read(doc)
    model, notes = document.model_from(top["document"])
    assert not notes, notes
    state = versions.committed(top["document"], model, blobs)
    assert state and state["ok"], state
    meta = model["meta"]
    assert meta["transform"]["mapping_version"] == state["version"]
    assert state["version"].startswith("target_rows:v1:")
    assert len(state["target_y_cm"]) == lane_mapping.mapping_of(meta)["anchor_count"]


def test_target_height_change_blocks_export_until_lanes_to_transform(root, base):
    doc = root / "v2.vectorcraft"
    shutil.copy(base, doc)
    rows = list(_meta(doc)["lane_mapping"]["target_y_cm"])
    rows[-1] = round(rows[-1] * 0.9, 4)

    def drag(meta, _top):
        meta["lane_mapping"] = dict(meta["lane_mapping"], target_y_cm=rows)

    _rewrite(doc, drag)
    status, _out, err = _call("export", doc, "--canvas", "figure")
    assert status == 2 and "与当前映射不符" in err and "lanes-to-transform" in err, err

    # 重画后版本对上；目标数组被整组接受
    status, out, err = _call("canvas", "lanes-to-transform", doc)
    assert status == 0, (out, err)
    assert _meta(doc)["lane_mapping"]["target_y_cm"] == rows
    top, blobs = vc_file.read(doc)
    model, _notes = document.model_from(top["document"])
    assert versions.committed(top["document"], model, blobs)["ok"]


def test_figure_board_stamp_blocks_old_labels(root, base):
    doc = root / "v3.vectorcraft"
    shutil.copy(base, doc)
    assert _call("export", doc, "--canvas", "figure")[0] == 0
    rows = list(_meta(doc)["lane_mapping"]["target_y_cm"])
    rows[-1] = round(rows[-1] * 0.88, 4)
    _rewrite(doc, lambda meta, _top: meta.__setitem__(
        "lane_mapping", dict(meta["lane_mapping"], target_y_cm=rows)))
    assert _call("canvas", "lanes-to-transform", doc)[0] == 0

    status, _out, err = _call("export", doc, "--canvas", "figure")
    assert status == 2 and "旧的拉直图" in err, err
    assert _call("canvas", "transform-to-figure", doc)[0] == 0
    assert _call("export", doc, "--canvas", "figure")[0] == 0


def test_manual_same_size_image_swap_is_rejected(root, base):
    doc = root / "v4.vectorcraft"
    shutil.copy(base, doc)
    top, blobs = vc_file.read(doc)
    key = vc_file.transformed_gel_node(top["document"])["kind"]["key"]
    width, height = vc_file.png_size(blobs[key])
    blobs[key] = _rgba_png(width, height)          # 同尺寸、不同字节：躲不过内容 key 校验
    model, _notes = document.model_from(top["document"])
    try:
        versions.require_transform(top["document"], model, blobs, str(doc))
    except versions.StaleGeometry as exc:
        assert "拉直图内容" in str(exc), exc
    else:
        raise AssertionError("同尺寸替换拉直图必须被拒绝")


def test_opaque_node_key_rename_keeps_content_binding(root, base):
    """VectorCraft 的 file.place 会给不透明节点 ID：节点 key 与 blobs 键一起改名不算篡改。"""
    doc = root / "v10.vectorcraft"
    shutil.copy(base, doc)
    top, blobs = vc_file.read(doc)
    node = vc_file.transformed_gel_node(top["document"])
    old_key = node["kind"]["key"]
    content_key = vc_file.blob_key(blobs[old_key])
    opaque = "img" + "0123456789abcdef"
    blobs[opaque] = blobs.pop(old_key)
    # 节点 key 与文档里所有引用一起改名（模拟 file.place 重新发一个不透明 ID）；
    # `transform.blob_key` 是内容 key，不是节点 ID，改完要还原。
    raw = json.dumps(top, ensure_ascii=False).replace(old_key, opaque)
    top = json.loads(raw)
    meta = document.load_meta(top["document"])
    meta["transform"]["blob_key"] = content_key     # 内容 key 不跟节点 ID 一起变
    meta_node, _parsed = vc_file.doc_meta(top["document"])
    meta_node["kind"]["runs"][0]["text"] = json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
    del meta_node["kind"]["runs"][1:]
    vc_file.write({"top": top, "blobs": blobs}, str(doc))

    top, blobs = vc_file.read(doc)
    model, notes = document.model_from(top["document"])
    assert not notes, notes
    state = versions.committed(top["document"], model, blobs)
    assert state and state["ok"], state
    assert state["key"] == opaque, "下游放置要用实际节点 key"
    assert state["blob_key"] == content_key, "内容绑定仍是 transform.blob_key"
    assert model["meta"]["transform"]["blob_key"] == content_key


def test_stale_marker_omits_calibration_but_sample_still_runs(root, base):
    doc = root / "v5.vectorcraft"
    shutil.copy(base, doc)
    _rewrite(doc, lambda meta, _top: meta.__setitem__(
        "marker_mapping_version", "target_rows:v1:" + "0" * 64))
    status, out, err = _call("canvas", "transform-to-profile", doc)
    assert status == 0, (out, err)
    assert "marker band 线不是在当前映射上检的" in out, out
    report = json.loads(Path(str(doc).replace(".vectorcraft", ".mw.json")).read_text("utf-8"))
    assert report["calibration"]["points"] == [], report["calibration"]
    assert all(b.get("mw_kda") is None for lane in report["lanes"] for b in lane["bands"]), \
        "marker 过期时不得拿旧 y 做标定"

    # 重检 marker 后，同一份文档重新标定（sample 的版本不受影响）
    assert _call("transform", "marker-band-detect", doc)[0] == 0
    status, out, _err = _call("canvas", "transform-to-profile", doc)
    assert status == 0
    assert "marker band 线不是在当前映射上检的" not in out
    report = json.loads(Path(str(doc).replace(".vectorcraft", ".mw.json")).read_text("utf-8"))
    assert len(report["calibration"]["points"]) >= 2, report["calibration"]


def test_stale_sample_drops_manual_ticks_and_reset_clears_them(root, base):
    doc = root / "v6.vectorcraft"
    shutil.copy(base, doc)

    def ruin(meta, _top):
        meta["sample_mapping_version"] = "target_rows:v1:" + "1" * 64
        meta["peak_overrides"] = {str(meta["marker_lane"] + 1): {"add": [1.5]}}

    _rewrite(doc, ruin)
    status, out, err = _call("canvas", "transform-to-profile", doc)
    assert status == 0, (out, err)
    assert "旧映射" in out or "样品带" in out, out
    kept = _meta(doc).get("peak_overrides")
    assert kept, "过期的手工刻度要保留可见，不能静默删掉"

    # 过期 override 不得混进分析：和「同版本、无手工刻度」的报告逐带一致，但自动检峰照常。
    lane = int(list(kept)[0])
    stale_report = json.loads(Path(str(doc).replace(".vectorcraft", ".mw.json")).read_text("utf-8"))
    _rewrite(doc, lambda meta, _top: meta.pop("peak_overrides", None))
    assert _call("canvas", "transform-to-profile", doc)[0] == 0
    clean_report = json.loads(Path(str(doc).replace(".vectorcraft", ".mw.json")).read_text("utf-8"))
    pick = lambda rep: [(b["y_cm"], b.get("mw_kda")) for ln in rep["lanes"]
                        if ln["lane"] == lane for b in ln["bands"]]
    assert pick(stale_report) and pick(stale_report) == pick(clean_report), "过期手工刻度被算进去了"
    _rewrite(doc, lambda meta, _top: meta.__setitem__("peak_overrides", kept))

    # `--reset-peaks` 是显式清空：和「几何过期所以忽略」区分开
    assert _call("transform", "sample-band-detect", doc, "--reset-peaks")[0] == 0
    assert "peak_overrides" not in _meta(doc)


def test_board_stamps_cover_marker_and_sample(root, base):
    """同一版拉直图，只重检 marker / sample 也必须让旧画板失效（spec §4：不混用旧检带）。"""
    doc = root / "v9.vectorcraft"
    shutil.copy(base, doc)
    assert _call("export", doc, "--canvas", "figure")[0] == 0
    _rewrite(doc, lambda meta, _top: meta.__setitem__(
        "marker_mapping_version", "target_rows:v1:" + "2" * 64))
    status, _out, err = _call("export", doc, "--canvas", "figure")
    assert status == 2 and "检带" in err, err
    assert _call("canvas", "transform-to-figure", doc)[0] == 0
    assert _call("export", doc, "--canvas", "figure")[0] == 0

    _rewrite(doc, lambda meta, _top: meta.__setitem__(
        "sample_mapping_version", "target_rows:v1:" + "3" * 64))
    status, _out, err = _call("export", doc, "--canvas", "profile")
    assert status == 2 and "检带" in err, err
    assert _call("canvas", "transform-to-profile", doc)[0] == 0
    assert _call("export", doc, "--canvas", "profile")[0] == 0


def test_pipeline_rejects_flags_of_skipped_stages(root, base):
    doc = root / "v7.vectorcraft"
    shutil.copy(base, doc)
    for entry, flag in (("sample-band-detect", "--anchor-count"),
                        ("sample-band-detect", "--target-heights-cm"),
                        ("lanes-to-transform", "--rebuild-lane-anchors")):
        argv = ["pipeline", doc, "--entry", entry, flag]
        if flag != "--rebuild-lane-anchors":            # store_true，不带值
            argv.append("4" if flag == "--anchor-count" else "1,2,3")
        status, _out, err = _call(*argv)
        assert status == 2 and "只在" in err and "阶段生效" in err, (entry, flag, err)
    assert doc.read_bytes() == base.read_bytes(), "拒绝必须发生在写盘之前"


def test_batch_target_count_must_match_k(root, base):
    doc = root / "v8.vectorcraft"
    shutil.copy(base, doc)
    status, _out, err = _call("canvas", "lanes-to-transform", doc, "--target-heights-cm", "1.0,2.0")
    assert status == 2 and "必须一一对应" in err and "K=3" in err, err
    assert doc.read_bytes() == base.read_bytes()


def test_anchor_count_is_accepted_from_lane_position_entry(_root, base):
    """spec §3.2：--anchor-count 在 lane-position 及上游生效，下游起步仍点名拒绝。"""
    args = argparse.Namespace(anchor_count=4, rebuild_lane_anchors=False,
                              target_heights_cm=None)
    for entry in ("init-canvas", "crop-to-lanes", "lane-position"):
        pipeline._check_entry_flags(entry, args)            # 不抛
    for entry in ("lane-label", "sample-band-detect"):
        try:
            pipeline._check_entry_flags(entry, args)
        except RuntimeError as exc:
            message = str(exc)
            assert "只在" in message and "阶段生效" in message, message
            assert "--anchor-count" in message and entry in message, message
        else:
            raise AssertionError("--entry=%s 带 --anchor-count 该被拒绝" % entry)
    assert base.is_file()                                   # 只校验参数，不碰文档


def run():
    cases = [test_version_records_and_binds_grid,
             test_target_height_change_blocks_export_until_lanes_to_transform,
             test_figure_board_stamp_blocks_old_labels,
             test_manual_same_size_image_swap_is_rejected,
             test_opaque_node_key_rename_keeps_content_binding,
             test_stale_marker_omits_calibration_but_sample_still_runs,
             test_stale_sample_drops_manual_ticks_and_reset_clears_them,
             test_board_stamps_cover_marker_and_sample,
             test_pipeline_rejects_flags_of_skipped_stages,
             test_batch_target_count_must_match_k,
             test_anchor_count_is_accepted_from_lane_position_entry]
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        # 本模块只验版本门禁；.3 的标签→guide 属于它的画板测试，这里不碰假控制口的那几条命令。
        with _quiet_labels():
            doc, _photo, _preset, _tabs = _scene(root)
        base = root / "base.vectorcraft"
        shutil.copy(doc, base)
        for case in cases:
            case(root, base)
    print("mapping version tests: %d/%d passed" % (len(cases), len(cases)))
