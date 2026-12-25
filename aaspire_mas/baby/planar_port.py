"""The transport agent's table in this process: planar-controller's planned mode (``planar.planned``) on its
simulated driver or on Planar Motor's PMC (``planar.pmc_driver``). An optional link to planar-controller:
imported only when a line runs with the table in the loop (the side-by-side workspace has it installed);
the controller's OPC UA interface is the way for a deployed line.

Times: the agents' clock in, the table's own (seconds since ``start``) inside; a station's booked start is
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
    from planar.planned import Order, PlannedTable, Planner, Request, RouteGraph, Visit
except ImportError as e:                                       # pragma: no cover (planar-controller not there)
    raise ImportError("the planar table in this process needs planar-controller (its planar package): in "
                      "deps/planar-controller, beside aaspire-mas, or where PLANAR_CONTROLLER says") from e

IDLE = (math.inf,)                    # a shuttle carrying no unit: below every unit
WAIT = "wait"                         # a leg to a waiting place (a buffer), off the stations' way
NO_WAY_S = 3.0                        # a shuttle found no way for this long: the ones waiting on docks step aside
HELD_S = 1.0                          # sent to a station with no route there this long: held up (``held_up``)
LAY_OUT_S = 20.0                      # stopped for a new route layout this long at most
OUT_AFTER_S = 3.0                     # a shuttle in a fault (not an obstacle stop) this long: out of service


class PlannedTablePort:
    """``TablePort`` on planar's PlannedTable. ``driver``: planar's ``SimDriver`` (advanced by ``tick``) or a
    connected ``PmcDriver`` (real time). ``end``: where a shuttle carrying no unit waits (the Infeed)."""

    def __init__(self, layout, route_spec, driver, end: str = "Infeed"):
        self.graph = RouteGraph(layout, route_spec)
        self.driver = driver
        self.table = PlannedTable(self.graph, driver)
        self.simulated = hasattr(driver, "advance")
        self.shuttles = sorted(driver.read())
        self.end = end
        self.t0 = 0.0
        self.seen = 0
        self.visits: dict[tuple[int, str], Visit] = {}    # (shuttle, key): its visit, the same one while planned

    def start(self, now: float) -> None:
        self.t0 = now
        for xid in self.shuttles:
            self.table.orders[xid] = Order(xid, IDLE, [], self.end)
        self.table.replan(0.0)

    def _visits(self, shuttle: int, legs: list[tuple]) -> list[Visit]:
        found = []
        for key, station, earliest, duration, hold in legs:
            visit = self.visits.get((shuttle, key))
            if visit is None or visit.station != station:
                visit = self.visits[(shuttle, key)] = Visit(station, duration, hold=hold)
            visit.duration, visit.hold = duration, hold
            visit.earliest = max(0.0, earliest - self.t0) if earliest else 0.0
            found.append(visit)
        return found

    def _schedule(self, shuttle: int) -> list[tuple]:
        return [(station, a + self.t0, b + self.t0, c + self.t0) for station, a, b, c in self.table.schedule(shuttle)]

    def submit(self, shuttle: int, priority: tuple, legs: list[tuple], end: str | None, now: float) -> list[tuple]:
        self._waits(shuttle, legs, now)
        self.table.submit(shuttle, tuple(priority), self._visits(shuttle, [g for g in legs if g[1] != WAIT]), end,
                          now - self.t0)
        return self._schedule(shuttle)

    def reroute(self, shuttle: int, legs: list[tuple], end: str | None, now: float) -> list[tuple]:
        self._waits(shuttle, legs, now)
        self.table.reroute(shuttle, self._visits(shuttle, [g for g in legs if g[1] != WAIT]), now - self.t0, end=end)
        return self._schedule(shuttle)

    def _waits(self, shuttle: int, legs: list[tuple], now: float) -> None:
        """A waiting leg: no visit of the planner's (the shuttle stays where it is routed to): there at once."""
        if any(g[1] == WAIT for g in legs):
            self._pending = getattr(self, "_pending", []) + [(now, shuttle, "arrived", WAIT)]

    def go(self, shuttle: int, now: float) -> None:
        self.table.go(shuttle, now - self.t0)

    def tick(self, now: float) -> list[tuple]:
        t = now - self.t0
        if self.simulated:
            self.driver.advance(t)
        self.table.tick(t)
        events = self.table.events[self.seen:]
        self.seen = len(self.table.events)
        pending, self._pending = getattr(self, "_pending", []), []
        return pending + [((when if when is not None else t) + self.t0, xid, what, detail)
                          for when, xid, what, detail in events]

    def idle(self, shuttle: int) -> bool:
        """At the end of its route (in the Infeed's queue), with nothing left to do."""
        order = self.table.orders.get(shuttle)
        track = self.table.executor.tracks.get(shuttle)
        if track is None:
            return not (order and order.visits)
        steps = track.timeline.steps
        done = {s.visit for s in steps[:track.k] if s.kind == "dwell"}
        left = [v for v in (order.visits if order else []) if v not in done]
        return not left and track.k >= len(steps) - 1 and not track.running

    def queue_rank(self, shuttle: int) -> int:
        """0 at the end station's dock, k in its queue's k-th place, more elsewhere."""
        r = self.driver.read().get(shuttle)
        place = self.graph.place_at(r.x, r.y) if r is not None else None
        st = self.graph.stations.get(self.end)
        if place is None or st is None:
            return 99
        if place == st.dock:
            return 0
        return st.queue.index(place) + 1 if place in st.queue else 99

    def pose(self, shuttle: int) -> tuple[float, float, float] | None:
        """Where it stands: x, y (mm) and rz (degrees), as a station's pose is given."""
        r = self.driver.read().get(shuttle)
        return None if r is None else (r.x * 1000.0, r.y * 1000.0, math.degrees(r.rz))

    def travel(self) -> list[dict]:
        """The table's travel times between every two stations, for the units' quotes: each way routed
        alone (along the lanes, with its turns), from one dock to the other."""
        g, planner = self.graph, Planner(self.graph, **_timing(self))
        found = []
        for a, sa in g.stations.items():
            pa = g.places[sa.dock]
            for b, sb in g.stations.items():
                if a == b or g.travel(sa.dock, sb.dock, station=b) == math.inf:
                    continue                                   # no way there (the Infeed: only from the Outfeed)
                route = planner.route(Request(0, 0, sa.dock, sa.rz or 0.0, [Visit(b, 0.0, hold=False)]), _Empty())
                if route is None:
                    continue
                pb = g.places[sb.dock]
                arrive = next(s.t0 for s in route.steps if s.kind == "dwell")
                mm = sum(1000 * math.dist((g.places[s.frm].x, g.places[s.frm].y), (g.places[s.to].x, g.places[s.to].y))
                         for s in route.steps if s.kind == "move")
                found.append({"from": [pa.x * 1000, pa.y * 1000, sa.rz or 0.0], "to": [pb.x * 1000, pb.y * 1000, sb.rz or 0.0],
                              "seconds": round(arrive, 3), "mm": round(mm, 1), "fromStation": a, "toStation": b})
        return found


