"""A product agent walks its product's bill of processes: the extended vial (Production Sequence
4.0: filling, the weight check, stoppering, capping, the two inspections in either order, the release
on both results) on the example line's modules, in this process and in simulated time, the skills
simulated. The example line has no module for Weighing or Handling (the weight check, unloading and
rejecting): two stand-ins, copies of the inspection module under ids of their own, offer them.
"""
import asyncio
import json
from pathlib import Path
import sys

import pytest

pytest.importorskip("aas_model")

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(ROOT / "aseptic-line" / "cell" / "examples")]

import example_line                                                         # noqa: E402
from aaspire_mas import Runtime, SimClock, run                               # noqa: E402
from aaspire_mas.line.aas import is_module                                   # noqa: E402
from aaspire_mas.line.execute import SimulatedExecutor                       # noqa: E402
from aaspire_mas.line.product import ProductAgent                            # noqa: E402
from aaspire_mas.line.resource import ResourceAgent                          # noqa: E402
from aaspire_mas.trace import MemoryTracer, verify                           # noqa: E402

VIAL = json.loads((Path(__file__).resolve().parent / "fixtures" / "bop" / "Vial2mLAAS.json").read_text(encoding="utf-8"))
FILLED_AND_CLOSED = ["Filling", "CheckWeight", "Stoppering", "Capping"]


def stand_in(env: dict, name: str, capability: str) -> dict:
    """``env`` (the inspection module's AAS) as a module of its own that offers ``capability`` instead."""
    text = json.dumps(env).replace("InspectionModuleAAS", name).replace('/semantics/Inspection"', f'/semantics/{capability}"')
    old = env["assetAdministrationShells"][0]["id"]
    return json.loads(text.replace(old, old + name))


@pytest.fixture(scope="module")
def modules():
    resources, _ = example_line.build()
    found = {k: v for k, v in resources.items() if is_module(v)}
    found["WeighingModuleAAS"] = stand_in(found["InspectionModuleAAS"], "WeighingModuleAAS", "Weighing")
    found["UnloadingModuleAAS"] = stand_in(found["InspectionModuleAAS"], "UnloadingModuleAAS", "Handling")
    return found


def produce(modules: dict, inspection: dict):
    """One vial; the inspections report ``inspection``. Its history, its trace, whether it finished."""
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            agents = [ResourceAgent(name.lower(), env, lambda env, n=name: SimulatedExecutor(
                1.0, results={"Inspection": inspection} if n == "InspectionModuleAAS" else {})) for name, env in modules.items()]
            for agent in agents:
                await agent.start()
            vial = ProductAgent("vial-1", VIAL, lambda: [a.address for a in agents], answer_seconds=2)
            await vial.start()
            await asyncio.wait_for(vial.finished.wait(), 600)
            return vial, runtime.tracer
    return run(main(), SimClock())


def test_a_vial_that_passes_both_inspections_is_unloaded(modules):
    vial, tracer = produce(modules, {"TopPassed": True, "SidePassed": True})
    assert [(d.step, d.resource, d.outcome) for d in vial.history] == [
        ("Filling", "FillingModuleAAS", "done"), ("CheckWeight", "WeighingModuleAAS", "done"),
        ("Stoppering", "StopperingModuleAAS", "done"), ("Capping", "CappingModuleAAS", "done"),
        ("InspectTop", "InspectionModuleAAS", "done"), ("InspectSide", "InspectionModuleAAS", "done"),
        ("Unload", "UnloadingModuleAAS", "done")]
    assert vial.complete and vial.walk.outputs["InspectTop"] == {"TopPassed": "True"}
    mine = tracer.where(unit=vial.unit, kind="decision")
    branches = [(d["step"], d["chosen"], d["value"]) for d in mine if d["what"].startswith("branch")]
    assert branches == [("TopOK", "TopPassed", "True"), ("SideOK", "Released", "True")]
    nexts = [d for d in mine if d["what"] == "next step"]
    assert nexts[0]["chosen"] == "Filling" and nexts[0]["frontier"] == ["CheckWeight", "Stoppering", "Capping"]
    assert nexts[4]["alternatives"] == ["InspectTop", "InspectSide"]               # either order: chosen, journaled
    assert [d["remaining"] for d in nexts] == sorted((d["remaining"] for d in nexts), reverse=True)
    assert verify(tracer.entries)


def test_a_vial_whose_side_inspection_fails_is_rejected(modules):
    vial, tracer = produce(modules, {"TopPassed": True, "SidePassed": False})
    assert [d.step for d in vial.history] == FILLED_AND_CLOSED + ["InspectTop", "InspectSide", "RejectSide"]
    assert vial.complete
    branches = [d["chosen"] for d in tracer.where(unit=vial.unit, kind="decision") if d["what"].startswith("branch")]
    assert branches == ["TopPassed", "SideFailed"]


