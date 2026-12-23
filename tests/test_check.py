"""A line of the web UI's simulation tried on the agents' own code (aaspire_mas.baby.check), through the gateway."""
import asyncio
import json

import pytest

from aaspire_mas import Runtime
from aaspire_mas.gateway import Gateway
from aaspire_mas.trace import MemoryTracer

checks = pytest.importorskip("aaspire_mas.baby.check")
pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas")

LINE = {
    "modules": [
        {"id": "Stoppering", "kind": "stoppering", "dock": [60, 360, 90], "seconds": 15.1, "spread": 0.8},
        {"id": "Capping", "kind": "capping", "dock": [120, 840, 0], "seconds": 9.4, "spread": 0.45},
        {"id": "Filling", "kind": "filling", "dock": [360, 900, 0], "seconds": 10.8, "spread": 0.6},
        {"id": "Inspection", "kind": "inspection", "dock": [600, 360, -90], "seconds": 2.14, "spread": 0.23}],
    "recipe": ["filling", "stoppering", "capping", "inspection"], "shuttles": 2, "vials": 3, "load": 2, "unload": 2}


def test_what_cannot_be_tried_is_said():
    assert checks.problem(LINE) == ""
    assert "one to six modules" in checks.problem({**LINE, "modules": []})
    assert "no module does mixing" in checks.problem({**LINE, "recipe": ["filling", "mixing"]})
    assert "shuttles" in checks.problem({**LINE, "shuttles": 40})
    assert "runs" in checks.problem({**LINE, "runs": 1000})
    first, *others = LINE["modules"]
    assert "not on the table" in checks.problem({**LINE, "modules": [{**first, "dock": [5000, 0, 0]}, *others]})
    assert "same id" in checks.problem({**LINE, "modules": [{**first, "id": "capping"}, *others]})
    assert checks.problem([1]) and checks.problem({}) and checks.problem({**LINE, "recipe": [["filling"]]})


def test_the_gateway_tries_a_line_one_at_a_time_and_not_with_units_on_the_line(monkeypatch):
    from aiohttp import ClientSession

    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            gateway = Gateway(runtime.transport)
            runner = await gateway.serve(0, "127.0.0.1")
            url = f"http://127.0.0.1:{runner.addresses[0][1]}/simulate/check"
            try:
                async with ClientSession() as session:
                    async def ask(line):
                        async with session.post(url, json=line) as answer:
                            return answer.status, answer.headers, await answer.text()

                    first = asyncio.create_task(ask({**LINE, "runs": 2}))
                    while not gateway._checking:
                        await asyncio.sleep(0.01)
                    status, headers, text = await ask(LINE)
                    assert status == 409 and "another line" in json.loads(text)["error"] and headers["Access-Control-Allow-Origin"] == "*"
                    status, headers, text = await first
                    assert status == 200 and headers["Access-Control-Allow-Origin"] == "*"
                    ended = [json.loads(row) for row in text.splitlines()]
                    assert sorted(run["seed"] for run in ended) == [1, 2] and all(run["ok"] for run in ended), ended
                    assert all(60 < run["span"] < 180 for run in ended) and ended[0]["span"] != ended[1]["span"]

                    status, _, text = await ask({"modules": []})
                    assert status == 400 and "modules" in json.loads(text)["error"]

                    async def on_the_line():
                        return {"product": ["unit-1"]}
                    monkeypatch.setattr(gateway, "agents", on_the_line)
                    status, _, text = await ask(LINE)
                    assert status == 409 and "units are on the line" in json.loads(text)["error"]
                    async with session.options(url) as answer:
                        assert answer.status == 200 and "POST" in answer.headers["Access-Control-Allow-Methods"]
            finally:
                await runner.cleanup()
    asyncio.run(main())


def test_a_run_that_takes_too_long_is_ended():
    async def main():
        return [run async for run in checks.runs({**LINE, "runs": 1}, wall=0.2)]
    [run] = asyncio.run(main())
    assert not run["ok"] and run["seed"] == 1 and "time for a check" in run["why"]
