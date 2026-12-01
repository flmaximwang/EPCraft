#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_lane_quad_acceptance — independent acceptance suite for ep-t27 (anchor-polyline lanes).

Written from the ticket and the conventions, not from the implementation: every expected number
below is re-derived here (piecewise-linear separator interpolation, midpoint-of-centres seams,
pixel-centre integration spans), so the suite can disagree with the code.

The model has no global `window` layer (spec `curved-lane-rectification.md` §2): every lane is
bounded by two open anchor polylines, `left_points` / `right_points`, whose first / last anchors
are the lane's top / bottom edge. A separator is a plain path (no `live`), so users can add
anchors; 2 anchors are a straight side (rectangle or trapezoid), 3+ a bent side. A lane is
`warped` when either side has 3+ anchors or its two top (or two bottom) anchors sit at different
y; flat 2-point trapezoids stay `warped=False` and keep the `clip_quad` Figure path.

What is asserted
----------------
1. Read-back, rectangular input: every lane is the two-anchor polyline pair with `left_cm` /
   `right_cm` aliasing the top anchors, all numbers unchanged and `warped` False.
2. Read-back, slanted separator: both anchors of the drawn line are kept (top and bottom x),
   `left_cm` / `right_cm` are the gel-top values, neighbours stay untouched two-anchor lines.
3. A separator drawn across part of the gel keeps exactly its own anchors: no extension to the
   gel edges and no invented anchors; the lane span follows the anchors' midpoint rule and rows
   outside the drawn segment extrapolate along it.
4. Profile sampling: for a quad the integration span is L(y)..R(y) per row, with the same
   pixel-centre rule and the same y grid as before; a fixture is used where the old
   midpoint-of-the-ends rectangle would have swallowed ink from the neighbouring lane and the
   per-row quad does not. The scalar `lane_profile(...)` keeps behaving like the old one.
5. Crossing separators: read-back refuses, names the offending pair of separators, and leaves
   the document byte-identical (no partial model).
6. validate(): a quad that is too narrow at the top or at the bottom, and a quad whose two
   edges cross, are refused; a folded side (anchor y not strictly increasing) is refused with
   the lane and the side named.
7. Figure: the gel clip is a quadrilateral (not a rectangle); its top edge is the seam from the
   top-row centres and its bottom edge the seam from the bottom-row centres, so a trimmed
   neighbour still splices by the midpoint rule; a lane label sits at the lane's gel-top centre.
8. Regression: a rectangular model produces the geometry captured from the current
   implementation (fixture `ep-t27_rect_golden.json`), the clip stays a live rectangle, and a
   re-plan is empty.
9. Sync: two trapezoids with the same bounding box but different vertices are distinguished
   (the clip is reshaped to the new vertices), and the second plan is empty.
10. Workbench IO: the export is `version 2` and carries `left_points` / `right_points` only (no
    `window`, no x aliases on the wire); a v1 payload is refused by version instead of being
    silently reinterpreted. A slanted export round-trips (import = no ops when the document
    already matches) and refuses narrow / discontinuous / crossing / malformed polylines.
11. fig.mw.json: a flat trapezoid carries the four endpoint keys with `left_cm` / `right_cm` as
    the gel-top values and no rectification note; a lane with a third anchor carries its
    polylines, sets `warped: true` and gets the "2D 拉直" note. The rectangular report is
    unchanged (it gained only `top_cm` / `bottom_cm` / `warped`), and the Profiles captions /
    axis are identical between the rectangular and the trapezoid render.
12. Writer: a quad model rendered by `workbench.add_workbench` / `figure.build_document` is
    read back unchanged (slanted separators, no flattening, no `live`), every separator keeps
    all of its anchors across a save/load round trip, and re-planning that document is empty.
    A separator given a third anchor reads back with all three and raises `warped`. Flattening
    the trapezoid produces the same bytes as the plain rectangle.

Run:  PYTHONPATH=src python -m tests.gel.test_lane_quad_acceptance
"""
import base64
import copy
import json
import math
import os
import struct
import zlib
from collections import Counter

from epcraft.figure import figure
from epcraft.gel import lanes as lane_select
from epcraft.gel import profiles
from epcraft.vc import file as vc_file
from epcraft.figure import workbench
from epcraft.figure import workbench_io

PT = vc_file.PT_PER_CM
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(HERE, "fixtures", "ep-t27_rect_golden.json")
TOL = 1e-4          # cm / pt tolerance for geometry read back through documents


# ---------------------------------------------------------------- helpers

def _golden():
    with open(FIXTURE, encoding="utf-8") as f:
        return json.load(f)


def _pts(ln, side):
    """The lane's own anchors for one side (cm), as plain [x, y] lists."""
    key = "left_points" if side == "left" else "right_points"
    return [[float(p[0]), float(p[1])] for p in ln[key]]


def _lane(left, right, trimmed=False):
    """A lane dict in the model's shape; `warped` is re-derived here, not taken from the library."""
    left = [[float(x), float(y)] for x, y in left]
    right = [[float(x), float(y)] for x, y in right]
    warped = (len(left) >= 3 or len(right) >= 3
              or abs(left[0][1] - right[0][1]) > 1e-4
              or abs(left[-1][1] - right[-1][1]) > 1e-4)
    return {"left_points": left, "right_points": right,
            "left_cm": left[0][0], "right_cm": right[0][0],
            "warped": warped, "trimmed": bool(trimmed)}


def _tops(model):
    """Refresh the stored gel-top centres so a slanted model's ep-meta is self-consistent."""
    model["meta"]["prev_centres_cm"] = [round((_pts(ln, "left")[0][0] + _pts(ln, "right")[0][0]) / 2.0, 4)
                                        for ln in model["lanes"]]
    return model


def _model_rect():
    return copy.deepcopy(_golden()["model"])


def _model_quad():
    """Golden rectangular model with separators 3 (and therefore lanes 2/3) slanted 2.30 → 2.60."""
    g = _golden()
    model = copy.deepcopy(g["model"])
    H = float(model["gel"]["height_cm"])
    model["lanes"][1] = _lane([[1.25, 0.0], [1.25, H]], [[2.30, 0.0], [2.60, H]],
                              trimmed=model["lanes"][1]["trimmed"])
    model["lanes"][2] = _lane([[2.30, 0.0], [2.60, H]], [[3.35, 0.0], [3.35, H]],
                              trimmed=model["lanes"][2]["trimmed"])
    return _tops(model)


def _model_quad_swapped():
    """Same bounding box as _model_quad, opposite slant: 2.60 at the top, 2.30 at the bottom.

    `left_cm` / `right_cm` are the gel-top values, so they move with the top row (the contract)."""
    g = _golden()
    model = copy.deepcopy(g["model"])
    H = float(model["gel"]["height_cm"])
    model["lanes"][1] = _lane([[1.25, 0.0], [1.25, H]], [[2.60, 0.0], [2.30, H]],
                              trimmed=model["lanes"][1]["trimmed"])
    model["lanes"][2] = _lane([[2.60, 0.0], [2.30, H]], [[3.35, 0.0], [3.35, H]],
                              trimmed=model["lanes"][2]["trimmed"])
    return _tops(model)


def _model_third_anchor():
    """Golden model with separator 3 bent through a middle anchor (2.30 → 2.45 → 2.60)."""
    m = _model_rect()
    H = float(m["gel"]["height_cm"])
    sep = [[2.30, 0.0], [2.45, H / 2.0], [2.60, H]]
    m["lanes"][1] = _lane([[1.25, 0.0], [1.25, H]], sep, trimmed=m["lanes"][1]["trimmed"])
    m["lanes"][2] = _lane(sep, [[3.35, 0.0], [3.35, H]], trimmed=m["lanes"][2]["trimmed"])
    return _tops(m)


def _png_gray(w, h, value=230):
    """A flat 8-bit greyscale PNG, written here so the 15-lane fixture needs no external asset.

    Only the `None` row filter is used; ImageMagick (through `profiles.gel_gray`) reads it like any
    other PNG. The fixture is about lane geometry, so a featureless gel face is deliberate."""
    raw = bytearray()
    row = bytes((value,)) * int(w)
    for _y in range(int(h)):
        raw.append(0)                                       # filter type 0
        raw.extend(row)

    def chunk(kind, data):
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", int(w), int(h), 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
            + chunk(b"IEND", b""))


def _model_fifteen(trim=(1, 15)):
    """Synthetic 15-lane gel (spec §10.6): 15 × 3 cm, pitch 1.0 cm, lane i spans (i−1)..i cm.

    `trim` is 1-based. The default trims only the two outer lanes, so lanes 2–14 form one run; the
    internal-gap fixture passes e.g. (1, 8, 15) to leave a trimmed lane between two runs."""
    n = 15
    H = 3.0
    edges = [float(i) for i in range(n + 1)]
    names = ["M"] + [str(i) for i in range(1, n)]
    lanes = [_lane([[edges[i], 0.0], [edges[i], H]], [[edges[i + 1], 0.0], [edges[i + 1], H]],
                   trimmed=(i + 1) in trim)
             for i in range(n)]
    return {"gel": {"width_cm": 15.0, "height_cm": H},
            "lanes": lanes,
            "bands": [{"mw": 100.0, "y_cm": 0.6}, {"mw": 50.0, "y_cm": 1.4},
                      {"mw": 25.0, "y_cm": 2.2}],
            "marker_lane": 2,
            "meta": {"lane_names": names,
                     "prev_centres_cm": [(edges[i] + edges[i + 1]) / 2.0 for i in range(n)],
                     "bands": [[100.0, 0.6], [50.0, 1.4], [25.0, 2.2]],
                     "dpi": 100, "marker_lane": 2}}


def _bounds(ln, y_cm, height_cm):
    """Independent re-derivation of the lane edge positions at one row.

    Piecewise linear along each side, extrapolating along the first / last segment outside the
    anchors' own y range (the same rule the sampler uses). `height_cm` is accepted for signature
    parity with the old fixture helper; the anchors carry their own y, so it is not used."""
    def x_at(side):
        pts = _pts(ln, side)
        y = float(y_cm)
        if y <= pts[0][1]:
            a, b = pts[0], pts[1]
        elif y >= pts[-1][1]:
            a, b = pts[-2], pts[-1]
        else:
            a, b = next((a, b) for a, b in zip(pts, pts[1:]) if a[1] <= y <= b[1])
        if abs(b[1] - a[1]) <= 1e-12:
            return a[0]
        return a[0] + (b[0] - a[0]) * (y - a[1]) / (b[1] - a[1])
    return x_at("left"), x_at("right")


def _row_span(a_cm, b_cm, n, ppc):
    """Pixel-centre rule of the sampler: ceil(a·ppc − 0.5) .. floor(b·ppc − 0.5), nearest column fallback."""
    lo = max(0, int(math.ceil(a_cm * ppc - 0.5)))
    hi = min(n - 1, int(math.floor(b_cm * ppc - 0.5)))
    if hi < lo:
        c = min(n - 1, max(0, int(round((a_cm + b_cm) / 2.0 * ppc - 0.5))))
        lo = hi = c
    return lo, hi


def _centres(model, y_cm, height_cm):
    return [round((_bounds(ln, y_cm, height_cm)[0] + _bounds(ln, y_cm, height_cm)[1]) / 2.0, 4)
            for ln in model["lanes"]]


