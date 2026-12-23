#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""canvas_cli.py —— 公开 `epcraft` 的 argparse 骨架（spec `docs/specs/five-canvas-quad-rectification.md` §3）。

本模块只注册命令树与参数；每个阶段的实现都在 `stages.py`，`epcraft pipeline` 复用同一批
处理函数，所以「一条命令跑到底」与「单阶段命令」走的是同一份代码。

    epcraft launch [DOC] [--port] [--new]
    epcraft pipeline TARGET [--out] [--mode] [--entry]
    epcraft canvas {init-canvas,img-to-crop,crop-to-lanes,lanes-to-transform,transform-to-figure,transform-to-profile}
    epcraft crop {detect,probe}
    epcraft lanes {lane-position,targets-watch,label-targets,snap-anchors,add-target,lane-label}
    epcraft transform {marker-band-detect,sample-band-detect}
    epcraft profile / epcraft figure      空组，为后续扩展留位置
    epcraft export DOC --canvas {crop,lanes,transform,profile,figure,all} [--format png|json]
    epcraft import DOC --canvas {crop,lanes} --input PATH

业务错误统一抛 RuntimeError / OSError / ValueError，由 `gel_photo.main` 打一行 `[!] …` 并返回 2。
"""
import argparse
import os

from ..gel import session as gel_session
from ..vc import control as vc_control


# ---------------------------------------------------------------- launch

def _ensure_open(client, path):
    """让 VectorCraft 打开并激活 path；返回文档下标（自检替换这个名字，实现见 gel_session.ensure_open）。"""
    return gel_session.ensure_open(client, path)


def cmd_launch(args):
    """连上控制口；没有就带 --control 启动 VectorCraft。给了 DOC 就打开/激活它。

    端口选择（spec `docs/specs/launch-multi-instance.md` §3）：
    - 已有受控实例在监听控制口（7797 或 `controlled_app_ports()` 发现的最小端口）→ 默认复用，不另开；
      两者都没有（含只有未受控窗口）→ 在 7797 默认新开，不关原窗口。
    - 显式 `--port P` 或环境变量 `EPCRAFT_PORT` / `VECTORCRAFT_CONTROL_PORT` → 目标端口 P：
      P 在监听就复用，没听就新开。
    - `--new`：没显式给 `--port` 时自动挑一个空闲端口拉起独立实例；给了 `--port P` 则在
      `port_lock(P)` 内校验 P 未被占用，已监听 → 报错（不再静默复用）。
    """
    path = os.path.abspath(args.doc) if args.doc else None
    if path and not os.path.exists(path):
        raise RuntimeError("找不到 %s" % path)
    fresh = bool(getattr(args, "new", False))
    port_explicit = bool(getattr(args, "port_explicit", False))
    reuse_ports = None
    require_new = False
    if fresh and not port_explicit:
        port = vc_control.pick_free_port()
        require_new = True
    elif fresh:
        port = int(args.port)
        require_new = True
    elif port_explicit:
        port = int(args.port)
    else:
        env = vc_control.env_port()
        if env is not None:
            port = env
        elif vc_control.listening(vc_control.DEFAULT_PORT):
            port = vc_control.DEFAULT_PORT
        else:
            ports = vc_control.controlled_app_ports()
            if ports:
                port = ports[0]
                reuse_ports = ports
            else:
                port = vc_control.DEFAULT_PORT
    client, launched = vc_control.connect(port, path=path, launch=True, require_new=require_new)
    if path:
        _ensure_open(client, path)
    else:
        client.call("ui.inspect")
    print("[i] VectorCraft 控制口 %d 已就绪（%s）%s" % (
        port, "本次启动" if launched else "复用已有实例",
        "，已打开 %s" % path if path else ""))
    if fresh or (not launched and reuse_ports):
        print("[i] 其他 agent 用同一实例：export EPCRAFT_PORT=%d（或每条命令加 --port %d）" % (port, port))
    if reuse_ports and len(reuse_ports) > 1:
        others = "、".join(str(p) for p in reuse_ports[1:])
        print("[i] 另检测到控制口 %s（用 --port <P> 指定已有实例，或用 epcraft launch --new 另开独立实例）" % others)
    elif reuse_ports:
        print("[i] 可用 --port <P> 指定其它控制口，或 `epcraft launch --new` 另开独立实例")
    return 0


# ---------------------------------------------------------------- 注册小工具

class _PortAction(argparse.Action):
    """记下 --port 是否为用户显式给出（--new 需要据此决定是否自动选端口）。"""

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        setattr(namespace, "port_explicit", True)


def _port(a):
    a.add_argument("--port", type=int, default=vc_control.default_port(), action=_PortAction,
                   help="VectorCraft 控制口（默认 $EPCRAFT_PORT，否则 %d）" % vc_control.DEFAULT_PORT)


def _doc_stage(stages, name, help_text, func, dpi=True):
    """一个过渡/阶段命令：位置参数 doc，加可选的 --dpi 与 --port。"""
    p = stages.add_parser(name, help=help_text)
    p.add_argument("doc", help="init-canvas 写出的 fig.vectorcraft")
    if dpi:
        p.add_argument("--dpi", type=int, help="覆盖 ep-meta 的 dpi")
    _port(p)
    p.set_defaults(func=func)
    return p


def _peak_margins(p):
    """检带、Figure、Profiles 与 pipeline 共用的检峰边距。"""
    p.add_argument("--top-margin", type=float, default=None, metavar="CM",
                   help="检峰时距泳道顶端的排除距离（cm；默认 0.15，缺省沿用 ep-meta.peak_margins）")
    p.add_argument("--bottom-margin", type=float, default=None, metavar="CM",
                   help="检峰时距泳道底端的排除距离（cm；默认 0.05，缺省沿用 ep-meta.peak_margins）")


# ---------------------------------------------------------------- 注册

def add_commands(sub, probe=None):
    """注册 spec §4 的顶层命令树。

    probe = `gel_photo._add_probe_parser`（由上层注入，避免 CLI 胶水层的循环依赖）。
    """
    from . import stages

    lp = sub.add_parser("launch", help="启动或连接 VectorCraft 控制口；可选打开一份文档"
                        "（已有控制口默认复用，指定不同 --port/--new 另开，无控制口默认新开）")
    lp.add_argument("doc", nargs="?", help="要打开的 fig.vectorcraft（省略则只启动/连接）")
    _port(lp)
    lp.add_argument("--new", action="store_true",
                    help="自动挑一个空闲端口，拉起独立的 VectorCraft 实例（未给 --port 时）；"
                         "给了 --port 且端口已在监听会报错")
    lp.set_defaults(func=cmd_launch)

    pn = sub.add_parser("pipeline", help="从 --entry 一路跑到终点（阶段名与 canvas/crop/lanes/transform 同名）")
    pn.add_argument("target", help="照片（init-canvas 入口）或 fig.vectorcraft（其后各入口）")
    pn.add_argument("--out", help="init-canvas 的 .vectorcraft 输出（默认照片同目录同 stem）")
    pn.add_argument("--mode", default="label", help="管线模式（当前只有 label）")
    pn.add_argument("--entry", default="init-canvas",
                    help="从哪个阶段开始（默认 init-canvas）")
    pn.add_argument("--image", help="--entry=img-to-crop 时的照片")
    pn.add_argument("--dpi", type=int, default=None, help="导出 dpi（缺省用 ep-meta.dpi，默认 300）")
    gel_session.add_detect_args(pn)
    pn.set_defaults(longest=None, cue=None, no_rotate=None)
    pn.add_argument("--markers", help="marker 配置或预设库 JSON")
    pn.add_argument("--preset", help="marker 预设编号或关键字")
    pn.add_argument("--no-marker", action="store_true",
                    help="无 marker 模式：不做分子量标定，跳过 marker-band-detect，所有泳道按样品道出剖面")
    pn.add_argument("--lanes", help="泳道名配置 JSON")
    pn.add_argument("--trim-lanes", help="不进 Figure 的泳道号，如 1,15")
    pn.add_argument("--profiles", choices=("stack", "strips"), default=None, help="Profiles 版式")
    pn.add_argument("--label-angle", type=float, default=None,
                    help="泳道名角度（逆时针度，默认 90 = 从下往上读）")
    pn.add_argument("--marker-label-angle", type=float, default=None,
                    help="marker 标签角度（逆时针度，默认 0）")
    pn.add_argument("--lane", type=int, dest="lane", metavar="N", help="marker 泳道号（marker-band-detect 用）")
    pn.add_argument("--reset-peaks", nargs="*", type=int, default=None, metavar="N",
                    help="sample-band-detect：清掉这些道的样品带 override（给空 = 全部）")
    pn.add_argument("--anchor-count", type=int, default=None, metavar="K",
                    help="crop-to-lanes / lane-position：目标行映射的锚点数（≥2，默认 3）")
    pn.add_argument("--rebuild-lane-anchors", action="store_true",
                    help="crop-to-lanes：按 --anchor-count 重建分隔线锚点（改 K 或旧工程启用目标行时必须给）")
    pn.add_argument("--target-heights-cm", default=None, metavar="Y1,…,YK",
                    help="lanes-to-transform：本次的目标行高度（cm，K 个，如 1.8840,3.5300,5.1760）")
    pn.add_argument("--background", default="white", help="PNG 导出背景（默认 white）")
    _peak_margins(pn)
    _port(pn)
    pn.set_defaults(func=stages.cmd_pipeline)

    cv = sub.add_parser("canvas", help="画板创建与画板间搬运")
    cvs = cv.add_subparsers(dest="action", required=True)
    p = cvs.add_parser("init-canvas", help="离线建一份含五块空画板的新文档（不启动 app）")
    p.add_argument("doc", help="要新建的 fig.vectorcraft（已存在则拒绝）")
    p.add_argument("--dpi", type=int, default=300, help="导出 dpi（默认 300）")
    p.set_defaults(func=stages.cmd_init_canvas)
    p = cvs.add_parser("img-to-crop", help="把照片放到 Crop 画板（要求该文档已在标签页打开）")
    p.add_argument("image", help="凝胶照片")
    p.add_argument("--doc", required=True, help="init-canvas 写出的 fig.vectorcraft")
    p.add_argument("--dpi", type=int, help="覆盖 ep-meta 的 dpi")
    _port(p)
    gel_session.add_detect_args(p)
    p.set_defaults(func=stages.cmd_img_to_crop, longest=None, cue=None, no_rotate=None)
    p = _doc_stage(cvs, "crop-to-lanes", "按 Crop 框裁胶并种子化 02 - Lanes",
                   stages.cmd_crop_to_lanes)
    p.add_argument("--gel-size", help="胶体预设 JSON，或内置名 custom（自由尺寸）/ mini-gel（固定）；ep-meta 里没记预设时给")
    p.add_argument("--gel-cm", help="覆盖预设宽高，如 8.6x6.25")
    p.add_argument("--gel-lanes", type=int, default=None, help="照片只含 N 条泳道时给 N")
    p.add_argument("--anchor-count", type=int, default=None, metavar="K",
                   help="目标行映射的锚点数（≥2，默认 3）：每条分隔线沿源 y 等距重采样成 K 个锚点")
    p.add_argument("--rebuild-lane-anchors", action="store_true",
                   help="按 --anchor-count 重建锚点（改 K 或在旧工程上启用目标行映射时必须给）")
    p.add_argument("--markers", help="marker 配置或预设库 JSON（缺省用 ep-meta.marker_config）")
    p.add_argument("--preset", help="marker 预设编号或关键字")
    p.add_argument("--no-marker", action="store_true",
                   help="无 marker 模式：不做分子量标定，所有泳道按样品道出剖面")
    p.add_argument("--lanes", help="泳道名配置 JSON（缺省用 ep-meta.lane_names）")
    p.add_argument("--trim-lanes", help="不进 Figure 的泳道号，如 1,14-15")
    p.add_argument("--profiles", choices=("stack", "strips"), default=None,
                   help="Profiles 版式（缺省用 ep-meta.profiles_layout，默认 stack）")
    p.add_argument("--label-angle", type=float, default=None,
                   help="泳道名角度（逆时针度，默认 90 = 从下往上读）")
    p.add_argument("--marker-label-angle", type=float, default=None,
                   help="marker 标签角度（逆时针度，默认 0）")
    p = _doc_stage(cvs, "lanes-to-transform", "对 02 - Lanes 分段单应拉直并生成 03 - Transformation",
                   stages.cmd_lanes_to_transform, dpi=False)
    p.add_argument("--target-heights-cm", default=None, metavar="Y1,…,YK",
                   help="本次的目标行高度（cm，K 个，如 1.8840,3.5300,5.1760）；缺省用 ep-meta 里已提交的数组")
    _peak_margins(_doc_stage(cvs, "transform-to-profile", "从 03 - Transformation 重建 05 - Profiles",
                             stages.cmd_transform_to_profile))
    _peak_margins(_doc_stage(cvs, "transform-to-figure", "从 03 - Transformation 重建 04 - Figure（简单矩形剪切）",
                             stages.cmd_transform_to_figure))

    cr = sub.add_parser("crop", help="Crop 画板自身的操作")
    crs = cr.add_subparsers(dest="action", required=True)
    p = crs.add_parser("detect", help="探测胶面并放置可编辑的 Crop 框")
    p.add_argument("doc", help="init-canvas 写出的 fig.vectorcraft")
    p.add_argument("--dpi", type=int, help="覆盖 ep-meta 的 dpi")
    _port(p)
    gel_session.add_detect_args(p)
    p.set_defaults(func=stages.cmd_crop_detect, longest=None, cue=None, no_rotate=None)
    if probe is not None:
        probe(crs)

    ln_grp = sub.add_parser("lanes", help="02 - Lanes 画板自身的操作（分隔线与标签/trim）")
    lns = ln_grp.add_subparsers(dest="action", required=True)
    p = lns.add_parser("lane-position", help="放置/重算泳道分隔线（auto 或 manual）")
    p.add_argument("doc", help="fig.vectorcraft")
    p.add_argument("--mode", choices=("auto", "manual"), default="auto",
                   help="auto = 按加样孔/孔距重算；manual = 用 --positions/--move/--line")
    p.add_argument("--positions", help="manual 模式的 n+1 条分隔线（JSON 文件或内联 JSON）")
    p.add_argument("--move", action="append", metavar="IDX=DX", help="单条线微调：--move 4=+0.03")
    p.add_argument("--line", action="append", metavar="IDX=X_TOP,X_BOTTOM", help="单条线绝对替换")
    p.add_argument("--gel-size", help="auto 模式重新种子时用的胶体预设：JSON 路径，或内置名 custom / mini-gel（缺省用 ep-meta.preset）")
    p.add_argument("--anchor-count", type=int, default=None, metavar="K",
                   help="目标行映射的锚点数（≥2）：改 K 时沿现有分隔线按 y 等距重采样；"
                        "缺省沿用 ep-meta.lane_mapping")
    _port(p)
    p.set_defaults(func=stages.cmd_lane_position)
    p = lns.add_parser("targets-watch", help="在当前 Lanes 文档高亮同编号源锚点（临时 guide，不保存）")
    p.add_argument("doc", help="fig.vectorcraft（必须是当前活动标签页）")
    p.add_argument("--interval", type=float, default=0.35, help="轮询间隔秒（默认 0.35）")
    p.add_argument("--once", action="store_true", help="只刷新一次并清理（测试用）")
    _port(p)
    p.set_defaults(func=stages.cmd_lanes_targets_watch)
    p = lns.add_parser("label-targets",
                       help="把 02 - Lanes 的参考水平线与序号标签同步到拖动后的位置（不动分隔线 / 03）")
    p.add_argument("doc", help="fig.vectorcraft（必须已启用 ep-meta.lane_mapping）")
    p.add_argument("--target-heights-cm", default=None, metavar="Y1,…,YK",
                   help="本次的目标行高度（cm，K 个，如 1.8840,3.5300,5.1760）；"
                        "缺省从 02 - Lanes 上拖动的 target 1…K 读取")
    _port(p)
    p.set_defaults(func=stages.cmd_label_targets)
    p = lns.add_parser("snap-anchors",
                       help="只把指定序号的源锚点沿原折线贴到目标行，其余锚点一动不动")
    p.add_argument("doc", help="fig.vectorcraft（必须已启用 ep-meta.lane_mapping）")
    p.add_argument("--targets", required=True, metavar="SPEC",
                   help="1 起的目标行序号：2、2,4 或 2-4,6（必填；越界整组拒绝）")
    p.add_argument("--target-heights-cm", default=None, metavar="Y1,…,YK",
                   help="本次的目标行高度（cm，K 个，如 1.8840,3.5300,5.1760）；"
                        "缺省从 02 - Lanes 的 target 1…K 读取")
    _port(p)
    p.set_defaults(func=stages.cmd_snap_anchors)
    p = lns.add_parser("add-target",
                       help="在不动任何已有源锚点的前提下插入新目标行（--y 或读取画布新增线）")
    p.add_argument("doc", help="fig.vectorcraft（必须已启用 ep-meta.lane_mapping）")
    p.add_argument("--y", action="append", default=None, metavar="Y[,Y2…]",
                   help="新增目标高度（cm），可重复或逗号分隔；省略则读取 02 - Lanes 上"
                        "新画的水平线（与未编号 / 重复线互斥）")
    _port(p)
    p.set_defaults(func=stages.cmd_add_target)
    p = lns.add_parser("lane-label", help="同步泳道数字 / 名称 / trimmed 标记（不动分隔线）")
    p.add_argument("doc", help="fig.vectorcraft")
    p.add_argument("--lanes", help="泳道名配置 JSON")
    p.add_argument("--trim-lanes", help="不进 Figure 的泳道号，如 1,14-15")
    p.add_argument("--labels", help="泳道名，从泳道 1 起、逗号分隔（空道写成两个逗号之间什么都没有）")
    p.add_argument("--label", action="append", metavar="N=TEXT", help="单改一条泳道名，可重复：--label 9=M")
    p.add_argument("--shift-labels", type=int, default=0, metavar="K",
                   help="泳道名整体右移 K 格（负数左移）；先移，再套 --lanes / --labels / --label")
    p.add_argument("--label-angle", type=float, default=None,
                   help="泳道名角度（逆时针度，默认 90 = 从下往上读）")
    p.add_argument("--marker-label-angle", type=float, default=None,
                   help="marker 标签角度（逆时针度，默认 0）")
    _port(p)
    p.set_defaults(func=stages.cmd_lane_label)

    tr_grp = sub.add_parser("transform", help="03 - Transformation 画板自身的操作（检带）")
    trs = tr_grp.add_subparsers(dest="action", required=True)
    p = trs.add_parser("marker-band-detect", help="在拉直图上重检 marker 梯子（只动 marker bands）")
    p.add_argument("doc", help="fig.vectorcraft")
    p.add_argument("--markers", help="marker 配置或预设库 JSON")
    p.add_argument("--preset", help="预设编号或关键字")
    p.add_argument("--lanes", help="泳道配置 JSON（marker_lanes 决定候选道顺序）")
    p.add_argument("--lane", type=int, metavar="N", help="用第 N 条泳道当 marker 道")
    _peak_margins(p)
    _port(p)
    p.set_defaults(func=stages.cmd_marker_band_detect)
    p = trs.add_parser("sample-band-detect", help="在拉直图上重叫样品带（只动 sample bands）")
    p.add_argument("doc", help="fig.vectorcraft")
    p.add_argument("--reset-peaks", nargs="*", type=int, default=None, metavar="N",
                   help="清掉这些道的样品带 override（给空 = 全部）")
    _peak_margins(p)
    _port(p)
    p.set_defaults(func=stages.cmd_sample_band_detect)

    # Profiles / Figure 没有需要手动调整的内容：保留空组，为后续扩展留位置。
    for name, help_text in (("profile", "Profiles 画板（由 canvas transform-to-profile 生成）"),
                            ("figure", "Figure 画板（由 canvas transform-to-figure 生成）")):
        grp = sub.add_parser(name, help=help_text)
        grp.add_subparsers(dest="action", required=True)

    ex = sub.add_parser("export", help="按画板把文档导出为 PNG 或 JSON")
    ex.add_argument("doc", help="fig.vectorcraft")
    ex.add_argument("--canvas", default="figure", dest="canvas_name",
                    choices=("crop", "lanes", "transform", "profile", "figure", "all"),
                    help="导出哪块画板（默认 figure）")
    ex.add_argument("--format", default="png", choices=("png", "json"), help="输出格式（默认 png）")
    ex.add_argument("--out", help="输出文件或目录")
    ex.add_argument("--dpi", type=int, help="导出 dpi（Figure 默认 300，其它画板默认 ep-meta.dpi）")
    ex.add_argument("--background", default="white", help="导出背景色（默认 white）")
    _port(ex)
    ex.set_defaults(func=stages.cmd_export)

    im = sub.add_parser("import", help="把 JSON 写回 crop 或 lanes 画板（不触下游）")
    im.add_argument("doc", help="fig.vectorcraft")
    im.add_argument("--canvas", required=True, dest="canvas_name", choices=("crop", "lanes"),
                    help="写回哪块画板")
    im.add_argument("--input", required=True, metavar="PATH", help="export --format json 写出的 JSON")
    _port(im)
    im.set_defaults(func=stages.cmd_import)

    from .densitometry import add_commands as add_densitometry
    add_densitometry(sub)
