"""A unit's own AAS: a minimal product instance AAS (aaspire-internal i40-language.md, section 9; the user, 10 Dec).

Three descriptions, nothing in two of them:

- the **product type AAS** (``.../aas/Vial2mL``): what every unit of the product is and needs (its
  capabilities, processes, parameters, bill of processes);
- the **batch AAS** (``.../aas/Vial2mLBatch0001``): the order (the product type, the quantity, the goal);
- the **unit's AAS**, here: only what this one unit has of its own. ``derivedFrom`` its product type, its
  ``Batch`` a reference to the batch; one submodel, ``UnitRecord``: admitted, released, its verdict (OK, NOK,
  Quarantined), each step carried out on it (step, resource, skill, shuttle, times, OK or NOK, the skill's
  results, the journal entry) and its deviations.

**IDs.** The AAS's ID is its product type's with the unit after ``#`` (VDI/VDE 2193-1 Annex A: an instance's
postfix), the ID its product agent speaks as in the I4.0 frame; its asset's ID (``globalAssetId``) is the unit's
IRI, ``urn:uuid:<uuid>`` (D35), which the modules' queues and the trace carry.

**Written from the journal.** A product agent records its unit in its trace (kind ``unit``: ``admitted``,
``step``, ``deviation``, ``released``), which reaches the journal over the recorder's acknowledged outbox; the
journal's store projects each such entry onto the unit's AAS (``project``), kept in MongoDB beside the journal
(collection ``units``). So the unit's AAS is a view of the hash-chained journal: every step and deviation names
the entry it came from, and ``rebuild`` makes it again from the entries. Once released it is **sealed**: later
entries are not projected.
"""
from __future__ import annotations

import copy
import mimetypes
from typing import Any, Iterable

from .vocabulary import CONCEPTS, reference

RECORD = "UnitRecord"
IN_PROCESS, OK, NOK, QUARANTINED = "InProcess", "OK", "NOK", "Quarantined"
VERDICTS = {"done": OK, "failed": NOK, "rejected": NOK, "quarantine": QUARANTINED}      # a released unit's outcome
KIND = "unit"                                                            # the trace entries' kind
ADMITTED, STEP, DEVIATION, RELEASED = "admitted", "step", "deviation", "released"


def instance_id(type_id: str, unit: str) -> str:
    """The unit's AAS ID: its product type's AAS ID with the unit's uuid after ``#``."""
    return f"{type_id}#{unit.removeprefix('urn:uuid:')}"


def record_id(aas_id: str) -> str:
    return f"{aas_id}/submodels/{RECORD}"


def entry_id(entry: dict) -> str:
    """A journal entry's ID, as the journal keeps it."""
    return f"{entry['agent']}/{entry['run']}/{entry['seq']}"


def record(agent, event: str, **fields) -> None:
    """A ``unit`` entry in a product agent's trace (``event``: admitted, step, deviation, released), carrying what
    makes the unit's AAS: its ID (the agent's ``identity``), its product type's (``product_id``) and its batch's
    (``batch_id``). Fields that are None or empty are left out."""
    agent.trace(KIND, event=event, instance=agent.identity, type_id=agent.product_id or "",
                batch_id=getattr(agent, "batch_id", "") or "",
                **{k: v for k, v in fields.items() if v is not None and v != "" and v != {}})


def results_of(elements: list[dict]) -> dict:
    """The skill's results in a step's result (its ``Results`` collection), by idShort."""
    return {e["idShort"]: e.get("value") for r in elements for c in r.get("value") or []
            if isinstance(c, dict) and c.get("idShort") == "Results" for e in c.get("value") or []}


# The elements ------------------------------------------------------------------------------------------

_TYPES = {bool: "xs:boolean", int: "xs:int", float: "xs:double"}


def _semantic(name: str) -> dict:
    return {"semanticId": reference(CONCEPTS[name].id)} if name in CONCEPTS else {}


def prop(name: str, value: Any, concept: str | None = None) -> dict:
    kind = _TYPES.get(type(value), "xs:string")
    text = str(value).lower() if isinstance(value, bool) else str(value)
    return {"modelType": "Property", "idShort": name, **_semantic(concept or name), "valueType": kind, "value": text}


def ref(name: str, aas_id: str, concept: str | None = None) -> dict:
    """A reference to an AAS (a model reference)."""
    return {"modelType": "ReferenceElement", "idShort": name, **_semantic(concept or name),
            "value": {"type": "ModelReference", "keys": [{"type": "AssetAdministrationShell", "value": aas_id}]}}


