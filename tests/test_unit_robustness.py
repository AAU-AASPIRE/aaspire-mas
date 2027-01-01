"""A unit and what goes wrong around it (28 Dec): a dock blocked is not a module that failed the step, a module that is
gone for a moment is waited for, one that goes between its proposal and the award is not waited for, a unit on hold sets
off nowhere, and a unit's agent restarted knows what it knew."""
import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                    exc_type=ImportError)

from aaspire_mas import Agent, Runtime, SimClock, baby, run                    # noqa: E402
from aaspire_mas.baby import order                                             # noqa: E402
from aaspire_mas.baby.planned_line import start_planned                        # noqa: E402
from aaspire_mas.baby.product import RecipeProduct, Settings, Step              # noqa: E402
from aaspire_mas.baby.resource import Skill                                    # noqa: E402
from aaspire_mas.protocols import bidding as b                                 # noqa: E402
from aaspire_mas.protocols.cnp import Awards, Calls                            # noqa: E402
from aaspire_mas.baby.transport_agent import DOCK_BLOCKED                      # noqa: E402
from aaspire_mas.trace import MemoryTracer                                     # noqa: E402


def in_time(main):
    async def inside():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            return await main(runtime)
    return run(inside(), SimClock())


def test_a_blocked_dock_is_waited_for_and_does_not_count_as_a_module_that_failed_the_step():
    """stopper-1's dock blocked, and stopper-2 fails the step once (``retries`` 1): the unit waits for the blocked dock."""
    async def main(runtime):
        planned = await start_planned("lab", 1)
        planned.line.resources["stopper-2"].skills["Stopper"].fails = 1
        events = planned.line.supervisor.events
        await events.publish(DOCK_BLOCKED, agent="stopper-1", blocked=True)
        batch = await order(planned.line, 1, wip=1, steps=planned.steps, settings=planned.settings)
        await runtime.clock.sleep(120)
        waiting = not batch.done.is_set()
        await events.publish(DOCK_BLOCKED, agent="stopper-1", blocked=False)
        await asyncio.wait_for(batch.done.wait(), 600)
        return waiting, [(d.resource, d.outcome) for d in batch.units[0].history if d.step == "stopper"], batch.units[0].complete
    assert in_time(main) == (True, [("stopper-2", "failed"), ("stopper-1", "done")], True)


@pytest.mark.parametrize("away, complete", [(6.0, True), (100.0, False)])
def test_the_only_module_s_agent_gone_for_a_moment_is_waited_for(away, complete):
    async def main(runtime):
        line = await baby.start(resources={"filler": [Skill("Fill", 5.0)], "capper": [Skill("Cap", 5.0)]})
        batch = await order(line, 1, steps=[Step("fill", "Fill", 5.0), Step("cap", "Cap", 5.0, ("fill",))])
        await runtime.clock.sleep(1.0)
        child = line.supervisor.children["capper"]
        await child.agent.stop()                                    # while the unit is at the filler
        await runtime.clock.sleep(4.0 + away)
        await line.supervisor._start(child, previous=child.agent)
        await asyncio.wait_for(batch.done.wait(), 600)
        return batch.units[0].complete
    assert in_time(main) is complete


def test_a_module_gone_between_its_proposal_and_the_award_is_not_waited_for():
    async def main(runtime):
        line = await baby.start(resources={"filler-1": [Skill("Fill", 5.0)], "filler-2": [Skill("Fill", 6.0)]})
        first = line.resources["filler-1"]

        class ThenGone(Calls):
            async def handle(self, call):
                await self.send(await self.agent.propose(call))
                asyncio.get_running_loop().create_task(self.agent.stop())
        next(x for x in first.behaviours if isinstance(x, Calls)).handle = ThenGone.handle.__get__(
            next(x for x in first.behaviours if isinstance(x, Calls)))
        began = runtime.clock.now()
        batch = await order(line, 1, steps=[Step("fill", "Fill", 5.0)])
        await asyncio.wait_for(batch.done.wait(), 3600)
        unit = batch.units[0]
        return [(d.resource, d.outcome) for d in unit.history], runtime.clock.now() - began < 30
    assert in_time(main) == ([("filler-2", "done")], True)


def test_a_unit_put_on_hold_while_it_asks_for_a_shuttle_does_not_set_off():
    async def main(runtime):
        awarded = []

        class Table(Agent):
            free = False

            async def setup(self):
                self.add_behaviour(Calls())
                self.add_behaviour(Awards())

            async def propose(self, call):
                if not self.free:
                    return call.answer(b.REFUSE, [{"modelType": "Property", "idShort": "Busy", "value": "true"}], b.PROVIDER)
                return call.answer(b.PROPOSAL, [{"idShort": "Offer", "value": [{"idShort": "Shuttle", "value": "1"}]}], b.PROVIDER)

            async def rejected(self, message):
                pass

            async def perform(self, accept):
                awarded.append(self.clock.now())
                return []
        table = Table("table")
        await table.start()
        unit = RecipeProduct("vial-1", [Step("fill", "Fill", 5.0)], Settings(transport="table"))
        unit.running = True
        await Agent.start(asker := Agent("asker"))                  # (its answers come to an agent that runs)
        unit.address = asker.address
        unit.conversations = asker.conversations
        slot = SimpleNamespace(task=SimpleNamespace(id="fill", landed=False), start=0.0, end=5.0, dock=None, agent="filler")
        going = asyncio.get_running_loop().create_task(unit.carry("filler", slot))
        await runtime.clock.sleep(3)
        await unit.control("pause", {})
        table.free = True
        return await asyncio.wait_for(going, 60), awarded
    assert in_time(main) == (False, [])


def test_a_unit_s_agent_restarted_knows_what_it_knew():
    before = RecipeProduct("vial-1", [Step("fill", "Fill", 5.0)], Settings(transport="table"))
    before.quarantined, before.shuttle, before.docked_at = "a person's order", 3, "filler"
    before.switched, before.shuttle_out, before.current = {"fill"}, True, "fill"
    first = RecipeProduct("vial-1", before.recipe, before.settings, before)
    assert (first.quarantined, first.shuttle, first.docked_at) == ("a person's order", 3, "filler")
    assert first.switched == {"fill"} and first.shuttle_out and first.in_question == "fill"
    # that one did not get as far as its work (its start failed): the step is still in question
    assert RecipeProduct("vial-1", before.recipe, before.settings, first).in_question == "fill"
