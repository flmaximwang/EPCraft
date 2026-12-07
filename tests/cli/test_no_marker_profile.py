"""Tests for no-marker profile mode (--no-marker / ep-meta.no_marker)."""
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from epcraft import densitometry
from epcraft.figure import figure, workbench, workbench_io
from epcraft.gel import mw, profiles
from epcraft.vc import control, file as vc_file
from epcraft.workflow import document
from ..gel.test_marker_redetect import (
    DPI, H_CM, LANES, MARK_PASS, PAD_CM, W_CM, _marker_cfg, gel_png,
)
from .test_pipeline import _Tabs, _cli, _run


def _synthetic_lanes():
    bounds = [(0.3, 1.7), (1.7, 3.1), (3.1, 4.5)]
    return [
        {"left_cm": a, "right_cm": b,
         "left_points": [[a, 0.0], [a, H_CM]],
         "right_points": [[b, 0.0], [b, H_CM]],
         "trimmed": False, "warped": False}
        for a, b in bounds
    ]


def _no_marker_model():
    return {
        "gel": {"width_cm": W_CM, "height_cm": H_CM},
        "lanes": _synthetic_lanes(),
        "bands": [],
        "marker_lane": None,
        "meta": {"no_marker": True, "marker_lane": None, "marker_labels": [],
                 "lane_names": ["S1", "S2", "S3"]},
    }


def _build_doc(model, png):
    builder = vc_file.new_doc("test")
    layers = {name: vc_file.add_layer(builder, name, pr, vis, lck, col)
              for name, pr, vis, lck, col in workbench.LAYERS}
    w, h = vc_file.png_size(png)
    key, _, _ = vc_file.add_image(builder, png)
    workbench.add_workbench(builder, layers, model, key, w, h, 0.0)
    return builder["top"]["document"]


def test_core_no_marker_model_analyze_format_and_figure():
    model = _no_marker_model()
    assert workbench.validate(model) == []

    # Without no_marker flag, marker_lane=None is still rejected
    normal_missing = dict(model, meta={"lane_names": ["S1", "S2", "S3"]})
    assert any("找不到 marker 泳道" in e for e in workbench.validate(normal_missing))

    # Even with no_marker=True, non-empty bands with marker_lane=None is rejected
    bad_bands = dict(model, bands=[{"mw": 50.0, "y_cm": 1.0}])
    assert any("找不到 marker 泳道" in e for e in workbench.validate(bad_bands))

    png = gel_png(MARK_PASS, pad_cm=0.0)
    rep = profiles.analyze(model, png, ["S1", "S2", "S3"])
    assert rep["calibration"]["marker_lane"] is None
    assert rep["calibration"]["points"] == []
    assert len(rep["lanes"]) == len(LANES)
    assert all(ln["marker"] is False for ln in rep["lanes"])
    assert all(ln["band_source"] == "called" for ln in rep["lanes"])
    assert all(len(ln["profile"]["ink"]) > 10 for ln in rep["lanes"])
    assert all(b["mw_kda"] is None for ln in rep["lanes"] for b in ln["bands"])
    assert any("无 marker 模式" in n for n in rep["notes"])

    text = mw.format_report_v2(rep)
    assert "无 marker 模式" in text
    assert "超出 marker 范围" not in text
    assert "y=" in text

    # Build a document and verify workbench.from_document + figure.plan_sync (stack & strips)
    doc = _build_doc(model, png)
    back, _notes = workbench.from_document(doc)
    assert back["marker_lane"] is None
    assert back["bands"] == []
    assert back["meta"].get("no_marker") is True

    for layout in ("stack", "strips"):
        ops, _meta = figure.plan_sync(doc, back, rep, layout=layout, png=png)
        assert any(op.get("layer") == "profiles" for op in ops), layout

    # Densitometry can consume the generated no-marker report directly
    with tempfile.TemporaryDirectory() as directory:
        rep_path = Path(directory) / "gel.mw.json"
        mw.write_v2(rep, str(rep_path))
        dens = densitometry.measure(densitometry.load_report(str(rep_path)))
        assert dens["source"]["marker_lane"] is None
        assert len(dens["lanes"]) == len(LANES)


