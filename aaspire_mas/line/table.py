"""The planar table on the AAS line: one transport agent for the table, its shuttles its means, and a product
agent per unit riding on them (the user, 17 Dec 2026: no resource agent per shuttle). The planned line's
transport agent (``aaspire_mas.baby.transport_agent``) and its port on planar-controller's table, here for the
modules the AAS server holds:

- **Where each module stands** on the table is the station of the route layout (planar-controller
  ``config/routes/<table>.json``) whose dock is nearest the point its AAS places it at (``station`` in
  ``aas.py``), within ``TOLERANCE``; a module placed nowhere near a dock is not served by the table. Given
  names (``stations``) come first.
- **How the shuttles move** (``motion``): from the table's AAS (its Parameters: Speed, Acceleration, TurnSpeed,
  TurnAcceleration, TravelSlack, TravelOverhead and TravelTime, the formula a leg's time is quoted by, over the
  route graph's time ``Route``; modreg ``planar.py``); the controller's defaults where it says nothing.
- **The units** (``settings``): carried by the transport agent, their travel costed with its times, entering at
  the Infeed's dock and leaving at the Outfeed's, a vial open until it is stoppered (its priority by its product
  state), unloaded by the step whose capability is Unloading.
"""
from __future__ import annotations

from dataclasses import replace
import math
import re

from aaspire_mas.protocols.planning import CLOSED, FILLED_OPEN, OPEN
from aaspire_mas.protocols.travel import MANHATTAN, TravelModel

TRANSPORT = "transport"           # the transport agent's name
TOLERANCE = 60.0                  # mm between a module's point and its station's dock
# A unit's product state after a step, by the step's capability (the priority ranks a filled open vial first)
STATES = {"Filling": FILLED_OPEN, "Dispensing": FILLED_OPEN, "Stoppering": CLOSED, "Capping": CLOSED}
UNLOADING = "Unloading"


def route(table: str) -> dict:
    """The route layout by name (planar-controller's)."""
    from aaspire_mas.baby.planned_line import routes
    return routes(table)


def docks(spec: dict) -> dict[str, tuple[float, float, float]]:
    from aaspire_mas.baby.planned_line import poses
    return poses(spec)


def stations_by_pose(spec: dict, placed: dict[str, tuple[float, float, float] | None],
                     given: dict[str, str] | None = None, tolerance: float = TOLERANCE) -> dict[str, str]:
    """Each resource agent's station on the table (agent -> the route layout's station): ``given`` first, else the
    one whose dock is nearest the agent's point, within ``tolerance`` mm (none: not on the table)."""
    at, found = docks(spec), dict(given or {})
    for agent, pose in placed.items():
        if agent in found or pose is None:
            continue
        name, distance = min(((s, math.dist(pose[:2], d[:2])) for s, d in at.items()), key=lambda f: f[1],
                             default=(None, math.inf))
        if name is not None and distance <= tolerance and name not in found.values():
            found[agent] = name
    return {a: s for a, s in found.items() if s in at}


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


TABLE_AAS = "PlanarTableAAS"
SHUTTLE_AAS = re.compile(r"PlanarShuttle(\d+)AAS")


def describe_table(server, columns: int, rows: int, holes, shuttles, flyway: float = 240.0) -> list[str]:
    """The table as its PMC has it, on the AAS server (a modreg ``AasServer``) as soon as the agents have connected
    (the user, 21 Dec: the UI and the agents know from the AAS how many shuttles there are, so how many units can be
    under way): the table's AAS (its flyways, columns by rows without the holes; its shuttles) and a
    ``PlanarShuttle<N>AAS`` for each shuttle, as modreg describes the planar controller's (``planar.describe_all``);
    the AAS of a shuttle it no longer has deleted. How the shuttles move stays as the table's AAS said it (``motion``).
    What was done, as ``AasServer`` says it."""
    from modreg import model
    from modreg.planar import Table, describe_all
    from .aas import AasServer as Reader                 # noqa: F401  (the same server, read as the agents read it)
    shells = server.listing("shells")
    table = next((s for s in shells if s.get("idShort") == TABLE_AAS), None)
    moves = motion(environment(server, table) if table else None)
    described = Table(columns=columns, rows=rows, shuttles=tuple(sorted(shuttles)), holes=frozenset(holes),
                      flyway=flyway, speed=moves["Speed"], accel=moves["Acceleration"], turn_speed=moves["TurnSpeed"],
                      turn_accel=moves["TurnAcceleration"], slack=moves["TravelSlack"], overhead=moves["TravelOverhead"],
                      **({"travel_time": moves["TravelTime"]} if isinstance(moves.get("TravelTime"), str) else {}))
    done = []
    for profile in describe_all(described):
        done += server.publish(model.build(profile))
    for shell in shells:
        found = SHUTTLE_AAS.fullmatch(shell.get("idShort", ""))
        if found and int(found.group(1)) not in described.shuttles:
            done += server.remove(environment(server, shell))
    return done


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


