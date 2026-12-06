#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ep-rz0：自由尺寸胶体预设（free_crop）+ Crop 框任意长宽比。

四组验收：
1. 预设加载：`custom` / `mini-gel` 快捷名、自由预设推导 / 跳过 10% 不变式、固定预设严格不变。
2. 几何：frame_aspect / stage1_from_frame(None) 任意比例往返 ≤ 0.01 px；read_frame(None) 仍拒
   非矩形 / 翻转 / 退化框。
3. stage 1：free_crop + height_cm=None 时按探测框实际高度定形，不打 height 警告。
4. 端到端画板：init-canvas → img-to-crop --gel-size custom → crop detect → 改 Crop 框比例
   （1.6× / 0.6×）→ crop-to-lanes → 02 - Lanes 胶面像素与 ep-meta.gel.height_cm 跟着变；
   二次运行 0 改动（逐字节不变）。
5. export/import --canvas crop 的比例校验：自由预设接受任意比例，mini-gel 仍拒绝。
"""
import json
import math
import os
import tempfile
from unittest.mock import patch

import pytest

from epcraft.config import load_gel_size, parse_gel_cm
from epcraft.figure import figure
from epcraft.figure import workbench as fig_workbench
from epcraft.gel import area as gel_area
from epcraft.gel import crop
from epcraft.vc import control
from epcraft.vc import file as vc_file
from epcraft.workflow import config as wconfig
from epcraft.workflow import document as wdoc
from epcraft.workflow import export as wexport
from tests.cli.test_pipeline import _Tabs, _run
from tests.gel.test_marker_redetect import _FakeVC, _marker_cfg, gel_png, MARK_PASS


DPI = 254
PAD_CM = 2.5                       # 照片四周留白：框拉高 1.6× 也不出照片
PHOTO_W, PHOTO_H = int(round((5.0 + 2 * PAD_CM) * 100)), int(round((3.5 + 2 * PAD_CM) * 100))
BBOX = "250,250,750,600"           # 胶面：5 cm × 3.5 cm（gel_png 的 W_CM/H_CM）
GEL_W_PX = 500


def _write_preset(td, name, data):
    path = os.path.join(td, name)
    with open(path, "w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False)
    return path


# ---------------------------------------------------------------- 1) 预设加载

def test_preset_aliases_and_free_crop_loading():
    custom = load_gel_size("custom")
    assert custom["name"] == "custom" and custom["free_crop"] is True
    assert custom["width_cm"] == 8.6 and custom["height_cm"] is None
    assert custom["lane_count"] == 15 and custom["lane_pitch_cm"] == 0.52
    assert custom["anchor"] == "bottom"

    mini = load_gel_size("mini-gel")
    assert "free_crop" not in mini or mini["free_crop"] is False
    assert mini["height_cm"] == 6.25 and mini["width_cm"] == 8.6

    # parse_gel_cm 保留 free_crop（dict(gel) 拷贝）
    assert parse_gel_cm("8.6x6.0", custom)["free_crop"] is True
    assert parse_gel_cm("8.6x6.0", mini).get("free_crop") in (None, False)


def test_free_crop_preset_rules():
    with tempfile.TemporaryDirectory() as td:
        # 只给 width → 推导 pitch；height 缺省 → None
        g = load_gel_size(_write_preset(td, "w.json", {
            "name": "w-only", "free_crop": True, "width_cm": 8.6, "lane_count": 15}))
        assert g["lane_pitch_cm"] == round(8.6 / 15, 4) == 0.5733
        assert g["height_cm"] is None and g["free_crop"] is True

        # 只给 pitch → 推导 width
        g = load_gel_size(_write_preset(td, "p.json", {
            "name": "p-only", "free_crop": True, "lane_pitch_cm": 0.52, "lane_count": 15}))
        assert g["width_cm"] == round(15 * 0.52, 4) == 7.8

        # 显式 height_cm 为正数 → 保留；null → None
        g = load_gel_size(_write_preset(td, "h.json", {
            "name": "h", "free_crop": True, "width_cm": 8.6, "height_cm": 7.2,
            "lane_count": 15, "lane_pitch_cm": 0.52}))
        assert g["height_cm"] == 7.2
        g = load_gel_size(_write_preset(td, "hn.json", {
            "name": "hn", "free_crop": True, "width_cm": 8.6, "height_cm": None,
            "lane_count": 15, "lane_pitch_cm": 0.52}))
        assert g["height_cm"] is None

        # 自由预设跳过 10% 泳道不变式
        g = load_gel_size(_write_preset(td, "free-dev.json", {
            "name": "free-dev", "free_crop": True, "width_cm": 8.6, "lane_count": 15,
            "lane_pitch_cm": 0.7}))
        assert g["lane_pitch_cm"] == 0.7     # 15 × 0.7 = 10.5 vs 8.6（22%）也允许

        # 错误分支
        with pytest.raises(RuntimeError, match="至少要给一个"):
            load_gel_size(_write_preset(td, "none.json", {
                "name": "x", "free_crop": True, "lane_count": 15}))
        with pytest.raises(RuntimeError, match="lane_count 必须是正整数"):
            load_gel_size(_write_preset(td, "zero.json", {
                "name": "x", "free_crop": True, "width_cm": 8.6, "lane_count": 0}))
        with pytest.raises(RuntimeError, match="height_cm 必须是正数"):
            load_gel_size(_write_preset(td, "badh.json", {
                "name": "x", "free_crop": True, "width_cm": 8.6, "height_cm": -1,
                "lane_count": 15}))
        with pytest.raises(RuntimeError, match="缺必需键：name"):
            load_gel_size(_write_preset(td, "noname.json", {
                "free_crop": True, "width_cm": 8.6, "lane_count": 15}))
        with pytest.raises(RuntimeError, match="anchor"):
            load_gel_size(_write_preset(td, "anchor.json", {
                "name": "x", "free_crop": True, "width_cm": 8.6, "lane_count": 15,
                "anchor": "middle"}))


def test_fixed_preset_stays_strict():
    with tempfile.TemporaryDirectory() as td:
        # 缺 height_cm → 仍是必需键
        with pytest.raises(RuntimeError, match="缺必需键：height_cm"):
            load_gel_size(_write_preset(td, "no-height.json", {
                "name": "fixed", "width_cm": 8.6, "lane_count": 15, "lane_pitch_cm": 0.52}))
        # 10% 泳道不变式照旧
        with pytest.raises(RuntimeError, match="泳道不变式不成立"):
            load_gel_size(_write_preset(td, "dev.json", {
                "name": "fixed", "width_cm": 8.6, "height_cm": 6.25, "lane_count": 15,
                "lane_pitch_cm": 0.7}))
        # 快捷名之外的未知名字仍是「找不到」
        with pytest.raises(RuntimeError, match="找不到胶体尺寸文件"):
            load_gel_size("no-such-preset")


# ---------------------------------------------------------------- 2) 几何

def _size1(size0):
    W0, H0 = size0

    def fn(angle):
        a = math.radians(angle)
        c, s = abs(math.cos(a)), abs(math.sin(a))
        return W0 * c + H0 * s, W0 * s + H0 * c
    return fn


def _near(a, b, tol):
    return all(abs(x - y) <= tol for x, y in zip(a, b))


def _doc(frame_pt, image_xf=(1.0, 0.0, 0.0, 1.0, 0.0, 0.0), preview_size=(1000, 850)):
    def path(name, pts):
        return {"id": 90, "name": name,
                "kind": {"type": "path",
                         "path": {"subpaths": [{"anchors": [{"p": list(p)} for p in pts], "closed": True}]},
                         "live": {"shape": "rectangle"}}}
    img = {"id": 80, "name": "photo", "kind": {"type": "image", "key": "imgx",
                                               "width": preview_size[0], "height": preview_size[1],
                                               "xf": list(image_xf)}}
    return {"artboards": [{"name": "Crop"}],
            "layers": [{"id": 1, "name": "photo", "locked": True,
                        "kind": {"type": "layer", "printable": False, "children": [img]}},
                       {"id": 2, "name": "crop",
                        "kind": {"type": "layer", "printable": False,
                                 "children": [path("crop", frame_pt)]}}]}


def test_frame_aspect_and_free_roundtrip():
    size0 = (1000, 850)
    fn = _size1(size0)
    W1, H1 = fn(0.0)
    for aspect in (0.4, 0.6, 0.7, 1.0, 1.6, 2.3):
        box = (W1 / 2 - 250.0, H1 / 2 - 250.0 * aspect,
               W1 / 2 + 250.0, H1 / 2 + 250.0 * aspect)
        fp = crop.frame_from_stage1(box, 0.0, size0, (W1, H1))
        assert abs(crop.frame_aspect(fp) - aspect) < 1e-9
        # face_aspect=None：完全照画出来的矩形（高不再被预设比例改写）
        _ang, back = crop.stage1_from_frame(fp, size0, fn, None)
        assert _near(back, box, 0.01), (aspect, box, back)

    # 转过的框同样成立（±17°）
    for ang in (17.0, -17.0):
        W1, H1 = fn(ang)
        box = (W1 / 2 - 200.0, H1 / 2 - 320.0, W1 / 2 + 200.0, H1 / 2 + 320.0)
        fp = crop.frame_from_stage1(box, ang, size0, (W1, H1))
        assert abs(crop.frame_aspect(fp) - 1.6) < 1e-9
        _a, back = crop.stage1_from_frame(fp, size0, fn, None)
        assert _near(back, box, 0.01), (ang, box, back)

    # 退化宽度
    with pytest.raises(RuntimeError, match="宽度为 0"):
        crop.frame_aspect([[10, 10], [10, 10], [10, 10], [10, 10]])

    # read_frame(..., None)：任意比例接受；非矩形 / 翻转 / 退化仍拒
    meta = {"crop": {"photo_size": list(size0)}}
    frame_pt = [[100.0, 100.0], [600.0, 100.0], [600.0, 800.0], [100.0, 800.0]]
    fp, errs = crop.read_frame(_doc(frame_pt), meta, None)
    assert errs == [] and _near([c for p in fp for c in p], [c for p in frame_pt for c in p], 1e-6)

    flipped = [frame_pt[0], frame_pt[1], frame_pt[3], frame_pt[2]]
    got, errs = crop.read_frame(_doc(flipped), meta, None)
    assert got is None and any("翻转" in e for e in errs), errs

    skew = [frame_pt[0], frame_pt[1], [frame_pt[2][0] + 30.0, frame_pt[2][1]], frame_pt[3]]
    got, errs = crop.read_frame(_doc(skew), meta, None)
    assert got is None and any("不再是矩形" in e for e in errs), errs

    degenerate = [frame_pt[0]] * 4
    got, errs = crop.read_frame(_doc(degenerate), meta, None)
    assert got is None and any("边长为 0" in e for e in errs), errs


# ---------------------------------------------------------------- 3) stage 1

def test_area_free_crop_height_from_detected_box():
    with tempfile.TemporaryDirectory() as td:
        photo = os.path.join(td, "photo.png")
        with open(photo, "wb") as stream:
            stream.write(gel_png(MARK_PASS, pad_cm=PAD_CM))
        info = {"path": photo, "image": (PHOTO_W, PHOTO_H), "rect_orig": (250, 250, 750, 600),
                "override": True}
        custom = load_gel_size("custom")
        ga = gel_area.compute(info, custom, 0.0, pitch_px=False)
        px_per_cm = GEL_W_PX / 8.6
        assert abs(ga["height_cm"] - 350.0 / px_per_cm) < 1e-9
        assert ga["source"]["height_cm"] == "detect"
        assert ga["width_cm"] == 8.6 and ga["source"]["px_per_cm"] == "width"
        assert not any(c["name"] == "height" for c in ga["checks"]), ga["checks"]
        assert abs(ga["gel_box"][3] - 600.0) < 1e-6     # anchor=bottom，trim=0

        # 固定预设仍是「按预设定形 + height 交叉核对」
        mini = load_gel_size("mini-gel")
        ga = gel_area.compute(info, mini, 0.0, pitch_px=False)
        assert ga["height_cm"] == 6.25 and ga["source"]["height_cm"] == "preset"
        height_checks = [c for c in ga["checks"] if c["name"] == "height"]
        assert height_checks and height_checks[0]["ok"], ga["checks"]

        # 自由预设但显式给了 height_cm（或 --gel-cm）→ 仍按预设定形
        explicit = dict(custom, height_cm=6.0)
        ga = gel_area.compute(info, explicit, 0.0, pitch_px=False)
        assert ga["height_cm"] == 6.0 and ga["source"]["height_cm"] == "preset"


# ---------------------------------------------------------------- 4) 端到端画板

def _rewrite_crop_aspect(path, aspect):
    """把 Crop 框改成「宽度不变、高度 = 宽 × aspect」的轴对齐矩形（等价用户拉框）。"""
    top, _blobs = vc_file.read(path)
    doc = top["document"]
    meta = wdoc.load_meta(doc)
    size0 = meta["crop"]["photo_size"]
    frame, errs = crop.read_frame(doc, meta, None)
    assert errs == [] and frame is not None, errs
    x0, x1 = min(p[0] for p in frame), max(p[0] for p in frame)
    cy = (min(p[1] for p in frame) + max(p[1] for p in frame)) / 2.0
    w = x1 - x0
    h = w * aspect
    frame_px = [[x0, cy - h / 2.0], [x1, cy - h / 2.0], [x1, cy + h / 2.0], [x0, cy + h / 2.0]]
    builder = wdoc.load_builder(path)
    node = vc_file.rect(builder, "crop",
                        wdoc.frame_to_pt(builder["top"]["document"], frame_px, size0),
                        figure.CROP_RGB, figure.CROP_W)
    wdoc.replace_layer_objects(builder, "crop", [node])
    vc_file.write(builder, path)
    return frame_px


def _gel_state(path):
    top, blobs = vc_file.read(path)
    doc = top["document"]
    node = vc_file.gel_node(doc)
    assert node is not None, "02 - Lanes 没有胶面图"
    meta = wdoc.load_meta(doc)
    dims = (int(node["kind"]["width"]), int(node["kind"]["height"]))
    assert vc_file.png_size(blobs[node["kind"]["key"]]) == dims
    model, _notes = fig_workbench.from_document(doc)
    return meta, model, dims


def test_free_crop_artboard_workflow_end_to_end():
    with tempfile.TemporaryDirectory() as td:
        photo = os.path.join(td, "photo.png")
        with open(photo, "wb") as stream:
            stream.write(gel_png(MARK_PASS, pad_cm=PAD_CM))
        markers = _marker_cfg(os.path.join(td, "mk"))["path"]
        lanes = os.path.join(td, "lanes.json")
        with open(lanes, "w", encoding="utf-8") as stream:
            json.dump({"labels": ["M", "S1", "S2"], "marker_lanes": [1]}, stream, ensure_ascii=False)
        doc = os.path.join(td, "fig.vectorcraft")
        _run("canvas", "init-canvas", doc, "--dpi", DPI)

        tabs = _Tabs()
        tabs.open(doc)
        with patch.object(control, "listening", return_value=True), \
                patch.object(control, "Client", return_value=tabs):
            out = _run("canvas", "img-to-crop", photo, "--doc", doc, "--gel-size", "custom",
                       "--dpi", DPI)
            assert "自由高" in out, out
            meta = wdoc.load_meta(tabs.document_json())
            assert meta["preset"]["free_crop"] is True
            assert meta["preset"]["height_cm"] is None
            assert meta["gel"]["height_cm"] is None and meta["gel"]["width_cm"] == 8.6

            _run("crop", "detect", doc, "--rect", BBOX, "--no-rotate")
            meta = wdoc.load_meta(tabs.document_json())
            frame, errs = crop.read_frame(tabs.document_json(), meta, None)
            assert errs == [] and frame is not None, errs
            assert abs(crop.frame_aspect(frame) - 0.7) < 0.01, frame

            # 用户把框拉高到 1.6×
            _rewrite_crop_aspect(doc, 1.6)
            out = _run("canvas", "crop-to-lanes", doc, "--markers", markers, "--lanes", lanes)
            assert "已按 Crop 框重建" in out, out
            meta, model, dims = _gel_state(doc)
            h_cm = meta["gel"]["height_cm"]
            assert abs(h_cm - round(8.6 * 1.6, 4)) <= 0.01, h_cm
            assert dims == (int(round(8.6 / 2.54 * DPI)), int(round(h_cm / 2.54 * DPI))), dims
            assert model["gel"]["height_cm"] == h_cm          # model 与 ep-meta 同一高度
            assert abs(dims[1] / dims[0] - 1.6) <= 0.01, dims  # 胶面图就是 1.6 的比例

            # 二次运行：0 改动（逐字节不变）
            before = open(doc, "rb").read()
            out = _run("canvas", "crop-to-lanes", doc)
            assert "0 个改动" in out, out
            assert open(doc, "rb").read() == before

            # 再把框压扁到 0.6×：正确重裁并改写 ep-meta.gel.height_cm
            _rewrite_crop_aspect(doc, 0.6)
            out = _run("canvas", "crop-to-lanes", doc)
            assert "已按 Crop 框重建" in out, out
            meta, model, dims = _gel_state(doc)
            h_cm = meta["gel"]["height_cm"]
            assert abs(h_cm - round(8.6 * 0.6, 4)) <= 0.01, h_cm
            assert dims == (int(round(8.6 / 2.54 * DPI)), int(round(h_cm / 2.54 * DPI))), dims
            assert model["gel"]["height_cm"] == h_cm
            assert abs(dims[1] / dims[0] - 0.6) <= 0.01, dims

            # 再跑一次仍幂等
            before = open(doc, "rb").read()
            out = _run("canvas", "crop-to-lanes", doc)
            assert "0 个改动" in out, out
            assert open(doc, "rb").read() == before


# ---------------------------------------------------------------- 5) export / import

def test_export_import_crop_accepts_free_aspect_only_for_free_presets():
    frame = [[100.0, 25.0], [600.0, 25.0], [600.0, 825.0], [100.0, 825.0]]   # 5:8 = 1.6
    free_meta = {"preset": {"free_crop": True, "width_cm": 8.6, "height_cm": None},
                 "gel": {"width_cm": 8.6, "height_cm": 6.0},
                 "crop": {"photo_size": [1000, 850]}}
    fixed_meta = {"preset": {"width_cm": 8.6, "height_cm": 6.25},
                  "gel": {"width_cm": 8.6, "height_cm": 6.25},
                  "crop": {"photo_size": [1000, 850]}}
    data = {"frame_px": frame, "crop": {"photo_size": [1000, 850]}, "dpi": DPI}

    assert wexport._face_aspect(free_meta) is None
    assert abs(wexport._face_aspect(fixed_meta) - 6.25 / 8.6) < 1e-12
    assert wexport.crop_shape_errors(frame, wexport._face_aspect(free_meta)) == []

    got, size0, dpi = wexport._crop_frame(data, free_meta)
    assert got == frame and size0 == [1000, 850] and dpi == DPI

    with pytest.raises(RuntimeError, match="高宽比"):
        wexport._crop_frame(data, fixed_meta)

    # 旧文档（完全没有 preset）应保持严格：gel 有高就按高宽比校验
    legacy = {"gel": {"width_cm": 8.6, "height_cm": 6.25},
              "crop": {"photo_size": [1000, 850]}}
    with pytest.raises(RuntimeError, match="高宽比"):
        wexport._crop_frame(data, legacy)


def run():
    """供 `python -m tests.gel.test_custom_preset_free_crop` 直接跑。"""
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("test_custom_preset_free_crop: ok")


if __name__ == "__main__":
    run()
