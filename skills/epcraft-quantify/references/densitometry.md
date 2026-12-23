# Band densitometry: report to mass

This reference is the contract of the offline densitometry chain — the commands, the files, the JSON keys and the refusals. It is the quantification half that used to be §14 of the labeling conventions; the labeling half lives in the sibling `epcraft-label` skill.

**SDS-PAGE only.** The chain assumes the standard lanes hold **protein standards of known mass**: every mass value comes from `--std`, and the areas are integrations of raw gray on the same gel. An agarose gel can still be sized (MW), but it has no such loaded standards, so there is nothing to calibrate mass against — label it with `epcraft-label`, do not quantify it.

The whole chain `measure → curve → quantify` reads files only and never touches VectorCraft: the input is the `fig.mw.json` that `epcraft-label`'s `render` / `sync` already wrote (report v2, §1), and the outputs are sibling files with the same stem — `fig.vectorcraft`, `fig.png` and `fig.mw.json` are not changed by a single byte.

```
fig.mw.json ──measure──► fig.dens.json ──curve──► fig.curve.json ──quantify──► fig.quant.json
                              │                        │
                              └──► fig.bands.png       └──► fig.curve.png (sample points added with --quant)
```

Every step reads the previous step's file, so the chain can be inspected one step at a time and stopped wherever something looks wrong. Commands (short alias `epcraft dens`):

```bash
epcraft densitometry measure fig.mw.json [--mw-range 40:inf | --y-range :3.5 | --rf-range 0.2:0.8]   # areas on the flank baseline (+ ROI)
epcraft densitometry curve --dens fig.dens.json --std "2=20,3=10,4=5" [--mw-range 40:inf | --y-range … | --rf-range …] [--mode auto|roi|peaks|band]
epcraft densitometry plot --dens fig.dens.json --curve fig.curve.json   # both PNGs at once
epcraft densitometry quantify --dens fig.dens.json --curve fig.curve.json --sample "SampleA=12,13,14" [--sample-fit linear|power|log-log] [--sample-band 14,19] [--drop-sample 13] [--load-cv 3] [--accept-extrapolation] [--report [PATH]] [--mw-range 40:inf | --y-range … | --rf-range …] [--mode auto|roi|peaks|band]
epcraft densitometry plot-bands --dens fig.dens.json [--cols 3] [--width 2400] [--mw-range 40:inf | --y-range … | --rf-range …] [--no-roi]
epcraft densitometry plot-curve --curve fig.curve.json [--quant fig.quant.json]
epcraft densitometry plot-quant --quant fig.quant.json [--out fig.quant.png] [--width 1020] [--cols 2]
```

Every command accepts `--out`; without one the output path follows the chain suffix: `fig.mw.json` → `fig.dens.json` → `fig.curve.json` → `fig.quant.json`, and the plots are `fig.bands.png` / `fig.curve.png`. An `--out` that names a directory, sits in a directory that does not exist, or points at an input this command reads is refused with an error and a non-zero exit (directories are never created, inputs are never overwritten).

The three interval flags `--mw-range LO:HI` / `--y-range Y0:Y1` / `--rf-range R0:R1` are **mutually exclusive** (exactly one per run) and are accepted by `measure`, `curve`, `quantify` and `plot-bands`; `--mode auto|roi|peaks|band` is on `curve` / `quantify`, `--no-roi` on `plot-bands`. The interval grammar, `y_of_mw`, the continuous ROI integral and the ROI-vs-peaks diagnostics are the "Continuous ROI integration" subsection in §5 and §8 of the JSON keys; the design record is `docs/specs/roi-quantification.md` (`ep-3jv`).

## 1. Input: `fig.mw.json` v2

This is the only interface to `epcraft-label`; the chain never re-renders, re-crops or re-calibrates. `measure` validates the report before using it:

- `version` must be `2`;
- `lanes` must be a non-empty list, each lane carrying a `profile` with `y_cm`, `gray` and `baseline` arrays of the same non-zero length, with `y_cm` strictly increasing;
- `gel` and `window` must be objects.

The keys the chain reads:

| Key | Used for |
|---|---|
| `gel.width_cm` / `height_cm` / `px_per_cm` | copied into `dens.json` for traceability, and the cm units of the window walk |
| `window.top_cm` / `bottom_cm` | the gel-face integration window |
| `calibration.marker_lane` | copied into `dens.json`; the marker lane is skipped by `measure` |
| `lanes[].lane` / `label` / `marker` / `trimmed` | lane selection (`marker` decides the skip — never the label), traceability |
| `lanes[].profile.y_cm` / `gray` / `baseline` | the raw profile: `baseline` is the report's top-hat (half-window 0.30 cm) baseline — kept as `profile.baseline_global` in `dens.json`, used only to seed the flank window and as the fewer-than-2-rows flank fallback; `ink` is not stored in `dens.json`, recompute it for plots |
| `lanes[].bands[]` | `y_cm` anchors each integration window; `mw_kda` is copied into the outputs for reading, never used in a mass calculation |
| `notes` | not read by the chain |

A `.vectorcraft` argument resolves to its sibling `<stem>.mw.json`. If that report is **older than the document**, `measure` refuses with `先 sync` — the document is the truth and `sync` rewrites the report; do not hand-edit either file.

## 2. One baseline: flank

`measure` computes **one** area for every band, on the **flank** baseline: rows immediately **either side** of the band, `--flank-cm 0.15` cm per side by default, median per side, with the two side points joined by a straight **ramp** (not a constant). Each end is clamped inside the midpoint to the neighbouring band; when a side has fewer than 2 usable rows, that side takes the report's top-hat baseline value at the window edge and the band is tagged `flank_fallback_left` / `flank_fallback_right`.

The report's top-hat `baseline` (half-window 0.30 cm) is still read, but only as the **seed**: the window is walked on that top-hat ink first, the flank ramp's two ends are taken **outside** the edges of that seed window, and only then is the window walked again on the flank ramp (§3). A seed window that creeps into a neighbouring band or stops halfway across its own band therefore shifts where the flank rows are taken — which is why the integration window in `fig.bands.png` is worth a look.

`global` used to be a second, fully integrated baseline. It was removed (`ep-30o`) because a dense band is exactly what the top-hat dips under, so its area under-reports the dense end of a titration — where standard lanes usually sit. `area_global` / `window_global` / `peak_ink_global` no longer appear in `dens.json`, and `curve` / `quantify` / `plot-bands` accept `baseline="flank"` only: `global` and `both` raise.

**Reading `fig.bands.png`** (§4): check where the corrected signal returns to zero and where the integration window ends. Look for a window that reaches a neighbouring peak or stops while the band signal is still elevated.

## 3. Windows, units, flags

**The window rule is walked once per band, on the flank baseline:**

1. start at the band's `y_cm` and walk outward on `smooth(ink, 0.03 cm)` until the smoothed ink drops below `--min-ink` (default 0.5 gray levels);
2. the walk never crosses the **midpoint to the neighbouring band** (valley-to-valley), so two adjacent bands do not count each other twice;
3. the walk also stops at the first/last row of the profile (`clamped_top` / `clamped_bottom`), and at the neighbour midpoint it records `clamped_mid_up` / `clamped_mid_down`;
4. when the band is invisible (smoothed ink at the start row is already ≤ `--min-ink`) nothing is walked: a fixed window of `max(width_cm, 2·dy)` is opened and `invisible` is recorded.

