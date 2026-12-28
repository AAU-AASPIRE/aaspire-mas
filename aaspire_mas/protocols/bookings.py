"""Bookings (mas-framework.md, 5.4): each resource's list of who will use it when.

A booking is a unit's claim on a resource for a window: ``firm`` (the unit's next step) → ``started`` → ``done`` |
``failed``; or ``expired`` | ``cancelled``. The answer to a booking names the bookings that overlap it: the unit's
**conflict set**, the only products it negotiates with (5.6). A booking is a plan; the module's process queue is the
truth on the floor (D35, D37): the binding call for proposals follows when the unit is there.

Messages (protocol ``BOOKING``), to the resource agent's inbox: ``book`` (Unit, Step, Start, Duration, Priority: in
place of the unit's earlier booking of that step there) and ``cancel`` (BookingId); answered by ``agree`` (the booking,
the bookings it overlaps now) or ``refuse`` (why). ``agree``, ``refuse`` and ``cancel`` are VDI/VDE 2193-1's (Table 2),
meant as it means them; ``book`` is this protocol's own. The list is served under ``resource/<name>/bookings``. A
resource agent adds the ``Bookings`` behaviour and has ``bookings`` (a ``BookingList``) and ``publish_state``; a
product agent books with ``request``. (Tentative bookings of the steps after the next, their renewals and a message
to make them firm were here until 25 Dec 2026: measured, they won no time.)

**Priority** (5.5, 5.6): a booking carries its unit's priority key (``Priority``: a JSON list, the
smaller first), computed by every agent the same way from the same data, so no stalemate can arise.
A unit plans around the bookings of the units above it (prioritized planning): the earliest start a
resource quotes it leaves out the bookings of units below it that are not due yet; the unit below finds the overlap when
it books again, and gives way. A booking that is due or started is never taken over.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json

from ..agent import Match, OnMessage
from ..message import I40Message, new_id

BOOKING = "https://smartproductionlab.aau.dk/agents/booking/1/0"     # VDI/VDE 2193-1 Annex A: .../version/revision
REQUESTER, PROVIDER = "bookingRequester", "bookingProvider"       # the roles
BOOK, CANCEL = "book", "cancel"
BOOKED, REFUSE, NOT_UNDERSTOOD = "agree", "refuse", "notUnderstood"     # the answers (Table 2)
FIRM, STARTED, DONE, FAILED, EXPIRED, CANCELLED = "firm", "started", "done", "failed", "expired", "cancelled"
LIVE = (FIRM, STARTED)
OVERDUE = 600.0                  # a booking not started this long after its end has expired
KEPT = 3600.0                    # how long an ended booking stays listed


@dataclass
class Booking:
    id: str
    unit: str
    agent: str                   # the product agent's name
    step: str
    start: float
    end: float
    state: str = FIRM
    priority: str = ""           # its unit's priority key (JSON), "" for none (below every key)

    def overlaps(self, start: float, end: float) -> bool:
        return self.start < end and start < self.end

    @property
    def key(self) -> list:
        return priority_of(self.priority)

    def above(self, priority: str) -> bool:
        """Whether its unit ranks above a unit of ``priority`` (no key: below every unit with one)."""
        mine, other = self.key, priority_of(priority)
        if not mine:
            return False
        return not other or mine < other

    def element(self) -> dict:
        return {"modelType": "SubmodelElementCollection", "idShort": "Booking", "value": [
            {"modelType": "Property", "idShort": k, "valueType": "xs:double" if isinstance(v, float) else "xs:string",
             "value": str(v)} for k, v in asdict(self).items()]}

    @classmethod
    def from_element(cls, element: dict) -> "Booking":
        v = {e["idShort"]: e.get("value") for e in element.get("value") or []}
        return cls(v["id"], v["unit"], v["agent"], v["step"], float(v["start"]), float(v["end"]),
                   v["state"], str(v.get("priority") or ""))


def fit(windows, duration: float, after: float) -> float:
    """The first start at or after ``after`` where ``duration`` fits between busy ``windows`` ((start, end))."""
    start = after
    for begin, end in sorted(windows):
        if begin < start + duration and start < end:
            start = max(start, end)
    return start


def priority_of(text: str) -> list:
    try:
        found = json.loads(text) if text else []
    except ValueError:
        return []
    return found if isinstance(found, list) else []


class BookingList:
    """A resource's bookings. ``now`` is the agent's clock's. ``changeover``: the seconds the resource needs
    between two units (on the table: one shuttle off its dock, the next on it): two bookings closer than that
    overlap, and each booking blocks that long before and after it."""

    def __init__(self, changeover: float = 0.0):
        self.bookings, self.changeover = {}, changeover

    def window(self, booking: Booking) -> tuple[float, float]:
        """What a booking blocks for the others: its own window and the changeover on either side."""
        return booking.start - self.changeover, booking.end + self.changeover

    def expire(self, now: float) -> list[Booking]:
        """Bookings never started expire; ended ones are forgotten after ``KEPT`` seconds."""
        gone = [b for b in self.bookings.values() if b.state == FIRM and b.end + OVERDUE < now]
        for booking in gone:
            booking.state = EXPIRED
        for old in [k for k, b in self.bookings.items() if b.state not in LIVE and b.end + KEPT < now]:
            del self.bookings[old]
        return gone

    def live(self, now: float) -> list[Booking]:
        self.expire(now)
        return sorted((b for b in self.bookings.values() if b.state in LIVE), key=lambda b: b.start)

    def conflicts(self, start: float, end: float, now: float, unit: str = "") -> list[Booking]:
        c = self.changeover
        return [b for b in self.live(now) if b.unit != unit and b.overlaps(start - c, end + c)]

    def blocking(self, now: float, unit: str = "", priority: str | None = None) -> list[Booking]:
        """The others' bookings ``unit`` plans around (with ``priority``: not those of units below it
        that are not due yet, see the module's description), by start."""
        found = []
        for booking in self.live(now):
            if booking.unit == unit:
                continue
            if priority is not None and booking.state != STARTED and booking.start > now and not booking.above(priority):
                continue                                 # not due yet: gives way to this unit
            found.append(booking)
        return found

    def earliest(self, duration: float, after: float, now: float, unit: str = "", priority: str | None = None) -> float:
        """The first start at or after ``after`` where ``duration`` fits between the bookings ``unit``
        plans around (``blocking``)."""
        return fit([self.window(b) for b in self.blocking(now, unit, priority)], duration, max(after, now))

    def book(self, unit: str, agent: str, step: str, start: float, duration: float, now: float,
             priority: str = "") -> tuple[Booking, list[Booking]]:
        """A booking (a unit's earlier one for the same step replaced) and the bookings it overlaps."""
        for old in [b for b in self.bookings.values() if b.unit == unit and b.step == step and b.state == FIRM]:
            old.state = CANCELLED
        booking = Booking(new_id(), unit, agent, step, start, start + duration, FIRM, priority)
        self.bookings[booking.id] = booking
        return booking, self.conflicts(booking.start, booking.end, now, unit)

    def mark(self, unit: str, step: str, state: str) -> None:
        """The unit's live booking for ``step`` started, done or failed (the step's own course)."""
        for booking in self.bookings.values():
            if booking.unit == unit and booking.step == step and booking.state in LIVE:
                booking.state = state

    def cancel(self, booking_id: str) -> Booking:
        if booking_id not in self.bookings:
            raise KeyError(f"no booking {booking_id}")
        booking = self.bookings[booking_id]
        if booking.state in LIVE:
            booking.state = CANCELLED
        return booking

    def drop(self, unit: str) -> list[Booking]:
        """Every live booking of ``unit`` cancelled (its unit released, its agent gone)."""
        found = [b for b in self.bookings.values() if b.unit == unit and b.state in LIVE]
        for booking in found:
            booking.state = CANCELLED
        return found


