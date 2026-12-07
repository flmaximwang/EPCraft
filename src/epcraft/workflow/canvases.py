#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""canvases —— 画板之间的两个「创建」过渡：`canvas init-canvas` 与 `canvas img-to-crop`。

    canvas init-canvas DOC        离线建一份含五个空画板的新文档（**不启动 app**、拒绝覆盖）
    canvas img-to-crop IMAGE --doc DOC
                                  把照片放到 Crop 画板（要求该文档**已在标签页打开**）

两者的写集就是 spec `five-canvas-quad-rectification.md` §3.2 的前两行：

    init-canvas   五个画板（Crop / Lanes / Transformation / Figure / Profiles，按这个顺序）
                  + 全部 workbench.LAYERS + 空 ep-meta；不碰任何画板内容；离线
    img-to-crop   photo 图层 + Crop 画板 rect + ep-meta{photo, photo_sha1, gel, preset, dpi}；
                  **不碰** crop 框（那是 `crop detect` 的事）、也不碰其它画板

init-canvas 不再像旧的 `workflow init-canvas` 那样顺手把 app 拉起来（spec §2 决策 2）：它把文档写出来，
打印一句「跑 epcraft launch 打开它」就结束。img-to-crop 反过来要求 app 已经在跑、这份文档已经在
标签页里 —— 用户可能同时开着好几张图，静默 open 会把照片写进另一个标签页（spec §5.3）。
"""
import os

from ..figure import figure
from ..vc import control as vc_control
from ..vc import file as vc_file
from ..figure import workbench
from ..gel import crop as crop_geom
from ..gfx.magick import identify
from . import config as wconfig
from . import document as wdoc
from . import layout


# ---------------------------------------------------------------- init-canvas

@wdoc.write_locked
def cmd_init_canvas(args):
    """`epcraft canvas init-canvas DOC`：建五个空画板 + 全部图层 + 空 ep-meta。离线。"""
    path = os.path.abspath(args.doc)
    if os.path.lexists(path):
        raise RuntimeError("文档已存在：%s —— init-canvas 不覆盖（换个文件名，或删掉它再建）" % path)
    parent = os.path.dirname(path)
    if not os.path.isdir(parent):
        raise RuntimeError("目录不存在：%s" % parent)
    dpi = wconfig.dpi(args, {})
    builder = vc_file.new_doc(os.path.splitext(os.path.basename(path))[0])
    document = builder["top"]["document"]
    workbench.make_layers(builder)

    # 画板顺序固定（文件里的顺序即编号 01–05）：左列 Crop → Lanes → Transformation → Figure
    # 竖排，Profiles 贴在左列最宽画板右侧；尺寸都用 DEFAULT_SIZE（pt）
    rects = layout.layout_rects({name: layout.DEFAULT_SIZE for name in layout.BOARDS})
    for name in layout.BOARDS:
        vc_file.add_artboard(builder, name, *rects[name])

    vc_file.lay_children(vc_file.layer_by_name(document, wdoc.META_LAYER)).append(vc_file.text(
        builder, wdoc.META_NAME, 0.0, layout.DEFAULT_SIZE[1] + 12.0, "{}", size=4, justify="Left"))
    meta = {"dpi": dpi}
    if getattr(args, "pipeline_photo", None):
        meta["pipeline_photo"] = args.pipeline_photo
    wdoc.set_meta(builder, meta)
    try:
        wdoc.commit_document(None, builder, path, create=True)
    except FileExistsError:
        raise RuntimeError("文档已存在：%s —— init-canvas 不覆盖" % path) from None
    print("建好五个空画板：%s（%s）" % (" / ".join(layout.BOARDS), path))
    print("下一步：`epcraft launch %s` 打开它，再跑 `epcraft canvas img-to-crop <照片> --doc %s`" % (path, path))
    return 0


# ---------------------------------------------------------------- img-to-crop

@wdoc.write_locked
def cmd_img_to_crop(args):
    """`epcraft canvas img-to-crop IMAGE --doc DOC`：照片 → Crop 画板（要求文档已在标签页打开）。"""
    path = wdoc.require_path(args.doc, "img-to-crop")
    image = os.path.abspath(args.image)
    if not os.path.isfile(image):
        raise RuntimeError("照片找不到：%s" % image)
    port = int(getattr(args, "port", None) or vc_control.default_port())
    client = wdoc.prepare_write(port, path, require_tab_open=True)
    builder = wdoc.load_builder(path)
    document = builder["top"]["document"]
    wdoc.require_init(builder)
    old = wdoc.load_meta(document)
    detect_args = wconfig.merge_detect_args(args, old)
    preset = wconfig.preset_of(detect_args, old)
    dpi = wconfig.dpi(args, old)
    lane_count = detect_args.gel_lanes if detect_args.gel_lanes is not None else preset["lane_count"]
    if lane_count < 1:
        raise ValueError("--gel-lanes 要正整数")
    width = lane_count * preset["lane_pitch_cm"] if detect_args.gel_lanes is not None else preset["width_cm"]
    if preset.get("height_cm") is None:
        height = None                    # 自由尺寸预设：高由 Crop 框的实际比例定
    else:
        height = preset["height_cm"] - preset.get("trim_top_cm", 0) - preset.get("trim_bottom_cm", 0)
    if width <= 0 or (height is not None and height <= 0):
        raise ValueError("可见胶面宽高必须为正数")
    gel = dict(wconfig.gel_of(preset, lane_count), width_cm=width)
    if height is not None:
        gel["height_cm"] = height
    photo_sha1 = crop_geom.photo_sha1(image)
    size0 = list(identify(image))
    crop = dict(old.get("crop") or {})
    same_image = (old.get("photo_sha1", crop.get("photo_sha1")) == photo_sha1
                  and crop.get("photo_size") == size0)
    try:
        wdoc.photo_node(document)
    except RuntimeError:
        same_image = False
    if not same_image:
        jpeg, psize, _k = crop_geom.preview(image)
        place = wdoc.crop_placement(size0, psize)
        key, w, h = vc_file.add_image(builder, jpeg, "image/jpeg")
        if (w, h) != psize:
            raise RuntimeError("预览 JPEG 是 %dx%d px，preview() 说 %r" % (w, h, psize))
        img = vc_file.image(builder, "photo", key, w, h,
                            place["image_xf"][4], place["image_xf"][5], place["image_xf"][0])
        wdoc.replace_layer_objects(builder, "photo", [img])
        wdoc.set_board_rect(builder, "Crop", place["artboard"])
        layout.reflow(builder)
    crop.update(photo_size=size0, photo_sha1=photo_sha1,
                stage1=wconfig.stage1_record(detect_args, preset))
    meta = dict(old, dpi=dpi, photo=image, photo_sha1=photo_sha1, gel=gel,
                gel_preset=preset.get("name", ""), preset=wconfig.preset_record(preset), crop=crop)
    meta.pop("pipeline_photo", None)
    if same_image and meta == old:
        print("[i] Crop 照片已是最新的（0 个改动）")
        return 0
    wdoc.set_meta(builder, meta)
    wdoc.commit_document(client, builder, path)

    h_txt = "自由高" if height is None else "%.2f cm" % height
    print("照片 %s 已放到 Crop 画板（%d dpi；%d 道 × %.3f cm，胶面 %.2f×%s）"
          % (os.path.basename(image), dpi, lane_count, float(preset["lane_pitch_cm"]),
             float(width), h_txt))
    print("下一步：`epcraft crop detect %s`（自动放框），或在 VectorCraft 里手工摆 Crop 框然后"
          "跑 `epcraft canvas crop-to-lanes %s`" % (path, path))
    return 0


# ---------------------------------------------------------------- 给 pipeline 复用

def init_canvas(args, out=None):
    """pipeline 的 init-canvas 阶段：target 是照片、--out 定文档路径。"""
    args = _with_doc(args, out)
    return cmd_init_canvas(args)


def _with_doc(args, doc):
    import argparse
    ns = argparse.Namespace(**vars(args))
    ns.doc = doc
    return ns
