"""The baby line: the framework on a toy line without AASs and without matching, to see the agents
work (and test them) before the modules' OPC UA servers are in the loop.

Stations offer skills by name (``SkillResource``); a vial's recipe is a precedence graph of skills
(``RecipeProduct``): Fill, then Cap, then Inspect and Weigh in either order, then Label. The inspector
can weigh too, after a reconfiguration (the skill is described, not built), so the scale has a rival
once the units queue for it. ``start`` brings a line up in the order of mas-startup.md: the
supervisor (watching the line), the recorder (its child), the resource agents (its children, each
through its start-up to ready), then a batch agent that admits units up to the WIP limit.

**The lab's table** (``LAB``): the stations around the 3 × 4 flyway table (720 × 960 mm, the top
right flyway missing) at their transfer points, as plan-planar-test.md (section 2) proposes; one filling
station and two stoppering stations (stoppering is the slowest step: 16 s, twice the filling, so two keep up
with one filler; 11 Dec), the second farther from the filler and the Capping (``asymmetric``) or as far
(``symmetric``), and units that travel between them on their own shuttle (a ``TravelModel``). ``adjacent``:
the planned table's layout (planar-controller ``config/routes/lab.json``): Filling after the Infeed and
Stoppering2 above it on the left edge, Stoppering and Capping on the top edge, an Inspection station on the
right, the Outfeed.

A vial is open until it is stoppered (``LAB_STATES``): its priority ranks a filled open vial first, then
an open one, a closed one last (``Settings.priority_rule``, planning.py).

    python -m aaspire_mas.baby --units 4 --wip 3                  # in this process, in simulated time
    python -m aaspire_mas.baby --table lab --units 6 --policy nearest
    python -m aaspire_mas.baby --transport zenoh --role resources # the stations, over Zenoh
    python -m aaspire_mas.baby --transport zenoh --role order --units 3 --connect tcp/127.0.0.1:7447
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

from aaspire_mas.journal import JournalStore, MemoryJournal, Recorder
from aaspire_mas.line.batch import BatchAgent
from aaspire_mas.supervisor import PERMANENT, Child, Supervisor

from aaspire_mas.protocols.modules import SimulatedModule
from aaspire_mas.protocols.stock import Stock
from aaspire_mas.protocols.planning import CLOSED, FILLED_OPEN, OPEN
from aaspire_mas.protocols.travel import MANHATTAN, TravelModel

from .product import RecipeProduct, Settings, Step
from .module_resource import ModuleResource
from .resource import Run, Skill, SkillResource

STATIONS: dict[str, list[Skill]] = {
    "filler-1": [Skill("Fill", 4.0)],
    "filler-2": [Skill("Fill", 6.0)],
    "capper-1": [Skill("Cap", 3.0)],
    "capper-2": [Skill("Cap", 3.5)],
    "inspector": [Skill("Inspect", 2.0), Skill("Weigh", 1.5, built=False, setup=5.0)],
    "scale": [Skill("Weigh", 4.0)],
    "labeller": [Skill("Label", 2.0)],
}

VIAL = [Step("fill", "Fill", 5.0), Step("cap", "Cap", 3.0, ("fill",)), Step("inspect", "Inspect", 2.0, ("cap",)),
        Step("weigh", "Weigh", 3.0, ("cap",)), Step("label", "Label", 2.0, ("inspect", "weigh"))]

# The lab's table: transfer points (x, y, rz: mm, degrees). A station's rz is its module's yaw plus 180
# (the shuttle faces the module): left edge 90, right edge -90, top edge 0, bottom edge 180.
LAB = {
    "asymmetric": {"enter": (60.0, 120.0, 0.0), "exit": (600.0, 60.0, 0.0), "filler": (60.0, 600.0, 90.0),
                   "stopper-1": (120.0, 900.0, 0.0), "stopper-2": (660.0, 360.0, -90.0),
                   "capper": (360.0, 900.0, 0.0)},
    "symmetric": {"enter": (120.0, 60.0, 0.0), "exit": (600.0, 60.0, 0.0), "filler": (360.0, 900.0, 0.0),
                  "stopper-1": (60.0, 480.0, 90.0), "stopper-2": (660.0, 480.0, -90.0),
                  "capper": (360.0, 60.0, 180.0)},
    "adjacent": {"enter": (60.0, 180.0, 0.0), "exit": (660.0, 60.0, 0.0), "filler": (60.0, 420.0, 90.0),
                 "stopper-1": (180.0, 900.0, 0.0), "stopper-2": (60.0, 660.0, 90.0),
                 "capper": (420.0, 900.0, 0.0), "inspector": (660.0, 420.0, -90.0)},
}
# Stoppering the slowest step (11 Dec: the real module's arm turns out and back, 15 s each): two stations
LAB_SKILLS = {"filler": [Skill("Fill", 8.0)], "stopper-1": [Skill("Stopper", 16.0)], "stopper-2": [Skill("Stopper", 16.0)],
              "capper": [Skill("Cap", 3.0)], "inspector": [Skill("Inspect", 2.0)]}
LAB_VIAL = [Step("fill", "Fill", 8.0), Step("stopper", "Stopper", 16.0, ("fill",)), Step("cap", "Cap", 3.0, ("stopper",))]
LAB_INSPECT = Step("inspect", "Inspect", 2.0, ("cap",))      # where the layout has an inspector
# The planar table's ends as stations (the robot that loads at the Infeed and unloads at the Outfeed)
LAB_ENDS = {"infeed": [Skill("Load", 2.0)], "outfeed": [Skill("Unload", 2.0)]}
LAB_LOAD, LAB_UNLOAD = Step("load", "Load", 2.0), Step("unload", "Unload", 2.0)
LAB_STATES = {"Fill": FILLED_OPEN, "Stopper": CLOSED}         # a vial is open from the start


def lab(layout: str = "asymmetric", scale: float = 1.0, travel: TravelModel | None = None, policy: str = "earliest-finish",
        settings: Settings | None = None) -> tuple[dict, dict, list[Step], Settings]:
    """The lab's table: its stations' skills, their transfer points, the vial's recipe, and the units'
    settings (where they enter and leave, how they travel, their policy)."""
    poses = LAB[layout]
    skills = {name: [replace(s, duration=s.duration * scale, setup=s.setup * scale) for s in found]
              for name, found in LAB_SKILLS.items() if name in poses}
    travel = travel or TravelModel(MANHATTAN, speed=500.0 / scale, accel=2000.0 / scale ** 2,
                                   turn_speed=172.0 / scale)
    settings = replace(settings or Settings(), travel=travel, policy=policy, enter=poses["enter"], exit=poses["exit"])
    if not settings.states:
        settings = replace(settings, states=dict(LAB_STATES), start_state=OPEN)
    steps = LAB_VIAL + ([LAB_INSPECT] if "inspector" in poses else [])
    return skills, {name: poses[name] for name in skills}, [replace(s, duration=s.duration * scale) for s in steps], settings


def stations(scale: float = 1.0, faults: dict[str, int] | None = None) -> dict[str, list[Skill]]:
    """The baby line's stations, their times scaled, the first skill of each station in ``faults``
    failing that many times."""
    faults = faults or {}
    return {name: [replace(s, duration=s.duration * scale, setup=s.setup * scale,
                           fails=faults.get(name, 0) if i == 0 else 0) for i, s in enumerate(skills)]
            for name, skills in STATIONS.items()}


def recipe(scale: float = 1.0) -> list[Step]:
    return [replace(s, duration=s.duration * scale) for s in VIAL]


@dataclass
class Line:
    supervisor: Supervisor
    resources: dict[str, SkillResource] = field(default_factory=dict)
    batches: list[BatchAgent] = field(default_factory=list)
    journal: JournalStore | None = None


def stocked(agent: SkillResource, stocks: dict[str, Stock]) -> SkillResource:
    agent.stocks = stocks
    return agent


async def start(supervisor_name: str = "supervisor", resources: dict[str, list[Skill]] | None = None,
                journal: JournalStore | None = None, watch_line: bool = True,
                stations: dict[str, tuple[float, float, float]] | None = None, module_seconds: float = 0.2,
                changeover: float = 0.0, modules: dict | None = None, ids: dict[str, str] | None = None,
                stocks: dict[str, list[Stock]] | None = None) -> Line:
    """The line's start-up, in order: supervisor, recorder, resource agents (each ready before the next).
    ``changeover``: each station's seconds between two units (``SkillResource``). ``modules``: the stations
    with a module (a ``HeldModule`` by station): their agents run and build their skills on it
    (``ModuleResource``); the others' modules are simulated. ``ids``: the AAS ID each station's agent speaks as
    (its module's), by station. ``stocks``: what a station's skills use up or fill, by station (a restarted
    agent goes on with its stocks' counts)."""
    supervisor = Supervisor(supervisor_name, watch_line=watch_line)
    await supervisor.start()
    line = Line(supervisor, journal=journal)
    if journal is not None:
        await supervisor.supervise(Child("recorder", lambda previous: Recorder(journal)))
    modules = modules or {}
    for name, skills in (resources or {}).items():
        at = (stations or {}).get(name)
        agent = await supervisor.supervise(Child(name, lambda previous, n=name, s=skills, at=at: speaking_as(stocked(
            (ModuleResource if n in modules else SkillResource)(
                n, s, previous.station if previous is not None else at,
                previous.module if previous is not None else modules.get(n) or SimulatedModule(seconds=module_seconds),
                changeover=changeover),
            previous.stocks if previous is not None else {x.name: x for x in (stocks or {}).get(n, ())}),
            (ids or {}).get(n, "")), PERMANENT))
        if agent is not None:
            line.resources[name] = agent
    return line


def speaking_as(agent, aas_id: str):
    """``agent``, speaking as ``aas_id`` (its AAS's ID; "": a URI of its own)."""
    agent.aas_id = aas_id
    return agent


async def order(line: Line, units: int, wip: int = 3, steps: list[Step] | None = None, name: str = "vial",
                settings: Settings | None = None, batch: str = "batch-1", product=RecipeProduct) -> BatchAgent:
    """A batch of ``units`` vials, admitted up to ``wip`` at once (each a product agent, a ``product``)."""
    steps = steps or VIAL

    def make_unit(n: int, unit_name: str, previous):
        return product(unit_name, steps, settings, previous=previous)
    agent = BatchAgent(batch, name, units, line.supervisor, [f"{name}-{n}" for n in range(1, units + 1)], wip=wip,
                       make_unit=make_unit)
    await agent.start()
    line.batches.append(agent)
    return agent


__all__ = ["LAB", "LAB_ENDS", "LAB_LOAD", "LAB_UNLOAD", "Line", "ModuleResource", "RecipeProduct", "Run", "STATIONS", "Settings", "Skill", "SkillResource", "Step", "VIAL",
           "MemoryJournal", "lab", "order", "recipe", "start", "stations"]
