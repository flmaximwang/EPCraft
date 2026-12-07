#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""document —— 画布文档、ep-meta 文本与标签页的共用工具（不碰 CLI、不启动 VectorCraft）。

    BOARDS                     五块画板的名字与顺序（Crop → Lanes → Transformation → Figure，Profiles 在右）
    read_document / load_builder / write_document        离线读写 .vectorcraft
    board_names / board_rect / set_board_rect
    require_init(document)     五块画板 + ep-meta / photo / crop 图层都在
    replace_layer_objects(doc, name, nodes)
    load_meta / set_meta / merge_meta / meta_op            ep-meta 文字对象

    connect_existing(port)     → Client；只连**已在监听**的端口，绝不启动 app
    tab_index(client, path)    → 下标或 None（按完整路径核对）
    require_tab(client, path)  img-to-crop 的前提：文档必须**已经**在标签页里
    ensure_tab(client, path)   已开就激活，没开就打开
    prepare_write(port, path, require_tab_open=False) → client：保存目标标签页的手工改动
    commit_document(client, builder, path)  校验、替换磁盘文件并重开目标标签页
    live_document(port, path)  → (client, document, blobs)

    photo_node(document)       photo 图层里那张名叫 photo 的预览图
    frame_to_pt(...) / pt_to_frame(...)   原图 px 四角 ⇄ 文档 pt（走 photo 图的 xf）

两条口径来自 spec `docs/specs/canvas-pipeline.md`：

- **各阶段与 pipeline 都不启动 app**（§2.2、§5.3）：`connect_existing` 只看端口听没听，
  没听就抛一句「先跑 epcraft launch」；`epcraft launch` 是唯一会拉起 VectorCraft 的命令。
- 磁盘替换先通过 `prepare_write` 保存目标标签页，再从最新文件规划。`commit_document` 校验完整的
  新文件后才关闭目标标签页、原子替换、重开。
