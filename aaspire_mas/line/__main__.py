"""python -m aaspire_mas: the line's agents, started in the order they need each other.

    python -m aaspire_mas --aas http://localhost:8081 --transport inprocess --executor simulated --order Vial2mL:3
    python -m aaspire_mas --aas http://aas-environment:8081 --mqtt mosquitto:1883 --connect tcp/zenohd:7447 \\
        --mongo mongodb://mongo:27017 --http 8095                                       # the lab stack

The start-up sequence of a process (docs: aaspire-internal docs/mas-startup.md):

1. **The runtime**: the transport (Zenoh: to the stack's router with ``--connect``, else this process
   listens, ``--listen``, default ``tcp/0.0.0.0:7447``; or ``--transport inprocess``), the tracer (with
   ``--mongo`` or ``--journal``, the journal's: every entry published and kept until the recorder has it;
   ``--trace`` a file as well) and the line's policy (``--policy``: a JSON file; development by default).
2. **The supervisor** of this process (``supervisor-<host>-<pid>``); it also watches the line's
   liveliness (``Down``/``Up``) unless ``--no-line-watch`` (one per line does).
3. **The recorder** (with ``--mongo``), the supervisor's child: retried while MongoDB is not there,
   restarted if it crashes. The outbox keeps every entry until it is recorded, so the journal still has
   every agent's start, the supervisor's too.
4. **The manager**: the AAS server read (``--aas``; again on its MQTT events with ``--mqtt``, and every
   ``--every`` seconds), a **resource agent** per module (each through its start-up procedure to ready:
   its AAS, its executor, its capability keys, then its servers), then the **order agent**.
5. Ready: what runs, from the agents' interfaces. Orders come as messages to ``orders``, over HTTP
   (``--http``), from ``--order``, or as released Order AASs; each is a **batch agent** that admits **product agents**.
   An order that was in production when the agents stopped is marked ``Interrupted``: released again, its rest is made.

**On the planar table** (``--table``; mas-review.md 8, step 1): one transport agent for the table (the PMC with
``--driver pmc``, else planar's simulated table) carries the units on its shuttles, which get no resource agent of
their own, nor does the table (the transport agent speaks as its AAS); with
``--table auto`` the route layout is made from where the modules' AASs place them, and made again when one moves, else
each module stands at the dock of the named layout its point is nearest (``--at`` to say it); the units are planned product agents (quotes, bookings by
priority, travel: ``aaspire_mas.line.planned``).

Skills run over the module's OPC UA (``--executor opcua``), through the AAS server and the DMP
(``dmp``), or simulated (``simulated``). ``--no-reconfigure``: no resource agent creates a skill online. ``--stock``: what
each module's skills use up or fill (stoppers, a robot's nest), counted by its resource agent. ``--refillers``: the
people who refill them: a module that runs low asks who comes, and when, before it is empty. ``--without``: modules
left out though they are connected (one under repair, say, whose program answers that a step is done with nothing
wired to it).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import socket
import sys

from aaspire_mas import Runtime, run
from aaspire_mas.journal import JournalTracer, MongoJournal, Recorder
from aaspire_mas.policy import Policy
from aaspire_mas.protocols.refill import load as load_refillers
from aaspire_mas.protocols.stock import load as load_stock
from aaspire_mas.supervisor import Child, Supervisor
from aaspire_mas.trace import JsonLinesTracer

from .manager import Manager, seconds

LISTEN = "tcp/0.0.0.0:7447"
SIMULATED_SHUTTLES = 3                    # planar's simulated table, unless --shuttles says


def transport(args):
    if args.transport == "inprocess":
        from aaspire_mas.transport.inprocess import InProcessTransport
        return InProcessTransport(args.line)
    from aaspire_mas.transport.zenoh import ZenohTransport
    listen = args.listen if args.listen or args.connect else [LISTEN]
    return ZenohTransport(args.line, listen=listen, connect=args.connect, mode="client" if args.router else "peer")


def policy(path: str | None) -> Policy:
    if not path:
        return Policy()
    data = json.loads(open(path, encoding="utf-8").read())
    return Policy(mode=data.get("mode", "development"), version=str(data.get("version", "0")),
                  qualified=set(data.get("qualified", [])), validated={tuple(v) for v in data.get("validated", [])},
                  approved={tuple(v) for v in data.get("approved", [])}, online_skills=data.get("online_skills", True),
                  ranges={tuple(k.split("/")): tuple(v) for k, v in data.get("ranges", {}).items()})


def stop_on_terminate() -> None:
    """SIGTERM (``docker stop``) ends the process as Ctrl-C does: every agent stopped, its interface
    saying so, the outbox flushed. (Not on Windows: there is no SIGTERM to handle.)"""
    import signal
    task = asyncio.current_task()
    try:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    except (NotImplementedError, AttributeError, RuntimeError):
        pass


def table_driver(args):
    """With ``--driver pmc``: Planar Motor's PMC, connected (a route layout by name checked against its table); once its shuttles are on the table (every one it has, or ``--shuttles``) and
    ``--hands-off`` seconds have passed (an operator putting them on takes their hands away), they are turned to face
    the first dock and brought to the Infeed's dock and queue, as a live planned run starts, and the table as the
    PMC has it described on the AAS server (``describe_table``). With ``--table auto`` the route layout is made here from
    where the AASs place the modules (``args.layout``). Else None (planar's simulated table)."""
    args.layout = None
    if not args.table or args.driver != "pmc":
        if args.shuttles is None:
            args.shuttles = SIMULATED_SHUTTLES
        return None
    from aaspire_mas.baby.planar_port import RouteGraph  # noqa: F401  (finds planar-controller)
    from aaspire_mas.baby.planned_line import arrange, routes, routes_for, wait_for_shuttles
    from planar.planned import table_of
    from planar.pmc_driver import PmcDriver
    driver = PmcDriver(args.pmc_ip)
    found = driver.connect()
    if args.table != "auto" and table_of(routes(args.table)) != (found.cols, found.rows, frozenset(found.holes)):
        driver.close()
        raise SystemExit(f"the route layout {args.table} is not for the table the PMC has; the one for it: {routes_for(found)}")
    try:
        ids = wait_for_shuttles(driver, args.shuttles, args.hands_off, say=lambda text: print(text, flush=True))
        args.shuttles = len(ids)
        _describe(args, found, ids)
        if args.table == "auto":
            from .aas import AasServer
            from .table import from_server
            try:
                args.layout, say = from_server(AasServer(args.aas), len(ids), found, dict(a.split("=", 1) for a in args.at), args.without)
            except (ValueError, OSError) as e:
                raise SystemExit(f"no route layout from the AASs on {args.aas}: {e}") from e
            for line in say:
                print(f"the table: {line}", flush=True)
        arrange(driver, args.layout or routes(args.table), ids)
    except BaseException:
        driver.close()
        raise
    return driver


def _describe(args, found, ids) -> None:
    """The table as the PMC has it, on the AAS server."""
    try:
        from modreg.service import AasServer
        from .table import describe_table
        done = describe_table(AasServer(args.aas, timeout=30), found.cols, found.rows, found.holes, ids,
                              found.flyway_size * 1000)
        print(f"the table on the AAS server: {found.cols} x {found.rows} flyways, shuttles {', '.join(map(str, ids))} "
              f"({sum(d.startswith(('PUT', 'POST')) for d in done)} written, "
              f"{sum(d.startswith('DELETE') for d in done)} deleted, "
              f"{sum(d.startswith('KEPT') for d in done)} the execution model's, left as they are)", flush=True)
    except Exception as e:                    # the run goes on with the AASs the server has
        print(f"the table not described on the AAS server: {e}", flush=True)


async def main_async(args) -> int:
    stop_on_terminate()
    driver = table_driver(args)
    try:
        return await _main(args, driver)
    finally:
        if driver is not None:
            driver.close()                    # every pmclib program must (planar-controller's pmc-sim.ps1)


async def _main(args, driver) -> int:
    file = JsonLinesTracer(args.trace) if args.trace else None
    tracer = JournalTracer(also=file) if (args.mongo or args.journal) else file
    async with Runtime(transport(args), tracer=tracer, policy=policy(args.policy)) as runtime:
        supervisor = Supervisor(f"supervisor-{socket.gethostname().lower().replace('.', '-')}-{os.getpid()}",
                                watch_line=not args.no_line_watch)
        await supervisor.start()                                      # 2. the supervisor
        if args.mongo:                                                # 3. the recorder, its child
            await supervisor.supervise(Child("recorder", lambda previous: Recorder(MongoJournal(args.mongo))))
        manager = Manager(args.aas, args.executor, args.every, not args.no_reconfigure, args.mqtt, args.http,
                          supervisor=supervisor, stocks=load_stock(args.stock) if args.stock else None,
                          table=args.table, shuttles=args.shuttles, driver=driver,
                          at=dict(a.split("=", 1) for a in args.at), threaded=driver is not None,
                          hands_off=args.hands_off if driver is not None else 0.0, layout=args.layout,
                          reject_every=args.reject_every, journal=MongoJournal(args.mongo) if args.mongo else None,
                          records=args.records, without=args.without,
                          refillers=load_refillers(args.refillers) if args.refillers else None)
        await manager.start()                                         # 4. resource agents, the order agent
        streaming = None
        if args.table_mqtt and manager.transport is not None:         # the table for the web UI's live view
            from .table import stream_table
            streaming = asyncio.get_running_loop().create_task(stream_table(
                lambda: manager.transport, args.table_mqtt, f"aaspire/{args.line}/table",
                remarks=lambda: manager.not_good, made=manager.made))
        print(f"agents: {', '.join(sorted(runtime.agents))}; orders to {manager.taker.address if manager.taker else '-'}"
              f"{f' and http://localhost:{args.http}/orders' if args.http else ''}; watching {args.aas}", flush=True)
        try:
            for asked in args.order:
                product, _, quantity = asked.partition(":")
                await manager.place(product, int(quantity or 1))
            for batch in manager.batches:
                await batch.done.wait()
            await asyncio.sleep(0.1)
            for order in manager.orders:
                print(f"{order.address} ({order.unit}):", flush=True)
                for done in order.history:
                    print(f"  {done.step}: {done.outcome} by {done.resource or '-'} ({getattr(done, 'skill', None) or '-'}), "
                          f"{seconds(done):.1f} s{'; ' + done.detail if done.detail else ''}", flush=True)
            if args.order and not args.stay:
                return 0 if all(o.complete for o in manager.orders) else 1
            while True:
                await asyncio.sleep(3600)
        finally:
            if streaming is not None:
                streaming.cancel()
            await manager.stop()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="aaspire-mas", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--aas", required=True, help="the AAS server, e.g. http://localhost:8081")
    parser.add_argument("--line", default="lab", help="the line: the agents' keys are under aaspire/<line>/")
    parser.add_argument("--transport", choices=("zenoh", "inprocess"), default="zenoh",
                        help="zenoh: agents in other processes reach these; inprocess: every agent in this process")
    parser.add_argument("--listen", action="append", default=[],
                        help=f"a Zenoh endpoint to listen on (default {LISTEN} unless --connect is given)")
    parser.add_argument("--connect", action="append", default=[], help="a Zenoh endpoint to connect to")
    parser.add_argument("--router", action="store_true", help="--connect names the line's router: this process is its client")
    parser.add_argument("--executor", choices=("opcua", "opcua-step", "dmp", "simulated"), default="opcua",
                        help="how skills run: over the module's OPC UA, through the AAS server and the DMP, or simulated")
    parser.add_argument("--reject-every", type=int, default=0, metavar="N",
                        help="with --executor simulated: every Nth unit does not pass its inspection (0: none)")
    parser.add_argument("--every", type=float, default=5.0, help="seconds between reading the AAS server")
    parser.add_argument("--mqtt", help="the broker the AAS server publishes its events to (host:port): an agent starts "
                                       "as soon as its module's AAS is published")
    parser.add_argument("--no-reconfigure", action="store_true", help="never create a skill on a module")
    parser.add_argument("--stock", help="what the modules' skills use up or fill, a YAML or JSON file "
                                        "(aaspire_mas.protocols.stock): {Module: {Stock: {capacity, low, nest, collect}}}")
    parser.add_argument("--refillers", help="the people who refill the modules, a YAML or JSON file (aaspire_mas.protocols.refill): "
                                            "{Name: {reach, service, price}}, in s; a module that runs low then asks who comes, and when")
    parser.add_argument("--order", nargs="*", default=[], help="products to order once the agents run: AAS idShort[:quantity]")
    parser.add_argument("--http", type=int, help="take orders over HTTP on this port as well (POST /orders, GET /orders)")
    parser.add_argument("--mongo", help="run the recorder here, the journal in this MongoDB (e.g. mongodb://localhost:27017)")
    parser.add_argument("--journal", action="store_true", help="publish the trace to a recorder in another process")
    parser.add_argument("--records", type=Path, help="with --mongo: write each order's batch record to this folder as it ends, "
                        "with its inspections' images (aaspire_mas.batch_record)")
    parser.add_argument("--trace", help="write every agent's trace to this file as well (JSON lines)")
    parser.add_argument("--policy", help="the line's policy, a JSON file (mode, qualified, validated, approved, ranges)")
    parser.add_argument("--no-line-watch", action="store_true", help="another process's supervisor watches the line")
    parser.add_argument("--stay", action="store_true", help="keep running after the orders")
    parser.add_argument("--table", help="the planar table's route layout: auto, made from where the modules' AASs place "
                                        "them (docks, queue, waiting places; again when one moves), or one by name "
                                        "(planar-controller's config/routes). One transport agent carries the units "
                                        "on its shuttles, no agent per shuttle, and the units plan (quotes, bookings, travel)")
    parser.add_argument("--driver", choices=("sim", "pmc"), default="sim",
                        help="with --table: planar's simulated table, or Planar Motor's PMC (--pmc-ip)")
    parser.add_argument("--pmc-ip", default="127.0.0.1", help="the PMC's address (--driver pmc)")
    parser.add_argument("--shuttles", type=int, help="with --table: the shuttles (simulated: 3 by default; on the PMC, "
                                                      "every one it has by default, brought to the Infeed at the start)")
    parser.add_argument("--hands-off", type=float, default=5.0,
                        help="with --driver pmc: s from the last shuttle detected (or one back in service) to its "
                             "first move, the operator's hands off the table")
    parser.add_argument("--table-mqtt", metavar="URL", help="with --table: publish the table on MQTT for the web UI's live "
                        "view (mqtt://host:1883; aaspire/<line>/table, as planar-controller does where it drives it)")
    parser.add_argument("--at", action="append", default=[], metavar="AGENT=DOCK",
                        help="with --table: a module's agent at a dock of the route layout (else by its point)")
    parser.add_argument("--without", nargs="+", default=[], metavar="MODULE",
                        help="modules this run does without, though they are connected (Stoppering Loading): they get no agent "
                             "and no dock, and nothing of the line reads, resets or stops them")
    args = parser.parse_args(argv)
    try:
        return run(main_async(args))
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 0


if __name__ == "__main__":
    sys.exit(main())
