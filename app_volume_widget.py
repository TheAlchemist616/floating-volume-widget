"""
Floating per-app volume widget for Windows 10/11.

A frameless, always-on-top desktop widget that shows a slider for the master
device and for every app currently producing sound. Drag it anywhere, adjust
or mute per app. The list auto-refreshes as apps start/stop playing audio.

Features:
    * Per-app + master sliders, mute, collapse (chevron)
    * Live VU meters (real audio level) per row
    * Per-app icons pulled from the running executable
    * Scroll the mouse wheel over a row to nudge its volume
    * Right-click a row: reset to 100%, or mute every other app
    * Output device switcher (header dropdown) to change the default speaker
    * Named presets: save the current mix and re-apply it in one click
    * Quick "mute all / unmute all" actions
    * Global hotkey Ctrl+Alt+M toggles master mute even when hidden
    * Minimize / close to the system tray (only tray "Quit" exits)
    * Fades to semi-transparent when the mouse isn't over it
    * Remembers window position + which rows were collapsed

Setup (one time):
    pip install PyQt6 pycaw comtypes psutil

Run:
    python app_volume_widget.py

To make it a no-console double-clickable .exe later:
    pip install pyinstaller
    pyinstaller --noconsole --onefile app_volume_widget.py
"""

import os
import sys
import json
import ctypes
from ctypes import wintypes, cast, POINTER, c_int, c_wchar_p

import comtypes
from comtypes import CLSCTX_ALL, GUID, COMMETHOD, HRESULT, IUnknown, CoCreateInstance
from pycaw.pycaw import (
    AudioUtilities, IAudioMeterInformation, IMMDeviceEnumerator,
)
from pycaw.constants import CLSID_MMDeviceEnumerator

from PyQt6.QtCore import Qt, QTimer, QFileInfo, QUrl
from PyQt6.QtGui import QIcon, QPixmap, QPainter, QColor, QBrush, QAction, QDesktopServices
from PyQt6.QtWidgets import (
    QApplication, QWidget, QFrame, QVBoxLayout, QHBoxLayout,
    QLabel, QSlider, QPushButton, QSystemTrayIcon, QMenu, QStyle,
    QComboBox, QFileIconProvider, QInputDialog, QLineEdit,
)

# ---- look & feel -----------------------------------------------------------
ACCENT = "#f0a830"          # amber
BG = "#161a21"              # card background
ROW_BG = "#1f2530"
ROW_ACTIVE_BG = "#27313f"   # row tint while the app is producing sound
TEXT = "#e6e9ef"
MUTED = "#6b7280"
METER_DECAY = 0.06          # how fast VU meters fall back per tick
ACTIVE_PEAK = 0.01          # peak above which a row counts as "active"
REFRESH_MS = 1500           # how often to rescan audio sessions
METER_MS = 80               # how often to repaint VU meters
FADE_OPACITY = 0.55         # opacity when the mouse is away
WHEEL_STEP = 2              # % per wheel notch

DONATE_URL = "https://ko-fi.com/thealchemicgamer"   # donation page

CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".app_volume_widget.json")

# global hotkey: Ctrl+Alt+M
HOTKEY_ID = 1
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000
VK_M = 0x4D
WM_HOTKEY = 0x0312


# ---- config persistence ----------------------------------------------------
def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(data):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception:
        pass


# ---- default-device switching (undocumented IPolicyConfig) -----------------
class IPolicyConfig(IUnknown):
    _iid_ = GUID("{f8679f50-850a-41cf-9c72-430f290290c8}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetMixFormat"),
        COMMETHOD([], HRESULT, "GetDeviceFormat"),
        COMMETHOD([], HRESULT, "ResetDeviceFormat"),
        COMMETHOD([], HRESULT, "SetDeviceFormat"),
        COMMETHOD([], HRESULT, "GetProcessingPeriod"),
        COMMETHOD([], HRESULT, "SetProcessingPeriod"),
        COMMETHOD([], HRESULT, "GetShareMode"),
        COMMETHOD([], HRESULT, "SetShareMode"),
        COMMETHOD([], HRESULT, "GetPropertyValue"),
        COMMETHOD([], HRESULT, "SetPropertyValue"),
        COMMETHOD([], HRESULT, "SetDefaultEndpoint",
                  (["in"], c_wchar_p, "wszDeviceId"),
                  (["in"], c_int, "eRole")),
        COMMETHOD([], HRESULT, "SetEndpointVisibility"),
    ]


