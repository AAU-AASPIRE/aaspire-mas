"""The demo's questions asked of the simulated lab line, with the real agents: how many shuttles, which extra module helps,
what it costs to have one stoppering module, and what happens when one is unplugged, comes back, or a new one joins
during a batch. The numbers of aaspire-internal/docs/demo-script.md come from here.

    python studies/demo_scenarios.py [seeds=8] [workers=8] [--only "5 shuttles"] [--json out.json]

Each scenario is run with the same seeds, the disturbed ones through ``aaspire_mas.baby.live`` with a person's orders given
at fixed times on the line (at up to 100 times the speed). It prints the batch time (mean, least and most over the seeds), the
difference to the line as it is, the vials an hour, and which module was busiest. A run that says "not finished after ... s of
computing" had too little of the processor, it says nothing of the line: fewer workers, and nothing else beside it.
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import statistics
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

#: The lab's line as it is planned for the demo, step times as measured or set on the modules (24 Dec 2026).
MODULES = {
    "Stoppering": {"kind": "stoppering", "dock": [60, 360, 90], "seconds": 15.1, "spread": 0.8},
    "Capping": {"kind": "capping", "dock": [120, 840, 0], "seconds": 9.4, "spread": 0.45},
    "Filling": {"kind": "filling", "dock": [360, 900, 0], "seconds": 10.8, "spread": 0.6},
    "Inspection": {"kind": "inspection", "dock": [600, 360, -90], "seconds": 2.14, "spread": 0.23},
    "Stoppering 2": {"kind": "stoppering", "dock": [660, 600, -90], "seconds": 15.1, "spread": 0.8}}
FREE = [60, 600, 90]                              # the dock no module has
NETWORK = {"answers": [0.0135, 0.076], "orders": [0.0004, 0.0013], "think": [0.012, 0.03], "loss": 0}
UNPLUGGED, BACK = 80, 140                         # s into the batch

ONE = ("Stoppering", "Capping", "Filling", "Inspection")


def line(modules=tuple(MODULES), shuttles: int = 3, vials: int = 12, extra: str | None = None) -> dict:
    chosen = [{"id": name, **copy.deepcopy(MODULES[name])} for name in modules]
    if extra:
        chosen.append(another(extra))
    return {"modules": chosen, "recipe": ["filling", "stoppering", "capping", "inspection"], "shuttles": shuttles, "vials": vials,
            "load": 2, "unload": 2, "network": NETWORK}


def slower(given: dict, kind: str, seconds: float) -> dict:
    return {**given, "modules": [{**m, "seconds": seconds} if m["kind"] == kind else m for m in given["modules"]]}


def another(name: str) -> dict:
    return {"id": f"{name} 3" if name == "Stoppering" else f"{name} 2", **MODULES[name], "dock": FREE}


def unplug(name: str, back: bool = True) -> list:
    orders = [(UNPLUGGED, {"do": "unplug", "id": name})]
    if back:
        orders += [(BACK, {"do": "plug", "id": name, "dock": MODULES[name]["dock"]}),
                   (waits(name), {"do": "reset", "id": name})]
    return orders


def waits(name: str):
    return lambda row: any(m["id"] == name and m["state"] == "reset" for m in row.get("modules", []))


SCENARIOS = {
    # what to do with the line, before it is built
    "as it is: 2 stoppering, 3 shuttles": (line(), ()),
    **{f"{n} shuttles": (line(shuttles=n), ()) for n in (1, 2, 4, 5, 6)},
    "one stoppering, 3 shuttles": (line(ONE), ()),
    "one stoppering, 4 shuttles": (line(ONE, 4), ()),
    "one stoppering, 5 shuttles": (line(ONE, 5), ()),
    "a second filling, 3 shuttles": (line(extra="Filling"), ()),
    "a second filling, 5 shuttles": (line(shuttles=5, extra="Filling"), ()),
    "a second capping, 5 shuttles": (line(shuttles=5, extra="Capping"), ()),
    "a third stoppering, 5 shuttles": (line(shuttles=5, extra="Stoppering"), ()),
    # the lab has three shuttles: how long a stoppering has to take for one module less to show
    "stoppering takes 30 s: two modules": (slower(line(), "stoppering", 30), ()),
    "stoppering takes 30 s: one module": (slower(line(ONE), "stoppering", 30), ()),
    # what happens to it while it runs
    "Stoppering unplugged, stays away": (line(), unplug("Stoppering", back=False)),
    "Stoppering unplugged, back after 1 min": (line(), unplug("Stoppering")),
    "stoppering takes 30 s: one of two unplugged": (slower(line(), "stoppering", 30), unplug("Stoppering", back=False)),
    "4 shuttles, Stoppering unplugged, stays away": (line(shuttles=4), unplug("Stoppering", back=False)),
    "5 shuttles, Stoppering unplugged, stays away": (line(shuttles=5), unplug("Stoppering", back=False)),
    "5 shuttles, Stoppering unplugged, back after 1 min": (line(shuttles=5), unplug("Stoppering")),
    "the only stoppering unplugged, back after 1 min": (line(ONE), unplug("Stoppering")),
    "the only filling unplugged, back after 1 min": (line(), unplug("Filling")),
    "one stoppering, a second joins at 80 s": (line(ONE), [
        (UNPLUGGED, {"do": "add", "module": {"id": "Stoppering 2", **MODULES["Stoppering 2"]}}),
        (waits("Stoppering 2"), {"do": "reset", "id": "Stoppering 2"})]),
}


def run(job) -> dict:
    name, seed = job
    given, orders = SCENARIOS[name]
    program = [sys.executable, "-m", "aaspire_mas.baby.simulate", str(seed)]
    if not orders:                                # the same run, without keeping to a clock
        done = subprocess.run(program, input=json.dumps(given), text=True, capture_output=True, cwd=Path(__file__).parents[1])
        found = json.loads(done.stdout) if done.stdout else {"ok": False, "why": done.stderr[-200:]}
        return {"scenario": name, "seed": seed, "orders left": 0, **found}
    process = subprocess.Popen([*program, "live"], text=True,
                               cwd=Path(__file__).parents[1], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def say(what) -> None:
        process.stdin.write(json.dumps(what) + "\n")
        process.stdin.flush()
    say({**given, "live": {"speed": 100}})
    todo, row = list(orders), {}
    for text in process.stdout:
        row = json.loads(text)
        while todo and (todo[0][0](row) if callable(todo[0][0]) else row.get("t", -1) >= todo[0][0]):
            say(todo.pop(0)[1])
    process.stdin.close()
    process.wait(20)
    return {"scenario": name, "seed": seed, "orders left": len(todo), **row.get("result", {"ok": False, "why": "it ended early"})}


def table(rows: list[dict]) -> list[dict]:
    base = {r["seed"]: r["span"] for r in rows if r["scenario"] == next(iter(SCENARIOS)) and r["ok"]}
    found = []
    for name, (given, _) in SCENARIOS.items():
        mine = [r for r in rows if r["scenario"] == name]
        if not mine:
            continue
        good = [r for r in mine if r["ok"] and not r["orders left"]]
        if not good:
            found.append({"scenario": name, "runs": f"0/{len(mine)}", "why": mine[0].get("why", "")})
            continue
        spans = [r["span"] for r in good]
        busy = {m["id"]: statistics.mean(next(x["used"] for x in r["modules"] if x["id"] == m["id"]) for r in good)
                for m in good[0]["modules"]}
        most = max(busy, key=busy.get)
        found.append({"scenario": name, "runs": f"{len(good)}/{len(mine)}", "mean": statistics.mean(spans), "least": min(spans),
                      "most": max(spans), "more": statistics.mean(r["span"] - base[r["seed"]] for r in good if r["seed"] in base),
                      "an hour": 3600 * given["vials"] / statistics.mean(spans), "busiest": f"{most} {busy[most]:.0%}",
                      "given up": sum(r["givenUp"] for r in good), "collisions": sum(r["agents"]["collisions"] for r in good)})
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("seeds", nargs="?", type=int, default=8)
    parser.add_argument("workers", nargs="?", type=int, default=8)
    parser.add_argument("--only", default="", help="the scenarios whose name matches this (a regular expression; the line as it is runs in any case)")
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    names = [name for i, name in enumerate(SCENARIOS) if i == 0 or re.search(args.only, name)]
    with ThreadPoolExecutor(args.workers) as pool:
        rows = list(pool.map(run, [(name, seed) for seed in range(1, args.seeds + 1) for name in names]))
    found = table(rows)
    print(f"{'scenario':50} runs   batch s (least-most)   to as it is  vials/h  busiest")
    for f in found:
        print(f"{f['scenario']:50} {f['runs']:5} " + (f"{f['mean']:6.0f} ({f['least']:.0f}-{f['most']:.0f})".ljust(23) +
              f"{f['more']:+8.0f} s {f['an hour']:8.0f}  {f['busiest']}" + (f"  given up {f['given up']}" if f["given up"] else "") +
              (f"  COLLISIONS {f['collisions']}" if f["collisions"] else "") if "mean" in f else f["why"]))
    if args.json:
        args.json.write_text(json.dumps({"table": found, "runs": [{k: v for k, v in r.items() if k != "log"} for r in rows]}, indent=1),
                             encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
