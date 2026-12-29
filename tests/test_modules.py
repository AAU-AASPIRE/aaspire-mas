"""A resource agent's module (aaspire_mas.protocols.modules), on the baby line in simulated time: brought
to Execute in the agent's start-up; a module that does not get there broadcast as ModuleFault and its
agent not ready (its supervisor tries again); while the agent runs, every change published, a fault
broadcast, its agent unavailable and the units elsewhere; a person's recover order (journaled) brings it
back."""
import asyncio
import json
from datetime import datetime, timezone

from aaspire_mas import Runtime, SimClock, run
from aaspire_mas import baby
from aaspire_mas.baby import Skill, SkillResource, Step
from aaspire_mas.governance import order
from aaspire_mas.protocols.events import STEP_FAILED
from aaspire_mas.protocols.modules import (ABORTED, EXECUTE, MODULE_FAULT, MODULE_STATE, STOPPED, UNREACHABLE,
                                           SimulatedModule)
from aaspire_mas.supervisor import Child, Supervisor
from aaspire_mas.trace import MemoryTracer


async def drain(stream, seconds=0.5) -> list:
    found = []
    while (event := await stream.get(seconds)) is not None:
        found.append(event)
    return found


def test_the_start_up_brings_the_module_to_execute_and_says_so():
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            watcher = baby.RecipeProduct("watcher", [Step("x", "X", 1.0)])           # only to subscribe
            events = await watcher.events.subscribe(MODULE_STATE, MODULE_FAULT)
            module = SimulatedModule(state=ABORTED)
            agent = SkillResource("filler", [Skill("Fill", 4.0)], module=module)
            await agent.start()
            seen = await drain(events)
            interface = json.loads((await runtime.transport.latest("agent/filler/interface"))[0].payload)
            await events.close()
            return agent, module, seen, interface, runtime.tracer
    agent, module, seen, interface, tracer = run(main(), SimClock())
    assert module.state == EXECUTE and agent.module_state == EXECUTE and agent.module_ok
    assert [(e.kind, e.data["state"], e.data.get("when")) for e in seen] == [(MODULE_STATE, "Execute", "starting")]
    assert interface["state"] == "ready" and interface["module"] == "Execute"
    started = [e.get("event") for e in tracer.where(agent="filler") if e["kind"] in ("lifecycle", "module")]
    assert started.index("in Execute") < started.index("started")           # in Execute before it is ready


def test_a_module_that_does_not_reach_execute_is_broadcast_and_its_agent_tried_again():
    async def main():
        async with Runtime(tracer=MemoryTracer()):
            supervisor = Supervisor()
            await supervisor.start()
            events = await supervisor.events.subscribe(MODULE_FAULT)
            failing = SimulatedModule(start_fails=1)
            away = SimulatedModule(reachable=False)
            first = await supervisor.supervise(Child("filler", lambda p: SkillResource("filler", [Skill("Fill", 4.0)], module=failing)))
            other = await supervisor.supervise(Child("capper", lambda p: SkillResource("capper", [Skill("Cap", 3.0)], module=away)))
            faults = await drain(events)
            await asyncio.sleep(5)                                 # the supervisor's retry: the filler starts now
            away.back()
            await asyncio.sleep(30)                                # and the capper, once its module answers
            children = {n: (c.agent.running, c.agent.module_state) for n, c in supervisor.children.items()}
            await events.close()
            return first, other, faults, children
    first, other, faults, children = run(main(), SimClock())
    assert first is None and other is None                         # neither ready at first
    assert {(e.source, e.data["state"]) for e in faults} == {("filler", "Aborted"), ("capper", "Unreachable")}
    assert "Start ended in Aborted" in next(e for e in faults if e.source == "filler").data["why"]
    assert children == {"filler": (True, EXECUTE), "capper": (True, EXECUTE)}


