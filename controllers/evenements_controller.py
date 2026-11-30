import os
import re
import json
import copy
import shutil
import uuid
import cv2
from PyQt6 import QtCore, QtGui, QtWidgets

from services.motor_service import get_motor_stable_timestamps, find_system_event_csv, find_video_csv, find_pts_frame_index
from services.motor_rotation_detection_service import (
    MotorRotationDetectionWorker, MotorRotationBatchWorker, _timecode_to_ms,
)
from services.campaign_service import (
    get_video_json_path, get_campaign_output_dir,
    resolve_video_json_path, build_video_output_name,
    get_temp_json_path,
)
from services.image_service import extract_frame_at_time
from services.video_service import check_stereo_status
from services.export_service import ExportWorker
from services.sound_service import get_sound_service
from views.widgets.embedded_player import EmbeddedVideoPlayer
from views.widgets.video_bar_delegate import VideoBarDelegate
from views.dialogs.export_options_dialog import ExportOptionsDialog
from views.dialogs.batch_export_dialog import BatchExportDialog
from models.video_model import VideoFilterProxyModel
from services.thumbnail_service import THUMB_W, THUMB_H
from controllers.qualif_controller import _CameraFrameWorker
from views.style import BTN_PRIMARY

class _DeleteKeyFilter(QtCore.QObject):
    """Intercepte la touche Suppr sur le tree des événements."""
    def __init__(self, callback, parent=None):
        super().__init__(parent)
        self._cb = callback

    def eventFilter(self, obj, event):
        if (event.type() == QtCore.QEvent.Type.KeyPress
                and event.key() == QtCore.Qt.Key.Key_Delete):
            self._cb()
            return True
        return super().eventFilter(obj, event)


# Bruitage dédié pour certaines valeurs d'événement "Faune / Animal" (poisson/oiseau/tortue).
_ANIMAL_SOUND_MAP = {
    "poisson": "fish", "fish": "fish",
    "oiseau":  "bird", "bird": "bird",
    "tortue":  "turtle", "turtle": "turtle",
}


class _EventTypeDelegate(QtWidgets.QStyledItemDelegate):
    """QComboBox en ligne pour éditer le type d'événement (colonne 2) dans l'arbre."""

    def __init__(self, get_types_fn, parent=None):
        super().__init__(parent)
        self._get_types = get_types_fn

    def createEditor(self, parent, option, index):
        combo = QtWidgets.QComboBox(parent)
        combo.addItems(self._get_types())
        combo.setStyleSheet(
            "QComboBox { background-color:#212a35; color:white; border:1px solid #2778a2; padding:4px; }"
            "QComboBox QAbstractItemView { background-color:#212a35; color:white;"
            " selection-background-color:#2778a2; }"
        )
        combo.activated.connect(lambda: (
            self.commitData.emit(combo),
            self.closeEditor.emit(combo, QtWidgets.QAbstractItemDelegate.EndEditHint.NoHint),
        ))
        return combo

    def setEditorData(self, editor, index):
        current = index.data(QtCore.Qt.ItemDataRole.DisplayRole) or ""
        idx = editor.findText(current)
        if idx >= 0:
            editor.setCurrentIndex(idx)

    def setModelData(self, editor, model, index):
        model.setData(index, editor.currentText(), QtCore.Qt.ItemDataRole.EditRole)


class _CodestationColumnDelegate(QtWidgets.QStyledItemDelegate):
    """Affiche le code station (au lieu de la date brute) dans la colonne 3 de la liste vidéos."""

    def __init__(self, resolver, parent=None):
        super().__init__(parent)
        self._resolver = resolver  # callable(video_path: str) -> str

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        vp = index.sibling(index.row(), 0).data(QtCore.Qt.ItemDataRole.UserRole)
        option.text = self._resolver(str(vp)) if vp else ""


