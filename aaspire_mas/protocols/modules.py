"""A resource agent's module (mas-framework.md, 5.10; mas-startup.md, section 4): its PackML state,
brought to Execute in the agent's start-up, watched while the agent runs, every change and every fault
broadcast to the line.

**At start-up** (``Moduled.start_module``, from the agent's ``prepare``): the module is brought to
Execute from wherever it is (Clear from Aborted, Reset from Stopped, Start from Idle), under the agent's
own session (``module_session``): occupied meanwhile, released after; or kept, by an agent that holds its
module while it is ready (``aaspire_mas.line.held``: the session is then the agent's address). If it is not reachable, is occupied by someone else,
or does not reach Execute in ``start_seconds``, the agent publishes ``ModuleFault`` (why, the state it is
in) and is not ready (``NotReady``): its supervisor tries again, backing off.

**While it runs** (``ModuleWatch``): every change of the module's state is published (``ModuleState``:
the state, the one before). Out of Execute the module is not usable: its agent quotes Unavailable and
proposes nothing. A **fault** is ``ModuleFault``: Aborting or Aborted, Stopping or Stopped without an
order of the agent's, the module out of reach (its OPC UA server gone: the state ``Unreachable``), or a
held module occupied by another session (``Taken``).
Units that booked the module plan again. The agent does **not** clear an abort by itself: a person
orders ``recover`` (``control/<name>``, journaled with who and why), and the agent brings the module to
Execute again. A module brought back to Execute by someone else (the HMI) is usable again at once.

**Line-wide modes and stops** (the gateway's orders, ``aaspire_mas.gateway``): ``stop module`` brings
the module to Stopped (its Stopping procedure runs), an order of the agent's, so not a fault; ``reset``
then is ``recover``. ``set mode`` puts it in a PackML unit mode (Production, Maintenance, Manual): it is
stopped first, the mode set while Stopped (the module's rule), and left Stopped, as the line is. In
Maintenance and Manual the agent releases it, for an operator to occupy and command, quotes Unavailable,
takes no state of the module for a fault and does not ``recover`` it, until it is put back in Production.
``stop module`` refuses a module already Aborted (a fault: a person's reset clears it, not the line's stop)
and leaves one taken out (its operator's) as it is.

**An abort wins.** An abort ordered while a bring-up, a stop or a mode change runs is not cleared by it: each
port stops when the module turns Aborted on its way (only an Aborted it began from is cleared), and the agent
aborts the module once more after the call, in case it got further. **Started while the line is halted**
(``line/state``, kept by the gateway): Stopped or Aborted, the module is not brought up; outside Production,
it is put in the line's mode and released.

**Disconnected and back** (``connection``, from what the registration writes in the module's AAS: its
``Registration``, ``Connected``): a module unplugged from the line keeps its agent, which quotes Unavailable, stands
nowhere, and is left out of the line's reset and stop; units that booked it are told by ``ModuleFault`` (state
``Disconnected``). Plugged in again, here or at another place, it is **not** brought to Execute by itself: someone
stands at it, and Reset homes its axes. It waits for a person's reset, as after a fault (``waits_for_reset``); so
does one that is new to a running line. One seen in Execute all the while (only its service was away) is usable at
once; a port that cannot see the module go (``sees_loss`` False: the DMP's series keep the last state) never says so.

**A step cut off** (``unconfirmed``): its agent crashed or was stopped in the middle of it, or lost the module. The module may
still be at work (the needle down), so its agent says so in its state, also the one that is started in its place (it reads
the state its last incarnation left), and takes no step until the module says that no skill of it runs any more
(``at_rest``). The table keeps the shuttle at the dock meanwhile.

What reads and commands the module is the agent's executor (``ModulePort``): over OPC UA with modlink,
through the AAS server and the DMP, or simulated (``SimulatedModule``).
"""
from __future__ import annotations

import asyncio
import json
from typing import AsyncIterator, Protocol

from ..agent import Cyclic, NotReady

