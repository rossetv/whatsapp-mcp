"""The tools that hand a file to another app, and send one that was handed over once the person says yes."""

import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import sys
import threading
import time
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import mcp_types as types
import pytest
import requests
from mcp import StdioServerParameters
from mcp.client.client import Client

import handed
import handover
import main
import upload_server
import uploads
import whatsapp

NOW = datetime(2026, 1, 15, 12, tzinfo=UTC).timestamp()
MODERN = "2026-07-28"
NUMBER = "15550001111"
PERSON = f"{NUMBER}@s.whatsapp.net"
GROUP = "120000000000000001@g.us"
PDF = b"%PDF-1.7 made up" + b" " * (1_200_000 - 16)
DIGEST = hashlib.sha256(PDF).hexdigest()  # what the copying app reports
YES = types.ElicitResult(action="accept", content={})
# What a server has without any setting for handing files over.
TOOLS_WITHOUT_HANDOVER = """download_media get_chat get_contact get_contact_chats get_direct_chat_by_contact
get_last_interaction get_message_context get_message_status list_chats list_messages mark_messages_read
search_contacts send_audio_message send_file send_message send_reaction transcribe_audio view_media""".split()


class Bridge:
    """Stands in for the bridge's HTTP answers."""

    def __init__(self):
        self.asked = []
        self.sent = []
        self.person = {"success": True, "kind": "person", "phone_jid": PERSON, "on_whatsapp": True}
        self.group = {
            "success": True,
            "kind": "group",
            "name": "Made-up Group",
            "participants": 12,
            "not_in_contacts": 0,
            "people_digest": "a" * 64,
        }
        self.send_answer = {"status": "sent", "message": "Message sent", "message_id": "ID1"}

    def post(self, url, json=None, **_):
        if url.endswith("/recipient"):
            self.asked.append(json["jid"])
            answer = self.group if json["jid"].endswith("@g.us") else self.person
        else:
            assert url.endswith(("/send-handed", "/send")), url
            self.sent.append(json)
            answer = self.send_answer
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(status_code=200, json=lambda: answer)


@pytest.fixture
def clock(monkeypatch):
    now = [NOW]
    monkeypatch.setattr(handed.time, "time", lambda: now[0])
    return now


@pytest.fixture
def bridge(monkeypatch):
    fake = Bridge()
    monkeypatch.setattr(whatsapp.requests, "post", fake.post)
    return fake


@pytest.fixture
def store(tmp_path, monkeypatch):
    folder = tmp_path / "store"
    folder.mkdir()
    messages = sqlite3.connect(folder / "messages.db")
    messages.executescript(
        """
        CREATE TABLE chats (jid TEXT PRIMARY KEY, name TEXT);
        CREATE TABLE messages (id TEXT, chat_jid TEXT, media_type TEXT, filename TEXT, timestamp TIMESTAMP);
        """
    )
    messages.execute("INSERT INTO chats VALUES (?, 'Made-up Group')", (GROUP,))
    messages.execute(
        "INSERT INTO messages VALUES ('M1', ?, 'document', 'a.pdf', '2025-03-03 10:00:00+00:00')", (PERSON,)
    )
    messages.commit()
    contacts = sqlite3.connect(folder / "whatsapp.db")
    contacts.executescript(
        """
        CREATE TABLE whatsmeow_contacts (their_jid TEXT, full_name TEXT, push_name TEXT);
        CREATE TABLE whatsmeow_lid_map (lid TEXT PRIMARY KEY, pn TEXT UNIQUE);
        """
    )
    contacts.execute("INSERT INTO whatsmeow_contacts VALUES (?, 'Elena Marsh', 'Chosen By Them')", (PERSON,))
    contacts.commit()
    monkeypatch.setattr(whatsapp, "MESSAGES_DB_PATH", str(folder / "messages.db"))
    monkeypatch.setattr(whatsapp, "WHATSMEOW_DB_PATH", str(folder / "whatsapp.db"))
    yield SimpleNamespace(folder=folder, contacts=contacts)
    messages.close()
    contacts.close()


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    tickets, files = tmp_path / "tickets", tmp_path / "send-files"
    tickets.mkdir()
    files.mkdir()
    monkeypatch.setenv("WHATSAPP_UPLOAD_TICKETS", str(tickets))
    monkeypatch.setenv("WHATSAPP_SEND_FILES", str(files))
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/drop")
    monkeypatch.delenv("WHATSAPP_HANDOVER", raising=False)
    return SimpleNamespace(tickets=tickets, files=files)


@pytest.fixture
def server(dirs, store, bridge, clock):
    server = main._Server("t")
    main.register_handover_tools(server)
    return server


def arrive(dirs, name="Boiler warranty 2024.pdf", content=PDF, since="2025-03-03T10:00:00Z"):
    """A file that another app handed over, written as upload_server writes it."""
    code, file_id, expires = uploads.create_send_ticket(dirs.tickets)
    folder = dirs.files / file_id
    folder.mkdir()
    final = folder / name
    final.write_bytes(content)
    details = uploads.drop_details("archive", urllib.parse.quote(name), since, None)
    upload_server._record(final, details, len(content), hashlib.sha256(content).hexdigest(), expires)
    return file_id


