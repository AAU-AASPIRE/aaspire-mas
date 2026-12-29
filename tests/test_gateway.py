"""The gateway: the line's state, its unit mode and its seven commands, carried out as people's orders to
the agents."""
import asyncio

import pytest

from aaspire_mas import Runtime, SimClock, run
from aaspire_mas.gateway import ABORTED, EXECUTE, HELD, IDLE, STOPPED, STOPPING, Gateway
from aaspire_mas.trace import MemoryTracer


def test_a_command_is_refused_without_who_and_why_and_out_of_its_states():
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
            refused = await gateway.switch("bt", "test", "the tree's turn")       # (with one: test_gateway_tree.py)
            assert not refused["accepted"] and "no bt-controller" in refused["refused"] and gateway.orchestrator == "mas"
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
            assert len(quarantined) >= 2                          # those on the line; one with its step cut off is already
            await clock.sleep(2)
            assert all(u.quarantined for u in batch.units[:3])
            assert (await gateway.command("start", "test", "again"))["accepted"]
            await clock.sleep(20)                                 # the three stand on their shuttles, for a person
            assert (await gateway.shuttle(batch.units[0].shuttle, "test", "the vial is off"))["accepted"]
            await asyncio.wait_for(batch.done.wait(), 600)
            return batch
    batch = run(main(), SimClock())
    assert sum(u.complete for u in batch.units) == 1           # the fourth, admitted after start


def test_an_abort_reaches_the_modules_without_waiting_for_a_unit_that_does_not_answer():
    from aaspire_mas.baby import order
    from aaspire_mas.protocols.modules import ABORTED as MODULE_ABORTED

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            clock = runtime.clock
            planned = await planned_line.start_planned("lab", 3)
            batch = await order(planned.line, 4, wip=3, steps=planned.steps, settings=planned.settings)
            gateway = Gateway(runtime.transport)
            await clock.sleep(30)

            async def silent(action, arguments):
                await asyncio.Event().wait()
            batch.units[0].control = silent
            abort = asyncio.ensure_future(gateway.command("abort", "test", "a person in the cell"))
            await clock.sleep(0.5)                             # (a unit has 3 s to answer an order)
            states = {n: r.module.state for n, r in planned.line.resources.items() if r.module is not None}
            waiting = not abort.done()
            return states, planned.transport.table_state, waiting, await abort
    states, table, waiting, answer = run(main(), SimClock())
    assert states and set(states.values()) == {MODULE_ABORTED} and table == "Aborted"
    assert waiting and answer["accepted"]


