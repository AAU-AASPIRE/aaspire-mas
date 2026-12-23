"""A line tried on the agents' own code: these agents on planar-controller's simulated table, in simulated time.
The web UI's simulation asks for it through the gateway (``POST /simulate/check``), to check a line it found with
its own, simplified model. Nothing real moves, and nothing reaches the line's router.

    {"modules": [{"id": "Filling", "kind": "filling", "dock": [360, 900, 0], "seconds": 10.8, "spread": 0.6}, ...],
     "recipe": ["filling", "stoppering", "capping", "inspection"],
     "shuttles": 3, "vials": 12, "load": 2, "unload": 2, "runs": 3}

``dock``: where a shuttle stands at the module, mm and degrees of the 3 by 4 table; ``seconds``, ``spread``: its step's
mean and standard deviation. Each run is a process of its own (the scenario replaces what the line is made of) and is
ended after ``WALL`` seconds: where shuttles get in each other's way for good, simulated time hardly goes on.

    python -m aaspire_mas.baby.check 1 < line.json                # one run, with the random numbers of seed 1
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import math
import os
import random
import sys
from typing import AsyncIterator

SKILLS = {"filling": "Fill", "stoppering": "Stopper", "capping": "Cap", "inspection": "Inspect"}
COLUMNS, ROWS, TILE = 3, 4, 240
ENDS = {"Infeed": (120, 120, None), "Outfeed": (600, 120, None)}
RUNS = 3
WALL = 75.0
VIAL_S = 60.0                         # simulated seconds a vial has, before the line counts as stuck


def problem(line) -> str:
    """Why a line cannot be tried; empty when it can."""
    def number(value, least, most) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and least <= value <= most

    if not isinstance(line, dict):
        return "no line given"
    modules, recipe = line.get("modules"), line.get("recipe")
    if not isinstance(modules, list) or not 1 <= len(modules) <= 6 or not all(isinstance(m, dict) for m in modules):
        return "a line has one to six modules"
    for m in modules:
        dock = m.get("dock")
        if m.get("kind") not in SKILLS or not isinstance(m.get("id"), str) or not 0 < len(m["id"]) <= 40:
            return f"every module has an id and a kind ({', '.join(SKILLS)})"
        if not isinstance(dock, list) or len(dock) != 3 or not (
                number(dock[0], 0, COLUMNS * TILE) and number(dock[1], 0, ROWS * TILE) and number(dock[2], -180, 180)):
            return f"{m['id']}: its dock is not on the table"
        if not number(m.get("seconds"), 0.1, 600) or not number(m.get("spread", 0), 0, 100):
            return f"{m['id']}: its step takes 0.1 to 600 s"
    if len({m["id"].lower() for m in modules}) < len(modules):
        return "two modules have the same id"
    if not isinstance(recipe, list) or not recipe or not all(isinstance(k, str) for k in recipe) or len(set(recipe)) < len(recipe):
        return "the vial has no steps, or one twice"
    if missing := [str(k) for k in recipe if k not in {m["kind"] for m in modules}]:
        return f"no module does {', '.join(missing)}"
    for name, least, most in (("shuttles", 1, 7), ("vials", 1, 50), ("runs", 1, 5)):
        value = line.get(name, RUNS if name == "runs" else None)
        if not isinstance(value, int) or not number(value, least, most):
            return f"{name}: {least} to {most}"
    if not all(number(line.get(name, 2), 0, 60) for name in ("load", "unload")):
        return "loading and unloading take 0 to 60 s"
    return ""


def one(line: dict, seed: int) -> dict:
    """One run: ``span`` the batch's simulated seconds, or ``why`` it did not come to its end."""
    logging.disable(logging.WARNING)
    from aaspire_mas import Runtime, SimClock, run
    from aaspire_mas.trace import MemoryTracer

    from . import Skill, Step, order, planar_port, planned_bench, planned_line  # noqa: F401  (planar_port finds planar)
    from planar.autolayout import lay_out
    from planar.layout import Layout

    random.seed(seed)
    modules, shuttles, units = line["modules"], line["shuttles"], line["vials"]
    load, unload = line.get("load", 2), line.get("unload", 2)
    laid = lay_out(Layout(COLUMNS, ROWS, frozenset()), {**ENDS, **{m["id"]: tuple(m["dock"]) for m in modules}}, shuttles)
    if laid.left_out:
        return {"ok": False, "why": "; ".join(f"{name}: {why}" for name, why in laid.left_out.items())}

    agent_of = {m["id"]: m["id"].lower().replace(" ", "-") for m in modules}
    planned_line.routes = lambda table: laid.spec
    planned_line.AGENTS = {agent: station for station, agent in agent_of.items()}
    planned_line.LAB_SKILLS = {agent_of[m["id"]]: [Skill(SKILLS[m["kind"]], m["seconds"])] for m in modules}
    planned_line.MODULES = {**planned_line.AGENTS, "infeed": "Loading", "outfeed": "Unloading"}

    def vary(name: str, agent, spread: float) -> None:
        """The steps' times vary as the modules' do; what the agent quotes stays the mean."""
        plain, rng = agent.execute, random.Random(f"{name} {seed}")

        async def execute(skill):
            return await plain(dataclasses.replace(skill, duration=max(0.3 * skill.duration, rng.gauss(skill.duration, spread))))
        agent.execute = execute

    async def scenario() -> dict:
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await planned_line.start_planned("check", shuttles, planned_bench.driver_for("check", shuttles, 1.0))
            quickest = {k: min(m["seconds"] for m in modules if m["kind"] == k) for k in line["recipe"]}
            names = ["load", *line["recipe"], "unload"]
            does = {"load": ("Load", load), "unload": ("Unload", unload), **{k: (SKILLS[k], s) for k, s in quickest.items()}}
            steps = [Step(name, *does[name], tuple(names[max(0, i - 1):i])) for i, name in enumerate(names)]
            spreads = {agent_of[m["id"]]: m.get("spread", 0) for m in modules}
            for name, agent in planned.line.resources.items():
                for skill, seconds in (("Load", load), ("Unload", unload)):
                    if skill in agent.skills:
                        agent.skills[skill].duration = seconds
                if spreads.get(name):
                    vary(name, agent, spreads[name])
            began = runtime.clock.now()
            batch = await order(planned.line, units, wip=shuttles, steps=steps, settings=planned.settings)
            try:
                await asyncio.wait_for(batch.done.wait(), VIAL_S * units)
            except asyncio.TimeoutError:
                pass
            done = sum(unit.complete for unit in batch.units)
            if done < units:
                return {"ok": False, "why": f"the agents' line got stuck: {done} of {units} vials done"}
            return {"ok": True, "span": max(step.end for unit in batch.units for step in unit.history) - began}
    return run(scenario(), SimClock())


async def runs(line: dict, wall: float = WALL) -> AsyncIterator[dict]:
    """The line's runs at the same time, each as it ends."""
    text = json.dumps(line).encode()

    async def alone(seed: int) -> dict:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", __name__, str(seed), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(process.communicate(text), wall)
        except asyncio.TimeoutError:
            return {"ok": False, "seed": seed, "why": "the shuttles were still in each other's way when the time for a check was up"}
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if process.returncode:
            return {"ok": False, "seed": seed, "why": (err.decode(errors="replace").strip().splitlines() or ["the run broke off"])[-1][:300]}
        return {**json.loads(out), "seed": seed}

    tasks = [asyncio.create_task(alone(seed)) for seed in range(1, line.get("runs", RUNS) + 1)]
    try:
        for ended in asyncio.as_completed(tasks):
            yield await ended
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if hasattr(os, "nice"):
        os.nice(10)                       # the line's own agents go first
    line = json.load(sys.stdin)
    if why := problem(line):
        print(why, file=sys.stderr)
        return 2
    print(json.dumps(one(line, int(argv[0]) if argv else 1)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
