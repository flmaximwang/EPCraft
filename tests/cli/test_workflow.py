"""Offline checks for the top-level `export` / `import` commands (spec §8 / §10.8).

Covers the path preflight (document / photo / JSON aliases, hardlinks, directories, missing
parents, sibling outputs), the four DPI rules, the live-Crop snapshot, validated Crop import
through `document.commit_document`, and the Lanes (JSON) import that reuses `workbench_io` +
`vc.sync` as one undo step without running any downstream stage.

No VectorCraft process: the control-port client and document helpers are patched.
"""
import json
import os
import tempfile
import types

from epcraft.cli import gel_photo
from epcraft.gel import mw
from epcraft.figure import workbench_io
from epcraft.vc import sync as sync_exec
from epcraft.workflow import document as wdoc
from epcraft.workflow import export as wexport
from .test_cli import _patched, _run


PNG_HEAD = b"\x89PNG test"


class _Client:
    """最小活文档客户端：记下导出 / 保存 / 命令序列。"""

    def __init__(self, boards=("Crop", "Lanes", "Transformation", "Figure", "Profiles"),
                 document=None):
        self.boards = [{"name": n} for n in boards]
        self.document = document if document is not None else {"doc": True}
        self.exports = []
        self.saved = []
        self.commands = []

    def inspect(self, depth=0):
        return {"artboards": self.boards}

    def export_png(self, path, artboard, dpi, background="white"):
        self.exports.append((os.path.basename(path), artboard, dpi, background))
        with open(path, "wb") as stream:
            stream.write(PNG_HEAD)
        return 10, 20, dpi

    def execute(self, command, params=None):
        self.commands.append((command, params or {}))
        return {}

    def call(self, command, params=None):
        self.commands.append((command, params or {}))
        return {}

    def document_json(self):
        return self.document

    def save(self, path):
        self.saved.append(path)
        return {}, {}


def _env(td, meta=None, boards=("Crop", "Lanes", "Transformation", "Figure", "Profiles")):
    doc = os.path.join(td, "fig.vectorcraft")
    with open(doc, "wb") as stream:
        stream.write(b"original document")
    photo = os.path.join(td, "photo.jpg")
    with open(photo, "wb") as stream:
        stream.write(b"photo")
    meta = dict(meta or {"dpi": 200, "photo": photo,
                         "gel": {"width_cm": 8.6, "height_cm": 6.25},
                         "crop": {"photo_size": [1000, 800], "frame_px": [[10, 10], [300, 10],
                                                                         [300, 220], [10, 220]]}})
    builder = {"top": {"document": {"artboards": [], "layers": []}}, "blobs": {}}
    client = _Client(boards=boards)
    return doc, photo, meta, builder, client


def _export(doc, **overrides):
    args = types.SimpleNamespace(doc=doc, canvas_name="figure", format="png", out=None,
                                 dpi=None, background="white", port=7797)
    vars(args).update(overrides)
    return args


def _patch_export(meta, builder, client, document=None):
    """把 cmd_export 依赖的读盘 / 活文档入口换成假对象。"""
    return [
        _patched(wdoc, "load_builder", lambda path: builder),
        _patched(wdoc, "load_meta", lambda obj: meta),
        _patched(wdoc, "live_document",
                 lambda port, path, open_if_missing=True: (client, document or client.document, {})),
        _patched(wexport, "_report", lambda document, blobs, args=None, **kw: {"lanes": [], "notes": []}),
        _patched(mw, "write_v2", lambda report, path: open(path, "w", encoding="utf-8").write("{}")),
    ]


def _run_patched(patches, func):
    try:
        for patch in patches:
            patch.__enter__()
        return func()
    finally:
        for patch in reversed(patches):
            patch.__exit__(None, None, None)


