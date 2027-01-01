"""A product agent walks its Process AAS's process graph (aaspire-internal ppr-planning.md 10.6): pddl-planner's
export of the vial on the whole line (17 Dec: loading, filling, stoppering, capping, the inspection, unloading, with
the moves and the claims between them), on the example line's modules, in this process and in simulated time, the
skills simulated. The example line has no loading or unloading module: two stand-ins, copies of the inspection
module, offer them. The walk's rules first, on graphs made here.

The fixtures: ``Vial2mL.json`` is aas-model's example on the execution-model branch (5434de2), and
``Vial2mLProcess.json`` the graph pddl-planner's sequential exporter writes for it on that branch (3894f0d, ENHSP),
as its own test of the whole line plans it.
"""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import sys

import pytest

pytest.importorskip("aas_model")

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(ROOT / "aseptic-line" / "cell" / "examples")]

import example_line                                                         # noqa: E402
from aaspire_mas import Runtime, SimClock, run                               # noqa: E402
from aaspire_mas.line.aas import Offer, is_module, dock_point                   # noqa: E402
from aaspire_mas.line.execute import SimulatedExecutor, simulated_fill       # noqa: E402
from aaspire_mas.line.graph import (ALL, SKIPPED, SUCCEEDED, Edge, GraphWalk, Process,   # noqa: E402
                                    ProcessGraph, read)
from aaspire_mas.line.product import RECEIVE, RELEASE, TRANSPORT, ProductAgent    # noqa: E402
from aaspire_mas.line.resource import ResourceAgent                          # noqa: E402
from aaspire_mas.protocols.fill import Fill                                  # noqa: E402
from aaspire_mas.trace import MemoryTracer, verify                           # noqa: E402

HERE = Path(__file__).resolve().parent / "fixtures" / "graph"
VIAL = json.loads((HERE / "Vial2mL.json").read_text(encoding="utf-8"))
PROCESS = json.loads((HERE / "Vial2mLProcess.json").read_text(encoding="utf-8"))
LAB = "https://smartproductionlab.aau.dk/semantics/"
GOOD = {"Filling": {"FillResult": LAB + "InTolerance"}, "Inspection": {"InspectionResult": "Passed"}}
STEPS = ["Loading", "Filling", "Stoppering", "Capping", "Capture", "Unloading"]


# The graph and its rules ------------------------------------------------------------------------------------

def test_the_exported_graph_refines_the_four_steps_with_the_products_own_requirements():
    graph = read(PROCESS, VIAL)
    refining = {p.id: p.refines for p in graph.processes.values() if p.refines}
    assert refining == {"Filling": "Steps/Step_0000", "Stoppering": "Steps/Step_0001", "Capping": "Steps/Step_0002",
                        "Capture": "Steps/Step_0003"}
    work = sorted(p.id for p in graph.processes.values() if not p.handling)
    assert work == sorted(STEPS)
    filling = graph.processes["Filling"].required          # the product's, with its values, not the process's bare one
    assert [e["idShort"] for e in filling["value"]][:2] == ["Capability", "PropertySet"]
    assert graph.processes["Loading"].required["idShort"] == "RequiredCapability"
    walk = GraphWalk(graph)
    assert {p.id for p in walk.passing()} == {"Occupying_LoadingModule", "Occupying_planarTableShuttle1", "MoveToPosition"}
    assert [p.id for p in walk.ready()] == ["Loading"]


def test_a_shuttle_s_landing_is_handling_and_the_simulated_fill_decides_the_branch_after_it():
    """The graphs planned since D81 land the shuttle at Filling and branch on what the fill became."""
    names = ["MoveToPosition", "Landing", "Filling", "Levitating", "Stoppering", "Rejecting"]
    graph = ProcessGraph("made here", {n: Process(n, LAB + n) for n in names}, [
        Edge("MoveToPosition", "Landing"), Edge("Landing", "Filling"), Edge("Filling", "Levitating", LAB + "InTolerance"),
        Edge("Levitating", "Stoppering"), Edge("Filling", "Rejecting", LAB + "OutOfTolerance")])
    walk = GraphWalk(graph)
    assert [p.id for p in walk.passing()] == ["MoveToPosition", "Landing"] and [p.id for p in walk.ready()] == ["Filling"]
    offer = Offer("FillingModule", "Filling", "Filling", True, {"Volume": 2.0})
    assert simulated_fill(offer) == {"FillWeight": 2.0} and simulated_fill(replace(offer, arguments={})) == {}
    walk.complete("Filling", {**simulated_fill(offer), "FillResult": Fill(2.0, 1.9, 2.1).result(2.0)})
    assert [p.id for p in walk.passing()] == ["Levitating"] and [p.id for p in walk.ready()] == ["Stoppering"]
    assert walk.skipped == ["Rejecting"]


