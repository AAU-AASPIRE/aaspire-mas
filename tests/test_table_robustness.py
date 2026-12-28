"""The transport agent and its table when something goes wrong at the same moment (28 Dec): an abort while a leg is
handed to the table, a controller that does not answer once, a unit released meanwhile, a shuttle that never got away."""
import asyncio

import pytest

pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                    exc_type=ImportError)

from aaspire_mas import Runtime, SimClock, run                                 # noqa: E402
from aaspire_mas.baby import order                                             # noqa: E402
from aaspire_mas.baby.planned_line import start_planned                        # noqa: E402
from aaspire_mas.baby.transport_agent import BACK_IN_SERVICE                   # noqa: E402
from aaspire_mas.governance import QUARANTINE, order as give_order              # noqa: E402
from aaspire_mas.protocols.modules import ABORT, RECOVER                       # noqa: E402
from aaspire_mas.trace import MemoryTracer                                     # noqa: E402


def on_the_table(act, units=1, shuttles=1, **options):
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await start_planned("lab", shuttles, **options)
            batch = await order(planned.line, units, wip=shuttles, steps=planned.steps, settings=planned.settings) \
                if units else None
            while units and not batch.units:
                await runtime.clock.sleep(0.05)
            return await act(planned, batch, runtime)
    return run(main(), SimClock())


def slowly(transport, clock, what, seconds=1.0):
    """``transport``'s calls of the port's ``what`` take a while, as they do on the real table's thread."""
    table = transport._table

    async def call(function, *args):
        if getattr(function, "__name__", "") == what:
            await clock.sleep(seconds)
        return await table(function, *args)
    transport._table = call


def failing(port, name, times=1):
    """``port.name`` raises ``times`` times: the controller does not answer."""
    call, left = getattr(port, name), [times]

    def once(*args, **kwargs):
        if left[0] > 0:
            left[0] -= 1
            raise ConnectionError("the controller does not answer")
        return call(*args, **kwargs)
    setattr(port, name, once)
    return left


async def until(clock, condition, seconds=120.0):
    end = clock.monotonic() + seconds
    while not condition():
        assert clock.monotonic() < end, "it did not come to that"
        await clock.sleep(0.05)


def test_a_leg_being_handed_to_the_table_when_the_line_aborts_ends_with_it():
    async def act(planned, batch, runtime):
        transport, clock = planned.transport, runtime.clock
        unit = batch.units[0]
        await until(clock, lambda: unit.docked_at == "infeed")
        slowly(transport, clock, "go")
        await until(clock, lambda: unit.docked_at is None)              # its next leg accepted
        await clock.sleep(0.5)
        assert unit.unit in transport.performing
        assert await transport.control(ABORT, {}) is None
        await clock.sleep(2.0)
        return unit.leg, dict(transport.legs), dict(transport.performing), transport.table_state
    leg, legs, performing, state = on_the_table(act)
    assert leg is None and not legs and not performing and state == "Aborted"


def test_an_abort_while_the_table_is_put_back_to_work_wins():
    async def act(planned, batch, runtime):
        transport, clock = planned.transport, runtime.clock
        await transport.control(ABORT, {})
        slowly(transport, clock, "resume")
        back = asyncio.get_running_loop().create_task(transport.control(RECOVER, {}))
        await clock.sleep(0.5)
        await transport.control(ABORT, {})
        return await back, transport.table_state
    why, state = on_the_table(act, units=0)
    assert why and state == "Aborted"


def test_a_leg_the_table_did_not_take_leaves_nothing_behind():
    async def act(planned, batch, runtime):
        """The Outfeed's leg (the transport agent unloads) not taken once: the next leg does not end the unit."""
        transport, clock = planned.transport, runtime.clock
        unit = batch.units[0]
        submit, failed = planned.port.submit, []

        def once(shuttle, priority, legs, *args):
            if not failed and any(leg[1] == "Outfeed" for leg in legs):
                failed.append(shuttle)
                raise ConnectionError("the controller does not answer")
            return submit(shuttle, priority, legs, *args)
        planned.port.submit = once
        await until(clock, lambda: batch.done.is_set(), 600)
        assert failed and unit.complete
        return set(transport.unloading), dict(transport.performing), dict(transport.legs)
    assert on_the_table(act, ends=False) == (set(), {}, {})


def test_a_shuttle_whose_unit_is_released_while_the_controller_is_away_is_let_go_after():
    async def act(planned, batch, runtime):
        port, clock = planned.port, runtime.clock
        await until(clock, lambda: batch.units[0].docked_at == "outfeed")
        failing(port, "go", 3)
        await asyncio.wait_for(batch.done.wait(), 600)
        await clock.sleep(30)
        free = [port.idle(x) for x in port.shuttles], planned.transport._taken()
        second = await order(planned.line, 1, wip=1, steps=planned.steps, settings=planned.settings, name="next", batch="batch-2")
        await asyncio.wait_for(second.done.wait(), 600)
        return free, second.units[0].complete
    assert on_the_table(act) == (([True], set()), True)


