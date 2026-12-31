"""The planar table on the AAS line: one transport agent for the table, its shuttles its means, and a product
agent per unit riding on them (the user, 17 Dec 2026: no resource agent per shuttle). The planned line's
transport agent (``aaspire_mas.baby.transport_agent``) and its port on planar-controller's table, here for the
modules the AAS server holds:

- **The route layout** (docks, the Infeed's queue, waiting places) is made from where the modules' AASs place
  them (``auto``: ``docks_of`` and planar-controller's ``planar.autolayout``), again whenever a module stands
  somewhere new (``Manager``); or it is one made by hand, by name (planar-controller ``config/routes/<table>.json``).
- **Where each module stands**, on a layout by name, is the dock nearest the point its AAS places
  it at (``dock_point`` in ``aas.py``), within ``TOLERANCE``; a module placed nowhere near a dock is not served by the
  table. Given names (``docks``) come first.
- **How the shuttles move** (``motion``): from the table's AAS (its Parameters: Speed, Acceleration, TurnSpeed,
  TurnAcceleration, TravelSlack, TravelOverhead and TravelTime, the formula a leg's time is quoted by, over the
  route graph's time ``Route``; modreg ``planar.py``); the controller's defaults where it says nothing.
- **The units** (``settings``): carried by the transport agent, their travel costed with its times, entering at
  the Infeed's dock and leaving at the Outfeed's, a vial open until it is stoppered (its priority by its product
  state), unloaded by the step whose capability is Unloading.
"""
from __future__ import annotations

from dataclasses import replace
import logging
import math
import re

from aaspire_mas.protocols.planning import CLOSED, FILLED_OPEN, OPEN
from aaspire_mas.protocols.travel import MANHATTAN, TravelModel

TRANSPORT = "transport"           # the transport agent's name
TOLERANCE = 60.0                  # mm between a module's point and its dock
# A unit's product state after a step, by the step's capability (the priority ranks a filled open vial first)
STATES = {"Filling": FILLED_OPEN, "Stoppering": CLOSED, "Capping": CLOSED}
UNLOADING = "Unloading"


def route(table: str | dict) -> dict:
    """The route layout by name (planar-controller's), or the layout itself."""
    from aaspire_mas.baby.planned_line import routes
    return table if isinstance(table, dict) else routes(table)


def layout(table: str | dict):
    """The table a route layout is for."""
    from aaspire_mas.baby import planar_port  # noqa: F401  (finds planar-controller)
    from planar.planned import layout_of
    return layout_of(route(table))


def docks(spec: dict) -> dict[str, tuple[float, float, float]]:
    from aaspire_mas.baby.planned_line import poses
    return poses(spec)


def docks_by_pose(spec: dict, placed: dict[str, tuple[float, float, float] | None],
                     given: dict[str, str] | None = None, tolerance: float = TOLERANCE) -> dict[str, str]:
    """Each resource agent's dock on the table (agent -> the route layout's dock): ``given`` first, else the
    one nearest the agent's point, within ``tolerance`` mm (none: not on the table)."""
    at, found = docks(spec), dict(given or {})
    for agent, pose in placed.items():
        if agent in found or pose is None:
            continue
        name, distance = min(((s, math.dist(pose[:2], d[:2])) for s, d in at.items()), key=lambda f: f[1],
                             default=(None, math.inf))
        if name is not None and distance <= tolerance and name not in found.values():
            found[agent] = name
    return {a: s for a, s in found.items() if s in at}


# The layout from the AASs ------------------------------------------------------------------------------------

ENDS = {"Loading": "Infeed", "Unloading": "Outfeed"}     # the docks where units come onto the table and leave it


def flyways(env: dict):
    """The table's flyways (planar's ``Layout``) as its AAS gives them: a coordinate at each one's centre,
    ``Flyway_<column>_<row>``."""
    from aaspire_mas.baby import planar_port  # noqa: F401  (finds planar-controller)
    from modreg.frames import coordinates
    from planar.layout import Layout
    there = {(int(m[1]), int(m[2])) for name in coordinates(env) if (m := re.fullmatch(r"Flyway_(\d+)_(\d+)", name))}
    if not there:
        raise ValueError("the table's AAS gives no flyways")
    columns, rows = (1 + max(f[k] for f in there) for k in (0, 1))
    return Layout(columns, rows, frozenset((c, r) for c in range(columns) for r in range(rows)) - there)