def _expected_segs(model, keep, gap_cm):
    """Independent re-derivation of the Figure strips.

    Boundaries are the lanes' **own** edges: the first anchors of the run's two sides at the gel
    top, the last anchors at the gel bottom (canvas-pipeline spec §7 rule that drops the gel outside
    the lane grid). The gel image is placed at `dst − src_x0_top`, so source x maps to
    `dst + (x − src_x0_top)`; a strip therefore occupies `dst .. dst + (t1 − t0)` at the top and
    `dst + (b0 − t0) .. dst + (b1 − t0)` at the bottom. The splice gap is derived **per row**: the
    next strip starts far enough right that the narrowest of the two gaps (top/bottom) is exactly
    `gap_cm`, so slanted strips never overlap."""
    W = float(model["gel"]["width_cm"])
    n = len(model["lanes"])
    ks = sorted(set(int(k) for k in keep))
    runs = []
    for k in ks:
        if runs and k == runs[-1][-1] + 1:
            runs[-1].append(k)
        else:
            runs.append([k])

    def edge(where, first, last, last_index):
        def side(ln, which):
            pts = _pts(ln, which)
            return float(pts[0][0] if where == "top" else pts[-1][0])
        return side(model["lanes"][first - 1], "left"), side(model["lanes"][last - 1], "right")

    out, prev, cursor = [], None, 0.0
    for i, run in enumerate(runs):
        first, last = run[0], run[-1]
        t0, t1 = edge("top", first, last, n)
        b0, b1 = edge("bottom", first, last, n)
        if prev is not None:
            # previous strip's farthest right edge vs this strip's farthest-left bottom edge
            cursor = prev["dst"] + gap_cm + max(prev["t1"] - prev["t0"],
                                                (prev["b1"] - prev["t0"]) - (b0 - t0))
        seg = {"lanes": run, "dst": cursor, "t0": t0, "t1": t1, "b0": b0, "b1": b1,
               "top_w": t1 - t0}
        out.append(seg)
        prev = seg
    total = max(max(s["dst"] + (s["t1"] - s["t0"]), s["dst"] + (s["b1"] - s["t0"]))
                for s in out)
    return out, round(total, 6)


def _anchors(node):
    """Path node → its anchors in pt (works for a plain path, a curve, a clip path)."""
    return [tuple(a["p"]) for a in node["kind"]["path"]["subpaths"][0]["anchors"]]


def _seg_quad(node):
    """Clip node → its four anchors (TL, TR, BR, BL) in pt."""
    return _anchors(node)


def _clip_path(group):
    """The clipping path node inside a clip group."""
    return next(c for c in group["kind"]["children"] if c["kind"].get("clipping"))


def _clip_anchors(group):
    """Clip group → its clipping path anchors (TL, TR, BR, BL) in pt."""
    return _anchors(_clip_path(group))


def _clip_image(group):
    """Clip group → the image it reveals (the gel face; its `xf` maps source px → page pt)."""
    return next(c for c in group["kind"]["children"] if c["kind"].get("type") == "image")


def _segs(doc):
    """The gel-segment clip groups of a Figure document, in order."""
    return [n for n in vc_file.lay_children(vc_file.layer_by_name(doc, "gel"))
            if (n.get("name") or "").startswith("gel seg ")]


def _curve_points(node):
    return _anchors(node)


def _near(got, want, tol=TOL):
    return abs(got - want) <= tol


def _errors(model):
    """workbench.validate(...) returns the list of problems; join them for substring assertions."""
    errs = workbench.validate(model)
    assert isinstance(errs, list), "validate 应当返回错误列表，收到 %r" % (errs,)
    return "\n".join(errs)


def _expect(fn, *frags):
    """The call must fail, and the message must contain every fragment (Chinese text as shipped)."""
    try:
        fn()
    except (RuntimeError, ValueError, workbench.WorkbenchError) as exc:
        msg = str(exc)
        for frag in frags:
            assert frag in msg, "错误里没有 %r：%s" % (frag, msg)
        return msg
    raise AssertionError("应当报错（应当含 %r）" % (frags,))


def _expect_err(fn, *frags):
    return _expect(fn, *frags)


def _reduced(document):
    """Document → the geometry the acceptance compares (names, anchors, texts, clip/image of groups)."""
    out = {}
    for lay in document["layers"]:
        items = []
        for n in vc_file.lay_children(lay):
            k = n["kind"]
            if k["type"] == "group":
                items.append({"name": n.get("name"), "kind": "clip-group",
                              "clip": [_seg_quad(c) for c in k["children"]
                                       if c["kind"].get("clipping")],
                              "image": [[round(v, 6) for v in c["kind"]["xf"]] for c in k["children"]
                                        if c["kind"].get("type") == "image"]})
            elif k["type"] == "text":
                t = vc_file.text_info(n)
                items.append({"name": n.get("name"), "kind": "text", "text": t["text"],
                              "x": round(t["x"], 6), "y": round(t["y"], 6)})
            elif k["type"] == "image":
                items.append({"name": n.get("name"), "kind": "image",
                              "xf": [round(v, 6) for v in k["xf"]], "w": k["width"], "h": k["height"]})
            else:
                items.append({"name": n.get("name"), "kind": "path", "anchors": _seg_quad(n)})
        out[lay["name"]] = items
    return out


def _compare_reduced(got, want, what):
    assert sorted(got) == sorted(want), "%s：图层 %r != %r" % (what, sorted(got), sorted(want))
    for lay in sorted(want):
        a, b = got[lay], want[lay]
        assert len(a) == len(b), "%s / %s 图层：%d 个对象 != %d" % (what, lay, len(a), len(b))
        for i, (x, y) in enumerate(zip(a, b)):
            kind = y["kind"]
            if kind == "text":
                # ep-meta is JSON: compare its meaning, not its key order or separators
                want_t, got_t = y["text"], x.get("text")
                try:
                    same_text = json.loads(got_t) == json.loads(want_t)
                except (TypeError, ValueError):
                    same_text = got_t == want_t
                assert same_text and _near(x["x"], y["x"]) and _near(x["y"], y["y"]), \
                    "%s / %s 第 %d 个文字：%r != %r" % (what, lay, i, x, y)
            elif kind == "clip-group":
                assert len(x["clip"]) == len(y["clip"]) and len(x["image"]) == len(y["image"]), \
                       "%s / %s 第 %d 个剪切组形状不对：%r" % (what, lay, i, x)
                for ca, cb in zip(x["clip"], y["clip"]):
                    assert all(_near(p[0], q[0]) and _near(p[1], q[1]) for p, q in zip(ca, cb)), \
                       "%s / %s 第 %d 个剪切路径：%r != %r" % (what, lay, i, ca, cb)
                for ia, ib in zip(x["image"], y["image"]):
                    assert all(_near(p, q) for p, q in zip(ia, ib)), \
                       "%s / %s 第 %d 个图片 xf：%r != %r" % (what, lay, i, ia, ib)
            elif kind == "image":
                assert all(_near(p, q) for p, q in zip(x["xf"], y["xf"])) and \
                       (x["w"], x["h"]) == (y["w"], y["h"]), "%s / %s 第 %d 个图片：%r != %r" % (what, lay, i, x, y)
            else:
                assert x.get("name") == y.get("name") and \
                    all(_near(p[0], q[0]) and _near(p[1], q[1]) for p, q in zip(x["anchors"], y["anchors"])), \
                    "%s / %s 第 %d 条路径：%r != %r" % (what, lay, i, x, y)


def _fig_for(model, report, png, layout=None):
    doc = figure.build_document(model, report, png, "t27", layout=layout)
    top, _blobs = vc_file.loads(vc_file.dumps(doc))       # the re-loaded page, as plan_sync sees it
    return top["document"], doc


def _wb_for(model, png):
    doc = vc_file.new_doc("t27-wb")
    key, w, h = vc_file.add_image(doc, png)
    layers = workbench.make_layers(doc)
    workbench.add_workbench(doc, layers, model, key, w, h, x0=14.0)
    for j, text in enumerate(["M", "1", "2", "3"], 1):
        vc_file.lay_children(layers["labels"]).append(
            vc_file.text(doc, "label lane %d" % j, 20.0 + 20.0 * j, 4.0, text, size=6))
    return json.loads(vc_file.dumps(doc))["document"], doc


def _slant_doc(sep_index, x_top, x_bottom, window=None):
    """Golden Workbench document with one separator re-drawn through two explicit points.

    sep_index is 1-based over the lanes-layer separators, left to right. window = (top_cm,
    bottom_cm) is the y range of the **drawn segment**: a separator that only spans part of the
    gel is a legitimate polyline now (there is no window layer left to extend it to), so the
    read-back has to keep exactly those two anchors."""
    g = _golden()
    doc = copy.deepcopy(g["wb_doc"])
    gx, gy = 14.0 + workbench.MARGIN_CM * PT, workbench.MARGIN_CM * PT
    top, bottom = window or (0.0, float(g["model"]["gel"]["height_cm"]))
    nodes = sorted(vc_file.lay_children(vc_file.layer_by_name(doc, "lanes")),
                   key=lambda n: vc_file.path_points(n)[0][0])
    node = nodes[sep_index - 1]
    node["kind"]["path"]["subpaths"][0]["anchors"] = [
        {"p": [gx + x_top * PT, gy + top * PT]}, {"p": [gx + x_bottom * PT, gy + bottom * PT]}]
    return doc, (gx, gy), (top, bottom)


# ---------------------------------------------------------------- 1. read-back, rectangle

def check_rect_readback_is_unchanged():
    g = _golden()
    model, notes = workbench.from_document(g["wb_doc"])
    assert notes == [], notes
    assert model["lanes"] == g["model"]["lanes"], (model["lanes"], g["model"]["lanes"])
    for ln in model["lanes"]:
        assert set(ln) == {"left_points", "right_points", "left_cm", "right_cm", "warped", "trimmed"}, \
            "矩形泳道的键不对：%r" % (ln,)
        assert ln["warped"] is False, "矩形泳道不该标 warped：%r" % (ln,)
        assert len(ln["left_points"]) == 2 and len(ln["right_points"]) == 2, ln
        assert _near(ln["left_cm"], ln["left_points"][0][0]) and \
            _near(ln["right_cm"], ln["right_points"][0][0]), ln
    assert "window" not in g["model"], "模型里还有全局 window：%r" % (g["model"].get("window"),)
    assert workbench.centres(model) == g["model"]["meta"]["prev_centres_cm"], \
        (workbench.centres(model), g["model"]["meta"]["prev_centres_cm"])
    assert workbench.validate(model) == [], workbench.validate(model)
    # the lane bounds of a rectangle do not depend on the row
    for ln in model["lanes"]:
        for y in (0.0, 1.5, model["gel"]["height_cm"]):
            got = workbench.lane_bounds(ln, y, model["gel"]["height_cm"])
            assert _near(got[0], ln["left_cm"]) and _near(got[1], ln["right_cm"]), (y, got, ln)


# ---------------------------------------------------------------- 2. read-back, slant

