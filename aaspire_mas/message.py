"""The message every agent sends: the I4.0 language's frame (VDI/VDE 2193-1) and its interaction
elements, as JSON.

The frame says which protocol a message belongs to, which of the protocol's messages it is, who
sends it to whom, which conversation it is part of and which message it answers; the interaction
elements are AAS submodel elements, the JSON an AAS server holds:

    {"frame": {"semanticProtocol": {...}, "type": "callForProposal", "messageId": "...",
               "conversationId": "...", "inReplyTo": "...", "replyBy": 1730000000000,
               "sender": {"identification": {"id": "<agent>"}, "role": {"name": "serviceRequester"}},
               "receiver": {"identification": {"id": "<agent>"}, "role": {"name": "serviceProvider"}}},
     "interactionElements": [...]}

The names of the frame's fields are those of VDI/VDE 2193-1 as the OvGU testbed (2019) implements them
(docs/agents-literature.md, section 5.1). The protocols are in ``aaspire_mas.protocols``.

**Who.** ``sender`` and ``receiver`` are the agents' addresses (their names on the line: the transport
routes by them); ``sender_id`` and ``receiver_id`` are what the frame says, the AAS IDs they speak as
(``Runtime.directory``). The sender's address travels beside the frame (the transport's attachment,
``from``), so an answer finds its way back; a message without it (another implementation's) is
answered to its sender's ID. A message without a receiver is a call to many (a broadcast).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import uuid

from . import vocabulary


def new_id() -> str:
    return str(uuid.uuid4())


@dataclass
class I40Message:
    type: str
    sender: str
    receiver: str
    conversation: str
    elements: list[dict] = field(default_factory=list)       # interaction elements (submodel elements)
    sender_role: str = ""
    receiver_role: str = ""
    message_id: str = field(default_factory=new_id)
    reply_to: str | None = None                              # the message this one answers
    reply_by: int | None = None                              # ms since the epoch: answers after it are not taken
    protocol: str = ""
    sender_id: str = ""                                      # the AAS IDs in the frame ("": the address)
    receiver_id: str = ""
    # Not part of the frame: what the sender's trace said the message was about (unit, batch, step,
    # its causation), carried beside it (the transport's attachment) so the receiver's trace says it too.
    context: dict = field(default_factory=dict, compare=False, repr=False)

    def frame(self) -> dict:
        found = {
            "semanticProtocol": {"type": "ExternalReference",
                                 "keys": [{"type": "GlobalReference", "value": self.protocol}]},
            "type": self.type, "messageId": self.message_id,
            "sender": _member(self.sender_id or self.sender, self.sender_role),
        }
        if self.receiver_id or self.receiver:            # none: a call to many (a broadcast, 2193-1 Table 1)
            found["receiver"] = _member(self.receiver_id or self.receiver, self.receiver_role)
        if self.conversation:
            found["conversationId"] = self.conversation
        if self.reply_to:
            found["inReplyTo"] = self.reply_to
        if self.reply_by is not None:
            found["replyBy"] = self.reply_by
        return found

    def to_dict(self) -> dict:
        """The message as JSON: its elements with their semantic IDs (the ID semantic level, VDI/VDE
        2193-1 section 4.3) unless its protocol's partners agreed to leave them out (``vocabulary``)."""
        elements = self.elements if self.protocol in vocabulary.ID_FREE else vocabulary.described(self.elements)
        return {"frame": self.frame(), "interactionElements": elements}

    def to_json(self) -> str:
        return json.dumps(self.to_dict())

    def to_bytes(self) -> bytes:
        return self.to_json().encode()

    @classmethod
    def from_json(cls, text: str | bytes, attachment: dict | None = None) -> "I40Message":
        """A message as the standard allows it: ``type``, ``sender``, ``messageId`` and
        ``semanticProtocol`` must be there; ``receiver`` (none: a broadcast), ``conversationId``,
        ``role`` (under the sender and receiver, as Annex C has it, or in the frame, as Table 1 does),
        ``inReplyTo`` (or ``replyTo``) and ``replyBy`` may be left out. A missing mandatory field is a
        KeyError. ``attachment``: what the transport carried beside it; its ``from`` is the sender's
        address (else the sender's ID is). The receiver's address is the receiving agent's to set."""
        data = json.loads(text)
        f = data["frame"]
        sender, receiver = f["sender"], f.get("receiver") or {}
        protocol = f["semanticProtocol"]
        sender_id = sender["identification"]["id"]
        receiver_id = (receiver.get("identification") or {}).get("id", "")
        came_from = (attachment or {}).get("from")
        return cls(type=f["type"], sender=came_from if isinstance(came_from, str) and came_from else sender_id,
                   receiver=receiver_id, sender_id=sender_id, receiver_id=receiver_id,
                   conversation=f.get("conversationId") or "",
                   elements=data.get("interactionElements") or [],
                   sender_role=_role(sender) or _role(f), receiver_role=_role(receiver),
                   message_id=f["messageId"], reply_to=f.get("inReplyTo", f.get("replyTo")), reply_by=f.get("replyBy"),
                   protocol=protocol if isinstance(protocol, str) else protocol["keys"][0]["value"])

    def answer(self, type_: str, elements: list[dict] | None = None, role: str = "") -> "I40Message":
        """The message that answers this one: to its sender, in its conversation and protocol."""
        return I40Message(type_, self.receiver, self.sender, self.conversation, elements or [],
                          sender_role=role or self.receiver_role, receiver_role=self.sender_role,
                          reply_to=self.message_id, protocol=self.protocol,
                          sender_id=self.receiver_id, receiver_id=self.sender_id)


def _member(id_: str, role: str) -> dict:
    """A conversation member (Annex C): its identification and, if it has one, its role."""
    return {"identification": {"id": id_}, **({"role": {"name": role}} if role else {})}


def _role(member: dict) -> str:
    role = member.get("role")
    return (role.get("name") or "") if isinstance(role, dict) else ""


def reply_by(seconds: float, now: float) -> int:
    """A replyBy ``seconds`` after ``now`` (seconds since the epoch, the agent's clock)."""
    return int((now + seconds) * 1000)


def expired(message: I40Message, now: float) -> bool:
    """Whether ``message``'s replyBy has passed at ``now``."""
    return message.reply_by is not None and now * 1000 > message.reply_by
