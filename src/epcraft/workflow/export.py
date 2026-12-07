#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""export / import —— 顶层 I/O：按画板导出 PNG / JSON，或把 JSON 写回一块画板（spec §8）。

    export DOC --canvas {crop,lanes,transform,profile,figure,all} [--format png|json] [--out PATH]
    import DOC --canvas {crop,lanes} --input PATH

PNG（`--format png`，默认）
    --canvas figure    → `<stem>.png`（+ `<stem>.mw.json`，报告从活文档重算、**不改文档**）
    --canvas crop|lanes|transform|profile → `<stem>.<canvas>.png`
    --canvas all       → 上面四张 + `<stem>.png`，再写报告；`--out DIR` 时都写进那个目录
    `--dpi` 缺省：figure = 300，其它画板 = ep-meta.dpi；显式 --dpi 对全部 PNG 都生效。

JSON（`--format json`，只收 crop / lanes）
    crop   → 活文档的 frame_px（从 Crop 图层解析，不读磁盘旧值）+ ep-meta.crop + dpi
    lanes  → `figure/workbench_io.py` 的版本化快照（`schema: "ep-craft-workbench-lanes"`）

`import` 只认 crop / lanes，严格全有或全无，写回后存盘，**不跑下游**、不自动 sync；
结束时告诉用户下一步该跑哪个 `canvas …`（spec §8）。crop 的写回先校验（目标照片尺寸、角点、
预设比例），全部通过才经 `document.commit_document` 原子替换；lanes 的写回走活文档的
一个撤销组（`figure/workbench_io.plan_import` + `vc.sync`），不触下游。

