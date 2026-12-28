"""The line under the behaviour tree: the gateway's commands carried out by bt-controller and the order manager, the line's
state and machines read there. Both are played here, as they answer over HTTP."""
import asyncio
import base64
import json

from aaspire_mas import Runtime, SimClock, run
from aaspire_mas.behaviour_tree import NoAnswer, Tree
from aaspire_mas.gateway import ABORTED, EXECUTE, HELD, IDLE, STARTING, STOPPED, STOPPING, Gateway
from aaspire_mas.trace import MemoryTracer

AAS = "https://smartproductionlab.aau.dk/aas/"
SEMANTICS = "https://smartproductionlab.aau.dk/semantics/"


class Line:
    """bt-controller, the order manager, the state store and the AAS server."""

    def __init__(self, state="IDLE", orders=((78, "Checked"),)):
        self.state, self.batch, self.gone = state, {"running": 0, "closed": False}, 0
        self.orders = {n: {"number": n, "product": f"{AAS}Vial2mL", "quantity": 6, "state": s, "progress": {}} for n, s in orders}
        self.asked, self.complete, self.notices = [], True, True
        self.machines = {"FillingModule": "Execute", "LoadingModule": "Idle", "PlanarTable": "Aborted"}
        self.dead: set[int] = set()
        self.deaf = False                                     # it does not call off what it plans
        self.old = False                                      # a bt-controller without /units
        self.handed = []                                      # what went to a person, and back
        self.planning = 0.0                                   # how long the order manager plans before it releases

    def tree(self) -> Tree:
        return Tree("http://bt", "http://orders", "http://store", "http://aas", ask=self.ask, answers=self.answers)

    async def answers(self, host, port, seconds=1.5):
        return port not in self.dead

    async def ask(self, method, url, body=None, seconds=3.0, headers=None):
        path = url.split("//", 1)[1]
        if path.startswith("bt/") and self.gone:
            self.gone -= 1
            raise NoAnswer("http://bt does not answer: ClientConnectorError")
        if method == "POST":                                  # what reached them
            self.asked.append(path)
        if path.startswith("bt/"):
            return self.controller(path.removeprefix("bt/"), body)
        if path.endswith("/release") and self.planning:
            await asyncio.sleep(self.planning)
        if path.startswith("orders/"):
            return self.manager(path.removeprefix("orders/"))
        if path.startswith("store/"):
            return 200, {"results": {"bindings": [
                {"r": {"value": AAS + r}, "state": {"value": f"{SEMANTICS}PackML{s}"}, "mode": {"value": f"{SEMANTICS}ProductionMode"},
                 **({"by": {"value": f"{AAS}P/tasks/1"}} if r == "FillingModule" else {})} for r, s in self.machines.items()]}}
        name = base64.urlsafe_b64decode(path.split("/")[2] + "==").decode()
        if name == f"{AAS}FillingModule/submodels/AssetInterfacesDescription" and "interface_opcua." in path:
            return 200, {"value": "opc.tcp://host.docker.internal:4840"}
        return 404, {}

    def controller(self, path, body=None):
        if path == "health":
            return 200, {"state": self.state, "batch": dict(self.batch)}
        if path == "units":
            return (404, "") if self.old else (200, {"state": self.state, "units": [{"ordinal": 1, "open": []}]})
        operation = path.removeprefix("operations/")
        if operation == "Confirm":
            return (200, {"release": "follows"}) if body == {"Call": "urn:uuid:c"} else (404, {"error": f"no call {body['Call']} is in question"})
        if operation in ("HandOver", "TakeBack"):
            self.handed.append((operation, body))
            return (200, {"status": "taken"}) if body["Resource"] == f"{AAS}FillingModule" else (404, {"error": "the run does not keep it"})
        if operation == "Complete":
            if not self.complete:
                return 404, ""
            self.batch["closed"] = True
        elif operation == "Abort":
            self.state, self.batch, self.gone = "STOPPED", {}, 3       # its process ends and is started again
        else:
            self.state = {"Hold": "HELD", "Unhold": "EXECUTE", "Stop": "STOPPED", "Reset": "IDLE", "Clear": "STOPPED"}[operation]
            if operation == "Reset":
                self.batch = {}
        return 200, {"status": "taken"}

    def manager(self, path):
        if path == "orders":
            if self.notices and self.state in ("COMPLETE", "STOPPED") and not self.gone:
                for order in self.orders.values():
                    if order["state"] in ("Running", "Held"):
                        order["state"] = "Finished" if self.state == "COMPLETE" else "Aborted"
            return 200, list(self.orders.values())
        _, number, command = path.split("/")
        order = self.orders[int(number)]
        if command == "abort":
            if self.deaf and order["state"] == "Checked":
                return 409, {"error": "no", "reasons": ["it is being released"]}
            order["state"] = "Aborted"
            return 200, order
        before, after, state = {"release": ("Checked", "Running", "EXECUTE"), "hold": ("Running", "Held", "HELD"),
                                "unhold": ("Held", "Running", "EXECUTE")}[command]
        if order["state"] != before:
            return 409, {"error": "no", "reasons": [f"it is {order['state']}, not {before}"]}
        order["state"], self.state = after, state
        self.batch = {"running": 3, "closed": command != "release" and bool(self.batch.get("closed"))}
        return 200, order