def test_the_line_stops_its_modules_and_changes_mode_only_while_stopped_and_runs_only_in_production():
    """Stop: once no unit is left, every module stopped (its Stopping procedure). Mode: only while Stopped,
    every module stopped and put in it, released outside Production (the operators'); start and reset
    refused until it is back in Production; reset brings the modules to Execute again."""
    from aaspire_mas.baby import order
    from aaspire_mas.protocols.modules import EXECUTE as MODULE_EXECUTE, STOPPED as MODULE_STOPPED

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            clock = runtime.clock
            planned = await planned_line.start_planned("lab", 2)
            moduled = {n: r for n, r in planned.line.resources.items() if r.module is not None}
            gateway = Gateway(runtime.transport)
            refused = await gateway.command("mode", "test", "BCO", mode="Manual")
            assert not refused["accepted"] and "not taken in Execute" in refused["refused"]
            assert (await gateway.command("stop", "test", "BCO"))["accepted"]
            for _ in range(120):
                if gateway.state == STOPPED:
                    break
                await clock.sleep(1)
            assert gateway.state == STOPPED and gateway.commands[-1]["command"] == "stopped"
            assert moduled and all(r.module.state == MODULE_STOPPED for r in moduled.values())
            assert {o["action"] for o in gateway.commands[-1]["orders"]} == {"stop module"}
            machines = await gateway.machines()
            assert {m["kind"] for m in machines} == {"resource", "transport"}
            assert all(m["state"] == "Stopped" and not m["available"] for m in machines), machines
            assert "not_followed" not in gateway.commands[-1]
            assert not [e for e in runtime.tracer.entries if e.get("event") == "ModuleFault"]     # stopped by order
            assert not (await gateway.command("mode", "test", "lunch", mode="Lunch"))["accepted"]
            manual = await gateway.command("mode", "test", "BCO", mode="Manual")
            assert manual["accepted"] and manual["command"] == "mode Manual" and "not_followed" not in manual
            assert gateway.mode == "Manual" and gateway.view()["commands"]["reset"] is False
            assert all(r.module.mode == 3 and r.unit_mode == "Manual" and not r.module_ok for r in moduled.values())
            assert all(m["mode"] == "Manual" for m in await gateway.machines())
            assert "only in Production" in (await gateway.command("reset", "test", "BCO done"))["refused"]
            back = await gateway.command("mode", "test", "BCO done", mode="Production")
            assert back["accepted"] and all(r.module.mode == 1 and r.module.state == MODULE_STOPPED for r in moduled.values())
            assert (await gateway.command("reset", "test", "BCO done"))["accepted"] and gateway.state == IDLE
            assert all(r.module.state == MODULE_EXECUTE and r.module_ok for r in moduled.values())
            assert all(m["state"] == "Execute" and m["mode"] == "Production" and m["available"]
                       for m in await gateway.machines())
            assert (await gateway.command("start", "test", "production"))["accepted"]
            batch = await order(planned.line, 2, wip=2, steps=planned.steps, settings=planned.settings)
            await asyncio.wait_for(batch.done.wait(), 600)
            kept = await runtime.transport.latest("line/state")
            return batch, kept
    batch, kept = run(main(), SimClock())
    assert sum(u.complete for u in batch.units) == 2
    assert b'"mode": "Production"' in kept[0].payload


def test_a_machine_that_does_not_stop_aborts_the_line_and_the_mode_is_changed_from_aborted():
    """Strict stop: a module that does not reach Stopped aborts the line (every machine aborted, the entry
    saying which did not stop). From Aborted the mode is changed (the modules cleared to Stopped), and the
    line, back in Production, is reset."""
    from aaspire_mas.protocols.modules import (ABORTED as MODULE_ABORTED, EXECUTE as MODULE_EXECUTE, STOPPED as MODULE_STOPPED,
                                               ModuleError)

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            clock = runtime.clock
            planned = await planned_line.start_planned("lab", 2)
            moduled = {n: r for n, r in planned.line.resources.items() if r.module is not None}
            stuck = sorted(moduled)[0]

            async def cannot_stop(session, timeout):
                raise ModuleError("a vial stuck in the gripper", MODULE_EXECUTE)
            moduled[stuck].module.stop = cannot_stop
            gateway = Gateway(runtime.transport)
            assert (await gateway.command("stop", "test", "end of the shift"))["accepted"]
            for _ in range(120):
                if gateway.state != STOPPING:
                    break
                await clock.sleep(1)
            assert gateway.state == ABORTED, gateway.commands[-1]
            entry = gateway.commands[-1]
            assert entry["command"] == "aborted" and stuck in entry["why"] and "vial stuck" in entry["why"]
            assert all(r.module.state == MODULE_ABORTED for r in moduled.values())
            assert all(m["state"] == "Aborted" for m in await gateway.machines())
            del moduled[stuck].module.stop                  # the vial taken out
            manual = await gateway.command("mode", "test", "take the vial out", mode="Manual")
            assert manual["accepted"] and "not_followed" not in manual and gateway.state == ABORTED
            assert all(r.module.state == MODULE_STOPPED and r.module.mode == 3 for r in moduled.values())
            assert all(m["mode"] == "Manual" for m in await gateway.machines())
            assert (await gateway.command("mode", "test", "done", mode="Production"))["accepted"]
            assert (await gateway.command("reset", "test", "done"))["accepted"] and gateway.state == IDLE
            assert all(r.module.state == MODULE_EXECUTE for r in moduled.values())
            assert all(m["state"] == "Execute" for m in await gateway.machines())
    run(main(), SimClock())


