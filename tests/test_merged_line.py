"""The two lines merged (mas-review.md, section 8, step 1): the planned line's product agent (quotes, bookings by
priority, travel; ``RecipeProduct``) on the AAS line's resource agents (each deciding from its module's AAS what it
can do), the unit's steps from its Process AAS's process graph (``aaspire_mas.line.tasks``). The example line's
modules, in this process and in simulated time, their skills simulated; as in test_graph_agent, two stand-ins
offer loading and unloading."""
import asyncio
from dataclasses import replace
import json
import time
from pathlib import Path
import sys

import pytest

pytest.importorskip("aas_model")

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(ROOT / "aseptic-line" / "cell" / "examples")]

import example_line                                                         # noqa: E402
from aaspire_mas import Runtime, SimClock, run                               # noqa: E402
from aaspire_mas.baby.product import RecipeProduct, Settings                 # noqa: E402
from aaspire_mas.line.aas import is_module, dock_point                          # noqa: E402
from aaspire_mas.line.execute import SimulatedExecutor                       # noqa: E402
from aaspire_mas.line.graph import Edge, GraphWalk, Process, read            # noqa: E402
from aaspire_mas.line.resource import ResourceAgent                          # noqa: E402
from aaspire_mas.line.story import stand_in                               # noqa: E402
from aaspire_mas.line.tasks import WalkGraph                                 # noqa: E402
from aaspire_mas.trace import MemoryTracer, verify                           # noqa: E402

HERE = Path(__file__).resolve().parent / "fixtures" / "graph"
VIAL = json.loads((HERE / "Vial2mL.json").read_text(encoding="utf-8"))
PROCESS = json.loads((HERE / "Vial2mLProcess.json").read_text(encoding="utf-8"))
LAB = "https://smartproductionlab.aau.dk/semantics/"
GOOD = {"Filling": {"FillResult": LAB + "InTolerance"}, "Inspection": {"InspectionResult": "Passed"}}
STEPS = ["Loading", "Filling", "Stoppering", "Capping", "Capture", "Unloading"]


@pytest.fixture(scope="module")
def line():
    resources, _ = example_line.build()
    modules = {k: v for k, v in resources.items() if is_module(v)}
    placed = [*modules.values(), example_line.table(), example_line.line(resources)]
    docks = {name: dock_point(placed, name) for name in modules}
    modules["LoadingModule"] = stand_in(modules["InspectionModule"], "LoadingModule", "Loading")
    modules["UnloadingModule"] = stand_in(modules["InspectionModule"], "UnloadingModule", "Unloading")
    return modules, docks


def produce(line, results: dict, units: int = 1, seconds: float = 1.0):
    modules, docks = line
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            agents = []
            for name, env in modules.items():
                agent = ResourceAgent(name.lower(), env, lambda env: SimulatedExecutor(seconds, results=results))
                agent.dock = docks.get(name)
                agents.append(agent)
            for agent in agents:
                await agent.start()
            vials = [RecipeProduct(f"vial-{n}", [], Settings(answer_seconds=1.0, again_seconds=0.5),
                                   graph=WalkGraph(GraphWalk(read(PROCESS, VIAL)))) for n in range(1, units + 1)]
            for vial in vials:
                await vial.start()
            await asyncio.wait_for(asyncio.gather(*(v.finished.wait() for v in vials)), 3600)
            await asyncio.sleep(0.5)
            return vials, runtime.tracer
    return run(main(), SimClock())


def test_a_planned_vial_walks_its_process_graph_on_the_aas_lines_resource_agents(line):
    (vial,), tracer = produce(line, GOOD)
    assert [(d.step, d.outcome) for d in vial.history] == [(s, "done") for s in STEPS], vial.history
    assert vial.complete
    assert [d.resource for d in vial.history][1:5] == ["fillingmodule", "stopperingmodule", "cappingmodule",
                                                       "inspectionmodule"]
    steps = {e["node"]: e.get("refines") for e in tracer.where(kind="unit") if e.get("event") == "step"}
    assert steps["Filling"] == "Steps/Step_0000" and steps["Capture"] == "Steps/Step_0003"
    chosen = [d for d in tracer.where(kind="decision") if d["what"] == "next step"]
    assert [d["step"] for d in chosen][:2] == ["Loading", "Filling"]       # planned, from the modules' quotes
    branch = next(d for d in tracer.where(kind="decision") if d["what"] == "branch at Filling")
    assert sorted(branch["chosen"]) == sorted(branch["alternatives"])     # InTolerance: every guarded edge on
    assert verify(tracer.entries)


