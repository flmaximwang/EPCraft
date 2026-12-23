#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_cli：公开 `epcraft` 命令层测试 —— 不启动 VectorCraft、不读用户文件。

覆盖：spec canvas-pipeline §4 的新命令树、§9 的旧命令/旧参数拒绝、缺 action 的组报 usage、
launch 的 connect/open、顶层 export/import 的参数转交，以及 main 的一行错误边界
（RuntimeError / OSError / ValueError → 2）。

运行：PYTHONPATH=src python3 -m tests.cli.test_cli（在仓库根目录）
"""
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import types
from pathlib import Path


import epcraft                    # noqa: E402
from epcraft.cli import canvas as canvas_cli
from epcraft.cli import gel_photo
from epcraft.vc import control as vc_control


# ---------------------------------------------------------------- 小工具

class _FakeClient:
    def __init__(self, artboards=None):
        self.artboards = artboards if artboards is not None else [
            {"name": "Crop"}, {"name": "Lanes"}, {"name": "Transformation"},
            {"name": "Figure"}, {"name": "Profiles"}]
        self.exported = []
        self.opened = []
        self.activated = []

    def inspect(self, depth=0):
        return {"artboards": self.artboards}

    def execute(self, command, params=None):
        if command == "document.activate":
            self.activated.append(params["index"])
        return {}

    def open(self, path):
        self.opened.append(path)
        return {}

    def export_png(self, path, artboard, dpi, background="white"):
        self.exported.append((path, artboard, dpi, background))
        with open(path, "wb") as f:
            f.write(b"\x89PNG selftest")
        return 10, 20, dpi


@contextlib.contextmanager
def _patched(obj, name, value):
    old = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, old)


def _run(argv, canvas=True):
    """跑 main，返回 (rc, stdout, stderr)。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = gel_photo.main(argv, canvas=canvas)
    return rc, out.getvalue(), err.getvalue()


# ---------------------------------------------------------------- parser

def test_parser_hierarchy():
    ap = gel_photo.build_parser(canvas=True)
    cases = [
        (["launch"], "launch", None, "cmd_launch"),
        (["launch", "fig.vectorcraft", "--port", "7800"], "launch", None, "cmd_launch"),
        (["pipeline", "x.jpg"], "pipeline", None, "cmd_pipeline"),
        (["pipeline", "fig.vectorcraft", "--entry", "transform-to-figure"], "pipeline", None,
         "cmd_pipeline"),
        (["canvas", "init-canvas", "f.vectorcraft"], "canvas", "init-canvas", "cmd_init_canvas"),
        (["canvas", "img-to-crop", "x.jpg", "--doc", "f.vectorcraft"], "canvas", "img-to-crop",
         "cmd_img_to_crop"),
        (["canvas", "crop-to-lanes", "f.vectorcraft"], "canvas", "crop-to-lanes",
         "cmd_crop_to_lanes"),
        (["canvas", "lanes-to-transform", "f.vectorcraft"], "canvas", "lanes-to-transform",
         "cmd_lanes_to_transform"),
        (["canvas", "transform-to-profile", "f.vectorcraft"], "canvas", "transform-to-profile",
         "cmd_transform_to_profile"),
        (["canvas", "transform-to-figure", "f.vectorcraft"], "canvas", "transform-to-figure",
         "cmd_transform_to_figure"),
        (["crop", "detect", "f.vectorcraft"], "crop", "detect", "cmd_crop_detect"),
        (["crop", "probe", "x.jpg"], "crop", "probe", "cmd_probe"),
        (["lanes", "lane-position", "f.vectorcraft"], "lanes", "lane-position",
         "cmd_lane_position"),
        (["lanes", "lane-label", "f.vectorcraft"], "lanes", "lane-label", "cmd_lane_label"),
        (["lanes", "label-targets", "f.vectorcraft"], "lanes", "label-targets",
         "cmd_label_targets"),
        (["lanes", "snap-anchors", "f.vectorcraft", "--targets", "2"], "lanes",
         "snap-anchors", "cmd_snap_anchors"),
        (["lanes", "add-target", "f.vectorcraft", "--y", "1.85"], "lanes",
         "add-target", "cmd_add_target"),
        (["transform", "marker-band-detect", "f.vectorcraft"], "transform", "marker-band-detect",
         "cmd_marker_band_detect"),
        (["transform", "sample-band-detect", "f.vectorcraft"], "transform", "sample-band-detect",
         "cmd_sample_band_detect"),
        (["export", "f.vectorcraft"], "export", None, "cmd_export"),
        (["import", "f.vectorcraft", "--canvas", "lanes", "--input", "d.json"],
         "import", None, "cmd_import"),
        (["densitometry", "measure", "fig.mw.json"], "densitometry", "measure", "cmd_measure"),
        (["dens", "measure", "fig.mw.json", "--lanes", "2-4"], "dens", "measure", "cmd_measure"),
        (["doctor"], "doctor", None, "cmd_doctor"),
        (["selftest"], "selftest", None, "cmd_selftest"),
    ]
    for argv, cmd, action, func in cases:
        a = ap.parse_args(argv)
        assert a.cmd == cmd, (argv, a.cmd)
        assert getattr(a, "action", None) == action, (argv, getattr(a, "action", None))
        assert a.func.__name__ == func, (argv, a.func)

    # 默认值：launch 端口 7797；pipeline 默认 init-canvas / label；舞台命令的 --dpi 缺省 None
    # （交给 ep-meta 的记忆），只有 init-canvas / img-to-crop 建文档时默认 300。
    a = ap.parse_args(["launch"])
    assert a.port == vc_control.DEFAULT_PORT and a.doc is None
    a = ap.parse_args(["pipeline", "x.jpg"])
    assert (a.entry, a.mode, a.out, a.image, a.dpi) == ("init-canvas", "label", None, None, None)
    assert a.trim_lanes is None and a.reset_peaks is None
    assert a.top_margin is None and a.bottom_margin is None
    a = ap.parse_args(["canvas", "init-canvas", "f.vectorcraft"])
    assert a.doc == "f.vectorcraft" and a.dpi == 300
    a = ap.parse_args(["canvas", "crop-to-lanes", "f.vectorcraft"])
    assert a.dpi is None and a.profiles is None and a.port == vc_control.DEFAULT_PORT
    a = ap.parse_args(["canvas", "lanes-to-transform", "f.vectorcraft"])
    assert not hasattr(a, "dpi") and a.port == vc_control.DEFAULT_PORT
    a = ap.parse_args(["lanes", "lane-position", "f.vectorcraft"])
    assert a.mode == "auto" and a.positions is None and a.move is None and a.line is None
    assert a.anchor_count is None
    a = ap.parse_args(["lanes", "lane-position", "f.vectorcraft", "--anchor-count", "5"])
    assert a.anchor_count == 5
    a = ap.parse_args(["lanes", "lane-label", "f.vectorcraft"])
    assert a.shift_labels == 0 and a.lanes is None
    a = ap.parse_args(["lanes", "label-targets", "f.vectorcraft"])
    assert a.target_heights_cm is None and a.port == vc_control.DEFAULT_PORT
    a = ap.parse_args(["lanes", "label-targets", "f.vectorcraft",
                       "--target-heights-cm", "1.2,3.0,4.8", "--port", "7800"])
    assert a.target_heights_cm == "1.2,3.0,4.8" and a.port == 7800 and a.doc == "f.vectorcraft"

    # lanes snap-anchors：--targets 必填（argparse 用法错误）；--target-heights-cm 可选，
    # 缺省 None 表示「读 lane targets 画布上的目标行」。
    a = ap.parse_args(["lanes", "snap-anchors", "f.vectorcraft", "--targets", "1-2"])
    assert a.targets == "1-2" and a.target_heights_cm is None and a.doc == "f.vectorcraft"
    assert a.port == vc_control.DEFAULT_PORT
    a = ap.parse_args(["lanes", "snap-anchors", "f.vectorcraft", "--targets", "2",
                       "--target-heights-cm", "1.2,3.0,4.8", "--port", "7802"])
    assert a.target_heights_cm == "1.2,3.0,4.8" and a.port == 7802
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        try:
            ap.parse_args(["lanes", "snap-anchors", "f.vectorcraft"])
        except SystemExit as e:
            assert e.code == 2, e.code
        else:
            raise AssertionError("snap-anchors 缺 --targets 却通过了")
    assert "--targets" in err.getvalue(), err.getvalue()

    # lanes add-target：--y 可缺省（读画布新增线）、可重复（追加成列表）。
    a = ap.parse_args(["lanes", "add-target", "f.vectorcraft"])
    assert a.y is None and a.doc == "f.vectorcraft" and a.port == vc_control.DEFAULT_PORT
    a = ap.parse_args(["lanes", "add-target", "f.vectorcraft", "--y", "1.85",
                       "--y", "3.40", "--port", "7803"])
    assert a.y == ["1.85", "3.40"] and a.port == 7803
    a = ap.parse_args(["transform", "marker-band-detect", "f.vectorcraft"])
    assert a.lane is None and a.markers is None and a.preset is None
    # 检峰边距：缺省 None（= 沿用 ep-meta / 常量，解析成 None 才能区分「显式给 0」）
    assert a.top_margin is None and a.bottom_margin is None
    a = ap.parse_args(["transform", "sample-band-detect", "f.vectorcraft"])
    assert a.reset_peaks is None and a.top_margin is None and a.bottom_margin is None
    a = ap.parse_args(["export", "f.vectorcraft"])
    assert a.canvas_name == "figure" and a.format == "png" and a.dpi is None
    assert a.background == "white" and a.out is None and a.port == vc_control.DEFAULT_PORT
    a = ap.parse_args(["import", "f.vectorcraft", "--canvas", "crop", "--input", "c.json"])
    assert a.canvas_name == "crop" and a.input == "c.json" and a.port == vc_control.DEFAULT_PORT

    # densitometry measure 的默认值（＝§4.1 的常量）与旗标
    a = ap.parse_args(["dens", "measure", "fig.mw.json"])
    assert a.flank_cm == 0.15 and a.min_ink == 0.5 and a.out is None and a.lanes is None
    assert a.include_marker is False and a.include_trimmed is False
    assert ap.parse_args(["dens", "measure", "fig.mw.json", "--include-marker"]).include_marker is True

    # 顶层正好是 spec §4 的命令（旧 workflow 组与扁平命令都不在）
    assert set(ap._subparsers._group_actions[0].choices) == {
        "launch", "pipeline", "canvas", "crop", "lanes", "transform", "profile", "figure",
        "export", "import", "densitometry", "dens", "selftest", "doctor"}

    # 组必须带 action：每个组单独出现时 argparse 打 usage 并以 2 退出
    for group in ("canvas", "crop", "lanes", "transform", "profile", "figure", "densitometry",
                  "dens"):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            try:
                ap.parse_args([group])
            except SystemExit as e:
                assert e.code == 2, (group, e.code)
            else:
                raise AssertionError("组 %s 不带 action 却通过了" % group)
        assert "usage:" in err.getvalue() and group in err.getvalue(), (group, err.getvalue())