def test_workbench_io_no_marker_roundtrip():
    model = _no_marker_model()
    png = gel_png(MARK_PASS, pad_cm=0.0)
    doc = _build_doc(model, png)

    exported = workbench_io.build_export(doc, model)
    assert exported["marker_lane"] is None
    assert exported["bands"] == []

    clean = workbench_io.validate_export(exported, model)
    assert clean["marker_lane"] is None
    assert clean["bands"] == []

    bad = dict(exported, bands=[{"mw": 50.0, "y_cm": 1.0}])
    try:
        workbench_io.validate_export(bad, model)
        assert False, "expected ValueError for marker_lane=None with non-empty bands"
    except Exception as exc:
        assert "marker_lane 为 null 时 bands 必须为空" in str(exc)

    ops, merged, _lines, _warns = workbench_io.plan_import(doc, model, clean)
    assert merged.get("no_marker") is True
    assert merged.get("marker_lane") is None


def test_cli_no_marker_conflicts_and_missing_hint():
    with tempfile.TemporaryDirectory() as directory, \
            patch.object(control, "listening", return_value=False), \
            patch.object(control, "connect", side_effect=AssertionError("unexpected connect")):
        photo = Path(directory) / "photo.png"
        photo.write_bytes(gel_png(MARK_PASS, pad_cm=PAD_CM))
        markers = _marker_cfg(str(Path(directory) / "test"))["path"]

        for extra in (("--markers", markers), ("--preset", "1"), ("--lane", "1")):
            status, _, errors = _cli("pipeline", photo, "--no-marker", *extra)
            assert status == 2 and "--no-marker 不能与" in errors, (extra, errors)