def test_a_planned_vial_whose_fill_is_out_of_tolerance_ends_after_filling_unfinished(line):
    (vial,), tracer = produce(line, {})
    assert [d.step for d in vial.history] == ["Loading", "Filling"] and not vial.complete
    branch = next(d for d in tracer.where(kind="decision") if d["what"] == "branch at Filling")
    assert branch["chosen"] == [] and branch["why"] == ["Filling did not report InTolerance"]
    assert any(e.get("what") == "not finished" for e in tracer.where(kind="unit"))


def test_planned_vials_book_the_aas_lines_modules_around_each_other(line):
    vials, tracer = produce(line, GOOD, units=3)
    assert all(v.complete for v in vials), [[(d.step, d.outcome, d.detail) for d in v.history] for v in vials]
    fills = sorted((d.start, d.end) for v in vials for d in v.history if d.step == "Filling")
    assert all(a[1] <= b[0] + 1e-6 for a, b in zip(fills, fills[1:]))     # one at a time at the filler


def untimed(env: dict) -> dict:
    """``env`` with no ExpectedDuration for any skill: a module whose spec times none."""
    env = json.loads(json.dumps(env))
    for skill in next((s for s in env["submodels"] if s["idShort"] == "Skills"), {}).get("submodelElements") or []:
        if isinstance(skill.get("value"), list):
            skill["value"] = [e for e in skill["value"] if e["idShort"] != "ExpectedDuration"]
    return env


def timed(env: dict, skill: str, expression: str) -> dict:
    """``env`` with its skill's ExpectedDuration (as modreg writes it from the module's spec, modgen.timing)."""
    env = json.loads(json.dumps(env))
    skills = next(s for s in env["submodels"] if s["idShort"] == "Skills")
    found = next(e for e in skills["submodelElements"] if e["idShort"] == skill)
    found["value"] = [e for e in found["value"] if e["idShort"] != "ExpectedDuration"]
    found["value"].append({"modelType": "Property", "idShort": "ExpectedDuration", "valueType": "xs:string",
                           "value": expression})
    return env


def test_a_module_quotes_its_skills_expected_duration_for_the_steps_own_values(line):
    """The filling's Filling as its spec times it (needle down and up at the axis speed, the dose at the flow
    rate): the vial's 2 mL make 8.6 s, which the vial's plan and bookings count."""
    modules, docks = line
    timed_line = ({**{name: untimed(env) for name, env in modules.items()},
                   "FillingModule": timed(modules["FillingModule"], "Filling", "Volume / 1 + 6.6")}, docks)
    (vial,), tracer = produce(timed_line, GOOD)
    assert vial.complete
    planned = [o for d in tracer.where(kind="decision") if d["what"] == "next step" for o in d["plan"]
               if o["step"] == "Filling"]
    assert planned and all(o["duration"] == pytest.approx(8.6) for o in planned)
    others = [o for d in tracer.where(kind="decision") if d["what"] == "next step" for o in d["plan"] if o["step"] != "Filling"]
    assert all(o["duration"] == 0.0 for o in others)               # none in their AAS: the vial's estimate (none)


def test_a_module_corrects_its_expected_duration_by_the_runs_it_measured(line):
    """The filling expected at 8.6 s runs in 1 s (simulated): after the first vial's, the next vials' plans count
    1 s for it; the capping, which its AAS gives no time for, is quoted at what it measured too."""
    modules, docks = line
    timed_line = ({**modules, "FillingModule": timed(modules["FillingModule"], "Filling", "Volume / 1 + 6.6")},
                  docks)
    vials, tracer = produce(timed_line, GOOD, units=3)
    assert all(v.complete for v in vials)
    first = min(d.end for v in vials for d in v.history if d.step == "Filling")
    later = [o for d in tracer.where(kind="decision") if d["what"] == "next step" and d["time"] > first + 0.5
             for o in d["plan"]]
    assert [o["duration"] for o in later if o["step"] == "Filling"] and \
        all(o["duration"] == pytest.approx(1.0, abs=0.05) for o in later if o["step"] == "Filling")
    assert all(o["duration"] == pytest.approx(1.0, abs=0.05) for o in later if o["step"] == "Loading")