# PackML module states, as the modules number them (modlink.codes.ModuleState); 0: not reachable.
UNREACHABLE, CLEARING, STOPPED, STARTING, IDLE, EXECUTE, STOPPING, ABORTING, ABORTED, RESETTING = 0, 1, 2, 3, 4, 6, 7, 8, 9, 15
# Not a PackML state: occupied by another session, so not the agent's to use (an agent that holds its module).
TAKEN = -1
NAMES = {TAKEN: "Taken", UNREACHABLE: "Unreachable", CLEARING: "Clearing", STOPPED: "Stopped", STARTING: "Starting", IDLE: "Idle",
         EXECUTE: "Execute", STOPPING: "Stopping", ABORTING: "Aborting", ABORTED: "Aborted", RESETTING: "Resetting"}
FAULTS = frozenset({TAKEN, UNREACHABLE, STOPPING, STOPPED, ABORTING, ABORTED})
MODULE_STATE, MODULE_FAULT = "ModuleState", "ModuleFault"
RECOVER = "recover"                                          # a person's order: bring it to Execute again
ABORT = "abort"                                              # a person's order (the line aborted): abort it now
STOP_MODULE = "stop module"                                  # the line stopped: the module to Stopped
RELEASE_MODULE = "release module"                             # let go of a module held, for the line's other orchestrator
SET_MODE = "set mode"                                        # the line's unit mode: {"mode": "Manual"}
# PackML unit modes, as the modules number them (modlink.codes.UnitMode).
PRODUCTION, MAINTENANCE, MANUAL = "Production", "Maintenance", "Manual"
UNIT_MODES = {PRODUCTION: 1, MAINTENANCE: 2, MANUAL: 3}


LINE_HALTED = ("Stopped", "Aborted")                         # the line's states in which no module is brought up


async def kept_line(agent) -> dict:
    """The line's state and unit mode as the gateway keeps them (``line/state``): what an agent started
    (again) while the line is stopped or outside Production follows; empty without a gateway."""
    transport = getattr(getattr(agent, "runtime", None), "transport", None)
    if transport is None or not hasattr(transport, "latest"):
        return {}
    try:
        kept = await transport.latest("line/state")
        found = json.loads(kept[0].payload) if kept else {}
        return found if isinstance(found, dict) else {}
    except (ValueError, OSError, RuntimeError):
        return {}


async def follow_line(agent, halted=("Held", "Aborted", "Resetting")) -> str | None:
    """A product or batch agent started (again) while the line is in one of the states ``halted``: paused until the
    line's own order resumes it, as the ones that were there when the line halted; the state, or None. Asked as it
    starts and once more when it is ready: the line may have halted, or gone on, in between, and its order goes only to
    the agents that were there."""
    state = (await kept_line(agent)).get("state")
    if state not in halted:
        if agent.held_by_line:
            agent.paused = agent.held_by_line = False
            agent._resumed.set()
        return None
    if agent.paused:
        return None
    agent.paused = agent.held_by_line = True
    agent._resumed.clear()
    agent.trace("plan", event="paused", why=f"the line is {state}")
    return state


def name(state: int | None) -> str:
    return NAMES.get(state if state is not None else UNREACHABLE, str(state))


class ModuleError(RuntimeError):
    """The module did not reach Execute: why, and the state it is in."""

    def __init__(self, why: str, state: int | None = None):
        super().__init__(why)
        self.state = state


class ModulePort(Protocol):
    """What an executor gives its agent of the module."""

    async def bring_up(self, session: str, timeout: float) -> int:      # pragma: no cover (an interface)
        """Bring the module to Execute; its state then (EXECUTE), or ModuleError."""

    def watch(self) -> AsyncIterator[tuple[int, str]]:                  # pragma: no cover (an interface)
        """Its state now, then each change, with what is known of why (UNREACHABLE: out of reach)."""

    # Optional: after a step cut off, until no skill of the module runs any more (raises while it cannot be seen).
    # async def at_rest(self) -> None
    # Optional: a port that has them takes the line's stop and modes.
    # async def stop(self, session: str, timeout: float) -> int: the module to Stopped; its state, or ModuleError
    # async def set_mode(self, session: str, mode: int, timeout: float) -> int: stopped, the mode set; its state


