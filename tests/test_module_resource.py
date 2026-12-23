"""A station's agent with a module it holds (``ModuleResource`` on ``HeldModule``), against a fake module
server that answers as ModLib does (occupation by session, the PackML commands, a skill Dose with a Volume
and a Weight), behind modlink's own ``Link`` and ``Module``: the agent occupies its module while it is
ready, runs its steps on it, occupies it again after a reconnect (Taken if another session got it), lets
it go when taken out, paused or stopped, and builds a skill the module lacks (planned, then created)."""
import asyncio
from types import SimpleNamespace

import pytest

from aaspire_mas import Runtime, run
from aaspire_mas import baby
from aaspire_mas.baby import ModuleResource, Skill, Step
from aaspire_mas.governance import order
from aaspire_mas.line import held as held_module
from aaspire_mas.line.held import HeldModule
from aaspire_mas.protocols.modules import EXECUTE, MODULE_FAULT, STOPPED, TAKEN

pytest.importorskip("asyncua")
from modlink.aas import Parameter, SkillLink                                  # noqa: E402
from modlink.interface import Interface                                         # noqa: E402
from modlink.link import Answer, Link                                           # noqa: E402

ROOT = "Filling"
CLEARING, IDLE, ABORTED, RESETTING = 1, 4, 9, 15
RUNNING, SUCCEEDED, FAILED = 1, 3, 4


def skill_link(name: str, parameters=(Parameter("Volume", "mL", 0.5, 10.0, 1.0),)) -> SkillLink:
    base = f"Skills/{name}"
    return SkillLink(name, name, {c: f"{base}/{c}" for c in ("Start", "Stop", "Abort", "Reset")}, f"{base}/State",
                     f"{base}/ErrorID", {"Weight": f"{base}/Results/Weight"}, tuple(parameters))


class Resource(SimpleNamespace):
    def realizing(self, meaning):
        found = {"Filling": "Dose"}.get(meaning)
        if found is None or found not in self.skills:
            raise KeyError(meaning)
        return self.skills[found]


def resource(*skills: SkillLink) -> Resource:
    variables = ["Module/State", "Occupation/Occupied"] + [p for s in skills for p in (s.state, s.error, *s.results.values())]
    methods = ["Occupation/Occupy", "Occupation/Release"] + [f"Module/{c}" for c in ("Reset", "Start", "Stop", "Abort", "Clear")]
    methods += [p for s in skills for p in s.commands.values()]
    return Resource(id_short="filling", endpoint="opc.tcp://fake:4840", interface=Interface.of(ROOT, variables, methods),
                    skills={s.name: s for s in skills}, capabilities={}, module_commands={}, module_state="",
                    occupation={}, root=ROOT)


class Controller:
    """The module's OPC UA server: occupation by session (the owner may occupy again), PackML (Reset from
    Stopped, Start from Idle, Clear from Aborted), skills that end Succeeded after ``seconds``."""

    def __init__(self, seconds: float = 0.05):
        self.up, self.seconds = True, seconds
        self.state, self.owner = STOPPED, None
        self.skills: dict[str, int] = {}
        self.links: list["FakeLink"] = []
        self.runs: list[tuple[str, tuple]] = []
        self.fail_next = False

    def values(self) -> dict:
        found = {"Module/State": self.state, "Occupation/Occupied": self.owner is not None}
        for name, state in self.skills.items():
            found |= {f"Skills/{name}/State": state, f"Skills/{name}/ErrorID": 0, f"Skills/{name}/Results/Weight": 2.0}
        return found

    def _set(self, path: str, value) -> None:
        for link in self.links:
            if link.connected and path in link.module(ROOT).interface.variables:
                link._store(ROOT, path, value)

    def _module(self, state: int) -> None:
        self.state = state
        self._set("Module/State", state)

    def restart(self, taken_by: str | None = None) -> None:
        """The server goes away and comes back as a fresh start: Stopped, the occupation gone (or taken)."""
        self.up = False
        self.state, self.owner = STOPPED, taken_by

    def call(self, path: str, session: str, *args) -> Answer:
        if path == "Occupation/Occupy":
            if self.owner not in (None, session):
                return Answer(True, False, 5)
            self.owner = session
            self._set("Occupation/Occupied", True)
            return Answer(True, True)
        if path == "Occupation/Release":
            if self.owner != session:
                return Answer(True, False, 5)
            self.owner = None
            self._set("Occupation/Occupied", False)
            return Answer(True, True)
        if self.owner != session:
            return Answer(True, False, 5)
        if path.startswith("Module/"):
            command = path.split("/")[1]
            moves = {("Reset", STOPPED): (RESETTING, IDLE), ("Start", IDLE): (EXECUTE,), ("Clear", ABORTED): (CLEARING, STOPPED),
                     ("Abort", EXECUTE): (ABORTED,), ("Stop", EXECUTE): (STOPPED,)}
            if (command, self.state) not in moves:
                return Answer(True, False, 1)
            for state in moves[(command, self.state)]:
                self._module(state)
            return Answer(True, True)
        name, command = path.split("/")[1:3]
        if command != "Start" or self.state != EXECUTE or self.skills.get(name) == RUNNING:
            return Answer(True, False, 4)
        self.runs.append((name, args))
        self.skills[name] = RUNNING
        self._set(f"Skills/{name}/State", RUNNING)
        end = FAILED if self.fail_next else SUCCEEDED
        self.fail_next = False
        asyncio.get_running_loop().call_later(self.seconds, self._ended, name, end)
        return Answer(True, True)

    def _ended(self, name: str, state: int) -> None:
        self.skills[name] = state
        self._set(f"Skills/{name}/State", state)


