"""The line's own agents when something goes wrong (28 Dec): a unit starting while the line is put on hold, a unit or a
batch taken away by an order, an AAS that cannot be read, a network that is away for a moment."""
import asyncio
import copy
import json

import pytest

pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                    exc_type=ImportError)

from aaspire_mas import Agent, Runtime, SimClock, baby, run                    # noqa: E402
from aaspire_mas.baby import order                                             # noqa: E402
from aaspire_mas.baby.planned_line import start_planned                        # noqa: E402
from aaspire_mas.agent import NotReady                                         # noqa: E402
from aaspire_mas.baby.product import RecipeProduct, Step                       # noqa: E402
from aaspire_mas.baby.resource import Skill                                    # noqa: E402
from aaspire_mas.gateway import ABORTED, IDLE, STOPPED, STOPPING, Gateway      # noqa: E402
from aaspire_mas.governance import order as give_order                         # noqa: E402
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


def slow_start(monkeypatch, seconds=1.0):
    """A unit's agent takes a while to start (it looks for its transport agent, say)."""
    from aaspire_mas.baby.product import RecipeProduct
    setup = RecipeProduct.setup

    async def slowly(self):
        await setup(self)
        await self.clock.sleep(seconds)
    monkeypatch.setattr(RecipeProduct, "setup", slowly)


# A unit that starts at the same moment -----------------------------------------------------------------

@pytest.mark.parametrize("command", ["hold", "abort"])
def test_a_unit_starting_while_the_line_is_held_or_aborted_is_paused_too(monkeypatch, command):
    slow_start(monkeypatch)

    async def main(runtime):
        line = await baby.start(resources={"filler": [Skill("Fill", 5.0)]})
        gateway = Gateway(runtime.transport)
        ordering = asyncio.get_running_loop().create_task(order(line, 1, steps=FILL))
        await runtime.clock.sleep(0.5)
        assert (await gateway.command(command, "test", "a look at the line"))["accepted"]
        batch = await ordering
        await runtime.clock.sleep(30.0)
        return batch.units[0].paused, len(line.resources["filler"].runs)
    assert in_time(main) == (True, 0)


def test_the_line_is_not_stopped_while_a_unit_is_still_starting(monkeypatch):
    slow_start(monkeypatch)

    async def main(runtime):
        line = await baby.start(resources={"filler": [Skill("Fill", 5.0)]})
        gateway = Gateway(runtime.transport)
        ordering = asyncio.get_running_loop().create_task(order(line, 1, steps=FILL))
        await runtime.clock.sleep(0.5)
        await gateway.command("stop", "test", "the end of the day")
        batch = await ordering
        await until(runtime.clock, lambda: gateway.state == STOPPED)
        await until(runtime.clock, lambda: batch.units)
        return batch.units[0].complete
    assert in_time(main) is True


def test_an_order_placed_while_the_line_starts_does_not_stay_paused(monkeypatch):
    async def main(runtime):
        line = await baby.start(resources={"filler": [Skill("Fill", 5.0)]})
        gateway = Gateway(runtime.transport, state=IDLE)
        await gateway.publish()
        batch, interfaces = [], gateway.interfaces

        async def then_an_order():
            found = await interfaces()
            if not batch:                                       # placed just after the gateway saw who is there
                batch.append(await order(line, 1, steps=FILL))
            return found
        gateway.interfaces = then_an_order
        assert (await gateway.command("start", "test", "the demo"))["accepted"]
        await asyncio.wait_for(batch[0].done.wait(), 600)
        return batch[0].units[0].complete
    assert in_time(main) is True


def test_a_unit_let_in_after_a_hold_still_counts_against_the_wip_limit():
    async def main(runtime):
        limit = [2]
        line = await baby.start(resources={"filler": [Skill("Fill", 5.0)]})
        batch = await order(line, 6, wip=1, steps=FILL)
        batch._wip = lambda: limit[0]
        await until(runtime.clock, lambda: len(batch.units) == 2)
        await batch.control("pause", {})
        await until(runtime.clock, lambda: all(u.finished.is_set() for u in batch.units))
        await runtime.clock.sleep(3.0)
        limit[0] = 0                                            # no shuttle can carry any more
        await batch.control("resume", {})
        await runtime.clock.sleep(60.0)
        return len(batch.units)
    assert in_time(main) == 2


# Taken away by an order --------------------------------------------------------------------------------

def test_a_unit_stopped_by_a_person_leaves_its_shuttle_to_clear_and_the_batch_ends():
    async def main(runtime):
        planned = await start_planned("lab", 1)
        batch = await order(planned.line, 1, wip=1, steps=planned.steps, settings=planned.settings)
        await until(runtime.clock, lambda: batch.units and batch.units[0].docked_at == "filler")
        unit = batch.units[0]
        assert (await give_order(runtime.transport, unit.address, "stop", "test", "taken off"))["accepted"]
        await asyncio.wait_for(batch.done.wait(), 60)
        await runtime.clock.sleep(5.0)
        return dict(planned.transport.to_clear) == {1: unit.unit}, dict(planned.transport.units), unit.address in runtime.agents
    assert in_time(main) == (True, {}, False)


