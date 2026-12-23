"""The agents' vocabulary: what each interaction element of our protocols means, by a semantic ID
(VDI/VDE 2193-1, section 4.1 and Annex A), and a concept description of each (IEC 61360: definition,
unit, data type).

A message's elements are written on the standard's **ID semantic level** (section 4.3): each element
named in the vocabulary carries its semantic ID, so a reader that does not know our ``idShort``s can tell
what it is. Our agents still read by ``idShort``. The partners of a protocol may agree to leave the IDs
out (the *ID-free* level, section 4.3): ``ID_FREE`` holds those protocols.

The IDs are URIs as Annex A builds them (organisation/subunit/domain/version/revision/property),
``https://smartproductionlab.aau.dk/semantics/agents/1/0/<Name>``, beside the lab's other semantics
(``aaspire_mas.line.aas.MEANS``). An element that already has a semantic ID (the line agents'
capabilities and properties, from the AASs) keeps it.

Which concept an element is: by its ``idShort`` and model type (``Busy`` is a flag in a refusal and a
list of windows in a quote); numbered items (``Reason00``, ``Window01``) by their name without the
number; the fields of a ``Booking`` by ``BOOKING_FIELDS``. What a skill's arguments and results are is
the skill's own (its description in the module's AAS): the children of ``Arguments`` and ``Results``
are left as they are.

``python -m aaspire_mas.vocabulary`` writes the concept descriptions as AAS V3 JSON.
"""
from __future__ import annotations

from dataclasses import dataclass
import functools
import json
import re
import sys

VOCABULARY = "https://smartproductionlab.aau.dk/semantics/agents/1/0"
ID_FREE: set[str] = set()            # protocols whose partners agreed on the ID-free level (section 4.3)
OPAQUE = ("Arguments", "Results")    # their children are the skill's: described by the skill, not here

# IEC 61360 data types
STRING, BOOLEAN, INTEGER, REAL, TIMESTAMP = "STRING", "BOOLEAN", "INTEGER_COUNT", "REAL_MEASURE", "TIMESTAMP"
IRI = "IRI"                                   # a reference, by its ID
RANGE, COLLECTION = REAL, ""                 # a collection has no data type of its own
EPOCH = "s since 1970-01-01 (the agent's clock)"
# ECLASS "time of service provision", as the OvGU demonstrator of the I4.0 language describes a service by
# its technical and commercial properties (time, place, price; Belyaev and Diedrich, IFAT-LIA 07/2019, 5)
SERVICE_TIME = "0173-1#02-AAO738#001"


@dataclass(frozen=True)
class Concept:
    name: str
    definition: str
    data_type: str = STRING
    unit: str = ""
    case_of: tuple[str, ...] = ()        # the same meaning elsewhere (ECLASS IRDIs): its isCaseOf

    @property
    def id(self) -> str:
        return f"{VOCABULARY}/{self.name}"

    def description(self) -> dict:
        """Its concept description, AAS V3 JSON with the IEC 61360 data specification."""
        content = {"modelType": "DataSpecificationIec61360",
                   "preferredName": [{"language": "en", "text": self.name}],
                   "definition": [{"language": "en", "text": self.definition}]}
        if self.data_type:
            content["dataType"] = self.data_type
        if self.unit:
            content["unit"] = self.unit
        found = {"modelType": "ConceptDescription", "id": self.id, "idShort": self.name}
        if self.case_of:
            found["isCaseOf"] = [reference(i) for i in self.case_of]
        return {**found, "embeddedDataSpecifications": [{
                    "dataSpecification": reference("https://admin-shell.io/DataSpecificationTemplates/DataSpecificationIEC61360/3/0"),
                    "dataSpecificationContent": content}]}


