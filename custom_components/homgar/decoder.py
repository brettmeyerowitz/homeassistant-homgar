"""
decoder.py — Product-model-driven HomGar/RainPoint payload decoder.

Ported from docs/java-decoders/decode_pm.py.
Loads device definitions from data/product_models.json (shipped with the
integration) and decodes any statusParam payload without per-model code.

Public API:
    decode_payload(model, status_param) -> dict
    get_model_info(model) -> dict | None
"""
from __future__ import annotations

import json
import logging
import struct
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

_LOGGER = logging.getLogger(__name__)

_DATA_DIR = Path(__file__).parent / "data"
_MODELS_FILE = _DATA_DIR / "product_models.json"


# ---------------------------------------------------------------------------
# Model registry — loaded eagerly at import time (import runs in executor,
# never inside the HA event loop, so synchronous open() is safe here).
# ---------------------------------------------------------------------------

def _build_model_registry() -> dict[str, dict]:
    try:
        with open(_MODELS_FILE) as f:
            data = json.load(f)
    except Exception as exc:
        _LOGGER.error("Failed to load product_models.json: %s", exc)
        return {}
    result: dict[str, dict] = {}
    for m in data["data"]["models"]:
        key = m["model"]
        current = result.get(key)
        if current is None or _describes_device_better(m, current):
            result[key] = m
    # Display names come second so one can never take the name of a real model:
    # BZ501FRF_V2 is displayed as BZ501FRF and is listed before it.
    for m in data["data"]["models"]:
        dm = m.get("displayModel", "")
        if dm and dm not in result:
            result[dm] = result[m["model"]]
    _LOGGER.debug("Loaded %d models from product_models.json", len(result))
    return result


def _describes_device_better(candidate: dict, current: dict) -> bool:
    """Whether ``candidate`` is the more useful of two rows for the same model.

    The vendor lists some models twice: once as a category 1 "main device" row
    with portNumber 0 and a few dp definitions, and once as a category 6 row
    carrying the real port count and the full dp set. Taking whichever came
    last (issue #108) meant seven multi-zone controllers — up to twelve zones —
    resolved to the empty row and produced no valve entities at all.

    Ports first, dp count as the tie-break: a row that knows how many zones a
    device has is describing the device, not just naming it.
    """
    def rank(m: dict) -> tuple[int, int]:
        return (m.get("portNumber") or 0, len(m.get("dp") or []))

    return rank(candidate) > rank(current)


_MODELS: dict[str, dict] = _build_model_registry()


def _load_models() -> dict[str, dict]:
    """Return the eagerly-loaded model registry."""
    return _MODELS


def get_model_info(model: str) -> dict | None:
    """Return the product_models.json dict for a model, or None if not found."""
    models = _load_models()
    for k, v in models.items():
        if k.upper() == model.upper():
            return v
    return None


def get_valve_ports(model: str) -> list[int]:
    """
    Return a list of port numbers that have CTL_WATER or CTL_BT_WATER entries.
    Empty list means the model is not a valve/controllable device.
    Used by valve.py to determine how many ValveEntity objects to create.

    Two layouts are handled:
      - Per-port: CTL_WATER dp entries each have dpPort > 0 (e.g. HTV113FRF).
        Returns the explicit dpPort values.
      - Bitmask hub: single CTL_WATER with dpPort=0 and portNumber > 1
        (e.g. HIC801W). Returns [1, 2, ..., portNumber].
    """
    info = get_model_info(model)
    if not info:
        return []
    per_port = [
        dp["dpPort"] for dp in info.get("dp", [])
        if dp.get("identity") in ("CTL_WATER", "CTL_BT_WATER")
        and dp.get("dpPort", 0) > 0
    ]
    if per_port:
        return per_port
    has_global_ctl = any(
        dp.get("identity") in ("CTL_WATER", "CTL_BT_WATER")
        and dp.get("dpPort", 0) == 0
        for dp in info.get("dp", [])
    )
    port_number = info.get("portNumber", 0) or 0
    if has_global_ctl and port_number > 1:
        return list(range(1, port_number + 1))
    return []


def uses_minute_duration(model: str) -> bool:
    """Return True when the controller expects a run length in minutes.

    Multi-zone WiFi controllers expose a single global CTL_WATER at dpPort 0
    and rely on portNumber for their zone count, where per-port timers carry
    one CTL_WATER per dpPort. That structural split is exactly the set of
    devices that read a run length as minutes rather than seconds: an HIC801W
    sent 600 ran for ten hours, and sent 60 ran for one hour, both confirmed
    against the hardware rather than against the app display.

    The catalogue publishes structure but never units - CTL_WATER is byte
    identical across both groups - so this is derived from device shape rather
    than a hand-maintained model list, and per-port timers cannot be caught by
    it.
    """
    info = get_model_info(model)
    if not info or not get_valve_ports(model):
        return False
    dps = info.get("dp", [])
    if any(
        dp.get("identity") in ("CTL_WATER", "CTL_BT_WATER")
        and dp.get("dpPort", 0) > 0
        for dp in dps
    ):
        return False
    has_global_ctl = any(
        dp.get("identity") in ("CTL_WATER", "CTL_BT_WATER")
        and dp.get("dpPort", 0) == 0
        for dp in dps
    )
    return has_global_ctl and (info.get("portNumber", 0) or 0) > 1


DP_VALVE_CONTROL_MODELS: frozenset[str] = frozenset({
    # These models expose CTL_WATER rather than CTL_BT_WATER in product
    # metadata, but the legacy controlWorkMode endpoint rejects them.
    "HTV157B",
    "HTP159W",
})


def uses_ble_valve_control(model: str) -> bool:
    """Return True when the model should use the DP valve control endpoint."""
    if model.upper() in DP_VALVE_CONTROL_MODELS:
        return True
    info = get_model_info(model)
    if not info:
        return False
    return any(
        dp.get("identity") == "CTL_BT_WATER"
        for dp in info.get("dp", [])
    )


