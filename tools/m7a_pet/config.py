"""m7a-pet 本地持久化配置与安装目录发现。"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

APP_DIR = Path(__file__).resolve().parent
CONFIG_FILE = APP_DIR / "pet_settings.json"
USER_SKINS_DIR = APP_DIR / "skins"

DEFAULT_INSTALL_CANDIDATES = (
    Path(r"D:\Games\March7thAssistant_full"),
    Path.home() / "Games" / "March7thAssistant",
)


def discover_install_dir(configured: str = "") -> Path | None:
    """按配置 → installs.json → 常见路径的顺序查找小助手安装目录。"""
    if configured:
        p = Path(configured)
        if (p / "m7a.exe").is_file() or (p / "assets" / "app" / "images" / "mascot").is_dir():
            return p

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        registry = Path(local_app_data) / "March7thAssistant" / "installs.json"
        if registry.is_file():
            try:
                data = json.loads(registry.read_text(encoding="utf-8"))
                items = data if isinstance(data, list) else data.get("installs", [])
                for item in items:
                    raw_path = item.get("path") if isinstance(item, dict) else item
                    if not raw_path:
                        continue
                    p = Path(str(raw_path))
                    if (p / "m7a.exe").is_file():
                        return p
            except Exception:
                pass

    for candidate in DEFAULT_INSTALL_CANDIDATES:
        if (candidate / "m7a.exe").is_file():
            return candidate
    return None


@dataclass
class PetSettings:
    install_dir: str = ""
    skin_id: str = "builtin:default"
    pos_x: int | None = None
    pos_y: int | None = None
    height: int = 180
    always_on_top: bool = True
    gravity_enabled: bool = True
    click_through: bool = False
    auto_avoid_fullscreen: bool = True
    auto_avoid_active_run: bool = False
    show_bubbles: bool = True
    follow_run_status: bool = True

    @classmethod
    def load(cls, path: Path = CONFIG_FILE) -> "PetSettings":
        if not path.is_file():
            settings = cls()
            found = discover_install_dir()
            if found is not None:
                settings.install_dir = str(found)
            return settings
        try:
            raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            raw = {}
        valid_keys = set(cls.__dataclass_fields__.keys())
        filtered = {k: v for k, v in raw.items() if k in valid_keys}
        settings = cls(**filtered)
        if not settings.install_dir:
            found = discover_install_dir()
            if found is not None:
                settings.install_dir = str(found)
        settings.height = max(100, min(360, int(settings.height or 180)))
        return settings

    def save(self, path: Path = CONFIG_FILE) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp.replace(path)
