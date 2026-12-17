"""A unit's steps from its product's AAS for the planner (``aaspire_mas.line.tasks``): the process graph of its Process
AAS and its bill of processes, behind the planner's Graph."""
import json
from pathlib import Path

from aaspire_mas.line.bop import Walk, read as read_bop
from aaspire_mas.line.graph import GraphWalk, read as read_graph
from aaspire_mas.line.tasks import WalkGraph
from aaspire_mas.protocols import bidding as b

FIXTURES = Path(__file__).resolve().parent / "fixtures"
GRAPH_VIAL = json.loads((FIXTURES / "graph" / "Vial2mLAAS.json").read_text(encoding="utf-8"))
PROCESS = json.loads((FIXTURES / "graph" / "Vial2mLProcessAAS.json").read_text(encoding="utf-8"))
BOP_VIAL = json.loads((FIXTURES / "bop" / "Vial2mLAAS.json").read_text(encoding="utf-8"))
LAB = "https://smartproductionlab.aau.dk/semantics/"


def test_the_process_graphs_work_is_planned_ahead_with_the_handling_between_taken_as_done():
    graph = WalkGraph(GraphWalk(read_graph(PROCESS, GRAPH_VIAL)))
    assert sorted(graph.tasks) == ["Capping", "Capture", "Filling", "Loading", "Stoppering", "Unloading"]
    filling = graph.tasks["Filling"]
    assert filling.keys == [b.EVERY_RESOURCE] and filling.skill == "Filling" and filling.refines == "Steps/Step_0000"
    assert filling.elements[0]["idShort"] != "RequiredCapability"          # the product's own requirement, its values in
    assert [t.id for t in graph.ready()] == ["Loading"]
    assert [t.id for t in graph.within(3)] == ["Loading", "Filling", "Stoppering", "Capping"]
    assert [t.id for t in graph.ready(["Loading", "Filling"])] == ["Stoppering"]
    assert graph.before("Capping") == ["Loading", "Filling", "Stoppering"]
    assert graph.advance()[0]["chosen"] == ["Occupying_LoadingStation", "Occupying_planarTableShuttle1", "MoveToPosition"]
    assert graph.complete("Loading") == [] and [t.id for t in graph.ready()] == ["Filling"]


def test_a_fill_in_tolerance_takes_the_branch_and_one_out_of_it_ends_the_graph_unfinished():
    good = WalkGraph(GraphWalk(read_graph(PROCESS, GRAPH_VIAL)))
    good.complete("Loading")
    taken = good.complete("Filling", {"FillResult": LAB + "InTolerance"})
    assert taken[0]["what"] == "branch at Filling" and sorted(taken[0]["chosen"]) == sorted(taken[0]["alternatives"])
    for step in ("Stoppering", "Capping", "Capture"):
        assert not good.finished
        good.complete(step, {"InspectionResult": "Passed"})
    good.complete("Unloading")
    assert good.finished and good.ended
    bad = WalkGraph(GraphWalk(read_graph(PROCESS, GRAPH_VIAL)))
    bad.complete("Loading")
    taken = bad.complete("Filling", {})
    assert taken[0]["chosen"] == [] and taken[0]["why"] == ["Filling did not report InTolerance"]
    assert bad.ready() == [] and bad.ended and not bad.finished


def test_a_bill_of_processes_is_planned_along_its_expected_branches_with_its_steps_durations():
    graph = WalkGraph(Walk(read_bop(BOP_VIAL), 1))
    assert [t.id for t in graph.ready()] == ["Filling"]
    assert [t.id for t in graph.within(3)] == ["Filling", "CheckWeight", "Stoppering", "Capping"]
    assert graph.tasks["Filling"].duration == 10.0 and graph.tasks["CheckWeight"].skill == "Weighing"
    assert graph.remaining() == 29.0                                        # the expected path: unloaded, not rejected
    graph.complete("Filling", {"FillVolume": 2.0})
    assert graph.remaining() == 19.0 and "Filling" in graph.done
