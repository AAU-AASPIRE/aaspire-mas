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
from test_merged_line import AT, GOOD, PROCESS, VIAL, Writable, example_line, line, order_aas, timed   # noqa: E402, F401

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