class SimulatedModule:
    """A module with no hardware: a PackML state that commands move (``seconds`` per transition), and
    ``fault`` to make one (tests, a demo). ``start_fails``: that many bring-ups fail first."""

    def __init__(self, state: int = STOPPED, seconds: float = 0.2, start_fails: int = 0, reachable: bool = True):
        self.state, self.seconds, self.start_fails, self.reachable = state, seconds, start_fails, reachable
        self.mode = UNIT_MODES[PRODUCTION]
        self.occupied_by: str | None = None
        self.working_until: float | None = None              # a skill runs until then, whoever started it and is gone
        self._watchers: list[asyncio.Queue] = []

    async def work(self, seconds: float) -> None:
        """A skill running on it for ``seconds``: it goes on though its caller goes away."""
        from ..clock import current
        self.working_until = current().now() + seconds
        await current().sleep(seconds)
        self.working_until = None

    async def at_rest(self) -> None:
        from ..clock import current
        while True:
            if not self.reachable:
                raise ModuleError("the module is not reachable", UNREACHABLE)
            left = (self.working_until or 0.0) - current().now()
            if self.state != EXECUTE or left <= 0:           # (out of Execute its skill has ended with it)
                self.working_until = None
                return
            await current().sleep(min(left, 0.5))

    def _set(self, state: int, why: str = "") -> None:
        if state != self.state:
            self.state = state
            for queue in self._watchers:
                queue.put_nowait((state, why))

    def fault(self, state: int = ABORTED, why: str = "a fault (simulated)") -> None:
        """The module leaves Execute by itself: Aborted, Stopped, or Unreachable (its server gone)."""
        self.reachable = state != UNREACHABLE
        self._set(state, why)

    async def abort(self, why: str = "") -> str | None:
        """Aborted at once (a person's order); None, or why not."""
        self.fault(ABORTED, why or "aborted by an order")
        return None

    def connection(self, connected: bool) -> None:
        """Its module unplugged (Unreachable), or plugged in again (powered up: Stopped)."""
        if not connected:
            self.fault(UNREACHABLE, "disconnected (simulated)")
        elif not self.reachable:
            self.back()

    def back(self) -> None:
        """Reachable again (as it was before it went away)."""
        self.reachable = True
        self._set(STOPPED, "reachable again")

    async def bring_up(self, session: str, timeout: float) -> int:
        from ..clock import current
        clock = current()
        if not self.reachable:
            raise ModuleError("the module is not reachable", UNREACHABLE)
        if self.occupied_by not in (None, session):
            raise ModuleError(f"occupied by {self.occupied_by}", self.state)
        self.occupied_by = session
        try:
            if self.start_fails > 0:
                self.start_fails -= 1
                await clock.sleep(self.seconds)
                self._set(ABORTED, "did not start (simulated)")
                raise ModuleError("Start ended in Aborted (simulated)", ABORTED)
            for turn in range(4):
                if self.state == EXECUTE:
                    return EXECUTE
                step = {ABORTED: (CLEARING, STOPPED), STOPPED: (RESETTING, IDLE), IDLE: (STARTING, EXECUTE)}.get(self.state)
                if step is None or (turn > 0 and self.state == ABORTED):     # an abort meanwhile: not cleared
                    raise ModuleError(f"the module is {name(self.state)}", self.state)
                for state in step:
                    before = self.state
                    await clock.sleep(self.seconds)
                    if self.state != before:                                   # aborted meanwhile
                        raise ModuleError(f"the module is {name(self.state)}", self.state)
                    self._set(state)
            raise ModuleError("the module did not reach Execute", self.state)
        finally:
            self.occupied_by = None

    async def stop(self, session: str, timeout: float) -> int:
        """To Stopped: Stop from Idle or Execute (Stopping), Clear from Aborted (Clearing)."""
        from ..clock import current
        if not self.reachable:
            raise ModuleError("the module is not reachable", UNREACHABLE)
        if self.occupied_by not in (None, session):
            raise ModuleError(f"occupied by {self.occupied_by}", self.state)
        step = {EXECUTE: (STOPPING, STOPPED), IDLE: (STOPPING, STOPPED), ABORTED: (CLEARING, STOPPED)}.get(self.state, ())
        for state in step:
            before = self.state
            await current().sleep(self.seconds)
            if self.state != before:                                           # aborted meanwhile: not cleared
                raise ModuleError(f"the module is {name(self.state)}", self.state)
            self._set(state)
        if self.state != STOPPED:
            raise ModuleError(f"the module is {name(self.state)}", self.state)
        return STOPPED

    async def set_mode(self, session: str, mode: int, timeout: float) -> int:
        """Stopped, then in the unit mode ``mode`` (left Stopped)."""
        if self.mode != mode:
            await self.stop(session, timeout)
            self.mode = mode
        return self.state

    async def watch(self) -> AsyncIterator[tuple[int, str]]:
        queue: asyncio.Queue = asyncio.Queue()
        self._watchers.append(queue)
        try:
            yield (self.state if self.reachable else UNREACHABLE), ""
            while True:
                yield await queue.get()
        finally:
            self._watchers.remove(queue)


