"""The phone's pages in the main window: Overview, Messages, Notifications and Files."""

from __future__ import annotations

import base64
import secrets
import threading
import time
from pathlib import Path

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from ..link import LinkError, same_number
from .window import Section, action_row, human, when

FEATURE_NAMES = {"notifications": "notifications", "messages": "text messages", "calls": "calls", "files": "files",
                 "media": "music", "clipboard": "the clipboard", "ring": "“Find my phone”"}


def clear(box) -> None:
    child = box.get_first_child()
    while child:
        following = child.get_next_sibling()
        box.remove(child)
        child = following


def label(text: str, *classes: str, **props) -> Gtk.Label:
    """Plain text from the phone, never markup."""
    return Gtk.Label(label=text, use_markup=False, css_classes=list(classes), **props)


def icon_button(icon: str, tip: str, clicked, *classes: str) -> Gtk.Button:
    b = Gtk.Button(icon_name=icon, tooltip_text=tip, valign=Gtk.Align.CENTER, css_classes=list(classes) or ["flat"])
    b.connect("clicked", lambda *_: clicked())
    return b


def open_file(win, path: str) -> None:
    Gtk.FileLauncher.new(Gio.File.new_for_path(path)).launch(win, None, None)


def show_in_folder(win, path: str) -> None:
    Gtk.FileLauncher.new(Gio.File.new_for_path(path)).open_containing_folder(win, None, None)


def texture(jpeg: str) -> Gdk.Texture | None:
    """A picture from the phone, base64."""
    try:
        return Gdk.Texture.new_from_bytes(GLib.Bytes.new(base64.b64decode(jpeg)))
    except (ValueError, GLib.Error):
        return None


class LinkPage(Adw.Bin):
    """A page about the phone chosen in the sidebar.  Shows `feature` as unavailable when it is."""
    feature = ""
    icon = "phone-symbolic"

    def __init__(self, win):
        super().__init__()
        self.win, self.link = win, win.core.link
        self.stack = Gtk.Stack()
        self.problem = Adw.StatusPage()
        self.stack.add_named(self.problem, "problem")
        self.set_child(self.stack)
        self.loaded_for = None               # session whose content is on screen

    @property
    def session(self):
        return self.link.session(self.win.device_id) if self.win.device_id else None

    def why_not(self) -> tuple[str, str] | None:
        s = self.session
        if not self.win.device_id:
            return "No phone paired yet", "Choose “Pair a Phone” in the menu and scan the code with the app."
        if not s:
            return (f"{self.win.device_name()} is not connected",
                    "It connects by itself when it is on the same Wi-Fi as this PC. Open Proto-link on the "
                    "phone to connect right away.")
        state = s.info.get("features", {}).get(self.feature, True) if self.feature else True
        if state is not True:
            name = FEATURE_NAMES[self.feature]
            return ("Switched off on the phone" if state == "off" else "The phone needs your permission",
                    f"Open Proto-link on the phone and {'switch on' if state == 'off' else 'allow'} {name}.")
        return None

    def refresh(self) -> None:
        problem = self.why_not()
        if problem:
            self.loaded_for = None
            self.problem.set_icon_name(self.icon)
            self.problem.set_title(GLib.markup_escape_text(problem[0]))
            self.problem.set_description(GLib.markup_escape_text(problem[1]))
            self.stack.set_visible_child_name("problem")
            return
        self.stack.set_visible_child_name("content")
        if self.loaded_for is not self.session and self.get_mapped():
            self.loaded_for = self.session
            self.load()

    def load(self) -> None:
        """Called when the page is first seen with a (new) connection."""

    def ask(self, type_: str, on_answer=None, **fields) -> None:
        """Asks the phone without blocking the window; problems appear as a toast."""
        self.win.ask(type_, on_answer, **fields)


# ================================================================ overview

