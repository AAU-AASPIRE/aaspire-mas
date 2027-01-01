"""The planar table's transport agent (mas-framework.md 5.8; plan-mas-demo.md, section 3): one for the
table, a resource like the others. It offers **Transporting** (``cap/Transporting/<name>``); its shuttles
are its means and the units' carriers.

A product agent asks it as it asks a module:

| Message | From the product agent | The transport agent |
| --- | --- | --- |
| quote (``queryRef``) | Transporting from a dock to another | **Ready** with the travel time (the route graph's, with slack) and the earliest pickup; **Unavailable** with no shuttle in service |
| call for proposals (binding) | the leg due: to a dock (``To``: its agent), to a waiting place (``wait``) or off the line (``Outfeed``), with the dock's booked start and the unit's priority | a **proposal** naming the unit's shuttle (a free one on its first leg, the one nearest the Infeed's dock); a **refusal**: no shuttle free (busy: ask again), the unit's shuttle out of service, the dock blocked |
| accept | | the shuttle sets off (from the dock it was held at, if any), routed among the others by priority; **informConfirm** when it is docked at the dock (or waiting: with where it waits, X, Y, Rz; or unloaded at the Outfeed), **failure** if it cannot get there |
| | ``Landed`` in the call (the unit's process graph lands the shuttle for the step there) | docked, the shuttle is set down on the table, and only then the leg is done; it is lifted again before its next move |
| cancel | the leg under way is not wanted any more (it chose another dock while its shuttle waited) | the shuttle stays where it is, the leg fails |

It quotes the travel times between the docks when asked (a quote for Transporting ``To`` any dock, ``*``:
the answer's ``Travel`` element, ``TableTravel``): each the quickest way in time from one dock to the other,
routed alone on the route graph with its turns (a shortest path, as Dijkstra's) at the speeds of the table's AAS,
with slack by the AAS's formula (``TravelTime``; the factor learned between two docks); a unit costs its plans
with them, asking again once the quote has expired (``TRAVEL_SECONDS``). A unit released
(``Released``) gives its shuttle back. Events: ``ShuttleFault`` (``unit``, ``shuttle``) when a shuttle goes
out of service, ``DockBlocked`` when one stands on a dock for good (``blocked=False`` when it
is back in service: the dock is free again).

A shuttle holds its unit at a dock from docking until its unit's next leg is accepted: the unit's
step there happens in between. The Infeed and the Outfeed are such docks where a resource agent stands
at them (the robot's that loads and unloads: ``docks`` names it): a unit books its loading and its
unloading there like any step, and its first leg goes to the Infeed's dock, its last to the Outfeed's (the
unit released there, its shuttle goes home). Where none stands, the transport agent loads (``load_s``) on
a unit's first leg and unloads (``unload_s``) on a leg to ``Outfeed`` itself, as before 7 Dec. The table itself is behind a ``TablePort`` (``planar_port.py``): planar's
library in this process, on its simulated driver or Planar Motor's PMC.

**The line's orders** (``aaspire_mas.gateway``), as a resource agent takes them for its module: the table has
a PackML state of the agent's (Execute, Stopped, Aborted) and the line's unit mode, published with them on
``resource/<name>/state``. ``stop module`` (the line stopped, no unit left): Stopped once no leg is under way;
``abort``: Aborted; ``recover`` (the line's reset): Execute again, in Production only; ``set mode``: the mode,
while Stopped; ``back in service`` (``shuttle``: a person cleared it): the PMC asked to recover it (refused while the PMC does
not detect it on the table), and read fine it takes legs again after ``hands_off`` seconds; ``to service`` (``shuttle``): once
it carries no unit it goes to the table's place for service (the line's service point) and is out of service there, for
a person to take off, until ``back in service`` (which also calls it back on its way). A unit released that no module
took off its shuttle (given up, in quarantine) is still on it: the shuttle waits at a waiting place, counted among those
out (``to_clear``), and takes no other unit until a person has cleared it: ``back in service`` too. Out of Execute or outside Production it quotes Unavailable and refuses every leg. On an abort
each shuttle finishes the straight move it is in and stands there; none is sent on until ``recover`` (the emergency
stop is what stops at once).
"""
from __future__ import annotations

import asyncio
from collections import deque
import json
import math
from typing import Protocol

from aaspire_mas import Agent, Cyclic, Periodic
from aaspire_mas.agent import NOTHING
from aaspire_mas.message import I40Message
from aaspire_mas.protocols import bidding as b
from aaspire_mas.protocols import quotes
from aaspire_mas.protocols.cnp import Awards, Calls, serve_calls, serve_work, under_way
from aaspire_mas.protocols.events import OFF_SHUTTLE, RELEASED, Events
from aaspire_mas.protocols.modules import (ABORT, LINE_HALTED, PRODUCTION, RECOVER, SET_MODE, STOP_MODULE, UNIT_MODES,
                                           kept_line)
from aaspire_mas.protocols.planning import timing_of
from aaspire_mas.protocols.quotes import CANNOT_DO, QUOTE, QUOTING, READY, REQUEST, UNAVAILABLE, Quote
from aaspire_mas.protocols.travel import ANY_DOCK, TravelLearning, travel_element

from .resource import required_of

TRANSPORTING = "Transporting"
SHUTTLE_FAULT = "ShuttleFault"        # a unit's shuttle is out of service: its unit cannot go on
DOCK_BLOCKED = "DockBlocked"    # a shuttle out of service stands on a dock: no one can dock there;
                                      # blocked=False: free again (the shuttle back in service)
TO_SERVICE = "to service"             # a person's order: {"shuttle": 2} to where it is taken off the table
BACK_IN_SERVICE = "back in service"   # a person's order: {"shuttle": 2} cleared, to take legs again
LEG_HELD_UP = "LegHeldUp"             # a unit's shuttle waits to get into the dock of its leg (its dock taken);
                                      # held=False: it moves on again
INFEED, OUTFEED, WAIT = "Infeed", "Outfeed", "wait"
QUOTE_SECONDS = 60.0
TRAVEL_SECONDS = 10.0             # how long the travel times quoted hold (they change as it learns)
DECISION_SECONDS = 60.0
PERIOD_S = 0.02                   # between two looks at the table (a read of Planar Motor's controller takes 16 ms)
AT_WORK_SECONDS = 0.5             # between two looks at a module still at work on a unit that was released
RESUME_SECONDS = 10.0             # how long a recovery waits for the shuttles to stand


