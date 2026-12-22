#!/usr/bin/env python3
"""Seria przebiegów FireNet bez okien (wszystkie procesy w tle) i zbiorcze wyniki do sprawozdania.

Każdy przebieg to pełna sieć: proces środowiska, bramy i węzłów komunikujących się przez UDP,
z własnym katalogiem wyników i własną pulą portów, więc kilka przebiegów może iść równolegle.
"""
import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from firenet import common as C
from firenet import launcher

OUT = C.ROOT / "wyniki"

NO_ALERT = {"soft_temp_delta": 1e9, "soft_co": 1e9}

EXPERIMENTS = {
    # porównanie strategii próbkowania przy pożarze
    "tryby": {
        "duration": 1500.0, "scale": 20.0, "seeds": range(1, 9),
        "variants": {
            "adaptacyjny (60 s / 10 s)": {"node": {}},
            "stały 60 s": {"node": dict(NO_ALERT)},
            "stały 10 s": {"node": dict(NO_ALERT, period=10.0)},
        },
    },
    # wpływ potwierdzania alarmu na fałszywe alarmy (bez pożaru)
    "falszywe": {
        "duration": 7200.0, "scale": 40.0, "seeds": range(1, 7),
        "variants": {
            "potwierdzenie 1 pomiarem": {"node": {"confirm_samples": 1}, "fire": {"auto_ignite_at": None}},
            "potwierdzenie 2 pomiarami": {"node": {"confirm_samples": 2}, "fire": {"auto_ignite_at": None}},
        },
    },
    # gęstość sieci
    "gestosc": {
        "duration": 1500.0, "scale": 20.0, "seeds": range(1, 7),
        "variants": {f"{n} węzłów": {"n_nodes": n} for n in (6, 9, 12)},
    },
}


def run_one(exp, variant, seed, spec, port):
    overrides = {k: v for k, v in spec.items() if k != "n_nodes"}
    overrides = C.deep_merge({"time_scale": EXPERIMENTS[exp]["scale"], "base_port": port,
                              "fire": {"auto_ignite_at": 120.0}}, overrides)
    n_nodes = spec.get("n_nodes", 8)
    slug = "".join(ch if ch.isalnum() else "_" for ch in variant)
    run_dir = OUT / "przebiegi" / exp / f"{slug}_s{seed}"
    if run_dir.exists():
        shutil.rmtree(run_dir)
    (run_dir / "logs").mkdir(parents=True)
    cfg = C.make_scenario(n_nodes, seed, overrides, start_delay=2.0)
    scen_file = run_dir / "scenario.json"
    C.save_scenario(cfg, scen_file)
    env = dict(os.environ, FIRENET_HEADLESS="1", FIRENET_RUN_DIR=str(run_dir), PYTHONUNBUFFERED="1")
    procs = []
    for name, _, sargs, _ in launcher.process_list(cfg):
        out = open(run_dir / "logs" / f"{name}.out", "w", encoding="utf-8")
        procs.append(subprocess.Popen(launcher.cmd_for(sargs) + ["--scenario", str(scen_file)], cwd=C.ROOT,
                                      env=env, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL))
    time.sleep(2.0 + EXPERIMENTS[exp]["duration"] / cfg["time_scale"])
    launcher.shutdown_all(cfg)
    for p in procs:
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
    return collect(run_dir, exp, variant, seed, cfg)