def check_slant_readback_keeps_both_ends():
    g = _golden()
    doc, (gx, gy), _win = _slant_doc(3, 2.30, 2.60)
    model, notes = workbench.from_document(doc)
    assert notes == [], notes
    H = model["gel"]["height_cm"]
    l2, l3 = model["lanes"][1], model["lanes"][2]
    for ln, lt, lb, rt, rb in ((l2, 1.25, 1.25, 2.30, 2.60), (l3, 2.30, 2.60, 3.35, 3.35)):
        assert _near(_pts(ln, "left")[0][0], lt) and _near(_pts(ln, "left")[-1][0], lb), ln
        assert _near(_pts(ln, "right")[0][0], rt) and _near(_pts(ln, "right")[-1][0], rb), ln
        # the anchors are the drawn ends: top at y=0, bottom at y=H
        assert _near(_pts(ln, "left")[0][1], 0.0) and _near(_pts(ln, "left")[-1][1], H), ln
        assert _near(ln["left_cm"], lt) and _near(ln["right_cm"], rt), \
            "left_cm/right_cm 应是胶顶（y=0）值：%r" % (ln,)
        assert ln["warped"] is False, "平顶平底的 2 点梯形不该标 warped：%r" % (ln,)
    # both ends differ: the lane really is a trapezoid, not a constant width
    assert not _near(_pts(l2, "right")[0][0], _pts(l2, "right")[-1][0]), l2
    # untouched neighbours keep two vertical anchors
    for i in (0, 3):
        ln = model["lanes"][i]
        assert len(_pts(ln, "left")) == 2 and len(_pts(ln, "right")) == 2, ln
        assert _near(_pts(ln, "left")[0][0], _pts(ln, "left")[-1][0]) and \
            _near(_pts(ln, "right")[0][0], _pts(ln, "right")[-1][0]), ln
    # per-row bounds are the linear interpolation of the two ends
    for y in (0.0, 0.7, 1.25, H):
        lo, hi = workbench.lane_bounds(l3, y, H)
        assert _near(lo, 2.30 + (2.60 - 2.30) * (y / H)), (y, lo)
        assert _near(hi, 3.35), (y, hi)
        want = (2.30 + (2.60 - 2.30) * (y / H) + 3.35) / 2.0
        assert _near(workbench.lane_centre_at(l3, y, H), want), (y, workbench.lane_centre_at(l3, y, H), want)


def check_partial_separator_keeps_its_own_anchors():
    """A separator drawn across part of the gel is kept as drawn: anchors are never invented.

    The old model extended such a separator along its own line to the window's y = 0 / y = H.
    There is no window any more: the polyline is the geometry, its lane span is the midpoint of
    the two sides' first / last anchors, and rows outside the segment extrapolate along it."""
    g = _golden()
    doc, (gx, gy), (top, bottom) = _slant_doc(3, 2.30, 2.60, window=(0.40, 2.60))
    model, notes = workbench.from_document(doc)
    assert notes == [], notes
    H = model["gel"]["height_cm"]
    l2, l3 = model["lanes"][1], model["lanes"][2]
    for ln in (l2, l3):
        assert len(_pts(ln, "left")) == 2 and len(_pts(ln, "right")) == 2, \
            "读回给分隔线补了锚点：%r" % (ln,)
    assert _pts(l3, "left") == [[2.30, top], [2.60, bottom]], _pts(l3, "left")
    assert _pts(l2, "right") == _pts(l3, "left"), (l2, l3)
    assert _near(l3["left_cm"], 2.30) and _near(l2["right_cm"], 2.30), (l3["left_cm"], l2["right_cm"])
    # the analysis span is the midpoint of the two sides' first / last anchors (spec §3.3)
    assert workbench.lane_span_cm(l3) == ((top + 0.0) / 2.0, (bottom + H) / 2.0), workbench.lane_span_cm(l3)
    # rows outside the drawn segment extrapolate along that segment, without new anchors
    slope = (2.60 - 2.30) / (bottom - top)
    assert _near(workbench.lane_bounds(l3, 0.0)[0], 2.30 - slope * top, 2e-3), workbench.lane_bounds(l3, 0.0)
    assert _near(workbench.lane_bounds(l3, H)[0], 2.60 + slope * (H - bottom), 2e-3), \
        workbench.lane_bounds(l3, H)
    assert workbench.validate(model) == [], workbench.validate(model)


# ---------------------------------------------------------------- 3. per-row profile

def _discriminating_case():
    """Gel 5.0 × 3.0 cm at 100 px/cm: lane 2's right edge slants 2.30 (top) → 2.58 (bottom).

    A dark patch sits at x ∈ [2.40, 2.43] cm, y ∈ [0.30, 0.80] cm. Over those rows the true right
    edge is 2.328..2.375, so the patch is outside lane 2 — but the old midpoint rectangle (2.44)
    still covers it and pulls neighbour ink in. That is the leak the ticket is about."""
    W, H, PPC = 5.0, 3.0, 100.0
    w, h = int(W * PPC), int(H * PPC)
    gray = bytearray([205] * (w * h))
    for y in range(int(math.ceil(0.30 * PPC)), int(math.floor(0.80 * PPC)) + 1):
        for x in range(int(math.ceil(2.40 * PPC)), int(math.floor(2.43 * PPC)) + 1):
            gray[y * w + x] = 25
    lane = _lane([[1.25, 0.0], [1.25, H]], [[2.30, 0.0], [2.58, H]])
    return gray, w, h, PPC, lane, W, H


def check_quad_profile_is_per_row():
    gray, w, h, ppc, lane, W, H = _discriminating_case()
    ys, gs = profiles.sample_lane(gray, w, h, ppc, lane, 0.0, H)
    # same y grid as before (pixel centres)
    assert len(ys) == h and _near(ys[0], 0.5 / ppc, 1e-9) and _near(ys[-1], (h - 0.5) / ppc, 1e-9), \
        (len(ys), ys[:1], ys[-1:])
    want = []
    for i, y in enumerate(ys):
        lo_cm, hi_cm = _bounds(lane, y, H)
        xa, xb = _row_span(lo_cm, hi_cm, w, ppc)
        row = i * w
        want.append(sum(gray[row + x] for x in range(xa, xb + 1)) / float(xb - xa + 1))
    bad = [(ys[i], gs[i], want[i]) for i in range(len(gs)) if abs(gs[i] - want[i]) > 1e-9]
    assert not bad, "每行积分区间不是 L(y)..R(y)：%r" % (bad[:5],)
    # the fixture really is discriminating: the old midpoint rectangle would take the neighbour's ink
    old_hi = (2.30 + 2.58) / 2.0                         # 2.44, what the bug did
    xa, xb = _row_span(1.25, old_hi, w, ppc)
    worst = None
    for i, y in enumerate(ys):
        if not (0.30 <= y <= 0.80):
            continue
        row = i * w
        old = sum(gray[row + x] for x in range(xa, xb + 1)) / float(xb - xa + 1)
        drop = gs[i] - old          # how much brighter the quad window is than the old rectangle
        if worst is None or drop > worst[0]:
            worst = (drop, y, old, gs[i])
    assert worst is not None and worst[0] >= 2.0, \
        "夹具不够区分：旧矩形最多只暗 %.2f 灰度级（y=%.2f）" % (worst or (0.0, 0.0, 0, 0))[:2]
    # inside the patch rows the quad window sees pure background: no neighbour ink at all
    inside = [i for i, y in enumerate(ys) if 0.31 <= y <= 0.79]
    assert inside and all(abs(gs[i] - 205.0) < 1e-9 for i in inside), \
        [(ys[i], gs[i]) for i in inside if abs(gs[i] - 205.0) >= 1e-9][:3]
    # a constant-width (rectangle) lane still returns a constant width profile: the row spans are
    # identical at every y, i.e. the sampler did not turn every lane into a trapezoid
    rect_lane = _lane([[1.25, 0.0], [1.25, H]], [[2.44, 0.0], [2.44, H]])
    ys_r, gs_r = profiles.sample_lane(gray, w, h, ppc, rect_lane, 0.0, H)
    xa, xb = _row_span(1.25, 2.44, w, ppc)
    want_r = [sum(gray[i * w + x] for x in range(xa, xb + 1)) / float(xb - xa + 1) for i in range(h)]
    assert all(_near(a, b, 1e-9) for a, b in zip(gs_r, want_r)), "矩形泳道的剖面变了"


def check_lane_profile_scalars_still_work():
    """The old scalar entry point keeps the old behaviour (rectangles go through the same path)."""
    gray, w, h, ppc, lane, W, H = _discriminating_case()
    ys, gs = profiles.lane_profile(gray, w, h, ppc, 1.25, 2.44, 0.0, H)
    assert len(ys) == h
    xa, xb = _row_span(1.25, 2.44, w, ppc)
    want = [sum(gray[i * w + x] for x in range(xa, xb + 1)) / float(xb - xa + 1) for i in range(h)]
    assert all(_near(a, b, 1e-9) for a, b in zip(gs, want)), "标量入口的剖面变了"
    # a rectangle passed as a lane dict samples exactly like the scalars
    ys2, gs2 = profiles.sample_lane(
        gray, w, h, ppc, _lane([[1.25, 0.0], [1.25, H]], [[2.44, 0.0], [2.44, H]]), 0.0, H)
    assert (ys2, gs2) == (ys, gs), "矩形泳道字典与标量入口的剖面不一致"


# ---------------------------------------------------------------- 4. crossing separators

def _crossing_doc():
    """Separators 3 and 4 cross inside the gel (2.30→3.50 and 3.35→2.10)."""
    g = _golden()
    doc = copy.deepcopy(g["wb_doc"])
    gx, gy = 14.0 + workbench.MARGIN_CM * PT, workbench.MARGIN_CM * PT
    nodes = sorted(vc_file.lay_children(vc_file.layer_by_name(doc, "lanes")),
                   key=lambda n: vc_file.path_points(n)[0][0])
    for node, (x_top, x_bottom) in ((nodes[2], (2.30, 3.50)), (nodes[3], (3.35, 2.10))):
        node["kind"]["path"]["subpaths"][0]["anchors"] = [
            {"p": [gx + x_top * PT, gy]}, {"p": [gx + x_bottom * PT, gy + 3.0 * PT]}]
    return doc


def check_crossing_separators_refuse_and_change_nothing():
    doc = _crossing_doc()
    before = json.dumps(doc, sort_keys=True)
    msg = _expect(lambda: workbench.from_document(doc), "3", "4")
    assert ("相交" in msg) or ("交叉" in msg) or ("交错" in msg), msg
    assert json.dumps(doc, sort_keys=True) == before, "报错时改了文档"
    # validate() on the equivalent model says the same thing (it returns the list, never raises)
    H = 3.0
    crossed = copy.deepcopy(_model_rect())
    crossed["lanes"][1]["right_points"] = [[2.30, 0.0], [3.50, H]]
    crossed["lanes"][2]["left_points"] = [[2.30, 0.0], [3.50, H]]
    crossed["lanes"][2]["right_points"] = [[3.35, 0.0], [2.10, H]]
    crossed["lanes"][3]["left_points"] = [[3.35, 0.0], [2.10, H]]
    msg = _errors(crossed)
    assert "3" in msg and "4" in msg, msg
    assert ("相交" in msg) or ("交叉" in msg) or ("交错" in msg), msg


def check_non_crossing_slant_is_accepted():
    """Two slanted separators that do not cross must be read normally (no false positive)."""
    g = _golden()
    doc = copy.deepcopy(g["wb_doc"])
    gx, gy = 14.0 + workbench.MARGIN_CM * PT, workbench.MARGIN_CM * PT
    nodes = sorted(vc_file.lay_children(vc_file.layer_by_name(doc, "lanes")),
                   key=lambda n: vc_file.path_points(n)[0][0])
    for node, (x_top, x_bottom) in ((nodes[2], (2.20, 2.55)), (nodes[3], (3.35, 3.60))):
        node["kind"]["path"]["subpaths"][0]["anchors"] = [
            {"p": [gx + x_top * PT, gy]}, {"p": [gx + x_bottom * PT, gy + 3.0 * PT]}]
    model, notes = workbench.from_document(doc)
    assert notes == [], notes
    assert not workbench.validate(model), workbench.validate(model)
    l3 = model["lanes"][2]
    assert _near(_pts(l3, "left")[0][0], 2.20) and _near(_pts(l3, "left")[-1][0], 2.55), l3
    assert _near(_pts(l3, "right")[0][0], 3.35) and _near(_pts(l3, "right")[-1][0], 3.60), l3