def test_a_fault_while_running_is_broadcast_the_units_go_elsewhere_and_a_person_recovers_it():
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            modules = {"filler-1": [Skill("Fill", 4.0)], "filler-2": [Skill("Fill", 6.0)]}
            line = await baby.start(resources=modules)
            events = await line.supervisor.events.subscribe(MODULE_FAULT, MODULE_STATE, STEP_FAILED)
            line.resources["filler-1"].module.fault(ABORTED, "the needle jammed")
            batch = await baby.order(line, 3, wip=3, steps=[Step("fill", "Fill", 4.0)])
            await batch.done.wait()
            refused = await order(runtime.transport, "filler-1", "recover", "operator", "")
            recovered = await order(runtime.transport, "filler-1", "recover", "operator", "needle cleared")
            seen = await drain(events)
            more = await baby.order(line, 1, wip=1, steps=[Step("fill", "Fill", 4.0)], batch="batch-2")
            await more.done.wait()
            await events.close()
            return line, batch, more, seen, refused, recovered, runtime.tracer
    line, batch, more, seen, refused, recovered, tracer = run(main(), SimClock())
    fills = [d.resource for u in batch.units for d in u.history if d.outcome == "done"]
    assert fills == ["filler-2"] * 3 and all(u.complete for u in batch.units)     # nobody at the faulted one
    fault = next(e for e in seen if e.kind == MODULE_FAULT)
    assert fault.source == "filler-1" and fault.data["state"] == "Aborted" and fault.data["why"] == "the needle jammed"
    assert not refused["accepted"] and recovered["accepted"]
    states = [e.data["state"] for e in seen if e.kind == MODULE_STATE and e.source == "filler-1"]
    after = states[states.index("Aborted"):]                       # (the start-up's Execute before it)
    assert after[0] == "Aborted" and after[-1] == "Execute" and "Clearing" in after
    assert [d.resource for d in more.units[0].history] == ["filler-1"]          # usable again
    assert [e["by"] for e in tracer.where(agent="filler-1", kind="control", accepted=True)] == ["operator"]


def test_a_module_that_leaves_execute_during_a_step_sends_the_unit_to_quarantine_not_to_be_filled_again():
    async def main():
        async with Runtime(tracer=MemoryTracer()):
            modules = {"filler-1": [Skill("Fill", 4.0)], "filler-2": [Skill("Fill", 6.0)]}
            line = await baby.start(resources=modules)
            batch = await baby.order(line, 1, wip=1, steps=[Step("fill", "Fill", 4.0)])
            await asyncio.sleep(2)                                 # filling at filler-1
            line.resources["filler-1"].module.fault(STOPPED, "the emergency stop")
            await batch.done.wait()
            return batch.units[0], line
    unit, line = run(main(), SimClock())
    assert [(d.resource, d.outcome) for d in unit.history] == [("filler-1", "quarantine")]
    assert "left Execute" in unit.history[0].detail and unit.quarantined and not line.resources["filler-2"].runs
    assert line.resources["filler-1"].module_state == STOPPED and not line.resources["filler-1"].module_ok


def test_an_unreachable_module_is_a_fault_and_comes_back_by_a_recover_order():
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            line = await baby.start(resources={"filler": [Skill("Fill", 4.0)]})
            events = await line.supervisor.events.subscribe(MODULE_FAULT)
            module = line.resources["filler"].module
            module.fault(UNREACHABLE, "its OPC UA server is gone")
            fault = await events.get(1.0)
            while_away = await order(runtime.transport, "filler", "recover", "operator", "try it")
            module.back()
            back = await order(runtime.transport, "filler", "recover", "operator", "it is back")
            await events.close()
            return fault, while_away, back, line.resources["filler"]
    fault, while_away, back, agent = run(main(), SimClock())
    assert fault.data["state"] == "Unreachable"
    assert not while_away["accepted"] and "not reachable" in while_away["why"]
    assert back["accepted"] and agent.module_state == EXECUTE


