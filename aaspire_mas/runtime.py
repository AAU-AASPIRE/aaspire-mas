"""The runtime agents run in: a transport, a clock, a tracer and the line's policy, shared by the agents
of one process.

    async with Runtime(InProcessTransport(), tracer=MemoryTracer()) as runtime:
        agent = MyAgent("resource-1")          # finds the runtime it is made in
        await agent.start()

Its clock is the event loop's (``aaspire_mas.clock.current``) unless one is given. Leaving it stops its
agents and closes the transport.

Its **directory** says who is who: an agent is reached by its address (its name on the line, a key
chunk), and speaks in the I4.0 language as its AAS ID (VDI/VDE 2193-1: the frame's sender and receiver are
AAS IDs). An agent without an AAS of its own (the supervisor, the order agent) speaks as a URI under the
lab's domain (Annex A), ``https://smartproductionlab.aau.dk/lines/<line>/agents/<address>``.
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING

from . import clock as clocks
from .policy import Policy
from .trace import Tracer
from .transport import Transport

if TYPE_CHECKING:
    from .agent import Agent

_current: ContextVar["Runtime"] = ContextVar("aaspire_mas_runtime")


class Runtime:
    def __init__(self, transport: Transport | None = None, clock: clocks.Clock | None = None,
                 tracer: Tracer | None = None, policy: Policy | None = None):
        if transport is None:
            from .transport.inprocess import InProcessTransport
            transport = InProcessTransport()
        self.transport, self._clock, self.tracer = transport, clock, tracer or Tracer()
        self.policy = policy or Policy()
        self.agents: dict[str, "Agent"] = {}          # the running agents, by name
        self.directory = Directory(self.transport)
        self._token = None

    @property
    def clock(self) -> clocks.Clock:
        return self._clock or clocks.current()

    async def __aenter__(self) -> "Runtime":
        await self.transport.open()
        self._token = _current.set(self)
        if hasattr(self.tracer, "attach"):                  # a tracer that publishes (the journal's)
            await self.tracer.attach(self)
        return self

    async def __aexit__(self, *exc) -> None:
        try:
            # The recorder (``last``) stops after the others, once their last entries are in the journal.
            for agent in [a for a in self.agents.values() if not getattr(a, "last", False)]:
                await agent.stop()
            if hasattr(self.tracer, "detach"):
                await self.tracer.detach()
            for agent in list(self.agents.values()):
                await agent.stop()
            await self.transport.close()
        finally:
            _current.reset(self._token)


LAB = "https://smartproductionlab.aau.dk"


def agent_uri(line: str, address: str) -> str:
    """The ID an agent without an AAS of its own speaks as."""
    return f"{LAB}/lines/{line}/agents/{address}"


class Directory:
    """Each agent's address and the AAS ID it speaks as, both ways. Filled by the agents of this process
    as they start and by every message received (its sender's address travels beside the frame); an
    address it does not know yet is looked up once in that agent's published interface (its ``id``)."""

    def __init__(self, transport: Transport):
        self.transport = transport
        self._ids: dict[str, str] = {}
        self._addresses: dict[str, str] = {}

    def add(self, address: str, id_: str) -> None:
        if address and id_:
            self._ids[address] = id_
            self._addresses[id_] = address

    def id_of(self, address: str) -> str | None:
        return self._ids.get(address)

    def address_of(self, id_: str) -> str | None:
        """The agent that speaks as ``id_`` (an AAS ID, with an instance's ``#`` part if it has one)."""
        return self._addresses.get(id_)

    async def resolve(self, address: str) -> str:
        """The ID ``address`` speaks as: known, else its interface's, else the URI an agent without an AAS
        has (an agent not there, or not saying)."""
        found = self._ids.get(address)
        if found is None:
            import json
            for sample in await self.transport.latest(f"agent/{address}/interface"):
                try:
                    found = json.loads(sample.payload).get("id")
                except (ValueError, AttributeError):
                    found = None
            self.add(address, found or agent_uri(self.transport.line, address))
            found = self._ids[address]
        return found


def current() -> Runtime:
    """The runtime this code runs in (LookupError: none)."""
    return _current.get()