class TablePort(Protocol):
    """What the transport agent needs of the table (times in the agent's clock, seconds)."""
    shuttles: list[int]

    def start(self, now: float) -> None: ...                                     # pragma: no cover

    def submit(self, shuttle: int, priority: tuple, legs: list[tuple], end: str | None, now: float) -> list[tuple]:
        """legs: (key, dock, earliest, duration, hold); the shuttle's (dock, arrive, start, end)."""

    def reroute(self, shuttle: int, legs: list[tuple], end: str | None, now: float) -> list[tuple]: ...  # pragma: no cover

    def go(self, shuttle: int, now: float) -> None: ...                          # pragma: no cover

    def set_down(self, shuttle: int, landed: bool) -> None:
        """Whether the shuttle is set down on the table at the dock of its leg, before it has arrived there."""

    def tick(self, now: float) -> list[tuple]:
        """Move the shuttles on; what happened since: (time, shuttle, what, dock)."""

    def idle(self, shuttle: int) -> bool: ...                                    # pragma: no cover

    def queue_rank(self, shuttle: int) -> int: ...                               # pragma: no cover

    def settling(self, shuttle: int) -> bool:
        """Nothing left to do, but still moving up the end dock's queue (ranked where it is going)."""
        return False

    def travel(self) -> list[dict]: ...                                          # pragma: no cover


class LegFailed(Exception):
    pass


def _values(elements: list[dict]) -> dict:
    return {e.get("idShort"): e.get("value") for e in elements if e.get("modelType") == "Property"}


def _reason(why: str, busy: bool = False) -> list[dict]:
    found = [{"modelType": "MultiLanguageProperty", "idShort": "Reason", "value": [{"language": "en", "text": why}]}]
    if busy:
        found.append({"modelType": "Property", "idShort": "Busy", "valueType": "xs:boolean", "value": "true"})
    return found


def _prop(name: str, value) -> dict:
    kind = "xs:double" if isinstance(value, float) else "xs:integer" if isinstance(value, int) else "xs:string"
    return {"modelType": "Property", "idShort": name, "valueType": kind, "value": str(value)}