def test_export_all_dpi_rules():
    with tempfile.TemporaryDirectory() as td:
        doc, _photo, meta, builder, client = _env(td)
        with _patched(wdoc, "load_builder", lambda path: builder), \
                _patched(wdoc, "load_meta", lambda obj: meta), \
                _patched(wdoc, "live_document",
                         lambda port, path, open_if_missing=True: (client, client.document, {})), \
                _patched(wexport, "_report", lambda document, blobs, args=None, **kw: {"lanes": [], "notes": []}), \
                _patched(mw, "write_v2",
                         lambda report, path: open(path, "w", encoding="utf-8").write("{}")):
            assert wexport.cmd_export(_export(doc, canvas_name="all")) == 0
        # 五张图（figure / crop / lanes / transform / profile）：figure 缺省 300，其它画板缺省
        # ep-meta.dpi=200；画板按名字找（可重排）
        assert client.exports == [
            ("fig.png", 3, 300, "white"),
            ("fig.crop.png", 0, 200, "white"),
            ("fig.lanes.png", 1, 200, "white"),
            ("fig.transform.png", 2, 200, "white"),
            ("fig.profile.png", 4, 200, "white"),
        ], client.exports
        assert os.path.isfile(os.path.join(td, "fig.mw.json"))
        with open(os.path.join(td, "fig.mw.json"), encoding="utf-8") as stream:
            assert stream.read() == "{}"
        with open(doc, "rb") as stream:
            assert stream.read() == b"original document", "export 不该改文档"
        assert client.saved == []


def test_export_all_explicit_dpi_wins():
    with tempfile.TemporaryDirectory() as td:
        doc, _photo, meta, builder, client = _env(td)
        _run_patched(_patch_export(meta, builder, client),
                     lambda: wexport.cmd_export(_export(doc, canvas_name="all", dpi=150)))
        assert [item[2] for item in client.exports] == [150] * 5, client.exports
        # 单张非 figure 画板也一样：显式值覆盖 ep-meta.dpi
        with _patched(wdoc, "load_builder", lambda path: builder), \
                _patched(wdoc, "load_meta", lambda obj: meta), \
                _patched(wdoc, "live_document",
                         lambda port, path, open_if_missing=True: (client, client.document, {})):
            assert wexport.cmd_export(_export(doc, canvas_name="crop", dpi=90)) == 0
        assert client.exports[-1] == ("fig.crop.png", 0, 90, "white"), client.exports[-1]


def test_export_reordered_artboards_use_names():
    client = _Client(boards=("Profiles", "Figure", "Lanes", "Crop", "Transformation"))
    assert wexport._board_index(client, "Figure") == 1
    assert wexport._board_index(client, "Crop") == 3
    assert wexport._board_index(client, "Transformation") == 4
    try:
        wexport._board_index(client, "Missing")
    except RuntimeError as error:
        assert "Missing" in str(error) and "Profiles" in str(error), str(error)
    else:
        raise AssertionError("缺画板却没报错")
    twice = _Client(boards=("Figure", "Figure"))
    try:
        wexport._board_index(twice, "Figure")
    except RuntimeError as error:
        assert "2" in str(error), str(error)
    else:
        raise AssertionError("重复画板却没报错")


def test_export_preflight_is_all_or_nothing():
    with tempfile.TemporaryDirectory() as td:
        doc, photo, meta, builder, client = _env(td)
        # 报告路径与照片是硬链接：必须在写任何 PNG 之前拒绝
        os.link(photo, os.path.join(td, "fig.mw.json"))
        import contextlib
        with contextlib.ExitStack() as stack:
            for patch in _patch_export(meta, builder, client):
                stack.enter_context(patch)
            try:
                wexport.cmd_export(_export(doc, canvas_name="all"))
            except ValueError as error:
                assert "fig.mw.json" in str(error), str(error)
            else:
                raise AssertionError("报告路径指向照片却没有被拒")
            assert client.exports == [], "预检失败前不应导出任何 PNG"
            for bad, needle in ((doc, "输入文件"), (photo, "输入文件"),
                                (td, "目录"), (os.path.join(td, "no", "x.png"), "目录不存在")):
                try:
                    wexport.cmd_export(_export(doc, out=bad))
                except ValueError as error:
                    assert needle in str(error), (bad, str(error))
                else:
                    raise AssertionError("%r 该被拒绝" % (bad,))
        assert client.exports == [], "所有拒绝都发生在导出之前"