def test_removed_commands():
    """spec §9：workflow 组与旧扁平 / 组内 sync·edit·render·export 一律 invalid choice（exit 2）。"""
    ap = gel_photo.build_parser(canvas=True)
    rejected = [
        ["workflow"], ["workflow", "init-canvas", "f.vectorcraft"],
        ["figure", "render", "x.jpg", "--out", "f.vectorcraft"],
        ["figure", "edit", "f.vectorcraft"], ["figure", "sync", "f.vectorcraft"],
        ["figure", "export", "f.vectorcraft"],
        # 旧 workbench 组整组删除：阶段搬到了 canvas / lanes / transform
        ["workbench"], ["workbench", "sync", "f.vectorcraft"],
        ["workbench", "edit", "f.vectorcraft"], ["workbench", "export", "f.vectorcraft"],
        ["workbench", "import", "f.vectorcraft", "--input", "d.json"],
        ["workbench", "lane-position", "f.vectorcraft"],
        ["workbench", "lane-label", "f.vectorcraft"],
        ["workbench", "marker-band-detect", "f.vectorcraft"],
        ["workbench", "sample-band-detect", "f.vectorcraft"],
        # 旧画板名（workbench）也一并消失
        ["canvas", "crop-to-workbench", "f.vectorcraft"],
        ["canvas", "workbench-to-figure", "f.vectorcraft"],
        ["canvas", "workbench-to-profile", "f.vectorcraft"],
        ["import", "f.vectorcraft", "--canvas", "workbench", "--input", "d.json"],
        ["crop", "sync", "f.vectorcraft"], ["profile", "sync", "f.vectorcraft"],
        ["probe", "x.jpg"], ["render", "x.jpg", "--out", "f"],
        ["sync", "f.vectorcraft"], ["edit", "f.vectorcraft"],
        ["export", "old.scene.json", "--png", "x.png"],
        ["figure", "export", "f.vectorcraft", "--artboard", "Workbench"],
    ]
    for argv in rejected:
        with contextlib.redirect_stderr(io.StringIO()):
            try:
                ap.parse_args(argv)
            except SystemExit as e:
                assert e.code == 2, (argv, e.code)
            else:
                raise AssertionError("该被拒绝的命令通过了：%r" % (argv,))