输出保护（一次校验完再写）：`--out` / 默认输出不能是指向命令读的文件的别名（文档、原照片、
导入 JSON；realpath 与 `os.path.samefile` 两道，硬链接同样拒绝）、不能是目录、父目录必须已存在
（绝不隐式建目录）；`all` 的五张 PNG 与报告也互不为别名。
"""
import filecmp
import json
import os
import tempfile

from ..gel import crop as crop_geom
from ..gel import profiles
from ..gel import session as gel_session
from ..figure import figure
from ..figure import workbench_io
from ..vc import control as vc_control
from ..vc import file as vc_file
from ..vc import sync as sync_exec
from . import config as wconfig
from . import document as wdoc
from . import versions


PNG_SUFFIX = ".png"
JSON_SUFFIX = ".json"
CANVAS_BOARD = {"figure": "Figure", "lanes": "Lanes", "transform": "Transformation",
                "profile": "Profiles", "crop": "Crop"}
PNG_ORDER = ("figure", "crop", "lanes", "transform", "profile")


# ---------------------------------------------------------------- 路径保护

def _abs_doc(doc):
    path = os.path.abspath(doc)
    if not os.path.isfile(path):
        raise RuntimeError("找不到 %s" % path)
    return path


def _out_dir(out):
    if out is None:
        return None
    target = os.path.abspath(out)
    if not os.path.isdir(target):
        raise ValueError("--out 对 --canvas all 要给**已存在的目录**（%s 不是目录）" % target)
    return target


def _board_index(client, name):
    boards = (client.inspect(0) or {}).get("artboards") or []
    hits = [i for i, ab in enumerate(boards) if ab.get("name") == name]
    if not hits:
        raise RuntimeError("文档里没有叫 %r 的画板；现有画板：%s"
                           % (name, [ab.get("name") for ab in boards] or "（无）"))
    if len(hits) > 1:
        raise RuntimeError("文档里有 %d 个叫 %r 的画板，无法确定导出哪一个" % (len(hits), name))
    return hits[0]


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, path)
    return path


def _report(document, blobs, args=None, model=None, calibrated=True, sample_fresh=True):
    """按当前活文档重算分析 → 报告 v2 dict（**不改文档**）。

    检峰边距与 transform-to-profile 同一口径（`config.peak_margins`）：pipeline 一路带下来的
    显式 `--top/--bottom-margin` 优先，其次 ep-meta.peak_margins，最后默认值 —— 否则导出时重算
    会把 `transform-to-profile` 刚写好的报告按默认边距改写（spec peak-detection-margins §4.2）。

    `calibrated=False`（marker band 线的映射版本过期）→ 照出报告但不拿旧 y 做 MW 标定：
    走 `profiles.analyze` 既有的「0 条标定线」路径（`mw_kda: null`），报告结构不变。
    """
    if model is None:
        model, _notes = wdoc.model_from(document)
    _gel, png = wdoc.gel_png(document, blobs)
    if vc_file.transformed_gel_node(document) is None:
        raise RuntimeError("03 - Transformation 缺 transformed gel —— 先跑 `epcraft canvas lanes-to-transform`")
    _tgel, t_png = wdoc.transformed_gel_png(document, blobs)
    top_cm, bottom_cm = wconfig.peak_margins(args, model["meta"])
    report = gel_session.mark_low_confidence(
        model, profiles.analyze(versions.calibration_model(model, calibrated),
                                png, [None] * len(model["lanes"]),
                                overrides=(model["meta"].get("peak_overrides")
                                           if sample_fresh else None),
                                transformed_png=t_png,
                                top_margin_cm=top_cm, bottom_margin_cm=bottom_cm))
    names = model["meta"].get("lane_names") or []
    return dict(report, lanes=[dict(ln, label=names[ln["lane"] - 1] if ln["lane"] - 1 < len(names) else None)
                               for ln in report["lanes"]])


def _face_aspect(meta):
    """ep-meta.gel → 胶面高宽比（自由尺寸预设 / 没有 / 不合法 → None，交给 read_frame 只查矩形）。

    自由尺寸预设（preset.free_crop）不锁比例：export --canvas crop / import --canvas crop
    都接受用户拉出的任意合法矩形。"""
    if ((meta or {}).get("preset") or {}).get("free_crop"):
        return None
    gel = (meta or {}).get("gel") or {}
    try:
        width, height = float(gel["width_cm"]), float(gel["height_cm"])
    except (KeyError, TypeError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    return height / width


def _dpi(args, meta):
    """`--dpi` 缺省：figure 300，其它画板 ep-meta.dpi；显式值必须正整数。"""
    explicit = getattr(args, "dpi", None)
    if explicit is not None:
        dpi = int(explicit)
        if dpi <= 0:
            raise ValueError("--dpi 要正整数（收到 %r）" % explicit)
        return dpi
    return int((meta or {}).get("dpi") or 300)


def _dpi_for(canvas_name, args, meta):
    """四个 DPI 口径的唯一入口：figure 缺省 300，其它画板缺省 ep-meta.dpi。"""
    return _dpi(args, meta) if getattr(args, "dpi", None) is not None else (
        300 if canvas_name == "figure" else int((meta or {}).get("dpi") or 300))


# ---------------------------------------------------------------- crop JSON

def crop_snapshot(document, meta):
    """活文档的 Crop 快照：ep-meta.crop + 从 Crop 图层解析出的 frame_px + dpi。

    框从**活文档**读（用户刚拖过、还没存盘的也算），不信任 ep-meta.crop.frame_px 的旧值；
    有任何读回错误就抛错，调用方不会写出半份 JSON。"""
    frame, errs = crop_geom.read_frame(document, meta, _face_aspect(meta))
    if errs:
        raise RuntimeError("Crop 画板有 %d 处要改（什么都没写）：\n- %s" % (len(errs), "\n- ".join(errs)))
    if frame is None:
        raise RuntimeError("读不到 Crop 裁切框 —— 先跑 `epcraft crop detect` 或在 VectorCraft 里放好它")
    corners = [[float(x), float(y)] for x, y in frame]
    crop = dict((meta or {}).get("crop") or {}, frame_px=corners)
    return {"schema": "ep-craft-crop-frame", "version": 1,
            "crop": crop, "frame_px": corners,
            "dpi": int((meta or {}).get("dpi") or 0) or None}


def crop_shape_errors(frame, face_aspect=None):
    """四个角点能不能当裁切框（矩形、不翻转、边长 > 0、按预设比例）—— 复用 `gel/crop._shape_errors`。"""
    return crop_geom._shape_errors(frame, face_aspect)


def _crop_frame(data, meta):
    """crop JSON → (frame_px, photo_size, dpi 或 None)。严格校验，任何一处不对都不改东西。

    校验范围：JSON 形状 / 四角 / `photo_size`（必须与目标文档一致）/ 角点在照片内 / 与预设
    `ep-meta.gel` 的高宽比一致 / dpi 正数。"""
    if not isinstance(data, dict):
        raise RuntimeError("Crop 导出必须是一个 JSON 对象（收到 %s）" % type(data).__name__)
    frame = data.get("frame_px") or (data.get("crop") or {}).get("frame_px")
    if not isinstance(frame, list) or len(frame) != 4:
        raise RuntimeError("Crop 导出里没有 frame_px（要 4 个角点）")
    try:
        frame = [[float(x), float(y)] for x, y in frame]
    except (TypeError, ValueError):
        raise RuntimeError("Crop 导出的 frame_px 不是 4 对数字：%r" % (frame,))
    size0 = (data.get("crop") or {}).get("photo_size") or (meta.get("crop") or {}).get("photo_size")
    if not isinstance(size0, (list, tuple)) or len(size0) != 2:
        raise RuntimeError("Crop 导出里没有 photo_size（不知道预览图怎么映回原图 px）")
    size0 = [int(size0[0]), int(size0[1])]
    if size0[0] <= 0 or size0[1] <= 0:
        raise RuntimeError("Crop 导出的 photo_size 不是正数：%r" % (size0,))
    target_size = (meta.get("crop") or {}).get("photo_size")
    if target_size and [int(target_size[0]), int(target_size[1])] != size0:
        raise RuntimeError("Crop 导出的照片尺寸 %dx%d 与目标文档的 %dx%d 不一致 —— 这是另一张照片的框"
                           % (size0[0], size0[1], int(target_size[0]), int(target_size[1])))
    errs = crop_shape_errors(frame, _face_aspect(meta))
    if errs:
        raise RuntimeError("Crop 导出不合法（什么都没改）：\n- %s" % "\n- ".join(errs))
    tol = 0.5
    outside = [p for p in frame if not (-tol <= p[0] <= size0[0] + tol and -tol <= p[1] <= size0[1] + tol)]
    if outside:
        raise RuntimeError("Crop 导出的角点超出照片范围 0..%d × 0..%d：%r"
                           % (size0[0], size0[1], outside))
    dpi = data.get("dpi")
    if dpi is not None and (type(dpi) is not int or dpi <= 0):
        raise RuntimeError("Crop 导出的 dpi 要正整数（收到 %r）" % (dpi,))
    return frame, size0, dpi


# ---------------------------------------------------------------- export

def _targets(canvas_name, out, path, stem):
    """→ [(画板名, PNG 路径)], 报告路径或 None。`all` 的 --out 必须是已存在的目录。"""
    base = os.path.basename(stem)
    if canvas_name == "all":
        target_dir = _out_dir(out) or os.path.dirname(path)
        targets = [(name, os.path.join(target_dir, base + (PNG_SUFFIX if name == "figure"
                                                           else "." + name + PNG_SUFFIX)))
                   for name in PNG_ORDER]
        return targets, os.path.join(target_dir, base + ".mw.json")
    default = stem + (PNG_SUFFIX if canvas_name == "figure" else "." + canvas_name + PNG_SUFFIX)
    target = os.path.abspath(out) if out else default
    report = os.path.join(os.path.dirname(path), base + ".mw.json") if canvas_name == "figure" else None
    return [(canvas_name, target)], report


@wdoc.write_locked
def cmd_export(args):
    """`epcraft export DOC --canvas … [--format png|json]`。"""
    path = _abs_doc(args.doc)
    canvas_name = getattr(args, "canvas_name", "figure")
    fmt = getattr(args, "format", "png")
    background = getattr(args, "background", "white")
    out = getattr(args, "out", None)
    port = int(getattr(args, "port", None) or vc_control.default_port())
    stem = os.path.splitext(path)[0]
    if fmt == "json" and canvas_name not in ("crop", "lanes"):
        raise ValueError("--format json 只支持 crop / lanes（transform / figure / profile / all 导出的是 PNG）")
    if getattr(args, "dpi", None) is not None:
        _dpi(args, {})

    builder = wdoc.load_builder(path)
    meta = wdoc.load_meta(builder)
    photo = meta.get("photo")
    inputs = [path, photo]

    if fmt == "json":
        client, document, _blobs = wdoc.live_document(port, path)
        live_meta = wdoc.load_meta(document)
        inputs.append(live_meta.get("photo"))
        if canvas_name == "crop":
            data = crop_snapshot(document, live_meta)
            target = os.path.abspath(out) if out else stem + ".crop" + JSON_SUFFIX
            wdoc.check_outputs([target], inputs)
            _write_json(target, data)
            print("[i] 写出 Crop 框 %s（%s dpi）" % (target, data["dpi"] or "—"))
            return 0
        model, notes = wdoc.model_from(document)
        for n in notes:
            print("[i] %s" % n)
        data = workbench_io.build_export(document, model)
        data["doc"] = path
        target = os.path.abspath(out) if out else stem + ".lanes" + JSON_SUFFIX
        wdoc.check_outputs([target], inputs)
        _write_json(target, data)
        print("[i] 写出 %d 条泳道、%d 条 marker 带 → %s"
              % (len(data["lanes"]), len(data["bands"]), target))
        return 0

    client, document, blobs = wdoc.live_document(port, path)
    live_meta = wdoc.load_meta(document)
    inputs.append(live_meta.get("photo"))
    targets, report_path = _targets(canvas_name, out, path, stem)
    # 版本与画板新鲜度先查（只读）：要导的 Figure / Profiles 必须画在**当前**这张拉直图上，
    # 否则导出的是一份「新报告 + 旧画板」的成品。旧工程没有 lane_mapping → 全部跳过。
    model, state, calibrated, sample_fresh = None, None, True, True
    if (report_path or canvas_name in ("figure", "profile", "all")) \
            and versions.enabled(live_meta):
        model, notes = wdoc.model_from(document)
        for n in notes:
            print("[i] %s" % n)
        state = versions.require_transform(document, model, blobs, path)
        versions.require_boards(document, model, blobs, state, canvas_name, path)
        no_marker = bool(model["meta"].get("no_marker"))
        calibrated = (not no_marker) and (state is None or versions.marker_ok(model["meta"], state["version"]))
        if not no_marker and not calibrated:
            print("[!] marker band 线不是在当前映射上检的（%s ≠ %s）：导出的报告不带 MW 标定"
                  "（mw_kda 为 null）；重跑 `epcraft transform marker-band-detect %s` 可恢复"
                  % (versions.short(model["meta"].get("marker_mapping_version")),
                     state["version"], path))
        sample_fresh = state is None or versions.sample_ok(model["meta"], state["version"])
        if not sample_fresh and (model["meta"].get("peak_overrides") or None):
            print("[!] 样品带手工刻度是在旧映射上标的（%s ≠ %s）：导出的报告不采用（刻度保留可见）；"
                  "重跑 `epcraft transform sample-band-detect %s` 或加 --reset-peaks 清空"
                  % (versions.short(model["meta"].get("sample_mapping_version")),
                     state["version"], path))
    # 先把所有输出路径与报告一次校验完（任何一处不合法都不开始导图）。
    wdoc.check_outputs([t for _n, t in targets] + ([report_path] if report_path else []), inputs)
    # 报告也要在写任何 PNG 之前算好：缺 Workbench / 胶面图时直接失败，不留半套输出。
    report = (_report(document, blobs, args, model=model, calibrated=calibrated,
                      sample_fresh=sample_fresh) if report_path else None)
    changed = 0
    with wdoc.active_tab(client, path):
        indexes = [(name, target, _board_index(client, CANVAS_BOARD[name])) for name, target in targets]
        for name, target, idx in indexes:
            dpi = _dpi_for(name, args, live_meta)
            with tempfile.TemporaryDirectory(dir=os.path.dirname(target)) as directory:
                staged = os.path.join(directory, os.path.basename(target))
                w, h, got = client.export_png(staged, idx, dpi, background=background)
                if not os.path.isfile(target) or not filecmp.cmp(staged, target, shallow=False):
                    os.replace(staged, target)
                    changed += 1
            print("[i] %s（画板 %s，%d×%d px，%d dpi）" % (target, CANVAS_BOARD[name], w, h, round(got)))
    if report_path:
        from ..gel.mw import write_v2
        if write_v2(report, report_path):
            changed += 1
            print("[i] 写出报告 %s" % report_path)
    print("[i] 导出 %d 张：%s（%d 个改动）"
          % (len(targets), "、".join(os.path.basename(t) for _, t in targets), changed))
    return 0


# ---------------------------------------------------------------- import

@wdoc.write_locked
def cmd_import(args):
    """`epcraft import DOC --canvas {crop,workbench} --input PATH`：严格校验后写回，不跑下游。"""
    path = _abs_doc(args.doc)
    canvas_name = args.canvas_name
    input_path = os.path.abspath(args.input)
    if not os.path.isfile(input_path):
        raise RuntimeError("找不到导入文件 %s" % input_path)
    builder = wdoc.load_builder(path)
    meta = wdoc.load_meta(builder)
    photo = os.path.abspath(meta["photo"]) if meta.get("photo") else None
    for src in (path, photo):
        if src and wdoc.same_file(input_path, src):
            raise ValueError("--input 不能指向目标文档或原照片 %s（它会被当成 JSON 读）" % src)
    try:
        with open(input_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except ValueError as e:
        raise ValueError("导入文件不是合法 JSON：%s（%s）" % (input_path, e))
    port = int(getattr(args, "port", None) or vc_control.default_port())

    if canvas_name == "crop":
        return _import_crop(path, port, data)

    client = wdoc.prepare_write(port, path)
    with wdoc.active_tab(client, path):
        document = client.document_json()
    model, notes = wdoc.model_from(document)
    for n in notes:
        print("[i] %s" % n)
    clean = workbench_io.validate_export(data, model)
    ops, _merged, lines, warns = workbench_io.plan_import(document, model, clean)
    for w in warns:
        print("[!] %s" % w)
    for line in lines:
        print("[i] %s" % line)
    if ops:
        with wdoc.active_tab(client, path):
            done = sync_exec.apply_ops_live(client, ops, document, label="epcraft import lanes")
            print("[i] 已写入：%s（一个撤销步「epcraft import lanes」，⌘Z 可整体撤回）"
                  % sync_exec.describe(done))
            client.save(path)
    else:
        print("[i] 文档已经是最新的（0 个改动）")
    print("[i] 没跑下游：需要的话再跑 `epcraft lanes lane-label %s` / "
          "`epcraft canvas lanes-to-transform %s`" % (path, path))
    return 0


def _import_crop(path, port, data):
    """crop JSON → 换掉 crop 图层的框 + ep-meta.crop：校验通过后经 commit_document 原子替换。"""
    client = wdoc.prepare_write(port, path)
    builder = wdoc.load_builder(path)
    wdoc.require_init(builder)
    document = builder["top"]["document"]
    meta = wdoc.load_meta(document)
    frame, size0, dpi = _crop_frame(data, meta)
    pts = wdoc.frame_to_pt(document, frame, size0)
    node = vc_file.rect(builder, "crop", pts, figure.CROP_RGB, figure.CROP_W)
    wdoc.replace_layer_objects(builder, "crop", [node])
    crop = dict(meta.get("crop") or {}, frame_px=frame, photo_size=size0)
    patch = {"crop": crop}
    if dpi:
        patch["dpi"] = dpi
    meta.update(patch)
    wdoc.set_meta(builder, meta)
    wdoc.commit_document(client, builder, path)
    print("[i] 已写回 Crop 框（%.1f, %.1f）–（%.1f, %.1f）原图 px"
          % (frame[0][0], frame[0][1], frame[2][0], frame[2][1]))
    print("下一步：`epcraft canvas crop-to-lanes %s`" % path)
    return 0
