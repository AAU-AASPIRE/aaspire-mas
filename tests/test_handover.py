"""The product off its shuttle while the step still runs (30 Dec): the robot at the Outfeed lifts the vial off and carries
it on to its nest; its shuttle leaves then, and the next unit comes in, not at the step's end."""
import asyncio
from dataclasses import replace

import pytest

pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                    exc_type=ImportError)

from test_table_robustness import on_the_table, until                           # noqa: E402
from aaspire_mas.protocols.events import HANDED_OVER, OFF_SHUTTLE               # noqa: E402

SECONDS, LIFTED = 30.0, 3.0                                                     # an unloading, and when the vial is off


def slow_outfeed(planned, lifts=LIFTED / SECONDS):
    outfeed = planned.line.resources["outfeed"]
    outfeed.skills["Unload"] = replace(outfeed.skills["Unload"], duration=SECONDS, lifts=lifts)    # (the line's own is every test's)
    return outfeed


def test_the_shuttle_leaves_once_the_vial_is_off_it_and_the_next_unit_comes_in():
    async def act(planned, batch, runtime):
        port, clock, outfeed = planned.port, runtime.clock, slow_outfeed(planned)
        first = batch.units[0]
        await until(clock, lambda: outfeed.doing)
        began, shuttle = clock.monotonic(), first.shuttle
        assert shuttle in port.docked and first.docked_at == "outfeed"
        await clock.sleep(LIFTED - 0.5)
        assert shuttle in port.docked and not outfeed.clear                     # the gripper is still down at it
        await until(clock, lambda: first.off_shuttle is not None)
        await until(clock, lambda: shuttle not in port.docked)
        left = clock.monotonic() - began
        await until(clock, lambda: len(batch.units) == 2)
        admitted = clock.monotonic() - began
        await until(clock, lambda: batch.units[1].docked_at == "infeed")
        assert outfeed.doing and not first.finished.is_set() and first.shuttle is None      # and it still waits for the end
        waited = clock.monotonic() - began
        await asyncio.wait_for(batch.done.wait(), 300)
        return left, admitted, waited, [u.complete for u in batch.units], dict(planned.transport.to_clear), \
            sorted(planned.transport.units), batch.off, first.history[-1].end - first.history[-1].start, planned.port.driver.collisions
    left, admitted, waited, complete, to_clear, units, off, took, collisions = on_the_table(act, units=2)
    assert LIFTED - 0.1 < left < LIFTED + 1.5 and admitted < LIFTED + 1.5 and waited < SECONDS
    assert complete == [True, True] and not to_clear and not units and not off and not collisions
    assert took == pytest.approx(SECONDS, abs=0.5)


def test_a_module_that_tells_nothing_keeps_the_shuttle_to_the_end():
    async def act(planned, batch, runtime):
        clock, outfeed = runtime.clock, slow_outfeed(planned, 0.0)
        await until(clock, lambda: outfeed.doing)
        shuttle = batch.units[0].shuttle
        while outfeed.doing:
            assert shuttle in planned.port.docked and len(batch.units) == 1
            await clock.sleep(0.1)
        await asyncio.wait_for(batch.done.wait(), 300)
        return [u.complete for u in batch.units]
    assert on_the_table(act, units=2) == [True, True]


def test_only_a_step_that_takes_the_unit_off_the_line_lets_its_shuttle_go():
    """The loading robot has let go of the vial: it stands on the shuttle, which stays the unit's."""
    async def act(planned, batch, runtime):
        clock, infeed = runtime.clock, planned.line.resources["infeed"]
        infeed.skills["Load"] = replace(infeed.skills["Load"], duration=10.0, lifts=0.5)
        await until(clock, lambda: len(batch.units) == 2 and infeed.doing and infeed.clear)      # (the first is loaded already)
        unit = batch.units[1]
        await clock.sleep(1.0)
        assert infeed.doing and unit.shuttle in planned.port.docked and unit.off_shuttle is None
        await asyncio.wait_for(batch.done.wait(), 300)
        return unit.complete
    assert on_the_table(act, units=2) is True


@pytest.mark.parametrize("how", ["the step fails", "its agent crashes"])
def test_a_unit_off_its_shuttle_is_never_carried_again(how):
    """The vial hangs in the gripper: a person looks. Its shuttle is free, and no other is sent for it."""
    async def act(planned, batch, runtime):
        clock, outfeed, unit = runtime.clock, slow_outfeed(planned), batch.units[0]
        if how == "the step fails":
            outfeed.skills["Unload"].fails = 1
        await until(clock, lambda: unit.off_shuttle is not None)
        shuttle = unit.off_shuttle
        legs = len(runtime.tracer.where(kind="transport", event="accepted"))
        if how == "its agent crashes":
            unit._crash("a test")
        await asyncio.wait_for(batch.done.wait(), 300)
        await clock.sleep(10.0)
        last, port = batch.units[0], planned.port
        return last.quarantined != "", last.complete, len(runtime.tracer.where(kind="transport", event="accepted")) - legs, \
            dict(planned.transport.to_clear), shuttle in port.docked, last.history[-1].outcome
    assert on_the_table(act) == (True, False, 0, {}, False, "quarantine")


def test_what_is_told_is_told_once_and_nothing_after_the_step():
    async def act(planned, batch, runtime):
        clock, outfeed, unit = runtime.clock, slow_outfeed(planned), batch.units[0]
        await until(clock, lambda: outfeed.clear)
        outfeed.lifted()                                                         # (said twice)
        await until(clock, lambda: not outfeed.doing)
        outfeed.lifted()                                                         # (and after the end)
        await clock.sleep(1.0)
        await asyncio.wait_for(batch.done.wait(), 300)
        events = [e["event"] for e in runtime.tracer.where(kind="event")]
        return events.count(HANDED_OVER), events.count(OFF_SHUTTLE), outfeed.clear
    assert on_the_table(act) == (1, 1, False)
