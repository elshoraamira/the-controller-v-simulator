"""Swan-Ganz calculations. Vitals MAP/PAPm/BSA are not handled here."""

SWAN_GANZ_CALCULATED_PARAMS = (
    "CI", "SV", "SI",
    "SVR", "PVR", "SVRI", "PVRI",
    "LCW", "RCW", "LVSW", "RVSW",
    "LCWI", "RCWI", "LVSWI", "RVSWI",
)

_ONE_DECIMAL = {"CI"}
_TWO_DECIMAL = {
    "LCW", "LCWI", "LVSW", "LVSWI", "RCW", "RCWI", "RVSW", "RVSWI",
}


def _as_float(value, fallback=None):
    try:
        if value in ("", None):
            return fallback
        return float(value)
    except (TypeError, ValueError):
        return fallback


def _round_param(name, value):
    if name in _ONE_DECIMAL:
        return round(value, 1)
    if name in _TWO_DECIMAL:
        return round(value, 2)
    return int(round(value))


def calculate_swan_ganz(params):
    """Return computed Swan-Ganz outputs. Skip a key if a required divisor is 0.

    Uses current MAP, PAP_MEAN, HR, CO, BSA, CVPm, PAWP from `params`.
    Does not modify vitals or CO.
    """
    hr = _as_float(params.get("HR"))
    co = _as_float(params.get("CO"))
    bsa = _as_float(params.get("BSA"))
    mean_art = _as_float(params.get("MAP"))
    pap_mean = _as_float(params.get("PAP_MEAN"))
    cvpm = _as_float(params.get("CVPm"))
    pawp = _as_float(params.get("PAWP"))
    existing_sv = _as_float(params.get("SV"), 0.0)

    results = {}

    if co is not None and co > 0 and bsa and bsa > 0:
        results["CI"] = _round_param("CI", co / bsa)

    if co is not None and co > 0 and hr and hr > 0:
        results["SV"] = _round_param("SV", co * 1000 / hr)

    sv = results.get("SV", existing_sv)

    if bsa and bsa > 0 and sv is not None:
        results["SI"] = _round_param("SI", sv / bsa)

    if (
        mean_art is not None
        and cvpm is not None
        and co is not None
        and co > 0
    ):
        results["SVR"] = _round_param("SVR", (mean_art - cvpm) * 80 / co)

    if (
        pap_mean is not None
        and pawp is not None
        and co is not None
        and co > 0
    ):
        results["PVR"] = _round_param("PVR", (pap_mean - pawp) * 80 / co)

    svr = results.get("SVR", _as_float(params.get("SVR")))
    pvr = results.get("PVR", _as_float(params.get("PVR")))

    if svr is not None and bsa and bsa > 0:
        results["SVRI"] = _round_param("SVRI", svr * bsa)
    if pvr is not None and bsa and bsa > 0:
        results["PVRI"] = _round_param("PVRI", pvr * bsa)

    if mean_art is not None and co is not None and co > 0:
        results["LCW"] = _round_param("LCW", mean_art * co * 0.0144)
    if pap_mean is not None and co is not None and co > 0:
        results["RCW"] = _round_param("RCW", pap_mean * co * 0.0144)
    if mean_art is not None and pawp is not None and sv is not None:
        results["LVSW"] = _round_param("LVSW", (mean_art - pawp) * sv * 0.0136)
    if pap_mean is not None and cvpm is not None and sv is not None:
        results["RVSW"] = _round_param("RVSW", (pap_mean - cvpm) * sv * 0.0136)

    lcw = results.get("LCW", _as_float(params.get("LCW")))
    rcw = results.get("RCW", _as_float(params.get("RCW")))
    lvsw = results.get("LVSW", _as_float(params.get("LVSW")))
    rvsw = results.get("RVSW", _as_float(params.get("RVSW")))

    if bsa and bsa > 0:
        if lcw is not None:
            results["LCWI"] = _round_param("LCWI", lcw / bsa)
        if rcw is not None:
            results["RCWI"] = _round_param("RCWI", rcw / bsa)
        if lvsw is not None:
            results["LVSWI"] = _round_param("LVSWI", lvsw / bsa)
        if rvsw is not None:
            results["RVSWI"] = _round_param("RVSWI", rvsw / bsa)

    return results