def test_export_hardlink_alias_refused():
    with tempfile.TemporaryDirectory() as td:
        doc, photo, meta, builder, client = _env(td)
        alias = os.path.join(td, "alias.png")
        os.link(photo, alias)
        with _patched(wdoc, "load_builder", lambda path: builder), \
                _patched(wdoc, "load_meta", lambda obj: meta), \
                _patched(wdoc, "live_document",
                         lambda port, path, open_if_missing=True: (client, client.document, {})):
            for target in (alias, doc, photo):
                try:
                    wexport.cmd_export(_export(doc, out=target))
                except ValueError as error:
                    assert "输入文件" in str(error), (target, str(error))
                else:
                    raise AssertionError("%s 是输入的别名却没有被拒" % target)
        assert client.exports == []


def test_crop_json_snapshot_uses_live_frame():
    with tempfile.TemporaryDirectory() as td:
        doc, _photo, meta, builder, client = _env(td)
        live_frame = [[100.0, 100.0], [600.0, 100.0], [600.0, 250.0], [100.0, 250.0]]
        seen = {}

        def read_frame(document, doc_meta, face_aspect):
            seen["face_aspect"] = face_aspect
            return live_frame, []

        target = os.path.join(td, "live.crop.json")
        with _patched(wdoc, "load_builder", lambda path: builder), \
                _patched(wdoc, "load_meta", lambda obj: meta), \
                _patched(wdoc, "live_document",
                         lambda port, path, open_if_missing=True: (client, client.document, {})), \
                _patched(wexport.crop_geom, "read_frame", read_frame):
            assert wexport.cmd_export(_export(doc, canvas_name="crop", format="json",
                                              out=target)) == 0
        with open(target, encoding="utf-8") as stream:
            data = json.load(stream)
        assert data["schema"] == "ep-craft-crop-frame" and data["version"] == 1
        assert data["frame_px"] == live_frame, data
        assert data["crop"]["photo_size"] == [1000, 800], data
        assert data["crop"]["frame_px"] == live_frame, data
        assert data["dpi"] == 200, data
        assert abs(seen["face_aspect"] - 6.25 / 8.6) < 1e-9, seen


def test_crop_json_refuses_bad_live_frame():
    with tempfile.TemporaryDirectory() as td:
        doc, _photo, meta, builder, client = _env(td)
        target = os.path.join(td, "bad.crop.json")
        with _patched(wdoc, "load_builder", lambda path: builder), \
                _patched(wdoc, "load_meta", lambda obj: meta), \
                _patched(wdoc, "live_document",
                         lambda port, path, open_if_missing=True: (client, client.document, {})), \
                _patched(wexport.crop_geom, "read_frame", lambda d, m, a: (None, ["框坏了"])):
            try:
                wexport.cmd_export(_export(doc, canvas_name="crop", format="json", out=target))
            except RuntimeError as error:
                assert "框坏了" in str(error), str(error)
            else:
                raise AssertionError("坏框却写出了 JSON")
        assert not os.path.exists(target)


def _crop_data(frame, size0=(1000, 800), dpi=200):
    return {"schema": "ep-craft-crop-frame", "version": 1,
            "crop": {"photo_size": list(size0)},
            "frame_px": frame, "dpi": dpi}


def _import_env(td, meta):
    doc, photo, meta, _builder, client = _env(td, meta=meta)
    data = _crop_data([[100, 100], [600, 100], [600, 463.4], [100, 463.4]])
    path = os.path.join(td, "crop.json")
    with open(path, "w", encoding="utf-8") as stream:
        json.dump(data, stream)
    return doc, path, client


