"""无边框置顶透明桌宠窗口（物理手感对齐 March7thAssistant 的 HomeMascot）。"""
from __future__ import annotations

import math
from pathlib import Path

from PySide6.QtCore import (
    QEasingCurve,
    QElapsedTimer,
    QPoint,
    QPointF,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QBitmap,
    QColor,
    QGuiApplication,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRegion,
    QTransform,
)
from PySide6.QtWidgets import QApplication, QLabel, QMenu, QWidget

from config import USER_SKINS_DIR, PetSettings
from m7a_bridge import RunSnapshot
from skins import SkinInfo, load_pose_pixmap, pose_label

# 直接对齐 app/overview/greeting.py 的弹簧回弹参数
PRESS_MS = 70
BOUNCE_MS = 520
SPRING_STIFFNESS = 420.0
SPRING_DAMPING = 0.42
SPRING_DECAY = SPRING_DAMPING * math.sqrt(SPRING_STIFFNESS)
SPRING_SPEED = math.sqrt(SPRING_STIFFNESS) * math.sqrt(1 - SPRING_DAMPING ** 2)
PRESS_CURVE = QEasingCurve(QEasingCurve.Type.OutQuad)

# 边缘吸附与拖拽缓冲留白
SWING_PAD_X = 54
SWING_PAD_TOP = 36
SNAP_MARGIN = 20

# 彩蛋戳一戳窗口
POKE_WINDOW_MS = 5000
POKE_THRESHOLD = 5
DIZZY_DURATION_MS = 4500


def squash_amount(elapsed: float, start: float = 0.0) -> float:
    if elapsed < PRESS_MS:
        return start + (1.0 - start) * PRESS_CURVE.valueForProgress(elapsed / PRESS_MS)
    if elapsed >= BOUNCE_MS:
        return 0.0
    t = (elapsed - PRESS_MS) / 1000.0
    swing = math.cos(SPRING_SPEED * t) + SPRING_DECAY / SPRING_SPEED * math.sin(SPRING_SPEED * t)
    return math.exp(-SPRING_DECAY * t) * swing


class SpeechBubble(QLabel):
    """独立轻量气泡提示窗口（自绘圆角背景+小尾巴，贴合人偶真实头顶，不抢焦点）。"""

    TAIL_HEIGHT = 6

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setWordWrap(True)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setContentsMargins(12, 7, 12, 7 + self.TAIL_HEIGHT)
        self.setMaximumWidth(260)
        self._accent = "#e07aa0"
        self._dark = True
        self._tail_x = 0.5
        self._timer = QTimer(self, singleShot=True)
        self._timer.timeout.connect(self.hide)
        self._apply_style()

    def set_accent(self, accent: str | None) -> None:
        self._accent = accent or "#e07aa0"
        self._apply_style()

    def _apply_style(self) -> None:
        self._dark = QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
        fg = "#f2f2f7" if self._dark else "#222228"
        self.setStyleSheet(f"QLabel {{ background: transparent; color: {fg}; font-size: 12px; }}")
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(1.0, 1.0, self.width() - 2.0, self.height() - self.TAIL_HEIGHT - 2.0)
        radius = min(10.0, rect.height() / 2.0)

        bg = QColor(36, 36, 44, 232) if self._dark else QColor(255, 255, 255, 240)
        border = QColor(self._accent)
        border.setAlpha(220)

        path = QPainterPath()
        path.addRoundedRect(rect, radius, radius)

        tail_cx = max(rect.left() + radius + 6.0, min(rect.right() - radius - 6.0, self.width() * self._tail_x))
        tail_half = 5.0
        tail = QPainterPath()
        tail.moveTo(tail_cx - tail_half, rect.bottom() - 0.5)
        tail.lineTo(tail_cx, rect.bottom() + self.TAIL_HEIGHT - 0.5)
        tail.lineTo(tail_cx + tail_half, rect.bottom() - 0.5)
        path = path.united(tail)

        painter.setPen(QPen(border, 1.5))
        painter.setBrush(bg)
        painter.drawPath(path)
        painter.end()
        super().paintEvent(event)

    def show_message(self, anchor_window: QWidget, text: str, duration_ms: int = 3800) -> None:
        if not text:
            return
        self._apply_style()
        self.setText(text)
        self.adjustSize()
        self.reposition(anchor_window)
        self.show()
        self.raise_()
        if duration_ms > 0:
            self._timer.start(duration_ms)
        else:
            self._timer.stop()

    def reposition(self, anchor_window: QWidget) -> None:
        geo = anchor_window.geometry()
        mask = anchor_window.mask()
        if not mask.isEmpty():
            bounds = mask.boundingRect()
            head_top = geo.top() + bounds.top()
            anchor_cx = geo.left() + bounds.center().x()
        else:
            head_top = geo.top() + SWING_PAD_TOP
            anchor_cx = geo.center().x()

        screen = QGuiApplication.screenAt(QPoint(anchor_cx, head_top)) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else QRectF(0, 0, 1920, 1080).toRect()
        x = anchor_cx - self.width() // 2
        y = head_top - self.height() - 4
        if y < avail.top() + 8:
            y = head_top + 10
        x = max(avail.left() + 8, min(x, avail.right() - self.width() - 8))
        if self.width() > 0:
            self._tail_x = max(0.15, min(0.85, (anchor_cx - x) / self.width()))
        self.move(x, y)
        self.update()