# Commands that meet (the review of 17 Dec): an abort always wins; a machine is not stopped, cleared or
# brought up behind it; an agent started meanwhile follows the line.

async def one_module(seconds: float = 2.0, state=None):
    from aaspire_mas.baby import Skill, SkillResource
    from aaspire_mas.protocols.modules import EXECUTE as MODULE_EXECUTE, SimulatedModule
    module = SimulatedModule(state=MODULE_EXECUTE if state is None else state, seconds=seconds)
    agent = SkillResource("filler", [Skill("Fill", 4.0)], module=module)
    await agent.start()
    return module, agent


async def until(clock, test, seconds: int = 120):
    for _ in range(seconds):
        if test():
            return True
        await clock.sleep(1)
    return test()


def test_an_abort_during_a_reset_or_a_stop_wins():
    from aaspire_mas.protocols.modules import ABORTED as MODULE_ABORTED

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            clock = runtime.clock
            module, agent = await one_module()
            gateway = Gateway(runtime.transport, state=IDLE)
            # During a reset (its recover under way): Aborted, the module not brought up behind it.
            assert (await gateway.command("stop", "t", "x"))["accepted"]
            assert await until(clock, lambda: gateway.state == STOPPED)
            reset = asyncio.ensure_future(gateway.command("reset", "t", "cleared"))
            await clock.sleep(1)
            assert gateway.state == "Resetting"
            assert (await gateway.command("abort", "t", "a person in the cell"))["accepted"]
            answer = await reset
            assert not answer["accepted"] and "aborted" in answer["refused"]
            await clock.sleep(10)
            assert gateway.state == ABORTED and module.state == MODULE_ABORTED and not agent.module_ok
            # During the stop (the module's Stopping under way): Aborted, never Stopped after it.
            assert (await gateway.command("reset", "t", "clear"))["accepted"] and gateway.state == IDLE
            assert (await gateway.command("stop", "t", "x"))["accepted"]
            since = len(gateway.commands)
            await clock.sleep(2.5)
            assert (await gateway.command("abort", "t", "a person in the cell"))["accepted"]
            await clock.sleep(20)
            assert gateway.state == ABORTED and module.state == MODULE_ABORTED
            assert "stopped" not in [c["command"] for c in gateway.commands[since:]]
            # Abort is taken in Aborted too (a machine aborted once more).
            assert gateway.view()["commands"]["abort"] and (await gateway.command("abort", "t", "again"))["accepted"]
    run(main(), SimClock())


def test_a_command_waits_for_the_one_under_way_and_a_fault_is_not_cleared_by_the_stop():
    from aaspire_mas.protocols.modules import ABORTED as MODULE_ABORTED

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            clock = runtime.clock
            module, agent = await one_module()
            gateway = Gateway(runtime.transport, state=IDLE)
            assert (await gateway.command("stop", "t", "x"))["accepted"]
            assert await until(clock, lambda: gateway.state == STOPPED)
            mode = asyncio.ensure_future(gateway.command("mode", "t", "BCO", mode="Manual"))
            await clock.sleep(0.5)
            reset = await gateway.command("reset", "t", "too early")      # waits for the mode, then refused
            assert (await mode)["accepted"] and not reset["accepted"] and "only in Production" in reset["refused"]
            assert gateway.state == STOPPED and agent.unit_mode == "Manual"
            assert (await gateway.command("mode", "t", "done", mode="Production"))["accepted"]
            assert (await gateway.command("reset", "t", "done"))["accepted"] and gateway.state == IDLE
            # A module that faulted before the line stops: the stop does not clear it, the line aborts.
            module.fault(MODULE_ABORTED, "a vial broke")
            await clock.sleep(1)
            assert (await gateway.command("stop", "t", "end of the shift"))["accepted"]
            assert await until(clock, lambda: gateway.state != STOPPING)
            assert gateway.state == ABORTED and module.state == MODULE_ABORTED
            assert "filler" in gateway.commands[-1]["why"] and "a fault" in gateway.commands[-1]["why"]
    run(main(), SimClock())