CONCEPTS = {c.name: c for c in [
    # what is asked
    Concept("RequiredCapability", "The capability a step needs, by its name (the planned line) or its ID."),
    Concept("Timing", "When the unit can be at the resource, how long its step is expected to take, its priority.", COLLECTION),
    Concept("EarliestArrival", "The earliest time the unit can be at the resource.", TIMESTAMP, EPOCH),
    Concept("Duration", "How long a step or a booking takes.", REAL, "s"),
    Concept("PriorityKey", "The unit's priority key: a JSON list, the smaller first, computed by every agent alike.", STRING),
    Concept("Origin", "The station a transport starts at.", STRING),
    Concept("Destination", "The station a transport ends at.", STRING),
    Concept("Step", "The step of the unit's bill of processes, by its name.", STRING),
    Concept("Unit", "The product unit (one vial), by its name.", STRING),
    Concept("Start", "When a step or a booking starts.", TIMESTAMP, EPOCH, (SERVICE_TIME,)),
    Concept("End", "When a step or a booking ends.", TIMESTAMP, EPOCH),
    # a quote
    Concept("Quote", "What a resource could do for a step and when, binding nothing.", COLLECTION),
    Concept("QuoteKind", "Ready, AfterReconfiguration (a skill created first), Busy, CannotDo or Unavailable.", STRING),
    Concept("Resource", "The module, by its AAS idShort.", STRING),
    Concept("Agent", "An agent, by its name (its address on the line).", STRING),
    Concept("Skill", "A skill of the module, by its name.", STRING),
    Concept("Arguments", "The skill's arguments (each described by the skill).", COLLECTION),
    Concept("EarliestStart", "The earliest time the resource could start the step.", TIMESTAMP, EPOCH, (SERVICE_TIME,)),
    Concept("Setup", "The reconfiguration before the step (creating its skill).", REAL, "s"),
    Concept("ValidUntil", "When a quote is stale.", TIMESTAMP, EPOCH),
    Concept("Reasons", "Why a resource cannot do a step.", COLLECTION),
    Concept("Reason", "Why: a refusal's, a failure's, a quote's.", STRING),
    Concept("BusyWindows", "The windows the resource plans the unit around: its bookings, its step running.", COLLECTION),
    Concept("BusyWindow", "A window the resource is busy (min: start, max: end).", RANGE, EPOCH),
    Concept("Covers", "The steps a quote covers at once, comma-separated.", STRING),
    Concept("StationPose", "Where a shuttle hands the unit over: x, y, rz in the planar table's frame.", COLLECTION),
    Concept("X", "x in the planar table's frame.", REAL, "mm"),
    Concept("Y", "y in the planar table's frame.", REAL, "mm"),
    Concept("Rz", "Rotation about z in the planar table's frame.", REAL, "deg"),
    # bidding
    Concept("Offer", "What a resource proposes: the skill, its arguments, where and how long; binding once accepted.", COLLECTION),
    Concept("SkillBuilt", "Whether the skill is built on the module (false: it is created first).", BOOLEAN),
    Concept("Reconfiguration", "Whether the module is reconfigured for the step first (its skill created).", BOOLEAN),
    Concept("CapabilityId", "The capability offered, by its semantic ID.", STRING),
    Concept("UnitState", "The unit's state as a step needs it: each value under its meaning's semantic ID.", COLLECTION),
    Concept("Shuttle", "The planar shuttle carrying the unit, by its number.", INTEGER),
    Concept("BusyNow", "Whether a refusal is because the resource is busy (it may do the step later).", BOOLEAN),
    Concept("Result", "The outcome of a step carried out.", COLLECTION),
    Concept("Results", "A skill's results (each described by the skill).", COLLECTION),
    Concept("Reconfigured", "Whether the module was reconfigured for the step.", BOOLEAN),
    Concept("StepSeconds", "How long the step took.", REAL, "s"),
    Concept("StationName", "The station, by its name.", STRING),
    # the planar table's travel times, quoted (a Transporting quote to any station)
    Concept("TravelTimes", "The planar table's legs between its stations, each with its expected time.", COLLECTION),
    Concept("TravelLeg", "A leg from one station's dock to another's, with its expected time and length.", COLLECTION),
    Concept("FromStation", "The station a leg starts at, by its name.", STRING),
    Concept("ToStation", "The station a leg ends at, by its name.", STRING),
    Concept("FromX", "x of a leg's start in the planar table's frame.", REAL, "mm"),
    Concept("FromY", "y of a leg's start in the planar table's frame.", REAL, "mm"),
    Concept("FromRz", "Rotation about z at a leg's start in the planar table's frame.", REAL, "deg"),
    Concept("ToX", "x of a leg's end in the planar table's frame.", REAL, "mm"),
    Concept("ToY", "y of a leg's end in the planar table's frame.", REAL, "mm"),
    Concept("ToRz", "Rotation about z at a leg's end in the planar table's frame.", REAL, "deg"),
    Concept("TravelSeconds", "A leg's expected time, by the table's formula (its AAS's TravelTime).", REAL, "s"),
    Concept("TravelDistance", "A leg's length along the table's route graph.", REAL, "mm"),
    # booking
    Concept("Booking", "A unit's claim on a resource for a window: tentative, firm, started, done, failed, expired, cancelled.", COLLECTION),
    Concept("Conflicts", "The bookings a booking overlaps: the unit's conflict set.", COLLECTION),
    Concept("BookingId", "A booking, by its ID.", STRING),
    Concept("Tentative", "Whether a booking is tentative (it expires unless renewed) rather than firm.", BOOLEAN),
    Concept("BookingState", "tentative, firm, started, done, failed, expired or cancelled.", STRING),
    Concept("Expires", "When a tentative booking expires unless renewed.", TIMESTAMP, EPOCH),
    Concept("RenewPeriod", "How often the unit renews its tentative bookings: such a booking lives two periods without a renewal.", REAL, "s"),
    Concept("BookingLifetime", "How long a tentative booking lives without a renewal (0: as long as its resource says).", REAL, "s"),
    # ordering and a product's record
    Concept("Product", "The product, by its AAS idShort or ID.", STRING),
    Concept("ProductRecord", "What was done to one unit: its product, agent, unit and the attempts at its steps.", COLLECTION),
    Concept("Quantity", "How many units are ordered.", INTEGER),
    Concept("Agents", "The product agents started for an order.", COLLECTION),
    Concept("Steps", "The attempts at the unit's steps, in order.", COLLECTION),
    Concept("StepAttempt", "An attempt at a step: its name, outcome, resource, skill, time, detail, results.", COLLECTION),
    Concept("Name", "A step's name.", STRING),
    Concept("Outcome", "done, failed, refused, ...", STRING),
    Concept("Detail", "What happened, in words.", STRING),
    # a unit's own AAS (units.py): only what the unit has of its own
    Concept("UnitRecord", "What one unit has of its own: its batch, admission, release, verdict, the steps carried "
                          "out on it and its deviations; the rest is its product type's (derivedFrom).", COLLECTION),
    Concept("Batch", "The batch the unit belongs to, by its batch AAS.", IRI),
    Concept("Admitted", "When the unit was admitted to the line.", TIMESTAMP, EPOCH),
    Concept("Released", "When the unit was released from the line (sealing its record).", TIMESTAMP, EPOCH),
    Concept("Verdict", "OK or NOK: whether a step, or the unit, went as asked; a unit also InProcess or Quarantined.", STRING),
    Concept("StepRecords", "The steps carried out on the unit, in order.", COLLECTION),
    Concept("StepRecord", "A step carried out on the unit: the step, resource, skill, shuttle, times, verdict, the "
                          "skill's results and the journal entry it comes from.", COLLECTION),
    Concept("ResourceAAS", "The resource that carried out a step, by its AAS.", IRI),
    Concept("JournalEntry", "The journal entry a record comes from: its agent, run and sequence number.", STRING),
    Concept("Deviations", "What did not go as asked for the unit.", COLLECTION),
    Concept("Deviation", "A deviation: its kind, the step, what happened and the journal entry.", COLLECTION),
    Concept("DeviationKind", "step failed, nobody (no resource for a step), quarantine, late, ...", STRING),
]}