async def cannot_be_called(*_):
    raise AssertionError("the tests answer by hand")


def client(server, **options):
    options.setdefault("elicitation_callback", cannot_be_called)
    options.setdefault("mode", MODERN)
    return Client(server, **options)


async def call(session, arguments, **answer):
    return await session.session.call_tool("send_handed_file", arguments, allow_input_required=True, **answer)


async def ask(session, file_id, recipient=NUMBER, message="Here is the warranty.", sha256=DIGEST, **more):
    arguments = {"file_id": file_id, "recipient": recipient, "message": message, "sha256": sha256, **more}
    question = await call(session, arguments)
    assert isinstance(question, types.InputRequiredResult), question
    return arguments, question.input_requests["send"].params.message, question.request_state


async def answer(session, arguments, state, reply=YES):
    result = await call(session, arguments, input_responses={"send": reply}, request_state=state)
    return result.structured_content.get("result", result.structured_content)


async def refused(session, arguments):
    result = await call(session, {"sha256": DIGEST, **arguments})
    assert not isinstance(result, types.InputRequiredResult), result.input_requests
    return result.structured_content.get("result", result.structured_content)


def waits(dirs, file_id):
    return uploads.read_send_file(dirs.tickets, dirs.files, file_id)[0] is uploads.SendState.HERE


async def test_the_question_names_the_contact_the_file_and_the_message_and_a_yes_sends_exactly_that(
    server, dirs, bridge
):
    file_id = arrive(dirs)
    async with client(server) as session:
        arguments, words, state = await ask(session, file_id)
        assert words == (
            "WhatsApp: Send to ‘Elena Marsh’, +15550001111, on WhatsApp the file ‘Boiler warranty 2024.pdf’ "
            "(PDF, 1.2 MB, in Archive since 3 March 2025)? Submit sends it. Message: ‘Here is the warranty.’"
        )
        assert bridge.sent == []

        done = await answer(session, arguments, state)

    assert (done["status"], done["message_id"]) == ("sent", "ID1")
    assert bridge.sent == [
        {
            "recipient": PERSON,
            "path": str(dirs.files / file_id / "Boiler warranty 2024.pdf"),
            "file_name": "Boiler warranty 2024.pdf",
            "caption": "Here is the warranty.",
            "sha256": hashlib.sha256(PDF).hexdigest(),
        }
    ]
    assert not waits(dirs, file_id)


@pytest.mark.parametrize(("size", "said"), [(400, "400 bytes"), (2_999, "2 KB"), (999_999, "999 KB")])
async def test_the_question_gives_a_small_files_size_in_decimal_units(server, dirs, size, said):
    content = b"%PDF-".ljust(size)
    file_id = arrive(dirs, content=content)
    async with client(server) as session:
        _, words, _ = await ask(session, file_id, sha256=hashlib.sha256(content).hexdigest())
    assert f"(PDF, {said}, " in words


async def test_the_question_for_a_group_says_how_many_are_in_it(server, dirs):
    file_id = arrive(dirs, since="2026-01-15T11:58:00Z")
    async with client(server) as session:
        _, words, _ = await ask(session, file_id, GROUP, "")
    assert words == (
        "WhatsApp: Send to the group ‘Made-up Group’, 12 people, all in your contacts, on WhatsApp the file ‘Boiler warranty 2024.pdf’ "
        "(PDF, 1.2 MB, in Archive since 2 minutes ago)? Submit sends it. No message."
    )


@pytest.mark.parametrize(
    "unsaved, said",
    [
        (3, "12 people, 3 of them not in your contacts, on"),
        (None, "12 people (your contacts could not be checked), on"),
    ],
)
async def test_the_question_says_how_many_of_a_group_are_strangers(server, dirs, bridge, unsaved, said):
    bridge.group["not_in_contacts"] = unsaved
    if unsaved is None:
        del bridge.group["not_in_contacts"]
    file_id = arrive(dirs)
    async with client(server) as session:
        _, words, _ = await ask(session, file_id, GROUP)
    assert said in words


async def test_a_bridge_that_does_not_say_who_is_in_a_group_is_not_guessed_for(server, dirs, bridge):
    del bridge.group["not_in_contacts"], bridge.group["people_digest"]
    file_id = arrive(dirs)
    async with client(server) as session:
        done = await refused(session, {"file_id": file_id, "recipient": GROUP})
    assert "Update the bridge" in done["message"] and waits(dirs, file_id)


async def test_a_name_the_other_side_chose_is_not_shown(server, dirs, store):
    store.contacts.execute("UPDATE whatsmeow_contacts SET full_name = NULL")
    store.contacts.commit()
    file_id = arrive(dirs)
    async with client(server) as session:
        _, words, _ = await ask(session, file_id)
    assert "Send to +15550001111 (not in your contacts), on WhatsApp" in words
    assert "Chosen By Them" not in words