# ---------------------------------------------------------------- 5. validate rules

def check_validate_quad_rules():
    m = _model_quad()
    assert _errors(m) == "", _errors(m)
    narrow_top = copy.deepcopy(m)
    # separator 3's top anchor moved right: the top edge of lane 3 is 3.34 → 3.35 = 0.01 cm
    for i, side in ((1, "right"), (2, "left")):
        narrow_top["lanes"][i][side + "_points"][0][0] = 3.34
        narrow_top["lanes"][i][side + "_cm"] = 3.34
    msg = _errors(narrow_top)
    assert "泳道 3" in msg and "几乎重合" in msg, msg
    assert "上边" in msg or "胶顶" in msg, msg
    narrow_bottom = copy.deepcopy(m)
    # the bottom edge of lane 2 is 1.25 → 1.26 = 0.01 cm
    for i, side in ((1, "right"), (2, "left")):
        narrow_bottom["lanes"][i][side + "_points"][-1][0] = 1.26
    msg = _errors(narrow_bottom)
    assert "泳道 2" in msg and "几乎重合" in msg, msg
    assert "下边" in msg or "胶底" in msg, msg
    crossed = copy.deepcopy(m)
    H = float(crossed["gel"]["height_cm"])
    crossed["lanes"][1]["right_points"] = [[2.30, 0.0], [3.50, H]]
    crossed["lanes"][2]["left_points"] = [[2.30, 0.0], [3.50, H]]
    crossed["lanes"][2]["right_points"] = [[3.35, 0.0], [2.10, H]]
    crossed["lanes"][3]["left_points"] = [[3.35, 0.0], [2.10, H]]
    msg = _errors(crossed)
    assert "3" in msg and "4" in msg, msg
    assert ("相交" in msg) or ("交叉" in msg) or ("交错" in msg), msg
    # a collapsed rectangle is reported per row now (both anchor rows are named), and the old
    # "delete the extra separator" advice stays
    rect = copy.deepcopy(_model_rect())
    for i, side in ((1, "right"), (2, "left")):
        rect["lanes"][i][side + "_points"] = [[1.26, p[1]] for p in _pts(rect["lanes"][i], side)]
        rect["lanes"][i][side + "_cm"] = 1.26
    msg = _errors(rect)
    assert "泳道 2 的上边几乎重合" in msg and "泳道 2 的下边几乎重合" in msg, msg
    assert "删掉多出来的那条线" in msg, msg


# ---------------------------------------------------------------- 6/7. Figure

def check_quad_clip_and_seams():
    """Quad clip: top edge from the top-row seams, bottom edge from the bottom-row seams."""
    g = _golden()
    png = base64.b64decode(g["png1_b64"])
    model = _model_quad()
    doc, _doc = _fig_for(model, g["report"], png)
    segs = _segs(doc)
    assert [n["name"] for n in segs] == ["gel seg 1", "gel seg 2"], [n["name"] for n in segs]
    keep = [1, 2, 4]                                     # lane 3 is trimmed in the golden model
    want, gel_w = _expected_segs(model, keep, figure.SPLICE_GAP_CM)
    assert len(want) == len(segs)
    # the Figure gel face origin: seg 1's left edge is the gel's left edge
    gx, gy = _clip_anchors(segs[0])[0]
    Hpt = model["gel"]["height_cm"] * PT
    for node, seg in zip(segs, want):
        tl, tr, br, bl = _clip_anchors(node)
        want_tl = (gx + seg["dst"] * PT, gy)
        want_tr = (gx + (seg["dst"] + (seg["t1"] - seg["t0"])) * PT, gy)
        want_br = (gx + (seg["dst"] + (seg["b1"] - seg["t0"])) * PT, gy + Hpt)
        want_bl = (gx + (seg["dst"] + (seg["b0"] - seg["t0"])) * PT, gy + Hpt)
        for got, exp, what in ((tl, want_tl, "TL"), (tr, want_tr, "TR"), (br, want_br, "BR"),
                               (bl, want_bl, "BL")):
            assert _near(got[0], exp[0]) and _near(got[1], exp[1]), \
                "%s 的 %s = %r，应为 %r" % (node["name"], what, got, exp)
        # the clip is a quadrilateral exactly when the expected edges differ per row
        top_w, bot_w = abs(tr[0] - tl[0]), abs(br[0] - bl[0])
        want_top, want_bot = (seg["t1"] - seg["t0"]) * PT, (seg["b1"] - seg["b0"]) * PT
        assert _near(top_w, want_top) and _near(bot_w, want_bot), \
            "%s 的宽 %.3f/%.3f 应为 %.3f/%.3f" % (node["name"], top_w, bot_w, want_top, want_bot)
        live = _clip_path(node)["kind"].get("live")
        if abs(want_top - want_bot) > 1e-6:
            assert live is None or live.get("shape") != "rectangle", \
                "%s 的剪切路径仍是 live 矩形：%r" % (node["name"], live)
        else:
            assert live is not None and live.get("shape") == "rectangle", \
                "%s 两边等宽，剪切路径应仍是 live 矩形（导出才逐像素一致）：%r" % (node["name"], live)
    # the first strip's right edge is lane 2's **own** right boundary (canvas-pipeline spec §7:
    # the gel outside the lanes is dropped): 2.30 at the top, 2.60 at the bottom. Relative to the
    # Figure gel origin it sits at (2.30 − 0.20) = 2.10 and (2.60 − 0.20) = 2.40 cm, because the
    # strip starts at lane 1's left edge (0.20), not at the gel edge (0.0).
    ct = _centres(model, 0.0, model["gel"]["height_cm"])
    cb = _centres(model, model["gel"]["height_cm"], model["gel"]["height_cm"])
    assert _near((ct[1] + ct[2]) / 2.0, 2.30) and _near((cb[1] + cb[2]) / 2.0, 2.45), (ct, cb)
    left_cm = float(_pts(model["lanes"][0], "left")[0][0])
    assert _near(left_cm, 0.20), left_cm
    tl, tr, br, bl = _clip_anchors(segs[0])
    assert _near((tr[0] - gx) / PT, 2.30 - left_cm), (tr, left_cm)
    assert _near((br[0] - gx) / PT, 2.60 - left_cm), (br, left_cm)


def check_splice_gap_never_overlaps_trapezoid_strips():
    """A trimmed lane between two trapezoid runs: the 0.15 cm break survives at both rows.

    Lane 2's right edge slants 2.30 → 2.60 and lane 3 is trimmed, so a layout that only adds up the
    top widths puts lane 4's left edge at 2.25 cm while lane 2's bottom already reaches 2.40 cm —
    the strips overlap by 0.15 cm at the gel bottom and the white break disappears. The gap is a
    real distance, so the next run starts after the farthest of the previous run's two right edges.
    """
    g = _golden()
    png = base64.b64decode(g["png1_b64"])
    doc, _d = _fig_for(_model_quad(), g["report"], png)
    segs = _segs(doc)
    assert len(segs) == 2, [n["name"] for n in segs]
    a, b = _clip_anchors(segs[0]), _clip_anchors(segs[1])
    gap_top = (b[0][0] - a[1][0]) / PT
    gap_bottom = (b[3][0] - a[2][0]) / PT
    assert gap_top >= figure.SPLICE_GAP_CM - 1e-9 and gap_bottom >= figure.SPLICE_GAP_CM - 1e-9, \
        "梯形段在胶底叠在一起：上行缝 %.4f cm，下行缝 %.4f cm（应 ≥ %.2f）" % (
            gap_top, gap_bottom, figure.SPLICE_GAP_CM)
    assert _near(min(gap_top, gap_bottom), figure.SPLICE_GAP_CM), (gap_top, gap_bottom)


def _model_double_slant():
    """Separators 2 (1.25 → 1.05) and 3 (2.30 → 2.60) both slanted: lane 2's top centre is not the
    average of its four corners, so a label anchored anywhere but the gel-top row lands elsewhere."""
    m = _model_quad()
    H = float(m["gel"]["height_cm"])
    m["lanes"][0] = _lane([[0.20, 0.0], [0.20, H]], [[1.25, 0.0], [1.05, H]],
                          trimmed=m["lanes"][0]["trimmed"])
    m["lanes"][1] = _lane([[1.25, 0.0], [1.05, H]], [[2.30, 0.0], [2.60, H]],
                          trimmed=m["lanes"][1]["trimmed"])
    return _tops(m)


def check_lane_label_sits_at_top_centre():
    g = _golden()
    png = base64.b64decode(g["png1_b64"])
    model = _model_double_slant()
    doc, _doc = _fig_for(model, g["report"], png)
    gx = _clip_anchors(_segs(doc)[0])[0][0]
    labels = {n["name"]: vc_file.text_info(n)
              for n in vc_file.lay_children(vc_file.layer_by_name(doc, "labels"))
              if n["kind"].get("type") == "text"}
    want, _w = _expected_segs(model, [1, 2, 4], figure.SPLICE_GAP_CM)
    ct = _centres(model, 0.0, model["gel"]["height_cm"])
    average = [(_pts(ln, "left")[0][0] + _pts(ln, "left")[-1][0]
                + _pts(ln, "right")[0][0] + _pts(ln, "right")[-1][0]) / 4.0 for ln in model["lanes"]]
    for lane in (1, 2, 4):
        seg = [x for x in want if lane in x["lanes"]][0]
        want_x = gx + (seg["dst"] + (ct[lane - 1] - seg["t0"])) * PT
        got = labels["label lane %d" % lane]["x"]
        assert _near(got, want_x, 0.02), "泳道 %d 标签 x = %r，应为胶顶中心 %r（四角中心 %r）" % (
            lane, got, want_x, gx + (seg["dst"] + (average[lane - 1] - seg["t0"])) * PT)
    # the trimmed lane keeps no label
    assert "label lane 3" not in labels, sorted(labels)
    # the analysis tags (lane numbers above the gel, on the Workbench board) use the same
    # gel-top centres; their origin is the Workbench gel image, not the Figure gel
    wb_gel = [n for n in vc_file.lay_children(vc_file.layer_by_name(doc, "gel"))
              if n["kind"].get("type") == "image" and n.get("name") == "gel"][0]
    wx = wb_gel["kind"]["xf"][4]
    tags = {n["name"]: vc_file.text_info(n) for n in vc_file.lay_children(
        vc_file.layer_by_name(doc, "analysis")) if n["kind"].get("type") == "text"}
    for lane in (1, 2, 3, 4):
        assert _near(tags["tag %d" % lane]["x"], wx + ct[lane - 1] * PT, 0.02), \
            "tag %d 不在胶顶中心：%r 应为 %r" % (lane, tags["tag %d" % lane]["x"],
                                             wx + ct[lane - 1] * PT)


