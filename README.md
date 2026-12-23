# EPCraft

Two agent skills for **electrophoresis gel figures** (SDS-PAGE, agarose), built on [VectorCraft](https://github.com/storytold/vectorcraft): `epcraft-label` turns a phone photo of a gel into a labeled, true-size figure; `epcraft-quantify` turns the report from a gel with loaded protein standards into band areas, a standard curve and per-band masses.

> **EP** = electrophoresis, **Craft** = [VectorCraft](https://github.com/storytold/vectorcraft). EPCraft is not part of VectorCraft and is not endorsed by its authors.

## What it does

The skills are `epcraft-label` and `epcraft-quantify`. They share one distribution, one `epcraft` executable and one `fig.mw.json` v2 handoff: labeling writes the report, quantification reads it. Neither skill replaces the other, and quantification never opens VectorCraft.

Labeling runs as a **canvas state machine**: five artboards — `Crop` (`01 - Crop`: photo preview + crop frame), `Lanes` (`02 - Lanes`: cropped gel, shared lane separator polylines, lane targets), `Transformation` (`03 - Transformation`: the rectified gel, marker and sample bands), `Figure` (`04 - Figure`: the exported figure) and `Profiles` (`05 - Profiles`: derived curves) — each holding its own editable state. Each move from one canvas to the next is one command, and `pipeline` chains them from `--entry` to the end, so a hand correction resumes exactly at the stage it belongs to.

1. **Pipeline**: starting from the photo it creates the document, imports the photo into `Crop`, crops and straightens the gel face to its real physical size, seeds the `Lanes` separators from the wells, rectifies every lane onto `03 - Transformation` with piecewise-quad 3×3 homographies, and hangs the marker's MWs on the ladder bands it detects there (in order, at the detected positions), then derives `Figure` and `Profiles` and exports. If the ladder lane does not look like a ladder, the figure and MWs are still produced, marked **low confidence** (`marker_confidence` in the document, `low_confidence` in `fig.mw.json`).
2. **Edit by hand**: the `Crop` frame (move / rotate / scale) on *Crop*; lane separators, lane target lines and trim marks on *Lanes*; marker and sample band lines on *Transformation*; label text, font, size and angle on the *Figure*.
3. **Resume from the stage you touched**: `epcraft pipeline DOC --entry=<stage>` re-runs that stage and every stage after it, or the matching `epcraft canvas` / `epcraft crop` / `epcraft lanes` / `epcraft transform` command runs that one transition alone. Each stage writes only its own set of layers, so a stage run twice changes nothing and the lines you dragged are never re-seeded.

Output (three files, same stem):

| File | Content |
|---|---|
| `fig.vectorcraft` | Editable document: artboards `Figure` (exported), `Lanes` (edit geometry here), `Transformation` (rectified gel + bands), `Profiles` (curves), `Crop` (photo + crop frame) |
| `fig.png` | The Figure artboard, exported by VectorCraft at the chosen dpi |
| `fig.mw.json` | Calibration points, raw per-lane intensity profiles, called bands with MW (two-point interpolation between neighbouring marker bands) |

Built-in data: three epizyme (雅酶) pre-stained marker presets (WJ101, WJ103 in Tris-Glycine and Tris-Tricine) and a `mini-gel` size preset. See [`skills/epcraft-label/SKILL.md`](skills/epcraft-label/SKILL.md) for the full workflow, checkpoints and flags.

**Quantification is a second skill, not a mode of the first.** For SDS-PAGE gels with loaded protein standards, `epcraft-quantify` reads the `fig.mw.json` v2 report and writes five sibling files — `fig.dens.json`, `fig.curve.json`, `fig.quant.json`, `fig.bands.png`, `fig.curve.png`. The chain is offline, opt-in per gel, and leaves the three labeling outputs read-only. See [`skills/epcraft-quantify/SKILL.md`](skills/epcraft-quantify/SKILL.md) and the `densitometry` commands below.

## Commands

The public entry point is the single executable `epcraft`, shared by both skills. Commands are grouped by the VectorCraft canvas they work on: `canvas` moves state from one canvas to the next, `crop`, `lanes` and `transform` edit the state inside one canvas, and `pipeline` chains the stages. `export` / `import` move PNGs and canvas JSON in and out.

| Command | Does |
|---|---|
| `epcraft launch [DOC] [--port 7797] [--new]` | Attach to (or launch) VectorCraft with `--control`; optionally open `DOC`. By default it reuses a controlled instance already listening on `7797` or another control port (printing `export EPCRAFT_PORT=<PORT>` when reusing a non-default port) and opens no new instance; if none is listening — including when only a normal VectorCraft window without `--control` is open — it starts a new controlled instance on `7797` alongside that window without closing it. Pass a different `--port <PORT>` / `EPCRAFT_PORT=<PORT>` or `--new` (auto-picks a free port; `--new --port <PORT>` refuses if the port is already listening) to open a separate instance. |
| `epcraft pipeline TARGET [--out DOC] [--mode label] [--entry STAGE]` | Run the stages from `--entry` (default `init-canvas`) to the end: detection, canvas transitions, lane work, Profiles, Figure, PNG and MW report. `TARGET` is the photo for `init-canvas`, the document afterwards. Requires VectorCraft on the control port; it never launches the app. |
| `epcraft canvas init-canvas DOC` | Create the five empty artboards (`Crop`, `Lanes`, `Transformation`, `Figure`, `Profiles`) offline; refuses an existing document and does not start VectorCraft. |
| `epcraft canvas img-to-crop IMAGE --doc DOC ...` | Place the photo on `Crop`; takes the photo detection flags (`--gel-size` on the first run). The document must already be open in a VectorCraft tab. |
| `epcraft canvas crop-to-lanes DOC [--anchor-count K] [--rebuild-lane-anchors]` | Crop the gel face from the current `Crop` frame, put it on `02 - Lanes` and seed the shared separator polylines, lane numbers, target lines and trim marks; marker and sample detection are separate stages on `03 - Transformation`. `--anchor-count K` (≥ 2, default 3) sets the source-anchor count per separator. An unchanged crop keeps manual `Lanes` edits. |
| `epcraft canvas lanes-to-transform DOC [--target-heights-cm Y1,…,YK]` | Rectify every lane from `02 - Lanes` onto `03 - Transformation` with piecewise-quad 3×3 homographies, refreshing the top/bottom edge guides; `--target-heights-cm` replaces the target-row heights read from the `lane target` lines. |
| `epcraft canvas transform-to-profile DOC` / `epcraft canvas transform-to-figure DOC` | Derive `05 - Profiles` from `03 - Transformation` (also writes `fig.mw.json`) / derive `04 - Figure` as simple rectangular clips of the rectified gel (no profile analysis, no report). |
| `epcraft crop detect DOC` / `epcraft crop probe IMAGE ...` | Detect the gel face and place the `Crop` frame / probe the photo without writing files or launching the app. |
| `epcraft lanes lane-position DOC [--mode auto\|manual] [--positions ...] [--move IDX=DX] [--line IDX=X_TOP,X_BOTTOM] [--anchor-count K]` | Place or recompute lane separators: `auto` re-seeds from the wells, `manual` applies given coordinates or per-line nudges. `--anchor-count K` resamples the existing separators to K anchors and enables/updates `ep-meta.lane_mapping`. |
| `epcraft lanes lane-label DOC [--lanes ...] [--trim-lanes ...] [--labels ...] [--label N=TEXT] [--label-angle N] [--shift-labels K]` | Sync lane numbers, names and trimmed marks; never moves the separators. |
| `epcraft lanes snap-anchors DOC --targets SPEC [--target-heights-cm Y1,…,YK]` | Snap only the numbered source anchors (`--targets 2`, `2,4` or `2-4,6`) onto their target rows along the existing separator polyline; every other anchor stays exactly where it is. |
| `epcraft lanes add-target DOC [--y Y[,Y2…]]` | Insert new target rows without touching any existing source anchor: `--y` gives the new heights in cm (repeatable or comma-separated), or the command reads the new horizontal lines drawn on `02 - Lanes`. |
| `epcraft lanes label-targets DOC [--target-heights-cm Y1,…,YK]` | Standardise the `02 - Lanes` target lines and move their `1…K` number labels to the dragged positions; never touches the separators or `03 - Transformation`. |
| `epcraft lanes targets-watch DOC [--interval SEC] [--once]` | While it runs, highlight the same-number source anchors of the selected target line as a temporary guide; it never saves anything. |
| `epcraft transform marker-band-detect DOC [--markers ...] [--preset ...] [--lane N] [--top-margin CM] [--bottom-margin CM]` | Detect the marker ladder on `03 - Transformation`'s rectified gel and rebuild the `band <MW>` lines. On a document without band lines the candidate lanes (`lanes.json` `marker_lanes`, then the marker preset's `marker_lane`) are tried in order and the first one passing the gate wins; afterwards only `ep-meta.marker_lane` is used unless `--lane N` names another lane. |
| `epcraft transform sample-band-detect DOC [--reset-peaks [N ...]] [--top-margin CM] [--bottom-margin CM]` | Rebuild the sample band ticks on `03 - Transformation`. `--reset-peaks` drops the hand edits of the given lanes (no numbers = every lane; flag omitted = keep them). |
| `epcraft export DOC --canvas {crop,lanes,transform,profile,figure,all} [--format png\|json] [--out PATH] [--dpi N] [--background C]` | Export a canvas as PNG (default `figure` → `<DOC stem>.png`) or, for `crop` / `lanes` / `transform`, as its JSON form. |
| `epcraft import DOC --canvas {crop,lanes} --input PATH` | Validate and apply an exported canvas JSON; never runs a downstream stage. |
| `epcraft densitometry measure REPORT [--out DENS] [--mw-range LO:HI \| --y-range Y0:Y1 \| --rf-range R0:R1] ...` | Measure every band's area on the flank baseline from `fig.mw.json`; writes `fig.dens.json` next to it. With one interval flag it also records the continuous ROI integral per lane (and its diagnostic against the window's detected peaks). |
| `epcraft densitometry curve --dens DENS --std ... [--mw-range LO:HI \| --y-range Y0:Y1 \| --rf-range R0:R1] [--mode auto\|roi\|peaks\|band]` | Fit the standard curve from the standard lanes; writes `fig.curve.json`. With an interval (flag, or inherited from `dens.json`) the standard lanes integrate the interval continuously (`--mode roi`, the `auto` default) or auto-merge the detected peaks inside it (`--mode peaks`); the interval and mode are stored in `region` and inherited by `quantify`. |
| `epcraft densitometry quantify --dens DENS --curve CURVE ... [--mw-range LO:HI \| --y-range Y0:Y1 \| --rf-range R0:R1] [--mode auto\|roi\|peaks\|band]` | Map each sample band's area to mass; writes `fig.quant.json`. A `curve` written with an interval is inherited automatically; a conflicting flag/`--mode` is refused. |
| `epcraft densitometry plot --dens DENS --curve CURVE ...` | Draw both pictures in one run: the band overlay with an automatic `Standards` group built from the fitted points (a blank standard lane shows as `(blank)`), plus one tile per repeatable `--group 'Samples=1@0.5,3@0.25'`, and the standard curve (`--quant` adds the sample points, limited to the groups drawn). Writes `fig.bands.png` and `fig.curve.png`. |
| `epcraft densitometry plot-bands --dens DENS ... [--mw-range LO:HI \| --y-range Y0:Y1 \| --rf-range R0:R1] [--no-roi]` | Plot local peaks on a shared zero baseline, standalone. Single-lane panels shade the integration windows. Repeat `--group 'Standards (mg/mL)=2@0.25,3:1@0.5'` to overlay peaks with window endpoints and `coolwarm` concentration colors. When the dens carries an interval (`dens.roi`) or a flag is given the ROI is shaded with boundary rules and the signal filled; `--no-roi` forces the classic per-peak view. Writes `fig.bands.png`. |
| `epcraft densitometry plot-curve --curve CURVE ...` | Render the standard curve, residuals and (with `--quant`) the sample points, standalone; writes `fig.curve.png`. |
| `epcraft doctor` / `epcraft selftest` | Environment check / offline smoke check for the installed package. |