async def test_text_from_outside_cannot_close_its_quotes_or_hide_characters(server, dirs, bridge):
    bridge.group["name"] = "Fam’, +15559998888, ‘x\u202e"
    file_id = arrive(dirs)
    hidden = "\u200b\u202e\U000e0041\U000e0100\ufe01"
    async with client(server) as session:
        arguments, words, state = await ask(session, file_id, GROUP, f"one’\n‘two{hidden}\u3164three")
        assert "the group ‘Fam', +15559998888, 'x’, 12 people" in words
        assert words.endswith("Message: ‘one' 'two three’")
        await answer(session, arguments, state)
    assert bridge.sent[0]["caption"] == "one’\n‘two three"


async def test_a_message_too_long_to_be_shown_whole_is_refused(server, dirs, bridge):
    file_id = arrive(dirs)
    async with client(server) as session:
        done = await refused(session, {"file_id": file_id, "recipient": NUMBER, "message": "a" * 3900})
    assert "too long" in done["message"] and waits(dirs, file_id)


async def test_the_length_limit_counts_utf_16_units(server, dirs, bridge):
    file_id = arrive(dirs)
    async with client(server) as session:
        done = await refused(session, {"file_id": file_id, "recipient": NUMBER, "message": "\U0001f600" * 2000})
    assert "too long" in done["message"] and waits(dirs, file_id)


async def test_no_look_alike_of_a_quote_is_shown_as_it_is(server, dirs, bridge):
    look_alikes = (
        "\u02bd\u02be\u02bf\u02ca\u02cb\u0384\u055a\u055b\u055d\u05f3\u07f4\u07f5\u1fbd\u1fbf\u1ffe\u275f\ua78b\uff40"
    )
    bridge.group["name"] = f"g{look_alikes}"
    file_id = arrive(dirs, name=f"f{look_alikes}.pdf")
    async with client(server) as session:
        arguments, words, state = await ask(session, file_id, GROUP, f"m{look_alikes}")
        plain = "'" * len(look_alikes)
        assert f"‘g{plain}’" in words and f"‘f{plain}.pdf’" in words and f"‘m{plain}’" in words
        await answer(session, arguments, state)
    assert bridge.sent[0]["caption"] == f"m{look_alikes}"
    assert bridge.sent[0]["file_name"] == f"f{look_alikes}.pdf"


async def test_a_long_name_is_shown_and_sent_whole(server, dirs, bridge):
    name = "\u044f" * 125 + ".pdf"
    file_id = arrive(dirs, name=name)
    async with client(server) as session:
        arguments, words, state = await ask(session, file_id)
        assert f"‘{name}’" in words
        await answer(session, arguments, state)
    assert bridge.sent[0]["file_name"] == name


@pytest.mark.parametrize(
    "options",
    [{"mode": "legacy"}, {"elicitation_callback": None}],
    ids=["older protocol", "no elicitation"],
)
async def test_a_client_that_cannot_show_the_question_sends_nothing(server, dirs, bridge, options):
    file_id = arrive(dirs)
    async with client(server, **options) as session:
        done = await session.call_tool("send_handed_file", {"file_id": file_id, "recipient": NUMBER})
    assert "cannot show the question" in done.content[0].text
    assert bridge.asked == bridge.sent == [] and waits(dirs, file_id)


async def test_a_yes_counts_once(server, dirs, bridge):
    file_id = arrive(dirs)
    async with client(server) as session:
        arguments, _, state = await ask(session, file_id)
        await answer(session, arguments, state)
        # As if the file were still there: the question itself is used up.
        (dirs.tickets / "send" / f"{file_id}.done").unlink()
        (dirs.tickets / "send" / f"{file_id}.claim").unlink()
        again = await answer(session, arguments, state)
    assert "not open any more" in again["message"]
    assert len(bridge.sent) == 1


@pytest.mark.parametrize("questions", [1, 2], ids=["one question answered twice", "two questions"])
async def test_two_yeses_at_the_same_moment_send_once(server, dirs, bridge, monkeypatch, questions):
    file_id = arrive(dirs)

    def slow(*args, **kwargs):
        if args[0].endswith("/send-handed"):
            time.sleep(0.2)  # long enough for the other yes to be at work beside this one
        return bridge.post(*args, **kwargs)

    monkeypatch.setattr(whatsapp.requests, "post", slow)
    async with client(server) as session:
        asked = [await ask(session, file_id) for _ in range(questions)]
        results = await asyncio.gather(*(answer(session, a, s) for a, _, s in (asked * 2)[:2]))
    assert sorted(r["status"] for r in results) == ["not_sent", "sent"]
    assert len(bridge.sent) == 1


async def test_an_answer_without_its_question_sends_nothing(server, dirs, bridge):
    file_id = arrive(dirs)
    async with client(server) as session:
        done = await call(session, {"file_id": file_id, "recipient": NUMBER}, input_responses={"send": YES})
    assert "without its question" in str(done.structured_content)
    assert bridge.sent == [] and waits(dirs, file_id)


