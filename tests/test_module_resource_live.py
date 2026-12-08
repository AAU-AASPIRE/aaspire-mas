"""The planned line's agent of the filling module (``ModuleResource`` on ``HeldModule``) against the module on
FORTE with its simulator (pc target): it holds the module while it is ready (another session is refused,
free again once the agent stops), runs the vials' fills over OPC UA by the capability Filling, occupies it
again when FORTE comes back after a restart (a recover order then brings it to Execute), and creates two
skills the module lacks in the running program when steps need them: BottomUpFilling as its AAS describes
it, and PlannedFilling planned with modplan for Filling 2.0 mL with its weight.

    python -m pytest tests/test_module_resource_live.py --module-forte-exe <a FORTE with every module>
"""
import asyncio
import copy
from pathlib import Path
import sys
import tempfile

import pytest

pytest.importorskip("aas_model")

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "aseptic-line" / "cell" / "eval"), str(ROOT / "aaspire-tools" / "tests")]

from aaspire_mas import Runtime, run                                         # noqa: E402
from aaspire_mas import baby                                                 # noqa: E402
from aaspire_mas.baby import Skill, Step                                     # noqa: E402
from aaspire_mas.governance import order                                     # noqa: E402
from aaspire_mas.line.held import HeldModule, skills_of                      # noqa: E402
from aaspire_mas.protocols.modules import EXECUTE, STOPPED                   # noqa: E402
from modreg.plancheck import at, children                                    # noqa: E402

FILL = Skill("Fill", 8.0, capability="Filling", values={"Volume": 2.0})


@pytest.fixture
def filling(request):
    """FORTE with the filling module and its simulator; the module's AAS (pc target) with its OPC UA
    endpoint where that FORTE serves it."""
    exe = request.config.getoption("--module-forte-exe")
    if not exe:
        pytest.skip("Pass --module-forte-exe to run the agents against FORTE")
    import scenarios
    bench = scenarios.Bench(Path(exe).resolve(strict=True), Path(tempfile.mkdtemp(prefix="held-")))
    try:
        bench.start(bench.boot())
        module, components = scenarios.delivered()
        module = copy.deepcopy(module)
        for interface in children(next(s for s in module["submodels"] if s["idShort"] == "AssetInterfacesDescription")):
            base = at(interface, "EndpointMetadata", "base")
            if base is not None:
                base["value"] = f"opc.tcp://127.0.0.1:{bench.ua_port}"
        yield module, components, bench
    finally:
        bench.close()


async def occupy_as(held: HeldModule, session: str) -> bool:
    """Whether another session may occupy the module now (released again at once if it may)."""
    from modlink import Module
    async with held.resource.connect() as link:
        assert await link.wait_connected(10)
        other = Module(link, held.resource.root, session=session, resource=held.resource)
        answer = await other.occupy(check=False)
        if answer.accepted:
            await other.release()
        return answer.accepted


async def until(condition, seconds: float) -> None:
    for _ in range(int(seconds / 0.1)):
        if condition():
            return
        await asyncio.sleep(0.1)
    raise AssertionError("not reached in time")


def test_it_holds_the_module_runs_the_fills_on_it_and_lets_it_go_when_it_stops(filling):
    module, components, bench = filling

    async def main():
        async with Runtime():
            held = HeldModule(module, components, management_port=bench.port)
            line = await baby.start(resources={"filler": [FILL]}, modules={"filler": held})
            agent = line.resources["filler"]
            while_held = await occupy_as(held, "hmi")
            batch = await baby.order(line, 2, wip=1, steps=[Step("fill", "Fill", 8.0)])
            await asyncio.wait_for(batch.done.wait(), 240)
            state = agent.module_state
            await agent.stop()
            after = await occupy_as(held, "hmi")
            return while_held, batch, state, after
    while_held, batch, state, after = run(main())
    assert not while_held and after
    assert [[(d.outcome, d.resource) for d in u.history] for u in batch.units] == [[("done", "filler")]] * 2
    assert state == EXECUTE


def test_after_forte_restarts_it_occupies_the_module_again_and_a_recover_order_brings_it_to_execute(filling, monkeypatch):
    import scenarios
    module, components, bench = filling

    async def main():
        async with Runtime() as runtime:
            held = HeldModule(module, components, management_port=bench.port)
            line = await baby.start(resources={"filler": [FILL]}, modules={"filler": held})
            agent = line.resources["filler"]
            port = bench.ua_port
            await asyncio.to_thread(bench.stop)
            await until(lambda: not agent.module_ok, 20)
            monkeypatch.setattr(scenarios, "free_port", lambda: port)        # FORTE again on the same port
            await asyncio.to_thread(bench.start, bench.boot())
            await until(lambda: held.reoccupied == 1 and agent.module_state == STOPPED, 90)
            refused = await occupy_as(held, "hmi")
            recovered = await order(runtime.transport, "filler", "recover", "test", "FORTE restarted", seconds=120)
            batch = await baby.order(line, 1, wip=1, steps=[Step("fill", "Fill", 8.0)])
            await asyncio.wait_for(batch.done.wait(), 240)
            await agent.stop()
            return refused, recovered, batch
    refused, recovered, batch = run(main())
    assert not refused and recovered["accepted"], recovered
    assert [d.outcome for d in batch.units[0].history] == ["done"]


def test_it_creates_a_described_skill_and_a_planned_one_online_when_steps_need_them(filling):
    """BottomUpFilling is described in the module's AAS (as the skill editor saves it); PlannedFilling is
    not: the agent plans it (modplan: Filling 2.0 mL with its weight). Each is created in the running
    program when a step that needs it is accepted, recorded as Built, and run over OPC UA."""
    from scenarios import with_written
    from modreg.offer import capabilities
    module, components, bench = filling
    module = capabilities(with_written(module, components), components)
    skills = [Skill("BottomUpFilling", 8.0, setup=10.0, values={"Volume": 1.0}),
              Skill("PlannedFilling", 8.0, setup=10.0, plan_for="Filling", values={"FillVolume": 2.0},
                    results=("FillWeight",))]

    async def main():
        async with Runtime():
            held = HeldModule(module, components, management_port=bench.port)
            line = await baby.start(resources={"filler": skills}, modules={"filler": held})
            agent = line.resources["filler"]
            before = {s.name: s.built for s in skills}
            batches = []
            for n, name in enumerate(("BottomUpFilling", "PlannedFilling")):
                batch = await baby.order(line, 1, wip=1, steps=[Step("fill", name, 8.0)], batch=f"batch-{n}")
                await asyncio.wait_for(batch.done.wait(), 300)
                batches.append(batch)
            while_held = await occupy_as(held, "hmi")
            await agent.stop()
            return before, batches, agent, held, while_held
    before, batches, agent, held, while_held = run(main())
    assert before == {"BottomUpFilling": False, "PlannedFilling": False}
    assert [[(d.outcome, d.reconfigured) for d in b.units[0].history] for b in batches] == [[("done", True)]] * 2, \
        [d.detail for b in batches for d in b.units[0].history]
    assert skills_of(held.aas)["BottomUpFilling"] == "Built" and skills_of(held.aas)["PlannedFilling"] == "Built"
    assert "planned PlannedFilling for Filling (modplan)" in agent.built_log
    assert not while_held                                   # held through both changes