class OverviewPage(LinkPage):
    def __init__(self, win):
        super().__init__(win)
        page = Adw.PreferencesPage()
        self.phone = Adw.PreferencesGroup()
        self.status = action_row("", "", "phone-symbolic")
        self.battery = Gtk.Label(css_classes=["dim-label"])
        self.status.add_suffix(self.battery)
        self.phone.add(self.status)
        page.add(self.phone)

        self.call = Adw.PreferencesGroup(visible=False)
        self.call_row = action_row("", "", "call-start-symbolic")
        silence = Gtk.Button(label="Silence", valign=Gtk.Align.CENTER, css_classes=["suggested-action"])
        silence.connect("clicked", lambda *_: self.ask("call.silence"))
        self.silence = silence
        self.call_row.add_suffix(silence)
        self.call.add(self.call_row)
        page.add(self.call)

        do = Adw.PreferencesGroup()
        for title, subtitle, icon, action in (
                ("Send Files…", "They arrive in the phone's Download folder", "document-send-symbolic", win.choose_files),
                ("Send Clipboard", "Copy text here, paste it on the phone", "edit-copy-symbolic", win.send_clipboard),
                ("Find My Phone", "Rings at full volume, even when the phone is silent", "audio-volume-high-symbolic",
                 self._ring)):
            row = action_row(title, subtitle, icon)
            row.set_activatable(True)
            row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            row.connect("activated", lambda _r, a=action: a())
            do.add(row)
        page.add(do)

        self.devices = Adw.PreferencesGroup(title="Connected to the phone", visible=False)
        self.devices_section = Section(self.devices)
        page.add(self.devices)

        self.media = Adw.PreferencesGroup(title="Playing on the phone", visible=False)
        self.media_section = Section(self.media)
        page.add(self.media)

        self.files = Adw.PreferencesGroup(title="Sent and received files", visible=False)
        self.file_section = Section(self.files)
        self.file_rows: dict[str, tuple] = {}
        page.add(self.files)

        options = Adw.PreferencesGroup(title="On this PC")
        show = Adw.SwitchRow(title="Show phone notifications", subtitle="As pop-ups on this PC, while the phone is connected")
        show.set_active(bool(win.core.config.get("link")["notifications"]))
        show.connect("notify::active", lambda r, _p: win.core.config.update(
            lambda d: d["link"].__setitem__("notifications", r.get_active())))
        options.add(show)
        options.add(action_row("Received files", str(win.core.link.folder()), "folder-download-symbolic"))
        page.add(options)
        self.stack.add_named(page, "content")

    def _ring(self):
        self.ask("ring", lambda _r: self._ringing(), on=True)

    def _ringing(self):
        dlg = Adw.AlertDialog(heading="Your phone is ringing", body="It stops by itself after a minute.")
        dlg.add_response("stop", "Found It")
        dlg.connect("response", lambda *_: self.ask("ring", on=False))
        dlg.present(self.win)

    def refresh(self):
        super().refresh()
        s = self.session
        if not s:
            return
        self.status.set_title(self.win.device_name())
        self.status.set_subtitle("Connected")
        b = s.battery
        self.battery.set_label("" if not b else f"Battery {b['level']} %" + (", charging" if b["charging"] else ""))
        self.call.set_visible(bool(s.call))
        if s.call:
            who = s.call["name"] or s.call["number"] or "Unknown number"
            self.call_row.set_title(who)
            self.call_row.set_subtitle("Is calling" if s.call["state"] == "ringing" else "Talking on the phone")
            self.silence.set_visible(s.call["state"] == "ringing")
        self.devices.set_visible(bool(s.devices))
        self.devices_section.rebuild(repr(s.devices), lambda: [self._device(d) for d in s.devices])
        self.media.set_visible(bool(s.media))
        self.media_section.rebuild(repr(s.media), lambda: [self._player(p) for p in s.media])
        self._refresh_files()

    @staticmethod
    def _device(d: dict):
        icon = {"headphones": "audio-headphones-symbolic", "headset": "audio-headset-symbolic", "speaker": "audio-speakers-symbolic",
                "keyboard": "input-keyboard-symbolic", "mouse": "input-mouse-symbolic", "gamepad": "input-gaming-symbolic",
                "computer": "computer-symbolic"}.get(d["kind"], "bluetooth-active-symbolic")
        row = action_row(d["name"], "", icon)
        if d["battery"] is not None:
            row.add_suffix(Gtk.Label(label=f"Battery {d['battery']} %", css_classes=["dim-label"]))
        return row

    def _player(self, p: dict):
        row = action_row(str(p.get("title", "")), " · ".join(str(p[k]) for k in ("artist", "app") if p.get(k)),
                         "audio-x-generic-symbolic")

        def do(command):
            return lambda: self.ask("media", player=p.get("id"), command=command)
        row.add_suffix(icon_button("media-skip-backward-symbolic", "Previous", do("previous")))
        if p.get("playing"):
            row.add_suffix(icon_button("media-playback-pause-symbolic", "Pause", do("pause")))
        else:
            row.add_suffix(icon_button("media-playback-start-symbolic", "Play", do("play")))
        row.add_suffix(icon_button("media-skip-forward-symbolic", "Next", do("next")))
        return row

    def _refresh_files(self):
        items = [t for t in list(self.link.transfers.values()) if t["device_id"] == self.win.device_id][-8:][::-1]
        self.files.set_visible(bool(items))

        def make():
            self.file_rows = {}
            rows = []
            for t in items:
                row = action_row(t["name"], "", "go-down-symbolic" if t["direction"] == "in" else "go-up-symbolic")
                bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER, width_request=110)
                row.add_suffix(bar)
                if t["direction"] == "in" and t["state"] == "done":
                    row.add_suffix(icon_button("folder-open-symbolic", "Show in folder",
                                               lambda p=t["path"]: show_in_folder(self.win, p)))
                    row.set_activatable(True)
                    row.connect("activated", lambda _r, p=t["path"]: open_file(self.win, p))
                self.file_rows[t["id"]] = (row, bar)
                rows.append(row)
            return rows
        self.file_section.rebuild(tuple((t["id"], t["state"]) for t in items), make)
        for t in items:
            row, bar = self.file_rows[t["id"]]
            bar.set_visible(t["state"] in ("waiting", "active"))
            bar.set_fraction(t["done"] / t["size"] if t["size"] else 0)
            row.set_subtitle({"done": ("Received" if t["direction"] == "in" else "Sent") + f" · {human(t['size'])}",
                              "failed": t["error"] or "Failed"}.get(t["state"], human(t["size"])))


