"""A resource agent: one per module (and per shuttle). It answers for its module: quotes, proposals,
bookings, and the steps it wins, creating a skill its module lacks when that is what it takes.

**Start-up** (``prepare``): its AAS must be a module's; its executor is made; its module is brought to
Execute (``aaspire_mas.protocols.modules``: if it does not get there, ``ModuleFault`` is broadcast and the
agent is not ready, its supervisor tries again); its capability keys come from the vocabulary's taxonomy (``cap/Filling/BottomUpFilling/<agent>``: a query for
``cap/**/Filling/**`` reaches it). **Ready** (``setup``): it serves its keys (calls for proposals and
quote requests as queries), ``planning/<agent>`` when it can plan skills, and its booking list; it
takes calls, decisions and bookings in its inbox; it publishes its state.

**What it can do for a required capability** (``assess``), the same for a quote and a proposal:

1. a built skill covers it: **Ready**, at the earliest start its booking list allows;
2. a described skill covers it (saved by the skill editor, not built): **AfterReconfiguration**, its
   setup first;
3. no skill covers it but the requirement is a process capability and the agent has a planner: it
   **plans** one (modplan) **in the background**, one plan at a time, and meanwhile refuses as busy
   ("planning a skill for it: ask again"; a quote says Busy), so planning is never on a call's
   deadline; the plan is kept per requirement, and the next call gets **AfterReconfiguration** with
   the setup time, or **CannotDo** with modplan's why;
4. busy (a step running, a proposal waiting for its decision): **Busy**; the module unavailable:
   **Unavailable**; otherwise **CannotDo** with the reasons.

A refusal only for its own state (a full shuttle, custody) never makes it plan. The policy is asked
before it offers (``offer``), reconfigures (``reconfigure``) and runs (``run``).

**Nothing is created on a quote or a proposal**: a reconfiguration is done only when a proposal that
needs one is accepted (the proposal is binding, VDI/VDE 2193-2). It is journaled as a decision (what,
for which unit and step, planned or described), its window is placed after the firm bookings so it
never takes the module from a unit already promised a slot, and ``Reconfigured`` tells the line that
its quotes changed. A failed step is ``StepFailed``.

**How long a step takes** (``aaspire_mas.protocols.timing``): its skill's ``ExpectedDuration`` in the module's AAS for
the step's values, corrected by the runs it measured (a running mean, published in its state); without one, what it
measured; never run, what the requester expects.

**Stock** (``aaspire_mas.protocols.stock``): what its skills use up or fill (stoppers, a robot's nest),
counted per run that ended well; a skill that draws on an empty stock is **Unavailable**, the call to
refill or empty it goes out as ``StockLow`` once it runs low, and a person's ``refill`` order brings it
back. A skill whose Start takes ``Slot`` and ``Nest`` is given the nest's next slot.

Custody (vocabulary 0.7): the agent keeps which products its resource has, from the Receiving it
carried out to the Releasing, as a lease the product agent's calls renew (``CUSTODY_SECONDS``).
"""
from __future__ import annotations

import asyncio
import json
from typing import Awaitable, Callable

from aaspire_mas import Agent
from aaspire_mas.agent import NotReady
from aaspire_mas.protocols import bidding as i40
from aaspire_mas.protocols import bookings, quotes
from aaspire_mas.protocols.bookings import (BOOKING, DONE as BOOKING_DONE, FAILED as BOOKING_FAILED, STARTED, fit,
                                            BookingList, Bookings, answer as answer_booking)
from aaspire_mas.protocols.cnp import Awards, Calls, InQuestion, serve_calls, serve_work
from aaspire_mas.protocols.events import RECONFIGURED, RELOCATED, STEP_FAILED, Events
from aaspire_mas.protocols.handover import HandingOver
from aaspire_mas.governance import PAUSE, PUT_BACK, TAKE_OUT
from aaspire_mas.protocols.planning import timing_of
from aaspire_mas.protocols.modules import (ABORT, MODULE_FAULT, MODULE_STATE, RECOVER, RELEASE_MODULE, SET_MODE, STOP_MODULE, ModuleWatch,
                                           Moduled, SimulatedModule, name as state_name)
