#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pipeline —— `epcraft pipeline <target> [--out DOC] [--mode label] [--entry STAGE]`（spec §5）。

一层是「一条命令跑到底」：`pipeline` 只加三样东西 —— **阶段链**、**控制口前置**、**标签页规则**；
每个阶段仍然调用与单阶段命令**同一个**处理函数对象（`stages.py` 里那张表），所以不存在第二份实现。

阶段串（`--entry` 只认这些名字）：

    init-canvas → img-to-crop → crop → crop-to-lanes → lane-position → lane-label
                → lanes-to-transform → marker-band-detect → sample-band-detect
                → transform-to-figure → transform-to-profile → export

`transform-to-figure` 排在 `transform-to-profile` **之前**（spec `five-canvas-quad-rectification.md`）：
在 `03 - Transformation` 拉直并检出条带后，Figure 只用简单矩形剪切就能出图；随后 `transform-to-profile` 出剖面与分子量报告。

- **绝不启动 VectorCraft**（spec §2.2）：第一步就查控制口是否在监听，没有就退 2 并打印
  `VectorCraft 没在控制口 <port> 上监听 —— 先跑 epcraft launch`；`init-canvas` 那一阶段本身离线，
  但整条 pipeline 仍然要求 app 已在跑（建完的文档要开进标签页）。
- **标签页**（spec §5.3）：`--entry=img-to-crop` 要求文档**已经**开着（否则退 2 并点名文件）；
  `crop` 及以后复用已开的标签页、没开就打开并激活；`init-canvas` 建完用已有 client 打开并激活。
- **任一阶段抛错即停**，消息前缀写明是哪个阶段（`pipeline：<stage>：<原因>`），后面的阶段不再跑。
- `--entry=init-canvas` 的 target 是**照片**，`--out` 决定文档路径（默认照片同目录同 stem + `.vectorcraft`）；
  其余入口 target 是**文档**，`--out` 被拒；`--entry=img-to-crop` 还要 `--image`（照片不再从 target 取）。
