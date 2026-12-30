"""A module held by its resource agent while the agent is ready (the user's decision of 8 Dec 2026): one
OPC UA link (modlink) for the agent's life, one occupation session (the agent's address), occupied when the
module is brought to Execute (the start-up, a ``recover`` order, put back, resumed) and again after the link
reconnects, released when the agent stops, is taken out or paused. Meanwhile no one else can command the
module; the HMI can still watch it. A person who must act on it orders ``recover`` (or takes the agent out,
which releases it).

It is the agent's ``ModulePort`` (``aaspire_mas.protocols.modules``): ``bring_up`` and ``watch``; and more:

- ``run``: a skill by its name, or the skill that realizes a capability, with parameter values (the skill's
  defaults for the rest), on the occupied module; how it ended (``modlink.module.Run``).
- ``build``: a skill the module does not have yet created in its running program, online (modsync over
  FORTE's management port, ``execute.rebuild``): described in its AAS (a skill editor's), or planned first
  (modplan: a composite of the module's skills that does the capability with the values asked for). The
  module's AAS is recorded afterwards (the skill Built, with its interface) and the link opened again for
  the new skill's variables, occupied under the same session before the old link is closed (the owner may
  occupy again), so the module is not free in between.

Re-occupying after a reconnect: if another session took the module meanwhile, the module is ``TAKEN`` for
the agent (a fault: it quotes Unavailable) until a ``recover`` order occupies it again.
"""
from __future__ import annotations

import asyncio
import copy
import sys
import urllib.parse

from aaspire_mas.protocols.modules import EXECUTE, TAKEN, UNREACHABLE, ModuleError

from .aas import Offer
from .execute import (HMI, MANAGEMENT_PORT, OCCUPY_SECONDS, CutOff, Executor, Failed, Result, end_unknown, ended, rebuild,
                      until_no_skill_runs)


def skills_of(module: dict) -> dict[str, str]:
    """The skills a module's AAS describes, with their deployment (Built, Described)."""
    skills = next((s for s in module.get("submodels", []) if s.get("idShort") == "Skills"), None) or {}
    found = {}
    for skill in skills.get("submodelElements") or []:
        if isinstance(skill.get("value"), list):
            deployment = next((e for e in skill["value"] if e.get("idShort") == "Deployment"), None)
            found[skill["idShort"]] = str(deployment.get("value")) if deployment else "Built"
    return found


def plan(module: dict, components: list[dict], capability: str, values: dict, results: tuple, name: str) -> dict:
    """A skill for ``capability`` with ``values`` planned from the module's own (modplan): the AAS with it
    described."""
    from modplan.compose import compose
    return compose(module, components, capability, dict(values), tuple(results), name=name).module


