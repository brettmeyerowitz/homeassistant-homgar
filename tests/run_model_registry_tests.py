#!/usr/bin/env python3
"""Regression tests: duplicate model names must not lose a device's zones.

Issue #108, reported by @geoffly. A Pihode HIC819W-6 six-zone controller was
discovered but produced no valve entities at all.

The vendor catalogue lists some models TWICE — once as a category 1 "main
device" row with portNumber 0 and a handful of dp definitions, and once as a
category 6 row carrying the real portNumber and the full dp set. The registry
was built with ``result[key] = m`` in list order, so the LAST entry silently
won. For seven models that is the empty one, and every zone disappeared.

The reporter's own payload is the fixture: it decodes to port_number 1 with the
empty entry and to six ports with the right one, so this asserts behaviour
against real hardware rather than a constructed example.
"""
import json
import sys

sys.path.insert(0, "/config")

from custom_components.homgar.decoder import (  # noqa: E402
    _MODELS_FILE,
    decode_payload,
    get_model_info,
    get_valve_ports,
)

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


# Every model that loses its zones to the last-entry-wins collision, with the
# port count the catalogue actually describes.
AFFECTED = {
    "HIC1200W": 12,
    "HIC1208W": 8,
    "HIC819W-6": 6,
    "HIC819W-4": 4,
    "HIC1204W": 4,
    "HPS551WRF": 1,
    "HWS388WRF-V7": 1,
}

print("\n🧪 duplicate catalogue entries resolve to the row that describes the device")

for model, ports in sorted(AFFECTED.items()):
    info = get_model_info(model)
    check(
        f"{model} keeps its {ports} port(s)",
        info is not None and (info.get("portNumber") or 0) == ports,
        f"got portNumber={None if info is None else info.get('portNumber')}",
    )

print("\n🧪 issue #108 — the reporter's own HIC819W-6 payload")

# Straight from the diagnostics attached to the issue.
PAYLOAD = "10#108800AF00000000B700403F03D800F700000000F9FF00"

check(
    "get_valve_ports reports all six zones",
    get_valve_ports("HIC819W-6") == [1, 2, 3, 4, 5, 6],
    f"got {get_valve_ports('HIC819W-6')}",
)

decoded = decode_payload("HIC819W-6", PAYLOAD)
check(
    "the payload decodes to six ports, not one",
    decoded.get("port_number") == 6,
    f"got {decoded.get('port_number')}",
)
check(
    "a port block exists for every zone",
    all(f"port_{p}" in decoded for p in range(1, 7)),
    f"got {sorted(k for k in decoded if k.startswith('port_'))}",
)

print("\n🧪 a display name never displaces the model that owns the name")

# The vendor ships BZ501FRF_V2 with displayModel BZ501FRF, listed before the
# real BZ501FRF.
_rows = json.loads(_MODELS_FILE.read_text())["data"]["models"]
_exact = {m["model"] for m in _rows}
_wrong = [n for n in sorted(_exact) if get_model_info(n)["model"] != n]
check("every model name resolves to its own row", not _wrong, f"wrong: {_wrong}")

print("\n🧪 issue #124 — the zone field holds a zone number, not a bitmask")

# Synthetic: real frames with only the zone number changed. No running capture
# exists yet for these models beyond HIC1208W zone 1, where a zone number and a
# bitmask read the same.
ZONE_FRAMES = {
    "HIC1208W": "10#E5{z:02X}0010FBFFFF0000D821AF84030000B70EA12E1B8800E90100ED0000F10000",
    "HIC1200W": "10#E5{z:02X}0010FBFFFF0000D821AF84030000B70EA12E1B8800E90100ED0000F10000",
    "HIC819W-6": "10#108800AF84030000B70EA12E1BD821F7{z:02X}000000F9FF00",
}
for model, frame in ZONE_FRAMES.items():
    ports = get_valve_ports(model)
    for zone in [0, *ports]:
        got = decode_payload(model, frame.format(z=zone))
        running = [p for p in ports if got.get(f"port_{p}", {}).get("is_watering")]
        timed = [p for p in ports if got.get(f"port_{p}", {}).get("current_session_duration")]
        want = [zone] if zone else []
        check(
            f"{model} zone {zone or 'none'} running",
            running == want and timed == want
            and all(f"port_{p}" in got for p in ports),
            f"running={running} timed={timed}",
        )

# The vendor catalogue defines the closing zone next to the open one: the high
# half of the same byte in code 37, the following byte in code 33. Synthetic.
for model, frame in {
    "HIC801W": "10#108800AF84030000B70EA12E1BD821F723040000F9FF00",
    "HIC819W-4": "10#108800AF84030000B70EA12E1BD821F723040000F9FF00",
    "HIC1208W": "10#E50302FBFFFF0000D821AF84030000B70EA12E1B8800E90400ED0000F10000",
}.items():
    got = decode_payload(model, frame)
    running = [p for p in get_valve_ports(model) if got[f"port_{p}"]["is_watering"]]
    check(f"{model} opening zone 3 while closing zone 2 reads as zone 3",
          running == [3], f"running={running}")

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
