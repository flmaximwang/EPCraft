#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stages —— 新画板命令树的处理函数（ep-r6b）。

本模块只做「参数 → 实现」的接线：命令树在 `cli/canvas.py`，实现分在 `workflow/` 的各个模块里。
`epcraft pipeline` 复用**同一批函数对象**（见 `workflow/pipeline.py: _handlers()`），
所以「一条命令跑到底」与「单阶段命令」走的是同一份代码，不会有第二条路径。

    canvas init-canvas            workflow.canvases.cmd_init_canvas         （离线建五画板）
    canvas img-to-crop            workflow.canvases.cmd_img_to_crop         （要求文档已在标签页）
    crop detect                   workflow.detect.cmd_crop_detect           （离线放框）
    canvas crop-to-lanes          workflow.workbench.cmd_crop_to_lanes      （按 Crop 框裁胶并重播种 02 - Lanes）
    lanes lane-position           workflow.workbench.cmd_lane_position
    lanes lane-label              workflow.workbench.cmd_lane_label
    lanes label-targets           workflow.workbench.cmd_label_targets
    lanes snap-anchors            workflow.workbench.cmd_snap_anchors    （只把指定序号的源锚点贴到目标行）
    lanes add-target              workflow.workbench.cmd_add_target     （保留已有源锚点插入新目标行）
    canvas lanes-to-transform     workflow.workbench.cmd_lanes_to_transform （分段单应拉直 → 03 - Transformation）
    transform marker-band-detect  workflow.workbench.cmd_marker_band_detect
    transform sample-band-detect  workflow.workbench.cmd_sample_band_detect
    canvas transform-to-figure    workflow.transitions.cmd_transform_to_figure （简单矩形剪切 → 04 - Figure）
    canvas transform-to-profile   workflow.transitions.cmd_transform_to_profile（直列剖面 + J → 05 - Profiles）
    export / import               workflow.export.{cmd_export,cmd_import}
    pipeline                      workflow.pipeline.cmd_pipeline

业务错误统一抛 RuntimeError / OSError / ValueError，由 `gel_photo.main` 打一行 `[!] …` 并返回 2。
"""
from ..workflow.canvases import cmd_init_canvas, cmd_img_to_crop
from ..workflow.detect import cmd_crop_detect
from ..workflow.export import cmd_export, cmd_import
from ..workflow.pipeline import cmd_pipeline
from ..workflow.transitions import cmd_transform_to_figure, cmd_transform_to_profile
from ..workflow.workbench import (cmd_add_target, cmd_crop_to_lanes, cmd_label_targets,
                                  cmd_lane_label, cmd_lane_position, cmd_lanes_targets_watch,
                                  cmd_lanes_to_transform, cmd_marker_band_detect,
                                  cmd_sample_band_detect, cmd_snap_anchors)


__all__ = (
    "cmd_init_canvas", "cmd_img_to_crop", "cmd_crop_to_lanes", "cmd_lanes_to_transform",
    "cmd_transform_to_profile", "cmd_transform_to_figure", "cmd_crop_detect",
    "cmd_lane_position", "cmd_lane_label", "cmd_lanes_targets_watch", "cmd_label_targets",
    "cmd_snap_anchors", "cmd_add_target",
    "cmd_marker_band_detect", "cmd_sample_band_detect",
    "cmd_export", "cmd_import", "cmd_pipeline",
)