def test_a_module_taken_out_is_left_to_its_operator_by_the_stop():
    from aaspire_mas.governance import order
    from aaspire_mas.protocols.modules import EXECUTE as MODULE_EXECUTE

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            clock = runtime.clock
            module, agent = await one_module()
            assert (await order(runtime.transport, "filler", "take out", "t", "the operator's", 3.0))["accepted"]
            gateway = Gateway(runtime.transport, state=IDLE)
            assert (await gateway.command("stop", "t", "x"))["accepted"]
            assert await until(clock, lambda: gateway.state != STOPPING)
            assert gateway.state == STOPPED and module.state == MODULE_EXECUTE
            assert [m["taken_out"] for m in await gateway.machines()] == [True]
    run(main(), SimClock())


def test_an_agent_and_the_gateway_started_again_follow_the_line_as_it_was_left():
    from aaspire_mas.protocols.modules import STOPPED as MODULE_STOPPED

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            clock = runtime.clock
            gateway = Gateway(runtime.transport, state=IDLE)
            assert (await gateway.command("stop", "t", "x"))["accepted"]
            assert await until(clock, lambda: gateway.state == STOPPED)
            assert (await gateway.command("mode", "t", "refilling", mode="Maintenance"))["accepted"]
            module, agent = await one_module(seconds=0.2)               # started now: Maintenance
            assert agent.unit_mode == "Maintenance" and module.mode == 2 and module.state == MODULE_STOPPED
            again = Gateway(runtime.transport)                              # Execute by default ...
            await again.resume()                                            # ... but the line was left Stopped
            assert (again.state, again.mode) == (STOPPED, "Maintenance")
    run(main(), SimClock())


def test_a_stock_is_refilled_through_the_gateway_in_any_state_of_the_line():
    from aaspire_mas.protocols.stock import Stock

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            module, agent = await one_module()
            agent.stocks = {"Stoppers": Stock("Stoppers", capacity=7, low=2, level=1, calling=True)}
            await agent.publish_state()
            gateway = Gateway(runtime.transport, state=STOPPED)
            before = (await gateway.machines())[0]["stock"]["Stoppers"]
            refilled = await gateway.stock("filler", "refill", "operator", "a fresh bag of stoppers", {"count": 7})
            after = (await gateway.machines())[0]["stock"]["Stoppers"]
            refused = [await gateway.stock("filler", "refill", "operator", "", {}),
                       await gateway.stock("filler", "explode", "operator", "why not", {}),
                       await gateway.stock("filler", "refill", "operator", "too many", {"count": 8}),
                       await gateway.stock("nobody", "refill", "operator", "nobody there", {})]
            return before, refilled, after, refused, gateway.commands
    before, refilled, after, refused, commands = run(main(), SimClock())
    assert (before["level"], before["calling"]) == (1, True)
    assert refilled["accepted"] and refilled["command"] == "refill filler" and refilled["orders"][0]["accepted"]
    assert (after["level"], after["calling"], after["left"]) == (7, False, 7)
    assert [r["accepted"] for r in refused] == [False, False, False, False]
    assert "who gives it" in refused[0]["refused"] and "refill, stock" in refused[1]["refused"]
    assert "holds 0 to 7, not 8" in refused[2]["refused"] and "did not answer" in refused[3]["refused"]
    assert [c["command"] for c in commands] == ["refill filler", "refill filler", "explode filler", "refill filler",
                                                "refill nobody"]                  # each journaled, by whom and why


