"""platforms.py — 三个直播平台的控制适配器（视频号 / 快手 / 小红书）。

统一接口：
    adapter.list_snapshot() -> Snapshot
    adapter.set_visible(scene_key, item_id, visible) -> bool
    adapter.close()

- 视频号：内置 OBS 插件 fl_control.dll（本地 TCP 文本协议）。
- 快手直播伴侣 / 小红书直播助手：Electron 应用，需以 `--inspect=<port>` 启动，
  通过 Node Inspector 在主进程/渲染进程执行脚本读取素材并切换显隐。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import bridge
from obspclient import ObsControlClient, ObsControlError

KS_PROC = "kwailive.exe"
XHS_PROC = "xhs-live-helper.exe"
KS_PORTS = tuple(range(47921, 47926))
XHS_PORTS = tuple(range(47931, 47936))

PLATFORM_ORDER = ("wx", "ks", "xhs")
PLATFORM_TITLE = {"wx": "视频号", "ks": "快手", "xhs": "小红书"}


class AdapterError(Exception):
    """平台控制失败（带用户可读信息）。"""


class UnavailableError(AdapterError):
    """平台未以可控方式运行。code: not_running / not_managed / no_window / not_ready"""

    def __init__(self, message: str, code: str = "not_running") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class SceneInfo:
    key: str
    name: str
    order: int = 0


@dataclass(frozen=True)
class ItemInfo:
    scene_key: str
    item_id: str
    name: str
    visible: bool

    @property
    def key(self) -> str:
        return self.item_id


@dataclass(frozen=True)
class Snapshot:
    scenes: tuple[SceneInfo, ...]
    items: tuple[ItemInfo, ...]

    def scene_map(self) -> dict[str, SceneInfo]:
        return {s.key: s for s in self.scenes}

    def items_for_scene(self, scene_key: str) -> list[ItemInfo]:
        return [it for it in self.items if it.scene_key == scene_key]


# ====================================================================== 视频号
class WxAdapter:
    key = "wx"
    title = "视频号"
    managed_launch = False

    def __init__(self) -> None:
        self.client = ObsControlClient()
        self.port: int | None = None

    def list_snapshot(self) -> Snapshot:
        try:
            snap = self.client.list_snapshot()
        except (ObsControlError, OSError) as exc:
            raise AdapterError(str(exc)) from exc
        self.port = self.client.port
        scenes = tuple(
            SceneInfo(key=str(idx), name=name, order=idx)
            for idx, name in sorted(snap.scenes.items())
        )
        items: list[ItemInfo] = []
        for idx, _name in sorted(snap.scenes.items()):
            # OBS 的枚举顺序与直播助手「画面源」列表的显示顺序相反，反转以保持一致
            for it in reversed(snap.items_for_scene(idx)):
                items.append(ItemInfo(
                    scene_key=str(idx),
                    item_id=str(it.item_id),
                    name=it.name,
                    visible=bool(it.visible),
                ))
        return Snapshot(scenes=scenes, items=tuple(items))

    def set_visible(self, scene_key: str, item_id: str, visible: bool) -> bool:
        try:
            return bool(self.client.set_visible(int(scene_key), int(item_id), visible))
        except (ObsControlError, OSError, ValueError) as exc:
            raise AdapterError(str(exc)) from exc

    def close(self) -> None:
        self.client.close()


# ================================================================== Electron 通用
class ElectronAdapter:
    key = ""
    title = ""
    proc_name = ""
    exe_name = ""
    ports: tuple[int, ...] = ()
    url_match = ""
    title_match = ""
    managed_launch = True
    exe_basename = ""  # 期望的运行 exe 名（小写）

    def __init__(self, exe_override: str = "") -> None:
        self.exe_override = exe_override
        self._ins: bridge.Inspector | None = None
        self._port: int | None = None
        self._lock = threading.RLock()

    # ---------------------------------------------------------------- 连接
    def _find_inspector(self) -> bridge.Inspector:
        if self._ins is not None:
            return self._ins
        ins = bridge.discover(list(self.ports), self.exe_basename)
        if ins is None:
            pids = list_processes(self.proc_name)
            if pids:
                raise UnavailableError(
                    f"{self.title}正在运行，但不是受控启动模式（工具不会自动重启它）。"
                    f"请关闭后从桌面/开始菜单图标重新打开；"
                    f"或点击右侧「以受控模式重启{self.title}」（直播中请勿使用）。",
                    "not_managed",
                )
            raise UnavailableError(
                f"未检测到{self.title}在运行。请点击「启动{self.title}」。",
                "not_running",
            )
        self._ins = ins
        self._port = ins.port
        return ins

    def close(self) -> None:
        with self._lock:
            if self._ins is not None:
                self._ins.close()
            self._ins = None
            self._port = None

    def _reset(self) -> None:
        self.close()

    def _eval(self, js: str) -> dict[str, Any]:
        with self._lock:
            ins = self._find_inspector()
            try:
                raw = ins.eval_in_window(js, url_contains=self.url_match,
                                         title_contains=self.title_match)
            except bridge.InspectorError as exc:
                self._reset()
                msg = str(exc)
                if msg == "NO_WINDOW":
                    raise UnavailableError(
                        f"{self.title}主窗口还没有准备好（正在启动或停留在登录页）。",
                        "no_window",
                    ) from exc
                raise AdapterError(f"{self.title}控制失败：{msg}") from exc
        if isinstance(raw, str):
            try:
                data = json.loads(raw)
            except ValueError as exc:
                raise AdapterError(f"{self.title}返回了无法识别的数据") from exc
            if isinstance(data, dict):
                return data
        return {"value": raw}

    # ---------------------------------------------------------------- 启动
    def resolve_exe(self) -> str | None:
        # 顺序很重要：先看正在运行的进程（平台更新后进程就是新版本），
        # 再看快捷方式（更新器通常已指向新版本），最后才用之前保存的路径。
        running = running_image_path(self.proc_name)
        exe = self._normalize_exe(running)
        if exe:
            return exe
        for target in shortcut_targets(force=False):
            exe = self._normalize_exe(target)
            if exe:
                return exe
        if self.exe_override and Path(self.exe_override).is_file():
            return self.exe_override
        return None

    def _normalize_exe(self, path: str | None) -> str | None:
        if not path:
            return None
        p = Path(path)
        if p.name.lower() == self.exe_basename:
            return str(p) if p.is_file() else None
        return None

    def launch(self, restart: bool = False) -> tuple[bool, str]:
        """启动或受控重启本平台。返回 (成功, 说明)。"""
        exe = self.resolve_exe()
        if not exe:
            return False, f"没有找到{self.title}程序位置，请先手动打开一次{self.title}。"
        pids = list_processes(self.proc_name)
        if pids:
            if not restart:
                return False, f"{self.title}已在运行，但不是受控模式。"
            # 先尝试温和关闭，再强制结束
            for pid in pids:
                _taskkill(pid, force=False)
            deadline = time.time() + 3.0
            while time.time() < deadline and list_processes(self.proc_name):
                time.sleep(0.25)
            for pid in list_processes(self.proc_name):
                _taskkill(pid, force=True)
            deadline = time.time() + 4.0
            while time.time() < deadline and list_processes(self.proc_name):
                time.sleep(0.25)
            if list_processes(self.proc_name):
                return False, f"无法关闭正在运行的{self.title}（可能权限不足）。"
            time.sleep(0.6)
        port = free_port(self.ports)
        if port is None:
            return False, "没有空闲的本机调试端口。"
        with self._lock:
            self._reset()
        try:
            subprocess.Popen(
                [exe, f"--inspect={port}"],
                cwd=str(Path(exe).parent),
                close_fds=True,
                creationflags=0x00000008 | 0x00000200,  # DETACHED_PROCESS | NEW_PROCESS_GROUP
            )
        except OSError as exc:
            return False, f"启动{self.title}失败：{exc}"
        self._reset()
        return True, (
            f"已启动{self.title}（受控模式，端口 {port}）"
            if not restart
            else f"已重启{self.title}（受控模式，端口 {port}）"
        )

    # 子类实现列表/切换
    def list_snapshot(self) -> Snapshot:  # pragma: no cover
        raise NotImplementedError

    def set_visible(self, scene_key: str, item_id: str, visible: bool) -> bool:  # pragma: no cover
        raise NotImplementedError


# ====================================================================== 快手
class KsAdapter(ElectronAdapter):
    key = "ks"
    title = "快手"
    proc_name = KS_PROC
    exe_name = KS_PROC
    exe_basename = KS_PROC.lower()
    ports = KS_PORTS
    url_match = "index.html#/main-window"
    title_match = "快手直播伴侣"

    _JS_LIST = r"""
