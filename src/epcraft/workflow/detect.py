#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""detect —— `crop detect`：在照片上自动找一个胶面框，放成 Crop 画板上的可编辑矩形。

这一步只做「检测 + 放框」，不裁、不建 02 - Lanes（spec `five-canvas-quad-rectification.md`）：

    读        ep-meta.photo（照片路径）、ep-meta.crop.stage1（上一轮的检测旗标）
    写        crop 图层（**一个**闭合矩形）+ ep-meta.crop{frame_px, stage1}
    不碰      photo 图层、02 - Lanes 及以后的所有画板

检测本身复用 stage 1（`gel_session.gel_face` 的「认胶面 + 按预设定形」），只是把结果换成原图 px
的四角（`crop.frame_from_stage1`），再按 img-to-crop 已经摆好的预览图坐标写成 pt
（`document.frame_to_pt`，photo 图 xf 的正变换 = `crop.read_frame` 的逆）。

框是用户可以在 app 里拖 / 转 / 等比缩放的；真正的裁切发生在 `canvas crop-to-lanes`
（它按**当前**的框重裁），所以这里只写框与 ep-meta。
"""
import contextlib
import io

from ..gel import crop as crop_geom
from ..gel import session as gel_session
from ..vc import control as vc_control
from ..figure import figure
from ..vc import file as vc_file
from . import config as wconfig
from . import document as wdoc


def detect_into(args, meta):
    """用 meta 里记的检测旗标跑一次检测（命令行显式旗标优先）。→ plan()"""
    ns = wconfig.merge_detect_args(args, meta)
    preset = wconfig.preset_of(ns, meta)
    image = wconfig.photo_of(meta)
    with contextlib.redirect_stdout(io.StringIO()):
        _png, ga, stage1 = gel_session.gel_face(image, preset, ns, wconfig.dpi(ns, meta))
    spec, crop = gel_session.crop_artboard(ns, preset, stage1)
    return {"spec": {"frame_px": spec["frame_px"], "photo_size": spec["photo_size"],
                     "preview_size": spec["preview_size"], "jpeg": spec["jpeg"]},
            "crop": crop, "stage1": stage1, "gel": ga, "preset": preset, "args": ns}


def frame_nodes(builder, document, frame_px, size0):
    """框 → 一个闭合 4 锚点矩形节点（名字 crop，颜色与 render 写的一致）。"""
    pts = wdoc.frame_to_pt(document, frame_px, size0)
    return vc_file.rect(builder, "crop", pts, figure.CROP_RGB, figure.CROP_W)


def apply_to_builder(builder, result):
    """把检测结果写进 builder：重建 crop 图层 + 合并 ep-meta。返回合并后的 ep-meta。"""
    document = builder["top"]["document"]
    old = wdoc.load_meta(document)
    preset, args = result["preset"], result["args"]
    gel = dict(wconfig.gel_of(preset, args.gel_lanes),
               width_cm=result["gel"]["width_cm"], height_cm=result["gel"]["height_cm"])
    fp = result["spec"]["frame_px"]
    live_frame, _errors = crop_geom.read_frame(document, old, wconfig.crop_face_aspect(gel, preset))
    same_frame = live_frame is not None and crop_geom.frame_delta(fp, live_frame, gel["width_cm"]) is None
    if not same_frame:
        node = frame_nodes(builder, document, fp, result["spec"]["photo_size"])
        wdoc.replace_layer_objects(builder, "crop", [node])
    crop = dict(old.get("crop") or {}, photo_size=list(result["spec"]["photo_size"]),
                stage1=wconfig.stage1_record(args, preset))
    recorded = crop.get("frame_px")
    if not recorded or crop_geom.frame_delta(fp, recorded, gel["width_cm"]) is not None:
        crop["frame_px"] = [list(p) for p in fp]
    meta = dict(old, crop=crop, gel=gel, gel_preset=preset.get("name", ""),
                preset=wconfig.preset_record(preset), dpi=wconfig.dpi(args, old))
    if meta != old:
        wdoc.set_meta(builder, meta)
    return not same_frame or meta != old


@wdoc.write_locked
def cmd_crop_detect(args):
    """`epcraft crop detect DOC`：读 ep-meta.photo，自动放一个可编辑的 Crop 框。"""
    path = wdoc.require_path(args.doc, "crop detect")
    client = wdoc.prepare_write(int(getattr(args, "port", None) or vc_control.default_port()), path)
    builder = wdoc.load_builder(path)
    wdoc.require_init(builder)
    meta = wdoc.load_meta(builder)
    image = wconfig.photo_of(meta)
    expected_sha = meta.get("photo_sha1") or (meta.get("crop") or {}).get("photo_sha1")
    if expected_sha and crop_geom.photo_sha1(image) != expected_sha:
        raise RuntimeError("照片内容已经改变 —— 先重新运行 `epcraft canvas img-to-crop`")
    if not _has_photo(builder["top"]["document"]):
        raise RuntimeError("Crop 画板上还没有预览图 —— 先跑 `epcraft canvas img-to-crop <照片> --doc %s`" % path)

    result = detect_into(args, meta)
    if tuple(int(v) for v in result["spec"]["preview_size"]) != wdoc.photo_size(builder["top"]["document"]):
        raise RuntimeError("Crop 画板上的预览图是 %s px，检测结果说 %s —— 先重跑 img-to-crop"
                           % (wdoc.photo_size(builder["top"]["document"]),
                              tuple(int(v) for v in result["spec"]["preview_size"])))
    if not apply_to_builder(builder, result):
        print("[i] Crop 框已是最新的（0 个改动）")
        return 0
    wdoc.commit_document(client, builder, path)
    fp = result["spec"]["frame_px"]
    if (result.get("preset") or {}).get("free_crop"):
        action = "拖 / 转 / 调宽高都行（自由尺寸，长宽比随意），"
    else:
        action = "拖 / 转 / 等比缩放它，"
    print("[i] Crop 框已放在原图 px (%.1f, %.1f)–(%.1f, %.1f)（%d dpi）：在 VectorCraft 里%s"
          % (fp[0][0], fp[0][1], fp[2][0], fp[2][1], wconfig.dpi(result.get("args"), meta), action))
    print("    然后跑 `epcraft canvas crop-to-lanes %s`" % path)
    return 0


def _has_photo(document):
    lay = vc_file.layer_by_name(document, "photo")
    return any(n["kind"].get("type") == "image" and n.get("name") == "photo"
               for n in (vc_file.lay_children(lay) if lay else []))
