#!/usr/bin/env python3
"""Report how the vendor's live device catalogue differs from the one we ship.

    python3 scripts/check-product-models.py            # print the report
    python3 scripts/check-product-models.py --publish  # also open/update an issue

Run daily by .github/workflows/catalogue-watch.yml. It only reports: refreshing
the catalogue stays a deliberate step, because it can change decoding.

Any fetch or parse problem raises, so the run fails instead of reading as "no
changes". Text from the vendor ends up in a public issue, so every value goes
through ``code()``, which keeps it from being read as Markdown or a mention.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LABEL = "catalogue-update"
TITLE = "Device catalogue update available"
MAX_LISTED = 40


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fetcher = _load("fetch_product_models", ROOT / "scripts" / "fetch-product-models.py")


def code(value) -> str:
    text = re.sub(r"[`\r\n|]+", " ", str(value)).strip()
    return f"`{text[:80] or '-'}`"


def listed(values) -> str:
    values = list(values)
    more = f" and {len(values) - MAX_LISTED} more" if len(values) > MAX_LISTED else ""
    return ", ".join(code(v) for v in values[:MAX_LISTED]) + more


# ── Catalogue comparison ───────────────────────────────────────────────────

def _normalise(row: dict) -> dict:
    """Drop differences that carry no meaning: list order and image file sizes."""
    row = dict(row)
    row["dp"] = sorted((row.get("dp") or []), key=lambda d: json.dumps(d, sort_keys=True))
    row["supportedSubDevice"] = sorted(row.get("supportedSubDevice") or [])
    row["productImage"] = sorted([i.get("code"), i.get("path")] for i in row.get("productImage") or [])
    return row


def _rows(doc: dict) -> dict[tuple, list[dict]]:
    rows: dict[tuple, list[dict]] = {}
    for m in fetcher.models_of(doc):
        rows.setdefault((m["model"], m.get("modelCode")), []).append(_normalise(m))
    for group in rows.values():
        group.sort(key=lambda r: json.dumps(r, sort_keys=True))
    return rows


def _describe(old: list[dict], new: list[dict]) -> str:
    """One line on what changed between two versions of a model's rows."""
    parts = []
    if len(old) != len(new):
        parts.append(f"listed {len(new)} times instead of {len(old)}")
    dp = lambda rows: {json.dumps(d, sort_keys=True) for r in rows for d in r["dp"]}  # noqa: E731
    name = lambda d: f"{d.get('identity')} (code {d.get('dpCode')}, port {d.get('dpPort')})"  # noqa: E731
    gone, come = ({name(json.loads(d)) for d in a - b} for a, b in ((dp(old), dp(new)), (dp(new), dp(old))))
    for label, fields in (("adds", come - gone), ("removes", gone - come), ("redefines", come & gone)):
        if fields:
            parts.append(f"{label} {listed(sorted(fields))}")
    keys = {k for r in old + new for k in r} - {"dp"}
    other = sorted(k for k in keys if [r.get(k) for r in old] != [r.get(k) for r in new])
    if other:
        parts.append(f"changes {listed(other)}")
    return "; ".join(parts) or "changes how its entries are split"


def changed_rows(old: dict, new: dict) -> dict[str, list[str]]:
    """Existing models whose rows changed, grouped by what changed."""
    a, b = _rows(old), _rows(new)
    shipped = {k[0] for k in a}
    groups: dict[str, list[str]] = {}
    for key in sorted(set(a) | set(b), key=str):
        if key[0] in shipped and a.get(key) != b.get(key) and any(k[0] == key[0] for k in b):
            groups.setdefault(_describe(a.get(key, []), b.get(key, [])), []).append(key[0])
    return groups


# ── Effect on the integration ──────────────────────────────────────────────

PREDICATES = {
    "get_valve_ports": "valve ports",
    "get_switch_ports": "switch ports",
    "uses_minute_duration": "run length in minutes",
    "uses_ble_valve_control": "DP valve control",
}


def _decoder(doc: dict):
    """The shipped decoder, running on the given catalogue."""
    module = _load("homgar_decoder_check", ROOT / "custom_components" / "homgar" / "decoder.py")
    with tempfile.TemporaryDirectory() as tmp:
        module._MODELS_FILE = Path(tmp) / "product_models.json"
        module._MODELS_FILE.write_text(json.dumps(doc))
        module._MODELS = module._build_model_registry()
    if not module._MODELS:
        raise SystemExit("✗ the decoder could not load the catalogue")
    return module


