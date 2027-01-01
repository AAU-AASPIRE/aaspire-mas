"""The transport agent's table in this process: planar-controller's windowed planner (``planar.windowed``) on its
simulated driver or on Planar Motor's PMC (``planar.pmc_driver``). An optional link to planar-controller:
imported only when a line runs with the table in the loop (the side-by-side workspace has it installed);
the controller's OPC UA interface is the way for a deployed line.

Times: the agents' clock in, the table's own (seconds since ``start``) inside; a dock's booked start is
the earliest its visit may begin on the table.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import sys


def _find_planar() -> None:
    """planar-controller's package: importable already, or in ``deps/planar-controller``, beside this
    repository (``../planar-controller``), or where ``PLANAR_CONTROLLER`` says (repository-dependencies.md,
    rule 4)."""
    try:
        import planar  # noqa: F401
        return
    except ImportError:
        pass
    root = Path(__file__).resolve().parents[2]
    for where in (root / "deps" / "planar-controller", root.parent / "planar-controller",
                  Path(os.environ.get("PLANAR_CONTROLLER", "/nonexistent"))):
        if (where / "planar" / "planned.py").is_file():
            sys.path.insert(0, str(where))
            return


_find_planar()
try:
    from planar.planned import Planner, Request, Reservations, RouteGraph, Timing, Visit
    from planar.autolayout import ready_places
    from planar.coordinator import Pose
    from planar.windowed import WindowedTable
except ImportError as e:                                       # pragma: no cover (planar-controller not there)
    raise ImportError("the planar table in this process needs planar-controller (its planar package): in "
                      "deps/planar-controller, beside aaspire-mas, or where PLANAR_CONTROLLER says") from e

IDLE = (math.inf,)                    # a shuttle carrying no unit: below every unit
WAIT = "wait"                         # a leg to a waiting place (a buffer), off the docks' way
NO_WAY_S = 3.0                        # a shuttle found no way for this long: the ones waiting on docks step aside
HELD_S = 1.0                          # sent to a dock with no route there this long: held up (``held_up``)
LAY_OUT_S = 20.0                      # stopped for a new route layout this long at most
LANDINGS = 3                          # a shuttle that fails to land or levitate so often in a row: out of service
OUT_AFTER_S = 3.0                     # a shuttle in a fault (not an obstacle stop) this long: out of service


class CoordinatedTablePort:
    """``TablePort`` that only sequences the shuttles: the agents decide who goes where and in which order
    (their bookings); the paths, collision-free, and the turns come from planar-controller's windowed space-time
    search (``planar.windowed``), on a free route layout (every slot a place; planar-controller's all are).

    Each shuttle, carrying a unit, goes through the docks of its legs in order:

    * to its next **dock** when that is free and it is the next there: of the shuttles whose
      next dock that is, the one with the earliest booked start (then the higher priority);
    * else into that dock's **queue**, the free place nearest the dock (closer than where it is);
    * else, the next one for a dock without a queue, to the dock's **ready place** (``planar.autolayout.
      ready_places``: beside the dock, turned as the dock wants, in nobody's way), so that it is in the dock about two
      seconds after the one before it sets off; the dock free on its way there, straight in;
    * else it waits where it is;
    * on the dock, it is set down on the table first where its leg asks for it (``set_down``: the unit's process graph
      lands it there), and lifted again before it is sent anywhere;
    * docked, it is held (pinned) for the module's step: until the product agent's go (``hold``), or for
      the leg's time (the Infeed's loading, the Outfeed's unloading);
    * its legs done, home: into the end dock's queue (the Infeed's), the free place nearest its dock,
      moving up as places ahead free, never past another.

    The times it gives back are estimates from the route graph (``travel``), with slack: nothing is held
    to them. The slack is ``slack`` times the route graph's time and ``slack_s`` more: live (7 Dec) a move with
    nothing in its way took 1.16 to 1.31 times the route graph's time, so no seconds are added (1.0 s before:
    the units' bookings 1.0 to 1.4 s too late). A wait for a dock is no travel: the module's busy window,
    widened by its changeover, holds it. Events: (time, shuttle, what, dock).
    """

    def __init__(self, layout, route_spec, driver, end: str = "Infeed", slack: float = 1.3, slack_s: float = 0.0,
                 speed: float = 0.5, accel: float = 2.0, stable_s: float = 0.5, turn_speed: float = 3.0, turn_accel: float = 10.0,
                 travel_time: str | None = None, parameters: dict[str, float] | None = None):
        self.graph = RouteGraph(layout, route_spec)
        self.driver = driver = _OneRead(driver)          # (the planner's and its executor's reads too)
        self.simulated = hasattr(driver, "advance")
        self.end = end
        self.slack, self.slack_s = slack, slack_s
        # How the shuttles move (the table's AAS: Speed, Acceleration, TurnSpeed, TurnAcceleration), for the route
        # graph's times and the planner's; a leg's time quoted by ``travel_time`` (the AAS's TravelTime, a formula
        # over Route and ``parameters``), else the route graph's time times its slack and ``slack_s`` more.
        self.timing = Timing(speed=speed, accel=accel, turn_speed=turn_speed, turn_accel=turn_accel)
        self.travel_time, self.parameters = travel_time, dict(parameters or {})
        self.factors: dict[tuple[str, str], float] = {}   # (from, to) dock: learned, used for ``slack`` there
        self._route_legs: list[dict] | None = None
        self._now = 0.0
        self.coord = WindowedTable(self.graph, driver, timing=self.timing, stable_s=stable_s)
        self.coord.priority = lambda x: (self._due(x), self.priority[x], x)    # the port's own order
        self.shuttles = sorted(driver.read())
        self.t0 = 0.0
        self.events: list[tuple] = []
        self.replans = 0                       # (the live window shows it: here, moves sent)
        self.legs: dict[int, list] = {x: [] for x in self.shuttles}
        self.priority: dict[int, tuple] = {x: IDLE for x in self.shuttles}
        self.at: dict[int, str | None] = {}
        self.moving: dict[int, str] = {}       # shuttle: the place it was sent to
        self.docked: dict[int, tuple] = {}     # shuttle: (since when, the leg) it is docked for
        self.landing: set[int] = set()         # to be set down at the dock of their leg (``set_down``)
        self.unlanded: dict[int, int] = {}     # how often a landing or a lift of this shuttle has failed in a row
        self.retry_at: dict[int, float] = {}   # a move refused (a fault cleared): not sent again before
        self.waited = {x: 0.0 for x in self.shuttles}    # s standing with docks still to go (not at one)
        self.blocking = {x: 0.0 for x in self.shuttles}  # of it, s standing on a dock (others kept out)
        self._held_since: dict[int, float] = {}          # sent to a dock, with no route there since
        self._no_way_since: dict[int, float] = {}        # sent anywhere, with no route there since
        self._last_t = 0.0
        self.out: set[int] = set()             # shuttles out of service (switched off, a fault not cleared)
        self.serving: set[int] = set()         # on their way to the place for service (``serve``)
        self.resting: dict[int, float] = {}    # back in service: not moved at all until then (the person's hands)
        self._faulted: dict[int, float] = {}   # since when a shuttle reads in a fault
        self.blocks: dict[int, list[str]] = {}  # the docks a shuttle out of service blocks (it stands on them)
        self.buffers = self._waiting_places()  # name: (x, y) m
        self.ready = self._ready_places()      # dock: where the next shuttle for it waits, turned as the dock wants
        self.new: RouteGraph | None = None     # another route layout, taken as soon as the shuttles stand (``lay_out``)
        self._halted: float | None = None      # since when they are stopped for it
        self.aborted = False                   # the line aborted: nobody is sent on (``abort``, ``resume``)
        self.gone: set[int] = set()            # its product agent said go
        self.waiting: dict[int, bool] = {}     # at a waiting place, said so (a leg to ``wait``)
        self._times = None
        self.table = self                      # what the live window reads (events, replans, log)
        self._coord_seen = 0                   # the planner's own events passed on so far
        self._missed: list[tuple] = []         # what a tick that failed had seen: told by the next
        self.timelines, self.executor = {}, _NoTracks()

    @property
    def service(self) -> str | None:
        """The place where a person takes a shuttle off the table and puts it back (the route layout's)."""
        return getattr(self.graph, "service", None)

    def _waiting_places(self) -> dict[str, tuple[float, float]]:
        g = self.graph
        lay = getattr(g, "routing", g.layout)       # the xbot-sized slots (the graph's cells may be finer)
        fine_of = getattr(g, "_fine_of", lambda c: frozenset([c]))
        if getattr(g, "buffers", None):              # the layout's own (free mode: every slot is a place)
            cells = [lay.cell_at(g.places[b].x, g.places[b].y) for b in g.buffers]
        else:                                        # the slots of no place (not the ones left unused)
            owned = {c for p in g.places.values() if p.kind != "spot" for c in p.cells}
            unused = getattr(g, "unused_cells", frozenset())
            cells = sorted(c for c in lay.cells if not fine_of(c) & owned and not fine_of(c) & unused)
            if self.service is not None:             # kept free for a shuttle to be taken off
                cells = [c for c in cells if c != lay.cell_at(g.places[self.service].x, g.places[self.service].y)]
        return {f"B:{c[0]},{c[1]}": tuple(v * 1.0 for v in lay.center(c)) for c in cells}

    def _ready_places(self) -> dict[str, str]:
        at = self.graph.places
        return {dock: self._where(at[p].x, at[p].y) for dock, p in ready_places(self.graph).items()}

    # another route layout ------------------------------------------------------------------------------

    def lay_out(self, spec: dict) -> None:
        """The docks stand elsewhere now (a module moved round the table, a new one): this route layout from as
        soon as the table can take it. The steps under way go on; once no shuttle is held at a dock that is not there
        any more, every shuttle stops at the end of its move, one standing where the new layout has no place moves to
        one, and all go on in the new layout (``laid out``). Not possible within ``LAY_OUT_S``: the table goes on as it
        was (``layout refused``). LineError if the layout is not one for this table."""
        self.new = RouteGraph(self.graph.routing, spec)

    def _lay_out(self, t) -> bool:
        """The change to the new layout, a step each tick: whether the table stands still for it now."""
        new = self.new
        if self._halted is None:
            for x in self.docked:
                here, there = self.graph.places.get(self.at.get(x)), new.places.get(self.at.get(x))
                if here is None or there is None or math.dist((here.x, here.y), (there.x, there.y)) > 0.001:
                    return False                              # its step first
            for x in list(self.moving):
                self._cancel(x)
            self.coord.halt(t)
            self._halted = t
            return True
        if t - self._halted > LAY_OUT_S:
            self.new = self._halted = None
            self.events.append((t, 0, "layout refused", "the shuttles do not come to stand on places of it"))
            return False
        if self.moving or not self.coord.still:
            return True
        readings, taken = self.driver.read(), set()
        off = []
        for x, r in readings.items():
            place = new.place_at(r.x, r.y)
            if place is None and r.state != "off":
                off.append(x)
            elif place is not None:
                taken |= new.places[place].cells
        for x in off:                                         # to the nearest place of both layouts
            if x in self.out or x in self.resting or t < self.retry_at.get(x, 0.0):
                continue
            r = readings[x]
            both = [p for p in self.graph.places.values() if p.kind in ("slot", "lane")
                    and (n := new.place_at(p.x, p.y)) is not None and new.places[n].kind in ("slot", "lane")
                    and not new.places[n].cells & taken]
            if both:
                to = min(both, key=lambda p: (math.hypot(p.x - r.x, p.y - r.y), p.name))
                taken |= new.places[new.place_at(to.x, to.y)].cells
                self._send(x, to.name, None, t)
        if not off:
            self._take(new, t)
            return False
        return True

    def _take(self, new, t) -> None:
        """The new layout from now on; what was learned of a dock that moved is forgotten."""
        old, self.new, self._halted = self.graph, None, None
        self.coord.lay_out(new)
        where = lambda g, s: (g.places[g.docks[s].place].x, g.places[g.docks[s].place].y)       # noqa: E731
        moved = {s for s in {*old.docks, *new.docks} if s not in old.docks or s not in new.docks
                 or math.dist(where(old, s), where(new, s)) > 0.001}
        self.graph = new
        self.buffers = self._waiting_places()                 # (the new layout's)
        self.ready = self._ready_places()
        self.factors = {k: f for k, f in self.factors.items() if not moved & set(k)}
        self._route_legs = self._times = None
        self._held_since.clear()
        self._no_way_since.clear()
        if self.service is None:
            self.serving.clear()
        for x, r in self.driver.read().items():
            if x not in self.out:
                self.at[x] = self._where(r.x, r.y)
        self.events.append((t, 0, "laid out", ", ".join(sorted(moved))))

    # an abort ------------------------------------------------------------------------------------------

    def abort(self, now: float) -> None:
        """The line aborted: no shuttle is sent anywhere any more, and each that moves stops at the end of its move
        in flight (one straight piece of its way: there it stands on a place, from where it can go on; the
        emergency stop is what stops it at once). It stays so until ``resume``."""
        self.aborted = True
        self._stand(now - self.t0)

    def _stand(self, t: float) -> None:
        for x in list(self.moving):
            self._cancel(x)
        self.coord.halt(t)

    @property
    def still(self) -> bool:
        """No shuttle moves."""
        return not self.moving and self.coord.still

    def resume(self, now: float) -> str | None:
        """After an abort: shuttles are sent on again, from where they stand; None, or why not yet."""
        if not self.aborted:
            return None
        if not self.still:
            return "shuttles are still moving"
        for x, r in self.driver.read().items():
            if x in self.at and x not in self.out and x not in self.docked:
                self.at[x] = self._where(r.x, r.y)
        self.aborted, self._halted = False, None     # (a new route layout under way: from its start again)
        return None

    # the port ------------------------------------------------------------------------------------------

    def start(self, now: float) -> None:
        if self.coord.connected:                   # the transport agent restarted: the table goes on as it is
            return
        self.t0 = now
        error = self.coord.connect(self.shuttles)
        if getattr(error, "value", error):
            raise RuntimeError(f"the table did not connect: {error}")
        readings = self.driver.read()
        for x in self.shuttles:
            self.at[x] = self._where(readings[x].x, readings[x].y)

    def submit(self, shuttle, priority, legs, end, now):
        if shuttle in self.out:
            return []
        self.priority[shuttle] = tuple(priority)
        self.legs[shuttle] = [list(leg) for leg in legs]
        self.waiting[shuttle] = False
        if shuttle in self.docked and legs and self.docked[shuttle][1][1] == legs[0][1]:
            self.docked.pop(shuttle)               # it stands there already (its unit's agent restarted, say): not
            self.gone.discard(shuttle)             # left, arrived again (leaving would take the new leg off, too)
        return self._schedule(shuttle, now - self.t0)

    def set_down(self, shuttle, landed) -> None:
        """Whether this shuttle is set down on the table at the dock of its next leg, before it counts as arrived."""
        (self.landing.add if landed else self.landing.discard)(shuttle)

    def reroute(self, shuttle, legs, end, now):
        if shuttle in self.out:                    # it cannot move: it goes nowhere (a person takes it off)
            return []
        self.legs[shuttle] = [list(leg) for leg in legs]
        self.waiting[shuttle] = False
        if shuttle in self.docked:                 # held at a dock: let go (abandoned, unless it was told go:
            # its unit done there, released at the Outfeed say)
            self._leave(shuttle, now - self.t0, abandoned=shuttle not in self.gone)
        return self._schedule(shuttle, now - self.t0)

    def go(self, shuttle, now):
        if shuttle in self.docked:                 # (not docked: nothing to leave, and kept it would let it go
            self.gone.add(shuttle)                 # at once from the next dock it is held at)
        self.events.append((now - self.t0, shuttle, "go", ""))

    def idle(self, shuttle) -> bool:
        if shuttle in self.out or self.legs[shuttle] or shuttle in self.moving or shuttle in self.docked:
            return False
        return self.at.get(shuttle) in self._chain(self.end)

    def held_up(self, shuttle) -> str | None:
        """The dock a shuttle is sent to but waits to get into, with no route there for ``HELD_S`` (its
        dock taken, no place free in its queue), else None. (Not on its way to the Infeed: to be loaded.)"""
        since = self._held_since.get(shuttle)
        if since is None or self._now - since < HELD_S or not self.legs[shuttle]:
            return None
        return self.legs[shuttle][0][1]

    def travel_from(self, shuttle) -> dict[str, float]:
        """{dock: s} from where the shuttle is now to each dock, routed alone as ``travel`` (with
        its slack): for a unit choosing again on the way, whose travel from its last dock would be wrong
        (on a one-way ring, a dock just passed is behind it: against the ring, or round)."""
        g = self.graph
        r = self.driver.read().get(shuttle)
        if r is None:
            return {}
        here = min(g.places.values(), key=lambda p: math.hypot(p.x - r.x, p.y - r.y)).name
        planner, found = Planner(g, timing=self.timing), {}
        for b in g.docks:
            alone = self._alone(planner, here, math.degrees(r.rz), b)
            if alone is not None:
                found[b] = round(self.quoted(alone[0], self.slack), 3)
        return found

    def _alone(self, planner, start: str, rz: float, dock: str) -> tuple[float, float] | None:
        """(s, m) from a place, turned ``rz`` (deg), into a dock with nothing in its way; None: no way."""
        g = self.graph
        if g.travel(start, g.docks[dock].place, dock=dock) == math.inf:
            return None
        route = planner.route(Request(0, 0, start, rz, [Visit(dock, 0.0, hold=False)]), Reservations())
        if route is None:
            return None
        way = lambda s: math.dist((g.places[s.frm].x, g.places[s.frm].y), (g.places[s.to].x, g.places[s.to].y))  # noqa: E731
        return next(s.t0 for s in route.steps if s.kind == "dwell"), sum(way(s) for s in route.steps if s.kind == "move")

    def settling(self, shuttle) -> bool:
        """Nothing left to do, moving up the end dock's queue (home)."""
        return (shuttle not in self.out and not self.legs[shuttle] and shuttle in self.moving
                and self.moving[shuttle] in self._chain(self.end))

    def swappable(self, shuttle) -> int | None:
        """Standing still in the end dock's queue (not on its dock), to be loaded there next: empty, so
        one such shuttle is as good as another for a unit. Its place in the queue (1: next to the dock), or
        None."""
        if shuttle in self.out or shuttle in self.docked or not self.legs[shuttle]:
            return None
        if self.legs[shuttle][0][1] != self.end:
            return None
        r = self.driver.read().get(shuttle)
        place = self.graph.place_at(r.x, r.y) if r is not None else None
        chain = self._chain(self.end)
        if place not in chain[1:]:
            return None
        p = self.graph.places[place]
        track = self.coord.executor.tracks.get(shuttle)
        if math.hypot(r.x - p.x, r.y - p.y) >= 0.002 or (track is not None and track.running):
            return None
        return chain.index(place)

    def swap(self, a, b) -> None:
        """Two swappable shuttles' units exchanged (their legs and priorities): each sent on afresh."""
        for d in (self.legs, self.priority, self.waiting):
            d[a], d[b] = d[b], d[a]
        for held in (self.gone, self.landing):
            ga, gb = a in held, b in held
            for x, g in ((a, gb), (b, ga)):
                (held.add if g else held.discard)(x)
        for x in (a, b):
            if x in self.moving:
                self._cancel(x)

    def queue_rank(self, shuttle) -> int:
        """Its place in the end dock's chain (0: the dock); moving up it, the place it is going to."""
        chain = self._chain(self.end)
        place = self.moving.get(shuttle) or self.at.get(shuttle)
        return chain.index(place) if place in chain else 99

    def quoted(self, route: float, factor: float) -> float:
        """A leg's expected time from the route graph's (``route``, s) and its slack's ``factor`` (learned between
        two docks, else ``slack``): the table's formula (``travel_time``, its AAS's TravelTime, with Route,
        TravelSlack the factor and TravelOverhead ``slack_s``), else route x factor + ``slack_s``."""
        if self.travel_time:
            from modgen.timing import evaluate
            values = {**self.parameters, "Route": route, "TravelSlack": factor, "TravelOverhead": self.slack_s}
            try:
                return max(0.0, evaluate(self.travel_time, values))
            except (KeyError, ValueError, ZeroDivisionError, SyntaxError):
                pass
        return route * factor + self.slack_s

    def factor(self, a: str | None, b: str) -> float:
        """The slack's factor from dock ``a`` to ``b``: learned there (``factors``, the transport agent's),
        else ``slack``."""
        return self.factors.get((a, b), self.slack) if a is not None else self.slack

    def route_seconds(self) -> dict[tuple[str, str], float]:
        """The route graph's own times between the docks (no slack): each way routed alone, once."""
        if self._route_legs is None:
            g, planner, found = self.graph, Planner(self.graph, timing=self.timing), []
            pose = lambda st: [g.places[st.place].x * 1000, g.places[st.place].y * 1000, st.rz or 0.0]     # noqa: E731
            for a, sa in g.docks.items():
                for b, sb in g.docks.items():
                    alone = self._alone(planner, sa.place, sa.rz or 0.0, b) if a != b else None
                    if alone is not None:                 # (no way there: the Infeed, only from the Outfeed)
                        found.append({"from": pose(sa), "to": pose(sb), "seconds": round(alone[0], 3),
                                      "mm": round(1000 * alone[1], 1), "fromDock": a, "toDock": b})
            self._route_legs = found
        return {(leg["fromDock"], leg["toDock"]): leg["seconds"] for leg in self._route_legs}

    def pose(self, shuttle: int) -> tuple[float, float, float] | None:
        """Where it stands: x, y (mm) and rz (degrees), as a dock's pose is given."""
        r = self.driver.read().get(shuttle)
        return None if r is None else (r.x * 1000.0, r.y * 1000.0, math.degrees(r.rz))

    def travel(self) -> list[dict]:
        """The route graph's travel times between the docks, with the same slack as the times given back:
        the units book with them, and a booking a little late is better than one the table cannot keep."""
        self.route_seconds()
        found = [dict(leg) for leg in self._route_legs]
        for leg in found:
            f = self.factor(leg["fromDock"], leg["toDock"])
            leg["seconds"] = round(self.quoted(leg["seconds"], f), 3)
        return found

    def replan(self, now, dropped=None):          # (the record wraps it; nothing to plan here)
        pass

    # sequencing ------------------------------------------------------------------------------------

    def tick(self, now: float) -> list[tuple]:
        t = self._now = now - self.t0
        seen = len(self.events)
        dt, self._last_t = t - self._last_t, t
        docks = {st.place for st in self.graph.docks.values()}
        for x in self.shuttles:
            if self.legs[x] and x not in self.moving and x not in self.docked:
                self.waited[x] += dt
                if self.at.get(x) in docks:
                    self.blocking[x] += dt
        if self.simulated:
            self.driver.advance(t)
        self.driver.hold()                             # the table read once for the whole tick
        missed, self._missed = self._missed, []
        try:
            return missed + self._tick(t, seen)
        except Exception:                              # what it saw until then is told by the next one
            self._missed = missed + self._said(t, seen)
            raise
        finally:
            self.driver.release()

    def _said(self, t: float, seen: int) -> list[tuple]:
        """The events since ``seen``, in the agent's time."""
        return [((when if when is not None else t) + self.t0, x, what, d) for when, x, what, d in self.events[seen:]]

    def _tick(self, t: float, seen: int) -> list[tuple]:
        self.coord.tick(t)
        self._from_coord()
        for x in self.shuttles:
            dock = self.legs[x][0][1] if self.legs[x] else None
            to_dock = dock not in (None, self.end, WAIT) and x not in self.docked and x not in self.out
            # sent there with no route (its dock taken), or not sent at all: no place free in its queue
            unrouted = x in self.moving and not self.coord.way(x)
            if unrouted:
                self._no_way_since.setdefault(x, t)
            else:
                self._no_way_since.pop(x, None)
            unsent = x not in self.moving and self.at.get(x) not in self._chain(dock or "")
            if to_dock and (unrouted or unsent):
                self._held_since.setdefault(x, t)
            else:
                self._held_since.pop(x, None)
        self._out_of_service(t)
        for x in [x for x, until in self.resting.items() if until <= t]:
            del self.resting[x]
            self.coord.pin(x, x in self.out)
        if self.aborted:                               # everybody stands; a new route layout waits, too
            return self._said(t, seen)
        if self.new is not None and self._lay_out(t):  # standing still for a new route layout: nobody sent on
            for x in list(self.docked):                # (a step that ends meanwhile, ends)
                self._dwell(x, t)
            return self._said(t, seen)
        there = self.driver.read()
        for x in sorted(self.shuttles, key=lambda s: (self._due(s), self.priority[s], s)):
            if x in self.moving and self._dock_is_free_now(x):
                self._cancel(x)
            if x in self.moving or x in self.out or x in self.resting or x not in there:
                continue
            if x in self.docked:
                self._dwell(x, t)
                continue
            if self.legs[x]:
                self._onwards(x, t)
                if x not in self.moving and x not in self.docked:   # (not one that has just docked)
                    self._out_of_the_way(x, t)
            elif x in self.serving:
                self._to_service(x, t)
            else:
                self._home(x, t)
        return self._said(t, seen)

    def _from_coord(self):
        """The planner's and its executor's troubles passed on as the port's events (into the record and the
        trace): a motion the PMC refused or stopped, a fault, a goal with no route (``unrouted``: not the
        port's ``blocked``, which is a dock blocked)."""
        found = self.coord.events
        for when, x, what, detail in found[self._coord_seen:]:
            if what in ("refused", "fault", "stopped", "blocked"):
                self.events.append((when, x, "unrouted" if what == "blocked" else what, f"table: {detail}"))
        self._coord_seen = len(found)

    def _out_of_service(self, t):
        """A shuttle switched off (an accident), no longer read (lifted off the table), or in a fault that stays
        (not an obstacle stop, which is cleared): out of service, its legs dropped (its unit is told: ``out``),
        the others go on without it."""
        there = self.driver.read()
        for x in self.shuttles:
            if x in self.out:
                if x not in there and self.at[x] == self.service:      # taken off there: free for the next one
                    self.at[x] = f"lost:{x}"
                continue
            r = there.get(x)
            stuck = self.unlanded.get(x, 0) >= LANDINGS          # it does not land, or does not lift off
            bad = stuck or r is None or r.state == "off" or (r.state == "fault" and "OBSTACLE" not in r.detail)
            if not bad:
                self._faulted.pop(x, None)
                continue
            since = self._faulted.setdefault(x, t)
            if stuck or (r is not None and r.state == "off") or t - since > OUT_AFTER_S:
                self.out.add(x)
                self.serving.discard(x)
                self.moving.pop(x, None)
                self.coord.cancel(x)                        # (back in service, it does not go on there)
                self.docked.pop(x, None)
                self.legs[x] = []
                self.at[x] = (self._where(r.x, r.y) if r is not None else None) or f"lost:{x}"
                self.events.append((t, x, "out", "not detected on the table" if r is None else
                                    "does not land or levitate" if stuck else r.detail or r.state))
                for name, st in self.graph.docks.items():
                    if self.at[x] == st.place:              # on a dock: that dock blocked
                        self.events.append((t, x, "blocked", name))
                        self.blocks.setdefault(x, []).append(name)

    def serve(self, shuttle: int) -> None:
        """This shuttle, which carries nothing, to the place for service as soon as that is free: there it is out of
        service (``served``), until ``back``."""
        self.serving.add(shuttle)

    def unserve(self, shuttle: int) -> None:
        """Not to the place for service after all: home."""
        self.serving.discard(shuttle)
        if shuttle in self.moving and not self.legs[shuttle]:
            self._cancel(shuttle)

    def _to_service(self, x, t) -> None:
        """On its way to the place for service; while another stands there it waits as one with nothing to do."""
        if self.at.get(x) == self.service:
            self.serving.discard(x)
            self.out.add(x)
            self.coord.pin(x, True)
            self.events.append((t, x, "served", self.service))
        elif self._taken(self.service, x):
            self._home(x, t)
        else:
            self._send(x, self.service, None, t)

    def back(self, shuttle: int, now: float, hands_off: float = 0.0) -> tuple[str | None, list[str]]:
        """A shuttle out of service back in service (a person cleared it: switched on again, or put back on
        the table): the PMC asked to recover it; read fine, it takes legs again and the docks it blocked
        are free. It does not move for ``hands_off`` seconds, not even home. (Why not, the docks freed.)"""
        if shuttle not in self.out:
            return f"shuttle {shuttle} is not out of service", []
        if shuttle not in self.driver.read():
            return f"shuttle {shuttle} is not detected on the table (put it back on first)", []
        recover = getattr(self.driver, "recover", None)
        if recover is not None:
            recover([shuttle])
        r = self.driver.read().get(shuttle)
        if r is None:
            return f"shuttle {shuttle} is not detected on the table (put it back on first)", []
        if r.state == "off" or (r.state == "fault" and "OBSTACLE" not in r.detail):
            return f"shuttle {shuttle} still reads {r.state} ({r.detail or 'no detail'})", []
        self.out.discard(shuttle)
        self.unlanded.pop(shuttle, None)
        self._faulted.pop(shuttle, None)
        self.coord.pin(shuttle, hands_off > 0)     # (held at the dock it went out on: free to move again)
        if hands_off > 0:
            self.resting[shuttle] = now - self.t0 + hands_off
        self.at[shuttle] = self._where(r.x, r.y) or f"lost:{shuttle}"
        return None, self.blocks.pop(shuttle, [])

    def cleared(self, shuttle: int, now: float, hands_off: float = 0.0) -> str | None:
        """A person took off what stood on this shuttle, which waits at a waiting place: home, after ``hands_off``
        seconds in which it does not move at all; None, or why not. One that was to go to a place and has found no
        way there stands, too: it goes there no more."""
        if shuttle in self.moving:
            track = self.coord.executor.tracks.get(shuttle)
            if self.coord.way(shuttle) or (track is not None and track.running):
                return f"shuttle {shuttle} still moves: clear it once it stands"
            self._cancel(shuttle)
        self.legs[shuttle], self.waiting[shuttle] = [], False
        if hands_off > 0:
            self.resting[shuttle] = now - self.t0 + hands_off
            self.coord.pin(shuttle, True)
        return None

    def _chain(self, dock: str) -> list[str]:
        st = self.graph.docks.get(dock)
        return [] if st is None else [st.place, *st.queue]

    def _taken(self, place: str, but: int | None = None) -> bool:
        return any(p == place for x, p in self.moving.items() if x != but) or \
            any(p == place for x, p in self.at.items() if x != but and x not in self.moving)

    def _cancel(self, x):
        """It goes there no more: it stands where its move in flight ends."""
        self.coord.cancel(x)
        self.moving.pop(x, None)
        self.at[x] = self._stands(x)

    def _stands(self, x) -> str | None:
        """The place it stands on, if any (none: between two, or no longer read)."""
        r = self.driver.read().get(x)
        return self._where(r.x, r.y) if r is not None else None

    def _due(self, x) -> float:
        return self.legs[x][0][2] if self.legs[x] else math.inf

    def _onwards(self, x, t):
        key, dock, earliest, duration, hold = self.legs[x][0]
        if dock == WAIT:
            self._wait_off(x, t)
            return
        chain = self._chain(dock)
        if not chain:                              # no such dock (any more): its unit chooses again
            return
        place, here = chain[0], self.at.get(x)     # the dock's own place
        if here == place:
            if not self._at_height(x, x in self.landing, t):
                return                             # (arrived once it is set down, or up)
            self.docked[x] = (t, tuple(self.legs[x][0]))
            self.coord.pin(x, True)
            self.events.append((t, x, "arrived", dock))
            return
        rz, first = self.graph.docks[dock].rz, self._first_for(dock) == x
        if first and not self._taken(place, x):
            self._send(x, place, rz, t)
            return
        place = self._up_to(chain, here, x, first=1)    # into the queue (not the dock: not its turn)
        if place is not None:
            self._send(x, place, rz, t)
        elif first and dock in self.ready and here != self.ready[dock] and self._clear(self.ready[dock], x):
            self._send(x, self.ready[dock], rz, t, turned=True)

    def _first_for(self, dock: str) -> int:
        """Of the shuttles whose next dock this is, the one that is next in its dock."""
        chain = self._chain(dock)
        nexts = [s for s in self.shuttles if s not in self.docked and s not in self.out and self.legs[s]
                 and self.legs[s][0][1] == dock]
        # of the ones standing in its queue only the front one: any other would have to pass it (two units booked for
        # the same moment: which of them is first is not told the same everywhere, and both waited for ever)
        lined = [s for s in nexts if self.at.get(s) in chain[1:]]
        front = min(lined, key=lambda s: chain.index(self.at[s]), default=None)
        return min((s for s in nexts if s not in lined or s == front), key=lambda s: (self._due(s), self.priority[s], s))

    def _dock_is_free_now(self, x) -> bool:
        """On its way to a dock's ready place, and the dock has become free: it goes straight in."""
        dock = self.legs[x][0][1] if self.legs[x] else None
        return (dock in self.ready and self.moving[x] == self.ready[dock] and self._first_for(dock) == x
                and not self._taken(self.graph.docks[dock].place, x))

    def _clear(self, place: str, x) -> bool:
        """Nobody but ``x`` stands on any of the place's cells, or is on the way to one."""
        cells = self._cells(place)
        return not any(cells & self._cells(self.moving.get(s) or self.at.get(s)) for s in self.shuttles if s != x)

    def _cells(self, place: str | None) -> frozenset:
        """The cells a place covers (a waiting place by its own name); none for nowhere."""
        if place in self.buffers:
            place = self.graph.place_at(*self.buffers[place])
        return self.graph.places[place].cells if place in self.graph.places else frozenset()

    def _wait_off(self, x, t):
        """A leg to a waiting place: to the free buffer nearest where it is (where it is, if it is on one or
        none is free); there it stays until its next leg. Said once (``arrived``, ``wait``)."""
        here = self.at.get(x)
        free = [b for b in self.buffers if not self._taken(b, x)]
        if here in self.buffers or not free:
            if not self.waiting.get(x):
                self.waiting[x] = True
                self.events.append((t, x, "arrived", WAIT))
            return
        r = self.driver.read()[x]
        best = min(free, key=lambda b: abs(self.buffers[b][0] - r.x) + abs(self.buffers[b][1] - r.y))
        self._send(x, best, None, t)

    def _out_of_the_way(self, x, t):
        """Waiting on a dock that another shuttle is to go to next, or while another has found no way for
        ``NO_WAY_S`` (this one may stand in it: the way out of a dock can lead past the next one's dock): to the free
        buffer slot nearest its own next dock (no hold and wait on a dock)."""
        here = self.at.get(x)
        dock = next((n for n, st in self.graph.docks.items() if st.place == here), None)
        if dock is None or dock == self.legs[x][0][1]:       # (on its own dock: being set down there)
            return
        wanted = any(s != x and s not in self.docked and self.legs[s] and self.legs[s][0][1] == dock
                     for s in self.shuttles)
        if dock == self.end:
            wanted = wanted or any(s != x and not self.legs[s] for s in self.shuttles)
        wanted = wanted or any(s != x and t - since >= NO_WAY_S for s, since in self._no_way_since.items())
        if not wanted or not self.buffers or self.legs[x][0][1] not in self.graph.docks:
            return
        nxt = self.graph.places[self.graph.docks[self.legs[x][0][1]].place]
        free = [b for b in self.buffers if not self._taken(b, x)]
        if not free:
            return
        best = min(free, key=lambda b: abs(self.buffers[b][0] - nxt.x) + abs(self.buffers[b][1] - nxt.y))
        self._send(x, best, None, t)

    def _dwell(self, x, t):
        since, (key, dock, earliest, duration, hold) = self.docked[x]
        if (hold and x in self.gone) or (not hold and t - since >= duration):
            self._leave(x, t)

    def _leave(self, x, t, abandoned=False):
        # The leg it was docked for, done: off its legs (its unit's next plan may have taken it off already).
        since, leg = self.docked.get(x, (t, ("", "", 0.0, 0.0, False)))
        dock = leg[1]
        self.legs[x] = [g for g in self.legs[x] if (g[0], g[1]) != (leg[0], leg[1])]   # (a step failed there is
        # planned again at another dock under the same name: that one stays)
        self.docked.pop(x, None)
        self.gone.discard(x)
        self.coord.pin(x, False)
        self.events.append((t, x, "abandoned" if abandoned else "left", dock))

    def _home(self, x, t):
        """Nothing left to do: into the end dock's queue; with no place free there, off the dock it stands on (or the
        place for service) to the nearest free waiting place, and on as soon as there is one."""
        chain, here = self._chain(self.end), self.at.get(x)
        place = self._up_to(chain, here, x, first=0)
        if place is not None:
            self._send(x, place, self.graph.docks[self.end].rz, t)
        elif here is not None and here not in chain and here in {self.service, *(st.place for st in self.graph.docks.values())}:
            r = self.driver.read()[x]
            free = [b for b in self.buffers if not self._taken(b, x)]
            if free:
                best = min(free, key=lambda b: abs(self.buffers[b][0] - r.x) + abs(self.buffers[b][1] - r.y))
                self._send(x, best, None, t)

    def _up_to(self, chain, here, x, first):
        """In ``chain`` (a dock, then its queue), the place nearest the dock (from ``first`` on) that ``x``
        can get to without passing another: from where it is (its tail if it is not in it) forwards as long
        as the places are free. None: no nearer place free."""
        rank = chain.index(here) if here in chain else len(chain)
        best = None
        for i in range(rank - 1, first - 1, -1):
            if self._taken(chain[i], x):
                break
            best = i
        return None if best is None else chain[best]

    def _send(self, x, place, rz_deg, t, turned=False):
        if t < self.retry_at.get(x, 0.0):
            return
        p = self.graph.places[place] if place in self.graph.places else _At(*self.buffers[place])
        r = self.driver.read()[x]
        if r.state == "fault":
            # Stopped by the PMC (an obstacle): the stop cleared, its fault forgotten, sent again in a second.
            self.events.append((t, x, "stopped", r.detail))
            try:
                self.driver.stop(x)
            except Exception as e:  # noqa: BLE001
                self.events.append((t, x, "fault", f"not cleared: {e}"))
            self.retry_at[x] = t + 1.0
            return
        if not self._at_height(x, False, t):             # set down: lifted first, sent at a later tick
            return
        self.coord.check_xbot(x, clear=True)
        rz = math.radians(rz_deg) if rz_deg is not None else r.rz
        self.moving[x] = place

        def finished(ok, error, results, x=x, place=place):
            self.moving.pop(x, None)
            if ok:
                self.at[x] = place
            else:
                self.at[x] = self._stands(x)
                self.retry_at[x] = self._now + 1.0        # not sent again at once
                self.events.append((self._now, x, "fault", f"to {place}: {getattr(error, 'name', error)}"))
        # turned: so when it is there (else only where the place itself says how)
        error = self.coord.submit(x, Pose(p.x, p.y, rz), finished, heading=rz_deg if turned else None)
        if getattr(error, "value", error):
            self.moving.pop(x, None)
            self.events.append((t, x, "refused", f"to {place}: {getattr(error, 'name', error)}"))
            self.retry_at[x] = t + 1.0
            return
        self.at[x] = None
        self.replans += 1

    def _at_height(self, x, down: bool, t) -> bool:
        """Whether the shuttle is set down (``down``) or levitates as it has to, as it reads; where not, it is told to, and told
        again a second after it failed. One that fails ``LANDINGS`` times in a row is out of service."""
        r = self.driver.read().get(x)
        if x in self.coord.height.going or r is None:
            return False
        if r.landed == down:
            self.unlanded.pop(x, None)
            return True
        if t < self.retry_at.get(x, 0.0):
            return False

        def finished(ok, error, _):
            if ok:
                self.events.append((self._now, x, "landed" if down else "levitating", self._where(r.x, r.y) or ""))
            else:
                failed(error)

        def failed(error) -> None:
            self.unlanded[x] = self.unlanded.get(x, 0) + 1
            self.retry_at[x] = self._now + 1.0
            self.events.append((self._now, x, "fault", f"not {'landed' if down else 'levitated'}: {getattr(error, 'name', error)}"))
        error = (self.coord.land if down else self.coord.levitate)(x, finished)
        if getattr(error, "value", error) and getattr(error, "name", "") != "BUSY":     # (BUSY: still coming to stand)
            failed(error)
        return False

    def _where(self, x, y):
        """The place a shuttle standing here is on: a buffer by its buffer name (in free mode a buffer is a
        slot of the graph too), else the graph's place, else None."""
        return self._buffer_at(x, y) or self.graph.place_at(x, y)

    def _buffer_at(self, x, y):
        return next((b for b, (bx, by) in self.buffers.items() if abs(bx - x) < 0.002 and abs(by - y) < 0.002), None)

    @property
    def ways(self) -> dict:
        """Each shuttle's way ahead as the planner has it now (mm), for the live window."""
        return {x: [(px * 1000, py * 1000) for px, py in self.coord.way(x)] for x in self.shuttles}

    @property
    def goals(self) -> dict:
        """Where each moving shuttle is sent (mm), routed there yet or not, for the live window."""
        found = {}
        for x, to in self.moving.items():            # (a buffer is no place of the graph's: its own name)
            px, py = self.buffers[to] if to in self.buffers else (self.graph.places[to].x, self.graph.places[to].y)
            found[x] = (px * 1000, py * 1000)
        return found

    def _schedule(self, x, t):
        """The times the table expects (the route graph's travel times, with slack)."""
        if self._times is None:
            self._times = self.route_seconds()
        out, when, here = [], t, None
        place = self.at.get(x) or self.moving.get(x)
        here = next((n for n, st in self.graph.docks.items() if place in self._chain(n)), None)
        for key, dock, earliest, duration, hold in self.legs[x]:
            go = self._times.get((here, dock), 5.0) if here else 5.0
            arrive = when + self.quoted(go, self.factor(here, dock))
            start = max(arrive, earliest - self.t0 if earliest else 0.0)
            out.append((dock, arrive + self.t0, start + self.t0, start + duration + self.t0))
            when, here = start + duration, dock
        return out


class _OneRead:
    """The table's driver, read once a tick: every read in the port's tick (its own, the planner's and its
    executor's) is the reading taken at its start. Live a PMC read takes about 16 ms and a tick read it two to
    three times (4 Dec: the port ticked every 36 ms, not every 20 ms as asked). Outside a tick, a read is the
    table's as it is."""

    def __init__(self, driver):
        self._driver = driver
        self._held = None

    def __getattr__(self, name):
        return getattr(self._driver, name)

    def hold(self) -> None:
        self._held = self._driver.read()

    def release(self) -> None:
        self._held = None

    def read(self):
        held = self._held
        return held if held is not None else self._driver.read()


class _At:
    """A buffer slot as a place (its centre, m)."""

    def __init__(self, x, y):
        self.x, self.y = x, y


class _NoTracks:
    tracks: dict = {}

    def current(self, x):
        return None