def check_lane_angle_none_inherits_global():
    """ep-meta `lane_angles`: None = follow the global `label_angle.lane`; 0 is explicit upright.

    The storage keeps None for lanes with no per-lane angle (lead's config normalization), so the
    writer must not turn an inherited 90° into a stored per-lane 90°, and must not read an explicit
    0° as "unset" when the global angle is non-zero."""
    g = _golden()
    png = base64.b64decode(g["png1_b64"])
    model = _model_rect()
    model["meta"]["label_angle"] = {"lane": 90.0}
    model["meta"]["lane_angles"] = [None, 0.0, None, 30.0]     # 1 inherits, 2 explicit 0, 4 explicit 30
    doc, _d = _fig_for(model, g["report"], png)
    angles = {k: v["angle"] for k, v in _lane_labels(doc).items()}
    assert _near(angles[1], 90.0, 1e-6), "None 没有跟全局 90°：%r" % (angles,)
    assert _near(angles[2], 0.0, 1e-6), "显式 0° 被全局角度覆盖了：%r" % (angles,)
    assert _near(angles[4], 30.0, 1e-6), angles
    # the None slots survive the write-back (not baked into per-lane degrees)
    assert model["meta"]["lane_angles"] == [None, 0.0, None, 30.0], model["meta"]["lane_angles"]
    # changing the global angle moves the inherited lane, not the explicit ones
    model["meta"]["label_angle"] = {"lane": 45.0}
    doc2, _d2 = _fig_for(model, g["report"], png)
    angles2 = {k: v["angle"] for k, v in _lane_labels(doc2).items()}
    assert _near(angles2[1], 45.0, 1e-6) and _near(angles2[2], 0.0, 1e-6) \
        and _near(angles2[4], 30.0, 1e-6), angles2
    assert model["meta"]["lane_angles"] == [None, 0.0, None, 30.0], model["meta"]["lane_angles"]


def check_strips_keep_the_old_seam_rule():
    """lane_select.strips: today's dicts for rectangles, both rows for a slanted segment."""
    g = _golden()
    model = _model_rect()
    W = model["gel"]["width_cm"]
    ct = workbench.centres(model)
    old = lane_select.strips([1, 2, 4], ct, W)
    assert old == [{"lanes": [1, 2], "src_x0_cm": 0.0, "src_x1_cm": 2.30},
                   {"lanes": [4], "src_x0_cm": 3.40, "src_x1_cm": 5.0}], old
    for seg in old:
        # a rectangle is the same at both rows: if the bottom keys are present they must agree
        for k in ("src_x0_bottom_cm", "src_x1_bottom_cm"):
            if k in seg:
                top = seg[k.replace("_bottom_cm", "_cm")]
                assert _near(seg[k], top), "矩形泳道的 %s = %r 与上行的 %r 不一致" % (k, seg[k], top)
    # bottom-row centres of a rectangle are the same numbers → passing them changes nothing
    cb = workbench.centres(model, y_cm=model["gel"]["height_cm"])
    assert cb == ct
    try:
        same = lane_select.strips([1, 2, 4], ct, W, cb)
    except TypeError:
        raise AssertionError("lane_select.strips 没有接受 centres_bottom_cm 参数（契约要求）")
    for a, b in zip(same, old):
        for k in ("lanes", "src_x0_cm", "src_x1_cm"):
            assert a[k] == b[k], "矩形泳道传入上下两行中心后 %s 变了：%r != %r" % (k, a[k], b[k])
        assert _near(a.get("src_x0_bottom_cm", a["src_x0_cm"]), b["src_x0_cm"])
        assert _near(a.get("src_x1_bottom_cm", a["src_x1_cm"]), b["src_x1_cm"])
    # a slanted model: the segment carries its own bottom edges, seams still midpoints of centres
    quad = _model_quad()
    H = quad["gel"]["height_cm"]
    ct2 = workbench.centres(quad, y_cm=0.0)
    cb2 = workbench.centres(quad, y_cm=H)
    segs = lane_select.strips([1, 2, 4], ct2, W, cb2)
    assert [s["lanes"] for s in segs] == [[1, 2], [4]], segs
    want0 = (0.0, 2.30, 0.0, 2.45)
    want1 = (3.40, 5.0, 3.475, 5.0)
    for seg, want in zip(segs, (want0, want1)):
        got = (seg["src_x0_cm"], seg["src_x1_cm"],
               seg["src_x0_bottom_cm"], seg["src_x1_bottom_cm"])
        assert all(_near(a, b) for a, b in zip(got, want)), \
            "段 %r 的两行边缘 %r 应为 %r" % (seg["lanes"], got, want)
        # the gel is full width at both rows, so a first/last segment must span 0..W there too
        if seg["lanes"][0] == 1:
            assert _near(seg["src_x0_cm"], 0.0) and _near(seg["src_x0_bottom_cm"], 0.0), seg
        if seg["lanes"][-1] == len(quad["lanes"]):
            assert _near(seg["src_x1_cm"], W) and _near(seg["src_x1_bottom_cm"], W), seg


# ---------------------------------------------------------------- 6b. canvas-pipeline §10.6

def _fig_for_fifteen(trim):
    """15-lane synthetic gel → (model, report, Figure document, the reloaded document)."""
    model = _model_fifteen(trim)
    png = _png_gray(1500, 300)
    rep = profiles.analyze(model, png, model["meta"]["lane_names"])
    doc, _doc = _fig_for(model, rep, png)
    return model, rep, doc


def _lane_labels(doc):
    """The `label lane n` texts on the Figure, keyed by original lane number."""
    out = {}
    for n in vc_file.lay_children(vc_file.layer_by_name(doc, "labels")):
        nm = n.get("name") or ""
        if n["kind"].get("type") == "text" and nm.startswith("label lane "):
            out[int(nm.rsplit(" ", 1)[1])] = vc_file.text_info(n)
    return out


def check_spec_10_6_fifteen_lanes_trim_ends():
    """§10.6: 15 lanes, trim 1 and 15 → only lanes 2–14, width = Σ lane widths within 1 px.

    The gel face is 15 cm wide with a 1 cm pitch, so lane 2 starts at 1.0 cm and lane 14 ends at
    14.0 cm: the Figure must show exactly that 13.0 cm, not the whole gel and not the old
    midpoint-to-midpoint range (which would keep 0.5 cm of gel on each side)."""
    model, _rep, doc = _fig_for_fifteen((1, 15))
    segs = _segs(doc)
    assert len(segs) == 1, "两端各 trim 一道应当只剩一整段：%r" % [n["name"] for n in segs]
    # lanes 2–14 appear, 1 and 15 do not
    labels = _lane_labels(doc)
    assert sorted(labels) == list(range(2, 15)), "Figure 上的泳道号不对：%r" % (sorted(labels),)
    # the rendered gel is the kept lanes' own boundaries
    tl, tr, br, bl = _clip_anchors(segs[0])
    want_cm = sum(_pts(ln, "right")[0][0] - _pts(ln, "left")[0][0] for ln in model["lanes"][1:14])
    assert _near((tr[0] - tl[0]) / PT, want_cm, 1e-6), \
        "Figure 胶段宽 %.6f cm，应为 Σ 泳道宽 %.6f cm" % ((tr[0] - tl[0]) / PT, want_cm)
    assert _near((br[0] - bl[0]) / PT, want_cm, 1e-6)          # rectangular lanes: same at the bottom
    # 1 px at the 300 dpi export used for the Figure
    got_px = (tr[0] - tl[0]) / 72.0 * 300.0
    want_px = want_cm / 2.54 * 300.0
    assert abs(got_px - want_px) <= 1.0, "导出宽 %.3f px，期望 %.3f px（差 > 1 px）" % (got_px, want_px)
    # the gel left of lane 2 / right of lane 14 is gone: the clip maps source 1.0 .. 14.0 cm
    img = _clip_image(segs[0])
    assert _near((tl[0] - img["kind"]["xf"][4]) / PT, 1.0, 1e-6), \
        "胶面左缘没落在第 2 道左边：源 x = %.4f cm" % ((tl[0] - img["kind"]["xf"][4]) / PT,)
    assert _near((tr[0] - img["kind"]["xf"][4]) / PT, 14.0, 1e-6), \
        "胶面右缘没落在第 14 道右边：源 x = %.4f cm" % ((tr[0] - img["kind"]["xf"][4]) / PT,)
    # a rendered document re-plans to nothing (idempotence of the same acceptance fixture)
    ops, _m = figure.plan_sync(doc, model, _rep)
    assert ops == [], "15 道 trim 1,15 刚 render 完 re-plan 不幂等：%r" % (ops[:3],)


def check_spec_10_6_internal_trim_keeps_gap():
    """§10.6: a trimmed lane in the middle keeps a 0.15 cm white break between the two runs.

    Trimming lane 8 leaves runs 2–7 and 9–14. The break is a real 0.15 cm white band with no gel
    object in it (the handoff conventions keep the break itself as the disclosure and forbid an
    extra drawn line); the labels keep the original lane numbers, so the missing 8 is visible."""
    model, rep, doc = _fig_for_fifteen((1, 8, 15))
    segs = _segs(doc)
    assert len(segs) == 2, "中间 trim 一道应当得到两段：%r" % [n["name"] for n in segs]
    a, b = _clip_anchors(segs[0]), _clip_anchors(segs[1])
    gap_top = (b[0][0] - a[1][0]) / PT
    gap_bottom = (b[3][0] - a[2][0]) / PT
    assert _near(gap_top, figure.SPLICE_GAP_CM, 1e-6), "上行拼缝 %.6f cm，应为 0.15 cm" % gap_top
    assert _near(gap_bottom, figure.SPLICE_GAP_CM, 1e-6), "下行拼缝 %.6f cm，应为 0.15 cm" % gap_bottom
    assert gap_top > 0.0 and gap_bottom > 0.0, (gap_top, gap_bottom)
    # the break is clean white: the Figure gel layer holds nothing but the two clips (the
    # Workbench copy of the gel face is the one other object in that layer, on the board above)
    extras = [n.get("name") for n in vc_file.lay_children(vc_file.layer_by_name(doc, "gel"))
              if not (n.get("name") or "").startswith("gel seg ") and n.get("name") != "gel"]
    assert extras == [], "拼缝里/胶层里多了对象：%r" % (extras,)
    # the two runs are exactly lanes 2–7 and 9–14 (own boundaries 1.0..7.0 and 8.0..14.0)
    for seg, (src0, src1) in zip(segs, ((1.0, 7.0), (8.0, 14.0))):
        img = _clip_image(seg)
        tl, tr, _br, _bl = _clip_anchors(seg)
        assert _near((tl[0] - img["kind"]["xf"][4]) / PT, src0, 1e-6), (seg["name"], src0)
        assert _near((tr[0] - img["kind"]["xf"][4]) / PT, src1, 1e-6), (seg["name"], src1)
    labels = _lane_labels(doc)
    assert sorted(labels) == [i for i in range(2, 15) if i != 8], "中间的 8 号没 trim 掉：%r" % (sorted(labels),)
    # output width = Σ kept lane widths + one 0.15 cm gap, within 1 px at the 300 dpi export
    want_cm = sum(_pts(ln, "right")[0][0] - _pts(ln, "left")[0][0] for ln in model["lanes"][1:14]
                  if not ln["trimmed"]) + figure.SPLICE_GAP_CM
    got_px = (b[1][0] - a[0][0]) / 72.0 * 300.0
    want_px = want_cm / 2.54 * 300.0
    assert abs(got_px - want_px) <= 1.0, "导出宽 %.3f px，期望 %.3f px（差 > 1 px）" % (got_px, want_px)
    ops, _m = figure.plan_sync(doc, model, rep)
    assert ops == [], "中间 trim 刚 render 完 re-plan 不幂等：%r" % (ops[:3],)


