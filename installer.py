#!/usr/bin/env python3
"""installer.py — 直播素材快捷键（视频号 / 快手 / 小红书）安装程序。

功能：
- 安装应用到用户目录（默认 %LOCALAPPDATA%\\Programs\\直播素材快捷键）
- 创建桌面 / 开始菜单快捷方式
- 自动检测直播助手插件目录并安装 fl_control.dll
- 写入卸载信息、生成卸载脚本
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import tkinter as tk
import winreg
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox, ttk

import autostart
import winutil
from plugin_install import find_plugin_dir, install_plugin

APP_NAME = "直播素材快捷键"
APP_EXE_NAME = "直播素材快捷键.exe"
GUARD_EXE_NAME = "plugin_guard.exe"
UNINSTALLER_EXE_NAME = "卸载直播素材快捷键.exe"
# 旧名称：升级时自动清理旧快捷方式/旧 exe
LEGACY_APP_NAMES = ("视频号快捷键",)
VERSION = "2.0.0"


def ensure_admin() -> None:
    """安装程序需要管理员权限（创建 SYSTEM 开机守护任务）。"""
    if "--elevated" in sys.argv:
        return
    if winutil.self_is_elevated():
        return
    if getattr(sys, "frozen", False):
        rc = winutil.self_elevate_exe(sys.executable, "--elevated")
    else:
        rc = winutil.self_elevate(
            str(Path(__file__).resolve()), "--elevated", str(Path(__file__).resolve().parent)
        )
    sys.exit(0 if rc > 32 else 1)

FONT = "Microsoft YaHei UI"
BG = "#f3f5f7"
WHITE = "#ffffff"
TEXT = "#1f2329"
MUTED = "#646a73"
LINE = "#e5e6eb"
GREEN = "#07c160"
GREEN_DARK = "#06ad56"
GREEN_SOFT = "#eef9f2"
RED = "#e34d59"
PILL_BG = "#f2f3f5"


def payload_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / "payload"
    return Path(__file__).resolve().parent


def existing_install_dir() -> Path | None:
    """读取上一次安装的位置（用于升级时自动选中）。"""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Uninstall\KJJ",
        ) as key:
            val = winreg.QueryValueEx(key, "InstallLocation")[0]
        p = Path(val)
        if p.is_dir():
            return p
    except Exception:
        pass
    return None


def default_install_dir() -> Path:
    existing = existing_install_dir()
    if existing:
        return existing
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return base / "Programs" / APP_NAME


def _ps(cmd: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=0x08000000,  # CREATE_NO_WINDOW
    )


def running_processes() -> list[str]:
    """返回正在运行的新/旧版工具进程名（不含 .exe）。"""
    names = (APP_NAME, *LEGACY_APP_NAMES)
    arr = ",".join(_q(n) for n in names)
    r = _ps(
        "Get-Process -ErrorAction SilentlyContinue | "
        f"Where-Object {{ $_.ProcessName -in @({arr}) }} | "
        "Select-Object -ExpandProperty ProcessName"
    )
    return [x.strip() for x in (r.stdout or "").splitlines() if x.strip()]


def _q(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def make_shortcut(lnk: Path, target: Path, workdir: Path) -> bool:
    cmd = f"""
