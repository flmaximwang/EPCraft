#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stages —— 新画板命令树的处理函数（ep-xg8）。

本模块只做「参数 → 实现」的接线：命令树在 `cli/canvas.py`，实现分在 `workflow/` 的各个模块里。
`epcraft pipeline`（ep-xg8.9）复用**同一批函数对象**（见 `workflow/pipeline.py: _handlers()`），
所以「一条命令跑到底」与「单阶段命令」走的是同一份代码，不会有第二条路径。

    canvas init-canvas            workflow.canvases.cmd_init_canvas        （离线建四画板）
    canvas img-to-crop           workflow.canvases.cmd_img_to_crop        （要求文档已在标签页）
    canvas crop-to-workbench     workflow.workbench.cmd_crop_to_workbench （按 Crop 框裁胶并重播种）
    canvas workbench-to-figure   workflow.transitions.cmd_workbench_to_figure （先出 Figure 让用户验证拉直）
    canvas workbench-to-profile  workflow.transitions.cmd_workbench_to_profile
    crop detect                  workflow.detect.cmd_crop_detect           （离线放框）
    workbench lane-position      workflow.workbench.cmd_lane_position
    workbench lane-label         workflow.workbench.cmd_lane_label
    workbench marker-band-detect workflow.workbench.cmd_marker_band_detect
    workbench sample-band-detect workflow.workbench.cmd_sample_band_detect
    export / import              workflow.export.cmd_export / cmd_import
    pipeline                     workflow.pipeline.cmd_pipeline

业务错误统一抛 RuntimeError / OSError / ValueError，由 `gel_photo.main` 打一行 `[!] …` 并返回 2。
"""
from ..workflow.canvases import cmd_init_canvas, cmd_img_to_crop
from ..workflow.detect import cmd_crop_detect
from ..workflow.export import cmd_export, cmd_import
from ..workflow.pipeline import cmd_pipeline
from ..workflow.transitions import cmd_workbench_to_figure, cmd_workbench_to_profile
from ..workflow.workbench import (cmd_crop_to_workbench, cmd_lane_label, cmd_lane_position,
                                  cmd_marker_band_detect, cmd_sample_band_detect)


__all__ = (
    "cmd_init_canvas", "cmd_img_to_crop", "cmd_crop_to_workbench",
    "cmd_workbench_to_profile", "cmd_workbench_to_figure", "cmd_crop_detect",
    "cmd_lane_position", "cmd_lane_label", "cmd_marker_band_detect", "cmd_sample_band_detect",
    "cmd_export", "cmd_import", "cmd_pipeline",
)
