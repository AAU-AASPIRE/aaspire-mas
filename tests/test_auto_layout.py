"""The table's route layout made from where the modules' AASs place them (``--table auto``): the docks and where they are
and how a shuttle is turned there; a batch on it with a module on the east side; and a module moved round the table
while the batch runs."""
import asyncio
import copy
import json
import math
from pathlib import Path
import sys

import pytest

pytest.importorskip("aas_model")
pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                    exc_type=ImportError)

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(Path(__file__).resolve().parent), str(ROOT / "aseptic-line" / "cell" / "examples")]

import example_line                                                          # noqa: E402
from modgen.spec import Location                                              # noqa: E402
from modreg.frames import place                                               # noqa: E402

from aaspire_mas import Runtime, SimClock, run                                 # noqa: E402
from aaspire_mas.governance import order                                       # noqa: E402
from aaspire_mas.line.aas import is_module, shell_of, dock_point                  # noqa: E402
from aaspire_mas.line.execute import SimulatedExecutor                         # noqa: E402
from aaspire_mas.line.manager import Manager                                   # noqa: E402
from aaspire_mas.line.table import docked, flyways, from_server, lay_out, docks_of   # noqa: E402
from aaspire_mas.supervisor import Supervisor                                  # noqa: E402
from aaspire_mas.trace import MemoryTracer                                     # noqa: E402
from test_disconnected import SECONDS, Server, registered                      # noqa: E402
from test_merged_line import GOOD, PROCESS, VIAL, stand_in                     # noqa: E402

FLYWAY, COLUMNS, ROWS = 240.0, 3, 4
TURNED = {"west": 90.0, "north": 0.0, "east": -90.0}


def beside(env: dict, side: str, flyway: int) -> dict:
    """The module's AAS with its base at this place round the table, as the registration writes it (deploy/places.yaml:
    the back right corner seen towards the table, X towards the table)."""
    x, y, rz = {"west": (-FLYWAY, flyway * FLYWAY, 0.0), "north": (flyway * FLYWAY, (ROWS + 1) * FLYWAY, -90.0),
                "east": ((COLUMNS + 1) * FLYWAY, (flyway + 1) * FLYWAY, 180.0)}[side]
    return place(copy.deepcopy(env), "ModuleBase", example_line.table_base(), Location(x=x, y=y, rz=rz))


def with_point_at(env: dict, x: float, y: float) -> dict:
    """The module's AAS with its base where its point comes to (x, y): a robot, bolted beside the table."""
    name, base = shell_of(env)["idShort"], example_line.table_base()
    there = dock_point([example_line.table("lab"), place(copy.deepcopy(env), "ModuleBase", base, Location(x=0.0, y=0.0, rz=45.0))], name)
    return place(copy.deepcopy(env), "ModuleBase", base, Location(x=x - there[0], y=y - there[1], rz=45.0))


@pytest.fixture(scope="module")
def modules() -> dict:
    """The lab's modules on 22 Dec: two stoppering modules (W2, E3), filling (N2), capping (N1), the two robots."""
    found = {k: v for k, v in example_line.build()[0].items() if is_module(v)}
    second = json.loads(json.dumps(found["StopperingModule"]).replace("StopperingModule", "Stoppering2Module"))
    return {
        "LoadingModule": with_point_at(stand_in(found["InspectionModule"], "LoadingModule", "Loading"), 120, 120),
        "UnloadingModule": with_point_at(stand_in(found["InspectionModule"], "UnloadingModule", "Unloading"), 600, 120),
        "StopperingModule": beside(found["StopperingModule"], "west", 1),
        "Stoppering2Module": beside(second, "east", 2),
        "FillingModule": beside(found["FillingModule"], "north", 1),
        "CappingModule": beside(found["CappingModule"], "north", 0),
        "InspectionModule": beside(found["InspectionModule"], "east", 1)}


def placed_docks(modules: dict):
    return docks_of([example_line.table("lab"), *modules.values()], {k.lower(): v for k, v in modules.items()})