# ================================================================ messages

class MessagesPage(LinkPage):
    feature = "messages"
    icon = "mail-unread-symbolic"

    def __init__(self, win):
        super().__init__(win)
        self.threads: list[dict] = []
        self.current: dict | None = None     # {"id": thread or None, "number", "name"}
        self.oldest = None
        self.contacts: list[dict] | None = None
        self.sending: tuple | None = None    # (number, text, picture, key, time) of a message the phone hasn't confirmed to have
        self.device: str | None = None       # the phone these conversations are from
        self.drafts: dict[str, tuple] = {}   # number -> (text, picture) that were not sent
        self.picture: Path | None = None     # goes with the next message
        self.sent_pictures: dict[str, Path] = {}         # key -> picture, to try again
        self.thumbs: dict[str, Gdk.Texture] = {}         # small pictures from messages; only in memory
        self.wanted: list[tuple[str, PictureTile]] = []  # still to be asked for, one after the other
        self.fetching = False

        self.list = Gtk.ListBox(css_classes=["navigation-sidebar"])
        self.list.connect("row-activated", lambda _l, row: self.open(row.thread))
        left = Adw.ToolbarView()
        new = Gtk.Button(label="New Message", margin_top=8, margin_bottom=4, margin_start=8, margin_end=8)
        new.connect("clicked", lambda *_: self._new())
        left.add_top_bar(new)
        left.set_content(Gtk.ScrolledWindow(child=self.list, hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True))

        self.title = label("", "heading", ellipsize=Pango.EllipsizeMode.END)
        self.bubbles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, valign=Gtk.Align.END,
                               margin_top=12, margin_bottom=12, margin_start=16, margin_end=16)
        self.scroller = Gtk.ScrolledWindow(child=self.bubbles, hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.entry = Gtk.Entry(hexpand=True, placeholder_text="Text message")
        self.entry.connect("activate", lambda *_: self._send())
        self.send_button = Gtk.Button(label="Send", css_classes=["suggested-action"])
        self.send_button.connect("clicked", lambda *_: self._send())
        self.attach_button = icon_button("image-x-generic-symbolic", "Add a picture. It is sent as an MMS, which your mobile plan may charge for",
                                         self._choose_picture)
        self.preview = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, width_request=64, height_request=48, can_shrink=True)
        self.preview_name = label("", "caption", ellipsize=Pango.EllipsizeMode.MIDDLE, xalign=0, hexpand=True)
        self.attached = Gtk.Box(spacing=8, visible=False)
        for w in (Adw.Clamp(child=self.preview, maximum_size=64), self.preview_name,
                  icon_button("window-close-symbolic", "Remove the picture", lambda: self._attach(None))):
            self.attached.append(w)
        line = Gtk.Box(spacing=8)
        for w in (self.attach_button, self.entry, self.send_button):
            line.append(w)
        write = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        write.append(self.attached)
        write.append(line)
        # A text can only go to one person.  In a group the others wouldn't see it, so it can't be written here.
        group = Gtk.Box(spacing=8)
        self.group_note = label("", "dim-label", wrap=True, xalign=0, hexpand=True)
        self.members = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.members.connect("row-activated", lambda _l, row: (self.one.popdown(), self._write_to(row.person)))
        popover = Gtk.Popover(child=Gtk.ScrolledWindow(child=self.members, hscrollbar_policy=Gtk.PolicyType.NEVER,
                                                       propagate_natural_height=True, max_content_height=300))
        self.one = Gtk.MenuButton(label="Write to One…", popover=popover, valign=Gtk.Align.CENTER)
        group.append(self.group_note)
        group.append(self.one)
        self.bottom = Gtk.Stack(vhomogeneous=False, margin_top=8, margin_bottom=12, margin_start=16, margin_end=16)
        self.bottom.add_named(write, "write")
        self.bottom.add_named(group, "group")
        talk = Adw.ToolbarView()
        # In a narrow window this bar also gets the button back to the conversations.
        talk.add_top_bar(Adw.HeaderBar(title_widget=self.title, show_start_title_buttons=False, show_end_title_buttons=False))
        talk.set_content(self.scroller)
        talk.add_bottom_bar(self.bottom)
        self.right = Gtk.Stack(hexpand=True)
        self.right.add_named(Adw.StatusPage(icon_name=self.icon, title="Choose a conversation"), "empty")
        self.right.add_named(talk, "talk")

        self.split = Adw.NavigationSplitView(
            sidebar=Adw.NavigationPage(child=left, title="Conversations"),
            content=Adw.NavigationPage(child=self.right, title="Conversation"), min_sidebar_width=220, max_sidebar_width=280)
        self.stack.add_named(self.split, "content")

    def load(self):
        self.contacts = None
        if self.device != self.win.device_id:  # another phone: nothing on screen belongs to it
            self.device, self.current, self.threads, self.drafts = self.win.device_id, None, [], {}
            self.thumbs, self.wanted, self.sent_pictures = {}, [], {}
            self.entry.set_text("")
            self._attach(None)
            clear(self.list)
            clear(self.bubbles)
            self.right.set_visible_child_name("empty")
            self.split.set_show_content(False)
        self.ask("sms.threads", self._on_threads)

    def changed(self):
        """Something about the phone's messages changed."""
        if self.get_mapped() and self.loaded_for:
            self.ask("sms.threads", self._on_threads)
            if self.current:
                self._load_messages()
        else:
            self.loaded_for = None           # load again when the page is opened

    def _on_threads(self, r):
        self.threads = r.get("threads", [])
        clear(self.list)
        for t in self.threads:
            row = Gtk.ListBoxRow()
            row.thread = t
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_top=6, margin_bottom=6)
            top = Gtk.Box(spacing=6)
            top.append(label(t["name"] or t["number"] or "Unknown", *(["heading"] if t.get("unread") else []), xalign=0,
                             hexpand=True, ellipsize=Pango.EllipsizeMode.END))
            top.append(label(when(t["date"] / 1000), "caption", "dim-label"))
            box.append(top)
            you = {"failed": "Not sent: ", "unconfirmed": "Not confirmed: ", "sending": "Sending: "}.get(t.get("state"), "You: " if t.get("sent") else "")
            box.append(label(you + " ".join(t["text"].split()), "caption", "dim-label",
                             xalign=0, ellipsize=Pango.EllipsizeMode.END))
            row.set_child(box)
            self.list.append(row)
            if self.current and self.current["id"] == t["id"]:
                self.list.select_row(row)
        # A conversation started here has no number until its first message exists.
        if self.current and self.current["id"] is None:
            t = self._thread_with(self.current["number"])
            if t:
                self.current["number"] = t["number"]  # maybe written differently; keeps what is being typed
                self.open(t)

    def _thread_with(self, number: str) -> dict | None:
        """The conversation with this person alone."""
        return next((t for t in self.threads if same_number(t["number"], number)), None)

    def _write_to(self, person: dict):
        self.open(self._thread_with(person["number"]) or {"id": None, **person})

    def open(self, t: dict):
        # What was typed stays with its conversation; it must not go to the next person.
        if self.current and self.current["number"]:
            self.drafts[self.current["number"]] = (self.entry.get_text(), self.picture)
        self.current = t
        text, picture = self.drafts.pop(t["number"], ("", None))
        self.entry.set_text(text)
        self._attach(picture)
        group = t.get("group") or []
        self.title.set_label(t["name"] or t["number"] or "Unknown")
        self.title.set_tooltip_text("\n".join(f"{p['name']} {p['number']}".strip() for p in group) or t["number"])
        self.group_note.set_label(f"This group has {len(group)} other people. Please answer on the phone: from here, only one "
                                  "of them would get your text.")
        clear(self.members)
        for p in group:
            row = Gtk.ListBoxRow(child=label(p["name"] or p["number"], xalign=0, margin_top=8, margin_bottom=8,
                                             margin_start=8, margin_end=8))
            row.person = p
            self.members.append(row)
        self.bottom.set_visible_child_name("group" if group else "write")
        self._can_write(bool(t["number"]))
        self.right.set_visible_child_name("talk")
        self.split.set_show_content(True)
        clear(self.bubbles)
        if t["id"] is not None:
            self._load_messages()
        self.entry.grab_focus()

    def _load_messages(self, before=None):
        thread = self.current["id"]
        if thread is None:
            return
        fields = {"before": before} if before else {}

        def on(r):
            if not self.current or self.current["id"] != thread:
                return                       # another conversation was opened meanwhile
            messages = r.get("messages", [])
            if not before:
                clear(self.bubbles)
            elif self.bubbles.get_first_child():
                self.bubbles.remove(self.bubbles.get_first_child())  # the "Earlier messages" button
            for m in reversed(messages):
                self.bubbles.prepend(self._bubble(m))
            if messages:
                self.oldest = messages[0]["date"]
            if r.get("more"):
                more = Gtk.Button(label="Earlier Messages", halign=Gtk.Align.CENTER, css_classes=["flat"])
                more.connect("clicked", lambda *_: self._load_messages(self.oldest))
                self.bubbles.prepend(more)
            if not before:
                GLib.timeout_add(60, self._to_end)
        self.ask("sms.messages", on, thread=thread, pictures=True, **fields)

    def _to_end(self):
        adj = self.scroller.get_vadjustment()
        adj.set_value(adj.get_upper())
        return False

    def _bubble(self, m: dict):
        side = Gtk.Align.END if m["sent"] else Gtk.Align.START
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, halign=side)
        if m.get("from"):
            box.append(label(m["from"], "caption-heading", "dim-label", halign=side))
        pictures = m.get("pictures") or []
        for p in pictures:
            tile = PictureTile(lambda t, p=p: PictureDialog(self.win, p, m["date"], t.texture).present(self.win), halign=side)
            box.append(tile)
            self.wanted.append((p["id"], tile))
        if pictures:
            GLib.idle_add(self._next_picture)
        if m["text"] or not pictures:
            text = label(m["text"], "card", "bubble", *(["sent"] if m["sent"] else []), wrap=True, xalign=0, selectable=True,
                         max_width_chars=46, halign=side)
            text.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            box.append(text)
        # Phones before 1.3 only know "failed".
        state, date = m.get("state") or ("failed" if m.get("failed") else ""), when(m["date"] / 1000)
        if state not in ("failed", "unconfirmed"):
            before = {"sending": "Sending… · ", "sent": "Sent · "}.get(state, "") if m["sent"] else ""
            box.append(label(before + date, "caption", "dim-label", halign=side))
            return box
        why = m.get("error") or "Check it on the phone."
        box.append(label(f"{'Not sent' if state == 'failed' else 'Not confirmed'} · {date}\n{why}", "caption",
                         "error" if state == "failed" else "warning", wrap=True, max_width_chars=46, xalign=1, halign=side))
        picture = self.sent_pictures.get(m.get("key"))  # one that was chosen on the phone can only be sent again there
        if (picture or not m.get("mms")) and self.current and self.current["number"]:
            again = Gtk.Button(label="Try Again", halign=side, css_classes=["flat", "caption"])
            again.connect("clicked", lambda b: (b.set_sensitive(False), self._deliver(m["text"], picture, lambda _e: b.set_sensitive(True))))
            box.append(again)
        return box

    def _next_picture(self):
        """Fetches the small pictures one by one, the newest first."""
        while self.wanted and not self.fetching:
            pid, tile = self.wanted.pop()
            if pid in self.thumbs:
                tile.show(self.thumbs[pid])
            elif tile.get_root():            # else its conversation isn't open any more
                self.fetching = True
                self._fetch_picture(pid, tile)
        return False

    def _fetch_picture(self, pid, tile):
        def on(r):
            t = texture(r.get("jpeg", ""))
            if t:
                self.thumbs[pid] = t
                while len(self.thumbs) > 200:
                    del self.thumbs[next(iter(self.thumbs))]
            tile.show(t)

        def done(error):
            self.fetching = False
            if error:
                tile.show(None)
            self._next_picture()
        device = self.win.device_id
        self.win.run(lambda: self.link.request(device, "sms.picture", picture=pid, size=480), on, done, quiet=True)

    def _can_write(self, yes: bool):
        for w in (self.entry, self.attach_button, self.send_button):
            w.set_sensitive(yes)

    def _choose_picture(self):
        talk = self.current

        def chosen(dialog, result):
            try:
                path = dialog.open_finish(result).get_path()
            except GLib.Error:
                return
            if not path:
                self.win.toast("Only pictures on this PC can be sent")
            elif self.current is talk:
                self._attach(Path(path))
        only = Gtk.FileFilter(name="Pictures")
        only.add_mime_type("image/*")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(only)
        Gtk.FileDialog(title="Choose a Picture", modal=True, filters=filters).open(self.win, None, chosen)

    def _attach(self, path: Path | None):
        self.picture = path
        self.attached.set_visible(path is not None)
        self.preview.set_filename(str(path) if path else None)
        self.preview_name.set_label(path.name if path else "")
        if path:
            self.entry.grab_focus()

    def _send(self):
        text = self.entry.get_text().strip()
        if not (text or self.picture) or not self.current or not self.current["number"]:
            return
        number = self.current["number"]
        self._can_write(False)

        def done(error):
            here = self.current and self.current["number"] == number
            if not here:                     # another conversation was opened meanwhile
                if not error:
                    self.drafts.pop(number, None)
                return
            self._can_write(True)
            self.entry.grab_focus()
            if not error:
                self.entry.set_text("")
                self._attach(None)
        self._deliver(text, self.picture, done)

    def _deliver(self, text: str, picture: Path | None, on_done=None):
        """The phone answers as soon as Android has the message.  Whether it was sent shows in the conversation."""
        talk, device = self.current, self.win.device_id
        # When that answer got lost, sending the same text again must not make the phone send it twice.
        # Much later, the same words are a new text.
        what = (talk["number"], text, picture)
        if not self.sending or self.sending[:3] != what or time.monotonic() - self.sending[4] > 600:
            self.sending = (*what, secrets.token_hex(8), time.monotonic())
        key = self.sending[3]
        if picture:
            self.sent_pictures[key] = picture

        def on(r):
            self.sending = None
            if talk["id"] is None and r.get("thread", -1) >= 0:
                talk["id"] = r["thread"]     # a new conversation
            if self.current is talk:
                self._load_messages()
        if picture:
            self.win.run(lambda: self.link.send_picture(device, talk["number"], text, key, picture), on, on_done)
        else:
            self.win.ask("sms.send", on, on_done, number=talk["number"], text=text, key=key)

    def _new(self):
        def show(r=None):
            if r is not None:
                self.contacts = r.get("contacts", [])
            ContactDialog(self.contacts, self._write_to).present(self.win)
        if self.contacts is None:
            self.ask("contacts", show)
        else:
            show()