class _BatchLandingWorker(QtCore.QThread):
    """Détecte atterrissage/décollage sur toutes les vidéos de la campagne en tâche de fond."""
    progress = QtCore.pyqtSignal(int, int)           # (done, total)
    result   = QtCore.pyqtSignal(int, int, int, list) # (processed, skipped, failed, errors)

    # Constantes de conversion identiques à EmbeddedVideoPlayer
    _P_ATM_HPA   = 1013.25
    _HPA_TO_METER = 1.0 / 100.55
    _TELEMETRY_COL_ALIASES = {
        'delta(s)': 'Delta', 'delta_s': 'Delta', 'delta': 'Delta',
        'pression': 'pression', 'pressure': 'pression', 'press': 'pression',
    }

    def __init__(self, video_paths: list[str], overwrite: bool = False, parent=None):
        super().__init__(parent)
        self._video_paths = video_paths
        self._overwrite = overwrite

    def run(self):
        import pandas as pd
        processed = skipped = failed = 0
        errors: list[tuple[str, str]] = []
        total = len(self._video_paths)

        for i, video_path in enumerate(self._video_paths):
            if self.isInterruptionRequested():
                break
            self.progress.emit(i, total)
            name = os.path.basename(video_path)

            temp_path = get_temp_json_path(video_path)
            if not os.path.isfile(temp_path):
                skipped += 1
                continue

            # Vérifier si déjà renseigné (sauf overwrite)
            if not self._overwrite:
                try:
                    with open(temp_path, 'r', encoding='utf-8') as f:
                        jdata = json.load(f)
                    vobs = jdata.get("video_observation", {})
                    has_landing  = bool((vobs.get("timecode_landing")  or {}).get("value"))
                    has_takeoff  = bool((vobs.get("timecode_takeoff")   or {}).get("value"))
                    if has_landing and has_takeoff:
                        skipped += 1
                        continue
                except Exception:
                    pass

            csv_path = find_video_csv(video_path)
            if not os.path.isfile(csv_path):
                skipped += 1
                continue

            try:
                df = pd.read_csv(csv_path, sep=None, engine='python')
                df.columns = df.columns.str.strip()
                rename_map = {col: self._TELEMETRY_COL_ALIASES[col.lower()]
                              for col in df.columns
                              if col.lower() in self._TELEMETRY_COL_ALIASES}
                df.rename(columns=rename_map, inplace=True)
                if 'Delta' not in df.columns or 'pression' not in df.columns:
                    skipped += 1
                    continue
                for col in ['Delta', 'pression']:
                    if df[col].dtype == object:
                        df[col] = pd.to_numeric(
                            df[col].astype(str).str.replace(',', '.'), errors='coerce')
                df['profondeur'] = (df['pression'] - self._P_ATM_HPA) * self._HPA_TO_METER
                df['profondeur'] = df['profondeur'].clip(lower=0)

                smooth_window = max(3, len(df) // 60)
                smoothed = df['profondeur'].rolling(window=smooth_window, center=True, min_periods=1).mean()
                times_s  = df['Delta'].values
                max_depth = smoothed.max()
                if max_depth < 0.3:
                    skipped += 1
                    continue
                threshold = max_depth * 0.70
                above = smoothed >= threshold
                landing_idx = above.idxmax() if above.any() else None
                takeoff_idx = above[::-1].idxmax() if above.any() else None
                if landing_idx is None or takeoff_idx is None:
                    failed += 1
                    errors.append((name, "Détection impossible"))
                    continue

                MARGIN_MS = 3000
                landing_ms = max(0, int(float(times_s[landing_idx]) * 1000) + MARGIN_MS)
                takeoff_ms  = max(0, int(float(times_s[takeoff_idx])  * 1000) - MARGIN_MS)

                def _ms_to_tc(ms: int) -> str:
                    s = ms // 1000
                    h, rem = divmod(s, 3600)
                    m, sec = divmod(rem, 60)
                    return f"{h:02d}:{m:02d}:{sec:02d}"

                with open(temp_path, 'r', encoding='utf-8') as f:
                    jdata = json.load(f)
                vobs = jdata.setdefault("video_observation", {})
                for key, ms_val in (("timecode_landing", landing_ms), ("timecode_takeoff", takeoff_ms)):
                    if key in vobs and isinstance(vobs[key], dict):
                        vobs[key]["value"] = _ms_to_tc(ms_val)
                    else:
                        vobs[key] = {"value": _ms_to_tc(ms_val)}
                print(f"[TEMP_JSON] batch landing/takeoff : {os.path.basename(temp_path)}")
                with open(temp_path, 'w', encoding='utf-8') as f:
                    json.dump(jdata, f, indent=4, ensure_ascii=False)
                processed += 1
            except Exception as e:
                failed += 1
                errors.append((name, str(e)))

        self.progress.emit(total, total)
        self.result.emit(processed, skipped, failed, errors)


class BatchFullExportCoordinator(QtCore.QObject):
    """Exporte toutes les vidéos éligibles de la campagne, l'une après l'autre.

    Chaque vidéo passe par le même pipeline que le bouton "Exporter les événements" :
    bornes ATT/DEC → dossier de sortie → JSON+raccourci → lot d'images → CSV VIAME.
    """

    video_started  = QtCore.pyqtSignal(int, int, str)       # (idx_1based, total, video_name)
    video_progress = QtCore.pyqtSignal(int)                  # % images vidéo en cours
    video_done     = QtCore.pyqtSignal(int, int, int, str)  # (done, skipped, failed, msg)
    all_done       = QtCore.pyqtSignal(int, int, int)       # (done, skipped, failed)

    def __init__(self, video_paths, options, working_dir,
                 get_out_dir_fn, copy_companion_fn,
                 get_bounds_fn, generate_csv_fn, generate_csv_no_img_fn,
                 parent=None):
        super().__init__(parent)
        self._queue          = list(video_paths)
        self._options        = options
        self._working_dir    = working_dir
        self._get_out_dir    = get_out_dir_fn
        self._copy_companion = copy_companion_fn
        self._get_bounds     = get_bounds_fn
        self._gen_csv        = generate_csv_fn
        self._gen_csv_no_img = generate_csv_no_img_fn
        self._total          = len(video_paths)
        self._done = self._skipped = self._failed = 0
        self._current_worker = None
        self._cancelled      = False
        self._cur_video      = None
        self._cur_start_ms   = 0
        self._cur_end_ms     = 0

    def start(self):
        self._process_next()

    def cancel(self):
        self._cancelled = True
        if self._current_worker and self._current_worker.isRunning():
            self._current_worker.stop()

    def _process_next(self):
        if self._cancelled or not self._queue:
            self.all_done.emit(self._done, self._skipped, self._failed)
            return

        video_path = self._queue.pop(0)
        idx = self._total - len(self._queue)
        self.video_started.emit(idx, self._total, os.path.basename(video_path))

        bounds = self._get_bounds(video_path)
        if bounds is None:
            self._skipped += 1
            self.video_done.emit(self._done, self._skipped, self._failed,
                                 "Ignorée (pas de bornes ATT/DEC)")
            QtCore.QTimer.singleShot(0, self._process_next)
            return

        start_ms, end_ms = bounds
        self._cur_video    = video_path
        self._cur_start_ms = start_ms
        self._cur_end_ms   = end_ms
        self._copy_companion(video_path)

        options      = self._options
        event_cats   = options.get("event_categories",
                                   ["events_motor", "events_animal", "events_interesting_images"])
        include_imgs = options.get("include_images", True)

        if not include_imgs:
            ok = self._gen_csv_no_img(video_path, start_ms, end_ms, event_cats)
            if ok:
                self._done += 1
                self.video_done.emit(self._done, self._skipped, self._failed, "CSV généré")
            else:
                self._failed += 1
                self.video_done.emit(self._done, self._skipped, self._failed, "Erreur CSV")
            QtCore.QTimer.singleShot(0, self._process_next)
            return

        video_out_dir  = self._get_out_dir(video_path)
        is_stereo, _   = check_stereo_status(video_path)
        session_root   = os.path.dirname(os.path.dirname(video_path))
        matrices_path  = os.path.join(session_root, "matrices.json")

        worker = ExportWorker(
            video_path      = video_path,
            base_output_dir = video_out_dir,
            start_ms        = start_ms,
            end_ms          = end_ms,
            target_fps      = options.get("target_fps", 5),
            events          = [],
            apply_he        = options.get("apply_he", False),
            apply_dh        = options.get("apply_dh", False),
            is_water        = options.get("is_water", False),
            is_stereo       = is_stereo,
            apply_rectify   = options.get("apply_rectify", False),
            json_path       = matrices_path,
        )
        worker.progress_updated.connect(self.video_progress)
        worker.export_finished.connect(self._on_worker_finished)
        worker.export_error.connect(self._on_worker_error)
        worker.export_cancelled.connect(self._on_worker_cancelled)
        self._current_worker = worker
        worker.start()

    def _on_worker_finished(self, saved_count: int):
        event_cats = self._options.get("event_categories",
                                       ["events_motor", "events_animal", "events_interesting_images"])
        self._gen_csv(self._cur_video, self._cur_start_ms, self._cur_end_ms, event_cats)
        self._done += 1
        self.video_done.emit(self._done, self._skipped, self._failed,
                             f"{saved_count} image(s)")
        QtCore.QTimer.singleShot(0, self._process_next)

    def _on_worker_error(self, msg: str):
        self._failed += 1
        self.video_done.emit(self._done, self._skipped, self._failed, f"Erreur : {msg}")
        QtCore.QTimer.singleShot(0, self._process_next)

    def _on_worker_cancelled(self):
        self._cancelled = True
        self.all_done.emit(self._done, self._skipped, self._failed)


class EvenementsController:
    """Contrôleur de la page Événements : capture, édition et export des événements vidéo."""

    def __init__(self, page_widget: QtWidgets.QWidget, shared_model: QtGui.QStandardItemModel,
                 on_video_focused=None, on_events_changed=None,
                 on_export_started=None, on_export_progress=None, on_export_ended=None):
        """Initialise les widgets de la page et connecte les signaux de capture et d'export."""
        self.page = page_widget
        self.video_model = shared_model
        self._on_video_focused = on_video_focused
        self._on_events_changed = on_events_changed
        self._motor_deleted_paths: set = set()  # vidéos dont les rotations ont été supprimées manuellement
        # Reflète l'export en cours dans la barre de statut globale (visible depuis
        # n'importe quelle page), pas seulement dans le panneau de la page Événements.
        # Noms distincts des méthodes _on_export_* (slots Qt) pour éviter tout conflit.
        self._export_started_cb = on_export_started
        self._export_progress_cb = on_export_progress
        self._export_ended_cb = on_export_ended
        self._working_dir: str = ""
        self.current_language = 'en'
        self.export_start_ms = 0
        self.export_end_ms = 0
        self.current_json_path = None
        self.current_video_path = None
        self.event_dictionary = {}
        self.capture_start_time = None
        self._undo_stack: list[dict] = []  # pile undo pour la pose d'événements

        # Pré-remplir les catégories depuis le template pour que les boutons
        # soient visibles dès l'arrivée sur la page, avant toute sélection de vidéo.
        self._build_event_categories_from_template()

        self.left_frame_events = self.page.findChild(QtWidgets.QFrame, "frame_12")
        self.player_container_events = self.page.findChild(QtWidgets.QFrame, "video_timeline_container")
        self.choose_event_container = self.page.findChild(QtWidgets.QFrame, "choose_event_container")

        if self.choose_event_container:
            self.choose_event_container.setMinimumWidth(320)
            self.choose_event_container.setMaximumWidth(420)
            self.choose_event_container.setSizePolicy(
                QtWidgets.QSizePolicy.Policy.Preferred, QtWidgets.QSizePolicy.Policy.Expanding
            )
            self.choose_event_container.setStyleSheet(
                "QFrame { background-color: #181c24; border: 1px solid #2778a2; border-radius: 14px; }"
            )

        self.set_language(self.current_language)

        self.list_event_container = self.page.findChild(QtWidgets.QFrame, "list_event_container")
        self._initialize_list_event_layout()

        self.export_container = (
            self.page.findChild(QtWidgets.QWidget, "container_export")
            or self.page.findChild(QtWidgets.QFrame, "container_export")
        )
        self._initialize_export_ui()

        if self.left_frame_events:
            self.left_frame_events.setMinimumWidth(150)
            # Ne pas dépasser 420 (largeur max de choose_event_container) : sinon frame_12
            # se voit allouer plus d'espace par le splitter que son contenu n'en occupe,
            # et son propre fond bleu reste visible en trou entre la liste et le lecteur.
            self.left_frame_events.setMaximumWidth(420)

        self.proxy_model = VideoFilterProxyModel(self.page)
        self.proxy_model.setSourceModel(self.video_model)
        self.proxy_model.setSortRole(QtCore.Qt.ItemDataRole.UserRole + 2)
        self.proxy_model.sort(0, QtCore.Qt.SortOrder.AscendingOrder)
        self.proxy_model.set_filter_non_exploitable(True)

        if self.player_container_events:
            layout = self.player_container_events.layout() or QtWidgets.QVBoxLayout(self.player_container_events)
            layout.setContentsMargins(0, 0, 0, 0)
            zones = [
                {"label": "Deployment",     "color": QtGui.QColor(39, 120, 162, 180)},  # bleu
                {"label": "Fauna / Animal", "color": QtGui.QColor(217, 79,  56, 180)},  # rouge
                {"label": "Images",         "color": QtGui.QColor(200, 168,   0, 180)}, # jaune
            ]
            self.event_player = EmbeddedVideoPlayer(parent=self.player_container_events, zone_definitions=zones)

            # ── Bascule lecteur / vue des secteurs (overlay sur le player) ──
            self._sector_pixmaps: list = []
            self._sector_slot_labels: dict = {}
            self._sector_worker = None
            self._sector_view_active = False

            # Bouton overlay rattaché au conteneur parent (pas à event_player) pour
            # rester visible quand event_player est masqué (vue secteurs active).
            self.btn_toggle_sector_view = QtWidgets.QPushButton(
                self.translate("📷 Vue des secteurs", "📷 Sector view"),
                self.player_container_events)
            self.btn_toggle_sector_view.setStyleSheet(BTN_PRIMARY)
            self.btn_toggle_sector_view.clicked.connect(self._toggle_sector_view)
            self.btn_toggle_sector_view.setEnabled(False)
            self.btn_toggle_sector_view.adjustSize()
            self.btn_toggle_sector_view.raise_()

            def _pos_sector_btn():
                btn = self.btn_toggle_sector_view
                bw = max(btn.sizeHint().width(), 140)
                bh = btn.sizeHint().height()
                btn.setFixedSize(bw, bh)
                btn.move(self.player_container_events.width() - bw - 8, 6)
                btn.raise_()

            class _SectorBtnWatcher(QtCore.QObject):
                def eventFilter(self_, obj, event):  # noqa: N805
                    if event.type() == QtCore.QEvent.Type.Resize:
                        _pos_sector_btn()
                    return False

            self._sector_btn_watcher = _SectorBtnWatcher(self.player_container_events)
            self.player_container_events.installEventFilter(self._sector_btn_watcher)

            layout.addWidget(self.event_player)

            self._sector_scroll = QtWidgets.QScrollArea()
            self._sector_scroll.setWidgetResizable(True)
            self._sector_scroll.setStyleSheet("background-color: #111820; border: none;")
            _sector_content = QtWidgets.QWidget()
            self._sector_layout = QtWidgets.QVBoxLayout(_sector_content)
            self._sector_layout.setContentsMargins(10, 10, 10, 10)
            self._sector_layout.setSpacing(15)
            self._sector_scroll.setWidget(_sector_content)
            self._sector_scroll.setVisible(False)
            layout.addWidget(self._sector_scroll)

            self.event_player.btn_ardoise.setVisible(False)
            # Boutons annotation déplacés dans le panneau "Sélection d'événement" (sous
            # Atterrissage/Décollage/Rotation moteur) : ceux du player restent cachés.
            self.event_player.btn_debut_annotation.setVisible(False)
            self.event_player.btn_fin_annotation.setVisible(False)

            self.event_player.timeline.eventResized.connect(self.refresh_event_list)
            if hasattr(self.event_player.timeline, 'eventMoved'):
                self.event_player.timeline.eventMoved.connect(self.refresh_event_list)
                self.event_player.timeline.eventMoved.connect(self._on_timeline_event_moved)
            elif hasattr(self.event_player.timeline, 'eventChanged'):
                self.event_player.timeline.eventChanged.connect(self.refresh_event_list)

            # Désactive les boutons d'événement tant que la vidéo est à t=0
            self.event_player.player.positionChanged.connect(self._on_player_position_changed)
            self._update_event_buttons_enabled(False)

            self.event_player.timeline.eventSelected.connect(self.on_timeline_event_selected)
            self.event_player.timeline.eventDoubleClicked.connect(self._seek_to_event)
            self.event_player.timeline.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
            self.event_player.timeline.customContextMenuRequested.connect(
                lambda pos: self.open_context_menu(pos, self.event_player.timeline)
            )
            self._timeline_del_filter = _DeleteKeyFilter(
                self._delete_selected_timeline_event, self.event_player.timeline
            )
            self.event_player.timeline.installEventFilter(self._timeline_del_filter)
            self.event_player.timeline.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
            self._initialize_event_dropdown_menus()


        self.tree_view_events = self.page.findChild(QtWidgets.QTreeView, "treeView")
        if self.tree_view_events:
            self.tree_view_events.setModel(self.proxy_model)
            self.tree_view_events.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
            self.tree_view_events.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
            self.tree_view_events.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
            self.tree_view_events.setIconSize(QtCore.QSize(THUMB_W, THUMB_H))
            self.tree_view_events.setHeaderHidden(True)
            self.tree_view_events.setColumnHidden(1, True)
            self.tree_view_events.setColumnHidden(2, True)
            self.tree_view_events.header().setStretchLastSection(False)
            self.tree_view_events.header().setSectionResizeMode(
                0, QtWidgets.QHeaderView.ResizeMode.Stretch
            )
            self.tree_view_events.clicked.connect(self.on_video_selected)
            self._bar_delegate = VideoBarDelegate(self.tree_view_events)
            # Panneau trop étroit sur cette page pour afficher Heure + Durée + Taille en entier —
            # Taille est l'info la moins utile ici (pas de mise en avant rouge courte/légère
            # sur cette page, contrairement à la page Validation).
            self._bar_delegate.show_size = False
            self.tree_view_events.setItemDelegateForColumn(0, self._bar_delegate)
            self._codestation_delegate = _CodestationColumnDelegate(
                self._get_codestation_for_video, self.tree_view_events)
            self.tree_view_events.setItemDelegateForColumn(3, self._codestation_delegate)
            self.tree_view_events.header().setSectionResizeMode(
                3, QtWidgets.QHeaderView.ResizeMode.Fixed
            )
            # Colonne codestation resserrée pour laisser un maximum de largeur à la colonne 0
            # (nom + heure/durée/taille) — le panneau de cette page est plus étroit qu'ailleurs.
            self.tree_view_events.setColumnWidth(3, 88)

        if hasattr(self, 'tree_captures') and self.tree_captures:
            self.tree_captures.itemChanged.connect(self.on_arbre_item_changed)

    # --- Language ---

    def translate(self, fr: str, en: str) -> str:
        """Retourne fr ou en selon la langue active."""
        return fr if self.current_language == 'fr' else en

    def _get_tree_headers(self):
        """Retourne les en-têtes de l'arbre événements selon la langue active."""
        if self.current_language == 'en':
            return ["Start", "End", "", "", "Comment"]
        return ["Début", "Fin", "", "", "Commentaire"]

    def set_language(self, language: str):
        """Met à jour la langue et rafraîchit les en-têtes de l'arbre."""
        self.current_language = language
        if hasattr(self, 'event_player'):
            self.event_player.set_language(language)
        if hasattr(self, 'btn_toggle_sector_view'):
            if not self._sector_view_active:
                self.btn_toggle_sector_view.setText(self.translate("📷 Vue des secteurs", "📷 Sector view"))
            else:
                self.btn_toggle_sector_view.setText(self.translate("🎬 Lecteur", "🎬 Player"))
        if hasattr(self, 'btn_batch_landing'):
            self.btn_batch_landing.setText(self.translate("Calculer ATT/DEC", "Calculate LND/TKF"))
            self.btn_batch_landing.setToolTip(self.translate(
                "Détecte automatiquement atterrissage et décollage pour toutes les vidéos "
                "qui ont un CSV de télémétrie (ne remplace pas les valeurs déjà saisies).",
                "Auto-detect landing and takeoff for all videos that have a telemetry CSV "
                "(does not overwrite already set values)."))
        if hasattr(self, '_bar_delegate'):
            self._bar_delegate.set_language(language)
            if hasattr(self, 'tree_view_events') and self.tree_view_events:
                self.tree_view_events.viewport().update()
        if hasattr(self, 'tree_captures') and self.tree_captures:
            self.tree_captures.setHeaderLabels(self._get_tree_headers())
        # event_dictionary (catégories/valeurs du menu déroulant) est construit dans la
        # langue active au moment du chargement de la vidéo — sans ce ré-appel, il reste
        # figé dans l'ancienne langue après un changement de langue en cours de session.
        # Garde nécessaire : set_language() est aussi appelé depuis __init__ avant que
        # l'UI (combo_type_event etc.) ne soit construite.
        if hasattr(self, 'combo_type_event'):
            self.charger_evenements_du_json()
        self._retranslate_ui()

    def _retranslate_ui(self):
        """Met à jour tous les libellés de l'interface selon la langue active."""
        if hasattr(self, 'lbl_title_event'):
            self.lbl_title_event.setText(self.translate("Sélection d'événement", "Event Selection"))
        if hasattr(self, 'lbl_type_event'):
            self.lbl_type_event.setText(self.translate("Type d'événement", "Event Type"))
        if hasattr(self, 'lbl_valeur_event'):
            self.lbl_valeur_event.setText(self.translate("Caractéristiques", "Characteristics"))
        if hasattr(self, 'lbl_commentaire_input'):
            self.lbl_commentaire_input.setText(self.translate("Commentaires vidéo", "Video comments"))
        if hasattr(self, '_evt_comment_edit'):
            self._evt_comment_edit.setPlaceholderText(
                self.translate("Observations sur la vidéo…", "Video observations…"))
        if hasattr(self, 'btn_finir') and self.capture_start_time is None:
            self.btn_finir.setText(self.translate("⏹ FIN D'ÉVÉNEMENT", "⏹ END EVENT"))
        self._rebuild_event_buttons()
        if hasattr(self, 'export_button'):
            self.export_button.setText(self.translate("EXPORTER VERS  ", "EXPORT TO  "))
        if hasattr(self, '_viame_labels'):
            for w, fr, en in self._viame_labels:
                w.setText(fr if self.current_language == 'fr' else en)
        if hasattr(self, '_lbl_batch_export'):
            self._lbl_batch_export.setText(
                self.translate("Export campagne", "Campaign export"))
        if hasattr(self, '_btn_batch_cancel'):
            self._btn_batch_cancel.setText(self.translate("Annuler", "Cancel"))

    def load_campaign_videos(self, model: QtGui.QStandardItemModel):
        """Remplace le modèle vidéo partagé après ouverture d'une nouvelle campagne."""
        self.video_model = model
        self.proxy_model.setSourceModel(self.video_model)
        self.proxy_model.sort(0, QtCore.Qt.SortOrder.AscendingOrder)

    def select_video_by_name(self, video_name: str):
        """Sélectionne une vidéo dans l'arbre depuis son nom (appel depuis la carte)."""
        if not self.tree_view_events or not self.video_model:
            return
        for row in range(self.video_model.rowCount()):
            item = self.video_model.item(row, 0)
            if item and item.text() == video_name:
                source_index = self.video_model.indexFromItem(item)
                proxy_index = self.proxy_model.mapFromSource(source_index)
                if not proxy_index.isValid():
                    return
                self.tree_view_events.selectionModel().setCurrentIndex(
                    proxy_index,
                    QtCore.QItemSelectionModel.SelectionFlag.ClearAndSelect |
                    QtCore.QItemSelectionModel.SelectionFlag.Rows
                )
                self.tree_view_events.scrollTo(proxy_index)
                if self.page.isVisible():
                    self.on_video_selected(proxy_index)
                break

    # --- Tree layout ---

    def _initialize_list_event_layout(self):
        """Crée ou recrée le QTreeWidget d'événements dans list_event_container."""
        if not self.list_event_container:
            return
        if self.list_event_container.layout() is not None:
            main_layout = self.list_event_container.layout()
            while main_layout.count():
                child = main_layout.takeAt(0)
                if child.widget():
                    child.widget().deleteLater()
        else:
            main_layout = QtWidgets.QHBoxLayout(self.list_event_container)
            main_layout.setContentsMargins(5, 5, 5, 5)
            main_layout.setSpacing(0)

        self.tree_captures = QtWidgets.QTreeWidget()
        self.tree_captures.setColumnCount(5)
        self.tree_captures.setHeaderLabels(self._get_tree_headers())
        self.tree_captures.setColumnWidth(0, 95)
        self.tree_captures.setColumnWidth(1, 60)
        self.tree_captures.setColumnWidth(3, 120)
        header = self.tree_captures.header()
        header.hideSection(2)
        for col in (0, 1, 3):
            header.setSectionResizeMode(col, QtWidgets.QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(4, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.tree_captures.setAlternatingRowColors(True)
        self.tree_captures.setRootIsDecorated(False)
        self.tree_captures.setUniformRowHeights(True)
        self.tree_captures.setStyleSheet("""
            QTreeWidget {
                background-color: #14202c;
                alternate-background-color: #182838;
                color: #d4e8f5;
                border: 1px solid #2a4057;
                border-radius: 6px;
                font-size: 12px;
                outline: none;
            }
            QTreeWidget::item {
                height: 24px;
                border-bottom: 1px solid #1e3448;
            }
            QTreeWidget::item:hover {
                background-color: #1e3448;
            }
            QTreeWidget::item:selected {
                background-color: #2778a2;
                color: white;
            }
            QHeaderView::section {
                background-color: #1a2e3a;
                color: #7ec8e3;
                font-weight: bold;
                font-size: 11px;
                padding: 7px 4px;
                border: none;
                border-bottom: 2px solid #2778a2;
            }
            QHeaderView::section:first { border-top-left-radius: 5px; }
            QHeaderView::section:last { border-top-right-radius: 5px; }
        """)
        self.tree_captures.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree_captures.customContextMenuRequested.connect(
            lambda pos: self.open_context_menu(pos, self.tree_captures)
        )
        self.tree_captures.itemSelectionChanged.connect(self.on_tree_event_selected)

        self._del_key_filter = _DeleteKeyFilter(self._delete_selected_tree_event, self.tree_captures)
        self.tree_captures.installEventFilter(self._del_key_filter)

        # Ctrl+Z : annule la dernière pose d'événement
        _undo_sc = QtGui.QKeySequence(QtCore.Qt.Key.Key_Z | QtCore.Qt.KeyboardModifier.ControlModifier)
        self._undo_shortcut = QtGui.QShortcut(_undo_sc, self.page)
        self._undo_shortcut.setContext(QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._undo_shortcut.activated.connect(self._undo_last_event)

        self._event_type_delegate = _EventTypeDelegate(lambda: list(self.event_dictionary.keys()))
        self.tree_captures.setItemDelegateForColumn(3, self._event_type_delegate)

        main_layout.addWidget(self.tree_captures)

    # --- Two-way tree/timeline sync ---

    def on_tree_event_selected(self):
        """Propage la sélection de l'arbre vers la timeline (synchronisation bidirectionnelle)."""
        if not hasattr(self, 'event_player') or self.event_player is None:
            return
        if self.event_player.timeline is None:
            return
        self.event_player.timeline.blockSignals(True)
        try:
            selected_items = self.tree_captures.selectedItems()
            if not selected_items:
                self.event_player.timeline.set_selected_event(None)
                return
            item = selected_items[0]
            target_value = item.text(3)
            found_event = None
            for evt in self.event_player.timeline.events:
                if evt.get("title", "").replace("Pic: ", "") == target_value:
                    found_event = evt
                    break
            self.event_player.timeline.set_selected_event(found_event)
            if found_event is not None:
                self.event_player.player.setPosition(int(found_event.get("start", 0)))
        finally:
            self.event_player.timeline.blockSignals(False)

    def _seek_to_event(self, event_dict):
        """Double-clic sur un événement : positionne le lecteur au début de l'événement."""
        if event_dict is not None and hasattr(self, 'event_player') and self.event_player is not None:
            pts = int(event_dict.get("start", 0))
            self.event_player.player.setPosition(self.event_player._pts_to_qt(pts))
            if self.event_player.is_stereo:
                self.event_player.player_R.setPosition(self.event_player._pts_to_qt_R(pts))

    def on_timeline_event_selected(self, event_dict):
        """Positionne le lecteur à l'événement cliqué et propage la sélection vers l'arbre."""
        if event_dict is not None and hasattr(self, 'event_player') and self.event_player is not None:
            pts = int(event_dict.get("start", 0))
            self.event_player.player.setPosition(self.event_player._pts_to_qt(pts))
            if self.event_player.is_stereo:
                self.event_player.player_R.setPosition(self.event_player._pts_to_qt_R(pts))

        if not hasattr(self, 'tree_captures') or self.tree_captures is None:
            return
        self.tree_captures.blockSignals(True)
        try:
            if event_dict is None:
                self.tree_captures.clearSelection()
                return
            target_value = event_dict.get("title", "").replace("Pic: ", "")
            for i in range(self.tree_captures.topLevelItemCount()):
                item = self.tree_captures.topLevelItem(i)
                if item and item.text(3) == target_value:
                    self.tree_captures.clearSelection()
                    item.setSelected(True)
                    self.tree_captures.scrollToItem(item, QtWidgets.QAbstractItemView.ScrollHint.EnsureVisible)
                    break
            else:
                self.tree_captures.clearSelection()
        finally:
            self.tree_captures.blockSignals(False)

    # --- JSON key helpers ---

    def _get_json_key_from_label(self, display_label: str) -> str:
        """Convertit un label affiché (ex. 'Deployment') en clé JSON (ex. 'events_deployment')."""
        if not display_label:
            return "events_custom"
        if hasattr(self, 'event_key_by_label') and display_label in self.event_key_by_label:
            return self.event_key_by_label[display_label]
        lower = display_label.lower()
        if "deployment" in lower or "déploiement" in lower:
            return "events_motor"
        if "animal" in lower or "faune" in lower:
            return "events_animal"
        if "image" in lower:
            return "events_interesting_images"
        return "events_custom"

    def _get_label_from_json_key(self, json_key: str) -> str:
        """Convertit une clé JSON en label localisé selon la langue active."""
        if hasattr(self, 'event_category_labels') and json_key in self.event_category_labels:
            return self.event_category_labels[json_key]
        if self.current_language == 'en':
            mapping = {
                "events_motor": "Deployment",
                "events_animal": "Fauna / Animal",
                "events_interesting_images": "Interesting Image"
            }
        else:
            mapping = {
                "events_motor": "Déploiement",
                "events_animal": "Faune / Animal",
                "events_interesting_images": "Image Intéressante"
            }
        return mapping.get(json_key, json_key)

    def _generate_event_uid(self) -> str:
        """Génère un identifiant unique pour un événement."""
        return str(uuid.uuid4())

    def _ensure_event_uid(self, event_dict: dict) -> str:
        """Garantit qu'event_dict possède un _event_uid, en en créant un si absent."""
        if not event_dict.get("_event_uid"):
            event_dict["_event_uid"] = self._generate_event_uid()
        return event_dict["_event_uid"]

    @staticmethod
    def _load_template_authorized_values() -> dict:
        """Charge les authorized_values depuis infoStationTemplate.json (source de vérité)."""
        tpl_path = os.path.join(os.path.dirname(__file__), '..', 'infoStationTemplate.json')
        try:
            with open(tpl_path, 'r', encoding='utf-8') as f:
                tpl = json.load(f)
            result = {}
            for key, val in tpl.get("video_observation", {}).items():
                if key.startswith("events_") and isinstance(val, list) and val:
                    first = val[0]
                    result[key] = {
                        "fr": first.get("authorized_values_fr") or [],
                        "en": first.get("authorized_values_en") or [],
                    }
            return result
        except Exception:
            return {}

    def _build_event_categories_from_template(self):
        """Peuple event_dictionary depuis infoStationTemplate.json sans vidéo chargée."""
        tpl_path = os.path.join(os.path.dirname(__file__), '..', 'infoStationTemplate.json')
        try:
            with open(tpl_path, 'r', encoding='utf-8') as f:
                tpl = json.load(f)
        except Exception:
            return
        self._build_event_categories_from_json(tpl)

    def _build_event_categories_from_json(self, data: dict):
        """Peuple event_dictionary et les tables de correspondance label↔clé depuis le JSON vidéo."""
        self.event_category_labels = {}
        self.event_key_by_label = {}
        self.event_dictionary.clear()
        if not isinstance(data, dict):
            return
        video_obs = data.get("video_observation", {})
        if not isinstance(video_obs, dict):
            return
        # Source de vérité pour les valeurs autorisées : le template (pas le _temp.json)
        tpl_values = self._load_template_authorized_values()
        for json_key_raw, value in video_obs.items():
            if not isinstance(json_key_raw, str) or not json_key_raw.startswith("events_"):
                continue
            # Rétro-compat : events_deployment → events_motor
            json_key = "events_motor" if json_key_raw == "events_deployment" else json_key_raw
            if not isinstance(value, list) or not value:
                continue
            first_object = value[0]
            if not isinstance(first_object, dict):
                continue
            _RENAME = {"tableau blanc": "ardoise", "whiteboard": "slate"}
            _ARDOISE_VALS = {"ardoise", "slate"}
            # Priorité : template → sinon fallback sur le _temp.json
            tpl_entry = tpl_values.get(json_key, {})
            if self.current_language == 'en':
                authorized_values = (tpl_entry.get("en")
                                     or first_object.get("authorized_values_en")
                                     or first_object.get("authorized_values_fr") or [])
            else:
                authorized_values = (tpl_entry.get("fr")
                                     or first_object.get("authorized_values_fr")
                                     or first_object.get("authorized_values_en") or [])
            # events_motor n'a pas de authorized_values dans le template : valeurs fixes
            if json_key == "events_motor" and not authorized_values:
                if self.current_language == 'en':
                    authorized_values = ["landing", "takeoff", "analysis_start", "analysis_end",
                                          "motor rotation"]
                else:
                    authorized_values = ["atterrissage", "décollage", "debut_analyse", "fin_analyse",
                                          "rotation moteur"]
            if not isinstance(authorized_values, list):
                continue
            label = self._get_label_from_json_key(json_key)
            self.event_category_labels[json_key] = label
            self.event_key_by_label[label] = json_key
            renamed = []
            for v in authorized_values:
                if v is None:
                    continue
                final = _RENAME.get(str(v).lower(), str(v))
                if final.lower() not in _ARDOISE_VALS:
                    renamed.append(final)
            self.event_dictionary[label] = renamed

    def _capture_timecode_field(self, field_key: str, btn: QtWidgets.QPushButton):
        """Capture le timecode courant et l'écrit dans video_observation.<field_key> du _temp.json."""
        if not self.current_json_path or not os.path.isfile(self.current_json_path):
            return
        if not hasattr(self, 'event_player') or not self.event_player:
            return
        # Vérifier unicité : demander confirmation si déjà posé
        if hasattr(self.event_player, 'timeline'):
            already = any(e.get("_json_key") == field_key for e in self.event_player.timeline.events)
            if already:
                _tc_labels = {
                    "timecode_landing": self.translate("Atterrissage",       "Landing"),
                    "timecode_takeoff": self.translate("Décollage",          "Takeoff"),
                    "timecode_debut":   self.translate("Début annotation",   "Annotation start"),
                    "timecode_end":     self.translate("Fin annotation",     "Annotation end"),
                }
                field_label = _tc_labels.get(field_key, field_key)
                reply = QtWidgets.QMessageBox.question(
                    self.page,
                    self.translate("Écraser ?", "Overwrite?"),
                    self.translate(
                        f"Un {field_label} est déjà enregistré. Voulez-vous le remplacer ?",
                        f"A {field_label} is already set. Replace it?"
                    ),
                    QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                )
                if reply != QtWidgets.QMessageBox.StandardButton.Yes:
                    return
        pos_ms = self.event_player.timeline.get_current_position() if hasattr(self.event_player, 'timeline') else 0
        h = int(pos_ms // 3600000)
        m = int((pos_ms % 3600000) // 60000)
        s = int((pos_ms % 60000) // 1000)
        timecode = f"{h:02d}:{m:02d}:{s:02d}"
        try:
            with open(self.current_json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            obs = data.setdefault("video_observation", {})
            obs.setdefault(field_key, {})["value"] = timecode
            print(f"[TEMP_JSON] {os.path.basename(self.current_json_path)} ← video_observation.{field_key} = {timecode!r}")
            with open(self.current_json_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=4, ensure_ascii=False)
            # Ajout / mise à jour du marqueur sur la timeline
            _tc_labels = {
                "timecode_landing": self.translate("Atterrissage",       "Landing"),
                "timecode_takeoff": self.translate("Décollage",          "Takeoff"),
                "timecode_debut":   self.translate("Début annotation",   "Annotation start"),
                "timecode_end":     self.translate("Fin annotation",     "Annotation end"),
            }
            label = _tc_labels.get(field_key, field_key)
            if hasattr(self, 'event_player') and getattr(self.event_player, 'timeline', None):
                tl = self.event_player.timeline
                # Remplace l'ancien marqueur du même champ (unicité)
                tl.events = [e for e in tl.events if e.get("_json_key") != field_key]
                tl.events.append({
                    "start": pos_ms, "end": pos_ms,
                    "title": label,
                    "type": "timecode_marker",
                    "zone": 0,
                    "_json_key": field_key,
                })
                tl.update()
            # Arbre : supprimer ancienne ligne puis ajouter la nouvelle
            if hasattr(self, 'tree_captures') and self.tree_captures:
                for i in range(self.tree_captures.topLevelItemCount() - 1, -1, -1):
                    it = self.tree_captures.topLevelItem(i)
                    if it.text(3) == label:
                        self.tree_captures.takeTopLevelItem(i)
                txt_tc = self.event_player.timeline._format_ms(pos_ms) if hasattr(self.event_player, 'timeline') else timecode
                tree_item = QtWidgets.QTreeWidgetItem([txt_tc, "-", "Déploiement", label, ""])
                tree_item.setFlags(tree_item.flags() | QtCore.Qt.ItemFlag.ItemIsEditable)
                tree_item.setForeground(0, QtGui.QBrush(QtGui.QColor("#2778A2")))
                tree_item.setForeground(3, QtGui.QBrush(QtGui.QColor("#2778A2")))
                self._insert_tree_item_sorted(tree_item)
            # Flash visuel de confirmation
            s_dep = self._ZONE_STYLES[0]
            self._apply_evt_btn_style(btn, s_dep, "selected")
            QtCore.QTimer.singleShot(600, lambda: self._apply_evt_btn_style(btn, s_dep, "normal"))
            if self._on_events_changed:
                self._on_events_changed()
        except Exception as e:
            print(f"[EVENTS] Erreur capture {field_key} : {e}")

    def _write_timecode_at_ms(self, field_key: str, pos_ms: int, btn=None):
        """Écrit un timecode à une position ms donnée (sans demander confirmation).

        Utilisé par la détection automatique télémétrie.
        """
        if not self.current_json_path or not os.path.isfile(self.current_json_path):
            return
        h = int(pos_ms // 3600000)
        m = int((pos_ms % 3600000) // 60000)
        s = int((pos_ms % 60000) // 1000)
        timecode = f"{h:02d}:{m:02d}:{s:02d}"
        try:
            with open(self.current_json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            obs = data.setdefault("video_observation", {})
            obs.setdefault(field_key, {})["value"] = timecode
            print(f"[TEMP_JSON] {os.path.basename(self.current_json_path)} ← video_observation.{field_key} = {timecode!r}")
            with open(self.current_json_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=4, ensure_ascii=False)
            _tc_labels = {
                "timecode_landing": self.translate("Atterrissage",       "Landing"),
                "timecode_takeoff": self.translate("Décollage",          "Takeoff"),
                "timecode_debut":   self.translate("Début annotation",   "Annotation start"),
                "timecode_end":     self.translate("Fin annotation",     "Annotation end"),
            }
            label = _tc_labels.get(field_key, field_key)
            if hasattr(self, 'event_player') and getattr(self.event_player, 'timeline', None):
                tl = self.event_player.timeline
                tl.events = [e for e in tl.events if e.get("_json_key") != field_key]
                tl.events.append({
                    "start": pos_ms, "end": pos_ms,
                    "title": label,
                    "type": "timecode_marker",
                    "zone": 0,
                    "_json_key": field_key,
                })
                tl.update()
            if hasattr(self, 'tree_captures') and self.tree_captures:
                for i in range(self.tree_captures.topLevelItemCount() - 1, -1, -1):
                    it = self.tree_captures.topLevelItem(i)
                    if it.text(3) == label:
                        self.tree_captures.takeTopLevelItem(i)
                txt_tc = self.event_player.timeline._format_ms(pos_ms) if hasattr(self.event_player, 'timeline') else timecode
                tree_item = QtWidgets.QTreeWidgetItem([txt_tc, "-", "Déploiement", label, ""])
                tree_item.setFlags(tree_item.flags() | QtCore.Qt.ItemFlag.ItemIsEditable)
                tree_item.setForeground(0, QtGui.QBrush(QtGui.QColor("#2778A2")))
                tree_item.setForeground(3, QtGui.QBrush(QtGui.QColor("#2778A2")))
                self._insert_tree_item_sorted(tree_item)
            if btn:
                s_dep = self._ZONE_STYLES[0]
                self._apply_evt_btn_style(btn, s_dep, "selected")
                QtCore.QTimer.singleShot(600, lambda: self._apply_evt_btn_style(btn, s_dep, "normal"))
            if self._on_events_changed:
                self._on_events_changed()
        except Exception as e:
            print(f"[EVENTS] Erreur écriture {field_key} @ {timecode}: {e}")

    def _on_timeline_event_moved(self, evt: dict):
        """Appelé quand l'utilisateur déplace un marqueur sur la timeline → persiste dans le JSON."""
        if evt.get("type") == "timecode_marker":
            field_key = evt.get("_json_key")
            if not field_key:
                return
            self._write_timecode_at_ms(field_key, evt["start"])
        elif evt.get("type") == "rotation_manual" or evt.get("type", "").startswith("rotation_"):
            # Ctrl+drag sur un événement moteur : delete+insert via le chemin drag standard
            # (_pre_drag_start a été posé par timeline_widget avant le drag)
            display_type = self._get_label_from_json_key(evt.get("_json_key", "events_motor"))
            self.save_event_to_json(evt, display_type)
            # Mettre à jour uniquement l'arbre (sans re-sauvegarder)
            tl = self.event_player.timeline
            for i in range(self.tree_captures.topLevelItemCount()):
                item = self.tree_captures.topLevelItem(i)
                uid = getattr(item, '_event_uid', None) or (evt.get("_event_uid"))
                if item.text(3) == evt.get("title", "").replace("Pic: ", "") and uid == evt.get("_event_uid"):
                    item.setText(0, tl._format_ms(evt["start"]))
                    item.setText(1, "-")
                    break

    def _show_landing_context_menu(self, btn: QtWidgets.QPushButton, pos):
        """Menu contextuel (clic droit) sur Atterrissage ou Décollage."""
        menu = QtWidgets.QMenu(btn)
        act_this = menu.addAction(
            self.translate("Détecter pour cette vidéo", "Detect for this video"))
        act_all = menu.addAction(
            self.translate("Détecter pour toutes les vidéos", "Detect for all videos"))
        chosen = menu.exec(btn.mapToGlobal(pos))
        if chosen == act_this:
            self._detect_landing_takeoff_from_telemetry()
        elif chosen == act_all:
            self._batch_detect_landing_takeoff()

    def _show_motor_rotation_context_menu(self, pos):
        """Menu contextuel (clic droit) sur le bouton Rotation moteur.

        - Des rotations présentes → "Supprimer les rotations moteur"
        - Rotations supprimées manuellement → "Rétablir les rotations moteur"
        """
        btn = getattr(self, '_btn_rotation_moteur', None)
        if btn is None:
            return

        tl = getattr(getattr(self, 'event_player', None), 'timeline', None)
        has_motor = tl is not None and any(
            e.get("type") == "rotation_manual" or e.get("type", "").startswith("rotation_")
            for e in tl.events
        )
        was_deleted = bool(getattr(self, 'current_video_path', None)
                          and self.current_video_path in self._motor_deleted_paths)

        # Vérifier si ATT + DÉC sont posés pour activer la détection auto
        has_bounds = self._get_landing_takeoff_bounds_ms() is not None

        menu = QtWidgets.QMenu(btn)
        action_del = action_restore = action_auto = None

        action_auto = menu.addAction(
            self.translate("Détecter automatiquement (entre ATT/DÉC)",
                           "Auto-detect (between LND/TKF)"))
        action_auto.setEnabled(bool(self.current_video_path and has_bounds))

        action_auto_all = menu.addAction(
            self.translate("Détecter toutes les vidéos (avec ATT/DÉC posés)",
                           "Auto-detect all videos (with LND/TKF set)"))
        action_auto_all.setEnabled(bool(self._working_dir and self.video_model))
        menu.addSeparator()

        if has_motor:
            action_del = menu.addAction(
                self.translate("Supprimer les rotations moteur", "Delete motor rotations"))
        elif was_deleted:
            action_restore = menu.addAction(
                self.translate("Rétablir les rotations moteur", "Restore motor rotations"))

        chosen = menu.exec(btn.mapToGlobal(pos))
        if chosen is None:
            return
        if chosen is action_auto:
            self._auto_detect_motor_rotations()
        elif chosen is action_auto_all:
            self._auto_detect_motor_rotations_all()
        elif chosen is action_del:
            self._delete_all_motor_rotations()
        elif chosen is action_restore:
            self._restore_motor_rotations()

    def _delete_all_motor_rotations(self):
        """Supprime toutes les rotations moteur : JSON _temp, timeline et arbre des captures."""
        if not self.current_json_path or not os.path.isfile(self.current_json_path):
            return

        # ── 1. JSON : vider events_motor ────────────────────────────────────
        try:
            with open(self.current_json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            obs = data.setdefault("video_observation", {})
            obs["events_motor"] = []
            with open(self.current_json_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=4, ensure_ascii=False)
            print(f"[EVENTS] events_motor vidé : {os.path.basename(self.current_json_path)}")
        except Exception as e:
            print(f"[EVENTS] Erreur suppression rotations moteur JSON : {e}")
            return

        # ── 2. Timeline : retirer tous les events moteur ─────────────────────
        if hasattr(self, 'event_player') and getattr(self.event_player, 'timeline', None):
            tl = self.event_player.timeline
            tl.events = [
                e for e in tl.events
                if not (e.get("type", "") == "rotation_manual"
                        or e.get("type", "").startswith("rotation_"))
            ]
            tl.set_selected_event(None)
            tl.update()

        # ── 3. Arbre des captures : retirer les lignes Rotation moteur ───────
        if hasattr(self, 'tree_captures') and self.tree_captures:
            for i in range(self.tree_captures.topLevelItemCount() - 1, -1, -1):
                it = self.tree_captures.topLevelItem(i)
                lbl = it.text(3).strip().lower()
                if lbl.startswith("rotation moteur") or lbl.startswith("motor rotation"):
                    self.tree_captures.takeTopLevelItem(i)

        # Mémoriser la suppression pour proposer "Rétablir" au prochain clic droit
        if self.current_video_path:
            self._motor_deleted_paths.add(self.current_video_path)

        if self._on_events_changed:
            self._on_events_changed()
        self._refresh_sector_view_if_active()

    def _restore_motor_rotations(self):
        """Recalcule les rotations moteur depuis le CSV et les réinjecte dans JSON + timeline + arbre."""
        if not self.current_video_path or not self.current_json_path:
            return
        if not os.path.isfile(self.current_json_path):
            return

        from services.motor_service import persist_motor_events_from_csv

        fps = self._get_video_fps() or 25.0
        persist_motor_events_from_csv(self.current_video_path, self.current_json_path,
                                      fps=fps, force=True)
        self._motor_deleted_paths.discard(self.current_video_path)

        # Recharger events_motor depuis le JSON mis à jour
        try:
            with open(self.current_json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception as e:
            print(f"[EVENTS] Erreur lecture JSON après restore : {e}")
            return

        video_obs = data.get("video_observation", {})
        raw = video_obs.get("events_motor")
        if not isinstance(raw, list) or not raw:
            return

        # Format plat (nouveau) ou format ancien events_deployment ?
        first = raw[0] if raw else {}
        if isinstance(first, dict) and "values" in first:
            values_list = [
                {"frame_number": v.get("frame_number_start", 0),
                 "description_fr": v.get("value", ""),
                 "event_id": v.get("event_id"),
                 "comment": v.get("comment", "")}
                for v in first.get("values", []) if isinstance(v, dict)
            ]
        else:
            values_list = [v for v in raw if isinstance(v, dict) and "frame_number" in v]

        if not values_list:
            return

        tl = getattr(getattr(self, 'event_player', None), 'timeline', None)
        if tl is None:
            return

        category_name = self._get_label_from_json_key("events_motor")

        for val in values_list:
            if "start_ms" in val:
                start_ms = int(val["start_ms"])
            else:
                tc = val.get("time_code", "")
                try:
                    tc_clean = tc.split(".")[0]
                    parts = tc_clean.split(":")
                    start_ms = (int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])) * 1000
                except Exception:
                    fn = val.get("frame_number", 0)
                    start_ms = int(((fn - 1) / fps) * 1000) if fn and fps else 0

            value = val.get("description_fr") or val.get("value", "rotation")
            json_comment = val.get("comment", "")
            timeline_title = f"Pic: {value}"
            zone_index = self._zone_index_for_event_type("events_motor")

            event_dict = {
                "start": start_ms, "end": start_ms,
                "title": timeline_title,
                "type": "rotation_manual",
                "zone": zone_index,
                "comment": json_comment,
                "_json_key": "events_motor",
            }
            if "event_id" in val and val["event_id"]:
                event_dict["_event_uid"] = val["event_id"]
            tl.events.append(event_dict)

            if hasattr(self, 'tree_captures') and self.tree_captures:
                txt_start = tl._format_ms(start_ms)
                _ti = QtWidgets.QTreeWidgetItem(
                    [txt_start, "-", category_name, value, json_comment])
                _ti.setFlags(_ti.flags() | QtCore.Qt.ItemFlag.ItemIsEditable)
                _ti.setForeground(0, QtGui.QBrush(QtGui.QColor("#2778A2")))
                _ti.setForeground(3, QtGui.QBrush(QtGui.QColor("#2778A2")))
                self._insert_tree_item_sorted(_ti)

        tl.update()
        if self._on_events_changed:
            self._on_events_changed()

    # ── Détection automatique des rotations moteur ─────────────────────────

    def _get_landing_takeoff_bounds_ms(self):
        """Retourne (landing_ms, takeoff_ms) depuis le JSON courant, ou None si incomplet."""
        if not self.current_json_path or not os.path.isfile(self.current_json_path):
            return None
        try:
            with open(self.current_json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception:
            return None
        obs = data.get("video_observation", {})
        landing_val = (obs.get("timecode_landing") or {}).get("value", "")
        takeoff_val = (obs.get("timecode_takeoff") or {}).get("value", "")
        if not landing_val or not takeoff_val:
            return None
        landing_ms = _timecode_to_ms(landing_val)
        takeoff_ms = _timecode_to_ms(takeoff_val)
        if landing_ms <= 0 and takeoff_ms <= 0:
            return None
        return (landing_ms, takeoff_ms)

    def _auto_detect_motor_rotations(self):
        """Lance la détection automatique des rotations entre ATT et DÉC."""
        if not self.current_video_path or not os.path.isfile(self.current_video_path):
            QtWidgets.QMessageBox.warning(
                self.page,
                self.translate("Vidéo introuvable", "Video not found"),
                self.translate("Aucune vidéo chargée.", "No video loaded."),
            )
            return

        bounds = self._get_landing_takeoff_bounds_ms()
        if bounds is None:
            QtWidgets.QMessageBox.warning(
                self.page,
                self.translate("Bornes manquantes", "Missing bounds"),
                self.translate(
                    "Atterrissage et Décollage doivent être posés avant la détection automatique.",
                    "Landing and Takeoff must be set before auto-detection.",
                ),
            )
            return

        landing_ms, takeoff_ms = bounds

        # Vérifier qu'aucune détection n'est déjà en cours
        existing = getattr(self, '_motor_detection_worker', None)
        if existing is not None and existing.isRunning():
            return

        worker = MotorRotationDetectionWorker(
            video_path=self.current_video_path,
            ignore_before_ms=landing_ms,
            ignore_after_ms=takeoff_ms,
        )
        worker.progress.connect(self._on_motor_detection_progress)
        worker.rotations_detected.connect(self._on_auto_motor_rotations_detected)
        worker.error.connect(self._on_motor_detection_error)
        worker.finished.connect(self._on_motor_detection_finished)
        self._motor_detection_worker = worker

        # Connecter l'abort à la fermeture de l'application (une seule fois)
        if not getattr(self, '_motor_detection_quit_connected', False):
            app = QtWidgets.QApplication.instance()
            if app:
                app.aboutToQuit.connect(self._abort_motor_detection_worker)
            self._motor_detection_quit_connected = True

        # Afficher une barre de progression simple
        self._motor_detection_progress_dlg = QtWidgets.QProgressDialog(
            self.translate("Détection des rotations moteur…", "Detecting motor rotations…"),
            self.translate("Annuler", "Cancel"),
            0, 100, self.page,
        )
        self._motor_detection_progress_dlg.setWindowTitle(
            self.translate("Détection automatique", "Auto detection"))
        self._motor_detection_progress_dlg.setWindowModality(
            QtCore.Qt.WindowModality.WindowModal)
        self._motor_detection_progress_dlg.setMinimumDuration(0)
        self._motor_detection_progress_dlg.setAutoClose(False)
        self._motor_detection_progress_dlg.setAutoReset(False)
        self._motor_detection_progress_dlg.canceled.connect(worker.abort)
        self._motor_detection_progress_dlg.show()

        worker.start()

    def _on_motor_detection_progress(self, pct: int, msg: str):
        dlg = getattr(self, '_motor_detection_progress_dlg', None)
        if dlg:
            dlg.setValue(pct)
            dlg.setLabelText(msg)
            QtWidgets.QApplication.processEvents()

    def _on_motor_detection_error(self, err: str):
        dlg = getattr(self, '_motor_detection_progress_dlg', None)
        if dlg:
            dlg.close()
        QtWidgets.QMessageBox.critical(
            self.page,
            self.translate("Erreur détection", "Detection error"),
            err,
        )

    def _abort_motor_detection_worker(self):
        """Arrête proprement le worker de détection s'il tourne encore (changement vidéo / fermeture app)."""
        worker = getattr(self, '_motor_detection_worker', None)
        if worker is None:
            return
        if worker.isRunning():
            worker.abort()
        # wait() sans condition : garantit que le thread OS est totalement fini
        # avant que Python relâche la référence, même si isRunning() est déjà False.
        try:
            worker.wait(5000)  # max 5 s ; retourne immédiatement si déjà terminé
        except RuntimeError:
            pass
        # Fermer le dialog de progression si présent
        dlg = getattr(self, '_motor_detection_progress_dlg', None)
        if dlg:
            try:
                dlg.close()
            except RuntimeError:
                pass
        self._motor_detection_progress_dlg = None
        self._motor_detection_worker = None

    def _on_motor_detection_finished(self):
        dlg = getattr(self, '_motor_detection_progress_dlg', None)
        if dlg:
            try:
                dlg.close()
            except RuntimeError:
                pass
        self._motor_detection_progress_dlg = None

        worker = getattr(self, '_motor_detection_worker', None)
        if worker is not None:
            worker.wait()          # retourne quasi-instantanément ici
            self._motor_detection_worker = None

    # ── Détection batch (toutes les vidéos) ────────────────────────────────

    def _get_landing_takeoff_bounds_from_json(self, json_path: str):
        """Lit (landing_ms, takeoff_ms) depuis un JSON quelconque, ou None si incomplet."""
        try:
            with open(json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception:
            return None
        obs = data.get("video_observation", {})
        landing_val = (obs.get("timecode_landing") or {}).get("value", "")
        takeoff_val = (obs.get("timecode_takeoff") or {}).get("value", "")
        if not landing_val or not takeoff_val:
            return None
        landing_ms = _timecode_to_ms(landing_val)
        takeoff_ms = _timecode_to_ms(takeoff_val)
        if landing_ms <= 0 and takeoff_ms <= 0:
            return None
        return (landing_ms, takeoff_ms)

    def _auto_detect_motor_rotations_all(self):
        """Lance la détection automatique des rotations sur toutes les vidéos ayant ATT+DÉC posés."""
        if not self._working_dir or not self.video_model:
            return

        # Arrêter toute détection en cours
        self._abort_motor_detection_worker()
        existing_batch = getattr(self, '_motor_batch_worker', None)
        if existing_batch is not None and existing_batch.isRunning():
            return

        # Collecter les vidéos avec ATT+DÉC
        tasks = []
        for row in range(self.video_model.rowCount()):
            item = self.video_model.item(row, 0)
            if not item:
                continue
            video_path = item.data(QtCore.Qt.ItemDataRole.UserRole)
            if not video_path or not os.path.isfile(str(video_path)):
                continue
            json_path = resolve_video_json_path(self._working_dir, str(video_path))
            if not json_path or not os.path.isfile(json_path):
                continue
            bounds = self._get_landing_takeoff_bounds_from_json(json_path)
            if bounds is None:
                continue
            tasks.append((str(video_path), json_path, bounds[0], bounds[1]))

        if not tasks:
            QtWidgets.QMessageBox.information(
                self.page,
                self.translate("Aucune vidéo éligible", "No eligible video"),
                self.translate(
                    "Aucune vidéo ne possède à la fois un Atterrissage et un Décollage posés.",
                    "No video has both Landing and Takeoff set.",
                ),
            )
            return

        # ── Dialog à 2 barres ────────────────────────────────────────────
        dlg = QtWidgets.QDialog(self.page)
        dlg.setWindowTitle(self.translate(
            "Détection automatique — toutes les vidéos",
            "Auto-detection — all videos"))
        dlg.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
        dlg.setMinimumWidth(460)
        dlg.setStyleSheet("background-color: #0d1825; color: #c8dce8;")
        dlg_layout = QtWidgets.QVBoxLayout(dlg)
        dlg_layout.setSpacing(8)
        dlg_layout.setContentsMargins(16, 16, 16, 16)

        lbl_video = QtWidgets.QLabel(
            self.translate("Initialisation…", "Initializing…"))
        lbl_video.setStyleSheet("color: #a0c8e8; font-size: 12px;")
        dlg_layout.addWidget(lbl_video)

        bar_video = QtWidgets.QProgressBar()
        bar_video.setRange(0, 100)
        bar_video.setValue(0)
        bar_video.setTextVisible(True)
        bar_video.setStyleSheet(
            "QProgressBar{background:#0f1e2e;border:1px solid #2778A2;border-radius:4px;height:18px;}"
            "QProgressBar::chunk{background:#2778A2;border-radius:3px;}")
        dlg_layout.addWidget(bar_video)

        dlg_layout.addSpacing(6)

        lbl_total = QtWidgets.QLabel(
            self.translate(f"Total : 0 / {len(tasks)}", f"Total: 0 / {len(tasks)}"))
        lbl_total.setStyleSheet("color: #a0c8e8; font-size: 12px;")
        dlg_layout.addWidget(lbl_total)

        bar_total = QtWidgets.QProgressBar()
        bar_total.setRange(0, len(tasks))
        bar_total.setValue(0)
        bar_total.setTextVisible(True)
        bar_total.setStyleSheet(
            "QProgressBar{background:#0f1e2e;border:1px solid #2778A2;border-radius:4px;height:18px;}"
            "QProgressBar::chunk{background:#1e7a42;border-radius:3px;}")
        dlg_layout.addWidget(bar_total)

        dlg_layout.addSpacing(8)

        btn_cancel = QtWidgets.QPushButton(self.translate("Annuler", "Cancel"))
        btn_cancel.setStyleSheet(
            "QPushButton{background:#1a2a3a;color:#c8dce8;border:1px solid #2778A2;"
            "border-radius:4px;padding:5px 20px;}"
            "QPushButton:hover{background:#1e3a55;}")
        dlg_layout.addWidget(btn_cancel, alignment=QtCore.Qt.AlignmentFlag.AlignRight)
        dlg.show()

        # ── Worker batch ─────────────────────────────────────────────────
        self._motor_batch_n_done = 0
        self._motor_batch_total  = len(tasks)

        worker = MotorRotationBatchWorker(tasks)
        self._motor_batch_worker = worker
        self._motor_batch_dlg    = dlg

        btn_cancel.clicked.connect(worker.abort)
        btn_cancel.clicked.connect(dlg.close)

        def _on_video_started(name, idx, total):
            lbl_video.setText(
                self.translate(f"Vidéo {idx}/{total} : {name}",
                               f"Video {idx}/{total}: {name}"))
            bar_video.setValue(0)
            QtWidgets.QApplication.processEvents()

        def _on_video_progress(pct, msg):
            bar_video.setValue(pct)
            bar_video.setFormat(f"{pct}%  {msg}")
            QtWidgets.QApplication.processEvents()

        def _on_video_done(video_path, json_path, detections):
            self._motor_batch_n_done += 1
            bar_total.setValue(self._motor_batch_n_done)
            lbl_total.setText(
                self.translate(
                    f"Total : {self._motor_batch_n_done} / {self._motor_batch_total}",
                    f"Total: {self._motor_batch_n_done} / {self._motor_batch_total}"))
            bar_video.setValue(100)
            QtWidgets.QApplication.processEvents()
            self._inject_motor_detections_to_json(video_path, json_path, detections)

        def _on_finished():
            try:
                dlg.close()
            except RuntimeError:
                pass
            w = self._motor_batch_worker
            if w is not None:
                w.wait()
            self._motor_batch_worker = None
            self._motor_batch_dlg    = None
            n = self._motor_batch_n_done
            QtWidgets.QMessageBox.information(
                self.page,
                self.translate("Détection terminée", "Detection complete"),
                self.translate(
                    f"Détection terminée sur {n} vidéo(s).",
                    f"Detection complete on {n} video(s)."),
            )
            if self._on_events_changed:
                self._on_events_changed()

        worker.video_started.connect(_on_video_started)
        worker.video_progress.connect(_on_video_progress)
        worker.video_done.connect(_on_video_done)
        worker.finished.connect(_on_finished)

        if not getattr(self, '_motor_batch_quit_connected', False):
            app = QtWidgets.QApplication.instance()
            if app:
                app.aboutToQuit.connect(self._abort_motor_batch_worker)
            self._motor_batch_quit_connected = True

        worker.start()

    def _abort_motor_batch_worker(self):
        """Arrête proprement le worker batch s'il tourne."""
        worker = getattr(self, '_motor_batch_worker', None)
        if worker is None:
            return
        if worker.isRunning():
            worker.abort()
        try:
            worker.wait(10000)
        except RuntimeError:
            pass
        dlg = getattr(self, '_motor_batch_dlg', None)
        if dlg:
            try:
                dlg.close()
            except RuntimeError:
                pass
        self._motor_batch_dlg    = None
        self._motor_batch_worker = None

    def _inject_motor_detections_to_json(self, video_path: str, json_path: str,
                                          detections: list):
        """Injecte des rotations détectées dans le JSON d'une vidéo quelconque.

        Met aussi à jour la timeline/arbre si c'est la vidéo actuellement chargée.
        """
        import cv2 as _cv2
        if not detections:
            return

        # FPS de la vidéo (via OpenCV pour les vidéos non chargées)
        if video_path == getattr(self, 'current_video_path', None):
            fps = self._get_video_fps()
        else:
            cap = _cv2.VideoCapture(video_path)
            fps = cap.get(_cv2.CAP_PROP_FPS) if cap.isOpened() else 25.0
            cap.release()
            if fps <= 0:
                fps = 25.0

        try:
            with open(json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception as e:
            print(f"[MOTOR_BATCH] Erreur lecture JSON {os.path.basename(json_path)}: {e}")
            return

        obs = data.setdefault("video_observation", {})
        obs["events_motor"] = self._strip_events_motor_placeholder(obs.get("events_motor"))

        for det in detections:
            start_ms = int(det["start_ms"])
            frame_number = self._ms_to_frame(start_ms, fps)
            event_uid = self._generate_event_uid()
            h = start_ms // 3600000
            m = (start_ms % 3600000) // 60000
            s = (start_ms % 60000) // 1000
            obs["events_motor"].append({
                "event_id": event_uid,
                "time_code": f"{h:02d}:{m:02d}:{s:02d}",
                "start_ms": start_ms,
                "frame_number": frame_number,
                "description_fr": "Rotation moteur",
                "description_en": "Motor rotation",
                "comment": "",
            })

        self._recalculate_motor_rotation_angles(obs["events_motor"], fps)

        try:
            with open(json_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=4, ensure_ascii=False)
            print(f"[TEMP_JSON] {os.path.basename(json_path)} ← events_motor (motor batch)")
        except Exception as e:
            print(f"[MOTOR_BATCH] Erreur écriture JSON {os.path.basename(json_path)}: {e}")
            return

        # Mise à jour UI si c'est la vidéo courante
        if video_path == getattr(self, 'current_video_path', None):
            tl = getattr(getattr(self, 'event_player', None), 'timeline', None)
            zone_index = self._zone_index_for_event_type("events_motor")
            if tl is not None:
                for det in detections:
                    start_ms = int(det["start_ms"])
                    tl.events.append({
                        "start": start_ms, "end": start_ms,
                        "title": "Rotation moteur",
                        "type": "rotation_manual",
                        "zone": zone_index,
                        "_json_key": "events_motor",
                    })
                tl.update()
            if hasattr(self, 'tree_captures') and self.tree_captures:
                category_name = self._get_label_from_json_key("events_motor")
                self._thumb_bulkload = True
                for det in detections:
                    start_ms = int(det["start_ms"])
                    txt_start = tl._format_ms(start_ms) if tl else ""
                    label = next(
                        (e.get("description_fr", "Rotation moteur")
                         for e in obs["events_motor"]
                         if abs(e.get("start_ms", 0) - start_ms) < 500),
                        "Rotation moteur",
                    )
                    tree_item = QtWidgets.QTreeWidgetItem(
                        [txt_start, "-", category_name, label, ""])
                    tree_item.setFlags(tree_item.flags() | QtCore.Qt.ItemFlag.ItemIsEditable)
                    tree_item.setForeground(0, QtGui.QBrush(self._zone_color(zone_index)))
                    tree_item.setForeground(3, QtGui.QBrush(self._zone_color(zone_index)))
                    self._insert_tree_item_sorted(tree_item)
                self._thumb_bulkload = False
                self._start_thumb_loader()

    def _on_auto_motor_rotations_detected(self, detections: list):
        """Injecte les rotations détectées automatiquement dans le JSON + timeline + arbre."""
        if not detections:
            QtWidgets.QMessageBox.information(
                self.page,
                self.translate("Détection terminée", "Detection complete"),
                self.translate("Aucune rotation moteur détectée.", "No motor rotation detected."),
            )
            return

        if not self.current_json_path or not os.path.isfile(self.current_json_path):
            return

        fps = self._get_video_fps() or 25.0
        tl = getattr(getattr(self, 'event_player', None), 'timeline', None)
        category_name = self._get_label_from_json_key("events_motor")
        zone_index = self._zone_index_for_event_type("events_motor")

        try:
            with open(self.current_json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception as e:
            print(f"[EVENTS] Erreur lecture JSON pour injection rotations auto : {e}")
            return

        obs = data.setdefault("video_observation", {})
        obs["events_motor"] = self._strip_events_motor_placeholder(obs.get("events_motor"))

        for det in detections:
            start_ms = int(det["start_ms"])
            frame_number = self._ms_to_frame(start_ms, fps)
            event_uid = self._generate_event_uid()
            h = start_ms // 3600000
            m = (start_ms % 3600000) // 60000
            s = (start_ms % 60000) // 1000
            timecode = f"{h:02d}:{m:02d}:{s:02d}"

            obs["events_motor"].append({
                "event_id": event_uid,
                "time_code": timecode,
                "start_ms": start_ms,
                "frame_number": frame_number,
                "description_fr": "Rotation moteur",
                "description_en": "Motor rotation",
                "comment": "",
            })

            if tl is not None:
                tl.events.append({
                    "start": start_ms, "end": start_ms,
                    "title": "Rotation moteur",
                    "type": "rotation_manual",
                    "zone": zone_index,
                    "_json_key": "events_motor",
                    "_event_uid": event_uid,
                })

        self._recalculate_motor_rotation_angles(obs["events_motor"], fps)

        try:
            with open(self.current_json_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=4, ensure_ascii=False)
            print(f"[TEMP_JSON] {os.path.basename(self.current_json_path)} ← events_motor (rotations auto)")
        except Exception as e:
            print(f"[EVENTS] Erreur écriture JSON rotations auto : {e}")
            return

        # Ajouter les nouvelles rotations à l'arbre des captures
        if tl is not None and hasattr(self, 'tree_captures') and self.tree_captures:
            self._thumb_bulkload = True
            for det in detections:
                start_ms = int(det["start_ms"])
                matching_ev = next(
                    (e for e in obs["events_motor"]
                     if abs(e.get("start_ms", 0) - start_ms) < 500),
                    None,
                )
                label = (matching_ev or {}).get("description_fr", "Rotation moteur")
                txt_start = tl._format_ms(start_ms)
                tree_item = QtWidgets.QTreeWidgetItem(
                    [txt_start, "-", category_name, label, ""])
                tree_item.setFlags(tree_item.flags() | QtCore.Qt.ItemFlag.ItemIsEditable)
                tree_item.setForeground(0, QtGui.QBrush(self._zone_color(zone_index)))
                tree_item.setForeground(3, QtGui.QBrush(self._zone_color(zone_index)))
                self._insert_tree_item_sorted(tree_item)
            self._thumb_bulkload = False
            self._start_thumb_loader()

        if tl is not None:
            tl.update()

        n = len(detections)
        QtWidgets.QMessageBox.information(
            self.page,
            self.translate("Détection terminée", "Detection complete"),
            self.translate(
                f"{n} rotation(s) moteur ajoutée(s) automatiquement.",
                f"{n} motor rotation(s) added automatically.",
            ),
        )

        if self._on_events_changed:
            self._on_events_changed()

    def _detect_landing_takeoff_from_telemetry(self):
        """Détecte automatiquement l'atterrissage et le décollage depuis la courbe de profondeur."""
        if not hasattr(self, 'event_player') or not self.event_player:
            return

        df = getattr(self.event_player, 'df_telemetry', None)
        if df is None or df.empty \
                or 'profondeur' not in df.columns or 'Delta' not in df.columns:
            QtWidgets.QMessageBox.warning(
                self.page,
                self.translate("Pas de télémétrie", "No telemetry"),
                self.translate(
                    "Aucune donnée de profondeur disponible.\n"
                    "Vérifiez que le fichier CSV de télémétrie est présent.",
                    "No depth data available.\n"
                    "Check that the telemetry CSV file is present.",
                ),
            )
            return

        # Lisser la courbe de profondeur (moyenne glissante)
        smooth_window = max(3, len(df) // 60)
        smoothed = df['profondeur'].rolling(window=smooth_window, center=True, min_periods=1).mean()
        times_s = df['Delta'].values

        max_depth = smoothed.max()
        if max_depth < 0.3:
            QtWidgets.QMessageBox.warning(
                self.page,
                self.translate("Profondeur insuffisante", "Insufficient depth"),
                self.translate(
                    f"Profondeur maximale trop faible ({max_depth:.2f} m).\n"
                    "Impossible de détecter automatiquement l'atterrissage.",
                    f"Maximum depth too low ({max_depth:.2f} m).\n"
                    "Cannot auto-detect landing.",
                ),
            )
            return

        # Seuil = 70 % de la profondeur max
        threshold = max_depth * 0.70
        above = smoothed >= threshold

        # Landing : premier index au-dessus du seuil
        landing_idx = above.idxmax() if above.any() else None
        # Takeoff  : dernier index au-dessus du seuil
        takeoff_idx = above[::-1].idxmax() if above.any() else None

        if landing_idx is None or takeoff_idx is None:
            QtWidgets.QMessageBox.warning(
                self.page,
                self.translate("Détection impossible", "Detection failed"),
                self.translate(
                    "Impossible de détecter l'atterrissage/décollage sur cette courbe.",
                    "Cannot detect landing/takeoff on this curve.",
                ),
            )
            return

        MARGIN_MS = 3000
        landing_ms = int(float(times_s[landing_idx]) * 1000) + MARGIN_MS
        takeoff_ms  = int(float(times_s[takeoff_idx])  * 1000) - MARGIN_MS
        # Clamp pour rester dans la durée de la vidéo
        total_dur = getattr(getattr(self, 'event_player', None), 'timeline', None)
        total_dur = total_dur.total_duration if total_dur else None
        landing_ms = max(0, landing_ms)
        if total_dur:
            takeoff_ms = min(total_dur, takeoff_ms)

        self._write_timecode_at_ms("timecode_landing", landing_ms,
                                   getattr(self, '_btn_atterrissage', None))
        self._write_timecode_at_ms("timecode_takeoff",  takeoff_ms,
                                   getattr(self, '_btn_decollage', None))

        label_att = self.event_player.timeline._format_ms(landing_ms) \
                    if hasattr(self.event_player, 'timeline') else f"{landing_ms // 1000}s"
        label_dec = self.event_player.timeline._format_ms(takeoff_ms) \
                    if hasattr(self.event_player, 'timeline') else f"{takeoff_ms // 1000}s"
        QtWidgets.QMessageBox.information(
            self.page,
            self.translate("Détection télémétrie", "Telemetry detection"),
            self.translate(
                f"Atterrissage détecté à {label_att}\nDécollage détecté à {label_dec}",
                f"Landing detected at {label_att}\nTakeoff detected at {label_dec}",
            ),
        )

    @staticmethod
    def _strip_events_motor_placeholder(events_motor) -> list:
        """Retire le placeholder template (event_id ET frame_number tous les deux null)
        et les entrées corrompues à t=0 (start_ms=0 ET frame_number=0 — ajoutées par erreur
        avant que la vidéo ne soit positionnée)."""
        if not isinstance(events_motor, list):
            return []
        return [
            e for e in events_motor
            if isinstance(e, dict)
            and (e.get("event_id") is not None or e.get("frame_number") is not None)
            and not (int(e.get("start_ms") or 0) == 0 and int(e.get("frame_number") or 0) == 0)
        ]

    def _capture_motor_rotation_event(self, btn: QtWidgets.QPushButton):
        """Ajoute un événement 'Rotation moteur' au timecode courant dans events_motor.

        Contrairement à Atterrissage/Décollage (champ unique, écrasé à chaque clic),
        une vidéo peut contenir plusieurs rotations moteur : chaque clic ajoute une
        nouvelle entrée dans le tableau plat video_observation.events_motor.
        """
        if not self.current_json_path or not os.path.isfile(self.current_json_path):
            return
        if not hasattr(self, 'event_player') or not self.event_player:
            return
        label = self.translate("Rotation moteur", "Motor rotation")
        pos_ms = self.event_player.timeline.get_current_position() if hasattr(self.event_player, 'timeline') else 0
        fps = self._get_video_fps()
        frame_number = self._ms_to_frame(pos_ms, fps)
        event_uid = self._generate_event_uid()
        timecode = self.event_player.timeline._format_ms(pos_ms) if hasattr(self.event_player, 'timeline') else ""
        try:
            with open(self.current_json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            obs = data.setdefault("video_observation", {})
            obs["events_motor"] = self._strip_events_motor_placeholder(obs.get("events_motor"))
            obs["events_motor"].append({
                "event_id": event_uid,
                "time_code": timecode,
                "start_ms": int(pos_ms),
                "frame_number": frame_number,
                "description_fr": "Rotation moteur",
                "description_en": "Motor rotation",
                "comment": "",
            })

            # Ajouter le marqueur timeline avant le recalcul des angles pour que
            # _recalculate_motor_rotation_angles puisse mettre à jour son type (rotation_360° etc.)
            tl = getattr(getattr(self, 'event_player', None), 'timeline', None)
            if tl is not None:
                tl.events.append({
                    "start": pos_ms, "end": pos_ms,
                    "title": label,
                    "type": "rotation_manual",
                    "zone": 0,
                    "_json_key": "events_motor",
                    "_event_uid": event_uid,
                })

            # Recalculer les angles de toutes les rotations (met à jour description_fr/en
            # dans obs["events_motor"] et type/title dans les événements timeline)
            self._recalculate_motor_rotation_angles(obs["events_motor"], fps)

            # Récupérer la description recalculée pour l'arbre des captures
            updated_label = next(
                (ev["description_fr"] for ev in obs["events_motor"] if ev.get("event_id") == event_uid),
                label,
            )
            n_rotations = sum(1 for ev in obs["events_motor"] if self._is_rotation_motor_label(ev.get("description_fr", "")))
            print(f"[TEMP_JSON] {os.path.basename(self.current_json_path)} ← events_motor += "
                  f"{{frame_number={frame_number}, time_code={timecode!r}, desc={updated_label!r}}} "
                  f"(total rotations : {n_rotations})")

            with open(self.current_json_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=4, ensure_ascii=False)

            if tl is not None:
                tl.update()

            if hasattr(self, 'tree_captures') and self.tree_captures:
                tree_item = QtWidgets.QTreeWidgetItem([timecode, "-", "Déploiement", updated_label, ""])
                tree_item.setFlags(tree_item.flags() | QtCore.Qt.ItemFlag.ItemIsEditable)
                tree_item.setForeground(0, QtGui.QBrush(QtGui.QColor("#2778A2")))
                tree_item.setForeground(3, QtGui.QBrush(QtGui.QColor("#2778A2")))
                self._insert_tree_item_sorted(tree_item)
            s_dep = self._ZONE_STYLES[0]
            self._apply_evt_btn_style(btn, s_dep, "selected")
            QtCore.QTimer.singleShot(600, lambda: self._apply_evt_btn_style(btn, s_dep, "normal"))
            if self._on_events_changed:
                self._on_events_changed()
        except Exception as e:
            print(f"[EVENTS] Erreur capture rotation moteur : {e}")

    def _get_codestation_for_video(self, video_path: str) -> str:
        """Calcule le code station (zone + année + n° point) affiché dans la liste vidéos.

        Reprend la même reconstruction que la colonne Codestation de la page Métadonnées
        (zone de campagne + 2 derniers chiffres de l'année + n° point sur 4 chiffres).
        """
        if not video_path:
            return ""
        json_path = resolve_video_json_path(self._working_dir, video_path)
        if not json_path or not os.path.isfile(json_path):
            return ""
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return ""

        def _v(block: dict, key: str) -> str:
            entry = block.get(key, {})
            val = entry.get("value") if isinstance(entry, dict) else entry
            return str(val) if val is not None else ""

        surv = data.get("survey", {})
        obs = data.get("video_observation", {})

        code = _v(obs, "codeObs")
        if code:
            return code

        zone_v = _v(surv, "zone").strip()
        date_v = _v(surv, "date").strip()
        year_2d = re.sub(r"[^0-9]", "", date_v)[2:4] if date_v else ""
        pname_v = (_v(obs, "point_name") or _v(obs, "station_number")).strip()
        if pname_v:
            try:
                station_idx = f"{int(pname_v):04d}"
            except ValueError:
                station_idx = pname_v.zfill(4)[:4]
        else:
            station_idx = ""
        if zone_v and year_2d and station_idx:
            return f"{zone_v}{year_2d}{station_idx}"
        return ""

    def _get_video_fps(self) -> float:
        """Retourne le FPS du lecteur actif, ou 25.0 par défaut."""
        if hasattr(self, 'event_player') and self.event_player:
            if hasattr(self.event_player, 'video_fps') and isinstance(self.event_player.video_fps, (int, float)):
                if self.event_player.video_fps > 0:
                    return float(self.event_player.video_fps)
        return 25.0

    def _ms_to_frame(self, ms: int, fps: float) -> int:
        """Convertit un timestamp en millisecondes en numéro de frame (base 1)."""
        if fps <= 0:
            return 0
        return max(1, int(round((ms / 1000.0) * fps)))

    def _zone_index_for_event_type(self, type_label: str) -> int:
        """Retourne l'index de zone timeline (0=Déploiement, 1=Faune, 2=Images) selon le label."""
        if not type_label:
            return 0
        label = type_label.lower()
        if "deployment" in label or "déploiement" in label or "motor" in label:
            return 0
        if "animal" in label or "faune" in label:
            return 1
        if "image" in label:
            return 2
        return 0

    def _zone_color(self, zone_index: int) -> QtGui.QColor:
        """Retourne la couleur accent de la zone (même couleur que les boutons en haut à droite)."""
        _COLORS = ["#2778A2", "#D94F38", "#c8a800"]
        return QtGui.QColor(_COLORS[zone_index] if zone_index < len(_COLORS) else _COLORS[0])

    # --- Event button panel ---

    _ZONE_STYLES = [
        {  # 0 — Déploiement (bleu)
            "header_bg": "#0d1825", "header_fg": "#7ec8e3",
            "btn_bg": "#0f1e2e", "btn_border": "#2778A2", "btn_fg": "#a0c8e8",
            "btn_hover": "#1a3a5a", "btn_active_bg": "#2778A2",
        },
        {  # 1 — Faune / Animal (rouge)
            "header_bg": "#1a0d0d", "header_fg": "#ff9090",
            "btn_bg": "#1e0f0f", "btn_border": "#D94F38", "btn_fg": "#e89090",
            "btn_hover": "#3a1a1a", "btn_active_bg": "#9a2a1a",
        },
        {  # 2 — Image intéressante (jaune)
            "header_bg": "#1a1700", "header_fg": "#f5d060",
            "btn_bg": "#1e1a00", "btn_border": "#c8a800", "btn_fg": "#e8d080",
            "btn_hover": "#383000", "btn_active_bg": "#9a8000",
        },
    ]

    def _initialize_event_dropdown_menus(self):
        """Crée le panneau de sélection d'événements par boutons colorés par catégorie."""
        if not self.choose_event_container:
            return
        if self.choose_event_container.layout() is None:
            menu_layout = QtWidgets.QVBoxLayout(self.choose_event_container)
        else:
            menu_layout = self.choose_event_container.layout()
        menu_layout.setContentsMargins(8, 8, 8, 8)
        menu_layout.setSpacing(6)
        self.choose_event_container.setStyleSheet(
            "QFrame { background-color: #181c24; border: 1px solid #2778a2; border-radius: 14px; }"
        )

        if hasattr(self, 'combo_type_event') and self.combo_type_event is not None:
            return  # Déjà initialisé

        # ── Combos cachés pour compat charger_evenements_du_json ────────
        self.combo_type_event = QtWidgets.QComboBox()
        self.combo_valeur_event = QtWidgets.QComboBox()
        self.combo_type_event.setVisible(False)
        self.combo_valeur_event.setVisible(False)
        self.combo_type_event.currentTextChanged.connect(self.on_event_type_changed)
        self.combo_valeur_event.currentTextChanged.connect(self.on_event_value_changed)

        # ── Bouton CAPTURER caché pour compat _update_capture_mode ──────
        self.btn_capturer = QtWidgets.QPushButton()
        self.btn_capturer.setVisible(False)
        self.btn_capturer.clicked.connect(self.on_capturer_clicked)

        # ── État interne ─────────────────────────────────────────────────
        self._selected_type: str = ""
        self._selected_value: str = ""
        self._active_event_btn = None
        self._event_buttons_all: list = []

        # ── Titre ────────────────────────────────────────────────────────
        self.lbl_title_event = QtWidgets.QLabel(
            self.translate("Sélection d'événement", "Event Selection"))
        self.lbl_title_event.setStyleSheet(
            "font-size: 11px; font-weight: bold; color: #7ec8e3; border: none;")
        menu_layout.addWidget(self.lbl_title_event)

        # ── Zone de boutons (scroll) ─────────────────────────────────────
        self._event_btn_scroll = QtWidgets.QScrollArea()
        self._event_btn_scroll.setWidgetResizable(True)
        self._event_btn_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self._event_btn_scroll.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }"
            "QScrollBar:vertical { background: #111820; width: 5px; border-radius: 2px; }"
            "QScrollBar::handle:vertical { background: #2a4a62; border-radius: 2px; }"
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }"
        )
        self._event_btn_container = QtWidgets.QWidget()
        self._event_btn_container.setStyleSheet("background: transparent;")
        self._event_btn_layout = QtWidgets.QVBoxLayout(self._event_btn_container)
        self._event_btn_layout.setContentsMargins(2, 2, 2, 2)
        self._event_btn_layout.setSpacing(4)
        self._event_btn_layout.addStretch()
        self._event_btn_scroll.setWidget(self._event_btn_container)
        menu_layout.addWidget(self._event_btn_scroll, stretch=1)

        # ── Séparateur ───────────────────────────────────────────────────
        sep = QtWidgets.QFrame()
        sep.setFrameShape(QtWidgets.QFrame.Shape.HLine)
        sep.setStyleSheet("border: none; border-top: 1px solid #1e3448; max-height: 1px;")
        menu_layout.addWidget(sep)

        # ── Commentaire vidéo (derush_comment) ──────────────────────────
        self.lbl_commentaire_input = QtWidgets.QLabel(
            self.translate("Commentaires vidéo", "Video comments"))
        self.lbl_commentaire_input.setStyleSheet(
            "color: #F2BFB4; font-size: 10px; font-weight: bold; border: none;")
        menu_layout.addWidget(self.lbl_commentaire_input)

        self._evt_comment_edit = QtWidgets.QPlainTextEdit()
        self._evt_comment_edit.setPlaceholderText(
            self.translate("Observations sur la vidéo…", "Video observations…"))
        self._evt_comment_edit.setMaximumHeight(72)
        self._evt_comment_edit.setStyleSheet(
            "QPlainTextEdit { background-color: #162433; color: #F2BFB4;"
            " border: 1px solid #2a4057; border-radius: 4px;"
            " padding: 4px 6px; font-size: 10px; }"
        )
        self._evt_comment_edit.setEnabled(False)
        self._evt_comment_edit.textChanged.connect(self._on_evt_comment_changed)
        menu_layout.addWidget(self._evt_comment_edit)

        # ── Bouton FIN (visible seulement pendant capture durée) ─────────
        self.btn_finir = QtWidgets.QPushButton(self.translate("⏹ FIN D'ÉVÉNEMENT", "⏹ END EVENT"))
        self.btn_finir.setStyleSheet(
            "QPushButton { background-color: #7a1e1e; color: white; font-weight: bold;"
            " border: 2px solid #D94F38; border-radius: 6px; padding: 7px 8px; font-size: 10px; }"
            "QPushButton:hover { background-color: #D94F38; }"
        )
        self.btn_finir.setMinimumHeight(34)
        self.btn_finir.setVisible(False)
        self.btn_finir.clicked.connect(self.on_finir_clicked)
        menu_layout.addWidget(self.btn_finir)

        # ── Séparateur ───────────────────────────────────────────────────
        sep2 = QtWidgets.QFrame()
        sep2.setFrameShape(QtWidgets.QFrame.Shape.HLine)
        sep2.setStyleSheet("border: none; border-top: 1px solid #1e3448; max-height: 1px;")
        menu_layout.addWidget(sep2)

        # Construire les boutons dès l'init (template ou vidéo déjà chargée)
        self._rebuild_event_buttons()

    def _event_capture_buttons(self):
        """Retourne la liste des boutons de capture d'événement à protéger (pos=0)."""
        return [b for b in [
            getattr(self, '_btn_atterrissage',      None),
            getattr(self, '_btn_decollage',          None),
            getattr(self, '_btn_rotation_moteur',    None),
            getattr(self, '_btn_debut_annotation',   None),
            getattr(self, '_btn_fin_annotation',     None),
        ] if b is not None]

    def _update_event_buttons_enabled(self, enabled: bool):
        for btn in self._event_capture_buttons():
            btn.setEnabled(enabled)
            btn.setToolTip(
                "" if enabled
                else self.translate(
                    "Lance la vidéo avant d'enregistrer un événement",
                    "Play the video before recording an event",
                )
            )

    def _on_player_position_changed(self, pos_ms: int):
        self._update_event_buttons_enabled(pos_ms > 0)

    def _apply_evt_btn_style(self, btn: QtWidgets.QPushButton, s: dict, state: str):
        """Applique le style visuel d'un bouton d'événement (normal / selected / active)."""
        if state == "active":
            style = (
                f"QPushButton {{ background-color: {s['btn_active_bg']}; color: white;"
                f" border: 2px solid white; border-radius: 5px;"
                f" padding: 5px 6px; font-size: 10px; font-weight: bold; }}"
                f"QPushButton:hover {{ background-color: {s['btn_hover']}; }}"
            )
        elif state == "selected":
            style = (
                f"QPushButton {{ background-color: {s['btn_hover']}; color: white;"
                f" border: 2px solid {s['btn_border']}; border-radius: 5px;"
                f" padding: 5px 6px; font-size: 10px; font-weight: bold; }}"
                f"QPushButton:hover {{ background-color: {s['btn_active_bg']}; }}"
            )
        else:
            style = (
                f"QPushButton {{ background-color: {s['btn_bg']}; color: {s['btn_fg']};"
                f" border: 1px solid {s['btn_border']}; border-radius: 5px;"
                f" padding: 5px 6px; font-size: 10px; font-weight: bold; }}"
                f"QPushButton:hover {{ background-color: {s['btn_hover']}; color: white; }}"
            )
        btn.setStyleSheet(style)

    def _rebuild_event_buttons(self):
        """Reconstruit les boutons colorés de sélection d'événements depuis event_dictionary."""
        if not hasattr(self, '_event_btn_layout'):
            return

        layout = self._event_btn_layout
        # Vider tout sauf le stretch final
        while layout.count() > 1:
            item = layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()

        self._event_buttons_all = []
        self._active_event_btn = None

        # --- Boutons dédiés Atterrissage / Décollage ---
        s_dep = self._ZONE_STYLES[0]  # bleu déploiement
        dep_header = QtWidgets.QLabel(f"  {self.translate('DÉPLOIEMENT', 'DEPLOYMENT').upper()}")
        dep_header.setStyleSheet(
            f"background-color: transparent; color: {s_dep['header_fg']};"
            f" font-size: 9px; font-weight: bold; letter-spacing: 1px;"
            f" border: none; border-left: 3px solid {s_dep['btn_border']};"
            f" padding: 2px 6px;"
        )
        layout.insertWidget(layout.count() - 1, dep_header)

        dep_row_w = QtWidgets.QWidget()
        dep_row_w.setStyleSheet("background: transparent;")
        dep_row_l = QtWidgets.QHBoxLayout(dep_row_w)
        dep_row_l.setContentsMargins(0, 0, 0, 0)
        dep_row_l.setSpacing(4)

        btn_att = QtWidgets.QPushButton(self.translate("Atterrissage", "Landing"))
        btn_att.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
        self._apply_evt_btn_style(btn_att, s_dep, "normal")
        btn_att.clicked.connect(lambda: self._capture_timecode_field("timecode_landing", btn_att))
        dep_row_l.addWidget(btn_att)

        btn_dec = QtWidgets.QPushButton(self.translate("Décollage", "Takeoff"))
        btn_dec.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
        self._apply_evt_btn_style(btn_dec, s_dep, "normal")
        btn_dec.clicked.connect(lambda: self._capture_timecode_field("timecode_takeoff", btn_dec))
        dep_row_l.addWidget(btn_dec)

        btn_rot = QtWidgets.QPushButton(self.translate("Rotation moteur", "Motor rotation"))
        btn_rot.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
        self._apply_evt_btn_style(btn_rot, s_dep, "normal")
        btn_rot.clicked.connect(lambda: self._capture_motor_rotation_event(btn_rot))
        dep_row_l.addWidget(btn_rot)

        layout.insertWidget(layout.count() - 1, dep_row_w)

        self._btn_atterrissage = btn_att
        self._btn_decollage = btn_dec
        self._btn_rotation_moteur = btn_rot

        # Clic droit sur Atterrissage / Décollage → "Détecter automatiquement"
        for btn in (btn_att, btn_dec):
            btn.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
            btn.customContextMenuRequested.connect(
                lambda pos, b=btn: self._show_landing_context_menu(b, pos)
            )

        # Clic droit sur Rotation moteur → "Supprimer les rotations moteur"
        btn_rot.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        btn_rot.customContextMenuRequested.connect(
            lambda pos: self._show_motor_rotation_context_menu(pos)
        )

        # --- Boutons dédiés Début / Fin annotation — sous Atterrissage/Décollage/Rotation ---
        annot_row_w = QtWidgets.QWidget()
        annot_row_w.setStyleSheet("background: transparent;")
        annot_row_l = QtWidgets.QHBoxLayout(annot_row_w)
        annot_row_l.setContentsMargins(0, 0, 0, 0)
        annot_row_l.setSpacing(4)

        btn_debut_annot = QtWidgets.QPushButton(self.translate("Début annotation", "Annotation start"))
        btn_debut_annot.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
        self._apply_evt_btn_style(btn_debut_annot, s_dep, "normal")
        btn_debut_annot.clicked.connect(self._saisir_debut_annotation)
        annot_row_l.addWidget(btn_debut_annot)

        btn_fin_annot = QtWidgets.QPushButton(self.translate("Fin annotation", "Annotation end"))
        btn_fin_annot.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
        self._apply_evt_btn_style(btn_fin_annot, s_dep, "normal")
        btn_fin_annot.clicked.connect(self._saisir_fin_annotation)
        annot_row_l.addWidget(btn_fin_annot)

        layout.insertWidget(layout.count() - 1, annot_row_w)

        self._btn_debut_annotation = btn_debut_annot
        self._btn_fin_annotation = btn_fin_annot

        # ── Bouton Calculer ATT/DEC (lot) dans la section Déploiement ───
        self.btn_batch_landing = QtWidgets.QPushButton(
            self.translate("Calculer ATT/DEC", "Calculate LND/TKF"))
        self.btn_batch_landing.setStyleSheet(BTN_PRIMARY)
        self.btn_batch_landing.setToolTip(self.translate(
            "Détecte automatiquement atterrissage et décollage pour toutes les vidéos "
            "qui ont un CSV de télémétrie (ne remplace pas les valeurs déjà saisies).",
            "Auto-detect landing and takeoff for all videos that have a telemetry CSV "
            "(does not overwrite already set values)."))
        self.btn_batch_landing.clicked.connect(self._batch_detect_landing_takeoff)
        layout.insertWidget(layout.count() - 1, self.btn_batch_landing)
        self.btn_batch_landing.setVisible(False)

        gap0 = QtWidgets.QWidget()
        gap0.setFixedHeight(6)
        gap0.setStyleSheet("background: transparent;")
        layout.insertWidget(layout.count() - 1, gap0)

        # --- Catégories depuis event_dictionary (sans Déploiement) ---
        deployment_keys = {"déploiement", "deployment"}

        if not self.event_dictionary or all(
            k.lower() in deployment_keys for k in self.event_dictionary
        ):
            # Aucune catégorie chargée : utiliser le template par défaut
            self._build_event_categories_from_template()

        if not self.event_dictionary or all(
            k.lower() in deployment_keys for k in self.event_dictionary
        ):
            placeholder = QtWidgets.QLabel(
                self.translate("Aucune catégorie d'événement disponible.",
                               "No event categories available."))
            placeholder.setStyleSheet(
                "color: #3a5568; font-size: 10px; border: none; padding: 8px;")
            placeholder.setWordWrap(True)
            layout.insertWidget(layout.count() - 1, placeholder)
            return

        for cat_label, values in self.event_dictionary.items():
            if not values:
                continue
            # Exclure la catégorie déploiement — gérée par les boutons dédiés ci-dessus
            if cat_label.lower() in deployment_keys:
                continue
            zone_idx = self._zone_index_for_event_type(cat_label)
            s = self._ZONE_STYLES[zone_idx] if zone_idx < len(self._ZONE_STYLES) else self._ZONE_STYLES[0]

            # En-tête de catégorie
            lbl = QtWidgets.QLabel(f"  {cat_label.upper()}")
            lbl.setStyleSheet(
                f"background-color: transparent; color: {s['header_fg']};"
                f" font-size: 9px; font-weight: bold; letter-spacing: 1px;"
                f" border: none; border-left: 3px solid {s['btn_border']};"
                f" padding: 2px 6px;"
            )
            layout.insertWidget(layout.count() - 1, lbl)

            # Grille de boutons (2 par ligne)
            COLS = 2
            row_w = None
            row_l = None
            for i, value in enumerate(values):
                if i % COLS == 0:
                    row_w = QtWidgets.QWidget()
                    row_w.setStyleSheet("background: transparent;")
                    row_l = QtWidgets.QHBoxLayout(row_w)
                    row_l.setContentsMargins(0, 0, 0, 0)
                    row_l.setSpacing(4)
                    layout.insertWidget(layout.count() - 1, row_w)

                btn = QtWidgets.QPushButton(str(value).capitalize())
                btn.setProperty("_zone_s", s)
                btn.setProperty("_cat", cat_label)
                btn.setProperty("_val", str(value))
                btn.setSizePolicy(
                    QtWidgets.QSizePolicy.Policy.Expanding,
                    QtWidgets.QSizePolicy.Policy.Fixed,
                )
                self._apply_evt_btn_style(btn, s, "normal")
                btn.clicked.connect(
                    lambda _=False, tl=cat_label, v=str(value), b=btn:
                    self._on_event_btn_clicked(tl, v, b)
                )
                row_l.addWidget(btn)
                self._event_buttons_all.append(btn)

            if row_l and len(values) % COLS != 0:
                row_l.addStretch()

            # Espace entre catégories
            gap = QtWidgets.QWidget()
            gap.setFixedHeight(6)
            gap.setStyleSheet("background: transparent;")
            layout.insertWidget(layout.count() - 1, gap)

    def _on_event_btn_clicked(self, type_label: str, value: str, btn: QtWidgets.QPushButton):
        """Gère le clic sur un bouton d'événement : capture immédiate ou armer une durée."""
        if not self.current_video_path or not self.current_json_path:
            return
        self._selected_type = type_label
        self._selected_value = value

        # Réinitialiser le style de tous les boutons
        for b in self._event_buttons_all:
            s = b.property("_zone_s") or self._ZONE_STYLES[0]
            self._apply_evt_btn_style(b, s, "normal")

        s = btn.property("_zone_s") or self._ZONE_STYLES[0]

        if self._is_single_frame_event(type_label, value):
            # Flash visuel puis capture — désactiver pendant 500 ms pour absorber les doubles-clics
            self._apply_evt_btn_style(btn, s, "active")
            btn.setEnabled(False)
            def _re_enable(b=btn, _s=s):
                if b:
                    b.setEnabled(True)
                    self._apply_evt_btn_style(b, b.property("_zone_s") or _s, "normal")
            QtCore.QTimer.singleShot(500, _re_enable)
            self.on_capturer_clicked()
        else:
            if self.capture_start_time is not None and self._active_event_btn is btn:
                # 2e clic sur le même bouton → terminer l'événement
                self.on_finir_clicked()
            else:
                if self.capture_start_time is not None:
                    # Autre bouton cliqué pendant une capture : annuler l'en cours
                    self.capture_start_time = None
                    if self._active_event_btn:
                        sb = self._active_event_btn.property("_zone_s") or self._ZONE_STYLES[0]
                        self._apply_evt_btn_style(self._active_event_btn, sb, "normal")

                # 1er clic → armer la capture de durée
                self._active_event_btn = btn
                self._apply_evt_btn_style(btn, s, "selected")
                self.on_capturer_clicked()

    # --- Export UI ---

    def _initialize_export_ui(self):
        """Crée le bouton d'export, la barre de progression et le label de statut."""
        if not self.export_container:
            return
        layout = self.export_container.layout() or QtWidgets.QVBoxLayout(self.export_container)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        self.export_button = QtWidgets.QPushButton("EXPORTER VERS  ", self.export_container)
        for _viame_ext in ('logo_viame.png', 'logo_viame.svg'):
            _viame_icon_path = os.path.join(os.path.dirname(__file__), '..', 'img', _viame_ext)
            if os.path.isfile(_viame_icon_path):
                self.export_button.setIcon(QtGui.QIcon(_viame_icon_path))
                self.export_button.setIconSize(QtCore.QSize(90, 35))
                self.export_button.setLayoutDirection(QtCore.Qt.LayoutDirection.RightToLeft)
                break
        self.export_button.setStyleSheet(
            "QPushButton { background: qlineargradient(x1:0,y1:0,x2:1,y2:0,"
            " stop:0 #0a1a2e, stop:1 #0f3550);"
            " color: #3ecff5; font-weight: bold; font-size: 13px;"
            " font-family: 'Segoe UI Black', 'Segoe UI', sans-serif;"
            " border: 1px solid #1e6080; border-radius: 7px; padding: 6px 16px 6px 8px;"
            " letter-spacing: 1px; }"
            "QPushButton:hover { background: qlineargradient(x1:0,y1:0,x2:1,y2:0,"
            " stop:0 #122f47, stop:1 #1a4a68);"
            " border-color: #3ecff5; color: #7de8ff; }"
            "QPushButton:pressed { background: #0a1e2d; }"
            "QPushButton[no_video='true'] { background: #07111e; color: #1e4a60;"
            " border: 1px solid #0a1a2a; }"
            "QPushButton[no_video='true']:hover { background: #090f1a; }"
        )
        self.export_button.setProperty('no_video', True)

        self.export_progress = QtWidgets.QProgressBar(self.export_container)
        self.export_progress.setMinimum(0)
        self.export_progress.setMaximum(100)
        self.export_progress.setValue(0)
        self.export_progress.setStyleSheet(
            "QProgressBar { border: 1px solid #e68c14; border-radius: 4px; background-color: #2a2a2a; }"
            "QProgressBar::chunk { background-color: #e68c14; }"
        )
        self.export_progress.setVisible(False)

        self.export_status_label = QtWidgets.QLabel("", self.export_container)
        self.export_status_label.setWordWrap(True)
        self.export_status_label.setStyleSheet("color: #F2BFB4; font-size: 12px; border: none;")
        self.export_status_label.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Preferred, QtWidgets.QSizePolicy.Policy.Maximum)

        layout.addWidget(self.export_button)
        layout.addWidget(self.export_progress)
        layout.addWidget(self.export_status_label)

        # ── Champs méta VIAME ─────────────────────────────────────────────────
        sep_viame = QtWidgets.QFrame()
        sep_viame.setFrameShape(QtWidgets.QFrame.Shape.HLine)
        sep_viame.setStyleSheet("border: none; border-top: 1px solid #1e3448; max-height: 1px;")
        layout.addWidget(sep_viame)

        _lbl_s = ("color:#7ec8e3; font-size:10px;"
                  " font-family:'Segoe UI',sans-serif; background:transparent; border:none;")
        _inp_s = ("QLineEdit { background:#162433; color:#F2BFB4;"
                  " border:1px solid #2a4057; border-radius:4px;"
                  " padding:3px 6px; font-size:10px; }"
                  "QLineEdit:focus { border-color:#2778a2; }")

        self._viame_widgets: dict[str, QtWidgets.QLineEdit] = {}
        # labels traduits : clé = identifiant, valeur = (widget, texte_fr, texte_en)
        self._viame_labels: list[tuple[QtWidgets.QLabel, str, str]] = []

        def _viame_lbl(fr, en):
            w = QtWidgets.QLabel(fr if self.current_language == 'fr' else en)
            w.setStyleSheet(_lbl_s)
            self._viame_labels.append((w, fr, en))
            return w

        def _viame_inp(key, placeholder=""):
            w = QtWidgets.QLineEdit()
            w.setPlaceholderText(placeholder)
            w.setStyleSheet(_inp_s)
            w.setMinimumHeight(22)
            w.editingFinished.connect(lambda k=key, wi=w: self._save_viame_field(k, wi.text()))
            self._viame_widgets[key] = w
            return w

        # Analyseur poisson
        layout.addWidget(_viame_lbl("Analyseur poisson", "Fish annotator"))
        layout.addWidget(_viame_inp("fish_annotator", "ex : Jean Dupont"))

        # Substrat
        layout.addWidget(_viame_lbl("Substrat", "Substrate"))
        layout.addWidget(_viame_inp("substrat", "ex : Sable, Roche…"))

        # Visibilité
        layout.addWidget(_viame_lbl("Visibilité (m)", "Visibility (m)"))
        layout.addWidget(_viame_inp("estimated_visibility", "ex : 5"))

        # Distance analysable min/max
        layout.addWidget(_viame_lbl("Distance analysable (m)", "Analysable distance (m)"))
        dist_w = QtWidgets.QWidget()
        dist_w.setStyleSheet("background:transparent;")
        dist_lay = QtWidgets.QHBoxLayout(dist_w)
        dist_lay.setContentsMargins(0, 0, 0, 0)
        dist_lay.setSpacing(4)
        dist_lbl_s = "color:#7ec8e3; font-size:10px; background:transparent; border:none;"
        lbl_min = QtWidgets.QLabel("min")
        lbl_min.setStyleSheet(dist_lbl_s)
        lbl_max = QtWidgets.QLabel("max")
        lbl_max.setStyleSheet(dist_lbl_s)
        dist_lay.addWidget(lbl_min)
        dist_lay.addWidget(_viame_inp("distance_min", "0"))
        dist_lay.addWidget(lbl_max)
        dist_lay.addWidget(_viame_inp("distance_max", "5"))
        dist_lay.addStretch()
        layout.addWidget(dist_w)

        # ── Export campagne (batch) ───────────────────────────────────────────
        self._sep_batch = QtWidgets.QFrame()
        self._sep_batch.setFrameShape(QtWidgets.QFrame.Shape.HLine)
        self._sep_batch.setStyleSheet("border: none; border-top: 1px solid #1e3448; max-height: 1px;")
        self._sep_batch.setVisible(False)
        layout.addWidget(self._sep_batch)

        self._lbl_batch_export = QtWidgets.QLabel(
            self.translate("Export campagne", "Campaign export"))
        self._lbl_batch_export.setStyleSheet(
            "color: #7ec8e3; font-size: 15px; font-weight: bold; border: none;")
        self._lbl_batch_export.setVisible(False)
        layout.addWidget(self._lbl_batch_export)

        # Bouton batch supprimé — accès via clic droit sur "EXPORTER LES ÉVÉNEMENTS"

        self._btn_batch_cancel = QtWidgets.QPushButton(
            self.translate("Annuler", "Cancel"))
        self._btn_batch_cancel.setStyleSheet(
            "QPushButton { background-color: #5a2020; color: #ffaaaa; font-weight: bold; "
            "font-size: 12px; border: 1px solid #8a3030; border-radius: 6px; padding: 6px 10px; }"
            "QPushButton:hover { background-color: #8a3030; }"
        )
        self._btn_batch_cancel.setVisible(False)
        self._btn_batch_cancel.clicked.connect(self._on_batch_cancel_clicked)
        layout.addWidget(self._btn_batch_cancel)

        # Barre globale (vidéos)
        self._batch_overall_progress = QtWidgets.QProgressBar()
        self._batch_overall_progress.setMinimum(0)
        self._batch_overall_progress.setMaximum(100)
        self._batch_overall_progress.setValue(0)
        self._batch_overall_progress.setFormat("%v / %m vidéos")
        self._batch_overall_progress.setStyleSheet(
            "QProgressBar { border: 1px solid #2778a2; border-radius: 4px; background-color: #2a2a2a; "
            "text-align: center; color: white; font-size: 11px; }"
            "QProgressBar::chunk { background-color: #2778a2; }"
        )
        self._batch_overall_progress.setVisible(False)
        layout.addWidget(self._batch_overall_progress)

        # Barre images de la vidéo en cours
        self._batch_video_progress = QtWidgets.QProgressBar()
        self._batch_video_progress.setMinimum(0)
        self._batch_video_progress.setMaximum(100)
        self._batch_video_progress.setValue(0)
        self._batch_video_progress.setFormat("%p% images")
        self._batch_video_progress.setStyleSheet(
            "QProgressBar { border: 1px solid #1e5070; border-radius: 4px; background-color: #2a2a2a; "
            "text-align: center; color: #aaccdd; font-size: 10px; }"
            "QProgressBar::chunk { background-color: #1e5070; }"
        )
        self._batch_video_progress.setVisible(False)
        layout.addWidget(self._batch_video_progress)

        self._batch_export_status = QtWidgets.QLabel("", self.export_container)
        self._batch_export_status.setWordWrap(True)
        self._batch_export_status.setStyleSheet("color: #7ec8e3; font-size: 12px; border: none;")
        self._batch_export_status.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Preferred, QtWidgets.QSizePolicy.Policy.Maximum)
        layout.addWidget(self._batch_export_status)

        layout.addStretch(1)

        # Donner la majorité de l'espace vertical à l'arbre des événements
        splitter = self.export_container.parentWidget()
        if isinstance(splitter, QtWidgets.QSplitter):
            QtCore.QTimer.singleShot(0, lambda: splitter.setSizes([9999, 120]))

        self.export_button.clicked.connect(self.on_export_segment_clicked)
        # Clic droit → menu "Exporter en batch"
        self.export_button.setContextMenuPolicy(
            QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.export_button.customContextMenuRequested.connect(
            self._on_export_button_context_menu)
        self.export_worker = None
        self._batch_coordinator = None

    def _save_viame_field(self, field_key: str, value: str):
        """Sauvegarde un champ méta VIAME dans video_observation du JSON courant."""
        if not self.current_json_path or not os.path.isfile(self.current_json_path):
            return
        try:
            with open(self.current_json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            vob = data.setdefault("video_observation", {})
            entry = vob.get(field_key)
            if isinstance(entry, dict):
                entry["value"] = value or None
            else:
                vob[field_key] = {"value": value or None}
            with open(self.current_json_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=4, ensure_ascii=False)
        except Exception as e:
            print(f"[EVT] _save_viame_field {field_key}: {e}")

    def _load_viame_fields(self):
        """Charge les champs méta VIAME depuis le JSON de la vidéo courante."""
        if not hasattr(self, '_viame_widgets') or not self._viame_widgets:
            return
        if not self.current_json_path or not os.path.isfile(self.current_json_path):
            for w in self._viame_widgets.values():
                w.blockSignals(True)
                w.clear()
                w.blockSignals(False)
            return
        try:
            with open(self.current_json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception:
            return
        vob = data.get("video_observation", {})
        for key, widget in self._viame_widgets.items():
            entry = vob.get(key, {})
            val = entry.get("value", "") if isinstance(entry, dict) else (entry or "")
            widget.blockSignals(True)
            widget.setText(str(val) if val is not None else "")
            widget.blockSignals(False)

    def _update_export_button_state(self):
        """Met à jour l'apparence du bouton Export (toujours cliquable pour le menu contextuel)."""
        has_video = bool(self.current_video_path)
        if hasattr(self, 'export_button') and self.export_button:
            self.export_button.setProperty('no_video', not has_video)
            self.export_button.style().unpolish(self.export_button)
            self.export_button.style().polish(self.export_button)

    # --- Capture mode helpers ---

    def on_event_type_changed(self, selected_type: str):
        """Recharge combo_valeur_event et met à jour le mode de capture quand le type change."""
        if not selected_type or selected_type not in self.event_dictionary:
            return
        self.combo_valeur_event.blockSignals(True)
        self.combo_valeur_event.clear()
        self.combo_valeur_event.addItems(
            [str(v) for v in self.event_dictionary[selected_type] if v is not None]
        )
        self.combo_valeur_event.blockSignals(False)
        self._update_capture_mode()

    def on_event_value_changed(self, selected_value: str):
        """Met à jour le mode de capture quand la valeur d'événement change."""
        self._update_capture_mode()

    def _is_single_frame_event(self, selected_type: str, value: str = "") -> bool:
        """Retourne True si la combinaison type/valeur correspond à un événement ponctuel (une frame)."""
        if not selected_type:
            return False
        type_lower = selected_type.lower()
        value_lower = (value or "").strip().lower()
        if "interesting_images" in type_lower or "image" in type_lower:
            return True
        if any(kw in value_lower for kw in [
            "atterrissage", "atterissage", "décollage", "decollage", "landing", "takeoff", "take_off",
            "ardoise", "slate", "tableau blanc", "whiteboard",
            "début annotation", "debut annotation", "annotation start", "début_annotation",
            "fin annotation", "annotation end", "fin_annotation",
            "rotation moteur", "motor rotation",
        ]):
            return True
        return False

    def _is_landing_event(self, value: str) -> bool:
        """Retourne True si value correspond à un événement d'atterrissage."""
        v = (value or "").strip().lower()
        return any(kw in v for kw in ["atterrissage", "atterissage", "landing"])

    def _is_takeoff_event(self, value: str) -> bool:
        """Retourne True si value correspond à un événement de décollage."""
        v = (value or "").strip().lower()
        return any(kw in v for kw in ["décollage", "decollage", "takeoff", "take_off"])

    def _is_annotation_start_event(self, value: str) -> bool:
        v = (value or "").strip().lower()
        return any(kw in v for kw in ["début annotation", "debut annotation", "annotation start", "début_annotation", "annotation_start"])

    def _is_annotation_end_event(self, value: str) -> bool:
        v = (value or "").strip().lower()
        return any(kw in v for kw in ["fin annotation", "annotation end", "fin_annotation", "annotation_end"])

    def _single_frame_event_conflict(self, selected_type: str, value: str):
        """Détecte si un atterrissage ou décollage existe déjà dans la timeline (conflit unicité)."""
        if not self._is_single_frame_event(selected_type, value):
            return None
        if not hasattr(self, 'event_player') or not getattr(self.event_player, 'timeline', None):
            return None
        for evt in self.event_player.timeline.events:
            if not isinstance(evt, dict):
                continue
            title = str(evt.get('title', '')).replace('Pic: ', '').strip()
            if self._is_landing_event(value) and self._is_landing_event(title):
                return 'landing'
            if self._is_takeoff_event(value) and self._is_takeoff_event(title):
                return 'takeoff'
        return None

    def _update_capture_mode(self):
        """Aucune action requise : la gestion du mode est assurée par _on_event_btn_clicked."""
        pass

    # --- Capture button handlers ---

    def on_capturer_clicked(self):
        """Enregistre un événement ponctuel ou démarre la capture d'un événement avec durée."""
        if not self.current_video_path or not self.current_json_path:
            return
        if not hasattr(self, 'event_player') or self.event_player is None:
            return
        current_type = getattr(self, '_selected_type', '') or self.combo_type_event.currentText()
        current_value = getattr(self, '_selected_value', '') or self.combo_valeur_event.currentText()
        pos_ms = self.event_player.timeline.get_current_position() if hasattr(self.event_player, 'timeline') else 0
        time_str = self.event_player.timeline._format_ms(pos_ms) if hasattr(self.event_player, 'timeline') else "00:00:00"

        if self._is_single_frame_event(current_type, current_value):
            conflict = self._single_frame_event_conflict(current_type, current_value)
            if conflict:
                QtWidgets.QMessageBox.warning(
                    self.page,
                    self.translate("Action impossible", "Impossible action"),
                    self.translate(f"Un {conflict} existe déjà.", f"A {conflict} already exists.")
                )
                return

            clean_category_name = current_type.split(' ')[0]
            new_evt = {
                "start": pos_ms, "end": pos_ms,
                "title": f"Pic: {current_value}",
                "type": "custom_event",
                "zone": self._zone_index_for_event_type(current_type),
                "single_frame": True,
                "comment": "",
                "_json_key": self._get_json_key_from_label(current_type),
                "_event_uid": self._generate_event_uid()
            }
            self.event_player.timeline.events.append(new_evt)
            self.event_player.timeline.update()

            if hasattr(self, 'tree_captures') and self.tree_captures:
                tree_item = QtWidgets.QTreeWidgetItem(
                    [time_str, "-", clean_category_name, current_value, ""]
                )
                tree_item.setFlags(tree_item.flags() | QtCore.Qt.ItemFlag.ItemIsEditable)
                tree_item.setForeground(0, QtGui.QBrush(self._zone_color(new_evt["zone"])))
                tree_item.setForeground(3, QtGui.QBrush(self._zone_color(new_evt["zone"])))
                self._insert_tree_item_sorted(tree_item)

            self.save_event_to_json(new_evt, current_type)
            tree_item = self.tree_captures.topLevelItem(self.tree_captures.topLevelItemCount() - 1)
            self._undo_stack.append({"event_dict": new_evt, "tree_item": tree_item})
        else:
            self.capture_start_time = pos_ms
            self._current_comment = ""
            # Marquer le bouton actif en "recording"
            if hasattr(self, '_active_event_btn') and self._active_event_btn:
                s = self._active_event_btn.property("_zone_s") or self._ZONE_STYLES[0]
                self._apply_evt_btn_style(self._active_event_btn, s, "active")

    def on_finir_clicked(self):
        """Clôture la capture en cours et enregistre l'événement avec sa durée start→end."""
        if not self.current_video_path or not self.current_json_path:
            return
        if not hasattr(self, 'event_player') or self.capture_start_time is None:
            return
        current_type = getattr(self, '_selected_type', '') or self.combo_type_event.currentText()
        current_value = getattr(self, '_selected_value', '') or self.combo_valeur_event.currentText()
        t_start = self.capture_start_time
        t_end = self.event_player.timeline.get_current_position() if hasattr(self.event_player, 'timeline') else 0
        if t_end < t_start:
            t_start, t_end = t_end, t_start

        start_str = self.event_player.timeline._format_ms(t_start)
        end_str = self.event_player.timeline._format_ms(t_end)
        clean_category = current_type.split(' ')[0]

        new_evt = {
            "start": t_start, "end": t_end,
            "title": current_value,
            "type": "custom_event",
            "zone": self._zone_index_for_event_type(current_type),
            "single_frame": False,
            "comment": "",
            "_json_key": self._get_json_key_from_label(current_type),
            "_event_uid": self._generate_event_uid()
        }
        self.event_player.timeline.events.append(new_evt)
        self.event_player.timeline.update()

        animal_sound = _ANIMAL_SOUND_MAP.get(current_value.strip().lower())
        if animal_sound:
            get_sound_service().play(animal_sound)

        if hasattr(self, 'tree_captures') and self.tree_captures:
            tree_item = QtWidgets.QTreeWidgetItem(
                [start_str, end_str, clean_category, current_value, ""]
            )
            tree_item.setFlags(tree_item.flags() | QtCore.Qt.ItemFlag.ItemIsEditable)
            tree_item.setForeground(0, QtGui.QBrush(self._zone_color(new_evt["zone"])))
            tree_item.setForeground(3, QtGui.QBrush(self._zone_color(new_evt["zone"])))
            self._insert_tree_item_sorted(tree_item)

        self.save_event_to_json(new_evt, current_type)
        tree_item = self.tree_captures.topLevelItem(self.tree_captures.topLevelItemCount() - 1)
        self._undo_stack.append({"event_dict": new_evt, "tree_item": tree_item})
        self.capture_start_time = None
        # Réinitialiser le bouton actif
        if hasattr(self, '_active_event_btn') and self._active_event_btn:
            s = self._active_event_btn.property("_zone_s") or self._ZONE_STYLES[0]
            self._apply_evt_btn_style(self._active_event_btn, s, "normal")
            self._active_event_btn = None

    def _saisir_ardoise(self):
        """Capture un événement ardoise ponctuel à la position courante du lecteur."""
        if not self.current_video_path or not self.current_json_path:
            return
        if not hasattr(self, 'event_player') or self.event_player is None:
            return
        value = "ardoise" if self.current_language == 'fr' else "slate"
        deploy_label = self._get_label_from_json_key("events_motor")
        pos_ms = self.event_player.timeline.get_current_position() if hasattr(self.event_player, 'timeline') else 0
        time_str = self.event_player.timeline._format_ms(pos_ms) if hasattr(self.event_player, 'timeline') else "00:00:00"
        new_evt = {
            "start": pos_ms, "end": pos_ms,
            "title": f"Pic: {value}",
            "type": "custom_event",
            "zone": 0,
            "single_frame": True,
            "comment": "",
            "_json_key": "events_motor",
            "_event_uid": self._generate_event_uid()
        }
        self.event_player.timeline.events.append(new_evt)
        self.event_player.timeline.update()
        if hasattr(self, 'tree_captures') and self.tree_captures:
            clean_cat = deploy_label.split(' ')[0]
            tree_item = QtWidgets.QTreeWidgetItem(
                [time_str, "-", clean_cat, value, ""]
            )
            tree_item.setFlags(tree_item.flags() | QtCore.Qt.ItemFlag.ItemIsEditable)
            tree_item.setForeground(0, QtGui.QBrush(self._zone_color(new_evt["zone"])))
            tree_item.setForeground(3, QtGui.QBrush(self._zone_color(new_evt["zone"])))
            self._insert_tree_item_sorted(tree_item)
        self.save_event_to_json(new_evt, deploy_label)

    def _saisir_debut_annotation(self):
        """Capture le début d'annotation à la position courante."""
        self._capture_annotation_timecode(
            "timecode_debut",
            self.translate("Début annotation", "Annotation start"),
            getattr(self, '_btn_debut_annotation', None)
        )

    def _saisir_fin_annotation(self):
        """Capture la fin d'annotation à la position courante."""
        self._capture_annotation_timecode(
            "timecode_end",
            self.translate("Fin annotation", "Annotation end"),
            getattr(self, '_btn_fin_annotation', None)
        )

    def _capture_annotation_timecode(self, field_key: str, label: str, btn=None):
        """Capture le timecode courant comme borne d'annotation (timecode_debut / timecode_end).

        Sauvegarde dans video_observation.<field_key> (champ scalaire) et ajoute un marqueur
        bleu sur la timeline (type timecode_marker), comme Atterrissage/Décollage.
        """
        if not self.current_json_path or not os.path.isfile(self.current_json_path):
            return
        if not hasattr(self, 'event_player') or not self.event_player:
            return
        if hasattr(self.event_player, 'timeline'):
            already = any(e.get("_json_key") == field_key for e in self.event_player.timeline.events)
            if already:
                reply = QtWidgets.QMessageBox.question(
                    self.page,
                    self.translate("Écraser ?", "Overwrite?"),
                    self.translate(
                        f"Un {label} est déjà enregistré. Voulez-vous le remplacer ?",
                        f"A {label} is already set. Replace it?"
                    ),
                    QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                )
                if reply != QtWidgets.QMessageBox.StandardButton.Yes:
                    return
        pos_ms = self.event_player.timeline.get_current_position() if hasattr(self.event_player, 'timeline') else 0
        h = int(pos_ms // 3600000)
        m = int((pos_ms % 3600000) // 60000)
        s = int((pos_ms % 60000) // 1000)
        timecode = f"{h:02d}:{m:02d}:{s:02d}"
        try:
            with open(self.current_json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            obs = data.setdefault("video_observation", {})
            obs.setdefault(field_key, {})["value"] = timecode
            print(f"[TEMP_JSON] {os.path.basename(self.current_json_path)} ← video_observation.{field_key} = {timecode!r}")
            with open(self.current_json_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=4, ensure_ascii=False)
            if hasattr(self, 'event_player') and getattr(self.event_player, 'timeline', None):
                tl = self.event_player.timeline
                tl.events = [e for e in tl.events if e.get("_json_key") != field_key]
                tl.events.append({
                    "start": pos_ms, "end": pos_ms,
                    "title": label,
                    "type": "timecode_marker",
                    "zone": 0,
                    "_json_key": field_key,
                })
                tl.update()
            if hasattr(self, 'tree_captures') and self.tree_captures:
                for i in range(self.tree_captures.topLevelItemCount() - 1, -1, -1):
                    it = self.tree_captures.topLevelItem(i)
                    if it.text(3) == label:
                        self.tree_captures.takeTopLevelItem(i)
                txt_tc = self.event_player.timeline._format_ms(pos_ms) \
                         if hasattr(self.event_player, 'timeline') else timecode
                tree_item = QtWidgets.QTreeWidgetItem([txt_tc, "-", "Annotation", label, ""])
                tree_item.setFlags(tree_item.flags() | QtCore.Qt.ItemFlag.ItemIsEditable)
                tree_item.setForeground(0, QtGui.QBrush(self._zone_color(0)))
                tree_item.setForeground(3, QtGui.QBrush(self._zone_color(0)))
                self._insert_tree_item_sorted(tree_item)
            if btn is not None:
                orig_text = btn.text()
                btn.setText(f"✓ {timecode}")
                QtCore.QTimer.singleShot(2000, lambda b=btn, t=orig_text: b.setText(t))
                s_dep = self._ZONE_STYLES[0]
                self._apply_evt_btn_style(btn, s_dep, "selected")
                QtCore.QTimer.singleShot(600, lambda b=btn, sd=s_dep: self._apply_evt_btn_style(b, sd, "normal"))
            if self._on_events_changed:
                self._on_events_changed()
        except Exception as e:
            print(f"[EVENTS] Erreur capture annotation {field_key} : {e}")

    # --- Video selection ---

    def on_video_selected(self, index: QtCore.QModelIndex):
        """Charge la vidéo sélectionnée, reconstruit la timeline avec les événements JSON et moteur."""
        original_index = self.proxy_model.mapToSource(index)
        item = self.video_model.itemFromIndex(original_index.siblingAtColumn(0))
        if not item or not item.data(QtCore.Qt.ItemDataRole.UserRole):
            return

        # Annuler toute détection en cours avant de changer de vidéo
        self._abort_motor_detection_worker()

        self.current_video_path = item.data(QtCore.Qt.ItemDataRole.UserRole)
        video_dir = os.path.dirname(self.current_video_path)
        self.current_json_path = resolve_video_json_path(self._working_dir, self.current_video_path)
        self._undo_stack.clear()  # nouvelle vidéo → pile undo réinitialisée
        self._update_event_buttons_enabled(False)  # désactivés jusqu'à pos > 0
        if self._on_video_focused:
            self._on_video_focused(item.text())

        is_stereo, video_to_load = check_stereo_status(self.current_video_path)

        if hasattr(self, 'tree_captures') and self.tree_captures:
            self.tree_captures.blockSignals(True)
            self.tree_captures.clear()

        self.capture_start_time = None
        self._selected_type = ""
        self._selected_value = ""
        if hasattr(self, '_active_event_btn') and self._active_event_btn:
            s = self._active_event_btn.property("_zone_s") or self._ZONE_STYLES[0]
            self._apply_evt_btn_style(self._active_event_btn, s, "normal")
            self._active_event_btn = None
        if hasattr(self, 'btn_finir'):
            self.btn_finir.setVisible(False)
        if getattr(self, '_btn_debut_annotation', None):
            self._btn_debut_annotation.setEnabled(True)
        if getattr(self, '_btn_fin_annotation', None):
            self._btn_fin_annotation.setEnabled(True)

        self.charger_evenements_du_json()
        self._nettoyer_json_misplaced_events()
        self._update_export_button_state()
        self._load_evt_comment()
        self._load_viame_fields()

        video_fps = 25.0
        if os.path.exists(self.current_video_path):
            try:
                cap = cv2.VideoCapture(self.current_video_path)
                video_fps = cap.get(cv2.CAP_PROP_FPS)
                if video_fps <= 0:
                    video_fps = 25.0
                cap.release()
            except Exception:
                video_fps = 25.0

        timeline_events = []
        self._thumb_bulkload = True
        self._thumb_queue = []

        if self.current_json_path and os.path.exists(self.current_json_path):
            try:
                with open(self.current_json_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                video_obs = data.get("video_observation", {})
                fps = video_fps
                frame_tolerance = max(1, int(fps * 0.25))

                for json_key in ["events_motor", "events_animal", "events_interesting_images"]:
                    # Rétro-compat : lire events_deployment si events_motor absent
                    raw = video_obs.get(json_key) or (video_obs.get("events_deployment") if json_key == "events_motor" else None)
                    if not isinstance(raw, list) or not raw:
                        continue
                    # events_motor : tableau plat (nouveau) ou wrapper values (ancien events_deployment)
                    if json_key == "events_motor":
                        first = raw[0] if raw else {}
                        if isinstance(first, dict) and "values" in first:
                            # ancien format events_deployment
                            old_vals = first.get("values", [])
                            values_list = [
                                {"frame_number": v.get("frame_number_start", 0),
                                 "description_fr": v.get("value", ""),
                                 "event_id": v.get("event_id"),
                                 "comment": v.get("comment", "")}
                                for v in old_vals if isinstance(v, dict)
                            ]
                        else:
                            # Exclure : placeholder template (event_id ET frame_number tous les deux null)
                            # ET entrées corrompues à t=0 (start_ms=0 ET frame_number=0)
                            values_list = [
                                v for v in raw
                                if isinstance(v, dict)
                                and (v.get("event_id") is not None or v.get("frame_number") is not None)
                                and not (int(v.get("start_ms") or 0) == 0 and int(v.get("frame_number") or 0) == 0)
                            ]
                    else:
                        values_list = raw[0].get("values", []) if isinstance(raw[0], dict) else []
                    category_name = self._get_label_from_json_key(json_key)

                    for val in values_list:
                        if json_key == "events_motor":
                            frame_start = val.get("frame_number", 0)
                            frame_end = frame_start
                        else:
                            frame_start = val.get("frame_number_start", 0)
                            frame_end = val.get("frame_number_end", 0)
                        # events_motor utilise description_fr comme label
                        if json_key == "events_motor":
                            value = val.get("description_fr") or val.get("value", "rotation")
                        else:
                            value = val.get("value", "")
                        json_comment = val.get("comment", "")

                        if json_key == "events_motor":
                            # Priorité : start_ms (ms bruts, précis) > time_code > frame_number
                            # Évite tout problème de conversion fps (OpenCV vs valeur stockée)
                            if "start_ms" in val:
                                start_ms = int(val["start_ms"])
                            else:
                                tc = val.get("time_code", "")
                                try:
                                    tc_clean = tc.split(".")[0]  # enlever .mmm si présent
                                    parts = tc_clean.split(":")
                                    start_ms = (int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])) * 1000
                                except Exception:
                                    start_ms = int(((frame_start - 1) / fps) * 1000) if frame_start and fps else 0
                            end_ms = start_ms
                        else:
                            start_ms = int(((frame_start - 1) / fps) * 1000) if frame_start and fps else 0
                            end_ms = int(((frame_end - 1) / fps) * 1000) if frame_end and fps else 0
                        is_pic = (json_key == "events_interesting_images") or (json_key != "events_motor" and start_ms == end_ms)
                        timeline_title = f"Pic: {value}" if is_pic else value
                        zone_index = self._zone_index_for_event_type(json_key)

                        if json_key == "events_motor":
                            # Toutes les rotations moteur (CSV auto ou manuelles) → barre orange
                            event_dict = {
                                "start": start_ms, "end": start_ms,
                                "title": timeline_title,
                                "type": "rotation_manual",
                                "zone": zone_index,
                                "comment": json_comment,
                                "_json_key": json_key,
                            }
                            if "event_id" in val and val["event_id"]:
                                event_dict["_event_uid"] = val["event_id"]
                            timeline_events.append(event_dict)
                            txt_start = self.event_player.timeline._format_ms(start_ms)
                            if hasattr(self, 'tree_captures') and self.tree_captures:
                                category_name_local = self._get_label_from_json_key(json_key)
                                _ti = QtWidgets.QTreeWidgetItem(
                                    [txt_start, "-", category_name_local, value, json_comment])
                                _ti.setFlags(_ti.flags() | QtCore.Qt.ItemFlag.ItemIsEditable)
                                _ti.setForeground(0, QtGui.QBrush(self._zone_color(zone_index)))
                                _ti.setForeground(3, QtGui.QBrush(self._zone_color(zone_index)))
                                self._insert_tree_item_sorted(_ti)
                            continue

                        is_duplicate = any(
                            e.get("title") == timeline_title
                            and abs(e.get("start", 0) - start_ms) <= (frame_tolerance * 1000 / fps)
                            for e in timeline_events
                        )
                        if not is_duplicate:
                            txt_start = self.event_player.timeline._format_ms(start_ms)
                            txt_end = self.event_player.timeline._format_ms(end_ms) if not is_pic else "-"
                            event_dict = {
                                "start": start_ms, "end": end_ms,
                                "title": timeline_title,
                                "type": "custom_event",
                                "zone": zone_index,
                                "comment": json_comment,
                                "_json_key": json_key
                            }
                            if "event_id" in val and val["event_id"]:
                                event_dict["_event_uid"] = val["event_id"]
                            timeline_events.append(event_dict)

                            if hasattr(self, 'tree_captures') and self.tree_captures:
                                tree_item = QtWidgets.QTreeWidgetItem(
                                    [txt_start, txt_end, category_name, value, json_comment]
                                )
                                tree_item.setFlags(tree_item.flags() | QtCore.Qt.ItemFlag.ItemIsEditable)
                                tree_item.setForeground(0, QtGui.QBrush(self._zone_color(zone_index)))
                                tree_item.setForeground(3, QtGui.QBrush(self._zone_color(zone_index)))
                                self._insert_tree_item_sorted(tree_item)
                # --- Marqueurs timecode scalaires (atterrissage/décollage + annotation) ---
                _TC_MARKERS = {
                    "timecode_landing":  self.translate("Atterrissage",    "Landing"),
                    "timecode_takeoff":  self.translate("Décollage",       "Takeoff"),
                    "timecode_debut":    self.translate("Début annotation", "Annotation start"),
                    "timecode_end":      self.translate("Fin annotation",   "Annotation end"),
                }
                for tc_key, tc_label in _TC_MARKERS.items():
                    tc_val = (video_obs.get(tc_key) or {}).get("value")
                    if not tc_val:
                        continue
                    try:
                        parts = str(tc_val).split(":")
                        if len(parts) == 3:
                            tc_ms = int(parts[0])*3600000 + int(parts[1])*60000 + int(parts[2])*1000
                        elif len(parts) == 2:
                            tc_ms = int(parts[0])*60000 + int(parts[1])*1000
                        else:
                            continue
                        evt_dict = {
                            "start": tc_ms, "end": tc_ms,
                            "title": tc_label,
                            "type": "timecode_marker",
                            "zone": 0,
                            "_json_key": tc_key,
                        }
                        timeline_events.append(evt_dict)
                        if hasattr(self, 'tree_captures') and self.tree_captures:
                            txt_tc = self.event_player.timeline._format_ms(tc_ms)
                            tree_item = QtWidgets.QTreeWidgetItem(
                                [txt_tc, "-", "Déploiement", tc_label, ""]
                            )
                            tree_item.setFlags(tree_item.flags() | QtCore.Qt.ItemFlag.ItemIsEditable)
                            tree_item.setForeground(0, QtGui.QBrush(QtGui.QColor("#2778A2")))
                            tree_item.setForeground(3, QtGui.QBrush(QtGui.QColor("#2778A2")))
                            self._insert_tree_item_sorted(tree_item)
                    except Exception:
                        pass

            except Exception as e:
                print(f"[EVENTS] JSON Parsing failed: {e}")

        if hasattr(self, 'tree_captures') and self.tree_captures:
            self.tree_captures.blockSignals(False)

        self._thumb_bulkload = False
        self._start_thumb_loader()

        if hasattr(self, 'event_player') and self.event_player:
            self.event_player.load_video_and_events(video_to_load, timeline_events, is_stereo=is_stereo)
            csv_telemetry = find_video_csv(self.current_video_path)
            if os.path.exists(csv_telemetry):
                self.event_player.load_dynamic_metadata(csv_telemetry)
            else:
                self.event_player.df_telemetry = None
                self.event_player.btn_telemetry.setEnabled(False)
                self.event_player.btn_telemetry.setChecked(False)

        if hasattr(self, '_sector_view_active'):
            if self._sector_view_active:
                self._toggle_sector_view()
            csv_system = find_system_event_csv(video_dir)
            has_system = os.path.exists(csv_system) or self._json_has_rotation_events()
            self.btn_toggle_sector_view.setEnabled(has_system)
            if has_system:
                self._load_sector_view(self.current_video_path, csv_system, self.current_json_path)
            else:
                while self._sector_layout.count():
                    item = self._sector_layout.takeAt(0)
                    if item.widget():
                        item.widget().deleteLater()

    # ── Détection atterrissage/décollage en lot ───────────────────────────────

    def _batch_detect_landing_takeoff(self):
        """Lance la détection atterrissage/décollage sur toutes les vidéos de la campagne."""
        total = self.video_model.rowCount()
        if total == 0:
            QtWidgets.QMessageBox.information(
                self.page,
                self.translate("Lot", "Batch"),
                self.translate("Aucune vidéo dans la campagne.", "No video in campaign."))
            return

        # Demander si on écrase les valeurs existantes
        dlg = QtWidgets.QMessageBox(self.page)
        dlg.setWindowTitle(self.translate("Atterrissage/Décollage — lot", "Landing/Take-off — batch"))
        dlg.setText(self.translate(
            f"Traitement de {total} vidéo(s).\n\nQue faire pour les vidéos dont l'atterrissage "
            "et le décollage sont déjà renseignés ?",
            f"Processing {total} video(s).\n\nWhat to do for videos whose landing and take-off "
            "are already set?"))
        btn_skip     = dlg.addButton(self.translate("Conserver", "Keep"), QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        btn_overwrite= dlg.addButton(self.translate("Écraser",   "Overwrite"), QtWidgets.QMessageBox.ButtonRole.DestructiveRole)
        dlg.addButton(self.translate("Annuler", "Cancel"), QtWidgets.QMessageBox.ButtonRole.RejectRole)
        dlg.exec()
        clicked = dlg.clickedButton()
        if clicked is None or clicked is dlg.button(QtWidgets.QMessageBox.StandardButton.NoButton):
            return
        if clicked not in (btn_skip, btn_overwrite):
            return
        overwrite = clicked is btn_overwrite

        video_paths = []
        for row in range(total):
            item = self.video_model.item(row, 0)
            if item:
                vp = item.data(QtCore.Qt.ItemDataRole.UserRole)
                if vp:
                    video_paths.append(str(vp))

        progress_dlg = QtWidgets.QProgressDialog(
            self.translate("Détection en cours…", "Detection in progress…"),
            self.translate("Annuler", "Cancel"),
            0, len(video_paths), self.page)
        progress_dlg.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
        progress_dlg.setMinimumDuration(0)
        progress_dlg.setValue(0)

        if hasattr(self, '_batch_worker') and self._batch_worker and self._batch_worker.isRunning():
            self._batch_worker.requestInterruption()
            self._batch_worker.wait(2000)
        self._batch_worker = _BatchLandingWorker(video_paths, overwrite=overwrite)
        self._batch_worker.progress.connect(lambda done, _t: progress_dlg.setValue(done))
        progress_dlg.canceled.connect(self._batch_worker.requestInterruption)

        def _on_result(processed, skipped, failed, errors):
            progress_dlg.close()
            msg = self.translate(
                f"{processed} vidéo(s) traitée(s), {skipped} ignorée(s), {failed} échec(s).",
                f"{processed} video(s) processed, {skipped} skipped, {failed} failed.")
            if errors:
                detail = "\n".join(f"• {n}: {r}" for n, r in errors[:10])
                msg += f"\n\n{detail}"
            QtWidgets.QMessageBox.information(
                self.page,
                self.translate("Résultat", "Result"),
                msg)
            # Recharger la vidéo courante si son timecode a pu changer
            if self.current_video_path:
                self.charger_evenements_du_json()
                self._refresh_timecode_markers_on_timeline()
            if self._on_events_changed:
                self._on_events_changed()

        self._batch_worker.result.connect(_on_result)
        self._batch_worker.start()

    # ── Visionneur de secteurs ────────────────────────────────────────────────

    def _toggle_sector_view(self):
        """Alterne entre le lecteur vidéo et la vue des secteurs."""
        self._sector_view_active = not self._sector_view_active
        self.event_player.setVisible(not self._sector_view_active)
        self._sector_scroll.setVisible(self._sector_view_active)
        self.btn_toggle_sector_view.setText(
            self.translate("🎬 Lecteur", "🎬 Player") if self._sector_view_active
            else self.translate("📷 Vue des secteurs", "📷 Sector view")
        )
        if self._sector_view_active:
            self.event_player.pause()
            # Recharger si des événements ont changé pendant que la vue était cachée
            if getattr(self, '_sector_dirty', True):
                csv_system = ""
                if self.current_video_path:
                    csv_system = find_system_event_csv(os.path.dirname(self.current_video_path))
                self._load_sector_view(self.current_video_path, csv_system, self.current_json_path,
                                       skip_csv_fallback=False)
                self._sector_dirty = False

    def _json_has_rotation_events(self) -> bool:
        """Vrai si le JSON courant contient au moins un événement moteur de type rotation."""
        if not self.current_json_path or not os.path.isfile(self.current_json_path):
            return False
        try:
            with open(self.current_json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            entries = data.get("video_observation", {}).get("events_motor") or []
            return any(
                self._is_rotation_motor_label(e.get("description_fr", ""))
                for e in entries if isinstance(e, dict)
            )
        except Exception:
            return False

    def _refresh_sector_view_if_active(self) -> None:
        """Recharge la sector view (si visible) et met à jour l'état du bouton."""
        if not hasattr(self, '_sector_view_active'):
            return
        csv_system = ""
        if self.current_video_path:
            csv_system = find_system_event_csv(os.path.dirname(self.current_video_path))
        has_json   = self._json_has_rotation_events()
        has_csv    = os.path.exists(csv_system)
        has_events = has_csv or has_json
        print(f"[SECTOR] refresh — vidéo={os.path.basename(self.current_video_path or '')} "
              f"json_events={has_json} csv={has_csv} active={self._sector_view_active}")
        self.btn_toggle_sector_view.setEnabled(has_events)
        if self._sector_view_active:
            self._load_sector_view(self.current_video_path, csv_system, self.current_json_path,
                                   skip_csv_fallback=True)
        else:
            self._sector_dirty = True

    def _load_sector_view(self, video_path: str, csv_path: str, json_path: str = None,
                          skip_csv_fallback: bool = False):
        """Construit la grille de photos de rotation moteur (même logique que Validation)."""
        while self._sector_layout.count():
            item = self._sector_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._sector_pixmaps.clear()
        self._sector_slot_labels.clear()

        if self._sector_worker and self._sector_worker.isRunning():
            self._sector_worker.requestInterruption()
            self._sector_worker.wait(400)

        try:
            motor_events = []
            source = "aucune"
            _json_has_motor_key = False  # True si le JSON possède la clé events_motor → pas de fallback CSV
            if json_path and os.path.isfile(json_path):
                with open(json_path, 'r', encoding='utf-8') as _f:
                    _jdata = json.load(_f)
                import re as _re
                _fps_sv = self._get_video_fps() or 25.0
                _raw_motor = _jdata.get("video_observation", {}).get("events_motor")
                _json_has_motor_key = _raw_motor is not None
                for _entry in (_raw_motor or []):
                    if not isinstance(_entry, dict):
                        continue
                    _desc = _entry.get("description_fr", "")
                    # Exclure atterrissage, décollage et balises non-rotation
                    if not self._is_rotation_motor_label(_desc):
                        continue
                    if "start_ms" in _entry:
                        _ms = int(_entry["start_ms"])
                    else:
                        _tc = _entry.get("time_code", "")
                        try:
                            _p = _tc.split(".")[0].split(":")
                            _ms = (int(_p[0]) * 3600 + int(_p[1]) * 60 + int(_p[2])) * 1000
                        except Exception:
                            _fn = _entry.get("frame_number", 0)
                            _ms = int((_fn / _fps_sv) * 1000) if _fn else 0
                    _m = _re.search(r'\((\d+)°\)', _desc)
                    _angle = int(_m.group(1)) if _m else 0
                    _etype = "rotation_360°" if _angle == 360 else f"rotation_{_angle}°"
                    motor_events.append({
                        "timestamp": _ms / 1000.0,
                        "angle": _angle,
                        "type": _etype,
                        "start": _ms,
                    })
                if motor_events:
                    motor_events.sort(key=lambda e: e["timestamp"])
                    source = "JSON"
            # Fallback CSV uniquement si le JSON n'a pas de clé events_motor du tout
            if not motor_events and not skip_csv_fallback and not _json_has_motor_key:
                motor_events = get_motor_stable_timestamps(csv_path, delay=6.0)
                if motor_events:
                    source = "CSV"
            print(f"[SECTOR] _load_sector_view — source={source} "
                  f"n_events={len(motor_events)} skip_csv={skip_csv_fallback} "
                  f"vidéo={os.path.basename(video_path or '')}")
            if not motor_events:
                print("[SECTOR] aucun événement moteur → miniature au milieu de la vidéo")
                import cv2 as _cv2
                _cap = _cv2.VideoCapture(str(video_path))
                _total_f = _cap.get(_cv2.CAP_PROP_FRAME_COUNT)
                _fps_cap = _cap.get(_cv2.CAP_PROP_FPS) or 25.0
                _cap.release()
                _mid_sec = (_total_f / _fps_cap) / 2.0 if _total_f > 0 else 0.0
                print(f"[SECTOR] durée={_total_f/_fps_cap:.1f}s → miniature à {_mid_sec:.1f}s")

                _frame_no_rot = QtWidgets.QFrame()
                _frame_no_rot.setFixedHeight(230)
                _frame_no_rot.setStyleSheet(
                    "background-color: #20415d; border-radius: 8px; border: 1px solid #3d3d3d;")
                _hbox_nr = QtWidgets.QHBoxLayout(_frame_no_rot)
                _hbox_nr.setContentsMargins(15, 10, 15, 10)
                _hbox_nr.setSpacing(15)

                _w_photo_nr = QtWidgets.QFrame()
                _w_photo_nr.setFixedSize(240, 180)
                _w_photo_nr.setStyleSheet(
                    "background-color: #111a24; border-radius: 6px; border: 1px solid #555555;")
                _ph_layout_nr = QtWidgets.QVBoxLayout(_w_photo_nr)
                _ph_layout_nr.setContentsMargins(0, 0, 0, 0)
                _ph_layout_nr.addStretch()

                self._sector_pixmaps.append(None)
                self._sector_slot_labels[0] = (_w_photo_nr, 0, _mid_sec)
                _hbox_nr.addWidget(_w_photo_nr)
                _hbox_nr.addStretch()
                self._sector_layout.addWidget(_frame_no_rot)
                self._sector_layout.addStretch()

                self._sector_worker = _CameraFrameWorker([(0, video_path, _mid_sec)])
                self._sector_worker.frame_ready.connect(self._on_sector_frame_ready)
                self._sector_worker.start()
                return

            tasks = []
            slot_id = 0
            rotation_groups = [motor_events[i:i + 6] for i in range(0, len(motor_events), 6)]

            for g_idx, rotation_events in enumerate(rotation_groups):
                frame_rotation = QtWidgets.QFrame()
                frame_rotation.setFixedHeight(230)
                frame_rotation.setStyleSheet(
                    "background-color: #20415d; border-radius: 8px; border: 1px solid #3d3d3d;")
                hbox = QtWidgets.QHBoxLayout(frame_rotation)
                hbox.setContentsMargins(15, 10, 15, 10)
                hbox.setSpacing(15)

                # Intervalle moyen entre évènements (pour extrapoler le dernier)
                _ts_list = [e["timestamp"] for e in rotation_events]
                if len(_ts_list) >= 2:
                    _avg_interval = (_ts_list[-1] - _ts_list[0]) / (len(_ts_list) - 1)
                else:
                    _avg_interval = 6.0

                # PTS du player (cam G) pour conversion timecode → index de frame précis
                _pts_L = getattr(self.event_player, '_pts_L', None) or []

                for idx, evt in enumerate(rotation_events):
                    ts, angle, evt_type = evt["timestamp"], evt["angle"], evt["type"]
                    start_s = evt.get("start", int(ts * 1000)) / 1000.0
                    mid_ts  = start_s + 10.0   # début de rotation + 10 s
                    target_ms = mid_ts * 1000.0

                    if _pts_L:
                        # Index exact via la liste PTS du player (même logique que le curseur)
                        frame_idx = self.event_player._find_pts_index(_pts_L, target_ms)
                        display_s = _pts_L[frame_idx] / 1000.0
                    else:
                        # Fallback : index théorique depuis le FPS natif
                        _fps = getattr(self.event_player, '_fps', None) or 25.0
                        frame_idx = int(target_ms * _fps / 1000.0)
                        display_s = mid_ts
                    print(f"[SECTOR] slot={slot_id} +10s={mid_ts:.3f}s → frame={frame_idx} ({display_s:.3f}s)")

                    w_photo = QtWidgets.QFrame()
                    w_photo.setFixedSize(240, 180)
                    w_photo.setStyleSheet(
                        "background-color: #111a24; border-radius: 6px; border: 1px solid #555555;")
                    ph_layout = QtWidgets.QVBoxLayout(w_photo)
                    ph_layout.setContentsMargins(0, 0, 0, 0)

                    self._sector_pixmaps.append(None)
                    self._sector_slot_labels[slot_id] = (w_photo, angle, display_s)
                    tasks.append((slot_id, video_path, frame_idx))   # int → extract_frame_at_index
                    slot_id += 1
                    hbox.addWidget(w_photo)

                if len(rotation_events) < 6:
                    for _ in range(6 - len(rotation_events)):
                        hbox.addSpacing(240)
                hbox.addStretch()
                self._sector_layout.addWidget(frame_rotation)

            self._sector_layout.addStretch()

            # Barre de progression miniatures
            self._sector_loaded_count = 0
            self._sector_total_tasks  = len(tasks)
            if tasks:
                self._sector_progress_lbl = QtWidgets.QLabel(
                    self.translate(
                        f"Chargement des miniatures : 0 / {len(tasks)}",
                        f"Loading thumbnails: 0 / {len(tasks)}",
                    )
                )
                self._sector_progress_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
                self._sector_progress_lbl.setStyleSheet(
                    "color: #5a7a8a; font-size: 11px; padding: 6px 0;"
                )
                self._sector_layout.insertWidget(0, self._sector_progress_lbl)

                self._sector_worker = _CameraFrameWorker(tasks)
                self._sector_worker.frame_ready.connect(self._on_sector_frame_ready)
                self._sector_worker.start()
            print(f"[SECTOR] {len(tasks)} miniatures à extraire lancées")
        except Exception as e:
            import traceback
            print(f"[SECTOR] Erreur _load_sector_view : {e}")
            traceback.print_exc()

    def _on_sector_frame_ready(self, slot_id: int, frame_data):
        """Remplace le placeholder par la frame extraite."""
        if slot_id not in self._sector_slot_labels:
            return

        # frame_data None = échec d'extraction → masquer le cadre entièrement
        if frame_data is None:
            w_photo, _angle, _ts = self._sector_slot_labels[slot_id]
            w_photo.hide()
            # Mise à jour progression même en cas d'échec
            self._sector_loaded_count = getattr(self, '_sector_loaded_count', 0) + 1
            total = getattr(self, '_sector_total_tasks', 0)
            lbl_prog = getattr(self, '_sector_progress_lbl', None)
            if lbl_prog is not None:
                if self._sector_loaded_count >= total:
                    lbl_prog.hide()
                else:
                    lbl_prog.setText(self.translate(
                        f"Chargement des miniatures : {self._sector_loaded_count} / {total}",
                        f"Loading thumbnails: {self._sector_loaded_count} / {total}",
                    ))
            return

        # Mise à jour de la barre de progression
        self._sector_loaded_count = getattr(self, '_sector_loaded_count', 0) + 1
        total = getattr(self, '_sector_total_tasks', 0)
        lbl_prog = getattr(self, '_sector_progress_lbl', None)
        if lbl_prog is not None:
            if self._sector_loaded_count >= total:
                lbl_prog.hide()
            else:
                lbl_prog.setText(self.translate(
                    f"Chargement des miniatures : {self._sector_loaded_count} / {total}",
                    f"Loading thumbnails: {self._sector_loaded_count} / {total}",
                ))

        w_photo, angle, ts = self._sector_slot_labels[slot_id]

        h_f, w_f, ch = frame_data.shape
        q_img = QtGui.QImage(frame_data.tobytes(), w_f, h_f, ch * w_f, QtGui.QImage.Format.Format_RGB888)
        pixmap = QtGui.QPixmap.fromImage(q_img)
        self._sector_pixmaps[slot_id] = pixmap

        layout = w_photo.layout()
        if layout is None:
            layout = QtWidgets.QVBoxLayout(w_photo)
            layout.setContentsMargins(0, 0, 0, 0)
        else:
            while layout.count():
                item = layout.takeAt(0)
                if item.widget():
                    item.widget().deleteLater()

        lbl = QtWidgets.QLabel(w_photo)
        lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        lbl.setPixmap(pixmap.scaled(
            w_photo.size(),
            QtCore.Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            QtCore.Qt.TransformationMode.SmoothTransformation,
        ))
        layout.addWidget(lbl)

        minutes  = int(ts // 60)
        seconds_i = int(ts % 60)
        fh   = w_photo.height()

        time_lbl = QtWidgets.QLabel(f" {minutes:02d}:{seconds_i:02d} ", w_photo)
        time_lbl.setStyleSheet(
            "background-color: rgba(0,0,0,160); color: #aaddff;"
            " border-radius: 3px; font-size: 9px;")
        time_lbl.adjustSize()
        time_lbl.move(5, fh - time_lbl.height() - 5)
        time_lbl.raise_()
        time_lbl.show()

        # Clic → plein écran avec navigation ← →
        for target in (w_photo, lbl):
            target.mousePressEvent = lambda _e, i=slot_id: self._show_fullscreen_sector(i)
            target.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)

    def _show_fullscreen_sector(self, idx: int = 0):
        """Affiche une miniature de la sector view en plein écran avec navigation ← → et Échap."""
        valid = [(i, p) for i, p in enumerate(self._sector_pixmaps) if p is not None]
        if not valid:
            return

        cur = 0
        for j, (orig_i, _) in enumerate(valid):
            if orig_i >= idx:
                cur = j
                break

        parent_widget = getattr(self, 'page', None) or getattr(self, 'widget', None)
        dlg = QtWidgets.QDialog(parent_widget)
        dlg.setWindowFlags(
            QtCore.Qt.WindowType.Window |
            QtCore.Qt.WindowType.FramelessWindowHint
        )
        dlg.setStyleSheet("background-color: black;")
        dlg.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose)

        outer = QtWidgets.QVBoxLayout(dlg)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        lbl_img = QtWidgets.QLabel()
        lbl_img.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        lbl_img.setStyleSheet("background-color: black;")
        lbl_img._src_pix = None
        outer.addWidget(lbl_img, 1)

        bar = QtWidgets.QWidget()
        bar.setFixedHeight(44)
        bar.setStyleSheet("background-color: rgba(0,0,0,180);")
        bar_layout = QtWidgets.QHBoxLayout(bar)
        bar_layout.setContentsMargins(16, 0, 16, 0)
        bar_layout.setSpacing(12)

        _btn_style = (
            "QPushButton{background:rgba(255,255,255,15);color:white;"
            "border:1px solid rgba(255,255,255,40);border-radius:5px;"
            "font-size:16px;font-weight:bold;padding:4px 14px;}"
            "QPushButton:hover{background:rgba(255,255,255,35);}"
            "QPushButton:disabled{color:rgba(255,255,255,30);border-color:rgba(255,255,255,15);}"
        )

        btn_prev = QtWidgets.QPushButton("←")
        btn_prev.setFixedSize(48, 32)
        btn_prev.setStyleSheet(_btn_style)

        lbl_counter = QtWidgets.QLabel()
        lbl_counter.setStyleSheet(
            "color:rgba(255,255,255,160);font-size:12px;background:transparent;")
        lbl_counter.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)

        btn_next = QtWidgets.QPushButton("→")
        btn_next.setFixedSize(48, 32)
        btn_next.setStyleSheet(_btn_style)

        hint = QtWidgets.QLabel(self.translate(
            "Échap pour fermer  |  ← →  pour naviguer",
            "Escape to close  |  ← →  to navigate"))
        hint.setStyleSheet(
            "color:rgba(255,255,255,60);font-size:10px;background:transparent;")

        btn_close = QtWidgets.QPushButton("✕")
        btn_close.setFixedSize(32, 32)
        btn_close.setStyleSheet(_btn_style)
        btn_close.clicked.connect(dlg.close)

        bar_layout.addWidget(btn_prev)
        bar_layout.addWidget(lbl_counter)
        bar_layout.addWidget(btn_next)
        bar_layout.addStretch()
        bar_layout.addWidget(hint)
        bar_layout.addWidget(btn_close)
        outer.addWidget(bar)

        state = {"cur": cur}

        def _show(j):
            j = max(0, min(j, len(valid) - 1))
            state["cur"] = j
            _, pix = valid[j]
            lbl_img._src_pix = pix
            sz = lbl_img.size()
            screen = QtWidgets.QApplication.primaryScreen().availableSize()
            if not sz.isValid() or sz.isEmpty():
                sz = QtCore.QSize(screen.width(), screen.height() - 44)
            scaled = pix.scaled(
                sz,
                QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                QtCore.Qt.TransformationMode.SmoothTransformation,
            )
            lbl_img.setPixmap(scaled)
            lbl_counter.setText(f"{j + 1} / {len(valid)}")
            btn_prev.setEnabled(j > 0)
            btn_next.setEnabled(j < len(valid) - 1)

        def _on_resize(event):
            if lbl_img._src_pix:
                _show(state["cur"])
            QtWidgets.QLabel.resizeEvent(lbl_img, event)

        lbl_img.resizeEvent = _on_resize
        btn_prev.clicked.connect(lambda: _show(state["cur"] - 1))
        btn_next.clicked.connect(lambda: _show(state["cur"] + 1))

        def _key(event):
            k = event.key()
            if k == QtCore.Qt.Key.Key_Escape:
                dlg.close()
            elif k == QtCore.Qt.Key.Key_Left:
                _show(state["cur"] - 1)
            elif k == QtCore.Qt.Key.Key_Right:
                _show(state["cur"] + 1)

        dlg.keyPressEvent = _key
        _show(state["cur"])
        dlg.showFullScreen()
        dlg.setFocus()

    def charger_evenements_du_json(self):
        """Lit le JSON vidéo courant, construit event_dictionary et reconstruit les boutons."""
        self.event_dictionary.clear()
        self.combo_type_event.blockSignals(True)
        self.combo_type_event.clear()
        if self.current_json_path and os.path.exists(self.current_json_path):
            try:
                with open(self.current_json_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                self._build_event_categories_from_json(data)
                if self.event_dictionary:
                    self.combo_type_event.addItems(list(self.event_dictionary.keys()))
                    self.on_event_type_changed(self.combo_type_event.currentText())
            except Exception as e:
                print(f"[ERROR] Failed to read JSON event schema: {e}")
        self.combo_type_event.blockSignals(False)
        self._rebuild_event_buttons()

    def _refresh_timecode_markers_on_timeline(self):
        """Relit les timecodes atterrissage/décollage du JSON courant et met à jour les marqueurs visuels."""
        if not self.current_json_path or not os.path.exists(self.current_json_path):
            return
        if not hasattr(self, 'event_player') or not getattr(self.event_player, 'timeline', None):
            return
        try:
            with open(self.current_json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception:
            return
        video_obs = data.get("video_observation", {})
        tl = self.event_player.timeline
        _TC_MARKERS = {
            "timecode_landing": self.translate("Atterrissage",    "Landing"),
            "timecode_takeoff": self.translate("Décollage",       "Takeoff"),
            "timecode_debut":   self.translate("Début annotation", "Annotation start"),
            "timecode_end":     self.translate("Fin annotation",   "Annotation end"),
        }
        for tc_key, tc_label in _TC_MARKERS.items():
            tc_val = (video_obs.get(tc_key) or {}).get("value")
            tl.events = [e for e in tl.events if e.get("_json_key") != tc_key]
            if not tc_val:
                continue
            try:
                parts = str(tc_val).split(":")
                if len(parts) == 3:
                    tc_ms = int(parts[0])*3600000 + int(parts[1])*60000 + int(parts[2])*1000
                elif len(parts) == 2:
                    tc_ms = int(parts[0])*60000 + int(parts[1])*1000
                else:
                    continue
                tl.events.append({
                    "start": tc_ms, "end": tc_ms,
                    "title": tc_label,
                    "type": "timecode_marker",
                    "zone": 0,
                    "_json_key": tc_key,
                })
            except Exception:
                pass
        tl.update()

    # --- JSON persistence ---

    _NON_ROTATION_MOTOR_KEYWORDS = frozenset([
        "atterrissage", "atterissage", "décollage", "decollage",
        "landing", "takeoff", "debut_analyse", "fin_analyse",
        "analysis_start", "analysis_end",
    ])

    @staticmethod
    def _is_rotation_motor_label(label: str) -> bool:
        """Vrai si le label correspond à une rotation moteur (pas atterrissage/décollage/etc.)."""
        low = (label or "").strip().lower()
        return low not in EvenementsController._NON_ROTATION_MOTOR_KEYWORDS and bool(low)

    def _recalculate_motor_rotation_angles(self, flat_list: list, fps: float) -> None:
        """Recalcule les angles de toutes les rotations dans flat_list (trié par frame_number).
        Met à jour description_fr/en, type sur la timeline et labels de l'arbre des captures.
        Modifie flat_list en place."""
        import re as _re
        rotation_events = sorted(
            [v for v in flat_list if self._is_rotation_motor_label(v.get("description_fr", ""))],
            key=lambda v: v.get("frame_number", 0),
        )
        for i, ev in enumerate(rotation_events):
            angle = ((i % 6) + 1) * 60
            rev   = (i // 6) + 1
            ev["description_fr"] = f"Rotation moteur #{rev} ({angle}°)"
            ev["description_en"] = f"Motor rotation #{rev} ({angle}°)"

        tl = getattr(getattr(self, 'event_player', None), 'timeline', None)
        if tl is None:
            return
        tolerance = max(1, int(fps * 0.25))
        for i, ev in enumerate(rotation_events):
            angle    = ((i % 6) + 1) * 60
            new_type = "rotation_360°" if angle == 360 else f"rotation_{angle}°"
            ev_uid   = ev.get("event_id")
            ev_fn    = ev.get("frame_number", 0)
            ev_desc  = ev["description_fr"]
            for tl_evt in tl.events:
                if tl_evt.get("_json_key") != "events_motor":
                    continue
                if ev_uid and tl_evt.get("_event_uid") == ev_uid:
                    tl_evt["type"]  = new_type
                    tl_evt["title"] = f"Pic: {ev_desc}"
                    break
                tl_fn = self._ms_to_frame(tl_evt.get("start", 0), fps)
                if abs(tl_fn - ev_fn) <= tolerance:
                    tl_evt["type"]  = new_type
                    tl_evt["title"] = f"Pic: {ev_desc}"
                    break
        tl.update()
        if hasattr(self, 'tree_captures') and self.tree_captures:
            for tl_evt in tl.events:
                if tl_evt.get("_json_key") != "events_motor":
                    continue
                new_title = tl_evt.get("title", "").replace("Pic: ", "")
                tc_str    = self.event_player.timeline._format_ms(tl_evt.get("start", 0))
                cat_label = self._get_label_from_json_key("events_motor")
                for ti in range(self.tree_captures.topLevelItemCount()):
                    tree_item = self.tree_captures.topLevelItem(ti)
                    if tree_item.text(0) == tc_str and tree_item.text(2) == cat_label:
                        tree_item.setText(3, new_title)
                        break

    def save_event_to_json(self, event_dict: dict, display_type: str):
        """Persiste un événement dans la section video_observation du JSON vidéo courant."""
        if not self.current_json_path or not os.path.exists(self.current_json_path):
            return
        try:
            with open(self.current_json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if "video_observation" not in data:
                data["video_observation"] = {}

            json_key = event_dict.get("_json_key") or self._get_json_key_from_label(display_type)
            title_value = event_dict.get("title", "").replace("Pic: ", "").strip().lower()
            if any(kw in title_value for kw in ["atterrissage", "atterissage", "décollage", "decollage", "landing", "takeoff"]):
                json_key = "events_motor"
                event_dict["_json_key"] = "events_motor"

            fps = self._get_video_fps()
            frame_start = self._ms_to_frame(event_dict["start"], fps)
            frame_end = self._ms_to_frame(event_dict["end"], fps)
            # When drag info is present (Ctrl+drag move), use delete+insert so no stale
            # entry can remain regardless of how UUID/position matching performs.
            is_drag_move = "_pre_drag_start" in event_dict
            pre_drag_start = event_dict.pop("_pre_drag_start", event_dict["start"])
            pre_drag_end = event_dict.pop("_pre_drag_end", event_dict["end"])
            # Enregistrer le déplacement dans la pile undo avant de persister
            if is_drag_move and not getattr(self, '_undo_in_progress', False):
                self._undo_stack.append({
                    "action": "move",
                    "event_dict": event_dict,
                    "old_start": pre_drag_start,
                    "old_end": pre_drag_end,
                    "display_type": display_type,
                })
            search_frame_start = self._ms_to_frame(pre_drag_start, fps)
            event_uid = self._ensure_event_uid(event_dict)
            label = event_dict["title"].replace("Pic: ", "")

            if json_key == "events_motor":
                # Structure plate : tableau direct d'événements instantanés
                data["video_observation"][json_key] = self._strip_events_motor_placeholder(
                    data["video_observation"].get(json_key))
                saved_value = {
                    "event_id": event_uid,
                    "time_code": self._format_ms_safe(event_dict["start"]),
                    "start_ms": int(event_dict["start"]),
                    "frame_number": frame_start,
                    "description_fr": label,
                    "description_en": label,
                    "comment": event_dict.get("comment", "")
                }
                flat_list = data["video_observation"][json_key]
                if is_drag_move:
                    # Delete all stale entries matching this event before inserting
                    tolerance = max(1, int(fps * 0.25))
                    flat_list = [
                        v for v in flat_list
                        if not (
                            v.get("event_id") == event_uid
                            or (v.get("description_fr") == label and abs(v.get("frame_number", 0) - search_frame_start) <= tolerance)
                            or (v.get("description_fr") == label and abs(v.get("frame_number", 0) - frame_start) <= tolerance)
                        )
                    ]
                    flat_list.append(saved_value)
                    flat_list.sort(key=lambda v: v.get("frame_number", 0))
                    data["video_observation"][json_key] = flat_list
                else:
                    existing_index = next((i for i, v in enumerate(flat_list) if v.get("event_id") == event_uid), -1)
                    if existing_index == -1:
                        tolerance = max(1, int(fps * 0.25))
                        existing_index = next(
                            (i for i, v in enumerate(flat_list)
                             if v.get("description_fr") == label and abs(v.get("frame_number", 0) - search_frame_start) <= tolerance),
                            -1
                        )
                    if existing_index != -1:
                        flat_list[existing_index] = saved_value
                    else:
                        flat_list.append(saved_value)
                # Recalculer les angles et rafraîchir la sector view si rotation
                if self._is_rotation_motor_label(label):
                    self._recalculate_motor_rotation_angles(
                        data["video_observation"][json_key], fps
                    )
            else:
                if json_key not in data["video_observation"] or not data["video_observation"][json_key]:
                    data["video_observation"][json_key] = [{"authorized_values_fr": [], "values": []}]
                saved_value = {
                    "event_id": event_uid,
                    "time_code_start": self._format_ms_safe(event_dict["start"]),
                    "time_code_end": self._format_ms_safe(event_dict["end"]),
                    "frame_number_start": frame_start,
                    "frame_number_end": frame_end,
                    "description_fr": None,
                    "description_en": None,
                    "value": label,
                    "comment": event_dict.get("comment", "")
                }
                values_list = data["video_observation"][json_key][0].get("values", [])
                if is_drag_move:
                    # Delete all stale entries matching this event before inserting
                    tolerance = max(1, int(fps * 0.25))
                    values_list = [
                        v for v in values_list
                        if not (
                            v.get("event_id") == event_uid
                            or (v.get("value") == label and abs(v.get("frame_number_start", 0) - search_frame_start) <= tolerance)
                            or (v.get("value") == label and abs(v.get("frame_number_start", 0) - frame_start) <= tolerance)
                        )
                    ]
                    values_list.append(saved_value)
                else:
                    existing_index = next((i for i, v in enumerate(values_list) if v.get("event_id") == event_uid), -1)
                    if existing_index == -1:
                        tolerance = max(1, int(fps * 0.25))
                        existing_index = next(
                            (i for i, v in enumerate(values_list)
                             if v.get("value") == label and abs(v.get("frame_number_start", 0) - search_frame_start) <= tolerance),
                            -1
                        )
                    if existing_index != -1:
                        values_list[existing_index] = saved_value
                    else:
                        values_list.append(saved_value)
                data["video_observation"][json_key][0]["values"] = values_list

            event_dict["_json_key"] = json_key
            print(f"[TEMP_JSON] {os.path.basename(self.current_json_path)} ← {json_key} += {label!r}")
            with open(self.current_json_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=4, ensure_ascii=False)
            if self._on_events_changed:
                self._on_events_changed()
            if json_key == "events_motor" and self._is_rotation_motor_label(label):
                self._refresh_sector_view_if_active()
        except Exception as e:
            print(f"[BACKEND] Exception writing JSON: {e}")

    def delete_event_from_json(self, event_dict: dict):
        """Supprime l'événement correspondant du JSON vidéo courant (tolérance d'un quart de seconde)."""
        if not self.current_json_path or not os.path.exists(self.current_json_path):
            return
        # Cas spécial : marqueurs timecode_landing / timecode_takeoff → remettre à null
        json_key = event_dict.get("_json_key", "")
        if json_key in ("timecode_landing", "timecode_takeoff", "timecode_debut", "timecode_end"):
            try:
                with open(self.current_json_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                obs = data.get("video_observation", {})
                if json_key in obs and isinstance(obs[json_key], dict):
                    obs[json_key]["value"] = None
                print(f"[TEMP_JSON] {os.path.basename(self.current_json_path)} ← video_observation.{json_key} = null")
                with open(self.current_json_path, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=4, ensure_ascii=False)
                if self._on_events_changed:
                    self._on_events_changed()
            except Exception as e:
                print(f"[BACKEND] Error clearing {json_key}: {e}")
            return
        try:
            with open(self.current_json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            video_obs = data.get("video_observation", {})
            target_value = event_dict["title"].replace("Pic: ", "")
            fps = self._get_video_fps()
            target_frame_start = self._ms_to_frame(event_dict["start"], fps)
            tolerance = max(1, int(fps * 0.25))
            for json_key in ["events_motor", "events_animal", "events_interesting_images"]:
                if json_key not in video_obs or not video_obs[json_key]:
                    continue
                if json_key == "events_motor":
                    event_uid = event_dict.get("_event_uid")
                    video_obs[json_key] = [
                        v for v in video_obs[json_key]
                        if not (
                            (event_uid and v.get("event_id") == event_uid)
                            or (not event_uid
                                and v.get("description_fr") == target_value
                                and abs(v.get("frame_number", 0) - target_frame_start) <= tolerance)
                        )
                    ]
                    # Recalculer les angles pour toutes les rotations restantes
                    self._recalculate_motor_rotation_angles(video_obs[json_key], fps)
                else:
                    values_list = video_obs[json_key][0].get("values", [])
                    video_obs[json_key][0]["values"] = [
                        v for v in values_list
                        if not (v.get("value") == target_value
                                and abs(v.get("frame_number_start", 0) - target_frame_start) <= tolerance)
                    ]
            print(f"[TEMP_JSON] {os.path.basename(self.current_json_path)} ← suppression événement {json_key!r}")
            with open(self.current_json_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=4, ensure_ascii=False)
            if self._on_events_changed:
                self._on_events_changed()
            if "events_motor" in video_obs:
                self._refresh_sector_view_if_active()
        except Exception as e:
            print(f"[BACKEND] Error purging event: {e}")

    def refresh_event_list(self, modified_event: dict):
        """Met à jour les timestamps d'un événement dans l'arbre après redimensionnement sur la timeline."""
        if not hasattr(self, 'tree_captures') or self.tree_captures is None:
            return
        self.tree_captures.blockSignals(True)
        target_value = modified_event.get("title", "").replace("Pic: ", "")
        for i in range(self.tree_captures.topLevelItemCount()):
            item = self.tree_captures.topLevelItem(i)
            if item.text(3) == target_value:
                new_start = modified_event.get("start", 0)
                new_end = modified_event.get("end", 0)
                txt_start = self.event_player.timeline._format_ms(new_start)
                txt_end = (self.event_player.timeline._format_ms(new_end)
                           if new_start != new_end and "Pic:" not in modified_event.get("title", "")
                           else "-")
                item.setText(0, txt_start)
                item.setText(1, txt_end)
                self.add_tree_thumbnail(item, new_start)
                break
        self.tree_captures.blockSignals(False)
        self.tree_captures.viewport().update()

        # Les timecode_marker (atterrissage/décollage) sont persistés par _on_timeline_event_moved
        if modified_event.get("type") == "timecode_marker":
            return
        display_type = getattr(self, '_selected_type', '') or self.combo_type_event.currentText()
        if "_json_key" in modified_event:
            display_type = self._get_label_from_json_key(modified_event["_json_key"])
        self.save_event_to_json(modified_event, display_type)

    def on_arbre_item_changed(self, item: QtWidgets.QTreeWidgetItem, column: int):
        """Persiste les éditions directes de l'arbre (type col 2, commentaire col 4) vers le JSON."""
        if column == 2:
            self._move_event_to_category(item, item.text(2))
            return
        if column != 4:
            return
        if not self.current_json_path or not os.path.exists(self.current_json_path):
            return
        target_value = item.text(3)
        new_comment = item.text(4).strip()

        if hasattr(self, 'event_player') and getattr(self.event_player, 'timeline', None):
            for evt in self.event_player.timeline.events:
                if evt.get("title", "").replace("Pic: ", "") == target_value:
                    evt["comment"] = new_comment
                    break

        try:
            with open(self.current_json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            video_obs = data.get("video_observation", {})
            modified = False
            for json_key in ["events_motor", "events_animal", "events_interesting_images"]:
                if json_key not in video_obs or not video_obs[json_key]:
                    continue
                if json_key == "events_motor":
                    items = video_obs[json_key]
                    key_field = "description_fr"
                else:
                    items = video_obs[json_key][0].get("values", [])
                    key_field = "value"
                for val in items:
                    if val.get(key_field) == target_value:
                        val["comment"] = new_comment
                        modified = True
                        break
                if modified:
                    break
            if modified:
                print(f"[TEMP_JSON] {os.path.basename(self.current_json_path)} ← commentaire événement modifié {target_value!r}")
                with open(self.current_json_path, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=4, ensure_ascii=False)
        except Exception as e:
            print(f"[BACKEND] Error editing comment: {e}")

    def _move_event_to_category(self, item: QtWidgets.QTreeWidgetItem, new_label: str):
        """Déplace un événement vers une nouvelle catégorie dans la timeline et le JSON."""
        new_json_key = self._get_json_key_from_label(new_label)
        value = item.text(3)

        if hasattr(self, 'event_player') and getattr(self.event_player, 'timeline', None):
            for evt in self.event_player.timeline.events:
                if evt.get("title", "").replace("Pic: ", "") == value:
                    evt["_json_key"] = new_json_key
                    evt["zone"] = self._zone_index_for_event_type(new_label)
                    self.event_player.timeline.update()
                    break

        if not self.current_json_path or not os.path.exists(self.current_json_path):
            return
        try:
            with open(self.current_json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            video_obs = data.get("video_observation", {})

            moved_entry = None
            for json_key in ["events_motor", "events_animal", "events_interesting_images"]:
                if json_key == new_json_key:
                    continue
                cat = video_obs.get(json_key)
                if not isinstance(cat, list) or not cat:
                    continue
                values = cat[0].get("values", [])
                for i, v in enumerate(values):
                    if v.get("value") == value:
                        moved_entry = values.pop(i)
                        break
                if moved_entry is not None:
                    break

            if moved_entry is not None:
                if new_json_key not in video_obs or not isinstance(video_obs[new_json_key], list) or not video_obs[new_json_key]:
                    video_obs[new_json_key] = [{"authorized_values_fr": [], "values": []}]
                video_obs[new_json_key][0].setdefault("values", []).append(moved_entry)
                data["video_observation"] = video_obs
                print(f"[TEMP_JSON] {os.path.basename(self.current_json_path)} ← événement {value!r} déplacé → {new_json_key!r}")
                with open(self.current_json_path, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=4, ensure_ascii=False)
        except Exception as e:
            print(f"[MOVE CATEGORY] Error: {e}")

    # --- Context menu ---

    def open_context_menu(self, position, emitter):
        """Affiche un menu contextuel Supprimer sur un clic droit dans l'arbre ou la timeline."""
        event_dict = None
        target_tree_item = None

        if emitter == self.tree_captures:
            item = self.tree_captures.itemAt(position)
            if item:
                target_tree_item = item
                title_value = item.text(3)
                for evt in self.event_player.timeline.events:
                    if evt.get("title") == title_value or evt.get("title") == f"Pic: {title_value}":
                        event_dict = evt
                        break
        elif emitter == self.event_player.timeline:
            event_dict = self.event_player.timeline.get_event_at_position(position)
            if event_dict:
                title_value = event_dict.get("title", "").replace("Pic: ", "")
                for i in range(self.tree_captures.topLevelItemCount()):
                    item = self.tree_captures.topLevelItem(i)
                    if item.text(3) == title_value:
                        target_tree_item = item
                        break

        if not event_dict:
            return

        menu = QtWidgets.QMenu(self.page)
        menu.setStyleSheet("""
            QMenu { background-color: #2b2b2b; color: white; border: 1px solid #2778a2; }
            QMenu::item { padding: 6px 20px 6px 20px; }
            QMenu::item:selected { background-color: #20415d; color: #f09624; }
        """)
        delete_action = menu.addAction(self.translate("Supprimer l'événement", "Delete event"))
        chosen_action = menu.exec(emitter.mapToGlobal(position))
        if chosen_action == delete_action:
            self.delete_event_unified(event_dict, target_tree_item)

    def _delete_selected_timeline_event(self):
        """Supprime l'événement sélectionné dans la timeline (touche Suppr)."""
        if not hasattr(self, 'event_player') or self.event_player is None:
            return
        evt = self.event_player.timeline.selected_event_dict
        if evt is None:
            return
        # Retrouver l'item dans le tree correspondant
        title_value = evt.get("title", "").replace("Pic: ", "")
        tree_item = None
        for i in range(self.tree_captures.topLevelItemCount()):
            it = self.tree_captures.topLevelItem(i)
            if it and it.text(3) == title_value:
                tree_item = it
                break
        self.delete_event_unified(evt, tree_item)

    def _delete_selected_tree_event(self):
        """Supprime l'événement sélectionné dans l'arbre via la touche Suppr."""
        if not hasattr(self, 'tree_captures') or self.tree_captures is None:
            return
        items = self.tree_captures.selectedItems()
        if not items:
            return
        item = items[0]
        title_value = item.text(3)
        if not hasattr(self, 'event_player') or self.event_player is None:
            return
        event_dict = None
        for evt in self.event_player.timeline.events:
            if evt.get("title", "").replace("Pic: ", "") == title_value:
                event_dict = evt
                break
        if event_dict is not None:
            self.delete_event_unified(event_dict, item)
        else:
            top_index = self.tree_captures.indexOfTopLevelItem(item)
            if top_index != -1:
                self.tree_captures.takeTopLevelItem(top_index)

    def delete_event_unified(self, event_dict: dict, tree_item: QtWidgets.QTreeWidgetItem):
        """Supprime un événement de la timeline, de l'arbre et du JSON en une seule opération."""
        # Capture pour undo AVANT suppression (sauf si c'est l'undo lui-même qui supprime)
        if not getattr(self, '_undo_in_progress', False):
            display_type = ""
            if "_json_key" in event_dict:
                display_type = self._get_label_from_json_key(event_dict["_json_key"])
            self._undo_stack.append({
                "action": "delete",
                "event_dict": copy.deepcopy(event_dict),
                "display_type": display_type,
            })
        if event_dict in self.event_player.timeline.events:
            self.event_player.timeline.events.remove(event_dict)
            self.event_player.timeline.update()
        if tree_item:
            top_index = self.tree_captures.indexOfTopLevelItem(tree_item)
            if top_index != -1:
                self.tree_captures.takeTopLevelItem(top_index)
        self.delete_event_from_json(event_dict)
        # Retirer les entrées "add" de la pile si la suppression est manuelle
        if not getattr(self, '_undo_in_progress', False):
            self._undo_stack = [
                e for e in self._undo_stack
                if not (e.get("action") == "add" and e["event_dict"] is event_dict)
            ]

    def _undo_last_event(self):
        """Ctrl+Z : annule la dernière action de pose ou de suppression d'événement."""
        if not self._undo_stack:
            return
        entry = self._undo_stack.pop()
        action = entry.get("action", "add")

        if action == "add":
            self._undo_in_progress = True
            try:
                self.delete_event_unified(entry["event_dict"], entry["tree_item"])
            finally:
                self._undo_in_progress = False

        elif action == "delete":
            # Restaurer l'événement supprimé
            evt = entry["event_dict"]
            self._undo_in_progress = True
            try:
                self.event_player.timeline.events.append(evt)
                self.event_player.timeline.update()
                # Reconstruire le tree_item depuis les données de l'événement
                tl = self.event_player.timeline
                start_str = tl._format_ms(evt["start"])
                end_str = (tl._format_ms(evt["end"])
                           if not evt.get("single_frame") else "-")
                category = entry.get("display_type", "").split(" ")[0]
                value = evt.get("title", "").replace("Pic: ", "")
                comment = evt.get("comment", "")
                tree_item = QtWidgets.QTreeWidgetItem(
                    [start_str, end_str, category, value, comment]
                )
                tree_item.setFlags(tree_item.flags() | QtCore.Qt.ItemFlag.ItemIsEditable)
                zone = evt.get("zone", 0)
                tree_item.setForeground(3, QtGui.QBrush(self._zone_color(zone)))
                self._insert_tree_item_sorted(tree_item)
                self.save_event_to_json(evt, entry.get("display_type", ""))
            finally:
                self._undo_in_progress = False

        elif action == "move":
            # Restaurer l'événement à sa position avant déplacement
            evt = entry["event_dict"]
            evt["start"] = entry["old_start"]
            evt["end"] = entry["old_end"]
            self._undo_in_progress = True
            try:
                self.event_player.timeline.update()
                # refresh_event_list met à jour l'arbre ET appelle save_event_to_json
                self.refresh_event_list(evt)
            finally:
                self._undo_in_progress = False

    # --- Commentaire vidéo (derush_comment) ---

    def _load_evt_comment(self):
        """Charge derush_comment depuis le JSON et l'affiche dans _evt_comment_edit."""
        if not hasattr(self, '_evt_comment_edit'):
            return
        self._evt_comment_edit.blockSignals(True)
        if self.current_json_path and os.path.isfile(self.current_json_path):
            try:
                with open(self.current_json_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                entry = data.get("video_observation", {}).get("derush_comment", {})
                comment = (entry.get("value", "") if isinstance(entry, dict) else entry) or ""
                self._evt_comment_edit.setPlainText(str(comment))
            except Exception:
                self._evt_comment_edit.setPlainText("")
            self._evt_comment_edit.setEnabled(True)
        else:
            self._evt_comment_edit.setPlainText("")
            self._evt_comment_edit.setEnabled(False)
        self._evt_comment_edit.blockSignals(False)

    def _on_evt_comment_changed(self):
        """Déclenche une sauvegarde différée (800 ms) du commentaire vidéo."""
        if not hasattr(self, '_evt_comment_timer'):
            self._evt_comment_timer = QtCore.QTimer()
            self._evt_comment_timer.setSingleShot(True)
            self._evt_comment_timer.setInterval(800)
            self._evt_comment_timer.timeout.connect(self._flush_evt_comment)
        self._evt_comment_timer.start()

    def _flush_evt_comment(self):
        """Écrit derush_comment dans le JSON temp."""
        if not self.current_json_path or not os.path.isfile(self.current_json_path):
            return
        text = self._evt_comment_edit.toPlainText().strip() if hasattr(self, '_evt_comment_edit') else ""
        try:
            with open(self.current_json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            vob = data.setdefault("video_observation", {})
            if "derush_comment" in vob and isinstance(vob["derush_comment"], dict):
                vob["derush_comment"]["value"] = text or None
            else:
                vob["derush_comment"] = {"value": text or None}
            print(f"[TEMP_JSON] {os.path.basename(self.current_json_path)} ← video_observation.derush_comment = {text!r}")
            with open(self.current_json_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=4, ensure_ascii=False)
        except Exception as e:
            print(f"[EvenementsCtrl] erreur sauvegarde commentaire vidéo : {e}")

    # --- Insertion triée ---

    @staticmethod
    def _ms_from_tc(timecode: str) -> int:
        """Parse 'MM:SS' ou 'HH:MM:SS' → millisecondes (pour le tri chronologique)."""
        try:
            parts = timecode.split(':')
            if len(parts) == 2:
                return (int(parts[0]) * 60 + int(parts[1])) * 1000
            if len(parts) == 3:
                return (int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])) * 1000
        except (ValueError, IndexError):
            pass
        return 0

    def _insert_tree_item_sorted(self, item: QtWidgets.QTreeWidgetItem):
        """Insère l'item à la bonne position chronologique (colonne 0 = timecode début)."""
        start_ms = self._ms_from_tc(item.text(0))
        count = self.tree_captures.topLevelItemCount()
        pos = count
        for i in range(count):
            if start_ms < self._ms_from_tc(self.tree_captures.topLevelItem(i).text(0)):
                pos = i
                break
        self.tree_captures.insertTopLevelItem(pos, item)

    # --- Thumbnails ---

    def add_tree_thumbnail(self, tree_item: QtWidgets.QTreeWidgetItem, timestamp_ms: int):
        """Miniature désactivée — colonne Aperçu supprimée."""
        pass

    def _start_thumb_loader(self):
        """Démarre le chargement asynchrone des miniatures en attente."""
        queue = getattr(self, '_thumb_queue', [])
        if not queue:
            return
        self._thumb_queue = []

        gen = getattr(self, '_thumb_generation', 0) + 1
        self._thumb_generation = gen

        old = getattr(self, '_thumb_loader', None)
        if old and old.isRunning():
            old.requestInterruption()

        # slot_id encode la génération pour ignorer les résultats périmés
        tasks = [(gen * 100000 + i, path, ts) for i, (_, path, ts) in enumerate(queue)]
        self._thumb_slot_map = {gen * 100000 + i: lbl for i, (lbl, _, _) in enumerate(queue)}

        loader = _CameraFrameWorker(tasks)
        loader.frame_ready.connect(self._on_evt_thumb_ready)
        loader.start()
        self._thumb_loader = loader

    def _on_evt_thumb_ready(self, slot_id: int, frame):
        """Applique la frame extraite à la miniature correspondante (thread principal)."""
        lbl = getattr(self, '_thumb_slot_map', {}).get(slot_id)
        if lbl is None:
            return
        try:
            lbl.parent()  # lève RuntimeError si le widget Qt a été détruit
        except RuntimeError:
            return

        _normal = "background-color: #0c141c; margin: 3px; border: 1px solid #2a4057; border-radius: 4px;"
        _empty = _normal + " color: #4a6478; font-size: 10px; font-weight: bold;"

        if frame is not None:
            h, w, ch = frame.shape
            q_img = QtGui.QImage(
                bytes(frame.data), w, h, ch * w, QtGui.QImage.Format.Format_RGB888
            )
            pix = QtGui.QPixmap.fromImage(q_img)
            if not pix.isNull():
                lbl.setPixmap(
                    pix.scaled(58, 32, QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                                QtCore.Qt.TransformationMode.SmoothTransformation)
                )
                lbl.setStyleSheet(_normal)
                return

        lbl.setText("—")
        lbl.setStyleSheet(_empty)

    # --- JSON cleanup ---

    def _nettoyer_json_misplaced_events(self):
        """Déplace les événements atterrissage/décollage mal classés vers events_deployment dans le JSON."""
        if not self.current_json_path or not os.path.exists(self.current_json_path):
            return
        try:
            with open(self.current_json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            video_obs = data.get("video_observation", {})
            modified = False
            event_categories = [k for k in video_obs if isinstance(k, str) and k.startswith("events_") and k != "events_motor"]
            for json_key in event_categories:
                if json_key not in video_obs or not video_obs[json_key]:
                    continue
                values_list = video_obs[json_key][0].get("values", [])
                deployment_events = []
                other_events = []
                for event in values_list:
                    v = event.get("value", "").strip().lower()
                    if any(kw in v for kw in ["atterrissage", "atterissage", "décollage", "decollage", "landing", "takeoff"]):
                        deployment_events.append(event)
                        modified = True
                    else:
                        other_events.append(event)
                if deployment_events:
                    video_obs[json_key][0]["values"] = other_events
                    if "events_motor" not in video_obs or not video_obs["events_motor"]:
                        video_obs["events_motor"] = [{"authorized_values_fr": [], "values": []}]
                    first_motor = video_obs["events_motor"][0]
                    # Ne modifier que le format wrapper ({"values": [...]}), pas le format flat
                    if "values" in first_motor and "frame_number" not in first_motor:
                        existing_deploy = first_motor.get("values", [])
                        for evt in deployment_events:
                            if not any(
                                e.get("value") == evt.get("value")
                                and e.get("frame_number_start") == evt.get("frame_number_start")
                                for e in existing_deploy
                            ):
                                existing_deploy.append(evt)
                        first_motor["values"] = existing_deploy
            if modified:
                data["video_observation"] = video_obs
                print(f"[TEMP_JSON] {os.path.basename(self.current_json_path)} ← events_motor cleanup/deploy")
                with open(self.current_json_path, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=4, ensure_ascii=False)
                if self._on_events_changed:
                    self._on_events_changed()
        except Exception as e:
            print(f"[CLEANUP] Error: {e}")

    # --- Export ---

    def _read_events_motor(self, video_obs: dict) -> list:
        """Retourne la liste normalisée des événements 'events_motor' (frame_number, description_fr),
        avec repli sur l'ancien format 'events_deployment' (wrapper {"values": [...]})
        pour les JSON pas encore migrés vers le nouveau format à plat."""
        raw = video_obs.get("events_motor") or video_obs.get("events_deployment")
        if not isinstance(raw, list) or not raw:
            return []
        first = raw[0] if raw else {}
        if isinstance(first, dict) and "values" in first:
            old_vals = first.get("values", [])
            return [
                {"frame_number": v.get("frame_number_start", 0),
                 "description_fr": v.get("value", "")}
                for v in old_vals if isinstance(v, dict)
            ]
        return [v for v in raw if isinstance(v, dict) and "frame_number" in v]

    def _build_events_list(self, video_obs: dict, event_categories: list, video_fps: float):
        """Construit la liste d'événements (id/start/end/name, en frames) pour le CSV VIAME.

        Inclut, pour la catégorie 'events_motor' : le tableau events_motor/events_deployment
        (rotation moteur, etc.) ET les champs scalaires timecode_landing/timecode_takeoff —
        ces derniers sont écrits par les boutons dédiés Atterrissage/Décollage et n'apparaissent
        jamais dans le tableau, donc sans ce repli ils étaient toujours absents du CSV.
        Retourne (events_list, next_track_id).
        """
        events_list = []
        track_id = 0

        if "events_motor" in event_categories:
            for field, label in (("timecode_landing", "atterrissage"), ("timecode_takeoff", "décollage")):
                ms = self._timecode_str_to_ms((video_obs.get(field) or {}).get("value"))
                if ms is not None:
                    f = self._ms_to_frame(ms, video_fps)
                    events_list.append({'id': track_id, 'start': f, 'end': f, 'name': label})
                    track_id += 1
            for item in self._read_events_motor(video_obs):
                f = item.get('frame_number')
                name = str(item.get('description_fr') or item.get('value') or 'rotation').strip()
                if f is not None:
                    f = int(f)
                    events_list.append({'id': track_id, 'start': f, 'end': f, 'name': name})
                    track_id += 1

        for category in event_categories:
            if category == "events_motor":
                continue
            cat_data = video_obs.get(category, [])
            if not isinstance(cat_data, list) or not cat_data:
                continue
            for item in cat_data[0].get('values', []) if isinstance(cat_data[0], dict) else []:
                f_start = item.get('frame_number_start')
                f_end = item.get('frame_number_end')
                name = str(item.get('value', 'unknown')).strip()
                if f_start is not None:
                    f_start = int(f_start)
                    f_end = int(f_end) if (f_end is not None and int(f_end) >= f_start) else f_start
                    events_list.append({'id': track_id, 'start': f_start, 'end': f_end, 'name': name})
                    track_id += 1

        return events_list, track_id

    def _format_ms_safe(self, ms: int) -> str:
        """Convertit ms en timecode hh:mm:ss.mmm — utilise event_player si disponible."""
        if hasattr(self, 'event_player') and self.event_player:
            return self.event_player.timeline._format_ms(ms)
        total_s = int(ms / 1000)
        h, m, s = total_s // 3600, (total_s % 3600) // 60, total_s % 60
        return f"{h:02d}:{m:02d}:{s:02d}.{int(ms % 1000):03d}"

    @staticmethod
    def _timecode_str_to_ms(tc) -> int | None:
        """Convertit 'hh:mm:ss' ou 'mm:ss' en millisecondes. None si non parsable/vide."""
        if not tc:
            return None
        try:
            parts = [int(p) for p in str(tc).strip().replace(',', ':').split(':')]
            if len(parts) == 2:
                secs = parts[0] * 60 + parts[1]
            elif len(parts) == 3:
                secs = parts[0] * 3600 + parts[1] * 60 + parts[2]
            else:
                return None
            return secs * 1000
        except Exception:
            return None

    def _get_export_segment_bounds(self):
        """Lit les frames atterrissage et décollage du JSON et retourne (start_ms, end_ms), ou None."""
        if not self.current_video_path or not os.path.exists(self.current_video_path):
            return None
        # Utilise le JSON actif (répertoire de travail si disponible, sinon source)
        json_path = self.current_json_path or resolve_video_json_path(self._working_dir, self.current_video_path)
        if not json_path or not os.path.exists(json_path):
            return None
        try:
            with open(json_path, 'r', encoding='utf-8') as f:
                json_data = json.load(f)
            obs = json_data.get('video_observation', {})
            video_fps = self._get_video_fps()

            landing_frame = takeoff_frame = None

            # Source principale : boutons dédiés Atterrissage/Décollage (video_observation.
            # timecode_landing/timecode_takeoff, champs scalaires écrits par _capture_timecode_field).
            landing_ms = self._timecode_str_to_ms((obs.get("timecode_landing") or {}).get("value"))
            takeoff_ms = self._timecode_str_to_ms((obs.get("timecode_takeoff") or {}).get("value"))
            if landing_ms is not None:
                landing_frame = self._ms_to_frame(landing_ms, video_fps)
            if takeoff_ms is not None:
                takeoff_frame = self._ms_to_frame(takeoff_ms, video_fps)

            # Repli : flux générique menu déroulant type/valeur (events_motor / events_deployment)
            if landing_frame is None or takeoff_frame is None:
                for item in self._read_events_motor(obs):
                    if not isinstance(item, dict):
                        continue
                    val = str(item.get('description_fr') or item.get('value', '')).strip()
                    fn = item.get('frame_number')
                    if fn is None:
                        continue
                    if landing_frame is None and self._is_landing_event(val):
                        landing_frame = fn
                    elif takeoff_frame is None and self._is_takeoff_event(val):
                        takeoff_frame = fn

            if landing_frame is None or takeoff_frame is None:
                return None
            landing_frame = int(landing_frame)
            takeoff_frame = int(takeoff_frame)
            start_ms = ((float(landing_frame) - 1.0) / float(video_fps)) * 1000.0
            end_ms = ((float(takeoff_frame) - 1.0) / float(video_fps)) * 1000.0
            return start_ms, end_ms
        except Exception as e:
            print(f"[EXPORT] Exception: {e}")
            return None

    def _get_annotation_segment_bounds(self):
        """Lit les bornes début/fin annotation du JSON et retourne (start_ms, end_ms), ou None.

        Lit en priorité les champs scalaires timecode_debut / timecode_end (nouveaux boutons),
        puis repli sur les items events_motor pour la rétrocompatibilité.
        """
        if not self.current_video_path or not os.path.exists(self.current_video_path):
            return None
        json_path = self.current_json_path or resolve_video_json_path(self._working_dir, self.current_video_path)
        if not json_path or not os.path.exists(json_path):
            return None
        try:
            with open(json_path, 'r', encoding='utf-8') as f:
                json_data = json.load(f)
            obs = json_data.get('video_observation', {})
            # Priorité : champs scalaires
            start_ms = self._timecode_str_to_ms((obs.get("timecode_debut") or {}).get("value"))
            end_ms   = self._timecode_str_to_ms((obs.get("timecode_end")   or {}).get("value"))
            if start_ms is not None and end_ms is not None:
                return start_ms, end_ms
            # Repli : events_motor list (ancien format)
            cap = cv2.VideoCapture(self.current_video_path)
            video_fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
            cap.release()
            events_motor = self._read_events_motor(obs)
            start_frame = end_frame = None
            for item in events_motor:
                if not isinstance(item, dict):
                    continue
                val = str(item.get('description_fr') or item.get('value', '')).strip()
                fn = item.get('frame_number')
                if fn is None:
                    continue
                if self._is_annotation_start_event(val) and start_frame is None:
                    start_frame = fn
                elif self._is_annotation_end_event(val) and end_frame is None:
                    end_frame = fn
            if start_frame is None or end_frame is None:
                return None
            start_ms = ((float(int(start_frame)) - 1.0) / float(video_fps)) * 1000.0
            end_ms   = ((float(int(end_frame))   - 1.0) / float(video_fps)) * 1000.0
            return start_ms, end_ms
        except Exception as e:
            print(f"[EXPORT] Annotation bounds exception: {e}")
            return None

    def _get_segment_bounds_for_video(self, video_path: str):
        """Version standalone de _get_export_segment_bounds pour une vidéo quelconque (batch)."""
        json_path = resolve_video_json_path(self._working_dir, video_path)
        if not json_path or not os.path.exists(json_path):
            return None
        try:
            with open(json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            obs = data.get('video_observation', {})
            cap = cv2.VideoCapture(video_path)
            fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
            cap.release()

            landing_ms = self._timecode_str_to_ms((obs.get("timecode_landing") or {}).get("value"))
            takeoff_ms = self._timecode_str_to_ms((obs.get("timecode_takeoff") or {}).get("value"))
            landing_f  = self._ms_to_frame(landing_ms, fps) if landing_ms is not None else None
            takeoff_f  = self._ms_to_frame(takeoff_ms, fps) if takeoff_ms is not None else None

            if landing_f is None or takeoff_f is None:
                for item in self._read_events_motor(obs):
                    val = str(item.get('description_fr') or item.get('value', '')).strip()
                    fn  = item.get('frame_number')
                    if fn is None:
                        continue
                    if landing_f is None and self._is_landing_event(val):
                        landing_f = fn
                    elif takeoff_f is None and self._is_takeoff_event(val):
                        takeoff_f = fn

            if landing_f is None or takeoff_f is None:
                return None
            start_ms = ((float(int(landing_f)) - 1.0) / fps) * 1000.0
            end_ms   = ((float(int(takeoff_f)) - 1.0) / fps) * 1000.0
            return start_ms, end_ms
        except Exception:
            return None

    def _get_annotation_segment_bounds_for_video(self, video_path: str):
        """Version batch de _get_annotation_segment_bounds pour une vidéo quelconque."""
        json_path = resolve_video_json_path(self._working_dir, video_path)
        if not json_path or not os.path.exists(json_path):
            return None
        try:
            with open(json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            obs = data.get('video_observation', {})
            # Priorité : champs scalaires
            start_ms = self._timecode_str_to_ms((obs.get("timecode_debut") or {}).get("value"))
            end_ms   = self._timecode_str_to_ms((obs.get("timecode_end")   or {}).get("value"))
            if start_ms is not None and end_ms is not None:
                return start_ms, end_ms
            # Repli : events_motor list (ancien format)
            cap = cv2.VideoCapture(video_path)
            fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
            cap.release()
            start_frame = end_frame = None
            for item in self._read_events_motor(obs):
                if not isinstance(item, dict):
                    continue
                val = str(item.get('description_fr') or item.get('value', '')).strip()
                fn = item.get('frame_number')
                if fn is None:
                    continue
                if self._is_annotation_start_event(val) and start_frame is None:
                    start_frame = fn
                elif self._is_annotation_end_event(val) and end_frame is None:
                    end_frame = fn
            if start_frame is None or end_frame is None:
                return None
            start_ms = ((float(int(start_frame)) - 1.0) / fps) * 1000.0
            end_ms   = ((float(int(end_frame))   - 1.0) / fps) * 1000.0
            return start_ms, end_ms
        except Exception:
            return None

    def _video_has_exportable_bounds(self, video_path: str) -> bool:
        """Retourne True si la vidéo possède des bornes exportables (atterrissage/décollage OU annotation)."""
        return (
            self._get_segment_bounds_for_video(video_path) is not None
            or self._get_annotation_segment_bounds_for_video(video_path) is not None
        )

    def on_export_segment_clicked(self):
        """Lance le dialogue d'options puis démarre ExportWorker sur le segment atterrissage→décollage."""
        if not self.current_video_path or not os.path.exists(self.current_video_path):
            QtWidgets.QMessageBox.warning(self.page,
                self.translate("Export Impossible", "Export Impossible"),
                self.translate("Aucune source vidéo active.", "No active video source."))
            return
        if not hasattr(self, 'event_player') or not getattr(self.event_player, 'timeline', None):
            QtWidgets.QMessageBox.warning(self.page,
                self.translate("Export Impossible", "Export Impossible"),
                self.translate("Composants de tracking indisponibles.", "Tracking components unavailable."))
            return

        parent_video_directory = os.path.dirname(self.current_video_path)
        session_root = os.path.dirname(parent_video_directory)   # = dossier campagne
        json_path = os.path.join(session_root, "matrices.json")
        is_stereo_mode = getattr(self.event_player, "is_stereo", False)

        dialog = ExportOptionsDialog(self.page, is_stereo=is_stereo_mode)
        dialog.set_language(self.current_language)
        if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return

        options = dialog.get_processing_options()
        export_range = options.get("export_range", "landing_takeoff")
        if export_range == "annotation":
            bounds = self._get_annotation_segment_bounds()
            missing_msg = self.translate(
                "Événements 'début annotation' et 'fin annotation' introuvables dans le JSON.",
                "'annotation start' and 'annotation end' events not found in the JSON."
            )
        else:
            bounds = self._get_export_segment_bounds()
            missing_msg = self.translate(
                "Aucun événement d'atterrissage / décollage trouvé dans la timeline.\n"
                "Marquez d'abord ces repères dans la page Événements avant d'exporter.",
                "No landing / takeoff event found in the timeline.\n"
                "Please mark these timestamps in the Events page before exporting."
            )

        if bounds is None:
            QtWidgets.QMessageBox.warning(self.page,
                self.translate("Export Impossible", "Export Impossible"),
                missing_msg)
            return

        video_out_dir = self._get_video_out_dir(self.current_video_path)

        target_fps = options.get("target_fps", 5)
        apply_he = options.get("apply_he", False)
        apply_dh = options.get("apply_dh", False)
        is_water = options.get("is_water", False)
        apply_rectify = options.get("apply_rectify", False)
        include_images = options.get("include_images", True)
        event_categories = options.get("event_categories", ["events_motor", "events_animal", "events_interesting_images"])

        if apply_rectify and not os.path.exists(json_path):
            QtWidgets.QMessageBox.critical(
                self.page,
                self.translate("Fichier Manquant", "Missing File"),
                self.translate(
                    f"La rectification est cochée mais le fichier est introuvable :\n{json_path}",
                    f"Rectification is checked but the file could not be found:\n{json_path}"
                )
            )
            return

        start_ms, end_ms = bounds
        self.export_start_ms = start_ms
        self.export_end_ms = end_ms
        self._export_event_categories = event_categories

        if not include_images:
            self.export_button.setEnabled(False)
            self.export_status_label.setText(self.translate("Génération du CSV...", "Generating CSV..."))
            self._copy_companion_files(self.current_video_path)
            ok = self._generate_events_csv_no_images(self.current_video_path, start_ms, end_ms, event_categories)
            msg = (self.translate("CSV d'événements généré.", "Events CSV generated.")
                   if ok else
                   self.translate("Échec de la génération du CSV.", "Failed to generate CSV."))
            self.export_status_label.setText(msg)
            self.export_button.setEnabled(bool(self.current_video_path))
            return

        status_text = self.translate(f"Export en cours ({target_fps} FPS)...", f"Exporting ({target_fps} FPS)...")
        self.export_progress.setVisible(True)
        self.export_progress.setValue(0)
        self.export_status_label.setText(status_text)
        self.export_button.setEnabled(False)
        if self._export_started_cb:
            self._export_started_cb(status_text)

        self.export_worker = ExportWorker(
            video_path=self.current_video_path,
            base_output_dir=video_out_dir,
            start_ms=start_ms, end_ms=end_ms,
            target_fps=target_fps, events=[],
            apply_he=apply_he, apply_dh=apply_dh,
            is_water=is_water, is_stereo=is_stereo_mode,
            apply_rectify=apply_rectify, json_path=json_path
        )
        self.export_worker.progress_updated.connect(self._on_export_progress)
        self.export_worker.export_finished.connect(self._on_export_finished)
        self.export_worker.export_error.connect(self._on_export_error)
        self.export_worker.export_cancelled.connect(self._on_export_cancelled)
        self.export_worker.start()

    def stop_export(self):
        """Arrête l'export en cours : ExportWorker supprime les images déjà générées."""
        if getattr(self, 'export_worker', None) and self.export_worker.isRunning():
            self.export_worker.stop()

    def _on_export_progress(self, progress: int):
        """Met à jour la barre de progression pendant l'export (page + barre globale)."""
        if hasattr(self, 'export_progress') and self.export_progress:
            self.export_progress.setValue(progress)
        if self._export_progress_cb:
            self._export_progress_cb(progress)

    def _create_video_shortcut(self, video_path: str, dst_dir: str, base_name: str):
        """Crée un raccourci Windows (.lnk) vers la vidéo source dans dst_dir — pas une copie,
        pour ne pas dupliquer des fichiers vidéo volumineux dans le dossier de sortie."""
        lnk_path = os.path.join(dst_dir, f"{base_name}.lnk")
        try:
            import win32com.client
            shell = win32com.client.Dispatch("WScript.Shell")
            shortcut = shell.CreateShortCut(lnk_path)
            shortcut.TargetPath = os.path.abspath(video_path)
            shortcut.WorkingDirectory = os.path.dirname(os.path.abspath(video_path))
            shortcut.save()
        except Exception as e:
            print(f"[EXPORT] Impossible de créer le raccourci vidéo : {e}")

    def _copy_companion_files(self, video_path: str):
        """Copie le JSON de travail (_temp.json, données à jour) et crée un raccourci vers la
        vidéo dans le dossier de sortie, tous deux renommés au format de sortie
        (YYYYMMDDhhmm_ZONE_CODESTATION)."""
        if not self._working_dir:
            return
        dst_dir = self._get_video_out_dir(video_path)
        os.makedirs(dst_dir, exist_ok=True)
        base_name = build_video_output_name(video_path)

        src_file = resolve_video_json_path(self._working_dir, video_path)
        if os.path.isfile(src_file):
            dst_file = os.path.join(dst_dir, f"{base_name}.json")
            shutil.copy2(src_file, dst_file)

        self._create_video_shortcut(video_path, dst_dir, base_name)

    def _on_export_finished(self, saved_count: int):
        """Affiche le résultat de l'export et génère le CSV d'événements."""
        get_sound_service().play("export_complete")
        self._copy_companion_files(self.current_video_path)
        message = self.translate(f"Export terminé : {saved_count} images sauvegardées.", f"Export complete: {saved_count} images saved.")
        categories = getattr(self, '_export_event_categories', ["events_motor", "events_animal", "events_interesting_images"])
        if self._generate_events_csv(self.current_video_path, self.export_start_ms, self.export_end_ms, categories):
            message += self.translate("\nCSV d'événements généré.", "\nEvents CSV generated.")
        if hasattr(self, 'export_status_label') and self.export_status_label:
            self.export_status_label.setText(message)
        if hasattr(self, 'export_button') and self.export_button:
            self.export_button.setEnabled(bool(self.current_video_path))
        if hasattr(self, 'export_progress') and self.export_progress:
            self.export_progress.setVisible(False)
        if self._export_ended_cb:
            self._export_ended_cb()

    def _on_export_error(self, error_message: str):
        """Affiche le message d'erreur de l'export et réactive le bouton."""
        if hasattr(self, 'export_status_label') and self.export_status_label:
            self.export_status_label.setText(self.translate(f"Erreur : {error_message}", f"Error: {error_message}"))
        if hasattr(self, 'export_button') and self.export_button:
            self.export_button.setEnabled(bool(self.current_video_path))
        if hasattr(self, 'export_progress') and self.export_progress:
            self.export_progress.setVisible(False)
        if self._export_ended_cb:
            self._export_ended_cb()

    def _on_export_cancelled(self):
        """Export arrêté par l'utilisateur : les images partielles ont déjà été supprimées
        par ExportWorker. Pas de génération de CSV (rien de cohérent à y mettre)."""
        msg = self.translate("Export annulé — images supprimées.", "Export cancelled — images deleted.")
        if hasattr(self, 'export_status_label') and self.export_status_label:
            self.export_status_label.setText(msg)
        if hasattr(self, 'export_button') and self.export_button:
            self.export_button.setEnabled(bool(self.current_video_path))
        if hasattr(self, 'export_progress') and self.export_progress:
            self.export_progress.setVisible(False)
        if self._export_ended_cb:
            self._export_ended_cb()

    def set_working_dir(self, path: str):
        """Définit le répertoire de travail IHM pour les exports."""
        self._working_dir = path
        if hasattr(self, '_bar_delegate'):
            self._bar_delegate.set_working_dir(path)
        pass  # batch accessible via clic droit sur export_button

    # ── Export campagne (batch complet) ──────────────────────────────────────

    def _on_export_button_context_menu(self, pos):
        """Clic droit sur 'EXPORTER LES ÉVÉNEMENTS' → menu contextuel avec 'Exporter en batch'."""
        menu = QtWidgets.QMenu(self.page)
        menu.setStyleSheet(
            "QMenu { background-color: #111820; color: #b0c8d8; border: 1px solid #2778a2; }"
            "QMenu::item:selected { background-color: #2778a2; color: white; }"
            "QMenu::item { padding: 6px 20px; }"
        )
        action_batch = menu.addAction(
            self.translate("Exporter en batch…", "Batch export…"))
        action_batch.setEnabled(bool(self._working_dir))
        chosen = menu.exec(self.export_button.mapToGlobal(pos))
        if chosen is action_batch:
            self._on_batch_select_export_clicked()

    def _on_batch_select_export_clicked(self):
        """Ouvre BatchExportDialog (sélection vidéos + options) puis lance l'export batch filtré."""
        if not self._working_dir or not self.video_model:
            return

        video_paths = []
        for row in range(self.video_model.rowCount()):
            item = self.video_model.item(row, 0)
            if item:
                vp = item.data(QtCore.Qt.ItemDataRole.UserRole)
                if vp and os.path.isfile(str(vp)):
                    video_paths.append(str(vp))

        if not video_paths:
            QtWidgets.QMessageBox.information(
                self.page,
                self.translate("Aucune vidéo", "No videos"),
                self.translate("Aucune vidéo dans la campagne.", "No videos in the campaign."),
            )
            return

        exportable_paths = {vp for vp in video_paths if self._video_has_exportable_bounds(vp)}

        is_stereo = getattr(self, '_is_stereo', False)
        dialog = BatchExportDialog(
            video_paths=video_paths,
            exportable_paths=exportable_paths,
            parent=self.page,
            is_stereo=is_stereo,
            language=self.current_language,
        )
        if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return

        selected = dialog.get_selected_video_paths()
        options = dialog.get_processing_options()

        if not selected:
            return

        self._sep_batch.setVisible(True)
        self._lbl_batch_export.setVisible(True)
        self._btn_batch_cancel.setVisible(True)
        self._batch_overall_progress.setMaximum(len(selected))
        self._batch_overall_progress.setValue(0)
        self._batch_overall_progress.setFormat(
            self.translate(f"0 / {len(selected)} vidéos",
                           f"0 / {len(selected)} videos"))
        self._batch_overall_progress.setVisible(True)
        self._batch_video_progress.setValue(0)
        self._batch_video_progress.setVisible(True)
        self._batch_export_status.setText(self.translate("Démarrage…", "Starting…"))

        self._batch_coordinator = BatchFullExportCoordinator(
            video_paths            = selected,
            options                = options,
            working_dir            = self._working_dir,
            get_out_dir_fn         = self._get_video_out_dir,
            copy_companion_fn      = self._copy_companion_files,
            get_bounds_fn          = self._get_segment_bounds_for_video,
            generate_csv_fn        = self._generate_events_csv,
            generate_csv_no_img_fn = self._generate_events_csv_no_images,
            parent                 = self.page,
        )
        self._batch_coordinator.video_started.connect(self._on_batch_video_started)
        self._batch_coordinator.video_progress.connect(self._on_batch_video_progress)
        self._batch_coordinator.video_done.connect(self._on_batch_video_done)
        self._batch_coordinator.all_done.connect(self._on_batch_all_done)
        self._batch_coordinator.start()

    def _on_batch_full_export_clicked(self):
        """Ouvre ExportOptionsDialog puis lance BatchFullExportCoordinator sur toutes les vidéos."""
        if not self._working_dir or not self.video_model:
            return

        # Collecte toutes les vidéos du modèle
        video_paths = []
        for row in range(self.video_model.rowCount()):
            item = self.video_model.item(row, 0)
            if item:
                vp = item.data(QtCore.Qt.ItemDataRole.UserRole)
                if vp and os.path.isfile(str(vp)):
                    video_paths.append(str(vp))

        if not video_paths:
            QtWidgets.QMessageBox.information(
                self.page,
                self.translate("Aucune vidéo", "No videos"),
                self.translate("Aucune vidéo dans la campagne.", "No videos in the campaign."),
            )
            return

        dialog = ExportOptionsDialog(self.page, is_stereo=False)
        dialog.set_language(self.current_language)
        if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return

        options = dialog.get_processing_options()

        self._sep_batch.setVisible(True)
        self._lbl_batch_export.setVisible(True)
        self._btn_batch_cancel.setVisible(True)
        self._batch_overall_progress.setMaximum(len(video_paths))
        self._batch_overall_progress.setValue(0)
        self._batch_overall_progress.setFormat(
            self.translate(f"0 / {len(video_paths)} vidéos",
                           f"0 / {len(video_paths)} videos"))
        self._batch_overall_progress.setVisible(True)
        self._batch_video_progress.setValue(0)
        self._batch_video_progress.setVisible(True)
        self._batch_export_status.setText(
            self.translate("Démarrage…", "Starting…"))

        self._batch_coordinator = BatchFullExportCoordinator(
            video_paths        = video_paths,
            options            = options,
            working_dir        = self._working_dir,
            get_out_dir_fn     = self._get_video_out_dir,
            copy_companion_fn  = self._copy_companion_files,
            get_bounds_fn      = self._get_segment_bounds_for_video,
            generate_csv_fn    = self._generate_events_csv,
            generate_csv_no_img_fn = self._generate_events_csv_no_images,
            parent             = self.page,
        )
        self._batch_coordinator.video_started.connect(self._on_batch_video_started)
        self._batch_coordinator.video_progress.connect(self._on_batch_video_progress)
        self._batch_coordinator.video_done.connect(self._on_batch_video_done)
        self._batch_coordinator.all_done.connect(self._on_batch_all_done)
        self._batch_coordinator.start()

    def _on_batch_cancel_clicked(self):
        if self._batch_coordinator:
            self._batch_coordinator.cancel()
        self._sep_batch.setVisible(False)
        self._lbl_batch_export.setVisible(False)

    def _on_batch_video_started(self, idx: int, total: int, video_name: str):
        self._batch_overall_progress.setFormat(
            self.translate(f"{idx} / {total} vidéos", f"{idx} / {total} videos"))
        self._batch_video_progress.setValue(0)
        self._batch_export_status.setText(
            self.translate(f"[{idx}/{total}] {video_name}",
                           f"[{idx}/{total}] {video_name}"))

    def _on_batch_video_progress(self, pct: int):
        if hasattr(self, '_batch_video_progress'):
            self._batch_video_progress.setValue(pct)

    def _on_batch_video_done(self, done: int, skipped: int, failed: int, msg: str):
        total = (done + skipped + failed
                 + (self._batch_coordinator._total
                    - done - skipped - failed
                    - len(getattr(self._batch_coordinator, '_queue', [])))
                 if self._batch_coordinator else done + skipped + failed)
        n = getattr(self._batch_coordinator, '_total', done + skipped + failed)
        self._batch_overall_progress.setValue(done + skipped + failed)
        self._batch_overall_progress.setFormat(
            self.translate(f"{done + skipped + failed} / {n} vidéos",
                           f"{done + skipped + failed} / {n} videos"))

    def _on_batch_all_done(self, done: int, skipped: int, failed: int):
        get_sound_service().play("export_complete")
        self._batch_overall_progress.setVisible(False)
        self._batch_video_progress.setVisible(False)
        self._btn_batch_cancel.setVisible(False)
        self._sep_batch.setVisible(False)
        self._lbl_batch_export.setVisible(False)
        parts = [self.translate(f"✓ {done} exportée(s)", f"✓ {done} exported")]
        if skipped:
            parts.append(self.translate(f"{skipped} ignorée(s)", f"{skipped} skipped"))
        if failed:
            parts.append(self.translate(f"{failed} en erreur", f"{failed} failed"))
        self._batch_export_status.setText("  ·  ".join(parts))

    def _get_video_out_dir(self, video_path: str) -> str:
        """Retourne le dossier de sortie formaté (YYYYMMDDhhmm_ZONE_CODESTATION), directement
        dans le répertoire de travail (pas de sous-dossier .kosmos_work)."""
        folder_name = build_video_output_name(video_path)
        if self._working_dir:
            return os.path.join(self._working_dir, folder_name)
        parent_dir = os.path.dirname(os.path.normpath(video_path))
        campaign_folder = os.path.dirname(parent_dir)
        return os.path.join(get_campaign_output_dir(campaign_folder), folder_name)

    def _generate_events_csv_no_images(self, video_path, start_ms, end_ms, event_categories=None):
        """Génère Annotation_VIAME.csv avec références vidéo+frame, sans lot d'images."""
        if event_categories is None:
            event_categories = ['events_motor', 'events_animal', 'events_interesting_images']
        # _temp.json = données IHM à jour (événements capturés dans l'app) ; le JSON brut
        # d'acquisition n'est jamais mis à jour par l'IHM et ne contiendrait donc jamais rien.
        template_json_path = resolve_video_json_path(self._working_dir, video_path)
        video_out = self._get_video_out_dir(video_path)
        events_csv_path = os.path.normpath(os.path.join(video_out, "Annotation_VIAME.csv"))
        parent_dir = os.path.dirname(os.path.normpath(video_path))

        if not os.path.exists(template_json_path):
            return False
        try:
            with open(template_json_path, 'r', encoding='utf-8') as f:
                json_data = json.load(f)
            cap = cv2.VideoCapture(video_path)
            video_fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
            cap.release()

            video_obs = json_data.get('video_observation', {})
            video_name = os.path.basename(video_path)
            start_frame = int((start_ms / 1000.0) * video_fps)
            end_frame = int((end_ms / 1000.0) * video_fps)

            events_list, track_id = self._build_events_list(video_obs, event_categories, video_fps)

            from datetime import datetime
            os.makedirs(video_out, exist_ok=True)
            with open(events_csv_path, 'w', newline='', encoding='utf-8') as f:
                f.write(
                    "# 1: Detection or Track-id,2: Video or Image Identifier,3: Unique Frame Identifier,"
                    "4-7: Img-bbox(TL_x,TL_y,BR_x,BR_y),8: Detection or Length Confidence,"
                    "9: Target Length (0 or -1 if invalid),10-11+: Repeated Species,Confidence Pairs or Attributes\n"
                )
                f.write(
                    f"# metadata,fps: {video_fps:.1f},\"exported_by: \"\"dive:kosmos\"\"\","
                    f"\"exported_time: \"\"{datetime.now().strftime('%d/%m/%Y at %H:%M:%S')}\"\"\"\n"
                )
                for ev in events_list:
                    is_takeoff = any(kw in ev['name'].lower() for kw in ['décollage', 'decollage', 'takeoff', 'take_off'])
                    is_landing = any(kw in ev['name'].lower() for kw in ['atterrissage', 'atterissage', 'landing'])
                    if not is_takeoff and not is_landing and int(ev['start']) > end_frame:
                        continue
                    for frame in range(max(ev['start'], start_frame), min(ev['end'], end_frame) + 1):
                        f.write(f"{ev['id']},{video_name},{frame},0,0,0,0,1,-1,{ev['name']},1,\n")
            return True
        except Exception as e:
            print(f"[CSV NO-IMG ERROR] {e}")
            return False

    def _generate_events_csv(self, video_path, start_ms, end_ms, event_categories=None):
        """Génère Annotation_VIAME.csv dans le sous-dossier vidéo du répertoire de travail."""
        if event_categories is None:
            event_categories = ['events_motor', 'events_animal', 'events_interesting_images']
        parent_dir = os.path.dirname(os.path.normpath(video_path))
        template_json_path = resolve_video_json_path(self._working_dir, video_path)
        video_out = self._get_video_out_dir(video_path)
        events_csv_path = os.path.normpath(os.path.join(video_out, "Annotation_VIAME.csv"))
        img_dir_root_dehaze = os.path.normpath(os.path.join(video_out, "IMG_dehaze"))
        img_dir_root = img_dir_root_dehaze if os.path.exists(img_dir_root_dehaze) else \
                       os.path.normpath(os.path.join(video_out, "IMG"))
        stereo_left_path = os.path.join(img_dir_root, "LEFT")
        img_dir = stereo_left_path if os.path.exists(stereo_left_path) else img_dir_root

        if not os.path.exists(template_json_path) or not os.path.exists(img_dir):
            return False

        try:
            with open(template_json_path, 'r', encoding='utf-8') as f:
                json_data = json.load(f)
            cap = cv2.VideoCapture(video_path)
            video_fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
            cap.release()

            video_obs = json_data.get('video_observation', {})

            # Images nommées séquentiellement : 00001.jpg, 00002.jpg, …
            seq_to_image = {}
            for img_name in sorted(os.listdir(img_dir)):
                if img_name.endswith('.jpg'):
                    try:
                        seq_to_image[int(os.path.splitext(img_name)[0])] = img_name
                    except ValueError:
                        pass
            total_images = len(seq_to_image)
            if total_images == 0:
                return False

            # Correspondance video_frame → seq_idx :  seq = round((F - start_frame) / interval) + 1
            start_frame = int((start_ms / 1000.0) * video_fps)
            end_frame = int((end_ms / 1000.0) * video_fps)
            interval = max(1, int(video_fps / 5.0))

            def frame_to_seq(video_frame: int) -> int:
                return max(1, min(round((video_frame - start_frame) / interval) + 1, total_images))

            events_list, track_id = self._build_events_list(video_obs, event_categories, video_fps)

            from datetime import datetime
            with open(events_csv_path, 'w', newline='', encoding='utf-8') as f:
                f.write(
                    "# 1: Detection or Track-id,2: Video or Image Identifier,3: Unique Frame Identifier,"
                    "4-7: Img-bbox(TL_x,TL_y,BR_x,BR_y),8: Detection or Length Confidence,"
                    "9: Target Length (0 or -1 if invalid),10-11+: Repeated Species,Confidence Pairs or Attributes\n"
                )
                f.write(
                    f"# metadata,fps: 5,\"exported_by: \"\"dive:kosmos\"\"\","
                    f"\"exported_time: \"\"{datetime.now().strftime('%d/%m/%Y at %H:%M:%S')}\"\"\"\n"
                )

                for ev in events_list:
                    is_takeoff = any(kw in ev['name'].lower() for kw in ['décollage', 'decollage', 'takeoff', 'take_off'])
                    is_landing = any(kw in ev['name'].lower() for kw in ['atterrissage', 'atterissage', 'landing'])
                    # Ignorer les événements hors de la fenêtre d'export
                    if not is_takeoff and not is_landing and int(ev['start']) > end_frame:
                        continue
                    if not is_takeoff and not is_landing and int(ev['start']) < start_frame:
                        continue
                    s_idx = frame_to_seq(ev['start'])
                    e_idx = total_images if is_takeoff else frame_to_seq(ev['end'])
                    for seq_num in range(s_idx, e_idx + 1):
                        if seq_num in seq_to_image:
                            img_full = os.path.normpath(os.path.join(img_dir, seq_to_image[seq_num]))
                            f.write(f"{ev['id']},{img_full},{seq_num},0,0,0,0,1,-1,{ev['name']},1,\n")

            return True
        except Exception as e:
            print(f"[CSV ERROR] {e}")
            return False
