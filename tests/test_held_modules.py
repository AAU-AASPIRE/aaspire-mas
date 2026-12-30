"""An agent holds its module while it runs the line, and a step cut off in it is not done again (29 Dec): the link lost
in the middle of a skill, the module let go for the other orchestrator. The module server is test_module_resource's."""
import asyncio

import pytest

pytest.importorskip("asyncua")
pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                    exc_type=ImportError)

from aaspire_mas import Runtime, baby, run                                     # noqa: E402
from aaspire_mas.baby import Skill, Step                                       # noqa: E402
from aaspire_mas.gateway import IDLE, Gateway                                  # noqa: E402
from aaspire_mas.governance import order                                       # noqa: E402
from aaspire_mas.line.aas import Offer                                         # noqa: E402
from aaspire_mas.line.execute import CutOff, Failed                             # noqa: E402
from aaspire_mas.line.held import HeldExecutor                                 # noqa: E402
from aaspire_mas.protocols.modules import EXECUTE, RELEASE_MODULE              # noqa: E402
from test_module_resource import ABORTED, Controller, a_module, until          # noqa: E402

DOSE = [Step("fill", "Dose", 0.1)]


def filler(controller, act, **more):
    async def main():
        async with Runtime() as runtime:
            modules = {"filler": a_module(controller)}
            found = await baby.start(resources={"filler": [Skill("Dose", 0.1)], **more}, modules=modules)
            try:
                return await act(found, modules["filler"], runtime)
            finally:
                await found.resources["filler"].stop()
    return run(main())


# The planned line's agent (ModuleResource) ------------------------------------------------------------------

@pytest.mark.parametrize("how", ["the link is lost", "the module aborts"])
def test_a_skill_whose_end_is_not_seen_is_not_done_again_at_the_other_module(how):
    controller = Controller(seconds=0.6)

    async def act(found, module, runtime):
        batch = await baby.order(found, 1, wip=1, steps=DOSE)
        await until(lambda: controller.runs)
        await asyncio.sleep(0.1)
        if how == "the link is lost":
            controller.up = False                                # and the skill goes on in the module
        else:
            controller._module(ABORTED)
            controller._ended = lambda *_: None
            controller.skills["Dose"] = 5
            controller._set("Skills/Dose/State", 5)
        await until(lambda: batch.units[0].history, 10.0)
        agent = found.resources["filler"]
        lost = agent.unconfirmed is not None
        controller.up = True
        await until(lambda: agent.unconfirmed is None, 10.0)
        await asyncio.wait_for(batch.done.wait(), 20)
        return [(d.resource, d.outcome) for d in batch.units[0].history], found.resources["other"].runs, lost
    history, other, lost = filler(controller, act, other=[Skill("Dose", 9.0)])
    assert history == [("filler", "quarantine")] and other == []
    assert lost or how == "the module aborts"                    # (seen at rest at once: it answers)


def test_let_go_for_the_other_orchestrator_and_occupied_again_with_the_next_step():
    controller = Controller()

    async def act(found, module, runtime):
        assert controller.owner == "filler"
        assert (await order(runtime.transport, "filler", RELEASE_MODULE, "test", "the tree's turn"))["accepted"]
        free = controller.owner
        batch = await baby.order(found, 1, wip=1, steps=DOSE)
        await asyncio.wait_for(batch.done.wait(), 20)
        return free, batch.units[0].complete, controller.owner
    assert filler(controller, act) == (None, True, "filler")


def test_a_module_at_work_is_not_let_go():
    controller = Controller(seconds=0.5)

    async def act(found, module, runtime):
        batch = await baby.order(found, 1, wip=1, steps=DOSE)
        await until(lambda: controller.runs)
        answer = await order(runtime.transport, "filler", RELEASE_MODULE, "test", "the tree's turn")
        await asyncio.wait_for(batch.done.wait(), 20)
        return answer["accepted"], batch.units[0].complete, controller.owner
    assert filler(controller, act) == (False, True, "filler")


