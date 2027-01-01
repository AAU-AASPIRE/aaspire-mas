"""A unit's plan (mas-framework.md, 5.1 to 5.6): what a product agent asks for, from whom, when.

The unit's steps are a precedence graph (``Graph`` of ``Task``s: a step's id, the keys it is asked
for under, the request's interaction elements, its expected duration, the steps it comes after). The
planner (``Planner.make``) plans the next step, one at a time (``horizon`` 0, the default since 25 Dec 2026: looking
three steps ahead cost 60 % more messages and won no time, also where two kinds of module were there twice):

1. **Quotes**: every step that may come next is quoted at once (``queryRef`` to its keys). A quote says where the
   dock is and the windows it plans this unit around (``Busy``), so the start for any arrival is known without
   asking again. With a ``horizon``, the steps of the graph's next ``horizon`` layers, too.
2. **The search**: every step at every module (with a ``horizon``: every sequence of the next 1 + ``horizon`` steps
   the graph allows) is costed: the unit travels from where it is to each dock in turn (``TravelModel``; its own
   shuttle, nothing booked), arrives, starts when the module is free for it, finishes after the setup
   and the step. The **policy** chooses the sequence (``POLICIES``, by name): ``earliest-finish`` (the
   default: the horizon's finish, then a built skill before a reconfiguration, then the shorter travel,
   then fewer bookings), ``nearest``, ``fastest``, ``least-loaded``, ``weighted``. The choice is journaled
   with every candidate for the next step (arrival, start, finish, distance) and the policy.
3. **The booking**: the next step's, at its planned start; what was looked at beyond it is not booked. The booking is
   kept from the last plan when it is the same step at the same resource and start (no churn). One that overlaps a
   unit's **above** this one (``priority``) gives way: the plan is made again (the modules' quotes now count the
   booking above), at most ``yields`` times. A unit that waits before it sets off books again just before (``due``),
   with the same check.

**Carried** (``carrier``: the table's transport agent, a resource like the modules), only modules the table reaches
count; the leg there is called for when the unit goes, not booked: each unit has its shuttle, so legs do not conflict.

The binding call for proposals (VDI/VDE 2193-2) is the product agent's, for the next step only, when
it is there; a booking is a plan, the module is the truth on the floor (D35, D37).

**Priority** (5.5): computed, not negotiated: ``priority`` gives the key every agent computes the same
way. Under the ``state`` rule (the default; the user, 1 Dec): by the unit's product state first, a filled
open unit above an open one above a closed one (open, it is exposed to the room; filled and open, the
most; closed, it can wait), then least slack (due − now − remaining work: the key carries the latest
start, due − remaining work, which orders the same at any one time and does not age, so keys computed at
different times compare rightly), then shortest remaining work, then release order, then the unit's id. ``slack`` leaves the state out (the key as it was); ``fifo`` is
release order only. Which is best is measured (12.4).
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
from typing import Awaitable, Callable, Iterable

from ..message import I40Message, new_id
from .bookings import BOOK, CANCEL, Booking, booked_of, request as booking_request
from .quotes import BUSY, PROVIDER as QUOTE_PROVIDER, QUOTING, REQUEST, REQUESTER as QUOTE_REQUESTER, UNAVAILABLE, Quote, quotes_of
from .travel import Pose, TravelModel

NO_DUE = 1e12                   # the latest start of a unit without a due time (after any due one's)

# A unit's product state, as its priority ranks it (``STATE_RANK``: smaller first).
FILLED_OPEN, OPEN, CLOSED = "filled-open", "open", "closed"
STATE_RANK = {FILLED_OPEN: 0, OPEN: 1, CLOSED: 2}
RULES = ("state", "slack", "fifo")


@dataclass
class Task:
    id: str
    keys: list[str]                         # where it is asked for (capability keys)
    elements: list[dict]                    # what is required: the quote request's and the call's elements
    duration: float = 0.0                   # expected (the prior, until quotes give the resource's)
    after: tuple[str, ...] = ()             # the steps it comes after
    skill: str = ""                         # the skill it needs (a module's skill may cover it: ``covered``)
    refines: str = ""                       # the product step it carries out (a process graph's: its path)
    landed: bool = False                    # the unit's shuttle set down on the table for it (a process graph's Landing)


class Graph:
    """A unit's precedence graph: which steps are ready, done, left."""

    def __init__(self, tasks: Iterable[Task]):
        self.tasks: dict[str, Task] = {t.id: t for t in tasks}
        for task in self.tasks.values():
            unknown = [a for a in task.after if a not in self.tasks]
            if unknown:
                raise ValueError(f"{task.id} comes after {', '.join(unknown)}, which are not steps")
        self.done: dict[str, dict] = {}                  # the steps done, their outputs

    def ready(self, planned: Iterable[str] = ()) -> list[Task]:
        """The steps not done that may come next (``planned``: counted as done)."""
        have = set(self.done) | set(planned)
        return [t for t in self.tasks.values() if t.id not in have and all(a in have for a in t.after)]

    def within(self, horizon: int) -> list[Task]:
        """The steps a plan of 1 + ``horizon`` steps can reach: the ready ones and the next ``horizon``
        layers of the graph."""
        found, have = [], set(self.done)
        for _ in range(1 + horizon):
            layer = [t for t in self.tasks.values() if t.id not in have and all(a in have for a in t.after)]
            if not layer:
                break
            found += layer
            have |= {t.id for t in layer}
        return found

    def covered(self, skills: Iterable[str], have: Iterable[str] = ()) -> list[str]:
        """The steps not done (nor in ``have``) that a step done with a skill covering ``skills`` does too."""
        skills, have = set(skills), set(self.done) | set(have)
        return [t.id for t in self.tasks.values() if t.skill and t.skill in skills and t.id not in have]

    def before(self, step: str) -> list[str]:
        """The steps not done that ``step`` comes after (directly or not)."""
        found, todo = set(), list(self.tasks[step].after) if step in self.tasks else []
        while todo:
            s = todo.pop()
            if s not in found:
                found.add(s)
                todo += list(self.tasks[s].after)
        return [t for t in self.tasks if t in found and t not in self.done]

    def complete(self, task: str, outputs: dict | None = None) -> None:
        if task not in self.tasks:
            raise KeyError(task)
        self.done[task] = dict(outputs or {})

    @property
    def finished(self) -> bool:
        return len(self.done) == len(self.tasks)

    def remaining(self) -> float:
        """The work left (its expected durations: one unit runs its steps one after another)."""
        return sum(t.duration for t in self.tasks.values() if t.id not in self.done)


