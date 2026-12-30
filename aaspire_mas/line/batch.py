"""The batch agent (mas-framework.md, section 6): one per order (a batch: a product, a quantity). It
admits units and reports; it does not schedule them (that would be the central scheduler this design
avoids).

It admits a unit when fewer than ``wip`` of its units are on the line (by default the shuttles, each
unit's carrier until a robot has it off it, ``OffShuttle``: the WIP limit) and no order holds it paused (the line held or stopped,
aaspire_mas.gateway; one placed while the line is not in Execute starts paused, and the line's start resumes
it); each admission is a decision (journaled). Each unit
is a product agent spawned through the supervisor (restarted if it crashes, ended when its unit is
released), named ``<product>-<n>``, its number ``n`` the unit's in the batch (for conditions on every
n-th product). It reports each unit's end to whoever ordered (the product agents do, in the order's
conversation) and publishes ``Admitted`` and, after the last unit, ``BatchDone``.

Its units are the line's product agents (``ProductAgent``, from the product's AAS), or whatever
``make_unit(n, name, previous)`` makes: an agent with a ``unit`` and a ``finished`` event.
"""
from __future__ import annotations

import asyncio
from typing import Callable

from aaspire_mas import Agent, Cyclic, OneShot
from aaspire_mas.agent import NOTHING
from aaspire_mas.governance import PAUSE
from aaspire_mas.protocols.events import ADMITTED, BATCH_DONE, OFF_SHUTTLE, RELEASED, Events
from aaspire_mas.protocols.modules import follow_line
from aaspire_mas.supervisor import TRANSIENT, Child, Supervisor

from .product import ProductAgent


# The states of the line (aaspire_mas.gateway) in which a batch lets no unit in.
NOT_PRODUCING = ("Idle", "Starting", "Held", "Stopping", "Stopped", "Aborted", "Resetting")


class BatchAgent(Agent):
    kind = "batch"

    def __init__(self, address: str, product: dict | str, quantity: int, supervisor: Supervisor, names: list[str],
                 wip: int | Callable[[], int] = 1, report_to: tuple[str, str] | None = None,
                 product_options: dict | None = None,
                 make_unit: Callable[[int, str, Agent | None], Agent] | None = None, batch_id: str = "",
                 made: int = 0, runtime=None):
        super().__init__(address, runtime)
        self.batch_id = batch_id                                 # the batch's AAS ID (its units' AAS refer to it)
        self.made = made                                         # units admitted before: an order taken up again counts on
        self.product, self.quantity, self.supervisor, self.names = product, quantity, supervisor, names
        self._wip, self.report_to, self.product_options = wip, report_to, product_options or {}
        self.make_unit = make_unit
        self.units: list[ProductAgent] = []
        self.done = asyncio.Event()
        self.on_line: set[asyncio.Task] = set()                  # each unit let in, until its end (they outlive the agent)
        self.waiting: set[str] = set()                           # of them, the ones whose agent has not started yet
        self.off: set[str] = set()                               # of its units, those off their shuttle, their last step running
        self.freed = asyncio.Event()                             # one more of them
        self.admitting = asyncio.Lock()                          # held while a unit is let in
        self.events = Events(self)
        self.context.update(batch=address, product=product["assetAdministrationShells"][0]["idShort"]
                            if isinstance(product, dict) else str(product))

    @property
    def wip(self) -> int:
        """How many of its units may be on the line now: a number, or read anew at each admission (the
        shuttles that can carry now: 0 while none can, and the batch waits)."""
        return max(0, int(self._wip())) if callable(self._wip) else max(1, int(self._wip))

    def describe(self) -> dict:
        return {"quantity": self.quantity, "wip": self.wip, "admitted": len(self.units),
                "finished": sum(u.finished.is_set() for u in self.units)}

    async def setup(self) -> None:
        self.publishes(f"events/{ADMITTED}/{self.address}", f"events/{BATCH_DONE}/{self.address}")
        await self.serve(f"batch/{self.address}/on_line", self._on_line)
        await follow_line(self, NOT_PRODUCING)     # placed while the line does not: its start resumes it
        self._off = await self.events.subscribe(OFF_SHUTTLE, history=False)
        self.add_behaviour(OffShuttle())
        self.add_behaviour(Admit())

    async def control(self, action: str, arguments: dict) -> str | None:
        """``pause`` with ``settle``: answered once a unit being let in is there (the line's stop: it waits for the
        units it sees)."""
        found = await super().control(action, arguments)
        if action == PAUSE and arguments.get("settle"):
            async with self.admitting:
                pass
            while any(c.starting for n in self.waiting if (c := self.supervisor.children.get(n)) is not None):
                await self.clock.sleep(0.1)                  # one tried again just now: it is let in, or waits
        return found

    async def _on_line(self, request) -> bytes:
        """How many of its units are on the line, also one whose agent is away and tried again (the line's stop waits for
        them); not one whose agent never started: while the batch is paused it does not (``may_start``)."""
        return str(sum(not t.done() for t in self.on_line) - len(self.waiting)).encode()

    def make(self, n: int, name: str) -> Callable[[Agent | None], Agent]:
        def make(previous: Agent | None) -> Agent:
            if self.make_unit is not None:
                agent = self.make_unit(n, name, previous)
            else:
                agent = ProductAgent(name, self.product, report_to=self.report_to, count=n, previous=previous,
                                     runtime=self.runtime, **self.product_options)
            agent.context.update(batch=self.address)
            if self.batch_id and hasattr(agent, "batch_id") and not agent.batch_id:
                agent.batch_id = self.batch_id
            return agent
        return make


