"""The line's agents recorded on a small case, to be shown slowly (the web UI's Agents page, the slides): the real
agents in this process and in simulated time, every message they send with its key and its values, what they decide
and why, and the way the shuttles go.

    python -m aaspire_mas.line.story --out story.json        # with aseptic-line, the tools and planar-controller beside it
    python -m aaspire_mas.line.story --batch --out batch.json

Two cases, each on the lab's table with the example line's AASs, the skills simulated:

- ``one``: one vial, two stations (filling, stoppering), one shuttle: every kind of message once or twice;
- ``choice``: two vials and a second stoppering module: a station chosen from two quotes, a slot booked round the
  other vial's.

``--batch`` records six vials on the whole line instead, for the page an audience looks at: which station each vial
chose and from which, a stoppering module that stops in the middle of it and comes back after a person's reset, one vial
its inspection does not pass. Only what that page tells is kept.

A skill takes what its module's spec says (``modgen.timing``), written into the modules' AASs as ``ExpectedDuration``.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import replace
import json
import math
from pathlib import Path
import sys

from aaspire_mas import Runtime, SimClock, run
from aaspire_mas.trace import MemoryTracer, Tracer
from aaspire_mas.transport.inprocess import InProcessTransport

from .aas import at, children, expected_duration, meanings, skill_element, submodel
from .execute import SimulatedExecutor

ROOT = Path(__file__).resolve().parents[3]
LAB = "https://smartproductionlab.aau.dk/semantics/"
RESULTS = {"Filling": {"FillWeight": 2.0, "FillResult": LAB + "InTolerance"}}
# The specs' skills as modgen.timing adds them up: down 40 mm and home at 12.5 mm/s, the dose, the weighing; the
# stopper loaded, down 40 mm, on to 50 mm, home.
SECONDS = {"Filling": "Volume / 1 + 6.6", "Stoppering": "13.0"}
BATCH = {"loading": 4.0, "filling": 8.6, "stoppering": 13.0, "stoppering-2": 13.0, "capping": 9.0, "inspection": 3.0, "unloading": 4.0}
# What an audience is told of: an entry's kind, what happened, and what of it is kept.
TOLD = {("unit", "admitted"): (), ("unit", "step"): ("step", "resource", "results", "outcome"), ("unit", "released"): ("outcome",),
        ("unit", "deviation"): ("what", "step", "detail"), ("transport", "accepted"): ("shuttle", "to"),
        ("step", "accepted"): ("step", "resource"), ("event", "ModuleFault"): ("resource", "state", "why"),
        ("event", "ModuleState"): ("resource", "state", "before"), ("decision", "next step"): ("step", "chosen", "criteria", "alternatives", "plan"),
        ("decision", "reject"): ("chosen", "why")}
TABLE = "lab-places"
PERIOD = 0.1                      # s between two looks at the shuttles


class Recorded(InProcessTransport):
    """The in-process transport, keeping what crosses it: a query to a key, its answers, a message to an inbox, an event."""

    def __init__(self, line: str = "lab"):
        super().__init__(line)
        self.kept: list[dict] = []

    def _keep(self, how: str, key: str, payload: bytes | None, attachment: dict | None, to: str = "") -> None:
        from .. import clock
        try:
            data = json.loads(payload or b"null")
        except ValueError:
            return
        self.kept.append({"t": clock.current().now(), "how": how, "key": key, "to": to, "data": data,
                          "by": (attachment or {}).get("from", ""), "context": (attachment or {}).get("context") or {}})

    async def send(self, to, payload, attachment=None, priority="message"):
        self._keep("message", self.inbox_key(to), payload, attachment, to)
        return await super().send(to, payload, attachment, priority)

    async def publish(self, key, payload, keep=False, attachment=None, priority="data", history=0):
        if key.startswith("events/"):
            self._keep("event", key, payload, attachment)
        await super().publish(key, payload, keep, attachment, priority, history)

    async def query_stream(self, keyexpr, payload=None, timeout=1.0, attachment=None):
        if payload:
            self._keep("query", keyexpr, payload, attachment)
        async for sample in super().query_stream(keyexpr, payload, timeout, attachment):
            if payload:
                self._keep("reply", sample.key, sample.payload, sample.attachment, (attachment or {}).get("from", ""))
            yield sample


class Decisions(Tracer):
    """The agents' decisions, kept among the messages in the order they came."""

    def __init__(self, kept: list[dict]):
        self.kept, self.units = kept, {}

    def record(self, entry: dict) -> None:
        if entry.get("unit") and str(entry.get("agent", "")).startswith("vial-"):
            self.units[entry["unit"]] = entry["agent"]
        if entry.get("kind") == "decision":
            self.kept.append({"t": entry["time"], "how": "decision", "entry": entry})


