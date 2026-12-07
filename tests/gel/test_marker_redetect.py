#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""selftest_marker_redetect：ep-ugj「一键重检 marker ladder」的独立验收套件（测试方只写这一个文件）。

验收对象（bd show ep-ugj 的 7 条标准）
    1. sync 侧新增 `--reset-marker`（+ `--lane N`）：按**当前 Crop 框 / 当前泳道几何**在 marker 道重取
       显著度前 N 名，直接重建 band <MW> 线；名字按 markers.json 的标签顺序。
    2. 打印新旧 y 对照 + 闸门诊断（picked/need、断崖比值、第 N 名显著度），过闸门/低置信照现有语义标记，
       并写 ep-meta.marker_confidence。
    3. 一条撤销步；随后自动 sync（Figure 标签、Profiles、fig.png、fig.mw.json 一起更新）。
    4. 幂等：检测结果与现有线一致时 0 个改动。
    5. 无 --lane 时用 ep-meta.marker_lane；候选道全不过闸门时取断崖比值最好的一条，且不拒绝执行。
    6. --dry-run 只打印不写。
    7. selftest 覆盖：一次重检、同结果幂等、低置信分支。

做法：全是黑盒。夹具是**内存里现合成**的 .vectorcraft（1 张合成胶面 PNG + Workbench + Figure /
Profiles 画板），假控制口（`_FakeVC`）按 VectorCraft 0.14 的命令语义改内存文档、save 时写盘，
所以重检之后还能用 `vc_file.read` + `workbench.from_document` 原样读回来核对。不连 app、不读用户文件。

跑：PYTHONPATH=src python3 -m tests.selftest_marker_redetect
    （写这套测试时还用手改的参考实现 + 6 个变异体验过：每条断言都会在对应的破坏下变红。）