def priority(now: float, remaining: float, released: float, unit: str, due: float | None = None,
             hold_critical: bool = False, state: str | None = None, rule: str = "state") -> str:
    """The unit's priority key (5.5), as bookings carry it: smaller ranks higher. ``state``: the unit's
    product state (``FILLED_OPEN``, ``OPEN``, ``CLOSED``; None: unknown, ranked as open); ``rule``: one
    of ``RULES``. (``now`` is not in the key: it carries the latest start, which does not age.)"""
    if rule not in RULES:
        raise ValueError(f"no priority rule {rule!r} (there are {', '.join(RULES)})")
    if rule == "fifo":
        return json.dumps([1, 0.0, 0.0, round(released, 3), unit])
    latest = NO_DUE if due is None else due - remaining      # (the slack is latest − now: the same order)
    rank = 0 if hold_critical else STATE_RANK.get(state, 1) if rule == "state" else 1
    return json.dumps([rank, round(latest, 3), round(remaining, 3), round(released, 3), unit])


Priorities = "str | Callable[[str], str]"      # a unit's key, or its key for a step (the state it will be in then)


def key_for(priority_key, step: str) -> str:
    """The priority a booking of ``step`` carries: the unit's key, or the key it gives for that step."""
    return priority_key(step) if callable(priority_key) else priority_key


def timing_element(after: float, duration: float, priority_key: str) -> dict:
    """What a quote request adds to the step's elements: when the unit can be there, how long the step
    is expected to take, the unit's priority."""
    return {"modelType": "SubmodelElementCollection", "idShort": "Timing", "value": [
        {"modelType": "Property", "idShort": "EarliestArrival", "valueType": "xs:double", "value": str(after)},
        {"modelType": "Property", "idShort": "Duration", "valueType": "xs:double", "value": str(duration)},
        {"modelType": "Property", "idShort": "Priority", "valueType": "xs:string", "value": priority_key}]}


def timing_of(elements: list[dict]) -> tuple[float, float, str | None]:
    """A quote request's timing (EarliestArrival, Duration, Priority); zeros and None if it has none."""
    for element in elements:
        if element.get("idShort") == "Timing":
            v = {e.get("idShort"): e.get("value") for e in element.get("value") or []}
            return float(v.get("EarliestArrival") or 0.0), float(v.get("Duration") or 0.0), v.get("Priority") or None
    return 0.0, 0.0, None


