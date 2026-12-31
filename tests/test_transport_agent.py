"""The transport agent (aaspire_mas.baby.transport_agent): the units negotiate their modules, the planar
table (planar-controller's planned mode, in this process on its simulated driver) carries them, in
simulated time. Skipped where planar-controller is not beside this repository."""
import pytest

pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                    exc_type=ImportError)

from aaspire_mas import Runtime, SimClock, run  # noqa: E402
from aaspire_mas.baby import order  # noqa: E402
from aaspire_mas.baby.planned_line import Fault, batch_run, fault_of, measures, start_planned  # noqa: E402
from aaspire_mas.protocols.events import STEP_FAILED  # noqa: E402
from aaspire_mas.protocols.travel import TableTravel  # noqa: E402
from aaspire_mas.trace import MemoryTracer  # noqa: E402


def line_run(units=3, shuttles=3, rule="state", fail_stop=0, table="lab", ends=True):
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await start_planned(table, shuttles, rule=rule, ends=ends)
            if fail_stop:
                planned.line.resources["stopper-1"].skills["Stopper"].fails = fail_stop
            events = await planned.line.supervisor.events.subscribe(STEP_FAILED)
            t0 = runtime.clock.now()
            batch = await order(planned.line, units, wip=shuttles, steps=planned.steps, settings=planned.settings)
            await batch.done.wait()
            failed = []
            while (e := await events.get(0.1)) is not None:
                failed.append(e)
            return planned, batch, t0, runtime.tracer, failed
    return run(main(), SimClock())


def test_the_units_negotiate_their_modules_and_the_table_carries_them_without_a_collision():
    planned, batch, t0, tracer, _ = line_run()
    assert all(u.complete for u in batch.units)
    assert planned.port.driver.collisions == []
    for u in batch.units:
        # each step called for only once its shuttle had carried it to the dock booked: the leg called
        # for at the transport agent (binding) like a step, its result the shuttle docked
        carried = [e["to"] for e in tracer.where(agent=u.address, kind="transport") if e.get("event") == "carried"]
        accepted = [e for e in tracer.where(agent=u.address, kind="step") if e.get("event") == "accepted"]
        assert [t for t in carried if t != "wait"] == [e["resource"] for e in accepted]
        # loaded at the Infeed and unloaded at the Outfeed by the robot's agents, steps like the others
        assert carried[0] == "infeed" and carried[-1] == "outfeed"
        assert [d.step for d in u.history] == ["load", "fill", "stopper", "cap", "inspect", "unload"]
        # they cost their plans with the table's own travel times (quoted by the transport agent when asked)
        assert isinstance(u.planner.travel, TableTravel) and u.planner.travel.times
        # they found the transport agent as they find a module: asked every resource agent for Transporting
        carrier = [e for e in tracer.where(agent=u.address, kind="decision") if e.get("what") == "carrier"]
        assert carrier and carrier[0]["chosen"] == "transport" and u.carrier == "transport"
    found = measures(batch, t0, planned.transport.loaded_at)
    assert all(x["open"] > 0 and x["waiting filled open"] >= 0 for x in found["units"])
    # the two stoppering modules (the slowest step): both used
    assert {x["stopper"] for x in found["units"]} == {"stopper-1", "stopper-2"}
    # the transport agent learned its travel times from the legs between two docks, and quotes with them
    travel = [e for e in tracer.entries if e.get("kind") == "table" and e.get("event") == "travel"]
    assert any(e["counted"] for e in travel) and planned.port.factors
    assert all(1.0 <= f <= 1.6 for f in planned.port.factors.values())


def test_the_infeed_s_loadings_are_booked_a_changeover_apart_and_the_shuttles_go_home_after_unloading():
    """The Infeed's queue in the units' plans: each loading booked at the Infeed's agent, one at a time and the
    changeover apart (the loaded shuttle off the dock, the next on it); unloaded at the Outfeed, a unit's
    shuttle goes home by itself (no leg of the transport agent's own to the Outfeed)."""
    planned, batch, t0, tracer, _ = line_run(units=4, shuttles=2)
    assert all(u.complete for u in batch.units) and planned.port.driver.collisions == []
    infeed = planned.line.resources["infeed"]
    loads = sorted((r.start, r.end) for r in infeed.runs)
    assert len(loads) == 4 and all(b[0] - a[1] >= 0.0 for a, b in zip(loads, loads[1:]))
    booked = sorted((bk.start, bk.end) for bk in infeed.bookings.bookings.values() if bk.state == "done")
    assert len(booked) == 4 and all(b[0] - a[1] >= 3.0 - 1e-6 for a, b in zip(booked, booked[1:]))
    assert not planned.transport.loads and not planned.transport.unloading
    assert all(planned.port.idle(x) for x in planned.port.shuttles) or planned.transport.units == {}
    at_outfeed = [e[2] for e in planned.port.events if e[3] == "Outfeed"]
    assert at_outfeed == ["arrived", "left"] * 4          # let go there once unloaded, not abandoned
    # a unit let in when a shuttle was set free plans from when that shuttle can be home, not from now
    first = {}
    for e in tracer.entries:
        if e.get("kind") == "decision" and e.get("what") == "next step":
            first.setdefault(e["agent"], e["plan"][0])
    later = [u.address for u in batch.units][2:]
    assert all(first[u]["step"] == "load" and first[u]["arrival"] > 0.5 for u in later)


def test_without_agents_at_the_ends_the_transport_agent_loads_and_unloads_on_its_legs():
    planned, batch, t0, tracer, _ = line_run(units=2, shuttles=2, ends=False)
    assert all(u.complete for u in batch.units) and planned.transport.loads
    for u in batch.units:
        carried = [e["to"] for e in tracer.where(agent=u.address, kind="transport") if e.get("event") == "carried"]
        assert carried[-1] == "Outfeed" and [d.step for d in u.history] == ["fill", "stopper", "cap", "inspect"]


def test_a_module_aborting_in_the_middle_of_a_step_costs_that_unit_and_production_goes_on_until_it_is_recovered():
    """Demo D6: stopper-1's module aborts 30 s in, while a unit is being stoppered there; that unit goes to
    quarantine (its stopper may be half in: not done again on a guess), the others go on at stopper-2, and a person's
    recover order 20 s later puts stopper-1 back to work (four shuttles: the lost unit keeps its own, and the three
    left need both modules)."""
    assert fault_of("stopper-1@30:20") == Fault("stopper-1", 30.0, 20.0)
    assert fault_of("stopper-1@30") == Fault("stopper-1", 30.0, None)
    found = run(batch_run("lab", 8, 4, "state", "earliest-finish", fault=Fault("stopper-1", 30.0, 20.0)), SimClock())
    assert found["complete"] == 7
    report = found["fault"]
    assert report["at"] == 30.0 and 50.0 <= report["recovered"] < 53.0
    assert report["failed"] == [] and [q["step"] for q in report["quarantined"]] == ["stopper"]
    assert report["used again after"] is not None and report["used again after"] >= 20.0     # only once recovered


