"""A line of the web UI's simulation run on the agents' own code: the product agents, a resource agent for each module
and the table's transport agent of this package, with planar-controller's planner on its simulated table, in simulated
time. Nothing real moves, and nothing reaches the line's router. ``aaspire_mas.simulation`` serves it to the page.

    {"modules": [{"id": "Filling", "kind": "filling", "dock": [360, 900, 0], "seconds": 10.8, "spread": 0.6,
                  "faultEvery": 0, "repair": 60}, ...],
     "recipe": ["filling", "stoppering", "capping", "inspection"], "shuttles": 3, "vials": 12, "load": 2, "unload": 2,
     "reject": 0, "short": 0, "policy": "earliest-finish", "rule": "state", "lookAhead": 0,
     "motion": {"speed": 500, "accel": 2000, "turnSpeed": 3, "turnAccel": 10, "overhead": 0.1},
     "network": {"answers": [0.0135, 0.076], "orders": [0.0004, 0.0013], "think": [0.012, 0.03], "loss": 0}}

``dock``: where a shuttle stands at the module, mm and degrees of the 3 by 4 table; ``seconds``, ``spread``: its step's
mean and standard deviation; ``faultEvery``: its module aborts before a step once in so many (0: never) and is recovered
by a person after ``repair`` s; ``times``: a measured run's step times, taken in turn instead; ``reject``: the share of
vials the inspection does not pass; ``short``: the share of fills (top-ups too) that come out 7 to 40 % short: the vial is
topped up, twice at most, then rejected (``line.judged``). ``stock``: what the modules of a kind keep of what their steps
use up, by kind, {"capacity": 7, "low": 2} (none given: it never runs out), and ``refill``: who refills it, bidding for each
refill (``protocols.refill``): {"by": [{"id": "Operator", "reach": 120, "service": 20, "price": 60}], "ahead": true} (``reach``:
the median s until they are at the line; ``price``: of a trip, in s of a module standing still; ``ahead`` false: called at the
low mark only). ``motion``: mm and rad; ``overhead``: what a move takes on the table beyond its
motion (0.1 s: fitted to the real run of 22 Dec 2026). ``network``: how long messages take, [median, 95th percentile] in
s (``answers``: a question to every agent, and each answer; ``orders``: one agent to another; ``think``: a plan made),
and the share lost. Simulated time stands still while the agents compute, so their thinking is in ``think`` only.

What the simulation adds to the agents' code is here: step times that vary, faults, verdicts, delays, the overhead.
The same line and seed give the same run.

    python -m aaspire_mas.baby.simulate 1 < line.json             # one run, with the random numbers of seed 1
    python -m aaspire_mas.baby.simulate 1 log < line.json         # with everything that happened in it
    python -m aaspire_mas.baby.simulate 1 live                    # while somebody watches: ``live``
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
import time
from types import SimpleNamespace

from ..protocols.fill import TOP_UP, WEIGHT, Fill, of_product

FILL = Fill(2.0, 1.9, 2.1)            # what the simulated product asks of its fill: 2 mL, 0.1 g off at most (aas-model's Vial2mL)
FLOW = 1.0                            # mL/s (aseptic-line's filling.yaml)
SKILLS = {"filling": "Fill", "stoppering": "Stopper", "capping": "Cap", "inspection": "Inspect"}
STOCK = {"filling": "Doses", "stoppering": "Stoppers", "capping": "Caps", "inspection": "Images"}
COLUMNS, ROWS, TILE = 3, 4, 240
ENDS = {"Infeed": (120, 120, None), "Outfeed": (600, 120, None)}
REJECT = (600, 840, None)              # KUKA5's corner: where a vial that did not pass goes
MOTION = {"speed": 500, "accel": 2000, "turnSpeed": 3, "turnAccel": 10, "overhead": 0.1}
NETWORK = {"answers": [0.0, 0.0], "orders": [0.0, 0.0], "think": [0.0, 0.0], "loss": 0.0}
REFILLER = {"reach": 120.0, "service": 20.0, "price": 60.0}
POLICIES = ("earliest-finish", "nearest", "fastest", "least-loaded")
RULES = ("state", "fifo")
STILL_S = 180.0                       # simulated seconds in which no vial gets on (repairs aside): the line is stuck
START = 1.8e9                         # when the simulated clock begins: always the same, so that a seed gives one run


def wall_for(line: dict) -> float:
    """The computing a run may take, s: where shuttles get in each other's way for good, simulated time hardly goes on."""
    return 45.0 + 2.0 * line["vials"]


