"""How a resource agent carries out a step it won: create the skill if it is only described, then
run it.

- **Reconfiguring** (``reconfigure``): the module's AAS and its components' from the AAS server,
  ``modsync``'s reconfiguration of the running program over FORTE's management protocol (a new
  composite skill created online, verified by reading it back), the skill recorded as Built with its
  interface, and the changed submodels put back on the AAS server. FORTE's management port is on the
  host of the module's OPC UA endpoint.
- **Running** a skill, one of two ways:
  - ``HeldExecutor`` (``held``; the agents' default, ``--executor opcua``): straight to the module's OPC UA server with
    ``modlink``, from the module's AAS, the module occupied by its agent from its start-up on;
  - ``OpcUaExecutor``: the same, occupied for each step alone (occupy, bring the module to Execute, start the skill,
    wait for its end, release: ``--executor opcua-step``);
  - ``DmpExecutor``: through the AAS server, the module's Operations invoked there and carried to its
    OPC UA methods by the DMP, the module's and the skill's state read from the time series the DMP
    writes (InfluxDB): one way in for every client, every call in the module's log, slower;
  - ``SimulatedExecutor``: no module, the time a skill takes on the clock (tests, a demo without
    hardware, the simulation), and a simulated PackML state (``SimulatedModule``).

Each also gives its agent the module's state (``aaspire_mas.protocols.modules.ModulePort``):
``bring_up`` (to Execute, in the agent's start-up and on a ``recover`` order) and ``watch`` (each change);
``stop`` (to Stopped, the line stopped) and ``set_mode`` (stopped, then the line's unit mode set); ``abort`` (at
once, under the session that runs a skill then). A step never clears an aborted module: a person's reset does.

``simulated_reconfigure`` stands in for a reconfiguration with no module: the described skills are
marked built in the agent's AAS.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import contextmanager
import csv
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from aaspire_mas import clock
from aaspire_mas.protocols.cnp import InQuestion
from aaspire_mas.protocols.handover import lifting
from aaspire_mas.protocols.modules import EXECUTE as MODULE_EXECUTE, UNREACHABLE, ModuleError, SimulatedModule

from .aas import Offer

MANAGEMENT_PORT = 61499
RUNNING_STATES = (1, 2)           # a skill's states while it runs (modlink.codes.SkillState: Running, Stopping)
OCCUPY_SECONDS = 10.0             # how long a step waits for a module somebody else occupies for a moment (the web UI)
HMI = Path(__file__).resolve().parents[3] / "aaspire-tools"           # modlink, in aaspire-tools beside this repository


class Failed(RuntimeError):
    """A step that could not be carried out."""


class CutOff(Failed, InQuestion):
    """A step that was begun and whose end is not known: it is not done again."""


def end_unknown(error: BaseException) -> bool:
    """Whether a skill's run ended without the module saying how: the link lost, or no end in time (not: refused, or not
    in Execute, with nothing begun). A start that got no answer counts: it may have been carried out."""
    if isinstance(error, (OSError, asyncio.TimeoutError)):
        return True
    return bool(getattr(getattr(error, "answer", None), "transport_error", None))


async def until_no_skill_runs(states: Callable[[], dict[str, int]], every: float = 0.2) -> None:
    """Until none of the module's skills (``states``: their states now) is Running or Stopping."""
    while any(state in RUNNING_STATES for state in states().values()):
        await clock.current().sleep(every)


@dataclass
class Result:
    skill: str
    results: dict = field(default_factory=dict)
    reconfigured: list[str] = field(default_factory=list)    # what a reconfiguration did, if one ran