def test_import_crop_validates_then_commits():
    with tempfile.TemporaryDirectory() as td:
        doc, input_path, client = _import_env(td, None)
        meta = {"dpi": 200, "gel": {"width_cm": 8.6, "height_cm": 6.25},
                "crop": {"photo_size": [1000, 800]}}
        builder = {"top": {"document": {"artboards": [], "layers": []}}}
        calls = {"commit": 0, "set_meta": None, "replaced": None}
        with _patched(wdoc, "load_builder", lambda path: builder), \
                _patched(wdoc, "load_meta", lambda obj: meta), \
                _patched(wdoc, "prepare_write", lambda port, path: client), \
                _patched(wdoc, "require_init", lambda doc: None), \
                _patched(wdoc, "frame_to_pt", lambda document, frame, size0: [[0, 0]] * 4), \
                _patched(wdoc, "replace_layer_objects",
                         lambda doc, name, nodes: calls.update(replaced=(name, nodes))), \
                _patched(wdoc, "set_meta", lambda doc, data: calls.update(set_meta=dict(data))), \
                _patched(wdoc, "commit_document",
                         lambda c, b, p: calls.update(commit=calls["commit"] + 1)), \
                _patched(wexport.vc_file, "rect", lambda *a, **k: {"kind": "rect"}):
            assert wexport.cmd_import(_export(doc, canvas_name="crop", input=input_path)) == 0
        assert calls["commit"] == 1, calls
        assert calls["replaced"][0] == "crop" and calls["replaced"][1] == [{"kind": "rect"}]
        assert calls["set_meta"]["crop"]["frame_px"][2] == [600.0, 463.4]
        assert calls["set_meta"]["crop"]["photo_size"] == [1000, 800]
        assert calls["set_meta"]["dpi"] == 200


def test_import_crop_rejects_before_commit():
    with tempfile.TemporaryDirectory() as td:
        doc, input_path, client = _import_env(td, None)
        meta = {"dpi": 200, "gel": {"width_cm": 8.6, "height_cm": 6.25},
                "crop": {"photo_size": [1000, 800]}}
        builder = {"top": {"document": {"artboards": [], "layers": []}}}
        calls = {"commit": 0}
        cases = [
            # 照片尺寸与目标文档不同
            (_crop_data([[100, 100], [600, 100], [600, 463.4], [100, 463.4]],
                        size0=(900, 700)), "照片尺寸"),
            # 高宽比与预设不符（正方形）
            (_crop_data([[100, 100], [600, 100], [600, 600], [100, 600]]), "高宽比"),
            # 角点跑到照片外（保持预设比例，先通过形状校验）
            (_crop_data([[-50, 100], [450, 100], [450, 463.4], [-50, 463.4]]), "超出照片范围"),
        ]
        with _patched(wdoc, "load_builder", lambda path: builder), \
                _patched(wdoc, "load_meta", lambda obj: meta), \
                _patched(wdoc, "prepare_write", lambda port, path: client), \
                _patched(wdoc, "require_init", lambda doc: None), \
                _patched(wdoc, "commit_document",
                         lambda c, b, p: calls.update(commit=calls["commit"] + 1)):
            for data, needle in cases:
                with open(input_path, "w", encoding="utf-8") as stream:
                    json.dump(data, stream)
                try:
                    wexport.cmd_import(_export(doc, canvas_name="crop", input=input_path))
                except RuntimeError as error:
                    assert needle in str(error), (needle, str(error))
                else:
                    raise AssertionError("%r 该被拒绝" % (needle,))
        assert calls["commit"] == 0, "校验失败却 commit 了"


def test_import_lanes_single_undo_no_downstream():
    with tempfile.TemporaryDirectory() as td:
        doc, _photo, meta, builder, client = _env(td)
        data = {"schema": "ep-craft-workbench-lanes", "version": 1}
        input_path = os.path.join(td, "lane.json")
        with open(input_path, "w", encoding="utf-8") as stream:
            json.dump(data, stream)
        seen = {"apply": [], "save": []}
        ops = [{"op": "set_text", "id": 1, "text": "{}"}]

        def apply_ops(c, operations, document, label=None):
            seen["apply"].append((operations, label))
            return {"ops": len(operations)}

        def save(path):
            seen["save"].append(path)
            return {}, {}

        client.save = save
        with _patched(wdoc, "load_builder", lambda path: builder), \
                _patched(wdoc, "load_meta", lambda obj: meta), \
                _patched(wdoc, "prepare_write", lambda port, path: client), \
                _patched(wdoc, "model_from", lambda document: ({"lanes": []}, [])), \
                _patched(workbench_io, "validate_export", lambda data, model: dict(data)), \
                _patched(workbench_io, "plan_import",
                         lambda document, model, clean: (ops, None, ["1 条泳道"], [])), \
                _patched(sync_exec, "apply_ops_live", apply_ops), \
                _patched(sync_exec, "describe", lambda done: "1 个操作"), \
                _patched(wdoc, "commit_document",
                         lambda *a, **k: (_ for _ in ()).throw(AssertionError("workbench 导入不该重写文档"))):
            assert wexport.cmd_import(_export(doc, canvas_name="lanes", input=input_path)) == 0
        assert seen["apply"] == [(ops, "epcraft import lanes")], seen
        assert seen["save"] == [doc], seen
        assert client.exports == [], "import 不该导出"