@dataclass
class Option:
    """A step at a module, as the search costs it."""
    task: Task
    quote: Quote
    arrival: float                      # when the unit can be there (its travel included)
    start: float
    finish: float
    distance: float = 0.0               # mm travelled to get there
    travel: float = 0.0                 # s

    @property
    def load(self) -> int:
        return len(self.quote.busy or ())

    def summary(self, now: float) -> dict:
        return {"step": self.task.id, "agent": self.quote.agent, "kind": self.quote.kind,
                "arrival": round(self.arrival - now, 3), "start": round(self.start - now, 3),
                "finish": round(self.finish - now, 3), "distance": round(self.distance, 1),
                "setup": self.quote.setup, "duration": self.quote.duration, "load": self.load}


def _names(sequence: list[Option]) -> tuple:
    return tuple((o.task.id, o.quote.agent) for o in sequence)


def _finish(sequence: list[Option]) -> float:
    return round(sequence[-1].finish, 6)


def _rest(sequence: list[Option]) -> tuple:
    return (sum(o.quote.setup > 0 for o in sequence), round(sum(o.distance for o in sequence), 3),
            sum(o.load for o in sequence), _names(sequence))


def weighted(finish: float = 1.0, distance: float = 0.001, setup: float = 0.0) -> Callable[[list[Option]], tuple]:
    """A weighted cost: seconds of the horizon's finish, mm travelled, seconds of setup."""
    def key(sequence: list[Option]) -> tuple:
        return (round(finish * sequence[-1].finish + distance * sum(o.distance for o in sequence)
                      + setup * sum(o.quote.setup for o in sequence), 6), _names(sequence))
    return key


# A policy orders sequences of options (the smaller key first); every one prefers longer sequences.
POLICIES: dict[str, Callable[[list[Option]], tuple]] = {
    "earliest-finish": lambda q: (_finish(q), *_rest(q)),
    "nearest": lambda q: (round(sum(o.distance for o in q), 3), _finish(q), *_rest(q)),
    "fastest": lambda q: (round(sum(o.quote.setup + o.quote.duration for o in q), 6), _finish(q), *_rest(q)),
    "least-loaded": lambda q: (sum(o.load for o in q), _finish(q), *_rest(q)),
    "weighted": weighted(),
}


@dataclass
class Slot:
    """The next step as it is booked: its quote, how it was costed, its booking."""
    task: Task
    quote: Quote
    planned: Option
    booking: Booking

    @property
    def agent(self) -> str:
        return self.quote.agent

    @property
    def start(self) -> float:
        return self.booking.start

    @property
    def end(self) -> float:
        return self.booking.end

    @property
    def travel(self) -> float:
        """Seconds the unit travels to get there (it sets off that long before the start)."""
        return self.planned.travel

    @property
    def dock(self) -> Pose | None:
        return self.quote.dock


@dataclass
class Plan:
    head: Slot | None = None                # the next step, booked
    steps: int = 0                          # how many the plan looked at, and when the last of them ends
    finish: float = 0.0
    waiting: bool = False                   # nothing doable now, but a resource is busy, unavailable or has not answered
    why: str = ""                           # when there is no next step

    def signature(self) -> tuple:
        return (self.head.task.id, self.head.agent, round(self.head.start, 3)) if self.head else ()


