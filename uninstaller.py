"""uninstaller.py — 可双击的卸载程序（构建为 卸载直播素材快捷键.exe）。

- 只关闭「直播素材快捷键」工具和 plugin_guard 守护；
- 不关闭、不重启直播助手；
- 删除开机任务、快捷方式、卸载项、配置和助手插件；
- 删除安装目录（延迟到本程序退出后）。
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
import time
import winreg
from pathlib import Path

APP_NAME = "直播素材快捷键"
LEGACY_NAME = "视频号快捷键"
UNINSTALLER_EXE_NAME = "卸载直播素材快捷键.exe"
CREATE_NO_WINDOW = 0x08000000

MB_YESNO = 0x04
MB_ICONWARNING = 0x30
MB_ICONINFORMATION = 0x40
IDYES = 6


def msg(text: str, title: str = "卸载直播素材快捷键", flags: int = MB_ICONINFORMATION) -> int:
    return int(ctypes.windll.user32.MessageBoxW(None, text, title, flags))


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def run(cmd: list[str]) -> None:
    try:
        subprocess.run(cmd, capture_output=True, creationflags=CREATE_NO_WINDOW)
    except Exception:
        pass


def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def registered_install_dir() -> Path | None:
    """从卸载注册项读取真正的安装目录，避免从安装包目录运行卸载时删错位置。"""
    try:
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Uninstall\KJJ",
        )
        try:
            value, _typ = winreg.QueryValueEx(key, "InstallLocation")
        finally:
            winreg.CloseKey(key)
        p = Path(value)
        return p if p.is_dir() else None
    except Exception:
        return None


def schedule_delete(target: Path, seconds: int = 8) -> None:
    try:
        subprocess.Popen(
            [
                "cmd.exe",
                "/c",
                f'cd /d C:\\ & timeout /t {seconds} >nul & rmdir /s /q "{target}"',
            ],
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        pass


def remove_path(p: Path) -> None:
    try:
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        elif p.exists():
            p.unlink()
    except Exception:
        pass


def add_pending_delete(paths: list[Path]) -> None:
    if not paths:
        return
    try:
        key = winreg.CreateKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager",
        )
        try:
            current, _typ = winreg.QueryValueEx(key, "PendingFileRenameOperations")
            ops = list(current)
        except FileNotFoundError:
            ops = []
        for p in paths:
            ops.append("\\??\\" + str(p))
            ops.append("")
        winreg.SetValueEx(
            key, "PendingFileRenameOperations", 0, winreg.REG_MULTI_SZ, ops
        )
        winreg.CloseKey(key)
    except Exception:
        pass


def main() -> None:
    if not is_admin():
        if getattr(sys, "frozen", False):
            ctypes.windll.shell32.ShellExecuteW(
                None, "runas", sys.executable, "", None, 1
            )
        else:
            ctypes.windll.shell32.ShellExecuteW(
                None,
                "runas",
                sys.executable,
                f'"{Path(__file__).resolve()}"',
                None,
                1,
            )
        return

    try:
        os.chdir("C:\\")
    except Exception:
        pass

    answer = msg(
        "确定卸载「直播素材快捷键」吗？\n\n"
        "会停止快捷键工具和插件守护，删除开机任务、快捷方式、卸载项、配置和助手插件，\n"
        "并把快手/小红书的快捷方式恢复为普通启动。\n"
        "不会关闭或重启直播助手；如果助手正在运行，插件会在下次启动时不再加载。",
        "卸载直播素材快捷键",
        MB_YESNO | MB_ICONWARNING,
    )
    if answer != IDYES:
        return

    own_dir = app_dir()
    target_dir = registered_install_dir() or own_dir

    # 只停止我们自己的程序，finderlive / finderliveobs 绝对不动
    for image in (APP_NAME + ".exe", LEGACY_NAME + ".exe", "plugin_guard.exe"):
        run(["taskkill", "/F", "/IM", image])

    for task in ("KJJPluginGuard", "KJJ_HotkeyApp"):
        run(["schtasks", "/Delete", "/TN", task, "/F"])

    # 把快手/小红书快捷方式恢复为普通启动（去掉 --inspect / 小红书改回 launcher）
    try:
        import platforms

        platforms.restore_shortcuts()
    except Exception:
        pass

    desktop = Path(os.environ.get("USERPROFILE", r"C:\Users\Administrator")) / "Desktop"
    start_menu = (
        Path(os.environ.get("APPDATA", ""))
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
    )
    for name in (APP_NAME, LEGACY_NAME):
        remove_path(desktop / f"{name}.lnk")
        remove_path(start_menu / f"{name}.lnk")

    try:
        winreg.DeleteKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Uninstall\KJJ",
        )
    except Exception:
        pass

    remove_path(Path(os.environ.get("APPDATA", "")) / "KJJ")
    remove_path(Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "KJJ")

    pending: list[Path] = []
    base = (
        Path(os.environ.get("APPDATA", ""))
        / "Tencent"
        / "xwechat"
        / "XPlugin"
        / "Plugins"
        / "FinderLive"
    )
    if base.is_dir():
        for ver in base.iterdir():
            dll = ver / "extracted" / "obs-plugins" / "fl_control.dll"
            if not dll.exists():
                continue
            try:
                dll.unlink()
            except OSError:
                renamed = dll.with_name(dll.name + ".uninstalled")
                try:
                    dll.replace(renamed)
                    try:
                        renamed.unlink()
                    except OSError:
                        pending.append(renamed)
                except OSError:
                    pending.append(dll)
    add_pending_delete(pending)

    extra = (
        "\n\n插件文件被占用，已安排下次重启后删除。"
        if pending
        else ""
    )

    # 如果卸载程序不在安装目录里（例如从安装包目录运行），直接删除真正安装目录
    direct_ok = False
    direct_tried = False
    try:
        if target_dir.resolve() != own_dir.resolve():
            direct_tried = True
            for _ in range(3):
                try:
                    shutil.rmtree(target_dir)
                    direct_ok = True
                    break
                except Exception:
                    time.sleep(0.5)
    except Exception:
        pass

    if direct_ok:
        status = f"安装目录已删除：\n{target_dir}"
    else:
        status = f"安装目录将在几秒后删除：\n{target_dir}"

    msg(
        "卸载完成。\n"
        + status
        + "\n直播助手没有被关闭；如果它正在运行，插件会在下次启动时不再加载。"
        + extra,
        "卸载直播素材快捷键",
        MB_ICONINFORMATION,
    )

    # 安装目录就是卸载程序所在目录，或直接删除失败时，退出后再删
    if not direct_ok:
        schedule_delete(target_dir, 8)


if __name__ == "__main__":
    main()
