"""plugin_install.py — 自动定位直播助手插件目录并安装/更新 fl_control.dll。

用于：
- 主界面的“修复/更新插件”
- 安装包在安装完成后自动把插件放进直播助手
- `main.py --install-plugin` 命令行方式
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
from pathlib import Path


def resource_root() -> Path:
    """源码运行=脚本目录；PyInstaller 单文件=_MEIPASS。"""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    return Path(__file__).resolve().parent


def bundled_plugin_path() -> Path | None:
    """查找随程序分发的 fl_control.dll。"""
    roots = [resource_root(), Path(__file__).resolve().parent]
    for root in roots:
        for rel in (
            Path("plugins") / "fl_control.dll",
            Path("payload") / "plugins" / "fl_control.dll",
            Path("payload") / "fl_control.dll",
        ):
            p = root / rel
            if p.exists():
                return p
    return None


def finderlive_base() -> Path:
    return (
        Path(os.environ.get("APPDATA", ""))
        / "Tencent"
        / "xwechat"
        / "XPlugin"
        / "Plugins"
        / "FinderLive"
    )


def _version_key(p: Path) -> int:
    try:
        return int(p.name)
    except ValueError:
        return -1


def find_plugin_dir() -> tuple[Path | None, str]:
    """返回 (直播助手 obs-plugins 目录, 来源说明)。"""
    # 1) 正在运行的直播助手：直接用它 exe 所在目录，最准确
    try:
        import winutil

        tw = winutil.find_target()
        if tw and tw.pid:
            exe = winutil.get_process_image_path(tw.pid)
            if exe:
                cand = Path(exe).parent / "obs-plugins"
                if cand.is_dir():
                    return cand, "正在运行的直播助手"
    except Exception:
        pass

    # 2) 扫描已安装版本目录，取最高版本
    base = finderlive_base()
    if base.is_dir():
        versions = [d for d in base.iterdir() if d.is_dir()]
        versions.sort(key=_version_key, reverse=True)
        for ver in versions:
            extracted = ver / "extracted"
            cand = extracted / "obs-plugins"
            if cand.is_dir() and (extracted / "finderlive.exe").exists():
                return cand, f"已安装版本 {ver.name}"

    return None, "未找到直播助手安装目录"


def target_running() -> bool:
    try:
        import winutil

        return winutil.find_target() is not None
    except Exception:
        return False


def install_plugin(plugin_src: Path | None = None) -> tuple[bool, str]:
    """把插件复制到直播助手。返回 (成功, 中文说明)。"""
    src = plugin_src or bundled_plugin_path()
    if not src or not src.exists():
        return False, "程序中没有找到 fl_control.dll，无法安装插件。"

    dest_dir, where = find_plugin_dir()
    if not dest_dir:
        return False, (
            "未找到直播助手插件目录。\n\n"
            "请先从微信里打开一次「视频号直播伴侣」，"
            "然后回到本工具点击“修复/更新插件”重试。"
        )

    dst = dest_dir / "fl_control.dll"

    def _sha(p: Path) -> str:
        h = hashlib.sha256()
        with p.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    try:
        if dst.exists() and _sha(dst) == _sha(src):
            msg = f"插件已是最新：\n{dst}\n\n（{where}）"
            if target_running():
                msg += "\n\n重启直播助手后生效。"
            return True, msg
    except OSError:
        pass

    try:
        shutil.copy2(src, dst)
    except PermissionError:
        return False, (
            "插件文件正在被直播助手使用，无法覆盖。\n\n"
            "请完全退出直播助手（需要结束 finderlive.exe 和 finderliveobs.exe），"
            "然后重试；或先关闭助手再安装。"
        )
    except OSError as exc:
        return False, f"复制插件失败：{exc}"

    running = target_running()
    msg = f"插件已安装到：\n{dst}\n\n（{where}）"
    if running:
        msg += "\n\n请完全退出并重新打开直播助手后生效。"
    return True, msg
