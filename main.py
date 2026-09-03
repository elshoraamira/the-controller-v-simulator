import os
import json
import sys
import socket
import threading
import shutil
import re
import requests
from PyQt5.QtWidgets import (QApplication, QMainWindow, QVBoxLayout, QWidget, 
                            QLabel, QLineEdit, QPushButton, QComboBox, 
                            QScrollArea, QGroupBox, QHBoxLayout, QMessageBox,
                            QGridLayout, QTextEdit, QSlider, QFrame, QButtonGroup,
                            QFileDialog, QSizePolicy, QStackedWidget)
from PyQt5.QtGui import QDoubleValidator, QPixmap, QFont
from PyQt5.QtCore import Qt, QTimer
from flask import Flask, send_from_directory, send_file, redirect, request, make_response
from flask_socketio import SocketIO
import webbrowser

from hemodynamics import calculate_swan_ganz
from picco import calculate_picco_derived
from ecmo import (
    ECMO_PARAMS,
    ECMO_PARAM_UNITS,
    ECMO_CONTROL_LABELS,
    ECMO_DEFAULTS,
    ECMO_PARAM_RANGES,
    ECMO_SLIDER_SCALE,
    ECMO_DECIMAL_PARAMS,
    ECMO_STEP_PARAMS,
    ECMO_FLOAT_PARAMS,
    ECMO_FIELD_COLORS,
    ECMO_CONTROLLER_COLORS,
    ECMO_READ_ONLY_PARAMS,
    ECMO_TWO_DECIMAL_PARAMS,
    calculate_ecmo_dp,
    calculate_ecmo_hct,
)

VIEWER_PANEL_PATHS = ("vitals", "swanganz", "picco", "ecmo", "imaging")
VIEWER_MODES = frozenset(("full", *VIEWER_PANEL_PATHS))
ADVANCED_MONITOR_DEVICES = ("swanganz", "ecmo", "picco")
ADVANCED_MONITOR_DEVICE_INDEX = {"swanganz": 0, "ecmo": 1, "picco": 2}


def get_lan_ip():
    """Best-effort LAN IPv4 for WiFi viewer URLs."""
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("8.8.8.8", 80))
        ip = probe.getsockname()[0]
        probe.close()
        return ip
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return None


class ClickableViewerTitleLabel(QLabel):
    """Panel header that opens the matching viewer route in the default browser."""

    _BASE_STYLE = """
        font-size: 18px;
        color: white;
        font-weight: bold;
        padding: 4px;
    """
    _HOVER_STYLE = """
        font-size: 18px;
        color: #90caf9;
        font-weight: bold;
        padding: 4px;
        text-decoration: underline;
    """

    def __init__(self, simulator, viewer_path, text, parent=None):
        super().__init__(text, parent)
        self.simulator = simulator
        self.viewer_path = viewer_path
        self.setCursor(Qt.PointingHandCursor)
        self.setAlignment(Qt.AlignCenter)
        self.setStyleSheet(self._BASE_STYLE)
        self.setToolTip(f"Open {text} viewer in browser")

    def enterEvent(self, event):
        self.setStyleSheet(self._HOVER_STYLE)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.setStyleSheet(self._BASE_STYLE)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.simulator.open_viewer_panel(self.viewer_path)
        super().mousePressEvent(event)


class NumericParamLineEdit(QLineEdit):
    """Numeric parameter field with up/down arrow adjustment."""

    def __init__(self, simulator, param, text="", arrow_enabled=True):
        super().__init__(text)
        self.simulator = simulator
        self.param = param
        self.arrow_enabled = arrow_enabled and param not in {"MAP", "PAP_MEAN"}

    def keyPressEvent(self, event):
        if self.arrow_enabled and event.key() in (Qt.Key_Up, Qt.Key_Down):
            direction = 1 if event.key() == Qt.Key_Up else -1
            self.simulator.adjust_param_by_arrow(self.param, direction)
            event.accept()
            return
        super().keyPressEvent(event)

SERVER_PORT = 8080
_viewer_state_provider = None


def set_viewer_state_provider(provider):
    global _viewer_state_provider
    _viewer_state_provider = provider

# Ensure engineio threading driver is bundled by PyInstaller
from engineio.async_drivers import threading as _engineio_threading  # noqa: F401

app = Flask(__name__, static_folder='wwwroot')
socketio = SocketIO(app, 
                  cors_allowed_origins="*",
                  async_mode='threading',
                  logger=False,
                  engineio_logger=False)

def resource_path(relative_path):
    """ Get absolute path to resource, works for dev and for PyInstaller """
    try:
        # PyInstaller creates a temp folder and stores path in _MEIPASS
        base_path = sys._MEIPASS
    except Exception:
        base_path = os.path.abspath(".")
    
    return os.path.join(base_path, relative_path)

# Global variable to track data directory
DATA_DIR = None

def get_data_directory():
    """Get the directory where data should be stored (next to the executable)"""
    global DATA_DIR
    if DATA_DIR:
        return DATA_DIR
        
    if getattr(sys, 'frozen', False):
        # Running as compiled executable
        base_path = os.path.dirname(sys.executable)
    else:
        # Running as script
        base_path = os.path.dirname(os.path.abspath(__file__))
    
    DATA_DIR = os.path.join(base_path, "yoursavedscenarios")
    return DATA_DIR

def get_scenario_images_directory():
    """Saved scenario images live next to scenarios.json under yoursavedscenarios/"""
    images_dir = get_data_directory()
    os.makedirs(images_dir, exist_ok=True)
    return images_dir

def _no_cache_html_response(html):
    resp = make_response(html)
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    resp.headers['Pragma'] = 'no-cache'
    return resp


def _inject_advanced_monitor_visibility(html, active_device):
    """Ensure the correct Swan-Ganz / ECMO / PiCCO block is visible in served HTML."""
    for device in ADVANCED_MONITOR_DEVICES:
        visible_open = f'<div class="advanced-monitor-view" data-device="{device}">'
        hidden_open = f'<div class="advanced-monitor-view" data-device="{device}" hidden>'
        if device == active_device:
            html = html.replace(hidden_open, visible_open)
        else:
            html = html.replace(visible_open, hidden_open)
    return html


def _serve_viewer_page(view_mode='full'):
    """Serve index.html with the active view mode baked in (works before JS runs)."""
    view_mode = (view_mode or 'full').strip('/').lower()
    if view_mode not in VIEWER_MODES:
        view_mode = 'full'

    index_path = os.path.join(resource_path('wwwroot'), 'index.html')
    with open(index_path, encoding='utf-8') as f:
        html = f.read()

    meta_tag = f'<meta name="view-mode" content="{view_mode}">'
    if 'name="view-mode"' in html:
        html = re.sub(
            r'<meta name="view-mode" content="[^"]*">',
            meta_tag,
            html,
            count=1,
        )
    else:
        html = html.replace(
            '<meta name="viewport"',
            meta_tag + '\n    <meta name="viewport"',
            1,
        )

    body_open = '<body ondblclick="toggleFullScreen()">'
    if view_mode == 'full':
        html = html.replace(
            body_open,
            '<body class="view-full" ondblclick="toggleFullScreen()">',
            1,
        )
    elif view_mode != 'full':
        html = html.replace(
            body_open,
            f'<body class="view-{view_mode}" ondblclick="toggleFullScreen()">',
            1,
        )

    if view_mode in ADVANCED_MONITOR_DEVICES:
        html = _inject_advanced_monitor_visibility(html, view_mode)

    return _no_cache_html_response(html)


@app.route('/')
def serve_root():
    return redirect('/menu')


@app.route('/menu')
def serve_viewer_menu():
    menu_path = os.path.join(resource_path('wwwroot'), 'menu.html')
    with open(menu_path, encoding='utf-8') as f:
        return _no_cache_html_response(f.read())


@app.route('/full')
@app.route('/vitals')
@app.route('/swanganz')
@app.route('/picco')
@app.route('/ecmo')
@app.route('/imaging')
def serve_viewer_panel():
    segment = (request.path or '/full').strip('/').lower() or 'full'
    return _serve_viewer_page(segment)


@app.route('/scenario_images/<filename>')
def serve_scenario_image(filename):
    """Serve scenario images from the data directory"""
    try:
        scenario_images_dir = get_scenario_images_directory()
        
        # Check if file exists in data directory
        image_path = os.path.join(scenario_images_dir, filename)
        if os.path.exists(image_path):
            return send_file(image_path)
        else:
            # Also check in the bundled resources as fallback
            bundled_path = resource_path(os.path.join('wwwroot', 'scenario_images', filename))
            if os.path.exists(bundled_path):
                return send_file(bundled_path)
            return "Image not found", 404
    except Exception as e:
        print(f"Error serving image {filename}: {str(e)}")
        return str(e), 500
    
@app.route('/images/<path:filename>')
def serve_images(filename):
    """Serve static images from wwwroot/images"""
    return send_from_directory(resource_path('wwwroot/images'), filename)

@socketio.on('request_initial_values')
def handle_initial_values_request():
    payload = None
    if _viewer_state_provider is not None:
        try:
            payload = _viewer_state_provider()
        except Exception as e:
            print(f"Error reading live viewer state: {e}")
    if payload:
        socketio.emit('initial_values', payload)

@app.route('/<path:path>')
def static_files(path):
    return send_from_directory(resource_path('wwwroot'), path)

@socketio.on('toggle_gender')
def handle_toggle_gender():
    pass

def run_flask_server():
    try:
        socketio.run(app,
                    host='0.0.0.0',
                    port=SERVER_PORT,
                    debug=False,
                    use_reloader=False,
                    allow_unsafe_werkzeug=True)
    except Exception as e:
        print(f"SERVER CRASHED: {e}")
        import traceback
        traceback.print_exc()


def _default_patient_params():
    return {"Weight": 68, "Height": 170, "Gender": "male", "BSA": 1.8, "PBW": 66}

def _build_clinical_scenario(name, notes, **params):
    full_params = _default_patient_params()
    full_params.update(params)
    bp_s, bp_d = full_params.get("BP_S"), full_params.get("BP_D")
    pap_s, pap_d = full_params.get("PAP_S"), full_params.get("PAP_D")
    if bp_s is not None and bp_d is not None:
        full_params["MAP"] = int(round((2 * bp_d + bp_s) / 3))
    if pap_s is not None and pap_d is not None:
        full_params["PAP_MEAN"] = int(round((2 * pap_d + pap_s) / 3))
    return {"name": name, "params": full_params, "images": [], "notes": notes}

DEFAULT_CLINICAL_SCENARIOS = [
    _build_clinical_scenario(
        "Normal",
        "Hemodynamically normal baseline values within reference ranges.",
        HR=80, SpO2=98, # ScvO2=70,
        BP_S=120, BP_D=80, # RR=16, EtCO2=40,
        PAWP=9,
        PAP_S=25, PAP_D=9, CVPm=5, CO=6.0, CI=3.2, SV=80, SI=40, SVR=1000, SVRI=2180,
        PVR=70, PVRI=270, LCW=3.8, LCWI=2.15, LVSW=81, LVSWI=56, RCW=0.7, RCWI=0.39,
        RVSW=12, RVSWI=7.5,
    ),
    _build_clinical_scenario(
        "Cardiogenic shock",
        "Cardiogenic shock: low CO/CI, elevated filling pressures, high SVR/SVRI, pulmonary congestion.",
        HR=120, SpO2=88, # ScvO2=48,
        BP_S=78, BP_D=50, # RR=26, EtCO2=30,
        PAWP=24,
        PAP_S=48, PAP_D=28, CVPm=14, CO=2.5, CI=1.4, SV=21, SI=12, SVR=1800, SVRI=3240,
        PVR=341, PVRI=614, LCW=2.14, LCWI=1.19, LVSW=10.1, LVSWI=5.6, RCW=1.25, RCWI=0.69,
        RVSW=5.9, RVSWI=3.3,
    ),
    _build_clinical_scenario(
        "Distributive (septic) shock",
        "Distributive (septic) shock: high CO/CI, low SVR/SVRI, warm/hyperdynamic profile.",
        HR=115, SpO2=96, # ScvO2=82,
        BP_S=82, BP_D=45, # RR=30, EtCO2=32,
        PAWP=7,
        PAP_S=24, PAP_D=10, CVPm=6, CO=8.5, CI=4.8, SV=74, SI=41, SVR=450, SVRI=810,
        PVR=72, PVRI=130, LCW=7.02, LCWI=3.9, LVSW=50.7, LVSWI=28.2, RCW=1.8, RCWI=1.0,
        RVSW=8.7, RVSWI=4.8,
    ),
    _build_clinical_scenario(
        "Massive pulmonary embolism",
        "Massive pulmonary embolism: elevated PAP/PVR/PVRI, low CO, right heart strain.",
        HR=120, SpO2=86, # ScvO2=52,
        BP_S=85, BP_D=55, # RR=30, EtCO2=24,
        PAWP=8,
        PAP_S=65, PAP_D=35, CVPm=18, CO=3.0, CI=1.7, SV=25, SI=14, SVR=1253, SVRI=2255,
        PVR=987, PVRI=1777, LCW=2.81, LCWI=1.56, LVSW=19.4, LVSWI=10.8, RCW=1.94, RCWI=1.08,
        RVSW=9.2, RVSWI=5.1,
    ),
    _build_clinical_scenario(
        "Acute Decompensated Heart Failure",
        "Acute decompensated heart failure: elevated PAWP/PAP, reduced forward flow, increased afterload.",
        HR=105, SpO2=92, # ScvO2=60,
        BP_S=100, BP_D=70, # RR=24, EtCO2=34,
        PAWP=30,
        PAP_S=55, PAP_D=30, CVPm=12, CO=3.5, CI=1.9, SV=33, SI=18, SVR=1554, SVRI=2797,
        PVR=190, PVRI=342, LCW=4.03, LCWI=2.24, LVSW=22.4, LVSWI=12.4, RCW=1.93, RCWI=1.07,
        RVSW=11.8, RVSWI=6.6,
    ),
]

