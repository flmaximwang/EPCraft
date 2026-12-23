# Spec: VectorCraft as the Editing Surface

Status: implemented · Scope: `src/epcraft` + `skills/epcraft-label` · Written 2026-10-22. Supersedes `docs/specs/archive/editable-output.md` (the HTML editor, SVG writer and `export` were removed). Builds on `docs/specs/gel-prior.md` (gel preset, frozen stages, record coordinates).

## 0. Why

The 2026-10-22 failure report on five SDS-PAGE photos (`~/Downloads/DGC/ANALYSIS-REPORT.md`, IMG_1496–1500, 15-well mini-gel, WJ103 marker) blamed `pitch_from_row` / `split_wide` / `fill_gaps` / `snap_to_anchors`. **Those were removed in T3** (`d8761f2`). The report ran against an outdated copy of the skill. With the current code the lane count is always the preset's 15, and a batch on the same photos rendered all five figures.

What is still wrong:

- **The lane grid can be one lane off.** On IMG_1496 the marker is in well 1 (confirmed by the user), but the grid puts the ladder in lane 2, and the batch labelled it that way. The column-profile phase fit has too little ink to lock onto when most lanes are faint or empty.
- **No way to correct it.** When detection is wrong, the only fix is flags and a re-run. The HTML editor only edits text, so it can't move a lane, fix a band or change the MW report.
- **Faint sample lanes are invisible in the outputs.** On these gels the sample bands are 3–4 grey levels deep and the ladder about 24. The MW report lists called bands only, with no curve to check them against.
- **Manual workarounds in the batch.** For IMG_1497 the old detection found only 10 ladder bands, so the batch rewrote the marker labels by hand, dropping 35 kD. (V4/V8 later showed all 11 bands are there; lane 1 sits on a damaged gel edge.)

Automatic detection won't be perfect on phone photos. So the skill should **make a good first guess, then let the user correct it by hand, and follow the correction**: the user moves lane lines and band lines in VectorCraft, and the agent re-reads them and updates the labels, curves and MW report.

## 1. Goal

- `render` writes **`fig.vectorcraft`** (the editable document), **`fig.png`** (the figure, exported by VectorCraft from that document) and **`fig.mw.json`** (MW report with the raw per-lane grey-scale profiles).
- The detected lane boundaries (anchor polylines) and the marker band rows are **editable objects** in the document.
- A new **`sync`** command reads the user's edits from the live VectorCraft document. It recomputes profiles, bands and MW, updates the labels, curves and figure in place, saves, and re-exports `fig.png` and `fig.mw.json`.

## 2. Decisions

