"""A refill as a job that is bid for (29 Dec 2026; aaspire-internal plan-replenishment.md, decided by the user that day).

Without it a module that runs low calls once and waits for whoever comes (``stock.StockLow``). With it (``Refilled.asks``):

1. **The module looks ahead.** What it has left, at the pace of its last steps, says how long it lasts. Once that is no longer
   than the notice help wants, with a margin, or at the low mark, it calls for proposals (the contract net of the vials'
   steps, ``refill/*``): which stock, and by when it is empty.
2. **Those who can bid** (``Refiller``: a person, a mobile robot): when it can be there, how long the module stands still for
   it, its price, how early it wants to be called the next time (its notice), the lot it brings. One already on its way to the line asks little for one module more.
3. **The module takes the cheapest**: the price, and each second it would stand empty. The price is in the same unit, seconds of
   the module standing still: an intervention at 60 is worth a minute of it. It books the time in its own list, above the open
   vials and below a filled one, so the vials plan around it, and says who comes (``RefillComing``).
4. **The others hear it**, and one that is part empty too (``share``) asks as well: the helper is coming anyway (a can-order).
5. **There**, the helper asks the module to make room (``refilling``): after the step under way, and after a filled, open vial
   about to come, for ``GENTLE_S`` at most; meanwhile the module proposes to no other vial (``helper_first``). The ``refill``
   order ends it, as a person's always has.

Nobody bids, or the one who was to come does not: it calls again after ``again`` s. A person who refills it meanwhile unasked is
as welcome as before: the helper under way is told that it is not needed.

The AAS line's are configured (``--refillers``, a YAML or JSON file, ``load``), each a person: the agent bids for them, and only
they say that a module is refilled (the web UI's stock card)::

    Operator: {reach: 120, service: 20, price: 60}
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import json
from pathlib import Path
import statistics
from typing import Callable

from ..agent import Agent, NOTHING, Cyclic
from ..governance import order
from ..message import I40Message
from . import bidding as b
from .cnp import Awards, Calls, Initiator, serve_calls, serve_work
from .events import Events
from .stock import REFILL, REPLENISH, RESTOCKED, TAKE_AWAY, Stock, Stocked

REFILL_COMING = "RefillComing"
REFILLING = "refilling"                    # the order to make room: arguments {stock, takes}: s
CAPABILITY = {REPLENISH: REPLENISH, TAKE_AWAY: "RemoveMaterial"}     # what is asked for, in the vocabulary's words
STEP = "refill"                            # the step a refill is booked and done as
GENTLE_S = 90.0                            # a filled, open vial goes first, for this long at most
ROOM_S = 180.0                             # how long a helper at the module waits for room
ABOVE_OPEN = json.dumps([0.5])             # its booking's priority: below a filled, open unit (0), above the others


def _prop(name: str, value) -> dict:
    kind = "xs:double" if isinstance(value, float) else "xs:string"
    return {"modelType": "Property", "idShort": name, "valueType": kind, "value": str(value)}


def _values(elements: list[dict]) -> dict:
    return {e.get("idShort"): e.get("value") for e in elements or [] if e.get("modelType") == "Property"}


@dataclass
class Asks:
    """How a module asks for refills."""
    margin: float = 1.5                    # asks once it lasts no longer than this many times the notice help wants
    lead: float = 120.0                    # that notice, until somebody has bid
    share: float = 0.6                     # somebody comes anyway: it asks too when no more than this is left
    ahead: bool = True                     # False: only at the low mark
    again: float = 30.0                    # nobody came: asked again
    answer_seconds: float = 1.0


@dataclass
class Bid:
    message: I40Message
    agent: str
    arrives: float
    seconds: float
    price: float
    notice: float                          # s it takes when it is not at the line already
    lot: str = ""

    def cost(self, empty_at: float) -> float:
        return self.price + max(0.0, self.arrives + self.seconds - empty_at)

    def summary(self, now: float, empty_at: float) -> dict:
        return {"agent": self.agent, "in": round(self.arrives - now, 1), "takes": round(self.seconds, 1), "price": self.price,
                "cost": round(self.cost(empty_at), 1), **({"lot": self.lot} if self.lot else {})}


def bids(proposals: list[I40Message]) -> list[Bid]:
    found = []
    for p in proposals:
        v = _values(next((e.get("value") for e in p.elements if e.get("idShort") == "Refill"), []))
        try:
            found.append(Bid(p, p.sender, float(v["Arrives"]), float(v["Seconds"]), float(v["Price"]),
                             float(v.get("Notice") or 0.0), str(v.get("Lot") or "")))
        except (KeyError, TypeError, ValueError):
            continue
    return found


class Refilled(Stocked):
    """The module's side, for a resource agent with stocks. The agent says when it is at work (``at_work``) and keeps its
    bookings in ``bookings``."""

    asks: Asks | None = None                               # None: it only calls (``StockLow``)

    @property
    def coming(self) -> dict[str, dict]:
        """By stock: who comes to refill it, and when: {"by", "at", "seconds"}."""
        return self.__dict__.setdefault("_coming", {})

    @property
    def refills(self) -> list[dict]:
        """The refills done: {"stock", "by", "t0", "t1"} (how long the module stood still for each)."""
        return self.__dict__.setdefault("_refills", [])

    @property
    def stood_empty(self) -> dict[str, list]:
        """By stock: when it was empty, [from, until or None]."""
        return self.__dict__.setdefault("_stood_empty", {})

    def at_work(self) -> bool:                              # pragma: no cover (overridden)
        raise NotImplementedError

    def hold(self, what: tuple[str, str] | None, until: float = 0.0) -> None:       # pragma: no cover (overridden)
        """The module taken for ``what`` (unit, step) until about ``until``, or free again (None)."""
        raise NotImplementedError

    async def start_asking(self) -> None:
        """In the agent's ``setup``, its counts known: looks ahead from here on."""
        if self.asks is None:
            return
        self._comings = await self.events.subscribe(REFILL_COMING, history=False)
        self.add_behaviour(_Along())
        self.look_ahead()

    # Looking ahead ------------------------------------------------------------------------------------

    def _times(self, stock: Stock) -> deque:
        return self.__dict__.setdefault("_drawn", {}).setdefault(stock.name, deque(maxlen=5))

    def lasts(self, stock: Stock) -> float | None:
        """How long what is left lasts at the pace of the last steps; None while no pace is known."""
        times = list(self._times(stock))
        if len(times) < 3:
            return None
        return stock.left * statistics.median(y - x for x, y in zip(times, times[1:]))

    def runs_low(self, stock: Stock) -> bool:
        if stock.off or stock.left >= stock.capacity:
            return False
        if stock.left <= stock.low:
            return True
        lasts = self.lasts(stock)
        lead = self.__dict__.setdefault("_leads", {}).get(stock.name, self.asks.lead)
        return self.asks.ahead and lasts is not None and lasts <= self.asks.margin * lead

    def look_ahead(self) -> None:
        for stock in self.stocks.values():
            if self.asks is not None and self.runs_low(stock):
                self._ask(stock)

    def _ask(self, stock: Stock) -> None:
        asking = self.__dict__.setdefault("_asking", set())
        if stock.name not in asking:
            asking.add(stock.name)
            self.spawn(self._refilled(stock), f"refill {stock.name}", fresh=True)

    async def stock_taken(self, skill: str) -> None:
        now = self.clock.now()
        for stock in self.stocks.values():
            if stock.draws(skill) and not stock.off:
                self._times(stock).append(now)
        await super().stock_taken(skill)
        for stock in self.stocks.values():
            spans = self.stood_empty.setdefault(stock.name, [])
            if stock.empty and not (spans and spans[-1][1] is None):
                spans.append([self.clock.now(), None])
        self.look_ahead()

    # The call -----------------------------------------------------------------------------------------

    async def _refilled(self, stock: Stock) -> None:
        try:
            while True:
                if await self._call(stock):
                    break
                await self.clock.sleep(self.asks.again)
                if not self.runs_low(stock):
                    break
        finally:
            self.__dict__["_asking"].discard(stock.name)
        self.look_ahead()

    async def _call(self, stock: Stock) -> bool:
        """One round: whether somebody came and refilled it."""
        from ..baby.resource import requirement
        clock, now = self.clock, self.clock.now()
        lasts = self.lasts(stock)
        empty_at = now if stock.empty else now + (lasts if lasts is not None else self.asks.lead)
        elements = [requirement(CAPABILITY[stock.call]), _prop("Module", self.address), _prop("Stock", stock.name),
                    _prop("What", stock.call), _prop("Count", str(stock.capacity - stock.left)), _prop("EmptyAt", float(empty_at))]
        round_ = await Initiator(self).call(elements, key="refill/*", seconds=self.asks.answer_seconds)
        now, offers = clock.now(), bids(round_.proposals)
        if not offers:
            self.trace("plan", event="nobody refills", stock=stock.name, left=stock.left)
            return False
        best = min(offers, key=lambda o: (round(o.cost(empty_at), 6), o.arrives, o.agent))
        self.decide(f"refill of {stock.name}", best.agent, alternatives=[o.summary(now, empty_at) for o in offers],
                    criteria="the least of the price and the seconds it would stand empty", left=stock.left,
                    empty_in=round(empty_at - now, 1))
        self.__dict__.setdefault("_leads", {})[stock.name] = best.notice or best.arrives - now + best.seconds
        await round_.reject(but=best.message)
        if not await round_.accept(best.message):
            return False
        unit = f"{STEP} {stock.name}"
        self.bookings.book(unit, best.agent, STEP, best.arrives, best.seconds, now, ABOVE_OPEN)
        self.coming[stock.name] = {"by": best.agent, "at": best.arrives, "seconds": best.seconds, "round": round_}
        try:
            await self.events.publish(REFILL_COMING, stock=stock.name, by=best.agent, arrives=best.arrives)
            await self.publish_state()
            result = await round_.result(max(900.0, 4 * (best.arrives - now + best.seconds)))
            if result is None or result.type != b.DONE:
                self.trace("plan", event="not refilled", stock=stock.name, by=best.agent)
            return result is not None and result.type == b.DONE or not self.runs_low(stock)
        finally:
            self.coming.pop(stock.name, None)
            self.bookings.drop(unit)
            await self.publish_state()

    def stock_state(self) -> dict:
        found = super().stock_state()
        for name, who in self.coming.items():
            if name in found:
                found[name]["coming"] = {k: who[k] for k in ("by", "at", "seconds")}
        return found

    # At the module ------------------------------------------------------------------------------------

    def _filled_vial_comes(self, seconds: float, unit: str | None = None) -> bool:
        now = self.clock.now()
        return any(k.key[:1] == [0] and k.start < now + seconds and unit in (None, k.unit) for k in self.bookings.live(now))

    def helper_first(self, unit: str) -> bool:
        """Whether somebody at the module, waiting to refill it, goes before this unit."""
        waits = self.__dict__.get("_waits")
        return bool(waits) and not (waits["until"] > self.clock.now() and self._filled_vial_comes(waits["seconds"], unit))

    async def make_room(self, name: str, seconds: float, by: str) -> str | None:
        """The order ``refilling``: the module held for whoever refills it, once it is free; None, or why not."""
        stock = self.stocks.get(name)
        if stock is None:
            return f"no stock {name!r}: {', '.join(self.stocks) or 'none kept'}"
        began = self.clock.now()
        if name in self.coming:                             # (come at another time than it said: the vials plan around it now)
            self.bookings.book(f"{STEP} {name}", by, STEP, began, seconds, began, ABOVE_OPEN)
        waits = {"until": began + GENTLE_S, "seconds": seconds}
        self.__dict__.setdefault("_waits", waits)
        try:
            while self.at_work() or self.reserved() or (
                    stock.left > 0 and self.clock.now() < waits["until"] and self._filled_vial_comes(seconds)):
                await self.clock.sleep(0.2)
                if self.clock.now() - began > ROOM_S:
                    return f"{self.address} has not been free for {ROOM_S:.0f} s"
        finally:
            if self.__dict__.get("_waits") is waits:
                del self.__dict__["_waits"]
        now = self.clock.now()
        held = self.__dict__["_held_for"] = {"stock": name, "by": by, "t0": now}
        self.hold((f"{STEP} {name}", STEP), now + seconds)
        self.spawn(self._held_too_long(held, max(600.0, 5 * seconds)), "refilling")
        await self.publish_state()
        return None

    async def _held_too_long(self, held: dict, seconds: float) -> None:
        await self.clock.sleep(seconds)
        if self.__dict__.get("_held_for") is held:
            self.trace("plan", event="refill not ended", **{k: held[k] for k in ("stock", "by")})
            self._let_on()
            await self.publish_state()

    def _let_on(self) -> None:
        if (held := self.__dict__.pop("_held_for", None)) is not None:
            self.refills.append({**held, "t1": self.clock.now()})
            self.hold(None)

    async def was_refilled(self, name: str | None, by: str | None) -> None:
        """Its stock was refilled (the order ``refill``), by the one who came or by somebody else: that one is told."""
        name = name or (next(iter(self.stocks)) if len(self.stocks) == 1 else None)
        spans = self.stood_empty.get(str(name))
        if spans and spans[-1][1] is None and not self.stocks[str(name)].empty:
            spans[-1][1] = self.clock.now()
        held = self.__dict__.get("_held_for")
        if held is not None and held["stock"] == name:
            self._let_on()
        who = self.coming.get(str(name))
        if who is not None and by != who["by"]:
            await who["round"].cancel()


