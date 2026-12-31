"""The agent manager: a resource agent for every module the AAS server holds, the order agent, and a
batch agent for every order (which admits a product agent per unit). Every agent it starts is a child of
the process's supervisor: a resource agent is restarted while its module's AAS is there and ended when
it is deleted; the order agent is restarted; a batch agent ends with its batch.

The AAS server is where a module becomes known: the registration service publishes its AAS there
when the module is registered (by hand, or found by discovery: ``modreg serve --discover``). The
manager reads the server's shells every ``every`` seconds; for a module's AAS that is new it starts a
resource agent (``<idShort in lower case>``), for one that is gone it stops it, and for one
whose AAS changed (a skill built, a value changed) it gives the agent the new AAS. With ``mqtt`` (the
broker the AAS server publishes its events to) it reads the server as soon as a shell or submodel is
created, changed or deleted, and every ``every`` seconds anyway. It also answers who the resource
agents are, so a product agent knows whom to call.

A module unplugged from the line keeps its AAS, marked disconnected by the registration (``connected``), and so its
agent, with its stock and timings: told at once, busy or not (``Moduled.connection``), it stands at no dock until
it is back, where its AAS then places it. An agent whose module was not ready yet is taken in once its supervisor
has it running.

With the table ``auto`` the route layout is the manager's: made from where the AASs place the modules, and made again
when a module stands where the table has no dock (moved, or new). The transport agent takes the new one while the line
runs (``TransportAgent.lay_out``); until then that module stands at no dock. A module unplugged changes nothing: its
dock is taken off when the layout is next made.

Orders come to the order agent (``orders``, aaspire_mas.line.orders) as messages, over HTTP with
``http`` (a port: ``POST /orders``, ``GET /orders``; the line's order manager, aaspire-tools ``modorder``, gives its orders there,
each with the Process AAS it is made by, and asks how far it is: it keeps the order's AAS), or as Order AASs on the AAS server (of
before the order manager: ``OrderInformation`` of schema ``production-order/1.0``) once released (its ``Status`` ``Released``):
the manager writes ``InProduction`` when it places one and ``Completed`` or ``Failed`` when its batch is done
(a batch placed while the line is not in Execute waits for the line's start). One it finds ``InProduction`` at its start
was interrupted: it writes ``Interrupted``, and once a person has released it again it makes what the journal has no end
of. While the gateway has the line's other orchestrator in charge, no order is taken. The manager starts a batch agent for each order,
which admits its units (``<product idShort>-<n>``, ``n`` counting up from 1 while the manager runs) up
to the line's shuttles (or all at once on a line without them). The agents run in the runtime the
manager is made in (its transport: in-process, or Zenoh to reach other processes). With
``reconfigure``, the resource agents plan a skill their module lacks (modplan) and create it online.

    async with Runtime(ZenohTransport(listen=["tcp/0.0.0.0:7447"])):
        manager = Manager("http://localhost:8081", executor="opcua")
        await manager.start()                    # watches until stopped
    names = await manager.place("Vial2mL", 3)
    await manager.batches[-1].done.wait(); manager.orders[0].history
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
import hashlib
import http.client
import json
import logging
import math
import os

from aaspire_mas.protocols.modules import kept_line
from aaspire_mas.protocols.refill import Asks, Refiller
from aaspire_mas.protocols.stock import Stock
from aaspire_mas.runtime import Runtime
from aaspire_mas.supervisor import PERMANENT, TEMPORARY, Child, Supervisor
from aaspire_mas.units import IN_PROCESS, OK

from .aas import (PROCESS_TYPE, PRODUCT_TYPE, AasServer, connected, excluded, is_module, is_module_type, is_shuttle_type,
                  is_system_type, is_type, dock_point, module_name, submodel)
from .batch import BatchAgent
from .execute import DmpExecutor, OpcUaExecutor, SimulatedExecutor, SimulatedInspection, simulated_fill, simulated_reconfigure
from .held import HeldExecutor
from .graph import left_out
from .orders import OrderAgent
from .product import ProductAgent
from .resource import ResourceAgent, plan_skill
from .table import TRANSPORT

SERVICE_NEAR_MM = 180.0                # the table's place for service is this near the line's service point (planar.autolayout)
ORDERS = "orders"                     # the order agent's name
ORDER_TYPE = "ProductionOrder"        # an Order AAS's asset type (the web UI's order manager)
ORDER_SCHEMA = "production-order/1.0"
RELEASED, IN_PRODUCTION, COMPLETED, FAILED = "Released", "InProduction", "Completed", "Failed"
WITHDRAWN = "Withdrawn"               # a Process AAS that no new order is made by (the order manager's, a person's wish)
INTERRUPTED = "Interrupted"           # the agents stopped in the middle of it: released again by a person, its rest is made
MAS = "mas"                           # the line's orchestrator, as the gateway names this one


class NotInCharge(RuntimeError):
    """The line's other orchestrator is in charge: no order is taken here."""


def executor_kind(kind: str, server: str | None = None, reject_every: int = 0):
    """How the resource agents run their skills: ``opcua`` (modlink, each module held by its agent), ``opcua-step`` (occupied
    for each step alone), ``dmp`` (through the AAS server
    ``server`` and the DMP), or ``simulated`` (its inspection rejects every ``reject_every``th unit, 0: none)."""
    if kind == "opcua":
        return lambda env: HeldExecutor(env)
    if kind == "opcua-step":
        return lambda env: OpcUaExecutor(env)
    if kind == "dmp":
        return lambda env: DmpExecutor(env, server)
    if kind == "simulated":
        return lambda env: SimulatedExecutor(results={"Filling": simulated_fill, **SimulatedInspection(reject_every).results})
    raise ValueError(f"no executor {kind!r}: opcua, opcua-step, dmp or simulated")


