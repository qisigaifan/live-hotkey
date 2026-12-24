"""obspclient.py — 与自研 fl_control.dll 插件的本地控制协议客户端。

协议：127.0.0.1:47821~47830，UTF-8 纯文本、每行一条命令。
    PING
    LIST
    SET<TAB><scene_index><TAB><item_id><TAB><0|1>
    TOGGLE<TAB><scene_index><TAB><item_id>
响应：
    OK / SCENE/ITEM/END / ERR...
"""

from __future__ import annotations

import socket
import threading
from dataclasses import dataclass
from typing import Iterable

DEFAULT_PORTS = tuple(range(47821, 47831))


class ObsControlError(Exception):
    pass


@dataclass(frozen=True)
class SceneItem:
    scene_index: int
    scene_name: str
    item_id: int
    visible: bool
    name: str

    @property
    def key(self) -> str:
        return self.name


@dataclass(frozen=True)
class Snapshot:
    scenes: dict[int, str]
    items: tuple[SceneItem, ...]

    def items_for_scene(self, scene_index: int) -> list[SceneItem]:
        return [it for it in self.items if it.scene_index == scene_index]


class ObsControlClient:
    def __init__(self, ports: Iterable[int] = DEFAULT_PORTS, timeout: float = 2.0):
        self.ports = tuple(ports)
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._buf = b""
        self._lock = threading.RLock()
        self.port: int | None = None

    # ------------------------------------------------------------ 连接
    @property
    def connected(self) -> bool:
        return self._sock is not None

    def close(self) -> None:
        with self._lock:
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
            self._sock = None
            self._buf = b""
            self.port = None

    def _connect_locked(self) -> None:
        self.close()
        last_err: Exception | None = None
        for port in self.ports:
            s = None
            try:
                s = socket.create_connection(("127.0.0.1", port), timeout=0.45)
                s.settimeout(self.timeout)
                self._sock = s
                self._buf = b""
                s.sendall(b"PING\n")
                line = self._readline_locked()
                if line.startswith("OK"):
                    self.port = port
                    return
            except (OSError, ObsControlError) as exc:
                last_err = exc
            try:
                if s is not None:
                    s.close()
            except OSError:
                pass
            self._sock = None
            self._buf = b""
        raise ObsControlError(
            "未找到直播助手控制插件（127.0.0.1:47821-47830）。"
            "请确认插件已加载，并重启过直播助手。"
        ) from last_err

    def _readline_locked(self) -> str:
        assert self._sock is not None
        while b"\n" not in self._buf:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise ObsControlError("控制插件连接已断开")
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        return line.rstrip(b"\r").decode("utf-8", "replace")

    # ------------------------------------------------------------ 请求
    def _request_once(self, cmd: str, multiline: bool) -> list[str]:
        if self._sock is None:
            self._connect_locked()
        assert self._sock is not None
        self._sock.sendall((cmd + "\n").encode("utf-8"))
        if multiline:
            lines: list[str] = []
            while True:
                line = self._readline_locked()
                if line == "END":
                    return lines
                if line.startswith("ERR"):
                    raise ObsControlError(line)
                lines.append(line)
        return [self._readline_locked()]

    def request(self, cmd: str, multiline: bool = False) -> list[str]:
        with self._lock:
            try:
                return self._request_once(cmd, multiline)
            except (OSError, ObsControlError):
                self.close()
                return self._request_once(cmd, multiline)

    # ------------------------------------------------------------ 命令
    def ping(self) -> bool:
        try:
            return bool(self.request("PING")[0].startswith("OK"))
        except (OSError, ObsControlError):
            return False

    def list_snapshot(self) -> Snapshot:
        lines = self.request("LIST", multiline=True)
        scenes: dict[int, str] = {}
        rows: list[tuple[int, int, bool, str]] = []
        for line in lines:
            if not line:
                continue
            parts = line.split("\t")
            if parts[0] == "SCENE" and len(parts) >= 3:
                try:
                    scenes[int(parts[1])] = "\t".join(parts[2:])
                except ValueError:
                    continue
            elif parts[0] == "ITEM" and len(parts) >= 5:
                try:
                    scenes_idx = int(parts[1])
                    item_id = int(parts[2])
                except ValueError:
                    continue
                rows.append((scenes_idx, item_id, parts[3] == "1", "\t".join(parts[4:])))
        items = tuple(
            SceneItem(
                scene_index=sidx,
                scene_name=scenes.get(sidx, f"场景{sidx + 1}"),
                item_id=iid,
                visible=vis,
                name=name,
            )
            for sidx, iid, vis, name in rows
        )
        return Snapshot(scenes=scenes, items=items)

    def set_visible(self, scene_index: int, item_id: int, visible: bool) -> bool:
        """幂等设置；返回插件确认后的状态。"""
        line = self.request(
            f"SET\t{scene_index}\t{item_id}\t{1 if visible else 0}"
        )[0]
        if not line.startswith("OK"):
            raise ObsControlError(line or "设置素材显示状态失败")
        parts = line.split("\t")
        return len(parts) >= 2 and parts[1] == "1"

    def toggle(self, scene_index: int, item_id: int) -> bool:
        line = self.request(f"TOGGLE\t{scene_index}\t{item_id}")[0]
        if not line.startswith("OK"):
            raise ObsControlError(line or "切换素材显示状态失败")
        parts = line.split("\t")
        return len(parts) >= 2 and parts[1] == "1"
