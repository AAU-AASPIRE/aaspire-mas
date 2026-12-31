"""The line's real modules, followed for the simulation (``aaspire_mas.simulation --aas``): each as its AAS describes it,
over one OPC UA link (modlink) that reads and subscribes, and calls nothing. So a simulated line can have the real one's
states and sensor values beside it (a digital shadow: the data go one way, from the module to the model).

Only ``Field(commands=True)`` (``--commands``) can also run a real module as a module of a simulated line
(a digital twin: both ways): ``bring_up`` occupies it and brings it to Execute, ``run`` runs its skill, ``let_go`` releases
it. **That moves its axis**: somebody has to stand at it.

What is known of a module (``Field.of``): ``aas`` (its AAS), ``name``, ``kind`` (the capability it offers: filling,
stoppering, capping, inspection; else what it is called), ``connected``, ``why`` (not), ``state`` (PackML, a number),
``doing`` (the skill of its capability that runs now) and ``began`` (since when, by this service's clock), ``took`` (how long that took the last times it was seen, s:
``mean``, ``spread``, ``n``), ``sensors`` (what its equipment measures: "LinearAxis/ActualPosition": 41.0), ``axis`` (where its
axis was when, by the module's own clock, which its controller puts on the value: ``at``, s since 1970, and ``mm``). With the
first telling and after each step also ``steps``: its last ones, each [from, to, whether it succeeded], and ``since``: when it
was begun to be followed, so that nobody takes the time that nobody looked for a long wait (s since 1970, by this service's clock).
"""
from __future__ import annotations

import asyncio
import logging
import statistics
import time
from collections import deque
from typing import AsyncIterator, Callable

from .protocols.modules import EXECUTE, UNREACHABLE, ModuleError

KINDS = {"Filling": "filling", "Stoppering": "stoppering", "Capping": "capping", "Inspection": "inspection"}
HANDLING = ("Loading", "Unloading", "Rejecting")     # the robots': followed as the others are, no modules of a simulated line
EVERY_S = 0.2                         # between two tellings of what changed
AXIS = "Equipment/LinearAxis/ActualPosition"
SEEN = 20                             # steps whose times are kept, a module
STEPS = 60                            # steps kept with when they were
PATH = 100                            # values of an axis kept until they are asked for
SESSION = "simulation"                # the occupation of a module that is part of a simulated line
LOG = logging.getLogger(__name__)


class FieldError(RuntimeError):
    """The real modules cannot be followed: why."""


def described(source: str) -> list:
    """The modules that the AASs describe; one whose AAS lacks something is left out, not all of them."""
    from modlink.aas import AasError, describe, environments, read
    found = []
    for env in environments(read(source)):
        if env.is_module:
            try:
                found.append(describe(env))
            except AasError as e:
                LOG.info("not followed: %s", e)
    return found


