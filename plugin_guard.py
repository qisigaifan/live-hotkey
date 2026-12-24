"""plugin_guard.py — 后台插件守护（无界面）。

职责：在 **直播助手启动之前** 确保
    %APPDATA%\\Tencent\\xwechat\\XPlugin\\Plugins\\FinderLive\\<版本>\\extracted\\obs-plugins\\fl_control.dll
存在且为最新；之后持续监控，发现被改名/删除就补回去。

- 只读写插件文件，绝不启动、关闭或重启直播助手。
- 安装为系统启动计划任务（SYSTEM / 最高权限），先于用户登录运行。
- 日志：%ProgramData%\\KJJ\\plugin_guard.log
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import shutil
import sys
import time
from ctypes import wintypes as wt
from pathlib import Path

PLUGIN_NAME = "fl_control.dll"
PROGRAM_DATA = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "KJJ"
LOG_PATH = PROGRAM_DATA / "plugin_guard.log"
USERS_ROOT = Path(r"C:\Users")
MUTEX_NAME = "Global\\KJJ_PluginGuard"
INTERVAL = 1.5
LOG_MAX = 2 * 1024 * 1024

_mutex_handle = None


def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def source_plugin() -> Path | None:
    candidates = [
        app_dir() / "plugins" / PLUGIN_NAME,
        app_dir() / PLUGIN_NAME,
        Path(__file__).resolve().parent / "plugins" / PLUGIN_NAME,
    ]
    for p in candidates:
        if p.exists():
            return p
    return None


def log(msg: str) -> None:
    try:
        PROGRAM_DATA.mkdir(parents=True, exist_ok=True)
        try:
            if LOG_PATH.exists() and LOG_PATH.stat().st_size > LOG_MAX:
                old = LOG_PATH.with_suffix(".log.1")
                if old.exists():
                    old.unlink()
                LOG_PATH.replace(old)
        except OSError:
            pass
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def find_obs_dirs() -> list[Path]:
    out: list[Path] = []
    if not USERS_ROOT.is_dir():
        return out
    for user in USERS_ROOT.iterdir():
        base = (
            user
            / "AppData"
            / "Roaming"
            / "Tencent"
            / "xwechat"
            / "XPlugin"
            / "Plugins"
            / "FinderLive"
        )
        if not base.is_dir():
            continue
        for ver in base.iterdir():
            if not ver.is_dir():
                continue
            obs = ver / "extracted" / "obs-plugins"
            if obs.is_dir():
                out.append(obs)
    return out


def ensure_once(src: Path, src_hash: str) -> int:
    restored = 0
    for obs in find_obs_dirs():
        dst = obs / PLUGIN_NAME
        try:
            if dst.exists() and sha256(dst) == src_hash:
                continue
            shutil.copy2(src, dst)
            restored += 1
            log(f"restored: {dst}")
        except PermissionError as exc:
            log(f"locked: {dst} ({exc})")
        except Exception as exc:  # noqa: BLE001
            log(f"error: {dst} ({exc})")
    return restored


def single_instance() -> bool:
    global _mutex_handle
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
    kernel32.CreateMutexW.restype = wt.HANDLE
    ctypes.set_last_error(0)
    _mutex_handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not _mutex_handle:
        return True
    return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS


def main() -> int:
    once = "--once" in sys.argv
    if not once and not single_instance():
        return 0

    src = source_plugin()
    if not src or not src.exists():
        log("source plugin not found")
        return 1
    try:
        src_hash = sha256(src)
    except OSError as exc:
        log(f"source plugin unreadable: {exc}")
        return 1

    log(f"guard start (source={src})")
    while True:
        ensure_once(src, src_hash)
        if once:
            break
        time.sleep(INTERVAL)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