def digest(env: dict) -> str:
    """What the AAS says of the module, without its Registration (whether and where it is connected now)."""
    env = {**env, "submodels": [
        {**s, "submodelElements": [e for e in s.get("submodelElements") or [] if e.get("idShort") != "Registration"]}
        if s.get("idShort") == "Variables" else s for s in env.get("submodels") or []]}
    return hashlib.sha256(json.dumps(env, sort_keys=True).encode()).hexdigest()


class Manager:
    def __init__(self, server: str, executor: str = "opcua", every: float = 5.0, reconfigure: bool = True,
                 mqtt: str | None = None, http: int | None = None, runtime: Runtime | None = None,
                 supervisor: Supervisor | None = None, stocks: dict[str, dict[str, Stock]] | None = None,
                 table: str | None = None, shuttles: int = 3, driver=None, at: dict[str, str] | None = None,
                 threaded: bool = False, hands_off: float = 0.0, layout: dict | None = None,
                 reject_every: int = 0, journal=None, records=None, without: tuple[str, ...] = (),
                 refillers: dict[str, dict] | None = None):
        """``stocks``: what each module's skills use up or fill, by its AAS's idShort (``--stock``). ``table``: the
        planar table's route layout (planar-controller's): one transport agent carries the units on its shuttles
        (``driver``: the PMC, connected; else planar's simulated table with ``shuttles``), the modules at the
        docks their points are nearest (``at``: by agent, given), and the units plan (``PlannedProduct``); a shuttle back
        in service takes no leg for ``hands_off`` seconds. ``table`` ``auto``: the layout made from the AASs (``layout``:
        one made already, which the shuttles were brought to). ``reject_every``: with the simulated executor, every
        nth unit does not pass its inspection. ``journal``: the journal's store (``JournalStore``), asked how much of an
        order that was interrupted is made. ``records``: the folder each order's batch record is written to as it
        ends, with its images (``batch_record``; it needs the journal). ``without``: the modules the run does without
        (``--without``): they get no agent and no dock, so nothing of the line reads, resets or stops them.
        ``refillers``: the people who refill the modules, by name (``--refillers``): with them a module that runs low asks
        who comes, and when (``protocols.refill``)."""
        self.without = tuple(without)
        self.refillers = refillers or {}
        self.server, self.runtime, self.supervisor = AasServer(server), runtime, supervisor
        self.table, self.shuttle_count, self.driver, self.at, self.threaded = table, shuttles, driver, dict(at or {}), threaded
        self.hands_off = hands_off
        self.auto = table == "auto"
        self.layout = layout                              # with ``auto``: the route layout the table has, or starts with
        self.placed: dict[str, tuple[str, tuple]] = {}    # with ``auto``: agent -> (its dock, where that is), as wanted
        self.asked: str | None = None                     # with ``auto``: the docks a layout was last made for
        self.not_good: list[str] = []                     # with ``auto``: what a person is told of the layout
        self.transport = None                             # the table's transport agent
        self.table_id = ""                                # the table's AAS ID, which it speaks as
        self.table_env: dict | None = None                # the table's AAS: how its shuttles move, its travel formula
        self.stocks = stocks or {}
        self.journal, self._journal_open = journal, False
        self.records = records
        self.other: str | None = None                     # the orchestrator in charge, if it is not this one
        self.executor_for = executor_kind(executor, server, reject_every)
        self.simulated = executor == "simulated"          # then a reconfiguration is simulated too
        self.every, self.reconfigure, self.mqtt, self.http = every, reconfigure, mqtt, http
        self._poke: asyncio.Event | None = None
        self._events = None
        self._web = None
        self.agents: dict[str, ResourceAgent] = {}       # by the module's AAS id
        self.seen: dict[str, str] = {}                    # by AAS id: the digest of the AAS last read
        self.starting: dict[str, str] = {}                # by AAS id: the agents not ready yet, their supervisor's to try
        self._running = False                             # read once: a module that comes now is new to a running line
        self.orders: list[ProductAgent] = []              # every product agent, in the order admitted
        self.batches: list[BatchAgent] = []
        self._counted = 0                                 # units ordered while the manager runs
        self.taken_orders: dict[str, BatchAgent | None] = {}   # Order AASs placed, by their id
        self._recording: set[asyncio.Task] = set()        # the batch records of the order manager's orders, to be written as they end
        self._settled: set[str] = set()                   # Order AASs that no batch is made for, and none will be
        self._said: dict[str, str] = {}                   # by order (or AAS): what was said last of it
        self._read: dict[str, dict] = {}                  # by AAS id: each AAS of the line as it was last read
        self.points: dict[str, tuple[float, float, float] | None] = {}   # by agent: its point, as its AAS places it
        self.taker: OrderAgent | None = None
        self._task: asyncio.Task | None = None

    @staticmethod
    def address(name: str) -> str:
        return name.lower()

    def resources(self) -> list[str]:
        """The resource agents' names (a product agent's directory)."""
        return [a.address for a in self.agents.values()]

    async def start(self) -> None:
        if self.runtime is None:
            from aaspire_mas.runtime import current
            self.runtime = current()
        if self.supervisor is None:
            self.supervisor = Supervisor(runtime=self.runtime)
        if not self.supervisor.running:
            await self.supervisor.start()
        self._poke = asyncio.Event()
        for name, given in self.refillers.items():              # (before the modules: one may run low already)
            address = self.address(name).replace(" ", "-")
            await self.supervisor.supervise(Child(address, lambda previous, a=address, given=given: Refiller(
                a, person=True, runtime=self.runtime, **given)))
        await self.sync()
        if self.table:
            await self._start_table()
        self.taker = await self.supervisor.supervise(Child(self.address(ORDERS), lambda previous: OrderAgent(
            self.address(ORDERS), self.place, runtime=self.runtime)))
        if self.mqtt:
            self._events = self._listen(self.mqtt, asyncio.get_running_loop())
        if self.http:
            self._web = await self._serve(self.http)
        self._task = asyncio.get_running_loop().create_task(self._watch())

    async def _serve(self, port: int):
        """Orders over HTTP: POST /orders {"product", "quantity"} starts the product agents; GET /orders
        is every product agent's steps so far. The batch records written so far (``records``): GET /records.

        An order that somebody keeps (the order manager) is named by its AAS: POST /orders with "order" (its id) and "process" (the
        Process AAS its units are made by; none: the product's, as found here); GET /orders/state?order=<id>: ``progress``, 404 where no
        batch of it is known (these agents were started since); POST /orders/end {"order"}: no more of its units are let in."""
        from aiohttp import web

        from ..batch_record import served

        async def post(request):
            try:
                body = await request.json()
                order = str(body.get("order") or "")
                if order and self.batch_of(order) is not None:
                    return web.json_response({"error": f"{order} was placed already"}, status=409)
                agents = await self.place(str(body["product"]), int(body.get("quantity", 1)), batch_id=order,
                                          process_id=str(body.get("process") or ""))
                if order and self.records is not None and self.journal is not None:
                    recording = asyncio.get_running_loop().create_task(self._record_when_done(self.batch_of(order)))
                    self._recording.add(recording)
                    recording.add_done_callback(self._recording.discard)
            except KeyError as e:
                return web.json_response({"error": str(e).strip("'\"")}, status=404 if "holds no" in str(e) else 400)
            except (ValueError, TypeError) as e:
                return web.json_response({"error": str(e)}, status=400)
            except NotInCharge as e:
                return web.json_response({"error": str(e)}, status=409)
            except OSError as e:                        # the AAS server away
                return web.json_response({"error": f"{type(e).__name__}: {e}"}, status=503)
            return web.json_response({"agents": agents}, status=201)

        async def get(request):
            return web.json_response([{"agent": a.address, "unit": a.unit, "product": a.name, "finished": a.finished.is_set(),
                                       "done": a.done, "steps": [{"step": d.step, "outcome": d.outcome, "resource": d.resource,
                                                                  "skill": getattr(d, "skill", None),
                                                                  "seconds": round(seconds(d), 2),
                                                                  "detail": d.detail, "results": d.results}
                                                                 for d in a.history]} for a in self.orders])

        async def state(request):
            order = request.query.get("order", "")
            batch = self.batch_of(order)
            if batch is None:
                return web.json_response({"error": f"the agents know no order {order}"}, status=404)
            return web.json_response(self.progress(batch))

        async def end(request):
            try:
                order = str((await request.json())["order"])
            except (KeyError, ValueError, TypeError):
                return web.json_response({"error": "order: its AAS's id"}, status=400)
            batch = self.batch_of(order)
            if batch is None:
                return web.json_response({"error": f"the agents know no order {order}"}, status=404)
            await self.supervisor.end(batch.address, "its order was ended")
            return web.json_response(self.progress(batch))

        app = web.Application()
        app.add_routes([web.post("/orders", post), web.get("/orders", get), web.get("/orders/state", state),
                        web.post("/orders/end", end), *(served(self.records) if self.records is not None else [])])
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", port).start()
        return runner

    def _listen(self, broker: str, loop):
        """The AAS server's events over MQTT (BaSyx: aas-repository/<repo>/shells/created, updated,
        deleted; the submodels' likewise): each pokes the manager to read the server again."""
        import paho.mqtt.client as mqtt
        host, _, port = broker.partition(":")
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"aaspire-mas-{os.getpid()}")
        client.on_connect = lambda c, *a: c.subscribe([("aas-repository/+/shells/+", 0), ("sm-repository/+/submodels/+", 0),
                                                       ("aas-repository/+/shells/+/submodels/+", 0)])
        client.on_message = lambda c, u, message: loop.call_soon_threadsafe(self._poke.set)
        client.connect_async(host, int(port or 1883))      # (down now: tried again until it is there; the AASs are read anyway)
        client.loop_start()
        return client

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
        if self._events is not None:
            self._events.loop_stop()
            self._events.disconnect()
        if self._web is not None:
            await self._web.cleanup()
        if self._journal_open:
            await self.journal.close()
            self._journal_open = False
        for name, child in list(self.supervisor.children.items()):
            if child.agent is not None and getattr(child.agent, "last", False):
                continue                                  # the recorder: the runtime stops it, after the flush
            await self.supervisor.end(name, "the manager stopped")
        self.agents.clear()

    async def _watch(self) -> None:
        """Read the server again when it says something changed (a short pause, so that the shell's
        submodels are there too), and every ``every`` seconds anyway."""
        while True:
            try:
                await asyncio.wait_for(self._poke.wait(), self.every)
                await asyncio.sleep(1.0)
            except asyncio.TimeoutError:
                pass
            self._poke.clear()
            try:
                await self.sync()
            except OSError as e:                        # the AAS server is away for a moment
                print(f"agent manager: the AAS server did not answer: {e}", flush=True)
            except Exception as e:  # noqa: BLE001 (one AAS it cannot read, say: the line's others go on)
                print(f"agent manager: the AASs were not read: {type(e).__name__}: {e}", flush=True)
                logging.getLogger("aaspire_mas").error("agent manager: the AASs were not read", exc_info=e)

    def _check_without(self, shells: list[dict]) -> None:
        """A module to leave out that is not there: a slip in its name would bring the module itself to Execute."""
        modules = [s for s in shells if not is_type(s) and is_module_type(s.get("assetInformation", {}).get("assetType") or "")]
        if wrong := [name for name in self.without if not any(excluded(s, [name]) for s in modules)]:
            raise ValueError(f"no module {', '.join(wrong)} to do without; the AAS server has "
                             f"{', '.join(sorted(module_name(s) for s in modules)) or 'none'}")

    async def sync(self) -> list[str]:
        """Start, update and stop resource agents to match the modules on the AAS server; what changed."""
        shells = await asyncio.to_thread(self.server.shells)
        if not self._running:
            self._check_without(shells)
        changed = []
        present = set()
        placed = []                                       # the AASs that place the modules on the table
        released = []
        for shell in shells:
            if is_type(shell):                            # a Type AAS (D39): no module, no line to place one on
                continue
            kind = shell.get("assetInformation", {}).get("assetType") or ""
            if kind == ORDER_TYPE and shell["id"] not in self.taken_orders:
                released.append(shell)
            module = is_module_type(kind) and not excluded(shell, self.without)
            if module:
                present.add(shell["id"])                  # there, whether or not it can be read now
            elif not (is_system_type(kind) or is_shuttle_type(kind)):
                continue
            try:                                          # one that cannot be taken is said; the others go on
                env = await self._environment(shell)
                placed.append(env)                        # (the line, its table, where the shuttles hold a unit, too)
                if self.table and is_table(env):          # the transport agent speaks as the table
                    self.table_id, self.table_env = shell["id"], env
                if module:
                    changed += await self._take_module(shell, env)
                self._said.pop(f"taken {shell['id']}", None)
            except Exception as e:  # noqa: BLE001 (whatever is wrong with this one)
                self.seen.pop(shell["id"], None)          # tried again at the next read
                changed += self._once(f"taken {shell['id']}", f"{shell.get('idShort')}: its AAS is not taken now: {type(e).__name__}: {e}")
        for gone in set(self.agents) - present:
            agent = self.agents.pop(gone)
            self.seen.pop(gone, None)
            await self.supervisor.end(agent.address, "its AAS was deleted")
            changed.append(f"stopped {agent.address}")
        for gone in set(self.starting) - present:
            self.seen.pop(gone, None)
            await self.supervisor.end(self.starting.pop(gone), "its AAS was deleted")
        self._running = True
        for shell_id, agent in list(self.agents.items()):  # a restarted agent replaces the one before
            child = self.supervisor.children.get(agent.address)
            if child is not None and child.agent is not None:
                self.agents[shell_id] = agent = child.agent
            self.points[agent.address] = dock_point(placed, agent.name)     # where its AAS places its point
        if self.auto and self.agents and self.table_env is not None:
            changed += await self._lay_out(placed)
        at = self._docks() if self.table else None
        for agent in self.agents.values():                 # where a shuttle hands it the product
            place = self.points.get(agent.address) if at is None else at.get(agent.address)
            if await agent.relocate(None if agent.connected is False else place):
                changed.append(f"{agent.address} at {agent.dock}")
        if self.transport is None and (child := self.supervisor.children.get(TRANSPORT)) is not None \
                and child.agent is not None and child.agent.running:
            self.transport = child.agent                  # not ready at the first try (its controller away): it is now
            changed.append(f"started {TRANSPORT}")
        if self.transport is not None:
            self._place_on_table()
        if self.taker is not None:                        # (the agents up: started, not at the first read)
            other = await self._other_in_charge()
            if other != self.other:
                self.other = other
                changed.append(f"orders are left to the orchestrator {other}" if other else "orders are taken again")
            for shell in released if other is None else []:
                if shell["id"] not in self.taken_orders:  # (claimed before it is read: two reads at once place it once)
                    self.taken_orders[shell["id"]] = None
                    try:
                        changed += await self._take_order(shell)
                    except Exception as e:  # noqa: BLE001 (this one at the next read; the others are taken)
                        changed += self._once(shell["id"], f"order {shell.get('idShort')}: not taken now: {type(e).__name__}: {e}")
                    finally:
                        if self.taken_orders[shell["id"]] is None and shell["id"] not in self._settled:
                            del self.taken_orders[shell["id"]]
        for line in changed:
            print(f"agent manager: {line}", flush=True)
        return changed

    async def _environment(self, shell: dict) -> dict:
        """The AAS with its submodels; while the server does not give it, as it was last read (its module stays where it
        stands, rather than leaving the table for a moment's silence)."""
        try:
            env = await asyncio.to_thread(self.server.environment, shell)
        except Exception as e:  # noqa: BLE001
            if (env := self._read.get(shell["id"])) is None:
                raise
            for line in self._once(f"read {shell['id']}", f"{shell.get('idShort')}: not read now, used as it was: {type(e).__name__}: {e}"):
                print(f"agent manager: {line}", flush=True)
            return env
        self._said.pop(f"read {shell['id']}", None)
        self._read[shell["id"]] = env
        return env

    async def _take_module(self, shell: dict, env: dict) -> list[str]:
        """A module's AAS as it is now: its agent started, or told what changed; what was done."""
        changed: list[str] = []
        if not is_module(env) or (self.table and (carries(env) or is_table(env))):   # the transport agent's
            return changed
        here = connected(env)
        if shell["id"] in self.starting:
            name = self.starting[shell["id"]]
            agent = self.supervisor.children[name].agent
            if not agent.running:                          # the next try is with the AAS as it is now
                agent.module = env
                await agent.connection(here)
                return changed
            self.agents[shell["id"]] = agent
            del self.starting[shell["id"]]
            changed.append(f"started {name}")
        agent = self.agents.get(shell["id"])
        if agent is not None and await agent.connection(here):         # at once, busy or not
            changed.append(f"{agent.address} {'disconnected' if here is False else 'connected'}")
        found = digest(env)
        if self.seen.get(shell["id"]) == found:
            return changed
        self.seen[shell["id"]] = found
        if agent is None:
            name = self.address(shell["idShort"])
            agent = await self.supervisor.supervise(Child(name, self._resource(name, env, here), restart=PERMANENT))
            if agent is None:
                self.starting[shell["id"]] = name
                return [*changed, f"not ready yet: {name}"]
            self.agents[shell["id"]] = agent
            changed.append(f"started {agent.address}")
        elif not agent.busy and not agent.reserved():       # not while a proposal waits on the old AAS
            await agent.update_module(env)
            changed.append(f"updated {agent.address}")
        else:
            self.seen.pop(shell["id"], None)              # not applied yet: tried again at the next sync
        return changed

    # The planar table ---------------------------------------------------------------------------------------

    async def _start_table(self) -> None:
        """The table's transport agent, the modules at their docks."""
        from .table import motion, transport_agent
        if self.auto and self.layout is None:
            raise ValueError("the table has no route layout: " + ("; ".join(self.not_good) or
                             "the AAS server has no planar table's AAS, or no module placed on it"))
        docks = self._named_docks()
        moves = motion(self.table_env)
        def make(previous):
            agent = transport_agent(TRANSPORT, self.layout if self.auto else self.table, docks, driver=self.driver,
                                    shuttles=self.shuttle_count, previous=previous, threaded=self.threaded,
                                    hands_off=self.hands_off, moves=moves)
            agent.aas_id = self.table_id
            agent.on_layout = self._on_layout
            return agent
        self.transport = await self.supervisor.supervise(Child(TRANSPORT, make, restart=PERMANENT))
        print(f"agent manager: the table {self.table}: {TRANSPORT} carries for "
              f"{', '.join(f'{a} at {s}' for a, s in sorted(docks.items())) or 'no module'}", flush=True)

    async def _lay_out(self, placed: list[dict]) -> list[str]:
        """With ``auto``: the route layout made from where the modules stand, when one of them stands where the table has
        no dock; the first at once, one while the table runs handed to the transport agent. What changed."""
        from .table import docked, flyways, lay_out, service_point, docks_of
        here = {a.address: a.module for a in self.agents.values() if a.connected is not False}
        named, docks, assumed = docks_of(placed, here, self.at)
        self.placed = {agent: (s, docks[s]) for agent, s in named.items()}
        has, service, held = self._has(), service_point(placed), self._spec().get("service")
        wanted = json.dumps([docks, service], sort_keys=True)
        # (its place for service is a free slot near the point: another one only once the point is not near it)
        served = service is None if held is None else service is not None and math.dist(held, service) <= SERVICE_NEAR_MM
        if wanted == self.asked or (docks and served and all(docked(has, s, d) for s, d in docks.items())):
            return []
        if self.layout is not None and self.transport is None:     # the shuttles were brought to the one given
            return []                                     # (made anew once they run)
        self.asked = wanted
        shuttles = len(self.transport.port.shuttles) if self.transport is not None else self.shuttle_count
        try:
            spec, say = await asyncio.to_thread(lay_out, flyways(self.table_env), docks, shuttles, list(has),
                                                service)
            same = ({name: tuple(st["point"]) for name, st in spec["docks"].items()} == has
                    and spec.get("service") == held)
            if self.transport is not None and not same:
                await self.transport.lay_out(spec)
        except ValueError as e:
            self.not_good = [*assumed, f"no route layout: {e}"]
            return [f"the table: {line}" for line in self.not_good]
        self.not_good = [*assumed, *say]
        if self.transport is None:
            self.layout = spec
        return [*([] if same else [f"a route layout: {', '.join(spec['docks'])}"]), *(f"the table: {line}" for line in self.not_good)]

    def _has(self) -> dict[str, tuple]:
        """With ``auto``: the docks of the route layout the table has now."""
        return {name: tuple(st["point"]) for name, st in self._spec().get("docks", {}).items()}

    def _spec(self) -> dict:
        """With ``auto``: the route layout the table has now."""
        return (self.transport.port.graph.spec if self.transport is not None else self.layout) or {}

    def _on_layout(self, taken: bool, why: str) -> None:
        """The transport agent: the table has the new layout, or could not take it (then it is made and asked again)."""
        if not taken:
            self.asked = None
            print(f"agent manager: the table kept its layout: {why}", flush=True)
        else:
            self.layout = self.transport.port.graph.spec
        if self._poke is not None:
            self._poke.set()

    def _named_docks(self) -> dict[str, str]:
        """Each agent's dock on the table, by its name in the route layout."""
        from .table import docked, route, docks_by_pose
        if self.auto:
            has = self._has()
            return {a: s for a, (s, dock) in self.placed.items() if docked(has, s, dock)}
        away = {a.address for a in self.agents.values() if a.connected is False}   # its place is free for another
        return docks_by_pose(route(self.table), {a.address: self.points.get(a.address) for a in self.agents.values()
                                                    if a.address not in away},
                                {a: s for a, s in self.at.items() if a not in away})

    def _docks(self) -> dict[str, tuple[float, float, float]]:
        """On the table, where each agent's dock is (the poses the transport agent's travel times are between);
        an agent at no dock of the table has none, and no unit plans with it."""
        from .table import docks, route
        if self.auto and self._has() == {}:
            return {}
        poses = docks(route(self._table()))
        return {agent: poses[name] for agent, name in self._named_docks().items()}

    def _table(self) -> str | dict:
        """The table's route layout: its name, or with ``auto`` the one it has."""
        if not self.auto:
            return self.table
        return self.transport.port.graph.spec if self.transport is not None else self.layout

    def _place_on_table(self) -> None:
        """Modules come and move: the transport agent told where each stands now (a dock once taken stays the
        agent's while the agent runs)."""
        child = self.supervisor.children.get(self.transport.address)
        if child is not None and child.agent is not None:
            self.transport = child.agent
        found = self._named_docks()
        if found != self.transport.docks:
            self.transport.docks = found
            self.transport.agents = {s: a for a, s in found.items()}
            print(f"agent manager: on the table: {', '.join(f'{a} at {s}' for a, s in sorted(found.items()))}", flush=True)

    def _planned(self, env: dict, process: dict | None, report_to: tuple[str, str] | None):
        """How the batch makes its units on the table (``PlannedProduct``)."""
        from .planned import PlannedProduct
        from .table import settings
        shell = env["assetAdministrationShells"][0]
        given = settings(self._table(), TRANSPORT, product_id=shell["id"])

        def make(n: int, name: str, previous):
            return PlannedProduct(name, env, given, process=process, count=n, report_to=report_to, previous=previous,
                                  runtime=self.runtime)
        return make

    def _resource(self, name: str, env: dict, here: bool | None = None):
        """How the supervisor makes (and remakes) the resource agent of a module (``here``: connected, as
        registered; one that connects while the line runs waits for a person's reset)."""
        new_to_the_line = self._running and here is True

        def make(previous):
            agent = ResourceAgent(name, previous.module if previous is not None else env, self.executor_for,
                                  server=self.server.url if self.reconfigure else None,
                                  management_host=self._host(env), runtime=self.runtime,
                                  reconfigurer=simulated_reconfigure if self.simulated else None,
                                  planner=plan_skill if self.reconfigure else None)
            if previous is not None:                      # what it held: custody, bookings, stock and timing go on
                agent.custody, agent.bookings, agent.dock = previous.custody, previous.bookings, previous.dock
                agent.stocks, agent.timing = previous.stocks, previous.timing
                agent.connected, agent.waits_for_reset = previous.connected, previous.waits_for_reset
                agent.same_module(previous)
            else:
                agent.stocks = {k: replace(v) for k, v in self.stocks.get(agent.name, {}).items()}
                agent.connected, agent.waits_for_reset = here, here is False or new_to_the_line
            agent.asks = Asks() if self.refillers else None
            return agent
        return make

    def carriers(self, otherwise: int):
        """The line's WIP limit, read at each admission: the shuttles that can carry now (offering
        Transporting, available, not paused, their module in Execute and Production; on the table, its
        shuttles in service while it is in Execute); ``otherwise`` on a line with no shuttle at all."""
        def count() -> int:
            if self.transport is not None:
                child = self.supervisor.children.get(self.transport.address)
                table = child.agent if child is not None and child.agent is not None else self.transport
                if table.table_state != "Execute":
                    return 0
                return sum(s not in table.out | table.serving | set(table.to_clear) for s in table.port.shuttles)
            found = [a for a in self.agents.values() if any("/Transporting/" in k for k in a.keys)]
            if not found:
                return otherwise
            return sum(bool(a.available and not a.paused and a.module_ok) for a in found)
        return count

    def shuttles(self) -> int:
        """The resource agents that carry units (they offer Transporting): the line's WIP limit."""
        return sum(any("/Transporting/" in k for k in a.keys) for a in self.agents.values())

    async def _other_in_charge(self) -> str | None:
        """The orchestrator the gateway put in charge of the line (``line/state``), if it is not the agents."""
        found = (await kept_line(self)).get("orchestrator")
        return found if found and found != MAS else None

    async def place(self, product: str, quantity: int = 1, report_to: tuple[str, str] | None = None,
                    batch_id: str = "", made: int = 0, process_id: str = "") -> list[str]:
        """A batch of ``quantity`` units of ``product`` (its AAS's idShort or id), reporting to
        ``report_to`` (whoever ordered, the order's conversation): the names its product agents get. ``batch_id``: the
        order's AAS, which its units' AASs refer to; ``made``: its units admitted before, from which the numbers go on;
        ``process_id``: the Process AAS they are made by, else the product's as found (``process_for``).
        ``NotInCharge`` while the line is the other orchestrator's."""
        if quantity < 1:
            raise ValueError("an order is of at least one product")
        if (other := await self._other_in_charge()) is not None:
            raise NotInCharge(f"the line's orchestrator is {other}: an order is placed there")
        shells = await asyncio.to_thread(self.server.shells)
        shell = next((s for s in shells if product in (s["idShort"], s["id"])
                      and is_product(s)), None)
        if shell is None:
            raise KeyError(f"the AAS server holds no product {product}")
        env = await asyncio.to_thread(self.server.environment, shell)
        process = await self.process_for(shell["id"], shells, process_id)
        if process is not None and (missing := left_out(process, env)):
            print(f"agent manager: {shell['idShort']} is made by {process['assetAdministrationShells'][0]['idShort']}, "
                  f"which leaves out {', '.join(missing)}: its units end without", flush=True)
        first = max(self._counted, made) + 1
        self._counted = first - 1 + quantity
        names = [self.address(f"{shell['idShort']}-{n}") for n in range(first, first + quantity)]
        name = self.address(f"batch-{shell['idShort']}-{first}")
        batch = await self.supervisor.supervise(Child(name, lambda previous: BatchAgent(
            name, env, quantity, self.supervisor, names, wip=self.carriers(quantity), report_to=report_to,
            product_options={"process": process} if process is not None else None,
            make_unit=self._planned(env, process, report_to) if self.table else None,
            batch_id=batch_id, made=made, runtime=self.runtime), restart=TEMPORARY))
        if batch is None:                                 # (an OSError, as the server away: to be asked again)
            await self.supervisor.end(name, "it did not start")
            raise ConnectionError(f"the batch {name} did not start")
        self.batches.append(batch)
        asyncio.get_running_loop().create_task(self._follow(batch))
        return names

    def made(self, unit: str) -> dict:
        """What a unit is and whose, by its id, for who shows it: ``product`` (the AAS's idShort) and ``agent``."""
        return next(({"product": a.name, "agent": a.address} for a in reversed(self.orders) if a.unit == unit), {})

    def batch_of(self, order_id: str) -> BatchAgent | None:
        """The batch that makes an order, or made it; None: none was placed since the manager started."""
        return next((b for b in reversed(self.batches) if order_id and b.batch_id == order_id), None)

    def progress(self, batch: BatchAgent) -> dict:
        """How far a batch is: ``state`` (Running; Done: every unit ended; Ended: no more are let in, though some are missing),
        whether something of it is still on the line, and each unit let in, in that order, with what became of it: Running,
        Delivered, Rejected or Failed (given up, stopped or quarantined)."""
        def status(unit) -> str:
            if unit.finished.is_set():
                return "Failed" if not unit.complete else "Rejected" if unit.rejected else "Delivered"
            child = self.supervisor.children.get(unit.address)
            return "Running" if child is not None and not child.gave_up and not batch.done.is_set() else "Failed"
        child = self.supervisor.children.get(batch.address)
        lives = child is not None and not child.ended and not batch.done.is_set()
        state = "Running" if lives else "Done" if batch.done.is_set() and len(batch.units) == batch.quantity else "Ended"
        return {"state": state, "quantity": batch.quantity, "on_line": any(not t.done() for t in batch.on_line),
                "units": [{"unit": u.unit, "agent": u.address, "status": status(u)} for u in batch.units]}

    async def _record_when_done(self, batch: BatchAgent) -> None:
        await batch.done.wait()
        await self._write_record(batch.batch_id)

    async def _take_order(self, shell: dict) -> list[str]:
        """An Order AAS released (``Status`` ``Released``): its product placed, ``InProduction`` written; when its
        batch is done, ``Completed`` (every unit) or ``Failed``. One that cannot be placed: ``Failed``.

        One ``InProduction`` that nobody here makes was under way when the agents stopped: ``Interrupted``. Vials may stand
        on the shuttles, so it does not go on by itself: a person clears them and releases it again, and then what the
        journal has no end of is made (a unit that was under way is made anew)."""
        from modreg.plancheck import at
        env = await asyncio.to_thread(self.server.environment, shell)
        information = submodel(env, "OrderInformation")
        if information is None or (at(information, "Schema") or {}).get("value") != ORDER_SCHEMA \
                or (status := (at(information, "Status") or {}).get("value")) not in (RELEASED, IN_PRODUCTION):
            return []
        order_id = shell["id"]
        product = (((at(information, "Product") or {}).get("value") or {}).get("keys") or [{}])[0].get("value", "")
        name = (at(information, "Name") or {}).get("value") or shell.get("idShort", "")
        try:
            ended, begun, good = await self._made(order_id)
        except Exception as e:  # noqa: BLE001 (the store's own errors)
            return self._once(order_id, f"order {name}: not taken yet, the journal does not say what of it is made: {type(e).__name__}")
        ordered = (at(information, "Quantity") or {}).get("value") or 0
        try:
            quantity = int(ordered) - ended
            if ended and quantity < 1:                        # all made, only its status was not written
                self._settled.add(order_id)
                await self._order_status(information, COMPLETED if good == ended else FAILED)
                return [f"order {name}: all of it was made"]
            if status == IN_PRODUCTION:
                if not await self._order_status(information, INTERRUPTED):
                    return []                                     # at the next read
                how_much = (f"{ended} of {ordered} made, {begun - ended} under way: take the vials off the shuttles, then release it "
                            "again" if self.journal is not None else "without a journal nobody knows how much is made")
                return [f"order {name}: the agents stopped in the middle of it; {how_much}"]
            await self.place(product, quantity, batch_id=order_id, made=begun)
        except NotInCharge as e:                              # switched just now
            return [f"order {name}: {e}"]
        except (KeyError, ValueError) as e:
            self._settled.add(order_id)
            await self._order_status(information, FAILED)
            return [f"order {name}: not placed: {e}"]
        except OSError as e:
            if getattr(e, "code", 500) < 500:                 # the server's answer: what it refers to is not there
                self._settled.add(order_id)
                await self._order_status(information, FAILED)
                return [f"order {name}: not placed: {e}"]
            # (the server away for a moment: at the next read)
            raise
        batch = self.batches[-1]
        self.taken_orders[order_id] = batch
        written = await self._order_status(information, IN_PRODUCTION)
        asyncio.get_running_loop().create_task(self._order_done(information, batch, written, good == ended))
        return [f"order {name}: {quantity} of {product} placed ({batch.address})"
                + (f", {ended} were made before" if ended else "")]

    async def _made(self, order_id: str) -> tuple[int, int, int]:
        """Of an order's units, from their AASs in the journal: how many ended, how many were begun, how many ended well."""
        if self.journal is None:
            return 0, 0, 0
        if not self._journal_open:
            try:
                await self.journal.open()
            except Exception:
                await self.journal.close()
                raise
            self._journal_open = True
        found = [u["status"] for u in await self.journal.instances(batch=order_id)]
        return sum(s != IN_PROCESS for s in found), len(found), sum(s == OK for s in found)

    def _once(self, key: str, line: str) -> list[str]:
        """What stays true from one read to the next is said once."""
        if self._said.get(key) == line:
            return []
        self._said[key] = line
        return [line]

    async def _order_done(self, information: dict, batch: BatchAgent, written: bool = True, before: bool = True) -> None:
        """``before``: whether the units made before an interruption were all good."""
        while not written and not batch.done.is_set():           # still Released on the server: written once it answers
            await asyncio.sleep(self.every)
            written = await self._order_status(information, IN_PRODUCTION)
        await batch.done.wait()
        complete = before and all(getattr(u, "complete", False) for u in batch.units) and len(batch.units) == batch.quantity
        while not await self._order_status(information, COMPLETED if complete else FAILED):
            await asyncio.sleep(self.every)
        if self.records is not None and self.journal is not None:
            await self._write_record(batch.batch_id)

    async def _write_record(self, order_id: str) -> None:
        """The order's batch record; what goes wrong is said, the line goes on."""
        from ..batch_record import WAIT, save
        try:
            await self._made(order_id)                            # the journal open
            order = await asyncio.to_thread(self.server.environment, order_id)
            path, findings = await save(order_id, self.journal, self.records, order, wait=WAIT)
            print(f"agent manager: batch record {path}" + (f", to look into: {'; '.join(findings)}" if findings else ""), flush=True)
        except Exception as e:                                     # noqa: BLE001 (no store, no disk, not a valid AAS)
            print(f"agent manager: no batch record of {order_id}: {type(e).__name__}: {e}", flush=True)

    async def _order_status(self, information: dict, status: str) -> bool:
        """The order's status written to its AAS; False if the server did not answer (to try again)."""
        try:
            await asyncio.to_thread(self.server.set_value, information["id"], "Status", status)
            return True
        except (OSError, http.client.HTTPException) as e:
            print(f"agent manager: the order's status {status} not written: {type(e).__name__}: {e}", flush=True)
            return getattr(e, "code", 500) < 500              # (refused, the order deleted say: not tried again)

    async def process_for(self, product_id: str, shells: list[dict] | None = None, process_id: str = "") -> dict | None:
        """The product's Process AAS: one whose ProcessInformation names the product's AAS and that has a
        process graph (in ProcessStructures); one no longer a draft before a draft. One whose graph the agents
        cannot take is said and passed over; a ``ValueError`` if no other is there. One that was withdrawn is not looked at. None: the
        product has no process graph, the units walk its bill of processes. ``process_id``: that one alone, whatever its status;
        an error where it is not there, not the product's, or without a graph."""
        from modreg.plancheck import at
        from .graph import structure
        found, refused = [], []
        for shell in shells if shells is not None else await asyncio.to_thread(self.server.shells):
            if not _type(shell).endswith(PROCESS_TYPE) or (process_id and shell["id"] != process_id):
                continue
            env = await asyncio.to_thread(self.server.environment, shell)
            information = submodel(env, "ProcessInformation")
            names = [k["value"] for k in ((at(information, "Product") or {}).get("value") or {}).get("keys") or []]
            status = (at(information, "Status") or {}).get("value", "")
            if product_id not in names or (status == WITHDRAWN and not process_id):
                continue
            try:
                graph = structure(env)
            except ValueError as e:
                print(f"agent manager: a Process AAS of {product_id} is not used: {e}", flush=True)
                refused.append(str(e))
                continue
            if graph is not None:
                found.append((status == "Draft", shell["idShort"], env))
        if refused and not found:                       # not the bill of processes instead: it has no guards
            raise ValueError("; ".join(refused))
        if process_id and not found:
            raise ValueError(f"the AAS server holds no process graph {process_id} of {product_id}")
        return min(found, key=lambda f: f[:2])[2] if found else None

    async def _follow(self, batch: BatchAgent) -> None:
        """The batch's units into ``orders`` as they are admitted; the batch ended when it is done. One whose agent crashed,
        or was stopped by a person, lets no more units in: it is done once those on the line are."""
        seen = 0
        while not batch.done.is_set():
            await asyncio.sleep(0.05)
            child = self.supervisor.children.get(batch.address)
            if child is None or child.ended:                  # the manager stops: the order was under way, not failed
                return
            if (batch.crashed or batch.ordered_stop) and not any(not t.done() for t in batch.on_line):
                print(f"agent manager: {batch.address} ended before its {batch.quantity} units: "
                      f"{batch.crashed or 'stopped by a person'}", flush=True)
                batch.done.set()
            self.orders += batch.units[seen:]
            seen = len(batch.units)
        self.orders += batch.units[seen:]
        await self.supervisor.end(batch.address, "its batch is done")

    @staticmethod
    def _host(env: dict) -> str | None:
        """Where FORTE's management port is: the host of the module's OPC UA endpoint."""
        from urllib.parse import urlsplit
        from modreg.plancheck import at, children
        for sm in env["submodels"]:
            if sm.get("idShort") == "AssetInterfacesDescription":
                for interface in children(sm):
                    base = at(interface, "EndpointMetadata", "base")
                    if base and base.get("value"):
                        return urlsplit(base["value"]).hostname
        return None


def seconds(done) -> float:
    """How long a step took: the line's product agent's record says so, the planned one's from its start and end."""
    return float(getattr(done, "seconds", None) or max(getattr(done, "end", 0.0) - getattr(done, "start", 0.0), 0.0))


def is_product(shell: dict) -> bool:
    """A product's AAS: its asset type a product's (``.../Product``, or a kind of one: ``.../Product/VialProduct``)."""
    return _type(shell).endswith(PRODUCT_TYPE) or f"{PRODUCT_TYPE}/" in _type(shell)


def is_table(env: dict) -> bool:
    """The planar table's AAS: the one with the table's base, the frame the modules are placed in."""
    from modreg.frames import coordinates
    from .aas import MEANS, meanings
    return any(f"{MEANS}/TableBase" in meanings(c) for c in coordinates(env).values())


def carries(env: dict) -> bool:
    """A module that carries units (a shuttle: it offers Transporting)."""
    from .resource import capability_keys
    return any("/Transporting/" in k for k in capability_keys(env, "x"))


def _type(shell: dict) -> str:
    return (shell.get("assetInformation") or {}).get("assetType") or ""
