# Five-Canvas Pipeline & Piecewise-Quad Homography Rectification

- **Status:** Implemented (`ep-r6b`)
- **Supersedes / amends:** `docs/specs/curved-lane-rectification.md` (warp math, Figure bounds, and pipeline stages), `docs/specs/canvas-pipeline.md` (4-canvas grid → 5-canvas vertical + right-side Profiles layout and CLI stage names)
- **Motivation:** Real curved/smiling gel testing on `20c6786` / `60eb2ab` exposed three structural flaws in the v1 per-lane midpoint-averaging warp and 4-canvas Workbench model:
  1. **Bottom sawtooth & inter-lane seams:** Computing `y_bot_mid = (L[-1].y + R[-1].y) / 2` independently per lane caused adjacent lanes to disagree on the output $y$ of their shared separator, and extrapolating $t > 1$ down to full gel height $H$ pushed the lower corner of every slanted lane outside the source image (transparent white triangles `/|/|/|/`).
  2. **Smiling bands remained unaligned across lanes:** Because each lane kept its own `y_bot_mid`, curved lanes 1–7 stayed vertically staggered relative to straight lanes 8–15 instead of aligning onto a common horizontal migration front.
  3. **Coupled Workbench + stale boundary guides:** Keeping geometry (`lanes`, `trimmed`) and band detection (`marker bands`, `sample bands`) on the same pre-rectification canvas forced Marker/sample detection and Figure rendering to run separate warp paths, and `workbench-to-figure` skipped the `analysis` layer so `edge n.1` / `edge n.2` guides did not track dragged separator endpoints.

---

## 1. Five-Canvas Architecture & Layout

### 1.1 Canvases & Order (`BOARDS`)

Artboards are stored in exact pipeline order so VectorCraft displays `01`–`05` sequentially:

```python
BOARDS = ("Crop", "Lanes", "Transformation", "Figure", "Profiles")
```

| # | Artboard Name | Purpose |
|---|---|---|
| `01` | `Crop` | Raw gel photo preview (`photo`) + editable 4-corner crop frame (`crop`) |
| `02` | `Lanes` | Cropped gel (`gel`) + shared separator polylines (`lanes`) + per-anchor boundary guides (`edge n.1` … `edge n.K`) + lane numbers (`tag n`) + `trimmed` marks |
| `03` | `Transformation` | Rectified full-gel image (`transformed`) aligned to flat horizontal `[0, Y_bot]` + `marker bands` (`band <MW>`) + `sample bands` (`peak n.k`) + rectified lane tags |
| `04` | `Figure` | Publication-ready kept-lane strips (`gel seg k`, rectangular clips from `03 - Transformation`) + `labels` (`label lane n`, `label band <MW>`) |
| `05` | `Profiles` | Per-lane intensity profiles (`stack` or `strips`), MW calibration ticks, and band markers |

### 1.2 Spatial Layout (4 Vertical + 1 Right, No Grid)

Replace the old 2×2 grid layout completely. Coordinates are in pt (`y` increases downward):

- **Left column** (`x = 0.0`, stacked top-to-bottom with gap `BOARD_GAP = 36.0 pt`):
  1. `Crop`: `(0, y_0, w_crop, h_crop)` where `y_0 = 0.0`
  2. `Lanes`: `(0, y_1, w_lanes, h_lanes)` where `y_1 = y_0 + h_crop + BOARD_GAP`
  3. `Transformation`: `(0, y_2, w_trans, h_trans)` where `y_2 = y_1 + h_lanes + BOARD_GAP`
  4. `Figure`: `(0, y_3, w_fig, h_fig)` where `y_3 = y_2 + h_trans + BOARD_GAP`
- **Right column** (placed to the right of the widest left-column artboard, aligned at `y = 0.0`):
  5. `Profiles`: `(x_prof, 0.0, w_prof, h_prof)` where `x_prof = max(w_crop, w_lanes, w_trans, w_fig) + BOARD_GAP`