def transport_agent(name: str, table: str, stations: dict[str, str], driver=None, shuttles: int = 3,
                    period: float = 0.05, threaded: bool = False, previous=None, learned: str | None = None,
                    hands_off: float = 0.0, moves: dict | None = None):
    """The table's transport agent (its port: the coordinated table on ``driver``, planar's simulated one with
    ``shuttles`` in the Infeed's queue by default; ``moves``: how the shuttles move, ``motion`` of the table's
    AAS)."""
    from aaspire_mas.baby.planar_port import CoordinatedTablePort
    from aaspire_mas.baby.planned_line import layout
    from aaspire_mas.baby.transport_agent import TransportAgent
    from aaspire_mas.protocols.travel import TravelLearning
    spec = route(table)
    if previous is not None:
        port = previous.port
    else:
        if driver is None:
            from planar.sim_driver import SimDriver
            infeed = spec["stations"]["Infeed"]
            places = [infeed["dock"][:2]] + infeed.get("queue", [])
            driver = SimDriver(layout(table), {k + 1: (p[0] / 1000, p[1] / 1000, 0.0) for k, p in enumerate(places[:shuttles])})
        port = CoordinatedTablePort(layout(table), spec, driver, **port_options(moves or MOTION))
    learning = TravelLearning.load(learned, start=getattr(port, "slack", 1.3))
    return TransportAgent(name, port, stations, threaded=threaded, period=period, previous=previous,
                          learning=learning, learned=learned, hands_off=hands_off)


def settings(table: str, transport: str, product_id: str = "", base=None):
    """The units' settings on the table (see the module's description)."""
    from aaspire_mas.baby.product import Settings
    at = docks(route(table))
    return replace(base or Settings(), transport=transport, travel=TravelModel(MANHATTAN), enter=at.get("Infeed"),
                   exit=at.get("Outfeed"), states=dict(STATES), start_state=OPEN, product_id=product_id,
                   unloads=UNLOADING)


# The table on MQTT, for the web UI's live view ------------------------------------------------------------------

def table_message(transport, readings: dict, name: str = "PlanarTable") -> dict:
    """The table as planar-controller's MQTT publisher sends it (``planar/mqtt_publisher.py``), from the transport
    agent: each shuttle's pose (mm, degrees), its state (Execute carrying a unit, Idle free, Aborted out of service)
    and the xbot's, and the table's state (the transport agent's)."""
    carrying = set(transport.units.values())
    shuttles = []
    for xid in sorted(readings):
        r = readings[xid]
        state = "Aborted" if xid in transport.out else ("Execute" if xid in carrying else "Idle")
        shuttles.append({"id": int(xid), "name": f"PlanarShuttle{xid}", "state": state,
                         "x": round(r.x * 1000.0, 1), "y": round(r.y * 1000.0, 1), "rz": round(math.degrees(r.rz), 1),
                         "xbot": r.detail or r.state})
    return {"table": {"name": name, "state": transport.table_state}, "shuttles": shuttles}


def layout_message(table: str) -> dict:
    """The route layout's table as planar-controller publishes the PMC's (``<topic>/layout``)."""
    from aaspire_mas.baby.planar_port import RouteGraph  # noqa: F401  (finds planar-controller)
    from aaspire_mas.baby.planned_line import layout
    found = layout(table)
    return {"columns": found.cols, "rows": found.rows, "flyway": round(found.flyway_size * 1000.0, 3),
            "holes": sorted([c, r] for c, r in found.holes)}


async def stream_table(transport, table: str, url: str, topic: str, period: float = 0.2, heartbeat: float = 5.0,
                       client=None) -> None:
    """The table on MQTT (retained, as planar-controller's publisher: ``topic`` and ``<topic>/layout``) while the
    agents drive it themselves (no planar controller runs), until cancelled: when it changed, at most every
    ``period`` s, at least every ``heartbeat`` s."""
    import asyncio
    import json
    import time
    if client is None:
        from planar.mqtt_publisher import connect
        client = connect(url, client_id=f"aaspire-mas-{transport.address}")
    client.publish(f"{topic}/layout", json.dumps(layout_message(table), separators=(",", ":")), qos=1, retain=True)
    last, sent = None, -math.inf
    while True:
        port = transport.port
        readings = await transport._table(port.driver.read)
        found = table_message(transport, readings)
        now = time.monotonic()
        if found != last or now - sent >= heartbeat:
            last, sent = found, now
            client.publish(topic, json.dumps({"at": time.time(), **found}, separators=(",", ":")), qos=0, retain=True)
        await asyncio.sleep(period)