1. **Three outputs only:** `fig.vectorcraft`, `fig.png`, `fig.mw.json`. Debug and lane-configuration information lives in the document as layers, never as separate pictures. These are removed: `fig.gel.png`, `fig.scene.json`, `fig.html`, `fig.svg`, `--debug PNG` and `--record` JSON.
2. **Python writes the `.vectorcraft` file directly** (§5). The app is not needed to create it.
3. **The PNG always comes from VectorCraft's own export**, through the control port (§6). Then `fig.png` always matches what the user sees, both after `render` and after every `sync`. VectorCraft is a **hard requirement**: `doctor` checks for it, and `render` fails without it. It never writes a `.vectorcraft` without a PNG.
4. **Sync is live.** The user keeps the document open in a VectorCraft instance started with `--control`. `sync` reads the live document, applies updates in place, saves and exports. The user never closes or reloads anything.
5. **Lane model = anchor polylines, and there is no shared integration window.** Lanes are separated by open polylines: neighbouring lanes **share one polyline**, so n lanes need n+1 of them and every gap between two neighbouring polylines (by the x of their top anchors) is a lane. Each polyline carries **any number of anchors** (two = a straight line; three or more = a curved boundary), written as a plain anchor path with **no `live` shape**, so the Pen / Add Anchor Point tools work on it. A lane's analysis guides join **every anchor pair**: when the two separators have the same number of anchors they are paired in order (with two anchors this is the top and bottom edge — the y of the first and of the last anchors), and unequal anchor counts are reconciled through the normalized station union so no anchor is left without a guide. Those spans may be slanted, and the two sides may have different anchor counts. (Amended 2026-12 by `curved-lane-rectification.md`; the shared `window` layer and the four-endpoint trapezoid keys are gone, with no backwards compatibility. A document that still has a `window` layer is migrated on the first `sync` / `workbench import`: its two orange lines are deleted and the layer is renamed `window（旧，已废弃）` and hidden, so a second run finds nothing to do — the lane's guides are the `edge n.k` lines that join the k-th anchor pair of its separators.)
6. **Marker band lines carry their MW in their name** (e.g. `band 35`). Deleting a band line drops that calibration point, and renaming one changes its value. This replaces hand-rewritten marker label lists (the IMG_1497 case).
7. **The marker lane is found from the geometry:** it is the lane whose [L, R] contains the marker band lines. It is not a stored index, so it survives added or deleted lanes.
8. **Ownership on sync** (§4.4): the agent owns geometry (label x follows the lane centre, marker label y follows its band line, curves, figure crop). The user owns label **text, font, size and colour**, which are never overwritten.
9. **Lanes are kept by default.** Trimming happens only for lanes the user marks (§4.5). No automatic blank-lane trimming.
10. **Three artboards:** `Workbench` (edit here), `Figure` (derived, exported as `fig.png`) and `Profiles` (curves). The Figure is rebuilt from the Workbench on every sync, so splicing never complicates what the user edits.

## 3. Outputs

| File | Written by | Content |
|---|---|---|
| `fig.vectorcraft` | `render` (new); `sync` (saved in place via the app) | The document in §4. The gel image is embedded at analysis resolution (not linked, not a proxy). |
| `fig.png` | VectorCraft `document.export {artboard: 0, ppi: dpi}` | Figure artboard only, at `--dpi`; the app writes pHYs itself (measured in V0). |
| `fig.mw.json` | `render`, `sync` | §7: calibration, per-lane called bands with MW, and the **raw profile** per lane. `--no-mw` drops it. |

The terminal MW table stays.

## 4. Document structure

Units: VectorCraft points. Origin top-left, y down (verified in 0.14). Non-printing layers are still drawn by the export (V0), so the Figure artboard holds only printable art. 1 cm = 72/2.54 pt. Physical size is kept: the gel is `width_cm` wide on every artboard (the preset still sets the scale).

### 4.1 Artboards

| # | Name | Content | Exported |
|---|---|---|---|
| 1 | `Figure` | Gel (cropped/spliced) + lane labels + marker labels, page margins per today's page rule | → `fig.png` |
| 2 | `Workbench` | Whole straightened gel face, all lane polylines, per-lane edge guides, marker band lines, detected-band ticks, lane number tags | no |
| 3 | `Profiles` | One curve per lane, stacked, with a shared y axis in cm and MW ticks | no (the user can export it by hand) |

Artboard 1 is `Figure` so that a plain "export" in the app also gives the figure.

### 4.2 Layers and objects

Object names are the binding between the document and the analysis. The agent only touches objects in the layers below, and finds them by name.

| Layer | Artboard | Lock / print | Objects (name) | Edited by the user |
|---|---|---|---|---|
| `gel` | all | locked, printable | Workbench: one image `gel`. Figure: one clipped instance per kept segment `gel seg k`, splice lines `splice k` | no |
| `lanes` | Workbench | unlocked, non-printing | open polylines named `lane` (n+1 for n lanes, any anchor count, y strictly increasing); spans each lane's own top→bottom edge | **move anchors, add anchors, add, delete** |
| `marker bands` | Workbench | unlocked, non-printing | horizontal lines `band <MW>` over the marker lane | **move, delete, rename** |
| `trimmed` | Workbench | unlocked, non-printing | trim marks: short lines whose midpoint lies inside a lane (§4.5) | **draw, delete** |
| `analysis` | Workbench | locked, non-printing, agent-owned | lane number tags `tag n` | no (rebuilt every sync) |
| `sample bands` | Workbench | unlocked, non-printing | ticks for sample bands, named `peak n.k` (n = lane, k = 1, 2, … top to bottom in that lane). A line the user draws is read by its midpoint x, whatever its name (§7.5) | **move, add, delete** |
| `labels` | Figure | unlocked, printable | lane labels `label lane n`, marker labels `label band <MW>`, user-added free text (any other name, never touched) | **text and style**; position is agent-owned |
| `profiles` | Profiles | locked, printable | `curve n`, axis, band markers, lane captions | no (rebuilt every sync) |
| `ep-meta` | Workbench, off-page | hidden, locked, non-printing | one text object `ep-meta` holding the run metadata JSON (§4.6) | no |

