"""A batch's record with its images: one AASX file, and the same as a page to read or print.

    python -m aaspire_mas.batch_record <order AAS ID> --mongo mongodb://localhost:27017 [--aas http://...] [--out records]

The order's units each have their own AAS with every step carried out (``units.py``, a view of the journal). An
inspection's step holds the verdict and the address of the image it was given on (``Image``), in the image store. That
address is not enough for a record: the store keeps the images of vials that passed for two days only. So the record
takes the images in while they are there:

- each image is a file of the AASX package, and the unit's ``Image`` names it there (``/aasx/images/<unit>/<file>``);
- ``ImageAddress`` keeps where it came from, ``ImageSha256`` the SHA-256 of the lossless original, as the camera
  service wrote it beside the image (``<ImageNo>.json``);
- what the camera service wrote is compared with the unit's record: another number or another verdict is a finding, as is an
  image that is gone, a unit not released, or a step whose image has no such note.

The findings are returned and shown on the page; a record is written with them, never without.

What happened to the line while the batch was made is in it too (``line_events``): each order a person gave, with who
and why, also one that was refused; a module unplugged, back, or in another state; the table in trouble. It is the
submodel ``LineEvents`` of the order's AAS in the package, each event naming its journal entry, and a table on the page.
A step that failed is shown with how it went on: done again, by which module, or how the unit ended.

The journal and the units' AASs are only read. The manager writes it by itself as an order's batch ends (``--records <folder>``).
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import copy
from datetime import datetime
import html
import json
import mimetypes
from pathlib import Path
import re
import sys
from typing import Callable
import urllib.error
import urllib.request

from . import units

IN_PACKAGE = "/aasx/images"
ONE_COMMAND = 5.0                # s: the orders of one command to the whole line come within this
WAIT, EVERY = 60.0, 2.0          # s: how long the last image may take to reach the store, and between two looks


def fetch(url: str, timeout: float = 10.0) -> bytes | None:
    """What is at ``url``; None if nothing is there. OSError if its server does not answer."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as answer:
            return answer.read()
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):           # an S3 store says 403 for what is not there to who may not list it
            return None
        raise


def steps(environment: dict) -> list[dict]:
    return units.element(environment, "StepRecords")["value"]


def _of(step: dict) -> dict:
    return {e["idShort"]: e.get("value") for e in step.get("value") or []}


def _unit(environment: dict) -> str:
    return environment["assetAdministrationShells"][0]["assetInformation"]["globalAssetId"].removeprefix("urn:uuid:")


def with_images(environment: dict, get: Callable[[str], bytes | None] = fetch) -> tuple[dict, dict[str, bytes], list[str]]:
    """A copy of the unit's AAS whose images are files of the package, those files by their path, and the findings."""
    environment, files, findings = copy.deepcopy(environment), {}, []
    unit = _unit(environment)
    if not units.sealed(environment):
        findings.append(f"{unit}: not released")
    for step in steps(environment):
        said = next((e for e in step["value"] if e.get("idShort") == "Results"), None)
        if said is None:
            continue
        values = {e["idShort"]: e.get("value") for e in said["value"]}
        more = []
        for element in said["value"]:
            address = element.get("value")
            if element["modelType"] != "File" or not str(address).startswith(("http://", "https://")):
                continue
            where, name = f"{unit}, {_of(step).get('Step')}", element["idShort"]
            try:
                image, note = get(address), get(re.sub(r"\.\w+$", ".json", address))
            except OSError as e:
                findings.append(f"{where}: {name} not read from {address}: {e}")
                continue
            if image is None:
                findings.append(f"{where}: {name} is not at {address} any more")
                continue
            element["value"] = f"{IN_PACKAGE}/{unit}/{address.rsplit('/', 1)[-1]}"
            files[element["value"]] = image
            more.append(units.prop(f"{name}Address", address))
            try:
                note = json.loads(note)
                more.append(units.prop(f"{name}Sha256", note["sha256"]))
                if "ImageNo" in values and int(float(values["ImageNo"])) != int(note["imageNo"]):
                    findings.append(f"{where}: {name} is number {note['imageNo']}, the record says {values['ImageNo']}")
                if "Passed" in values and (str(values["Passed"]).lower() == "true") is not note["passed"]:
                    findings.append(f"{where}: {name} was judged {note['verdict']}, the record says otherwise")
            except (TypeError, ValueError, KeyError):
                findings.append(f"{where}: the camera's note on {name} is missing or not readable")
        said["value"] += more
    return environment, files, findings