class Simulator(QMainWindow):
    SWAN_GANZ_PARAM_UNITS = [
        ("CO", "L/min"),
        ("CI", "L/min/m²"),
        ("SV", "mL"),
        ("SI", "mL/m²"),
        ("SVR", "dyn·s/cm⁵"),
        ("SVRI", "dyn·s/cm⁵·m²"),
        ("PVR", "dyn·s/cm⁵"),
        ("PVRI", "dyn·s/cm⁵·m²"),
        ("LCW", "kg·m"),
        ("LCWI", "kg·m/m²"),
        ("LVSW", "g·m"),
        ("LVSWI", "g·m/m²"),
        ("RCW", "kg·m"),
        ("RCWI", "kg·m/m²"),
        ("RVSW", "g·m"),
        ("RVSWI", "g·m/m²"),
    ]
    SWAN_GANZ_NORMAL_RANGES = {
        "CO": (4, 8),
        "CI": (2.5, 4),
        "SV": (60, 100),
        "SI": (33, 47),
        "SVR": (800, 1200),
        "SVRI": (1970, 2390),
        "PVR": (20, 120),
        "PVRI": (255, 285),
        "LCW": (3.4, 4.2),
        "LCWI": (1.8, 2.5),
        "LVSW": (58, 104),
        "LVSWI": (50, 62),
        "RCW": (0.5, 0.9),
        "RCWI": (0.28, 0.50),
        "RVSW": (8, 16),
        "RVSWI": (5, 10),
    }
    PICCO_NORMAL_RANGES = {
        "PPV": (7, 13),
        "SVV": (6, 12),
        "GEDI": (680, 800),
        "ELWI": (3, 7),
        "PVPI": (1.0, 3.0),
        "CPI": (0.5, 1.0),
        "GEF": (15, 30),
        "CFI": (3.0, 5.0),
    }
    CLINICAL_NORMAL_RANGES = {
        "HR": (60, 100),
        "SpO2": (95, 100),
        # "ScvO2": (65, 75),
        "BP_S": (120, 120),
        "BP_D": (80, 80),
        # "RR": (12, 20),
        # "EtCO2": (35, 45),
        "PAWP": (6, 12),
        "PAP_S": (25, 25),
        "PAP_D": (9, 9),
        "CVPm": (2, 8),
        **SWAN_GANZ_NORMAL_RANGES,
        **PICCO_NORMAL_RANGES,
    }
    # Extend allowed slider/input limits beyond normal + bundled scenario values.
    SCENARIO_RANGE_MARGIN_RATIO = 0.35
    SCENARIO_RANGE_SKIP_PARAMS = {
        "Weight", "Height", "Gender", "BSA", "PBW", "notes", "MAP", "PAP_MEAN",
        "catheter_profile", "ecg_profile",
        # Disabled vitals (commented out of UI / viewer):
        "EtCO2", "RR", "ScvO2",
    }
    # Hard lower limits for simulator controls (below clinical normal, e.g. asystole).
    PARAM_ALLOWED_MIN_OVERRIDES = {
        "HR": 0,
        "SpO2": 0,
        "BP_S": 40,
        "BP_D": 20,
        "PAP_S": 2,
        "PAP_D": 0,
        "CO": 0,
        "CI": 0,
        "LCW": 0,
        "LCWI": 0,
        "LVSW": 0,
        "LVSWI": 0,
        "RCW": 0,
        "RCWI": 0,
        "RVSW": 0,
        "RVSWI": 0,
        "PPV": 0,
        "SVV": 0,
        "ELWI": 0,
        "GEF": 0,
        "ECMO_SWEEP": 0,
    }
    PARAM_ALLOWED_MAX_OVERRIDES = {
        "HR": 180,
        "BP_S": 200,
        "BP_D": 120,
        "SpO2": 100,
        "SV": 200,
        "SI": 100,
        "SVR": 4000,
        "SVRI": 15000,
        "PVR": 2000,
        "PVRI": 8000,
        "LCW": 10,
        "LCWI": 10,
        "LVSW": 200,
        "LVSWI": 200,
        "RCW": 5,
        "RCWI": 5,
        "RVSW": 30,
        "RVSWI": 30,
        "PPV": 30,
        "SVV": 30,
        "GEDI": 1200,
        "ELWI": 15,
        "GEF": 100,
        "CPI": 90,
        "ECMO_SWEEP": 8,
    }
    SCENARIO_RANGE_INTEGER_PARAMS = {
        "HR", "SpO2", # "ScvO2",
        "BP_S", "BP_D", # "RR", "EtCO2",
        "PAWP",
        "PAP_S", "PAP_D", "CVPm", "SV", "SI", "SVR", "SVRI", "PVR", "PVRI",
        "PPV", "SVV", "GEDI", "ELWI", "GEF",
    }
    SWAN_GANZ_TWO_DECIMAL_PARAMS = {
        "LCW", "LCWI", "LVSW", "LVSWI", "RCW", "RCWI", "RVSW", "RVSWI"
    }
    SWAN_GANZ_SLIDER_SCALE = {
        "CO": 10,
        "CI": 10,
        "LCW": 100,
        "LCWI": 100,
        "LVSW": 100,
        "LVSWI": 100,
        "RCW": 100,
        "RCWI": 100,
        "RVSW": 100,
        "RVSWI": 100,
    }
    PICCO_PARAM_UNITS = [
        ("PPV", "%"),
        ("SVV", "%"),
        ("GEDI", "ml/m²"),
        ("SVRI", "dyn·s·cm⁵"),
        ("ELWI", "ml/kg"),
        ("PVPI", ""),
        ("SVI", "ml/m²"),
        ("GEF", "%"),
        ("CFI", "1/min"),
        ("CPI", "W/m²"),
        ("CO", "L/min"),
        ("CI", "L/min/m²"),
    ]
    PICCO_PARAM_KEYS = {
        "SVI": "SI",
    }
    PICCO_READ_ONLY_PARAMS = set()
    PICCO_SLIDER_SCALE = {
        "PVPI": 10,
        "CPI": 100,
        "CFI": 10,
    }
    PICCO_DECIMAL_PARAMS = {
        "CO": 1,
        "CI": 1,
        "PVPI": 1,
        "CPI": 1,
        "CFI": 1,
    }
    PICCO_FLOAT_PARAMS = frozenset({"PVPI", "CPI", "CFI", "CO", "CI"})

    @classmethod
    def _get_clinical_config(cls):
        return {
            "range_margin_ratio": cls.SCENARIO_RANGE_MARGIN_RATIO,
            "normal_ranges": cls.CLINICAL_NORMAL_RANGES,
            "scenarios": DEFAULT_CLINICAL_SCENARIOS,
        }

    @classmethod
    def _build_clinical_allowed_ranges(cls, clinical_config):
        margin_ratio = clinical_config.get("range_margin_ratio", cls.SCENARIO_RANGE_MARGIN_RATIO)
        normal_ranges = clinical_config.get("normal_ranges", {})
        scenarios = clinical_config.get("scenarios", [])

        param_values = {}
        for param, bounds in normal_ranges.items():
            param_values[param] = [float(bounds[0]), float(bounds[1])]

        for scenario in scenarios:
            for param, value in scenario.get("params", {}).items():
                if param in cls.SCENARIO_RANGE_SKIP_PARAMS:
                    continue
                if isinstance(value, (int, float)):
                    param_values.setdefault(param, []).append(float(value))

        allowed = {}
        for param, values in param_values.items():
            lo, hi = min(values), max(values)
            span = hi - lo if hi > lo else max(abs(hi), 1.0) * 0.2
            margin = span * margin_ratio
            allowed_lo = lo - margin
            allowed_hi = hi + margin
            if param in cls.SCENARIO_RANGE_INTEGER_PARAMS:
                if param in cls.PARAM_ALLOWED_MIN_OVERRIDES:
                    allowed_lo = cls.PARAM_ALLOWED_MIN_OVERRIDES[param]
                else:
                    allowed_lo = max(0, allowed_lo)
                if param in cls.PARAM_ALLOWED_MAX_OVERRIDES:
                    allowed_hi = cls.PARAM_ALLOWED_MAX_OVERRIDES[param]
                allowed[param] = (int(round(allowed_lo)), int(round(allowed_hi)))
                continue

            if param in cls.PARAM_ALLOWED_MIN_OVERRIDES:
                allowed_lo = cls.PARAM_ALLOWED_MIN_OVERRIDES[param]
            else:
                allowed_lo = max(0, allowed_lo)
            if param in cls.PARAM_ALLOWED_MAX_OVERRIDES:
                allowed_hi = cls.PARAM_ALLOWED_MAX_OVERRIDES[param]
            allowed[param] = (allowed_lo, allowed_hi)

        if "BP_S" in allowed and "BP_D" in allowed:
            bp_s_lo, bp_s_hi = allowed["BP_S"]
            bp_d_lo, bp_d_hi = allowed["BP_D"]
            allowed["MAP"] = (
                int(round((2 * bp_d_lo + bp_s_lo) / 3)),
                int(round((2 * bp_d_hi + bp_s_hi) / 3)),
            )
        if "PAP_S" in allowed and "PAP_D" in allowed:
            pap_s_lo, pap_s_hi = allowed["PAP_S"]
            pap_d_lo, pap_d_hi = allowed["PAP_D"]
            allowed["PAP_MEAN"] = (
                int(round((2 * pap_d_lo + pap_s_lo) / 3)),
                int(round((2 * pap_d_hi + pap_s_hi) / 3)),
            )

        return allowed

    def _param_slider_scale(self, param):
        if param in ECMO_SLIDER_SCALE:
            return ECMO_SLIDER_SCALE[param]
        if param in self.PICCO_SLIDER_SCALE:
            return self.PICCO_SLIDER_SCALE[param]
        return self.SWAN_GANZ_SLIDER_SCALE.get(param, 1)

    def _param_uses_slider_scale(self, param):
        return (
            param in ECMO_SLIDER_SCALE
            or param in self.PICCO_SLIDER_SCALE
            or param in self.SWAN_GANZ_SLIDER_SCALE
        )

    def _picco_storage_key(self, label):
        return self.PICCO_PARAM_KEYS.get(label, label)

    def _param_slider_range(self, param):
        lo, hi = self.param_ranges.get(param, (0, 100))
        scale = self._param_slider_scale(param)
        return int(round(lo * scale)), int(round(hi * scale))

    def _value_to_slider(self, param, value):
        return int(round(float(value) * self._param_slider_scale(param)))

    def _slider_to_value(self, param, slider_value):
        return slider_value / self._param_slider_scale(param)

    def _format_param_value(self, param, value):
        if value in ["", None]:
            return ""
        if param in self.PICCO_DECIMAL_PARAMS:
            decimals = self.PICCO_DECIMAL_PARAMS[param]
            return f"{float(value):.{decimals}f}"
        if param in ECMO_DECIMAL_PARAMS:
            decimals = ECMO_DECIMAL_PARAMS[param]
            return f"{float(value):.{decimals}f}"
        if param in self.SWAN_GANZ_SLIDER_SCALE:
            decimals = 2 if param in self.SWAN_GANZ_TWO_DECIMAL_PARAMS else 1
            return f"{float(value):.{decimals}f}"
        if param == "BSA":
            return f"{float(value):.2f}"
        if param == "PBW":
            return f"{float(value):.1f}"
        return str(int(round(float(value))))

    def _param_arrow_step(self, param):
        if param in ECMO_STEP_PARAMS:
            return ECMO_STEP_PARAMS[param]
        if param in self.SWAN_GANZ_TWO_DECIMAL_PARAMS:
            return 0.01
        if param in ECMO_TWO_DECIMAL_PARAMS:
            return 0.01
        if self._param_uses_slider_scale(param):
            return 0.1
        if param == "BSA":
            return 0.01
        if param == "PBW":
            return 0.1
        return 1

    def adjust_param_by_arrow(self, param, direction):
        if param in {"MAP", "PAP_MEAN", "ECMO_DP"}:
            return
        try:
            current = float(self.current_params.get(param, 0) or 0)
        except (ValueError, TypeError):
            current = 0
        num_value = self._clamp_param_value(param, current + self._param_arrow_step(param) * direction)
        input_field = self._find_param_input(param)
        if input_field:
            input_field.setText(self._format_param_value(param, num_value))
        self.apply_param_from_text(param)

    def _create_param_line_edit(self, param, text, arrow_enabled=True):
        return NumericParamLineEdit(
            self,
            param,
            str(text),
            arrow_enabled=arrow_enabled,
        )

    def __init__(self):
        super().__init__()

        self.clinical_config = self._get_clinical_config()
        clinical_ranges = self._build_clinical_allowed_ranges(self.clinical_config)

        self.current_params = {
            "HR": 80, "SpO2": 98,
            "BP_S": 120, "BP_D": 80, "MAP": 93,
            "PAP_S": 25, "PAP_D": 9, "PAP_MEAN": 14,
            # "EtCO2": 40, "RR": 16, "ScvO2": 70,
            "CVPm": 5, "PAWP": 9,
            "catheter_profile": "RA",
            "ecg_profile": "NORMAL",
            "advanced_monitor_device": "swanganz",
            "CO": 6.0,
            "SV": 80, "SVR": 1000, "PVR": 70, "LCW": 3.8,
            "LVSW": 81, "RCW": 0.7, "RVSW": 12, "SI": 40,
            "SVRI": 2180, "PVRI": 270, "LCWI": 2.15, "LVSWI": 56,
            "RCWI": 0.39, "RVSWI": 7.5, "CI": 3.2,
            "PPV": 7, "SVV": 6, "GEDI": 700, "ELWI": 4, "PVPI": 1.0,
            "CPI": 0.6, "GEF": 25, "CFI": 3.9,
            **ECMO_DEFAULTS,
            "Weight": 68, "Height": 170, "Gender": "male", "BSA": 1.8, "PBW": 66, "notes": "",
        }

        self.param_ranges = {
            "Weight": (0, 200),
            "Height": (0, 250),
            **clinical_ranges,
            **ECMO_PARAM_RANGES,
        }
        self.swan_ganz_normal_ranges = dict(self.clinical_config.get("normal_ranges", self.SWAN_GANZ_NORMAL_RANGES))

        self.notes_field = None
        self.saved_scenarios = []
        self.server_thread = None
        self.pending_changes = {}
        self.current_display_image = None
        self.current_scenario_images = []
        self.loaded_scenario_images = []
        self.current_image_index = -1
        self.swan_ganz_scroll = None
        self.picco_scroll = None
        self.ecmo_scroll = None
        self.active_scenario_name = None
        self._viewer_push_timer = QTimer(self)
        self._viewer_push_timer.setSingleShot(True)
        self._viewer_push_timer.timeout.connect(self.send_updates)
        
        self.init_ui()
        self.load_scenarios()
        set_viewer_state_provider(self.viewer_snapshot)
        self.start_server()
        self.sync_derived_params()
        self.sync_ui_with_current_params()  # Sync all UI elements on startup

    def get_data_directory(self):
        return get_data_directory()

    def get_scenario_images_directory(self):
        return get_scenario_images_directory()

    def get_scenarios_json_path(self):
        data_dir = self.get_data_directory()
        return os.path.join(data_dir, "scenarios.json")

    def get_wwwroot_path(self):
        return resource_path('wwwroot')

    def _same_scenario_dir(self, path, directory):
        return os.path.normcase(os.path.abspath(os.path.dirname(path))) == os.path.normcase(
            os.path.abspath(directory)
        )

    def _unique_scenario_image_dest(self, scenario_images_dir, safe_name, index, ext):
        image_filename = f"{safe_name}_{index}{ext}"
        dest_path = os.path.join(scenario_images_dir, image_filename)
        counter = 1
        while os.path.exists(dest_path):
            image_filename = f"{safe_name}_{index}_{counter}{ext}"
            dest_path = os.path.join(scenario_images_dir, image_filename)
            counter += 1
        return image_filename, dest_path

    def _commit_scenario_image(self, image_path, scenario_images_dir, safe_name, index):
        """Place image once under yoursavedscenarios; rename temp preview copies instead of re-copying."""
        if self._same_scenario_dir(image_path, scenario_images_dir):
            existing_filename = os.path.basename(image_path)
            if existing_filename.startswith("temp_"):
                ext = os.path.splitext(image_path)[1].lower()
                image_filename, dest_path = self._unique_scenario_image_dest(
                    scenario_images_dir, safe_name, index, ext
                )
                os.rename(image_path, dest_path)
                return image_filename, dest_path
            return existing_filename, image_path

        ext = os.path.splitext(image_path)[1].lower()
        image_filename, dest_path = self._unique_scenario_image_dest(
            scenario_images_dir, safe_name, index, ext
        )
        shutil.copy2(image_path, dest_path)
        return image_filename, dest_path

    def _replace_image_path_refs(self, old_path, new_path):
        for lst in (self.current_scenario_images, self.loaded_scenario_images):
            for i, path in enumerate(lst):
                if path == old_path:
                    lst[i] = new_path

    def init_ui(self):
        self.setWindowTitle("V-Simulator Remote")
        self.setGeometry(100, 100, 1200, 900)
        
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        
        main_grid = QGridLayout(central_widget)
        main_grid.setContentsMargins(2, 2, 2, 2)
        main_grid.setSpacing(2)
        
        self.scenarios_panel = self.create_scenarios_panel()
        self.vitals_panel = self.create_vitals_panel()
        self.advanced_monitors_panel = self.create_advanced_monitors_panel()
        self.patient_panel = self.create_patient_status_panel()
        self.discussion_panel = self.create_discussion_panel()
        self.imaging_panel = self.create_imaging_panel()
        
        main_grid.addWidget(self.scenarios_panel, 0, 0, 1, 1) 
        main_grid.addWidget(self.vitals_panel, 0, 1, 1, 1)
        main_grid.addWidget(self.advanced_monitors_panel, 0, 2, 1, 1)
        
        main_grid.addWidget(self.patient_panel, 1, 0, 1, 1)
        main_grid.addWidget(self.discussion_panel, 1, 1, 1, 1)
        main_grid.addWidget(self.imaging_panel, 1, 2, 1, 1)
        
        main_grid.setColumnStretch(0, 1)
        main_grid.setColumnStretch(1, 1)
        main_grid.setColumnStretch(2, 1)
        
        main_grid.setRowStretch(0, 7)
        main_grid.setRowStretch(1, 3)

    def _sync_catheter_button_checks(self):
        profile = self.current_params.get("catheter_profile", "RA")
        for name, btn in getattr(self, "catheter_buttons", {}).items():
            btn.blockSignals(True)
            btn.setChecked(name == profile)
            btn.blockSignals(False)

    def _sync_ecg_button_checks(self):
        profile = self.current_params.get("ecg_profile", "NORMAL")
        for name, btn in getattr(self, "ecg_buttons", {}).items():
            btn.blockSignals(True)
            btn.setChecked(name == profile)
            btn.blockSignals(False)

    def _sync_advanced_monitor_tab_checks(self):
        device = self.current_params.get("advanced_monitor_device", "swanganz")
        for name, btn in getattr(self, "advanced_monitor_buttons", {}).items():
            btn.blockSignals(True)
            btn.setChecked(name == device)
            btn.blockSignals(False)
        stack = getattr(self, "advanced_monitor_stack", None)
        if stack is not None:
            stack.setCurrentIndex(ADVANCED_MONITOR_DEVICE_INDEX.get(device, 0))
        calculate_btn = getattr(self, "advanced_monitor_calculate_btn", None)
        if calculate_btn is not None:
            calculate_btn.setVisible(device in ("swanganz", "picco"))

    def _sync_active_scenario_ui(self):
        if self.active_scenario_name:
            idx = next(
                (i for i, s in enumerate(self.saved_scenarios)
                 if s["name"] == self.active_scenario_name),
                -1,
            )
            if idx >= 0:
                self.scenario_combo.blockSignals(True)
                self.scenario_combo.setCurrentIndex(idx)
                self.scenario_combo.blockSignals(False)

    def create_scenarios_panel(self):
        panel = QFrame()
        panel.setFrameShape(QFrame.StyledPanel)
        panel.setStyleSheet("""
            background-color: #000000;
            border-radius: 8px;
            border: 1px solid #FFFFFF;
        """)
        
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)
        
        title = QLabel("Scenarios")
        title.setStyleSheet("""
            font-size: 18px;
            color: white;
            font-weight: bold;
            padding: 4px;
            border: 1px solid white;
            border-radius: 4px;
        """)
        title.setAlignment(Qt.AlignCenter)
        
        self.scenario_name = QLineEdit(placeholderText="Enter scenario name")
        self.scenario_name.setStyleSheet("""
            QLineEdit {
                min-height: 28px;
                font-size: 16px;
                padding: 4px;
                color: white;
                font-weight: bold;
            }
        """)
        
        self.scenario_save = QPushButton("Save Scenario")
        self.scenario_save.setStyleSheet("""
            QPushButton {
                min-height: 28px;
                font-size: 16px;
                padding: 4px;
                color: white;
                font-weight: bold;
                border: 1px solid white;
            }
            QPushButton:hover {
                background-color: #333;
            }
        """)
        self.scenario_save.clicked.connect(self.save_scenario)
        self.scenario_save.setCursor(Qt.PointingHandCursor)
        
        scenario_management_layout = QHBoxLayout()
        
        self.scenario_overwrite = QPushButton("Overwrite Scenario")
        self.scenario_overwrite.setStyleSheet("""
            QPushButton {
                min-height: 28px;
                font-size: 14px;
                padding: 4px;
                color: white;
                font-weight: bold;
                border: 1px solid #FFA500;
            }
            QPushButton:hover {
                background-color: #333;
            }
            QPushButton:disabled {
                background-color: #666666;
                color: #999999;
            }
        """)
        self.scenario_overwrite.clicked.connect(self.overwrite_scenario)
        self.scenario_overwrite.setEnabled(False)
        self.scenario_overwrite.setCursor(Qt.PointingHandCursor)
        
        self.scenario_delete = QPushButton("Delete Scenario")
        self.scenario_delete.setStyleSheet("""
            QPushButton {
                min-height: 28px;
                font-size: 14px;
                padding: 4px;
                color: white;
                font-weight: bold;
                border: 1px solid #FF4444;
            }
            QPushButton:hover {
                background-color: #333;
            }
            QPushButton:disabled {
                background-color: #666666;
                color: #999999;
            }
        """)
        self.scenario_delete.clicked.connect(self.delete_scenario)
        self.scenario_delete.setEnabled(False)
        self.scenario_delete.setCursor(Qt.PointingHandCursor)
        
        scenario_management_layout.addWidget(self.scenario_overwrite)
        scenario_management_layout.addWidget(self.scenario_delete)
        
        button_layout = QHBoxLayout()
        self.scenario_load = QPushButton("Load Selected Scenario")
        self.scenario_load.setStyleSheet("""
            QPushButton {
                min-height: 28px;
                font-size: 16px;
                padding: 4px;
                color: white;
                font-weight: bold;
                border: 1px solid white;
            }
            QPushButton:hover {
                background-color: #333;
            }
            QPushButton:disabled {
                background-color: #666666;
                color: #999999;
            }
        """)
        self.scenario_load.clicked.connect(self.load_scenario)
        self.scenario_load.setEnabled(False)
        self.scenario_load.setCursor(Qt.PointingHandCursor)
        
        button_layout.addWidget(self.scenario_load)
        
        self.send_button = QPushButton("Send to Viewer")
        self.send_button.setStyleSheet("""
            QPushButton {
                min-height: 26px;
                font-size: 16px;
                padding: 6px;
                color: white;
                font-weight: bold;
                background-color: #4CAF50;
                border: 1px solid white;
            }
            QPushButton:hover {
                background-color: #45a049;
            }
        """)
        self.send_button.clicked.connect(self.send_updates)
        self.send_button.setCursor(Qt.PointingHandCursor)
        
        self.open_viewer_button = QPushButton("Open Viewer")
        self.open_viewer_button.setStyleSheet("""
            QPushButton {
                min-height: 26px;
                font-size: 16px;
                padding: 6px;
                color: white;
                font-weight: bold;
                background-color: #2196F3;
                border: 1px solid white;
            }
            QPushButton:hover {
                background-color: #0b7dda;
            }
            QPushButton:disabled {
                background-color: #666666;
            }
        """)
        self.open_viewer_button.clicked.connect(self.open_browser)
        self.open_viewer_button.setEnabled(False)
        self.open_viewer_button.setCursor(Qt.PointingHandCursor)
        
        self.status_button = QPushButton("Check Connection")
        self.status_button.setStyleSheet("""
            QPushButton {
                min-height: 26px;
                font-size: 16px;
                padding: 6px;
                color: white;
                font-weight: bold;
                background-color: #ff9800;
            }
            QPushButton:hover {
                background-color: #e68a00;
            }
        """)
        self.status_button.clicked.connect(self.check_server_status)
        self.status_button.setCursor(Qt.PointingHandCursor)
        
        self.status_label = QLabel("Status: Starting...")
        self.status_label.setStyleSheet("""
            font-size: 12px;
            color: white;
            font-weight: bold;
            border: none;
        """)
        
        scenario_name_label = QLabel("New Scenario Name:")
        scenario_name_label.setStyleSheet("""
            color: white;
            font-weight: bold;
            font-size: 16px;
            border: none;
        """)
        
        saved_scenarios_label = QLabel("Saved Scenarios:")
        saved_scenarios_label.setStyleSheet("""
            color: white;
            font-weight: bold;
            font-size: 16px;
            border: none;
        """)

        self.scenario_combo = QComboBox()
        self.scenario_combo.setStyleSheet("""
            QComboBox {
                min-height: 28px;
                font-size: 16px;
                padding: 4px;
                color: white;
                font-weight: bold;
                border: 1px solid white;
            }
            QComboBox::drop-down {
                width: 24px;
                border-left: 1px solid white;
            }
            QComboBox QAbstractItemView {
                color: white;
                selection-background-color: #333;
            }
        """)
        self.scenario_combo.setCursor(Qt.PointingHandCursor)
        self.scenario_combo.currentIndexChanged.connect(self.on_scenario_selection_changed)
        
        layout.addWidget(title)
        layout.addWidget(scenario_name_label)
        layout.addWidget(self.scenario_name)
        layout.addWidget(self.scenario_save)
        layout.addWidget(saved_scenarios_label)
        layout.addWidget(self.scenario_combo)
        layout.addLayout(scenario_management_layout)
        layout.addLayout(button_layout)
        layout.addWidget(self.send_button)
        layout.addWidget(self.open_viewer_button)
        layout.addWidget(self.status_button)
        layout.addWidget(self.status_label)

        self.viewer_urls_label = QLabel("WiFi viewer URLs will appear when the server starts.")
        self.viewer_urls_label.setWordWrap(True)
        self.viewer_urls_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.viewer_urls_label.setStyleSheet("""
            font-size: 11px;
            color: #b0c4de;
            font-weight: normal;
            border: none;
            padding-top: 4px;
        """)
        layout.addWidget(self.viewer_urls_label)

        layout.addStretch()
        
        return panel

    def on_scenario_selection_changed(self, index):
        has_selection = index >= 0 and self.scenario_combo.count() > 0
        self.scenario_load.setEnabled(has_selection)
        self.scenario_overwrite.setEnabled(has_selection)
        self.scenario_delete.setEnabled(has_selection)

    def overwrite_scenario(self):
        index = self.scenario_combo.currentIndex()
        if index < 0 or not self.saved_scenarios:
            QMessageBox.warning(self, "No Scenario Selected", "Please select a scenario to overwrite.")
            return
        
        current_scenario = self.saved_scenarios[index]
        scenario_name = current_scenario["name"]
        
        reply = QMessageBox.question(
            self, 
            "Confirm Overwrite", 
            f"Are you sure you want to overwrite scenario '{scenario_name}'?\nThis action cannot be undone.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )
        
        if reply == QMessageBox.No:
            return
        
        try:
            scenario_images_dir = self.get_scenario_images_directory()
            
            old_images = current_scenario.get("images", [])
            saved_image_filenames = []
            
            # Determine which images to keep
            if self.current_scenario_images:
                # We have current images (either loaded or newly added)
                try:
                    safe_name = "".join(c for c in scenario_name if c.isalnum() or c in (' ', '_')).rstrip()
                    
                    # Delete old images that are no longer in loaded_scenario_images
                    # (i.e., images that were removed by user)
                    for old_image in old_images:
                        old_path = os.path.join(scenario_images_dir, old_image)
                        # Check if this old image is still in our loaded images
                        still_exists = False
                        for loaded_image in self.loaded_scenario_images:
                            if os.path.basename(loaded_image) == old_image:
                                still_exists = True
                                break
                        
                        if os.path.exists(old_path) and not still_exists:
                            try:
                                os.remove(old_path)
                            except Exception as e:
                                print(f"Error removing old image {old_image}: {str(e)}")
                    
                    # Process current images
                    for i, image_path in enumerate(self.current_scenario_images):
                        # Check if image is already in the scenario_images directory
                        if os.path.dirname(image_path) == scenario_images_dir:
                            # Image is already in the target directory
                            existing_filename = os.path.basename(image_path)
                            
                            # Check if this is a loaded scenario image (not a temp image)
                            is_loaded_image = False
                            for loaded_image in self.loaded_scenario_images:
                                if os.path.basename(loaded_image) == existing_filename:
                                    is_loaded_image = True
                                    break
                            
                            if is_loaded_image:
                                # This is an original loaded image
                                saved_image_filenames.append(existing_filename)
                            else:
                                # This is a temp image, rename it properly
                                ext = os.path.splitext(image_path)[1].lower()
                                image_filename = f"{safe_name}_{i}{ext}"
                                dest_path = os.path.join(scenario_images_dir, image_filename)
                                
                                # Ensure we don't overwrite an existing file with the same name
                                counter = 1
                                while os.path.exists(dest_path):
                                    image_filename = f"{safe_name}_{i}_{counter}{ext}"
                                    dest_path = os.path.join(scenario_images_dir, image_filename)
                                    counter += 1
                                
                                os.rename(image_path, dest_path)
                                saved_image_filenames.append(image_filename)
                        else:
                            # Image is from elsewhere, copy it
                            ext = os.path.splitext(image_path)[1].lower()
                            image_filename = f"{safe_name}_{i}{ext}"
                            dest_path = os.path.join(scenario_images_dir, image_filename)
                            
                            # Ensure we don't overwrite an existing file with the same name
                            counter = 1
                            while os.path.exists(dest_path):
                                image_filename = f"{safe_name}_{i}_{counter}{ext}"
                                dest_path = os.path.join(scenario_images_dir, image_filename)
                                counter += 1
                            
                            shutil.copy2(image_path, dest_path)
                            saved_image_filenames.append(image_filename)
                except Exception as e:
                    print(f"Error saving images: {str(e)}")
                    QMessageBox.warning(self, "Error", f"Failed to save images: {str(e)}")
                    return
            else:
                # No current images, check if we have loaded images
                if self.loaded_scenario_images:
                    # Keep the loaded images
                    for loaded_image in self.loaded_scenario_images:
                        saved_image_filenames.append(os.path.basename(loaded_image))
                else:
                    # No images at all, keep old ones if they exist
                    saved_image_filenames = old_images.copy()
            
            updated_scenario = {
                "name": scenario_name,
                "params": self.current_params.copy(),
                "images": saved_image_filenames,
                "notes": self.notes_field.toPlainText()
            }
            
            self.saved_scenarios[index] = updated_scenario
            self.save_scenarios_to_file()
            
            # Update loaded images to match the new saved state
            self.loaded_scenario_images = []
            for filename in saved_image_filenames:
                image_path = os.path.join(scenario_images_dir, filename)
                if os.path.exists(image_path):
                    self.loaded_scenario_images.append(image_path)
            
            QMessageBox.information(
                self,
                "Scenario Updated",
                f"Scenario '{scenario_name}' has been successfully overwritten!",
                QMessageBox.Ok
            )
            
        except Exception as e:
            QMessageBox.critical(
                self,
                "Error",
                f"Failed to overwrite scenario: {str(e)}",
                QMessageBox.Ok
            )

    def delete_scenario(self):
        index = self.scenario_combo.currentIndex()
        if index < 0 or not self.saved_scenarios:
            QMessageBox.warning(self, "No Scenario Selected", "Please select a scenario to delete.")
            return
        
        current_scenario = self.saved_scenarios[index]
        scenario_name = current_scenario["name"]
        
        reply = QMessageBox.question(
            self, 
            "Confirm Deletion", 
            f"Are you sure you want to delete scenario '{scenario_name}'?\nThis action cannot be undone.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )
        
        if reply == QMessageBox.No:
            return
        
        try:
            scenario_images_dir = self.get_scenario_images_directory()
            
            old_images = current_scenario.get("images", [])
            for old_image in old_images:
                old_path = os.path.join(scenario_images_dir, old_image)
                if os.path.exists(old_path):
                    try:
                        os.remove(old_path)
                    except:
                        pass
            
            self.saved_scenarios.pop(index)
            self.scenario_combo.removeItem(index)
            self.save_scenarios_to_file()

            if self.active_scenario_name == scenario_name:
                self.active_scenario_name = None
            
            self.on_scenario_selection_changed(self.scenario_combo.currentIndex())
            
            QMessageBox.information(
                self,
                "Scenario Deleted",
                f"Scenario '{scenario_name}' has been successfully deleted!",
                QMessageBox.Ok
            )
            
        except Exception as e:
            QMessageBox.critical(
                self,
                "Error",
                f"Failed to delete scenario: {str(e)}",
                QMessageBox.Ok
            )

    def create_vitals_panel(self):
        panel = QFrame()
        panel.setFrameShape(QFrame.StyledPanel)
        panel.setStyleSheet("""
            background-color: #000000;
            border-radius: 8px;
            border: 1px solid #FFFFFF;
        """)
        
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)
        
        title = ClickableViewerTitleLabel(self, "vitals", "Vital Signs")
        
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setStyleSheet("""
            QScrollArea {
                border: none;
                background: transparent;
            }
            QScrollBar:vertical {
                background: #D3D3D3;
                width: 12px;
                border-radius: 6px;
                margin: 0px;
            }
            QScrollBar::handle:vertical {
                background: #000000;
                min-height: 20px;
                border-radius: 6px;
            }
            QScrollBar::add-line:vertical, 
            QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QScrollBar::add-page:vertical, 
            QScrollBar::sub-page:vertical {
                background: none;
            }
        """)
        
        content = QWidget()
        scroll.setWidget(content)
        
        grid = QGridLayout(content)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(4)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 3)
        grid.setColumnStretch(2, 1)
        
        vitals_params = [
            "HR", "SpO2", # "ScvO2",
            "BP_S", "BP_D", "MAP", "PAP_S", "PAP_D", "PAP_MEAN",
            # "EtCO2", "RR",
            "CVPm", "PAWP",
        ]
        
        color_map = {
            "HR": "#00FF08",
            "SpO2": "#FFFF00",
            "BP_S": "#FF0000",
            "BP_D": "#FF0000",
            "MAP": "#FF0000",
            "PAP_S": "#3a8de0",
            "PAP_D": "#3a8de0",
            "PAP_MEAN": "#3a8de0",
            # "EtCO2": "#b0b0b0",
            # "RR": "#b0b0b0",
            # "ScvO2": "#00FFFF",
            "CVPm": "#90D5FF",
            "PAWP": "#FFFFFF"
        }

        for i, param in enumerate(vitals_params):
            color = color_map.get(param, "white")

            label = QLabel(f"{param}:")
            label.setStyleSheet(f"""
                font-size: 16px; 
                color: {color};
                font-weight: bold;
            """)
            label.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
            
            input_field = self._create_param_line_edit(param, self.current_params.get(param, ""))
            input_field.setStyleSheet(f"""
                QLineEdit {{
                    min-height: 28px;
                    max-width: 40px;
                    min-width: 40px;
                    font-size: 18px;
                    padding: 4px;
                    color: {color};
                    font-weight: bold;
                    background-color: #000000;
                    border: 1px solid white;
                    text-align: center;
                }}
            """)
            input_field.setAlignment(Qt.AlignCenter)
            input_field.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
            input_field.setObjectName(f"vitals_{param}")
            
            if param in ["MAP", "PAP_MEAN"]:
                input_field.setReadOnly(True)
                input_field.setStyleSheet("""
                    QLineEdit {
                        min-height: 28px;
                        max-width: 40px;
                        min-width: 40px;
                        font-size: 18px;
                        padding: 4px;
                        color: #aaa;
                        font-weight: bold;
                        background-color: #333;
                        border: 1px solid white;
                        text-align: center;
                    }
                """)
            else:
                input_field.editingFinished.connect(lambda p=param: self.apply_param_from_text(p))
            
            slider = QSlider(Qt.Horizontal)
            min_val, max_val = self.param_ranges.get(param, (0, 100))
            slider.setRange(int(round(min_val)), int(round(max_val)))
            
            # Get initial value from current_params
            initial_value = int(round(float(self.current_params.get(param, min_val))))
            slider.setValue(initial_value)
            
            slider.setSingleStep(1)
            slider.setPageStep(5)
            slider.setStyleSheet(f"""
                QSlider {{
                    min-height: 20px;
                    border: none;
                }}
                QSlider::groove:horizontal {{
                    height: 6px;
                    background: #d3d3d3;
                    margin: 0px;
                    border-radius: 3px;
                }}
                QSlider::handle:horizontal {{
                    background: {color};
                    width: 18px;
                    height: 18px;
                    margin: -6px 0;
                    border-radius: 9px;
                }}
                QSlider::sub-page:horizontal {{
                    background: {color};
                    border-radius: 3px;
                }}
            """)
            slider.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            slider.setObjectName(f"slider_{param}")
            slider.setCursor(Qt.PointingHandCursor)
            
            if param in ["MAP", "PAP_MEAN"]:
                slider.setEnabled(False)
                slider.setStyleSheet("""
                    QSlider {
                        min-height: 20px;
                        border: none;
                    }
                    QSlider::groove:horizontal {
                        height: 6px;
                        background: #666;
                        margin: 0px;
                        border-radius: 3px;
                    }
                    QSlider::handle:horizontal {
                        background: #666;
                        width: 18px;
                        height: 18px;
                        margin: -6px 0;
                        border-radius: 9px;
                    }
                    QSlider::sub-page:horizontal {
                        background: #666;
                        border-radius: 3px;
                    }
                """)
            else:
                slider.valueChanged.connect(lambda value, p=param: self.update_param_from_slider(p, value))
            
            grid.addWidget(label, i, 0)
            grid.addWidget(slider, i, 1)
            grid.addWidget(input_field, i, 2)

        layout.addWidget(title)
        layout.addWidget(scroll)
        
        return panel
    
    def _init_ecg_pattern_controls(self, layout, parent):
        title = QLabel("ECG Pattern")
        title.setStyleSheet("""
            font-size: 18px;
            color: white;
            font-weight: bold;
            padding: 4px;
        """)
        title.setAlignment(Qt.AlignCenter)

        button_row = QHBoxLayout()
        button_row.setSpacing(8)
        self.ecg_button_group = QButtonGroup(parent)
        self.ecg_button_group.setExclusive(True)
        self.ecg_buttons = {}
        active_profile = self.current_params.get("ecg_profile", "NORMAL")

        for profile, label in (("NORMAL", "Normal"), ("ST_ELEVATION", "ST Elevation")):
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setChecked(profile == active_profile)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setMinimumHeight(44)
            btn.setStyleSheet("""
                QPushButton {
                    min-height: 44px;
                    font-size: 16px;
                    padding: 8px;
                    color: white;
                    font-weight: bold;
                    border: 1px solid white;
                    border-radius: 4px;
                }
                QPushButton:hover {
                    background-color: #333;
                }
                QPushButton:checked {
                    background-color: #1a9a20;
                    border: 2px solid white;
                }
            """)
            btn.clicked.connect(lambda checked, p=profile: self.set_ecg_profile(p))
            self.ecg_button_group.addButton(btn)
            self.ecg_buttons[profile] = btn
            button_row.addWidget(btn)

        layout.addWidget(title)
        layout.addLayout(button_row)

    def _init_catheter_waveform_controls(self, layout, parent):
        title = QLabel("Catheter Waveform")
        title.setStyleSheet("""
            font-size: 18px;
            color: white;
            font-weight: bold;
            padding: 4px;
        """)
        title.setAlignment(Qt.AlignCenter)

        button_grid = QGridLayout()
        button_grid.setSpacing(8)
        self.catheter_button_group = QButtonGroup(parent)
        self.catheter_button_group.setExclusive(True)
        self.catheter_buttons = {}
        active_profile = self.current_params.get("catheter_profile", "RA")

        for index, profile in enumerate(("RA", "RV", "PA", "PAWP")):
            btn = QPushButton(profile)
            btn.setCheckable(True)
            btn.setChecked(profile == active_profile)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setMinimumHeight(48)
            btn.setStyleSheet("""
                QPushButton {
                    min-height: 48px;
                    font-size: 18px;
                    padding: 8px;
                    color: white;
                    font-weight: bold;
                    border: 1px solid white;
                    border-radius: 4px;
                }
                QPushButton:hover {
                    background-color: #333;
                }
                QPushButton:checked {
                    background-color: #3a8de0;
                    border: 2px solid white;
                }
            """)
            btn.clicked.connect(lambda checked, p=profile: self.set_catheter_profile(p))
            self.catheter_button_group.addButton(btn)
            self.catheter_buttons[profile] = btn
            button_grid.addWidget(btn, index // 2, index % 2)

        layout.addWidget(title)
        layout.addLayout(button_grid)

    def create_discussion_panel(self):
        panel = QFrame()
        panel.setFrameShape(QFrame.StyledPanel)
        panel.setStyleSheet("""
            background-color: #000000;
            border-radius: 8px;
            border: 1px solid #FFFFFF;
        """)
        
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(10)

        self._init_ecg_pattern_controls(layout, panel)
        layout.addSpacing(6)
        self._init_catheter_waveform_controls(layout, panel)
        layout.addStretch()
        
        return panel

    def create_advanced_monitors_panel(self):
        panel = QFrame()
        panel.setFrameShape(QFrame.StyledPanel)
        panel.setStyleSheet("""
            background-color: #000000;
            border-radius: 8px;
            border: 1px solid #FFFFFF;
        """)
        
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)
        
        title = ClickableViewerTitleLabel(self, "full", "Advanced Monitors")
        title.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        header_font = QFont(title.font())
        header_font.setPixelSize(18)
        header_font.setBold(True)

        calculate_button = QPushButton("Calculate")
        calculate_button.setCursor(Qt.PointingHandCursor)
        calculate_button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        calculate_button.setFont(header_font)
        calculate_button.setStyleSheet("""
            QPushButton {
                padding: 4px 12px;
                color: white;
                background-color: #FF9800;
                border: 1px solid white;
                border-radius: 4px;
            }
            QPushButton:hover {
                background-color: #e68900;
            }
        """)
        calculate_button.setFixedHeight(title.sizeHint().height())
        calculate_button.clicked.connect(self.run_advanced_monitor_calculate)
        self.advanced_monitor_calculate_btn = calculate_button

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(0)
        header.addWidget(title, 1)
        header.addWidget(calculate_button, 0)

        tab_row = QHBoxLayout()
        tab_row.setSpacing(6)
        self.advanced_monitor_button_group = QButtonGroup(panel)
        self.advanced_monitor_button_group.setExclusive(True)
        self.advanced_monitor_buttons = {}
        active_device = self.current_params.get("advanced_monitor_device", "swanganz")

        for device, label in (("swanganz", "Swan-Ganz"), ("ecmo", "ECMO"), ("picco", "PiCCO")):
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setChecked(device == active_device)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setMinimumHeight(36)
            btn.setStyleSheet("""
                QPushButton {
                    min-height: 36px;
                    font-size: 14px;
                    padding: 6px 10px;
                    color: white;
                    font-weight: bold;
                    border: 1px solid white;
                    border-radius: 4px;
                }
                QPushButton:hover {
                    background-color: #333;
                }
                QPushButton:checked {
                    background-color: #3a8de0;
                    border: 2px solid white;
                }
            """)
            btn.clicked.connect(lambda checked, d=device: self.set_advanced_monitor_device(d))
            self.advanced_monitor_button_group.addButton(btn)
            self.advanced_monitor_buttons[device] = btn
            tab_row.addWidget(btn)

        self.advanced_monitor_stack = QStackedWidget()
        self.advanced_monitor_stack.addWidget(self._create_swan_ganz_controls_page())
        self.advanced_monitor_stack.addWidget(self._create_ecmo_controls_page())
        self.advanced_monitor_stack.addWidget(self._create_picco_controls_page())
        self.advanced_monitor_stack.setCurrentIndex(
            ADVANCED_MONITOR_DEVICE_INDEX.get(active_device, 0)
        )
        calculate_button.setVisible(active_device in ("swanganz", "picco"))
        
        layout.addLayout(header)
        layout.addLayout(tab_row)
        layout.addWidget(self.advanced_monitor_stack, 1)
        
        return panel

    def _create_advanced_monitor_placeholder_page(self, device_name):
        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(12, 12, 12, 12)

        label = QLabel(f"{device_name}\n\nComing soon")
        label.setAlignment(Qt.AlignCenter)
        label.setStyleSheet("""
            font-size: 18px;
            color: #a0c0e0;
            font-weight: bold;
            padding: 24px;
        """)
        page_layout.addStretch(1)
        page_layout.addWidget(label)
        page_layout.addStretch(1)
        return page

    def _create_swan_ganz_controls_page(self):
        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setStyleSheet("""
            QScrollArea {
                border: none;
                background: transparent;
            }
            QScrollBar:vertical {
                background: #D3D3D3;
                width: 12px;
                border-radius: 6px;
                margin: 0px;
            }
            QScrollBar::handle:vertical {
                background: #000000;
                min-height: 20px;
                border-radius: 6px;
            }
            QScrollBar::add-line:vertical, 
            QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QScrollBar::add-page:vertical, 
            QScrollBar::sub-page:vertical {
                background: none;
            }
        """)
        
        content = QWidget()
        scroll.setWidget(content)
        
        grid = QGridLayout(content)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(4)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 3)
        grid.setColumnStretch(2, 1)
        
        swan_ganz_params = self.SWAN_GANZ_PARAM_UNITS

        color_map = {
            "CO": "#FF9800",
            "SV": "#FF9800", "SVR": "#FFFFFF", "PVR": "#FFFFFF",
            "LCW": "#FF3333", "LCWI": "#FF3333",
            "LVSW": "#FF7777", "LVSWI": "#FF7777",
            "RCW": "#3a8de0", "RCWI": "#3a8de0",
            "RVSW": "#64B5F6", "RVSWI": "#64B5F6",
            "CI": "#FF9800", "SI": "#FF9800",
            "SVRI": "#FFFFFF", "PVRI": "#FFFFFF",
        }
        
        read_only_params = set()
        scaled_float_params = set(self.SWAN_GANZ_SLIDER_SCALE.keys())
        
        for i, (param, unit) in enumerate(swan_ganz_params):
            color = color_map.get(param, "white")
            label = QLabel(f"{param} ({unit}):")
            label.setStyleSheet(f"""
                font-size: 14px;
                color: {color}; 
                font-weight: bold;
            """)
            label.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
            
            input_field = self._create_param_line_edit(param, self.current_params.get(param, ""))
            input_field.setStyleSheet(f"""
                QLineEdit {{
                    min-height: 28px;
                    max-width: 50px;
                    min-width: 40px;
                    font-size: 14px;
                    padding: 4px;
                    color: {color};
                    font-weight: bold;
                    background-color: #000000;
                    border: 1px solid white;
                    text-align: center;
                }}
            """)
            input_field.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
            input_field.setObjectName(f"swan_ganz_{param}")
            input_field.setAlignment(Qt.AlignCenter)
            
            if param in read_only_params:
                input_field.setReadOnly(True)
                input_field.setStyleSheet("""
                    QLineEdit {
                        min-height: 28px;
                        max-width: 50px;
                        min-width: 40px;
                        font-size: 14px;
                        padding: 4px;
                        color: #aaa;
                        font-weight: bold;
                        background-color: #333;
                        border: 1px solid white;
                        text-align: center;
                    }
                """)
            else:
                input_field.editingFinished.connect(lambda p=param: self.apply_param_from_text(p))
            
            slider = QSlider(Qt.Horizontal)

            if param in scaled_float_params:
                slider_min, slider_max = self._param_slider_range(param)
                param_lo, _ = self.param_ranges.get(param, (0, 100))
                current_value = float(self.current_params.get(param, param_lo))
                slider_value = self._value_to_slider(param, current_value)
                slider.setRange(slider_min, slider_max)
                slider.setValue(slider_value)
            else:
                min_val, max_val = self.param_ranges.get(param, (0, 100))
                current_value = float(self.current_params.get(param, min_val))
                slider_value = int(round(current_value))
                slider.setRange(int(round(min_val)), int(round(max_val)))
                slider.setValue(slider_value)
            
            slider.setSingleStep(1)
            slider.setPageStep(5)
            slider.setStyleSheet(f"""
                QSlider {{
                    min-height: 20px;
                    border: none;
                }}
                QSlider::groove:horizontal {{
                    height: 6px;
                    background: #d3d3d3;
                    margin: 0px;
                    border-radius: 3px;
                }}
                QSlider::handle:horizontal {{
                    background: {color};
                    width: 18px;
                    height: 18px;
                    margin: -6px 0;
                    border-radius: 9px;
                }}
                QSlider::sub-page:horizontal {{
                    background: {color};
                    border-radius: 3px;
                }}
            """)
            slider.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            slider.setObjectName(f"slider_{param}")
            slider.setCursor(Qt.PointingHandCursor)
            
            if param in read_only_params:
                slider.setEnabled(False)
                slider.setStyleSheet("""
                    QSlider {
                        min-height: 20px;
                        border: none;
                    }
                    QSlider::groove:horizontal {
                        height: 6px;
                        background: #666;
                        margin: 0px;
                        border-radius: 3px;
                    }
                    QSlider::handle:horizontal {
                        background: #666;
                        width: 18px;
                        height: 18px;
                        margin: -6px 0;
                        border-radius: 9px;
                    }
                    QSlider::sub-page:horizontal {
                        background: #666;
                        border-radius: 3px;
                    }
                """)
            else:
                slider.valueChanged.connect(lambda value, p=param: self.update_param_from_slider(p, value))
            
            grid.addWidget(label, i, 0)
            grid.addWidget(slider, i, 1)
            grid.addWidget(input_field, i, 2)
        
        page_layout.addWidget(scroll)
        self.swan_ganz_scroll = scroll
        
        return page

    def _create_picco_controls_page(self):
        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setStyleSheet("""
            QScrollArea {
                border: none;
                background: transparent;
            }
            QScrollBar:vertical {
                background: #D3D3D3;
                width: 12px;
                border-radius: 6px;
                margin: 0px;
            }
            QScrollBar::handle:vertical {
                background: #000000;
                min-height: 20px;
                border-radius: 6px;
            }
            QScrollBar::add-line:vertical, 
            QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QScrollBar::add-page:vertical, 
            QScrollBar::sub-page:vertical {
                background: none;
            }
        """)

        content = QWidget()
        scroll.setWidget(content)

        grid = QGridLayout(content)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(4)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 3)
        grid.setColumnStretch(2, 1)

        color_map = {
            "PPV": "#FFFFFF",
            "SVV": "#FFFFFF",
            "GEDI": "#08e8de",
            "SVRI": "#08e8de",
            "ELWI": "#00FF08",
            "PVPI": "#00FF08",
            "SVI": "#FF9800",
            "GEF": "#08e8de",
            "CFI": "#FFFFFF",
            "CPI": "#00FF08",
            "CO": "#FF9800",
            "CI": "#FF9800",
        }

        for i, (label, unit) in enumerate(self.PICCO_PARAM_UNITS):
            param = self._picco_storage_key(label)
            color = color_map.get(label, "white")
            read_only = param in self.PICCO_READ_ONLY_PARAMS

            param_label = QLabel(f"{label} ({unit}):" if unit else f"{label}:")
            param_label.setStyleSheet(f"""
                font-size: 14px;
                color: {color};
                font-weight: bold;
            """)
            param_label.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)

            input_field = self._create_param_line_edit(
                param,
                self.current_params.get(param, ""),
                arrow_enabled=not read_only,
            )
            input_field.setObjectName(f"picco_{param}")
            input_field.setAlignment(Qt.AlignCenter)
            input_field.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
            if read_only:
                input_field.setReadOnly(True)
                input_field.setStyleSheet("""
                    QLineEdit {
                        min-height: 28px;
                        max-width: 50px;
                        min-width: 40px;
                        font-size: 14px;
                        padding: 4px;
                        color: #aaa;
                        font-weight: bold;
                        background-color: #333;
                        border: 1px solid white;
                        text-align: center;
                    }
                """)
            else:
                input_field.setStyleSheet(f"""
                    QLineEdit {{
                        min-height: 28px;
                        max-width: 50px;
                        min-width: 40px;
                        font-size: 14px;
                        padding: 4px;
                        color: {color};
                        font-weight: bold;
                        background-color: #000000;
                        border: 1px solid white;
                        text-align: center;
                    }}
                """)
                input_field.editingFinished.connect(lambda p=param: self.apply_param_from_text(p))

            slider = QSlider(Qt.Horizontal)
            if self._param_uses_slider_scale(param):
                slider_min, slider_max = self._param_slider_range(param)
                param_lo, _ = self.param_ranges.get(param, (0, 100))
                current_value = float(self.current_params.get(param, param_lo))
                slider_value = self._value_to_slider(param, current_value)
                slider.setRange(slider_min, slider_max)
                slider.setValue(slider_value)
            else:
                min_val, max_val = self.param_ranges.get(param, (0, 100))
                current_value = float(self.current_params.get(param, min_val))
                slider_value = int(round(current_value))
                slider.setRange(int(round(min_val)), int(round(max_val)))
                slider.setValue(slider_value)

            slider.setSingleStep(1)
            slider.setPageStep(5)
            slider.setObjectName(f"slider_picco_{param}")
            slider.setCursor(Qt.PointingHandCursor)
            slider.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

            if read_only:
                slider.setEnabled(False)
                slider.setStyleSheet("""
                    QSlider {
                        min-height: 20px;
                        border: none;
                    }
                    QSlider::groove:horizontal {
                        height: 6px;
                        background: #666;
                        margin: 0px;
                        border-radius: 3px;
                    }
                    QSlider::handle:horizontal {
                        background: #666;
                        width: 18px;
                        height: 18px;
                        margin: -6px 0;
                        border-radius: 9px;
                    }
                    QSlider::sub-page:horizontal {
                        background: #666;
                        border-radius: 3px;
                    }
                """)
            else:
                slider.setStyleSheet(f"""
                    QSlider {{
                        min-height: 20px;
                        border: none;
                    }}
                    QSlider::groove:horizontal {{
                        height: 6px;
                        background: #d3d3d3;
                        margin: 0px;
                        border-radius: 3px;
                    }}
                    QSlider::handle:horizontal {{
                        background: {color};
                        width: 18px;
                        height: 18px;
                        margin: -6px 0;
                        border-radius: 9px;
                    }}
                    QSlider::sub-page:horizontal {{
                        background: {color};
                        border-radius: 3px;
                    }}
                """)
                slider.valueChanged.connect(lambda value, p=param: self.update_param_from_slider(p, value))

            grid.addWidget(param_label, i, 0)
            grid.addWidget(slider, i, 1)
            grid.addWidget(input_field, i, 2)

        page_layout.addWidget(scroll)
        self.picco_scroll = scroll
        return page

    def _create_ecmo_controls_page(self):
        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setStyleSheet("""
            QScrollArea {
                border: none;
                background: transparent;
            }
            QScrollBar:vertical {
                background: #D3D3D3;
                width: 12px;
                border-radius: 6px;
                margin: 0px;
            }
            QScrollBar::handle:vertical {
                background: #000000;
                min-height: 20px;
                border-radius: 6px;
            }
            QScrollBar::add-line:vertical,
            QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QScrollBar::add-page:vertical,
            QScrollBar::sub-page:vertical {
                background: none;
            }
        """)

        content = QWidget()
        scroll.setWidget(content)

        grid = QGridLayout(content)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(4)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 3)
        grid.setColumnStretch(2, 1)

        for i, (param, unit) in enumerate(ECMO_PARAM_UNITS):
            color = ECMO_CONTROLLER_COLORS.get(param, "#a0c0e0")
            label_text = ECMO_CONTROL_LABELS.get(param, param)
            read_only = param in ECMO_READ_ONLY_PARAMS
            param_label = QLabel(f"{label_text} ({unit}):")
            param_label.setStyleSheet(f"""
                font-size: 14px;
                color: {color};
                font-weight: bold;
            """)
            param_label.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)

            input_field = self._create_param_line_edit(
                param,
                self.current_params.get(param, ""),
                arrow_enabled=not read_only,
            )
            input_field.setObjectName(f"ecmo_{param}")
            input_field.setAlignment(Qt.AlignCenter)
            input_field.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
            if read_only:
                input_field.setReadOnly(True)
                input_field.setStyleSheet("""
                    QLineEdit {
                        min-height: 28px;
                        max-width: 50px;
                        min-width: 40px;
                        font-size: 14px;
                        padding: 4px;
                        color: #aaa;
                        font-weight: bold;
                        background-color: #333;
                        border: 1px solid white;
                        text-align: center;
                    }
                """)
            else:
                input_field.setStyleSheet(f"""
                    QLineEdit {{
                        min-height: 28px;
                        max-width: 50px;
                        min-width: 40px;
                        font-size: 14px;
                        padding: 4px;
                        color: {color};
                        font-weight: bold;
                        background-color: #000000;
                        border: 1px solid white;
                        text-align: center;
                    }}
                """)
                input_field.editingFinished.connect(lambda p=param: self.apply_param_from_text(p))

            slider = QSlider(Qt.Horizontal)
            if not read_only:
                if self._param_uses_slider_scale(param):
                    slider_min, slider_max = self._param_slider_range(param)
                    param_lo, _ = self.param_ranges.get(param, (0, 100))
                    current_value = float(self.current_params.get(param, param_lo))
                    slider_value = self._value_to_slider(param, current_value)
                    slider.setRange(slider_min, slider_max)
                    slider.setValue(slider_value)
                else:
                    min_val, max_val = self.param_ranges.get(param, (0, 100))
                    current_value = float(self.current_params.get(param, min_val))
                    slider_value = int(round(current_value))
                    slider.setRange(int(round(min_val)), int(round(max_val)))
                    slider.setValue(slider_value)

            slider.setSingleStep(int(ECMO_STEP_PARAMS.get(param, 1)))
            slider.setPageStep(max(5, int(ECMO_STEP_PARAMS.get(param, 1)) * 5))
            slider.setObjectName(f"slider_ecmo_{param}")
            slider.setCursor(Qt.PointingHandCursor)
            slider.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

            if read_only:
                slider.setEnabled(False)
                slider.setStyleSheet("""
                    QSlider {
                        min-height: 20px;
                        border: none;
                    }
                    QSlider::groove:horizontal {
                        height: 6px;
                        background: #666;
                        margin: 0px;
                        border-radius: 3px;
                    }
                    QSlider::handle:horizontal {
                        background: #666;
                        width: 18px;
                        height: 18px;
                        margin: -6px 0;
                        border-radius: 9px;
                    }
                    QSlider::sub-page:horizontal {
                        background: #666;
                        border-radius: 3px;
                    }
                """)
            else:
                slider.setStyleSheet(f"""
                    QSlider {{
                        min-height: 20px;
                        border: none;
                    }}
                    QSlider::groove:horizontal {{
                        height: 6px;
                        background: #d3d3d3;
                        margin: 0px;
                        border-radius: 3px;
                    }}
                    QSlider::handle:horizontal {{
                        background: {color};
                        width: 18px;
                        height: 18px;
                        margin: -6px 0;
                        border-radius: 9px;
                    }}
                    QSlider::sub-page:horizontal {{
                        background: {color};
                        border-radius: 3px;
                    }}
                """)
                slider.valueChanged.connect(lambda value, p=param: self.update_param_from_slider(p, value))

            grid.addWidget(param_label, i, 0)
            grid.addWidget(slider, i, 1)
            grid.addWidget(input_field, i, 2)

        page_layout.addWidget(scroll)
        self.ecmo_scroll = scroll
        return page

    def set_advanced_monitor_device(self, device):
        if device not in ADVANCED_MONITOR_DEVICE_INDEX:
            return
        self.current_params["advanced_monitor_device"] = device
        self._sync_advanced_monitor_tab_checks()
        self.schedule_viewer_update(immediate=True)

    def create_patient_status_panel(self):
        panel = QFrame()
        panel.setFrameShape(QFrame.StyledPanel)
        panel.setStyleSheet("""
            background-color: #000000;
            border-radius: 8px;
            border: 1px solid #FFFFFF;
        """)

        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)
        
        title = QLabel("Patient Info")
        title.setStyleSheet("""
            font-size: 18px;
            color: white;
            font-weight: bold;
            padding: 4px;
        """)
        title.setAlignment(Qt.AlignCenter)
        layout.addWidget(title)
        
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setStyleSheet("""
            QScrollArea {
                border: none;
                background: transparent;
            }
            QScrollBar:vertical {
                background: #D3D3D3;
                width: 12px;
                border-radius: 6px;
                margin: 0px;
            }
            QScrollBar::handle:vertical {
                background: #000000;
                min-height: 20px;
                border-radius: 6px;
            }
            QScrollBar::add-line:vertical, 
            QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QScrollBar::add-page:vertical, 
            QScrollBar::sub-page:vertical {
                background: none;
            }
        """)
        
        content = QWidget()
        content.setStyleSheet("background: transparent;")
        scroll.setWidget(content)
        
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(10, 10, 10, 10)
        content_layout.setSpacing(10)
        
        patient_params = [
            ("Weight", "KG"), ("Height", "CM"), "Gender"
        ]
        
        for param in patient_params:
            hbox = QHBoxLayout()
            hbox.setSpacing(5)
            
            if param == "Gender":
                label = QLabel("Gender:")
                label.setStyleSheet("""
                    font-size: 16px; 
                    color: white; 
                    font-weight: bold;
                    min-width: 80px;
                """)
                hbox.addWidget(label)
                
                combo = QComboBox()
                combo.setObjectName("gender_combo")
                combo.addItem("Male", "male")
                combo.addItem("Female", "female")
                combo.setCurrentText(self.current_params.get("Gender", "male").capitalize())
                combo.setStyleSheet("""
                    QComboBox {
                        min-height: 28px;
                        font-size: 16px;
                        padding: 4px;
                        color: white;
                        font-weight: bold;
                        background-color: #000000;
                        border: 1px solid white;
                    }
                    QComboBox::drop-down {
                        width: 24px;
                        border-left: 1px solid white;
                    }
                    QComboBox QAbstractItemView {
                        color: white;
                        background-color: #000000;
                        selection-background-color: #333;
                    }
                """)
                combo.currentIndexChanged.connect(
                    lambda idx, p="Gender": self.track_parameter_change(p, combo.currentData()))
                
                combo.setCursor(Qt.PointingHandCursor)
                hbox.addWidget(combo, 1)
            else:
                param_name, unit = param
                label = QLabel(f"{param_name} ({unit}):")
                label.setStyleSheet("""
                    font-size: 16px; 
                    color: white; 
                    font-weight: bold;
                    min-width: 80px;
                """)
                hbox.addWidget(label)
                
                input_field = self._create_param_line_edit(param_name, self.current_params.get(param_name, ""))
                input_field.setStyleSheet("""
                    QLineEdit {
                        min-height: 28px;
                        max-width: 40px;
                        font-size: 18px;
                        padding: 4px;
                        color: white;
                        font-weight: bold;
                        background-color: #000000;
                        border: 1px solid white;
                        text-align: center;
                    }
                """)
                input_field.setAlignment(Qt.AlignCenter)
                input_field.setObjectName(f"patient_{param_name}")
                input_field.editingFinished.connect(
                    lambda p=param_name: self.apply_param_from_text(p))
                
                slider = QSlider(Qt.Horizontal)
                min_val, max_val = self.param_ranges.get(param_name, (0, 100))
                slider.setRange(int(round(min_val)), int(round(max_val)))
                
                # Get initial value from current_params
                initial_value = int(round(float(self.current_params.get(param_name, min_val))))
                slider.setValue(initial_value)
                
                slider.setSingleStep(1)
                slider.setPageStep(5)
                slider.setStyleSheet("""
                    QSlider {
                        min-height: 20px;
                        border: none;
                    }
                    QSlider::groove:horizontal {
                        height: 6px;
                        background: #d3d3d3;
                        margin: 0px;
                        border-radius: 3px;
                    }
                    QSlider::handle:horizontal {
                        background: #4CAF50;
                        width: 18px;
                        height: 18px;
                        margin: -6px 0;
                        border-radius: 9px;
                    }
                    QSlider::sub-page:horizontal {
                        background: #4CAF50;
                        border-radius: 3px;
                    }
                """)
                slider.setObjectName(f"slider_{param_name}")
                slider.valueChanged.connect(lambda value, p=param_name: self.update_param_from_slider(p, value))
                slider.setCursor(Qt.PointingHandCursor)

                hbox.addWidget(input_field, 1)
                hbox.addWidget(slider, 2)
                
            content_layout.addLayout(hbox)
        
        notes_label = QLabel("Notes:")
        notes_label.setStyleSheet("""
                font-size: 16px; 
                color: white; 
                font-weight: bold;
                min-width: 80px;
            """)
        content_layout.addWidget(notes_label)
        
        self.notes_field = QTextEdit()
        self.notes_field.setPlainText(self.current_params.get("notes", ""))
        self.notes_field.setPlaceholderText("Enter patient notes, observations, or clinical findings here...")
        self.notes_field.setStyleSheet("""
            QTextEdit {
                min-height: 80px;
                font-size: 16px;
                padding: 5px;
                color: white;
                font-weight: bold;
                background-color: #000000;
                border: 1px solid white;
            }
        """)
        self.notes_field.textChanged.connect(self._on_notes_changed)
        content_layout.addWidget(self.notes_field)
        
        layout.addWidget(scroll)
        
        return panel

    def create_imaging_panel(self):
        panel = QFrame()
        panel.setFrameShape(QFrame.StyledPanel)
        panel.setStyleSheet("""
            background-color: #000000;
            border-radius: 8px;
            border: 1px solid #FFFFFF;
        """)
        
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)
        
        title = ClickableViewerTitleLabel(self, "imaging", "Imaging")
        layout.addWidget(title)
        
        self.image_preview = QLabel()
        self.image_preview.setAlignment(Qt.AlignCenter)
        self.image_preview.setStyleSheet("""
            QLabel {
                background-color: #1a1a1a;
                border: 2px dashed #666;
                color: #666;
                font-size: 14px;
            }
        """)
        self.image_preview.setText("No image loaded")
        self.image_preview.setMinimumSize(200, 150)
        
        nav_layout = QHBoxLayout()
        
        self.prev_button = QPushButton("◀")
        self.prev_button.setStyleSheet("""
            QPushButton {
                min-height: 30px;
                min-width: 40px;
                font-size: 16px;
                color: white;
                font-weight: bold;
                border: 1px solid white;
            }
            QPushButton:hover {
                background-color: #333;
            }
            QPushButton:disabled {
                background-color: #666666;
            }
        """)
        self.prev_button.clicked.connect(self.previous_image)
        self.prev_button.setEnabled(False)
        self.prev_button.setCursor(Qt.PointingHandCursor)
        
        self.next_button = QPushButton("▶")
        self.next_button.setStyleSheet("""
            QPushButton {
                min-height: 30px;
                min-width: 40px;
                font-size: 16px;
                color: white;
                font-weight: bold;
                border: 1px solid white;
            }
            QPushButton:hover {
                background-color: #333;
            }
            QPushButton:disabled {
                background-color: #666666;
            }
        """)
        self.next_button.clicked.connect(self.next_image)
        self.next_button.setEnabled(False)
        self.next_button.setCursor(Qt.PointingHandCursor)
        
        self.image_counter = QLabel("0/0")
        self.image_counter.setStyleSheet("""
            color: white;
            font-size: 14px;
            font-weight: bold;
        """)
        self.image_counter.setAlignment(Qt.AlignCenter)
        
        nav_layout.addStretch()
        nav_layout.addWidget(self.prev_button)
        nav_layout.addWidget(self.image_counter)
        nav_layout.addWidget(self.next_button)
        nav_layout.addStretch()
        
        image_control_layout = QHBoxLayout()
        
        self.add_images_button = QPushButton("Add Images")
        self.add_images_button.setStyleSheet("""
            QPushButton {
                min-height: 28px;
                font-size: 14px;
                padding: 4px;
                color: white;
                font-weight: bold;
                border: 1px solid white;
            }
            QPushButton:hover {
                background-color: #333;
            }
        """)
        self.add_images_button.clicked.connect(self.select_scenario_images)
        self.add_images_button.setCursor(Qt.PointingHandCursor)
        
        self.clear_all_button = QPushButton("Clear All")
        self.clear_all_button.setStyleSheet("""
            QPushButton {
                min-height: 28px;
                font-size: 14px;
                padding: 4px;
                color: white;
                font-weight: bold;
                border: 1px solid white;
            }
            QPushButton:hover {
                background-color: #333;
            }
        """)
        self.clear_all_button.clicked.connect(self.clear_scenario_images)
        self.clear_all_button.setEnabled(False)
        self.clear_all_button.setCursor(Qt.PointingHandCursor)
        
        image_control_layout.addWidget(self.add_images_button)
        image_control_layout.addWidget(self.clear_all_button)
        
        layout.addWidget(self.image_preview)
        layout.addLayout(nav_layout)
        layout.addLayout(image_control_layout)
        layout.addStretch()
        
        return panel

    def _get_swan_ganz_scroll_pos(self):
        if self.swan_ganz_scroll:
            return self.swan_ganz_scroll.verticalScrollBar().value()
        return 0

    def _get_picco_scroll_pos(self):
        if self.picco_scroll:
            return self.picco_scroll.verticalScrollBar().value()
        return 0

    def _get_ecmo_scroll_pos(self):
        if self.ecmo_scroll:
            return self.ecmo_scroll.verticalScrollBar().value()
        return 0

    def _set_swan_ganz_scroll_pos(self, pos):
        if self.swan_ganz_scroll:
            self.swan_ganz_scroll.verticalScrollBar().setValue(pos)

    def _set_picco_scroll_pos(self, pos):
        if self.picco_scroll:
            self.picco_scroll.verticalScrollBar().setValue(pos)

    def _set_ecmo_scroll_pos(self, pos):
        if self.ecmo_scroll:
            self.ecmo_scroll.verticalScrollBar().setValue(pos)

    def sync_derived_params(self):
        """Recalculate derived pressures and mirror linked monitor values."""
        scroll_pos = self._get_swan_ganz_scroll_pos()
        derived = [
            ("BP_S", "BP_D", "MAP", None),
            ("PAP_S", "PAP_D", "PAP_MEAN", None),
        ]
        for systolic_param, diastolic_param, mean_param, mirror_params in derived:
            if systolic_param in self.current_params and diastolic_param in self.current_params:
                try:
                    self.update_mean_pressure(
                        systolic_param, diastolic_param, mean_param, mirror_params=mirror_params
                    )
                except (ValueError, TypeError):
                    pass
        self._set_swan_ganz_scroll_pos(scroll_pos)
        self.sync_ecmo_derived_params()

    def sync_ecmo_derived_params(self):
        """Enforce P_int ≥ P_art, then recalculate ECMO ΔP."""
        p_int = float(self.current_params.get("ECMO_P_INT", 0) or 0)
        p_art = float(self.current_params.get("ECMO_P_ART", 0) or 0)
        if p_int < p_art:
            p_int = p_art
            self.current_params["ECMO_P_INT"] = p_int
            self.set_param_input_text("ECMO_P_INT", p_int)
            self._sync_slider_to_param("ECMO_P_INT", p_int)
        dp = calculate_ecmo_dp(self.current_params)
        if dp is not None:
            self.current_params["ECMO_DP"] = dp
            self.set_param_input_text("ECMO_DP", dp)

    def sync_ecmo_hct_from_hb(self):
        hct = calculate_ecmo_hct(self.current_params)
        if hct is None:
            return
        hct = self._clamp_param_value("ECMO_HCT", hct)
        self.current_params["ECMO_HCT"] = hct
        self.set_param_input_text("ECMO_HCT", hct)
        self._sync_slider_to_param("ECMO_HCT", hct)

    def set_param_input_text(self, param, value):
        text = self._format_param_value(param, value)
        for prefix in ("vitals_", "swan_ganz_", "picco_", "ecmo_", "patient_"):
            input_field = self.findChild(QLineEdit, f"{prefix}{param}")
            if input_field:
                input_field.blockSignals(True)
                input_field.setText(text)
                input_field.blockSignals(False)

    def update_mean_pressure(self, systolic_param, diastolic_param, mean_param, mirror_params=None):
        systolic = float(self.current_params.get(systolic_param, 0))
        diastolic = float(self.current_params.get(diastolic_param, 0))
        mean_value = int(round((2 * diastolic + systolic) / 3))
        self.current_params[mean_param] = mean_value
        self.set_param_input_text(mean_param, mean_value)
        mean_slider = self.findChild(QSlider, f"slider_{mean_param}")
        if mean_slider:
            mean_slider.blockSignals(True)
            mean_slider.setValue(mean_value)
            mean_slider.blockSignals(False)
        if mirror_params:
            for mirror_param in mirror_params:
                self.current_params[mirror_param] = mean_value
                self.set_param_input_text(mirror_param, mean_value)
                mirror_slider = self.findChild(QSlider, f"slider_{mirror_param}")
                if mirror_slider:
                    mirror_slider.blockSignals(True)
                    if mirror_slider.isEnabled():
                        mirror_slider.setValue(mean_value)
                    mirror_slider.blockSignals(False)

    def update_param_from_slider(self, param, value):
        try:
            if self._param_uses_slider_scale(param):
                scaled_value = self._slider_to_value(param, value)
            else:
                scaled_value = value

            scaled_value = self._clamp_param_value(param, scaled_value)

            expected_slider = (
                self._value_to_slider(param, scaled_value)
                if self._param_uses_slider_scale(param)
                else int(round(scaled_value))
            )
            if expected_slider != value:
                for slider in self._find_param_sliders(param):
                    slider.blockSignals(True)
                    slider.setValue(expected_slider)
                    slider.blockSignals(False)

            self.current_params[param] = scaled_value
            self.set_param_input_text(param, scaled_value)

            if param in ["BP_S", "BP_D"]:
                self.update_mean_pressure("BP_S", "BP_D", "MAP")
            if param in ["PAP_S", "PAP_D"]:
                self.update_mean_pressure("PAP_S", "PAP_D", "PAP_MEAN")

            if param in ["Weight", "Height", "Gender"]:
                weight = self.current_params.get("Weight", 70)
                height = self.current_params.get("Height", 175)
                gender = self.current_params.get("Gender", "male")
                
                bsa = self.calculate_bsa(weight, height)
                pbw = self.calculate_pbw(height, gender)
                
                self.current_params["BSA"] = bsa
                self.current_params["PBW"] = pbw
                
                for calc_param in ["BSA", "PBW"]:
                    input_field = self.findChild(QLineEdit, f"patient_{calc_param}")
                    if input_field:
                        input_field.setText(str(self.current_params[calc_param]))

            self.schedule_viewer_update()

            if param in ("ECMO_P_INT", "ECMO_P_ART"):
                self.sync_ecmo_derived_params()
            elif param == "ECMO_HB":
                self.sync_ecmo_hct_from_hb()

        except Exception as e:
            print(f"Error updating from slider: {str(e)}")

    def update_display(self):
        vitals_params = [
            "HR", "SpO2", # "ScvO2",
            "BP_S", "BP_D", "MAP", "PAP_S", "PAP_D", "PAP_MEAN",
            # "EtCO2", "RR",
            "CVPm", "PAWP",
        ]
        swan_ganz_params = [param for param, _ in self.SWAN_GANZ_PARAM_UNITS]
        for param in vitals_params + swan_ganz_params:
            self.set_param_input_text(param, self.current_params.get(param, 0))
        
        for param in ["Weight", "Height", "BSA", "PBW"]:
            input_field = self.findChild(QLineEdit, f"patient_{param}")
            if input_field:
                input_field.setText(str(int(self.current_params.get(param, 0))))

    def calculate_bsa(self, weight, height):
        try:
            weight = float(weight)
            height = float(height)
            return round(((weight * height) / 3600) ** 0.5, 2)
        except:
            return 0

    def calculate_pbw(self, height, gender):
        try:
            height = float(height)
            if gender == "male":
                return round(50 + 0.91 * (height - 152.4), 1)
            else:
                return round(45.5 + 0.91 * (height - 152.4), 1)
        except:
            return 0
        
    def _find_param_input(self, param):
        for prefix in ("vitals_", "swan_ganz_", "picco_", "ecmo_", "patient_"):
            input_field = self.findChild(QLineEdit, f"{prefix}{param}")
            if input_field:
                return input_field
        return None

    def _find_param_sliders(self, param):
        sliders = []
        for name in (f"slider_{param}", f"slider_picco_{param}", f"slider_ecmo_{param}"):
            slider = self.findChild(QSlider, name)
            if slider:
                sliders.append(slider)
        return sliders

    def _apply_pressure_constraints(self, param, value):
        value = float(value)
        if param == "BP_S":
            bp_d = float(self.current_params.get("BP_D", 0))
            if value < bp_d:
                value = bp_d
        elif param == "BP_D":
            bp_s = float(self.current_params.get("BP_S", 0))
            if value > bp_s:
                value = bp_s
        elif param == "PAP_S":
            pap_d = float(self.current_params.get("PAP_D", 0))
            if value < pap_d:
                value = pap_d
        elif param == "PAP_D":
            pap_s = float(self.current_params.get("PAP_S", 0))
            if value > pap_s:
                value = pap_s
        elif param == "ECMO_P_INT":
            p_art = float(self.current_params.get("ECMO_P_ART", 0))
            if value < p_art:
                value = p_art
        elif param == "ECMO_P_ART":
            p_int = float(self.current_params.get("ECMO_P_INT", 0))
            if value > p_int:
                value = p_int
        return value

    def _clamp_param_value(self, param, num_value):
        num_value = float(num_value)
        min_val, max_val = self.param_ranges.get(param, (0, 100))
        num_value = max(min_val, min(num_value, max_val))
        if param == "PVPI":
            num_value = max(1.0, min(num_value, 4.0))
        if param in {"BP_S", "BP_D", "PAP_S", "PAP_D", "ECMO_P_INT", "ECMO_P_ART"}:
            num_value = self._apply_pressure_constraints(param, num_value)
        step = ECMO_STEP_PARAMS.get(param)
        if step:
            num_value = round(num_value / step) * step
            num_value = max(min_val, min(num_value, max_val))
        return num_value

    def _sync_slider_to_param(self, param, num_value):
        slider_value = (
            self._value_to_slider(param, num_value)
            if self._param_uses_slider_scale(param)
            else int(round(float(num_value)))
        )
        for slider in self._find_param_sliders(param):
            slider.blockSignals(True)
            slider.setValue(slider_value)
            slider.blockSignals(False)

    def apply_param_from_text(self, param):
        if param in {"MAP", "PAP_MEAN", "ECMO_DP"}:
            return

        input_field = self._find_param_input(param)
        if not input_field:
            return

        raw = input_field.text().strip()
        if raw == "":
            self.set_param_input_text(param, self.current_params.get(param, 0))
            return

        try:
            num_value = float(raw)
        except ValueError:
            self.set_param_input_text(param, self.current_params.get(param, 0))
            return

        num_value = self._clamp_param_value(param, num_value)
        self.current_params[param] = num_value
        self._sync_slider_to_param(param, num_value)
        self.set_param_input_text(param, num_value)

        if param in ["BP_S", "BP_D"]:
            try:
                self.update_mean_pressure("BP_S", "BP_D", "MAP")
            except (ValueError, TypeError):
                pass

        if param in ["PAP_S", "PAP_D"]:
            try:
                self.update_mean_pressure("PAP_S", "PAP_D", "PAP_MEAN")
            except (ValueError, TypeError):
                pass

        if param in ["Weight", "Height"]:
            try:
                weight = float(self.current_params.get("Weight", 0) or 0)
                height = float(self.current_params.get("Height", 0) or 0)
                gender = self.current_params.get("Gender", "male")
                bsa = self.calculate_bsa(weight, height)
                pbw = self.calculate_pbw(height, gender)
                self.current_params["BSA"] = bsa
                self.current_params["PBW"] = pbw
                for calc_param in ["BSA", "PBW"]:
                    calc_field = self.findChild(QLineEdit, f"patient_{calc_param}")
                    if calc_field:
                        if calc_param == "BSA":
                            calc_field.setText(f"{bsa:.2f}")
                        else:
                            calc_field.setText(f"{pbw:.1f}")
            except (ValueError, TypeError):
                pass

        self.schedule_viewer_update()

        if param in ("ECMO_P_INT", "ECMO_P_ART"):
            self.sync_ecmo_derived_params()
        elif param == "ECMO_HB":
            self.sync_ecmo_hct_from_hb()

    def track_parameter_change(self, param, value):
        try:
            if param != "Gender":
                return
            self.current_params[param] = value

            try:
                weight = float(self.current_params.get("Weight", 0) or 0)
                height = float(self.current_params.get("Height", 0) or 0)
                gender = self.current_params.get("Gender", "male")
                bsa = self.calculate_bsa(weight, height)
                pbw = self.calculate_pbw(height, gender)
                self.current_params["BSA"] = bsa
                self.current_params["PBW"] = pbw
                for calc_param in ["BSA", "PBW"]:
                    input_field = self.findChild(QLineEdit, f"patient_{calc_param}")
                    if input_field:
                        if calc_param == "BSA":
                            input_field.setText(f"{bsa:.2f}")
                        else:
                            input_field.setText(f"{pbw:.1f}")
            except (ValueError, TypeError):
                pass

            self.schedule_viewer_update()

        except Exception as e:
            print(f"Error tracking parameter change: {str(e)}")
            import traceback
            traceback.print_exc()
    
    def set_catheter_profile(self, profile):
        if profile not in self.catheter_buttons:
            return
        self.current_params["catheter_profile"] = profile
        self._sync_catheter_button_checks()
        self.schedule_viewer_update(immediate=True)

    def set_ecg_profile(self, profile):
        if profile not in getattr(self, "ecg_buttons", {}):
            return
        self.current_params["ecg_profile"] = profile
        self._sync_ecg_button_checks()
        self.schedule_viewer_update(immediate=True)

    def sync_ui_with_current_params(self):
        """Sync all UI elements with current_params, including 0.0 values"""
        scroll_pos = self._get_swan_ganz_scroll_pos()
        picco_scroll_pos = self._get_picco_scroll_pos()
        ecmo_scroll_pos = self._get_ecmo_scroll_pos()
        self.sync_derived_params()
        for param, value in self.current_params.items():
            if param in ["Gender", "notes", "catheter_profile", "ecg_profile", "advanced_monitor_device"]:
                continue
            text = self._format_param_value(param, value)
            for prefix in ("vitals_", "swan_ganz_", "picco_", "ecmo_", "patient_"):
                input_field = self.findChild(QLineEdit, f"{prefix}{param}")
                if input_field:
                    input_field.blockSignals(True)
                    input_field.setText(text)
                    input_field.blockSignals(False)
        
        for param, value in self.current_params.items():
            if param in ["Gender", "notes", "catheter_profile", "ecg_profile", "advanced_monitor_device"]:
                continue
            try:
                float_value = float(value) if value != "" else 0.0
                self._sync_slider_to_param(param, float_value)
            except (ValueError, TypeError):
                pass
        
        # Update gender combo
        gender_combo = self.findChild(QComboBox, "gender_combo")
        if gender_combo:
            gender_combo.setCurrentText(self.current_params.get("Gender", "male").capitalize())
        
        # Update notes
        if self.notes_field:
            self.notes_field.blockSignals(True)
            self.notes_field.setPlainText(self.current_params.get("notes", ""))
            self.notes_field.blockSignals(False)

        self._sync_catheter_button_checks()
        self._sync_ecg_button_checks()
        self._sync_advanced_monitor_tab_checks()

        self._set_swan_ganz_scroll_pos(scroll_pos)
        self._set_picco_scroll_pos(picco_scroll_pos)
        self._set_ecmo_scroll_pos(ecmo_scroll_pos)
    
    def toggle_gender(self):
        current_gender = self.current_params.get("Gender", "male")
        new_gender = "female" if current_gender == "male" else "male"
        self.current_params["Gender"] = new_gender
        
        gender_combo = None
        for child in self.patient_panel.findChildren(QComboBox):
            if child.objectName() == "gender_combo":
                gender_combo = child
                break
        
        if gender_combo:
            gender_combo.setCurrentText(new_gender.capitalize())
        
        weight = self.current_params.get("Weight", 70)
        height = self.current_params.get("Height", 175)
        bsa = self.calculate_bsa(weight, height)
        pbw = self.calculate_pbw(height, new_gender)
        
        self.current_params["BSA"] = bsa
        self.current_params["PBW"] = pbw
        
        for calc_param in ["BSA", "PBW"]:
            input_field = self.findChild(QLineEdit, f"patient_{calc_param}")
            if input_field:
                input_field.setText(str(self.current_params[calc_param]))
        
        self.send_updates()

    def _on_notes_changed(self):
        if self.notes_field:
            self.current_params["notes"] = self.notes_field.toPlainText()
        self.schedule_viewer_update()

    def run_advanced_monitor_calculate(self):
        device = self.current_params.get("advanced_monitor_device", "swanganz")
        if device == "picco":
            self.calculate_picco_values()
        elif device == "swanganz":
            self.calculate_swan_ganz_values()

    def calculate_swan_ganz_values(self):
        """Overwrite Swan-Ganz derived fields from current vitals + CO + BSA."""
        results = calculate_swan_ganz(self.current_params)
        scroll_pos = self._get_swan_ganz_scroll_pos()
        for param, value in results.items():
            self.current_params[param] = value
            self.set_param_input_text(param, value)
            self._sync_slider_to_param(param, value)
        self._set_swan_ganz_scroll_pos(scroll_pos)
        self.schedule_viewer_update(immediate=True)

    def calculate_picco_values(self):
        """Overwrite PiCCO calculated fields from current vitals + manual inputs."""
        results = calculate_picco_derived(self.current_params)
        scroll_pos = self._get_picco_scroll_pos()
        for param, value in results.items():
            self.current_params[param] = value
            self.set_param_input_text(param, value)
            self._sync_slider_to_param(param, value)
        self._set_picco_scroll_pos(scroll_pos)
        self.schedule_viewer_update(immediate=True)

    def schedule_viewer_update(self, immediate=False):
        timer = getattr(self, "_viewer_push_timer", None)
        if immediate:
            if timer:
                timer.stop()
            self.send_updates()
            return
        if timer:
            timer.start(50)
        else:
            self.send_updates()

    def viewer_snapshot(self):
        self.sync_derived_params()
        update_data = {}
        param_list = [
            "HR", "SpO2",
            "BP_S", "BP_D", "MAP", "PAP_S", "PAP_D",
            "PAP_MEAN",
            "CVPm", "PAWP",
            *[param for param, _ in self.SWAN_GANZ_PARAM_UNITS],
            "PPV", "SVV", "GEDI", "ELWI", "PVPI", "CPI", "GEF", "CFI",
            *ECMO_PARAMS,
            "Weight", "Height", "Gender", "BSA", "PBW",
        ]
        for param in param_list:
            if param not in self.current_params:
                continue
            value = self.current_params[param]
            try:
                if param in ["Gender", "notes"]:
                    update_data[param] = str(value) if value not in ["", None] else ""
                elif (
                    param in self.SWAN_GANZ_SLIDER_SCALE
                    or param in self.PICCO_FLOAT_PARAMS
                    or param in ECMO_FLOAT_PARAMS
                    or param in ["BSA", "PBW"]
                ):
                    update_data[param] = float(value) if value not in ["", None] else 0.0
                else:
                    update_data[param] = int(float(value)) if value not in ["", None] else 0
            except (ValueError, TypeError):
                if param == "Gender":
                    update_data[param] = "male"
                elif (
                    param in self.SWAN_GANZ_SLIDER_SCALE
                    or param in self.PICCO_FLOAT_PARAMS
                    or param in ECMO_FLOAT_PARAMS
                    or param in ["BSA", "PBW"]
                ):
                    update_data[param] = 0.0
                else:
                    update_data[param] = 0

        if self.notes_field:
            update_data["notes"] = self.notes_field.toPlainText()
        else:
            update_data["notes"] = self.current_params.get("notes", "")
        update_data["catheter_profile"] = self.current_params.get("catheter_profile", "RA")
        update_data["ecg_profile"] = self.current_params.get("ecg_profile", "NORMAL")
        update_data["advanced_monitor_device"] = self.current_params.get("advanced_monitor_device", "swanganz")
        return update_data

    def send_updates(self):
        try:
            socketio.emit('parameter_update', self.viewer_snapshot())
        except Exception as e:
            print(f"Error sending updates: {str(e)}")
            import traceback
            traceback.print_exc()

    def start_server(self):
        try:
            self._server_verify_attempts = 0
            self.server_thread = threading.Thread(
                target=run_flask_server,
                daemon=True,
                name="Flask_Server"
            )
            self.server_thread.start()
            # One-file exes can take several seconds to unpack + start on slower PCs
            QTimer.singleShot(2000, self.verify_server_startup)
        except Exception as e:
            print(f"Error starting server: {e}")
            import traceback
            traceback.print_exc()
    
    def viewer_base_url(self, local=True):
        if local:
            host = "127.0.0.1"
        else:
            host = get_lan_ip() or "127.0.0.1"
        return f"http://{host}:{SERVER_PORT}"

    def refresh_viewer_url_display(self):
        lan_ip = get_lan_ip()
        if lan_ip:
            base = self.viewer_base_url(local=False)
            lines = [
                f"Menu (share this): {base}/",
                f"Full view: {base}/full",
            ]
            for panel in VIEWER_PANEL_PATHS:
                lines.append(f"{panel}: {base}/{panel}")
            self.viewer_urls_label.setText("\n".join(lines))
            self.viewer_urls_label.setToolTip(
                "Share the Menu URL with devices on the same WiFi — "
                "they pick Full View, Vitals, Swan-Ganz, or Imaging."
            )
        else:
            self.viewer_urls_label.setText("WiFi: LAN IP unavailable (check network connection)")
            self.viewer_urls_label.setToolTip("")

    def open_viewer_panel(self, panel_path=""):
        panel_path = (panel_path or "").strip("/")
        url = self.viewer_base_url(local=True)
        if panel_path:
            url = f"{url}/{panel_path}"
        try:
            webbrowser.open(url)
        except Exception as e:
            print(f"Error opening browser: {e}")

    def verify_server_startup(self):
        self._server_verify_attempts = getattr(self, "_server_verify_attempts", 0) + 1
        url = f"http://127.0.0.1:{SERVER_PORT}"
        try:
            response = requests.get(url, timeout=2)
            if response.status_code == 200:
                self.status_label.setText(f"Status: Running (port {SERVER_PORT})")
                self.status_label.setToolTip(
                    f"Local menu: http://127.0.0.1:{SERVER_PORT}/"
                )
                self.refresh_viewer_url_display()
                self.open_viewer_button.setEnabled(True)
                return
        except requests.exceptions.RequestException:
            pass

        # Retry for up to ~20s (onefile cold start on older machines)
        if self._server_verify_attempts < 10:
            self.status_label.setText(f"Status: Starting... ({self._server_verify_attempts}/10)")
            QTimer.singleShot(2000, self.verify_server_startup)
            return

        self.status_label.setText("Status: Failed to connect")
        self.status_label.setToolTip(
            f"Could not reach http://127.0.0.1:{SERVER_PORT}.\n"
            f"Firewall does not block localhost — the server likely did not start."
        )
        QMessageBox.warning(
            self,
            "Viewer server not running",
            f"Could not connect to http://127.0.0.1:{SERVER_PORT}.\n\n"
            f"Windows Firewall does not block localhost, so the web server "
            f"probably crashed or never started.",
            QMessageBox.Ok,
        )
    
    def open_browser(self):
        self.open_viewer_panel("full")
    
    def check_server_status(self):
        self._server_verify_attempts = 0
        self.status_label.setText("Status: Checking...")
        QTimer.singleShot(100, self.verify_server_startup)
    
    def save_scenario(self):
        name = self.scenario_name.text().strip()
        if not name:
            QMessageBox.warning(
                self, 
                "Scenario Name Required", 
                "Please enter a scenario name before saving.",
                QMessageBox.Ok
            )
            return
        
        scenario_images_dir = self.get_scenario_images_directory()
        
        saved_image_filenames = []
        if self.current_scenario_images:
            try:
                safe_name = "".join(c for c in name if c.isalnum() or c in (' ', '_')).rstrip()
                committed_paths = []
                for i, image_path in enumerate(self.current_scenario_images):
                    image_filename, dest_path = self._commit_scenario_image(
                        image_path, scenario_images_dir, safe_name, i
                    )
                    saved_image_filenames.append(image_filename)
                    committed_paths.append(dest_path)
                self.current_scenario_images = committed_paths
                self.loaded_scenario_images = committed_paths.copy()
            except Exception as e:
                print(f"Error saving images: {str(e)}")
                QMessageBox.warning(self, "Error", f"Failed to save images: {str(e)}")
                return
        
        self.sync_derived_params()
        
        scenario = {
            "name": name,
            "params": self.current_params.copy(),
            "images": saved_image_filenames,
            "notes": self.notes_field.toPlainText()
        }
        
        existing_index = next((i for i, s in enumerate(self.saved_scenarios) 
                        if s["name"] == name), None)
        if existing_index is not None:
            old_images = self.saved_scenarios[existing_index].get("images", [])
            keep = set(saved_image_filenames)
            for old_image in old_images:
                if old_image in keep:
                    continue
                old_path = os.path.join(scenario_images_dir, old_image)
                if os.path.exists(old_path):
                    try:
                        os.remove(old_path)
                    except OSError:
                        pass
            self.saved_scenarios[existing_index] = scenario
        else:
            self.saved_scenarios.append(scenario)
            self.scenario_combo.addItem(name)
        
        self.save_scenarios_to_file()
        self.scenario_name.clear()
        
        QMessageBox.information(
            self,
            "Scenario Saved",
            f"Scenario '{name}' has been saved successfully!",
            QMessageBox.Ok
        )
    
    def load_scenario(self):
        index = self.scenario_combo.currentIndex()
        self.load_scenario_by_index(index)

    def load_scenario_by_index(self, index):
        if index < 0 or index >= len(self.saved_scenarios):
            return

        try:
            scenario = self.saved_scenarios[index]
            
            params = dict(scenario["params"])
            for old_key, new_key in [
                ("CVP_S", "PAP_S"), ("CVP_D", "PAP_D"), ("CVP_MEAN", "PAP_MEAN"),
                ("PAP", "CVPm"),
            ]:
                if old_key in params and new_key not in params:
                    params[new_key] = params.pop(old_key)
            
            # Clear current_params and update with scenario data
            for key, value in params.items():
                self.current_params[key] = value
            
            self.sync_derived_params()
            
            # Update notes
            self.notes_field.blockSignals(True)
            self.notes_field.setPlainText(scenario.get("notes", ""))
            self.notes_field.blockSignals(False)
            
            # Force UI update for all elements
            self.update_all_ui_elements()
            
            # Clear any pending changes
            self.pending_changes.clear()
            
            # Handle images - track both current and loaded images
            self.current_scenario_images = []
            self.loaded_scenario_images = []
            self.current_image_index = -1
            
            if scenario.get("images"):
                valid_images = []
                scenario_images_dir = self.get_scenario_images_directory()
                for image_filename in scenario["images"]:
                    image_path = os.path.join(scenario_images_dir, image_filename)
                    if os.path.exists(image_path):
                        valid_images.append(image_path)
                
                if valid_images:
                    self.current_scenario_images = valid_images.copy()
                    self.loaded_scenario_images = valid_images.copy()
                    self.current_image_index = 0
                    self.show_current_image()
                    
                    # Send first image to web viewer
                    socketio.emit('image_update', {
                        'image_path': f"/scenario_images/{scenario['images'][0]}"
                    })
                else:
                    socketio.emit('image_update', {'image_path': None})
                    self.clear_imaging_panel_preview()
            else:
                socketio.emit('image_update', {'image_path': None})
                self.clear_imaging_panel_preview()
            
            # IMPORTANT: Send updates to web viewer AFTER UI is updated
            QTimer.singleShot(100, self.send_updates)

            self.active_scenario_name = scenario["name"]
            self._sync_active_scenario_ui()
            
            # Force UI refresh
            QApplication.processEvents()
            
        except Exception as e:
            print(f"Error loading scenario: {str(e)}")
            import traceback
            traceback.print_exc()

    def update_all_ui_elements(self):
        """Update all UI elements from current_params, including 0.0 values"""
        scroll_pos = self._get_swan_ganz_scroll_pos()
        picco_scroll_pos = self._get_picco_scroll_pos()
        ecmo_scroll_pos = self._get_ecmo_scroll_pos()
        self.sync_derived_params()
        for param, value in self.current_params.items():
            if param in ["Gender", "notes", "catheter_profile", "ecg_profile", "advanced_monitor_device"]:
                continue
            text = self._format_param_value(param, value)
            for prefix in ("vitals_", "swan_ganz_", "picco_", "ecmo_", "patient_"):
                input_field = self.findChild(QLineEdit, f"{prefix}{param}")
                if input_field:
                    input_field.blockSignals(True)
                    input_field.setText(text)
                    input_field.blockSignals(False)

            try:
                float_value = float(value) if value != "" else 0.0
                self._sync_slider_to_param(param, float_value)
            except (ValueError, TypeError):
                pass
        
        # Update gender combo
        gender_combo = self.findChild(QComboBox, "gender_combo")
        if gender_combo:
            gender_value = self.current_params.get("Gender", "male")
            gender_combo.setCurrentText(gender_value.capitalize())
        
        # Update patient calculated values
        try:
            weight_str = self.current_params.get("Weight", "0")
            height_str = self.current_params.get("Height", "0")
            gender = self.current_params.get("Gender", "male")
            
            weight = float(weight_str) if weight_str != "" else 0.0
            height = float(height_str) if height_str != "" else 0.0
            
            bsa = self.calculate_bsa(weight, height)
            pbw = self.calculate_pbw(height, gender)
            
            self.current_params["BSA"] = bsa
            self.current_params["PBW"] = pbw
            
            for calc_param in ["BSA", "PBW"]:
                input_field = self.findChild(QLineEdit, f"patient_{calc_param}")
                if input_field:
                    if calc_param == "BSA":
                        input_field.setText(f"{bsa:.2f}")
                    else:
                        input_field.setText(f"{pbw:.1f}")
        except (ValueError, TypeError):
            pass

        if "ecg_profile" not in self.current_params:
            self.current_params["ecg_profile"] = "NORMAL"
        if "advanced_monitor_device" not in self.current_params:
            self.current_params["advanced_monitor_device"] = "swanganz"
        self._sync_catheter_button_checks()
        self._sync_ecg_button_checks()
        self._sync_advanced_monitor_tab_checks()

        self._set_swan_ganz_scroll_pos(scroll_pos)
        self._set_picco_scroll_pos(picco_scroll_pos)
        self._set_ecmo_scroll_pos(ecmo_scroll_pos)

    def load_scenarios(self):
        try:
            scenarios_path = self.get_scenarios_json_path()
            if os.path.isfile(scenarios_path) and os.path.getsize(scenarios_path) > 2:
                with open(scenarios_path, encoding="utf-8") as f:
                    self.saved_scenarios = json.load(f)
                    self.scenario_combo.addItems([s["name"] for s in self.saved_scenarios])
            else:
                self.saved_scenarios = []
        except Exception as e:
            print(f"Error loading scenarios: {str(e)}")
    
    def select_scenario_images(self):
        options = QFileDialog.Options()
        file_paths, _ = QFileDialog.getOpenFileNames(
            self, "Select Scenario Images", "", 
            "Images (*.png *.jpg *.jpeg *.gif *.bmp)", 
            options=options
        )
        
        if file_paths:
            # Add new images to current_scenario_images
            self.current_scenario_images.extend(file_paths)
            
            # Also add them to loaded_scenario_images so they're preserved on overwrite
            self.loaded_scenario_images.extend(file_paths)
            
            if self.current_image_index == -1 and self.current_scenario_images:
                self.current_image_index = 0
            self.show_current_image()
            self.clear_all_button.setEnabled(True)

    def clear_scenario_images(self):
        scenario_images_dir = self.get_scenario_images_directory()
        for path in list(self.current_scenario_images):
            if (
                self._same_scenario_dir(path, scenario_images_dir)
                and os.path.basename(path).startswith("temp_")
                and os.path.isfile(path)
            ):
                try:
                    os.remove(path)
                except OSError:
                    pass
        self.current_scenario_images = []
        self.loaded_scenario_images = []
        self.current_image_index = -1
        self.clear_imaging_panel_preview()
        self.clear_all_button.setEnabled(False)
        
        socketio.emit('image_update', {'image_path': None})

    def show_current_image(self):
        """Show the current image in the imaging panel and send to web viewer"""
        if (self.current_scenario_images and 
            self.current_image_index >= 0 and 
            self.current_image_index < len(self.current_scenario_images)):
            
            image_path = self.current_scenario_images[self.current_image_index]
            self.update_imaging_panel_preview(image_path)
            
            self.prev_button.setEnabled(self.current_image_index > 0)
            self.next_button.setEnabled(self.current_image_index < len(self.current_scenario_images) - 1)
            self.image_counter.setText(f"{self.current_image_index + 1}/{len(self.current_scenario_images)}")
            
            # Send current image to web viewer
            try:
                scenario_images_dir = self.get_scenario_images_directory()
                
                # Check if image is already in the scenario_images directory
                if self._same_scenario_dir(image_path, scenario_images_dir):
                    # Image is already in the data directory, use it directly
                    image_filename = os.path.basename(image_path)
                else:
                    # Copy once for preview; remember this path so Save renames instead of copying again
                    original_filename = os.path.basename(image_path)
                    safe_filename = f"temp_{self.current_image_index}_{original_filename}"
                    dest_path = os.path.join(scenario_images_dir, safe_filename)
                    
                    shutil.copy2(image_path, dest_path)
                    self._replace_image_path_refs(image_path, dest_path)
                    image_filename = safe_filename
                
                # Send the image path to the web viewer
                socketio.emit('image_update', {
                    'image_path': f"/scenario_images/{image_filename}"
                })
                
            except Exception as e:
                print(f"Error sending image to viewer: {str(e)}")
                import traceback
                traceback.print_exc()

    def previous_image(self):
        if self.current_scenario_images and self.current_image_index > 0:
            self.current_image_index -= 1
            self.show_current_image()

    def next_image(self):
        if (self.current_scenario_images and 
            self.current_image_index < len(self.current_scenario_images) - 1):
            self.current_image_index += 1
            self.show_current_image()

    def update_imaging_panel_preview(self, image_path):
        try:
            pixmap = QPixmap(image_path)
            if not pixmap.isNull():
                scaled_pixmap = pixmap.scaled(self.image_preview.width(), 
                                            self.image_preview.height(),
                                            Qt.KeepAspectRatio, 
                                            Qt.SmoothTransformation)
                self.image_preview.setPixmap(scaled_pixmap)
                self.image_preview.setStyleSheet("")
            else:
                self.clear_imaging_panel_preview()
        except Exception as e:
            print(f"Error loading image preview: {str(e)}")
            self.clear_imaging_panel_preview()

    def clear_imaging_panel_preview(self):
        self.image_preview.clear()
        self.image_preview.setText("No image loaded")
        self.image_preview.setStyleSheet("""
            QLabel {
                background-color: #1a1a1a;
                border: 2px dashed #666;
                color: #666;
                font-size: 14px;
            }
        """)
        self.prev_button.setEnabled(False)
        self.next_button.setEnabled(False)
        self.image_counter.setText("0/0")

    def save_scenarios_to_file(self):
        try:
            scenarios_path = self.get_scenarios_json_path()
            if not self.saved_scenarios:
                if os.path.isfile(scenarios_path):
                    os.remove(scenarios_path)
                return
            os.makedirs(os.path.dirname(scenarios_path), exist_ok=True)
            with open(scenarios_path, "w", encoding="utf-8") as f:
                json.dump(self.saved_scenarios, f, indent=2)
        except Exception as e:
            print(f"Error saving scenarios: {str(e)}")

if __name__ == "__main__":
    import signal
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    
    qt_app = QApplication(sys.argv)
    window = Simulator()
    window.show()
    sys.exit(qt_app.exec_())