def test_removed_flag_notices():
    """spec §9：旧 render 上已经去掉的参数仍报同一句「已经去掉了：…」并以 2 退出。"""
    for extra in (["--keep-lanes", "1-3"], ["--svg"], ["--no-editor"],
                  ["--debug", "d.png"], ["--record", "r.json"], ["--splice-gap-cm", "0.2"]):
        rc, _out, err = _run(["pipeline", "/nonexistent/x.jpg", "--out", "/tmp/x.vectorcraft",
                              "--gel-size", "/nonexistent/g.json"] + extra)
        assert rc == 2, (extra, rc)
        assert "已经去掉了" in err and extra[0] in err, (extra, err)
        assert err.startswith("[!] ") and "\n" not in err.rstrip("\n"), (extra, err)


# ---------------------------------------------------------------- dispatch

def test_export_import_dispatch():
    """顶层 export / import 把参数原样交给 workflow 处理函数（不连 app、不做校验）。"""
    from epcraft.cli import stages as stage_cli
    seen = {}
    orig_export, orig_import = stage_cli.cmd_export, stage_cli.cmd_import
    stage_cli.cmd_export = lambda a: (seen.update(export=vars(a)) or 0)
    stage_cli.cmd_import = lambda a: (seen.update(import_=vars(a)) or 0)
    try:
        rc, _o, err = _run(["export", "f.vectorcraft", "--canvas", "all", "--format", "json",
                            "--out", "x.json", "--dpi", "150", "--port", "7802"])
        assert rc == 0, err
        assert seen["export"]["doc"] == "f.vectorcraft"
        assert seen["export"]["canvas_name"] == "all" and seen["export"]["format"] == "json"
        assert seen["export"]["out"] == "x.json" and seen["export"]["dpi"] == 150
        assert seen["export"]["port"] == 7802

        rc, _o, err = _run(["import", "f.vectorcraft", "--canvas", "lanes",
                            "--input", "lane.json", "--port", "7803"])
        assert rc == 0, err
        assert seen["import_"]["doc"] == "f.vectorcraft"
        assert seen["import_"]["canvas_name"] == "lanes"
        assert seen["import_"]["input"] == "lane.json" and seen["import_"]["port"] == 7803
    finally:
        stage_cli.cmd_export, stage_cli.cmd_import = orig_export, orig_import

    # import 必须点名画板与输入文件（argparse 用法错误，退出 2）
    for argv, flag in ((["import", "f.vectorcraft", "--canvas", "crop"], "--input"),
                       (["import", "f.vectorcraft", "--input", "d.json"], "--canvas")):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            try:
                gel_photo.main(argv, canvas=True)
            except SystemExit as e:
                assert e.code == 2, (argv, e.code)
            else:
                raise AssertionError("%r 缺参数却通过了" % (argv,))
        assert flag in err.getvalue(), (argv, err.getvalue())


def test_lane_target_dispatch():
    """lanes snap-anchors / add-target 把参数原样转交给 stage 处理函数（不连 app、不做校验）。"""
    from epcraft.cli import stages as stage_cli
    seen = {}
    orig = stage_cli.cmd_snap_anchors, stage_cli.cmd_add_target
    stage_cli.cmd_snap_anchors = lambda a: (seen.update(snap=vars(a)) or 0)
    stage_cli.cmd_add_target = lambda a: (seen.update(add=vars(a)) or 0)
    try:
        rc, _o, err = _run(["lanes", "snap-anchors", "f.vectorcraft", "--targets", "2",
                            "--target-heights-cm", "1.2,3.0,4.8", "--port", "7802"])
        assert rc == 0, err
        assert seen["snap"]["doc"] == "f.vectorcraft"
        assert seen["snap"]["targets"] == "2"
        assert seen["snap"]["target_heights_cm"] == "1.2,3.0,4.8"
        assert seen["snap"]["port"] == 7802

        rc, _o, err = _run(["lanes", "add-target", "f.vectorcraft",
                            "--y", "1.85", "--y", "3.40", "--port", "7803"])
        assert rc == 0, err
        assert seen["add"]["doc"] == "f.vectorcraft"
        assert seen["add"]["y"] == ["1.85", "3.40"] and seen["add"]["port"] == 7803
    finally:
        stage_cli.cmd_snap_anchors, stage_cli.cmd_add_target = orig


def test_error_boundary():
    for exc in (RuntimeError("boom"), OSError("no such file"), ValueError("bad value")):
        def boom(_a, exc=exc):
            raise exc
        with _patched(gel_photo, "cmd_doctor", boom):
            rc, out, err = _run(["doctor"])
        assert rc == 2, (exc, rc)
        assert out == "" and err.startswith("[!] ") and "\n" not in err.rstrip("\n"), (exc, out, err)
        assert str(exc) in err


# ---------------------------------------------------------------- launch

def test_launch():
    fake = _FakeClient()
    inspected = []
    fake.call = inspected.append
    calls = {}

    def connect(port, path=None, launch=True, require_new=False):
        calls.update(port=port, path=path, launch=launch, require_new=require_new)
        return fake, True

    with _patched(vc_control, "connect", connect), \
            _patched(canvas_cli, "_ensure_open", lambda client, path: 0):
        rc, out, err = _run(["launch", "--port", "7801"])
        assert rc == 0 and calls == {"port": 7801, "path": None, "launch": True,
                                     "require_new": False}, (rc, calls, err)
        assert "7801" in out
        assert inspected == ["ui.inspect"]

        # --new --port 7810 → require_new=True；端口被占（connect 抛 VCError）→ 退出 2 单行 [!]
        rc, out, err = _run(["launch", "--new", "--port", "7810"])
        assert rc == 0 and calls == {"port": 7810, "path": None, "launch": True,
                                     "require_new": True}, (rc, calls, err)

        def busy(port, path=None, launch=True, require_new=False):
            calls.update(port=port, path=path, launch=launch, require_new=require_new)
            raise vc_control.VCError("端口 %d 上已有 VectorCraft 控制口在监听；--new 需要未使用的端口" % port)

        with _patched(vc_control, "connect", busy):
            rc, out, err = _run(["launch", "--new", "--port", "7810"])
        assert rc == 2 and out == "" and calls["require_new"] is True, (rc, out, err)
        assert err.startswith("[!] ") and "\n" not in err.rstrip("\n"), err
        assert "7810" in err and "--new" in err and "按显式端口启动独立实例" not in err, err

        with tempfile.TemporaryDirectory() as td:
            doc = os.path.join(td, "fig.vectorcraft")
            open(doc, "wb").close()
            rc, out, err = _run(["launch", doc])
            assert rc == 0, err
            assert calls["path"] == os.path.abspath(doc), calls
            assert os.path.abspath(doc) in out

            # 文档不存在：先失败，绝不启动 app（connect 不被调用，path 还停在上一份文档）
            rc, _o, err = _run(["launch", os.path.join(td, "missing.vectorcraft")])
            assert rc == 2 and "missing.vectorcraft" in err, err
            assert calls["path"] == os.path.abspath(doc), "缺文档时不应调用 connect"