async def line_events(journal, since: float, until: float) -> list[dict]:
    """What people had the line do from ``since`` to ``until``, and what its modules and table did beside their steps, in
    order: ``time``, ``who`` (a person, or the agent whose module it is), ``what``, ``why``, ``at`` (the agents it went to),
    ``refused``, ``entry`` (the journal's). A command to the whole line is one event."""
    found: list[dict] = []
    for e in await journal.entries(kind="control"):
        same = next((f for f in reversed(found) if (f["who"], f["what"], f["why"], f["refused"]) == (e["by"], e["action"], e["why"], e.get("refused"))
                     and e["agent"] not in f["at"] and abs(e["time"] - f["time"]) < ONE_COMMAND), None)
        if same is not None:
            same["at"].append(e["agent"])
        else:
            found.append({"time": e["time"], "who": e["by"], "what": e["action"], "why": e["why"], "at": [e["agent"]],
                          "refused": e.get("refused"), "entry": units.entry_id(e)})
    for e in await journal.entries(kind="module"):
        if e.get("event") in ("disconnected", "connected", "state"):
            what = f"{e.get('before')} to {e.get('state')}" if e["event"] == "state" else e["event"]
            found.append({"time": e["time"], "who": e["agent"], "what": what, "why": e.get("why") or "", "at": [e["agent"]],
                          "refused": None, "entry": units.entry_id(e)})
    for e in await journal.entries(kind="table"):
        if e.get("event") in ("trouble", "runs again"):
            found.append({"time": e["time"], "who": e["agent"], "what": e["event"], "why": e.get("detail") or "", "at": [e["agent"]],
                          "refused": None, "entry": units.entry_id(e)})
    return sorted((f for f in found if since <= f["time"] <= until), key=lambda f: f["time"])


def with_events(order: dict, events: list[dict]) -> dict:
    """A copy of the order's AAS with the submodel ``LineEvents``."""
    order = copy.deepcopy(order)
    shell = order["assetAdministrationShells"][0]
    name = f"{shell['id']}/submodels/LineEvents"
    listed = units.elements("Events", "LineEvent")
    for e in events:
        said = [units.prop("Time", float(e["time"])), units.prop("By", e["who"]), units.prop("What", e["what"]), units.prop("At", ", ".join(e["at"]))]
        said += [units.prop(k, v) for k, v in (("Why", e["why"]), ("Refused", e["refused"])) if v]
        listed["value"].append(units.collection(None, [*said, units.prop("JournalEntry", e["entry"])], "LineEvent"))
    order.setdefault("submodels", []).append({"modelType": "Submodel", "id": name, "idShort": "LineEvents", "kind": "Instance",
                                              **units._semantic("LineEvents"), "submodelElements": [listed] if events else []})
    shell.setdefault("submodels", []).append({"type": "ModelReference", "keys": [{"type": "Submodel", "value": name}]})
    return order


def went_on(environment: dict, deviation: dict) -> str:
    """How a unit went on after a step of it failed."""
    records = [_of(s) for s in steps(environment)]
    at = next((i for i, s in enumerate(records) if s.get("JournalEntry") == deviation.get("JournalEntry")), None)
    if at is None:
        return ""
    again = next((s for s in records[at + 1:] if s.get("Step") == records[at].get("Step") and s.get("Verdict") == units.OK), None)
    return f"done again by {again.get('Resource')}" if again else f"not done again; the unit ended {units.value(environment, 'Status')}"


def package(order: dict | None, environments: list[dict], files: dict[str, bytes], title: str) -> bytes:
    """The AASX file: the order's AAS, if there is one, and its units'."""
    from modreg.aasx import write
    return write([*([order] if order else []), *environments], files, title)


