"""The agents on the execution model's line (aas-model's instances, D81): a module's point is where the product goes,
turned towards the module, and the shuttle's AAS says where it holds the product, 30 mm off its centre."""
import copy
import json
import math

import pytest

pytest.importorskip("aas_model")
pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                    exc_type=ImportError)

from aas_model.builder import build_from_model                                 # noqa: E402
from aas_model.resource_instances import RESOURCE_FACTORIES                    # noqa: E402
from aas_model.resource_instances.modules.filling_module import filling_module  # noqa: E402
from basyx.aas.adapter.json import json_serialization                          # noqa: E402
from modreg.frames import coordinates                                          # noqa: E402
from modsync.aasjson import at                                                 # noqa: E402

from aaspire_mas.line.aas import is_module, shell_of, station                  # noqa: E402
from aaspire_mas.line.manager import is_table                                  # noqa: E402
from aaspire_mas.line.table import describe_table, from_server          # noqa: E402
from test_disconnected import Server                                           # noqa: E402

MADE = ("stopperingStation", "cappingStation", "loadingStation", "unloadingStation", "inspectionStation",
        "PlanarShuttle1", "PlanarTable", "AAUFillingLine")
CENTRES = {"Infeed": (120, 120, -90), "Outfeed": (600, 120, -90), "Filling": (60, 600, 180), "Stoppering": (120, 900, 90),
           "Capping": (600, 900, 90), "Inspection": (660, 600, 0)}


@pytest.fixture(scope="module")
def line() -> dict[str, dict]:
    found = {}
    for make in [*(RESOURCE_FACTORIES[name] for name in MADE), filling_module]:
        env = json.loads(json_serialization.object_store_to_json(build_from_model(make())))
        found[shell_of(env)["idShort"]] = env
    return found


def held(line: dict, **pose) -> dict:
    """The line with its shuttle holding the product there."""
    line = {**line, "PlanarShuttle1": copy.deepcopy(line["PlanarShuttle1"])}
    mount = coordinates(line["PlanarShuttle1"])["Mount"]
    for name in ("X", "Y", "Yaw"):
        at(mount, name)["value"] = str(float(pose.get(name, 0.0)))
    return line


def turned(a: float, b: float) -> bool:
    return abs((a - b + 180.0) % 360.0 - 180.0) < 1e-6


def test_every_station_is_served_the_shuttle_s_centre_off_the_point_by_its_holder(line):
    spec, say = from_server(Server(line.values()), 3)
    assert {name: tuple(st["dock"]) for name, st in spec["stations"].items()} == CENTRES and say == []


def test_a_holder_on_the_shuttle_s_other_side_turns_it_a_quarter_its_centre_where_it_was(line):
    spec, _ = from_server(Server(held(line, Y=30.0, Yaw=90.0).values()), 3)
    for name, (x, y, rz) in CENTRES.items():
        there = spec["stations"][name]["dock"]
        assert there[:2] == pytest.approx([x, y]) and turned(there[2], rz - 90.0), name


def test_the_product_is_on_the_module_s_point_wherever_it_is_held(line):
    moved = held(line, X=20.0, Y=-10.0, Yaw=0.0)
    x, y, rz = station(list(moved.values()), "FillingModule")
    turn = math.radians(rz)
    assert (x + 20 * math.cos(turn) + 10 * math.sin(turn), y + 20 * math.sin(turn) - 10 * math.cos(turn)) == pytest.approx((30, 600))


def test_connecting_to_the_table_leaves_the_execution_model_s_aass_as_they_are(line):
    shells = [shell_of(line[name]) for name in ("PlanarTable", "PlanarShuttle1")]
    wrote = []

    class Repository:
        def listing(self, kind):
            return shells

        def get(self, path):
            return None

        def publish(self, env):
            wrote.append(shell_of(env)["idShort"])
            return []

        def remove(self, env):
            raise AssertionError(f"{shell_of(env)['idShort']} deleted")

    describe_table(Repository(), 3, 4, (), [2, 3])
    assert wrote == ["PlanarShuttle2", "PlanarShuttle3"]          # the table's and shuttle 1's kept


def test_the_table_and_the_modules_are_told_apart(line):
    assert [n for n, e in line.items() if is_table(e)] == ["PlanarTable"]
    assert sum(is_module(e) for e in line.values()) == 6
