"""The baby line's product agent: one per unit, its steps a recipe (a precedence graph of named skills,
no bill of processes and no matching). Each round:

1. it **plans** (``Planner``): the next step quoted, its module chosen by its policy (``Settings.policy``; the
   travel between docks counted with ``Settings.travel`` from where the unit is), and booked, giving way to the
   units above it; ``PlanChanged`` when the plan is not the last one;
2. it **waits** until it must set off for the step (its start less the travel), or until the plan must be made
   again: the module it booked was reconfigured, moved, failed a step or went down, an order paused or quarantined it;
3. it **sets off**: it books again first (a unit above may have taken its slot: J4, before the
   move, not after), then the move to the dock's transfer point on its own shuttle (``moves``; the
   baby line's travel is the estimate's time), then the **call for proposals** to that module
   (VDI/VDE 2193-2: binding), asking again while it is busy; ``Late`` when it starts later than booked;
4. it **accepts** and waits for the result; a resource that gives none in time is ``Suspected``; a
   step that fails is planned again without that resource (``retries`` times).

**Carried by the planar table** (``Settings.transport``: its transport agent, ``transport_agent.py``), a
resource like the modules: the unit costs its plans with the table's travel times (quoted by the transport
agent when asked, ``TableTravel``: the quickest way between two docks, with slack by the table's AAS; asked
again once the quote has expired). It does not wait to set off: the step booked, it **calls for proposals for the
leg** (binding, to the module's agent), accepts the transport agent's proposal (its shuttle: a free one on the first leg) and waits for the
result: docked at the dock (the shuttle holds it there until its next leg is accepted), or a failure
(its shuttle out of service: quarantine; the dock blocked: planned without it). Its shuttle held up on the way
(the dock taken) and another dock the sooner, it cancels the leg and plans again (``choose_again``). With nothing to do
next it has its shuttle carried to a waiting place (``wait``), off the dock; at the end, to the
Outfeed (unloaded). A unit that did not finish stays on its shuttle at a waiting place, for a person to take off: its
``Released`` says it is not unloaded, and the transport agent gives the shuttle no other unit until a person has cleared
it (``Settings.unattended``: a simulation with no person, taken as off at the Outfeed). Where the Infeed and the
Outfeed have agents of their own (the robot's), loading and unloading are steps of its recipe
(``Settings.unloads``: the skill), booked like the others: unloaded, its shuttle is let go where it is.

At the end it gives its bookings back and publishes ``Released``. Restarted by its supervisor after a
crash, it is the same unit (``previous``); a step it had accepted without a result is in question, and
the unit goes to quarantine (D17). Orders: pause (it starts no step), resume, quarantine (after the
step that runs), stop.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import uuid

from aaspire_mas import Agent, Cyclic, OneShot, units
from aaspire_mas.agent import NOTHING
from aaspire_mas.governance import PAUSE, QUARANTINE
from aaspire_mas.protocols import bidding as b
from aaspire_mas.protocols.bookings import BOOKING, REQUESTER as BOOKING_REQUESTER
from aaspire_mas.protocols.cnp import Initiator, LateProposals, Round, in_question
from aaspire_mas.protocols.events import (DOWN, HANDED_OVER, LATE, OFF_SHUTTLE, PLAN_CHANGED, RECONFIGURED, RELEASED, RELOCATED, STEP_FAILED,
                                          SUSPECTED, Events)
from aaspire_mas.protocols.modules import MODULE_FAULT, MODULE_STATE, follow_line
from aaspire_mas.protocols.stock import RESTOCKED, STOCK_LOW
from aaspire_mas.protocols.planning import Graph, Planner, Slot, Task, priority
from aaspire_mas.message import I40Message, new_id
from aaspire_mas.protocols.travel import ANY_DOCK, Pose, TableTravel, TravelModel, legs_of
from aaspire_mas.protocols.quotes import (PROVIDER as QUOTE_PROVIDER, QUOTING, REQUEST as QUOTE_REQUEST,
                                          REQUESTER as QUOTE_REQUESTER, quotes_of)

from .resource import required, requirement
from .transport_agent import INFEED, LEG_HELD_UP, OUTFEED, SHUTTLE_FAULT, DOCK_BLOCKED, TRANSPORTING, WAIT


@dataclass(frozen=True)
class Step:
    id: str
    skill: str
    duration: float                       # expected
    after: tuple[str, ...] = ()
    needs: tuple[dict, ...] = ()          # what is asked of the skill beside its name (``protocols.fill.of_product``)


@dataclass
class Done:
    step: str
    outcome: str                          # done, failed, nobody, quarantine
    resource: str = ""
    start: float = 0.0
    end: float = 0.0
    reconfigured: bool = False
    detail: str = ""
    results: dict = field(default_factory=dict)   # what the skill reported (its outputs: they decide branches)


@dataclass
class Move:
    to: str                               # the module's agent, or "exit"
    start: float
    end: float
    distance: float                       # mm


@dataclass
class Settings:
    horizon: int = 0                      # steps looked ahead beyond the next (3 until 25 Dec: it won no time)
    switch_share: float = 0.05            # its shuttle held up: another dock taken if it finishes the step this
                                          # share of the time left sooner (12.5: 5 % of the cost; the user, 3 Dec)
    answer_seconds: float = 1.0           # a call's and a quote request's deadline
    step_seconds: float = 600.0           # a step's result awaited; how long nobody can do its next step (not on hold)
    again_seconds: float = 1.0            # asked again while busy
    gone_seconds: float = 10.0            # nobody at all offers its next step: a module's agent may be starting again
    held_seconds: float = 5.0             # its shuttle still held up: its dock chosen again this often
    late_seconds: float = 2.0             # later than booked by more: Late
    retries: int = 1                      # a failed step planned again without its resource
    top_ups: int = 2                      # an underfilled unit topped up this often, then rejected (plan D77 (7))
    replans: int = 20                     # plans for one step before it is given up
    due: float | None = None              # the unit's due time (seconds since the epoch)
    policy: str = "earliest-finish"       # how it chooses its modules (planning.POLICIES)
    travel: TravelModel | None = None     # the travel between docks (None: not counted)
    enter: Pose | None = None             # where a unit comes onto the table (the Infeed)
    exit: Pose | None = None              # where it leaves it (the Outfeed)
    states: dict[str, str] = field(default_factory=dict)   # skill: the product state a unit is in after it
    start_state: str | None = None        # the product state a unit starts in (planning.OPEN, ...)
    priority_rule: str = "state"          # planning.RULES
    transport: str | None = None          # the planar table's transport agent (None: the unit's own travel)
    product_id: str = ""                  # the product type's AAS ID: a unit speaks as <it>#<unit>, its own AAS's ID
    batch_id: str = ""                    # the batch's AAS ID (its unit's AAS refers to it)
    unloads: str = "Unload"               # a step of this skill takes the unit off the line (the Outfeed's)
    rejects: tuple[str, ...] = ("Rejecting",)    # and of these, a unit that did not pass (the reject bin's)
    unattended: bool = False              # a simulation with no person: a unit that did not finish is off at the Outfeed


class RecipeProduct(Agent):
    kind = "product"
    protocols = ((b.BIDDING, b.REQUESTER), (QUOTING, QUOTE_REQUESTER), (BOOKING, BOOKING_REQUESTER))
    controls = Agent.controls + (QUARANTINE,)

    def __init__(self, address: str, recipe: list[Step], settings: Settings | None = None,
                 previous: "RecipeProduct | None" = None, runtime=None, graph=None):
        """``graph``: its steps as its product's AAS gives them (``aaspire_mas.line.tasks.WalkGraph``), in place of
        a recipe."""
        super().__init__(address, runtime)
        self.recipe, self.settings = recipe, settings or Settings()
        self.batch_id = self.settings.batch_id            # its batch's AAS ID (its unit's AAS refers to it)
        # Each step asked of every resource agent: each decides itself whether it can do it.
        self.graph = graph if graph is not None else Graph(
            Task(s.id, [b.EVERY_RESOURCE], [required(s.skill), *s.needs], s.duration, s.after, s.skill) for s in recipe)
        self.unit = f"urn:uuid:{uuid.uuid4()}"
        self.released_at: float | None = None             # admitted: the release order of the priority key
        self.history: list[Done] = []
        self.finished = asyncio.Event()
        self.quarantined = ""                             # why, if it goes to quarantine
        self.rejected = ""                                # why, if it did not pass (the AAS line's inspection)
        self.doses: dict[str, list[float]] = {}           # by filling step: what each of its doses weighed, g
        self.asked: dict[str, Task] = {}                  # and the step as its product asks for it, once it is topped up
        self.short = ""                                   # why a fill cannot be put right
        self.current: str | None = None                   # the step accepted, its result not in
        self.in_question: str | None = None
        self.at: Pose | None = self.settings.enter      # where the unit is on the table
        self.moves: list[Move] = []
        self.shuttle: int | None = None                   # carried by the table: its shuttle
        self.docked_at: str | None = None                 # the dock its shuttle holds it at (until its next leg)
        self.landed = False                               # its shuttle set down on the table there (its process graph's Landing)
        self.shuttle_out = False                          # its shuttle went out of service
        self.off_shuttle: int | None = None               # the shuttle a module took it off, its last step still running
        self.carrying: Slot | None = None                 # the step whose leg is under way
        self.leg: Round | None = None                     # that leg's contract
        self.held_up = False                              # and its shuttle waits to get into the dock
        self.held_times: dict[str, float] = {}            # then, the table's travel from there to each dock
        self.travel_until = -1.0                          # until when the table's travel times quoted hold
        self.switched: set[str] = set()                   # the steps it switched module for (once per step)
        self._choosing = asyncio.Lock()
        self.carrier = self.settings.transport            # the transport agent that carries it (found at start)
        self.planner = Planner(self, self.settings.horizon, self.settings.answer_seconds, policy=self.settings.policy,
                               travel=self.settings.travel, position=lambda: self.at, carrier=self.settings.transport)
        self.planner.pickup = self._pickup if self.settings.transport else None
        self.events = Events(self)
        self._replan = asyncio.Event()
        self.replan_why = ""
        self.signature: tuple = ()
        if previous is not None:                          # the same unit, restarted
            self.unit, self.history, self.graph = previous.unit, previous.history, previous.graph
            self.at, self.moves = previous.at, previous.moves
            self.released_at = previous.released_at
            self.in_question = previous.current or previous.in_question    # (that one's own start may have failed)
            self.planner.booked, self.planner.left_out = previous.planner.booked, previous.planner.left_out
            self.planner.blocked, self.rejected = previous.planner.blocked, previous.rejected
            self.quarantined, self.switched = previous.quarantined, previous.switched
            self.doses, self.asked, self.short = previous.doses, previous.asked, previous.short
            self.shuttle, self.docked_at, self.shuttle_out = previous.shuttle, previous.docked_at, previous.shuttle_out
            self.landed = previous.landed
            self.off_shuttle = previous.off_shuttle
        self.context.update(unit=self.unit, product=address.rsplit("-", 1)[0])

    @property
    def product_id(self) -> str:
        return self.settings.product_id

    @property
    def identity(self) -> str:
        """Its unit's own AAS ID: its product's AAS ID with the unit after ``#`` (VDI/VDE 2193-1 Annex A: an
        instance of the type). The unit's AAS (``units``) holds only what the unit has of its own."""
        return units.instance_id(self.product_id, self.unit) if self.product_id else super().identity

    @property
    def complete(self) -> bool:
        return self.graph.finished

    def describe(self) -> dict:
        return {"unit": self.unit, "steps": list(self.graph.tasks), "done": list(self.graph.done),
                "next": self.planner.plan.head.task.id if self.planner.plan.head else None,
                "quarantined": self.quarantined or None}

    async def prepare(self) -> None:
        if self.released_at is None:
            self.released_at = self.clock.now()
            units.record(self, units.ADMITTED)              # its own AAS begins
        if self.settings.transport:                       # who carries it: asked of every resource agent
            self.carrier = await self._find_carrier()
            self.planner.carrier = self.carrier
            await self._fresh_travel()                    # the table's travel times, for its plans

    async def setup(self) -> None:
        self._events = await self.events.subscribe(RECONFIGURED, RELOCATED, STEP_FAILED, DOWN, MODULE_FAULT, MODULE_STATE,
                                                   STOCK_LOW, RESTOCKED, history=False)
        self.publishes(*(f"events/{k}/{self.address}" for k in (PLAN_CHANGED, LATE, SUSPECTED, RELEASED)))
        await follow_line(self)                           # restarted while the line is held or aborted: paused
        for behaviour in (Work(), Watch(), LateProposals()):
            self.add_behaviour(behaviour)
        if self.settings.transport:
            self._faults = await self.events.subscribe(SHUTTLE_FAULT, history=False)
            self._held = await self.events.subscribe(LEG_HELD_UP, history=False)
            self.add_behaviour(HeldWatch())
            self._handed = await self.events.subscribe(HANDED_OVER, history=False)
            self.add_behaviour(HandoverWatch())
            # a dock blocked before this unit started counts too (the events' history)
            self._blocks = await self.events.subscribe(DOCK_BLOCKED, history=True)
            self.add_behaviour(FaultWatch())
            self.add_behaviour(BlockWatch())

    @property
    def state(self) -> str | None:
        """The unit's product state: as it started, changed by each step done (``Settings.states``)."""
        state, skills = self.settings.start_state, {t.id: t.skill for t in self.graph.tasks.values()}
        for done in self.history:
            if done.outcome == "done":
                state = self.settings.states.get(skills.get(done.step, ""), state)
        return state

    def state_at(self, step: str) -> str | None:
        """The product state the unit will be in when ``step`` starts: as now, changed by the steps not done
        yet that come before it."""
        state = self.state
        for s in self.graph.before(step):                  # in their order
            state = self.settings.states.get(self.graph.tasks[s].skill, state)
        return state

    def priority(self, step: str | None = None) -> str:
        """The unit's priority key (planning.priority): with its product state now, or at ``step``."""
        state = self.state if step is None else self.state_at(step)
        return priority(self.clock.now(), self.graph.remaining(), self.released_at or 0.0, self.unit, self.settings.due,
                        state=state, rule=self.settings.priority_rule)

    def replan(self, why: str) -> None:
        """The plan is to be made again (woken if it waits)."""
        self.replan_why = why
        self._replan.set()

    def leave_out_blocked(self, dock: str) -> None:
        """A dock blocked: planned without it until it is free (waited for where no other module does the step; not
        counted as a module that failed it)."""
        self.planner.blocked.add(dock)

    def dock_free(self, dock: str) -> None:
        """A blocked dock free again (its shuttle back in service): planned with again."""
        if dock in self.planner.blocked:
            self.planner.blocked.discard(dock)
            self.replan(f"{dock} is free again")

    async def control(self, action: str, arguments: dict) -> str | None:
        if action == QUARANTINE:
            self.quarantined = str(arguments.get("why") or "a person's order")
            self.replan("quarantine")
            return None
        found = await super().control(action, arguments)
        if action == PAUSE:
            self.replan("paused")
        return found

    # A round ------------------------------------------------------------------------------------------

    async def go(self) -> None:
        clock, settings = self.clock, self.settings
        again, since = 0, None                             # again: plans that got nowhere (not the waits); since when
        while not self.graph.finished and not self.quarantined:        # nobody can do its next step (None: somebody can)
            asked = clock.monotonic()
            await self.unpaused()
            if since is not None:
                since += clock.monotonic() - asked         # (the line on hold: not counted)
            self._advance()
            if not self.graph.ready():                     # its graph ended without every step carried out
                self._unfinished()
                return
            self._replan.clear()
            await self._fresh_travel()
            plan = await self.planner.make(self.graph, self.priority)
            if plan.signature() != self.signature:
                self.signature = plan.signature()
                await self.events.publish(PLAN_CHANGED, next=plan.head.task.id if plan.head else "",
                                          at=plan.head.agent if plan.head else "", steps=plan.steps, finish=plan.finish)
            head = plan.head
            if head is None:
                if settings.transport and self.docked_at is not None:
                    await self.carry(WAIT)                 # nothing to do next: off the dock meanwhile
                since = clock.monotonic() if since is None else since
                if clock.monotonic() - since < (settings.step_seconds if plan.waiting else settings.gone_seconds):
                    await self._wait(clock.now() + settings.again_seconds)
                    continue
                if (ended := self.not_topped_up(self.graph.ready()[0], plan.why)) is not None:
                    since = None
                    await self._ended_step(self.graph.ready()[0], ended)
                    continue
                self.history.append(Done(self.graph.ready()[0].id, "nobody", detail=plan.why))
                return
            since = None
            if settings.transport:
                if not await self.carry(head.agent, head) or self.paused or self.quarantined:
                    self.trace("plan", event="again", why=self.replan_why or ("paused" if self.paused else "quarantine"))
                    again += 0 if self.paused or self.quarantined else 1
                    if not (self.paused or self.quarantined) and self._given_up(again, head, self.replan_why):
                        return
                    continue
            else:
                if await self._wait(head.start - head.travel) or self.paused or self.quarantined:
                    self.trace("plan", event="again", why=self.replan_why or ("paused" if self.paused else "quarantine"))
                    continue
                if why := await self.planner.due(head.task.id, self.priority):
                    self.trace("plan", event="again", why=why)
                    again += 1
                    if self._given_up(again, head, why):
                        return
                    continue
                await self.move(head.agent, head.dock)
            done = await self.step(head)
            if done is None:                               # refused: planned again
                again += 1
                if self._given_up(again, head, "refused"):
                    return
                continue
            self.history.append(done)
            again = 0
            if done.outcome == "done":
                self.planner.done()
                if await self.topped_up(head.task, done):      # the step again, with what is missing
                    continue
                await self._ended_step(head.task, done, head.quote.covers)
            elif done.outcome == "quarantine":             # begun, and how it ended nobody knows: not done again (D17)
                self.quarantined = f"{done.step} in question: {done.detail}"
                self.decide("quarantine", done.step, alternatives=["do it again", "quarantine"], resource=done.resource,
                            criteria="a step begun whose end is not known: the unit's state is unconfirmed (D17)",
                            why=done.detail)
                self.planner.done()
                return
            else:
                left_out = self.planner.left_out.setdefault(head.task.id, set())
                left_out.add(head.agent)
                self.planner.done()
                if len(left_out) > settings.retries:
                    if hasattr(self.graph, "fail"):
                        self.graph.fail(head.task.id)
                    return

    async def _ended_step(self, task: Task, done: Done, covers=()) -> None:
        """A step carried out: its graph taken on by its results, the steps it covered done too, the unit judged."""
        for taken in self.graph.complete(task.id, done.results) or ():
            with self.correlated(step=task.id):
                self.decide(**taken)
        for step in self.graph.covered(covers):                # done there too (built in)
            self.graph.complete(step, {"covered_by": done.resource, "with": task.id})
            units.record(self, units.STEP, node=step, outcome="done", resource=done.resource,
                         resource_id=self.runtime.directory.id_of(done.resource), start=done.start, end=done.end,
                         detail=f"done with {task.id}")
            self.trace("step", event="covered", step=step, resource=done.resource, by=task.id)
        await self.judged(task, done)

    # What its steps' results say of the unit (``aaspire_mas.line.judged``; the baby line's say nothing) -----------------

    def weighed(self, task: Task, results: dict) -> dict:
        return results

    async def topped_up(self, task: Task, done: Done) -> bool:
        return False

    def not_topped_up(self, task: Task, why: str) -> Done | None:
        return None

    async def judged(self, task: Task, done: Done) -> None:
        pass

    def _advance(self) -> None:
        """Its graph taken on as far as it goes by itself (a process graph's handling, a bill of processes'
        decisions whose inputs are known), each journaled."""
        for taken in getattr(self.graph, "advance", lambda: [])():
            if taken["what"] == "handling":
                self.trace("plan", event="handling", processes=taken["chosen"], detail=taken["criteria"])
            else:
                self.decide(**taken)

    def _unfinished(self) -> None:
        detail = f"its steps ended without every one carried out (done: {', '.join(self.graph.done) or 'none'})"
        units.record(self, units.DEVIATION, what="not finished", detail=detail)
        self.trace("plan", event="not finished", detail=detail)

    def _given_up(self, again: int, head: Slot, why: str) -> bool:
        """Planned again more than ``replans`` times for one step (refused, given way, not carried; not the
        rounds it waited for a dock): given up, as it would otherwise plan for ever."""
        if again <= self.settings.replans:
            return False
        self.history.append(Done(head.task.id, "nobody", head.agent, detail=f"planned again {again} times (last: {why})"))
        return True

    async def _wait(self, until: float) -> bool:
        """Until ``until``; whether the plan is to be made again first."""
        left = until - self.clock.now()
        if left <= 0:
            return self._replan.is_set()
        try:
            await asyncio.wait_for(self._replan.wait(), left)
            return True
        except asyncio.TimeoutError:
            return False

    async def step(self, slot: Slot) -> Done | None:
        """The next step at the resource booked: called for, accepted, its result. None: it refused (not
        because busy), so the plan is made again."""
        clock, settings, task = self.clock, self.settings, slot.task
        initiator = Initiator(self)
        with self.correlated(step=task.id):
            asked = clock.monotonic()
            while True:
                round_ = await initiator.call(task.elements, to=[slot.agent], seconds=settings.answer_seconds)
                if round_.proposals:
                    break
                if not round_.busy or clock.monotonic() - asked > settings.step_seconds or self.paused or self.quarantined:
                    return None                            # planned again (its booking kept or given back then)
                await clock.sleep(settings.again_seconds)
            proposal = round_.proposals[0]
            start = clock.now()
            if start - slot.start > settings.late_seconds:
                await self.events.publish(LATE, step=task.id, resource=slot.agent, by=round(start - slot.start, 3))
                units.record(self, units.DEVIATION, what="late", node=task.id,
                             detail=f"started {start - slot.start:.1f} s later than booked at {slot.agent}")
            self.current, shuttle = task.id, self.shuttle
            self.trace("step", event="accepted", node=task.id, resource=slot.agent)
            if not await round_.accept(proposal):          # gone since it proposed: nothing was begun there
                self.current = None
                self.trace("step", event="not delivered", node=task.id, resource=slot.agent)
                return None
            result = await round_.result(settings.step_seconds)
            done = Done(task.id, "failed", slot.agent, start)
            if result is None:
                done.outcome, done.detail = "quarantine", f"{slot.agent} gave no result"
                await self.events.publish(SUSPECTED, resource=slot.agent, step=task.id)
            elif result.type == b.DONE:
                done.outcome = "done"
                done.results = self.weighed(task, units.results_of(result.elements))
                done.reconfigured = any(c.get("idShort") == "Reconfigured" and c.get("value") == "true"
                                        for r in result.elements for c in r.get("value", []))
            else:
                done.detail = "; ".join(t["text"] for e in result.elements for t in e.get("value", []) if isinstance(t, dict))
                if in_question(result):
                    done.outcome = "quarantine"
                elif self.off_shuttle is not None:         # in the gripper, on no shuttle: a person looks
                    done.outcome, done.detail = "quarantine", f"off its shuttle when it failed: {done.detail}"
            done.end = clock.now()
            self.trace("step", event=done.outcome, node=task.id, resource=slot.agent,
                       **({"detail": done.detail} if done.detail else {}))
            units.record(self, units.STEP, node=task.id, outcome=done.outcome, resource=slot.agent,
                         resource_id=self.runtime.directory.id_of(slot.agent), skill=task.skill, shuttle=shuttle,
                         refines=task.refines or None, start=done.start, end=done.end,
                         reconfigured=done.reconfigured or None, detail=done.detail, results=done.results or None)
            self.current = None
            return done

    async def stop(self) -> None:
        if self.running and not self.finished.is_set():   # stopped before its end: its bookings given back
            try:
                await asyncio.wait_for(self.planner.release(), 5.0)
            except (asyncio.TimeoutError, Exception):      # noqa: BLE001 (they lapse by themselves)
                pass
        await super().stop()

    async def move(self, to: str, dock: Pose | None) -> None:
        """The unit carried to ``dock`` by its own shuttle (the baby line: the estimate's time)."""
        travel = self.settings.travel
        if travel is None or dock is None or self.at is None or dock == self.at:
            self.at = dock or self.at
            return
        start, seconds = self.clock.now(), travel.seconds(self.at, dock)
        distance = travel.distance(self.at, dock)
        with self.correlated(step=f"to {to}"):
            self.trace("move", to=to, distance=round(distance, 1), seconds=round(seconds, 3))
            await self.clock.sleep(seconds)
        self.moves.append(Move(to, start, self.clock.now(), distance))
        self.at = dock

    @property
    def begun(self) -> bool:
        """Whether a module began a step on it (its loading, say), however that ended."""
        return bool(self.current or self.in_question or any(d.outcome in ("done", "failed") or (d.outcome == "quarantine" and d.resource)
                                                             for d in self.history))

    @property
    def unloaded(self) -> bool:
        """Taken off the line by a step of its recipe (``Settings.unloads``, the Outfeed's robot; ``rejects``), or off its
        shuttle by one that did not come to its end."""
        return self.off_shuttle is not None or any(d.outcome == "done" and self._takes_off(d.step) for d in self.history)

    def _takes_off(self, step: str) -> bool:
        task = self.graph.tasks.get(step)
        return task is not None and task.skill in (self.settings.unloads, *self.settings.rejects)

    async def taken_off(self, step: str) -> None:
        """Its module has it off its shuttle and still works on the step (``aaspire_mas.protocols.handover``): the shuttle
        let go now, the result awaited as before. Only by a step that ends its way on the line."""
        if step != self.current or self.shuttle is None or not self._takes_off(step):
            return
        self.off_shuttle, self.shuttle, self.docked_at = self.shuttle, None, None
        self.trace("transport", event="off its shuttle", step=step, shuttle=self.off_shuttle)
        await self.events.publish(OFF_SHUTTLE, unit=self.unit, shuttle=self.off_shuttle, step=step)

    async def finish(self) -> None:
        await self.planner.release()
        if self.settings.transport:
            if self.shuttle is not None and not self.shuttle_out and not self.unloaded:
                # unloaded there; not finished, nobody is asked to take it off: out of the way, for a person
                await self.carry(OUTFEED if self.complete or self.settings.unattended else WAIT)
        elif self.complete and self.settings.exit is not None:
            await self.move("exit", self.settings.exit)
        if self.quarantined and not any(d.outcome == "quarantine" for d in self.history):
            self.history.append(Done(self.current or "", "quarantine", detail=self.quarantined))
        outcome = "quarantine" if self.quarantined and not self.complete else "rejected" if self.rejected \
            else "done" if self.complete else "failed"
        for d in self.history:                            # what kept it from its steps: deviations of its own
            if d.outcome == "nobody" or (d.outcome == "quarantine" and not d.resource):    # (else its step says it)
                units.record(self, units.DEVIATION, what=d.outcome, node=d.step, detail=d.detail)
        units.record(self, units.RELEASED, outcome=outcome)    # its own AAS sealed
        await self.events.publish(RELEASED, unit=self.unit, outcome=outcome,
                                  unloaded=self.unloaded or self.settings.unattended, begun=self.begun)
        await self.ended(outcome)
        self.finished.set()

    async def ended(self, outcome: str) -> None:
        """Its unit released (done, rejected, failed or quarantine): told to whoever needs to know (the AAS line's orderer)."""


    # Carried by the planar table ----------------------------------------------------------------------

    async def carry(self, to: str, slot: Slot | None = None) -> bool:
        """Its leg to ``to`` (a module's agent, ``wait`` or ``Outfeed``), as any step is asked for: called
        for at the transport agent (binding), accepted, carried. True once there; False if refused or
        failed (the plan is made again: its shuttle out of service, quarantine; the dock blocked, planned
        without it)."""
        landed = slot is not None and slot.task.landed       # (two steps at one dock: set down, or lifted, for the second)
        if to == self.docked_at and landed == self.landed:
            return True
        clock, settings = self.clock, self.settings
        elements = [requirement(TRANSPORTING), _prop("To", to), _prop("Step", slot.task.id if slot else to),
                    _prop("Start", float(slot.start if slot else clock.now())),
                    _prop("Duration", float(slot.end - slot.start if slot else 0.0)),
                    _prop("Priority", self.priority(slot.task.id if slot else None))]
        if landed:                                           # its process graph has the shuttle set down for the step
            elements.append(_prop("Landed", "true"))
        initiator = Initiator(self)
        with self.correlated(step=f"to {to}"):
            asked = clock.monotonic()
            while True:
                if slot is not None and self.paused:         # on hold: it sets off to no module (off a dock it may)
                    return False
                # Asked of its transport agent (found among every resource agent at its start)
                round_ = await (initiator.call(elements, to=[self.carrier], seconds=settings.answer_seconds) if self.carrier
                                else initiator.call(elements, key=b.EVERY_RESOURCE, seconds=settings.answer_seconds))
                mine = [p for p in round_.proposals if p.sender == self.carrier]
                await round_.reject(only=[p for p in round_.proposals if p.sender != self.carrier])
                if mine:
                    break
                refused = [r for r in round_.refusals if r.sender == self.carrier]
                busy = any(e.get("idShort") == "Busy" for r in refused for e in r.elements)
                if not busy or clock.monotonic() - asked > settings.step_seconds or self.quarantined:
                    return self._not_carried(to, _why(refused) or "no proposal from the transport agent")
                await clock.sleep(settings.again_seconds)
            proposal = mine[0]
            offer = {e.get("idShort"): e.get("value") for c in proposal.elements for e in c.get("value") or []}
            self.shuttle = int(offer["Shuttle"]) if offer.get("Shuttle") is not None else self.shuttle
            self.docked_at = None
            self.trace("transport", event="accepted", to=to, shuttle=self.shuttle)
            if not await round_.accept(proposal):
                return self._not_carried(to, "the transport agent is gone")
            self.carrying, self.leg, self.held_up, self.held_times = slot, round_, False, {}
            try:
                result = await round_.result(settings.step_seconds)
            finally:
                self.carrying, self.leg, self.held_up, self.held_times = None, None, False, {}
            if result is None or result.type != b.DONE:
                return self._not_carried(to, "no result in time" if result is None else _why([result]))
            done = {e.get("idShort"): e.get("value") for c in result.elements for e in c.get("value") or []}
            if done.get("Shuttle") not in (None, -1, "-1"):      # (the transport agent may have swapped it)
                self.shuttle = int(done["Shuttle"])
            if to == WAIT and all(done.get(k) is not None for k in ("X", "Y", "Rz")):   # where it waits
                self.at = (float(done["X"]), float(done["Y"]), float(done["Rz"]))
        self.docked_at, self.landed = (to, landed) if to not in (WAIT, OUTFEED) else (None, False)
        if slot is not None:
            self.at = slot.dock or self.at
        self.trace("transport", event="carried", to=to, shuttle=self.shuttle, at=list(self.at) if self.at else None)
        return True

    async def choose_again(self, why: str) -> None:
        """Its shuttle held up on the way to the module booked for its next step (its dock taken): the step
        quoted again at every module; one that finishes it sooner by more than ``switch_share`` of the time
        left (12.5) is chosen instead: the leg cancelled (the transport agent stops it, its
        shuttle stays where it is) and the plan made again, from the quotes. Once per step: switched, it
        waits at the new one (the user, 3 Dec: live, a unit switched back and forth three times in 9 s)."""
        slot = self.carrying
        if slot is None or slot.task.id in self.switched or self._choosing.locked():
            return
        async with self._choosing:
            now = self.clock.now()
            quotes = [q for q in await self.planner.quotes(slot.task, now, self.priority) if q.doable]
            if self.carrying is not slot or not self.held_up:
                return                                       # (there meanwhile, or moving on)
            # the travel from where its shuttle is (the table's times), not from its last dock
            options = {q.agent: self.planner.option(slot.task, q, now, self.at, seconds=self.held_times.get(q.agent))
                       for q in quotes}
            booked = options.get(slot.agent)
            best = min(options.values(), key=lambda o: (o.finish, o.quote.agent), default=None)
            if booked is None or best is None or best.quote.agent == slot.agent:
                return
            if best.finish >= booked.finish - self.settings.switch_share * max(booked.finish - now, 0.0):
                return
            self.decide("switch", best.quote.agent, alternatives=[o.summary(now) for o in options.values()],
                        criteria=f"its shuttle held up for {slot.agent}; {best.quote.agent} finishes {slot.task.id} "
                                 f"more than {self.settings.switch_share:.0%} of the time left sooner (12.5)",
                        step=slot.task.id, why=why, was=slot.agent)
            self.switched.add(slot.task.id)
            await self.leg.cancel()

    async def _fresh_travel(self) -> None:
        """The table's travel times as its transport agent quotes them (asked for Transporting to any dock: it
        learns them from its legs), asked again for the next plan once the last quote has expired; kept as they
        were if it does not answer."""
        if not self.carrier or self.clock.now() < self.travel_until:
            return
        elements = [requirement(TRANSPORTING), _prop("To", ANY_DOCK)]
        request = I40Message(QUOTE_REQUEST, self.address, "", new_id(), elements, QUOTE_REQUESTER, QUOTE_PROVIDER,
                             protocol=QUOTING)
        async for answer in self.ask(f"cap/{TRANSPORTING}/{self.carrier}", request, self.settings.answer_seconds):
            legs = legs_of(answer.elements)
            quote = next(iter(quotes_of([answer])), None)
            if legs is None or quote is None or not quote.doable:
                continue
            self.planner.travel = TableTravel.from_legs(legs, self.settings.travel)
            self.travel_until = quote.valid_until
            self.trace("transport", event="travel quoted", legs=len(legs), until=round(quote.valid_until, 3))
            return

    async def _pickup(self) -> float:
        """On no shuttle yet: in how many seconds one can be on the Infeed's dock for it, as its carrier quotes
        it (the shuttles coming home; 0 when it is on one, or nobody knows). Its first plan starts then, not
        now: a loading booked now while every shuttle is still out was late by the way home (7 Dec)."""
        if not self.carrier or self.shuttle is not None:
            return 0.0
        now = self.clock.now()
        task = Task("pickup", [f"cap/{TRANSPORTING}/{self.carrier}"], [requirement(TRANSPORTING), _prop("To", INFEED)])
        quotes = [q for q in await self.planner.quotes(task, now, self.priority) if q.doable]
        return max(0.0, quotes[0].earliest - now) if quotes else 0.0

    async def _find_carrier(self) -> str | None:
        """The transport agent: a quote for Transporting asked of every resource agent, the one that can
        (the named one, ``Settings.transport``, if none answers)."""
        task = Task("transport", [b.EVERY_RESOURCE], [requirement(TRANSPORTING)])
        for _ in range(3):
            quotes = [q for q in await self.planner.quotes(task, self.clock.now(), self.priority) if q.doable]
            if quotes:
                self.decide("carrier", quotes[0].agent, alternatives=[q.agent for q in quotes],
                            criteria="quoted Transporting (asked of every resource agent)")
                return quotes[0].agent
            await self.clock.sleep(self.settings.again_seconds)
        return self.settings.transport

    def _not_carried(self, to: str, why: str) -> bool:
        self.trace("transport", event="not carried", to=to, why=why)
        if "is blocked" in why and to not in (WAIT, OUTFEED):     # the dock: planned without it
            self.leave_out_blocked(to)
        elif "its shuttle" in why and "out of service" in why and not self.quarantined:
            self.shuttle_out = True
            self.quarantined = why
            self.decide("quarantine", "quarantine", alternatives=["wait", "quarantine"],
                        criteria="its shuttle cannot move", shuttle=self.shuttle)
        self.replan(f"not carried to {to}: {why}")
        return False