"""
import contextlib
import functools
import json
import math
import os
import tempfile

from ..vc import control as vc_control
from ..vc import file as vc_file
from ..vc import locks
from ..figure import workbench
from ..gel import session as gel_session
from ..gel import crop as crop_geom

from . import layout


# 写命令入口统一用这两个名字，加锁顺序固定：先 document_lock(path)，再 port_lock(port)。
document_lock = locks.document_lock
port_lock = locks.port_lock


def write_locked(func):
    """命令入口装饰器：整个函数（读完 → 计算 → 写回）都持有 `document_lock(args.doc)`。

    不同文件的命令各持各的锁，完全并行；同一文件则整个读-改-写周期串行，后到的
    一定基于前一个写完的文件重新读，不会丢更新。只加文件锁、不碰端口锁，所以重计算
    （检测/拉直/检峰）阶段不需要占用 VectorCraft 控制口。
    """
    @functools.wraps(func)
    def wrapper(args):
        doc = getattr(args, "doc", None)
        if not doc:
            return func(args)
        with document_lock(os.path.abspath(doc)):
            return func(args)
    return wrapper


BOARDS = layout.BOARDS
BOARD_W, BOARD_H = layout.DEFAULT_SIZE   # Crop 占位画板（pt）；img-to-crop 把整张预览图放进去
BOARD_GAP = layout.BOARD_GAP
META_LAYER = "ep-meta"
META_NAME = "ep-meta"
LAUNCH_HINT = "epcraft launch"


def require_path(doc, what="这一步"):
    """命令的 DOC 参数 → 绝对路径；不存在就报一句可执行的错（先跑 init-canvas）。"""
    path = os.path.abspath(doc)
    if not os.path.isfile(path):
        raise RuntimeError("文档不存在：%s —— 先跑 `epcraft canvas init-canvas %s`" % (path, path))
    return path


def same_file(a, b):
    """Detect aliases even before an output exists, and include hard links to existing files."""
    if os.path.realpath(a) == os.path.realpath(b):
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def check_outputs(targets, inputs):
    """Validate the complete output set before writing any of it."""
    seen = []
    for target in map(os.path.abspath, targets):
        if os.path.isdir(target):
            raise ValueError("输出目标 %s 是目录（要写文件路径）" % target)
        parent = os.path.dirname(target)
        if not os.path.isdir(parent):
            raise ValueError("输出目录不存在：%s（输出目录从不隐式创建）" % parent)
        for source in inputs:
            if source and same_file(target, source):
                raise ValueError("--out 不能指向输入文件 %s（输出 %s 与它是同一个文件，含硬链接）"
                                 % (source, target))
        for other in seen:
            if same_file(target, other):
                raise ValueError("输出目标 %s 与 %s 是同一个文件（含硬链接）" % (target, other))
        seen.append(target)


# ---------------------------------------------------------------- 离线读 / 写

def read_document(path):
    """离线读 .vectorcraft → (top, blobs)。"""
    return vc_file.read(os.path.abspath(path))


def load_builder(path):
    """读盘 → 可写 builder（top / blobs 原样保留，节点工厂用 vc_file 的模板）。"""
    top, blobs = read_document(path)
    document = top["document"]
    ids = [n["id"] for _lay, n in vc_file.walk(document)] + [lay["id"] for lay in document["layers"]]
    return {"top": top, "blobs": blobs, "tpl": vc_file.new_doc("x")["tpl"], "next": max(ids + [0]) + 1}


def write_document(builder, path):
    """原子写（.tmp + os.replace）。返回路径。"""
    return vc_file.write(builder, path)


def board_names(document):
    return [ab.get("name") for ab in document.get("artboards") or []]


def board_rect(document, name):
    """画板 rect → (x, y, w, h)；文档或 builder 都收，口径同 layout.board_rect。"""
    return layout.board_rect(document, name)


def set_board_rect(doc, name, rect):
    """改画板矩形（pt），返回画板 dict；只动这一块。口径同 layout.set_board_rect。"""
    return layout.set_board_rect(doc, name, rect)


def require_init(doc):
    """下游阶段的前提：五块画板都在、ep-meta / photo / crop 图层在、画板名不重。收 document 或 builder。"""
    document = doc["top"]["document"] if "top" in doc else doc
    names = board_names(document)
    missing = [n for n in BOARDS if n not in names]
    if missing:
        raise RuntimeError("文档缺 %s 画板 —— 先跑 `epcraft canvas init-canvas <doc>`" % " / ".join(missing))
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise RuntimeError("画板名字重复：%s —— 重新 init-canvas" % ", ".join(dup))
    layers = [lay.get("name") for lay in document.get("layers") or []]
    for name in (META_LAYER, "photo", "crop"):
        if name not in layers:
            raise RuntimeError("文档缺 %s 图层 —— 先跑 `epcraft canvas init-canvas <doc>`" % name)


def replace_layer_objects(doc, layer_name, nodes):
    """清空某顶层图层并写入 nodes（nodes 必须是用同一个 builder 建的对象）。返回图层 dict。"""
    document = doc["top"]["document"] if "top" in doc else doc
    lay = vc_file.layer_by_name(document, layer_name)
    if lay is None:
        raise RuntimeError("文档里没有 %s 图层 —— 先跑 `epcraft canvas init-canvas <doc>`" % layer_name)
    vc_file.lay_children(lay).clear()
    vc_file.lay_children(lay).extend(nodes)
    return lay


# ---------------------------------------------------------------- ep-meta

def meta_node(document):
    lay = vc_file.layer_by_name(document, META_LAYER)
    if lay is None:
        raise RuntimeError("文档里没有 %s 图层 —— 先跑 `epcraft canvas init-canvas <doc>`" % META_LAYER)
    found = [n for _l, n in vc_file.walk({"layers": [lay]}) if n.get("name") == META_NAME]
    if len(found) != 1:
        raise RuntimeError("%s 图层里要恰好有一个叫 %s 的文字对象（找到 %d 个）—— 先跑 canvas init-canvas"
                           % (META_LAYER, META_NAME, len(found)))
    return found[0]


def load_meta(document):
    """ep-meta 文字 → dict；没有 / 解析失败都抛可执行的错。"""
    node = meta_node(document["top"]["document"] if "top" in document else document)
    try:
        meta = json.loads(vc_file.text_info(node)["text"])
    except ValueError as e:
        raise RuntimeError("ep-meta 不是合法 JSON（%s）—— 手工改坏了吗？" % e) from e
    if not isinstance(meta, dict):
        raise RuntimeError("ep-meta 不是 JSON 对象")
    return meta


def set_meta(doc, meta):
    """把 dict 写回 ep-meta 文字对象（保留它的字体 / 字号 / 位置）。"""
    node = meta_node(doc["top"]["document"] if "top" in doc else doc)
    runs = node["kind"]["runs"]
    runs[0]["text"] = json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
    del runs[1:]
    return meta


def merge_meta(doc, patch):
    meta = load_meta(doc)
    meta.update(patch)
    return set_meta(doc, meta)


def meta_op(document, patch):
    """活文档用的 set_text 操作：patch 合并进 ep-meta，变了才返回 op（没变 → None）。"""
    node = vc_file.meta_node(document)
    if node is None:
        raise RuntimeError("文档没有 ep-meta 文字对象 —— 先跑 `epcraft canvas init-canvas <doc>`")
    old = load_meta(document)
    merged = dict(old, **patch)
    if merged == old:
        return None
    return {"op": "set_text", "id": node["id"],
            "text": json.dumps(merged, ensure_ascii=False, separators=(",", ":"))}


# ---------------------------------------------------------------- 控制口与标签页

def connect_existing(port=None):
    """连**已在监听**的控制口；没在监听 → 一句可执行的错，绝不启动 app。"""
    port = vc_control.default_port() if port is None else int(port)
    if not vc_control.listening(port):
        raise RuntimeError("VectorCraft 没在控制口 %d 上监听 —— 先跑 epcraft launch" % port)
    return vc_control.Client(port)


def tab_index(client, path):
    """文档是否在标签页里（按完整路径核对）→ 下标或 None。"""
    idx, _dirty = gel_session.doc_state(client, os.path.abspath(path))
    return idx


def require_tab(client, path):
    """img-to-crop 的前提：这份文档必须**已经**在标签页里打开。

    不替用户打开：他可能同时开着好几张图，静默 open 会把照片写进另一个标签页（spec §5.3）。
    → (下标, 是否有未存改动)
    """
    path = os.path.abspath(path)
    idx, dirty = gel_session.doc_state(client, path)
    if idx is None:
        raise RuntimeError("%s 没在 VectorCraft 的标签页里打开 —— img-to-crop 只写当前那份文档；"
                           "先在 VectorCraft 里打开它（或跑 `epcraft launch %s`）"
                           % (os.path.basename(path), path))
    client.execute("document.activate", {"index": idx})
    return idx, dirty


def ensure_tab(client, path):
    """已开就激活，没开就打开；返回下标。"""
    return gel_session.ensure_open(client, os.path.abspath(path))


@contextlib.contextmanager
def active_tab(client, path):
    """持 `port_lock(client.port)` 并确保 `path` 对应的标签页处于前台激活状态。

    用于 `live_document()` 释放端口锁、离线规划完毕后再写回（`apply_ops_live` / `save` /
    `export_png`）的临界区，防止同端口其他进程在间隙切走标签页导致串台。
    对测试中未绑定真实端口的轻量 stub，退回无锁直通。
    """
    port = getattr(client, "port", None)
    if port is None:
        yield client
        return
    with port_lock(port):
        if hasattr(client, "call"):
            ensure_tab(client, path)
        yield client


def prepare_write(port, path, require_tab_open=False):
    """保存目标标签页的手工修改。规划期间保持标签页打开。

    整段「查 tab → activate → save」在 `port_lock(port)` 内：同端口的其他 agent 不会
    在这中间把活动标签页切走。锁在返回前就释放，之后的规划/重计算可以并行。
    """
    with port_lock(port):
        client = connect_existing(port)
        if require_tab_open:
            idx, dirty = require_tab(client, path)
        else:
            idx, dirty = gel_session.doc_state(client, path)
            if idx is None:
                idx = ensure_tab(client, path)
        client.execute("document.activate", {"index": idx})
        if dirty:
            client.save(path)
            print("[i] 已存盘 VectorCraft 里的手工改动")
        return client


def commit_document(client, builder, path, *, create=False):
    """先序列化并校验，确认安全后才替换磁盘文件。仅重开目标标签页。

    始终持有 `document_lock(path)`；非 create 时再套 `port_lock(client.port)` 完成
    「查 dirty → activate → close → `os.replace` → open」。顺序固定：文件锁在外。
    """
    path = os.path.abspath(path)
    with document_lock(path):
        data = vc_file.dumps(builder)
        with tempfile.NamedTemporaryFile(dir=os.path.dirname(path), delete=False) as staged:
            temp_path = staged.name
            try:
                staged.write(data)
                staged.close()
                if create:
                    os.link(temp_path, path)
                    return
                with port_lock(client.port):
                    idx, dirty = gel_session.doc_state(client, path)
                    if dirty:
                        raise RuntimeError("规划期间文档有新改动，请存盘后重试：%s" % path)
                    if idx is not None:
                        client.execute("document.activate", {"index": idx})
                        result = client.execute("file.close", {}) or {}
                        if result.get("pending"):
                            client.call("ui.dialog.cancel")
                            raise RuntimeError("VectorCraft 需要确认才能关闭 %s，请处理后重试" % path)
                    try:
                        os.replace(temp_path, path)
                    finally:
                        if idx is not None:
                            result = client.open(path) or {}
                            if result.get("warnings"):
                                print("[!] VectorCraft 打开时提示：%s" % result["warnings"])
            finally:
                if os.path.exists(temp_path):
                    os.unlink(temp_path)


def live_document(port, path, open_if_missing=True):
    """读活文档 → (client, document, blobs)。没开着就打开；开着有未存改动时只读它、不存盘。

    blobs 从磁盘读（控制口不给图片字节）：写盘流程刚存过盘，两者是同一份。
    「查 tab → ensure_tab → activate → document_json」整段在 `port_lock(port)` 内；
    blobs 是本地文件读，不占端口锁。
    """
    path = os.path.abspath(path)
    with port_lock(port):
        client = connect_existing(port)
        idx, _dirty = gel_session.doc_state(client, path)
        if idx is None:
            if not open_if_missing:
                raise RuntimeError("%s 没在 VectorCraft 的标签页里打开" % os.path.basename(path))
            idx = ensure_tab(client, path)
        client.execute("document.activate", {"index": idx})
        document = client.document_json()
    blobs = vc_file.read(path)[1] if os.path.exists(path) else {}
    return client, document, blobs


def gel_png(document, blobs, what="Lanes"):
    """文档里 Lanes 的胶面图字节；磁盘上没有 → 可执行的错。→ (gel 节点, png 字节)。"""
    gel = vc_file.gel_node(document)
    if gel is None:
        raise RuntimeError("%s 还没有胶面图 —— 先跑 `epcraft canvas crop-to-lanes <doc>`" % what)
    key = gel["kind"]["key"]
    if key not in blobs:
        raise RuntimeError("磁盘上的文档里没有胶面图的字节 —— 让 VectorCraft 存盘后再跑")
    return gel, blobs[key]


def transformed_gel_png(document, blobs):
    """文档里 Transformation 的拉直胶面图字节；没有 → 可执行的错。→ (transformed gel 节点, png 字节)。"""
    tgel = vc_file.transformed_gel_node(document)
    if tgel is None:
        raise RuntimeError("03 - Transformation 还没有拉直胶面图 —— 先跑 `epcraft canvas lanes-to-transform <doc>`")
    key = tgel["kind"]["key"]
    if key not in blobs:
        raise RuntimeError("磁盘上的文档里没有拉直胶面图的字节 —— 让 VectorCraft 存盘后再跑")
    return tgel, blobs[key]


def model_from(document, check_mapping=True):
    """文档 → (Workbench 模型, 提示行)。读不通抛 WorkbenchError（消息逐条写要改什么）。

    `check_mapping=False` 只跳过 ep-meta.lane_mapping 的校验（迁移修复坏 mapping 时用）。"""
    return workbench.from_document(document, check_mapping=check_mapping)


# ---------------------------------------------------------------- Crop 框 ⇄ 原图 px

def photo_node(document):
    """`photo` 图层里那张名叫 photo 的预览图（img-to-crop 写的，恰好一张）。"""
    lay = vc_file.layer_by_name(document, "photo")
    imgs = [n for n in (vc_file.lay_children(lay) if lay else [])
            if n["kind"].get("type") == "image" and n.get("name") == "photo"]
    if len(imgs) != 1:
        raise RuntimeError("photo 图层里要有一张叫 photo 的照片（找到 %d 张）—— 先跑 `epcraft canvas img-to-crop`"
                           % len(imgs))
    return imgs[0]


def photo_size(document):
    """预览图的 (Wp, Hp) px。"""
    k = photo_node(document)["kind"]
    return int(k["width"]), int(k["height"])


def frame_to_pt(document, frame_px, size0):
    """原图 px 四角 → 文档 pt（photo 图 xf 的严格正变换，与 crop.read_frame 的逆一致）。"""
    k = photo_node(document)["kind"]
    w, h = int(k["width"]), int(k["height"])
    a, b, c, d, e, f = (float(v) for v in k["xf"])
    fx, fy = float(size0[0]) / w, float(size0[1]) / h
    return [[a * (x / fx) + c * (y / fy) + e, b * (x / fx) + d * (y / fy) + f] for x, y in frame_px]


def crop_placement(size0, preview_size, x0=0.0, y0=0.0):
    """img-to-crop 的摆位：整张预览图等比放进 Crop 画板（外扩 0.3 cm，五画板最上方 x0=0, y0=0）。

    与胶面框无关 —— 框在 `crop detect` 里按这条摆位换算成 pt（frame_to_pt），所以 detect
    不需要改 photo 图层。→ {"artboard", "image_xf", "s"}
    """
    Wp, Hp = (int(v) for v in preview_size)
    m = crop_geom.MARGIN_CM * crop_geom.PT_PER_CM
    s = min((BOARD_W - 2 * m) / float(Wp), (BOARD_H - 2 * m) / float(Hp))
    iw, ih = Wp * s, Hp * s
    ab = (float(x0), float(y0), iw + 2 * m, ih + 2 * m)
    return {"artboard": ab, "s": s, "image_xf": [s, 0.0, 0.0, s, ab[0] + m, ab[1] + m]}


def uniform_scale(document):
    """photo 预览图每预览 px 几 pt（等比时 sx == sy；非等比已由 read_frame 报错）。"""
    a, b, c, d, _e, _f = (float(v) for v in photo_node(document)["kind"]["xf"])
    return math.hypot(a, b), math.hypot(c, d)
