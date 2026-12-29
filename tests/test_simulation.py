"""A line of the web UI's simulation run on the agents' own code (aaspire_mas.baby.simulate), and the service that
serves it to the page (aaspire_mas.simulation)."""
import asyncio
import json
import subprocess
import sys

import pytest

from aaspire_mas.baby import simulate
from aaspire_mas.simulation import Runs, asked_for, serve

pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas")

LINE = {
    "modules": [
        {"id": "Stoppering", "kind": "stoppering", "dock": [60, 360, 90], "seconds": 15.1, "spread": 0.8},
        {"id": "Capping", "kind": "capping", "dock": [120, 840, 0], "seconds": 9.4, "spread": 0.45},
        {"id": "Filling", "kind": "filling", "dock": [360, 900, 0], "seconds": 10.8, "spread": 0.6},
        {"id": "Inspection", "kind": "inspection", "dock": [600, 360, -90], "seconds": 2.14, "spread": 0.23}],
    "recipe": ["filling", "stoppering", "capping", "inspection"], "shuttles": 2, "vials": 3, "load": 2, "unload": 2,
    "network": {"answers": [0.0135, 0.076], "orders": [0.0004, 0.0013], "think": [0.012, 0.03], "loss": 0}}


def run_of(line, seed=1):
    done = subprocess.run([sys.executable, "-m", "aaspire_mas.baby.simulate", str(seed), "log"], input=json.dumps(line),
                          capture_output=True, text=True, timeout=100)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def changed(kind, **values):
    return {**LINE, "modules": [{**m, **values} if m["kind"] == kind else m for m in LINE["modules"]]}


def test_what_cannot_be_run_is_said():
    assert simulate.problem(LINE) == ""
    assert "one to six modules" in simulate.problem({**LINE, "modules": []})
    assert "no module does mixing" in simulate.problem({**LINE, "recipe": ["filling", "mixing"]})
    assert "shuttles" in simulate.problem({**LINE, "shuttles": 40})
    twice = {**LINE, "recipe": ["filling", "stoppering", "filling", "stoppering"]}
    assert "a step twice (filling, stoppering)" in simulate.problem(twice) and simulate.problem(twice, repeats=True) == ""
    first, *others = LINE["modules"]
    assert "not on the table" in simulate.problem({**LINE, "modules": [{**first, "dock": [5000, 0, 0]}, *others]})
    assert "same id" in simulate.problem({**LINE, "modules": [{**first, "id": "capping"}, *others]})
    assert simulate.problem([1]) and simulate.problem({}) and simulate.problem({**LINE, "recipe": [["filling"]]})
    for seeds in ([], [1, 1], ["1"], [-1], list(range(100))):
        with pytest.raises(ValueError, match="seeds"):
            asked_for({"line": LINE, "seeds": seeds})


def test_a_run_tells_all_that_happened_and_a_seed_gives_it_again():
    run, again, other = run_of(LINE), run_of(LINE), run_of(LINE, 2)
    assert run["ok"] and run["why"] == "" and 60 < run["span"] < 180 and run["agents"]["collisions"] == 0
    assert {**run, "computing": 0} == {**again, "computing": 0} and other["span"] != run["span"]
    log = run["log"]
    assert [[s["at"] for s in u["steps"]] for u in log["units"]] == [["Filling", "Stoppering", "Capping", "Inspection"]] * 3
    assert run["messages"] >= len([m for m in log["messages"] if m["from"].startswith("Vial")]) > 50
    assert all(m["delay"] > 0 for m in log["messages"])
    for shuttle in log["shuttles"]:                        # each move begins where, and once, the one before ended
        at, when = shuttle["start"], 0
        for m in shuttle["moves"]:
            assert m["a"] == pytest.approx(at, abs=1) and m["t0"] >= when - 0.002 and m["t1"] > m["t0"]
            assert m["a"] == m["b"] or m["h"] == m["g"]       # it drives or it turns
            at, when = m["b"], m["t1"]
    # a vial's time is made up of its parts
    assert sum(run["parts"].values()) == pytest.approx(run["flow"], abs=0.01)


def test_a_vial_that_waits_on_a_dock_steps_aside_for_one_with_no_other_way():
    """The way out of Inspection at N1 leads past Stoppering 2's dock at N2: a vial done there waited for Capping, taken by
    one that waited for Inspection, taken by one that could not get out, and the line stood still (24 Dec 2026)."""
    docks = {"Stoppering": [660, 360, -90], "Capping": [120, 600, 90], "Filling": [60, 360, 90], "Inspection": [120, 840, 0]}
    modules = [{**m, "dock": docks[m["id"]]} for m in LINE["modules"]]
    modules.append({**modules[0], "id": "Stoppering 2", "dock": [360, 900, 0]})
    run = run_of({**LINE, "modules": modules, "shuttles": 5, "vials": 8})
    assert run["ok"], run["why"]
    assert run["agents"]["collisions"] == 0 and len(run["log"]["units"]) == 8