def facing(envs: list[dict], module: str) -> float | None:
    """How a shuttle is turned at a module: facing the side of the table it stands on (west 90, north 0, east -90,
    south 180), which its base says (X towards the table, deploy's places.yaml). None: any way (a robot's corner,
    a base that is not square to the table)."""
    from modreg.frames import coordinates, relative
    from .aas import MEANS, meanings, shell_of
    root = next(((shell_of(e)["idShort"], name) for e in envs for name, c in coordinates(e).items()
                 if f"{MEANS}/TableBase" in meanings(c)), None)
    try:
        heading = relative(envs, root, (module, "ModuleBase")).heading + 90.0
    except (KeyError, ValueError, StopIteration, TypeError):
        return None
    turned = (heading + 180.0) % 360.0 - 180.0
    return next((rz for rz in (0.0, 90.0, 180.0, -90.0) if abs((turned - rz + 180.0) % 360.0 - 180.0) < 1.0), None)


def docks_of(envs: list[dict], modules: dict[str, dict], given: dict[str, str] | None = None) -> tuple[dict, dict, list]:
    """Where the modules stand on the table, by their AASs (``envs``: theirs, the table's, the line's; ``modules``:
    agent -> its AAS): ({agent: its dock's name}, {dock: where that is (x, y, rz)}, what was assumed). A dock is
    named as its module (``FillingModule``: Filling), the one that loads Infeed and the one that unloads Outfeed
    (``given`` names come first). Where nobody loads or unloads, or that module's point is off the table, the end is where
    the line's AAS has it (its coordinates Infeed and Outfeed)."""
    from .aas import coordinate_on_table, for_the_product, shell_of, dock_point
    from .resource import capability_keys
    named, docks, assumed = {}, {}, []
    columns = next((flyways(e) for e in envs if _is_table(e)), None)
    for agent, env in sorted(modules.items()):
        name = shell_of(env)["idShort"]
        point = dock_point(envs, name)
        end = next((s for what, s in ENDS.items() if any(f"/{what}/" in k for k in capability_keys(env, "x"))), None)
        at = (given or {}).get(agent) or end or re.sub(r"(Module)?(AAS)?$", "", name) or name
        if at in docks or at in named.values():          # a second loading module, say: a dock of its own
            at = name
        if at in ENDS.values():
            named[agent] = at
        if point is None:
            if at not in ENDS.values():
                assumed.append(f"{name} is not served: its AAS does not place it at the table")
            continue
        if at in ENDS.values() and columns is not None and not columns.on_table(point[0] / 1000, point[1] / 1000):
            assumed.append(f"{name}'s point ({point[0]:g}, {point[1]:g}) mm is not on the table: {at} is where the line has it")
            continue
        named[agent] = at
        any_way = at in ENDS.values() or any("/Rejecting/" in k for k in capability_keys(env, "x"))     # a robot's
        docks[at] = point if for_the_product(envs, name) else (point[0], point[1], None if any_way else facing(envs, name))
    for at in ENDS.values():
        if at not in docks and (point := coordinate_on_table(envs, at)) is not None:
            docks[at] = (*point, None)
    return {a: s for a, s in named.items() if s in docks}, docks, assumed


def service_point(envs: list[dict]) -> tuple[float, float] | None:
    """Where a person takes a shuttle off the table and puts it back: the line's coordinate that means a service point
    (mm, the table's frame); None where the line has none."""
    from modreg.frames import coordinates
    from .aas import MEANS, coordinate_on_table, meanings
    name = next((n for e in envs for n, c in coordinates(e).items() if f"{MEANS}/ServicePoint" in meanings(c)), None)
    return coordinate_on_table(envs, name) if name else None


def docked(has: dict, name: str, dock: tuple) -> bool:
    """Whether the docks ``has`` (a route layout's) have this dock where ``dock`` puts it (rz None: any way)."""
    there = has.get(name)
    return (there is not None and math.dist(there[:2], dock[:2]) < 1.0
            and (dock[2] is None or there[2] is None or abs(there[2] - dock[2]) < 1.0))


def _is_table(env: dict) -> bool:
    from modreg.frames import coordinates
    from .aas import MEANS, meanings
    return any(f"{MEANS}/TableBase" in meanings(c) for c in coordinates(env).values())


def lay_out(table, docks: dict, shuttles: int, first=(), service=None) -> tuple[dict, list[str]]:
    """(The route layout for these docks, what to tell a person): the ``first`` docks keep their place where two
    are in each other's way, before them the two ends; ``service``: the line's ``service_point``. ValueError if there is none."""
    from aaspire_mas.baby import planar_port  # noqa: F401  (finds planar-controller)
    from planar.autolayout import lay_out as laid_out
    order = sorted(docks, key=lambda s: (s not in ENDS.values(), s not in first, s))
    found = laid_out(table, {s: docks[s] for s in order}, shuttles, "Laid out from where the modules' AASs place them.", service)
    return found.spec, [f"{s} is not served: {why}" for s, why in found.left_out.items()] + found.problems


