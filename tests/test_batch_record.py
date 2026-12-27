"""A batch's record takes its inspections' images in, and says what does not fit together (aaspire_mas.batch_record)."""
import asyncio
import json

import pytest

from aaspire_mas import batch_record, units
from aaspire_mas.journal import MemoryJournal

STORE = "http://store:8333/inspection/Inspection/SideCamera"
ORDER, TYPE = "https://smartproductionlab.aau.dk/aas/orders/42", "https://smartproductionlab.aau.dk/aas/Vial2mL"
JPEG = b"\xff\xd8\xff\xe0 a small picture \xff\xd9"


def unit(n: int, passed: bool, released: bool = True) -> dict:
    uuid = f"0000000{n}-0000-4000-8000-000000000000"
    base = {"kind": "unit", "agent": f"vial-{n}", "run": "r", "unit": f"urn:uuid:{uuid}", "instance": f"{TYPE}#{uuid}",
            "type_id": TYPE, "batch_id": ORDER}
    told = [{"event": "admitted", "time": 100.0 + n},
            {"event": "step", "node": "Filling", "outcome": "done", "resource": "fillingmodule", "start": 101.0, "end": 109.0,
             "results": {"Weight": "2.01"}},
            {"event": "step", "node": "Inspection", "outcome": "done", "resource": "inspectionmodule", "start": 120.0, "end": 121.0,
             "results": {"Passed": str(passed), "ImageNo": f"{n}.0", "Forced": str(not passed), "Image": f"{STORE}/{n}.jpg"}}]
    if released:
        told.append({"event": "released", "time": 130.0, "outcome": "done" if passed else "rejected"})
    return next(iter(units.rebuild({**base, **e, "seq": i} for i, e in enumerate(told, 1)).values()))


def store(**changed) -> dict[str, bytes]:
    """What the image store holds: image 1 passed, image 2 did not."""
    found = {}
    for n, passed in ((1, True), (2, False)):
        note = {"imageNo": n, "passed": passed, "verdict": "OK" if passed else "NOK", "sha256": f"{n}" * 64}
        found |= {f"{STORE}/{n}.jpg": JPEG, f"{STORE}/{n}.json": json.dumps(note).encode()}
    return found | changed


def results(environment: dict) -> dict:
    last = batch_record.steps(environment)[-1]
    return {e["idShort"]: e.get("value") for e in next(e for e in last["value"] if e["idShort"] == "Results")["value"]}


def test_the_record_holds_its_images_and_reads_back(tmp_path):
    from modreg import aasx

    async def main():
        journal = MemoryJournal()
        for environment in (unit(2, False), unit(1, True)):
            await journal._keep_instance(units.document(environment))
        return await batch_record.save(ORDER, journal, tmp_path, get=store().get)
    path, findings = asyncio.run(main())
    assert findings == [] and path.name == "42.aasx"
    kept = aasx.read(path.read_bytes())
    shells = kept.shells()
    assert [units.value(e, "Status") for e in sorted(shells, key=lambda e: e["assetAdministrationShells"][0]["id"])] == ["OK", "NOK"]
    assert sorted(kept.files.values()) == [JPEG, JPEG]
    for environment in shells:
        said = results(environment)
        n = int(float(said["ImageNo"]))
        assert kept.files[said["Image"]] == JPEG
        assert (said["ImageAddress"], said["ImageSha256"]) == (f"{STORE}/{n}.jpg", f"{n}" * 64)
    page = path.with_suffix(".html").read_text(encoding="utf-8")
    assert page.count("data:image/jpeg;base64,") == 2 and "2 units: 1 OK, 1 NOK" in page and "To look into" not in page


@pytest.mark.parametrize("changed, finding", [
    ({f"{STORE}/1.jpg": None}, "is not at"),
    ({f"{STORE}/1.json": None}, "note on Image is missing"),
    ({f"{STORE}/1.json": b'{"imageNo": 7, "passed": true, "verdict": "OK", "sha256": "a"}'}, "is number 7"),
    ({f"{STORE}/1.json": b'{"imageNo": 1, "passed": false, "verdict": "NOK", "sha256": "a"}'}, "was judged NOK"),
], ids=["gone", "no note", "another number", "another verdict"])
def test_what_does_not_fit_is_found(changed, finding):
    given = unit(1, True)
    _, files, findings = batch_record.with_images(given, store(**changed).get)
    assert len(findings) == 1 and finding in findings[0]
    assert len(files) == (0 if finding == "is not at" else 1)
    assert results(given)["Image"] == f"{STORE}/1.jpg"                    # the unit's own AAS is not changed


def test_it_waits_for_the_last_image_and_not_for_ever(monkeypatch):
    monkeypatch.setattr(batch_record, "EVERY", 0.01)
    late, asked = store(), []

    def get(url):
        asked.append(url)
        return late[url] if len(asked) > 4 else None

    async def main(wait, get):
        journal = MemoryJournal()
        await journal._keep_instance(units.document(unit(1, True)))
        return (await batch_record.make(ORDER, journal, wait=wait, get=get))[2]
    assert asyncio.run(main(5.0, get)) == []
    assert "is not at" in asyncio.run(main(0.05, lambda url: None))[0]