Line style: lanes cyan, per-lane top/bottom edge guides pale cyan, marker bands magenta, sample band ticks green, 0.5 pt, so they are easy to grab and tell apart (it mirrors today's debug overlay).

### 4.3 Reading the Workbench (validation)

`sync` refuses to change anything and prints what to fix when:
- fewer than two `lane` lines, two lines on top of each other, or a vertical line / a mark outside every lane in `trimmed`;
- `top` or `bottom` is missing, or `top` is below `bottom`;
- no lane contains all the `band <MW>` lines, or they span more than one lane;
- a band name doesn't parse as a number, or MW is not monotonic with y.

A marker lane holding 0, 1 or 2 `band <MW>` lines is **not** a validation failure (the old "at least 3 bands" refusal is gone, ep-blz acceptance): `sync` proceeds, the calibration is reported as-is — 0 bands → `calibration.points: []`, 1 band → that single point with no extrapolation, 2 bands → interpolation between just those two — and when fewer than 2 points exist the sample MWs cannot be estimated at all (`mw_kda: null` for every sample band — a single point carries no slope, so even a band sitting exactly at that y gets no MW; report note `标定点不足 2 条（k 条 band 线）：样品分子量无法估计`). Two bands are normal and interpolate between those two points. The results are always delivered rather than refused, and the low-confidence mark stored in `ep-meta` is kept as-is — `sync` neither adds nor clears it (a render that already called fewer bands than the labels name is low confidence through `picked < need`). The Workbench export/import schema accepts 0/1/2 bands as well, so such documents round-trip. With no band lines at all the marker lane is read back from `ep-meta.marker_lane` (written at render); only if that is missing does `sync` refuse. ``sample bands`` ticks are still never drawn in the marker lane.

Lines that are not quite vertical or horizontal (because of a user's drag) are read by their midpoint x or y. They are not rejected.

`sample bands` ticks are the one exception to "refuse": a tick whose midpoint falls outside every lane, or inside the marker lane, is ignored with a warning and does not stop `sync`. A mistyped tick must never cost the user the rest of the run.

### 4.4 Ownership on sync

| Object | Agent writes | Agent never changes |
|---|---|---|
| `label lane n` | x = lane centre, y = gap above the Figure gel top; created if the lane is new (text `?`, and the agent asks for the name); deleted if the lane is gone | text, font, size, colour, anchor |
| `label band <MW>` | y = its band line (mapped into the Figure); created/deleted with the band line | text, font, size, colour |
| free text in `labels` | — | everything |
| `gel seg k`, `splice k`, Figure artboard size | everything (crop from lane lines + kept lanes) | — |
| `peak n.k` ticks | the layer is rebuilt (create/delete as one undo step) so the ticks in each lane equal that lane's auto-called bands plus its overrides (§7.5), named `peak n.k` | — the user's delete / move / draw is read back as an override and is never silently discarded |
| `analysis`, `profiles` layers | everything | — |

Lane numbering `n` is left-to-right among kept + trimmed lanes. When lanes are added or deleted, existing labels are matched by **lane order**: lane `i` keeps the name lane `i` had; a lane beyond the old count is new (`None`, the agent asks for its name); extra old names are dropped. There is no positional tolerance (issue #1: any tolerance eventually splits one lane in two). The per-lane peak overrides in `ep-meta` follow exactly the same rule, so a lane's edits move with it when a separator line is deleted and its right-hand neighbours shift left.

### 4.5 Trimming

Every lane is kept by default. To drop a lane from the Figure, the user draws a short line inside that lane in the `trimmed` layer, or passes `--trim-lanes 1,2` to `render`, which draws those marks. Trimmed lanes still get a profile and appear in `fig.mw.json` (`"trimmed": true`). Non-contiguous kept lanes are spliced exactly as today: segment boundaries sit at the midpoint between neighbouring lanes, and a splice line is drawn. `--keep-lanes` is replaced by `--trim-lanes`.

### 4.6 Run metadata

What `sync` needs and can't read from geometry: the skill version, the photo path, the gel preset, the marker preset, px/cm of the embedded gel, dpi, the lane names given at render time, the previous lane centres (diagnostics only, §4.4), the sample bands the last sync called automatically, and the user's overrides on them. Stored in the `ep-meta` text object (§4.2), written by the file writer and updated with `text.setText`. V0 ruled out the alternatives: custom keys are dropped on save, and the File Info description is copied into the exported PNG.

The two band keys, both keyed by lane number as a string (cm, top down; the marker lane is absent):

```json
"peak_auto":      {"1": [2.10, 2.71], "2": [1.98, 3.02]},
"peak_overrides": {"2": {"suppress": [3.02], "add": [4.41]}}
```

`peak_auto` is what the detector called in each lane in the last sync — **before** overrides, so the next sync can tell "the user deleted this" from "the detector stopped calling it". `peak_overrides` is the difference the user made (§7.5); a lane with no entry is fully automatic.

## 5. `.vectorcraft` file (format version 4, VectorCraft 0.14.0)

Measured in V0; full details in `references/vectorcraft.md`. The writer emits the **inline** encoding (one JSON object, images as base64 `data`). The reader also accepts the `\0VCBLOBS\0` blob container below and gzip. The app's loader is strict about missing fields, so every object is **deep-copied from `templates/kinds.vectorcraft`** (app-saved), never built from scratch. Unknown keys are dropped on save.

```
<UTF-8 JSON object> "\n" "\0VCBLOBS\0" <blob bytes concatenated>
```

- Top level: `format: "vectorcraft"`, `version: 4`, `generator`, `document`, `images`.
- `images[key] = {mime, blob: [offset, length]}`. Offsets are relative to the first byte after `\0VCBLOBS\0`. Image objects reference `key`, carry pixel `width`/`height`, and place the image with the affine `xf = [a, b, c, d, tx, ty]`. Our gel images are **embedded** (no `link`, no `proxy`).
- `document`: `units: "Points"`, `artboards[] {id, name, rect{x0,y0,x1,y1}}`, `layers[]` (each `kind.type: "layer"` with `children`), `next_id` > every used id, plus the bookkeeping fields copied from the app-saved template `templates/kinds.vectorcraft` (swatches, graphic styles, grid, …).
- Lines: `kind.type: "path"`, a 2-anchor open subpath, `live: {shape: "line", a, b}`, with a stroke in `appearance`. Text: `kind.type: "text"`, point text, `xf` translation, `runs[{text, style}]`, `para.justify`.
- The writer emits only what it needs. The reader reads only what it needs: names, layer membership, line endpoints, text content/position/style, and the gel blob. Any field it doesn't know is preserved when the agent edits through the app. The agent never rewrites the file directly after `render`.

## 6. Control port

- Attach to the instance on `--port` (default 7797). If none is listening, launch `VectorCraft --control <port> fig.vectorcraft` and remember that we started it. A running instance without `--control` can't be reached and is never closed: `epcraft launch` starts a new controlled instance on the target port alongside it, without asking the user to save or quit (see [`launch-multi-instance.md`](launch-multi-instance.md) §2–§3).
- Call `ui.inspect` after opening and cancel any dialog (missing links, …).
- `sync` reads with `document.json` (exact geometry, names, text style). It writes with `object.move`, `path.setAnchors`, `text.setText`, `object.setProps`, `edit.clear`, `artboard.setProps`, `layer.move` and creates (then names) new objects. Everything runs inside one `edit.undoGroup` labelled `ep-craft sync`, so one ⌘Z undoes a sync, and a failure is rolled back with `cancel`. The command list and the pitfalls are in `references/vectorcraft.md`.
- Save with `document.save`, then poll until the file is newer than the request **and** parses (V0 caught one half-written read); time out after 60 s. Export with `document.export {artboard: 0, ppi: dpi}`: one artboard, with pHYs written by the app.
- Fonts: text items are created at their nominal size, never scaled (a scaled text box renders at the scaled size while the panel still shows the nominal one). The default font is Arial.
- **Several agents / instances:** different `.vectorcraft` files are independent; each writing command holds `document_lock(path)` over its whole read-modify-write, so edits to different files run in parallel and the same file queues instead of losing updates. The control port is guarded separately by `port_lock(port)` (`Client.undo_group`, `export_png`, `connect`'s launch handshake), always taken *after* the document lock, so RPC-heavy parts on one port serialize while computation and other ports stay parallel. By default `epcraft launch` reuses a controlled instance that is already listening (7797, or another `--control` port it discovers and prints as `export EPCRAFT_PORT=<port>`); it opens a new instance only when none is listening, and a *separate* instance only when given a different `--port <P>` / `EPCRAFT_PORT=<P>` (new instance on `P` if `P` is not listening) or `--new` (picks a free port via `pick_free_port` and prints `export EPCRAFT_PORT=<port>`; `--new --port <P>` refuses if `P` is already listening). Resolution order is explicit `--port` > `EPCRAFT_PORT` > `VECTORCRAFT_CONTROL_PORT` > 7797 (spec [`launch-multi-instance.md`](launch-multi-instance.md) §3). Both are `fcntl.flock` locks under `~/Library/Caches/EPCraft/locks` (override `EPCRAFT_LOCK_DIR`), reentrant per thread, released by the kernel on crash, default wait 60 s (`EPCRAFT_LOCK_TIMEOUT`).

## 7. Analysis from the Workbench

The same code runs in `render` (on detected geometry) and in `sync` (on the user's geometry):

1. **Profile per lane:** for every row y between that lane's own top and bottom edge, the mean grey over x ∈ [L, R] of the embedded gel image (the image used for the figure, not the photo). Also an `ink = baseline − gray` curve, where `baseline` is the stage-3 top-hat (a sliding mean, half-window 0.30 cm, expressed in cm so it doesn't depend on resolution). Store `gray`, `baseline` and `ink` raw. V4 tried a morphological closing instead and rejected it: it turned smooth texture into a sawtooth and called bands on flat lanes.
2. **Bands per lane:** local darkenings of the lightly smoothed **raw grey** profile. **Local prominence** is how much darker the band is than the lighter of its two flanks within 0.15 cm. Not measured on `ink`: the sliding-mean baseline sags at strong bands, which leaves negative lobes beside them and turns the flat background between two strong bands into a ghost peak (a synthetic 4-band ladder gave 7 calls on `ink` and exactly 4 on raw grey). Not height above zero either: a faint band beside a strong one is negative on `ink`. A band is called when that prominence is ≥ 4 × the lane's **background** noise (MAD of the smoothed ink, iteratively excluding band rows and lobes). There is no absolute ink floor like `min_loose_ink=6`, so faint lanes still get their peaks. Each band reports prominence, SNR and width; the curve is the user's check. On IMG_1496 this calls 11/11 marker bands, finds the faint 3–4-grey-level sample bands, and calls nothing on empty lanes.
3. **Calibration:** two-point interpolation only — inside the span between two neighbouring `band <MW>` lines, `log10(MW)` is linearly interpolated **between those two points**. A global fit (`log10(MW) = a + b·y` least squares) is forbidden: on Tris-Tricine gels it is systematically off (it pushes 250 kD down ~40 % and 10 kD up ~30 %) and it does not even pass through the marker values. The calibration stores the points only — no fit coefficients, no R².
4. **MW per band**; a band whose y falls outside the marker span gets no number (`mw_kda: null`, `extrapolated: true`) — never extrapolate.
5. **Sample band overrides (user edits win).** The `peak n.k` ticks in `sample bands` are the band list the user sees and edits; the profile and the detector are untouched by them.
   - **Reading:** each tick belongs to the lane whose `[left_cm, right_cm]` contains its midpoint x, at its midpoint y. The name is not used (a hand-drawn line has no name).
   - **Matching**, per lane, tolerance `TOL = 0.05 cm` (`profiles.MIN_SEP_CM` — two real bands are never that close). Pair the document's ticks with the expected ticks (last `peak_auto` minus this lane's `suppress`, plus its `add`) by nearest distance, greedily, smallest first.
     - expected, missing in the document → an auto band goes into `suppress`; a hand-added band is removed from `add`;
     - in the document, not expected → added to `add`.
   - **Dragging a tick** is therefore a delete plus an add: the old y is suppressed and the new y is added. There is no "moved band" concept to keep in sync.
   - An `add` y is used exactly as drawn — it is not snapped to the nearest local minimum; that is what the user correcting a detector means.
   - A `suppress` that no longer matches any auto-called band (the detector moved it) is kept, and the sync summary says so (`道 3 的样品带 override 已经对不上`). Re-drawing the tick where the band now is cancels it through the normal diff.
   - **Per-lane, not global:** a lane with no override keeps being updated by the detector on every sync. One lane's edits never freeze the others.
   - **Overrides apply inside `analyze`:** suppressed bands are dropped; each `add` y is measured on the lane profile with the same formulas as an automatic band (prominence against the lighter flank within 0.15 cm, `snr = prominence / noise`, half-height width), and carries `"manual": true` in the report. `strongest` is chosen over all bands, manual ones included. Profiles artboard markers and the MW report follow the report, so they include manual bands; the report marks them (`✎`).
   - `render` writes a fresh document and starts with `peak_overrides` empty; only `sync` carries overrides forward (§12). `sync --reset-peaks [N…]` clears them for the named lanes, or for all lanes when none are named.
   - **marker ladder re-detection (ep-ugj).** The `band <MW>` lines born at render (§8) are not re-detected by `sync`: sample lanes follow the detector every run, but the ladder only snaps within `SNAP_CM = 0.06`. After the Crop frame moves or the lanes are reshaped the whole ladder is off, so `sync --reset-marker [--lane N]` re-runs `profiles.pick_marker` on the **current** gel face with the **current** lane geometry (`profiles.sample_lane`, so slanted lanes integrate over `L(y)…R(y)`), rebuilds every `band <MW>` line through the same "MW at birth" rule (`workbench.bands_from_rows`: k-th band → k-th MW slot, names from the label sequence), and writes `ep-meta.marker_confidence` from this run's gate. Candidate lanes: `--lane N` only, else the single `ep-meta.marker_lane`; a gate failure never refuses — the bands are rebuilt and the run is marked low confidence (`calibration.low_confidence`, `[!] 低置信`). The band-line deletes/creates/reshapes travel in the same `epcraft sync` undo group as labels, Profiles, `fig.png` and `fig.mw.json`; an identical detection yields zero ops. `--lane` without `--reset-marker` is an error, and `--dry-run` writes nothing (it refuses when the live document holds gel bytes the file lacks, instead of saving).

`fig.mw.json` (v2):

```json
{"version": 2, "units": {"x": "cm from gel-face left", "y": "cm from gel-face top", "gray": "0-255 (lower = darker)", "ink": "baseline - gray"},
 "calibration": {"method": "interp", "marker_lane": 1, "points": [[0.42, 250], ...]},
 "lanes": [{"lane": 1, "label": "M", "trimmed": false, "left_cm": 0.31, "right_cm": 0.74,
            "profile": {"y_cm": [...], "gray": [...], "ink": [...]},
            "bands": [{"y_cm": 2.1, "mw_kda": 23.5, "prominence": 4.1, "snr": 4.3, "manual": false, "extrapolated": false}]}]}
```

Coordinates are in cm on the gel face, as in the record (gel-prior §7). There are no photo pixels.

**Profiles artboard:** one `ink` curve per lane, drawn horizontally (the y in the gel becomes x on the plot, with MW ticks from the calibration on top) or vertically beside its lane. V5 chooses the layout and shows the user both options before fixing it. Called bands are marked; the marker lane is drawn with its calibration points.

## 8. Initial detection (render)

Only stage 1 (the gel face) still comes from the old pipeline. The Workbench is then seeded from the gel-face image alone (`workbench.from_image`, V8):
- **Lanes: an evenly spaced comb anchored on the wells** (`well_grid.py`). Each well shows as a dark U in the top 0.12 cm of the gel face, whether or not it was loaded. The comb `centre_k = c0 + k·pitch` is fitted over pitch (preset ±20%) and offset, maximising the well depth inside the 0.75·pitch windows minus outside, including the well-free side margins. Lane width is 0.7·pitch.
  - Measured on the five DGC photos: pitch 0.510–0.522 cm, well depth 41–87 grey levels (wells absent: 0.9–9.9).
  - Against the user's hand-placed IMG_1499 lanes: 0.015 cm mean, 0.042 cm max.
  - With no visible wells (depth < 20), it falls back to an even comb at the preset pitch, centred, and says so.
  - The old stage-2 column-ink fit is no longer used for seeding.
- **Marker lines: MW at birth (ep-bdt, 2026-11-12).** The marker lane's called profile peaks (§7) become `band <MW>` lines directly: the labels expand into an MW slot sequence (each label takes `max(1, rows)` slots, its numbers fill them in order), and the k-th detected band (y ascending) takes the k-th slot where it was detected. No pairing step. A count mismatch is **not** a refusal: k bands give k lines with the first k MWs, and `picked < need` is recorded in the confidence info. The cliff/floor gates still decide which candidate lane wins (first passing lane; if none passes, the best cliff ratio) but they only set **confidence**: the document and MW are written either way, with `ep-meta.marker_confidence` and `fig.mw.json`'s `calibration.low_confidence: true`, and the terminal prints `[!] 低置信`. When ≥3 bands are detected and the smallest adjacent gap is below 0.4 × the median gap (0.5 was in the ticket and false-alarmed on real ladders: IMG_1586 hand-placed 11 lines and the IMG_1496 synthetic 11-band ladder both sit at 0.46), a note says `识别条带偏多：… 疑似同一带劈成双峰，请微调` — advice only, no merging, no blocking, no acting on the user's behalf. Dragging band lines is an optional correction; it neither clears nor creates the low-confidence mark. The old stage-3 rows sat 0.13–0.5 mm low on all five photos.
- The preset's `lane_pitch_cm` is now 0.52; the old 0.565 assumed the 15 lanes fill the whole gel width.
- Regression fixtures: the five DGC photos, with the user's hand-placed IMG_1499 lanes as ground truth.

## 9. Commands

**The command table has moved.** This section is kept as history of the original `render` / `sync` / `probe` surface; the current command tree (`launch`, `pipeline`, `canvas`, `crop`, `workbench`, `export`, `import`, `densitometry`) is specified in [`canvas-pipeline.md`](canvas-pipeline.md) §4–§5, which supersedes the `workflow` group and the flat per-canvas commands below.

```bash
epcraft render IMG.jpeg --gel-size data/gel_size.json --markers data/markers.json --preset N \
    --lanes lanes.json [--trim-lanes 1,2] [--dpi 300] [--port 7797] --out fig.vectorcraft
epcraft sync fig.vectorcraft [--port 7797] [--dpi 300] [--reset-peaks [N ...]] [--reset-marker [--lane N]]
epcraft probe IMG.jpeg ...    # prints the detection; no files
epcraft doctor                # also checks VectorCraft.app and its version
```

- `render` writes the document, opens it in VectorCraft, exports `fig.png` and writes `fig.mw.json`. It prints which instance and port the user should keep open.
- `sync` changes nothing if the Workbench is unchanged and the labels are already in place (idempotent). It prints a diff summary, e.g. `lane 3 moved +0.12 cm; band 35 deleted; 2 labels re-centred; MW refit r² 0.97 → 0.99`.
- Text-only requests from the user ("rename lane 3 to WT") are done by the agent through the control port on `label lane 3`, then `sync` for the export. A re-render is never needed.
- `export`, `--svg`, `--no-editor`, `--debug`, `--record` and `--keep-lanes` are removed. Each one fails with a message naming its replacement.

## 10. Removed code

`editor.py`, `templates/editor.html`, `scene_svg.py`, `scene_png.py` (labels are now drawn by VectorCraft), `debug_overlay.py` (now the `analysis` layer), `record.py` (now the Workbench geometry + `ep-meta`). `scene.py` stays only if the Figure layout code (page rule, label anchors) still fits there; otherwise it's folded into the Figure builder. ImageMagick stays for reading, rotating and cropping the photo.

## 11. Acceptance

- On the reference photo and the five DGC photos, `render` writes exactly three files. The document opens in VectorCraft 0.14 without dialogs and shows three artboards and the layers in §4.2.
- `fig.png` has the Figure artboard's physical size within 0.01 cm, and pHYs equals `--dpi`.
- **Round trip, scripted (`tests/core/test_core.py`, no app):** build a Workbench model → move lane 3's lines by +0.2 cm, delete `band 35`, add one separator line, put one trim mark in `trimmed` → `plan_sync()` gives the expected ops (label moves/creates/deletes, figure segments, MW refit), and leaves user text and style alone.
- **Round trip, live (manual checklist, recorded in the ticket):** in VectorCraft, drag a lane line, rename a lane label and change its colour, delete a band line → `sync` → the label stays renamed and coloured but re-centres; the MW report and curves change; `fig.png` matches the window.
- `sync` run twice in a row changes nothing the second time.
- **Sample band editing (scripted, `tests/core/test_core.py`):** delete one tick in lane 15, draw one in lane 12, drag one → the lane's `peak_overrides` gains `suppress`/`add` like §7.5 says; a rebuilt report drops the deleted band, lists the drawn one with `manual: true` and an MW from its y; lanes without edits still change when the detector inputs change; a second `plan_sync()` on the result is empty.
- **Sample band editing (live, IMG_1586):** delete the 55.2 kDa call in lane 15 → it is gone from `fig.mw.json`, the terminal table and the MW table; draw a tick where the lane 12 faint band was missed → it appears; both survive a sync that moves an untouched lane.
- IMG_1496 seeds the marker in lane 1 (V8).
- `fig.mw.json` profiles have one sample per gel-image row within the window; `gray` matches an independent mean over the same pixels.

## 12. Out of scope

- Editing the gel crop, angle or brightness in VectorCraft (that needs a re-render; the `gel` layer is locked).
- Carrying edits across a re-`render` (a re-render starts a fresh document; the agent warns before overwriting an edited one).
- Perspective correction, band quantification (the profiles are raw data, not densitometry).
- Supporting VectorCraft versions other than 0.14.x; `doctor` warns on any other version.

## 13. Open decisions

- ~~V-D1 — trim marking~~ **Settled (V0):** a trim mark in the unlocked `trimmed` layer (originally: move the lane's line pair there; changed when lane lines became shared); sync re-strokes it grey.
- ~~V-D2 — run metadata location~~ **Settled (V0):** the `ep-meta` text object (§4.6).
- **V-D3 — Profiles layout:** horizontal stack with an MW axis, or vertical strips aligned beside each lane (V5 shows both).
- **V-D4 — overwrite guard:** does `render` onto an existing `fig.vectorcraft` refuse, back up (`fig.vectorcraft.bak`), or ask?
