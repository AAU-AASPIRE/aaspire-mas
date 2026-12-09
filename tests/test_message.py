"""The I4.0 message's frame as VDI/VDE 2193-1 has it: its mandatory fields, and its optional ones
read when there and not required."""
import json

import pytest

from aaspire_mas.message import I40Message


def standard_shaped(**leave_out) -> dict:
    """A message shaped as the standard's Annex C has it (the 2019 AAS metamodel: idType, modelType
    as an object), every optional field of the frame there."""
    frame = {
        "semanticProtocol": {"keys": [{"type": "GlobalReference", "local": False, "idType": "IRI",
                                       "value": "https://example.org/protocols/bidding/1/0"}]},
        "type": "callForProposal", "messageId": "m-1", "conversationId": "c-1", "replyBy": 1730000000000,
        "sender": {"identification": {"id": "https://example.org/aas/requester", "idType": "IRI"},
                   "role": {"name": "serviceRequester"}},
        "receiver": {"identification": {"id": "https://example.org/aas/provider", "idType": "IRI"},
                     "role": {"name": "serviceProvider"}},
    }
    for name in leave_out:
        frame.pop(name)
    return {"frame": frame, "interactionElements": [
        {"idShort": "Duration", "modelType": {"name": "Property"}, "valueType": {"dataObjectType": {"name": "double"}},
         "value": 8.0}]}


def test_a_standard_shaped_message_is_read():
    message = I40Message.from_json(json.dumps(standard_shaped()))
    assert (message.type, message.sender, message.receiver, message.conversation) == (
        "callForProposal", "https://example.org/aas/requester", "https://example.org/aas/provider", "c-1")
    assert (message.sender_role, message.receiver_role, message.reply_by) == ("serviceRequester", "serviceProvider", 1730000000000)
    assert message.protocol == "https://example.org/protocols/bidding/1/0" and message.elements[0]["value"] == 8.0


@pytest.mark.parametrize("left_out", ["receiver", "conversationId", "replyBy"])
def test_the_optional_fields_may_be_left_out(left_out):
    message = I40Message.from_json(json.dumps(standard_shaped(**{left_out: True})))
    assert message.type == "callForProposal" and message.sender == "https://example.org/aas/requester"


def test_without_a_receiver_it_is_a_broadcast():
    message = I40Message.from_json(json.dumps(standard_shaped(receiver=True)))
    assert message.receiver == "" and message.receiver_role == ""


def test_a_role_in_the_frame_as_table_1_has_it_is_the_senders():
    data = standard_shaped()
    del data["frame"]["sender"]["role"]
    data["frame"]["role"] = {"name": "serviceRequester"}
    assert I40Message.from_json(json.dumps(data)).sender_role == "serviceRequester"


@pytest.mark.parametrize("mandatory", ["type", "sender", "messageId", "semanticProtocol"])
def test_a_mandatory_field_missing_is_not_a_message(mandatory):
    with pytest.raises(KeyError):
        I40Message.from_json(json.dumps(standard_shaped(**{mandatory: True})))


def test_a_call_to_many_is_written_without_a_receiver():
    frame = I40Message("callForProposal", "requester", "", "c", protocol="p").frame()
    assert "receiver" not in frame and frame["sender"] == {"identification": {"id": "requester"}}


def test_written_and_read_back_it_is_the_same():
    sent = I40Message("proposal", "a", "", "c", [{"idShort": "Price", "value": "1"}], "serviceProvider",
                      "serviceRequester", reply_to="m-0", reply_by=5, protocol="p",
                      sender_id="https://example.org/aas/a", receiver_id="https://example.org/aas/b")
    read = I40Message.from_json(sent.to_json(), {"from": "a"})
    read.receiver = ""                                        # the receiving agent's address: its own to set
    assert read == sent


def test_the_frame_says_aas_ids_and_the_attachment_the_address():
    sent = I40Message("book", "vial-1", "filler-1", "c", protocol="p",
                      sender_id="https://example.org/aas/Vial2mLAAS#u1", receiver_id="https://example.org/aas/FillingModuleAAS")
    frame = sent.frame()
    assert frame["sender"]["identification"]["id"] == "https://example.org/aas/Vial2mLAAS#u1"
    assert frame["receiver"]["identification"]["id"] == "https://example.org/aas/FillingModuleAAS"
    read = I40Message.from_json(sent.to_json(), {"from": "vial-1"})
    assert (read.sender, read.sender_id) == ("vial-1", "https://example.org/aas/Vial2mLAAS#u1")
    answer = read.answer("agree")                             # back to the address, from the ID it was sent to
    assert (answer.receiver, answer.receiver_id, answer.sender_id) == (
        "vial-1", "https://example.org/aas/Vial2mLAAS#u1", "https://example.org/aas/FillingModuleAAS")


def test_without_the_address_beside_it_the_sender_is_its_id():
    read = I40Message.from_json(json.dumps(standard_shaped()))
    assert read.sender == read.sender_id == "https://example.org/aas/requester"