class Followed:
    """One real module: its link, and what is known of it."""

    def __init__(self, resource, changed: Callable[..., None], took: deque, connect=None,
                 now: Callable[[], float] = time.monotonic, steps: deque | None = None, clock: Callable[[], float] = time.time):
        from modlink.codes import SkillState
        self.resource, self.changed, self.took, self.now = resource, changed, took, now
        self.steps, self.clock = deque(maxlen=STEPS) if steps is None else steps, clock
        self.followed = clock()
        self.RUNNING, self.SUCCEEDED = SkillState.RUNNING, SkillState.SUCCEEDED
        capability = next((c for c in resource.capabilities if c in KINDS or c in HANDLING), None)
        self.on_line = capability in KINDS       # may be part of a simulated line
        self.kind = KINDS.get(capability, resource.root.lower())
        self.skill = resource.realizing(capability) if capability else None
        self.link = connect(resource) if connect else resource.connect()
        self.since: float | None = None               # its skill runs since
        self._path: deque = deque(maxlen=PATH)        # where its axis was when (s since 1970, mm), not asked for yet
        self._remove = self.link.add_listener(self._seen)

    def path(self) -> list[tuple[float, float]]:
        """Where its axis was when, every value since the last time this was asked, in the order of their times."""
        samples = sorted(self._path)
        self._path.clear()
        return samples

    def _seen(self, change) -> None:
        if change.path == AXIS and isinstance(change.value, (int, float)):
            self._path.append((self.link.module(self.resource.root).values[AXIS].at, float(change.value)))
        if self.skill is not None and change.path == self.skill.state:
            if change.value == self.RUNNING:
                self.since = self.now()
            elif self.since is not None:
                took, done = self.now() - self.since, change.value == self.SUCCEEDED
                if done:
                    self.took.append(took)
                self.steps.append((round(self.clock() - took, 2), round(self.clock(), 2), done))
                self.since = None
                self.changed(self.resource.aas_id, True)
                return
        if not change.path and not change.connected:
            self.since = None
        self.changed(self.resource.aas_id)

    def told(self, steps: bool = False) -> dict:
        from modlink.codes import as_int
        resource, link = self.resource, self.link
        values = link.module(resource.root).values if link.connected else {}
        state = values.get(resource.module_state or "Module/State")
        took = list(self.took)
        sensors = {path.removeprefix("Equipment/"): round(v.value, 3) if isinstance(v.value, float) else v.value
                   for path, v in values.items() if path.startswith("Equipment/") and isinstance(v.value, (bool, int, float))}
        axis = values.get(AXIS)
        axis = axis if axis is not None and isinstance(axis.value, (int, float)) else None
        history = {"steps": list(self.steps), "since": round(self.followed, 2)} if steps else {}
        return {"aas": resource.aas_id, "name": resource.id_short, "kind": self.kind, "connected": link.connected,
                "why": "" if link.connected else link.state.detail[:200],
                "state": as_int(state.value, UNREACHABLE) if state is not None else UNREACHABLE,
                "doing": self.skill.name if self.skill is not None and self.since is not None else None,
                "began": round(self.clock() - (self.now() - self.since), 2) if self.since is not None else None,
                "took": {"mean": round(statistics.fmean(took), 2), "spread": round(statistics.pstdev(took), 2), "n": len(took)}
                if took else None,
                "sensors": sensors, "axis": {"at": round(axis.at, 3), "mm": round(axis.value, 3)} if axis is not None else None, **history}

    async def close(self) -> None:
        self._remove()
        await self.link.stop()


