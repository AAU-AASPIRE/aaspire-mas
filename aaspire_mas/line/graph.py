"""A product's process graph: a structure of its Process AAS's ProcessStructures (Tristan's execution model, spec
section 17; written by pddl-planner's exporter), read as the graph a product agent walks (aaspire-internal
ppr-planning.md 10.6).

The graph holds **processes** (each one required capability, bound to a role) and **Precedes** edges between
them, some guarded by an **Outcome** of the first process or a **Condition**. A process that carries out a step
of the product's bill of processes names it by **Refines**. The agents read it as a guide to what the unit needs
next, not to where or how:

- a **product step** (a process with Refines) and any other **work** (Loading, Unloading, Rejecting: a
  capability a module carries out on the unit) is asked for by its required capability, in the graph's order,
  and the module whose proposal wins does it;
- **handling** (Occupying, Releasing, the moves, the shuttle landing and levitating) is a condition the next work needs, not work of its own: the
  product agent makes it true when that work is asked for (it has the unit received and carried to the module
  chosen, the module holds itself for the step it accepted, the unit is released at the end), and does nothing
  where it already holds. So a module that wins two steps in a row keeps the unit, and the move and the claims
  the plan put between them are not carried out. ``passing()`` takes these as done when they are reached.
  Where the plan has the shuttle down for a piece of work (``landed``: a Landing before it, no Levitating since), the
  leg to the module chosen says so, and the table sets it down there; it lifts it before its next move (plan D81).

``read(process)`` gives the ``ProcessGraph``; ``GraphWalk`` is one unit's way through it, by the spec's rules
(17.2): an edge is decided when its first process ends (an unguarded one true when it succeeded, a guarded one
by its guard); a process is reached when all its incoming edges are decided, and runs if at least one is true
(``Join`` Any, the rule where none is stated) or, where its ``Join`` is All, every one is, else it is skipped and its
outgoing edges are false. An Outcome guard is true when the first process reported that outcome among its
results (by its IRI or its name); a Condition the agents cannot evaluate yet, so it is false (never a guess that
lets a unit on). An edge with a Relation (plan D82) lets its two processes overlap: the agents do not overlap them, the
second waits for the first's end; an EndToEnd one says nothing of whether the second runs.

The reader is the agents' own (a reader per consumer, as the execution-model work decided); it reads the AAS's
JSON as a server holds it.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..units import passed
from .aas import at, children, meanings, resolve, semantic_ids, steps, submodel
from .bop import _required

STRUCTURES = "ProcessStructures"         # the Process AAS's submodel of its possible structures (plan D77)
STRUCTURE = "https://smartproductionlab.aau.dk/ProcessStructure/3/0"     # one of them, a collection in it
BEFORE = "ProcessStructure"             # the one graph as a submodel, before D77: not read
HANDLING = ("Occupying", "Releasing", "Transporting", "MoveToPosition", "Receiving", "Landing", "Levitating")
LANDING, LEVITATING = "Landing", "Levitating"
ALL, ANY = "All", "Any"
END_TO_END = "EndToEnd"                 # an edge that orders the ends of its processes, not whether the second runs
REJECTING, UNLOADING = ("Rejecting",), "Unloading"     # the unit's ends (plan D57), by capability
WAITING, SUCCEEDED, FAILED, SKIPPED = "waiting", "succeeded", "failed", "skipped"


@dataclass
class Process:
    id: str                                # its idShort in Processes
    capability: str                        # the required capability's IRI
    role: str = ""                         # the role it is bound to
    refines: str = ""                      # the product step it carries out (the step's path, "Steps/Step_0000")
    required: dict | None = None           # the required capability container a call for proposals carries
    join: str = ANY

    @property
    def name(self) -> str:
        return self.capability.rsplit("/", 1)[-1]

    @property
    def handling(self) -> bool:
        """Occupying, Releasing or a move: a condition of the next work, made true by the agents, not asked for."""
        return self.name in HANDLING


@dataclass
class Edge:
    first: str
    second: str
    outcome: str = ""                      # an Outcome guard: the outcome's IRI
    condition: str = ""                    # a Condition guard: the name of one of the Guards
    relation: str = ""                     # StartToStart or EndToEnd: the ends it orders; none: end to start


@dataclass
class ProcessGraph:
    name: str                              # the Process AAS's idShort
    processes: dict[str, Process]
    edges: list[Edge]
    roles: dict[str, str] = field(default_factory=dict)       # role -> the type AAS it is filled from

    def into(self, process: str) -> list[Edge]:
        return [e for e in self.edges if e.second == process]

    def out_of(self, process: str) -> list[Edge]:
        return [e for e in self.edges if e.first == process]

    def before(self, process: str) -> set[str]:
        """Every process that comes before this one, by any way through the graph."""
        found, left = set(), [process]
        while left:
            for e in self.into(left.pop()):
                if e.first not in found:
                    found.add(e.first)
                    left.append(e.first)
        return found

    def landed(self, process: str) -> bool:
        """Whether the plan has the unit's shuttle set down for this process: a Landing comes before it, with no
        Levitating between the two."""
        before = self.before(process)
        lifted = [p for p in before if self.processes[p].name == LEVITATING]
        return any(self.processes[p].name == LANDING and not any(p in self.before(up) for up in lifted) for p in before)


def structure(process: dict) -> dict | None:
    """The one structure of the Process AAS's ProcessStructures; None if the AAS has no graph at all (bindings only).
    A ``ValueError`` where it has one the agents cannot take: of the form before D77, none in it, or several (which of
    them a unit takes is not decided yet)."""
    found = submodel(process, STRUCTURES)
    name = (process.get("assetAdministrationShells") or [{}])[0].get("idShort", "")
    if found is None:
        if submodel(process, BEFORE) is not None:
            raise ValueError(f"{name}: its process graph is of the form before D77 ({BEFORE}); it has to be planned anew")
        return None
    structures = [e for e in children(found) if STRUCTURE in semantic_ids(e)]
    if len(structures) != 1:
        raise ValueError(f"{name}: {STRUCTURES} holds {len(structures)} structures; the agents take one")
    return structures[0]


def left_out(process: dict, product: dict) -> list[str]:
    """The product's steps no process of its Process AAS's graph carries out, by their names (a graph of one slice of
    the product has them: its units are done without these)."""
    graph = read(process, product)
    capabilities = {p.capability for p in graph.processes.values()} if graph else set()
    return [step.name for step in steps(product) if graph and not step.meaning & capabilities]


def _keys(reference: dict | None) -> list[str]:
    return [k["value"] for k in ((reference or {}).get("value") or reference or {}).get("keys") or []]


def _last(reference: dict | None) -> str:
    keys = _keys(reference)
    return keys[-1] if keys else ""


def read(process: dict, product: dict | None = None) -> ProcessGraph | None:
    """The process graph of a Process AAS (its environment), None if it has none. With ``product`` (the product's
    AAS environment), a process that refines a step calls for the step's own required capability (with the
    product's values), else for the one the process names."""
    found = structure(process)
    if found is None:
        return None
    roles = {r["idShort"]: _last(at(r, "Type")) for r in children(at(found, "Roles"))}
    processes = {}
    for element in children(at(found, "Processes")):
        container = at(element, "RequiredCapability")
        capability = next(iter(sorted(meanings(at(container, "Capability")))), "")
        binding = at(element, "Binding")
        refines = at(element, "Refines")
        step = None
        if refines is not None and product is not None:
            step = resolve([product], refines["value"])
        required = (_required(product, step, None) if step is not None else []) or [container]
        join = at(element, "Join")
        processes[element["idShort"]] = Process(
            element["idShort"], capability, _last(at(binding, "Resource")),
            "/".join(_keys(refines)[1:]) if refines is not None else "", required[0],
            ALL if join is not None and str(join.get("value")).lower() == "all" else ANY)
    edges = []
    for relation in children(at(found, "Precedes")):
        first, second = (relation[end]["keys"][-1]["value"] for end in ("first", "second"))
        if first not in processes or second not in processes:
            raise ValueError(f"{relation['idShort']}: joins {first} and {second}, not both processes of the graph")
        notes = {a["idShort"]: a for a in relation.get("annotations") or []}
        edges.append(Edge(first, second, _last(notes.get("Outcome")) if "Outcome" in notes else "",
                          _last(notes.get("Condition")) if "Condition" in notes else "",
                          str(notes["Relation"].get("value") or "") if "Relation" in notes else ""))
    name = (process.get("assetAdministrationShells") or [{}])[0].get("idShort", "")
    graph = ProcessGraph(name, processes, edges, roles)
    _acyclic(graph)
    return graph


