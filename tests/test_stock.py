"""A module's stock (aaspire_mas.protocols.stock): counted per run, the call when it runs low, Unavailable when
empty, refilled by a person's order; the slot of a nest for the robot."""
from __future__ import annotations

import pytest

from aaspire_mas import Runtime, SimClock, run
from aaspire_mas import baby
from aaspire_mas.governance import TAKE_OUT, order
from aaspire_mas.protocols.stock import NESTS, REFILL, RESTOCKED, SET_STOCK, STOCK_LOW, Stock, load
from aaspire_mas.trace import MemoryTracer


def test_a_supply_runs_out_and_a_collection_fills_slot_by_slot():
    stoppers = Stock("Stoppers", capacity=7, low=2)
    assert (stoppers.level, stoppers.left, stoppers.empty, stoppers.call) == (7, 7, False, "Replenish")
    calls = [stoppers.take() for _ in range(7)]
    assert calls == [False, False, False, False, True, False, False]       # once, at 2 left
    assert stoppers.empty and stoppers.calling
    stoppers.refill(3)
    assert (stoppers.level, stoppers.calling) == (3, False)
    stoppers.refill()
    assert stoppers.level == 7

    infeed = Stock("Containers", nest="vial-18")
    assert infeed.capacity == NESTS["vial-18"][1] == 25
    assert [infeed.slot for _ in range(3) if infeed.take() or True] == [2, 3, 4]    # slot 1 taken first
    outfeed = Stock("Finished", nest="syringe", collect=True, low=1)
    assert (outfeed.capacity, outfeed.level, outfeed.slot, outfeed.call) == (25, 0, 1, "TakeAway")
    for _ in range(24):
        outfeed.take()
    assert outfeed.calling and outfeed.slot == 25 and not outfeed.empty
    outfeed.take()
    assert outfeed.empty
    outfeed.refill()                                    # emptied
    assert (outfeed.level, outfeed.slot, outfeed.calling) == (0, 1, False)


def test_a_stock_turned_off_never_runs_out_and_a_change_starts_it_afresh():
    caps = Stock("Caps")
    assert caps.off and not any(caps.take() for _ in range(100)) and not caps.empty
    caps.change(capacity=5, low=1)
    assert (caps.level, caps.left) == (5, 5)            # turned on: full
    caps.take()
    caps.change(capacity=1000)                          # a showcase: the count kept, the limit high
    assert (caps.capacity, caps.level) == (1000, 4)
    caps.change(capacity=0)
    assert caps.off and not caps.empty
    nest = Stock("Containers", nest="vial-18")
    nest.take()
    nest.change(nest="cartridge")                       # another product's nest: full again
    assert (nest.capacity, nest.level, nest.slot) == (25, 25, 1)
    with pytest.raises(ValueError):
        Stock("x", nest="tray-99")
    with pytest.raises(ValueError):
        nest.change(nest="tray-99")


def test_the_stocks_are_read_from_a_file(tmp_path):
    path = tmp_path / "stock.yaml"
    path.write_text("Stoppering: {Stoppers: {capacity: 7, low: 2}}\n"
                    "Unloading: {Finished: {nest: vial-10, collect: true, skills: [Unloading]}}\n", encoding="utf-8")
    found = load(path)
    assert found["Stoppering"]["Stoppers"].capacity == 7
    assert (found["Unloading"]["Finished"].capacity, found["Unloading"]["Finished"].skills) == (25, ["Unloading"])


def test_a_module_out_of_stock_is_not_used_until_it_is_refilled():
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            line = await baby.start(resources=baby.module_skills(), stocks={"capper-1": [Stock("Caps", capacity=2, low=1)]})
            transport, clock = runtime.transport, runtime.clock
            await order(transport, "capper-2", TAKE_OUT, "operator", "only one capper today")
            capper = line.resources["capper-1"]
            low = await capper.events.subscribe(STOCK_LOW, RESTOCKED, history=False)
            batch = await baby.order(line, 3, wip=3)
            for _ in range(600):
                if len(capper.runs) == 2 and not capper.doing:
                    break
                await clock.sleep(1)
            await clock.sleep(30)                         # the third unit waits: nothing caps it
            waited = (len(capper.runs), sum(u.complete for u in batch.units), capper.assess("Cap")[0])
            refused = await order(transport, "capper-1", REFILL, "operator", "caps refilled", stock="Nope")
            too_many = await order(transport, "capper-1", REFILL, "operator", "caps refilled", count=7)
            answer = await order(transport, "capper-1", REFILL, "operator", "caps refilled", count=2)
            await batch.done.wait()
            changed = await order(transport, "capper-1", SET_STOCK, "operator", "showcase", capacity=0)
            events = [await low.get() for _ in range(4)]
            state = capper.stock_state()["Caps"]
            return waited, (refused, too_many), answer, changed, events, state, capper, batch
    waited, refused, answer, changed, events, state, capper, batch = run(main(), SimClock())
    assert waited[:2] == (2, 2) and waited[2] == "Unavailable"
    assert not refused[0]["accepted"] and "no stock 'Nope'" in refused[0]["why"]
    assert not refused[1]["accepted"] and "Caps holds 0 to 2, not 7" in refused[1]["why"]
    assert answer["accepted"] and changed["accepted"]
    assert all(u.complete for u in batch.units) and len(capper.runs) == 3
    assert [e.kind for e in events] == [STOCK_LOW, RESTOCKED, STOCK_LOW, RESTOCKED]     # low again after the third
    assert events[0].data["left"] == 1 and events[0].data["call"] == "Replenish"
    assert state["capacity"] == 0 and not state["empty"] and not state["calling"]


def test_a_nest_gives_the_robot_its_slot_and_an_agent_restarted_goes_on_counting():
    async def main():
        async with Runtime(tracer=MemoryTracer()):
            line = await baby.start(resources={"loader": [baby.Skill("Load", 2.0)]},
                                    stocks={"loader": [Stock("Containers", nest="vial-18", low=3)]})
            loader = line.resources["loader"]
            assert loader.stock_arguments("Load", {"Slot", "Nest", "Speed"}) == {"Slot": 1.0, "Nest": 1.0}
            assert loader.stock_arguments("Load", {"Speed"}) == {}
            for _ in range(4):
                await loader.stock_taken("Load")
            slot = loader.stock_arguments("Load", {"Slot"})
            again = line.supervisor.children["loader"].make(loader)      # as the supervisor makes it again
            return slot, again.stock_state()["Containers"]
    slot, state = run(main(), SimClock())
    assert slot == {"Slot": 5.0}
    assert (state["level"], state["slot"], state["nest_number"]) == (21, 5, 1)
