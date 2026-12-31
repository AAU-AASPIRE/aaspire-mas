"""The simulation service: lines of the web UI's simulation run on the agents' own code (``baby.simulate``), over HTTP.
A program of its own, for any computer that has aaspire-mas and planar-controller: it does not join the line's router, and
without ``--aas`` it reads no AAS and reaches no module, so it can run beside the line, or without one.

    GET  /simulate          {"service": "aaspire-mas", "workers": 8, "live": true, "stocks": true, "field": false, "commands": false}
    POST /simulate/runs     {"line": {...}, "seeds": [1, 2, 3], "log": [1]}: a JSON line per run as it ends (what a line
                            and a run are: ``baby.simulate``); ``log``: the seeds whose runs come with all that happened.
                            "follow": true asks for those as they are computed too; the lab's scheduler's service
                            (aaspire-tools, modsim) does so, this one's take too little time for it.
                            A caller who hangs up ends its runs.
    GET  /simulate/live     a WebSocket: a run at the wall clock's pace, told as it goes and taking orders (a module
                            unplugged, plugged in elsewhere, ...). First {"line": {...}, "seed": 1}, then the orders; back
                            come its rows (both: ``baby.live``). It ends with the connection.
    GET  /simulate/shadow   a WebSocket (with ``--aas``): the real modules' states and sensor values as they change,
                            {"modules": [...], "now": ...} (``field.Field.of``; this service's clock), all of them first.

    python -m aaspire_mas.simulation --http 8097 [--workers 8] [--aas http://localhost:8081 [--mqtt mqtt://localhost] [--commands]]

With ``--aas`` it follows the real modules that the AAS server describes, reading only (``field``): while somebody looks, or with ``--mqtt`` all
the time, telling of them on the broker (``stream``). A module of a live run
may follow one: "source": "shadow", "aas": its AAS. With ``--commands`` too, one may *be* the real module ("source": "real"): its
steps then **move the real axis**, once a person has pressed Reset; without it the service sends no module anything.

Each run is a process of its own, ``workers`` of them at a time for all callers together, first come first served; a live
one is beside them, ``LIVE`` at a time: it computes a small part of the time.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from typing import AsyncIterator

from aiohttp import web

from .baby import simulate
from .field import Field, FieldError
from .protocols.modules import ModuleError

ANY_ORIGIN = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "Content-Type",
              "Access-Control-Allow-Methods": "GET, POST, OPTIONS"}
SEEDS = 20                            # runs in one request at most
WAITING = 400                         # runs that may wait, of all callers together
LIVE = 4                              # live runs at a time
LIVE_S = 3600.0                       # and how long one may go on
GRACE_S = 20.0                        # a run ends itself when its computing is up; this long after, it is ended


def workers_here() -> int:
    """How many runs at a time leave this computer some room: a core each, two left free."""
    return max(1, min(8, (os.cpu_count() or 4) - 2))


class Runs:
    repeats = False                                   # whether a vial may have a step more than once (``simulate.problem``)

    def __init__(self, workers: int | None = None, wall: float | None = None, field: Field | None = None):
        """``wall``: the computing a run may take, s (None: as its line needs, ``simulate.wall_for``)."""
        self.workers, self.wall = workers or workers_here(), wall
        self.free = asyncio.Semaphore(self.workers)
        self.asked = 0                                # runs asked for that have not ended
        self.live = 0                                 # live runs under way
        self.field = field
        self.taken: set[str] = set()                  # the real modules that are part of a live run

    async def one(self, line: dict, seed: int, log: bool) -> dict:
        async with self.free:
            limit = self.wall or simulate.wall_for(line) + GRACE_S
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "aaspire_mas.baby.simulate", str(seed), *(["log"] if log else []),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            try:
                out, err = await asyncio.wait_for(process.communicate(json.dumps(line).encode()), limit)
            except asyncio.TimeoutError:
                return simulate.failed(seed, f"not finished after {limit:.0f} s of computing")
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
        if process.returncode:
            return simulate.failed(seed, (err.decode(errors="replace").strip().splitlines() or ["the run broke off"])[-1][:300])
        return json.loads(out)

    async def all(self, line: dict, seeds: list[int], log: list[int], follow: bool = False) -> AsyncIterator[dict]:
        """The line's runs, each as it ends; ``follow``: those with a log may be told before, as far as they are."""
        self.asked += len(seeds)
        tasks = [asyncio.ensure_future(self.one(line, seed, seed in log)) for seed in seeds]
        try:
            for ended in asyncio.as_completed(tasks):
                yield await ended
        finally:
            self.asked -= len(seeds)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def asked_for(data, repeats: bool = False) -> tuple[dict, list[int], list[int]]:
    """The line, the seeds and those to log; ValueError: why not."""
    if not isinstance(data, dict):
        raise ValueError("a request is an object with a line and seeds")
    line, seeds, log = data.get("line"), data.get("seeds", [1]), data.get("log", [])
    if why := simulate.problem(line, repeats):
        raise ValueError(why)
    whole = lambda found: isinstance(found, list) and all(type(s) is int and 0 <= s < 2 ** 31 for s in found)     # noqa: E731
    if not whole(seeds) or not whole(log) or not 1 <= len(seeds) <= SEEDS or len(set(seeds)) < len(seeds):
        raise ValueError(f"seeds: 1 to {SEEDS} different whole numbers; log: which of them")
    return line, seeds, log