The area is the **trapezoid integral** of ink over the window, with no half-cell edge approximation. The unit is `gray·cm`: `ink = baseline − gray`, `gray` runs 0–255 with darker = lower, so the area is "how much darker than the baseline, × how long". **It is a gray integration, not optical density** — there is no illumination reference, this tool does no OD, exposure or gamma conversion, so the premise that area is proportional to stain load is not corrected for; the standard curve and its residuals are what expose the deviation (§5).

`clipped` and `flat_top` are **observations, not diagnoses**: the former means some row in the flank window has `gray ≤ 8` (near black), the latter that at least 3 rows sit within 1 gray level of the window minimum (a flat top). They say only what the pixel values in those rows are; whether the cause is too much load, overexposure or the image itself is something the standard curve cannot tell — check the photo before writing a conclusion. Likewise `peak_ink_flank` is the maximum flank ink inside the window and is not `prominence`.

`measure` skips marker lanes and trimmed lanes by default (the ladder is not a sample, and trimmed lanes were deliberately left out of the Figure); `--lanes 2-15` replaces the whole selection and `--include-marker` / `--include-trimmed` extend the default one. Which lanes were actually measured is written into the text of `params.lanes` — `all lanes`, `all sample lanes, trimmed and marker excluded`, or a run list such as `lanes 1-5` / `lanes 5` / `lanes 2-4,9` — so the JSON says so itself.

**Known limits of the specified algorithm.** These numbers are measured on synthetic profiles and are the reason `fig.bands.png` has to be read before any mass is quoted:

- one Gaussian band (σ = 0.06 cm, amplitude 30) — the flank area lands about 3 % under the analytic area (with the removed global baseline it was about 42 % under, because the top-hat dips underneath a band of that width);
- two Gaussian bands 0.06 cm apart (both σ = 0.06 cm) — the midpoint split truncates each window, and each band keeps about two thirds of its analytic area (`clamped_mid_down` / `clamped_mid_up`).

Both are limits of the algorithm as specified, not bugs to work around: a window that is too tight loses area, and a dipping background takes more of it than a flank ramp does. In `fig.bands.png`, check how far the shaded window extends beyond each peak, whether it stops at a neighbouring band’s midpoint, and where the corrected signal crosses zero.

## 4. Reading `fig.bands.png` / `fig.curve.png`

`plot` is the command to use: it renders the band overlay and the curve of one document in a single run, groups the standards from the fit itself (a blank standard lane reads `2 (blank)`) and adds one tile per `--group`. `plot-bands` and `plot-curve` render one of the two pictures on its own, which is what to reach for when only one is wanted or when troubleshooting. All three write headless Matplotlib PNGs. Install `epcraft[plot]` for these commands. Figure text is English. A lane name with non-ASCII characters appears as `Lane N`, and the CLI identifies the affected lane in a warning.

`plot-bands` plots the local trace around each peak against the true migration distance in cm. The vertical axis is the flank baseline minus the measured gray profile. The zero line is common to every trace in a panel, so offsets and slopes in the original baselines do not shift the overlays. Signal amplitudes stay in their original gray units. Single-lane panels shade the signed signal inside each stored window. Group overlays show the peak and window endpoints in the trace color. The table reports each stored area in gray·cm. Every tile holds a single orange `Flank` panel (there is no `Global` panel and no `--baseline` flag any more). Each panel marks its own integration endpoints.

By default, the figure groups peaks by lane and includes all bands in the selected lanes. `plot` already draws a `Standards` group named and coloured from the fit (one member per fitted point, `2 (blank)` for a blank standard lane), so its `--group` flags are for the sample series; `plot-bands` has no curve to read, so there the standards group is yours to name.

```bash
epcraft dens plot --dens fig.dens.json --curve fig.curve.json \
    --group 'Sample A (relative)=5:1@1,6:2@0.5,7:1@0.25'

epcraft dens plot-bands --dens fig.dens.json \
    --group 'Standards (mg/mL)=2@0.25,3@0.5,4@1' \
    --group 'Sample A (relative)=5:1@1,6:2@0.5,7:1@0.25'
```

Use `lane[:band][@concentration]` for each entry, with band indices counted from the gel top. Supply a concentration for every member of a group to map values linearly through `coolwarm`, from blue at the lowest concentration to red at the highest. Use the same units within a group and include them in its name. For a dilution series with an unknown starting concentration, enter relative concentrations as the reciprocal of each dilution factor. Groups with no concentration values use member order for color instead. An entry without a band index picks the largest `area_flank`. To check exactly the bands from a standard curve, pass their explicit indices: a `--std` entry without an index uses the report's `strongest` flag. Include a dilution factor in the lane name to show it in the legend. The plot keeps the measured amplitude for every dilution. Use `--lanes` when selecting ungrouped panels. Inspect window boundaries and the flank area and flags such as `clipped` or `flat top` before fitting a curve.

`plot-curve` puts measured area on the x axis and standard mass on the y axis. The legend shows the marker styles present in the plot. Filled blue circles mark standards used in the fit and muted-blue crosses mark dropped standards. The fit is solid across the measured standard range, with dashed extensions for context. The residual panel shows each fitted standard’s relative residual and the ±10 % guides. With `--quant`, sample squares are labelled by lane and, where needed, band index (dropped samples appear as muted-green crosses). Quantified sample squares carry capped vertical `±1 SD fit` bars from `mass_sd` (including out-of-range samples quantified via `--accept-extrapolation`). Out-of-range samples always appear as hollow purple squares on the dashed extensions at their measured areas and model-predicted ordinates, with legend `extrapolated sample`. The main and residual panels share an area axis spanning all standard points (including dropped points) and samples, with 10% of the combined span added on each side. By default, `quantify` records `mass: null` for out-of-range bands (no error bar); only when `--accept-extrapolation` is passed does `quantify` populate `mass`/`mass_sd` while keeping `out_of_range: true`. Similarly, `plot-quant` renders dropped members as muted-green crosses, active extrapolated members as hollow purple squares (`extrapolated sample` in the legend) and appends `· extrapolated` to the panel footer when `est.extrapolated` is `true`. Check the residuals and consult `curve.json` for precise coefficients, standard values, and fit notes.

**Replicate bars.** A standard point that was measured more than once (`n > 1`) carries a bar drawn **along the area axis**, through the point, with small caps at both ends. Its half-length is the point's `sd` — the spread of the replicate **areas** in `gray·cm` (§5), the same number `curve.json` stores — so the bar is read on the x axis (gray*cm) and never on the mass axis: it says how far apart the replicate measurements landed, not ±mass. A point with a single measurement (`n = 1`, `sd` `null`) gets no bar. The plot is the quick check that replicates exist and roughly how tight they are; for the exact numbers read `sd` / `cv_pct` in `curve.json` (§5).

## 5. Three fits, standard-lane grammar, replicates and drops

