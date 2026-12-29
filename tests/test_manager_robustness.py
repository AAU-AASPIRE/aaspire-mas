"""The manager and the modules' agents when something goes wrong (28 Dec): one AAS that cannot be read, a table that is
not there at first, a broker that is down, a batch that ends before its units, a step that takes longer than expected."""
import asyncio
import copy
import http.client

import pytest

pytest.importorskip("aas_model")
pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                    exc_type=ImportError)

from aaspire_mas import Runtime, SimClock, run                                # noqa: E402
from aaspire_mas.governance import order as give_order                         # noqa: E402
from aaspire_mas.line.execute import SimulatedExecutor                        # noqa: E402
from aaspire_mas.line.manager import Manager                                  # noqa: E402
from aaspire_mas.line.resource import ResourceAgent                           # noqa: E402
from aaspire_mas.message import I40Message                                     # noqa: E402
from aaspire_mas.protocols import bidding as b                                 # noqa: E402
from aaspire_mas.protocols.planning import timing_element                      # noqa: E402
from aaspire_mas.supervisor import Supervisor                                 # noqa: E402
from aaspire_mas.trace import MemoryTracer                                    # noqa: E402
from test_merged_line import AT, GOOD, PROCESS, STEPS, VIAL, Writable, example_line, line, order_aas, timed   # noqa: E402, F401

RELEASED_ID = order_aas("x", 1)["assetAdministrationShells"][0]["id"]


class Failing(Writable):
    """An AAS server that cannot give some environments, or take some values, for a while."""

    def __init__(self, envs):
        super().__init__(envs)
        self.broken: dict[str, Exception] = {}
        self.refuses: list[Exception] = []

    def environment(self, shell):
        identity = shell["id"] if isinstance(shell, dict) else shell
        if identity in self.broken:
            raise self.broken[identity]
        return super().environment(shell)

    def set_value(self, submodel_id, path, value):
        if self.refuses:
            raise self.refuses.pop(0)
        super().set_value(submodel_id, path, value)


def identity(env):
    return env["assetAdministrationShells"][0]["id"]


def managed(modules, act, extra=(), before=None, **options):
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            supervisor = Supervisor()
            await supervisor.start()
            manager = Manager("http://aas.invalid", executor="simulated", reconfigure=False, supervisor=supervisor, every=1.0,
                              **{"table": "lab", "at": {name.lower(): dock for name, dock in AT.items()}, **options})
            manager.server = server = Failing([*modules.values(), *example_line.shuttles().values(), example_line.table(),
                                               VIAL, PROCESS, *extra])
            manager.executor_for = lambda env: SimulatedExecutor(1.0, results=GOOD)
            if before is not None:
                before(manager, server)
            await manager.start()
            try:
                return await act(manager, server, runtime)
            finally:
                await manager.stop()
    return run(main(), SimClock())


@pytest.mark.parametrize("error", [OSError("reset by the server"), KeyError("idShort")])
def test_one_aas_that_cannot_be_read_keeps_the_others_neither_from_starting_nor_from_their_places(line, error):
    modules, _ = line
    filling, capping = identity(modules["FillingModule"]), identity(modules["CappingModule"])

    async def act(manager, server, runtime):
        started = sorted(manager.resources())
        server.broken = {capping: error}                          # and a module that runs, whose AAS cannot be read now
        await runtime.clock.sleep(5.0)
        kept = "cappingmodule" in manager.resources() and "cappingmodule" in manager.transport.docks
        return started, kept, sorted(manager.resources()), sorted(manager.transport.docks)
    names = sorted(name.lower() for name in modules)
    without = [n for n in names if n != "fillingmodule"]
    started, kept, after, docks_after = managed(modules, act, before=lambda m, s: s.broken.update({filling: error}))
    assert started == without
    assert kept and after == docks_after == names                 # the first one read again, started and placed


def test_a_table_that_is_not_there_at_first_is_used_once_it_is(line, monkeypatch):
    from aaspire_mas.baby.transport_agent import TransportAgent
    from aaspire_mas.agent import NotReady
    modules, _ = line
    prepare, tries = TransportAgent.prepare, []

    async def later(self):
        tries.append(1)
        if len(tries) < 3:
            raise NotReady("the PMC does not answer")
        await prepare(self)
    monkeypatch.setattr(TransportAgent, "prepare", later)

    async def act(manager, server, runtime):
        await runtime.clock.sleep(30.0)
        await manager.place("Vial2mL", 1)
        await asyncio.wait_for(manager.batches[0].done.wait(), 600)
        return manager.transport is not None, manager.batches[0].units[0].complete
    assert managed(modules, act) == (True, True)


