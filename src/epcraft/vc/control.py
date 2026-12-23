#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VectorCraft 控制口客户端（`--control <port>`）。纯 stdlib。

协议：TCP 上一行一个 JSON 请求 `{"id","method","params"}`，回一行 `{"ok","result"|"error"}`。
0.25 每个连接先发 `auth`。文档编辑走 `engine.execute`，桌面文件操作走 `app.*`。
实测依据与坑见 references/vectorcraft.md §2–§3：
- 没带 `--control` 的普通 VectorCraft 实例连不上，但**不挡路**：`connect(..., launch=True)` 会在目标端口上
  另起一个带 `--control <port>` 的受控实例与它并存（不替用户关原窗口，不丢未存改动）；已有别的
  `--control <端口>` 实例同样可以多开。`--control <port>` 与 `--control=<port>` 两种写法都认。
- 控制口的前台焦点操作（启动握手、undo_group、prepare/commit、live 读取、export_png）都在
  `locks.port_lock(port)` 里，同端口排队、不同端口并行；文件锁永远先于端口锁。
- 打开文件可能弹对话框（缺链接等），不关掉后续调用全卡 → open() 后先 clear_dialogs()。
- 保存返回时文件可能还没写完 → 轮询到「比请求新且能解析」。
- 导出 {artboard, ppi} 只出一个画板，app 自己写 pHYs。
- command.batch 全有或全无；undo_group() 把多步并成一个撤销步，出错 cancel 回滚。
"""
import contextlib
import itertools
import json
import os
import plistlib
import secrets
import socket
import struct
import subprocess
import tempfile
import time
from pathlib import Path

from . import file as vc_file
from . import locks


DEFAULT_PORT = 7797
APP = os.environ.get("VECTORCRAFT_APP", "/Applications/VectorCraft.app")
SUPPORTED = ("0.14.", "0.25.")
_ids = itertools.count(1)


def _token_cache(port):
    return Path.home() / "Library" / "Caches" / "EPCraft" / f"control-{port}.token"


def _configured_token(port):
    token = os.environ.get("VECTORCRAFT_CONTROL_TOKEN")
    if token:
        return token.strip()
    explicit = os.environ.get("VECTORCRAFT_CONTROL_TOKEN_FILE")
    config = os.environ.get("VECTORCRAFT_CONFIG_DIR")
    native = Path(config) if config else Path.home() / "Library" / "Application Support" / "VectorCraft"
    paths = [Path(explicit)] if explicit else [_token_cache(port), native / f"control-{port}.token"]
    for path in paths:
        try:
            token = path.read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            continue
        if token:
            return token
    return None


def _launch_token(port):
    """Persist the token for subsequent EPCraft invocations. File creation defaults to mode 0600."""
    path = _token_cache(port)
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(32)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as out:
        out.write(token + "\n")
        temp_path = out.name
    try:
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
    return token


class VCError(RuntimeError):
    """控制口或 app 报的错（消息里写清楚用户该做什么）。"""


# ---------------------------------------------------------------- app 与端口

def default_port():
    """默认控制端口：`EPCRAFT_PORT` > `VECTORCRAFT_CONTROL_PORT` > `DEFAULT_PORT`。

    显式 `--port` 由调用方先判断，不会走到这里。环境变量给了非正整数 → 清晰报错。
    """
    port = env_port()
    return DEFAULT_PORT if port is None else port


def env_port():
    """环境变量指定的控制端口（`EPCRAFT_PORT` > `VECTORCRAFT_CONTROL_PORT`）；都没给 → None。

    给了值但不是 1–65535 的整数 → `VCError`（消息带变量名与原值，与 `default_port()` 同文案）。
    """
    for name in ("EPCRAFT_PORT", "VECTORCRAFT_CONTROL_PORT"):
        raw = (os.environ.get(name) or "").strip()
        if not raw:
            continue
        try:
            port = int(raw)
        except ValueError:
            raise VCError("%s=%r 不是整数；要 1–65535 的端口号" % (name, raw)) from None
        if not 1 <= port <= 65535:
            raise VCError("%s=%r 不是有效端口；要 1–65535" % (name, raw))
        return port
    return None


def pick_free_port(start=None, limit=200):
    """从 `start`（默认 DEFAULT_PORT+1）起找第一个本机没在用的端口。

    判定：没人监听，并且真能 `bind` 到 `127.0.0.1`（只听 127.0.0.1 的实例也算占用）。
    """
    first = int(start) if start is not None else DEFAULT_PORT + 1
    if not 1 <= first <= 65535:
        raise VCError("起始端口 %d 不合法；要 1–65535" % first)
    for port in range(first, min(first + int(limit), 65536)):
        if listening(port):
            continue
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind(("127.0.0.1", port))
        except OSError:
            continue
        return port
    raise VCError("从 %d 起连续 %d 个端口都被占用，找不到空闲控制口；可显式指定 --port" % (first, limit))


def app_exe(app=APP):
    return os.path.join(app, "Contents", "MacOS", "VectorCraft")


def app_version(app=APP):
    """Info.plist 里的版本号；没装 → None。"""
    plist = os.path.join(app, "Contents", "Info.plist")
    if not os.path.isfile(plist):
        return None
    with open(plist, "rb") as f:
        return plistlib.load(f).get("CFBundleShortVersionString")


def version_ok(ver):
    return bool(ver) and ver.startswith(SUPPORTED)


def listening(port, host="127.0.0.1"):
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def app_running():
    """有没有 VectorCraft 进程在跑（不管带没带 --control）。"""
    try:
        return subprocess.run(["pgrep", "-x", "VectorCraft"], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0
    except FileNotFoundError:
        return False


def _control_port_of(args):
    """解析一个 VectorCraft 进程的 argv 里 `--control` 指定的端口；没带 / 值非法 → None。

    支持 `--control <port>` 与 `--control=<port>` 两种写法；值必须是 1–65535 的整数。
    """
    for i, arg in enumerate(args):
        if arg == "--control":
            raw = args[i + 1] if i + 1 < len(args) else None
        elif arg.startswith("--control="):
            raw = arg.split("=", 1)[1]
        else:
            continue
        try:
            port = int(raw)
        except (TypeError, ValueError):
            return None
        return port if 1 <= port <= 65535 else None
    return None


def _has_control_arg(args):
    """argv 里是否出现 `--control` 旗标（`--control <port>` 或 `--control=<port>` 任一种写法）。"""
    return any(arg == "--control" or arg.startswith("--control=") for arg in args)


def _vectorcraft_processes():
    """`ps -ax -o args=` 里所有 VectorCraft 进程的 argv 列表；`ps` 不可用/失败 → None。"""
    try:
        result = subprocess.run(["ps", "-ax", "-o", "args="], capture_output=True, text=True,
                                timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    procs = []
    for line in (result.stdout or "").splitlines():
        args = line.split()
        if not args:
            continue
        if os.path.basename(args[0]) != "VectorCraft":
            continue
        procs.append(args)
    return procs


def uncontrolled_app_running():
    """有没有**没带 `--control`** 的 VectorCraft 在跑。

    `--control <port>` 与 `--control=<port>` 两种写法都算带控制口。未受控实例不再挡路：
    `connect(..., launch=True)` 会在目标端口另起受控实例与它并存。
    `ps` 不可用时保守回退到 `app_running()`。
    """
    procs = _vectorcraft_processes()
    if procs is None:
        return app_running()
    for args in procs:
        if not _has_control_arg(args):
            return True
    return False


def controlled_app_ports(verify_listening=True):
    """正在跑的受控 VectorCraft 实例的控制端口（升序、去重）。

    识别 `--control <port>` 与 `--control=<port>`；`verify_listening=True` 时再用 `listening(port)` 过滤
    （防残留/僵尸参数）。`ps` 不可用/失败 → `[]`（不报错，由上层按「无受控实例」处理）。
    """
    procs = _vectorcraft_processes()
    if not procs:
        return []
    ports = set()
    for args in procs:
        port = _control_port_of(args)
        if port is not None:
            ports.add(port)
    found = sorted(ports)
    if verify_listening:
        found = [port for port in found if listening(port)]
    return found


def connect(port=None, path=None, launch=True, wait=30.0, app=APP,
            require_new=False, _running=None, _popen=subprocess.Popen):
    """→ (Client, 是否本次启动)。端口上有实例就复用；没有就（launch 时）带 --control 起一个。

    整个「查监听 → 写 token → 启动 → 等监听」都在 `port_lock(port)` 里：
    两个 agent 同时启动同一端口时只有一个会真正拉起 app，另一个等它起来后直接复用，
    不会互相覆写 `control-<port>.token`。

    `require_new=True`（`epcraft launch --new`）要求端口未在监听：已在监听 → 抛 `VCError`，不复用；
    在 `port_lock(port)` 内原子校验，同端口并发 `--new` 只有一个能启动。

    已有**未带 --control** 的 VectorCraft 或别的受控实例在跑都不挡新开：不替用户关原窗口（不丢未存改动），
    直接在目标端口另起受控实例与它们并存。`_running` 仅为兼容旧调用点保留，已不参与判定。
    """
    port = default_port() if port is None else int(port)
    with locks.port_lock(port):
        c = Client(port)
        if listening(port):
            if require_new:
                raise VCError("端口 %d 上已有 VectorCraft 控制口在监听；--new 需要未使用的端口"
                              "（换一个 --port，或去掉 --new 复用 %d）" % (port, port))
            return c, False
        if not launch:
            raise VCError("端口 %d 上没有 VectorCraft 控制口；先运行：\n  %s --control %d <文件>"
                          % (port, app_exe(app), port))
        exe = app_exe(app)
        if not os.path.isfile(exe):
            raise VCError("找不到 VectorCraft（%s）。安装后运行 `epcraft doctor` 检查环境。" % app)
        cmd = [exe, "--control", str(port)] + ([os.path.abspath(path)] if path else [])
        launch_options = {}
        version = app_version(app)
        if version and not version.startswith("0.14."):
            token = os.environ.get("VECTORCRAFT_CONTROL_TOKEN") or os.environ.get("VECTORCRAFT_CONTROL_TOKEN_FILE")
            if not token:
                launch_options["env"] = dict(os.environ, VECTORCRAFT_CONTROL_TOKEN=_launch_token(port))
        _popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, **launch_options)
        t_end = time.time() + wait
        while time.time() < t_end:
            if listening(port):
                return c, True
            time.sleep(0.25)
        raise VCError("启动了 VectorCraft，但 %.0f 秒内端口 %d 没有开始监听" % (wait, port))


# ---------------------------------------------------------------- 客户端

class Client:
    def __init__(self, port=DEFAULT_PORT, host="127.0.0.1", timeout=120.0):
        self.port, self.host, self.timeout = port, host, timeout
        self._auth_required = None

    @staticmethod
    def _exchange(stream, method, params):
        req = {"id": next(_ids), "method": method, "params": params or {}}
        stream.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
        stream.flush()
        buf = stream.readline()
        if not buf.strip():
            raise VCError("VectorCraft 控制口对 %s 回了空包（app 可能已退出）" % method)
        try:
            return json.loads(buf)
        except ValueError:
            raise VCError("VectorCraft 控制口对 %s 回了非 JSON" % method) from None

    def _request(self, method, params, authenticate):
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
                with sock.makefile("rwb") as stream:
                    if authenticate:
                        token = _configured_token(self.port)
                        if not token or not self._exchange(stream, "auth", {"token": token}).get("ok"):
                            raise VCError("VectorCraft 控制口 %d 需要认证。请设置 VECTORCRAFT_CONTROL_TOKEN_FILE "
                                          "或 VECTORCRAFT_CONTROL_TOKEN，或退出后用 epcraft launch 启动。" % self.port)
                    return self._exchange(stream, method, params)
        except socket.timeout:
            raise VCError("VectorCraft 控制口 %.0f 秒没回 %s（可能有对话框挡着：看一眼 app 窗口）"
                          % (self.timeout, method)) from None
        except OSError as error:
            raise VCError("连不上 VectorCraft 控制口 %s:%d（%s）" % (self.host, self.port, error)) from error

    def call(self, method, params=None):
        """当前版本每条连接先认证。旧版本直接接收命令。"""
        reply = self._request(method, params, self._auth_required)
        if not self._auth_required and reply.get("error") == "authentication required":
            # The server rejected the first request before dispatch. It is safe to send it after auth.
            self._auth_required = True
            reply = self._request(method, params, True)
        elif self._auth_required is None:
            self._auth_required = False
        if not reply.get("ok"):
            raise VCError("%s 失败：%s" % (method, reply.get("error")))
        return reply.get("result")

    def _host_call(self, action, legacy_command, params):
        if self._auth_required is None:
            self.call("ui.inspect")
        if self._auth_required:
            return self.call("app." + action, params)
        return self.execute(legacy_command, params)

    def execute(self, command, params=None):
        try:
            return self.call("engine.execute", {"command": command, "params": params or {}})
        except VCError as e:
            raise VCError(str(e).replace("engine.execute", command, 1))

    def document_json(self):
        return self.execute("document.json")

    def inspect(self, depth=0):
        return self.execute("document.inspect", {"depth": depth})

    def dialog(self):
        ui = self.call("ui.inspect") or {}
        return (ui.get("ui") or {}).get("dialog")

    def clear_dialogs(self, tries=6):
        """关掉挡路的对话框（最多 tries 次）。返回关掉的对话框 kind 列表。"""
        closed = []
        for _ in range(tries):
            d = self.dialog()
            if not d:
                return closed
            closed.append(d.get("kind"))
            self.call("ui.dialog.cancel")
        if self.dialog():
            raise VCError("关了 %d 次对话框还有（%s），请在 VectorCraft 里手动处理" % (tries, closed[-1]))
        return closed

    def open(self, path):
        """打开文件并清对话框。返回 file.open 的结果（含 warnings）。"""
        r = self._host_call("open", "file.open", {"path": os.path.abspath(path)}) or {}
        self.clear_dialogs()
        return r

    def save(self, path, timeout=60.0):
        """存为 .vectorcraft，轮询到文件比请求新且能被 vc_file 解析。返回解析结果 (top, blobs)。"""
        path = os.path.abspath(path)
        before = _mtime_ns(path)
        self._host_call("save", "document.save", {"path": path})
        return _poll(path, before, timeout, lambda data: vc_file.loads(data, path), "存盘")

    def export_png(self, path, artboard, dpi, background="white", timeout=60.0):
        """导出第 artboard 个画板为 PNG（ppi=dpi）。核对：比请求新、是 PNG、pHYs = dpi、
        像素尺寸 = 画板 pt × dpi/72（±1 px）。返回 (宽, 高, dpi)。

        整个 inspect → export → 轮询过程持有 `port_lock(self.port)`：同端口的其他 agent
        不会在导出中途把活动标签页切走。
        """
        path = os.path.abspath(path)
        with locks.port_lock(self.port):
            abs_ = (self.inspect(0) or {}).get("artboards") or []
            if not 0 <= artboard < len(abs_):
                raise VCError("文档只有 %d 个画板，没有第 %d 个" % (len(abs_), artboard))
            ab = abs_[artboard]
            before = _mtime_ns(path)
            self._host_call("export", "document.export",
                            {"path": path, "format": "png", "artboard": artboard, "ppi": dpi, "background": background})
            w, h, got = _poll(path, before, timeout, png_info, "导出")
            if got is None or abs(got - dpi) > 0.5:
                raise VCError("导出的 PNG dpi 不对：要 %s，pHYs 是 %s（%s）" % (dpi, got, path))
            ew, eh = ab["width"] * dpi / 72.0, ab["height"] * dpi / 72.0
            if abs(w - ew) > 1 or abs(h - eh) > 1:
                raise VCError("导出的 PNG 尺寸 %dx%d 与画板 %r 在 %s dpi 下的 %.0fx%.0f 不符"
                              % (w, h, ab.get("name"), dpi, ew, eh))
            return w, h, got

    def batch(self, commands, label="epcraft"):
        """command.batch：全有或全无、一个撤销步。commands = [(command, params), …]。"""
        return self.execute("command.batch", {"label": label, "commands": [
            {"command": c, "params": p or {}} for c, p in commands]})

    @contextlib.contextmanager
    def undo_group(self, label="epcraft sync"):
        """with 块里的编辑并成一个撤销步；块里抛错 → cancel（回滚）再把错抛出去。

        整段持有 `port_lock(self.port)`（直到 `undoGroup.end`）：sync / lane_targets 的多步
        RPC 期间，同端口的其他进程不会把活动标签页切走。
        """
        with locks.port_lock(self.port):
            self.execute("edit.undoGroup.begin", {"label": label})
            try:
                yield self
            except BaseException:
                with contextlib.suppress(VCError):      # 回滚失败也要抛原来的错
                    self.execute("edit.undoGroup.end", {"cancel": True})
                raise
            self.execute("edit.undoGroup.end", {})

    def quit(self):
        """退出 app（有未存文档时 app 会弹存盘询问，不在这里替用户回答）。"""
        return self.call("app.quit")


# ---------------------------------------------------------------- PNG / 轮询

def png_info(data):
    """PNG 字节 → (宽, 高, dpi 或 None)。dpi 从 pHYs（单位=米）换算。"""
    w, h = vc_file.png_size(data)
    i = 8
    while i + 8 <= len(data):
        n, tag = struct.unpack(">I4s", data[i:i + 8])
        if tag == b"pHYs" and n == 9:
            ppx, _ppy, unit = struct.unpack(">IIB", data[i + 8:i + 17])
            return w, h, (ppx * 0.0254 if unit == 1 else None)
        if tag in (b"IDAT", b"IEND"):
            break
        i += 12 + n
    return w, h, None


def _mtime_ns(path):
    try:
        return os.stat(path).st_mtime_ns
    except FileNotFoundError:
        return -1


def _poll(path, before, timeout, parse, what):
    """等 path 比 before 新、非空、parse(bytes) 不抛错；超时报错。返回 parse 的结果。"""
    t_end = time.time() + timeout
    last = None
    while True:
        if _mtime_ns(path) > before:
            try:
                with open(path, "rb") as f:
                    data = f.read()
                if data:
                    return parse(data)
            except (RuntimeError, ValueError, OSError) as e:
                last = e
        if time.time() >= t_end:
            raise VCError("%s %.0f 秒内没有得到完整文件：%s%s"
                          % (what, timeout, path, "（最后一次：%s）" % last if last else ""))
        time.sleep(0.05)