def test_a_dock_for_each_module_named_as_it_turned_to_its_side_and_the_ends_any_way(modules):
    named, docks, assumed = placed_docks(modules)
    assert named == {"loadingmodule": "Infeed", "unloadingmodule": "Outfeed", "stopperingmodule": "Stoppering",
                     "stoppering2module": "Stoppering2", "fillingmodule": "Filling", "cappingmodule": "Capping",
                     "inspectionmodule": "Inspection"} and assumed == []
    assert {s: d[2] for s, d in docks.items()} == {
        "Infeed": None, "Outfeed": None, "Stoppering": TURNED["west"], "Stoppering2": TURNED["east"],
        "Filling": TURNED["north"], "Capping": TURNED["north"], "Inspection": TURNED["east"]}
    assert docks["Infeed"][:2] == pytest.approx((120, 120)) and docks["Outfeed"][:2] == pytest.approx((600, 120))
    assert all(0 < x < COLUMNS * FLYWAY and 0 < y < ROWS * FLYWAY for x, y, _ in docks.values())


def test_a_module_whose_aas_places_it_nowhere_is_said_to_have_no_dock(modules):
    env = place(modules["FillingModule"], "ModuleBase", None, Location(x=0.0, y=0.0, rz=0.0))
    named, docks, assumed = placed_docks({**modules, "FillingModule": env})
    assert "fillingmodule" not in named and "Filling" not in docks
    assert assumed == ["FillingModule is not served: its AAS does not place it at the table"]


def test_the_layout_has_each_dock_at_its_module_s_point_and_no_dock_is_shut_in(modules):
    lab = {k: v for k, v in modules.items() if not k.startswith("Inspection")}
    _, docks, _ = placed_docks(lab)
    spec, say = lay_out(flyways(example_line.table("lab")), docks, 3)
    has = {name: tuple(st["point"]) for name, st in spec["docks"].items()}
    assert say == [] and set(has) == set(docks) and all(docked(has, s, d) for s, d in docks.items())
    assert "queue" not in spec["docks"]["Infeed"] and len(spec["buffers"]) >= 2     # they wait anywhere, in any order


def test_from_the_aas_server_a_module_away_has_no_dock(modules):
    away = {**modules, "Stoppering2Module": registered(modules["Stoppering2Module"], False)}
    spec, _ = from_server(Server([example_line.table("lab"), *away.values()]), 3)
    assert "Stoppering" in spec["docks"] and "Stoppering2" not in spec["docks"]
    with pytest.raises(ValueError, match="no planar table"):
        from_server(Server(away.values()), 3)
    spec, _ = from_server(Server([example_line.table("lab"), *modules.values()]), 3, without=("stoppering",))
    assert "Stoppering" not in spec["docks"] and "Stoppering2" in spec["docks"]          # a run without it


def batch(modules: dict, units: int, moved: dict | None = None, unplug: float = 30.0, plug_in: float = 45.0,
          reset: float = 60.0) -> dict:
    """``units`` vials on three shuttles with ``--table auto``; the second stoppering module unplugged, plugged in
    where ``moved`` has it and reset by a person at those seconds. In simulated time."""
    envs = dict(modules)
    envs["Stoppering2Module"] = registered(envs["Stoppering2Module"], True)
    second = shell_of(envs["Stoppering2Module"])["id"]

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            supervisor = Supervisor()
            await supervisor.start()
            manager = Manager(Server.url, executor="simulated", reconfigure=False, supervisor=supervisor, every=1.0,
                              table="auto", shuttles=3)
            manager.server = server = Server([*envs.values(), *example_line.shuttles("lab").values(), example_line.table("lab"),
                                              VIAL, PROCESS])
            manager.executor_for = lambda env: SimulatedExecutor(
                next(s for k, s in SECONDS.items() if shell_of(env)["idShort"].startswith(k)), results=GOOD)
            await manager.start()
            try:
                began, agent = runtime.clock.monotonic(), manager.agents[second]
                docks = [manager._has()]
                await manager.place("Vial2mL", units)

                async def person():
                    async def until(at):
                        await runtime.clock.sleep(max(0.0, began + at - runtime.clock.monotonic()))
                    await until(unplug)
                    server.put(registered(envs["Stoppering2Module"], False))
                    await until(plug_in)
                    server.put(registered(moved, True))
                    await until(reset)
                    await order(runtime.transport, agent.address, "recover", "operator", "it stands at its new place")
                acting = asyncio.get_running_loop().create_task(person()) if moved else None
                await asyncio.wait_for(manager.batches[0].done.wait(), 3600)
                if acting:
                    await acting
                docks.append(manager._has())
                zero = began + runtime.clock.now() - runtime.clock.monotonic()
                return {"docks": docks, "complete": [u.complete for u in manager.batches[0].units],
                        "steps": [(d.resource, d.outcome, round(d.start - zero, 1)) for u in manager.batches[0].units
                                  for d in u.history],
                        "seconds": runtime.clock.monotonic() - began, "named": dict(manager.transport.docks),
                        "dock": agent.dock, "collisions": list(manager.transport.port.driver.collisions),
                        "laid out": [e for e in runtime.tracer.where(kind="table")
                                     if e.get("event") in ("laid out", "layout refused")]}
            finally:
                await manager.stop()
    return run(main(), SimClock())


