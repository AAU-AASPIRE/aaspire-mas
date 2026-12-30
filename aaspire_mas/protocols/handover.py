"""The product taken off its shuttle while the step still runs (30 Dec 2026, the user): a robot that unloads lifts the
product off and carries it on to its nest, and the shuttle need not wait for that.

- The **module** tells it: a count at its interface (``Equipment/<Robot>/Taken``) that is one more once the product hangs
  clear over the shuttle (``line.held.HeldModule`` watches it during a run). A count and not a flag: a robot that did not
  answer for a moment reads 0, and is not taken for one that has just lifted a product.
- The **resource agent** (``HandingOver``, mixed in) says in its state that the shuttle at its dock is ``clear``, then
  ``HandedOver`` with the unit and the step. It is still at work: the next unit's step waits for the end.
- The **product agent** whose last step this is lets its shuttle go (``OffShuttle``) and goes on waiting for the result.
  A step that fails from here on is not tried again: the product is in the gripper, and a person looks.
- The **transport agent** sends the shuttle off, and the **batch** lets the next unit in.

A module that tells nothing, or a step that leaves the product on the shuttle: as before, all of it at the step's end.
"""
from __future__ import annotations

import asyncio
from typing import Awaitable, Callable

from .events import HANDED_OVER


class HandingOver:
    """A resource agent's part. ``clear``: the module, at work, no longer needs the shuttle at its dock."""

    clear = False
    _taking: tuple[str, str] | None = None                  # (unit, step) running, its product not off its shuttle yet
    _telling: asyncio.Task | None = None

    def step_begins(self, unit: str, step: str) -> None:
        self.clear, self._taking = False, (str(unit), str(step))

    def step_ends(self) -> None:
        self.clear, self._taking = False, None

    def lifted(self) -> None:
        """The module has the product of the step that runs off its shuttle: told once."""
        taking, self._taking = self._taking, None
        if taking is not None:
            self.clear = True
            self._telling = asyncio.ensure_future(self._handed_over(*taking))

    async def _handed_over(self, unit: str, step: str) -> None:
        try:                                                 # (what fails here does not fail the step: it ends as before)
            await self.publish_state()                       # first: the transport agent reads there that the shuttle may go
            await self.events.publish(HANDED_OVER, unit=unit, step=step)
        except Exception as e:                               # noqa: BLE001
            self._failed(f"handing over {unit}", e)


async def lifting(work: Awaitable, seconds: float | None, lifted: Callable[[], None] | None):
    """Simulated: ``work``, with the product lifted off after ``seconds`` of it (none: not told)."""
    from ..clock import current

    async def lift() -> None:
        await current().sleep(seconds)
        lifted()
    timer = asyncio.ensure_future(lift()) if seconds and lifted is not None else None
    try:
        return await work
    finally:
        if timer is not None:
            timer.cancel()