(() => {
  try {
    const el = document.querySelector('#app');
    const app = el && el.__vue_app__;
    const pinia = app && app.config.globalProperties.$pinia;
    const s = pinia && pinia._s && pinia._s.get('ScenesModule');
    if (!s) return JSON.stringify({ok: false, err: 'store_missing'});
    const skip = s.costarSceneItemName || '';
    const scenes = (s.scenes || []).map(sc => ({
      name: String(sc.name),
      displayName: String(sc.displayName || sc.name),
      sources: (sc.sources || [])
        .filter(x => x && !x.exclude && String(x.name) !== String(skip))
        .map(x => ({
          name: String(x.name),
          displayName: String(x.displayName || x.name),
          visible: !!x.visible
        }))
    }));
    return JSON.stringify({ok: true, current: String(s.current || ''), scenes});
  } catch (e) {
    return JSON.stringify({ok: false, err: String(e && e.message || e)});
  }
})()
"""

    def list_snapshot(self) -> Snapshot:
        data = self._eval(self._JS_LIST)
        if not data.get("ok"):
            err = data.get("err") or "unknown"
            if err == "store_missing":
                raise UnavailableError("快手直播伴侣界面尚未加载完成。", "not_ready")
            raise AdapterError(f"读取快手素材失败：{err}")
        scenes: list[SceneInfo] = []
        items: list[ItemInfo] = []
        for i, sc in enumerate(data.get("scenes") or []):
            sname = str(sc.get("name", ""))
            dname = str(sc.get("displayName") or sname)
            if not sname:
                continue
            scenes.append(SceneInfo(key=sname, name=dname, order=i))
            for src in sc.get("sources") or []:
                items.append(ItemInfo(
                    scene_key=sname,
                    item_id=str(src.get("name", "")),
                    name=str(src.get("displayName") or src.get("name") or ""),
                    visible=bool(src.get("visible")),
                ))
        return Snapshot(scenes=tuple(scenes), items=tuple(items))

    def set_visible(self, scene_key: str, item_id: str, visible: bool) -> bool:
        js = r"""