def test_a_unit_released_while_the_transport_agent_was_away_gives_its_shuttle_back():
    async def act(planned, batch, runtime):
        clock, supervisor = runtime.clock, planned.line.supervisor
        unit = batch.units[0]
        await until(clock, lambda: unit.docked_at == "filler")
        child = supervisor.children["transport"]
        await child.agent.stop()                                       # its computer restarts, say
        await give_order(runtime.transport, unit.address, QUARANTINE, by="quality", why="a suspect seal")
        await asyncio.wait_for(batch.done.wait(), 1800)
        after = await supervisor._start(child, previous=child.agent)
        await clock.sleep(5)
        return dict(after.units), dict(after.to_clear), {unit.shuttle: unit.unit}
    units, to_clear, expected = on_the_table(act)
    assert units == {} and to_clear == expected


def test_what_the_table_saw_is_told_though_telling_it_failed_once():
    async def act(planned, batch, runtime):
        """The leg's end comes in the same tick as an event that cannot be published."""
        transport, clock = planned.transport, runtime.clock
        unit = batch.units[0]
        tick, publish = planned.port.tick, transport.events.publish

        def with_another(now):
            found = tick(now)
            if any(what == "arrived" and dock == "Filling" for _, _, what, dock in found):
                found = [(now, 1, "blocked", "Capping"), *found]
            return found
        failed = []

        async def once(kind, **data):
            if not failed:
                failed.append(kind)
                raise ConnectionError("no session")
            await publish(kind, **data)
        planned.port.tick, transport.events.publish = with_another, once
        await until(clock, lambda: failed, 120)
        await clock.sleep(1.0)
        return unit.docked_at
    assert on_the_table(act) == "filler"


def test_a_shuttle_out_of_service_on_its_way_does_not_go_on_there_once_it_is_back():
    async def act(planned, batch, runtime):
        port, clock = planned.port, runtime.clock
        await until(clock, lambda: port.moving and port.coord.way(next(iter(port.moving))))
        shuttle = next(iter(port.moving))
        await clock.sleep(0.3)
        port.driver.accident(shuttle)
        await until(clock, lambda: shuttle in port.out)
        return shuttle in port.coord.goals
    assert on_the_table(act) is False


def test_a_shuttle_with_a_place_to_go_to_and_no_way_there_can_be_cleared():
    async def act(planned, batch, runtime):
        port, clock = planned.port, runtime.clock
        shuttle = port.shuttles[0]
        await clock.sleep(1.0)
        port.moving[shuttle] = "somewhere"                               # sent there, and no way found
        port.coord.goals[shuttle] = ["somewhere", lambda *a: None, None, None]
        standing = port.cleared(shuttle, clock.now())
        return standing, shuttle in port.moving, shuttle in port.coord.goals
    assert on_the_table(act, units=0) == (None, False, False)


@pytest.mark.parametrize("how", ["crash", "given up", "stop"])
def test_a_shuttle_stays_at_the_dock_until_the_module_has_ended_its_step_whatever_becomes_of_its_unit(how):
    """The needle is down: a unit whose agent crashed, was given up or was stopped by a person in the middle of its
    filling does not take its vial away from under it."""
    async def act(planned, batch, runtime):
        port, clock, filler = planned.port, runtime.clock, planned.line.resources["filler"]
        unit = batch.units[0]
        await until(clock, lambda: filler.doing)
        await clock.sleep(1.0)
        child = planned.line.supervisor.children[unit.address]
        if how == "given up":
            child.intensity = 0
        if how == "stop":
            assert (await give_order(runtime.transport, unit.address, "stop", "test", "not this one"))["accepted"]
        else:
            child.agent._crash("a test")
        moved = False
        while filler.doing:
            moved = moved or unit.shuttle not in port.docked
            await clock.sleep(0.05)
        await asyncio.wait_for(batch.done.wait(), 120)
        await clock.sleep(10.0)
        return moved, port.at[unit.shuttle] in port.buffers, list(planned.transport.to_clear) == [unit.shuttle]
    assert on_the_table(act) == (False, True, True)


def test_a_person_frees_a_shuttle_from_a_dock_whose_module_s_agent_died_at_work():
    """Its last state says it is at work and nobody will ever say otherwise: the person who looked at it decides."""
    async def act(planned, batch, runtime):
        port, transport, clock, filler = planned.port, planned.transport, runtime.clock, planned.line.resources["filler"]
        unit = batch.units[0]
        await until(clock, lambda: filler.doing)
        last = (await runtime.transport.latest("resource/filler/state"))[0].payload
        assert b'"doing": [' in last
        await give_order(runtime.transport, unit.address, "stop", "test", "not this one")
        await clock.sleep(2.0)
        alive = await transport.control(BACK_IN_SERVICE, {"shuttle": unit.shuttle})
        await filler.stop()
        await runtime.transport.publish("resource/filler/state", last, keep=True, history=1)       # (killed: it said nothing)
        await clock.sleep(20.0)
        stays = unit.shuttle in port.docked
        first = await transport.control(BACK_IN_SERVICE, {"shuttle": unit.shuttle})
        await clock.sleep(10.0)
        second = await transport.control(BACK_IN_SERVICE, {"shuttle": unit.shuttle})
        await clock.sleep(10.0)
        return alive, stays, first, second, port.idle(unit.shuttle), dict(transport.to_clear)
    alive, stays, first, second, idle, to_clear = on_the_table(act)
    assert "still at work" in alive and stays and "once it stands there" in first
    assert second is None and idle and to_clear == {}