# On the planar table: one transport agent, a product agent per unit on its shuttle -------------------------------

AT = {"LoadingModule": "Infeed", "FillingModule": "Filling", "StopperingModule": "Stoppering",
      "CappingModule": "Capping", "InspectionModule": "Inspection", "UnloadingModule": "Outfeed"}


def landing(graph, *works: str):
    """The process graph as one is planned since D81: the shuttle set down for each of ``works`` and lifted after it."""
    for work in works:
        down, up = f"Landing_{work}", f"Levitating_{work}"
        graph.processes.update({down: Process(down, LAB + "Landing"), up: Process(up, LAB + "Levitating")})
        for e in graph.edges:
            if "MoveToPosition" in e.first and e.second == work:
                e.second = down
            elif e.first == work and "MoveToPosition" in e.second:
                e.first, last = up, Edge(work, up, e.outcome)
                e.outcome = ""
        graph.edges += [Edge(down, work), last]
    return graph


def on_the_table(line, results: dict, units: int = 3, shuttles: int = 3, table: str = "lab", lifts: dict | None = None,
                 lands: tuple[str, ...] = (), heavy: tuple[int, ...] = ()):
    pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                        exc_type=ImportError)
    from aaspire_mas.line.table import docks, route, settings, docks_by_pose, transport_agent
    modules, _ = line
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            at = docks(route(table))
            agents = []
            for name, env in modules.items():
                agent = ResourceAgent(name.lower(), env, lambda env: SimulatedExecutor(1.0, results=results, lifts=lifts))
                agent.dock = at[AT[name]]                     # placed at the lab table's docks
                agents.append(agent)
            for agent in agents:
                await agent.start()
            named = docks_by_pose(route(table), {a.address: a.dock for a in agents})
            transport = transport_agent("transport", table, named, shuttles=shuttles)
            await transport.start()
            land = transport.port.driver._driver.land
            transport.port.driver._driver.land = lambda x: refuse(x) if x in heavy else land(x)
            given = settings(table, "transport")
            vials = [RecipeProduct(f"vial-{n}", [], replace(given, answer_seconds=1.0, again_seconds=0.5),
                                   graph=WalkGraph(GraphWalk(landing(read(PROCESS, VIAL), *lands)))) for n in range(1, units + 1)]
            for vial in vials:
                await vial.start()
            await asyncio.wait_for(asyncio.gather(*(v.finished.wait() for v in vials)), 3600)
            await asyncio.sleep(0.5)
            return vials, transport, named, runtime.tracer
    return run(main(), SimClock())


def test_the_aas_lines_vials_ride_the_table_s_shuttles_from_dock_to_dock(line):
    vials, transport, named, tracer = on_the_table(line, GOOD)
    assert named == {name.lower(): dock for name, dock in AT.items()}           # by their points
    for vial in vials:
        assert vial.complete, [(d.step, d.outcome, d.detail) for d in vial.history]
        assert [d.step for d in vial.history] == STEPS
        carried = [e["to"] for e in tracer.where(agent=vial.address, kind="transport") if e.get("event") == "carried"]
        assert [t for t in carried if t != "wait"] == [d.resource for d in vial.history]   # to each step's module
        assert vial.shuttle in transport.port.shuttles
    assert transport.port.driver.collisions == []
    assert len({v.shuttle for v in vials}) == 3                                           # each on a shuttle


def refuse(shuttle: int):
    from planar.driver import DriverError
    raise DriverError(f"xbot {shuttle} does not land")


def test_a_shuttle_is_set_down_where_the_process_graph_lands_it_and_lifted_before_it_moves(line):
    """The planner says for which steps (plan D81): here Filling and Stoppering, no others."""
    vials, transport, _, tracer = on_the_table(line, GOOD, lands=("Filling", "Stoppering"))
    assert all(v.complete and [d.step for d in v.history] == STEPS for v in vials), [[(d.step, d.detail) for d in v.history] for v in vials]
    height = [(e["time"], e["shuttle"], e["event"] == "landed") for e in tracer.where(kind="table") if e["event"] in ("landed", "levitating")]
    assert len(height) == 2 * 2 * len(vials)
    carriers = {e["unit"]: e["shuttle"] for e in tracer.where(kind="table") if e["event"] == "docked"}
    for vial in vials:
        for done in vial.history:
            before = [down for t, shuttle, down in height if shuttle == carriers[vial.unit] and t <= done.start]
            during = [t for t, shuttle, _ in height if shuttle == carriers[vial.unit] and done.start < t < done.end]
            assert (before[-1:] == [True]) == (done.step in ("Filling", "Stoppering")) and not during, done.step
    assert transport.port.driver.collisions == [] and not any(r.landed for r in transport.port.driver.read().values())