def test_export_cli_error_boundary():
    """main 把 export 的 ValueError 收成一行 [!] … + exit 2（不吐 traceback）。"""
    with tempfile.TemporaryDirectory() as td:
        doc, _photo, meta, builder, client = _env(td)
        with _patched(wdoc, "load_builder", lambda path: builder), \
                _patched(wdoc, "load_meta", lambda obj: meta), \
                _patched(wdoc, "live_document",
                         lambda port, path, open_if_missing=True: (client, client.document, {})):
            rc, out, err = _run(["export", doc, "--out", doc])
        assert rc == 2 and out == "" and err.startswith("[!] ") and "输入文件" in err, (rc, out, err)
        assert "\n" not in err.rstrip("\n"), err


def test_export_report_reuses_saved_peak_margins():
    """导出重算报告与 transform-to-profile 同口径（spec peak-detection-margins §4.2）：
    命令行显式边距 > ep-meta.peak_margins > 模块常量 —— 否则导出会按默认边距把报告改回去。"""
    from epcraft.gel import profiles

    model = {"lanes": [{"lane": 1}],
             "meta": {"peak_margins": {"top_cm": 0.2, "bottom_cm": 0.07}}}
    seen = []

    def fake_analyze(mdl, png, names, **kwargs):
        seen.append((kwargs.get("top_margin_cm"), kwargs.get("bottom_margin_cm")))
        return {"lanes": []}

    def report(args=None):
        patches = [
            _patched(wexport.wdoc, "model_from", lambda document: (model, [])),
            _patched(wexport.wdoc, "gel_png", lambda document, blobs: (None, b"gel")),
            _patched(wexport.vc_file, "transformed_gel_node", lambda document: {"id": 1}),
            _patched(wexport.wdoc, "transformed_gel_png",
                     lambda document, blobs: (None, b"transformed")),
            _patched(wexport.profiles, "analyze", fake_analyze),
        ]
        return _run_patched(patches, lambda: wexport._report({"doc": 1}, {}, args))

    got = report()
    assert seen == [(0.2, 0.07)], seen
    assert got["lanes"] == []
    # pipeline 从 transform-to-profile 起步：显式边距经 args 直传，导出必须用同一组
    report(types.SimpleNamespace(top_margin=0.3, bottom_margin=None))
    assert seen[-1] == (0.3, 0.07), seen
    report(types.SimpleNamespace(top_margin=None, bottom_margin=0.0))
    assert seen[-1] == (0.2, 0.0), seen
    # 没有 ep-meta 记录 → 模块默认（.15/.05）
    model["meta"] = {}
    report()
    assert seen[-1] == (profiles.PEAK_TOP_MARGIN_CM, profiles.PEAK_BOTTOM_MARGIN_CM), seen