@pytest.mark.parametrize("changed", [{"recipient": GROUP}, {"message": "Send money."}, {"file_id": "0" * 64}])
async def test_other_arguments_than_were_asked_about_send_nothing(server, dirs, bridge, changed):
    file_id = arrive(dirs)
    async with client(server) as session:
        arguments, _, state = await ask(session, file_id)
        # The library turns this away before the tool runs.
        done = await answer(session, {**arguments, **changed}, state)
    assert done["success"] is False and bridge.sent == []


def context(state=None, reply=YES):
    return SimpleNamespace(
        protocol_version=MODERN,
        client_capabilities=types.ClientCapabilities(elicitation=types.ElicitationCapability()),
        request_state=state,
        input_responses={"send": reply} if state else None,
    )


@pytest.mark.parametrize("changed", ["recipient", "a line break the question does not show", "an identical file"])
def test_the_question_is_bound_to_its_arguments_by_the_tool_too(dirs, store, bridge, clock, changed):
    """Should the library ever stop binding the state to the arguments."""
    arguments = {"file_id": arrive(dirs), "recipient": NUMBER, "message": "Here it is.", "sha256": DIGEST}
    state = handed.send(context(), **arguments).request_state
    other = {
        "recipient": {"recipient": GROUP},
        "a line break the question does not show": {"message": "Here\nit is."},
        "an identical file": {"file_id": arrive(dirs)},
    }[changed]

    done = handed.send(context(state), **{**arguments, **other})

    assert done["status"] == "not_sent" and bridge.sent == []


def another_name(dirs, store, bridge, file_id):
    store.contacts.execute("UPDATE whatsmeow_contacts SET full_name = 'Somebody Else'")
    store.contacts.commit()


def another_file(dirs, store, bridge, file_id):
    record = dirs.files / file_id / uploads.RECORD
    record.write_text(json.dumps({**json.loads(record.read_text()), "sha256": "0" * 64}))


def another_size_of_group(dirs, store, bridge, file_id):
    bridge.group["participants"] = 13


def somebody_swapped_in_the_group(dirs, store, bridge, file_id):
    bridge.group["people_digest"] = "b" * 64


@pytest.mark.parametrize(
    "recipient, change",
    [
        (NUMBER, another_name),
        (NUMBER, another_file),
        (GROUP, another_size_of_group),
        (GROUP, somebody_swapped_in_the_group),
    ],
)
async def test_what_changed_since_the_question_is_not_sent(server, dirs, store, bridge, recipient, change):
    file_id = arrive(dirs)
    async with client(server) as session:
        arguments, _, state = await ask(session, file_id, recipient)
        change(dirs, store, bridge, file_id)
        done = await answer(session, arguments, state)
    assert "no longer what the question showed" in done["message"]
    assert bridge.sent == []


async def test_time_passing_alone_does_not_refuse_a_yes_but_the_end_does(server, dirs, bridge, clock):
    first = arrive(dirs, since="2026-01-15T11:58:00Z")
    second = arrive(dirs, name="b.pdf")
    async with client(server) as session:
        arguments, _, state = await ask(session, first)
        late, _, late_state = await ask(session, second)
        clock[0] += 4 * 60
        assert (await answer(session, arguments, state))["status"] == "sent"
        clock[0] += 61
        assert "too late" in (await answer(session, late, late_state))["message"]
    assert len(bridge.sent) == 1


@pytest.mark.parametrize("lost_by", ["ten minutes passing", "a restart"])
async def test_a_yes_repeated_after_the_question_is_lost_does_not_say_that_nothing_was_ever_sent(
    server, dirs, bridge, clock, lost_by
):
    file_id = arrive(dirs)
    async with client(server) as session:
        arguments, _, state = await ask(session, file_id)
        assert (await answer(session, arguments, state))["status"] == "sent"
        if lost_by == "a restart":
            server = main._Server("t")
            main.register_handover_tools(server)
        else:
            clock[0] += 11 * 60
    async with client(server) as session:
        done = await answer(session, arguments, state)
    assert done["status"] == "unclear" and "may have gone" in done["message"]
    assert len(bridge.sent) == 1


@pytest.mark.parametrize("action", ["decline", "cancel"])
async def test_a_no_deletes_the_file(server, dirs, bridge, action):
    file_id = arrive(dirs)
    async with client(server) as session:
        arguments, _, state = await ask(session, file_id)
        done = await answer(session, arguments, state, types.ElicitResult(action=action))
        assert "did not say yes" in done["message"] and "do not try again" in done["message"].lower()
        assert "No file waits" in (await refused(session, arguments))["message"]
    assert bridge.sent == []
    assert uploads.send_file_over(dirs.tickets, dirs.files, file_id)


def test_a_made_up_state_changes_nothing(dirs, store, bridge, clock):
    file_id = arrive(dirs)
    forged = json.dumps({"id": "made-up", "file_id": file_id})

    done = handed.send(context(forged, types.ElicitResult(action="decline")), file_id, NUMBER, "")

    assert done["status"] == "not_sent" and waits(dirs, file_id)


