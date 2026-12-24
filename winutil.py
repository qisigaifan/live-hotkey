"""winutil.py — Windows API 封装（只用标准库 ctypes）。

职责：
- 进程 DPI 感知（Per-Monitor V2）
- 自身/目标进程提权检测、自提权
- 查找「视频号直播助手」目标窗口
- 屏幕/客户区坐标换算、DPI、光标、前台窗口
- GetGUIThreadInfo（检查残留鼠标捕获）
- 单实例互斥、消息框

所有 API 都显式声明 argtypes/restype，避免 64 位下指针截断。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import sys
from dataclasses import dataclass
from typing import Optional

if sys.platform != "win32":
    raise RuntimeError("本工具仅支持 Windows")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

# 64 位安全的整型
LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
# 注意：18 是 TokenElevationType（Default/Full/Limited），20 才是 TokenElevation（BOOL）
TokenElevation = 20
ERROR_ALREADY_EXISTS = 183
ERROR_ACCESS_DENIED = 5
ERROR_CANCELLED = 1223
SW_RESTORE = 9
GA_ROOT = 2
LOGPIXELSX = 88
SM_CXSCREEN = 0
SM_CYSCREEN = 1

MB_OK = 0x0
MB_ICONERROR = 0x10
MB_ICONWARNING = 0x30
MB_ICONINFORMATION = 0x40

WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
MK_LBUTTON = 0x0001

VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_LWIN = 0x5B
VK_RWIN = 0x5C


class TOKEN_ELEVATION(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wt.DWORD)]


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("flags", wt.DWORD),
        ("hwndActive", wt.HWND),
        ("hwndFocus", wt.HWND),
        ("hwndCapture", wt.HWND),
        ("hwndMenuOwner", wt.HWND),
        ("hwndMoveSize", wt.HWND),
        ("hwndCaret", wt.HWND),
        ("rcCaret", wt.RECT),
    ]


WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)


def _setup_prototypes() -> None:
    user32.EnumWindows.argtypes = [WNDENUMPROC, wt.LPARAM]
    user32.EnumWindows.restype = wt.BOOL
    user32.IsWindow.argtypes = [wt.HWND]
    user32.IsWindow.restype = wt.BOOL
    user32.IsWindowVisible.argtypes = [wt.HWND]
    user32.IsWindowVisible.restype = wt.BOOL
    user32.IsIconic.argtypes = [wt.HWND]
    user32.IsIconic.restype = wt.BOOL
    user32.IsHungAppWindow.argtypes = [wt.HWND]
    user32.IsHungAppWindow.restype = wt.BOOL
    user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowTextLengthW.argtypes = [wt.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user32.GetWindowThreadProcessId.restype = wt.DWORD
    user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    user32.GetClientRect.restype = wt.BOOL
    user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    user32.GetWindowRect.restype = wt.BOOL
    user32.ScreenToClient.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
    user32.ScreenToClient.restype = wt.BOOL
    user32.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
    user32.ClientToScreen.restype = wt.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
    user32.GetCursorPos.restype = wt.BOOL
    user32.WindowFromPoint.argtypes = [wt.POINT]
    user32.WindowFromPoint.restype = wt.HWND
    user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
    user32.GetAncestor.restype = wt.HWND
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wt.HWND
    user32.SetForegroundWindow.argtypes = [wt.HWND]
    user32.SetForegroundWindow.restype = wt.BOOL
    user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wt.BOOL
    user32.MessageBoxW.argtypes = [wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.UINT]
    user32.MessageBoxW.restype = ctypes.c_int
    user32.GetGUIThreadInfo.argtypes = [wt.DWORD, ctypes.POINTER(GUITHREADINFO)]
    user32.GetGUIThreadInfo.restype = wt.BOOL
    user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, WPARAM, LPARAM]
    user32.PostMessageW.restype = wt.BOOL
    user32.SendMessageTimeoutW.argtypes = [
        wt.HWND, wt.UINT, WPARAM, LPARAM, wt.UINT, wt.UINT,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    user32.SendMessageTimeoutW.restype = LRESULT
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.GetDC.argtypes = [wt.HWND]
    user32.GetDC.restype = wt.HDC
    user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    user32.ReleaseDC.restype = ctypes.c_int

    kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.OpenProcess.restype = wt.HANDLE
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
    kernel32.GetCurrentProcessId.argtypes = []
    kernel32.GetCurrentProcessId.restype = wt.DWORD
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
    kernel32.CreateMutexW.restype = wt.HANDLE

    advapi32.OpenProcessToken.argtypes = [
        wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wt.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD,
        ctypes.POINTER(wt.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wt.BOOL

    shell32.ShellExecuteW.argtypes = [
        wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, ctypes.c_int,
    ]
    shell32.ShellExecuteW.restype = ctypes.c_void_p

    gdi32.GetDeviceCaps.argtypes = [wt.HDC, ctypes.c_int]
    gdi32.GetDeviceCaps.restype = ctypes.c_int


_setup_prototypes()


# ---------------------------------------------------------------- DPI

def enable_per_monitor_v2() -> int:
    """在创建 Tk 之前调用。返回最终 DPI awareness（2 = Per-Monitor）。"""
    try:
        fn = user32.SetProcessDpiAwarenessContext
    except AttributeError:
        fn = None
    if fn is not None:
        fn.argtypes = [wt.HANDLE]
        fn.restype = wt.BOOL
        try:
            if fn(ctypes.c_void_p(-4)):
                return get_process_awareness()
        except Exception:
            pass
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        if shcore.SetProcessDpiAwareness(2) == 0:
            return get_process_awareness()
    except Exception:
        pass
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass
    return get_process_awareness()


def get_process_awareness() -> int:
    """0=unaware 1=system 2=per-monitor，-1=未知。"""
    try:
        fn = user32.GetThreadDpiAwarenessContext
        fn.argtypes = []
        fn.restype = wt.HANDLE
        aw = user32.GetAwarenessFromDpiAwarenessContext
        aw.argtypes = [wt.HANDLE]
        aw.restype = ctypes.c_int
        return int(aw(fn()))
    except Exception:
        pass
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        val = ctypes.c_int()
        shcore.GetProcessDpiAwareness(ctypes.c_void_p(-1), ctypes.byref(val))
        return int(val.value)
    except Exception:
        return -1


def awareness_name(aw: int) -> str:
    return {0: "Unaware", 1: "System", 2: "Per-Monitor", -1: "Unknown"}.get(
        aw, f"Unknown({aw})"
    )


def get_dpi_for_window(hwnd: int) -> int:
    try:
        fn = user32.GetDpiForWindow
        fn.argtypes = [wt.HWND]
        fn.restype = wt.UINT
        dpi = int(fn(hwnd))
        if dpi > 0:
            return dpi
    except Exception:
        pass
    return get_system_dpi()


def get_system_dpi() -> int:
    try:
        hdc = user32.GetDC(None)
        if hdc:
            try:
                dpi = int(gdi32.GetDeviceCaps(hdc, LOGPIXELSX))
                if dpi > 0:
                    return dpi
            finally:
                user32.ReleaseDC(None, hdc)
    except Exception:
        pass
    return 96


# ---------------------------------------------------------------- 提权

def is_process_elevated(pid: int) -> Optional[bool]:
    hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not hproc:
        return None
    try:
        htok = wt.HANDLE()
        if not advapi32.OpenProcessToken(hproc, TOKEN_QUERY, ctypes.byref(htok)):
            return None
        try:
            elev = TOKEN_ELEVATION()
            ret = wt.DWORD()
            ok = advapi32.GetTokenInformation(
                htok, TokenElevation, ctypes.byref(elev),
                ctypes.sizeof(elev), ctypes.byref(ret),
            )
            if not ok:
                return None
            return bool(elev.TokenIsElevated)
        finally:
            kernel32.CloseHandle(htok)
    finally:
        kernel32.CloseHandle(hproc)


def self_is_elevated() -> bool:
    return bool(is_process_elevated(int(kernel32.GetCurrentProcessId())))


def self_elevate(script_path: str, extra_args: str = "",
                 cwd: Optional[str] = None) -> int:
    """以管理员身份重新启动本脚本。返回 ShellExecuteW 原始返回值：
    > 32 成功；1223/5 通常是用户取消 UAC 或权限被拒。
    """
    exe = sys.executable
    params = f'"{os.path.abspath(script_path)}"'
    if extra_args:
        params += " " + extra_args
    workdir = cwd or os.path.dirname(os.path.abspath(script_path))
    ctypes.set_last_error(0)
    rc = shell32.ShellExecuteW(None, "runas", exe, params, workdir, 1)
    rc_int = int(rc or 0)
    if rc_int <= 32:
        err = ctypes.get_last_error()
        # 有些系统把取消码放在 last error
        if err:
            return err
        return rc_int
    return rc_int


def self_elevate_exe(exe_path: str, extra_args: str = "",
                     cwd: Optional[str] = None) -> int:
    """以管理员身份重新启动一个 exe（用于 PyInstaller 打包后的自身）。"""
    params = extra_args or ""
    workdir = cwd or os.path.dirname(os.path.abspath(exe_path))
    ctypes.set_last_error(0)
    rc = shell32.ShellExecuteW(
        None, "runas", os.path.abspath(exe_path), params, workdir, 1
    )
    rc_int = int(rc or 0)
    if rc_int <= 32:
        err = ctypes.get_last_error()
        return err or rc_int
    return rc_int


def message_box(text: str, title: str = "提示", flags: int = MB_ICONINFORMATION) -> int:
    return int(user32.MessageBoxW(None, text, title, MB_OK | flags))


# ---------------------------------------------------------------- 单实例

_mutex_handle = None


def acquire_single_instance(name: str = "Local\\KJJ_FinderLive_Toggle") -> bool:
    """返回 False 表示已有实例在运行（互斥体句柄保持到进程结束）。"""
    global _mutex_handle
    ctypes.set_last_error(0)
    h = kernel32.CreateMutexW(None, False, name)
    if not h:
        return True  # 无法创建互斥体时不阻止使用
    _mutex_handle = h
    return ctypes.get_last_error() != ERROR_ALREADY_EXISTS


# ---------------------------------------------------------------- 窗口信息

def get_window_pid(hwnd: int) -> int:
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def get_window_thread_id(hwnd: int) -> int:
    pid = wt.DWORD()
    return int(user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)))


def get_window_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    n = user32.GetClassNameW(hwnd, buf, len(buf))
    return buf.value if n else ""


def get_window_text(hwnd: int) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(max(n + 1, 2))
    user32.GetWindowTextW(hwnd, buf, len(buf))
    return buf.value


def get_client_size(hwnd: int) -> tuple[int, int]:
    r = wt.RECT()
    if not user32.GetClientRect(hwnd, ctypes.byref(r)):
        return 0, 0
    return max(0, r.right - r.left), max(0, r.bottom - r.top)


def get_window_rect(hwnd: int) -> tuple[int, int, int, int]:
    r = wt.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return 0, 0, 0, 0
    return r.left, r.top, r.right, r.bottom


def get_process_image_path(pid: int) -> Optional[str]:
    if not pid:
        return None
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(len(buf))
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
        return None
    finally:
        kernel32.CloseHandle(h)


def get_process_image_name(pid: int) -> Optional[str]:
    path = get_process_image_path(pid)
    return os.path.basename(path) if path else None


def is_window_visible(hwnd: int) -> bool:
    return bool(user32.IsWindowVisible(hwnd))


def is_window_iconic(hwnd: int) -> bool:
    return bool(user32.IsIconic(hwnd))


def is_window_hung(hwnd: int) -> bool:
    try:
        return bool(user32.IsHungAppWindow(hwnd))
    except Exception:
        return False


def is_window_valid(hwnd: int) -> bool:
    return bool(hwnd) and bool(user32.IsWindow(hwnd))


def get_foreground_window() -> int:
    h = user32.GetForegroundWindow()
    return int(h) if h else 0


# ---------------------------------------------------------------- 目标窗口

@dataclass(frozen=True)
class TargetWindow:
    hwnd: int
    pid: int
    class_name: str
    title: str
    process_name: Optional[str]
    visible: bool
    iconic: bool
    client_w: int
    client_h: int
    elevated: Optional[bool]


DEFAULT_PROCESS = "finderlive.exe"
DEFAULT_CLASS = "FinderLiveMainWnd"
DEFAULT_TITLE_KEYWORD = "视频号直播"


def find_target(process_name: str = DEFAULT_PROCESS,
                class_name: str = DEFAULT_CLASS,
                title_keyword: str = DEFAULT_TITLE_KEYWORD) -> Optional[TargetWindow]:
    """按类名/进程名/标题查找直播助手主窗口。优先可见且非最小化。"""
    found: list[TargetWindow] = []

    def _cb(hwnd, _lparam):
        h = int(hwnd) if hwnd else 0
        if not h:
            return True
        cls = get_window_class(h)
        title = get_window_text(h)
        pid = get_window_pid(h)
        proc = get_process_image_name(pid) if pid else None

        cls_ok = cls == class_name
        title_ok = bool(title_keyword) and title_keyword in title
        proc_ok = bool(proc) and proc.lower() == process_name.lower()
        if cls_ok or (title_ok and (proc_ok or proc is None)):
            cw, ch = get_client_size(h)
            found.append(TargetWindow(
                hwnd=h,
                pid=pid,
                class_name=cls,
                title=title,
                process_name=proc,
                visible=is_window_visible(h),
                iconic=is_window_iconic(h),
                client_w=cw,
                client_h=ch,
                elevated=is_process_elevated(pid) if pid else None,
            ))
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    if not found:
        return None

    def _rank(t: TargetWindow):
        return (
            1 if t.iconic else 0,
            0 if t.visible else 1,
            -(t.client_w * t.client_h),
        )

    found.sort(key=_rank)
    return found[0]


def validate_target(tw: Optional[TargetWindow],
                    process_name: str = DEFAULT_PROCESS,
                    class_name: str = DEFAULT_CLASS) -> bool:
    if not tw or not tw.hwnd:
        return False
    h = tw.hwnd
    if not is_window_valid(h):
        return False
    if get_window_class(h) != class_name:
        return False
    pid = get_window_pid(h)
    if not pid:
        return False
    proc = get_process_image_name(pid)
    if proc and process_name and proc.lower() != process_name.lower():
        return False
    return True


def target_is_usable(tw: TargetWindow) -> tuple[bool, str]:
    """触发前检查；返回 (可用, 中文原因)。"""
    if not is_window_valid(tw.hwnd):
        return False, "目标窗口已关闭"
    if is_window_iconic(tw.hwnd):
        return False, "目标窗口已最小化，已跳过"
    if not is_window_visible(tw.hwnd):
        return False, "目标窗口不可见，已跳过"
    if is_window_hung(tw.hwnd):
        return False, "目标窗口无响应，已跳过"
    return True, ""


def restore_and_activate(hwnd: int) -> None:
    """仅用于配置阶段的“拾取坐标”，绝不在触发点击路径调用。"""
    if is_window_iconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    user32.SetForegroundWindow(hwnd)


# ---------------------------------------------------------------- 坐标

def get_cursor_pos() -> tuple[int, int]:
    pt = wt.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def screen_to_client(hwnd: int, x: int, y: int) -> Optional[tuple[int, int]]:
    pt = wt.POINT(x, y)
    if not user32.ScreenToClient(hwnd, ctypes.byref(pt)):
        return None
    return int(pt.x), int(pt.y)


def client_to_screen(hwnd: int, x: int, y: int) -> Optional[tuple[int, int]]:
    pt = wt.POINT(x, y)
    if not user32.ClientToScreen(hwnd, ctypes.byref(pt)):
        return None
    return int(pt.x), int(pt.y)


def is_point_in_client(hwnd: int, sx: int, sy: int) -> bool:
    pt = screen_to_client(hwnd, sx, sy)
    if pt is None:
        return False
    cw, ch = get_client_size(hwnd)
    return 0 <= pt[0] < cw and 0 <= pt[1] < ch


@dataclass(frozen=True)
class WindowAtPoint:
    hwnd: int
    root_hwnd: int
    pid: int
    class_name: str
    title: str


def window_at_point(x: int, y: int) -> Optional[WindowAtPoint]:
    """仅供拾取坐标时校验光标下是否为直播助手（触发点击时不用）。"""
    h = user32.WindowFromPoint(wt.POINT(x, y))
    if not h:
        return None
    h = int(h)
    root = user32.GetAncestor(h, GA_ROOT)
    root = int(root) if root else h
    pid = get_window_pid(root)
    return WindowAtPoint(
        hwnd=h,
        root_hwnd=root,
        pid=pid,
        class_name=get_window_class(root),
        title=get_window_text(root),
    )


def get_capture_hwnd(hwnd: int) -> int:
    """目标线程当前是否仍持有鼠标捕获（用于点击后的看门狗）。"""
    tid = get_window_thread_id(hwnd)
    if not tid:
        return 0
    gti = GUITHREADINFO()
    gti.cbSize = ctypes.sizeof(GUITHREADINFO)
    if not user32.GetGUIThreadInfo(tid, ctypes.byref(gti)):
        return 0
    return int(gti.hwndCapture) if gti.hwndCapture else 0


def is_key_down(vk: int) -> bool:
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def post_mouse_click(hwnd: int, x: int, y: int, *,
                     move: bool = True, move_delay_ms: int = 0,
                     hold_ms: int = 10) -> list[int]:
    """向目标窗口静默投递鼠标点击。返回每个 PostMessage 的返回值（仅供诊断）。"""
    import time

    lparam = ((y & 0xFFFF) << 16) | (x & 0xFFFF)
    results: list[int] = []
    if move:
        results.append(int(user32.PostMessageW(hwnd, WM_MOUSEMOVE, 0, lparam)))
        if move_delay_ms > 0:
            time.sleep(move_delay_ms / 1000.0)
    results.append(int(user32.PostMessageW(hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lparam)))
    if hold_ms > 0:
        time.sleep(hold_ms / 1000.0)
    results.append(int(user32.PostMessageW(hwnd, WM_LBUTTONUP, 0, lparam)))
    return results


def send_message_timeout(hwnd: int, msg: int, wparam: int, lparam: int,
                         timeout_ms: int = 2000) -> int:
    result = ctypes.c_size_t(0)
    lr = user32.SendMessageTimeoutW(hwnd, msg, wparam, lparam, 0x0002,  # SMTO_ABORTIFHUNG
                                    timeout_ms, ctypes.byref(result))
    return int(lr)
