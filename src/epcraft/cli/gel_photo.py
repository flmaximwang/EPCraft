#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gel_photo.py —— `epcraft` CLI 入口：公开命令树、错误边界、crop probe 与 Crop 画板读回。

命令树按 `docs/specs/canvas-pipeline.md` §4 注册在 `.canvas`（参数）与 `.stages`（阶段实现）；
本文件只保留三件事：

    build_parser / main   唯一的公开 parser，业务错误收成一行 `[!] …` 并返回 2
    crop probe            离线探测：胶面、按加样孔定的泳道、每道叫出的带、marker 道前 N 名；不写文件
    私有读回助手          _read_all / _doc_meta / _peak_summary 等，供 workflow 与回归测试共用

旧扁平命令（render / sync / edit / export，以及 figure|workbench|crop|profile 的 sync 等）已按
spec §9 删除，不保留别名；旧 render 上已经去掉的参数改挂在 pipeline 上，给了仍报同一句提示。

坐标约定
    - 照片：「自动定向（-auto-orient）后」的原图像素；分析用缩略图（默认长边 700）找胶，几何量按比例回到原图。
    - 角度是 magick 的 `-rotate` 语义（正数 = 顺时针），与 geometry.rotate_pt() 同一套矩阵。
    - stage 1 之后一律是胶面 cm（原点 = 胶面左上角，y 向下）；文档里是 pt（1 cm = 72/2.54 pt）。
