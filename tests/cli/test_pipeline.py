"""Exercise the canvas pipeline through the public CLI with a file-backed VectorCraft double."""
import base64
import contextlib
import io
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from epcraft.cli.gel_photo import main
from epcraft.vc import control, file, sync
from epcraft.workflow import document
from epcraft.workflow.pipeline import STAGES
from ..gel.test_marker_redetect import DPI, H_CM, LANES, MARK_PASS, PAD_CM, PPC, W_CM, _FakeVC, _marker_cfg, gel_png


class _CanvasTab(_FakeVC):
    """控制口双：补上五画板阶段真正会发的 `file.place` 与两种 `object.transform`。"""

    def _c_file_place(self, params):
        """`file.place` → 内嵌图片 + 一个 image 对象（按原像素大小落 (x, y)，随后的 object.transform 再到位）。"""
        data = base64.b64decode(params["dataBase64"])
        key, w, h = file.add_image(self.doc, data)
        x, y = (float(v) for v in (params["rect"][:2]))
        node = file.image(self.doc, params.get("name", ""), key, w, h, x, y, 1.0)
        return {"ids": [self._emit(node)["id"]]}

    def _c_object_transform(self, params):
        """`object.transform`：copy=true 复制一份（同步预览图那种），省略 / false 就地左乘矩阵（in-place）。"""
        assert len(params["ids"]) == 1
        node = self._find(params["ids"][0])
        xf = sync._compose(params["matrix"], node["kind"]["xf"])
        if not params.get("copy"):
            node["kind"]["xf"] = list(xf)
            return {"ids": [node["id"]]}
        copy = file.image(self.doc, node.get("name", ""), node["kind"]["key"],
                          node["kind"]["width"], node["kind"]["height"], xf[4], xf[5], xf[0])
        copy["kind"]["xf"] = list(xf)
        return {"ids": [self._emit(copy)["id"]]}

    def _c_object_clippingMask_make(self, params):
        mask, content = [self._find(node_id) for node_id in params["ids"]]
        group = file.clip_quad(self.doc, "", file.rect_corners(mask), content)
        self._c_edit_clear(params)
        return self._emit(group)


class _Tabs:
    def __init__(self):
        self.tabs = []
        self.active = None

    def call(self, method, params=None):
        assert method == "ui.inspect", method
        return {"documents": [{"title": os.path.basename(tab.path), "dirty": tab.dirty}
                               for tab in self.tabs]}

    def open(self, path):
        tab = _CanvasTab(path)
        tab.dirty = False
        self.tabs.append(tab)
        self.active = len(self.tabs) - 1
        return {"index": self.active}

    def execute(self, command, params=None):
        if command == "document.activate":
            self.active = params["index"]
            return None
        if command == "file.close":
            self.tabs.pop(self.active)
            self.active = len(self.tabs) - 1 if self.tabs else None
            return None
        return self.tabs[self.active].execute(command, params)

    def save(self, path):
        tab = self.tabs[self.active]
        assert tab.path == os.path.abspath(path)
        tab.dirty = False
        return tab.save(path)

    def __getattr__(self, name):
        return getattr(self.tabs[self.active], name)


def _cli(*args):
    output, errors = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
        status = main([str(arg) for arg in args])
    return status, output.getvalue(), errors.getvalue()


def _run(*args):
    status, output, errors = _cli(*args)
    assert status == 0, (args, output, errors)
    return output


def test_offline_pipeline_and_init():
    with tempfile.TemporaryDirectory() as directory, patch.object(control, "listening", return_value=False), \
            patch.object(control, "connect", side_effect=AssertionError("unexpected launch")):
        doc = Path(directory) / "fig.vectorcraft"
        for stage in STAGES:
            status, _, errors = _cli("pipeline", doc, "--entry", stage)
            assert status == 2 and "先跑 epcraft launch" in errors, (stage, errors)
        assert not doc.exists()
        assert "epcraft launch" in _run("canvas", "init-canvas", doc)
        original = doc.read_bytes()
        status, _, errors = _cli("canvas", "init-canvas", doc)
        assert status == 2 and "不覆盖" in errors
        assert doc.read_bytes() == original