def test_a_shuttle_that_does_not_land_goes_out_of_service_and_nobody_is_filled_there(line):
    """It stands on the only filling module's dock: blocked, for its own vial and those after it."""
    vials, transport, _, tracer = on_the_table(line, GOOD, lands=("Filling",), heavy=(2,))
    assert transport.out == {2} and transport.blocked == {"Filling"}
    filled = [v.complete for v in vials]
    assert filled.count(False) and all(("Filling" in [d.step for d in v.history if d.outcome == "done"]) == v.complete for v in vials)
    assert any(e["event"] == "out" and "does not land" in e["detail"] for e in tracer.where(kind="table"))


def test_the_unloading_module_lets_the_shuttle_go_while_it_still_carries_the_vial_to_its_nest(line):
    vials, transport, _, tracer = on_the_table(line, GOOD, lifts={"Inspection": 0.3})    # (the stand-ins' skill; the
    # loading and the inspection tell it too, and keep the shuttle)
    assert all(v.complete and v.shuttle is None and v.off_shuttle in transport.port.shuttles for v in vials)
    gone = {e["unit"]: e["time"] for e in tracer.where(kind="event") if e["event"] == "OffShuttle"}
    ends = {v.unit: v.history[-1].end for v in vials}
    assert gone.keys() == ends.keys() and all(0.5 < ends[u] - gone[u] < 0.8 for u in ends)       # the last 0.7 s without it
    assert not transport.units and not transport.to_clear and not transport.port.driver.collisions


def test_on_the_lab_s_layout_of_today_six_vials_take_turns_on_three_shuttles_and_no_queue_blocks(line):
    """The user, 21 Dec: the docks where the modules' points are (planar-controller lab-places.json, deploy
    places.yaml of 15 Dec) and queues that block no way (lab.json's Infeed queue round the corner did). Six
    vials, three shuttles: each vial through every module, the shuttles round again, none in another's way."""
    from aaspire_mas.baby.planned_line import _routes_dir
    if not (_routes_dir() / "lab-places.json").exists():
        pytest.skip("planar-controller has no lab-places.json")
    vials, transport, _, _ = on_the_table(line, GOOD, units=6, shuttles=3, table="lab-places")
    for vial in vials:
        assert vial.complete, [(d.step, d.outcome, d.detail) for d in vial.history]
        assert [d.step for d in vial.history] == STEPS
    assert transport.port.driver.collisions == []


class Server:
    """The AAS server, in memory: shells and their environments."""

    def __init__(self, envs: list[dict]):
        self.envs = {e["assetAdministrationShells"][0]["id"]: e for e in envs}
        self.url = "http://aas.invalid"

    def shells(self) -> list[dict]:
        return [e["assetAdministrationShells"][0] for e in self.envs.values()]

    def environment(self, shell) -> dict:
        return self.envs[shell["id"] if isinstance(shell, dict) else shell]