def test_a_module_aborted_and_never_recovered_leaves_the_batch_to_the_other_module():
    found = run(batch_run("lab", 6, 3, "state", "earliest-finish", fault=Fault("stopper-1", 30.0)), SimClock())
    assert found["complete"] == 5 and found["fault"]["used again after"] is None
    assert {u["stopper"] for u in found["units"] if u["end"] and u["end"] > 40.0} == {"stopper-2"}


@pytest.mark.parametrize("hold, away, complete", [(0, 400, True), (700, 60, True), (0, 900, False)])
def test_a_unit_waits_for_the_only_module_as_long_as_its_settings_say_and_a_hold_does_not_count(hold, away, complete):
    """The only capping module taken out for ``away`` s (600 s: ``step_seconds``), after the line was on hold for
    ``hold`` s. (28 Dec: the units gave up after some 200 s, and at once after a long hold.)"""
    import asyncio
    from aaspire_mas.gateway import Gateway
    from aaspire_mas.governance import PUT_BACK, TAKE_OUT, order as give_order

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await start_planned("lab", 2)
            batch = await order(planned.line, 2, wip=2, steps=planned.steps, settings=planned.settings)
            gateway = Gateway(runtime.transport)
            await runtime.clock.sleep(20)
            if hold:
                assert (await gateway.command("hold", "test", "a look at the line"))["accepted"]
                await runtime.clock.sleep(hold)
            assert (await give_order(runtime.transport, "capper", TAKE_OUT, by="test", why="cleaned"))["accepted"]
            if hold:
                assert (await gateway.command("unhold", "test", "go on"))["accepted"]
            await runtime.clock.sleep(away)
            assert (await give_order(runtime.transport, "capper", PUT_BACK, by="test", why="clean"))["accepted"]
            await asyncio.wait_for(batch.done.wait(), 900.0)
            return batch
    batch = run(main(), SimClock())
    assert [u.complete for u in batch.units] == [complete] * 2, [u.history[-1] for u in batch.units]


def test_a_step_failing_at_a_stoppering_module_sends_the_unit_to_the_other_on_the_same_shuttle():
    planned, batch, t0, tracer, failed = line_run(units=2, shuttles=2, fail_stop=1)
    assert failed and all(u.complete for u in batch.units)
    unit = next(u for u in batch.units if any(d.outcome == "failed" for d in u.history))
    assert [(d.resource, d.outcome) for d in unit.history if d.step == "stopper"] == [("stopper-1", "failed"),
                                                                                    ("stopper-2", "done")]
    assert planned.port.driver.collisions == []


def test_a_shuttle_carries_one_unit_after_another():
    planned, batch, t0, tracer, _ = line_run(units=4, shuttles=2)
    assert all(u.complete for u in batch.units)
    shuttles = [u.shuttle for u in batch.units]
    assert len(set(shuttles)) == 2 and sorted(shuttles.count(s) for s in set(shuttles)) == [2, 2]
    assert planned.port.driver.collisions == []


def test_a_shuttle_out_of_service_puts_its_unit_in_quarantine_and_the_rest_go_on_without_it():
    import asyncio

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await start_planned("lab", 3)
            port = planned.port
            batch = await order(planned.line, 5, wip=3, steps=planned.steps, settings=planned.settings)
            await runtime.clock.sleep(12.0)
            # one shuttle hits something, on a stoppering module's dock: there is another. (Elsewhere on the lab's
            # table a shuttle switched off can cut the only way, by the Infeed say: the line stops, rightly.)
            while True:
                victim = next((u for u in batch.units if u.shuttle is not None and not u.complete
                               and port.docked.get(u.shuttle, (0, (None, None)))[1][1] in ("Stoppering", "Stoppering2")),
                              None)
                if victim is not None:
                    break
                await runtime.clock.sleep(0.1)
            port.driver.accident(victim.shuttle)
            await asyncio.wait_for(batch.done.wait(), 900.0)    # (simulated: fails, not hangs)
            return planned, batch, victim
    planned, batch, victim = run(main(), SimClock())
    assert victim.quarantined and "out of service" in victim.quarantined and not victim.complete
    others = [u for u in batch.units if u is not victim]
    assert all(u.complete for u in others) and len(others) == 4
    assert all(u.shuttle != victim.shuttle for u in others if u.released_at > victim.released_at)
    assert victim.shuttle in planned.port.out and planned.port.driver.collisions == []


def test_a_shuttle_back_in_service_carries_again_and_the_dock_it_blocked_is_planned_with_again():
    import asyncio
    from aaspire_mas.baby.transport_agent import BACK_IN_SERVICE

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await start_planned("lab", 3)
            port, transport = planned.port, planned.transport
            batch = await order(planned.line, 9, wip=3, steps=planned.steps, settings=planned.settings)
            await runtime.clock.sleep(12.0)
            while True:
                victim = next((u for u in batch.units if u.shuttle is not None and not u.complete
                               and port.docked.get(u.shuttle, (0, (None, None)))[1][1] in ("Stoppering", "Stoppering2")),
                              None)
                if victim is not None:
                    break
                await runtime.clock.sleep(0.1)
            dock = port.docked[victim.shuttle][1][1]
            assert await transport.control(BACK_IN_SERVICE, {"shuttle": victim.shuttle}) == \
                f"shuttle {victim.shuttle} is not out of service"
            port.driver.accident(victim.shuttle)
            while victim.shuttle not in transport.out or not transport.blocked:
                await runtime.clock.sleep(0.1)
            blocked = set(transport.blocked)
            await runtime.clock.sleep(20.0)                      # a person clears it
            left_out = [u for u in batch.units if not u.complete and u.planner.blocked and u is not victim]
            read = port.driver.read                              # lifted off the table: not detected
            port.driver.read = lambda: {x: r for x, r in read().items() if x != victim.shuttle}
            lifted = await transport.control(BACK_IN_SERVICE, {"shuttle": victim.shuttle})
            port.driver.read = read                              # put back on
            transport.hands_off = 5.0
            refused = await transport.control(BACK_IN_SERVICE, {"shuttle": victim.shuttle})
            back_at = runtime.clock.now()
            await runtime.clock.sleep(1.0)
            resting = victim.shuttle in transport._resting() and not port.legs[victim.shuttle]
            left_out = [set(u.planner.blocked) for u in left_out]
            await asyncio.wait_for(batch.done.wait(), 1800.0)
            return planned, batch, victim, dock, blocked, left_out, refused, back_at, lifted, resting
    planned, batch, victim, dock, blocked, left_out, refused, back_at, lifted, resting = run(main(), SimClock())
    assert lifted == f"shuttle {victim.shuttle} is not detected on the table (put it back on first)"
    assert resting                                                        # hands off: no leg for 5 s
    assert refused is None and blocked == {dock}
    assert victim.shuttle not in planned.port.out and not planned.transport.out and not planned.transport.blocked
    assert left_out and not any(left_out)                                 # taken back when it was free
    others = [u for u in batch.units if u is not victim]
    assert all(u.complete for u in others)
    later = [u for u in others if u.released_at > back_at]
    assert any(u.shuttle == victim.shuttle for u in later)                # it carries again
    assert planned.port.driver.collisions == []