Band detection leaves a margin at both ends of every lane profile: **0.15 cm at the top and 0.05 cm at the bottom** by default. `--top-margin CM` / `--bottom-margin CM` (finite, `>= 0`; `0` searches right up to that edge) on `pipeline`, `transform marker-band-detect` and `transform sample-band-detect` override them. A value given explicitly is remembered verbatim in `ep-meta.peak_margins` and reused by later `transform-to-profile` / `export` recomputations; a run that gives neither reuses any stored `ep-meta.peak_margins` first, falls back to the defaults only when none is stored, and does not rewrite that key (other stage changes still happen). On `pipeline`, explicitly supplied margins are validated before VectorCraft is contacted — an invalid value exits `2` and leaves the document untouched.

All stage commands accept `--port 7797` and `--dpi` (defaults to the value remembered in `ep-meta`, 300 on a new document); photo detection flags belong to `crop detect`, `canvas img-to-crop` (and `crop probe`), marker and lane flags to `canvas crop-to-lanes`, `lanes {lane-position,lane-label,snap-anchors,add-target,label-targets}` and `transform {marker-band-detect,sample-band-detect}` (see the [label manual](skills/epcraft-label/SKILL.md)). Exit code `0` = success, `2` = expected user/environment error (message on stderr, no traceback).

