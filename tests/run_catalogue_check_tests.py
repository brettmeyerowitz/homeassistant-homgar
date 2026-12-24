#!/usr/bin/env python3
"""Tests for scripts/check-product-models.py, the daily catalogue check.

A watcher has two ways to be useless: staying silent when something changed, and
crying wolf when nothing did. Offline: the "live" catalogue is the shipped one
with edits, and ``gh`` is replaced by a stub.
"""
import copy
import importlib.util
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_models", ROOT / "scripts/check-product-models.py")
check_models = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_models)

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    PASS, FAIL = PASS + bool(cond), FAIL + (not cond)
    print(f"  {'✅' if cond else '❌'} {name}{'' if cond else f' {detail}'}")


SHIPPED = json.loads(check_models.fetcher.TARGET.read_text())
SNAPSHOT = json.loads(check_models.fetcher.LAYOUTS.read_text())


def report(live=None, layouts=None, rainpoint=None):
    return check_models.build_report(
        SHIPPED, live or SHIPPED, SNAPSHOT,
        SNAPSHOT["fields"] if layouts is None else layouts,
        SNAPSHOT["rainpoint_only"] if rainpoint is None else rainpoint,
    )


def edited(fn):
    doc = copy.deepcopy(SHIPPED)
    fn(doc["data"]["models"])
    return doc


def rows(models, name):
    return [m for m in models if m["model"] == name]


print("\n🧪 No false alarms")
check("an identical catalogue reports nothing", report() == (None, None))


def reorder(models):
    rng = random.Random(1)
    rng.shuffle(models)
    for m in models:
        rng.shuffle(m["dp"])
        rng.shuffle(m.get("supportedSubDevice") or [])
        for image in m.get("productImage") or []:
            image["size"] = 1


check("reordered lists and image sizes report nothing", report(edited(reorder)) == (None, None))
bumped = copy.deepcopy(SHIPPED)
bumped["data"]["version"] += 1
check("a new version number alone reports nothing", report(bumped) == (None, None))

print("\n🧪 Real changes")


def add_model(models):
    new = copy.deepcopy(rows(models, "HTV269FRF")[0])
    new.update(model="HTV999FRF", displayModel="HTV999FRF", modelCode=9999)
    models.append(new)


text, first = report(edited(add_model))
check("a new valve is listed with its valves", "- `HTV999FRF`: 2 valves" in text, text)
check("an unrelated addition is reported as harmless", "would not change how existing devices work" in text)

text, _ = report(edited(lambda ms: [ms.remove(m) for m in rows(ms, "HTV269FRF")]))
check("a removed model is listed", "### Removed models\n- `HTV269FRF`" in text, text)


def drop_zones(models):
    for m in rows(models, "HIC1208W"):
        m["dp"] = [d for d in m["dp"] if d["identity"] not in ("STA_WATER_ZONES1", "CTL_WATER")]


text, second = report(edited(drop_zones))
check("losing valves is flagged as a behaviour change",
      "would change how some existing devices work" in text and "`HIC1208W`: valve ports" in text, text)
check("a sample that stops decoding is flagged", "issue-124-zone-1-running" in text, text)
check("different changes have different fingerprints", first != second)
check("the same change keeps its fingerprint", report(edited(drop_zones))[1] == second)

layouts = copy.deepcopy(SNAPSHOT["fields"])
for group in layouts["STA_WATER_ZONES1"]:
    group["layout"]["bits"][0]["mask"] = 15
text, _ = report(layouts=layouts)
check("a changed bit mask is reported",
      "`STA_WATER_ZONES1`: bits" in text and "`OPEN_ZONE=15`" in text and "`HIC1208W`" in text, text)

text, _ = report(rainpoint=[*SNAPSHOT["rainpoint_only"], "BZ999WB"])
check("a new RainPoint-only model is reported", "`BZ999WB`" in text and "`BZ502WB`" not in text, text)

print("\n🧪 Bad input")


def hostile(models):
    add_model(models)
    models[-1]["model"] = models[-1]["displayModel"] = "X`\n@someone <!-- [a](http://b)"


text, _ = report(edited(hostile))
check("vendor text stays inside code formatting", "- `X @someone <!-- [a](http://b)`" in text, text)
for name, live in (("a mostly empty catalogue", edited(lambda ms: ms.__delitem__(slice(20, None)))),
                   ("an empty catalogue", edited(lambda ms: ms.clear())),
                   ("an error response", {"code": 500, "data": None})):
    try:
        report(live)
        check(f"{name} fails the run", False)
    except SystemExit:
        check(f"{name} fails the run", True)

print("\n🧪 Publishing")


def publish(issues, fingerprint="new"):
    calls = []

    def gh(*args, stdin=None):
        calls.append(" ".join(args[:2]))
        return json.dumps(issues) if args[:2] == ("issue", "list") else "url"

    check_models._gh = gh
    check_models.publish("body", fingerprint)
    return calls[1:]


def issue(state, fingerprint, number=1):
    return {"number": number, "state": state, "body": f"<!-- fingerprint: {fingerprint} -->"}


check("the first change opens an issue", publish([]) == ["label create", "issue create"])
check("the same change is not reported twice", publish([issue("OPEN", "new")]) == [])
check("a closed report stays closed", publish([issue("CLOSED", "new")]) == [])
check("a further change updates the open issue", publish([issue("OPEN", "old")]) == ["issue edit", "issue comment"])
check("a further change after closing opens a new issue",
      publish([issue("CLOSED", "old")]) == ["label create", "issue create"])

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