def get_switch_ports(model: str) -> list[int]:
    """
    Return a list of port numbers that have CTL_SOCK entries.
    Empty list means the model is not a switch-controllable device.

    Two layouts are handled:
      - Per-port: CTL_SOCK dp entries each have dpPort > 0.
      - Hub-as-device: CTL_SOCK with dpPort=0 and portNumber > 0.
    """
    info = get_model_info(model)
    if not info:
        return []
    per_port = [
        dp["dpPort"] for dp in info.get("dp", [])
        if dp.get("identity") == "CTL_SOCK"
        and dp.get("dpPort", 0) > 0
    ]
    if per_port:
        return per_port
    has_global_ctl = any(
        dp.get("identity") == "CTL_SOCK"
        and dp.get("dpPort", 0) == 0
        for dp in info.get("dp", [])
    )
    port_number = info.get("portNumber", 0) or 0
    if has_global_ctl and port_number > 0:
        return list(range(1, port_number + 1))
    return []


def _build_dp_index(model_dict: dict) -> dict[int, dict]:
    return {dp["dpId"]: dp for dp in model_dict.get("dp", [])}


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_DP_CODE: dict[int, str] = {
    0: "CHG", 1: "RAIN", 2: "ALARM", 3: "CHECK", 4: "OTHER",
    8: "RM_TIME", 9: "TEM", 10: "RH", 11: "PH", 12: "ATMOS",
    13: "TOTAL_RAIN", 14: "V_FLOW", 15: "LAST_USAGE", 16: "CURRENT",
    17: "POWER", 18: "ENERGY", 19: "DURATION", 20: "WATER_TOTAL",
    21: "EVENT_TIME", 22: "TREND", 23: "SENSOR_F", 24: "V_WIND",
    25: "ILLUMINANCE", 26: "TOTAL_TODAY", 27: "CO2", 28: "PM25",
    29: "VOLTAGE", 30: "WK_STATE", 31: "BAT", 32: "RSSI",
    33: "MAX_TEM", 34: "MAX_RH", 35: "MAX_STATE_MOS", 36: "MAX_WIND",
    37: "WATER_ZONES", 38: "TS_DET", 39: "STA_VALVE", 40: "STA_JOB",
    41: "STA_CALL", 42: "STA_WATER_PS", 43: "HOUR_RAIN", 44: "DAY_RAIN",
    45: "WEEK_RAIN", 46: "STA_CUR_FLOW", 47: "MAX_CO2", 48: "MAX_PM25",
    49: "STA_LAST_DURATION", 50: "STA_OTHER_TOTAL", 51: "STA_RSSI2",
    52: "EVENT_TIME2",
}

_WORK_MODES: dict[int, str] = {
    0: "idle", 1: "irrigation", 2: "mist", 3: "cycle", 7: "soak",
}

# RF soil-probe sensors that encode volumetric water content in STA_RH.
# All other models with STA_RH are genuine air-humidity sensors.
SOIL_MOISTURE_MODELS: frozenset[str] = frozenset({
    "HCS003FRF",
    "HCS005FRF",
    "HCS021FRF",
    "HCS024FRF",
    "HCS024FRF-V1",
    "HCS026FRF",
    "HCS044FRF",
    "HCS666FRF",
    "HCS666FRF-X",
    "HCS666RFR-P",
    "HCS999FRF",
    "HCS999FRF-P",
})

RAIN_STATE_MODELS: frozenset[str] = frozenset({
    "HCS044FRF",
})


# ---------------------------------------------------------------------------
# TLV parser
# ---------------------------------------------------------------------------

def _parse_prefix(status_param: str) -> tuple[str, bool]:
    if "#" in status_param:
        z8 = status_param[1:2] == "1"
        status_param = status_param[3:]
    else:
        z8 = False
    comma = status_param.find(",")
    if comma != -1:
        status_param = status_param[:comma]
    return status_param.upper(), z8


def _hex_to_bytes(hex_str: str) -> list[int]:
    n = len(hex_str) // 2
    return [int(hex_str[i * 2: i * 2 + 2], 16) & 0xFF for i in range(n)]


def _parse_tlv(data: list[int], z8: bool) -> list[dict]:
    entries = []
    i = 0
    n = len(data)
    while i < n:
        e: dict = {"dp_id": 0, "type_code": -1, "name": "UNKNOWN",
                   "type_len": 0, "type_value": []}
        if z8:
            e["dp_id"] = data[i]; i += 1
        if i >= n:
            break
        h = data[i]
        if (h >> 7) & 1 == 0:
            e["type_code"] = (h >> 4) & 7
            e["type_len"] = 1
            e["type_value"] = [h]
            i += 1
        else:
            i13 = (h >> 2) & 31
            b10 = h & 3
            e["type_len"] = b10 + 1
            copy = b10 + 2
            if i13 <= 30:
                e["type_code"] = i13 + 8
                e["type_value"] = data[i: i + copy]
                i += copy
            else:
                i += 1
                if i >= n:
                    break
                e["type_code"] = (data[i] & 0xFF) + 39
                e["type_value"] = data[i: i + copy]
                i += copy
        e["name"] = _DP_CODE.get(e["type_code"], f"UNKNOWN_{e['type_code']}")
        entries.append(e)
    if z8:
        entries = [e for e in entries if e["dp_id"] != 0]
    return entries


def _is_legacy(status_param: str) -> bool:
    sp = status_param.strip()
    if len(sp) >= 3 and sp[0].isdigit() and sp[1].isdigit() and sp[2] == "#":
        return False
    return True


# ---------------------------------------------------------------------------
# Legacy payload parser
# ---------------------------------------------------------------------------

