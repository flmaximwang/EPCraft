"""目标行（target rows）的 Lanes 目标线：读取、标准化、原生高亮与 watch。

这一层只碰 ``02 - Lanes`` 里的控制对象，不碰胶面图、源分隔线、分析数据或
``ep-meta.transform``。目标线由编号绑定到源分隔线上的第 j 个锚点；编号是唯一契约，
x / 宽度只是显示属性，读取时忽略。

对象约定（全部在 ``02 - Lanes``）：

* ``lane targets``：K 条开放路径，名字 ``target 1`` … ``target K``，未锁定、非打印。
* ``lane target labels``：``label 1`` … 文本；转成 ``kind.guide`` 路径后才算完成。
  Text→outline 后的路径仍是普通对象，必须再走 ``view.guides.make`` 才不参与导出。
* ``lane target highlight``：watcher 的临时高亮层，锁定、隐藏；只在 active 文档上
  改动，退出前清掉自己的路径，绝不保存。

读取分两条路：

* :func:`read_rows` 是提交路径。缺线、重名、非 2 锚点、倾斜都整组拒绝；水平移动
  合法（x 被忽略并标准化）。
* :func:`read_explicit_rows` 是 ``--target-heights-cm`` 的恢复路径。显式数组优先，
  单行几何再坏也可以按编号替换；只有重名仍拒绝。
"""

from __future__ import annotations

import contextlib
import json
import dataclasses
import os
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..gel import lane_mapping, warp
from ..vc import control as vc_control
from ..vc import file as vc_file

# ---------------------------------------------------------------- 名称 / 图层

TARGET_LAYER = "lane targets"
LABEL_LAYER = "lane target labels"
HIGHLIGHT_LAYER = "lane target highlight"

TARGET_PREFIX = "target "
LABEL_PREFIX = "label "
HIGHLIGHT_NAME = "target highlight"

TARGET_RGB = (0.0, 0.55, 0.95)
LABEL_RGB = (0.25, 0.25, 0.30)
TARGET_WIDTH = 0.8
LABEL_SIZE = 6.0

# 2 锚点直线允许的倾斜量（pt）。超过即为“斜线”，提交路径拒绝、显式路径替换。
SLANT_TOL_PT = 1e-4


class LaneTargetError(RuntimeError):
    """目标线不完整 / 有歧义；调用方应整组拒绝，不写任何 ops。"""


@dataclasses.dataclass(frozen=True)
class TargetDraft:
    """一次目标行读取的结果。

    ``rows_cm`` 是规范值：命中原提交值（``gy + PT*committed``）时直接返回 committed
    的浮点，避免 pt→cm 反算的末位抖动；否则是路径实际 y 的无舍入反算。
    ``paths`` 与 rows 同序，显式读取时缺失行为 None。
    """

    anchor_count: int
    rows_cm: Tuple[float, ...]
    paths: Tuple[Optional[Dict[str, Any]], ...]
    canonical: Tuple[bool, ...] = ()
    origin_pt: Tuple[float, float] = (0.0, 0.0)
    layer_id: Optional[str] = None
    missing: Tuple[int, ...] = ()

    def row_by_ordinal(self, ordinal: int) -> float:
        return self.rows_cm[ordinal - 1]

    @property
    def complete(self) -> bool:
        return not self.missing


def _ordinal(name: Any, prefix: str) -> Optional[int]:
    if not isinstance(name, str) or not name.startswith(prefix):
        return None
    rest = name[len(prefix):]
    return int(rest) if rest.isdigit() else None


def _label_ordinal(name: Any) -> Optional[int]:
    """``label N`` / ``label N.m`` → N；其他名字 → None（outline 拆出的子路径带 .m 后缀）."""
    if not isinstance(name, str) or not name.startswith(LABEL_PREFIX):
        return None
    rest = name[len(LABEL_PREFIX):]
    head, sep, tail = rest.partition(".")
    if not head.isdigit():
        return None
    if sep and not tail.isdigit():
        return None
    return int(head)