class OffShuttle(Cyclic):
    """A unit of the batch off its shuttle, its last step still running: it no longer keeps the next one out."""
    matches = NOTHING
    critical = False

    async def run(self) -> None:
        batch: BatchAgent = self.agent
        event = await batch._off.get()
        if event is not None and event.data.get("unit") in {u.unit for u in batch.units if not u.finished.is_set()}:
            batch.off.add(event.data["unit"])
            batch.freed.set()


class Admit(OneShot):
    matches = NOTHING

    async def run(self) -> None:
        batch: BatchAgent = self.agent
        await follow_line(batch, NOT_PRODUCING)                      # (it may have started, or halted, meanwhile)
        for n, name in enumerate(batch.names, batch.made + 1):
            while True:
                batch.on_line = {t for t in batch.on_line if not t.done()}
                if batch.paused:                                     # the line held or stopped: no new unit
                    batch.trace("plan", event="paused", unit=name)
                    await batch.unpaused()                           # (then the limit read anew)
                elif len(batch.on_line) - len(batch.off) < batch.wip:
                    break
                elif batch.on_line:                                  # a shuttle frees: the next unit
                    batch.freed.clear()
                    freed = asyncio.ensure_future(batch.freed.wait())
                    await asyncio.wait({*batch.on_line, freed}, timeout=1.0, return_when=asyncio.FIRST_COMPLETED)
                    freed.cancel()
                else:                                                # (the limit read again every second)
                    await batch.clock.sleep(1.0)
            async with batch.admitting:
                batch.decide("admission", name, alternatives=[name, "wait"],
                             criteria=f"fewer than {batch.wip} of the batch's units on the line", number=n,
                             on_line=len(batch.on_line) - len(batch.off))
                agent = await batch.supervisor.supervise(Child(
                    name, batch.make(n, name), restart=TRANSIENT,
                    may_start=lambda name=name: not batch.paused or name not in batch.waiting))
                if agent is None:                                    # not ready yet: the supervisor tries it again
                    batch.waiting.add(name)
                    batch.on_line.add(asyncio.ensure_future(self._once_started(n, name)))
                    continue
                await self._admitted(agent, n, name)
                batch.on_line.add(asyncio.ensure_future(self._until_released(agent, name)))
        if batch.on_line:
            await asyncio.wait(batch.on_line)
        await batch.events.publish(BATCH_DONE, units=len(batch.units),
                                   complete=sum(bool(getattr(u, "complete", False)) for u in batch.units))
        batch.done.set()

    async def _admitted(self, agent: ProductAgent, n: int, name: str) -> None:
        batch: BatchAgent = self.agent
        batch.units.append(agent)
        await batch.events.publish(ADMITTED, unit=agent.unit, agent=name, number=n)

    async def _once_started(self, n: int, name: str) -> None:
        """A unit whose agent did not start at the first try: it counts on the line, and is admitted once its
        supervisor has started it."""
        batch: BatchAgent = self.agent
        try:
            while (child := batch.supervisor.children.get(name)) is not None and not child.gave_up:
                if child.agent is not None and child.agent.running:
                    break
                await batch.clock.sleep(1.0)
            else:
                return
        finally:
            batch.waiting.discard(name)
        await self._admitted(child.agent, n, name)
        await self._until_released(child.agent, name)

    async def _until_released(self, agent: ProductAgent, name: str) -> None:
        """Until its unit is released, or its agent given up (it crashed time and again) or stopped by a person: the unit
        not complete, and as nobody else says so, its release is published here (its shuttle waits for a person)."""
        batch: BatchAgent = self.agent
        reason = "its unit released"
        while True:                                                 # a restart replaces the agent
            current = batch.supervisor.children.get(name)
            if current is not None and current.agent is not None and current.agent is not agent:
                batch.units[batch.units.index(agent)] = current.agent
                agent = current.agent
            if current is None or current.gave_up:
                reason = "given up"
                batch.trace("plan", event="unit given up", unit=agent.unit, why=current.gave_up if current else "ended")
                if current is not None:
                    await self._let_go(agent)
                break
            if agent.ordered_stop and not agent.running and not agent.finished.is_set() and not current.ended:
                reason = "stopped by a person"
                batch.trace("plan", event="unit given up", unit=agent.unit, why=reason)
                await self._let_go(agent)
                break
            try:
                await asyncio.wait_for(agent.finished.wait(), 1.0)
                break
            except asyncio.TimeoutError:
                continue
        batch.off.discard(agent.unit)
        await batch.supervisor.end(name, reason)

    async def _let_go(self, agent: ProductAgent) -> None:
        batch: BatchAgent = self.agent
        try:
            await batch.events.publish(RELEASED, unit=agent.unit, outcome="failed",
                                       unloaded=bool(getattr(agent, "unloaded", False)), begun=bool(getattr(agent, "begun", True)))
        except Exception as e:                                       # noqa: BLE001 (traced; the batch goes on)
            batch._failed(f"the release of {agent.unit}", e)
