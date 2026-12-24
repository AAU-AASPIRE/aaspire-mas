"""The bidding protocol on the example line: a resource agent per module, a product agent for the vial,
in this process (the in-process transport) and in simulated time, the skills run by a simulated
executor.

Needs the example line's AASs (aas_model).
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
from aaspire_mas.line.aas import is_module                                         # noqa: E402
from aaspire_mas.line.execute import SimulatedExecutor, simulated_reconfigure      # noqa: E402
from aaspire_mas.line.product import ProductAgent                                  # noqa: E402
from aaspire_mas.line.resource import ResourceAgent                                # noqa: E402
from conftest import silent_until                                                  # noqa: E402


@pytest.fixture(scope="module")
def line():
    resources, products = example_line.build()
    return {k: v for k, v in resources.items() if is_module(v)}, products


async def run_order(modules: dict, product: dict, fail: tuple[str, ...] = (), failing: tuple[str, ...] | None = None,
                    reconfigurer=None):
    async with Runtime():
        executors = {}

        def executor_for(name):          # the skills in ``fail`` fail on the modules in ``failing`` (all: None)
            fails = fail if failing is None or name in failing else ()
            return lambda env: executors.setdefault(name, SimulatedExecutor(0.05, fails))

        agents = [ResourceAgent(name.lower(), env, executor_for(name), reconfigurer=reconfigurer)
                  for name, env in modules.items()]
        for agent in agents:
            await agent.start()
        order = ProductAgent("order1", product, lambda: [a.address for a in agents], answer_seconds=3)
        await order.start()
        await asyncio.wait_for(order.finished.wait(), 60)
        for agent in [order, *agents]:
            await agent.stop()
        return order.history, executors, agents


def test_each_step_of_the_vial_goes_to_the_module_that_offers_it(line):
    modules, products = line
    history, executors, _ = run(run_order(modules, products["Vial2mL"]), SimClock())
    assert [(d.step, d.resource, d.skill, d.outcome) for d in history] == [
        ("Filling", "FillingModule", "Filling", "done"),
        ("Stoppering", "StopperingModule", "Stoppering", "done"),
        ("Capping", "CappingModule", "Capping", "done"),
        ("Inspection", "InspectionModule", "Inspection", "done")]
    assert all(d.proposals == 1 and d.refusals == 3 for d in history)
    assert executors["FillingModule"].ran == [("Filling", {"Volume": 2.0})]   # the vial's 2.0 mL


def test_a_step_that_fails_everywhere_ends_the_order(line):
    modules, products = line
    history, _, _ = run(run_order(modules, products["Vial2mL"], fail=("Stoppering",)), SimClock())
    assert [(d.step, d.outcome) for d in history] == [("Filling", "done"), ("Stoppering", "failed"),
                                                      ("Stoppering", "nobody")]     # asked again: no other module
    assert "simulated" in history[1].detail


def test_modules_that_do_not_answer_in_time_are_asked_again(line):
    """No answer is not a refusal: the order does not end because the line was silent for a moment."""
    modules, products = line

    async def main():
        async with Runtime(silent_until(7.0)):
            agents = [ResourceAgent(name.lower(), env, lambda env: SimulatedExecutor(0.05)) for name, env in modules.items()]
            for agent in agents:
                await agent.start()
            order = ProductAgent("order1", products["Vial2mL"], None, answer_seconds=3)      # (asks by capability)
            await order.start()
            await asyncio.wait_for(order.finished.wait(), 60)
            for agent in [order, *agents]:
                await agent.stop()
            return order.history
    assert [d.outcome for d in run(main(), SimClock())] == ["done"] * 4


def second_filling_module(env: dict) -> dict:
    """The filling module's AAS again, under ids of its own: a second module that offers Filling."""
    text = json.dumps(env).replace("FillingModule", "FillingModule2")
    old = env["assetAdministrationShells"][0]["id"]
    return json.loads(text.replace(old, old + "2"))