def test_the_manager_puts_the_modules_on_the_table_without_an_agent_per_shuttle_and_the_units_plan(line):
    pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                        exc_type=ImportError)
    from aaspire_mas.line.manager import Manager
    from aaspire_mas.line.planned import PlannedProduct
    from aaspire_mas.supervisor import Supervisor
    modules, _ = line
    shuttles = example_line.shuttles()
    # a second inspection module beside the line, at no dock (the dock at its point is the first one's)
    beside = stand_in(modules["InspectionModule"], "Inspection2Module", "Inspection")
    envs = [*modules.values(), beside, *shuttles.values(), example_line.table(), VIAL, PROCESS]

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            supervisor = Supervisor()
            await supervisor.start()
            manager = Manager("http://aas.invalid", executor="simulated", reconfigure=False, supervisor=supervisor,
                              table="lab", at={name.lower(): dock for name, dock in AT.items()})
            manager.server = Server(envs)
            manager.executor_for = lambda env: SimulatedExecutor(1.0, results=GOOD)
            await manager.start()
            try:
                await manager.place("Vial2mL", 3)
                await asyncio.wait_for(manager.batches[0].done.wait(), 3600)
                await asyncio.sleep(0.5)
                return manager, sorted(manager.resources()), list(manager.orders), manager.transport
            finally:
                await manager.stop()
    manager, resources, units, transport = run(main(), SimClock())
    assert resources == sorted([*(name.lower() for name in modules), "inspection2module"])   # none per shuttle or the table
    assert transport.docks == {name.lower(): dock for name, dock in AT.items()}
    assert transport.aas_id == example_line.table()["assetAdministrationShells"][0]["id"]    # it speaks as the table
    assert len(units) == 3 and all(isinstance(u, PlannedProduct) for u in units)
    assert all(u.complete and [d.step for d in u.history] == STEPS for u in units), \
        [[(d.step, d.outcome, d.detail) for d in u.history] for u in units]
    assert not any(d.resource == "inspection2module" for u in units for d in u.history)   # not on the table
    # the table moves as its AAS says, and quotes its travel by the AAS's formula; the units plan with the quotes
    assert transport.port.travel_time == "Route * TravelSlack + TravelOverhead"
    assert (transport.port.timing.speed, transport.port.timing.accel, transport.port.slack) == (0.5, 2.0, 1.3)
    assert all(u.planner.travel.times and u.travel_until > 0 for u in units)


def test_the_table_as_its_pmc_has_it_is_described_on_the_aas_server():
    """The user, 21 Dec: the table's configuration and its shuttles from the controller into the AAS as soon as the
    agents connect, so the UI and the agents know how many there are. The server had the lab table with six
    shuttles and a TravelSlack of its own; the PMC has 3 x 4 flyways and three shuttles: the table's AAS says so,
    the three shuttles have their AASs, the other three's are deleted, and how the shuttles move stays as it was."""
    from modreg import model
    from modreg.planar import Table, describe_all
    from modreg.plancheck import at, children
    from modreg.service import b64
    from aaspire_mas.line.aas import submodel
    from aaspire_mas.line.table import describe_table, motion

    before = [model.build(p) for p in describe_all(Table(columns=4, rows=3, shuttles=(1, 2, 3, 4, 5, 6), slack=1.5))]

    class Server:
        def __init__(self, envs):
            self.shells = {e["assetAdministrationShells"][0]["id"]: e["assetAdministrationShells"][0] for e in envs}
            self.submodels = {sm["id"]: sm for e in envs for sm in e["submodels"]}

        def listing(self, kind):
            return list(self.shells.values())

        def get(self, path):
            return next((sm for i, sm in self.submodels.items() if path == f"submodels/{b64(i)}"), None)

        def publish(self, env):
            self.submodels.update({sm["id"]: sm for sm in env["submodels"]})
            self.shells.update({s["id"]: s for s in env["assetAdministrationShells"]})
            return [f"PUT shells {s['id']}" for s in env["assetAdministrationShells"]]

        def remove(self, env):
            for s in env["assetAdministrationShells"]:
                del self.shells[s["id"]]
            return [f"DELETE shells {s['id']}" for s in env["assetAdministrationShells"]]

    server = Server(before)
    done = describe_table(server, 3, 4, (), [3, 1, 2])
    names = sorted(s["idShort"] for s in server.shells.values())
    assert names == ["PlanarShuttle1", "PlanarShuttle2", "PlanarShuttle3", "PlanarTable"], names
    assert sum(d.startswith("DELETE") for d in done) == 3
    table = next(s for s in server.shells.values() if s["idShort"] == "PlanarTable")
    env = {"assetAdministrationShells": [table],
           "submodels": [server.submodels[r["keys"][0]["value"]] for r in table["submodels"]]}
    entries = {e["idShort"]: (at(e, "Value") or {}).get("value") for e in children(submodel(env, "Parameters"))}
    assert (entries["Columns"], entries["Rows"]) == ("3", "4")
    assert motion(env)["TravelSlack"] == 1.5


