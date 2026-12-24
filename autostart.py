"""autostart.py — 管理主程序与插件守护的 Windows 计划任务。

主程序：用户登录时以最高权限启动（避免 UAC），默认开启，可在软件内开关。
插件守护：系统启动时以 SYSTEM + 最高权限运行，安装包强制安装，不提供关闭选项。
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

MAIN_TASK = "KJJ_HotkeyApp"
GUARD_TASK = "KJJPluginGuard"


def _ps(cmd: str) -> subprocess.CompletedProcess:
    cmd = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; " + cmd
    return subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=0x08000000,  # CREATE_NO_WINDOW
    )


def _q(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def task_exists(name: str) -> bool:
    r = _ps(
        f"$t = Get-ScheduledTask -TaskName {_q(name)} -ErrorAction SilentlyContinue; "
        "if ($t) { 'YES' } else { 'NO' }"
    )
    return "YES" in (r.stdout or "")


def register_main_task(
    exe: str, arguments: str = "", workdir: str | None = None
) -> tuple[bool, str]:
    wd = workdir or str(Path(exe).resolve().parent)
    arg_part = f" -Argument {_q(arguments)}" if arguments else ""
    cmd = f"""
$action = New-ScheduledTaskAction -Execute {_q(exe)}{arg_part} -WorkingDirectory {_q(wd)}
$user = "$env:USERDOMAIN\\$env:USERNAME"
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest
Register-ScheduledTask -TaskName {_q(MAIN_TASK)} -Action $action -Trigger $trigger -Principal $principal -Force | Out-Null
"""
    r = _ps(cmd)
    if r.returncode != 0:
        return False, (r.stderr or r.stdout or "注册开机自启任务失败").strip()
    return True, "开机自动启动已开启。"



def main_task_info() -> dict | None:
    """读取当前主程序开机任务的 exe/参数/工作目录。"""
    cmd = (
        f"$t = Get-ScheduledTask -TaskName {_q(MAIN_TASK)} -ErrorAction SilentlyContinue; "
        "if ($t) { $a = $t.Actions | Select-Object -First 1; "
        "[pscustomobject]@{exe=[string]$a.Execute; args=[string]$a.Arguments; "
        "wd=[string]$a.WorkingDirectory} | ConvertTo-Json -Compress }"
    )
    r = _ps(cmd)
    raw = (r.stdout or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _norm_path(p: str) -> str:
    try:
        return os.path.normcase(os.path.normpath(os.path.expandvars(str(p or "").strip())))
    except Exception:
        return str(p or "").strip().lower()


def _norm_args(a: str) -> str:
    s = str(a or "").strip()
    while len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1]
    return " ".join(s.split()).lower()


def main_task_matches(exe: str, arguments: str = "", workdir: str | None = None) -> bool:
    """当前开机任务是否指向指定的可执行文件和参数。"""
    info = main_task_info()
    if not info:
        return False
    wd = workdir or str(Path(exe).resolve().parent)
    return (
        _norm_path(str(info.get("exe", ""))) == _norm_path(exe)
        and _norm_args(str(info.get("args", ""))) == _norm_args(arguments)
        and _norm_path(str(info.get("wd", ""))) == _norm_path(wd)
    )


def unregister_task(name: str) -> tuple[bool, str]:
    r = _ps(
        f"$t = Get-ScheduledTask -TaskName {_q(name)} -ErrorAction SilentlyContinue; "
        f"if ($t) {{ Unregister-ScheduledTask -TaskName {_q(name)} -Confirm:$false }}"
    )
    if r.returncode != 0:
        return False, (r.stderr or r.stdout or "删除计划任务失败").strip()
    return True, "已删除计划任务。"


def unregister_main_task() -> tuple[bool, str]:
    return unregister_task(MAIN_TASK)


def register_guard_task(guard_exe: str, workdir: str | None = None) -> tuple[bool, str]:
    wd = workdir or str(Path(guard_exe).resolve().parent)
    cmd = f"""
$action = New-ScheduledTaskAction -Execute {_q(guard_exe)} -WorkingDirectory {_q(wd)}
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
Register-ScheduledTask -TaskName {_q(GUARD_TASK)} -Action $action -Trigger $trigger -Principal $principal -Force | Out-Null
"""
    r = _ps(cmd)
    if r.returncode != 0:
        return False, (r.stderr or r.stdout or "注册插件守护任务失败").strip()
    return True, "插件守护任务已注册。"


def unregister_guard_task() -> tuple[bool, str]:
    return unregister_task(GUARD_TASK)


def start_task(name: str) -> tuple[bool, str]:
    r = _ps(f"Start-ScheduledTask -TaskName {_q(name)} -ErrorAction Stop")
    if r.returncode != 0:
        return False, (r.stderr or r.stdout or "启动计划任务失败").strip()
    return True, "计划任务已启动。"


def stop_task(name: str) -> tuple[bool, str]:
    r = _ps(f"Stop-ScheduledTask -TaskName {_q(name)} -ErrorAction SilentlyContinue")
    if r.returncode != 0:
        return False, (r.stderr or r.stdout or "停止计划任务失败").strip()
    return True, "已停止计划任务。"


def kill_process(image_name: str) -> None:
    """结束我们自己的后台进程（绝不用于直播助手）。"""
    _ps(f"Get-Process -Name {_q(image_name)} -ErrorAction SilentlyContinue | Stop-Process -Force")