def rebuild(module: dict, components: list[dict], host: str, port: int = MANAGEMENT_PORT,
            trigger: str = "agent") -> tuple[list[str], dict]:
    """Create on the running module what its AAS (``module``, with its ``components``) describes and the
    program lacks, and record it: what was done, and the module's AAS afterwards (the skill Built, with
    its interface; its capabilities derived anew). Blocking: run it in a thread."""
    from iec61499_mgmt.protocol import Client
    from modsync.desired import read, reconfigure as online, record
    with Client(host, port) as client:
        done, after = online(client, host, port, module, components)
        if done and done[0].startswith("the program is what"):
            return done, module
        recorded, _ = record(module, after, done, trigger, components)
        # What the module offers now that the skill is built, read again with its interface.
        assert read(client, host, port, recorded, components).differences.empty
    return done, recorded


def reconfigure(server: str, module_id_short: str, host: str, port: int = MANAGEMENT_PORT) -> list[str]:
    """``rebuild`` the module whose AAS is on ``server``, and put the AAS back (blocking)."""
    from modsync.sources import load, store
    module, components = load(server, module_id_short)
    done, recorded = rebuild(module, components, host, port)
    if recorded is not module:
        done.append(f"recorded: {store(server, recorded, module)}")
    return done


async def simulated_reconfigure(agent, seconds: float = 0.1) -> list[str]:
    """A reconfiguration with no module: every skill described in the agent's AAS becomes Built."""
    import copy
    await clock.current().sleep(seconds)
    agent.module = copy.deepcopy(agent.module)
    skills = next(s for s in agent.module["submodels"] if s.get("idShort") == "Skills")
    built = []
    for skill in skills.get("submodelElements") or []:
        if not isinstance(skill.get("value"), list):
            continue
        deployment = next((e for e in skill["value"] if e.get("idShort") == "Deployment"), None)
        if deployment is not None and deployment.get("value") == "Described":
            deployment["value"] = "Built"
            built.append(skill["idShort"])
    agent.executor = agent.executor_for(agent.module)
    return [f"built {name} (simulated)" for name in built]


class Executor:
    """Runs a skill of one module. ``lifted``: called when the module has the product off its shuttle, the skill still
    running (``aaspire_mas.protocols.handover``), by an executor that sees it."""

    lifted: Callable[[], None] | None = None

    async def run(self, offer: Offer, session: str) -> Result:          # pragma: no cover (an interface)
        raise NotImplementedError


class SimulatedExecutor(Executor):
    """No module: a skill takes ``seconds``; ``fail`` names skills that fail; ``results`` what a skill
    reports, by its name (its outputs by name, e.g. an inspection's {"Passed": True}), or a function of the offer;
    ``lifts``: after how many seconds a skill, by its name, has the product off its shuttle."""

    def __init__(self, seconds: float = 0.2, fail: tuple[str, ...] = (), results: dict[str, dict] | None = None,
                 module: SimulatedModule | None = None, lifts: dict[str, float] | None = None):
        self.seconds, self.fail, self.ran, self.lifts = seconds, fail, [], lifts or {}
        self.results = results or {}
        self.module = module or SimulatedModule(seconds=0.05)

    async def bring_up(self, session: str, timeout: float) -> int:
        return await self.module.bring_up(session, timeout)

    async def abort(self, why: str = "") -> str | None:
        return await self.module.abort(why)

    async def stop(self, session: str, timeout: float) -> int:
        return await self.module.stop(session, timeout)

    async def set_mode(self, session: str, mode: int, timeout: float) -> int:
        return await self.module.set_mode(session, mode, timeout)

    async def at_rest(self) -> None:
        await self.module.at_rest()

    def connection(self, connected: bool) -> None:
        self.module.connection(connected)

    def watch(self):
        return self.module.watch()

    async def run(self, offer: Offer, session: str) -> Result:
        if self.module.state != MODULE_EXECUTE:
            raise Failed(f"the module is not in Execute ({self.module.state})")
        await lifting(self.module.work(self.seconds), self.lifts.get(offer.skill), self.lifted)
        if self.module.state != MODULE_EXECUTE:              # aborted or unplugged meanwhile, as over OPC UA
            raise CutOff(f"the module left Execute during {offer.skill} ({self.module.state})")
        self.ran.append((offer.skill, dict(offer.arguments)))
        if offer.skill in self.fail:
            raise Failed(f"{offer.skill} failed (simulated)")
        found = self.results.get(offer.skill, {})
        return Result(offer.skill, dict(found(offer) if callable(found) else found))