Any stage that resizes an artboard (`img-to-crop`, `crop-to-lanes`, `lanes-to-transform`, `transform-to-figure`, `transform-to-profile`) reflows downstream artboard positions cleanly or computes positions from current artboard rects so artboards never overlap. Lookups of artboards throughout `figure.py`, `transitions.py`, and `export.py` MUST resolve by **artboard name**, never hardcoded index `0`.

### 1.3 Layer Ownership

| Layer | Artboard | Flags (printable / visible / locked) | Contents | User-Editable |
|---|---|---|---|---|
| `photo` | `01 - Crop` | `False / True / True` | Preview JPEG `"photo"` | No |
| `crop` | `01 - Crop` | `False / True / False` | 4-corner closed crop polygon | Move / rotate / uniform scale |
| `gel` | `02 - Lanes` & `04 - Figure` | `True / True / True` | `"gel"` on `02 - Lanes`; `"gel seg k"` rectangular clip groups on `04 - Figure` | No |
| `lanes` | `02 - Lanes` | `False / True / False` | $n+1$ shared open polylines `"lane"` (no `live` shape, $\ge 2$ anchors, $y$ strictly increasing) | Move / add / delete anchors & lines |
| `trimmed` | `02 - Lanes` | `False / True / False` | Short horizontal `"trim"` marks above trimmed lanes | Draw / delete |
| `analysis` | `02 - Lanes` & `03 - Transformation` | `False / True / True` | On `02 - Lanes`: `"tag n"`, `"edge n.k"` (one pale guide per anchor pair, joining the k-th anchors of the lane's two separators; `K = 2` is the old top/bottom pair). On `03 - Transformation`: `"t-tag n"` lane numbers & optional faint lane dividers `"t-sep k"` | No (rebuilt on `lane-label` & `lanes-to-transform`) |
| `transformed` | `03 - Transformation` | `False / True / True` | Single rectified PNG `"transformed gel"` ($W_{\text{out}} \times H_{\text{out}}$) | No (rebuilt on `lanes-to-transform`) |
| `marker bands` | `03 - Transformation` | `False / True / False` | Horizontal `"band <MW>"` lines spanning the rectified Marker lane | Move / delete / rename |
| `sample bands` | `03 - Transformation` | `False / True / False` | Horizontal `"peak n.k"` ticks in rectified sample lanes | Move / add / delete |
| `labels` | `04 - Figure` | `True / True / False` | `"label lane n"`, `"label band <MW>"`, user text | Text & style; positions managed by sync |
| `profiles` | `05 - Profiles` | `True / True / True` | Curves, axes, MW ticks, headers | No (rebuilt on `transform-to-profile`) |
| `ep-meta` | Hidden | `False / False / True` | JSON state `"ep-meta"` | No |

Legacy `window` layer retirement (`workbench.legacy_window_ops` / `retire` op) remains supported on migration.

---

## 2. Mathematical Specification: Piecewise-Quad 3×3 Homography

Pure Python stdlib + `magick` (zero new mandatory dependencies). Replaces per-lane midpoint-$y$ averaging and linear $t > 1$ extrapolation in `src/epcraft/gel/warp.py`.

### 2.1 Separator Polyline Parameterization

Given $n$ lanes bounded by $n+1$ shared separator polylines $S_0, S_1, \dots, S_n$ in source gel cm (`0..W_src`, `0..H_src`):

For any separator $S = [(x_0, y_0), (x_1, y_1), \dots, (x_m, y_m)]$ with $m \ge 1$ and strictly increasing $y_0 < y_1 < \dots < y_m$:

1. **Normalized anchor stations** $t_j \in [0, 1]$:
   $$t_j = \frac{y_j - y_0}{y_m - y_0}, \qquad j = 0, \dots, m \quad (t_0 = 0,\; t_m = 1)$$

2. **Piecewise-linear curve evaluation** $P_S(t)$ for $t \in [0, 1]$:
   Find segment $j$ such that $t_j \le t \le t_{j+1}$ and let $\alpha = \dfrac{t - t_j}{t_{j+1} - t_j} \in [0, 1]$:
   $$P_S(t) = (1 - \alpha)\begin{bmatrix} x_j \\ y_j \end{bmatrix} + \alpha\begin{bmatrix} x_{j+1} \\ y_{j+1} \end{bmatrix}$$

**Shared-boundary invariant:** Lane $i$ ($i = 1, \dots, n$) uses $L_i = S_{i-1}$ and $R_i = S_i$. Because adjacent lanes $i$ and $i+1$ share separator $S_i$ and evaluate it with the same global parameter $t(y)$, their boundary vertices match identically:
$$P_{R,i}(t) \equiv P_{L,i+1}(t) \quad \forall\, t \in [0, 1]$$

### 2.2 Global Target Frame ($03 - \text{Transformation}$)

All $n$ lanes share a **single** horizontal top alignment line $Y_{\text{top}}$ and bottom alignment line $Y_{\text{bot}}$:

$$Y_{\text{top}} = \operatorname{median}_{k=0..n}\!\big(S_k[0].y\big), \qquad Y_{\text{bot}} = \operatorname{median}_{k=0..n}\!\big(S_k[-1].y\big)$$

with guard $Y_{\text{bot}} - Y_{\text{top}} \ge 0.05\text{ cm}$ (raises `WorkbenchError` otherwise).

- **Why median:** On a gel where straight reference lanes (e.g. lanes 8–15) share a common span and deformed edge lanes (e.g. lanes 1–7) droop downward, the median equals the exact straight-lane span so straight lanes keep 1:1 vertical scale while deformed lanes lift cleanly into horizontal alignment.
- **Target lane widths & x-intervals:**
  $$W_i = |R_i[0].x - L_i[0].x|, \qquad x_{i,0} = \sum_{j=1}^{i-1} W_j, \qquad x_{i,1} = x_{i,0} + W_i, \qquad W_{\text{out}} = \sum_{i=1}^{n} W_i$$
- **Target image height:**
  $$H_{\text{out}} = Y_{\text{bot}}$$
  - **$y \in [0, Y_{\text{top}}]$ (top well cap, when $Y_{\text{top}} > 0$):** preserves the wells above the first anchors with a flat top edge at $y = 0$.
  - **$y \in [Y_{\text{top}}, Y_{\text{bot}}]$ (lane body, $t \in [0, 1]$):** maps every lane's first anchors ($t = 0$) to $y = Y_{\text{top}}$ and last anchors ($t = 1$) to $y = Y_{\text{bot}}$.
  - **No $t > 1$ extrapolation:** the transformed gel ends cleanly on the flat horizontal line $y = Y_{\text{bot}}$ (corresponding to every separator's bottom anchor $S_k[-1]$). Zero pixels outside the source gel are ever sampled; zero bottom sawtooth can occur.

### 2.3 Quad Slicing Along Separator Anchor Union

For each lane $i$ with left stations $T_L = \{t_{L,0}, \dots, t_{L,p}\}$ and right stations $T_R = \{t_{R,0}, \dots, t_{R,q}\}$:

1. **Station union** (deduplicated within $\varepsilon = 10^{-6}$):
   $$T_i = \operatorname{dedup}\!\big(\operatorname{sort}(T_L \cup T_R),\; \varepsilon\big) = \{0 = t_0 < t_1 < \dots < t_K = 1\}$$
   - If both sides have 2 anchors ($p = q = 1$), $K = 1$ (one single quad).
   - If left has 3 anchors at $t \in \{0, 0.5, 1\}$ and right has 2 anchors at $\{0, 1\}$, $T_i = \{0, 0.5, 1\}$ ($K = 2$ quads), automatically inserting the matching station $P_{R,i}(0.5)$ on the right edge.

2. **Body quads** ($k = 0, \dots, K-1$):
   - Source quad corners in source gel cm (clockwise from top-left):
     $$\mathbf{q}_{00} = P_{L,i}(t_k),\quad \mathbf{q}_{10} = P_{R,i}(t_k),\quad \mathbf{q}_{11} = P_{R,i}(t_{k+1}),\quad \mathbf{q}_{01} = P_{L,i}(t_{k+1})$$
   - Target rectangle in transformed gel cm:
     $$[x_{i,0},\; x_{i,1}] \times [y_k,\; y_{k+1}], \qquad y_k = Y_{\text{top}} + t_k(Y_{\text{bot}} - Y_{\text{top}})$$

3. **Top well cap quad** (included iff $Y_{\text{top}} > 10^{-6}\text{ cm}$):
   - Extend each separator's first segment $(x_0, y_0) \to (x_1, y_1)$ upward to $y = 0$, clamped horizontally to the source gel width $[0, W_{\text{src}}]$:
     $$x_{\text{ext}}(S) = \operatorname{clamp}\!\left(x_0 - y_0\frac{x_1 - x_0}{y_1 - y_0},\; 0,\; W_{\text{src}}\right)$$
   - Source quad: $\mathbf{q}_{00} = (x_{\text{ext}}(L_i), 0)$, $\mathbf{q}_{10} = (x_{\text{ext}}(R_i), 0)$, $\mathbf{q}_{11} = R_i[0]$, $\mathbf{q}_{01} = L_i[0]$.
   - Target rectangle: $[x_{i,0},\; x_{i,1}] \times [0,\; Y_{\text{top}}]$.

### 2.4 Closed-Form 3×3 Homography Matrix $\mathbf{H}_k$ (Target → Source)

For any quad $k$ mapping target rectangle $[x_{i,0}, x_{i,1}] \times [y_k, y_{k+1}]$ to source quad $(\mathbf{q}_{00}, \mathbf{q}_{10}, \mathbf{q}_{11}, \mathbf{q}_{01})$:

1. **Unit-square coordinates:**
   $$u = \frac{x - x_{i,0}}{x_{i,1} - x_{i,0}} \in [0, 1], \qquad v = \frac{y - y_k}{y_{k+1} - y_k} \in [0, 1]$$

2. **Projective mapping** (with $h_{22} = 1$):
   $$\begin{bmatrix} w\,x_s \\ w\,y_s \\ w \end{bmatrix} = \mathbf{H}_k \begin{bmatrix} u \\ v \\ 1 \end{bmatrix} = \begin{bmatrix} h_{00} & h_{01} & h_{02} \\ h_{10} & h_{11} & h_{12} \\ h_{20} & h_{21} & 1 \end{bmatrix} \begin{bmatrix} u \\ v \\ 1 \end{bmatrix}$$
   mapping $(0,0) \mapsto \mathbf{q}_{00}$, $(1,0) \mapsto \mathbf{q}_{10}$, $(1,1) \mapsto \mathbf{q}_{11}$, $(0,1) \mapsto \mathbf{q}_{01}$.

3. **Closed-form coefficients** (no general matrix solver required; exact to machine precision):
   $$\Delta x_1 = q_{10,x} - q_{11,x}, \qquad \Delta x_2 = q_{01,x} - q_{11,x}, \qquad \Sigma x = q_{00,x} - q_{10,x} + q_{11,x} - q_{01,x}$$
   $$\Delta y_1 = q_{10,y} - q_{11,y}, \qquad \Delta y_2 = q_{01,y} - q_{11,y}, \qquad \Sigma y = q_{00,y} - q_{10,y} + q_{11,y} - q_{01,y}$$
   $$D = \Delta x_1\,\Delta y_2 - \Delta x_2\,\Delta y_1$$
   - **Affine / parallelogram branch** ($|\Sigma x| + |\Sigma y| < 10^{-12}$ or $|D| < 10^{-12}$):
     $$h_{20} = 0, \qquad h_{21} = 0$$
     (reduces identically to an exact $2 \times 3$ affine matrix!)
   - **General projective branch**:
     $$h_{20} = \frac{\Sigma x\,\Delta y_2 - \Delta x_2\,\Sigma y}{D}, \qquad h_{21} = \frac{\Delta x_1\,\Sigma y - \Sigma x\,\Delta y_1}{D}$$
   - **Remaining 6 entries:**
     $$h_{02} = q_{00,x}, \qquad h_{12} = q_{00,y}$$
     $$h_{00} = q_{10,x}(1 + h_{20}) - q_{00,x}, \qquad h_{10} = q_{10,y}(1 + h_{20}) - q_{00,y}$$
     $$h_{01} = q_{01,x}(1 + h_{21}) - q_{00,x}, \qquad h_{11} = q_{01,y}(1 + h_{21}) - q_{00,y}$$

4. **Inverse-mapping pixel evaluation** for output pixel $(i_x, i_y)$ with pixel center $(x, y) = \big((i_x + 0.5)/\text{ppc}_{\text{out}},\; (i_y + 0.5)/\text{ppc}_{\text{out}}\big)$:
   $$w = h_{20} u + h_{21} v + 1, \qquad x_s = \frac{h_{00} u + h_{01} v + h_{02}}{w}, \qquad y_s = \frac{h_{10} u + h_{11} v + h_{12}}{w}$$
   Convert to source pixel center $(p_x, p_y) = (x_s \cdot \text{ppc}_{\text{src}} - 0.5,\; y_s \cdot \text{ppc}_{\text{src}} - 0.5)$, clamp to $[0, w_{\text{src}} - 1] \times [0, h_{\text{src}} - 1]$ (eliminating sub-pixel border rounding artifacts), and bilinearly interpolate RGB with `alpha = 255` everywhere.

5. **Convexity / validity guard:** For every quad $k$, verify $\det \mathbf{H}_k > 0$ (oriented counter-clockwise/clockwise consistently) and $w(u, v) > 0$ at all 4 corners (`1`, `1 + h20`, `1 + h21`, `1 + h20 + h21`). If any corner has $w \le 0$ or $\det \mathbf{H}_k \le 0$, raise `WorkbenchError` naming the lane and slice (indicates a self-intersecting or degenerate quad).

### 2.5 Exact Jacobian Area Factor for Densitometry

For a 2D projective transformation $(x_s, y_s) = (N_x/w, N_y/w)$ on unit square $(u, v) \in [0, 1]^2$, the exact Jacobian determinant is:

$$\det \frac{\partial(x_s, y_s)}{\partial(u, v)} = \frac{\det \mathbf{H}_k}{w(u, v)^3}$$

where:
$$\det \mathbf{H}_k = h_{00}(h_{11} - h_{12}h_{21}) - h_{01}(h_{10} - h_{12}h_{20}) + h_{02}(h_{10}h_{21} - h_{11}h_{20})$$

Dividing by the target quad's physical area $W_i\,\Delta y_k$ gives the dimensionless local area-dilation factor:

$$J_{\text{local}}(u, v) = \frac{|\det \mathbf{H}_k|}{W_i\,\Delta y_k\,w(u, v)^3}$$

For output row $y \in [y_k, y_{k+1}]$ (with $v = (y - y_k)/\Delta y_k$), the row-wise Jacobian area factor is the horizontal mean across the lane's $N_{\text{cols}}$ columns:

$$J_{\text{area}}(y) = \frac{1}{N_{\text{cols}}} \sum_{c=0}^{N_{\text{cols}}-1} \frac{|\det \mathbf{H}_k|}{W_i\,\Delta y_k\,w(u_c, v)^3}, \qquad u_c = \frac{c + 0.5}{N_{\text{cols}}}$$

**Conservation identity:**
$$\int_{Y_{\text{top}}}^{Y_{\text{bot}}} \text{ink}_{\text{rect}}(y)\,J_{\text{area}}(y)\,dy = \frac{1}{W_i}\iint_{\Omega_i} \text{ink}_{\text{src}}(x, y)\,dx\,dy$$

- For an unwarped rectangle ($\mathbf{H}_k$ = pure scale + translation), $w \equiv 1$ and $|\det \mathbf{H}_k| = W_i\,\Delta y_k$, so $J_{\text{area}}(y) \equiv 1.0$ identically.
- `dens measure` continues to integrate `ink[r] * area_factor[r]` for any lane where `warped == True` (i.e. `len(L) >= 3`, `len(R) >= 3`, slanted top/bottom edge, OR lane top/bottom differs from global `(Y_top, Y_bot)` by $> 10^{-4}$ cm).

---

## 3. Data Flow, CLI & Pipeline Stages (Clean Break)

### 3.1 Pipeline Stages (`src/epcraft/workflow/pipeline.py`)

```
init-canvas → img-to-crop → crop → crop-to-lanes → lane-position → lane-label
            → lanes-to-transform → marker-band-detect → sample-band-detect
            → transform-to-figure → transform-to-profile → export
```

### 3.2 CLI Command Tree (`src/epcraft/cli/canvas.py` & `stages.py`)

Clean break — old `workbench` stage/subcommand names are replaced (no compatibility shims):

- `epcraft canvas init-canvas DOC [--dpi]` — creates the 5 empty artboards in the 4-vertical + 1-right layout + all layers + empty `ep-meta`.
- `epcraft canvas img-to-crop IMAGE --doc DOC ...` — places photo preview on `01 - Crop`.
- `epcraft crop detect DOC ...` / `epcraft crop probe ...` — detects / edits crop frame on `01 - Crop`.
- `epcraft canvas crop-to-lanes DOC ...` — crops gel face to `02 - Lanes`, seeds $n+1$ anchor polylines (`lanes`), `tag n` and `edge n.k` (`analysis`).
- `epcraft lanes lane-position DOC [--mode auto|manual] [--positions ...] [--move ...] [--line ...]` — edits separators on `02 - Lanes` and refreshes `edge n.k`.
- `epcraft lanes lane-label DOC [--lanes ...] [--trim-lanes ...] [--label-angle ...] [--shift-labels ...] [--label ...]` — updates lane names, `trimmed` marks, `tag n`, and `edge n.k` on `02 - Lanes`.
- `epcraft canvas lanes-to-transform DOC [--dpi] [--port]` —
  1. Reads live `02 - Lanes` geometry (`lanes`, `trimmed`, `gel` PNG) and validates separators.
  2. Refreshes `analysis` layer on `02 - Lanes` (`tag n`, `edge n.k` joining the k-th anchor pairs of every lane's separators — every anchor gets a guide, and `K = 2` is the old top/bottom pair) so the pre-transform boundaries are always visually up to date.
  3. Runs piecewise-quad 3×3 homography rectification (`warp.rectify_gel_rgb`) producing a single deterministic PNG `"transformed gel"` ($W_{\text{out}} \times H_{\text{out}}$) and writes it to `03 - Transformation` (`transformed` layer), along with `"t-tag n"` in `analysis`.
  4. Persists `transform` metadata in `ep-meta` (`ref_span_cm: [Y_top, Y_bot]`, `lane_widths_cm`, `out_size_cm: [W_out, H_out]`, `warped_lanes`, `blob_key`).
  5. Idempotent: if `blob_key` and `analysis` guides match, emits 0 ops.
- `epcraft transform marker-band-detect DOC [--markers ...] [--preset ...] [--lane N]` — detects the ladder directly on `03 - Transformation`'s rectified `"transformed gel"` and writes horizontal `band <MW>` lines on `03 - Transformation` (`marker bands` layer).
- `epcraft transform sample-band-detect DOC [--reset-peaks [N ...]]` — detects sample bands directly on `03 - Transformation`'s rectified `"transformed gel"` and writes horizontal `peak n.k` ticks on `03 - Transformation` (`sample bands` layer).
- `epcraft canvas transform-to-figure DOC [--dpi] [--port]` —
  - Reads `03 - Transformation` (`"transformed gel"`, `marker bands`) + `02 - Lanes` (`trimmed`, lane names).
  - Builds `04 - Figure`: each contiguous run of kept lanes is a **simple rectangular clip** of `"transformed gel"` (`gel seg k`), separated by `SPLICE_GAP_CM = 0.15 cm` across trimmed gaps; places `label lane n` and `label band <MW>` directly in transformed coordinates.
  - Does **not** call `profiles.analyze()` and does **not** write `<stem>.mw.json`.
- `epcraft canvas transform-to-profile DOC [--dpi] [--port]` —
  - Samples straight vertical columns $[x_{i,0}, x_{i,1}] \times [Y_{\text{top}}, Y_{\text{bot}}]$ directly from `03 - Transformation`'s `"transformed gel"`, attaches per-row Jacobian `area_factor` from `warp.lane_area_factors(lane, Y_top, Y_bot, ppc)`, runs band calling & MW calibration, builds `05 - Profiles`, and writes `<stem>.mw.json`.
- `epcraft export DOC --canvas {crop, lanes, transform, figure, profile, all} [--format png|json]`
- `epcraft import DOC --canvas {crop, lanes} --input PATH` (schema v2 `ep-craft-workbench-lanes` or `ep-craft-lanes`, preserving all anchor polylines).

---

## 4. Acceptance Criteria & Verification Plan

1. **Homography & Jacobian unit tests (`tests/gel/test_warp.py`):**
   - Exact corner mapping: $\mathbf{H}_k(0,0) = \mathbf{q}_{00}, \dots, \mathbf{H}_k(1,1) = \mathbf{q}_{11}$ to $< 10^{-12}$ cm.
   - Parallelogram / rectangle reduces to exact affine ($h_{20} = h_{21} = 0$, $J_{\text{area}} \equiv 1.0$).
   - Unequal anchor counts ($m \ne n$) produce the exact station union $T_L \cup T_R$ and $C^0$-continuous shared separator coordinates between adjacent lanes.
   - Closed-form Jacobian mass conservation: synthetic tilted/curved Gaussian band across 3+ quads integrates $\int \text{ink}_{\text{rect}}\,J_{\text{area}}\,dy$ within $< 0.5\%$ of analytic 2D integral.
   - Full-gel rectification (`rectify_gel_rgb`) with drooping left lanes (like `02 - Workbench` screenshot) produces **0 transparent pixels** (`min(alpha) == 255`), flat top at $y = 0$, flat bottom at $y = Y_{\text{bot}}$, and aligned horizontal bands across curved and straight lanes.
   - Degenerate / concave quad raises `WorkbenchError`.
2. **Five-canvas layout & transitions (`tests/cli/test_pipeline.py`, `tests/cli/test_workflow.py`, `tests/core/test_core.py`):**
   - `init-canvas` creates `("Crop", "Lanes", "Transformation", "Figure", "Profiles")` in 4-vertical + 1-right layout with zero overlap.
   - `lanes-to-transform` updates `edge n.k` on `02 - Lanes` AND writes `"transformed gel"` on `03 - Transformation`; second run is a 0-op no-op.
   - `marker-band-detect` and `sample-band-detect` place horizontal lines on `03 - Transformation`.
   - `transform-to-figure` clips directly from `"transformed gel"` without calling `profiles.analyze()`.
   - `transform-to-profile` writes `05 - Profiles` and `<stem>.mw.json` with `area_factor` and `warped` flags; `dens measure` passes mass conservation and disclosure checks.
3. **Full test suite green:** `.venv/bin/python -m tests` passes 100% with zero regressions.