def test_a_unit_carried_to_a_waiting_place_plans_on_from_where_its_shuttle_waits():
    """The capper out of caps: a unit with nothing to do meanwhile has its shuttle carried off its dock
    to a waiting place, and costs its next plan from there (it was costed from the dock it had left)."""
    import asyncio
    from aaspire_mas.protocols.stock import REFILL, SET_STOCK

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await start_planned("lab", 3)
            capper = planned.line.resources["capper"]
            assert await capper.control(SET_STOCK, {"stock": "Caps", "capacity": 1, "low": 0}) is None
            batch = await order(planned.line, 3, wip=3, steps=planned.steps, settings=planned.settings)
            for _ in range(2):                                   # one cap at a time, for the two after the first
                await runtime.clock.sleep(60.0)
                assert await capper.control(REFILL, {"stock": "Caps"}) is None
            await asyncio.wait_for(batch.done.wait(), 1200.0)
            docks = {tuple(map(float, r.dock)) for r in planned.line.resources.values() if r.dock}
            return runtime.tracer, docks, batch
    tracer, docks, batch = run(main(), SimClock())
    waited = [e for e in tracer.where(kind="transport", event="carried") if e.get("to") == "wait"]
    assert waited and all(e["at"] is not None and tuple(e["at"]) not in docks for e in waited)
    assert all(u.complete for u in batch.units)          # (the rounds waiting for caps are no re-plans)


def test_the_transport_agent_restarted_after_a_crash_carries_on_with_what_it_carried():
    from aaspire_mas import OneShot

    class Crash(OneShot):
        async def run(self):
            raise RuntimeError("a crash (the test's)")

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await start_planned("lab", 3)
            batch = await order(planned.line, 4, wip=3, steps=planned.steps, settings=planned.settings)
            await runtime.clock.sleep(15.0)
            carrying = dict(planned.transport.units)
            planned.transport.add_behaviour(Crash())
            await runtime.clock.sleep(10.0)                     # restarted by its supervisor (after its back-off)
            again = planned.line.supervisor.children["transport"].agent
            running, kept = again.running, dict(again.units)
            await batch.done.wait()
            return planned, batch, carrying, again, running, kept
    planned, batch, carrying, again, running, kept = run(main(), SimClock())
    assert carrying and again is not planned.transport and running
    assert all(kept.get(u) == s for u, s in carrying.items() if u in kept) and kept     # the same shuttles
    assert all(u.complete for u in batch.units) and planned.port.driver.collisions == []


def test_the_route_layout_is_the_one_made_for_the_table_the_pmc_has():
    from planar.layout import Layout
    from aaspire_mas.baby.planned_line import routes_for
    assert routes_for(Layout(cols=4, rows=3)) == "sim-full"
    assert routes_for(Layout(cols=4, rows=3, holes=frozenset({(2, 1)}))) == "sim"
    assert routes_for(Layout(cols=3, rows=4)) == "lab"                       # the lab's table, every flyway
    with pytest.raises(ValueError, match="no route layout"):
        routes_for(Layout(cols=5, rows=5))


def test_the_windowed_planner_finds_the_paths_on_the_full_table():
    planned, batch, t0, tracer, _ = line_run(table="sim-full")
    assert all(u.complete for u in batch.units)
    assert planned.port.driver.collisions == []
    assert planned.port.coord.plans > 3                  # routed again as it went


def test_a_shuttle_with_no_place_free_in_its_dock_s_queue_is_held_up():
    """Three shuttles to Capping (a dock and one queue place): the third is not even sent (no place free to
    go to), and is held up after ``HELD_S``, so its unit can choose another module; the one in the queue
    waits its turn there."""
    from aaspire_mas.baby.planar_port import HELD_S, CoordinatedTablePort
    from aaspire_mas.baby.planned_line import layout, routes
    from planar.sim_driver import SimDriver
    graph = CoordinatedTablePort(layout("lab"), routes("lab"), SimDriver(layout("lab"), {1: (0.06, 0.18, 0.0)})).graph
    places = [graph.places[f"Q:Infeed:{k}"] for k in (1, 2, 3)]
    port = CoordinatedTablePort(layout("lab"), routes("lab"),
                                SimDriver(layout("lab"), {k + 1: (p.x, p.y, 0.0) for k, p in enumerate(places)}))
    port.start(0.0)
    for x in (1, 2, 3):
        port.submit(x, (x,), [(f"u{x}:cap", "Capping", 0.0, 100.0, True)], None, 0.0)
    t, held = 0.0, {}
    while t < 60.0:
        t += 0.05
        port.tick(t)
        held.update({x: t for x in (1, 2, 3) if x not in held and port.held_up(x)})
    assert port.at == {1: "D:Capping", 2: "Q:Capping:1", 3: "Q:Infeed:3"}
    assert list(held) == [3] and held[3] < HELD_S + 0.2 and port.held_up(3) == "Capping"


