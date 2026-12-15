"""The line's state and commands, for the web UI (aaspire-internal plan-web-ui.md, section 4): the gateway.

The line has a state of its own, after PackML's on the line's level, and takes six commands, each with who
gives it and why. Under the multi-agent orchestrator (``mas``) a command reaches the agents as people's
orders (``control/<agent>``, aaspire_mas.governance; each agent journals it before it carries it out), by
the agents' kinds as their interfaces say (``agent/<name>/interface``):

| Command | From | To | The orders |
| --- | --- | --- | --- |
| start | Idle | Execute | batches resumed: units admitted |
| hold | Execute | Held | units and batches paused: a unit finishes the step it runs, then waits; no unit admitted |
| unhold | Held | Execute | units and batches resumed |
| stop | Execute, Held | Stopping, then Stopped | batches paused (no unit admitted), units resumed: the ones on the line finish; Stopped once no unit is left |
| abort | any but Aborted | Aborted | units and batches paused, every resource's module aborted at once (its skill with it) |
| reset | Stopped, Aborted | Idle | from Aborted: every resource's module recovered (to Execute), the units on the line to quarantine (a step aborted under them: never on with a guess) |

(Confirmed by the user on 14 Dec: hold, stop and abort as above; the orchestrator switched only while the
line is stopped.) The orchestrator is switched (``mas`` or ``bt``) only in Idle or Stopped. Under ``bt`` the
behaviour tree takes commands through its own interface, to agree with Tristan: the gateway refuses them
and says so. Shuttles are not stopped by abort yet: the transport agent takes no such order.

The line's state is published (kept) on ``line/state`` for the web UI (zenoh-ts), and served over HTTP:

    GET  /line                       the state, the orchestrator, the agents by kind, the last commands
    POST /line/command               {"command": "hold", "by": "operator", "why": "..."}
    POST /line/orchestrator          {"orchestrator": "bt", "by": "...", "why": "..."}

    python -m aaspire_mas.gateway --connect tcp/localhost:7447 --http 8096
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time

from .governance import PAUSE, QUARANTINE, RESUME, order
from .protocols.modules import ABORT, RECOVER

IDLE, EXECUTE, HELD, STOPPING, STOPPED, ABORTED = "Idle", "Execute", "Held", "Stopping", "Stopped", "Aborted"
COMMANDS = {  # command: (the states it is taken in, the state it leads to)
    "start": ({IDLE}, EXECUTE),
    "hold": ({EXECUTE}, HELD),
    "unhold": ({HELD}, EXECUTE),
    "stop": ({EXECUTE, HELD}, STOPPING),
    "abort": ({IDLE, EXECUTE, HELD, STOPPING, STOPPED}, ABORTED),
    "reset": ({STOPPED, ABORTED}, IDLE),
}
ORCHESTRATORS = ("mas", "bt")
PRODUCT, BATCH, RESOURCE = "product", "batch", "resource"


class Gateway:
    """The line's state machine and its commands. ``state``: where it begins (Execute: the agents of a line
    already started admit their orders, as before there was a gateway)."""

    def __init__(self, transport, orchestrator: str = "mas", state: str = EXECUTE, seconds: float = 3.0):
        self.transport, self.orchestrator, self.state, self.seconds = transport, orchestrator, state, seconds
        self.commands: list[dict] = []
        self.since = time.time()
        self._watch: asyncio.Task | None = None

    # The agents -------------------------------------------------------------------------------------------

    async def interfaces(self) -> dict[str, dict]:
        """The agents alive, by name: their interfaces."""
        alive = set(await self.transport.alive_names())
        found: dict[str, dict] = {}
        for sample in await self.transport.latest("agent/*/interface"):
            try:
                interface = json.loads(sample.payload)
            except ValueError:
                continue
            if interface.get("name") in alive:
                found[interface["name"]] = interface
        return found

    async def agents(self, interfaces: dict | None = None) -> dict[str, list[str]]:
        """The agents alive, by kind."""
        found: dict[str, list[str]] = {}
        for name, interface in (interfaces if interfaces is not None else await self.interfaces()).items():
            found.setdefault(str(interface.get("kind", "")), []).append(name)
        return {k: sorted(v) for k, v in sorted(found.items())}

    async def _orders(self, kinds: tuple[str, ...], action: str, by: str, why: str, interfaces: dict,
                      only_taking: bool = False, arguments: dict | None = None) -> list[dict]:
        """The order to every agent of these kinds (``only_taking``: to those that take it, e.g. quarantine,
        which only some product agents do); each answer."""
        names = sorted(n for n, i in interfaces.items() if i.get("kind") in kinds
                       and (not only_taking or action in (i.get("controls") or ())))
        answers = await asyncio.gather(*(order(self.transport, n, action, by, why, self.seconds, **(arguments or {}))
                                         for n in names))
        return [{"agent": n, "action": action, "accepted": bool(a.get("accepted")),
                 **({"why": a["why"]} if a.get("why") and not a.get("accepted") else {})} for n, a in zip(names, answers)]

    # Commands ---------------------------------------------------------------------------------------------

    async def command(self, command: str, by: str, why: str) -> dict:
        """Carry out a command: its answer (accepted, the state now, each order and its answer)."""
        if not by or not why:
            return self._answer(command, by, why, False, "a command says who gives it and why")
        if command not in COMMANDS:
            return self._answer(command, by, why, False, f"no command {command!r}: {', '.join(COMMANDS)}")
        taken, target = COMMANDS[command]
        if self.state not in taken:
            return self._answer(command, by, why, False, f"{command} is not taken in {self.state}")
        if self.orchestrator != "mas":
            return self._answer(command, by, why, False, "the behaviour tree takes commands through its own "
                                                         "interface (to agree with Tristan): not passed on")
        found = await self.interfaces()
        orders: list[dict] = []
        if command == "start":
            orders = await self._orders((BATCH,), RESUME, by, why, found)
        elif command == "hold":
            orders = await self._orders((PRODUCT, BATCH), PAUSE, by, why, found)
        elif command == "unhold":
            orders = await self._orders((PRODUCT, BATCH), RESUME, by, why, found)
        elif command == "stop":
            orders = (await self._orders((BATCH,), PAUSE, by, why, found)
                      + await self._orders((PRODUCT,), RESUME, by, why, found))
        elif command == "abort":
            orders = (await self._orders((PRODUCT, BATCH), PAUSE, by, why, found)
                      + await self._orders((RESOURCE,), ABORT, by, why, found, arguments={"reason": why}))
        elif command == "reset" and self.state == ABORTED:
            orders = (await self._orders((RESOURCE,), RECOVER, by, why, found)
                      + await self._orders((PRODUCT,), QUARANTINE, by, why, found, only_taking=True)
                      + await self._orders((PRODUCT,), RESUME, by, why, found))
        await self._enter(target)
        if target == STOPPING:
            self._watch = asyncio.ensure_future(self._until_stopped())
        return self._answer(command, by, why, True, "", orders)

    async def switch(self, orchestrator: str, by: str, why: str) -> dict:
        """The orchestrator in charge, switched only while the line is idle or stopped."""
        if not by or not why:
            return self._answer(f"orchestrator {orchestrator}", by, why, False, "it says who gives it and why")
        if orchestrator not in ORCHESTRATORS:
            return self._answer(f"orchestrator {orchestrator}", by, why, False, f"one of {', '.join(ORCHESTRATORS)}")
        if self.state not in (IDLE, STOPPED):
            return self._answer(f"orchestrator {orchestrator}", by, why, False,
                                f"switched only while the line is Idle or Stopped, not {self.state}")
        self.orchestrator = orchestrator
        await self.publish()
        return self._answer(f"orchestrator {orchestrator}", by, why, True, "")

    async def _until_stopped(self) -> None:
        """Stopping until no unit is left on the line."""
        while self.state == STOPPING:
            if not (await self.agents()).get(PRODUCT):
                await self._enter(STOPPED)
                return
            await asyncio.sleep(1.0)

    async def _enter(self, state: str) -> None:
        if state != self.state:
            self.state, self.since = state, time.time()
        await self.publish()

    def _answer(self, command: str, by: str, why: str, accepted: bool, refused: str, orders=()) -> dict:
        entry = {"command": command, "by": by, "why": why, "time": time.time(), "accepted": accepted,
                 "state": self.state, **({"refused": refused} if refused else {}), "orders": list(orders)}
        self.commands.append(entry)
        del self.commands[:-50]
        return entry

    # Views ------------------------------------------------------------------------------------------------

    def view(self) -> dict:
        return {"state": self.state, "since": self.since, "orchestrator": self.orchestrator,
                "commands": {c: self.state in taken for c, (taken, _) in COMMANDS.items()},
                "last": self.commands[-10:]}

    async def publish(self) -> None:
        await self.transport.publish("line/state", json.dumps(self.view()).encode(), keep=True, history=1)

    async def serve(self, port: int, host: str = "0.0.0.0"):
        """The HTTP interface; the runner (``await runner.cleanup()`` ends it)."""
        from aiohttp import web

        async def line(request):
            return web.json_response({**self.view(), "agents": await self.agents()})

        async def body(request) -> dict:
            try:
                return await request.json()
            except ValueError:
                return {}

        async def command(request):
            data = await body(request)
            answer = await self.command(str(data.get("command", "")), str(data.get("by", "")), str(data.get("why", "")))
            return web.json_response(answer, status=200 if answer["accepted"] else 409)

        async def orchestrator(request):
            data = await body(request)
            answer = await self.switch(str(data.get("orchestrator", "")), str(data.get("by", "")), str(data.get("why", "")))
            return web.json_response(answer, status=200 if answer["accepted"] else 409)

        @web.middleware
        async def cors(request, handler):                # the web UI is served from another origin
            response = web.Response() if request.method == "OPTIONS" else await handler(request)
            response.headers.update({"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "Content-Type",
                                     "Access-Control-Allow-Methods": "GET, POST, OPTIONS"})
            return response
        app = web.Application(middlewares=[cors])
        app.add_routes([web.get("/line", line), web.post("/line/command", command),
                        web.post("/line/orchestrator", orchestrator),
                        web.options("/line/command", command), web.options("/line/orchestrator", orchestrator)])
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, host, port).start()
        await self.publish()
        return runner


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aaspire_mas.gateway", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--line", default="lab")
    parser.add_argument("--connect", action="append", default=[], help="a Zenoh endpoint (the line's router)")
    parser.add_argument("--http", type=int, default=8096)
    parser.add_argument("--state", default=EXECUTE, choices=(IDLE, EXECUTE), help="where the line begins")
    args = parser.parse_args(argv)

    async def run() -> None:
        from .transport.zenoh import ZenohTransport
        async with ZenohTransport(args.line, connect=args.connect, mode="client" if args.connect else "peer") as transport:
            gateway = Gateway(transport, state=args.state)
            runner = await gateway.serve(args.http)
            print(f"the gateway on http://0.0.0.0:{args.http}/line, the line {args.line}: {gateway.state}", flush=True)
            try:
                await asyncio.Event().wait()
            finally:
                await runner.cleanup()
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