def with_gateway(line: Line, what, state=EXECUTE):
    async def main():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            gateway = Gateway(runtime.transport, "bt", state, tree=line.tree())
            await gateway.resume()
            await gateway.tree.read_orders()
            return await what(gateway, runtime)
    return run(main(), SimClock())


def test_start_releases_the_checked_order_and_says_which_where_there_are_several():
    async def one(gateway, runtime):
        assert gateway.view()["commands"] == {"start": True, "hold": False, "unhold": False, "stop": True, "abort": True,
                                              "reset": False, "mode": False}
        assert (await gateway.command("start", "test", "the first order"))["accepted"] and gateway.state == EXECUTE
        assert gateway.view()["orders"][0]["state"] == "Running" and gateway.view()["commands"]["start"] is False
        kept = json.loads((await runtime.transport.latest("line/state"))[0].payload)
        assert kept["orchestrator"] == "bt" and kept["state"] == EXECUTE
    with_gateway(Line(), one)

    async def several(gateway, _):
        refused = await gateway.command("start", "test", "why")
        assert not refused["accepted"] and "78, 79" in refused["refused"]
        assert "not Checked" in (await gateway.command("start", "test", "why", order_number=80))["refused"]
        assert (await gateway.command("start", "test", "why", order_number=79))["accepted"]
    line = Line(orders=((78, "Checked"), (79, "Checked"), (80, "Refused")))
    with_gateway(line, several)
    assert line.asked == ["orders/orders/79/release"]

    async def none(gateway, _):
        assert gateway.view()["commands"]["start"] is False
        assert "place one first" in (await gateway.command("start", "test", "why"))["refused"]
    with_gateway(Line(orders=()), none)


def test_hold_and_unhold_go_through_the_running_order_and_to_the_controller_where_there_is_none():
    async def order(gateway, _):
        assert (await gateway.command("hold", "test", "a look"))["accepted"] and gateway.state == HELD
        assert (await gateway.command("unhold", "test", "on"))["accepted"] and gateway.state == EXECUTE
    line = Line("EXECUTE", ((78, "Running"),))
    with_gateway(line, order)
    assert line.asked == ["orders/orders/78/hold", "orders/orders/78/unhold"]
    line = Line("EXECUTE", ())
    with_gateway(line, order)
    assert line.asked == ["bt/operations/Hold", "bt/operations/Unhold"]


def test_stop_lets_the_units_on_the_line_finish_and_the_line_is_stopped_after_them():
    async def stop(gateway, _):
        assert (await gateway.command("stop", "test", "the shift ends"))["accepted"] and gateway.state == STOPPING
        line.state = "COMPLETE"                               # the last unit is done
        await gateway._read_tree()
        assert gateway.state == STOPPED and gateway.view()["commands"]["start"] is False
        assert (await gateway.command("reset", "test", "the next shift"))["accepted"] and gateway.state == IDLE
    line = Line("HELD", ((78, "Held"), (79, "Checked")))
    with_gateway(line, stop)
    assert line.asked == ["bt/operations/Complete", "orders/orders/78/unhold", "bt/operations/Reset"]

    async def idle(gateway, _):
        assert (await gateway.command("stop", "test", "nothing runs"))["accepted"] and gateway.state == STOPPED
    with_gateway(Line(), idle)

    async def old(gateway, _):
        assert "older" in (await gateway.command("stop", "test", "why"))["refused"] and gateway.state == EXECUTE
    line = Line("EXECUTE", ((78, "Running"),))
    line.complete = False
    with_gateway(line, old)

    async def preparing(gateway, _):
        assert "not taken in Starting" in (await gateway.command("stop", "test", "why"))["refused"]
    with_gateway(Line("EXECUTE", ((78, "Scheduled"),)), preparing)


