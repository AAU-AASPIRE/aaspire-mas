"""A line of the web UI's simulation run while somebody watches: the run of ``simulate.one``, computed as it goes at the
pace of the wall clock (times a speed), telling what happens as it happens and taking a person's orders meanwhile: a module
unplugged, plugged in again at the same place or another, reset; a new one put on the table. What follows is the agents'
doing, as on the line (``line.manager``): the step under way fails and is done elsewhere, the vials that had booked it plan
again, the table takes a new route layout while it runs, and the module does nothing until a person resets it.

    python -m aaspire_mas.baby.simulate 1 live

The first line of its input is the line (``simulate``; beside it ``live``: {"starts": 48, "homes": 9}), each one after it an
order:

    {"do": "speed", "speed": 4}                              {"do": "pause"}      {"do": "go"}
    {"do": "unplug", "id": "Stoppering"}                     {"do": "reset", "id": "Stoppering"}
    {"do": "plug", "id": "Stoppering", "dock": [660, 600, -90]}
    {"do": "short", "id": "Filling"}                         (its next fill comes out short)
    {"do": "refill", "id": "Capping"}                        (by the person, at once; whoever was coming is told)
    {"do": "add", "module": {"id": "Capping 2", "kind": "capping", "dock": ..., "seconds": 9.4, "spread": 0.45}}

It says a JSON line at a time what is new up to ``t`` (s since the batch began), some five a second: ``units`` (the vials
that changed, whole), ``moduleSteps`` (the modules whose steps changed, with all their steps), ``moves`` ([shuttle, which one of
its moves, the move]: the last one is given again when it is stopped), ``messages``, ``modules`` (each change of a module:
``t``, ``id``, ``state``, ``dock``), ``stocks`` (what each module that keeps a stock has left, and who ``coming``: all of them,
when one changed), ``refills`` (each stay at a module to refill it, all of them), ``docks`` (the layout's, once it is another), ``counts``, ``said`` (to the person). What is
under way is told with the end it will have if nothing comes between (``open``). The first line is {"began": ...}, the last
{"result": ...}: the run as ``simulate.one`` gives one, with ``log.modules`` beside it. Undisturbed it is the run that the
same line and seed give without anybody watching.

A module's ``state``: ``on``; ``unplugged``; ``starting`` (plugged in: ``starts`` s until its computer answers); ``reset``
(there: it waits for a person's reset); ``homing`` (reset: ``homes`` s to Execute); ``joining`` (ready, and the table has no
dock for it yet); ``no dock`` (it cannot be served where it stands); ``at the module`` (a followed one is not in Execute).

**Real modules.** A module of the line may have a ``source``: ``shadow`` (it is simulated, and follows a real module: out of
the line while that is out of reach or not in Execute, its steps as long as that one's were) or ``real`` (its steps are run
by the real module, which a person's reset brings to Execute; until then it does nothing). The program that started this one
follows them (``aaspire_mas.simulation``, ``aaspire_mas.field``) and tells of them as orders do:

    {"do": "field", "id": "Filling", "real": {"connected": true, "state": 6, "took": ..., "sensors": ...}}
    {"do": "answer", "n": 3, "ok": true, "results": {"Weight": 2.0}}       to {"ask": {"n": 3, "what": "run", "id": "Filling"}}

``live.field`` has what is known of each at the start, by id. A row has it as ``real`` ([{"id", ...}]). With such a module the
run keeps to the wall clock: speed 1, no pause.
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import math
import queue
import sys
import threading
import time
from typing import Callable

from ..protocols.modules import EXECUTE, STOPPED, UNREACHABLE, ModuleError

EVERY_S = 0.2                         # wall seconds between two rows
BEHIND_S = 0.5                        # computing falls behind the clock by more: the clock waits for it
SPEEDS = (0.05, 100.0)
STARTS_S = 48.0                       # a module's Pi from power to its server answering (measured 22 Dec 2026: 48 s and more)
HOMES_S = 9.0                         # a reset, its axis homed (measured 22 Dec 2026: 8.6 s to the switch)
ON, UNPLUGGED, STARTING, RESET, HOMING, JOINING, NO_DOCK, AT_MODULE = ("on", "unplugged", "starting", "reset", "homing",
                                                                      "joining", "no dock", "at the module")
SHADOW, REAL = "shadow", "real"


class Live:
    def __init__(self, orders: "queue.Queue[dict | None]", tell: Callable[[dict], None], speed: float = 1.0,
                 starts: float = STARTS_S, homes: float = HOMES_S, wall: Callable[[], float] = time.monotonic,
                 field: dict | None = None):
        """``orders``: a person's, as they come (None: nobody is there any more); ``tell``: takes each row."""
        self.orders, self.tell, self.speed, self.wall = orders, tell, speed, wall
        self.starts, self.homes = starts, homes
        self.given = field or {}                      # by id: what is known of a module's real one at the start
        self.field: dict[str, dict] = {}              # by agent: the same, as it is now
        self.brought: set[str] = set()                # real modules that this run brought to Execute
        self.news: list[dict] = []                    # what the field told, to be passed on
        self.asks: dict[int, asyncio.Future] = {}     # asked of a real module, not answered yet
        self.asked = 0
        self.paused = False
        self.modules: list[dict] = []                 # every change of a module: the log's
        self.under_way: dict[str, dict] = {}          # by agent: the step it does now
        self.cutting: set[str] = set()                # agents whose step is being cut off
        self.standing: dict[str, tuple] = {}          # by agent: the dock where its module stands, or last stood
        self.starting: dict[str, asyncio.Task] = {}   # by agent: its computer's start
        self.homing: set[str] = set()
        self.refused: dict[str, str] = {}             # by agent: why the table has no dock for it
        self.said: list[dict] = []
        self.hung = False                             # said that nothing gets on
        self.tasks: set[asyncio.Task] = set()
        self._told = {"units": {}, "moduleSteps": {}, "moves": {}, "messages": 0, "modules": 0, "docks": None, "counts": None,
                      "lost": 0}

    async def prepare(self, stage) -> None:
        """Before the batch is ordered: the modules with a real one are as that is."""
        self.stage = stage
        for name, m in stage.module_of.items():
            if m.get("source") not in (SHADOW, REAL):
                continue
            agent, real = self._agent(name), self.given.get(m["id"]) or {"connected": False}
            self.field[name], self.standing[name], m["faultEvery"] = real, tuple(m["dock"]), 0
            self._takes(name, real)
            if m["source"] == REAL:
                agent.waits_for_reset = True
                agent.module.bring_up = functools.partial(self._bring_up, name)
            if not real["connected"]:
                self._down(name)
                await agent.connection(False, "its real module is out of reach")
                self._stands_at(name, None)
                await agent.relocate(None)
            elif (state := self._real_state(name)) != EXECUTE:
                self._down(name)
                agent.module._set(state, "as its real module")

    # The clock ----------------------------------------------------------------------------------------

    def begin(self, stage, told) -> None:
        """The batch is ordered: from here the run keeps pace with the wall clock."""
        self.stage, self.told = stage, told
        for agent, m in stage.module_of.items():
            self.standing[agent] = tuple(m["dock"])
            self._note(agent)
        self.loop, self.context = asyncio.get_running_loop(), contextvars.copy_context()       # (the agents' runtime)
        self._anchor(self.loop.time())
        self.next_row = self.wall()
        self.news = [{"id": stage.module_of[agent]["id"], **self.field[agent]} for agent in self.field]
        self.tell({"began": {"shuttles": [{"id": x, "start": list(stage.stand[x - 1])} for x in stage.driver.xbots],
                             "motion": {**stage.motion, "settle": 0}, "vials": stage.line["vials"],
                             "problems": list(stage.laid.problems)}})
        stage.planned.transport.on_layout = self._on_layout
        self.loop.pace = self._keep_pace

    def _anchor(self, now: float) -> None:
        self.from_sim, self.from_wall = now, self.wall()

    def _keep_pace(self, seconds: float) -> bool:
        """The loop's ``pace`` (clock.VirtualTimeLoop); once it fails or nobody is there, what is left goes at once."""
        try:
            return self._pace(seconds)
        except BaseException:
            self.loop.pace = None
            raise

    def _pace(self, seconds: float) -> bool:
        """Waits until the wall clock is where the next timer is."""
        due = self.loop.time() + seconds
        while True:
            if self._take(block=0.0, due=due):
                return self._acts(due)
            now = self.wall()
            if self.paused:
                left = math.inf
            else:
                left = (due - self.from_sim) / self.speed - (now - self.from_wall)
                if left < -BEHIND_S:
                    self._anchor(due)
            if now >= self.next_row:
                self.row()
                self.next_row = now + EVERY_S
            if left <= 0:
                return True
            if self._take(block=min(left, EVERY_S), due=due):
                return self._acts(due)

    def _acts(self, due: float) -> bool:
        """Something came in between two timers: it is that late on the line's clock too."""
        if not self.paused:
            here = self.from_sim + (self.wall() - self.from_wall) * self.speed
            self.loop.advance(max(0.0, min(here, due) - self.loop.time()))
        return False

    def _take(self, block: float, due: float) -> bool:
        """The next order, waited for up to ``block`` s; whether it has something to do on the line."""
        try:
            order = self.orders.get(timeout=block) if block > 0 else self.orders.get_nowait()
        except queue.Empty:
            return False
        if order is None:
            raise SystemExit(0)
        what = order.get("do") if isinstance(order, dict) else None
        if what in ("speed", "pause", "go"):
            speed = order.get("speed")
            if self.field:
                self.say("With real modules in it the run keeps to the real time", wrong=True)
                return False
            if what == "speed" and not (isinstance(speed, (int, float)) and SPEEDS[0] <= speed <= SPEEDS[1]):
                self.say(f"the speed is {SPEEDS[0]:g} to {SPEEDS[1]:g}", wrong=True)
                return False
            passed = 0.0 if self.paused else (self.wall() - self.from_wall) * self.speed
            self._anchor(min(self.from_sim + passed, due))
            self.speed, self.paused = speed if what == "speed" else self.speed, {"pause": True, "go": False}.get(what, self.paused)
            return False
        acts = {"unplug": self.unplug, "plug": self.plug, "reset": self.reset, "add": self.add, "short": self.short, "refill": self.refill,
                "field": self.follow,
                "answer": self._answered}
        if what not in acts:
            self.say(f"no such order: {what!r}", wrong=True)
            return False
        # What it leads to begins in this moment of the run, before the timer that is waited for.
        self.loop.call_soon(self._spawn, self._do(acts[what], order), context=self.context)
        return True

    def _spawn(self, doing) -> asyncio.Task:
        task = self.loop.create_task(doing)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def _do(self, act, order: dict) -> None:
        try:
            await act(order)
        except ValueError as e:
            self.say(str(e), wrong=True)

    def say(self, text: str, wrong: bool = False) -> None:
        self.said.append({"text": text[:300], **({"wrong": True} if wrong else {})})

    def still(self, seconds: float) -> None:
        """No vial has got on for so long: said once each time, the run goes on."""
        from .simulate import STILL_S
        if seconds > STILL_S and not self.hung:
            self.say(f"No vial has got on for {STILL_S:.0f} s", wrong=True)
        self.hung = seconds > STILL_S

    # What a person does -------------------------------------------------------------------------------

    def _of(self, order: dict) -> str:
        from .simulate import _agent
        found = order.get("id")
        agent = _agent(found) if isinstance(found, str) else ""
        if agent not in self.stage.module_of:
            raise ValueError(f"no module {found!r} on the line")
        return agent

    def _agent(self, name: str):
        return self.stage.planned.line.resources[name]

    def _here(self, name: str) -> bool:
        """Its module is connected (as far as anybody knows: it was there from the start, or is again)."""
        return self._agent(name).connected is not False

    async def unplug(self, order: dict) -> None:
        name = self._of(order)
        if name in self.field:
            raise ValueError(f"{order['id']} is a real module: it is unplugged where it stands")
        if name in self.starting:                     # before its computer answered: nobody has seen it
            self.starting.pop(name).cancel()
            self._note(name)
            return
        if not self._here(name):
            raise ValueError(f"{order['id']} is unplugged already")
        await self._gone(name, "unplugged")

    async def _gone(self, name: str, why: str) -> None:
        agent = self._agent(name)
        self._cut(name)
        self._down(name)
        self.refused.pop(name, None)
        await agent.connection(False, why)
        self._stands_at(name, None)
        await agent.relocate(None)
        self._note(name)

    def _cut(self, name: str) -> None:
        """The step it does now breaks off."""
        if (step := self.under_way.get(name)) is not None and name not in self.cutting:
            self.stage.cut.append({"at": name, "unit": step["unit"], "t0": step["start"], "t1": self.stage.clock.now(), "to": step["end"]})
            self.cutting.add(name)
            step["task"].cancel()

    def _down(self, name: str) -> None:
        if not any(a["at"] == name and a["t1"] is None for a in self.stage.away):
            self.stage.away.append({"at": name, "t0": self.stage.clock.now(), "t1": None})

    def _up(self, name: str) -> None:
        for a in self.stage.away:
            if a["at"] == name and a["t1"] is None:
                a["t1"] = self.stage.clock.now()

    async def plug(self, order: dict) -> None:
        name = self._of(order)
        if self._here(name) or name in self.starting:
            raise ValueError(f"{order['id']} is plugged in: unplug it first")
        self.standing[name] = self._dock(name, self.stage.module_of[name], order.get("dock") or list(self.standing[name]))
        if name in self.field:                        # said where it is put: it is back when the real one answers
            self._note(name)
            return
        self.starting[name] = self._spawn(self._starts(name))
        self._note(name)

    def _dock(self, name: str, m: dict, dock) -> tuple:
        """The dock where a module is put, checked: on the table, and nobody else there."""
        from .simulate import problem
        if why := problem({**self.stage.line, "recipe": [m["kind"]], "modules": [{**m, "dock": dock}]}):
            raise ValueError(why)
        for other, there in self.standing.items():
            if other != name and (self._here(other) or other in self.starting) and math.dist(there[:2], dock[:2]) < 100:
                raise ValueError(f"{self.stage.module_of[other]['id']} stands there")
        return tuple(dock)

    async def _starts(self, name: str) -> None:
        await self.stage.clock.sleep(self.starts)
        del self.starting[name]
        await self._agent(name).connection(True, "plugged in")
        self._note(name)
        await self._joins(name)

    async def reset(self, order: dict) -> None:
        """The person who plugged it in resets it: its axis homes, and it goes to Execute."""
        from aaspire_mas.governance import order as give_order
        from aaspire_mas.protocols.modules import RECOVER
        name = self._of(order)
        agent = self._agent(name)
        if not self._here(name) or name in self.homing:
            raise ValueError(f"{order['id']} is {'being reset' if name in self.homing else 'not there yet'}")
        if agent.module_ok:
            return
        if self.stage.module_of[name].get("source") == SHADOW:
            raise ValueError(f"{order['id']} follows a real module: that one is reset at the module")
        self.homing.add(name)
        self._note(name)
        before, agent.module.seconds = agent.module.seconds, self.homes / 4          # (Resetting to Execute: four changes)
        try:
            answer = await give_order(self.stage.transport, name, RECOVER, by="operator", why="plugged in again",
                                      seconds=agent.start_seconds)
        finally:
            agent.module.seconds = before
            self.homing.discard(name)
        if not answer["accepted"]:
            self.say(f"{order['id']}: {answer.get('why', 'not reset')}", wrong=True)
        elif agent.module_ok:
            self._up(name)
        self._note(name)

    async def short(self, order: dict) -> None:
        name = self._of(order)
        if self.stage.module_of[name]["kind"] != "filling" or self.stage.module_of[name].get("source") == REAL:
            raise ValueError(f"{order['id']} is no simulated filling module")
        self.stage.short_next.add(name)

    async def refill(self, order: dict) -> None:
        """The person watching refills the module, whoever was coming."""
        from aaspire_mas.governance import order as give_order
        from aaspire_mas.protocols.stock import REFILL
        name = self._of(order)
        for stock in list(self._agent(name).stocks):
            await give_order(self.stage.transport, name, REFILL, by="operator", why="refilled by hand", stock=stock)

    async def add(self, order: dict) -> None:
        """A module the line did not have: its agent starts, and it goes on as one plugged in."""
        from aaspire_mas.supervisor import PERMANENT, Child

        from . import SkillResource, planned_line, speaking_as
        from .simulate import SKILLS, _agent, keep, problem, skill_of
        stage, m = self.stage, order.get("module")
        there = [m2 for a, m2 in stage.module_of.items() if self._here(a) or a in self.starting]
        if why := problem({**stage.line, "recipe": [k for k in SKILLS if k in {x.get("kind") for x in [*there, m]
                                                                             if isinstance(x, dict)}], "modules": [*there, m]}):
            raise ValueError(why)
        name = _agent(m["id"])
        if name in stage.names:
            raise ValueError(f"the line has a {m['id']} already")
        dock = self._dock(name, m, m["dock"])

        def make(previous):
            agent = SkillResource(name, [skill_of(m)], None if previous is None else previous.dock,
                                  None if previous is None else previous.module, changeover=planned_line.CHANGEOVER_S)
            agent.connected = False if previous is None else previous.connected
            agent.waits_for_reset = True if previous is None else previous.waits_for_reset
            keep(agent, m, stage.line)
            if previous is not None:
                agent.stocks = previous.stocks
            return speaking_as(agent, planned_line.aas_id(f"{name}Module"))
        agent = await stage.planned.line.supervisor.supervise(Child(name, make, PERMANENT))
        if agent is None:
            raise ValueError(f"{m['id']}'s agent did not start")
        stage.planned.line.resources[name], stage.names[name], stage.module_of[name] = agent, m["id"], m
        self.standing[name] = dock
        stage.away.append({"at": name, "t0": stage.clock.now(), "t1": None})
        stage.behave(name, agent)
        self.starting[name] = self._spawn(self._starts(name))
        self._note(name)

    # Real modules -------------------------------------------------------------------------------------

    def _takes(self, name: str, real: dict) -> None:
        """Its steps take as long as the real module's were seen to."""
        took, m = real.get("took"), self.stage.module_of[name]
        if took and took["n"] >= 3 and 0.1 <= took["mean"] <= 600:
            m["seconds"], m["spread"] = took["mean"], took["spread"]
            m.pop("times", None)
            for skill in self._agent(name).skills.values():
                skill.duration = m["seconds"]

    def _real_state(self, name: str) -> int:
        """The state that its agent sees: a real module's is Stopped until this run has brought it to Execute."""
        if self.stage.module_of[name]["source"] == REAL and name not in self.brought:
            return STOPPED
        return self.field[name].get("state", UNREACHABLE)

    async def follow(self, order: dict) -> None:
        """What the real module does now."""
        name, real = self._of(order), order.get("real")
        if name not in self.field or not isinstance(real, dict):
            return
        agent, before = self._agent(name), self.field[name]
        self.field[name] = real
        self.news = [n for n in self.news if n["id"] != order["id"]] + [{"id": order["id"], **real}]
        self._takes(name, real)
        if not real["connected"]:
            self.brought.discard(name)
            if before["connected"]:
                await self._gone(name, "its real module is out of reach")
            return
        if real["state"] != EXECUTE and name not in self.homing:
            self.brought.discard(name)
        if not before["connected"]:
            await agent.connection(True, "its real module answers")
            await self._joins(name)
        if name not in self.homing and (state := self._real_state(name)) != agent.module.state:
            if state != EXECUTE:
                self._cut(name)
                self._down(name)
            agent.module._set(state, "as its real module")
        if self._state(name) == ON:
            self._up(name)
        self._note(name)

    async def ask(self, what: str, name: str) -> dict:
        """Something done by the real module; ModuleError: why not."""
        self.asked += 1
        n, answer = self.asked, self.loop.create_future()
        self.asks[n] = answer
        self.tell({"ask": {"n": n, "what": what, "id": self.stage.module_of[name]["id"]}})
        try:
            found = await answer
        finally:
            del self.asks[n]
        if not found.get("ok"):
            raise ModuleError(str(found.get("why") or "it did not do it"), found.get("state"))
        return found

    async def _answered(self, order: dict) -> None:
        if (answer := self.asks.get(order.get("n"))) is not None and not answer.done():
            answer.set_result(order)

    async def _bring_up(self, name: str, session: str, timeout: float) -> int:
        """A real module's ``bring_up``: the real module, occupied and in Execute."""
        await self.ask("bring up", name)
        self.brought.add(name)
        self._agent(name).module._set(EXECUTE, "as its real module")
        return EXECUTE

    # The table's layout -------------------------------------------------------------------------------

    def _stands_at(self, name: str, dock: str | None) -> None:
        """The transport agent told where a module stands now (``line.manager.Manager._place_on_table``)."""
        transport = self.stage.planned.transport
        found = {a: s for a, s in transport.docks.items() if a != name}
        if dock is not None:
            found[name] = dock
        transport.docks, transport.agents = found, {s: a for a, s in found.items()}

    def _served(self, name: str) -> tuple | None:
        """The dock of the table's layout where the module stands, if it has it."""
        spec = self.stage.planned.port.graph.spec["docks"].get(self.stage.module_of[name]["id"])
        dock = spec and spec["point"]
        return tuple(float(v or 0.0) for v in dock) if dock and math.dist(dock[:2], self.standing[name][:2]) < 1 else None

    async def _joins(self, name: str) -> None:
        """A module is there: at its dock at once where the table still has it, else once it has a new layout."""
        if self._served(name) is not None:
            await self._placed()
            return
        from planar.autolayout import lay_out
        from planar.lines import LineError
        stage = self.stage
        has = stage.planned.port.graph.spec["docks"]
        ends = {s: tuple(d["point"]) for s, d in has.items() if s in ("Infeed", "Outfeed", "Reject")}
        here = sorted((a for a in stage.module_of if self._here(a)), key=lambda a: (a == name, stage.module_of[a]["id"] not in has))
        docks = {**ends, **{stage.module_of[a]["id"]: self.standing[a] for a in here if a not in self.refused or a == name}}
        try:
            laid = lay_out(stage.planned.port.graph.routing, docks, stage.line["shuttles"])
            if laid.left_out:
                raise ValueError("; ".join(f"{s}: {why}" for s, why in laid.left_out.items()))
        except (ValueError, LineError) as e:
            self.refused[name] = str(e)
            self._note(name)
            self.say(f"The table cannot serve {stage.module_of[name]['id']} there: {e}", wrong=True)
            return
        self.refused.pop(name, None)
        self.wanted = laid
        await stage.planned.transport.lay_out(laid.spec)

    def _on_layout(self, taken: bool, why: str) -> None:
        if taken:
            self.stage.laid = self.wanted
            self._spawn(self._placed())
        else:
            self.say("The shuttles could not stand still for the new layout: tried again")
            waits = [a for a in self.stage.module_of if self._here(a) and self._agent(a).dock is None and a not in self.refused]
            if waits:
                self._spawn(self._joins(waits[-1]))

    async def _placed(self) -> None:
        """Every module that is there and has no dock yet: at its own, if the layout has it."""
        for name in list(self.stage.module_of):
            agent = self._agent(name)
            if self._here(name) and agent.dock is None and (dock := self._served(name)) is not None:
                self._stands_at(name, self.stage.module_of[name]["id"])
                await agent.relocate(dock)
                self._note(name)

    # What it does -------------------------------------------------------------------------------------

    def watched(self, name: str, agent):
        """The agent's way of doing a step, known while it is under way, and cut off when its module is unplugged."""
        from .resource import StepFailed
        plain = agent.execute
        if name in self.field and self.stage.module_of[name]["source"] == REAL:
            async def plain(_skill):
                try:
                    return (await self.ask("run", name)).get("results") or {}
                except ModuleError as e:
                    raise StepFailed(f"{self.stage.names[name]}: {e}") from e

        async def execute(skill):
            now = self.stage.clock.now()
            unit, step = agent.doing
            self.under_way[name] = {"unit": unit, "step": step, "start": now, "end": now + skill.duration,
                                    "task": asyncio.current_task()}
            try:
                return await plain(skill)
            except asyncio.CancelledError:
                if name not in self.cutting:
                    raise
                asyncio.current_task().uncancel()
                raise StepFailed(f"{self.stage.names[name]} left its step") from None
            finally:
                self.cutting.discard(name)
                del self.under_way[name]
        return execute

    def _state(self, name: str) -> str:
        agent = self._agent(name)
        if name in self.starting:
            return STARTING
        if not self._here(name):
            return UNPLUGGED
        if name in self.homing:
            return HOMING
        if name in self.field and self.stage.module_of[name]["source"] == SHADOW and agent.module.state != EXECUTE:
            return AT_MODULE
        if name in self.refused:
            return NO_DOCK
        if name in self.field and agent.module.state == EXECUTE:       # (its agent hears of it in a moment)
            return ON if agent.dock is not None else JOINING
        if agent.waits_for_reset or name in self.field:
            return RESET
        return ON if agent.dock is not None else JOINING

    def _note(self, name: str) -> None:
        """A module's state, if it is another than before."""
        id = self.stage.module_of[name]["id"]
        state = {"id": id, "state": self._state(name), "dock": list(self.standing[name])}
        before = next((m for m in reversed(self.modules) if m["id"] == id), None)
        if before is None or {**state, "t": before["t"]} != before:
            self.modules.append({"t": self.told.at(self.stage.clock.now()), **state})

    # What is told -------------------------------------------------------------------------------------

    def row(self) -> None:
        """What is new since the last one."""
        from .simulate import _messages, _move
        stage, told, before = self.stage, self.told, self._told
        told.read()
        now, n_of = stage.clock.now(), told.n_of()
        row: dict = {"t": told.at(now)}
        for s in self.under_way.values():             # (a real module may take longer than it was seen to)
            s["end"] = max(s["end"], now)
        doing = {n_of.get(s["unit"], 0): (name, s) for name, s in list(self.under_way.items())}

        units = []
        for n, u in enumerate(stage.batch.units, 1):
            unit, _ = told.unit(n, u)
            if n in doing:
                name, s = doing[n]
                span = [told.at(s["start"]), told.at(s["end"])]
                if name in stage.module_of:
                    unit["steps"].append({"kind": stage.module_of[name]["kind"], "at": stage.names[name], "t0": span[0],
                                          "t1": span[1], "open": True})
                else:
                    unit["loads" if name == "infeed" else "unloads"] = span
            if before["units"].get(n) != unit:
                before["units"][n] = unit
                units.append(unit)
        module_steps = []
        for agent, m in stage.module_of.items():
            steps = told.steps(agent, n_of)
            if (s := self.under_way.get(agent)) is not None:
                steps.append({"unit": n_of.get(s["unit"], 0), "t0": told.at(s["start"]), "t1": told.at(s["end"]), "open": True})
            if before["moduleSteps"].get(agent) != steps:
                before["moduleSteps"][agent] = steps
                module_steps.append({"id": m["id"], "kind": m["kind"], "steps": steps})

        moves, log = [], stage.driver.log
        for xid in stage.driver.xbots:                 # the last one told may have been stopped since
            last = before["moves"].get(xid)
            if last and (move := _move(self._on_table(last["row"]))) != last["move"]:
                last["move"] = move
                moves.append([xid, last["i"], move])
        for found in log[before.setdefault("rows", 0):]:
            xid = found[0]
            if found[2] - told.table <= 0:             # before the batch
                continue
            last = before["moves"].get(xid)
            i, move = last["i"] + 1 if last else 0, _move(self._on_table(found))
            before["moves"][xid] = {"i": i, "row": found, "move": move}
            moves.append([xid, i, move])
        before["rows"] = len(log)

        received = told.received[before["messages"]:]
        lost = stage.transport.lost[before["lost"]:]
        before["messages"], before["lost"] = len(told.received), len(stage.transport.lost)
        messages = _messages(told.sent, received, lost, stage.runtime.directory, stage.names, told.at)
        modules = self.modules[before["modules"]:]
        before["modules"] = len(self.modules)
        docks, counts = told.docks(), {**told.decided, "messages": told.messages}
        stocks, stays = (told.stocks(), told.refills()["stays"]) if stage.line.get("stock") else ([], [])
        for name, found in (("units", units), ("moduleSteps", module_steps), ("moves", moves), ("messages", messages),
                            ("modules", modules), ("docks", docks if docks != before["docks"] else None),
                            ("stocks", stocks if stocks != before.get("stocks", []) else None),
                            ("refills", stays if stays != before.get("refills", []) else None),
                            ("counts", counts if counts != before["counts"] else None), ("said", self.said), ("real", self.news)):
            if found:
                row[name] = found
        if "docks" in row:
            row["problems"] = list(stage.laid.problems)
        before["docks"], before["counts"], self.said, self.news = docks, counts, [], []
        before["stocks"], before["refills"] = stocks, stays
        self.tell(row)

    def _on_table(self, found: list) -> tuple:
        _, t0, t1, *rest = found
        return (t0 - self.told.table, t1 - self.told.table, *rest)

    def end(self, found: dict) -> dict:
        """The batch is done: the last of it told, and the run in full."""
        self.loop.pace = None
        for task in self.tasks:
            task.cancel()
        self.row()
        if "log" in found:
            found["log"]["modules"] = self.modules
        return found