Standard lanes are given on the command line only (`--std`), never in a config file: `2=20,3=10,4=5` is `lane=mass`. Without an index the lane's **strongest band** (`strongest`) is used, `3:2=10` is the second band from the top (1-based), `3:2+3=10` sums bands 2 and 3 (also supported in `--sample` and `--group`, normalized to canonical `"2+3"`), and `4:*=5` is the whole lane's total area. The mass unit is `--unit` (default `ug`); it is written to `curve.json`'s `unit` and does not change any number. The lanes named in `--std` must exist in the dens and must not be marker lanes; a lane given twice, a band index out of range, duplicate/empty band indices in a `+` sum, and a negative or non-finite mass each produce a one-line error and exit 2.

When adjacent bands in a lane overlap (smoothed valley ink stays `> min_ink`), `measure` automatically groups them into a peak cluster sharing one outer-flank linear baseline and splits at the actual valley (`--split valley`, default; recorded in `band.cluster` and `cluster_baseline`/`split_valley_*` notes). Passing `--split gaussian` runs pure-stdlib Levenberg–Marquardt multi-Gaussian deconvolution over each cluster's outer-flank trace (recording `band.deconv` and `deconv_gaussian`, or falling back safely to valley drop with `deconv_fallback` when `r² < 0.80`).

The three fits (`--fit`):

| `--fit` | Model | Parameters | Notes |
|---|---|---|---|
| `linear` (default) | a least-squares straight line between area and mass | `slope` / `intercept` / `r2` / `n` / `space: "linear"`, plus the statistics `slope_sd` / `intercept_sd` / `cov_slope_intercept` / `residual_sd` / `sxx` / `mean_x` | the usual choice; a bent calibration shows up in the residuals |
| `power` | 2-parameter nonlinear least squares `mass = scale · area^exponent` in linear mass space | `exponent` / `scale` / `r2` / `n` / `space: "nls"`, plus `exponent_sd` / `scale_sd` / `cov_scale_exponent` / `residual_sd` | `r2` and `residual_sd` are in linear mass space (directly comparable to `linear`); supports `mass == 0` blank standards (requires ≥ 2 distinct positive-mass standards with `area > 0`) |
| `log-log` | ordinary least squares on log10 of both area and mass (`mass = scale · area^exponent`) | `exponent` / `scale` / `r2` / `n` / `space: "log10"`, plus `exponent_sd` / `scale_sd` / `residual_sd` / `sxx` / `mean_x` | equal relative-error weighting (prevents high-concentration points from suppressing low-concentration accuracy over wide dynamic ranges); `r2` is in log space; requires every area and mass > 0 (refuses blank standards) |

Parameters `slope`/`intercept`/`scale`/`exponent`/`r2` are stored to 4 decimals. For `linear`, the statistics are ordinary least squares on the same points the fit used (`residual_sd = s = sqrt(SSres / (n − 2))`, `slope_sd = s / sqrt(sxx)`, `intercept_sd = s · sqrt(1/n + mean_x²/sxx)`, `cov_slope_intercept = −s² · mean_x / sxx`, `sxx = Σ(x − x̄)²`, `mean_x = x̄`, stored to 4 decimals). For `power` (`space: "nls"`), the statistics come from the Gauss-Newton covariance `Σ = s² (J^T J)^-1` in physical `(scale, exponent)` coordinates (`residual_sd`, `scale_sd`, `exponent_sd`, `cov_scale_exponent`, stored to 6 significant figures so the covariance matrix stays positive semi-definite at any concentration scale). Legacy `curve.json` files with `space: "log10"` (`sxx` / `mean_x`) remain readable by `quantify`.

The statistics exist only when the fit has residual degrees of freedom. With `n <= 2` (two standard points, or two `used` points after replicates collapse) every one of them is `null` and the curve still succeeds — a two-point line is still a line, it just has nothing left over to estimate its own scatter from. Nothing here is ever stored as `NaN` or as a negative SD, and a value that is `null` means "not measurable from this calibration", never "zero".

The curve reads **area → mass**: linear `mass = intercept + slope · area`, power `mass = scale · area^exponent`. That is the direction `format_curve` prints, the direction `fit_params` is defined in, and the direction `quantify` evaluates (§8); `points[].volume` is the area and `points[].mass` the mass throughout. `quantify` converts areas to masses with the **stored** parameters and never refits, so recomputing the same equation by hand reproduces what is in `quant.json`.

With an interval active (a flag on the command, or `dens.roi` inherited) the standard lanes can instead integrate a **continuous ROI** (`--mode roi`) or auto-merge the peaks inside it (`--mode peaks`); `--std` accepts `lane:roi=mass` / `lane:peaks=mass` for one lane. that subsection specifies the interval grammar, the modes, the window mapping and the diagnostics; the JSON shape is in §8.

### Continuous ROI integration (`--mw-range` / `--y-range` / `--rf-range`, `--mode`)

The interval grammar is the same in `measure`, `curve`, `quantify` and `plot-bands`. One flag per run; the three flags are a mutually exclusive group. Every user error is a single-line Chinese `RuntimeError` (exit 2).

| Flag | Unit | Grammar | Examples |
|---|---|---|---|
| `--mw-range LO:HI` | kDa | `LO ≥ 0` finite (or empty), `HI` positive finite or `inf` (case-insensitive); both open is refused | `40:inf` (≥ 40 kDa), `20:80`, `:40`, `0:40` |
| `--y-range Y0:Y1` | cm from gel-face top | `0 ≤ Y0 < Y1`; empty / `0` on the left = gel-face top, empty / `inf` on the right = gel bottom | `:3.5`, `0.5:inf`, `1.2:3.4` |
| `--rf-range R0:R1` | relative mobility | `0 ≤ R0 < R1 ≤ 1`, both finite | `0.2:0.8` |