def test_the_table_quotes_its_travel_by_the_formula_in_its_aas_when_asked():
    """The user, 18 Dec: the travel times are the transport agent's quotes, asked over the agents' transport, made
    by the formula in the table's AAS (TravelTime over the route graph's time, Route), as the modules quote their
    skills by theirs (ExpectedDuration)."""
    pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                        exc_type=ImportError)
    from aaspire_mas.baby.resource import requirement
    from aaspire_mas.baby.transport_agent import TRANSPORTING
    from aaspire_mas.line.table import motion, transport_agent
    from aaspire_mas.message import I40Message, new_id
    from aaspire_mas.protocols import quotes
    from aaspire_mas.protocols.travel import ANY_DOCK, legs_of
    table = example_line.table()
    entries = next(sm for sm in table["submodels"] if sm["idShort"] == "Parameters")["submodelElements"]
    formula = next(e for e in entries if e["idShort"] == "TravelTime")
    formula = next(v for v in formula["value"] if v["idShort"] == "Value")
    formula["value"] = "Route * 2 + 1"                                     # the table's AAS changed
    found = motion(table)
    assert found["TravelTime"] == "Route * 2 + 1" and found["Speed"] == 500.0 and found["TravelSlack"] == 1.3

    async def main():
        async with Runtime(tracer=MemoryTracer()):
            agent = transport_agent("transport", "lab", {}, moves=found)
            await agent.start()
            ask = I40Message(quotes.REQUEST, "vial-1", "transport", new_id(),
                             [requirement(TRANSPORTING), {"modelType": "Property", "idShort": "To", "valueType": "xs:string",
                                                          "value": ANY_DOCK}],
                             quotes.REQUESTER, quotes.PROVIDER, protocol=quotes.QUOTING)
            answer = await agent.answer(ask)
            route = agent.port.route_seconds()
            await agent.stop()
            return answer, route
    answer, route = run(main(), SimClock())
    quote = quotes.quotes_of([answer])[0]
    legs = legs_of(answer.elements)
    assert quote.doable and quote.valid_until > 0 and len(legs) == len(route) > 10
    assert all(leg["seconds"] == pytest.approx(route[(leg["fromDock"], leg["toDock"])] * 2 + 1, abs=1e-3)
               for leg in legs)


def order_aas(product_id: str, quantity: int, status: str = "Released") -> dict:
    """An Order AAS as the web UI's order manager writes it (Configurator/orders.ts, createOrder)."""
    def prop(name, value, kind="xs:string"):
        return {"modelType": "Property", "idShort": name, "valueType": kind, "value": str(value)}

    def link(name, kind, id_):
        return {"modelType": "ReferenceElement", "idShort": name,
                "value": {"type": "ModelReference", "keys": [{"type": kind, "value": id_}]}}
    aas_id = "https://smartproductionlab.aau.dk/aas/orders/o-1"
    sm_id = f"{aas_id}/submodels/OrderInformation"
    return {"assetAdministrationShells": [{
                "modelType": "AssetAdministrationShell", "id": aas_id, "idShort": "Order_o_1",
                "assetInformation": {"assetKind": "Instance", "assetType": "ProductionOrder"},
                "submodels": [{"type": "ModelReference", "keys": [{"type": "Submodel", "value": sm_id}]}]}],
            "submodels": [{"modelType": "Submodel", "id": sm_id, "idShort": "OrderInformation", "submodelElements": [
                prop("Schema", "production-order/1.0"), prop("OrderId", "o-1"), prop("Name", "Demo"),
                prop("Quantity", quantity, "xs:positiveInteger"), prop("Status", status),
                link("Product", "AssetAdministrationShell", product_id)]}]}


class Writable(Server):
    """An AAS server whose values are written."""

    def __init__(self, envs):
        super().__init__(envs)
        self.written = []

    def set_value(self, submodel_id, path, value):
        self.written.append((path, value))
        env = next(e for e in self.envs.values() if any(sm["id"] == submodel_id for sm in e["submodels"]))
        sm = next(sm for sm in env["submodels"] if sm["id"] == submodel_id)
        next(e for e in sm["submodelElements"] if e["idShort"] == path)["value"] = value