# ---------------------------------------------------------------- densitometry chain (1/5: measure)

def test_densitometry_cli():
    """`densitometry measure` end to end on a synthetic report: the printed table, the written
    dens.json, both aliases, and every refusal path (stale report, --out onto an input, missing
    output dir, bad --lanes) as one `[!] …` stderr line with exit 2."""
    from ..densitometry import test_densitometry

    with tempfile.TemporaryDirectory() as td:
        rep = test_densitometry._synthetic_report([
            {"label": "M", "marker": True, "bands": [(1.0, 20.0, 0.03)]},
            {"label": "S1", "bands": [(3.0, 30.0, 0.03), (4.0, 25.0, 0.05)]},
            {"label": None, "bands": []},
        ])
        report = os.path.join(td, "fig.mw.json")
        test_densitometry.densitometry.write_json(rep, report)
        out = os.path.join(td, "fig.dens.json")

        rc, stdout, stderr = _run(["densitometry", "measure", report])
        assert rc == 0, stderr
        assert stderr == "", "成功路径不该写 stderr：%r" % (stderr,)
        lines = stdout.strip().splitlines()
        assert lines[0].startswith("[i] 报告 ") and "2 条泳道" in lines[0], lines[0]
        assert lines[1] == "泳道 2 S1：2 带，面积 5.3 gray·cm", lines[1]
        assert lines[2] == "泳道 3：0 带，面积 0.0 gray·cm", lines[2]
        assert lines[-1] == "[i] 写出 %s" % out, lines[-1]
        assert os.path.isfile(out), out
        dens = test_densitometry.densitometry.load_json(out, "ep-craft-densitometry")
        assert dens["source"]["report"] == report, dens["source"]
        assert [ln["lane"] for ln in dens["lanes"]] == [2, 3], dens["lanes"]
        assert dens["params"]["lanes"] == "all sample lanes, trimmed and marker excluded", dens["params"]["lanes"]

        # 别名 dens + 两个 include 旗标 + --lanes 覆盖默认选择
        rc, stdout, stderr = _run(["dens", "measure", report, "--include-marker"])
        assert rc == 0 and stderr == "", stderr
        assert "3 条泳道" in stdout and "泳道 1 M：1 带" in stdout, stdout
        rc, stdout, stderr = _run(["dens", "measure", report, "--lanes", "1"])
        assert rc == 0 and stderr == "", stderr
        assert "泳道 1 M：1 带，面积 1.5 gray·cm" in stdout, stdout

        # .vectorcraft 参数解析到它的 <stem>.mw.json；报告比文档旧 → 先 sync
        doc = os.path.join(td, "fig.vectorcraft")
        with open(doc, "w", encoding="utf-8") as f:
            f.write("document")
        os.utime(report, (2000, 2000))
        os.utime(doc, (3000, 3000))
        rc, _o, err = _run(["dens", "measure", doc])
        assert rc == 2 and "先 sync" in err and err.startswith("[!] "), err
        assert "\n" not in err.rstrip("\n"), err

        # 报告不存在 / 不是报告 v2 都是同一行错误
        rc, _o, err = _run(["dens", "measure", os.path.join(td, "nope.mw.json")])
        assert rc == 2 and err.startswith("[!] ") and "nope.mw.json" in err, err
        broken = os.path.join(td, "broken.mw.json")
        with open(broken, "w", encoding="utf-8") as f:
            f.write("{}")
        rc, _o, err = _run(["dens", "measure", broken])
        assert rc == 2 and "v2" in err, err

        # --out 指向命令读的文件 → 拒绝；目录不存在 / 目录目标 → 拒绝；--lanes 越界 → 拒绝
        rc, _o, err = _run(["dens", "measure", report, "--out", report])
        assert rc == 2 and "--out" in err and "输入文件" in err, err
        rc, _o, err = _run(["dens", "measure", report, "--out", os.path.join(td, "no", "x.json")])
        assert rc == 2 and "输出目录" in err, err
        rc, _o, err = _run(["dens", "measure", report, "--lanes", "9"])
        assert rc == 2 and "--lanes" in err, err
        rc, _o, err = _run(["dens", "measure", report, "--out", td])
        assert rc == 2 and "目录" in err, err

        # 文档参数（报告已更新）：默认输出仍是 <report stem>.dens.json，不是 <doc stem>.dens.json；
        # 文档本身也是本命令读的东西，--out 指向它同样被拒
        os.utime(report, (4000, 4000))
        rc, stdout, stderr = _run(["dens", "measure", doc])
        assert rc == 0 and stderr == "", stderr
        assert stdout.strip().splitlines()[-1] == "[i] 写出 %s" % out, stdout
        rc, _o, err = _run(["dens", "measure", doc, "--out", doc])
        assert rc == 2 and "--out" in err and "输入文件" in err, err


# ---------------------------------------------------------------- densitometry chain (2/5: curve)