"""
import argparse
import os
import sys


from ..gel import crop
from ..figure import figure
from ..gel import session as gel_session
from ..gel import profiles
from ..vc import file as vc_file
from ..figure import workbench
from .doctor import cmd_doctor

# 已经去掉的参数 → 用什么代替（V6；给了就报这一句，不静默忽略）
REMOVED = {
    "--keep-lanes": "--trim-lanes（反过来写：要从 Figure 拿掉的泳道号），或在 VectorCraft 的 trimmed 图层里给那条泳道画一条短线（trim 标记）",
    "--svg": "fig.vectorcraft 本身就是矢量文档；要 SVG 就在 VectorCraft 里 File → Export",
    "--no-editor": "不再写 HTML 编辑器；编辑在 VectorCraft 里做",
    "--debug": "检测结果都在 fig.vectorcraft 的 Workbench 画板上（lanes / window / marker bands / sample bands / analysis 图层）",
    "--record": "探测记录就是 Workbench 上的线（加 ep-meta）；数值在 fig.mw.json 里",
    "--pair-force": "带与 MW 现在按 y 顺序直接对应（第 k 条带 = 第 k 个 MW），不再有「强制配对」；要改就在 Workbench 上改 band <MW> 线，然后 sync",
    "--marker-policy": "marker 泳道被 trim 时只用来标定、不画标签（固定行为）",
    "--margin-frac": "页边由 Figure 的页面规则自动推导",
    "--outline": "文字样式在 VectorCraft 里改",
    "--no-outline": "文字样式在 VectorCraft 里改",
    "--font": "字体在 VectorCraft 里改（默认 Arial）",
    "--mw-method": "MW 一律在相邻两条 marker 带之间做两点插值，没有可选方法（禁止全局拟合）",
    "--splice-gap-cm": "拼缝固定 0.15 cm",
}
_FLAG_ONLY = ("--svg", "--no-editor", "--pair-force", "--no-outline")


def _doc_meta(document):
    """ep-meta 文字对象的 JSON（读不出 → {}；from_document 会为此另记提示）。"""
    try:
        return vc_file.doc_meta(document)[1] or {}
    except RuntimeError:
        return {}


def _wb_items(err):
    """WorkbenchError → 条目列表（「Workbench 有 N 处要改」那种拆成条；别的整条算一项）。"""
    msg = str(err)
    head, sep, rest = msg.partition("：\n- ")
    if sep and head.startswith("Workbench 有 "):
        return rest.split("\n- ")
    return [msg]


def _read_all(dj, blobs, dpi):
    """活文档 → (模型, 提示, 裁切结果)：Workbench 与 Crop 画板一起读，错误一次全列出、什么都不动。

    裁切结果 = _crop_sync 的返回，另加 "png"：要分析的胶面图（重新裁过的，或文档里嵌着的那张）。"""
    gel = vc_file.gel_node(dj)
    try:
        model, notes = workbench.from_document(dj)
        errs = []
    except workbench.WorkbenchError as e:
        if gel is None:
            raise                                        # 连胶面图都没有：Crop 画板无从读起
        model, notes, errs = None, [], _wb_items(e)
    meta = model["meta"] if model else _doc_meta(dj)
    w, h = gel["kind"]["width"], gel["kind"]["height"]
    frame, cerrs = crop.read_frame(dj, meta, h / float(w))
    errs += ["Crop：%s" % e for e in cerrs]
    old_fp = (meta.get("crop") or {}).get("frame_px")
    delta = crop.frame_delta(old_fp, frame, w * 2.54 / dpi) if frame is not None and old_fp else None
    if frame is not None and not old_fp:
        errs.append("Crop：ep-meta 里没有 crop.frame_px（不是本 skill 写的 Crop 画板？）—— 重新 render")
    if delta is not None:
        errs += ["Crop：%s" % e for e in _photo_errors(meta)]
    if errs:
        raise workbench.WorkbenchError("Workbench 有 %d 处要改（什么都没动）：\n- %s" % (len(errs), "\n- ".join(errs)))
    png = blobs[gel["kind"]["key"]]
    cs = _crop_sync(dj, meta, frame, delta, gel, png, dpi)
    return model, notes + cs["notes"], dict(cs, png=cs["png"] or png)


def _photo_errors(meta):
    """重新裁切要读原图：ep-meta.photo 在、sha1 与 render 时一致 → []；否则一条错（不带 Crop： 前缀）。"""
    photo = meta.get("photo")
    if not photo or not os.path.isfile(photo):
        return ["照片 %s 找不到 —— 把原照片放回去，或重新 render" % photo]
    if crop.photo_sha1(photo) != (meta.get("crop") or {}).get("photo_sha1"):
        return ["照片 %s 换过了（sha1 与 render 时不同）—— 把原照片放回去，或重新 render" % photo]
    return []


def _gel_image_ids(document, gel):
    """用胶面图那个 images key 的所有图片 id：Workbench 的 gel 在前，再是 Figure 每个胶段里的。"""
    key = gel["kind"]["key"]
    lay = vc_file.layer_by_name(document, "gel")
    return [gel["id"]] + [n["id"] for _l, n in vc_file.walk({"layers": [lay]})
                          if n["kind"].get("type") == "image" and n["kind"].get("key") == key
                          and n["id"] != gel["id"]]


def _crop_sync(document, meta, frame, delta, gel, png, dpi):
    """Crop 画板这一步（crop-artboard spec §6、§7）→ {"png", "ops", "crop", "lines", "notes"}。

    - 框动过（delta 不是 None；照片已由 _photo_errors 核过）：按新框从原图重新裁 → png = 新胶面图
      （像素尺寸不变），ops = [relink]，crop = 新的 ep-meta.crop。
    - 框没动 → 全空（幂等）。
    - 没有 Crop 画板（frame 是 None 且没报错 = 旧文档）：照片还在且按默认参数重跑 stage 1 能裁出
      文档里那张胶面图 → ops = [backfill]、crop = 补写的 ep-meta.crop；否则一条提示，照旧 sync。"""
    out = {"png": None, "ops": [], "crop": None, "lines": [], "notes": []}
    wpx, hpx = gel["kind"]["width"], gel["kind"]["height"]
    width_cm, height_cm = wpx * 2.54 / dpi, hpx * 2.54 / dpi     # 正好回到原来的像素尺寸
    photo = meta.get("photo")
    old = meta.get("crop") or {}
    if frame is not None:
        if delta is None:
            return out
        from ..gfx.geometry import load_dims_after
        ang, box = crop.stage1_from_frame(frame, old["photo_size"], lambda a: load_dims_after(photo, a)[1],
                                          hpx / float(wpx))
        new = crop.crop_face(photo, ang, box, width_cm, height_cm, dpi)
        if vc_file.png_size(new) != (wpx, hpx):
            raise RuntimeError("重新裁出的胶面图 %dx%d px，文档里的是 %dx%d —— 不该发生；重新 render"
                               % (vc_file.png_size(new) + (wpx, hpx)))
        out["png"] = new
        out["ops"] = [{"op": "relink", "ids": _gel_image_ids(document, gel), "png": new}]
        out["crop"] = dict(old, frame_px=[list(p) for p in frame])   # 不取整：下次读回要严格相等
        mm = lambda v: ("%+.2f" % (v if abs(v) >= 0.005 else 0.0)).replace("-", "−")   # noqa: E731（不出 −0.00）
        out["lines"] = ["裁切框：转 %s°，移 %s/%s cm，宽 ×%.3f（重新裁了胶面图）"
                        % (mm(delta["angle_deg"]), mm(delta["dx_cm"]), mm(delta["dy_cm"]), delta["scale"])]
        return out

    # ---- 旧文档：补上 Crop 画板
    if not photo or not os.path.isfile(photo):
        out["notes"].append("旧文档没有 Crop 画板（照片 %s 不在了）；要调裁切就重新 render" % photo)
        return out
    args = gel_session.default_detect_args()
    preset = {"name": meta.get("gel_preset", ""), "width_cm": round(width_cm, 2), "height_cm": round(height_cm, 2),
              "trim_top_cm": 0.0, "trim_bottom_cm": 0.0, "anchor": "bottom",
              "lane_pitch_cm": 0.0, "lane_count": 0}      # 宽高 = 胶面 cm（预设一般只到 0.01 cm）；孔距这里用不上
    import contextlib
    import io
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            _png, _ga, st = gel_session.gel_face(photo, preset, args, dpi)
        # 旧文档的胶面图是没有 +repage 的旧版裁的：把框挪到它真正裁到的地方再裁一次来比
        sx, sy = crop.legacy_page_shift(st["angle"], st["size0"], st["size1"])
        b = st["gel_box"]
        st = dict(st, gel_box=(b[0] + sx, b[1] + sy, b[2] + sx, b[3] + sy))
        png2 = crop.crop_face(photo, st["angle"], st["gel_box"], width_cm, height_cm, dpi, warn=False)
        same = _same_gel(png, png2)
    except RuntimeError:
        same = False
    if not same:
        out["notes"].append("旧文档没有 Crop 画板（当时的裁切参数没记下来）；要调裁切就重新 render")
        return out
    frame_px = crop.frame_from_stage1(st["gel_box"], st["angle"], st["size0"], st["size1"])
    jpeg, psize, _k = crop.preview(photo)
    lo = figure.crop_layout(frame_px, st["size0"], psize, width_cm)   # 与 render 同一套摆位（框是真矩形）
    out["ops"] = [{"op": "backfill", "artboard": [round(v, 3) for v in lo["artboard"]], "jpeg": jpeg,
                   "preview_size": list(psize), "image_xf": lo["image_xf"], "frame_pt": lo["frame_pt"]}]
    out["crop"] = {"photo_size": list(st["size0"]), "photo_sha1": crop.photo_sha1(photo),
                   "frame_px": [list(p) for p in frame_px],
                   "stage1": {"cue": args.cue, "rect": None, "angle": args.angle, "no_rotate": bool(args.no_rotate),
                              "longest": args.longest, "ink_thr": args.ink_thr, "gel_lanes": args.gel_lanes,
                              "trim_top_cm": 0.0, "trim_bottom_cm": 0.0}}
    out["lines"] = ["已补上 Crop 画板"]
    return out


GEL_SAME_TOL = 2.0          # 旧文档补 Crop 画板：重裁的胶面图与文档里那张平均 |Δ灰度| ≤ 这么多级 = 同一个裁切


def _same_gel(a, b, tol=GEL_SAME_TOL):
    """两张胶面图 PNG 是不是同一个裁切：像素尺寸一样、平均 |Δ灰度| ≤ tol。"""
    wa, ha, ga = profiles.gel_gray(a)
    wb, hb, gb = profiles.gel_gray(b)
    if (wa, ha) != (wb, hb):
        return False
    return sum(abs(x - y) for x, y in zip(ga, gb)) / float(len(ga) or 1) <= tol


def _printable(ops):
    """--dry-run 打印用：op 里的字节（胶面图 PNG、预览 JPEG）换成一句长度说明。"""
    return [{k: ("<%d bytes>" % len(v) if isinstance(v, (bytes, bytearray)) else v) for k, v in op.items()}
            for op in ops]


def _peak_summary(old, model, reset_lanes=(), reset_all=False):
    """样品带 override 相对上一轮的变化 → 一句（spec §7.5 的摘要）；没变 → None。

    比较 ep-meta 里上一轮的 peak_overrides 与这一轮算出来的。道数减少时说一句被丢掉的 override；
    对不上这一轮自动叫带的 suppress 也说明（它们原样保留，等 --reset-peaks）。
    --reset-peaks 清掉的道先说一句「清掉道 X / 全部 override」，这些道的「恢复 / 撤」不再逐条列；
    一条 override 都没清掉（本来就没有 / 道号不存在）→ 不写这一句。"""
    prev = gel_session.norm_overrides(old.get("peak_overrides"))
    cur = gel_session.norm_overrides(model["meta"].get("peak_overrides"))
    n = len(model["lanes"])
    skip = set(reset_lanes or ())
    cleared = sorted(lane for lane in skip if lane <= n and lane in prev)
    parts = []
    if reset_all:
        if cleared:
            parts.append("清掉全部 override（%d 条泳道）" % len(cleared))
    elif cleared:
        parts.append("清掉道 %s 的 override" % "、".join(str(lane) for lane in cleared))
    for lane in sorted(set(prev) | set(cur)):
        if lane in skip:
            continue
        p, c = prev.get(lane, {}), cur.get(lane, {})
        if lane > n:
            if p:
                parts.append("道 %d 的样品带 override 随泳道消失（现在只有 %d 条泳道）" % (lane, n))
            continue
        ps, cs = set(p.get("suppress") or []), set(c.get("suppress") or [])
        pa, ca = set(p.get("add") or []), set(c.get("add") or [])
        parts += ["道 %d 删 y=%.2f" % (lane, y) for y in sorted(cs - ps)]
        parts += ["道 %d 恢复 y=%.2f" % (lane, y) for y in sorted(ps - cs)]
        parts += ["道 %d 补 y=%.2f" % (lane, y) for y in sorted(ca - pa)]
        parts += ["道 %d 撤 y=%.2f" % (lane, y) for y in sorted(pa - ca)]
    auto = model["meta"].get("peak_auto")           # 这一轮的检测器叫带（_peak_summary 在 _meta_state 之后调用）
    if isinstance(auto, dict):                     # 没有 peak_auto（旧文档第一次 sync）就无从判断失配
        for lane in sorted(cur):
            vals = auto.get(str(lane))
            autos = [float(y) for y in vals if isinstance(y, (int, float))] if isinstance(vals, list) else []
            for y in cur[lane].get("suppress") or []:
                if not any(abs(y - a) <= gel_session.TICK_TOL_CM + 1e-9 for a in autos):
                    parts.append("道 %d 的样品带 override（y=%.2f）已经对不上这一轮的自动叫带" % (lane, y))
    return ("样品带：%s" % "；".join(parts)) if parts else None


# ---------------------------------------------------------------- probe

def cmd_probe(args):
    from ..gel import wells as well_grid
    preset = gel_session.preset_from_args(args)
    lane_count = int(args.gel_lanes or preset["lane_count"])
    png, ga, _stage1 = gel_session.gel_face(args.image, preset, args, 300)
    w, h, gray = profiles.gel_gray(png)
    ppc = w / float(ga["width_cm"])
    sd = well_grid.seed(gray, w, h, ppc, lane_count, float(preset["lane_pitch_cm"]))
    print("[i] 泳道种子：%s，孔距 %.3f cm，首道 %.3f cm，孔深 %.0f%s" % (
        sd["source"], sd["pitch_cm"], sd["first_cm"], sd["depth"], ("；" + sd["note"]) if sd["note"] else ""))
    gel_session.check_pitch(sd, preset)
    top = workbench.TOP_GUARD_CM
    bot = ga["height_cm"] * (1 - workbench.BOTTOM_GUARD)
    # 泳道与 render 同口径：首尾相接（相邻中心中点分界），不是种子给的 0.7·pitch 窄窗 —— 剖面一致，probe 的数字才与 render 对得上
    cells = workbench._cells([sd["first_cm"] + k * sd["pitch_cm"] for k in range(lane_count)],
                             float(ga["width_cm"]), (), sd["pitch_cm"] / 2.0, sd["pitch_cm"] / 2.0)
    profs = []
    for i, ln in enumerate(cells, 1):
        a, b = ln["left_cm"], ln["right_cm"]            # probe 的种子泳道是矩形的
        ys, gs = profiles.lane_profile(gray, w, h, ppc, a, b, top, bot)
        profs.append((ys, gs))
        _b, _ink, sm = profiles.ink_trace(gs, ppc)
        calls, noise = profiles.call_bands(ys, gs, sm, ppc)
        print("  泳道 %2d  %.3f–%.3f cm  噪声 %.2f  条带 %2d：%s" % (
            i, a, b, noise, len(calls), [round(c["y_cm"], 2) for c in calls]))
    if getattr(args, "markers", None):       # ep-9ji：marker 道不看噪声门槛，看前 N 名与断崖
        _n, _ag, mk_labels, cand, mk_note = gel_session.lanes_and_markers(args, lane_count)
        need = workbench.rows_needed(mk_labels)
        print("[i] marker 配置：%s —— 标签要 %d 条" % (mk_note, need))
        for ml in cand:
            ys, gs = profs[ml - 1]
            rows, info = profiles.pick_marker(ys, gs, ppc, need)
            ratio = "%.2f×（第 %d 名 %.2f / 第 %d 名 %.2f）" % (
                info["ratio"], need, info["nth"], need + 1, info["next"]) if info["ratio"] else "—"
            print("  marker 候选 泳道 %2d：取到 %d 条，最短的一条 / 下一条 = %s  %s" % (
                ml, len(rows), ratio, "通过" if info["ok"] else "不过（%s）" % info["reason"]))
            print("      y cm：%s" % [round(r["y_cm"], 2) for r in rows])
    return 0


# ---------------------------------------------------------------- CLI

def _reject_removed(args):
    for flag in REMOVED:
        if getattr(args, "removed_" + flag.lstrip("-").replace("-", "_"), None) not in (None, False):
            raise RuntimeError("%s 已经去掉了：%s" % (flag, REMOVED[flag]))


def _add_removed(a):
    for flag in REMOVED:
        dest = "removed_" + flag.lstrip("-").replace("-", "_")
        if flag in _FLAG_ONLY:
            a.add_argument(flag, dest=dest, action="store_true", help=argparse.SUPPRESS)
        else:
            a.add_argument(flag, dest=dest, default=None, help=argparse.SUPPRESS)


PROBE_HELP = "只探测：胶面、按加样孔放的泳道、每道叫出的带、marker 道的前 N 名；不写文件"


def _add_probe_parser(parent):
    p = parent.add_parser("probe", help=PROBE_HELP)
    p.add_argument("image")
    p.add_argument("--markers", help="marker 配置 JSON（给了就打印 marker 候选道的前 N 名与闸门）")
    p.add_argument("--preset", help="从 marker 预设库里选一个（与 render 同）")
    p.add_argument("--lanes", help="泳道配置 JSON（marker_lanes 决定先试哪几道）")
    gel_session.add_detect_args(p)
    p.set_defaults(func=cmd_probe)
    return p


def cmd_selftest(_args):
    from .smoke import selftest

    return selftest()


def build_parser(canvas=True):
    """→ 唯一的公开 ArgumentParser（spec canvas-pipeline §4）。

    `canvas` 参数只为兼容既有调用点保留：旧的扁平命令树已删除，无论传什么都构建公开命令树。
    `crop probe` 由上层（`.canvas.add_commands`）注入，避免 CLI 胶水层的循环依赖；旧 render 上
    已经去掉的参数改挂在 `pipeline` 上，`main` 统一按 REMOVED 报同一句提示（spec §9）。
    """
    ap = argparse.ArgumentParser(
        prog="epcraft",
        description="Electrophoresis gel labeling and offline densitometry, organized by canvas.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    from .canvas import add_commands
    add_commands(sub, probe=_add_probe_parser)          # 注册 spec §4 的顶层命令树
    _add_removed(sub.choices["pipeline"])

    t = sub.add_parser("selftest", help="Offline smoke check for the installed package")
    t.set_defaults(func=cmd_selftest)
    d = sub.add_parser("doctor", help="环境自检：python / magick / 字体 / VectorCraft / 数据文件")
    d.set_defaults(func=cmd_doctor)
    return ap


def main(argv=None, canvas=None):
    """解析并执行；业务错误 → 一行 `[!] …` 与退出码 2（argparse 的用法错误照旧抛 SystemExit 2）。

    `canvas` 只为兼容旧调用点保留（旧扁平命令树已删除）；`_reject_removed` 在分发前跑，所以
    旧参数提示不依赖任何阶段真正连上控制口。"""
    argv = sys.argv[1:] if argv is None else argv
    try:
        ap = build_parser(canvas=True)
        args = ap.parse_args(argv)
        _reject_removed(args)
        return args.func(args)
    except (RuntimeError, OSError, ValueError) as e:
        # 一行错误、非 0 退出，不吐 traceback（缺预设、Workbench 读不通、控制口连不上等都走这里）
        print("[!] %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