`epcraft transform marker-band-detect DOC` re-detects the marker ladder directly on `03 - Transformation`'s rectified gel instead of reusing the lines placed by the earlier detection stage: it takes the top-N most prominent local minima of the marker lane (same `profiles.pick_marker` gates as detection), rebuilds every `band <MW>` line at their positions in one undo step, and prints the old vs new `y` per band plus the gate diagnostics. A later `pipeline DOC --entry=transform-to-figure` (or `transform-to-profile` / `export`) then refreshes the labels, Profiles, `fig.png` and `fig.mw.json` — the re-detect itself touches only the band lines and `ep-meta`. Use it after moving the Crop frame or editing lane geometry — the y of the whole ladder shifts with the gel, and the other stages only snap existing lines within 0.06 cm. `--lane N` re-detects lane N and makes it the new marker lane; without it the lane recorded in `ep-meta.marker_lane` is used. `--top-margin` / `--bottom-margin` move the two margins that are never searched for peaks; lower the bottom one (down to `0`) when a real band sits within 0.05 cm of the lower gel edge and is being cut off — an explicitly given pair is stored in `ep-meta.peak_margins` and reused by the Profiles and report stages. A failed gate does not abort: the bands are still rebuilt and `ep-meta.marker_confidence` marks the result as low confidence. When the detection matches the current lines exactly, nothing is written (`0 个改动`). `epcraft transform sample-band-detect DOC [--reset-peaks [N ...]]` is the matching command for sample bands: it drops the hand edits on the named lanes (none = every lane) and rebuilds their ticks from pure auto detection.

