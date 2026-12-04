"""Folder picker (app/folder_picker.py) and its endpoints.

The portal half runs against a stand-in bus that answers the way
xdg-desktop-portal does: AddMatch, then OpenFile, then a Response
signal on the request object. There is no portal on CI or Windows, so
what this pins is our side of the exchange (the request path we listen
on, the options we send, how the answer is read), not the portal.
"""
from __future__ import annotations

import asyncio
import copy
import importlib.util

import pytest

from app import folder_picker as fp

# dbus-next is a Linux-only requirement; the portal tests need its
# Message and Variant types. The endpoint tests below don't.
needs_dbus = pytest.mark.skipif(
    importlib.util.find_spec("dbus_next") is None,
    reason="dbus-next is only installed on Linux",
)


class _Reply:
    def __init__(self, message_type=None, error_name=None, body=None):
        from dbus_next import MessageType

        self.message_type = message_type or MessageType.METHOD_RETURN
        self.error_name = error_name
        self.body = body or []


class _FakeBus:
    unique_name = ":1.42"

    def __init__(self, response=0, results=None, open_error=None):
        self.response = response
        # A list of URIs, wrapped in a Variant when the signal is built.
        self.uris = results
        self.open_error = open_error
        self.handlers: list = []
        self.calls: list = []

    def add_message_handler(self, fn):
        self.handlers.append(fn)

    def remove_message_handler(self, fn):
        self.handlers.remove(fn)

    async def call(self, msg):
        from dbus_next import Message, MessageType, Variant

        self.calls.append(msg)
        if msg.member == "OpenFile":
            if self.open_error:
                return _Reply(MessageType.ERROR, self.open_error, ["no portal"])
            token = msg.body[2]["handle_token"].value
            handle = fp.request_path(self.unique_name, token)
            # An unrelated signal first: must be ignored.
            other = Message.new_signal(
                handle + "x", fp.REQUEST_INTERFACE, "Response", "ua{sv}", [0, {}]
            )
            answer = Message.new_signal(
                handle, fp.REQUEST_INTERFACE, "Response", "ua{sv}",
                [self.response, {} if self.uris is None else {"uris": Variant("as", self.uris)}],
            )
            loop = asyncio.get_running_loop()
            for signal in (other, answer):
                for h in list(self.handlers):
                    loop.call_soon(h, signal)
        return _Reply()


def _run(coro):
    return asyncio.run(coro)


def test_request_path_follows_the_portal_convention():
    assert (
        fp.request_path(":1.42", "tok")
        == "/org/freedesktop/portal/desktop/request/1_42/tok"
    )


def test_path_from_uri_decodes_and_rejects_non_file():
    assert fp.path_from_uri("file:///run/user/1000/doc/ab12/My%20Music") == (
        "/run/user/1000/doc/ab12/My Music"
    )
    with pytest.raises(fp.FolderPickerError):
        fp.path_from_uri("https://example.test/x")


@needs_dbus
def test_chosen_folder_is_returned_and_the_request_is_well_formed():
    bus = _FakeBus(results=["file:///run/user/1000/doc/ab12/NAS%20Music"])
    path = _run(fp.pick_folder_via_portal("Choose", bus=bus))
    assert path == "/run/user/1000/doc/ab12/NAS Music"

    add_match, open_file = bus.calls
    # Subscribed to our own request object before asking.
    assert add_match.member == "AddMatch"
    token = open_file.body[2]["handle_token"].value
    assert f"path='{fp.request_path(':1.42', token)}'" in add_match.body[0]
    assert open_file.destination == fp.PORTAL_BUS_NAME
    assert open_file.interface == fp.FILE_CHOOSER_INTERFACE
    assert open_file.signature == "ssa{sv}"
    assert open_file.body[1] == "Choose"
    assert open_file.body[2]["directory"].value is True
    assert bus.handlers == []


@needs_dbus
def test_cancel_returns_none():
    assert _run(fp.pick_folder_via_portal("Choose", bus=_FakeBus(response=1))) is None


@pytest.mark.parametrize(
    "bus",
    [
        _FakeBus(response=2),
        _FakeBus(response=0, results=[]),
        _FakeBus(open_error="org.freedesktop.DBus.Error.ServiceUnknown"),
    ],
    ids=["portal-error", "no-uris", "no-portal"],
)
@needs_dbus
def test_portal_failures_raise(bus):
    with pytest.raises(fp.FolderPickerError):
        _run(fp.pick_folder_via_portal("Choose", bus=bus))
    assert bus.handlers == []


# --- endpoints --------------------------------------------------------


@pytest.fixture
def client(tmp_path, monkeypatch):
    import app.settings as _settings_mod
    import server
    from fastapi.testclient import TestClient

    monkeypatch.setattr(_settings_mod, "SETTINGS_FILE", tmp_path / "settings.json")
    original = copy.deepcopy(server.settings)
    server.settings.offline_mode = True
    monkeypatch.setattr(server, "_folder_dialog_callback", None)
    with TestClient(server.app, client=("127.0.0.1", 5000)) as c:
        yield c
    server.settings = original
    server.downloader.settings = original


def test_no_dialog_in_a_browser_run(client, monkeypatch):
    import server

    monkeypatch.setattr(server, "_running_in_flatpak", lambda: False)
    assert client.get("/api/library/folder-picker").json() == {
        "available": False, "sandboxed": False,
    }
    assert client.post("/api/library/folder-picker").status_code == 501


def test_desktop_dialog_is_used_outside_the_flatpak(client, monkeypatch):
    import server

    monkeypatch.setattr(server, "_running_in_flatpak", lambda: False)
    server.register_folder_dialog_callback(lambda title: "C:/Music")
    assert client.get("/api/library/folder-picker").json()["available"] is True
    assert client.post("/api/library/folder-picker").json() == {"path": "C:/Music"}


def test_flatpak_goes_to_the_portal(client, monkeypatch):
    import server

    async def fake_portal(title):
        return "/run/user/1000/doc/ab12/Music"

    monkeypatch.setattr(server, "_running_in_flatpak", lambda: True)
    monkeypatch.setattr(fp, "pick_folder_via_portal", fake_portal)
    # Even with a desktop dialog registered: GTK's dialog can't grant
    # the sandbox anything.
    server.register_folder_dialog_callback(lambda title: "/wrong")
    assert client.get("/api/library/folder-picker").json() == {
        "available": True, "sandboxed": True,
    }
    assert client.post("/api/library/folder-picker").json() == {
        "path": "/run/user/1000/doc/ab12/Music"
    }
    assert client.get("/api/library/local").json()["scan"]["sandboxed"] is True


def test_portal_failure_is_a_502(client, monkeypatch):
    import server

    async def failing(title):
        raise fp.FolderPickerError("file chooser portal answered 2")

    monkeypatch.setattr(server, "_running_in_flatpak", lambda: True)
    monkeypatch.setattr(fp, "pick_folder_via_portal", failing)
    r = client.post("/api/library/folder-picker")
    assert r.status_code == 502
    assert "answered 2" in r.json()["detail"]


def test_picker_is_loopback_only(tmp_path, monkeypatch):
    import app.settings as _settings_mod
    import server
    from fastapi.testclient import TestClient

    monkeypatch.setattr(_settings_mod, "SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(server.settings, "offline_mode", True)
    with TestClient(server.app, client=("192.168.1.20", 5000)) as c:
        assert c.post("/api/library/folder-picker").status_code == 403