def problem(line, repeats: bool = False) -> str:
    """Why a line cannot be run; empty when it can. ``repeats``: a vial may have a step more than once (not on these agents, who
    know a step by its kind; the lab's scheduler goes by the product's process graph)."""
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
        if not number(m.get("faultEvery", 0), 0, 10_000) or not number(m.get("repair", 60), 1, 3600):
            return f"{m['id']}: a fault every 0 to 10000 vials, repaired in 1 to 3600 s"
        if m.get("source") not in (None, "shadow", "real"):
            return f"{m['id']}: its source is shadow or real, or it has none: it is simulated"
        times = m.get("times", [])
        if not isinstance(times, list) or len(times) > 200 or not all(number(t, 0.1, 600) for t in times):
            return f"{m['id']}: times: up to 200 of 0.1 to 600 s"
    if len({_agent(m["id"]) for m in modules} | {"infeed", "outfeed", "reject", "transport"}) < len(modules) + 4:
        return "two modules have the same id, or one that of a part of the table"
    if not isinstance(recipe, list) or not recipe or not all(isinstance(k, str) for k in recipe) or len(recipe) > 20:
        return "the vial has no steps, or more than 20"
    if not repeats and (twice := sorted({k for k in recipe if recipe.count(k) > 1})):
        return f"the vial has a step twice ({', '.join(twice)}), which the simulated agents do not make yet"
    if missing := [str(k) for k in recipe if k not in {m["kind"] for m in modules}]:
        return f"no module does {', '.join(missing)}"
    for name, least, most in (("shuttles", 1, 7), ("vials", 1, 200), ("lookAhead", 0, 3)):
        value = line.get(name, 0 if name == "lookAhead" else None)
        if not isinstance(value, int) or not number(value, least, most):
            return f"{name}: {least} to {most}"
    if not all(number(line.get(name, 2), 0, 60) for name in ("load", "unload")):
        return "loading and unloading take 0 to 60 s"
    if not number(line.get("reject", 0), 0, 1) or not number(line.get("short", 0), 0, 1):
        return "reject and short: a share, 0 to 1"
    if line.get("policy", POLICIES[0]) not in POLICIES or line.get("rule", RULES[0]) not in RULES:
        return f"policy: {', '.join(POLICIES)}; rule: {', '.join(RULES)}"
    stock, refill = line.get("stock", {}), line.get("refill", {})
    if not isinstance(stock, dict) or any(k not in SKILLS or not isinstance(s, dict) for k, s in stock.items()):
        return "stock: by the modules' kind, {capacity, low}"
    for kind, s in stock.items():
        if not all(isinstance(s.get(k, 0), int) for k in ("capacity", "low")) or not number(s.get("capacity"), 1, 1000) or \
                not number(s.get("low", 0), 0, s["capacity"] - 1):
            return f"the stock of {kind}: a capacity of 1 to 1000, and a low mark below it"
    if not isinstance(refill, dict) or not isinstance(refill.get("by", []), list) or not isinstance(refill.get("ahead", True), bool):
        return "refill: {by, ahead}"
    helpers = refill.get("by", [])
    if len(helpers) > 4 or not all(isinstance(h, dict) and isinstance(h.get("id"), str) and 0 < len(h["id"]) <= 40 for h in helpers):
        return "up to four who refill, each with an id"
    if len({_agent(h["id"]) for h in helpers} | {_agent(m["id"]) for m in modules} | {"infeed", "outfeed", "reject", "transport"}) < \
            len(helpers) + len(modules) + 4:
        return "one who refills has the id of another, or of a part of the line"
    for h in helpers:
        if not number(h.get("reach", 120), 1, 3600) or not number(h.get("service", 20), 1, 600) or not number(h.get("price", 60), 0, 3600):
            return f"{h['id']}: there in 1 to 3600 s, 1 to 600 s at a module, at a price of 0 to 3600"
    motion, network = line.get("motion", {}), line.get("network", {})
    if not isinstance(motion, dict) or not isinstance(network, dict):
        return "motion and network are objects"
    limits = {"speed": (10, 5000), "accel": (10, 50_000), "turnSpeed": (0.1, 50), "turnAccel": (0.1, 500), "overhead": (0, 5)}
    if any(k not in limits or not number(v, *limits[k]) for k, v in motion.items()):
        return f"motion: {', '.join(limits)}, within what the table can"
    for name, value in network.items():
        if name == "loss":
            if not number(value, 0, 0.5):
                return "network: a loss of 0 to 0.5"
        elif name not in NETWORK or not isinstance(value, list) or len(value) != 2 or not all(number(v, 0, 10) for v in value):
            return "network: answers, orders and think, each [median, 95th percentile] in s"
    return ""


def _agent(module_id: str) -> str:
    return module_id.lower().replace(" ", "-")


def skill_of(m: dict):
    """What a module of the line does, for its agent."""
    from .resource import Skill
    dose = {"volume": FILL.volume, "flow": FLOW} if m["kind"] == "filling" else {}
    return Skill(SKILLS[m["kind"]], m["seconds"], **dose)