def page(title: str, environments: list[dict], files: dict[str, bytes], findings: list[str], events: list[dict] = ()) -> str:
    """The record to read: a page that holds its images, so it can be sent or printed as it is."""
    text = lambda value: html.escape(str(value if value is not None else ""))  # noqa: E731
    time = lambda value: datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d %H:%M:%S") if value else ""  # noqa: E731
    status = [units.value(e, "Status") for e in environments]
    parts = []
    for environment in environments:
        rows, shown = [], []
        for step in map(_of, steps(environment)):
            results = {r["idShort"]: r for r in step.get("Results") or []}
            for name, result in results.items():
                if (image := files.get(result.get("value"))) is not None:
                    kind = mimetypes.guess_type(result["value"])[0] or "image/jpeg"
                    sha = (results.get(f"{name}Sha256") or {}).get("value", "")
                    shown.append(f'<figure><img alt="{text(step.get("Step"))}: {text(step.get("Verdict"))}" '
                                 f'src="data:{kind};base64,{base64.b64encode(image).decode()}"><figcaption>{text(step.get("Step"))}, image '
                                 f'{text((results.get("ImageNo") or {}).get("value"))}<br><small>SHA-256 {text(sha[:16])}…</small></figcaption></figure>')
            told = ", ".join(f"{name} {str(r.get('value')).rsplit('/', 1)[-1]}" for name, r in results.items()
                             if not re.search(r"^Image(Address|Sha256)?$", name))
            rows.append(f"<tr><td>{text(step.get('Step'))}<td>{text(step.get('Resource'))}<td>{time(step.get('Start'))}"
                        f"<td>{time(step.get('End'))}<td class={text(step.get('Verdict'))}>{text(step.get('Verdict'))}<td>{text(told)}")
        said = units.value(environment, "Status")
        odd = "".join(f"<li>{text(', '.join(str(v) for k, v in _of(d).items() if k != 'JournalEntry'))}"
                      + (f" <b>{text(after)}</b>" if (after := went_on(environment, _of(d))) else "")
                      for d in units.element(environment, "Deviations")["value"])
        parts.append(f"<section><h2>{text(_unit(environment))} <span class={text(said)}>{text(said)}</span></h2>"
                     f"<div class=unit><div><table><tr><th>Step<th>Module<th>Start<th>End<th>Verdict<th>Results{''.join(rows)}</table>"
                     f"{f'<h3>Deviations</h3><ul>{odd}</ul>' if odd else ''}</div>{''.join(shown)}</div></section>")
    found = f"<h2>To look into</h2><ul>{''.join(f'<li>{text(f)}' for f in findings)}</ul>" if findings else ""
    rows = "".join(f"<tr><td>{time(e['time'])}<td>{text(e['who'])}<td>{text(e['what'])}{' <b>(refused)</b>' if e['refused'] else ''}"
                   f"<td>{text(', '.join(e['at']) if len(e['at']) < 4 else str(len(e['at'])) + ' agents')}<td>{text(e['refused'] or e['why'])}"
                   for e in events)
    log = ("<h2>What happened to the line meanwhile, and who did it</h2>"
           + (f"<table><tr><th>Time<th>By<th>What<th>At<th>Why{rows}</table>" if rows else "<p>Nothing but the steps below.</p>"))
    counted = ", ".join(f"{status.count(s)} {s}" for s in dict.fromkeys(status))
    return f"""<!doctype html><html lang=en><meta charset=utf-8><title>{text(title)}</title><style>
body{{font:15px/1.45 system-ui,sans-serif;color:#1b1f24;background:#fff;max-width:1100px;margin:2rem auto;padding:0 1rem}}
h1{{font-size:1.5rem;margin:0}} h2{{font-size:1rem;margin:1.5rem 0 .5rem}} h3{{font-size:.9rem;margin:.8rem 0 .2rem}}
table{{border-collapse:collapse;width:100%}} td,th{{text-align:left;vertical-align:top;padding:.25rem .6rem .25rem 0;border-bottom:1px solid #d8dde3}}
section{{break-inside:avoid;border-top:2px solid #1b1f24;margin-top:1.5rem}} .unit{{display:flex;gap:1.5rem;align-items:flex-start}} .unit>div{{flex:1}}
figure{{margin:0;width:150px}} img{{width:100%;display:block}} .OK{{color:#11713a}} .NOK,.Quarantined,.InProcess{{color:#b3261e}} .OK,.NOK{{font-weight:600}}
</style><h1>{text(title)}</h1><p>{len(environments)} units: {text(counted)}. The verdict of an inspection is simulated; its image is not judged.</p>
{found}{log}{''.join(parts)}</html>"""