(async () => {
  try {
    const el = document.querySelector('#app');
    const app = el && el.__vue_app__;
    const pinia = app && app.config.globalProperties.$pinia;
    const s = pinia && pinia._s && pinia._s.get('ScenesModule');
    if (!s) return JSON.stringify({ok: false, err: 'store_missing'});
    const sc = (s.scenes || []).find(x => String(x.name) === __SCENE__);
    if (!sc) return JSON.stringify({ok: false, err: 'scene_not_found'});
    const src = (sc.sources || []).find(x => String(x.name) === __ITEM__);
    if (!src) return JSON.stringify({ok: false, err: 'item_not_found'});
    const want = __WANT__;
    if (!!src.visible !== want) {
      const ctrl = s.createController(sc).notifySDK();
      const r = want ? ctrl.show(src) : ctrl.hide(src);
      if (r && typeof r.then === 'function') await r;
    }
    return JSON.stringify({ok: true, visible: !!src.visible});
  } catch (e) {
    return JSON.stringify({ok: false, err: String(e && e.message || e)});
  }
})()
"""
        js = (js.replace("__SCENE__", json.dumps(scene_key))
                .replace("__ITEM__", json.dumps(item_id))
                .replace("__WANT__", "true" if visible else "false"))
        data = self._eval(js)
        if not data.get("ok"):
            err = data.get("err") or "unknown"
            mapping = {
                "scene_not_found": "场景不存在（可能已被重命名或删除）",
                "item_not_found": "素材不存在（可能已被重命名或删除）",
                "store_missing": "界面尚未加载完成",
            }
            raise AdapterError(mapping.get(err, err))
        return bool(data.get("visible"))


# ====================================================================== 小红书
class XhsAdapter(ElectronAdapter):
    key = "xhs"
    title = "小红书"
    proc_name = XHS_PROC
    exe_name = XHS_PROC
    exe_basename = XHS_PROC.lower()
    ports = XHS_PORTS
    url_match = "/index.html#/main"
    title_match = "直播助手-直播页"

    def _normalize_exe(self, path: str | None) -> str | None:
        if not path:
            return None
        p = Path(path)
        name = p.name.lower()
        if name == "xhs-live-helper-launcher.exe":
            return xhs_resolve_exe_from_path(path)
        if name == self.exe_basename and p.is_file():
            return xhs_resolve_exe_from_path(path) or str(p)
        return None

    _JS_LIST = r"""
