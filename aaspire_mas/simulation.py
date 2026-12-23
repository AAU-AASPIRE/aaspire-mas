"""The simulation service: lines of the web UI's simulation run on the agents' own code (``baby.simulate``), over HTTP.
A program of its own, for any computer that has aaspire-mas and planar-controller: it does not join the line's router,
reads no AAS and reaches no module, so it can run beside the line, or without one.

    GET  /simulate          {"service": "aaspire-mas", "workers": 8}
    POST /simulate/runs     {"line": {...}, "seeds": [1, 2, 3], "log": [1]}: a JSON line per run as it ends (what a line
                            and a run are: ``baby.simulate``); ``log``: the seeds whose runs come with all that happened.
                            A caller who hangs up ends its runs.

    python -m aaspire_mas.simulation --http 8097 [--workers 8]

Each run is a process of its own, ``workers`` of them at a time for all callers together, first come first served.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import AsyncIterator

from aiohttp import web

from .baby import simulate

ANY_ORIGIN = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "Content-Type",
              "Access-Control-Allow-Methods": "GET, POST, OPTIONS"}
SEEDS = 20                            # runs in one request at most
WAITING = 400                         # runs that may wait, of all callers together
GRACE_S = 20.0                        # a run ends itself when its computing is up; this long after, it is ended


def workers_here() -> int:
    """How many runs at a time leave this computer some room: a core each, two left free."""
    return max(1, min(8, (os.cpu_count() or 4) - 2))


class Runs:
    def __init__(self, workers: int | None = None, wall: float | None = None):
        """``wall``: the computing a run may take, s (None: as its line needs, ``simulate.wall_for``)."""
        self.workers, self.wall = workers or workers_here(), wall
        self.free = asyncio.Semaphore(self.workers)
        self.asked = 0                                # runs asked for that have not ended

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

    async def all(self, line: dict, seeds: list[int], log: list[int]) -> AsyncIterator[dict]:
        """The line's runs, each as it ends."""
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


def asked_for(data) -> tuple[dict, list[int], list[int]]:
    """The line, the seeds and those to log; ValueError: why not."""
    if not isinstance(data, dict):
        raise ValueError("a request is an object with a line and seeds")
    line, seeds, log = data.get("line"), data.get("seeds", [1]), data.get("log", [])
    if why := simulate.problem(line):
        raise ValueError(why)
    whole = lambda found: isinstance(found, list) and all(type(s) is int and 0 <= s < 2 ** 31 for s in found)     # noqa: E731
    if not whole(seeds) or not whole(log) or not 1 <= len(seeds) <= SEEDS or len(set(seeds)) < len(seeds):
        raise ValueError(f"seeds: 1 to {SEEDS} different whole numbers; log: which of them")
    return line, seeds, log


def application(runs: Runs) -> web.Application:
    async def about(_request):
        return web.json_response({"service": "aaspire-mas", "workers": runs.workers})

    async def run(request):
        try:
            line, seeds, log = asked_for(await request.json())
        except ValueError as e:                       # (JSON's own errors are ValueErrors too)
            return web.json_response({"error": str(e)}, status=400)
        if runs.asked + len(seeds) > WAITING:
            return web.json_response({"error": "too many runs are waiting already"}, status=503)
        response = web.StreamResponse(headers={"Content-Type": "application/x-ndjson", **ANY_ORIGIN})
        await response.prepare(request)
        found = runs.all(line, seeds, log)
        try:
            async for ended in found:
                await response.write(json.dumps(ended, separators=(",", ":")).encode() + b"\n")
            await response.write_eof()
        except ConnectionResetError:
            pass                                      # the caller has gone
        finally:
            await found.aclose()
        return response

    @web.middleware
    async def cors(request, handler):
        response = web.Response() if request.method == "OPTIONS" else await handler(request)
        if not response.prepared:                     # (one sent as it comes has them already)
            response.headers.update(ANY_ORIGIN)
        return response

    app = web.Application(middlewares=[cors])
    app.add_routes([web.get("/simulate", about), web.post("/simulate/runs", run), web.options("/simulate/runs", run)])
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
    args = parser.parse_args(argv)
    from .baby import planar_port  # noqa: F401  (planar-controller there? said now, not at the first run)

    async def run() -> None:
        runs = Runs(args.workers)
        runner = await serve(runs, args.http, args.host)
        print(f"the simulation service on http://{args.host}:{args.http}/simulate, {runs.workers} runs at a time", flush=True)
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
