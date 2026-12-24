import sqlite3
from pathlib import Path

import pytest

import whatsapp

PHONE = "15550001111"
LID = "99000000000001"
GROUP = "120000000000000001@g.us"
CHAT = f"{PHONE}@s.whatsapp.net"
PDF = b"%PDF-1.7 made up"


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
    messages.execute("INSERT INTO chats VALUES ('120000000000000002@g.us', 'Group 120000000000000002')")
    messages.commit()
    contacts = sqlite3.connect(folder / "whatsapp.db")
    contacts.executescript(
        """
        CREATE TABLE whatsmeow_contacts (our_jid TEXT, their_jid TEXT, first_name TEXT, full_name TEXT,
                                         push_name TEXT, business_name TEXT);
        CREATE TABLE whatsmeow_lid_map (lid TEXT PRIMARY KEY, pn TEXT UNIQUE);
        """
    )
    contacts.execute("INSERT INTO whatsmeow_lid_map VALUES (?, ?)", (LID, PHONE))
    contacts.commit()
    monkeypatch.setattr(whatsapp, "MESSAGES_DB_PATH", str(folder / "messages.db"))
    monkeypatch.setattr(whatsapp, "WHATSMEOW_DB_PATH", str(folder / "whatsapp.db"))
    yield folder, messages, contacts
    messages.close()
    contacts.close()


def add_contact(contacts, jid, full_name=None, push_name=None):
    contacts.execute(
        "INSERT INTO whatsmeow_contacts VALUES ('me', ?, 'First', ?, ?, 'Business')", (jid, full_name, push_name)
    )
    contacts.commit()


def add_message(messages, kind, filename=None):
    messages.execute("INSERT INTO messages VALUES ('M1', ?, ?, ?, '2025-03-03 10:00:00+01:00')", (CHAT, kind, filename))
    messages.commit()


def fake_download(monkeypatch, store_folder, content=PDF, name="file_M1"):
    """Stands in for the bridge: writes the file into the chat's folder when it is not there."""
    path = store_folder / CHAT / name

    def download(message_id, chat_jid):
        path.parent.mkdir(exist_ok=True)
        written = not path.exists()
        if written:
            path.write_bytes(content)
        return str(path), written

    monkeypatch.setattr(whatsapp, "fetch_media", download)
    return path


def test_only_the_name_from_the_users_own_contacts_is_used(store):
    _, _, contacts = store
    add_contact(contacts, CHAT, push_name="Name They Chose")

    recipient = whatsapp.resolve_recipient("+1 (555) 000-1111")

    assert recipient == whatsapp.Recipient(CHAT, f"+{PHONE}", None)


def test_a_contact_saved_under_the_lid_is_named(store):
    _, _, contacts = store
    add_contact(contacts, f"{LID}@lid", full_name="Saved\u202e  Name")

    for given in (f"{LID}@lid", LID, CHAT, PHONE):
        assert whatsapp.resolve_recipient(given) == whatsapp.Recipient(CHAT, f"+{PHONE}", "Saved Name")


def test_a_group_is_resolved_by_its_jid(store):
    assert whatsapp.resolve_recipient(GROUP) == whatsapp.Recipient(GROUP, None, "Made-up Group", is_group=True)


@pytest.mark.parametrize(
    "given",
    [
        "status@broadcast",
        "123@newsletter",
        "99000000000009@lid",
        "120000000000000009@g.us",
        "120000000000000002@g.us",
        "Ann",
        "0871234567",
        f"{PHONE}:3@s.whatsapp.net",
        "",
    ],
)
def test_a_recipient_that_is_not_one_exact_person_or_group_is_refused(store, given):
    with pytest.raises(whatsapp.HandoverError, match="Nothing was sent"):
        whatsapp.resolve_recipient(given)


def test_digits_that_are_one_persons_number_and_anothers_lid_are_refused(store):
    _, _, contacts = store
    add_contact(contacts, f"{LID}@s.whatsapp.net", full_name="Someone Else")

    with pytest.raises(whatsapp.HandoverError, match="more than one"):
        whatsapp.resolve_recipient(LID)
    assert whatsapp.resolve_recipient(f"+{LID}").jid == f"{LID}@s.whatsapp.net"