def test_densitometry_curve_cli():
    """`densitometry curve` end to end: the parser (defaults, repeatable --drop), the printed §5
    table, the curve.json written to the default `fig.curve.json` (chain suffix swapped, ruling
    R12), both aliases, and every refusal path as one `[!] …` stderr line with exit 2."""
    from ..densitometry import test_densitometry

    ap = gel_photo.build_parser(canvas=True)
    a = ap.parse_args(["dens", "curve", "--dens", "fig.dens.json", "--std", "2=20"])
    assert a.cmd == "dens" and a.action == "curve" and a.func.__name__ == "cmd_curve"
    assert not hasattr(a, "baseline"), "--baseline 已移除（ep-30o：只有 flank 基线）"
    assert a.fit == "linear" and a.unit == "ug" and a.out is None
    assert a.drop == [], "不给 --drop 时 drop 应是空列表（不是 None）"
    a = ap.parse_args(["densitometry", "curve", "--dens", "d.json", "--std", "2=20",
                       "--drop", "4", "--drop", "5", "--fit", "power",
                       "--unit", "ng", "--out", "c.json"])
    assert a.drop == [4, 5], a.drop
    assert (a.fit, a.unit, a.out) == ("power", "ng", "c.json")

    with tempfile.TemporaryDirectory() as td:
        rep = test_densitometry._synthetic_report([
            {"label": "M", "marker": True, "bands": [(1.0, 20.0, 0.03)]},
            {"label": "S1", "bands": [(3.0, 30.0, 0.04)]},
            {"label": "S2", "bands": [(3.0, 60.0, 0.04), (4.5, 20.0, 0.04)]},
            {"label": "S3", "bands": [(3.0, 120.0, 0.04)]},
        ])
        report = os.path.join(td, "fig.mw.json")
        test_densitometry.densitometry.write_json(rep, report)
        rc, stdout, stderr = _run(["dens", "measure", report])
        assert rc == 0 and stderr == "", stderr
        dens = os.path.join(td, "fig.dens.json")
        out = os.path.join(td, "fig.curve.json")
        assert os.path.isfile(dens) and not os.path.exists(out)

        # 成功路径：表头 + 每个标准点一行 + 一行 [i]，默认输出 fig.curve.json（链后缀替换，R12）
        rc, stdout, stderr = _run(["dens", "curve", "--dens", dens, "--std", "2=24,3=48,4=96"])
        assert rc == 0, stderr
        assert stderr == "", "成功路径不该写 stderr：%r" % (stderr,)
        lines = stdout.strip().splitlines()
        # 方程按 §5 印 2 dp（去尾零），r² 固定 4 dp
        assert lines[0] == ("[标曲] 基线 flank，拟合 linear（ug）：mass = 0.07 + 7.98·area，"
                            "r² 1.0000，3 点"), lines[0]
        assert lines[1] == "  96 ug   面积 12（n=1）  残差 0.0%", lines[1]
        assert lines[2] == "  48 ug   面积  6（n=1）  残差 0.0%", lines[2]
        assert lines[3] == "  24 ug   面积  3（n=1）  残差 0.0%", lines[3]
        assert lines[4] == "[i] 写出 %s" % out, lines[4]
        assert len(lines) == 5, lines
        assert os.path.isfile(out), out
        curve = test_densitometry.densitometry.load_json(out, "ep-craft-densitometry-curve")
        assert curve["version"] == 1 and curve["kind"] == "ep-craft-densitometry-curve"
        assert curve["unit"] == "ug" and curve["baseline"] == "flank" and curve["fit"] == "linear"
        assert curve["source"] == {"dens": dens, "std": "2=24,3=48,4=96", "drop": []}, curve["source"]
        assert [p["mass"] for p in curve["points"]] == [24.0, 48.0, 96.0]
        assert [p["lanes"] for p in curve["points"]] == [[2], [3], [4]], curve["points"]
        assert curve["fit_params"]["n"] == 3 and curve["notes"] == [], curve
        # 同一个 dens 再跑一次：字节一致（没有时间戳、没有随机内容）
        rc, _o, _e = _run(["densitometry", "curve", "--dens", dens, "--std", "2=24,3=48,4=96",
                           "--out", os.path.join(td, "again.curve.json")])
        assert rc == 0, _e
        with open(out, "rb") as f1, open(os.path.join(td, "again.curve.json"), "rb") as f2:
            assert f1.read() == f2.read(), "两次 curve 的 JSON 不一致"

        # 默认输出名（R12）：fig.dens.json → fig.curve.json；不是 .dens.json 的退回落扩展名
        from epcraft.cli import densitometry as densitometry_cli
        calls = ((os.path.join(td, "fig.dens.json"), os.path.join(td, "fig.curve.json")),
                 (os.path.join(td, "FIG.DENS.JSON"), os.path.join(td, "FIG.curve.json")),
                 (os.path.join(td, "mydens.json"), os.path.join(td, "mydens.curve.json")),
                 (os.path.join(td, "mydens"), os.path.join(td, "mydens.curve.json")))
        for typed, want in calls:
            got = densitometry_cli._curve_out_path(typed, None)
            assert got == os.path.abspath(want), (typed, got, want)
        # 相对路径按输入所在目录（= 当前目录）落在旁边，显式 --out 照用（abspath）
        assert densitometry_cli._curve_out_path("fig.dens.json", None) == \
            os.path.abspath("fig.curve.json")
        # 端到端：非 .dens.json 的 dens 走退落名，文件真的落在那儿
        flat = os.path.join(td, "mydens.json")
        with open(dens, encoding="utf-8") as src, open(flat, "w", encoding="utf-8") as dst:
            dst.write(src.read())
        rc, stdout, stderr = _run(["dens", "curve", "--dens", flat, "--std", "2=24,3=48,4=96"])
        assert rc == 0 and stderr == "", stderr
        fallback = os.path.join(td, "mydens.curve.json")
        assert stdout.strip().splitlines()[-1] == "[i] 写出 %s" % fallback, stdout
        assert os.path.isfile(fallback) and not os.path.exists(
            os.path.join(td, "mydens.dens.curve.json")), "退落名不该保留 .dens"

        # 顶部标准点误标了质量 → 递减，标准点不单调（提示里带 plot-bands）
        rc, _o, err = _run(["dens", "curve", "--dens", dens, "--std", "2=96,3=48,4=24"])
        assert rc == 2 and err.startswith("[!] ") and "标准点不单调" in err, err
        assert "plot-bands" in err and "\n" not in err.rstrip("\n"), err

        # :1 选最高带、:* 取整条泳道；S2 是两带泳道
        rc, stdout, stderr = _run(["dens", "curve", "--dens", dens, "--std", "2:1=24,3:1=48,4:1=96"])
        assert rc == 0 and stderr == "", stderr
        assert stdout.strip().splitlines()[0] == lines[0], stdout
        rc, stdout, stderr = _run(["dens", "curve", "--dens", dens, "--std", "2:*=20,3:*=40,4:*=80",
                                   "--out", os.path.join(td, "whole.curve.json")])
        assert rc == 0 and stderr == "", stderr
        whole = test_densitometry.densitometry.load_json(os.path.join(td, "whole.curve.json"),
                                                            "ep-craft-densitometry-curve")
        assert abs(whole["points"][1]["volume"] - 8.0) < 0.01, whole["points"][1]

        # --fit power / --unit ng 都进曲线，power 用 mass = scale·area^exponent
        rc, stdout, stderr = _run(["dens", "curve", "--dens", dens, "--std", "2=24,3=48,4=96",
                                   "--fit", "power", "--unit", "ng", "--out", os.path.join(td, "p.json")])
        assert rc == 0 and stderr == "", stderr
        assert stdout.splitlines()[0].startswith("[标曲] 基线 flank，拟合 power（ng）：mass = "), stdout
        assert stdout.splitlines()[0].endswith("·area^1，r² 1.0000，3 点"), stdout   # 2 dp 方程
        power = test_densitometry.densitometry.load_json(os.path.join(td, "p.json"),
                                                             "ep-craft-densitometry-curve")
        assert power["fit_params"]["space"] == "nls" and power["unit"] == "ng", power

        rc, stdout, stderr = _run(["dens", "curve", "--dens", dens, "--std", "2=24,3=48,4=96",
                                   "--fit", "log-log", "--unit", "ng", "--out", os.path.join(td, "ll.json")])
        assert rc == 0 and stderr == "", stderr
        assert stdout.splitlines()[0].startswith("[标曲] 基线 flank，拟合 log-log（ng）：mass = "), stdout
        loglog = test_densitometry.densitometry.load_json(os.path.join(td, "ll.json"),
                                                          "ep-craft-densitometry-curve")
        assert loglog["fit"] == "log-log" and loglog["fit_params"]["space"] == "log10", loglog

        # --drop：点保留但弃用，表里写（已弃用），没有残差；2 点时会给出成点数提示
        rc, stdout, stderr = _run(["dens", "curve", "--dens", dens, "--std", "2=24,3=48,4=96",
                                   "--drop", "4", "--out", os.path.join(td, "d.json")])
        assert rc == 0 and stderr == "", stderr
        dlines = stdout.strip().splitlines()
        assert dlines[0].endswith("2 点"), dlines[0]      # 3 个标准点里弃用了 1 个
        assert dlines[1] == "  96 ug   面积 12（n=1）  （已弃用）", dlines[1]
        assert dlines[-2] == "  注：只有 2 个标准点，r² 不足以说明形状", dlines
        assert dlines[-1].startswith("[i] 写出 "), dlines[-1]
        dropped = test_densitometry.densitometry.load_json(os.path.join(td, "d.json"),
                                                               "ep-craft-densitometry-curve")
        assert dropped["source"]["drop"] == [4] and dropped["points"][-1]["used"] is False
        assert dropped["fit_params"]["n"] == 2

        # 各种拒绝：marker 泳道、不在 dens 里、带序号越界、弃用全部、--out 指向输入 / 目录 / 缺目录
        marker_dens = os.path.join(td, "all.dens.json")     # 含 marker 泳道的那份 dens
        rc, _o, _e = _run(["dens", "measure", report, "--include-marker", "--out", marker_dens])
        assert rc == 0, _e
        rc, _o, err = _run(["dens", "curve", "--dens", marker_dens, "--std", "1=20,2=24,3=48"])
        assert rc == 2 and err.startswith("[!] ") and "marker 泳道" in err, err
        assert "\n" not in err.rstrip("\n"), err
        rc, _o, err = _run(["dens", "curve", "--dens", dens, "--std", "2=24,9=48"])
        assert rc == 2 and "不在 dens 里" in err, err
        rc, _o, err = _run(["dens", "curve", "--dens", dens, "--std", "2=24,3:3=48"])
        assert rc == 2 and "只有 2 个带" in err, err
        rc, _o, err = _run(["dens", "curve", "--dens", dens, "--std", "2=24,3=48,4=96",
                            "--drop", "2", "--drop", "3", "--drop", "4"])
        assert rc == 2 and "所有标准点" in err, err
        rc, _o, err = _run(["dens", "curve", "--dens", dens, "--std", "2=24,3=48", "--drop", "9"])
        assert rc == 2 and "不在 --std 里" in err, err
        # --baseline 已移除（ep-30o）：argparse 直接拒绝；--fit 的非法取值仍由 choices 挡掉
        for argv, flag in ((("--baseline", "global"), "--baseline"),
                           (("--baseline", "local"), "--baseline"), (("--fit", "cubic"), "--fit")):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                try:
                    ap.parse_args(["dens", "curve", "--dens", "d.json", "--std", "2=24"] + list(argv))
                except SystemExit as e:
                    assert e.code == 2, (argv, e.code)
                else:
                    raise AssertionError("%r 该被 argparse 拒绝" % (argv,))
            assert flag in err.getvalue(), (argv, err.getvalue())
        rc, _o, err = _run(["dens", "curve", "--dens", dens, "--std", "2=24,3=48,4=96",
                            "--out", dens])
        assert rc == 2 and "--out" in err and "输入文件" in err, err
        rc, _o, err = _run(["dens", "curve", "--dens", dens, "--std", "2=24,3=48,4=96",
                            "--out", os.path.join(td, "no", "x.json")])
        assert rc == 2 and "输出目录" in err, err
        rc, _o, err = _run(["dens", "curve", "--dens", dens, "--std", "2=24,3=48,4=96",
                            "--out", td])
        assert rc == 2 and "目录" in err, err
        # dens 不存在 / --std 为空：同一行错误
        rc, _o, err = _run(["dens", "curve", "--dens", os.path.join(td, "nope.dens.json"),
                            "--std", "2=24"])
        assert rc == 2 and err.startswith("[!] ") and "nope.dens.json" in err, err
        rc, _o, err = _run(["dens", "curve", "--dens", dens, "--std", " "])
        assert rc == 2 and "--std" in err and "空" in err, err