def test_the_gateway_has_the_modules_let_go_when_the_line_is_the_behaviour_tree_s():
    class Tree:
        why, aborted = "", None

        async def read(self):
            return IDLE

        async def read_orders(self):
            pass
        read_machines = read_orders

        def takes(self, command):
            return True

        def view(self):
            return {}
    controller = Controller()

    async def act(found, module, runtime):
        gateway = Gateway(runtime.transport, state=IDLE, tree=Tree())
        answer = await gateway.switch("bt", "test", "the tree's turn")
        return answer["accepted"], [(o["agent"], o["action"], o["accepted"]) for o in answer["orders"]], controller.owner
    assert filler(controller, act) == (True, [("filler", RELEASE_MODULE, True)], None)


# The AAS line's executor (HeldExecutor) -----------------------------------------------------------------------

def offer(skill="Dose", **arguments) -> Offer:
    return Offer("FillingModuleAAS", "Filling", skill, True, arguments)


def held(controller, act):
    async def main():
        async with Runtime():
            executor = HeldExecutor({"submodels": []}, held=a_module(controller))
            await executor.bring_up("fillingmodule", 5.0)
            try:
                return await act(executor)
            finally:
                await executor.close()
    return run(main())


def test_the_executor_holds_its_module_between_two_steps_and_lets_go_when_told():
    controller = Controller()
    controller.skills["Dose"] = 0

    async def act(executor):
        seen = [controller.owner]
        results = (await executor.run(offer(Volume=2.0), "a unit's conversation")).results
        seen.append(controller.owner)
        await executor.let_go()
        seen.append(controller.owner)
        await executor.run(offer(Volume=1.0), "another's")
        return seen + [controller.owner], results["Weight"], controller.state
    assert held(controller, act) == (["fillingmodule", "fillingmodule", None, "fillingmodule"], 2.0, EXECUTE)
    assert controller.owner is None and controller.runs == [("Dose", (2.0,)), ("Dose", (1.0,))]


def test_the_executor_tells_a_step_cut_off_from_one_that_failed_and_one_never_begun():
    controller = Controller(seconds=0.4)

    async def act(executor):
        with pytest.raises(Failed) as lacks:
            await executor.run(offer("Weighing"), "u")
        controller.fail_next = True
        with pytest.raises(Failed) as failed:
            await executor.run(offer(Volume=2.0), "u")
        running = asyncio.ensure_future(executor.run(offer(Volume=2.0), "u"))
        await until(lambda: len(controller.runs) == 2)
        await asyncio.sleep(0.1)
        controller.up = False
        with pytest.raises(CutOff):
            await running
        return [isinstance(e.value, CutOff) for e in (lacks, failed)]
    assert held(controller, act) == [False, False]


# The product off its shuttle while the skill still runs (aaspire_mas.protocols.handover) --------------------------

TAKEN_PATH = "Equipment/Robot/Taken"


@pytest.mark.parametrize("read, told", [([3.0, 4.0, 5.0], 1), ([3.0, 0.0, 3.0], 0), ([0.0, 4.0], 0), ([3.0], 0)],
                         ids=["one more", "no answer for a moment", "no answer as it began", "nothing taken"])
def test_the_executor_says_when_its_module_has_the_product_off_the_shuttle(read, told):
    """``read``: the robot's count as the skill began, then during it."""
    controller, now = Controller(seconds=0.4), {"count": read[0]}
    values = controller.values
    controller.values = lambda: values() | {TAKEN_PATH: now["count"]}
    interface = held_module_interface()

    async def main():
        async with Runtime():
            module = a_module(controller)
            module.resource.interface = interface
            executor = HeldExecutor({"submodels": []}, held=module)
            heard = []
            executor.lifted = lambda: heard.append(controller.skills["Dose"])
            await executor.bring_up("unloadingmodule", 5.0)
            try:
                running = asyncio.ensure_future(executor.run(offer(Volume=2.0), "u"))
                await until(lambda: controller.runs)
                for count in read[1:]:
                    await asyncio.sleep(0.05)
                    controller._set(TAKEN_PATH, count)
                await running
                controller._set(TAKEN_PATH, 9.0)                          # nobody listens once the skill has ended
                return heard
            finally:
                await executor.close()
    assert run(main()) == [1] * told                                   # 1: the skill still ran


def held_module_interface():
    from modlink.interface import Interface
    from test_module_resource import ROOT, resource, skill_link
    plain = resource(skill_link("Dose")).interface
    return Interface.of(ROOT, [*plain.variables, TAKEN_PATH], list(plain.methods))
