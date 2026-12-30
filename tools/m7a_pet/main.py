"""m7a-pet 独立桌宠入口（与 March7th Launcher 解耦）。"""
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtGui import QIcon
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from config import USER_SKINS_DIR, PetSettings, discover_install_dir
from m7a_bridge import M7ABridge, RunSnapshot, is_game_fullscreen_foreground
from pet_window import PetWindow
from skins import SkinInfo, discover_skins

SINGLE_INSTANCE_KEY = "m7a-pet-single-instance"


class BridgeSignals(QObject):
    snapshotReady = Signal(object)
    commandDone = Signal(str, int, str, str)


class PetController:
    def __init__(self, app: QApplication) -> None:
        self.app = app
        self.settings = PetSettings.load()
        self.install_dir = discover_install_dir(self.settings.install_dir)
        self.bridge = M7ABridge(self.install_dir)
        self.signals = BridgeSignals()
        self.signals.snapshotReady.connect(self._on_snapshot)
        self.signals.commandDone.connect(self._on_command_done)

        USER_SKINS_DIR.mkdir(parents=True, exist_ok=True)
        self.skins, self.default_skin = self._scan_skins()
        self.window = PetWindow(self.settings, self.skins, self.default_skin)

        self._last_notified_run_id: str | None = None
        self._last_notified_status: str | None = None

        self._wire_window()
        self.tray = self._create_tray()

        # 低频零子进程轮询 runs 目录
        self._runs_timer = QTimer(interval=2500)
        self._runs_timer.timeout.connect(self._poll_runs)
        self._runs_timer.start()

        # 全屏游戏/任务避让检测
        self._avoid_timer = QTimer(interval=1200)
        self._avoid_timer.timeout.connect(self._check_avoid)
        self._avoid_timer.start()

        self.window.show()
        self._refresh_status_async()

    def _scan_skins(self) -> tuple[list[SkinInfo], SkinInfo | None]:
        extra_dirs = [USER_SKINS_DIR]
        if self.bridge.data_dir is not None:
            extra_dirs.append(self.bridge.data_dir / "mascot_skins")
        skins = discover_skins(self.install_dir, extra_dirs)
        default = next((s for s in skins if s.skin_id == "builtin:default"), skins[0] if skins else None)
        return skins, default

    def _wire_window(self) -> None:
        w = self.window
        w.skinSelected.connect(self._on_skin_selected)
        w.poseOverrideSelected.connect(w.set_override_pose)
        w.reloadSkinsRequested.connect(self._reload_skins)
        w.startTaskRequested.connect(self._on_start_task)
        w.controlRequested.connect(self._on_control)
        w.launchGuiRequested.connect(self._on_launch_gui)
        w.refreshStatusRequested.connect(self._refresh_status_async)
        w.openSkinsFolderRequested.connect(self._open_skins_folder)
        w.settingsChanged.connect(self._check_avoid)
        w.quitRequested.connect(self.app.quit)

    def _create_tray(self) -> QSystemTrayIcon:
        icon = QIcon()
        if self.install_dir is not None:
            ico_path = self.install_dir / "assets" / "logo" / "icon.ico"
            if ico_path.is_file():
                icon = QIcon(str(ico_path))
        if icon.isNull():
            icon = self.app.style().standardIcon(self.app.style().StandardPixmap.SP_ComputerIcon)

        tray = QSystemTrayIcon(icon, self.app)
        tray.setToolTip("M7A 独立桌宠")
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        return tray

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Context:
            menu = self.window.build_menu()
            # 托盘右键菜单始终允许取消鼠标穿透
            self.tray.setContextMenu(menu)
            menu.popup(self.window.cursor().pos())
        elif reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            if self.window.isVisible():
                self.window.raise_()
                self.window.bounce()
            else:
                self.window.show()

    def _on_skin_selected(self, skin_id: str) -> None:
        self.window.select_skin(skin_id, save=True)
        self.window.bounce()
        if self.window.current_skin:
            self.window.show_bubble(f"已切换到：{self.window.current_skin.name}", duration_ms=2200)

    def _reload_skins(self) -> None:
        self.skins, self.default_skin = self._scan_skins()
        self.window.update_skins(self.skins, self.default_skin)
        self.window.show_bubble(f"已重新扫描：共 {len(self.skins)} 套皮肤", duration_ms=2400)

    def _open_skins_folder(self) -> None:
        USER_SKINS_DIR.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(str(USER_SKINS_DIR))

    def _refresh_status_async(self) -> None:
        def worker() -> None:
            snap = self.bridge.query_status()
            self.signals.snapshotReady.emit(snap)

        threading.Thread(target=worker, daemon=True).start()

    def _poll_runs(self) -> None:
        snap = self.bridge.poll_runs_dir()
        self._on_snapshot(snap)

    def _on_snapshot(self, snap: RunSnapshot) -> None:
        self.window.last_snapshot = snap
        if not self.settings.follow_run_status:
            return

        if snap.active_run_id:
            self.window.set_base_pose("chibi_typing")
            if self._last_notified_run_id != snap.active_run_id or self._last_notified_status != "running":
                self._last_notified_run_id = snap.active_run_id
                self._last_notified_status = "running"
                tip = f"正在运行：{snap.active_task or '任务'}"
                if snap.active_step:
                    tip += f"\n步骤：{snap.active_step}"
                self.window.show_bubble(tip, duration_ms=3500)
            return

        if snap.latest_status == "success":
            self.window.set_base_pose("chibi_wave")
            if self._last_notified_run_id != snap.latest_run_id or self._last_notified_status != "success":
                first_load = self._last_notified_run_id is None
                self._last_notified_run_id = snap.latest_run_id
                self._last_notified_status = "success"
                if not first_load:
                    self.window.show_bubble(f"任务完成：{snap.latest_task or '任务'}", duration_ms=4200)
            return

        if snap.latest_status in ("failed", "error"):
            self.window.set_base_pose("chibi_lost")
            if self._last_notified_run_id != snap.latest_run_id or self._last_notified_status != snap.latest_status:
                first_load = self._last_notified_run_id is None
                self._last_notified_run_id = snap.latest_run_id
                self._last_notified_status = snap.latest_status
                if not first_load:
                    reason = snap.latest_error or snap.latest_reason or "请查看运行日志"
                    self.window.show_bubble(f"任务失败：{reason}", duration_ms=5500)
            return

        self.window.set_base_pose("chibi_full")
        self._last_notified_run_id = snap.latest_run_id
        self._last_notified_status = snap.latest_status

    def _on_start_task(self, task_id: str) -> None:
        self.window.show_bubble(f"正在启动 {task_id}（可能会弹 UAC）…", duration_ms=3000)
        self.bridge.start_task(
            task_id,
            on_done=lambda rc, out, err: self.signals.commandDone.emit(f"start:{task_id}", rc, out, err),
        )

    def _on_control(self, action: str) -> None:
        self.bridge.control_current(
            action,
            on_done=lambda rc, out, err: self.signals.commandDone.emit(f"control:{action}", rc, out, err),
        )

    def _on_command_done(self, cmd: str, rc: int, out: str, err: str) -> None:
        if rc == 0:
            self.window.show_bubble(f"指令已发送：{cmd}", duration_ms=2600)
        else:
            msg = err or out or f"退出码 {rc}"
            self.window.show_bubble(f"指令失败 ({rc})：{msg[:80]}", duration_ms=4500)
        self._refresh_status_async()

    def _on_launch_gui(self) -> None:
        if not self.bridge.launch_gui():
            self.window.show_bubble("未找到 March7th Launcher.exe", duration_ms=3000)

    def _check_avoid(self) -> None:
        avoid = False
        if self.settings.auto_avoid_active_run and self.window.last_snapshot.active_run_id:
            avoid = True
        elif self.settings.auto_avoid_fullscreen and is_game_fullscreen_foreground():
            avoid = True
        self.window.set_auto_avoid(avoid)


def _acquire_single_instance() -> QLocalServer | None:
    socket = QLocalSocket()
    socket.connectToServer(SINGLE_INSTANCE_KEY)
    if socket.waitForConnected(150):
        socket.disconnectFromServer()
        return None
    QLocalServer.removeServer(SINGLE_INSTANCE_KEY)
    server = QLocalServer()
    if not server.listen(SINGLE_INSTANCE_KEY):
        return None
    return server


def main() -> int:
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("m7a-pet")

    server = _acquire_single_instance()
    if server is None:
        return 0

    controller = PetController(app)
    # 防止 GC 回收
    app._pet_controller = controller  # type: ignore[attr-defined]
    app._pet_server = server          # type: ignore[attr-defined]
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