def collect(run_dir, exp, variant, seed, cfg):
    sink = json.loads((run_dir / "brama_podsumowanie.json").read_text(encoding="utf-8"))
    envs = json.loads((run_dir / "srodowisko_podsumowanie.json").read_text(encoding="utf-8"))
    stats = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((run_dir / "logs").glob("*_stat.json"))]
    ign = envs["ignition_time"]
    after = [a["t"] for a in sink["alarm_onsets"] if ign is not None and a["t"] >= ign]
    powers = [s["energy_used"] / s["end_time"] * 1e3 for s in stats if s["end_time"] > 0]
    return {
        "exp": exp, "variant": variant, "seed": seed, "n_nodes": len(cfg["nodes"]),
        "detection_delay": (min(after) - ign) if after else None,
        "false_alarms": sum(1 for a in sink["alarm_onsets"] if ign is None or a["t"] < ign),
        "pdr": sink["pdr"], "latency": sink["mean_latency"],
        "mean_power_mw": statistics.mean(powers) if powers else None,
        "max_power_mw": max(powers) if powers else None,
        "energy_used_j": sum(s["energy_used"] for s in stats),
        "retx": sum(s["retx"] for s in stats), "dropped": sum(s["dropped"] for s in stats),
        "destroyed": len(envs["destroyed_nodes"]), "area_ha": envs["affected_area_ha"],
        "ignition_point": envs["ignition_point"],
        "duration": EXPERIMENTS[exp]["duration"],
    }


def summarize(rows):
    out = {}
    for r in rows:
        out.setdefault(r["exp"], {}).setdefault(r["variant"], []).append(r)
    table = {}
    for exp, variants in out.items():
        table[exp] = {}
        for v, rs in variants.items():
            det = [r["detection_delay"] for r in rs if r["detection_delay"] is not None]

            def m(key):
                vals = [r[key] for r in rs if r[key] is not None]
                return statistics.mean(vals) if vals else None

            table[exp][v] = {
                "runs": len(rs), "detected": len(det),
                "detection_mean": statistics.mean(det) if det else None,
                "detection_std": statistics.stdev(det) if len(det) > 1 else 0.0,
                "detection_min": min(det) if det else None, "detection_max": max(det) if det else None,
                "pdr": m("pdr"), "latency": m("latency"), "power_mw": m("mean_power_mw"),
                "max_power_mw": m("max_power_mw"), "false_alarms_per_h":
                    sum(r["false_alarms"] for r in rs) / (len(rs) * rs[0]["duration"] / 3600.0),
                "destroyed": m("destroyed"), "retx": m("retx"),
            }
    return table


def main():
    ap = argparse.ArgumentParser(description="FireNet - seria eksperymentów bez okien")
    ap.add_argument("--eksperymenty", nargs="*", default=list(EXPERIMENTS))
    ap.add_argument("--rownolegle", type=int, default=6)
    args = ap.parse_args()
    jobs = []
    for exp in args.eksperymenty:
        for variant, spec in EXPERIMENTS[exp]["variants"].items():
            for seed in EXPERIMENTS[exp]["seeds"]:
                jobs.append((exp, variant, seed, spec))
    print(f"{len(jobs)} przebiegów, równolegle {args.rownolegle}")
    rows = []
    t0 = time.time()
    with ThreadPoolExecutor(args.rownolegle) as pool:
        futures = [pool.submit(run_one, exp, v, s, spec, 48000 + 100 * i)
                   for i, (exp, v, s, spec) in enumerate(jobs)]
        for f in futures:
            r = f.result()
            rows.append(r)
            det = f"{r['detection_delay']:.0f} s" if r["detection_delay"] is not None else "-"
            print(f"[{time.time() - t0:6.0f} s] {r['exp']:9s} {r['variant']:28s} seed {r['seed']}: "
                  f"wykrycie {det}, PDR {r['pdr']:.3f}, moc {r['mean_power_mw']:.3f} mW, "
                  f"fałszywe {r['false_alarms']}", flush=True)
    OUT.mkdir(exist_ok=True)
    old = OUT / "wyniki.json"
    if old.exists():
        prev = [r for r in json.loads(old.read_text(encoding="utf-8"))["przebiegi"]
                if r["exp"] not in args.eksperymenty]
        rows = prev + rows
    data = {"przebiegi": rows, "podsumowanie": summarize(rows)}
    old.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(data["podsumowanie"], indent=2, ensure_ascii=False))


if __name__ == "__main__":
    sys.exit(main())
