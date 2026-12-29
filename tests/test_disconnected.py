"""A module unplugged from the line and plugged in again, as the registration service writes it in its AAS
(Variables, Registration: deploy/reconcile.py): its agent stays, offers nothing and stands nowhere meanwhile, the
units go elsewhere, the line resets and stops without it; back, at its new place, it waits for a person's reset."""
import asyncio
import copy
from pathlib import Path
import sys

import pytest

pytest.importorskip("aas_model")

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(ROOT / "aseptic-line" / "cell" / "examples")]

import example_line                                                         # noqa: E402
from modgen.spec import Location                                             # noqa: E402
from modreg.frames import place                                              # noqa: E402
from modreg.plancheck import at                                              # noqa: E402

from aaspire_mas import Runtime, SimClock, run                                # noqa: E402
from aaspire_mas.gateway import Gateway                                       # noqa: E402
from aaspire_mas.governance import order                                      # noqa: E402
from aaspire_mas.line.aas import connected, dock_point                           # noqa: E402
from aaspire_mas.line.execute import SimulatedExecutor                        # noqa: E402
from aaspire_mas.line.manager import Manager, digest                          # noqa: E402
from aaspire_mas.line.resource import UNAVAILABLE                             # noqa: E402
from aaspire_mas.protocols.events import RELOCATED                            # noqa: E402
from aaspire_mas.protocols.modules import EXECUTE, MODULE_FAULT, STOPPED, SimulatedModule   # noqa: E402
from aaspire_mas.supervisor import Supervisor                                 # noqa: E402
from aaspire_mas.trace import MemoryTracer                                    # noqa: E402


class Server:
    url = "http://aas.invalid"

    def __init__(self, envs):
        self.envs = {env["assetAdministrationShells"][0]["id"]: env for env in envs}

    def shells(self):
        return [env["assetAdministrationShells"][0] for env in self.envs.values()]

    def environment(self, shell):
        return self.envs[shell["id"] if isinstance(shell, dict) else shell]

    def put(self, env):
        self.envs[env["assetAdministrationShells"][0]["id"]] = env


def registered(env: dict, here: bool) -> dict:
    """``env`` as the registration marks it: connected (at W2) or not."""
    env = copy.deepcopy(env)
    variables = next(s for s in env["submodels"] if s["idShort"] == "Variables")
    variables["submodelElements"] = [e for e in variables["submodelElements"] if e["idShort"] != "Registration"] + [
        {"idShort": "Registration", "modelType": "SubmodelElementCollection", "value": [
            {"idShort": "Connected", "modelType": "Property", "valueType": "xs:boolean", "value": str(here).lower()},
            {"idShort": "Place", "modelType": "Property", "valueType": "xs:string", "value": "west 1" if here else ""}]}]
    return env


@pytest.fixture(scope="module")
def resources():
    found, _ = example_line.build()
    table = example_line.table()
    return {**found, table["assetAdministrationShells"][0]["idShort"]: table}


def on_the_line(envs, act, modules=None, without=()):
    """``act(manager, server, runtime)`` on a manager of simulated modules, read once."""
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            supervisor = Supervisor()
            await supervisor.start()
            manager = Manager("http://aas.invalid", executor="simulated", reconfigure=False, supervisor=supervisor,
                              without=without)
            manager.server = server = Server(envs)
            if modules is not None:
                manager.executor_for = lambda env: SimulatedExecutor(
                    module=modules.get(env["assetAdministrationShells"][0]["idShort"]))
            await manager.sync()
            try:
                return await act(manager, server, runtime)
            finally:
                await supervisor.stop()
    return run(main(), SimClock())


def identity(env):
    return env["assetAdministrationShells"][0]["id"]


def filling(resources):
    return next(env for name, env in resources.items() if name.startswith("FillingModule"))


def test_connected_is_what_the_registration_wrote_and_unknown_without_one(resources):
    env = filling(resources)
    assert connected(env) is None
    assert connected(registered(env, True)) is True and connected(registered(env, False)) is False
    assert digest(registered(env, True)) == digest(registered(env, False))       # no change of the module itself