def test_full_pipeline_repeat_and_resume():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        photo = root / "photo.png"
        photo.write_bytes(gel_png(MARK_PASS, pad_cm=PAD_CM))
        preset = root / "gel.json"
        preset.write_text(json.dumps({"name": "synthetic", "width_cm": W_CM, "height_cm": H_CM, "lane_count": len(LANES),
                                      "lane_pitch_cm": W_CM / len(LANES)}), encoding="utf-8")
        markers = _marker_cfg(str(root / "test"))["path"]
        offsets = round(PAD_CM * PPC)
        bbox = f"{offsets},{offsets},{offsets + round(W_CM * PPC)},{offsets + round(H_CM * PPC)}"
        doc = root / "result.vectorcraft"
        other = root / "other" / doc.name
        other.parent.mkdir()
        _run("canvas", "init-canvas", other)
        unrelated = other.read_bytes()
        tabs = _Tabs()
        tabs.open(other)
        command = ("pipeline", photo, "--out", doc, "--gel-size", preset, "--markers", markers,
                   "--rect", bbox, "--no-rotate", "--dpi", DPI)

        with patch.object(control, "listening", return_value=True), patch.object(control, "Client", return_value=tabs):
            status, _, errors = _cli("pipeline", other, "--entry=img-to-crop")
            assert status == 2 and "--image" in errors
            unopened = other.with_name("unopened.vectorcraft")
            _run("canvas", "init-canvas", unopened)
            status, _, errors = _cli("pipeline", unopened, "--entry=img-to-crop", "--image", photo)
            assert status == 2 and unopened.name in errors
            assert [tab.path for tab in tabs.tabs] == [str(other)]
            broken = root / "not-a-picture.png"
            broken.write_bytes(b"not an image")
            status, _, _ = _cli("canvas", "img-to-crop", broken, "--doc", other, "--gel-size", preset)
            assert status == 2
            assert [tab.path for tab in tabs.tabs] == [str(other)] and other.read_bytes() == unrelated

            _run(*command)
            outputs = [doc, doc.with_suffix(".png"), doc.with_suffix(".mw.json")]
            before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in outputs]
            again = _run(*command)
            assert again.count("0 个改动") == len(STAGES), again
            assert [(path.read_bytes(), path.stat().st_mtime_ns) for path in outputs] == before

            scene = tabs.document_json()
            lanes = file.lay_children(file.layer_by_name(scene, "lanes"))
            tabs.execute("object.move", {"ids": [lanes[1]["id"]], "dx": 1, "dy": 0})
            expected = json.dumps(lanes, sort_keys=True)
            _run("pipeline", doc, "--entry=lane-label")
            scene = tabs.document_json()
            assert json.dumps(file.lay_children(file.layer_by_name(scene, "lanes")), sort_keys=True) == expected

            previous_seed = document.load_meta(scene)["workbench_seed"]["frame_px"]
            crop_frame = file.lay_children(file.layer_by_name(scene, "crop"))[0]
            tabs.execute("object.move", {"ids": [crop_frame["id"]], "dx": 3, "dy": 0})
            tabs.tabs[tabs.active].dirty = True
            _run("pipeline", doc, "--entry=crop-to-lanes")
            assert document.load_meta(tabs.document_json())["workbench_seed"]["frame_px"] != previous_seed
            assert other.read_bytes() == unrelated

            # Non-adjacent kept lanes: the Figure stage prints the splice disclosure; the rerun stays a no-op.
            trimmed = ("pipeline", doc, "--entry=lane-label", "--trim-lanes", "2")
            assert "请在图注中披露 0.15 cm 拼缝" in _run(*trimmed)
            assert _run(*trimmed).count("0 个改动") == len(STAGES) - STAGES.index("lane-label")