def test_the_shuttle_is_down_for_the_work_between_its_landing_and_its_levitating():
    """Also where an edge leads past the levitating (a claim made while the step before it ran)."""
    names = ["Loading", "Landing", "Filling", "Topping", "Levitating", "Occupying", "Capping", "Landing_2", "Stoppering"]
    graph = ProcessGraph("made here", {n: Process(n, LAB + n.partition("_")[0]) for n in names}, [
        Edge(*pair) for pair in (("Loading", "Landing"), ("Landing", "Filling"), ("Filling", "Topping"), ("Topping", "Levitating"),
                                 ("Filling", "Occupying"), ("Levitating", "Capping"), ("Occupying", "Capping"), ("Capping", "Landing_2"),
                                 ("Landing_2", "Stoppering"))])
    assert {n for n in names if not graph.processes[n].handling and graph.landed(n)} == {"Filling", "Topping", "Stoppering"}


def inspections(join: str = ALL) -> ProcessGraph:
    """Capping, then two inspections in parallel; unloading if both passed, rejecting if either failed."""
    def p(name, capability=None, join_="Any"):
        return Process(name, LAB + (capability or name), join=join_)
    processes = {x.id: x for x in [p("Capping"), p("InspectTop", "Inspection"), p("InspectSide", "Inspection"),
                                   p("Unloading", join_=join), p("Rejecting")]}
    edges = [Edge("Capping", "InspectTop"), Edge("Capping", "InspectSide")]
    for check in ("InspectTop", "InspectSide"):
        edges += [Edge(check, "Unloading", outcome=LAB + "Passed"), Edge(check, "Rejecting", outcome=LAB + "Failed")]
    return ProcessGraph("Inspections", processes, edges)


@pytest.mark.parametrize("top, side, runs", [("Passed", "Passed", "Unloading"), ("Passed", "Failed", "Rejecting"),
                                             ("Failed", "Passed", "Rejecting"), ("Failed", "Failed", "Rejecting")])
def test_after_two_parallel_inspections_unloading_joins_on_all_and_rejecting_on_any(top, side, runs):
    walk = GraphWalk(inspections())
    walk.complete("Capping")
    assert [p.id for p in walk.ready()] == ["InspectTop", "InspectSide"]
    walk.complete("InspectTop", {"InspectionResult": LAB + top})
    walk.complete("InspectSide", {"InspectionResult": side})
    assert [p.id for p in walk.ready()] == [runs]
    other = {"Unloading", "Rejecting"} - {runs}
    assert walk.state[other.pop()] == SKIPPED
    walk.complete(runs)
    assert walk.ended and walk.finished


def test_without_a_join_a_unit_with_one_failed_inspection_would_also_be_unloaded():
    """Why such a graph must state its Joins (spec 17.8, graph.join): without one, one true edge is enough."""
    walk = GraphWalk(inspections(join="Any"))
    walk.complete("Capping")
    walk.complete("InspectTop", {"InspectionResult": "Passed"})
    walk.complete("InspectSide", {"InspectionResult": "Failed"})
    assert [p.id for p in walk.ready()] == ["Unloading", "Rejecting"]


@pytest.mark.parametrize("result, runs, skipped", [("InTolerance", "Unloading", "Rejecting"),
                                                    ("OutOfTolerance", "Rejecting", "Unloading")])
def test_after_two_branches_what_they_share_runs_once_with_no_join_stated(result, runs, skipped):
    """The filling slice (spec 17.7): the shuttle is released after unloading or after rejecting, whichever ran."""
    processes = {n: Process(n, LAB + c) for n, c in [("Filling", "Filling"), ("Unloading", "Unloading"),
                                                     ("Rejecting", "Rejecting"), ("ReleaseShuttle", "Releasing")]}
    walk = GraphWalk(ProcessGraph("Slice", processes, [
        Edge("Filling", "Unloading", outcome=LAB + "InTolerance"), Edge("Filling", "Rejecting", outcome=LAB + "OutOfTolerance"),
        Edge("Unloading", "ReleaseShuttle"), Edge("Rejecting", "ReleaseShuttle")]))
    walk.complete("Filling", {"FillResult": LAB + result})
    assert [p.id for p in walk.ready()] == [runs] and walk.state[skipped] == SKIPPED
    assert walk.passing() == []                                        # not before the branch taken has ended
    walk.complete(runs)
    assert [p.id for p in walk.passing()] == ["ReleaseShuttle"]