def _mapping(model: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    meta = (model or {}).get("meta") or {}
    if not lane_mapping.has_mapping(meta):
        return None
    return lane_mapping.mapping_of(meta)


def target_rows(model: Dict[str, Any]) -> Tuple[float, ...]:
    """当前文档登记的目标行（cm）；旧工程没有 mapping → 空。"""
    m = _mapping(model)
    return tuple(float(v) for v in m["target_y_cm"]) if m else ()


def anchor_count(model: Dict[str, Any]) -> Optional[int]:
    m = _mapping(model)
    return int(m["anchor_count"]) if m else None


def _flat(document: Dict[str, Any]) -> Dict[str, Any]:
    """接受 builder（带 top）或扁平 document，统一返回扁平 document。"""
    if isinstance(document, dict) and "top" in document:
        return document["top"]["document"]
    return document


def _children(document: Dict[str, Any], layer_name: str) -> List[Dict[str, Any]]:
    lay = vc_file.layer_by_name(_flat(document), layer_name)
    return list(vc_file.lay_children(lay)) if lay is not None else []


def _layer_id(document: Dict[str, Any], layer_name: str) -> Optional[str]:
    lay = vc_file.layer_by_name(_flat(document), layer_name)
    return lay.get("id") if lay is not None else None


def target_nodes(document: Dict[str, Any]) -> Dict[int, Dict[str, Any]]:
    """``lane targets`` 里按编号索引的 target path；重名 → 报错。"""
    out: Dict[int, Dict[str, Any]] = {}
    for node in _children(document, TARGET_LAYER):
        ordinal = _ordinal(node.get("name"), TARGET_PREFIX)
        if ordinal is None:
            continue
        if ordinal in out:
            raise LaneTargetError("target 行 %d 有两条（%r / %r）：编号必须唯一"
                                  % (ordinal, out[ordinal].get("name"), node.get("name")))
        out[ordinal] = node
    return out


def _line_y(node: Dict[str, Any]) -> Tuple[float, float]:
    """目标线必须是单子路径、恰好 2 个锚点的开放路径；返回 (y0, y1)。"""
    if (node.get("kind") or {}).get("type") != "path":
        raise LaneTargetError("%r 不是路径" % node.get("name"))
    subs = (node["kind"].get("path") or {}).get("subpaths") or []
    if len(subs) != 1:
        raise LaneTargetError("%r 有 %d 条子路径，目标线必须是单段线" % (node.get("name"), len(subs)))
    sub = subs[0]
    anchors = sub.get("anchors") or []
    if sub.get("closed") or len(anchors) != 2:
        raise LaneTargetError("%r 不是 2 锚点开放线（%d 个锚点，closed=%r）"
                              % (node.get("name"), len(anchors), sub.get("closed")))
    ys = [float(a["p"][1]) for a in anchors]
    return ys[0], ys[1]


def _origin(document: Dict[str, Any], model: Dict[str, Any]) -> Tuple[float, float]:
    try:
        return vc_file.doc_origin(document)
    except RuntimeError:
        pass
    fr = model.get("frame")
    if fr:
        return float(fr["gel_x"]), float(fr["gel_y"])
    raise LaneTargetError("文档里没有胶面图，也没有 Lanes 板几何，无法定位目标线")


def _check_ordinals(found: Dict[int, Any], k: int, what: str) -> None:
    extra = sorted(i for i in found if i < 1 or i > k)
    if extra:
        raise LaneTargetError("%s 有超出 K=%d 的编号 %s" % (what, k, extra))
    missing = [i for i in range(1, k + 1) if i not in found]
    if missing:
        raise LaneTargetError("%s 缺第 %s 行（K=%d）；请补线或用 --target-heights-cm 显式恢复"
                              % (what, "、".join(str(i) for i in missing), k))


def read_rows(document: Dict[str, Any], model: Dict[str, Any], *,
              anchor_count: Optional[int] = None) -> TargetDraft:
    """严格读取目标行（提交路径）。

    编号 1..K 必须逐条存在；水平位移/宽度不参与校验，x 由标准化重写为胶面全宽。
    倾斜、缺线、重名、非路径、锚点数不为 2 都整组拒绝。
    """
    m = _mapping(model)
    k = int(anchor_count if anchor_count is not None else (m or {}).get("anchor_count") or 0)
    if k < lane_mapping.MIN_ANCHOR_COUNT:
        raise LaneTargetError("文档没有 target-rows 映射（K=%r）；先跑 canvas crop-to-lanes --anchor-count" % k)
    if m is not None and int(m["anchor_count"]) != k:
        raise LaneTargetError("请求 K=%d 与文档 mapping.anchor_count=%d 不一致" % (k, m["anchor_count"]))
    gx, gy = _origin(document, model)
    nodes = target_nodes(document)
    _check_ordinals(nodes, k, TARGET_LAYER)
    committed = target_rows(model) or None
    rows: List[float] = []
    canon: List[bool] = []
    for j in range(1, k + 1):
        node = nodes[j]
        y0, y1 = _line_y(node)
        if abs(y0 - y1) > SLANT_TOL_PT:
            raise LaneTargetError("target %d 倾斜（y %.6f → %.6f，差 %.6f pt > %.0e）；"
                                  "请拖成水平线，或用 --target-heights-cm 显式覆盖"
                                  % (j, y0, y1, abs(y0 - y1), SLANT_TOL_PT))
        want = None
        if committed is not None:
            want = gy + vc_file.PT_PER_CM * float(committed[j - 1])
        if want is not None and y0 == want and y1 == want:
            rows.append(float(committed[j - 1]))
            canon.append(True)
        else:
            rows.append((y0 - gy) / vc_file.PT_PER_CM)
            canon.append(False)
    return TargetDraft(anchor_count=k, rows_cm=tuple(rows), paths=tuple(nodes[j] for j in range(1, k + 1)),
                       canonical=tuple(canon), origin_pt=(gx, gy),
                       layer_id=_layer_id(document, TARGET_LAYER), missing=())


def read_explicit_rows(document: Dict[str, Any], model: Dict[str, Any],
                       rows_cm: Sequence[float]) -> TargetDraft:
    """显式数组优先：按编号替换单行几何（可斜/可坏），缺线允许，重名仍拒绝。"""
    m = _mapping(model)
    if m is None:
        raise LaneTargetError("文档没有 target-rows 映射；先跑 canvas crop-to-lanes --anchor-count")
    k = int(m["anchor_count"])
    if len(rows_cm) != k:
        raise LaneTargetError("显式目标行要有 %d 个高度（收到 %d）" % (k, len(rows_cm)))
    lane_mapping.check_targets(rows_cm, k, "目标行")
    gx, gy = _origin(document, model)
    nodes = target_nodes(document)
    extra = sorted(i for i in nodes if i < 1 or i > k)
    if extra:
        raise LaneTargetError("%s 有超出 K=%d 的编号 %s" % (TARGET_LAYER, k, extra))
    paths: List[Optional[Dict[str, Any]]] = []
    missing: List[int] = []
    for j in range(1, k + 1):
        node = nodes.get(j)
        paths.append(node)
        if node is None:
            missing.append(j)
    return TargetDraft(anchor_count=k, rows_cm=tuple(float(v) for v in rows_cm), paths=tuple(paths),
                       canonical=tuple(False for _ in rows_cm), origin_pt=(gx, gy),
                       layer_id=_layer_id(document, TARGET_LAYER), missing=tuple(missing))


def read_for_commit(document: Dict[str, Any], model: Dict[str, Any], *,
                    explicit: Optional[Sequence[float]] = None,
                    anchor_count: Optional[int] = None) -> TargetDraft:
    """显式数组 > 严格草稿。调用方拿到 draft 后再做 grid 校验。"""
    if explicit is not None:
        return read_explicit_rows(document, model, explicit)
    return read_rows(document, model, anchor_count=anchor_count)


def extra_target_lines(document: Dict[str, Any],
                       anchor_count: int) -> List[Dict[str, Any]]:
    """``lane targets`` 里不算原 ``1..K`` 的线（未编号 / 越界 / 同编号重复）。

    重复编号会返回**该编号的全部节点**（不只多出来的那条），调用方据此知道这一行
    有歧义、需要用户确认或按 `target_y_cm` 就近挑选，而不是悄悄丢掉一条。
    """
    k = lane_mapping.check_anchor_count(anchor_count)
    items = [(node, _ordinal(node.get("name"), TARGET_PREFIX))
             for node in _children(document, TARGET_LAYER)]
    counts: Dict[int, int] = {}
    for _node, ordinal in items:
        if ordinal is not None:
            counts[ordinal] = counts.get(ordinal, 0) + 1
    out: List[Dict[str, Any]] = []
    for node, ordinal in items:
        if (ordinal is None or ordinal < 1 or ordinal > k
                or counts.get(ordinal, 0) > 1):
            out.append(node)
    return out


def read_rows_with_additions(document: Dict[str, Any],
                             model: Dict[str, Any]) -> Tuple[TargetDraft, Tuple[float, ...]]:
    """``add-target`` 的无 ``--y`` 路径：读原 ``1..K`` 行，其余水平线当新增行。

    扫描 ``lane targets`` 全部子对象：每条都必须是 2 锚点水平开放路径。编号
    ``1..K`` 各至少一条；同编号多条时选最接近 ``lane_mapping.target_y_cm[j-1]``
    的一条（保持编号契约），其余副本、未编号路径、``> K`` 路径的 y（cm）作为
    ``extras`` 返回。没有任何新增线 → 拒绝并提示画线或传 ``--y``。
    """
    m = _mapping(model)
    if m is None:
        raise LaneTargetError("文档没有 target-rows 映射；先跑 canvas crop-to-lanes --anchor-count")
    k = int(m["anchor_count"])
    prev_rows = [float(v) for v in m["target_y_cm"]]
    gx, gy = _origin(document, model)
    nodes = _children(document, TARGET_LAYER)
    if not nodes:
        _check_ordinals({}, k, TARGET_LAYER)                # 与 read_rows 同样点名缺线
    errs: List[str] = []
    numbered: Dict[int, List[Tuple[float, Dict[str, Any]]]] = {}
    extras: List[float] = []
    for node in nodes:
        try:
            y0, y1 = _line_y(node)
        except LaneTargetError as e:
            errs.append(str(e))
            continue
        if abs(y0 - y1) > SLANT_TOL_PT:
            errs.append("%r 倾斜（y %.6f → %.6f，差 %.6f pt > %.0e）；"
                        "新增线请拖成水平线" % (node.get("name"), y0, y1,
                                                 abs(y0 - y1), SLANT_TOL_PT))
            continue
        y_cm = (y0 - gy) / vc_file.PT_PER_CM
        ordinal = _ordinal(node.get("name"), TARGET_PREFIX)
        if ordinal is None or ordinal < 1 or ordinal > k:
            extras.append(y_cm)
        else:
            numbered.setdefault(ordinal, []).append((y_cm, node))
    if errs:
        raise LaneTargetError("%s 图层里有 %d 条线不能用作目标线（什么都没动）：\n- %s"
                              % (TARGET_LAYER, len(errs), "\n- ".join(errs)))
    base_rows: List[float] = []
    base_paths: List[Optional[Dict[str, Any]]] = []
    for j in range(1, k + 1):
        found = numbered.get(j)
        if not found:
            errs.append("02 - Lanes 的 %s 图层缺第 %d 行（共 %d 行）；"
                        "新增线请保留原有 target 1…%d" % (TARGET_LAYER, j, k, k))
            base_rows.append(0.0)
            base_paths.append(None)
            continue
        if len(found) == 1:
            y_cm, node = found[0]
        else:
            want = prev_rows[j - 1]
            pick = min(found, key=lambda item: abs(item[0] - want))
            y_cm, node = pick
            for item in found:
                if item is not pick:
                    extras.append(item[0])
        base_rows.append(y_cm)
        base_paths.append(node)
    if errs:
        raise LaneTargetError("%s 图层里有 %d 行不满足要求（什么都没动）：\n- %s"
                              % (TARGET_LAYER, len(errs), "\n- ".join(errs)))
    try:
        base_rows = lane_mapping.check_targets(base_rows, k, TARGET_LAYER)
    except lane_mapping.LaneMappingError as e:
        raise LaneTargetError(str(e)) from None
    if not extras:
        raise LaneTargetError("%s 图层里没有看到新增的水平线（当前共 %d 条）；"
                              "请在画布新增一条水平线，或传 --y Y" % (TARGET_LAYER, k))
    return (TargetDraft(anchor_count=k, rows_cm=tuple(base_rows),
                        paths=tuple(base_paths), canonical=tuple(False for _ in range(k)),
                        origin_pt=(gx, gy), layer_id=_layer_id(document, TARGET_LAYER),
                        missing=()),
            tuple(sorted(extras)))


# ---------------------------------------------------------------- 生成 / 标准化

def label_text(ordinal: int, row_cm: float = 0.0) -> str:
    """标签文本：纯编号（``"1"``、``"2"`` …）。

    ``row_cm`` 只为兼容旧调用方保留，不再参与文本。
    """
    return "%d" % int(ordinal)


def target_board_height_cm(model: Dict[str, Any], rows: Sequence[float]) -> float:
    """Lanes 板高度（cm）：胶面高度与目标最大高度取大；目标超出时板向下延伸。"""
    gel = (model or {}).get("gel") or {}
    h = float(gel.get("height_cm") or 0.0)
    if rows:
        h = max(h, max(float(v) for v in rows))
    return h or 1.0


def ensure_layers(builder: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """确保 target/label 两个顶层图层存在；builder 必须是可写 builder（带 tpl/top）。"""
    if "top" not in builder:
        raise LaneTargetError("ensure_layers 需要 builder（带 top），不能只给扁平 document")
    document = builder["top"]["document"]
    out = []
    for name, locked, color in ((TARGET_LAYER, False, 4), (LABEL_LAYER, True, 5)):
        lay = vc_file.layer_by_name(document, name)
        if lay is None:
            lay = vc_file.add_layer(builder, name, printable=False, visible=True, locked=locked, color=color)
        out.append(lay)
    return out[0], out[1]


def layer_op(document: Dict[str, Any], name: str) -> List[Dict[str, Any]]:
    """图层不存在时补一个 ``layer`` op（属性与 :func:`ensure_layers` 一致）。

    live sync（``sync_exec.apply_ops_live``）里 ``create`` 的目标图层必须已存在，
    老工程第一次写目标线/标签时就是靠这一条先把层建出来。
    """
    if vc_file.layer_by_name(document, name) is not None:
        return []
    locked = name == LABEL_LAYER
    return [{"op": "layer", "name": name, "top": True, "visible": True, "locked": locked,
             "printable": False, "color": 5 if locked else 4}]


def target_line_points(model: Dict[str, Any], gx: float, gy: float, row_cm: float) -> List[List[float]]:
    w = float(model["gel"]["width_cm"]) * vc_file.PT_PER_CM
    y = gy + vc_file.PT_PER_CM * float(row_cm)
    return [[float(gx), y], [float(gx) + w, y]]


def target_specs(model: Dict[str, Any], gx: float, gy: float,
                 rows: Optional[Sequence[float]] = None) -> List[Dict[str, Any]]:
    """builder / sync 都能用的目标线规格（不含 label）。"""
    rows = tuple(rows if rows is not None else target_rows(model))
    out = []
    for j, row in enumerate(rows, 1):
        out.append({"kind": "polyline", "layer": TARGET_LAYER, "name": "%s%d" % (TARGET_PREFIX, j),
                    "points": target_line_points(model, gx, gy, row),
                    "rgb": TARGET_RGB, "width": TARGET_WIDTH})
    return out


def label_specs(model: Dict[str, Any], gx: float, gy: float,
                rows: Optional[Sequence[float]] = None) -> List[Dict[str, Any]]:
    rows = tuple(rows if rows is not None else target_rows(model))
    out = []
    for j, row in enumerate(rows, 1):
        y = gy + vc_file.PT_PER_CM * float(row) - 2.0
        out.append({"kind": "text", "layer": LABEL_LAYER, "name": "%s%d" % (LABEL_PREFIX, j),
                    "text": label_text(j, row), "size": LABEL_SIZE, "x": gx + 1.0, "y": y,
                    "justify": "Left", "rgb": LABEL_RGB})
    return out


def write_targets(builder: Dict[str, Any], model: Dict[str, Any], gx: float, gy: float,
                  rows: Optional[Sequence[float]] = None) -> None:
    """在 builder 里写入目标线与标签（调用方负责先清空/后保存）。"""
    tlay, llay = ensure_layers(builder)
    kids = vc_file.lay_children
    for j, row in enumerate(tuple(rows if rows is not None else target_rows(model)), 1):
        pts = target_line_points(model, gx, gy, row)
        kids(tlay).append(vc_file.polyline(builder, "%s%d" % (TARGET_PREFIX, j), pts,
                                            TARGET_RGB, TARGET_WIDTH))
        kids(llay).append(vc_file.text(builder, "%s%d" % (LABEL_PREFIX, j),
                                        gx + 1.0, gy + vc_file.PT_PER_CM * float(row) - 2.0,
                                        label_text(j, row), size=LABEL_SIZE, rgb=LABEL_RGB,
                                        justify="Left"))


def _same_points(a: Sequence[Sequence[float]], b: Sequence[Sequence[float]]) -> bool:
    if len(a) != len(b):
        return False
    return all(float(x1) == float(x2) and float(y1) == float(y2)
               for (x1, y1), (x2, y2) in zip(a, b))


def _target_spec(name: str, pts: Sequence[Sequence[float]]) -> Dict[str, Any]:
    """``target N`` 线的 create op（sync 与 standardize 共用同一份 spec）。"""
    return {"op": "create", "layer": TARGET_LAYER,
            "spec": {"kind": "polyline", "layer": TARGET_LAYER, "name": name,
                     "points": [[float(p[0]), float(p[1])] for p in pts],
                     "rgb": TARGET_RGB, "width": TARGET_WIDTH}}


def standardize_ops(document: Dict[str, Any], model: Dict[str, Any], draft: TargetDraft) -> List[Dict[str, Any]]:
    """把草稿行标准化成 live ops：全宽、水平、规范 y；缺失行创建，坏行替换。"""
    if not draft.anchor_count:
        return []
    gx, gy = draft.origin_pt
    ops: List[Dict[str, Any]] = layer_op(document, TARGET_LAYER)
    for node in _children(document, TARGET_LAYER):
        ordinal = _ordinal(node.get("name"), TARGET_PREFIX)
        if ordinal is not None and (ordinal < 1 or ordinal > draft.anchor_count):
            ops.append({"op": "delete", "id": node["id"]})
    for j, row in enumerate(draft.rows_cm, 1):
        pts = target_line_points(model, gx, gy, row)
        node = draft.paths[j - 1]
        name = "%s%d" % (TARGET_PREFIX, j)
        if node is None:
            ops.append(_target_spec(name, pts))
            continue
        try:
            _line_y(node)
            ok_shape = True
        except LaneTargetError:
            ok_shape = False
        if not ok_shape:
            ops.append({"op": "delete", "id": node["id"]})
            ops.append(_target_spec(name, pts))
            continue
        if _same_points(vc_file.path_points(node), pts):
            continue
        ops.append({"op": "anchors", "id": node["id"],
                    "subpaths": [{"anchors": [{"x": pts[0][0], "y": pts[0][1]},
                                              {"x": pts[1][0], "y": pts[1][1]}], "closed": False}]})
    return ops


def sync_target_ops(document: Dict[str, Any], model: Dict[str, Any], rows: Sequence[float], *,
                    gx: Optional[float] = None, gy: Optional[float] = None,
                    prune_extra: bool = False) -> List[Dict[str, Any]]:
    """把 ``02 - Lanes`` 的 ``lane targets`` 同步到 ``rows``（全宽水平线，0-op 幂等）。

    编号是唯一契约：删除编号 ``< 1`` / ``> K`` 的残留线；同编号重复、形状不是
    2 锚点开放线时删旧重建；几何未变时什么都不发。``prune_extra=True`` 时连
    未编号的用户画线也删掉（``add-target`` 已把它们提升成 ``target 1..K+M``）。
    """
    rows = tuple(float(v) for v in rows)
    if gx is None or gy is None:
        gx, gy = _origin(document, model)
    ops: List[Dict[str, Any]] = layer_op(document, TARGET_LAYER)
    k = len(rows)
    existing: Dict[int, List[Dict[str, Any]]] = {}
    for node in _children(document, TARGET_LAYER):
        ordinal = _ordinal(node.get("name"), TARGET_PREFIX)
        if ordinal is None:
            if prune_extra:
                ops.append({"op": "delete", "id": node["id"]})
            continue
        if ordinal < 1 or ordinal > k:
            ops.append({"op": "delete", "id": node["id"]})
            continue
        existing.setdefault(ordinal, []).append(node)
    for j, row in enumerate(rows, 1):
        pts = target_line_points(model, gx, gy, row)
        name = "%s%d" % (TARGET_PREFIX, j)
        create = _target_spec(name, pts)
        nodes = existing.get(j, [])
        if len(nodes) > 1:
            for node in nodes:
                ops.append({"op": "delete", "id": node["id"]})
            ops.append(create)
            continue
        if not nodes:
            ops.append(create)
            continue
        node = nodes[0]
        try:
            _line_y(node)
        except LaneTargetError:
            ops.append({"op": "delete", "id": node["id"]})
            ops.append(create)
            continue
        if _same_points(vc_file.path_points(node), pts):
            continue
        ops.append({"op": "anchors", "id": node["id"],
                    "subpaths": [{"anchors": [{"x": pts[0][0], "y": pts[0][1]},
                                              {"x": pts[1][0], "y": pts[1][1]}], "closed": False}]})
    return ops


def _is_guide_label(document: Dict[str, Any], node: Dict[str, Any]) -> bool:
    """节点本身是 guide path，或 outline 组里全是 guide path → 已稳定。"""
    kind = node.get("kind") or {}
    if kind.get("type") == "path":
        return bool(kind.get("guide"))
    if kind.get("type") != "group":
        return False
    kids = kind.get("children") or []
    if not kids:
        return False
    return all((k.get("kind") or {}).get("guide") and (k.get("kind") or {}).get("type") == "path"
               for k in kids)


def _descendant_paths(document: Dict[str, Any], root_ids: Sequence[Any]) -> List[Dict[str, Any]]:
    flat = {str(n["id"]): n for _lid, n in vc_file.walk(_flat(document))}
    out: List[Dict[str, Any]] = []

    def visit(nid, depth=0):
        if depth > 20:
            return
        node = flat.get(str(nid))
        if not node:
            return
        kind = node.get("kind") or {}
        if kind.get("type") == "path":
            out.append(node)
            return
        for kid in kind.get("children") or []:
            visit(kid.get("id"), depth + 1)

    for rid in root_ids:
        visit(rid)
    return out


def label_ops(document: Dict[str, Any], model: Dict[str, Any], *,
              rows: Optional[Sequence[float]] = None,
              prev_rows: Optional[Sequence[float]] = None) -> List[Dict[str, Any]]:
    """补齐/修正目标标签文本（普通 text，需要 :func:`install_labels` 再转 guide）。

    ``prev_rows`` 是本次提交前的目标行（缺省回退 ``target_rows(model)``）：guide 标签
    没有文字可改，只能靠行值判断是否过期；不传它会让拖动后的标签永远显得“没变”。
    """
    rows = tuple(rows if rows is not None else target_rows(model))
    committed = tuple(prev_rows if prev_rows is not None else target_rows(model))
    gx, gy = vc_file.doc_origin(_flat(document))
    existing: Dict[int, List[Dict[str, Any]]] = {}
    for node in _children(document, LABEL_LAYER):
        j = _label_ordinal(node.get("name"))
        if j is not None:
            existing.setdefault(j, []).append(node)
    ops: List[Dict[str, Any]] = layer_op(document, LABEL_LAYER)
    for j, nodes in sorted(existing.items()):
        if j < 1 or j > len(rows):
            for old in nodes:
                ops.append({"op": "delete", "id": old["id"]})
    for j, row in enumerate(rows, 1):
        name = "%s%d" % (LABEL_PREFIX, j)
        want = label_text(j, row)
        want_y = gy + vc_file.PT_PER_CM * float(row) - 2.0
        nodes = existing.get(j, [])
        text_node = next((n for n in nodes if (n.get("kind") or {}).get("type") == "text"), None)
        if text_node is not None:
            info = vc_file.text_info(text_node)
            if info.get("text") == want and abs(float(info.get("y", 0.0)) - want_y) <= 0.01:
                continue
            # 文本或 y 变了：普通 text 可以原地 set_text，但 y 动不了，只能删掉重建。
            ops.append({"op": "delete", "id": text_node["id"]})
            ops.append({"op": "create", "layer": LABEL_LAYER,
                        "spec": {"kind": "text", "layer": LABEL_LAYER, "name": name,
                                 "text": want, "size": LABEL_SIZE, "x": gx + 1.0, "y": want_y,
                                 "justify": "Left", "rgb": LABEL_RGB}})
            continue
        stale = j > len(committed) or float(rows[j - 1]) != float(committed[j - 1])
        if nodes and all(_is_guide_label(document, n) for n in nodes) and not stale:
            # 已是 guide 且草稿没离开已提交行：重复标准化不动它。
            continue
        if nodes:
            # 草稿变了：guide 标签没有文字可改，删掉整组（label N 和 label N.k）再重建文本。
            prefix = "%s%d" % (LABEL_PREFIX, j)
            for old in _children(document, LABEL_LAYER):
                nm = old.get("name") or ""
                if nm == prefix or nm.startswith(prefix + "."):
                    ops.append({"op": "delete", "id": old["id"]})
        ops.append({"op": "create", "layer": LABEL_LAYER,
                    "spec": {"kind": "text", "layer": LABEL_LAYER, "name": name,
                                              "text": want, "size": LABEL_SIZE, "x": gx + 1.0,
                                              "y": want_y,
                                              "justify": "Left", "rgb": LABEL_RGB}})
    return ops


# ---------------------------------------------------------------- 编号联动 / 高亮

def source_anchor_points(model: Dict[str, Any], ordinal: int) -> List[List[float]]:
    """第 ordinal 个源锚点（每条共享分隔线取第 ordinal 个）→ **cm** 坐标列表。

    返回的是模型里的 cm 坐标，不是文档 pt；调用方要用 ``gx + PT*x`` / ``gy + PT*y``
    换到文档绝对坐标（见 :func:`highlight_points`）。
    """
    seps = warp.separators_of((model or {}).get("lanes") or [])
    k = anchor_count(model) or 0
    if not 1 <= ordinal <= k:
        raise LaneTargetError("编号 %d 不在 1..%d" % (ordinal, k))
    out = []
    for i, sep in enumerate(seps, 1):
        if len(sep) < ordinal:
            raise LaneTargetError("第 %d 条分隔线只有 %d 个锚点，取不到第 %d 个"
                                  % (i, len(sep), ordinal))
        out.append([float(sep[ordinal - 1][0]), float(sep[ordinal - 1][1])])
    return out


def highlight_points(model: Dict[str, Any], ordinal: int, gx: float, gy: float,
                     *, arm: float = 3.0) -> List[List[List[float]]]:
    """同编号源锚点的十字线（每条一个 2 段子路径），坐标为 pt。"""
    crosses = []
    pt = vc_file.PT_PER_CM
    for x_cm, y_cm in source_anchor_points(model, ordinal):
        x, y = gx + pt * x_cm, gy + pt * y_cm
        crosses.append([
            [[x - arm, y], [x + arm, y]],
            [[x, y - arm], [x, y + arm]],
        ])
    return crosses


def _selection_ids(value) -> List[int]:
    """selection 条目可能是 id 或 {id:…}；select.set 只收非负整数。"""
    out = []
    for item in value or []:
        raw = item.get("id") if isinstance(item, dict) else item
        if raw in (None, ""):
            continue
        try:
            oid = int(raw)
        except (TypeError, ValueError):
            continue
        if oid >= 0:
            out.append(oid)
    return out


def _selected_ids(client: vc_control.Client) -> List[str]:
    """优先用 document.inspect 的 selection；ui.inspect 只作回退。

    0.25.1 的 ``document.inspect {depth:0}`` 在顶层返回 selection；``ui.inspect`` 的
    形状随面板/版本变化，探测时曾把已经选中的 outline 读成空。
    """
    ins = client.inspect(0) or {}
    ids = _selection_ids(ins.get("selection"))
    if ids:
        return ids
    ui = client.call("ui.inspect") or {}
    if not isinstance(ui, dict):
        return []
    active = ui.get("activeDocument") or ui.get("document")
    picked = active.get("selection") if isinstance(active, dict) else None
    return _selection_ids(picked or ui.get("selection"))


def _current_layer(client: vc_control.Client) -> Optional[str]:
    return (client.inspect(0) or {}).get("currentLayer")


def _set_ui(client: vc_control.Client, layer: Optional[str], selection: Sequence[str]) -> None:
    if selection:
        client.execute("select.set", {"ids": list(selection)})
    else:
        client.execute("select.set", {"ids": []})
    if layer:
        client.execute("layer.setCurrent", {"id": layer})


def make_guides(client: vc_control.Client, ids: Sequence[str], *,
                label: str = "epcraft lane targets") -> None:
    """把 ids 这些路径转成 guide paths；调用方负责 lock 条件与选择恢复。"""
    if not ids:
        return
    client.execute("select.set", {"ids": list(ids)})
    client.execute("view.guides.make")



def install_targets(client: vc_control.Client, path: str, *, save: bool = True) -> int:
    """把 ``target N`` 普通路径转成 guide paths（保留可拖动；导出不渲染）。

    目标层保持解锁；只把线本身变成 guide。选择和当前图层恢复，不动分隔线。
    """
    from . import document as wdoc
    with wdoc.active_tab(client, path):
        return _install_targets_active(client, path, save=save)


def _install_targets_active(client: vc_control.Client, path: str, *, save: bool = True) -> int:
    document = client.document_json()
    lay = vc_file.layer_by_name(document, TARGET_LAYER)
    if lay is None:
        return 0
    todo = [n for n in vc_file.lay_children(lay)
            if _ordinal(n.get("name"), TARGET_PREFIX) is not None
            and (n.get("kind") or {}).get("type") == "path"
            and not (n.get("kind") or {}).get("guide")]
    if not todo:
        return 0
    original_layer = _current_layer(client)
    original_sel = _selected_ids(client)
    try:
        with client.undo_group("epcraft lane targets"):
            for node in todo:
                client.execute("select.set", {"ids": [int(node["id"])]})
                client.execute("view.guides.make")
            if save:
                client.save(path)
    finally:
        _set_ui(client, original_layer, original_sel)
    return len(todo)


def install_labels(client: vc_control.Client, path: str, *, save: bool = True) -> int:
    """把 ``label N`` 文本转成 outline，再转 guide paths；返回转换的标签数。

    整个动作在一个 undo group 里，先临时解锁标签层、结束前恢复锁定。锁定的目标层不在
    这里动；选择只恢复调用前的状态，绝不选中源分隔线。已经是 guide path 的标签跳过
    （重复标准化不会反复删建）。
    """
    from . import document as wdoc
    with wdoc.active_tab(client, path):
        return _install_labels_active(client, path, save=save)


def _install_labels_active(client: vc_control.Client, path: str, *, save: bool = True) -> int:
    document = client.document_json()
    lay = vc_file.layer_by_name(document, LABEL_LAYER)
    if lay is None:
        return 0
    todo = []
    for n in vc_file.lay_children(lay):
        if _ordinal(n.get("name"), LABEL_PREFIX) is None:
            continue
        if _is_guide_label(document, n):
            continue
        if (n.get("kind") or {}).get("type") in ("text", "path", "group", "compound"):
            todo.append(n)
    if not todo:
        return 0
    original_layer = _current_layer(client)
    original_sel = _selected_ids(client)
    original_locked = bool(lay.get("locked"))
    done = 0

    def ids_in_label_layer():
        d = client.document_json()
        l = vc_file.layer_by_name(d, LABEL_LAYER)
        return {int(n["id"]) for n in vc_file.lay_children(l)} if l else set()

    try:
        if original_locked:
            client.execute("layer.setProps", {"id": lay["id"], "locked": False})
        with client.undo_group("epcraft lane labels"):
            for node in todo:
                kind = node.get("kind") or {}
                before = ids_in_label_layer()
                if kind.get("type") == "text":
                    client.execute("select.set", {"ids": [int(node["id"])]})
                    made = client.execute("type.createOutlines") or {}
                    roots = _selection_ids(made.get("ids")) or _selected_ids(client)
                    if not roots:
                        raise vc_control.VCError(
                            "标签 %r 转 outline 后没有对象（result=%r）" % (node.get("name"), made))
                    d = client.document_json()
                    groups = [int(r) for r in roots
                              if ((next((n for _lid, n in vc_file.walk(d)
                                         if str(n.get("id")) == str(r)), {}) or {})
                                  .get("kind") or {}).get("type") == "group"]
                    if groups:
                        client.execute("object.ungroup", {"ids": groups})
                    # compound path（字形带孔）要先 release 成普通 path，Make Guides 只收 path。
                    d = client.document_json()
                    comps = [int(n["id"]) for _lid, n in vc_file.walk(d)
                             if int(n.get("id", -1)) not in before
                             and (n.get("kind") or {}).get("type") == "compound"
                             and (n.get("kind") or {}).get("guide") is None]
                    if comps:
                        client.execute("object.compoundPath.release", {"ids": comps})
                    new_ids = ids_in_label_layer() - before
                elif kind.get("type") == "compound":
                    client.execute("object.compoundPath.release", {"ids": [int(node["id"])]})
                    new_ids = ids_in_label_layer() - before
                else:
                    new_ids = {int(node["id"])}

                d = client.document_json()
                paths = [int(n["id"]) for _lid, n in vc_file.walk(d)
                         if int(n.get("id", -1)) in new_ids
                         and (n.get("kind") or {}).get("type") == "path"
                         and not (n.get("kind") or {}).get("guide")]
                if not paths:
                    raise vc_control.VCError("标签 %r 没有可转 guide 的路径" % node.get("name"))
                client.execute("select.set", {"ids": paths})
                client.execute("view.guides.make")
                # 只给第一根路径留 ordinal 名，其余加后缀；重复标准化靠 guide 判定。
                client.execute("object.setProps", {"id": paths[0], "name": node["name"]})
                for k, pid in enumerate(paths[1:], 1):
                    client.execute("object.setProps", {"id": pid, "name": "%s.%d" % (node["name"], k)})
                done += 1
            if save:
                client.save(path)
    finally:
        if original_locked:
            with contextlib.suppress(vc_control.VCError):
                client.execute("layer.setProps", {"id": lay["id"], "locked": True})
        _set_ui(client, original_layer, original_sel)
    return done


__all__ = [
    "TARGET_LAYER", "LABEL_LAYER", "HIGHLIGHT_LAYER", "TARGET_PREFIX", "LABEL_PREFIX",
    "LaneTargetError", "TargetDraft", "read_rows", "read_explicit_rows", "read_for_commit",
    "extra_target_lines", "read_rows_with_additions",
    "target_rows", "target_nodes", "target_line_points", "target_specs", "label_specs",
    "write_targets", "standardize_ops", "sync_target_ops", "label_ops", "ensure_layers",
    "source_anchor_points",
    "highlight_points", "install_targets", "install_labels", "make_guides", "target_board_height_cm",
    "watch", "highlight_signature",
]


# ---------------------------------------------------------------- live watcher

WATCH_INTERVAL = 0.35


def _cross_d(points):
    parts = []
    for x, y in points:
        parts.append("M %.6f,%.6f L %.6f,%.6f" % (x - 3.0, y, x + 3.0, y))
        parts.append("M %.6f,%.6f L %.6f,%.6f" % (x, y - 3.0, x, y + 3.0))
    return " ".join(parts)


def _overlay_layer(client, create=False):
    document = client.document_json()
    lay = vc_file.layer_by_name(document, HIGHLIGHT_LAYER)
    if lay is not None or not create:
        return lay
    return client.execute("layer.new", {"name": HIGHLIGHT_LAYER, "top": True,
                                        "visible": True, "locked": False,
                                        "printable": False, "color": 4})


def _clear_overlay(client, lay_id):
    document = client.document_json()
    lay = next((l for lid, l in vc_file.walk(document) if str(l.get("id")) == str(lay_id)), None)
    if lay is None:
        return
    children = vc_file.lay_children(lay)
    if children:
        client.execute("select.set", {"ids": [int(n["id"]) for n in children]})
        client.execute("edit.clear")
    client.execute("layer.delete", {"id": lay_id})


def _draw_overlay(client, lay_id, points):
    client.execute("layer.setProps", {"id": lay_id, "locked": False, "visible": True})
    client.execute("layer.setCurrent", {"id": lay_id})
    client.execute("select.set", {"ids": []})
    doc = client.document_json()
    lay = next((l for lid, l in vc_file.walk(doc) if str(l.get("id")) == str(lay_id)), None)
    children = vc_file.lay_children(lay) if lay else []
    if children:
        client.execute("select.set", {"ids": [int(n["id"]) for n in children]})
        client.execute("edit.clear")
    made = client.execute("path.create", {"d": _cross_d(points), "closed": False}) or {}
    if made.get("id") is None:
        raise vc_control.VCError("高亮辅助层没有创建出十字路径")
    client.execute("select.set", {"ids": [int(made["id"])]})
    client.execute("view.guides.make")
    client.execute("layer.setProps", {"id": lay_id, "locked": True, "visible": True})


def _light_model(document):
    """watcher 用的最小模型：只要 lanes 共享边和 ep-meta，不触发整份 Workbench 校验。"""
    meta = {}
    node,_doc = vc_file.doc_meta(document)
    if node is not None:
        try:
            value = json.loads(vc_file.text_info(node)["text"])
            meta = value if isinstance(value, dict) else {}
        except (KeyError, TypeError, ValueError):
            meta = {}
    lanes_lay = vc_file.layer_by_name(document, "lanes")
    paths = []
    for n in (vc_file.lay_children(lanes_lay) if lanes_lay else []):
        kind = n.get("kind") or {}
        if kind.get("type") == "path" and not kind.get("guide"):
            pts = vc_file.path_points(n)
            if len(pts) >= 2:
                paths.append(sorted(pts, key=lambda p: p[1]))
    paths.sort(key=lambda pts: (pts[0][0], pts[0][1]))
    lanes = [{"left_points": [list(p) for p in a], "right_points": [list(p) for p in b]}
             for a, b in zip(paths, paths[1:])]
    return {"lanes": lanes, "meta": meta}


def highlight_signature(model, document):
    """当前目标行与同编号源锚点（pt）的签名；变化才重画，避免刷新时闪。"""
    rows = read_rows_from_model(model)
    gx, gy = _origin(document, model)
    pt = vc_file.PT_PER_CM
    try:
        seps = warp.separators_of((model or {}).get("lanes") or [])
    except RuntimeError:
        seps = []
    out = []
    for j, row in enumerate(rows, 1):
        group = tuple((gx + pt * float(sep[j - 1][0]), gy + pt * float(sep[j - 1][1]))
                      for sep in seps if len(sep) >= j)
        out.append((j, row, group))
    return tuple(out)


def read_rows_from_model(model):
    mapping = lane_mapping.mapping_of(model.get("meta") or {})
    if not mapping:
        return []
    return [float(v) for v in mapping.get("target_y_cm") or []]


def watch(path, port=None, interval=WATCH_INTERVAL, once=False):
    """只读轮询 active document 的编号高亮；退出清理自己的辅助层，从不 save。

    - 只用 document.inspect(0) 判断活动文档，不激活任何标签页；
    - 目标文档不活动时什么都不做（不清理、不抢占）；
    - 辅助层是临时 guide paths，正常 commit 前会被本进程移除。
    """
    want = os.path.abspath(str(path))
    client = vc_control.Client(vc_control.default_port() if port is None else int(port), timeout=10)
    lay_id = None
    signature = None
    say = print
    try:
        while True:
            try:
                ui = client.inspect(0)
                active_path = os.path.abspath(str(ui.get("path") or ""))
                if active_path != want:
                    time.sleep(interval)
                    if once:
                        return 0
                    continue
                doc_json = client.document_json()
                # document.json 与 inspect 之间用户可能切了标签页：只操作仍是 DOC 的活动文档。
                ui = client.inspect(0) or {}
                if os.path.abspath(str(ui.get("path") or "")) != want:
                    continue
                sig = highlight_signature(_light_model(doc_json), doc_json)
                if lay_id is None:
                    lay = _overlay_layer(client, create=True)
                    lay_id = int(lay["id"])
                if sig != signature:
                    points = [p for _j, _row, group in sig for p in group]
                    if points:
                        _draw_overlay(client, lay_id, points)
                    else:
                        _clear_overlay(client, lay_id)
                        lay_id = int((_overlay_layer(client, create=True) or {})["id"])
                    signature = sig
            except (vc_control.VCError, RuntimeError, KeyError, IndexError) as e:
                if once:
                    raise
                say("[warn] 高亮刷新失败：%s" % e)
            if once:
                return 0
            time.sleep(interval)
    finally:
        if lay_id is not None:
            with contextlib.suppress(vc_control.VCError):
                ui = client.inspect(0)
                if os.path.abspath(str(ui.get("path") or "")) == want:
                    _clear_overlay(client, lay_id)
