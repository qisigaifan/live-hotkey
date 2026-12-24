"""config.py — 多平台配置（JSON，UTF-8，原子写入）。

结构（v2，多平台）：
{
  "version": 2,
  "platforms": {
    "wx":  {"scene": "场景1"},     # 各平台在工具里选中的场景名
    "ks":  {"scene": "场景一"},
    "xhs": {"scene": "场景1"}
  },
  "bindings": {
    "wx":  {"<场景名>": {"<素材键>": {"hotkey": {...}, "enabled": true, "name": "..."}}},
    "ks":  {...},
    "xhs": {...}
  },
  "auto_start_main": true,
  "options": {"poll_interval_ms": 2000}
}

旧版（v1，单平台视频号）结构：
{"scene": "...", "bindings": {"<场景名>": {"<素材键>": {...}}}, ...}
加载时自动迁移为 v2（归到 "wx" 平台）。

所有快捷键都必须由人手动录制（界面每行的“更改”按钮），程序不会自动分配。
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

from hotkeys import Combo

PLATFORMS = ("wx", "ks", "xhs")

DEFAULT_CONFIG: dict[str, Any] = {
    "version": 2,
    "platforms": {p: {"scene": ""} for p in PLATFORMS},
    "auto_start_main": True,
    "bindings": {p: {} for p in PLATFORMS},
    "options": {
        "poll_interval_ms": 2000,
        "controlled_shortcuts": True,
        "ks_exe": "",
        "xhs_exe": "",
    },
}


def _empty_platforms(data: dict | None = None) -> dict[str, dict]:
    out = {p: {"scene": ""} for p in PLATFORMS}
    if isinstance(data, dict):
        for p in PLATFORMS:
            v = data.get(p)
            if isinstance(v, dict):
                if isinstance(v.get("scene"), str):
                    out[p]["scene"] = v["scene"]
    return out


def _migrate_v1(data: dict) -> dict:
    """把旧版单平台配置转换为 v2。"""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    old_scene = data.get("scene")
    if isinstance(old_scene, str):
        cfg["platforms"]["wx"]["scene"] = old_scene
    old_bindings = data.get("bindings")
    if isinstance(old_bindings, dict):
        # v1 的 bindings 直接是 {场景名: {素材键: {...}}}
        cfg["bindings"]["wx"] = copy.deepcopy(old_bindings)
    return cfg


def _merge_defaults(data: dict) -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if not isinstance(data, dict):
        return cfg
    is_v2 = (
        data.get("version") == 2
        or (
            isinstance(data.get("platforms"), dict)
            and isinstance(data.get("bindings"), dict)
            and not any(
                isinstance(v, dict) and any(
                    isinstance(x, dict) and "hotkey" in x for x in v.values()
                )
                for k, v in data["bindings"].items()
                if k not in PLATFORMS
            )
        )
    )
    if not is_v2 and ("scene" in data or "bindings" in data):
        migrated = _migrate_v1(data)
    else:
        migrated = cfg

    if isinstance(data.get("platforms"), dict):
        migrated["platforms"] = _empty_platforms(
            {**migrated.get("platforms", {}), **data["platforms"]}
        )
    if isinstance(data.get("bindings"), dict):
        for p in PLATFORMS:
            v = data["bindings"].get(p)
            if isinstance(v, dict):
                migrated["bindings"][p] = copy.deepcopy(v)
    if isinstance(data.get("auto_start_main"), bool):
        migrated["auto_start_main"] = data["auto_start_main"]
    if isinstance(data.get("options"), dict):
        migrated["options"].update(
            {k: v for k, v in data["options"].items() if isinstance(k, str)}
        )
    migrated["version"] = 2
    return migrated


def load_config(path: Path) -> tuple[dict, str | None]:
    """返回 (配置, 警告文本)。配置损坏时备份为 .bak 并返回默认值。"""
    if not path.exists():
        return copy.deepcopy(DEFAULT_CONFIG), None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("配置根节点不是对象")
        return _merge_defaults(data), None
    except Exception as exc:  # noqa: BLE001
        backup = path.with_suffix(path.suffix + ".bak")
        try:
            if path.exists():
                os.replace(path, backup)
                return (
                    copy.deepcopy(DEFAULT_CONFIG),
                    f"配置文件损坏，已备份为 {backup.name} 并使用默认配置：{exc}",
                )
        except OSError:
            pass
        return copy.deepcopy(DEFAULT_CONFIG), f"配置文件损坏，已使用默认配置：{exc}"


def save_config(path: Path, cfg: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp, path)


# ---------------------------------------------------------------- 绑定辅助

def get_scene(cfg: dict, pid: str) -> str:
    return str(cfg.get("platforms", {}).get(pid, {}).get("scene") or "")


def set_scene(cfg: dict, pid: str, scene: str) -> None:
    cfg.setdefault("platforms", {}).setdefault(pid, {})["scene"] = scene


def scene_bindings(cfg: dict, pid: str, scene: str) -> dict[str, dict]:
    bindings = cfg.setdefault("bindings", {})
    plat = bindings.setdefault(pid, {})
    return plat.setdefault(scene, {})


def get_binding(cfg: dict, pid: str, scene: str, item_key: str) -> dict | None:
    return scene_bindings(cfg, pid, scene).get(item_key)


def get_combo(cfg: dict, pid: str, scene: str, item_key: str) -> Combo | None:
    b = get_binding(cfg, pid, scene, item_key)
    if not b:
        return None
    try:
        return Combo.from_dict(b.get("hotkey", {}))
    except Exception:
        return None


def set_combo(cfg: dict, pid: str, scene: str, item_key: str, combo: Combo,
              enabled: bool = True, name: str | None = None) -> None:
    entry = {
        "hotkey": combo.to_dict(),
        "enabled": bool(enabled),
    }
    if name:
        entry["name"] = name
    scene_bindings(cfg, pid, scene)[item_key] = entry


def remove_binding(cfg: dict, pid: str, scene: str, item_key: str) -> None:
    scene_bindings(cfg, pid, scene).pop(item_key, None)


def is_enabled(cfg: dict, pid: str, scene: str, item_key: str) -> bool:
    b = get_binding(cfg, pid, scene, item_key)
    return bool(b and b.get("enabled", True))


def set_enabled(cfg: dict, pid: str, scene: str, item_key: str, enabled: bool) -> None:
    b = scene_bindings(cfg, pid, scene).get(item_key)
    if b:
        b["enabled"] = bool(enabled)


def all_combos(cfg: dict, pid: str, scene: str) -> dict[str, Combo]:
    """返回该平台该场景下 item_key -> Combo 的映射（仅启用项）。"""
    out: dict[str, Combo] = {}
    for key, b in scene_bindings(cfg, pid, scene).items():
        if not b.get("enabled", True):
            continue
        try:
            out[key] = Combo.from_dict(b.get("hotkey", {}))
        except Exception:
            continue
    return out


def find_duplicate(cfg: dict, combo: Combo,
                   exclude: tuple[str, str, str] | None = None) -> tuple[str, str, str] | None:
    """在所有平台的已启用绑定中查找相同组合键。返回 (平台, 场景, 素材键)。"""
    for pid in PLATFORMS:
        plat = cfg.get("bindings", {}).get(pid, {})
        if not isinstance(plat, dict):
            continue
        for scene, scene_map in plat.items():
            if not isinstance(scene_map, dict):
                continue
            for key, b in scene_map.items():
                if not isinstance(b, dict) or not b.get("enabled", True):
                    continue
                if exclude and (pid, scene, key) == exclude:
                    continue
                try:
                    other = Combo.from_dict(b.get("hotkey", {}))
                except Exception:
                    continue
                if other.mods == combo.mods and other.vk == combo.vk:
                    return (pid, scene, key)
    return None

def find_bindings_with_combo(cfg: dict, combo: Combo,
                             exclude: tuple[str, str, str] | None = None) -> list[tuple[str, str, str]]:
    """返回所有使用该组合键的已启用绑定 [(平台, 场景, 素材键)]（可多个平台/多个素材）。"""
    out: list[tuple[str, str, str]] = []
    for pid in PLATFORMS:
        plat = cfg.get("bindings", {}).get(pid, {})
        if not isinstance(plat, dict):
            continue
        for scene, scene_map in plat.items():
            if not isinstance(scene_map, dict):
                continue
            for key, b in scene_map.items():
                if not isinstance(b, dict) or not b.get("enabled", True):
                    continue
                if exclude and (pid, scene, key) == exclude:
                    continue
                try:
                    other = Combo.from_dict(b.get("hotkey", {}))
                except Exception:
                    continue
                if other.mods == combo.mods and other.vk == combo.vk:
                    out.append((pid, scene, key))
    return out