class Timed(SimulatedExecutor):
    """A skill simulated for as long as its AAS expects it to take."""

    def __init__(self, env: dict):
        super().__init__(1.0, results=RESULTS)
        self.env = env

    async def run(self, offer, session):
        self.seconds = expected_duration(self.env, offer.skill, offer.arguments) or 1.0
        return await super().run(offer, session)


# The AASs ---------------------------------------------------------------------------------------------------------

def timed(env: dict, takes: float | None = None) -> dict:
    """The module's skills with how long they take (``takes``: each of them so long)."""
    env = json.loads(json.dumps(env))
    for skill in submodel(env, "Skills")["submodelElements"]:
        if at(skill, "Deployment") is not None and (takes is not None or skill["idShort"] in SECONDS) \
                and at(skill, "ExpectedDuration") is None:
            skill["value"].append({"modelType": "Property", "idShort": "ExpectedDuration", "valueType": "xs:string",
                                   "value": SECONDS[skill["idShort"]] if takes is None else str(takes)})
    return env


def second(env: dict, name: str) -> dict:
    """Another module of the same kind: the same AAS under its own name and IDs."""
    old = env["assetAdministrationShells"][0]
    text = json.dumps(env).replace(old["id"], f"{old['id']}2").replace(old["idShort"], name)
    return json.loads(text)


def vial(product: dict, steps: tuple[str, ...]) -> dict:
    """The product with only these steps of its production sequence."""
    env = json.loads(json.dumps(product))
    sequence = at(submodel(env, "ProductionSequence"), "Steps")
    sequence["value"] = [s for s in sequence["value"] if at(s, "Name")["value"] in steps]
    return env


def example() -> tuple[dict, dict]:
    sys.path.insert(0, str(ROOT / "aseptic-line" / "cell" / "examples"))
    import example_line
    return example_line.build()


# A case -----------------------------------------------------------------------------------------------------------

async def _case(modules: dict[str, tuple[dict, str]], product: dict, units: int, moves: dict) -> dict:
    from .planned import PlannedProduct
    from .resource import ResourceAgent
    from .table import docks, route, settings, stations_by_pose, transport_agent
    transport = Recorded()
    async with Runtime(transport, tracer=Decisions(transport.kept)) as runtime:
        clock, where = runtime.clock, docks(route(TABLE))
        agents = []
        for address, (env, station) in modules.items():
            agent = ResourceAgent(address, env, Timed)
            agent.station = where[station]
            agents.append(agent)
        for agent in agents:
            await agent.start()
        stations = stations_by_pose(route(TABLE), {a.address: a.station for a in agents})
        table = transport_agent("transport", TABLE, stations, shuttles=units, moves=moves)
        await table.start()
        paths: dict[int, list] = {}
        looking = asyncio.get_running_loop().create_task(_look(table, paths, clock))
        transport.kept.clear()
        t0 = clock.now()
        product_id = product["assetAdministrationShells"][0]["id"]
        vials = [PlannedProduct(f"vial-{n}", product, replace(settings(TABLE, "transport", product_id), answer_seconds=1.0))
                 for n in range(1, units + 1)]
        for v in vials:
            await v.start()
            await clock.sleep(0.5)
        await asyncio.wait_for(asyncio.gather(*(v.finished.wait() for v in vials)), 3600)
        await clock.sleep(1.0)
        looking.cancel()
        if not all(v.complete for v in vials):
            raise RuntimeError(f"a vial was not finished: {[(d.step, d.outcome, d.detail) for v in vials for d in v.history]}")
        return _written(transport.kept, runtime.tracer.units, paths, t0, clock.now(), {
            "agents": [*({"id": v.address, "kind": "product", "shuttle": v.shuttle} for v in vials),
                       *({"id": a.address, "kind": "resource", "station": list(a.station), "at": stations[a.address],
                          "resource": a.name, "keys": a.keys} for a in agents),
                       {"id": "transport", "kind": "transport", "keys": [table.key()]}],
            "docks": {name: list(where[name]) for name in ("Infeed", "Outfeed", *stations.values())}})


