"""PiCCO calculations — invoked only from the PiCCO Calculate button."""

PICCO_CALCULATED_PARAMS = (
    "SV", "SI", "CI", "SVR", "PVR", "SVRI", "PVRI", "GEF", "CFI",
)


def _as_float(value, fallback=None):
    try:
        if value in ("", None):
            return fallback
        return float(value)
    except (TypeError, ValueError):
        return fallback


def _round_int(value):
    return int(round(value))


def calculate_picco_derived(params):
    """Return PiCCO outputs from current patient state (Calculate button only).

    Formulas (user reference):
      SV  = (CO × 1000) / HR
      SI  = SV / BSA          (displayed as SVI on PiCCO viewer)
      CI  = CO / BSA
      GEF = (4 × SV) / GEDV   where GEDV = GEDI × BSA
      SVR = ((MAP - CVP) / CO) × 80
      PVR = ((mPAP - PAOP) / CO) × 80
      SVRI = SVR × BSA
      PVRI = PVR × BSA
      CFI = CO / GEDV          where GEDV (L) = (GEDI × BSA) / 1000
                               equivalently: (CI × 1000) / GEDI
    """
    hr = _as_float(params.get("HR"))
    co = _as_float(params.get("CO"))
    bsa = _as_float(params.get("BSA"))
    gedi = _as_float(params.get("GEDI"))
    map_val = _as_float(params.get("MAP"))
    cvpm = _as_float(params.get("CVPm"))
    pap_mean = _as_float(params.get("PAP_MEAN"))
    pawp = _as_float(params.get("PAWP"))

    results = {}

    sv = None
    if co is not None and co > 0 and hr and hr > 0:
        sv = _round_int(co * 1000 / hr)
        results["SV"] = sv

    if sv is not None and bsa and bsa > 0:
        results["SI"] = _round_int(sv / bsa)
        results["CI"] = round(co / bsa, 1)

    if sv is not None and gedi and gedi > 0 and bsa and bsa > 0:
        gedv = gedi * bsa
        if gedv > 0:
            results["GEF"] = int(round((4 * sv) / gedv * 100))

    ci = results.get("CI", _as_float(params.get("CI")))
    if co is not None and co > 0 and gedi and gedi > 0 and bsa and bsa > 0:
        gedv_liters = (gedi * bsa) / 1000
        if gedv_liters > 0:
            results["CFI"] = round(co / gedv_liters, 1)
    elif ci is not None and gedi and gedi > 0:
        results["CFI"] = round(ci * 1000 / gedi, 1)

    if map_val is not None and cvpm is not None and co is not None and co > 0:
        results["SVR"] = _round_int((map_val - cvpm) * 80 / co)

    if pap_mean is not None and pawp is not None and co is not None and co > 0:
        results["PVR"] = _round_int((pap_mean - pawp) * 80 / co)

    svr = results.get("SVR", _as_float(params.get("SVR")))
    pvr = results.get("PVR", _as_float(params.get("PVR")))

    if svr is not None and bsa and bsa > 0:
        results["SVRI"] = _round_int(svr * bsa)
    if pvr is not None and bsa and bsa > 0:
        results["PVRI"] = _round_int(pvr * bsa)

    return results
