#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""config —— ep-meta 的配置记忆（spec `docs/specs/canvas-pipeline.md` §5.4）。

每个阶段只**读**它需要的那几项，命令行的显式旗标优先；显式旗标用过就回写 ep-meta，
之后的阶段（以及 `pipeline --entry=<stage>` 的续跑）不必重敲一遍。

     键                写入者                                  读它的人
     photo             img-to-crop                             crop detect / crop-to-lanes
     photo_sha1        img-to-crop                             crop-to-lanes（认照片换过没有）
     photo_size        img-to-crop                             crop detect / crop-to-lanes / export
     gel_preset        img-to-crop                             crop detect（没给 --gel-size 时）
     gel / preset      img-to-crop                             crop-to-lanes / lane-position / detect
     crop              crop detect / crop-to-lanes             crop-to-lanes / export --canvas crop
     dpi               img-to-crop / crop detect               export / 各阶段默认
     profiles_layout   crop-to-lanes                           transform-to-profile / -figure
     label_angle       crop-to-lanes                           lane-label / 两个 transition
     lane_angles       crop-to-lanes                           lane-label / 两个 transition
     trim_lanes        crop-to-lanes / lane-label              lane-label / marker-band-detect / transitions
     marker_config     crop-to-lanes                           marker-band-detect
     marker_lanes      crop-to-lanes / lane-label              marker-band-detect / crop-to-lanes
     lane_names        crop-to-lanes / lane-label              lane-label / 两个 transition
     peak_margins      marker-band-detect / sample-band-detect transform-to-profile / export
                                                              （显式 --top/--bottom-margin 才写）