"""
import argparse
import os

from ..vc import control as vc_control
from . import config as wconfig
from . import document as wdoc
from . import export as wexport
from ..gel import lane_mapping


STAGES = (
    "init-canvas", "img-to-crop", "crop", "crop-to-lanes", "lane-position", "lane-label",
    "lanes-to-transform", "marker-band-detect", "sample-band-detect",
    "transform-to-figure", "transform-to-profile", "export",
)

STAGE_HELP = "、".join(STAGES)


# ---------------------------------------------------------------- 阶段 → 处理函数

def _handlers():
    """阶段名 → 处理函数（与单阶段命令共用同一份）。惰性 import，免得 CLI 层循环依赖。"""
    from . import canvases, detect, workbench as wworkbench, transitions
    return {
        "init-canvas": canvases.cmd_init_canvas,
        "img-to-crop": canvases.cmd_img_to_crop,
        "crop": detect.cmd_crop_detect,
        "crop-to-lanes": wworkbench.cmd_crop_to_lanes,
        "lane-position": wworkbench.cmd_lane_position,
        "lane-label": wworkbench.cmd_lane_label,
        "lanes-to-transform": wworkbench.cmd_lanes_to_transform,
        "marker-band-detect": wworkbench.cmd_marker_band_detect,
        "sample-band-detect": wworkbench.cmd_sample_band_detect,
        "transform-to-figure": transitions.cmd_transform_to_figure,
        "transform-to-profile": transitions.cmd_transform_to_profile,
        "export": _export_stage,
    }


def _export_stage(args):
    """终点：默认导 Figure PNG + `<stem>.mw.json`（spec §5.1 的最后一段）。"""
    ns = argparse.Namespace(doc=args.doc, canvas_name="figure", format="png",
                            out=getattr(args, "out_png", None), dpi=getattr(args, "dpi", None),
                            background=getattr(args, "background", None) or "white",
                            port=getattr(args, "port", None) or vc_control.default_port(),
                            top_margin=getattr(args, "top_margin", None),
                            bottom_margin=getattr(args, "bottom_margin", None))
    return wexport.cmd_export(ns)


# ---------------------------------------------------------------- 参数整理

def _doc_path(entry, target, out):
    """`--entry=init-canvas` 的 target 是照片 → 文档路径；其后 target 就是文档。"""
    if entry == "init-canvas":
        photo = os.path.abspath(target)
        if not os.path.isfile(photo):
            raise RuntimeError("照片找不到：%s" % photo)
        if out:
            doc = os.path.abspath(out)
            if not doc.lower().endswith(".vectorcraft"):
                doc = os.path.splitext(doc)[0] + ".vectorcraft"
        else:
            doc = os.path.splitext(photo)[0] + ".vectorcraft"
        return photo, doc
    doc = os.path.abspath(target)
    if out:
        raise RuntimeError("--out 只配 --entry=init-canvas（后面的阶段改的是已有文档）")
    if not os.path.isfile(doc):
        raise RuntimeError("文档不存在：%s" % doc)
    return None, doc


def _stage_args(base, stage, doc, image=None):
    """每个阶段拿到的 Namespace：保留全局旗标（port / dpi / 配置），补上该阶段的 doc。

    各阶段的 handler 只读自己的旗标。检测配置缺省时使用 ep-meta。
    """
    ns = argparse.Namespace(**vars(base))
    ns.doc = doc
    if image is not None:
        ns.image = image
    for key in ("gel_size", "gel_cm", "gel_lanes", "trim_top_cm", "trim_bottom_cm", "angle",
                "no_rotate", "longest", "cue", "ink_thr", "rect", "markers", "preset", "no_marker", "lanes",
                "trim_lanes", "profiles", "label_angle", "marker_label_angle", "lane",
                "reset_peaks", "background", "top_margin", "bottom_margin", "anchor_count",
                "rebuild_lane_anchors", "target_heights_cm"):
        if not hasattr(ns, key):
            setattr(ns, key, None)
    if stage == "lane-position" and getattr(ns, "mode", None) not in ("auto", "manual"):
        # pipeline 的 --mode 是标签规则（默认 "label"），不是 lane-position 的 auto/manual：
        # 原样透传会落进 cmd_lane_position 的 else: 自动重种子，把刚 --rebuild-lane-anchors
        # 重采样的弯边拉直。pipeline 里没有「明确要求拉直」的意思，一律按 manual 保形。
        ns.mode = "manual"
    if stage == "export":
        ns.out_png = None
    return ns


def _stage_prefix(stage):
    return "[i] 阶段 %s：" % stage


# 这三个旗标只属于对应阶段（及其上游）；`--entry` 从它们下游起步却带着它们，说明用户以为能从
# 中间改目标行/锚点 —— 那些改动必须由产生它们的阶段写进文档，静默忽略会做出错误的图。
# 每项 = (args 属性, 允许的阶段元组, CLI 旗标)；入口不晚于元组里最后一个阶段才允许。
_ENTRY_FLAGS = (
    ("anchor_count", ("crop-to-lanes", "lane-position"), "--anchor-count"),
    ("rebuild_lane_anchors", ("crop-to-lanes",), "--rebuild-lane-anchors"),
    ("target_heights_cm", ("lanes-to-transform",), "--target-heights-cm"),
)
_ENTRY_HINT = {"anchor_count": "crop-to-lanes / lane-position",
               "rebuild_lane_anchors": "crop-to-lanes",
               "target_heights_cm": "lanes-to-transform"}


def _check_entry_flags(entry, args):
    """跳阶段参数：显式给了就必须由它自己的阶段（或上游）消费，否则点名拒绝并指出入口。"""
    for attr, stages, flag in _ENTRY_FLAGS:
        value = getattr(args, attr, None)
        if value in (None, False):
            continue
        last = max(STAGES.index(stage) for stage in stages)
        if STAGES.index(entry) <= last:
            continue
        where = " / ".join(stages)
        raise RuntimeError(
            "%s 只在 %s 阶段生效，`--entry=%s` 从它下游起步时给这个参数不会改变任何东西"
            "（映射必须由它自己的阶段写进文档）。要么 `--entry=%s`，要么去掉 %s。"
            % (flag, where, entry, stages[-1], flag))


def _skip_marker_stage(base, doc):
    """无 marker 模式（命令行 --no-marker，或文档已记 ep-meta.no_marker 且未显式给 --markers/--preset）
    跳过 marker-band-detect 阶段。"""
    if getattr(base, "no_marker", False):
        return True
    if getattr(base, "markers", None) is not None or getattr(base, "preset", None) is not None:
        return False
    if os.path.isfile(doc):
        try:
            meta = wdoc.load_meta(wdoc.load_builder(doc))
            return bool(meta.get("no_marker"))
        except Exception:
            return False
    return False


# ---------------------------------------------------------------- 命令

def cmd_pipeline(args):
    """`epcraft pipeline …`：从 `--entry` 一路跑到 export。

    整条管线（同一份输出文档的所有阶段）持有 `document_lock(doc)`：别的 agent 不会在
    两个阶段之间插进来改这份文档；不同文档的管线互不阻塞。
    """
    entry = getattr(args, "entry", "init-canvas")
    mode = getattr(args, "mode", "label")
    port = int(getattr(args, "port", None) or vc_control.default_port())
    if entry not in STAGES:
        raise RuntimeError("--entry 只认 %s（收到 %r）" % (STAGE_HELP, entry))
    if mode != "label":
        raise RuntimeError("--mode 现在只支持 label（收到 %r）" % (mode,))
    wconfig.check_no_marker_conflict(args)
    _check_entry_flags(entry, args)
    # 纯输入先校验：锚点数 / 目标高度串坏掉时不该等到连上 VectorCraft 才报。
    if getattr(args, "anchor_count", None) is not None:
        lane_mapping.check_anchor_count(args.anchor_count, "--anchor-count")
    if getattr(args, "target_heights_cm", None) is not None:
        lane_mapping.parse_target_heights(args.target_heights_cm)

    # 显式边距在连接 / 写盘之前先校验：`--entry=transform-to-profile` 这类中途直达若等到
    # marker 阶段才在 analyze 里失败，文档已经被前面的阶段改掉一半。只校验显式值 —— 未给的
    # 一侧留给运行期的 meta/常量解析（那里没有用户输入可查）。
    for flag in ("top_margin", "bottom_margin"):
        if getattr(args, flag, None) is not None:
            wconfig.check_peak_margin(getattr(args, flag), "--" + flag.replace("_", "-"))

    client = wdoc.connect_existing(port)
    photo, doc = _doc_path(entry, args.target, getattr(args, "out", None))
    with wdoc.document_lock(os.path.abspath(doc)):
        return _pipeline_locked(args, client, entry, STAGES[STAGES.index(entry):], doc, photo, port)


def _pipeline_locked(args, client, entry, order, doc, photo, port):
    handlers = _handlers()
    existing = entry == "init-canvas" and os.path.lexists(doc)

    if entry == "img-to-crop":
        wdoc.require_tab(client, doc)
        if not getattr(args, "image", None):
            raise RuntimeError("--entry=img-to-crop 要给 --image <照片>（target 这时是文档）")
        photo = os.path.abspath(args.image)
        if not os.path.isfile(photo):
            raise RuntimeError("照片找不到：%s" % photo)
    elif existing:
        builder = wdoc.load_builder(doc)
        wdoc.require_init(builder)
        meta = wdoc.load_meta(builder)
        previous_photo = meta.get("photo") or meta.get("pipeline_photo")
        if not previous_photo or os.path.realpath(previous_photo) != os.path.realpath(photo):
            raise RuntimeError("文档已存在且不属于这张照片：%s —— 另给 --out" % doc)
    elif entry != "init-canvas":
        wdoc.ensure_tab(client, doc)
    print("[i] pipeline：%s → export（%d 个阶段，控制口 %d 已就绪）" % (entry, len(order), port))

    base = argparse.Namespace(**vars(args))
    base.port = port
    for stage in order:
        if stage == "marker-band-detect" and _skip_marker_stage(base, doc):
            print("[i] 无 marker 模式：跳过 marker-band-detect")
            continue
        print(_stage_prefix(stage))
        nargs = _stage_args(base, stage, doc, image=photo if stage == "img-to-crop" else None)
        try:
            if stage == "init-canvas":
                nargs.pipeline_photo = photo
                if existing:
                    print("[i] 已有这张照片的文档：0 个改动")
                    rc = 0
                else:
                    rc = handlers[stage](nargs)
                wdoc.ensure_tab(client, doc)
            else:
                rc = handlers[stage](nargs)
        except (RuntimeError, OSError, ValueError) as e:
            raise RuntimeError("pipeline：%s：%s" % (stage, e)) from e
        if rc not in (0, None):
            raise RuntimeError("pipeline：%s 返回 %r" % (stage, rc))
    print("[i] pipeline 完成：%s" % doc)
    return 0