def check_rect_render_is_unchanged():
    """Trapezoid degree 0 → the Figure follows the **lane-interior** rule (deliberate change).

    This check used to compare the whole Figure against geometry captured from the pre-change
    implementation, which cut segments at the midpoints between neighbouring lane centres and so
    kept the gel margins left of lane 1 and right of the last lane. canvas-pipeline spec §7 drops
    that gel: a rectangular run is now exactly `left_cm(第 1 道) .. right_cm(最后一道)`. The stored
    `fig_layers` reduction is re-captured with the polyline model, so the whole Figure is compared
    again (the Workbench writer was already guarded byte for byte by `wb_layers`)."""
    g = _golden()
    png = base64.b64decode(g["png1_b64"])
    model = _model_rect()
    doc, _doc = _fig_for(model, g["report"], png)
    keep = [i for i, ln in enumerate(model["lanes"], 1) if not ln["trimmed"]]
    want, gel_w = _expected_segs(model, keep, figure.SPLICE_GAP_CM)
    assert _near(gel_w, sum(_pts(ln, "right")[0][0] - _pts(ln, "left")[0][0]
                            for ln in model["lanes"] if not ln["trimmed"])
                 + (len(want) - 1) * figure.SPLICE_GAP_CM), gel_w
    segs = _segs(doc)
    assert len(segs) == len(want), [n["name"] for n in segs]
    gx, gy = _clip_anchors(segs[0])[0]
    for node, seg in zip(segs, want):
        tl, tr, br, bl = _clip_anchors(node)
        assert _near((tl[0] - gx) / PT, seg["dst"]) and _near((tr[0] - gx) / PT,
                                                              seg["dst"] + (seg["t1"] - seg["t0"])), \
            "%s 的宽度不符合泳道内部规则：%r" % (node["name"], (tl, tr))
        assert _near((tr[0] - tl[0]) / PT, seg["top_w"]), (node["name"], tr, tl)
    fig = next(a for a in doc["artboards"] if a["name"] == "Figure")
    assert _near((fig["rect"]["x1"] - fig["rect"]["x0"]) / PT >= gel_w, True)
    # a rectangle clip must stay a live rectangle (that is what makes the export pixel-identical)
    for node in [n for n in vc_file.lay_children(vc_file.layer_by_name(doc, "gel"))
                 if (n.get("name") or "").startswith("gel seg ")]:
        clip = next(c for c in node["kind"]["children"] if c["kind"].get("clipping"))
        assert clip["kind"]["live"].get("shape") == "rectangle", \
            "矩形情况下的剪切路径成了普通路径：%r" % (clip["kind"].get("live"),)
    # the Workbench writer is captured too (and the whole Figure, re-captured for polyline lanes)
    wbdoc, _d = _wb_for(model, png)
    _compare_reduced(_reduced(wbdoc), g["wb_layers"], "Workbench")
    _compare_reduced(_reduced(doc), g["fig_layers"], "Figure")
    # and re-planning the unchanged document does nothing
    ops, _meta = figure.plan_sync(doc, model, g["report"])
    assert ops == [], ops[:3]


def check_sync_distinguishes_equal_bbox_trapezoids():
    g = _golden()
    png = base64.b64decode(g["png1_b64"])
    m_a, m_b = _model_quad(), _model_quad_swapped()
    doc_a, _d = _fig_for(m_a, g["report"], png)
    report_b = profiles.analyze(m_b, png, ["M", "1", "2", "3"])
    ops, _meta = figure.plan_sync(doc_a, m_b, report_b)
    # expected seg 1 vertices for the swapped slant: top-right 2.45, bottom-right 2.30
    want, _w = _expected_segs(m_b, [1, 2, 4], figure.SPLICE_GAP_CM)
    seg1 = [n for n in _segs(doc_a) if n.get("name") == "gel seg 1"][0]
    gx, gy = _clip_anchors(seg1)[0]
    Hpt = m_b["gel"]["height_cm"] * PT
    s = want[0]
    exp = [(gx + s["dst"] * PT, gy),
           (gx + (s["dst"] + (s["t1"] - s["t0"])) * PT, gy),
           (gx + (s["dst"] + (s["b1"] - s["t0"])) * PT, gy + Hpt),
           (gx + (s["dst"] + (s["b0"] - s["t0"])) * PT, gy + Hpt)]
    reshapes = [o for o in ops if o["op"] == "reshape"]
    assert reshapes, "两个梯形 bbox 相同、顶点不同，sync 却没reshape：%r" % (ops[:5],)
    hit = [o for o in reshapes if len(o["points"]) == 4 and
           all(_near(p[0], q[0]) and _near(p[1], q[1]) for p, q in zip(o["points"], exp))]
    assert hit, "没有把胶段剪成新梯形：%r / 期望 %r" % ([o["points"] for o in reshapes[:2]], exp)
    # applying it and planning again converges
    top = {"document": copy.deepcopy(doc_a)}
    figure.apply_ops_json(top, ops)
    doc_a2 = top["document"]
    ops2, _m2 = figure.plan_sync(doc_a2, m_b, report_b)
    assert ops2 == [], ops2[:3]
    # the first plan on the document that already matches is empty
    doc_b, _d = _fig_for(m_b, report_b, png)
    assert figure.plan_sync(doc_b, m_b, report_b)[0] == []


# ---------------------------------------------------------------- 9. IO

def check_io_export_is_points_only_v2():
    """The wire format is the polyline model: version 2, left_points / right_points, no window.

    The old check pinned `version 1` plus the four `*_top_cm` keys and read a v1 payload as
    rectangles. The clean break (spec §2.2 / §6.1) removes that shape, so the equivalent checks
    are: the export carries the anchors and no aliases / window, the round trip is op-free, and a
    v1 payload is refused by version instead of being silently reinterpreted."""
    g = _golden()
    model, _n = workbench.from_document(g["wb_doc"])
    ex = json.loads(json.dumps(workbench_io.build_export(g["wb_doc"], model)))
    assert ex == g["export"], "矩形导出的 JSON 变了：\n%r\n%r" % (ex, g["export"])
    assert ex["version"] == 2, ex["version"]
    assert "window" not in ex, sorted(ex)
    for ln in ex["lanes"]:
        assert set(ln) == {"left_points", "right_points", "trimmed", "name"}, \
            "导出泳道多了键：%r" % (ln,)
        assert len(ln["left_points"]) >= 2 and len(ln["right_points"]) >= 2, ln
    good = workbench_io.validate_export(ex, model)
    assert set(good["lanes"][0]) >= {"left_points", "right_points", "trimmed"}, good["lanes"][0]
    ops, _meta, _lines, _warns = workbench_io.plan_import(g["wb_doc"], model, good)
    assert ops == [], ops[:3]
    # an old v1 payload (window + left_cm/right_cm lanes) is refused by name — no silent upgrade
    old = json.loads(json.dumps(ex))
    old["version"] = 1
    old["window"] = {"top_cm": 0.0, "bottom_cm": 3.0}
    msg = _expect(lambda: workbench_io.validate_export(old, model), "version", "2")
    assert "window" in msg, msg


def check_io_quad_round_trip():
    g = _golden()
    png = base64.b64decode(g["png1_b64"])
    quad = _model_quad()
    wbdoc, _d = _wb_for(quad, png)
    ex = json.loads(json.dumps(workbench_io.build_export(wbdoc, quad)))
    assert ex["version"] == 2, ex["version"]
    l2, l3 = ex["lanes"][1], ex["lanes"][2]
    for ln in (l2, l3):
        assert len(ln["left_points"]) == 2 and len(ln["right_points"]) == 2, ln
    assert _near(l2["right_points"][0][0], 2.30) and _near(l2["right_points"][-1][0], 2.60), l2
    assert _near(l3["left_points"][0][0], 2.30) and _near(l3["left_points"][-1][0], 2.60), l3
    assert l2["right_points"] == l3["left_points"], (l2["right_points"], l3["left_points"])
    norm = workbench_io.validate_export(ex, quad)
    ops, _meta, _lines, _warns = workbench_io.plan_import(wbdoc, quad, norm)
    assert ops == [], "梯形导出原样导入却要改文档：%r" % (ops[:4],)
    # the round trip through JSON keeps the anchors
    again = workbench_io.validate_export(json.loads(json.dumps(ex)), quad)
    assert again["lanes"] == norm["lanes"], (again["lanes"], norm["lanes"])


def check_io_rejects_bad_polylines():
    g = _golden()
    quad = _model_quad()
    png = base64.b64decode(g["png1_b64"])
    wbdoc, _d = _wb_for(quad, png)
    good = json.loads(json.dumps(workbench_io.build_export(wbdoc, quad)))
    # a top edge narrower than the 0.02 cm minimum
    bad = copy.deepcopy(good)
    bad["lanes"][2]["left_points"][0][0] = 3.34
    _expect(lambda: workbench_io.validate_export(bad, quad), "几乎重合")
    # a top edge that does not meet the previous lane
    bad = copy.deepcopy(good)
    bad["lanes"][2]["left_points"][0][0] = 2.45
    _expect(lambda: workbench_io.validate_export(bad, quad), "不连续")
    # a lane without its right polyline must be refused cleanly
    bad = copy.deepcopy(good)
    bad["lanes"][1].pop("right_points")
    msg = _expect(lambda: workbench_io.validate_export(bad, quad), "right_points")
    assert "缺少" in msg, msg
    # a side with fewer than the two anchors a separator needs
    bad = copy.deepcopy(good)
    bad["lanes"][1]["right_points"] = bad["lanes"][1]["right_points"][:1]
    _expect(lambda: workbench_io.validate_export(bad, quad), "至少要 2 个锚点")
    # a folded side (y not strictly increasing) — the polyline is not a separator
    bad = copy.deepcopy(good)
    bad["lanes"][1]["right_points"] = [[2.30, 0.0], [2.60, 2.0], [2.45, 1.0]]
    _expect(lambda: workbench_io.validate_export(bad, quad), "y 必须严格递增")
    # separators 3 and 4 cross inside the gel (continuity kept, so it is purely a crossing)
    bad = copy.deepcopy(good)
    bad["lanes"][1]["right_points"] = [[2.30, 0.0], [3.50, 3.0]]
    bad["lanes"][2]["left_points"] = [[2.30, 0.0], [3.50, 3.0]]
    bad["lanes"][2]["right_points"] = [[3.35, 0.0], [2.10, 3.0]]
    bad["lanes"][3]["left_points"] = [[3.35, 0.0], [2.10, 3.0]]
    bad["lanes"][3]["right_points"] = [[4.60, 0.0], [4.60, 3.0]]
    msg = _expect(lambda: workbench_io.validate_export(bad, quad), "3", "4")
    assert ("相交" in msg) or ("交叉" in msg) or ("交错" in msg), msg
    # plan_import refuses the same payload before producing any op
    try:
        ops = workbench_io.plan_import(wbdoc, quad, bad)[0]
    except (RuntimeError, ValueError, workbench.WorkbenchError) as exc:
        msg = str(exc)
        assert ("相交" in msg) or ("交叉" in msg) or ("交错" in msg), msg
        assert "3" in msg and "4" in msg, msg
    else:
        raise AssertionError("交叉的导入没报错，还给了 %d 个操作" % len(ops))


