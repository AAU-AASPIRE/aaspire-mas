"""A unit's steps as its product's AAS gives them, for the planner (``aaspire_mas.protocols.planning``): the
unit's walk, through its Process AAS's process graph (``graph.GraphWalk``) or its bill of processes
(``bop.Walk``), behind the planner's ``Graph``. So one product agent plans the AAS line as it plans the baby
line: quotes, bookings by priority, travel (mas-review.md, section 8, step 1).

- **Ready**: the work the walk allows now; looking ahead (the planner's ``within`` and ``ready`` with steps
  planned), the work after it along the path the plan expects (every guard as expected: an inspection
  passes). Handling in a process graph (the moves, the claims) is not work to plan: the transport agent
  carries the unit, so it is taken as done when the work after it is planned, as the line's product agent
  takes it.
- **A step** is a ``Task``: asked of every resource agent (each decides from its AAS whether it can), with the
  required capability container (the product's own, with its values) as the call carries it; its skill is
  the capability's name (``Filling``: what the product's state and the priority go by); its duration the
  step's estimate in the bill of processes (``EstimatedDuration``, else the process's planned time), 0
  where it has none: the resource's quote says how long it takes.
- **Done**: a step's outputs decide the guards after it (a branch taken, journaled by the product agent:
  ``complete`` gives the decisions); a walk that ends without every product step carried out has no ready
  step and is not finished.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Iterable

from aaspire_mas.protocols import bidding as b
from aaspire_mas.protocols.planning import Graph, Task

from .aas import at, meanings, request
from .bop import CALL, DECISION, LEAVES, BillOfProcesses, Walk
from .graph import GraphWalk


def capability_of(required: dict | None) -> str:
    """The name of the capability a required capability container asks for (``Filling``), "" if none."""
    if not required:
        return ""
    return next(iter(sorted(meanings(at(required, "Capability")))), "").rsplit("/", 1)[-1]


class WalkGraph:
    """The planner's ``Graph`` over a unit's walk (see the module's description). ``bop``: the product's bill
    of processes, for the durations of the steps a process graph refines."""

    def __init__(self, walk: Walk | GraphWalk, bop: BillOfProcesses | None = None):
        self.walk, self.bop = walk, bop if bop is not None else getattr(walk, "bop", None)
        self.done: dict[str, dict] = {}
        self._cache: dict[frozenset, list[str]] = {}     # planned -> the ready steps' ids (until the walk moves on)
        self.tasks: dict[str, Task] = {}
        for node in self._steps():
            task = self._task(node)
            self.tasks[task.id] = task

    # The steps ----------------------------------------------------------------------------------------

    @property
    def graph_walk(self) -> bool:
        return isinstance(self.walk, GraphWalk)

    def _steps(self) -> Iterable:
        if self.graph_walk:
            return [p for p in self.walk.graph.processes.values() if not p.handling]
        return [n for n in self.walk.bop.nodes() if n.kind in LEAVES]

    def _task(self, node) -> Task:
        if self.graph_walk:
            required = node.required or request(node.name)
            return Task(node.id, [b.EVERY_RESOURCE], [required], self._duration(node.refines), (), node.name,
                        refines=node.refines, landed=self.walk.graph.landed(node.id))
        required = node.required[0] if node.required and node.kind != CALL else None
        return Task(node.id, [b.EVERY_RESOURCE] if required else [], [required] if required else [],
                    float(node.duration or 0.0), (), capability_of(required))

    def _duration(self, refines: str) -> float:
        """A product step's estimate, by its path in the bill of processes (``Steps/Step_0000``)."""
        if not refines or self.bop is None:
            return 0.0
        node = next((n for n in self.bop.nodes() if n.path == refines or n.path.endswith("/" + refines)
                     or refines.endswith("/" + n.path)), None)
        return float(node.duration or 0.0) if node is not None else 0.0

    # The walk, as it is and looking ahead --------------------------------------------------------------

    def _ahead(self, planned: Iterable[str] = ()):
        """A copy of the walk with ``planned`` taken as done (as the plan expects)."""
        if self.graph_walk:
            w = self.walk
            ahead = GraphWalk(w.graph, dict(w.state), dict(w.outputs), dict(w.decided), dict(w.why))
            ahead.passing()
            for step in planned:
                ahead._expect(step)
                ahead.passing()
            return ahead
        ahead = self.walk._copy()
        ahead.resolve(expected=True)
        for step in planned:
            ahead._assume(self.walk.bop.node(step))
            ahead.resolve(expected=True)
        return ahead

    def advance(self) -> list[dict]:
        """The walk taken on as far as it goes by itself: in a process graph the handling reached (made true by
        carrying the unit), in a bill of processes the decisions whose inputs are known. What was taken, as
        decisions to journal (``what``, ``chosen``, ``alternatives``, ``criteria``, ``why``)."""
        self._cache.clear()
        if self.graph_walk:
            passed = self.walk.passing()
            return [{"what": "handling", "chosen": [p.id for p in passed], "alternatives": [p.id for p in passed],
                     "criteria": "made true by carrying the unit: received, carried to the module chosen, released"}] \
                if passed else []
        found = []
        for taken in self.walk.resolve():
            node, condition = taken.node, taken.node.condition
            found.append({"what": f"branch at {node.id}", "chosen": taken.label,
                          "alternatives": [x.id for x in node.branches] if node.kind == DECISION else ["runs", "skipped"],
                          "criteria": f"{condition.step}.{condition.output} {condition.operator} {condition.expected}"
                          if condition.type == "comparison" else f"every {condition.every}th product",
                          "why": taken.why or None})
        return found

    def ready(self, planned: Iterable[str] = ()) -> list[Task]:
        """The steps not done that may come next (``planned``: taken as done, as the plan expects)."""
        key = frozenset(planned)
        if key not in self._cache:
            self._cache[key] = [n.id for n in self._ahead(key).ready() if n.id in self.tasks and n.id not in key]
        return [self.tasks[t] for t in self._cache[key]]

    def within(self, horizon: int) -> list[Task]:
        """The ready steps and those of the next ``horizon`` rounds along the expected path."""
        found, planned = [], []
        for _ in range(1 + horizon):
            layer = self.ready(planned)
            if not layer:
                break
            found += [t for t in layer if t not in found]
            planned += [t.id for t in layer]
        return found

    def before(self, step: str) -> list[str]:
        """The steps not done that come before ``step`` on the expected path."""
        path, planned = [], []
        while True:
            layer = [t.id for t in self.ready(planned)]
            if not layer or step in layer:
                return path
            path += layer
            planned += layer

    def covered(self, skills: Iterable[str], have: Iterable[str] = ()) -> list[str]:
        skills, have = set(skills), set(self.done) | set(have)
        return [t.id for t in self.tasks.values() if t.skill and t.skill in skills and t.id not in have]

    def complete(self, task: str, outputs: dict | None = None) -> list[dict]:
        """A step done with its outputs; the branches its outputs decided, as decisions to journal."""
        if task not in self.tasks:
            raise KeyError(task)
        self.done[task] = dict(outputs or {})
        self._cache.clear()
        if not self.graph_walk:
            self.walk.complete(task, outputs or {})
            return []
        self.walk.complete(task, outputs or {})
        graph, found = self.walk.graph, []
        guarded = [e for e in graph.out_of(task) if e.outcome or e.condition]
        if guarded:
            index = {id(e): i for i, e in enumerate(graph.edges)}
            found.append({"what": f"branch at {task}", "chosen": [e.second for e in guarded if self.walk.decided.get(index[id(e)])],
                          "alternatives": [e.second for e in guarded],
                          "criteria": "the outcome the step reported decides the guarded edges",
                          "why": sorted({self.walk.why[index[id(e)]] for e in guarded if index[id(e)] in self.walk.why}) or None})
        return found

    def fail(self, task: str) -> None:
        self._cache.clear()
        if self.graph_walk:
            self.walk.fail(task)

    @property
    def finished(self) -> bool:
        if self.graph_walk:
            return self._ahead().finished              # (the handling after the last work taken as done)
        ahead = self.walk._copy()
        ahead.resolve()
        return ahead.finished

    @property
    def ended(self) -> bool:
        """No step left to do, every one carried out or not (a graph ended on a branch without them)."""
        return not self.ready()

    def remaining(self) -> float:
        """The expected work left: the durations of the steps on the expected path not done yet."""
        return sum(self.tasks[s].duration for s in self.before("\0"))


REJECT = "Rejecting"                # the step a unit that did not pass ends with, by its capability


def rejecting(graph) -> Graph:
    """What is left of a unit that did not pass: the steps it has had, and one more, Rejecting (asked of every
    resource agent: the rejecting module's offers it)."""
    had = [replace(t, after=()) for t in graph.tasks.values() if t.id in graph.done and t.id != REJECT]
    found = Graph([*had, Task(REJECT, [b.EVERY_RESOURCE], [request(REJECT)], 0.0, (), REJECT)])
    found.done = {t.id: graph.done[t.id] for t in had}
    return found


def sequence(product: dict):
    """A product with only its Production Sequence's steps: asked for one after the other, in their order."""
    from .aas import steps
    found, before = [], ()
    for step in steps(product):
        found.append(Task(step.name, [b.EVERY_RESOURCE], [step.required], 0.0, before, capability_of(step.required)))
        before = (step.name,)
    return Graph(found)


def graph_of(product: dict, process: dict | None = None, count: int | None = None):
    """A unit's steps for the planner: its Process AAS's process graph, else its bill of processes, else its
    Production Sequence's steps in order (as the line's product agent walks them)."""
    from .bop import read as read_bop
    from .graph import read as read_graph
    bop = read_bop(product)
    found = read_graph(process, product) if process is not None else None
    if found is not None:
        return WalkGraph(GraphWalk(found), bop)
    if bop is not None:
        return WalkGraph(Walk(bop, count), bop)
    return sequence(product)