CLSID_PolicyConfigClient = GUID("{870af99c-171d-4f9e-af0d-e63df40c2bc9}")


def set_default_device(device_id):
    """Make device_id the default output for console/multimedia/comms roles."""
    try:
        pc = CoCreateInstance(
            CLSID_PolicyConfigClient, interface=IPolicyConfig, clsctx=CLSCTX_ALL
        )
        for role in (0, 1, 2):  # eConsole, eMultimedia, eCommunications
            pc.SetDefaultEndpoint(device_id, role)
        return True
    except Exception:
        return False


# ---- audio helpers ---------------------------------------------------------
def get_master_device():
    """Return the default-output AudioDevice (has .EndpointVolume / ._dev)."""
    try:
        return AudioUtilities.GetSpeakers()
    except Exception:
        return None


def make_meter(immdevice):
    """IAudioMeterInformation for a raw IMMDevice, or None."""
    try:
        itf = immdevice.Activate(IAudioMeterInformation._iid_, CLSCTX_ALL, None)
        return cast(itf, POINTER(IAudioMeterInformation))
    except Exception:
        return None


def list_render_devices():
    """Return ([(id, name), ...], current_default_id) for active outputs."""
    try:
        enum = comtypes.CoCreateInstance(
            CLSID_MMDeviceEnumerator, IMMDeviceEnumerator,
            comtypes.CLSCTX_INPROC_SERVER,
        )
        coll = enum.EnumAudioEndpoints(0, 0x1)  # eRender, DEVICE_STATE_ACTIVE
        ids = {coll.Item(i).GetId() for i in range(coll.GetCount())}
        try:
            current = enum.GetDefaultAudioEndpoint(0, 0).GetId()
        except Exception:
            current = None
    except Exception:
        return [], None

    out = []
    try:
        for d in AudioUtilities.GetAllDevices():
            if d.id in ids:
                out.append((d.id, d.FriendlyName))
    except Exception:
        pass
    return out, current


_icon_provider = None
_icon_cache = {}


def app_icon(exe_path):
    """QIcon for an executable path (cached), or None."""
    global _icon_provider
    if not exe_path:
        return None
    if exe_path in _icon_cache:
        return _icon_cache[exe_path]
    icon = None
    try:
        if _icon_provider is None:
            _icon_provider = QFileIconProvider()
        ic = _icon_provider.icon(QFileInfo(exe_path))
        if not ic.isNull():
            icon = ic
    except Exception:
        icon = None
    _icon_cache[exe_path] = icon
    return icon


def friendly_name(session):
    proc = session.Process
    if proc:
        try:
            n = proc.name()
            if n.lower().endswith(".exe"):
                n = n[:-4]
            return n[:1].upper() + n[1:]
        except Exception:
            pass
    return "System Sounds"


def session_exe(session):
    try:
        return session.Process.exe() if session.Process else None
    except Exception:
        return None


# ---- a thin live audio-level bar -------------------------------------------
class PeakMeter(QWidget):
    def __init__(self):
        super().__init__()
        self.level = 0.0
        self.setFixedHeight(3)

    def set_level(self, v):
        """Rise instantly to a new peak, decay gradually back down."""
        v = max(0.0, min(1.0, v))
        new = v if v >= self.level else max(v, self.level - METER_DECAY)
        if abs(new - self.level) > 0.003:
            self.level = new
            self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(QColor("#2c3340")))
        p.drawRoundedRect(self.rect(), 1.5, 1.5)
        if self.level > 0:
            w = int(self.width() * self.level)
            p.setBrush(QBrush(QColor(ACCENT)))
            p.drawRoundedRect(0, 0, w, self.height(), 1.5, 1.5)
        p.end()