def from_server(server, shuttles: int, columns=None, given: dict[str, str] | None = None,
                without: tuple[str, ...] = ()) -> tuple[dict, list[str]]:
    """(The route layout for the modules connected now, what to tell a person), from the AAS server (``AasServer``).
    ``columns``: the table's flyways where they are known better than from its AAS (the PMC's). ``without``: the modules
    the run does without, which get no dock."""
    from .aas import connected, is_module, is_module_type, is_shuttle_type, is_system_type, is_type, excluded, shell_of
    from .manager import carries, is_table
    envs, modules = [], {}
    for shell in server.shells():
        kind = shell.get("assetInformation", {}).get("assetType") or ""
        if is_type(shell) or not (is_system_type(kind) or is_shuttle_type(kind) or is_module_type(kind)):
            continue
        env = server.environment(shell)
        envs.append(env)
        if is_module(env) and not carries(env) and not is_table(env) and connected(env) is not False \
                and not excluded(shell, without):
            modules[shell_of(env)["idShort"].lower()] = env
    columns = columns or next((flyways(e) for e in envs if _is_table(e)), None)
    if columns is None:
        raise ValueError("the AAS server has no planar table")
    _, there, assumed = docks_of(envs, modules, given)
    spec, say = lay_out(columns, there, shuttles, service=service_point(envs))
    return spec, assumed + say


MOTION = {"Speed": 500.0, "Acceleration": 2000.0, "TurnSpeed": 171.9, "TurnAcceleration": 573.0,
          "TravelSlack": 1.3, "TravelOverhead": 0.0}        # the controller's defaults (mm, s, degrees)


def motion(env: dict | None) -> dict:
    """How the table's shuttles move and the formula a leg's time is quoted by, from the table's AAS (its
    Parameters' entries, by idShort): numbers as floats, TravelTime as its text; ``MOTION`` where it says nothing."""
    from modreg.plancheck import at, children
    from .aas import submodel
    found: dict = dict(MOTION)
    for entry in children(submodel(env, "Parameters")) if env else []:
        value = (at(entry, "Value") or {}).get("value")
        if value in (None, ""):
            continue
        try:
            found[entry["idShort"]] = float(value)
        except (TypeError, ValueError):
            found[entry["idShort"]] = str(value)
    return found


TABLE_AAS = "PlanarTable"
SHUTTLE_AAS = re.compile(r"PlanarShuttle(\d+)")


def describe_table(server, columns: int, rows: int, holes, shuttles, flyway: float = 240.0) -> list[str]:
    """The table as its PMC has it, on the AAS server (a modreg ``AasServer``) as soon as the agents have connected
    (the user, 21 Dec: the UI and the agents know from the AAS how many shuttles there are, so how many units can be
    under way): the table's AAS (its flyways, columns by rows without the holes; its shuttles) and a
    ``PlanarShuttle<N>`` for each shuttle, as modreg describes the planar controller's (``planar.describe_all``);
    the AAS of a shuttle it no longer has deleted. How the shuttles move stays as the table's AAS said it (``motion``).
    An AAS of the execution model (aas-model's: another type, with the shuttle's holder and what the planner reads) has
    the same id and is left as it is. What was done, as ``AasServer`` says it."""
    from modreg import model
    from modreg.planar import Table, describe_all
    shells = server.listing("shells")
    table = next((s for s in shells if s.get("idShort") == TABLE_AAS), None)
    moves = motion(environment(server, table) if table else None)
    described = Table(columns=columns, rows=rows, shuttles=tuple(sorted(shuttles)), holes=frozenset(holes),
                      flyway=flyway, speed=moves["Speed"], accel=moves["Acceleration"], turn_speed=moves["TurnSpeed"],
                      turn_accel=moves["TurnAcceleration"], slack=moves["TravelSlack"], overhead=moves["TravelOverhead"],
                      **({"travel_time": moves["TravelTime"]} if isinstance(moves.get("TravelTime"), str) else {}))
    done = []
    kept = {s["id"] for s in shells if of_the_execution_model(s)}
    for profile in describe_all(described):
        env = model.build(profile)
        if env["assetAdministrationShells"][0]["id"] in kept:
            done.append(f"KEPT shells {env['assetAdministrationShells'][0]['id']}")
        else:
            done += server.publish(env)
    for shell in shells:
        found = SHUTTLE_AAS.fullmatch(shell.get("idShort", ""))
        if found and int(found.group(1)) not in described.shuttles and shell["id"] not in kept:
            done += server.remove(environment(server, shell))
    return done