class Planner:
    """A product agent's planning (see the module's description). ``position()``: where the unit is now
    (a pose, None if not known: no travel counted to the first dock); ``travel``: how long it takes
    to get from one dock to the next (None: no travel)."""

    def __init__(self, agent, horizon: int = 0, quote_seconds: float = 1.0, book_seconds: float = 2.0,
                 policy: str | Callable[[list[Option]], tuple] = "earliest-finish", yields: int = 3,
                 travel: TravelModel | None = None, position: Callable[[], Pose | None] | None = None,
                 search_limit: int = 20_000, carrier: str | None = None):
        self.agent, self.horizon, self.quote_seconds, self.book_seconds = agent, horizon, quote_seconds, book_seconds
        self.pickup: Callable[[], Awaitable[float]] | None = None   # seconds before the unit can set off at all
        self.policy_name = policy if isinstance(policy, str) else getattr(policy, "__name__", "custom")
        self.policy = POLICIES[policy] if isinstance(policy, str) else policy
        self.yields, self.travel, self.position, self.search_limit = yields, travel, position, search_limit
        self.carrier = carrier                                   # the transport agent that carries the unit
        self.plan = Plan()
        self.booked: tuple[str, str, Booking] | None = None      # the next step's booking: (step, resource agent, booking)
        self.left_out: dict[str, set[str]] = {}                  # by step: resources that failed it
        self.blocked: set[str] = set()                           # resources whose dock is blocked: waited for, for any step
        self.silent: set[str] = set()                            # the steps not every resource there has answered for
        self._lock = asyncio.Lock()

    # Quotes -------------------------------------------------------------------------------------------

    async def quotes(self, task: Task, after: float, priority_key: Priorities) -> list[Quote]:
        """Every quote for ``task`` from its keys' servers (one each), those the policy lets the unit
        accept and that did not fail it; carried by a table (``carrier``), only those of resources at a dock
        of it (the carrier's own aside): one standing nowhere on the table cannot be reached."""
        agent = self.agent
        answers: dict[str, I40Message] = {}
        self.silent.discard(task.id)
        for key in task.keys:
            asked = agent.clock.monotonic()
            request = I40Message(REQUEST, agent.address, "", new_id(), [*task.elements, timing_element(after, task.duration, key_for(priority_key, task.id))],
                                 QUOTE_REQUESTER, QUOTE_PROVIDER, protocol=QUOTING)
            async for answer in agent.ask(key, request, self.quote_seconds):
                answers.setdefault(answer.sender, answer)
            if agent.clock.monotonic() - asked >= 0.95 * self.quote_seconds:     # (it ends sooner once all have answered)
                self.silent.add(task.id)
        left_out = self.left_out.get(task.id, set())
        found = []
        for quote in quotes_of(answers.values()):
            if quote.agent in left_out:
                continue
            if quote.agent in self.blocked:
                quote = Quote(UNAVAILABLE, quote.resource, quote.agent, reasons=["its dock is blocked"])
            if self.carrier and quote.doable and quote.dock is None and quote.agent != self.carrier:
                continue
            if quote.doable and agent.permitted("accept", resource=quote.resource, skill=quote.skill, built=quote.setup == 0):
                continue
            found.append(quote)
        return found

    # The search ---------------------------------------------------------------------------------------

    def option(self, task: Task, quote: Quote, after: float, at: Pose | None, seconds: float | None = None) -> Option:
        """``seconds``: the travel there as the table says it (from where its shuttle is), not from ``at``."""
        travel = seconds if seconds is not None else self.travel.seconds(at, quote.dock) if self.travel else 0.0
        distance = self.travel.distance(at, quote.dock) if self.travel else 0.0
        arrival = after + travel
        start = quote.start(arrival)
        return Option(task, quote, arrival, start, start + quote.setup + quote.duration, distance, travel)

    def search(self, graph: Graph, quoted: dict[str, list[Quote]], now: float, at: Pose | None) -> list[Option]:
        """The best sequence of the next 1 + ``horizon`` steps, by the policy (empty: no step is doable)."""
        best: list[Option] = []
        best_key: tuple | None = None
        explored = 0

        def go(planned: list[str], time: float, where: Pose | None, sequence: list[Option]) -> None:
            nonlocal best, best_key, explored
            explored += 1
            extended = False
            if len(sequence) < 1 + self.horizon and explored < self.search_limit:
                options = [self.option(t, q, time, where) for t in graph.ready(planned) for q in quoted.get(t.id, ())]
                for o in sorted(options, key=lambda o: (o.finish, o.quote.agent, o.task.id)):
                    extended = True
                    done = [o.task.id, *graph.covered(o.quote.covers, planned + [o.task.id])]   # (and what it covers)
                    go(planned + done, o.finish, o.quote.dock or where, sequence + [o])
            if not extended and sequence:
                # the longest sequence, a sequence that ends the recipe as long as any (it got there sooner
                # by a module that covers a later step), then the policy
                length = len(sequence) if graph.ready(planned) else 1 + self.horizon
                key = (-length, *self.policy(sequence))
                if best_key is None or key < best_key:
                    best, best_key = sequence, key

        go([], now, at, [])
        return best

    # The plan -----------------------------------------------------------------------------------------

    async def make(self, graph: Graph, priority_key: Priorities) -> Plan:
        """The plan from now: the next step quoted, chosen, booked. ``priority_key``:
        the unit's key, or a function giving its key for a step (each booking ranked by the unit's product
        state at that step)."""
        async with self._lock:
            return await self._make(graph, priority_key)

    async def _make(self, graph: Graph, priority_key: Priorities) -> Plan:
        agent, plan = self.agent, Plan()
        for attempt in range(1 + self.yields):
            now = agent.clock.now()
            at = self.position() if self.position else None
            tasks = graph.within(self.horizon)
            answers = await asyncio.gather(*(self.quotes(t, now, priority_key) for t in tasks))
            quoted = {t.id: [q for q in qs if q.doable] for t, qs in zip(tasks, answers)}
            off = now + (await self.pickup() if self.pickup else 0.0)    # (no shuttle yet: when one is there)
            sequence = self.search(graph, quoted, off, at)
            plan = Plan()
            if not sequence:
                ready = {t.id for t in graph.ready()}
                every = [q for t, qs in zip(tasks, answers) if t.id in ready for q in qs]
                silent = sorted(ready & self.silent)         # one that has not answered may still be able to
                plan.waiting = bool(silent) or any(q.kind in (UNAVAILABLE, BUSY) for q in every)
                plan.why = "; ".join(sorted({f"{q.agent}: {q.kind}{' (' + '; '.join(q.reasons) + ')' if q.reasons else ''}"
                                             for q in every})) or "nobody quoted " + ", ".join(sorted(ready))
                if silent:
                    plan.why += f" (not everyone answered in {self.quote_seconds:g} s for {', '.join(silent)})"
                    agent.trace("plan", event="silence", why=plan.why)
                break
            head = sequence[0]
            agent.decide("next step", f"{head.task.id} at {head.quote.agent}",
                         alternatives=[self.option(t, q, off, at).summary(now) for t in graph.ready() for q in quoted.get(t.id, ())],
                         criteria=f"policy {self.policy_name} over the next {len(sequence)} steps", step=head.task.id,
                         plan=[o.summary(now) for o in sequence], priority=key_for(priority_key, head.task.id),
                         attempt=attempt)
            booked = await self._book(head, priority_key)
            if booked is None:                               # the resource took no booking
                plan.waiting, plan.why = True, f"{head.quote.agent} took no booking"
                break
            booking, above = booked
            plan = Plan(Slot(head.task, head.quote, head, booking), len(sequence), sequence[-1].finish)
            if not above or attempt == self.yields:
                break
            agent.decide(f"give way at {head.quote.agent}", "give way", alternatives=["keep", "give way"],
                         criteria="a unit above this one has an overlapping booking", step=head.task.id,
                         to=sorted({c.agent for c in above}), until=max(c.end for c in above))
        if plan.head is None:
            await self._cancel()
        self.plan = plan
        return plan

    async def _book(self, option: Option, priority_key: Priorities, again: bool = False) -> tuple[Booking, list[Booking]] | None:
        """The step booked at its planned start (the same booking from the last plan kept, unless ``again``): the
        booking and those of units above that it overlaps; None if the resource took none."""
        step, resource = option.task.id, option.quote.agent
        start, length, key = option.start, option.quote.setup + option.quote.duration, key_for(priority_key, step)
        if self.booked:
            was, at, booking = self.booked
            if (was, at) != (step, resource):
                await self._cancel()                          # (the same step booked there again replaces it)
            elif not again and abs(booking.start - start) < 1e-6 and booking.end >= start + length - 1e-6:
                return booking, []
        found = booked_of(await booking_request(
            self.agent, resource, BOOK, self.book_seconds, Unit=self.agent.context.get("unit", self.agent.address),
            Step=step, Start=float(start), Duration=float(length), Priority=key))
        if found is None:
            await self._cancel()
            return None
        booking, conflicts = found
        self.booked = (step, resource, booking)
        return booking, [c for c in conflicts if c.above(key)]

    # The booking kept up --------------------------------------------------------------------------------

    async def due(self, step: str, priority_key: Priorities) -> str | None:
        """Just before the unit, having waited, sets off for its next step: booked again as it is; why the plan must be
        made again first (a unit above booked over it meanwhile), or None."""
        async with self._lock:
            head = self.plan.head
            if head is None or not self.booked or self.booked[0] != step:
                return None
            found = await self._book(head.planned, priority_key, again=True)
            if found is None:
                return f"{head.agent} no longer takes the booking of {step}"
            above = sorted({c.agent for c in found[1]})
            if above:
                self.agent.decide(f"give way at {head.agent}", "give way", alternatives=["keep", "give way"],
                                  criteria="a unit above this one booked over its next step", step=step, to=above)
                return f"{', '.join(above)} (above) booked {head.agent} over {step}"
        return None

    def done(self) -> None:
        """The step was carried out: its booking is the resource's record now."""
        self.booked = None

    async def _cancel(self) -> None:
        if self.booked:
            (_, resource, booking), self.booked = self.booked, None
            await booking_request(self.agent, resource, CANCEL, self.book_seconds, BookingId=booking.id)

    async def release(self) -> None:
        """The booking given back (the unit released, or quarantined)."""
        async with self._lock:
            await self._cancel()

    @property
    def booked_at(self) -> str | None:
        """The resource its next step is booked at."""
        return self.booked[1] if self.booked else None
