"""A vial that does not pass its inspection goes to the scrapping module, not to the Outfeed: made to fail on demand
(FailNext, FailEvery) as a person does it, on the lab's layout in simulated time. The product is the lab's flat
Production Sequence (no decision, no loading or unloading of its own) or one with a process graph."""
import asyncio
from pathlib import Path
import sys

import pytest
import yaml

pytest.importorskip("aas_model")
pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                    exc_type=ImportError)

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(Path(__file__).resolve().parent), str(ROOT / "aseptic-line" / "cell" / "examples")]

import example_line                                                          # noqa: E402
from modgen import load                                                      # noqa: E402
from modgen.spec import Location                                              # noqa: E402
from modreg import model, profile                                            # noqa: E402
from modreg.frames import place                                               # noqa: E402

from aaspire_mas import Runtime, SimClock, run, units                         # noqa: E402
from aaspire_mas.gateway import Gateway                                       # noqa: E402
from aaspire_mas.line.aas import images, offer, request, station              # noqa: E402
from aaspire_mas.line.execute import SimulatedExecutor, SimulatedInspection   # noqa: E402
from aaspire_mas.line.graph import passed, reported                           # noqa: E402
from aaspire_mas.line.manager import Manager                                  # noqa: E402
from aaspire_mas.supervisor import Supervisor                                 # noqa: E402
from aaspire_mas.trace import MemoryTracer                                    # noqa: E402
from test_auto_layout import modules                           # noqa: E402, F401
from test_disconnected import Server                                          # noqa: E402
from test_merged_line import PROCESS, VIAL                                    # noqa: E402

LAB = "https://smartproductionlab.aau.dk/semantics/"
FLAT = {**VIAL, "submodels": [s for s in VIAL["submodels"] if s["idShort"] != "BillOfProcesses"]}


@pytest.fixture(scope="module")
def scrapping() -> dict:
    """The scrapping module as its spec describes it, where KUKA5 stands (deploy/places.yaml): at the table's top right
    corner, between N3 and E4, its pick over the corner's flyway."""
    pose = yaml.safe_load((ROOT / "deploy" / "places.yaml").read_text(encoding="utf-8"))["fixed"]["Scrapping"]["pose"]
    env = model.build(profile.describe(load(ROOT / "aseptic-line" / "cell" / "modules" / "python" / "scrapping.yaml"), "lab"))
    env = place(env, "ModuleBase", example_line.table_base(), Location(x=pose["x"], y=pose["y"], rz=pose["yaw"]))
    assert station([example_line.table("lab"), env], "ScrappingModuleAAS")[:2] == pytest.approx((600, 840))
    return env


def batch(envs: dict, product: list[dict], quantity: int, act=None, every: int = 0):
    """``quantity`` vials; ``act(gateway)`` once the agents run. The batch's units, the manager, the trace."""
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            supervisor = Supervisor()
            await supervisor.start()
            manager = Manager(Server.url, executor="simulated", reconfigure=False, supervisor=supervisor, every=1.0,
                              table="auto", shuttles=3)
            manager.server = Server([*envs.values(), *example_line.shuttles("lab").values(), example_line.table("lab"),
                                     *product])
            good = {"Dispensing": {"FillResult": LAB + "InTolerance"}}
            manager.executor_for = lambda env: SimulatedExecutor(1.0, results={**good, **SimulatedInspection(every).results})
            await manager.start()
            try:
                answers = await act(Gateway(runtime.transport)) if act else None
                await manager.place("Vial2mLAAS", quantity)
                await asyncio.wait_for(manager.batches[0].done.wait(), 3600)
                await asyncio.sleep(1.0)
                return list(manager.batches[0].units), manager, runtime.tracer, answers
            finally:
                await manager.stop()
    return run(main(), SimClock())


def ran(unit) -> list[tuple[str, str]]:
    return [(d.step, d.resource) for d in unit.history if d.outcome == "done"]


def test_what_an_inspection_reports_decides_the_outcome():
    assert passed({"Passed": "True", "ImageNo": "7", "Forced": "False"}) is True
    assert passed({"Passed": False, "Forced": True}) is False
    assert passed({"InspectionResult": LAB + "Failed"}) is False
    assert passed({"Weight": "2.0", "FillResult": LAB + "OutOfTolerance"}) is None
    assert reported({"Passed": "False"}, LAB + "Failed") and not reported({"Passed": "False"}, LAB + "Passed")
    assert not reported({}, LAB + "Failed")


def test_the_scrapping_module_offers_rejecting_and_nothing_else_does(modules, scrapping):    # noqa: F811
    assert offer(scrapping, request("Rejecting")).skill == "Scrap"
    assert not any(hasattr(offer(env, request("Rejecting")), "skill") for env in modules.values())


