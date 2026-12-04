"""Folder picker for the Music folders setting (#485).

Inside the Flatpak the app can only read the folders its manifest
grants (~/Music, ~/Videos, ~/Downloads). A music collection anywhere
else, a NAS under /mnt or /run/media for instance, simply isn't there
for the scanner. The way a sandboxed app gets at a folder the user
chooses is the desktop's file-chooser portal: the user picks the folder
in a dialog that runs outside the sandbox, and the portal exports it
into the sandbox through the document portal. That grant is recorded
in the host's permission store, so the exported path keeps working
across restarts. A folder the sandbox can already see comes back as
its ordinary path.

pywebview's own folder dialog can't do this on Linux: its GTK backend
uses Gtk.FileChooserDialog, which runs inside the sandbox and grants
nothing. So in the Flatpak we talk to the portal over D-Bus directly
(dbus-next, already used for MPRIS); everywhere else the desktop shell
registers pywebview's native dialog, where the app already has the
user's own filesystem access.

Protocol reference: org.freedesktop.portal.FileChooser.OpenFile and
org.freedesktop.portal.Request in the xdg-desktop-portal docs.
"""
from __future__ import annotations

import asyncio
import secrets
from typing import Any, Optional
from urllib.parse import unquote, urlparse

PORTAL_BUS_NAME = "org.freedesktop.portal.Desktop"
PORTAL_OBJECT_PATH = "/org/freedesktop/portal/desktop"
FILE_CHOOSER_INTERFACE = "org.freedesktop.portal.FileChooser"
REQUEST_INTERFACE = "org.freedesktop.portal.Request"

# Request.Response codes.
_RESPONSE_SUCCESS = 0
_RESPONSE_CANCELLED = 1


class FolderPickerError(RuntimeError):
    """The portal failed or answered with something unusable."""


def request_path(unique_name: str, token: str) -> str:
    """The object path the portal will create for our request.

    Known up front (sender name with the leading ':' dropped and dots
    turned into underscores, then our handle_token), which is what lets
    us subscribe to its Response signal before making the call, so a
    fast answer can't arrive before we listen for it.
    """
    sender = unique_name.lstrip(":").replace(".", "_")
    return f"{PORTAL_OBJECT_PATH}/request/{sender}/{token}"


def path_from_uri(uri: str) -> str:
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        raise FolderPickerError(f"portal returned a non-file URI: {uri!r}")
    return unquote(parsed.path)


async def pick_folder_via_portal(title: str, bus: Any = None) -> Optional[str]:
    """Ask the file-chooser portal for a folder. Returns the path the
    sandbox can read it at, or None when the user cancels.

    `bus` is a connected dbus-next MessageBus; tests pass a stand-in.
    """
    from dbus_next import Message, MessageType, Variant

    own_bus = bus is None
    if own_bus:
        from dbus_next.aio import MessageBus
        from dbus_next.constants import BusType

        bus = await MessageBus(bus_type=BusType.SESSION).connect()

    token = "tideway_" + secrets.token_hex(8)
    handle = request_path(bus.unique_name, token)
    loop = asyncio.get_running_loop()
    answer: asyncio.Future = loop.create_future()

    def on_message(msg) -> None:
        if (
            msg.message_type == MessageType.SIGNAL
            and msg.path == handle
            and msg.interface == REQUEST_INTERFACE
            and msg.member == "Response"
            and not answer.done()
        ):
            answer.set_result(msg.body)

    match_rule = (
        f"type='signal',sender='{PORTAL_BUS_NAME}',"
        f"interface='{REQUEST_INTERFACE}',member='Response',path='{handle}'"
    )
    bus.add_message_handler(on_message)
    try:
        await _call(bus, Message(
            destination="org.freedesktop.DBus",
            path="/org/freedesktop/DBus",
            interface="org.freedesktop.DBus",
            member="AddMatch",
            signature="s",
            body=[match_rule],
        ))
        await _call(bus, Message(
            destination=PORTAL_BUS_NAME,
            path=PORTAL_OBJECT_PATH,
            interface=FILE_CHOOSER_INTERFACE,
            member="OpenFile",
            signature="ssa{sv}",
            body=[
                "",  # no parent window handle; the dialog is still modal to the session
                title,
                {
                    "handle_token": Variant("s", token),
                    "directory": Variant("b", True),
                    "modal": Variant("b", True),
                },
            ],
        ))
        # No timeout: the dialog stays open for as long as the user
        # takes to choose.
        response, results = await answer
    finally:
        bus.remove_message_handler(on_message)
        if own_bus:
            bus.disconnect()

    if response == _RESPONSE_CANCELLED:
        return None
    if response != _RESPONSE_SUCCESS:
        raise FolderPickerError(f"file chooser portal answered {response}")
    uris = results.get("uris")
    values = uris.value if uris is not None else []
    if not values:
        raise FolderPickerError("file chooser portal returned no folder")
    return path_from_uri(values[0])


async def _call(bus: Any, message: Any) -> Any:
    from dbus_next import MessageType

    reply = await bus.call(message)
    if reply.message_type == MessageType.ERROR:
        detail = reply.body[0] if reply.body else ""
        raise FolderPickerError(f"{message.member} failed: {reply.error_name} {detail}".strip())
    return reply
