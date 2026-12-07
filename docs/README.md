# EPCraft Documentation & Long-Term Specs

- **Architecture & quick-lookup references** live in [`docs/reference/`](reference/).
- **Long-term design specs** live in [`docs/specs/`](specs/) (ordered below by pipeline / dependency order).
- **Superseded historical specs** live in [`docs/specs/archive/`](specs/archive/).
- **Task tickets and temporary implementation specs** are tracked in **beads** (`bd list`, `bd show <id>`) rather than in repository markdown files.

## Quick-Lookup Architecture References

| Reference | Scope | Role |
|---|---|---|
| [`intensity-and-jacobian-semantics.md`](reference/intensity-and-jacobian-semantics.md) | `warp` + `profiles` + `densitometry` | Why transformed pixels keep original intensity while Jacobian $J(y)$ travels inside `fig.mw.json` (`profile.area_factor`) to `densitometry measure` |

## Active Specs

| Spec | Scope | Status | Role |
|---|---|---|---|
| [`gel-prior.md`](specs/gel-prior.md) | `src/epcraft` + `skills/epcraft-label` | Implemented | Mandatory gel preset prior & three-stage frozen pipeline |
| [`vectorcraft.md`](specs/vectorcraft.md) | `src/epcraft` + `skills/epcraft-label` | Implemented | VectorCraft editing surface, `.vectorcraft` document & `sync` |
| [`canvas-pipeline.md`](specs/canvas-pipeline.md) | `src/epcraft` + `skills/epcraft-label` | Accepted | Canvas state machine, one-command-per-transition CLI and `pipeline`/`export`/`import` |
| [`crop-artboard.md`](specs/crop-artboard.md) | `src/epcraft` + `skills/epcraft-label` | Implemented | `Crop` artboard & in-place re-crop |
| [`crop-frame-rotation.md`](specs/crop-frame-rotation.md) | `src/epcraft` + `skills/epcraft-label` | Implemented | `bbox_angle` representation for rotated crop frames |
| [`curved-lane-rectification.md`](specs/curved-lane-rectification.md) | `src/epcraft` + `skills/epcraft-label` | Implemented | Anchor-polyline lane boundaries & window-layer retirement |
| [`five-canvas-quad-rectification.md`](specs/five-canvas-quad-rectification.md) | `src/epcraft` + `skills/epcraft-label` | Implemented | 5-canvas layout (`Crop`/`Lanes`/`Transformation`/`Figure`/`Profiles`) & piecewise-quad 3×3 homography |
| [`peak-detection-margins.md`](specs/peak-detection-margins.md) | `src/epcraft` + `skills/epcraft-label` | Implemented | Configurable `--top-margin` / `--bottom-margin` & `ep-meta.peak_margins` persistence |
| [`nonuniform-lane-rectification.md`](specs/nonuniform-lane-rectification.md) | `src/epcraft` + `skills/epcraft-label` | Implemented | Configurable K anchors, full-width horizontal target lines, non-uniform slice mapping & version gates |
| [`lane-position-anchor-targets.md`](specs/lane-position-anchor-targets.md) | `src/epcraft` | Implemented | `--anchor-count` in `lane-position` & syncing/pruning `02 - Lanes` target lines |
| [`fix-anchor-boundary-and-locked-move.md`](specs/fix-anchor-boundary-and-locked-move.md) | `src/epcraft` | Implemented | Boundary `1e-4` clamp tolerance, unlocking moved locked layers, and plain ordinal target labels |
| [`lanes-label-targets.md`](specs/lanes-label-targets.md) | `src/epcraft` | Implemented | Lightweight `epcraft lanes label-targets` sync for `02 - Lanes` |
| [`lanes-snap-and-add-target.md`](specs/lanes-snap-and-add-target.md) | `src/epcraft` + `skills/epcraft-label` | In Progress | `epcraft lanes snap-anchors` & `epcraft lanes add-target` (`ep-7at`) |
| [`no-marker-profile.md`](specs/no-marker-profile.md) | `src/epcraft` | Implemented | No-marker mode (`--no-marker`) for generating `05 - Profiles`, `04 - Figure`, and `<stem>.mw.json` without a MW ladder (`ep-y8u`) |
| [`densitometry.md`](specs/densitometry.md) | `src/epcraft` + `skills/epcraft-quantify` | Implemented | Offline SDS-PAGE densitometry & quantification chain |

## Archive

| Spec | Status | Notes |
|---|---|---|
| [`archive/editable-output.md`](specs/archive/editable-output.md) | Superseded (2026-10-22) | Pre-V6 scene/HTML/SVG design; replaced by [`vectorcraft.md`](specs/vectorcraft.md) |

## Naming & Persisted Contracts

The package, CLI, and skills were renamed from `ep-craft` / `ep_craft` to `epcraft` (`epcraft-label`, `epcraft-quantify`). Spec filenames, headers, and command/module references in `docs/specs/` reflect current `epcraft` conventions, while **persisted on-disk identifiers** (`kind: "ep-craft-densitometry*"`, `schema: "ep-craft-workbench-lanes"`, `ep-meta.skill: "ep-craft"`, and the `"ep-craft sync"` undo group label) are intentionally preserved for backward compatibility.