# ---- one row = one slider --------------------------------------------------
class VolumeRow(QFrame):
    def __init__(self, name, accent_label=False, icon=None,
                 is_app=False, app_name=None, start_collapsed=False,
                 compact=False):
        super().__init__()
        self._dragging = False
        self._collapsed = False
        self._compact = compact
        self._active = False
        self._icon = icon
        self.is_app = is_app
        self.app_name = app_name
        self._getv = self._setv = self._getm = self._setm = self._getpeak = None

        self.setObjectName("row")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 6, 10, 6)
        lay.setSpacing(7)

        self.collapse = QPushButton("▼")  # chevron down
        self.collapse.setFixedWidth(18)
        self.collapse.setObjectName("chevron")
        self.collapse.setCursor(Qt.CursorShape.PointingHandCursor)
        self.collapse.clicked.connect(self._toggle_collapse)
        lay.addWidget(self.collapse)

        self.iconlbl = QLabel()
        self.iconlbl.setFixedWidth(20)
        if icon is not None:
            self.iconlbl.setPixmap(icon.pixmap(18, 18))
        else:
            self.iconlbl.setVisible(False)
        lay.addWidget(self.iconlbl)

        self.mute = QPushButton("\U0001F50A")  # speaker
        self.mute.setFixedWidth(28)
        self.mute.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mute.clicked.connect(self._toggle_mute)
        lay.addWidget(self.mute)

        col = QVBoxLayout()
        col.setSpacing(2)
        self.label = QLabel(name)
        if accent_label:
            self.label.setStyleSheet(f"color:{ACCENT}; font-weight:600;")
        col.addWidget(self.label)

        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 100)
        self.slider.setSingleStep(WHEEL_STEP)
        self.slider.setPageStep(WHEEL_STEP)
        self.slider.sliderPressed.connect(lambda: setattr(self, "_dragging", True))
        self.slider.sliderReleased.connect(lambda: setattr(self, "_dragging", False))
        self.slider.valueChanged.connect(self._on_change)
        col.addWidget(self.slider)

        self.meter = PeakMeter()
        col.addWidget(self.meter)
        lay.addLayout(col, 1)

        self.pct = QLabel("0%")
        self.pct.setFixedWidth(36)
        self.pct.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(self.pct)

        # right-click menu
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._context_menu)

        self.set_compact(compact)
        if start_collapsed:
            self._toggle_collapse()

    def bind(self, getv, setv, getm, setm, getpeak=None):
        self._getv, self._setv, self._getm, self._setm = getv, setv, getm, setm
        self._getpeak = getpeak

    def pull(self):
        """Refresh UI from the live audio state (skips slider while dragging)."""
        try:
            muted = self._getm()
        except Exception:
            muted = False
        self.mute.setText("\U0001F507" if muted else "\U0001F50A")

        if self._dragging:
            return
        try:
            v = int(round(self._getv() * 100))
        except Exception:
            return
        self.slider.blockSignals(True)
        self.slider.setValue(v)
        self.slider.blockSignals(False)
        self.pct.setText(f"{v}%")
        self.slider.setStyleSheet(_slider_style(muted))

    def update_meter(self):
        if self._getpeak is None:
            return
        try:
            peak = self._getpeak()
        except Exception:
            return
        # highlight rows that are actually producing sound (apps only)
        if self.is_app:
            self.set_active(peak > ACTIVE_PEAK)
        if not self._collapsed and not self._compact:
            self.meter.set_level(peak)

    def set_active(self, active):
        if active == self._active:
            return
        self._active = active
        self.setProperty("active", "true" if active else "false")
        self.style().unpolish(self)
        self.style().polish(self)

    def set_compact(self, compact):
        self._compact = compact
        self.iconlbl.setVisible(bool(self._icon) and not compact)
        if not self._collapsed:
            self.meter.setVisible(not compact)

    def _on_change(self, val):
        self.pct.setText(f"{val}%")
        if self._setv:
            try:
                self._setv(val / 100.0)
            except Exception:
                pass

    def _toggle_mute(self):
        if self._getm and self._setm:
            try:
                self._setm(not self._getm())
            except Exception:
                pass
            self.pull()

    def _toggle_collapse(self):
        self._collapsed = not self._collapsed
        for w in (self.slider, self.pct):
            w.setVisible(not self._collapsed)
        self.meter.setVisible(not self._collapsed and not self._compact)
        self.collapse.setText("▶" if self._collapsed else "▼")
        win = self.window()
        if win is not None:
            if hasattr(win, "note_collapse"):
                win.note_collapse()
            win.adjustSize()

    def wheelEvent(self, e):
        if self._setv is None:
            return
        step = WHEEL_STEP if e.angleDelta().y() > 0 else -WHEEL_STEP
        self.slider.setValue(max(0, min(100, self.slider.value() + step)))
        e.accept()

    def _context_menu(self, pos):
        win = self.window()
        soloed = getattr(win, "_soloed", None) is not None
        menu = QMenu(self)
        reset = menu.addAction("Reset to 100%")
        solo = mute_others = clear_solo = None
        if self.is_app:
            solo = menu.addAction("Solo this app")
            mute_others = menu.addAction("Mute all other apps")
        if soloed:
            clear_solo = menu.addAction("Clear solo")
        act = menu.exec(self.mapToGlobal(pos))
        if act is None:
            return
        if act is reset and self._setv:
            self.slider.setValue(100)
        elif act is solo and hasattr(win, "solo"):
            win.solo(self)
        elif act is mute_others and hasattr(win, "mute_others"):
            win.mute_others(self)
        elif act is clear_solo and hasattr(win, "clear_solo"):
            win.clear_solo()