async def make(order_id: str, journal, order: dict | None = None, wait: float = 0.0,
               get: Callable[[str], bytes | None] = fetch) -> tuple[bytes, str, list[str]]:
    """The record of the order ``order_id`` (its AAS: ``order``): the AASX file, the page and the findings. ``wait``: for so
    many seconds it is tried again while there are findings (the last image on its way, the last unit not released yet)."""
    loop = asyncio.get_running_loop()
    end = loop.time() + wait
    while True:
        kept = [d["environment"] for d in await journal.instances(batch=order_id)]
        kept.sort(key=lambda e: float(units.value(e, "Admitted") or 0.0))
        done = [await asyncio.to_thread(with_images, e, get) for e in kept]
        findings = [f for _, _, found in done for f in found]
        if not findings or loop.time() >= end:
            break
        await asyncio.sleep(EVERY)
    if not kept:
        raise LookupError(f"the journal has no unit of {order_id}")
    environments = [e for e, _, _ in done]
    ends = [units.value(e, "Released") for e in kept]
    events = await line_events(journal, min(float(units.value(e, "Admitted") or 0.0) for e in kept),
                               max(map(float, ends)) if all(ends) else float("inf"))
    files = {path: image for _, found, _ in done for path, image in found.items()}
    name = order["assetAdministrationShells"][0]["idShort"] if order else order_id.rsplit("/", 1)[-1]
    title = f"Batch record {name}"
    try:
        kept_as = await asyncio.to_thread(package, order and with_events(order, events), environments, files, title)
    except Exception as e:                          # noqa: BLE001 (an order made by hand, say: what was made of it is still to keep)
        if order is None:
            raise
        findings.append(f"{name}: the order's own AAS is not valid and not in the package: {str(e).split(' >>> ')[0]}")
        kept_as = await asyncio.to_thread(package, None, environments, files, title)
    return kept_as, page(title, environments, files, findings, events), findings


async def save(order_id: str, journal, folder: Path, order: dict | None = None, wait: float = 0.0,
               get: Callable[[str], bytes | None] = fetch) -> tuple[Path, list[str]]:
    """The record as ``<order>.aasx`` and ``<order>.html`` in ``folder``."""
    aasx, text, findings = await make(order_id, journal, order, wait, get)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (re.sub(r"[^\w.-]+", "_", order_id.rsplit("/", 1)[-1]) + ".aasx")
    path.write_bytes(aasx)
    path.with_suffix(".html").write_text(text, encoding="utf-8")
    return path, findings


def served(folder: Path) -> list:
    """The routes that show the records in ``folder`` to a browser: GET /records, a list with the newest first, and each file."""
    from aiohttp import web

    async def listed(_request):
        pages = sorted(folder.glob("*.html"), key=lambda p: p.stat().st_mtime, reverse=True)
        rows = "".join(f'<tr><td><a href="/records/{html.escape(p.name)}">{html.escape(p.stem)}</a>'
                       f"<td>{datetime.fromtimestamp(p.stat().st_mtime):%Y-%m-%d %H:%M}"
                       f'<td><a href="/records/{html.escape(p.stem)}.aasx">AASX</a>' for p in pages)
        return web.Response(content_type="text/html", text="<!doctype html><html lang=en><meta charset=utf-8><title>Batch records</title><style>"
                            "body{font:15px/1.6 system-ui,sans-serif;max-width:800px;margin:2rem auto;padding:0 1rem}td{padding-right:2rem}</style>"
                            f"<h1>Batch records</h1>{f'<table>{rows}</table>' if rows else '<p>None yet: one is written as an order ends.</p>'}</html>")

    async def one(request):
        name = request.match_info["name"]
        path = folder / name
        if not re.fullmatch(r"[\w.-]+\.(html|aasx)", name) or not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path)
    return [web.get("/records", listed), web.get("/records/{name}", one)]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aaspire_mas.batch_record", description=__doc__.splitlines()[0])
    parser.add_argument("order", help="the order's AAS ID")
    parser.add_argument("--mongo", default="mongodb://localhost:27017", help="the journal's MongoDB")
    parser.add_argument("--aas", help="the AAS server, for the order's own AAS")
    parser.add_argument("--out", type=Path, default=Path("records"))
    args = parser.parse_args(argv)

    async def run() -> int:
        from .journal import MongoJournal
        from .line.aas import AasServer
        journal = MongoJournal(args.mongo)
        await journal.open()
        try:
            order = AasServer(args.aas).environment(args.order) if args.aas else None
            path, findings = await save(args.order, journal, args.out, order)
        except LookupError as e:
            print(e, file=sys.stderr)
            return 1
        finally:
            await journal.close()
        print(f"{path} and {path.with_suffix('.html').name}", *findings, sep="\n")
        return 0
    return asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())