def test_a_batch_on_the_layout_made_from_the_aass_the_module_on_the_east_side_has_its_share(modules):
    ran = batch(modules, 6)
    assert ran["complete"] == [True] * 6 and ran["collisions"] == [] and ran["laid out"] == []
    assert "Stoppering2" in ran["docks"][0] and ran["named"]["stoppering2module"] == "Stoppering2"
    by = {r for r, outcome, _ in ran["steps"] if outcome == "done"}
    assert {"stopperingmodule", "stoppering2module"} <= by


def test_a_module_moved_round_the_table_while_the_batch_runs_gets_its_dock_there(modules):
    ran = batch(modules, 9, moved=beside(modules["Stoppering2Module"], "west", 2))
    before, after = ran["docks"]
    cut_off = sum(o == "quarantine" for _, o, _ in ran["steps"])               # a vial being stoppered as it was unplugged
    assert ran["complete"].count(True) == 9 - cut_off and cut_off <= 1 and ran["collisions"] == []
    assert [e["event"] for e in ran["laid out"]] == ["laid out"] and "Stoppering2" in ran["laid out"][0]["detail"]
    assert before["Stoppering2"][0] > 480 and after["Stoppering2"][0] < 240                # from the east to the west side
    assert ran["dock"][:2] == pytest.approx(after["Stoppering2"][:2])                   # the units travel there
    second = [(o, at) for r, o, at in ran["steps"] if r == "stoppering2module"]
    assert any(o == "done" and at > 60 for o, at in second)                                # reset: it has its share again


# The table alone: from one layout to another --------------------------------------------------------------------

def table_port(docks: dict):
    """The table on the layout for these docks, three shuttles standing at the Infeed's dock and where they wait."""
    from aaspire_mas.baby.planar_port import CoordinatedTablePort
    from aaspire_mas.line.table import layout
    from planar.autolayout import standing
    from planar.sim_driver import SimDriver
    spec, _ = lay_out(flyways(example_line.table("lab")), docks, 3)
    places = standing(spec)[:3]
    driver = SimDriver(layout(spec), {k + 1: (x / 1000, y / 1000, 0.0) for k, (x, y) in enumerate(places)})
    port = CoordinatedTablePort(layout(spec), spec, driver)
    port.start(0.0)
    return port, driver


def ticks(port, seconds: float) -> list:
    return [e for k in range(1, int(seconds / 0.05)) for e in port.tick(k * 0.05)]


HERE = {"Infeed": (60, 60, None), "Outfeed": (660, 60, None), "Filling": (360, 900, 0.0)}
THERE = {"Infeed": (660, 900, None), "Outfeed": (60, 900, None), "Filling": (60, 360, 90.0)}