class Still(Gtk.Widget):
    """A picture of a fixed size.  Gtk.Picture would reserve the height it has across the whole window."""

    def __init__(self, width: int, height: int):
        super().__init__(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self.width, self.height, self.picture = width, height, None

    def do_get_request_mode(self):
        return Gtk.SizeRequestMode.CONSTANT_SIZE

    def do_measure(self, orientation, _for_size):
        size = self.width if orientation == Gtk.Orientation.HORIZONTAL else self.height
        return size, size, -1, -1

    def do_snapshot(self, snapshot):
        if self.picture:
            self.picture.snapshot(snapshot, self.get_width(), self.get_height())


class PictureTile(Gtk.Button):
    """A picture in a conversation.  Always equally high, so nothing moves when the pictures arrive."""
    HEIGHT, WIDEST = 180, 300

    def __init__(self, clicked, **props):
        super().__init__(css_classes=["card", "picture"], overflow=Gtk.Overflow.HIDDEN, tooltip_text="Show the picture larger",
                         sensitive=False, **props)
        self.texture = None
        self.set_child(Still(120, self.HEIGHT))
        self.connect("clicked", clicked)

    def show(self, texture: Gdk.Texture | None):
        if not texture:
            self.set_child(label("This picture is only\non the phone.", "dim-label", "caption", width_request=160,
                                 height_request=self.HEIGHT, justify=Gtk.Justification.CENTER))
            return
        w, h = texture.get_width(), texture.get_height()
        scale = min(self.HEIGHT / h, self.WIDEST / w)
        still = Still(max(1, round(w * scale)), max(1, round(h * scale)))
        still.picture = self.texture = texture
        self.set_size_request(48, self.HEIGHT)
        self.set_child(still)
        self.set_sensitive(True)


class PictureDialog(Adw.Dialog):
    def __init__(self, win, picture: dict, date: float, small: Gdk.Texture):
        super().__init__(title="Picture", content_width=760, content_height=640)
        self.win, self.picture, self.date, self.device = win, picture, date, win.device_id
        self.view = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True, vexpand=True, paintable=small,
                                alternative_text="Picture", margin_start=12, margin_end=12, margin_bottom=12)
        self.save = Gtk.Button(label="Save", tooltip_text="Save it in Downloads")
        self.save.connect("clicked", lambda *_: self._save())
        self.saving = False                  # not a disabled button: that loses the focus, and Escape with it
        header = Adw.HeaderBar()
        header.pack_start(self.save)
        view = Adw.ToolbarView()
        view.add_top_bar(header)
        self.toasts = Adw.ToastOverlay(child=self.view)
        view.set_content(self.toasts)
        self.set_child(view)
        self.set_focus(self.save)

        def on(r):
            large = texture(r.get("jpeg", ""))
            if large:
                self.view.set_paintable(large)
        win.run(lambda: win.core.link.request(self.device, "sms.picture", picture=picture["id"], size=1600), on, quiet=True)

    def _save(self):
        if self.saving:
            return
        self.saving = True
        kind = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/svg+xml": "svg"}.get(
            self.picture["type"], "".join(c for c in self.picture["type"].rsplit("/", 1)[-1] if c.isalnum())[:8] or "jpg")
        name = time.strftime("Picture %Y-%m-%d %H.%M.", time.localtime(self.date / 1000)) + kind

        def on(t):
            toast = Adw.Toast(use_markup=False, title=f"Saved {Path(t['path']).name}", button_label="Open", timeout=4)
            toast.connect("button-clicked", lambda *_: open_file(self.win, t["path"]))
            self.toasts.add_toast(toast)

        def done(error):
            self.saving = False
            if error:
                self.toasts.add_toast(Adw.Toast(use_markup=False, title=error, timeout=4))
        self.win.run(lambda: self.win.core.link.fetch_picture(self.device, self.picture["id"], name), on, done, quiet=True)