class TransportAgent(Agent):
    kind = "transport"
    protocols = ((b.BIDDING, b.PROVIDER), (QUOTING, quotes.PROVIDER))
    controls = Agent.controls + (ABORT, RECOVER, STOP_MODULE, SET_MODE, TO_SERVICE, BACK_IN_SERVICE)
    stop_seconds = 120.0                             # how long a stop waits for the legs under way

    def __init__(self, address: str, port: TablePort, docks: dict[str, str], load_s: float = 2.0,
                 unload_s: float = 2.0, period: float = PERIOD_S, threaded: bool = False, previous=None, runtime=None,
                 learning: TravelLearning | None = None, learned: str | None = None, hands_off: float = 0.0):
        """``docks``: resource agent -> the table's dock it stands at. ``threaded``: the table on a
        thread of its own, one call at a time (on the wall clock: a plan that takes seconds must not stop
        the agents' clock; in simulated time not, its clock would run on meanwhile). ``learning``: its
        travel times learned from its own legs (``TravelLearning``; None: the table's fixed slack), saved to
        ``learned`` after each change. ``hands_off``: seconds a shuttle back in service stays where it is before
        it takes a leg (the person who put it back takes their hands away)."""
        super().__init__(address, runtime)
        self.threaded = threaded
        self._lock = asyncio.Lock()
        self._choosing = asyncio.Lock()              # a shuttle chosen and promised in one go (calls overlap)
        self.port, self.docks, self.period = port, dict(docks), period
        self.agents = {s: a for a, s in self.docks.items()}
        self.load_s, self.unload_s = load_s, unload_s
        self.units: dict[str, int] = {}              # unit -> its shuttle
        self.loaded: set[str] = set()                # units through the Infeed
        self.loaded_at: dict[str, float] = {}        # when each was loaded (it left the Infeed: open from then)
        self.first_start: dict[str, float] = {}      # not loaded yet: its first dock's booked start
        self.unloading: set[str] = set()             # units on a leg to ``Outfeed``: unloaded by it (none there)
        self.performing: dict[str, tuple[I40Message, str]] = {}   # unit: (its leg's accept, dock)
        self.held: set[str] = set()                                       # units whose shuttle is held up (said)
        self._resume: dict[str, tuple[I40Message, str, str]] = {}
        if previous is not None:                     # restarted after a crash: what it carried, it carries still
            self.units, self.loaded, self.loaded_at = previous.units, previous.loaded, previous.loaded_at
            self.unloading = previous.unloading
            self._resume = dict(previous.performing)  # the legs under way: answered when they end
        self.proposed: dict[str, tuple[str, int, float, dict]] = {}   # by conversation: (unit, shuttle, until, the call)
        self.legs: dict[str, tuple[str, asyncio.Future]] = {}    # unit: (the dock its leg goes to, its end)
        self.out: set[int] = set()                   # shuttles out of service
        self.serving: set[int] = set()               # to the place for service, once they carry no unit
        self.served: set[int] = set()                # out of service there, for a person to take off
        self.to_clear: dict[int, str] = {}           # shuttles with a released unit still on them, for a person: the unit
        self.docked_once: set[str] = set()           # units whose shuttle has been at a dock
        self.letting_go: dict[int, bool] = {}        # shuttles whose unit was released, until the table has let them go
                                                     # (its unit still on it: to a waiting place, else home)
        self._letting = asyncio.Lock()
        self._let_go_at = 0.0                        # when to look again (a module still at work on one of them)
        self.aborts = 0                              # how often the table was aborted (an order under way sees it)
        self._seen: deque[tuple] = deque()           # what the table saw, not told yet
        self.hands_off = hands_off
        self.resting: dict[int, float] = {}          # back in service: still until then (the person's hands)
        self.blocked: set[str] = set()               # docks blocked for good
        self.events = Events(self)
        self.context.update(resource=address)
        self.learning, self.learned = learning, learned
        self.table_state, self.unit_mode = "Execute", PRODUCTION     # the line's orders (see the description)
        self.trouble: str | None = None                    # why the table's last tick failed (None: it did not)
        if previous is not None:                                      # restarted: as the line had left it
            self.table_state = getattr(previous, "table_state", self.table_state)
            self.unit_mode = getattr(previous, "unit_mode", self.unit_mode)
            for kept in ("out", "serving", "served", "blocked", "resting", "to_clear", "docked_once", "letting_go",
                         "_seen"):                                    # (the table has them so still)
                setattr(self, kept, getattr(previous, kept, getattr(self, kept)))
        self.on_layout = None                              # told once a new route layout is taken (or not): ``lay_out``
        self.last_dock: dict[str, str | None] = {}     # unit -> the dock its shuttle left (its leg's start)
        self.was_held: set[str] = set()                    # units held up on their leg under way
        if learning is not None and hasattr(port, "factors"):
            port.factors.update(learning.factors())

    def key(self) -> str:
        return f"cap/{TRANSPORTING}/{self.address}"

    @property
    def loads(self) -> bool:
        """Whether it loads the units itself: no resource agent stands at the Infeed."""
        return INFEED not in self.agents

    def describe(self) -> dict:
        return {"offers": [TRANSPORTING], "shuttles": self.port.shuttles, "units": self.units,
                "docks": self.docks, "out": sorted(self.out | set(self.to_clear))}

    async def prepare(self) -> None:
        self.port.start(self.clock.now())

    async def setup(self) -> None:
        for behaviour in (Calls(), Awards(), Tick(self.period), Released()):
            self.add_behaviour(behaviour)
        await serve_calls(self, self.key())
        await serve_work(self)
        # (with those kept from before: units released while it was away; one it does not carry is passed over)
        self._released = await self.events.subscribe(RELEASED, OFF_SHUTTLE, history=True)
        self.publishes(f"events/{SHUTTLE_FAULT}/{self.address}", f"events/{DOCK_BLOCKED}/{self.address}",
                       f"events/{LEG_HELD_UP}/{self.address}")
        line = await kept_line(self)                      # started while the line is stopped or not in Production
        if line.get("mode") in UNIT_MODES:
            self.unit_mode = line["mode"]
        if line.get("state") in LINE_HALTED:
            self.table_state = line["state"]
        if self.table_state == "Aborted":                 # (aborted while it was away: the table was not told)
            await self._abort_table()
        await self.publish_state()
        for unit, (accept, dock) in self._resume.items():   # the table carries them on meanwhile
            self.spawn(self._answer_when_there(unit, accept, dock), f"leg of {unit}")
        self._resume = {}

    async def lay_out(self, spec: dict) -> None:
        """The docks stand elsewhere now: the table takes this route layout as soon as it can (the port's
        ``lay_out``); ``on_layout(taken, why)`` then."""
        await self._table(self.port.lay_out, spec)

    async def _laid_out(self, taken: bool, why: str) -> None:
        self.trace("table", event="laid out" if taken else "layout refused", detail=why)
        if taken:
            moved = {s for s in why.split(", ") if s}
            if self.learning is not None:                 # learned of the way to where it stood
                self.learning.samples = {k: v for k, v in self.learning.samples.items() if not moved & set(k)}
            for unit, (dock, _) in list(self.legs.items()):
                if dock != WAIT and dock not in self.port.graph.docks:
                    self._end(unit, error=f"{self.agents.get(dock, dock)} is no longer on the table")
            if self.serving and getattr(self.port, "service", None) is None:       # no place for it any more
                for shuttle in self.serving & set(self.to_clear):
                    await self._park(shuttle)
                self.serving.clear()
                await self.publish_state()
        if self.on_layout is not None:
            self.on_layout(taken, why)

    async def _table(self, call, *args):
        """A call on the table: here, or on its thread (one at a time)."""
        if not self.threaded:
            return call(*args)
        async with self._lock:
            return await asyncio.to_thread(call, *args)

    def _owner(self, shuttle: int) -> str | None:
        return next((u for u, s in self.units.items() if s == shuttle), None)

    def _dock(self, to: str) -> str:
        if to in (OUTFEED, WAIT, INFEED):
            return to
        dock = self.docks.get(to)
        if dock is None:
            raise LegFailed(f"{to} is at no dock of the table")
        return dock

    # Quotes ------------------------------------------------------------------------------

    async def answer(self, message: I40Message) -> I40Message | None:
        """A quote request (served under its key beside the calls)."""
        if message.type != REQUEST:
            return message.answer(b.NOT_UNDERSTOOD, [], quotes.PROVIDER)
        values, now = _values(message.elements), self.clock.now()
        in_service = [s for s in self.port.shuttles if s not in self.out | self.serving - set(self.units.values())]
        if required_of(message.elements) != TRANSPORTING:          # asked of every resource: not for it
            quote = Quote(CANNOT_DO, self.address, self.address, valid_until=now + QUOTE_SECONDS,
                          reasons=[f"{self.address} offers {TRANSPORTING} only"])
        elif (why := self.out_of_production()) or not in_service:
            quote = Quote(UNAVAILABLE, self.address, self.address, valid_until=now + QUOTE_SECONDS,
                          reasons=[why or "no shuttle in service"])
        elif str(values.get("To") or "") == ANY_DOCK:                 # every leg's time, for a unit's plans
            quote = Quote(READY, self.address, self.address, valid_until=now + TRAVEL_SECONDS)
            quote.skill = TRANSPORTING
            legs = await self._table(self.port.travel)
            return message.answer(QUOTE, [quote.element(), travel_element(legs)], quotes.PROVIDER)
        else:
            after, _, _ = timing_of(message.elements)
            times = {(t["fromDock"], t["toDock"]): t["seconds"] for t in await self._table(self.port.travel)}
            frm, to = str(values.get("From") or INFEED), str(values.get("To") or "")
            seconds = times.get((self.docks.get(frm, frm), self.docks.get(to, to)), 5.0)
            quote = Quote(READY, self.address, self.address, valid_until=now + QUOTE_SECONDS)
            quote.skill, quote.duration, quote.earliest = TRANSPORTING, seconds, max(after, now)
            unit = str(message.context.get("unit") or message.sender)
            if self.docks.get(to, to) == INFEED and unit not in self.units:   # on no shuttle yet: picked up
                pickup = await self._pickup()
                if pickup is not None:
                    quote.duration, quote.earliest = 0.0, max(after, now + pickup)
        return message.answer(QUOTE, [quote.element()], quotes.PROVIDER)

    # The contract net ---------------------------------------------------------------------------------

    async def propose(self, call: I40Message) -> I40Message | None:
        if b.expired(call, self.clock.now()):
            return None
        if required_of(call.elements) != TRANSPORTING:              # asked of every resource: not for it
            return call.answer(b.REFUSE, _reason(f"{self.address} offers {TRANSPORTING} only"), b.PROVIDER)
        if why := self.out_of_production():              # (its controller away a moment: asked again, not planned again)
            return call.answer(b.REFUSE, _reason(why, busy=bool(self.trouble)), b.PROVIDER)
        values = _values(call.elements)
        unit = str(call.context.get("unit") or call.sender)
        to = str(values.get("To") or "")
        try:
            dock = self._dock(to)
        except LegFailed as e:
            return call.answer(b.REFUSE, _reason(str(e)), b.PROVIDER)
        if dock in self.blocked:
            return call.answer(b.REFUSE, _reason(f"{to} is blocked (a shuttle out of service on its dock)"), b.PROVIDER)
        shuttle = self.units.get(unit)
        if shuttle is not None and shuttle in self.out:
            return call.answer(b.REFUSE, _reason(f"its shuttle {shuttle} is out of service"), b.PROVIDER)
        if shuttle is not None and shuttle in self._resting():
            return call.answer(b.REFUSE, _reason(f"its shuttle {shuttle} is just back in service: hands off until "
                                                 f"{self.resting[shuttle]:.0f}", busy=True), b.PROVIDER)
        if shuttle is None and dock == OUTFEED:     # never loaded: nothing to carry off
            return call.answer(b.REFUSE, _reason("it is on no shuttle"), b.PROVIDER)
        if shuttle is not None and (module := await self._at_work(shuttle)):
            return call.answer(b.REFUSE, _reason(f"{module} is still at work on it", busy=True), b.PROVIDER)
        async with self._choosing:
            # Chosen and promised (proposed) in one go: on the wall clock the table answers on its thread,
            # and another call coming meanwhile must not be given the same free shuttle.
            if shuttle is None:
                shuttle = await self._free_shuttle(unit)
                if shuttle is None:
                    return call.answer(b.REFUSE, _reason("no shuttle free", busy=True), b.PROVIDER)
            self.proposed[call.conversation] = (unit, shuttle, self.clock.now() + DECISION_SECONDS, values)
        return call.answer(b.PROPOSAL, [{"modelType": "SubmodelElementCollection", "idShort": "Offer", "value": [
            _prop("Resource", self.address), _prop("Skill", TRANSPORTING), _prop("Shuttle", int(shuttle)),
            _prop("To", to)]}], b.PROVIDER)

    # The line's orders -------------------------------------------------------------------------------

    def out_of_production(self) -> str | None:
        """Why it takes no leg now (the table not in Execute, the line not in Production); None: it does."""
        if self.table_state != "Execute":
            return f"the table is {self.table_state}"
        if self.trouble:
            return f"the table does not run: {self.trouble}"
        if self.unit_mode != PRODUCTION:
            return f"the line is in {self.unit_mode}"
        return None

    async def publish_state(self) -> None:
        state = {"resource": self.address, "kind": self.kind, "available": self.out_of_production() is None,
                 "module": self.table_state, "mode": self.unit_mode, "shuttles": len(self.port.shuttles),
                 "out": sorted(self.out | set(self.to_clear)), "resting": sorted(self._resting()), "units": dict(self.units),
                 "to_clear": sorted(self.to_clear),
                 "to_service": sorted(self.serving), "at_service": sorted(self.served),
                 "service": getattr(self.port, "service", None) is not None,
                 "time": self.clock.now()}
        await self.runtime.transport.publish(f"resource/{self.address}/state", json.dumps(state).encode(),
                                             keep=True, history=1)

    async def control(self, action: str, arguments: dict) -> str | None:
        if action == STOP_MODULE:
            for _ in range(int(self.stop_seconds)):
                if not self.legs:
                    break
                await self.clock.sleep(1.0)
            if self.legs:
                return f"legs under way after {self.stop_seconds:.0f} s: {', '.join(sorted(self.legs))}"
            if self.table_state == "Aborted":                 # aborted while the legs ended: Aborted it stays
                return "the line aborted while the table was stopped"
            self.table_state = "Stopped"
        elif action == ABORT:
            await self._abort_table()
        elif action == RECOVER:
            if self.unit_mode != PRODUCTION:
                return f"the line is in {self.unit_mode}: the table takes legs again only in Production"
            aborts = self.aborts
            why = await self._sent_on()
            if self.aborts != aborts:
                return "the line aborted while the table was put back to work"
            if why:
                return why
            self.table_state = "Execute"
        elif action == SET_MODE:
            mode = str(arguments.get("mode", ""))
            if mode not in UNIT_MODES:
                return f"no unit mode {mode!r}: {', '.join(UNIT_MODES)}"
            if self.table_state not in ("Stopped", "Aborted"):
                return f"the table changes mode only while Stopped, not {self.table_state}"
            self.unit_mode = mode
        elif action == TO_SERVICE:
            return await self._to_service(arguments)
        elif action == BACK_IN_SERVICE:
            return await self._back(arguments)
        else:
            return await super().control(action, arguments)
        self.trace("module", event=action, state=self.table_state, mode=self.unit_mode)
        await self.publish_state()
        await self._announce(self.lifecycle)
        return None

    async def _abort_table(self) -> None:
        """The table aborted: no leg taken from here on, whatever its driver does next; the shuttles sent
        nowhere any more, the legs under way ended."""
        self.table_state = "Aborted"
        self.aborts += 1
        self.proposed.clear()
        try:
            if hasattr(self.port, "abort"):
                await self._table(self.port.abort, self.clock.now())
        finally:
            for unit in list(self.legs):
                self._end(unit, error="the line aborted: its shuttle stands where its move ended")

    async def _sent_on(self) -> str | None:
        """The table after an abort sending its shuttles on again, once they stand; None, or why not."""
        if not hasattr(self.port, "resume"):
            return None
        for _ in range(int(RESUME_SECONDS * 2)):
            why = await self._table(self.port.resume, self.clock.now())
            if why is None:
                return None
            await self.clock.sleep(0.5)
        return why

    async def _to_service(self, arguments: dict) -> str | None:
        """A shuttle to the place for service (``to service``): why not, or None. One that carries a unit goes once the
        unit is off it; until then it is given no other."""
        try:
            shuttle = int(arguments.get("shuttle"))
        except (TypeError, ValueError):
            return f"which shuttle? {arguments.get('shuttle')!r}"
        if shuttle not in self.port.shuttles:
            return f"no shuttle {shuttle} on the table"
        if shuttle in self.out:
            return f"shuttle {shuttle} is out of service already"
        if shuttle in self.serving:
            return f"shuttle {shuttle} is on its way to the service place already"
        if getattr(self.port, "service", None) is None:
            return "the table has no place for service: the line's AAS gives no service point, or no free place is near it"
        if self.table_state == "Aborted":
            return "the table is Aborted: no shuttle moves before the line's reset"
        self.serving.add(shuttle)
        self.trace("table", event="to service", shuttle=shuttle, unit=self._owner(shuttle))
        await self.publish_state()
        return None

    async def _empty_to_service(self) -> None:
        """The shuttles ordered to service that carry no unit, and are promised to none, sent there."""
        promised = {p[1] for p in self.proposed.values()} | set(self.units.values()) | set(self.letting_go)
        for shuttle in self.serving - promised - self.port.serving:
            if shuttle in self.to_clear:                      # it waits where it is until the place is free
                if self.served or self.port.serving:
                    continue
                await self._table(self.port.reroute, shuttle, [], INFEED, self.clock.now())
            await self._table(self.port.serve, shuttle)

    async def _park(self, shuttle: int) -> None:
        """To a waiting place, off the docks' way, and there until it is sent elsewhere."""
        await self._table(self.port.go, shuttle, self.clock.now())
        await self._table(self.port.reroute, shuttle, [(f"clear:{shuttle}", WAIT, 0.0, 0.0, False)], INFEED,
                          self.clock.now())

    async def _back(self, arguments: dict) -> str | None:
        """A shuttle out of service back in service (``back in service``), or called back on its way to the place for
        service: why not, or None."""
        try:
            shuttle = int(arguments.get("shuttle"))
        except (TypeError, ValueError):
            return f"which shuttle? {arguments.get('shuttle')!r}"
        if shuttle in self.serving:
            self.serving.discard(shuttle)
            await self._table(self.port.unserve, shuttle)
            if shuttle in self.to_clear:                      # not to the place for service: still to be cleared
                await self._park(shuttle)
            self.trace("table", event="back", shuttle=shuttle, hands_off=0.0)
            await self.publish_state()
            return None
        if shuttle in self.to_clear and shuttle not in self.out:       # a person took its unit off
            if shuttle in self.letting_go:                    # still at the dock where its unit was released
                module = await self._at_work(shuttle)
                if module and module in await self.runtime.transport.alive_names() \
                        and not (await self._state_of(module) or {}).get("unconfirmed"):    # (that a person says)
                    return f"{module} is still at work on shuttle {shuttle}"
                await self._park(shuttle)                     # (nobody there to say it is done: the person has looked)
                self.letting_go.pop(shuttle, None)
                return f"shuttle {shuttle} goes to a waiting place now: clear it once it stands there"
            if why := await self._table(self.port.cleared, shuttle, self.clock.now(), self.hands_off):
                return why
            unit = self.to_clear.pop(shuttle)
            if self.hands_off > 0:
                self.resting[shuttle] = self.clock.now() + self.hands_off
            self.trace("table", event="cleared", shuttle=shuttle, unit=unit, hands_off=self.hands_off)
            await self.publish_state()
            return None
        if shuttle not in self.out:
            return f"shuttle {shuttle} is not out of service"
        back = getattr(self.port, "back", None)
        if back is None:
            return "this table cannot take a shuttle back in service"
        why, freed = await self._table(back, shuttle, self.clock.now(), self.hands_off)
        if why:
            return why
        self.out.discard(shuttle)
        self.served.discard(shuttle)
        self.to_clear.pop(shuttle, None)
        if self.hands_off > 0:
            self.resting[shuttle] = self.clock.now() + self.hands_off
        self.trace("table", event="back", shuttle=shuttle, hands_off=self.hands_off)
        for dock in freed:
            self.blocked.discard(dock)
            self.trace("table", event="unblocked", shuttle=shuttle, dock=dock)
            if dock in self.agents:
                await self.events.publish(DOCK_BLOCKED, agent=self.agents[dock], dock=dock,
                                          shuttle=shuttle, blocked=False)
        await self.publish_state()
        return None

    def _taken(self) -> set[int]:
        """The shuttles nobody else may have: proposed (until its decision is due: a unit that crashed or never
        decided gives its shuttle back), carrying a unit, out of service or on its way to service."""
        now = self.clock.now()
        for conversation in [c for c, p in self.proposed.items() if p[2] < now]:
            unit, shuttle = self.proposed.pop(conversation)[:2]
            self.trace("decision", what="proposal lapsed", chosen=str(shuttle), unit=unit)
        return ({p[1] for p in self.proposed.values()} | set(self.units.values()) | self.out | self.serving
                | set(self.to_clear) | set(self.letting_go) | self._resting())

    def _resting(self) -> set[int]:
        """The shuttles back in service whose hands-off time has not passed: they take no leg yet."""
        now = self.clock.now()
        for shuttle in [s for s, until in self.resting.items() if until <= now]:
            del self.resting[shuttle]
        return set(self.resting)

    async def _pickup(self) -> float | None:
        """For a unit on no shuttle yet: in how many seconds a shuttle can be on the Infeed's dock for it, the
        soonest of those nobody has: 0 for one standing on the dock, else its way there alone from where it is
        (one in the queue, or on its way home from the Outfeed). None: every shuttle is someone's."""
        taken = self._taken()
        free = [s for s in self.port.shuttles if s not in taken]
        if not free:
            return None
        idle = await self._table(lambda: {s: self.port.idle(s) for s in free})
        ranks = await self._table(lambda: {s: self.port.queue_rank(s) for s in free})
        if any(idle[s] and ranks[s] == 0 for s in free):
            return 0.0
        travel_from = getattr(self.port, "travel_from", None)
        if travel_from is None:
            return None
        found = [t[INFEED] for s in free if INFEED in (t := await self._table(travel_from, s))]
        return min(found) if found else None

    async def _free_shuttle(self, unit: str) -> int | None:
        """A shuttle for a unit's first leg: empty, in service, nearest the Infeed's dock (taken now, so
        that two units asking at once do not get the same one). The queue goes in its order: one still moving
        up it (home) counts by the place it is going to, and is as free as one standing there; none further
        back is given before it, which would have to pass it. Refused (busy: the unit asks again) only when
        none is empty."""
        taken = self._taken()
        idle = await self._table(lambda: {s: self.port.idle(s) for s in self.port.shuttles})
        settling = await self._table(lambda: {s: getattr(self.port, "settling", lambda _: False)(s)
                                              for s in self.port.shuttles})
        ranks = await self._table(lambda: {s: self.port.queue_rank(s) for s in self.port.shuttles})
        free = [s for s in self.port.shuttles if s not in taken and (idle[s] or settling[s])]
        if not free:
            return None
        chosen = min(free, key=ranks.get)
        self.decide("shuttle", chosen, alternatives=free, criteria="free, nearest the Infeed's dock", unit=unit)
        return chosen

    async def rejected(self, decision: I40Message) -> None:
        self.proposed.pop(decision.conversation, None)

    async def perform(self, accept: I40Message) -> list[dict]:
        unit, shuttle, _, values = self.proposed.pop(accept.conversation, ("", None, 0.0, {}))
        if shuttle is None:
            raise LegFailed("the proposal had lapsed")
        if why := self.out_of_production():                  # stopped or aborted since it proposed
            raise LegFailed(why)
        to = str(values.get("To") or "")
        dock = self._dock(to)
        start = float(values.get("Start") or 0.0)
        duration = float(values.get("Duration") or 0.0)
        landed = str(values.get("Landed") or "").lower() == "true"
        priority = str(values.get("Priority") or "")
        priority_key = tuple(json.loads(priority)) if priority else (math.inf,)
        self.units[unit] = shuttle
        if unit not in self.loaded and dock not in (OUTFEED, WAIT):
            self.first_start[unit] = start
        # loading, where no module's agent does it (else the unit's first leg goes to the Infeed's)
        legs = [] if unit in self.loaded or not self.loads or dock == WAIT \
            else [(f"{unit}:infeed", INFEED, 0.0, self.load_s, False)]
        if to == OUTFEED:                                  # off the line, unloaded here (not by a module's agent)
            legs.append((f"{unit}:outfeed", OUTFEED, 0.0, self.unload_s, False))
            self.unloading.add(unit)
        elif dock == WAIT:
            legs.append((f"{unit}:wait", WAIT, 0.0, 0.0, False))
        else:
            legs.append((f"{unit}:{to}", dock, start, duration, True))
        self.performing[unit] = (accept, dock)
        self.was_held.discard(unit)
        ended = self._leg(unit, dock)                      # (before the table is told: an abort meanwhile ends it)

        async def hand_over() -> None:
            await self._table(self.port.go, shuttle, self.clock.now())      # held at a dock: it leaves now
            if not ended.done():
                if hasattr(self.port, "set_down"):
                    await self._table(self.port.set_down, shuttle, landed)
                await self._table(self.port.submit, shuttle, priority_key, legs, INFEED, self.clock.now())
        handing = asyncio.ensure_future(hand_over())
        try:
            await asyncio.shield(handing)
        except asyncio.CancelledError:                     # the agent stopped: handed over all the same, or no leg at all
            await asyncio.wait({handing})
            self.legs.pop(unit, None)
            if handing.exception() is not None:            # (its unit hears that nobody knows of it, and asks again)
                self._no_leg(unit)
            raise                                          # (its next incarnation answers)
        except Exception:                                  # the table did not take it: no leg
            ended.cancel()
            self._no_leg(unit)
            raise
        self.trace("table", event="leg", unit=unit, shuttle=shuttle, to=to, dock=dock, **({"landed": True} if landed else {}))
        return await self._there(unit, dock, ended)

    async def cancelled(self, message: I40Message) -> None:
        """A leg under way its unit no longer wants (it chose another dock while its shuttle waited): stopped."""
        for unit, (accept, _) in list(self.performing.items()):
            if accept.conversation == message.conversation:
                await self._give_back(unit)

    async def _give_back(self, unit: str) -> None:
        """The unit's leg under way stopped, where its shuttle is (not if it has just got there)."""
        target, ended = self.legs.get(unit, (None, None))
        shuttle = self.units.get(unit)
        if ended is None or ended.done() or shuttle is None:
            return
        await self._table(self.port.reroute, shuttle, [], INFEED, self.clock.now())
        self.trace("table", event="given back", shuttle=shuttle, dock=target, unit=unit)
        self._end(unit, error="its unit cancelled the leg (it chose again)")

    def _leg(self, unit: str, dock: str) -> asyncio.Future:
        """The unit has a leg to ``dock`` from now on: its end (``_end``)."""
        ended = asyncio.get_running_loop().create_future()
        self.legs[unit] = (dock, ended)
        return ended

    def _no_leg(self, unit: str) -> None:
        self.legs.pop(unit, None)
        self.performing.pop(unit, None)
        self.unloading.discard(unit)

    async def _there(self, unit: str, dock: str, ended: asyncio.Future) -> list[dict]:
        """Until the unit's leg has ended: its result (raises if it failed)."""
        started = self.clock.now()
        try:
            await ended
        except asyncio.CancelledError:          # the agent stopped (a crash): its next incarnation answers
            self.legs.pop(unit, None)
            raise
        except Exception:
            self._no_leg(unit)
            raise
        self.legs.pop(unit, None)
        self.performing.pop(unit, None)
        await self._learn(unit, dock, self.clock.now() - started)
        shuttle = self.units.get(unit)
        if unit in self.unloading:                                   # unloaded: the shuttle goes home
            self.unloading.discard(unit)
            self.units.pop(unit, None)
            self.loaded.discard(unit)
            self.docked_once.discard(unit)
        where = []
        pose = getattr(self.port, "pose", None)
        if dock == WAIT and shuttle is not None and pose is not None:     # at a waiting place: where it is
            found = await self._table(pose, shuttle)
            if found is not None:
                where = [_prop(k, round(float(v), 1)) for k, v in zip(("X", "Y", "Rz"), found)]
        return [{"modelType": "SubmodelElementCollection", "idShort": "Result", "value": [
            _prop("Shuttle", int(shuttle) if shuttle is not None else -1), _prop("Dock", dock),
            _prop("Seconds", round(self.clock.now() - started, 3)), *where]}]

    async def _learn(self, unit: str, dock: str, took: float) -> None:
        """A leg from one dock to another, not held up on its way: counted for that pair's travel time
        (``TravelLearning``); quoted with the new factor once it has changed."""
        frm, self.last_dock[unit] = self.last_dock.get(unit), (dock if dock not in (WAIT, OUTFEED) else None)
        if self.learning is None or not hasattr(self.port, "factors") or frm is None or frm == dock                 or unit in self.was_held:
            return
        route = (await self._table(self.port.route_seconds)).get((frm, dock), 0.0)
        before = self.port.factor(frm, dock)
        found = self.learning.observe(frm, dock, route, took)
        self.trace("table", event="travel", unit=unit, frm=frm, dock=dock, took=round(took, 3),
                   route=round(route, 3), counted=found is not None, factor=round(found or before, 3))
        if found is None or abs(found - before) < 0.02:
            return
        self.port.factors[(frm, dock)] = found
        if self.learned:
            self.learning.save(self.learned)

    async def _answer_when_there(self, unit: str, accept: I40Message, dock: str) -> None:
        """A leg its last incarnation accepted: answered on the same conversation when it ends."""
        self.performing[unit] = (accept, dock)
        under_way(self).add(accept.conversation)
        try:
            answer = accept.answer(b.DONE, await self._there(unit, dock, self._leg(unit, dock)), b.PROVIDER)
        except Exception as e:  # noqa: BLE001 (the unit is told why)
            answer = accept.answer(b.FAILED, _reason(f"{type(e).__name__}: {e}"), b.PROVIDER)
        try:
            await self.send(answer)
        finally:
            under_way(self).discard(accept.conversation)

    def _end(self, unit: str | None, dock: str | None = None, error: str | None = None) -> None:
        """A unit's leg ended: there (its dock reached), or failed."""
        if unit is None or unit not in self.legs:
            return
        target, ended = self.legs[unit]
        if ended.done():
            return
        if error is not None:
            ended.set_exception(LegFailed(error))
        elif dock == target:
            ended.set_result(dock)

    # the table moving ---------------------------------------------------------------------------------

    async def tick(self) -> None:
        if self.threaded and self._lock.locked():
            return                                        # the table busy (a plan): this tick passed over
        self._seen.extend(await self._table(self.port.tick, self.clock.now()))
        while self._seen:                                 # (one that cannot be told stops the tick, not the others)
            when, shuttle, what, dock = self._seen.popleft()
            unit = self._owner(shuttle)
            if what in ("laid out", "layout refused"):
                await self._laid_out(what == "laid out", str(dock))
            elif what == "arrived":
                if unit is not None and dock != WAIT:
                    self.docked_once.add(unit)
                self.trace("table", event="docked", shuttle=shuttle, dock=dock, unit=unit)
                if dock != OUTFEED or unit not in self.unloading:     # (unloaded by it: once it has left)
                    self._end(unit, dock)
            elif what == "left":
                if dock == INFEED and unit is not None:
                    self.loaded.add(unit)
                    self.first_start.pop(unit, None)
                    self.loaded_at.setdefault(unit, when)
                if dock == OUTFEED:
                    self._end(unit, OUTFEED)                  # unloaded
                self.trace("table", event="left", shuttle=shuttle, dock=dock, unit=unit)
            elif what == "blocked":
                self.blocked.add(dock)
                self.trace("table", event="blocked", shuttle=shuttle, dock=dock)
                for other, (target, _) in list(self.legs.items()):
                    if target == dock and self.units.get(other) != shuttle:
                        self._end(other, error=f"{self.agents.get(dock, dock)} is blocked (a shuttle out "
                                               f"of service on its dock)")
                if dock in self.agents:
                    await self.events.publish(DOCK_BLOCKED, agent=self.agents[dock], dock=dock,
                                              shuttle=shuttle)
            elif what == "served":
                self.serving.discard(shuttle)
                self.out.add(shuttle)
                self.served.add(shuttle)
                self.trace("table", event="served", shuttle=shuttle)
                await self.publish_state()
            elif what == "out":
                self.out.add(shuttle)
                self.serving.discard(shuttle)
                self.trace("table", event="out", shuttle=shuttle, detail=str(dock), unit=unit)
                self._end(unit, error=f"its shuttle {shuttle} is out of service ({dock})")
                if unit is not None:
                    await self.events.publish(SHUTTLE_FAULT, unit=unit, shuttle=shuttle, detail=str(dock))
            elif what in ("late", "planned", "unplanned", "fault", "refused", "stopped", "abandoned", "landed", "levitating"):
                self.trace("table", event=what, shuttle=shuttle, detail=str(dock), unit=unit)
        if self.letting_go and not self._letting.locked() and self.clock.monotonic() >= self._let_go_at:
            await self._let_go()
        if self.serving:
            await self._empty_to_service()
        await self._held_up()
        await self._in_order()

    async def _at_work(self, shuttle: int) -> str | None:
        """The module whose dock this shuttle is held at, while it says (``resource/<agent>/state``) that it is carrying out
        a step, or that one was cut off and the module is not seen at rest yet (its own agent crashed, or lost it), or
        while nothing is known of it: the shuttle stays, whatever its unit wants or has become of it (its agent crashed,
        say: the needle may be down). A module's agent says it is done before the unit is told, or that it is ``clear``:
        its robot has the product off the shuttle and carries it on (``aaspire_mas.protocols.handover``)."""
        held = getattr(self.port, "docked", {}).get(shuttle)
        agent = self.agents.get(held[1][1]) if held else None
        if agent is None:
            return None
        state = await self._state_of(agent)
        if state is None or state.get("unconfirmed"):
            return agent
        return agent if (state.get("busy") or state.get("doing")) and not state.get("clear") else None

    async def _state_of(self, agent: str) -> dict | None:
        """What a module's agent said last of its module; None: not known."""
        try:
            kept = await self.runtime.transport.latest(f"resource/{agent}/state")
            state = json.loads(kept[0].payload) if kept else None
        except (ValueError, OSError, RuntimeError) as e:
            self.trace("error", where="at work", error=f"{agent}'s state was not read: {type(e).__name__}: {e}")
            return None
        return state if isinstance(state, dict) else None

    async def _let_go(self) -> None:
        """The shuttles whose unit was released sent off; one a module is still at work on, or that the table does not take
        now, again at a later tick."""
        async with self._letting:
            for shuttle, on_it in list(self.letting_go.items()):
                if shuttle not in self.out:
                    if await self._at_work(shuttle):
                        self._let_go_at = self.clock.monotonic() + AT_WORK_SECONDS
                        continue
                    if on_it:
                        await self._park(shuttle)
                    else:                                 # held somewhere: let go, home
                        await self._table(self.port.go, shuttle, self.clock.now())
                        await self._table(self.port.reroute, shuttle, [], INFEED, self.clock.now())
                self.letting_go.pop(shuttle, None)

    async def _held_up(self) -> None:
        """A unit's shuttle waiting to get into the dock of its leg (``port.held_up``): said once each time
        (``LegHeldUp``), so that the unit can choose again, and once when it moves on (``held=False``: live,
        3 Dec, a unit chose again on its way, its shuttle long moving, from the times of where it had been
        held). Not for the Outfeed: there is no other."""
        held_up = getattr(self.port, "held_up", None)
        if held_up is None:
            return
        self.held &= set(self.legs)                       # (a leg ended: its unit no longer held)
        shuttles = {unit: self.units.get(unit) for unit in self.legs}
        # every unit's in one call on the table (on its thread: one hop, not one a unit, each waiting its turn)
        docks = await self._table(lambda: {u: held_up(s) if s is not None else None for u, s in shuttles.items()})
        for unit, shuttle in shuttles.items():
            dock = docks[unit]
            if dock in (None, OUTFEED):
                if unit in self.held:
                    self.held.discard(unit)
                    self.trace("table", event="moves on", shuttle=shuttle, unit=unit)
                    await self.events.publish(LEG_HELD_UP, unit=unit, shuttle=shuttle, held=False)
            elif unit not in self.held:
                self.held.add(unit)
                self.was_held.add(unit)
                self.trace("table", event="held up", shuttle=shuttle, dock=dock, unit=unit)
                # with the travel from where its shuttle is now to each dock, for the unit's choice
                times = await self._table(self.port.travel_from, shuttle) if hasattr(self.port, "travel_from") else {}
                await self.events.publish(LEG_HELD_UP, unit=unit, shuttle=shuttle, dock=dock, held=True,
                                          agent=self.agents.get(dock, dock),
                                          times={self.agents.get(s, s): t for s, t in times.items()})

    async def _in_order(self) -> None:
        """The Infeed's queue in the order of the units' plans: of the units waiting there to be loaded
        (their shuttles standing in it, empty, so one as good as another), the one whose first dock is
        booked soonest on the shuttle nearest the dock (the queue goes in its order, so a unit on a shuttle
        further back would keep a free dock waiting). Swapped where not."""
        swappable = getattr(self.port, "swappable", None)
        waiting = {u: s for u, s in self.units.items() if u not in self.loaded and u in self.first_start}
        if len(waiting) < 2 or swappable is None:
            return
        ranks = await self._table(lambda: {u: swappable(s) for u, s in waiting.items()})
        units = [u for u in waiting if ranks[u] is not None]
        if len(units) < 2:
            return
        shuttles = [waiting[u] for u in sorted(units, key=lambda u: (ranks[u], waiting[u]))]
        for u, s in zip(sorted(units, key=lambda u: (self.first_start[u], u)), shuttles):
            mine = self.units[u]
            if mine == s:
                continue
            other = self._owner(s)
            if other is None:                             # released meanwhile: another time
                return
            self.units[u], self.units[other] = s, mine    # (before the table: one released meanwhile has the right one)
            try:
                await self._table(self.port.swap, mine, s)
            except Exception:
                self.units.update({k: v for k, v in ((u, mine), (other, s)) if k in self.units})
                raise
            self.decide("shuttle", s, alternatives=[mine, s], unit=u, swapped_with=other,
                        criteria="the Infeed's queue in the order of the units' booked starts")