def _order(text: str):
    """A caller's order; what is no JSON is passed on as what it is, for the run to refuse."""
    try:
        return json.loads(text)
    except ValueError:
        return {"do": text[:40]}


def _not_linked(runs: Runs, line: dict, linked: dict, real: set) -> str:
    """Why the line's modules cannot have their real ones, or nothing."""
    asked = [m for m in line["modules"] if m.get("source")]
    if not asked:
        return ""
    if runs.field is None:
        return "this service follows no real modules (it was started without --aas)"
    if len(linked) < len(asked):
        return "every module with a real one names its AAS, each another"
    if real and not runs.field.commands:
        return "this service only follows the real modules: none of them can be part of a run (--commands)"
    if real & runs.taken:
        return f"{linked[min(real & runs.taken)]} is part of another run already"
    return ""


def application(runs: Runs) -> web.Application:
    async def about(_request):
        return web.json_response({"service": "aaspire-mas", "workers": runs.workers, "live": True, "stocks": True,
                                  "field": runs.field is not None, "commands": runs.field is not None and runs.field.commands})

    async def run(request):
        try:
            line, seeds, log = asked_for(data := await request.json(), runs.repeats)
        except ValueError as e:                       # (JSON's own errors are ValueErrors too)
            return web.json_response({"error": str(e)}, status=400)
        if runs.asked + len(seeds) > WAITING:
            return web.json_response({"error": "too many runs are waiting already"}, status=503)
        response = web.StreamResponse(headers={"Content-Type": "application/x-ndjson", **ANY_ORIGIN})
        await response.prepare(request)
        found = runs.all(line, seeds, log, data.get("follow") is True)
        try:
            async for ended in found:
                await response.write(json.dumps(ended, separators=(",", ":")).encode() + b"\n")
            await response.write_eof()
        except ConnectionResetError:
            pass                                      # the caller has gone
        finally:
            await found.aclose()
        return response

    async def live(request):
        socket = web.WebSocketResponse(heartbeat=20.0, max_msg_size=1 << 20)
        await socket.prepare(request)

        async def refused(why: str):
            await socket.send_json({"error": why})
            await socket.close()
            return socket
        try:
            line, [seed], _ = asked_for({"seeds": [1], **(given := await socket.receive_json(timeout=10)),
                                         **({"seeds": [given["seed"]]} if "seed" in given else {})})
        except (ValueError, TypeError, asyncio.TimeoutError) as e:
            return await refused(str(e) or "no line given")
        if runs.live >= LIVE:
            return await refused(f"{LIVE} live runs are under way already")
        linked = {m["aas"]: m["id"] for m in line["modules"] if m.get("source") and isinstance(m.get("aas"), str)}
        real = {m["aas"] for m in line["modules"] if m.get("source") == "real" and isinstance(m.get("aas"), str)}
        if why := _not_linked(runs, line, linked, real):
            return await refused(why)
        runs.live += 1
        runs.taken |= real
        process = watch = None
        others: set[asyncio.Task] = set()
        try:
            if linked:
                watch = runs.field.watch()
                known = {found["aas"]: found for found in await anext(watch)}
                line["live"] = {**line.get("live", {}), "field": {id: known.get(aas) or runs.field.of(aas) for aas, id in linked.items()}}
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "aaspire_mas.baby.simulate", str(seed), "live", limit=1 << 26,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            process.stdin.write(json.dumps(line).encode() + b"\n")

            async def tell(order) -> None:
                process.stdin.write(json.dumps(order).encode() + b"\n")
                await process.stdin.drain()

            async def orders() -> None:
                async for message in socket:
                    if message.type == web.WSMsgType.TEXT:
                        order = message.json(loads=_order)
                        if not isinstance(order, dict) or order.get("do") not in ("field", "answer"):      # (ours)
                            await tell(order)

            async def follow() -> None:
                async for found in watch:
                    for one in found:
                        if one["aas"] in linked:
                            await tell({"do": "field", "id": linked[one["aas"]], "real": one})

            async def do(ask: dict) -> None:
                """A real module's step, or its way to Execute, on the real module."""
                aas = next(aas for aas in real if linked[aas] == ask["id"])
                try:
                    done = await (runs.field.bring_up(aas) if ask["what"] == "bring up" else runs.field.run(aas))
                    await tell({"do": "answer", "n": ask["n"], "ok": True, **({"results": done} if ask["what"] == "run" else {})})
                except (ModuleError, RuntimeError, KeyError, ValueError, OSError, asyncio.TimeoutError) as e:
                    await tell({"do": "answer", "n": ask["n"], "ok": False, "why": str(e) or type(e).__name__,
                                "state": getattr(e, "state", None)})

            def beside(doing) -> None:
                task = asyncio.ensure_future(doing)
                others.add(task)
                task.add_done_callback(others.discard)

            async def rows() -> None:
                async for row in process.stdout:
                    if row.startswith(b'{"ask":'):
                        beside(do(json.loads(row)["ask"]))
                    else:
                        await socket.send_str(row.decode().rstrip())
            if watch is not None:
                beside(follow())
            errors = asyncio.ensure_future(process.stderr.read())
            both = [asyncio.ensure_future(orders()), asyncio.ensure_future(rows())]
            done, going = await asyncio.wait(both, timeout=LIVE_S, return_when=asyncio.FIRST_COMPLETED)
            for task in going:
                task.cancel()
            await asyncio.gather(*going, return_exceptions=True)
            if both[1] in done and not socket.closed and await process.wait():
                said = (await errors).decode(errors="replace").strip().splitlines()
                await socket.send_json({"error": (said or ["the run broke off"])[-1][:300]})
            elif not done:
                await socket.send_json({"error": f"a live run ends after {LIVE_S / 60:.0f} minutes"})
        except FieldError as e:
            return await refused(str(e))
        except ConnectionResetError:
            pass                                      # the caller has gone
        finally:
            runs.live -= 1
            for task in others:
                task.cancel()
            await asyncio.gather(*others, return_exceptions=True)
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()
            for aas in real:                          # free for others again
                runs.taken.discard(aas)
                await runs.field.let_go(aas)
            if watch is not None:
                await watch.aclose()
        await socket.close()
        return socket

    async def shadow(request):
        socket = web.WebSocketResponse(heartbeat=20.0)
        await socket.prepare(request)
        if runs.field is None:
            await socket.send_json({"error": "this service follows no real modules (it was started without --aas)"})
            await socket.close()
            return socket
        watch = runs.field.watch()

        async def tell() -> None:
            async for found in watch:
                await socket.send_json({"modules": found, "now": round(time.time(), 2)})
        telling = asyncio.ensure_future(tell())
        try:
            hung_up = asyncio.ensure_future(socket.receive())
            await asyncio.wait({telling, hung_up}, return_when=asyncio.FIRST_COMPLETED)
            hung_up.cancel()
            if telling.done() and (why := telling.exception()) is not None and not isinstance(why, ConnectionResetError):
                await socket.send_json({"error": str(why) if isinstance(why, FieldError) else f"{type(why).__name__}: {why}"})
        except ConnectionResetError:
            pass
        finally:
            telling.cancel()
            await asyncio.gather(telling, return_exceptions=True)
            await watch.aclose()
        await socket.close()
        return socket

    @web.middleware
    async def cors(request, handler):
        response = web.Response() if request.method == "OPTIONS" else await handler(request)
        if not response.prepared:                     # (one sent as it comes has them already)
            response.headers.update(ANY_ORIGIN)
        return response

    app = web.Application(middlewares=[cors])
    app.add_routes([web.get("/simulate", about), web.get("/simulate/live", live), web.get("/simulate/shadow", shadow), web.post("/simulate/runs", run), web.options("/simulate/runs", run)])
    return app