def test_the_line_stays_aborted_until_its_reset_though_the_controller_starts_again():
    async def abort(gateway, _):
        assert (await gateway.command("abort", "test", "an emergency"))["accepted"] and gateway.state == ABORTED
        assert gateway.tree.why and gateway.view()["state"] == ABORTED       # it does not answer while it starts again
        while line.gone:
            await gateway.tree.read()
        assert await gateway.tree.read() == ABORTED and gateway.tree.health["state"] == "STOPPED"
        assert not (await gateway.command("start", "test", "why"))["accepted"]
        assert (await gateway.command("reset", "test", "cleared"))["accepted"] and gateway.state == IDLE
    line = Line("EXECUTE", ((78, "Running"), (79, "Checked")))
    with_gateway(line, abort)
    assert line.orders[78]["state"] == "Aborted"

    async def unseen(gateway, _):                             # reset at once, it would follow the order for ever
        await gateway.command("abort", "test", "an emergency")
        refused = await gateway.command("reset", "test", "too soon")
        assert not refused["accepted"] and "order 78" in refused["refused"] and gateway.state == ABORTED
    line = Line("EXECUTE", ((78, "Running"),))
    line.notices = False
    with_gateway(line, unseen)
    assert "bt/operations/Reset" not in line.asked


def test_an_order_planned_for_minutes_is_starting_until_its_units_run_and_says_why_it_did_not():
    async def start(gateway, _):
        assert (await gateway.command("start", "test", "the first order"))["accepted"] and gateway.state == STARTING
        view = gateway.view()
        assert view["starting"]["order"] == 78 and [c for c, can in view["commands"].items() if can] == ["abort"]
        assert not (await gateway.command("start", "test", "again"))["accepted"]
        await asyncio.sleep(120)
        await gateway._read_tree()
        assert gateway.state == EXECUTE and "starting" not in gateway.view() and "not_started" not in gateway.view()
    line = Line()
    line.planning = 100.0
    with_gateway(line, start)
    assert line.asked == ["orders/orders/78/release"]

    async def fails(gateway, _):
        assert (await gateway.command("start", "test", "the first order"))["accepted"]
        line.orders[78]["state"] = "Planning"
        await asyncio.sleep(120)
        await gateway._read_tree()
        assert gateway.state == IDLE and gateway.view()["not_started"]["order"] == 78
        assert "Planning" in gateway.view()["not_started"]["why"]
    line = Line()
    line.planning = 100.0
    with_gateway(line, fails)


def test_an_abort_while_an_order_is_planned_calls_it_off_and_nothing_begins():
    async def abort(gateway, _):
        await gateway.command("start", "test", "the first order")
        assert (await gateway.command("abort", "test", "an emergency"))["accepted"] and gateway.state == ABORTED
        assert "still being called off" in (await gateway.command("reset", "test", "too soon"))["refused"]
        await asyncio.sleep(120)
        await gateway._read_tree()
        assert gateway.state == ABORTED and line.orders[78]["state"] == "Aborted" and line.state == "STOPPED"
        assert (await gateway.command("reset", "test", "cleared"))["accepted"] and gateway.state == IDLE
    line = Line()
    line.planning = 100.0
    with_gateway(line, abort)
    assert sorted(line.asked[:3]) == ["bt/operations/Abort", "orders/orders/78/abort", "orders/orders/78/release"]
    assert line.asked[3:] == ["bt/operations/Reset"]


def test_an_order_that_began_all_the_same_is_aborted_and_the_line_stays_aborted():
    async def abort(gateway, _):
        await gateway.command("start", "test", "the first order")
        await gateway.command("abort", "test", "an emergency")
        await asyncio.sleep(120)
        for _ in range(5):                                    # the controller starts again meanwhile
            await gateway._read_tree()
            assert gateway.state == ABORTED
        assert line.asked.count("bt/operations/Abort") == 2 and line.state == "STOPPED"
        assert "after the abort" not in str(gateway.view()["not_started"]) and gateway.view()["not_started"]["order"] == 78
    line = Line()
    line.planning, line.deaf = 100.0, True
    with_gateway(line, abort)


def test_a_controller_that_does_not_answer_is_said_and_takes_no_command():
    async def gone(gateway, _):
        assert gateway.state == "Unreachable" and "does not answer" in gateway.view()["controller"]["why"]
        for command in ("start", "hold", "abort"):
            refused = await gateway.command(command, "test", "why")
            assert not refused["accepted"] and "does not answer" in refused["refused"]
        assert gateway.state == "Unreachable"
        assert not (await gateway.switch("mas", "test", "why"))["accepted"]      # it may still run
    line = Line("EXECUTE")
    line.gone = 1000
    with_gateway(line, gone)