async def _look(table, paths: dict[int, list], clock, period: float = PERIOD) -> None:
    """The way each shuttle goes, looked at every ``period`` s, until cancelled."""
    while True:
        for shuttle, r in table.port.driver.read().items():
            pose = [round(r.x * 1000, 1), round(r.y * 1000, 1), round(math.degrees(r.rz), 1)]
            path = paths.setdefault(int(shuttle), [])
            if len(path) > 1 and path[-1][1:] == pose and path[-2][1:] == pose:
                path[-1][0] = clock.now()                               # stands still: only its last look kept
            else:
                path.append([clock.now(), *pose])
        await clock.sleep(period)


def _paths(paths: dict[int, list], t0: float) -> dict:
    return {str(s): [[round(t - t0, 3) + 0.0, *rest] for t, *rest in p if t >= t0 - 1] for s, p in paths.items()}


def _written(kept: list[dict], units: dict, paths: dict, t0: float, end: float, about: dict) -> dict:
    """The recording as the page reads it: times from the start, the elements by name, the IDs left out."""
    when = lambda t: round(t - t0, 3) + 0.0                              # noqa: E731
    messages, rounds, bookings = [], {}, {}
    for k in kept:
        if k["how"] == "decision":
            e = k["entry"]
            messages.append({"t": when(k["t"]), "how": "decision", "from": e["agent"], "type": e["what"],
                             **{name: e[name] for name in ("chosen", "criteria", "alternatives", "plan") if e.get(name)}})
            continue
        data = k["data"]
        found = {"t": when(k["t"]), "how": k["how"], "key": k["key"], "from": k["by"], "to": k["to"]}
        if isinstance(data, dict) and "frame" in data:
            f = data["frame"]
            found |= {"type": f["type"], "protocol": f["semanticProtocol"]["keys"][0]["value"].rstrip("/"),
                      "talk": rounds.setdefault(f.get("conversationId"), len(rounds) + 1),
                      "elements": _plain(data.get("interactionElements") or [], t0, units)}
            if f.get("replyBy"):
                found["replyBy"] = when(f["replyBy"] / 1000)
        else:
            found |= {"type": k["key"].split("/")[1], "from": k["key"].split("/")[-1], "protocol": "event",
                      "elements": _times(data.get("data") or {}, t0, units)}
        if step := k["context"].get("step"):
            found["step"] = step
        booked = found["elements"].get("Booking") or found["elements"]
        for name in ("id", "BookingId"):                                # a booking by its number here, not its UUID
            if name in booked:
                booked[name] = bookings.setdefault(booked[name], f"booking {len(bookings) + 1}")
        messages.append(found)
    return {**about, "end": when(end), "messages": messages,
            "shuttles": _paths(paths, t0)}


def _plain(elements: list[dict], t0: float, units: dict) -> dict:
    """Submodel elements as names and values; a required capability by its meaning and its properties."""
    found: dict = {}
    for i, e in enumerate(elements):
        name = e.get("idShort") or str(i)
        if any(c.get("modelType") == "Capability" for c in children(e)):
            wanted = next(iter(meanings(at(e, "Capability"))), "").rsplit("/", 1)[-1]
            values = {p["idShort"]: _value(at(p, "Value")) for p in children(at(e, "PropertySet"))}
            found["Capability"] = wanted
            if values:
                found["Properties"] = {k: v for k, v in values.items() if v is not None}
        elif e.get("modelType") in ("SubmodelElementCollection", "SubmodelElementList"):
            found[name] = _plain(e.get("value") or [], t0, units)
        else:
            found[name] = _value(e)
    return _times(found, t0, units)


