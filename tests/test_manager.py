"""The manager (aaspire_mas.line.manager) places an order: the product found by its type, and its Process AAS
(the process graph) found by the product it names and handed to the units."""
import copy
import json
from pathlib import Path

import pytest

pytest.importorskip("aas_model")

from aaspire_mas import Runtime, SimClock, run                   # noqa: E402
from aaspire_mas.line.graph import GraphWalk                     # noqa: E402
from aaspire_mas.line.manager import Manager                     # noqa: E402
from aaspire_mas.supervisor import Supervisor                    # noqa: E402
from aaspire_mas.trace import MemoryTracer                       # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
PRODUCT = json.loads((FIXTURES / "bop" / "Vial2mL.json").read_text(encoding="utf-8"))
PROCESS = json.loads((FIXTURES / "graph" / "Vial2mLProcess.json").read_text(encoding="utf-8"))


class Server:
    """The AAS server, in memory: shells and their environments."""

    def __init__(self, envs: list[dict]):
        self.envs = {e["assetAdministrationShells"][0]["id"]: e for e in envs}

    def shells(self) -> list[dict]:
        return [e["assetAdministrationShells"][0] for e in self.envs.values()]

    def environment(self, shell) -> dict:
        return self.envs[shell["id"] if isinstance(shell, dict) else shell]


def renamed(env: dict, name: str, status: str | None = None, structure: bool = True) -> dict:
    """``env`` under another id (and status; without its ProcessStructures: a Process AAS of bindings only)."""
    found = json.loads(json.dumps(env).replace("Vial2mLProcess", name))
    if status is not None:
        info = next(s for s in found["submodels"] if s["idShort"] == "ProcessInformation")
        next(e for e in info["submodelElements"] if e["idShort"] == "Status")["value"] = status
    if not structure:
        found["submodels"] = [s for s in found["submodels"] if s["idShort"] != "ProcessStructures"]
    return found


def placed(envs: list[dict], product: str = "Vial2mL"):
    async def main():
        async with Runtime(tracer=MemoryTracer()):
            supervisor = Supervisor()
            await supervisor.start()
            manager = Manager("http://aas.invalid", executor="simulated", reconfigure=False, supervisor=supervisor)
            manager.server = Server(envs)
            try:
                await manager.place(product, 1)
            except KeyError as e:
                return e
            batch = manager.batches[0]
            unit = batch.make(1, "vial-1")(None)
            return batch, unit
    return run(main(), SimClock())


def test_the_units_walk_the_process_graph_of_the_product_s_process_aas_not_a_draft_first():
    module = copy.deepcopy(PRODUCT)
    module["assetAdministrationShells"][0].update(id="urn:module", idShort="FillingModule")
    module["assetAdministrationShells"][0]["assetInformation"]["assetType"] = "https://smartproductionlab.aau.dk/Resource/Module"
    envs = [PRODUCT, module, renamed(PROCESS, "ADraftProcessAAS", status="Draft"),
            renamed(PROCESS, "ReleasedProcessAAS", status="Released"),
            renamed(PROCESS, "BindingsOnlyAAS", status="Released", structure=False)]
    batch, unit = placed(envs)
    process = batch.product_options["process"]
    assert process["assetAdministrationShells"][0]["idShort"] == "ReleasedProcessAAS"
    assert isinstance(unit.walk, GraphWalk)


def test_without_a_process_aas_the_units_walk_the_bill_of_processes_and_only_a_product_is_ordered():
    batch, unit = placed([PRODUCT, renamed(PROCESS, "BindingsOnlyAAS", structure=False)])
    assert "process" not in batch.product_options and not isinstance(unit.walk, GraphWalk) and unit.walk is not None
    other = renamed(PROCESS, "SomeProcessAAS")
    refused = placed([PRODUCT, other], product="SomeProcessAAS")           # a Process AAS is no product
    assert isinstance(refused, KeyError)


def test_a_process_aas_of_the_form_before_is_said_and_passed_over(capsys):
    old = json.loads(json.dumps(renamed(PROCESS, "OldProcess", status="Released")).replace('"ProcessStructures"', '"ProcessStructure"'))
    batch, _ = placed([PRODUCT, old, renamed(PROCESS, "NewProcess", status="Draft")])
    assert batch.product_options["process"]["assetAdministrationShells"][0]["idShort"] == "NewProcess"
    assert "OldProcess: its process graph is of the form before D77" in capsys.readouterr().out
    with pytest.raises(ValueError, match="planned anew"):       # the only one: refused, not the bill of processes instead
        placed([PRODUCT, old])


def test_a_process_aas_that_leaves_out_steps_of_the_product_is_said(capsys):
    product = json.loads((FIXTURES / "graph" / "Vial2mL.json").read_text(encoding="utf-8"))
    placed([product, PROCESS])
    assert "leaves out" not in capsys.readouterr().out
    filling = copy.deepcopy(PROCESS)                                      # a slice: without Capping and Inspection
    structures = next(s for s in filling["submodels"] if s["idShort"] == "ProcessStructures")["submodelElements"][0]
    def part(name):
        return next(e for e in structures["value"] if e["idShort"] == name)
    out = {e["idShort"] for e in part("Processes")["value"] if any(f"/{c}\"" in json.dumps(e) for c in ("Capping", "Inspection"))}
    part("Processes")["value"] = [e for e in part("Processes")["value"] if e["idShort"] not in out]
    for relations in (e for e in structures["value"] if e["idShort"] not in ("Processes", "Roles")):
        if isinstance(relations.get("value"), list):
            relations["value"] = [e for e in relations["value"] if not any(f"\"{o}\"" in json.dumps(e) for o in out)]
    placed([product, filling])
    assert "Vial2mL is made by Vial2mLProcess, which leaves out Capping, Inspection" in capsys.readouterr().out


def test_the_wip_limit_is_the_shuttles_that_can_carry_now():
    from types import SimpleNamespace as Agent
    manager = Manager("http://aas.invalid", executor="simulated", reconfigure=False)
    shuttle = lambda **kw: Agent(**{"keys": ["cap/Transporting/shuttle"], "available": True, "paused": False,   # noqa: E731
                                    "module_ok": True, **kw})
    count = manager.carriers(5)
    assert count() == 5                                                    # no shuttle on the line: the order
    manager.agents = {"filler": Agent(keys=["cap/Filling/filler"], available=True, paused=False, module_ok=True),
                      "s1": shuttle(), "s2": shuttle(module_ok=False), "s3": shuttle(available=False), "s4": shuttle()}
    assert count() == 2                                                    # read anew: the two that can carry