def _parse_legacy(status_param: str) -> dict:
    sp = status_param.strip()
    parts = sp.split(";", 1)
    p1 = parts[0].split(",") if parts else []
    p2_raw = parts[1] if len(parts) > 1 else ""
    p2 = p2_raw.split(",") if p2_raw else []

    def p1i(idx):
        try:
            return int(p1[idx])
        except (IndexError, ValueError):
            return None

    def p2i(idx):
        try:
            v = p2[idx]
            if "(" in v:
                v = v[:v.index("(")]
            return int(v)
        except (IndexError, ValueError):
            return None

    def named(key):
        prefix = key + "="
        for tok in p2:
            if tok.strip().startswith(prefix):
                return tok.strip()[len(prefix):]
        return None

    def parse_named_value(key):
        raw = named(key)
        if raw is None:
            return None, []
        if "(" in raw and ")" in raw:
            base = raw[:raw.index("(")]
            inner = raw[raw.index("(") + 1:raw.index(")")].split("/")
        else:
            base, inner = raw, []
        return base, inner

    out: dict = {}
    # The header's second and third slots swap meaning by device class, so
    # they are kept positional here and interpreted by the caller.
    out["_p1_online"] = p1i(0)
    out["_p1_f1"] = p1i(1)
    out["_p1_f2"] = p1i(2)
    out["_p1_charge"] = p1i(3)

    t_base, t_inner = parse_named_value("T")
    if t_base is not None:
        try:
            out["_leg_temp_raw"] = int(t_base)
            out["_leg_temp_max_raw"] = int(t_inner[0]) if len(t_inner) > 0 else None
            out["_leg_temp_min_raw"] = int(t_inner[1]) if len(t_inner) > 1 else None
            out["_leg_temp_trend"] = int(t_inner[2]) if len(t_inner) > 2 else None
        except (ValueError, TypeError):
            pass

    h_base, h_inner = parse_named_value("H")
    if h_base is not None:
        try:
            out["_leg_rh"] = int(h_base)
            out["_leg_rh_max"] = int(h_inner[0]) if len(h_inner) > 0 else None
            out["_leg_rh_min"] = int(h_inner[1]) if len(h_inner) > 1 else None
        except (ValueError, TypeError):
            pass

    p_base, p_inner = parse_named_value("P")
    if p_base is not None:
        try:
            out["_leg_pressure_raw"] = int(p_base)
            out["_leg_pressure_trend"] = int(p_inner[0]) if len(p_inner) > 0 else None
            out["_leg_pressure_min_raw"] = int(p_inner[1]) if len(p_inner) > 1 else None
            out["_leg_pressure_max_raw"] = int(p_inner[2]) if len(p_inner) > 2 else None
        except (ValueError, TypeError):
            pass

    c_raw = named("C")
    if c_raw and len(c_raw) >= 8:
        try:
            hi = int(c_raw[0:4], 16)
            co2_val = ((hi << 8) | (hi >> 8)) & 0xFFFF
            out["_leg_co2"] = None if co2_val == 0xFFFF else co2_val
            hi2 = int(c_raw[4:8], 16)
            co2_warn = ((hi2 << 8) | (hi2 >> 8)) & 0xFFFF
            out["_leg_co2_warning"] = None if co2_warn == 0xFFFF else co2_warn
        except (ValueError, TypeError):
            pass

    r_base, r_inner = parse_named_value("R")
    if r_base is not None:
        try:
            out["_leg_rain_total_raw"] = int(r_base)
            out["_leg_rain_1h_raw"] = int(r_inner[0]) if len(r_inner) > 0 else None
            out["_leg_rain_24h_raw"] = int(r_inner[1]) if len(r_inner) > 1 else None
            out["_leg_rain_7d_raw"] = int(r_inner[2]) if len(r_inner) > 2 else None
        except (ValueError, TypeError):
            pass

    v_base, v_inner = parse_named_value("V")
    if v_base is not None:
        try:
            out["_leg_wind_raw"] = int(v_base)
            out["_leg_wind_trend"] = int(v_inner[0]) if len(v_inner) > 0 else None
            out["_leg_wind_min_raw"] = int(v_inner[1]) if len(v_inner) > 1 else None
            out["_leg_wind_max_raw"] = int(v_inner[2]) if len(v_inner) > 2 else None
        except (ValueError, TypeError):
            pass

    g_base, _g_inner = parse_named_value("G")
    if g_base is not None:
        try:
            out["_leg_illuminance_raw10"] = int(g_base)
        except (ValueError, TypeError):
            pass

    # Positional temp/humidity fallback (HCS014ARF, HWS019WRF-V2 etc.)
    # These use p2[0]=temp_raw, p2[1]=rh when no named T=/H= keys are present.
    if "_leg_temp_raw" not in out and p2i(0) is not None:
        out["_leg_temp_raw"] = p2i(0)
        try:
            t_tok = p2[0]
            if "(" in t_tok and ")" in t_tok:
                inner = t_tok[t_tok.index("(") + 1:t_tok.index(")")].split("/")
                out["_leg_temp_max_raw"] = int(inner[0]) if len(inner) > 0 else None
                out["_leg_temp_min_raw"] = int(inner[1]) if len(inner) > 1 else None
        except (IndexError, ValueError):
            pass
    if "_leg_rh" not in out and p2i(1) is not None:
        out["_leg_rh"] = p2i(1)
        try:
            h_tok = p2[1]
            if "(" in h_tok and ")" in h_tok:
                inner = h_tok[h_tok.index("(") + 1:h_tok.index(")")].split("/")
                out["_leg_rh_max"] = int(inner[0]) if len(inner) > 0 else None
                out["_leg_rh_min"] = int(inner[1]) if len(inner) > 1 else None
        except (IndexError, ValueError):
            pass

    def _not_sentinel(value, sentinel=0xFFFFFFFF):
        return None if value == sentinel else value

    out["_leg_last_water_cons_raw"] = p2i(1)
    out["_leg_cur_water_raw"] = p2i(2)
    out["_leg_cur_duration"] = p2i(3)
    out["_leg_last_usage_raw"] = p2i(4)
    out["_leg_last_duration"] = p2i(5)
    # A running-total slot reads all-ones when the meter has no figure to
    # report. Letting that through writes 429,496,729.5 L into long-term
    # statistics, which cannot be un-recorded.
    out["_leg_today_water_raw"] = _not_sentinel(p2i(6))
    out["_leg_total_water_raw"] = _not_sentinel(p2i(7))
    out["_leg_reset_water_raw"] = _not_sentinel(p2i(8))

    out["_leg_port_sections"] = [s.strip() for s in p2_raw.split("|")]
    return out