# ---------------------------------------------------------------- executable

def test_public_entry():
    """入口 = python3 -m epcraft（包可导入）与安装后的 console script。"""
    import importlib.util
    from epcraft import package_root
    from epcraft import cli as package_cli
    repo = Path(__file__).resolve().parent.parent.parent
    source = package_root().parent == repo / "src"
    assert callable(package_cli.main), package_cli.main
    assert importlib.util.find_spec("epcraft.__main__") is not None, "缺少 python -m epcraft 的 __main__"

    # 模块入口真的能跑（签出时用 repo/src，安装后用当前解释器里的包）
    env = dict(os.environ)
    if source:
        src = str(repo / "src")
        env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    r = subprocess.run([sys.executable, "-m", "epcraft", "--help"],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    for name in ("launch", "pipeline", "canvas", "crop", "lanes", "transform",
                 "export", "import", "doctor", "selftest"):
        assert name in r.stdout, (name, r.stdout, r.stderr)

    # 安装形态：发行版的 console script 指向 epcraft.cli:main（签出未安装时跳过）
    from importlib.metadata import entry_points
    eps = entry_points()
    selected = [ep for ep in (eps.select(group="console_scripts", name="epcraft")
                              if hasattr(eps, "select") else eps.get("console_scripts", []))
                if ep.name == "epcraft"]
    if not source:
        assert any(ep.value == "epcraft.cli:main" for ep in selected), selected

    help_text = gel_photo.build_parser(canvas=True).format_help()
    for name in ("launch", "pipeline", "canvas", "crop", "lanes", "transform",
                 "export", "import", "doctor", "selftest"):
        assert name in help_text, (name, help_text)


# ---------------------------------------------------------------- 检峰边距（spec peak-detection-margins）

def test_peak_margin_flags_and_config():
    """--top-margin / --bottom-margin：只挂在两个检带命令与 pipeline 上，解析成 float、缺省 None；
    config.peak_margins 的优先级（命令行 > ep-meta > 模块常量）与合法性（有限、非负，0 合法）。"""
    from epcraft.gel import profiles
    from epcraft.workflow import config as wconfig

    ap = gel_photo.build_parser(canvas=True)
    for argv in (["pipeline", "x.jpg"],
                 ["transform", "marker-band-detect", "f.vectorcraft"],
                 ["transform", "sample-band-detect", "f.vectorcraft"],
                 ["canvas", "transform-to-figure", "f.vectorcraft"],
                 ["canvas", "transform-to-profile", "f.vectorcraft"]):
        ns = ap.parse_args(list(argv))
        assert ns.top_margin is None and ns.bottom_margin is None, argv
        ns = ap.parse_args(list(argv) + ["--top-margin", "0.2", "--bottom-margin", "0.08"])
        assert (ns.top_margin, ns.bottom_margin) == (0.2, 0.08), argv
        # 0 必须解析成 0.0（而不是被当成缺省）
        ns = ap.parse_args(list(argv) + ["--top-margin", "0", "--bottom-margin", "0"])
        assert (ns.top_margin, ns.bottom_margin) == (0.0, 0.0), argv

    empty = types.SimpleNamespace()
    dbg = (profiles.PEAK_TOP_MARGIN_CM, profiles.PEAK_BOTTOM_MARGIN_CM)
    assert wconfig.peak_margins(None, {}) == dbg
    assert wconfig.peak_margins(empty, {}) == dbg
    saved = {"peak_margins": {"top_cm": 0.2, "bottom_cm": 0.07}}
    assert wconfig.peak_margins(empty, saved) == (0.2, 0.07)
    # 显式旗标优先；只给一侧时另一侧仍读 ep-meta
    assert wconfig.peak_margins(types.SimpleNamespace(top_margin=0.3), saved) == (0.3, 0.07)
    assert wconfig.peak_margins(types.SimpleNamespace(bottom_margin=0.01), saved) == (0.2, 0.01)
    # 只有一侧的 ep-meta → 另一侧回退常量
    assert wconfig.peak_margins(None, {"peak_margins": {"top_cm": 0.11}}) == (
        0.11, profiles.PEAK_BOTTOM_MARGIN_CM)
    # 显式 0 覆盖 ep-meta（不是「假值」）
    assert wconfig.peak_margins(types.SimpleNamespace(top_margin=0.0), saved) == (0.0, 0.07)

    assert wconfig.peak_margins_explicit(types.SimpleNamespace()) is False
    assert wconfig.peak_margins_explicit(types.SimpleNamespace(top_margin=0.0)) is True
    assert wconfig.peak_margins_explicit(types.SimpleNamespace(bottom_margin=0.0)) is True
    # 原样存 float、不四舍五入：贴底带（如 10 kD 距底 0.085 cm）上 4 位小数足以改变「在不在窗口里」
    assert wconfig.peak_margins_record(0.123456, 0.0) == {"top_cm": 0.123456, "bottom_cm": 0.0}
    assert wconfig.peak_margins_record(0.0854321, 0.06) == {"top_cm": 0.0854321, "bottom_cm": 0.06}

    for bad in (-0.1, -1e-9, float("nan"), float("inf"), float("-inf")):
        for where, call in (
                ("flag", lambda: wconfig.check_peak_margin(bad, "--top-margin")),
                ("meta", lambda: wconfig.peak_margins(
                    None, {"peak_margins": {"top_cm": bad, "bottom_cm": 0.05}}))):
            try:
                call()
            except ValueError:
                pass
            else:
                raise AssertionError("%s 的边距 %r 没被拒绝" % (where, bad))
    # 非数字 / 字符串也拒绝
    for bad in ("x", None, object()):
        try:
            wconfig.check_peak_margin(bad, "--bottom-margin")
        except ValueError:
            pass
        else:
            raise AssertionError("边距 %r 没被拒绝" % (bad,))


# ---------------------------------------------------------------- ROI interval flags (ep-3jv)

def test_roi_interval_flags_and_mode():
    """`--mw-range` / `--y-range` / `--rf-range` (mutually exclusive) + `--mode` + `--no-roi`.

    The parser must accept each flag on measure / curve / quantify / plot-bands; a single
    argparse group refuses two of them at once (exit 2, argparse error); `--mode` is limited
    to auto/roi/peaks/band; `--no-roi` exists only on plot-bands and is in the same group as
    the range flags; defaults are None / auto / False.
    """
    ap = gel_photo.build_parser(canvas=True)

    def parse(argv):
        return ap.parse_args(list(argv))

    def rejected(argv, needle):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            try:
                parse(argv)
            except SystemExit as exc:
                assert exc.code == 2, (argv, exc.code)
            else:
                raise AssertionError("%r 应该被 argparse 拒绝" % (argv,))
        assert needle in err.getvalue(), (argv, err.getvalue()[-200:])

    # defaults: no range, mode auto, no_roi False
    ns = parse(["dens", "measure", "r.mw.json"])
    assert (ns.mw_range, ns.y_range, ns.rf_range) == (None, None, None)
    ns = parse(["dens", "curve", "--dens", "d.dens.json", "--std", "2=1"])
    assert (ns.mw_range, ns.y_range, ns.rf_range, ns.mode) == (None, None, None, "auto")
    ns = parse(["dens", "quantify", "--dens", "d.dens.json", "--curve", "c.curve.json",
                "--sample", "A=2"])
    assert (ns.mw_range, ns.y_range, ns.rf_range, ns.mode) == (None, None, None, "auto")
    ns = parse(["dens", "plot-bands", "--dens", "d.dens.json"])
    assert (ns.mw_range, ns.y_range, ns.rf_range, ns.no_roi) == (None, None, None, False)

    # each flag accepted verbatim on every command that takes the group
    for argv, flag in (
            (["dens", "measure", "r.mw.json"], "--mw-range"),
            (["dens", "curve", "--dens", "d.json", "--std", "2=1"], "--mw-range"),
            (["dens", "quantify", "--dens", "d.json", "--curve", "c.json", "--sample", "A=2"], "--mw-range"),
            (["dens", "plot-bands", "--dens", "d.json"], "--mw-range")):
        ns = parse(argv + [flag, "40:inf"])
        assert ns.mw_range == "40:inf", argv
        ns = parse(argv + ["--y-range", ":3.5"])
        assert ns.y_range == ":3.5", argv
        ns = parse(argv + ["--rf-range", "0.2:0.8"])
        assert ns.rf_range == "0.2:0.8", argv

    # --mode choices on curve / quantify
    for cmd in (["dens", "curve", "--dens", "d.json", "--std", "2=1"],
                ["dens", "quantify", "--dens", "d.json", "--curve", "c.json", "--sample", "A=2"]):
        for mode in ("auto", "roi", "peaks", "band"):
            assert parse(cmd + ["--mode", mode]).mode == mode, (cmd, mode)
        rejected(cmd + ["--mode", "bogus"], "--mode")

    # mutual exclusion: any two of the three flags are refused by argparse
    for cmd in (["dens", "measure", "r.json"],
                ["dens", "curve", "--dens", "d.json", "--std", "2=1"],
                ["dens", "quantify", "--dens", "d.json", "--curve", "c.json", "--sample", "A=2"],
                ["dens", "plot-bands", "--dens", "d.json"]):
        rejected(cmd + ["--mw-range", "40:inf", "--y-range", ":3.5"], "not allowed with argument")
        rejected(cmd + ["--y-range", ":3.5", "--rf-range", "0.2:0.8"], "not allowed with argument")
        rejected(cmd + ["--mw-range", "40:inf", "--rf-range", "0.2:0.8"], "not allowed with argument")

    # --no-roi exists only on plot-bands and excludes the range flags
    assert parse(["dens", "plot-bands", "--dens", "d.json", "--no-roi"]).no_roi is True
    rejected(["dens", "plot-bands", "--dens", "d.json", "--mw-range", "40:inf", "--no-roi"],
             "not allowed with argument")
    for cmd in (["dens", "measure", "r.json"],
                ["dens", "curve", "--dens", "d.json", "--std", "2=1"],
                ["dens", "quantify", "--dens", "d.json", "--curve", "c.json", "--sample", "A=2"]):
        assert not hasattr(parse(cmd), "no_roi"), "只有 plot-bands 有 --no-roi"

    # the error boundary: a bad range flag value (parse-time OK, parse_range-time Chinese error)
    # reaches the one-line `[!] …` handler with exit 2 on measure / curve / quantify
    from ..densitometry import test_densitometry
    with tempfile.TemporaryDirectory() as td:
        rep = test_densitometry._synthetic_report([
            {"label": "S1", "bands": [(3.0, 30.0, 0.03)]},
            {"label": "S2", "bands": [(3.0, 60.0, 0.03)]},
            {"label": "Sample", "bands": [(3.0, 45.0, 0.03)]},
        ])
        report = os.path.join(td, "fig.mw.json")
        test_densitometry.densitometry.write_json(rep, report)
        rc, _o, err = _run(["dens", "measure", report, "--mw-range", "0:inf"])
        assert rc == 2 and err.startswith("[!] ") and "两端都开放" in err, (rc, err)
        assert "\n" not in err.rstrip("\n"), err
        dens = os.path.join(td, "fig.dens.json")
        rc, _o, err = _run(["dens", "measure", report])
        assert rc == 0 and os.path.isfile(dens), err
        curve = os.path.join(td, "fig.curve.json")
        # the dens has no calibration points (synthetic report v2 without one) -> --mw-range
        # refused with the no-marker message (--y-range / --rf-range suggested)
        rc, _o, err = _run(["dens", "measure", report, "--mw-range", "40:inf",
                            "--out", os.path.join(td, "r.dens.json")])
        assert rc == 2 and "marker" in err, (rc, err)
        # --y-range works without calibration: build a dens with the y range, curve + quantify
        rc, out, err = _run(["dens", "measure", report, "--y-range", ":4.0",
                             "--out", os.path.join(td, "y.dens.json")])
        assert rc == 0 and err == "", (out, err)
        y_dens = os.path.join(td, "y.dens.json")
        rc, out, err = _run(["dens", "curve", "--dens", y_dens, "--std", "1=1.0",
                             "--out", curve])
        assert rc == 2 and "至少需要 2 个标准点" in err, (rc, err)
        # a bad --mode value is refused by argparse (SystemExit 2 with a usage message)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            try:
                gel_photo.main(["dens", "curve", "--dens", y_dens, "--std", "1=1.0",
                                "--mode", "bogus"])
            except SystemExit as exc:
                assert exc.code == 2, exc.code
            else:
                raise AssertionError("--mode bogus 应该被 argparse 拒绝")
        assert "--mode" in err.getvalue(), err.getvalue()[-200:]
        # --mode roi without any region (the plain dens has no dens.roi) reaches the library's
        # one-line error (exit 2); the same call against the ROI dens is accepted
        rc, _o, err = _run(["dens", "curve", "--dens", dens, "--std", "1=1.0,2=2.0",
                            "--mode", "roi"])
        assert rc == 2 and err.startswith("[!] ") and "需要区间" in err, (rc, err)
        rc, out, err = _run(["dens", "curve", "--dens", y_dens, "--std", "1=1.0,2=2.0",
                             "--mode", "roi", "--out", curve])
        assert rc == 0 and err == "", (rc, out, err)
        # the curve with the ROI region is accepted by quantify (region inherited)
        rc, out, err = _run(["dens", "quantify", "--dens", y_dens, "--curve", curve,
                             "--sample", "S=3", "--mode", "roi",
                             "--out", os.path.join(td, "q.json")])
        assert rc == 0 and err == "", (rc, out, err)
        q = test_densitometry.densitometry.load_json(os.path.join(td, "q.json"),
                                                     test_densitometry.densitometry.QUANT_KIND)
        assert q["region"]["mode"] == "roi" and q["samples"][0]["members"][0]["band"] == "roi"


# ---------------------------------------------------------------- 入口

def run():
    tests = [test_parser_hierarchy, test_removed_commands, test_removed_flag_notices,
             test_export_import_dispatch, test_error_boundary, test_launch,
             test_densitometry_cli, test_densitometry_curve_cli,
             test_peak_margin_flags_and_config, test_roi_interval_flags_and_mode,
             test_public_entry]
    for t in tests:
        t()
    print("test_cli %d/%d 通过" % (len(tests), len(tests)))
    return len(tests)


if __name__ == "__main__":
    run()