def test_a_module_unplugged_offers_nothing_and_back_at_another_place_waits_for_a_person(resources):
    env = filling(resources)
    moved = registered(place(copy.deepcopy(env), "ModuleBase", example_line.table_base(),
                             Location(x=720.0, y=360.0, rz=90.0)), True)
    others = [e for e in resources.values() if e is not env]

    async def act(manager, server, runtime):
        agent = manager.agents[identity(env)]
        before = (agent.dock, agent.module_ok)
        events = await manager.supervisor.events.subscribe(MODULE_FAULT, RELOCATED)
        agent.busy = True                                       # a step running: told all the same
        server.put(registered(env, False))
        changed = await manager.sync()
        agent.busy = False
        await asyncio.sleep(1)
        away = (agent.dock, agent.module_ok, agent.away, (await agent.assess({}, "vial", {})).kind)
        told = [await events.get(0.5) for _ in range(2)]
        while_away = await order(runtime.transport, agent.address, "recover", "operator", "try it")
        again = await manager.sync()
        server.put(moved)
        back = await manager.sync()
        await asyncio.sleep(1)
        waiting = (agent.module_state, agent.module_ok, agent.waits_for_reset)
        reasons = (await agent.assess({}, "vial", {})).reasons
        reset = await order(runtime.transport, agent.address, "recover", "operator", "it stands at N1")
        await events.close()
        return agent, manager.agents[identity(env)], before, changed, away, told, while_away, again, back, waiting, reasons, reset
    agent, same, before, changed, away, told, while_away, again, back, waiting, reasons, reset = on_the_line(
        [*others, registered(env, True)], act)
    assert same is agent                                                   # the same agent, with its stock and timings
    assert before[0] is not None and before[1]
    assert f"{agent.address} disconnected" in changed and again == []
    assert away == (None, False, True, UNAVAILABLE)
    assert (MODULE_FAULT, "Disconnected") in [(e.kind, e.data.get("state")) for e in told if e]
    assert not while_away["accepted"] and "disconnected" in while_away["why"]
    expected = dock_point([*others, moved], agent.name)
    assert f"{agent.address} connected" in back and f"{agent.address} at {expected}" in back and expected != before[0]
    assert waiting == (STOPPED, False, True) and "waits for a person's reset" in reasons[0]
    assert reset["accepted"] and agent.module_state == EXECUTE and agent.module_ok and not agent.waits_for_reset


def test_a_run_without_a_module_leaves_it_alone_though_it_is_connected(resources):
    """One under repair: its program answers, with nothing wired to it. A slip in its name is refused."""
    env = registered(filling(resources), True)
    others = [e for e in resources.values() if e is not filling(resources)]
    modules = {env["assetAdministrationShells"][0]["idShort"]: SimulatedModule(state=STOPPED)}

    async def act(manager, server, runtime):
        return dict(manager.agents), manager.starting, await manager.sync()
    agents, starting, again = on_the_line([*others, env], act, modules, without=("Filling",))
    assert identity(env) not in agents and agents and not starting and again == []
    assert next(iter(modules.values())).state == STOPPED                          # not reset
    with pytest.raises(ValueError, match="no module Fillling to do without.*filling"):
        on_the_line([*others, env], act, without=("Filling", "Fillling"))


@pytest.mark.parametrize("first", ["disconnected at the start", "new to the running line"])
def test_a_module_that_connects_while_the_line_runs_is_not_brought_up_by_itself(resources, first):
    env = filling(resources)
    others = [e for e in resources.values() if e is not env]
    given = [registered(env, False)] if first.startswith("disconnected") else []

    async def act(manager, server, runtime):
        server.put(registered(env, True))
        await manager.sync()
        await asyncio.sleep(1)
        agent = manager.agents[identity(env)]
        return agent.running, agent.connected, agent.module_state, agent.module_ok, agent.dock is not None
    assert on_the_line([*others, *given], act) == (True, True, STOPPED, False, True)


