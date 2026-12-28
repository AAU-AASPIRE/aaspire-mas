"""The line under the behaviour tree (``bt``), for the line's gateway (``aaspire_mas.gateway``): the same commands and the
same view as under the agents, carried out by bt-controller and the order manager (aaspire-tools ``modorder``) over HTTP. No agent
is needed for it, and none is asked.

| Command | What is done |
| --- | --- |
| start | the order manager releases a Checked order (``order``: its number; not needed where one alone is Checked), its resources brought up first. Planning that can take minutes: the line is Starting until its units run, and only an abort is taken |
| hold, unhold | the running order's at the order manager, so that the order says so too; else bt-controller's (a task without an order) |
| stop | bt-controller's Complete: no more units, the ones on the line finish; with nothing running its Stop |
| abort | bt-controller's Abort, at once: no further step is begun. A step that a module has begun goes on to its end. An order still being released is called off: the order manager ends its planning and begins nothing |
| reset | bt-controller's Clear and Reset, once the order manager has seen how its order ended |

The modules' unit mode is not the tree's to change: ``mode`` is refused.

**The line's state** is bt-controller's (``STATES``): Stopping while a batch that was completed still has units, Stopped once it has
none. An abort ends the controller's process, and Docker starts it again (Stopped): the line stays Aborted until its reset, or until
somebody runs an order.

**The machines** are those the state store has a PackML state of, simulated or real alike: what the scheduler and the tree read. That
state is the last one told, also of a module that is gone; so each one's address in its AAS (AssetInterfacesDescription) is
tried as well (``connected``). At a broker (MQTT) that says only that the broker is there.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
import urllib.parse
from typing import Awaitable, Callable

log = logging.getLogger("aaspire_mas")

IDLE, EXECUTE, HELD, STOPPING, STOPPED, ABORTED = "Idle", "Execute", "Held", "Stopping", "Stopped", "Aborted"
STARTING, RESETTING, UNREACHABLE = "Starting", "Resetting", "Unreachable"
STATES = {"IDLE": IDLE, "COMPLETE": IDLE, "STARTING": EXECUTE, "EXECUTE": EXECUTE, "COMPLETING": EXECUTE, "UNHOLDING": EXECUTE,
          "UNSUSPENDING": EXECUTE, "HOLDING": HELD, "HELD": HELD, "SUSPENDING": HELD, "SUSPENDED": HELD, "STOPPING": STOPPING,
          "STOPPED": STOPPED, "ABORTING": ABORTED, "ABORTED": ABORTED, "CLEARING": RESETTING, "RESETTING": RESETTING}
RUNNING = (EXECUTE, HELD, STOPPING)                   # a batch is there
READY = ("Execute", "Idle", "Starting", "Completing", "Complete")   # a machine that takes a call: a robot's waits in Idle
SEMANTICS = "https://smartproductionlab.aau.dk/semantics/"
STATE_GRAPH = "https://smartproductionlab.aau.dk/state"
QUERY = f"""SELECT ?r ?state ?mode ?by WHERE {{ GRAPH <{STATE_GRAPH}> {{ ?r <{SEMANTICS}PackMLState> ?state .
  OPTIONAL {{ ?r <{SEMANTICS}UnitMode> ?mode }} OPTIONAL {{ ?r <{SEMANTICS}OccupiedBy> ?by }} }} }} ORDER BY ?r"""

Ask = Callable[..., Awaitable[tuple[int, object]]]


class NoAnswer(RuntimeError):
    """A service that did not answer: which, and why."""


async def ask(method: str, url: str, body=None, seconds: float = 3.0, headers: dict | None = None) -> tuple[int, object]:
    """One request: the status and the JSON answered (its text where it is none)."""
    from aiohttp import ClientError, ClientSession, ClientTimeout
    try:
        async with ClientSession(timeout=ClientTimeout(total=seconds)) as session, \
                session.request(method, url, json=body, headers=headers) as answer:
            text = await answer.text()
            try:
                return answer.status, json.loads(text)
            except ValueError:
                return answer.status, text
    except (ClientError, OSError, asyncio.TimeoutError) as e:
        raise NoAnswer(f"{url} does not answer: {type(e).__name__}") from e


async def answers(host: str, port: int, seconds: float = 1.5) -> bool:
    """Whether something listens there."""
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), seconds)
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    return True


def short(iri: str) -> str:
    return iri.rstrip("/").rsplit("/", 1)[-1].rsplit("#", 1)[-1]


class Tree:
    """bt-controller, the order manager and the state store behind the line's commands and view. ``ask``, ``answers``: tests'."""

    def __init__(self, controller: str, orders: str = "", store: str = "", aas: str = "", ask: Ask = ask, answers=answers,
                 sleep=asyncio.sleep, settle: float = 20.0, patience: float = 5.0, planning: float = 900.0):
        self.controller, self.manager, self.store, self.aas = (u.rstrip("/") for u in (controller, orders, store, aas))
        self._ask, self._answers, self._sleep, self.settle = ask, answers, sleep, settle
        self.patience, self.planning = patience, planning      # how long a start is waited for, and how long it may take
        self.starting: dict | None = None             # the order being released: its number, since when
        self.not_started: dict | None = None          # the last one whose release failed later than its command's answer: why
        self._release_task: asyncio.Task | None = None
        self._call_off_task: asyncio.Task | None = None
        self.health: dict = {}
        self.why = f"bt-controller at {controller} was not asked yet"          # it does not answer: why
        self.orders: list[dict] = []
        self.orders_why = ""
        self.machines: list[dict] = []
        self.aborted: str | None = None               # "asked", then "seen" once the batch is gone, until the reset
        self._endpoints: dict[str, tuple[float, str | None]] = {}

    # What there is ------------------------------------------------------------------------------------------

    @property
    def state(self) -> str:
        if self.aborted:
            return ABORTED
        if self.why:
            return UNREACHABLE
        if self.starting or any(o["state"] == "Scheduled" for o in self.orders):
            return STARTING                           # planned, or its resources being brought up
        batch, state = self.health.get("batch") or {}, STATES.get(str(self.health.get("state")), UNREACHABLE)
        if batch.get("closed"):                       # completed before its quantity was made
            return {EXECUTE: STOPPING, IDLE: STOPPED if self.health.get("state") == "COMPLETE" else IDLE}.get(state, state)
        return state

    async def read(self) -> str:
        """Ask bt-controller where it stands; the line's state."""
        try:
            status, health = await self._ask("GET", f"{self.controller}/health", seconds=2.0)
            self.health, self.why = (health, "") if status == 200 and isinstance(health, dict) else ({}, f"bt-controller answers {status}")
        except NoAnswer as e:
            self.health, self.why = {}, str(e)
        runs = not self.why and STATES.get(str(self.health.get("state"))) in RUNNING
        if self.aborted == "asked" and not runs:
            self.aborted = "seen"
        elif self.aborted == "seen" and runs and not self.starting:         # an order was released since: the line is not Aborted any more
            self.aborted = None
        return self.state

    async def read_orders(self) -> None:
        """The orders that could be started and the one that runs."""
        if not self.manager:
            self.orders_why = "the gateway knows no order manager (--orders)"
            return
        try:
            status, found = await self._ask("GET", f"{self.manager}/orders", seconds=5.0)
        except NoAnswer as e:
            self.orders, self.orders_why = [], str(e)
            return
        if status != 200 or not isinstance(found, list):
            self.orders, self.orders_why = [], f"the order manager answers {status}"
            return
        self.orders_why = ""
        self.orders = [{"number": o.get("number"), "product": short(str(o.get("product", ""))), "quantity": o.get("quantity"),
                        "state": o.get("state"), "progress": o.get("progress") or {}}
                       for o in found if o.get("state") in ("Checked", "Scheduled", "Released", "Running", "Held")]

    async def read_machines(self) -> None:
        """Every machine with a PackML state in the state store, and whether it answers at its address."""
        if not self.store:
            return
        url = f"{self.store}/query?{urllib.parse.urlencode({'query': QUERY})}"
        try:
            status, found = await self._ask("GET", url, headers={"Accept": "application/sparql-results+json"})
            rows = found["results"]["bindings"] if status == 200 else []
        except (NoAnswer, KeyError, TypeError) as e:
            log.warning("the line's machines were not read: %s", e)
            self.machines = []                        # how they were, not how they are
            return
        ids = list(dict.fromkeys(row["r"]["value"] for row in rows))
        endpoints = dict(zip(ids, await asyncio.gather(*(self._endpoint(i) for i in ids))))
        places = {e: urllib.parse.urlsplit(e) for e in set(endpoints.values()) if e}
        where = {e: (p.hostname, p.port) for e, p in places.items() if p.hostname and p.port}
        spots = sorted(set(where.values()))
        up = dict(zip(spots, await asyncio.gather(*(self._answers(h, p) for h, p in spots))))
        machines = {}
        for row in rows:
            iri, endpoint = row["r"]["value"], endpoints[row["r"]["value"]]
            state = short(row["state"]["value"]).removeprefix("PackML")
            mode = short(row["mode"]["value"]).removesuffix("Mode") if "mode" in row else None
            there = up[where[endpoint]] if endpoint in where else None
            broker = bool(endpoint) and endpoint.startswith("mqtt")
            why = f"{endpoint} does not answer" if there is False else ""
            machines[iri] = {"agent": short(iri), "id": iri, "kind": "resource", "state": state, "mode": mode, "taken_out": False,
                             "available": there is not False and state in READY and mode in (None, "Production"),
                             **({"connected": there} if there is False or (there and not broker) else {}),
                             **({"why": why} if why else {}),
                             **({"task": row["by"]["value"]} if "by" in row else {})}
        self.machines = list(machines.values())

    async def _endpoint(self, iri: str) -> str | None:
        """Where the resource is reached, from its AAS (its interface's base address); kept for a minute."""
        at, found = self._endpoints.get(iri, (0.0, None))
        if not self.aas or time.monotonic() - at < 60.0 and iri in self._endpoints:
            return found
        interfaces = f"{iri}/submodels/AssetInterfacesDescription"
        name = base64.urlsafe_b64encode(interfaces.encode()).decode().rstrip("=")
        for interface in ("interface_opcua", "InterfaceOPCUA", "interface_mqtt"):
            try:
                status, element = await self._ask("GET", f"{self.aas}/submodels/{name}/submodel-elements/{interface}.EndpointMetadata.base")
            except NoAnswer:
                return found                          # asked again next time
            if status == 200 and isinstance(element, dict) and element.get("value"):
                found = str(element["value"])
                break
        else:
            found = None
        self._endpoints[iri] = (time.monotonic(), found)
        return found

    async def units(self) -> tuple[int, dict]:
        """Where each unit is and what it waits for, as bt-controller tells it (its ``GET /units``); why not, where it does not."""
        try:
            status, found = await self._ask("GET", f"{self.controller}/units")
        except NoAnswer as e:
            return 503, {"error": str(e)}
        if status == 404:
            return 503, {"error": "this bt-controller has no /units: it is older than the gateway"}
        return (200, found) if status == 200 and isinstance(found, dict) else (503, {"error": f"bt-controller answers {status}"})

    async def confirm(self, call: str) -> tuple[str, str]:
        """A person has looked at the resource of a call without an answer: why that was refused ("" where it was taken), and what
        becomes of the unit's release."""
        try:
            status, answer = await self._ask("POST", f"{self.controller}/operations/Confirm", {"Call": call})
        except NoAnswer as e:
            return str(e), ""
        said = answer if isinstance(answer, dict) else {}
        return ("", str(said.get("release", ""))) if status == 200 else (str(said.get("error") or f"bt-controller answers {status}"), "")

    async def hand_over(self, resource: str, to: str) -> str:
        """The module ``resource``, which the order's run keeps to its end, goes to ``to``, a person, once no unit is at it; back to
        the run with ``to`` "". Why that was refused, "" where it was taken."""
        operation, body = ("HandOver", {"Resource": resource, "By": to}) if to else ("TakeBack", {"Resource": resource})
        try:
            status, answer = await self._ask("POST", f"{self.controller}/operations/{operation}", body)
        except NoAnswer as e:
            return str(e)
        said = answer if isinstance(answer, dict) else {}
        return "" if status == 200 else str(said.get("error") or f"bt-controller answers {status}")

    def view(self) -> dict:
        """What the gateway's view has under the tree besides the line's own."""
        batch = self.health.get("batch") or {}
        return {"controller": {"state": self.health.get("state"), "batch": batch, **({"why": self.why} if self.why else {}),
                               **({"in_question": self.health["in_question"]} if self.health.get("in_question") else {})},
                "orders": self.orders, **({"orders_why": self.orders_why} if self.orders_why else {}),
                **({"starting": self.starting} if self.starting else {}), **({"not_started": self.not_started} if self.not_started else {})}

    def _checked(self) -> list[dict]:
        return [o for o in self.orders if o["state"] == "Checked"]

    def takes(self, command: str) -> bool:
        """Whether a command its state allows has what it needs."""
        return command != "mode" and (command != "start" or bool(self._checked()))

    # Commands -----------------------------------------------------------------------------------------------

    async def command(self, command: str, order=None) -> str:
        """Carry out a command that the line's state allows; why it was refused, "" where it was taken."""
        try:
            return await getattr(self, f"_{command}")(*((order,) if command == "start" else ()))
        except NoAnswer as e:
            return str(e)

    async def _controller(self, operation: str) -> str:
        """An operation of bt-controller's; why it was refused, "" where it was taken."""
        status, answer = await self._ask("POST", f"{self.controller}/operations/{operation}")
        if status == 404:
            return f"this bt-controller has no {operation}: it is older than the gateway"
        return "" if status == 200 else str(answer.get("error", answer) if isinstance(answer, dict) else answer) or f"bt-controller answers {status}"

    async def _order(self, number, command: str, seconds: float = 30.0) -> str:
        """A command to the order manager for an order; why it was refused, "" where it was taken."""
        status, answer = await self._ask("POST", f"{self.manager}/orders/{number}/{command}", seconds=seconds)
        if status == 200:
            return ""
        reasons = answer.get("reasons") or [answer.get("error")] if isinstance(answer, dict) else [answer]
        return "; ".join(str(r) for r in reasons if r) or f"the order manager answers {status}"

    async def _until(self, reached: Callable[[], bool], what: str, seconds: float | None = None) -> str:
        """Wait until bt-controller is where it was asked to go; why it is not, "" once it is."""
        left = self.settle if seconds is None else seconds
        while left > 0:
            await self.read()
            if reached():
                return ""
            await self._sleep(0.2)
            left -= 0.2
        return f"bt-controller took it, but is not {what} yet ({self.why or self.health.get('state')})"

    async def _start(self, order) -> str:
        await self.read_orders()
        checked = [o["number"] for o in self._checked()]
        if order in (None, ""):
            if len(checked) != 1:
                return self.orders_why or (f"which order: {', '.join(map(str, checked))}" if checked else "no order is Checked: place one first")
            order = checked[0]
        elif not str(order).isdigit() or int(order) not in checked:
            return f"order {order} is not Checked"
        self.starting, self.not_started = {"order": int(order), "since": time.time()}, None
        self._release_task = asyncio.ensure_future(self._release(int(order)))
        done, _ = await asyncio.wait({self._release_task}, timeout=self.patience)
        if not done:
            return ""                                 # the line is Starting; what comes of it is in the view
        self.not_started = None                       # the command's own answer says it
        return self._release_task.result()

    async def _release(self, number: int) -> str:
        """Release the order; why it was refused. An abort that came meanwhile holds for it too: the order manager plans first
        and would begin it afterwards."""
        try:
            try:
                refused, answered = await self._order(number, "release", self.planning), True
            except NoAnswer as e:
                refused, answered = str(e), False
            if self.aborted and not (refused and answered):   # it began all the same: what of it runs is aborted as well
                log.warning("order %s was released after the abort: aborted", number)
                for _ in range(40):                    # it may be starting again after the first
                    try:
                        await self._controller("Abort")
                        break
                    except NoAnswer as e:
                        log.warning("the abort of order %s: %s", number, e)
                        await self._sleep(0.5)
                self.aborted = "asked"
                refused = "aborted while it was being released"
            await self.read_orders()
            self.not_started = {"order": number, "why": refused} if refused else None
            return refused
        finally:
            self.starting = None

    async def _run(self, before: str, command: str, operation: str, reached: str) -> str:
        await self.read_orders()
        running = next((o["number"] for o in self.orders if o["state"] == before), None)
        refused = await (self._order(running, command) if running is not None else self._controller(operation))
        return refused or await self._until(lambda: STATES.get(str(self.health.get("state"))) == reached, reached)

    async def _hold(self) -> str:
        return await self._run("Running", "hold", "Hold", HELD)

    async def _unhold(self) -> str:
        return await self._run("Held", "unhold", "Unhold", EXECUTE)

    async def _stop(self) -> str:
        state = STATES.get(str(self.health.get("state")))
        if state not in RUNNING:
            return await self._controller("Stop") or await self._until(lambda: self.state == STOPPED, STOPPED)
        await self.read_orders()
        if self.state == STARTING:                    # since the last look
            return "an order's resources are being brought up: stop once its units run, or abort"
        refused = await self._controller("Complete")
        if not refused and state == HELD:             # the ones on the line finish
            refused = await self._unhold()
        return refused or await self._until(lambda: self.state in (STOPPING, STOPPED), STOPPING)

    async def _call_off(self, number: int) -> None:
        """Abort the order that is being released. The order manager answers only once its planning has ended, but begins nothing
        for it from now on."""
        try:
            if refused := await self._order(number, "abort", self.planning):
                log.warning("order %s was not called off: %s", number, refused)
        except NoAnswer as e:
            log.warning("order %s was not called off: %s", number, e)

    async def _abort(self) -> str:
        if self.starting and not self.aborted:
            self._call_off_task = asyncio.ensure_future(self._call_off(self.starting["order"]))
        refused = await self._controller("Abort")
        if not refused:
            self.aborted = "asked"
        return refused

    async def _reset(self) -> str:
        if self.starting:
            return f"order {self.starting['order']} is still being called off: the order manager ends its planning first"
        refused = await self._until(lambda: not self.why and STATES.get(str(self.health.get("state"))) not in RUNNING, "at rest")
        if not refused:
            refused = await self._settled()
        if refused:
            return refused
        if self.health.get("state") == "ABORTED":
            refused = await self._controller("Clear") or await self._until(lambda: self.health.get("state") == "STOPPED", STOPPED)
        if not refused and self.health.get("state") != "IDLE":
            refused = await self._controller("Reset") or await self._until(lambda: self.health.get("state") == "IDLE", IDLE)
        if not refused:
            self.aborted = None
        return refused

    async def _settled(self) -> str:
        """Until the order manager has seen that its order ended: it reads that from bt-controller's state, which the reset
        takes away, and would follow the order for ever."""
        left = self.settle
        while self.manager and left > 0:
            await self.read_orders()
            if not (active := [o["number"] for o in self.orders if o["state"] != "Checked"]):
                return ""
            await self._sleep(0.5)
            left -= 0.5
            if left <= 0:
                return f"the order manager still has order {active[0]} running: abort it on the Orders page"
        return ""
