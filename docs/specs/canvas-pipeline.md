# Spec: Canvas Pipeline (One Command per Canvas Transition, One `--entry` to Resume)

Status: superseded in part by `docs/specs/five-canvas-quad-rectification.md` (5 canvases `Crop`/`Lanes`/`Transformation`/`Figure`/`Profiles`, stage names `crop-to-lanes`/`lanes-to-transform`/`transform-to-*`, CLI groups `epcraft lanes`/`epcraft transform`) · Original: accepted · Scope: `src/epcraft` + `skills/epcraft-label` · Written 2026-11-27 · Supersedes the `workflow` group in `docs/specs/vectorcraft.md` §9 · Builds on `docs/specs/gel-prior.md`, `docs/specs/crop-artboard.md`

## 1. Problem

Today the labeling flow is split three ways that do not line up:

1. `figure render` runs photo → document → PNG → report in one shot and cannot resume: any fix to the crop, the lanes or the ladder means re-running it and losing every later edit.
2. `epcraft workflow` has the right *steps* (`init-canvas`, `img-to-crop`, `crop-to-workbench`, `workbench-to-profile`, `workbench-to-figure`, `export`) but no way to chain them: the user must run each one by hand, and it stops before writing `fig.mw.json`.
3. `figure sync` / `workbench sync` re-reads the whole document and recomputes *everything at once*, so there is no way to say "the lanes are fixed now, redo only the labels" or "only redo the sample bands".

The result is that a hand correction has no precise continuation point, and the command names do not say which canvas they touch. The flow the user actually wants is a **canvas state machine**: four canvases (`Crop`, `Workbench`, `Profiles`, `Figure`), each with its own editable state, explicit one-way transitions between them, and a resume point after every transition.

## 2. Decisions (grilled 2026-11-27, bead `ep-yzt`)