def test_of_the_shuttles_in_a_queue_only_the_front_one_is_sent_to_the_dock():
    """Two units booked at the Infeed for the same moment, the one with priority on the shuttle further back (seen in
    the simulation, 23 Dec): sent to the dock, it could not pass the other, and both stood there for ever."""
    from aaspire_mas.baby.planar_port import CoordinatedTablePort
    from aaspire_mas.baby.planned_line import layout, routes
    from planar.sim_driver import SimDriver
    graph = CoordinatedTablePort(layout("lab"), routes("lab"), SimDriver(layout("lab"), {1: (0.06, 0.18, 0.0)})).graph
    places = [graph.places[f"Q:Infeed:{k}"] for k in (1, 2)]
    port = CoordinatedTablePort(layout("lab"), routes("lab"),
                                SimDriver(layout("lab"), {k + 1: (p.x, p.y, 0.0) for k, p in enumerate(places)}))
    port.start(0.0)
    for x, priority in ((1, 9), (2, 1)):
        port.submit(x, (priority,), [(f"u{x}:load", "Infeed", 5.0, 2.0, True)], "Infeed", 0.0)
    t = 0.0
    while t < 20.0 and port.at[1] != "D:Infeed":
        t += 0.05
        port.tick(t)
    assert port.at[1] == "D:Infeed" and t < 10.0 and 2 not in port.docked


def test_the_travel_from_where_a_shuttle_is_counts_the_way_the_table_goes():
    """Held up by Stoppering2 (corner-clear-turned, where Filling2 was until 11 Dec): Stoppering2 is the
    nearer, though from the Infeed (the unit's last dock, what it would count) Filling is."""
    import math
    from aaspire_mas.baby.planar_port import CoordinatedTablePort
    from aaspire_mas.baby.planned_line import layout, routes
    from planar.sim_driver import SimDriver
    t = "sim-full-corner-clear-turned"
    port = CoordinatedTablePort(layout(t), routes(t), SimDriver(layout(t), {1: (0.18, 0.54, math.pi / 2)}))
    here = port.travel_from(1)
    infeed = {leg["toDock"]: leg["seconds"] for leg in port.travel() if leg["fromDock"] == "Infeed"}
    assert here["Stoppering2"] < here["Filling"] and infeed["Filling"] < infeed["Stoppering2"]
    assert set(here) == set(port.graph.docks)


def test_calls_at_the_same_time_on_the_wall_clock_get_different_shuttles():
    """On the wall clock the table answers on its thread, so calls for proposals overlap: two units
    asking at once must not be promised the same free shuttle (seen live: three units, one shuttle)."""
    import asyncio
    import time
    from aaspire_mas.baby.transport_agent import TransportAgent
    from aaspire_mas.message import I40Message
    from aaspire_mas.protocols import bidding as b
    from aaspire_mas.baby.resource import required

    class SlowTable:
        shuttles = [1, 2, 3]

        def idle(self, s):
            time.sleep(0.05)                       # the table's answer takes a while (on its thread)
            return True

        def queue_rank(self, s):
            return s

    async def main():
        async with Runtime():
            agent = TransportAgent("transport", SlowTable(), {}, threaded=True)
            calls = [I40Message(b.CALL, f"vial-{k}", "transport", f"c{k}",
                                [required("Transporting"), {"modelType": "Property", "idShort": "To",
                                                            "valueType": "xs:string", "value": "wait"}],
                                b.REQUESTER, b.PROVIDER, reply_by=(agent.clock.now() + 60) * 1000)
                     for k in range(3)]
            for k, c in enumerate(calls):
                c.context["unit"] = f"unit-{k}"
            return await asyncio.gather(*(agent.propose(c) for c in calls)), agent
    answers, agent = asyncio.run(main())
    shuttles = [int(e["value"]) for a in answers for c in a.elements for e in c.get("value", []) if e.get("idShort") == "Shuttle"]
    assert sorted(shuttles) == [1, 2, 3]


def test_a_shuttle_proposed_to_a_unit_that_never_decides_is_free_again_once_its_decision_is_due():
    from aaspire_mas.baby.transport_agent import DECISION_SECONDS, TransportAgent
    from aaspire_mas.message import I40Message
    from aaspire_mas.protocols import bidding as b
    from aaspire_mas.baby.resource import required

    class Table:
        shuttles = [1]

        def idle(self, s):
            return True

        def queue_rank(self, s):
            return s

    def call(k, agent):
        found = I40Message(b.CALL, f"vial-{k}", "transport", f"c{k}",
                           [required("Transporting"), {"modelType": "Property", "idShort": "To",
                                                       "valueType": "xs:string", "value": "wait"}],
                           b.REQUESTER, b.PROVIDER, reply_by=(agent.clock.now() + 600) * 1000)
        found.context["unit"] = f"unit-{k}"
        return found

    async def main():
        async with Runtime() as runtime:
            agent = TransportAgent("transport", Table(), {})
            first = await agent.propose(call(1, agent))               # vial-1 crashes before deciding
            waiting = await agent.propose(call(2, agent))
            await runtime.clock.sleep(DECISION_SECONDS + 1)
            later = await agent.propose(call(3, agent))
            return first, waiting, later
    first, waiting, later = run(main(), SimClock())
    assert (first.type, waiting.type, later.type) == (b.PROPOSAL, b.REFUSE, b.PROPOSAL)


def test_the_shuttle_nearest_the_infeed_goes_first_even_while_it_is_still_moving_up_the_queue():
    """Seen live (the Infeed's queue straight along the edge): shuttle 6 moving up to the 3rd place was not
    free, so a unit got shuttle 2 from the 4th, which then had to pass it. The nearest it is, moving up or
    there. (Refusing while it moved up, live 3 Dec: the shuttles waiting in the queue still had their goal,
    the dock, so none was free and a unit booked soonest waited 6 s for one.)"""
    import asyncio
    from aaspire_mas.baby.transport_agent import TransportAgent

    class Table:
        shuttles = [2, 5, 6]
        moving = {6}

        def idle(self, s):
            return s not in self.moving

        def settling(self, s):
            return s in self.moving

        def queue_rank(self, s):
            return {6: 3, 2: 4, 5: 5}[s]

    async def main():
        async with Runtime():
            table = Table()
            agent = TransportAgent("transport", table, {})
            first = await agent._free_shuttle("unit-1")
            table.moving = set()
            return first, await agent._free_shuttle("unit-1")
    assert asyncio.run(main()) == (6, 6)