def _leg_temp_display(raw, temp_unit):
    if raw is None:
        return None
    if raw == 32767:
        return "HH"
    if raw == -32768:
        return "LL"
    if raw in (32766, 50000):
        return None
    return _temp_from_raw(raw, temp_unit)


_WORK_MODE_TO_VALVE_STATE = {
    0: "idle",
    1: "irrigation",
    2: "mist",
    3: "cycle",
    7: "soak",
}


def _derive_cycle_type(
    valve_state: str | None, has_schedule_end: bool, keep_schedule_context: bool = False
) -> str | None:
    if valve_state == "mist":
        return "Misting Irrigation"
    if valve_state in ("cycle", "soak"):
        return "Cycle&Soak"
    if valve_state == "idle" and has_schedule_end and keep_schedule_context:
        return "Cycle&Soak"
    if valve_state == "irrigation":
        return "Normal Irrigation"
    return None


def _decode_legacy_valve_section(section: str, unit: str) -> dict:
    """Decode one port section of a legacy valve/controller payload.

    Single-port timers bridged through a weather gateway and multi-zone timers
    use the same six-field layout; a multi-zone payload simply carries one such
    section per port, separated by ``|``.

      [0] state byte     lower nibble = work mode (0 idle, 1 irrigation,
                         2 mist, 3 cycle, 7 soak); upper nibble = what started
                         the session, which we decode but do not publish
      [1] water volume   tenths of a litre, current session while open and the
                         last session once closed
      [2] reserved       zero in every payload we have
      [3] end time       Unix epoch at which the session is due to finish
      [4] duration       programmed run time in seconds
      [5] reserved       zero in every payload we have

    The state byte was previously read as a flow rate on single-port valves.
    It is not one: every open valve in the corpus reports the same ``33``
    regardless of model or session length, because ``33`` is ``0x21`` - work
    mode 1 with an upper nibble of 2. Field [3] is likewise the moment the
    session ends, not the moment it began.
    """
    result: dict = {}
    fields = section.split(",")

    def fi(idx):
        try:
            v = fields[idx].strip()
            if "(" in v:
                v = v[:v.index("(")]
            return int(v)
        except (IndexError, ValueError):
            return None

    state_raw = fi(0)
    watering = False
    if state_raw is not None:
        wk = state_raw & 0x0F
        watering = wk != 0
        result["valve_state"] = _WORK_MODE_TO_VALVE_STATE.get(wk, str(wk))
        result["is_watering"] = watering

    volume = fi(1)
    if volume is not None:
        result["last_water_volume"] = _vol(volume, unit)

    duration = fi(4)
    if watering and duration:
        result["current_session_duration"] = duration

    end_time = fi(3)
    if end_time is not None and end_time > 1_000_000_000:
        result["event_time_raw"] = end_time
        end_iso = datetime.fromtimestamp(end_time, tz=timezone.utc).isoformat()
        if watering:
            result["event_time"] = end_iso
            result["irrigation_end_time"] = end_iso

    cycle_type = _derive_cycle_type(result.get("valve_state"), False)
    if cycle_type is not None:
        result["cycle_type"] = cycle_type

    return result


