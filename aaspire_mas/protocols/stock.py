"""A module's stock: what it uses up or fills, counted by its resource agent, and the call for a person or a
robot to refill or empty it (17 Dec 2026).

A **supply** runs out: the containers in the infeed nest the Loading robot picks from, the stoppers of
Stoppering, the caps of Capping, the doses of Filling. A **collection** fills up: the outfeed nest the
Unloading robot places the finished units in. Each run of a skill that draws on a stock takes one unit
from a supply or puts one in a collection, once the run has ended well.

- **Low**: when what is left (of a supply) or free (in a collection) falls to ``low``, the agent publishes
  the event ``StockLow`` once: a call to refill or empty it (``Replenish`` or ``TakeAway``). Its state
  (``resource/<agent>/state``) keeps the call (``calling``) until the stock is refilled.
- **Empty**: nothing left or no slot free, the module is **Unavailable** for the skills that draw on it:
  units wait or go to a module that can (redundancy through the bids); the line goes on.
- **Off**: a capacity of 0 counts nothing and never runs out (a showcase that just keeps running).
- **Refilled**: a person's order ``refill`` to the agent (``control/<agent>``, from the web UI) with the
  count put in (a supply; full by default) or left in (a collection; emptied by default). The order
  ``stock`` changes the capacity, the low mark, the nest or the count, or turns the stock off. Either
  publishes ``Restocked``: the units re-plan, the module can be had again.

A stock with a **nest** is a tray the robot picks from or places in slot by slot: its slots are counted
here, and the slot of the next run (``slot``), with the nest's number (``NESTS``), goes to a skill whose
Start takes ``Slot`` and ``Nest``. The robot program turns them into a position: slot 1 taught, the rest
shifted by the nest's pitch (aseptic-line ``cell/robots/kuka``). A supply is emptied from slot 1 on, a
collection filled from slot 1 on.

A stock is configured per module (``--stock``, a YAML or JSON file, ``load``)::

    Stoppering: {Stoppers: {capacity: 7, low: 2}}
    Loading:    {Containers: {nest: vial-18}}            # capacity from the nest: 12
    Unloading:  {Finished: {nest: vial-18, collect: true}}
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path

STOCK_LOW, RESTOCKED = "StockLow", "Restocked"
REFILL, SET_STOCK = "refill", "stock"
REPLENISH, TAKE_AWAY = "Replenish", "TakeAway"

# The nests the robots pick from and place in: their number in the robot program (AAS_PRODUCT) and slots.
NESTS: dict[str, tuple[int, int, str]] = {
    "vial-18":   (1, 12, "12 vials, 18 mm"),
    "vial-10":   (2, 21, "21 vials, 10 mm"),
    "syringe":   (3, 21, "21 prefilled syringes"),
    "cartridge": (4, 21, "21 cartridges"),
}


@dataclass
class Stock:
    name: str
    capacity: int = 0                    # 0: off, never runs out
    level: int | None = None             # in it now (a supply full, a collection empty by default)
    low: int = 0                         # what left or free sets off the call
    collect: bool = False                # it fills up (an outfeed nest) rather than runs out
    nest: str | None = None              # a tray of NESTS, picked or placed slot by slot
    skills: list[str] = field(default_factory=list)    # the skills that draw on it; empty: every process skill
    calling: bool = False                # the call is out, until it is refilled or emptied

    def __post_init__(self) -> None:
        if self.nest is not None:
            if self.nest not in NESTS:
                raise ValueError(f"no nest {self.nest!r}: one of {', '.join(NESTS)}")
            self.capacity = self.capacity or NESTS[self.nest][1]
        if self.capacity < 0 or self.low < 0:
            raise ValueError(f"{self.name}: capacity and low are counts")
        if self.level is None:
            self.level = 0 if self.collect else self.capacity
        self.level = max(0, min(int(self.level), self.capacity)) if self.capacity else 0

    @property
    def off(self) -> bool:
        return self.capacity == 0

    @property
    def left(self) -> int:
        """What can still be run: units left in a supply, slots free in a collection."""
        return self.capacity - self.level if self.collect else self.level

    @property
    def empty(self) -> bool:
        return not self.off and self.left <= 0

    @property
    def slot(self) -> int:
        """The slot of the next run, from 1: the next full one of a supply, the next free one of a collection."""
        return self.level + 1 if self.collect else self.capacity - self.level + 1

    @property
    def call(self) -> str:
        return TAKE_AWAY if self.collect else REPLENISH

    def draws(self, skill: str) -> bool:
        return not self.skills or skill in self.skills

    def take(self) -> bool:
        """One run ended well: one taken or put in; True if that set off the call."""
        if self.off:
            return False
        self.level = min(self.capacity, self.level + 1) if self.collect else max(0, self.level - 1)
        if not self.calling and self.left <= self.low:
            self.calling = True
            return True
        return False

    def refill(self, count: int | None = None) -> None:
        """Refilled (a supply: ``count`` put in, full by default) or emptied (a collection: ``count`` left in)."""
        if count is None:
            count = 0 if self.collect else self.capacity
        if not 0 <= int(count) <= self.capacity and not self.off:
            raise ValueError(f"{self.name} holds 0 to {self.capacity}, not {count}")
        self.level = max(0, min(int(count), self.capacity))
        self.calling = not self.off and self.left <= self.low

    def change(self, capacity: int | None = None, low: int | None = None, nest: str | None = None,
               level: int | None = None) -> None:
        """Another capacity (0 turns it off), low mark, nest (its slots the capacity; "" none) or count.
        A stock turned on, or given another nest, starts full (a supply) or empty (a collection)."""
        fresh = self.off
        if nest is not None:
            if nest and nest not in NESTS:
                raise ValueError(f"no nest {nest!r}: one of {', '.join(NESTS)}")
            fresh = fresh or (nest or None) != self.nest
            self.nest = nest or None
            if capacity is None and nest:
                capacity = NESTS[nest][1]
        if capacity is not None:
            if int(capacity) < 0:
                raise ValueError("a capacity is a count")
            self.capacity = int(capacity)
        if low is not None:
            if int(low) < 0:
                raise ValueError("low is a count")
            self.low = int(low)
        self.refill(level if level is not None else (None if fresh else self.level))

    def state(self) -> dict:
        found = asdict(self)
        found.update(left=self.left, empty=self.empty, call=self.call)
        if self.nest:
            found.update(slot=self.slot, nest_number=NESTS[self.nest][0], nest_name=NESTS[self.nest][2])
        return found

    @classmethod
    def from_state(cls, name: str, kept: dict) -> "Stock":
        fields = ("capacity", "level", "low", "collect", "nest", "skills", "calling")
        return cls(name, **{k: kept[k] for k in fields if k in kept})


def load(path: str | Path) -> dict[str, dict[str, Stock]]:
    """The stocks of each module from a YAML or JSON file: ``{module: {stock: {capacity, low, ...}}}``."""
    text = Path(path).read_text(encoding="utf-8")
    if str(path).endswith(".json"):
        found = json.loads(text)
    else:
        import yaml
        found = yaml.safe_load(text) or {}
    return {module: {name: Stock(name, **(given or {})) for name, given in (stocks or {}).items()}
            for module, stocks in found.items()}


class Stocked:
    """A resource agent's stocks (``stocks``, by name): the mixin's part of assessing, running and orders."""

    @property
    def stocks(self) -> dict[str, Stock]:
        return self.__dict__.setdefault("_stocks", {})

    @stocks.setter
    def stocks(self, given: dict[str, Stock]) -> None:
        self.__dict__["_stocks"] = dict(given)

    def out_of_stock(self, skill: str) -> str | None:
        """Why the skill cannot run for want of stock, or None."""
        for stock in self.stocks.values():
            if stock.draws(skill) and stock.empty:
                what = "full: to be emptied" if stock.collect else "empty: to be refilled"
                return f"{getattr(self, 'name', self.address)}'s {stock.name} is {what}"
        return None

    def stock_arguments(self, skill: str, takes: set[str] | frozenset[str]) -> dict[str, float]:
        """The slot and nest of the skill's next run, for a skill whose Start takes them."""
        for stock in self.stocks.values():
            if stock.draws(skill) and stock.nest and not stock.off:
                found = {"Slot": float(stock.slot), "Nest": float(NESTS[stock.nest][0])}
                return {k: v for k, v in found.items() if k in takes}
        return {}

    async def stock_taken(self, skill: str) -> None:
        """A run of the skill ended well: its stocks counted, the call published where one fell low."""
        for stock in self.stocks.values():
            if stock.draws(skill) and stock.take():
                await self.events.publish(STOCK_LOW, stock=stock.name, call=stock.call, left=stock.left,
                                          capacity=stock.capacity, nest=stock.nest or "",
                                          station=list(self.station) if getattr(self, "station", None) else None)

    def stock_state(self) -> dict:
        return {name: stock.state() for name, stock in self.stocks.items()}

    async def resume_stock(self) -> None:
        """The counts its last state kept on the line (``resource/<agent>/state``): a process started again
        goes on from them rather than from full."""
        transport = getattr(getattr(self, "runtime", None), "transport", None)
        if not self.stocks or transport is None or not hasattr(transport, "latest"):
            return
        try:
            kept = await transport.latest(f"resource/{self.address}/state")
            self.kept_stock(json.loads(kept[0].payload).get("stock") or {} if kept else {})
        except (ValueError, OSError, RuntimeError, AttributeError):
            return

    def kept_stock(self, kept: dict) -> None:
        """The counts the agent's last state kept (a restart): a stock configured as it was goes on from them."""
        for name, state in (kept or {}).items():
            stock = self.stocks.get(name)
            if stock is not None and stock.capacity == state.get("capacity") and stock.collect == state.get("collect"):
                stock.refill(state.get("level"))
                stock.calling = bool(state.get("calling", stock.calling))

    def stock_order(self, action: str, arguments: dict) -> str | None:
        """``refill`` (``stock``, ``count``) or ``stock`` (``stock``, ``capacity``, ``low``, ``nest``, ``level``)."""
        name = arguments.get("stock")
        if name is None and len(self.stocks) == 1:
            name = next(iter(self.stocks))
        stock = self.stocks.get(str(name)) if name is not None else None
        if stock is None:
            if action == SET_STOCK and name and arguments.get("capacity") is not None:
                self.stocks[str(name)] = stock = Stock(str(name))      # a new stock, from here on counted
            else:
                return f"no stock {name!r}: {', '.join(self.stocks) or 'none kept'}"
        try:
            if action == REFILL:
                count = arguments.get("count")
                stock.refill(int(count) if count is not None else None)
            else:
                number = lambda k: int(arguments[k]) if arguments.get(k) is not None else None   # noqa: E731
                stock.change(number("capacity"), number("low"), arguments.get("nest"), number("level"))
        except (TypeError, ValueError) as e:
            return f"{type(e).__name__}: {e}"
        return None
