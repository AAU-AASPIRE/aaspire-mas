"""A refill as a job that is bid for (aaspire_mas.protocols.refill): asked for before the module is empty, given to the
cheapest who can come, one trip for several modules, a filled vial first. (A person's, on the AAS line: test_merged_line.)"""
import asyncio
import json
import subprocess
import sys

import pytest

from aaspire_mas import Runtime, SimClock, baby, run
from aaspire_mas.baby.simulate import problem
from aaspire_mas.governance import order
from aaspire_mas.protocols.modules import ABORT
from aaspire_mas.protocols.refill import REFILLING, Asks, Bid, Refiller, load
from aaspire_mas.protocols.stock import REFILL, Stock
from aaspire_mas.trace import MemoryTracer


def capping(cappers: int = 1, capacity: int = 6, low: int = 1, **asks):
    """A resource agent for each of ``cappers`` modules, with caps, asking for refills."""
    async def start():
        line = await baby.start(resources={f"capper-{n + 1}": [baby.Skill("Cap", 8.0)] for n in range(cappers)})
        for agent in line.resources.values():
            agent.stocks, agent.asks = {"Caps": Stock("Caps", capacity, low=low)}, Asks(**asks)
            await agent.start_asking()
        return list(line.resources.values())
    return start


async def uses(agent, n: int, every: float = 10.0) -> None:
    for _ in range(n):
        await agent.clock.sleep(every)
        await agent.stock_taken("Cap")


def decisions(tracer, what="refill of Caps"):
    return [e for e in tracer.entries if e["kind"] == "decision" and e["what"] == what]


def test_the_cheapest_counts_the_seconds_a_module_would_stand_empty():
    person, robot = Bid(None, "operator", 60.0, 20.0, 60.0, 80.0), Bid(None, "robot", 120.0, 20.0, 20.0, 140.0)
    assert (person.cost(200.0), robot.cost(200.0)) == (60.0, 20.0)            # both in time: the cheaper trip
    assert (person.cost(70.0), robot.cost(70.0)) == (70.0, 90.0)              # empty soon: the one who is there first


def test_a_module_asks_before_it_is_empty_and_never_stands_without():
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            capper, = await capping(capacity=12)()
            operator, robot = Refiller("operator", 40, 10, 60), Refiller("robot", 70, 10, 5)
            await operator.start()
            await robot.start()
            await uses(capper, 10)
            coming = capper.stock_state()["Caps"].get("coming")
            await uses(capper, 6)
            return capper, operator, robot, runtime.tracer, coming
    capper, operator, robot, tracer, coming = run(main(), SimClock())
    first = decisions(tracer)[0]
    assert first["chosen"] == "robot" and {o["agent"] for o in first["alternatives"]} == {"operator", "robot"}
    assert first["left"] > 1                                                  # called ahead, not at the low mark
    assert robot.trips and not operator.trips
    assert coming is None or coming["by"] == "robot"
    assert not any(capper.stood_empty.values()) and capper.refills[0]["by"] == "robot"
    assert not any(b.step == "refill" for b in capper.bookings.live(capper.clock.now()) if not capper.coming)


def test_without_looking_ahead_it_asks_at_the_low_mark():
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            capper, = await capping(ahead=False)()
            await Refiller("operator", 40, 10).start()
            await uses(capper, 6)
            return decisions(runtime.tracer)
    found = run(main(), SimClock())
    assert [d["left"] for d in found] == [1]


def test_one_trip_serves_the_other_modules_that_are_part_empty_the_emptiest_first():
    async def main():
        async with Runtime(tracer=MemoryTracer()):
            one_, two = await capping(cappers=2)()
            operator = Refiller("operator", 60, 10)
            await operator.start()
            two.stocks["Caps"].refill(3)                      # half empty, in no hurry
            await uses(one_, 5)
            await one_.clock.sleep(200)
            return one_, two, operator
    one_, two, operator = run(main(), SimClock())
    assert [t["modules"] for t in operator.trips] == [["capper-1", "capper-2"]]
    assert one_.stocks["Caps"].left == two.stocks["Caps"].left == 6


