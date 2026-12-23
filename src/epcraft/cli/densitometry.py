#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""densitometry_cli — the `densitometry` group (alias `dens`): argparse and paths only.

Registered from `canvas_cli.add_commands` with a lazy import, the same style as the workflow
group, so importing the CLI skeleton never pulls in the math.  The group is offline: it reads the
report v2 (`fig.mw.json`) that render / sync already wrote and never launches VectorCraft.

Every command has its own `_add_<name>(actions)` helper so sibling tickets can append curve /
quantify without touching `add_commands`.  Handlers parse arguments,
validate paths and call `densitometry`; the library does all the math.  User errors are
RuntimeError / OSError / ValueError with a single-line Chinese message, which `gel_photo.main`
prints as one `[!] …` line on stderr with exit code 2; normal output is `[i] …` on stdout.
"""
import math
import os
import re

from .. import densitometry

OUT_SUFFIX = ".dens.json"          # default: <report stem>.dens.json (fig.mw.json → fig.dens.json)


# ---------------------------------------------------------------- shared path checks

def _out_path(report, out):
    """dens.json output path (rulings R5 / R12).

    The default is the report stem + OUT_SUFFIX (`fig.mw.json` → `fig.dens.json`, i.e. the `.mw`
    of the report name is dropped as well); an explicit `--out` is used as typed (made absolute).
    A directory target, a missing output directory and a target that resolves to any file the
    command reads are refused — the output directory is never created implicitly.
    """
    report_abs = os.path.abspath(report)
    if out is None:
        stem = report_abs[:-5] if report_abs.lower().endswith(".json") else report_abs
        if stem.lower().endswith(densitometry.REPORT_SUFFIX[:-5]):     # ".mw" of fig.mw.json
            stem = stem[:-len(densitometry.REPORT_SUFFIX[:-5])]
        target = stem + OUT_SUFFIX
    else:
        target = os.path.abspath(out)
    if os.path.isdir(target):
        raise ValueError("--out 指向的是目录 %s（要写文件路径）" % target)
    parent = os.path.dirname(target) or "."
    if not os.path.isdir(parent):
        raise ValueError("输出目录 %s 不存在（不自动创建，先建好它）" % parent)
    return target


def _refuse_overwrite(target, sources):
    """R5: never overwrite a file the command reads, including through a hard link."""
    real = os.path.realpath(target)
    for src in filter(None, sources):
        aliases_input = os.path.realpath(src) == real
        if not aliases_input:
            try:
                aliases_input = os.path.samefile(target, src)
            except FileNotFoundError:
                continue  # A new output has no inode to compare.
        if aliases_input:
            raise ValueError("--out 不能指向输入文件 %s（它会覆盖本命令读的东西）" % src)


def _lane_line(lane):
    """`泳道 9 S1：2 带，面积 12.4 gray·cm` (flank baseline, ruling R6 for a None label)."""
    head = "泳道 %d" % lane["lane"]
    label = lane.get("label")
    if label:
        head += " %s" % label
    return "%s：%d 带，面积 %.1f gray·cm" % (head, len(lane["bands"]), lane["area_flank"])


def _add_roi_flags(p):
    """The three mutually exclusive interval flags (§2.1) shared by measure / curve / quantify."""
    group = p.add_mutually_exclusive_group()
    group.add_argument("--mw-range", metavar="LO:HI",
                       help="molecular-weight interval in kDa, e.g. 40:inf (>=40 kDa), 20:80, :40")
    group.add_argument("--y-range", metavar="Y0:Y1",
                       help="y interval in cm from the gel-face top, e.g. :3.5, 0.5:inf, 1.2:3.4")
    group.add_argument("--rf-range", metavar="R0:R1",
                       help="relative-mobility interval (0 <= R0 < R1 <= 1), e.g. 0.2:0.8")
    return group


def _roi_flag_region(args):
    """Parse the three interval flags the user typed → region dict or None (`parse_roi_flag`)."""
    return densitometry.parse_roi_flag(
        mw_range=getattr(args, "mw_range", None),
        y_range=getattr(args, "y_range", None),
        rf_range=getattr(args, "rf_range", None))


# ---------------------------------------------------------------- measure

def cmd_measure(args):
    """Report v2 → dens.json, then print the per-lane table (spec §3.1)."""
    report = densitometry.load_report(args.report)
    resolved = densitometry.report_path(args.report)          # the file that was actually read
    out = _out_path(resolved, args.out)
    _refuse_overwrite(out, (resolved, args.report))
    lanes = densitometry.parse_lanes(args.lanes, len(report["lanes"])) if args.lanes is not None else None
    _roi_flag_region(args)                                       # validates mutual exclusion early
    dens = densitometry.measure(report, lanes=lanes, flank_cm=args.flank_cm, min_ink=args.min_ink,
                                include_marker=args.include_marker, include_trimmed=args.include_trimmed,
                                split=args.split,
                                mw_range=getattr(args, "mw_range", None),
                                y_range=getattr(args, "y_range", None),
                                rf_range=getattr(args, "rf_range", None))
    densitometry.write_json(dens, out)
    split_note = "" if args.split == "valley" else "，重叠峰分割 %s" % args.split
    print("[i] 报告 %s：量了 %d 条泳道，面积按 flank 基线（gray·cm%s）"
          % (resolved, len(dens["lanes"]), split_note))
    roi = dens.get("roi")
    if isinstance(roi, dict):
        win = roi.get("window_cm")
        win_txt = ""
        if isinstance(win, (list, tuple)) and len(win) == 2:
            win_txt = "（y %s–%s cm）" % (_trim(win[0]), _trim(win[1]))
        print("[i] ROI: %s%s" % (roi.get("label") or "", win_txt))
    for lane in dens["lanes"]:
        print(_lane_line(lane))
        if isinstance(lane.get("roi"), dict):
            print(_roi_lane_line(lane))
    for note in dens["notes"]:
        print("[i] %s" % note)
    print("[i] 写出 %s" % out)
    return 0


def _trim(value):
    """A stored 4-dp number for the terminal: trailing zeros trimmed (0.15, 2.85, 0)."""
    text = ("%.4f" % float(value)).rstrip("0").rstrip(".")
    return text if text not in ("", "-0") else "0"


def _roi_lane_line(lane):
    """`泳道 9 S1：ROI 24.1 gray·cm，窗内 2 带（峰和 18.2，Δ +5.9 / +24.5%）` + 15 % flag (§4.1)."""
    roi = lane["roi"]
    n_bands = len(roi.get("bands_in_roi") or [])
    label = lane.get("label")
    who = "泳道 %d%s" % (lane["lane"], (" " + label) if label else "")
    head = "%s：ROI %.1f gray·cm，窗内 %d 带（峰和 %.1f" % (who, roi.get("area_flank", 0.0), n_bands,
                                                     roi.get("peaks_area", 0.0))
    pct = roi.get("diff_pct")
    if pct is None:
        text = head + "，Δ %+.1f / —）" % (roi.get("diff_area", 0.0))
    else:
        text = head + "，Δ %+.1f / %+.1f%%）" % (roi.get("diff_area", 0.0), pct)
        if abs(float(pct)) >= densitometry.ROI_DIFF_WARN_PCT:
            text += " [!] 峰和偏低，可能漏峰/拖尾" if float(pct) > 0 else " [!] 峰和偏高，核对边界/基线"
    return text


def _add_measure(actions):
    """`measure` — the only command ticket .1 owns."""
    p = actions.add_parser("measure", help="Measure band areas on the flank baseline from a report v2")
    p.add_argument("report", help="report v2 (fig.mw.json), or the .vectorcraft document it belongs to")
    p.add_argument("--out", help="dens.json path (default: <report stem>.dens.json)")
    p.add_argument("--flank-cm", type=float, default=densitometry.FLANK_CM,
                   help="rows taken beside a band for the flank level, cm (default %(default)s)")
    p.add_argument("--min-ink", type=float, default=densitometry.MIN_INK,
                   help="walk threshold in gray levels (default %(default)s)")
    p.add_argument("--split", choices=("valley", "gaussian"), default="valley",
                   help="how overlapping peak clusters are split: valley drop or multi-Gaussian "
                        "deconvolution (default %(default)s)")
    p.add_argument("--lanes", help="lane numbers to measure, e.g. 1,2,8-10 (default: sample lanes)")
    p.add_argument("--include-marker", action="store_true", help="also measure the marker lane")
    p.add_argument("--include-trimmed", action="store_true", help="also measure trimmed lanes")
    _add_roi_flags(p)
    p.set_defaults(func=cmd_measure)


# ---------------------------------------------------------------- curve

def _curve_out_path(dens, out):
    """curve.json output path (rulings R5 / R12): the chain suffix swapped, next to the dens.

    The document stem carries the chain, so `fig.mw.json` → `fig.dens.json` → `fig.curve.json`
    (a `--dens` as typed, in its own directory).  Falls back to dropping the final extension when
    the dens path does not end in `.dens.json` (`mydens.json` / `mydens` → `mydens.curve.json`).

    Same three refusals as `_out_path`: a directory target, a missing output directory, and (done
    by the caller through `_refuse_overwrite`) a target that is one of the files read.
    """
    if out is None:
        dens_abs = os.path.abspath(dens)
        if dens_abs.lower().endswith(OUT_SUFFIX):
            stem = dens_abs[:-len(OUT_SUFFIX)]
        else:
            stem = os.path.splitext(dens_abs)[0]
        target = stem + densitometry.CURVE_SUFFIX
    else:
        target = os.path.abspath(out)
    if os.path.isdir(target):
        raise ValueError("--out 指向的是目录 %s（要写文件路径）" % target)
    parent = os.path.dirname(target) or "."
    if not os.path.isdir(parent):
        raise ValueError("输出目录 %s 不存在（不自动创建，先建好它）" % parent)
    return target


# ---------------------------------------------------------------- plot-bands (ticket ep-bqv.2)

BANDS_SUFFIX = ".bands.png"        # default: <dens stem>.bands.png (fig.dens.json → fig.bands.png)


def _bands_path(dens_path, out):
    """plot-bands output path (lead ruling for ticket .2, rulings R12 / R5).

    The default is derived from the dens path as typed: a `*.dens.json` name loses exactly
    that suffix (`fig.dens.json` → `fig.bands.png`, same directory); any other name loses its
    final extension and gains `.bands.png` (`mydens.json` → `mydens.bands.png`).  An explicit
    `--out` is used as typed (made absolute).  A directory target or a missing output
    directory is refused — the directory is never created implicitly.
    """
    if out is None:
        text = str(dens_path)
        if text.lower().endswith(OUT_SUFFIX):
            target = text[:-len(OUT_SUFFIX)] + BANDS_SUFFIX
        else:
            stem = os.path.splitext(text)[0]
            target = stem + BANDS_SUFFIX
        target = os.path.abspath(target)
    else:
        target = os.path.abspath(out)
    if os.path.isdir(target):
        raise ValueError("--out 指向的是目录 %s（要写文件路径）" % target)
    parent = os.path.dirname(target) or "."
    if not os.path.isdir(parent):
        raise ValueError("输出目录 %s 不存在（不自动创建，先建好它）" % parent)
    return target


def cmd_curve(args):
    """dens.json + standard lanes → curve.json, then print the table (spec §3.2)."""
    dens = densitometry.load_json(args.dens, densitometry.KIND)
    out = _curve_out_path(args.dens, args.out)
    _refuse_overwrite(out, (args.dens,))
    std = densitometry.parse_std(args.std)
    region = _roi_flag_region(args)
    curve = densitometry.build_curve(dens, std, unit=args.unit, fit=args.fit,
                                     baseline="flank", drop=args.drop or (),
                                     dens_path=args.dens, std_text=args.std,
                                     mode=args.mode, region=region)
    densitometry.write_json(curve, out)
    print(densitometry.format_curve(curve))
    print("[i] 写出 %s" % out)
    return 0


def _add_curve(actions):
    """`curve` — standard curve from the standard lanes (spec §3.2)."""
    p = actions.add_parser("curve", help="Fit a standard curve from the standard lanes of a dens.json")
    p.add_argument("--dens", required=True, help="dens.json written by `measure`")
    p.add_argument("--std", required=True,
                   help="standard lanes, e.g. 2=20,3:2=10,4:2+3=5 (lane[:band]=mass; default the "
                        "lane's strongest band, :i+j sums bands, :* the whole-lane total, :roi the "
                        "lane's continuous ROI integral, :peaks the bands inside the ROI window; "
                        "mass 0 a blank standard lane — linear or power fit)")
    p.add_argument("--out", help="curve.json path (default: fig.dens.json → fig.curve.json)")
    p.add_argument("--fit", choices=list(densitometry.FITS), default="linear",
                   help="fit model (default %(default)s)")
    p.add_argument("--unit", default="ug", help="mass unit recorded in the curve (default %(default)s)")
    p.add_argument("--drop", type=int, action="append", default=[],
                   help="standard lane to keep as `used: false` (repeatable)")
    p.add_argument("--mode", choices=list(densitometry.REGION_MODES), default="auto",
                   help="standard lane integration mode: auto (roi when a region is active, else "
                        "band), roi (continuous ROI integral), peaks (auto-merge the bands inside "
                        "the window), band (classic single-band selection; default %(default)s)")
    _add_roi_flags(p)
    p.set_defaults(func=cmd_curve)


def _parse_plot_group(text):
    """Parse a named group of lane[:band][@concentration] entries.

    `:band` is one index (`:2`), a multi-band sum (`:2+3`), or a ROI token (`:roi` for the
    lane's continuous ROI trace / `:peaks` for the bands inside the ROI window, ep-3jv §4.2).
    A sum is kept as the canonical `'2+3'` member here — `_expand_plot_members` splits it into
    one peak per band when the band overlay is drawn, while the combined key stays available to
    `_selected_bands`.
    """
    title, separator, raw_members = text.partition("=")
    title = title.strip()
    if not separator or not title or not title.isascii() or not title.isprintable():
        raise ValueError("--group expects an English name and lane list, e.g. Standards=2,3,4")
    members = []
    for token in raw_members.split(","):
        peak, at, value = token.strip().partition("@")
        match = re.fullmatch(
            r"([1-9][0-9]*)(?::(?:([1-9][0-9]*(?:\+[1-9][0-9]*)*)|(roi|peaks)))?",
            peak.strip(), flags=re.IGNORECASE)
        if not match:
            raise ValueError("--group %r expects lane[:band][@concentration] entries, got %r "
                             "(a multi-band sum is 2+3; ROI tokens are :roi and :peaks)"
                             % (title, token))
        lane, band, token_name = match.groups()
        if token_name is not None:
            member_band = token_name.lower()
        elif band is None:
            member_band = None
        else:
            indices = [int(part) for part in band.split("+")]
            if len(set(indices)) != len(indices):
                raise ValueError("--group %r 的带号不能重复：%r" % (title, token))
            member_band = indices[0] if len(indices) == 1 \
                else "+".join(str(index) for index in sorted(indices))
        member = (int(lane), member_band)
        if at:
            try:
                concentration = float(value)
            except ValueError:
                concentration = math.nan
            if not math.isfinite(concentration) or concentration < 0:
                raise ValueError("--group %r expects a finite, nonnegative concentration, got %r"
                                 % (title, value))
            member += (concentration,)
        members.append(member)
    if any(len(member) != len(members[0]) for member in members):
        raise ValueError("--group %r requires a concentration for every member or none" % title)
    return title, members


def _expand_plot_members(members):
    """Split a group's `(lane, '2+3'[, conc])` members into one peak per band for the overlay.

    The band picture draws one overlay trace per local peak, so a summed member becomes
    `(lane, 2[, conc]), (lane, 3[, conc])`; the concentration is repeated verbatim (it is the
    group's colour value, not a per-band measurement).
    """
    out = []
    for member in members:
        band = member[1]
        if not isinstance(band, str) or "+" not in band:
            out.append(member)
            continue
        for part in band.split("+"):
            out.append((member[0], int(part)) + tuple(member[2:]))
    return out


def _roi_collapse_members(members):
    """ROI view member list → one member per lane, keeping the first band token and concentration.

    In the ROI view a lane has one continuous trace, so two members naming the same lane with
    different bands (a peaks-mode standard point, or a group listing 1 and 2 of one lane) draw
    the same trace and must not collide as duplicate members.
    """
    out, seen = [], set()
    for member in members:
        lane_no = int(member[0])
        if lane_no in seen:
            continue
        seen.add(lane_no)
        out.append((lane_no, None) + tuple(member[2:]))
    return out


def _plot_bands_roi(args):
    """`plot-bands`' ROI argument (§5.1) → region dict, False (``--no-roi``) or None (inherit)."""
    region = _roi_flag_region(args)
    if region is not None:
        return region
    if getattr(args, "no_roi", False):
        return False
    return None


def cmd_plot_bands(args):
    """dens.json → PNG grid of local peaks by lane or named group."""
    from .. import plotting as dens_plot

    dens_path = os.path.abspath(args.dens)
    dens = densitometry.load_json(dens_path, densitometry.KIND)
    out = _bands_path(dens_path, args.out)
    _refuse_overwrite(out, (dens_path,))
    roi = _plot_bands_roi(args)
    lanes = None
    if args.lanes is not None:
        available = [int(ln["lane"]) for ln in dens.get("lanes") or []
                     if isinstance(ln, dict) and isinstance(ln.get("lane"), int)]
        count = max(available) if available else 1
        lanes = [no for no in densitometry.parse_lanes(args.lanes, count) if no in available]
        if not lanes:
            raise RuntimeError("--lanes 选了 %s，但这份 dens 里只有泳道 %s"
                               % (args.lanes, ", ".join(str(v) for v in available) or "（空）"))
    groups = [_parse_plot_group(text) for text in args.group] if args.group else None
    if groups is not None:
        groups = [(title, _expand_plot_members(members)) for title, members in groups]
    w, h = dens_plot.plot_bands(dens, out, baseline="flank", lanes=lanes,
                                cols=args.cols, width=args.width, groups=groups, roi=roi)
    if groups is not None:
        selection = "%d groups" % len(groups)
    else:
        selection = "%d 条泳道" % (len(lanes) if lanes is not None else len(dens.get("lanes") or []))
    print("[i] dens %s：%s → %s（%dx%d 像素，baseline flank）"
          % (dens_path, selection, out, w, h))
    return 0


def _add_plot_bands(actions):
    """`plot-bands` — local peak traces aligned to a shared zero baseline."""
    p = actions.add_parser("plot-bands", help="Render local band peaks from a dens.json to PNG")
    p.add_argument("--dens", required=True, help="dens.json written by measure")
    p.add_argument("--out", help="output PNG (default: <dens stem>.bands.png)")
    selection = p.add_mutually_exclusive_group()
    selection.add_argument("--lanes", help="lane numbers to plot, e.g. 1,2,8-10 (default: all in the dens)")
    selection.add_argument("--group", action="append", metavar="NAME=LANE[:BAND][@CONC],…",
                           help="overlay named peaks (repeatable); omit :band to select by area, "
                           ":2+3 overlays each summed band, :roi / :peaks select the ROI trace "
                           "(ROI mode); supply @concentration for every peak in a group to color "
                           "by concentration")
    p.add_argument("--cols", type=int, default=2, help="columns in the grid (default %(default)s)")
    p.add_argument("--width", type=int, default=1120, help="image width in pixels (default %(default)s)")
    roi_group = _add_roi_flags(p)
    roi_group.add_argument("--no-roi", action="store_true",
                           help="force the classic per-band view even when dens.json carries a ROI "
                                "window (override dens.roi)")
    p.set_defaults(func=cmd_plot_bands)


# ---------------------------------------------------------------- plot-curve (ticket ep-bqv.4)

CURVE_OUT_SUFFIX = ".curve.png"    # default: fig.curve.json -> fig.curve.png (the chain stem)
CURVE_SUFFIX = getattr(densitometry, "CURVE_SUFFIX", ".curve.json")


def _curve_png_path(curve_path, out):
    """plot-curve output path (lead ruling, rulings R12 / R5).

    The chain suffix is swapped on the document stem, exactly as `cmd_curve` does for its
    default: a `*.curve.json` name loses that suffix and gains `.curve.png` (`fig.curve.json`
    → `fig.curve.png`, NOT `fig.curve.curve.png`); any other name loses its final extension
    and gains `.curve.png` (`c.json` → `c.curve.png`, `c` → `c.curve.png`).  An explicit
    `--out` is used as typed (made absolute).  A directory target or a missing output
    directory is refused — the directory is never created implicitly.
    """
    if out is None:
        text = str(curve_path)
        if text.lower().endswith(CURVE_SUFFIX):
            target = text[:-len(CURVE_SUFFIX)] + CURVE_OUT_SUFFIX
        else:
            target = os.path.splitext(text)[0] + CURVE_OUT_SUFFIX
        target = os.path.abspath(target)
    else:
        target = os.path.abspath(out)
    if os.path.isdir(target):
        raise ValueError("--out 指向的是目录 %s（要写文件路径）" % target)
    parent = os.path.dirname(target) or "."
    if not os.path.isdir(parent):
        raise ValueError("输出目录 %s 不存在（不自动创建，先建好它）" % parent)
    return target


def cmd_plot_curve(args):
    """curve.json (and optional quant.json) → PNG with the fit and the residual strip (§4.7)."""
    from .. import plotting as dens_plot

    curve_path = os.path.abspath(args.curve)
    curve = densitometry.load_json(curve_path, dens_plot.CURVE_KIND)
    quant = None
    quant_path = None
    if args.quant is not None:
        quant_path = os.path.abspath(args.quant)
        quant = densitometry.load_json(quant_path, dens_plot.QUANT_KIND)
    out = _curve_png_path(curve_path, args.out)
    _refuse_overwrite(out, (curve_path, quant_path))
    w, h = dens_plot.plot_curve(curve, out, quant=quant, width=args.width)
    print("[i] 写出 %s（%dx%d 像素，fit %s）" % (out, w, h, curve.get("fit")))
    return 0


def _add_plot_curve(actions):
    """`plot-curve` — the standard curve, its residuals and (optionally) the samples (§4.7)."""
    p = actions.add_parser("plot-curve",
                           help="Render a curve.json as a PNG (fit line, residuals, optional samples)")
    p.add_argument("--curve", required=True, help="curve.json written by `curve`")
    p.add_argument("--quant", help="quant.json written by `quantify`: adds the sample squares")
    p.add_argument("--out", help="output PNG (default: fig.curve.json -> fig.curve.png)")
    p.add_argument("--width", type=int, default=1020, help="image width in pixels (default %(default)s)")
    p.set_defaults(func=cmd_plot_curve)


QUANT_OUT_SUFFIX = ".quant.png"
QUANT_SUFFIX = getattr(densitometry, "QUANT_SUFFIX", ".quant.json")


def _quant_png_path(quant_path, out):
    """plot-quant output path: `fig.quant.json` → `fig.quant.png` (or `--out`)."""
    if out is None:
        text = str(quant_path)
        if text.lower().endswith(QUANT_SUFFIX):
            target = text[:-len(QUANT_SUFFIX)] + QUANT_OUT_SUFFIX
        else:
            target = os.path.splitext(text)[0] + QUANT_OUT_SUFFIX
        target = os.path.abspath(target)
    else:
        target = os.path.abspath(out)
    if os.path.isdir(target):
        raise ValueError("--out 指向的是目录 %s（要写文件路径）" % target)
    parent = os.path.dirname(target) or "."
    if not os.path.isdir(parent):
        raise ValueError("输出目录 %s 不存在（不自动创建，先建好它）" % parent)
    return target


def cmd_plot_quant(args):
    """quant.json → PNG with sample series concentration / ratio-fit plots."""
    from .. import plotting as dens_plot

    quant_path = os.path.abspath(args.quant)
    quant = densitometry.load_json(quant_path, dens_plot.QUANT_KIND)
    out = _quant_png_path(quant_path, args.out)
    _refuse_overwrite(out, (quant_path,))
    w, h = dens_plot.plot_quant(quant, out, width=args.width, cols=args.cols)
    print("[i] 写出 %s（%dx%d 像素）" % (out, w, h))
    return 0


def _add_plot_quant(actions):
    """`plot-quant` — sample series quantification & ratio-regression plots."""
    p = actions.add_parser("plot-quant",
                           help="Render a quant.json as a PNG (ratio fit / replicate concentrations)")
    p.add_argument("--quant", required=True, help="quant.json written by `quantify`")
    p.add_argument("--out", help="output PNG (default: fig.quant.json -> fig.quant.png)")
    p.add_argument("--width", type=int, default=1020, help="image width in pixels (default %(default)s)")
    p.add_argument("--cols", type=int, default=2, help="columns for multi-sample grid (default %(default)s)")
    p.set_defaults(func=cmd_plot_quant)


# ---------------------------------------------------------------- plot (unified, ticket ep-4xa)

def _standards_members(curve):
    """The Standards group of `plot`, built from the points the fit actually used (ticket ep-4xa).

    Each used point's `entries` names the lanes and bands behind it, so the overlay shows exactly
    those standards; a dropped point (`used: false`) stays out.  `:*` entries are drawn as the
    lane's strongest band — there is no local peak to overlay otherwise.  A summed entry
    (`[lane, "2+3"]`) expands to one member per band, so both peaks carry the point's mass.
    ep-3jv: a `[lane, "roi"]` entry (ROI continuous integral, §4.2) is kept as the `"roi"` band
    token — it has no band index to expand — and a `[lane, "peaks"]` entry is the canonical
    band list resolved by the curve (`[lane, "1+2+3"]` or an int).
    """
    members, seen = [], set()
    for point in curve.get("points") or []:
        if not isinstance(point, dict) or point.get("used", True) is False:
            continue
        try:
            mass = float(point["mass"])
        except (KeyError, TypeError, ValueError):
            continue
        for entry in point.get("entries") or []:
            if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                continue
            try:
                lane = int(entry[0])
            except (TypeError, ValueError):
                continue
            raw_band = entry[1]
            if isinstance(raw_band, str) and raw_band.strip().lower() == "roi":
                wanted = ["roi"]
            elif raw_band in (None, "*"):
                wanted = [None]
            elif isinstance(raw_band, str) and "+" in raw_band:
                try:
                    wanted = [int(part) for part in raw_band.split("+")]
                except (TypeError, ValueError):
                    continue
            else:
                try:
                    wanted = [int(raw_band)]
                except (TypeError, ValueError):
                    continue
            for band in wanted:
                key = (lane, band)
                if key in seen:
                    continue
                seen.add(key)
                members.append((lane, band, mass))
    return members


def _standards_title(curve):
    """'Standards (ug)' — the unit only when it is printable ASCII (group names must be)."""
    unit = curve.get("unit")
    text = unit.strip() if isinstance(unit, str) else ""
    if text and text.isascii() and text.isprintable():
        return "Standards (%s)" % text
    return "Standards"


def _selected_bands(dens, groups, *, region=None):
    """The (lane, band) pairs the user groups drew, for `plot-curve`'s sample markers.

    `band is None` resolves to the same band `plot-bands` picks (largest flank area, ties to the
    lower index) or to `None` for a blank standard lane, which has no band.  A summed member keeps
    its canonical `'2+3'` key, matching `quant.json`'s `members[].band`.

    ep-3jv §5.2: in ROI mode (`region.mode == "roi"`, or a member naming `:roi`) the pair is
    `(lane, "roi")` — a continuous integral with no single band index; in `peaks` mode a member
    with no explicit band resolves to the canonical bands inside the ROI window (`"1+2+3"`, or an
    `int` when exactly one band is inside), matching `quant.json`'s `members[].band`.
    """
    key = "area_flank"
    roi_mode = isinstance(region, dict) and region.get("mode") == "roi"
    peaks_mode = isinstance(region, dict) and region.get("mode") == "peaks"
    by_no = {}
    for lane in dens.get("lanes") or []:
        if isinstance(lane, dict) and isinstance(lane.get("lane"), int) \
                and not isinstance(lane.get("lane"), bool):
            by_no[int(lane["lane"])] = lane
    roi_win = None
    if peaks_mode:
        try:
            roi_win = densitometry.resolve_region_window(
                region, calibration=(dens.get("source") or {}).get("calibration"),
                window=(dens.get("source") or {}).get("window"),
                y=next((ln.get("profile", {}).get("y_cm") for ln in (dens.get("lanes") or [])
                        if isinstance(ln, dict)), None))
        except (RuntimeError, ValueError):
            roi_win = None
    selected = []
    for _name, members in groups:
        for member in members:
            lane_no, band = int(member[0]), member[1]
            lane = by_no.get(lane_no)
            if lane is None:
                continue                       # plot_bands already refused an unknown lane
            bands = [b for b in (lane.get("bands") or []) if isinstance(b, dict)]
            roi_token = isinstance(band, str) and band.strip().lower() == "roi"
            if roi_token or (band is None and roi_mode):
                pair = (lane_no, "roi")
            elif band is not None:
                pair = (lane_no, band if isinstance(band, str) else int(band))
            elif peaks_mode and roi_win is not None:
                hits = sorted(entry.get("index") for entry in bands
                              if isinstance(entry.get("index"), int)
                              and not isinstance(entry.get("index"), bool)
                              and roi_win[0] - densitometry.FUZZ <= float(entry.get("y_cm", 0.0))
                              <= roi_win[1] + densitometry.FUZZ)
                if len(hits) == 1:
                    pair = (lane_no, hits[0])
                elif hits:
                    pair = (lane_no, "+".join(str(i) for i in hits))
                else:
                    pair = (lane_no, None)
            elif not bands:
                pair = (lane_no, None)         # a blank standard lane has no band to mark
            else:
                best = None
                for entry in bands:
                    idx = entry.get("index")
                    if not isinstance(idx, int) or isinstance(idx, bool):
                        continue
                    try:
                        area = float(entry.get(key))
                    except (TypeError, ValueError):
                        area = 0.0
                    rank = (area, -idx)
                    if best is None or rank > best[0]:
                        best = (rank, idx)
                pair = (lane_no, best[1] if best else None)
            if pair not in selected:
                selected.append(pair)
    return selected


def cmd_plot(args):
    """dens.json + curve.json (+ quant.json) → the band overlay AND the curve in one run."""
    from .. import plotting as dens_plot

    dens_path = os.path.abspath(args.dens)
    curve_path = os.path.abspath(args.curve)
    dens = densitometry.load_json(dens_path, densitometry.KIND)
    curve = densitometry.load_json(curve_path, dens_plot.CURVE_KIND)
    quant = None
    quant_path = None
    if args.quant is not None:
        quant_path = os.path.abspath(args.quant)
        quant = densitometry.load_json(quant_path, dens_plot.QUANT_KIND)
    bands_out = _bands_path(dens_path, args.bands_out)
    curve_out = _curve_png_path(curve_path, args.curve_out)
    if os.path.realpath(bands_out) == os.path.realpath(curve_out):
        raise ValueError("--bands-out 与 --curve-out 不能是同一个文件（%s）" % bands_out)
    sources = (dens_path, curve_path, quant_path)
    _refuse_overwrite(bands_out, sources)
    _refuse_overwrite(curve_out, sources)
    standards = (_standards_title(curve), _standards_members(curve))
    user_groups = [_parse_plot_group(text) for text in args.group] if args.group else []
    # ep-3jv §5.2: the band overlay follows the curve's actual mode so the two pictures agree —
    # a ROI/peaks curve draws the ROI view over its region; a classic band curve (or a dens with
    # no ROI at all) keeps the classic per-band view even when dens.json carries a ROI window.
    curve_region = curve.get("region") if isinstance(curve.get("region"), dict) else None
    plot_roi = curve_region if curve_region is not None else (
        False if isinstance(dens.get("roi"), dict) else None)
    # the overlay needs one trace per band; `_selected_bands` needs the combined (lane, "2+3") key
    bands_groups = [(title, _expand_plot_members(members)) for title, members in user_groups]
    if plot_roi:
        # ROI view: one continuous trace per lane, so per-band members (a peaks-mode standard
        # point, or a group listing several bands of one lane) collapse to one member per lane.
        standards = (standards[0], _roi_collapse_members(standards[1]))
        bands_groups = [(title, _roi_collapse_members(members))
                        for title, members in bands_groups]
    bands_w, bands_h = dens_plot.plot_bands(dens, bands_out, baseline="flank",
                                            cols=args.cols, width=args.width,
                                            groups=[standards] + bands_groups, roi=plot_roi)
    selected = None
    if user_groups and quant is not None:
        selected = _selected_bands(dens, user_groups, region=curve_region)
    curve_w, curve_h = dens_plot.plot_curve(curve, curve_out, quant=quant,
                                            width=args.curve_width, selected_bands=selected)
    print("[i] dens %s：%d 组 → %s（%dx%d 像素，baseline flank）"
          % (dens_path, 1 + len(user_groups), bands_out, bands_w, bands_h))
    print("[i] curve %s → %s（%dx%d 像素，fit %s）"
          % (curve_path, curve_out, curve_w, curve_h, curve.get("fit")))
    return 0


def _add_plot(actions):
    """`plot` — the band overlay and the curve of one document in a single command."""
    p = actions.add_parser("plot",
                           help="Render the band overlay and the standard curve in one run")
    p.add_argument("--dens", required=True, help="dens.json written by `measure`")
    p.add_argument("--curve", required=True, help="curve.json written by `curve`")
    p.add_argument("--quant", help="quant.json written by `quantify`: adds the sample squares")
    p.add_argument("--group", action="append", metavar="NAME=LANE[:BAND][@CONC],…",
                   help="extra overlay next to the automatic Standards group (repeatable); omit "
                        ":band to select by area, :2+3 overlays each summed band; a lane with no "
                        "detected band is a blank standard")
    p.add_argument("--cols", type=int, default=2,
                   help="columns in the band grid (default %(default)s)")
    p.add_argument("--width", type=int, default=1120,
                   help="band image width in pixels (default %(default)s)")
    p.add_argument("--curve-width", type=int, default=1020,
                   help="curve image width in pixels (default %(default)s)")
    p.add_argument("--bands-out", help="band PNG (default: <dens stem>.bands.png)")
    p.add_argument("--curve-out", help="curve PNG (default: <curve stem>.curve.png)")
    p.set_defaults(func=cmd_plot)


# ---------------------------------------------------------------- quantify

def _quant_out_path(curve, out):
    """quant.json output path (rulings R5 / R12): the chain suffix swapped, next to the curve.

    Mirrors `_curve_out_path`: `fig.curve.json` → `fig.quant.json` (the document stem carries the
    chain, NOT `fig.curve.quant.json`).  Falls back to dropping the final extension when the curve
    path does not end in `.curve.json` (`c.json` → `c.quant.json`).

    Same three refusals as the other chain writers: a directory target, a missing output directory,
    and (done by the caller through `_refuse_overwrite`) a target that is one of the files read.
    """
    if out is None:
        curve_abs = os.path.abspath(curve)
        if curve_abs.lower().endswith(densitometry.CURVE_SUFFIX):
            stem = curve_abs[:-len(densitometry.CURVE_SUFFIX)]
        else:
            stem = os.path.splitext(curve_abs)[0]
        target = stem + densitometry.QUANT_SUFFIX
    else:
        target = os.path.abspath(out)
    if os.path.isdir(target):
        raise ValueError("--out 指向的是目录 %s（要写文件路径）" % target)
    parent = os.path.dirname(target) or "."
    if not os.path.isdir(parent):
        raise ValueError("输出目录 %s 不存在（不自动创建，先建好它）" % parent)
    return target


def _report_md_path(quant_out, report_arg):
    """Markdown report output path: `<quant stem>.report.md` when `--report` has no value."""
    if report_arg is True:
        if quant_out.lower().endswith(densitometry.QUANT_SUFFIX):
            stem = quant_out[:-len(densitometry.QUANT_SUFFIX)]
        else:
            stem = os.path.splitext(quant_out)[0]
        target = stem + ".report.md"
    else:
        target = os.path.abspath(report_arg)
    if os.path.isdir(target):
        raise ValueError("--report 指向的是目录 %s（要写文件路径）" % target)
    parent = os.path.dirname(target) or "."
    if not os.path.isdir(parent):
        raise ValueError("报告输出目录 %s 不存在（不自动创建，先建好它）" % parent)
    return target


def cmd_quantify(args):
    """dens.json + curve.json + `--sample` → quant.json (+ optional `--report` .md)."""
    dens = densitometry.load_json(args.dens, densitometry.KIND)
    curve = densitometry.load_json(args.curve, densitometry.CURVE_KIND)
    out = _quant_out_path(args.curve, args.out)
    _refuse_overwrite(out, (args.dens, args.curve))
    samples = [densitometry.parse_sample(s) for s in args.sample]
    sample_band = densitometry.parse_sample_band(args.sample_band)
    drop_sample = densitometry.parse_drop_sample(args.drop_sample)
    region = _roi_flag_region(args)
    quant = densitometry.quantify(
        dens, curve, samples,
        sample_fit=args.sample_fit,
        drop_sample=drop_sample,
        sample_band=sample_band,
        load_cv=args.load_cv,
        accept_extrapolation=args.accept_extrapolation,
        dens_path=args.dens,
        curve_path=args.curve,
        mode=args.mode,
        region=region,
    )
    report_out = None
    if args.report is not None:
        report_out = _report_md_path(out, args.report)
        _refuse_overwrite(report_out, (args.dens, args.curve, out))
    densitometry.write_json(quant, out)
    if report_out is not None:
        with open(report_out, "w", encoding="utf-8") as fh:
            fh.write(densitometry.format_quant_report(quant, curve=curve))
    print(densitometry.format_quant(quant, curve=curve))
    print("[i] 写出 %s" % out)
    if report_out is not None:
        print("[i] 写出报告 %s" % report_out)
    return 0


def _add_quantify(actions):
    """`quantify` — series concentration quantification with sample_standard_ratio."""
    p = actions.add_parser("quantify",
                           help="Quantify sample series against the standard curve")
    p.add_argument("--dens", required=True, help="dens.json written by `measure`")
    p.add_argument("--curve", required=True, help="curve.json written by `curve`")
    p.add_argument("--out", help="quant.json path (default: fig.curve.json → fig.quant.json)")
    p.add_argument("--sample", action="append", required=True,
                   metavar="NAME=LANE[:BAND|:B1+B2][@RATIO],...",
                   help="sample series to quantify (repeatable); :B1+B2 sums those bands' areas, "
                        "@RATIO is sample_standard_ratio")
    p.add_argument("--sample-fit", "--fit", dest="sample_fit",
                   choices=list(densitometry.FITS), default="linear",
                   help="sample dilution series fit: linear (through-origin WLS, default), "
                        "power (2-param NLS), or log-log (log10-log10 OLS); alias: --fit")
    p.add_argument("--sample-band", metavar="LO,HI",
                   help="kDa window to pick the target band when :BAND is omitted, e.g. 55,80")
    p.add_argument("--drop-sample", action="append", default=[], metavar="LANES",
                   help="sample lane(s) to exclude from series merge (repeatable or comma-separated)")
    p.add_argument("--load-cv", type=float, metavar="PCT",
                   help="optional loading volume CV (%%) folded into common_pct")
    p.add_argument("--accept-extrapolation", action="store_true",
                   help="allow extrapolating sample bands outside the standard curve range (default: refuse)")
    p.add_argument("--report", nargs="?", const=True, default=None, metavar="PATH",
                   help="write standalone Markdown report (default: <out stem>.report.md)")
    p.add_argument("--mode", choices=list(densitometry.REGION_MODES), default="auto",
                   help="sample integration mode: auto (inherit the curve's region/mode, else band), "
                        "roi (continuous ROI integral), peaks (auto-merge the bands inside the "
                        "window), band (classic single-band selection; default %(default)s)")
    _add_roi_flags(p)
    p.set_defaults(func=cmd_quantify)


# ---------------------------------------------------------------- registration

def add_commands(sub):
    """Register `densitometry` (alias `dens`) with its action sub-parsers."""
    group = sub.add_parser("densitometry", aliases=["dens"],
                           help="Measure and quantify bands from a report v2 (offline)")
    actions = group.add_subparsers(dest="action", required=True)
    _add_measure(actions)
    _add_curve(actions)
    _add_plot(actions)
    _add_plot_bands(actions)
    _add_plot_curve(actions)
    _add_plot_quant(actions)
    _add_quantify(actions)
