"""The real modules over MQTT, for whoever draws them: the live view then has all that moves on the line, the table, the robots and the
modules, on its one connection to the broker. ``python -m aaspire_mas.simulation --aas <server> --mqtt mqtt://<broker>`` follows them all the
time, once for all who look, over the links that only read (``field.py``). Of each module, under ``aaspire/<line>/module/<its AAS's idShort>``:

    ""        what is known of it (``Field.of``) and ``at``, this computer's clock; retained; as it changes, at once and then ten times a
              second at most, and at least every five seconds: a message that is older than twice that is how it was
    /steps    its last steps and since when it is followed (``steps``, ``since``); retained; after each step
    /motion   where its axis was when, by its controller's clock, in the form of the robots' (modpy's ``motion.py``), while it moves:
              {"at": 1798200290.199, "ms": [0, 200], "of": {"axis": [40.0, 42.5]}}; retained: the last one says where it stands
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

EVERY_S = 0.05                        # between two messages of a module
BEAT_S = 5.0
MOVES_S = 0.3                         # an axis whose values are no further apart is moving (they are measured every 0.2 s)
AGAIN_S = 10.0                        # until the AASs are asked for again, when they could not be read
ANEW_S = 60.0                         # and when they could: another module may have come, or one have moved to another address
LOG = logging.getLogger(__name__)


def _text(message: dict) -> str:
    return json.dumps(message, separators=(",", ":"))


class ModuleStream:
    def __init__(self, field, client, topic: str = "aaspire/lab/module"):
        """``client``: paho's, or any with ``publish``."""
        self.field, self.client, self.topic = field, client, topic
        self._stood: dict[str, tuple[float, float]] = {}      # each axis as last told: (at, mm)

    def _publish(self, name: str, message: dict, what: str = "") -> None:
        self.client.publish(f"{self.topic}/{name}{what}", _text(message), qos=0, retain=True)

    def tell(self, aas: str, step: bool) -> None:
        """One module as it is now; ``step``: its steps too."""
        if aas not in self.field.modules:             # gone since it changed
            return
        found = self.field.of(aas, step)
        name = found["name"]
        history = {key: found.pop(key) for key in ("steps", "since") if key in found}
        self._publish(name, {"at": round(time.time(), 3), **found})
        if history:
            self._publish(name, history, "/steps")
        self._move(aas, name)

    def _move(self, aas: str, name: str) -> None:
        followed = self.field.modules.get(aas)
        samples = followed.path() if followed is not None else []
        if not samples:
            return
        stood = self._stood.get(aas)
        if stood is not None and not 0.0 <= samples[0][0] - stood[0] <= MOVES_S:
            samples.insert(0, (samples[0][0] - 0.1, stood[1]))      # it said nothing while it stood: until just before this it was there
        self._stood[aas] = samples[-1]
        first = samples[0][0]
        self._publish(name, {"at": round(first, 3), "ms": [round((at - first) * 1000.0) for at, _ in samples], "of": {"axis": [round(mm, 3) for _, mm in samples]}}, "/motion")

    async def _follow(self) -> None:
        watch = self.field.watch(every=EVERY_S)

        async def changes() -> None:
            async for found in watch:
                for aas, step in found:
                    self.tell(aas, step)

        async def beats() -> None:
            read = time.monotonic()
            while True:
                await asyncio.sleep(BEAT_S)
                for aas in list(self.field.modules):
                    self.tell(aas, True)
                if time.monotonic() - read >= ANEW_S:
                    read = time.monotonic()
                    for name in await self.field.anew():
                        for what in ("", "/steps", "/motion"):          # it is on the line no more: nothing is kept of it
                            self.client.publish(f"{self.topic}/{name}{what}", "", qos=0, retain=True)
        tasks = [asyncio.ensure_future(changes()), asyncio.ensure_future(beats())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in tasks:
                if task.done():
                    task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await watch.aclose()

    async def run(self) -> None:
        """Until cancelled. What fails is said once and tried again."""
        trouble = None
        while True:
            began = time.monotonic()
            try:
                await self._follow()
            except Exception as e:                    # noqa: BLE001 (the AAS server away, most often)
                if (what := f"{type(e).__name__}: {e}") != trouble:
                    LOG.warning("the modules are not published: %s", what)
                trouble = what
            if time.monotonic() - began > ANEW_S:
                trouble = None
            await asyncio.sleep(AGAIN_S)