def test_the_unit_booked_soonest_gets_the_shuttle_nearest_the_infeed_swapped_while_they_wait_there():
    """Seen live (3 Dec, two fillers then): the units on the three shuttles at the front of the Infeed's queue
    all booked Filling, the first one for Filling2 on the 4th, and the queue going in its order, Filling2 stood
    empty until it came.
    While they wait there empty, the shuttles are swapped so that the soonest booked is nearest the dock."""
    import asyncio
    from aaspire_mas.baby.transport_agent import TransportAgent

    class Table:
        shuttles = [1, 2, 3]
        place = {1: 1, 2: 2, 3: 3}                 # their places in the Infeed's queue
        swaps = []

        def swappable(self, s):
            return self.place[s]

        def swap(self, a, b):
            self.swaps.append((a, b))

    async def main():
        async with Runtime():
            table = Table()
            agent = TransportAgent("transport", table, {})
            agent.units = {"u-late": 1, "u-soon": 2, "u-mid": 3}
            agent.first_start = {"u-late": 30.0, "u-soon": 5.0, "u-mid": 12.0}
            await agent._in_order()
            return agent.units, table.swaps
    units, swaps = asyncio.run(main())
    assert units == {"u-soon": 1, "u-mid": 2, "u-late": 3} and len(swaps) == 2


def test_before_a_live_run_the_shuttles_are_turned_to_the_first_dock_and_brought_to_the_infeed():
    """With the PMC's auto routing: those not turned as Filling wants (90) brought each to a flyway centre
    of its own, turned there, then all to the Infeed's dock and queue; already turned: only the last."""
    import math
    from types import SimpleNamespace
    from aaspire_mas.baby.planned_line import arrange, routes, start_heading
    spec = routes("sim-full-centred-straight")
    assert start_heading(spec) == 90.0

    class Pmc:
        def __init__(self, rz):
            self.at = {x: SimpleNamespace(x=0.06 + 0.12 * x, y=0.06, rz=math.radians(rz), state="idle", detail="")
                       for x in range(1, 4)}
            self.calls = []

        def read(self):
            return self.at

        def auto_drive(self, xids, targets, speed, accel):
            self.calls.append(("auto", tuple(xids), tuple((round(x * 1000), round(y * 1000)) for x, y in targets)))

        def rotate(self, xid, rz):
            self.calls.append(("rotate", xid, round(math.degrees(rz))))
            self.at[xid].rz = rz

    pmc = Pmc(-90)
    arrange(pmc, spec, [1, 2, 3], settle_s=1.0)
    first, *turns, last = pmc.calls
    centres = first[2]
    assert first[0] == "auto" and len(set(centres)) == 3
    assert all(x % 240 == 120 and y % 240 == 120 for x, y in centres)          # flyway centres
    assert sorted(turns) == [("rotate", x, 90) for x in (1, 2, 3)]
    assert last == ("auto", (1, 2, 3), ((60, 180), (60, 60), (180, 60)))        # the Infeed's dock and queue
    pmc = Pmc(90)
    arrange(pmc, spec, [1, 2, 3], settle_s=1.0)
    assert pmc.calls == [("auto", (1, 2, 3), ((60, 180), (60, 60), (180, 60)))]


def test_nothing_moves_until_every_shuttle_is_on_the_table_and_the_operator_s_hands_are_off():
    """The user, 18 Dec: at the start, wait until the shuttles wanted are on the table (levitated, at rest), then
    a few seconds more for the operator's hands; one lifted off during them starts the wait again."""
    from types import SimpleNamespace
    from aaspire_mas.baby.planned_line import wait_for_shuttles
    now = [0.0]
    on = {1: "idle", 2: "off"}                          # the operator puts 2 and 3 on, one after the other

    def at(t):
        if t >= 2.0:
            on[2] = "idle"
        if t >= 3.0:
            on[3] = "idle"
        if 4.0 <= t < 4.5:                              # 3 lifted again for a moment
            on[3] = "fault"
        elif t >= 4.5:
            on[3] = "idle"

    class Pmc:
        def read(self):
            at(now[0])
            return {i: SimpleNamespace(state=s) for i, s in on.items()}

    said = []

    def sleep(s):
        now[0] += s

    ids = wait_for_shuttles(Pmc(), 3, hands_off=5.0, every=0.5, say=said.append, clock=lambda: now[0], sleep=sleep)
    assert ids == [1, 2, 3]
    assert now[0] == 9.5                                # 5 s after the last time all three were there (4.5)
    assert said[0] == "waiting for the shuttles: 1 of 3 on the table (not ready: 2 off)"
    assert sum("hands off" in s for s in said) == 2     # once at 3 s, again at 4.5 s


def test_with_no_count_every_shuttle_on_the_table_is_taken_and_one_too_many_is_refused():
    """The user, 21 Dec: how many shuttles there are is the table's to say. With no count, every shuttle at rest
    on it, the same ones through the hands-off time (one put on meanwhile starts the wait again); with a count,
    one more on the table than it is refused, since a shuttle left standing blocks the PMC's routing."""
    from types import SimpleNamespace
    from aaspire_mas.baby.planned_line import wait_for_shuttles
    now = [0.0]
    on = {1: "idle", 2: "idle"}

    class Pmc:
        def read(self):
            if now[0] >= 2.0:
                on[3] = "idle"                              # a third put on during the hands-off time
            return {i: SimpleNamespace(state=s) for i, s in on.items()}

    def sleep(s):
        now[0] += s

    said = []
    assert wait_for_shuttles(Pmc(), None, hands_off=5.0, every=0.5, say=said.append, clock=lambda: now[0],
                             sleep=sleep) == [1, 2, 3]
    assert now[0] == 7.0 and said == ["2 shuttles on the table: hands off, the first move in 5 s",
                                      "3 shuttles on the table: hands off, the first move in 5 s"]
    with pytest.raises(SystemExit, match="3 shuttles on the table, the run takes 2"):
        wait_for_shuttles(Pmc(), 2, hands_off=5.0, say=said.append, clock=lambda: now[0], sleep=sleep)


def test_a_leg_its_unit_cancels_is_stopped_where_its_shuttle_is():
    """The user, 3 Dec: a unit whose shuttle waits for the module it booked (Filling2 then, taken) while another
    that can do the step is free chooses again. It cancels its leg: the transport agent stops
    the leg (the shuttle stays where it is) and the leg fails, saying why, so the unit plans again."""
    import asyncio
    from aaspire_mas.baby.transport_agent import TransportAgent
    from aaspire_mas.message import I40Message
    from aaspire_mas.protocols.bidding import ACCEPT, CANCEL

    class Table:
        shuttles = [3]
        rerouted = []

        def reroute(self, shuttle, legs, end, now):
            self.rerouted.append((shuttle, list(legs)))
            return []

    async def main():
        async with Runtime():
            table = Table()
            agent = TransportAgent("transport", table, {})
            ended = asyncio.get_running_loop().create_future()
            agent.legs["unit-1"], agent.units["unit-1"] = ("Stoppering2", ended), 3
            agent.performing["unit-1"] = (I40Message(ACCEPT, "vial-1", "transport", "c"), "Stoppering2")
            await agent.cancelled(I40Message(CANCEL, "vial-1", "transport", "another"))
            assert not ended.done()                                    # not its conversation
            await agent.cancelled(I40Message(CANCEL, "vial-1", "transport", "c"))
            with pytest.raises(Exception, match="cancelled the leg"):
                await ended
            return table.rerouted
    assert asyncio.run(main()) == [(3, [])]