class SimulatedInspection:
    """What an inspection module's skills report with no module: every unit passes, but the next after ``FailNext``
    and every nth (``every``, or ``FailEvery``'s ``Vials``; 0: none), as the module's camera service forces them."""

    def __init__(self, every: int = 0):
        self.every, self.armed, self.seen, self.image = every, False, 0, 0

    @property
    def results(self) -> dict:
        return {"Inspection": self, "FailNext": self, "FailEvery": self}

    def __call__(self, offer: Offer) -> dict:
        if offer.skill == "FailNext":
            self.armed = True
            return {}
        if offer.skill == "FailEvery":
            self.every, self.armed, self.seen = int(offer.arguments.get("Vials", 0)), False, 0
            return {}
        self.seen, self.image = self.seen + 1, self.image + 1
        forced = self.armed or (self.every > 0 and self.seen % self.every == 0)
        self.armed = False
        return {"Passed": not forced, "ImageNo": self.image, "Forced": forced}


def simulated_fill(offer: Offer) -> dict:
    """What a filling module's skill reports with no module: the weight of the volume it was asked for, as water. The unit judges
    it, and its process graph goes on by that."""
    volume = offer.arguments.get("Volume")                 # the skill's input (aas-model, filling_module)
    return {} if volume is None else {"FillWeight": float(volume)}