def read(stream, orders: "queue.Queue[dict | None]") -> None:
    """The orders that come in, a JSON line each, until nobody is there any more."""
    for text in stream:
        try:
            orders.put(json.loads(text))
        except ValueError:
            orders.put({"do": text.strip()[:40]})
    orders.put(None)


def main(seed: int) -> int:
    from .simulate import one, problem
    line = json.loads(sys.stdin.readline() or "null")
    why = problem(line)
    given = {} if why else line.get("live", {})
    field = given.pop("field", {}) if isinstance(given, dict) else {}
    if not why and not (isinstance(given, dict) and set(given) <= {"starts", "homes", "speed"} and all(
            isinstance(v, (int, float)) and 0 <= v <= 600 for v in given.values())):
        why = "live: starts and homes in s, 0 to 600, and a speed"
    if why:
        print(why, file=sys.stderr)
        return 2
    orders: queue.Queue = queue.Queue()
    threading.Thread(target=read, args=(sys.stdin, orders), daemon=True).start()

    def tell(row: dict) -> None:
        sys.stdout.write(json.dumps(row, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    speed = min(max(given.pop("speed", 1.0), SPEEDS[0]), SPEEDS[1])
    if any(m.get("source") for m in line["modules"]):
        speed = 1.0
    tell({"result": one(line, seed, True, live=Live(orders, tell, speed, field=field, **given))})
    return 0
