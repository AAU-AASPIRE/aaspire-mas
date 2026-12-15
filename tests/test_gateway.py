"""The gateway: the line's state and its six commands, carried out as people's orders to the agents."""
import asyncio

import pytest

from aaspire_mas import Runtime, SimClock, run
from aaspire_mas.gateway import ABORTED, EXECUTE, HELD, IDLE, STOPPED, STOPPING, Gateway
from aaspire_mas.trace import MemoryTracer


def test_a_command_is_refused_without_who_and_why_out_of_its_states_and_under_the_behaviour_tree():
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            gateway = Gateway(runtime.transport, state=EXECUTE)
            assert not (await gateway.command("hold", "", "test"))["accepted"]
            assert "not taken in Execute" in (await gateway.command("start", "test", "why"))["refused"]
            assert "no command" in (await gateway.command("jump", "test", "why"))["refused"]
            refused = await gateway.switch("bt", "test", "why")
            assert not refused["accepted"] and "Idle or Stopped" in refused["refused"]
            assert (await gateway.command("abort", "test", "an emergency"))["accepted"]
            assert gateway.state == ABORTED
            assert (await gateway.command("reset", "test", "cleared"))["accepted"] and gateway.state == IDLE
            assert (await gateway.switch("bt", "test", "the tree's turn"))["accepted"]
            refused = await gateway.command("start", "test", "why")
            assert not refused["accepted"] and "behaviour tree" in refused["refused"] and gateway.state == IDLE
            kept = await runtime.transport.latest("line/state")
            assert kept and b'"orchestrator": "bt"' in kept[0].payload
    run(main(), SimClock())


planned_line = pytest.importorskip("aaspire_mas.baby.planned_line", reason="planar-controller is not beside aaspire-mas")


def steps_begun(tracer, after: float, before: float) -> list[dict]:
    return [e for e in tracer.entries if e.get("kind") == "step" and e.get("event") == "accepted"
            and after <= e.get("time", 0) < before]


def test_hold_lets_the_steps_running_finish_and_begins_no_other_until_unhold():
    from aaspire_mas.baby import order

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            clock = runtime.clock
            planned = await planned_line.start_planned("lab", 3)
            batch = await order(planned.line, 4, wip=3, steps=planned.steps, settings=planned.settings)
            gateway = Gateway(runtime.transport)
            await clock.sleep(25)
            held = await gateway.command("hold", "test", "a look at the line")
            assert held["accepted"] and gateway.state == HELD
            assert {o["action"] for o in held["orders"]} == {"pause"} and all(o["accepted"] for o in held["orders"])
            t_hold = clock.now()
            await clock.sleep(60)                               # long enough for any step running to end
            t_unhold = clock.now()
            assert (await gateway.command("unhold", "test", "go on"))["accepted"] and gateway.state == EXECUTE
            await asyncio.wait_for(batch.done.wait(), 600)
            return runtime.tracer, batch, t_hold, t_unhold
    tracer, batch, t_hold, t_unhold = run(main(), SimClock())
    assert steps_begun(tracer, 0, t_hold)
    assert not steps_begun(tracer, t_hold + 1, t_unhold), "a step began while the line was held"
    assert steps_begun(tracer, t_unhold, t_unhold + 600)
    assert sum(u.complete for u in batch.units) == 4


def test_stop_admits_no_unit_and_is_stopped_once_the_units_on_the_line_are_done():
    from aaspire_mas.baby import order

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            clock = runtime.clock
            planned = await planned_line.start_planned("lab", 2)
            batch = await order(planned.line, 4, wip=2, steps=planned.steps, settings=planned.settings)
            gateway = Gateway(runtime.transport)
            await clock.sleep(10)
            assert (await gateway.command("stop", "test", "end of the shift"))["accepted"] and gateway.state == STOPPING
            for _ in range(600):
                if gateway.state == STOPPED:
                    break
                await clock.sleep(1)
            assert gateway.state == STOPPED
            admitted = len(batch.units)
            assert (await gateway.command("reset", "test", "next shift"))["accepted"] and gateway.state == IDLE
            assert (await gateway.command("start", "test", "next shift"))["accepted"] and gateway.state == EXECUTE
            await asyncio.wait_for(batch.done.wait(), 600)
            return admitted, batch
    admitted, batch = run(main(), SimClock())
    assert admitted == 2                                       # the two on the line when it stopped
    assert sum(u.complete for u in batch.units) == 4


def test_abort_aborts_every_module_and_reset_recovers_them_with_the_units_in_quarantine():
    from aaspire_mas.baby import order
    from aaspire_mas.protocols.modules import ABORTED as MODULE_ABORTED, EXECUTE as MODULE_EXECUTE

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            clock = runtime.clock
            planned = await planned_line.start_planned("lab", 3)
            batch = await order(planned.line, 4, wip=3, steps=planned.steps, settings=planned.settings)
            gateway = Gateway(runtime.transport)
            await clock.sleep(30)
            aborted = await gateway.command("abort", "test", "a person in the cell")
            assert aborted["accepted"] and gateway.state == ABORTED
            moduled = {n: r for n, r in planned.line.resources.items() if r.module is not None}
            assert moduled and all(r.module.state == MODULE_ABORTED for r in moduled.values())
            assert all(o["accepted"] for o in aborted["orders"] if o["agent"] in moduled)
            await clock.sleep(5)
            reset = await gateway.command("reset", "test", "the cell is clear")
            assert reset["accepted"] and gateway.state == IDLE
            assert all(r.module.state == MODULE_EXECUTE for r in moduled.values())
            quarantined = [o["agent"] for o in reset["orders"] if o["action"] == "quarantine" and o["accepted"]]
            assert len(quarantined) == 3                          # the three on the line
            assert (await gateway.command("start", "test", "again"))["accepted"]
            await asyncio.wait_for(batch.done.wait(), 600)
            return batch
    batch = run(main(), SimClock())
    assert sum(u.complete for u in batch.units) == 1           # the fourth, admitted after start