class ContactDialog(Adw.Dialog):
    def __init__(self, contacts: list[dict], chosen):
        super().__init__(title="New Message", content_width=420, content_height=520)
        self.contacts, self.chosen = contacts, chosen
        self.search = Gtk.SearchEntry(placeholder_text="Name or number", margin_start=12, margin_end=12, margin_bottom=8)
        self.search.connect("search-changed", lambda *_: self._fill())
        self.search.connect("activate", lambda *_: self._first())
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"], valign=Gtk.Align.START,
                                margin_top=6, margin_bottom=12, margin_start=12, margin_end=12)
        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        view.add_top_bar(self.search)
        view.set_content(Gtk.ScrolledWindow(child=self.list, hscrollbar_policy=Gtk.PolicyType.NEVER))
        self.set_child(view)
        self.set_focus(self.search)
        self._fill()

    def _fill(self):
        clear(self.list)
        q = self.search.get_text().strip()
        found = [c for c in self.contacts if q.lower() in c["name"].lower() or q.replace(" ", "") in c["number"].replace(" ", "")]
        if q and all(ch in "+0123456789 -()/" for ch in q) and sum(ch.isdigit() for ch in q) >= 3:
            found.insert(0, {"name": "", "number": q})
        self.found = found[:100]
        for c in self.found:
            row = action_row(c["name"] or f"Write to {c['number']}", c["number"] if c["name"] else "")
            row.set_activatable(True)
            row.connect("activated", lambda _r, c=c: self._choose(c))
            self.list.append(row)
        self.list.set_visible(bool(self.found))

    def _first(self):
        if self.found:
            self._choose(self.found[0])

    def _choose(self, c):
        self.close()
        self.chosen(c)