class FakeLink(Link):
    """modlink's Link, connected to the Controller instead of an OPC UA server."""

    def __init__(self, controller: Controller, resource):
        super().__init__(resource.endpoint, [resource.interface])
        self.controller = controller
        controller.links.append(self)

    async def _supervise(self) -> None:
        while not self._stop.is_set():
            if self.controller.up and not self.connected:
                for path, value in self.controller.values().items():
                    if path in self.module(ROOT).interface.variables:
                        self._store(ROOT, path, value)
                self._set_connected()
            elif not self.controller.up and self.connected:
                self._set_disconnected("the server went away")
                self._clear()
            await self._sleep(0.02)
        self._clear()
        self._set_disconnected("stopped")

    async def call(self, root: str, path: str, *args) -> Answer:
        if not self.connected:
            return Answer(transport_error="not connected to the controller")
        return self.controller.call(path, *args)


def a_module(controller: Controller, *skills: SkillLink, aas: dict | None = None) -> HeldModule:
    return HeldModule(aas or {"submodels": []}, resource=resource(*(skills or (skill_link("Dose"),))),
                      connect=lambda r: FakeLink(controller, r), connect_seconds=2.0)


async def until(condition, seconds: float = 3.0) -> None:
    for _ in range(int(seconds / 0.02)):
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("not reached")


def test_the_agent_holds_its_module_while_it_is_ready_and_runs_its_steps_on_it():
    controller = Controller()

    async def main():
        async with Runtime():
            module = a_module(controller)
            line = await baby.start(resources={"filler": [Skill("Fill", 0.1, capability="Filling", values={"Volume": 2.0})]},
                                    modules={"filler": module})
            agent = line.resources["filler"]
            held_at_start = (controller.owner, controller.state, isinstance(agent, ModuleResource))
            other = controller.call("Occupation/Occupy", "hmi")             # another session: refused
            batch = await baby.order(line, 2, wip=1, steps=[Step("fill", "Fill", 0.1)])
            await asyncio.wait_for(batch.done.wait(), 20)
            held_between = controller.owner
            await agent.stop()
            return held_at_start, other, batch, held_between
    held_at_start, other, batch, held_between = run(main())
    assert held_at_start == ("filler", EXECUTE, True)
    assert not other.accepted
    assert controller.runs == [("Dose", (2.0,))] * 2                            # the capability's skill, its value
    assert all(u.complete for u in batch.units) and held_between == "filler"   # held between the steps
    assert controller.owner is None                                             # released when it stopped


def test_a_failed_skill_fails_the_step():
    controller = Controller()

    async def main():
        async with Runtime():
            line = await baby.start(resources={"filler": [Skill("Dose", 0.1)]}, modules={"filler": a_module(controller)})
            controller.fail_next = True
            batch = await baby.order(line, 1, wip=1, steps=[Step("fill", "Dose", 0.1)])
            await asyncio.wait_for(batch.done.wait(), 20)
            await line.resources["filler"].stop()
            return batch.units[0]
    unit = run(main())
    assert unit.history[0].outcome == "failed"           # (the unit does not ask the same station again)
    assert "ended Failed" in unit.history[0].detail