- **Open bounds are allowed at one end only** (`40:inf`, `:3.5`). Both ends open (`0:inf`, `:`, `:inf`, `-inf:inf`) is refused: a whole-lane total is `:*`, not an interval. A colon count other than one, `NaN`, a negative bound, `HI ≤ LO`, `R1 > 1`, `R0 < 0`, or letters other than `inf` are refused. For `--mw-range`, `LO` empty or `0` means "no lower bound" (bottom of the profile), `HI` empty or `inf` means "no upper bound" (top); at least one bound must be finite and `LO < HI` when both are finite.
- **`--mw-range` inverts the marker calibration**: the report's `calibration.points` (`[[y_cm, mw_kda], ...]`, sorted by `y_cm` ascending, MW descending) are copied into `dens.json` as `source.calibration` (the `method` / `marker_lane` / `points` object; absent when the report has no points). A finite MW bound `mw` is mapped to `y` by **piecewise linear interpolation of `log10(MW)` against `y_cm`** — the exact inverse of `gel/mw.py::_log_at`: `t = (log10(mw) − log10(m0)) / (log10(m1) − log10(m0)); y = y0 + t·(y1 − y0)` on the bracketing marker pair. A calibration point's own MW returns that point's `y`. **No extrapolation:** a finite bound outside `[min_mw, max_mw]` of the points is refused (`--mw-range 的上界 200 超出 marker 标定范围 10–250 kDa（不外推）；要含顶端写 40:inf`), and fewer than 2 calibration points (including no-marker reports) refuses `--mw-range` altogether (`没有 marker 标定（calibration.points < 2），--mw-range 无法换算；请用 --y-range 或 --rf-range`). High MW is at small `y` (gel top), so `40:inf` → `[y[0], y(40)]`.
- **`--y-range`** maps finite bounds into `[y[0], y[-1]]`; bounds slightly beyond the profile clamp to it, but a window with no non-empty overlap (`Y0 ≥ y[-1]` or `Y1 ≤ y[0]`) or `Y0 == Y1` is refused with the profile row range in the message.
- **`--rf-range`** maps `y = top_cm + rf·(bottom_cm − top_cm)` using `source.window.top_cm` / `bottom_cm` of the dens; when that object is missing or not numeric it falls back to the profile span `[y[0], y[-1]]` (equivalent to Rf 0…1 over the profile).
- **What is stored**: the parsed interval is a JSON-safe dict `{"kind": "mw"|"y"|"rf", "spec": "40:inf", "lo": 40.0, "hi": null, "label": "MW >=40 kDa"}` (open bounds are `null`, never `Infinity`; the normalised user text lives in `spec`; labels are ASCII: `MW 20-80 kDa`, `MW >=40 kDa`, `MW <=40 kDa`, `3.0-4.5 cm`, `<=3.5 cm`, `>=0.5 cm`, `Rf 0.20-0.80`). `measure` stores it at `dens.roi` (+ `window_cm: [y0, y1]`); `curve` / `quantify` store a `region` copy when the effective mode is `roi` / `peaks`.
- **Continuous integral** (`measure_roi_lane`): on the same flank ramp as the discrete bands, the interval `[y0, y1]` (clamped to the lane's own profile) has flank rows `[max(y[0], y0 − fw·dy), y0)` and `(y1, min(y[-1], y1 + fw·dy)]`; the two medians are joined by a straight ramp and `area_flank = ∫ (ramp(y) − gray) dy` by trapezoid over `[y0, y1]` in `gray·cm`. Same saturation flags as `bands` (`clipped`: any row `gray ≤ 8`; `flat_top`: ≥ 3 rows within 1 gray of the minimum). A side with fewer than 2 rows falls back to the report's top-hat `baseline_global` (`source: "global"`, note `… flank 不足 2 行，取报告 top-hat 基线`). A warped lane's `area_factor` (per-row Jacobian, kept in `profile.area_factor` only for warped lanes) multiplies the ink so the integral stays conservative. A window with fewer than 2 profile rows gives `area_flank: 0.0` with a note (never an error).
- **Diagnostics** (`roi`: `bands_in_roi`, `peaks_band`, `peaks_area`, `diff_area`, `diff_pct`): `bands_in_roi` = 1-based `index` of every detected band whose `y_cm` is inside `[y0, y1]` (including a band with `mw_kda: null` — e.g. a top-of-lane oligomer inside `40:inf`); `peaks_band = "1+2+3"` or `null`; `peaks_area = Σ area_flank` of those bands; `diff_area = area_flank − peaks_area`; `diff_pct = diff_area / area_flank × 100` (`null` when `|area_flank| ≤ FUZZ`). When `|diff_pct| ≥ 15 %` (`ROI_DIFF_WARN_PCT`) and `area_flank > 0` a Chinese note is added: positive → `ROI 面积比窗内检出峰之和多 …：窗内有低于 min_ink 的弱带、拖尾或检出漏掉的肩峰，峰和偏低`; negative → `峰和比 ROI 面积多 …：窗内检出峰的积分窗口或 flank 基线跨出 ROI，窗内外带可能被多算，请核对 --mw-range/--y-range 边界`.
- **`measure` output**: with any interval flag, `dens.roi` and per-lane `lanes[].roi` are written; lines read `[i] ROI: MW >=40 kDa（y 0.15–2.85 cm）` and `泳道 9 S1：ROI 24.1 gray·cm，窗内 2 带（峰和 18.2，Δ +5.9 / +24.5%）` with `[!] 峰和偏低，可能漏峰/拖尾` / `[!] 峰和偏高，核对边界/基线` when `|diff_pct| ≥ 15 %`. Without a flag none of these keys/lines appear: `dens.json` is byte-for-byte the classic file.
- **`curve` / `quantify` modes** (`--mode auto|roi|peaks|band`, default `auto`): `auto` → `roi` when an effective interval exists (flag or `dens.roi`), else `band`; `roi` → each standard/sample lane integrates `[y0, y1]` continuously (a lane with no detected band still works; `--std` entry without `:BAND` uses the ROI integral; `:roi` is explicit); `peaks` → each lane auto-merges all `bands_in_roi` (`entries` / `members[].band` = `int` for one band or canonical `"1+2+3"`; a non-blank lane whose window holds no detected band is refused: `泳道 %d 的区间内没有检出条带，--mode peaks 无法合并；请改 --mode roi 做连续积分`); `band` → classic discrete selection, ignoring any interval. `--mode roi` / `--mode peaks` with no interval is refused. `curve` stores `region` (+ `mode`) and `diagnostics[]`; `quantify` inherits `curve.region` and `mode` — an explicit interval flag or `--mode` that disagrees with `curve.region` is refused (`curve 已用区间 %s / 模式 %s；标准道与样品道必须用同一区间和模式（去掉区间旗标/--mode，或重新 curve）`). A classic band curve (no `region`) is still accepted: `--mode peaks` + an interval is fine (discrete sum over the window), `--mode roi` + an interval is allowed but writes the warning note `标曲是单带模式而样品按 ROI 连续积分：标准与样品口径不同，仅作参考；建议用同一区间重新 curve`. `--sample-band` and the three interval flags are mutually exclusive.
- **`plot-bands` with an interval**: `dens.roi` is drawn automatically; `--mw-range …` / `--y-range …` / `--rf-range …` override it, `--no-roi` forces the classic per-peak picture. The ROI is shown as translucent `axvspan` shading + filled signal inside `[y0, y1]` + dashed boundary rules labelled with the value (`40 kDa`, `2.85 cm`), with window-in peaks filled and outside peaks hollow; the legend/table lists `ROI area`, `peaks (Δ%)` and flags. `plot` passes `curve.region` (or `dens.roi`) on, and `plot-curve` annotates the active interval (`ROI: …` / `Peaks: …`).
**Blank standard lanes.** `lane=0` makes that lane the zero point of the calibration: mass `0`, no band selected. Such a lane normally has no detected bands at all (an empty well, or one the detector found nothing in), so there is no peak to integrate; `curve` integrates the lane on **its own profile** through a window borrowed from the measured single-band standards of the same `--std` list — the mean centre and the mean width of their `window_flank`, clamped to the blank lane's own `y_cm` range. It is integrated on the flank ramp between the flank levels outside the borrowed window, so the number is a real integration of that lane, not a zero filled in by hand. Two things it costs: at least one measured single-band standard (`lane=…` or `lane:N=…`, not `lane:*=…`) must be in the same list to lend the window — a list that is all blank or all whole-lane points is refused with that reason — and the blank point gets **no relative residual** (`rel_pct: null`, printed `—`, no dot in the residual strip), because a residual on zero mass would divide by zero. Blank standard lanes work with both `--fit linear` and `--fit power` (under `--fit power`, negative blank noise is clamped to `0` during NLS fitting while `points[].volume` preserves the measured value, and at least 2 distinct positive-mass standards are required so both `scale` and `exponent` stay identifiable). Mass 0 is reserved for a lane with no detected bands: a `lane=0` entry whose lane *does* show bands is refused (`curve` names the lane and its band count), because a real peak carrying zero mass would pull the line towards the origin. To keep such a lane in the fit, give it its mass like any other standard, or leave it out.

**Replicates**: standard lanes with the same mass collapse into one point (keeping `n`, `sd`, `cv_pct`, `lanes`, `entries`), and the fit works on points, not lanes. `sd` is the standard deviation of the **area** (the spread of areas between replicate lanes), not of mass; `cv_pct = sd / mean area × 100`. A `cv_pct > 15` goes into `notes`.

**`--drop`**: removes a standard lane from the fit (`--drop 4`, repeatable); its point stays in `points` with `used: false`, so both the plot and the JSON show it as dropped. `range`, `residuals` and `notes` use `used: true` points only. A lane named in `--drop` must be in `--std`.

**When the fit is refused**: `curve` requires ≥ 2 `used` points with at least two distinct areas; a linear slope or a power exponent ≤ 0 is refused outright with `标准点不单调：…` and a pointer to run `plot-bands` first. That error says "with the areas as measured and the mapping `--std` gives, mass does not grow with area" — it is a self-check of data against mapping and **not** a verdict about saturation or about how the gel was made; the next move is to go back to `fig.bands.png` and check windows, standard-lane order and flags, then either fix the mapping or drop a lane, instead of forcing a positive number.

## 6. Out of range: no number

`quantify` compares every sample band's area against the curve's `range.volume_min … volume_max`:

- inside the interval: `mass` is computed from the stored `fit_params` (no refit) as `mass = intercept + slope · area` (linear) or `mass = scale · area^exponent` (power), `out_of_range: false`;
- outside it: `mass: null` + `out_of_range: true`. The band stays in the JSON with its `area` and other keys, but `mass`, `mass_sd` and `rel_pct` are `null`; the **whole lane's** `mass_total` / `mass_total_sd` / `conc` / `conc_sd` become `null` as well (so the other bands in that lane also get `rel_pct: null`), and `out_of_range_bands` lists which bands they were.

This follows the same rule as MW (`mw_kda: null`, no extrapolation) — a plausible-looking number outside the curve is exactly the failure mode to avoid. The remedy depends on which side the area fell, and the terminal message and `notes` say so: below the range `多加点或浓缩后再跑` (load more or concentrate), above it `稀释或少点一点再跑` (dilute or load less) — bring the load inside the standard range in the right direction, or add a standard lane that brackets it and re-run `curve`.

**Explicit extrapolation (`--accept-extrapolation`).** When the user explicitly requests extrapolated values, passing `--accept-extrapolation` evaluates out-of-range areas on both ends through the stored `fit_params` (using the same OLS prediction SD and `--sample` aggregation rules) while keeping `out_of_range: true` as an objective fact. Top-level `accept_extrapolation` is recorded as `true`, each affected sample series sets `est.extrapolated: true` (only when at least one non-dropped member is out of range), and directional warnings (`低于标曲范围` / `高于标曲范围` + `，结果含外推`) are added to `est.notes` and top-level `notes`. Hard physical guards remain active: a fitted value `<= 0` still yields `mass: null` / `equiv: null`, and `--fit power` still refuses negative areas (`area < 0`, or `area == 0` with `exponent < 0`). Agents must never enable `--accept-extrapolation` without explicit user authorization.

**An in-range area can still produce no mass.** If the stored fit evaluates to zero or less for a band whose area does lie inside `range.volume_min … volume_max`, that band also gets `mass: null` (and `mass_sd: null`), with `out_of_range: false`; the whole lane's `mass_total` / `mass_total_sd` / `conc` / `conc_sd` / `frac_pct_among_lanes` go `null` and one `note` names the lane, the band and the area and says the low-area end of the curve is not trustworthy. **The value the fit produced is never printed anywhere** — not in `quant.json`, not in the terminal block, not in the note as a diagnostic — so there is no zero or negative number to read, quote or mistake for a measurement. The fix is on the curve side: drop the lowest standard (`--drop`), or try `--fit power`, then re-run `curve`.

## 6b. The uncertainty on every sample (`mass_sd` / `mass_total_sd` / `conc_sd`)

The calibration is a line fitted to a handful of standards, so it is itself uncertain. `curve.json` keeps that uncertainty (`residual_sd`, `sxx`, `mean_x`, §5) and `quantify` propagates it to every number it writes; this is the only source of the `±` and nothing is estimated outside it.

The method is the **OLS prediction standard deviation of the response at the band's area**: how far a freshly measured standard at that x could sit from the fitted line, i.e. the fit's own scatter plus the uncertainty of the slope and intercept evaluated there.

- linear: `mass_sd = s · sqrt(1 + 1/n + (x − x̄)² / sxx)` with `x` the band's area;
- power (`space: "nls"`): delta-method Gauss-Newton propagation `mass_sd = sqrt(s² + g(x)^T Σ g(x))` with `g(x) = [x^b, k · x^b · ln(x)]` (`g(0) = [0, 0]`) and `Σ` built from stored `scale_sd`, `exponent_sd`, `cov_scale_exponent`.
- log-log (`space: "log10"`, also used for legacy `fit: "power", space: "log10"` curves): `sd_log = s · sqrt(1 + 1/n + (u − ū)² / sxx)` with `u = log10(area)`, and `mass_sd = mass · ln(10) · sd_log`.

Both use the **stored** 4 dp statistics, so a reader can recompute the numbers from `curve.json` alone. The `(x − x̄)² / sxx` term is why the same band's `±` grows towards the ends of the standard range: near the centroid the line is well pinned down, at the edges it is not. This is not pipetting, staining, or gel-to-gel error — it says how well the calibration reproduces itself on its own standards, and it is the honest bound for reading a mass off this curve.

At the lane level, `mass_total_sd = sqrt(Σ mass_sd²)` combines quantified bands in quadrature. This approximation omits covariance between bands sharing the same calibration fit. `mass_total_sd` is `null` whenever `mass_total` is. `conc_sd = mass_total_sd / load_ul` when both are known (`null` without `--load`). A lane with no bands keeps `mass_total_sd: null` — a total of zero has no spread. `quant.json` also carries `"uncertainty": {"basis": "ols_prediction", "k": 1, "unit": "<the curve unit>"}` at the top level, so the file states its own convention: one standard deviation (`k = 1`), not a confidence interval.

Shares stay point estimates: `rel_pct` and `frac_pct_among_lanes` get no `±`, because the band and lane masses in one ratio are not independent of each other.

**When the numbers are withheld.** A curve with `n <= 2`, or a hand-written `curve.json` whose `fit_params` carry no `residual_sd` / `sxx` / `mean_x`, cannot produce any of this. Then every `mass_sd` / `mass_total_sd` / `conc_sd` is `null` (the values themselves are unchanged) and one `notes` sentence says the calibration carries no residual scatter (`标曲没有可用的残差散布…`). No number is ever fabricated or back-filled from the residuals: a `null` there means "this calibration cannot say", and the terminal block simply prints the value without a `±`. Re-running `curve` from the dens rebuilds the statistics; hand-patching a JSON does not.

## 7. Reading `quant.json`

`quantify --dens fig.dens.json --curve fig.curve.json --sample "NAME=LANE[:BAND][@RATIO],…" [--sample-fit linear|power|log-log] [--sample-band LO,HI] [--drop-sample LANES] [--load-cv PCT] [--accept-extrapolation] [--report [PATH]]`: Standard lanes (those appearing in `curve.points[].entries`) are skipped automatically and `notes` says how many were skipped. Lane order follows the dens.

Each `--sample` series declares lanes belonging to one sample (`LANE[:BAND][@RATIO]`; `@RATIO` is the sample/standard equivalent volume ratio, defaulting to `1` for equal-volume BSA equivalent; within a series, `@RATIO` is all-or-none). `--sample-band LO,HI` selects the single band in each lane whose `mw_kda` falls inside `[LO, HI]` when `:BAND` is omitted (errors if 0 or >1 bands match). `--drop-sample` marks member lanes `used: false` while retaining them in `members[]` (and plotting them as muted-green crosses in `plot-curve`/`plot-quant`). For `n_used == 1`, `est.method` is `"single"` with `conc_sd`/`sem` `null` (no `±`). For `n_used >= 2`, `quantify` records both `mean` (inverse-variance weighted mean and `sem = sd / sqrt(n_used)`) and `ratio`, controlled by `--sample-fit` (alias `--fit`, default `"linear"`): `"linear"` fits through-origin WLS `C_equiv = conc · ratio` with a `k >= 3` free-intercept nonlinearity check; `"power"` fits 2-parameter weighted NLS `C_equiv = scale · ratio^exponent`; `"log-log"` fits log10-log10 OLS `log10(C_equiv) = log10(scale) + exponent · log10(ratio)` (both power and log-log yield `conc = scale` at `ratio = 1`, and fall back to `mean` if `exponent <= 0` or `scale <= 0`). Shared calibration uncertainty and optional `--load-cv` are reported separately in `est.common_pct` and never folded into `sem`. `--report [PATH]` writes a standalone markdown report (`<out stem>.report.md` by default).

The terminal block is a reading aid, not the data: a header line `[定量] 基线 flank · linear · ug（标曲 6–20 ug，3 点，r² 1.0000）；跳过 3 条标准道；±1 SD 来自拟合`, then one line per sample lane — `泳道  5 X  带1 45.0 kDa  面积 2.1  14.03 ± 1.2 ug (100%) │ 合计 14.03 ± 1.2 ug  浓度 7.015 ± 0.6 ug/uL  占全胶 64%` — then the `注：` lines. The `±` part appears only when the band or lane has an SD (§6b); without one the same slot prints just `14.03 ug`. The header's last clause names the basis and appears only when `quant.json` carries an `uncertainty` block. A lane with several bands joins its band texts with ` · ` (`… 面积 4.5  14.869 ± 1.2 ug · —  超出标曲范围（面积 1.75 < 1.78）：多加点或浓缩后再跑`). A band that gets no number either keeps its `带N … 面积 …` head and then prints `— 标曲给出的质量不为正：试 --drop 最低标准点或 --fit power`, or — when its area is outside the range — prints only `—  超出标曲范围（面积 0.003 < 0.871）：多加点或浓缩后再跑` with no band number and no MW (the `注：` line that follows names the lane and band); the comparison uses 3 significant digits, the same as the note. A rejected band also removes the lane's `│` tail, since `mass_total` is `null`. The header's standard range, point count and `r²` come from `curve.json` for display only — `quant.json` does not store them.

Precision: `quant.json` stores `mass` / `mass_total` / `conc` / `area` / `mass_sd` / `mass_total_sd` / `conc_sd` to 3 decimals and `rel_pct` / `frac_pct_among_lanes` to 2. The terminal table prints masses and concentrations with up to 3 decimals (trailing zeros dropped, so `0.522 ug` and `0.052 ug/uL` stay distinct), their `±` at 3 **significant** digits (`0.522 ± 0.031 ug`, `0.052 ± 0.0031 ug/uL` — a small SD keeps its leading digits instead of collapsing to `0.000`), and prints shares as whole percent, so a percentage to quote should come from the JSON rather than from the table.

Every reported `mass` is the curve's stored fit evaluated on the band's area — `mass = intercept + slope · area`, or `mass = scale · area^exponent` for the power fit — read off the `area_flank` column the curve was fitted on, so a reader can reproduce the number from `curve.json` alone.

Keep the three percentages apart:

- `rel_pct` (band level) = this band's mass ÷ **its own lane's** `mass_total` × 100 — "how much of this lane is this band";
- `frac_pct_among_lanes` (lane level) = this lane's `mass_total` ÷ the sum of known `mass_total`s × 100 — "how much of the gel is this lane";
- `conc` = `mass_total / load_ul`, numerically mg/mL (`ug` / µL).

They are three different quantities and must not be merged into one "purity": for "is this lane pure" read `rel_pct`, for "what fraction of the expression is the product" read `frac_pct_among_lanes`, for concentration read `conc`. Lanes whose `mass_total` is `null` do not enter the denominator of `frac_pct_among_lanes` (the denominator holds known totals only).

**Every measured lane that is not a standard lane counts as a sample.** `quantify` has no lane filter of its own: it takes whatever `measure` wrote, minus the standard lanes named in the curve, and puts all of it into `overall_mass` and the `frac_pct_among_lanes` denominator. `measure` in turn decides what is a marker by the report's `marker` flag, **not by the label** — a real report can carry a second ladder labelled `Marker` that is not the calibration lane, and it gets measured and quantified as if it were a sample. Before quantifying, leave out second ladders, blank lanes and anything else that is not a sample with an explicit `measure --lanes` that still lists the **standard lanes** together with the real sample lanes (for example `--lanes 2-8,10-12` where 2–4 are standards and 5–8, 10–12 are samples; `--lanes` replaces the default selection, so a bare `--lanes 9-12` would drop the standards the curve needs); otherwise those lanes inflate the gel total and shrink every real sample's lane share. `measure` records what it actually measured in `params.lanes`.

## 8. JSON keys

**`fig.dens.json`** (`kind: "ep-craft-densitometry"`, `version: 1`):

| Key | Meaning |
|---|---|
| `version` / `kind` | fixed `1` / `"ep-craft-densitometry"` (checked on load by `curve` / `quantify`) |
| `units` | prose for `{y, gray, ink, area}`: `cm from gel-face top`, `0-255 (lower = darker)`, `baseline - gray`, `gray·cm (ink integrated over the band window)` |
| `source.report` | the path **as typed** on the command line (verbatim: a `fig.vectorcraft` argument is recorded as `.vectorcraft`, a `fig.mw.json` one as `.mw.json`); `""` for a report built in memory |
| `source.gel` / `source.window` / `source.marker_lane` | gel-face size, integration window and marker lane copied from the report, for traceability |
| `params.flank_cm` / `min_ink` / `smooth_cm` | the three values actually used (not the defaults) |
| `params.window` | fixed prose describing the window rule |
| `params.lanes` | which lanes were measured (`all lanes` / `all sample lanes, trimmed and marker excluded` / a run list such as `lanes 1-5`, `lanes 5`, `lanes 2-4,9`) |
| `lanes[]` | per lane: `lane`, `label`, `marker`, `trimmed`, `noise`; `profile` (`y_cm` / `gray` / `baseline_global`, value-for-value the report's, with no stored `ink` — recompute it for plots); `bands[]`; `area_flank` (sum of that lane's band areas) |
| `lanes[].bands[]` | `index` (1-based, top to bottom), `y_cm`, `mw_kda`, `strongest`, `peak_ink_flank`, `window_flank` (first and last `y_cm` of the closed interval), `area_flank`, `ramp`, `clipped`, `flat_top`, `notes` |
| `ramp` | `left` / `right` (each `[y_cm, gray]`), `source` (`flank` only when both sides are real flank rows, else `global` — the report's top-hat fallback level, which `ep-30o` keeps) |
| `notes` | top-level remarks (window clamped, flank fallback, invisible band, …), one sentence each (the messages are Chinese, like every CLI message) |
| `roi` | **only when an interval flag was given**: the parsed interval `{kind, spec, lo, hi, label, window_cm: [y0, y1]}` (lo/hi `null` on the open side) |
| `lanes[].roi` | **only with `roi`**: the continuous ROI result for that lane: `window_flank`, `area_flank` (ROI integral, 3 dp), `ramp` (`left` / `right` / `source`), `clipped`, `flat_top`, `bands_in_roi` (1-based `index` list), `peaks_band` (`"1+2+3"` or `null`), `peaks_area`, `diff_area`, `diff_pct` (2 dp, `null` when the ROI area is ~0), `notes` (§5) |
| `source.calibration` | **only when the report has `calibration.points`**: `{method, marker_lane, points: [[y_cm, mw_kda], ...]}` — the copy `--mw-range` inverts (`y_of_mw`) in `curve` / `quantify`; absent for a no-marker report, so a classic `dens.json` key set is unchanged |
| `lanes[].profile.area_factor` | **only for a 2D-warped lane** (`warped: true`): the per-row Jacobian factor, kept so downstream ROI integrals stay conservative (`w_ink = ink·af`); absent on unwarped lanes |

`bands[].notes` holds fixed ASCII tags, **never Chinese**: `invisible`, `clamped_top`, `clamped_bottom`, `clamped_mid_up`, `clamped_mid_down`, `flank_fallback_left`, `flank_fallback_right`; the Chinese sentences live in the top-level `notes`.

**`fig.curve.json`** (`kind: "ep-craft-densitometry-curve"`, `version: 1`):

| Key | Meaning |
|---|---|
| `unit` / `baseline` / `fit` | mass unit, the baseline that drove the curve, the fit model |
| `source.dens` / `source.std` / `source.drop` | input dens path, `--std` verbatim, list of dropped lane numbers |
| `points[]` | `mass`, `volume` (area), `n`, `sd` (standard deviation of the area, `null` when `n=1`), `cv_pct`, `lanes`, `entries`, `used` |
| `entries` | `[lane, band]` per replicate; `band` is a 1-based index, `"*"` the lane total, `null` the strongest band — traceable back to the exact lane and band |
| `fit_params` | `linear`: `slope` / `intercept` / `r2` / `n` / `space: "linear"` plus `slope_sd` / `intercept_sd` / `cov_slope_intercept` / `residual_sd` / `sxx` / `mean_x` (4 decimals); `power`: `exponent` / `scale` / `r2` / `n` / `space: "nls"` (4 decimals) plus `exponent_sd` / `scale_sd` / `cov_scale_exponent` / `residual_sd` (6 sig figs); `log-log`: `exponent` / `scale` / `r2` / `n` / `space: "log10"` plus `exponent_sd` / `scale_sd` / `residual_sd` / `sxx` / `mean_x` (4 decimals); the statistics are `null` when `n <= 2` (§5) |
| `range` | `volume_min` / `volume_max` / `mass_min` / `mass_max`, over `used: true` points only |
| `residuals[]` | per used point: `mass` / `volume` / `predicted_mass` / `rel_pct` (`(predicted − actual) / actual × 100`) |
| `notes` | too few points (< 3), top-point residual < −10 %, replicate CV > 15 %, … |
| `region` | **only when the effective mode is `roi` or `peaks`**: `{mode: "roi"|"peaks", kind: "mw"|"y"|"rf", spec, lo, hi, label, window_cm: [y0, y1]}` — inherited by `quantify`; a classic band-mode curve has no `region` / `diagnostics` keys at all |
| `diagnostics[]` | **only with `region`**: one entry per standard lane: `lane`, `mass`, `used`, `window_cm`, `roi_area` (= the lane's continuous `area_flank`), `peaks_area`, `bands_in_roi`, `diff_area`, `diff_pct` (§5); the `|diff_pct| ≥ 15 %` warnings are also in `notes` |
| `entries` with ROI | in `roi` / `peaks` mode a `--std` entry `[lane, band]` is `[lane, "roi"]` (continuous integral), `[lane, "1+2+3"]` (peaks auto-merge; `[lane, 3]` for a single band) — `band` is an `int` for one band, a `+`-joined sorted string for a sum |

**`fig.quant.json`** (`kind: "ep-craft-densitometry-quant"`, `version: 1`):

| Key | Meaning |
|---|---|
| `unit` / `baseline` / `fit` / `accept_extrapolation` | copied from the curve, plus boolean `accept_extrapolation` (`false` by default) |
| `source.dens` / `source.curve` / `source.sample` / `source.sample_band` / `source.drop_sample` / `source.load_cv` | both input paths plus `--sample`, `--sample-band`, `--drop-sample`, `--load-cv` when provided |
| `lanes[]` | `lane`, `label`, `load_ul`, `bands[]`, `mass_total`, `mass_total_sd`, `conc`, `conc_sd`, `out_of_range`, `out_of_range_bands`, `frac_pct_among_lanes` |
| `samples[]` | (present when `--sample` is given) per series: `name`, `band_mw`, `members[]` (`lane`, `band`, `ratio`, `area`, `equiv`, `equiv_sd`, `conc`, `conc_sd`, `out_of_range`, `used`), `est` (`method`, `conc`, `conc_sd`, `sem`, `common_pct`, `n`, `n_used`, `r2`, `slope_sd`, `intercept`, `mean`, `ratio`, `extrapolated`, `notes`), `frac_pct_among_lanes` |
| `lanes[].bands[]` | `index`, `y_cm`, `mw_kda`, `area` (the curve baseline's column), `mass`, `mass_sd`, `out_of_range`, `rel_pct` |
| `mass_total` / `mass_total_sd` / `conc` / `conc_sd` | the lane's known masses summed (`null` as soon as one band in the lane is out of range **or** its fitted mass is not positive, §6) and the root sum of squares of their `mass_sd`s (`null` whenever `mass_total` is); `conc = mass_total ÷ load_ul` and `conc_sd = mass_total_sd ÷ load_ul` (`null` without `--load` or when the matching total is `null`). §6b has the formulas |
| `out_of_range` / `out_of_range_bands` | whether any band in the lane is **out of range**, and the `index` of those bands; an empty list means all areas are inside (a band inside the range whose fitted mass came out ≤ 0 is not listed here — it has `mass: null` with `out_of_range: false`) |
| `overall_mass` | sum of every known `mass_total` |
| `uncertainty` | `basis` (`"ols_prediction"`) / `k` (`1`) / `unit` (copied from the curve): what the `±` in this file means, without reading the docs (§6b) |
| `notes` | the `已跳过 N 条标准道（泳道 …）` sentence, then one sentence per band that got no mass — `… 超出标曲范围（min–max）：多加点或浓缩后再跑；该道的合计与浓度不给数` or the non-positive-mass sentence (§6) — and, when the calibration cannot support it, one closing sentence that no residual scatter is available so the sample uncertainty is withheld (§6b) |
| `region` | **only when the effective mode is `roi` or `peaks`**: `{mode, kind, spec, lo, hi, label, window_cm}` inherited from `curve.region` (or the explicit flags / `--mode`); a classic `quant.json` has no `region` key |
| `samples[].members[].band` with ROI | `"roi"` in `roi` mode (continuous integral; `y_cm: null`, `mw_kda: null`), `"1+2+3"` / `int` in `peaks` mode (auto-merged window peaks); `members[].diagnostic` is added to every member in either mode: `{window_cm, roi_area, peaks_area, bands_in_roi, diff_area, diff_pct}` (§5) |
| `samples[].members[].diagnostic` / `--report` | Terminal: `ROI 24.1 vs 峰和 18.2 [2带], Δ +5.9/+24.5%` + `[!] 可能漏峰/拖尾` (positive) / `[!] 核对边界/基线` (negative) when `|diff_pct| ≥ 15 %`. `--report` Markdown adds **`## 5. 区间连续积分 vs 检出峰之和诊断`** (columns `泳道 / 质量或样品 / ROI 面积 / 峰和 / 带数 / Δ 面积 / Δ% / 状态`, status `OK` / `峰和偏低（漏峰/拖尾）` / `峰和偏高（核对边界）`; the curve's `diagnostics` rows first, then each sample member; `备注` becomes `## 6.`) |

**`fig.bands.png` with an interval** (§4 read-through, `plot-bands --dens` or `plot`): the whole tile is the lane view — the panel x range is padded past `[y0, y1]` so bands and the dye front just outside the window stay visible; `axvspan(y0, y1)` translucent shading, the `roi_ramp − gray` signal filled over zero inside `[y0, y1]`, dashed boundary rules labelled `40 kDa` / `2.85 cm`, bands inside the window as filled dots and outside as hollow/灰色 markers; the legend/table columns `ROI area`, `peaks (Δ%)`, flags. Group overlays draw the `axvspan` + boundary rules once per group and overlay each member's continuous `roi_ramp − gray` trace (coolwarm by `@conc` when concentrations are given).

## 9. Decisions and known limits

Four points call for an explicit record: one where behaviour follows a decision rather than the literal wording of the spec, one where that wording was corrected outright, one where the specified algorithm has known accuracy limits, and — with ticket ep-c1i — one where a new number had to be given an exact meaning.

1. **Direction of the fit.** The curve is **area → mass**: linear `mass = intercept + slope · area`, power `mass = scale · area^exponent` with `scale = 10^c`. `quantify` evaluates the stored `fit_params` in that direction (§5, §6). The spec's §4.6 wording ("inverse of the fit") does not line up with this, but the stored parameters, the equation `format_curve` prints and the acceptance item that recovers known masses within 1 % are all defined this way; the implementation follows them.
2. **Replicate error bars (resolved, ticket ep-bqv.7).** A standard point with replicates is drawn with a bar along the **area** axis, because the point's `sd` is the spread of replicate **areas** in `gray·cm` (§5); nothing is drawn on the mass axis. The earlier spec §4.7 wording ("y-error bars") did not match what the stored number means; the spec has been corrected and now asks for the area-axis bar, so the plot, the plot legend and `curve.json` all say the same thing.
3. **Accuracy limits of the algorithm.** On synthetic profiles the flank area comes out about 3 % low for a single σ = 0.06 cm band (the removed global baseline was about 42 % low); two bands 0.06 cm apart each keep about two thirds of their analytic area because the midpoint split truncates both windows (§3). These are limits of the specified windowing, and the reason `fig.bands.png` is read before any mass is quoted.

4. **The `±` is a prediction interval, one sigma (ticket ep-c1i).** Sample uncertainty comes from the OLS **prediction** SD at the band's area — the fit's scatter plus slope/intercept uncertainty — stored as `mass_sd` (§6b). Two consequences are worth stating plainly. First, it is `k = 1`: one standard deviation, not a 95 % interval; a reader who wants two sigma multiplies by two. Second, it covers only the calibration: pipetting, staining and gel-to-gel variation are outside it, so it must never be reported as a total error budget. The alternative of a **mean-response** interval (`sqrt(1/n + (x − x̄)²/sxx)`, without the leading `1`) would describe how well the line's *average* is known, which is the wrong question for a single band; the leading `1 +` is what makes it a prediction of one new measurement and is why `quantify` can state an interval for a sample at all. Shares deliberately stay point estimates: the same masses appear in a band's numerator and its lane's denominator, so a naive ratio error would be doubly counted.

## 10. Modules (shared `epcraft` package)

The chain lives in the same installed package as labeling; these are its modules (the labeling modules are listed in the `epcraft-label` conventions §12):

| Module | Role |
|---|---|
| `src/epcraft/densitometry/` | densitometry math: `measure` (areas on the flank baseline), `parse_std` / `parse_lanes` / `parse_sample` / `parse_sample_band` / `parse_drop_sample`, `build_curve` (both fits), `format_curve`, `quantify` (area → mass/equiv through the stored fit + sample series `mean`/`ratio`/`single`), `format_quant`, `format_quant_report`, JSON/MD writing |
| `src/epcraft/densitometry/roi.py` | interval grammar (`parse_range`, `parse_roi_flag`, `ROI_FLAGS`), `y_of_mw` (exact inverse of `mw.py::_log_at`, never extrapolates), `resolve_region_window` / `region_for_output`, `measure_roi_lane`, `round_roi_result`, `region_diagnostic_note`, `diagnostic_subset` — pure functions |
| `src/epcraft/plotting/` | the two PNGs: `plot_bands` / `plot_curve`. headless Matplotlib layout and display coordinates |
| `src/epcraft/cli/densitometry.py` | argparse and handlers for `densitometry` (alias `dens`): flags, path guards, error boundary |
| `tests/` | Repository regressions for area and fit math, both PNGs, and quantification including range refusals, sample series (`--sample`, `--drop-sample`, `--load-cv`, `--report`), lane shares and CLI output. Run `PYTHONPATH=src python3 -m tests` from the repository root. |

Design contract: `docs/specs/densitometry.md`.