# =========================================================== notifications

class NotificationsPage(LinkPage):
    feature = "notifications"
    icon = "preferences-system-notifications-symbolic"

    def __init__(self, win):
        super().__init__(win)
        self.sig = None
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"], valign=Gtk.Align.START)
        self.list.set_placeholder(label("Nothing new on the phone", "dim-label", margin_top=24, margin_bottom=24))
        clearing = Gtk.Button(label="Dismiss All", halign=Gtk.Align.END, css_classes=["flat"])
        clearing.connect("clicked", lambda *_: self._dismiss_all())
        self.clearing = clearing
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.append(clearing)
        box.append(self.list)
        clamp = Adw.Clamp(maximum_size=760, margin_top=12, margin_bottom=18, margin_start=12, margin_end=12, child=box)
        self.stack.add_named(Gtk.ScrolledWindow(child=clamp, hscrollbar_policy=Gtk.PolicyType.NEVER), "content")
        self.replying: str | None = None     # notification whose reply field is open

    def refresh(self):
        super().refresh()
        s = self.session
        if not s or self.replying in s.notifications:
            return                           # don't rebuild under someone who is typing
        self.replying = None
        items = list(s.notifications.values())[::-1]
        muted = set(self.win.core.config.get("link")["muted_apps"])
        sig = (id(s), len(s.icons), tuple(sorted(muted)), tuple((n["key"], n["title"], n["text"], n["time"]) for n in items))
        if sig == self.sig:
            return
        self.sig = sig
        clear(self.list)
        for n in items:
            self.list.append(self._row(s, n, n["package"] in muted))
        self.clearing.set_visible(any(n["dismissable"] for n in items))

    def _row(self, s, n: dict, muted: bool):
        box = Gtk.Box(spacing=12, margin_top=10, margin_bottom=10, margin_start=12, margin_end=8)
        image = Gtk.Image(icon_name="phone-symbolic", pixel_size=32, valign=Gtk.Align.START)
        png = s.icons.get(n["package"])
        if png:
            try:
                image.set_from_paintable(Gdk.Texture.new_from_bytes(GLib.Bytes.new(base64.b64decode(png))))
            except (GLib.Error, ValueError):
                pass
        box.append(image)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        body.append(label(f"{n['app']} · {when(n['time'])}" + (" · no pop-ups" if muted else ""), "caption", "dim-label", xalign=0))
        if n["title"]:
            body.append(label(n["title"], "heading", xalign=0, wrap=True))
        if n["text"]:
            text = label(n["text"], xalign=0, wrap=True, lines=6, ellipsize=Pango.EllipsizeMode.END)
            text.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            body.append(text)
        buttons = Gtk.Box(spacing=6, margin_top=4)
        if n["reply"]:
            reply = Gtk.Button(label=n["reply"])
            reply.connect("clicked", lambda *_: self._reply(body, buttons, n))
            buttons.append(reply)
        for i, title in enumerate(n["actions"][:3]):
            b = Gtk.Button(label=title)
            b.connect("clicked", lambda _b, i=i: self.ask("notification.action", key=n["key"], index=i))
            buttons.append(b)
        if buttons.get_first_child():
            body.append(buttons)
        box.append(body)
        side = Gtk.Box(valign=Gtk.Align.START)
        side.append(icon_button("audio-volume-muted-symbolic" if not muted else "audio-volume-high-symbolic",
                                f"No pop-ups from {n['app']} on this PC" if not muted else f"Show pop-ups from {n['app']} again",
                                lambda: self._mute(n["package"], not muted)))
        if n["dismissable"]:
            side.append(icon_button("window-close-symbolic", "Dismiss on the phone too",
                                    lambda: self.ask("notification.dismiss", key=n["key"])))
        box.append(side)
        return Gtk.ListBoxRow(child=box, activatable=False)

    def _reply(self, body, buttons, n):
        self.replying = n["key"]
        body.remove(buttons)
        line = Gtk.Box(spacing=6, margin_top=4)
        entry = Gtk.Entry(hexpand=True, placeholder_text=n["reply"])
        send = Gtk.Button(label="Send", css_classes=["suggested-action"])
        cancel = icon_button("edit-undo-symbolic", "Cancel", lambda: finish())

        def finish(*_):
            self.replying, self.sig = None, None
            self.refresh()

        def go(*_):
            text = entry.get_text().strip()
            if text:
                line.set_sensitive(False)
                self.win.ask("notification.reply", None, lambda error: line.set_sensitive(True) if error else finish(),
                             key=n["key"], text=text)
        entry.connect("activate", go)
        send.connect("clicked", go)
        for w in (entry, send, cancel):
            line.append(w)
        body.append(line)
        entry.grab_focus()

    def _mute(self, package: str, mute: bool):
        def fn(d):
            apps = set(d["link"]["muted_apps"])
            (apps.add if mute else apps.discard)(package)
            d["link"]["muted_apps"] = sorted(apps)
        self.win.core.config.update(fn)
        self.refresh()

    def _dismiss_all(self):
        s = self.session
        for n in list(s.notifications.values()) if s else []:
            if n["dismissable"]:
                self.ask("notification.dismiss", key=n["key"])


