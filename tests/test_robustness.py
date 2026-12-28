"""One thing that goes wrong stays one thing (28 Dec): a watch that fails once goes on, a message that cannot be read
is passed over, a module that is not there is not waited for, and an agent whose restart fails is tried again."""
import asyncio
import json

from aaspire_mas import Agent, Cyclic, OneShot, Periodic, Runtime, SimClock, run
from aaspire_mas.agent import OnMessage
from aaspire_mas.message import I40Message, new_id
from aaspire_mas.protocols import bidding as b
from aaspire_mas.protocols.cnp import Calls, Initiator
from aaspire_mas.protocols.events import DOWN, Events
from aaspire_mas.protocols.quotes import QUOTE, Quote, quotes_of
from aaspire_mas.supervisor import Child, Supervisor
from aaspire_mas.trace import MemoryTracer


def in_time(main):
    async def inside():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            return await main(runtime)
    return run(inside(), SimClock())


# Behaviours that are not critical ----------------------------------------------------------------------

def test_a_watch_that_fails_once_goes_on_watching():
    async def main(runtime):
        seen, turns = [], []
        agent = Agent("watcher")

        class Watch(Cyclic):
            critical = False

            async def run(self):
                message = await self.receive()
                seen.append(message.type)
                if len(seen) == 1:
                    raise OSError("the store was away")

        class Look(Periodic):
            critical = False

            async def run(self):
                turns.append(agent.clock.monotonic())
                if len(turns) == 1:
                    raise OSError("the store was away")
        agent.add_behaviour(Watch())
        agent.add_behaviour(Look(1.0, filter=lambda m: False))
        await agent.start()
        other = Agent("other")
        await other.start()
        for type_ in ("one", "two", "three"):
            await other.send(I40Message(type_, "other", "watcher", new_id(), []))
        await asyncio.sleep(5)
        return seen, turns, agent.lifecycle, runtime.tracer.where(agent="watcher", kind="error")
    seen, turns, lifecycle, errors = in_time(main)
    assert seen == ["one", "two", "three"] and len(turns) >= 4 and lifecycle == "ready"
    assert len(errors) == 2                                   # each traced, once


def test_a_watch_that_always_fails_does_not_take_the_processor():
    async def main(runtime):
        turns = []
        agent = Agent("watcher")

        class Watch(Cyclic):
            critical = False

            async def run(self):
                turns.append(1)
                raise OSError("away for good")
        agent.add_behaviour(Watch())
        await agent.start()
        await asyncio.sleep(10)
        return len(turns)
    assert 2 <= in_time(main) <= 20


# Messages nobody can read ------------------------------------------------------------------------------

def frame(**changes):
    found = {"type": "x", "sender": {"identification": {"id": "other"}}, "messageId": new_id(),
             "semanticProtocol": "p", "conversationId": "c"}
    return json.dumps({"frame": {**found, **changes}, "interactionElements": []}).encode()


def test_an_agent_reads_on_after_a_message_that_is_none():
    async def main(runtime):
        got = []
        agent = Agent("reader")

        class Take(OnMessage):
            matches = staticmethod(lambda m: m.type == "good" or m.elements[0] is None)

            async def handle(self, message):
                got.append(message.type)
        agent.add_behaviour(Take())
        await agent.start()
        send = runtime.transport.send
        for bad in (frame(receiver="reader"), frame(sender="other"), b"[]", b'"text"', b"5", b"\xff\xfe", b"",
                    frame(type="its filter fails")):
            await send("reader", bad, attachment={"from": "other"})
        await send("reader", frame(type="good"), attachment={"from": "other"})
        await asyncio.sleep(1)
        return got
    assert in_time(main) == ["good"]


def test_an_answer_that_cannot_be_read_is_passed_over():
    async def main(runtime):
        good, bad = Agent("good"), Agent("bad")
        await good.start()
        await bad.start()

        async def well(message):
            return message.answer(QUOTE, [Quote("Ready", "Good", skill="Fill").element()])

        async def ill(request):
            return [("cap/Fill/bad", frame(receiver="a name, not a member"), {"from": "bad"})]
        await good.answer_requests("cap/Fill/good", well)
        await bad.serve("cap/Fill/bad", ill)
        asker = Agent("asker")
        await asker.start()
        found = []
        async for answer in asker.ask("cap/Fill/*", I40Message("queryRef", "asker", "", new_id(), []), 5.0):
            found.append(answer.sender)
        return found
    assert in_time(main) == ["good"]