def test_after_a_reconnect_it_occupies_again_or_is_taken_until_a_recover_order():
    controller = Controller()

    async def main():
        async with Runtime() as runtime:
            module = a_module(controller)
            line = await baby.start(resources={"filler": [Skill("Dose", 0.1)]}, modules={"filler": module})
            agent = line.resources["filler"]
            events = await line.supervisor.events.subscribe(MODULE_FAULT)
            controller.restart()                                                # back, nobody has it
            await asyncio.sleep(0.1)
            controller.up = True
            await until(lambda: module.reoccupied == 1)
            first = (controller.owner, agent.module_state)                      # its again; Stopped: a fault
            recovered = await order(runtime.transport, "filler", "recover", "operator", "restarted")
            after_recover = (controller.owner, controller.state, agent.module_ok)
            controller.restart(taken_by="hmi")                                  # back, another session has it
            await asyncio.sleep(0.1)
            controller.up = True
            await until(lambda: agent.module_state == TAKEN)
            taken = agent.module_ok
            refused = await order(runtime.transport, "filler", "recover", "operator", "while the HMI has it")
            controller.call("Occupation/Release", "hmi")
            back = await order(runtime.transport, "filler", "recover", "operator", "the HMI let go")
            faults = [e.data["state"] for e in await drain(events)]
            await events.close()
            await agent.stop()
            return first, recovered, after_recover, taken, refused, back, faults, (controller.owner, controller.state)
    first, recovered, after_recover, taken, refused, back, faults, end = run(main())
    assert first == ("filler", STOPPED)
    assert recovered["accepted"] and after_recover == ("filler", EXECUTE, True)
    assert not taken and not refused["accepted"] and "occupied by another session" in refused["why"]
    assert back["accepted"]
    assert "Unreachable" in faults and "Stopped" in faults and "Taken" in faults
    assert end == (None, EXECUTE)


def test_taking_it_out_or_pausing_it_lets_the_module_go_and_putting_it_back_occupies_it_again():
    controller = Controller()

    async def main():
        async with Runtime() as runtime:
            line = await baby.start(resources={"filler": [Skill("Dose", 0.1)]}, modules={"filler": a_module(controller)})
            seen = [controller.owner]
            for action in ("take out", "put back", "pause", "resume"):
                answer = await order(runtime.transport, "filler", action, "operator", "a test")
                assert answer["accepted"], answer
                seen.append(controller.owner)
            await line.resources["filler"].stop()
            return seen
    assert run(main()) == ["filler", None, "filler", None, "filler"]


def test_a_skill_the_module_lacks_is_planned_and_created_when_a_step_needs_it(monkeypatch):
    """Fill2mL: the module has no such skill; its agent offers it after a reconfiguration, plans it for the
    capability Filling with 2 mL (modplan) when a proposal is accepted, creates it online (modsync), reads
    the module's interface again and runs it (its value in it: no arguments)."""
    controller = Controller()
    planned = []

    def plan(module, components, capability, values, results, name):
        planned.append((capability, values, results, name))
        return {"submodels": [{"idShort": "Skills", "submodelElements": [
            {"idShort": name, "value": [{"idShort": "Deployment", "value": "Described"}]}]}]}

    def rebuild(module, components, host, port):
        controller.skills["Fill2mL"] = 0
        recorded = {"submodels": [{"idShort": "Skills", "submodelElements": [
            {"idShort": "Fill2mL", "value": [{"idShort": "Deployment", "value": "Built"}]}]}]}
        return ["create Fill2mL"], recorded

    monkeypatch.setattr(held_module, "plan", plan)
    monkeypatch.setattr(held_module, "rebuild", rebuild)
    monkeypatch.setattr(HeldModule, "_describe", lambda self, aas: resource(skill_link("Dose"), skill_link("Fill2mL", ())))

    async def main():
        async with Runtime():
            module = a_module(controller)
            skill = Skill("Fill2mL", 0.1, setup=0.5, plan_for="Filling", values={"FillVolume": 2.0}, results=("FillWeight",))
            line = await baby.start(resources={"filler": [skill]}, modules={"filler": module})
            agent = line.resources["filler"]
            built_at_start = skill.built
            batch = await baby.order(line, 2, wip=1, steps=[Step("fill", "Fill2mL", 0.1)])
            await asyncio.wait_for(batch.done.wait(), 20)
            await agent.stop()
            return built_at_start, skill.built, batch, agent
    built_at_start, built_after, batch, agent = run(main())
    assert not built_at_start and built_after
    assert planned == [("Filling", {"FillVolume": 2.0}, ("FillWeight",), "Fill2mL")]
    assert [d.reconfigured for d in batch.units[0].history] == [True]
    assert controller.runs == [("Fill2mL", ())] * 2
    assert agent.built_log == ["planned Fill2mL for Filling (modplan)", "create Fill2mL"]


async def drain(stream, seconds=0.3) -> list:
    found = []
    while (event := await stream.get(seconds)) is not None:
        found.append(event)
    return found