class HeldModule:
    """See the module's description. ``module``, ``components``: the module's AAS environment and its
    components'. ``resource``, ``connect``: what describes it and opens its link (tests; by default from the
    AAS, ``modlink``)."""

    def __init__(self, module: dict, components=(), timeout: float = 180.0, management_port: int = MANAGEMENT_PORT,
                 connect_seconds: float = 10.0, resource=None, connect=None):
        if str(HMI) not in sys.path:
            sys.path.insert(0, str(HMI))
        self.aas, self.components = module, list(components)
        self.resource = resource if resource is not None else self._describe(module)
        self.timeout, self.management_port, self.connect_seconds = timeout, management_port, connect_seconds
        self._connect = connect or (lambda resource: resource.connect())
        self.session: str | None = None
        self.held = False                    # occupied by its agent: occupied again after a reconnect
        self.lost: str | None = None         # why another session has it (TAKEN until occupied again)
        self.link = None
        self.reoccupied = 0                  # how often it was occupied again after a reconnect
        self.lifted = None                   # called when the module has a product off its shuttle, its skill still running
        self._remove = None
        self._queues: list[asyncio.Queue] = []
        self._tasks: set[asyncio.Task] = set()

    def _describe(self, module: dict):
        from modlink.aas import Environment, describe
        shell = module["assetAdministrationShells"][0]
        others = [s for env in self.components for s in env["submodels"]]
        return describe(Environment(shell, module["submodels"], others))

    @property
    def host(self) -> str:
        return urllib.parse.urlsplit(self.resource.endpoint).hostname

    @property
    def state_path(self) -> str:
        from modlink.module import Paths
        return Paths(self.resource).module_state()

    @property
    def state(self) -> int:
        """The module's state as the agent sees it: Unreachable without a link, Taken while another has it."""
        from modlink.codes import as_int
        if self.link is None or not self.link.connected:
            return UNREACHABLE
        if self.lost:
            return TAKEN
        return as_int(self.link.value(self.resource.root, self.state_path))

    def _module(self, link=None):
        from modlink import Module
        return Module(link or self.link, self.resource.root, session=self.session or "", resource=self.resource)

    # The link ------------------------------------------------------------------------------------------

    async def _open(self) -> None:
        if self.link is not None:
            return
        link = self._connect(self.resource)
        await link.start()
        if not await link.wait_connected(self.connect_seconds):
            await link.stop()
            raise ModuleError(f"{self.resource.endpoint} does not answer", UNREACHABLE)
        self.link, self._remove = link, link.add_listener(self._changed)

    def _put(self, state: int, why: str) -> None:
        for queue in self._queues:
            queue.put_nowait((state, why))

    def _changed(self, change) -> None:
        if change.path == "":
            if not change.connected:
                self._put(UNREACHABLE, f"{self.resource.endpoint}: the connection was lost")
            elif self.held:
                task = asyncio.get_running_loop().create_task(self._occupy_again())
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            else:
                self._put(self.state, "connected again")
        elif change.root == self.resource.root and change.path == self.state_path:
            self._put(self.state, "")

    async def _occupy_again(self) -> None:
        """Connected again while held: the module occupied again under the same session."""
        answer = await self._module().occupy(check=False)
        if answer.accepted:
            self.reoccupied += 1
            self._put(self.state, "connected again; occupied again")
        else:
            self.held = False
            self.lost = f"occupied by another session after the reconnect (ErrorID {answer.error_id})"
            self._put(TAKEN, self.lost)

    # ModulePort ----------------------------------------------------------------------------------------

    async def bring_up(self, session: str, timeout: float) -> int:
        """Occupy the module (and keep it), bring it to Execute (Clear, Reset, Start as it needs)."""
        await self._open()
        self.session = session
        module = self._module()
        answer = await module.occupy(check=False)
        if not answer.accepted:
            reason = answer.transport_error or f"ErrorID {answer.error_id}"
            self.lost = f"occupied by another session ({reason})"
            raise ModuleError(self.lost, TAKEN if not answer.transport_error else UNREACHABLE)
        self.held, self.lost = True, None
        try:
            await module.bring_to_execute(timeout)
        except (RuntimeError, asyncio.TimeoutError) as e:
            await self.let_go()
            raise ModuleError(str(e) or "it did not reach Execute", module.state) from e
        return module.state

    async def watch(self):
        """The module's state now and each change; Unreachable while its server is gone, Taken while
        another session has it."""
        queue: asyncio.Queue = asyncio.Queue()
        self._queues.append(queue)
        try:
            await self._open()
            yield self.state, ""
            while True:
                yield await queue.get()
        finally:
            self._queues.remove(queue)

    async def abort(self, why: str = "") -> str | None:
        """The module aborted at once (it is held: no occupation needed); None, or why not."""
        if self.link is None or not self.link.connected:
            return f"{self.resource.endpoint} is not connected"
        answer = await self._module().command("Abort", check=False)
        return None if answer.accepted else f"Abort refused (ErrorID {answer.error_id})"

    async def _held(self, session: str, act) -> int:
        """``act(module)`` on the module, occupied (again) and kept; its state then."""
        await self._open()
        self.session = session
        module = self._module()
        if not self.held:
            answer = await module.occupy(check=False)
            if not answer.accepted:
                raise ModuleError(f"occupied by another session (ErrorID {answer.error_id})", module.state)
            self.held, self.lost = True, None
        try:
            await act(module)
        except (RuntimeError, asyncio.TimeoutError) as e:
            raise ModuleError(str(e) or "it did not get there", module.state) from e
        return module.state

    async def stop(self, session: str, timeout: float) -> int:
        """The module to Stopped (its Stopping procedure runs); still held."""
        return await self._held(session, lambda module: module.bring_to_stopped(timeout))

    async def set_mode(self, session: str, mode: int, timeout: float) -> int:
        """Stopped, then in the unit mode ``mode``; still held (its agent lets it go outside Production)."""
        return await self._held(session, lambda module: module.put_in_mode(mode, timeout))

    async def at_rest(self) -> None:
        """Until none of the module's skills runs; raises while it does not answer."""
        await self._open()

        def states() -> dict[str, int]:
            if self.link is None or not self.link.connected:
                raise ModuleError(f"{self.resource.endpoint} is not connected", UNREACHABLE)
            module = self._module()
            return {name: module.skill_state(name) for name in self.resource.skills}
        await until_no_skill_runs(states)

    # Occupation ----------------------------------------------------------------------------------------

    async def occupy(self, session: str, seconds: float = OCCUPY_SECONDS) -> None:
        """The module occupied (again) and kept, waiting ``seconds`` for whoever has it for a moment."""
        await self._open()
        self.session = session
        until = asyncio.get_running_loop().time() + seconds
        while not (answer := await self._module().occupy(check=False)).accepted:
            if answer.transport_error or asyncio.get_running_loop().time() > until:
                raise ModuleError(f"it is not free: Occupy refused ({answer.transport_error or f'ErrorID {answer.error_id}'})",
                                  self.state)
            await asyncio.sleep(0.2)
        self.held, self.lost = True, None

    async def let_go(self) -> None:
        """Release the module (stopped, taken out, paused): others may occupy it."""
        held, self.held = self.held, False
        if held and self.link is not None and self.link.connected:
            await self._module().release(check=False)

    async def close(self) -> None:
        await self.let_go()
        for task in list(self._tasks):
            task.cancel()
        link, self.link = self.link, None
        if link is not None:
            if self._remove:
                self._remove()
            await link.stop()

    # Skills --------------------------------------------------------------------------------------------

    def skill_for(self, name: str):
        """The skill of that name, or the one that realizes the capability of that name (None)."""
        found = self.resource.skills.get(name)
        if found is None:
            try:
                found = self.resource.realizing(name)
            except KeyError:
                return None
        return found

    def built(self, name: str) -> bool:
        """The module runs this skill (or one realizing this capability) now."""
        skill = self.skill_for(name)
        return skill is not None and skills_of(self.aas).get(skill.name, "Built") == "Built"

    async def run(self, name: str, values: dict | None = None, timeout: float | None = None):
        """Run a skill (or the one that realizes a capability) on the occupied module; how it ended."""
        if not self.held:
            raise ModuleError(self.lost or "the module is not occupied by its agent", self.state)
        if self.state != EXECUTE:
            raise ModuleError(f"the module is not in Execute ({self.state})", self.state)
        skill = self.skill_for(name)
        if skill is None:
            raise KeyError(f"{self.resource.id_short} has no skill {name!r} on its interface")
        unwatched = self._watch_taken()
        try:
            return await self._module().run(skill.name, *skill.arguments(values), timeout=timeout or self.timeout)
        finally:
            unwatched()

    def _watch_taken(self):
        """During a skill: ``lifted`` called, once, when the module counts one product more taken off a shuttle
        (``Equipment/<Robot>/Taken``: ``aaspire_mas.protocols.handover``) than as the skill began. 0 is no count: the robot
        did not answer then, and what it reads next is no news. Returns what ends the watch."""
        root, lifted = self.resource.root, self.lifted
        path = next((p for p in self.resource.interface.variables if p.startswith("Equipment/") and p.endswith("/Taken")), None)
        before = self.link.value(root, path) if path is not None and lifted is not None else None
        if not before:
            return lambda: None

        def seen(change) -> None:
            nonlocal lifted
            if lifted is not None and change.root == root and change.path == path and (change.value or 0) > before:
                tell, lifted = lifted, None
                tell()
        return self.link.add_listener(seen)

    async def build(self, name: str, capability: str = "", values: dict | None = None, results: tuple = ()) -> list[str]:
        """Create skill ``name`` in the running program: as its AAS describes it, or planned for
        ``capability`` with ``values`` (modplan) if the AAS does not describe it. What was done."""
        module, done = self.aas, []
        if name not in skills_of(module):
            module = await asyncio.to_thread(plan, copy.deepcopy(module), self.components, capability or name,
                                             values or {}, results, name)
            done.append(f"planned {name} for {capability or name} (modplan)")
        changed, recorded = await asyncio.to_thread(rebuild, module, self.components, self.host, self.management_port)
        done += changed
        await self._switch(recorded)
        return done

    async def _switch(self, recorded: dict) -> None:
        """The module's AAS after a change: described again, and a link for its interface, occupied
        under the same session before the old one closes."""
        self.aas = recorded
        resource = self._describe(recorded)
        if resource.interface == self.resource.interface:
            self.resource = resource
            return
        link = self._connect(resource)
        await link.start()
        if not await link.wait_connected(self.connect_seconds):
            await link.stop()
            raise ModuleError(f"{resource.endpoint} does not answer after the change", UNREACHABLE)
        old, remove = self.link, self._remove
        self.resource = resource
        if self.held:
            await self._module(link).occupy()
        if remove:
            remove()
        self.link, self._remove = link, link.add_listener(self._changed)
        if old is not None:
            await old.stop()
        self._put(self.state, f"{resource.id_short}'s interface read again")


