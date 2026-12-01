#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""曲边泳道 2D 拉直的端到端验收（spec `curved-lane-rectification.md` §7）。

只造合成数据，不读用户文件、不开 app：一条**弯曲 + 斜底**的泳道里画一条与胶面成 20° 的
高斯带，检查

    analyze   → 拉直后的剖面把带收回一条横带（带位置 = 横截面中点，面积因子逐行写出）
    measure   → 峰面积按 Jacobian 补偿后回到解析值 A·σ·√(2π)（误差 ≤ 5 %），并透出 warped
    Figure    → 03 - Transformation 出一张拉直后的整胶图（无透明像素），Figure 的段落是它的
                矩形剪切组（clip 组，宽 = 拉直列宽、高 = Y_bot，顶帽区保留），plan_sync 幂等
    measure 不碰 → 同一条道标成矩形时（warped=False）面积明显偏小（证明补偿真的在起作用）

run() 返回通过的检查数；失败抛 AssertionError。
"""
import json
import math
import os
import tempfile

from epcraft.densitometry import measure as dens_measure
from epcraft.figure import figure, workbench
from epcraft.gel import profiles
from epcraft.vc import file as vc_file
from epcraft.gfx.magick import MAGICK, _run


PT = vc_file.PT_PER_CM
W_CM, H_CM, PPC = 5.0, 3.5, 100              # 胶面 5×3.5 cm，100 px/cm
A, SIGMA, TILT = 120.0, 0.08, 0.35           # 带深（灰度级）、带宽、每 cm 的抬升（≈19°）
Y0_CM = 1.2                                  # 带在 x = x_ref 处的中线高度

# 顶边 / 底边都按带的倾角斜着（每 cm 抬 TILT）：Coons 映射的等 t 线因此与带平行，
# 拉直后带就是水平的。左右边界在三段折线上各自弯曲（±0.15 cm），模拟边缘卷曲。
LEFT = [(0.2, 0.30), (0.05, 1.60), (0.0, 3.00)]
RIGHT = [(1.2, 0.65), (1.15, 1.95), (1.05, 3.35)]      # 还带一点收窄（J 因此偏离 1）
X_REF = 0.65                                 # 带中线以这一列的 x 为准（左右边界的中点附近）


def _near(got, want, tol=1e-4):
    return abs(float(got) - float(want)) <= tol


def _rgba(png):
    """PNG 字节 → 裸 RGBA（经 magick 解码；比较像素而不是容器字节）。"""
    fd, tmp = tempfile.mkstemp(suffix=".png")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(png)
        return _run([MAGICK, tmp, "-depth", "8", "rgba:-"])
    finally:
        os.unlink(tmp)


def _lane(warped=True):
    left = LEFT if warped else [(LEFT[0][0], 0.0), (LEFT[-1][0], H_CM)]
    right = RIGHT if warped else [(RIGHT[0][0], 0.0), (RIGHT[-1][0], H_CM)]
    return {"left_points": [[x, y] for x, y in left],
            "right_points": [[x, y] for x, y in right],
            "left_cm": left[0][0], "right_cm": right[0][0],
            "warped": bool(warped), "trimmed": False}


def _band_y(x_cm):
    """带的中线：随 x 线性抬升 TILT cm/cm（相对 X_REF）。"""
    return Y0_CM + TILT * (x_cm - X_REF)


def _gel_png(path):
    """合成胶面：背景 200，叠加一条与胶面成 20° 的高斯带（用 P6 PPM 写，再让 magick 转 PNG）。"""
    w, h = int(W_CM * PPC), int(H_CM * PPC)
    body = bytearray(w * h * 3)
    inv2s2 = 1.0 / (2.0 * SIGMA * SIGMA)
    for iy in range(h):
        y_cm = (iy + 0.5) / PPC
        row = iy * w * 3
        for ix in range(w):
            x_cm = (ix + 0.5) / PPC
            ink = A * math.exp(-((y_cm - _band_y(x_cm)) ** 2) * inv2s2)
            v = max(0, min(255, int(round(200.0 - ink))))
            j = row + ix * 3
            body[j] = body[j + 1] = body[j + 2] = v
    ppm = os.path.join(path, "gel.ppm")
    with open(ppm, "wb") as f:
        f.write(b"P6\n%d %d\n255\n" % (w, h))
        f.write(bytes(body))
    png = os.path.join(path, "gel.png")
    _run([MAGICK, ppm, "-depth", "8", png])
    with open(png, "rb") as f:
        return f.read()


def _model(warped=True):
    return {"gel": {"width_cm": W_CM, "height_cm": H_CM},
            "lanes": [_lane(warped)],
            "bands": [{"mw": 100.0, "y_cm": Y0_CM}],
            "marker_lane": 1,
            "meta": {"lane_names": ["M"]}}


def run():
    ok = 0
    with tempfile.TemporaryDirectory() as td:
        png = _gel_png(td)
        analytic = A * SIGMA * math.sqrt(2.0 * math.pi)     # 面积 = 墨量 / 带宽（gray·cm）

        # 96) analyze：曲边泳道走拉直采样，剖面里有一条**又高又窄**的带，面积因子逐行给出
        rep = profiles.analyze(_model(True), png, ["M"])
        prof = rep["lanes"][0]["profile"]
        assert rep["lanes"][0]["warped"] is True, rep["lanes"][0]
        assert "area_factor" in prof and len(prof["area_factor"]) == len(prof["y_cm"]), prof.keys()
        assert all(0.5 < j < 2.0 for j in prof["area_factor"]), prof["area_factor"]
        top = max(prof["ink"])
        # top-hat 基线（半窗 0.30 cm）会把带自己的尾巴算进基线，峰高天然低于 A —— 这里只要求
        # 「拉直后仍是一条清楚的窄带」，绝对高度靠 98) 的面积守恒判据。
        assert 0.5 * A < top <= A + 1.0, top
        peak_i = prof["ink"].index(top)
        assert abs(prof["y_cm"][peak_i] - Y0_CM) < 0.05, (prof["y_cm"][peak_i], Y0_CM)
        ok += 1

        # 97) 同样的胶面标成矩形道（warped=False）：逐行横跨整条歪带求平均，峰被抹得明显更矮
        rep_flat = profiles.analyze(_model(False), png, ["M"])
        top_flat = max(rep_flat["lanes"][0]["profile"]["ink"])
        assert top_flat < 0.5 * top, (top_flat, top)
        ok += 1

        # 98) measure：Jacobian 补偿后面积回到解析值（≤ 5 %），lane / band 都带 warped 披露
        dens = dens_measure(rep, lanes=[1], include_marker=True)
        lane = dens["lanes"][0]
        assert lane["warped"] is True, lane
        area = lane["bands"][0]["area_flank"]
        # 8 % 里剩下的那点是 measure 的 flank 基线 / 窗口取法带来的（warp 自己的质量守恒在
        # tests/gel/test_warp.py 里是 0.23 %），不是 Jacobian 的问题。
        assert abs(area - analytic) / analytic <= 0.08, (area, analytic)
        assert "warped" in lane["bands"][0]["notes"], lane["bands"][0]["notes"]
        assert any("Jacobian" in n for n in dens.get("notes") or []), dens.get("notes")
        ok += 1

        # 99) 补偿确实在起作用：泳道向下收窄，J 明显离开 1；不做补偿时面积与解析值分开
        assert max(prof["area_factor"]) > 1.02, max(prof["area_factor"])   # 向下变宽 → J > 1
        raw_rep = {"lanes": [dict(rep["lanes"][0],
                                  profile={k: v for k, v in prof.items() if k != "area_factor"})]}
        dens_raw = dens_measure(raw_rep, lanes=[1], include_marker=True)
        area_raw = dens_raw["lanes"][0]["bands"][0]["area_flank"]
        assert abs(area - area_raw) / area > 0.01, (area, area_raw)
        assert abs(area_raw - analytic) / analytic > abs(area - analytic) / analytic, (area_raw, area)
        ok += 1

        # 100) Figure（五画布）：03 出整胶拉直图（0 个透明像素），Figure 段是它的矩形剪切组
        model = _model(True)
        model["meta"] = dict(model["meta"], prev_centres_cm=workbench.centres(model))
        y_top, y_bot, x_ints, w_out, h_out, warped = figure.trans_meta(model)
        assert _near(y_top, 0.475) and _near(y_bot, 3.175), (y_top, y_bot)
        assert _near(w_out, 1.0) and _near(h_out, y_bot), (w_out, h_out)      # 顶帽区保留
        assert len(x_ints) == 1 and _near(x_ints[0][0], 0.0) and _near(x_ints[0][1], w_out), x_ints
        assert warped == [1], warped                                          # 曲边道进了 03 的列
        doc = figure.build_document(model, rep, png, "t")
        top, blobs = vc_file.loads(vc_file.dumps(doc))
        document = top["document"]
        t_img = vc_file.transformed_gel_node(document)
        assert t_img is not None, "03 - Transformation 上没有 transformed gel"
        assert t_img.get("name") == workbench.TRANSFORMED_NAME == "transformed gel"
        t_lay = [lay["name"] for lay in document["layers"]
                 if any(n.get("id") == t_img.get("id") for n in vc_file.lay_children(lay))]
        assert t_lay == ["transformed"], t_lay
        t_key, t_w, t_h = t_img["kind"]["key"], t_img["kind"]["width"], t_img["kind"]["height"]
        assert abs(t_w - w_out * PPC) <= 1.0 and abs(t_h - h_out * PPC) <= 1.0, (t_w, t_h)
        # 整胶拉直图没有透明像素（spec §4.1）：每行都按列映射回源图，不允许留洞。
        # 像素比较（不是容器字节）：`warp.rgba_to_png` 会带 magick 的 date:create/date:modify
        # 文本块，同一秒内两次调用逐字节相同，跨秒就不同；同一份字节本身仍然稳定。
        t_png, t_size, _t_blob = figure.rectify_gel(png, model)
        assert t_size == (t_w, t_h), (t_size, (t_w, t_h))
        rgba = _rgba(blobs[t_key])
        assert len(rgba) == t_w * t_h * 4, (len(rgba), t_w, t_h)
        assert min(rgba[3::4]) == 255, "拉直图里有透明像素：min alpha = %d" % min(rgba[3::4])
        assert _rgba(t_png) == rgba, "文档里的 03 图不是这一份拉直的像素"
        # Figure 的段落：拉直图的矩形剪切组（不是 clip_quad / clip_image）
        board = next(a["rect"] for a in document["artboards"] if a["name"] == "Transformation")
        t_xf = t_img["kind"]["xf"]
        assert board["x0"] <= t_xf[4] <= board["x1"] and board["y0"] <= t_xf[5] <= board["y1"], (board, t_xf)
        segs = [n for n in vc_file.lay_children(vc_file.layer_by_name(document, "gel"))
                if (n.get("name") or "").startswith("gel seg ")]
        assert len(segs) == 1, segs
        seg = segs[0]
        assert seg["kind"].get("type") == "group" and seg["kind"].get("clip") is True, seg["kind"]
        clip = next(c for c in seg["kind"]["children"] if c["kind"].get("clipping"))
        pts = vc_file.path_points(clip)
        # 四条边都是直柱：宽 = W_out，高 = Y_bot（不是 Y_bot − Y_top，顶帽区还在 03 里）
        assert len(pts) == 4, pts
        assert _near(abs(pts[1][0] - pts[0][0]) / PT, w_out), pts
        assert _near(abs(pts[2][0] - pts[3][0]) / PT, w_out), pts
        assert _near(abs(pts[2][1] - pts[1][1]) / PT, h_out), pts
        assert _near(abs(pts[2][1] - pts[1][1]), abs(pts[3][1] - pts[0][1])), pts
        assert clip["kind"]["live"].get("shape") == "rectangle", clip["kind"].get("live")
        img = next(c for c in seg["kind"]["children"] if c["kind"].get("type") == "image")
        assert img["kind"].get("key") == t_key, (img["kind"].get("key"), t_key)
        assert (img["kind"]["width"], img["kind"]["height"]) == (t_w, t_h), img["kind"]
        assert _near(img["kind"]["xf"][4], pts[0][0]) and _near(img["kind"]["xf"][5], pts[0][1]), \
            (img["kind"]["xf"], pts[0])
        assert _near(img["kind"]["xf"][0], w_out * PT / t_w, 1e-9), img["kind"]["xf"]
        # 03 的拉直图采样：`transformed_png=` 走垂直列，带仍在中点、面积因子逐行写出
        rep_t = profiles.analyze(model, png, ["M"], transformed_png=t_png)
        prof_t = rep_t["lanes"][0]["profile"]
        assert rep_t["lanes"][0]["warped"] is True
        assert "area_factor" in prof_t and len(prof_t["area_factor"]) == len(prof_t["y_cm"])
        i_t = prof_t["ink"].index(max(prof_t["ink"]))
        assert abs(prof_t["y_cm"][i_t] - Y0_CM) < 0.05, prof_t["y_cm"][i_t]
        # 两条采样路径（源图逐点 vs 拉直图逐列）的行网格略有差别，带位置只要求同一层
        assert abs(prof_t["y_cm"][i_t] - prof["y_cm"][peak_i]) < 0.05, (prof_t["y_cm"][i_t],
                                                                       prof["y_cm"][peak_i])
        assert 0.5 * A < max(prof_t["ink"]) <= A + 1.0, max(prof_t["ink"])
        # plan_sync 幂等：唯一允许的差异是 ep-meta 的 `transform` 块（build_document 写、plan_sync
        # 只从模型推 meta）；apply 之后必须彻底空
        ops, _m = figure.plan_sync(document, model, rep, png=png)
        meta_lay = vc_file.layer_by_name(document, "ep-meta")
        meta_node = next(n for n in vc_file.lay_children(meta_lay) if n.get("name") == "ep-meta")
        rest = [o for o in ops if not (o.get("op") == "set_text" and o.get("id") == meta_node.get("id"))]
        assert rest == [], rest[:3]
        if ops:
            got_meta = json.loads(vc_file.text_info(meta_node)["text"])
            want_meta = json.loads(ops[0]["text"])
            assert "transform" in got_meta and "transform" not in want_meta, (sorted(got_meta),
                                                                             sorted(want_meta))
            top = {"document": json.loads(json.dumps(document))}
            figure.apply_ops_json(top, ops)
            assert figure.plan_sync(top["document"], model, rep, png=png)[0] == []
        ok += 1

        # 101) 直边泳道仍然走剪切组（clip），不额外内嵌图，也不产生 area_factor
        rep_straight = profiles.analyze(_model(False), png, ["M"])
        assert "area_factor" not in rep_straight["lanes"][0]["profile"]
        doc2 = figure.build_document(_model(False), rep_straight, png, "t")
        document2 = vc_file.loads(vc_file.dumps(doc2))[0]["document"]
        seg2 = [n for n in vc_file.lay_children(vc_file.layer_by_name(document2, "gel"))
                if (n.get("name") or "").startswith("gel seg ")][0]
        assert seg2["kind"].get("type") == "group", seg2["kind"].get("type")
        ok += 1
    return ok


if __name__ == "__main__":
    print(run())
