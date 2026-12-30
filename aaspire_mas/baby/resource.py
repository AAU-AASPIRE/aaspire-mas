"""The baby line's resource agent: a module with named skills, no AAS and no matching. A skill is
offered by its name: the agent serves ``cap/<Skill>/<agent>`` for each, and a requirement names the
skill it needs (``Required``). It stands at a ``dock`` on the table (its transfer point: x, y, rz in
mm and degrees), which its quotes and proposals carry; ``relocate`` moves it (its interface says so,
``Relocated`` tells the units).

A skill is **built** (Ready) or only **described** (AfterReconfiguration: its setup time first); the
agent creates a described skill only when a proposal that needs it is accepted, journals that as a
decision and publishes ``Reconfigured``. It quotes from its booking list, proposes when it is free,
holds a proposal until its decision, runs an accepted step (its duration on the agent's clock),
publishes ``StepFailed`` when a step fails (``fails``: the next n runs fail, a fault for the tests),
and drops the bookings of a unit that was released. Its module is simulated (``SimulatedModule``):
brought to Execute in its start-up, watched while it runs, every change and fault broadcast
(``aaspire_mas.protocols.modules``). Orders: pause (it quotes Unavailable, proposes nothing), take out and
put back, recover (its module to Execute again after a fault), refill and stock (its stocks,
``aaspire_mas.protocols.stock``: a skill that draws on an empty one is Unavailable).
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
import json

from aaspire_mas import Agent, Cyclic
from aaspire_mas.agent import NotReady
from aaspire_mas.governance import PUT_BACK, TAKE_OUT
from aaspire_mas.message import I40Message
from aaspire_mas.protocols import bidding as b
from aaspire_mas.protocols import bookings, quotes
from aaspire_mas.protocols.bookings import (BOOKING, DONE as BOOKED_DONE, FAILED as BOOKED_FAILED, STARTED, BookingList,
                                            Bookings, fit)
from aaspire_mas.protocols.cnp import Awards, Calls, InQuestion, serve_calls, serve_work
from aaspire_mas.protocols.fill import volume_of
from aaspire_mas.protocols.handover import HandingOver, lifting
from aaspire_mas.protocols.events import RECONFIGURED, RELEASED, RELOCATED, STEP_FAILED, Events
from aaspire_mas.protocols.planning import timing_of
from aaspire_mas.protocols.modules import (ABORT, EXECUTE, MODULE_FAULT, MODULE_STATE, RECOVER, SET_MODE, STOP_MODULE,
                                           ModuleWatch, Moduled, SimulatedModule, name as state_name)
from aaspire_mas.protocols.refill import REFILLING, Refilled
from aaspire_mas.protocols.stock import REFILL, RESTOCKED, SET_STOCK, Stock
from aaspire_mas.protocols.travel import Docked
from aaspire_mas.protocols.quotes import AFTER_RECONFIGURATION, BUSY, CANNOT_DO, QUOTE, QUOTING, READY, REQUEST, UNAVAILABLE, Quote

DECISION_SECONDS = 60.0          # how long a proposal is held for its decision
QUOTE_SECONDS = 60.0             # how long a quote is valid
UNCONFIRMED_SECONDS = 1.0        # a step cut off, the module not seen at rest yet: not free for this long


class StepFailed(Exception):
    pass


class StepCutOff(StepFailed, InQuestion):
    """The step was begun and how it ended is not known: it is not done again."""


@dataclass
class Skill:
    name: str
    duration: float
    built: bool = True
    setup: float = 0.0               # creating it, when only described
    fails: int = 0                   # the next n runs fail
    covers: tuple[str, ...] = ()     # other skills it does too (a stoppering with its inspection built in)
    # On a module (``ModuleResource``): the capability whose skill it runs (default: the module's skill of
    # this name); its parameter values (the skill's defaults for the rest); or ``plan_for``: a skill of this
    # name planned for that capability with these values (modplan), giving ``results``.
    capability: str = ""
    values: dict = field(default_factory=dict)
    plan_for: str = ""
    results: tuple[str, ...] = ()
    # A dose: the volume (mL) its duration is for, and how fast it flows (mL/s); asked for another, it takes that much longer
    # or shorter.
    volume: float = 0.0
    flow: float = 0.0
    lifts: float = 0.0               # simulated: the product is off its shuttle after this share of the duration (0: not told)

    def dosing(self, volume: float | None) -> "Skill":
        """The skill as it does ``volume`` (None, or not a dose: as it is)."""
        if volume is None or not self.flow or volume == self.volume:
            return self
        return replace(self, volume=volume, duration=max(0.1, self.duration + (volume - self.volume) / self.flow))


@dataclass
class Run:
    unit: str
    step: str
    skill: str
    start: float
    end: float
    outcome: str
    reconfigured: bool = False


def required(skill: str) -> dict:
    """A requirement: the skill needed, by name."""
    return {"modelType": "Property", "idShort": "Required", "valueType": "xs:string", "value": skill}


LAB = "https://smartproductionlab.aau.dk/semantics/"
IDTA_CAPABILITY = "https://admin-shell.io/idta/CapabilityDescription/Capability/1/0"
IDTA_CONTAINER = "https://admin-shell.io/idta/CapabilityDescription/CapabilityContainer/1/0"


def requirement(capability: str) -> dict:
    """A required capability as the AAS line writes one (IDTA 02020: a container whose Capability means it), without
    values: what the transport is asked for on either line."""
    def ref(value):
        return {"type": "ExternalReference", "keys": [{"type": "GlobalReference", "value": value}]}
    return {"modelType": "SubmodelElementCollection", "idShort": capability, "semanticId": ref(IDTA_CONTAINER), "value": [
        {"modelType": "Capability", "idShort": "Capability", "semanticId": ref(IDTA_CAPABILITY),
         "supplementalSemanticIds": [ref(LAB + capability)]}]}


def required_of(elements: list[dict]) -> str:
    """The skill or capability asked for: a ``Required`` property (the baby line's), else the meaning of a required
    capability container's Capability (the AAS line's), by its name."""
    found = next((str(e.get("value")) for e in elements if e.get("idShort") == "Required"), "")
    if found:
        return found
    for element in elements:
        for c in element.get("value") if isinstance(element.get("value"), list) else ():
            if isinstance(c, dict) and c.get("modelType") == "Capability":
                means = [k.get("value", "") for r in c.get("supplementalSemanticIds") or [] for k in r.get("keys") or []]
                if means:
                    return means[0].rstrip("/").rsplit("/", 1)[-1]
    return ""


def reasons(why: str, busy: bool = False) -> list[dict]:
    found = [{"modelType": "MultiLanguageProperty", "idShort": "Reason", "value": [{"language": "en", "text": why}]}]
    if busy:
        found.append({"modelType": "Property", "idShort": "Busy", "valueType": "xs:boolean", "value": "true"})
    return found


class SkillResource(HandingOver, Refilled, Moduled, Docked, Agent):
    kind = "resource"
    protocols = ((b.BIDDING, b.PROVIDER), (QUOTING, quotes.PROVIDER), (BOOKING, bookings.PROVIDER))
    controls = Agent.controls + (TAKE_OUT, PUT_BACK, RECOVER, ABORT, STOP_MODULE, SET_MODE, REFILL, SET_STOCK, REFILLING)

    def __init__(self, address: str, skills: list[Skill], dock: tuple[float, float, float] | None = None,
                 module: SimulatedModule | None = None, changeover: float = 0.0, runtime=None,
                 stocks: list[Stock] = ()):
        """``changeover``: seconds between two units (on the table: one shuttle off the dock, the next on it),
        kept free between its bookings. ``stocks``: what its skills use up or fill."""
        super().__init__(address, runtime)
        self.stocks = {s.name: s for s in stocks}
        self.module = module if module is not None else SimulatedModule()
        self.skills = {s.name: s for s in skills}
        self.dock = dock
        self.bookings = BookingList(changeover=changeover)
        self.events = Events(self)
        self.proposed: dict[str, tuple[Skill, float]] = {}       # by conversation: the skill, until when
        self.volumes: dict[str, float | None] = {}                # and the volume asked of it, where it is a dose
        self.doing: tuple[str, str] | None = None                 # (unit, step) running now
        self.free_at = 0.0                                        # when the step running ends
        self.available = True
        self.runs: list[Run] = []
        self.context.update(resource=address)

    # Start-up and interface ---------------------------------------------------------------------------

    def key(self, skill: str) -> str:
        return f"cap/{skill}/{self.address}"

    def module_port(self):
        return self.module

    async def prepare(self) -> None:
        if not self.skills:
            raise NotReady(f"{self.address} has no skills")
        self.publishes(f"events/{MODULE_STATE}/{self.address}", f"events/{MODULE_FAULT}/{self.address}")
        await self.cut_off_before()
        await self.start_module()

    async def setup(self) -> None:
        for behaviour in (Calls(), Awards(), Bookings(), Released(), ModuleWatch()):
            self.add_behaviour(behaviour)
        for skill in self.skills:
            await serve_calls(self, self.key(skill))
        await serve_work(self)
        await self.serve(f"resource/{self.address}/bookings", self._bookings)
        self._released = await self.events.subscribe(RELEASED, history=False)
        self.publishes(f"resource/{self.address}/state", f"events/{RECONFIGURED}/{self.address}",
                       f"events/{STEP_FAILED}/{self.address}", f"events/{RELOCATED}/{self.address}")
        await self.resume_stock()
        await self.publish_state()
        self.rest_awaited()
        await self.start_asking()

    def at_work(self) -> bool:
        return bool(self.doing or self.unconfirmed)

    def hold(self, what: tuple[str, str] | None, until: float = 0.0) -> None:
        self.doing, self.free_at = what, until

    def describe(self) -> dict:
        return {"skills": [{"name": s.name, "built": s.built, "duration": s.duration, "setup": s.setup}
                           for s in self.skills.values()], "available": self.available,
                "module": state_name(self.module_state),
                "dock": list(self.dock) if self.dock else None}

    async def publish_state(self) -> None:
        now = self.clock.now()
        state = {"resource": self.address, "available": self.available, "paused": self.paused,
                 "module": state_name(self.module_state),
                 "mode": self.unit_mode, "taken_out": self.taken_out,
                 "dock": list(self.dock) if self.dock else None, "stock": self.stock_state(),
                 "doing": list(self.doing) if self.doing else None, "clear": self.clear, "time": now,
                 "unconfirmed": list(self.unconfirmed) if self.unconfirmed else None,
                 "bookings": [b.__dict__ for b in self.bookings.live(now)]}
        await self.runtime.transport.publish(f"resource/{self.address}/state", json.dumps(state).encode(), keep=True, history=1)

    async def _bookings(self, request) -> bytes:
        return json.dumps([b.__dict__ for b in self.bookings.live(self.clock.now())]).encode()

    # What it can do -----------------------------------------------------------------------------------

    def assess(self, name: str) -> tuple[str, Skill | None, str]:
        if not self.available or self.paused:
            return UNAVAILABLE, None, f"{self.address} is {'taken out' if not self.available else 'paused'}"
        if not self.module_ok:
            return UNAVAILABLE, None, f"{self.address}'s module is {state_name(self.module_state)}"
        skill = self.skills.get(name)
        if skill is None:
            return CANNOT_DO, None, f"{self.address} has no skill {name!r}"
        if why := self.out_of_stock(name):
            return UNAVAILABLE, None, why
        if not skill.built:
            refused = (self.permitted("offer", resource=self.address, skill=name, built=False)
                       or self.permitted("reconfigure", resource=self.address, skill=name, planned=False))
            if refused:
                return CANNOT_DO, None, refused
            return AFTER_RECONFIGURATION, skill, ""
        return READY, skill, ""

    def reserved(self) -> bool:
        now = self.clock.now()
        for conversation in [c for c, (_, until) in self.proposed.items() if until < now]:
            del self.proposed[conversation]
            self.volumes.pop(conversation, None)
        return bool(self.proposed)

    async def answer(self, message: I40Message) -> I40Message | None:
        """A quote request (served under its keys beside the calls)."""
        if message.type != REQUEST:
            return message.answer(b.NOT_UNDERSTOOD, [], quotes.PROVIDER)
        return message.answer(QUOTE, [self.quote(message).element()], quotes.PROVIDER)

    def quote(self, request: I40Message) -> Quote:
        kind, skill, why = self.assess(required_of(request.elements))
        now = self.clock.now()
        quote = Quote(kind, self.address, self.address, valid_until=now + QUOTE_SECONDS, reasons=[why] if why else [])
        if skill is not None:
            after, _, priority = timing_of(request.elements)
            quote.skill, quote.setup = skill.name, 0.0 if skill.built else skill.setup
            quote.duration = skill.dosing(volume_of(request.elements)).duration
            quote.dock, quote.covers = self.dock, list(skill.covers)
            unit = request.context.get("unit") or request.sender
            # each window with the changeover on either side, so the unit's own fits between them with it
            quote.busy = [self.bookings.window(b) for b in self.bookings.blocking(now, unit, priority)]
            if self.doing:
                quote.busy.append((now, self.free_at + self.bookings.changeover))
            elif self.unconfirmed:                           # not known when: asked again soon
                quote.busy.append((now, now + UNCONFIRMED_SECONDS + self.bookings.changeover))
            quote.earliest = fit(quote.busy, quote.setup + quote.duration, max(after, now))
            if kind == READY and quote.earliest > max(after, now) + 1e-9:
                quote.kind = BUSY
        return quote

    # The contract net ---------------------------------------------------------------------------------

    async def propose(self, call: I40Message) -> I40Message | None:
        if b.expired(call, self.clock.now()):
            return None
        kind, skill, why = self.assess(required_of(call.elements))
        if skill is None:
            return call.answer(b.REFUSE, reasons(why), b.PROVIDER)
        if self.doing or self.unconfirmed or self.reserved() or self.helper_first(
                str(call.context.get("unit") or call.sender)):
            return call.answer(b.REFUSE, reasons(f"{self.address} is busy", busy=True), b.PROVIDER)
        self.proposed[call.conversation] = (skill, self.clock.now() + DECISION_SECONDS)
        self.volumes[call.conversation] = volume_of(call.elements)
        return call.answer(b.PROPOSAL, [{"modelType": "SubmodelElementCollection", "idShort": "Offer", "value": [
            {"modelType": "Property", "idShort": "Resource", "valueType": "xs:string", "value": self.address},
            {"modelType": "Property", "idShort": "Skill", "valueType": "xs:string", "value": skill.name},
            {"modelType": "Property", "idShort": "Built", "valueType": "xs:boolean", "value": str(skill.built).lower()},
            {"modelType": "Property", "idShort": "Duration", "valueType": "xs:double",
             "value": str(skill.dosing(volume_of(call.elements)).duration)},
            {"modelType": "Property", "idShort": "Setup", "valueType": "xs:double", "value": str(skill.setup)},
            *self.dock_element()]}], b.PROVIDER)

    async def rejected(self, decision: I40Message) -> None:
        self.proposed.pop(decision.conversation, None)
        self.volumes.pop(decision.conversation, None)

    async def perform(self, accept: I40Message) -> list[dict]:
        skill, _ = self.proposed.pop(accept.conversation, (None, 0.0))
        volume = self.volumes.pop(accept.conversation, None)
        if skill is None:
            raise StepFailed(f"{self.address}'s proposal had lapsed")
        if not self.module_ok:                                   # it stopped or was aborted since it proposed
            raise StepFailed(f"{self.address}'s module is {state_name(self.module_state)}")
        aborts = self._aborts
        unit, step = str(accept.context.get("unit") or accept.sender), str(accept.context.get("step") or "")
        clock = self.clock
        started, reconfigured, begun = clock.now(), False, False
        self.doing = (unit, step)
        self.step_begins(unit, step)
        self.free_at = started + skill.dosing(volume).duration + (0.0 if skill.built else skill.setup)
        try:
            await self.publish_state()
            if not skill.built:
                await self.reconfigure(skill, unit, step)
                reconfigured = True
            if refused := self.permitted("run", resource=self.address, skill=skill.name, arguments={}):
                raise StepFailed(refused)
            if self._aborts != aborts:                           # aborted while the skill was built
                raise StepFailed(f"{self.address}'s module was aborted")
            self.bookings.mark(unit, step, STARTED)
            begun = True
            results = await self.execute(skill.dosing(volume))
            begun = False
            await self.stock_taken(skill.name)
            self.bookings.mark(unit, step, BOOKED_DONE)
            self.runs.append(Run(unit, step, skill.name, started, clock.now(), "done", reconfigured))
            return [{"modelType": "SubmodelElementCollection", "idShort": "Result", "value": [
                {"modelType": "Property", "idShort": "Skill", "valueType": "xs:string", "value": skill.name},
                {"modelType": "Property", "idShort": "Reconfigured", "valueType": "xs:boolean", "value": str(reconfigured).lower()},
                {"modelType": "SubmodelElementCollection", "idShort": "Results", "value": [
                    *({"modelType": "Property", "idShort": k, "value": str(v),
                       "valueType": "xs:double" if isinstance(v, float) else "xs:string"}
                      for k, v in results.items()),
                    {"modelType": "Property", "idShort": "Seconds", "valueType": "xs:double",
                     "value": str(round(clock.now() - started, 3))}]}]}]
        except asyncio.CancelledError:                           # stopped or crashed: the module may go on without it
            if begun:
                self.unconfirmed = (unit, step)
            raise
        except Exception as e:
            if isinstance(e, InQuestion):
                self.unconfirmed = (unit, step)
                self.rest_awaited()
            self.bookings.mark(unit, step, BOOKED_FAILED)
            self.runs.append(Run(unit, step, skill.name, started, clock.now(), "failed", reconfigured))
            await self.events.publish(STEP_FAILED, skill=skill.name, unit=unit, step=step, error=f"{type(e).__name__}: {e}"[:300])
            raise
        finally:
            self.doing = None
            self.step_ends()
            await self.publish_state()

    async def execute(self, skill: Skill) -> dict:
        """Run the skill; its results. Simulated: its duration on the clock."""
        await lifting(self.module.work(skill.duration), skill.lifts * skill.duration, self.lifted)
        if self.module.state != EXECUTE:
            raise StepCutOff(f"{self.address}'s module left Execute ({state_name(self.module.state)})")
        if skill.fails > 0:
            skill.fails -= 1
            raise StepFailed(f"{skill.name} failed on {self.address}")
        return {}

    async def build(self, skill: Skill) -> None:
        """Create the skill. Simulated: its setup time on the clock."""
        await self.clock.sleep(skill.setup)

    async def reconfigure(self, skill: Skill, unit: str, step: str) -> None:
        """Create the described skill: only now, a proposal that needs it having been accepted."""
        self.decide(f"reconfigure for {skill.name}", skill.name, alternatives=["reconfigure now", "refuse"],
                    criteria="a proposal that needs it was accepted (binding)", unit=unit, step=step, setup=skill.setup)
        await self.build(skill)
        skill.built = True
        await self.events.publish(RECONFIGURED, skill=skill.name, setup=skill.setup)
        await self._announce(self.lifecycle)                  # its interface: the skill built

    # Orders -------------------------------------------------------------------------------------------

    async def control(self, action: str, arguments: dict) -> str | None:
        if action in (TAKE_OUT, PUT_BACK):
            self.available = action == PUT_BACK
            await self._announce(self.lifecycle)
            await self.publish_state()
            return None
        if action == RECOVER:
            return await self.recover()
        if action == ABORT:
            return await self.abort_module(str(arguments.get("reason", "")))
        if action == STOP_MODULE:
            return await self.stop_module()
        if action == SET_MODE:
            return await self.set_mode(str(arguments.get("mode", "")))
        if action in (REFILL, SET_STOCK):
            if refused := self.stock_order(action, arguments):
                return refused
            if action == REFILL:
                await self.was_refilled(arguments.get("stock"), arguments.get("helper"))
            await self.events.publish(RESTOCKED, stocks=self.stock_state())
            await self.publish_state()
            self.look_ahead()
            return None
        if action == REFILLING:
            return await self.make_room(str(arguments.get("stock", "")), float(arguments.get("takes") or 0.0),
                                        str(arguments.get("helper") or "a person"))
        found = await super().control(action, arguments)
        await self.publish_state()
        return found


class Released(Cyclic):
    """A unit released: its bookings here dropped (its agent gave them back; this is in case it could not)."""
    critical = False

    async def run(self) -> None:
        agent: SkillResource = self.agent
        event = await agent._released.get()
        if event is not None and agent.bookings.drop(str(event.data.get("unit") or "")):
            await agent.publish_state()