def keep(agent, m: dict, line: dict) -> None:
    """A module's stock, and how it asks for refills, as the line says."""
    from ..protocols.refill import Asks
    from ..protocols.stock import Stock
    if (kept := line.get("stock", {}).get(m["kind"])) is not None:
        agent.stocks = {STOCK[m["kind"]]: Stock(STOCK[m["kind"]], kept["capacity"], low=kept.get("low", 0))}
        if line.get("refill", {}).get("by"):
            agent.asks = Asks(ahead=line["refill"].get("ahead", True))


def delay(rng: random.Random, spec) -> float:
    """A delay with this median and 95th percentile (log-normal: never negative, sometimes long)."""
    median, p95 = spec
    if median <= 0:
        return 0.0
    return median if p95 <= median else median * math.exp(rng.gauss(0, 1) * math.log(p95 / median) / 1.645)


def _transport(network: dict, rng: random.Random):
    """The in-process transport with a network's delays and losses, once ``on``. What one agent gets under one key comes
    in the order it was sent, as over Zenoh; an event published is late too, but not lost."""
    from aaspire_mas.keyexpr import intersects
    from aaspire_mas.transport.inprocess import InProcessTransport

    class Network(InProcessTransport):
        on = False

        def __init__(self):
            super().__init__()
            self.last: dict[str, float] = {}          # by key: when its last message arrives
            self.lost: list[bytes] = []

        def _late(self, key: str, payload: bytes, attachment) -> None:
            loop = asyncio.get_running_loop()
            at = max(loop.time() + delay(rng, network["orders"]), self.last.get(key, 0.0) + 1e-6)
            self.last[key] = at
            loop.call_at(at, self._deliver, key, payload, attachment)

        async def send(self, to, payload, attachment=None, priority="message"):
            if not self.on:
                return await super().send(to, payload, attachment)
            key = self.inbox_key(to)
            if network["loss"] and rng.random() < network["loss"]:
                self.lost.append(payload)
            else:
                self._late(key, payload, attachment)
            return any(intersects(keyexpr, key) for keyexpr, _ in self._subscribers)

        async def publish(self, key, payload, keep=False, attachment=None, priority="data", history=0):
            if not self.on or keep:                   # (a state kept is read from the store, not waited for)
                return await super().publish(key, payload, keep, attachment, history=history)
            self._late(key, payload, attachment)

        async def serve(self, keyexpr, handler):
            async def late(request):
                if not self.on:
                    return await handler(request)
                lost = network["loss"] and rng.random() < 2 * network["loss"]        # the question, or its answer
                await asyncio.sleep(delay(rng, network["answers"]))
                answer = await handler(request)
                await asyncio.sleep(3600 if lost else delay(rng, network["answers"]))    # (its asker gives up first)
                return answer
            return await super().serve(keyexpr, late)
    return Network()


def _driver(layout, poses: dict, motion: dict):
    """planar's simulated table, on which each move takes ``overhead`` s more than its motion, standing first, as on the
    real one; ``log``: every move, [xbot, t0, t1, from, to, rz before, rz after, (corner, radius) or None] (s, m, rad)."""
    from planar.sim_driver import SimDriver

    class Table(SimDriver):
        def __init__(self):
            super().__init__(layout, poses, turn_speed=motion["turnSpeed"], turn_accel=motion["turnAccel"])
            self.log: list[list] = []

        def _began(self, xid, seconds):
            xb = self.xbots[xid]
            if xb.motion:                             # (none: stopped at once for one in its way)
                kind, start, target, t0, total, *rest = xb.motion
                xb.motion = (kind, start, target, t0 + motion["overhead"], total, *rest)
                a, b, h, g, corner = (xb.x, xb.y), (xb.x, xb.y), xb.rz, xb.rz, None
                if kind == "move":
                    b = target
                elif kind == "blend":
                    b, corner = target.end, (target.corner, target.radius)
                else:
                    g = target
                self.log.append([xid, t0, t0 + motion["overhead"] + total, a, b, h, g, corner])
            return seconds + motion["overhead"]

        def move(self, xid, x, y, speed, accel):
            return self._began(xid, super().move(xid, x, y, speed, accel))

        def move_blended(self, xid, path, speed, accel):
            return self._began(xid, super().move_blended(xid, path, speed, accel))

        def rotate(self, xid, rz):
            return self._began(xid, super().rotate(xid, rz))

        def stop(self, xid=0):
            for k, xb in self.xbots.items():
                if xid in (0, k) and xb.motion:
                    mine = next(m for m in reversed(self.log) if m[0] == k)
                    mine[2], mine[4] = self.now, (xb.x, xb.y)
            super().stop(xid)

        def advance(self, now):
            waiting = {k: xb.motion for k, xb in self.xbots.items() if xb.motion and now < xb.motion[3]}
            for k in waiting:
                self.xbots[k].motion = None
            super().advance(now)
            for k, still in waiting.items():
                self.xbots[k].motion = still
    return Table()