class _Along(Cyclic):
    """Somebody comes to another module: this one asks too where it is part empty."""
    matches = NOTHING
    critical = False

    async def run(self) -> None:
        agent: Refilled = self.agent
        event = await agent._comings.get()
        if event is None or event.source == agent.address:
            return
        for stock in agent.stocks.values():
            if not stock.off and stock.left <= agent.asks.share * stock.capacity:
                agent._ask(stock)


# Who refills ----------------------------------------------------------------------------------------------

@dataclass
class Job:
    module: str
    stock: str
    empty_at: float                        # when it is empty, as it said
    done: asyncio.Future


@dataclass
class Trip:
    arrives: float
    free_at: float                         # when it has done what it has taken on
    jobs: list[Job] = field(default_factory=list)


class Refiller(Agent):
    """Who refills modules, one trip at a time: a person or a mobile robot, the module that is empty first before the others.
    ``reach``: s until it is at the line, ``service``: s at
    a module, ``between``: s from one module to the next; ``price``: a trip, ``each``: every module on it, in seconds of a module
    standing still. ``varies(seconds)``: how long it really takes (simulated: with spread). ``person``: a real one: the agent bids for
    them, and it is done when they say that the module is refilled (``refill``, from the web UI); how long that took is learned."""

    kind = "refiller"
    protocols = ((b.BIDDING, b.PROVIDER),)

    def __init__(self, address: str, reach: float = 120.0, service: float = 20.0, price: float = 60.0, each: float = 5.0,
                 between: float = 5.0, lot: str = "", person: bool = False, varies: Callable[[float], float] | None = None,
                 runtime=None):
        super().__init__(address, runtime)
        self.reach, self.service, self.price, self.each, self.between = reach, service, price, each, between
        self.lot, self.person, self.varies = lot, person, varies or (lambda seconds: seconds)
        self.trip: Trip | None = None
        self.trips: list[dict] = []                        # {"t0", "arrived", "t1", "modules"}
        self.events = Events(self)
        self.offered: dict[str, tuple[str, str, float]] = {}   # by conversation: (module, stock, when it is empty)
        self.jobs: dict[str, Job] = {}

    def describe(self) -> dict:
        return {"reach": self.reach, "service": self.service, "price": self.price, "person": self.person}

    async def setup(self) -> None:
        self._restocked = await self.events.subscribe(RESTOCKED, history=False)
        for behaviour in (Calls(), Awards(), _Restocked()):
            self.add_behaviour(behaviour)
        await serve_calls(self, f"refill/{self.address}")
        await serve_work(self)

    async def answer(self, message: I40Message) -> I40Message | None:
        return message.answer(b.NOT_UNDERSTOOD, [], b.PROVIDER)

    def offer(self, module: str, stock: str) -> tuple[float, float, float] | str:
        """When it can be there, how long it takes, its price; or why it does not bid."""
        now = self.clock.now()
        if self.paused:
            return f"{self.address} is not there"
        if self.trip is None:
            return now + self.reach, self.service, self.price + self.each
        if any((j.module, j.stock) == (module, stock) and not j.done.done() for j in self.trip.jobs):
            return f"{self.address} is coming already"
        return max(now, self.trip.free_at) + self.between, self.service, self.each

    async def propose(self, call: I40Message) -> I40Message | None:
        if b.expired(call, self.clock.now()):
            return None
        asked = _values(call.elements)
        found = self.offer(str(asked.get("Module")), str(asked.get("Stock")))
        if isinstance(found, str):
            return call.answer(b.REFUSE, [{"modelType": "MultiLanguageProperty", "idShort": "Reason",
                                           "value": [{"language": "en", "text": found}]}], b.PROVIDER)
        try:
            empty_at = float(asked["EmptyAt"])
        except (KeyError, TypeError, ValueError):
            empty_at = self.clock.now()
        self.offered[call.conversation] = (str(asked["Module"]), str(asked["Stock"]), empty_at)
        while len(self.offered) > 200:
            del self.offered[next(iter(self.offered))]
        arrives, seconds, price = found
        return call.answer(b.PROPOSAL, [{"modelType": "SubmodelElementCollection", "idShort": "Refill", "value": [
            _prop("Arrives", float(arrives)), _prop("Seconds", float(seconds)), _prop("Price", float(price)),
            _prop("Notice", float(self.reach + self.service)),
            *([_prop("Lot", self.lot)] if self.lot else [])]}], b.PROVIDER)

    async def rejected(self, decision: I40Message) -> None:
        self.offered.pop(decision.conversation, None)

    async def cancelled(self, decision: I40Message) -> None:
        job = self.jobs.get(decision.conversation)
        if job is not None and not job.done.done() and not self.person:        # (a person's: what they did ends it)
            job.done.set_exception(RuntimeError("not needed any more"))

    async def perform(self, accept: I40Message) -> list[dict]:
        module, stock, empty_at = self.offered.pop(accept.conversation)
        job = self.jobs[accept.conversation] = Job(module, stock, empty_at, asyncio.get_running_loop().create_future())
        now = self.clock.now()
        if self.trip is None:
            self.trip = Trip(now + self.reach, now + self.reach + self.service, [job])
            self.spawn(self._go(self.trip), "trip")
        else:
            self.trip.jobs.append(job)
            self.trip.free_at = max(now, self.trip.free_at) + self.between + self.service
        try:
            await job.done
        finally:
            del self.jobs[accept.conversation]
        return [_prop("Module", module), _prop("Stock", stock), *([_prop("Lot", self.lot)] if self.lot else [])]

    async def _go(self, trip: Trip) -> None:
        clock, began = self.clock, self.clock.now()
        done = {"t0": began, "arrived": None, "t1": None, "modules": []}
        self.trips.append(done)
        try:
            if not self.person:
                await clock.sleep(self.varies(self.reach))
                done["arrived"] = clock.now()
            first = True
            while waiting := [j for j in trip.jobs if not j.done.done()]:      # (more may be taken on meanwhile)
                job = min(waiting, key=lambda j: j.empty_at)
                if self.person:
                    await asyncio.wait([j.done for j in waiting], return_when=asyncio.FIRST_COMPLETED)
                    if first:                                  # how long it takes them, as the module sees it
                        self.reach = 0.7 * self.reach + 0.3 * max(1.0, clock.now() - began - self.service)
                else:
                    if not first:
                        await clock.sleep(self.varies(self.between))
                    try:
                        await self.serve_module(job)
                    except Exception as e:                     # noqa: BLE001 (this one was not refilled: its module asks again)
                        self.trace("plan", event="did not refill", module=job.module, stock=job.stock, why=f"{type(e).__name__}: {e}")
                        if not job.done.done():
                            job.done.set_exception(RuntimeError(f"{type(e).__name__}: {e}"))
                    else:
                        done["modules"].append(job.module)
                        if not job.done.done():
                            job.done.set_result(None)
                first = False
        finally:
            done["t1"] = clock.now()
            self.trip = None
            for job in trip.jobs:
                if not job.done.done():
                    job.done.set_exception(RuntimeError("the trip ended before it"))

    async def serve_module(self, job: Job) -> None:
        transport, why = self.runtime.transport, "its stock runs low"
        answer = await order(transport, job.module, REFILLING, self.address, why, ROOM_S + 5, stock=job.stock, takes=self.service,
                             helper=self.address)
        if not answer.get("accepted"):
            raise RuntimeError(answer.get("why") or "no room")
        await self.clock.sleep(self.varies(self.service))
        answer = await order(transport, job.module, REFILL, self.address, why, stock=job.stock, helper=self.address)
        if not answer.get("accepted"):
            raise RuntimeError(answer.get("why") or "not refilled")


def load(path: str | Path) -> dict[str, dict]:
    """The people who refill the line's modules, from a YAML or JSON file: ``{name: {reach, service, price}}``."""
    text = Path(path).read_text(encoding="utf-8")
    if str(path).endswith(".json"):
        found = json.loads(text)
    else:
        import yaml
        found = yaml.safe_load(text) or {}
    for name, given in found.items():
        if odd := set(given or {}) - {"reach", "service", "price", "each", "between"}:
            raise ValueError(f"{path}: {name}: {', '.join(sorted(odd))}: only reach, service, price, each and between")
    return {name: {k: float(v) for k, v in (given or {}).items()} for name, given in found.items()}


class _Restocked(Cyclic):
    """A person said that a module is refilled: what its agent took on for them is done."""
    matches = NOTHING
    critical = False

    async def run(self) -> None:
        agent: Refiller = self.agent
        event = await agent._restocked.get()
        if event is None or not agent.person:
            return
        for job in agent.jobs.values():
            said = (event.data.get("stocks") or {}).get(job.stock) or {}
            if job.module == event.source and said.get("calling") is False and not job.done.done():
                job.done.set_result(None)
