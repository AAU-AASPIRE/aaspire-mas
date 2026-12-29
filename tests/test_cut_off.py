"""A step cut off half way, and what was accepted by an agent that is gone (29 Dec): the vial is not filled again on a
guess, its shuttle stays under the needle until the module is at rest, and nobody waits ten minutes for a result that
does not come."""
import asyncio
import json

import pytest

pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                    exc_type=ImportError)

from aaspire_mas import Runtime, SimClock, baby, run                           # noqa: E402
from aaspire_mas.baby import order                                             # noqa: E402
from aaspire_mas.baby.planned_line import start_planned                        # noqa: E402
from aaspire_mas.baby.product import Step                                      # noqa: E402
from aaspire_mas.baby.resource import Skill                                    # noqa: E402
from aaspire_mas.baby.transport_agent import BACK_IN_SERVICE                   # noqa: E402
from aaspire_mas.protocols.modules import UNREACHABLE                          # noqa: E402
from aaspire_mas.trace import MemoryTracer                                     # noqa: E402

FILL = [Step("fill", "Fill", 5.0)]


def in_time(main):
    async def inside():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            return await main(runtime)
    return run(inside(), SimClock())


async def until(clock, condition, seconds=300.0):
    end = clock.monotonic() + seconds
    while not condition():
        assert clock.monotonic() < end, "it did not come to that"
        await clock.sleep(0.05)


# The module's own agent is gone in the middle of a step ---------------------------------------------------

@pytest.mark.parametrize("how", ["crash", "killed"])
def test_a_shuttle_stays_until_the_module_is_at_rest_though_the_module_s_own_agent_died_at_work(how):
    async def main(runtime):
        planned = await start_planned("lab", 1)
        batch = await order(planned.line, 1, wip=1, steps=planned.steps, settings=planned.settings)
        port, clock, supervisor = planned.port, runtime.clock, planned.line.supervisor
        child = supervisor.children["filler"]
        await until(clock, lambda: child.agent.doing)
        await clock.sleep(1.0)
        unit, module, began = batch.units[0], child.agent.module, clock.monotonic()
        ends = module.working_until
        if how == "crash":
            child.agent._crash("a test")
        else:                                                    # its process: what it said last is all that is left
            last = (await runtime.transport.latest("resource/filler/state"))[0].payload
            old = child.agent
            await old.stop()
            await runtime.transport.publish("resource/filler/state", last, keep=True, history=1)
            await clock.sleep(1.0)
            await supervisor._start(child, previous=old)
        left_early = False
        while clock.now() < ends:
            left_early = left_early or unit.shuttle not in port.docked
            await clock.sleep(0.05)
        await until(clock, lambda: unit.finished.is_set(), 60.0)
        waited = clock.monotonic() - began
        await clock.sleep(10.0)
        return (left_early, port.at[unit.shuttle] in port.buffers, list(planned.transport.to_clear) == [unit.shuttle],
                [(d.step, d.outcome) for d in unit.history][-1], waited < 30.0, child.agent.unconfirmed)
    assert in_time(main) == (False, True, True, ("fill", "quarantine"), True, None)


def test_a_module_whose_agent_was_started_again_takes_the_next_vial_once_it_is_at_rest():
    async def main(runtime):
        line = await baby.start(resources={"filler": [Skill("Fill", 5.0)]})
        batch = await order(line, 2, wip=2, steps=FILL)
        child = line.supervisor.children["filler"]
        await until(runtime.clock, lambda: child.agent.doing)
        await runtime.clock.sleep(1.0)
        ends = child.agent.module.working_until
        child.agent._crash("a test")
        await asyncio.wait_for(batch.done.wait(), 120)
        return [u.complete for u in batch.units], child.agent.runs[0].start >= ends
    complete, after = in_time(main)
    assert sorted(complete) == [False, True] and after


def test_a_module_lost_at_work_keeps_the_shuttle_until_a_person_frees_it():
    """Unplugged with the needle down: nobody can say where it stands, so nobody drives the vial away."""
    async def main(runtime):
        planned = await start_planned("lab", 1)
        batch = await order(planned.line, 1, wip=1, steps=planned.steps, settings=planned.settings)
        port, clock, filler = planned.port, runtime.clock, planned.line.resources["filler"]
        await until(clock, lambda: filler.doing)
        filler.module.fault(UNREACHABLE, "unplugged")
        unit = batch.units[0]
        await until(clock, lambda: unit.finished.is_set())
        await clock.sleep(30.0)
        stays = unit.shuttle in port.docked
        why = await planned.transport.control(BACK_IN_SERVICE, {"shuttle": unit.shuttle})
        await clock.sleep(15.0)
        return stays, "waiting place" in why, port.at[unit.shuttle] in port.buffers, bool(unit.quarantined)
    assert in_time(main) == (True, True, True, True)


