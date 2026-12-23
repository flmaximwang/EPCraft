---
name: epcraft-label
description: >-
  Use when labeling an electrophoresis gel photo (SDS-PAGE, agarose): crop,
  straighten and rescale the gel to real size, seed lanes from the wells and
  marker lines from the ladder, and write an editable VectorCraft document
  (fig.vectorcraft), the figure PNG exported from it, and a MW report with raw
  per-lane profiles. The user corrects lanes and bands by hand in VectorCraft;
  the next `epcraft pipeline --entry=…` stage follows the correction. Protein-mass quantification is handled by the
  sibling `epcraft-quantify` skill, which reads this skill's `fig.mw.json` v2.
compatibility: >-
  macOS, python3 (stdlib only), ImageMagick 7 (`magick`), VectorCraft 0.25.1 or 0.14.x
  (driven through its `--control` port; the skill launches it). Uses the shared
  `epcraft` distribution, `epcraft` import package and `epcraft` CLI.
---

# Electrophoresis Gel Labeling

Turn a phone photo of a gel into a labeled figure at true physical size. Detection makes a first guess — including the ladder bands, each carrying its MW from birth; correcting it by dragging lines in VectorCraft is optional. The agent re-reads the lines and updates labels, curves, the figure and the MW report in place.

## Scope

- In: one gel photo, a marker preset, **a gel preset (`--gel-size`, mandatory; no default)**, a name for each sample lane, which wells hold ladders, lanes to leave out of the figure (optional), and a label angle (optional: `--label-angle` for lane names, **default 90°**; `--marker-label-angle` for marker labels, **default 0°**; or `angle` on a single `lanes.json` / `markers.json` entry; degrees, counter-clockwise, 90 = reads bottom-to-top). The ladder (marker) lane carries **no lane-name label by default** — only its `band <MW>` labels; name it explicitly if the user wants `M` on the figure.
- Out (exactly three files, same stem):

| File | Content |
|---|---|
| `fig.vectorcraft` | The editable document: five artboards `Crop` (photo preview + crop frame), `Lanes` (edit lane geometry here), `Transformation` (rectified gel + bands), `Figure` (exported), `Profiles` (curves). Structure: `references/photo-labeling-conventions.md` §4. |
| `fig.png` | The Figure artboard, **exported by VectorCraft** at `--dpi` (pHYs set). Always matches what the user sees. |
| `fig.mw.json` | Report v2: calibration points, every lane's raw `gray`/`baseline`/`ink` profile, called bands with MW. MW comes from two-point interpolation between neighbouring marker bands — no global fit. This is the handoff to `epcraft-quantify`. |

- Not covered: perspective correction (shoot straight, or `--angle`), identifying what a band is, brightness/contrast edits, a crop frame with a non-preset aspect on a fixed-size preset (`mini-gel`; `free_crop` presets such as `custom` accept any aspect), and **protein-mass quantification** — that is the separate `epcraft-quantify` skill (see Quantification handoff below). Labeling writes the three files above and nothing else.

## Files

| Path | Use |
|---|---|
| `epcraft` | The shared installed console command (normal use). Install once with `uv tool install .` (or `-e .` while developing); commands grouped by canvas (`launch`, `pipeline`, `canvas`, `crop`, `lanes`, `transform`, `export`, `import`, `doctor`, `selftest`), with `profile` and `figure` reserved as empty groups. `epcraft-quantify` uses the same executable; there is no second install. |
| `python3 -m epcraft` | Same CLI without the console script: from the repo root `PYTHONPATH=src python3 -m epcraft …`, or in the installed tool environment. There is no `scripts/` directory. |
| `src/epcraft/data/markers.json` | Marker preset library: `--markers src/epcraft/data/markers.json --preset <number or keyword>` (an ambiguous choice lists all presets). Installed wheel: ask `epcraft.data_dir()`. |
| `src/epcraft/data/gel_size.json` | Fixed-size gel preset (`--gel-size mini-gel` or its path). `lane_count × lane_pitch_cm ≈ width_cm` (±10 %) is checked on load. |
| `src/epcraft/data/gel_size_custom.json` | Free-size gel preset (`--gel-size custom`, `"free_crop": true`): `height_cm` is `null` and follows the frame drawn on `Crop`; width and height can be dragged independently. |
| `src/epcraft/templates/mini-gel-15lanes.{lanes,markers}.json` | Example configs; copy and edit. |
| `references/photo-labeling-conventions.md` | Config fields, document structure and ownership, `02 - Lanes` reading rules, seeding and band calling, `fig.mw.json` v2, Figure/Profiles layout, the canvas stage semantics, the Lanes JSON exchange, the module map (§12), the label-text recipe. |
| `references/special-cases-and-pitfalls.md` | Close band pairs, cropped photos, damaged gel edge, wells cut off, history. Read when a checkpoint fires. |
| `references/vectorcraft.md` | VectorCraft format v4 and measured control-port commands. Read only when an edit through the port isn't covered by conventions §9c. |

`references/` is inside this skill directory; `src/epcraft/` is the repository-root package (two levels up, outside the skill directory). The installed `epcraft` runs from any cwd; the preset paths in the workflow below assume you run from the repository root. A copied skill directory alone is documentation only — it carries no runnable code. Module map: conventions §12. In a `uv tool install` the bundled data/templates are package data — locate them with `epcraft.data_dir()` / `epcraft.templates_dir()`.