def _decode_legacy_fields(leg: dict, unit: str, temp_unit: str,
                          port_number: int = 1, model_str: str = "",
                          p_code: int | None = None) -> dict:
    result: dict = {}
    is_valve_model = bool(model_str and get_valve_ports(model_str))
    is_display_hub_v2 = model_str == "HWS019WRF-V2"
    port_sections = leg.get("_leg_port_sections", [])
    has_multi_port_sections = port_number > 1 and len(port_sections) >= port_number
    # A single-port valve reporting a legacy payload (bridged via a weather
    # gateway) must use valve semantics, not the weather/positional parser.
    is_single_zone_valve = is_valve_model and port_number == 1
    suppress_weather = (is_valve_model and has_multi_port_sections) or is_single_zone_valve
    # A flow meter packs eight water fields where a sensor would put its
    # temperature and humidity, so the ambient readings must not be taken from
    # it - the meter's flow slot was surfacing as a humidity of 0%.
    first_section = port_sections[0] if port_sections else ""
    is_meter_section = len(first_section.split(",")) >= 8
    suppress_ambient = suppress_weather or is_meter_section

    if not suppress_ambient and "_leg_temp_raw" in leg:
        v = _leg_temp_display(leg["_leg_temp_raw"], temp_unit)
        if v is not None:
            result["temperature"] = v

    if not suppress_ambient and leg.get("_leg_rh") is not None:
        # 255 is the "no reading" marker, not 255% humidity.
        if leg["_leg_rh"] != 255:
            result["humidity"] = leg["_leg_rh"]

    if not suppress_ambient and leg.get("_leg_pressure_raw") is not None:
        # 32767/32768 are placeholders the app renders as dashes; 65535 means
        # no reading at all.
        if leg["_leg_pressure_raw"] not in (32767, 32768, 65535):
            result["air_pressure"] = round(leg["_leg_pressure_raw"] / 10.0, 1)

    if "_leg_co2" in leg and leg["_leg_co2"] is not None:
        result["carbon_dioxide"] = leg["_leg_co2"]

    if "_leg_rain_total_raw" in leg:
        def _mm(v):
            return None if v is None else round(v / 10.0, 1)
        result["precipitation_total"] = _mm(leg["_leg_rain_total_raw"])
        r1h = _mm(leg.get("_leg_rain_1h_raw"))
        r24h = _mm(leg.get("_leg_rain_24h_raw"))
        r7d = _mm(leg.get("_leg_rain_7d_raw"))
        if r1h is not None:
            result["precipitation_1h"] = r1h
        if r24h is not None:
            result["precipitation_24h"] = r24h
        if r7d is not None:
            result["precipitation_7d"] = r7d

    if "_leg_wind_raw" in leg and leg["_leg_wind_raw"] is not None:
        result["wind_speed"] = round(leg["_leg_wind_raw"] / 10.0, 1)

    if leg.get("_leg_illuminance_raw10") is not None:
        # All-ones in a 24-bit slot means the sensor reported nothing.
        if leg["_leg_illuminance_raw10"] != 16777215:
            result["illuminance"] = round(leg["_leg_illuminance_raw10"] / 10.0, 1)

    if not suppress_weather:
        if leg.get("_leg_cur_water_raw") is not None:
            result["current_water_volume"] = _vol(leg["_leg_cur_water_raw"], unit)
        if leg.get("_leg_last_usage_raw") is not None:
            result["last_water_volume"] = _vol(leg["_leg_last_usage_raw"], unit)
        if leg.get("_leg_today_water_raw") is not None:
            result["today_water_volume"] = _vol(leg["_leg_today_water_raw"], unit)
        if leg.get("_leg_total_water_raw") is not None:
            result["total_water_volume"] = _vol(leg["_leg_total_water_raw"], unit)
        if leg.get("_leg_cur_duration") is not None:
            result["current_session_duration"] = leg["_leg_cur_duration"]
        if leg.get("_leg_last_duration") is not None:
            result["last_water_duration"] = leg["_leg_last_duration"]

    # Header slot order depends on device class: a hub reports its battery in
    # the second slot and its radio in the third, while the sub-devices that
    # report through it do the reverse.
    if p_code in _LEGACY_HUB_HEADER_PCODES:
        bat_code, rssi_raw = leg.get("_p1_f1"), leg.get("_p1_f2")
    else:
        rssi_raw, bat_code = leg.get("_p1_f1"), leg.get("_p1_f2")

    if not is_display_hub_v2:
        signal = _valid_rssi(rssi_raw)
        if signal is not None:
            result["signal_strength"] = signal
        if bat_code in _LEGACY_BATTERY_STATUS_TO_PCT:
            result["battery_level"] = _LEGACY_BATTERY_STATUS_TO_PCT[bat_code]
            result["battery_status_code"] = bat_code
            result["battery_status"] = "low" if bat_code >= 2 else "normal"

    if port_number > 1 and len(port_sections) >= port_number:
        for p in range(1, port_number + 1):
            section = port_sections[p - 1]
            if section:
                result[f"port_{p}"] = _decode_legacy_valve_section(section, unit)

    if is_single_zone_valve and port_sections:
        result.update(_decode_legacy_valve_section(port_sections[0], unit))

    return result


# ---------------------------------------------------------------------------
# Unit and math helpers
# ---------------------------------------------------------------------------

