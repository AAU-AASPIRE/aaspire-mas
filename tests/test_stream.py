"""The real modules over MQTT (aaspire_mas.stream), against the stand-in for a module's OPC UA server."""
import asyncio
import json
import time

import pytest

pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas")
pytest.importorskip("asyncua")

from modlink.link import Change, Value                                          # noqa: E402
from test_field import AAS, Watched, a_field                                     # noqa: E402

from aaspire_mas import stream                                                   # noqa: E402
from aaspire_mas.field import AXIS                                               # noqa: E402
from aaspire_mas.protocols.modules import EXECUTE                                # noqa: E402
from aaspire_mas.simulation import main                                          # noqa: E402


class Broker:
    def __init__(self):
        self.sent, self.kept = [], {}

    def publish(self, topic, payload, qos=0, retain=False):
        self.sent.append(topic)
        self.kept[topic] = json.loads(payload) if payload else None


async def until(condition, seconds: float = 3.0):
    for _ in range(int(seconds / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("not reached")


def running(then, monkeypatch=None, **times):
    """``then(field, controller, broker, topic)`` while the modules are published."""
    for name, value in times.items():
        monkeypatch.setattr(stream, name, value)

    async def main_():
        controller, broker = Watched(state=EXECUTE), Broker()
        field = a_field(controller)
        task = asyncio.ensure_future(stream.ModuleStream(field, broker, "line/module").run())
        try:
            await until(lambda: broker.kept)
            await then(field, controller, broker, next(iter(broker.kept)))
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert controller.calls == [] and not field.modules          # it only looked, and the links are closed
    asyncio.run(main_())


def test_a_module_is_kept_by_the_broker_and_told_of_at_once():
    async def then(field, controller, broker, topic):
        assert topic == f"line/module/{field.modules[AAS].resource.id_short}"
        first = broker.kept[topic]
        assert (first["aas"], first["state"], first["connected"]) == (AAS, EXECUTE, True) and abs(first["at"] - time.time()) < 5
        assert "steps" not in first and broker.kept[f"{topic}/steps"]["steps"] == []
        await asyncio.sleep(0.2)
        began = time.monotonic()
        controller._set("Skills/Dose/State", 1)
        await until(lambda: broker.kept[topic]["doing"] == "Dose")
        assert time.monotonic() - began < 0.1
        controller._set("Skills/Dose/State", 3)
        await until(lambda: len(broker.kept[f"{topic}/steps"]["steps"]) == 1)
    running(then)


def test_an_axis_is_told_with_every_value_and_where_it_stood_before():
    async def then(field, controller, broker, topic):
        module = field.modules[AAS]

        def goes(at, mm):
            module.link.module(module.resource.root).values[AXIS] = Value(mm, "Good", at, at)
            module._seen(Change(module.resource.root, AXIS, mm, None, "Good"))
        goes(1000.0, 0.0)
        await until(lambda: f"{topic}/motion" in broker.kept)
        await asyncio.sleep(0.15)
        for at, mm in ((1010.0, 2.0), (1010.2, 4.0), (1010.4, 6.0)):       # faster than they are told
            goes(at, mm)
        await until(lambda: broker.kept[f"{topic}/motion"]["of"]["axis"][-1] == 6.0)
        batch = broker.kept[f"{topic}/motion"]
        told = dict(zip([round(batch["at"] + ms / 1000, 2) for ms in batch["ms"]], batch["of"]["axis"]))
        assert told[1010.4] == 6.0 and told.get(1009.9, 0.0) == 0.0
        assert broker.sent.count(f"{topic}/motion") <= 3
        goes(1010.6, 8.0)                                                  # still moving: nothing is said of standing
        await until(lambda: broker.kept[f"{topic}/motion"]["of"]["axis"][-1] == 8.0)
        assert broker.kept[f"{topic}/motion"] == {"at": 1010.6, "ms": [0], "of": {"axis": [8.0]}}
    running(then)


def test_what_stands_still_is_told_now_and_then_and_new_aass_are_found(monkeypatch):
    async def then(field, controller, broker, topic):
        before = broker.kept[topic]["at"]
        await until(lambda: broker.kept[topic]["at"] > before + 0.05)
        [real] = field.load("")
        field.load = lambda _source: [real]
        assert await field.anew() == [] and field.modules[AAS].resource is real      # as it was: the link stays
        other = type(real)(**{**vars(real), "aas_id": "urn:other", "id_short": "OtherAAS"})
        field.load = lambda _source: [other]
        await until(lambda: broker.kept[topic] is None)                    # gone from the broker too
        await until(lambda: broker.kept.get("line/module/OtherAAS", {}).get("connected"))
        def away(_source):
            raise OSError("refused")
        field.load = away
        assert await field.anew() == [] and list(field.modules) == ["urn:other"]
    running(then, monkeypatch, BEAT_S=0.05, ANEW_S=0.1)


def test_an_aas_server_that_is_away_is_asked_again(monkeypatch):
    monkeypatch.setattr(stream, "AGAIN_S", 0.05)

    async def main_():
        controller, broker = Watched(state=EXECUTE), Broker()
        field = a_field(controller)
        load, asked = field.load, []

        def away(source):
            asked.append(source)
            if len(asked) < 3:
                raise OSError("refused")
            return load(source)
        field.load = away
        task = asyncio.ensure_future(stream.ModuleStream(field, broker).run())
        await until(lambda: broker.kept)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert len(asked) == 3
    asyncio.run(main_())


def test_it_needs_the_aass(capsys):
    with pytest.raises(SystemExit):
        main(["--mqtt", "mqtt://localhost"])
    assert "--mqtt needs --aas" in capsys.readouterr().err