@pytest.mark.parametrize("product", [[FLAT], [VIAL, PROCESS]], ids=["production sequence", "process graph"])
def test_every_third_vial_is_made_to_fail_and_ends_at_the_scrapping_module(modules, scrapping, product):  # noqa: F811
    async def act(gateway):
        return [await gateway.skill("inspectionmoduleaas", "FailEvery", "operator", "to show a reject", {"Vials": 3})]
    vials, manager, tracer, answers = batch({**modules, "ScrappingModuleAAS": scrapping}, product, 6, act)
    assert answers[0]["accepted"], answers
    rejected = [v for v in vials if v.rejected]
    assert len(rejected) == 2 and all(v.complete for v in vials), [ran(v) for v in vials]
    for vial in vials:
        steps = ran(vial)
        carried = [e["to"] for e in tracer.where(agent=vial.address, kind="transport") if e.get("event") == "carried"]
        if vial.rejected:
            assert steps[-1] == ("Rejecting", "scrappingmoduleaas") and "made to fail" in vial.rejected
            assert "Outfeed" not in carried and not any(s == "Unloading" for s, _ in steps)
        else:
            assert "scrappingmoduleaas" not in {r for _, r in steps}
    assert manager.transport.port.driver.collisions == []
    kept = {e["assetAdministrationShells"][0]["assetInformation"]["globalAssetId"]: e
            for e in units.rebuild(tracer.entries).values()}
    for vial in vials:
        record = kept[vial.unit]
        assert units.value(record, "Status") == (units.NOK if vial.rejected else units.OK)
        kinds = [next(p["value"] for p in d["value"] if p["idShort"] == "DeviationKind")
                 for d in units.element(record, "Deviations")["value"]]
        assert ("rejected" in kinds) == bool(vial.rejected)
        steps = {f["Step"]: f for f in ({p["idShort"]: p["value"] for p in s["value"]}
                                        for s in units.element(record, "StepRecords")["value"])}
        verdicts = [f["Verdict"] for f in steps.values() if f.get("Resource") == "inspectionmoduleaas"]
        assert verdicts == [units.NOK if vial.rejected else units.OK]       # the inspection's own step says it too


def test_the_next_vial_only_and_what_a_person_may_not_run(modules, scrapping):    # noqa: F811
    async def act(gateway):
        return [await gateway.skill("inspectionmoduleaas", "FailNext", "operator", "to show a reject"),
                await gateway.skill("inspectionmoduleaas", "FailNext", "operator", ""),
                await gateway.skill("inspectionmoduleaas", "Inspection", "operator", "why not"),
                await gateway.skill("scrappingmoduleaas", "FailNext", "operator", "the wrong module")]
    vials, _, _, answers = batch({**modules, "ScrappingModuleAAS": scrapping}, [FLAT], 3, act)
    assert [a["accepted"] for a in answers] == [True, False, False, False]
    assert "only FailNext and FailEvery" in answers[2]["refused"] and "has no skill" in answers[3]["refused"]
    assert sum(bool(v.rejected) for v in vials) == 1


def test_a_reject_nobody_can_take_is_not_a_good_vial(modules):    # noqa: F811
    vials, _, tracer, _ = batch(modules, [FLAT], 1, every=1)
    assert vials[0].rejected and not vials[0].complete and vials[0].history[-1].outcome == "nobody"
    assert [units.value(e, "Status") for e in units.rebuild(tracer.entries).values()] == [units.NOK]


def test_the_vials_own_aas_links_the_image_it_was_judged_by(modules):    # noqa: F811
    module = modules["InspectionModuleAAS"]
    address = "http://localhost:8333/inspection/Inspection/SideCamera/7.jpg"
    assert images(module, {"Passed": True, "ImageNo": 7.0}) == {"Image": address}
    assert images(module, {"Passed": True}) == {} and images(modules["CappingModuleAAS"], {"ImageNo": 7}) == {}
    kept = units.results({"Passed": "True", "ImageNo": "7", "Image": address})["value"]
    assert kept[-1] == {"modelType": "File", "idShort": "Image", "contentType": "image/jpeg", "value": address}
    vials, _, tracer, _ = batch(modules, [FLAT], 1)
    record = next(iter(units.rebuild(tracer.entries).values()))
    results = next(p["value"] for s in units.element(record, "StepRecords")["value"] for p in s["value"]
                   if p["idShort"] == "Results" and any(r["idShort"] == "ImageNo" for r in p["value"]))
    assert next(r for r in results if r["idShort"] == "Image")["value"].endswith("/Inspection/SideCamera/1.jpg")