@pytest.mark.parametrize("sees_loss, usable", [(True, True), (False, False)])
def test_one_whose_service_alone_was_away_is_usable_at_once_if_its_state_was_seen_all_the_while(resources, sees_loss, usable):
    """FORTE runs on and stays in Execute while the module's service does not answer. Through the DMP the state kept in
    the database may be from before the module was unplugged: then a person resets it."""
    env = filling(resources)

    async def act(manager, server, runtime):
        agent = manager.agents[identity(env)]
        SimulatedExecutor.connection, kept = lambda self, connected: None, SimulatedExecutor.connection
        SimulatedExecutor.sees_loss = sees_loss
        try:
            server.put(registered(env, False))
            await manager.sync()
            away = agent.module_ok, agent.module_state
            server.put(registered(env, True))
            await manager.sync()
            return away, agent.module_ok
        finally:
            SimulatedExecutor.connection = kept
            del SimulatedExecutor.sees_loss
    assert on_the_line(list(resources.values()), act) == ((False, EXECUTE), usable)


def test_a_module_not_ready_at_first_is_taken_in_and_placed_once_it_is(resources):
    env = filling(resources)
    name = env["assetAdministrationShells"][0]["idShort"]

    async def act(manager, server, runtime):
        missing = identity(env) not in manager.agents
        await asyncio.sleep(30)                                 # the supervisor's tries
        changed = await manager.sync()
        agent = manager.agents.get(identity(env))
        return missing, changed, agent is not None and agent.running and agent.dock is not None, dict(manager.starting)
    missing, changed, placed, starting = on_the_line(list(resources.values()), act, {name: SimulatedModule(start_fails=1)})
    assert missing and placed and starting == {} and f"started {name.lower()}" in changed


def test_the_line_stops_without_a_module_that_is_away(resources):
    env = filling(resources)

    async def act(manager, server, runtime):
        gateway = Gateway(runtime.transport)
        await gateway.publish()
        server.put(registered(env, False))
        await manager.sync()
        await asyncio.sleep(1)
        machine = next(m for m in await gateway.machines() if m["agent"] == manager.agents[identity(env)].address)
        answer = await manager.agents[identity(env)].stop_module()
        missing = await gateway._not_stopped([{"agent": machine["agent"], "accepted": True}])
        return machine, answer, missing
    machine, answer, missing = on_the_line(list(resources.values()), act)
    assert machine["connected"] is False and not machine["available"]
    assert answer is None and missing == []


# A batch on the lab's table with one of its two stoppering modules unplugged and plugged in again ---------------

DOCKS = {"LoadingModule": "Infeed", "FillingModule": "Filling", "StopperingModule": "Stoppering",
            "Stoppering2Module": "Stoppering2", "CappingModule": "Capping", "InspectionModule": "Inspection",
            "UnloadingModule": "Outfeed"}
SECONDS = {"Loading": 2.0, "Filling": 10.0, "Stoppering": 15.0, "Capping": 3.0, "Inspection": 2.0, "Unloading": 2.0}