## Canvas CLI

`epcraft` is the public executable, shared by both skills. Flags go after their subcommand; `--port` defaults to `7797`, `--dpi` to the value remembered in `ep-meta` (300 on a new document). Bare groups (`epcraft canvas`, `epcraft lanes`, `epcraft transform`) print usage and exit `2`; `profile` and `figure` are reserved empty groups.

| Command | Use |
|---|---|
| `epcraft launch [DOC] [--port PORT] [--new]` | Attach to (or launch) VectorCraft with `--control`; open `DOC` if given. **Default**: reuse a controlled instance already listening on `7797` or any other control port (no new instance; prints `export EPCRAFT_PORT=<PORT>` when reusing a non-default port). If no controlled instance is listening — even when a normal VectorCraft window without `--control` is open — automatically starts a new controlled instance on `7797` without touching the existing window. To open a separate / isolated instance, pass a different control port (`--port <PORT>` or `EPCRAFT_PORT=<PORT>`) or `--new` (picks a free port; `--new --port <PORT>` refuses if `<PORT>` is already listening). See “VectorCraft instances: reuse or open a new one”. |
| `epcraft pipeline TARGET [--out DOC] [--mode label] [--entry STAGE]` | Run the stages from `--entry` (default `init-canvas`) to the end: `fig.vectorcraft` + `fig.png` + `fig.mw.json`. `TARGET` is the photo at `init-canvas`, the document afterwards; `pipeline` never launches VectorCraft. |
| `epcraft canvas init-canvas DOC` | Create the five empty canvases (`Crop`, `Lanes`, `Transformation`, `Figure`, `Profiles`) offline; refuses an existing document. |
| `epcraft canvas img-to-crop IMAGE --doc DOC …` | Place the photo on `Crop` in the open document tab. Give `--gel-size` on the first run. Use `crop detect` to place the editable frame. |
| `epcraft canvas crop-to-lanes DOC [--anchor-count K] [--rebuild-lane-anchors]` | Crop the gel face from the current frame, seed the shared lane separators on `02 - Lanes` and create/refresh the lane target lines and numbers. `--anchor-count K` (≥ 2, default 3) sets the source-anchor count per separator; follow with `lanes-to-transform` and the marker/sample detection commands. An unchanged crop preserves manual `Lanes` edits. |
| `epcraft canvas lanes-to-transform DOC [--target-heights-cm Y1,…,YK]` | Rectify every lane from `02 - Lanes` onto `03 - Transformation` (piecewise-quad 3×3 homographies) and refresh the top/bottom edge guides; `--target-heights-cm` replaces the heights read from the target lines. |
| `epcraft canvas transform-to-profile DOC` / `epcraft canvas transform-to-figure DOC` | Derive `05 - Profiles` from `03 - Transformation` (also writes `fig.mw.json`) / derive `04 - Figure` as rectangular clips of the rectified gel. The Figure stage runs no profile analysis and does not write the report; it keeps only lane interiors. |
| `epcraft crop probe IMAGE …` / `epcraft crop detect DOC` | Probe without writing files or launching the app / detect the gel face and place the `Crop` frame. |
| `epcraft lanes lane-position DOC [--mode auto\|manual] [--positions …] [--move IDX=DX] [--line IDX=X_TOP,X_BOTTOM] [--anchor-count K]` | Place or recompute lane separators. `auto` re-seeds from the wells; `manual` applies a whole set or per-line nudges. `--anchor-count K` resamples the existing separators to K anchors and enables/updates `ep-meta.lane_mapping` without straightening bent ones. |
| `epcraft lanes snap-anchors DOC --targets SPEC [--target-heights-cm Y1,…,YK]` | Snap only the numbered source anchors onto their target rows along the existing separator (SPEC = `2`, `2,4`, `2-4,6`); all other anchors keep their exact position. |
| `epcraft lanes add-target DOC [--y Y[,Y2…]]` | Insert new target rows without moving any existing source anchor: heights in cm via `--y`, or read from new horizontal lines drawn on `02 - Lanes` when `--y` is omitted. |
| `epcraft lanes label-targets DOC [--target-heights-cm Y1,…,YK]` | Standardise the `02 - Lanes` target lines and move their `1…K` labels to the dragged positions; never touches separators or `03 - Transformation`. |
| `epcraft lanes targets-watch DOC [--interval SEC] [--once]` | While running, highlight the same-number source anchors of the selected target line as a temporary guide; it never saves. |
| `epcraft lanes lane-label DOC [--lanes …] [--trim-lanes …] [--labels …] [--label-angle N] [--shift-labels K] [--label N=TEXT …]` | Sync lane numbers, names and `trimmed` marks; never moves a separator. |
| `epcraft transform marker-band-detect DOC [--markers …] [--preset …] [--lane N] [--top-margin CM] [--bottom-margin CM]` | Detect the ladder and rebuild the `band <MW>` lines. On a document without band lines the candidate lanes (`lanes.json` `marker_lanes`, then the marker preset's `marker_lane`) are tried in order and the first one passing the gate wins; afterwards only `ep-meta.marker_lane` is used unless `--lane N` names another lane. |
| `epcraft transform sample-band-detect DOC [--reset-peaks [N ...]] [--top-margin CM] [--bottom-margin CM]` | Rebuild the sample band ticks. `--reset-peaks` drops the hand edits of the given lanes (no numbers = every lane; flag omitted = keep them). |
| `epcraft export DOC --canvas {crop,lanes,transform,profile,figure,all} [--format png\|json] [--out PATH] [--dpi N] [--background C]` | Export a canvas as PNG (default `figure` → `<DOC stem>.png`) or, for `crop` / `lanes` / `transform`, as its JSON form. Checks run before VectorCraft is contacted; refuses to overwrite the document or an aliasing `--out`. |
| `epcraft import DOC --canvas {crop,lanes} --input PATH` | Validate the JSON all-or-nothing, apply it to the live document as one undo step and save; it never runs a downstream stage. |
| `epcraft doctor` / `epcraft selftest` | Environment check / offline smoke check for the installed package. |

Stage flags: `--port 7797` everywhere and `--dpi` (defaults to `ep-meta.dpi`, 300 on a new document);  photo detection flags (`--gel-size`, `--gel-cm`, `--gel-lanes`, `--trim-top-cm` / `--trim-bottom-cm`, `--angle` / `--no-rotate`, `--longest`, `--cue`, `--ink-thr`, `--rect`) belong to `crop detect`, `canvas img-to-crop`, `crop probe` and `pipeline`; marker and lane configuration to `canvas crop-to-lanes`, `lanes {lane-position,lane-label,snap-anchors,add-target,label-targets}` and `transform {marker-band-detect,sample-band-detect}`. Values given once are remembered in `ep-meta`, so a later stage may omit them and an explicit flag overrides and updates them. 检峰在每条剖面两端留边距（默认顶 **0.15 cm**、底 **0.05 cm**）：`--top-margin CM` / `--bottom-margin CM`（有限且 ≥ 0，`0` = 一路搜到边）属于 `pipeline`、`marker-band-detect` 和 `sample-band-detect`；显式给过的值原样记进 `ep-meta.peak_margins`（不四舍五入），后续 `transform-to-profile` 与 `export` 重算沿用同一组；不给 flag 时先沿用已存的 `ep-meta.peak_margins`，没有才回落到默认常量，且不改写这个键（其它阶段的改动照常）；`pipeline` 在连接 VectorCraft / 写入之前先校验显式值（非法 exit 2，文档不动）。 Exit `0` = success; `2` = expected user/environment error (message on stderr, no traceback).

**Lanes JSON exchange** (`export` / `import` with `--canvas lanes`) carries lane data only — not the render config (`lanes.json` / `markers.json`, §1) and not the MW report (`fig.mw.json`, §7). `epcraft export DOC --canvas lanes --format json` writes a versioned JSON snapshot of `02 - Lanes` / `03 - Transformation` (gel size, lane boundary polylines, trim, lane names, marker lane, marker bands, sample-band ticks; without `--out` it goes to stdout); `epcraft import DOC --canvas lanes --input lanes.json` validates all of it against the target document before changing anything, applies it as one undo step and saves, without running a downstream stage. Schema, validation rules and an example: conventions §13.

### VectorCraft instances: reuse or open a new one

`epcraft launch` has two default rules (spec `docs/specs/launch-multi-instance.md` §2–§3):

- **Default (`epcraft launch`)**: if a controlled VectorCraft instance is already running — listening on `7797` or on another active `--control` port — it **reuses** that control port and does **not** open a new instance (`[i] VectorCraft 控制口 <PORT> 已就绪（复用已有实例）`). Reusing a non-default port prints `export EPCRAFT_PORT=<PORT>` (and, when several control ports are listening, lists the others). If **no** controlled instance is running — including when a normal VectorCraft window without `--control` is already open — `epcraft launch` **automatically starts a new controlled instance** on `7797` without disturbing or asking to close the existing window (`… （本次启动）`).
- **Opening a separate / isolated instance**: pass a different control port (`epcraft launch --port <PORT>` or `EPCRAFT_PORT=<PORT>`) or `epcraft launch --new` (auto-picks a free port and prints `export EPCRAFT_PORT=<PORT>`; combining `--new --port <PORT>` refuses if `<PORT>` is already listening). Then reuse that port on every subsequent command in the session via `EPCRAFT_PORT=<PORT>` or `--port <PORT>`.

```bash
epcraft launch
# [i] VectorCraft 控制口 7797 已就绪（本次启动）            # no instance was running: started one
epcraft launch
# [i] VectorCraft 控制口 7797 已就绪（复用已有实例）        # reused; no new instance

epcraft launch --new                                      # only when you want a separate instance
# [i] VectorCraft 控制口 7798 已就绪（本次启动）
# [i] 其他 agent 用同一实例：export EPCRAFT_PORT=7798（或每条命令加 --port 7798）
export EPCRAFT_PORT=7798
```

Record the port printed by `epcraft launch` (`--new` prints it as `export EPCRAFT_PORT=<PORT>`) and reuse that **same** port on every subsequent `epcraft` command in the session (including multi-figure loops, edits, and hand-fix resumes) — either `export EPCRAFT_PORT=<PORT>` in the same shell, or prefix `EPCRAFT_PORT=<PORT>` / pass `--port <PORT>` across separate shell invocations. Do **not** pass `--new` again for later commands in the same session. Multiple agents on separate ports are fully parallel and never switch each other's active tab, steal UI focus, or collide with the user's own VectorCraft window; agents sharing a port serialize around the app (see below).

Concurrency safety underneath: different `.vectorcraft` files can be processed in parallel. Every writing command holds a document lock over its whole read-modify-write, so two agents on different files never block each other, while the same file queues and no update is lost. VectorCraft RPCs take a second, port-level lock, so commands sharing a port serialize only around the app (heavy detection still runs in parallel); different ports are fully parallel. Port precedence: explicit `--port` > `EPCRAFT_PORT` > `VECTORCRAFT_CONTROL_PORT` > `7797`. Locks live under `~/Library/Caches/EPCraft/locks` (override `EPCRAFT_LOCK_DIR`); the kernel releases them if a process dies, and a wait over 60 s fails with `LockTimeoutError` (`EPCRAFT_LOCK_TIMEOUT=<seconds>` raises it). Never point two VectorCraft instances at the same port.

## Staged canvas workflow

`epcraft` exposes the pipeline at two levels: `epcraft pipeline` runs the stages from `--entry` to the end, and `epcraft canvas` / `epcraft crop` / `epcraft lanes` / `epcraft transform` run one transition or one in-canvas edit at a time. When the user requests individual canvas transitions, or a resume after a hand fix, use these (reusing the `<PORT>` printed by `epcraft launch`; add `--new` only when you need a separate instance):

```bash
epcraft launch                                                     # once per session: reuses a controlled port, or starts one on 7797; pipeline never starts the app
export EPCRAFT_PORT=<PORT>                                          # only when launch printed a non-default port; or pass --port <PORT> on each command
epcraft pipeline <photo> --out fig.vectorcraft \
    --gel-size src/epcraft/data/gel_size.json --markers src/epcraft/data/markers.json \
    --preset <N> --lanes lanes.json --trim-lanes 1,15

# resume after a hand fix on the same instance, from the stage that owns what changed:
epcraft pipeline fig.vectorcraft --entry=crop-to-lanes              # Crop frame moved
epcraft pipeline fig.vectorcraft --entry=lane-label                 # lane separators dragged
```

The equivalent one-stage calls (with `EPCRAFT_PORT=<PORT>` set or `--port <PORT>`):

```bash
epcraft canvas init-canvas fig.vectorcraft
epcraft canvas img-to-crop <photo> --doc fig.vectorcraft --gel-size src/epcraft/data/gel_size.json
epcraft canvas crop-to-lanes fig.vectorcraft --anchor-count 3
epcraft lanes lane-position fig.vectorcraft --mode auto
epcraft lanes lane-label fig.vectorcraft --lanes lanes.json --trim-lanes 1,15
epcraft canvas lanes-to-transform fig.vectorcraft
epcraft transform marker-band-detect fig.vectorcraft
epcraft transform sample-band-detect fig.vectorcraft
epcraft canvas transform-to-profile fig.vectorcraft
epcraft canvas transform-to-figure fig.vectorcraft
epcraft export fig.vectorcraft --canvas figure --out fig.png --dpi 300
```

`canvas init-canvas` creates five empty canvases offline and refuses an existing path. Open the document with `epcraft launch DOC` (reuses the session's controlled port, or starts one on `7797`; `epcraft launch --new DOC` opens it in a separate instance), place the photo with `canvas img-to-crop`, and place the editable frame with `crop detect`. Adjust the frame in VectorCraft before running `crop-to-lanes` to seed the lane separators. `lanes-to-transform` rectifies them onto `03 - Transformation`; marker and sample detection then each have a separate stage on that rectified gel. `transform-to-figure` reads the rectified gel and target-row map and updates only the Figure (no profile analysis, no report), so a changed lane boundary can be checked visually straight away; `transform-to-profile` then rebuilds the Profiles canvas and writes `fig.mw.json`. `export --canvas figure` writes the PNG. A full `pipeline` run chains these stages. In `pipeline`, `--out` applies to the initial entry, and `--entry=img-to-crop` requires `--image <photo>`.

The stage names are the only `--entry` values: `init-canvas`, `img-to-crop`, `crop`, `crop-to-lanes`, `lane-position`, `lane-label`, `lanes-to-transform`, `marker-band-detect`, `sample-band-detect`, `transform-to-figure`, `transform-to-profile`, `export`. A stage that finds its work already up to date is a no-op with an `[i]` line (0 changes is success).

## Hard rules: do the work, don't audit it

Detection is a **first guess the user corrects by hand** in VectorCraft. The agent's job is to get a document open fast, not to make detection perfect. A full job (3 photos, 5 figures) is about 10 `pipeline` runs of 10–20 s each: **minutes, not tens of minutes**.

- **The commands in this file are the whole toolbox.** Never write diagnostic scripts, never import the skill's modules from ad-hoc Python to scan, sweep or shift crops, never read the package's source. Why: in one session the agent wrote 10 diagnostic scripts over 13 minutes before the first `pipeline` run; the user then said "just run everything, I'll fix the lanes myself".
- **Never look at the gel photo to guess geometry** (lanes, ladder, crop). Lane lines, band lines and the crop frame are the user's to fix on the `Lanes` / `Transformation` / `Crop` artboards.
- **Start from this file and the user's message.** Do not read `references/` up front (open one only when a checkpoint names it), do not dump `src/epcraft/data/*.json` beyond listing preset names, do not run `--help`, do not search the disk or memory for earlier outputs.
- **Run each command once.** No dry run of a stage before the real one; no re-reading the document through the control port or re-parsing `fig.mw.json` to double-check what the command already printed. The printed summary is the verification.
- **Act, then report once.** When the user's instruction is clear, do it; don't offer "A or B?" and don't confirm before and again after. Ask only at a checkpoint below that says *ask*. Why: the user's complaint was "my time all went into your useless confirmations".
- **Several photos or several figures from one photo:** write all configs, then run every `pipeline` in one shell loop; report once at the end.
- **Stop rule:** two attempts at the same problem without a new output file → stop, report what the script printed, and hand over (or ask if a checkpoint says so). Don't open a third line of investigation.

## Workflow

1. **Ask once, only for what's missing.** If the user's message already gives an item, don't ask for it. Further questions are prohibited except checkpoints or `?` printed by a stage:
   - **Marker preset** from `src/epcraft/data/markers.json`; offer the presets as options.
   - **Gel preset**: built-in name `mini-gel` (fixed 8.6 × 6.25 cm) or `custom` (free size, height set by the `Crop` frame), any preset JSON, or the user's width × height and lane count. For a photo whose gel size is unknown, offer `custom` and let the user adjust the frame on `Crop`. No preset = no run.
   - **Which lanes to trim** from the figure (`--trim-lanes`, 1-based, e.g. `1,2,14-15`; omitted = keep all). Trimmed lanes are still analysed.
   - **Which wells hold ladders** (→ `lanes.json` `marker_lanes`, in order of preference; list every ladder well, so a damaged one can be skipped).
   - **What sample is in each lane** (left to right). Never research this; ask.
2. **Check the environment**: `epcraft doctor` (or `PYTHONPATH=src python3 -m epcraft doctor` from the repo root). Missing `magick` → install ImageMagick 7 (`brew install imagemagick`). Missing VectorCraft → stop; it is required (it exports `fig.png`). Port 7797 "VectorCraft running without --control" → no need to ask the user to save or quit; `doctor` reports whether a controlled instance is already listening on another port (step 5's `epcraft launch` reuses it) or that `epcraft launch` will start a new controlled instance on 7797 alongside the existing window, leaving it untouched. `epcraft launch --new` (or a different `--port`) opens a separate instance when you want isolation.
3. **Write `lanes.json`** (`labels` left to right, strings, `""` = blank lane without a label; `marker_lanes`) from the template. Give the **ladder lane `""`** in the normal case: a lane name is only drawn when the user asks for one, and an unnamed ladder lane is never nagged for a name (`[?] 泳道 n 还没有名字` skips it) nor rendered as `?`. Use a library marker preset, or a copied `markers.json` (`labels` top to bottom, `rows: 2` for a close pair).
   - **One photo cut into several figures** ("2–7 one figure, 8–15 another"): one `pipeline` per figure with its own `--out` (`IMG_x_A.vectorcraft`, `IMG_x_B.vectorcraft`) and `--trim-lanes` = every lane *outside* that figure. Same `labels`; in `marker_lanes` put the ladder well **inside** the kept range first, then the other ladder wells as fallbacks.
4. **Skip `probe`.** Go straight to `pipeline`. Run `crop probe` (no files, no app; prints the gel face, well seed and every lane's called band y values) only once, after a run that printed a low-confidence marker or a `识别条带偏多` note, to read which lanes call how many bands. A marker count mismatch is not a refusal any more — the document is already written.
5. **Pipeline** (run from the repository root so the repo-relative preset paths resolve). **Run `epcraft launch` as-is first**: it reuses a controlled VectorCraft instance that is already listening (`7797` or another control port, printing `export EPCRAFT_PORT=<PORT>` for a non-default port) and opens **no** new instance; if none is listening — even when a normal VectorCraft window without `--control` is open — it starts one on `7797` alongside that window without disturbing it. Add `--new` or a different `--port` only when you need a separate isolated instance. Note the printed port (`<PORT>`) and pass `EPCRAFT_PORT=<PORT>` (or `--port <PORT>`) to `pipeline` and every later command in this session — do not call `--new` again:
   ```bash
   epcraft launch
   # [i] VectorCraft 控制口 <PORT> 已就绪（复用已有实例 / 本次启动）
   EPCRAFT_PORT=<PORT> epcraft pipeline <photo> --out fig.vectorcraft \
       --markers src/epcraft/data/markers.json --preset <N> --lanes lanes.json \
       --gel-size src/epcraft/data/gel_size.json [--trim-lanes 1,2] [--dpi 300] [--profiles stack|strips] \
       [--label-angle 90] [--marker-label-angle 0]
   ```
   It runs `init-canvas`, `img-to-crop`, `crop`, `crop-to-lanes`, `lane-position`, `lane-label`, `lanes-to-transform`, `marker-band-detect`, `sample-band-detect`, `transform-to-figure`, `transform-to-profile` and `export` in order (`lanes-to-transform` rectifies all lanes into `03 - Transformation` via piecewise-quad 3×3 homographies before detection and Figure clipping; `pipeline` itself never starts the app and the one-time flags above are remembered in `ep-meta`). It opens the document, exports `fig.png`, writes `fig.mw.json` and prints the MW table. It takes the ladder lane's N most prominent local minima (N from the labels, no noise threshold — see `references/photo-labeling-conventions.md` §7 "marker 道") and **hangs each MW on the k-th band in order, right where it was detected** — detection and calibration are one step; there is nothing to pair or drag afterwards. It still writes the document when the ladder lane fails the two confidence gates (a clear gap below the N-th peak, and that peak at least 1.5 gray levels) or when fewer than N bands were called: you get k band lines with the first k MWs and a **low-confidence** marker (`[!] 低置信`; `marker_confidence` in `ep-meta` — `ok`, `picked`, `need`, `gate`, plus the read-only `ratio`/`nth`/`next` gap diagnostics and `notes`; `calibration.low_confidence: true` in `fig.mw.json`, checkpoint below) — the MW values are still reported, just not vouched for. Dragging `band <MW>` lines is only an optional correction, never a required step. An existing `fig.vectorcraft` is backed up to `fig.vectorcraft.bak`.
6. **Check the dpi only**: `magick identify -format "%x %wx%h\n" fig.png` (one call for all outputs). The visual check is the user's: the document is open in VectorCraft.
7. **Hand over** `fig.png` and say the document is open in VectorCraft. Across the 5 artboards (`Crop`, `Lanes`, `Transformation`, `Figure`, `Profiles`, stacked vertically on the left with `Profiles` on the right) the user can:
   - on **Lanes**, drag the cyan **lane** lines: they are separators, so neighbouring lanes share one line (n lanes = n+1 lines, every gap between two neighbouring lines is a lane); add one line to split a lane, delete one to merge two;
   - **bend a lane boundary**: select a `lane` line with the Pen / Add Anchor Point tool and click on it to insert anchors, then drag them. A lane's analysis guides are pale cyan `edge n.k` lines, one per anchor pair (with two anchors these are the old `edge n.1` / `edge n.2` top/bottom edges). `lanes-to-transform` slices every lane along the union of left/right anchor stations into quads (preserving `[0, Y_top]` wells with no bottom sawtooth or clipping) and applies a 3×3 projective matrix per quad onto `03 - Transformation`;
   - on **Transformation**, drag, delete or rename the magenta **`band <MW>`** lines (the name is the calibration value; correcting the ladder is optional and only worth it when you disagree with a band position), or inspect the rectified `"transformed gel"` image and green sample ticks;
   - on **Lanes**, draw a short line in the `trimmed` layer inside a lane to drop that lane from the Figure (delete the mark to restore; the lane lines stay in `lanes`);
   - on **Figure**, freely change label text, font, size, colour and angle (rotate a label), and add free text in `labels`;
   - on **Crop**, move / rotate / Shift-scale the green `crop` frame over the photo to fix the gel-face crop (aspect stays the preset's; Lanes lines keep their gel-face cm).
   Then tell the agent "I edited it".
8. **Resume from the stage that owns the edit** when the user says they edited — `epcraft pipeline DOC --entry=<stage>` re-runs that stage and every stage after it on **the same session instance** (`EPCRAFT_PORT=<PORT>` / `--port <PORT>`; a plain `epcraft launch` reuses the same control port — do not pass `--new` to open another instance; several documents: one shell loop; one undo step per stage). Each stage touches only its own layers, so a stage that is already up to date reports 0 changes and the lines the user dragged are never re-seeded:
   ```bash
   epcraft pipeline fig.vectorcraft --entry=crop-to-lanes        # Crop frame moved: re-crop, reseed Lanes
   epcraft pipeline fig.vectorcraft --entry=lane-position        # lane separators were rebuilt elsewhere
   epcraft pipeline fig.vectorcraft --entry=lane-label           # separators final: redo numbers/names/trim only
   epcraft pipeline fig.vectorcraft --entry=lanes-to-transform   # separators changed: re-rectify Transformation
   epcraft pipeline fig.vectorcraft --entry=marker-band-detect   # ladder off: rebuild band <MW> lines
   epcraft pipeline fig.vectorcraft --entry=sample-band-detect   # sample ticks: back to pure detection
   ```
   `--entry=lane-label` and `--entry=lanes-to-transform` keep every separator exactly where the user left them; `--entry=crop-to-lanes` re-crops the gel face from the full-resolution photo at `ep-meta.photo` (pixels swapped in place), recomputes profiles, bands and MW, and saves. **Never start a fresh document to fix lanes or bands** — a new `init-canvas` loses the user's edits. A fresh run is only for a new photo, a different gel or marker preset.

   **When the whole ladder is off.** Band lines are placed on `03 - Transformation` and later stages only snap them within ±0.06 cm, so after the user moves the Crop frame or reshapes the lanes every line can miss its band. `epcraft transform marker-band-detect fig.vectorcraft [--lane N]` re-runs the marker detection on the **current** rectified `"transformed gel"` with the **current** lane geometry: top-N most prominent local minima of the marker lane (the same `pick_marker` gates as detection), then it rebuilds the `band <MW>` lines, printing the old vs new `y` of every band plus the gate diagnostics (`picked/need`, cliff ratio, Nth prominence). Names follow the marker preset's label sequence (the MW slots in `ep-meta.marker_labels`). `--top-margin` / `--bottom-margin` 调的就是这条剖面两端不搜峰的禁区：最低一条梯子带若几乎贴住胶面下缘、被默认的 0.05 cm 底边距切掉（`picked < need`），先 `--bottom-margin 0.02`（或 `0`）重检，别急着拖 Crop 框或改噪声门槛；显式给过的边距会随这次重检记进 `ep-meta.peak_margins`，后面的 Profiles / `fig.mw.json` / Figure 导出都沿用。`--lane N` re-detects lane N and makes it the marker lane; without it the lane in `ep-meta.marker_lane` is used. When every candidate lane fails the gates it still runs, picks the lane with the best cliff ratio, and marks the result low confidence (`ep-meta.marker_confidence`, and the MW report says so). If the detection matches the existing lines exactly nothing changes (`0 个改动`); `epcraft pipeline fig.vectorcraft --entry=transform-to-figure` then refreshes the Figure and the report.
9. **Edits the user asks the agent to make** go through the stage commands, never a hand-written control-port script. Each applies its change in one undo step:
   ```bash
   epcraft lanes lane-label fig.vectorcraft --trim-lanes 1,8-15       # which lanes stay out of the Figure (or --lanes lanes.json)
   epcraft transform marker-band-detect fig.vectorcraft --lane 2      # calibrate on another ladder lane (band lines move, y kept)
   epcraft lanes lane-label fig.vectorcraft --shift-labels 1          # every lane name one lane to the right
   epcraft lanes lane-label fig.vectorcraft --label 9=M --label 3=WT  # single names, repeatable
   ```
   Trim and names combine in one `lane-label` call (one call per document); the marker-lane change is its own `marker-band-detect` call. Lane numbers are the current lanes on `02 - Lanes`. A name set on a lane without a label creates the label at the document's lane-label angle (`--label-angle`, **90° by default** — reads bottom-to-top; `--label-angle 0` gives horizontal labels, and an explicit `0` is kept, not treated as "unset"). Marker labels (`label band <MW>`) stay horizontal at the default `--marker-label-angle 0`. Rotating a label is the only port recipe left (conventions §9c); or ask the user to do it on the Figure. After the edits, refresh the derived canvases with `epcraft pipeline fig.vectorcraft --entry=transform-to-figure` (or `--entry=lanes-to-transform` if separators moved). Labels keep their user text, font, size, colour and **angle**; only their position (the anchor) is the agent's — the Figure stage reads the angle back and re-anchors, it never rewrites it.
10. **New sample lanes come back as "?"**: a stage prints `[?] 泳道 [n] 还没有名字`. Ask the user for the names, set them with `lanes lane-label --label n=…` (step 9). The ladder (marker) lane is excluded on purpose: it stays nameless (no label, no `?`, no prompt) unless the user explicitly asks for a lane name on it — then `--label <ml>=M`.
11. **Lane-data exchange** (optional): `epcraft export DOC --canvas lanes --format json --out lanes.json` snapshots `02 - Lanes` / `03 - Transformation` — lane separator polylines (all anchors), marker bands, trim, lane names and sample-band edits — as versioned JSON (stdout without `--out`). `epcraft import DOC --canvas lanes --input lanes.json` validates the whole file against the document and applies it in one undo step, without running a downstream stage. This is **lane data**, not the render config (`lanes.json` / `markers.json`) and not `fig.mw.json`. It is meant to be readable and editable (e.g. lane `name` values, the same text as the labels); import validates and applies the edit in one step. Format, validation rules and an example: conventions §13.

## Quantification handoff

`fig.mw.json` (report v2, schema in conventions §7) is the **only** interface between the two skills. When the user asks how much protein a band holds — mass, µg, lane share, purity, standard curve — this is not labeling work: use the sibling `epcraft-quantify` skill. It runs offline from the report, writes its own sibling files and never edits `fig.vectorcraft`, `fig.png` or `fig.mw.json`. Do not run its commands from here, and do not re-run a stage merely to "prepare" a report that already exists. If quantification reports that the report is older than the document, refresh it once here (`epcraft pipeline DOC --entry=transform-to-figure`) and hand over again.

## Checkpoints

| When | Do |
|---|---|
| `gel preset required (--gel-size FILE)` | Ask for the gel preset. `--gel-cm` only overrides width/height inside a preset. |
| `[!] scale: 加样孔孔距 … 预设 lane_pitch_cm …` (>10 %) | Width scale or preset is off, or the photo is cropped (`--gel-lanes N`). Ask; don't guess. |
| `看不清孔，预设间距居中` (no visible wells) | Lanes are an even comb at the preset pitch, not anchored. Tell the user to check the lane lines on `02 - Lanes` (special cases §3). |
| `[!] 低置信` (with `marker 泳道 n 未过标准` / `picked < need`) | No candidate ladder lane cleared the confidence gates (its profile does not look like a ladder), or fewer bands were called than the labels name — the document was still written: k band lines carrying the first k MWs in order, MW table filled in, `marker_confidence` in `ep-meta`, `calibration.low_confidence: true` and the report's first note saying so. **Don't retry or investigate**: hand over and say plainly that these MW values are below the usual standard and unverified. Dragging each `band <MW>` line onto its real ladder band (and deleting bands the ladder lacks) on `03 - Transformation` is the *optional* correction; then `epcraft pipeline DOC --entry=transform-to-figure`. Check `marker_confidence.notes` for `识别条带偏多：… 疑似同一带劈成双峰，请微调` — relay it as advice, don't merge peaks yourself and don't refuse. Never sweep `--rect` / crop shifts or write scripts to hunt for a window that "fits". |
| a stage printed `标定点不足 2 条…样品分子量无法估计` | The marker lane now holds 0 or 1 `band <MW>` lines, so no MW can be interpolated. This is not a failure: the document, the Figure and the band table are still delivered, samples simply have no MW (`mw_kda: null`). The low-confidence mark in the document is left as it was — the Figure stage neither adds nor clears it, so say exactly what the report says instead of claiming a fresh warning. Report it that way; only if the user wants numbers back, tell them to draw the missing ladder `band <MW>` lines (or start a new document). Never invent calibration points or add fake bands. |
| `VectorCraft 在运行，但端口 7797 上没有控制口` (older builds) | A normal VectorCraft window is (or was) open without `--control`. Current `epcraft launch` no longer refuses: with no controlled instance listening it opens a new controlled instance on `7797` alongside the window without disturbing it or asking for a save/quit; with a controlled instance already on another port it reuses that port. Just run `epcraft launch` and pass the printed port (`EPCRAFT_PORT=<PORT>` / `--port <PORT>`) to subsequent commands (`pipeline` never starts the app itself). `epcraft launch --new` or a different `--port` opens a separate instance. |
| `img-to-crop`: `开着 fig.vectorcraft 而且有没存的改动` | The document is open with unsaved edits. Ask the user: save it (then a resumed pipeline is probably what they want) or pass another `--out`. |
| `Workbench 有 N 处要改（什么都没动）` | Nothing was changed. Relay every listed fix (fewer than 2 lane separators, a vertical line or a stray mark in `trimmed`, two separators on top of each other or crossing, a separator whose anchors are not ordered top-to-bottom, a band line not named `band <MW>`, band lines outside or across lanes, MW not decreasing downwards). Meanings: conventions §5. Note that **0/1/2 band lines are no longer an error** — the stage goes ahead, calibration is reported as-is and sample MWs come out as `null` when fewer than two points exist; the result stays low confidence. If the user deleted the lines by accident, draw the missing `band <MW>` lines back. After the user fixes them, resume with `--entry=lanes-to-transform`. |
| `Crop：`-prefixed items in the same list | The frame was distorted, stretched out of aspect, duplicated/deleted, or `photo` was touched. Relay the fix (undo the distort; scale with Shift only); conventions §5. |
| `照片 … 找不到 / 换过了` | The frame moved but the original photo is gone or changed (sha1). Ask the user to put it back at that path, or start a new document. Nothing was changed. |
| `裁切框：… 移 …` with a large move/rotate/scale, and the MW of the main bands jumps | `band` lines keep their gel-face cm, so after a big crop change they no longer sit on the ladder. Tell the user to re-run `epcraft transform marker-band-detect` or drag the `band` lines onto the ladder on `03 - Transformation` and say when; then `epcraft pipeline DOC --entry=transform-to-figure`. Don't start a new document (it drops their lane edits) unless they ask. |
| `[i] 旧文档没有 Crop 画板…` | Old document; the stage went on as before without the artboard. To adjust the crop, start a new document. (`已补上 Crop 画板` = it was added; nothing to do.) |
| Figure is spliced (non-adjacent kept lanes) | The figure legend **must** state that non-adjacent lanes were spliced from one gel; labels keep the original lane numbers. |
| Marker lane is trimmed | Calibration still uses it; no marker labels are drawn on the Figure. Tell the user. If they want marker labels on that figure and another ladder lane is kept, `epcraft transform marker-band-detect DOC --lane <kept ladder lane>`. |
| A band prints `超出 marker 范围` | Its y lies outside the ladder's span, so two-point interpolation gives it no number (never extrapolate). If a real band of interest fell outside, check the `band` lines on `03 - Transformation` — a misplaced line shrinks the calibrated span. |
| Two bands too close for separate labels (21/20 kD) | One label with `"rows": 2` (two band lines, one label). |
| User says the photo is cropped | `--gel-lanes N` (N visible lanes); otherwise the scale is wrong. |
| A removed flag (`--keep-lanes`, `--svg`, `--debug`, `--record`, old flat `export`, …) | The command names the replacement; follow it (conventions §11). `epcraft export DOC --canvas figure` is the only Figure-artboard PNG export. |
| Unsure about lane alignment, `看不清孔`, or a lane seed that looks off | Run the pipeline anyway and hand over: the user drags lane lines on `02 - Lanes`. Don't investigate. Only a cropped photo changes the command (`--gel-lanes N`). |
| The user asks for band mass, µg, a standard curve, lane share or "purity" | Stop labeling: that is `epcraft-quantify`, which reads `fig.mw.json`. Hand the existing report over (or refresh it once with `--entry=transform-to-figure` if it is stale); never run the densitometry commands from this skill. |

## Done when

- `fig.vectorcraft`, `fig.png` and `fig.mw.json` exist; `fig.png` has the intended dpi; the document is open in VectorCraft on the control port.
- The reply includes the MW table (strongest band per lane; bands outside the ladder span are reported as having no number), the configs used, the script's warnings (including a low-confidence marker and any `识别条带偏多` note), which lanes are unnamed, and anything not verified. If lanes were spliced, it states the splice.
- After every resumed or editing stage, the reply relays the printed change summary.
- If the user also asked for mass quantification, the reply says the labeling output is ready and points to `epcraft-quantify` with the `fig.mw.json` path; it does not quote masses from this skill.