def of_the_execution_model(shell: dict) -> bool:
    """A table's or shuttle's AAS as aas-model makes it, by its asset type (modreg's are Resource/Module)."""
    from .aas import is_shuttle_type, is_system_type
    kind = shell.get("assetInformation", {}).get("assetType") or ""
    return is_shuttle_type(kind) or is_system_type(kind)


def environment(server, shell: dict) -> dict:
    """A shell with its submodels, as an environment (what ``motion`` reads and ``AasServer.remove`` deletes)."""
    from modreg.service import b64
    submodels = [server.get(f"submodels/{b64(ref['keys'][0]['value'])}") for ref in shell.get("submodels") or []]
    return {"assetAdministrationShells": [shell], "submodels": [s for s in submodels if s]}


def port_options(found: dict) -> dict:
    """``motion``'s parameters as the port takes them (m, s, radians)."""
    number = {k: v for k, v in found.items() if isinstance(v, float)}
    return {"speed": found["Speed"] / 1000, "accel": found["Acceleration"] / 1000,
            "turn_speed": math.radians(found["TurnSpeed"]), "turn_accel": math.radians(found["TurnAcceleration"]),
            "slack": found["TravelSlack"], "slack_s": found["TravelOverhead"],
            "travel_time": found.get("TravelTime") if isinstance(found.get("TravelTime"), str) else None,
            "parameters": number}


def transport_agent(name: str, table: str | dict, docks: dict[str, str], driver=None, shuttles: int = 3,
                    period: float = 0.02, threaded: bool = False, previous=None, learned: str | None = None,
                    hands_off: float = 0.0, moves: dict | None = None):
    """The table's transport agent (its port: the coordinated table on ``driver``, planar's simulated one with
    ``shuttles`` where they wait, at the Infeed first, by default; ``moves``: how the shuttles move, ``motion`` of the table's
    AAS)."""
    from aaspire_mas.baby.planar_port import CoordinatedTablePort
    from aaspire_mas.baby.transport_agent import TransportAgent
    from aaspire_mas.protocols.travel import TravelLearning
    spec = route(table)
    if previous is not None:
        port = previous.port
    else:
        if driver is None:
            from planar.sim_driver import SimDriver
            from planar.autolayout import standing
            driver = SimDriver(layout(table), {k + 1: (p[0] / 1000, p[1] / 1000, 0.0) for k, p in enumerate(standing(spec)[:shuttles])})
        port = CoordinatedTablePort(layout(table), spec, driver, **port_options(moves or MOTION))
    learning = TravelLearning.load(learned, start=getattr(port, "slack", 1.3))
    return TransportAgent(name, port, docks, threaded=threaded, period=period, previous=previous,
                          learning=learning, learned=learned, hands_off=hands_off)


def settings(table: str | dict, transport: str, product_id: str = "", base=None):
    """The units' settings on the table (see the module's description)."""
    from aaspire_mas.baby.product import Settings
    at = docks(route(table))
    return replace(base or Settings(), transport=transport, travel=TravelModel(MANHATTAN), enter=at.get("Infeed"),
                   exit=at.get("Outfeed"), states=dict(STATES), start_state=OPEN, product_id=product_id,
                   unloads=UNLOADING)


# The table on MQTT, for the web UI's live view ------------------------------------------------------------------

def table_message(transport, readings: dict, name: str = "PlanarTable", made=None) -> dict:
    """The table as planar-controller's MQTT publisher sends it (``planar/mqtt_publisher.py``), from the transport
    agent: each shuttle's pose (mm, degrees), its state (Execute carrying a unit, Idle free, Aborted out of service)
    and the xbot's, the unit it carries (its id; not in planar-controller's), and the table's state (the transport
    agent's). ``made``: what is known of a unit, by its id: ``product``, what it is, and ``agent``, whose it is."""
    carrying = {xid: unit for unit, xid in transport.units.items()}
    shuttles = []
    for xid in sorted(readings):
        r = readings[xid]
        state = "Aborted" if xid in transport.out or xid in transport.to_clear else ("Execute" if xid in carrying else "Idle")
        shuttles.append({"id": int(xid), "name": f"PlanarShuttle{xid}", "state": state,
                         "x": round(r.x * 1000.0, 1), "y": round(r.y * 1000.0, 1), "rz": round(math.degrees(r.rz), 1),
                         "xbot": r.detail or r.state, **({"unit": carrying[xid], **(made(carrying[xid]) if made else {})} if xid in carrying else {})})
    return {"table": {"name": name, "state": transport.table_state}, "shuttles": shuttles}