# (idShort, model type) → concept; an idShort alone where its model type does not matter
NAMES = {
    "Required": "RequiredCapability", "Timing": "Timing", "EarliestArrival": "EarliestArrival", "Duration": "Duration",
    "Priority": "PriorityKey", "From": "Origin", "To": "Destination", "Step": "Step", "Unit": "Unit", "Start": "Start",
    "Quote": "Quote", "Kind": "QuoteKind", "Resource": "Resource", "Agent": "Agent", "Skill": "Skill",
    "Arguments": "Arguments", "EarliestStart": "EarliestStart", "Setup": "Setup", "ValidUntil": "ValidUntil",
    "Reasons": "Reasons", "Reason": "Reason", ("Busy", "SubmodelElementCollection"): "BusyWindows",
    "Window": "BusyWindow", "Covers": "Covers", ("Station", "SubmodelElementCollection"): "StationPose",
    "X": "X", "Y": "Y", "Rz": "Rz", "Offer": "Offer", "Built": "SkillBuilt", "Reconfiguration": "Reconfiguration", ("Capability", "Property"): "CapabilityId",
    ("State", "SubmodelElementCollection"): "UnitState", "Shuttle": "Shuttle",
    ("Busy", "Property"): "BusyNow", "Result": "Result", "Results": "Results", "Reconfigured": "Reconfigured",
    "Seconds": "StepSeconds", ("Station", "Property"): "StationName", "Booking": "Booking", "Conflicts": "Conflicts",
    "BookingId": "BookingId", "Tentative": "Tentative", "Renew": "RenewPeriod", "Product": "Product", ("Product", "SubmodelElementCollection"): "ProductRecord", "Quantity": "Quantity",
    "Agents": "Agents", "Steps": "Steps", "Name": "Name", "Outcome": "Outcome", "Detail": "Detail",
    "Travel": "TravelTimes", **{n: n for n in ("FromStation", "ToStation", "FromX", "FromY", "FromRz", "ToX", "ToY", "ToRz",
                                              "TravelSeconds", "TravelDistance")},
}
BOOKING_FIELDS = {"id": "BookingId", "unit": "Unit", "agent": "Agent", "step": "Step", "start": "Start",
                  "end": "End", "state": "BookingState", "expires": "Expires", "priority": "PriorityKey",
                  "ttl": "BookingLifetime"}
