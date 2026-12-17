"""The line's state and commands, for the web UI (aaspire-internal plan-web-ui.md, section 4): the gateway.

The line has a state of its own, after PackML's on the line's level, and a unit mode (Production,
Maintenance, Manual), and takes seven commands, each with who gives it and why. Under the multi-agent orchestrator (``mas``) a command reaches the agents as people's
orders (``control/<agent>``, aaspire_mas.governance; each agent journals it before it carries it out), by
the agents' kinds as their interfaces say (``agent/<name>/interface``):

| Command | From | To | The orders |
| --- | --- | --- | --- |
| start | Idle | Execute | batches resumed: units admitted |
| hold | Execute | Held | units and batches paused: a unit finishes the step it runs, then waits; no unit admitted |
| unhold | Held | Execute | units and batches resumed |
| stop | Idle, Execute, Held | Stopping, then Stopped | batches paused (no unit admitted), units resumed: the ones on the line finish; once no unit is left, every machine stopped (a module's Stopping procedure, the table's legs ended); Stopped once every machine shows Stopped, else Aborted |
| abort | any but Aborted | Aborted | units and batches paused, every resource's module aborted at once (its skill with it) |
| reset | Stopped, Aborted | Idle | every resource's module recovered (Reset, Start: to Execute); from Aborted also the units on the line to quarantine (a step aborted under them: never on with a guess) |
| mode | Stopped, Aborted | the same | every machine put in the unit mode (``{"command": "mode", "mode": "Manual"}``): stopped, the mode set, left Stopped; in Maintenance and Manual released by its agent for an operator |

Outside Production the line is the operators' (BCO, refilling, reconfiguring, a product change): start and
reset are refused until it is put back in Production, so no agent admits, bids for or runs a step; abort is
taken in every mode. A mode is changed only while the line is Stopped or Aborted (a module's: brought
to Stopped first). A command the line takes is accepted even where an agent did not follow its order:
those are listed with why (``not_followed``), e.g. a module an operator still holds.

The stop is strict (the user, 17 Dec): the line is Stopped only when every machine shows it is
(``resource/*/state``: Stopped, or no machine of its own). A machine that refuses the order, faults (Aborted)
or is not Stopped ``stop_seconds`` after its answer aborts the line (every machine aborted, as by the
abort command, the entry ``aborted`` saying which did not stop); the operators then find why and reset.

(Confirmed by the user on 14 Dec: hold, stop and abort as above; the orchestrator switched only while the
line is stopped.) The orchestrator is switched (``mas`` or ``bt``) only in Idle or Stopped. Under ``bt`` the
behaviour tree takes commands through its own interface, to agree with Tristan: the gateway refuses them
and says so. Shuttles are not stopped by abort yet: the transport agent takes no such order.

The line's state is published (kept) on ``line/state`` for the web UI (zenoh-ts), and served over HTTP:

    GET  /line                       the state, the mode, the orchestrator, the agents by kind, each machine's
                                     state and mode (a module's agent, the table), the last commands
    POST /line/command               {"command": "hold", "by": "operator", "why": "..."}
                                     {"command": "mode", "mode": "Manual", "by": "operator", "why": "BCO"}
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
from .protocols.modules import ABORT, PRODUCTION, RECOVER, SET_MODE, STOP_MODULE, UNIT_MODES

IDLE, EXECUTE, HELD, STOPPING, STOPPED, ABORTED = "Idle", "Execute", "Held", "Stopping", "Stopped", "Aborted"
COMMANDS = {  # command: (the states it is taken in, the state it leads to)
    "start": ({IDLE}, EXECUTE),
    "hold": ({EXECUTE}, HELD),
    "unhold": ({HELD}, EXECUTE),
    "stop": ({IDLE, EXECUTE, HELD}, STOPPING),
    "abort": ({IDLE, EXECUTE, HELD, STOPPING, STOPPED}, ABORTED),
    "reset": ({STOPPED, ABORTED}, IDLE),
    "mode": ({STOPPED, ABORTED}, None),               # the line stays where it is
}
PRODUCTION_ONLY = ("start", "reset")             # refused outside Production
ORCHESTRATORS = ("mas", "bt")
PRODUCT, BATCH, RESOURCE, TRANSPORT = "product", "batch", "resource", "transport"
MACHINES = (RESOURCE, TRANSPORT)                  # the agents with a machine of their own: a module, the table


class Gateway:
    """The line's state machine and its commands. ``state``: where it begins (Execute: the agents of a line
    already started admit their orders, as before there was a gateway). ``seconds``: how long an agent has to
    answer an order; ``module_seconds``: one that moves its module (stop, reset, a mode); ``stop_seconds``:
    how long after its answer a machine has to show Stopped before the line is aborted."""

    def __init__(self, transport, orchestrator: str = "mas", state: str = EXECUTE, seconds: float = 3.0,
                 module_seconds: float = 120.0, stop_seconds: float = 10.0):
        self.transport, self.orchestrator, self.state, self.seconds = transport, orchestrator, state, seconds
        self.module_seconds, self.stop_seconds = module_seconds, stop_seconds
        self.mode = PRODUCTION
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
                      only_taking: bool = False, arguments: dict | None = None, seconds: float | None = None) -> list[dict]:
        """The order to every agent of these kinds (``only_taking``: to those that take it, e.g. quarantine,
        which only some product agents do); each answer."""
        names = sorted(n for n, i in interfaces.items() if i.get("kind") in kinds
                       and (not only_taking or action in (i.get("controls") or ())))
        answers = await asyncio.gather(*(order(self.transport, n, action, by, why, seconds or self.seconds,
                                               **(arguments or {})) for n in names))
        return [{"agent": n, "action": action, "accepted": bool(a.get("accepted")),
                 **({"why": a["why"]} if a.get("why") and not a.get("accepted") else {})} for n, a in zip(names, answers)]

    # Commands ---------------------------------------------------------------------------------------------

    async def command(self, command: str, by: str, why: str, mode: str | None = None) -> dict:
        """Carry out a command (``mode``: the unit mode of the command ``mode``): its answer (accepted, the
        state now, each order and its answer)."""
        if not by or not why:
            return self._answer(command, by, why, False, "a command says who gives it and why")
        if command not in COMMANDS:
            return self._answer(command, by, why, False, f"no command {command!r}: {', '.join(COMMANDS)}")
        taken, target = COMMANDS[command]
        if self.state not in taken:
            return self._answer(command, by, why, False, f"{command} is not taken in {self.state}")
        if command in PRODUCTION_ONLY and self.mode != PRODUCTION:
            return self._answer(command, by, why, False, f"the line is in {self.mode}: {command} only in "
                                                         f"{PRODUCTION} (the mode command first)")
        if command == "mode" and mode not in UNIT_MODES:
            return self._answer(command, by, why, False, f"a unit mode: {', '.join(UNIT_MODES)}")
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
            orders = await self._abort_orders(by, why, found)
        elif command == "reset" and self.state == ABORTED:
            orders = (await self._orders(MACHINES, RECOVER, by, why, found, only_taking=True, seconds=self.module_seconds)
                      + await self._orders((PRODUCT,), QUARANTINE, by, why, found, only_taking=True)
                      + await self._orders((PRODUCT,), RESUME, by, why, found))
        elif command == "reset":
            orders = await self._orders(MACHINES, RECOVER, by, why, found, only_taking=True, seconds=self.module_seconds)
        elif command == "mode":
            orders = await self._orders(MACHINES, SET_MODE, by, why, found, only_taking=True,
                                        arguments={"mode": mode}, seconds=self.module_seconds)
            self.mode = mode                         # the modules that followed are in it; the others said why not
            command = f"mode {mode}"
        await self._enter(target or self.state)
        if target == STOPPING:
            self._watch = asyncio.ensure_future(self._until_stopped(by))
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

    async def _abort_orders(self, by: str, why: str, found: dict) -> list[dict]:
        """Units and batches paused, every machine aborted at once."""
        return (await self._orders((PRODUCT, BATCH), PAUSE, by, why, found)
                + await self._orders(MACHINES, ABORT, by, why, found, only_taking=True, arguments={"reason": why}))

    async def _until_stopped(self, by: str) -> None:
        """Stopping until no unit is left on the line; then every machine stopped, and Stopped once every
        one shows it; if one does not, Aborted."""
        while self.state == STOPPING:
            found = await self.interfaces()
            if not (await self.agents(found)).get(PRODUCT):
                why = "the line stopped: no unit left on it"
                orders = await self._orders(MACHINES, STOP_MODULE, by, why, found, only_taking=True,
                                            seconds=self.module_seconds)
                if self.state != STOPPING:                # aborted meanwhile
                    return
                missing = await self._not_stopped(orders)
                if self.state != STOPPING:
                    return
                if missing:
                    why = f"the line did not reach Stopped: {'; '.join(missing)}"
                    orders += await self._abort_orders(by, why, await self.interfaces())
                    await self._enter(ABORTED)
                    self._answer("aborted", by, why, True, "", orders)
                    await self.publish()
                    return
                await self._enter(STOPPED)
                self._answer("stopped", by, why, True, "", orders)
                await self.publish()
                return
            await asyncio.sleep(1.0)

    async def _not_stopped(self, orders: list[dict]) -> list[str]:
        """The machines that did not stop, and why: refused the order at once; Aborted at once; any other
        state still shown ``stop_seconds`` after the answers."""
        refused = [f"{o['agent']} refused: {o.get('why', '')}" for o in orders if not o["accepted"]]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.stop_seconds
        while True:
            ordered = {o["agent"] for o in orders}           # a machine's agent gone keeps its last state
            shown = {m["agent"]: m["state"] for m in await self.machines() if m["agent"] in ordered}
            aborted = [f"{a} is Aborted" for a, s in shown.items() if s == "Aborted"]
            other = [f"{a} is {s}" for a, s in shown.items() if s not in (None, "Stopped", "Aborted")]
            if refused or aborted or not other:
                return refused + aborted
            if loop.time() >= deadline or self.state != STOPPING:
                return other
            await asyncio.sleep(0.5)

    async def _enter(self, state: str) -> None:
        if state != self.state:
            self.state, self.since = state, time.time()
        await self.publish()

    def _answer(self, command: str, by: str, why: str, accepted: bool, refused: str, orders=()) -> dict:
        """The command's entry; ``not_followed``: the agents that did not carry out its order (and why), the
        command taken all the same (a resource with no module, a module an operator still holds)."""
        missed = [o for o in orders if not o["accepted"] and o["action"] != QUARANTINE]
        entry = {"command": command, "by": by, "why": why, "time": time.time(), "accepted": accepted,
                 "state": self.state, "mode": self.mode, **({"refused": refused} if refused else {}),
                 **({"not_followed": [f"{o['agent']}: {o.get('why', '')}" for o in missed]} if missed else {}),
                 "orders": list(orders)}
        self.commands.append(entry)
        del self.commands[:-50]
        return entry

    # Views ------------------------------------------------------------------------------------------------

    async def machines(self) -> list[dict]:
        """What the line's machines show (``resource/*/state``: a module's agent, the table's): each agent's
        machine state and unit mode, whether it takes work, by agent; the states coming up as the commands
        go down."""
        found = []
        for sample in await self.transport.latest("resource/*/state"):
            try:
                state = json.loads(sample.payload)
            except ValueError:
                continue
            machine, mode = state.get("module"), state.get("mode")
            # It takes work: not taken out, its machine in Execute (none: always), the line's mode Production.
            working = state.get("available") is not False and machine in (None, "Execute") and mode in (None, PRODUCTION)
            found.append({"agent": str(sample.key).rsplit("/", 2)[-2], "kind": state.get("kind", RESOURCE),
                          "state": machine, "mode": mode, "available": working})
        return sorted(found, key=lambda m: m["agent"])

    def view(self) -> dict:
        return {"state": self.state, "mode": self.mode, "since": self.since, "orchestrator": self.orchestrator,
                "commands": {c: self.state in taken and (c not in PRODUCTION_ONLY or self.mode == PRODUCTION)
                             for c, (taken, _) in COMMANDS.items()},
                "last": self.commands[-10:]}

    async def publish(self) -> None:
        await self.transport.publish("line/state", json.dumps(self.view()).encode(), keep=True, history=1)

    async def serve(self, port: int, host: str = "0.0.0.0"):
        """The HTTP interface; the runner (``await runner.cleanup()`` ends it)."""
        from aiohttp import web

        async def line(request):
            return web.json_response({**self.view(), "agents": await self.agents(), "machines": await self.machines()})

        async def body(request) -> dict:
            try:
                return await request.json()
            except ValueError:
                return {}

        async def command(request):
            data = await body(request)
            answer = await self.command(str(data.get("command", "")), str(data.get("by", "")), str(data.get("why", "")),
                                        mode=data.get("mode"))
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
