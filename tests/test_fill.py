"""A vial that does not hold what its product asks for (``protocols.fill``, ``line.judged``): topped up with what is missing,
twice at most, and rejected when that does not put it right. On the AAS line's agents, the weights those of the module's
scale: each says what its own dose weighed, as the filling module does (it tares with the vial on it)."""
import asyncio

import pytest

pytest.importorskip("aas_model")

from test_merged_line import PROCESS, STEPS, VIAL, line                       # noqa: E402, F401
from aaspire_mas import Runtime, SimClock, run                                # noqa: E402
from aaspire_mas.baby.product import Settings                                 # noqa: E402
from aaspire_mas.line.execute import SimulatedExecutor                        # noqa: E402
from aaspire_mas.line.planned import PlannedProduct                           # noqa: E402
from aaspire_mas.line.resource import ResourceAgent                           # noqa: E402
from aaspire_mas.line.story import stand_in                                   # noqa: E402
from aaspire_mas.protocols.fill import (IN_TOLERANCE, OUT_OF_TOLERANCE, UNDERFILLED, Fill, asking, fill_of, of_product,
                                        volume_of)                            # noqa: E402
from aaspire_mas.trace import MemoryTracer                                    # noqa: E402

NAMES = {IN_TOLERANCE: "InTolerance", UNDERFILLED: "Underfilled", OUT_OF_TOLERANCE: "OutOfTolerance", None: None}
FLAT = {**VIAL, "submodels": [s for s in VIAL["submodels"] if s["idShort"] != "BillOfProcesses"]}


def test_what_a_weight_means_is_what_the_products_aas_asks_for():
    filling = next(e for s in VIAL["submodels"] if s["idShort"] == "CapabilityDescription" for r in s["submodelElements"]
                   for e in r["value"] if e["idShort"] == "Filling")
    asked = fill_of([filling])
    assert asked == Fill(2.0, 1.9, 2.1, 1.0)
    assert [asked.result(w) for w in (1.89, 1.9, 2.1, 2.11)] == [UNDERFILLED, IN_TOLERANCE, IN_TOLERANCE, OUT_OF_TOLERANCE]
    assert asked.missing(1.2) == 0.8 and asked.missing(2.5) == 0.0
    again = asking([filling], 0.8)
    assert volume_of(again) == 0.8 and volume_of([filling]) == 2.0            # the product's own is left as it is
    assert fill_of(of_product(Fill(2.0, 1.9, 2.1))) == asked
    assert fill_of([]) is None
    assert Fill(2.0, 1.52, 1.68, 0.8).missing(1.2) == 0.5                     # a liquid lighter than water: 0.4 g is 0.5 mL


def fill(line, weights: list, product=VIAL, process=PROCESS, **settings):      # noqa: F811
    """One vial, the filling module's scale reading ``weights`` one after the other."""
    modules, docks = line
    left, asked = list(weights), []

    def weigh(offer):
        asked.append(offer.arguments.get("Volume"))
        return {"FillWeight": left.pop(0)}
    results = {"Filling": weigh, "Inspection": {"InspectionResult": "Passed"}}
    modules = {**modules, "RejectingModule": stand_in(modules["InspectionModule"], "RejectingModule", "Rejecting")}

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            for name, env in modules.items():
                agent = ResourceAgent(name.lower(), env, lambda env: SimulatedExecutor(1.0, results=results))
                agent.dock = docks.get(name)
                await agent.start()
            vial = PlannedProduct("vial-1", product, Settings(answer_seconds=1.0, again_seconds=0.5, **settings), process)
            await vial.start()
            await asyncio.wait_for(vial.finished.wait(), 3600)
            return vial, runtime.tracer
    vial, tracer = run(main(), SimClock())
    fills = [(d.results["FillWeight"], NAMES[d.results["FillResult"]]) for d in vial.history if d.step == "Filling"]
    return vial, tracer, asked, fills


def test_a_weight_alone_takes_the_vial_on_through_its_process_graph(line):    # noqa: F811
    vial, _, asked, fills = fill(line, [2.0])                                 # (the module says no FillResult: the vial does)
    assert [d.step for d in vial.history] == STEPS and vial.complete and not vial.rejected
    assert asked == [2.0] and fills == [(2.0, "InTolerance")]


def test_an_underfilled_vial_is_topped_up_with_what_is_missing(line):         # noqa: F811
    vial, tracer, asked, fills = fill(line, [1.2, 0.8])
    assert asked == [2.0, 0.8] and fills == [(1.2, "Underfilled"), (2.0, "InTolerance")]
    assert [d.step for d in vial.history] == ["Loading", "Filling", *STEPS[1:]] and vial.complete and not vial.rejected
    top_up = tracer.where(kind="decision", what="top up")
    assert [(d["chosen"], d["attempt"]) for d in top_up] == [("0.8 mL", 1)]
    again = [e["results"] for e in tracer.where(kind="unit") if e.get("node") == "Filling"][1]
    assert again["AddedWeight"] == 0.8 and again["TopUp"] == 1                # its record: what the dose weighed


def test_a_vial_still_short_after_two_top_ups_is_rejected(line):              # noqa: F811
    vial, tracer, asked, fills = fill(line, [0.4, 0.5, 0.5])
    assert asked == [2.0, 1.6, 1.1]
    assert fills == [(0.4, "Underfilled"), (0.9, "Underfilled"), (1.4, "OutOfTolerance")]
    assert vial.history[-1].step == "Rejecting" and vial.complete
    assert "1.4 g, 0.6 mL short after 2 top-ups" in vial.rejected
    assert [e["outcome"] for e in tracer.where(kind="unit") if e.get("event") == "released"] == ["rejected"]


def test_a_vial_with_too_much_in_it_is_rejected_at_once(line):                # noqa: F811
    vial, _, asked, fills = fill(line, [2.4])
    assert asked == [2.0] and fills == [(2.4, "OutOfTolerance")]
    assert vial.history[-1].step == "Rejecting" and "2.4 g, more than its product allows" in vial.rejected


def test_a_top_up_smaller_than_the_module_can_dose_ends_in_a_reject(line):    # noqa: F811
    vial, _, asked, _ = fill(line, [1.7])                                     # 0.3 mL: the module doses 0.5 mL and more
    assert asked == [2.0]
    assert vial.history[-1].step == "Rejecting" and "no module doses that" in vial.rejected


def test_a_product_that_allows_no_top_up_is_rejected(line):                   # noqa: F811
    vial, _, asked, _ = fill(line, [1.2], top_ups=0)
    assert asked == [2.0] and vial.history[-1].step == "Rejecting"


def test_a_products_plain_sequence_is_topped_up_and_judged_too(line):         # noqa: F811
    vial, _, asked, fills = fill(line, [1.2, 0.8], FLAT, None)
    assert asked == [2.0, 0.8] and fills[-1] == (2.0, "InTolerance") and vial.complete and not vial.rejected
    vial, _, _, _ = fill(line, [2.4], FLAT, None)
    assert vial.history[-1].step == "Rejecting"                               # (before, it went on to the stoppering)
