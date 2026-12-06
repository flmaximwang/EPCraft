#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""旋转 / 定标几何与配置里的位置口径。"""
import math

from .magick import identify


def rotate_pt(x, y, cx, cy, ang_deg):
    a = math.radians(ang_deg)
    ca, sa = math.cos(a), math.sin(a)
    dx, dy = x - cx, y - cy
    return cx + dx * ca - dy * sa, cy + dx * sa + dy * ca


def rotated_quad_bbox(quad, angle, size, size_after):
    """quad = 原图坐标 4 角点（TL TR BR BL）；angle 用 magick -rotate 语义。

    返回旋转后坐标系里的轴对齐框 (min_x, min_y, max_x, max_y) 与 (W1, H1)。

    为什么要有 quad 版：胶面本身是斜的，(x0,y0,x1,y1) 是它的**外接框**，直接把外接框转正会
    二次 AABB 膨胀 W·cosθ + H·sinθ（宽度虚胖、定标 px_per_cm 偏大、anchor=bottom 把 y0 顶出
    画布）。把 4 个角点转过去再取外接框，当 angle == 胶体自身倾角时四角转正后严格轴对齐，
    宽度就是胶的真实宽度（ep-j35 Phase 1）。
    """
    pts = list(quad) if quad else []
    if not pts:
        return (0.0, 0.0, 0.0, 0.0), tuple(size_after)
    W0, H0 = size
    W1, H1 = size_after
    cx, cy = W0 / 2.0, H0 / 2.0
    nx, ny = W1 / 2.0, H1 / 2.0
    a = math.radians(angle)
    ca, sa = math.cos(a), math.sin(a)
    xs, ys = [], []
    for px, py in pts:
        dx, dy = px - cx, py - cy
        xs.append(dx * ca - dy * sa + nx)
        ys.append(dx * sa + dy * ca + ny)
    return (min(xs), min(ys), max(xs), max(ys)), (W1, H1)


def rotated_rect_bbox(rect, angle, size, size_after):
    """rect=(x0,y0,x1,y1) 原图坐标；angle 用 magick -rotate 语义；返回旋转后坐标系里的轴对齐框。"""
    quad = ((rect[0], rect[1]), (rect[2], rect[1]), (rect[2], rect[3]), (rect[0], rect[3]))
    return rotated_quad_bbox(quad, angle, size, size_after)


def load_dims_after(path, angle):
    W0, H0 = identify(path)
    if abs(angle) < 1e-6:
        return (W0, H0), (W0, H0)
    W1, H1 = identify(path, ["-rotate", "%.4f" % angle])
    return (W0, H0), (W1, H1)

