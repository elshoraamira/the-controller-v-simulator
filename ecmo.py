"""ECMO parameters — constants for controller/viewer; future calculations."""

ECMO_READ_ONLY_PARAMS = frozenset({"ECMO_DP"})

ECMO_PARAMS = (
    "ECMO_FLOW",
    "ECMO_RPM",
    "ECMO_P_VEN",
    "ECMO_P_ART",
    "ECMO_DP",
    "ECMO_P_INT",
    "ECMO_SVO2",
    "ECMO_HB",
    "ECMO_HCT",
    "ECMO_T_PRE",
    "ECMO_T_POST",
    "ECMO_SWEEP",
    "ECMO_FIO2",
)

ECMO_PARAM_UNITS = (
    ("ECMO_FLOW", "L/min"),
    ("ECMO_RPM", "rpm"),
    ("ECMO_P_VEN", "mmHg"),
    ("ECMO_P_ART", "mmHg"),
    ("ECMO_DP", "mmHg"),
    ("ECMO_P_INT", "mmHg"),
    ("ECMO_SVO2", "%"),
    ("ECMO_HB", "g/dL"),
    ("ECMO_HCT", "%"),
    ("ECMO_T_PRE", "°C"),
    ("ECMO_T_POST", "°C"),
    ("ECMO_SWEEP", "L/min"),
    ("ECMO_FIO2", "%"),
)

ECMO_CONTROL_LABELS = {
    "ECMO_FLOW": "Flow",
    "ECMO_RPM": "RPM",
    "ECMO_P_VEN": "P_ven",
    "ECMO_P_ART": "P_art",
    "ECMO_DP": "DP",
    "ECMO_P_INT": "P_int",
    "ECMO_HB": "Hb",
    "ECMO_SVO2": "SvO2",
    "ECMO_HCT": "Hct",
    "ECMO_T_PRE": "T_ven",
    "ECMO_T_POST": "T_art",
    "ECMO_FIO2": "FiO2",
    "ECMO_SWEEP": "Sweep",
}

ECMO_DEFAULTS = {
    "ECMO_FLOW": 4.0,
    "ECMO_RPM": 3000,
    "ECMO_P_VEN": -60,
    "ECMO_P_ART": 180,
    "ECMO_DP": 40,
    "ECMO_P_INT": 220,
    "ECMO_HB": 12.0,
    "ECMO_SVO2": 75.0,
    "ECMO_HCT": 37.2,
    "ECMO_T_PRE": 36.5,
    "ECMO_T_POST": 37.0,
    "ECMO_SWEEP": 2.0,
    "ECMO_FIO2": 60,
}

ECMO_PARAM_RANGES = {
    "ECMO_FLOW": (0, 8),
    "ECMO_RPM": (0, 5000),
    "ECMO_P_VEN": (-200, 0),
    "ECMO_P_ART": (0, 400),
    "ECMO_DP": (0, 300),
    "ECMO_P_INT": (0, 400),
    "ECMO_HB": (0, 20),
    "ECMO_SVO2": (0, 100),
    "ECMO_HCT": (0, 60),
    "ECMO_T_PRE": (30, 42),
    "ECMO_T_POST": (30, 42),
    "ECMO_FIO2": (21, 100),
    "ECMO_SWEEP": (0, 8),
}

ECMO_SLIDER_SCALE = {
    "ECMO_FLOW": 100,
    "ECMO_SWEEP": 10,
    "ECMO_HB": 10,
    "ECMO_SVO2": 10,
    "ECMO_HCT": 10,
    "ECMO_T_PRE": 10,
    "ECMO_T_POST": 10,
}

ECMO_DECIMAL_PARAMS = {
    "ECMO_FLOW": 2,
    "ECMO_SWEEP": 1,
    "ECMO_HB": 1,
    "ECMO_SVO2": 1,
    "ECMO_HCT": 1,
    "ECMO_T_PRE": 1,
    "ECMO_T_POST": 1,
}

ECMO_STEP_PARAMS = {
    "ECMO_RPM": 5,
}

ECMO_TWO_DECIMAL_PARAMS = frozenset({"ECMO_FLOW"})

ECMO_FLOAT_PARAMS = frozenset(ECMO_DECIMAL_PARAMS)

ECMO_FIELD_COLORS = {
    "ECMO_FLOW": "#1a3a6e",
    "ECMO_RPM": "#1a3a6e",
    "ECMO_P_VEN": "#1a3a6e",
    "ECMO_P_ART": "#FF3333",
    "ECMO_DP": "#1a3a6e",
    "ECMO_P_INT": "#1a3a6e",
    "ECMO_HB": "#FF3333",
    "ECMO_SVO2": "#1a3a6e",
    "ECMO_HCT": "#1a3a6e",
    "ECMO_T_PRE": "#3a8de0",
    "ECMO_T_POST": "#FF3333",
    "ECMO_FIO2": "#1a3a6e",
    "ECMO_SWEEP": "#1a3a6e",
}

# Lighter colors for PyQt controller (black background).
ECMO_CONTROLLER_COLORS = {
    "ECMO_FLOW": "#7eb8ff",
    "ECMO_RPM": "#7eb8ff",
    "ECMO_P_VEN": "#a0c0e0",
    "ECMO_P_ART": "#ff8a80",
    "ECMO_DP": "#aaaaaa",
    "ECMO_P_INT": "#a0c0e0",
    "ECMO_SVO2": "#a0c0e0",
    "ECMO_HB": "#ff8a80",
    "ECMO_HCT": "#a0c0e0",
    "ECMO_T_PRE": "#64B5F6",
    "ECMO_T_POST": "#ff8a80",
    "ECMO_FIO2": "#a0c0e0",
    "ECMO_SWEEP": "#7eb8ff",
}


def _as_float(value, fallback=None):
    try:
        if value in ("", None):
            return fallback
        return float(value)
    except (TypeError, ValueError):
        return fallback


def calculate_ecmo_dp(params):
    """ΔP = P_int − P_art (read-only; P_int is constrained ≥ P_art in the controller)."""
    p_int = _as_float(params.get("ECMO_P_INT"))
    p_art = _as_float(params.get("ECMO_P_ART"))
    if p_int is None or p_art is None:
        return None
    return int(round(p_int - p_art))


def calculate_ecmo_hct(params):
    """Hct (%) = Hb (g/dL) × 3.1."""
    hb = _as_float(params.get("ECMO_HB"))
    if hb is None:
        return None
    return round(hb * 3.1, 1)