def failed(seed: int, why: str) -> dict:
    """A run of which there is nothing to show."""
    return {"ok": False, "why": why, "seed": seed, "span": 0, "rate": 0, "steady": 0, "flow": 0, "exposed": 0,
            "parts": {"work": 0, "handling": 0, "move": 0, "wait": 0, "talk": 0}, "modules": [], "messages": 0}


def one(line: dict, seed: int, log: bool = False, wall: float | None = None, live=None) -> dict:
    """One run, as the page's own model gives one (engine/run.ts, ``RunResult``): ``ok`` or ``why`` not, the batch's
    ``span``, the vials' times, the modules' use, and with ``log`` every move, step and message. Beside it ``agents``:
    what they decided. It replaces what the planned line is made of: one line a process.

    ``live`` (``live.Live``): the run keeps pace with the wall clock, tells what happens as it goes and takes a person's
    orders; it has no ``wall`` and is not ended for standing still: the person may be about to help."""
    began_wall = time.monotonic()
    wall = wall_for(line) if wall is None else wall
    logging.disable(logging.WARNING)
    import uuid

    from aaspire_mas import Runtime, SimClock, run
    from aaspire_mas.governance import order as give_order
    from aaspire_mas.line.judged import Judged
    from aaspire_mas.protocols.modules import ABORTED, RECOVER
    from aaspire_mas.protocols.refill import Refiller
    from aaspire_mas.supervisor import PERMANENT, Child
    from aaspire_mas.trace import Chain, MemoryTracer

    from . import RecipeProduct, Settings, Skill, Step, order, planar_port, planned_line, speaking_as  # noqa: F401  (planar_port finds planar)
    from .resource import StepFailed
    from planar.autolayout import lay_out, standing
    from planar.layout import Layout

    streams = lambda name: random.Random(f"{name} {seed}")                       # noqa: E731  (each its own, whatever else differs)
    ids = streams("ids")
    uuid.uuid4 = lambda: uuid.UUID(int=ids.getrandbits(128), version=4)          # (ids break ties)
    random.seed(seed)
    # The journal is read once and thrown away: its entries as they are, not copied, hashed and chained (a third of a
    # run's computing).
    Chain.link = lambda chain, entry: entry
    modules, shuttles, vials = line["modules"], line["shuttles"], line["vials"]
    load, unload, reject, short = line.get("load", 2), line.get("unload", 2), line.get("reject", 0), line.get("short", 0)
    bin_ = bool(reject or short)                        # a vial may have to go to the reject box
    motion = {**MOTION, **line.get("motion", {})}
    network = {**NETWORK, **line.get("network", {})}
    ends = {**ENDS, **({"Reject": REJECT} if bin_ else {})}
    try:
        laid = lay_out(Layout(COLUMNS, ROWS, frozenset()), {**ends, **{m["id"]: tuple(m["dock"]) for m in modules}}, shuttles)
    except ValueError as e:                             # (planar's LineError: no room for so many, say)
        return failed(seed, str(e))
    if laid.left_out:
        return failed(seed, "; ".join(f"{name}: {why}" for name, why in laid.left_out.items()))

    module_of = {_agent(m["id"]): m for m in modules}
    helpers = {_agent(h["id"]): {**REFILLER, **h} for h in line.get("refill", {}).get("by", [])}
    names = {**{a: h["id"] for a, h in helpers.items()}, **{a: m["id"] for a, m in module_of.items()},
             "infeed": "Loading", "outfeed": "Unloading", "reject": "Rejecting", "transport": "Table"}
    planned_line.routes = lambda table: laid.spec
    planned_line.AGENTS = {**{a: m["id"] for a, m in module_of.items()}, **({"reject": "Reject"} if bin_ else {})}
    planned_line.LAB_SKILLS = {**{a: [skill_of(m)] for a, m in module_of.items()},
                               **({"reject": [Skill("Rejecting", unload)]} if bin_ else {})}
    planned_line.MODULES = {**{a: a for a in module_of}, "infeed": "Loading", "outfeed": "Unloading", "reject": "Rejecting"}
    stand = standing(laid.spec)[:shuttles]
    driver = _driver(planned_line.layout("simulated"), {k + 1: (x / 1000, y / 1000, 0.0) for k, (x, y) in enumerate(stand)}, motion)
    transport = _transport(network, streams("network"))
    faults: list[dict] = []
    thinking = streams("think")

    class Vial(Judged, RecipeProduct):
        """The line's product agent, with the AAS line's way of taking its results, and time to think."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            pickup = self.planner.pickup

            async def thought() -> float:             # (asked for between the quotes and the choice)
                await self.clock.sleep(delay(thinking, network["think"]))
                return await pickup()
            self.planner.pickup = thought

    async def scenario() -> dict:
        async with Runtime(transport, tracer=MemoryTracer()) as runtime:
            clock = runtime.clock
            planned = await planned_line.start_planned(
                "simulated", shuttles, driver, policy=line.get("policy", POLICIES[0]), rule=line.get("rule", RULES[0]),
                settings=Settings(horizon=line.get("lookAhead", 0), unattended=True),
                motion_options={"speed": motion["speed"] / 1000, "accel": motion["accel"] / 1000,
                                "turn_speed": motion["turnSpeed"], "turn_accel": motion["turnAccel"]})
            tasks: set[asyncio.Task] = set()
            stage = SimpleNamespace(
                line=line, seed=seed, log=log, clock=clock, planned=planned, runtime=runtime, driver=driver, transport=transport,
                faults=faults, away=[], cut=[], names=names, motion=motion, laid=laid, stand=stand, module_of=module_of,
                tasks=tasks, behave=None, batch=None, began=None, short_next=set(),
                helpers={})

            def behave(name: str, agent) -> None:
                """The module's steps vary, fail and judge as the line says; what the agent quotes stays the mean."""
                m, plain = module_of[name], agent.execute if live is None else live.watched(name, agent)
                times, failing, verdicts = streams(f"{name} time"), streams(f"{name} fault"), streams(f"{name} verdict")
                lights = streams(f"{name} fill")

                async def repaired():
                    await clock.sleep(m.get("repair", 60))
                    await give_order(transport, name, RECOVER, by="simulation", why="repaired")

                async def execute(skill):
                    if m.get("faultEvery") and failing.random() < 1 / m["faultEvery"]:
                        now = clock.now()
                        faults.append({"at": name, "unit": agent.doing[0], "t0": now, "t1": now + m.get("repair", 60)})
                        agent.module.fault(ABORTED, "a fault (simulated)")
                        task = asyncio.ensure_future(repaired())
                        tasks.add(task)
                        raise StepFailed(f"{m['id']} stopped for a fault")
                    seconds = m["times"][len(agent.runs) % len(m["times"])] if m.get("times") else \
                        max(0.3 * m["seconds"], times.gauss(m["seconds"], m.get("spread", 0)))
                    if skill.flow and skill.volume != FILL.volume:       # a top-up
                        seconds = max(0.3, seconds + skill.duration - m["seconds"])
                    results = await plain(dataclasses.replace(skill, duration=seconds))
                    if m["kind"] == "filling" and WEIGHT not in results:          # (a real module says its own)
                        light = lights.random() < short or name in stage.short_next
                        stage.short_next.discard(name)
                        share = 1 - lights.uniform(0.07, 0.4) if light else lights.uniform(0.99, 1.01)
                        results = {**results, WEIGHT: round(FILL.density * skill.volume * share, 3)}
                    if m["kind"] == "inspection" and reject:
                        results = {**results, "Passed": verdicts.random() >= reject}
                    return results
                agent.execute = execute

            for name, m in module_of.items():
                keep(planned.line.resources[name], m, line)
                await planned.line.resources[name].start_asking()
            for name, h in helpers.items():
                stage.helpers[name] = await planned.line.supervisor.supervise(Child(name, lambda _, n=name, h=h: speaking_as(
                    Refiller(n, h["reach"], h["service"], h["price"], varies=lambda s, r=streams(f"{n} refills"):
                             s * math.exp(r.gauss(0, 1) * math.log(1.6) / 1.645)), planned_line.aas_id(n)), PERMANENT))
            if live is not None:
                await live.prepare(stage)
            for name, agent in planned.line.resources.items():
                for skill, seconds in (("Load", load), ("Unload", unload)):
                    if skill in agent.skills:
                        agent.skills[skill].duration = seconds
                if name in module_of:
                    behave(name, agent)
                elif live is not None:
                    agent.execute = live.watched(name, agent)
            quickest = {k: min(m["seconds"] for m in modules if m["kind"] == k) for k in line["recipe"]}
            order_of = ["load", *line["recipe"], "unload"]
            does = {"load": ("Load", load), "unload": ("Unload", unload), **{k: (SKILLS[k], s) for k, s in quickest.items()}}
            steps = [Step(name, *does[name], tuple(order_of[max(0, i - 1):i]),
                          tuple(of_product(FILL)) if name == "filling" else ()) for i, name in enumerate(order_of)]

            transport.on = True
            stage.began = began = clock.now()
            stage.batch = batch = await order(planned.line, vials, wip=shuttles, steps=steps, settings=planned.settings, product=Vial)
            stage.behave = behave
            told = Told(stage)
            if live is not None:
                live.begin(stage, told)
            why, seen, since = "", None, began
            while not batch.done.is_set():
                try:
                    await asyncio.wait_for(batch.done.wait(), 1.0)
                    break
                except asyncio.TimeoutError:
                    pass
                now, on = clock.now(), [(len(u.history), u.docked_at) for u in batch.units]
                if on != seen or any(f["t1"] > now for f in faults) or any(a.trip for a in stage.helpers.values()):
                    seen, since = on, now
                if live is not None:
                    live.still(now - since)
                elif now - since > STILL_S:
                    why = "the line got stuck"
                elif time.monotonic() - began_wall > wall:
                    why = f"not finished after {wall:.0f} s of computing"
                if why:
                    break
            for task in tasks:
                task.cancel()
            found = told.result(why, clock.now())
            return found if live is None else live.end(found)
    found = run(scenario(), SimClock(START))
    return {**found, "computing": round(time.monotonic() - began_wall, 2)}


