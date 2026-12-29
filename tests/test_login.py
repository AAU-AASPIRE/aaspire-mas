"""The gateway's login: an order over HTTP is its key's owner's; reading and an abort need no key."""
import asyncio
import json

import pytest

pytest.importorskip("aiohttp")
import aiohttp                                                                 # noqa: E402

from aaspire_mas import Runtime                                                # noqa: E402
from aaspire_mas.gateway import ABORTED, EXECUTE, HELD, Gateway                # noqa: E402
from aaspire_mas.keys import Keys, main as keys_main                           # noqa: E402
from aaspire_mas.trace import MemoryTracer                                     # noqa: E402


def served(main, keys):
    async def inside():
        async with Runtime(tracer=MemoryTracer()) as runtime:
            gateway = Gateway(runtime.transport, state=EXECUTE, seconds=0.5, module_seconds=0.5, keys=keys)
            runner = await gateway.serve(0, "127.0.0.1")
            base = f"http://127.0.0.1:{runner.addresses[0][1]}"
            try:
                async with aiohttp.ClientSession(base) as session:
                    async def post(path, key=None, scheme="Bearer", **data):
                        headers = {"Authorization": f"{scheme} {key}"} if key is not None else {}
                        async with session.post(path, json=data, headers=headers) as answer:
                            return answer.status, await answer.json(), answer.headers
                    return await main(gateway, session, post)
            finally:
                await runner.cleanup()
    return asyncio.run(inside())


HOLD = {"command": "hold", "by": "the director", "why": "a look"}


def test_an_order_is_its_key_s_owner_s_whatever_the_order_says(tmp_path):
    keys = Keys(tmp_path / "keys.json")
    key = keys.add("anna")

    async def main(gateway, session, post):
        status, entry, _ = await post("/line/command", key, **HOLD)
        return status, entry["by"], gateway.state
    assert served(main, keys) == (200, "anna", HELD)


PATHS = ["/line/command", "/line/orchestrator", "/line/stock", "/line/skill", "/line/shuttle", "/line/module",
         "/line/confirm", "/line/handover"]


@pytest.mark.parametrize("key, scheme", [(None, "Bearer"), ("", "Bearer"), ("wrong", "Bearer"), ("the key", "Basic")])
def test_without_a_known_key_no_order_is_taken_and_the_answer_says_why(tmp_path, key, scheme):
    keys = Keys(tmp_path / "keys.json")
    known = keys.add("anna")

    async def main(gateway, session, post):
        found = [await post(path, known if key == "the key" else key, scheme, **HOLD) for path in PATHS]
        assert all("log in" in entry["refused"] and entry["accepted"] is False for _, entry, _ in found)
        assert all(headers["Access-Control-Allow-Origin"] == "*" for _, _, headers in found)       # the web UI can read why
        return {status for status, _, _ in found}, gateway.state, gateway.commands
    assert served(main, keys) == ({401}, EXECUTE, [])


@pytest.mark.parametrize("key", [None, "wrong"])
def test_an_abort_needs_no_key_and_is_marked(tmp_path, key):
    keys = Keys(tmp_path / "keys.json")
    keys.add("anna")

    async def main(gateway, session, post):
        status, entry, _ = await post("/line/command", key, command="abort", by="anna", why="smoke")
        return status, entry["by"], gateway.state
    assert served(main, keys) == (200, "anna (not logged in)", ABORTED)


def test_the_word_abort_opens_no_other_order(tmp_path):
    keys = Keys(tmp_path / "keys.json")
    keys.add("anna")

    async def main(gateway, session, post):
        return (await post("/line/module", None, command="abort", agent="filling", action="recover", by="x", why="y"))[0]
    assert served(main, keys) == 401


def test_the_line_is_read_without_a_key_and_says_that_orders_need_one(tmp_path):
    async def main(gateway, session, post):
        async with session.get("/line") as answer:
            view = await answer.json()
        async with session.options("/line/command") as answer:
            return view["login"], "Authorization" in answer.headers["Access-Control-Allow-Headers"]
    keys = Keys(tmp_path / "keys.json")
    keys.add("anna")
    assert served(main, keys) == (True, True)
    assert served(main, None) == (False, True)


def test_without_keys_the_gateway_takes_orders_as_before():
    async def main(gateway, session, post):
        status, entry, _ = await post("/line/command", **HOLD)
        return status, entry["by"]
    assert served(main, None) == (200, "the director")


def test_a_key_taken_away_or_replaced_counts_no_more_without_a_restart(tmp_path):
    keys, editor = Keys(tmp_path / "keys.json"), Keys(tmp_path / "keys.json")
    first = editor.add("anna")
    assert keys.who(f"Bearer {first}") == "anna"
    second = editor.add("anna")
    other = editor.add("bo")
    assert (keys.who(f"Bearer {first}"), keys.who(f"Bearer {second}"), keys.who(f"bearer {other}")) == (None, "anna", "bo")
    editor.remove("anna")
    assert keys.who(f"Bearer {second}") is None and keys.who(f"Bearer {other}") == "bo"


def test_a_key_file_that_is_missing_or_broken_lets_nobody_in_and_is_not_written_over(tmp_path):
    path = tmp_path / "keys.json"
    keys = Keys(path)
    assert keys.who("Bearer x") is None
    path.write_text("{ broken", encoding="utf-8")
    assert keys.who("Bearer x") is None
    assert keys_main([str(path), "add", "anna"]) == 1 and path.read_text(encoding="utf-8") == "{ broken"


def test_the_file_never_holds_a_key(tmp_path, capsys):
    path = tmp_path / "keys.json"
    assert keys_main([str(path), "add", "anna"]) == 0
    key = capsys.readouterr().out.split()[-1]
    assert key not in path.read_text(encoding="utf-8") and list(json.loads(path.read_text(encoding="utf-8"))) == ["anna"]
    assert Keys(path).who(f"Bearer {key}") == "anna"
    assert keys_main([str(path), "remove", "bo"]) == 1 and keys_main([str(path), "add"]) == 1