# ---------------------------------------------------------------- 10. report

def check_report_carries_lane_geometry_and_notes():
    """The report describes the lane geometry: span + top-row aliases, plus polylines when warped.

    The old flat-trapezoid report carried the four `*_top_cm` / `*_bottom_cm` keys; in the
    polyline model a flat trapezoid is not warped (spec §3.1), so what the report must state is
    the analysis span (`top_cm` / `bottom_cm`), the gel-top x aliases, and `warped`. A lane with a
    third anchor is warped and must hand the consumer both polylines plus the disclosure note."""
    g = _golden()
    png = base64.b64decode(g["png1_b64"])
    quad = _model_quad()
    rep = profiles.analyze(quad, png, ["M", "1", "2", "3"])
    l2, l3 = rep["lanes"][1], rep["lanes"][2]
    for ln, want in ((l2, quad["lanes"][1]), (l3, quad["lanes"][2])):
        assert ln["warped"] is False, "平顶平底的 2 点梯形不该标 warped：%r" % (ln,)
        assert _near(ln["top_cm"], 0.0) and _near(ln["bottom_cm"], 3.0), ln
        assert _near(ln["right_cm"], _pts(want, "right")[0][0]), "报告的 right_cm 应是胶顶值：%r" % (ln,)
        assert _near(ln["left_cm"], _pts(want, "left")[0][0]), "报告的 left_cm 应是胶顶值：%r" % (ln,)
        # if the report does spell the trapezoid out, the numbers must be the model's anchors
        if "right_top_cm" in ln:
            assert _near(ln["right_top_cm"], _pts(want, "right")[0][0]) and \
                _near(ln["right_bottom_cm"], _pts(want, "right")[-1][0]), ln
        if "left_top_cm" in ln:
            assert _near(ln["left_top_cm"], _pts(want, "left")[0][0]) and \
                _near(ln["left_bottom_cm"], _pts(want, "left")[-1][0]), ln
    assert not _near(_pts(quad["lanes"][1], "right")[0][0],
                     _pts(quad["lanes"][1], "right")[-1][0]), "夹具不是斜的"
    # a flat trapezoid is not warped, so it gets no 2D-rectification note
    assert not [n for n in rep["notes"] if ("曲边" in n) or ("拉直" in n)], rep["notes"]
    # a third anchor makes the lane warped: the report carries both polylines and says why
    rep_w = profiles.analyze(_model_third_anchor(), png, ["M", "1", "2", "3"])
    l3w = rep_w["lanes"][2]
    assert l3w["warped"] is True, l3w
    assert l3w["left_points"] == [[2.30, 0.0], [2.45, 1.5], [2.60, 3.0]], l3w["left_points"]
    assert l3w["right_points"] == [[3.35, 0.0], [3.35, 3.0]], l3w["right_points"]
    hit = [n for n in rep_w["notes"] if ("泳道 3" in n) and ("2D 拉直" in n)]
    assert hit, "曲边泳道没有 2D 拉直说明：%r" % (rep_w["notes"],)
    assert "（3 / 2 个锚点）" in hit[0], hit[0]
    # rectangles keep the captured report (it only gained top_cm / bottom_cm / warped)
    rep_rect = profiles.analyze(_model_rect(), png, ["M", "1", "2", "3"])
    assert json.dumps(rep_rect, sort_keys=True) == json.dumps(g["report"], sort_keys=True), \
        "矩形输入的 report 变了"
    for ln in rep_rect["lanes"]:
        assert ln["warped"] is False and _near(ln["top_cm"], 0.0) and _near(ln["bottom_cm"], 3.0), ln
        assert not any(k.endswith("_top_cm") or k.endswith("_bottom_cm") for k in ln), ln


def check_profiles_board_is_unaffected():
    """Captions and the y axis of the Profiles board do not depend on the trapezoid."""
    g = _golden()
    png = base64.b64decode(g["png1_b64"])
    rect_doc, _d = _fig_for(_model_rect(), g["report"], png)
    quad = _model_quad()
    rep = profiles.analyze(quad, png, ["M", "1", "2", "3"])
    quad_doc, _d = _fig_for(quad, rep, png)
    a = {n["name"]: vc_file.text_info(n)
         for n in vc_file.lay_children(vc_file.layer_by_name(rect_doc, "profiles"))
         if n["kind"].get("type") == "text"}
    b = {n["name"]: vc_file.text_info(n)
         for n in vc_file.lay_children(vc_file.layer_by_name(quad_doc, "profiles"))
         if n["kind"].get("type") == "text"}
    assert sorted(a) == sorted(b), "%r\n%r" % (sorted(a), sorted(b))
    for nm in sorted(a):
        if nm.startswith("caption") or nm.startswith("axis"):
            assert a[nm]["text"] == b[nm]["text"] and _near(a[nm]["x"], b[nm]["x"], 0.02) \
                and _near(a[nm]["y"], b[nm]["y"], 0.02), "%s 变了：%r / %r" % (nm, a[nm], b[nm])
    # the x mapping (window top..bottom → plot width) is the same: both curves start and end on it
    for nm in ("curve 1", "curve 2"):
        pa = _curve_points(next(n for n in vc_file.lay_children(
            vc_file.layer_by_name(rect_doc, "profiles")) if n["name"] == nm))
        pb = _curve_points(next(n for n in vc_file.lay_children(
            vc_file.layer_by_name(quad_doc, "profiles")) if n["name"] == nm))
        assert _near(pa[0][0], pb[0][0], 0.02) and _near(pa[-1][0], pb[-1][0], 0.02), (nm, pa[:1], pb[:1])
        # the row grid (y of the curve) belongs to the Profiles board, not to the lane geometry
        assert len(pa) >= 2 and len(pb) >= 2


# ---------------------------------------------------------------- 11. writer round trip

def check_quad_survives_render_and_readback():
    g = _golden()
    png = base64.b64decode(g["png1_b64"])
    quad = _model_double_slant()          # two slanted separators → a true trapezoid in the middle
    doc, _d = _fig_for(quad, g["report"], png)
    lanes = vc_file.lay_children(vc_file.layer_by_name(doc, "lanes"))
    assert len(lanes) == len(quad["lanes"]) + 1, [n.get("name") for n in lanes]
    for n in lanes:
        assert "live" not in n["kind"], "分隔线又带 live 了：%r" % (n["kind"].get("live"),)
        assert len(vc_file.path_points(n)) == 2, vc_file.path_points(n)
    # the writer must draw slanted separators: some lane line has two different x values
    slanted = [n for n in lanes if abs(_anchors(n)[0][0] - _anchors(n)[1][0]) > 1.0]
    assert slanted, "render 把斜的分隔线画直了：没有一条两端 x 不同的分隔线"
    gel_img = [n for n in vc_file.lay_children(vc_file.layer_by_name(doc, "gel"))
               if n["kind"].get("type") == "image" and n.get("name") == "gel"][0]
    gx, gy = gel_img["kind"]["xf"][4], gel_img["kind"]["xf"][5]   # Workbench gel face origin
    # separator 2 is 1.25 → 1.05, separator 3 is 2.30 → 2.60 (both 1-based over the separators)
    for top, bottom in ((1.25, 1.05), (2.30, 2.60)):
        hit = [n for n in lanes if _near((_anchors(n)[0][0] - gx) / PT, top, 1e-3)]
        assert hit, "分隔线（胶顶 %.2f cm）没画出来" % top
        (xa, ya), (xb, yb) = _anchors(hit[0])
        assert _near((xb - gx) / PT, bottom, 1e-3), \
            "分隔线应当从 %.2f 斜到 %.2f，画出来是 %.4f → %.4f" % (
                top, bottom, (xa - gx) / PT, (xb - gx) / PT)
        # the drawn line spans the lane's own anchor y range (the model has no window to clip to)
        assert _near((yb - ya) / PT, quad["gel"]["height_cm"], 1e-3), \
            "分隔线只画了 %.4f cm，应为整条锚点跨度" % ((yb - ya) / PT)
    # the Workbench document reads back as the same quad
    back, notes = workbench.from_document(doc)
    assert notes == [], notes
    assert len(back["lanes"]) == len(quad["lanes"])
    for i, (ln, want) in enumerate(zip(back["lanes"], quad["lanes"]), 1):
        for side in ("left", "right"):
            assert len(_pts(ln, side)) == len(_pts(want, side)), (i, side, ln, want)
            assert all(_near(a, b, 1e-3) for p, q in zip(_pts(ln, side), _pts(want, side))
                       for a, b in zip(p, q)), (i, side, _pts(ln, side), _pts(want, side))
        for k in ("left_cm", "right_cm"):
            assert _near(ln[k], want[k], 1e-3), (i, k, ln[k], want[k])
        assert ln["trimmed"] == want["trimmed"] and ln["warped"] == want["warped"], (i, ln, want)
    assert not workbench.validate(back), workbench.validate(back)
    ops, _m = figure.plan_sync(doc, quad, g["report"])
    assert ops == [], "刚 render 的梯形文档 re-plan 不幂等：%r" % (ops[:4],)


# ---------------------------------------------------------------- 12. zero-slant regression

def check_zero_slant_quad_renders_like_a_rectangle():
    """Trapezoid degree 0 is just a rectangle in the polyline model.

    The old model could carry four `*_top_cm` / `*_bottom_cm` keys with both rows equal ("trapezoid
    degree 0"). The polyline model has one shape only, so the equivalent check is: flattening the
    trapezoid (setting each side's bottom anchor x to its top anchor x) leaves exactly the
    rectangle's lanes, measurements and rendered bytes — no anchor-row bookkeeping leaks into the
    rectangle path, and the clip stays a live rectangle."""
    g = _golden()
    png = base64.b64decode(g["png1_b64"])
    m_r = _model_rect()
    m_z = _model_quad()
    for ln in m_z["lanes"]:
        for side in ("left", "right"):
            pts = _pts(ln, side)
            for p in pts:
                p[0] = pts[0][0]
            ln[side + "_points"] = pts
        ln["left_cm"] = _pts(ln, "left")[0][0]
        ln["right_cm"] = _pts(ln, "right")[0][0]
        ln["warped"] = False
    assert m_z["lanes"] == m_r["lanes"], (m_z["lanes"], m_r["lanes"])
    rep_z = profiles.analyze(m_z, png, ["M", "1", "2", "3"])
    rep_r = profiles.analyze(m_r, png, ["M", "1", "2", "3"])
    # the only allowed report difference is the carried geometry itself: the measurements must match
    for a, b in zip(rep_z["lanes"], rep_r["lanes"]):
        assert a["profile"] == b["profile"], "零斜度的梯形采样结果与矩形不同（泳道 %d）" % a["lane"]
        assert a["noise"] == b["noise"] and a["bands"] == b["bands"], (a["lane"], a["noise"], b["noise"])
        assert a["warped"] is False, a
    # rendering (which only looks at y/grey) must be byte-identical
    b_z = vc_file.dumps(figure.build_document(m_z, rep_z, png, "t27"))
    b_r = vc_file.dumps(figure.build_document(m_r, rep_r, png, "t27"))
    assert b_z == b_r, "零斜度的梯形模型导出与矩形不是逐字节一致（%d vs %d 字节）" % (len(b_z), len(b_r))
    # and the rectangle keeps the live-rectangle clip path when rendered from anchor polylines
    top, _blobs = vc_file.loads(b_z)
    rendered = top["document"]
    for node in [n for n in vc_file.lay_children(vc_file.layer_by_name(rendered, "gel"))
                 if (n.get("name") or "").startswith("gel seg ")]:
        clip = next(c for c in node["kind"]["children"] if c["kind"].get("clipping"))
        assert clip["kind"]["live"].get("shape") == "rectangle", \
            "零斜度被当成四边形剪了：%r" % (clip["kind"].get("live"),)
    # a rendered zero-slant model reads back as plain two-anchor rectangles
    back, notes = workbench.from_document(rendered)
    assert notes == [], notes
    for ln in back["lanes"]:
        assert set(ln) == {"left_points", "right_points", "left_cm", "right_cm", "warped", "trimmed"}, ln
        assert ln["warped"] is False, ln
        assert len(ln["left_points"]) == 2 and len(ln["right_points"]) == 2, ln


