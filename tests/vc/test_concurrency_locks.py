#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_concurrency_locks：多 agent 并行的文件锁 / 端口锁 / 多实例端口解析。

全部用真实子进程（`subprocess`）+ 临时 `EPCRAFT_LOCK_DIR`，不碰用户正在运行的
VectorCraft，也不启动任何 app：connect 的测试把 `_popen` / `listening` 全换成假的。

覆盖：
1. 不同 `.vectorcraft` 真并行；
2. 同一文件严格串行、不丢更新；
3. 可重入 + 进程 `os._exit` 崩溃后内核自动放锁；
4. 等锁超时报错里带持锁 PID；
5. 同端口串行、不同端口并行；
6. `uncontrolled_app_running` / `connect` 判重 / 端口环境变量 / `pick_free_port` / `launch --new`；
7. `undo_group` 期间端口锁确实被持有，正常退出与异常回滚后立即释放。
"""
import json
import os
import socket
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from epcraft.cli import canvas as canvas_cli
from epcraft.cli import gel_photo
from epcraft.vc import control as vc_control
from epcraft.vc import locks


ROOT = Path(__file__).resolve().parents[2]
SRC = str(ROOT / "src")


# ---------------------------------------------------------------- 子进程小工具

def _env(lock_dir):
    return dict(os.environ, PYTHONPATH=SRC, EPCRAFT_LOCK_DIR=str(lock_dir))


def _spawn(code, lock_dir, *args):
    return subprocess.Popen([sys.executable, "-c", code, *args], cwd=str(ROOT),
                            env=_env(lock_dir), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)


def _hold(lock_dir, doc, marker, seconds=10.0):
    return subprocess.Popen([sys.executable, "-c", HOLD % seconds, str(doc), str(marker)],
                            cwd=str(ROOT), env=_env(lock_dir),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _wait_for(path, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if os.path.exists(path):
            return
        time.sleep(0.005)
    raise AssertionError("子进程没有在 %.1fs 内创建标记文件 %s" % (timeout, path))


HOLD = """
import os, sys, time
from epcraft.vc import locks
path = sys.argv[1]
marker = sys.argv[2]
with locks.document_lock(path):
    open(marker, "w").write(str(os.getpid()))
    time.sleep(%r)
"""


# ---------------------------------------------------------------- 1. 不同文件真并行

def test_different_files_run_in_parallel(tmp_path, monkeypatch):
    lock_dir = tmp_path / "locks"
    monkeypatch.setenv("EPCRAFT_LOCK_DIR", str(lock_dir))
    a, b = tmp_path / "a.vectorcraft", tmp_path / "b.vectorcraft"
    code = ("import sys, time\n"
            "from epcraft.vc import locks\n"
            "with locks.document_lock(sys.argv[1]):\n"
            "    time.sleep(0.4)\n"
            "print('done')\n")
    started = time.time()
    pa = subprocess.Popen([sys.executable, "-c", code, str(a)], cwd=str(ROOT), env=_env(lock_dir),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    pb = subprocess.Popen([sys.executable, "-c", code, str(b)], cwd=str(ROOT), env=_env(lock_dir),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    for proc in (pa, pb):
        out, err = proc.communicate(timeout=30)
        assert proc.returncode == 0, (out, err)
    elapsed = time.time() - started
    assert elapsed < 0.75, "不同文件被互相阻塞了（%.2fs）" % elapsed
    # 锁文件保留（不 unlink，否则后来者会绕过锁）
    assert len(list(lock_dir.glob("doc-*.lock"))) == 2


# ---------------------------------------------------------------- 2. 同一文件串行、不丢更新

def test_same_file_serializes_without_lost_updates(tmp_path, monkeypatch):
    lock_dir = tmp_path / "locks"
    monkeypatch.setenv("EPCRAFT_LOCK_DIR", str(lock_dir))
    doc = tmp_path / "shared.vectorcraft"
    doc.write_text("0", encoding="utf-8")
    log = tmp_path / "intervals.jsonl"
    code = """