def test_a_file_fetched_for_the_copy_is_deleted_again(store, monkeypatch):
    folder, messages, _ = store
    add_message(messages, "document", "Warranty 2024.pdf")
    path = fake_download(monkeypatch, folder)

    media = whatsapp.media_for_handover("M1", CHAT)
    whatsapp.delete_fetched_media(media)

    assert (media.name, media.kind, media.fetched) == ("Warranty 2024.pdf", "document", True)
    assert media.received.isoformat() == "2025-03-03T10:00:00+01:00"
    assert not path.exists()


def test_a_file_that_something_else_saved_meanwhile_is_not_deleted(store, monkeypatch):
    folder, messages, _ = store
    add_message(messages, "audio")
    path = folder / CHAT / "file_M1"

    def download(*_):  # it appears while the bridge is asked, and the bridge says that it did not write it
        path.parent.mkdir()
        path.write_bytes(b"OggS")
        return str(path), False

    monkeypatch.setattr(whatsapp, "fetch_media", download)

    whatsapp.delete_fetched_media(whatsapp.media_for_handover("M1", CHAT))

    assert path.exists()


def test_a_file_that_was_there_before_is_never_deleted(store, monkeypatch):
    folder, messages, _ = store
    add_message(messages, "image", "image_20250303_100000_M1.jpg")
    path = fake_download(monkeypatch, folder, content=b"\x89PNG\r\n\x1a\n made up")
    path.parent.mkdir()
    path.write_bytes(b"\x89PNG\r\n\x1a\n made up")

    media = whatsapp.media_for_handover("M1", CHAT)
    whatsapp.delete_fetched_media(media)

    assert (media.name, media.fetched) == ("WhatsApp image 2025-03-03.png", False)
    assert path.exists()


@pytest.mark.parametrize("target", ["store/messages.db", "outside.pdf", "store/x@y/../../outside.pdf"])
def test_nothing_outside_the_chat_folders_is_deleted(store, tmp_path, target):
    path = tmp_path / target
    (tmp_path / "outside.pdf").write_bytes(PDF)
    (tmp_path / "store" / "x@y").mkdir()

    with pytest.raises(ValueError):
        whatsapp.delete_fetched_media(whatsapp.Media(str(path), "a", "document", True, None))

    assert Path(path).exists()


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("document_20250303_100000_M1", "WhatsApp document 2025-03-03.pdf"),
        ("../..\\evil\u202egpj.pdf", "evilgpj.pdf"),
        ("scan", "scan.pdf"),
    ],
)
def test_a_document_is_named_by_its_own_name_or_by_kind_and_date(store, monkeypatch, filename, expected):
    folder, messages, _ = store
    add_message(messages, "document", filename)
    fake_download(monkeypatch, folder)

    assert whatsapp.media_for_handover("M1", CHAT).name == expected


@pytest.mark.parametrize("kind", [None, "reaction"])
def test_a_message_without_a_file_is_refused_without_fetching(store, monkeypatch, kind):
    _, messages, _ = store
    add_message(messages, kind)
    monkeypatch.setattr(whatsapp, "fetch_media", lambda *a: pytest.fail("fetched"))

    with pytest.raises(whatsapp.HandoverError, match="no file"):
        whatsapp.media_for_handover("M1", CHAT)


def test_a_file_that_cannot_be_fetched_is_refused(store, monkeypatch):
    _, messages, _ = store
    add_message(messages, "video")
    monkeypatch.setattr(whatsapp, "fetch_media", lambda *a: (None, False))

    with pytest.raises(whatsapp.HandoverError, match="no longer keep"):
        whatsapp.media_for_handover("M1", CHAT)
    with pytest.raises(whatsapp.HandoverError, match="no such message"):
        whatsapp.media_for_handover("M2", CHAT)


def test_a_name_holds_nothing_that_cannot_be_seen(store):
    _, _, contacts = store
    add_contact(contacts, CHAT, full_name="Made\u3164Up\U000e0100\u200b Person")

    assert whatsapp.contact_full_name(PHONE) == "Made Up Person"
