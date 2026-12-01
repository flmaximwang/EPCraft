#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""versions —— 拉直结果与两处检带结果的映射版本（spec `nonuniform-lane-rectification.md` §4）。

一张拉直图的几何由三样东西决定：源图内容 + 物理尺寸、按编号排序的源锚点坐标、K 个目标高度
（连同输出栅格参数）。`lane_mapping.mapping_version` 把它们压成一个短串，`canvas
lanes-to-transform` 写在 `ep-meta.transform.mapping_version` 上；这里在每个**消费者**门口重算
同一个串并比对，绝不信任上次写下的坐标：

    transform marker-band-detect   写 marker_mapping_version（这组 band 线的映射来源）
    transform sample-band-detect   写 sample_mapping_version（这组刻度的映射来源）
    transform-to-profile / export  标记过期的 marker / 样品带：不用旧 y 做标定、不用旧 override
    export --canvas figure|profile 拒绝导出「画板画在旧拉直图上」的成品

旧工程（ep-meta 没有 `lane_mapping`）所有检查都返回 None / True：行为与从前的逐字节一致。
"""
from ..figure import figure
from ..gel import lane_mapping
from ..vc import file as vc_file
from . import document as wdoc


class StaleGeometry(RuntimeError):
    """拉直结果缺失，或与当前映射不一致（下游不该继续用它）。"""


def short(version):
    """版本串的报告写法：`target_rows:v1:1f0c9a3e`，没有写过的给「未记录」。"""
    return version or "未记录"


def _seg_keys(document):
    """04 - Figure 里 `gel seg ` 剪切组嵌着的拉直图 key（画板可能是旧图）。"""
    lay = vc_file.layer_by_name(document, "gel")
    out = []
    for n in (vc_file.lay_children(lay) if lay else []):
        if not (n.get("name") or "").startswith("gel seg "):
            continue
        img = (n if n["kind"].get("type") == "image"
               else next((c for c in n["kind"].get("children") or []
                          if c["kind"].get("type") == "image"), None))
        if img is not None:
            out.append(img["kind"].get("key"))
    return out


def enabled(meta):
    """这个文档是不是目标行映射（新工程）—— 旧工程一律不做版本门禁，保字节不变。"""
    return lane_mapping.has_mapping(meta or {})


def committed(document, model, blobs, targets=None, path=None):
    """当前文档 → 拉直状态 dict；旧工程 / 还没跑 lanes-to-transform → None。

    一次绑住四样东西（spec §4），任何一样对不上都算过期：

      1. `ep-meta.transform.mapping_version` == 按**现在**的源锚点 / K 个目标高度 / 输出栅格
         重算出来的版本（重算只用文档数据，不读上次的 transform 记录）；
      2. `ep-meta.transform.blob_key` == 实际 PNG 字节的内容 key —— 手工换一张同尺寸图也躲不过；
      3. 实际像素栅格 == 当前映射算出来的 `(out_w_px, out_h_px)`。

    注意 `kind.key` 是 VectorCraft 的**节点 ID**（`file.place` 会给不透明 ID），不是内容 key：
    下游放置一律用它，但内容只跟 `vc_file.blob_key(字节)` 比。

    `targets` 给的是**本次**的目标高度（拖动草稿 / 显式批量值；.3 的 `lane_targets` 读回后
    传进来）：版本按生效值重算，而不是按已经提交的旧数组。
    """
    meta = model.get("meta") or {}
    if not lane_mapping.has_mapping(meta):
        return None
    if targets is not None:
        mapping = lane_mapping.mapping_of(meta)
        model = dict(model, meta=dict(meta, lane_mapping=dict(mapping, target_y_cm=list(targets))))
    node = vc_file.transformed_gel_node(document)
    if node is None:
        return None
    # 两种 key：`kind.key` 是 VectorCraft 的节点 ID（file.place 会给不透明 ID），
    # `transform.blob_key` 是内容 key（vc_file.blob_key(实际字节)）。只绑内容，不假设两者相等。
    key = node["kind"].get("key")
    png = blobs.get(key)
    if png is None:
        raise StaleGeometry("03 - Transformation 的拉直图不在文档里（节点 %s）"
                            "—— 重跑 `epcraft canvas lanes-to-transform`" % key)
    content_key = vc_file.blob_key(png)
    width, height = vc_file.png_size(png)
    _gel, source_png = wdoc.gel_png(document, blobs)
    try:
        record = figure.gel_mapping_record(model, source_png, width, height)
        plan = figure.gel_plan(model, vc_file.png_size(source_png)[0] / float(model["gel"]["width_cm"]))
    except lane_mapping.LaneMappingError as exc:
        # 目标高度改过 → 当前映射算出来的输出栅格与图上的实际栅格对不上，版本本身都算不出来。
        raise StaleGeometry("03 - Transformation 的拉直图与当前映射不符：%s\n"
                            "先跑 `epcraft canvas lanes-to-transform%s` 重画 —— 检带、剖面与导出都以"
                            "这张图为准。" % (exc, " " + path if path else "")) from None
    transform = meta.get("transform") or {}
    problems = []
    if transform.get("mapping_version") != record["mapping_version"]:
        problems.append("映射版本")
    if transform.get("blob_key") != content_key:
        problems.append("拉直图内容（transform.blob_key %s ≠ 实际字节 %s）"
                        % (short(transform.get("blob_key")), short(content_key)))
    if plan is not None and (plan["out_w_px"], plan["out_h_px"]) != (width, height):
        problems.append("输出栅格（%d×%d px ≠ 计划的 %d×%d）"
                        % (width, height, plan["out_w_px"], plan["out_h_px"]))
    return {"version": record["mapping_version"], "recorded": transform.get("mapping_version"),
            "ok": not problems, "problems": problems,
            "anchor_count": record["anchor_count"],
            "target_y_cm": list(record["target_y_cm"]),
            "out_w": width, "out_h": height, "key": key, "blob_key": content_key,
            "png": png, "source_png": source_png}


def _mismatch(state, path):
    rows = "、".join("%.4f" % v for v in state["target_y_cm"])
    return ("03 - Transformation 的拉直图不是按当前映射画的（%s）：\n"
            "- 当前 %s（K=%d，目标 %s cm，%d×%d px）\n"
            "- 记录 %s\n"
            "先跑 `epcraft canvas lanes-to-transform %s` 重画 —— 检带、剖面与导出都以这张图为准。"
            % ("、".join(state["problems"]), state["version"], state["anchor_count"], rows,
               state["out_w"], state["out_h"], short(state["recorded"]), path))


def require_transform(document, model, blobs, path):
    """→ 状态 dict（旧工程 → None）；拉直图缺失或版本不符 → StaleGeometry（点名要跑的命令）。"""
    if not lane_mapping.has_mapping((model.get("meta") or {})):
        return None
    state = committed(document, model, blobs, path=path)
    if state is None:
        raise StaleGeometry("03 - Transformation 缺 transformed gel —— 先跑 "
                            "`epcraft canvas lanes-to-transform %s`" % path)
    if not state["ok"]:
        raise StaleGeometry(_mismatch(state, path))
    return state


def marker_ok(meta, version):
    """这组 marker band 线是不是在当前映射上检的（没有记录 = 过期）。"""
    return (meta or {}).get("marker_mapping_version") == version


def sample_ok(meta, version):
    """这组样品带刻度 / override 是不是在当前映射上记的（没有记录 = 过期）。"""
    return (meta or {}).get("sample_mapping_version") == version


def stamp(stage, version):
    """检带阶段要写回的 ep-meta 键（只有这一个字段：版本号的唯一来源）。"""
    key = {"marker": "marker_mapping_version",
           "sample": "sample_mapping_version"}[stage]
    return {key: version}


def calibration_model(model, calibrated):
    """→ 分析用模型副本：marker 坐标系过期时拿掉 band 线。

    `profiles.analyze` 对「0 条标定线」本来就有明确口径（`calibration.points` 为空、
    marker 道不带、样品带 `mw_kda: null`）：旧 y 当作新 y 去插值才会给出看起来正常的错数字。
    其余字段（泳道、几何、marker 道号）原样保留，报告结构不变。
    """
    if calibrated:
        return model
    return dict(model, bands=[])


def board_stamp(model, state, stage):
    """画板来源戳：拉直图 + 它消费的检带结果（marker 影响标签，sample 影响剖面位置）。

    只记必要的版本：值不变时 `meta_op` 返回 None，所以同输入重跑仍是 0 改动。
    """
    meta = model.get("meta") or {}
    # `transform_key` 只是排障用的节点 ID（`object.transform copy:true` 复制时会换新 ID），
    # 比对用内容 key。画板上的胶段/像素来自同一张拉直图，内容不变就不算过期。
    stamp = {"transform_key": state["key"], "transform_blob_key": state["blob_key"],
             "mapping_version": state["version"],
             "marker_version": meta.get("marker_mapping_version")}
    if stage == "profile":
        stamp["sample_version"] = meta.get("sample_mapping_version")
    return stamp


def _check_stamp(meta, key, state, stage, what, command, path):
    got = meta.get(key) or {}
    if got.get("transform_blob_key"):
        same_transform = got["transform_blob_key"] == state["blob_key"]
    else:                                                   # 早期戳只有节点 ID
        same_transform = got.get("transform_key") == state["key"]
    need = {"mapping_version": state["version"],
            "marker_version": meta.get("marker_mapping_version")}
    if stage == "profile":
        need["sample_version"] = meta.get("sample_mapping_version")
    if not same_transform or any(got.get(k) != v for k, v in need.items()):
        raise StaleGeometry("%s 是按旧的拉直 / 检带结果画的（标签或峰位置会错位）—— 先跑 "
                            "`%s %s` 重画" % (what, command, path))


def require_boards(document, model, blobs, state, canvas_name, path):
    """导出前的画板新鲜度：要导的画板必须画在**当前**这张拉直图上（旧工程不检查）。"""
    if state is None:
        return
    meta = model.get("meta") or {}
    if canvas_name in ("figure", "all"):
        keys = _seg_keys(document)
        if not keys:
            raise StaleGeometry("04 - Figure 还没有胶段 —— 先跑 `epcraft canvas transform-to-figure %s`"
                                % path)
        # 胶段是 `object.transform copy:true` 的复制品：节点 ID 与 blob key 都是新的，
        # 只有**字节内容**能跟拉直图对上（同尺寸换图、改目标高度都会露馅）。
        stale = [k for k in keys
                 if not blobs.get(k) or vc_file.blob_key(blobs[k]) != state["blob_key"]]
        if stale:
            raise StaleGeometry("04 - Figure 的胶段嵌着旧的拉直图 —— 先跑 "
                                "`epcraft canvas transform-to-figure %s` 重画" % path)
        # 胶段字节相同也可能标签是旧的（目标高度变了、栅格恰好一致；或同一版拉直图上重检了
        # marker）：画板整体再绑一次「映射 + 消费到的检带版本」。
        _check_stamp(meta, "figure_state", state, "figure", "04 - Figure",
                     "epcraft canvas transform-to-figure", path)
    if canvas_name in ("profile", "all"):
        _check_stamp(meta, "profiles_state", state, "profile",
                     "05 - Profiles", "epcraft canvas transform-to-profile", path)
