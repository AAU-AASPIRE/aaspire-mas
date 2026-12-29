"""The contract net (FIPA's Contract Net Protocol, as VDI/VDE 2193-2's bidding has it), generic:
whatever the task, the same messages and the same rules.

1. The **initiator** calls for proposals (``callForProposal``, the task in its interaction elements, a
   ``replyBy``). The participants are reached by name (``to``: their inboxes) or by key (``key``: every
   agent serving a key that meets it answers the call as a query: Zenoh's call to many, so the
   initiator need not know who offers what).
2. Each **participant** answers by the deadline: a ``proposal`` (binding: it holds what it proposed
   until it is accepted, rejected or its decision is late), a ``refuseProposal`` (with its reasons;
   ``Busy`` when only busy), or ``notUnderstood``.
3. The initiator ends the round when every participant asked has answered, every queried server has
   finished, or the deadline has passed. A participant that is not there (its inbox has nobody) is
   not waited for.
4. It **awards** the round: ``acceptProposal`` to the one it chose (or none), ``rejectProposal`` to the
   others; and waits for the **result**: ``informConfirm`` or ``failure``. While it waits it may ``cancel`` what it
   accepted (FIPA's cancel): a participant that can still stop ends it with a ``failure``. A proposal that comes after
   its round is over is rejected (``LateProposals``), so it does not hold its participant.
5. **A result that never comes.** While it waits, the initiator asks the participant every ``CHECK_SECONDS`` whether
   it still carries out what it accepted (``work/<agent>``: "doing" or "unknown"). One that knows nothing of it, twice,
   was started again or stopped just as it was accepted: no result comes, and the wait ends then and not after its whole
   time. One that does not answer (it is away, or being started again) is waited for.
6. **A failure whose end is not known** (``InQuestion``: the machine was lost, or aborted, in the middle of it) says so
   (``in_question``): whoever asked must not take it for "not done".

``Initiator.call`` gives the ``Round``; a participant agent adds ``Calls`` and ``Awards`` (and serves its
keys with ``serve_calls``) and implements ``propose(call)``, ``perform(accept)`` and ``rejected(message)`` (and ``cancelled(message)`` where it can stop).
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from ..agent import Agent, Match, OnMessage
from ..message import I40Message, new_id
from . import bidding as b


CHECK_SECONDS = 10.0             # between two looks at whether what was accepted is still carried out
AGAIN_SECONDS = 2.0              # after the first "unknown", once more (its result may be on its way)
DOING, UNKNOWN = b"doing", b"unknown"


class InQuestion(Exception):
    """What was begun ended without its end being known: neither done nor not done."""


def in_question(message: I40Message) -> bool:
    """Whether a ``failure`` says that how it ended is not known."""
    return any(e.get("idShort") == "InQuestion" and str(e.get("value")).lower() == "true" for e in message.elements)


@dataclass
class Round:
    agent: Agent
    id: str
    proposals: list[I40Message] = field(default_factory=list)
    refusals: list[I40Message] = field(default_factory=list)
    not_understood: list[I40Message] = field(default_factory=list)
    unreached: set[str] = field(default_factory=set)            # named participants that were not there
    ended: str = ""                                             # completed, deadline
    awarded: I40Message | None = None

    @property
    def busy(self) -> int:
        """Refusals only because the participant was busy."""
        return sum(any(e.get("idShort") == "Busy" and str(e.get("value")).lower() == "true" for e in r.elements)
                   for r in self.refusals)

    async def reject(self, but: I40Message | None = None, role: str = b.REQUESTER, only: list[I40Message] | None = None) -> None:
        """Reject the proposals (``only`` those), all ``but`` one."""
        for proposal in only if only is not None else self.proposals:
            if proposal is not but:
                await self.agent.send(proposal.answer(b.REJECT, [], role))

    async def accept(self, chosen: I40Message, elements: list[dict] | None = None, role: str = b.REQUESTER) -> bool:
        """Award ``chosen``; whether its participant was there to take it (not: nothing was begun, and no result
        comes)."""
        self.awarded = chosen
        return await self.agent.send(chosen.answer(b.ACCEPT, elements if elements is not None else chosen.elements, role))

    async def cancel(self, role: str = b.REQUESTER) -> None:
        """What was accepted is no longer wanted: the result, if it could still be stopped, is a failure."""
        await self.agent.send(self.awarded.answer(b.CANCEL, [], role))

    async def result(self, seconds: float) -> I40Message | None:
        """The awarded participant's ``informConfirm`` or ``failure`` within ``seconds``; a proposal of
        this round that comes meanwhile is rejected. None: none came in time, or the participant knows nothing of it."""
        clock = self.agent.clock
        end = clock.monotonic() + max(0.0, seconds)
        unknown = 0
        with self.agent.conversation(self.id) as step:
            while True:
                left = end - clock.monotonic()
                message = await step.receive(timeout=min(left, AGAIN_SECONDS if unknown else CHECK_SECONDS))
                if message is None:
                    if clock.monotonic() >= end:
                        return None
                    if unknown >= 2:
                        self.agent.trace("conversation", conversation=self.id, event="lost", awarded=self.awarded.sender)
                        return None
                    unknown = unknown + 1 if await self._unknown() else 0
                elif message.type in (b.DONE, b.FAILED):
                    return message
                elif message.type == b.PROPOSAL:
                    await self.agent.send(message.answer(b.REJECT, [], b.REQUESTER))

    async def _unknown(self) -> bool:
        """Whether the awarded participant says that it does not carry this out (not: it did not answer)."""
        if self.awarded is None:
            return False
        try:
            found = await self.agent.runtime.transport.query(f"work/{self.awarded.sender}", self.id.encode(), 1.0)
        except (OSError, RuntimeError) as e:
            self.agent.trace("error", where="work", error=f"{self.awarded.sender} was not asked: {type(e).__name__}: {e}")
            return False
        return bool(found) and all(bytes(s.payload) == UNKNOWN for s in found)


class Initiator:
    """An agent's side as initiator of contract nets."""

    def __init__(self, agent: Agent, protocol: str = b.BIDDING, role: str = b.REQUESTER, provider: str = b.PROVIDER):
        self.agent, self.protocol, self.role, self.provider = agent, protocol, role, provider

    async def call(self, elements: list[dict], to: list[str] = (), key: str | list[str] | None = None,
                   seconds: float = 3.0, type_: str = b.CALL) -> Round:
        """Call for proposals: to the named participants and to every server of ``key`` (one key
        expression or several, asked at once; each server answers once); the round once every one
        asked has answered or ``seconds`` have passed."""
        keys = [key] if isinstance(key, str) else list(key or [])
        agent = self.agent
        found = Round(agent, new_id())
        deadline = agent.clock.deadline(seconds)

        def take(answer: I40Message) -> None:
            if answer.type == b.PROPOSAL and answer.elements:
                found.proposals.append(answer)
            elif answer.type in (b.REFUSE,):
                found.refusals.append(answer)
            elif answer.type == b.NOT_UNDERSTOOD:
                found.not_understood.append(answer)

        with agent.conversation(found.id, deadline=deadline, expect=list(to)) as conversation:
            for name in to:
                await conversation.send(I40Message(type_, agent.address, name, found.id, list(elements), self.role,
                                                   self.provider, reply_by=conversation.reply_by, protocol=self.protocol))
            found.unreached = set(conversation.undelivered)

            async def named():
                async for answer in conversation.answers():
                    take(answer)
                return conversation.ended

            answered: set[str] = set(to)                 # asked by name: its answer comes there

            refused: dict[str, I40Message] = {}

            async def keyed(key: str):
                call = I40Message(type_, agent.address, "", found.id, list(elements), self.role, self.provider,
                                  reply_by=conversation.reply_by, protocol=self.protocol)
                async for answer in agent.ask(key, call, max(0.0, deadline - agent.clock.now())):
                    if answer.sender in answered and not (answer.type == b.PROPOSAL and answer.sender in refused):
                        continue                           # answered already (a proposal wins over a refusal)
                    if answer.sender in refused:
                        old = refused.pop(answer.sender)
                        for answers in (found.refusals, found.not_understood):
                            if old in answers:
                                answers.remove(old)
                    answered.add(answer.sender)
                    if answer.type != b.PROPOSAL:
                        refused[answer.sender] = answer
                    take(answer)
                return "completed" if agent.clock.now() < deadline else "deadline"

            ends = await asyncio.gather(named(), *(keyed(k) for k in keys))
        found.ended = "deadline" if "deadline" in ends else "completed"
        return found