def test_a_shuttle_s_go_counts_only_while_it_is_docked():
    """A unit that chose again (its leg given back) is not docked when it asks for its next leg; the go that
    comes with that leg must not stay, or the shuttle would leave its next dock at once, the step not done."""
    from types import SimpleNamespace
    from aaspire_mas.baby.planar_port import CoordinatedTablePort

    port = SimpleNamespace(docked={}, gone=set(), events=[], t0=0.0)
    CoordinatedTablePort.go(port, 3, 1.0)
    assert port.gone == set()
    port.docked[3] = (0.0, ("k", "Filling", 0.0, 8.0, True))
    CoordinatedTablePort.go(port, 3, 2.0)
    assert port.gone == {3}



def test_a_shuttle_held_up_for_the_outfeed_is_not_said_there_is_no_other():
    import asyncio
    from types import SimpleNamespace as NS
    from aaspire_mas.baby.transport_agent import TransportAgent

    said = []

    async def publish(kind, **data):
        said.append(data["dock"])

    async def table(f, *a):
        return f(*a)

    docks = {1: "Outfeed", 2: "Stoppering2"}
    agent = NS(port=NS(held_up=docks.get), legs={"u1": None, "u2": None}, units={"u1": 1, "u2": 2},
               held=set(), was_held=set(), _table=table, trace=lambda *a, **k: None, events=NS(publish=publish), agents={})
    asyncio.run(TransportAgent._held_up(agent))
    assert said == ["Stoppering2"]


def test_a_held_up_shuttle_moving_on_is_said_once():
    """Live, 3 Dec: a unit held up by the Infeed chose again 3 s after its shuttle moved on, as it reached
    Filling2 (a filler then), from where it had been held. Moving on is said (held=False), once."""
    import asyncio
    from types import SimpleNamespace as NS
    from aaspire_mas.baby.transport_agent import TransportAgent

    said = []

    async def publish(kind, **data):
        said.append((data["unit"], data["held"]))

    async def table(f, *a):
        return f(*a)

    docks = {1: "Stoppering2"}
    agent = NS(port=NS(held_up=docks.get, travel_from=lambda x: {}), legs={"u1": None}, units={"u1": 1},
               held=set(), was_held=set(), _table=table, trace=lambda *a, **k: None, events=NS(publish=publish), agents={})
    asyncio.run(TransportAgent._held_up(agent))
    asyncio.run(TransportAgent._held_up(agent))
    docks.clear()                                            # it moves on
    asyncio.run(TransportAgent._held_up(agent))
    asyncio.run(TransportAgent._held_up(agent))
    assert said == [("u1", True), ("u1", False)]
    docks[1] = "Stoppering2"                                 # held up again, its leg then ended
    asyncio.run(TransportAgent._held_up(agent))
    agent.legs.clear()
    asyncio.run(TransportAgent._held_up(agent))
    assert agent.held == set() and said[-1] == ("u1", True)


def test_each_agent_speaks_as_its_aas_the_vials_as_their_products_with_the_unit():
    """VDI/VDE 2193-1: the frame's sender and receiver are AAS IDs. A module's agent its module's, the
    transport agent the planar table's, a vial its product's with the unit after '#' (no AAS per vial)."""
    from aaspire_mas.baby.planned_line import PRODUCT_AAS, TABLE_AAS, aas_id
    planned, batch, _, tracer, _ = line_run(units=2)
    said = {}
    for e in tracer.entries:
        if e["kind"] == "sent" and "message" in e:
            said.setdefault(e["agent"], set()).add(e["message"]["frame"]["sender"]["identification"]["id"])
    assert said["transport"] == {TABLE_AAS}
    assert said["filler"] == {aas_id("FillingModule")} and said["stopper-2"] == {aas_id("Stoppering2Module")}
    assert said["infeed"] == {aas_id("LoadingModule")} and said["outfeed"] == {aas_id("UnloadingModule")}
    for unit in batch.units:
        assert said[unit.address] == {f"{PRODUCT_AAS}#{unit.unit.removeprefix('urn:uuid:')}"}


def test_the_table_is_streamed_for_the_live_view_as_the_planar_controller_streams_it():
    """Driving the PMC itself, the agents' process publishes the table on MQTT in the planar controller's form
    (the web UI's live view reads either): the layout retained once, then the shuttles and the table's state."""
    import asyncio
    import json
    import time
    from aaspire_mas.line.table import stream_table

    class Client:
        def __init__(self):
            self.sent = []

        def publish(self, topic, payload, qos=0, retain=False):
            self.sent.append((topic, json.loads(payload), retain))

    said = []

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await start_planned("lab", 3)
            client = Client()
            task = asyncio.get_running_loop().create_task(
                stream_table(planned.transport, "mqtt://x", "aaspire/lab/table", client=client, remarks=lambda: said,
                             made=lambda unit: {"product": "Vial2mL", "agent": f"agent-of-{unit}"}))
            await runtime.clock.sleep(1.0)
            planned.transport.out.add(2)
            planned.transport.units["vial-1"] = 3
            await runtime.clock.sleep(1.0)
            said.append("Capping has no queue")
            await runtime.clock.sleep(1.0)
            before = len(client.sent)
            await planned.transport._table(planned.transport.port.driver.read)
            shuttle = next(iter(planned.transport.port.driver.xbots.values()))
            shuttle.x += 0.01                                          # as if moved between two readings of the table
            time.sleep(0.005)
            await planned.transport._table(planned.transport.port.driver.read)
            shuttle.x -= 0.01
            time.sleep(0.11)
            await planned.transport._table(planned.transport.port.driver.read)
            task.cancel()
            moved = client.sent[before:]
            assert [(topic, len(told["of"])) for topic, told, _ in moved] == [("aaspire/lab/table/motion", 1)]
            return client.sent[:before]
    sent = run(main(), SimClock())
    (topic, layout, retained), *states = [s for s in sent if "remarks" not in s[1]]
    assert "remarks" not in layout and [s[1]["remarks"] for s in sent if "remarks" in s[1]] == [["Capping has no queue"]]
    assert topic == "aaspire/lab/table/layout" and retained
    assert {k: layout[k] for k in ("columns", "rows", "flyway", "holes")} == {"columns": 3, "rows": 4, "flyway": 240.0, "holes": []}
    assert layout["docks"]["Filling"] == [60, 420, 90] and set(layout["queues"]) >= {"Infeed"}   # what the agents add
    first, last = states[0][1], states[-1][1]
    assert first["table"] == {"name": "PlanarTable", "state": "Execute"}
    assert [(s["id"], s["state"]) for s in first["shuttles"]] == [(1, "Idle"), (2, "Idle"), (3, "Idle")]
    assert all(isinstance(s["x"], float) for s in first["shuttles"])
    assert [s["state"] for s in last["shuttles"]] == ["Idle", "Aborted", "Execute"]
    assert [s.get("unit") for s in last["shuttles"]] == [None, None, "vial-1"]        # which vial it carries
    assert [(s.get("product"), s.get("agent")) for s in last["shuttles"]] == [(None, None), (None, None), ("Vial2mL", "agent-of-vial-1")]