def test_a_broker_that_is_down_does_not_keep_the_line_from_starting(line):
    modules, _ = line

    async def act(manager, server, runtime):
        return len(manager.agents)
    assert managed(modules, act, mqtt="127.0.0.1:1") == len(modules)


@pytest.mark.parametrize("how", ["stopped", "crashed"])
def test_an_order_whose_batch_ends_before_its_units_is_failed(line, how):
    modules, _ = line
    released = order_aas(identity(VIAL), 3)

    async def act(manager, server, runtime):
        while not (manager.batches and manager.batches[0].units):
            await runtime.clock.sleep(0.5)
        batch = manager.batches[0]
        if how == "stopped":
            assert (await give_order(runtime.transport, batch.address, "stop", "test", "no more of these"))["accepted"]
        else:
            batch._crash("a test")
        for _ in range(900):
            if ("Status", "Failed") in server.written:
                break
            await runtime.clock.sleep(1.0)
        status = [v for path, v in server.written if path == "Status"]
        return status, all(u.finished.is_set() for u in batch.units), [n for n in runtime.agents if n.startswith("vial2ml")]
    status, finished, left = managed(modules, act, extra=[released], shuttles=1)
    assert status == ["InProduction", "Failed"] and finished and left == []


def test_an_order_under_way_when_the_agents_are_stopped_is_not_said_to_have_failed(line):
    modules, _ = line
    released, seen = order_aas(identity(VIAL), 3), []

    async def act(manager, server, runtime):
        while not (manager.batches and manager.batches[0].units):
            await runtime.clock.sleep(0.5)
        seen.append(server)
        await manager.stop()
        await runtime.clock.sleep(30.0)
        return [v for path, v in server.written if path == "Status"]
    assert managed(modules, act, extra=[released]) == ["InProduction"]


def test_an_order_s_end_is_written_though_the_server_dropped_the_connection(line):
    modules, _ = line
    released = order_aas(identity(VIAL), 1)

    async def act(manager, server, runtime):
        while not (manager.batches and manager.batches[0].units):
            await runtime.clock.sleep(0.5)
        server.refuses = [http.client.RemoteDisconnected("closed"), http.client.IncompleteRead(b"")]
        await asyncio.wait_for(manager.batches[0].done.wait(), 600)
        await runtime.clock.sleep(30.0)
        return [v for path, v in server.written if path == "Status"]
    assert managed(modules, act, extra=[released]) == ["InProduction", "Completed"]


def test_a_batch_that_did_not_start_is_an_error_and_the_order_is_taken_again(line, monkeypatch):
    from aaspire_mas.line.batch import BatchAgent
    modules, _ = line
    released, setup, tries = order_aas(identity(VIAL), 1), BatchAgent.setup, []

    async def once(self):
        tries.append(1)
        if len(tries) == 1:
            raise ConnectionError("no session")
        await setup(self)
    monkeypatch.setattr(BatchAgent, "setup", once)

    async def act(manager, server, runtime):
        await runtime.clock.sleep(60.0)
        return [type(x).__name__ for x in manager.batches], [v for path, v in server.written if path == "Status"]
    assert managed(modules, act, extra=[released]) == (["BatchAgent"], ["InProduction", "Completed"])


def test_a_shuttle_waiting_for_a_person_carries_nobody_and_is_not_counted(line):
    modules, _ = line

    async def act(manager, server, runtime):
        before = manager.carriers(1)()
        manager.transport.to_clear[manager.transport.port.shuttles[0]] = "urn:uuid:a-vial"
        return before - manager.carriers(1)()
    assert managed(modules, act) == 1


# A module's quotes and its steps ------------------------------------------------------------------------

def at_the_filler(line, act, seconds=30.0):
    """The filling module's agent, its filling expected to take 8.6 s and taking ``seconds``."""
    modules, _ = line
    env = timed(modules["FillingModule"], "Filling", "Volume / 1 + 6.6")

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            agent = ResourceAgent("fillingmodule", env, lambda env: SimulatedExecutor(seconds, results=GOOD))
            await agent.start()
            required = next(t for t in _tasks() if t.id == "Filling").elements
            return await act(agent, required, runtime)
    return run(main(), SimClock())


