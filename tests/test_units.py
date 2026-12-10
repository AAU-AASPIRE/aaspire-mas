"""A unit's own AAS (aaspire_mas.units): only what the unit has of its own, derived from its product type,
referring to its batch, projected from the journal's ``unit`` entries and sealed when it is released."""
import asyncio
import json
from pathlib import Path

from aaspire_mas import Runtime, SimClock, run, units, vocabulary
from aaspire_mas.journal import MemoryJournal
from aaspire_mas.supervisor import Supervisor
from aaspire_mas.trace import MemoryTracer

from test_transport_agent import line_run                                       # noqa: E402

TYPE = "https://smartproductionlab.aau.dk/aas/Vial2mLAAS"
BATCH = "https://smartproductionlab.aau.dk/aas/Vial2mLBatch0001AAS"
UNIT = "urn:uuid:0b8c7a52-5d3e-4a59-9c1e-8f6a2d4b7e01"
VIAL = json.loads((Path(__file__).resolve().parent / "fixtures" / "bop" / "Vial2mLAAS.json").read_text(encoding="utf-8"))


def entry(seq, event, **fields):
    return {"agent": "vial-1", "run": "r1", "seq": seq, "kind": "unit", "time": 1000.0 + seq, "unit": UNIT,
            "event": event, "instance": units.instance_id(TYPE, UNIT), "type_id": TYPE, "batch_id": BATCH, **fields}


def semantic_ids(elements, under_results=False):
    """Every element's semantic ID (None where it has none), the skill's results aside."""
    found = []
    for e in elements:
        if not under_results:
            found.append(((e.get("semanticId") or {}).get("keys") or [{}])[0].get("value"))
        if isinstance(e.get("value"), list) and e.get("modelType") in ("SubmodelElementCollection", "SubmodelElementList"):
            found += semantic_ids(e["value"], under_results or e.get("idShort") == "Results")
    return found


def test_a_units_aas_holds_only_its_own_record_derived_from_its_type_and_referring_to_its_batch():
    entries = [entry(1, "admitted"),
               entry(2, "step", node="Fill", outcome="done", resource="filler-1",
                     resource_id="https://smartproductionlab.aau.dk/aas/FillingModuleAAS", skill="Fill", shuttle=2,
                     start=1001.5, end=1004.0, results={"Weight": "2.01"}),
               entry(3, "step", node="Cap", outcome="failed", resource="capper", detail="no cap"),
               entry(4, "deviation", what="late", node="Cap", detail="started 3.0 s later than booked"),
               entry(5, "released", outcome="failed"),
               entry(6, "step", node="Inspect", outcome="done")]          # after its release: not projected
    found = units.rebuild(entries)
    aas_id = f"{TYPE}#{UNIT.removeprefix('urn:uuid:')}"
    assert list(found) == [aas_id]
    environment = found[aas_id]
    shell = environment["assetAdministrationShells"][0]
    assert shell["assetInformation"] == {"assetKind": "Instance", "globalAssetId": UNIT}
    assert shell["derivedFrom"]["keys"] == [{"type": "AssetAdministrationShell", "value": TYPE}]
    assert environment["submodels"][0]["id"] == f"{aas_id}/submodels/UnitRecord"
    assert units.element(environment, "Batch")["value"]["keys"][0]["value"] == BATCH
    assert units.value(environment, "Admitted") == "1001.0" and units.value(environment, "Released") == "1005.0"
    assert units.value(environment, "Status") == units.NOK and units.sealed(environment)
    steps = units.element(environment, "StepRecords")["value"]
    fields = [{e["idShort"]: e.get("value") for e in s["value"]} for s in steps]
    assert [(f["Step"], f["Verdict"]) for f in fields] == [("Fill", "OK"), ("Cap", "NOK")]
    assert fields[0]["Shuttle"] == "2" and fields[0]["JournalEntry"] == "vial-1/r1/2"
    assert fields[0]["Results"] == [{"modelType": "Property", "idShort": "Weight", "valueType": "xs:double", "value": "2.01"}]
    assert "idShort" not in steps[0]                                           # V3: a list's elements have none
    deviations = [{e["idShort"]: e.get("value") for e in d["value"]} for d in units.element(environment, "Deviations")["value"]]
    assert [(d["DeviationKind"], d["JournalEntry"]) for d in deviations] == [("step failed", "vial-1/r1/3"), ("late", "vial-1/r1/4")]
    # nothing of the type's or the batch's is in it: one submodel, and every element of it described
    assert len(environment["submodels"]) == 1
    described = {c.id for c in vocabulary.CONCEPTS.values()}
    ids = semantic_ids(environment["submodels"][0]["submodelElements"])
    assert None not in ids and set(ids) <= described
    assert environment["submodels"][0]["semanticId"]["keys"][0]["value"] == vocabulary.CONCEPTS["UnitRecord"].id