def test_a_unit_whose_agent_keeps_crashing_leaves_its_shuttle_to_clear():
    async def main(runtime):
        planned = await start_planned("lab", 1)
        batch = await order(planned.line, 1, wip=1, steps=planned.steps, settings=planned.settings)
        await until(runtime.clock, lambda: batch.units and batch.units[0].docked_at == "filler")
        child = planned.line.supervisor.children[batch.units[0].address]
        child.intensity = 0                                      # given up at its next crash
        child.agent._crash("again")
        await asyncio.wait_for(batch.done.wait(), 60)
        await runtime.clock.sleep(5.0)
        return list(planned.transport.to_clear), dict(planned.transport.units)
    assert in_time(main) == ([1], {})


# The gateway -------------------------------------------------------------------------------------------

class Unit(Agent):
    kind = "product"

    def __init__(self, address):
        super().__init__(address)
        self.orders = []

    controls = Agent.controls + ("quarantine",)

    async def control(self, action, arguments):
        self.orders.append(action)
        await self.clock.sleep(1.0)
        return None if action == "quarantine" else await super().control(action, arguments)


def test_an_abort_between_the_orders_of_a_reset_keeps_the_later_ones_back():
    async def main(runtime):
        unit = Unit("vial-1")
        await unit.start()
        gateway = Gateway(runtime.transport, state=ABORTED)
        resetting = asyncio.get_running_loop().create_task(gateway.command("reset", "test", "cleared"))
        await runtime.clock.sleep(0.5)                          # its units being quarantined; next they are resumed
        await gateway.command("abort", "test", "a hand in the cell")
        answer = await resetting
        await runtime.clock.sleep(3.0)
        return answer["accepted"], gateway.state, unit.orders, unit.paused
    assert in_time(main) == (False, ABORTED, ["quarantine", "pause"], True)


@pytest.mark.parametrize("command, state", [("reset", STOPPED), ("stop", "Execute")])
def test_a_command_the_network_did_not_carry_can_be_given_again(command, state):
    async def main(runtime):
        gateway = Gateway(runtime.transport, state=state)
        interfaces, failed = gateway.interfaces, []

        async def once():
            if not failed:
                failed.append(1)
                raise ConnectionError("no session")
            return await interfaces()
        gateway.interfaces = once
        first = await gateway.command(command, "test", "the first time")
        between = gateway.state
        second = await gateway.command(command, "test", "the second time")
        await runtime.clock.sleep(5.0)
        return first["accepted"], between, second["accepted"], gateway.state
    assert in_time(main) == (False, state, True, IDLE if command == "reset" else STOPPED)


def test_a_line_that_stops_reaches_stopped_though_a_read_failed_on_the_way():
    async def main(runtime):
        gateway = Gateway(runtime.transport)
        machines, failed = gateway.machines, []

        async def once():
            if not failed:
                failed.append(1)
                raise ConnectionError("no session")
            return await machines()
        gateway.machines = once
        await gateway.command("stop", "test", "the end of the day")
        await runtime.clock.sleep(30.0)
        return bool(failed), gateway.state
    assert in_time(main) == (True, STOPPED)


def test_what_is_not_the_line_s_own_is_passed_over_and_an_odd_argument_is_refused():
    async def main(runtime):
        for key in ("agent/odd/interface", "resource/odd/state", "line/state"):
            await runtime.transport.publish(key, b"[1, 2]", keep=True, history=1)
        await runtime.transport.declare_alive("odd")
        gateway = Gateway(runtime.transport)
        await gateway.resume()
        found = await gateway.interfaces(), await gateway.machines()
        answer = await gateway.stock("stoppering", "refill", "test", "odd", {"action": "stop", "seconds": 1})
        return found, answer["accepted"]
    assert in_time(main) == (({}, []), False)


# The journal -------------------------------------------------------------------------------------------

def test_the_journal_goes_on_after_the_network_and_the_store_were_away():
    from aaspire_mas.journal import JournalTracer, MemoryJournal, Recorder

    async def main():
        journal = MemoryJournal()
        tracer = JournalTracer()
        async with Runtime(tracer=tracer) as runtime:
            await Recorder(journal).start()
            agent = Agent("worker")
            await agent.start()
            await runtime.clock.sleep(1.0)
            publish, failed = runtime.transport.publish, []

            async def once(key, *args, **kwargs):
                if key.startswith("trace/worker") and not failed:
                    failed.append(key)
                    raise ConnectionError("no session")
                return await publish(key, *args, **kwargs)
            runtime.transport.publish = once
            for n in range(5):
                agent.trace("plan", n=n)
            await runtime.clock.sleep(30.0)
            return failed, tracer.pending, [e["n"] for e in await journal.entries(agent="worker", kind="plan")]
    failed, pending, kept = run(main(), SimClock())
    assert failed and kept == [0, 1, 2, 3, 4] and pending < 5