def _value(e: dict | None):
    if e is None:
        return None
    if e.get("modelType") == "Range":
        return [_number(e.get("min")), _number(e.get("max"))]
    v = e.get("value")
    if isinstance(v, list):                                          # a text by language
        return "; ".join(str(x.get("text", "")) for x in v if isinstance(x, dict))
    return _number(v) if e.get("valueType") not in ("xs:string", "xs:boolean") else v


def _number(v):
    try:
        return round(float(v), 3)
    except (TypeError, ValueError):
        return v


def _times(found, t0: float, units: dict):
    """The clock's times from the recording's start (they are seconds since the epoch), units by their agent."""
    if isinstance(found, dict):
        return {k: _times(v, t0, units) for k, v in found.items()}
    if isinstance(found, (list, tuple)):
        return [_times(v, t0, units) for v in found]
    if isinstance(found, float) and found > 1e8 and found < 1e12:
        return round(found - t0, 3) + 0.0
    if isinstance(found, str):
        if found.startswith("[") and found.endswith("]"):          # a priority key
            try:
                return _times(json.loads(found), t0, units)
            except ValueError:
                return found
        return units.get(found, found)
    return found


def _facts(module: dict, capability: str, skill: str) -> dict:
    """What a resource agent reads in its module's AAS for a quote and a proposal: the capability offered with its
    properties, the skill that realizes it, its inputs by the property of the same meaning, how long it takes."""
    from modreg.match import offered
    found = next(c for c in offered(module) if c.name == capability)
    by_meaning = {p.meaning: p.name for p in found.properties}
    inputs = {}
    for variable in children(at(skill_element(module, skill), "Start", "Start")):
        for meaning in meanings(variable):
            if meaning in by_meaning:
                inputs[variable["idShort"]] = by_meaning[meaning]
    offers = {}
    for p in found.properties:
        offers[p.name] = {k: v for k, v in (("value", p.value), ("min", p.min), ("max", p.max),
                                            ("values", list(p.values)), ("unit", p.unit)) if v not in ("", None, [])}
    return {"aas": module["assetAdministrationShells"][0]["idShort"], "capability": capability, "offers": offers, "skill": skill,
            "inputs": inputs, "expectedDuration": at(skill_element(module, skill), "ExpectedDuration")["value"]}


def record() -> dict:
    """Both cases."""
    from .table import motion
    resources, products = example()
    moves = motion(sys.modules["example_line"].table())
    filling, stoppering = timed(resources["FillingModule"]), timed(resources["StopperingModule"])
    product = vial(products["Vial2mL"], ("Filling", "Stoppering"))
    one = {"filling": (filling, "Filling"), "stoppering": (stoppering, "Stoppering")}
    two = {**one, "stoppering-2": (second(stoppering, "Stoppering2Module"), "Stoppering2")}
    return {"made": "python -m aaspire_mas.line.story", "table": {"columns": 3, "rows": 4, "pitch": 240},
            "facts": {"filling": _facts(filling, "Filling", "Filling"), "stoppering": _facts(stoppering, "Stoppering", "Stoppering"),
                      "table": moves},
            "one": run(_case(one, product, 1, moves), SimClock()), "choice": run(_case(two, product, 2, moves), SimClock())}


# The batch an audience sees ----------------------------------------------------------------------------------------

def stand_in(env: dict, name: str, capability: str) -> dict:
    """A module the example line has no AAS of (a robot's): the inspection module's, offering ``capability``."""
    text = json.dumps(env).replace("InspectionModule", name).replace('/semantics/Inspection"', f'/semantics/{capability}"')
    old = env["assetAdministrationShells"][0]["id"]
    return json.loads(text.replace(old, old + name))