def _vol(raw: int, unit: str) -> float:
    if unit == "L":
        return round(raw / 10.0, 2)
    v = (raw / 10.0) * 0.2642
    return float(Decimal(str(v)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def _temp_from_raw(raw: float, temp_unit: str) -> float:
    f_val = raw / 10.0
    if temp_unit == "F":
        return round(f_val, 1)
    return round((f_val - 32.0) * 5.0 / 9.0, 1)


# ---------------------------------------------------------------------------
# TLV field extractors
# ---------------------------------------------------------------------------

def _le_int(tlv: dict) -> int:
    tlen = tlv["type_len"]
    payload = tlv["type_value"][1:1 + tlen]
    buf = bytes(payload + [0] * (8 - len(payload)))
    return struct.unpack_from("<q", buf)[0]


def _t4_from_bytes(payload: list[int]) -> str | None:
    if len(payload) < 4:
        return None
    raw = struct.unpack_from("<I", bytes(payload[:4]))[0]
    second = raw & 0x3F
    minute = (raw >> 6) & 0x3F
    hour = (raw >> 12) & 0x1F
    day = (raw >> 17) & 0x1F
    month = (raw >> 22) & 0x0F
    year = ((raw >> 26) & 0x3F) + 2020
    if not (1 <= month <= 12 and 1 <= day <= 31 and hour <= 23 and minute <= 59 and second <= 59):
        return None
    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc).isoformat()
    except ValueError:
        return None


def _entries_for_port(entries: list[dict], dp_index: dict[int, dict],
                      port: int | None) -> list[dict]:
    if not dp_index or port is None:
        return entries
    result = []
    for e in entries:
        dp = dp_index.get(e["dp_id"])
        if dp is None:
            result.append(e)
        elif dp["dpPort"] == port or dp["dpPort"] == 0:
            result.append(e)
    return result


def _find_by_identity(entries: list[dict], dp_index: dict[int, dict],
                      identity: str, port: int | None = None) -> dict | None:
    for e in entries:
        dp = dp_index.get(e["dp_id"])
        if dp and dp.get("identity") == identity:
            if port is None or dp["dpPort"] == port or dp["dpPort"] == 0:
                return e
    return None


def _find_by_name(entries: list[dict], name: str) -> dict | None:
    for e in entries:
        if e["name"] == name:
            return e
    return None


def _find_entry(entries, dp_index, identity, dp_code_name, port=None):
    e = _find_by_identity(entries, dp_index, identity, port)
    if e is None:
        e = _find_by_name(entries, dp_code_name)
    return e


def _dec_rssi(entries, dp_index):
    # Try the primary slot, then the secondary one. A slot that is present but
    # holds a non-negative value is reporting "no reading" rather than a signal,
    # so fall through to the next candidate instead of publishing it.
    #
    # The secondary slot is spelled STA_RSSI2 in catalogues up to the 2026-04-02
    # snapshot and STA_RSRP in later ones. Both are accepted so the decoder does
    # not depend on which catalogue is shipped, and product_models.json can be
    # refreshed independently of this file.
    candidates = (
        _find_entry(entries, dp_index, "STA_RSSI", "RSSI"),
        _find_by_identity(entries, dp_index, "STA_RSSI2"),
        _find_by_identity(entries, dp_index, "STA_RSRP"),
    )
    for e in candidates:
        if e is None or len(e["type_value"]) < 2:
            continue
        raw = e["type_value"][1] & 0xFF
        value = _valid_rssi(raw - 256 if raw > 127 else raw)
        if value is not None:
            return value
    return None


def _valid_rssi(value):
    """Return ``value`` only when it can actually be an RSSI in dBm.

    A received signal is always negative in dBm: 0 would be a milliwatt at the
    antenna and positive is physically impossible for these radios. Every
    genuine RSSI in the fixture corpus is negative, which makes the sign a
    reliable way to tell a real reading from something that is not one.

    Two different things produce non-negative values (issue #92):

    * In TLV frames the device sends ``E1 00 00`` when it has no reading -
      literal zero, which the HomGar app hides and we were rendering as
      ``0 dBm``. A real frame looks like ``E1 AF 00`` (0xAF -> -81).
    * In legacy frames the header slot we read carries a battery status flag
      (1 = normal, 2 = low) on some models rather than a signal at all.
    """
    if value is None or value >= 0:
        return None
    return value


_BAT_LEVEL_TO_PCT = {
    # RainPoint appears to expose both legacy and TLV battery fields as a
    # simple status flag rather than a granular percentage. In the captures we
    # have, 1 means normal/full and higher nonzero values indicate low.
    0: 100,
    1: 100,
    2: 10,
    3: 10,
    4: 10,
}
# Hubs and gateways order the legacy header differently to the sub-devices
# that report through them; see _decode_legacy_fields.
_LEGACY_HUB_HEADER_PCODES = frozenset({1, 3, 6, 74})

_LEGACY_BATTERY_STATUS_TO_PCT = {
    # A legacy header never carries a battery percentage, only a status: 1 is
    # normal and 2 is low, which is the flip Dean confirmed against the app on
    # HTV245FRF payloads. The vendor catalogue also lists 3: "low" on models
    # with no 2 (the HCS0xxARF sensors), and a second low state on the rest.
    # Zero means the device sent no battery information at all and must not be
    # reported as an empty battery.
    1: 100,
    2: 10,
    3: 10,
}


def _dec_bat(entries, dp_index):
    e = _find_entry(entries, dp_index, "STA_BAT", "BAT")
    if e is None or len(e["type_value"]) < 2:
        return None
    raw = e["type_value"][1] & 0xFF
    return _BAT_LEVEL_TO_PCT.get(raw, None)


def _dec_alarm(entries, dp_index, port=None):
    e = _find_by_identity(entries, dp_index, "STA_ALARM", port)
    if e is None:
        e = _find_by_name(entries, "ALARM")
    if e is None:
        return None
    return e["type_value"][0] & 0x0F


def _dec_rain_detected(entries, dp_index, model_str: str):
    if model_str.upper() not in RAIN_STATE_MODELS:
        return None
    e = _find_by_identity(entries, dp_index, "STA_RAIN")
    if e is None:
        e = _find_by_name(entries, "RAIN")
    if e is None or not e["type_value"]:
        return None
    raw = e["type_value"][0] & 0xFF
    if raw in (0x10, 0x11):
        return bool(raw & 0x01)
    return None


def _dec_temperature(entries, dp_index, temp_unit):
    e = _find_entry(entries, dp_index, "STA_TEM", "TEM")
    if e is None or e["type_len"] < 2 or len(e["type_value"]) < 3:
        return None
    payload = e["type_value"][1:3]
    buf = bytes(payload + [0] * 6)
    raw = struct.unpack_from("<q", buf)[0]
    if raw > 32767:
        raw -= 65536
    if raw == 32767:
        return "HH"
    if raw == -32768:
        return "LL"
    if raw == 50000:
        return None
    return _temp_from_raw(raw, temp_unit)


def _dec_humidity(entries, dp_index):
    e = _find_entry(entries, dp_index, "STA_RH", "RH")
    if e is None or len(e["type_value"]) < 2:
        return None
    v = e["type_value"][1] & 0xFF
    return None if v == 255 else v


def _dec_illuminance(entries, dp_index):
    e = _find_entry(entries, dp_index, "STA_ILLUMINANCE", "ILLUMINANCE")
    if e is None or e["type_len"] <= 0:
        return None
    raw = _le_int(e)
    return None if raw == 16777215 else raw // 10


def _dec_co2(entries, dp_index):
    e = _find_entry(entries, dp_index, "STA_CO2", "CO2")
    if e is None or len(e["type_value"]) < 3:
        return None
    payload = e["type_value"][1:3]
    buf = bytes(payload + [0] * 6)
    val = struct.unpack_from("<q", buf)[0] & 0xFFFF
    return None if val == 0xFFFF else int(val)


def _dec_co2_warning(entries, dp_index):
    e = _find_entry(entries, dp_index, "STA_CO2", "CO2")
    if e is None or len(e["type_value"]) < 5:
        return None
    payload = e["type_value"][3:5]
    buf = bytes(payload + [0] * 6)
    val = struct.unpack_from("<q", buf)[0] & 0xFFFF
    return None if val == 0xFFFF else int(val)


def _dec_work_mode(entries, dp_index, port=None):
    e = _find_by_identity(entries, dp_index, "STA_WKSTATE", port)
    if e is None:
        e = _find_by_name(entries, "WK_STATE")
    if e is None or len(e["type_value"]) < 2:
        return None
    raw = e["type_value"][1] & 0x0F
    return {"raw": raw, "label": _WORK_MODES.get(raw, f"unknown_{raw}")}


def _dec_duration(entries, dp_index, port=None):
    e = _find_by_identity(entries, dp_index, "STA_DURATION", port)
    if e is None:
        e = _find_by_name(entries, "DURATION")
    if e is None or e["type_len"] <= 0:
        return None
    return int(_le_int(e))


def _dec_last_usage(entries, dp_index, unit, port=None):
    e = _find_by_identity(entries, dp_index, "STA_LASTUSAGE", port)
    if e is None:
        e = _find_by_name(entries, "LAST_USAGE")
    if e is None or e["type_len"] <= 0:
        return None
    return _vol(_le_int(e), unit)


def _dec_total_usage(entries, dp_index, unit):
    e = _find_entry(entries, dp_index, "STA_TOTAL", "WATER_TOTAL")
    if e is None or e["type_len"] <= 0:
        return None
    raw = _le_int(e)
    if raw == 0xFFFFFFFF:
        return None
    return round(raw / 10.0, 2) if unit == "L" else float(
        Decimal(str((raw / 10.0) * 0.2642)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def _dec_flow_rate(entries, dp_index, unit):
    e = _find_entry(entries, dp_index, "STA_FLOW", "V_FLOW")
    if e is None or e["type_len"] <= 0:
        return None
    raw = _le_int(e)
    if unit == "L":
        return round(raw / 10.0, 2)
    return float(Decimal(str((raw / 10.0) * 0.2642)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _dec_event_time(entries, dp_index, port=None):
    e = _find_by_identity(entries, dp_index, "STA_EVTIME", port)
    if e is None:
        e = _find_by_name(entries, "EVENT_TIME")
    if e is None or len(e["type_value"]) < 5:
        return None
    return _t4_from_bytes(e["type_value"][1:5])


def _dec_event_time2(entries, dp_index, port=None):
    e = _find_by_identity(entries, dp_index, "STA_EVTIME2", port)
    if e is None:
        e = _find_by_name(entries, "EVENT_TIME2")
    if e is None or len(e["type_value"]) < 5:
        return None
    return _t4_from_bytes(e["type_value"][1:5])


def _dec_total_rain(entries, dp_index):
    e = _find_entry(entries, dp_index, "STA_TOTAL_RAIN", "TOTAL_RAIN")
    if e is None or e["type_len"] <= 0:
        return None
    return round(_le_int(e) / 10.0, 1)


def _dec_hour_rain(entries, dp_index):
    e = _find_entry(entries, dp_index, "STA_HOUR_RAIN", "HOUR_RAIN")
    if e is None or e["type_len"] <= 0:
        return None
    return round(_le_int(e) / 10.0, 1)


def _dec_day_rain(entries, dp_index):
    e = _find_entry(entries, dp_index, "STA_DAY_RAIN", "DAY_RAIN")
    if e is None or e["type_len"] <= 0:
        return None
    return round(_le_int(e) / 10.0, 1)


def _dec_week_rain(entries, dp_index):
    # HCS012ARF sends STA_7DAY_RAIN alongside the hour/day totals and the
    # HomGar app shows it, but the TLV path never decoded it - so the
    # "Rain Last 7 Days" entity simply never appeared (issue #92).
    e = _find_entry(entries, dp_index, "STA_7DAY_RAIN", "WEEK_RAIN")
    if e is None or e["type_len"] <= 0:
        return None
    return round(_le_int(e) / 10.0, 1)


def _dec_today_water(entries, dp_index, unit):
    e = _find_entry(entries, dp_index, "STA_TOTAL_TODAY", "TOTAL_TODAY")
    if e is None or e["type_len"] <= 0:
        return None
    raw = _le_int(e)
    if raw == 0xFFFFFFFF:
        return None
    return _vol(raw, unit)


def _dec_air_pressure(entries, dp_index):
    e = _find_entry(entries, dp_index, "STA_ATMOS", "ATMOS")
    if e is None or e["type_len"] <= 0:
        return None
    raw = _le_int(e)
    return None if raw == 0xFFFFFFFF else round(raw / 10.0, 1)


# ---------------------------------------------------------------------------
# Per-port decoder
# ---------------------------------------------------------------------------

def _decode_port(entries: list[dict], dp_index: dict[int, dict],
                 port: int | None, unit: str, temp_unit: str,
                 model_str: str = "") -> dict:
    result: dict = {}

    wm = _dec_work_mode(entries, dp_index, port)
    if wm is not None:
        result["valve_state"] = wm["label"]
        result["is_watering"] = wm["raw"] > 0

    dur = _dec_duration(entries, dp_index, port)
    if dur is not None:
        result["current_session_duration"] = dur

    lu = _dec_last_usage(entries, dp_index, unit, port)
    if lu is not None:
        result["last_water_volume"] = lu

    et = _dec_event_time(entries, dp_index, port)
    if et is not None:
        result["event_time"] = et
        if result.get("is_watering"):
            result["irrigation_end_time"] = et

    et2 = _dec_event_time2(entries, dp_index, port)
    keep_schedule_context = bool(
        et2 is not None
        and (
            result.get("is_watering")
            or (dur is not None and dur > 0)
            or result.get("valve_state") in ("cycle", "soak", "mist")
        )
    )
    if et2 is not None:
        if keep_schedule_context:
            result["event_time2"] = et2
            if result.get("valve_state") in ("cycle", "soak", "mist", "idle"):
                result["irrigation_end_time"] = et2

    cycle_type = _derive_cycle_type(
        result.get("valve_state"), "event_time2" in result, keep_schedule_context
    )
    if cycle_type is not None:
        result["cycle_type"] = cycle_type

    alarm = _dec_alarm(entries, dp_index, port)
    if alarm is not None:
        result["alarm"] = alarm

    t = _dec_temperature(entries, dp_index, temp_unit)
    if t is not None:
        result["temperature"] = t

    h = _dec_humidity(entries, dp_index)
    if h is not None:
        if model_str.upper() in SOIL_MOISTURE_MODELS:
            result["soil_moisture"] = h
        else:
            result["humidity"] = h

    il = _dec_illuminance(entries, dp_index)
    if il is not None:
        result["illuminance"] = il

    co2 = _dec_co2(entries, dp_index)
    if co2 is not None:
        result["carbon_dioxide"] = co2

    co2_warn = _dec_co2_warning(entries, dp_index)
    if co2_warn is not None:
        result["carbon_dioxide_warning_threshold"] = co2_warn

    tu = _dec_total_usage(entries, dp_index, unit)
    if tu is not None:
        result["total_water_volume"] = tu

    fr = _dec_flow_rate(entries, dp_index, unit)
    if fr is not None:
        result["flow_rate"] = fr
        result["flow_rate_unit"] = f"{unit}/min"

    tr = _dec_total_rain(entries, dp_index)
    if tr is not None:
        result["precipitation_total"] = tr

    hr = _dec_hour_rain(entries, dp_index)
    if hr is not None:
        result["precipitation_1h"] = hr

    dr = _dec_day_rain(entries, dp_index)
    if dr is not None:
        result["precipitation_24h"] = dr

    wr = _dec_week_rain(entries, dp_index)
    if wr is not None:
        result["precipitation_7d"] = wr

    rain_detected = _dec_rain_detected(entries, dp_index, model_str)
    if rain_detected is not None:
        result["rain_detected"] = rain_detected

    tw = _dec_today_water(entries, dp_index, unit)
    if tw is not None:
        result["today_water_volume"] = tw

    ap = _dec_air_pressure(entries, dp_index)
    if ap is not None:
        result["air_pressure"] = ap

    return result


# Fields that can hold the running zone, with the bits the vendor catalogue
# assigns to it (OPEN_ZONE). The bits above are the zone being closed.
_OPEN_ZONE_MASKS = (("STA_WATER_ZONES", 0x0F), ("STA_WATER_ZONES1", 0xFF))


def _dec_open_zone(entries: list[dict], model_dict: dict) -> int | None:
    """Return the running zone number of a multi-zone hub, 0 when none is.

    None means the payload carries no zone field. The value is a zone number,
    not a bitmask: these controllers run one zone at a time.

    HIC801W reports it in STA_WATER_ZONES. HIC1208W sends STA_WATER_ZONES1
    instead, although its catalogue row lists both (issue #124). Only fields the
    model declares are considered: that second type code means maximum
    temperature on other devices.
    """
    dp_codes = {dp.get("identity"): dp.get("dpCode") for dp in model_dict.get("dp", [])}
    for identity, mask in _OPEN_ZONE_MASKS:
        dp_code = dp_codes.get(identity)
        if dp_code is None:
            continue
        for e in entries:
            if e["type_code"] == dp_code and len(e["type_value"]) > 1:
                return e["type_value"][1] & mask  # [0] is the header byte
    return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def decode_payload(model: str, status_param: str,
                   unit: str = "L", temp_unit: str = "C") -> dict:
    """
    Decode a statusParam payload for a given device model.

    Returns a dict of sensor fields. For single-port devices the fields are
    at the top level. For multi-port devices, per-port fields are nested under
    'port_1', 'port_2', ... with shared fields (battery, signal) at the top.

    On unknown model or decode error, returns a dict with an 'error' key.
    """
    unit = unit.upper()
    temp_unit = temp_unit.upper()
    models = _load_models()

    model_dict: dict | None = None
    for k, v in models.items():
        if k.upper() == model.upper():
            model_dict = v
            break

    if model_dict is None:
        _LOGGER.warning("decode_payload: model '%s' not found in product_models.json", model)
        return {"error": f"Model '{model}' not found in product_models.json"}

    dp_index = _build_dp_index(model_dict)
    port_number = model_dict.get("portNumber", 1) or 1  # treat 0 as 1
    dp_flag = model_dict.get("dpFlag", 1)

    try:
        if _is_legacy(status_param):
            leg = _parse_legacy(status_param)
            sensor_data = _decode_legacy_fields(
                leg, unit, temp_unit, port_number, model,
                model_dict.get("productCode"),
            )
            if model.upper() in SOIL_MOISTURE_MODELS and "humidity" in sensor_data:
                sensor_data["soil_moisture"] = sensor_data.pop("humidity")
        else:
            hex_data, z8 = _parse_prefix(status_param)
            raw_bytes = _hex_to_bytes(hex_data)
            entries = _parse_tlv(raw_bytes, z8)

            shared = {k: v for k, v in {
                "battery_level": _dec_bat(entries, dp_index),
                "signal_strength": _dec_rssi(entries, dp_index),
            }.items() if v is not None}

            is_bitmask_hub = (port_number > 1 and not z8 and any(
                dp.get("identity") == "STA_WATER_ZONES"
                for dp in model_dict.get("dp", [])
            ))
            if port_number <= 1 or (not z8 and not is_bitmask_hub):
                port_data = _decode_port(entries, dp_index, None, unit, temp_unit, model)
                sensor_data = {**shared, **port_data}
            elif is_bitmask_hub:
                sensor_data = dict(shared)
            else:
                sensor_data = dict(shared)
                for p in range(1, port_number + 1):
                    port_entries = _entries_for_port(entries, dp_index, p)
                    port_data = _decode_port(port_entries, dp_index, p, unit, temp_unit, model)
                    if port_data:
                        sensor_data[f"port_{p}"] = port_data

            # Multi-zone hub (e.g. HIC801W): one zone field describes every zone.
            # These devices have z8=False so the per-port branch above is skipped;
            # handle them here regardless of z8.
            if port_number > 1:
                active_zone = _dec_open_zone(entries, model_dict)
                if active_zone is not None:
                    duration = _dec_duration(entries, dp_index)
                    for p in range(1, port_number + 1):
                        active = p == active_zone
                        port_data = sensor_data.setdefault(f"port_{p}", {})
                        port_data.setdefault("is_watering", active)
                        port_data.setdefault("valve_state", "irrigation" if active else "idle")
                        if duration is not None:
                            port_data.setdefault("current_session_duration", duration if active else 0)

    except Exception as exc:
        _LOGGER.exception("decode_payload error for model=%s: %s", model, exc)
        return {"error": str(exc)}

    result = {
        "port_number": port_number,
        "dp_flag": dp_flag,
        **sensor_data,
    }
    return result