(() => {
  try {
    const el = document.querySelector('#app');
    const app = el && el.__vue_app__;
    const store = app && app.config.globalProperties.$store;
    if (!store || !store.state) return JSON.stringify({ok: false, err: 'store_missing'});
    const st = store.state;
    const mode = st.canvasLayoutMode || 'portrait';
    const scenes = (st.scene && st.scene[mode]) || [];
    return JSON.stringify({ok: true, mode, scenes: scenes.map(sc => ({
      sceneId: sc.sceneId,
      label: String(sc.label || ('场景' + sc.sceneId)),
      elements: (sc.elements || [])
        .filter(e => e && (e.materialName || e.sourceId != null))
        .map(e => ({
          sourceId: String(e.sourceId),
          name: String(e.materialName || e.sourceId),
          visible: !!e.visible
        }))
    }))});
  } catch (e) {
    return JSON.stringify({ok: false, err: String(e && e.message || e)});
  }
})()
"""

    def list_snapshot(self) -> Snapshot:
        data = self._eval(self._JS_LIST)
        if not data.get("ok"):
            err = data.get("err") or "unknown"
            if err == "store_missing":
                raise UnavailableError("小红书直播助手界面尚未加载完成。", "not_ready")
            raise AdapterError(f"读取小红书素材失败：{err}")
        mode = str(data.get("mode") or "portrait")
        scenes: list[SceneInfo] = []
        items: list[ItemInfo] = []
        for i, sc in enumerate(data.get("scenes") or []):
            sid = sc.get("sceneId")
            skey = f"{mode}:{sid}"
            scenes.append(SceneInfo(key=skey, name=str(sc.get("label") or f"场景{sid}"), order=i))
            for e in sc.get("elements") or []:
                items.append(ItemInfo(
                    scene_key=skey,
                    item_id=str(e.get("sourceId", "")),
                    name=str(e.get("name") or e.get("sourceId") or ""),
                    visible=bool(e.get("visible")),
                ))
        return Snapshot(scenes=tuple(scenes), items=tuple(items))

    def set_visible(self, scene_key: str, item_id: str, visible: bool) -> bool:
        mode, _, sid_s = scene_key.partition(":")
        js = r"""
