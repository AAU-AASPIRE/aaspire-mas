"""A line of the web UI's simulation run while somebody watches (aaspire_mas.baby.live): its rows, its pace, and a module
unplugged, plugged in elsewhere and reset, or a new one, while it runs."""
import asyncio
import json
import queue
import subprocess
import sys

import pytest

pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas")

from test_simulation import LINE, run_of                                       # noqa: E402

from aaspire_mas.baby.live import Live                                          # noqa: E402
from aaspire_mas.clock import SimClock, run                                     # noqa: E402

SECOND = {**LINE["modules"][0], "id": "Stoppering 2", "dock": [660, 600, -90]}


def live_run(line, orders=(), speed=100, starts=20.0, homes=9.0):
    """The rows of a live run, each order given once the run is at its second, or once ``when(row)``."""
    process = subprocess.Popen([sys.executable, "-m", "aaspire_mas.baby.simulate", "1", "live"], text=True,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    say = lambda what: (process.stdin.write(json.dumps(what) + "\n"), process.stdin.flush())      # noqa: E731
    say({**line, "live": {"speed": speed, "starts": starts, "homes": homes}})
    rows, todo = [], list(orders)
    now = lambda when, row: when(row) if callable(when) else row.get("t", -1) >= when      # noqa: E731
    for text in process.stdout:
        rows.append(json.loads(text))
        while todo and now(todo[0][0], rows[-1]):
            say(todo.pop(0)[1])
    process.stdin.close()
    assert process.wait(20) == 0, process.stderr.read()
    return rows


def grown(rows) -> dict:
    """The log as the rows made it, as the page does."""
    log = {"units": {}, "moduleSteps": {}, "moves": {}, "messages": [], "modules": []}
    for row in rows[1:-1]:
        log["units"] |= {u["n"]: u for u in row.get("units", [])}
        log["moduleSteps"] |= {s["id"]: s["steps"] for s in row.get("moduleSteps", [])}
        for shuttle, i, move in row.get("moves", []):
            moves = log["moves"].setdefault(shuttle, [])
            assert i <= len(moves)
            moves[i:] = [move]
        log["messages"] += row.get("messages", [])
        log["modules"] += row.get("modules", [])
    return log


def assert_adds_up(rows):
    log, found = rows[-1]["result"]["log"], grown(rows)
    assert [found["units"][u["n"]] for u in log["units"]] == log["units"]
    assert [found["moduleSteps"][s["id"]] for s in log["moduleSteps"]] == [s["steps"] for s in log["moduleSteps"]]
    assert [found["moves"].get(s["id"], []) for s in log["shuttles"]] == [s["moves"] for s in log["shuttles"]]
    key = lambda m: json.dumps(m, sort_keys=True)                                 # noqa: E731
    assert sorted(map(key, found["messages"])) == sorted(map(key, log["messages"]))
    assert found["modules"] == log["modules"]


def states(rows, module):
    return [m["state"] for m in rows[-1]["result"]["log"]["modules"] if m["id"] == module]


def test_undisturbed_it_is_the_run_nobody_watches_and_its_rows_add_up_to_it():
    rows, unwatched = live_run(LINE), run_of(LINE)
    assert_adds_up(rows)
    watched = rows[-1]["result"]
    assert {m["state"] for m in watched["log"].pop("modules")} == {"on"}
    assert {**watched, "computing": 0} == {**unwatched, "computing": 0}
    assert rows[0]["began"]["vials"] == LINE["vials"] and len(rows) > 4
    assert any(s.get("open") for row in rows[1:-1] for u in row.get("units", []) for s in u["steps"])     # told before it ends


def test_a_module_unplugged_during_its_step_and_plugged_in_elsewhere_gets_its_dock_there():
    line = {**LINE, "modules": [*LINE["modules"], SECOND], "vials": 8, "shuttles": 3}
    waits = lambda row: any(m["state"] == "reset" for m in row.get("modules", []))      # noqa: E731
    works = lambda row: any(s["id"] == "Stoppering 2" and s["steps"] and s["steps"][-1].get("open")      # noqa: E731
                            for s in row.get("moduleSteps", []))
    rows = live_run(line, [(works, {"do": "unplug", "id": "Stoppering 2"}), (34, {"do": "reset", "id": "Stoppering 2"}),
                           (35, {"do": "plug", "id": "Stoppering 2", "dock": [60, 360, 90]}),
                           (36, {"do": "plug", "id": "Stoppering 2", "dock": [60, 600, 90]}),
                           (waits, {"do": "reset", "id": "Stoppering 2"})], speed=60)
    result = rows[-1]["result"]
    assert_adds_up(rows)
    assert result["ok"] and result["givenUp"] == 0 and result["agents"]["collisions"] == 0
    assert states(rows, "Stoppering 2") == ["on", "unplugged", "starting", "reset", "homing", "on"]
    changes = [m for m in result["log"]["modules"] if m["id"] == "Stoppering 2"]
    assert changes[3]["t"] - changes[2]["t"] == pytest.approx(20) and changes[5]["t"] - changes[4]["t"] == pytest.approx(9, abs=0.3)
    said = [s["text"] for row in rows for s in row.get("said", [])]
    assert any("not there yet" in s for s in said) and any("Stoppering stands there" in s for s in said)
    assert result["log"]["docks"]["Stoppering 2"] == [60, 600, 90]
    [steps] = [s["steps"] for s in result["log"]["moduleSteps"] if s["id"] == "Stoppering 2"]
    cut = [s for s in steps if s.get("cut")]
    assert len(cut) == 1 and cut[0]["t1"] == pytest.approx(changes[1]["t"], abs=0.01)
    assert not [s for s in steps if not s.get("cut") and changes[1]["t"] < s["t0"] < changes[5]["t"]]
    assert [s for s in steps if s["t0"] > changes[5]["t"]]                         # and it has its share again
    [down] = [s["down"] for s in result["modules"] if s["id"] == "Stoppering 2"]
    assert down * result["span"] == pytest.approx(changes[5]["t"] - changes[1]["t"], abs=0.1)


def test_a_new_module_joins_and_one_with_no_way_to_it_is_refused():
    waits = lambda row: any(m["state"] == "reset" for m in row.get("modules", []))      # noqa: E731
    new = {**SECOND, "id": "Filling 2", "kind": "filling", "dock": [60, 600, 90], "seconds": 10.8}
    rows = live_run({**LINE, "vials": 6}, [(5, {"do": "add", "module": new}), (6, {"do": "add", "module": {**new, "id": "Filling"}}),
                                           (7, {"do": "add", "module": {**new, "id": "X", "kind": "mixing"}}), (8, {"do": "dance"}),
                                           (waits, {"do": "reset", "id": "Filling 2"})])
    result = rows[-1]["result"]
    assert_adds_up(rows)
    assert result["ok"] and states(rows, "Filling 2") == ["starting", "reset", "homing", "on"]
    assert [s for s in result["modules"] if s["id"] == "Filling 2" and s["done"]]
    said = [s["text"] for row in rows for s in row.get("said", [])]
    assert len(said) == 3 and "same id" in said[0] and "kind" in said[1] and "dance" in said[2]


class Wall:
    """A wall clock that goes on only while the run waits for it."""
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class Orders(queue.Queue):
    def __init__(self, wall, at):
        super().__init__()
        self.wall, self.at = wall, sorted(at, key=lambda o: o[0])

    def get(self, block=True, timeout=None):
        until = self.wall.now + (timeout or 0.0)
        if self.at and self.at[0][0] <= until:
            when, order = self.at.pop(0)
            self.wall.now = max(self.wall.now, when)
            return order
        self.wall.now = until
        raise queue.Empty

    def get_nowait(self):
        return self.get(timeout=0.0)


def test_it_keeps_pace_with_the_wall_clock_at_its_speed_and_stands_still_when_paused():
    wall = Wall()
    live = Live(Orders(wall, [(10, {"do": "speed", "speed": 4}), (15, {"do": "pause"}), (45, {"do": "go"})]), lambda row: None, 1.0,
                wall=wall)
    live.row = lambda: None

    async def main():
        live.loop, live.context = asyncio.get_running_loop(), None
        live._anchor(0.0)
        live.next_row = 0.0
        live.loop.pace = live._keep_pace
        at = {}
        for second in range(1, 41):
            await asyncio.sleep(1)
            at[second] = wall.now
        return at
    at = run(main(), SimClock(0.0))
    assert at[10] == pytest.approx(10) and at[29] == pytest.approx(14.75, abs=0.3) and at[40] == pytest.approx(47.5, abs=0.3)


def test_the_service_runs_one_for_each_that_watches_and_ends_it_with_the_connection():
    from aiohttp import ClientSession

    from aaspire_mas.simulation import Runs, serve

    async def main():
        runs = Runs(workers=1)
        runner = await serve(runs, 0, "127.0.0.1")
        url = f"http://127.0.0.1:{runner.addresses[0][1]}/simulate/live"
        try:
            async with ClientSession() as session:
                async with session.ws_connect(url) as socket:
                    await socket.send_json({"line": {"modules": []}})
                    assert "modules" in (await socket.receive_json())["error"]
                async with session.ws_connect(url, max_msg_size=0) as socket:
                    await socket.send_json({"line": {**LINE, "live": {"speed": 100}}, "seed": 3})
                    assert "began" in await socket.receive_json(timeout=60)
                    await socket.send_str("dance")
                    rows = [json.loads(m.data) async for m in socket]
                assert rows[-1]["result"]["ok"] and rows[-1]["result"]["seed"] == 3
                assert any("dance" in s["text"] for row in rows for s in row.get("said", []))
                async with session.ws_connect(url) as socket:
                    await socket.send_json({"line": LINE})
                    assert "began" in await socket.receive_json(timeout=60) and runs.live == 1
                for _ in range(100):
                    if not runs.live:
                        break
                    await asyncio.sleep(0.05)
                assert runs.live == 0
        finally:
            await runner.cleanup()
    asyncio.run(main())


def test_the_stocks_and_who_comes_are_told_and_a_person_may_be_there_first():
    line = {**LINE, "stock": {"capping": {"capacity": 3, "low": 2}}, "refill": {"by": [{"id": "Operator", "reach": 400}]}}
    comes = lambda row: any("coming" in s for s in row.get("stocks", []))       # noqa: E731
    rows = live_run(line, [(comes, {"do": "refill", "id": "Capping"})], speed=20)
    result = rows[-1]["result"]
    assert result["ok"] and result["refills"]["empty"] == {"Capping": 0} and result["refills"]["stays"] == []
    told = [s for row in rows for s in row.get("stocks", []) if s["id"] == "Capping"]
    assert told[0]["left"] == 3 and {s["coming"]["by"] for s in told if "coming" in s} == {"Operator"}
    at = next(i for i, s in enumerate(told) if "coming" in s)
    assert any(s["left"] == 3 and "coming" not in s for s in told[at:])