def collection(name: str | None, value: list[dict], concept: str | None = None) -> dict:
    found = {"modelType": "SubmodelElementCollection", **_semantic(concept or name or ""), "value": value}
    return {**({"idShort": name} if name else {}), **found}


def elements(name: str, each: str) -> dict:
    """A list of collections (V3: their idShorts left out), each the concept ``each``."""
    return {"modelType": "SubmodelElementList", "idShort": name, **_semantic(name),
            "semanticIdListElement": reference(CONCEPTS[each].id), "typeValueListElement": "SubmodelElementCollection",
            "value": []}


def results(values: dict) -> dict:
    """The skill's results: described by the skill, not by the agents' vocabulary; the address of a file (the image an
    inspection judged by) as a File."""
    return collection("Results", [_file(str(k), v) or {"modelType": "Property", "idShort": str(k), **_typed(v)}
                                  for k, v in values.items()])


def _file(name: str, value: Any) -> dict | None:
    kind = mimetypes.guess_type(value)[0] if str(value).startswith(("http://", "https://")) else None
    return {"modelType": "File", "idShort": name, "contentType": kind, "value": value} if kind else None


def _typed(value: Any) -> dict:
    if isinstance(value, (bool, int, float)):
        return {"valueType": _TYPES[type(value)], "value": str(value).lower() if isinstance(value, bool) else str(value)}
    try:
        float(value)
        return {"valueType": "xs:double", "value": str(value)}
    except (TypeError, ValueError):
        return {"valueType": "xs:string", "value": "" if value is None else str(value)}


# The unit's AAS ----------------------------------------------------------------------------------------

def new(aas_id: str, unit: str, type_id: str = "", batch: str = "", admitted: float | None = None,
        id_short: str = "") -> dict:
    """The unit's AAS, just admitted: the shell and its record, as an AAS environment."""
    shell = {"modelType": "AssetAdministrationShell", "id": aas_id,
             "idShort": id_short or f"Unit_{unit.removeprefix('urn:uuid:').replace('-', '')[:12]}",
             "assetInformation": {"assetKind": "Instance", "globalAssetId": unit},
             "submodels": [{"type": "ModelReference", "keys": [{"type": "Submodel", "value": record_id(aas_id)}]}]}
    if type_id:
        shell["derivedFrom"] = {"type": "ModelReference", "keys": [{"type": "AssetAdministrationShell", "value": type_id}]}
    record = [prop("Status", IN_PROCESS, "Verdict")]
    if batch:
        record.insert(0, ref("Batch", batch))
    if admitted is not None:
        record.append(prop("Admitted", float(admitted)))
    record += [elements("StepRecords", "StepRecord"), elements("Deviations", "Deviation")]
    submodel = {"modelType": "Submodel", "id": record_id(aas_id), "idShort": RECORD, "kind": "Instance",
                **_semantic(RECORD), "submodelElements": record}
    return {"assetAdministrationShells": [shell], "submodels": [submodel]}


def record_of(environment: dict) -> list[dict]:
    return environment["submodels"][0]["submodelElements"]


def element(environment: dict, name: str) -> dict | None:
    return next((e for e in record_of(environment) if e.get("idShort") == name), None)


def value(environment: dict, name: str) -> Any:
    found = element(environment, name)
    return None if found is None else found.get("value")


def sealed(environment: dict) -> bool:
    return value(environment, "Status") not in (None, IN_PROCESS)


def _set(environment: dict, new_element: dict) -> None:
    record = record_of(environment)
    for i, e in enumerate(record):
        if e.get("idShort") == new_element["idShort"]:
            record[i] = new_element
            return
    at = next((i for i, e in enumerate(record) if e.get("idShort") == "StepRecords"), len(record))
    record.insert(at, new_element)


def passed(outputs: dict) -> bool | None:
    """Whether results say the unit passed: an outcome Passed or Failed (by its IRI or its name), or the Boolean
    ``Passed`` an inspection module reports (as text in a message's results). False if any says it did not, None
    if none says anything of it."""
    said = []
    for name, value in outputs.items():
        text = str(value).rsplit("/", 1)[-1]
        if text in ("Passed", "Failed"):
            said.append(text == "Passed")
        elif name == "Passed" and text.lower() in ("true", "false"):
            said.append(text.lower() == "true")
    return all(said) if said else None