def _slider_style(muted):
    fill = MUTED if muted else ACCENT
    return f"""
        QSlider::groove:horizontal {{
            height: 5px; border-radius: 2px; background: #2c3340;
        }}
        QSlider::sub-page:horizontal {{
            height: 5px; border-radius: 2px; background: {fill};
        }}
        QSlider::handle:horizontal {{
            width: 13px; height: 13px; margin: -4px 0;
            border-radius: 7px; background: {TEXT};
        }}
    """


# ---- main widget -----------------------------------------------------------
class Mixer(QWidget):
    def __init__(self):
        super().__init__()
        self.rows = {}
        self._drag_offset = None
        self._moved = False

        self.cfg = load_config()
        self.collapsed_names = set(self.cfg.get("collapsed", []))
        self.fade_enabled = self.cfg.get("fade", True)
        self.presets = dict(self.cfg.get("presets", {}))
        self.compact = self.cfg.get("compact", False)
        self._soloed = None          # app_name currently soloed, or None
        self._solo_backup = None     # mute states to restore on clear

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMinimumWidth(320)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        self.card = QFrame()
        self.card.setObjectName("card")
        outer.addWidget(self.card)

        self.cl = QVBoxLayout(self.card)
        self.cl.setContentsMargins(8, 8, 8, 8)
        self.cl.setSpacing(6)

        # header
        header = QHBoxLayout()
        title = QLabel("Volume")
        title.setStyleSheet(f"color:{TEXT}; font-weight:700; font-size:13px;")
        header.addWidget(title)

        self.device_box = QComboBox()
        self.device_box.setObjectName("devbox")
        self.device_box.setMaximumWidth(150)
        self.device_box.setCursor(Qt.CursorShape.PointingHandCursor)
        self.device_box.activated.connect(self._device_changed)
        header.addWidget(self.device_box, 1)

        self.donate_btn = QPushButton("♥")  # heart
        self.donate_btn.setFixedSize(22, 22)
        self.donate_btn.setObjectName("donate")
        self.donate_btn.setToolTip("Support / donate")
        self.donate_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.donate_btn.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(DONATE_URL))
        )
        header.addWidget(self.donate_btn)

        self.preset_btn = QPushButton("★")  # star
        self.preset_btn.setFixedSize(22, 22)
        self.preset_btn.setObjectName("preset")
        self.preset_btn.setToolTip("Presets")
        self.preset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.preset_btn.clicked.connect(self._preset_menu)
        header.addWidget(self.preset_btn)

        minimize = QPushButton("—")  # em dash
        minimize.setFixedSize(22, 22)
        minimize.setObjectName("min")
        minimize.setCursor(Qt.CursorShape.PointingHandCursor)
        minimize.clicked.connect(self.hide_to_tray)
        header.addWidget(minimize)

        close = QPushButton("✕")
        close.setFixedSize(22, 22)
        close.setObjectName("close")
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.clicked.connect(self.hide_to_tray)
        header.addWidget(close)
        self.cl.addLayout(header)

        self.setStyleSheet(f"""
            QFrame#card {{ background:{BG}; border-radius:12px; }}
            QFrame#row {{ background:{ROW_BG}; border-radius:8px; border:1px solid transparent; }}
            QFrame#row[active="true"] {{ background:{ROW_ACTIVE_BG}; border:1px solid {ACCENT}; }}
            QLabel {{ color:{TEXT}; font-size:12px; }}
            QPushButton {{ color:{TEXT}; background:transparent; border:none; font-size:14px; }}
            QPushButton#close {{ color:{MUTED}; border-radius:11px; font-size:12px; }}
            QPushButton#close:hover {{ background:#c0392b; color:white; }}
            QPushButton#min {{ color:{MUTED}; border-radius:11px; font-size:13px; }}
            QPushButton#min:hover {{ background:#2c3340; color:{TEXT}; }}
            QPushButton#preset {{ color:{MUTED}; border-radius:11px; font-size:13px; }}
            QPushButton#preset:hover {{ background:#2c3340; color:{ACCENT}; }}
            QPushButton#donate {{ color:{MUTED}; border-radius:11px; font-size:13px; }}
            QPushButton#donate:hover {{ background:#2c3340; color:#ff5c8a; }}
            QPushButton#chevron {{ color:{MUTED}; font-size:10px; }}
            QPushButton#chevron:hover {{ color:{TEXT}; }}
            QComboBox#devbox {{
                color:{TEXT}; background:#2c3340; border-radius:6px;
                padding:2px 6px; font-size:11px;
            }}
            QComboBox#devbox QAbstractItemView {{
                background:{ROW_BG}; color:{TEXT}; selection-background-color:{ACCENT};
            }}
        """)

        self._populate_devices()
        self._build_tray()
        self._register_hotkey()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(REFRESH_MS)

        self.meter_timer = QTimer(self)
        self.meter_timer.timeout.connect(self._tick_meters)
        self.meter_timer.start(METER_MS)

        self.refresh()

        # restore position
        pos = self.cfg.get("pos")
        if pos and len(pos) == 2:
            self.adjustSize()
            self.move(int(pos[0]), int(pos[1]))

        if self.fade_enabled:
            self.setWindowOpacity(FADE_OPACITY)

    # ---- output device dropdown -------------------------------------------
    def _populate_devices(self):
        self.device_box.blockSignals(True)
        self.device_box.clear()
        self._device_ids = []
        devices, current = list_render_devices()
        for i, (dev_id, name) in enumerate(devices):
            self.device_box.addItem(name)
            self._device_ids.append(dev_id)
            if dev_id == current:
                self.device_box.setCurrentIndex(i)
        if not devices:
            self.device_box.setVisible(False)
        self.device_box.blockSignals(False)

    def _device_changed(self, index):
        if 0 <= index < len(self._device_ids):
            set_default_device(self._device_ids[index])

    # ---- system tray -------------------------------------------------------
    def _build_tray(self):
        self.tray = QSystemTrayIcon(self)
        self.tray.setIcon(self._tray_icon())
        self.tray.setToolTip("Volume Mixer")

        menu = QMenu()
        show_act = QAction("Show", self)
        show_act.triggered.connect(self.show_from_tray)
        self.fade_act = QAction("Fade when idle", self, checkable=True)
        self.fade_act.setChecked(self.fade_enabled)
        self.fade_act.triggered.connect(self._toggle_fade)
        self.compact_act = QAction("Compact mode", self, checkable=True)
        self.compact_act.setChecked(self.compact)
        self.compact_act.triggered.connect(self._toggle_compact)
        quit_act = QAction("Quit", self)
        quit_act.triggered.connect(self._quit)
        menu.addAction(show_act)
        menu.addAction(self.fade_act)
        menu.addAction(self.compact_act)
        menu.addSeparator()
        menu.addAction(quit_act)
        self.tray.setContextMenu(menu)

        self.tray.activated.connect(self._tray_activated)
        self.tray.show()

    def _tray_icon(self):
        """Draw a small amber speaker dot so we don't depend on an icon file."""
        pix = QPixmap(32, 32)
        pix.fill(QColor(0, 0, 0, 0))
        p = QPainter(pix)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setBrush(QBrush(QColor(ACCENT)))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(4, 4, 24, 24)
        p.end()
        return QIcon(pix)

    def _tray_activated(self, reason):
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.show_from_tray()

    def hide_to_tray(self):
        self.save_state()
        self.hide()

    def show_from_tray(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self._populate_devices()  # devices may have changed while hidden

    def _toggle_fade(self, checked):
        self.fade_enabled = checked
        self.setWindowOpacity(FADE_OPACITY if checked and not self.underMouse() else 1.0)
        self.save_state()

    # ---- global hotkey (Ctrl+Alt+M -> master mute) ------------------------
    def _register_hotkey(self):
        try:
            self._hwnd = int(self.winId())
            ctypes.windll.user32.RegisterHotKey(
                self._hwnd, HOTKEY_ID,
                MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_M,
            )
        except Exception:
            self._hwnd = None

    def _unregister_hotkey(self):
        try:
            if getattr(self, "_hwnd", None):
                ctypes.windll.user32.UnregisterHotKey(self._hwnd, HOTKEY_ID)
        except Exception:
            pass

    def nativeEvent(self, eventType, message):
        try:
            if eventType == b"windows_generic_MSG":
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                    self._toggle_master_mute()
                    return True, 0
        except Exception:
            pass
        return False, 0

    def _toggle_master_mute(self):
        dev = get_master_device()
        if dev is None:
            return
        try:
            ep = dev.EndpointVolume
            ep.SetMute(not bool(ep.GetMute()), None)
        except Exception:
            return
        row = self.rows.get("__master__")
        if row:
            row.pull()

    # ---- fade on hover -----------------------------------------------------
    def enterEvent(self, _e):
        if self.fade_enabled:
            self.setWindowOpacity(1.0)

    def leaveEvent(self, _e):
        if self.fade_enabled:
            self.setWindowOpacity(FADE_OPACITY)

    # window dragging anywhere on the background
    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e):
        if self._drag_offset and (e.buttons() & Qt.MouseButton.LeftButton):
            self.move(e.globalPosition().toPoint() - self._drag_offset)
            self._moved = True

    def mouseReleaseEvent(self, e):
        self._drag_offset = None
        if self._moved:
            self._moved = False
            self.save_state()

    # ---- row bookkeeping ---------------------------------------------------
    def _add_row(self, key, name, accent=False, icon=None,
                 is_app=False, app_name=None):
        start_collapsed = bool(app_name and app_name in self.collapsed_names)
        row = VolumeRow(name, accent_label=accent, icon=icon,
                        is_app=is_app, app_name=app_name,
                        start_collapsed=start_collapsed, compact=self.compact)
        self.rows[key] = row
        self.cl.addWidget(row)
        return row

    def note_collapse(self):
        """Rebuild the persisted set of collapsed app names from live rows."""
        self.collapsed_names = {
            r.app_name for r in self.rows.values()
            if r.is_app and r.app_name and r._collapsed
        }
        self.save_state()

    def mute_others(self, keep_row):
        for key, row in self.rows.items():
            if row is keep_row or key == "__master__":
                continue
            if row._getm and row._setm:
                try:
                    row._setm(True)
                except Exception:
                    pass
                row.pull()

    # ---- presets -----------------------------------------------------------
    def _preset_menu(self):
        menu = QMenu(self)
        if self.presets:
            for name in sorted(self.presets):
                act = menu.addAction(name)
                act.triggered.connect(lambda _=False, n=name: self.apply_preset(n))
            menu.addSeparator()
        menu.addAction("Save current as…").triggered.connect(self.save_preset)
        if self.presets:
            sub = menu.addMenu("Delete")
            for name in sorted(self.presets):
                sub.addAction(name).triggered.connect(
                    lambda _=False, n=name: self.delete_preset(n)
                )
        menu.addSeparator()
        menu.addAction("Mute all").triggered.connect(lambda: self.set_all_muted(True))
        menu.addAction("Unmute all").triggered.connect(lambda: self.set_all_muted(False))
        menu.exec(self.preset_btn.mapToGlobal(self.preset_btn.rect().bottomLeft()))

    def _capture_state(self):
        """Snapshot master + per-app volume/mute keyed by app name."""
        snap = {"apps": {}}
        for key, row in self.rows.items():
            if row._getv is None:
                continue
            try:
                vol = float(row._getv())
                mute = bool(row._getm())
            except Exception:
                continue
            if key == "__master__":
                snap["master"] = {"vol": vol, "mute": mute}
            elif row.app_name:
                snap["apps"][row.app_name] = {"vol": vol, "mute": mute}
        return snap

    def save_preset(self):
        name, ok = QInputDialog.getText(
            self, "Save preset", "Preset name:", QLineEdit.EchoMode.Normal
        )
        name = name.strip()
        if not ok or not name:
            return
        self.presets[name] = self._capture_state()
        self.save_state()

    def apply_preset(self, name):
        snap = self.presets.get(name)
        if not snap:
            return
        master = snap.get("master")
        apps = snap.get("apps", {})
        for key, row in self.rows.items():
            target = master if key == "__master__" else apps.get(row.app_name)
            if not target:
                continue
            try:
                if row._setv:
                    row._setv(float(target["vol"]))
                if row._setm:
                    row._setm(bool(target["mute"]))
            except Exception:
                pass
            row.pull()

    def delete_preset(self, name):
        if name in self.presets:
            del self.presets[name]
            self.save_state()

    def set_all_muted(self, muted):
        for row in self.rows.values():
            if row._getm and row._setm:
                try:
                    row._setm(muted)
                except Exception:
                    pass
                row.pull()

    # ---- solo / compact ----------------------------------------------------
    def solo(self, keep_row):
        """Mute every other app, remembering prior state so it can be undone."""
        if self._soloed is None:
            self._solo_backup = {}
            for key, row in self.rows.items():
                if key == "__master__" or not row._getm:
                    continue
                try:
                    self._solo_backup[key] = bool(row._getm())
                except Exception:
                    pass
        self._soloed = keep_row.app_name
        for key, row in self.rows.items():
            if key == "__master__" or not row._setm:
                continue
            try:
                row._setm(row is not keep_row)
            except Exception:
                pass
            row.pull()

    def clear_solo(self):
        if self._soloed is None:
            return
        backup = self._solo_backup or {}
        for key, row in self.rows.items():
            if key not in backup or not row._setm:
                continue
            try:
                row._setm(backup[key])
            except Exception:
                pass
            row.pull()
        self._soloed = None
        self._solo_backup = None

    def _toggle_compact(self, checked):
        self.compact = checked
        for row in self.rows.values():
            row.set_compact(checked)
        self.adjustSize()
        self.save_state()

    def _tick_meters(self):
        if not self.isVisible():
            return
        for row in self.rows.values():
            row.update_meter()

    def refresh(self):
        keep = set()

        # master device
        dev = get_master_device()
        if dev is not None:
            try:
                ep = dev.EndpointVolume
            except Exception:
                ep = None
            if ep is not None:
                key = "__master__"
                keep.add(key)
                row = self.rows.get(key) or self._add_row(key, "Master", accent=True)
                meter = make_meter(dev._dev)
                row.bind(
                    lambda e=ep: e.GetMasterVolumeLevelScalar(),
                    lambda f, e=ep: e.SetMasterVolumeLevelScalar(f, None),
                    lambda e=ep: bool(e.GetMute()),
                    lambda b, e=ep: e.SetMute(b, None),
                    (lambda m=meter: m.GetPeakValue()) if meter else None,
                )
                row.pull()

        # per-app sessions
        try:
            sessions = AudioUtilities.GetAllSessions()
        except Exception:
            sessions = []

        for s in sessions:
            vol = s.SimpleAudioVolume
            if vol is None:
                continue
            pid = s.Process.pid if s.Process else 0
            name = friendly_name(s)
            key = f"app-{pid}-{name}"
            keep.add(key)
            if key not in self.rows:
                icon = app_icon(session_exe(s))
                row = self._add_row(key, name, icon=icon, is_app=True, app_name=name)
            else:
                row = self.rows[key]
            meter = None
            try:
                meter = s._ctl.QueryInterface(IAudioMeterInformation)
            except Exception:
                meter = None
            row.bind(
                lambda v=vol: v.GetMasterVolume(),
                lambda f, v=vol: v.SetMasterVolume(f, None),
                lambda v=vol: bool(v.GetMute()),
                lambda b, v=vol: v.SetMute(b, None),
                (lambda m=meter: m.GetPeakValue()) if meter else None,
            )
            row.pull()

        # drop rows whose app stopped producing sound
        for key in list(self.rows):
            if key not in keep:
                self.rows[key].setParent(None)
                del self.rows[key]

        self.adjustSize()

    # ---- persistence / shutdown -------------------------------------------
    def save_state(self):
        p = self.pos()
        save_config({
            "pos": [p.x(), p.y()],
            "collapsed": sorted(self.collapsed_names),
            "fade": self.fade_enabled,
            "presets": self.presets,
            "compact": self.compact,
        })

    def _quit(self):
        self.save_state()
        self._unregister_hotkey()
        QApplication.instance().quit()


def main():
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)  # only the tray "Quit" exits
    w = Mixer()
    # if no saved position, start near the bottom-right of the primary screen
    if not w.cfg.get("pos"):
        geo = app.primaryScreen().availableGeometry()
        w.adjustSize()
        w.move(geo.right() - w.width() - 20, geo.bottom() - w.height() - 20)
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