class Moduled:
    """A resource agent with a module (see the module's description). ``module_port()``: what reads and
    commands it (None: no module, always usable). ``module_state``: its state as last seen."""

    start_seconds: float = 60.0
    module_state: int | None = None
    unit_mode: str = PRODUCTION                       # the line's unit mode, as the last ``set mode`` gave it
    connected: bool | None = None                      # as the registration last found it; None: nobody registers it
    waits_for_reset = False                            # connected while the line runs: brought up by a person's reset
    unconfirmed: tuple[str, str] | None = None         # (unit, step) cut off, the module perhaps still at work on it
    _bringing_up = False
    _stopped_by_order = False                          # Stopping, Stopped: the agent's order, not a fault
    _aborts = 0                                        # aborts ordered so far: one wins over what runs meanwhile

    def module_port(self) -> ModulePort | None:                     # pragma: no cover (overridden)
        return None

    def module_session(self, when: str) -> str:
        """The occupation session it brings the module up under (an agent that holds it: one for its life)."""
        return f"{self.address}:{when}"

    @property
    def module_ok(self) -> bool:
        """The module can run skills now (in Execute; no module: yes)."""
        return self.connected is not False and not self.waits_for_reset and (
            self.module_port() is None or (self.module_state == EXECUTE and self.unit_mode == PRODUCTION))

    @property
    def away(self) -> bool:
        """Disconnected and out of reach: nothing there to command (one whose service alone is away still is)."""
        return self.connected is False and self.module_state in (None, UNREACHABLE)

    async def connection(self, connected: bool | None, why: str = "") -> bool:
        """The registration found the module connected or disconnected (see the module's description); whether
        that is news."""
        before, usable = self.connected, self.module_ok
        if connected == before:
            return False
        self.connected = connected
        if connected is False:
            self.waits_for_reset = self.module_port() is not None
        elif self.module_state == EXECUTE and getattr(self.module_port(), "sees_loss", True):
            self.waits_for_reset = False                      # it never left Execute, or someone brought it there
        self.trace("module", event="disconnected" if connected is False else "connected", why=why or None)
        port = self.module_port()
        if hasattr(port, "connection"):                       # a simulated module goes and comes with it
            port.connection(connected is not False)
        if not self.running:
            return True
        if connected is False and usable:
            await self.events.publish(MODULE_FAULT, state="Disconnected", before=name(self.module_state),
                                      why=why or "the module was disconnected from the line")
        if hasattr(self, "publish_state"):
            await self.publish_state()
        await self._announce(self.lifecycle)
        return True

    async def abort_module(self, why: str = "") -> str | None:
        """A person's order (the line aborted): the module aborted at once, its skill with it; None, or why
        not. Its watch then sees the fault (ModuleFault) as for any; ``recover`` brings it back."""
        port = self.module_port()
        if port is None:
            return "it has no module"
        if not hasattr(port, "abort"):
            return f"its module ({type(port).__name__}) cannot be aborted from here"
        self._aborts += 1
        self.trace("module", event="abort ordered", why=why or None)
        return await port.abort(why)

    async def _abort_wins(self, port, aborts: int, what: str) -> str | None:
        """An abort ordered while ``what`` ran (``aborts``: the count before it) wins: the module aborted
        again, as a bring-up or a stop under way may have cleared or moved it meanwhile; why, or None."""
        if self._aborts == aborts:
            return None
        if hasattr(port, "abort"):
            await port.abort(f"aborted while {what}")
        self.trace("module", event="aborted meanwhile", what=what)
        return f"the line aborted while {what}: the module aborted again"

    @property
    def taken_out(self) -> bool:
        """Taken out of the line by a person's order (``take out``): the operator's, not the line's."""
        return getattr(self, "available", True) is False and self.module_port() is not None

    # A step cut off ------------------------------------------------------------------------------------

    async def cut_off_before(self) -> None:
        """At its start: the step its last incarnation left in the middle, as its state still says (that one crashed, or
        its process died)."""
        try:
            kept = await self.runtime.transport.latest(f"resource/{self.address}/state")
            state = json.loads(kept[0].payload) if kept else {}
        except (LookupError, ValueError, OSError, RuntimeError) as e:
            self.trace("error", where="its last state", error=f"{type(e).__name__}: {e}")
            return
        state = state if isinstance(state, dict) else {}
        left = state.get("unconfirmed") or state.get("doing") or (("", "") if state.get("busy") else None)
        if left:
            self.unconfirmed = (str(left[0]), str(left[1]))

    def rest_awaited(self) -> None:
        """Take no step until the module is seen at rest (``unconfirmed`` set)."""
        if self.unconfirmed is not None and not getattr(self, "_awaiting_rest", False):
            self._awaiting_rest = True
            self.spawn(self._until_at_rest(), "at rest")

    async def _until_at_rest(self) -> None:
        unit, step = self.unconfirmed
        self.trace("module", event="a step cut off", about_unit=unit, about_step=step)
        try:
            at_rest = getattr(self.module_port(), "at_rest", None)
            while at_rest is not None:
                try:
                    await at_rest()
                    break
                except (ModuleError, OSError, RuntimeError, asyncio.TimeoutError):   # out of reach: not known yet
                    await self.clock.sleep(1.0)
            self.unconfirmed = None
        finally:
            self._awaiting_rest = False
        self.trace("module", event="at rest", about_unit=unit, about_step=step)
        await self.publish_state()

    async def start_module(self) -> None:
        """The start-up procedure's step: the module brought to Execute, or ModuleFault and NotReady. Not while
        the line is Stopped or Aborted (its reset brings it up), nor outside Production: then it is put in
        the line's mode and released, as the line's ``set mode`` does (an agent restarted meanwhile)."""
        port = self.module_port()
        if port is None:
            return
        line = await kept_line(self)
        mode = line.get("mode")
        if self.connected is False or self.waits_for_reset:
            self.unit_mode = mode if mode in UNIT_MODES else self.unit_mode
            self.waits_for_reset = self._stopped_by_order = True      # Stopped, it is no fault
            if self.connected is False and hasattr(port, "connection"):
                port.connection(False)
            self.trace("module", event="not brought up: " + ("disconnected" if self.connected is False
                                                            else "it waits for a person's reset"))
            return
        if self.taken_out:                                # (restarted after a crash: a person had taken it out)
            self.unit_mode, self._stopped_by_order = mode if mode in UNIT_MODES else self.unit_mode, True
            self.trace("module", event="not brought up: taken out of the line")
            return
        if mode in UNIT_MODES and mode != PRODUCTION:
            self.unit_mode, self._stopped_by_order = mode, True
            if hasattr(port, "set_mode"):
                try:
                    self.module_state = await asyncio.wait_for(
                        port.set_mode(self.module_session("mode"), UNIT_MODES[mode], self.start_seconds), self.start_seconds)
                except (ModuleError, asyncio.TimeoutError, OSError) as e:
                    self.trace("module", event="not put in the line's mode", mode=mode, why=str(e) or "in time")
            if hasattr(port, "let_go"):
                await port.let_go()
            self.trace("module", event="the line's mode at start", mode=mode)
            return
        if line.get("state") in LINE_HALTED:
            self._stopped_by_order = True                 # the line's, not a fault: its reset brings it up
            self.trace("module", event="not brought up: the line is " + line["state"])
            return
        try:
            await self._bring_up(port, "starting")
        except ModuleError as e:
            raise NotReady(f"its module did not reach Execute: {e}") from e
        await self._halted_meanwhile(port)
        if line.get("orchestrator") not in (None, "mas") and hasattr(port, "let_go"):
            await port.let_go()                           # the other orchestrator's to occupy

    async def _halted_meanwhile(self, port: ModulePort) -> None:
        """The line stopped or aborted while the module was brought up at the agent's start (its orders do not
        reach an agent that is starting): the module aborted or stopped after all."""
        state = (await kept_line(self)).get("state")
        if state not in LINE_HALTED:
            return
        self.trace("module", event="the line is " + state + " meanwhile")
        self._stopped_by_order = True
        try:
            if state == "Aborted" and hasattr(port, "abort"):
                self._aborts += 1
                await port.abort("the line aborted while the module was brought up")
                self.module_state = ABORTED
            elif hasattr(port, "stop"):
                self.module_state = await asyncio.wait_for(
                    port.stop(self.module_session("stopping"), self.start_seconds), self.start_seconds)
        except (ModuleError, asyncio.TimeoutError, OSError) as e:
            raise NotReady(f"the line is {state} and its module was not halted: {e or 'in time'}") from e

    async def _bring_up(self, port: ModulePort, when: str) -> None:
        self._bringing_up = True
        before, aborts = self.module_state, self._aborts
        try:
            state = await asyncio.wait_for(port.bring_up(self.module_session(when), self.start_seconds), self.start_seconds)
            aborted = await self._abort_wins(port, aborts, f"{when} its module")
            if aborted:
                raise ModuleError(aborted, ABORTED)
        except (ModuleError, asyncio.TimeoutError, OSError) as e:
            state = getattr(e, "state", None)
            why = str(e) or f"it did not reach Execute in {self.start_seconds:.0f} s"
            self.module_state = state
            self.trace("module", event="not in Execute", state=name(state), why=why, when=when)
            await self.events.publish(MODULE_FAULT, state=name(state), why=why, when=when)
            raise ModuleError(why, state) from e
        finally:
            self._bringing_up = False
        self.module_state, self._stopped_by_order, self.waits_for_reset = state, False, False
        self.trace("module", event="in Execute", when=when)
        await self.events.publish(MODULE_STATE, state=name(state), before=name(before) if before is not None else "",
                                  when=when)

    async def module_changed(self, state: int, why: str) -> None:
        """The module's state seen to change (``ModuleWatch``): published; a fault broadcast."""
        before, self.module_state = self.module_state, state
        if state == before:
            return
        if state == EXECUTE and (before is not None or getattr(self.module_port(), "sees_loss", True)):
            self.waits_for_reset = False                      # brought there by someone (the HMI)
        self.trace("module", event="state", state=name(state), before=name(before), why=why or None)
        await self.events.publish(MODULE_STATE, state=name(state), before=name(before) if before is not None else "",
                                  why=why)
        ordered = self._stopped_by_order and state in (STOPPING, STOPPED)
        if state in FAULTS and not self._bringing_up and not ordered and not self.taken_out and self.unit_mode == PRODUCTION:
            await self.events.publish(MODULE_FAULT, state=name(state), before=name(before) if before is not None else "",
                                      why=why or f"the module left Execute: {name(state)}")
        if hasattr(self, "publish_state"):
            await self.publish_state()
        await self._announce(self.lifecycle)

    async def recover(self) -> str | None:
        """A person's order: the module brought to Execute again; None, or why not."""
        port = self.module_port()
        if port is None:
            return "it has no module"
        if self.taken_out:
            return "its module is taken out of the line: the operator's until it is put back"
        if self.connected is False:
            return "its module is disconnected"
        if self.unit_mode != PRODUCTION:
            return f"the line is in {self.unit_mode}: the module is brought to Execute only in Production"
        try:
            await self._bring_up(port, "recovering")
        except ModuleError as e:
            return f"its module did not reach Execute: {e}"
        if hasattr(self, "publish_state"):
            await self.publish_state()
        await self._announce(self.lifecycle)
        return None


    async def stop_module(self) -> str | None:
        """The line's order: the module to Stopped (its Stopping procedure runs); None, or why not."""
        port = self.module_port()
        if port is None or self.taken_out or self.away:
            return None                                   # nothing to stop; taken out: the operator's
        if not hasattr(port, "stop"):
            return f"its module ({type(port).__name__}) cannot be stopped from here"
        if self.module_state in (ABORTING, ABORTED):
            # A fault (or an abort) is cleared by a person's reset, not by the line's stop.
            return f"its module is {name(self.module_state)}: a fault, cleared only by a person's reset"
        self._stopped_by_order, aborts = True, self._aborts
        try:
            state = await asyncio.wait_for(port.stop(self.module_session("stopping"), self.start_seconds),
                                           self.start_seconds)
        except (ModuleError, asyncio.TimeoutError, OSError) as e:
            self._stopped_by_order = False
            return f"its module did not reach Stopped: {e or 'in time'}"
        aborted = await self._abort_wins(port, aborts, "stopping its module")
        if aborted:
            self._stopped_by_order = False
            return aborted
        self.trace("module", event="stopped by order")
        await self.module_changed(state, "stopped by the line")
        return None

    async def set_mode(self, mode: str) -> str | None:
        """The line's order: the module in the unit mode ``mode``, stopped first and left Stopped (the line's
        reset brings it to Execute); in Maintenance and Manual released for an operator. None, or why not."""
        if mode not in UNIT_MODES:
            return f"no unit mode {mode!r}: {', '.join(UNIT_MODES)}"
        port = self.module_port()
        if port is not None and not hasattr(port, "set_mode"):
            return f"its module ({type(port).__name__}) takes no unit mode from here"
        before = self.unit_mode
        if self.away or self.taken_out:
            port = None                                   # back, it is in the line's mode for its agent
        if port is not None:
            self._stopped_by_order, aborts = True, self._aborts
            try:
                state = await asyncio.wait_for(port.set_mode(self.module_session("mode"), UNIT_MODES[mode],
                                                             self.start_seconds), self.start_seconds)
            except (ModuleError, asyncio.TimeoutError, OSError) as e:
                self._stopped_by_order = False
                return f"its module was not put in {mode}: {e or 'in time'}"
            aborted = await self._abort_wins(port, aborts, f"putting its module in {mode}")
            if aborted:
                self._stopped_by_order = False
                return aborted
            self.module_state = state
        self.unit_mode = mode
        self.trace("module", event="unit mode", mode=mode, before=before)
        await self.events.publish(MODULE_STATE, state=name(self.module_state), before=name(self.module_state),
                                  mode=mode, why=f"the line in {mode}")
        if port is not None and mode != PRODUCTION and hasattr(port, "let_go"):
            await port.let_go()                       # the operator's to occupy
        if hasattr(self, "publish_state"):
            await self.publish_state()
        await self._announce(self.lifecycle)
        return None


class ModuleWatch(Cyclic):
    """The module's state, watched while the agent runs (``Moduled``); a lost watch is taken up again."""
    critical = False

    async def run(self) -> None:
        agent = self.agent
        port = agent.module_port()
        if port is None:
            self.kill()
            return
        try:
            async for state, why in port.watch():
                await agent.module_changed(state, why)
        except Exception as e:                           # noqa: BLE001 (out of reach: said, and watched again)
            await agent.module_changed(UNREACHABLE, f"{type(e).__name__}: {e}")
        await agent.clock.sleep(2.0)
