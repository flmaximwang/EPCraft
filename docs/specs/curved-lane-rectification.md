# Spec: Curved-Lane 2D Rectification & Anchor-Bounded Workbench

Status: **Implemented (rectification geometry & 5-canvas flow superseded by `docs/specs/five-canvas-quad-rectification.md`)**
Date: 2026-12-01
Scope: `epcraft` Workbench geometry, VectorCraft path representation, 2D lane rectification, Figure-first transitions, Profiles/MW, and Jacobian-compensated Densitometry.

---

## 1. Problem & Goals

Electrophoresis gels frequently suffer from severe edge curl ("smile") where outer lanes — most commonly the Marker ladder in lane 1 — bend across multiple segments while their lower bands tilt by 15°–30°.

EPCraft currently has three structural limitations that prevent handling such lanes:

1. **Live-line lock-in**: `lanes` separators and `window` lines are emitted with `"live": {"shape": "line"}` (`vc_file.line` / `shape.line`), so VectorCraft treats them as 2-point parametric live lines where users cannot natively insert intermediate anchor points.
2. **2-point geometry & clip-only Figure**: `workbench.from_document` reads only `line_ends` (first and last anchors) and models non-vertical lanes as straight 4-corner trapezoids (`QUAD_KEYS`). Figure renders trapezoids via `clip_quad` without pixel rectification, leaving bent lanes and tilted bands uncorrected.
3. **Profile-before-Figure latency**: `pipeline.STAGES` runs `workbench-to-profile` before `workbench-to-figure`, and `transitions.cmd_workbench_to_figure` currently runs full `profiles.analyze()` before updating the Figure artboard, preventing fast visual verification of geometric adjustments.

### Goals

- **Preserve the shared-separator invariant (`vectorcraft.md §5`)**: lanes remain defined solely by `n+1` shared open separator paths in the `lanes` layer — no separate polygon layer and no dual geometry.
- **Native anchor editing in VectorCraft**: emit `lanes` separators as plain anchor-defined open paths (no `live` field), starting at 2 anchors so users can add/move anchors freely.
- **Remove the global `window` layer (clean break, no backwards compatibility)**: each lane's top and bottom integration/warp boundaries are defined directly by the start and end anchors of its left and right separators.
- **2D pixel rectification**: rectify lanes with curved separators (≥ 3 anchors) or tilted top/bottom edges into straight rectangular lane images for Figure, Profiles, and MW calibration — using pure Python stdlib + ImageMagick 7 (zero new mandatory dependencies).
- **Mass-conserving densitometry**: compute per-row Jacobian area factors `area_factor(y)` during rectification so `epcraft dens` conserves 2D ink mass while explicitly flagging `warped` lanes.
- **Figure-first feedback loop**: run `workbench-to-figure` before `workbench-to-profile` and decouple `workbench-to-figure` from `profiles.analyze()`, allowing immediate visual verification of the warp.

### Non-Goals

- Perspective/keystone warp on the `Crop` artboard (Crop remains rigid rotation + aspect-locked rectangle).
- Backwards compatibility with legacy `.vectorcraft` documents containing a `window` layer or legacy `workbench_io` JSON snapshots.
- Adding mandatory third-party Python dependencies (`numpy`, `Pillow`, `opencv`, etc.).
- Internal tie-lines inside a lane (may be considered as an additive v2 extension if 4-boundary interpolation proves insufficient).

---

## 2. Workbench Geometry & VectorCraft Representation

### 2.1 Anchor-Defined Separator Paths (No `live` Shape)

All lane separators in the `lanes` layer are written as plain open paths without `"live"`:

- Offline file writer (`src/epcraft/vc/file.py`): use `vc_file.polyline(doc, "lane", points, rgb, width)` (which removes `"live"`), starting with 2 anchors `[(x_top, y_top), (x_bot, y_bot)]`.
- Live control port (`src/epcraft/vc/sync.py`): create via `path.create` (`{"anchors": [...], "closed": False}`) instead of `shape.line`.
- Reader (`src/epcraft/vc/file.py`): add `path_points(node) -> list[tuple[float, float]]` returning **all** anchors from `subpaths[0]["anchors"]` (replacing `line_ends` for `lanes`).

### 2.2 Removal of the `window` Layer (Clean Break)

- Remove `"window"` from `workbench.LAYERS`, `init-canvas`, `crop-to-workbench`, `workbench.from_document`, `workbench_io`, and `sync`.
- Each separator `S_k` (`k = 0..n`) has `m_k ≥ 2` anchors `[(x_0, y_0), ..., (x_{m_k-1}, y_{m_k-1})]` in gel-face `cm`, normalized top-to-bottom (`y_0 < y_1 < ... < y_{m_k-1}`).
- Lane `i` (`1..n`) is bounded by:
  - Left boundary: `L = S_{i-1}` (`m ≥ 2` points)
  - Right boundary: `R = S_i` (`n ≥ 2` points; **`m` and `n` need not be equal**)
  - Top edge: straight segment `L[0] → R[0]`
  - Bottom edge: straight segment `L[-1] → R[-1]`