def _samples() -> list[tuple[str, str, str]]:
    return [
        (data["model"], s["id"], s["payload"])
        for path in sorted((ROOT / "tests/fixtures/payloads").glob("*.json"))
        for data in [json.loads(path.read_text())]
        for s in data["samples"]
    ]


def behaviour_changes(old: dict, new: dict) -> list[str]:
    """What would work differently after a refresh, for models we already ship."""
    a, b = _decoder(old), _decoder(new)
    out = []
    for model in sorted(set(a._MODELS) & set(b._MODELS)):
        for fn, label in PREDICATES.items():
            before, after = getattr(a, fn)(model), getattr(b, fn)(model)
            if isinstance(before, list):  # ports: their order means nothing
                before, after = sorted(before), sorted(after)
            if before != after:
                out.append(f"{code(model)}: {label} {code(before)} → {code(after)}")
    logging.disable(logging.CRITICAL)
    try:
        for model, sample, payload in _samples():
            before, after = a.decode_payload(model, payload), b.decode_payload(model, payload)
            if before != after:
                fields = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
                out.append(f"{code(model)}: sample {code(sample)} decodes differently ({listed(fields)})")
    finally:
        logging.disable(logging.NOTSET)
    return out


# ── Field layouts ──────────────────────────────────────────────────────────

def _by_model(fields: dict) -> dict[tuple[str, str], list[str]]:
    out: dict[tuple[str, str], list[str]] = {}
    for field, groups in fields.items():
        for g in groups:
            for model in g["models"]:
                out.setdefault((model, field), []).append(json.dumps(g["layout"], sort_keys=True, ensure_ascii=False))
    return out


def _layout_diff(old: list[str], new: list[str]) -> str:
    if not old or not new:
        return "layout published for the first time" if new else "layout no longer published"
    a, b = json.loads(old[0]), json.loads(new[0])
    parts = [f"{k} {code(a.get(k, '-'))} → {code(b.get(k, '-'))}"
             for k in ("unit", "decimal", "length") if a.get(k) != b.get(k)]
    show = lambda lay: [f"{x['name']}={x['mask']}" for x in lay.get("bits", [])]  # noqa: E731
    if show(a) != show(b):
        parts.append(f"bits {listed(show(a)) or 'none'} → {listed(show(b)) or 'none'}")
    if not parts:
        parts.append("the meaning of its values changed")
    return "; ".join(parts)


def layout_changes(old: dict, new: dict) -> dict[str, list[str]]:
    """Layout changes on models already in the snapshot, grouped by change."""
    a, b = _by_model(old), _by_model(new)
    known, live = {m for m, _ in a}, {m for m, _ in b}
    groups: dict[str, list[str]] = {}
    for model, field in sorted(set(a) | set(b)):
        if model in known and model in live and a.get((model, field)) != b.get((model, field)):
            text = f"{code(field)}: {_layout_diff(a.get((model, field), []), b.get((model, field), []))}"
            groups.setdefault(text, []).append(model)
    return groups


# ── Report ─────────────────────────────────────────────────────────────────

def _new_model(model: str, doc: dict, decoder) -> str:
    row = decoder.get_model_info(model)
    shown = row.get("displayModel")
    alias = f", shown as {code(shown)}" if shown and shown != model else ""
    valves, switches = len(decoder.get_valve_ports(model)), len(decoder.get_switch_ports(model))
    gets = [f"{n} {word}{'es' if word == 'switch' and n > 1 else 's' if n > 1 else ''}"
            for n, word in ((valves, "valve"), (switches, "switch")) if n]
    return f"- {code(model)}{alias}: {', '.join(gets) or 'no valves or switches'}"


