"""Command line entry point.

Offline demo on simulated data (no backend needed):
    python -m safesewer_analytics.run demo --scenario blockage

Against Ayush's backend (fetch water level, compute, post scores):
    python -m safesewer_analytics.run live --api http://192.168.1.20:8000 --post
    python -m safesewer_analytics.run live --api http://... --post --every 5   # repeat every 5 min
"""
from __future__ import annotations

import argparse
import csv
import json
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config as C
from .scores import compute_scores
from .series import iso, parse_ts
from .simulate import SCENARIOS, generate, load_rain, to_points


def summary_line(s: dict) -> str:
    shi, drp = s["shi"], s["drp"]
    ev = drp.get("latest_event") or {}
    shi_txt = "insufficient data" if shi["score"] is None else f"{shi['score']:.1f}" + (" (partial)" if shi["status"] == "partial" else "")
    drp_txt = drp["status"] if drp["score"] is None else f"{drp['score']:.0f}"
    ev_txt = ""
    if ev:
        took = ev["recovery_min"] if ev["recovery_status"] == "recovered" else f">={ev['elapsed_since_peak_min']:.0f} (not drained yet)"
        ev_txt = f" | last event: rise {ev['rise_cm']} cm, drain {took} min, usual {ev['usual_recovery_min']} min"
    lines = [f"{s['manhole_id']}  SHI {shi_txt}  DRP {drp_txt}{ev_txt}"]
    for r in shi["reasons"]:
        lines.append(f"    - {r['text']}")
    return "\n".join(lines)


def cmd_demo(a) -> None:
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    sim = generate(a.scenario, seed=a.seed, rain_file=a.rain)
    now = sim["end"]
    print(f"SIMULATED data, scenario '{a.scenario}', {C.PROFILE_DAYS} days, ending {iso(now)}")
    if sim["rain_source"]:
        print(f"Rain: REAL hourly rainfall replayed from {sim['rain_source']['real_rain_starting'][:10]} ({a.rain}); water levels simulated from it")
    print()
    for mh, rows in sim["readings"].items():
        rain = None
        if a.rain and not a.ignore_rain:
            sh = sim["rain_shift"]
            rain = [(t + sh, p) for t, p in load_rain(a.rain)]
        s = compute_scores(mh, to_points(rows), now, simulated=True, rain=rain)
        (out / f"scores_{a.scenario}_{mh}.json").write_text(json.dumps(s, indent=2))
        if a.csv:
            with open(out / f"readings_{a.scenario}_{mh}.csv", "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["ts", "manhole_id", "simulated", "water_level_cm", "water_distance_cm", "mq136_raw", "mq7_raw", "mq4_raw", "temp_c", "rh_pct"])
                for r in rows:
                    g = r["gas_raw"]
                    w.writerow([r["ts"], mh, True, r["water_level_cm"], r["water_distance_cm"], g["mq136"], g["mq7"], g["mq4"], r["temp_c"], r["rh_pct"]])
        print(summary_line(s) + "\n")
    print(f"Wrote scores to {out}/")


# ---------------- backend client ----------------
def _get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=20) as r:
        return json.loads(r.read())


def _post(url: str, body: dict, key: str | None) -> int:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **({"X-Api-Key": key} if key else {})})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.status


def fetch_points(api: str, mh: str, now: datetime) -> tuple[list, bool]:
    """Expects {"points":[{"ts":..., "level_cm":...}], "simulated": bool} (proposed, see SCORES_CONTRACT.md)."""
    q = urllib.parse.urlencode({"from": iso(now - timedelta(days=C.PROFILE_DAYS)), "to": iso(now)})
    data = _get(f"{api}/api/v1/manholes/{mh}/water-level?{q}")
    pts = [(parse_ts(p["ts"]), p.get("level_cm")) for p in data.get("points", [])]
    simulated = bool(data.get("simulated")) or any(p.get("simulated") for p in data.get("points", []))
    return pts, simulated


def cmd_live(a) -> None:
    api = a.api.rstrip("/")
    manholes = a.manholes or list(C.MANHOLES)
    previous: dict[str, float] = {}
    while True:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        for mh in manholes:
            try:
                pts, simulated = fetch_points(api, mh, now)
                s = compute_scores(mh, pts, now, simulated=simulated, previous_shi=previous.get(mh))
                if s["shi"]["score"] is not None:
                    previous[mh] = s["shi"]["score"]
                print(summary_line(s))
                if a.post:
                    code = _post(f"{api}/api/v1/manholes/{mh}/scores", s, a.key)
                    print(f"    posted -> HTTP {code}")
            except Exception as e:     # keep going for the other manhole
                print(f"{mh}: ERROR {e}")
        if not a.every:
            break
        time.sleep(a.every * 60)


def main() -> None:
    p = argparse.ArgumentParser(prog="safesewer_analytics")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("demo", help="run on SIMULATED data, no backend needed")
    d.add_argument("--scenario", choices=SCENARIOS + ("all",), default="all")
    d.add_argument("--seed", type=int, default=7)
    d.add_argument("--out", default="output")
    d.add_argument("--csv", action="store_true", help="also write the simulated readings as CSV")
    d.add_argument("--ignore-rain", action="store_true", help="replay rain but do NOT give it to DRP (to show why it matters)")
    d.add_argument("--rain", default=None, help="replay real hourly rain, e.g. data/pune_rain_2025_jun_sep.json")
    l = sub.add_parser("live", help="fetch from backend, compute, optionally post")
    l.add_argument("--api", required=True)
    l.add_argument("--post", action="store_true")
    l.add_argument("--key", default=None, help="API key header if the backend needs one")
    l.add_argument("--every", type=float, default=0, help="repeat every N minutes")
    l.add_argument("--manholes", nargs="*")
    a = p.parse_args()
    if a.cmd == "demo":
        for sc in (SCENARIOS if a.scenario == "all" else (a.scenario,)):
            a.scenario = sc
            cmd_demo(a)
            print("-" * 70)
    else:
        cmd_live(a)


if __name__ == "__main__":
    main()