- Initial seeding (`crop-to-workbench` / `workbench lane-position`): each separator is seeded as a 2-anchor vertical polyline from `y = default_top_cm` (0.15 cm below wells) to `y = default_bottom_cm` (97% of gel height `H`).

### 2.3 Visual Boundary Preview (`analysis` Layer)

Because the global `window` lines are removed, `analysis` draws subtle non-printing guide segments connecting `S_{i-1}[0] → S_i[0]` (top edge) and `S_{i-1}[-1] → S_i[-1]` (bottom edge) for each lane `i = 1..n`. This lets users immediately see slanted or stepped lane boundaries while editing anchors in VectorCraft.

### 2.4 Validation Invariants (`workbench.validate`)

All errors are collected and reported together (one-shot feedback):

1. At least 2 open paths in `lanes` (closed paths or non-path objects are reported/ignored per existing convention).
2. Each separator has `≥ 2` anchors and is **strictly monotonic in `y`** (after normalizing direction so `y_start < y_end`, every consecutive segment satisfies `y_{j+1} - y_j > 1e-6` cm; folded/backtracking polylines fail with the offending separator index and `y`).
3. Separator ordering: sorted left-to-right by their top anchor `x` (`S_k[0].x`).
4. **No crossings**: no two separators intersect anywhere in their overlapping `y` span (piecewise segment intersection test across all pairs; list up to 5 pairs).
5. **Minimum lane width**: for every lane `i`, `R(t).x - L(t).x ≥ 0.02 cm` at all anchor stations and endpoints (`t = 0`, `t = 1`, and interior `t` values corresponding to every anchor of `L` and `R`).
6. **In-bounds check**: a lane may not lie completely outside `[0, W] × [0, H]`.
7. `trimmed` marks, `marker bands`, and `sample bands` ticks are assigned to lanes using the lane's actual `(L(y), R(y))` bounds at the mark's `y_cm` (with `trimmed` marks above `top` projected along the top segment).

---

## 3. 2D Curvilinear Mapping & Trigger Rule

### 3.1 Trigger Condition (`is_warped(lane)`)

A lane `i` triggers 2D pixel rectification iff **either**:

1. `len(L) >= 3` or `len(R) >= 3` (at least one separator is a multi-segment polyline), **or**
2. `|L[0].y - R[0].y| > 1e-4` cm or `|L[-1].y - R[-1].y| > 1e-4` cm (top or bottom edge is tilted).

Otherwise (`len(L) == len(R) == 2` and horizontal top & bottom edges):
- Pure rectangles and horizontal-top/bottom straight trapezoids set `warped = False` and continue using the existing `clip` / `clip_quad` path in Figure and `sample_lane` linear interpolation in Profiles (zero regression).

### 3.2 Forward Map `P(u, t)` (Unequal Anchor Counts Supported)

For a lane with left polyline `L` (`y` from `y_{L,0}` to `y_{L,1}`) and right polyline `R` (`y` from `y_{R,0}` to `y_{R,1}`):

1. Given normalized vertical parameter `t ∈ [0, 1]`:
   - `y_L(t) = y_{L,0} + t · (y_{L,1} - y_{L,0})`, `P_L(t) = (eval_x(L, y_L(t)), y_L(t))`
   - `y_R(t) = y_{R,0} + t · (y_{R,1} - y_{R,0})`, `P_R(t) = (eval_x(R, y_R(t)), y_R(t))`
   where `eval_x(poly, y)` evaluates piecewise-linear `x(y)` along the polyline.
2. Given horizontal parameter `u ∈ [0, 1]`:
   $$P(u, t) = (1 - u)\,P_L(t) + u\,P_R(t)$$

Properties:
- `L` and `R` may have completely different anchor counts (`m ≠ n`).
- `t = 0` traces the exact top edge `L[0] → R[0]`; `t = 1` traces the exact bottom edge `L[-1] → R[-1]`.
- For 2-point straight separators with flat top/bottom, `P(u, t)` reduces identically to the existing trapezoid formula.

### 3.3 Target Vertical Coordinate (Midpoint-`y` Conservation)

To preserve horizontal band migration alignment between a warped Marker lane and adjacent straight sample lanes:

- Target window span:
  - `y_top_mid = (y_{L,0} + y_{R,0}) / 2`
  - `y_bot_mid = (y_{L,1} + y_{R,1}) / 2`