def build_report(shipped: dict, live: dict, snapshot: dict, live_layouts: dict, live_rainpoint_only: list[str]):
    """Return (markdown, fingerprint), or (None, None) when nothing changed."""
    old, new = ({m["model"] for m in fetcher.models_of(d)} for d in (shipped, live))
    if len(new) < len(old) * fetcher.MIN_RETAINED_FRACTION:
        raise SystemExit(f"✗ only {len(new)} models came back, we ship {len(old)}: treating this as a bad response")

    decoder = _decoder(live)
    bullets = lambda groups: [f"- {text}: {listed(sorted(set(models)))}" for text, models in groups.items()]  # noqa: E731
    sections = [
        ("New models", [_new_model(m, live, decoder) for m in sorted(new - old)]),
        ("Removed models", [f"- {code(m)}" for m in sorted(old - new)]),
        ("Would change how existing devices work", [f"- {c}" for c in behaviour_changes(shipped, live)]),
        ("Field layout changes", bullets(layout_changes(snapshot["fields"], live_layouts))),
        ("Other changes to existing models", bullets(changed_rows(shipped, live))),
        ("Only in the RainPoint catalogue",
         [f"- {code(m)} (new, not in the HomGar catalogue we ship)"
          for m in sorted(set(live_rainpoint_only) - set(snapshot["rainpoint_only"]))]),
    ]
    found = [(title, lines) for title, lines in sections if lines]
    if not found:
        return None, None

    content = "\n\n".join(f"### {title}\n" + "\n".join(lines) for title, lines in found)
    fingerprint = hashlib.sha256(content.encode()).hexdigest()[:16]
    works = dict(found).get("Would change how existing devices work")
    summary = (
        "**A refresh would change how some existing devices work.** Check those first."
        if works else
        f"A refresh would not change how existing devices work: all {len(_samples())} sample payloads "
        "decode the same, and valve and switch control is unchanged."
    )
    versions = (f"Shipped version {code(shipped['data'].get('version'))}, "
                f"live version {code(live['data'].get('version'))}.")
    report = f"""<!-- fingerprint: {fingerprint} -->
HomGar's live device catalogue differs from the one we ship. {versions}

{summary}

{content}

### To update
```bash
python3 scripts/fetch-product-models.py
python3 scripts/generate-supported-devices.py
bash scripts/pre-commit-docker-test.sh
```

_Opened by the daily catalogue check. Closing this without updating is fine: it stays quiet until something else changes._
"""
    if len(report) > 60000:  # GitHub rejects bodies over 65536 characters
        report = report[:60000].rsplit("\n", 1)[0] + "\n\n_Cut short. Run the script locally for the full report._\n"
    return report, fingerprint


# ── Publishing ─────────────────────────────────────────────────────────────

def _gh(*args: str, stdin: str | None = None) -> str:
    return subprocess.run(["gh", *args], input=stdin, text=True, check=True, stdout=subprocess.PIPE).stdout


def publish(report: str, fingerprint: str) -> str:
    """Open an issue, or update the open one. Repeat runs do nothing."""
    issues = json.loads(_gh("issue", "list", "--label", LABEL, "--state", "all",
                            "--limit", "20", "--json", "number,state,body"))
    latest = max(issues, key=lambda i: i["number"], default=None)
    if latest and f"<!-- fingerprint: {fingerprint} -->" in latest["body"]:
        return f"already reported in #{latest['number']}"
    if latest and latest["state"] == "OPEN":
        number = str(latest["number"])
        _gh("issue", "edit", number, "--body-file", "-", stdin=report)
        _gh("issue", "comment", number, "--body", "The live catalogue changed again. The description above is up to date.")
        return f"updated #{number}"
    _gh("label", "create", LABEL, "--force", "--color", "0E8A16",
        "--description", "HomGar's live device catalogue differs from ours")
    return "opened " + _gh("issue", "create", "--title", TITLE, "--label", LABEL, "--body-file", "-", stdin=report).strip()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--publish", action="store_true", help="open or update a GitHub issue")
    args = ap.parse_args()

    with ThreadPoolExecutor() as pool:
        homgar = pool.submit(fetcher.fetch)
        rainpoint = pool.submit(fetcher.fetch, fetcher.URL, fetcher.RAINPOINT_APP_CODE)
        layouts = pool.submit(fetcher.fetch, fetcher.LAYOUTS_URL)
    live = homgar.result()
    report, fingerprint = build_report(
        json.loads(fetcher.TARGET.read_text()),
        live,
        json.loads(fetcher.LAYOUTS.read_text()),
        fetcher.build_layouts(layouts.result()),
        fetcher.rainpoint_only(live, rainpoint.result()),
    )
    if report is None:
        report = "The shipped device catalogue matches the live one.\n"
    print(report)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(report)
    if args.publish and fingerprint:
        print(publish(report, fingerprint))
    return 0


if __name__ == "__main__":
    sys.exit(main())