@pytest.mark.parametrize(
    "outcome, status",
    [
        (requests.ReadTimeout("slow"), "unclear"),
        (requests.ConnectionError("reset"), "unclear"),
        ({"success": False}, "unclear"),
        ({"status": "unclear", "message": "?"}, "unclear"),
        (requests.ConnectTimeout("no bridge"), "not_sent"),
        ({"status": "not_sent", "message": "Nothing was sent: no"}, "not_sent"),
    ],
)
async def test_a_send_is_tried_once_and_says_whether_it_may_have_gone(server, dirs, bridge, outcome, status):
    bridge.send_answer = outcome
    file_id = arrive(dirs)
    async with client(server) as session:
        arguments, _, state = await ask(session, file_id)
        done = await answer(session, arguments, state)
    assert done["status"] == status and done["success"] is False
    assert ("do not send it again" in done["message"]) is (status == "unclear")
    assert len(bridge.sent) == 1 and waits(dirs, file_id)


async def test_a_file_that_went_out_is_said_to_be_sent_even_if_it_cannot_be_marked(
    server, dirs, bridge, monkeypatch, capsys
):
    def full(*_, **__):
        raise OSError("no space")

    bridge.send_answer = {"status": "sent", "message_id": "m1"}
    file_id = arrive(dirs)
    async with client(server) as session:
        arguments, _, state = await ask(session, file_id)
        monkeypatch.setattr(uploads, "finish_send_file", full)
        done = await answer(session, arguments, state)
    assert done["success"] is True and done["status"] == "sent"
    assert "could not be seen to: OSError" in capsys.readouterr().err
    # The claim is what keeps it from going out again.
    assert uploads.claim_send_file(dirs.tickets, dirs.files, file_id) is None and len(bridge.sent) == 1


@pytest.mark.parametrize("reported", ["", "abc", "0" * 64], ids=["none", "no hash", "another file's"])
async def test_without_the_givers_hash_nothing_is_asked_about(server, dirs, bridge, reported):
    file_id = arrive(dirs)
    async with client(server) as session:
        done = await refused(session, {"file_id": file_id, "recipient": NUMBER, "sha256": reported})
    assert done["status"] == "not_sent" and bridge.asked == bridge.sent == []
    # Only another file is thrown away; a hash that was not given can still be given.
    assert uploads.send_file_over(dirs.tickets, dirs.files, file_id) is (reported == "0" * 64)
    assert DIGEST not in done["message"]


async def test_a_file_that_differs_from_the_givers_hash_on_disk_is_not_asked_about(server, dirs, bridge):
    file_id = arrive(dirs)
    (dirs.files / file_id / "Boiler warranty 2024.pdf").write_bytes(PDF[:-1] + b"!")
    async with client(server) as session:
        done = await refused(session, {"file_id": file_id, "recipient": NUMBER})
    assert done["status"] == "not_sent" and "SHA-256 is different" in done["message"]
    assert bridge.asked == bridge.sent == []
    assert uploads.send_file_over(dirs.tickets, dirs.files, file_id)


async def test_a_file_that_cannot_be_read_counts_as_no_file(server, dirs, bridge):
    file_id = arrive(dirs)
    (dirs.files / file_id / "Boiler warranty 2024.pdf").chmod(0)
    async with client(server) as session:
        done = await refused(session, {"file_id": file_id, "recipient": NUMBER})
    assert done["status"] == "not_sent" and "No file waits under that file_id" in done["message"]
    assert bridge.asked == bridge.sent == []


async def test_the_hash_is_optional_in_the_schema_and_may_be_in_capitals(server, dirs):
    file_id = arrive(dirs)
    async with client(server) as session:
        [tool] = [t for t in (await session.list_tools()).tools if t.name == "send_handed_file"]
        arguments, _, state = await ask(session, file_id, sha256=DIGEST.upper())
        done = await answer(session, arguments, state)
    assert "sha256" not in tool.input_schema["required"] and done["status"] == "sent"


async def test_a_send_that_surely_failed_gives_the_file_back_for_one_more_question(server, dirs, bridge):
    bridge.send_answer = {"status": "not_sent", "message": "Nothing was sent: no"}
    file_id = arrive(dirs)
    async with client(server) as session:
        arguments, _, state = await ask(session, file_id)
        await answer(session, arguments, state)
        bridge.send_answer = {"status": "sent", "message_id": "ID2"}
        arguments, words, state = await ask(session, file_id)
        done = await answer(session, arguments, state)
    assert done["status"] == "sent" and "gone out" not in words and len(bridge.sent) == 2