def test_a_step_that_fails_is_carried_out_by_another_module(line):
    modules, products = line
    modules = {**modules, "FillingModule2": second_filling_module(modules["FillingModule"])}
    history, executors, _ = run(run_order(modules, products["Vial2mL"], fail=("Filling",),
                                          failing=("FillingModule",)), SimClock())
    filling = [(d.resource, d.outcome, d.proposals) for d in history if d.step == "Filling"]
    assert filling in ([("FillingModule", "failed", 2), ("FillingModule2", "done", 1)],
                       [("FillingModule2", "done", 2)])     # whichever answered first was chosen
    assert [d.outcome for d in history if d.step != "Filling"] == ["done"] * 3


def with_bottom_up_filling(resources: dict) -> dict:
    """The filling module's AAS with BottomUpFilling described (as the skill editor saves it: not built)
    and its capabilities derived anew: it offers BottomUpFilling after a reconfiguration."""
    sys.path.insert(0, str(ROOT / "aseptic-line" / "cell" / "eval"))
    from modreg.offer import capabilities
    from modsync.aasjson import parts, submodel
    from scenarios import with_written
    module = resources["FillingModule"]
    mine = {node.get("globalAssetId") for node in parts(submodel(module, "HierarchicalStructures"))}
    components = [env for env in example_line.components().values()
                  if env["assetAdministrationShells"][0]["assetInformation"].get("globalAssetId") in mine]
    return capabilities(with_written(module, components), components)


def bottom_up(product: dict) -> dict:
    """The product asking for its filling bottom-up (BottomUpFilling, a Filling) instead."""
    return json.loads(json.dumps(product).replace("/semantics/Filling\"", "/semantics/BottomUpFilling\""))


def test_a_syringe_filled_bottom_up_gets_the_skill_created_first():
    """The syringe asks for BottomUpFilling; only the filling module offers it, after a reconfiguration
    (the skill is described, not built); its agent creates the skill (simulated here) and runs it.
    A vial asks for Filling: Filling, built, before BottomUpFilling."""
    resources, products = example_line.build()
    modules = {k: v for k, v in resources.items() if is_module(v)}
    modules["FillingModule"] = with_bottom_up_filling(resources)
    syringe = bottom_up(products["PrefilledSyringe1mL"])
    history, executors, agents = run(run_order(modules, syringe, reconfigurer=simulated_reconfigure), SimClock())
    assert [(d.step, d.resource, d.skill, d.outcome, d.reconfigured) for d in history] == [
        ("Filling", "FillingModule", "BottomUpFilling", "done", True),
        ("Stoppering", "StopperingModule", "Stoppering", "done", False),
        ("Inspection", "InspectionModule", "Inspection", "done", False)], [d.detail for d in history]
    assert executors["FillingModule"].ran[0] == ("BottomUpFilling", {"Volume": 1.0})    # the syringe's 1 mL
    filling = next(a for a in agents if a.name == "FillingModule")
    assert any(line.startswith("reconfigured for BottomUpFilling: built BottomUpFilling") for line in filling.log)

    history, executors, _ = run(run_order(modules, products["Vial2mL"], reconfigurer=simulated_reconfigure), SimClock())
    assert history[0].skill == "Filling" and not history[0].reconfigured


def test_without_a_way_to_reconfigure_the_step_fails():
    resources, products = example_line.build()
    modules = {k: v for k, v in resources.items() if is_module(v)}
    modules["FillingModule"] = with_bottom_up_filling(resources)
    history, _, _ = run(run_order(modules, bottom_up(products["PrefilledSyringe1mL"])), SimClock())
    assert history[0].outcome == "failed" and "cannot reconfigure" in history[0].detail


def test_a_type_aas_is_no_module():
    """D39: the Type AASs are published beside the instances; the Module type's asset type is a module's, but it is of kind Type and
    stands for no module an agent could offer."""
    from basyx.aas.adapter.json import json_serialization
    from aas_model.types import build_type

    module_type = json.loads(json_serialization.object_store_to_json(build_type("Module")))
    assert not is_module(module_type)
    resources, _ = example_line.build()
    assert any(is_module(v) for v in resources.values())