def _acyclic(graph: ProcessGraph) -> None:
    left = {p: {e.first for e in graph.into(p)} for p in graph.processes}
    while left:
        free = [p for p, before in left.items() if not before]
        if not free:
            raise ValueError(f"the graph has a cycle through {sorted(left)}")
        for p in free:
            del left[p]
        for before in left.values():
            before.difference_update(free)


def reported(outputs: dict, outcome: str) -> bool:
    """Whether a process's results report ``outcome`` (by its IRI or its name; Passed and Failed also as the
    Boolean an inspection module reports, ``passed``)."""
    name = outcome.rsplit("/", 1)[-1]
    if name in ("Passed", "Failed") and (said := passed(outputs)) is not None:
        return said == (name == "Passed")
    return any(str(v) in (outcome, name) or str(v).rsplit("/", 1)[-1] == name for v in outputs.values())


@dataclass
class GraphWalk:
    """One unit's way through its process graph (see the module's description)."""
    graph: ProcessGraph
    state: dict[str, str] = field(default_factory=dict)          # process -> its state
    outputs: dict[str, dict] = field(default_factory=dict)       # process -> what it reported
    decided: dict[int, bool] = field(default_factory=dict)       # edge index -> true or false
    why: dict[int, str] = field(default_factory=dict)            # edge index -> why it is false, where not obvious

    def __post_init__(self):
        for p in self.graph.processes:
            self.state.setdefault(p, WAITING)
        self._settle()

    # What can run -------------------------------------------------------------------------------------

    def _reached(self) -> list[Process]:
        """The waiting processes whose incoming edges are all decided and that run (not skipped)."""
        return [self.graph.processes[p] for p, s in self.state.items() if s == WAITING and self._runs(p) is True]

    def ready(self) -> list[Process]:
        """The work that may be asked for now (product steps and other work, not handling)."""
        return [p for p in self._reached() if not p.handling]

    def passing(self) -> list[Process]:
        """The handling reached, taken as done: the agent makes it true when the next work is asked for (moves,
        claims) or at the end (the unit released). Repeated until nothing more is reached."""
        found = []
        while True:
            new = [p for p in self._reached() if p.handling]
            if not new:
                return found
            for p in new:
                self.complete(p.id)
            found += new

    def complete(self, process: str, outputs: dict | None = None) -> None:
        """A process succeeded, with what it reported; its outgoing edges are decided."""
        if process not in self.graph.processes:
            process = self.refining(process) or process
        if process not in self.graph.processes:
            raise KeyError(f"no process {process} in the graph {self.graph.name}")
        self.state[process] = SUCCEEDED
        self.outputs[process] = dict(outputs or {})
        self._decide(process)
        self._settle()

    def fail(self, process: str) -> None:
        """A process failed: the unit fails, no edge is decided (17.6)."""
        self.state[process] = FAILED

    def refining(self, step: str) -> str | None:
        """The process that refines the product step whose path ends with ``step``."""
        return next((p.id for p in self.graph.processes.values() if p.refines and
                     (p.refines == step or p.refines.endswith("/" + step))), None)

    @property
    def ended(self) -> bool:
        """Every process ended (succeeded or skipped), or one failed."""
        return FAILED in self.state.values() or all(s in (SUCCEEDED, SKIPPED) for s in self.state.values())

    @property
    def failed(self) -> bool:
        return FAILED in self.state.values()

    @property
    def finished(self) -> bool:
        """Ended at one of the unit's ends (plan D57): rejected (a Rejecting ran), or every product step
        carried out and, where the graph unloads the unit, unloaded."""
        if not self.ended or self.failed:
            return False
        ran = {p.name for p in self.graph.processes.values() if self.state[p.id] == SUCCEEDED}
        if ran & set(REJECTING):
            return True
        steps = [p for p in self.graph.processes.values() if p.refines]
        unloads = any(p.name == UNLOADING for p in self.graph.processes.values())
        return all(self.state[p.id] == SUCCEEDED for p in steps) and (UNLOADING in ran or not unloads)

    @property
    def skipped(self) -> list[str]:
        return [p for p, s in self.state.items() if s == SKIPPED]

    # Looking ahead ----------------------------------------------------------------------------------------

    def frontier(self, horizon: int = 3) -> list[Process]:
        """The work reachable within ``horizon`` more rounds beyond the ready set, every guard taken as the plan
        expects (true)."""
        ahead = GraphWalk(self.graph, dict(self.state), dict(self.outputs), dict(self.decided), dict(self.why))
        found: list[Process] = []
        for _ in range(horizon):
            ahead.passing()
            for p in ahead.ready():
                ahead._expect(p.id)
            ahead.passing()
            found += [p for p in ahead.ready() if p not in found]
        return found

    def remaining(self) -> float:
        """The expected work left (no durations in the graph yet: counted as 0)."""
        return 0.0

    def _expect(self, process: str) -> None:
        self.state[process] = SUCCEEDED
        for i, e in enumerate(self.graph.edges):
            if e.first == process:
                self.decided[i] = True
        self._settle()

    # The rules (spec 17.2) -----------------------------------------------------------------------------------

    def _decide(self, process: str) -> None:
        outputs = self.outputs.get(process, {})
        for i, e in enumerate(self.graph.edges):
            if e.first != process:
                continue
            if e.outcome:
                self.decided[i] = reported(outputs, e.outcome)
                if not self.decided[i]:
                    self.why[i] = f"{process} did not report {e.outcome.rsplit('/', 1)[-1]}"
            elif e.condition:
                self.decided[i] = False
                self.why[i] = f"the condition {e.condition} is not evaluated by the agents yet"
            else:
                self.decided[i] = True

    def _runs(self, process: str) -> bool | None:
        """Whether a waiting process runs: None while an incoming edge is undecided."""
        incoming = [i for i, e in enumerate(self.graph.edges) if e.second == process]
        if not incoming:
            return True
        if any(i not in self.decided for i in incoming):
            return None
        values = [self.decided[i] for i in incoming if self.graph.edges[i].relation != END_TO_END]
        if not values:
            return True
        return all(values) if self.graph.processes[process].join == ALL else any(values)

    def _settle(self) -> None:
        """Skip every reached process that does not run, its outgoing edges false (dead-path elimination)."""
        while True:
            skipped = [p for p, s in self.state.items() if s == WAITING and self._runs(p) is False]
            if not skipped:
                return
            for p in skipped:
                self.state[p] = SKIPPED
                for i, e in enumerate(self.graph.edges):
                    if e.first == p:
                        self.decided[i] = False