def test_shuttles_standing_where_the_new_layout_has_no_place_move_to_one_before_it_is_taken():
    port, driver = table_port(HERE)
    new, _ = lay_out(flyways(example_line.table("lab")), THERE, 3)
    port.lay_out(new)
    laid = [e for e in ticks(port, 25) if e[2] in ("laid out", "layout refused")]
    assert [e[2] for e in laid] == ["laid out"] and port.graph.spec == new and port.new is None
    assert all(port.graph.place_at(r.x, r.y) for r in driver.read().values()) and driver.collisions == []
    # and its waiting places are the ones to wait on (the old layout's were kept until 25 Dec 2026, and refused for good)
    assert {tuple(round(v * 1000) for v in at) for at in port.buffers.values()} == {tuple(b) for b in new["buffers"]}


def test_an_empty_shuttle_with_no_place_at_the_infeed_waits_elsewhere_not_on_the_outfeed():
    """It stood on the Outfeed's dock for good, and the last vials never got there (24 Dec)."""
    port, driver = table_port(HERE)
    x, y = HERE["Outfeed"][:2]
    port.submit(3, (0.0,), [("unload", "Outfeed", 0.0, 1.0, False)], "Infeed", 0.0)
    ran = ticks(port, 40)
    assert any(e[1:] == (3, "left", "Outfeed") for e in ran)
    there = {k: (round(r.x * 1000), round(r.y * 1000)) for k, r in driver.read().items()}
    waiting = {tuple(round(v * 1000) for v in at) for at in port.buffers.values()}
    assert there[1] == HERE["Infeed"][:2] and there[3] != (x, y) and there[3] in waiting and driver.collisions == []


def test_a_layout_the_shuttles_cannot_come_to_in_time_is_refused_and_the_table_goes_on(monkeypatch):
    from aaspire_mas.baby import planar_port
    monkeypatch.setattr(planar_port, "LAY_OUT_S", -1.0)
    port, driver = table_port(HERE)
    before = port.graph
    port.lay_out(lay_out(flyways(example_line.table("lab")), THERE, 3)[0])
    said = [e[2] for e in ticks(port, 1)]
    assert "layout refused" in said and port.graph is before and port.new is None


def two_for_filling():
    """Shuttles 1 and 2 to Filling and on to Capping, 1 first; and how the table goes on from where it is."""
    port, driver = table_port({**HERE, "Filling": (60, 360, 90.0), "Capping": (120, 900, 0.0)})
    for x in (1, 2):
        port.submit(x, (x,), [(f"u{x}:fill", "Filling", 0.0, 9.0, True), (f"u{x}:cap", "Capping", 0.0, 9.0, True)], None, 0.0)

    def on(seconds: float) -> list:
        since = port._now
        return [e for k in range(1, round(seconds / 0.05) + 1) for e in port.tick(since + k * 0.05)]
    return port, driver, on


def test_the_next_shuttle_waits_beside_the_dock_turned_as_it_wants_and_is_in_it_soon_after_the_one_before_leaves():
    port, driver, on = two_for_filling()
    on(25)
    dock, r = port.graph.places[port.graph.docks["Filling"].place], driver.read()[2]
    assert port.at[1] == dock.name and port.at[2] == port.ready["Filling"]
    assert math.dist((r.x, r.y), (dock.x, dock.y)) < 0.32 and abs(math.degrees(r.rz) - 90) < 1
    left = port._now
    port.go(1, port._now)
    arrived = [when for when, x, what, dock in on(10) if (x, what, dock) == (2, "arrived", "Filling")]
    assert arrived and arrived[0] - left < 2.5 and driver.collisions == []


def test_a_shuttle_on_its_way_to_wait_beside_a_dock_that_becomes_free_goes_straight_in():
    port, driver, on = two_for_filling()
    while 1 not in port.docked or port.moving.get(2) != port.ready["Filling"]:
        on(0.05)
        assert port._now < 25 and port.at[2] != port.ready["Filling"]
    port.go(1, port._now)
    on(0.1)
    assert port.moving[2] == port.graph.docks["Filling"].place
    on(10)
    assert 2 in port.docked and driver.collisions == []
