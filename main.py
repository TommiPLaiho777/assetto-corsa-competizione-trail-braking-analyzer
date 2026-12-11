"""Advanced Trail Braking \u2013 live ACC coaching dashboard (Windows)."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from datetime import datetime
from dataclasses import replace
from pathlib import Path

import numpy as np
from PyQt5.QtCore import Qt, QTimer, QSettings
from PyQt5.QtWidgets import (QApplication, QCheckBox, QHBoxLayout, QLabel, QLineEdit, QMainWindow,
                             QMessageBox, QPushButton, QVBoxLayout, QWidget)
import pyqtgraph as pg

from acc_memory import acc_process_running
from acc_gear_reader import GearAwareACCSharedMemory
from demo_source import DemoSource
from advanced_engine import EventTracker, Feedback
from calibration_engine import calibrate_live
from coaching_engine import assess
from raw_event_store import encode_event
from stats_ui import BrakingStatsWindow
from mini_hud import MiniHUD
from hud_presentation import describe, POST_RELEASE_OBSERVATION_S
from hud_rhythm import HUDRhythm, HUDCommand
from corner_names import CornerCatalog, CornerNameGate, META_DIR, CONFIG_FILE
from acc_graphics_probe import GraphicsReader
from line_reference import FastlaneReference
from pedal_overlap import PedalOverlapMonitor
from pedal_blip_filter import DownshiftBlipFilter
from overlap_session_stats import OverlapSessionStats
from line_recorder import LineRecorder
from line_hud_coach import LineHUDCoach
from line_coach_memory import LineCoachMemory
from line_history_paths import initialize_history_storage
from brake_repeatability_memory import (BrakeRepeatabilityMemory, create_empty_file, extract_brake_feature)
from track_metadata_store import TrackMetadataStore
from track_registry import BY_ID, normalize_track
from track_manager_dialog import TrackManagerDialog
from acc_static_reader import ACCStaticReader

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
HISTORY = os.path.join(DATA_DIR, "braking_history.jsonl")
IMAGES = os.path.join(BASE_DIR, "images")


class TrailBrakingApp(QMainWindow):
    def __init__(self, mode: str = "demo"):
        super().__init__()
        self.mode = mode
        self.setWindowTitle(f"Advanced Trail Braking 0.3.6.3m | {mode.upper()} rotation coach")
        # Safety hotfix: do not force an overlay above the DirectX game.
        # Use normal desktop/windowed layout during initial validation.
        self.resize(550, 720)
        # Native Windows title bar: its normal minimize control is retained.
        # Detailed GUI stays on top ONLY when the user explicitly requests it.
        self.setWindowFlags(Qt.Window | Qt.WindowMinimizeButtonHint |
                            Qt.WindowMaximizeButtonHint | Qt.WindowCloseButtonHint)
        self.settings = QSettings('AdvancedTrailBraking', 'RotationCoach')
        self._hud_flow = HUDRhythm()
        self._early_exit_checked = False
        self.mini_hud = MiniHUD()  # independent top-level window, not a child
        self.mini_hud.visibilityChanged.connect(self._update_hud_button)
        self.pedal_overlap = PedalOverlapMonitor(relaxed=True)
        self.pedal_blip_filter = DownshiftBlipFilter()
        self.overlap_session = OverlapSessionStats()
        self.line_recorder = LineRecorder(DATA_DIR)
        self.line_hud_coach = LineHUDCoach()
        self.line_memory = None
        self.brake_repeat_memory = None
        self._last_lap_observation = None
        self.track_store = TrackMetadataStore()
        self.static_reader = ACCStaticReader(acc_process_running) if mode == 'live' else None
        self._active_track = None
        self._identity = None
        self._line_recorder_status_at = 0.0
        central = QWidget()
        central.setObjectName('MainCentral')
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)

        window_controls = QHBoxLayout()
        self.btn_hud = QPushButton('Hide Mini HUD')
        self.btn_hud.setToolTip('Show, restore, or hide the independent transparent Mini HUD')
        self.btn_hud.clicked.connect(self.toggle_hud)
        window_controls.addWidget(self.btn_hud)
        self.btn_minimize_details = QPushButton('\u2212 Minimize details')
        self.btn_minimize_details.clicked.connect(self.showMinimized)
        window_controls.addWidget(self.btn_minimize_details)
        layout.addLayout(window_controls)
        self.check_on_top = QCheckBox('Keep detailed GUI on top')
        self.check_on_top.setToolTip('The main analysis window floats on top only while checked. Use ACC borderless/windowed mode for overlays.')
        self.check_on_top.setChecked(self.settings.value('detailsAlwaysOnTop', False, type=bool))
        self.check_on_top.toggled.connect(self.set_details_on_top)
        layout.addWidget(self.check_on_top)
        # A/B test usability without cluttering the HUD itself.
        self.check_corner_bars = QCheckBox('Show 5 corner index bars in Mini HUD (B / S&B / Y / E / R)')
        self.check_corner_bars.setToolTip(
            'Five static indicators; R appears after >=5 earlier comparable same-corner '
            'braking samples. R measures consistency, NOT the fastest pace. The numeric HUD '
            'readout is the overall index. No background or animation.')
        self.check_corner_bars.setChecked(self.settings.value('showCornerBars', True, type=bool))
        self.mini_hud.set_bars_visible(self.check_corner_bars.isChecked())
        self.check_corner_bars.toggled.connect(self._set_corner_bars_visible)
        layout.addWidget(self.check_corner_bars)
        self.check_pedal_overlap = QCheckBox('Pedal overlap light (experimental)')
        self.check_pedal_overlap.setToolTip('Relaxed warnings: both pedals >=20% for 0.50s, or gas >=8% and brake >=5% for 0.75s. Short overlaps only counted as micro; verified downshift blips filtered. Grades unchanged.')
        self.check_pedal_overlap.setChecked(self.settings.value('pedalOverlapEnabled', True, type=bool))
        self.check_pedal_overlap.toggled.connect(self._set_pedal_light_enabled)
        layout.addWidget(self.check_pedal_overlap)
        # One unobtrusive live summary in the details panel; NOT in the alpha Mini HUD.
        # Denominator is completed brake-to-throttle transfers, not running time.
        self.overlap_session_label = QLabel(self.overlap_session.summary().label())
        self.overlap_session_label.setWordWrap(True)
        self.overlap_session_label.setToolTip(
            'Relaxed overlap warning: both pedals >=20% for 0.50s, or gas >=8% and brake >=5% for 0.75s. '
            'Short overlap (micro) is tracked separately without a red flash. '
            'Confirmed downshift auto-blips are filtered. Percent is per completed '
            'brake-to-throttle transition, not percent of driving time. '
            'Archive & New Stint resets counts.')
        self.overlap_session_label.setStyleSheet(
            'color: #e8f0f5; background: #263746; padding: 7px; font-weight: 600;')
        layout.addWidget(self.overlap_session_label)

        # Optional, track-agnostic recording. Only the existing read-only
        # graphics probe and physics sample feed this module. No Mini HUD changes.
        self.check_line_recorder = QCheckBox('Record driving line (live ACC)')
        self.check_line_recorder.setToolTip(
            'Write valid on-track XYZ, progress, speed and pedal data to '
            'data/line_trace.csv. Not available in demo. No AI-line grading.')
        self.check_line_recorder.setChecked(
            self.mode == 'live' and self.settings.value('lineRecorderEnabled', True, type=bool))
        self.check_line_recorder.setEnabled(self.mode == 'live')
        self.check_line_recorder.toggled.connect(self._set_line_recorder_enabled)
        layout.addWidget(self.check_line_recorder)
        self.line_recorder_status = QLabel('Line Recorder: ' + (
            'Waiting for on-track ACC coordinates' if self.mode == 'live'
            else 'Disabled in demo (no game position)'))
        self.line_recorder_status.setWordWrap(True)
        self.line_recorder_status.setStyleSheet('color: #afd7c8; padding: 3px;')
        layout.addWidget(self.line_recorder_status)
        self.check_line_coach = QCheckBox('Line Coach in Mini HUD (experimental)')
        self.check_line_coach.setToolTip(
            'After an entire named corner, compare time, exit speed and the '
            'path to your own fastest OBSERVED passage. With car profile, '
            'the baseline can survive program restarts. '
            'Green=good relative to you, orange=review, red=clear time loss '
            'plus geometric/exit evidence. Not a grip-limit or perfect-line grade. '
            'Without a saved baseline the first complete passage is silent. '
            'No AI-line penalty.')
        self.check_line_coach.setChecked(
            self.mode == 'live' and self.settings.value('lineCoachEnabled', True, type=bool))
        self.check_line_coach.setEnabled(self.mode == 'live')
        self.check_line_coach.toggled.connect(self._set_line_coach_enabled)
        layout.addWidget(self.check_line_coach)
        self.line_car_profile = QLineEdit()
        self.line_car_profile.setPlaceholderText('ACC car: detected automatically (manual fallback if unavailable)')
        self.line_car_profile.setMaxLength(80)
        self.line_car_profile.setText('' if self.mode == 'live' else self.settings.value('lineCoachCarProfile', '', type=str))
        self.line_car_profile.setToolTip(
            'ACC car model is read automatically from read-only static shared memory. '
            'If unavailable, a manual fallback works; without a known car, only session comparisons are used.')
        self.line_car_profile.setStyleSheet(
            'background: #263746; color: white; padding: 5px; border: 1px solid #4d6575;')
        self.line_car_profile.setEnabled(self.mode == 'live')
        self.line_car_profile.editingFinished.connect(self._configure_line_memory)
        layout.addWidget(self.line_car_profile)
        self.line_memory_status = QLabel('Line memory: waiting for ACC car and track')
        self.line_memory_status.setStyleSheet('color: #a8c6d4; padding: 2px;')
        self.line_memory_status.setWordWrap(True)
        layout.addWidget(self.line_memory_status)

        # Initialize permanent disk storage unconditionally at LIVE startup.
        # ACC track/car alignment is needed only to add driving observations.
        self._history_storage_path = None
        self._history_storage_error = None
        if self.mode == 'live':
            try:
                self._history_storage_path = initialize_history_storage(
                    Path(DATA_DIR) / 'line_coach_memory.json')
            except (OSError, ValueError, TypeError, UnicodeError, json.JSONDecodeError) as exc:
                self._history_storage_error = f'{type(exc).__name__}: {exc}'
        self.history_storage_status = QLabel()
        self.history_storage_status.setWordWrap(True)
        self.history_storage_status.setStyleSheet('color: #afd7c8; padding: 2px;')
        layout.addWidget(self.history_storage_status)
        self._show_history_storage_status()
        # Separate R research history is created at LIVE startup, just like
        # the line history. Profiles are enabled only after validated identity.
        self._brake_history_path = None
        self._brake_history_error = None
        if self.mode == 'live' and self._history_storage_path is not None:
            try:
                self._brake_history_path = create_empty_file(
                    self._history_storage_path.with_name('brake_repeatability.json'))
            except (OSError, ValueError, TypeError, UnicodeError, json.JSONDecodeError) as exc:
                self._brake_history_error = f'{type(exc).__name__}: {exc}'
        self.brake_repeat_status = QLabel(
            'R memory: WAITING \u2014 validated ACC car / track needed'
            if self._brake_history_path is not None else
            'R memory: UNAVAILABLE \u2014 ' + (self._brake_history_error or 'permanent storage unavailable'))
        self.brake_repeat_status.setWordWrap(True)
        self.brake_repeat_status.setStyleSheet('color: #afd7c8; padding: 2px;')
        layout.addWidget(self.brake_repeat_status)
        self.btn_open_history = QPushButton('Open permanent history folder')
        self.btn_open_history.clicked.connect(self._open_history_folder)
        self.btn_open_history.setEnabled(self._history_storage_path is not None)
        layout.addWidget(self.btn_open_history)

        self.status = QLabel("SAFE DEMO \u2013 synthetic data only" if mode == "demo"
                             else "LIVE EXPERIMENTAL \u2013 waiting for ACC physics data")
        self.status.setStyleSheet("color: #dee6ee; background: #263746; padding: 7px;")
        layout.addWidget(self.status)
        self.corner_status = QLabel('Corner names: not configured (optional)')
        self.corner_status.setWordWrap(True)
        self.corner_status.setStyleSheet('color: #b0ccdf; padding: 3px;')
        layout.addWidget(self.corner_status)
        self.btn_tracks = QPushButton('Select ACC tracks / download corner names\u2026')
        self.btn_tracks.clicked.connect(self.open_track_manager)
        layout.addWidget(self.btn_tracks)
        self.rating = QLabel("\u2013 / 5")
        self.rating.setAlignment(Qt.AlignCenter)
        self.rating.setStyleSheet("font-size: 36px; font-weight: 700; color: #f1c40f;")
        layout.addWidget(self.rating)
        self.diagnosis = QLabel("ADVANCED: Brake + Steering + Measured Yaw")
        self.diagnosis.setAlignment(Qt.AlignCenter)
        self.diagnosis.setStyleSheet("font-weight: 700; font-size: 15px; color: white;")
        layout.addWidget(self.diagnosis)
        self.detail = QLabel("Advanced grade: measured braking, turn-in and rotation. Exit observation follows.")
        self.detail.setWordWrap(True)
        self.detail.setStyleSheet("color: #cbd6de; padding: 6px;")
        layout.addWidget(self.detail)

        # Primary 0.2.4 coaching: immediate preliminary grade, refined after exit.
        # Legacy 0.2.2 and 0.2.3 shadow are logged separately for comparison.
        self.coaching_status = QLabel("CORNER INDEX 0.3.6.3f: waiting for first braking event")
        self.coaching_status.setWordWrap(True)
        self.coaching_status.setStyleSheet("background: #253b49; color: #bfe5fb; padding: 9px;")
        layout.addWidget(self.coaching_status)
        self.legacy_status = QLabel("Legacy 0.2.2: no event yet")
        self.legacy_status.setStyleSheet("color: #9dafbd; padding: 5px;")
        layout.addWidget(self.legacy_status)

        self.path_plot = pg.PlotWidget(background="#080d12")
        self.path_plot.setLabel("bottom", "Absolute steering input", units="%")
        self.path_plot.setLabel("left", "Brake pedal", units="%")
        self.path_plot.setXRange(0, 100, padding=0)
        self.path_plot.setYRange(0, 100, padding=0)
        self.path_plot.setMouseEnabled(x=False, y=False)
        self.path_plot.showGrid(x=True, y=True, alpha=.20)
        self.path_trace = self.path_plot.plot(pen=pg.mkPen("#35d19b", width=2.5))
        layout.addWidget(self.path_plot, stretch=2)

        self.yaw_plot = pg.PlotWidget(background="#080d12")
        self.yaw_plot.setLabel("bottom", "Event time", units="s")
        self.yaw_plot.setLabel("left", "Measured yaw rate", units="deg/s")
        self.yaw_plot.setMouseEnabled(x=False, y=False)
        self.yaw_plot.showGrid(x=True, y=True, alpha=.20)
        self.yaw_trace = self.yaw_plot.plot(pen=pg.mkPen("#52a8f2", width=2.5))
        layout.addWidget(self.yaw_plot, stretch=1)

        row = QHBoxLayout()
        self.btn_stats = QPushButton("Event Statistics")
        self.btn_stats.clicked.connect(self.show_stats)
        self.btn_reset = QPushButton("Archive & New Stint")
        self.btn_reset.clicked.connect(self.archive_stint)
        row.addWidget(self.btn_stats)
        row.addWidget(self.btn_reset)
        layout.addLayout(row)

        # Only explicit --live can instantiate a Windows mapping reader.
        self.acc = (GearAwareACCSharedMemory(process_guard=acc_process_running)
                    if self.mode == "live" else DemoSource())
        self._corner_reader = None
        self._corner_gate = None
        self._event_corner = None
        self._braking_corner = None
        self._r_brake_started = None
        self._event_r_position = None
        self._r_positional = False
        self._last_corner_status_at = 0.
        # No network calls on launch or while driving. The previously working
        # N24 metadata is a safe legacy fallback until ACC static track identity
        # is available. Geometric gating still protects all displayed names.
        if self.mode == 'live':
            selected=self.track_store.settings()['selected']
            if selected == ['nurburgring_24h']:
                self._set_active_track('nurburgring_24h')
            if (self._corner_reader is None and
                    (self._brake_history_path is not None or self._corner_gate is not None or self.check_line_recorder.isChecked()
                     or self.check_line_coach.isChecked())):
                self._corner_reader = GraphicsReader(acc_process_running)
        else:
            self.corner_status.setText('Corner names: demo never attaches ACC graphics')
        self._configure_line_memory()
        # The static page is polled outside the 25 Hz scoring/HUD path.
        self.identity_timer = QTimer(self)
        self.identity_timer.timeout.connect(self._refresh_identity)
        if self.mode == 'live':
            self.identity_timer.start(2500)
        self._offline_since = None
        self.tracker = EventTracker(post_seconds=POST_RELEASE_OBSERVATION_S)
        self.stats = None
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.on_tick)
        # Disk I/O never runs inside the 25 Hz ACC / Mini HUD tick.
        self.line_memory_timer = QTimer(self)
        self.line_memory_timer.timeout.connect(self._flush_line_memory)
        self.line_memory_timer.start(5000)
        self._last_draw = 0.0
        self.timer.start(40)  # 25Hz, reducing UI work during ACC tests.
        if self.check_on_top.isChecked():
            self.set_details_on_top(True)
        # No need to expose the full analysis panel during driving.
        self.mini_hud.clear_message()
        self.mini_hud.show()

    def _set_corner_bars_visible(self, enabled):
        self.settings.setValue('showCornerBars', bool(enabled))
        self.mini_hud.set_bars_visible(enabled)

    def _set_pedal_light_enabled(self, enabled):
        self.settings.setValue('pedalOverlapEnabled', enabled)
        self.pedal_blip_filter.reset()
        self.pedal_overlap.reset()
        self.mini_hud.set_pedal_light(None, False)

    def _update_pedal_light(self, sample):
        if not self.check_pedal_overlap.isChecked():
            return
        # SAME validated physics packet; no second ACC handle or memory writer.
        # Only the overlap LED is delayed up to ~0.76s for retroactive downshift matching.
        # The existing score/corner-name HUD still updates immediately.
        matured = self.pedal_blip_filter.push(sample.throttle, sample.brake, sample.time,
                                              getattr(sample, 'gear', None))
        for gas, brake, timestamp in matured:
            reading = self.pedal_overlap.update(gas, brake, timestamp)
            if reading.completed is None:
                continue
            # Count each accepted, blip-filtered completed transition ONCE.
            self.overlap_session.record(reading.completed)
            self.overlap_session_label.setText(self.overlap_session.summary().label())
            try:
                destination = (os.path.join(BASE_DIR, 'demo_data')
                               if self.mode == 'demo' else DATA_DIR)
                os.makedirs(destination, exist_ok=True)
                event = reading.completed
                entry = {'timestamp': datetime.now().isoformat(timespec='seconds'),
                         'success': event.success, 'duration_sec': event.duration_sec,
                         'peak_gas_percent': event.peak_gas_percent,
                         'peak_brake_percent': event.peak_brake_percent,
                         'monitor': 'pedal_overlap_v0363m_relaxed', 'mode': self.mode,
                         'severity': event.severity, 'micro_overlap': event.micro_overlap,
                         'gear_filter': getattr(sample, 'gear', None) is not None}
                with open(os.path.join(destination, 'pedal_overlap_history.jsonl'), 'a', encoding='utf-8') as f:
                    f.write(json.dumps(entry) + '\n')
            except OSError:
                pass   # logging failure must never affect ACC or live HUD
        display = self.pedal_overlap.display(sample.time)
        self.mini_hud.set_pedal_light(display.color, display.lit)

    def _show_history_storage_status(self):
        if self.mode != 'live':
            self.history_storage_status.setText('Permanent history: DEMO mode; no ACC history created')
        elif self._history_storage_error:
            self.history_storage_status.setText(
                'Permanent history: SAVE UNAVAILABLE \u2014 ' + self._history_storage_error)
        elif self._history_storage_path is not None:
            self.history_storage_status.setText(
                'Permanent history: READY \u2014 ' + str(self._history_storage_path.parent))
        else:
            self.history_storage_status.setText('Permanent history: NOT INITIALIZED')

    def _open_history_folder(self):
        if self._history_storage_path is None:
            return
        try:
            if sys.platform == 'win32':
                os.startfile(str(self._history_storage_path.parent))
            else:
                from PyQt5.QtGui import QDesktopServices
                from PyQt5.QtCore import QUrl
                if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._history_storage_path.parent))):
                    raise OSError('Could not open folder')
        except OSError as exc:
            self.history_storage_status.setText('Permanent history: folder open failed \u2014 ' + str(exc))

    def _flush_line_memory(self):
        if self.brake_repeat_memory is not None and self.brake_repeat_memory.dirty:
            if not self.brake_repeat_memory.flush():
                self.brake_repeat_status.setText(
                    'R memory: SAVE FAILED/BLOCKED; original JSON and journal preserved')
            else:
                store = self.brake_repeat_memory
                if not self.brake_repeat_status.text().startswith('R: ACTIVE'):
                    self.brake_repeat_status.setText(
                        f'R memory: SAVED \u2014 {sum(store.counts.values())} brake curves, '
                        f'{len(store.counts)} corner/location groups (R requires '
                        f'{store.required_prior_events} comparable prior; confidence improves with 5)')
        if self.line_memory is not None and self.line_memory.dirty:
            if not self.line_memory.flush():
                self.line_memory_status.setText(
                    'Line memory: SAVE FAILED; existing JSON and ledger preserved')
            else:
                store = self.line_memory
                self.line_memory_status.setText(
                    f'Line memory: {len(store.best)} references, '
                    f'{sum(n for n, _, _ in store.aggregates.values())} saved passes, '
                    f'{store.lap_count} timed laps. SAVED: {store.path}')

    def open_track_manager(self):
        dlg=TrackManagerDialog(self.track_store,self)
        dlg.exec_()
        self.refresh_track_after_dialog()

    def refresh_track_after_dialog(self):
        """Re-validate chosen track only after the explicit download UI."""
        if self._active_track:
            self._set_active_track(self._active_track,force=True)

    def _set_active_track(self, track_id, *, force=False):
        if track_id == self._active_track and not force: return
        self._flush_line_memory()
        self._active_track = track_id
        self._last_lap_observation = None
        self._corner_gate = None
        self._event_corner = None
        self.line_hud_coach.set_persistent_best({})
        self.mini_hud.clear_line_result()
        try:
            found=self.track_store.load(track_id) if track_id is not None else None
            if found:
                catalog,ref=found
                self._corner_gate=CornerNameGate(catalog,ref)
                # The first live track may only be identified AFTER startup.
                # Without this late initialization a new track has valid
                # metadata and fastlane, but never receives graphics frames.
                if self.mode == 'live' and self._corner_reader is None:
                    self._corner_reader = GraphicsReader(acc_process_running)
                self.corner_status.setText('Corner names: '+BY_ID[track_id].name+' loaded; waiting for live position alignment')
            else:
                name=BY_ID[track_id].name if track_id in BY_ID else 'unknown track'
                if track_id not in BY_ID:
                    reason='ACC track ID not recognized'
                elif track_id not in self.track_store.settings()['selected']:
                    reason='track not selected'
                elif not self.track_store.has_metadata(track_id):
                    reason='corner names not downloaded'
                elif self.track_store.fastlane_path(track_id) is None:
                    reason='ACC fastlane.ai missing (use Select AI file)'
                else:
                    reason='track files not ready'
                self.corner_status.setText('Corner names: '+name+' \u2014 '+reason)
        except (OSError,ValueError,TypeError,UnicodeError) as exc:
            self.corner_status.setText(f'Corner names OFF: {exc}')
        self._configure_line_memory()

    def _refresh_identity(self):
        if self.static_reader is None: return
        ident=self.static_reader.read()
        if ident is None:
            # A transient missing frame should not erase verified identity.
            # If the ACC process itself has stopped, reset car/track cache.
            if not acc_process_running() and self._identity is not None:
                self._identity=None
                self.line_car_profile.setReadOnly(False)
                self.line_car_profile.setText('')
                self._set_active_track(None)
            return
        raw=normalize_track(ident.track)
        enabled=self.track_store.settings()['selected']
        # N\xfcrburgring GP and N24 might use the same static track ID in
        # some game builds; never blindly label the opposite layout.
        if raw == 'nurburgring' and 'nurburgring_24h' in enabled and 'nurburgring' not in enabled:
            raw='nurburgring_24h'
        if ident != self._identity or raw != self._active_track:
            self._identity=ident
            if raw != self._active_track:
                self._set_active_track(raw)
            else:
                self._configure_line_memory()
        self.line_car_profile.setReadOnly(True)
        if self.line_car_profile.text()!=ident.car:
            self.line_car_profile.setText(ident.car)

    def _configure_line_memory(self):
        """Persist only for a known ACC car and a validated track geometry."""
        self._flush_line_memory()
        self._last_lap_observation = None
        car=(self._identity.car.replace('_', ' ') if self._identity is not None
             else self.line_car_profile.text().strip())
        if self._identity is None:
            self.settings.setValue('lineCoachCarProfile',car)
        self.line_memory=None
        self.brake_repeat_memory=None
        self.brake_repeat_status.setText(
            'R memory: WAITING \u2014 validated ACC car / track needed'
            if self._brake_history_path is not None else
            'R memory: UNAVAILABLE \u2014 ' + (self._brake_history_error or 'permanent storage unavailable'))
        self.line_hud_coach.set_persistent_best({})
        self.mini_hud.clear_line_result()
        if self.mode != 'live':
            self.line_memory_status.setText('Line memory: DEMO (no driving history)')
            return
        if self._history_storage_path is None:
            self.line_memory_status.setText('Line memory: SAVE UNAVAILABLE; see Permanent history status')
            return
        self._configure_repeat_memory(car)
        if self._corner_gate is None or not car:
            missing = ('validated track metadata / fastlane.ai' if self._corner_gate is None
                       else 'ACC car identity')
            self.line_memory_status.setText(
                f'Line memory: awaiting {missing}; no corner/lap data stored yet')
            return
        try:
            fingerprint=hashlib.sha256(self._corner_gate.reference.xyz.tobytes()).hexdigest()
            memory_path=self._history_storage_path
            store=LineCoachMemory(memory_path,
                    track=BY_ID[self._active_track].name,car=car,geometry_sha256=fingerprint)
            if store.blocked:
                self.line_memory_status.setText('Line memory: SAVE BLOCKED \u2014 invalid profile/history; original preserved')
                return
            self.line_memory=store
            self.line_memory_status.setToolTip(f'Permanent user data: {memory_path}\nPass ledger: {store.ledger_path}\nNot deleted during app updates.')
            self.line_hud_coach.set_persistent_best(store.best)
            self.line_memory_status.setText(
                f'Line memory: {len(store.best)} references, {sum(n for n,_,_ in store.aggregates.values())} saved passes, {store.lap_count} timed laps. Permanent: {memory_path.parent}')
        except (OSError, ValueError, TypeError, KeyError) as exc:
            self.line_memory_status.setText(f'Line memory unavailable: {exc}')

    def _configure_repeat_memory(self, car):
        """R works with native lap position when optional AI files are absent."""
        self._braking_corner = None
        self._r_brake_started = None
        self._event_r_position = None
        if self._brake_history_path is None or self._identity is None or not car:
            return
        self._r_positional = self._corner_gate is None
        if self._r_positional:
            # Include raw layout identity; never share fallback with AI geometry.
            fingerprint = hashlib.sha256(
                ('acc-lap-position-v1:' + self._identity.track).encode()).hexdigest()
            track = self._identity.track
        else:
            fingerprint = hashlib.sha256(self._corner_gate.reference.xyz.tobytes()).hexdigest()
            track = BY_ID[self._active_track].name
        try:
            store = BrakeRepeatabilityMemory(self._brake_history_path,
                track=track, car=car, geometry_sha256=fingerprint, required_prior_events=1)
            if store.blocked:
                self.brake_repeat_status.setText('R memory: SAVE BLOCKED; original preserved')
                return
            self.brake_repeat_memory = store
            if self._corner_reader is None:
                self._corner_reader = GraphicsReader(acc_process_running)
            location = 'ACC brake-start position' if self._r_positional else 'named corner'
            self.brake_repeat_status.setText(
                f'R: READY \u2014 {sum(store.counts.values())} stored brakes; {location}. '
                'First pass learns; next comparable pass scores (limited confidence until 5 priors).')
            self.brake_repeat_status.setToolTip(
                f'Permanent R data: {store.path}\nEvent journal: {store.ledger_path}')
        except (OSError, ValueError, TypeError) as exc:
            self.brake_repeat_status.setText(f'R memory unavailable: {exc}')

    def _repeat_feature(self, completed):
        feature = extract_brake_feature(*completed)
        if feature is not None and self._r_positional:
            position = self._event_r_position
            if position is None:
                return None
            feature['entry_position'] = position
        return feature

    def _repeat_number(self):
        if self._r_positional:
            return 1 if self._event_r_position is not None else None
        return self._event_corner.number if self._event_corner is not None else None

    def _capture_brake_location(self, graphics):
        """Run after saving the previous event, including back-to-back braking."""
        if self.tracker.state != 'braking' or not self.tracker.samples:
            return
        started = self.tracker.samples[0].time
        if started != self._r_brake_started:
            self._r_brake_started = started
            self._braking_corner = None
            self._event_r_position = (
                float(graphics.normalized_position) if graphics is not None
                and 0 <= graphics.normalized_position <= 1 else None)
        corner = (self._corner_gate.candidate(time.monotonic())
                  if self._corner_gate is not None else None)
        if corner is not None:
            self._braking_corner = corner

    def _set_line_coach_enabled(self, enabled):
        self.settings.setValue('lineCoachEnabled', bool(enabled))
        self._flush_line_memory()
        self._configure_line_memory()

    def _update_line_coach(self, physics, graphics):
        """Optional read-only path AFTER the established HUD timing path."""
        if not self.check_line_coach.isChecked() or self._corner_gate is None:
            self.mini_hud.clear_line_result()
            return
        if graphics is not None and physics is not None:
            try:
                if self.line_memory is not None and graphics.completed_laps is not None:
                    observed = (graphics.session, graphics.completed_laps)
                    prev = self._last_lap_observation
                    if (prev is not None and prev[0] == observed[0] and
                            observed[1] == prev[1] + 1 and graphics.last_lap_ms is not None):
                        self.line_memory.record_lap(
                            session_id=f'{self.line_recorder.session_id}-{graphics.session}',
                            completed_lap=observed[1], last_ms=graphics.last_lap_ms)
                    self._last_lap_observation = observed
                gate = self._corner_gate
                now = time.monotonic()
                # Existing trusted alignment gate; missing/stale positions
                # yield no grade, not a failure or fabricated location.
                if (gate._last_time is not None and now-gate._last_time < .22
                        and gate.samples):
                    fraction = gate.samples[-1][2]
                    offset = gate.reference.deviation(*graphics.xyz)
                    if offset is not None and offset.distance_m <= 14 and offset.vertical_m <= 6:
                        signed = offset.distance_m * (-1 if offset.side == 'RIGHT' else 1)
                        turn = gate.candidate(now)
                        result = self.line_hud_coach.observe(
                            turn, fraction, signed, physics.speed_kph, physics.time,
                            session=graphics.session, completed_laps=graphics.completed_laps)
                        if self.line_memory is not None and self.line_hud_coach.completed_turn is not None:
                            number, passage = self.line_hud_coach.completed_turn
                            self.line_memory.record(number, passage, self.line_hud_coach.best[number],
                                session_id=self.line_recorder.session_id,
                                lap=(graphics.completed_laps + 1) if graphics.completed_laps is not None else None)
                            self.line_hud_coach.retain_current_best()
                        if result is not None:
                            self.mini_hud.set_line_result(result.text, result.color)
            except (OSError, ValueError, TypeError, OverflowError, FloatingPointError) as exc:
                # Never interrupt ACC or existing Mini HUD, but show the failure
                # in the detailed window instead of silently dropping history.
                self.line_memory_status.setText(
                    f'Line memory: coach observation failed \u2014 {type(exc).__name__}: {exc}')
                self.line_hud_coach.reset()
                self.mini_hud.clear_line_result()
                return
        if physics is not None and self.line_hud_coach.display(physics.time) is None:
            self.mini_hud.clear_line_result()

    def _set_line_recorder_enabled(self, enabled):
        self.settings.setValue('lineRecorderEnabled', bool(enabled))
        if not enabled:
            self.line_recorder.close()  # Flush without destroying session data.
            self.line_recorder_status.setText('Line Recorder: paused; existing CSV preserved')
        else:
            if self.mode == 'live' and self._corner_reader is None:
                self._corner_reader = GraphicsReader(acc_process_running)
            self.line_recorder_status.setText('Line Recorder: waiting for on-track coordinates')

    def _record_line_sample(self, sample, graphics):
        if self.mode != 'live' or not self.check_line_recorder.isChecked():
            return
        # Only a current frame pair, never the last remembered graphics XYZ.
        # Existing scoring/HUD path already ran before this optional work.
        corner = (self._corner_gate.candidate(time.monotonic())
                  if self._corner_gate is not None else None)
        self.line_recorder.record(sample, graphics,
                                  corner_name=corner.display_name if corner else '')
        now = time.monotonic()
        if now - self._line_recorder_status_at > 1.5 or self.line_recorder.last_error:
            self._line_recorder_status_at = now
            self.line_recorder_status.setText('Line Recorder: ' + self.line_recorder.status)

    def _update_hud_button(self):
        if not self.mini_hud.isVisible():
            self.btn_hud.setText('Show Mini HUD')
        elif self.mini_hud.isMinimized():
            self.btn_hud.setText('Restore Mini HUD')
        else:
            self.btn_hud.setText('Hide Mini HUD')

    def toggle_hud(self):
        if not self.mini_hud.isVisible() or self.mini_hud.isMinimized():
            self.mini_hud.showNormal()
        else:
            self.mini_hud.hide()
        self._update_hud_button()

    def set_details_on_top(self, enabled: bool):
        self.settings.setValue('detailsAlwaysOnTop', bool(enabled))
        self.setWindowFlag(Qt.WindowStaysOnTopHint, bool(enabled))
        # On Windows Qt needs to re-show after switching native window flags.
        self.show()
        if enabled:
            self.raise_()

    def _with_event_corner(self, message):
        # Captured at the release, not queried 2.6 seconds later.
        if self._event_corner is None:
            return message
        return replace(message, corner_name=self._event_corner.display_name)

    def _read_corner_position(self):
        if self._corner_reader is None:
            return None
        now = time.monotonic()
        graphics = None
        try:
            graphics = self._corner_reader.read()
            if self._corner_gate is not None:
                self._corner_gate.observe(graphics, now)
        except (OSError, ValueError, TypeError, OverflowError):
            graphics = None
            if self._corner_gate is not None:
                self._corner_gate.reset()
        if self._corner_gate is not None and now - self._last_corner_status_at > 1.5:
            self._last_corner_status_at = now
            self.corner_status.setText('Corner names: ' + self._corner_gate.status)
        return graphics

    def _apply_hud_command(self, command: HUDCommand):
        if command.kind == 'show' and command.message is not None:
            self.mini_hud.set_message(command.message)
        elif command.kind == 'clear':
            self.mini_hud.clear_message()

    def _maybe_revise_early_exit(self, sample):
        """Optional one-time refresh using measured 1.2s of exit telemetry.

        It remains an EARLY estimate, not the authoritative completed result.
        No scoring formula or raw event log is changed.
        """
        if self._early_exit_checked or self.tracker.state != 'exit':
            return
        if sample.time - self.tracker.release_time < 1.22:
            return
        self._early_exit_checked = True
        try:
            early = self._assess_with_r((tuple(self.tracker.samples), self.tracker.release_index),
                                        'final')
            early_text = describe(early)
            if early.score == 5:
                # Short-lived, partial-exit evidence is not a final proof.
                from hud_presentation import HUDMessage
                early_text = replace(early_text, text='Good exit so far')
            self._apply_hud_command(self._hud_flow.revise(self._with_event_corner(early_text), sample.time))
        except (ValueError, TypeError, OverflowError, FloatingPointError):
            pass

    def on_tick(self):
        sample = self.acc.read()
        if sample is None:
            if self.mode == "live":
                if self._offline_since is None:
                    self._offline_since = time.monotonic()
                elif time.monotonic() - self._offline_since > 3.0:
                    # Never blend event histories across lost ACC sessions.
                    self.tracker.reset()
                    self._apply_hud_command(self._hud_flow.reset())
                    self._early_exit_checked = False
                    if self._corner_gate is not None:
                        self._corner_gate.reset()
                    self._event_corner = None
                    self.pedal_blip_filter.reset()
                    self.pedal_overlap.reset()
                    self.mini_hud.set_pedal_light(None, False)
                    self.line_hud_coach.reset()
                    self.mini_hud.clear_line_result()
                if self._offline_since is not None and time.monotonic() - self._offline_since > 0.75:
                    self.pedal_blip_filter.reset()
                    self.pedal_overlap.reset()
                    self.mini_hud.set_pedal_light(None, False)
                    self.mini_hud.clear_line_result()
                self.status.setText(self.acc.connect_error or "Waiting for ACC physics frame\u2026")
            # A lost telemetry feed must not leave old feedback on screen.
            self._apply_hud_command(self._hud_flow.tick(time.monotonic()))
            return
        self._offline_since = None
        graphics = self._read_corner_position()
        self._update_pedal_light(sample)
        prefix = "SYNTHETIC DEMO" if self.mode == "demo" else "ACC LIVE (EXPERIMENTAL)"
        self.status.setText(f"{prefix} | {sample.speed_kph:.0f} km/h | "
                            f"Brake {sample.brake * 100:.0f}% | "
                            f"Yaw {np.degrees(sample.yaw_rate):+.1f}\xb0/s")
        if self.tracker.state == 'braking' and self._corner_gate is not None:
            corner = self._corner_gate.candidate(time.monotonic())
            if corner is not None:
                self._braking_corner = corner
        updates = self.tracker.update(sample)
        for feedback in updates:
            # 0.2.2 immediate feedback and live ACC reader are unchanged.
            # New math runs AFTER the reader/tracker have produced an event.
            completed = (self.tracker.last_completed_event if feedback.phase == "final"
                         else (tuple(self.tracker.samples), self.tracker.release_index))
            # Resolve the verified corner BEFORE scoring so R is visible
            # at first release; the later final result uses the same corner.
            if feedback.phase == "provisional":
                self._event_corner = (self._corner_gate.candidate(time.monotonic())
                                      if self._corner_gate is not None else None) or self._braking_corner
            coach = None
            if completed is not None:
                try:
                    coach = self._assess_with_r(completed, feedback.phase, feedback,
                                                announce=feedback.phase == 'provisional')
                except (ValueError, TypeError, OverflowError, FloatingPointError) as exc:
                    self.coaching_status.setText(f"Coaching unavailable: {exc}")
            self.show_feedback(feedback, coach)
            if feedback.phase == "provisional":
                elapsed = (completed[0][-1].time - completed[0][0].time
                           if completed is not None and completed[0] else 0.0)
                self._hud_flow.new_release(self._with_event_corner(describe(coach)), sample.time, elapsed)
                self._early_exit_checked = False
            if feedback.phase == "final":
                calibration = None
                # The detailed window/history gets the authoritative final
                # result. The glance HUD may UPDATE an existing notice, but
                # must never pop up a stale late result after the next corner.
                self._apply_hud_command(self._hud_flow.revise(self._with_event_corner(describe(coach)), sample.time))
                calibration = None
                if completed is not None:
                    try:
                        calibration = calibrate_live(feedback, *completed)
                    except (ValueError, TypeError, OverflowError, FloatingPointError):
                        # Preserve main coach result even if older shadow fails.
                        pass
                self.save_event(feedback, calibration, coach, completed)
        self._capture_brake_location(graphics)
        # Newest event wins. Never wait for a fully straight vehicle; a new
        # brake automatically hides the previous corner's short feedback.
        self._maybe_revise_early_exit(sample)
        self._apply_hud_command(self._hud_flow.tick(
            sample.time, braking_active=(self.tracker.state == 'braking')))
        # Optional CSV work runs AFTER the established fast HUD response.
        self._record_line_sample(sample, graphics)
        self._update_line_coach(sample, graphics)
        # Live plots are throttled independently of telemetry capture.
        now = time.monotonic()
        if now - self._last_draw >= 0.12:
            self.draw_live_event()
            self._last_draw = now

    def draw_live_event(self):
        points = self.tracker.samples
        if not points:
            return  # Keep completed event visible during idle; do not erase instant feedback.
        x = np.fromiter((abs(s.steer) * 100 for s in points), float)
        y = np.fromiter((s.brake * 100 for s in points), float)
        yaw = np.fromiter((np.degrees(s.yaw_rate) for s in points), float)
        t = np.fromiter((s.time - points[0].time for s in points), float)
        # A genuine percentage axis, not per-corner re-normalization to 100%.
        # Auto-extend the *display range* if large steering is observed.
        self.path_plot.setXRange(0, max(35., float(np.ceil(max(x) / 10.) * 10.)), padding=0)
        self.path_trace.setData(x, y)
        self.yaw_trace.setData(t, yaw)

    def _r_comparison(self, completed, *, announce=False):
        """Read-only comparison using PRIOR history; never add this event here.

        Keep short-lived HUD comparison separate from the end-of-event logging.
        No validated car / track / braking location -> no score.
        """
        store = self.brake_repeat_memory
        if store is None or store.blocked:
            if announce and store is None:
                self.brake_repeat_status.setText(
                    'R: WAITING for validated car, track, and braking location (or storage blocked)')
            return None
        number = self._repeat_number()
        if type(number) is not int:
            if announce:
                self.brake_repeat_status.setText('R: WAITING for brake location / corner identity; no score')
            return None
        if completed is None:
            return None
        feat = self._repeat_feature(completed)
        if feat is None:
            if announce:
                self.brake_repeat_status.setText('R: NO VALID BRAKE TRACE for this event; no score')
            return None
        comparison = store.compare(number, feat)
        if announce and comparison is not None:
            n=comparison['comparable_prior_events']
            location = (f'position {self._event_r_position:.3f}' if self._r_positional
                        else f'corner {number}')
            if comparison['r_index'] is None:
                self.brake_repeat_status.setText(
                    f'R: COLLECTING {location} \u2014 {n}/{comparison["required_prior_events"]} comparable earlier brakes; first pass learns')
            else:
                self.brake_repeat_status.setText(
                    f'R: ACTIVE {location} \u2014 {comparison["r_index"]:.2f}/5, '
                    f'{n} comparable earlier brakes; {comparison["confidence"]} confidence (CONSISTENCY)')
        return comparison

    def _assess_with_r(self, completed, phase, feedback=None, *, announce=False):
        comparison = self._r_comparison(completed, announce=announce)
        r = None if comparison is None else comparison.get('r_index')
        coach = assess(*completed, phase=phase, legacy=feedback, repeatability_score=r)
        if comparison is not None:
            evidence = dict(coach.evidence)
            evidence['repeatability_comparison'] = comparison
            coach = replace(coach, evidence=evidence)
        return coach

    def show_feedback(self, feedback: Feedback, coaching=None):
        old_grade = "\u2013" if feedback.score is None else str(feedback.score)
        self.legacy_status.setText(
            f"Legacy 0.2.2: {old_grade}/5 | {feedback.label} (comparison only)")
        grade = "\u2013" if coaching is None or coaching.score is None else str(coaching.score)
        prefix = "IMMEDIATE / PROVISIONAL" if feedback.phase == "provisional" else "POST-RELEASE REVIEW"
        self.rating.setText(f"{grade} / 5  \xb7  {prefix}")
        self.diagnosis.setText(coaching.label if coaching else "ANALYSIS UNAVAILABLE")
        if coaching is None:
            self.detail.setText("Telemetry event received, but coaching calculation failed.")
            return
        e = coaching.evidence
        detail = (f"Turning on brake: {e.get('turn_during_brake_s', 0):.2f}s | "
                  f"Brake taper: {e.get('brake_taper_pct', 0):.0f}% | "
                  f"Coast: {e.get('coasting_after_release_s', 0):.2f}s\n"
                  f"{coaching.explanation}")
        self.detail.setText(detail)
        idx = e.get('index_1to5')
        idx_text = f'{idx:.2f}/5' if isinstance(idx, (float, int)) else 'not available'
        weight = e.get('index_weight_covered_pct')
        coverage = f'{weight}% of design weights observed' if isinstance(weight, int) else 'unknown coverage'
        self.coaching_status.setText(
            f"NEW CORNER INDEX: {idx_text} | {coverage} | Evidence: {coaching.confidence}\n"
            f"{'Exit progress observed' if e.get('exit_verified') else 'Exit not yet verified'}; " +
            ("R: brake-pattern consistency only, NOT pace.\n"
             if e.get('index_components', {}).get('repeatability') is not None
             else "R: collecting / not comparable, excluded.\n") +
            "Technique heuristic, not proof of the fastest line.")
        color = ("#b8c2cc" if coaching.score is None else
                 "#37d58e" if coaching.score >= 5 else
                 "#f1c40f" if coaching.score >= 3 else "#e76e62")
        self.rating.setStyleSheet(f"font-size: 29px; font-weight: 700; color: {color};")

    def save_event(self, feedback: Feedback, calibration=None, coaching=None, completed=None):
        destination = os.path.join(BASE_DIR, "demo_data") if self.mode == "demo" else DATA_DIR
        history = os.path.join(destination, "braking_history.jsonl")
        os.makedirs(destination, exist_ok=True)
        name = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        entry = feedback.as_log()
        # Compatibility: legacy and 0.2.3 scores are NEVER replaced.
        if calibration is not None:
            entry["calibration"] = calibration.as_log()
        if coaching is not None:
            entry["coaching"] = coaching.as_log()
        entry["timestamp"] = name
        if self._event_corner is not None:
            entry['corner'] = {'name': self._event_corner.display_name,
                               'turn_number': self._event_corner.number,
                               'source': 'RaceIQ experimental ACC segments',
                               'alignment': 'candidate; Windows validation pending'}
        # Replayable independent R observations; no gameplay controls.
        # Compare before recording the current event, which cannot grade itself.
        # Use only the ACC car/track-bound named-corner or position profile.
        if (completed is not None and self._repeat_number() is not None and
                self.brake_repeat_memory is not None):
            try:
                feature = self._repeat_feature(completed)
                number = self._repeat_number()
                if feature is not None and type(number) is int:
                    entry['repeatability'] = self.brake_repeat_memory.compare(number, feature)
                    self.brake_repeat_memory.record(number, feature, event_id=name)
            except (OSError, ValueError, TypeError, OverflowError):
                # A broken R research path must not interfere with the drive.
                self.brake_repeat_status.setText('R memory: record failed; inspect history')
        try:
            with open(history, "a", encoding="utf-8") as fp:
                fp.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError as exc:
            self.status.setText(f"Could not save event: {exc}")
        # Capture actual time series separately for future OFFLINE re-grading.
        # No screenshots, no writes to game memory, no data from other apps.
        if completed is not None:
            try:
                event_samples, release_idx = completed
                raw = encode_event(name, event_samples, release_idx)
                raw_file = os.path.join(destination, "raw_braking_events.jsonl")
                with open(raw_file, "a", encoding="utf-8") as fp:
                    fp.write(json.dumps(raw, ensure_ascii=False) + "\n")
            except (OSError, ValueError, TypeError) as exc:
                self.status.setText(f"Could not save offline replay trace: {exc}")
        if self.stats is not None and self.stats.isVisible():
            self.stats.load_and_plot_data()

    def archive_stint(self):
        if QMessageBox.question(self, "New Stint", "Archive the existing log and start a new stint?",
                                QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return
        try:
            target = os.path.join(BASE_DIR, "demo_data") if self.mode == "demo" else DATA_DIR
            history = os.path.join(target, "braking_history.jsonl")
            os.makedirs(target, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            if os.path.exists(history):
                os.replace(history, os.path.join(target, f"braking_history_{stamp}.jsonl"))
            raw = os.path.join(target, "raw_braking_events.jsonl")
            if os.path.exists(raw):
                os.replace(raw, os.path.join(target, f"raw_braking_events_{stamp}.jsonl"))
            overlap_log = os.path.join(target, "pedal_overlap_history.jsonl")
            if os.path.exists(overlap_log):
                os.replace(overlap_log, os.path.join(target, f"pedal_overlap_history_{stamp}.jsonl"))
            self._flush_line_memory()
            self.line_recorder.archive_and_restart()
            self.line_hud_coach.reset()
            self.mini_hud.clear_line_result()
            self.line_recorder_status.setText('Line Recorder: new stint; waiting for on-track coordinates')
            self.tracker.reset()
            self.pedal_blip_filter.reset()
            self.pedal_overlap.reset()
            self.overlap_session.reset()
            self.overlap_session_label.setText(self.overlap_session.summary().label())
            self.mini_hud.set_pedal_light(None, False)
            self._apply_hud_command(self._hud_flow.reset())
            self._early_exit_checked = False
            self._event_corner = None
            if self._corner_gate is not None:
                self._corner_gate.reset()
            self.mini_hud.clear_message()
            self.rating.setText("\u2013 / 5")
            self.diagnosis.setText("NEW STINT")
            self.detail.setText("Previous event log archived safely in data/.")
            self.coaching_status.setText("CORNER INDEX 0.3.6.3f: waiting for completed event")
            self.legacy_status.setText("Legacy 0.2.2: no event yet")
            self.path_trace.setData([], [])
            self.yaw_trace.setData([], [])
            if self.stats is not None:
                self.stats.load_and_plot_data()
        except OSError as exc:
            QMessageBox.warning(self, "Archive failed", str(exc))

    def closeEvent(self, event):
        self.timer.stop()
        self.line_memory_timer.stop()
        self._flush_line_memory()
        self.line_recorder.close()
        self.pedal_blip_filter.reset()
        self.pedal_overlap.reset()
        self.acc.close()
        if self._corner_reader is not None:
            self._corner_reader.close()
        self.mini_hud.close()
        super().closeEvent(event)

    def show_stats(self):
        if self.stats is None:
            source = (os.path.join(BASE_DIR, "demo_data", "braking_history.jsonl")
                      if self.mode == "demo" else HISTORY)
            self.stats = BrakingStatsWindow(history_file=source)
        self.stats.load_and_plot_data()
        self.stats.show()
        self.stats.raise_()


def main():
    parser = argparse.ArgumentParser(description="Advanced Trail Braking v0.3.6.1")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--demo", action="store_true", help="Synthetic UI demo; never opens ACC memory")
    mode.add_argument("--live", action="store_true", help="Experimental read-only ACC integration")
    args = parser.parse_args()
    chosen_mode = "live" if args.live else "demo"  # fail-safe default
    app = QApplication(sys.argv[:1])
    # Scope dark fills to the analysis window. The Mini HUD must remain alpha.
    app.setStyleSheet("QWidget#MainCentral { background: #17232c; color: white; } "
                      "QMainWindow { background: #17232c; color: white; } "
                      "QPushButton { background: #334d62; color: white; padding: 9px; border-radius: 5px; } "
                      "QPushButton:hover { background: #466985; } "
                      "QCheckBox { color: white; }")
    window = TrailBrakingApp(mode=chosen_mode)
    window.show()
    return app.exec_()


if __name__ == "__main__":
    sys.exit(main())