def test_a_gap_is_passed_though_the_store_was_away_when_it_was_first_tried():
    from aaspire_mas.journal import MemoryJournal, Recorder

    async def main(runtime):
        journal = MemoryJournal()
        recorder = Recorder(journal)
        await recorder.start()
        skip, tried = journal.skip_gaps, []

        async def once(*args):
            tried.append(1)
            if len(tried) == 1:
                raise ConnectionError("the store is away")
            return await skip(*args)
        journal.skip_gaps = once
        await runtime.clock.sleep(600.0)
        return len(tried)
    assert in_time(main) > 1


# The live view -----------------------------------------------------------------------------------------

def test_the_table_s_live_view_goes_on_after_a_reading_failed_and_follows_the_agent_restarted():
    from aaspire_mas.line.table import stream_table

    class Client:
        def __init__(self):
            self.sent = []

        def publish(self, topic, payload, **options):
            self.sent.append((topic, json.loads(payload)))

    async def main(runtime):
        planned = await start_planned("lab", 1)
        client, now = Client(), {"agent": planned.transport}
        streaming = asyncio.get_running_loop().create_task(
            stream_table(lambda: now["agent"], "mqtt://x", "table", client=client, heartbeat=0.0))
        await runtime.clock.sleep(1.0)
        read, failed = planned.port.driver.read, []

        def once():
            failed.append(1)
            planned.port.driver.read = read
            raise ConnectionError("the controller does not answer")
        planned.port.driver.read = once
        await runtime.clock.sleep(5.0)
        before = len(client.sent)
        child = planned.line.supervisor.children["transport"]
        child.agent._crash("a test")
        await runtime.clock.sleep(1.0)
        now["agent"] = child.agent
        child.agent.table_state = "Stopped"
        await runtime.clock.sleep(5.0)
        alive = not streaming.done()
        streaming.cancel()
        return bool(failed), alive, len(client.sent) > before, "Stopped" in json.dumps(client.sent[-1])
    assert in_time(main) == (True, True, True, True)


# A unit whose agent is not there while the line stops -----------------------------------------------------------

def not_ready(monkeypatch, says):
    prepare = RecipeProduct.prepare

    async def maybe(self):
        if says(self):
            raise NotReady("its AAS is away")
        await prepare(self)
    monkeypatch.setattr(RecipeProduct, "prepare", maybe)


def test_a_unit_that_never_started_does_not_start_in_a_stopped_line(monkeypatch):
    away = [True]
    not_ready(monkeypatch, lambda unit: away[0])

    async def main(runtime):
        line = await baby.start(resources={"filler": [Skill("Fill", 5.0)]})
        gateway = Gateway(runtime.transport)
        batch = await order(line, 1, steps=FILL)
        await runtime.clock.sleep(0.5)
        assert (await gateway.command("stop", "test", "the end of the day"))["accepted"]
        away[0] = False
        await until(runtime.clock, lambda: gateway.state == STOPPED)
        await runtime.clock.sleep(60.0)
        while_stopped = len(batch.units)
        assert (await gateway.command("reset", "test", "the next morning"))["accepted"] and gateway.state == IDLE
        await gateway.command("start", "test", "the next morning")
        await asyncio.wait_for(batch.done.wait(), 300)
        return while_stopped, batch.units[0].complete
    assert in_time(main) == (0, True)


def test_the_line_waits_with_its_stop_for_a_unit_whose_agent_is_being_started_again(monkeypatch):
    away = [False]
    not_ready(monkeypatch, lambda unit: away[0])

    async def main(runtime):
        line = await baby.start(resources={"filler": [Skill("Fill", 5.0)]})
        gateway = Gateway(runtime.transport)
        batch = await order(line, 1, steps=FILL + [Step("again", "Fill", 5.0, ("fill",))])
        await until(runtime.clock, lambda: line.resources["filler"].doing)
        away[0] = True
        batch.units[0]._crash("a test")
        await runtime.clock.sleep(1.0)
        await gateway.command("stop", "test", "the end of the day")
        await runtime.clock.sleep(20.0)
        meanwhile = gateway.state
        away[0] = False
        await until(runtime.clock, lambda: gateway.state == STOPPED)
        return meanwhile, batch.units[0].finished.is_set()
    assert in_time(main) == (STOPPING, True)