import json, os, sys, time
from epcraft.vc import locks
doc, log = sys.argv[1], sys.argv[2]
for _ in range(5):
    with locks.document_lock(doc):
        t0 = time.time()
        n = int(open(doc).read() or 0)
        time.sleep(0.02)
        open(doc, "w").write(str(n + 1))
        t1 = time.time()
        with open(log, "a") as out:
            out.write(json.dumps({"pid": os.getpid(), "t0": t0, "t1": t1}) + "\\n")
"""
    procs = [subprocess.Popen([sys.executable, "-c", code, str(doc), str(log)],
                              cwd=str(ROOT), env=_env(lock_dir),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for _ in range(2)]
    for proc in procs:
        out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, (out, err)
    assert int(doc.read_text()) == 10, "丢失更新：最终计数不是 10"
    rows = [json.loads(line) for line in log.read_text().splitlines() if line.strip()]
    assert len(rows) == 10
    rows.sort(key=lambda row: row["t0"])
    for prev, nxt in zip(rows, rows[1:]):
        assert nxt["t0"] >= prev["t1"] - 1e-3, "两个进程的互斥区间重叠了：%r / %r" % (prev, nxt)


# ---------------------------------------------------------------- 3. 可重入 + 崩溃自动释放

def test_reentrant_nested_locks(tmp_path, monkeypatch):
    lock_dir = tmp_path / "locks"
    monkeypatch.setenv("EPCRAFT_LOCK_DIR", str(lock_dir))
    doc = tmp_path / "x.vectorcraft"
    with locks.document_lock(doc):
        with locks.document_lock(doc):
            with locks.port_lock(7797):
                with locks.port_lock(7797):
                    assert len(locks._HELD) == 2
    assert locks._HELD == {}, "引用计数/释放有残留：%r" % (locks._HELD,)
    # 锁文件留着（不 unlink 是 flock 的正确用法）
    assert (lock_dir / ("doc-%s.lock" % locks.hashlib.sha256(
        str(doc.resolve()).encode()).hexdigest()[:24])).exists()
    assert (lock_dir / "port-7797.lock").exists()


def test_crash_releases_lock(tmp_path, monkeypatch):
    lock_dir = tmp_path / "locks"
    monkeypatch.setenv("EPCRAFT_LOCK_DIR", str(lock_dir))
    doc, marker = tmp_path / "crash.vectorcraft", tmp_path / "ready"
    code = ("import os, sys\n"
            "from epcraft.vc import locks\n"
            "with locks.document_lock(sys.argv[1]):\n"
            "    open(sys.argv[2], 'w').write(str(os.getpid()))\n"
            "    os._exit(1)\n")
    proc = _spawn(code, lock_dir, str(doc), str(marker))
    _wait_for(marker)
    proc.wait(timeout=10)
    started = time.time()
    with locks.document_lock(doc, timeout=5):
        pass
    assert time.time() - started < 2.0, "持锁进程崩溃后没有立即放锁"


# ---------------------------------------------------------------- 4. 超时报错带 PID

def test_timeout_reports_holder_pid(tmp_path, monkeypatch):
    lock_dir = tmp_path / "locks"
    monkeypatch.setenv("EPCRAFT_LOCK_DIR", str(lock_dir))
    doc, marker = tmp_path / "busy.vectorcraft", tmp_path / "holder"
    proc = _hold(lock_dir, doc, marker)
    try:
        _wait_for(marker)
        holder = int(marker.read_text())
        started = time.time()
        with pytest.raises(locks.LockTimeoutError) as caught:
            with locks.document_lock(doc, timeout=0.3):
                pass
        assert str(holder) in str(caught.value), caught.value
        assert "document" in str(caught.value) and "EPCRAFT_LOCK_TIMEOUT" in str(caught.value)
        assert time.time() - started < 2.0
    finally:
        proc.kill()
        proc.wait()


def test_env_timeout_override(tmp_path, monkeypatch):
    lock_dir = tmp_path / "locks"
    monkeypatch.setenv("EPCRAFT_LOCK_DIR", str(lock_dir))
    doc, marker = tmp_path / "busy2.vectorcraft", tmp_path / "holder2"
    proc = _hold(lock_dir, doc, marker)
    try:
        _wait_for(marker)
        monkeypatch.setenv("EPCRAFT_LOCK_TIMEOUT", "0.2")
        started = time.time()
        with pytest.raises(locks.LockTimeoutError):
            with locks.document_lock(doc):
                pass
        assert time.time() - started < 2.0
    finally:
        proc.kill()
        proc.wait()


# ---------------------------------------------------------------- 5. 端口锁

def test_port_lock_same_port_serial_different_parallel(tmp_path, monkeypatch):
    lock_dir = tmp_path / "locks"
    monkeypatch.setenv("EPCRAFT_LOCK_DIR", str(lock_dir))
    code = ("import sys, time\n"
            "from epcraft.vc import locks\n"
            "with locks.port_lock(int(sys.argv[1])):\n"
            "    time.sleep(0.35)\n")

    def run_pair(first, second):
        t0 = time.time()
        procs = [subprocess.Popen([sys.executable, "-c", code, str(port)], cwd=str(ROOT),
                                  env=_env(lock_dir), stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)
                 for port in (first, second)]
        for proc in procs:
            out, err = proc.communicate(timeout=30)
            assert proc.returncode == 0, (out, err)
        return time.time() - t0

    serial = run_pair(7797, 7797)
    assert serial >= 0.65, "同端口没有排队（%.2fs）" % serial
    parallel = run_pair(7798, 7799)
    assert parallel < serial - 0.2, "不同端口被互相阻塞了（并行 %.2fs vs 串行 %.2fs）" % (parallel, serial)


# ---------------------------------------------------------------- 6. 多实例判重与端口解析

class _PS:
    def __init__(self, lines):
        self.returncode = 0
        self.stdout = "\n".join(lines) + "\n"
        self.stderr = ""


def _fake_ps(lines):
    return lambda *a, **k: _PS(lines)


def test_uncontrolled_app_running_detects_only_control_less(monkeypatch):
    monkeypatch.setattr(vc_control.subprocess, "run", _fake_ps([
        "/Applications/VectorCraft.app/Contents/MacOS/VectorCraft --control 7797",
        "python3 -m epcraft launch",
    ]))
    assert vc_control.uncontrolled_app_running() is False

    monkeypatch.setattr(vc_control.subprocess, "run", _fake_ps([
        "/Applications/VectorCraft.app/Contents/MacOS/VectorCraft --control 7797",
        "/Applications/VectorCraft.app/Contents/MacOS/VectorCraft /tmp/a.vectorcraft",
    ]))
    assert vc_control.uncontrolled_app_running() is True

    def broken(*args, **kwargs):
        raise FileNotFoundError("ps")
    monkeypatch.setattr(vc_control.subprocess, "run", broken)
    monkeypatch.setattr(vc_control, "app_running", lambda: True)
    assert vc_control.uncontrolled_app_running() is True


def test_default_port_env_priority(monkeypatch):
    for name in ("EPCRAFT_PORT", "VECTORCRAFT_CONTROL_PORT"):
        monkeypatch.delenv(name, raising=False)
    assert vc_control.default_port() == vc_control.DEFAULT_PORT == 7797

    monkeypatch.setenv("VECTORCRAFT_CONTROL_PORT", "7801")
    assert vc_control.default_port() == 7801
    monkeypatch.setenv("EPCRAFT_PORT", "7802")
    assert vc_control.default_port() == 7802

    monkeypatch.setenv("EPCRAFT_PORT", "abc")
    with pytest.raises(vc_control.VCError) as caught:
        vc_control.default_port()
    assert "EPCRAFT_PORT" in str(caught.value)
    monkeypatch.setenv("EPCRAFT_PORT", "70000")
    with pytest.raises(vc_control.VCError):
        vc_control.default_port()


def test_invalid_env_port_is_clean_cli_error(monkeypatch, capsys):
    monkeypatch.delenv("VECTORCRAFT_CONTROL_PORT", raising=False)
    monkeypatch.setenv("EPCRAFT_PORT", "nope")
    rc = gel_photo.main(["doctor"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "EPCRAFT_PORT" in err and "Traceback" not in err


def test_pick_free_port_skips_listening(monkeypatch):
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    busy = server.getsockname()[1]
    try:
        monkeypatch.setattr(vc_control, "listening", lambda p: p == busy)
        picked = vc_control.pick_free_port(busy)
        assert picked > busy
    finally:
        server.close()


def test_connect_allows_second_instance_on_other_port(tmp_path, monkeypatch):
    monkeypatch.setenv("EPCRAFT_LOCK_DIR", str(tmp_path / "locks"))
    calls = []

    class _Running:
        def __init__(self):
            self.n = 0

        def __call__(self, port):
            self.n += 1
            return self.n > 1

    monkeypatch.setattr(vc_control, "listening", _Running())
    monkeypatch.setattr(vc_control, "app_version", lambda app=None: None)
    monkeypatch.setattr(vc_control, "app_exe", lambda app=None: sys.executable)

    def fake_popen(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return object()

    client, launched = vc_control.connect(7803, _running=lambda: False, _popen=fake_popen)
    assert launched is True and client.port == 7803
    assert calls and calls[0][0][1:3] == ["--control", "7803"]


def test_connect_refuses_control_less_instance(tmp_path, monkeypatch):
    monkeypatch.setenv("EPCRAFT_LOCK_DIR", str(tmp_path / "locks"))
    monkeypatch.setattr(vc_control, "listening", lambda port: False)

    def should_not_launch(*a, **k):
        raise AssertionError("有未受控实例时不该启动第二个")

    with pytest.raises(vc_control.VCError) as caught:
        vc_control.connect(7804, _running=lambda: True, _popen=should_not_launch)
    assert "7804" in str(caught.value) and "--control" in str(caught.value)


def test_launch_new_parsing_and_port_choice(monkeypatch, capsys):
    ap = gel_photo.build_parser(canvas=True)
    args = ap.parse_args(["launch", "--new"])
    assert args.new is True
    assert args.port == vc_control.default_port()
    assert getattr(args, "port_explicit", False) is False

    args = ap.parse_args(["launch", "--new", "--port", "7810"])
    assert args.new is True and args.port == 7810 and args.port_explicit is True

    chosen = []
    monkeypatch.setattr(canvas_cli.vc_control, "pick_free_port", lambda start=None: 7820)

    class _FakeClient:
        port = 7820

        def call(self, method, params=None):
            return {}

    def fake_connect(port, path=None, launch=True):
        chosen.append(port)
        return _FakeClient(), True

    monkeypatch.setattr(canvas_cli.vc_control, "connect", fake_connect)
    rc = args.func(ap.parse_args(["launch", "--new"]))
    assert rc == 0 and chosen == [7820]
    out = capsys.readouterr().out
    assert "7820" in out and "export EPCRAFT_PORT=7820" in out


# ---------------------------------------------------------------- 7. undo_group 端口锁

class _FakeControl(socketserver.StreamRequestHandler):
    def handle(self):
        for raw in self.rfile:
            try:
                request = json.loads(raw)
            except ValueError:
                break
            method = request.get("method")
            params = request.get("params") or {}
            self.server.methods.append(params.get("command") if method == "engine.execute" else method)
            reply = {"ok": True, "result": {}}
            self.wfile.write((json.dumps(reply) + "\n").encode("utf-8"))
            self.wfile.flush()


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def _try_port_lock(port, timeout, results):
    try:
        with locks.port_lock(port, timeout=timeout):
            results.append("acquired")
    except locks.LockTimeoutError:
        results.append("timeout")


def test_undo_group_holds_port_lock_and_releases(tmp_path, monkeypatch):
    monkeypatch.setenv("EPCRAFT_LOCK_DIR", str(tmp_path / "locks"))
    server = _Server(("127.0.0.1", 0), _FakeControl)
    server.methods = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        client = vc_control.Client(port, timeout=5)
        results = []
        with client.undo_group("test"):
            attempt = threading.Thread(target=_try_port_lock, args=(port, 0.3, results))
            attempt.start()
            attempt.join(timeout=5)
            assert results == ["timeout"], "undo_group 期间端口锁没有被持有：%r" % results
        assert server.methods[-2:] == ["edit.undoGroup.begin", "edit.undoGroup.end"]

        # 正常退出后立刻可拿
        with locks.port_lock(port, timeout=2):
            pass

        # 异常 → cancel 回滚，锁也立刻释放
        with pytest.raises(RuntimeError):
            with client.undo_group("boom"):
                raise RuntimeError("boom")
        assert "edit.undoGroup.end" in server.methods
        with locks.port_lock(port, timeout=2):
            pass
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