**Densitometry is the whole tool surface of `epcraft-quantify` and touches no other file.** Its six `epcraft densitometry` commands (short alias `epcraft dens`: `measure`, `curve`, `quantify`, `plot`, `plot-bands`, `plot-curve`) read the `fig.mw.json` that `pipeline` already wrote and write **sibling** JSON/PNG files next to it — `fig.dens.json`, `fig.curve.json`, `fig.quant.json`, `fig.bands.png`, `fig.curve.png`. They never launch VectorCraft, never modify `fig.vectorcraft`, and never rewrite `fig.png` or `fig.mw.json`: the three-file labeling output is exactly what it was. `plot` is the one to run: it draws the overlay and the curve together, labels the standards from the fit itself, and keeps the two pictures in step. `plot-bands` and `plot-curve` remain for standalone use and for troubleshooting one picture at a time. The chain is meant to be inspected between the steps, so each command reads the previous file and a bad window or a bent fit is caught before the next one runs. `--std` names the standard lanes (`2=20` = that lane's strongest band, `3:2=10` = the second band from the top, `4:*=5` = the lane total, `2=0` = a blank standard lane). A blank standard lane belongs in the fit only as its zero point: it has no detected band to integrate, so it inherits its window from the measured single-band standards in the same `--std` list, it is measured on its own profile, its residual is left empty (`—`), and it works with both `--fit linear` and `--fit power` (`--std "2=0,3=0.125,4=0.25"`, where `--fit power` fits 2-parameter NLS `mass = scale · area^exponent` in linear mass space and clamps negative blank noise to `0`); `--fit log-log` (log10-log10 OLS with equal relative-error weighting for wide dynamic ranges) requires positive mass and area and refuses blank lanes; mass `0` on a lane that *does* show bands is always refused. A band whose area falls outside the standard range gets no mass by default (`mass: null`, `out_of_range: true`) — below the range that means loading more or concentrating, above it loading less — and `quantify` leaves the mass blank. When you explicitly want extrapolated estimates, pass `--accept-extrapolation` to `quantify`: out-of-range areas are evaluated through the stored fit (still guarded against non-positive fitted values and negative areas under `--fit power`), `out_of_range: true` stays intact, and warnings / `[含外推]` / `· extrapolated` tags mark every affected result. With `--quant`, `plot` (or `plot-curve` alone) shows out-of-range bands as hollow red squares on the dashed model extensions (`extrapolated sample` in the legend, with `±1 SD` bars when `--accept-extrapolation` produced `mass_sd`). For oligomers, tails/smears, shoulders or any series whose detected peak count varies with load, pass one **interval** to `measure` instead of hand-picking band indices: the three mutually exclusive flags `--mw-range LO:HI` (`40:inf`), `--y-range Y0:Y1` (`:3.5`) and `--rf-range R0:R1` (`0.2:0.8`) integrate every row of the window continuously on the same flank ramp (`dens.roi`, `lanes[].roi`); `curve` / `quantify` take `--mode auto|roi|peaks|band` (default `auto` → `roi` when an interval is active, else classic `band`; `peaks` auto-merges the bands with `y_cm` inside the interval; `band` ignores the interval), inherit `curve.region` automatically and refuse a conflicting flag so standards and samples share one integration basis. `--mw-range` maps a finite MW through the report's marker calibration by piecewise log10 interpolation and never extrapolates; `lanes[].roi` and `curve.json` / `quant.json` carry the "ROI continuous AUC vs detected peaks sum" diagnostic (`roi_area`, `peaks_area`, `diff_area`, `diff_pct`), with an automatic `|diff_pct| ≥ 15 %` leak/over-count warning (positive = missed sub-threshold peaks or tail → prefer `--mode roi`; negative = a peak window or flank ramp crossed the ROI boundary) in the terminal output, `notes`, and the `--report` Markdown (`## 5. 区间连续积分 vs 检出峰之和诊断`); `plot-bands` shades the interval with boundary rules and `--no-roi` forces the classic per-peak view. See [`docs/specs/roi-quantification.md`](docs/specs/roi-quantification.md).

### Staged workflow

`epcraft` exposes the pipeline at two levels. `epcraft canvas <transition>` moves state from one canvas to the next, `epcraft crop` / `epcraft lanes` / `epcraft transform` edit the state inside one canvas, and `epcraft pipeline` runs the stages from `--entry` to the end. The one-shot run needs VectorCraft already listening on the control port (`epcraft launch` reuses a controlled instance, or starts one on `7797` when none is listening — even if an uncontrolled window is open; `pipeline` never launches the app):

```bash
epcraft launch
epcraft pipeline photo.jpg --gel-size src/epcraft/data/gel_size.json \
    --markers src/epcraft/data/markers.json --preset 1 --lanes lanes.json \
    --trim-lanes 1,15
```

That writes `fig.vectorcraft` (default = the photo's directory and stem), exports `fig.png` at `--dpi` (default 300) and writes `fig.mw.json`; a second identical run reports every stage as 0 changes. Values given once (`--gel-size`, `--markers`, `--preset`, `--lanes`, `--trim-lanes`, `--dpi`) are remembered in `ep-meta`, so later stages reuse them and an explicit flag on a later run overrides and updates them.

After a hand fix, resume from the stage that owns what you changed — every stage touches only its own layers:

```bash
# Move the green Crop frame in VectorCraft, then re-crop and reseed Lanes:
epcraft pipeline fig.vectorcraft --entry=crop-to-lanes
# Drag lane separators, then rebuild the names/trim marks without touching them:
epcraft pipeline fig.vectorcraft --entry=lane-label
```

The stage names are `init-canvas`, `img-to-crop`, `crop`, `crop-to-lanes`, `lane-position`, `lane-label`, `lanes-to-transform`, `marker-band-detect`, `sample-band-detect`, `transform-to-figure`, `transform-to-profile` and `export`; `--entry` defaults to `init-canvas`, and only `init-canvas` accepts `--out` (later entries take the document as the target, and `--entry=img-to-crop` also needs `--image <photo>`). The same stages are callable one at a time:

```bash
epcraft canvas init-canvas fig.vectorcraft
epcraft launch fig.vectorcraft
epcraft canvas img-to-crop photo.jpg --doc fig.vectorcraft \
    --gel-size src/epcraft/data/gel_size.json
epcraft crop detect fig.vectorcraft
epcraft canvas crop-to-lanes fig.vectorcraft \
    --markers src/epcraft/data/markers.json --preset 1 --anchor-count 3
epcraft lanes lane-position fig.vectorcraft --mode auto
epcraft lanes lane-label fig.vectorcraft --lanes lanes.json --trim-lanes 1,15
epcraft canvas lanes-to-transform fig.vectorcraft
epcraft transform marker-band-detect fig.vectorcraft
epcraft transform sample-band-detect fig.vectorcraft
epcraft canvas transform-to-profile fig.vectorcraft
epcraft canvas transform-to-figure fig.vectorcraft
epcraft export fig.vectorcraft --canvas figure --out fig.png --dpi 300
```

`canvas init-canvas` creates the empty `Crop`, `Lanes`, `Transformation`, `Figure` and `Profiles` canvases offline and refuses an existing document. `canvas img-to-crop` takes the same detection flags as `crop probe`, with `--gel-size` on the first run, and needs that document already open in a VectorCraft tab. `canvas crop-to-lanes` crops the gel face from the current frame, seeds the `02 - Lanes` separators and lane targets, and preserves manual `Lanes` edits when the crop, photo and geometry are unchanged. `canvas lanes-to-transform` reads that geometry, refreshes the top/bottom edge guides and writes the rectified `"transformed gel"`; marker and sample detection then work on that rectified image. `canvas transform-to-figure` clips the kept lanes straight out of `"transformed gel"` (no profile analysis, no MW report), while `canvas transform-to-profile` samples the rectified gel, attaches the per-row Jacobian area factor and writes `05 - Profiles` plus `fig.mw.json`. `export --canvas figure` uses the Figure selection and output protection that `--canvas all`, `--canvas crop|lanes|transform|profile` and `import --canvas crop|lanes` share (see the [five-canvas spec](docs/specs/five-canvas-quad-rectification.md) §3).

## Install

Both skills require Python 3.9+. **Labeling** also needs [ImageMagick 7](https://imagemagick.org) (`brew install imagemagick`) and [VectorCraft](https://github.com/storytold/vectorcraft) 0.25.1 or 0.14.x. On 0.25.1, `epcraft launch` manages the control token. To attach to an independently started instance, configure the same `VECTORCRAFT_CONTROL_TOKEN_FILE` or `VECTORCRAFT_CONTROL_TOKEN` for VectorCraft and EPCraft. **Quantification** uses the standard library for `measure`, `curve` and `quantify`. Its two PNG commands use headless Matplotlib, installed through the optional `[plot]` extra.

Clone the repository and symlink **both** skills into your agent's skills directory — they share one CLI, so install once and pick the skill per task:

```bash
git clone git@github.com:flmaximwang/EPCraft.git
ln -s "$PWD/EPCraft/skills/epcraft-label" ~/.claude/skills/epcraft-label
ln -s "$PWD/EPCraft/skills/epcraft-quantify" ~/.claude/skills/epcraft-quantify
```

The skill directories hold documentation only. The CLI lives in the repository-root package `src/epcraft/` and is always run from an installed tool or through the repo's `src/`.

Install the CLI as a [uv tool](https://docs.astral.sh/uv/) from a checkout that contains both skills, such as `main` after the split or a later release tag. Install from the checkout root because the package is not on PyPI.

```bash
uv tool install /path/to/EPCraft   # the checkout root, at that revision
epcraft doctor
```

For densitometry PNGs, install the extra from the same checkout. Use `--force` to add it to an existing uv tool installation.

```bash
uv tool install --force '/path/to/EPCraft[plot]'
```

**Upgrading from the combined skill.** The old install used one `ep-craft` skill and one `ep-craft` tool; neither is updated in place. If you installed it, remove the old tool and old skill link, then install the new build and symlink both skills as above:

```bash
uv tool uninstall ep-craft        # if the old tool is still installed
rm ~/.claude/skills/ep-craft      # the old skill symlink (or directory)
uv tool install /path/to/EPCraft
ln -s "$PWD/EPCraft/skills/epcraft-label" ~/.claude/skills/epcraft-label
ln -s "$PWD/EPCraft/skills/epcraft-quantify" ~/.claude/skills/epcraft-quantify
```

For development, install the checkout editable so edits under `src/epcraft/` take effect without reinstalling:

```bash
uv tool install -e /path/to/EPCraft
```

To run without installing, use the package from the repo root:

```bash
PYTHONPATH=src python3 -m epcraft doctor
```

`uv tool install` puts one executable on your PATH (usually `~/.local/bin`; run `uv tool update-shell` if it is missing). The base package uses the standard library. `epcraft doctor` reports whether Matplotlib is available. `epcraft selftest` checks the bundled gel preset, document template and a densitometry calculation offline. Runtime modules live in the `epcraft` package; presets and templates ship as package data, so locate them with `$(uv tool dir)/epcraft/bin/python -c "import epcraft; print(epcraft.data_dir())"` (a checkout's `src/epcraft/data/` remains the simplest source). Remove the tool with `uv tool uninstall epcraft`.

## Running the regression suite

From the repository root, run `PYTHONPATH=src python3 -m tests` with ImageMagick on `PATH`. Use a Python environment with `epcraft[plot]` installed to include the headless Matplotlib checks. The suite prints an explicit skip for those checks in a base environment.

## Repository layout

| Path | Content |
|---|---|
| [`skills/epcraft-label/`](skills/epcraft-label/) | Labeling skill: `SKILL.md`, `references/` (conventions, pitfalls, VectorCraft) — no runnable scripts |
| [`skills/epcraft-quantify/`](skills/epcraft-quantify/) | Quantification skill: `SKILL.md`, `references/densitometry.md` — consumes the labeling report |
| `src/epcraft/` | Installable package shared by both skills, with runtime modules, bundled `data/` and `templates/` |
| [`tests/`](tests/) | Repository regression suites and fixtures |
| [`pyproject.toml`](pyproject.toml) | Packaging: console script `epcraft`, package data, setuptools build |
| [`docs/README.md`](docs/README.md) | Documentation index: architecture references, the active spec map in pipeline order, and the naming/persisted-contract notes |
| [`docs/specs/`](docs/specs/) | Long-term design specs (five-canvas pipeline, quad rectification, lane mapping, densitometry, etc.) |
| [`docs/reference/intensity-and-jacobian-semantics.md`](docs/reference/intensity-and-jacobian-semantics.md) | Why transformed pixels keep original intensity while the per-row Jacobian travels in `profile.area_factor` to quantitative densitometry |

## Acknowledgements and citing

EPCraft would not exist without **VectorCraft**. It provides the document format, the editing GUI, the rendering and the control port that this skill drives.

- **VectorCraft**, the VectorCraft authors, <https://github.com/storytold/vectorcraft>. Dual-licensed MIT OR Apache-2.0. EPCraft does not bundle VectorCraft; it launches the installed app and talks to it through its `--control` TCP port. The port protocol is documented upstream in [`docs/control-protocol.md`](https://github.com/storytold/vectorcraft/blob/main/docs/control-protocol.md), and the file format and commands this skill relies on are summarized in [`references/vectorcraft.md`](skills/epcraft-label/references/vectorcraft.md).

If you use EPCraft for a figure in a publication, please state that the figure was prepared with VectorCraft, and cite EPCraft:

```bibtex
@software{epcraft,
  author  = {Wang, Fanlin},
  title   = {EPCraft: electrophoresis gel figure labeling on VectorCraft},
  year    = {2026},
  url     = {https://github.com/flmaximwang/EPCraft}
}
```

### Other things used or read

| Project | License | How it is used |
|---|---|---|
| [ImageMagick](https://github.com/ImageMagick/ImageMagick) | ImageMagick License (Apache-2.0 compatible) | **Runtime dependency**: all pixel work (rotate, crop, scale, read). Not bundled. |
| [GelGenie](https://github.com/mattaq31/GelGenie) (Aquilina et al., *Nat Commun* **16**, 4087, 2025) | Apache-2.0 | **Read only**: confirmed that gel AI models segment *bands*, while lanes are derived by rules. Hence EPCraft uses a rule chain instead of a model. No code copied. |
| [weenke/gel-analysis](https://github.com/weenke/gel-analysis) | MIT | **Read only**: lane grouping and smiling correction, and its known pitfalls. No code copied. |
| epizyme (雅酶) WJ101 / WJ103 marker band tables | Vendor product page and manual | **Data**: copied into the built-in presets; source and retrieval date are in each preset's `_source` field. |

## License

[MIT](LICENSE) © 2026 flmaximwang.