PARENTS = {"Booking": BOOKING_FIELDS, "Steps": {"Step": "StepAttempt"}, "Travel": {"": "TravelLeg"}}


def reference(id_: str) -> dict:
    return {"type": "ExternalReference", "keys": [{"type": "GlobalReference", "value": id_}]}


def concept_of(element: dict, parent: str | None = None) -> Concept | None:
    """The concept an element is, None if the vocabulary does not name it."""
    return _concept(str(element.get("idShort") or ""), element.get("modelType"), parent)


@functools.lru_cache(maxsize=4096)                     # (looked up for every element of every message)
def _concept(name: str, model_type: str | None, parent: str | None) -> Concept | None:
    bare = re.sub(r"\d+$", "", name)
    found = (PARENTS.get(parent or "", {}).get(name) or PARENTS.get(parent or "", {}).get(bare)
             or NAMES.get((name, model_type)) or NAMES.get(name) or NAMES.get(bare))
    return CONCEPTS.get(found) if found else None


def described(elements: list[dict], parent: str | None = None) -> list[dict]:
    """``elements`` with the semantic ID of each the vocabulary names (copies; the elements are not changed)."""
    found = []
    for element in elements:
        if not isinstance(element, dict):
            found.append(element)
            continue
        element = dict(element)
        concept = concept_of(element, parent)
        if concept is not None and "semanticId" not in element:
            element["semanticId"] = reference(concept.id)
        if _children(element):
            element["value"] = described(element["value"], re.sub(r"\d+$", "", str(element.get("idShort") or "")))
        found.append(element)
    return found


def undescribed(elements: list[dict], path: str = "") -> list[str]:
    """The paths of the elements that carry no semantic ID (the skill's own under ``OPAQUE`` aside)."""
    found = []
    for element in elements or []:
        if not isinstance(element, dict):
            continue
        name = str(element.get("idShort") or "")
        if "semanticId" not in element:
            found.append(f"{path}/{name}")
        if _children(element):
            found += undescribed(element["value"], f"{path}/{name}")
    return found


def _children(element: dict) -> bool:
    """Whether the element holds elements of ours: a collection or list, not the skill's (``OPAQUE``)."""
    return (isinstance(element.get("value"), list) and element.get("idShort") not in OPAQUE
            and element.get("modelType") in ("SubmodelElementCollection", "SubmodelElementList"))


def concept_descriptions() -> list[dict]:
    return [c.description() for c in CONCEPTS.values()]


if __name__ == "__main__":
    json.dump({"conceptDescriptions": concept_descriptions()}, sys.stdout, indent=2)