「两者都没有」的错必须指名**是哪个阶段本该写它**（spec §5.4）：
`ep-meta 里没有 marker_config —— 先跑 canvas crop-to-lanes --markers <json>`。
"""
import argparse
import math
import os

from ..config import load_cfg, load_markers
from ..config import as_entry
from ..figure import figure
from ..gel import profiles
from ..gel import session as gel_session
from ..gel.lanes import parse_keep
from ..gel import crop as crop_geom


CONFIG_KEYS = (
    "photo", "photo_sha1", "photo_size", "gel_preset", "gel", "preset", "dpi",
    "crop", "profiles_layout", "label_angle", "lane_angles", "trim_lanes",
    "marker_config", "marker_lanes", "no_marker", "lane_names", "peak_margins",
)

DETECT_FLAGS = ("gel_size", "gel_cm", "gel_lanes", "trim_top_cm", "trim_bottom_cm",
                "angle", "no_rotate", "longest", "cue", "ink_thr", "rect")


class ConfigError(RuntimeError):
    """缺一个既不在旗标里、也不在 ep-meta 里的值。"""


def missing(name, stage, flag=None):
    """缺配置的可执行报错：指名哪个阶段本该写它、以及现在该跑什么。"""
    hint = ("，或用 %s 显式给" % flag) if flag else ""
    raise ConfigError("ep-meta 里没有 %s —— 先跑 `%s`%s" % (name, stage, hint))


def remember(meta, patch):
    """把 patch 里的非 None 值并进 meta（None 不写，空键不覆盖老值）。返回合并后的 meta。"""
    for key, value in patch.items():
        if value is not None:
            meta[key] = value
    return meta


# ---------------------------------------------------------------- 检峰边距（spec peak-detection-margins §4.2）

def check_peak_margin(value, flag):
    """检峰边距的合法性：有限、>= 0（0 合法）；否则 ValueError。返回 float。"""
    try:
        cm = float(value)
    except (TypeError, ValueError):
        raise ValueError("%s 要是数字（收到 %r）" % (flag, value))
    if not math.isfinite(cm):
        raise ValueError("%s 要是有限数字（收到 %r）" % (flag, value))
    if cm < 0:
        raise ValueError("%s 不能为负（收到 %r）" % (flag, value))
    return cm


def peak_margins(args, meta):
    """检峰边距 → (top_cm, bottom_cm)。

    解析顺序（spec §4.2）：命令行 --top-margin / --bottom-margin（非 None）优先；其次
    ep-meta.peak_margins 的 top_cm / bottom_cm；最后回退 profiles.PEAK_TOP_MARGIN_CM /
    PEAK_BOTTOM_MARGIN_CM。`args` 可以是 None（没有命令行上下文时只读 ep-meta）。
    任一侧非有限或 < 0 抛 ValueError。
    """
    saved = meta.get("peak_margins")
    saved = saved if isinstance(saved, dict) else {}
    top = getattr(args, "top_margin", None)
    bottom = getattr(args, "bottom_margin", None)
    if top is None:
        top = saved.get("top_cm")
    if bottom is None:
        bottom = saved.get("bottom_cm")
    if top is None:
        top = profiles.PEAK_TOP_MARGIN_CM
    if bottom is None:
        bottom = profiles.PEAK_BOTTOM_MARGIN_CM
    return (check_peak_margin(top, "--top-margin"),
            check_peak_margin(bottom, "--bottom-margin"))


def peak_margins_explicit(args):
    """命令行是否显式给了任一侧边距（决定要不要写回 ep-meta.peak_margins）。"""
    return (getattr(args, "top_margin", None) is not None
            or getattr(args, "bottom_margin", None) is not None)


def peak_margins_record(top_cm, bottom_cm):
    """写进 ep-meta.peak_margins 的形状：两侧都记（未显式给的一侧已解析成 meta/默认值）。

    存原始 float，**不四舍五入**：后续 standalone 重跑（两个检带命令、transform-to-profile、
    export）都按 ep-meta 里这组值解析，必须与这次调用传给 `profiles.analyze` 的完全一致；
    四位小数在贴底带（如 10 kD 距底 0.085 cm）上足以改变「这一条带在不在窗口里」。
    """
    return {"top_cm": float(top_cm), "bottom_cm": float(bottom_cm)}


# ---------------------------------------------------------------- 检测参数与预设

def stage1_memory(meta):
    """ep-meta.crop.stage1（上一轮检测用的旗标）→ dict；没有 = {}。"""
    crop = meta.get("crop") or {}
    st = crop.get("stage1")
    return dict(st) if isinstance(st, dict) else {}


def merge_detect_args(args, meta):
    """crop detect：命令行 < ep-meta.crop.stage1，显式旗标赢，缺的拿记忆补。"""
    ns = argparse.Namespace(**{k: getattr(args, k, None) for k in DETECT_FLAGS})
    ns.explicit = []
    memory = stage1_memory(meta)
    defaults = gel_session.default_detect_args()
    for key in DETECT_FLAGS:
        value = getattr(ns, key)
        if value is not None:
            ns.explicit.append(key)
            continue
        value = memory.get(key) if key not in ("gel_size", "gel_cm") else None
        if key == "rect" and isinstance(value, (tuple, list)):
            value = ",".join(str(coord) for coord in value)
        setattr(ns, key, value if value is not None else getattr(defaults, key))
    ns.image = getattr(args, "image", None) or meta.get("photo")
    ns.photo = meta.get("photo")
    ns.dpi = dpi(args, meta)
    return ns


def preset_of(args, meta):
    """预设：--gel-size 优先（重新加载），否则用 ep-meta 记的 preset。→ dict。"""
    if getattr(args, "gel_size", None):
        preset = gel_session.preset_from_args(args)
    else:
        saved = meta.get("preset")
        if not isinstance(saved, dict) or "width_cm" not in saved:
            missing("preset", "canvas crop-to-lanes 或带 --gel-size 的 canvas img-to-crop", "--gel-size")
        preset = dict(saved)
        for key in ("trim_top_cm", "trim_bottom_cm"):
            value = getattr(args, key, None)
            if value is not None:
                preset[key] = value
        preset.setdefault("trim_top_cm", 0.0)
        preset.setdefault("trim_bottom_cm", 0.0)
        preset.setdefault("anchor", "bottom")
        preset.setdefault("name", meta.get("gel_preset", ""))
    if getattr(args, "gel_cm", None):
        from ..config import parse_gel_cm
        preset = parse_gel_cm(args.gel_cm, preset)
    return preset


def gel_of(preset, lane_count=None):
    """预设 → ep-meta 的 gel 几何（spec §5.4 的 gel{width_cm,height_cm,lane_count,lane_pitch_cm}）。

    自由尺寸预设（free_crop）的 height_cm 可以是 None（由 Crop 框实际高宽比定）。"""
    height = preset.get("height_cm")
    return {"width_cm": float(preset["width_cm"]),
            "height_cm": float(height) if height is not None else None,
            "lane_count": int(lane_count if lane_count is not None else preset["lane_count"]),
            "lane_pitch_cm": float(preset["lane_pitch_cm"])}


def preset_record(preset):
    """预设 → 写进 ep-meta 的 preset（只留形状与 trim / anchor）。

    `free_crop` 只在为真时写：固定预设的旧 ep-meta 保持逐字节兼容。"""
    out = {k: preset[k] for k in ("width_cm", "height_cm", "lane_count", "lane_pitch_cm",
                                  "trim_top_cm", "trim_bottom_cm", "anchor") if k in preset}
    if preset.get("free_crop"):
        out["free_crop"] = True
    return out


def stage1_record(args, preset):
    """检测旗标的记录（写进 ep-meta.crop.stage1；缺省值不写，旧文档的 meta 保持小）。"""
    base = gel_session.default_detect_args()
    out = {}
    for key in DETECT_FLAGS:
        value = getattr(args, key, None)
        if value is None or value is False or value == getattr(base, key):
            continue
        out[key] = value
    out["trim_top_cm"] = float(preset.get("trim_top_cm", 0.0) or 0.0)
    out["trim_bottom_cm"] = float(preset.get("trim_bottom_cm", 0.0) or 0.0)
    return out


# ---------------------------------------------------------------- 各阶段读的那几项

def check_no_marker_conflict(args):
    """--no-marker 与 --markers / --preset / --lane 互斥：同时给立刻报错。"""
    if not getattr(args, "no_marker", False):
        return
    conflicts = [flag for attr, flag in (("markers", "--markers"),
                                         ("preset", "--preset"),
                                         ("lane", "--lane"))
                 if getattr(args, attr, None) is not None]
    if conflicts:
        raise RuntimeError("--no-marker 不能与 %s 同时使用" % " / ".join(conflicts))


def is_no_marker(args, meta):
    """当前阶段是否处于无 marker 模式：--no-marker 优先；显式 --markers/--preset 切回有 marker；
    两者都没给则沿用 ep-meta.no_marker。"""
    check_no_marker_conflict(args)
    if getattr(args, "no_marker", False):
        return True
    if getattr(args, "markers", None) is not None or getattr(args, "preset", None) is not None:
        return False
    return bool((meta or {}).get("no_marker"))


def marker_config(args, meta):
    """--markers / --preset → {"path", "preset"}；缺就报「先跑 canvas crop-to-lanes --markers …」。"""
    markers = getattr(args, "markers", None)
    preset = getattr(args, "preset", None)
    if markers is None:
        saved = meta.get("marker_config")
        if isinstance(saved, dict) and saved.get("path"):
            markers = saved["path"]
            if preset is None:
                preset = saved.get("preset")
        else:
            missing("marker_config", "canvas crop-to-lanes --markers <json>",
                    "--markers（无 marker 胶面请加 --no-marker）")
    return {"path": os.path.abspath(markers), "preset": preset}


def marker_lanes(args, meta, lane_count, lanes_path=None, marker_cfg=None):
    """marker 候选道 → [int]（1 起，按优先顺序）。

    优先级：
    1. `--lane N` 点名 → 只有它（越界报错）；
    2. 显式 `--lanes` 文件里给了非空 `marker_lanes` → 按顺序取它，再把 marker 配置的
       `marker_lane` 追加在末尾兜底（不重复，与旧 render 同一口径）；
    3. 否则沿用 `ep-meta.marker_lanes`（避免续跑或切 preset 时被 marker 配置的默认道覆盖）；
    4. `ep-meta` 也没有时才用 marker 配置的 `marker_lane`；都没有 → `[1]`。越界的道号丢掉。
    """
    lane = getattr(args, "lane", None)
    if lane is not None:
        lane = int(lane)
        if not 1 <= lane <= lane_count:
            raise RuntimeError("--lane %d 超出 1–%d（现在只有 %d 条泳道）" % (lane, lane_count, lane_count))
        return [lane]
    cand = []
    if lanes_path:
        cfg, _labels = load_cfg(lanes_path, "泳道配置")
        cand += [int(v) for v in (cfg.get("marker_lanes") or [])]
    if cand:
        if marker_cfg is not None:
            mcfg, _labels, _note = load_markers(marker_cfg["path"], marker_cfg["preset"])
            if mcfg.get("marker_lane") is not None:
                cand.append(int(mcfg["marker_lane"]))
    else:
        saved = meta.get("marker_lanes")
        if isinstance(saved, list) and saved:
            cand = [int(v) for v in saved]
        elif marker_cfg is not None:
            mcfg, _labels, _note = load_markers(marker_cfg["path"], marker_cfg["preset"])
            if mcfg.get("marker_lane") is not None:
                cand.append(int(mcfg["marker_lane"]))
    cand = [c for c in cand if 1 <= c <= lane_count]
    return list(dict.fromkeys(cand)) or [1]


def lane_names(args, meta, lane_count):
    """泳道名（从左到右）→ (names, 是否来自 --lanes)。--lanes 给了就赢，其次 ep-meta.lane_names。"""
    if getattr(args, "lanes", None):
        _cfg, labels = load_cfg(args.lanes, "泳道配置")
        if len(labels) > lane_count:
            raise RuntimeError("泳道配置有 %d 个名字，胶上只有 %d 条泳道" % (len(labels), lane_count))
        names = [str(as_entry(e, {}).get("text", "")) for e in labels]
        return names + [""] * (lane_count - len(names)), True
    saved = meta.get("lane_names")
    if isinstance(saved, list) and saved:
        names = [(None if v is None else str(v)) for v in saved]
        return (names + [None] * lane_count)[:lane_count], False
    return [None] * lane_count, False


def lane_angles(args, meta, lane_count, names_from_config=False):
    """每条泳道的标签角度（来自 --lanes 的 angle 项）或 None。"""
    angles = [None] * lane_count
    if names_from_config and getattr(args, "lanes", None):
        _cfg, labels = load_cfg(args.lanes, "泳道配置")
        for i, entry in enumerate(labels[:lane_count]):
            angle = as_entry(entry, {}).get("angle")
            if angle is not None:
                angles[i] = angle
        return angles
    saved = meta.get("lane_angles")
    if isinstance(saved, list):
        return [(saved[i] if i < len(saved) else None) for i in range(lane_count)]
    return angles


def trim_lanes(args, meta, lane_count):
    """--trim-lanes → (泳道号列表, 是否显式)。显式给空串 = 一条都不 trim；没给 = 用 ep-meta。"""
    spec = getattr(args, "trim_lanes", None)
    if spec is None:
        saved = meta.get("trim_lanes")
        return (list(int(v) for v in saved) if isinstance(saved, list) else []), False
    if not str(spec).strip():
        return [], True
    return parse_keep(spec, lane_count), True


def profiles_layout(args, meta):
    """--profiles（stack / strips）：显式优先，其次 ep-meta，默认 figure.PROFILE_LAYOUT。"""
    chosen = getattr(args, "profiles", None) or meta.get("profiles_layout") or figure.PROFILE_LAYOUT
    if chosen not in ("stack", "strips"):
        raise RuntimeError("--profiles 只收 stack / strips（收到 %r）" % (chosen,))
    return chosen


def label_angles(args, meta):
    """ep-meta 的 label_angle{lane, marker} → 两个角度（度）；命令行给了就用新的。

    缺省值取 figure 的常量（泳道名默认 90°，分子量标签 0°）。显式 0.0 必须原样保留，
    所以只在值为 None（命令没给 / ep-meta 里没有）时才回落到默认值。
    """
    from ..gfx.text_layout import window_deg
    saved = meta.get("label_angle") or {}
    lane = getattr(args, "label_angle", None)
    marker = getattr(args, "marker_label_angle", None)
    if lane is None:
        lane = saved.get("lane")
    if lane is None:
        lane = figure.DEFAULT_LANE_LABEL_ANGLE
    if marker is None:
        marker = saved.get("marker")
    if marker is None:
        marker = figure.DEFAULT_MARKER_LABEL_ANGLE
    return {"lane": window_deg(float(lane)), "marker": window_deg(float(marker))}


def dpi(args, meta, default=300):
    explicit = getattr(args, "dpi", None)
    saved = meta.get("dpi")
    value = int(explicit if explicit is not None else saved if saved is not None else default)
    if value <= 0:
        raise RuntimeError("--dpi 要正整数（收到 %r）" % value)
    return value


def photo_of(meta):
    """ep-meta.photo → 绝对路径；文件不在就报「img-to-crop 那一步的照片」。"""
    photo = meta.get("photo")
    if not photo or not os.path.isfile(photo):
        missing("photo（照片文件 %r）" % (photo,), "canvas img-to-crop")
    return photo


def face_aspect(gel):
    """gel{width_cm,height_cm} → 高宽比（Crop 框的比例校验用）。"""
    return float(gel["height_cm"]) / float(gel["width_cm"])


def crop_face_aspect(gel, preset=None):
    """Crop 框高宽比：自由尺寸预设返回 None（不锁比例），否则 face_aspect(gel)。

    preset 可以是预设本身，也可以是 ep-meta（其 "preset" 里带 free_crop）。"""
    p = preset if isinstance(preset, dict) else {}
    inner = p.get("preset") if isinstance(p.get("preset"), dict) else {}
    if p.get("free_crop") or inner.get("free_crop"):
        return None
    return face_aspect(gel)


def preview_size(document):
    """Crop 画板上预览图的 (Wp, Hp)。"""
    from . import document as wdoc
    return wdoc.photo_size(document)