def layout_message(table: str | dict, remarks: list[str] = ()) -> dict:
    """The route layout's table as planar-controller publishes the PMC's (``<topic>/layout``), with where the shuttles
    dock, queue and wait (mm), and what a person is to know of the layout (``remarks``)."""
    found, spec = layout(table), route(table)
    return {"columns": found.cols, "rows": found.rows, "flyway": round(found.flyway_size * 1000.0, 3),
            "holes": sorted([c, r] for c, r in found.holes),
            "docks": {name: st["point"] for name, st in spec["docks"].items()},
            "queues": {name: st["queue"] for name, st in spec["docks"].items() if st.get("queue")},
            "waiting": spec.get("buffers", []), **({"service": spec["service"]} if spec.get("service") else {}), **({"remarks": list(remarks)} if remarks else {})}


async def stream_table(agent, url: str, topic: str, period: float = 0.2, heartbeat: float = 5.0,
                       client=None, remarks=list, made=None) -> None:
    """The table on MQTT (retained, as planar-controller's publisher: ``topic`` and ``<topic>/layout``) while the
    agents drive it themselves (no planar controller runs), until cancelled: when it changed, at most every
    ``period`` s, at least every ``heartbeat`` s; its layout once, and when it is laid out anew or
    what is said of it (``remarks()``) changed. ``agent``: the transport agent, or a function that gives the one running now
    (a restarted one replaces it). What cannot be read or sent now is, the next time. The shuttles' motion goes to ``<topic>/motion`` as fast as the agents read the
    table (planar's ``motion``). ``made``: ``table_message``'s."""
    import asyncio
    import json
    import time
    running = agent if not hasattr(agent, "port") else lambda: agent
    if client is None:
        from planar.mqtt_publisher import connect
        client = connect(url, client_id=f"aaspire-mas-{running().address}")
    from planar.motion import MotionStream
    last, sent, laid, followed, trouble = None, -math.inf, None, None, None
    while True:
        try:
            transport = running()
            port = transport.port
            driver = getattr(port.driver, "_driver", port.driver)      # the table itself: within a tick the port gives one reading again
            if driver is not followed:
                followed = MotionStream(client, f"{topic}/motion").follow(driver)
            if (now_laid := (port.graph, list(remarks()))) != laid:
                client.publish(f"{topic}/layout", json.dumps(layout_message(port.graph.spec, now_laid[1]), separators=(",", ":")), qos=1, retain=True)
                laid = now_laid
            readings = await transport._table(port.driver.read)
            found = table_message(transport, readings, made=made)
            now = time.monotonic()
            if found != last or now - sent >= heartbeat:
                client.publish(topic, json.dumps({"at": time.time(), **found}, separators=(",", ":")), qos=0, retain=True)
                last, sent = found, now
            trouble = None
        except Exception as e:  # noqa: BLE001 (the controller away for a moment: said once, read again)
            if (what := f"{type(e).__name__}: {e}") != trouble:
                trouble = what
                logging.getLogger("aaspire_mas").warning("the table's live view waits: %s", what)
        await asyncio.sleep(period)


def main(argv=None) -> int:
    """For a person: the route layout for the modules as they stand now, and whether it is a good one (reads only)."""
    import argparse
    import json
    from aaspire_mas.baby.planar_port import RouteGraph
    from planar.autolayout import picture
    from .aas import AasServer
    parser = argparse.ArgumentParser(prog="python -m aaspire_mas.line.table", description=main.__doc__)
    parser.add_argument("--aas", required=True, help="the AAS server, e.g. http://localhost:8081")
    parser.add_argument("--shuttles", type=int, default=3)
    parser.add_argument("--out", help="write the route layout here (JSON)")
    args = parser.parse_args(argv)
    try:
        spec, say = from_server(AasServer(args.aas), args.shuttles)
    except ValueError as e:
        print(f"no layout: {e}")
        return 1
    print(picture(RouteGraph(layout(spec), spec)))
    for name, st in spec["docks"].items():
        x, y, rz = st["point"]
        print(f"{name}: dock ({x:g}, {y:g}) mm, {'any way' if rz is None else f'turned {rz:g}'}")
    print("\n".join(f"note: {line}" for line in say) or "good: every dock can be reached with every other place taken")
    if args.out:
        with open(args.out, "w", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(spec, indent=1) + "\n")
    return 2 if say else 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