def test_through_the_dmp_the_line_stops_the_module_and_sets_its_mode_occupied_for_the_calls():
    """DmpExecutor's stop and set_mode, the AAS server and InfluxDB stood in for: occupied, Stop (Clear from
    Aborted) until Stopped, SetMode with the mode, released; a refused SetMode is the agent's error."""
    import pytest
    from aaspire_mas.line.execute import DmpExecutor
    from aaspire_mas.protocols.modules import ModuleError

    class Stand(DmpExecutor):
        def __init__(self, state, accept_mode=True):
            self.now, self.accept_mode, self.calls = state, accept_mode, []
            self.timeout, self.poll = 10.0, 0.0

        def invoke(self, path, **inputs):
            self.calls.append((path.split(".")[0], inputs.get("Mode")))
            if path.startswith(("Stop.", "Clear.")):
                self.now = STOPPED
            accepted = self.accept_mode or not path.startswith("SetMode.")
            return {"Accepted": "true" if accepted else "false", "ErrorID": "0" if accepted else "4"}

        def state(self):
            return self.now

        def wait(self, measurement, field_, wanted, since):
            assert wanted(self.now)
            return self.now

    async def main():
        running, aborted, refusing = Stand(EXECUTE), Stand(ABORTED), Stand(STOPPED, accept_mode=False)
        assert await running.set_mode("s", 3, 10) == STOPPED
        assert await aborted.stop("s", 10) == STOPPED
        with pytest.raises(ModuleError, match="SetMode refused"):
            await refusing.set_mode("s", 2, 10)
        return running.calls, aborted.calls, refusing.calls
    running, aborted, refusing = run(main())
    assert running == [("Occupy", None), ("Stop", None), ("SetMode", 3), ("Release", None)]
    assert aborted == [("Occupy", None), ("Clear", None), ("Release", None)]
    assert refusing == [("Occupy", None), ("SetMode", 2), ("Release", None)]


def test_through_the_dmp_a_skill_s_start_is_given_as_long_as_its_run():
    """A Start answers when the run has ended: the AAS server must not give up on it before the executor does."""
    from aaspire_mas.line.execute import DmpExecutor

    class Stand(DmpExecutor):
        def _post(self, url, body, headers=None):
            self.sent = url, body
            return b'{"outputArguments": [{"value": {"idShort": "Accepted", "value": "true"}}]}'

    session = {"value": {"modelType": "Property", "idShort": "Session", "valueType": "xs:string"}}
    start = {"idShort": "Start", "value": [{"idShort": "Start", "inputVariables": [session]}]}
    module = {"assetAdministrationShells": [{"idShort": "FillingModule"}],
              "submodels": [{"idShort": "Skills", "id": "urn:skills",
                             "submodelElements": [{"idShort": "Filling", "value": [start]}]}]}
    stand = Stand(module, "http://aas", influx="http://influx", token="t", timeout=240)
    assert stand.invoke("Filling.Start.Start", Session="unit-1") == {"Accepted": "true"}
    url, body = stand.sent
    assert url.endswith("/submodel-elements/Filling.Start.Start/invoke")
    assert body["clientTimeoutDuration"] == "PT240S"
    assert body["inputArguments"][0]["value"]["value"] == "unit-1"


def test_through_the_dmp_the_module_state_is_read_by_name_or_by_number():
    """The module's state and mode are written by name (modreg, as the other modules' are), rows from before by
    number: the executor reads both as the module's number."""
    from aaspire_mas.line.execute import DmpExecutor

    class Stand(DmpExecutor):
        def __init__(self):
            self.asset, self.bucket, self.org, self.influx, self.token = "FillingModule", "b", "o", "http://influx", "t"

        def _post(self, url, body, headers=None):
            self.query = body["query"]
            return ("\r\n,result,table,_time,_field,_value\r\n"
                    ",_result,0,2026-12-17T10:00:00Z,PackMLState,2\r\n"
                    ",_result,0,2026-12-17T10:00:01Z,PackMLState,IDLE\r\n"
                    ",_result,0,2026-12-17T10:00:02Z,PackMLMode,MANUAL\r\n"
                    ",_result,0,2026-12-17T10:00:03Z,PackMLState,EXECUTE\r\n").encode()

    stand = Stand()
    assert [r["value"] for r in stand.rows("state_module", datetime.now(timezone.utc))] == [2.0, 4, 3, 6]
    assert stand.state() == EXECUTE
    # Both of the module's series: by name (module_state, since 17 Dec), by number (state_module, before).
    assert 'r["_measurement"] == "module_state" or r["_measurement"] == "state_module"' in stand.query
