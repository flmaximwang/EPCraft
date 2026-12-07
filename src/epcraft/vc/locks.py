#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨进程锁：`.vectorcraft` 文件级锁与 VectorCraft 控制端口级锁（纯标准库）。

    document_lock(path, timeout=None)   同一份文档的读-改-写全周期互斥
    port_lock(port, timeout=None)       同一个控制口上的前台焦点操作互斥

做法是 `fcntl.flock(fd, LOCK_EX)`：锁跟着打开的文件描述走，进程崩溃（甚至
`os._exit`）时内核自动释放，不会留下僵尸锁。锁文件**从不 unlink** —— unlink
会让后来者打开新 inode，绕过仍在旧 inode 上的锁。

同一进程、同一线程可重入（`_HELD` 引用计数）：`commit_document` 里套
`prepare_write`、`port_lock` 里套 `undo_group` 都不会把自己锁死。不同线程
各拿各的 fd，仍然真正互斥。

固定加锁顺序：**先 `document_lock(path)`，再 `port_lock(port)`**。反向加锁会
在「A 持端口等文件、B 持文件等端口」时死锁。

等锁超过 1 秒会打印一行持锁者提示（只打印一次）；默认 60 秒超时，可用
`EPCRAFT_LOCK_TIMEOUT` 调大。
"""
import errno
import fcntl
import hashlib
import json
import os
import threading
import time
from pathlib import Path

DEFAULT_TIMEOUT = 60.0
POLL_INTERVAL = 0.05
NOTICE_AFTER = 1.0

# (锁文件绝对路径, 线程 ident) → [fd, 嵌套层数]
_HELD = {}
_HELD_LOCK = threading.Lock()


class LockTimeoutError(RuntimeError):
    """等锁超时（消息里写清锁类型、目标、持锁 PID 和怎么调大超时）。"""


def lock_dir():
    """锁目录；`EPCRAFT_LOCK_DIR` 可覆盖（测试用来隔离），不存在就建。"""
    raw = os.environ.get("EPCRAFT_LOCK_DIR")
    base = Path(raw).expanduser() if raw else Path.home() / "Library" / "Caches" / "EPCraft" / "locks"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _timeout(value):
    if value is not None:
        return float(value)
    env = os.environ.get("EPCRAFT_LOCK_TIMEOUT")
    if env:
        try:
            parsed = float(env)
        except ValueError:
            return DEFAULT_TIMEOUT
        if parsed > 0:
            return parsed
    return DEFAULT_TIMEOUT


def document_lock(path, timeout=None):
    """锁住一份 `.vectorcraft` 的读-改-写全周期。

    锁文件按 `realpath` 的 sha256 前 24 位命名：软链、`..`、相对路径都落到同一把锁。
    """
    real = os.path.realpath(os.path.abspath(path))
    tag = hashlib.sha256(real.encode("utf-8")).hexdigest()[:24]
    return _HeldLock(lock_dir() / ("doc-%s.lock" % tag), "document", real, timeout)


def port_lock(port, timeout=None):
    """锁住一个控制端口上的前台焦点操作（切 tab / 存盘 / 导出 / undo 事务）。"""
    number = int(port)
    return _HeldLock(lock_dir() / ("port-%d.lock" % number), "port", str(number), timeout)


def _holder_pid(fd):
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 4096)
        return int(json.loads(raw.decode("utf-8")).get("pid"))
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _write_holder(fd, kind, target):
    payload = json.dumps({"pid": os.getpid(), "kind": kind, "target": target,
                          "since": time.time()}, ensure_ascii=False).encode("utf-8")
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, payload)


def _notice(kind, target, pid):
    holder = "PID %d" % pid if pid else "PID 未知"
    print("[i] 等待 %s 锁（%s，当前由 %s 持有）…" % (kind, target, holder), flush=True)


class _HeldLock:
    def __init__(self, path, kind, target, timeout):
        self.path = Path(path)
        self.kind = kind
        self.target = target
        self.timeout = _timeout(timeout)

    def __enter__(self):
        key = (str(self.path), threading.get_ident())
        with _HELD_LOCK:
            entry = _HELD.get(key)
            if entry is not None:
                entry[1] += 1
                return self
        fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o644)
        started = time.time()
        noticed = False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN):
                    os.close(fd)
                    raise
            elapsed = time.time() - started
            if not noticed and elapsed >= NOTICE_AFTER:
                noticed = True
                _notice(self.kind, self.target, _holder_pid(fd))
            if elapsed >= self.timeout:
                pid = _holder_pid(fd)
                os.close(fd)
                holder = "PID %d" % pid if pid else "PID 未知"
                raise LockTimeoutError(
                    "等待 %s 锁（%s，当前由 %s 持有）超过 %.1f 秒；"
                    "需要等更久请设 EPCRAFT_LOCK_TIMEOUT=<秒数>"
                    % (self.kind, self.target, holder, self.timeout))
            time.sleep(POLL_INTERVAL)
        try:
            _write_holder(fd, self.kind, self.target)
        except OSError:
            pass
        with _HELD_LOCK:
            _HELD[key] = [fd, 1]
        return self

    def __exit__(self, exc_type, exc, tb):
        key = (str(self.path), threading.get_ident())
        with _HELD_LOCK:
            entry = _HELD.get(key)
            if entry is None:                      # 理论上不会发生：别把别人的锁放开
                return False
            entry[1] -= 1
            if entry[1] > 0:
                return False
            _HELD.pop(key, None)
            fd = entry[0]
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)                           # 锁文件故意不删（见模块说明）
        return False
