"""Show the links MuseScore opens, and complete MuseScore sign-in.

The image has no web browser, and HARDEN_DESKTOP makes the session's xdg-open
unusable. Qt then launches $BROWSER with the URL, and $BROWSER is this program.
It shows the link so the user can open it in their own browser (the clipboard
is shared with the browser through Selkies).

MuseScore signs in with an OAuth authorisation code flow whose redirect targets
a listener inside MuseScore, on http://127.0.0.1:<port>/ in this container. The
user's browser cannot reach that address, so after signing in it shows an error
page whose address carries the code. The user pastes that address here, and this
program delivers it to MuseScore's listener, after checking that it answers this
very sign-in (same port, same state).
"""

from __future__ import annotations

import http.client
import sys
import urllib.parse
from dataclasses import dataclass

WINDOW_TITLE = "Open in your browser - MuseScore Web"
LINK_SCHEMES = ("https", "http")
LOOPBACK = "127.0.0.1"
DELIVERY_TIMEOUT_SECONDS = 10


class LinkError(ValueError):
    """A link or pasted address that cannot be used, with a message for the user."""


@dataclass(frozen=True)
class SignIn:
    """The loopback redirect of a MuseScore sign-in waiting for its code."""

    port: int
    path: str
    state: str


@dataclass(frozen=True)
class LinkRequest:
    url: str
    sign_in: SignIn | None


def _single(query: dict[str, list[str]], name: str) -> str | None:
    values = query.get(name)
    if not values:
        return None
    if len(values) != 1:
        raise LinkError(f"The address repeats the '{name}' parameter.")
    return values[0]


def _loopback(url: str) -> tuple[int, str] | None:
    """Port and path of an http://127.0.0.1:<port>/... address, None for anything else."""
    parts = urllib.parse.urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "http" or parts.hostname != LOOPBACK or port is None:
        return None
    return port, parts.path or "/"


def parse_request(url: str) -> LinkRequest:
    """Classify a URL MuseScore asked to open."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in LINK_SCHEMES or not parts.hostname:
        raise LinkError(f"MuseScore asked to open a link this session cannot hand over: {url}")
    query = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
    redirect = _single(query, "redirect_uri")
    if redirect is None or _single(query, "response_type") != "code":
        return LinkRequest(url, None)
    loopback = _loopback(redirect)
    state = _single(query, "state")
    if loopback is None or not state:
        return LinkRequest(url, None)
    port, path = loopback
    return LinkRequest(url, SignIn(port=port, path=path, state=state))


def callback_target(pasted: str, sign_in: SignIn) -> str:
    """The request path and query to deliver to MuseScore for a pasted address."""
    text = pasted.strip()
    if _loopback(text) != (sign_in.port, sign_in.path):
        raise LinkError(
            "Paste the address of the page your browser shows after you sign in. "
            f"It starts with http://{LOOPBACK}:{sign_in.port}{sign_in.path}")
    parts = urllib.parse.urlsplit(text)
    query = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
    if _single(query, "state") != sign_in.state:
        raise LinkError("This address belongs to another sign-in attempt. Start the sign-in again in MuseScore.")
    if not _single(query, "code") and not _single(query, "error"):
        raise LinkError("This address carries no sign-in result. Copy the full address from the browser's address bar.")
    return urllib.parse.urlunsplit(("", "", sign_in.path, parts.query, ""))


def deliver(target: str, sign_in: SignIn) -> int:
    """Send the sign-in result to MuseScore's listener; return its HTTP status."""
    connection = http.client.HTTPConnection(LOOPBACK, sign_in.port, timeout=DELIVERY_TIMEOUT_SECONDS)
    try:
        connection.request("GET", target)
        response = connection.getresponse()
        response.read()
        status = response.status
    except ConnectionRefusedError as error:
        raise LinkError("MuseScore is no longer waiting for this sign-in. Start the sign-in again in MuseScore.") from error
    except OSError as error:
        raise LinkError(f"Could not reach MuseScore's sign-in listener: {error}") from error
    finally:
        connection.close()
    if status >= 400:
        raise LinkError(f"MuseScore did not accept the sign-in (HTTP {status}). Start the sign-in again in MuseScore.")
    return status


