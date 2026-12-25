"""The recording the web UI's Agents page and the slides show slowly (``aaspire_mas.line.story``): the real agents,
so it has every kind of message a unit's step takes, with the values from the AASs."""
import pytest

pytest.importorskip("aas_model")
pytest.importorskip("aaspire_mas.baby.planar_port", reason="planar-controller is not beside aaspire-mas",
                    exc_type=ImportError)

from aaspire_mas.line import story                                            # noqa: E402


@pytest.fixture(scope="module")
def recording():
    return story.record()


def of(case: dict, kind: str, by: str, to: str = "") -> list[dict]:
    return [m for m in case["messages"] if m["type"] == kind and m["how"] != "decision" and m["from"] == by and (not to or m["to"] == to)]


def test_one_vial_talks_to_two_stations_and_the_transport_agent(recording):
    one = recording["one"]
    assert [a["id"] for a in one["agents"]] == ["vial-1", "filling", "stoppering", "transport"]
    for station in ("filling", "stoppering", "transport"):              # each step and each leg: the same four messages
        assert of(one, "callForProposal", "vial-1", station) and of(one, "proposal", station)
        assert of(one, "acceptProposal", "vial-1", station) and of(one, "informConfirm", station)
        assert bool(of(one, "book", "vial-1", station)) == (station != "transport")   # a leg is not booked: they do not conflict
    asked = of(one, "callForProposal", "vial-1", "filling")[0]["elements"]
    assert asked["Capability"] == "Filling" and asked["Properties"]["FillVolume"] == 2.0      # the product's AAS
    offered = of(one, "proposal", "filling")[0]["elements"]["Offer"]
    assert offered["Skill"] == "Filling" and offered["Arguments"] == {"Volume": 2.0}       # the module's AAS
    quote = next(m["elements"]["Quote"] for m in of(one, "inform", "filling") if m["elements"]["Quote"]["Skill"])
    assert quote["Duration"] == pytest.approx(10.6) and quote["Kind"] == "Ready"
    assert all(0 <= m["t"] <= one["end"] for m in one["messages"])


def test_the_second_vial_weighs_a_busy_station_nearby_against_a_free_one_farther_off(recording):
    choices = [d for d in recording["choice"]["messages"] if d["how"] == "decision" and d["type"] == "next step" and len(d["alternatives"]) > 1]
    assert {d["from"] for d in choices} == {"vial-1", "vial-2"}
    for d in choices:
        best = min(d["alternatives"], key=lambda o: o["finish"])
        assert d["chosen"] == f"{best['step']} at {best['agent']}"                          # the earliest finish
    assert any(o["kind"] == "Busy" for d in choices for o in d["alternatives"])


def test_the_facts_behind_a_quote_are_the_modules_aas(recording):
    filling = recording["facts"]["filling"]
    assert filling["inputs"]["Volume"] == "FillVolume" and "vial" in filling["offers"]["ContainerType"]["values"]
    assert recording["facts"]["table"]["TravelTime"]


def test_the_batch_for_an_audience_has_a_choice_a_module_that_stops_and_a_vial_that_does_not_pass():
    batch = story.batch()
    entries = batch["entries"]
    def told(what, agent=None):
        return [e for e in entries if what in (e.get("event"), e.get("what")) and agent in (None, e["agent"])]
    fault = told("ModuleFault")[0]
    back = next(e["time"] for e in told("ModuleState", "stoppering") if e["state"] == "Execute" and e["time"] > fault["time"])
    stoppered = [e["outcome"] for e in told("step") if e["step"] == "Stoppering"]
    chosen = {e["chosen"] for e in told("next step") if e["step"] == "Stoppering" and len(e["alternatives"]) > 1}
    assert chosen == {"Stoppering at stoppering", "Stoppering at stoppering-2"}                 # by when each would be done
    between = [e for e in told("accepted") if e.get("step") == "Stoppering" and fault["time"] < e["time"] < back]
    assert stoppered.count("done") == 6 and len(stoppered) == 7       # the vial at it when it stopped went to the other
    assert between and {e["resource"] for e in between} == {"stoppering-2"}
    assert sorted(e["outcome"] for e in told("released")) == ["done"] * 5 + ["rejected"] and len(told("reject")) == 1
    assert set(batch["shuttles"]) == {"1", "2", "3"} and batch["table"]["docks"]["Stoppering2"]