async def _batch(modules: dict[str, tuple[dict, str]], product: dict, units: int, shuttles: int, moves: dict,
                 fault: tuple[str, float, float], reject: int) -> dict:
    """``fault``: a module, when it stops and when a person resets it (s); ``reject``: which vial does not pass."""
    from .planned import PlannedProduct
    from .resource import ResourceAgent
    from .table import docks, layout_message, route, settings, stations_by_pose, transport_agent
    seen: list[int] = []

    def inspected(offer) -> dict:
        seen.append(1)
        return {"InspectionResult": "Failed" if len(seen) == reject else "Passed"}

    async with Runtime(tracer=MemoryTracer()) as runtime:
        clock, where, agents = runtime.clock, docks(route(TABLE)), {}
        for address, (env, station) in modules.items():
            results = {"Filling": RESULTS["Filling"], **({skill["idShort"]: inspected for skill in submodel(env, "Skills")["submodelElements"]}
                                                         if address == "inspection" else {})}
            agents[address] = agent = ResourceAgent(address, timed(env, BATCH[address]), lambda env, a=address, r=results: SimulatedExecutor(BATCH[a], results=r))
            agent.station = where[station]
        for agent in agents.values():
            await agent.start()
        stations = stations_by_pose(route(TABLE), {a.address: a.station for a in agents.values()})
        table = transport_agent("transport", TABLE, stations, shuttles=shuttles, moves=moves)
        await table.start()
        paths: dict[int, list] = {}
        looking = asyncio.get_running_loop().create_task(_look(table, paths, clock, 2 * PERIOD))
        t0 = clock.now()
        product_id = product["assetAdministrationShells"][0]["id"]
        vials = [PlannedProduct(f"vial-{n}", product, replace(settings(TABLE, "transport", product_id), answer_seconds=1.0, again_seconds=0.5))
                 for n in range(1, units + 1)]

        async def trouble():
            name, stops, back = fault
            await clock.sleep(stops)
            await agents[name].abort_module("its emergency stop was pressed")
            await clock.sleep(back - stops)
            await agents[name].recover()
        troubled = asyncio.get_running_loop().create_task(trouble())
        for v in vials:
            await v.start()
        await asyncio.wait_for(asyncio.gather(troubled, *(v.finished.wait() for v in vials)), 3600)
        await clock.sleep(1.0)
        looking.cancel()
        entries = []
        for e in runtime.tracer.entries:
            told = TOLD.get((e["kind"], e.get("event") or e.get("what")))
            if told is not None and e["time"] >= t0:
                entries.append({"time": round(e["time"] - t0, 3) + 0.0, "agent": e["agent"], "kind": e["kind"],
                                **({"event": e["event"]} if e.get("event") else {"what": e.get("what")}),
                                **{k: e[k] for k in told if e.get(k) is not None}})
        return {"entries": entries, "shuttles": _paths(paths, t0), "end": round(clock.now() - t0, 3),
                "table": layout_message(TABLE), "stations": {a.address: list(a.station) for a in agents.values()}}


def batch() -> dict:
    """Six vials on the whole line."""
    from .table import motion
    resources, products = example()
    moves = motion(sys.modules["example_line"].table())
    looks = resources["InspectionModule"]
    modules = {"loading": (stand_in(looks, "LoadingModule", "Loading"), "Infeed"), "filling": (resources["FillingModule"], "Filling"),
               "stoppering": (resources["StopperingModule"], "Stoppering"),
               "stoppering-2": (second(resources["StopperingModule"], "Stoppering2Module"), "Stoppering2"),
               "capping": (resources["CappingModule"], "Capping"), "inspection": (looks, "Inspection"),
               "unloading": (stand_in(looks, "UnloadingModule", "Unloading"), "Outfeed")}
    return {"made": "python -m aaspire_mas.line.story --batch",
            **run(_batch(modules, products["Vial2mL"], 6, 3, moves, ("stoppering", 45.0, 80.0), 3), SimClock())}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aaspire_mas.line.story", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", help="write the recording here (JSON); without it, the messages are listed")
    parser.add_argument("--batch", action="store_true", help="six vials on the whole line, for the page an audience looks at")
    args = parser.parse_args(argv)
    if args.batch and not args.out:
        parser.error("--batch is written to a file: --out batch.json")
    found = batch() if args.batch else record()
    if args.out:
        Path(args.out).write_text(json.dumps(found, separators=(",", ":")) + "\n", encoding="utf-8", newline="\n")
        return 0
    for case in ("one", "choice"):
        print(f"== {case}: {found[case]['end']} s, {len(found[case]['messages'])} messages")
        for m in found[case]["messages"]:
            print(f"{m['t']:7.2f} {m['how']:7} {m['from']:13} -> {m.get('to') or m.get('key', ''):24} {m['type']:16} {m.get('step', '')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