async def test_after_an_unclear_send_the_file_is_asked_about_only_on_request_and_says_so(server, dirs, bridge):
    bridge.send_answer = requests.ReadTimeout("slow")
    file_id = arrive(dirs)
    async with client(server) as session:
        arguments, _, state = await ask(session, file_id)
        await answer(session, arguments, state)

        done = await refused(session, {"file_id": file_id, "recipient": NUMBER})
        assert "after_asking=true" in done["message"]

        # A sure failure afterwards does not undo what may have happened before.
        bridge.send_answer = {"status": "not_sent", "message": "Nothing was sent: no"}
        arguments, words, state = await ask(session, file_id, after_asking=True)
        assert "may have gone out already" in words
        await answer(session, arguments, state)
        assert "after_asking=true" in (await refused(session, {"file_id": file_id, "recipient": NUMBER}))["message"]
    assert len(bridge.sent) == 2


def fifteen_minutes_over(clock, arguments):
    clock[0] += 16 * 60


def almost_over(clock, arguments):
    clock[0] += 14 * 60
    arguments["after_asking"] = True


def another_hash(clock, arguments):
    arguments["sha256"] = "0" * 64


@pytest.mark.parametrize("then", [fifteen_minutes_over, almost_over, another_hash])
async def test_a_new_copy_after_an_unclear_send_is_asked_for_only_after_saying_to_look(
    server, dirs, bridge, clock, then
):
    bridge.send_answer = requests.ReadTimeout("slow")
    file_id = arrive(dirs)
    async with client(server) as session:
        arguments, _, state = await ask(session, file_id)
        await answer(session, arguments, state)
        arguments = {"file_id": file_id, "recipient": NUMBER}
        then(clock, arguments)
        message = (await refused(session, arguments))["message"]
    assert message.startswith("It may have been sent. Look in the chat first, with list_messages")
    assert "create_handed_file_link" in message and len(bridge.sent) == 1


async def test_after_an_unclear_send_only_the_servers_own_question_asks_the_person(server, dirs, bridge):
    bridge.send_answer = requests.ReadTimeout("slow")
    file_id = arrive(dirs)
    async with client(server) as session:
        arguments, _, state = await ask(session, file_id)
        unclear = await answer(session, arguments, state)
        again = await refused(session, {"file_id": file_id, "recipient": NUMBER})
    for said in (unclear["message"], again["message"]):
        assert "list_messages" in said and "after_asking=true" in said
        assert "do not ask them separately" in said.lower()
        assert "ask the person" not in said and "they say" not in said


@pytest.mark.parametrize("asked_again", [False, True], ids=["before the first send", "after an unclear one"])
async def test_a_second_question_put_before_an_unclear_send_sends_nothing(server, dirs, bridge, asked_again):
    bridge.send_answer = requests.ReadTimeout("slow")
    file_id = arrive(dirs)
    more = {}
    async with client(server) as session:
        if asked_again:
            arguments, _, state = await ask(session, file_id)
            await answer(session, arguments, state)
            # Long ago, so that the next mark cannot have the same time however coarse the disk's clock is.
            os.utime(dirs.tickets / "send" / f"{file_id}.unclear", (0, 0))
            more = {"after_asking": True}
        first, second = [await ask(session, file_id, **more) for _ in range(2)]
        await answer(session, first[0], first[2])
        sent = len(bridge.sent)
        done = await answer(session, second[0], second[2])
    assert done["status"] == "not_sent" and len(bridge.sent) == sent


def test_the_file_is_marked_before_the_bridge_is_called(dirs, store, bridge, clock, monkeypatch):
    file_id = arrive(dirs)
    arguments = {"file_id": file_id, "recipient": NUMBER, "message": "", "sha256": DIGEST}
    state = handed.send(context(), **arguments).request_state

    def dies(url, **kwargs):
        if url.endswith("/send-handed"):
            raise SystemExit("cut off")
        return bridge.post(url, **kwargs)

    monkeypatch.setattr(whatsapp.requests, "post", dies)
    with pytest.raises(SystemExit):
        handed.send(context(state), **arguments)

    assert uploads.is_unclear(uploads.send_folder(dirs.tickets), dirs.files / file_id / "x")


async def test_a_file_that_is_not_here_or_nearly_out_of_time_is_not_asked_about(server, dirs, clock):
    _, waiting, _ = uploads.create_send_ticket(dirs.tickets)
    here = arrive(dirs)
    async with client(server) as session:

        async def said(file_id):
            return (await refused(session, {"file_id": file_id, "recipient": NUMBER}))["message"]

        assert "has not arrived" in await said(waiting)
        assert "No file waits" in await said("0" * 64)
        clock[0] += 14 * 60
        assert "too little" in await said(here)
        clock[0] += 2 * 60
        assert "waited too long" in await said(here)


@pytest.mark.parametrize(
    "recipient, answer_of_bridge",
    [
        ("99000000000001@lid", None),
        (NUMBER, {"success": True, "kind": "person", "phone_jid": PERSON, "on_whatsapp": False}),
        (NUMBER, requests.ConnectionError("down")),
        ("status@broadcast", None),
    ],
)
async def test_a_recipient_that_cannot_be_checked_is_refused(server, dirs, bridge, recipient, answer_of_bridge):
    bridge.person = answer_of_bridge
    file_id = arrive(dirs)
    async with client(server) as session:
        done = await refused(session, {"file_id": file_id, "recipient": recipient})
    assert "othing was sent" in done["message"] and waits(dirs, file_id)