class OpcUaExecutor(Executor):
    """Runs a skill over the module's OPC UA server (modlink), from the module's AAS environment."""

    def __init__(self, module: dict, components: list[dict] = (), timeout: float = 180.0):
        if str(HMI) not in sys.path:
            sys.path.insert(0, str(HMI))
        from modlink.aas import Environment, describe
        shell = module["assetAdministrationShells"][0]
        others = [s for env in components for s in env["submodels"]]
        self.resource = describe(Environment(shell, module["submodels"], others))
        self.timeout = timeout
        self._occupying = None               # the module as this executor occupies it now: an abort goes through it

    @property
    def host(self) -> str:
        return urllib.parse.urlsplit(self.resource.endpoint).hostname

    @contextmanager
    def _occupied_as(self, module):
        """``module``, occupied: what an ordered abort goes through meanwhile (only its occupant may abort it)."""
        self._occupying = module
        try:
            yield module
        finally:
            if self._occupying is module:
                self._occupying = None

    async def abort(self, why: str = "", session: str = "abort") -> str | None:
        """The module aborted at once: under the session that occupies it (a skill that runs, a bring-up), else
        occupied for the call and released after; None, or why not."""
        from modlink import Module
        if self._occupying is not None:
            answer = await self._occupying.command("Abort", check=False)
            if answer.accepted:
                return None
            if self._occupying is not None:                       # still occupied: why it was refused is the answer
                return f"Abort refused ({answer.transport_error or f'ErrorID {answer.error_id}'})"
        async with self.resource.connect() as link:
            if not await link.wait_connected(10):
                return f"{self.resource.endpoint} does not answer"
            module = Module(link, self.resource.root, session=session, resource=self.resource)
            if not (await module.occupy(check=False)).accepted:
                return "occupied by another session"
            try:
                answer = await module.command("Abort", check=False)
            finally:
                await module.release(check=False)
            return None if answer.accepted else f"Abort refused (ErrorID {answer.error_id})"

    async def bring_up(self, session: str, timeout: float) -> int:
        """Occupy the module, bring it to Execute (Clear, Reset, Start as it needs), release it."""
        from modlink import Module
        async with self.resource.connect() as link:
            if not await link.wait_connected(10):
                raise ModuleError(f"{self.resource.endpoint} does not answer", UNREACHABLE)
            module = Module(link, self.resource.root, session=session, resource=self.resource)
            answer = await module.occupy(check=False)
            if not answer.accepted:
                raise ModuleError(f"occupied by another session (ErrorID {answer.error_id})", module.state)
            try:
                with self._occupied_as(module):
                    await module.bring_to_execute(timeout)
            except (RuntimeError, asyncio.TimeoutError) as e:
                raise ModuleError(str(e) or "it did not reach Execute", module.state) from e
            finally:
                await module.release(check=False)
            return module.state

    async def _occupied(self, session: str, timeout: float, act) -> int:
        """``act(module)`` on the module occupied under ``session`` (released after); its state then."""
        from modlink import Module
        async with self.resource.connect() as link:
            if not await link.wait_connected(10):
                raise ModuleError(f"{self.resource.endpoint} does not answer", UNREACHABLE)
            module = Module(link, self.resource.root, session=session, resource=self.resource)
            answer = await module.occupy(check=False)
            if not answer.accepted:
                raise ModuleError(f"occupied by another session (ErrorID {answer.error_id})", module.state)
            try:
                with self._occupied_as(module):
                    await act(module)
            except (RuntimeError, asyncio.TimeoutError) as e:
                raise ModuleError(str(e) or "it did not get there", module.state) from e
            finally:
                await module.release(check=False)
            return module.state

    async def stop(self, session: str, timeout: float) -> int:
        """The module to Stopped (its Stopping procedure runs)."""
        return await self._occupied(session, timeout, lambda module: module.bring_to_stopped(timeout))

    async def set_mode(self, session: str, mode: int, timeout: float) -> int:
        """Stopped, then in the unit mode ``mode``."""
        return await self._occupied(session, timeout, lambda module: module.put_in_mode(mode, timeout))

    async def watch(self):
        """The module's state now and each change; Unreachable while its server is gone."""
        from modlink.codes import as_int
        from modlink.module import Paths
        path = Paths(self.resource).module_state()
        async with self.resource.connect() as link:
            if not await link.wait_connected(10):
                yield UNREACHABLE, f"{self.resource.endpoint} does not answer"
            else:
                yield as_int(link.value(self.resource.root, path)), "connected"
            async for change in link.changes(self.resource.root):
                if not change.path:
                    if not change.connected:
                        yield UNREACHABLE, f"{self.resource.endpoint}: the connection was lost"
                    else:
                        yield as_int(link.value(self.resource.root, path)), "connected again"
                elif change.path == path:
                    yield as_int(change.value), ""

    async def at_rest(self) -> None:
        """Until none of the module's skills runs; raises while it does not answer."""
        from modlink import Module
        async with self.resource.connect() as link:
            if not await link.wait_connected(10):
                raise ModuleError(f"{self.resource.endpoint} does not answer", UNREACHABLE)
            module = Module(link, self.resource.root, session="", resource=self.resource)

            def states() -> dict[str, int]:
                if not link.connected:
                    raise ModuleError(f"{self.resource.endpoint}: the connection was lost", UNREACHABLE)
                return {name: module.skill_state(name) for name in self.resource.skills}
            await until_no_skill_runs(states)

    async def _occupy(self, module) -> None:
        """The module occupied for a step, waiting ``OCCUPY_SECONDS`` for whoever has it."""
        until = time.monotonic() + OCCUPY_SECONDS
        while not (answer := await module.occupy(check=False)).accepted:
            if answer.transport_error or time.monotonic() > until:
                raise Failed(f"{self.resource.id_short} is not free: Occupy refused "
                             f"({answer.transport_error or f'ErrorID {answer.error_id}'})")
            await asyncio.sleep(0.2)

    async def run(self, offer: Offer, session: str) -> Result:
        from modlink import Module, ModuleState
        skill = self.resource.skills.get(offer.skill)
        if skill is None:
            raise Failed(f"{self.resource.id_short} has no skill {offer.skill} on its interface")
        async with self.resource.connect() as link:
            await link.wait_connected(10)
            module = Module(link, self.resource.root, session=session, resource=self.resource)
            await self._occupy(module)
            try:
                with self._occupied_as(module):
                    if await module.wait_state(*ModuleState, timeout=10) in (ModuleState.ABORTING, ModuleState.ABORTED):
                        raise Failed(f"{self.resource.id_short} is Aborted: cleared only by a person's reset")
                    await module.bring_to_execute()
                    try:
                        run = await module.run(skill.name, *skill.arguments(offer.arguments), timeout=self.timeout)
                    except Exception as e:
                        raise (CutOff if end_unknown(e) else Failed)(f"{offer.skill}: {type(e).__name__}: {e}") from e
            finally:
                await module.release(check=False)
        return ended(offer, run)


