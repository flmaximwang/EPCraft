#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""doctor：环境自检。"""
import os
import sys

from ..gfx.magick import MAGICK, _run
from ..gfx.text_layout import pick_font
from ..vc import control as vc_control


def cmd_doctor(args):
    """环境自检：能跑就一行行打出来，缺什么直接说怎么补。"""
    import platform
    import shutil
    bad = 0
    print("python : %s (%s)" % (sys.executable, platform.python_version()))
    mg = shutil.which(MAGICK)
    if not mg:
        print("magick : 缺 —— ImageMagick 7 没装（macOS: brew install imagemagick / "
              "Windows: winget install ImageMagick.ImageMagick / Linux: apt install imagemagick）")
        bad += 1
    else:
        ver = _run([MAGICK, "-version"], False).strip().splitlines()[0]
        print("magick : %s\n         %s" % (mg, ver))
        if "ImageMagick 7" not in ver:
            print("         !! 本 skill 按 ImageMagick 7 的用法写的（-annotate/-rotate 行为），6.x 请自测")
    f = pick_font()
    print("字体   : %s" % (f or "没找到 —— 用 --font 指一个 .ttf/.ttc"))
    if not f:
        bad += 1
    ver = vc_control.app_version()
    if not ver:
        print("VectorCraft: 缺 —— %s 不存在；fig.png 由 VectorCraft 导出" % vc_control.APP)
        bad += 1
    else:
        print("VectorCraft: %s（%s）" % (vc_control.APP, ver))
        if not vc_control.version_ok(ver):
            print("         !! 本 skill 按 VectorCraft %s 实测（references/vectorcraft.md），"
                  "其它版本先按其 §6 复核" % "、".join(prefix + "x" for prefix in vc_control.SUPPORTED))
        port = vc_control.default_port()
        if vc_control.listening(port):
            try:
                vc_control.Client(port, timeout=2).call("ui.inspect")
            except vc_control.VCError as error:
                print("         控制口 %d：%s" % (port, error))
            else:
                print("         控制口 %d：在听，连接正常" % port)
        else:
            ports = vc_control.controlled_app_ports()
            if ports:
                print("         控制口 %d：没人听；检测到受控实例 %s（epcraft launch 会默认复用；要另开用 --new）"
                      % (port, "、".join(str(p) for p in ports)))
            elif vc_control.uncontrolled_app_running():
                print("         控制口 %d：没人听；检测到未带 --control 的 VectorCraft"
                      "（epcraft launch 会默认新开带控制口的实例，不影响原窗口）" % port)
            else:
                print("         控制口 %d：没人听（用 epcraft launch 启动）" % port)
    from .. import package_root
    skill = str(package_root())
    for rel in ("data/markers.json", "data/gel_size.json"):
        p = os.path.join(skill, rel)
        print("数据   : %s %s" % (rel, "存在" if os.path.isfile(p) else "缺 —— render 要用 --markers / --gel-size 显式指路径"))
    try:
        import matplotlib
    except ImportError:
        print("matplotlib: unavailable (optional) — install 'epcraft[plot]' for densitometry PNGs")
    else:
        print("matplotlib: %s (densitometry plots)" % matplotlib.__version__)
    print("selftest: 跑 `epcraft selftest`（或 `PYTHONPATH=src python3 -m epcraft selftest`）做离线冒烟检查；仓库回归测试跑 `PYTHONPATH=src python3 -m tests`")
    return 1 if bad else 0