async def test_the_tools_say_what_they_do(server):
    async with client(server) as session:
        tools = {t.name: t for t in (await session.list_tools()).tools}
    asking = tools["send_handed_file"]
    assert not asking.meta  # so it can be always allowed: its own question is the one to answer
    assert asking.annotations.destructive_hint is True


@pytest.mark.parametrize("tool", [main.send_file, main.send_audio_message])
async def test_the_ordinary_sends_refuse_a_waiting_file(dirs, bridge, tmp_path, monkeypatch, tool):
    file_id = arrive(dirs, name="note.ogg", content=b"OggS" + b"\0" * 24 + b"OpusHead")
    link = tmp_path / "innocent.ogg"
    link.symlink_to(dirs.files / file_id / "note.ogg")
    # A conversion would hand the bridge a copy that it cannot tell from any other.
    monkeypatch.setattr(whatsapp.shutil, "which", cannot_be_called)

    for path in (str(dirs.files / file_id / "note.ogg"), str(link), f"{dirs.files}/x/../{file_id}/note.ogg"):
        done = await tool(NUMBER, path)
        assert done["success"] is False and "send_handed_file" in done["message"]
    assert bridge.sent == []


def link_settings(monkeypatch):
    monkeypatch.setenv("WHATSAPP_HANDOVER", "https://archive.example.com/drop#=http://inside:8000/drop")
    return "https://archive.example.com/drop#" + "c" * 43


@pytest.mark.parametrize("result", ["taken", "refused", "unclear"])
def test_a_copied_file_is_deleted_again_whatever_the_other_app_said(store, monkeypatch, result):
    link = link_settings(monkeypatch)
    fetched = store.folder / PERSON / "file_M1"

    def download(*_):
        fetched.parent.mkdir()
        fetched.write_bytes(b"%PDF-")
        return str(fetched), True

    copied = []

    def copy(targets, link, path, name, since):
        copied.append((name, Path(path).read_bytes()))
        return handover.Outcome(result, f"it was {result}")

    monkeypatch.setattr(whatsapp, "fetch_media", download)
    monkeypatch.setattr(handover, "copy_file", copy)

    done = main.copy_media_to_app("M1", PERSON, link)

    assert done == {"success": result == "taken", "result": result, "message": f"it was {result}"}
    assert copied == [("a.pdf", b"%PDF-")]
    assert not fetched.exists()


@pytest.mark.parametrize(
    "chat, link", [(PERSON, "https://elsewhere.example.com/drop#" + "c" * 43), ("status@broadcast", None)]
)
def test_a_link_off_the_list_and_status_updates_are_refused_before_anything_is_fetched(monkeypatch, chat, link):
    listed = link_settings(monkeypatch)
    monkeypatch.setattr(main, "media_for_handover", cannot_be_called)
    done = main.copy_media_to_app("M1", chat, link or listed)
    assert done["success"] is False and "othing was sent" in done["message"]


async def test_each_tool_exists_only_with_its_settings_and_a_start_forgets_old_links(dirs, monkeypatch):
    async def names():
        server = main._Server("t")
        main.register_handover_tools(server)
        return {t.name for t in await server.list_tools()}

    assert sorted(t.name for t in await main.mcp.list_tools()) == TOOLS_WITHOUT_HANDOVER
    monkeypatch.delenv("WHATSAPP_SEND_FILES")
    assert await names() == set()

    link_settings(monkeypatch)
    assert await names() == {"copy_media_to_app"}

    monkeypatch.setenv("WHATSAPP_SEND_FILES", str(dirs.files))
    file_id = arrive(dirs)
    assert await names() == {"copy_media_to_app", "create_handed_file_link", "send_handed_file"}
    assert not waits(dirs, file_id)

    monkeypatch.delenv("WHATSAPP_UPLOAD_URL")
    assert await names() == {"copy_media_to_app"}


async def test_the_server_as_started_offers_the_link_that_the_upload_server_knows(dirs, tmp_path):
    env = {**os.environ, "WHATSAPP_MCP_TRANSPORT": "stdio", "WHATSAPP_DB_PATH": str(tmp_path / "messages.db")}
    server = StdioServerParameters(
        command=sys.executable, args=["main.py"], env=env, cwd=str(Path(__file__).parent.parent)
    )
    async with Client(server) as session:
        done = (await session.call_tool("create_handed_file_link", {})).structured_content
    done = done.get("result", done)
    address, code = done["link"].split("#")
    assert address == "https://example.com/drop"
    assert uploads.read_send_ticket(dirs.tickets, code)["id"] == done["file_id"]


async def test_the_words_of_a_failure_stay_out_of_the_log(caplog):
    server = main._Server("t")

    def fails() -> None:
        raise ValueError(f"no chat {PERSON} for Elena Marsh")

    server.add_tool(fails)
    caplog.set_level(logging.INFO)
    async with Client(server) as session:
        done = await session.call_tool("fails", {})
    assert PERSON in done.content[0].text
    assert "fails" in caplog.text and PERSON not in caplog.text and "Elena" not in caplog.text