def _timing(port) -> dict:
    """The port's timing for the route graph's planner, where it has one (else the planner's own)."""
    timing = getattr(port, "timing", None)
    return {"timing": timing} if timing is not None else {}


def _Empty():
    from planar.planned import Reservations
    return Reservations()


class CoordinatedTablePort:
    """``TablePort`` that only sequences the shuttles: the agents decide who goes where and in which order
    (their bookings); the paths, collision-free, and the turns come from a planner of planar-controller's
    (``paths``): its windowed space-time search (``planar.windowed``), the default where the route layout
    is free (planar-controller's layouts all are), or its reactive coordinator (``planar.coordinator``:
    LaCAM with PIBT), the default on a layout of lanes only.

    Each shuttle, carrying a unit, goes through the stations of its legs in order:

    * to its next station's **dock** when the dock is free and it is the next there: of the shuttles whose
      next station that is, the one with the earliest booked start (then the higher priority);
    * else into that station's **queue**, the free place nearest the dock (closer than where it is);
    * else it waits where it is (the coordinator moves a waiting shuttle aside when another must pass, and
      back after);
    * docked, it is held (pinned) for the station's step: until the product agent's go (``hold``), or for
      the leg's time (the Infeed's loading, the Outfeed's unloading);
    * its legs done, home: into the end station's queue (the Infeed's), the free place nearest its dock,
      moving up as places ahead free, never past another.

    With ``visits`` (the windowed planner only) a station visit is one goal: the dock by way of the
    queue, the same rules applied by the planner at each re-plan (``WindowedTable.visit``), so a shuttle
    moving up a queue is routed on as soon as the place ahead frees instead of stopping at each place.

    The times it gives back are estimates from the route graph (``travel``), with slack: nothing is held
    to them. The slack is ``slack`` times the route graph's time and ``slack_s`` more: live (7 Dec) a move with
    nothing in its way took 1.16 to 1.31 times the route graph's time, so no seconds are added (1.0 s before:
    the units' bookings 1.0 to 1.4 s too late). A wait for a dock is no travel: the station's busy window,
    widened by its changeover, holds it. Events, as ``PlannedTable``'s: (time, shuttle, what, station).
    """

    def __init__(self, layout, route_spec, driver, end: str = "Infeed", slack: float = 1.3, slack_s: float = 0.0,
                 speed: float = 0.5, accel: float = 2.0, paths: str = "auto", window_s: float = 5.0,
                 replan_s: float = 1.0, stable_s: float = 0.5, simple: bool = False, joint: bool = False,
                 joint_nodes: int = 60, visits: bool = False, keep_clear: bool = False, keep_s: float = 0.0,
                 lookahead: bool = False, home_rz: float | None = None, trips: int = 0, turn_out: bool = False,
                 turn_speed: float = 3.0, turn_accel: float = 10.0, travel_time: str | None = None,
                 parameters: dict[str, float] | None = None):
        import threading
        from planar.coordinator import Coordinator, Pose
        self._Pose = Pose
        self.graph = RouteGraph(layout, route_spec)
        self.driver = driver = _OneRead(driver)          # (the planner's and its executor's reads too)
        self.simulated = hasattr(driver, "advance")
        self.end = end
        self.slack, self.slack_s = slack, slack_s
        # How the shuttles move (the table's AAS: Speed, Acceleration, TurnSpeed, TurnAcceleration), for the route
        # graph's times and the planner's; a leg's time quoted by ``travel_time`` (the AAS's TravelTime, a formula
        # over Route and ``parameters``), else the route graph's time times its slack and ``slack_s`` more.
        from planar.planned import Timing
        self.timing = Timing(speed=speed, accel=accel, turn_speed=turn_speed, turn_accel=turn_accel)
        self.travel_time, self.parameters = travel_time, dict(parameters or {})
        self.factors: dict[tuple[str, str], float] = {}   # (from, to) station: learned, used for ``slack`` there
        self._route_legs: list[dict] | None = None
        self._now = 0.0
        if paths == "auto":                        # the windowed planner where the layout is free (it needs it)
            paths = "windowed" if getattr(self.graph, "free", False) else "coordinator"
        if paths == "windowed":                    # space-time search with a short horizon (planar.windowed)
            from planar.windowed import WindowedTable
            self.coord = WindowedTable(self.graph, driver, timing=self.timing,
                                       window_s=window_s, replan_s=replan_s, stable_s=stable_s, simple=simple,
                                       joint=joint, joint_nodes=joint_nodes, keep_clear=keep_clear,
                                       keep_s=keep_s)
            self.coord.priority = lambda x: (self._due(x), self.priority[x], x)    # the port's own order
        elif paths == "coordinator":
            self.coord = Coordinator(driver, threading.RLock(), clock=lambda: self._now, plan_timeout=0.3,
                                     speed=speed, accel=accel)   # (the controller's defaults: 0.5 m/s, 2 m/s^2)
        else:
            raise ValueError(f"paths: auto, coordinator or windowed, not {paths}")
        self.paths = paths
        self.visits = visits and paths == "windowed"
        # lookahead: sent to a place that does not say how to be turned there (the Infeed, the Outfeed, a
        # buffer, home), turned as its next station wants (the planner turns it on the way, where it costs
        # least); home_rz: so turned at home (deg: as the first station of a trip wants, say)
        self.lookahead = lookahead and paths == "windowed"
        # trips: each shuttle routed with its next ``trips`` stations in mind (the stations booked after the
        # place it is sent to): where that place does not say how to be turned, it gets there turned as the
        # way on is quickest (the turn made where it is on the way, as in the hand-made run)
        self.trips = trips if paths == "windowed" else 0
        # turn_out: off a station's dock, to a station that wants it turned another way, first back out to
        # the turn spot in front of the dock (the flyway's centre) and turned there, then on (the user's way)
        self.turn_out = turn_out and paths == "windowed"
        self.home_rz = home_rz
        self.visiting: dict[int, str] = {}     # shuttle: the station it is on its way to (``visits``)
        self.shuttles = sorted(driver.read())
        self.t0 = 0.0
        self.events: list[tuple] = []
        self.replans = 0                       # (the live window shows it: here, moves sent)
        self.legs: dict[int, list] = {x: [] for x in self.shuttles}
        self.priority: dict[int, tuple] = {x: IDLE for x in self.shuttles}
        self.at: dict[int, str | None] = {}
        self.moving: dict[int, str] = {}       # shuttle: the place it was sent to
        self.docked: dict[int, tuple] = {}     # shuttle: (since when, the leg) it is docked for
        self.retry_at: dict[int, float] = {}   # a move refused (a fault cleared): not sent again before
        self.waited = {x: 0.0 for x in self.shuttles}    # s standing with stations still to go (not at one)
        self.blocking = {x: 0.0 for x in self.shuttles}  # of it, s standing on a station's dock (others kept out)
        self._held_since: dict[int, float] = {}          # sent to a station, with no route there since
        self._no_way_since: dict[int, float] = {}        # sent anywhere, with no route there since
        self._last_t = 0.0
        self.out: set[int] = set()             # shuttles out of service (switched off, a fault not cleared)
        self.serving: set[int] = set()         # on their way to the place for service (``serve``)
        self.resting: dict[int, float] = {}    # back in service: not moved at all until then (the person's hands)
        self._faulted: dict[int, float] = {}   # since when a shuttle reads in a fault
        self.blocks: dict[int, list[str]] = {}  # the stations a shuttle out of service blocks (on their dock)
        self.buffers = self._waiting_places()  # name: (x, y) m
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

    # another route layout ------------------------------------------------------------------------------

    def lay_out(self, spec: dict) -> None:
        """The stations stand elsewhere now (a module moved round the table, a new one): this route layout from as
        soon as the table can take it. The steps under way go on; once no shuttle is held at a dock that is not there
        any more, every shuttle stops at the end of its move, one standing where the new layout has no place moves to
        one, and all go on in the new layout (``laid out``). Not possible within ``LAY_OUT_S``: the table goes on as it
        was (``layout refused``). LineError if the layout is not one for this table."""
        if self.paths != "windowed":
            raise ValueError("another route layout while the table runs: with the windowed planner only")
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
        """The new layout from now on; what was learned of a station that moved is forgotten."""
        old, self.new, self._halted = self.graph, None, None
        self.coord.lay_out(new)
        where = lambda g, s: (g.places[g.stations[s].dock].x, g.places[g.stations[s].dock].y)       # noqa: E731
        moved = {s for s in {*old.stations, *new.stations} if s not in old.stations or s not in new.stations
                 or math.dist(where(old, s), where(new, s)) > 0.001}
        self.graph = new
        self.buffers = self._waiting_places()                 # (the new layout's)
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
        if self.paths == "windowed":
            self.coord.halt(t)

    @property
    def still(self) -> bool:
        """No shuttle moves."""
        if self.paths == "windowed":
            return not self.moving and self.coord.still
        return not self.moving and not any(r.state == "moving" for r in self.driver.read().values())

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

    def reroute(self, shuttle, legs, end, now):
        if shuttle in self.out:                    # it cannot move: it goes nowhere (a person takes it off)
            return []
        self.legs[shuttle] = [list(leg) for leg in legs]
        self.waiting[shuttle] = False
        going = self.visiting.get(shuttle)
        if going is not None and (not self.legs[shuttle] or self.legs[shuttle][0][1] != going):
            self._cancel(shuttle)                  # on its way to a station it is no longer to go to next
        if shuttle in self.docked:                 # held at a station: let go (abandoned, unless it was told go:
            # its unit done there, released at the Outfeed say)
            self._leave(shuttle, now - self.t0, abandoned=shuttle not in self.gone)
        return self._schedule(shuttle, now - self.t0)

    def go(self, shuttle, now):
        if shuttle in self.docked:                 # (not docked: nothing to leave, and kept it would let it go
            self.gone.add(shuttle)                 # at once from the next station it is held at)
        self.events.append((now - self.t0, shuttle, "go", ""))

    def idle(self, shuttle) -> bool:
        if shuttle in self.out or self.legs[shuttle] or shuttle in self.moving or shuttle in self.docked:
            return False
        return self.at.get(shuttle) in self._chain(self.end)

    def held_up(self, shuttle) -> str | None:
        """The station a shuttle is sent to but waits to get into, with no route there for ``HELD_S`` (its
        dock taken, no place free in its queue), else None. (Not on its way to the Infeed: to be loaded.)"""
        since = self._held_since.get(shuttle)
        if since is None or getattr(self, "_now", 0.0) - since < HELD_S or not self.legs[shuttle]:
            return None
        return self.legs[shuttle][0][1]

    def travel_from(self, shuttle) -> dict[str, float]:
        """{station: s} from where the shuttle is now to each station's dock, routed alone as ``travel`` (with
        its slack): for a unit choosing again on the way, whose travel from its last station would be wrong
        (on a one-way ring, a station just passed is behind it: against the ring, or round)."""
        g = self.graph
        r = self.driver.read().get(shuttle)
        if r is None:
            return {}
        here = min(g.places.values(), key=lambda p: math.hypot(p.x - r.x, p.y - r.y)).name
        planner, found = Planner(g, timing=self.timing), {}
        for b, sb in g.stations.items():
            if g.travel(here, sb.dock, station=b) == math.inf:
                continue
            route = planner.route(Request(0, 0, here, math.degrees(r.rz), [Visit(b, 0.0, hold=False)]), _Empty())
            arrive = next((s.t0 for s in route.steps if s.kind == "dwell"), None) if route is not None else None
            if arrive is not None:
                found[b] = round(self.quoted(arrive, self.slack), 3)
        return found

    def settling(self, shuttle) -> bool:
        """Nothing left to do, moving up the end station's queue (home)."""
        return (shuttle not in self.out and not self.legs[shuttle] and shuttle in self.moving
                and self._going_to(shuttle) in self._chain(self.end))

    def swappable(self, shuttle) -> int | None:
        """Standing still in the end station's queue (not on its dock), to be loaded there next: empty, so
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
        track = getattr(getattr(self.coord, "executor", None), "tracks", {}).get(shuttle)
        if math.hypot(r.x - p.x, r.y - p.y) >= 0.002 or (track is not None and track.running):
            return None
        return chain.index(place)

    def swap(self, a, b) -> None:
        """Two swappable shuttles' units exchanged (their legs and priorities): each sent on afresh."""
        for d in (self.legs, self.priority, self.waiting):
            d[a], d[b] = d[b], d[a]
        ga, gb = a in self.gone, b in self.gone
        for x, g in ((a, gb), (b, ga)):
            (self.gone.add if g else self.gone.discard)(x)
        for x in (a, b):
            if x in self.visiting or x in self.moving:
                self._cancel(x)

    def queue_rank(self, shuttle) -> int:
        """Its place in the end station's chain (0: the dock); moving up it, the place it is going to."""
        chain = self._chain(self.end)
        place = self._going_to(shuttle) if shuttle in self.moving else self.at.get(shuttle)
        return chain.index(place) if place in chain else 99

    def quoted(self, route: float, factor: float) -> float:
        """A leg's expected time from the route graph's (``route``, s) and its slack's ``factor`` (learned between
        two stations, else ``slack``): the table's formula (``travel_time``, its AAS's TravelTime, with Route,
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
        """The slack's factor from station ``a`` to ``b``: learned there (``factors``, the transport agent's),
        else ``slack``."""
        return self.factors.get((a, b), self.slack) if a is not None else self.slack

    def route_seconds(self) -> dict[tuple[str, str], float]:
        """The route graph's own times between the stations (no slack), routed once."""
        if self._route_legs is None:
            self._route_legs = PlannedTablePort.travel(self)
        return {(leg["fromStation"], leg["toStation"]): leg["seconds"] for leg in self._route_legs}

    def pose(self, shuttle: int) -> tuple[float, float, float] | None:
        """Where it stands: x, y (mm) and rz (degrees), as a station's pose is given."""
        r = self.driver.read().get(shuttle)
        return None if r is None else (r.x * 1000.0, r.y * 1000.0, math.degrees(r.rz))

    def travel(self) -> list[dict]:
        """The route graph's travel times between the stations, with the same slack as the times given back:
        the units book with them, and a booking a little late is better than one the table cannot keep."""
        self.route_seconds()
        found = [dict(leg) for leg in self._route_legs]
        for leg in found:
            f = self.factor(leg["fromStation"], leg["toStation"])
            leg["seconds"] = round(self.quoted(leg["seconds"], f), 3)
        return found

    def replan(self, now, dropped=None):          # (the record wraps it; nothing to plan here)
        pass

    # sequencing ------------------------------------------------------------------------------------

    def tick(self, now: float) -> list[tuple]:
        t = self._now = now - self.t0
        seen = len(self.events)
        dt, self._last_t = t - self._last_t, t
        docks = {st.dock for st in self.graph.stations.values()}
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
        way = getattr(self.coord, "way", None)
        for x in self.shuttles:
            station = self.legs[x][0][1] if self.legs[x] else None
            to_station = station not in (None, self.end, WAIT) and x not in self.docked and x not in self.out
            # sent there with no route (its dock taken), or not sent at all: no place free in its queue
            unrouted = way is not None and x in self.moving and not list(way(x))
            if unrouted:
                self._no_way_since.setdefault(x, t)
            else:
                self._no_way_since.pop(x, None)
            unsent = x not in self.moving and self.at.get(x) not in self._chain(station or "")
            if to_station and (unrouted or unsent):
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
        port's ``blocked``, which is a station blocked)."""
        found = getattr(self.coord, "events", None)
        if not isinstance(found, list):
            return
        for e in found[self._coord_seen:]:
            if len(e) == 4 and e[2] in ("refused", "fault", "stopped", "blocked"):
                when, x, what, detail = e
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
            bad = r is None or r.state == "off" or (r.state == "fault" and "OBSTACLE" not in r.detail)
            if not bad:
                self._faulted.pop(x, None)
                continue
            since = self._faulted.setdefault(x, t)
            if (r is not None and r.state == "off") or t - since > OUT_AFTER_S:
                self.out.add(x)
                self.serving.discard(x)
                if x in self.visiting:
                    self._cancel(x)
                self.moving.pop(x, None)
                self.docked.pop(x, None)
                self.legs[x] = []
                self.at[x] = (self._where(r.x, r.y) if r is not None else None) or f"lost:{x}"
                self.events.append((t, x, "out", (r.detail or r.state) if r is not None else "not detected on the table"))
                for name, st in self.graph.stations.items():
                    if self.at[x] == st.dock:              # on a station's dock: that station blocked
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
        the table): the PMC asked to recover it; read fine, it takes legs again and the stations it blocked
        are free. It does not move for ``hands_off`` seconds, not even home. (Why not, the stations freed.)"""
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
        self._faulted.pop(shuttle, None)
        self.coord.pin(shuttle, hands_off > 0)     # (held at the dock it went out on: free to move again)
        if hands_off > 0:
            self.resting[shuttle] = now - self.t0 + hands_off
        self.at[shuttle] = self._where(r.x, r.y) or f"lost:{shuttle}"
        return None, self.blocks.pop(shuttle, [])

    def _chain(self, station: str) -> list[str]:
        st = self.graph.stations.get(station)
        return [] if st is None else [st.dock, *st.queue]

    def _taken(self, place: str, but: int | None = None) -> bool:
        return any(self._going_to(x) == place for x in self.moving if x != but) or \
            any(p == place for x, p in self.at.items() if x != but and x not in self.moving)

    def _going_to(self, x):
        """Where a moving shuttle is going: on a visit, where the planner has it go for now (by the port's
        name: a buffer by its own)."""
        if x not in self.visiting:
            return self.moving[x]
        target = self.coord.targets.get(x)
        if target is None:
            return self.moving[x]
        p = self.graph.places[target]
        return self._buffer_at(p.x, p.y) or target

    def _cancel(self, x):
        if not hasattr(self.coord, "cancel"):          # the reactive coordinator: it ends the move and says so
            self.coord.halt(x)                         # (``finished``, not ok: then it is moving no more)
            return
        self.coord.cancel(x)
        self.visiting.pop(x, None)
        self.moving.pop(x, None)
        self.at[x] = self._stands(x)

    def _stands(self, x) -> str | None:
        """The place it stands on, if any (none: between two, or no longer read)."""
        r = self.driver.read().get(x)
        return self._where(r.x, r.y) if r is not None else None

    def _due(self, x) -> float:
        return self.legs[x][0][2] if self.legs[x] else math.inf

    def _onwards(self, x, t):
        key, station, earliest, duration, hold = self.legs[x][0]
        if station == WAIT:
            self._wait_off(x, t)
            return
        chain = self._chain(station)
        if not chain:                              # no such station (any more): its unit chooses again
            return
        dock, here = chain[0], self.at.get(x)
        if here == dock:
            self.docked[x] = (t, tuple(self.legs[x][0]))
            self.coord.pin(x, True)
            self.events.append((t, x, "arrived", station))
            return
        if self.turn_out and self._turn_out(x, here, station, t):
            return
        if self.visits:                            # one goal: the planner takes it up the queue
            self._send(x, dock, self.graph.stations[station].rz, t, visit=station, then=self._then(x, 1))
            return
        nexts = [s for s in self.shuttles if s not in self.docked and s not in self.out and self.legs[s]
                 and self.legs[s][0][1] == station]
        # of the ones standing in its queue only the front one: any other would have to pass it (two units booked for
        # the same moment: which of them is first is not told the same everywhere, and both waited for ever)
        lined = [s for s in nexts if self.at.get(s) in chain[1:]]
        front = min(lined, key=lambda s: chain.index(self.at[s]), default=None)
        first = min((s for s in nexts if s not in lined or s == front), key=lambda s: (self._due(s), self.priority[s], s))
        if first == x and not self._taken(dock, x):
            self._send(x, dock, self.graph.stations[station].rz, t, heading=self._next_rz(x),
                       then=self._then(x, 1))
            return
        place = self._up_to(chain, here, x, first=1)    # into the queue (not the dock: not its turn)
        if place is not None:
            self._send(x, place, self.graph.stations[station].rz, t, heading=self._next_rz(x),
                       then=self._then(x, 0))

    def _turn_out(self, x, here, station, t) -> bool:
        """On a station's dock, to a station that wants it turned another way: to the turn spot in front of
        the dock, turned so (sent: True)."""
        rz = self.graph.stations[station].rz
        p = self.graph.places.get(here)
        if rz is None or p is None or p.kind != "dock" or self.graph.stations[p.station].rz is None:
            return False                           # (a module's dock only: not the Infeed's, the Outfeed's)
        r = self.driver.read()[x]
        if abs((math.degrees(r.rz) - rz + 180) % 360 - 180) < 1:
            return False
        spots = [e.to for e in self.graph.out[here] if self.graph.places[e.to].kind == "spot"]
        if not spots:
            return False
        self._send(x, spots[0], rz, t, heading=rz, then=self._then(x, 0), turned=True)
        return True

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
        self._send(x, best, None, t, heading=self._next_rz(x), then=self._then(x, 1))

    def _out_of_the_way(self, x, t):
        """Waiting on a station's dock that another shuttle is to go to next, or while another has found no way for
        ``NO_WAY_S`` (this one may stand in it: the way out of a station can lead past the next one's dock): to the free
        buffer slot nearest its own next station (no hold and wait on a station)."""
        here = self.at.get(x)
        station = next((n for n, st in self.graph.stations.items() if st.dock == here), None)
        if station is None:
            return
        wanted = any(s != x and s not in self.docked and self.legs[s] and self.legs[s][0][1] == station
                     for s in self.shuttles)
        if station == self.end:
            wanted = wanted or any(s != x and not self.legs[s] for s in self.shuttles)
        wanted = wanted or any(s != x and t - since >= NO_WAY_S for s, since in self._no_way_since.items())
        if not wanted or not self.buffers or self.legs[x][0][1] not in self.graph.stations:
            return
        nxt = self.graph.places[self.graph.stations[self.legs[x][0][1]].dock]
        free = [b for b in self.buffers if not self._taken(b, x)]
        if not free:
            return
        best = min(free, key=lambda b: abs(self.buffers[b][0] - nxt.x) + abs(self.buffers[b][1] - nxt.y))
        self._send(x, best, None, t, heading=self.graph.stations[self.legs[x][0][1]].rz, then=self._then(x, 0))

    def _dwell(self, x, t):
        since, (key, station, earliest, duration, hold) = self.docked[x]
        if (hold and x in self.gone) or (not hold and t - since >= duration):
            self._leave(x, t)

    def _leave(self, x, t, abandoned=False):
        # The leg it was docked for, done: off its legs (its unit's next plan may have taken it off already).
        since, leg = self.docked.get(x, (t, ("", "", 0.0, 0.0, False)))
        station = leg[1]
        self.legs[x] = [g for g in self.legs[x] if (g[0], g[1]) != (leg[0], leg[1])]   # (a step failed there is
        # planned again at another station under the same name: that one stays)
        self.docked.pop(x, None)
        self.gone.discard(x)
        self.coord.pin(x, False)
        self.events.append((t, x, "abandoned" if abandoned else "left", station))

    def _home(self, x, t):
        """Nothing left to do: into the end station's queue; with no place free there, off the dock it stands on (or the
        place for service) to the nearest free waiting place, and on as soon as there is one."""
        chain, here = self._chain(self.end), self.at.get(x)
        place = self._up_to(chain, here, x, first=0)
        if place is not None:
            self._send(x, place, self.graph.stations[self.end].rz, t, heading=self.home_rz)
        elif here is not None and here not in chain and here in {self.service, *(st.dock for st in self.graph.stations.values())}:
            r = self.driver.read()[x]
            free = [b for b in self.buffers if not self._taken(b, x)]
            if free:
                best = min(free, key=lambda b: abs(self.buffers[b][0] - r.x) + abs(self.buffers[b][1] - r.y))
                self._send(x, best, None, t, heading=self.home_rz)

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

    def _then(self, x, after=0):
        """The stations of the shuttle's legs after its leg ``after`` (``trips`` of them at most)."""
        if not self.trips:
            return ()
        return tuple(leg[1] for leg in self.legs[x][after:] if leg[1] in self.graph.stations)[:self.trips]

    def _next_rz(self, x, after=0):
        """The way the shuttle's next station after its leg ``after`` wants it turned (deg), or None."""
        for leg in self.legs[x][after + 1:]:
            st = self.graph.stations.get(leg[1])
            if st is not None:
                return st.rz
        return None

    def _send(self, x, place, rz_deg, t, visit=None, heading=None, then=(), turned=False):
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
        self.coord.check_xbot(x, clear=True)
        rz = math.radians(rz_deg) if rz_deg is not None else r.rz
        self.moving[x] = place

        def finished(ok, error, results, x=x, place=place):
            self.moving.pop(x, None)
            self.visiting.pop(x, None)
            if ok:
                self.at[x] = place
            else:
                self.at[x] = self._stands(x)
                self.retry_at[x] = self._now + 1.0        # not sent again at once
                self.events.append((self._now, x, "fault", f"to {place}: {getattr(error, 'name', error)}"))
        if visit is not None:
            aside = [self.graph.place_at(bx, by) for bx, by in self.buffers.values()]
            more = {"then": then} if then else {}
            error = self.coord.visit(x, self._chain(visit), finished, aside=[a for a in aside if a], **more)
            self.visiting[x] = visit
        else:
            more = {"heading": heading} if (self.lookahead or turned) and heading is not None else {}
            if then:
                more["then"] = then
            error = self.coord.submit(x, self._Pose(p.x, p.y, rz), finished, **more)
        if getattr(error, "value", error):
            self.moving.pop(x, None)
            self.visiting.pop(x, None)
            self.events.append((t, x, "refused", f"to {place}: {getattr(error, 'name', error)}"))
            self.retry_at[x] = t + 1.0
            return
        self.at[x] = None
        self.replans += 1

    def _where(self, x, y):
        """The place a shuttle standing here is on: a buffer by its buffer name (in free mode a buffer is a
        slot of the graph too), else the graph's place, else None."""
        return self._buffer_at(x, y) or self.graph.place_at(x, y)

    def _buffer_at(self, x, y):
        return next((b for b, (bx, by) in self.buffers.items() if abs(bx - x) < 0.002 and abs(by - y) < 0.002), None)

    @property
    def ways(self) -> dict:
        """Each shuttle's way ahead as the coordinator plans it now (mm), for the live window."""
        found = {}
        for x in self.shuttles:
            if hasattr(self.coord, "way"):
                pts = list(self.coord.way(x))
            else:
                agent = self.coord.agents.get(x)
                if agent is None:
                    continue
                pts = [self.coord.layout.center(a.to) for a in agent.actions]
            found[x] = [(px * 1000, py * 1000) for px, py in pts]
        return found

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
        here = next((n for n, st in self.graph.stations.items() if place in self._chain(n)), None)
        for key, station, earliest, duration, hold in self.legs[x]:
            go = self._times.get((here, station), 5.0) if here else 5.0
            arrive = when + self.quoted(go, self.factor(here, station))
            start = max(arrive, earliest - self.t0 if earliest else 0.0)
            out.append((station, arrive + self.t0, start + self.t0, start + duration + self.t0))
            when, here = start + duration, station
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
