#!/usr/bin/env python3
"""bus.py — 一条常驻的 NDJSON 通道，连到 baritone-ctl mod。

复用 bot-mcp/server.py 的 SSH 隧道代码（`_ensure_tunnel`），不另写一套。
与 server.op() 的区别：保持长连接 + 线程锁，快环 4Hz 轮询不用每次握手。

安全边界也在这里落地（硬拦截第一道）：
  * 只允许白名单 op
  * 任何以 "/" 开头的聊天/命令，命中命令黑名单（tp/give/setblock/kill…）直接抛 UnsafeOp
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

BOT_MCP_DIR = os.environ.get("BOT_MCP_DIR", os.path.expanduser("~/shelf/tools/bot-mcp"))
if BOT_MCP_DIR not in sys.path:
    sys.path.insert(0, BOT_MCP_DIR)

SOCK = os.environ.get("BOT_SOCK", "/tmp/bot-mcp.sock")
REMOTE_SOCK = os.environ.get("BOT_REMOTE_SOCK", "/tmp/baritone-ctl.sock")
SSH_TARGET = os.environ.get("BOT_SSH_TARGET", "YOUR_SSH_HOST")
TIMEOUT = float(os.environ.get("BOT_TIMEOUT", "40"))

# mod 实现了的 op（见 Ops.java 的 switch）。不在表里的一律不发。
SAFE_OPS = {
    "state", "block", "blocks", "inventory", "chatlog",
    "goto", "follow", "path", "stop_path",
    "look", "use", "click", "switch_slot", "craft", "chop_tree",
    "chat", "command", "screen", "connect", "respawn", "quit",
}

# 明确禁止的服务器命令（设计 §5）。聊天内容本身不受限，只拦 "/" 开头的命令。
DENY_COMMANDS = {
    "tp", "teleport", "give", "setblock", "fill", "clone", "kill", "summon",
    "gamemode", "op", "deop", "ban", "ban-ip", "pardon", "kick", "effect",
    "enchant", "xp", "clear", "damage", "attribute", "whitelist", "difficulty",
    "setworldspawn", "worldborder", "forceload", "spreadplayers", "ride",
}


class UnsafeOp(RuntimeError):
    """大脑试图发一个被硬拦截的 op / 命令。"""


class BusError(RuntimeError):
    """socket / 隧道 / mod 不在线。"""

    def __init__(self, msg: str, offline: bool = False):
        super().__init__(msg)
        self.offline = offline


def assert_safe(payload: Dict[str, Any]) -> None:
    op = str(payload.get("op", ""))
    if op not in SAFE_OPS:
        raise UnsafeOp("op 不在白名单: %r" % op)
    if op in ("chat", "command"):
        text = str(payload.get("text", "")).strip()
        if text.startswith("/"):
            cmd = text[1:].split()[0].lower() if len(text) > 1 else ""
            if cmd in DENY_COMMANDS:
                raise UnsafeOp("命令被硬拦截: /%s" % cmd)


def _ensure_tunnel() -> None:
    import server  # bot-mcp/server.py
    server._ensure_tunnel()


class Bus:
    """线程安全的长连接 bus。"""

    def __init__(self, sock: str = SOCK, timeout: float = TIMEOUT):
        self.sock_path = sock
        self.timeout = timeout
        self._sock: Optional[socket.socket] = None
        self._file = None
        self._lock = threading.RLock()
        self._id = 0
        self.reconnects = 0

    # -- connection ---------------------------------------------------------
    def _open(self) -> None:
        _ensure_tunnel()
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(self.timeout)
        s.connect(self.sock_path)
        f = s.makefile("r")
        hello = f.readline()
        if not hello:
            s.close()
            raise BusError("mod 没有发 hello（客户端在跑吗？）", offline=True)
        try:
            h = json.loads(hello)
            if h.get("type") != "hello":
                raise ValueError("unexpected hello")
        except Exception:
            s.close()
            raise BusError("hello 不是 JSON: %r" % hello[:80], offline=True)
        self._sock, self._file = s, f

    def _close(self) -> None:
        try:
            if self._file:
                self._file.close()
        except Exception:
            pass
        try:
            if self._sock:
                self._sock.close()
        except Exception:
            pass
        self._sock = self._file = None

    def close(self) -> None:
        with self._lock:
            self._close()

    # -- round trip ---------------------------------------------------------
    def op(self, payload: Dict[str, Any], timeout: Optional[float] = None) -> Dict[str, Any]:
        assert_safe(payload)
        with self._lock:
            last: Optional[Exception] = None
            for attempt in (0, 1):
                try:
                    if self._sock is None:
                        self._open()
                    self._id += 1
                    body = dict(payload)
                    body.setdefault("id", self._id)
                    self._sock.settimeout(timeout or self.timeout)
                    self._sock.sendall((json.dumps(body) + "\n").encode())
                    line = self._file.readline()
                    if not line:
                        raise OSError("mod 关闭了连接")
                    return json.loads(line)
                except UnsafeOp:
                    raise
                except (OSError, ValueError) as e:
                    last = e
                    self._close()
                    if attempt == 0:
                        time.sleep(0.5)
            raise BusError("%s: %s" % (type(last).__name__, last), offline=True)

    def wait_online(self, timeout_s: float = 60.0, poll_s: float = 2.0) -> bool:
        """客户端重启（另一个子代理在改 mod）时耐心等，不当成 bug。"""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                st = self.op({"op": "state"}, timeout=8)
                if st.get("online"):
                    return True
            except BusError:
                pass
            time.sleep(poll_s)
        return False

    # -- sugar --------------------------------------------------------------
    def state(self) -> Dict[str, Any]:
        return self.op({"op": "state"})

    def chop_state(self) -> Dict[str, Any]:
        return (self.state().get("chop") or {})

    def block(self, pos: Sequence[float]) -> Dict[str, Any]:
        return self.op({"op": "block", "pos": [int(pos[0]), int(pos[1]), int(pos[2])]})

    def blocks(self, center: Sequence[float], radius: int = 8,
               contains: Optional[str] = None, limit: int = 512) -> List[Dict[str, Any]]:
        payload: Dict[str, Any] = {
            "op": "blocks",
            "pos": [int(center[0]), int(center[1]), int(center[2])],
            "radius": int(radius),
            "limit": int(limit),
        }
        if contains:
            payload["contains"] = contains
        return self.op(payload).get("blocks") or []

    def inventory(self) -> Dict[str, Any]:
        return self.op({"op": "inventory"})

    def chatlog(self, limit: int = 50, since: int = -1) -> Dict[str, Any]:
        return self.op({"op": "chatlog", "limit": max(1, min(500, limit)), "since": since})

    def stop_path(self) -> None:
        try:
            self.op({"op": "stop_path"}, timeout=8)
        except BusError:
            pass