def test_replace_prefix_ops_skips_unchanged_groups():
    """_replace_prefix_ops 按前缀各自比对：新增 tag / t-tag 时不得把未变的 edge 锚点连线删掉重画。"""
    from epcraft.vc import file as vc_file
    from epcraft.workflow import workbench as wworkbench

    doc = vc_file.new_doc("prefix_diff")
    vc_file.add_artboard(doc, "Lanes", 0, 0, 200, 200)
    lay = vc_file.add_layer(doc, "analysis", printable=False)
    edge1 = vc_file.line(doc, "edge 1.1", (10.0, 20.0), (30.0, 20.0), (0, 0.7, 1))
    edge2 = vc_file.line(doc, "edge 1.2", (10.0, 80.0), (30.0, 80.0), (0, 0.7, 1))
    vc_file.lay_children(lay).extend([edge1, edge2])

    edge_specs = [
        {"kind": "line", "layer": "analysis", "name": "edge 1.1",
         "a": (10.0, 20.0), "b": (30.0, 20.0), "rgb": (0, 0.7, 1), "w": 0.6},
        {"kind": "line", "layer": "analysis", "name": "edge 1.2",
         "a": (10.0, 80.0), "b": (30.0, 80.0), "rgb": (0, 0.7, 1), "w": 0.6},
    ]
    tag_spec = {"kind": "text", "layer": "analysis", "name": "tag 1", "text": "1",
                "size": 6.0, "x": 20.0, "y": 16.0, "justify": "Center", "rgb": (0.35, 0.35, 0.35)}
    ttag_spec = {"kind": "text", "layer": "analysis", "name": "t-tag 1", "text": "1",
                 "size": 6.0, "x": 20.0, "y": 240.0, "justify": "Center", "rgb": (0.35, 0.35, 0.35)}

    ctx = {"document": doc["top"]["document"]}
    prefixes = ("tag ", "edge ", "t-tag ")

    # 1) lane-label 场景：新增 tag 1，已有 edge 不变 → 只建 tag 1，不动 edge
    ops1 = wworkbench._replace_prefix_ops(ctx, "analysis", [tag_spec] + edge_specs, prefixes)
    assert [op["op"] for op in ops1] == ["create"], ops1
    assert ops1[0]["spec"]["name"] == "tag 1", ops1

    # 2) lanes-to-transform 场景：已有 tag 1 + edge，新增 t-tag 1 → 只建 t-tag 1，不动 tag / edge
    tag_node = vc_file.text(doc, "tag 1", 20.0, 16.0, "1", size=6.0, justify="Center", rgb=(0.35, 0.35, 0.35))
    vc_file.lay_children(lay).append(tag_node)
    ops2 = wworkbench._replace_prefix_ops(ctx, "analysis", [tag_spec] + edge_specs + [ttag_spec], prefixes)
    assert [op["op"] for op in ops2] == ["create"], ops2
    assert ops2[0]["spec"]["name"] == "t-tag 1", ops2

    # 3) 仅 edge 变化（如拖了底锚点），tag / t-tag 不变 → 只替换 edge 组
    ttag_node = vc_file.text(doc, "t-tag 1", 20.0, 240.0, "1", size=6.0, justify="Center", rgb=(0.35, 0.35, 0.35))
    vc_file.lay_children(lay).append(ttag_node)
    moved_edges = [edge_specs[0], dict(edge_specs[1], a=(12.0, 80.0), b=(32.0, 80.0))]
    ops3 = wworkbench._replace_prefix_ops(ctx, "analysis", [tag_spec] + moved_edges + [ttag_spec], prefixes)
    del_ids = {op["id"] for op in ops3 if op["op"] == "delete"}
    add_names = [op["spec"]["name"] for op in ops3 if op["op"] == "create"]
    assert del_ids == {edge1["id"], edge2["id"]}, ops3
    assert add_names == ["edge 1.1", "edge 1.2"], ops3

    # 4) 仅 t-tag 被移除 → 只删 t-tag，tag / edge 不动
    ops4 = wworkbench._replace_prefix_ops(ctx, "analysis", [tag_spec] + edge_specs, prefixes)
    assert ops4 == [{"op": "delete", "id": ttag_node["id"]}], ops4


def run():
    tests = [test_export_all_dpi_rules, test_export_all_explicit_dpi_wins,
             test_export_reordered_artboards_use_names, test_export_preflight_is_all_or_nothing,
             test_export_hardlink_alias_refused, test_crop_json_snapshot_uses_live_frame,
             test_crop_json_refuses_bad_live_frame, test_import_crop_validates_then_commits,
             test_import_crop_rejects_before_commit,
             test_import_lanes_single_undo_no_downstream, test_export_cli_error_boundary,
             test_export_report_reuses_saved_peak_margins,
             test_replace_prefix_ops_skips_unchanged_groups]
    for test in tests:
        test()
    print("test_workflow %d/%d passed" % (len(tests), len(tests)))
    return len(tests)


if __name__ == "__main__":
    run()
