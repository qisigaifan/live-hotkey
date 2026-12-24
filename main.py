#!/usr/bin/env python3
"""main.py — 直播素材快捷键（视频号 / 快手 / 小红书）入口。

用法：
    python main.py                 # 自提权启动（推荐；全局快捷键在更多窗口上可用）
    python main.py --no-admin      # 不提权启动
    python main.py --diagnose      # 只测插件连接并打印素材列表（无需管理员）

快捷键永远不拦截按键；素材切换通过本地控制插件直接调用 OBS。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))
BASE = Path(__file__).resolve().parent
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else BASE

if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import winutil  # noqa: E402

AWARENESS = winutil.enable_per_monitor_v2()


def config_path() -> Path:
    """源码运行=脚本目录；打包后=%APPDATA%\\KJJ\\config.json（可写、可升级）。"""
    if FROZEN:
        d = Path(os.environ.get("APPDATA", str(Path.home()))) / "KJJ"
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            return APP_DIR / "config.json"
        return d / "config.json"
    return BASE / "config.json"


def run_diagnose() -> int:
    from platforms import KsAdapter, WxAdapter, XhsAdapter

    rc = 0
    for adapter in (WxAdapter(), KsAdapter(), XhsAdapter()):
        title = adapter.title
        try:
            snap = adapter.list_snapshot()
        except Exception as exc:  # noqa: BLE001
            print(f"=== {title}：连接失败：{exc}")
            rc = 1
            continue
        print(f"=== {title}：已连接")
        print("场景：")
        for sc in snap.scenes:
            print(f"  [{sc.key}] {sc.name}")
        print("素材：")
        for it in snap.items:
            print(
                f"  scene={it.scene_key!r} id={it.item_id!r} "
                f"visible={'显示' if it.visible else '隐藏'} name={it.name!r}"
            )
        adapter.close()
    return rc


def main() -> int:
    if "--install-plugin" in sys.argv:
        from plugin_install import install_plugin

        ok, msg = install_plugin()
        if sys.stdout is not None:
            try:
                print(("OK: " if ok else "ERROR: ") + msg)
            except Exception:
                pass
        if not ok and FROZEN and sys.stdout is None:
            winutil.message_box(msg, "插件安装失败", winutil.MB_ICONWARNING)
        return 0 if ok else 1

    if "--diagnose" in sys.argv:
        return run_diagnose()

    elevated = winutil.self_is_elevated()
    if (
        not elevated
        and "--no-admin" not in sys.argv
        and "--elevated" not in sys.argv
    ):
        if FROZEN:
            rc = winutil.self_elevate_exe(
                sys.executable, "--elevated", str(APP_DIR)
            )
        else:
            rc = winutil.self_elevate(
                str(Path(__file__).resolve()), "--elevated", str(BASE)
            )
        if rc <= 32:
            winutil.message_box(
                "无法以管理员身份启动（可能取消了 UAC）。\n\n"
                "可以双击 run_no_admin.bat 以普通权限运行；"
                "但直播助手在前台时快捷键可能无效。",
                "启动提示",
                winutil.MB_ICONWARNING,
            )
        return 0

    if not winutil.acquire_single_instance("Local\\KJJ_FinderLive_OBS_Toggle"):
        winutil.message_box("本工具已经在运行。", "提示", winutil.MB_ICONINFORMATION)
        return 0

    import tkinter as tk

    root = tk.Tk()
    try:
        dpi = winutil.get_dpi_for_window(int(root.winfo_id()))
        root.tk.call("tk", "scaling", dpi / 72.0)
    except Exception:
        pass

    from app import App

    App(root, config_path())
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