"""
import base64
import contextlib
import io
import json
import os
import shutil
import struct
import sys
import tempfile
import zlib

from epcraft.figure import figure
from epcraft.gel import session as gel_session
from epcraft.gel import warp
from epcraft.cli import gel_photo
from epcraft.gel import profiles
from epcraft.vc import control as vc_control
from epcraft.vc import file as vc_file
from epcraft.vc import sync as sync_exec
from epcraft.figure import workbench


# ---------------------------------------------------------------- 合成胶面图

PPC = 100.0                       # px / cm（= 254 dpi，省得 dpi 与 px_per_cm 两头算）
W_CM, H_CM = 5.0, 3.5
DPI = 254
LANES = [(0.10, 1.7333), (1.7333, 3.3667), (3.3667, 5.10)]
WIN = (0.15, 3.35)
CENTRES = [round((a + b) / 2.0, 4) for a, b in LANES]

# marker 道（泳道 1）：3 条主带 + 2 条浅带 —— 第 3 名 85 对第 4 名 20 → 断崖 4.25×，过闸门
MARK_PASS = [(0.80, 95, 0.05, 0.04), (1.60, 110, 0.05, 0.04), (2.40, 85, 0.05, 0.04),
             (0.45, 20, 0.04, 0.03), (1.15, 18, 0.04, 0.03)]
# 低置信：前 5 名显著度差不多，第 3 名 / 第 4 名 ≈ 1.0× —— 断崖不够
MARK_FLAT = [(0.80, 95, 0.05, 0.04), (1.60, 100, 0.05, 0.04), (2.40, 90, 0.05, 0.04),
             (0.45, 88, 0.04, 0.03), (1.15, 92, 0.04, 0.03), (2.00, 87, 0.04, 0.03)]
# 三道全不过闸门的夹具：泳道 1 靠「断崖不够」（ratio 1.55，三道里最高），泳道 2/3 靠「显著度下限」
# → 验「候选道全不过闸门时取断崖比值最好的一条」且不拒绝执行。
MARK_NOBODY = [(0.80, 90, 0.05, 0.04), (1.60, 85, 0.05, 0.04), (2.40, 88, 0.05, 0.04),
               (0.45, 55, 0.04, 0.03), (1.15, 54, 0.04, 0.03)]
FAINT2 = [(0.70, 1.2, 0.05, 0.04), (1.55, 1.0, 0.05, 0.04), (2.55, 1.1, 0.05, 0.04)]
FAINT3 = [(0.90, 1.0, 0.05, 0.04), (1.70, 1.2, 0.05, 0.04), (2.60, 1.1, 0.05, 0.04)]
SAMPLE = [(1.10, 60, 0.04, 0.03), (1.95, 80, 0.04, 0.03), (2.70, 55, 0.04, 0.03)]
SAMPLE2 = [(0.70, 70, 0.04, 0.03), (1.55, 50, 0.04, 0.03), (2.55, 90, 0.04, 0.03)]
LABELS = (("250 kD", 250.0), ("150 kD", 150.0), ("100 kD", 100.0))
STALE_SHIFT_CM = 0.30          # 夹具里旧 band 线相对当前极小的偏移（远大于 SNAP_CM=0.06 → 吸不上）
PAD_CM = 0.30                  # Crop 夹具的照片在胶面四周留的空白（框要挪得动）


def _chunk(tag, data):
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def png_bytes(w, h, rgb_rows=None, dpi=DPI):
    """8-bit RGB PNG（zlib）；rgb_rows = 每行一个 (r,g,b)，缺省白。带 pHYs，便于核对 dpi。"""
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        c = rgb_rows[y] if rgb_rows else (255, 255, 255)
        raw += bytes(c) * w
    return (b"\x89PNG\r\n\x1a\n"
            + _chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + _chunk(b"pHYs", struct.pack(">IIB", int(round(dpi / 0.0254)), int(round(dpi / 0.0254)), 1))
            + _chunk(b"IDAT", zlib.compress(bytes(raw), 6))
            + _chunk(b"IEND", b""))


def gel_png(marker, sample=SAMPLE, sample2=SAMPLE2, bg=235, marker_lane=1, pad_cm=0.0):
    """合成一张胶面图：列恒定的灰度行 → lane_profile 读回来与这里画的一模一样。
    marker_lane = 梯子画在第几道（其余道画成样品带），换道重检的用例靠它。
    pad_cm > 0 → 四周各留这么多 cm 的空白（只给「框挪得动」的夹具用：带仍画在同一位置）。"""
    W, H = int(round((W_CM + 2 * pad_cm) * PPC)), int(round((H_CM + 2 * pad_cm) * PPC))
    off = int(round(pad_cm * PPC))                    # 带的 y 相对网格的偏移
    grid = [[bg] * W for _ in range(H)]

    def draw(bands, lane_idx):
        a, b = LANES[lane_idx]
        lo, hi = off + max(0, int(round(a * PPC))), min(W, off + int(round(b * PPC)))
        for (y0, depth, half, soft) in bands:
            for py in range(H):
                dy = abs((py + 0.5 - off) / PPC - y0)
                if dy > half + soft:
                    continue
                f = 1.0 if dy <= half else 1.0 - (dy - half) / soft
                g = int(round(bg - depth * f))
                row = grid[py]
                for px in range(lo, hi):
                    if g < row[px]:
                        row[px] = g

    others = {1: sample, 2: sample2, 3: sample}
    for lane in (1, 2, 3):
        draw(marker if lane == marker_lane else others[lane], lane - 1)
    return _png_from_grid(grid)


def _png_from_grid(grid):
    """灰度网格 → 8-bit RGB PNG（每行先写 filter 字节 0）。"""
    W, H = len(grid[0]), len(grid)
    raw = bytearray()
    for row in grid:
        raw.append(0)
        for v in row:
            raw += bytes((v, v, v))
    return _png_blob(W, H, bytes(raw))


def _png_blob(W, H, raw):
    return (b"\x89PNG\r\n\x1a\n"
            + _chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 2, 0, 0, 0))
            + _chunk(b"pHYs", struct.pack(">IIB", int(round(DPI / 0.0254)), int(round(DPI / 0.0254)), 1))
            + _chunk(b"IDAT", zlib.compress(raw, 6))
            + _chunk(b"IEND", b""))


def detected(marker, lane=1, sample=SAMPLE, sample2=SAMPLE2):
    """（测试的独立算法）对合成图算某条道的 3 个最强局部极小 —— 用产品自己的剖面/叫带。"""
    png = gel_png(marker, sample=sample, sample2=sample2, marker_lane=lane)
    w, h, gray = profiles.gel_gray(png)
    a, b = LANES[lane - 1]
    ys, gs = profiles.lane_profile(gray, w, h, PPC, a, b, WIN[0], WIN[1])
    rows, info = profiles.pick_marker(ys, gs, PPC, len(LABELS))
    return rows, info


def lane_gate(png, lane):
    """量这张图上第 lane 道的闸门（梯子画在哪道由 gel_png 决定，这里只负责「量」）。"""
    w, h, gray = profiles.gel_gray(png)
    a, b = LANES[lane - 1]
    ys, gs = profiles.lane_profile(gray, w, h, PPC, a, b, WIN[0], WIN[1])
    rows, info = profiles.pick_marker(ys, gs, PPC, len(LABELS))
    return rows, info


def _conf(ok, picked, need, gate=None, ratio=None, nth=None, nxt=None):
    return {"ok": ok, "picked": picked, "need": need, "gate": gate,
            "ratio": ratio, "nth": nth, "next": nxt, "notes": []}


def gated(marker, lane=1):
    """合成图 + 该道闸门结果 → 初始 ep-meta.marker_confidence（和 render 写的同形）。"""
    rows, info = detected(marker, lane)
    return _conf(bool(info["ok"]), len(rows), len(LABELS), info["reason"] or None,
                 info.get("ratio"), info.get("nth"), info.get("next"))


def _marker_cfg(path, labels=LABELS):
    """在夹具旁边写一份 markers 配置，并返回新阶段读的 ep-meta.marker_config。

    新命令树里 marker-band-detect 先读 marker_config（spec §6），不再从旧 sync 的记忆里拿标签；
    配置里只放 text，MW 由 wb.marker_mws 从文字里解析。
    """
    mk = path + ".markers.json"
    with open(mk, "w", encoding="utf-8") as f:
        json.dump({"labels": [{"text": t} for t, _m in labels]}, f, ensure_ascii=False)
    return {"path": mk, "preset": None}


def build_doc(path, marker=MARK_PASS, band_ys=None, confidence=None, marker_lane=1,
              lane_names=("M", "1", "2"), labels=LABELS, layout="stack", ladder_lane=None,
              sample=SAMPLE, sample2=SAMPLE2):
    """写一份与新 render 同形的文档（无 Crop 画板 = 旧文档；照片路径故意不存在 → 只提示不补画板）。

    band_ys = 现有 band <MW> 线的 y（cm，自上而下按 labels 顺序）；缺省 = 当前图上真正叫出的位置。
    """
    ladder = ladder_lane or marker_lane
    png = gel_png(marker, sample=sample, sample2=sample2, marker_lane=ladder)
    rows, info = detected(marker, ladder, sample=sample, sample2=sample2)
    if band_ys is None:          # 默认是「挪过 Crop 之后」的旧线：整体偏低 3 mm（3 条都吸不上）
        band_ys = [round(r["y_cm"] + STALE_SHIFT_CM, 4) for r in rows][:len(labels)]
    doc = vc_file.new_doc(os.path.splitext(os.path.basename(path))[0])
    key, gw, gh = vc_file.add_image(doc, png)
    meta = {"skill": "ep-craft", "skill_version": "0.1.0", "photo": "/nonexistent/photo.jpg",
            "dpi": DPI, "gel_preset": "selftest-marker-redetect", "profiles_layout": layout,
            "lane_names": list(lane_names), "lane_angles": [0.0] * len(LANES),
            "marker_lane": marker_lane,
            "marker_config": _marker_cfg(path, labels),
            "marker_labels": [{"text": t, "mws": [m]} for t, m in labels],
            "prev_centres_cm": CENTRES,
            "marker_confidence": confidence if confidence is not None else gated(marker, ladder)}
    model = {"gel": {"width_cm": W_CM, "height_cm": H_CM},
             "lanes": [{"left_points": [[a, WIN[0]], [a, WIN[1]]],
                        "right_points": [[b, WIN[0]], [b, WIN[1]]],
                        "left_cm": a, "right_cm": b, "warped": False, "trimmed": False}
                       for a, b in LANES],
             "bands": [{"mw": m, "y_cm": round(float(y), 4)} for (_t, m), y in zip(labels, band_ys)],
             "marker_lane": marker_lane, "meta": meta}
    raw = {}
    report = gel_session.mark_low_confidence(
        model, profiles.analyze(model, png, list(lane_names), overrides={}, raw=raw))
    meta.update(gel_session.meta_state(model, raw))      # 与 render 写下来的完全同形（bands / peak_auto）
    doc = figure.build_document(model, report, png, os.path.splitext(os.path.basename(path))[0])
    vc_file.write(doc, path)
    return path


def build_crop_doc(path, workdir, stale=STALE_SHIFT_CM, marker=MARK_PASS, sample=SAMPLE, sample2=SAMPLE2):
    """写一份**带真 Crop 画板**的文档：照片就是那张合成胶面图（整张 = 胶面），ep-meta 记着上次的
    crop.frame_px（= 整张照片），文档里的框也摆在那儿。Crop 那条验收要的就是这种真夹具：
    sync 会读回 Crop 框、和 ep-meta 的 frame_px 比、必要时按框重裁 —— 照片路径必须是活的。
    marker / sample / sample2 原样传给 gel_png：梯子在泳道 1，sample2 = 第 2 道的带，
    sample = 第 3 道的带；给 [] = 空白道。

    → (path, photo, 旧 bands 的 y)
    """
    from epcraft.gel import crop
    photo = os.path.join(workdir, "photo.png")
    png = gel_png(marker, sample=sample, sample2=sample2, marker_lane=1, pad_cm=PAD_CM)
    with open(photo, "wb") as f:                 # 照片 = 胶面 + 四周 0.3 cm 空白（框才挪得动）
        f.write(png)
    pw, ph = vc_file.png_size(png)
    _check(abs(pw * 2.54 / DPI - (W_CM + 2 * PAD_CM)) < 0.01,
           "合成照片尺寸 %r 与 dpi/cm 对不上" % (vc_file.png_size(png),))
    off_px = int(round(PAD_CM * PPC))            # 胶面在照片里的偏移
    w0, h0 = int(round(W_CM * DPI / 2.54)), int(round(H_CM * DPI / 2.54))
    face = crop.crop_face(photo, 0.0, (off_px, off_px, off_px + w0, off_px + h0), W_CM, H_CM,
                          DPI, warn=False)
    _check(vc_file.png_size(face) == (w0, h0), "裁出的胶面图尺寸不对：%r" % (vc_file.png_size(face),))
    jpeg, psize, _k = crop.preview(photo)
    frame_px = [[off_px, off_px], [off_px + w0, off_px], [off_px + w0, off_px + h0], [off_px, off_px + h0]]
    lo = figure.crop_layout(frame_px, (w0, h0), psize, W_CM)
    rows, _info = detected(marker, 1)
    band_ys = [round(r["y_cm"] + stale, 4) for r in rows][:len(LABELS)]
    meta = {"skill": "ep-craft", "skill_version": "0.1.0", "photo": photo, "dpi": DPI,
            "gel_preset": "selftest-marker-redetect", "profiles_layout": "stack",
            "lane_names": ["M", "1", "2"], "lane_angles": [0.0] * len(LANES), "marker_lane": 1,
            "marker_config": _marker_cfg(path, LABELS),
            "gel": {"width_cm": W_CM, "height_cm": H_CM, "lane_count": len(LANES),
                    "lane_pitch_cm": round(W_CM / len(LANES), 4)},
            "preset": {"width_cm": W_CM, "height_cm": H_CM, "lane_count": len(LANES),
                       "lane_pitch_cm": round(W_CM / len(LANES), 4),
                       "trim_top_cm": 0.0, "trim_bottom_cm": 0.0, "anchor": "bottom"},
            "trim_lanes": [],
            "marker_labels": [{"text": t, "mws": [m]} for t, m in LABELS],
            "prev_centres_cm": CENTRES, "marker_confidence": gated(MARK_PASS, 1),
            "crop": {"photo_size": [pw, ph], "photo_sha1": crop.photo_sha1(photo),
                     "frame_px": [list(p) for p in frame_px], "stage1": {}}}
    model = {"gel": {"width_cm": W_CM, "height_cm": H_CM},
             "lanes": [{"left_points": [[a, WIN[0]], [a, WIN[1]]],
                        "right_points": [[b, WIN[0]], [b, WIN[1]]],
                        "left_cm": a, "right_cm": b, "warped": False, "trimmed": False}
                       for a, b in LANES],
             "bands": [{"mw": m, "y_cm": round(float(y), 4)} for (_t, m), y in zip(LABELS, band_ys)],
             "marker_lane": 1, "meta": meta}
    raw = {}
    report = gel_session.mark_low_confidence(
        model, profiles.analyze(model, face, ["M", "1", "2"], overrides={}, raw=raw))
    meta.update(gel_session.meta_state(model, raw))
    doc = figure.build_document(model, report, face, os.path.splitext(os.path.basename(path))[0],
                                layout="stack", crop={"jpeg": jpeg, "preview_size": list(psize),
                                                      "photo_size": [pw, ph],
                                                      "frame_px": [list(p) for p in frame_px]})
    vc_file.write(doc, path)
    return path, photo, band_ys


def _move_crop_frame(path, dx_cm, dy_cm=0.0):
    """把文档里 Crop 画板的框整体平移多少 cm（= 用户在 Workbench 上挪了一下框；胶面图还是旧的那张）。

    框在文档里是 pt，而 pt 与照片像素严格成比例（figure.crop_layout: s = width_cm×PT / W0），
    所以「挪 dx cm」= 挪 dx×PT_PER_CM pt，读回（crop.read_frame）就是 dx×DPI/2.54 原图 px。"""
    from epcraft.gel import crop
    top, blobs = vc_file.read(path)
    doc = top["document"]
    node = vc_file.lay_children(vc_file.layer_by_name(doc, "crop"))[0]
    dx_pt, dy_pt = dx_cm * vc_file.PT_PER_CM, dy_cm * vc_file.PT_PER_CM
    for a in node["kind"]["path"]["subpaths"][0]["anchors"]:
        a["p"] = [a["p"][0] + dx_pt, a["p"][1] + dy_pt]
    vc_file.write({"top": top, "blobs": blobs, "tpl": vc_file._template(vc_file.TEMPLATE),
                   "next": max([n["id"] for _l, n in vc_file.walk(doc)]
                               + [l["id"] for l in doc["layers"]] + [0]) + 1}, path)
    meta = vc_file.doc_meta(vc_file.read(path)[0]["document"])[1]
    frame, errs = crop.read_frame(doc, meta, H_CM * PPC / float(W_CM * PPC))
    _check(errs == [], "挪过框之后 Crop 读不回来了：%r" % (errs,))
    return frame, meta


# ---------------------------------------------------------------- 假控制口

class _Err(Exception):
    """假 app 拒绝某条命令（等价于控制口回 ok=false）。"""


class _FakeVC:
    """VectorCraft 0.14 控制口的替身：命令按实测语义落在内存文档上，save 时写盘。

    只实现 sync（以及 marker 重检）会用到的那批命令；别的命令直接报错 —— 让越界的路径暴露出来，
    而不是被悄悄吞掉。图层语义按实测来：新对象落进**当前层**（锁定/隐藏的当前层收不到，落到上一个
    可用层），`layer.move` 再把它挪进目标层（sync_exec 的落层核对依赖这一条）。
    """

    def __init__(self, path, dpi=DPI):
        self.path = os.path.abspath(path)
        self.port = 7797            # 真 Client 有 .port；commit_document 的 port_lock 需要它
        top, blobs = vc_file.read(path)
        self.doc = {"top": top, "blobs": blobs, "tpl": vc_file._template(vc_file.TEMPLATE),
                    "next": max([n["id"] for _l, n in vc_file.walk(top["document"])]
                                + [l["id"] for l in top["document"]["layers"]] + [0]) + 1}
        self.log = []
        self.paint = {"appearanceItem": None, "fill": "#ffffff", "fillActive": True,
                      "stroke": "#000000", "strokeWidth": 1.0}
        self.current = next(l["id"] for l in top["document"]["layers"] if l["name"] == "labels")
        self.good = self.current
        self.relinked = []
        self.opened = []
        self.saved = []
        self.exports = []

    # ---- 测试用的观察口
    def cmds(self):
        return [c for c, _p in self.log]

    def group_labels(self):
        return [p.get("label") for c, p in self.log if c == "edit.undoGroup.begin"]

    def between_group(self, i=0):
        names = self.cmds()
        begins = [k for k, c in enumerate(names) if c == "edit.undoGroup.begin"]
        ends = [k for k, c in enumerate(names) if c == "edit.undoGroup.end"]
        if not begins or len(ends) < len(begins):
            return []
        return self.log[begins[i] + 1:ends[i]]

    # ---- 文档小工具
    def _lay(self, lid):
        for lay in self.doc["top"]["document"]["layers"]:
            if lay["id"] == lid:
                return lay
        raise _Err("no layer %r" % (lid,))

    def _find(self, nid, what="object"):
        for _lay, node in vc_file.walk(self.doc["top"]["document"]):
            if node["id"] == nid:
                return node
        raise _Err("no %s %r" % (what, nid))

    def _emit(self, node):
        lay = self._lay(self.current) if self._is_open(self.current) else self._lay(self.good)
        vc_file.lay_children(lay).append(node)
        return {"id": node["id"]}

    def _is_open(self, lid):
        vis, locked, _pr = vc_file.layer_flags(self._lay(lid))
        return vis and not locked

    # ---- Client 接口
    def call(self, method, params=None):
        self.log.append((method, params or {}))
        if method == "ui.inspect":
            return {"documents": [{"title": os.path.basename(self.path), "dirty": False}]}
        if method == "ui.dialog.cancel":
            return None
        raise _Err("unsupported call %r" % (method,))

    def inspect(self, depth=0):
        self.log.append(("document.inspect", {"depth": depth}))
        return {"path": self.path, "currentLayer": self.current, "paint": dict(self.paint),
                "artboards": [{"name": ab.get("name"),
                               "width": ab["rect"]["x1"] - ab["rect"]["x0"],
                               "height": ab["rect"]["y1"] - ab["rect"]["y0"]}
                              for ab in self.doc["top"]["document"]["artboards"]]}

    def document_json(self):
        self.log.append(("document.json", {}))
        return self.doc["top"]["document"]

    def open(self, path):
        self.log.append(("file.open", {"path": path}))
        self.opened.append(path)
        return {"warnings": []}

    def clear_dialogs(self, tries=6):
        return None

    def batch(self, commands, label="epcraft"):
        raise _Err("command.batch 不该在重检里出现")

    @contextlib.contextmanager
    def undo_group(self, label="epcraft sync"):
        self.execute("edit.undoGroup.begin", {"label": label})
        try:
            yield self
        except Exception:
            self.execute("edit.undoGroup.cancel", {})
            raise
        self.execute("edit.undoGroup.end", {})

    def save(self, path, timeout=60.0):
        self.log.append(("document.save", {"path": path}))
        vc_file.write(self.doc, path)
        self.saved.append(path)
        return self.doc["top"], self.doc["blobs"]

    def export_png(self, path, artboard, dpi, background="white", timeout=60.0):
        self.log.append(("document.export", {"path": path, "artboard": artboard, "ppi": dpi}))
        ab = self.inspect(0)["artboards"][artboard]
        w, h = int(round(ab["width"] * dpi / 72.0)), int(round(ab["height"] * dpi / 72.0))
        with open(path, "wb") as f:
            f.write(png_bytes(w, h, dpi=dpi))
        self.exports.append((path, w, h, dpi))
        return w, h, dpi

    # ---- 命令
    def execute(self, command, params=None):
        p = params or {}
        self.log.append((command, p))
        fn = getattr(self, "_c_" + command.replace(".", "_").replace("-", "_"), None)
        if fn is None:
            raise _Err("假控制口没实现 %s（重检不该走到这里）" % command)
        return fn(p)

    def _c_document_activate(self, p):
        return None

    def _c_file_close(self, p):
        """document.commit 关文档再替换；返回没有待确认的弹窗。"""
        return {"pending": False}

    def _c_select_set(self, p):
        self.selected = [int(i) for i in (p.get("ids") or [])]
        return None

    def _c_type_createOutlines(self, p):
        """`type.createOutlines`：替身把文本框换成同层同位的字形外框 path，返回新对象 id。"""
        made = []
        for nid in list(getattr(self, "selected", [])):
            node = self._find(nid)
            if (node.get("kind") or {}).get("type") != "text":
                continue
            xf = node["kind"].get("xf") or [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
            x, y = float(xf[4]), float(xf[5])
            box = vc_file.polyline(self.doc, node.get("name") or "",
                                   [(x - 2.0, y - 2.0), (x + 2.0, y - 2.0),
                                    (x + 2.0, y), (x - 2.0, y)])
            for lay in self.doc["top"]["document"]["layers"]:
                kids = vc_file.lay_children(lay)
                if node in kids:
                    kids[kids.index(node)] = box
                    break
            made.append(box["id"])
        return {"ids": made}

    def _c_view_guides_make(self, p):
        """`view.guides.make`：选中的 path 就地变成 guide path（导出不渲染，但仍可拖）。"""
        for nid in list(getattr(self, "selected", [])):
            node = self._find(nid)
            kind = node.get("kind") or {}
            if kind.get("type") == "path":
                kind["guide"] = {"color": "default"}
        return None

    def _c_edit_undoGroup_begin(self, p):
        return None

    def _c_edit_undoGroup_end(self, p):
        return None

    def _c_edit_undoGroup_cancel(self, p):
        return None

    def _c_document_node(self, p):
        return {"node": self._find(p["id"])}

    def _c_layer_setCurrent(self, p):
        self.current = p["id"]
        if self._is_open(p["id"]):
            self.good = p["id"]
        return {"id": p["id"]}

    def _c_layer_setProps(self, p):
        lay = self._lay(p["id"])
        for k in ("locked", "visible"):
            if k in p:
                lay[k] = p[k]
        return None

    def _c_layer_new(self, p):
        lay = vc_file.add_layer(self.doc, p.get("name", ""),
                                printable=p.get("printable", True),
                                visible=p.get("visible", True),
                                locked=p.get("locked", False),
                                color=p.get("color", 0))
        return {"id": lay["id"]}

    def _c_layer_move(self, p):
        if p["place"] == "below":
            target = self._find(p["target"])
            kids = next(vc_file.lay_children(lay) for lay in self.doc["top"]["document"]["layers"]
                        if target in vc_file.lay_children(lay))
            for nid in p["ids"]:
                node = self._find(nid)
                self._c_edit_clear({"ids": [nid]})
                kids.insert(kids.index(target), node)
            return None
        target = self._lay(p["target"])
        for nid in p["ids"]:
            node = self._find(nid)
            for lay in self.doc["top"]["document"]["layers"]:
                kids = vc_file.lay_children(lay)
                hit = [n for n in kids if n is node]
                if hit:
                    kids.remove(node)
                    break
            vc_file.lay_children(target).append(node)
        return None

    def _c_edit_clear(self, p):
        ids = set(p["ids"])
        for lay in self.doc["top"]["document"]["layers"]:
            kids = vc_file.lay_children(lay)
            kids[:] = [n for n in kids if n["id"] not in ids]

    def _c_text_create(self, p):
        justify = {"left": "Left", "center": "Center", "right": "Right"}.get(
            str(p.get("justify", "Center")).lower(), "Center")
        n = vc_file.text(self.doc, "", p["x"], p["y"], p["text"], size=p.get("size", 8.0),
                         font="Arial", rgb=p.get("color", (0, 0, 0)), justify=justify)
        return self._emit(n)

    def _c_shape_line(self, p):
        n = vc_file.line(self.doc, "", (p["x1"], p["y1"]), (p["x2"], p["y2"]))
        return self._emit(n)

    def _c_path_create(self, p):
        pts = [(a["x"], a["y"]) for a in p["anchors"]]
        n = vc_file.polyline(self.doc, "", pts)
        if p.get("closed"):
            n["kind"]["path"]["subpaths"][0]["closed"] = True
        return self._emit(n)

    def _c_file_place(self, p):
        """`file.place`：把内嵌的 PNG 变成一个 image 对象（落点 = rect 的左上角，随后的 transform 再摆正）。"""
        data = base64.b64decode(p["dataBase64"])
        key, w, h = vc_file.add_image(self.doc, data)
        node = vc_file.image(self.doc, p.get("name", ""), key, w, h,
                             float(p["rect"][0]), float(p["rect"][1]), 1.0)
        return {"ids": [self._emit(node)["id"]]}

    def _c_object_transform(self, p):
        """`object.transform`：copy=true 复制一份；省略 / false 就地左乘矩阵（剪贴蒙版的胶段两种都要）。"""
        src = self._find(p["ids"][0])
        xf = sync_exec._compose(p["matrix"], src["kind"]["xf"])
        if not p.get("copy"):
            src["kind"]["xf"] = list(xf)
            return {"ids": [src["id"]]}
        copy = vc_file.image(self.doc, src.get("name", ""), src["kind"]["key"],
                             src["kind"]["width"], src["kind"]["height"], xf[4], xf[5], xf[0])
        copy["kind"]["xf"] = list(xf)
        lay = next(lay for lay, node in vc_file.walk(self.doc["top"]["document"]) if node is src)
        vc_file.lay_children(lay).append(copy)
        return {"ids": [copy["id"]]}

    def _c_object_rotate(self, p):
        """`object.rotate`：绕 origin 转 angle 度（新建带角度的标签会走这条，例如默认 90° 的泳道名）。"""
        ox, oy = (float(v) for v in p["origin"])
        # 绕 (ox, oy) 转 = T(ox,oy) ∘ R ∘ T(-ox,-oy)：先平移到原点、旋转、再移回去
        rot = sync_exec._compose(vc_file.rot_xf(ox, oy, float(p["angle"])), (1.0, 0.0, 0.0, 1.0, -ox, -oy))
        for nid in p["ids"]:
            node = self._find(nid)
            node["kind"]["xf"] = list(sync_exec._compose(rot, node["kind"]["xf"]))
        return None

    def _c_object_clippingMask_make(self, p):
        """`object.clippingMask.make`：矩形路径 + 图片 → 一个 clip 组（Figure 的胶段就是这个）。"""
        content, mask = [n for _lay, n in vc_file.walk(self.doc["top"]["document"])
                         if n["id"] in p["ids"]]
        if mask["kind"]["type"] != "path":
            raise _Err("the top object must be a path, compound path or text object to use as a clipping mask")
        group = vc_file.clip_quad(self.doc, "", vc_file.rect_corners(mask), content)
        self._c_edit_clear(p)
        return self._emit(group)

    def _c_object_move(self, p):
        for nid in p["ids"]:
            node = self._find(nid)
            k = node["kind"]
            if k.get("xf"):
                k["xf"][4] += p["dx"]
                k["xf"][5] += p["dy"]
            for sp in (k.get("path") or {}).get("subpaths") or []:
                for a in sp["anchors"]:
                    a["p"][0] += p["dx"]
                    a["p"][1] += p["dy"]
        return None

    def _c_object_setProps(self, p):
        self._find(p["id"])["name"] = p.get("name", "")
        return None

    def _c_text_setText(self, p):
        node = self._find(p["id"])
        node["kind"]["runs"][0]["text"] = p["text"]
        return None

    def _c_paint_setStroke(self, p):
        for nid in p.get("ids") or []:
            node = self._find(nid)
            st = next(it for it in node["appearance"]["items"] if it["kind"] == "stroke")
            st["paint"] = ({"type": "none"} if p.get("none")
                           else {"type": "solid", "color": {"model": "rgb", "r": p["color"][0],
                                                            "g": p["color"][1], "b": p["color"][2]}})
        return None

    def _c_paint_setFill(self, p):
        if "ids" not in p:
            return None
        for nid in p.get("ids") or []:
            node = self._find(nid)
            for it in node["appearance"]["items"]:
                if it["kind"] == "fill":
                    it["paint"] = {"type": "none"} if p.get("none") else it["paint"]
        return None

    def _c_stroke_set(self, p):
        for nid in p.get("ids") or []:
            node = self._find(nid)
            st = next(it for it in node["appearance"]["items"] if it["kind"] == "stroke")
            st["width"] = p["weight"]
        return None

    def _c_path_setAnchors(self, p):
        node = self._find(p["id"])
        node["kind"]["path"]["subpaths"] = [{"anchors": [{"p": [a["x"], a["y"]]} for a in sp["anchors"]],
                                             "closed": sp.get("closed", False)}
                                            for sp in p["subpaths"]]
        return None

    def _c_artboard_setProps(self, p):
        ab = self.doc["top"]["document"]["artboards"][p["index"]]
        if "x" in p:
            ab["rect"] = {"x0": p["x"], "y0": p["y"], "x1": p["x"] + p["width"], "y1": p["y"] + p["height"]}
        return None

    def _c_links_relink(self, p):
        data = None
        if os.path.exists(p["path"]):
            with open(p["path"], "rb") as f:
                data = f.read()
        self.relinked.append((p["path"], data is not None, data))
        return {"relinked": list(p["ids"]), "notFound": []}

    def _c_links_embed(self, p):
        return {"embedded": list(p["ids"]), "missing": []}


class _FakeVC2(_FakeVC):
    """带真 relink 的假控制口：links.relink 把新胶面图字节嵌进文档（id / xf 不变，images key 按内容
    换新 —— 与真实 VectorCraft 0.14 一致，sync_exec 的模块注释写着「relink 之后 images key 变了」）。
    Crop 那条验收要的正是这一点：重裁之后**下一次**读回必须看到新像素，否则文档永远不是不动点。"""

    def _c_links_relink(self, p):
        r = super()._c_links_relink(p)
        data = self.relinked[-1][2]
        if data is not None:
            ex = self.execute
            for i in p["ids"]:
                node = self._find(i)
                if node is None or node["kind"].get("type") != "image":
                    continue
                old_key = node["kind"]["key"]
                key = "img" + __import__("hashlib").sha1(data).hexdigest()[:16]
                self.doc["blobs"][key] = data
                self.doc["top"]["images"][key] = {"mime": "image/png"}
                node["kind"]["key"] = key
                node["kind"]["width"], node["kind"]["height"] = vc_file.png_size(data)
                if old_key != key and old_key not in [n["kind"].get("key") for _l, n in
                                                     vc_file.walk(self.doc["top"]["document"])]:
                    self.doc["top"]["images"].pop(old_key, None)
                    self.doc["blobs"].pop(old_key, None)
        return r

    def _find(self, i):
        for _l, n in vc_file.walk(self.doc["top"]["document"]):
            if n.get("id") == i:
                return n
        return None


# ---------------------------------------------------------------- 跑一遍 CLI

def _run(argv, fake):
    """把控制口换成假 app，跑 gel_photo.main → (rc, stdout, stderr)。

    新命令树走 `wdoc.connect_existing`：它先看 `vc_control.listening`，再 `vc_control.Client(port)`，
    所以三个入口都要换（旧套件只换了 connect）。
    """
    real = (vc_control.connect, vc_control.listening, vc_control.Client)
    vc_control.connect = lambda port=None, path=None, launch=True, **kw: (fake, False)
    vc_control.listening = lambda port=None, host=None: True
    vc_control.Client = lambda *a, **kw: fake
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = gel_photo.main(list(argv))
    except SystemExit as e:                       # argparse 用法错误
        return e.code, out.getvalue(), err.getvalue()
    finally:
        vc_control.connect, vc_control.listening, vc_control.Client = real
    return rc, out.getvalue(), err.getvalue()


def _marker(path, fake, *flags):
    """03 - Transformation 上的 marker 重检（`epcraft transform marker-band-detect`）。"""
    return _run(["transform", "marker-band-detect", path, "--port", "1"] + list(flags), fake)


def _crop_to_lanes(path, fake, *flags):
    return _run(["canvas", "crop-to-lanes", path, "--port", "1"] + list(flags), fake)


def _to_transform(path, fake, *flags):
    """02 - Lanes → 03 - Transformation（拉直胶面图 + t-tag）；marker / sample 阶段的前提。"""
    return _run(["canvas", "lanes-to-transform", path, "--port", "1"] + list(flags), fake)


def _to_figure(path, fake, *flags):
    return _run(["canvas", "transform-to-figure", path, "--port", "1"] + list(flags), fake)


def _to_profile(path, fake, *flags):
    return _run(["canvas", "transform-to-profile", path, "--port", "1"] + list(flags), fake)


def _export_figure(path, fake, *flags):
    return _run(["export", path, "--canvas", "figure", "--port", "1"] + list(flags), fake)


def _lane_position(path, fake, *flags):
    return _run(["lanes", "lane-position", path, "--port", "1"] + list(flags), fake)


def _lane_label(path, fake, *flags):
    return _run(["lanes", "lane-label", path, "--port", "1"] + list(flags), fake)


def _sample(path, fake, *flags):
    return _run(["transform", "sample-band-detect", path, "--port", "1"] + list(flags), fake)


def _readback(path):
    """文档 → (model, meta)；顺带核对 Workbench 读回不报错（结构合法才有 band 线）。"""
    top, _blobs = vc_file.read(path)
    doc = top["document"]
    model, _notes = workbench.from_document(doc)
    return model, vc_file.doc_meta(doc)[1]


def _bands(path):
    model, _meta = _readback(path)
    return [(b["mw"], b["y_cm"]) for b in model["bands"]], model


def _band_lines(doc):
    """marker bands 图层里的 (名字, y_cm, 左 x_cm, 右 x_cm)。

    band 线画在 03 - Transformation 上（`band_spec` 的 x_interval 口径）：有 transformed gel 时
    原点就是它，x 从拉直图的 0 起算（= lane_x_intervals 的累加宽度），y 仍是 gel 的 cm。"""
    lay = vc_file.layer_by_name(doc, "marker bands")
    if vc_file.transformed_gel_node(doc) is not None:
        ox, oy = vc_file.transformed_origin(doc)
    else:
        ox, oy = vc_file.doc_origin(doc)
    pt = vc_file.PT_PER_CM
    out = []
    for n in vc_file.lay_children(lay):
        (x0, y0), (x1, _y1) = vc_file.line_ends(n)
        out.append((n.get("name"), round((y0 - oy) / pt, 4), round((x0 - ox) / pt, 4), round((x1 - ox) / pt, 4)))
    return out


def _label_texts(doc):
    lay = vc_file.layer_by_name(doc, "labels")
    return sorted((n.get("name"), vc_file.text_info(n)["text"]) for n in vc_file.lay_children(lay)
                  if n["kind"].get("type") == "text")


# ---------------------------------------------------------------- 断言小工具

_FAILS = []


def _check(cond, msg):
    """失败就抛 —— pytest 与 run() 都必须变红；只往 _FAILS 里塞会让 pytest 假绿。"""
    if not cond:
        _FAILS.append(msg)
        raise AssertionError(msg)
    return True


def _frag(text, *pieces):
    return all(p in text for p in pieces)


_NUM = __import__("re").compile(r"-?\d+(?:\.\d+)?")


def _num_near(text, value, tol=0.006):
    """文字里有没有这个数（%.2f/%.4f/%g 都行 —— 按值比，不按字面比）。"""
    return any(abs(float(m.group(0)) - float(value)) <= tol for m in _NUM.finditer(text))


# ---------------------------------------------------------------- 用例

def _layer_json(path, name):
    doc = vc_file.read(path)[0]["document"]
    lay = vc_file.layer_by_name(doc, name)
    return json.dumps(vc_file.lay_children(lay) if lay else [], sort_keys=True, ensure_ascii=False)


def _edit_meta(path, fn):
    from epcraft.workflow import document as wdoc
    b = wdoc.load_builder(path)
    doc = b["top"]["document"]
    meta = wdoc.load_meta(doc)
    fn(meta)
    wdoc.set_meta(b, meta)
    wdoc.write_document(b, path)


def _shift_lane(path, index, dx_cm):
    """把 lanes 图层的第 index 条线（0 起）整体平移 dx cm —— 模拟用户在 Workbench 上的手工调整。"""
    from epcraft.workflow import document as wdoc
    b = wdoc.load_builder(path)
    ln = vc_file.lay_children(vc_file.layer_by_name(b["top"]["document"], "lanes"))[index]
    for a in ln["kind"]["path"]["subpaths"][0]["anchors"]:
        a["p"][0] += dx_cm * vc_file.PT_PER_CM
    wdoc.write_document(b, path)


def test_parser_and_removed_flat_cli(work):
    """新命令树：marker 阶段收 --lane、sample 阶段收 --reset-peaks；旧 sync/edit 已退 2。"""
    ap = gel_photo.build_parser(canvas=True)
    ns = ap.parse_args(["transform", "marker-band-detect", "x.vectorcraft", "--lane", "2"])
    _check(ns.lane == 2 and ns.func is not None, "transform marker-band-detect 没解析 --lane/func")
    ns = ap.parse_args(["transform", "sample-band-detect", "x.vectorcraft", "--reset-peaks"])
    _check(ns.reset_peaks == [], "sample-band-detect --reset-peaks（空 = 全部）没解析成 []：%r" % (ns.reset_peaks,))
    d = os.path.join(work, "flags.vectorcraft")
    build_doc(d)
    fake = _FakeVC(d)
    for argv in (["workbench", "sync", d], ["workbench", "edit", d],
                 ["workbench", "marker-band-detect", d],
                 ["canvas", "crop-to-workbench", d], ["canvas", "workbench-to-figure", d],
                 ["canvas", "workbench-to-profile", d]):
        rc, out, err = _run(argv, fake)
        _check(rc == 2, "旧命令 %r 没有退 2（rc=%r）" % (" ".join(argv[:2]), rc))
        _check(bool((out + err).strip()), "旧命令 %r 被拒却没有任何说明" % (" ".join(argv[:2]),))


def test_marker_redetect_and_isolation(work):
    """marker 阶段只动 marker bands：band 线搬到当前极小、打印诊断、一条撤销步；
    泳道 / sample bands 对象一个都不动；同结果重跑 0 改动、不写盘。"""
    d = os.path.join(work, "stale.vectorcraft")
    build_doc(d, confidence=_conf(False, 5, 3, "上一次的闸门原因", 1.02, 12.0, 11.8))
    before = _bands(d)[0]
    before_meta = _readback(d)[1]
    rows, info = detected(MARK_PASS)
    want = [(mw, round(r["y_cm"], 2)) for (mw, _y), r in zip(before, rows)]
    lanes_before, ticks_before = _layer_json(d, "lanes"), _layer_json(d, "sample bands")
    fake = _FakeVC(d)
    rc, out, err = _marker(d, fake)
    _check(rc == 0, "marker 阶段返回 %r（stderr=%r）" % (rc, err[:400]))
    head = [ln for ln in out.splitlines() if "marker 重检" in ln]
    _check(len(head) == 1 and "泳道 1" in head[0] and "ep-meta.marker_lane" in head[0],
           "没有写清用的是 ep-meta.marker_lane / 泳道 1：%r" % (out[:500],))
    for (mw, old_y), (_m, new_y) in zip(before, want):
        _check(_num_near(out, old_y) and _num_near(out, new_y),
               "band %g 的新旧 y 没打印（%.2f → %.2f）：%r" % (mw, old_y, new_y, out[:800]))
    _check("picked" in out and _num_near(out, info["ratio"]) and _num_near(out, info["nth"]),
           "闸门诊断（picked/断崖/nth）不全：%r" % out[:800])
    _check(gel_session.LOW_CONFIDENCE_NOTE not in out, "过了闸门却打低置信：%r" % out[:500])
    got, model = _bands(d)
    _check([(int(mw), round(y, 2)) for mw, y in got] == [(int(m), y) for m, y in want],
           "band 线没落到当前极小：%r（要 %r）" % (got, want))
    _check(all(got[i][0] > got[i + 1][0] for i in range(len(got) - 1)), "MW 没按标签序列挂：%r" % (got,))
    ml = model["meta"]["marker_lane"]
    xl, xr = warp.lane_x_intervals(model["lanes"])[ml - 1]
    for _nm, _y, x0, x1 in _band_lines(vc_file.read(d)[0]["document"]):
        _check(abs(x0 - (xl - workbench.GRAB_CM)) < 0.02 and abs(x1 - (xr + workbench.GRAB_CM)) < 0.02,
               "band 线没铺在 marker 泳道 %d 上：%r" % (ml, _band_lines(vc_file.read(d)[0]["document"])))
    conf = _readback(d)[1].get("marker_confidence") or {}
    _check(conf.get("ok") is True and conf.get("picked") == 3 and conf.get("need") == 3,
           "ep-meta.marker_confidence 不对：%r" % (conf,))
    _check(fake.group_labels() == ["epcraft marker-band-detect"],
           "改动不在唯一一个撤销步里：%r" % (fake.group_labels(),))
    _check(_layer_json(d, "lanes") == lanes_before, "marker 阶段改了 lanes 图层")
    _check(_layer_json(d, "sample bands") == ticks_before, "marker 阶段改了 sample bands 图层")
    # spec §6：marker-band-detect 不写 ep-meta.bands（那是 sample-band-detect 的写集）。
    _check(_readback(d)[1].get("bands") == before_meta.get("bands"),
           "marker 阶段不该写 ep-meta.bands：%r → %r"
           % (before_meta.get("bands"), _readback(d)[1].get("bands")))
    rc_s, out_s, err_s = _sample(d, _FakeVC(d))
    _check(rc_s == 0, "marker 后的 sample 阶段失败（rc=%r, stderr=%r）" % (rc_s, err_s[:400]))
    _check(_readback(d)[1].get("bands") == [[float(b["mw"]), round(b["y_cm"], 4)]
                                            for b in _readback(d)[0]["bands"]],
           "sample 阶段没写 ep-meta.bands：%r" % (_readback(d)[1].get("bands"),))
    snap = open(d, "rb").read()
    fake2 = _FakeVC(d)
    rc2, out2, _e2 = _marker(d, fake2)
    _check(rc2 == 0 and "0 个改动" in out2, "同结果重跑不是 0 改动：%r" % out2[:400])
    _check(fake2.group_labels() == [] and open(d, "rb").read() == snap, "同结果重跑写了文档/起了撤销步")


def test_low_confidence_downstream(work):
    """低置信照常执行；下游 Figure + 报告 + 导出都拿到这次结果，且第二次 0 改动。"""
    d = os.path.join(work, "flat.vectorcraft")
    build_doc(d, marker=MARK_FLAT)
    png_out = d[:-len(".vectorcraft")] + ".png"
    mw_out = d[:-len(".vectorcraft")] + ".mw.json"
    fake = _FakeVC(d)
    rc, out, err = _marker(d, fake)
    _check(rc == 0, "低置信被拒绝（rc=%r, stderr=%r）" % (rc, err[:400]))
    _check(("不过" in out) or ("低置信" in out), "低置信没打印：%r" % out[:500])
    conf = _readback(d)[1].get("marker_confidence") or {}
    _check(conf.get("ok") is False and bool(conf.get("gate")), "低置信没写进 ep-meta：%r" % (conf,))
    rc2, out2, err2 = _to_figure(d, fake)
    _check(rc2 == 0, "transform-to-figure 失败（rc=%r, stderr=%r）" % (rc2, err2[:500]))
    # Figure 阶段不再跑剖面 / 不写报告（spec §5.2）：报告由 workbench-to-profile 写
    _check(not os.path.exists(mw_out), "transform-to-figure 不该写 fig.mw.json")
    rc2b, _o2b, err2b = _to_profile(d, fake)
    _check(rc2b == 0, "transform-to-profile 失败（rc=%r, stderr=%r）" % (rc2b, err2b[:500]))
    _check(os.path.exists(mw_out), "没有写 fig.mw.json")
    mw = json.load(open(mw_out, encoding="utf-8")) if os.path.exists(mw_out) else {}
    _check(mw.get("calibration", {}).get("low_confidence") is True,
           "fig.mw.json 没标低置信：%r" % (mw.get("calibration"),))
    _check(any(gel_session.LOW_CONFIDENCE_NOTE in str(n) for n in mw.get("notes") or []),
           "fig.mw.json 的 notes 没带低置信说明：%r" % (mw.get("notes"),))
    rc3, out3, err3 = _export_figure(d, fake)
    _check(rc3 == 0, "export figure 失败（rc=%r, stderr=%r）" % (rc3, err3[:500]))
    _check(os.path.exists(png_out), "export 没写 fig.png")
    fake2 = _FakeVC(d)
    rc4, out4, _e4 = _marker(d, fake2)
    _check(rc4 == 0 and "0 个改动" in out4, "下游跑完后 marker 重跑不是 0 改动：%r" % out4[:400])


def test_lane_option_and_bad_lane(work):
    """--lane N 换道；越界的 --lane 拒绝且不碰文档。"""
    d = os.path.join(work, "lane2.vectorcraft")
    build_doc(d, ladder_lane=2, band_ys=[1.09, 1.95, 2.69])
    rows2, _info2 = detected(MARK_PASS, 2)
    fake = _FakeVC(d)
    rc, out, err = _marker(d, fake, "--lane", "2")
    _check(rc == 0, "--lane 2 返回 %r（stderr=%r）" % (rc, err[:400]))
    head = [ln for ln in out.splitlines() if "marker 重检" in ln]
    _check(len(head) == 1 and "泳道 2" in head[0] and "--lane" in head[0],
           "没写清是 --lane 指定的泳道 2：%r" % (head or out[:400],))
    model, meta = _readback(d)
    _check(meta.get("marker_lane") == 2, "ep-meta.marker_lane 没改成 2：%r" % (meta.get("marker_lane"),))
    xl, xr = warp.lane_x_intervals(model["lanes"])[1]
    for _nm, _y, x0, x1 in _band_lines(vc_file.read(d)[0]["document"]):
        _check(abs(x0 - (xl - workbench.GRAB_CM)) < 0.02 and abs(x1 - (xr + workbench.GRAB_CM)) < 0.02,
               "band 线没铺到泳道 2")
    _check([round(b["y_cm"], 2) for b in model["bands"]] == [round(r["y_cm"], 2) for r in rows2],
           "band 线的 y 不是 2 号道叫出来的极小")
    fake2 = _FakeVC(d)
    rc2, out2, _e2 = _marker(d, fake2, "--lane", "2")
    _check(rc2 == 0 and "0 个改动" in out2, "换道后重跑不是 0 改动：%r" % out2[:400])

    bad = os.path.join(work, "bad.vectorcraft")
    build_doc(bad)
    snap = open(bad, "rb").read()
    rc, out, err = _marker(bad, _FakeVC(bad), "--lane", "99")
    _check(rc != 0 and "99" in (out + err), "--lane 99 没被拒且没写清泳道号：%r" % ((out + err)[-300:],))
    _check(open(bad, "rb").read() == snap, "--lane 99 被拒却改了文档")


def test_lane_position_trapezoid_single_move(work):
    """manual 梯形：胶顶/底 x 分别插值；--move 只动那一条线（两端同移）。"""
    d = os.path.join(work, "trap.vectorcraft")
    build_doc(d)
    pos = os.path.join(work, "positions.json")
    edges = [[0.10, 0.15], [1.70, 1.75], [3.30, 3.35], [4.90, 5.00]]
    with open(pos, "w", encoding="utf-8") as f:
        json.dump({"lanes": edges}, f)
    fake = _FakeVC(d)
    rc, out, err = _lane_position(d, fake, "--mode", "manual", "--positions", pos)
    _check(rc == 0, "manual --positions 失败（rc=%r, stderr=%r）" % (rc, err[:400]))
    model, _meta = _readback(d)
    got = [(round(a, 4), round(b, 4)) for a, b in workbench.lane_edges(model)]
    _check(got == [(round(a, 4), round(b, 4)) for a, b in edges], "梯形端点没按 --positions 落：%r" % (got,))
    _check(abs(model["lanes"][0]["left_points"][-1][0] - 0.15) < 1e-6,
           "梯形泳道底锚点没落在 0.15：%r" % (model["lanes"][0],))
    before = got
    rc, out, err = _lane_position(d, fake, "--mode", "manual", "--move", "2=+0.03")
    _check(rc == 0, "--move 2=+0.03 失败（rc=%r, stderr=%r）" % (rc, err[:400]))
    model, _meta = _readback(d)
    after = [(round(a, 4), round(b, 4)) for a, b in workbench.lane_edges(model)]
    want = list(before)
    want[1] = (round(want[1][0] + 0.03, 4), round(want[1][1] + 0.03, 4))
    _check(after == want, "--move 不只改第 2 条（前 %r / 后 %r / 要 %r）" % (before, after, want))
    fake2 = _FakeVC(d)
    rc2, out2, _e2 = _lane_position(d, fake2, "--mode", "manual",
                                    "--line", "2=%s,%s" % (want[1][0], want[1][1]))
    _check(rc2 == 0 and "0 个改动" in out2, "已经是目标位置却仍写盘：%r" % out2[:300])


def test_sample_reset_clears_overrides(work):
    """--reset-peaks 真把旧 peak_overrides 从 ep-meta 里删掉（空值也清）。"""
    d = os.path.join(work, "peaks.vectorcraft")
    build_doc(d)
    _edit_meta(d, lambda m: m.__setitem__("peak_overrides", {"2": {"suppress": [1.1], "add": []}}))
    fake = _FakeVC(d)
    rc, out, err = _sample(d, fake, "--reset-peaks")
    _check(rc == 0, "sample-band-detect --reset-peaks 失败（rc=%r, stderr=%r）" % (rc, err[:400]))
    meta = _readback(d)[1]
    _check("peak_overrides" not in meta, "--reset-peaks 后 ep-meta 还留着 peak_overrides：%r"
           % (meta.get("peak_overrides"),))
    _check("--reset-peaks" in out and "全部道" in out, "没打印清了全部道：%r" % out[:400])
    fake2 = _FakeVC(d)
    rc2, out2, _e2 = _sample(d, fake2)
    _check(rc2 == 0 and "0 个改动" in out2, "sample 阶段重跑不是 0 改动：%r" % out2[:400])


def test_crop_to_lanes_rebuild_noop(work):
    """Crop 框没变 → crop-to-lanes 整个阶段 no-op 且保留手工泳道；框挪了 → 重裁并让 marker 在新图上叫峰。"""
    from epcraft.gel import crop as crop_geom
    from epcraft.gfx.geometry import load_dims_after
    d, photo, _old = build_crop_doc(os.path.join(work, "crop.vectorcraft"), work)
    gel = {"name": "synth", "width_cm": W_CM, "height_cm": H_CM,
           "lane_count": len(LANES), "lane_pitch_cm": round(W_CM / len(LANES), 4)}
    gp = os.path.join(work, "gel.json")
    with open(gp, "w", encoding="utf-8") as f:
        json.dump(gel, f)
    # 第一次是真正的转换（旧夹具还没有 workbench_seed），它必须重建。
    fake = _FakeVC2(d)
    rc, out, err = _crop_to_lanes(d, fake, "--gel-size", gp)
    _check(rc == 0, "crop-to-lanes 首次转换失败（rc=%r, stderr=%r）" % (rc, err[:500]))
    _check("按 Crop 框重新裁切" in out, "首次转换没重裁：%r" % out[:400])
    snap = open(d, "rb").read()

    # 同一条命令 / 同一组旗标再跑：现在是 no-op（workbench_seed 已落盘）。
    fake2 = _FakeVC2(d)
    rc, out, err = _crop_to_lanes(d, fake2, "--gel-size", gp)
    _check(rc == 0, "crop-to-lanes 复跑失败（rc=%r, stderr=%r）" % (rc, err[:500]))
    _check(("0 个改动" in out) or ("保持原样" in out), "同一组旗标复跑却重建了：%r" % out[:400])
    _check(open(d, "rb").read() == snap, "同一组旗标复跑却写了文档")

    _shift_lane(d, 1, 0.05)
    shifted = _layer_json(d, "lanes")
    shot = open(d, "rb").read()
    rc, out, err = _crop_to_lanes(d, _FakeVC2(d), "--gel-size", gp)
    _check(rc == 0, "手工泳道后 crop-to-lanes 失败（rc=%r, stderr=%r）" % (rc, err[:400]))
    _check(_layer_json(d, "lanes") == shifted and open(d, "rb").read() == shot,
           "Crop 框没变却把手工泳道重建了")
    _check("按 Crop 框重新裁切" not in out, "框没变却重裁了：%r" % out[:400])

    frame, meta_before = _move_crop_frame(d, 0.10, 0.10)
    rc, out, err = _crop_to_lanes(d, _FakeVC2(d), "--gel-size", gp)
    _check(rc == 0, "挪框后 crop-to-lanes 失败（rc=%r, stderr=%r）" % (rc, err[:500]))
    _check("按 Crop 框重新裁切" in out, "框挪了却没重裁：%r" % out[:500])
    rc, out, err = _to_transform(d, _FakeVC(d))
    _check(rc == 0, "重裁后 lanes-to-transform 失败（rc=%r, stderr=%r）" % (rc, err[:500]))
    rc, out, err = _marker(d, _FakeVC(d))
    _check(rc == 0, "重裁后 marker 阶段失败（rc=%r, stderr=%r）" % (rc, err[:500]))
    # 独立 oracle：同一新框自己裁一遍再叫峰
    meta = _readback(d)[1]
    ang, box = crop_geom.stage1_from_frame(frame, meta["crop"]["photo_size"],
                                           lambda a: load_dims_after(photo, a)[1], H_CM / float(W_CM))
    face = crop_geom.crop_face(photo, ang, box, W_CM, H_CM, DPI, warn=False)
    w, h, gray = profiles.gel_gray(face)
    a, b = LANES[0]
    ys, gs = profiles.lane_profile(gray, w, h, PPC, a, b, WIN[0], WIN[1])
    rows, _info = profiles.pick_marker(ys, gs, PPC, len(LABELS))
    new_ys = [r["y_cm"] for r in rows][:len(LABELS)]
    got = [y for (_nm, y, _x0, _x1) in _band_lines(vc_file.read(d)[0]["document"])]
    _check(len(got) == len(new_ys) and all(any(abs(g - n) <= 0.02 for n in new_ys) for g in got),
           "band 线不在新框检测的 y 上：线=%r 新框=%r" % (got, new_ys))
    _check(meta_before["crop"]["photo_sha1"] == meta["crop"]["photo_sha1"], "重裁改了 photo_sha1")


def test_lane_label_isolation(work):
    """lane-label 只动 analysis/trimmed 与名字，不动 lanes、marker bands；重跑 0 改动。"""
    d = os.path.join(work, "label.vectorcraft")
    build_doc(d)
    lanes_before, bands_before = _layer_json(d, "lanes"), _layer_json(d, "marker bands")
    fake = _FakeVC(d)
    rc, out, err = _lane_label(d, fake, "--label", "2=B")
    _check(rc == 0, "lane-label 失败（rc=%r, stderr=%r）" % (rc, err[:400]))
    meta = _readback(d)[1]
    _check(meta.get("lane_names", [None, None, None])[1] == "B",
           "lane_names 没写回：%r" % (meta.get("lane_names"),))
    _check(_layer_json(d, "lanes") == lanes_before, "lane-label 改了 lanes 图层")
    _check(_layer_json(d, "marker bands") == bands_before, "lane-label 改了 marker bands 图层")
    fake2 = _FakeVC(d)
    rc2, out2, _e2 = _lane_label(d, fake2, "--label", "2=B")
    _check(rc2 == 0 and "0 个改动" in out2, "lane-label 重跑不是 0 改动：%r" % out2[:400])


def test_first_detection_tries_configured_candidates(work):
    """第一次检出按 lanes.json 的 marker_lanes 逐条试（与旧 render 相同）：第一条过闸门的赢；
    全不过 → 断崖比值最好的那条 + 低置信。检出过之后的重检只认 marker_lane，不再猜道。"""
    gel = {"name": "synth", "width_cm": W_CM, "height_cm": H_CM,
           "lane_count": len(LANES), "lane_pitch_cm": round(W_CM / len(LANES), 4)}
    gp = os.path.join(work, "gel.json")
    with open(gp, "w", encoding="utf-8") as f:
        json.dump(gel, f)

    def lanes_file(name, cands):
        lp = os.path.join(work, name)
        with open(lp, "w", encoding="utf-8") as f:
            json.dump({"labels": ["M", "1", "2"], "marker_lanes": cands}, f)
        return lp

    # (a) 候选 [3, 1]：第 3 道只有淡带（显著度 < 下限 1.5，不过闸门）→ 换到第 1 道（梯子真在那儿，过闸门）。
    #     第 2 道留空：夹具泳道比重新播种的泳道偏 0.10 cm，梯子会渗 4% 进第 2 道，拿它当「不过闸门」的道不可靠。
    d, _photo, _old = build_crop_doc(os.path.join(work, "cand.vectorcraft"), work, sample=FAINT3, sample2=[])
    rc, out, err = _crop_to_lanes(d, _FakeVC2(d), "--gel-size", gp, "--lanes", lanes_file("lanes.json", [3, 1]))
    _check(rc == 0, "crop-to-lanes 失败（rc=%r, stderr=%r）" % (rc, err[:500]))
    _rc_t, _out_t, _err_t = _to_transform(d, _FakeVC(d))
    _check(_rc_t == 0, "lanes-to-transform 失败（rc=%r, stderr=%r）" % (_rc_t, _err_t[:500]))
    meta = _readback(d)[1]
    _check(meta.get("marker_lanes") == [3, 1] and meta.get("marker_lane") == 3,
           "lanes.json 的 marker_lanes 没进 ep-meta：%r / marker_lane=%r" % (meta.get("marker_lanes"), meta.get("marker_lane")))
    rc, out, err = _marker(d, _FakeVC(d))
    _check(rc == 0, "首次 marker 检出失败（rc=%r, stderr=%r）" % (rc, err[:500]))
    _check("marker 候选泳道 3 没过闸门" in out and "选用了过闸门的泳道 1" in out,
           "没按候选顺序换到过闸门的道：%r" % (out[:600],))
    model, meta = _readback(d)
    _check(meta.get("marker_lane") == 1 and (meta.get("marker_confidence") or {}).get("ok") is True,
           "赢家该是过闸门的泳道 1：marker_lane=%r / confidence=%r"
           % (meta.get("marker_lane"), meta.get("marker_confidence")))
    _check(meta.get("marker_lanes") == [3, 1], "检出把候选串改掉了：%r" % (meta.get("marker_lanes"),))
    xl, xr = warp.lane_x_intervals(model["lanes"])[0]
    for _nm, _y, x0, x1 in _band_lines(vc_file.read(d)[0]["document"]):
        _check(abs(x0 - (xl - workbench.GRAB_CM)) < 0.02 and abs(x1 - (xr + workbench.GRAB_CM)) < 0.02,
               "band 线没铺在赢家泳道 1 上：%r" % (_band_lines(vc_file.read(d)[0]["document"]),))
    # 检出过之后：只认 marker_lane（1），不再试第 3 道；同结果重跑 0 改动
    fake = _FakeVC(d)
    rc, out, _e = _marker(d, fake)
    _check(rc == 0 and "0 个改动" in out and "候选" not in out, "重检又去猜道了：%r" % (out[:500],))
    _check(fake.group_labels() == [], "重检起了撤销步")

    # (b) 候选 [2, 3] 全不过（梯子本身断崖不够 = MARK_FLAT，第 2 道只有它的渗影，第 3 道空白）：
    #     选断崖比值最好的那条（第 2 道），低置信，照常执行
    d2, _p2, _o2 = build_crop_doc(os.path.join(work, "nobody.vectorcraft"), work,
                                  marker=MARK_FLAT, sample=[], sample2=[])
    rc, out, err = _crop_to_lanes(d2, _FakeVC2(d2), "--gel-size", gp, "--lanes", lanes_file("lanes2.json", [2, 3]))
    _check(rc == 0, "crop-to-lanes 失败（rc=%r, stderr=%r）" % (rc, err[:500]))
    _rc_t, _out_t, _err_t = _to_transform(d2, _FakeVC(d2))
    _check(_rc_t == 0, "lanes-to-transform 失败（rc=%r, stderr=%r）" % (_rc_t, _err_t[:500]))
    rc, out, err = _marker(d2, _FakeVC(d2))
    _check(rc == 0, "全不过闸门不该拒绝（rc=%r, stderr=%r）" % (rc, err[:500]))
    _check("没有一条候选道过闸门" in out and "没有一条 marker 候选道过闸门" in out, "没说明兜底与低置信：%r" % (out[:700],))
    meta = _readback(d2)[1]
    _check(meta.get("marker_lane") == 2 and (meta.get("marker_confidence") or {}).get("ok") is False,
           "兜底该选泳道 2 并标低置信：marker_lane=%r / confidence=%r"
           % (meta.get("marker_lane"), meta.get("marker_confidence")))

    # (c) 点名 --lane：不试别的道
    d3, _p3, _o3 = build_crop_doc(os.path.join(work, "named.vectorcraft"), work)
    rc, out, err = _crop_to_lanes(d3, _FakeVC2(d3), "--gel-size", gp, "--lanes", lanes_file("lanes3.json", [1, 2]))
    _check(rc == 0, "crop-to-lanes 失败（rc=%r, stderr=%r）" % (rc, err[:500]))
    _rc_t, _out_t, _err_t = _to_transform(d3, _FakeVC(d3))
    _check(_rc_t == 0, "lanes-to-transform 失败（rc=%r, stderr=%r）" % (_rc_t, _err_t[:500]))
    rc, out, err = _marker(d3, _FakeVC(d3), "--lane", "3")
    _check(rc == 0 and "泳道 3" in out and "候选" not in out, "--lane 点名却还在试别的道：%r" % (out[:500],))
    _check(_readback(d3)[1].get("marker_lanes") == [3], "点名后候选串应收成 [3]")


# ---------------------------------------------------------------- 检峰边距（spec peak-detection-margins）

def test_plan_forwards_peak_margins(work):
    """marker_redetect.plan / _lane_scores 把边距**原样**透传给 profiles.pick_marker；
    不给 = None（由 profiles 用 .15/.05，而不是在这里先填默认值）。"""
    from epcraft.gel import marker_redetect
    d = os.path.join(work, "plan-margins.vectorcraft")
    build_doc(d)
    model, _meta = _readback(d)
    png = gel_png(MARK_PASS)
    seen = []
    real = profiles.pick_marker

    def spy(*a, **kw):
        seen.append((kw.get("top_margin_cm"), kw.get("bottom_margin_cm")))
        return real(*a, **kw)

    profiles.pick_marker = spy
    try:
        marker_redetect.plan(model, png, lane=1, top_margin_cm=0.2, bottom_margin_cm=0.08)
    finally:
        profiles.pick_marker = real
    _check(seen == [(0.2, 0.08)], "plan 没把显式边距透传给 pick_marker：%r" % (seen,))

    seen[:] = []
    profiles.pick_marker = spy
    try:
        marker_redetect.plan(model, png, lane=1)
    finally:
        profiles.pick_marker = real
    _check(seen == [(None, None)], "plan 缺省应传 None（默认常量在 profiles 里）：%r" % (seen,))


def test_margin_flags_persist_and_reuse(work):
    """两个检带命令显式给边距 → 写 ep-meta.peak_margins（四位小数、两侧都记）并打印；
    transform-to-profile 与 export 重算报告都复用这组值。"""
    d = os.path.join(work, "margins.vectorcraft")
    build_doc(d)
    fake = _FakeVC(d)
    rc, out, err = _marker(d, fake, "--top-margin", "0.2", "--bottom-margin", "0.08")
    _check(rc == 0, "marker 阶段（带边距）返回 %r（stderr=%r）" % (rc, err[:400]))
    meta = _readback(d)[1]
    _check(meta.get("peak_margins") == {"top_cm": 0.2, "bottom_cm": 0.08},
           "ep-meta.peak_margins 没记下显式边距：%r" % (meta.get("peak_margins"),))
    _check("[i] 检峰边距：顶 0.20 cm，底 0.08 cm" in out,
           "非默认边距没打印：%r" % out[:600])

    # sample-band-detect 同样持久化；只给一侧时另一侧解析成默认值并一起记下
    d2 = os.path.join(work, "margins-sample.vectorcraft")
    build_doc(d2)
    rc2, _out2, err2 = _sample(d2, _FakeVC(d2), "--bottom-margin", "0.1")
    _check(rc2 == 0, "sample 阶段（带边距）返回 %r（stderr=%r）" % (rc2, err2[:400]))
    _check(_readback(d2)[1].get("peak_margins") == {"top_cm": 0.15, "bottom_cm": 0.1},
           "sample 阶段记的边距不对：%r" % (_readback(d2)[1].get("peak_margins"),))

    # 没显式给 → 不写 ep-meta（默认值不落盘，以后改常量仍能生效）
    d3 = os.path.join(work, "margins-default.vectorcraft")
    build_doc(d3)
    _marker(d3, _FakeVC(d3))
    _check("peak_margins" not in _readback(d3)[1],
           "没给边距却写了 ep-meta.peak_margins：%r" % (_readback(d3)[1].get("peak_margins"),))

    # transform-to-profile：从 ep-meta 读回这组值
    seen = []
    real = profiles.analyze

    def spy(*a, **kw):
        seen.append((kw.get("top_margin_cm"), kw.get("bottom_margin_cm")))
        return real(*a, **kw)

    profiles.analyze = spy
    try:
        rc4, _out4, err4 = _to_profile(d, _FakeVC(d))
    finally:
        profiles.analyze = real
    _check(rc4 == 0, "transform-to-profile 失败（rc=%r, stderr=%r）" % (rc4, err4[:500]))
    _check(seen == [(0.2, 0.08)], "transform-to-profile 没复用 ep-meta.peak_margins：%r" % (seen,))

    # export：重算报告（fig.mw.json）必须与 profile 同一口径
    seen[:] = []
    profiles.analyze = spy
    try:
        rc5, _out5, err5 = _export_figure(d, _FakeVC(d))
    finally:
        profiles.analyze = real
    _check(rc5 == 0, "export figure 失败（rc=%r, stderr=%r）" % (rc5, err5[:500]))
    _check(seen == [(0.2, 0.08)], "export 重算报告没复用 ep-meta.peak_margins：%r" % (seen,))


def test_margin_values_stay_exact(work):
    """ep-meta 存原始 float、重跑原样交回 analyze：0.0854321 不能被四舍五入成 0.0854
    （贴底带上 4 位小数足以改变「这一条带在不在窗口里」）。"""
    d = os.path.join(work, "exact-margins.vectorcraft")
    build_doc(d)
    rc, _out, err = _marker(d, _FakeVC(d), "--top-margin", "0.123456")
    _check(rc == 0, "marker（非整边距）返回 %r（stderr=%r）" % (rc, err[:400]))
    rc, _out, err = _run(["canvas", "transform-to-figure", d, "--bottom-margin", "0.0854321"],
                         _FakeVC(d))
    _check(rc == 0, "transform-to-figure 失败（rc=%r, stderr=%r）" % (rc, err[:400]))
    meta = _readback(d)[1]
    _check(meta.get("peak_margins") == {"top_cm": 0.123456, "bottom_cm": 0.0854321},
           "ep-meta 把边距舍入了：%r" % (meta.get("peak_margins"),))

    seen = []
    real = profiles.analyze

    def spy(*a, **kw):
        seen.append((kw.get("top_margin_cm"), kw.get("bottom_margin_cm")))
        return real(*a, **kw)

    profiles.analyze = spy
    try:
        rc2, _out2, err2 = _to_profile(d, _FakeVC(d))
    finally:
        profiles.analyze = real
    _check(rc2 == 0, "transform-to-profile 失败（rc=%r, stderr=%r）" % (rc2, err2[:500]))
    _check(seen == [(0.123456, 0.0854321)],
           "复用 ep-meta 时被舍入 / 换了值：%r" % (seen,))


def test_margin_flags_pipeline_forward(work):
    """pipeline 把 --top/--bottom-margin 一路带到各阶段（含 transform-to-profile 与 export）：
    从 marker 入口起步会写 ep-meta；从 transform-to-profile 入口起步只用 args 直传、不写盘。"""
    seen = []
    real = profiles.analyze

    def spy(*a, **kw):
        seen.append((kw.get("top_margin_cm"), kw.get("bottom_margin_cm")))
        return real(*a, **kw)

    d = os.path.join(work, "pipeline-margins.vectorcraft")
    build_doc(d)
    profiles.analyze = spy
    try:
        rc, out, err = _run(["pipeline", d, "--entry", "marker-band-detect", "--port", "1",
                             "--top-margin", "0.22", "--bottom-margin", "0.06"], _FakeVC(d))
    finally:
        profiles.analyze = real
    _check(rc == 0, "pipeline（marker 入口 + 边距）返回 %r（stderr=%r）" % (rc, err[:600]))
    _check(_readback(d)[1].get("peak_margins") == {"top_cm": 0.22, "bottom_cm": 0.06},
           "pipeline 的显式边距没落到 ep-meta：%r" % (_readback(d)[1].get("peak_margins"),))
    _check(len(seen) >= 2 and all(s == (0.22, 0.06) for s in seen),
           "pipeline 没把边距带到每个重算阶段：%r" % (seen,))

    d2 = os.path.join(work, "pipeline-profile-margins.vectorcraft")
    build_doc(d2)
    seen[:] = []
    profiles.analyze = spy
    try:
        rc2, _out2, err2 = _run(["pipeline", d2, "--entry", "transform-to-profile", "--port", "1",
                                 "--top-margin", "0.31", "--bottom-margin", "0.02"], _FakeVC(d2))
    finally:
        profiles.analyze = real
    _check(rc2 == 0, "pipeline（profile 入口 + 边距）返回 %r（stderr=%r）" % (rc2, err2[:600]))
    _check(len(seen) >= 2 and all(s == (0.31, 0.02) for s in seen),
           "pipeline 直传边距没到 transform-to-profile / export：%r" % (seen,))
    _check("peak_margins" not in _readback(d2)[1],
           "pipeline 直传不该写 ep-meta.peak_margins：%r" % (_readback(d2)[1].get("peak_margins"),))


def test_margin_flags_reject_invalid(work):
    """负数 / NaN / inf 被边界层拒绝（退出 2、说清哪一侧），不碰文档。"""
    d = os.path.join(work, "bad-margins.vectorcraft")
    build_doc(d)
    snap = open(d, "rb").read()
    # 负的科学计数法必须写成 `--flag=-1e-9`：分开写会被 argparse 当成新的选项（"expected one argument"），
    # 根本到不了边界层；这里要验的是边距校验本身，所以两种入口各覆盖一次。
    cases = ((["--top-margin", "-0.1"], "不能为负"),
             (["--bottom-margin", "nan"], "有限"),
             (["--top-margin", "inf"], "有限"),
             (["--bottom-margin=-1e-9"], "不能为负"))
    for flags, needle in cases:
        rc, out, err = _marker(d, _FakeVC(d), *flags)
        _check(rc == 2, "%r 没被拒（rc=%r, out=%r, err=%r）" % (flags, rc, out[:300], err[:300]))
        _check(needle in (out + err), "%r 的报错没写清原因：%r" % (flags, (out + err)[:400]))
        _check(open(d, "rb").read() == snap, "%r 被拒却改了文档" % (flags,))


def test_margin_flags_zero(work):
    """0 是合法值：显式传 0 要落进 ep-meta（不是被当成缺省），并打印 0.00。"""
    d = os.path.join(work, "zero-margins.vectorcraft")
    build_doc(d)
    rc, out, err = _marker(d, _FakeVC(d), "--top-margin", "0", "--bottom-margin", "0")
    _check(rc == 0, "边距 0 被拒（rc=%r, stderr=%r）" % (rc, err[:400]))
    _check(_readback(d)[1].get("peak_margins") == {"top_cm": 0.0, "bottom_cm": 0.0},
           "边距 0 没写进 ep-meta：%r" % (_readback(d)[1].get("peak_margins"),))
    _check("顶 0.00 cm" in out and "底 0.00 cm" in out, "没打印 0.00 边距：%r" % out[:500])


def test_lane_label_updates_figure_labels_and_plan_sync_keeps_meta_name(work):
    """--label n=TEXT 同步更新已有 `label lane n`；plan_sync 遇到占位 '?' 不得反向抹掉 ep-meta.lane_names。"""
    from epcraft.figure import figure, workbench as wb
    from epcraft.gel import profiles

    d = os.path.join(work, "label-sync.vectorcraft")
    build_doc(d)
    top, blobs = vc_file.read(d)
    doc = top["document"]
    lay = vc_file.layer_by_name(doc, "labels")
    by_name = {n.get("name"): n for n in vc_file.lay_children(lay) if n["kind"].get("type") == "text"}
    # 确保 label lane 2 是占位 "?"，label lane 3 是用户手改文字
    figure.apply_ops_json(top, [
        {"op": "set_text", "id": by_name["label lane 2"]["id"], "text": figure.UNNAMED},
        {"op": "set_text", "id": by_name["label lane 3"]["id"], "text": "HandEdited"},
    ])
    vc_file.write({"top": top, "blobs": blobs}, d)

    # 1) lane-label --label 2=WT：更新 label lane 2，不覆盖未指定的 label lane 3；重跑 0 改动
    rc, out, err = _lane_label(d, _FakeVC(d), "--label", "2=WT")
    _check(rc == 0, "lane-label 失败（rc=%r, stderr=%r）" % (rc, err[:400]))
    top2, blobs2 = vc_file.read(d)
    doc2 = top2["document"]
    lay2 = vc_file.layer_by_name(doc2, "labels")
    by_name2 = {n.get("name"): vc_file.text_info(n)["text"]
                for n in vc_file.lay_children(lay2) if n["kind"].get("type") == "text"}
    _check(by_name2.get("label lane 2") == "WT", "label lane 2 没同步更新：%r" % (by_name2,))
    _check(by_name2.get("label lane 3") == "HandEdited", "未指定的 label lane 3 被覆盖：%r" % (by_name2,))
    rc2, out2, _e2 = _lane_label(d, _FakeVC(d), "--label", "2=WT")
    _check(rc2 == 0 and "0 个改动" in out2, "lane-label 重跑不是 0 改动：%r" % out2[:400])

    # 2) plan_sync 兜底：label lane 2 仍是 "?" 但 ep-meta.lane_names[1] == "WT" → 升级文字，不抹掉 lane_names
    n2 = next(n for n in vc_file.lay_children(lay2) if n.get("name") == "label lane 2")
    figure.apply_ops_json(top2, [{"op": "set_text", "id": n2["id"], "text": figure.UNNAMED}])
    model2, _notes = wb.from_document(doc2)
    gel_node = vc_file.gel_node(doc2)
    png = blobs2[gel_node["kind"]["key"]]
    rep = profiles.analyze(model2, png, model2["meta"].get("lane_names") or [])
    ops, synced_meta = figure.plan_sync(doc2, model2, rep)
    _check(synced_meta["lane_names"][1] == "WT",
           "plan_sync 用占位 '?' 反向覆盖了 ep-meta.lane_names：%r" % (synced_meta["lane_names"],))
    _check(any(op.get("op") == "set_text" and op.get("id") == n2["id"] and op.get("text") == "WT"
               for op in ops),
           "plan_sync 没把占位 '?' 升级为 'WT'：%r" % (ops,))


TESTS = [("parser_and_removed_flat_cli", test_parser_and_removed_flat_cli),
         ("marker_redetect_and_isolation", test_marker_redetect_and_isolation),
         ("low_confidence_downstream", test_low_confidence_downstream),
         ("lane_option_and_bad_lane", test_lane_option_and_bad_lane),
         ("lane_position_trapezoid_single_move", test_lane_position_trapezoid_single_move),
         ("sample_reset_clears_overrides", test_sample_reset_clears_overrides),
         ("crop_to_lanes_rebuild_noop", test_crop_to_lanes_rebuild_noop),
         ("lane_label_isolation", test_lane_label_isolation),
         ("lane_label_updates_figure_labels_and_plan_sync_keeps_meta_name",
          test_lane_label_updates_figure_labels_and_plan_sync_keeps_meta_name),
         ("first_detection_tries_configured_candidates", test_first_detection_tries_configured_candidates),
         ("plan_forwards_peak_margins", test_plan_forwards_peak_margins),
         ("margin_flags_persist_and_reuse", test_margin_flags_persist_and_reuse),
         ("margin_values_stay_exact", test_margin_values_stay_exact),
         ("margin_flags_pipeline_forward", test_margin_flags_pipeline_forward),
         ("margin_flags_reject_invalid", test_margin_flags_reject_invalid),
         ("margin_flags_zero", test_margin_flags_zero)]


def run(verbose=True):
    """跑全套 → (通过数, 失败列表)。失败信息是人能读的句子（每条都带用例名）。"""
    del _FAILS[:]
    work = tempfile.mkdtemp(prefix="ep-xg8-marker-")
    passed = 0
    try:
        for name, fn in TESTS:
            sub = os.path.join(work, name)
            os.makedirs(sub)
            n0 = len(_FAILS)
            try:
                fn(sub)
            except Exception as e:                       # noqa: BLE001 —— 验收：任何异常都算失败
                import traceback
                _FAILS.append("%s 抛异常：%s\n%s" % (name, e, traceback.format_exc(limit=4)))
            ok = len(_FAILS) == n0
            passed += 1 if ok else 0
            if verbose:
                print("  %-38s %s" % (name, "ok" if ok else "FAIL"))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return passed, list(_FAILS)


def selftest():
    """Aggregate entry for python3 -m tests: run all cases and raise on any failure."""
    n, fails = run(verbose=False)
    if fails:
        raise AssertionError("test_marker_redetect %d/%d 失败：\n%s" % (len(fails), len(TESTS), "\n".join(fails)))
    print("test_marker_redetect %d/%d 通过" % (n, len(TESTS)))
    return n


if __name__ == "__main__":
    n, fails = run()
    print("test_marker_redetect：%d/%d 项通过" % (n, len(TESTS)))
    for f in fails:
        print("[!] %s" % f)
    sys.exit(0 if not fails else 1)