class Told:
    """What a run tells: its result (``result``), and as it goes on what is new (``live``), from the agents' journal, the
    vials' histories and the table's moves. ``run``: what ``one`` made (a namespace)."""

    def __init__(self, run):
        self.run, self.table = run, run.began - run.planned.port.t0             # (the table's clock when the batch began)
        self.seen, self.messages, self.legs = 0, 0, {}
        self.sent, self.received = {}, []
        self.decided = dict.fromkeys(("plans", "gaveWay", "switched", "late", "heldUp"), 0)

    def at(self, t: float) -> float:
        return round(t - self.run.began, 3)

    def read(self) -> None:
        """The journal's entries since the last time."""
        entries, decided = self.run.runtime.tracer.entries, self.decided
        for e in entries[self.seen:]:
            kind, event = e["kind"], e.get("event")
            if e["time"] < self.run.began:
                continue
            if kind == "sent":
                self.sent[e["message_id"]] = e
                self.messages += 1
            elif kind == "received" and self.run.log:
                self.received.append(e)
            elif kind == "decision":
                what = str(e["what"])
                decided["plans"] += what == "next step"
                decided["gaveWay"] += what.startswith("give way")
                decided["switched"] += what == "switch"
            elif kind == "event" and event == "Late":
                decided["late"] += 1
            elif kind == "table" and event == "held up":
                decided["heldUp"] += 1
            elif kind == "transport" and event == "accepted":
                self.legs.setdefault(e["agent"], []).append([e["time"], None])
            elif kind == "transport" and event in ("carried", "not carried") and self.legs.get(e["agent"]):
                self.legs[e["agent"]][-1][1] = e["time"]
        self.seen = len(entries)

    def unit(self, n: int, u) -> tuple[dict, dict]:
        """A vial as the page has one, and its steps done."""
        at, names = self.at, self.run.names
        done = {d.step: d for d in u.history if d.outcome == "done"}
        end = done.get("Rejecting") or done.get("unload")
        span = lambda d: [at(d.start), at(d.end)] if d else None                 # noqa: E731
        unit = {"n": n, "shuttle": u.shuttle or u.off_shuttle or 0, "t0": at(u.released_at or self.run.began), "t1": at(end.end) if end else None,
                "steps": [{"kind": d.step, "at": names[d.resource], "t0": at(d.start), "t1": at(d.end),
                           **({"topUp": int(d.results[TOP_UP])} if TOP_UP in d.results else {})}
                          for d in u.history if d.outcome == "done" and d.step in self.run.line["recipe"]],
                "givenUp": u.finished.is_set() and not u.complete,
                "loads": span(done.get("load")), "unloads": span(end), "rejected": bool(u.rejected)}
        if unit["givenUp"]:                              # taken off where its last leg ended
            unit["t1"] = at(max([b or self.run.clock.now() for _, b in self.legs.get(u.address, [])],
                               default=u.released_at or self.run.began))
            unit["unloads"] = unit["loads"] and [unit["t1"], unit["t1"]]
        return {k: v for k, v in unit.items() if v is not None or k == "t1"}, done

    def steps(self, agent: str, n_of: dict) -> list[dict]:
        """What a module did: its steps, its faults, and those cut off as it was unplugged."""
        at, run = self.at, self.run
        return sorted(
            [{"unit": n_of.get(r.unit, 0), "t0": at(r.start), "t1": at(r.end)} for r in run.planned.line.resources[agent].runs
             if r.outcome == "done"]
            + [{"unit": n_of.get(f["unit"], 0), "t0": at(f["t0"]), "t1": at(f["t1"]), "fault": True}
               for f in run.faults if f["at"] == agent]
            + [{"unit": n_of.get(c["unit"], 0), "t0": at(c["t0"]), "t1": at(c["t1"]), "to": at(c["to"]), "cut": True}
               for c in run.cut if c["at"] == agent],
            key=lambda s: s["t0"])

    def refills(self) -> dict:
        """Who refilled what: the trips to the line, each stay at a module (which stands still for it), and how long each module
        that keeps a stock stood without."""
        at, run = self.at, self.run
        kept = {a: run.planned.line.resources[a] for a in run.module_of}
        return {"trips": sum(bool(t["modules"]) for h in run.helpers.values() for t in h.trips),
                "stays": sorted(({"at": run.names[a], "stock": r["stock"], "by": run.names.get(r["by"], r["by"]), "t0": at(r["t0"]),
                                  "t1": at(r["t1"])} for a, agent in kept.items() for r in agent.refills), key=lambda r: r["t0"]),
                "empty": {run.names[a]: round(sum((b or run.clock.now()) - t for spans in agent.stood_empty.values() for t, b in spans), 1)
                          for a, agent in kept.items() if agent.stocks}}

    def stocks(self) -> list[dict]:
        """What each module has left now, and who comes to refill it."""
        found = []
        for agent, m in self.run.module_of.items():
            for s in self.run.planned.line.resources[agent].stock_state().values():
                coming = s.get("coming")
                found.append({"id": m["id"], "stock": s["name"], "left": s["left"], "capacity": s["capacity"], "low": s["low"],
                              **({"coming": {"by": self.run.names.get(coming["by"], coming["by"]), "at": self.at(coming["at"])}}
                                 if coming else {})})
        return found

    def n_of(self) -> dict:
        return {u.unit: n for n, u in enumerate(self.run.batch.units, 1)}

    def moves(self) -> dict[int, list]:
        found: dict[int, list] = {x: [] for x in self.run.driver.xbots}
        for xid, t0, t1, *rest in self.run.driver.log:
            found[xid].append((t0 - self.table, t1 - self.table, *rest))
        return found

    def result(self, why: str, now: float) -> dict:
        """What came of the run: see ``one``."""
        self.read()
        run, at = self.run, self.at
        line, batch, began, laid = run.line, run.batch, run.began, run.laid
        moves, legs = self.moves(), {a: [(t0, now if t1 is None else t1) for t0, t1 in found] for a, found in self.legs.items()}
        units, whole = [], []
        for n, u in enumerate(batch.units, 1):
            unit, done = self.unit(n, u)
            units.append(unit)
            if "unloads" not in unit or not u.complete:
                continue
            flow = unit["t1"] - unit["t0"]
            work = sum(s["t1"] - s["t0"] for s in unit["steps"])
            handling = sum(b - a for a, b in (unit["loads"], unit["unloads"]))
            under_way = [(a - began, b - began) for a, b in legs.get(u.address, [])]
            move = sum(max(0.0, min(t1, b) - max(t0, a)) for a, b in under_way for t0, t1, *_ in moves.get(u.shuttle or u.off_shuttle, []))
            standing = sum(b - a for a, b in under_way) - move                   # held up, or waiting for its dock
            first = max(0.0, under_way[0][0] - unit["t0"]) if under_way else 0.0     # and for a shuttle, at first
            talk = max(0.0, flow - work - handling - move - standing - first)
            fill, stopper = done.get("filling"), done.get("stoppering")
            whole.append({"t1": unit["t1"], "flow": flow, "work": work, "handling": handling, "move": move, "talk": talk,
                          "wait": flow - work - handling - move - talk, "good": not u.rejected,
                          "exposed": stopper.end - fill.end if fill and stopper else 0.0})
        lost = [(n, u) for n, u in enumerate(batch.units, 1) if u.finished.is_set() and not u.complete]
        ok = not why and bool(whole)
        why = "; ".join(filter(None, [
            why and f"{why}: {len(whole)} of {line['vials']} vials done",
            why and next((p for p in laid.problems if "there is no way" in p), next(iter(laid.problems), "")),
            lost and f"{len(lost)} of {line['vials']} vials given up (vial {lost[0][0]}: {_given_up(lost[0][1], run.names)})"]))[:400]
        ends = sorted(v["t1"] for v in whole)
        span = ends[-1] if ok else max(at(now), 1.0)
        mean = lambda key: sum(v[key] for v in whole) / len(whole) if whole else 0.0        # noqa: E731
        first = min(line["shuttles"], len(ends) - 1)
        used = []
        for agent, m in run.module_of.items():
            runs = [r for r in run.planned.line.resources[agent].runs if r.outcome == "done"]
            down = [(at(f["t0"]), min(at(f["t1"]), span)) for f in run.faults if f["at"] == agent] + [
                (at(a["t0"]), min(at(a["t1"] or now), span)) for a in run.away if a["at"] == agent]
            used.append({"id": m["id"], "kind": m["kind"], "used": sum(r.end - r.start for r in runs) / span, "done": len(runs),
                             "down": _covered(down) / span})
        found = {
            "ok": ok, "why": why, "givenUp": len(lost), "seed": run.seed, "span": round(span, 3),
            "rate": 3600 * sum(v["good"] for v in whole) / span if ok else 0,
            "steady": 3600 * (len(ends) - 1 - first) / (ends[-1] - ends[first]) if ok and len(ends) > first + 1 else 0,
            "flow": mean("flow"), "exposed": mean("exposed"),
            "parts": {k: mean(k) for k in ("work", "handling", "move", "wait", "talk")},
            "modules": used, "messages": self.messages, "problems": list(laid.problems),
            "agents": {**self.decided, "collisions": len(run.driver.collisions)}}
        if line.get("stock"):
            found["refills"] = self.refills()
        if run.log:
            found["log"] = {
                "docks": self.docks(), "units": units,
                "messages": _messages(self.sent, self.received, run.transport.lost, run.runtime.directory, run.names, at),
                "moduleSteps": self.module_steps(),
                "shuttles": [{"id": x, "start": list(run.stand[x - 1]), "moves": [_move(m) for m in rows if m[1] > 0]}
                             for x, rows in moves.items()],
                "motion": {**run.motion, "settle": 0}}
        return found

    def docks(self) -> dict[str, list]:
        """Where a shuttle stands at each dock of the table's layout."""
        return {s: [d["point"][0], d["point"][1], d["point"][2] or 0] for s, d in self.run.laid.spec["docks"].items()}

    def module_steps(self) -> list[dict]:
        n_of = self.n_of()
        return [{"id": m["id"], "kind": m["kind"], "steps": self.steps(agent, n_of)} for agent, m in self.run.module_of.items()]