def test_a_shuttle_is_taken_back_in_service_through_the_gateway_once_cleared():
    """A shuttle out of service on the Stoppering's dock (it blocks the dock): a person clears it and says so
    through the gateway; the transport agent takes it back and the dock is free again."""
    from aaspire_mas.baby.planned_line import start_planned

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await start_planned("lab", 3)
            transport, port = planned.transport, planned.port
            gateway = Gateway(runtime.transport, state=EXECUTE)
            refused = [await gateway.shuttle(2, "operator", ""), await gateway.shuttle(2, "operator", "it is fine")]
            port.out.add(2)
            transport.out.add(2)
            await transport.publish_state()
            shown = next(m for m in await gateway.machines() if m["agent"] == "transport")
            back = await gateway.shuttle(2, "operator", "cleared the isolator, the vial taken off")
            return refused, back, sorted(transport.out), gateway.commands, shown
    refused, back, out, commands, shown = run(main(), SimClock())
    assert shown["out"] == [2] and shown["shuttles"] == 3 and shown["resting"] == []
    assert [r["accepted"] for r in refused] == [False, False]
    assert "who gives it" in refused[0]["refused"] and "not out of service" in refused[1]["refused"]
    assert back["accepted"] and back["orders"][0]["agent"] == "transport" and out == []
    assert [c["command"] for c in commands] == ["back in service shuttle 2"] * 3


def test_a_shuttle_is_ordered_to_service_through_the_gateway(monkeypatch):
    from aaspire_mas.baby.planned_line import start_planned
    from test_transport_agent import serviced
    serviced(monkeypatch)

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await start_planned("lab", 3)
            gateway = Gateway(runtime.transport, state=EXECUTE)
            sent = await gateway.shuttle(2, "operator", "its magnets are to be cleaned", to_service=True)
            on_its_way = next(m for m in await gateway.machines() if m["agent"] == "transport")
            while not planned.transport.served:
                await runtime.clock.sleep(0.5)
            return sent, on_its_way, next(m for m in await gateway.machines() if m["agent"] == "transport")
    sent, on_its_way, there = run(main(), SimClock())
    assert sent["accepted"] and sent["command"] == "to service shuttle 2"
    assert on_its_way["service"] is True and on_its_way["to_service"] == [2] and on_its_way["out"] == []
    assert there["to_service"] == [] and there["at_service"] == [2] and there["out"] == [2]


def test_a_person_lets_one_module_back_into_the_line_and_takes_it_out():
    from aaspire_mas.protocols.modules import ABORTED as MODULE_ABORTED

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            module, agent = await one_module()
            gateway = Gateway(runtime.transport, state=EXECUTE)
            state = lambda: gateway.machines()                                            # noqa: E731
            out = await gateway.module("filler", "take out", "Kim", "its needle is changed")
            taken = (await state())[0]
            early = await gateway.module("filler", "recover", "Kim", "ready")
            back = await gateway.module("filler", "put back", "Kim", "needle changed")
            module.fault(MODULE_ABORTED, "a jam")
            await until(runtime.clock, lambda: not agent.available or agent.module.state == MODULE_ABORTED, 5)
            recovered = await gateway.module("filler", "recover", "Kim", "the jam removed")
            after = (await state())[0]
            refused = [await gateway.module("filler", "recover", "Kim", ""), await gateway.module("filler", "abort", "Kim", "to try")]
            gateway.orchestrator = "bt"
            refused.append(await gateway.module("filler", "recover", "Kim", "to try"))
            return out, taken, early, back, recovered, after, refused, gateway.commands
    out, taken, early, back, recovered, after, refused, commands = run(main(), SimClock())
    assert out["accepted"] and taken["taken_out"] and not early["accepted"] and "taken out" in early["refused"]
    assert back["accepted"] and recovered["accepted"] and (after["state"], after["taken_out"]) == ("Execute", False)
    assert [r["accepted"] for r in refused] == [False] * 3 and "Orders" in refused[2]["refused"]
    assert {c["by"] for c in commands} == {"Kim"} and commands[-1]["command"] in ("take out filler", "recover filler")