def test_a_dock_whose_module_s_state_cannot_be_read_is_not_left():
    async def main(runtime):
        planned = await start_planned("lab", 1)
        batch = await order(planned.line, 1, wip=1, steps=planned.steps, settings=planned.settings)
        await until(runtime.clock, lambda: planned.line.resources["filler"].doing)
        latest = runtime.transport.latest

        async def away(key):
            raise OSError("no router")
        runtime.transport.latest = away
        unknown = await planned.transport._at_work(batch.units[0].shuttle)
        runtime.transport.latest = latest
        await asyncio.wait_for(batch.done.wait(), 600)
        return unknown, batch.units[0].complete
    assert in_time(main) == ("filler", True)


# A result that does not come ------------------------------------------------------------------------------

def test_a_step_nobody_knows_of_any_more_is_not_done_again_at_another_module():
    async def main(runtime):
        line = await baby.start(resources={"filler-1": [Skill("Fill", 5.0)], "filler-2": [Skill("Fill", 8.0)]})
        first = line.resources["filler-1"]

        async def never(skill):                                  # the end is lost: its agent forgets it
            first._under_way.clear()
            await asyncio.Event().wait()
        first.execute = never
        began = runtime.clock.monotonic()
        batch = await order(line, 1, wip=1, steps=FILL)
        await asyncio.wait_for(batch.done.wait(), 120)
        unit = batch.units[0]
        return ([(d.resource, d.outcome) for d in unit.history], line.resources["filler-2"].runs,
                runtime.clock.monotonic() - began < 30.0)
    assert in_time(main) == ([("filler-1", "quarantine")], [], True)


def test_a_long_step_is_waited_for():
    async def main(runtime):
        line = await baby.start(resources={"filler": [Skill("Fill", 300.0)]})
        batch = await order(line, 1, wip=1, steps=[Step("fill", "Fill", 300.0)])
        await asyncio.wait_for(batch.done.wait(), 400)
        return batch.units[0].complete
    assert in_time(main) is True


# The transport agent stops just as it accepts a leg ----------------------------------------------------------

@pytest.mark.parametrize("when", ["before it begins", "while the table takes it", "the table does not take it"])
def test_a_leg_accepted_just_as_the_transport_agent_crashes_is_carried_or_asked_for_again(when):
    async def main(runtime):
        planned = await start_planned("lab", 1)
        clock, supervisor, port = runtime.clock, planned.line.supervisor, planned.port
        child = supervisor.children["transport"]
        agent, submit, crashed = child.agent, port.submit, []

        def crash():
            crashed.append(clock.monotonic())
            agent._crash("a test")
        if when == "before it begins":
            perform = agent.perform

            async def gone(accept):
                if not crashed:
                    crash()
                    await asyncio.Event().wait()
                return await perform(accept)
            agent.perform = gone
        else:
            table = agent._table

            async def slowly(call, *args):
                if call == port.submit and not crashed:
                    crash()
                    await clock.sleep(0.5)
                    if when == "the table does not take it":
                        raise ConnectionError("the controller does not answer")
                return await table(call, *args)
            agent._table = slowly
            assert submit == port.submit
        batch = await order(planned.line, 1, wip=1, steps=planned.steps, settings=planned.settings)
        await asyncio.wait_for(batch.done.wait(), 300)
        return bool(crashed), batch.units[0].complete, child.agent is not agent, dict(child.agent.performing)
    assert in_time(main) == (True, True, True, {})


def test_what_a_module_s_agent_says_of_a_step_cut_off_is_in_its_state():
    async def main(runtime):
        line = await baby.start(resources={"filler": [Skill("Fill", 5.0)]})
        batch = await order(line, 1, steps=FILL)
        filler = line.resources["filler"]
        await until(runtime.clock, lambda: filler.doing)
        await filler.stop()
        state = json.loads((await runtime.transport.latest("resource/filler/state"))[0].payload)
        return state["doing"], state["unconfirmed"] == [batch.units[0].unit, "fill"]
    assert in_time(main) == (None, True)
