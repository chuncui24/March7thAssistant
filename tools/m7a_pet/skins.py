"""动态皮肤发现与精灵加载器（兼容原 Launcher 的 mascot 文件约定）。

扫描规则：
1. 内置目录：<install_dir>/assets/app/images/mascot/
   - 根目录作为 builtin:default（默认三月七）
   - 其他包含 chibi_*.(webp|png) 的子目录（排除 overview/）自动注册为 builtin:<dirname>
2. 用户目录：m7a-pet/skins/（及可选 <data_dir>/mascot_skins/）
   - 每个包含 chibi_*.(webp|png) 的子目录自动注册为 user:<dirname>
3. 可选 skin.json：
   {
     "name": "三月七·巡猎",
     "author": "your-name",
     "scale": 1.0,
     "accent": "#e07aa0",
     "poke_text": "别戳啦！"
   }
   不写 skin.json 也能直接加载，菜单显示名自动取文件夹名。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap

IMAGE_EXTS = (".webp", ".png")
IGNORED_SUBDIRS = {"overview", "__pycache__"}

POSE_LABELS: dict[str, str] = {
    "chibi_full": "全身站立",
    "chibi_typing": "运行中",
    "chibi_wave": "挥手 / 完成",
    "chibi_lost": "发懵 / 失败",
    "chibi_ok": "比 OK",
    "chibi_dizzy": "眼花",
    "chibi_camera": "举相机",
    "chibi_gift": "抱礼盒",
    "chibi_serious": "认真",
    "chibi_search": "放大镜",
    "chibi_viewfinder": "取景器",
    "chibi_cloud": "云端",
    "chibi_later": "下次一定",
    "chibi_stamp": "盖章",
    "chibi_startled": "吓一跳",
    "chibi_box": "抱纸箱",
}

BUILTIN_DISPLAY_NAMES = {
    "default": "三月七（内置）",
    "evernight": "长夜月（内置）",
}


@dataclass(frozen=True)
class SkinInfo:
    skin_id: str
    name: str
    root: Path
    source: str  # "builtin" | "user"
    poses: dict[str, Path] = field(default_factory=dict)
    scale: float = 1.0
    accent: str | None = None
    poke_text: str = "别戳啦！"
    author: str = ""

    def resolve_pose_path(self, pose: str, *, fallback_skin: "SkinInfo | None" = None) -> Path | None:
        if pose in self.poses:
            return self.poses[pose]
        if "chibi_full" in self.poses:
            return self.poses["chibi_full"]
        if fallback_skin is not None and fallback_skin.skin_id != self.skin_id:
            if pose in fallback_skin.poses:
                return fallback_skin.poses[pose]
            if "chibi_full" in fallback_skin.poses:
                return fallback_skin.poses["chibi_full"]
        if self.poses:
            return next(iter(self.poses.values()))
        return None


def _collect_poses(directory: Path) -> dict[str, Path]:
    """收集目录中的姿态文件；同 stem 下 .png 优先于 .webp 方便本地试装。"""
    found: dict[str, Path] = {}
    if not directory.is_dir():
        return found
    for entry in sorted(directory.iterdir()):
        if not entry.is_file():
            continue
        suffix = entry.suffix.lower()
        if suffix not in IMAGE_EXTS:
            continue
        stem = entry.stem
        if stem not in found or suffix == ".png":
            found[stem] = entry
    return found


def _read_manifest(directory: Path) -> dict:
    manifest = directory / "skin.json"
    if not manifest.is_file():
        return {}
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _build_skin(skin_id: str, directory: Path, source: str, default_name: str) -> SkinInfo | None:
    poses = _collect_poses(directory)
    if not poses:
        return None
    meta = _read_manifest(directory)
    name = str(meta.get("name") or default_name).strip() or default_name
    try:
        scale = float(meta.get("scale", 1.0))
        scale = max(0.5, min(2.0, scale))
    except (TypeError, ValueError):
        scale = 1.0
    accent = str(meta["accent"]).strip() if meta.get("accent") else None
    poke_text = str(meta.get("poke_text") or "别戳啦！").strip() or "别戳啦！"
    author = str(meta.get("author") or "").strip()
    return SkinInfo(
        skin_id=skin_id,
        name=name,
        root=directory,
        source=source,
        poses=poses,
        scale=scale,
        accent=accent,
        poke_text=poke_text,
        author=author,
    )


def discover_skins(
    install_dir: Path | None,
    user_skins_dirs: list[Path] | None = None,
) -> list[SkinInfo]:
    """扫描所有可用皮肤并按 内置 → 用户 排序。"""
    skins: list[SkinInfo] = []
    seen_ids: set[str] = set()

    if install_dir is not None:
        builtin_root = install_dir / "assets" / "app" / "images" / "mascot"
        if builtin_root.is_dir():
            default_skin = _build_skin(
                "builtin:default",
                builtin_root,
                "builtin",
                BUILTIN_DISPLAY_NAMES["default"],
            )
            if default_skin is not None:
                skins.append(default_skin)
                seen_ids.add(default_skin.skin_id)
            for child in sorted(builtin_root.iterdir()):
                if not child.is_dir() or child.name.lower() in IGNORED_SUBDIRS:
                    continue
                sid = f"builtin:{child.name}"
                if sid in seen_ids:
                    continue
                info = _build_skin(
                    sid,
                    child,
                    "builtin",
                    BUILTIN_DISPLAY_NAMES.get(child.name, child.name),
                )
                if info is not None:
                    skins.append(info)
                    seen_ids.add(sid)

    for skins_dir in (user_skins_dirs or []):
        if not skins_dir.is_dir():
            continue
        for child in sorted(skins_dir.iterdir()):
            if not child.is_dir() or child.name.lower() in IGNORED_SUBDIRS:
                continue
            sid = f"user:{child.name}"
            if sid in seen_ids:
                continue
            info = _build_skin(sid, child, "user", child.name)
            if info is not None:
                skins.append(info)
                seen_ids.add(sid)

    return skins


def pose_label(pose: str) -> str:
    return POSE_LABELS.get(pose, pose.removeprefix("chibi_"))


def load_pose_pixmap(
    skin: SkinInfo,
    pose: str,
    target_height: int,
    dpr: float = 1.0,
    *,
    fallback_skin: SkinInfo | None = None,
) -> QPixmap:
    path = skin.resolve_pose_path(pose, fallback_skin=fallback_skin)
    if path is None or target_height <= 0 or dpr <= 0:
        return QPixmap()
    pixmap = QPixmap(str(path))
    if pixmap.isNull():
        return QPixmap()
    scaled_h = max(1, round(target_height * skin.scale * dpr))
    pixmap = pixmap.scaledToHeight(scaled_h, Qt.TransformationMode.SmoothTransformation)
    pixmap.setDevicePixelRatio(dpr)
    return pixmap
