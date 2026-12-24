"""hotkeys.py — 全局低级键盘钩子（WH_KEYBOARD_LL）。

核心原则：**正常使用时只旁听，永不拦截**。
回调在普通状态下 `return CallNextHookEx(...)`，因此同一个组合键仍会触发
其他直播平台/软件的内置快捷键。

唯一的例外是“录制快捷键”状态：为了避免录制时误触发其他平台，
捕获期间会临时吞掉按键，并在本次按下的所有按键松开后立即恢复放行。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import queue
import threading
import time
from dataclasses import dataclass
from typing import Iterable, Optional

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t

WH_KEYBOARD_LL = 13
HC_ACTION = 0
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_QUIT = 0x0012
PM_NOREMOVE = 0x0000

VK_ESCAPE = 0x1B
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_F9 = 0x78


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wt.DWORD),
        ("scanCode", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)

user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD]
user32.SetWindowsHookExW.restype = wt.HHOOK
user32.UnhookWindowsHookEx.argtypes = [wt.HHOOK]
user32.UnhookWindowsHookEx.restype = wt.BOOL
user32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, WPARAM, LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
user32.TranslateMessage.restype = wt.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.PeekMessageW.argtypes = [
    ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT
]
user32.PeekMessageW.restype = wt.BOOL
user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, WPARAM, LPARAM]
user32.PostThreadMessageW.restype = wt.BOOL
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
user32.GetCursorPos.restype = wt.BOOL

kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wt.DWORD
kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
kernel32.GetModuleHandleW.restype = wt.HMODULE

# 修饰键：原始 VK -> 归一化名称
MOD_VKS: dict[int, str] = {
    VK_LSHIFT: "shift", VK_RSHIFT: "shift", VK_SHIFT: "shift",
    VK_LCONTROL: "ctrl", VK_RCONTROL: "ctrl", VK_CONTROL: "ctrl",
    VK_LMENU: "alt", VK_RMENU: "alt", VK_MENU: "alt",
    VK_LWIN: "win", VK_RWIN: "win",
}

MOD_ORDER = ("ctrl", "alt", "shift", "win")
MOD_LABEL = {"ctrl": "Ctrl", "alt": "Alt", "shift": "Shift", "win": "Win"}

# 主要按键显示名
_SPECIAL_NAMES: dict[int, str] = {
    0x08: "Backspace", 0x09: "Tab", 0x0D: "Enter", 0x13: "Pause",
    0x14: "CapsLock", 0x1B: "Esc", 0x20: "Space", 0x21: "PageUp",
    0x22: "PageDown", 0x23: "End", 0x24: "Home", 0x25: "Left",
    0x26: "Up", 0x27: "Right", 0x28: "Down", 0x2C: "PrintScreen",
    0x2D: "Insert", 0x2E: "Delete", 0x5D: "Apps",
    0x6A: "Num*", 0x6B: "Num+", 0x6D: "Num-", 0x6E: "Num.",
    0x6F: "Num/", 0x90: "NumLock", 0x91: "ScrollLock",
    0xBA: ";", 0xBB: "=", 0xBC: ",", 0xBD: "-", 0xBE: ".",
    0xBF: "/", 0xC0: "`", 0xDB: "[", 0xDC: "\\", 0xDD: "]",
    0xDE: "'",
}


def vk_display_name(vk: int) -> str:
    if 0x70 <= vk <= 0x87:  # F1..F24
        return f"F{vk - 0x6F}"
    if 0x30 <= vk <= 0x39:
        return chr(vk)
    if 0x41 <= vk <= 0x5A:
        return chr(vk)
    if 0x60 <= vk <= 0x69:
        return f"Num{vk - 0x60}"
    return _SPECIAL_NAMES.get(vk, f"VK_{vk:02X}")


def build_display(mods: Iterable[str], vk: int) -> str:
    mod_set = set(mods)
    parts = [MOD_LABEL[m] for m in MOD_ORDER if m in mod_set]
    parts.append(vk_display_name(vk))
    return "+".join(parts)


@dataclass(frozen=True)
class Combo:
    mods: frozenset[str]
    vk: int
    display: str

    @staticmethod
    def create(mods: Iterable[str], vk: int) -> "Combo":
        m = frozenset(mods)
        return Combo(m, int(vk), build_display(m, int(vk)))

    def to_dict(self) -> dict:
        return {
            "mods": [m for m in MOD_ORDER if m in self.mods],
            "vk": self.vk,
            "display": self.display,
        }

    @staticmethod
    def from_dict(d: dict) -> "Combo":
        mods = frozenset(str(x) for x in d.get("mods", []) if x in MOD_LABEL)
        vk = int(d.get("vk", 0))
        display = str(d.get("display") or build_display(mods, vk))
        return Combo(mods, vk, display)


@dataclass(frozen=True)
class Binding:
    id: str
    combo: Combo


@dataclass(frozen=True)
class HotkeyPressed:
    binding_id: str
    combo: Combo


@dataclass(frozen=True)
class HotkeyCaptured:
    combo: Combo


@dataclass(frozen=True)
class PointPicked:
    x: int
    y: int


@dataclass(frozen=True)
class CaptureCancelled:
    kind: str


@dataclass(frozen=True)
class HookStatus:
    ok: bool
    message: str


class KeyboardHook(threading.Thread):
    """全局键盘钩子线程。事件通过 `events` 队列交给 Tk 主线程。"""

    def __init__(self) -> None:
        super().__init__(daemon=True, name="KeyboardHook")
        self.events: "queue.Queue[object]" = queue.Queue()
        self._thread_id = 0
        self._hook = None
        self._ready = threading.Event()
        self._ok = False
        self._bindings: dict[tuple[frozenset[str], int], list[str]] = {}
        self._paused = False
        self._capture: Optional[str] = None  # None | "hotkey" | "point"
        self._down: set[int] = set()
        # 录制快捷键时的临时吞键状态（只吞 keydown，keyup 放行，避免卡键）
        self._capture_suppress = False
        self._suppress_deadline = 0.0
        self._callback_ref = HOOKPROC(self._callback)  # 防被 GC

    # ------------------------------------------------------------ 生命周期
    def start(self) -> bool:  # type: ignore[override]
        super().start()
        self._ready.wait(3.0)
        return self._ok

    def stop(self, timeout: float = 2.0) -> None:
        tid = self._thread_id
        if tid:
            user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
        if self.is_alive():
            self.join(timeout)

    def run(self) -> None:
        self._thread_id = int(kernel32.GetCurrentThreadId())
        msg = wt.MSG()
        # 先建立线程消息队列，否则 PostThreadMessage 可能丢失
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)

        hmod = kernel32.GetModuleHandleW(None)
        hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._callback_ref, hmod, 0)
        if not hook:
            err = ctypes.get_last_error()
            # 少数环境需要用 NULL 模块句柄
            hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._callback_ref, None, 0)
            if not hook:
                self.events.put(HookStatus(
                    False,
                    f"安装键盘钩子失败（错误码 {err}）。可能被安全软件拦截，"
                    "请把本程序加入白名单。",
                ))
                self._ok = False
                self._ready.set()
                return

        self._hook = hook
        self._ok = True
        self._ready.set()
        self.events.put(HookStatus(True, "键盘钩子已安装（正常使用不拦截；录制时临时拦截）。"))
        try:
            while True:
                r = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if r == 0 or r == -1:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self._hook:
                user32.UnhookWindowsHookEx(self._hook)
                self._hook = None

    # ------------------------------------------------------------ 配置
    def update_bindings(self, bindings: Iterable[Binding]) -> None:
        """同一组合键可以绑定多个素材（跨平台/同平台），按下时依次全部触发。"""
        table: dict[tuple[frozenset[str], int], list[str]] = {}
        for b in bindings:
            key = (b.combo.mods, b.combo.vk)
            ids = table.setdefault(key, [])
            if b.id not in ids:
                ids.append(b.id)
        self._bindings = table

    def set_paused(self, paused: bool) -> None:
        self._paused = bool(paused)

    def begin_capture(self, kind: str) -> None:
        self._capture = kind if kind in ("hotkey", "point") else None
        if self._capture == "hotkey" and not self._down:
            # 没有按住的键时重置；若还按着键，保持吞键直到全部松开
            self._capture_suppress = False
            self._suppress_deadline = 0.0

    def cancel_capture(self) -> None:
        self._capture = None
        if self._capture_suppress:
            self._suppress_deadline = time.time() + 10.0

    def reset_state(self) -> None:
        """清空按键状态（例如发现卡键/漏掉 keyup 时）。"""
        self._down.clear()

    # ------------------------------------------------------------ 回调线程
    def _callback(self, n_code, w_param, l_param):
        block = False
        try:
            if n_code == HC_ACTION:
                if (
                    self._capture_suppress
                    and not self._down
                    and time.time() > self._suppress_deadline
                ):
                    self._capture_suppress = False

                kb = ctypes.cast(
                    ctypes.c_void_p(l_param), ctypes.POINTER(KBDLLHOOKSTRUCT)
                ).contents
                vk = int(kb.vkCode)

                if w_param in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    self._on_down(vk)
                    # 只有“录制快捷键”状态才临时拦截 keydown，其他平台收不到，
                    # 因此不会触发它们的内置快捷键。
                    if self._capture == "hotkey" or self._capture_suppress:
                        block = True
                elif w_param in (WM_KEYUP, WM_SYSKEYUP):
                    # keyup 一律放行：其他软件即使收到无 keydown 的 keyup 也无害，
                    # 同时避免按住修饰键时出现“卡键”。
                    self._down.discard(vk)
                    if not self._down:
                        self._capture_suppress = False
        except Exception:
            # 回调里绝不能抛出；异常时也不拦截
            pass
        if block:
            return 1
        # 正常状态：永远传给下一个钩子/目标窗口，不拦截任何按键
        return user32.CallNextHookEx(self._hook, n_code, w_param, l_param)

    def _held_mods(self) -> frozenset[str]:
        mods = {MOD_VKS[vk] for vk in self._down if vk in MOD_VKS}
        return frozenset(mods)

    def _on_down(self, vk: int) -> None:
        # 自动重复 / 陈旧状态处理
        if vk in self._down:
            if user32.GetAsyncKeyState(vk) & 0x8000:
                return
            self._down.discard(vk)
        self._down.add(vk)

        capture = self._capture

        if capture == "hotkey" and not self._capture_suppress:
            # 第一次按键开始临时吞键；会在 _callback 中拦截这次 keydown。
            self._capture_suppress = True
            self._suppress_deadline = time.time() + 10.0

        if capture == "point":
            if vk == VK_F9:
                pt = wt.POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                self._capture = None
                self.events.put(PointPicked(int(pt.x), int(pt.y)))
            elif vk == VK_ESCAPE:
                self._capture = None
                self.events.put(CaptureCancelled("point"))
            return

        if capture == "hotkey":
            # 录制中按 Esc 一律取消（无论是否按着修饰键）
            if vk == VK_ESCAPE:
                self._capture = None
                self._suppress_deadline = time.time() + 10.0
                self.events.put(CaptureCancelled("hotkey"))
                return
            if vk not in MOD_VKS:
                combo = Combo.create(self._held_mods(), vk)
                self._capture = None
                self._suppress_deadline = time.time() + 10.0
                self.events.put(HotkeyCaptured(combo))
            return

        if self._paused:
            return
        if vk in MOD_VKS:
            return
        combo_key = (self._held_mods(), vk)
        binding_ids = self._bindings.get(combo_key)
        if binding_ids:
            combo = Combo.create(combo_key[0], vk)
            for binding_id in list(binding_ids):
                self.events.put(HotkeyPressed(binding_id, combo))