def _covered(spans: list) -> float:
    """How long at least one of them is on."""
    covered, until = 0.0, -math.inf
    for a, b in sorted(spans):
        covered += max(0.0, b - max(a, until))
        until = max(until, b)
    return covered


def _move(row) -> dict:
    t0, t1, a, b, h, g, corner = row
    return {"t0": round(t0, 3), "t1": round(t1, 3), "a": _mm(a), "b": _mm(b), "h": _quarter(h), "g": _quarter(g),
            **({"corner": _mm(corner[0]), "radius": round(1000 * corner[1], 1)} if corner else {})}


def _given_up(unit, names: dict) -> str:
    """Why a vial was given up, from its last attempts."""
    failed = next((d for d in reversed(unit.history) if d.outcome in ("failed", "quarantine") and d.resource), None)
    if failed:
        return f"{names.get(failed.resource, failed.resource)} failed during its {failed.step}, and no other module could take it over"
    return next((d.detail for d in reversed(unit.history) if d.detail), "no reason said")


def _mm(point) -> list[float]:
    return [round(1000 * v, 1) for v in point]


def _quarter(rz: float) -> int:
    """A turn as the page has it: 0 at 0, 1 at 90, 2 at 180, 3 at -90 degrees."""
    return round(rz / (math.pi / 2)) % 4