def test_step_by_step_no_marker_to_profile_and_switch_back():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        photo = root / "photo.png"
        photo.write_bytes(gel_png(MARK_PASS, pad_cm=PAD_CM))
        preset = root / "gel.json"
        preset.write_text(json.dumps({
            "name": "synthetic", "width_cm": W_CM, "height_cm": H_CM,
            "lane_count": len(LANES), "lane_pitch_cm": W_CM / len(LANES),
        }), encoding="utf-8")
        lanes_cfg = root / "lanes.json"
        lanes_cfg.write_text(json.dumps({"labels": ["S1", "S2", "S3"]}), encoding="utf-8")
        markers = _marker_cfg(str(root / "test"))["path"]
        doc = root / "gel.vectorcraft"

        tabs = _Tabs()
        with patch.object(control, "listening", return_value=True), \
                patch.object(control, "Client", return_value=tabs):
            _run("canvas", "init-canvas", doc, "--dpi", DPI)
            tabs.open(str(doc))
            _run("canvas", "img-to-crop", photo, "--doc", doc, "--gel-size", preset, "--dpi", DPI)
            _run("crop", "detect", doc)

            # Without --markers and without --no-marker: fails with helpful hint
            status, _, errors = _cli("canvas", "crop-to-lanes", doc, "--lanes", lanes_cfg)
            assert status == 2 and "--no-marker" in errors, errors

            # Conflict check on crop-to-lanes
            status, _, errors = _cli("canvas", "crop-to-lanes", doc, "--no-marker", "--markers", markers)
            assert status == 2 and "--no-marker 不能与" in errors, errors

            # Enter no-marker mode
            out = _run("canvas", "crop-to-lanes", doc, "--no-marker", "--lanes", lanes_cfg)
            assert "无 marker 模式" in out
            meta = document.load_meta(document.load_builder(str(doc)))
            assert meta.get("no_marker") is True
            assert meta.get("marker_lane") is None
            assert "marker_config" not in meta

            # Re-running crop-to-lanes without repeating --no-marker stays in no-marker mode
            _run("canvas", "crop-to-lanes", doc)
            _run("lanes", "lane-label", doc)
            _run("canvas", "lanes-to-transform", doc)

            # marker-band-detect without --markers refuses with guidance
            status, _, errors = _cli("transform", "marker-band-detect", doc)
            assert status == 2 and "无 marker 模式" in errors, errors

            # Directly transform-to-profile (skipping marker-band-detect and transform-to-figure)
            out_prof = _run("canvas", "transform-to-profile", doc)
            assert "marker band 线不是在当前映射上检的" not in out_prof
            mw_json = root / "gel.mw.json"
            assert mw_json.is_file()
            rep = json.loads(mw_json.read_text(encoding="utf-8"))
            assert rep["calibration"]["marker_lane"] is None
            assert rep["calibration"]["points"] == []
            assert len(rep["lanes"]) == len(LANES)
            assert all(not ln["marker"] for ln in rep["lanes"])
            assert all(len(ln["profile"]["ink"]) > 10 for ln in rep["lanes"])

            # Export profile PNG directly
            out_exp = _run("export", doc, "--canvas", "profile")
            assert "marker band 线不是在当前映射上检的" not in out_exp
            assert (root / "gel.profile.png").is_file()

            # sample-band-detect + transform-to-figure + export figure also work cleanly
            out_sb = _run("transform", "sample-band-detect", doc)
            assert "marker band 线不是在当前映射上检的" not in out_sb
            out_fig = _run("canvas", "transform-to-figure", doc)
            assert "marker band 线不是在当前映射上检的" not in out_fig
            _run("canvas", "transform-to-profile", doc)
            out_exp_fig = _run("export", doc, "--canvas", "figure")
            assert "marker band 线不是在当前映射上检的" not in out_exp_fig
            assert (root / "gel.png").is_file()

            # Explicitly passing --markers to marker-band-detect switches back to marker mode
            _run("transform", "marker-band-detect", doc, "--markers", markers, "--lane", "1")
            meta_after = document.load_meta(document.load_builder(str(doc)))
            assert not meta_after.get("no_marker")
            assert meta_after.get("marker_lane") == 1


def test_pipeline_no_marker_and_resume():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        photo = root / "photo.png"
        photo.write_bytes(gel_png(MARK_PASS, pad_cm=PAD_CM))
        preset = root / "gel.json"
        preset.write_text(json.dumps({
            "name": "synthetic", "width_cm": W_CM, "height_cm": H_CM,
            "lane_count": len(LANES), "lane_pitch_cm": W_CM / len(LANES),
        }), encoding="utf-8")
        lanes_cfg = root / "lanes.json"
        lanes_cfg.write_text(json.dumps({"labels": ["BSA1", "BSA2", "Sample"]}), encoding="utf-8")
        doc = root / "nomk.vectorcraft"

        tabs = _Tabs()
        with patch.object(control, "listening", return_value=True), \
                patch.object(control, "Client", return_value=tabs):
            out = _run(
                "pipeline", photo, "--out", doc, "--dpi", DPI,
                "--gel-size", preset, "--lanes", lanes_cfg,
                "--no-marker", "--profiles", "strips",
            )
            assert "跳过 marker-band-detect" in out
            assert "marker band 线不是在当前映射上检的" not in out
            mw_json = root / "nomk.mw.json"
            assert mw_json.is_file()
            rep = json.loads(mw_json.read_text(encoding="utf-8"))
            assert rep["calibration"]["marker_lane"] is None
            assert rep["calibration"]["points"] == []
            assert [ln["label"] for ln in rep["lanes"]] == ["BSA1", "BSA2", "Sample"]

            # Resume from lanes-to-transform WITHOUT repeating --no-marker: still skips marker-band-detect
            out_resume = _run("pipeline", doc, "--entry", "lanes-to-transform")
            assert "跳过 marker-band-detect" in out_resume
            assert "marker band 线不是在当前映射上检的" not in out_resume