# ---------------------------------------------------------------- 13. new-model acceptance

def check_writer_emits_live_free_polylines():
    """Every separator is a plain anchor path (no `live`) and keeps its anchors across save/load.

    Spec §2.1: `live.shape == "line"` would let VectorCraft drag / rotate the line but not insert an
    intermediate anchor, so the writer must use `vc_file.polyline` and the saved file must carry the
    anchors only."""
    g = _golden()
    png = base64.b64decode(g["png1_b64"])
    model = _model_rect()
    raw = vc_file.new_doc("t27-live")
    key, w, h = vc_file.add_image(raw, png)
    layers = workbench.make_layers(raw)
    workbench.add_workbench(raw, layers, model, key, w, h, x0=14.0)
    assert "lanes" in layers, "没有 lanes 图层"
    assert '"live"' not in json.dumps(layers["lanes"]), "lanes 图层的 JSON 里还有 live"
    # save → load: the file that reaches VectorCraft is what gets inspected
    top, _blobs = vc_file.loads(vc_file.dumps(raw))
    doc = top["document"]
    lay = vc_file.layer_by_name(doc, "lanes")
    nodes = vc_file.lay_children(lay)
    assert len(nodes) == len(model["lanes"]) + 1, [n.get("name") for n in nodes]
    assert '"live"' not in json.dumps(lay), "存盘后 lanes 图层又出现了 live"
    for n in nodes:
        assert "live" not in n["kind"], "分隔线带了 live：%r" % (n["kind"].get("live"),)
        assert n["kind"]["path"]["subpaths"][0].get("closed") is False, n
        assert len(vc_file.path_points(n)) >= 2, vc_file.path_points(n)
    # geometry: n+1 separators, each the lane's own anchor line
    gx, gy = 14.0 + workbench.MARGIN_CM * PT, workbench.MARGIN_CM * PT
    got = sorted((vc_file.path_points(n) for n in nodes), key=lambda pts: pts[0][0])
    for gp, wp in zip(got, workbench.lane_separators(model)):
        assert len(gp) == len(wp), (gp, wp)
        assert all(_near((a - gx) / PT, x) and _near((b - gy) / PT, y)
                   for (a, b), (x, y) in zip(gp, wp)), (gp, wp)


def check_third_anchor_reads_back_warped():
    """A separator given a third anchor reads back with all three and the lane becomes warped."""
    g = _golden()
    png = base64.b64decode(g["png1_b64"])
    doc = copy.deepcopy(g["wb_doc"])
    gx, gy = 14.0 + workbench.MARGIN_CM * PT, workbench.MARGIN_CM * PT
    nodes = sorted(vc_file.lay_children(vc_file.layer_by_name(doc, "lanes")),
                   key=lambda n: vc_file.path_points(n)[0][0])
    target = [(2.30, 0.0), (2.45, 1.5), (2.60, 3.0)]
    nodes[2]["kind"]["path"]["subpaths"][0]["anchors"] = [
        {"p": [gx + x * PT, gy + y * PT]} for x, y in target]
    model, notes = workbench.from_document(doc)
    assert notes == [], notes
    l2, l3 = model["lanes"][1], model["lanes"][2]
    assert len(_pts(l3, "left")) == 3 and len(_pts(l2, "right")) == 3, (l2["right_points"], l3["left_points"])
    assert _pts(l3, "left") == [[2.30, 0.0], [2.45, 1.5], [2.60, 3.0]], _pts(l3, "left")
    assert _pts(l2, "right") == _pts(l3, "left"), (l2["right_points"], l3["left_points"])
    assert l2["warped"] is True and l3["warped"] is True, (l2["warped"], l3["warped"])
    assert _near(l2["right_cm"], 2.30) and _near(l3["left_cm"], 2.30), (l2["right_cm"], l3["left_cm"])
    assert workbench.validate(model) == [], workbench.validate(model)
    assert _near(workbench.lane_bounds(l3, 1.5)[0], 2.45), workbench.lane_bounds(l3, 1.5)
    assert workbench.lane_span_cm(l3) == (0.0, 3.0), workbench.lane_span_cm(l3)
    # the writer keeps all three anchors too (round trip through a document)
    wbdoc, _d = _wb_for(model, png)
    back, n2 = workbench.from_document(wbdoc)
    assert n2 == [], n2
    assert _pts(back["lanes"][2], "left") == _pts(l3, "left"), (back["lanes"][2]["left_points"],
                                                                l3["left_points"])
    assert back["lanes"][2]["warped"] is True, back["lanes"][2]
    assert workbench.validate(back) == [], workbench.validate(back)


def check_folded_separator_is_refused():
    """A separator whose anchors are not strictly top-to-bottom is refused, naming lane and side."""
    g = _golden()
    doc = copy.deepcopy(g["wb_doc"])
    gx, gy = 14.0 + workbench.MARGIN_CM * PT, workbench.MARGIN_CM * PT
    nodes = sorted(vc_file.lay_children(vc_file.layer_by_name(doc, "lanes")),
                   key=lambda n: vc_file.path_points(n)[0][0])
    folded = [(2.30, 0.0), (2.60, 2.0), (2.45, 1.0)]     # y goes down then back up: folded
    nodes[2]["kind"]["path"]["subpaths"][0]["anchors"] = [
        {"p": [gx + x * PT, gy + y * PT]} for x, y in folded]
    before = json.dumps(doc, sort_keys=True)
    msg = _expect(lambda: workbench.from_document(doc), "泳道 2", "右边界", "严格递增")
    assert "锚点要自上而下排" in msg, msg
    assert json.dumps(doc, sort_keys=True) == before, "报错时改了文档"
    # validate() on the equivalent model says the same, for both lanes that share the separator
    model = copy.deepcopy(_model_rect())
    model["lanes"][1]["right_points"] = [list(p) for p in folded]
    model["lanes"][2]["left_points"] = [list(p) for p in folded]
    msg = _errors(model)
    assert "泳道 2" in msg and "右边界" in msg and "严格递增" in msg, msg
    assert "泳道 3" in msg and "左边界" in msg, msg


def check_edge_specs_and_fresh_plan_sync():
    """The `analysis` layer gets exactly two guide lines per lane, and a fresh document re-plans empty.

    Spec §2.3: with the window layer gone, the top / bottom edge previews are what show the user
    where a lane begins and ends, so the writer and `plan_sync` must agree on them exactly (any
    drift would make the first sync after render non-idempotent)."""
    g = _golden()
    png = base64.b64decode(g["png1_b64"])
    model = _model_rect()
    specs = workbench.edge_specs(model, 0.0, 0.0)
    assert len(specs) == 2 * len(model["lanes"]), len(specs)
    assert all(sp["layer"] == "analysis" for sp in specs), specs[0]
    assert [sp["name"] for sp in specs] == [n for i in range(1, len(model["lanes"]) + 1)
                                            for n in ("edge %d.1" % i, "edge %d.2" % i)], specs
    doc, _d = _fig_for(model, g["report"], png)
    lay = vc_file.layer_by_name(doc, "analysis")
    assert lay is not None, "Figure 文档没有 analysis 图层"
    lines = [n for n in vc_file.lay_children(lay) if n["kind"].get("type") == "path"]
    assert len(lines) == 2 * len(model["lanes"]), [n.get("name") for n in lines]
    assert Counter(n.get("name") for n in lines) == Counter(
        {"edge %d.%d" % (i, k): 1 for i in range(1, len(model["lanes"]) + 1)
         for k in (1, 2)}), [n.get("name") for n in lines]
    # each pair joins the first (or last) anchors of the lane's two sides, in the Workbench gel frame
    wb_gel = [n for n in vc_file.lay_children(vc_file.layer_by_name(doc, "gel"))
              if n["kind"].get("type") == "image" and n.get("name") == "gel"][0]
    gx, gy = wb_gel["kind"]["xf"][4], wb_gel["kind"]["xf"][5]
    for i, ln in enumerate(model["lanes"], 1):
        pair = [n for n in lines if n.get("name") in ("edge %d.1" % i, "edge %d.2" % i)]
        assert len(pair) == 2, (i, len(pair))
        got = sorted((vc_file.line_ends(n) for n in pair), key=lambda e: e[0][1])
        for row, idx in ((0, 0), (1, -1)):
            lp, rp = _pts(ln, "left")[idx], _pts(ln, "right")[idx]
            want = ((gx + lp[0] * PT, gy + lp[1] * PT), (gx + rp[0] * PT, gy + rp[1] * PT))
            ga, gb = got[row]
            assert _near(ga[0], want[0][0]) and _near(ga[1], want[0][1]) and \
                _near(gb[0], want[1][0]) and _near(gb[1], want[1][1]), (i, row, (ga, gb), want)
    ops, _m = figure.plan_sync(doc, model, g["report"])
    assert ops == [], "刚 render 的文档 re-plan 不幂等：%r" % (ops[:3],)


CHECKS = (
    check_rect_readback_is_unchanged,
    check_slant_readback_keeps_both_ends,
    check_partial_separator_keeps_its_own_anchors,
    check_quad_profile_is_per_row,
    check_lane_profile_scalars_still_work,
    check_crossing_separators_refuse_and_change_nothing,
    check_non_crossing_slant_is_accepted,
    check_validate_quad_rules,
    check_quad_clip_and_seams,
    check_splice_gap_never_overlaps_trapezoid_strips,
    check_lane_label_sits_at_top_centre,
    check_lane_angle_none_inherits_global,
    check_strips_keep_the_old_seam_rule,
    check_spec_10_6_fifteen_lanes_trim_ends,
    check_spec_10_6_internal_trim_keeps_gap,
    check_rect_render_is_unchanged,
    check_sync_distinguishes_equal_bbox_trapezoids,
    check_io_export_is_points_only_v2,
    check_io_quad_round_trip,
    check_io_rejects_bad_polylines,
    check_report_carries_lane_geometry_and_notes,
    check_profiles_board_is_unaffected,
    check_quad_survives_render_and_readback,
    check_zero_slant_quad_renders_like_a_rectangle,
    check_writer_emits_live_free_polylines,
    check_third_anchor_reads_back_warped,
    check_folded_separator_is_refused,
    check_edge_specs_and_fresh_plan_sync,
)


def run():
    """Run the acceptance suite; returns the number of passed checks."""
    for check in CHECKS:
        check()
    print("test_lane_quad_acceptance %d/%d 通过" % (len(CHECKS), len(CHECKS)))
    return len(CHECKS)


if __name__ == "__main__":
    try:
        run()
    except (AssertionError, NotImplementedError) as exc:
        import sys
        sys.stderr.write("[!] %s\n" % exc)
        raise SystemExit(1)