def test_a_released_order_aas_is_produced_once_the_line_starts_and_its_status_written_back(line):
    """The user, 18 Dec: an order placed with the web UI's order manager and released there (its Order AAS's
    Status Released) is taken by the agents; while the line is Idle its batch waits, and the line's start (the
    live view's) begins it. The Order AAS says InProduction, then Completed."""
    pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                        exc_type=ImportError)
    from aaspire_mas.gateway import IDLE, Gateway
    from aaspire_mas.line.manager import Manager
    from aaspire_mas.supervisor import Supervisor
    modules, _ = line
    vial_id = VIAL["assetAdministrationShells"][0]["id"]
    created, released = order_aas(vial_id, 2, "Created"), order_aas(vial_id, 2)
    envs = [*modules.values(), *example_line.shuttles().values(), example_line.table(), VIAL, PROCESS, created]

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            gateway = Gateway(runtime.transport, state=IDLE)
            await gateway.publish()
            supervisor = Supervisor()
            await supervisor.start()
            manager = Manager("http://aas.invalid", executor="simulated", reconfigure=False, supervisor=supervisor,
                              table="lab", at={name.lower(): dock for name, dock in AT.items()})
            manager.server = server = Writable(envs)
            manager.executor_for = lambda env: SimulatedExecutor(1.0, results=GOOD)
            await manager.start()
            try:
                await manager.sync()
                not_yet = list(manager.batches)                          # created, not released: not taken
                server.envs[released["assetAdministrationShells"][0]["id"]] = released   # the UI's Release
                await manager.sync()
                await runtime.clock.sleep(30.0)
                waiting = (len(manager.batches), len(manager.batches[0].units), manager.batches[0].paused)
                started = await gateway.command("start", "operator", "the demo")
                await asyncio.wait_for(manager.batches[0].done.wait(), 3600)
                await runtime.clock.sleep(1.0)
                return not_yet, waiting, started, list(server.written), manager.batches[0]
            finally:
                await manager.stop()
    not_yet, waiting, started, written, batch = run(main(), SimClock())
    assert not_yet == [] and waiting == (1, 0, True) and started["accepted"]
    assert len(batch.units) == 2 and all(u.complete for u in batch.units)
    assert written == [("Status", "InProduction"), ("Status", "Completed")]


def order_manager(server, supervisor, **options):
    from aaspire_mas.line.manager import Manager
    manager = Manager("http://aas.invalid", executor="simulated", reconfigure=False, supervisor=supervisor,
                      table="lab", at={name.lower(): dock for name, dock in AT.items()}, **options)
    manager.server = server
    manager.executor_for = lambda env: SimulatedExecutor(1.0, results=GOOD)
    return manager


def order_line(line, order: dict) -> "Writable":
    modules, _ = line
    return Writable([*modules.values(), *example_line.shuttles().values(), example_line.table(), VIAL, PROCESS, order])


def test_an_order_under_way_when_the_agents_stopped_is_released_again_by_a_person_and_its_rest_is_made(line):
    """What was made is counted from the units' own AASs in the journal, which refer to the order. The agents started
    again do not go on by themselves: vials may stand on the shuttles."""
    pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                        exc_type=ImportError)
    from aaspire_mas.journal import JournalTracer, MemoryJournal, Recorder
    from aaspire_mas.supervisor import Child, Supervisor
    vial_id = VIAL["assetAdministrationShells"][0]["id"]
    order = order_aas(vial_id, 5)
    order_id = order["assetAdministrationShells"][0]["id"]
    server, journal = order_line(line, order), MemoryJournal()

    async def agents(until):
        async with Runtime(tracer=JournalTracer()) as runtime:
            supervisor = Supervisor()
            await supervisor.start()
            await supervisor.supervise(Child("recorder", lambda previous: Recorder(journal)))
            manager = order_manager(server, supervisor, journal=journal)
            await manager.start()
            try:
                await manager.sync()
                return await until(manager, runtime.clock)
            finally:
                await manager.stop()

    async def two_made(manager, clock):
        while sum(d["status"] == "OK" for d in await journal.instances(batch=order_id)) < 2:
            await clock.sleep(0.5)

    async def started_again(manager, clock):
        await clock.sleep(30.0)
        assert manager.batches == []                                  # nothing by itself
        ended = sum(d["status"] != "InProcess" for d in await journal.instances(batch=order_id))
        begun = len(await journal.instances(batch=order_id))
        server.set_value(f"{order_id}/submodels/OrderInformation", "Status", "Released")       # a person's
        await manager.sync()
        batch = manager.batches[0]
        await asyncio.wait_for(batch.done.wait(), 3600)
        await clock.sleep(1.0)
        return ended, begun, batch

    run(agents(two_made), SimClock())
    assert server.written == [("Status", "InProduction")]
    ended, begun, batch = run(agents(started_again), SimClock())
    assert 2 <= ended < begun <= 5
    assert batch.quantity == 5 - ended and [u.address.rpartition("-")[2] for u in batch.units] == [str(n) for n in range(begun + 1, begun + batch.quantity + 1)]
    assert sum(d["status"] == "OK" for d in journal.units.values()) == 5
    assert [v for _, v in server.written] == ["InProduction", "Interrupted", "Released", "InProduction", "Completed"]


