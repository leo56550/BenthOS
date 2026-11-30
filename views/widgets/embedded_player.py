import os
import time
import cv2
import numpy as np
import pandas as pd
from PyQt6 import QtCore, QtGui, QtWidgets
try:
    from PyQt6.QtSvgWidgets import QSvgWidget as _QSvgWidget
    _HAS_SVG = True
except ImportError:
    _HAS_SVG = False
from PyQt6.QtMultimedia import QMediaPlayer, QAudioOutput
from PyQt6.QtMultimediaWidgets import QVideoWidget

from services.image_service import process_image_dehaze, calculate_water_light, process_image_he
from views.widgets.timeline_widget import VideoTimeline
from views.dialogs.telemetry_dialog import TelemetryDialog
from views.style import (C_INDIGO, C_CERULEAN, C_JASPER, C_MELON,
                          C_BG_DARK, C_PRESSED, C_BORDER_SUB, BTN_PRIMARY, BTN_TOGGLE, SLIDER)

_SLIDER_STYLE = SLIDER
_BTN_STYLE = BTN_PRIMARY
_TOGGLE_STYLE = BTN_TOGGLE

_CAM_BTN_STYLE = """
QPushButton {
    background-color: #1b2c3d;
    color: #607080;
    font-weight: bold;
    border: 2px solid #3a4a5a;
    border-radius: 5px;
    padding: 4px 20px;
    font-size: 11px;
    font-family: "Segoe UI", sans-serif;
    letter-spacing: 0.5px;
}
QPushButton:checked {
    background-color: #2778A2;
    color: #ffffff;
    border: 2px solid #2778A2;
}
QPushButton:hover:!checked {
    background-color: #25384d;
    color: #b0c8d8;
    border-color: #4a6070;
}
QPushButton:hover:checked {
    background-color: #3290c2;
    border-color: #3290c2;
}
"""

_BTN_ARDOISE_MANQUANTE_STYLE = """
QPushButton {
    background-color: #2e1800;
    color: #f0a030;
    font-weight: bold;
    border: 1px solid #8b5e10;
    border-radius: 4px;
    padding: 5px 10px;
    font-size: 11px;
    font-family: "Segoe UI", sans-serif;
    letter-spacing: 0.3px;
}
QPushButton:hover {
    background-color: #4a2a00;
    color: #ffc050;
    border-color: #c07820;
}
QPushButton:disabled {
    background-color: #181818;
    color: #484848;
    border-color: #282828;
}
"""