async def serve(runs: Runs, port: int, host: str = "0.0.0.0") -> web.AppRunner:
    # A handler is cancelled when its caller hangs up: its runs end, and the next caller's begin.
    runner = web.AppRunner(application(runs), handler_cancellation=True)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    return runner


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aaspire_mas.simulation", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--http", type=int, default=8097)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--workers", type=int, help="runs at a time (default: the cores less two, 8 at most)")
    parser.add_argument("--aas", help="follow the real modules that this AAS server describes (reading only)")
    parser.add_argument("--mqtt", metavar="URL", help="with --aas: follow them all the time and tell of them on this broker, e.g. mqtt://localhost (stream.py)")
    parser.add_argument("--line", default="lab", help="the line in the topics, aaspire/<line>/module/...")
    parser.add_argument("--commands", action="store_true",
                        help="with --aas: a real module may be part of a live run (it moves; somebody stands at it)")
    args = parser.parse_args(argv)
    if args.commands and not args.aas:
        parser.error("--commands needs --aas")
    if args.mqtt and not args.aas:
        parser.error("--mqtt needs --aas")
    from .baby import planar_port  # noqa: F401  (planar-controller there? said now, not at the first run)

    async def run() -> None:
        runs = Runs(args.workers, field=Field(args.aas, args.commands) if args.aas else None)
        runner = await serve(runs, args.http, args.host)
        print(f"the simulation service on http://{args.host}:{args.http}/simulate, {runs.workers} runs at a time"
              + (f"; the real modules of {args.aas}" + (", COMMANDED" if args.commands else ", read only") if args.aas else ""), flush=True)
        stream = None
        if args.mqtt:
            from planar.mqtt_publisher import connect
            from .stream import ModuleStream
            client = connect(args.mqtt, client_id=f"aaspire-modules-{args.line}")
            stream = asyncio.ensure_future(ModuleStream(runs.field, client, f"aaspire/{args.line}/module").run())
        try:
            await (stream or asyncio.Event().wait())
        finally:
            if stream:
                stream.cancel()
                await asyncio.gather(stream, return_exceptions=True)
                client.loop_stop()
                client.disconnect()
            await runner.cleanup()
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