# =================================================================== files

class FilesPage(LinkPage):
    feature = "files"
    icon = "folder-symbolic"
    SHOWN = 500

    def __init__(self, win):
        super().__init__(win)
        self.path = ""
        self.device: str | None = None       # the phone this folder is on
        self.names = {"": "Phone"}
        self.up = icon_button("go-up-symbolic", "Up", self._up)
        self.where = label("", "heading", ellipsize=Pango.EllipsizeMode.START, hexpand=True, xalign=0)
        self.put = Gtk.Button(label="Send Files Here…")
        self.put.connect("clicked", lambda *_: win.choose_files(self.path))
        bar = Gtk.Box(spacing=8, margin_top=8, margin_bottom=8, margin_start=12, margin_end=12)
        for w in (self.up, self.where, self.put, icon_button("view-refresh-symbolic", "Look again", self.load)):
            bar.append(w)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"], valign=Gtk.Align.START)
        self.list.set_placeholder(label("This folder is empty", "dim-label", margin_top=24, margin_bottom=24))
        self.scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, child=Adw.Clamp(
            maximum_size=860, margin_top=6, margin_bottom=18, margin_start=12, margin_end=12, child=self.list))
        view = Adw.ToolbarView()
        view.add_top_bar(bar)
        view.set_content(self.scroller)
        self.stack.add_named(view, "content")

    def load(self):
        if self.device != self.win.device_id:
            self.device, self.path = self.win.device_id, ""
            clear(self.list)
        self.go(self.path)

    def _up(self):
        self.go(self.path.rpartition("/")[0])

    def go(self, path: str):
        def on(r):
            self.path = path
            self._show(r.get("entries", []))
        self.ask("files.list", on, path=path)

    def _show(self, entries: list[dict]):
        if not self.path:
            self.names.update({e["path"]: e["name"] for e in entries})
        root, _, rest = self.path.partition("/")
        self.where.set_label(" › ".join([self.names.get(root, root)] + ([p for p in rest.split("/")] if rest else [])))
        self.up.set_sensitive(bool(self.path))
        self.put.set_sensitive(bool(self.path))
        clear(self.list)
        for e in entries[:self.SHOWN]:
            row = action_row(e["name"], "" if e["dir"] else f"{human(e['size'])} · {when(e['time'] / 1000)}",
                             "folder-symbolic" if e["dir"] else "text-x-generic-symbolic")
            row.set_title_lines(1)
            row.set_activatable(True)
            if e["dir"]:
                row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
                row.connect("activated", lambda _r, p=e["path"]: self.go(p))
            else:
                row.add_suffix(icon_button("document-save-symbolic", "Copy to this PC", lambda e=e: self.fetch(e)))
                row.connect("activated", lambda _r, e=e: self.fetch(e))
            self.list.append(row)
        if len(entries) > self.SHOWN:
            self.list.append(action_row(f"{len(entries) - self.SHOWN} more files are not shown", ""))
        self.scroller.get_vadjustment().set_value(0)

    def fetch(self, e: dict):
        device = self.win.device_id
        self.win.toast(f"Copying {e['name']}…")

        def work():
            try:
                t = self.link.fetch_file(device, e["path"], e["size"])
                GLib.idle_add(self.win.received, t)
            except LinkError as err:
                GLib.idle_add(self.win.toast, str(err))
        threading.Thread(target=work, daemon=True).start()


def shared_link(text: str) -> str:
    """The address if the phone shared nothing but a web link, else an empty string."""
    text = text.strip()
    return text if text.startswith(("https://", "http://")) and len(text.split()) == 1 else ""


def file_names(files: Gio.ListModel) -> list[Path]:
    paths = [files.get_item(i).get_path() for i in range(files.get_n_items())]
    return [Path(p) for p in paths if p]


__all__ = ["OverviewPage", "MessagesPage", "NotificationsPage", "FilesPage", "shared_link", "file_names"]
