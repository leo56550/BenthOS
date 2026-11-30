import os

from PyQt6 import QtWidgets, uic, QtCore, QtGui
from views.widgets.progress_dashboard import ProgressDashboardWidget, ProgressToolbarStrip

try:
    from PyQt6.QtSvgWidgets import QSvgWidget as _QSvgWidget
    _HAS_SVG = True
except ImportError:
    _HAS_SVG = False


class MainWindow(QtWidgets.QMainWindow):
    """Loads the .ui file and exposes all page widgets + navigation toolbar.

    No business logic lives here — that belongs in AppController.
    """

    def __init__(self):
        """Charge ihm2.ui, configure la toolbar de navigation et initialise les traductions."""
        super().__init__()
        self.base_path = os.path.dirname(os.path.dirname(__file__))
        ui_path = os.path.join(self.base_path, "ihm2.ui")
        uic.loadUi(ui_path, self)
        self._patch_welcome_logo()

        self.nav_toolbar = self.findChild(QtWidgets.QToolBar, "page_tool_bar")
        self.button_mapping: dict = {}

        self._setup_toolbar()

        self._setup_status_bar()
        self._setup_export_progress_bar()
        self.translations = {
            'fr': {
                'Accueil': 'Accueil', 'Qualification': 'Qualification',
                'Validation': 'Validation', 'Événements': 'Événements',
                'Métadonnées': 'Métadonnées', 'À propos': 'À propos',
                'Extraction': 'Extraction',
                'Analyse Habitat': 'Analyse Habitat',
                'Finir qualification': 'Finir qualification',
                'Finir validation': 'VALIDER',
                'Qualification Terminée ✓': 'Qualification Terminée ✓',
                'Validation Terminée ✓': 'Validation Terminée ✓',
                'derusher_active': '{} est en train de derusher',
                'campaign_open': '📁 {}',
            },
            'en': {
                'Accueil': 'Home', 'Qualification': 'Qualification',
                'Validation': 'Validation', 'Événements': 'Events',
                'Métadonnées': 'Metadata', 'À propos': 'About',
                'Extraction': 'Extraction',
                'Analyse Habitat': 'Habitat Analysis',
                'Finir qualification': 'Finish qualification',
                'Finir validation': 'VALIDATE',
                'Qualification Terminée ✓': 'Qualification completed ✓',
                'Validation Terminée ✓': 'Validation completed ✓',
                'derusher_active': '{} is currently derushing',
                'campaign_open': '📁 {}',
            },
        }
        self.current_language = 'fr'

    def _setup_toolbar(self):
        """Reconstruit la QToolBar avec les boutons de navigation, les drapeaux de langue et le label dérusher."""
        if not self.nav_toolbar:
            return
        self.nav_toolbar.setMovable(False)
        self.nav_toolbar.setFloatable(False)

        existing_actions = self.nav_toolbar.actions()
        self.nav_toolbar.clear()

        left_spacer = QtWidgets.QWidget()
        left_spacer.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Preferred)
        right_spacer = QtWidgets.QWidget()
        right_spacer.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Preferred)

        language_widget = QtWidgets.QWidget()
        language_layout = QtWidgets.QHBoxLayout(language_widget)
        language_layout.setContentsMargins(0, 0, 0, 0)
        language_layout.setSpacing(4)

        self.btn_lang_fr = QtWidgets.QToolButton()
        self.btn_lang_fr.setIcon(self._load_flag_icon("drapeau_fr.png"))
        self.btn_lang_fr.setToolTip("Français")
        self.btn_lang_fr.setCheckable(True)
        self.btn_lang_fr.setAutoExclusive(True)
        self.btn_lang_fr.setObjectName('lang_fr')

        self.btn_lang_en = QtWidgets.QToolButton()
        self.btn_lang_en.setIcon(self._load_flag_icon("drpeau_en.png"))
        self.btn_lang_en.setToolTip("English")
        self.btn_lang_en.setCheckable(True)
        self.btn_lang_en.setAutoExclusive(True)
        self.btn_lang_en.setObjectName('lang_en')

        self.btn_lang_fr.setIconSize(QtCore.QSize(24, 16))
        self.btn_lang_en.setIconSize(QtCore.QSize(24, 16))
        language_layout.addWidget(self.btn_lang_fr)
        language_layout.addWidget(self.btn_lang_en)
        self.btn_lang_fr.setChecked(True)

        buttons_container = QtWidgets.QWidget()
        buttons_layout = QtWidgets.QHBoxLayout(buttons_container)
        buttons_layout.setContentsMargins(0, 0, 0, 0)
        buttons_layout.setSpacing(12)

        ordered_actions = []
        for action in existing_actions:
            if action.text().strip().lower() == "export":
                continue
            elif action == self.actionMetadonnees:
                continue
            elif action == self.actionEvenements:
                ordered_actions.append(self.actionMetadonnees)
                ordered_actions.append(action)
            else:
                ordered_actions.append(action)

        for action in ordered_actions:
            button = QtWidgets.QToolButton()
            button.setDefaultAction(action)
            button.setProperty("actif", False)
            buttons_layout.addWidget(button)
            action.setData(button)

        self.derusher_label = QtWidgets.QLabel("")
        self.derusher_label.setStyleSheet(
            "color: #F2BFB4; font-weight: bold; font-family: 'Segoe UI', sans-serif;"
            " font-size: 11px; padding-left:12px; padding-right:12px; letter-spacing: 0.3px;"
        )
        self.derusher_label.setMinimumWidth(200)
        self.derusher_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)

        self.campaign_label = QtWidgets.QLabel("")
        self.campaign_label.setStyleSheet(
            "color: #7ec8e3; font-family: 'Segoe UI', sans-serif;"
            " font-size: 11px; padding-left:8px; padding-right:4px; letter-spacing: 0.3px;"
        )
        self.campaign_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.campaign_label.setMinimumWidth(0)

        self.campaign_mode_label = QtWidgets.QLabel("")
        self.campaign_mode_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.campaign_mode_label.setMinimumWidth(0)

        self.systems_label = QtWidgets.QLabel("")
        self.systems_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.systems_label.setMinimumWidth(0)

        self.nav_toolbar.addWidget(language_widget)
        self.nav_toolbar.addWidget(left_spacer)
        self.nav_toolbar.addWidget(buttons_container)
        self.nav_toolbar.addWidget(self.derusher_label)
        self.nav_toolbar.addWidget(self.campaign_label)
        self._campaign_mode_action = self.nav_toolbar.addWidget(self.campaign_mode_label)
        self._campaign_mode_action.setVisible(False)
        self._systems_action = self.nav_toolbar.addWidget(self.systems_label)
        self._systems_action.setVisible(False)
        self.nav_toolbar.addWidget(right_spacer)

        self.nav_toolbar.setStyleSheet("""
            QToolBar {
                background-color: #20415D;
                border-bottom: 2px solid #2778A2;
                padding: 6px 10px;
                spacing: 6px;
            }
            QToolButton {
                background-color: #1b3550;
                color: #F2BFB4;
                font-weight: bold;
                font-family: "Segoe UI Black", "Segoe UI", sans-serif;
                font-size: 11px;
                border: 1px solid #2a4a62;
                border-radius: 5px;
                padding: 6px 18px;
                letter-spacing: 0.5px;
            }
            QToolButton:hover {
                background-color: #2778A2;
                color: #ffffff;
                border-color: #2778A2;
            }
            QToolButton[actif="true"] {
                background-color: #2778A2;
                color: #ffffff;
                font-size: 12px;
                padding: 7px 22px;
                border: 1px solid #F2BFB4;
                border-radius: 5px;
            }
            QToolButton:disabled {
                background-color: #131f2a;
                color: #3a5060;
                border-color: #1e2e3a;
            }
            QToolButton#lang_fr, QToolButton#lang_en {
                background-color: transparent;
                border: 1px solid transparent;
                padding: 2px 4px;
                border-radius: 4px;
            }
            QToolButton#lang_fr:hover, QToolButton#lang_en:hover {
                border-color: #2778A2;
            }
            QToolButton#lang_fr:checked, QToolButton#lang_en:checked {
                background-color: #F2BFB4;
                border: 1px solid #F2BFB4;
                border-radius: 4px;
            }
        """)

        self._setup_action_toolbar()

    def _setup_action_toolbar(self):
        """Crée la toolbar d'actions secondaires (sous la nav) : fichier, campagne."""
        self.action_toolbar = QtWidgets.QToolBar("Actions", self)
        self.action_toolbar.setMovable(False)
        self.action_toolbar.setFloatable(False)
        self.action_toolbar.setObjectName("action_toolbar")
        self.addToolBar(QtCore.Qt.ToolBarArea.TopToolBarArea, self.action_toolbar)

        def _btn(text, tip, name, enabled=True):
            b = QtWidgets.QToolButton()
            b.setText(text)
            b.setToolTip(tip)
            b.setObjectName(name)
            b.setEnabled(enabled)
            return b

        self.btn_sftp        = _btn("KOSMOS Connexion", "Connexion SFTP / Planification déploiement",     "btn_sftp")
        self.btn_notes       = _btn("Notes",            "Notes de session — mémo libre de la campagne",   "btn_notes",       enabled=False)
        self.btn_load_history = _btn("Données historiques",
                                     "Charger les données historiques (clic droit → supprimer temp.json)",
                                     "btn_load_history")
        self.btn_load_history.setContextMenuPolicy(
            QtCore.Qt.ContextMenuPolicy.CustomContextMenu)

        buttons_container = QtWidgets.QWidget()
        buttons_layout = QtWidgets.QHBoxLayout(buttons_container)
        buttons_layout.setContentsMargins(0, 0, 0, 0)
        buttons_layout.setSpacing(4)

        buttons_layout.addWidget(self.btn_sftp)
        buttons_layout.addWidget(self.btn_notes)
        buttons_layout.addStretch()

        buttons_scroll = QtWidgets.QScrollArea()
        buttons_scroll.setWidget(buttons_container)
        buttons_scroll.setWidgetResizable(True)
        buttons_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        buttons_scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        buttons_scroll.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        buttons_scroll.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Preferred
        )
        buttons_scroll.setFixedHeight(36)
        buttons_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        self.btn_generate_temp = QtWidgets.QToolButton()
        self.btn_generate_temp.setText("GÉNÉRER TEMP.JSON")
        self.btn_generate_temp.setToolTip(
            "Générer les _temp.json dans le dossier de l'infoStation chargée")
        self.btn_generate_temp.setObjectName("btn_generate_temp")
        self.btn_generate_temp.setStyleSheet(
            "QToolButton { background-color: #1a5c2a; color: #d0f0d8; font-weight: bold;"
            " font-size: 12px; border: 1px solid #2e9e4a; border-radius: 4px; padding: 4px 12px; }"
            " QToolButton:hover { background-color: #227a38; }"
            " QToolButton:pressed { background-color: #145220; }"
        )
        self.btn_generate_temp.setVisible(False)  # visible seulement après chargement infoStation

        self.btn_synthese_infostation = QtWidgets.QToolButton()
        self.btn_synthese_infostation.setText("Synthèse infoStation")
        self.btn_synthese_infostation.setToolTip(
            "Générer la synthèse infoStation consolidée depuis un dossier de _temp.json")
        self.btn_synthese_infostation.setObjectName("btn_synthese_infostation")
        self.btn_synthese_infostation.setStyleSheet(
            "QToolButton { background-color: #0e4a5e; color: #7dd8f8; font-weight: bold;"
            " font-size: 12px; border: 1px solid #1a7a9e; border-radius: 4px; padding: 4px 12px; }"
            " QToolButton:hover { background-color: #1a6a8e; color: #ffffff; }"
            " QToolButton:pressed { background-color: #0a3a4e; }"
        )

        self.inline_donuts = ProgressToolbarStrip()
        self.btn_generate_temp.setVisible(False)

        # Conteneur unique couvrant toute la toolbar : gauche | centre (donuts) | droite
        _tc = QtWidgets.QWidget()
        _tc_lay = QtWidgets.QHBoxLayout(_tc)
        _tc_lay.setContentsMargins(0, 0, 0, 0)
        _tc_lay.setSpacing(0)
        _tc_lay.addWidget(buttons_scroll, 1)            # gauche — s'étire
        _tc_lay.addStretch(1)                           # espace avant les donuts
        _tc_lay.addWidget(self.inline_donuts, 0,
                          QtCore.Qt.AlignmentFlag.AlignVCenter)
        _tc_lay.addStretch(1)                           # espace après les donuts
        self.btn_sync_metadata = QtWidgets.QToolButton()
        self.btn_sync_metadata.setText("Synchronisation Métadonnées")
        self.btn_sync_metadata.setToolTip(
            "Synchroniser les _temp.json et _habitat.json entre deux dossiers de journée campagne")
        self.btn_sync_metadata.setObjectName("btn_sync_metadata")
        self.btn_sync_metadata.setStyleSheet(
            "QToolButton { background-color: #3a2a0e; color: #f8d87d; font-weight: bold;"
            " font-size: 12px; border: 1px solid #9e7a1a; border-radius: 4px; padding: 4px 12px; }"
            " QToolButton:hover { background-color: #5a4010; color: #ffffff; }"
            " QToolButton:pressed { background-color: #2a1e08; }"
        )

        _tc_lay.addWidget(self.btn_load_history)
        _tc_lay.addWidget(self.btn_synthese_infostation)
        _tc_lay.addWidget(self.btn_sync_metadata)
        _tc_lay.addWidget(self.btn_generate_temp)
        self.action_toolbar.addWidget(_tc)

        self.action_toolbar.setStyleSheet("""
            QToolBar {
                background-color: #111f2e;
                border-bottom: 1px solid #1e3448;
                padding: 3px 10px;
                spacing: 4px;
            }
            QToolBar::separator {
                width: 1px;
                background: #2778A2;
                margin: 4px 6px;
            }
            QToolButton {
                background-color: #162433;
                color: #a0c4d8;
                font-family: "Segoe UI", sans-serif;
                font-size: 11px;
                border: 1px solid #1e3448;
                border-radius: 4px;
                padding: 4px 14px;
            }
            QToolButton:hover {
                background-color: #1e3448;
                color: #d4e8f5;
                border-color: #2778A2;
            }
            QToolButton:disabled {
                color: #3a5568;
                border-color: #1a2e40;
            }
            QToolButton#btn_load_history {
                color: #F2BFB4;
                border-color: #2778A2;
            }
            QToolButton#btn_load_history:hover {
                background-color: #2778A2;
                color: #ffffff;
                border-color: #4a9fcf;
            }
        """)

    def _setup_status_bar(self):
        """Crée la barre de statut avec les compteurs de campagne."""
        sb = self.statusBar()
        sb.setSizeGripEnabled(False)
        sb.setStyleSheet("""
            QStatusBar {
                background-color: #1a3349;
                border-top: 1px solid #2778A2;
                padding: 0 8px;
            }
            QStatusBar::item { border: none; }
        """)

        def _lbl(text="—"):
            lbl = QtWidgets.QLabel(text)
            lbl.setStyleSheet(
                "color: #a0b8c8; font-family: 'Segoe UI', sans-serif;"
                " font-size: 13px; padding: 0 14px;"
            )
            return lbl

        def _sep():
            s = QtWidgets.QLabel("|")
            s.setStyleSheet("color: #2778A2; font-size: 13px; padding: 0 2px;")
            return s

        self._sb_videos = _lbl()
        self._sb_duration = _lbl()

        sb.addPermanentWidget(self._sb_videos)
        sb.addPermanentWidget(_sep())
        sb.addPermanentWidget(self._sb_duration)

    def update_status_bar(self, video_count: int, total_seconds: int, qualified_count: int):
        """Met à jour les trois indicateurs de la barre de statut."""
        h = total_seconds // 3600
        m = (total_seconds % 3600) // 60
        s = total_seconds % 60
        dur_str = f"{h}h {m:02d}m {s:02d}s" if h > 0 else f"{m}m {s:02d}s"
        pct = int(100 * qualified_count / video_count) if video_count > 0 else 0
        lang = getattr(self, 'current_language', 'fr')

        if lang == 'fr':
            video_lbl = f"{video_count} vidéo{'s' if video_count != 1 else ''}"
            dur_lbl = f"Durée totale : {dur_str}"
            qual_lbl = f"Validées : {qualified_count}/{video_count}  ({pct} %)"
        else:
            video_lbl = f"{video_count} video{'s' if video_count != 1 else ''}"
            dur_lbl = f"Total duration: {dur_str}"
            qual_lbl = f"Validated: {qualified_count}/{video_count}  ({pct} %)"

        self._sb_videos.setText(video_lbl)
        self._sb_duration.setText(dur_lbl)

    def _setup_export_progress_bar(self):
        """Barre de progression d'export + bouton STOP, visibles depuis n'importe quelle page."""
        sb = self.statusBar()

        self.export_progress_container = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(self.export_progress_container)
        row.setContentsMargins(0, 0, 8, 0)
        row.setSpacing(8)

        self.export_progress_label = QtWidgets.QLabel("")
        self.export_progress_label.setStyleSheet(
            "color: #e68c14; font-family: 'Segoe UI', sans-serif;"
            " font-size: 12px; font-weight: bold;"
        )

        self.export_progress_bar = QtWidgets.QProgressBar()
        self.export_progress_bar.setFixedWidth(160)
        self.export_progress_bar.setFixedHeight(16)
        self.export_progress_bar.setTextVisible(True)
        self.export_progress_bar.setStyleSheet(
            "QProgressBar { border: 1px solid #e68c14; border-radius: 4px;"
            " background-color: #1a2a3a; color: white; font-size: 10px; }"
            "QProgressBar::chunk { background-color: #e68c14; }"
        )

        self.btn_stop_export = QtWidgets.QPushButton("■ STOP")
        self.btn_stop_export.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.btn_stop_export.setStyleSheet(
            "QPushButton { background-color: #5c1e1e; color: #ff8080; border: 1px solid #D94F38;"
            " border-radius: 4px; padding: 2px 10px; font-size: 10px; font-weight: bold; }"
            "QPushButton:hover { background-color: #7a2e2e; }"
        )

        row.addWidget(self.export_progress_label)
        row.addWidget(self.export_progress_bar)
        row.addWidget(self.btn_stop_export)

        self.export_progress_container.setVisible(False)
        sb.addWidget(self.export_progress_container)

    def show_export_progress(self, text: str = ""):
        """Affiche la barre de progression d'export dans la barre de statut."""
        self.export_progress_label.setText(text)
        self.export_progress_bar.setValue(0)
        self.export_progress_container.setVisible(True)

    def update_export_progress(self, percent: int):
        """Met à jour la valeur de la barre de progression d'export."""
        self.export_progress_bar.setValue(percent)

    def hide_export_progress(self):
        """Masque la barre de progression d'export."""
        self.export_progress_container.setVisible(False)

    def _load_flag_icon(self, filename: str) -> QtGui.QIcon:
        """Charge l'icône drapeau depuis img/filename, retourne une icône vide si absent."""
        path = os.path.join(self.base_path, "img", filename)
        if os.path.exists(path):
            return QtGui.QIcon(path)
        return QtGui.QIcon()

    def update_nav_highlight(self, page):
        """Surligne le bouton de navigation correspondant à la page active."""
        if self.nav_toolbar:
            self.nav_toolbar.clearFocus()
        for page_widget, action in self.button_mapping.items():
            btn = action.data()
            if btn:
                btn.setProperty("actif", (page_widget == page))
                btn.style().unpolish(btn)
                btn.style().polish(btn)

    def update_language_buttons(self, language: str):
        """Met à jour l'état des boutons langue et traduit les textes des actions de navigation."""
        self.current_language = language
        self.btn_lang_fr.setChecked(language == 'fr')
        self.btn_lang_en.setChecked(language == 'en')
        trans = self.translations.get(language, {})
        for attr, key in [
            ('actionAcceuil', 'Accueil'),
            ('actionQualification', 'Qualification'),
            ('actionValidation', 'Validation'),
            ('actionEvenements', 'Événements'),
            ('actionMetadonnees', 'Métadonnées'),
            ('actionA_propos', 'À propos'),
            ('actionExtraction', 'Extraction'),
            ('actionAnalyseHabitat', 'Analyse Habitat'),
        ]:
            action = getattr(self, attr, None)
            if action:
                action.setText(trans.get(key, action.text()))
        self._retranslate_action_toolbar(language)

    _ACTION_TOOLBAR_TEXTS = {
        'fr': {
            'btn_sftp':           ("KOSMOS Connexion",             "Connexion SFTP / Planification déploiement"),
            'btn_notes':          ("Notes",                        "Notes de session — mémo libre de la campagne"),
            'btn_load_history':   ("Données historiques",          "Charger les données historiques (clic droit → supprimer temp.json)"),
            'btn_generate_temp':  ("GÉNÉRER TEMP.JSON",            "Générer les _temp.json dans le dossier de l'infoStation chargée"),
            'btn_sync_metadata':  ("Synchronisation Métadonnées",  "Synchroniser les _temp.json et _habitat.json entre deux dossiers de journée campagne"),
        },
        'en': {
            'btn_sftp':           ("KOSMOS Connection",            "SFTP connection / Deployment planning"),
            'btn_notes':          ("Notes",                        "Session notes — free memo for the campaign"),
            'btn_load_history':   ("Historical data",              "Load historical data (right-click → delete temp.json)"),
            'btn_generate_temp':  ("GENERATE TEMP.JSON",           "Generate _temp.json files in the loaded infoStation folder"),
            'btn_sync_metadata':  ("Metadata Synchronisation",     "Synchronise _temp.json and _habitat.json between two campaign day folders"),
        },
    }

    def _retranslate_action_toolbar(self, language: str):
        """Traduit les boutons de la toolbar d'actions secondaires."""
        texts = self._ACTION_TOOLBAR_TEXTS.get(language, self._ACTION_TOOLBAR_TEXTS['fr'])
        for name, (label, tip) in texts.items():
            btn = getattr(self, name, None)
            if btn:
                btn.setText(label)
                btn.setToolTip(tip)

    def _patch_welcome_logo(self):
        """Remplace label_2 (logo d'accueil) par le logo BenthOS SVG ; cache label (duplicata designer)."""
        svg_path = os.path.join(self.base_path, "img", "logo_benthos.svg")
        if not os.path.isfile(svg_path):
            return

        # Cacher label (chemin designer invalide, toujours vide)
        lbl_dup = self.findChild(QtWidgets.QLabel, "label")
        if lbl_dup:
            lbl_dup.hide()

        # Remplacer label_2 par QSvgWidget
        lbl = self.findChild(QtWidgets.QLabel, "label_2")
        if not lbl:
            return
        parent = lbl.parent()
        layout = parent.layout() if parent else None
        if layout is None:
            return
        idx = layout.indexOf(lbl)
        if idx < 0:
            return
        layout.removeWidget(lbl)
        lbl.hide()
        lbl.deleteLater()
        if _HAS_SVG:
            new_widget = _QSvgWidget(svg_path)
            new_widget.setFixedSize(420, 420)
            new_widget.setStyleSheet("background: transparent;")
        else:
            new_widget = QtWidgets.QLabel()
            pix = QtGui.QPixmap(svg_path)
            if not pix.isNull():
                new_widget.setPixmap(pix.scaled(
                    420, 420,
                    QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                    QtCore.Qt.TransformationMode.SmoothTransformation,
                ))
            new_widget.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
            new_widget.setStyleSheet("background: transparent;")
        layout.insertWidget(idx, new_widget,
                            alignment=QtCore.Qt.AlignmentFlag.AlignCenter)

        # "by KOSMOS" avec petit logo KOSMOS
        by_row = QtWidgets.QWidget()
        by_row.setStyleSheet("background: transparent;")
        by_layout = QtWidgets.QHBoxLayout(by_row)
        by_layout.setContentsMargins(0, 0, 0, 0)
        by_layout.setSpacing(6)
        by_layout.addStretch()
        kosmos_path = os.path.join(self.base_path, "img", "logo_kosmos.png")
        if os.path.isfile(kosmos_path):
            kosmos_icon = QtWidgets.QLabel()
            pix_k = QtGui.QPixmap(kosmos_path).scaled(
                20, 20,
                QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                QtCore.Qt.TransformationMode.SmoothTransformation,
            )
            kosmos_icon.setPixmap(pix_k)
            kosmos_icon.setFixedSize(20, 20)
            kosmos_icon.setStyleSheet("background: transparent;")
            by_layout.addWidget(kosmos_icon)
        by_lbl = QtWidgets.QLabel("by KOSMOS")
        by_lbl.setStyleSheet(
            "color: #8aaabb; font-size: 11px;"
            " font-family: 'Segoe UI', sans-serif; background: transparent;"
        )
        by_layout.addWidget(by_lbl)
        by_layout.addStretch()
        layout.insertWidget(idx + 1, by_row,
                            alignment=QtCore.Qt.AlignmentFlag.AlignCenter)