def ended(offer: Offer, run) -> Result:
    """A run's result (``modlink.module.Run``); Failed, or CutOff where it was aborted under way."""
    if run.succeeded:
        return Result(offer.skill, dict(run.results))
    raise (CutOff if int(run.state) == ABORTED else Failed)(
        f"{offer.skill} ended {run.state.name if hasattr(run.state, 'name') else run.state} (ErrorID {run.error_id})")


# The PackML module states and the skill states the module rules number (modgen.library).
STOPPED, IDLE, EXECUTE, ABORTED_MODULE = 2, 4, 6, 9
# The module's state and unit mode as its series hold them: by name, in capitals (modreg since 17 Dec, as the
# modules of aas-model write theirs); read back as the module's number (PackTags' numbering). Rows written
# before hold the number itself.
PACKML_NUMBERS = {name: number for number, name in enumerate(
    ("UNDEFINED", "CLEARING", "STOPPED", "STARTING", "IDLE", "SUSPENDED", "EXECUTE", "STOPPING", "ABORTING", "ABORTED",
     "HOLDING", "HELD", "UNHOLDING", "SUSPENDING", "UNSUSPENDING", "RESETTING", "COMPLETING", "COMPLETE"))}
UNIT_MODE_NUMBERS = {"INVALID": 0, "PRODUCTION": 1, "MAINTENANCE": 2, "MANUAL": 3}
NAMED_FIELDS = {"PackMLState": PACKML_NUMBERS, "PackMLMode": UNIT_MODE_NUMBERS}
# The module's own series: ``module_state`` since its state is written by name (modreg, 17 Dec: a measurement of
# its own, InfluxDB keeping a field's type per measurement), ``state_module`` for a module registered before.
MODULE_SERIES = ("module_state", "state_module")
SUCCEEDED, FAILED, ABORTED = 3, 4, 5
SECRETS = Path(__file__).resolve().parents[3] / "deploy" / "aas" / ".env"


