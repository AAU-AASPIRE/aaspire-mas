"""An abort ordered by the line: the table sends no shuttle on and takes no leg until the line's reset, a module
that runs a skill is aborted under the session that occupies it, an aborted module is never cleared by a step,
and a table whose controller fails for a while is tried again."""
import asyncio

import pytest

pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                    exc_type=ImportError)

from aaspire_mas import Runtime, SimClock, run  # noqa: E402
from aaspire_mas.baby import order  # noqa: E402
from aaspire_mas.baby import planned_line  # noqa: E402
from aaspire_mas.gateway import IDLE, Gateway  # noqa: E402
from aaspire_mas.trace import MemoryTracer  # noqa: E402


def places(planned) -> dict:
    return {x: (round(r.x, 4), round(r.y, 4)) for x, r in planned.port.driver.read().items()}


def test_an_abort_stops_the_shuttles_until_the_reset():
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            clock = runtime.clock
            planned = await planned_line.start_planned("lab", 3)
            batch = await order(planned.line, 4, wip=3, steps=planned.steps, settings=planned.settings)
            gateway = Gateway(runtime.transport)
            while not planned.port.moving or not planned.transport.legs:
                await clock.sleep(0.1)
            assert (await gateway.command("abort", "test", "a person in the cell"))["accepted"]
            assert planned.transport.table_state == "Aborted" and not planned.transport.proposed
            await clock.sleep(4)                                        # the moves in flight end
            assert planned.port.still and not planned.transport.legs
            stood = places(planned)
            assert all(planned.port.graph.place_at(x, y) for x, y in stood.values())     # each on a place
            await clock.sleep(20)
            assert places(planned) == stood
            assert (await gateway.command("reset", "test", "the cell is clear"))["accepted"] and gateway.state == IDLE
            assert not planned.port.aborted and planned.transport.out_of_production() is None
            assert (await gateway.command("start", "test", "again"))["accepted"]
            await clock.sleep(20)
            for shuttle in planned.transport.to_clear.copy():                # a person takes the vials off
                assert (await gateway.shuttle(shuttle, "test", "the vial is off"))["accepted"]
            await asyncio.wait_for(batch.done.wait(), 900)
            return planned, batch
    planned, batch = run(main(), SimClock())
    assert sum(u.complete for u in batch.units) == 1                    # the one not yet on the line
    assert planned.port.driver.collisions == []


@pytest.mark.parametrize("at", [6, 10, 14])                   # (asked for a leg meanwhile, a unit asks again: none is given up)
def test_a_tick_that_fails_is_tried_again_and_no_leg_is_taken_meanwhile(at):
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await planned_line.start_planned("lab", 2)
            batch = await order(planned.line, 2, wip=2, steps=planned.steps, settings=planned.settings)
            await runtime.clock.sleep(at)
            ticked = planned.port._tick

            def failing(t, seen):
                raise ConnectionError("the controller does not answer")
            planned.port._tick = failing
            await runtime.clock.sleep(3)
            why = planned.transport.out_of_production()
            planned.port._tick = ticked
            await asyncio.wait_for(batch.done.wait(), 900)
            return why, batch, [e.get("event") for e in runtime.tracer.where(agent="transport", kind="table")]
    why, batch, events = run(main(), SimClock())
    assert "the controller does not answer" in why
    assert events.count("trouble") == 1 and events.count("runs again") == 1
    assert all(u.complete for u in batch.units)


def test_a_shuttle_lifted_off_the_table_is_out_of_service_and_the_others_go_on():
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await planned_line.start_planned("lab", 3)
            batch = await order(planned.line, 3, wip=3, steps=planned.steps, settings=planned.settings)
            await runtime.clock.sleep(20)
            driver, lifted = planned.port.driver, 2
            read = driver.read
            driver.read = lambda: {x: r for x, r in read().items() if x != lifted}
            await asyncio.wait_for(batch.done.wait(), 900)
            return planned, batch
    planned, batch = run(main(), SimClock())
    assert planned.transport.out == {2}
    assert sum(u.complete for u in batch.units) >= 2


# The modules -------------------------------------------------------------------------------------------------

class Dmp:
    """The module's Operations as the DMP answers them: only its occupant aborts it."""

    def __init__(self, state: int):
        self.now, self.occupant, self.calls = state, None, []

    def invoke(self, path: str, **arguments) -> dict:
        what, session = path.split(".")[0], arguments.get("Session")
        self.calls.append((what, session))
        if what == "Occupy":
            if self.occupant not in (None, session):
                return {"Accepted": False, "ErrorID": 7}
            self.occupant = session
        elif session != self.occupant:
            return {"Accepted": False, "ErrorID": 9}
        elif what == "Release":
            self.occupant = None
        elif what == "Abort":
            self.now = 9
        return {"Accepted": True, "ErrorID": 0}