def test_an_order_that_ends_has_its_batch_record_written(line, tmp_path):
    pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                        exc_type=ImportError)
    from aaspire_mas.journal import JournalTracer, MemoryJournal, Recorder
    from aaspire_mas.supervisor import Child, Supervisor
    order = order_aas(VIAL["assetAdministrationShells"][0]["id"], 2)
    order["assetAdministrationShells"][0]["assetInformation"]["globalAssetId"] = "https://smartproductionlab.aau.dk/orders/o-1"
    server, journal = order_line(line, order), MemoryJournal()

    async def main():
        async with Runtime(tracer=JournalTracer()) as runtime:
            supervisor = Supervisor()
            await supervisor.start()
            await supervisor.supervise(Child("recorder", lambda previous: Recorder(journal)))
            manager = order_manager(server, supervisor, journal=journal, records=tmp_path)
            await manager.start()
            try:
                await manager.sync()
                await asyncio.wait_for(manager.batches[0].done.wait(), 3600)
                for _ in range(400):                                  # its files are written by a thread, in real time
                    if list(tmp_path.glob("*.html")):
                        break
                    await asyncio.to_thread(time.sleep, 0.05)
            finally:
                await manager.stop()
    run(main(), SimClock())
    written, = tmp_path.glob("*.aasx")
    page = written.with_suffix(".html").read_text(encoding="utf-8")
    assert "2 units: 2 OK" in page and "To look into" not in page
    assert server.written[-1] == ("Status", "Completed")


def test_while_the_other_orchestrator_is_in_charge_the_agents_take_no_order(line):
    pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                        exc_type=ImportError)
    from aaspire_mas.behaviour_tree import Tree
    from aaspire_mas.gateway import IDLE, Gateway
    from aaspire_mas.line.manager import NotInCharge
    from aaspire_mas.supervisor import Supervisor
    vial_id = VIAL["assetAdministrationShells"][0]["id"]
    server = order_line(line, order_aas(vial_id, 1))

    async def at_rest(method, url, *_, **__):                 # bt-controller, with nothing to do
        return 200, {"state": "IDLE"}

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            gateway = Gateway(runtime.transport, state=IDLE, tree=Tree("http://bt", ask=at_rest))
            assert (await gateway.switch("bt", "operator", "the other one today"))["accepted"]
            supervisor = Supervisor()
            await supervisor.start()
            manager = order_manager(server, supervisor)
            await manager.start()
            try:
                said = await manager.sync()
                with pytest.raises(NotInCharge, match="bt"):
                    await manager.place(vial_id, 1)
                left = list(manager.batches), list(server.written)
                assert (await gateway.switch("mas", "operator", "back to the agents"))["accepted"]
                again = await manager.sync()
                return said, left, again, list(manager.batches)
            finally:
                await manager.stop()
    said, left, again, batches = run(main(), SimClock())
    assert left == ([], []) and any("left to the orchestrator bt" in line for line in said)
    assert len(batches) == 1 and any("taken again" in line for line in again)


def test_on_the_aas_line_a_refill_is_a_persons_and_done_when_they_say_so(line):
    from aaspire_mas.governance import order
    from aaspire_mas.protocols.refill import Asks, Refiller
    from aaspire_mas.protocols.stock import REFILL, Stock
    env = line[0]["StopperingModule"]

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            operator = Refiller("operator", 100, 20, person=True)
            await operator.start()
            module = ResourceAgent("stoppering", env, lambda env: SimulatedExecutor(1.0))
            module.stocks, module.asks = {"Stoppers": Stock("Stoppers", 7, low=2, level=2)}, Asks()
            await module.start()
            await module.clock.sleep(300)                      # (longer than they said: nobody pretends that it is done)
            before = module.stock_state()["Stoppers"]
            answer = await order(runtime.transport, "stoppering", REFILL, "the operator", "a fresh bag", stock="Stoppers", count=7)
            await module.clock.sleep(2)
            return before, answer, module.stock_state()["Stoppers"], operator
    before, answer, after, operator = run(main(), SimClock())
    assert (before["left"], before["coming"]["by"]) == (2, "operator")
    assert answer["accepted"] and after["left"] == 7 and "coming" not in after
    assert operator.trip is None and operator.reach > 100      # what it learned for its next bid