def step_record(entry: dict) -> dict:
    """A step carried out on the unit, from its ``step`` entry. NOK too when it went well and says the unit did not
    pass (an inspection), or that it is not filled as it should be."""
    said = entry.get("results") or {}
    good = entry.get("outcome") == "done" and passed(said) is not False and \
        str(said.get("FillResult", "")).rsplit("/", 1)[-1] in ("", "InTolerance")
    found = [prop("Step", entry.get("node", "")), prop("Verdict", OK if good else NOK)]
    if entry.get("refines"):                       # the product step it carried out (a process of the process graph)
        found.append(prop("Refines", entry["refines"]))
    if entry.get("resource"):
        found.append(prop("Resource", entry["resource"]))
    if entry.get("resource_id"):
        found.append(ref("ResourceAAS", entry["resource_id"]))
    if entry.get("skill"):
        found.append(prop("Skill", entry["skill"]))
    if entry.get("shuttle") is not None:
        found.append(prop("Shuttle", int(entry["shuttle"])))
    for name in ("start", "end"):
        if entry.get(name) is not None:
            found.append(prop(name.title(), float(entry[name])))
    if entry.get("reconfigured"):
        found.append(prop("Reconfigured", True))
    if entry.get("detail"):
        found.append(prop("Detail", entry["detail"]))
    if entry.get("results"):
        found.append(results(entry["results"]))
    found.append(prop("JournalEntry", entry_id(entry)))
    return collection(None, found, "StepRecord")


def deviation(entry: dict, what: str | None = None) -> dict:
    found = [prop("DeviationKind", what or entry.get("what", ""))]
    if entry.get("node"):
        found.append(prop("Step", entry["node"]))
    if entry.get("detail"):
        found.append(prop("Detail", entry["detail"]))
    found.append(prop("JournalEntry", entry_id(entry)))
    return collection(None, found, "Deviation")


def project(environment: dict | None, entry: dict) -> dict | None:
    """The unit's AAS after the journal entry ``entry`` (kind ``unit``); a copy, the one given not changed.
    None while nothing is known of the unit (no ``admitted`` yet, nor any entry that says its AAS)."""
    if entry.get("kind") != KIND:
        return environment
    event = entry.get("event")
    if environment is None:
        aas_id = entry.get("instance")
        if not aas_id or not entry.get("unit"):
            return None
        environment = new(aas_id, entry["unit"], entry.get("type_id", ""), entry.get("batch_id", ""),
                          entry.get("time") if event == ADMITTED else None)
    elif sealed(environment):
        return environment                                     # released: sealed
    else:
        environment = copy.deepcopy(environment)
    if event == ADMITTED and element(environment, "Admitted") is None:
        _set(environment, prop("Admitted", float(entry.get("time", 0.0))))
    elif event == STEP:
        element(environment, "StepRecords")["value"].append(step_record(entry))
        if entry.get("outcome") != "done":                     # a step that failed is a deviation too
            element(environment, "Deviations")["value"].append(deviation(entry, "step failed"))
    elif event == DEVIATION:
        element(environment, "Deviations")["value"].append(deviation(entry))
    elif event == RELEASED:
        _set(environment, prop("Released", float(entry.get("time", 0.0))))
        _set(environment, prop("Status", VERDICTS.get(entry.get("outcome"), NOK), "Verdict"))
    return environment


def rebuild(entries: Iterable[dict]) -> dict[str, dict]:
    """Every unit's AAS from journal entries (in the journal's order), by AAS ID."""
    units: dict[str, dict] = {}
    for entry in entries:
        if entry.get("kind") != KIND or not entry.get("instance"):
            continue
        found = project(units.get(entry["instance"]), entry)
        if found is not None:
            units[entry["instance"]] = found
    return units


def document(environment: dict) -> dict:
    """The unit's AAS as the store keeps it: the environment and what it is found by."""
    shell = environment["assetAdministrationShells"][0]
    return {"_id": shell["id"], "unit": shell["assetInformation"]["globalAssetId"],
            "type": (shell.get("derivedFrom") or {}).get("keys", [{}])[0].get("value", ""),
            "batch": ((element(environment, "Batch") or {}).get("value") or {}).get("keys", [{}])[0].get("value", ""),
            "status": value(environment, "Status"), "environment": environment}