def _tasks():
    from aaspire_mas.line.graph import GraphWalk, read
    from aaspire_mas.line.tasks import WalkGraph
    graph = WalkGraph(GraphWalk(read(PROCESS, VIAL)))
    graph.advance() if hasattr(graph, "advance") else None
    found = list(graph.tasks.values())
    return found


def asking(kind, required, now, unit="urn:uuid:b"):
    return I40Message(kind, "vial-2", "fillingmodule", "c-2", [*required, timing_element(now, 0.0, "")],
                      context={"unit": unit, "step": "Filling"})


def test_a_module_s_quote_fits_its_own_duration_between_the_bookings(line):
    async def act(agent, required, runtime):
        now = runtime.clock.now()
        agent.bookings.book("urn:uuid:a", "vial-1", "Filling", now + 4.0, 8.6, now)
        quote = await agent.quote(asking("queryRef", required, now))
        return round(quote.earliest - now, 3), round(quote.duration, 3)
    assert at_the_filler(line, act) == (12.6, 8.6)              # not in the 4 s before the booking


def test_a_module_whose_step_takes_longer_than_expected_is_not_free_now(line):
    async def act(agent, required, runtime):
        call = I40Message(b.CALL, "vial-1", "fillingmodule", "c-1", list(required), context={"unit": "urn:uuid:a", "step": "Filling"})
        proposal = await agent.propose(call)
        doing = agent.spawn(agent.perform(proposal.answer(b.ACCEPT, proposal.elements)), "a step")
        await runtime.clock.sleep(3.0)
        early = await agent.quote(asking("queryRef", required, runtime.clock.now()))
        first = early.earliest - runtime.clock.now()
        await runtime.clock.sleep(17.0)                          # 20 s in, 8.6 s expected
        late = await agent.quote(asking("queryRef", required, runtime.clock.now()))
        second = late.earliest - runtime.clock.now()
        await doing
        return round(first, 1), second > 0.0, early.kind, late.kind
    assert at_the_filler(line, act) == (5.6, True, "Busy", "Busy")


def test_a_step_that_went_well_is_not_failed_by_what_comes_after_it(line, monkeypatch):
    from aaspire_mas.line import resource

    def broken(module, results):
        raise AttributeError("no such interface")
    monkeypatch.setattr(resource, "images", broken)

    async def act(agent, required, runtime):
        async def away(skill):
            raise ConnectionError("no session")
        agent.stock_taken = away
        proposal = await agent.propose(I40Message(b.CALL, "vial-1", "fillingmodule", "c-1", list(required), context={"unit": "urn:uuid:a"}))
        return await agent.perform(proposal.answer(b.ACCEPT, proposal.elements))
    elements = at_the_filler(line, act, seconds=1.0)
    assert elements and "InTolerance" in str(elements)


# The AAS line's agent (ResourceAgent) dead at work --------------------------------------------------------------

def test_the_aas_line_s_agent_dead_at_work_keeps_the_shuttle_there_and_the_vial_goes_to_quarantine(line):
    async def act(manager, server, runtime):
        await manager.place("Vial2mL", 1)
        supervisor, clock = manager.supervisor, runtime.clock
        child = supervisor.children["fillingmodule"]
        while not child.agent.busy or child.agent.module_port().module.working_until is None:
            await clock.sleep(0.1)
        await clock.sleep(1.0)
        batch, port = manager.batches[0], manager.transport.port
        first, module = child.agent, child.agent.module_port().module
        ends, shuttle = module.working_until, batch.units[0].shuttle
        first._crash("a test")
        left_early = False
        while clock.now() < ends:
            left_early = left_early or shuttle not in port.docked
            await clock.sleep(0.05)
        await asyncio.wait_for(batch.done.wait(), 120)
        await clock.sleep(10.0)
        return (child.agent is not first, left_early, port.at[shuttle] in port.buffers, child.agent.unconfirmed,
                [(d.step, d.outcome) for d in batch.units[0].history][-1])

    def slowly(manager, server):
        manager.executor_for = lambda env: SimulatedExecutor(12.0, results=GOOD)
    assert managed(line[0], act, before=slowly) == (True, False, True, None, (STEPS[1], "quarantine"))
