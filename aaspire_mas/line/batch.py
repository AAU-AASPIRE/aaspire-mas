"""The batch agent (mas-framework.md, section 6): one per order (a batch: a product, a quantity). It
admits units and reports; it does not schedule them (that would be the central scheduler this design
avoids).

It admits a unit when fewer than ``wip`` of its units are on the line (by default the shuttles, each
unit's carrier for its whole cycle: the WIP limit) and no order holds it paused (the line held or stopped,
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

from aaspire_mas import Agent, OneShot
from aaspire_mas.agent import NOTHING
from aaspire_mas.protocols.events import ADMITTED, BATCH_DONE, Events
from aaspire_mas.protocols.modules import kept_line
from aaspire_mas.supervisor import TRANSIENT, Child, Supervisor

from .product import ProductAgent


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
        state = (await kept_line(self)).get("state")
        if state and state != "Execute" and not self.paused:   # placed while the line is not producing: it
            self.paused = True                                  # admits once the line's start resumes it
            self._resumed.clear()
            self.trace("plan", event="paused", why=f"the line is {state}: its units wait for the line's start")
        self.add_behaviour(Admit())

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


class Admit(OneShot):
    matches = NOTHING

    async def run(self) -> None:
        batch: BatchAgent = self.agent
        running: set[asyncio.Task] = set()
        for n, name in enumerate(batch.names, batch.made + 1):
            while len(running) >= batch.wip:                         # a shuttle frees: the next unit
                if running:                                          # (the limit read again every second)
                    finished, running = await asyncio.wait(running, timeout=1.0, return_when=asyncio.FIRST_COMPLETED)
                else:
                    await batch.clock.sleep(1.0)
            if batch.paused:                                         # the line held or stopped: no new unit
                batch.trace("plan", event="paused", unit=name)
                await batch.unpaused()
            batch.decide("admission", name, alternatives=[name, "wait"],
                         criteria=f"fewer than {batch.wip} of the batch's units on the line", number=n,
                         on_line=len(running))
            agent = await batch.supervisor.supervise(Child(name, batch.make(n, name), restart=TRANSIENT))
            if agent is None:                                        # not ready yet: the supervisor tries it again
                running.add(asyncio.ensure_future(self._once_started(n, name)))
                continue
            await self._admitted(agent, n, name)
            running.add(asyncio.ensure_future(self._until_released(agent, name)))
        if running:
            await asyncio.wait(running)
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
        while (child := batch.supervisor.children.get(name)) is not None and not child.gave_up:
            if child.agent is not None and child.agent.running:
                await self._admitted(child.agent, n, name)
                return await self._until_released(child.agent, name)
            await batch.clock.sleep(1.0)

    async def _until_released(self, agent: ProductAgent, name: str) -> None:
        """Until its unit is released, or its agent given up (it crashed time and again: the unit not complete)."""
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
                break
            try:
                await asyncio.wait_for(agent.finished.wait(), 1.0)
                break
            except asyncio.TimeoutError:
                continue
        await batch.supervisor.end(name, reason)