def test_vials_that_do_not_pass_go_to_the_reject_bin():
    run = run_of({**LINE, "reject": 1})
    assert run["ok"] and run["rate"] == 0 and all(u["rejected"] for u in run["log"]["units"])
    assert run["log"]["docks"]["Reject"] == [600, 840, 0]


def test_a_module_that_fails_is_recovered_and_the_vial_it_failed_is_given_up_with_no_other_module():
    run = run_of(changed("filling", faultEvery=2, repair=30))
    [filling] = [s for s in run["log"]["moduleSteps"] if s["id"] == "Filling"]
    faults = [s for s in filling["steps"] if s.get("fault")]
    assert faults and all(f["t1"] - f["t0"] == pytest.approx(30, abs=1) for f in faults)
    assert run["givenUp"] == len({f["unit"] for f in faults}) and "Filling failed during its filling" in run["why"]
    assert all(u["t1"] > u["loads"][1] and u["unloads"] == [u["t1"]] * 2 for u in run["log"]["units"] if u["givenUp"])


def test_a_line_with_a_module_two_others_shut_in_is_not_run_and_says_which():
    docks = {"stoppering": [120, 900, 0], "capping": [360, 840, 0], "filling": [60, 360, 90], "inspection": [120, 600, 90]}
    run = run_of({**LINE, "modules": [{**m, "dock": docks[m["kind"]]} for m in LINE["modules"]]})
    assert not run["ok"] and "Inspection: it would shut Stoppering in" in run["why"] and run["span"] == 0


def test_more_shuttles_than_the_table_has_room_for_are_said_to_be_too_many():
    docks = {"filling": [60, 600, 90], "stoppering": [360, 900, 0], "capping": [120, 360, 90], "inspection": [600, 600, -90]}
    modules = [{**m, "dock": docks[m["kind"]]} for m in LINE["modules"]]
    modules += [{**modules[2], "id": "Capping 2", "dock": [600, 360, -90]}, {**modules[3], "id": "Inspection 2", "dock": [120, 840, 0]}]
    run = run_of({**LINE, "modules": modules, "shuttles": 7, "reject": 0.2})
    assert not run["ok"] and run["why"].startswith("no room on the table for 7 shuttles")


def test_the_service_gives_each_run_as_it_ends_and_ends_those_nobody_waits_for():
    from aiohttp import ClientSession

    async def main():
        runs = Runs(workers=2)
        runner = await serve(runs, 0, "127.0.0.1")
        url = f"http://127.0.0.1:{runner.addresses[0][1]}/simulate"
        try:
            async with ClientSession() as session:
                async with session.get(url) as answer:
                    assert await answer.json() == {"service": "aaspire-mas", "workers": 2, "live": True, "stocks": True, "field": False,
                                                   "commands": False}
                async with session.post(f"{url}/runs", json={"line": LINE, "seeds": [1, 2, 3], "log": [2]}) as answer:
                    assert answer.status == 200 and answer.headers["Access-Control-Allow-Origin"] == "*"
                    ended = [json.loads(row) async for row in answer.content]
                assert sorted(run["seed"] for run in ended) == [1, 2, 3] and all(run["ok"] for run in ended), ended
                assert [run["seed"] for run in ended if "log" in run] == [2]

                async with session.post(f"{url}/runs", json={"line": {"modules": []}}) as answer:
                    assert answer.status == 400 and "modules" in (await answer.json())["error"]
                async with session.options(f"{url}/runs") as answer:
                    assert answer.status == 200 and "POST" in answer.headers["Access-Control-Allow-Methods"]

                answer = await session.post(f"{url}/runs", json={"line": {**LINE, "vials": 200}, "seeds": [1, 2, 3, 4]})
                assert runs.asked == 4
                answer.close()                                # hung up
                for _ in range(100):
                    if not runs.asked:
                        break
                    await asyncio.sleep(0.05)
                assert runs.asked == 0 and not runs.free.locked()
        finally:
            await runner.cleanup()
    asyncio.run(main())


def test_a_caller_may_ask_for_a_run_while_it_is_computed():
    from aiohttp import ClientSession

    class Told(Runs):
        async def all(self, line, seeds, log, follow=False):
            yield {"seeds": seeds, "log": log, "follow": follow}

    async def main():
        runner = await serve(Told(workers=1), 0, "127.0.0.1")
        try:
            async with ClientSession() as session:
                for asked, follow in (({}, False), ({"follow": True}, True), ({"follow": "yes"}, False)):
                    async with session.post(f"http://127.0.0.1:{runner.addresses[0][1]}/simulate/runs",
                                            json={"line": LINE, "seeds": [1, 2], "log": [1], **asked}) as answer:
                        assert json.loads(await answer.text()) == {"seeds": [1, 2], "log": [1], "follow": follow}
        finally:
            await runner.cleanup()
    asyncio.run(main())


def test_a_run_that_takes_too_long_is_ended():
    async def main():
        return await Runs(workers=1, wall=0.2).one(LINE, 1, False)
    run = asyncio.run(main())
    assert not run["ok"] and run["seed"] == 1 and "of computing" in run["why"]