def test_an_order_whose_aas_is_not_valid_still_has_its_record():
    async def main():
        journal = MemoryJournal()
        await journal._keep_instance(units.document(unit(1, True)))
        wrong = {"assetAdministrationShells": [{"modelType": "AssetAdministrationShell", "id": ORDER, "idShort": "Order42",
                                                "assetInformation": {"assetKind": "Instance"}}], "submodels": [], "conceptDescriptions": []}
        return await batch_record.make(ORDER, journal, wrong, get=store().get)
    package, page, findings = asyncio.run(main())
    assert package and "Batch record Order42" in page and len(findings) == 1 and "the order's own AAS is not valid" in findings[0]


def test_an_order_without_units_has_no_record():
    with pytest.raises(LookupError):
        asyncio.run(batch_record.make(ORDER, MemoryJournal()))


def test_a_unit_still_on_the_line_is_said():
    assert "not released" in batch_record.with_images(unit(1, True, released=False), store().get)[2][0]


def test_what_people_did_to_the_line_is_in_the_record_and_how_a_failed_step_went_on():
    from modreg import aasx

    def entry(agent, kind, time, **said):
        return {"agent": agent, "run": "r", "seq": round(time * 100), "kind": kind, "time": time, **said}
    entries = [entry(a, "control", 105.0 + i / 10, action="hold", by="op1", why="a glove fell", accepted=True) for i, a in enumerate("abcde")]
    entries += [entry("stopperingmodule", "module", 102.0, event="disconnected", why="unreachable"),
                entry("stopperingmodule", "module", 103.0, event="unit mode", mode="Production"),
                entry("stopperingmodule", "control", 110.0, action="recover", by="op2", why="plugged in", accepted=True),
                entry("stopperingmodule", "module", 111.0, event="state", before="Stopped", state="Execute"),
                entry("stopperingmodule", "control", 112.0, action="jump", by="op2", why="to try", accepted=False, refused="not taken"),
                entry("stopperingmodule", "control", 99.0, action="stop", by="op1", why="before the batch", accepted=True)]
    uuid = "00000001-0000-4000-8000-000000000000"
    base = {"kind": "unit", "agent": "vial-1", "run": "r", "unit": f"urn:uuid:{uuid}", "instance": f"{TYPE}#{uuid}", "batch_id": ORDER}
    told = [{"event": "admitted", "time": 100.0},
            {"event": "step", "node": "Stoppering", "outcome": "failed", "resource": "stopperingmodule", "start": 101.0, "end": 102.0},
            {"event": "step", "node": "Stoppering", "outcome": "done", "resource": "stoppering2module", "start": 104.0, "end": 119.0},
            {"event": "released", "time": 130.0, "outcome": "done"}]
    environment = next(iter(units.rebuild({**base, **e, "seq": i} for i, e in enumerate(told, 1)).values()))
    order = {"assetAdministrationShells": [{"modelType": "AssetAdministrationShell", "id": ORDER, "idShort": "Order42",
                                            "assetInformation": {"assetKind": "Instance", "globalAssetId": f"{ORDER}/asset"}}],
             "submodels": []}

    async def main():
        journal = MemoryJournal()
        for e in entries:
            await journal._insert(e)
        await journal._keep_instance(units.document(environment))
        return await batch_record.line_events(journal, 100.0, 130.0), await batch_record.make(ORDER, journal, order, get=store().get)
    events, (package, page, findings) = asyncio.run(main())
    assert findings == [] and order["submodels"] == []                                 # (the order given is not changed)
    assert [(e["who"], e["what"], len(e["at"])) for e in events] == [
        ("stopperingmodule", "disconnected", 1), ("op1", "hold", 5), ("op2", "recover", 1),
        ("stopperingmodule", "Stopped to Execute", 1), ("op2", "jump", 1)]
    assert "a glove fell" in page and "5 agents" in page and "(refused)" in page and "done again by stoppering2module" in page
    [kept] = [e for e in aasx.read(package).shells() if e["assetAdministrationShells"][0]["id"] == ORDER]
    [listed] = next(s for s in kept["submodels"] if s["idShort"] == "LineEvents")["submodelElements"]
    assert len(listed["value"]) == 5


def test_the_records_are_shown_to_a_browser_and_nothing_else_of_the_disk(tmp_path):
    aiohttp = pytest.importorskip("aiohttp")
    from aiohttp import web
    folder = tmp_path / "records"
    folder.mkdir()
    (tmp_path / "secret.html").write_text("no")
    (folder / "notes.txt").write_text("no")

    async def main():
        app = web.Application()
        app.add_routes(batch_record.served(folder))
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/records"

        async def get(session, path=""):
            async with session.get(aiohttp.client.URL(url + path, encoded=True)) as answer:
                return answer.status, await answer.text()
        async with aiohttp.ClientSession() as session:
            none = await get(session)
            (folder / "42.html").write_text("the record")
            found = none, await get(session), await get(session, "/42.html"), await get(session, "/notes.txt"), await get(session, "/..%2Fsecret.html")
        await runner.cleanup()
        return found
    none, listed, record, notes, outside = asyncio.run(main())
    assert "None yet" in none[1] and 'href="/records/42.html"' in listed[1] and record == (200, "the record")
    assert notes[0] == outside[0] == 404