def _prop(name: str, value) -> dict:
    kind = "xs:double" if isinstance(value, float) else "xs:string"
    return {"modelType": "Property", "idShort": name, "valueType": kind, "value": str(value)}


def _why(messages) -> str:
    return "; ".join(t["text"] for m in messages for e in m.elements if e.get("idShort") == "Reason"
                     for t in e.get("value") or [] if isinstance(t, dict))


class FaultWatch(Cyclic):
    """Its shuttle out of service (the transport agent's ``ShuttleFault``) while it is not being carried
    (during a leg the leg's failure says it): its vial goes no further (a person takes it off)."""
    matches = NOTHING
    critical = False

    async def run(self) -> None:
        agent: RecipeProduct = self.agent
        event = await agent._faults.get()
        if event is not None and event.data.get("unit") == agent.unit and not agent.shuttle_out \
                and agent.off_shuttle is None:
            agent.shuttle_out = True
            agent.quarantined = f"its shuttle {event.data.get('shuttle')} is out of service ({event.data.get('detail')})"
            agent.decide("quarantine", "quarantine", alternatives=["wait", "quarantine"],
                         criteria="its shuttle cannot move", shuttle=event.data.get("shuttle"))
            agent.replan("its shuttle is out of service")


class HandoverWatch(Cyclic):
    """A module has a unit off its shuttle, its step still running (``HandedOver``): this unit, its shuttle let go."""
    matches = NOTHING
    critical = False

    async def run(self) -> None:
        agent: RecipeProduct = self.agent
        event = await agent._handed.get()
        if event is not None and event.data.get("unit") == agent.unit:
            await agent.taken_off(str(event.data.get("step") or ""))