from aaspire_mas.protocols.refill import REFILLING, Refilled
from aaspire_mas.protocols.stock import REFILL, RESTOCKED, SET_STOCK
from aaspire_mas.protocols.timing import SkillTiming
from aaspire_mas.protocols.travel import Docked
from aaspire_mas.protocols.quotes import (AFTER_RECONFIGURATION, BUSY, CANNOT_DO, QUOTE, QUOTING, READY,
                                          REQUEST as REQUEST_QUOTE, UNAVAILABLE, Quote)

from .aas import (HELD_BY, HOLDING, OCCUPANCY, AasServer, Offer, expected_duration, images, is_module, meanings, offer,
                  skill_element, start_inputs, state_element, state_of, submodel)
from .execute import Executor, Failed, rebuild, reconfigure

ROLE = i40.PROVIDER
# How long after the call's replyBy a proposal waits for its decision: the product agent decides once
# the product has been carried to the module.
DECISION_SECONDS = 300.0
# How long a resource keeps a product in its custody without hearing from the product's agent.
CUSTODY_SECONDS = 3600.0
SETUP_SECONDS = 30.0              # a reconfiguration's time, until measured (D11)
QUOTE_SECONDS = 60.0              # how long a quote is valid
OVERRUN_SECONDS = 1.0             # a step running longer than expected: not free for this long yet
LAB = "https://smartproductionlab.aau.dk/semantics/"
RUN_SKILL = "run skill"           # a person's order: one of these run between the units' steps, arguments {skill, arguments}
ON_DEMAND = ("FailNext", "FailEvery")   # an inspection module's, that make it reject; no other (they move nothing)
ON_DEMAND_SECONDS = 5.0           # how long such an order waits for the step under way
HANDLING = ("Receiving", "Releasing", "Transporting", "Buffering")     # carrying a unit, not a process

# A planner: (module, components, required capability container) -> the module's AAS with the planned
# skill described and its capabilities derived, and the skill's name. modplan's by default (``plan_skill``).
Planner = Callable[[dict, list[dict], dict], tuple[dict, str]]


def refusal(reasons: list[str], busy: bool = False) -> list[dict]:
    """The interaction elements of a refusal: why, and whether only because the module is busy."""
    found = [{"modelType": "MultiLanguageProperty", "idShort": "Reason",
              "value": [{"language": "en", "text": "; ".join(reasons)[:500]}]}]
    if busy:
        found.append({"modelType": "Property", "idShort": "Busy", "valueType": "xs:boolean", "value": "true"})
    return found


def plan_skill(module: dict, components: list[dict], required: dict) -> tuple[dict, str]:
    """The skill the module lacks for ``required``, planned and described, the module's capabilities derived anew, the
    way the central order manager does it (``modreg.adapt``): the capability states the product's values the skill was
    planned for, so a product with others is not run with it. NoSkill if there is none, with why."""
    from modreg import adapt
    from modreg.match import read
    requirement = read(required)
    if requirement is None:
        raise ValueError("the requirement names no capability")
    return adapt.plan_skill(module, components, requirement)


def capability_keys(module: dict, address: str) -> list[str]:
    """The keys the module's offered capabilities are served under: each class's path in the vocabulary's
    taxonomy, widest first (``cap/Filling/BottomUpFilling/<agent>``)."""
    from modreg.match import lineage, local, offered
    keys = []
    for capability in offered(module):
        for meaning in capability.meanings:
            if meaning.startswith(LAB):
                try:
                    path = list(reversed(lineage(local(meaning))))
                except Exception:                        # noqa: BLE001 (not in the vocabulary: its name alone)
                    path = [local(meaning)]
                key = "/".join(["cap", *path, address])
                if key not in keys:
                    keys.append(key)
    return keys


class Assessment:
    """What the resource can do for one requirement (see the module's description)."""

    def __init__(self, kind: str, offer: Offer | None = None, reasons: list[str] = (), setup: float = 0.0,
                 planned: tuple[dict, str] | None = None, busy: bool = False):
        self.kind, self.offer, self.reasons, self.setup, self.planned, self.busy = kind, offer, list(reasons), setup, planned, busy