- For any target row `y_cm ∈ [y_top_mid, y_bot_mid]`:
  $$t(y_{\text{cm}}) = \frac{y_{\text{cm}} - y_{\text{top,mid}}}{y_{\text{bot,mid}} - y_{\text{top,mid}}}$$
- Target lane width in Figure: `W_out_cm = |R[0].x - L[0].x|` (top-edge width, matching existing top-aligned layout convention).

### 3.4 Out-of-Window Extrapolation for Figure (`0..H`)

For Figure rendering (which spans the full gel height `0..H`):

- For `y_cm < y_top_mid` (`t < 0`): linearly extrapolate `P_L(t)` along the first segment direction `L[1] - L[0]` and `P_R(t)` along `R[1] - R[0]`.
- For `y_cm > y_bot_mid` (`t > 1`): linearly extrapolate `P_L(t)` along the last segment direction `L[-1] - L[-2]` and `P_R(t)` along `R[-1] - R[-2]`.
- Any sampled source coordinate `P(u, t)` falling outside `[0, W_px - 1] × [0, H_px - 1]` outputs transparent (`alpha = 0`) in the rectified segment PNG so it blends cleanly onto any export background.

---

## 4. Resampling Engine & Jacobian Area Compensation

### 4.1 Module `src/epcraft/gel/warp.py`

Pure Python stdlib + `gfx/magick.py` (PPM/PNG conversion via `magick`), **zero new mandatory dependencies**.

Core API:
- `is_warped(lane) -> bool`
- `eval_lane_point(lane, u, t) -> (x_cm, y_cm)` (including linear tangent extrapolation for `t < 0` and `t > 1`)
- `rectify_lane_rgb(rgb, w, h, px_per_cm, lane, gel_height_cm) -> (out_w, out_h, rgba_bytes)`
  - Bilinear interpolation on `(x_src_px, y_src_px)` for each output pixel `(ix, iy)` with `u = (ix + 0.5) / out_w` and `y_cm = (iy + 0.5) / px_per_cm`.
  - Encoded to PNG bytes via `magick` when embedding into Figure.
- `sample_warped_lane(gray, w, h, px_per_cm, lane) -> (ys_cm, grays, area_factors)`
  - Samples only rows `y_cm ∈ [y_top_mid, y_bot_mid]`.
  - Computes mean bilinearly-interpolated gray across `u ∈ [0, 1]` (`out_w` columns) and the exact row-wise Jacobian area factor `J_area(y)`.

### 4.2 Jacobian Area Factor `J_area(y)`

For output row `iy` (spanning `[y_cm - dy/2, y_cm + dy/2]`) and column `ix` (spanning `[u_0, u_1]`):
- The four mapped corners in source gel `cm` form a micro-quadrilateral whose area is `dA_src` (via cross product of diagonals).
- Summing across the row gives total source physical area `A_src(iy) = Σ_{ix} dA_src(ix, iy)`.
- The dimensionless area factor is:
  $$J_{\text{area}}(iy) = \frac{A_{\text{src}}(iy)}{W_{\text{out,cm}} \cdot dy_{\text{cm}}}$$

Mathematical guarantee:
$$\int_{y_0}^{y_1} \text{ink}_{\text{rect}}(y) \cdot J_{\text{area}}(y)\,dy \;=\; \frac{1}{W_{\text{out,cm}}} \iint_{\Omega_{\text{src}}} \text{ink}_{\text{src}}(x, y)\,dx\,dy$$
Total integrated ink mass is conserved under arbitrary 2D bending, tilting, and width variation. For an unwarped rectangle, `J_area ≡ 1.0`.

---

## 5. Figure-First Workflow & Transitions

### 5.1 Reordered Pipeline (`src/epcraft/workflow/pipeline.py`)

```
init-canvas → img-to-crop → crop → crop-to-workbench → lane-position → lane-label
            → marker-band-detect → sample-band-detect → workbench-to-figure
            → workbench-to-profile → export
```

### 5.2 Decoupled `canvas workbench-to-figure` (`src/epcraft/workflow/transitions.py`)

- **Does NOT call `profiles.analyze()`** and does NOT write `Profiles` or `<stem>.mw.json`.
- Reads live Workbench document (`model` + `gel` PNG) and builds Figure directly:
  - Contiguous kept-lane runs containing **no** warped lanes continue to reuse the Workbench `gel` PNG via `clip` / `clip_quad` (zero extra image blobs).
  - Contiguous kept-lane runs containing **at least one** warped lane are rendered as a rectified segment PNG (`gel seg k`, butt-joining each lane in the run at its `W_out_cm` width) and embedded into the document (`vc_file.add_image` offline; `file.place` / `links.relink` + `links.embed` live).
  - Labels (`label lane i`, and `label band <MW>` if `marker bands` exist) are positioned using the lane top widths and marker band `y_cm`.
  - Users can run `epcraft canvas workbench-to-figure <doc>` right after editing separators in `lanes` (even before `marker-band-detect` or `sample-band-detect`) to visually confirm that the warp straightens the lanes cleanly.