class BlockWatch(Cyclic):
    """A dock blocked (a shuttle out of service on its dock: the transport agent's ``DockBlocked``):
    planned without it until it is free again (``blocked=False``: the shuttle back in service)."""
    matches = NOTHING
    critical = False

    async def run(self) -> None:
        agent: RecipeProduct = self.agent
        event = await agent._blocks.get()
        if event is None:
            return
        blocked = str(event.data.get("agent"))
        if event.data.get("blocked") is False:
            agent.dock_free(blocked)
            return
        agent.leave_out_blocked(blocked)
        if blocked == agent.planner.booked_at:
            agent.replan(f"{blocked} is blocked (a shuttle out of service on its dock)")


class Work(OneShot):
    matches = NOTHING

    async def run(self) -> None:
        agent: RecipeProduct = self.agent
        crashed = False
        try:
            await follow_line(agent)                      # (it may have halted while this one started)
            if agent.in_question is not None:             # restarted in the middle of a step (D17)
                agent.quarantined = f"{agent.in_question} in question after a restart: the unit's state is unconfirmed"
                agent.history.append(Done(agent.in_question, "quarantine", detail=agent.quarantined))
                agent.decide("quarantine", agent.in_question, alternatives=["go on", "quarantine"],
                             criteria="a step accepted without a result: its state is unconfirmed (D17)")
            else:
                await agent.go()
        except Exception:
            crashed = True                                # restarted by its supervisor: not finished
            raise
        finally:
            if not crashed and agent.running:
                await agent.finish()