def test_a_join_is_read_from_the_process_aas():
    environment = json.loads(json.dumps(PROCESS))
    structures = next(s for s in environment["submodels"] if s["idShort"] == "ProcessStructures")
    processes = next(e for e in structures["submodelElements"][0]["value"] if e["idShort"] == "Processes")
    next(p for p in processes["value"] if p["idShort"] == "Unloading")["value"].append(
        {"modelType": "Property", "idShort": "Join", "valueType": "xs:string", "value": "All"})
    joins = {p.id: p.join for p in read(environment, VIAL).processes.values()}
    assert joins["Unloading"] == ALL and joins["Loading"] == "Any"


def test_the_agents_do_not_overlap_two_processes_an_edge_lets_overlap():
    """The way to a dock may start before the claim of it has ended and ends no earlier (plan D82): the agents take the
    claim first, as without the Relations, and an EndToEnd edge alone does not decide that its second runs."""
    environment = json.loads(json.dumps(PROCESS))
    structures = next(s for s in environment["submodels"] if s["idShort"] == "ProcessStructures")
    precedes = next(e for e in structures["submodelElements"][0]["value"] if e["idShort"] == "Precedes")
    plain = next(e for e in precedes["value"] if e["modelType"] == "RelationshipElement")
    precedes["value"].remove(plain)
    for relation in ("StartToStart", "EndToEnd"):
        precedes["value"].append({**plain, "idShort": f"{plain['idShort']}_{relation}",
                                  "modelType": "AnnotatedRelationshipElement",
                                  "annotations": [{"modelType": "Property", "idShort": "Relation",
                                                   "valueType": "xs:string", "value": relation}]})
    edges = read(environment, VIAL).edges
    assert sorted(e.relation for e in edges if e.relation) == ["EndToEnd", "StartToStart"]

    processes = {n: Process(n, LAB + c) for n, c in [("Check", "Inspection"), ("Claim", "Occupying"), ("Way", "Unloading")]}
    walk = GraphWalk(ProcessGraph("Way", processes, [
        Edge("Check", "Claim", outcome=LAB + "Passed"), Edge("Claim", "Way", relation="EndToEnd"), Edge("Check", "Way")]))
    walk.complete("Check", {"InspectionResult": "Failed"})
    assert walk.state["Claim"] == SKIPPED and [p.id for p in walk.ready()] == ["Way"]


@pytest.mark.parametrize("change, said", [
    (lambda s: s.update(idShort="ProcessStructure"), "planned anew"),
    (lambda s: s["submodelElements"].append({**s["submodelElements"][0], "idShort": "Other"}), "holds 2 structures"),
    (lambda s: s.update(submodelElements=[]), "holds 0 structures")])
def test_a_process_graph_the_agents_cannot_take_is_refused_not_taken_for_none(change, said):
    environment = json.loads(json.dumps(PROCESS))
    change(next(s for s in environment["submodels"] if s["idShort"] == "ProcessStructures"))
    with pytest.raises(ValueError, match=said):
        read(environment, VIAL)


def test_an_outcome_not_reported_stops_the_unit_and_a_cycle_is_refused():
    """Neither of InspectTop's guards holds: the unit is neither unloaded nor rejected, but ends unfinished (17.6:
    what the graph does not foresee stops the unit)."""
    walk = GraphWalk(inspections())
    walk.complete("Capping")
    walk.complete("InspectTop", {})
    walk.complete("InspectSide", {"InspectionResult": "Passed"})
    assert walk.ready() == [] and walk.ended and not walk.finished
    assert walk.state["Unloading"] == walk.state["Rejecting"] == SKIPPED
    assert "InspectTop did not report Passed" in walk.why.values()
    looped = inspections()
    looped.edges.append(Edge("Rejecting", "Capping"))
    environment = {"assetAdministrationShells": [{"idShort": "Looped"}], "submodels": []}
    assert read(environment) is None                                   # no ProcessStructures: no graph
    with pytest.raises(ValueError, match="cycle"):
        from aaspire_mas.line.graph import _acyclic
        _acyclic(looped)


# The agent on the graph --------------------------------------------------------------------------------------