class ResourceAgent(HandingOver, Refilled, Moduled, Docked, Agent):
    kind = "resource"
    protocols = ((i40.BIDDING, ROLE), (QUOTING, quotes.PROVIDER), (BOOKING, bookings.PROVIDER))
    controls = Agent.controls + (TAKE_OUT, PUT_BACK, RECOVER, ABORT, STOP_MODULE, SET_MODE, REFILL, SET_STOCK,
                                 REFILLING, RUN_SKILL, RELEASE_MODULE)

    def __init__(self, address: str, module: dict, executor_for: Callable[[dict], Executor],
                 server: str | None = None, management_host: str | None = None,
                 reconfigurer: Callable[["ResourceAgent"], Awaitable[list[str]]] | None = None,
                 components: list[dict] | None = None, planner: Planner | None = None,
                 setup_seconds: float = SETUP_SECONDS, runtime=None):
        super().__init__(address, runtime)
        self.module, self.executor_for = module, executor_for
        self.aas_id = next(iter(module.get("assetAdministrationShells") or []), {}).get("id", "")
        self.executor: Executor | None = None
        self.server, self.management_host, self.reconfigurer = server, management_host, reconfigurer
        self.components, self.planner, self.setup_seconds = components, planner, setup_seconds
        self.proposed: dict[str, tuple[Offer, float]] = {}   # by conversation: proposed, not decided; until when
        self.planned: dict[str, dict] = {}                   # by conversation: the module with a planned skill
        self._plans: dict[str, tuple[dict, str] | str] = {}  # by requirement: a plan, or why there is none
        self._planning: dict[str, asyncio.Task] = {}          # by requirement: being planned
        self._planner_lock = asyncio.Lock()                   # one plan at a time
        self.busy = False
        self.free_at = 0.0                                # when the step running is expected to end
        self._skill = asyncio.Lock()                         # one skill at a time: a step's, or one on demand
        self.available = True                                # the module can be used (else: Unavailable)
        self.dock: tuple[float, float, float] | None = None   # where a shuttle hands it the product
        self.custody: dict[str, float] = {}    # the product agents whose products it has: until when
        self.bookings = BookingList()
        self.timing = SkillTiming()                         # how long its skills took, beside what the AAS expects
        self.keys: list[str] = []
        self.log: list[str] = []
        self.events = Events(self)
        self.context.update(resource=self.name)

    @property
    def name(self) -> str:
        return self.module["assetAdministrationShells"][0]["idShort"]

    def note(self, line: str) -> None:
        self.log.append(line)

    # Start-up and interface ---------------------------------------------------------------------------

    async def prepare(self) -> None:
        if not is_module(self.module):
            raise NotReady(f"{self.name}'s AAS is not a module's")
        try:
            self.executor = self.executor_for(self.module)
        except Exception as e:                           # noqa: BLE001 (it runs, its module cannot be used)
            self.available = False
            self.note(f"no executor: {type(e).__name__}: {e}")
        self._port = self.executor if self.executor is not None and hasattr(self.executor, "bring_up") else None
        self.publishes(f"events/{MODULE_STATE}/{self.address}", f"events/{MODULE_FAULT}/{self.address}")
        await self.cut_off_before()
        await self.start_module()
        self.keys = capability_keys(self.module, self.address)

    def module_port(self):
        return getattr(self, "_port", None)

    def module_session(self, when: str) -> str:
        return self.address if getattr(self.module_port(), "holds", False) else super().module_session(when)

    def same_module(self, previous: "ResourceAgent") -> None:
        """Started in the place of ``previous``: a simulated module goes on as it is, as a real one does."""
        port = previous.module_port()
        if isinstance(getattr(port, "module", None), SimulatedModule):
            self._port = port

    async def _let_go(self) -> None:
        """A module it holds given free (occupied again with its next step), once no step runs."""
        port = self.module_port()
        if port is not None and hasattr(port, "let_go"):
            async with self._skill:
                await port.let_go()

    async def stop(self) -> None:
        await super().stop()
        port = self.module_port()
        if port is not None and hasattr(port, "close"):
            await port.close()

    @property
    def executor(self) -> Executor | None:
        return self.__dict__.get("_executor")

    @executor.setter
    def executor(self, new: Executor | None) -> None:
        # One module: a new executor for it (after a reconfiguration, a changed AAS) shares the simulated
        # module's state the agent brought up and watches (a real module's state is the module's own).
        port = getattr(self, "_port", None)
        if new is not None and isinstance(getattr(new, "module", None), SimulatedModule)                 and isinstance(getattr(port, "module", None), SimulatedModule):
            new.module = port.module
        elif new is not None and new is not port and getattr(port, "holds", False) and getattr(new, "holds", False):
            port.take_over(self.module)                       # the link that holds it stays
            new = port
        self.__dict__["_executor"] = new

    async def setup(self) -> None:
        for behaviour in (Calls(), Awards(), Bookings(), ModuleWatch()):
            self.add_behaviour(behaviour)
        for key in self.keys:
            await serve_calls(self, key)
        if self.can_plan:
            await serve_calls(self, f"planning/{self.address}")
        await serve_work(self)
        await self.serve(f"resource/{self.address}/bookings", self._bookings)
        self.publishes(f"resource/{self.address}/state", f"events/{RECONFIGURED}/{self.address}",
                       f"events/{STEP_FAILED}/{self.address}", f"events/{RELOCATED}/{self.address}")
        await self.resume_stock()
        await self.publish_state()
        self.rest_awaited()
        await self.start_asking()

    def at_work(self) -> bool:
        return bool(self.busy or self.unconfirmed)

    def hold(self, what: tuple[str, str] | None, until: float = 0.0) -> None:
        self.busy, self.free_at = what is not None, until

    @property
    def can_plan(self) -> bool:
        """It has a planner, a way to its components, and a process capability of its own (a shuttle or
        the table, which carry units, plan no process skill)."""
        return (self.planner is not None and (self.components is not None or self.server is not None)
                and any(not k.split("/")[1] in HANDLING for k in self.keys))

    def describe(self) -> dict:
        skills = submodel(self.module, "Skills")
        return {"resource": self.name, "capabilities": self.keys, "planning": self.can_plan,
                "skills": [{"name": s["idShort"], "deployment": next((e.get("value") for e in s.get("value") or []
                                                                     if e.get("idShort") == "Deployment"), None)}
                           for s in (skills or {}).get("submodelElements") or [] if isinstance(s.get("value"), list)],
                "dock": self.dock}

    async def publish_state(self) -> None:
        now = self.clock.now()
        state = {"resource": self.name, "available": self.available, "busy": self.busy, "clear": self.clear, "time": now,
                 "unconfirmed": list(self.unconfirmed) if self.unconfirmed else None,
                 "module": state_name(self.module_state) if self.module_port() else None,
                 "mode": self.unit_mode, "taken_out": self.taken_out,
                 "connected": self.connected, "waits_for_reset": self.waits_for_reset,
                 "dock": list(self.dock) if self.dock else None, "stock": self.stock_state(),
                 "holds": sorted(self.holds()), "bookings": [b.__dict__ for b in self.bookings.live(now)],
                 "timing": self.timing.state()}
        await self.runtime.transport.publish(f"resource/{self.address}/state", json.dumps(state).encode(),
                                             keep=True, history=1)

    async def _bookings(self, request) -> bytes:
        return json.dumps([b.__dict__ for b in self.bookings.live(self.clock.now())]).encode()

    # Custody ------------------------------------------------------------------------------------------

    def holds(self) -> set[str]:
        """The product agents whose products it has (a lapsed lease no longer counts)."""
        now = self.clock.now()
        for product in [p for p, until in self.custody.items() if until < now]:
            del self.custody[product]
            self.note(f"custody of {product} lapsed")
        return set(self.custody)

    def state(self, product: str, given: dict) -> dict:
        """What a call's Pre constraints are checked against: the product's state as given, and
        the resource's custody (it has this product; how many it has)."""
        held = self.holds()
        if product in held:
            self.custody[product] = self.clock.now() + CUSTODY_SECONDS     # its agent is there: renewed
        return {**given, HOLDING: product in held, OCCUPANCY: float(len(held))}

    def reserved(self) -> bool:
        """A proposal waits for its decision (one whose decision is late no longer counts)."""
        now = self.clock.now()
        for conversation in [c for c, (_, until) in self.proposed.items() if until < now]:
            del self.proposed[conversation]
            self.planned.pop(conversation, None)
        return bool(self.proposed)

    # What it can do -----------------------------------------------------------------------------------

    async def assess(self, required: dict, product: str, given: dict) -> Assessment:
        if not self.available or self.paused:
            return Assessment(UNAVAILABLE, reasons=[f"{self.name} is {'paused' if self.paused else 'unavailable'}"])
        if self.connected is False:
            return Assessment(UNAVAILABLE, reasons=[f"{self.name}'s module is disconnected from the line"])
        if not self.module_ok:
            waits = ", it waits for a person's reset" if self.waits_for_reset else ""
            return Assessment(UNAVAILABLE, reasons=[f"{self.name}'s module is {state_name(self.module_state)}{waits}"])
        found = offer(self.module, required, self.state(product, given), frozenset({OCCUPANCY}))
        if isinstance(found, Offer):
            found.dock = self.dock
            if why := self.out_of_stock(found.skill):         # until refilled: a unit asks again (busy)
                return Assessment(UNAVAILABLE, reasons=[why], busy=True)
            if not found.built and (refused := self.permitted("offer", resource=self.name, skill=found.skill, built=False)):
                return Assessment(CANNOT_DO, reasons=[refused])
            return Assessment(READY if found.built else AFTER_RECONFIGURATION, found,
                              setup=0.0 if found.built else self.setup_seconds)
        if found.busy or not self.can_plan or not self._process(required):
            return Assessment(CANNOT_DO, reasons=list(found), busy=found.busy)
        if refused := self.permitted("reconfigure", resource=self.name, planned=True):
            return Assessment(CANNOT_DO, reasons=[*found, refused])
        planned = self._plan(required)
        if planned is None:
            return Assessment(BUSY, reasons=[*found, "planning a skill for it: ask again"], busy=True)
        if isinstance(planned, str):
            return Assessment(CANNOT_DO, reasons=[*found, f"no skill planned: {planned}"])
        module, skill = planned
        again = offer(module, required, self.state(product, given), frozenset({OCCUPANCY}))
        if not isinstance(again, Offer):
            return Assessment(CANNOT_DO, reasons=[*found, f"{skill} planned, and still: {'; '.join(again)}"])
        again.dock = self.dock
        return Assessment(AFTER_RECONFIGURATION, again, setup=self.setup_seconds, planned=planned)

    @staticmethod
    def _process(required: dict) -> bool:
        """A process capability (one a product requires of a module), not custody or transport."""
        from aaspire_mas.line.aas import at
        meaning = next(iter(meanings(at(required, "Capability"))), "")
        return meaning.rsplit("/", 1)[-1] not in HANDLING

    def _plan(self, required: dict) -> tuple[dict, str] | str | None:
        """A skill planned for ``required`` (kept per requirement), or why there is none; None while it
        is being planned (started in the background if it was not)."""
        key = json.dumps(required, sort_keys=True)
        if key in self._plans:
            return self._plans[key]
        if key not in self._planning:
            self._planning[key] = self.spawn(self._planned(key, required), "plan")
        return None

    async def _planned(self, key: str, required: dict) -> None:
        async with self._planner_lock:
            try:
                if self.components is None:
                    from modsync.sources import load
                    _, self.components = await asyncio.to_thread(load, self.server, self.name)
                module = self.module
                found = await asyncio.to_thread(self.planner, module, self.components, required)
                if self.module is not module:            # reconfigured meanwhile: planned on the old AAS
                    return
                self._plans[key] = found
                self.note(f"planned {found[1]}")
            except OSError as e:                         # the AAS server away, say: no answer yet, planned when asked again
                self.note(f"not planned: {type(e).__name__}: {e}")
            except Exception as e:                       # noqa: BLE001 (NoSkill and the planner's errors: why)
                self._plans[key] = f"{type(e).__name__}: {e}"
            finally:
                self._planning.pop(key, None)

    async def plans_made(self, seconds: float = 600.0) -> None:
        """Until the plans under way are made (for tests and a quiet shutdown)."""
        if self._planning:
            await asyncio.wait(list(self._planning.values()), timeout=seconds)

    # The contract net ---------------------------------------------------------------------------------

    async def propose(self, call: i40.I40Message) -> i40.I40Message | None:
        if i40.expired(call, self.clock.now()):
            return None
        if not call.elements:
            return call.answer(i40.NOT_UNDERSTOOD, [], ROLE)
        found = await self.assess(call.elements[0], call.sender, state_of(call.elements[1:]))
        if found.offer is not None and (self.busy or self.unconfirmed or self.reserved() or self.helper_first(
                str(call.context.get("unit") or call.sender))):
            return call.answer(i40.REFUSE, refusal([f"{self.name} is busy with another step"], busy=True), ROLE)
        if found.offer is None:
            return call.answer(i40.REFUSE, refusal(found.reasons, found.busy), ROLE)
        until = (call.reply_by / 1000 if call.reply_by else self.clock.now()) + DECISION_SECONDS
        self.proposed[call.conversation] = (found.offer, until)
        if found.planned is not None:
            self.planned[call.conversation] = found.planned[0]
        self.note(f"proposed {found.offer.skill} for {call.conversation}")
        return call.answer(i40.PROPOSAL, [found.offer.element()], ROLE)

    async def answer(self, message: i40.I40Message) -> i40.I40Message | None:
        """A request served under its keys that is not a call: a quote request."""
        if message.type != REQUEST_QUOTE or not message.elements:
            return message.answer(i40.NOT_UNDERSTOOD, [], quotes.PROVIDER)
        return message.answer(QUOTE, [(await self.quote(message)).element()], quotes.PROVIDER)

    async def quote(self, request: i40.I40Message) -> Quote:
        """What it could do for the requested step and when: nothing reserved. How long the step takes is its
        skill's for the step's arguments (``ExpectedDuration`` in its AAS), else what the requester expects."""
        given = state_of(request.elements[1:])
        if any(e.get("idShort") == "Timing" for e in request.elements[1:]):   # the planner's (both lines)
            after, duration, priority = timing_of(request.elements[1:])
        else:                                                                  # the unit's state carrying it
            after, duration, priority = float(given.get("EarliestArrival", 0.0) or 0.0), float(given.get("Duration", 0.0) or 0.0), None
        for timing in ("EarliestArrival", "Duration"):
            given.pop(timing, None)
        found = await self.assess(request.elements[0], request.sender, given)
        now = self.clock.now()
        quote = Quote(found.kind, self.name, self.address, valid_until=now + QUOTE_SECONDS, reasons=found.reasons)
        if found.offer is not None:
            unit = request.context.get("unit") or request.sender      # bookings are the unit's, not its agent's
            quote.skill, quote.arguments, quote.dock = found.offer.skill, dict(found.offer.arguments), found.offer.dock
            own = self.timing.seconds(found.offer.skill,
                                      expected_duration(self.module, found.offer.skill, found.offer.arguments))
            quote.duration, quote.setup = own if own is not None else duration, found.setup
            # each window with the changeover on either side, so the unit's own fits between them with it
            quote.busy = [self.bookings.window(b) for b in self.bookings.blocking(now, unit, priority)]
            if self.unconfirmed and not self.busy:           # not known when it is free: asked again soon
                quote.busy.append((now, now + OVERRUN_SECONDS + self.bookings.changeover))
            if self.busy:                                    # the step running, longer than it was booked for too
                quote.busy.append((now, max(self.free_at, now + OVERRUN_SECONDS) + self.bookings.changeover))
            quote.earliest = fit(quote.busy, quote.setup + quote.duration, max(after, now))
            if self.busy or self.unconfirmed or quote.earliest > max(after, now):
                quote.kind = BUSY if found.kind == READY else found.kind
        return quote

    async def rejected(self, decision: i40.I40Message) -> None:
        self.proposed.pop(decision.conversation, None)
        self.planned.pop(decision.conversation, None)

    async def perform(self, accept: i40.I40Message) -> list[dict]:
        proposed, _ = self.proposed.pop(accept.conversation, (None, 0.0))
        planned = self.planned.pop(accept.conversation, None)
        if proposed is None:                                 # accepted after the proposal lapsed
            raise Failed(f"{self.name}'s proposal had lapsed")
        if not self.module_ok:                               # it stopped or was aborted since it proposed
            raise Failed(f"{self.name}'s module is {state_name(self.module_state)}")
        aborts = self._aborts
        unit, step = accept.context.get("unit", accept.sender), accept.context.get("step", "")
        done: list[str] = []
        begun = False
        own = self.timing.seconds(proposed.skill, expected_duration(self.module, proposed.skill, proposed.arguments)) \
            if proposed.skill else None
        self.free_at = self.clock.now() + (own or 0.0) + (0.0 if proposed.built else self.setup_seconds)
        try:
            self.busy = True
            self.step_begins(unit, step)
            await self.publish_state()
            if proposed.skill:
                if not proposed.built:
                    done = await self._reconfigure(proposed, planned, unit, step)
                if refused := self.permitted("run", resource=self.name, skill=proposed.skill, arguments=proposed.arguments):
                    raise Failed(refused)
                if self._aborts != aborts:                   # aborted while the skill was created
                    raise Failed(f"{self.name}'s module was aborted")
                self.bookings.mark(unit, step, STARTED)
                proposed.arguments.update(self.stock_arguments(proposed.skill, start_inputs(self.module, proposed.skill)))
                began = self.clock.monotonic()
                async with self._skill:
                    begun = True
                    self.executor.lifted = self.lifted
                    results = (await self.executor.run(proposed, session=accept.conversation)).results
                    begun = False
                took = self.clock.monotonic() - began
                try:                                         # (the step is done: what fails from here on does not fail it)
                    results = {**results, **images(self.module, results)}    # and where the image it judged by is read
                    self.timing.measured(proposed.skill, took,
                                         expected_duration(self.module, proposed.skill, proposed.arguments))
                except Exception as e:                       # noqa: BLE001
                    self._failed(f"after {proposed.skill}", e)
                try:
                    await self.stock_taken(proposed.skill)
                except Exception as e:                       # noqa: BLE001 (counted; that it is low was not told)
                    self._failed(f"the stock after {proposed.skill}", e)
            else:
                results = {}
            values = [{"modelType": "Property", "idShort": k, "valueType": "xs:string", "value": str(v)}
                      for k, v in results.items()]
            elements = [{"modelType": "SubmodelElementCollection", "idShort": "Result", "value": [
                {"modelType": "Property", "idShort": "Skill", "valueType": "xs:string", "value": proposed.skill},
                {"modelType": "Property", "idShort": "Reconfigured", "valueType": "xs:boolean", "value": str(bool(done)).lower()},
                {"modelType": "SubmodelElementCollection", "idShort": "Results", "value": values}]}]
            if HOLDING in proposed.effects:                  # the custody changes: who has the product now
                if proposed.effects[HOLDING]:
                    self.custody[accept.sender] = self.clock.now() + CUSTODY_SECONDS
                else:
                    self.custody.pop(accept.sender, None)
                elements.append(state_element({HELD_BY: self.name if proposed.effects[HOLDING] else ""}))
            self.bookings.mark(unit, step, BOOKING_DONE)
            self.note(f"carried out {proposed.skill or proposed.capability} for {accept.conversation}")
            return elements
        except asyncio.CancelledError:                           # stopped or crashed: the module may go on without it
            if begun:
                self.unconfirmed = (str(unit), str(step))
            raise
        except Exception as e:
            if isinstance(e, InQuestion):
                self.unconfirmed = (str(unit), str(step))
                self.rest_awaited()
            self.bookings.mark(unit, step, BOOKING_FAILED)
            self.note(f"failed {proposed.skill} for {accept.conversation}: {e}")
            await self.events.publish(STEP_FAILED, skill=proposed.skill, unit=str(unit), error=f"{type(e).__name__}: {e}"[:300])
            raise
        finally:
            self.busy = False
            self.step_ends()
            await self.publish_state()

    # Reconfiguration ----------------------------------------------------------------------------------

    async def _reconfigure(self, proposed: Offer, planned: dict | None, unit: str, step: str) -> list[str]:
        """Create the accepted skill on the module (planned by this agent, or described in its AAS)."""
        if refused := self.permitted("reconfigure", resource=self.name, skill=proposed.skill, planned=planned is not None):
            raise Failed(refused)
        self.decide(f"reconfigure for {proposed.skill}", proposed.skill,
                    alternatives=["reconfigure now", "refuse"], criteria="a proposal that needs it was accepted (binding)",
                    planned=planned is not None, unit=str(unit), step=step)
        before = self.module
        if planned is not None:
            self.module = planned                            # the planned skill described in the AAS
        try:
            done = await self.reconfigure(proposed.skill)
        except Exception:
            self.module = before                             # not created: the AAS as it was
            raise
        self.note(f"reconfigured for {proposed.skill}: {'; '.join(done)}")
        await self.update_module(self.module)
        await self.events.publish(RECONFIGURED, skill=proposed.skill, planned=planned is not None)
        return done

    async def update_module(self, module: dict) -> None:
        """Its module's AAS changed (reconfigured here, or changed on the server): plans made on the old
        one forgotten, new capability keys served, the interface told."""
        if module is not self.module:
            self.module = module
            self.executor = self.executor_for(module)
        self._plans.clear()
        self.keys = capability_keys(self.module, self.address)
        if self.running:
            for key in self.keys:
                if key not in self._serves:
                    await serve_calls(self, key)
            await self._announce("ready")

    async def control(self, action: str, arguments: dict) -> str | None:
        if action in (TAKE_OUT, PUT_BACK):
            self.available = action == PUT_BACK
            if action == TAKE_OUT:
                self.spawn(self._let_go(), "let go")            # (after the step under way: the order is answered now)
        elif action == RELEASE_MODULE:
            await self._let_go()
            return None
        elif action == RECOVER:
            return await self.recover()
        elif action == ABORT:
            return await self.abort_module(str(arguments.get("reason", "")))
        elif action == STOP_MODULE:
            return await self.stop_module()
        elif action == SET_MODE:
            return await self.set_mode(str(arguments.get("mode", "")))
        elif action in (REFILL, SET_STOCK):
            if refused := self.stock_order(action, arguments):
                return refused
            if action == REFILL:
                await self.was_refilled(arguments.get("stock"), arguments.get("helper"))
            await self.events.publish(RESTOCKED, stocks=self.stock_state())
            self.look_ahead()
        elif action == REFILLING:
            return await self.make_room(str(arguments.get("stock", "")), float(arguments.get("takes") or 0.0),
                                        str(arguments.get("helper") or "a person"))
        elif action == RUN_SKILL:
            return await self.on_demand(str(arguments.get("skill", "")), dict(arguments.get("arguments") or {}))
        else:
            found = await super().control(action, arguments)
            if action == PAUSE and found is None:
                self.spawn(self._let_go(), "let go")
            return found
        await self._announce(self.lifecycle)
        await self.publish_state()
        return None

    async def on_demand(self, skill: str, arguments: dict) -> str | None:
        """A skill of ``ON_DEMAND`` run for a person, between two units' steps; None, or why not."""
        if skill not in ON_DEMAND:
            return f"only {' and '.join(ON_DEMAND)} are run on demand, not {skill or 'nothing'}"
        if skill_element(self.module, skill) is None:
            return f"{self.name} has no skill {skill}"
        if self.executor is None or not self.module_ok:
            return f"{self.name}'s module is {state_name(self.module_state)}"
        try:
            given = {k: float(v) for k, v in arguments.items()}
            await asyncio.wait_for(self._skill.acquire(), ON_DEMAND_SECONDS)
        except (TypeError, ValueError):
            return f"{skill}'s arguments are numbers, not {arguments}"
        except asyncio.TimeoutError:
            return f"{self.name} is busy with a step: try again"
        try:
            await self.executor.run(Offer(self.name, "", skill, True, given), session=f"{self.address}-on-demand")
        except Exception as e:                           # noqa: BLE001 (why it did not run is the answer)
            return f"{skill} did not run: {type(e).__name__}: {e}"
        finally:
            self._skill.release()
        self.note(f"{skill} {given or ''} run on demand")
        return None

    async def reconfigure(self, skill: str) -> list[str]:
        """Create on the module what its AAS describes and its program lacks (``skill`` among it), and
        take the AAS as it is afterwards; what was done."""
        if self.reconfigurer is not None:
            return await self.reconfigurer(self)
        if not self.management_host:
            raise Failed(f"{skill} is only described, and {self.name} cannot reconfigure its module")
        if self.components is not None:                  # the module as this agent holds it (a planned skill)
            before = self.module
            done, self.module = await asyncio.to_thread(rebuild, before, self.components, self.management_host)
            if self.server:
                from modsync.sources import store
                done.append(f"recorded: {await asyncio.to_thread(store, self.server, self.module, before)}")
        elif self.server:
            done = await asyncio.to_thread(reconfigure, self.server, self.name, self.management_host)
            self.module = await asyncio.to_thread(AasServer(self.server).environment,
                                                  self.module["assetAdministrationShells"][0]["id"])
        else:
            raise Failed(f"{skill} is only described, and {self.name} cannot reconfigure its module")
        self.executor = self.executor_for(self.module)
        return done

    # Bookings -----------------------------------------------------------------------------------------

    async def booking(self, message: i40.I40Message) -> i40.I40Message:
        found = answer_booking(self.bookings, message, self.clock.now())
        await self.publish_state()
        return found