def unplugged_batch(units: int = 9, into: float = 3.0, plug_in: float = 30.0, reset: float = 40.0) -> dict:
    """``units`` vials on three shuttles through the example line with a second stoppering module, which is unplugged
    ``into`` s into its first step, plugged in and reset by a person so many seconds later: every step (who, where,
    when), what the manager said when, and the second module's agent. In simulated time; the skills take ``SECONDS``."""
    from test_merged_line import GOOD, PROCESS, VIAL, stand_in
    from aaspire_mas.line.aas import is_module
    found, _ = example_line.build()
    modules = {k: v for k, v in found.items() if is_module(v)}
    for name, capability in (("LoadingModule", "Loading"), ("UnloadingModule", "Unloading")):
        modules[name] = stand_in(modules["InspectionModule"], name, capability)
    second = copy.deepcopy(modules["StopperingModule"])
    shell = second["assetAdministrationShells"][0]
    shell.update(id=shell["id"] + "2", idShort="Stoppering2Module")
    modules["Stoppering2Module"] = registered(second, True)

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            supervisor = Supervisor()
            await supervisor.start()
            manager = Manager(Server.url, executor="simulated", reconfigure=False, supervisor=supervisor, every=1.0,
                              table="lab-places", shuttles=3, at={n.lower(): s for n, s in DOCKS.items()})
            manager.server = server = Server([*modules.values(), *example_line.shuttles().values(), example_line.table(),
                                              VIAL, PROCESS])
            manager.executor_for = lambda env: SimulatedExecutor(
                next(s for k, s in SECONDS.items() if env["assetAdministrationShells"][0]["idShort"].startswith(k)),
                results=GOOD)
            await manager.start()
            try:
                began, said, when = runtime.clock.monotonic(), [], {}
                await manager.place("Vial2mL", units)
                agent = manager.agents[shell["id"]]

                async def person():
                    async def until(second):
                        await runtime.clock.sleep(max(0.0, began + second - runtime.clock.monotonic()))
                    while not agent.busy:
                        await runtime.clock.sleep(0.5)
                    await runtime.clock.sleep(into)
                    when["unplug"] = unplug = runtime.clock.monotonic() - began
                    server.put(registered(second, False))
                    await until(unplug + plug_in)
                    said.append(("away", agent.connected, agent.address in manager.transport.docks))
                    server.put(registered(second, True))
                    await until(unplug + reset)
                    said.append(("back", agent.connected, agent.module_ok, agent.waits_for_reset))
                    said.append(("reset", (await order(runtime.transport, agent.address, "recover", "operator",
                                                       "plugged in again"))["accepted"]))
                acting = asyncio.get_running_loop().create_task(person())
                await asyncio.wait_for(manager.batches[0].done.wait(), 3600)
                await acting
                steps = [{"unit": u.address, "step": d.step, "resource": d.resource, "outcome": d.outcome,
                          "start": round(d.start, 2), "end": round(d.end, 2), "shuttle": u.shuttle}
                         for u in manager.batches[0].units for d in u.history]
                return {"began": began, "wall": runtime.clock.now() - runtime.clock.monotonic(), "steps": steps,
                        "said": said, "complete": [u.complete for u in manager.batches[0].units],
                        "collisions": list(manager.transport.port.driver.collisions),
                        "unplug": when["unplug"], "reset": when["unplug"] + reset, "ok": agent.module_ok}
            finally:
                await manager.stop()
    return run(main(), SimClock())


def test_a_batch_goes_on_with_the_other_module_while_one_is_unplugged_but_for_the_vial_that_stood_there():
    pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                        exc_type=ImportError)
    from aaspire_mas.baby.planned_line import _routes_dir
    if not (_routes_dir() / "lab-places.json").exists():
        pytest.skip("planar-controller has no lab-places.json")
    ran = unplugged_batch()
    assert ran["complete"].count(True) == 8 and ran["collisions"] == []
    assert ran["said"] == [("away", False, False), ("back", True, False, True), ("reset", True)] and ran["ok"]
    zero = ran["began"] + ran["wall"]
    second = [(s["outcome"], s["start"] - zero) for s in ran["steps"] if s["resource"] == "stoppering2module"]
    assert [o for o, start in second if start < ran["unplug"]] == ["quarantine"]   # unplugged during its step
    cut_off = next(s["unit"] for s in ran["steps"] if s["outcome"] == "quarantine")
    assert [s["resource"] for s in ran["steps"] if s["unit"] == cut_off and s["step"] == "Stoppering"] == [
        "stoppering2module"]                                                 # not done again: its stopper may be half in
    assert not any(ran["unplug"] < start < ran["reset"] for _, start in second)    # back, not yet reset: no step
    assert "done" in [o for o, start in second if start > ran["reset"]]            # reset: it has its share again