class Tick(Periodic):
    matches = NOTHING
    critical = False

    async def run(self) -> None:
        """A tick that fails (the controller away, say) is tried again: the table takes no leg meanwhile."""
        agent: TransportAgent = self.agent
        try:
            await agent.tick()
            trouble = None
        except Exception as e:  # noqa: BLE001 (whatever the table's driver raises)
            trouble = f"{type(e).__name__}: {e}"
        if trouble != agent.trouble:
            agent.trouble = trouble
            agent.trace("table", event="trouble" if trouble else "runs again", detail=trouble)


class Released(Cyclic):
    """A unit released: its shuttle given back, if a module took the unit off it or it was never loaded; else the
    unit is still on it, and the shuttle waits for a person to clear it (``to_clear``). Or a unit off its shuttle
    already, its last step still running (``OffShuttle``): the same, and its release finds nothing more to do."""
    matches = NOTHING
    critical = False

    async def run(self) -> None:
        agent: TransportAgent = self.agent
        event = await agent._released.get()
        if event is None:
            return
        unit = str(event.data.get("unit") or "")
        off = event.kind == OFF_SHUTTLE
        if off and agent.units.get(unit) != event.data.get("shuttle"):
            return
        agent._end(unit, error="its unit was released")   # on its way (its agent gone): the leg ends here
        if unit in agent.units:
            shuttle = agent.units.pop(unit)
            agent.loaded.discard(unit)
            # (at a dock, but no step begun: not loaded yet, where a module's agent does that)
            on_it = (not off and unit in agent.docked_once and not event.data.get("unloaded")
                     and (agent.loads or event.data.get("begun") is not False))
            agent.docked_once.discard(unit)
            agent.letting_go[shuttle] = on_it
            if on_it:
                agent.to_clear[shuttle] = unit
                agent.trace("table", event="to clear", shuttle=shuttle, unit=unit)
            await agent._let_go()
            if on_it:
                await agent.publish_state()