1. **Two layers, no overlap.** `epcraft canvas <transition>` moves state from one canvas to the next; `epcraft pipeline <target> --entry=<stage>` chains the stages from `--entry` to the end. Canvas-internal editing lives in the per-canvas groups (`crop`, `workbench`). `profile` and `figure` groups exist but hold no commands: `workbench-to-profile` and `workbench-to-figure` are *transitions* (`canvas`), and neither canvas has anything a user adjusts by hand.
2. **`init-canvas` does not launch.** Document creation is offline. `pipeline` requires VectorCraft to be **already running with `--control`**; it never spawns the app (`epcraft launch` does that, once, as a precondition).
3. **Default resume point is the start.** `--entry` defaults to `init-canvas`, and `--mode=label` is the default (and only) mode today; the `--mode` enum exists so a quantification mode can be added later without a new command name.
4. **Stage names are verbs of what they touch.** `crop` (place the crop frame), `lane-position`, `lane-label`, `marker-band-detect`, `sample-band-detect`, `workbench-to-profile`, `workbench-to-figure`, `export`.
5. **Every stage is independently callable** and touches only its own layer set. That is the invariant that makes resume safe: `lane-label` never moves the lane separators the user just dragged; `marker-band-detect` never touches sample bands; `sample-band-detect` never touches the ladder.
6. **`lane-position` has two modes.** `auto` (default) re-seeds the lane separators from the wells / pitch prior. `manual` applies coordinates supplied by a caller — typically a vision model that looked at the exported Workbench PNG — either as a whole set (`--positions`) or as per-line nudges (`--move`, `--line`).
7. **The Figure keeps only lane interiors.** Non-lane gel (left of lane 1, right of lane n, and anything outside a lane's own `left_cm..right_cm`) is dropped. Adjacent kept lanes are butt-joined; when a trimmed lane sits between them the splice gap (`SPLICE_GAP_CM = 0.15`) and its disclosure line remain (mandatory per `gel-prior.md` §6b).
8. **Import/export is per canvas, at the top level.** `export --canvas {crop,workbench,profile,figure,all}` writes PNGs (`figure` by default plus every other canvas when asked); `--format json` covers the two canvases with editable state (`crop`, `workbench`). `import` accepts only those two and never runs downstream stages.
9. **Direct refactor, no compatibility shims.** The old flat commands (`render`, `sync`, `edit`, `export`) and the `workflow` group are removed rather than aliased: two names for one transition is exactly the confusion this spec removes.
10. **Config is remembered in `ep-meta`.** Values given once (`--gel-size`, `--markers`, `--preset`, `--lanes`, `--trim-lanes`, `--dpi`) are persisted and reused by later stages; an explicit flag on a later run overrides and updates them.

## 3. Canvas model

| Canvas | Editable state (owned by the user) | Written by | Read by |
|---|---|---|---|
| `Crop` | `crop` frame (move / rotate / uniform scale) over the `photo` preview | `canvas img-to-crop` (photo), `crop` (frame) | `canvas crop-to-workbench` |
| `Workbench` | `lanes` separators (anchor polylines, no shared `window` layer), `trimmed` marks, `marker bands`, `sample bands` | `canvas crop-to-workbench`, `workbench lane-position` / `lane-label` / `marker-band-detect` / `sample-band-detect` | `canvas workbench-to-profile` / `-figure` |
| `Profiles` | nothing (derived) | `canvas workbench-to-profile` | the user's eyes; `export` |
| `Figure` | label text / size / angle / position (kept by `plan_sync`) | `canvas workbench-to-figure` | `export` |

Layer ownership is unchanged from `vectorcraft.md` §4.2 (`workbench.LAYERS`), including `analysis` (lane numbers, rebuilt every time), `ep-meta` (run metadata), and the rule that bindings are made by **layer**, not by object name.

## 4. Command tree

```text
epcraft
├── launch [DOC]                                   # attach to / start VectorCraft with --control
├── pipeline <target> [--out DOC] [--mode label] [--entry STAGE]
├── canvas
│   ├── init-canvas <doc>                          # offline: four empty canvases + layers
│   ├── img-to-crop <image> --doc <doc>            # photo → Crop (requires the tab to be open)
│   ├── crop-to-workbench <doc>                    # Crop frame → gel PNG on Workbench + seeded lanes
│   ├── workbench-to-profile <doc>                 # Workbench → Profiles
│   └── workbench-to-figure <doc>                  # Workbench → Figure (lane interiors only)
├── crop
│   ├── detect <doc>                               # detect the gel face, place the Crop frame
│   └── probe <image>                              # probe only: no files, no app
├── workbench
│   ├── lane-position <doc> [--mode auto|manual] [--positions …] [--move …] [--line …]
│   ├── lane-label <doc>                           # lane numbers + names + trimmed marks
│   ├── marker-band-detect <doc>                   # rebuild the marker ladder
│   └── sample-band-detect <doc>                   # rebuild sample band ticks
├── profile                                        # reserved, no commands yet
├── figure                                         # reserved, no commands yet
├── export <doc> --canvas {crop,workbench,profile,figure,all} [--format png|json] [--out PATH]
├── import <doc> --canvas {crop,workbench} --input PATH
├── densitometry (alias: dens) …                   # unchanged, offline
├── doctor                                         # environment and control connection check
└── selftest                                       # unchanged
```

Bare groups print usage and exit `2` (unchanged). Errors stay one line on stderr with exit `2` (`RuntimeError` / `OSError` / `ValueError`).

## 5. `pipeline`

### 5.1 Stage list (the only `--entry` values)

```
init-canvas → img-to-crop → crop → crop-to-workbench → lane-position → lane-label
            → marker-band-detect → sample-band-detect → workbench-to-profile
            → workbench-to-figure → export
```

Each stage delegates to the string-identical canvas command; `pipeline` adds only the chain, the launch precondition and the tab handling. A stage that finds its own work already up to date is a no-op with a `[i]` line (0 changes is success, as it is today for `sync`).

### 5.2 Target and `--out`

| `--entry` | `<target>` | `--out` |
|---|---|---|
| `init-canvas` | the **photo** | `.vectorcraft` path; default = the photo's directory + photo stem + `.vectorcraft` |
| `img-to-crop` and later | the **document** | rejected (`init-canvas` owns creation) |

`--entry=img-to-crop` therefore needs the photo again: `epcraft pipeline fig.vectorcraft --entry=img-to-crop --image <photo>`.

### 5.3 VectorCraft preconditions

`pipeline` never launches the app. Before any stage runs it requires the control port to be listening; if it is not, it exits `2` with `VectorCraft 没在控制口 <port> 上监听 —— 先跑 epcraft launch`.

| `--entry` | Tab requirement |
|---|---|
| `init-canvas` | none before; the new document is opened into a tab (and activated) through the already-running app |
| `img-to-crop` | the document **must already be open in a tab**; otherwise exit `2` (do not open it silently — the user may have several figures open and `img-to-crop` writes into the highlighted one) |
| `crop` and later | reuse the tab if open; otherwise `open` + activate it, then continue |

`launch` attaches to an existing control instance or starts VectorCraft with `--control`. An app already running without a control port must be closed manually. VectorCraft 0.25.1 authenticates each connection. `launch` supplies and stores the token for an instance it starts. An independently started instance uses the same `VECTORCRAFT_CONTROL_TOKEN_FILE` or `VECTORCRAFT_CONTROL_TOKEN` for VectorCraft and EPCraft.

### 5.4 `ep-meta` config memory

`img-to-crop` / `crop-to-workbench` persist `photo`, `photo_sha1`, `gel_preset`, `gel` (`width_cm`, `height_cm`, `lane_count`, `lane_pitch_cm`), `preset`, `dpi`, `profiles_layout`, `label_angle` / `lane_angles`, `trim_lanes`, `marker_config` (library path or inline JSON + the resolved preset), `marker_lanes`, and `lane_names`. Later stages read them when their flags are omitted; an explicit flag wins and is written back. A stage that needs a value present in neither flags nor `ep-meta` fails with the name of the stage that would have written it.

## 6. Stage contracts

Each row is the whole write set of that stage. Anything not listed is untouched, so a resume from any `--entry` is safe.

| Stage / command | Reads | Writes | Never touches |
|---|---|---|---|
| `canvas init-canvas` | — (refuses an existing path) | document skeleton: artboards `Figure`/`Workbench`/`Profiles`/`Crop`, all `workbench.LAYERS`, empty `ep-meta` | any canvas content; the app (offline) |
| `canvas img-to-crop` | photo; `--gel-size`, `--gel-lanes`, `--dpi` | `photo` layer, `Crop` artboard rect, `ep-meta` (`photo`, `photo_sha1`, `gel`, `preset`, `dpi`) | the `crop` frame; all other canvases |
| `crop detect` | photo (stage 1 under the preset prior) | `crop` layer (one rectangle, preset aspect), `ep-meta.crop` (`frame_px`, `stage1`) | `photo` layer; Workbench and later |
| `canvas crop-to-workbench` | `Crop` frame (live or saved), `ep-meta.photo` + sha1, marker + lane config | gel PNG on `Workbench`, `lanes`, `trimmed`, `analysis`, `marker bands`, `sample bands`, `ep-meta` (`crop.frame_px`, `dpi`, `profiles_layout`) | `Figure`, `Profiles`; the `Crop` frame |
| `workbench lane-position` | gel PNG, `--mode`, `--lanes`/`--gel-size` prior, or `--positions`/`--move`/`--line` | `lanes` layer (n+1 anchor polylines, any anchor count), `ep-meta` lane geometry | `analysis`, `trimmed`, `marker bands`, `sample bands` |
| `workbench lane-label` | `lanes` separators, `--lanes` / `--trim-lanes` / `--label-angle` | `analysis` lane numbers, `trimmed` marks, `ep-meta` (`lane_names`, `lane_angles`, `label_angle`) | `lanes` separators |
| `workbench marker-band-detect` | gel PNG, lane geometry, marker config (`--markers`/`--preset`/`--lane`, else `ep-meta`) | `marker bands` layer (`band <MW>`), `ep-meta.marker_lane` + `marker_confidence` | `lanes`, `trimmed`, `sample bands` |
| `workbench sample-band-detect` | gel PNG, `lanes`, `marker bands`, `sample bands` (as overrides), `--reset-peaks` | `sample bands` layer (`peak n.k`), `ep-meta` (`peak_auto`, `peak_overrides`, `bands`) | `lanes`, `marker bands` |
| `canvas workbench-to-profile` | Workbench + analysis | `Profiles` artboard `profiles` layer, `<stem>.mw.json` | `Workbench` layers, `Figure` |
| `canvas workbench-to-figure` | Workbench + analysis + existing Figure labels | `Figure` `gel` (lane-interior `gel seg` clips), `labels`, artboard size, `<stem>.mw.json` | `Workbench` layers, `Profiles` |
| `export --canvas …` | document (via the app) | PNG(s); `<stem>.mw.json` when `figure`/`all` | the document |
| `import --canvas …` | JSON file | that canvas only (`crop` frame, or Workbench lanes/bands/ticks), then save | other canvases; no downstream stage |

`workbench-to-profile` and `workbench-to-figure` keep the existing derived-stage machinery: `plan_sync` produces an incremental plan (label text / size / angle / position survive), `_stage_filter` keeps only ops that belong to the target canvas and its layers, and `_canonical` + index remap make a reordered artboard list harmless. Both write `fig.mw.json` because both recompute the analysis.

## 7. Figure: lane interiors only

`figure.targets` currently derives segment edges from the **midpoints between neighbouring lane centres** (`gel/lanes.py: strips`, `x0 = 0.0` for the first lane, `x1 = gel_width_cm` for the last), which keeps the gel outside the lane grid. New rule:

- A kept lane's source range is its own boundary pair: `left_cm .. right_cm` at the lane's top edge, and `left_points[-1][0] .. right_points[-1][0]` at its bottom edge (`left_bottom_cm` / `right_bottom_cm` were the trapezoid form of the same thing, and are gone with the anchor-polyline model — see `curved-lane-rectification.md`). A lane whose sides are not two-point straight lines is rectified first, so the segment sees a rectangle.
- The outside-the-lanes gel is dropped: no first-lane left margin, no last-lane right margin.
- Kept lanes that are adjacent in the original gel are butt-joined (no gap, no splice line). A run boundary caused by a trimmed lane keeps `SPLICE_GAP_CM` and its disclosure line.
- The output width is therefore `Σ (right_cm − left_cm)` over kept runs plus `(runs − 1) × SPLICE_GAP_CM`.
- Snowflake guard: a run whose width is ≤ 0 (separators crossing, or a lane dragged onto its neighbour) is a `WorkbenchError` naming the lane, same as `validate` does today.

## 8. `export` / `import`

| Form | Output |
|---|---|
| `export DOC --canvas figure [--dpi 300] [--background white]` | `<stem>.png` (default `<stem>` = document stem) |
| `export DOC --canvas {crop,workbench,profile} --format png` | `<stem>.crop.png` / `<stem>.workbench.png` / `<stem>.profile.png` |
| `export DOC --canvas all --format png [--out DIR]` | the four PNGs above, plus `<stem>.png` |
| `export DOC --canvas crop --format json [--out PATH]` | the Crop frame: `ep-meta.crop` plus the resolved `frame_px` corners and `dpi` |
| `export DOC --canvas workbench --format json [--out PATH]` | the existing versioned Workbench snapshot (`schema: "ep-craft-workbench-lanes"`, `workbench_io`), now without its trailing `sync` |
| `import DOC --canvas crop --input PATH` | validate, replace the `crop` layer + `ep-meta.crop`, save |
| `import DOC --canvas workbench --input PATH` | validate, apply lanes / trim / names / marker lane / bands / ticks as one undo step, save |

Rules carried over unchanged: `--out` must not resolve to a file the command reads, the output directory must already exist (never created implicitly), and a `figure` PNG target may not be the document. `import` is strict all-or-nothing and never runs a downstream stage; the message tells the user which `epcraft canvas …` (or `pipeline --entry=…`) to run next. `export --dpi` defaults to `300` for `figure` and to `ep-meta.dpi` for the other canvases.

## 9. Removed

| Removed | Replacement |
|---|---|
| `epcraft workflow …` (all six stages) | `epcraft canvas …` |
| `epcraft figure render IMAGE --out DOC` | `epcraft pipeline IMAGE --out DOC` |
| `epcraft figure sync` / `workbench sync` / `crop sync` / `profile sync` | the narrow stage commands, or `pipeline --entry=<stage>` |
| `epcraft workbench edit --keep/--trim/--labels/--label/--shift-labels/--marker-lane` | `workbench lane-label` (names, trim) and `workbench marker-band-detect --lane` |
| `epcraft figure export` / `workbench export` / `workbench import` | `epcraft export --canvas figure` and `epcraft export/import --canvas workbench` |
| `--splice-gap-cm` removal notices for flags that already went away | unchanged (still refused with the existing message) |

`docs/specs/vectorcraft.md` §9 keeps its history but gains a pointer that the command table moved here; `docs/specs/gel-prior.md` §6b keeps the stitching rule (the gap itself is unchanged — only the segment edges change).

## 10. Acceptance

1. **Chain from the start**: `epcraft launch` once, then `epcraft pipeline IMG_0001.HEIC --gel-size … --markers … --preset 3 --lanes lanes.json --trim-lanes 1,15` produces `fig.vectorcraft`, `fig.png`, `fig.mw.json` in one run, and a second identical run reports every stage as 0 changes.
2. **Resume after a hand fix**: drag the crop frame → `pipeline --entry=crop-to-workbench` re-crops and re-seeds Workbench; drag lane separators → `--entry=lane-label` (or `--entry=marker-band-detect`) keeps the separators exactly where the user left them (byte-identical `lanes` layer).
3. **Isolation**: each workbench stage run twice changes nothing; `lane-label` alone changes no `lanes` object; `marker-band-detect` alone changes no `sample bands` object; `sample-band-detect` alone changes no `marker bands` object.
4. **Launch precondition**: with VectorCraft not running, every `pipeline` entry exits `2` with the `先跑 epcraft launch` line and starts no process; `canvas init-canvas` still succeeds offline and prints the launch hint.
5. **Tab precondition**: `--entry=img-to-crop` with the document not open exits `2` and mentions the file name; with it open, it writes no other tab.
6. **Figure interiors**: render a gel with 15 lanes and `--trim-lanes 1,15`; lanes 2–14 appear but the gel left of lane 2 and right of lane 14 is gone; the exported width equals `Σ lane widths` within 1 px; a trimmed gap in the middle keeps a 0.15 cm white break with its disclosure line.
7. **Manual lane positions**: `workbench lane-position --mode manual --positions lanes.json` reproduces the given separators to ≤ 0.01 cm; `--move 4=+0.03` moves exactly line 4.
8. **Export/import**: `export --canvas all` writes four PNGs + `fig.mw.json`; `import --canvas workbench` restores a scene and saves without syncing; every `--out` that aliases an input is refused (`--out` pointing at the document, at the JSON, or at a directory).
9. `epcraft selftest` and the whole `tests/` suite stay green. `doctor` checks the current VectorCraft control connection.

`tests/cli/test_pipeline.py` covers the initial chain, repeat execution, resumption after hand edits, the launch precondition, and the tab precondition. `tests/gel/test_marker_redetect.py` covers the isolated Workbench stages and manual positions. `tests/gel/test_lane_quad_acceptance.py` covers Figure interiors and splice disclosure. `tests/cli/test_workflow.py` covers canvas import and export, and `tests/vc/test_control_auth.py` covers the authenticated control connection.

## 11. Not covered

Perspective (keystone) correction; a crop frame with a non-preset aspect; changing `--gel-lanes` or the gel preset mid-flow (still a fresh `init-canvas` + `img-to-crop`); a `--mode=dens` pipeline (the densitometry chain stays its own offline command group); GUI editing of `Profiles` or `Figure` structure beyond the existing `plan_sync` label preservation.