class Field:
    def __init__(self, source: str, commands: bool = False, load: Callable = described, connect=None):
        """``source``: the AAS server (or a file); ``load``, ``connect``: tests'."""
        self.source, self.commands, self.load, self.connect = source, commands, load, connect
        self.modules: dict[str, Followed] = {}
        self.took: dict[str, deque] = {}              # by AAS, kept while nobody looks
        self.steps: dict[str, deque] = {}
        self.held: dict[str, object] = {}             # the real modules of a run, by AAS
        self._watching: list[tuple[dict, asyncio.Event]] = []         # what changed for each: whether with a new step
        self._opening = asyncio.Lock()

    def _changed(self, aas: str, step: bool = False) -> None:
        for changed, awake in self._watching:
            changed[aas] = changed.get(aas, False) or step
            awake.set()

    def _followed(self, resource) -> Followed:
        aas = resource.aas_id
        return Followed(resource, self._changed, self.took.setdefault(aas, deque(maxlen=SEEN)), self.connect, steps=self.steps.setdefault(aas, deque(maxlen=STEPS)))

    async def _open(self) -> None:
        async with self._opening:
            if self.modules:
                return
            try:
                resources = await asyncio.to_thread(self.load, self.source)
            except Exception as e:                    # noqa: BLE001 (no server, no JSON: said)
                raise FieldError(f"the AASs at {self.source} could not be read: {type(e).__name__}: {e}") from e
            self.modules = {r.aas_id: self._followed(r) for r in resources}
            await asyncio.gather(*[m.link.start() for m in self.modules.values()])

    async def _close(self) -> None:
        async with self._opening:
            if not self._watching:
                modules, self.modules = self.modules, {}
                await asyncio.gather(*[m.close() for m in modules.values()], return_exceptions=True)

    def of(self, aas: str, steps: bool = False) -> dict:
        found = self.modules.get(aas)
        if found is None:
            return {"aas": aas, "name": aas.rsplit("/", 1)[-1], "kind": "", "connected": False, "why": "no such module in the AASs",
                    "state": UNREACHABLE, "doing": None, "began": None, "took": None, "sensors": {}, "axis": None}
        return found.told(steps)

    async def anew(self) -> list[str]:
        """Reads the AASs again while the links are open: follows what has come or is described otherwise, and nothing any more of what is
        gone, whose names it gives. An AAS server that does not answer changes nothing."""
        try:
            resources = {r.aas_id: r for r in await asyncio.to_thread(self.load, self.source)}
        except Exception as e:                        # noqa: BLE001
            LOG.info("the AASs could not be read again: %s: %s", type(e).__name__, e)
            return []
        async with self._opening:
            if not self.modules or not resources:
                return []
            old = {aas: m for aas, m in self.modules.items() if resources.get(aas) != m.resource}
            new = [self._followed(r) for aas, r in resources.items() if aas not in self.modules or aas in old]
            for aas in old:
                del self.modules[aas]
            self.modules.update({m.resource.aas_id: m for m in new})
            await asyncio.gather(*[m.close() for m in old.values()], *[m.link.start() for m in new], return_exceptions=True)
        for m in new:
            self._changed(m.resource.aas_id, True)
        return [m.resource.id_short for aas, m in old.items() if aas not in resources]

    async def watch(self, first: float = 3.0, every: float | None = None) -> AsyncIterator[list]:
        """What is known of every module, then of those that changed, some five times a second. The links are open while
        anybody watches; ``first``: so long they have to answer before the first telling. ``every``: only which changed, as (AAS, whether by
        a new step), at once and then after so many seconds at the earliest."""
        changed, awake = {}, asyncio.Event()
        mine = (changed, awake)
        self._watching.append(mine)
        try:
            await self._open()
            await asyncio.gather(*[m.link.wait_connected(first) for m in self.modules.values()])
            changed.clear()
            yield [self.of(aas, True) if every is None else (aas, True) for aas in self.modules]
            while True:
                await awake.wait()
                awake.clear()
                found = sorted(changed.items())
                changed.clear()
                if found:
                    yield [self.of(aas, step) for aas, step in found] if every is None else found
                await asyncio.sleep(EVERY_S if every is None else every)
        finally:
            self._watching.remove(mine)
            await self._close()

    # Commands: a real module as part of a line -------------------------------------------------------------

    def _held(self, aas: str):
        if not self.commands:
            raise ModuleError("this service only follows the real modules (it was not started with --commands)")
        if aas not in self.modules:
            raise ModuleError(f"no module {aas} in the AASs")
        if aas not in self.held:
            from .line.held import HeldModule
            self.held[aas] = HeldModule({}, resource=self.modules[aas].resource, connect=self.connect)
        return self.held[aas]

    async def bring_up(self, aas: str, timeout: float = 60.0) -> int:
        """Occupied, and brought to Execute: it homes (its axis moves)."""
        return await asyncio.wait_for(self._held(aas).bring_up(SESSION, timeout), timeout)

    async def run(self, aas: str) -> dict:
        """The skill of its capability, with its defaults (its axis moves); its results."""
        held, skill = self._held(aas), self.modules[aas].skill
        if skill is None or not self.modules[aas].on_line:
            raise ModuleError("it offers no capability of the line")
        run = await held.run(skill.name)
        if not run.succeeded:
            raise ModuleError(f"{skill.name} ended {getattr(run.state, 'name', run.state)} (ErrorID {run.error_id})", EXECUTE)
        return dict(run.results)

    async def let_go(self, aas: str) -> None:
        held = self.held.pop(aas, None)
        if held is not None:
            await held.close()