$ws = New-Object -ComObject WScript.Shell
$s = $ws.CreateShortcut({_q(str(lnk))})
$s.TargetPath = {_q(str(target))}
$s.WorkingDirectory = {_q(str(workdir))}
$s.IconLocation = {_q(str(target))} + ',0'
$s.Description = '直播素材快捷键'
$s.Save()
"""
    try:
        r = _ps(cmd)
        return r.returncode == 0 and lnk.exists()
    except Exception:
        return False


def cleanup_legacy_dirs(
    old_dirs: list[Path | None],
    install_dir: Path,
    desktop: Path,
    start_menu: Path,
) -> list[str]:
    """删除旧名「视频号快捷键」的快捷方式、旧 exe 和旧目录里的已知文件。"""
    msgs: list[str] = []

    for legacy in LEGACY_APP_NAMES:
        for lnk in (desktop / f"{legacy}.lnk", start_menu / f"{legacy}.lnk"):
            try:
                if lnk.exists():
                    lnk.unlink()
                    msgs.append(f"已清理旧快捷方式：{lnk}")
            except OSError as exc:
                msgs.append(f"清理旧快捷方式失败：{lnk}（{exc}）")

    for d in dict.fromkeys(p for p in old_dirs if p):
        if not d.is_dir():
            continue
        for legacy in LEGACY_APP_NAMES:
            exe = d / f"{legacy}.exe"
            try:
                if exe.exists():
                    exe.unlink()
                    msgs.append(f"已清理旧程序：{exe}")
            except OSError as exc:
                msgs.append(f"清理旧程序失败：{exe}（{exc}）")
        if d.resolve() != install_dir.resolve():
            for rel in ("README.md", "uninstall.ps1", "plugins/fl_control.dll"):
                p = d / rel
                try:
                    if p.exists():
                        p.unlink()
                        msgs.append(f"已清理旧文件：{p}")
                except OSError as exc:
                    msgs.append(f"清理旧文件失败：{p}（{exc}）")
            try:
                plug = d / "plugins"
                if plug.is_dir() and not any(plug.iterdir()):
                    plug.rmdir()
                if not any(d.iterdir()):
                    d.rmdir()
                    msgs.append(f"已删除旧安装目录：{d}")
            except OSError:
                pass
    return msgs


def uninstall_script(install_dir: Path) -> str:
    legacy_lines = ""
    for legacy in LEGACY_APP_NAMES:
        legacy_lines += (
            f"Remove-Item (Join-Path ([Environment]::GetFolderPath('Desktop')) "
            f"'{legacy}.lnk') -Force -ErrorAction SilentlyContinue\n"
        )
        legacy_lines += (
            f"Remove-Item (Join-Path $env:APPDATA "
            f"'Microsoft\\Windows\\Start Menu\\Programs\\{legacy}.lnk') "
            f"-Force -ErrorAction SilentlyContinue\n"
        )
    template = r"""$ErrorActionPreference = 'SilentlyContinue'
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    $script = $PSCommandPath
    if (-not $script) { $script = $MyInvocation.MyCommand.Path }
    Start-Process powershell.exe -Verb RunAs -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File',"`"$script`""
    exit
}
$dir = __DIR__
Set-Location C:\
# 关闭快捷键工具本身（不碰直播助手 finderlive）
Get-Process -Name '__APP_NAME__','视频号快捷键' -ErrorAction SilentlyContinue | Stop-Process -Force

# 停止并删除插件守护任务/程序（只动我们自己的后台程序）
Stop-ScheduledTask -TaskName '__GUARD_TASK__' -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName '__GUARD_TASK__' -Confirm:$false -ErrorAction SilentlyContinue
Get-Process -Name 'plugin_guard' -ErrorAction SilentlyContinue | Stop-Process -Force
Remove-Item (Join-Path $env:ProgramData 'KJJ') -Recurse -Force -ErrorAction SilentlyContinue

# 删除主程序开机自启任务
Unregister-ScheduledTask -TaskName '__MAIN_TASK__' -Confirm:$false -ErrorAction SilentlyContinue

