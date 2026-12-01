#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Opt-in acceptance run against the **installed** VectorCraft app (needs macOS + the app; not part of pytest).

    PYTHONPATH=src:. python3 -m tests.vectorcraft_native

It starts its own VectorCraft instance on a free port with an isolated profile and a random control token,
confined to a temporary directory, and never touches the instance the user has open. On that instance it runs
the public CLI end to end with a synthetic gel photo:

  1. `pipeline` from `init-canvas` to `export` produces the document, the Figure PNG and the MW report;
  2. the same command again leaves every output byte-for-byte and modification-time identical (0 changes);
  3. `export --canvas all` writes the four artboards;
  4. a lane separator dragged in the app survives `--entry=lane-label`; a moved Crop frame re-crops the
     Workbench; a same-named document open in another folder is never written;
  5. `export --canvas workbench --format json` followed by `import` of that snapshot changes nothing.

Run it after upgrading VectorCraft or changing `src/epcraft/vc/`.
"""
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from epcraft.vc import control, file
from tests.gel.test_marker_redetect import DPI, H_CM, LANES, MARK_PASS, PAD_CM, PPC, W_CM, gel_png, _marker_cfg


def _check(condition, message):
    if not condition:
        raise AssertionError(message)


def _free_port():
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        return reserve.getsockname()[1]


def _snapshot(paths):
    return [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths]


def _lanes(document):
    return file.lay_children(file.layer_by_name(document, "lanes"))


def verify(root, port, run):
    from epcraft.workflow.document import load_meta

    photo = root / "photo.png"
    doc = root / "result.vectorcraft"
    photo.write_bytes(gel_png(MARK_PASS, pad_cm=PAD_CM))
    preset = root / "preset.json"
    preset.write_text(json.dumps({"name": "synthetic", "width_cm": W_CM, "height_cm": H_CM, "lane_count": len(LANES),
                                  "lane_pitch_cm": W_CM / len(LANES), "trim_top_cm": 0, "trim_bottom_cm": 0}),
                      encoding="utf-8")
    markers = _marker_cfg(str(root / "test"))["path"]
    lanes = root / "lanes.json"
    lanes.write_text(json.dumps({"labels": ["M", "Sample A", "Sample B"], "marker_lanes": [1]}), encoding="utf-8")
    off = round(PAD_CM * PPC)
    rect = ",".join(str(v) for v in (off, off, off + round(W_CM * PPC), off + round(H_CM * PPC)))

    command = ("pipeline", photo, "--out", doc, "--gel-size", preset, "--markers", markers, "--lanes", lanes,
               "--dpi", DPI, "--rect", rect, "--no-rotate")
    run(*command)
    outputs = [doc, doc.with_suffix(".mw.json"), doc.with_suffix(".png")]
    _check(all(path.is_file() for path in outputs), "pipeline did not write the document, PNG and MW report")
    before = _snapshot(outputs)
    again = run(*command)
    _check(again.count("0 个改动") == 11, "second identical run is not a no-op:\n" + again)
    _check(_snapshot(outputs) == before, "second identical run changed an output file")

    run("export", doc, "--canvas", "all")
    for suffix in (".png", ".crop.png", ".workbench.png", ".profile.png"):
        output = doc.with_suffix(suffix)
        _check(output.is_file(), "export --canvas all did not write %s" % output.name)
        print("    %-22s %dx%d px at %.0f dpi" % ((output.name,) + control.png_info(output.read_bytes())))

    client = control.Client(port)
    other = root / "other"
    other.mkdir()
    unrelated = other / doc.name
    run("canvas", "init-canvas", unrelated)
    unrelated_before = unrelated.read_bytes()
    client.open(unrelated)
    client.execute("document.activate", {"index": 0})              # back on the first tab
    client.execute("object.move", {"ids": [_lanes(client.document_json())[1]["id"]], "dx": 1, "dy": 0})
    dragged = _lanes(client.document_json())
    run("pipeline", doc, "--entry=lane-label")
    _check(_lanes(client.document_json()) == dragged, "--entry=lane-label moved the dragged separator")

    crop_frame = file.lay_children(file.layer_by_name(client.document_json(), "crop"))[0]
    previous_seed = load_meta(client.document_json())["workbench_seed"]["frame_px"]
    client.execute("object.move", {"ids": [crop_frame["id"]], "dx": 3, "dy": 0})
    run("pipeline", doc, "--entry=crop-to-workbench")
    _check(load_meta(client.document_json())["workbench_seed"]["frame_px"] != previous_seed,
           "--entry=crop-to-workbench did not re-crop the moved frame")
    _check(unrelated.read_bytes() == unrelated_before, "a same-named document in another folder was written")

    run("export", doc, "--canvas", "workbench", "--format", "json")
    snapshot = doc.with_suffix(".workbench.json")
    document_before = doc.read_bytes()
    run("import", doc, "--canvas", "workbench", "--input", snapshot)
    _check(doc.read_bytes() == document_before, "importing the unchanged Workbench snapshot saved the document")


def main():
    if not os.path.isfile(control.app_exe()):
        print("VectorCraft is not installed at %s — run `epcraft doctor`." % control.APP)
        return 1
    with tempfile.TemporaryDirectory(prefix="epcraft-native-") as directory:
        root = Path(directory)
        port = _free_port()
        token = secrets.token_hex(32)
        pythonpath = os.pathsep.join(p for p in (os.environ.get("PYTHONPATH"), "src", ".") if p)
        env = dict(os.environ, PYTHONPATH=pythonpath, VECTORCRAFT_CONFIG_DIR=directory,
                   VECTORCRAFT_CONTROL_TOKEN=token)
        os.environ["VECTORCRAFT_CONTROL_TOKEN"] = token          # this process talks to the same instance

        def run(*args):
            """Run one `epcraft` command against the isolated instance → its stdout (shown only on failure)."""
            flags = [] if args[:2] == ("canvas", "init-canvas") else ["--port", str(port)]
            result = subprocess.run([sys.executable, "-m", "epcraft", *map(str, args), *flags], env=env,
                                    capture_output=True, text=True)
            if result.returncode:
                raise AssertionError("`epcraft %s` exited %d:\n%s\n%s" % (
                    " ".join(map(str, args[:2])), result.returncode, result.stdout[-3000:], result.stderr[-2000:]))
            return result.stdout

        with tempfile.TemporaryFile(mode="w+") as log:
            app = subprocess.Popen([control.app_exe(), "--safe-mode", "--control", str(port),
                                    "--automation-read-root", directory, "--automation-write-root", directory],
                                   env=env, stdout=log, stderr=log)
            try:
                for _ in range(100):
                    if control.listening(port) or app.poll() is not None:
                        break
                    time.sleep(0.1)
                _check(control.listening(port), "the isolated VectorCraft instance did not start (exit %r)" % app.poll())
                print("[i] VectorCraft %s on an isolated control port %d" % (control.app_version() or "?", port))
                verify(root, port, run)
            except AssertionError as error:
                print("[!] " + str(error))
                return 1
            finally:
                if app.poll() is None:
                    app.terminate()
                    app.wait(timeout=10)
    print("native VectorCraft acceptance passed: pipeline, no-op rerun, four artboards, resumption, tab isolation, "
          "workbench exchange")
    return 0


if __name__ == "__main__":
    sys.exit(main())
