"""The line's state and commands, for the web UI (aaspire-internal plan-web-ui.md, section 4): the gateway.

The line has a state of its own, after PackML's on the line's level, and a unit mode (Production,
Maintenance, Manual), and takes seven commands, each with who gives it and why. Under the multi-agent orchestrator (``mas``) a command reaches the agents as people's
orders (``control/<agent>``, aaspire_mas.governance; each agent journals it before it carries it out), by
the agents' kinds as their interfaces say (``agent/<name>/interface``):

| Command | From | To | The orders |
| --- | --- | --- | --- |
| start | Idle | Execute | batches resumed: units admitted |
| hold | Execute | Held | units and batches paused: a unit finishes the step it runs, then waits; no unit admitted |
| unhold | Held | Execute | units and batches resumed |
| stop | Idle, Execute, Held | Stopping, then Stopped | batches paused (no unit admitted), units resumed: the ones on the line finish; once no unit is left, every machine stopped (a module's Stopping procedure, the table's legs ended); Stopped once every machine shows Stopped, else Aborted |
| abort | any (in Aborted: once more) | Aborted | at once, whatever runs: the stop under way ended, units and batches paused, every machine aborted (a module's skill with it) |
| reset | Stopped, Aborted | Resetting, then Idle | every machine recovered (Reset, Start: to Execute); from Aborted also the units on the line to quarantine (a step aborted under them: never on with a guess) |
| mode | Stopped, Aborted | the same | every machine put in the unit mode (``{"command": "mode", "mode": "Manual"}``): stopped, the mode set, left Stopped; in Maintenance and Manual released by its agent for an operator |

Outside Production the line is the operators' (BCO, refilling, reconfiguring, a product change): start and
reset are refused until it is put back in Production, so no agent admits, bids for or runs a step; abort is
taken in every mode. A mode is changed only while the line is Stopped or Aborted (a module's: brought
to Stopped first). A command the line takes is accepted even where an agent did not follow its order:
those are listed with why (``not_followed``), e.g. a module an operator still holds.

**One command at a time, but abort.** A command waits for the one under way; abort never waits: it is
taken at once, and a command whose orders were under way ends without entering its state (refused: "the line
was aborted while its orders were carried out"), as Aborted the line stays. The agents keep the abort too: a
bring-up, stop or mode change under way when it comes does not clear it (``protocols.modules``).

The stop is strict (the user, 17 Dec): the line is Stopped only when every machine shows it is
(``resource/*/state``: Stopped, or no machine of its own). A machine that refuses the order (a module already
Aborted, a fault, is refused: only a person's reset clears it), faults (Aborted), shows no state, or is not
Stopped ``stop_seconds`` after its answer aborts the line (every machine aborted, as by the abort command,
the entry ``aborted`` saying which did not stop); the operators then find why and reset. A machine taken out
of the line (``take out``: its operator's) is left as it is.

**Started again**, the gateway takes up the line where it was left (``resume``: its state, mode and
orchestrator kept on ``line/state``; a stop under way goes on, a reset under way counts as not done: Aborted),
and so does an agent: one started while the line is Stopped or Aborted does not bring its module up (the
line's reset does), one started outside Production puts its module in the line's mode and releases it.

(Confirmed by the user on 14 Dec: hold, stop and abort as above; the orchestrator switched only while the
line is stopped.) The orchestrator is switched (``mas`` or ``bt``) only in Idle or Stopped. On an abort each shuttle
finishes the straight move it is in and stands there; none is sent on until the line's reset (the emergency stop is what
stops at once).

**Under ``bt``** (25 Dec) the same commands go to bt-controller and the order manager, and the state and the machines are read there
(``aaspire_mas.behaviour_tree``, which says what each command does): start releases a Checked order, the abort begins no
further step but aborts no machine, and the unit mode is not the tree's to change. No agent is asked, none has to run.

The line's state is published (kept) on ``line/state`` for the web UI (zenoh-ts), and served over HTTP:

    GET  /line                       the state, the mode, the orchestrator, the agents by kind, each machine's
                                     state and mode (a module's agent, the table), the last commands; under bt also bt-controller's
                                     state and batch, and the orders that are Checked or run
    GET  /line/units                 under bt: where each unit is, what it waits for and since when, whose turn comes next at each
                                     module, the last schedules (bt-controller's /units); 409 under mas, 503 with the reason
                                     where bt-controller does not say
    POST /line/command               {"command": "hold", "by": "operator", "why": "..."}
                                     {"command": "start", "order": 78, ...}: under bt, the Checked order to release
                                     {"command": "mode", "mode": "Manual", "by": "operator", "why": "BCO"}
    POST /line/confirm               {"call": "urn:uuid:...", "by": "...", "why": "..."}: under bt, a person has looked at the
                                     resource of a call that got no answer
    POST /line/handover              {"resource": "https://...", "to": "a person", "by": "...", "why": "..."}: under bt, a module
                                     the running order keeps goes to a person once no unit is at it; with "to": "" back to
                                     the order (/line/units: ``keeps``, ``handed``)
    POST /line/orchestrator          {"orchestrator": "bt", "by": "...", "why": "..."}
    POST /line/stock                 {"agent": "stoppering", "action": "refill", "arguments": {"count": 7}, "by": ..., "why": ...}
                                     a module's stock refilled or changed ("stock": capacity, low, nest, level), in
                                     any state of the line: its agent's order (aaspire_mas.protocols.stock)
    POST /line/skill                 {"agent": "inspectionmodule", "skill": "FailNext", "arguments": {}, "by": ..., "why": ...}
                                     a skill run on demand between two units' steps: FailNext (the next vial is
                                     rejected), FailEvery ({"Vials": 5}: every fifth, 0: none), no other
    POST /line/shuttle               {"shuttle": 2, "by": ..., "why": ...}
                                     a shuttle out of service back in service, a person having cleared it: the
                                     table's transport agent's order (``agent``, default transport), in any state
                                     with "to": "service": to where a person takes it off the table, once it is empty

    POST /line/module                {"agent": "stopperingmodule", "action": "recover", "by": ..., "why": ...}
                                     one module let into the line again after it was plugged in or had a fault ("recover": it
                                     homes its axis), taken out of it for a person ("take out") or given back ("put back"), in
                                     any state of the line. Not under bt: there the order's recovery does it

**Who may give orders** (29 Dec): with ``--keys <file>`` every POST carries a person's key (``Authorization: Bearer``,
``aaspire_mas.keys``), and its order is journaled in that key's name, whatever ``by`` says; without a key that is known it is
answered 401 and reaches nobody. Two things stay open: reading, and **abort**, which is never refused for want of a key (journaled
as "not logged in"). Without ``--keys`` whoever reaches the port gives orders, as before; it says so when it starts. The login is
this interface's: who is on the line's Zenoh router still orders an agent directly (``control/<agent>``).

    python -m aaspire_mas.gateway --connect tcp/localhost:7447 --http 8096      # where the line was left
    python -m aaspire_mas.gateway --connect tcp/localhost:7447 --keys keys.json  # with a login
    python -m aaspire_mas.gateway --connect tcp/localhost:7447 --state Idle      # a fresh line, Idle
    python -m aaspire_mas.gateway --http 8096 --orchestrator bt --controller http://localhost:8090
           --orders http://localhost:8098 --store http://localhost:7878 --aas http://localhost:8081      # the behaviour tree's line
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time

from .behaviour_tree import ABORTED, EXECUTE, HELD, IDLE, RESETTING, STARTING, STOPPED, STOPPING, Tree
from .governance import PAUSE, PUT_BACK, QUARANTINE, RESUME, TAKE_OUT, order
from .keys import Keys
from .protocols.modules import ABORT, PRODUCTION, RECOVER, RELEASE_MODULE, SET_MODE, STOP_MODULE, UNIT_MODES
from .protocols.stock import REFILL, SET_STOCK

log = logging.getLogger("aaspire_mas")

STATES = (IDLE, STARTING, EXECUTE, HELD, STOPPING, STOPPED, ABORTED, RESETTING)
COMMANDS = {  # command: (the states it is taken in, the state it leads to)
    "start": ({IDLE}, EXECUTE),
    "hold": ({EXECUTE}, HELD),
    "unhold": ({HELD}, EXECUTE),
    "stop": ({IDLE, EXECUTE, HELD}, STOPPING),
    "abort": (set(STATES), ABORTED),                  # always: again in Aborted (a machine aborted once more)
    "reset": ({STOPPED, ABORTED}, IDLE),
    "mode": ({STOPPED, ABORTED}, None),               # the line stays where it is
}
# The acting state a command is in while its orders are carried out (PackML's), entered before them.
ACTING = {"stop": STOPPING, "reset": RESETTING}
SETTLE_SECONDS = 15.0                             # how long a stop waits for the unit a batch is letting in
PRODUCTION_ONLY = ("start", "reset")             # refused outside Production
ORCHESTRATORS = ("mas", "bt")
NO_TREE = "the gateway knows no bt-controller: it was started without --controller"
PRODUCT, BATCH, RESOURCE, TRANSPORT = "product", "batch", "resource", "transport"
MACHINES = (RESOURCE, TRANSPORT)                  # the agents with a machine of their own: a module, the table


class Gateway:
    """The line's state machine and its commands. ``state``: where it begins (Execute: the agents of a line
    already started admit their orders, as before there was a gateway). ``seconds``: how long an agent has to
    answer an order; ``module_seconds``: one that moves its module (stop, reset, a mode); ``stop_seconds``:
    how long after its answer a machine has to show Stopped before the line is aborted. ``tree``: bt-controller and what is
    beside it, for the line under the behaviour tree; without it the line cannot be put under ``bt``. ``keys``: whose orders
    are taken over HTTP; None: anybody's."""

    def __init__(self, transport, orchestrator: str = "mas", state: str = EXECUTE, seconds: float = 3.0,
                 module_seconds: float = 120.0, stop_seconds: float = 10.0, tree: Tree | None = None,
                 keys: Keys | None = None):
        self.transport, self.orchestrator, self.state, self.seconds = transport, orchestrator, state, seconds
        self.tree, self.keys = tree, keys
        self.module_seconds, self.stop_seconds = module_seconds, stop_seconds
        self.mode = PRODUCTION
        self.commands: list[dict] = []
        self.since = time.time()
        self._watch: asyncio.Task | None = None
        # One command at a time but abort, which is never kept waiting: it counts in ``_aborts``, and a
        # command whose orders were under way when it came ends without entering its state.
        self._lock = asyncio.Lock()
        self._aborts = 0

    # The agents -------------------------------------------------------------------------------------------

    async def interfaces(self) -> dict[str, dict]:
        """The agents alive, by name: their interfaces."""
        alive = set(await self.transport.alive_names())
        found: dict[str, dict] = {}
        for sample in await self.transport.latest("agent/*/interface"):
            try:
                interface = json.loads(sample.payload)
            except ValueError:
                continue
            if isinstance(interface, dict) and interface.get("name") in alive:
                found[interface["name"]] = interface
        return found

    async def agents(self, interfaces: dict | None = None) -> dict[str, list[str]]:
        """The agents alive, by kind."""
        found: dict[str, list[str]] = {}
        for name, interface in (interfaces if interfaces is not None else await self.interfaces()).items():
            found.setdefault(str(interface.get("kind", "")), []).append(name)
        return {k: sorted(v) for k, v in sorted(found.items())}

    async def _orders(self, kinds: tuple[str, ...], action: str, by: str, why: str, interfaces: dict,
                      only_taking: bool = False, arguments: dict | None = None, seconds: float | None = None) -> list[dict]:
        """The order to every agent of these kinds (``only_taking``: to those that take it, e.g. quarantine,
        which only some product agents do); each answer."""
        names = sorted(n for n, i in interfaces.items() if i.get("kind") in kinds
                       and (not only_taking or action in (i.get("controls") or ())))

        async def ordered(name: str) -> dict:
            try:
                return await order(self.transport, name, action, by, why, seconds or self.seconds, **(arguments or {}))
            except Exception as e:  # noqa: BLE001 (this one was not reached: said, the others are)
                log.warning("the gateway: %s was not told to %s: %s: %s", name, action, type(e).__name__, e)
                return {"accepted": False, "why": f"not reached: {type(e).__name__}: {e}"}
        answers = await asyncio.gather(*(ordered(n) for n in names))
        return [{"agent": n, "action": action, "accepted": bool(a.get("accepted")),
                 **({"why": a["why"]} if a.get("why") and not a.get("accepted") else {})} for n, a in zip(names, answers)]

    # Commands ---------------------------------------------------------------------------------------------

    async def command(self, command: str, by: str, why: str, mode: str | None = None, order_number=None) -> dict:
        """Carry out a command (``mode``: the unit mode of the command ``mode``; ``order_number``: the order a start under the
        behaviour tree releases): its answer (accepted, the state now, each order and its answer). Abort at once; any
        other after the command under way."""
        if not by or not why:
            return self._answer(command, by, why, False, "a command says who gives it and why")
        if command not in COMMANDS:
            return self._answer(command, by, why, False, f"no command {command!r}: {', '.join(COMMANDS)}")
        if command == "abort":
            return await (self._tree_command(command, by, why) if self.orchestrator == "bt" else self._abort(by, why))
        async with self._lock:
            if self.orchestrator == "bt":
                return await self._tree_command(command, by, why, order_number)
            return await self._command(command, by, why, mode)

    async def _read_tree(self) -> None:
        """Under the behaviour tree the line is where bt-controller is."""
        state = await self.tree.read()
        if state != self.state:
            await self._enter(state)

    async def _tree_command(self, command: str, by: str, why: str, order_number=None) -> dict:
        """A command under the behaviour tree: carried out by bt-controller and the order manager."""
        if self.tree is None:
            return self._answer(command, by, why, False, NO_TREE)
        if command == "mode":
            return self._answer(command, by, why, False, "the unit mode is the agents' to change: not under the behaviour tree")
        if command != "abort":
            await self._read_tree()
            if self.state not in COMMANDS[command][0]:
                return self._answer(command, by, why, False, self.tree.why or f"{command} is not taken in {self.state}")
            if command in ACTING and command != "stop":
                await self._enter(ACTING[command])
        refused = await self.tree.command(command, order_number)
        await self._read_tree()
        return self._answer(command, by, why, not refused, refused)

    async def follow_tree(self, every: float = 1.0) -> None:
        """Under the behaviour tree: where the line, its orders and its machines are, read again and again (the machines and
        orders at every third time)."""
        turn = 0
        while True:
            if self.orchestrator == "bt" and self.tree is not None:
                try:
                    if not self._lock.locked():       # a command under way reads it itself
                        await self._read_tree()
                    if turn % 3 == 0:
                        await asyncio.gather(self.tree.read_orders(), self.tree.read_machines())
                except Exception as e:                # noqa: BLE001 (read again the next time)
                    log.warning("the behaviour tree's line was not read: %s: %s", type(e).__name__, e)
                turn += 1
            else:
                turn = 0
            await asyncio.sleep(every)

    async def _command(self, command: str, by: str, why: str, mode: str | None) -> dict:
        taken, target = COMMANDS[command]
        if self.state not in taken:
            return self._answer(command, by, why, False, f"{command} is not taken in {self.state}")
        if command in PRODUCTION_ONLY and self.mode != PRODUCTION:
            return self._answer(command, by, why, False, f"the line is in {self.mode}: {command} only in "
                                                         f"{PRODUCTION} (the mode command first)")
        if command == "mode" and mode not in UNIT_MODES:
            return self._answer(command, by, why, False, f"a unit mode: {', '.join(UNIT_MODES)}")
        aborts, before = self._aborts, self.state
        orders: list[dict] = []
        try:
            if command in ACTING:
                await self._enter(ACTING[command])
            found = await self.interfaces()
            for kinds, action, options in self._rounds(command, before, mode):
                if self._aborts != aborts:           # (aborted between two: the later ones would undo the abort's)
                    break
                orders += await self._orders(kinds, action, by, why, found, **options)
            if self._aborts != aborts:               # aborted while its orders were under way: Aborted it stays
                await self.publish()
                return self._answer(command, by, why, False, "the line was aborted while its orders were carried out",
                                    orders)
            if command == "mode":
                self.mode = mode                     # the modules that followed are in it; the others said why not
                command = f"mode {mode}"
            await self._enter(target or self.state)
        except Exception as e:  # noqa: BLE001 (the network away, say: the line stays where it was, the command given again)
            log.warning("the gateway: %s was not carried out: %s: %s", command, type(e).__name__, e)
            if self._aborts == aborts:
                self.state, self.since = before, time.time()
                await self._published()
            return self._answer(command, by, why, False, f"not carried out: {type(e).__name__}: {e}", orders)
        if target == STOPPING:
            self._cancel_watch()
            self._watch = asyncio.ensure_future(self._until_stopped(by, self._aborts))
        elif command in ("start", "hold", "unhold"):
            orders += await self._late(self._rounds(command, before, mode), by, why, found, aborts)
        return self._answer(command, by, why, True, "", orders)

    def _rounds(self, command: str, before: str, mode: str | None) -> list[tuple[tuple[str, ...], str, dict]]:
        """A command's orders, one round after the other: to whom, what, and how."""
        machines = {"only_taking": True, "seconds": self.module_seconds}
        if command == "start":
            return [((BATCH,), RESUME, {})]
        if command == "hold":
            return [((PRODUCT, BATCH), PAUSE, {})]
        if command == "unhold":
            return [((PRODUCT, BATCH), RESUME, {})]
        if command == "stop":                        # (answered once a unit being let in is there: it is waited for)
            return [((BATCH,), PAUSE, {"arguments": {"settle": True}, "seconds": SETTLE_SECONDS}), ((PRODUCT,), RESUME, {})]
        if command == "reset":
            return [(MACHINES, RECOVER, machines)] + ([((PRODUCT,), QUARANTINE, {"only_taking": True}),
                                                       ((PRODUCT,), RESUME, {})] if before == ABORTED else [])
        return [(MACHINES, SET_MODE, {**machines, "arguments": {"mode": mode}})]

    async def _late(self, rounds: list, by: str, why: str, found: dict, aborts: int) -> list[dict]:
        """The same orders to the agents that came while a command was carried out (``found``: those it reached). One that
        comes later still reads the line's state by itself (``follow_line``)."""
        try:
            came = {n: i for n, i in (await self.interfaces()).items() if n not in found}
        except Exception as e:  # noqa: BLE001 (the command is carried out: these follow the line by themselves)
            log.warning("the gateway: the agents that came meanwhile were not read: %s: %s", type(e).__name__, e)
            return []
        orders = []
        for kinds, action, options in rounds if came else ():
            if self._aborts == aborts:
                orders += await self._orders(kinds, action, by, why, came, **options)
        return orders

    async def _published(self) -> None:
        try:
            await self.publish()
        except Exception as e:  # noqa: BLE001
            log.warning("the gateway: the line's state was not published: %s: %s", type(e).__name__, e)

    async def _abort(self, by: str, why: str) -> dict:
        """Aborted at once, whatever runs: the stop under way ended, every unit and batch paused, every
        machine aborted (again, in Aborted: one that did not follow, a mode change under way)."""
        self._aborts += 1
        aborts = self._aborts
        self._cancel_watch()
        if self.state != ABORTED:
            self.state, self.since = ABORTED, time.time()
        await self._published()                      # (not published: the machines are told all the same)
        try:
            found = await self.interfaces()
        except Exception as e:  # noqa: BLE001 (said to whoever aborts: the machines may still run)
            log.error("the gateway: an abort reached no agent: %s: %s", type(e).__name__, e)
            return self._answer("abort", by, why, False, "the line is Aborted, but its agents were not reached: abort again, or "
                                                         f"stop the machines by hand ({type(e).__name__}: {e})")
        orders = await self._abort_orders(by, why, found)
        orders += await self._late([(MACHINES, ABORT, {"only_taking": True, "arguments": {"reason": why}}),
                                    ((PRODUCT, BATCH), PAUSE, {})], by, why, found, aborts)
        return self._answer("abort", by, why, True, "", orders)

    async def resume(self) -> None:
        """After a restart: the line's state, mode and orchestrator as it last published them (kept on
        ``line/state``), a stop under way taken up again; a reset under way counts as not done (Aborted:
        reset again, its units quarantined)."""
        kept = await self.transport.latest("line/state")
        try:
            last = json.loads(kept[0].payload) if kept else {}
        except ValueError:
            last = {}
        last = last if isinstance(last, dict) else {}
        if last.get("state") in STATES:
            self.state = ABORTED if last["state"] == RESETTING else last["state"]
        if last.get("mode") in UNIT_MODES:
            self.mode = last["mode"]
        if last.get("orchestrator") in ORCHESTRATORS:
            self.orchestrator = last["orchestrator"]
        if self.orchestrator == "bt" and self.tree is not None:
            self.tree.aborted = "seen" if self.state == ABORTED else None
            await self._read_tree()
        elif self.state == STOPPING:
            self._watch = asyncio.ensure_future(self._until_stopped("the gateway (restarted)", self._aborts))
        await self.publish()

    def _cancel_watch(self) -> None:
        if self._watch is not None and not self._watch.done():
            self._watch.cancel()
        self._watch = None

    async def switch(self, orchestrator: str, by: str, why: str) -> dict:
        """The orchestrator in charge, switched only while the line is idle or stopped."""
        if not by or not why:
            return self._answer(f"orchestrator {orchestrator}", by, why, False, "it says who gives it and why")
        if orchestrator not in ORCHESTRATORS:
            return self._answer(f"orchestrator {orchestrator}", by, why, False, f"one of {', '.join(ORCHESTRATORS)}")
        if self.orchestrator == "bt" and self.tree is not None:
            await self._read_tree()
        if self.state not in (IDLE, STOPPED):
            return self._answer(f"orchestrator {orchestrator}", by, why, False,
                                f"switched only while the line is Idle or Stopped, not {self.state}")
        if orchestrator == "bt" and self.tree is None:
            return self._answer(f"orchestrator {orchestrator}", by, why, False, NO_TREE)
        self.orchestrator = orchestrator
        orders = []
        if orchestrator == "bt":
            # The agents hold their modules while the line is theirs: let go, for bt-controller to occupy.
            await self.publish()
            orders = await self._orders((RESOURCE,), RELEASE_MODULE, by, why, await self.interfaces(), only_taking=True)
            self.tree.aborted = None
            await asyncio.gather(self._read_tree(), self.tree.read_orders(), self.tree.read_machines())
        await self.publish()
        return self._answer(f"orchestrator {orchestrator}", by, why, True, "", orders)

    async def stock(self, agent: str, action: str, by: str, why: str, arguments: dict | None = None) -> dict:
        """A module's stock refilled or emptied (``refill``) or changed (``stock``): its agent's order, in any
        state of the line (a refill is what lets a line that ran dry go on)."""
        what = f"{action} {agent}"
        if not by or not why:
            return self._answer(what, by, why, False, "it says who gives it and why")
        if action not in (REFILL, SET_STOCK):
            return self._answer(what, by, why, False, f"one of {REFILL}, {SET_STOCK}")
        if odd := sorted({"transport", "agent", "action", "by", "why", "seconds"} & set(arguments or {})):
            return self._answer(what, by, why, False, f"no argument of a stock: {', '.join(odd)}")
        answer = await order(self.transport, agent, action, by, why, **dict(arguments or {}))
        answer = {"agent": agent, "action": action, **answer}
        return self._answer(what, by, why, bool(answer.get("accepted")), "" if answer.get("accepted")
                            else str(answer.get("why", "")), [answer])

    async def skill(self, agent: str, skill: str, by: str, why: str, arguments: dict | None = None) -> dict:
        """A skill of a module's run on demand (an inspection's FailNext, FailEvery): its agent's order."""
        from .line.resource import RUN_SKILL
        what = f"{skill} {agent}"
        if not by or not why:
            return self._answer(what, by, why, False, "it says who gives it and why")
        answer = await order(self.transport, agent, RUN_SKILL, by, why, seconds=15.0, skill=skill,
                             arguments=dict(arguments or {}))
        answer = {"agent": agent, "action": what, **answer}
        return self._answer(what, by, why, bool(answer.get("accepted")), "" if answer.get("accepted")
                            else str(answer.get("why", "")), [answer])

    async def module(self, agent: str, action: str, by: str, why: str) -> dict:
        """One module, a person's order to its agent: brought to Execute again (``recover``; its axis homes), taken out of
        the line, or given back to it."""
        what = f"{action} {agent}"
        if not by or not why:
            return self._answer(what, by, why, False, "it says who gives it and why")
        if action not in (RECOVER, TAKE_OUT, PUT_BACK):
            return self._answer(what, by, why, False, f"one of {RECOVER}, {TAKE_OUT}, {PUT_BACK}")
        if self.orchestrator == "bt":
            return self._answer(what, by, why, False, "under the behaviour tree a module comes back with the order's recovery (Orders)")
        answer = await order(self.transport, agent, action, by, why, self.module_seconds if action == RECOVER else self.seconds)
        answer = {"agent": agent, "action": action, **answer}
        return self._answer(what, by, why, bool(answer.get("accepted")), "" if answer.get("accepted")
                            else str(answer.get("why", "")), [answer])

    async def shuttle(self, shuttle, by: str, why: str, agent: str = "transport", to_service: bool = False) -> dict:
        """A shuttle out of service back in service (``back in service``, to the table's transport agent): a person
        cleared it (the isolator, the vial on it), in any state of the line. ``to_service``: to the place where a person takes
        it off the table, once it carries no unit."""
        from .baby.transport_agent import BACK_IN_SERVICE, TO_SERVICE
        action = TO_SERVICE if to_service else BACK_IN_SERVICE
        what = f"{action} shuttle {shuttle}"
        if not by or not why:
            return self._answer(what, by, why, False, "it says who gives it and why")
        answer = await order(self.transport, agent, action, by, why, shuttle=shuttle)
        answer = {"agent": agent, "action": action, **answer}
        return self._answer(what, by, why, bool(answer.get("accepted")), "" if answer.get("accepted")
                            else str(answer.get("why", "")), [answer])

    async def confirm(self, call: str, by: str, why: str) -> dict:
        """Under ``bt``: a person has looked at the resource of a call that got no answer (bt-controller's Confirm): the release
        of its unit waits for it no longer."""
        what = f"confirm {call}"
        if not by or not why:
            return self._answer(what, by, why, False, "it says who gives it and why")
        if self.orchestrator != "bt" or self.tree is None:
            return self._answer(what, by, why, False, "the behaviour tree is not in charge of the line")
        refused, release = await self.tree.confirm(call)
        entry = self._answer(what, by, why, not refused, refused)
        return {**entry, **({"release": release} if release else {})}

    async def hand_over(self, resource: str, to: str, by: str, why: str) -> dict:
        """Under ``bt``: a module the running order keeps goes to a person (``to``) once no unit is at it, or with ``to`` ""
        back to the order (bt-controller's HandOver, TakeBack). The units wait for it meanwhile."""
        what = f"hand {resource.rsplit('/', 1)[-1]} over to {to}" if to else f"take {resource.rsplit('/', 1)[-1]} back"
        if not by or not why:
            return self._answer(what, by, why, False, "it says who gives it and why")
        if self.orchestrator != "bt" or self.tree is None:
            return self._answer(what, by, why, False, "the behaviour tree is not in charge of the line")
        refused = await self.tree.hand_over(resource, to)
        return self._answer(what, by, why, not refused, refused)

    async def _abort_orders(self, by: str, why: str, found: dict) -> list[dict]:
        """Every machine aborted at once, the units and batches paused beside it: a machine never waits for a unit's
        answer (one that gave none held the abort up for ``seconds``)."""
        aborted, paused = await asyncio.gather(
            self._orders(MACHINES, ABORT, by, why, found, only_taking=True, arguments={"reason": why}),
            self._orders((PRODUCT, BATCH), PAUSE, by, why, found))
        return aborted + paused

    async def _until_stopped(self, by: str, aborts: int) -> None:
        """Stopping until no unit is left on the line; then every machine stopped, and Stopped once every
        one shows it; if one does not, Aborted. Ended by an abort (cancelled, or ``_aborts`` changed). What fails on the
        way (the network away for a moment) is tried again: Stopping goes on."""
        while self.state == STOPPING and self._aborts == aborts:
            try:
                if await self._stopped(by, aborts):
                    return
            except Exception as e:  # noqa: BLE001
                log.warning("the gateway: tried again while the line stops: %s: %s", type(e).__name__, e)
            await asyncio.sleep(1.0)

    async def _stopped(self, by: str, aborts: int) -> bool:
        """Whether the line's stop has ended: Stopped or Aborted (False: a unit is left on it)."""
        found = await self.interfaces()
        agents = await self.agents(found)
        if agents.get(PRODUCT):
            return False
        for batch in agents.get(BATCH, ()):          # a unit whose agent is away and started again: its vial is on the line
            if any(int(s.payload) > 0 for s in await self.transport.query(f"batch/{batch}/on_line", None, 1.0)):
                return False
        why = "the line stopped: no unit left on it"
        orders = await self._orders(MACHINES, STOP_MODULE, by, why, found, only_taking=True, seconds=self.module_seconds)
        if self.state != STOPPING or self._aborts != aborts:             # aborted meanwhile
            return True
        missing = await self._not_stopped(orders)
        if self.state != STOPPING or self._aborts != aborts:
            return True
        if missing:
            why = f"the line did not reach Stopped: {'; '.join(missing)}"
            self._aborts += 1
            self.state, self.since = ABORTED, time.time()
            await self._published()
            orders += await self._abort_orders(by, why, await self.interfaces())
            self._answer("aborted", by, why, True, "", orders)
        else:
            self.state, self.since = STOPPED, time.time()
            self._answer("stopped", by, why, True, "", orders)
        await self._published()
        return True

    async def _not_stopped(self, orders: list[dict]) -> list[str]:
        """The machines that did not stop, and why: refused the order at once; Aborted at once; any other
        state still shown ``stop_seconds`` after the answers, or no state shown at all. Not a machine taken
        out of the line (an operator's meanwhile), nor one disconnected from it."""
        refused = [f"{o['agent']} refused: {o.get('why', '')}" for o in orders if not o["accepted"]]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.stop_seconds
        ordered = {o["agent"] for o in orders}               # a machine's agent gone keeps its last state
        while True:
            machines = {m["agent"]: m for m in await self.machines() if m["agent"] in ordered}
            shown = {a: m["state"] for a, m in machines.items() if not m["taken_out"]
                     and not (m.get("connected") is False and m["state"] in (None, "Unreachable"))}   # unplugged
            aborted = [f"{a} is Aborted" for a, s in shown.items() if s == "Aborted"]
            other = ([f"{a} is {s}" for a, s in shown.items() if s not in (None, "Stopped", "Aborted")]
                     + [f"{a} shows no state" for a in sorted(ordered - set(machines))])
            if refused or aborted or not other:
                return refused + aborted
            if loop.time() >= deadline or self.state != STOPPING:
                return other
            await asyncio.sleep(0.5)

    async def _enter(self, state: str) -> None:
        if state != self.state:
            self.state, self.since = state, time.time()
        await self.publish()

    def _answer(self, command: str, by: str, why: str, accepted: bool, refused: str, orders=()) -> dict:
        """The command's entry; ``not_followed``: the agents that did not carry out its order (and why), the
        command taken all the same (a resource with no module, a module an operator still holds)."""
        missed = [o for o in orders if not o["accepted"] and o["action"] != QUARANTINE]
        entry = {"command": command, "by": by, "why": why, "time": time.time(), "accepted": accepted,
                 "state": self.state, "mode": self.mode, **({"refused": refused} if refused else {}),
                 **({"not_followed": [f"{o['agent']}: {o.get('why', '')}" for o in missed]} if missed else {}),
                 "orders": list(orders)}
        self.commands.append(entry)
        del self.commands[:-50]
        return entry

    # Views ------------------------------------------------------------------------------------------------

    async def machines(self) -> list[dict]:
        """What the line's machines show (``resource/*/state``: a module's agent, the table's): each agent's
        machine state and unit mode, whether it takes work, by agent; the states coming up as the commands
        go down."""
        found = []
        for sample in await self.transport.latest("resource/*/state"):
            try:
                state = json.loads(sample.payload)
            except ValueError:
                continue
            if not isinstance(state, dict):
                continue
            machine, mode = state.get("module"), state.get("mode")
            # It takes work: not taken out, its machine in Execute (none: always), the line's mode Production.
            working = (state.get("available") is not False and state.get("connected") is not False
                       and machine in (None, "Execute") and mode in (None, PRODUCTION))
            found.append({"agent": str(sample.key).rsplit("/", 2)[-2], "kind": state.get("kind", RESOURCE),
                          "state": machine, "mode": mode, "available": working,
                          "taken_out": bool(state.get("taken_out")), "stock": state.get("stock") or {},
                          # as the registration found it (absent: nobody registers it)
                          **{k: state[k] for k in ("connected", "waits_for_reset") if state.get(k) is not None},
                          # the table's: its shuttles, those out of service and those just back (hands off), whether it
                          # has a place for service, those on their way there and those there; of those out, the ones
                          # with a vial on them that a person is to take off
                          **{k: state[k] for k in ("shuttles", "out", "resting", "service", "to_service", "at_service", "to_clear")
                             if k in state}})
        return sorted(found, key=lambda m: m["agent"])

    def view(self) -> dict:
        tree = self.tree if self.orchestrator == "bt" else None
        mode = PRODUCTION if self.orchestrator == "bt" else self.mode         # the unit mode is the agents' line's
        return {"state": self.state, "mode": mode, "since": self.since, "orchestrator": self.orchestrator,
                "login": self.keys is not None,
                "commands": {c: self.state in taken and (c not in PRODUCTION_ONLY or mode == PRODUCTION)
                             and (tree.takes(c) if tree is not None else self.orchestrator == "mas")
                             for c, (taken, _) in COMMANDS.items()},
                "last": self.commands[-10:], **(tree.view() if tree is not None else {})}

    async def publish(self) -> None:
        await self.transport.publish("line/state", json.dumps(self.view()).encode(), keep=True, history=1)

    async def serve(self, port: int, host: str = "0.0.0.0"):
        """The HTTP interface; the runner (``await runner.cleanup()`` ends it)."""
        from aiohttp import web

        async def line(request):
            if self.orchestrator == "bt" and self.tree is not None:
                return web.json_response({**self.view(), "agents": {}, "machines": self.tree.machines})
            agents = await self.agents()
            alive = {name for names in agents.values() for name in names}   # (one that is gone left its last state)
            return web.json_response({**self.view(), "agents": agents,
                                      "machines": [m for m in await self.machines() if m["agent"] in alive]})

        async def units(request):
            if self.orchestrator != "bt" or self.tree is None:
                return web.json_response({"error": "the behaviour tree is not in charge of the line"}, status=409)
            status, found = await self.tree.units()
            return web.json_response(found, status=status)

        async def body(request) -> dict:
            try:
                data = await request.json()
            except ValueError:
                return {}
            if not isinstance(data, dict):
                return {}
            return {**data, "by": request["by"]} if "by" in request else data

        async def command(request):
            data = await body(request)
            answer = await self.command(str(data.get("command", "")), str(data.get("by", "")), str(data.get("why", "")),
                                        mode=str(data.get("mode") or ""), order_number=data.get("order"))
            return web.json_response(answer, status=200 if answer["accepted"] else 409)

        async def orchestrator(request):
            data = await body(request)
            answer = await self.switch(str(data.get("orchestrator", "")), str(data.get("by", "")), str(data.get("why", "")))
            return web.json_response(answer, status=200 if answer["accepted"] else 409)

        async def stock(request):
            data = await body(request)
            answer = await self.stock(str(data.get("agent", "")), str(data.get("action", "")), str(data.get("by", "")),
                                      str(data.get("why", "")), data.get("arguments") if isinstance(data.get("arguments"), dict) else {})
            return web.json_response(answer, status=200 if answer["accepted"] else 409)

        async def skill(request):
            data = await body(request)
            answer = await self.skill(str(data.get("agent", "")), str(data.get("skill", "")), str(data.get("by", "")),
                                      str(data.get("why", "")), data.get("arguments") if isinstance(data.get("arguments"), dict) else {})
            return web.json_response(answer, status=200 if answer["accepted"] else 409)

        async def module(request):
            data = await body(request)
            answer = await self.module(str(data.get("agent", "")), str(data.get("action", "")), str(data.get("by", "")),
                                       str(data.get("why", "")))
            return web.json_response(answer, status=200 if answer["accepted"] else 409)

        async def shuttle(request):
            data = await body(request)
            answer = await self.shuttle(data.get("shuttle"), str(data.get("by", "")), str(data.get("why", "")),
                                        str(data.get("agent") or "transport"), str(data.get("to") or "") == "service")
            return web.json_response(answer, status=200 if answer["accepted"] else 409)

        async def confirm(request):
            data = await body(request)
            answer = await self.confirm(str(data.get("call", "")), str(data.get("by", "")), str(data.get("why", "")))
            return web.json_response(answer, status=200 if answer["accepted"] else 409)

        async def handover(request):
            data = await body(request)
            answer = await self.hand_over(str(data.get("resource", "")), str(data.get("to") or ""), str(data.get("by", "")),
                                          str(data.get("why", "")))
            return web.json_response(answer, status=200 if answer["accepted"] else 409)

        @web.middleware
        async def login(request, handler):               # an order: whose key it carries is who gives it
            if self.keys is None or request.method != "POST":
                return await handler(request)
            who = self.keys.who(request.headers.get("Authorization"))
            if who is None:
                data = await body(request)
                by, what = str(data.get("by") or "").strip(), str(data.get("command") or request.path)
                if request.path == "/line/command" and what == "abort":
                    who = f"{by or 'somebody'} (not logged in)"
                else:
                    log.warning("the gateway: %s from %s refused: no key that is known", what, request.remote)
                    return web.json_response({"command": what, "by": by, "why": str(data.get("why") or ""), "time": time.time(),
                                              "accepted": False, "state": self.state, "mode": self.mode, "orders": [],
                                              "refused": "log in first: the key given is not known, or none was given"}, status=401)
            request["by"] = who
            return await handler(request)

        @web.middleware
        async def cors(request, handler):                # the web UI is served from another origin
            response = web.Response() if request.method == "OPTIONS" else await handler(request)
            response.headers.update({"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "Content-Type, Authorization",
                                     "Access-Control-Allow-Methods": "GET, POST, OPTIONS"})
            return response
        app = web.Application(middlewares=[cors, login])
        app.add_routes([web.get("/line", line), web.get("/line/units", units), web.post("/line/command", command),
                        web.post("/line/orchestrator", orchestrator), web.post("/line/stock", stock),
                        web.post("/line/skill", skill), web.post("/line/shuttle", shuttle),
                        web.options("/line/command", command), web.options("/line/orchestrator", orchestrator),
                        web.options("/line/stock", stock), web.options("/line/shuttle", shuttle),
                        web.post("/line/module", module), web.options("/line/module", module),
                        web.post("/line/confirm", confirm), web.options("/line/confirm", confirm),
                        web.post("/line/handover", handover), web.options("/line/handover", handover)])
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, host, port).start()
        await self.publish()
        return runner


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aaspire_mas.gateway", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--line", default="lab")
    parser.add_argument("--connect", action="append", default=[], help="a Zenoh endpoint (the line's router)")
    parser.add_argument("--http", type=int, default=8096)
    parser.add_argument("--state", choices=(IDLE, EXECUTE),
                        help="where the line begins (default: where it was, as kept on line/state; else Execute)")
    parser.add_argument("--orchestrator", choices=ORCHESTRATORS, default="mas",
                        help="who is in charge where line/state keeps nothing (with --state: in any case)")
    parser.add_argument("--controller", default="", help="bt-controller's REST API, for the line under the behaviour tree")
    parser.add_argument("--orders", default="", help="the order manager (modorder), whose orders bt-controller runs")
    parser.add_argument("--store", default="", help="the state store: the machines' states under the behaviour tree")
    parser.add_argument("--aas", default="", help="the AAS server: where each machine is reached")
    parser.add_argument("--keys", default=os.environ.get("LINE_KEYS", ""),
                        help="who may give orders: the file of keys (python -m aaspire_mas.keys; default: $LINE_KEYS)")
    args = parser.parse_args(argv)
    if args.orchestrator == "bt" and not args.controller:
        parser.error("--orchestrator bt needs --controller")

    async def run() -> None:
        from .transport.zenoh import ZenohTransport
        async with ZenohTransport(args.line, connect=args.connect, mode="client" if args.connect else "peer") as transport:
            tree = Tree(args.controller, args.orders, args.store, args.aas) if args.controller else None
            gateway = Gateway(transport, args.orchestrator, args.state or EXECUTE, tree=tree,
                              keys=Keys(args.keys) if args.keys else None)
            if args.state is None:
                await gateway.resume()
            follow = asyncio.create_task(gateway.follow_tree())
            runner = await gateway.serve(args.http)
            print(f"the gateway on http://0.0.0.0:{args.http}/line, the line {args.line}: {gateway.state}", flush=True)
            print(f"orders: from {len(gateway.keys.names())} people with a key" if gateway.keys is not None else
                  "WARNING: no login, whoever reaches this port gives the line orders (--keys)", flush=True)
            try:
                await asyncio.Event().wait()
            finally:
                follow.cancel()
                await runner.cleanup()
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