def dmp_executor(dmp: Dmp):
    pytest.importorskip("aas_model")
    from aaspire_mas.line.execute import DmpExecutor
    executor = object.__new__(DmpExecutor)
    executor.asset, executor._session = "FillingModule", None
    executor.invoke, executor.state = dmp.invoke, lambda: dmp.now
    return executor


def test_through_the_dmp_a_running_module_is_aborted_under_its_own_session_and_a_free_one_occupied_for_it():
    from aaspire_mas.line.execute import ABORTED_MODULE
    dmp = Dmp(6)
    executor = dmp_executor(dmp)
    dmp.occupant = executor._session = "unit-1"                          # a skill runs
    assert run(executor.abort("a person in the cell")) is None
    assert dmp.now == ABORTED_MODULE and dmp.calls == [("Abort", "unit-1")]
    free = Dmp(6)
    assert run(dmp_executor(free).abort()) is None
    assert [c for c, _ in free.calls] == ["Occupy", "Abort", "Release"] and free.occupant is None
    taken = Dmp(6)
    taken.occupant = "hmi"
    assert "occupied by another session" in run(dmp_executor(taken).abort())


def test_through_the_dmp_a_step_does_not_clear_an_aborted_module():
    from aaspire_mas.line.aas import Offer
    from aaspire_mas.line.execute import ABORTED_MODULE, Failed
    dmp = Dmp(ABORTED_MODULE)
    with pytest.raises(Failed, match="a person's reset"):
        dmp_executor(dmp)._run(Offer("FillingModule", "Filling", "Filling", True, {}), "unit-1")
    assert [c for c, _ in dmp.calls] == ["Occupy", "Release"]


# Started again while the line is halted ------------------------------------------------------------------------

def test_an_abort_while_a_module_is_brought_up_at_its_agents_start_wins():
    from aaspire_mas.baby import Skill, SkillResource
    from aaspire_mas.protocols.modules import ABORTED, STOPPED, SimulatedModule

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            gateway = Gateway(runtime.transport, state=IDLE)
            await gateway.publish()
            module = SimulatedModule(state=STOPPED, seconds=5.0)
            agent = SkillResource("filler", [Skill("Fill", 4.0)], module=module)
            starting = asyncio.ensure_future(agent.start())
            await runtime.clock.sleep(1)                                 # its order does not reach the agent yet
            assert (await gateway.command("abort", "test", "a person in the cell"))["accepted"]
            await starting
            await runtime.clock.sleep(1)
            seen = module.state, agent.module_ok
            assert (await gateway.command("reset", "test", "clear"))["accepted"]
            return seen, agent.module_ok
    seen, after = run(main(), SimClock())
    assert seen == (ABORTED, False) and after


def test_an_agent_restarted_after_a_crash_stays_paused_and_taken_out_and_its_module_is_left_alone():
    from aaspire_mas.baby import Skill, SkillResource
    from aaspire_mas.governance import order as give
    from aaspire_mas.protocols.modules import STOPPED, SimulatedModule
    from aaspire_mas.supervisor import PERMANENT, Child, Supervisor

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            supervisor = Supervisor()
            await supervisor.start()
            module = SimulatedModule(state=STOPPED, seconds=1.0)
            first = await supervisor.supervise(Child("filler", lambda previous: SkillResource(
                "filler", [Skill("Fill", 4.0)], module=module), restart=PERMANENT))
            for action in ("take out", "pause"):
                assert (await give(runtime.transport, "filler", action, "test", "the operator's", 3.0))["accepted"]
            await module.stop("operator", 10)
            supervisor._crashed(first, "a fault of the test")
            await runtime.clock.sleep(5)
            now = supervisor.children["filler"].agent
            return first, now, now.running, module, runtime.tracer.where(agent="filler", event="ModuleFault")
    first, now, running, module, faults = run(main(), SimClock())
    assert now is not first and running and now.paused and not now.available and module.state == STOPPED
    assert not faults                                                    # what its operator does is no fault


def test_a_product_agent_restarted_while_the_line_is_held_begins_no_step_until_unhold():
    from aaspire_mas.gateway import HELD

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await planned_line.start_planned("lab", 2)
            batch = await order(planned.line, 1, wip=1, steps=planned.steps, settings=planned.settings)
            gateway = Gateway(runtime.transport)
            await runtime.clock.sleep(5)
            assert (await gateway.command("hold", "test", "a look"))["accepted"] and gateway.state == HELD
            supervisor = planned.line.supervisor
            name, child = next((n, c) for n, c in supervisor.children.items() if c.agent is batch.units[0])
            child.agent.paused = False                                   # (crashed before the order reached it)
            before = child.agent
            supervisor._crashed(before, "a fault of the test")
            await runtime.clock.sleep(5)
            held = child.agent.paused
            assert (await gateway.command("unhold", "test", "on"))["accepted"]
            await asyncio.wait_for(batch.done.wait(), 900)
            return before, held, batch
    before, held, batch = run(main(), SimClock())
    assert held and batch.units[0] is not before                         # the batch counts the agent that finished