def _messages(sent: dict, received: list, lost: list, directory, names: dict, at) -> list[dict]:
    """The messages between the vials, the modules' agents and the table's: when each was sent, how long it took."""
    def name(agent: str | None) -> str | None:
        if agent and agent.startswith("vial-"):
            return f"Vial {agent[5:]}"
        return names.get(agent or "")

    found = []
    for e in received:
        s = sent.get(e["message_id"])
        if s is not None and (frm := name(s["agent"])) and (to := name(e["agent"])):
            found.append({"t": at(s["time"]), "delay": round(e["time"] - s["time"], 6), "from": frm, "to": to,
                          "type": e["message"]["frame"]["type"], "lost": False})
    for payload in lost:
        frame = json.loads(payload)["frame"]
        s = sent.get(frame["messageId"])
        to = name(directory.address_of(frame.get("receiver", {}).get("identification", {}).get("id", "")))
        if s is not None and to and (frm := name(s["agent"])):
            found.append({"t": at(s["time"]), "delay": 0, "from": frm, "to": to, "type": frame["type"], "lost": True})
    return sorted(found, key=lambda m: tuple(m.values()))      # (of one moment: in one order, whichever run)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if hasattr(os, "nice"):
        os.nice(10)                       # the line's own agents go first
    if "live" in argv[1:]:
        from .live import main as run_live
        return run_live(int(argv[0]))
    line = json.load(sys.stdin)
    if why := problem(line):
        print(why, file=sys.stderr)
        return 2
    print(json.dumps(one(line, int(argv[0]) if argv else 1, "log" in argv[1:]), separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