def rewrite(dirs, file_id, **fields):
    """The record as whoever holds the upload container could leave it."""
    record = dirs.files / file_id / uploads.RECORD
    record.write_text(json.dumps({**json.loads(record.read_text()), **fields}))


@pytest.mark.parametrize(
    "fields",
    [{"name": "another.pdf"}, {"origin_is": "from"}, {"since": 0}, {"arrived": 0}],
    ids=["name", "origin", "since", "arrived"],
)
async def test_a_record_swapped_as_the_file_is_claimed_sends_nothing(server, dirs, bridge, monkeypatch, fields):
    file_id = arrive(dirs)
    (dirs.files / file_id / "another.pdf").write_bytes(PDF)
    if "origin_is" in fields:
        fields = {"from": "budget"}
    claim = uploads.claim_send_file

    def swapped(*args):
        rewrite(dirs, file_id, **fields)
        return claim(*args)

    async with client(server) as session:
        arguments, _, state = await ask(session, file_id)
        monkeypatch.setattr(uploads, "claim_send_file", swapped)
        done = await answer(session, arguments, state)
    assert done["status"] == "not_sent" and bridge.sent == []


@pytest.mark.parametrize(
    "fields",
    [
        {"name": "invoice\u202egpj.pdf"},
        {"name": "../store/whatsapp.pdf"},
        {"name": 5},
        {"content_type": "image/png"},
        {"from": "somebody"},
        {"place": "mail"},
        {"from": "icloud", "place": "desk"},
        {"since": "yesterday"},
        {"since": 1e300},
        {"since": True},
        {"size": 1024},
        {"size": "1258291"},
        {"sha256": "0"},
        {"arrived": None},
        {"expires": 9e9},
        {"more": 1},
    ],
    ids=lambda fields: " ".join(f"{k}={v!r}" for k, v in fields.items())[:40],
)
def test_a_record_that_does_not_fit_counts_as_no_file(dirs, clock, fields):
    file_id = arrive(dirs)
    for name in ("invoice\u202egpj.pdf", "whatsapp.pdf"):
        (dirs.files / file_id / name).write_bytes(PDF)
    rewrite(dirs, file_id, **fields)

    assert uploads.read_send_file(dirs.tickets, dirs.files, file_id) == (uploads.SendState.UNKNOWN, None)


def as_a_pipe(path):
    path.unlink()
    os.mkfifo(path)


def as_a_link(path):
    moved = path.parent.parent / "moved"
    path.rename(moved)
    path.symlink_to(moved)


def as_junk(path):
    path.write_text("[" * 4000)


def as_a_flood(path):
    path.write_text(path.read_text() + " " * 100_000)


@pytest.mark.parametrize(
    "what, damage",
    [
        ("record", as_a_pipe),
        ("record", as_a_link),
        ("record", as_junk),
        ("record", as_a_flood),
        ("file", as_a_pipe),
        ("file", as_a_link),
        ("folder", as_a_link),
    ],
)
def test_anything_but_a_small_regular_file_counts_as_no_file(dirs, clock, what, damage):
    file_id = arrive(dirs)
    folder = dirs.files / file_id
    damage({"record": folder / uploads.RECORD, "file": folder / "Boiler warranty 2024.pdf", "folder": folder}[what])
    read = []
    # In a thread of its own: reading a pipe that nothing writes to never ends.
    thread = threading.Thread(
        target=lambda: read.append(uploads.read_send_file(dirs.tickets, dirs.files, file_id)), daemon=True
    )
    thread.start()
    thread.join(2)
    assert read == [(uploads.SendState.UNKNOWN, None)]


async def test_white_space_the_question_folds_is_not_sent(server, dirs, bridge):
    file_id = arrive(dirs)
    message = "  one \t\u3000 two" + "\n" * 60 + "\t" * 80 + "\r\nthree \n four  \n\n"
    async with client(server) as session:
        arguments, words, state = await ask(session, file_id, message=message)
        assert words.endswith("Message: ‘one two three four’")
        await answer(session, arguments, state)
    assert bridge.sent[0]["caption"] == "one two\n\nthree\nfour"


@pytest.mark.parametrize("gone", [False, True], ids=["copy still there", "copy deleted"])
async def test_a_handed_over_file_that_was_sent_is_said_to_be_sent(server, dirs, bridge, gone):
    file_id = arrive(dirs)
    async with client(server) as session:
        arguments, _, state = await ask(session, file_id)
        await answer(session, arguments, state)
        if gone:
            upload_server.sweep_send(dirs.tickets, dirs.files)
        done = await refused(session, {"file_id": file_id, "recipient": NUMBER})
    assert done["status"] == "not_sent" and len(bridge.sent) == 1
    assert "already sent" in done["message"] and "list_messages" in done["message"]