class _FullscreenWindow(QtWidgets.QWidget):
    """Fenêtre plein écran — double-clic ou Échap pour quitter."""

    exit_requested  = QtCore.pyqtSignal()
    step_frame      = QtCore.pyqtSignal(int)   # nombre de frames (signée)
    seek_seconds    = QtCore.pyqtSignal(int)   # saut en secondes entières (signé)
    toggle_play     = QtCore.pyqtSignal()
    speed_up        = QtCore.pyqtSignal()
    speed_down      = QtCore.pyqtSignal()

    def __init__(self):
        super().__init__(None, QtCore.Qt.WindowType.Window)
        self.setStyleSheet("background: black;")
        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        self.video_L = QVideoWidget()
        self.video_L.setAspectRatioMode(QtCore.Qt.AspectRatioMode.KeepAspectRatio)
        layout.addWidget(self.video_L)

        self.video_R = QVideoWidget()
        self.video_R.setAspectRatioMode(QtCore.Qt.AspectRatioMode.KeepAspectRatio)
        self.video_R.setVisible(False)
        layout.addWidget(self.video_R)

        self._hint = QtWidgets.QLabel("Double-clic ou Échap pour quitter le plein écran", self)
        self._hint.setStyleSheet(
            "color: rgba(255,255,255,200); background: rgba(0,0,0,140);"
            " font-size: 13px; padding: 6px 16px; border-radius: 6px;"
        )
        self._hint.adjustSize()
        self._hint_timer = QtCore.QTimer(self)
        self._hint_timer.setSingleShot(True)
        self._hint_timer.timeout.connect(self._hint.hide)

        # ── OSD (indicateur visuel de touche) ──────────────────────────────
        # Fenêtre top-level sans bordure : flotte au-dessus de la surface native QVideoWidget
        self._osd = QtWidgets.QLabel("")
        self._osd.setWindowFlags(
            QtCore.Qt.WindowType.Tool
            | QtCore.Qt.WindowType.FramelessWindowHint
            | QtCore.Qt.WindowType.WindowStaysOnTopHint
        )
        self._osd.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._osd.setAttribute(QtCore.Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._osd.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._osd.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self._osd.setStyleSheet(
            "color: white; background: rgba(0,0,0,170);"
            " font-size: 32px; font-weight: bold;"
            " padding: 14px 32px; border-radius: 14px;"
        )
        self._osd_effect = QtWidgets.QGraphicsOpacityEffect(self._osd)
        self._osd.setGraphicsEffect(self._osd_effect)
        self._osd_anim = QtCore.QPropertyAnimation(self._osd_effect, b"opacity")
        self._osd_anim.setDuration(500)
        self._osd_anim.setStartValue(1.0)
        self._osd_anim.setEndValue(0.0)
        self._osd_anim.setEasingCurve(QtCore.QEasingCurve.Type.OutQuad)
        self._osd_anim.finished.connect(self._osd.hide)
        self._osd_timer = QtCore.QTimer(self)
        self._osd_timer.setSingleShot(True)
        self._osd_timer.timeout.connect(self._osd_anim.start)

    def show_osd(self, text: str):
        """Affiche le texte OSD centré en bas et le fait disparaître après 800ms."""
        self._osd_anim.stop()
        self._osd_timer.stop()
        self._osd.setText(text)
        self._osd.adjustSize()
        self._osd_effect.setOpacity(1.0)
        self._reposition_osd()
        self._osd.show()
        self._osd_timer.start(800)

    def _reposition_osd(self):
        sh = self._osd.sizeHint()
        w, h = sh.width() + 16, sh.height() + 8
        self._osd.resize(w, h)
        origin = self.mapToGlobal(QtCore.QPoint(0, 0))
        x = origin.x() + (self.width() - w) // 2
        y = origin.y() + self.height() - h - 80
        self._osd.move(x, y)

    def closeEvent(self, event):
        self._osd.hide()
        super().closeEvent(event)

    def keyPressEvent(self, event):
        key  = event.key()
        mods = event.modifiers()
        shift = bool(mods & QtCore.Qt.KeyboardModifier.ShiftModifier)
        ctrl  = bool(mods & QtCore.Qt.KeyboardModifier.ControlModifier)
        if key == QtCore.Qt.Key.Key_Escape:
            self.exit_requested.emit()
        elif key == QtCore.Qt.Key.Key_Right:
            if shift:
                self.show_osd("▶  +1 img")
                self.step_frame.emit(+1)
            elif ctrl:
                self.show_osd("▶▶  +10 img")
                self.step_frame.emit(+10)
            else:
                self.show_osd("▶▶▶  +5 s")
                self.seek_seconds.emit(+5)
        elif key == QtCore.Qt.Key.Key_Left:
            if shift:
                self.show_osd("◀  -1 img")
                self.step_frame.emit(-1)
            elif ctrl:
                self.show_osd("◀◀  -10 img")
                self.step_frame.emit(-10)
            else:
                self.show_osd("◀◀◀  -5 s")
                self.seek_seconds.emit(-5)
        elif key in (QtCore.Qt.Key.Key_Plus, QtCore.Qt.Key.Key_Equal):
            self.speed_up.emit()
        elif key == QtCore.Qt.Key.Key_Minus:
            self.speed_down.emit()
        elif key == QtCore.Qt.Key.Key_Space:
            self.toggle_play.emit()
        else:
            super().keyPressEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self._hint.show()
        self._hint.adjustSize()
        self._hint.move((self.width() - self._hint.width()) // 2, 24)
        self._hint_timer.start(3000)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._hint.isVisible():
            self._hint.move((self.width() - self._hint.width()) // 2, 24)
        if self._osd.isVisible():
            self._reposition_osd()

    def mouseDoubleClickEvent(self, event):
        self.exit_requested.emit()


class _VideoLabel(QtWidgets.QWidget):
    """Widget d'affichage vidéo — stocke un QImage et le scale dans paintEvent sans passer par QPixmap."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self._image: QtGui.QImage | None = None

    def set_image(self, image: QtGui.QImage):
        self._image = image
        self.update()

    def clear(self):
        self._image = None
        self.update()

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.fillRect(self.rect(), QtCore.Qt.GlobalColor.black)
        if self._image is not None and not self._image.isNull():
            scaled = self._image.size().scaled(
                self.size(), QtCore.Qt.AspectRatioMode.KeepAspectRatio)
            x = (self.width() - scaled.width()) // 2
            y = (self.height() - scaled.height()) // 2
            painter.drawImage(QtCore.QRect(x, y, scaled.width(), scaled.height()), self._image)
        painter.end()


class EmbeddedVideoPlayer(QtWidgets.QWidget):
    """Lecteur vidéo embarqué avec timeline, corrections image et support stéréo."""

    playback_state_changed       = QtCore.pyqtSignal(bool)
    corrections_changed          = QtCore.pyqtSignal()
    batch_tp_profiles_requested  = QtCore.pyqtSignal()

    def sizeHint(self) -> QtCore.QSize:
        # Taille préférée fixe : empêche les layouts parents (splitter de page, etc.)
        # de se redimensionner quand QVideoWidget change son sizeHint au démarrage de la lecture.
        return QtCore.QSize(800, 600)

    def minimumSizeHint(self) -> QtCore.QSize:
        return QtCore.QSize(0, 0)

    def __init__(self, parent=None, zone_definitions=None):
        """Construit l'interface complète : affichage vidéo, timeline, panneaux corrections et télémétrie."""
        super().__init__(parent)

        self.player = QMediaPlayer()
        self.player_R = QMediaPlayer()
        self.audio_output = QAudioOutput()
        self.player.setAudioOutput(self.audio_output)

        self.is_stereo = False
        self.slider_was_playing = False
        self.current_video_path = None
        self.current_video_path_R = None
        self.video_fps = 0.0
        self.current_language = 'fr'
        self._duration_txt_L = 0
        self._duration_txt_R = 0
        self._pts_L: list = []   # PTS de chaque frame cam G (depuis .txt)
        self._pts_R: list = []   # PTS de chaque frame cam D (depuis .txt)

        # Legacy compat
        self.apply_dehaze = False
        self.apply_histogram = False
        self.he_params = {"vB": 3, "vG": 3, "vR": 3}

        # Timer dédié à l'animation fluide du curseur timeline pendant la lecture (~50 fps)
        self._smooth_timer = QtCore.QTimer(self)
        self._smooth_timer.setInterval(20)
        self._smooth_timer.timeout.connect(self._smooth_position_update)
        self._last_ui_update_ms: int = 0
        self._label_update_ms: int = 0
        self._tel_cursor_ms:   int = 0
        # Interpolation entre les mises à jour Qt de position (~50 ms) pour un curseur fluide
        self._interp_pos_ms:   int = 0
        self._interp_time_ms:  int = 0
        # Filtre anti-seek-périmé : positionChanged(old_pos) arrive après is_dragging=False
        self._seek_target_ms:  int = -1   # cible du seek en cours (-1 = inactif)
        self._seek_source_ms:  int = -1   # position avant le seek

        # Image corrections (active only when paused)
        self._last_raw_frame: np.ndarray | None = None
        self._corr_he = False
        self._corr_dehaze = False
        self._corr_contrast = 1.0
        self._corr_brightness = 0

        # ── Layout ──────────────────────────────────────────────────────────
        main_layout = QtWidgets.QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # Video display
        self.display_stack = QtWidgets.QStackedWidget()
        self.display_stack.setStyleSheet("background-color: black; border-radius: 6px 6px 0px 0px;")
        self.display_stack.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Expanding,
            QtWidgets.QSizePolicy.Policy.Ignored,
        )
        self.display_stack.setMinimumSize(QtCore.QSize(0, 0))

        logo_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
                                 "img", "logo_benthos.svg")
        logo_container = QtWidgets.QWidget()
        logo_container.setStyleSheet("background: black;")
        logo_layout = QtWidgets.QVBoxLayout(logo_container)
        logo_layout.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        logo_layout.setContentsMargins(0, 0, 0, 0)
        if _HAS_SVG and os.path.isfile(logo_path):
            self.logo_label = _QSvgWidget(logo_path)
            self.logo_label.setFixedSize(420, 420)
            self.logo_label.setStyleSheet("background: transparent;")
        else:
            self.logo_label = QtWidgets.QLabel()
            self.logo_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
            pixmap = QtGui.QPixmap(logo_path)
            if not pixmap.isNull():
                self.logo_label.setPixmap(
                    pixmap.scaled(420, 420, QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                                  QtCore.Qt.TransformationMode.SmoothTransformation))
            else:
                self.logo_label.setText("BenthOS")
                self.logo_label.setStyleSheet("color: white; font-size: 24px; font-weight: bold;")
        logo_layout.addWidget(self.logo_label, alignment=QtCore.Qt.AlignmentFlag.AlignCenter)
        self.display_stack.addWidget(logo_container)

        # Boutons caméra stéréo (barre au-dessus de la vidéo)
        self.btn_cam_L = QtWidgets.QPushButton("Cam G")
        self.btn_cam_L.setCheckable(True)
        self.btn_cam_L.setChecked(True)
        self.btn_cam_L.setStyleSheet(_CAM_BTN_STYLE)

        self.btn_cam_R = QtWidgets.QPushButton("Cam D")
        self.btn_cam_R.setCheckable(True)
        self.btn_cam_R.setChecked(False)
        self.btn_cam_R.setStyleSheet(_CAM_BTN_STYLE)

        self.btn_cam_both = QtWidgets.QPushButton("Cam G/D")
        self.btn_cam_both.setCheckable(True)
        self.btn_cam_both.setChecked(False)
        self.btn_cam_both.setStyleSheet(_CAM_BTN_STYLE)

        self.cam_bar = QtWidgets.QWidget()
        self.cam_bar.setFixedHeight(36)
        self.cam_bar.setStyleSheet(f"background-color: {C_BG_DARK}; border-bottom: 1px solid {C_BORDER_SUB};")
        cam_bar_layout = QtWidgets.QHBoxLayout(self.cam_bar)
        cam_bar_layout.setContentsMargins(10, 3, 10, 3)
        cam_bar_layout.setSpacing(10)
        cam_bar_layout.addStretch()
        cam_bar_layout.addWidget(self.btn_cam_L)
        cam_bar_layout.addWidget(self.btn_cam_both)
        cam_bar_layout.addWidget(self.btn_cam_R)
        cam_bar_layout.addStretch()
        self._cam_bar_right_stretch = cam_bar_layout.addStretch  # slot réservé côté droit
        self._cam_bar_pinned = False   # True → cam_bar toujours visible même en mono
        self.cam_bar.setVisible(False)

        self.video_container = QtWidgets.QWidget()
        vc_layout = QtWidgets.QHBoxLayout(self.video_container)
        vc_layout.setContentsMargins(0, 0, 0, 0)
        vc_layout.setSpacing(2)

        # Caméra gauche : QVideoWidget (rendu hardware) + overlay corrections (_VideoLabel)
        self.video_widget = QVideoWidget()
        self.video_widget.setAspectRatioMode(QtCore.Qt.AspectRatioMode.KeepAspectRatio)
        # Empêche QVideoWidget d'imposer la résolution native de la vidéo comme taille minimale,
        # ce qui ferait grandir le splitter et expulserait les contrôles en bas de l'écran.
        self.video_widget.setMinimumSize(QtCore.QSize(0, 0))
        self.video_widget.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Expanding,
            QtWidgets.QSizePolicy.Policy.Expanding,
        )
        self.correction_overlay = _VideoLabel()
        self.left_display = QtWidgets.QStackedWidget()
        self.left_display.addWidget(self.video_widget)      # index 0 → lecture hardware
        self.left_display.addWidget(self.correction_overlay)  # index 1 → corrections OpenCV
        self.left_display.setCurrentIndex(0)

        # Caméra droite (stéréo uniquement)
        self.video_widget_R = QVideoWidget()
        self.video_widget_R.setAspectRatioMode(QtCore.Qt.AspectRatioMode.KeepAspectRatio)
        self.video_widget_R.setMinimumSize(QtCore.QSize(0, 0))
        self.video_widget_R.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Expanding,
            QtWidgets.QSizePolicy.Policy.Expanding,
        )
        self.video_widget_R.setVisible(False)

        vc_layout.addWidget(self.left_display)
        vc_layout.addWidget(self.video_widget_R)
        self.display_stack.addWidget(self.video_container)

        # Connecter les players à leurs QVideoWidget (rendu natif, 0 CPU)
        self.player.setVideoOutput(self.video_widget)
        self.player_R.setVideoOutput(self.video_widget_R)

        # Event filter pour double-clic plein écran
        self.video_widget.installEventFilter(self)
        self.correction_overlay.installEventFilter(self)

        # Time bar
        self.time_layout = QtWidgets.QHBoxLayout()
        self.time_layout.setContentsMargins(10, 4, 10, 4)

        self.lbl_top_time = QtWidgets.QLabel("00:00 / 00:00")
        self.lbl_top_time.setStyleSheet(
            f"color: {C_MELON}; font-weight: bold; font-size: 13px; border: none;"
            " font-family: 'Segoe UI', sans-serif;")
        # Largeur fixe pour que le label ne rétrécisse/élargisse jamais le splitter
        self.lbl_top_time.setFixedWidth(160)
        self.time_layout.addWidget(self.lbl_top_time)

        _lbl_style = "color: #b0c8d8; font-size: 12px; margin-left: 12px; border: none;"
        self.lbl_frame_number = QtWidgets.QLabel("Frame: -")
        self.lbl_frame_number.setStyleSheet(_lbl_style)
        self.lbl_frame_number.setFixedWidth(130)
        self.time_layout.addWidget(self.lbl_frame_number)

        self.lbl_frame_number_R = QtWidgets.QLabel("Image D: -")
        self.lbl_frame_number_R.setStyleSheet(_lbl_style)
        self.lbl_frame_number_R.setFixedWidth(130)
        self.lbl_frame_number_R.setVisible(False)
        self.time_layout.addWidget(self.lbl_frame_number_R)
        self.time_layout.addStretch()

        # Timeline
        self.scroll_area_timeline = QtWidgets.QScrollArea()
        self.scroll_area_timeline.setWidgetResizable(True)
        self.scroll_area_timeline.setHorizontalScrollBarPolicy(
            QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.scroll_area_timeline.setVerticalScrollBarPolicy(
            QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area_timeline.setStyleSheet(
            "QScrollArea { border: none; background-color: #141414; }")

        self.timeline = VideoTimeline([], parent=self, zone_definitions=zone_definitions)
        self.timeline.setMinimumHeight(160)
        self.scroll_area_timeline.setWidget(self.timeline)

        # Playback buttons
        buttons_layout = QtWidgets.QHBoxLayout()
        buttons_layout.setContentsMargins(5, 5, 5, 5)
        buttons_layout.setSpacing(5)

        sys_style = QtWidgets.QApplication.style()
        self.btn_play_pause = QtWidgets.QPushButton()
        self.btn_play_pause.setIcon(sys_style.standardIcon(QtWidgets.QStyle.StandardPixmap.SP_MediaPlay))
        self.btn_goto_start = QtWidgets.QPushButton()
        self.btn_goto_start.setIcon(sys_style.standardIcon(QtWidgets.QStyle.StandardPixmap.SP_MediaSkipBackward))
        self.btn_goto_start.setToolTip("Retour au début de la vidéo")
        self.btn_m10 = QtWidgets.QPushButton("-10s")
        self.btn_m5  = QtWidgets.QPushButton("-5s")
        self.btn_p5  = QtWidgets.QPushButton("+5s")
        self.btn_p10 = QtWidgets.QPushButton("+10s")
        self.btn_x1 = QtWidgets.QPushButton("x1")
        self.btn_x2 = QtWidgets.QPushButton("x2")
        self.btn_x5 = QtWidgets.QPushButton("x5")
        self.btn_x10 = QtWidgets.QPushButton("x10")

        for btn in [self.btn_play_pause, self.btn_goto_start,
                    self.btn_m10, self.btn_m5, self.btn_p5, self.btn_p10]:
            btn.setStyleSheet(_BTN_STYLE)
            buttons_layout.addWidget(btn)

        # Boutons de vitesse : checkable + exclusifs, pour que celui actif reste
        # visuellement distingué (au lieu de rester tous identiques en permanence).
        self._speed_btn_group = QtWidgets.QButtonGroup(self)
        self._speed_btn_group.setExclusive(True)
        for btn in [self.btn_x1, self.btn_x2, self.btn_x5, self.btn_x10]:
            btn.setStyleSheet(_TOGGLE_STYLE)
            btn.setCheckable(True)
            self._speed_btn_group.addButton(btn)
            buttons_layout.addWidget(btn)
        self.btn_x1.setChecked(True)

        self.btn_mute = QtWidgets.QPushButton()
        self.btn_mute.setCheckable(True)
        self.btn_mute.setIcon(sys_style.standardIcon(QtWidgets.QStyle.StandardPixmap.SP_MediaVolume))
        self.btn_mute.setStyleSheet(_TOGGLE_STYLE)
        self.btn_mute.setToolTip("Couper / rétablir le son")
        buttons_layout.addWidget(self.btn_mute)

        buttons_layout.addStretch()

        self.btn_debut_annotation = QtWidgets.QPushButton("DÉBUT ANNOTATION")
        self.btn_debut_annotation.setStyleSheet(_BTN_STYLE)
        self.btn_debut_annotation.setEnabled(False)
        self.btn_debut_annotation.setVisible(False)
        buttons_layout.addWidget(self.btn_debut_annotation)

        self.btn_fin_annotation = QtWidgets.QPushButton("FIN ANNOTATION")
        self.btn_fin_annotation.setStyleSheet(_BTN_STYLE)
        self.btn_fin_annotation.setEnabled(False)
        self.btn_fin_annotation.setVisible(False)
        buttons_layout.addWidget(self.btn_fin_annotation)

        self.btn_ardoise = QtWidgets.QPushButton("SAISIR ARDOISE")
        self.btn_ardoise.setStyleSheet(_BTN_STYLE)
        self.btn_ardoise.setEnabled(False)
        self.btn_ardoise.setToolTip("Saisir l'ardoise à la position courante")
        # Pas ajouté au layout : le bouton n'est visible que dans la page Validation
        # où validation_controller remplace cet attribut par son propre widget ardoise.

        self.btn_telemetry = QtWidgets.QPushButton("Télémétrie")
        self.btn_telemetry.setCheckable(True)
        self.btn_telemetry.setStyleSheet(_TOGGLE_STYLE)
        self.btn_telemetry.setEnabled(False)
        self.btn_telemetry.setToolTip("Afficher / masquer le graphe de télémétrie")
        self.btn_telemetry.toggled.connect(self._on_telemetry_toggled)
        self.btn_telemetry.setContextMenuPolicy(
            QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.btn_telemetry.customContextMenuRequested.connect(
            self._on_telemetry_context_menu)
        self._current_csv_path: str | None = None
        buttons_layout.addWidget(self.btn_telemetry)

        # ── Corrections panel ─────────────────────────────────────────────
        self.corrections_panel = QtWidgets.QFrame()
        self.corrections_panel.setStyleSheet(
            f"QFrame {{ background-color: {C_BG_DARK}; border-top: 1px solid {C_CERULEAN}; }}")
        corr_layout = QtWidgets.QHBoxLayout(self.corrections_panel)
        corr_layout.setContentsMargins(8, 5, 8, 5)
        corr_layout.setSpacing(10)

        self.lbl_corrections_title = QtWidgets.QLabel("Corrections :")
        self.lbl_corrections_title.setStyleSheet(
            f"color: {C_MELON}; font-size: 11px; font-weight: bold; border: none;"
            " font-family: 'Segoe UI', sans-serif;")
        corr_layout.addWidget(self.lbl_corrections_title)

        self.btn_corr_he = QtWidgets.QPushButton("HE")
        self.btn_corr_he.setCheckable(True)
        self.btn_corr_he.setStyleSheet(_TOGGLE_STYLE)
        self.btn_corr_he.toggled.connect(self._on_corr_he_toggled)

        self.btn_corr_dehaze = QtWidgets.QPushButton("Dehaze")
        self.btn_corr_dehaze.setCheckable(True)
        self.btn_corr_dehaze.setStyleSheet(_TOGGLE_STYLE)
        self.btn_corr_dehaze.toggled.connect(self._on_corr_dehaze_toggled)

        sep1 = self._vline()

        self.lbl_contrast_lbl = self._make_corr_label("Contraste :")
        self.slider_contrast = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.slider_contrast.setRange(50, 250)
        self.slider_contrast.setValue(100)
        self.slider_contrast.setFixedWidth(90)
        self.slider_contrast.setStyleSheet(_SLIDER_STYLE)
        self.lbl_contrast_val = self._make_corr_label("1.0×", min_w=32)
        self.slider_contrast.valueChanged.connect(self._on_contrast_changed)

        sep2 = self._vline()

        self.lbl_brightness_lbl = self._make_corr_label("Luminosité :")
        self.slider_brightness = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.slider_brightness.setRange(-100, 100)
        self.slider_brightness.setValue(0)
        self.slider_brightness.setFixedWidth(90)
        self.slider_brightness.setStyleSheet(_SLIDER_STYLE)
        self.lbl_brightness_val = self._make_corr_label("0", min_w=25)
        self.slider_brightness.valueChanged.connect(self._on_brightness_changed)

        sep3 = self._vline()

        self.btn_reset_corr = QtWidgets.QPushButton("Reset")
        self.btn_reset_corr.setStyleSheet(_TOGGLE_STYLE)
        self.btn_reset_corr.clicked.connect(self._reset_corrections)

        self.lbl_pause_hint = QtWidgets.QLabel("⏸ pause pour contraste/luminosité")
        self.lbl_pause_hint.setStyleSheet(f"color: {C_BORDER_SUB}; font-size: 10px; border: none; font-style: italic;")

        for w in [self.btn_corr_he, self.btn_corr_dehaze, sep1,
                  self.lbl_contrast_lbl, self.slider_contrast, self.lbl_contrast_val,
                  sep2, self.lbl_brightness_lbl, self.slider_brightness, self.lbl_brightness_val,
                  sep3, self.btn_reset_corr]:
            corr_layout.addWidget(w)
        corr_layout.addStretch()
        corr_layout.addWidget(self.lbl_pause_hint)

        # ── Telemetry dialog ──────────────────────────────────────────────
        self.telemetry_dialog = TelemetryDialog(self)
        self.telemetry_dialog.finished.connect(lambda _: self.btn_telemetry.setChecked(False))
        self.telemetry_dialog.time_clicked.connect(
            lambda t_s: self.player.setPosition(self._pts_to_qt(int(t_s * 1000))))

        # ── Splitter ──────────────────────────────────────────────────────
        self.splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)
        self.splitter.setChildrenCollapsible(False)

        # Conteneur vidéo : cam_bar (stéréo) + display_stack
        video_outer = QtWidgets.QWidget()
        video_outer.setStyleSheet("background: black;")
        # Politique Ignored sur l'axe vertical : le QSplitter interne ne doit JAMAIS
        # utiliser le sizeHint de QVideoWidget (qui passe de 320×240 à la résolution native
        # dès la première frame) pour redistribuer l'espace. Sans cela, le splitter se
        # redimensionne à chaque play/pause et expulse les contrôles hors de l'écran.
        video_outer.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Expanding,
            QtWidgets.QSizePolicy.Policy.Ignored,
        )
        video_outer.setMinimumSize(QtCore.QSize(0, 0))
        video_outer_layout = QtWidgets.QVBoxLayout(video_outer)
        video_outer_layout.setContentsMargins(0, 0, 0, 0)
        video_outer_layout.setSpacing(0)
        video_outer_layout.addWidget(self.cam_bar)
        video_outer_layout.addWidget(self.display_stack)
        self.splitter.addWidget(video_outer)

        bottom_container = QtWidgets.QWidget()
        bottom_container.setStyleSheet(f"background-color: {C_BG_DARK};")
        # Garantit que les contrôles (timeline + boutons) restent toujours visibles
        # même si le QVideoWidget tente d'élargir le panneau vidéo au-delà du disponible.
        bottom_container.setMinimumHeight(220)
        bottom_vbox = QtWidgets.QVBoxLayout(bottom_container)
        bottom_vbox.setContentsMargins(0, 0, 0, 0)
        bottom_vbox.setSpacing(0)

        time_container = QtWidgets.QWidget()
        time_container.setStyleSheet(f"background-color: {C_BG_DARK};")
        time_container.setLayout(self.time_layout)
        buttons_container = QtWidgets.QWidget()
        buttons_container.setStyleSheet(f"background-color: {C_BG_DARK};")
        buttons_container.setLayout(buttons_layout)

        bottom_vbox.addWidget(time_container, 0)
        bottom_vbox.addWidget(self.scroll_area_timeline, 1)
        bottom_vbox.addWidget(buttons_container, 0)
        bottom_vbox.addWidget(self.corrections_panel, 0)

        self.splitter.addWidget(bottom_container)
        self.splitter.setSizes([400, 260])
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        main_layout.addWidget(self.splitter)

        # ── Signals ───────────────────────────────────────────────────────
        self.btn_play_pause.clicked.connect(self._toggle_play_pause)
        self.player.playbackStateChanged.connect(self._update_play_pause_icon)
        self.btn_goto_start.clicked.connect(self._goto_start)
        self.btn_m10.clicked.connect(lambda: self.jump_time_offset(-10000))
        self.btn_m5.clicked.connect(lambda: self.jump_time_offset(-5000))
        self.btn_p5.clicked.connect(lambda: self.jump_time_offset(5000))
        self.btn_p10.clicked.connect(lambda: self.jump_time_offset(10000))
        self.btn_x1.clicked.connect(lambda: self.set_playback_rate_all(1.0))
        self.btn_x2.clicked.connect(lambda: self.set_playback_rate_all(2.0))
        self.btn_x5.clicked.connect(lambda: self.set_playback_rate_all(5.0))
        self.btn_x10.clicked.connect(lambda: self.set_playback_rate_all(10.0))
        self.btn_mute.toggled.connect(self._on_mute_toggled)

        self.btn_cam_L.toggled.connect(self._on_cam_L_toggled)
        self.btn_cam_R.toggled.connect(self._on_cam_R_toggled)
        self.btn_cam_both.toggled.connect(self._on_cam_both_toggled)

        self.player.positionChanged.connect(self.on_player_position_changed)
        self.player.durationChanged.connect(self.on_player_duration_changed)
        self.player_R.durationChanged.connect(self._on_player_R_duration_changed)
        self.player_R.positionChanged.connect(self._on_player_R_position_changed)
        self.timeline.timeChanged.connect(self.on_timeline_pressed)
        self.timeline.sliderMoved.connect(self.on_timeline_released)
        self.player.playbackStateChanged.connect(self._on_playback_state_changed)

        self.df_telemetry = None
        self._update_corrections_enabled(is_playing=False)
        self.set_language(self.current_language)

        self._fs_window: _FullscreenWindow | None = None

        # Raccourcis clavier (actifs quand le player ou l'un de ses enfants a le focus)
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
        _ctx = QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut
        sc_space = QtGui.QShortcut(QtGui.QKeySequence(QtCore.Qt.Key.Key_Space), self)
        sc_space.setContext(_ctx)
        sc_space.activated.connect(self._toggle_play_pause)
        sc_right = QtGui.QShortcut(QtGui.QKeySequence(QtCore.Qt.Key.Key_Right), self)
        sc_right.setContext(_ctx)
        sc_right.activated.connect(lambda: self.jump_time_offset(+5000))
        sc_left = QtGui.QShortcut(QtGui.QKeySequence(QtCore.Qt.Key.Key_Left), self)
        sc_left.setContext(_ctx)
        sc_left.activated.connect(lambda: self.jump_time_offset(-5000))
        sc_right_1 = QtGui.QShortcut(
            QtGui.QKeySequence(QtCore.Qt.Modifier.SHIFT | QtCore.Qt.Key.Key_Right), self)
        sc_right_1.setContext(_ctx)
        sc_right_1.activated.connect(lambda: self._step_frame(+1))
        sc_left_1 = QtGui.QShortcut(
            QtGui.QKeySequence(QtCore.Qt.Modifier.SHIFT | QtCore.Qt.Key.Key_Left), self)
        sc_left_1.setContext(_ctx)
        sc_left_1.activated.connect(lambda: self._step_frame(-1))
        sc_right_10 = QtGui.QShortcut(
            QtGui.QKeySequence(QtCore.Qt.Modifier.CTRL | QtCore.Qt.Key.Key_Right), self)
        sc_right_10.setContext(_ctx)
        sc_right_10.activated.connect(lambda: self._step_frame(+10))
        sc_left_10 = QtGui.QShortcut(
            QtGui.QKeySequence(QtCore.Qt.Modifier.CTRL | QtCore.Qt.Key.Key_Left), self)
        sc_left_10.setContext(_ctx)
        sc_left_10.activated.connect(lambda: self._step_frame(-10))
        # +/- (accélérer/ralentir) : géré globalement par AppController.eventFilter,
        # pas ici, pour ne pas dépendre du focus précis du widget dès l'arrivée sur
        # la page (cf. _speed_step ci-dessous, appelée directement par ce filtre).

    # ── Helpers ───────────────────────────────────────────────────────────

    @staticmethod
    def _make_corr_label(text: str, min_w: int = 0) -> QtWidgets.QLabel:
        """Crée un QLabel stylisé pour le panneau corrections."""
        lbl = QtWidgets.QLabel(text)
        style = f"color: #b0c8d8; font-size: 11px; border: none; font-family: 'Segoe UI', sans-serif;"
        if min_w:
            style += f" min-width: {min_w}px;"
        lbl.setStyleSheet(style)
        return lbl

    @staticmethod
    def _vline() -> QtWidgets.QFrame:
        """Crée un séparateur vertical pour les barres de boutons."""
        sep = QtWidgets.QFrame()
        sep.setFrameShape(QtWidgets.QFrame.Shape.VLine)
        sep.setStyleSheet("color: #2a4057;")
        return sep

    # ── Language ──────────────────────────────────────────────────────────

    def translate(self, fr: str, en: str) -> str:
        """Retourne la chaîne fr ou en selon la langue active."""
        return fr if self.current_language == 'fr' else en

    def set_language(self, language: str):
        """Met à jour la langue et rafraîchit les tooltips et labels de temps."""
        self.current_language = language
        self.btn_play_pause.setToolTip(self.translate("LIRE / PAUSE", "PLAY / PAUSE"))
        self.btn_goto_start.setToolTip(self.translate(
            "Retour au début de la vidéo", "Jump to the start of the video"))
        self.btn_mute.setToolTip(self.translate("Couper / rétablir le son", "Mute / unmute audio"))
        self.btn_cam_L.setText(self.translate("Cam G", "Cam L"))
        self.btn_cam_L.setToolTip(self.translate("Afficher/masquer caméra gauche", "Show/hide left camera"))
        self.btn_cam_R.setText(self.translate("Cam D", "Cam R"))
        self.btn_cam_R.setToolTip(self.translate("Afficher/masquer caméra droite", "Show/hide right camera"))
        self.btn_cam_both.setText(self.translate("Cam G/D", "Cam L/R"))
        self.btn_cam_both.setToolTip(self.translate("Afficher les deux caméras côte-à-côte", "Show both cameras side-by-side"))
        self.lbl_corrections_title.setText(self.translate("Corrections :", "Corrections:"))
        self.btn_corr_he.setToolTip(self.translate(
            "Égalisation d'histogramme (améliore le contraste global)",
            "Histogram equalization (improves overall contrast)"))
        self.btn_corr_dehaze.setToolTip(self.translate(
            "Réduction de voile (CLAHE sur canal L)",
            "Haze reduction (CLAHE on L channel)"))
        self.lbl_contrast_lbl.setText(self.translate("Contraste :", "Contrast:"))
        self.lbl_brightness_lbl.setText(self.translate("Luminosité :", "Brightness:"))
        self.btn_reset_corr.setText(self.translate("Réinitialiser", "Reset"))
        self.btn_reset_corr.setToolTip(self.translate(
            "Réinitialiser toutes les corrections", "Reset all corrections"))
        self.lbl_pause_hint.setText(self.translate("⏸ pause pour contraste/luminosité", "⏸ pause for contrast/brightness"))
        self.btn_telemetry.setText(self.translate("Télémétrie", "Telemetry"))
        self.btn_telemetry.setToolTip(self.translate(
            "Afficher / masquer le graphe de télémétrie", "Show / hide the telemetry graph"))
        self.btn_ardoise.setToolTip(self.translate(
            "Saisir l'ardoise à la position courante", "Record the slate at the current position"))
        self.btn_debut_annotation.setText(self.translate("DÉBUT ANNOTATION", "ANNOTATION START"))
        self.btn_debut_annotation.setToolTip(self.translate(
            "Marquer le début de l'annotation à la position courante",
            "Mark the annotation start at the current position"))
        self.btn_fin_annotation.setText(self.translate("FIN ANNOTATION", "ANNOTATION END"))
        self.btn_fin_annotation.setToolTip(self.translate(
            "Marquer la fin de l'annotation à la position courante",
            "Mark the annotation end at the current position"))
        if hasattr(self, 'telemetry_dialog'):
            self.telemetry_dialog.set_language(language)
        self.update_top_time_label(self.player.position(), self._effective_duration())
        self.update_frame_label(self.player.position())

    # ── Frame rendering ───────────────────────────────────────────────────

    # ── Image corrections ─────────────────────────────────────────────────

    def _has_active_corrections(self) -> bool:
        """Retourne True si au moins une correction (HE, dehaze, contraste, luminosité) est active."""
        return (self._corr_he or self._corr_dehaze
                or self._corr_contrast != 1.0 or self._corr_brightness != 0)

    def _apply_corrections(self, frame_bgr: np.ndarray) -> np.ndarray:
        """Applique les corrections actives (HE, dehaze, contraste, luminosité) sur frame_bgr."""
        result = frame_bgr.copy()
        if self._corr_he:
            result = process_image_he(result)
        if self._corr_dehaze:
            result = self._dehaze(result)
        if self._corr_contrast != 1.0 or self._corr_brightness != 0:
            result = cv2.convertScaleAbs(result,
                                         alpha=self._corr_contrast,
                                         beta=self._corr_brightness)
        return result

    def _dehaze(self, img: np.ndarray) -> np.ndarray:
        """Débrumage Dark Channel Prior (même algo que l'export de lot, mode sous-marin)."""
        try:
            a_vector = calculate_water_light(img)
            return process_image_dehaze(img, a_vector, is_water=True)
        except Exception:
            return img

    def _grab_frame_opencv(self) -> np.ndarray | None:
        """Lit la frame courante via OpenCV (uniquement en pause, pour les corrections).

        On utilise CAP_PROP_POS_FRAMES (numéro de frame exact) plutôt que
        CAP_PROP_POS_MSEC : ce dernier seek au keyframe le plus proche, ce qui
        peut renvoyer une frame différente de celle affichée par le lecteur Qt
        et provoquer un saut visuel au moment de l'activation HE/DH.
        En mode stéréo cam D, on lit depuis le fichier et la position du player_R.
        """
        cam_R = self.is_stereo and self.btn_cam_R.isChecked()
        video_path = self.current_video_path_R if cam_R else self.current_video_path
        pos_ms = self.player_R.position() if cam_R else self.player.position()
        if not video_path or not os.path.exists(video_path):
            return None
        cap = cv2.VideoCapture(video_path)
        fps = cap.get(cv2.CAP_PROP_FPS)
        if fps <= 0:
            fps = 25.0
        frame_number = round(pos_ms * fps / 1000.0)
        cap.set(cv2.CAP_PROP_POS_FRAMES, frame_number)
        ret, frame = cap.read()
        cap.release()
        return frame if ret else None

    def _refresh_corrections(self):
        """Applique les corrections à la frame courante (pause uniquement) via OpenCV.

        En mode stéréo cam D, on redirige l'overlay left_display vers la frame de
        player_R : video_widget_R (rendu hardware) est masqué et left_display prend
        sa place le temps que les corrections sont actives.
        """
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            return
        cam_R = self.is_stereo and self.btn_cam_R.isChecked()
        if not self._has_active_corrections():
            self.left_display.setCurrentIndex(0)
            # Cam D sans corrections : restaurer vue hardware
            if cam_R:
                self.left_display.setVisible(False)
                self.video_widget_R.setVisible(True)
            return
        frame = self._grab_frame_opencv()
        if frame is None:
            return
        self._last_raw_frame = frame
        corrected = self._apply_corrections(frame)
        h, w = corrected.shape[:2]
        rgb = cv2.cvtColor(corrected, cv2.COLOR_BGR2RGB)
        out_img = QtGui.QImage(rgb.data, w, h, 3 * w,
                               QtGui.QImage.Format.Format_RGB888).copy()
        self.correction_overlay.set_image(out_img)
        # Cam D avec corrections : basculer de video_widget_R vers l'overlay
        if cam_R:
            self.video_widget_R.setVisible(False)
            self.left_display.setVisible(True)
        self.left_display.setCurrentIndex(1)

    def eventFilter(self, obj: QtCore.QObject, event: QtCore.QEvent) -> bool:
        if event.type() == QtCore.QEvent.Type.MouseButtonDblClick:
            if self.current_video_path:
                self._toggle_fullscreen()
                return True
        return super().eventFilter(obj, event)

    def _toggle_fullscreen(self):
        if self._fs_window is not None:
            self._exit_fullscreen()
        else:
            self._enter_fullscreen()

    def _enter_fullscreen(self):
        win = _FullscreenWindow()
        win._hint.setText(self.translate(
            "Double-clic ou Échap pour quitter le plein écran",
            "Double-click or Escape to exit fullscreen"))
        win.exit_requested.connect(self._exit_fullscreen)
        win.step_frame.connect(self._step_frame)
        win.seek_seconds.connect(lambda s: self.jump_time_offset(s * 1000))
        win.toggle_play.connect(self._toggle_play_pause)

        def _on_speed_up():
            self._speed_step(+1)
            rate = self.player.playbackRate() or 1.0
            win.show_osd(f"⬆  ×{int(rate) if rate == int(rate) else rate}")

        def _on_speed_down():
            self._speed_step(-1)
            rate = self.player.playbackRate() or 1.0
            win.show_osd(f"⬇  ×{int(rate) if rate == int(rate) else rate}")

        win.speed_up.connect(_on_speed_up)
        win.speed_down.connect(_on_speed_down)
        # Respecte la même sélection exclusive Gauche/Droite/Les deux qu'en vue normale.
        show_both  = self.is_stereo and self.btn_cam_both.isChecked()
        show_right = self.is_stereo and self.btn_cam_R.isChecked()
        win.video_L.setVisible(not show_right)
        self.player.setVideoOutput(win.video_L)
        if self.is_stereo:
            self.player_R.setVideoOutput(win.video_R)
            win.video_R.setVisible(show_right or show_both)
        # Repasser en rendu hardware (pas de corrections en plein écran)
        self.left_display.setCurrentIndex(0)
        win.showFullScreen()
        self._fs_window = win

    def _exit_fullscreen(self):
        if self._fs_window is None:
            return
        self.player.setVideoOutput(self.video_widget)
        if self.is_stereo:
            self.player_R.setVideoOutput(self.video_widget_R)
        self._fs_window.close()
        self._fs_window = None

    def _on_corr_he_toggled(self, checked: bool):
        """Active/désactive l'égalisation d'histogramme et rafraîchit la frame.

        Les corrections ne peuvent s'appliquer qu'en pause (rendu OpenCV image par
        image, trop lourd pour du temps réel) — on met donc en pause automatiquement
        si l'utilisateur active la correction pendant la lecture, plutôt que de la
        laisser silencieusement sans effet."""
        if checked and self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.pause()
        self._corr_he = checked
        self._refresh_corrections()
        self.corrections_changed.emit()

    def _on_corr_dehaze_toggled(self, checked: bool):
        """Active/désactive le débrumage et rafraîchit la frame (met en pause si besoin,
        voir _on_corr_he_toggled)."""
        if checked and self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.pause()
        self._corr_dehaze = checked
        self._refresh_corrections()
        self.corrections_changed.emit()

    def _on_contrast_changed(self, value: int):
        """Met à jour le facteur de contraste et rafraîchit la frame."""
        self._corr_contrast = value / 100.0
        self.lbl_contrast_val.setText(f"{self._corr_contrast:.1f}×")
        self._refresh_corrections()
        self.corrections_changed.emit()

    def _on_brightness_changed(self, value: int):
        """Met à jour l'offset de luminosité et rafraîchit la frame."""
        self._corr_brightness = value
        self.lbl_brightness_val.setText(str(value))
        self._refresh_corrections()
        self.corrections_changed.emit()

    def _reset_corrections(self):
        """Réinitialise toutes les corrections (HE, dehaze, contraste, luminosité) à leurs valeurs par défaut."""
        for w in [self.btn_corr_he, self.btn_corr_dehaze,
                  self.slider_contrast, self.slider_brightness]:
            w.blockSignals(True)
        self.btn_corr_he.setChecked(False)
        self.btn_corr_dehaze.setChecked(False)
        self.slider_contrast.setValue(100)
        self.slider_brightness.setValue(0)
        for w in [self.btn_corr_he, self.btn_corr_dehaze,
                  self.slider_contrast, self.slider_brightness]:
            w.blockSignals(False)
        self._corr_he = False
        self._corr_dehaze = False
        self._corr_contrast = 1.0
        self._corr_brightness = 0
        self.lbl_contrast_val.setText("1.0×")
        self.lbl_brightness_val.setText("0")
        self._refresh_corrections()

    def _update_corrections_enabled(self, is_playing: bool):
        """Active/grise les contrôles de correction selon l'état de lecture.

        HE et Dehaze restent cliquables même en lecture : les activer met
        automatiquement en pause (voir _on_corr_he_toggled / _on_corr_dehaze_toggled)
        plutôt que de rester inertes tant qu'on ne grise pas explicitement le bouton."""
        enabled = not is_playing
        for w in [self.slider_contrast, self.slider_brightness, self.btn_reset_corr]:
            w.setEnabled(enabled)
        self.lbl_pause_hint.setVisible(is_playing)

    # ── Playback control ──────────────────────────────────────────────────

    def hideEvent(self, event: QtGui.QHideEvent):
        """Pause automatiquement quand la page est masquée (changement de page)."""
        super().hideEvent(event)
        self.pause_all()

    def pause(self):
        """Met en pause le flux principal."""
        self.player.pause()

    def _on_playback_state_changed(self, state):
        """Met à jour l'état des corrections et émet playback_state_changed lors d'un changement d'état."""
        is_playing = (state == QMediaPlayer.PlaybackState.PlayingState)
        if is_playing:
            # Reprendre la lecture : repasser au rendu hardware, purger la frame brute
            self.left_display.setCurrentIndex(0)
            self._last_raw_frame = None
            if self.apply_histogram or self.apply_dehaze:
                self.apply_histogram = False
                self.apply_dehaze = False
            # Décocher HE/DH sans déclencher leurs slots (qui remettraient en pause)
            for btn, flag in ((self.btn_corr_he, '_corr_he'),
                              (self.btn_corr_dehaze, '_corr_dehaze')):
                if btn.isChecked():
                    btn.blockSignals(True)
                    btn.setChecked(False)
                    btn.blockSignals(False)
                    setattr(self, flag, False)
            self._smooth_timer.start()
        else:
            self._smooth_timer.stop()
        self._update_corrections_enabled(is_playing)
        self.playback_state_changed.emit(is_playing)

    def apply_filter(self, correction_type: str):
        """Active une correction HR ou DEHAZE (API de compatibilité legacy)."""
        if correction_type in ("HE", "HR"):
            self.apply_histogram = True
            self.apply_dehaze = False
        elif correction_type == "DEHAZE":
            self.apply_dehaze = True
            self.apply_histogram = False
        self._force_frame_refresh()

    def apply_fixed_correction(self, correction_type: str):
        """Met en pause puis applique une correction (API legacy)."""
        self.pause()
        self.apply_filter(correction_type)

    def remove_filters(self):
        """Désactive toutes les corrections legacy et rafraîchit la frame."""
        if self.apply_histogram or self.apply_dehaze:
            self.apply_histogram = False
            self.apply_dehaze = False
            self._force_frame_refresh()

    def _force_frame_refresh(self):
        """Force le décodage d'une nouvelle frame en déplaçant la position d'un ms."""
        pos = self.player.position()
        if pos > 0:
            self.player.setPosition(pos - 1)
            self.player.setPosition(pos)

    def jump_time_offset(self, ms: int):
        """Déplace la position de lecture de ms millisecondes (positif ou négatif)."""
        target = max(0, min(self.player.position() + ms, self.player.duration()))
        self.player.setPosition(target)
        if self.is_stereo:
            if self._pts_R and self.player_R:
                pts_target = self._qt_to_pts(target)
                self.player_R.setPosition(self._pts_to_qt_R(pts_target))
            else:
                self.player_R.setPosition(target)
        if self.left_display.currentIndex() == 1:
            QtCore.QTimer.singleShot(80, lambda: self._step_frame_overlay(target))

    def _goto_start(self):
        """Retourne au tout début de la vidéo."""
        self.player.setPosition(0)
        if self.is_stereo:
            self.player_R.setPosition(0)
        self.center_scroll_on_cursor()

    def _start_seek(self, target_qt_ms: int):
        """Prépare le filtre anti-positionChanged-périmé et cale l'interpolation sur la cible.
        target_qt_ms est en position Qt (pas en PTS réel)."""
        self._seek_source_ms = self.player.position()
        self._seek_target_ms = target_qt_ms
        self._interp_pos_ms  = target_qt_ms
        self._interp_time_ms = int(time.monotonic() * 1000)

    def on_timeline_pressed(self, target_ms: int):
        """Met le lecteur en pause au début du drag timeline et se positionne sur target_ms."""
        qt_ms = self._pts_to_qt(target_ms)
        if self.timeline.is_dragging and not self.slider_was_playing:
            if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                self.slider_was_playing = True
                self.player.pause()
        self._start_seek(qt_ms)
        self.player.setPosition(qt_ms)
        if self.is_stereo:
            self.player_R.setPosition(self._pts_to_qt_R(target_ms))
        self.center_scroll_on_cursor(target_ms)

    def on_timeline_released(self, target_ms: int):
        """Reprend la lecture si elle était active avant le drag timeline."""
        qt_ms = self._pts_to_qt(target_ms)
        self._start_seek(qt_ms)
        self.player.setPosition(qt_ms)
        if self.is_stereo:
            self.player_R.setPosition(self._pts_to_qt_R(target_ms))
        if self.slider_was_playing:
            self.player.play()
            self.slider_was_playing = False
        elif self.left_display.currentIndex() == 1:
            # Seek manuel avec corrections actives : désactiver HE/Dehaze et afficher la frame brute
            self._reset_corrections()
        self.center_scroll_on_cursor(target_ms)

    def on_player_position_changed(self, position_ms: int):
        """Synchronise le flux R et la timeline quand le lecteur est en pause ou en scrub."""
        # Filtre les positionChanged périmés (émis par player.pause() juste avant le seek)
        if self._seek_target_ms >= 0:
            target = self._seek_target_ms
            source = self._seek_source_ms
            if source > target:  # seek en arrière : ignorer pos > target + marge
                if position_ms > target + 500:
                    return
            elif source < target:  # seek en avant : ignorer pos < target - marge
                if position_ms < target - 500:
                    return
            self._seek_target_ms = -1  # seek terminé, désactiver le filtre

        # Pendant la lecture, le smooth_timer gère les mises à jour UI ;
        # on mémorise la position réelle pour l'interpolation.
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self._interp_pos_ms = position_ms
            self._interp_time_ms = int(time.monotonic() * 1000)
            return

        # En pause/scrub uniquement : resynchronise le flux R via PTS réels (pas Qt brut)
        if self.is_stereo and self._pts_R and self.player_R:
            pts_L_now   = self._qt_to_pts(position_ms)
            qt_R_target = self._pts_to_qt_R(pts_L_now)
            if abs(self.player_R.position() - qt_R_target) > 50:
                self.player_R.setPosition(qt_R_target)
        elif self.is_stereo and abs(self.player_R.position() - position_ms) > 50:
            self.player_R.setPosition(position_ms)

        if self.is_stereo and self.btn_cam_R.isChecked() and self._pts_R and self.player_R:
            pts_ms = self._qt_to_pts_R(self.player_R.position())
        else:
            pts_ms = self._qt_to_pts(position_ms)
        if not self.timeline.is_dragging:
            self.timeline.set_current_position(pts_ms)
            self.center_scroll_on_cursor(pts_ms)

        self.update_top_time_label(pts_ms, self._effective_duration())
        self.update_frame_label(pts_ms)
        if hasattr(self, 'telemetry_dialog') and self.telemetry_dialog.isVisible():
            self.telemetry_dialog.set_cursor(pts_ms / 1000.0)
            self._tel_cursor_ms = int(time.monotonic() * 1000)

    def _smooth_position_update(self):
        """Appelé à ~50 fps pendant la lecture pour animer le curseur timeline en douceur."""
        if self.timeline.is_dragging:
            return
        now_ms = int(time.monotonic() * 1000)
        # Interpolation linéaire en position Qt (ms) entre les mises à jour ~50 ms
        qt_dur = self.player.duration()
        if self._interp_time_ms > 0:
            pos_qt = min(self._interp_pos_ms + (now_ms - self._interp_time_ms),
                         qt_dur if qt_dur > 0 else self._interp_pos_ms)
        else:
            pos_qt = self.player.position()
        # Quand cam D est affichée, le curseur suit sa position réelle
        if self.is_stereo and self.btn_cam_R.isChecked() and self._pts_R and self.player_R:
            pts_ms = self._qt_to_pts_R(self.player_R.position())
        else:
            pts_ms = self._qt_to_pts(pos_qt)
        self.timeline.set_current_position(pts_ms)
        self.center_scroll_on_cursor(pts_ms)
        # Labels mis à jour à ~8 fps pour limiter les redraws texte
        if now_ms - self._label_update_ms >= 120:
            self._label_update_ms = now_ms
            self.update_top_time_label(pts_ms, self._effective_duration())
            self.update_frame_label(pts_ms)
        # Curseur télémétrie synchronisé à ~50 fps (coalescing Qt évite les repaints redondants)
        if (hasattr(self, 'telemetry_dialog') and self.telemetry_dialog.isVisible()
                and now_ms - self._tel_cursor_ms >= 20):
            self._tel_cursor_ms = now_ms
            self.telemetry_dialog.set_cursor(pts_ms / 1000.0)

    def center_scroll_on_cursor(self, pos_ms: int | None = None):
        """Fait défiler la timeline pour garder le curseur de lecture visible au centre."""
        duration = self._effective_duration()
        if duration <= 0:
            return
        if pos_ms is None:
            pos_ms = self.timeline.current_pos
        ratio = pos_ms / duration
        # Utiliser min_zoomed_width() car timeline.width() n'est pas encore à jour après set_zoom()
        cursor_x = int(ratio * self.timeline.min_zoomed_width())
        scrollbar = self.scroll_area_timeline.horizontalScrollBar()
        scrollbar.setValue(cursor_x - (self.scroll_area_timeline.width() // 2))

    def _load_pts_full(self, video_path: str) -> list:
        """Charge tous les PTS (ms) du fichier .txt associé à video_path."""
        from services.motor_service import find_video_txt
        txt_path = find_video_txt(video_path)
        if not os.path.isfile(txt_path):
            return []
        pts = []
        try:
            with open(txt_path, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if line:
                        pts.append(float(line))
        except Exception:
            pass
        return pts

    @staticmethod
    def _find_pts_index(pts: list, target_ms: float) -> int:
        """Retourne l'index dans pts dont la valeur est la plus proche de target_ms."""
        if not pts:
            return 0
        lo, hi = 0, len(pts) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            if pts[mid] < target_ms:
                lo = mid + 1
            else:
                hi = mid
        if lo > 0 and abs(pts[lo - 1] - target_ms) < abs(pts[lo] - target_ms):
            lo -= 1
        return lo

    def _qt_to_pts(self, qt_ms: int) -> int:
        """Convertit une position Qt (ms, N_frames/fps) en PTS réel (ms depuis le .txt) pour cam G."""
        pts = self._pts_L
        qt_dur = self.player.duration()
        if not pts or qt_dur <= 0:
            return qt_ms
        frame_idx = min(int(qt_ms * len(pts) / qt_dur), len(pts) - 1)
        return int(pts[frame_idx])

    def _qt_to_pts_R(self, qt_ms: int) -> int:
        """Convertit une position Qt (ms) en PTS réel (ms) pour cam D (_pts_R)."""
        pts = self._pts_R
        qt_dur = self.player_R.duration() if self.player_R else 0
        if not pts or qt_dur <= 0:
            return self._qt_to_pts(qt_ms)
        frame_idx = min(int(qt_ms * len(pts) / qt_dur), len(pts) - 1)
        return int(pts[frame_idx])

    def _pts_to_qt(self, pts_ms: int) -> int:
        """Convertit un PTS réel (ms) en position Qt (ms) via recherche binaire dans le .txt (cam G)."""
        pts = self._pts_L
        qt_dur = self.player.duration()
        if not pts or qt_dur <= 0:
            return pts_ms
        idx = self._find_pts_index(pts, float(pts_ms))
        return int(idx * qt_dur / len(pts))

    def _pts_to_qt_R(self, pts_ms: int) -> int:
        """Convertit un PTS réel (ms) en position Qt (ms) pour cam D (_pts_R)."""
        pts = self._pts_R
        qt_dur = self.player_R.duration() if self.player_R else 0
        if not pts or qt_dur <= 0:
            return self._pts_to_qt(pts_ms)
        idx = self._find_pts_index(pts, float(pts_ms))
        return int(idx * qt_dur / len(pts))

    def _effective_duration(self) -> int:
        """Durée effective à afficher.
        En stéréo, prend le max des deux caméras.
        Le dernier PTS du .txt est utilisé quand Qt sous-estime la durée
        (header MP4 incomplet suite à un arrêt brutal de la caméra)."""
        dur_L = max(self.player.duration(), self._duration_txt_L)
        if self.is_stereo:
            dur_R = max(self.player_R.duration(), self._duration_txt_R)
            return max(dur_L, dur_R) if dur_R > 0 else dur_L
        return dur_L

    def on_player_duration_changed(self, duration_ms: int):
        """Propage la durée totale à la timeline et rafraîchit les labels."""
        if duration_ms <= 0:
            return
        effective = self._effective_duration()
        self.timeline.set_total_duration(effective)
        self.update_top_time_label(self.player.position(), effective)
        self.update_frame_label(self.player.position())

    def _on_player_R_duration_changed(self, duration_ms: int):
        """En stéréo, recalibrer la timeline si la cam D est plus longue que la cam G."""
        if not self.is_stereo or duration_ms <= 0:
            return
        effective = self._effective_duration()
        if effective > self.timeline.total_duration:
            self.timeline.set_total_duration(effective)
            self.update_top_time_label(self.player.position(), effective)

    def _on_player_R_position_changed(self, qt_pos_ms: int):
        """Met à jour le label Image D après un seek effectif de player_R (hors lecture)."""
        if not self.is_stereo or not self._pts_R:
            return
        from PyQt6.QtMultimedia import QMediaPlayer
        if self.player_R.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            return  # géré par le smooth timer pendant la lecture
        prefix_R = self.translate("Image D", "Frame R")
        pts_R_ms = self._qt_to_pts_R(qt_pos_ms)
        idx_R = self._find_pts_index(self._pts_R, float(pts_R_ms))
        self.lbl_frame_number_R.setText(f"{prefix_R}: {idx_R + 1}")
        self.lbl_frame_number_R.setVisible(True)

    def update_top_time_label(self, position_ms: int, duration_ms: int):
        """Met à jour le label de temps position/durée au format MM:SS."""
        self.lbl_top_time.setText(
            f"{self.timeline._format_ms(position_ms)} / {self.timeline._format_ms(duration_ms)}"
        )

    def update_frame_label(self, pts_ms: int):
        """Met à jour le label de numéro de frame courant (pts_ms = timestamp PTS réel cam G)."""
        prefix_L = self.translate("Image G", "Frame L") if self.is_stereo else self.translate("Image", "Frame")
        prefix_R = self.translate("Image D", "Frame R")

        # ── Cam G ────────────────────────────────────────────────────────────
        if self._pts_L:
            idx_L = self._find_pts_index(self._pts_L, float(pts_ms))
            self.lbl_frame_number.setText(f"{prefix_L}: {idx_L + 1}")
        elif self.video_fps and self.video_fps > 0:
            idx_L = int(pts_ms * self.video_fps / 1000.0)
            self.lbl_frame_number.setText(f"{prefix_L}: {idx_L + 1}")
        else:
            self.lbl_frame_number.setText(f"{prefix_L}: -")

        # ── Cam D (stéréo uniquement) ─────────────────────────────────────────
        if self.is_stereo and self._pts_R and self.player_R:
            pts_R_ms = self._qt_to_pts_R(self.player_R.position())
            idx_R = self._find_pts_index(self._pts_R, float(pts_R_ms))
            self.lbl_frame_number_R.setText(f"{prefix_R}: {idx_R + 1}")
            self.lbl_frame_number_R.setVisible(True)
        else:
            self.lbl_frame_number_R.setVisible(False)

    def _get_video_fps(self, video_path: str) -> float:
        """Lit le FPS de video_path via OpenCV, retourne 0.0 en cas d'échec."""
        if not video_path or not os.path.exists(video_path):
            return 0.0
        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return 0.0
        fps = cap.get(cv2.CAP_PROP_FPS)
        cap.release()
        try:
            return float(fps) if fps > 0 else 0.0
        except Exception:
            return 0.0


    def load_video_and_events(self, video_data, events: list, is_stereo: bool = False,
                              start_position_ms: int = 0, start_frame_number: int = 0,
                              aruco_corners: list | None = None):
        """Charge une vidéo (mono ou stéréo), configure la timeline et démarre la lecture."""
        if self._fs_window is not None:
            self._exit_fullscreen()
        self.player.stop()
        self.player_R.stop()
        self.is_stereo = is_stereo
        self.slider_was_playing = False
        self._last_raw_frame = None
        self.timeline.events = events
        self.timeline.set_depth_profile([])

        has_video = False

        _seek_pos = start_position_ms  # ms pour le player Qt
        _seek_fn = start_frame_number   # frame number pour l'extraction OpenCV (plus fiable sur H.264)

        if is_stereo and isinstance(video_data, list) and len(video_data) >= 2:
            path_l, path_r = video_data[0], video_data[1]
            if os.path.exists(path_l) and os.path.exists(path_r):
                # Gauche affichée par défaut, droite chargée mais masquée (bascule exclusive
                # via btn_cam_L/btn_cam_R) — les deux flux restent synchronisés en arrière-plan
                # pour une bascule instantanée.
                self.left_display.setVisible(True)
                self.video_widget_R.setVisible(False)
                self.video_fps = self._get_video_fps(path_l)
                self.current_video_path = path_l
                self.current_video_path_R = path_r
                self._pts_L = self._load_pts_full(path_l)
                self._pts_R = self._load_pts_full(path_r)
                self._duration_txt_L = int(self._pts_L[-1]) if self._pts_L else 0
                self._duration_txt_R = int(self._pts_R[-1]) if self._pts_R else 0
                self.player.setSource(QtCore.QUrl.fromLocalFile(path_l))
                self.player_R.setSource(QtCore.QUrl.fromLocalFile(path_r))
                has_video = True
            # Reset cam toggles : Gauche sélectionnée, Droite et G/D désélectionnés
            self.btn_cam_L.blockSignals(True)
            self.btn_cam_L.setChecked(True)
            self.btn_cam_L.blockSignals(False)
            self.btn_cam_R.blockSignals(True)
            self.btn_cam_R.setChecked(False)
            self.btn_cam_R.blockSignals(False)
            self.btn_cam_both.blockSignals(True)
            self.btn_cam_both.setChecked(False)
            self.btn_cam_both.blockSignals(False)
            self.cam_bar.setVisible(True)
            for b in (self.btn_cam_L, self.btn_cam_both, self.btn_cam_R):
                b.setVisible(True)
        else:
            self.is_stereo = False
            self.left_display.setVisible(True)
            self.video_widget_R.setVisible(False)
            for b in (self.btn_cam_L, self.btn_cam_both, self.btn_cam_R):
                b.setVisible(False)
            self.cam_bar.setVisible(self._cam_bar_pinned)
            path = video_data[0] if isinstance(video_data, list) else video_data
            self.current_video_path_R = None
            if path and os.path.exists(path):
                self.video_fps = self._get_video_fps(path)
                self.current_video_path = path
                self._pts_L = self._load_pts_full(path)
                self._pts_R = []
                self._duration_txt_L = int(self._pts_L[-1]) if self._pts_L else 0
                self._duration_txt_R = 0
                self.player.setSource(QtCore.QUrl.fromLocalFile(path))
                has_video = True

        self.display_stack.setCurrentIndex(1 if has_video else 0)
        if has_video:
            # Extraire la frame exacte AVANT play_all() — play_all() déclenche
            # _on_playback_state_changed(Playing) qui efface l'overlay (setCurrentIndex(0)).
            # On stocke l'image et on l'affiche seulement APRÈS la pause finale.
            _qr_img: QtGui.QImage | None = None
            if _seek_fn > 0 and self.current_video_path:
                _cv = cv2.VideoCapture(self.current_video_path)
                if _cv.isOpened():
                    _fps_cv = _cv.get(cv2.CAP_PROP_FPS) or 25.0
                    # Seek par frame number — plus fiable que POS_MSEC sur H.264
                    _cv.set(cv2.CAP_PROP_POS_FRAMES, float(_seek_fn))
                    _shown = None
                    _iterations = 0
                    for _ in range(30):
                        _cur_fn = int(_cv.get(cv2.CAP_PROP_POS_FRAMES))
                        _ok, _fr = _cv.read()
                        _iterations += 1
                        if not _ok:
                            break
                        _shown = _fr
                        if _cur_fn >= _seek_fn:
                            break
                    else:
                        pass
                    # Calculer _seek_pos (ms) depuis la frame pour le player Qt
                    if _seek_pos == 0:
                        _seek_pos = int(_seek_fn / _fps_cv * 1000)
                    _cv.release()
                    if _shown is not None:
                        # Dessiner la bounding box depuis les coins stockés lors du scan.
                        _rgb = cv2.cvtColor(_shown, cv2.COLOR_BGR2RGB)
                        _h, _w = _rgb.shape[:2]
                        _qr_img = QtGui.QImage(
                            _rgb.data, _w, _h, 3 * _w,
                            QtGui.QImage.Format.Format_RGB888).copy()
                else:
                    pass

            def _show_qr_overlay():
                """Affiche l'overlay OpenCV — appelé après pause_all() pour ne pas être écrasé."""
                if _qr_img is not None:
                    self.correction_overlay.set_image(_qr_img)
                    self.left_display.setCurrentIndex(1)
                # Forcer les labels et le curseur timeline à _seek_pos :
                # pendant la lecture, on_player_position_changed early-return et le smooth_timer
                # s'arrête à pause → les labels restent à leur dernière valeur (souvent 0ms).
                self.update_top_time_label(_seek_pos, self._effective_duration())
                self.update_frame_label(_seek_pos)
                self.timeline.set_current_position(_seek_pos)
                self.center_scroll_on_cursor(_seek_pos)
                # Donner le focus au player pour que les raccourcis clavier fonctionnent
                self.setFocus()

            self.play_all()
            if _seek_pos > 0:
                # Phase 1 : attendre pos > 0 (media chargé), lancer le seek.
                # Phase 2 : attendre pos >= _seek_pos, mettre en pause et afficher l'overlay.
                _state = [0]
                def _on_pos_seek(pos, _p=_seek_pos):
                    if _state[0] == 0 and pos > 0:
                        _state[0] = 1
                        self.player.setPosition(_p)
                    elif _state[0] == 1 and pos >= _p - 80:
                        _state[0] = 2
                        try:
                            self.player.positionChanged.disconnect(_on_pos_seek)
                        except Exception:
                            pass
                        self.pause_all()
                        _show_qr_overlay()
                self.player.positionChanged.connect(_on_pos_seek)

                def _safety_pause():
                    if _state[0] < 2:
                        _state[0] = 2
                        try:
                            self.player.positionChanged.disconnect(_on_pos_seek)
                        except Exception:
                            pass
                        self.pause_all()
                        _show_qr_overlay()
                QtCore.QTimer.singleShot(2000, _safety_pause)

        self.timeline.update()

    def seek_to_ms(self, target_ms: int):
        """Seek le player vers target_ms (en PTS ms) et met en pause — même logique 2-phases que load_video_and_events."""
        if target_ms <= 0:
            return
        qt_ms   = self._pts_to_qt(target_ms)
        qt_ms_R = self._pts_to_qt_R(target_ms) if (self.is_stereo and self._pts_R) else qt_ms
        _state = [0]

        def _on_pos(pos):
            if _state[0] == 0 and pos > 0:
                _state[0] = 1
                self.player.setPosition(qt_ms)
                if self.is_stereo and self.player_R:
                    self.player_R.setPosition(qt_ms_R)
            elif _state[0] == 1 and pos >= qt_ms - 80:
                _state[0] = 2
                try:
                    self.player.positionChanged.disconnect(_on_pos)
                except Exception:
                    pass
                self.pause_all()

        def _safety():
            if _state[0] < 2:
                _state[0] = 2
                try:
                    self.player.positionChanged.disconnect(_on_pos)
                except Exception:
                    pass
                self.pause_all()

        self.player.positionChanged.connect(_on_pos)
        QtCore.QTimer.singleShot(2000, _safety)
        self.play_all()

    def _on_cam_L_toggled(self, checked: bool):
        """Bascule sur la caméra gauche — exclusif avec la droite (une seule vue affichée)."""
        if not checked:
            self.btn_cam_L.blockSignals(True)
            self.btn_cam_L.setChecked(True)
            self.btn_cam_L.blockSignals(False)
            return
        for btn in (self.btn_cam_R, self.btn_cam_both):
            btn.blockSignals(True)
            btn.setChecked(False)
            btn.blockSignals(False)
        layout = self.video_container.layout()
        if layout:
            layout.setStretch(0, 1)
            layout.setStretch(1, 0)
        self.video_widget_R.setVisible(False)
        self.left_display.setVisible(True)
        self._refresh_corrections()

    def _on_cam_R_toggled(self, checked: bool):
        """Bascule sur la caméra droite — exclusif avec la gauche (une seule vue affichée)."""
        if not checked:
            self.btn_cam_R.blockSignals(True)
            self.btn_cam_R.setChecked(True)
            self.btn_cam_R.blockSignals(False)
            return
        for btn in (self.btn_cam_L, self.btn_cam_both):
            btn.blockSignals(True)
            btn.setChecked(False)
            btn.blockSignals(False)
        layout = self.video_container.layout()
        if layout:
            layout.setStretch(0, 0)
            layout.setStretch(1, 1)
        if self._has_active_corrections():
            self.left_display.setVisible(True)
            self.video_widget_R.setVisible(False)
            self._refresh_corrections()
        else:
            self.left_display.setVisible(False)
            self.video_widget_R.setVisible(True)

    def _on_cam_both_toggled(self, checked: bool):
        """Affiche les deux caméras côte-à-côte."""
        if not checked:
            self.btn_cam_both.blockSignals(True)
            self.btn_cam_both.setChecked(True)
            self.btn_cam_both.blockSignals(False)
            return
        for btn in (self.btn_cam_L, self.btn_cam_R):
            btn.blockSignals(True)
            btn.setChecked(False)
            btn.blockSignals(False)
        self.left_display.setCurrentIndex(0)
        layout = self.video_container.layout()
        if layout:
            layout.setStretch(0, 1)
            layout.setStretch(1, 1)
        self.left_display.setVisible(True)
        self.video_widget_R.setVisible(True)
        self.player_R.setVideoOutput(self.video_widget_R)

    def release_video_file(self, path: str):
        """Stop and clear source if this player holds a file from the same directory as path."""
        if not self.current_video_path:
            return
        if os.path.normpath(os.path.dirname(path)) == os.path.normpath(
                os.path.dirname(self.current_video_path)):
            self.player.stop()
            self.player_R.stop()
            self.player.setSource(QtCore.QUrl())
            self.player_R.setSource(QtCore.QUrl())
            self.current_video_path = None
            self.display_stack.setCurrentIndex(0)

    # Correspondance CSV Raspberry → noms canoniques attendus par TelemetryDialog
    _TELEMETRY_COL_ALIASES = {
        'delta(s)': 'Delta', 'delta_s': 'Delta', 'delta': 'Delta',
        'tempc': 'température', 'temp_c': 'température', 'temp': 'température',
        'temperature': 'température', 'water_temp': 'température',
        'pression': 'pression', 'pressure': 'pression', 'press': 'pression',
        # ExpTime et Lux restent tels quels
    }

    # Pression atmosphérique de référence (hPa) et facteur de conversion hPa → mètres
    _P_ATM_HPA   = 1013.25
    _HPA_TO_METER = 1.0 / 100.55  # eau de mer : ρ ≈ 1025 kg/m³, g = 9.81 m/s²

    def load_dynamic_metadata(self, csv_path: str):
        """Charge le CSV de télémétrie, normalise les noms de colonnes et met à jour le dialog."""
        self._current_csv_path = csv_path
        try:
            df = pd.read_csv(csv_path, sep=None, engine='python')
            df.columns = df.columns.str.strip()

            # Normaliser les noms de colonnes (insensible à la casse)
            rename_map = {col: self._TELEMETRY_COL_ALIASES[col.lower()]
                          for col in df.columns
                          if col.lower() in self._TELEMETRY_COL_ALIASES}
            df.rename(columns=rename_map, inplace=True)

            if 'Delta' not in df.columns:
                print(f"[Télémétrie] Colonne Delta introuvable dans {csv_path}")
                return

            # Convertir les colonnes numériques (virgule décimale possible)
            for col in ['Delta', 'température', 'pression', 'ExpTime', 'Lux']:
                if col in df.columns and df[col].dtype == object:
                    df[col] = pd.to_numeric(
                        df[col].astype(str).str.replace(',', '.'), errors='coerce'
                    )

            # Convertir pression (hPa) → profondeur (m) : depth = (P - P_atm) / 100.55
            if 'pression' in df.columns:
                df['profondeur'] = (df['pression'] - self._P_ATM_HPA) * self._HPA_TO_METER
                df['profondeur'] = df['profondeur'].clip(lower=0)
                df.drop(columns=['pression'], inplace=True)

            self.df_telemetry = df
            dur_s = self.player.duration() / 1000.0
            self.telemetry_dialog.update_data(df, video_duration_s=dur_s)
            self.btn_telemetry.setEnabled(True)

            # Profil de profondeur → timeline
            if 'profondeur' in df.columns and 'Delta' in df.columns:
                profile = []
                for _, row in df.iterrows():
                    try:
                        t_ms = int(float(row['Delta']) * 1000)
                        d = float(row['profondeur'])
                        if t_ms >= 0 and d >= 0:
                            profile.append((t_ms, d))
                    except (TypeError, ValueError):
                        pass
                self.timeline.set_depth_profile(profile)
            else:
                self.timeline.set_depth_profile([])
        except Exception as e:
            print(f"[Télémétrie] Erreur chargement : {e}")

    def _on_telemetry_toggled(self, checked: bool):
        if checked:
            self.telemetry_dialog.show()
        else:
            self.telemetry_dialog.hide()

    def _on_telemetry_context_menu(self, pos):
        menu = QtWidgets.QMenu(self.btn_telemetry)
        menu.setStyleSheet(
            "QMenu { background:#111820; color:#c8d8e8; border:1px solid #2778a2; }"
            "QMenu::item:selected { background:#1a3a50; }"
        )
        act = menu.addAction("Exporter profil température/profondeur")
        act.setEnabled(
            self._current_csv_path is not None
            and hasattr(self.telemetry_dialog, '_profile_curve')
        )
        act_batch = menu.addAction("Exporter tous les profils TP")
        chosen = menu.exec(self.btn_telemetry.mapToGlobal(pos))
        if chosen is act:
            self._export_profile_image()
        elif chosen is act_batch:
            self.batch_tp_profiles_requested.emit()

    def _export_profile_image(self):
        if not self._current_csv_path:
            return
        from pyqtgraph.exporters import ImageExporter
        folder = os.path.dirname(os.path.normpath(self._current_csv_path))
        stem   = os.path.splitext(os.path.basename(self._current_csv_path))[0]
        dest   = os.path.join(folder, f"{stem}_profil_temperature.png")
        try:
            exporter = ImageExporter(self.telemetry_dialog._pw_profile.plotItem)
            exporter.parameters()['width']  = 800
            exporter.parameters()['height'] = 600
            exporter.export(dest)
            QtWidgets.QMessageBox.information(
                self, "Export réussi",
                f"Profil exporté :\n{dest}"
            )
        except Exception as exc:
            QtWidgets.QMessageBox.warning(
                self, "Erreur export",
                f"Impossible d'exporter le profil :\n{exc}"
            )

    def play_all(self):
        """Lance la lecture sur le flux L et (en stéréo) le flux R."""
        self.player.play()
        if self.is_stereo:
            self.player_R.play()

    def pause_all(self):
        """Met en pause le flux L et (en stéréo) le flux R."""
        self.player.pause()
        if self.is_stereo:
            self.player_R.pause()

    def set_playback_rate_all(self, rate: float):
        """Applique une vitesse de lecture sur les deux flux et synchronise les boutons."""
        self.player.setPlaybackRate(rate)
        if self.is_stereo:
            self.player_R.setPlaybackRate(rate)
        _rate_to_btn = {1.0: self.btn_x1, 2.0: self.btn_x2,
                        5.0: self.btn_x5, 10.0: self.btn_x10}
        btn = _rate_to_btn.get(rate)
        if btn and not btn.isChecked():
            btn.setChecked(True)

    _SPEED_STEPS = [1.0, 2.0, 5.0, 10.0]

    def _speed_step(self, direction: int):
        """Passe au palier de vitesse suivant/précédent parmi x1/x2/x5/x10 (raccourcis +/-)."""
        current = self.player.playbackRate() or 1.0
        idx = min(range(len(self._SPEED_STEPS)), key=lambda i: abs(self._SPEED_STEPS[i] - current))
        idx = max(0, min(len(self._SPEED_STEPS) - 1, idx + direction))
        self.set_playback_rate_all(self._SPEED_STEPS[idx])

    def show_fs_osd(self, text: str):
        """Affiche un OSD dans la fenêtre plein écran si elle est ouverte."""
        if self._fs_window is not None:
            self._fs_window.show_osd(text)

    def _toggle_play_pause(self):
        """Bascule entre lecture et pause (raccourci Espace)."""
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.pause_all()
            self.show_fs_osd("⏸  Pause")
        else:
            self.play_all()
            self.show_fs_osd("▶  Lecture")

    def _update_play_pause_icon(self, state):
        """Met à jour l'icône du bouton play/pause selon l'état du lecteur."""
        style = QtWidgets.QApplication.style()
        if state == QMediaPlayer.PlaybackState.PlayingState:
            icon = style.standardIcon(QtWidgets.QStyle.StandardPixmap.SP_MediaPause)
        else:
            icon = style.standardIcon(QtWidgets.QStyle.StandardPixmap.SP_MediaPlay)
        self.btn_play_pause.setIcon(icon)

    def _on_mute_toggled(self, muted: bool):
        self.audio_output.setMuted(muted)
        style = QtWidgets.QApplication.style()
        icon_key = (QtWidgets.QStyle.StandardPixmap.SP_MediaVolumeMuted if muted
                    else QtWidgets.QStyle.StandardPixmap.SP_MediaVolume)
        self.btn_mute.setIcon(style.standardIcon(icon_key))

    def _step_frame(self, direction: int):
        """Avance (+1) ou recule (-1) d'une frame (raccourcis ← →, pause uniquement)."""
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            return
        if not self.video_fps or self.video_fps <= 0:
            return
        frame_ms = max(1, int(1000 / self.video_fps))
        target = max(0, min(self.player.position() + direction * frame_ms,
                            self.player.duration()))
        self.player.setPosition(target)
        if self.is_stereo:
            self.player_R.setPosition(target)
        if self.left_display.currentIndex() == 1:
            # Qt ne rafraîchit pas QVideoWidget en pause → toujours extraire via OpenCV
            QtCore.QTimer.singleShot(50, lambda: self._step_frame_overlay(target))

    def _step_frame_overlay(self, target_ms: int):
        """Affiche la frame à target_ms dans l'overlay OpenCV (step frame en mode correction/ArUco)."""
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            return
        if not self.current_video_path or not os.path.exists(self.current_video_path):
            return
        cap = cv2.VideoCapture(self.current_video_path)
        cap.set(cv2.CAP_PROP_POS_MSEC, float(target_ms))
        ret, frame = cap.read()
        cap.release()
        if not ret:
            return
        self._last_raw_frame = frame
        if self._has_active_corrections():
            frame = self._apply_corrections(frame)
        h, w = frame.shape[:2]
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        img = QtGui.QImage(rgb.data, w, h, 3 * w,
                           QtGui.QImage.Format.Format_RGB888).copy()
        self.correction_overlay.set_image(img)
        self.left_display.setCurrentIndex(1)
        self.update_top_time_label(target_ms, self._effective_duration())
        self.update_frame_label(target_ms)
        self.timeline.set_current_position(target_ms)
        self.center_scroll_on_cursor(target_ms)

    def resizeEvent(self, ev):
        super().resizeEvent(ev)

    def set_ardoise_missing_overlay(self, visible: bool):
        pass