def serviced(monkeypatch, at=(690, 420)):
    """The lab's docks with the layout made for them and a place for service (None: the line has no point for one)."""
    from aaspire_mas.baby import planned_line
    from planar.autolayout import lay_out
    docks = {"Infeed": (120, 120, None), "Outfeed": (600, 120, None), "Stoppering": (60, 360, 90), "Filling": (360, 900, 0),
                "Stoppering2": (660, 600, -90), "Capping": (120, 900, 0)}
    spec = lay_out(planned_line.layout("lab"), docks, 3, service=at).spec
    monkeypatch.setattr(planned_line, "routes", lambda table: spec)
    return spec


def test_a_shuttle_is_sent_to_service_once_its_vial_is_off_taken_off_and_put_back(monkeypatch):
    """Ordered while it carries a vial: the vial is finished first, the shuttle is given no other and stands out of
    service at the place for it; lifted off, the next one can go there; put back, it carries again."""
    import asyncio
    from aaspire_mas.baby.transport_agent import BACK_IN_SERVICE, TO_SERVICE
    spec = serviced(monkeypatch)

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await start_planned("lab", 3)
            port, transport, clock = planned.port, planned.transport, runtime.clock
            batch = await order(planned.line, 12, wip=3, steps=planned.steps, settings=planned.settings)
            while not transport.units:
                await clock.sleep(0.1)
            unit, shuttle = next(iter(transport.units.items()))
            say = [await transport.control(TO_SERVICE, {"shuttle": s}) for s in (shuttle, shuttle, 9, "x")]
            while shuttle not in transport.served:
                assert transport.units.get(unit) == shuttle or shuttle not in transport.units.values()
                await clock.sleep(0.1)
            r = port.driver.read()[shuttle]
            there, done = (round(r.x * 1000), round(r.y * 1000)), next(u for u in batch.units if u.unit == unit).complete
            other = next(s for s in port.shuttles if s != shuttle)
            second = await transport.control(TO_SERVICE, {"shuttle": other})
            await clock.sleep(60.0)
            waits = other in transport.serving | set(transport.units.values()) and other not in transport.served
            read = port.driver.read                              # a person takes the first one off
            port.driver.read = lambda: {x: q for x, q in read().items() if x != shuttle}
            called_back = await transport.control(BACK_IN_SERVICE, {"shuttle": other})       # the other one after all not
            await clock.sleep(1.0)
            port.driver.read = read
            back, back_at = await transport.control(BACK_IN_SERVICE, {"shuttle": shuttle}), clock.now()
            await asyncio.wait_for(batch.done.wait(), 1800.0)
            return say, there, done, second, waits, called_back, back, back_at, shuttle, batch, planned
    say, there, done, second, waits, called_back, back, back_at, shuttle, batch, planned = run(main(), SimClock())
    assert say == [None, f"shuttle {shuttle} is on its way to the service place already", "no shuttle 9 on the table",
                   "which shuttle? 'x'"]
    assert list(there) == spec["service"] and done
    assert (second, waits, called_back, back) == (None, True, None, None)
    assert all(u.complete for u in batch.units) and planned.port.driver.collisions == []
    assert any(u.shuttle == shuttle for u in batch.units if u.released_at > back_at)          # it carries again
    assert not planned.transport.out and not planned.transport.serving and not planned.transport.served


def test_shuttles_go_to_service_one_after_the_other_as_each_is_taken_off(monkeypatch):
    from aaspire_mas.baby.transport_agent import TO_SERVICE
    serviced(monkeypatch)

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await start_planned("lab", 3)
            port, transport, off = planned.port, planned.transport, set()
            read = port.driver.read
            port.driver.read = lambda: {x: q for x, q in read().items() if x not in off}
            for s in port.shuttles:
                assert await transport.control(TO_SERVICE, {"shuttle": s}) is None
            order_ = []
            for _ in port.shuttles:
                for _ in range(600):
                    await runtime.clock.sleep(0.1)
                    if len(transport.served) > len(order_):
                        break
                order_.append(next(iter(transport.served - off)))
                await runtime.clock.sleep(5.0)
                assert len(transport.served) == len(order_)      # one stands there: the next one waits
                off.add(order_[-1])
            return order_, port.shuttles, transport.out
    order_, shuttles, out = run(main(), SimClock())
    assert sorted(order_) == shuttles and out == set(shuttles)


def test_a_line_without_a_place_for_service_says_so_and_a_restarted_agent_knows_who_is_out(monkeypatch):
    from aaspire_mas.baby.transport_agent import TO_SERVICE, TransportAgent
    serviced(monkeypatch, None)

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await start_planned("lab", 3)
            transport = planned.transport
            transport.out.add(2)
            again = TransportAgent("transport", planned.port, transport.docks, previous=transport, runtime=runtime)
            return await transport.control(TO_SERVICE, {"shuttle": 1}), again.out
    refused, out = run(main(), SimClock())
    assert "no place for service" in refused and out == {2}


