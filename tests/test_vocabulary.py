"""The ID semantic level (VDI/VDE 2193-1, section 4.3): every interaction element our agents send
carries the semantic ID of a concept the vocabulary describes, unless the protocol is agreed ID-free."""
import json

import pytest

from aaspire_mas import Runtime, SimClock, baby, run, vocabulary
from aaspire_mas.message import I40Message
from aaspire_mas.protocols.quotes import QUOTING, Quote
from aaspire_mas.trace import MemoryTracer


def sent_elements(tracer) -> list[tuple[str, list[str]]]:
    return [(e["message"]["frame"]["type"], vocabulary.undescribed(e["message"]["interactionElements"]))
            for e in tracer.entries if e["kind"] == "sent" and "message" in e]


def defined(tracer) -> set[str]:
    found = set()

    def walk(elements):
        for e in elements or []:
            if isinstance(e, dict):
                found.update(k["value"] for k in (e.get("semanticId") or {}).get("keys") or [])
                if vocabulary._children(e):
                    walk(e["value"])
    for e in tracer.entries:
        if e["kind"] == "sent" and "message" in e:
            walk(e["message"]["interactionElements"])
    return {i for i in found if i.startswith(vocabulary.VOCABULARY)}


def test_every_element_of_the_baby_lines_messages_has_a_described_semantic_id():
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            line = await baby.start(resources=baby.stations())
            batch = await baby.order(line, 3, wip=3)
            await batch.done.wait()
            return runtime.tracer
    tracer = run(main(), SimClock())
    elements = sent_elements(tracer)
    assert elements and not [x for x in elements if x[1]], [x for x in elements if x[1]][:5]
    assert defined(tracer) <= {c.id for c in vocabulary.CONCEPTS.values()}


def test_the_planned_lines_messages_too():
    pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                        exc_type=ImportError)
    from aaspire_mas.baby.planned_line import start_planned

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await start_planned("lab", 3, rule="state", motion_options={"paths": "auto"}, ends=True)
            batch = await baby.order(planned.line, 2, wip=2, steps=planned.steps, settings=planned.settings)
            await batch.done.wait()
            return runtime.tracer
    tracer = run(main(), SimClock())
    elements = sent_elements(tracer)
    assert elements and not [x for x in elements if x[1]], [x for x in elements if x[1]][:5]
    assert defined(tracer) <= {c.id for c in vocabulary.CONCEPTS.values()}


def test_a_name_means_by_its_model_type_and_its_parent():
    quote = Quote("Ready", "r", "a", "Fill", {"Volume": 2.0}, busy=[(1.0, 2.0)], station=(1.0, 2.0, 0.0), reasons=["x"])
    sent = json.loads(I40Message("inform", "a", "b", "c", [quote.element()], protocol=QUOTING).to_json())
    found = {e["idShort"]: e for e in sent["interactionElements"][0]["value"]}
    meaning = {k: e["semanticId"]["keys"][0]["value"].rsplit("/", 1)[-1] for k, e in found.items()}
    assert meaning["Busy"] == "BusyWindows" and meaning["Station"] == "StationPose" and meaning["Kind"] == "QuoteKind"
    assert found["Busy"]["value"][0]["semanticId"]["keys"][0]["value"].endswith("/BusyWindow")
    assert "semanticId" not in found["Arguments"]["value"][0]           # the skill's own
    assert I40Message.from_json(json.dumps(sent)).elements[0]["value"][0]["idShort"] == "Kind"   # still read by name


def test_an_id_free_protocol_goes_without(monkeypatch):
    monkeypatch.setattr(vocabulary, "ID_FREE", {QUOTING})
    sent = json.loads(I40Message("inform", "a", "b", "c", [Quote("Ready").element()], protocol=QUOTING).to_json())
    assert "semanticId" not in json.dumps(sent)


def test_each_concept_is_described_as_iec_61360_has_it():
    for description in vocabulary.concept_descriptions():
        content = description["embeddedDataSpecifications"][0]["dataSpecificationContent"]
        assert description["id"].startswith(vocabulary.VOCABULARY + "/") and content["definition"][0]["text"]
    assert len({d["id"] for d in vocabulary.concept_descriptions()}) == len(vocabulary.CONCEPTS)
