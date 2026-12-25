"""The real modules beside a simulated line (aaspire_mas.field, and the service's routes for it), against a stand-in for a
module's OPC UA server (test_module_resource): followed without a call to it, a station that does as the real one does, and
one whose steps the real one runs, once a person has reset it."""
import asyncio
import json
import time

import pytest

pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas")
pytest.importorskip("asyncua")

from aiohttp.test_utils import TestClient, TestServer                           # noqa: E402
from modlink.aas import CapabilityLink                                           # noqa: E402
from test_module_resource import ABORTED, Controller, FakeLink, resource, skill_link      # noqa: E402
from test_simulation import LINE                                                 # noqa: E402

from aaspire_mas.field import Field, FieldError                         # noqa: E402
from aaspire_mas.protocols.modules import EXECUTE, STOPPED, ModuleError          # noqa: E402
from aaspire_mas.simulation import Runs, application                             # noqa: E402

AAS = "https://example.org/aas/FillingModule"
SHORT = {**LINE, "shuttles": 1, "vials": 1, "load": 0.2, "unload": 0.2,
         "modules": [{**m, "seconds": 1.0, "spread": 0} for m in LINE["modules"]]}


class Watched(Controller):
    """A module whose calls are kept."""

    def __init__(self, seconds: float = 0.05, state: int = STOPPED):
        super().__init__(seconds)
        self.state, self.calls = state, []

    def call(self, path, session, *args):
        self.calls.append(path)
        return super().call(path, session, *args)


def a_field(controller: Controller, commands: bool = False) -> Field:
    real = resource(skill_link("Dose"))
    real.aas_id, real.module_state = AAS, "Module/State"
    real.capabilities = {"Filling": CapabilityLink("Filling", (), "Dose")}
    return Field("nowhere", commands, load=lambda _source: [real], connect=lambda r: FakeLink(controller, r))


def line_with(source: str) -> dict:
    return {**SHORT, "modules": [{**m, **({"source": source, "aas": AAS} if m["kind"] == "filling" else {})} for m in SHORT["modules"]]}


async def live(field: Field, line: dict, then) -> list[dict]:
    """The rows of a live run in the service; ``then(row, socket)`` after each."""
    async with TestClient(TestServer(application(Runs(1, field=field)))) as client:
        async with client.ws_connect("/simulate/live") as socket:
            await socket.send_json({"line": line, "seed": 1})
            rows = []
            async for message in socket:
                rows.append(json.loads(message.data))
                await then(rows[-1], socket)
            return rows


def test_a_module_is_followed_without_a_call_and_its_steps_are_timed():
    controller = Watched(state=EXECUTE)

    async def main():
        field, clock = a_field(controller), [0.0]
        watch = field.watch()
        [first] = await anext(watch)
        assert (first["aas"], first["kind"], first["connected"], first["state"]) == (AAS, "filling", True, EXECUTE)
        field.modules[AAS].now = lambda: clock[0]
        for seconds in (3.0, 5.0):
            controller._set("Skills/Dose/State", 1)
            assert field.of(AAS)["doing"] == "Dose"
            clock[0] += seconds
            assert abs(time.time() - field.of(AAS)["began"] - seconds) < 1
            controller._set("Skills/Dose/State", 3)
        [found] = await anext(watch)
        assert found["took"] == {"mean": 4.0, "spread": 1.0, "n": 2} and found["doing"] is None
        assert [(round(to - since), done) for since, to, done in found["steps"]] == [(3, True), (5, True)]
        assert first["steps"] == [] and first["since"] <= found["steps"][-1][1] and "steps" not in field.of(AAS)
        controller.restart()
        while (await anext(watch))[0]["connected"]:
            pass
        with pytest.raises(ModuleError, match="only follows"):
            await field.bring_up(AAS)
        await watch.aclose()
        assert not field.modules and controller.calls == []      # nobody looks: the links are closed
        assert list(field.took[AAS]) == [3.0, 5.0]
    asyncio.run(main())


def test_a_robot_is_timed_as_the_stations_are_but_is_none():
    async def main():
        controller = Watched(state=EXECUTE)
        real = resource(skill_link("Dose"))
        real.aas_id, real.module_state, real.capabilities = AAS, "Module/State", {"Loading": CapabilityLink("Loading", (), "Dose")}
        real.realizing = lambda _meaning: real.skills["Dose"]
        field = Field("nowhere", True, load=lambda _source: [real], connect=lambda r: FakeLink(controller, r))
        watch = field.watch()
        [first] = await anext(watch)
        controller._set("Skills/Dose/State", 1)
        controller._set("Skills/Dose/State", 4)
        [found] = await anext(watch)
        assert first["kind"] == real.root.lower() and found["took"] is None
        assert [done for _, _, done in found["steps"]] == [False]                 # it failed
        with pytest.raises(ModuleError, match="no capability of the line"):
            await field.run(AAS)
        await watch.aclose()
    asyncio.run(main())