def test_config_memory_flows_between_stages():
    """`ep-meta` 记忆（spec §5.4）：显式旗标写回，后续阶段省略就沿用；缺一个两边都没给的值时，
    报错要指名本该写它的那个阶段。"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        photo = root / "photo.png"
        photo.write_bytes(gel_png(MARK_PASS, pad_cm=PAD_CM))
        preset = root / "gel.json"
        preset.write_text(json.dumps({"name": "synthetic", "width_cm": W_CM, "height_cm": H_CM,
                                      "lane_count": len(LANES), "lane_pitch_cm": W_CM / len(LANES)}),
                          encoding="utf-8")
        markers = _marker_cfg(str(root / "test"))["path"]
        lanes = root / "lanes.json"
        lanes.write_text(json.dumps({"labels": ["M", "Sample A", "Sample B"], "marker_lanes": [1]}),
                         encoding="utf-8")
        doc = root / "fig.vectorcraft"
        offsets = round(PAD_CM * PPC)
        bbox = f"{offsets},{offsets},{offsets + round(W_CM * PPC)},{offsets + round(H_CM * PPC)}"
        _run("canvas", "init-canvas", doc, "--dpi", DPI)
        tabs = _Tabs()
        tabs.open(doc)
        with patch.object(control, "listening", return_value=True), patch.object(control, "Client", return_value=tabs):
            # img-to-crop 记下胶体几何与 dpi；crop detect 不再需要 --gel-size
            _run("canvas", "img-to-crop", photo, "--doc", doc, "--gel-size", preset, "--dpi", DPI)
            meta = document.load_meta(tabs.document_json())
            assert meta["dpi"] == DPI and meta["gel"]["lane_count"] == len(LANES), meta
            assert meta["photo_sha1"] and meta["preset"]["width_cm"] == W_CM, meta
            _run("crop", "detect", doc, "--rect", bbox, "--no-rotate")
            meta = document.load_meta(tabs.document_json())
            assert len(meta["crop"]["frame_px"]) == 4 and meta["crop"]["photo_size"], meta["crop"]

            # 缺 marker 配置时，报错指名是哪个阶段本该写它
            status, _, errors = _cli("transform", "marker-band-detect", doc)
            assert status == 2 and "canvas crop-to-lanes" in errors, errors

            # crop-to-lanes 显式给一次 markers / lanes，之后两个阶段都省略
            _run("canvas", "crop-to-lanes", doc, "--markers", markers, "--lanes", lanes)
            meta = document.load_meta(tabs.document_json())
            assert meta["marker_config"]["path"] == str(markers) and meta["lane_names"][:3] == ["M", "Sample A", "Sample B"], meta

            noop = _run("canvas", "crop-to-lanes", doc)
            assert "0 个改动" in noop or "保持原样" in noop, noop
            _run("canvas", "lanes-to-transform", doc)
            _run("lanes", "lane-label", doc)
            _run("transform", "marker-band-detect", doc)
            _run("transform", "sample-band-detect", doc)

            # 显式 --dpi 覆盖并写回；再省略时沿用
            _run("canvas", "crop-to-lanes", doc, "--dpi", 200)
            assert document.load_meta(tabs.document_json())["dpi"] == 200
            _run("canvas", "crop-to-lanes", doc)
            assert document.load_meta(tabs.document_json())["dpi"] == 200

            # 命令行列一个不存在的 --entry 是用法错误（退出 2）
            status, _, errors = _cli("pipeline", doc, "--entry=bogus")
            assert status == 2 and "bogus" in errors, errors


def run():
    cases = (test_offline_pipeline_and_init, test_full_pipeline_repeat_and_resume,
             test_config_memory_flows_between_stages)
    for case in cases:
        case()
    print(f"test_pipeline {len(cases)}/{len(cases)} passed")