def test_a_quote_that_cannot_be_read_is_no_quote():
    def answer(sender, *elements):
        return I40Message(QUOTE, sender, "unit", "c", list(elements))
    broken = Quote("Ready", "Broken", skill="Fill", busy=[(1.0, 2.0)], dock=(1.0, 2.0, 0.0)).element()
    for element in broken["value"]:
        if element["idShort"] == "Busy":
            del element["value"][0]["max"]
    nameless = {"idShort": "Quote", "value": [{"value": "Ready"}]}
    found = quotes_of([answer("a", broken), answer("b", nameless), answer("c", {"idShort": "Quote", "value": "text"}),
                       answer("d", Quote("Ready", "Good", skill="Fill").element())])
    assert [q.resource for q in found] == ["Good"]


# The contract net ----------------------------------------------------------------------------------------

def test_an_award_to_a_module_that_has_gone_says_it_was_not_delivered():
    async def main(runtime):
        class Module(Agent):
            async def setup(self):
                self.add_behaviour(Calls())

            async def propose(self, call):
                return call.answer(b.PROPOSAL, [{"idShort": "Offer"}], b.PROVIDER)
        module, unit = Module("module"), Agent("unit")
        await module.start()
        await unit.start()
        there = await Initiator(unit).call([], to=["module"])
        gone = await Initiator(unit).call([], to=["module"])
        first = await there.accept(there.proposals[0])
        await module.stop()
        return first, await gone.accept(gone.proposals[0])
    assert in_time(main) == (True, False)


# The supervisor ------------------------------------------------------------------------------------------

def crashing(address, times):
    class Crashing(Agent):
        async def setup(self):
            if times["left"] > 0:
                times["left"] -= 1

                class Work(OneShot):
                    async def run(self):
                        raise RuntimeError("crash")
                self.add_behaviour(Work())
    return Crashing(address)


def test_an_agent_that_cannot_be_made_again_at_once_is_tried_again():
    async def main(runtime):
        supervisor = Supervisor()
        await supervisor.start()
        times, made = {"left": 1}, []

        def make(previous):
            made.append(previous)
            if len(made) in (2, 3):
                raise OSError("its AAS cannot be read now")
            return crashing("module", times)
        await supervisor.supervise(Child("module", make))
        await asyncio.sleep(60)
        child = supervisor.children["module"]
        return child.agent.lifecycle, len(made), made[1] is made[3]
    assert in_time(main) == ("ready", 4, True)


def test_an_agent_whose_stop_fails_is_restarted_all_the_same():
    async def main(runtime):
        supervisor = Supervisor()
        await supervisor.start()
        times = {"left": 1}

        def make(previous):
            agent = crashing("module", times)
            if previous is None:
                async def close():
                    raise OSError("the connection was gone already")
                agent._handles.append(type("Handle", (), {"close": staticmethod(close)})())
            return agent
        await supervisor.supervise(Child("module", make))
        await asyncio.sleep(60)
        return supervisor.children["module"].agent.lifecycle
    assert in_time(main) == "ready"


def test_the_lines_watch_goes_on_after_an_interface_it_cannot_read():
    async def main(runtime):
        supervisor = Supervisor(watch_line=True)
        await supervisor.start()
        watcher = Agent("watcher")
        await watcher.start()
        downs = await Events(watcher).subscribe(DOWN)
        for name in ("one", "two"):
            await runtime.transport.publish(f"agent/{name}/interface", b"not json" if name == "one" else b"{}",
                                            keep=True, history=1)
            token = await runtime.transport.declare_alive(name)
            await asyncio.sleep(0.1)
            await token.close()
            await asyncio.sleep(2)
        found = []
        while (event := await downs.get(1)) is not None:
            found.append(event.data["agent"])
        return found
    assert in_time(main) == ["one", "two"]


def test_an_agent_whose_inbox_could_not_be_had_can_be_started_again():
    async def main(runtime):
        inbox, tries = runtime.transport.inbox, []

        async def once(name):
            tries.append(name)
            if len(tries) == 1:
                raise OSError("no session")
            return await inbox(name)
        runtime.transport.inbox = once
        try:
            await Agent("again").start()
        except OSError:
            pass
        second = Agent("again")
        await second.start()
        return second.lifecycle
    assert in_time(main) == "ready"