def show(request: LinkRequest) -> None:
    """The dialog: the link, a copy button and, for a sign-in, the paste-back field."""
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("Pango", "1.0")
    from gi.repository import Gdk, Gtk, Pango

    window = Gtk.Window(title=WINDOW_TITLE)
    window.set_default_size(640, -1)
    window.set_position(Gtk.WindowPosition.CENTER)
    # a dialog: the session's window manager maximises ordinary windows
    window.set_type_hint(Gdk.WindowTypeHint.DIALOG)
    window.set_keep_above(True)
    window.connect("destroy", Gtk.main_quit)

    def close_on_escape(_window: Gtk.Window, event: Gdk.EventKey) -> bool:
        if event.keyval != Gdk.KEY_Escape:
            return False
        window.destroy()
        return True

    window.connect("key-press-event", close_on_escape)

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=16)
    window.add(box)

    def label(text: str, *, selectable: bool = False) -> Gtk.Label:
        widget = Gtk.Label(label=text, xalign=0, selectable=selectable)
        widget.set_line_wrap(True)
        widget.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)  # long URLs wrap anywhere
        widget.set_max_width_chars(80)
        box.pack_start(widget, False, False, 0)
        return widget

    label("MuseScore wants to open this page. This session has no web browser: "
          "copy the link and open it in your own browser.")
    label(request.url, selectable=True)
    status = Gtk.Label(xalign=0)
    status.set_line_wrap(True)

    clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)

    def copy_link(_button: Gtk.Button) -> None:
        clipboard.set_text(request.url, -1)
        clipboard.store()
        status.set_text("Link copied. Paste it into your browser's address bar.")

    buttons = Gtk.Box(spacing=8)
    copy = Gtk.Button.new_with_mnemonic("_Copy link")
    copy.connect("clicked", copy_link)
    buttons.pack_start(copy, False, False, 0)
    box.pack_start(buttons, False, False, 0)
    focus: Gtk.Widget = copy

    if request.sign_in is not None:
        sign_in = request.sign_in
        box.pack_start(Gtk.Separator(), False, False, 4)
        label("To sign in: open the link, sign in, and your browser then shows an error page for "
              f"{LOOPBACK}:{sign_in.port}. That is expected. Copy that page's full address from the "
              "address bar, paste it below, and choose Finish sign-in.")
        entry = Gtk.Entry(placeholder_text=f"http://{LOOPBACK}:{sign_in.port}{sign_in.path}?code=...")
        box.pack_start(entry, False, False, 0)
        finish = Gtk.Button.new_with_mnemonic("_Finish sign-in")

        def complete(_widget: Gtk.Widget) -> None:
            try:
                target = callback_target(entry.get_text(), sign_in)
                deliver(target, sign_in)
            except LinkError as error:
                status.set_text(str(error))
                print(f"[open-url] sign-in not delivered: {error}", file=sys.stderr)
                return
            entry.set_sensitive(False)
            finish.set_sensitive(False)
            status.set_text("Sign-in sent to MuseScore. You can close this window.")
            print(f"[open-url] sign-in delivered to port {sign_in.port}", file=sys.stderr)

        entry.connect("activate", complete)
        finish.connect("clicked", complete)
        box.pack_start(finish, False, False, 0)
        focus = entry

    box.pack_start(status, False, False, 0)
    close = Gtk.Button(label="Close")
    close.connect("clicked", lambda _b: window.destroy())
    buttons.pack_end(close, False, False, 0)
    window.show_all()
    focus.grab_focus()
    Gtk.main()


def show_error(message: str) -> None:
    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk

    dialog = Gtk.MessageDialog(message_type=Gtk.MessageType.WARNING, buttons=Gtk.ButtonsType.CLOSE,
                               text=message, title=WINDOW_TITLE)
    dialog.run()
    dialog.destroy()


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: musescore-web-open-url URL", file=sys.stderr)
        return 2
    try:
        request = parse_request(argv[0])
    except LinkError as error:
        print(f"[open-url] refused: {error}", file=sys.stderr)
        show_error(str(error))
        return 1
    print(f"[open-url] showing {'sign-in ' if request.sign_in else ''}link {request.url}", file=sys.stderr)
    show(request)
    return 0