def stand_in(env: dict, name: str, capability: str) -> dict:
    text = json.dumps(env).replace("InspectionModule", name).replace('/semantics/Inspection"', f'/semantics/{capability}"')
    old = env["assetAdministrationShells"][0]["id"]
    return json.loads(text.replace(old, old + name))


@pytest.fixture(scope="module")
def line():
    resources, _ = example_line.build()
    modules = {k: v for k, v in resources.items() if is_module(v)}
    placed = [*modules.values(), example_line.table(), example_line.line(resources)]
    docks = {name: dock_point(placed, name) for name in modules}
    modules["LoadingModule"] = stand_in(modules["InspectionModule"], "LoadingModule", "Loading")
    modules["UnloadingModule"] = stand_in(modules["InspectionModule"], "UnloadingModule", "Unloading")
    return modules, example_line.shuttles(), docks


def produce(line, results: dict, docks: dict | None = None, shuttles: bool = False, process=PROCESS):
    modules, carriers, placed = line
    docks = {**placed, **(docks or {})}
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            executors = {name: SimulatedExecutor(1.0, results=results) for name in [*modules, *carriers]}
            agents = []
            for name, env in [*modules.items(), *(carriers.items() if shuttles else [])]:
                agent = ResourceAgent(name.lower(), env, lambda env, n=name: executors[n])
                agent.dock = docks.get(name) if shuttles else None
                agents.append(agent)
            for agent in agents:
                await agent.start()
            vial = ProductAgent("vial-1", VIAL, lambda: [a.address for a in agents], answer_seconds=2,
                                again_seconds=0.2, process=process)
            await vial.start()
            await asyncio.wait_for(vial.finished.wait(), 600)
            await asyncio.sleep(0.5)
            return vial, runtime.tracer, executors
    return run(main(), SimClock())


def test_a_vial_walks_the_graph_and_each_step_is_recorded_with_the_product_step_it_refines(line):
    vial, tracer, _ = produce(line, GOOD)
    assert [(d.step, d.outcome) for d in vial.history] == [(s, "done") for s in STEPS]
    assert vial.complete and vial.walk.finished
    assert [d.resource for d in vial.history][1:5] == ["FillingModule", "StopperingModule", "CappingModule",
                                                       "InspectionModule"]
    steps = {e["node"]: e.get("refines") for e in tracer.where(kind="unit") if e.get("event") == "step"}
    assert steps == {"Loading": None, "Filling": "Steps/Step_0000", "Stoppering": "Steps/Step_0001",
                     "Capping": "Steps/Step_0002", "Capture": "Steps/Step_0003", "Unloading": None}
    handled = [p for e in tracer.where(kind="plan") if e.get("event") == "handling" for p in e["processes"]]
    assert len(handled) == 21 and len(set(handled)) == 21               # every move and claim, once
    branch = next(d for d in tracer.where(kind="decision") if d["what"] == "branch at Filling")
    assert sorted(branch["chosen"]) == sorted(branch["alternatives"])  # InTolerance: every guarded edge on
    assert verify(tracer.entries)


def test_a_fill_not_reported_in_tolerance_stops_the_unit_after_filling(line):
    vial, tracer, _ = produce(line, {})
    assert [d.step for d in vial.history] == ["Loading", "Filling"]
    assert not vial.complete
    branch = next(d for d in tracer.where(kind="decision") if d["what"] == "branch at Filling")
    assert branch["chosen"] == [] and "Filling did not report InTolerance" in branch["why"]
    assert any(e.get("what") == "not finished" for e in tracer.where(kind="unit"))


def test_a_planned_move_is_not_made_where_the_unit_already_is_at_the_next_dock(line):
    """Stoppering at the filling module's own point (as a module offering both would be): the graph's move between
    them is taken as done, and nothing carries the vial."""
    _, _, placed = line
    vial, _, executors = produce(line, GOOD, docks={"StopperingModule": placed["FillingModule"]}, shuttles=True)
    assert vial.complete, [(d.step, d.outcome, d.detail) for d in vial.history]
    steps = [d.step for d in vial.history]
    assert steps[steps.index("Filling") + 1] == "Stoppering"            # no Transporting between
    assert steps[:2] == ["Loading", RECEIVE] and steps[-1] == RELEASE and TRANSPORT in steps   # loading: no dock
    shuttle = next(d.resource for d in vial.history if d.step == TRANSPORT)
    moves = [args for skill, args in executors[shuttle].ran if skill == "MoveToPosition"]
    assert len(moves) == len(set(map(lambda a: tuple(sorted(a.items())), moves)))        # never back to a point