(async () => {
  try {
    const el = document.querySelector('#app');
    const app = el && el.__vue_app__;
    const store = app && app.config.globalProperties.$store;
    if (!store || !store.state) return JSON.stringify({ok: false, err: 'store_missing'});
    const mode = __MODE__;
    const sceneId = __SCENEID__;
    const sourceId = __SOURCE__;
    const want = __WANT__;
    const list = (store.state.scene && store.state.scene[mode]) || [];
    const sc = list.find(x => x.sceneId === sceneId || String(x.sceneId) === String(sceneId));
    if (!sc) return JSON.stringify({ok: false, err: 'scene_not_found'});
    const found = (sc.elements || []).find(e => String(e.sourceId) === String(sourceId));
    if (!found) return JSON.stringify({ok: false, err: 'item_not_found'});
    store.commit('setElementVisibleInScene', {mode, sceneId: sc.sceneId, sourceId: found.sourceId, visible: want});
    const list2 = (store.state.scene && store.state.scene[mode]) || [];
    const sc2 = list2.find(x => x.sceneId === sc.sceneId) || sc;
    const el2 = (sc2.elements || []).find(e => String(e.sourceId) === String(sourceId)) || found;
    return JSON.stringify({ok: true, visible: !!el2.visible});
  } catch (e) {
    return JSON.stringify({ok: false, err: String(e && e.message || e)});
  }
})()
"""
        # sceneId 可能是数字或字符串：能转数字就转数字
        try:
            scene_id_lit = json.dumps(int(sid_s))
        except ValueError:
            scene_id_lit = json.dumps(sid_s)
        js = (js.replace("__MODE__", json.dumps(mode))
                .replace("__SCENEID__", scene_id_lit)
                .replace("__SOURCE__", json.dumps(item_id))
                .replace("__WANT__", "true" if visible else "false"))
        data = self._eval(js)
        if not data.get("ok"):
            err = data.get("err") or "unknown"
            mapping = {
                "scene_not_found": "场景不存在（可能已被删除，或横竖屏模式已切换）",
                "item_not_found": "素材不存在（可能已被删除）",
                "store_missing": "界面尚未加载完成",
            }
            raise AdapterError(mapping.get(err, err))
        return bool(data.get("visible"))


# ====================================================================== 进程/工具
class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * 260),
    ]


_kernel32 = ctypes.windll.kernel32


def list_processes(image_name: str) -> list[int]:
    """按 exe 名（不区分大小写）返回进程 PID 列表。"""
    target = image_name.lower()
    pids: list[int] = []
    try:
        snap = _kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    except Exception:  # noqa: BLE001
        return pids
    if not snap or snap == ctypes.c_void_p(-1).value:
        return pids
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = _kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if str(entry.szExeFile).lower() == target:
                pids.append(int(entry.th32ProcessID))
            ok = _kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        _kernel32.CloseHandle(snap)
    return pids


def running_image_path(image_name: str) -> str | None:
    try:
        import winutil

        for pid in list_processes(image_name):
            p = winutil.get_process_image_path(pid)
            if p:
                return p
    except Exception:  # noqa: BLE001
        pass
    return None


def _taskkill(pid: int, force: bool) -> None:
    cmd = ["taskkill", "/PID", str(pid)]
    if force:
        cmd.append("/F")
    try:
        subprocess.run(cmd, capture_output=True, timeout=8, check=False,
                       creationflags=0x08000000)  # CREATE_NO_WINDOW
    except Exception:  # noqa: BLE001
        pass


def free_port(ports: Iterable[int]) -> int | None:
    for port in ports:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", port))
            return port
        except OSError:
            continue
        finally:
            s.close()
    return None


_shortcut_cache: list[dict] | None = None


def shortcut_entries(force: bool = False) -> list[dict]:
    """扫描桌面/开始菜单快捷方式，返回 [{lnk,target,args,wd}]（懒加载并缓存）。"""
    global _shortcut_cache
    if _shortcut_cache is not None and not force:
        return _shortcut_cache
    entries: list[dict] = []
    try:
        out_file = Path(tempfile.gettempdir()) / f"kjj_lnk_{os.getpid()}.json"
        script = (
            "$ErrorActionPreference='SilentlyContinue';"
            "$w=New-Object -ComObject WScript.Shell;"
            "$dirs=@([Environment]::GetFolderPath('DesktopDirectory'),"
            "[Environment]::GetFolderPath('CommonDesktopDirectory'),"
            "[Environment]::GetFolderPath('StartMenu'),"
            "[Environment]::GetFolderPath('CommonStartMenu'),"
            "\"$env:USERPROFILE\\Desktop\","
            "\"$env:APPDATA\\Microsoft\\Windows\\Start Menu\\Programs\","
            "\"$env:ProgramData\\Microsoft\\Windows\\Start Menu\\Programs\","
            "\"$env:USERPROFILE\\AppData\\Roaming\\Microsoft\\Internet Explorer\\Quick Launch\\User Pinned\\TaskBar\","
            "\"$env:PUBLIC\\Desktop\");"
            "$res=@();"
            "foreach($d in ($dirs | Select-Object -Unique)){"
            "  Get-ChildItem -Path $d -Filter *.lnk -Recurse -ErrorAction SilentlyContinue | "
            "  ForEach-Object { $s=$w.CreateShortcut($_.FullName); "
            "    if($s.TargetPath){ $res += [pscustomobject]@{lnk=$_.FullName;target=$s.TargetPath;args=$s.Arguments;wd=$s.WorkingDirectory} } }};"
            f"$res | ConvertTo-Json -Compress | Set-Content -Path '{str(out_file)}' -Encoding UTF8"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True, timeout=15, check=False,
            creationflags=0x08000000,
        )
        if out_file.is_file():
            raw = out_file.read_text(encoding="utf-8-sig", errors="replace").strip()
            try:
                data = json.loads(raw) if raw else []
            except ValueError:
                data = []
            if isinstance(data, dict):
                data = [data]
            for item in data:
                if isinstance(item, dict) and item.get("lnk"):
                    entries.append({
                        "lnk": str(item.get("lnk") or ""),
                        "target": str(item.get("target") or ""),
                        "args": str(item.get("args") or ""),
                        "wd": str(item.get("wd") or ""),
                    })
            try:
                out_file.unlink()
            except OSError:
                pass
    except Exception:  # noqa: BLE001
        pass
    _shortcut_cache = entries
    return entries


def shortcut_targets(force: bool = False) -> list[str]:
    return [e["target"] for e in shortcut_entries(force=force) if e.get("target")]


def port_listening(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.15)
    try:
        return s.connect_ex(("127.0.0.1", int(port))) == 0
    except OSError:
        return False
    finally:
        s.close()


def any_port_listening(ports: Iterable[int]) -> bool:
    return any(port_listening(p) for p in ports)


def _pick_inspect_port(ports: tuple[int, ...], proc_name: str) -> int | None:
    """优先用第一个端口；若被其他程序占用则在范围内另选空闲端口。

    如果该平台正在运行且第一个端口正在监听，说明它很可能就是受控运行的直播助手
    自己占用的，继续使用第一个端口，避免每次修补时端口漂移。
    """
    if not port_listening(ports[0]):
        return ports[0]
    if list_processes(proc_name):
        return ports[0]
    return free_port(ports)


def _plan_shortcut_edit(entry: dict) -> dict | None:
    """判断一个快捷方式是否需要/可以改为受控启动。返回 {lnk,target,args,wd} 或 None。"""
    lnk = entry.get("lnk") or ""
    target = entry.get("target") or ""
    args = entry.get("args") or ""
    name = os.path.basename(lnk)
    if "卸载" in name or "uninstall" in name.lower():
        return None
    if "--inspect=" in args:
        return None  # 已经是受控启动
    tname = os.path.basename(target).lower()
    if tname == KS_PROC.lower():
        port = _pick_inspect_port(KS_PORTS, KS_PROC)
        if port is None:
            return None
        new_args = (args + " " if args else "") + f"--inspect={port}"
        return {"lnk": lnk, "target": target, "args": new_args,
                "wd": entry.get("wd") or str(Path(target).parent)}
    if tname in (XHS_PROC.lower(), "xhs-live-helper-launcher.exe"):
        exe = xhs_resolve_exe_from_path(target)
        if not exe:
            return None
        port = _pick_inspect_port(XHS_PORTS, XHS_PROC)
        if port is None:
            return None
        new_args = (args + " " if args else "") + f"--inspect={port}"
        return {"lnk": lnk, "target": exe, "args": new_args, "wd": str(Path(exe).parent)}
    return None


def _strip_inspect_args(args: str) -> str:
    return " ".join(t for t in (args or "").split() if not t.lower().startswith("--inspect"))


def _plan_restore_edit(entry: dict) -> dict | None:
    """把受控启动的快捷方式恢复为直播助手原本的启动方式（普通启动）。"""
    lnk = entry.get("lnk") or ""
    target = entry.get("target") or ""
    args = entry.get("args") or ""
    wd = entry.get("wd") or ""
    name = os.path.basename(lnk)
    if "卸载" in name or "uninstall" in name.lower():
        return None
    tname = os.path.basename(target).lower()
    if tname == KS_PROC.lower():
        new_args = _strip_inspect_args(args)
        if new_args == args:
            return None
        return {"lnk": lnk, "target": target, "args": new_args,
                "wd": wd or str(Path(target).parent)}
    if "xhs-live-helper" in tname:
        p = Path(target)
        root: Path | None = None
        if tname == "xhs-live-helper-launcher.exe":
            root = p.parent
        elif tname == XHS_PROC.lower():
            if (p.parent / "launcher_config.json").is_file():
                root = p.parent
            elif (p.parent.parent / "launcher_config.json").is_file():
                root = p.parent.parent
        new_args = _strip_inspect_args(args)
        new_target = target
        new_wd = wd or str(p.parent)
        if root is not None:
            launcher = root / "xhs-live-helper-launcher.exe"
            if launcher.is_file():
                new_target = str(launcher)
                new_wd = str(root)
        if new_target == target and new_args == args:
            return None
        return {"lnk": lnk, "target": new_target, "args": new_args, "wd": new_wd}
    return None


def _apply_shortcut_plans(plans: list[dict], verb: str) -> tuple[list[str], list[str]]:
    msgs: list[str] = []
    errs: list[str] = []
    tmp_in = Path(tempfile.gettempdir()) / f"kjj_patch_{os.getpid()}.json"
    tmp_out = Path(tempfile.gettempdir()) / f"kjj_patch_{os.getpid()}.out"
    try:
        tmp_in.write_text(json.dumps(plans, ensure_ascii=False), encoding="utf-8")
        script = (
            "$ErrorActionPreference='Stop';"
            "$w=New-Object -ComObject WScript.Shell;"
            f"$plans=Get-Content -Path '{str(tmp_in)}' -Raw -Encoding UTF8 | ConvertFrom-Json;"
            "$out=@();"
            "foreach($p in @($plans)){"
            "  try {"
            "    $s=$w.CreateShortcut($p.lnk);"
            "    $s.TargetPath=$p.target; $s.Arguments=$p.args; $s.WorkingDirectory=$p.wd;"
            "    $s.Save();"
            "    $out += [pscustomobject]@{ok=$true;lnk=$p.lnk;target=$p.target;args=$p.args};"
            "  } catch { $out += [pscustomobject]@{ok=$false;lnk=$p.lnk;err=[string]$_.Exception.Message} }"
            "};"
            f"$out | ConvertTo-Json -Compress | Set-Content -Path '{str(tmp_out)}' -Encoding UTF8"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True, timeout=20, check=False,
            creationflags=0x08000000,
        )
        data = []
        if tmp_out.is_file():
            raw = tmp_out.read_text(encoding="utf-8-sig", errors="replace").strip()
            if raw:
                try:
                    data = json.loads(raw)
                except ValueError:
                    data = []
            if isinstance(data, dict):
                data = [data]
        for item in data:
            if item.get("ok"):
                tail = f"{Path(item.get('target', '')).name} {item.get('args', '')}".strip()
                msgs.append(f"{verb}：{Path(item.get('lnk', '')).name} → {tail}".strip())
            else:
                errs.append(f"快捷方式修改失败：{item.get('lnk')}（{item.get('err')}）")
    except Exception as exc:  # noqa: BLE001
        errs.append(f"快捷方式设置异常：{exc}")
    finally:
        for f in (tmp_in, tmp_out):
            try:
                f.unlink()
            except OSError:
                pass
        global _shortcut_cache
        _shortcut_cache = None  # 下次重新扫描
    return msgs, errs


def ensure_shortcuts_patched() -> tuple[list[str], list[str]]:
    """把快手/小红的快捷方式改为受控启动（幂等）。返回 (完成说明, 失败说明)。"""
    entries = shortcut_entries(force=True)
    plans: list[dict] = []
    seen_lnk: set[str] = set()
    for e in entries:
        lnk = e.get("lnk") or ""
        if lnk in seen_lnk:
            continue
        plan = _plan_shortcut_edit(e)
        if plan:
            plans.append(plan)
            seen_lnk.add(lnk)
    if not plans:
        return [], []
    return _apply_shortcut_plans(plans, "已设置受控启动快捷方式")


def restore_shortcuts() -> tuple[list[str], list[str]]:
    """把快手/小红书的快捷方式恢复为普通启动（去掉 --inspect，小红书改回 launcher）。"""
    entries = shortcut_entries(force=True)
    plans: list[dict] = []
    seen_lnk: set[str] = set()
    for e in entries:
        lnk = e.get("lnk") or ""
        if lnk in seen_lnk:
            continue
        plan = _plan_restore_edit(e)
        if plan:
            plans.append(plan)
            seen_lnk.add(lnk)
    if not plans:
        return [], []
    return _apply_shortcut_plans(plans, "已恢复普通启动快捷方式")


def xhs_resolve_exe_from_path(path: str | None) -> str | None:
    """从小红书的 launcher 或版本目录 exe 推导出带 launcher_config 的根目录并解析版本 exe。"""
    if not path:
        return None
    p = Path(path)
    root: Path | None = None
    if p.name.lower() == XHS_PROC.lower():
        if (p.parent / "launcher_config.json").is_file():
            root = p.parent
        elif (p.parent.parent / "launcher_config.json").is_file():
            root = p.parent.parent
    elif p.name.lower() == "xhs-live-helper-launcher.exe":
        root = p.parent
    if root is None:
        return None
    try:
        cfg = json.loads((root / "launcher_config.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        cfg = {}
    rel = str(cfg.get("cur_path") or "").strip()
    if rel:
        cand = root / rel / XHS_PROC
        if cand.is_file():
            return str(cand)
    # 找最高版本目录
    best: Path | None = None
    try:
        for d in root.iterdir():
            if d.is_dir() and (d / XHS_PROC).is_file():
                best = d
                break
    except OSError:
        pass
    return str(best / XHS_PROC) if best else None