# 清理新/旧快捷方式
Remove-Item (Join-Path ([Environment]::GetFolderPath('Desktop')) '__APP_NAME__.lnk') -Force -ErrorAction SilentlyContinue
Remove-Item (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\__APP_NAME__.lnk') -Force -ErrorAction SilentlyContinue
__LEGACY__
# 自动移除助手插件（不关闭、不重启直播助手；被占用时改名并计划重启后删除）
$needPending = @()
$base = Join-Path $env:APPDATA 'Tencent\xwechat\XPlugin\Plugins\FinderLive'
Get-ChildItem $base -Directory -ErrorAction SilentlyContinue | Sort-Object Name -Descending | ForEach-Object {
    $dll = Join-Path $_.FullName 'extracted\obs-plugins\fl_control.dll'
    if (Test-Path $dll) {
        try {
            Remove-Item $dll -Force -ErrorAction Stop
        } catch {
            $renamed = "${dll}.uninstalled"
            try {
                Rename-Item $dll $renamed -Force -ErrorAction Stop
                try { Remove-Item $renamed -Force -ErrorAction Stop } catch { $needPending += $renamed }
            } catch {
                $needPending += $dll
            }
        }
    }
}
if ($needPending.Count -gt 0) {
    $pk = 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager'
    $item = Get-ItemProperty -Path $pk -Name PendingFileRenameOperations -ErrorAction SilentlyContinue
    $ops = @($item.PendingFileRenameOperations)
    foreach ($p in $needPending) { $ops += "\??\$p"; $ops += "" }
    Set-ItemProperty -Path $pk -Name PendingFileRenameOperations -Value $ops -Type MultiString
}

# 配置/卸载项
Remove-Item 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\KJJ' -Recurse -Force -ErrorAction SilentlyContinue
Remove-Item (Join-Path $env:APPDATA 'KJJ') -Recurse -Force -ErrorAction SilentlyContinue

# 删除安装目录
Start-Process cmd -ArgumentList '/c','cd /d C:\ & timeout /t 2 >nul & rmdir /s /q "' + $dir + '"' -WorkingDirectory $env:SystemRoot -WindowStyle Hidden
"""
    return (
        template.replace("__DIR__", _q(str(install_dir)))
        .replace("__GUARD_TASK__", autostart.GUARD_TASK)
        .replace("__MAIN_TASK__", autostart.MAIN_TASK)
        .replace("__APP_NAME__", APP_NAME)
        .replace("__LEGACY__", legacy_lines)
    )


class InstallerApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.installing = False
        self.installed = False
        try:
            self.scale = max(1.0, root.winfo_fpixels("1i") / 96.0)
        except Exception:
            self.scale = 1.0

        self.payload = payload_root()
        self.app_src = self.payload / APP_EXE_NAME
        self.plugin_src = self.payload / "plugins" / "fl_control.dll"
        self.guard_src = self.payload / GUARD_EXE_NAME
        self.uninstaller_src = self.payload / UNINSTALLER_EXE_NAME
        self.readme_src = self.payload / "README.md"

        self._setup_style()
        self._build_ui()
        self._detect_assistant()
        self.root.after(200, self._check_payload)

    def _w(self, n: int) -> int:
        return int(n * self.scale)

    def _setup_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(".", font=(FONT, 10))
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont"):
            try:
                tkfont.nametofont(name).configure(family=FONT, size=10)
            except Exception:
                pass
        style.configure(
            "Accent.TButton",
            background=GREEN,
            foreground="white",
            borderwidth=0,
            padding=(self._w(18), self._w(7)),
            font=(FONT, 10),
        )
        style.map(
            "Accent.TButton",
            background=[("active", GREEN_DARK), ("disabled", "#b7e6c8")],
            foreground=[("disabled", "white")],
        )
        style.configure(
            "Ghost.TButton",
            background=PILL_BG,
            foreground=TEXT,
            borderwidth=0,
            padding=(self._w(12), self._w(5)),
        )
        style.map("Ghost.TButton", background=[("active", "#e6e8eb")])
        style.configure("TEntry", padding=self._w(5))

    def _build_ui(self) -> None:
        self.root.title(f"{APP_NAME} 安装程序")
        self.root.geometry(f"{self._w(640)}x{self._w(540)}")
        self.root.resizable(False, False)
        self.root.configure(bg=BG)
        try:
            ico = self.payload / "app.ico"
            if ico.exists():
                self.root.iconbitmap(default=str(ico))
        except Exception:
            pass

        wrap = tk.Frame(self.root, bg=BG)
        wrap.pack(fill="both", expand=True, padx=self._w(16), pady=self._w(14))

        header = tk.Frame(wrap, bg=WHITE)
        header.pack(fill="x")
        hp = tk.Frame(header, bg=WHITE)
        hp.pack(fill="x", padx=self._w(18), pady=self._w(14))
        tk.Label(
            hp,
            text="▶",
            bg=GREEN,
            fg="white",
            font=(FONT, 13, "bold"),
            padx=self._w(9),
            pady=self._w(4),
        ).pack(side="left")
        tb = tk.Frame(hp, bg=WHITE)
        tb.pack(side="left", padx=(self._w(12), 0))
        tk.Label(
            tb, text=f"安装 {APP_NAME}", bg=WHITE, fg=TEXT,
            font=(FONT, 15, "bold"), anchor="w",
        ).pack(anchor="w")
        tk.Label(
            tb,
            text="视频号 · 快手 · 小红书 — 全局快捷键切换画面源 · 最小化/被遮挡也能用",
            bg=WHITE,
            fg=MUTED,
            font=(FONT, 9),
            anchor="w",
        ).pack(anchor="w")

        body = tk.Frame(wrap, bg=WHITE)
        body.pack(fill="both", expand=True, pady=(self._w(10), 0))
        bp = tk.Frame(body, bg=WHITE)
        bp.pack(fill="both", expand=True, padx=self._w(18), pady=self._w(14))

        tk.Label(
            bp, text="安装位置", bg=WHITE, fg=MUTED, font=(FONT, 9), anchor="w"
        ).pack(fill="x")
        path_row = tk.Frame(bp, bg=WHITE)
        path_row.pack(fill="x", pady=(self._w(4), self._w(10)))
        self.path_var = tk.StringVar(value=str(default_install_dir()))
        self.path_entry = ttk.Entry(path_row, textvariable=self.path_var)
        self.path_entry.pack(side="left", fill="x", expand=True)
        ttk.Button(
            path_row, text="浏览…", style="Ghost.TButton", command=self._browse
        ).pack(side="left", padx=(self._w(6), 0))

        self.desktop_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            bp, text="创建桌面快捷方式", variable=self.desktop_var
        ).pack(anchor="w", pady=(0, self._w(8)))

        self.assistant_var = tk.StringVar(value="正在检测直播助手…")
        tk.Label(
            bp,
            textvariable=self.assistant_var,
            bg=WHITE,
            fg=MUTED,
            font=(FONT, 9),
            justify="left",
            anchor="w",
            wraplength=self._w(560),
        ).pack(fill="x", pady=(0, self._w(8)))

        self.log_text = tk.Text(
            bp,
            height=8,
            bg="#fafbfc",
            fg=MUTED,
            relief="flat",
            font=(FONT, 9),
            wrap="word",
            padx=self._w(8),
            pady=self._w(6),
        )
        self.log_text.pack(fill="both", expand=True)
        self.log_text.configure(state="disabled")

        footer = tk.Frame(wrap, bg=WHITE)
        footer.pack(fill="x", pady=(self._w(10), 0))
        fp = tk.Frame(footer, bg=WHITE)
        fp.pack(fill="x", padx=self._w(18), pady=self._w(10))
        self.install_btn = ttk.Button(
            fp, text="开始安装", style="Accent.TButton", command=self.on_install
        )
        self.install_btn.pack(side="right")
        ttk.Button(
            fp, text="退出", style="Ghost.TButton", command=self.root.destroy
        ).pack(side="right", padx=(0, self._w(8)))
        self.status_var = tk.StringVar(value="准备就绪")
        tk.Label(
            fp, textvariable=self.status_var, bg=WHITE, fg=MUTED, font=(FONT, 9)
        ).pack(side="left")

    def _browse(self) -> None:
        d = filedialog.askdirectory(parent=self.root, title="选择安装位置")
        if d:
            self.path_var.set(d)

    def log(self, msg: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{time.strftime('%H:%M:%S')}] {msg}\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")
        self.root.update_idletasks()

    def _check_payload(self) -> None:
        missing = [
            str(p)
            for p in (
                self.app_src,
                self.plugin_src,
                self.guard_src,
                self.uninstaller_src,
            )
            if not p.exists()
        ]
        if missing:
            self.log("安装包不完整，缺少：")
            for m in missing:
                self.log("  " + m)
            self.install_btn.configure(state="disabled")
            self.status_var.set("安装包不完整")
        else:
            self.log("安装包校验完成。")

    def _detect_assistant(self) -> None:
        try:
            d, where = find_plugin_dir()
        except Exception as exc:  # noqa: BLE001
            d, where = None, f"检测失败：{exc}"
        if d:
            self.assistant_var.set(f"已检测到直播助手（{where}）：\n{d}")
            self.log(f"直播助手插件目录：{d}")
        else:
            self.assistant_var.set(
                "未检测到直播助手。请先从微信打开一次「视频号直播伴侣」；"
                "安装后也可以在工具里点“修复插件”重试。"
            )
            self.log("未检测到直播助手插件目录（可稍后修复）。")

    def on_install(self) -> None:
        if self.installing:
            return
        if self.installed:
            self.root.destroy()
            return
        self.installing = True
        self.install_btn.configure(state="disabled", text="正在安装…")
        self.status_var.set("正在安装…")
        self.root.configure(cursor="watch")
        try:
            self._do_install()
        except Exception as exc:  # noqa: BLE001
            self.log(f"安装失败：{exc!r}")
            self.status_var.set("安装失败")
            messagebox.showerror("安装失败", str(exc), parent=self.root)
        finally:
            self.root.configure(cursor="")
            self.installing = False
            self.install_btn.configure(state="normal")

    def _auto_start_main_enabled(self) -> bool:
        cfg = Path(os.environ.get("APPDATA", "")) / "KJJ" / "config.json"
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            return bool(data.get("auto_start_main", True))
        except Exception:
            return True

    def _install_guard(self) -> bool:
        """强制安装开机插件守护（无界面、只修文件、不碰直播助手进程）。"""
        if not self.guard_src.exists():
            self.log("安装包缺少 plugin_guard.exe，无法安装开机守护。")
            return False
        guard_dir = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "KJJ"
        try:
            guard_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.log(f"无法创建守护目录：{exc}")
            return False

        autostart.stop_task(autostart.GUARD_TASK)
        autostart.kill_process("plugin_guard")
        autostart.unregister_guard_task()

        for rel in (GUARD_EXE_NAME, Path("plugins") / "fl_control.dll"):
            p = guard_dir / rel
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass

        try:
            shutil.copy2(self.guard_src, guard_dir / GUARD_EXE_NAME)
            plug_dir = guard_dir / "plugins"
            plug_dir.mkdir(exist_ok=True)
            shutil.copy2(self.plugin_src, plug_dir / "fl_control.dll")
            self.log(f"已安装插件守护：{guard_dir / GUARD_EXE_NAME}")
        except OSError as exc:
            self.log(f"复制守护程序失败：{exc}")
            return False

        ok, msg = autostart.register_guard_task(
            str(guard_dir / GUARD_EXE_NAME), str(guard_dir)
        )
        self.log("开机插件守护：" + msg)
        if ok:
            ok2, msg2 = autostart.start_task(autostart.GUARD_TASK)
            self.log("启动守护：" + msg2)
        return ok

    def _do_install(self) -> None:
        running = running_processes()
        if running:
            raise RuntimeError(
                "请先完全关闭正在运行的工具："
                + "、".join(running)
                + "。\n关闭后再重新点击“开始安装”。"
            )

        old_install_dir = existing_install_dir()
        install_dir = Path(self.path_var.get().strip())
        if not install_dir.is_absolute():
            install_dir = default_install_dir()
            self.path_var.set(str(install_dir))
        try:
            install_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise RuntimeError(f"无法创建安装目录：{exc}") from exc

        target_exe = install_dir / APP_EXE_NAME
        if target_exe.exists():
            self.log("检测到已安装版本，将覆盖升级。")
        try:
            shutil.copy2(self.app_src, target_exe)
            self.log(f"已复制程序：{target_exe}")
        except PermissionError as exc:
            raise RuntimeError(
                f"程序文件正在运行或被占用。请先关闭已运行的“{APP_NAME}”，再重试。"
            ) from exc

        if self.readme_src.exists():
            try:
                shutil.copy2(self.readme_src, install_dir / "README.md")
                self.log("已复制使用说明。")
            except OSError:
                pass

        plugin_dir = install_dir / "plugins"
        plugin_dir.mkdir(exist_ok=True)
        try:
            shutil.copy2(self.plugin_src, plugin_dir / "fl_control.dll")
            self.log("已复制控制插件到安装目录。")
        except OSError as exc:
            self.log(f"复制安装目录插件失败：{exc}")

        # 自动检测直播助手并安装插件
        self.log("正在检测直播助手并安装控制插件…")
        ok, msg = install_plugin(self.plugin_src)
        if ok:
            self.log("直播助手插件：" + msg.replace("\n", " ")[:200])
        else:
            self.log("直播助手插件安装未完成：" + msg.replace("\n", " ")[:200])

        # 快捷方式
        desktop = Path(os.environ.get("USERPROFILE", "")) / "Desktop"
        try:
            if self.desktop_var.get():
                lnk = desktop / f"{APP_NAME}.lnk"
                if make_shortcut(lnk, target_exe, install_dir):
                    self.log(f"已创建桌面快捷方式：{lnk}")
                else:
                    self.log("创建桌面快捷方式失败（可手动创建）。")
        except Exception as exc:  # noqa: BLE001
            self.log(f"桌面快捷方式异常：{exc!r}")

        start_menu = (
            Path(os.environ.get("APPDATA", ""))
            / "Microsoft"
            / "Windows"
            / "Start Menu"
            / "Programs"
        )
        try:
            start_menu.mkdir(parents=True, exist_ok=True)
            lnk = start_menu / f"{APP_NAME}.lnk"
            if make_shortcut(lnk, target_exe, install_dir):
                self.log(f"已创建开始菜单快捷方式：{lnk}")
        except Exception as exc:  # noqa: BLE001
            self.log(f"开始菜单快捷方式异常：{exc!r}")

        # 清理旧版（旧名）快捷方式、旧 exe 和旧目录已知文件
        for msg in cleanup_legacy_dirs(
            [old_install_dir, install_dir], install_dir, desktop, start_menu
        ):
            self.log(msg)

        # 把快手/小红书的快捷方式改为受控启动（不影响视频号）
        try:
            import platforms
            p_msgs, p_errs = platforms.ensure_shortcuts_patched()
            for m in p_msgs:
                self.log(m)
            for e in p_errs:
                self.log(e)
            if not p_msgs and not p_errs:
                self.log("未发现需要修改的快手/小红书快捷方式（可能尚未安装或已是受控启动）。")
        except Exception as exc:  # noqa: BLE001
            self.log(f"设置快手/小红书受控启动快捷方式失败：{exc!r}")

        # 强制安装开机插件守护（不提供关闭选项）
        guard_ok = self._install_guard()

        # 主程序开机自启：默认开启；更新时尊重用户在软件内的设置
        try:
            if self._auto_start_main_enabled():
                ok2, msg2 = autostart.register_main_task(
                    str(target_exe), "", str(install_dir)
                )
            else:
                ok2, msg2 = autostart.unregister_main_task()
            self.log("主程序开机自启：" + msg2)
        except Exception as exc:  # noqa: BLE001
            self.log(f"主程序开机自启设置失败：{exc!r}")

        # 卸载程序 exe + 注册表
        try:
            self.log("正在安装卸载程序…")
            shutil.copy2(
                self.uninstaller_src, install_dir / UNINSTALLER_EXE_NAME
            )
            old_ps1 = install_dir / "uninstall.ps1"
            try:
                if old_ps1.exists():
                    old_ps1.unlink()
            except OSError:
                pass
            self._write_uninstall_registry(install_dir, target_exe)
            self.log(f"已安装卸载程序：{UNINSTALLER_EXE_NAME}")
        except Exception as exc:  # noqa: BLE001
            self.log(f"写入卸载信息失败：{exc!r}")

        self.installed = True
        self.status_var.set("安装完成")
        self.install_btn.configure(text="完成")
        self.log("安装完成。")
        extra = ""
        if not ok:
            extra = (
                "\n\n注意：直播助手插件尚未安装成功。\n"
                "请先打开一次直播助手，然后在工具里点“修复插件”。"
            )
        messagebox.showinfo(
            "安装完成",
            f"{APP_NAME} 已安装到：\n{install_dir}\n\n"
            "可以从桌面 / 开始菜单的快捷方式启动。\n"
            "视频号：已自动安装控制插件；快手 / 小红书：快捷方式已改为受控启动，"
            "如果助手正在运行，请先正常关闭，再从桌面/开始菜单图标重新打开即可直接连接"
            "（工具不会强制重启直播助手）。\n"
            "「插件守护」已安装，会在每次开机时自动修复视频号插件；"
            "本次安装不会关闭直播助手。"
            + extra,
            parent=self.root,
        )

    def _write_uninstall_registry(self, install_dir: Path, exe: Path) -> None:
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\KJJ"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_NAME)
            winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, VERSION)
            winreg.SetValueEx(key, "Publisher", 0, winreg.REG_SZ, "KJJ")
            winreg.SetValueEx(key, "InstallLocation", 0, winreg.REG_SZ, str(install_dir))
            winreg.SetValueEx(key, "DisplayIcon", 0, winreg.REG_SZ, str(exe))
            winreg.SetValueEx(key, "NoModify", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(key, "NoRepair", 0, winreg.REG_DWORD, 1)
            unins = install_dir / UNINSTALLER_EXE_NAME
            cmd = '"' + str(unins) + '"'
            winreg.SetValueEx(key, "UninstallString", 0, winreg.REG_SZ, cmd)


def main() -> int:
    ensure_admin()
    root = tk.Tk()
    InstallerApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
