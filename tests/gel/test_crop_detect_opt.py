#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ep-j35：胶面检测 Phase 1/2 的多场景回归 + 量化基准（推进 ep-j35.3）。

角度口径（与 detect / crop / area 一致）
    照片用 `magick -rotate +θ` 造出来（胶体在照片里顺时针倾斜 θ），detect_gel 返回的
    `angle_vertical` 是**要喂给 `magick -rotate` 的转正角** = −θ：
    左右竖边 dx/dy = −tanθ ⇒ 转正角 +atan(dx/dy) = −θ；底边 dy/dx = +tanθ ⇒ −atan(dy/dx) = −θ。
    Phase 1 之前竖边写成 −atan(dx/dy) = +θ，越转越歪。

场景表（`_scenes`，module 级 fixture，一次造图、所有测试共用）
    upright_notch  0° + 左侧缺口 + 右侧凸起（trim 的覆盖率判据要扛得住）
    tilt_p5/n6/p8  整张照片顺/逆时针倾斜，验符号、验无 AABB 膨胀、验实跑裁切端正
    teeth          上样孔齿区 + 顶角小缺口（顶边要落在孔底胶板上缘）
    compact84/92   胶占画面 84% / 92%（8~14% 环带落进胶内）与贴边
    gradient84     光照渐变 + 紧凑构图
    distractor     更大的非胶条带 + 符合 mini-gel 长宽比的真胶
    blue / weak    蓝染胶（chroma 跨线索）与弱对比度胶
    wide / tall    自由尺寸（aspect=None）宽胶 0.45 / 高胶 1.24