class LateProposals(OnMessage):
    """An initiator's: a proposal whose round is over is rejected, so it does not hold its participant."""
    matches = Match(type=b.PROPOSAL)

    async def handle(self, message: I40Message) -> None:
        await self.send(message.answer(b.REJECT, [], b.REQUESTER))


# The participant's side ---------------------------------------------------------------------------------

class Calls(OnMessage):
    """A participant's: each call for proposals sent to its inbox answered with ``agent.propose``."""
    matches = Match(type=b.CALL)

    async def handle(self, call: I40Message) -> None:
        answer = await self.agent.propose(call)
        if answer is not None:
            await self.send(answer)


def under_way(agent: Agent) -> set[str]:
    """The conversations whose accepted proposal the agent carries out now."""
    return agent.__dict__.setdefault("_under_way", set())


async def serve_work(agent: Agent) -> None:
    """Say on ``work/<agent>`` whether a conversation's accepted proposal is carried out (``Round.result`` asks)."""
    async def answer(request) -> bytes:
        return DOING if bytes(request.payload or b"").decode() in under_way(agent) else UNKNOWN
    await agent.serve(f"work/{agent.address}", answer)


class Awards(OnMessage):
    """A participant's: an acceptance is performed (``agent.perform``, in a task of its own, so the next
    decision is not kept waiting) and its result or failure sent; a rejection is ``agent.rejected``, a cancellation
    ``agent.cancelled`` (none: it carries on)."""
    matches = Match(type=(b.ACCEPT, b.REJECT, b.CANCEL), protocol=b.BIDDING)

    async def handle(self, decision: I40Message) -> None:
        agent = self.agent
        if decision.type == b.REJECT:
            await agent.rejected(decision)
            return
        if decision.type == b.CANCEL:
            if hasattr(agent, "cancelled"):
                await agent.cancelled(decision)
            return
        under_way(agent).add(decision.conversation)
        agent.spawn(self._perform(decision), "perform")

    async def _perform(self, accept: I40Message) -> None:
        agent = self.agent
        try:
            elements = await agent.perform(accept)
            answer = accept.answer(b.DONE, elements or [], b.PROVIDER)
        except Exception as e:                           # noqa: BLE001 (the initiator is told why)
            why = [{"modelType": "MultiLanguageProperty", "idShort": "Reason",
                    "value": [{"language": "en", "text": f"{type(e).__name__}: {e}"[:500]}]}]
            if isinstance(e, InQuestion):
                why.append({"modelType": "Property", "idShort": "InQuestion", "valueType": "xs:boolean", "value": "true"})
            answer = accept.answer(b.FAILED, why, b.PROVIDER)
        try:
            await agent.send(answer)
        finally:
            under_way(agent).discard(accept.conversation)


async def serve_calls(agent: Agent, key: str) -> None:
    """Answer the calls (and other requests: ``agent.answer``) that come as queries under ``key``. A
    request that reaches the agent under several of its keys (one query meeting them all) is answered
    once."""
    seen = agent.__dict__.setdefault("_requests_answered", {})

    async def answer(message: I40Message) -> I40Message | None:
        if message.message_id in seen:
            return None
        seen[message.message_id] = True
        while len(seen) > 1000:
            seen.pop(next(iter(seen)))
        if message.type == b.CALL:
            return await agent.propose(message)
        return await agent.answer(message)
    await agent.answer_requests(key, answer)