### 5.3 `canvas workbench-to-profile`

- Runs `profiles.analyze(model, png, ...)` using `sample_warped_lane` for warped lanes and `sample_lane` for unwarped lanes.
- Updates the `Profiles` artboard and writes `<stem>.mw.json`.

---

## 6. Data Contracts (`workbench_io`, `fig.mw.json`, `densitometry`)

### 6.1 Workbench Model & `workbench_io.py` (Clean Break)

- Model `lanes[i]`:
  ```json
  {
    "left_points": [[x0, y0], [x1, y1], ...],
    "right_points": [[x0, y0], [x1, y1], ...],
    "top_cm": 0.15,
    "bottom_cm": 5.90,
    "left_cm": 0.31,
    "right_cm": 0.74,
    "warped": true,
    "trimmed": false
  }
  ```
  (`left_cm` / `right_cm` remain the top-edge x of the two sides, i.e. `left_points[0][0]` / `right_points[0][0]`; the trapezoid keys `left_bottom_cm` / `right_bottom_cm` are gone — a lane's bottom x is `left_points[-1][0]` / `right_points[-1][0]`, and `profiles.analyze` derives the `clip_quad` corners from the point lists.)
- Top-level `window` is removed from the Workbench model and `workbench_io` JSON schema.

### 6.2 Report v2 (`fig.mw.json`)

- Top-level `window`: derived envelope `{"top_cm": min(ln.top_cm), "bottom_cm": max(ln.bottom_cm)}` (kept so downstream consumers expecting a summary span continue working).
- Per-lane entry adds:
  - `"top_cm"`, `"bottom_cm"`, `"warped": bool`
  - `"left_points"`, `"right_points"` (present when `warped: true`)
  - `"profile"`: adds `"area_factor": [float, ...]` (present when `warped: true`, same length as `y_cm`).

### 6.3 Densitometry (`src/epcraft/densitometry/measure.py`)

- When `lane["profile"].get("area_factor")` is present:
  - Integrate `area_flank` over `weighted_ink[k] = ink[k] * area_factor[k]` (window walking still runs on unweighted smoothed `ink` so `min_ink` threshold semantics in gray levels remain unchanged). `area_global` was removed in `ep-30o`.
  - Set `"warped": true` on the measured lane object, append `"warped"` to each band's `notes` tags, and add a top-level Chinese disclosure note:
    `"泳道 N 经过 2D 非刚性拉直重采样，峰面积已按逐行 Jacobian 面积因子补偿"`.
- Propagate the `warped` disclosure flag into `curve`, `quantify`, and `plot-bands` summaries.

---

## 7. Acceptance Criteria & Verification Plan

1. **Live VectorCraft 0.25.1 anchor editing check (manual/scripted)**:
   - Open a freshly generated `.vectorcraft` document in VectorCraft 0.25.1; verify `lanes` separators have no `live` field, accept adding an anchor point via the Pen / Add Anchor Point tool, survive save, and round-trip through `workbench.from_document` with all anchors preserved.
2. **Geometry & validation unit tests**:
   - Unequal anchor counts (`m = 5`, `n = 2`) evaluate cleanly without error.
   - Folded/non-monotonic `y`, crossing polylines, and collapsed width (`< 0.02 cm`) all raise `WorkbenchError` with clear diagnostics.
3. **2D rectification & mass conservation acceptance test**:
   - Synthesize a gel image containing a bent lane (4-segment curved left/right boundaries + 20° tilted bottom edge) with a Gaussian band tilted at 20°.
   - Assert rectified Figure PNG straightens the band (row-averaged peak sharpness matches unwarped ground truth within 5%, peak `y_cm` matches centerline `y` within 0.02 cm).
   - Assert `epcraft dens measure` on the warped lane computes `area_flank` matching the analytical 2D integral within 3%, sets `warped: true`, and emits the disclosure note.
4. **Straight rectangle & straight trapezoid regression**:
   - Lanes with 2-point straight separators and flat `top`/`bottom` have `warped == False`, produce `clip` / `clip_quad` in Figure without extra embedded PNG blobs, and produce unchanged profiles/areas.
5. **Figure-first pipeline & decoupling test**:
   - `pipeline.STAGES` places `workbench-to-figure` before `workbench-to-profile`.
   - `canvas workbench-to-figure` succeeds after `lane-label` without invoking `profiles.analyze` and updates Figure immediately.