"""
import math
import os
import time

import pytest

from epcraft.config import load_gel_size
from epcraft.gel import area as gel_area
from epcraft.gel import crop
from epcraft.gel import detect as gel_detect
from epcraft.gfx.geometry import load_dims_after, rotated_quad_bbox
from epcraft.gfx.magick import MAGICK, _run, identify, read_ppm, to_gray


MINI = load_gel_size("mini-gel")                                   # 8.6 × 6.25 cm
MINI_ASPECT = float(MINI["height_cm"]) / float(MINI["width_cm"])   # 0.727
BG = "gray(215)"
INK = 70
INK_TOL = 0.02          # 宽 / 高 误差门限（2%）
ANGLE_TOL = 0.6         # 倾角误差门限（度）
IOU_GATE = 0.95         # 量化基准的 IoU 门禁

_SIZE1 = {}


# ---------------------------------------------------------------- 造图

def _draw(path, size, ops, gradient=None):
    cmd = [MAGICK]
    if gradient:
        cmd += ["-size", "%dx%d" % size, "gradient:%s" % gradient]
    else:
        cmd += ["-size", "%dx%d" % size, "xc:" + BG]
    _run(cmd + ["-draw", ops, path])
    return path


def _rot(src, path, angle):
    _run([MAGICK, src, "-background", BG, "-rotate", "%.3f" % angle, path])
    return path


def _gel(x0, y0, x1, y1, value=INK):
    return "fill gray(%d) rectangle %d,%d %d,%d " % (value, x0, y0, x1, y1)


def _bg(x0, y0, x1, y1):
    return "fill gray(215) rectangle %d,%d %d,%d " % (x0, y0, x1, y1)


def _quad_true(size0, size1, tilt, rect):
    """整图 `magick -rotate tilt` 之后，矩形 rect 的 4 角点落到照片里的位置（TL TR BR BL）。"""
    W0, H0 = size0
    W1, H1 = size1
    cx, cy = W0 / 2.0, H0 / 2.0
    nx, ny = W1 / 2.0, H1 / 2.0
    a = math.radians(tilt)
    ca, sa = math.cos(a), math.sin(a)
    out = []
    for x, y in ((rect[0], rect[1]), (rect[2], rect[1]), (rect[2], rect[3]), (rect[0], rect[3])):
        dx, dy = x - cx, y - cy
        out.append((dx * ca - dy * sa + nx, dx * sa + dy * ca + ny))
    return out


def _size_after(path, angle):
    key = (path, round(angle, 6))
    if key not in _SIZE1:
        (W0, H0), (W1, H1) = load_dims_after(path, angle)
        _SIZE1[key] = ((W0, H0), (W1, H1))
    return _SIZE1[key]


def _quad_box(info, angle=None):
    """quad_orig 用 angle 转到旋转画布 → 轴对齐框（= area.compute 的第一步）。"""
    ang = info["angle_vertical"] if angle is None else angle
    (W0, H0), (W1, H1) = _size_after(info["path"], ang)
    box, _ = rotated_quad_bbox(info["quad_orig"], ang, (W0, H0), (W1, H1))
    return box


# ---------------------------------------------------------------- 多边形 IoU

def _area(poly):
    s = 0.0
    for i in range(len(poly)):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % len(poly)]
        s += x1 * y2 - x2 * y1
    return s / 2.0


def _inside(p, a, b):
    return (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0]) >= 0


def _cut(p1, p2, a, b):
    (x1, y1), (x2, y2) = p1, p2
    (x3, y3), (x4, y4) = a, b
    den = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
    if not den:
        return p1
    t = ((x1 - x3) * (y3 - y4) - (y1 - y3) * (x3 - x4)) / den
    return (x1 + t * (x2 - x1), y1 + t * (y2 - y1))


def _clip(subject, clip):
    out = list(subject)
    for i in range(len(clip)):
        a, b = clip[i], clip[(i + 1) % len(clip)]
        src, out = out, []
        if not src:
            break
        s = src[-1]
        for e in src:
            if _inside(e, a, b):
                if not _inside(s, a, b):
                    out.append(_cut(s, e, a, b))
                out.append(e)
            elif _inside(s, a, b):
                out.append(_cut(s, e, a, b))
            s = e
    return out


def _iou(p, q):
    """Sutherland–Hodgman 交点 + 鞋带面积；两个四边形同向（TL TR BR BL）。"""
    inter = _clip(p, q)
    ai = abs(_area(inter)) if len(inter) >= 3 else 0.0
    au = abs(_area(p)) + abs(_area(q)) - ai
    return ai / au if au > 0 else 0.0


# ---------------------------------------------------------------- 场景

@pytest.fixture(scope="module")
def scenes(tmp_path_factory):
    td = str(tmp_path_factory.mktemp("gel-j35"))
    out = {}

    def add(name, path, size0, tilt, rect):
        out[name] = {"path": path, "size0": size0, "size1": identify(path), "tilt": tilt,
                     "rect": rect, "gt": _quad_true(size0, identify(path), tilt, rect)}
        return out[name]

    size0 = (800, 600)

    # 0° + 侧边缺口 / 凸起（贴画面顶上沿，旧版双 AABB 会把 y0 顶出画布）
    p = os.path.join(td, "upright_notch.png")
    _draw(p, size0, _gel(150, 20, 649, 379) + _bg(150, 140, 190, 230) + _gel(649, 200, 690, 280))
    add("upright_notch", p, size0, 0.0, (150, 20, 649, 379))

    # 真实倾斜：先画正的，再整张 magick -rotate
    flat = os.path.join(td, "flat.png")
    _draw(flat, size0, _gel(150, 120, 649, 479))
    for name, tilt in (("tilt_p5", 5.0), ("tilt_n6", -6.0), ("tilt_p8", 8.0)):
        p = os.path.join(td, name + ".png")
        _rot(flat, p, tilt)
        add(name, p, size0, tilt, (150, 120, 649, 479))

    # 上样孔齿 + 顶角小缺口
    ops = _gel(150, 150, 649, 514)          # 胶板 500×364 ≈ mini-gel 的 0.727
    for x in range(160, 640, 24):
        ops += _gel(x, 80, x + 12, 150)
    ops += _bg(150, 150, 190, 166)
    p = os.path.join(td, "teeth.png")
    _draw(p, size0, ops)
    add("teeth", p, size0, 0.0, (150, 150, 649, 514))

    # 紧凑构图：84% 贴左/下边，92% 接近满幅
    p = os.path.join(td, "compact84.png")
    _draw(p, size0, _gel(0, 120, 671, 599))
    add("compact84", p, size0, 0.0, (0, 120, 671, 599))
    p = os.path.join(td, "compact92.png")
    _draw(p, size0, _gel(32, 24, 767, 575))
    add("compact92", p, size0, 0.0, (32, 24, 767, 575))

    # 光照渐变 + 紧凑
    p = os.path.join(td, "gradient84.png")
    _draw(p, size0, _gel(64, 48, 735, 551), gradient="gray(238)-gray(180)")
    add("gradient84", p, size0, 0.0, (64, 48, 735, 551))

    # 更大的非胶条带（横贯上方，长宽比 0.37）vs 真胶（320×232 ≈ mini-gel 的 0.73）
    p = os.path.join(td, "distractor.png")
    _draw(p, size0, _gel(50, 20, 749, 279, value=60) + _gel(240, 320, 559, 551))
    add("distractor", p, size0, 0.0, (240, 320, 559, 551))

    # 蓝染胶 / 弱对比胶
    p = os.path.join(td, "blue.png")
    _draw(p, size0, "fill srgb(60,70,150) rectangle 150,120 649,479 ")
    add("blue", p, size0, 0.0, (150, 120, 649, 479))
    p = os.path.join(td, "weak.png")
    _draw(p, size0, _gel(150, 120, 649, 479, value=190))
    add("weak", p, size0, 0.0, (150, 120, 649, 479))

    # 自由尺寸：宽胶 0.45 / 高胶 1.24
    p = os.path.join(td, "wide.png")
    _draw(p, size0, _gel(120, 240, 679, 491))
    add("wide", p, size0, 0.0, (120, 240, 679, 491))
    p = os.path.join(td, "tall.png")
    _draw(p, (700, 900), _gel(150, 200, 549, 695))
    add("tall", p, (700, 900), 0.0, (150, 200, 549, 695))

    # 紧凑构图 + 浅色胶 + 顶部齿缝（8%~14% 环带大半落进胶内，但齿缝透出灯箱白底把 p90 顶高）
    ops = _gel(48, 120, 751, 560, value=195)
    for x in range(60, 740, 48):
        ops += _gel(x, 42, x + 22, 120, value=195)
    p = os.path.join(td, "weak_teeth_compact.png")
    _draw(p, size0, ops)
    add("weak_teeth_compact", p, size0, 0.0, (48, 120, 751, 560))

    # 密集/倒伏加样孔齿区：齿宽占 88%（超过 TOP_RATIO=0.82），但每行仍有多个孔缝镂空
    ops = _gel(150, 150, 649, 514)
    for x in range(150, 649, 36):
        ops += _gel(x, 70, min(649, x + 31), 150)
    p = os.path.join(td, "dense_teeth.png")
    _draw(p, size0, ops)
    add("dense_teeth", p, size0, 0.0, (150, 150, 649, 514))
    return out


def _info(sc, **kw):
    kw.setdefault("aspect", MINI_ASPECT)
    return gel_detect.detect_gel(sc["path"], kw.pop("longest", 700), **kw)


def _clipped(info, preset=MINI):
    ga = gel_area.compute(info, preset, info["angle_vertical"], pitch_px=False)
    return ga, [c for c in ga["checks"] if c["name"] == "clipped"][0]


# ---------------------------------------------------------------- 1) 0° + 缺口/凸起

def test_upright_notch_bump(scenes):
    sc = scenes["upright_notch"]
    info = _info(sc)
    assert abs(info["angle_vertical"]) < 0.5, info["angle_vertical"]
    assert info["angle_vertical"] == 0.0, "0° 的胶必须吸附成 0.0（别让下游去转）"
    box = _quad_box(info)
    assert abs((box[2] - box[0]) - 500.0) / 500.0 <= INK_TOL, box
    assert abs((box[3] - box[1]) - 359.0) / 359.0 <= INK_TOL, box
    ga, clipped = _clipped(info)
    assert clipped["ok"], clipped
    assert ga["gel_box"][1] >= 0.0, "anchor=bottom 把上边顶出画布了：%s" % (ga["gel_box"],)
    assert ga["gel_box"][3] <= sc["size1"][1]


# ---------------------------------------------------------------- 2) 真实倾斜

@pytest.mark.parametrize("name,tilt", [("tilt_p5", 5.0), ("tilt_n6", -6.0), ("tilt_p8", 8.0)])
def test_tilt_sign_no_double_aabb_and_straight_crop(scenes, name, tilt):
    sc = scenes[name]
    info = _info(sc)
    # 符号：照片顺时针 θ ⇒ 转正角 −θ（crop_face 拿它去 -rotate，正好扶正）
    assert abs(info["angle_vertical"] - (-tilt)) <= ANGLE_TOL, (name, info["angle_vertical"], -tilt)
    assert _iou(info["quad_orig"], sc["gt"]) >= 0.97, (name, _iou(info["quad_orig"], sc["gt"]))
    # 无双 AABB 膨胀：quad 转正后的宽高 = 胶的真实宽高
    box = _quad_box(info)
    assert abs((box[2] - box[0]) - 500.0) / 500.0 <= INK_TOL, (name, box)
    assert abs((box[3] - box[1]) - 360.0) / 360.0 <= INK_TOL, (name, box)
    ga, clipped = _clipped(info)
    assert clipped["ok"], clipped
    # 实跑 magick -rotate 裁切：胶面端正（暗区左右边界沿整段高度不漂）
    png = crop.crop_face(sc["path"], ga["angle"], ga["gel_box"], ga["width_cm"], ga["height_cm"],
                         200, warn=False)
    out = os.path.join(os.path.dirname(sc["path"]), name + "_crop.png")
    with open(out, "wb") as stream:
        stream.write(png)
    w, h, rgb = read_ppm(out, None)
    g = to_gray(w, h, rgb)
    lefts, rights = [], []
    for y in (int(h * 0.2), int(h * 0.5), int(h * 0.8)):
        xs = [x for x in range(w) if g[y * w + x] < 140]
        assert xs, "裁切后的胶面那一行全是浅色（没裁到胶）"
        lefts.append(min(xs))
        rights.append(max(xs))
    assert max(lefts) - min(lefts) <= 3, ("胶面还歪着（左边界漂移）", lefts)
    assert max(rights) - min(rights) <= 3, ("胶面还歪着（右边界漂移）", rights)


# ---------------------------------------------------------------- 3) 齿区顶边

def test_teeth_top_on_plate_edge(scenes):
    sc = scenes["teeth"]
    info = _info(sc)
    assert info["angle_vertical"] == 0.0
    rect = info["rect_orig"]
    assert abs(rect[1] - 150) <= 2, ("顶边跑进齿里了", rect)
    assert abs(rect[0] - 150) <= 2 and abs(rect[2] - 649) <= 2, rect
    assert abs(rect[3] - 514) <= 2, rect
    top = [p[1] for p in info["quad_orig"][:2]]
    assert max(top) - min(top) <= 2.0, ("顶边不水平", info["quad_orig"])
    assert _iou(info["quad_orig"], sc["gt"]) >= 0.98


# ---------------------------------------------------------------- 4) 紧凑 / 渐变

@pytest.mark.parametrize("name", ["compact84", "compact92", "gradient84"])
def test_compact_and_gradient(scenes, name):
    sc = scenes[name]
    info = _info(sc)                     # 不抛「没找到胶面」就是第一关
    assert info["angle_vertical"] == 0.0
    x0, y0, x1, y1 = sc["rect"]
    box = _quad_box(info)
    assert abs((box[2] - box[0]) - (x1 - x0)) / float(x1 - x0) <= INK_TOL, (name, box)
    assert abs((box[3] - box[1]) - (y1 - y0)) / float(y1 - y0) <= INK_TOL, (name, box)
    assert _iou(info["quad_orig"], sc["gt"]) >= 0.97, (name, _iou(info["quad_orig"], sc["gt"]))


# ---------------------------------------------------------------- 5) 尺寸先验 vs 大干扰

def test_aspect_prior_wins_over_bigger_distractor(scenes):
    sc = scenes["distractor"]
    info = _info(sc)
    assert _iou(info["quad_orig"], sc["gt"]) >= 0.90, "尺寸先验没把真胶选出来"
    assert len(info["candidates_tried"]) >= 2, "候选只有一个：多线索没生效"
    # 去掉先验时会选那条面积更大的干扰带 —— 说明 aspect 在起作用
    loose = gel_detect.detect_gel(sc["path"], 700, aspect=None)
    assert _iou(loose["quad_orig"], sc["gt"]) < 0.5, loose["quad_orig"]


# ---------------------------------------------------------------- 6) 蓝染 / 弱对比

def test_blue_cross_cue_and_weak_contrast(scenes):
    sc = scenes["blue"]
    info = _info(sc, cue="chroma")
    assert _iou(info["quad_orig"], sc["gt"]) >= 0.97, _iou(info["quad_orig"], sc["gt"])
    assert info["cross_cue"]["dark"] is not None, "跨线索对照为空"
    dark = _info(sc)
    assert _iou(dark["quad_orig"], sc["gt"]) >= 0.97, "蓝胶同时更暗，dark 也应该找得到"

    weak = scenes["weak"]
    wi = _info(weak)
    assert _iou(wi["quad_orig"], weak["gt"]) >= 0.97, _iou(wi["quad_orig"], weak["gt"])
    assert abs(wi["angle_vertical"]) < 0.5


# ---------------------------------------------------------------- 7) 自由尺寸

@pytest.mark.parametrize("name,ratio", [("wide", 251.0 / 559.0), ("tall", 495.0 / 399.0)])
def test_free_size_aspect_none(scenes, name, ratio):
    sc = scenes[name]
    info = _info(sc, aspect=None)
    box = _quad_box(info)
    w, h = box[2] - box[0], box[3] - box[1]
    assert abs(h / w - ratio) / ratio <= 0.03, (name, h / w, ratio)
    assert _iou(info["quad_orig"], sc["gt"]) >= 0.97, (name, _iou(info["quad_orig"], sc["gt"]))
    assert info["angle_vertical"] == 0.0
    custom = load_gel_size("custom")
    assert custom["height_cm"] is None
    ga = gel_area.compute(info, custom, 0.0, pitch_px=False)
    assert ga["source"]["height_cm"] == "detect"
    assert not [c for c in ga["checks"] if c["name"] == "height"], "自由尺寸不该打高度警告"


def test_compact_weak_gel_with_teeth_falls_back_to_outer_bg(scenes):
    sc = scenes["weak_teeth_compact"]
    info = _info(sc)
    assert info["bg_source"] == "outer", "齿缝透白把 p90 顶高时，仍应凭中位数差回落到外圈背景"
    assert info["angle_vertical"] == 0.0
    assert _iou(info["quad_orig"], sc["gt"]) >= 0.97, _iou(info["quad_orig"], sc["gt"])
    _ga, clipped = _clipped(info)
    assert clipped["ok"], clipped


def test_dense_teeth_top_skips_gaps(scenes):
    sc = scenes["dense_teeth"]
    info = _info(sc)
    assert info["angle_vertical"] == 0.0
    assert abs(info["rect_orig"][1] - 150) <= 2, ("密集齿区覆盖率 > 82% 时顶边不应跑进齿里", info["rect_orig"])
    assert _iou(info["quad_orig"], sc["gt"]) >= 0.98, _iou(info["quad_orig"], sc["gt"])


# ---------------------------------------------------------------- 8) 量化基准

BENCH = ["upright_notch", "tilt_p5", "tilt_n6", "tilt_p8", "teeth",
         "compact84", "compact92", "gradient84", "blue", "weak",
         "weak_teeth_compact", "dense_teeth"]


def test_benchmark_angle_iou_clip_and_speed(scenes):
    rows = []
    for name in BENCH:
        sc = scenes[name]
        cue = "chroma" if name == "blue" else "dark"
        t0 = time.perf_counter()
        info = gel_detect.detect_gel(sc["path"], 700, cue=cue, aspect=MINI_ASPECT)
        dt = time.perf_counter() - t0
        ang_err = abs(info["angle_vertical"] - (-sc["tilt"]))
        iou = _iou(info["quad_orig"], sc["gt"])
        ga, clipped = _clipped(info)
        rows.append({"name": name, "angle_err_deg": ang_err, "iou": iou,
                     "clipped": clipped["ok"], "sec": dt})

    print("\n场景                 angle_err_deg    iou   clipped   sec")
    for r in rows:
        print("%-18s %12.3f %6.4f %8s %6.3f"
              % (r["name"], r["angle_err_deg"], r["iou"], "ok" if r["clipped"] else "WARN", r["sec"]))
    mean_err = sum(r["angle_err_deg"] for r in rows) / len(rows)
    min_iou = min(r["iou"] for r in rows)
    times = sorted(r["sec"] for r in rows)
    print("mean angle_err=%.3f°  min iou=%.4f  median %.2fs  max %.2fs"
          % (mean_err, min_iou, times[len(times) // 2], times[-1]))

    assert max(r["angle_err_deg"] for r in rows) <= ANGLE_TOL
    assert mean_err <= 0.4
    assert min_iou >= IOU_GATE, min_iou
    assert all(r["clipped"] for r in rows), [r for r in rows if not r["clipped"]]
    assert times[len(times) // 2] <= 1.0, "单张 700px 中位耗时超过 1s"
    assert times[-1] <= 2.0, "单张 700px 最慢超过 2s"