class PetWindow(QWidget):
    skinSelected = Signal(str)
    poseOverrideSelected = Signal(str)  # "" 代表恢复自动跟随状态
    reloadSkinsRequested = Signal()
    startTaskRequested = Signal(str)
    controlRequested = Signal(str)
    launchGuiRequested = Signal()
    refreshStatusRequested = Signal()
    openSkinsFolderRequested = Signal()
    settingsChanged = Signal()
    quitRequested = Signal()

    def __init__(
        self,
        settings: PetSettings,
        skins: list[SkinInfo],
        default_skin: SkinInfo | None,
    ) -> None:
        super().__init__(None)
        self.settings = settings
        self.skins = skins
        self.default_skin = default_skin
        self.current_skin: SkinInfo | None = None
        self.base_pose = "chibi_full"
        self.override_pose = ""
        self.temp_pose = ""
        self.last_snapshot = RunSnapshot()

        self._pixmap = QPixmap()
        self._draw_size = QSize(120, 180)
        self._outline = QRegion()

        # 物理状态（对齐 HomeMascot）
        self._motion = QPointF()   # x: 摆角(度), y: 提起度(0..1)
        self._velocity = QPointF()
        self._squash = 0.0
        self._squash_start = 0.0
        self._clock = QElapsedTimer()
        self._physics_timer = QTimer(self, interval=16)
        self._physics_timer.timeout.connect(self._step_physics)

        self._bounce_anim = QVariantAnimation(self)
        self._bounce_anim.setStartValue(0.0)
        self._bounce_anim.setEndValue(float(BOUNCE_MS))
        self._bounce_anim.setDuration(BOUNCE_MS)
        self._bounce_anim.valueChanged.connect(self._on_bounce_value)

        self._fall_anim = QVariantAnimation(self)
        self._fall_anim.setEasingCurve(QEasingCurve.Type.InQuad)
        self._fall_anim.valueChanged.connect(self._on_fall_value)
        self._fall_anim.finished.connect(self._on_landed)

        # 拖拽状态
        self._press_global: QPointF | None = None
        self._last_global: QPointF | None = None
        self._press_origin: QPoint | None = None
        self._dragging = False

        # 连点彩蛋
        self._poke_times: list[float] = []
        self._poke_clock = QElapsedTimer()
        self._poke_clock.start()
        self._dizzy_timer = QTimer(self, singleShot=True)
        self._dizzy_timer.timeout.connect(self._clear_temp_pose)

        # 避让状态
        self._auto_hidden = False

        self.bubble = SpeechBubble()

        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self._apply_window_flags()

        self.select_skin(settings.skin_id, save=False)
        self._restore_position()

    # ---------- 窗口属性与避让 ----------

    def _apply_window_flags(self) -> None:
        was_visible = self.isVisible()
        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        if self.settings.always_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        if self.settings.click_through or self._auto_hidden:
            flags |= Qt.WindowType.WindowTransparentForInput
        self.setWindowFlags(flags)
        self.setWindowOpacity(0.28 if self._auto_hidden else 1.0)
        if was_visible:
            self.show()

    def set_auto_avoid(self, hidden: bool) -> None:
        if self._auto_hidden == hidden:
            return
        self._auto_hidden = hidden
        if hidden:
            self.bubble.hide()
        self._apply_window_flags()

    # ---------- 皮肤与姿态 ----------

    def update_skins(self, skins: list[SkinInfo], default_skin: SkinInfo | None) -> None:
        self.skins = skins
        self.default_skin = default_skin
        self.select_skin(self.settings.skin_id, save=False)

    def select_skin(self, skin_id: str, *, save: bool = True) -> None:
        chosen = next((s for s in self.skins if s.skin_id == skin_id), None)
        if chosen is None and self.skins:
            chosen = self.default_skin or self.skins[0]
        self.current_skin = chosen
        if chosen is not None:
            self.settings.skin_id = chosen.skin_id
            self.bubble.set_accent(chosen.accent)
            if save:
                self.settings.save()
        self._reload_sprite()

    def active_pose(self) -> str:
        return self.temp_pose or self.override_pose or self.base_pose

    def set_base_pose(self, pose: str) -> None:
        if self.base_pose == pose:
            return
        self.base_pose = pose
        if not self.temp_pose and not self.override_pose:
            self._reload_sprite()

    def set_override_pose(self, pose: str) -> None:
        self.override_pose = pose
        self.temp_pose = ""
        self._dizzy_timer.stop()
        self._reload_sprite()
        self.bounce()

    def _clear_temp_pose(self) -> None:
        if self.temp_pose:
            self.temp_pose = ""
            self._reload_sprite()

    def _reload_sprite(self) -> None:
        if self.current_skin is None:
            return
        old_bottom_center = QPoint(self.x() + self.width() // 2, self.y() + self.height())
        dpr = self.devicePixelRatioF() or 1.0
        pixmap = load_pose_pixmap(
            self.current_skin,
            self.active_pose(),
            self.settings.height,
            dpr,
            fallback_skin=self.default_skin,
        )
        if pixmap.isNull():
            return
        self._pixmap = pixmap
        self._draw_size = pixmap.deviceIndependentSize().toSize()
        canvas_w = self._draw_size.width() + SWING_PAD_X * 2
        canvas_h = self._draw_size.height() + SWING_PAD_TOP
        self.resize(canvas_w, canvas_h)

        # 生成点击轮廓（透明像素可穿透）
        scaled = self._pixmap.scaled(
            self._draw_size,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.FastTransformation,
        )
        alpha = scaled.toImage().createAlphaMask(Qt.ImageConversionFlag.ThresholdAlphaDither)
        region = QRegion(QBitmap.fromImage(alpha))
        self._outline = region | region.translated(2, 0) | region.translated(-2, 0) | region.translated(0, 2) | region.translated(0, -2)

        if self.isVisible():
            self.move(old_bottom_center.x() - self.width() // 2, old_bottom_center.y() - self.height())
            self._clamp_to_screen()
        self._refresh_mask_and_paint()

    def show_bubble(self, text: str, duration_ms: int = 3800) -> None:
        if not self.settings.show_bubbles or self._auto_hidden:
            return
        self.bubble.show_message(self, text, duration_ms=duration_ms)

    # ---------- 位置与吸附 ----------

    def _current_available_rect(self):
        center = self.geometry().center() if self.isVisible() else QPoint(0, 0)
        screen = QGuiApplication.screenAt(center) or QGuiApplication.primaryScreen()
        return screen.availableGeometry()

    def _restore_position(self) -> None:
        screen = QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()
        if self.settings.pos_x is not None and self.settings.pos_y is not None:
            self.move(self.settings.pos_x, self.settings.pos_y)
            self._clamp_to_screen()
        else:
            # 默认停靠在主屏右下角任务栏上方
            self.move(avail.right() - self.width() - 24, avail.bottom() - self.height())

    def _clamp_to_screen(self) -> None:
        avail = self._current_available_rect()
        # 允许透明留白稍微探出屏幕，保证人偶本体贴边
        min_x = avail.left() - SWING_PAD_X
        max_x = avail.right() - self.width() + SWING_PAD_X
        min_y = avail.top() - SWING_PAD_TOP
        max_y = avail.bottom() - self.height() + 2
        x = max(min_x, min(self.x(), max_x))
        y = max(min_y, min(self.y(), max_y))
        self.move(x, y)

    def _snap_horizontal(self) -> None:
        avail = self._current_available_rect()
        visible_left = self.x() + SWING_PAD_X
        visible_right = self.x() + self.width() - SWING_PAD_X
        if abs(visible_left - avail.left()) <= SNAP_MARGIN:
            self.move(avail.left() - SWING_PAD_X, self.y())
        elif abs(visible_right - avail.right()) <= SNAP_MARGIN:
            self.move(avail.right() - self.width() + SWING_PAD_X, self.y())

    def _persist_position(self) -> None:
        self.settings.pos_x = self.x()
        self.settings.pos_y = self.y()
        self.settings.save()

    # ---------- 物理动画 ----------

    def _scale(self) -> tuple[float, float]:
        s = self._squash
        return 1.0 + 0.08 * s, 1.0 - 0.10 * s

    def _art_transform(self) -> QTransform:
        height = float(self._draw_size.height())
        width = float(self._draw_size.width())
        angle, lift = self._motion.x(), self._motion.y()
        anchor_x = self.width() / 2.0
        transform = QTransform.fromTranslate(anchor_x, self.height() - 6.0 * lift)
        transform.translate(0.0, -height * 0.65)
        transform.rotate(angle)
        transform.translate(0.0, height * 0.65)
        sx, sy = self._scale()
        transform.scale(sx * (1.0 - 0.04 * lift), sy * (1.0 + 0.04 * lift))
        transform.translate(-width / 2.0, -height)
        return transform

    def _refresh_mask_and_paint(self) -> None:
        if not self._outline.isEmpty():
            self.setMask(self._art_transform().map(self._outline))
        if self.bubble.isVisible():
            self.bubble.reposition(self)
        self.update()

    def bounce(self) -> None:
        self._squash_start = self._squash
        self._bounce_anim.stop()
        self._bounce_anim.start()

    def _on_bounce_value(self, value) -> None:
        self._squash = squash_amount(float(value), self._squash_start)
        self._refresh_mask_and_paint()

    def _spring(self, delta: QPointF = QPointF()) -> None:
        self._velocity.setX(max(-400.0, min(400.0, self._velocity.x() + delta.x() * 4.0)))
        self._velocity.setY(max(-26.0, min(26.0, self._velocity.y() - delta.y() * 0.26)))
        if not self._physics_timer.isActive():
            self._clock.start()
            self._physics_timer.start()

    def _step_physics(self) -> None:
        target = QPointF(0.0, 1.0 if self._press_global is not None else 0.0)
        remaining = min(self._clock.restart(), 64) / 1000.0
        while remaining > 0.0:
            dt = min(remaining, 0.008)
            self._velocity += ((target - self._motion) * 520.0 - self._velocity * 19.0) * dt
            self._motion += self._velocity * dt
            remaining -= dt
        self._motion.setX(max(-13.0, min(13.0, self._motion.x())))
        self._motion.setY(max(-0.3, min(1.35, self._motion.y())))
        if (self._motion - target).manhattanLength() < 0.01 and self._velocity.manhattanLength() < 0.2:
            self._motion, self._velocity = target, QPointF()
            self._physics_timer.stop()
        self._refresh_mask_and_paint()

    def _on_fall_value(self, value) -> None:
        self.move(self.x(), round(float(value)))
        self._refresh_mask_and_paint()

    def _on_landed(self) -> None:
        self._physics_timer.stop()
        self._motion, self._velocity = QPointF(), QPointF()
        self._snap_horizontal()
        self._persist_position()
        self.bounce()

    # ---------- 鼠标交互 ----------

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self._show_context_menu(event.globalPosition().toPoint())
            event.accept()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        self._fall_anim.stop()
        self._press_global = self._last_global = event.globalPosition()
        self._press_origin = self.pos()
        self._dragging = False
        self.setCursor(Qt.CursorShape.ClosedHandCursor)
        self._spring()
        event.accept()

    def mouseMoveEvent(self, event) -> None:
        if self._press_global is None or self._last_global is None or self._press_origin is None:
            return super().mouseMoveEvent(event)
        if not (event.buttons() & Qt.MouseButton.LeftButton):
            self._finish_drag(clicked=False)
            return
        cur = event.globalPosition()
        total_delta = cur - self._press_global
        if not self._dragging:
            if total_delta.manhattanLength() < QApplication.startDragDistance():
                return
            self._dragging = True
            self._bounce_anim.stop()
            self._squash = 0.0
        target = QPoint(
            round(self._press_origin.x() + total_delta.x()),
            round(self._press_origin.y() + total_delta.y()),
        )
        self.move(target)
        self._spring(cur - self._last_global)
        self._last_global = cur
        self._refresh_mask_and_paint()
        event.accept()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton or self._press_global is None:
            event.ignore()
            return
        clicked = not self._dragging
        self._finish_drag(clicked=clicked)
        event.accept()

    def _finish_drag(self, *, clicked: bool) -> None:
        was_dragging = self._dragging
        self._press_global = self._last_global = self._press_origin = None
        self._dragging = False
        self.setCursor(Qt.CursorShape.OpenHandCursor)

        if clicked:
            self._handle_poke()
            self._spring()
            self.bounce()
            return

        if was_dragging:
            self._clamp_to_screen()
            if self.settings.gravity_enabled:
                avail = self._current_available_rect()
                floor_y = avail.bottom() - self.height() + 2
                dist = floor_y - self.y()
                if dist > 6:
                    self._fall_anim.stop()
                    self._fall_anim.setDuration(min(320, max(100, round(18 * math.sqrt(dist)))))
                    self._fall_anim.setStartValue(float(self.y()))
                    self._fall_anim.setEndValue(float(floor_y))
                    self._fall_anim.start()
                    return
            self._snap_horizontal()
            self._persist_position()
            self.bounce()

    def _handle_poke(self) -> None:
        now = float(self._poke_clock.elapsed())
        self._poke_times = [t for t in self._poke_times if now - t <= POKE_WINDOW_MS]
        self._poke_times.append(now)
        if len(self._poke_times) >= POKE_THRESHOLD:
            self._poke_times.clear()
            text = self.current_skin.poke_text if self.current_skin else "别戳啦！"
            self.temp_pose = "chibi_dizzy"
            self._reload_sprite()
            self._dizzy_timer.start(DIZZY_DURATION_MS)
            self.show_bubble(text, duration_ms=3200)

    def paintEvent(self, event) -> None:
        if self._pixmap.isNull():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.setTransform(self._art_transform())
        painter.drawPixmap(QRectF(QPointF(), self._draw_size), self._pixmap, QRectF(self._pixmap.rect()))

    # ---------- 右键菜单 ----------

    def build_menu(self) -> QMenu:
        menu = QMenu(self)

        # 状态头部
        snap = self.last_snapshot
        if snap.active_run_id:
            status_text = f"运行中：{snap.active_task or '任务'}"
            if snap.active_step:
                status_text += f" ({snap.active_step})"
        elif snap.latest_status:
            status_text = f"最近：{snap.latest_task or '任务'} · {snap.latest_status}"
        elif snap.available:
            status_text = f"已连接 M7A {snap.version}"
        else:
            status_text = "未找到 m7a.exe"
        header = QAction(status_text, menu)
        header.setEnabled(False)
        menu.addAction(header)
        menu.addSeparator()

        # 任务控制
        task_menu = menu.addMenu("快捷任务")
        for task_id, label in (
            ("daily", "每日实训"),
            ("power", "清体力"),
            ("main", "完整运行"),
            ("currencywars", "货币战争"),
            ("character_export", "角色面板导出"),
        ):
            act = task_menu.addAction(label)
            act.setEnabled(snap.available and not snap.active_run_id)
            act.triggered.connect(lambda _=False, tid=task_id: self.startTaskRequested.emit(tid))

        if snap.active_run_id:
            pause_act = menu.addAction("暂停当前任务")
            pause_act.triggered.connect(lambda: self.controlRequested.emit("pause"))
            resume_act = menu.addAction("继续当前任务")
            resume_act.triggered.connect(lambda: self.controlRequested.emit("resume"))
            stop_act = menu.addAction("停止当前任务")
            stop_act.triggered.connect(lambda: self.controlRequested.emit("stop"))

        launcher_act = menu.addAction("打开小助手主界面")
        launcher_act.triggered.connect(self.launchGuiRequested.emit)
        refresh_act = menu.addAction("刷新状态")
        refresh_act.triggered.connect(self.refreshStatusRequested.emit)
        menu.addSeparator()

        # 动态皮肤菜单（扫描到什么显示什么）
        skin_menu = menu.addMenu("切换皮肤")
        skin_group = QActionGroup(skin_menu)
        skin_group.setExclusive(True)
        for skin in self.skins:
            suffix = " · 自定义" if skin.source == "user" else ""
            act = QAction(f"{skin.name}{suffix}", skin_menu, checkable=True)
            act.setChecked(self.current_skin is not None and skin.skin_id == self.current_skin.skin_id)
            act.triggered.connect(lambda _=False, sid=skin.skin_id: self.skinSelected.emit(sid))
            skin_group.addAction(act)
            skin_menu.addAction(act)
        skin_menu.addSeparator()
        skin_menu.addAction("打开皮肤目录 (skins/)").triggered.connect(self.openSkinsFolderRequested.emit)
        skin_menu.addAction("重新扫描皮肤").triggered.connect(self.reloadSkinsRequested.emit)

        # 动态动作菜单（只列出当前皮肤实际有的图）
        pose_menu = menu.addMenu("切换动作")
        pose_group = QActionGroup(pose_menu)
        pose_group.setExclusive(True)
        auto_act = QAction("自动跟随任务状态", pose_menu, checkable=True)
        auto_act.setChecked(not self.override_pose)
        auto_act.triggered.connect(lambda: self.poseOverrideSelected.emit(""))
        pose_group.addAction(auto_act)
        pose_menu.addAction(auto_act)
        if self.current_skin is not None:
            pose_menu.addSeparator()
            for stem in sorted(self.current_skin.poses.keys()):
                act = QAction(pose_label(stem), pose_menu, checkable=True)
                act.setChecked(self.override_pose == stem)
                act.triggered.connect(lambda _=False, s=stem: self.poseOverrideSelected.emit(s))
                pose_group.addAction(act)
                pose_menu.addAction(act)

        # 大小
        size_menu = menu.addMenu("桌宠大小")
        size_group = QActionGroup(size_menu)
        size_group.setExclusive(True)
        for h, label in ((130, "小 (130px)"), (180, "中 (180px)"), (230, "大 (230px)"), (280, "超大 (280px)")):
            act = QAction(label, size_menu, checkable=True)
            act.setChecked(self.settings.height == h)
            act.triggered.connect(lambda _=False, val=h: self._set_height(val))
            size_group.addAction(act)
            size_menu.addAction(act)

        # 选项开关
        opt_menu = menu.addMenu("选项")
        self._add_toggle(opt_menu, "置顶显示", "always_on_top", reapply_flags=True)
        self._add_toggle(opt_menu, "松手重力落地", "gravity_enabled")
        self._add_toggle(opt_menu, "鼠标穿透（从托盘恢复）", "click_through", reapply_flags=True)
        self._add_toggle(opt_menu, "全屏游戏时自动半透明穿透", "auto_avoid_fullscreen")
        self._add_toggle(opt_menu, "任务运行时自动半透明穿透", "auto_avoid_active_run")
        self._add_toggle(opt_menu, "显示气泡提示", "show_bubbles")
        self._add_toggle(opt_menu, "动作跟随任务状态", "follow_run_status")

        menu.addSeparator()
        menu.addAction("退出桌宠").triggered.connect(self.quitRequested.emit)
        return menu

    def _add_toggle(self, menu: QMenu, label: str, attr: str, *, reapply_flags: bool = False) -> None:
        act = QAction(label, menu, checkable=True)
        act.setChecked(bool(getattr(self.settings, attr)))

        def on_triggered(checked: bool) -> None:
            setattr(self.settings, attr, bool(checked))
            self.settings.save()
            if reapply_flags:
                self._apply_window_flags()
            self.settingsChanged.emit()

        act.triggered.connect(on_triggered)
        menu.addAction(act)

    def _set_height(self, height: int) -> None:
        self.settings.height = height
        self.settings.save()
        self._reload_sprite()

    def _show_context_menu(self, global_pos: QPoint) -> None:
        menu = self.build_menu()
        menu.exec(global_pos)