def test_where_the_units_are_is_bt_controllers_answer_or_why_there_is_none():
    async def units(gateway, _):
        import aiohttp
        runner = await gateway.serve(0, "127.0.0.1")
        try:
            url = f"http://127.0.0.1:{runner.addresses[0][1]}/line/units"
            async with aiohttp.ClientSession() as session:
                async def get():
                    async with session.get(url) as answer:
                        return answer.status, await answer.json()
                assert await get() == (200, {"state": "EXECUTE", "units": [{"ordinal": 1, "open": []}]})
                line.old = True
                status, found = await get()
                assert status == 503 and "older than the gateway" in found["error"]
                line.gone = 1
                status, found = await get()
                assert status == 503 and "does not answer" in found["error"]
                gateway.orchestrator = "mas"
                status, found = await get()
                assert status == 409 and "not in charge" in found["error"]
        finally:
            await runner.cleanup()
    line = Line("EXECUTE")
    with_gateway(line, units)


def test_a_module_goes_to_a_person_and_back_and_the_gateway_keeps_who_and_why():
    line = Line("EXECUTE")

    async def hand(gateway, _):
        filling = f"{AAS}FillingModule"
        assert (await gateway.hand_over(filling, "a person", "test", "to clean it"))["accepted"]
        assert (await gateway.hand_over(filling, "", "test", "clean"))["accepted"]
        assert line.handed == [("HandOver", {"Resource": filling, "By": "a person"}), ("TakeBack", {"Resource": filling})]
        assert "does not keep" in (await gateway.hand_over(f"{AAS}Other", "a person", "test", "why"))["refused"]
        assert "why" in (await gateway.hand_over(filling, "a person", "test", ""))["refused"] and len(line.handed) == 3
        assert [c["command"] for c in gateway.view()["last"]][:2] == ["hand FillingModule over to a person", "take FillingModule back"]
        gateway.orchestrator = "mas"
        assert "not in charge" in (await gateway.hand_over(filling, "a person", "test", "why"))["refused"]
    with_gateway(line, hand)


def test_a_person_confirms_a_call_without_an_answer_and_the_gateway_keeps_who_and_why():
    async def confirm(gateway, _):
        taken = await gateway.confirm("urn:uuid:c", "test", "the module stands still")
        assert taken["accepted"] and taken["release"] == "follows" and gateway.view()["last"][-1]["why"] == "the module stands still"
        assert "no call" in (await gateway.confirm("urn:uuid:d", "test", "why"))["refused"]
        assert "why" in (await gateway.confirm("urn:uuid:c", "test", ""))["refused"]
        gateway.orchestrator = "mas"
        assert "not in charge" in (await gateway.confirm("urn:uuid:c", "test", "why"))["refused"]
    with_gateway(Line("EXECUTE"), confirm)


def test_the_machines_are_the_state_stores_and_one_that_is_gone_is_not_available():
    async def machines(gateway, _):
        tree = gateway.tree
        await tree.read_machines()
        found = {m["agent"]: m for m in tree.machines}
        assert found["FillingModule"]["available"] and found["FillingModule"]["connected"] is True
        assert found["FillingModule"]["task"] == f"{AAS}P/tasks/1" and found["FillingModule"]["id"] == f"{AAS}FillingModule"
        assert found["LoadingModule"]["available"] and "connected" not in found["LoadingModule"]        # nothing says where it is
        assert not found["PlanarTable"]["available"] and found["PlanarTable"]["state"] == "Aborted"
        line.dead.add(4840)                                   # its simulator ended; the store keeps its last state
        await tree.read_machines()
        gone = next(m for m in tree.machines if m["agent"] == "FillingModule")
        assert gone["state"] == "Execute" and gone["connected"] is False and not gone["available"] and "4840" in gone["why"]
    line = Line()
    with_gateway(line, machines)


def test_the_orchestrator_is_switched_with_the_line_at_rest_only():
    async def switch(gateway, _):
        assert "Idle or Stopped" in (await gateway.switch("mas", "test", "why"))["refused"]
        line.state = "COMPLETE"
        assert (await gateway.switch("mas", "test", "the agents' turn"))["accepted"] and gateway.state == IDLE
        assert "orders" not in gateway.view() and gateway.view()["commands"]["start"] is True
        assert (await gateway.switch("bt", "test", "and back"))["accepted"] and gateway.view()["controller"]["state"] == "COMPLETE"
    line = Line("EXECUTE", ((78, "Running"),))
    with_gateway(line, switch)