class HeldWatch(Cyclic):
    """Its shuttle held up on the way to its next dock (the transport agent's ``LegHeldUp``): that
    dock chosen again at once (``choose_again``), and every ``held_seconds`` while it is; moving on again (``held=False``), no longer."""
    matches = NOTHING
    critical = False

    async def run(self) -> None:
        agent: RecipeProduct = self.agent
        event = await agent._held.get(agent.settings.held_seconds if agent.held_up else None)
        if event is None and agent.held_up:
            await agent.choose_again("still held up")
        if event is None or event.data.get("unit") != agent.unit or agent.carrying is None:
            return
        if event.data.get("held") is False:
            agent.held_up, agent.held_times = False, {}
        else:
            agent.held_up, agent.held_times = True, dict(event.data.get("times") or {})
            await agent.choose_again(f"held up for {event.data.get('agent')}")


class Watch(Cyclic):
    """Line events that touch the plan: a resource booked that was reconfigured (quotes change), failed
    a step, went down or ran low on stock; a resource restocked (it can be had again)."""
    matches = NOTHING
    critical = False

    async def run(self) -> None:
        agent: RecipeProduct = self.agent
        event = await agent._events.get()
        if event is None:
            return
        source = str(event.data.get("agent") or event.source)
        if event.kind == MODULE_STATE and event.data.get("state") != "Execute":
            return                                       # a fault comes as ModuleFault; back in Execute: below
        if event.kind in (RECONFIGURED, RELOCATED, MODULE_STATE, RESTOCKED) or source == agent.planner.booked_at:
            agent.replan(f"{event.kind} from {source}")
