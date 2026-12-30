"""A resource agent whose skills run on a module: one resource agent per module (the user's answer of 8 Dec 2026 to
decision J1), offering its skills on the planned line as ``SkillResource`` does (quotes, bookings, the
contract net, the same orders), and controlling its module itself:

- **Occupation** while it is ready: its module (``aaspire_mas.line.held.HeldModule``) occupied under the
  agent's address when it is brought to Execute (start-up, ``recover``, put back, resumed) and again after
  a reconnect; released when the agent stops, is taken out or paused (after the step it runs, if any).
  Occupied by another session, the module is Taken for the agent: a fault, until ``recover``.
- **Running** a step: the module's skill over OPC UA (modlink), the one realizing ``Skill.capability``
  (or a skill of the module of that name; default the skill's name) with ``Skill.values``; the step fails
  when the skill ends Failed or Aborted, or the module is not the agent's; its results are the step's.
- **Building** a skill the module lacks (``Skill.built`` False; the module says which it has at start-up):
  created online when a proposal that needs it is accepted, as ``SkillResource`` does, but on the module:
  as its AAS describes it, or (``Skill.plan_for``: a capability) planned first with modplan for that
  capability with ``Skill.values``, under the skill's name; then recorded in the AAS. A planned skill has
  its values in it and is run without them.

A step's duration and a skill's setup stay what the agent is given (its quotes); what the module took
is in the step's results (``Seconds``).
"""
from __future__ import annotations

import asyncio

from aaspire_mas.governance import PUT_BACK, TAKE_OUT
from aaspire_mas.line.execute import end_unknown
from aaspire_mas.protocols.modules import RELEASE_MODULE, ModuleError

from .resource import Skill, SkillResource, StepCutOff, StepFailed

PAUSE, RESUME = "pause", "resume"


class ModuleResource(SkillResource):
    controls = SkillResource.controls + (RELEASE_MODULE,)

    def __init__(self, address: str, skills: list[Skill], dock: tuple[float, float, float] | None = None,
                 module=None, changeover: float = 0.0, runtime=None):
        """``module``: a ``HeldModule`` (or what behaves as one: tests)."""
        if module is None:
            raise ValueError(f"{address}: a ModuleResource needs its module")
        super().__init__(address, skills, dock, module, changeover, runtime)
        self.runs_as: dict[str, tuple[str, bool]] = {}         # skill -> (the module's skill, with its values)
        self.built_log: list[str] = []                           # what building skills did
        self._let_go_after = False

    def module_session(self, when: str) -> str:
        return self.address                                      # one session for the agent's life

    def target(self, skill: Skill) -> str:
        """What names the module's skill that runs it: a planned one by its own name."""
        return skill.name if skill.plan_for else skill.capability or skill.name

    async def prepare(self) -> None:
        for skill in self.skills.values():
            skill.built = self.module.built(self.target(skill))
        await super().prepare()

    # Steps ---------------------------------------------------------------------------------------------

    async def execute(self, skill: Skill) -> dict:
        name, with_values = self.runs_as.get(skill.name, (self.target(skill), True))
        try:
            if not self.module.held and self.module.lost is None:       # (let go for the line's other orchestrator)
                await self.module.occupy(self.address)
        except (ModuleError, OSError, asyncio.TimeoutError) as e:
            raise StepFailed(f"{skill.name} on {self.address}: {e or type(e).__name__}") from e
        self.module.lifted = self.lifted
        try:
            run = await self.module.run(name, skill.values if with_values else None)
        except (ModuleError, KeyError, ValueError, RuntimeError, ConnectionError, asyncio.TimeoutError) as e:
            raise (StepCutOff if end_unknown(e) else StepFailed)(
                f"{skill.name} on {self.address}: {type(e).__name__}: {e}") from e
        if not run.succeeded:
            state = {4: "Failed", 5: "Aborted"}.get(int(run.state), str(run.state))
            raise (StepCutOff if state == "Aborted" else StepFailed)(f"{skill.name} ({run.skill}) ended {state} on {self.address} (ErrorID {run.error_id})")
        return dict(run.results)

    async def build(self, skill: Skill) -> None:
        from aaspire_mas.line.held import skills_of
        target = self.target(skill)
        found = self.module.skill_for(target)
        described = found.name if found is not None else target if target in skills_of(self.module.aas) else None
        name = described or skill.name
        try:
            done = await self.module.build(name, skill.plan_for or target, skill.values, skill.results)
        except Exception as e:                                   # noqa: BLE001 (the step fails, said why)
            raise StepFailed(f"building {skill.name} on {self.address}: {type(e).__name__}: {e}") from e
        self.runs_as[skill.name] = (name, described is not None)
        self.built_log += done
        self.trace("module", event="built", skill=skill.name, module_skill=name, planned=described is None,
                   done=done[:20])

    async def perform(self, accept):
        try:
            return await super().perform(accept)
        finally:
            if self._let_go_after:
                self._let_go_after = False
                if not self.available or self.paused:
                    await self.module.let_go()

    # Orders and stopping -------------------------------------------------------------------------------

    async def control(self, action: str, arguments: dict) -> str | None:
        if action == RELEASE_MODULE:
            if self.doing:
                return f"{self.address} is at work"
            await self.module.let_go()
            return None
        found = await super().control(action, arguments)
        if found is not None:
            return found
        if action in (TAKE_OUT, PAUSE):
            if self.doing:
                self._let_go_after = True                        # after the step it runs
            else:
                await self.module.let_go()
        elif action in (PUT_BACK, RESUME) and self.available and not self.paused and not self.module.held:
            try:
                await self._bring_up(self.module, "put back" if action == PUT_BACK else "resumed")
            except ModuleError as e:
                return f"its module did not reach Execute: {e}"
            await self.publish_state()
            await self._announce(self.lifecycle)
        return None

    async def stop(self) -> None:
        await super().stop()
        await self.module.close()