def test_a_helper_at_the_module_waits_for_the_step_and_a_filled_vial_and_goes_before_the_others():
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            capper, = await capping()()
            clock, transport = capper.clock, runtime.transport
            now = clock.now()
            capper.doing = ("vial-1", "capping")
            capper.bookings.book("vial-2", "vial-2", "capping", now + 12, 8, now, json.dumps([0, 1]))     # filled, open
            capper.bookings.book("vial-3", "vial-3", "capping", now + 22, 8, now, json.dumps([1, 1]))
            asked = asyncio.ensure_future(order(transport, "capper-1", REFILLING, "robot", "low", 60, stock="Caps", takes=10.0))
            await clock.sleep(5)
            waits = [capper.helper_first(f"vial-{n}") for n in (2, 3)]
            capper.doing = None
            await clock.sleep(2)
            still = asked.done()                               # vial-2 is about to come
            capper.bookings.drop("vial-2")
            answer = await asked
            held = capper.doing
            stopped = await order(transport, "capper-1", ABORT, "operator", "to see that it can")      # not kept waiting
            await order(transport, "capper-1", REFILL, "robot", "low", stock="Caps", helper="robot")
            return waits, still, answer, held, stopped, capper
    waits, still, answer, held, stopped, capper = run(main(), SimClock())
    assert waits == [False, True] and not still
    assert answer["accepted"] and held == ("refill Caps", "refill")
    assert stopped["accepted"] and capper.doing is None and len(capper.refills) == 1


def test_a_helper_that_never_ends_does_not_keep_the_module():
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            capper, = await capping()()
            await order(runtime.transport, "capper-1", REFILLING, "robot", "low", 60, stock="Caps", takes=10.0)
            held = capper.doing
            await capper.clock.sleep(700)
            return held, capper.doing
    assert run(main(), SimClock()) == (("refill Caps", "refill"), None)


def test_nobody_comes_and_it_asks_again_and_a_refill_unasked_sends_the_helper_home():
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            capper, = await capping()()
            await uses(capper, 5)
            await capper.clock.sleep(20)
            alone = [e for e in runtime.tracer.entries if e.get("event") == "nobody refills"]
            robot = Refiller("robot", 100, 10)
            await robot.start()
            await capper.clock.sleep(35)
            coming = dict(capper.coming)
            await order(runtime.transport, "capper-1", REFILL, "a person", "I was here anyway", stock="Caps")
            await capper.clock.sleep(150)
            return alone, coming, capper, robot
    alone, coming, capper, robot = run(main(), SimClock())
    assert alone and coming["Caps"]["by"] == "robot"
    assert not capper.coming and not capper.refills and capper.stocks["Caps"].left == 6
    assert len(robot.trips) == 1 and not robot.trips[0]["modules"] and robot.trip is None


def test_who_refills_is_read_from_a_file(tmp_path):
    path = tmp_path / "refillers.yaml"
    path.write_text("Operator: {reach: 90, price: 60}\n", encoding="utf-8")
    assert load(path) == {"Operator": {"reach": 90.0, "price": 60.0}}
    path.write_text("Operator: {person: false}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="person"):
        load(path)


LINE = {"modules": [{"id": "Filling", "kind": "filling", "dock": [360, 900, 0], "seconds": 10.8},
                    {"id": "Stoppering", "kind": "stoppering", "dock": [60, 360, 90], "seconds": 15.1},
                    {"id": "Capping", "kind": "capping", "dock": [120, 840, 0], "seconds": 9.4}],
        "recipe": ["filling", "stoppering", "capping"], "shuttles": 2, "vials": 6,
        "stock": {"capping": {"capacity": 4, "low": 1}, "stoppering": {"capacity": 4, "low": 1}},
        "refill": {"by": [{"id": "Mobile robot", "reach": 40, "service": 15, "price": 30}, {"id": "Operator", "reach": 60}]}}


def test_a_simulated_line_is_refilled_and_makes_every_vial():
    pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas")
    assert problem(LINE) == ""
    done = subprocess.run([sys.executable, "-m", "aaspire_mas.baby.simulate", "1", "log"], input=json.dumps(LINE),
                          capture_output=True, text=True, timeout=100)
    assert done.returncode == 0, done.stderr
    found = json.loads(done.stdout)
    assert found["ok"] and not found["why"] and found["agents"]["collisions"] == 0
    stays = found["refills"]["stays"]
    assert found["refills"]["trips"] >= 1 and {s["at"] for s in stays} == {"Stoppering", "Capping"}
    for s in stays:                                            # the module does nothing else meanwhile
        steps = next(m["steps"] for m in found["log"]["moduleSteps"] if m["id"] == s["at"])
        assert all(k["t1"] <= s["t0"] + 1e-3 or k["t0"] >= s["t1"] - 1e-3 for k in steps)


@pytest.mark.parametrize("change, why", [
    ({"stock": {"capping": {"capacity": 0}}}, "capacity"), ({"stock": {"nothing": {"capacity": 3}}}, "kind"),
    ({"refill": {"by": [{"id": "Capping"}]}}, "id of another"), ({"refill": {"by": [{"id": "A", "reach": 0}]}}, "there in")])
def test_a_line_with_an_odd_refill_is_refused(change, why):
    assert why in problem({**LINE, **change})