def test_a_vial_without_the_inspections_results_is_never_released(modules):
    vial, tracer = produce(modules, {})
    assert [d.step for d in vial.history][-1] == "RejectTop"
    top = next(d for d in tracer.where(unit=vial.unit, kind="decision") if d["what"] == "branch at TopOK")
    assert (top["chosen"], top["why"]) == ("TopFailed", "InspectTop reported no TopPassed")


def test_the_stocks_are_counted_and_the_unloading_robot_given_its_nest_slot(modules):
    """Stoppering with 5 stoppers, Unloading's nest of 12 vials (18 mm) half full: one vial takes one
    stopper and the nest's next free slot, which the skill's Start takes (Slot, Nest) as the robot's does."""
    from aaspire_mas.line.aas import at, skill_element, start_inputs
    from aaspire_mas.protocols.stock import Stock
    unloading = json.loads(json.dumps(modules["UnloadingModuleAAS"]))
    start = at(skill_element(unloading, "Inspection"), "Start", "Start")
    start["inputVariables"] += [{"value": {"modelType": "Property", "idShort": n, "valueType": "xs:int"}} for n in ("Slot", "Nest")]
    assert {"Slot", "Nest"} <= start_inputs(unloading, "Inspection") and "Accepted" not in start_inputs(unloading, "Inspection")
    stocks = {"StopperingModuleAAS": [Stock("Stoppers", capacity=5, low=4)],
              "UnloadingModuleAAS": [Stock("Finished", nest="vial-18", collect=True, level=6)]}

    async def main():
        async with Runtime(tracer=MemoryTracer()):
            executors = {}
            agents = []
            for name, env in {**modules, "UnloadingModuleAAS": unloading}.items():
                executors[name] = SimulatedExecutor(1.0, results={"Inspection": {"TopPassed": True, "SidePassed": True}}
                                                    if name == "InspectionModuleAAS" else {})
                agent = ResourceAgent(name.lower(), env, lambda env, e=executors[name]: e)
                agent.stocks = {s.name: s for s in stocks.get(name, [])}
                agents.append(agent)
            for agent in agents:
                await agent.start()
            vial = ProductAgent("vial-1", VIAL, lambda: [a.address for a in agents], answer_seconds=2)
            await vial.start()
            await asyncio.wait_for(vial.finished.wait(), 600)
            return vial, executors, {a.name: a.stock_state() for a in agents}
    vial, executors, state = run(main(), SimClock())
    assert vial.complete
    assert executors["UnloadingModuleAAS"].ran == [("Inspection", {"Slot": 7.0, "Nest": 1.0})]
    assert executors["StopperingModuleAAS"].ran == [("Stoppering", {})]
    assert (state["StopperingModuleAAS"]["Stoppers"]["level"], state["StopperingModuleAAS"]["Stoppers"]["calling"]) == (4, True)
    assert (state["UnloadingModuleAAS"]["Finished"]["level"], state["UnloadingModuleAAS"]["Finished"]["slot"]) == (7, 8)


def test_a_vial_waits_for_the_stoppers_to_be_refilled_and_then_goes_on(modules):
    """One stopper: the first vial takes it; the second waits at Stoppering (its refusal says busy, it
    changes) until an operator refills it, and then finishes."""
    from aaspire_mas.governance import order
    from aaspire_mas.protocols.stock import Stock

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            agents = []
            for name, env in modules.items():
                agent = ResourceAgent(name.lower(), env, lambda env, n=name: SimulatedExecutor(
                    1.0, results={"Inspection": {"TopPassed": True, "SidePassed": True}} if n == "InspectionModuleAAS" else {}))
                if name == "StopperingModuleAAS":
                    agent.stocks = {"Stoppers": Stock("Stoppers", capacity=1, skills=["Stoppering"])}
                agents.append(agent)
            for agent in agents:
                await agent.start()
            names = lambda: [a.address for a in agents]                            # noqa: E731
            first = ProductAgent("vial-1", VIAL, names, answer_seconds=2)
            await first.start()
            await asyncio.wait_for(first.finished.wait(), 600)
            second = ProductAgent("vial-2", VIAL, names, answer_seconds=2)
            await second.start()
            await runtime.clock.sleep(120)
            waiting = (second.finished.is_set(), [d.step for d in second.history if d.outcome == "done"])
            answer = await order(runtime.transport, "stopperingmoduleaas", "refill", "operator", "a new bag of stoppers")
            await asyncio.wait_for(second.finished.wait(), 600)
            return first, second, waiting, answer
    first, second, waiting, answer = run(main(), SimClock())
    assert first.complete and answer["accepted"]
    assert waiting[0] is False and "Stoppering" not in waiting[1]
    assert second.complete and [d.resource for d in second.history if d.step == "Stoppering" and d.outcome == "done"] == ["StopperingModuleAAS"]