class HeldExecutor(Executor):
    """The executor of an agent that holds its module (``HeldModule``) from its start-up on, and not for each step alone:
    nobody else can command the module between two steps. Let go when the agent stops, is paused or taken out, outside
    Production, and while the line is the other orchestrator's; occupied again with the next step (or ``recover``)."""

    holds = True

    def __init__(self, module: dict, components=(), timeout: float = 180.0, held: HeldModule | None = None):
        self.held = held if held is not None else HeldModule(module, components, timeout)
        self._changed: dict | None = None              # the module's AAS since it changed: taken with the next call

    @property
    def lifted(self):
        return self.held.lifted

    @lifted.setter
    def lifted(self, act) -> None:
        self.held.lifted = act

    @property
    def host(self) -> str:
        return self.held.host

    def take_over(self, module: dict) -> None:
        """The module's AAS changed (a skill created, say): its interface read again with the next call, still held."""
        self._changed = module

    async def _up_to_date(self) -> None:
        if self._changed is not None:
            await self.held._switch(self._changed)
            self._changed = None

    async def bring_up(self, session: str, timeout: float) -> int:
        await self._up_to_date()
        return await self.held.bring_up(session, timeout)

    async def stop(self, session: str, timeout: float) -> int:
        return await self.held.stop(session, timeout)

    async def set_mode(self, session: str, mode: int, timeout: float) -> int:
        return await self.held.set_mode(session, mode, timeout)

    async def abort(self, why: str = "") -> str | None:
        held = self.held
        if not held.held and held.link is not None and held.link.connected:     # let go: occupied for the call
            try:
                await held.occupy(held.session or "abort", seconds=0.0)
            except ModuleError as e:
                return str(e)
            try:
                return await held.abort(why)
            finally:
                await held.let_go()
        return await held.abort(why)

    async def at_rest(self) -> None:
        await self.held.at_rest()

    def watch(self):
        return self.held.watch()

    async def let_go(self) -> None:
        await self.held.let_go()

    async def close(self) -> None:
        await self.held.close()

    async def run(self, offer: Offer, session: str) -> Result:
        """``session``: not used, the module is its agent's (``bring_up``'s session)."""
        held = self.held
        try:
            await self._up_to_date()
            if held.skill_for(offer.skill) is None:
                raise Failed(f"{held.resource.id_short} has no skill {offer.skill} on its interface")
            if not held.held and held.lost is None:
                await held.occupy(held.session or session)
        except (ModuleError, OSError, asyncio.TimeoutError) as e:                 # nothing begun
            raise Failed(f"{offer.skill}: {e or type(e).__name__}") from e
        try:
            run = await held.run(offer.skill, offer.arguments)
        except Exception as e:
            raise (CutOff if end_unknown(e) else Failed)(f"{offer.skill}: {type(e).__name__}: {e}") from e
        return ended(offer, run)