# The resource's side: its booking desk ----------------------------------------------------------------

def refusal(why: str) -> list[dict]:
    return [{"modelType": "MultiLanguageProperty", "idShort": "Reason", "value": [{"language": "en", "text": why[:500]}]}]


def values_of(elements: list[dict]) -> dict:
    return {e.get("idShort"): e.get("value") for e in elements if e.get("modelType") == "Property"}


def answer(bookings: BookingList, message: I40Message, now: float) -> I40Message:
    """A booking message answered from ``bookings``: the booking and the bookings it overlaps now."""
    values = values_of(message.elements)
    try:
        if message.type == BOOK:
            booked, conflicts = bookings.book(str(values.get("Unit") or message.context.get("unit") or message.sender),
                                              message.sender, str(values.get("Step") or ""), float(values["Start"]),
                                              float(values["Duration"]), now, str(values.get("Priority") or ""))
        elif message.type == CANCEL:
            booked, conflicts = bookings.cancel(str(values["BookingId"])), []
        else:
            return message.answer(NOT_UNDERSTOOD, [], PROVIDER)
    except (KeyError, ValueError, TypeError) as e:
        return message.answer(REFUSE, refusal(f"{type(e).__name__}: {e}"), PROVIDER)
    return message.answer(BOOKED, [booked.element(), {"modelType": "SubmodelElementCollection", "idShort": "Conflicts",
                                                      "value": [c.element() for c in conflicts]}], PROVIDER)


def booked_of(message: I40Message) -> tuple[Booking, list[Booking]] | None:
    """The booking and its conflicts in an ``agree`` answer (None: refused)."""
    if message is None or message.type != BOOKED:
        return None
    try:
        found = {e.get("idShort"): e for e in message.elements}
        return (Booking.from_element(found["Booking"]),
                [Booking.from_element(c) for c in (found.get("Conflicts") or {}).get("value") or []])
    except (KeyError, TypeError, ValueError, AttributeError):
        return None                                  # an answer that cannot be read: no booking to count on


# The unit's side ----------------------------------------------------------------------------------------

def _prop(name: str, value) -> dict:
    kind = "xs:double" if isinstance(value, float) else "xs:boolean" if isinstance(value, bool) else "xs:string"
    return {"modelType": "Property", "idShort": name, "valueType": kind,
            "value": str(value).lower() if isinstance(value, bool) else str(value)}


async def request(agent, resource: str, type_: str, seconds: float = 3.0, **values) -> I40Message | None:
    """A booking message to ``resource`` (Unit, Step, Start, Duration, Priority for ``book``;
    BookingId for ``cancel``) and its answer, None if none came in ``seconds``."""
    message = I40Message(type_, agent.address, resource, new_id(), [_prop(k, v) for k, v in values.items()],
                         REQUESTER, PROVIDER, protocol=BOOKING)
    with agent.conversation(message.conversation, deadline=agent.clock.deadline(seconds), expect=[resource]) as talk:
        if not await talk.send(message):
            return None
        return await talk.receive(timeout=seconds)


class Bookings(OnMessage):
    """A resource agent's booking desk: each booking message answered by ``agent.booking(message)``
    (by default from ``agent.bookings``, its state published after)."""
    matches = Match(protocol=BOOKING, type=(BOOK, CANCEL))

    async def handle(self, message: I40Message) -> None:
        agent = self.agent
        if hasattr(agent, "booking"):
            found = await agent.booking(message)
        else:
            found = answer(agent.bookings, message, agent.clock.now())
            if hasattr(agent, "publish_state"):
                await agent.publish_state()
        await self.send(found)
