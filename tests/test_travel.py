"""The unit's travel estimate on the planar table (mas-framework.md 5.8): straight legs at a trapezoidal
profile, turns, Euclidean, Manhattan or along the line's lanes."""
import json
import math

import pytest

from aaspire_mas.protocols.travel import EUCLIDEAN, LANES, MANHATTAN, Lanes, TravelModel, leg_seconds


def test_a_leg_accelerates_cruises_and_brakes_or_is_a_triangle_when_short():
    assert leg_seconds(600.0, 500.0, 2000.0) == pytest.approx(600 / 500 + 500 / 2000)
    assert leg_seconds(100.0, 500.0, 2000.0) == pytest.approx(2 * math.sqrt(100 / 2000))
    assert leg_seconds(0.0, 500.0, 2000.0) == 0.0


def test_euclidean_and_manhattan_on_the_lab_table():
    a, b = (60.0, 120.0, 0.0), (660.0, 360.0, 0.0)
    manhattan, euclidean = TravelModel(MANHATTAN), TravelModel(EUCLIDEAN)
    assert manhattan.distance(a, b) == 840.0 and euclidean.distance(a, b) == pytest.approx(math.hypot(600, 240))
    assert manhattan.seconds(a, b) == pytest.approx(leg_seconds(600, 500, 2000) + leg_seconds(240, 500, 2000))
    assert euclidean.seconds(a, b) < manhattan.seconds(a, b)
    assert manhattan.seconds(a, a) == 0.0 and manhattan.seconds(None, b) == 0.0
    turned = TravelModel(MANHATTAN, overhead=0.5)
    assert turned.seconds(a, (60.0, 120.0, 90.0)) == pytest.approx(90 / 172 + 0.5)


def test_along_the_lanes_the_way_is_the_lane_graphs_and_a_one_way_lane_is_not_taken_backwards():
    routing = json.dumps({"lanes": [{"name": "bottom", "points": [[60, 60], [660, 60]], "oneWay": True},
                                    {"name": "right", "points": [[660, 60], [660, 900]], "oneWay": False},
                                    {"name": "back", "points": [[660, 900], [60, 900], [60, 60]], "oneWay": True}]})
    model = TravelModel(LANES, lanes=Lanes.parse(json.dumps(routing)))         # an AAS value: a JSON string
    assert model.legs((60, 60, 0), (660, 900, 0)) == [600.0, 840.0]
    # Backwards on the bottom lane is not allowed: round the loop instead (up, across, down... the long way).
    assert model.distance((660, 60, 0), (60, 60, 0)) == 840.0 + 600.0 + 840.0
    assert len(model.legs((660, 60, 0), (60, 60, 0))) == 3


def test_travel_times_learned_per_pair_of_stations_without_the_waits_and_kept_for_the_next_run(tmp_path):
    from aaspire_mas.protocols.travel import TravelLearning
    learning = TravelLearning(start=1.3, low=1.0, high=1.6, wait=2.0, window=3)
    assert learning.factor("Capping", "Inspection") == 1.3                 # nothing learned yet
    assert learning.observe("Capping", "Inspection", 2.0, 2.4) == 1.2
    assert learning.observe("Capping", "Inspection", 2.0, 5.0) is None     # it waited (for a dock): not counted
    for took in (2.2, 2.3, 2.3):                                           # the last three kept
        learning.observe("Capping", "Inspection", 2.0, took)
    assert learning.samples[("Capping", "Inspection")] == [1.1, 1.15, 1.15]
    assert learning.factor("Capping", "Inspection") == 1.15
    assert learning.observe("Stoppering", "Capping", 1.0, 0.8) == 1.0      # held between low and high
    learning.save(tmp_path / "learned.json")
    again = TravelLearning.load(tmp_path / "learned.json", window=3)
    assert again.factors() == learning.factors()
    assert TravelLearning.load(tmp_path / "none.json").samples == {}
