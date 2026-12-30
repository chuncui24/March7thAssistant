"""解耦通信桥：通过只读运行记录与非提权 m7a.exe 与小助手交互。"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


@dataclass(frozen=True)
class RunSnapshot:
    available: bool = False
    version: str = ""
    data_dir: Path | None = None
    runs_dir: Path | None = None
    gui_running: bool = False
    elevation: str = "uac"
    active_run_id: str | None = None
    active_task: str | None = None
    active_step: str | None = None
    latest_run_id: str | None = None
    latest_status: str | None = None
    latest_task: str | None = None
    latest_error: str | None = None
    latest_reason: str | None = None


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def is_game_fullscreen_foreground(process_keywords: tuple[str, ...] = ("starrail",)) -> bool:
    """Windows 下粗略检测前台窗口是否为全屏游戏，避免遮挡或误点。"""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False

        # 检查窗口尺寸是否接近显示器尺寸
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return False
        width = rect.right - rect.left
        height = rect.bottom - rect.top
        screen_w = user32.GetSystemMetrics(0)
        screen_h = user32.GetSystemMetrics(1)
        if width < screen_w - 4 or height < screen_h - 4:
            return False

        # 读取窗口标题或进程名做简单匹配
        buf = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, buf, 256)
        title = buf.value.lower()
        if "星穹铁道" in title or "star rail" in title:
            return True

        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value:
            kernel32 = ctypes.windll.kernel32
            hproc = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
            if hproc:
                try:
                    exe_buf = ctypes.create_unicode_buffer(512)
                    size = wintypes.DWORD(512)
                    if kernel32.QueryFullProcessImageNameW(hproc, 0, exe_buf, ctypes.byref(size)):
                        exe_name = Path(exe_buf.value).name.lower()
                        if any(k in exe_name for k in process_keywords):
                            return True
                finally:
                    kernel32.CloseHandle(hproc)
    except Exception:
        return False
    return False


class M7ABridge:
    """封装 m7a.exe 的只读查询与非阻塞控制调用。"""

    def __init__(self, install_dir: Path | None) -> None:
        self.install_dir = install_dir
        self.exe_path = (install_dir / "m7a.exe") if install_dir else None
        self.data_dir: Path | None = (install_dir / "userdata") if install_dir else None
        self.runs_dir: Path | None = (
            (self.data_dir / "logs" / "runs") if self.data_dir else None
        )
        self._last_status: dict[str, Any] = {}

    @property
    def is_available(self) -> bool:
        return bool(self.exe_path and self.exe_path.is_file())

    def set_install_dir(self, install_dir: Path | None) -> None:
        self.install_dir = install_dir
        self.exe_path = (install_dir / "m7a.exe") if install_dir else None
        self.data_dir = (install_dir / "userdata") if install_dir else None
        self.runs_dir = (self.data_dir / "logs" / "runs") if self.data_dir else None

    def query_status(self, timeout: float = 8.0) -> RunSnapshot:
        """同步调用 `m7a.exe --status` 刷新元信息（建议在后台线程调用）。"""
        if not self.is_available or self.exe_path is None:
            return RunSnapshot(available=False)
        try:
            proc = subprocess.run(
                [str(self.exe_path), "--status"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=CREATE_NO_WINDOW,
                cwd=str(self.install_dir),
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return self.poll_runs_dir()
            data = json.loads(proc.stdout)
            self._last_status = data
            if data.get("data_dir"):
                self.data_dir = Path(data["data_dir"])
            if data.get("runs_dir"):
                self.runs_dir = Path(data["runs_dir"])
            return self._build_snapshot_from_status(data)
        except Exception:
            return self.poll_runs_dir()

    def _build_snapshot_from_status(self, data: dict[str, Any]) -> RunSnapshot:
        active = data.get("active_run") or None
        recent = data.get("recent_runs") or []
        latest = recent[0] if recent else None
        active_id = active.get("run_id") if isinstance(active, dict) else None
        active_step = None
        if active_id and self.runs_dir:
            detail = _read_json(self.runs_dir / f"{active_id}.json")
            if detail:
                active_step = detail.get("current_step")
        return RunSnapshot(
            available=True,
            version=str(data.get("version") or ""),
            data_dir=self.data_dir,
            runs_dir=self.runs_dir,
            gui_running=bool(data.get("gui_running")),
            elevation=str(data.get("elevation") or "uac"),
            active_run_id=active_id,
            active_task=(active.get("task") if isinstance(active, dict) else None),
            active_step=active_step,
            latest_run_id=(latest.get("run_id") if isinstance(latest, dict) else None),
            latest_status=(latest.get("status") if isinstance(latest, dict) else None),
            latest_task=(latest.get("task") if isinstance(latest, dict) else None),
            latest_error=(latest.get("error") if isinstance(latest, dict) else None),
            latest_reason=(latest.get("reason") if isinstance(latest, dict) else None),
        )

    def poll_runs_dir(self) -> RunSnapshot:
        """仅读取 runs 目录的最新 JSON（零子进程开销，用于高频轮询）。"""
        if not self.runs_dir or not self.runs_dir.is_dir():
            return RunSnapshot(
                available=self.is_available,
                version=str(self._last_status.get("version") or ""),
                data_dir=self.data_dir,
                runs_dir=self.runs_dir,
            )
        candidates = sorted(
            (p for p in self.runs_dir.glob("*.json") if p.name != "active.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        latest_data = _read_json(candidates[0]) if candidates else None
        active_data = _read_json(self.runs_dir / "active.json")
        if active_data and not active_data.get("run_id"):
            active_data = None
        if latest_data and latest_data.get("status") == "running" and active_data is None:
            active_data = latest_data

        return RunSnapshot(
            available=self.is_available,
            version=str(self._last_status.get("version") or ""),
            data_dir=self.data_dir,
            runs_dir=self.runs_dir,
            gui_running=bool(self._last_status.get("gui_running")),
            elevation=str(self._last_status.get("elevation") or "uac"),
            active_run_id=(active_data.get("run_id") if active_data else None),
            active_task=(active_data.get("task") if active_data else None),
            active_step=(active_data.get("current_step") if active_data else None),
            latest_run_id=(latest_data.get("run_id") if latest_data else None),
            latest_status=(latest_data.get("status") if latest_data else None),
            latest_task=(latest_data.get("task") if latest_data else None),
            latest_error=(latest_data.get("error") if latest_data else None),
            latest_reason=(latest_data.get("reason") if latest_data else None),
        )

    def _run_async(
        self,
        args: list[str],
        on_done: Callable[[int, str, str], None] | None = None,
    ) -> None:
        if not self.is_available or self.exe_path is None:
            if on_done:
                on_done(-1, "", "未找到 m7a.exe")
            return

        def worker() -> None:
            try:
                proc = subprocess.run(
                    [str(self.exe_path), *args],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                    creationflags=CREATE_NO_WINDOW,
                    cwd=str(self.install_dir),
                )
                if on_done:
                    on_done(proc.returncode, proc.stdout.strip(), proc.stderr.strip())
            except Exception as exc:
                if on_done:
                    on_done(-1, "", str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def start_task(
        self,
        task_id: str,
        on_done: Callable[[int, str, str], None] | None = None,
    ) -> None:
        """默认加 --after-finish None --detach，避免触发配置里的关机等操作。"""
        self._run_async([task_id, "--after-finish", "None", "--detach"], on_done=on_done)

    def control_current(
        self,
        action: str,  # "pause" | "resume" | "stop"
        on_done: Callable[[int, str, str], None] | None = None,
    ) -> None:
        self._run_async(["--control", "current", action, "--json"], on_done=on_done)

    def launch_gui(self) -> bool:
        if not self.install_dir:
            return False
        launcher = self.install_dir / "March7th Launcher.exe"
        if not launcher.is_file():
            return False
        try:
            subprocess.Popen([str(launcher)], cwd=str(self.install_dir))
            return True
        except Exception:
            return False
