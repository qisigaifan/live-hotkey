"""bridge.py — 纯标准库实现的 Node Inspector (Chrome DevTools Protocol) 最小客户端。

用于连接以 `--inspect=<port>` 启动的 Electron 直播伴侣主进程：
1. 在主进程里执行 JS（可用 `require`）；
2. 通过主进程的 `BrowserWindow.webContents.executeJavaScript` 在渲染进程里执行 JS。

仅使用本机回环 127.0.0.1，不依赖第三方库。
"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import urllib.request
from typing import Any


class InspectorError(Exception):
    """连接/执行失败。"""


class Inspector:
    """单个 inspector 端口的连接（懒连接，可重连）。"""

    def __init__(self, port: int, timeout: float = 4.0) -> None:
        self.port = int(port)
        self.timeout = float(timeout)
        self._sock: socket.socket | None = None
        self._buf = b""
        self._msg_id = 0

    # ------------------------------------------------------------ 基础
    @property
    def connected(self) -> bool:
        return self._sock is not None

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        self._sock = None
        self._buf = b""

    def _ws_url(self) -> str:
        url = f"http://127.0.0.1:{self.port}/json/list"
        try:
            with urllib.request.urlopen(url, timeout=min(1.5, self.timeout)) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001
            raise InspectorError(f"端口 {self.port} 拒绝连接：{exc}") from exc
        if not isinstance(data, list) or not data:
            raise InspectorError(f"端口 {self.port} 没有调试目标")
        ws = data[0].get("webSocketDebuggerUrl")
        if not ws:
            raise InspectorError(f"端口 {self.port} 没有 webSocketDebuggerUrl")
        return str(ws)

    def _connect(self) -> None:
        self.close()
        ws = self._ws_url()
        # ws://127.0.0.1:port/<path>
        rest = ws[len("ws://"):] if ws.startswith("ws://") else ws
        hostport, _, path = rest.partition("/")
        host = hostport.rsplit(":", 1)[0]
        port = int(hostport.rsplit(":", 1)[1]) if ":" in hostport else 80
        path = "/" + path
        s = socket.create_connection((host, port), timeout=self.timeout)
        s.settimeout(self.timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        # 不发送 Origin 头：Node inspector 会拒绝带 Origin 的请求
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        s.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                s.close()
                raise InspectorError("WebSocket 握手连接被关闭")
            buf += chunk
            if len(buf) > 65536:
                s.close()
                raise InspectorError("WebSocket 握手响应过长")
        head, _, tail = buf.partition(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status:
            s.close()
            raise InspectorError(f"WebSocket 握手失败：{status!r}")
        self._sock = s
        self._buf = tail

    # ------------------------------------------------------------ 帧
    def _send_text(self, text: str) -> None:
        assert self._sock is not None
        payload = text.encode("utf-8")
        header = bytearray()
        header.append(0x81)  # FIN + text
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _read_exact(self, n: int) -> bytes:
        assert self._sock is not None
        while len(self._buf) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise InspectorError("调试连接已断开")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _send_control(self, opcode: int, payload: bytes = b"") -> None:
        assert self._sock is not None
        mask = os.urandom(4)
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        else:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_text(self) -> str:
        chunks: list[bytes] = []
        while True:
            b0, b1 = self._read_exact(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                (length,) = struct.unpack(">H", self._read_exact(2))
            elif length == 127:
                (length,) = struct.unpack(">Q", self._read_exact(8))
            mask = self._read_exact(4) if masked else b""
            payload = self._read_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x9:  # ping
                self._send_control(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:  # close
                raise InspectorError("调试连接已被对端关闭")
            if opcode in (0x1, 0x2, 0x0):
                chunks.append(payload)
                if fin:
                    return b"".join(chunks).decode("utf-8", "replace")

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        for attempt in range(2):
            try:
                if self._sock is None:
                    self._connect()
                self._msg_id += 1
                mid = self._msg_id
                self._send_text(json.dumps({
                    "id": mid, "method": method, "params": params or {}
                }))
                while True:
                    msg = json.loads(self._recv_text())
                    if msg.get("id") == mid:
                        return msg
            except (OSError, InspectorError, ValueError) as exc:
                self.close()
                if attempt == 1:
                    if isinstance(exc, InspectorError):
                        raise
                    raise InspectorError(str(exc)) from exc
        raise InspectorError("调试调用失败")

    # ------------------------------------------------------------ 求值
    def evaluate(self, expression: str, *, await_promise: bool = True,
                 timeout: float | None = None) -> Any:
        old_timeout = self.timeout
        if timeout is not None:
            self.timeout = timeout
            if self._sock is not None:
                try:
                    self._sock.settimeout(timeout)
                except OSError:
                    pass
        try:
            msg = self.call("Runtime.evaluate", {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
                "includeCommandLineAPI": True,
            })
        finally:
            if timeout is not None:
                self.timeout = old_timeout
        res = msg.get("result", {})
        if "exceptionDetails" in res:
            exc = res["exceptionDetails"]
            text = exc.get("exception", {}).get("description") or exc.get("text") or "脚本执行异常"
            raise InspectorError(str(text).splitlines()[0][:300])
        value = res.get("result", {}).get("value")
        if value is None and res.get("result", {}).get("type") == "undefined":
            return None
        return value

    def process_info(self) -> dict[str, Any]:
        raw = self.evaluate(
            "JSON.stringify({exe: process.execPath || '', pid: process.pid, versions: process.versions})",
            await_promise=False,
        )
        try:
            return json.loads(raw)
        except Exception as exc:  # noqa: BLE001
            raise InspectorError(f"无法识别调试目标：{raw!r}") from exc

    def eval_in_window(self, js: str, url_contains: str = "",
                       title_contains: str = "") -> Any:
        """在主进程查找匹配的 BrowserWindow，并在其渲染进程执行 js。"""
        cond_parts: list[str] = []
        if url_contains:
            cond_parts.append(f"u.indexOf({json.dumps(url_contains)}) !== -1")
        if title_contains:
            cond_parts.append(f"t.indexOf({json.dumps(title_contains)}) !== -1")
        cond = " || ".join(cond_parts) or "true"
        expr = (
            "(async () => {"
            "  const wins = require('electron').BrowserWindow.getAllWindows();"
            "  let w = null;"
            "  for (const x of wins) {"
            "    try {"
            "      const u = x.webContents.getURL() || '';"
            "      const t = x.getTitle() || '';"
            f"      if ({cond}) {{ w = x; break; }}"
            "    } catch (e) {}"
            "  }"
            "  if (!w) return JSON.stringify({__bridge_err__: 'no_window'});"
            "  try {"
            f"    const r = await w.webContents.executeJavaScript({json.dumps(js)}, true);"
            "    return typeof r === 'string' ? r : JSON.stringify(r);"
            "  } catch (e) {"
            "    return JSON.stringify({__bridge_err__: String(e && e.message || e)});"
            "  }"
            "})()"
        )
        raw = self.evaluate(expr)
        if isinstance(raw, str) and raw.startswith("{"):
            try:
                data = json.loads(raw)
            except ValueError:
                return raw
            if isinstance(data, dict) and "__bridge_err__" in data:
                code = data["__bridge_err__"]
                if code == "no_window":
                    raise InspectorError("NO_WINDOW")
                raise InspectorError(str(code))
            return raw
        return raw


def discover(ports: list[int] | tuple[int, ...], exe_name: str,
             timeout: float = 1.0) -> Inspector | None:
    """在端口范围内找到属于指定 exe 的 inspector，返回已连接的 Inspector。"""
    target = exe_name.lower()
    for port in ports:
        ins = Inspector(port, timeout=timeout + 2.0)
        try:
            info = ins.process_info()
        except Exception:  # noqa: BLE001
            ins.close()
            continue
        exe = os.path.basename(str(info.get("exe", ""))).lower()
        if exe == target:
            return ins
        ins.close()
    return None