def test_where_the_axis_was_is_told_with_the_module_s_own_time():
    from modlink.link import Value

    async def main():
        field = a_field(Watched(state=EXECUTE))
        watch = field.watch()
        [first] = await anext(watch)
        assert first["axis"] is None                            # this one has none
        link = field.modules[AAS].link
        link.module(field.modules[AAS].resource.root).values["Equipment/LinearAxis/ActualPosition"] = Value(41.0, "Good", 1000.2, 1000.05)
        assert field.of(AAS)["axis"] == {"at": 1000.05, "mm": 41.0}
        await watch.aclose()
    asyncio.run(main())


def test_without_an_aas_server_it_says_so():
    def nothing(_source):
        raise OSError("refused")

    async def main():
        with pytest.raises(FieldError, match="could not be read"):
            await anext(Field("http://nowhere", load=nothing).watch())
        async with TestClient(TestServer(application(Runs(1)))) as client:
            async with client.ws_connect("/simulate/shadow") as socket:
                assert "--aas" in (await socket.receive_json())["error"]
        why = lambda rows: rows[0]["error"]                                       # noqa: E731

        async def nothing_more(_row, _socket):
            pass
        assert "--aas" in why(await live(None, line_with("shadow"), nothing_more))
        assert "--commands" in why(await live(a_field(Watched()), line_with("real"), nothing_more))
    asyncio.run(main())


def test_the_page_sees_the_real_modules():
    controller = Watched(state=EXECUTE)

    async def main():
        async with TestClient(TestServer(application(Runs(1, field=a_field(controller))))) as client:
            async with client.ws_connect("/simulate/shadow") as socket:
                told = await socket.receive_json()
                [first] = told["modules"]
                assert abs(told["now"] - time.time()) < 5
                controller._module(ABORTED)
                [then] = (await socket.receive_json())["modules"]
        assert (first["state"], then["state"]) == (EXECUTE, ABORTED)
    asyncio.run(main())


def test_a_station_does_as_the_module_it_follows():
    controller = Watched(state=STOPPED)

    async def main():
        def states(row):
            return [m["state"] for m in row.get("modules", []) if m["id"] == "Filling"]
        seen = []

        async def then(row, socket):
            seen.extend(states(row))
            if "at the module" in states(row) and len(seen) == 1:
                await socket.send_json({"do": "reset", "id": "Filling"})          # not from here
                await socket.send_json({"do": "speed", "speed": 50})
                await socket.send_json({"do": "field", "id": "Filling", "real": {"connected": True, "state": EXECUTE}})     # nor this
            if any("reset at the module" in s["text"] for s in row.get("said", [])):
                controller._module(EXECUTE)
        rows = await live(a_field(controller), line_with("shadow"), then)
        return rows, seen
    rows, seen = asyncio.run(main())
    assert rows[-1]["result"]["ok"], rows[-1]
    assert seen == ["at the module", "on"]
    assert controller.calls == []                                                 # the data go one way
    assert any(real["state"] == EXECUTE for row in rows for real in row.get("real", []))


def test_a_real_station_runs_the_steps_once_a_person_has_reset_it():
    controller = Watched(seconds=1.5, state=EXECUTE)                              # in Execute already: not this run's doing

    async def main():
        began = []

        async def then(row, socket):
            if any(m["id"] == "Filling" and m["state"] == "reset" for m in row.get("modules", [])):
                assert controller.calls == []
                began.append(time.monotonic())
                await socket.send_json({"do": "reset", "id": "Filling"})
        return await live(a_field(controller, commands=True), line_with("real"), then)
    rows = asyncio.run(main())
    result = rows[-1]["result"]
    assert result["ok"], rows[-1]
    assert controller.runs == [("Dose", (1.0,))]
    assert controller.calls[0] == "Occupation/Occupy" and controller.owner is None      # let go at the end
    [step] = next(s["steps"] for s in result["log"]["stations"] if s["id"] == "Filling")
    assert 1.3 < step["t1"] - step["t0"] < 2.2                                    # as long as the real one took