def test_the_planned_line_keeps_each_vials_own_aas_beside_the_journal():
    """Each vial of a planned-line run: its AAS kept by the journal's store as the entries come in (the same as
    rebuilt from them), OK, its steps the ones it did, at the stations' module AASs, on its shuttle."""
    from aaspire_mas.baby.planned_line import BATCH_AAS, MODULES, PRODUCT_AAS, aas_id
    planned, batch, _, tracer, _ = line_run(units=2)
    store = MemoryJournal()

    async def record():
        for e in tracer.entries:
            await store.add(e)
        return await store.instances(type=PRODUCT_AAS)
    kept = run(record(), SimClock())
    assert len(kept) == 2 and all(d["status"] == units.OK and d["batch"] == BATCH_AAS for d in kept)
    assert {d["_id"]: d["environment"] for d in kept} == units.rebuild(tracer.entries)
    modules = {aas_id(f"{m}ModuleAAS") for m in MODULES.values()}
    for unit in batch.units:
        document = next(d for d in kept if d["unit"] == unit.unit)
        assert document["_id"] == unit.identity                                 # the ID it speaks as
        steps = [{e["idShort"]: e.get("value") for e in s["value"]}
                 for s in units.element(document["environment"], "StepRecords")["value"]]
        assert [s["Step"] for s in steps] == [d.step for d in unit.history if d.outcome == "done"]
        assert all(s["Verdict"] == "OK" and "Shuttle" in s for s in steps)
        records = units.element(document["environment"], "StepRecords")["value"]
        at = {e["value"]["keys"][0]["value"] for r in records for e in r["value"] if e["idShort"] == "ResourceAAS"}
        assert {aas_id("LoadingModuleAAS"), aas_id("UnloadingModuleAAS")} <= at <= modules       # loaded, unloaded


def test_a_line_batch_refers_its_units_aas_to_the_batch_and_records_why_they_were_not_made():
    """The line's agents: nobody offers the vial's first step, so each unit is released NOK with a deviation
    (nobody), its AAS referring to the batch's AAS the batch agent names."""
    from aaspire_mas.line.batch import BatchAgent

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            supervisor = Supervisor()
            await supervisor.start()
            batch = BatchAgent("batch-1", VIAL, 2, supervisor, ["vial-1", "vial-2"], wip=1, batch_id=BATCH)
            await batch.start()
            await asyncio.wait_for(batch.done.wait(), 600)
            return batch, runtime.tracer
    batch, tracer = run(main(), SimClock())
    found = units.rebuild(tracer.entries)
    assert sorted(found) == sorted(u.identity for u in batch.units) and len(found) == 2
    for environment in found.values():
        assert units.element(environment, "Batch")["value"]["keys"][0]["value"] == BATCH
        assert units.value(environment, "Status") == units.NOK
        assert units.element(environment, "StepRecords")["value"] == []
        kinds = [e["value"] for d in units.element(environment, "Deviations")["value"] for e in d["value"]
                 if e["idShort"] == "DeviationKind"]
        assert kinds == ["nobody"]