@pytest.mark.parametrize("infeed_free", [True, False])
def test_a_shuttle_back_in_service_does_not_move_until_the_hands_are_off_then_clears_the_place(monkeypatch, infeed_free):
    """It drove home at once, a person's hands still at it, when the Infeed was free (24 Dec)."""
    import math
    from aaspire_mas.baby.transport_agent import BACK_IN_SERVICE, TO_SERVICE
    serviced(monkeypatch)

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await start_planned("lab", 3)
            port, transport, clock, off = planned.port, planned.transport, runtime.clock, set()
            transport.hands_off, read = 10.0, port.driver.read
            port.driver.read = lambda: {x: r for x, r in read().items() if x not in off}
            for s in (1, 3, 2) if infeed_free else (2,):
                off |= transport.served                              # the one before taken off
                assert await transport.control(TO_SERVICE, {"shuttle": s}) is None
                while s not in transport.served:
                    await clock.sleep(0.1)
            stood = read()[2]
            assert await transport.control(BACK_IN_SERVICE, {"shuttle": 2}) is None
            moved = []
            for _ in range(20):
                await clock.sleep(1.0)
                moved.append(math.dist((stood.x, stood.y), (read()[2].x, read()[2].y)))
            return moved
    moved = run(main(), SimClock())
    assert max(moved[:9]) < 0.001 and moved[-1] > 0.1


# A unit that did not finish is still on its shuttle -------------------------------------------------------------

def test_after_an_abort_no_shuttle_carries_another_unit_until_a_person_has_cleared_it():
    """28 Dec: the shuttles of the units in quarantine stood 2 s at the Outfeed, no robot asked, and were given the
    next units with the vials still on them."""
    import asyncio
    from aaspire_mas.gateway import Gateway

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await start_planned("lab", 3)
            port, transport, clock = planned.port, planned.transport, runtime.clock
            transport.hands_off = 5.0
            batch = await order(planned.line, 5, wip=3, steps=planned.steps, settings=planned.settings)
            gateway = Gateway(runtime.transport)
            await clock.sleep(30)
            for command in ("abort", "reset", "start"):
                assert (await gateway.command(command, "test", "a person in the cell"))["accepted"]
            began = clock.now()
            await clock.sleep(60)
            waiting = {u.shuttle: u for u in batch.units if u.quarantined}
            told = next(m for m in await gateway.machines() if m["kind"] == "transport")
            stand = {s: port.at[s] in port.buffers for s in waiting}
            loaded = [u.address for u in batch.units for d in u.history if d.step == "load" and d.start > began]
            first = min(waiting)
            answer = await gateway.shuttle(first, "test", "the vial is off")
            r = port.driver.read()[first]
            await clock.sleep(4.0)                                # hands off: it stands still
            still = (r.x, r.y) == (port.driver.read()[first].x, port.driver.read()[first].y)
            await asyncio.wait_for(batch.done.wait(), 900.0)
            again = await gateway.shuttle(first, "test", "twice")
            return planned, batch, waiting, told, stand, loaded, first, answer, still, again
    planned, batch, waiting, told, stand, loaded, first, answer, still, again = run(main(), SimClock())
    assert len(waiting) == 3 and told["to_clear"] == told["out"] == sorted(waiting)
    assert all(stand.values()) and loaded == []                       # off the docks' way; no unit given to one
    assert not any(e[2] == "arrived" and e[3] == "Outfeed" and e[1] != first for e in planned.port.events)
    assert answer["accepted"] and still and not again["accepted"]
    later = [u for u in batch.units if not u.quarantined]
    assert len(later) == 2 and all(u.complete and u.shuttle == first for u in later)      # the one cleared, only
    assert set(planned.transport.to_clear) == set(waiting) - {first} and planned.port.driver.collisions == []


def test_a_unit_given_up_keeps_its_shuttle_and_the_others_go_round_it():
    import asyncio
    from aaspire_mas.governance import QUARANTINE, order as give_order

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await start_planned("lab", 3)
            batch = await order(planned.line, 6, wip=3, steps=planned.steps, settings=planned.settings)
            await runtime.clock.sleep(20)
            victim = batch.units[0]
            assert (await give_order(runtime.transport, victim.address, QUARANTINE, by="quality", why="a suspect seal"))["accepted"]
            await asyncio.wait_for(batch.done.wait(), 1800.0)
            return planned, batch, victim
    planned, batch, victim = run(main(), SimClock())
    assert not victim.complete and planned.transport.to_clear == {victim.shuttle: victim.unit}
    others = [u for u in batch.units if u is not victim]
    assert len(others) == 5 and all(u.complete and u.shuttle != victim.shuttle for u in others)
    assert planned.port.driver.collisions == []


def test_a_shuttle_to_be_cleared_can_be_sent_to_service_and_is_cleared_there(monkeypatch):
    from aaspire_mas.baby.transport_agent import BACK_IN_SERVICE, TO_SERVICE
    from aaspire_mas.governance import QUARANTINE, order as give_order
    spec = serviced(monkeypatch)

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await start_planned("lab", 3)
            port, transport, clock = planned.port, planned.transport, runtime.clock
            batch = await order(planned.line, 1, wip=1, steps=planned.steps, settings=planned.settings)
            await clock.sleep(20)
            await give_order(runtime.transport, batch.units[0].address, QUARANTINE, by="quality", why="a suspect seal")
            await batch.done.wait()
            shuttle = batch.units[0].shuttle
            await clock.sleep(1.0)
            before = dict(transport.to_clear)
            assert await transport.control(TO_SERVICE, {"shuttle": shuttle}) is None
            for _ in range(600):
                if shuttle in transport.served:
                    break
                await clock.sleep(0.1)
            r = port.driver.read()[shuttle]
            kept = dict(transport.to_clear)
            assert await transport.control(BACK_IN_SERVICE, {"shuttle": shuttle}) is None
            batch = await order(planned.line, 3, wip=3, steps=planned.steps, settings=planned.settings, name="next", batch="batch-2")
            await batch.done.wait()
            return shuttle, before, kept, [round(r.x * 1000), round(r.y * 1000)], transport, batch
    shuttle, before, kept, there, transport, batch = run(main(), SimClock())
    assert list(before) == list(kept) == [shuttle] and there == spec["service"]
    assert not transport.to_clear and not transport.out and not transport.served
    assert all(u.complete for u in batch.units) and shuttle in {u.shuttle for u in batch.units}      # it carries again


def test_a_shuttle_whose_unit_was_never_loaded_is_free_at_once():
    from aaspire_mas.governance import QUARANTINE, order as give_order

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            planned = await start_planned("lab", 3)
            batch = await order(planned.line, 3, wip=3, steps=planned.steps, settings=planned.settings)
            transport = planned.transport
            while len(transport.units) < 3:
                await runtime.clock.sleep(0.1)
            empty = next(u for u in batch.units if u.unit not in transport.docked_once)
            await give_order(runtime.transport, empty.address, QUARANTINE, by="quality", why="not needed")
            await batch.done.wait()
            return empty, transport
    empty, transport = run(main(), SimClock())
    assert not empty.complete and not any(d.outcome == "done" for d in empty.history)
    assert not transport.to_clear