class DmpExecutor(Executor):
    """Runs a skill through the AAS server: each command an Operation of the module's Skills submodel
    (``<Skill>.Start.Start``, ``Occupy.Start.Start``, ...), invoked there and carried by the DMP to the
    module's OPC UA method; the state read from the series the DMP writes to InfluxDB. The series are
    named as the DMP names them today: ``module_state`` (``PackMLState``, by name: read as its number; or
    ``state_module``, by number, for a module registered before 17 Dec),
    ``state_<skill>``
    (``<Skill>_State``, ``<Skill>_Result_<name>``); the Variables submodel says which (to be read from
    there). InfluxDB is ``influx``, else ``INFLUX_URL`` (the lab stack's container sets it), else this
    computer's."""

    sees_loss = False                    # a module unplugged keeps its last state in the series

    def __init__(self, module: dict, server: str, influx: str | None = None, token: str | None = None,
                 org: str = "ap2030", bucket: str = "ap2030", timeout: float = 180.0, poll: float = 0.5):
        self.module, self.server = module, server.rstrip("/")
        self.influx = (influx or os.environ.get("INFLUX_URL") or "http://localhost:8086").rstrip("/")
        self.token = token or os.environ.get("INFLUX_TOKEN") or self._token()
        self.org, self.bucket, self.timeout, self.poll = org, bucket, timeout, poll
        self.asset = module["assetAdministrationShells"][0]["idShort"]
        self.skills = next(s for s in module["submodels"] if s.get("idShort") == "Skills")
        self._session: str | None = None                # what occupies the module now: an abort goes under it

    @staticmethod
    def _token() -> str | None:
        """The lab stack's InfluxDB token (deploy/aas/.env, written by deploy/aas.py; not committed)."""
        if SECRETS.exists():
            return next((line.partition("=")[2] for line in SECRETS.read_text(encoding="utf-8").splitlines()
                         if line.startswith("INFLUX_TOKEN=")), None)
        return None

    def _post(self, url: str, body: dict, headers: dict | None = None) -> bytes:
        request = urllib.request.Request(url, json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json", **(headers or {})})
        with urllib.request.urlopen(request, timeout=self.timeout) as answer:
            return answer.read()

    def invoke(self, path: str, **inputs) -> dict:
        """An Operation of the Skills submodel (``Skill.Start.Start``) with ``inputs``; its outputs. A skill's Start
        answers when its run has ended, so the AAS server is given as long for it as the run itself."""
        operation = self.skills
        for step in path.split("."):
            operation = next(e for e in (operation.get("submodelElements") or operation.get("value") or [])
                             if e.get("idShort") == step)
        types = {v["value"]["idShort"]: v["value"]["valueType"] for v in operation.get("inputVariables") or []}
        body = {"inputArguments": [{"value": {"modelType": "Property", "idShort": k, "valueType": types[k],
                                              "value": str(v)}} for k, v in inputs.items() if k in types],
                "inoutputArguments": [], "clientTimeoutDuration": f"PT{self.timeout:.0f}S"}
        sm = base64.urlsafe_b64encode(self.skills["id"].encode()).decode().rstrip("=")
        found = json.loads(self._post(f"{self.server}/submodels/{sm}/submodel-elements/{path}/invoke", body))
        return {v["value"]["idShort"]: v["value"].get("value") for v in found.get("outputArguments") or []}

    def rows(self, measurement: str | tuple[str, ...], since: datetime, field_: str | None = None) -> list[dict]:
        """The rows of a series of this module since ``since`` (``measurement``: one, or any of several), oldest
        first: time, field, value."""
        only = f' and r["_field"] == "{field_}"' if field_ else ""
        names = (measurement,) if isinstance(measurement, str) else measurement
        which = " or ".join(f'r["_measurement"] == "{m}"' for m in names)
        flux = (f'from(bucket: "{self.bucket}") |> range(start: {since.strftime("%Y-%m-%dT%H:%M:%S.%fZ")}) '
                f'|> filter(fn: (r) => ({which}) and r["asset"] == "{self.asset}"{only})')
        text = self._post(f"{self.influx}/api/v2/query?org={self.org}", {"query": flux},
                          {"Authorization": f"Token {self.token}", "Accept": "application/csv"}).decode()
        table = [row for row in csv.reader(text.splitlines()) if row]
        header = next((row for row in table if "_field" in row), [])
        at = {name: i for i, name in enumerate(header)}
        found = []
        for row in table:
            if row == header or len(row) != len(header):
                continue
            try:
                value = float(row[at["_value"]])
            except ValueError:
                value = row[at["_value"]]
                value = NAMED_FIELDS.get(row[at["_field"]], {}).get(value.upper(), value)
            found.append({"time": row[at["_time"]], "field": row[at["_field"]], "value": value})
        return sorted(found, key=lambda r: r["time"])

    def wait(self, measurement: str, field_: str, wanted, since: datetime) -> float:
        """Until a row of ``field_`` since ``since`` has a value ``wanted`` (a test of the value)."""
        end = time.monotonic() + self.timeout
        while time.monotonic() < end:
            for row in reversed(self.rows(measurement, since, field_)):
                if wanted(row["value"]):
                    return row["value"]
            time.sleep(self.poll)
        raise Failed(f"{self.asset}: {field_} did not reach the state wanted in {self.timeout:.0f} s")

    def state(self) -> int | None:
        """The module's state as the DMP last wrote it."""
        module = self.rows(MODULE_SERIES, datetime.now(timezone.utc) - timedelta(hours=1), "PackMLState")
        return int(module[-1]["value"]) if module else None

    def _to_execute(self, session: str) -> None:
        since = datetime.now(timezone.utc) - timedelta(seconds=2)
        state = self.state()
        if state != EXECUTE:
            if state == ABORTED_MODULE:
                self.invoke("Clear.Start.Start", Session=session)
                self.wait(MODULE_SERIES, "PackMLState", lambda v: v == STOPPED, since)
                state = STOPPED
            if state != IDLE:
                self.invoke("Reset.Start.Start", Session=session)
                self._reach(IDLE, STOPPED, since)
            self.invoke("Start.Start.Start", Session=session)
            self._reach(EXECUTE, IDLE, since)

    def _reach(self, wanted: int, came_from: int, since: datetime) -> None:
        """Until the module shows ``wanted`` after ``came_from`` (the newest row first: one older than the
        state it was commanded from does not count); an abort meanwhile is not cleared: it ends here."""
        end = time.monotonic() + self.timeout
        while True:
            seen = self.wait(MODULE_SERIES, "PackMLState", lambda v: v in (wanted, ABORTED_MODULE, came_from), since)
            if seen == wanted:
                return
            if seen == ABORTED_MODULE:
                raise Failed(f"{self.asset} was aborted on its way to state {wanted}")
            if time.monotonic() > end:
                raise Failed(f"{self.asset}: PackMLState did not reach {wanted} in {self.timeout:.0f} s")
            time.sleep(self.poll)

    @staticmethod
    def _accepted(answer: dict) -> bool:
        return str(answer.get("Accepted")).lower() == "true"

    def _release(self, session: str) -> None:
        self._session = None
        self.invoke("Release.Start.Start", Session=session)

    def _bring_up(self, session: str) -> int:
        self._occupied(session, lambda: self._to_execute(session))
        return EXECUTE

    def _abort(self) -> str | None:
        running = self._session
        session = running or "abort"
        try:
            if running is None and not self._accepted(answer := self.invoke("Occupy.Start.Start", Session=session)):
                return f"occupied by another session (ErrorID {answer.get('ErrorID')})"
            try:
                answer = self.invoke("Abort.Start.Start", Session=session)
            finally:
                if running is None:
                    self.invoke("Release.Start.Start", Session=session)
        except OSError as e:
            return f"the AAS server or the DMP does not answer: {e}"
        return None if self._accepted(answer) else f"Abort refused (ErrorID {answer.get('ErrorID')})"

    async def abort(self, why: str = "") -> str | None:
        """The module aborted, through the AAS server and the DMP: under the session that runs a skill, else
        occupied for the call; None, or why not."""
        return await asyncio.to_thread(self._abort)

    async def bring_up(self, session: str, timeout: float) -> int:
        return await asyncio.to_thread(self._bring_up, session)

    def _to_stopped(self, session: str) -> None:
        since = datetime.now(timezone.utc) - timedelta(seconds=2)
        state = self.state()
        if state != STOPPED:
            self.invoke("Clear.Start.Start" if state == ABORTED_MODULE else "Stop.Start.Start", Session=session)
            if state == ABORTED_MODULE:
                self.wait(MODULE_SERIES, "PackMLState", lambda v: v == STOPPED, since)
            else:
                self._reach(STOPPED, state, since)

    def _occupied(self, session: str, act) -> int:
        try:
            answer = self.invoke("Occupy.Start.Start", Session=session)
        except OSError as e:
            raise ModuleError(f"the AAS server or the DMP does not answer: {e}", UNREACHABLE) from e
        if not self._accepted(answer):
            raise ModuleError(f"occupied by another session (ErrorID {answer.get('ErrorID')})", self.state())
        self._session = session
        try:
            act()
        except Failed as e:
            raise ModuleError(str(e), self.state()) from e
        finally:
            self._release(session)
        return self.state()

    async def stop(self, session: str, timeout: float) -> int:
        """The module to Stopped, through the AAS server and the DMP."""
        return await asyncio.to_thread(self._occupied, session, lambda: self._to_stopped(session))

    async def set_mode(self, session: str, mode: int, timeout: float) -> int:
        """Stopped, then SetMode(Mode) through the AAS server and the DMP."""
        def act() -> None:
            self._to_stopped(session)
            answer = self.invoke("SetMode.Start.Start", Session=session, Mode=mode)
            if not self._accepted(answer):
                raise Failed(f"SetMode refused (ErrorID {answer.get('ErrorID')})")
        return await asyncio.to_thread(self._occupied, session, act)

    def _running(self) -> bool:
        """Whether a skill of the module runs, as the DMP last wrote their states."""
        since = datetime.now(timezone.utc) - timedelta(hours=1)
        for skill in self.skills.get("submodelElements") or []:
            if isinstance(skill.get("value"), list):
                rows = self.rows(f"state_{skill['idShort'].lower()}", since, f"{skill['idShort']}_State")
                if rows and rows[-1]["value"] in RUNNING_STATES:
                    return True
        return False

    async def at_rest(self) -> None:
        while await asyncio.to_thread(self._running):
            await clock.current().sleep(max(self.poll, 0.5))

    async def watch(self):
        """The module's state from the DMP's series, polled; Unreachable while it cannot be read."""
        last = object()
        while True:
            try:
                state, why = await asyncio.to_thread(self.state), ""
            except OSError as e:
                state, why = UNREACHABLE, f"its state cannot be read: {e}"
            if state is not None and state != last:
                last = state
                yield state, why
            await clock.current().sleep(max(self.poll, 1.0))

    def _run(self, offer: Offer, session: str) -> Result:
        accepted = self._accepted
        answer = self.invoke("Occupy.Start.Start", Session=session)
        if not accepted(answer):
            raise Failed(f"{self.asset} was not occupied (ErrorID {answer.get('ErrorID')})")
        self._session = session
        try:
            if self.state() == ABORTED_MODULE:
                raise Failed(f"{self.asset} is Aborted: cleared only by a person's reset")
            self._to_execute(session)
            started = datetime.now(timezone.utc) - timedelta(seconds=1)
            try:
                answer = self.invoke(f"{offer.skill}.Start.Start", Session=session, **offer.arguments)
            except OSError as e:                         # (it may have been carried to the module)
                raise CutOff(f"{offer.skill}'s start got no answer: {e}") from e
            if not accepted(answer):
                raise Failed(f"{offer.skill} was refused (ErrorID {answer.get('ErrorID')})")
            series = f"state_{offer.skill.lower()}"
            try:
                ended = self.wait(series, f"{offer.skill}_State", lambda v: v in (SUCCEEDED, FAILED, ABORTED), started)
            except (Failed, OSError) as e:
                raise CutOff(f"{offer.skill}'s end was not seen: {e}") from e
            if ended != SUCCEEDED:
                raise (Failed if ended == FAILED else CutOff)(
                    f"{offer.skill} ended {'Failed' if ended == FAILED else 'Aborted'}")
            prefix = f"{offer.skill}_Result_"
            results = {r["field"][len(prefix):]: r["value"] for r in self.rows(series, started)
                       if r["field"].startswith(prefix)}
            return Result(offer.skill, results)
        finally:
            self._release(session)

    async def run(self, offer: Offer, session: str) -> Result:
        return await asyncio.to_thread(self._run, offer, session)
