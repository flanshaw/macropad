"""The Gestures tab: edit the camera's hand gestures from inside the manager.

The gesture program owns its config and the camera, so this talks to its admin
API on this computer (the same one its web page uses) and never writes
gestures.json itself.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

GESTURE_DIR = Path(os.environ.get("MACROPAD_GESTURE_DIR",
                                  Path.home() / "ESP32Cam" / "gesture"))
FINGERS = ["thumb", "index", "middle", "ring", "pinky"]
POSES = [("recorded", "My own shape (record it)"), ("fingers", "Fingers held up"),
         ("pinch", "Pinch")]
ACTIONS = [("keys", "Press keys"), ("app", "Open an app"),
           ("url", "Open a web address"), ("command", "Run a command")]
MODIFIER_KEYS = ("Control", "Shift", "Alt", "Meta", "Super", "ISO_Level3")


def server_url() -> str:
    port = "8090"
    try:
        for line in (GESTURE_DIR / ".env").read_text().splitlines():
            if line.startswith("PREVIEW_PORT="):
                port = line.partition("=")[2].strip()
    except OSError:
        pass
    return os.environ.get("MACROPAD_GESTURE_URL", f"http://127.0.0.1:{port}")


class Client:
    """The admin API. It wants the token that its own page carries."""

    def __init__(self, url: str):
        self.url, self.token = url, None
        # Never send a request for this computer through a proxy.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def open(self, path: str, data: bytes | None = None, headers=None, timeout=3):
        request = urllib.request.Request(self.url + path, data, headers or {})
        return self.opener.open(request, timeout=timeout)

    def call(self, path: str, body: dict | None = None) -> dict:
        for attempt in (1, 2):
            if self.token is None:
                with self.open("/") as r:
                    found = re.search(r'TOKEN = "([\w-]+)"', r.read().decode())
                if not found:
                    raise OSError("that address is not the gesture program")
                self.token = found[1]
            headers = {"X-Token": self.token}
            if body is not None:
                headers |= {"Content-Type": "application/json", "Origin": self.url}
            try:
                data = None if body is None else json.dumps(body).encode()
                with self.open(path, data, headers) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code == 403 and attempt == 1:
                    self.token = None  # the gesture program restarted
                    continue
                try:
                    message = json.load(e)["error"]
                except (ValueError, KeyError):
                    message = str(e)
                raise ValueError(message) from e


def describe(pose: dict) -> str:
    if pose["type"] == "pinch":
        return "pinch " + pose["finger"]
    if pose["type"] == "fingers":
        return ", ".join(pose["up"])
    return "my own shape"


def dropdown_row(title: str, names: list[str]) -> tuple[Adw.ActionRow, Gtk.DropDown]:
    row = Adw.ActionRow(title=title)
    drop = Gtk.DropDown.new_from_strings(names)
    drop.set_valign(Gtk.Align.CENTER)
    row.add_suffix(drop)
    return row, drop


class GesturesPage(Gtk.Box):
    def __init__(self, toast):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.toast = toast
        self.client = Client(server_url())
        self.state: dict | None = None
        self.shown = ""
        self.editing: str | None = None
        self.recording: dict | None = None  # samples of the shape being edited
        self.take = 0
        self.waiting = False  # for a recording to finish
        self.capturing = False
        self.alive = threading.Event()

        self.stack = Gtk.Stack(vexpand=True)
        self.append(self.stack)
        start = Gtk.Button(label="Start gesture control", halign=Gtk.Align.CENTER,
                           css_classes=["suggested-action", "pill"])
        start.connect("clicked", self.on_start)
        self.stack.add_named(Adw.StatusPage(
            icon_name="camera-web-symbolic", title="Gesture control isn’t running",
            description="Start it to see the camera and edit gestures.", child=start), "off")
        self.stack.add_named(self._build(), "on")

        self.connect("map", self.on_map)
        self.connect("unmap", self.on_unmap)

    # ------------------------------------------------------------ layout ----

    def _build(self) -> Gtk.Widget:
        split = Gtk.Box()

        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                       margin_top=12, margin_bottom=12, margin_start=12, margin_end=6)
        side.set_size_request(230, -1)
        side.append(Gtk.Label(label="Gestures", xalign=0, css_classes=["heading"]))
        self.listbox = Gtk.ListBox(css_classes=["boxed-list"], valign=Gtk.Align.START)
        self.listbox.connect("row-activated", lambda _l, row: self.edit(row.gesture))
        side.append(Gtk.ScrolledWindow(vexpand=True, child=self.listbox,
                                       hscrollbar_policy=Gtk.PolicyType.NEVER))
        buttons = Gtk.Box(spacing=6)
        new = Gtk.Button(label="New gesture")
        new.connect("clicked", lambda *_: self.edit(None))
        self.undo = Gtk.Button(label="Undo", tooltip_text="Undo the last change")
        self.undo.connect("clicked", lambda *_: self.send("/api/undo", {}))
        buttons.append(new)
        buttons.append(self.undo)
        side.append(buttons)
        split.append(side)
        split.append(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL))

        main = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, hexpand=True,
                       margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        split.append(main)
        self.picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN)
        self.picture.set_size_request(-1, 220)
        self.seeing = Gtk.Label(wrap=True, css_classes=["dim-label"])
        self.status = Gtk.Label(wrap=True, selectable=True, css_classes=["error"])

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        body.append(self.picture)
        body.append(self.seeing)
        modes = Adw.PreferencesGroup()
        self.test = Adw.SwitchRow(title="Test mode",
                                  subtitle="Show what would fire, without doing it")
        self.paused = Adw.SwitchRow(title="Pause all gestures")
        for row, key in ((self.test, "test"), (self.paused, "paused")):
            row.connect("notify::active", self.on_mode, key)
            modes.add(row)
        body.append(modes)
        body.append(self._editor())
        main.append(Gtk.ScrolledWindow(vexpand=True, child=body,
                                       hscrollbar_policy=Gtk.PolicyType.NEVER))
        main.append(self.status)

        self.actions = Gtk.Box(spacing=8, halign=Gtk.Align.END, visible=False)
        for label, callback, style in [("Delete", self.on_delete, "destructive-action"),
                                       ("Cancel", lambda *_: self.close_editor(), None),
                                       ("Save", self.on_save, "suggested-action")]:
            button = Gtk.Button(label=label)
            if style:
                button.add_css_class(style)
            button.connect("clicked", callback)
            self.actions.append(button)
            if label == "Delete":
                self.delete = button
        main.append(self.actions)
        return split

    def _editor(self) -> Gtk.Widget:
        self.editor = Adw.PreferencesGroup(title="Gesture", visible=False)
        self.name = Adw.EntryRow(title="Name")
        self.editor.add(self.name)
        row, self.pose = dropdown_row("Hand shape", [n for _, n in POSES])
        self.pose.connect("notify::selected", lambda *_: self.show_fields())
        self.editor.add(row)

        self.pinch_row, self.pinch = dropdown_row("Thumb touches", FINGERS[1:])
        self.editor.add(self.pinch_row)

        self.fingers_row = Adw.ActionRow(title="Fingers up",
                                         subtitle="Thumb ignored unless ticked")
        self.fingers = {f: Gtk.CheckButton(label=f, valign=Gtk.Align.CENTER) for f in FINGERS}
        ticks = Gtk.Box(spacing=8)
        for tick in self.fingers.values():
            ticks.append(tick)
        self.fingers_row.add_suffix(ticks)
        self.editor.add(self.fingers_row)

        self.record_row = Adw.ActionRow(title="Your shape")
        self.record = Gtk.Button(label="Record", valign=Gtk.Align.CENTER)
        self.record.connect("clicked", self.on_record)
        self.record_row.add_suffix(self.record)
        self.editor.add(self.record_row)

        self.limit_row = Adw.ActionRow(title="Matching", subtitle="Strict to loose")
        self.limit = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.12, 0.45, 0.01)
        self.limit.set_size_request(200, -1)
        self.limit_row.add_suffix(self.limit)
        self.editor.add(self.limit_row)
        self.direction = Adw.SwitchRow(title="Direction matters",
                                       subtitle="For example thumbs up and thumbs down")
        self.editor.add(self.direction)

        row, self.action = dropdown_row("Action", [n for _, n in ACTIONS])
        self.action.connect("notify::selected", lambda *_: self.show_fields())
        self.editor.add(row)

        self.keys = Adw.EntryRow(title="Keys, for example ctrl+Insert")
        self.capture = Gtk.Button(label="Press them", valign=Gtk.Align.CENTER)
        self.capture.connect("clicked", self.on_capture)
        controller = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        controller.connect("key-pressed", self.on_key)
        self.capture.add_controller(controller)
        self.keys.add_suffix(self.capture)
        self.editor.add(self.keys)

        self.app_row, self.app = dropdown_row("App", [])
        self.app.set_expression(Gtk.PropertyExpression.new(Gtk.StringObject, None, "string"))
        self.app.set_enable_search(True)
        short = Gtk.SignalListItemFactory()
        short.connect("setup", lambda _f, item: item.set_child(
            Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, max_width_chars=28)))
        short.connect("bind", lambda _f, item: item.get_child().set_label(
            item.get_item().get_string()))
        self.app.set_factory(short)
        self.editor.add(self.app_row)

        self.url = Adw.EntryRow(title="Address, starting https://")
        self.editor.add(self.url)
        self.command = Adw.EntryRow(title="Command (no pipes or redirects)")
        self.editor.add(self.command)

        self.hold = Adw.SpinRow.new_with_range(0, 10000, 50)
        self.hold.set_title("Hold for (ms)")
        self.editor.add(self.hold)
        self.cooldown = Adw.SpinRow.new_with_range(0, 60000, 100)
        self.cooldown.set_title("Wait before repeating (ms)")
        self.editor.add(self.cooldown)
        return self.editor

    # ------------------------------------------------------------ server ----

    def on_map(self, _widget):
        self.alive = threading.Event()
        self.alive.set()
        for target in (self.poll, self.watch_camera):
            threading.Thread(target=target, args=(self.alive,), daemon=True).start()

    def on_unmap(self, _widget):
        self.alive.clear()
        self.stop_recording()

    def poll(self, alive: threading.Event):
        while alive.is_set():
            try:
                state, error = self.client.call("/api/state"), None
            except (OSError, ValueError) as e:
                state, error = None, e
            GLib.idle_add(self.apply, alive, state, error)
            time.sleep(0.3)

    def watch_camera(self, alive: threading.Event):
        while alive.is_set():
            try:
                with self.client.open("/stream", timeout=10) as stream:
                    while alive.is_set():
                        line = stream.readline()
                        if not line:
                            break
                        if not line.lower().startswith(b"content-length:"):
                            continue
                        size = int(line.split(b":")[1])
                        stream.readline()  # the blank line before the picture
                        GLib.idle_add(self.show_frame, stream.read(size))
            except (OSError, ValueError):
                pass
            time.sleep(1)

    def show_frame(self, jpg: bytes):
        try:
            self.picture.set_paintable(Gdk.Texture.new_from_bytes(GLib.Bytes.new(jpg)))
        except GLib.Error:
            pass

    def apply(self, alive: threading.Event, state: dict | None, error):
        if not alive.is_set():
            return
        if state is None:
            # A rejected request means it is running, so show why instead.
            if isinstance(error, ValueError) and self.state:
                self.status.set_label(str(error))
            else:
                self.state, self.shown = None, ""
                self.stack.set_visible_child_name("off")
            return
        self.state = state
        self.stack.set_visible_child_name("on")
        seeing = state["match"] or ("a hand" if state["hand"] else "nothing")
        self.seeing.set_label(f"Seeing: {seeing}    Last fired: {state['last'] or 'nothing yet'}")
        for row, key in ((self.test, "test"), (self.paused, "paused")):
            if row.get_active() != state[key]:
                row.handler_block_by_func(self.on_mode)
                row.set_active(state[key])
                row.handler_unblock_by_func(self.on_mode)
        self.undo.set_sensitive(state["can_undo"])
        if state.get("problem"):
            self.status.set_label("gestures.json has a problem: " + state["problem"])
        shown = json.dumps(state["gestures"])
        if shown != self.shown:
            self.shown = shown
            self.draw_list()
        if self.waiting:
            self.follow_recording(state)

    def send(self, path: str, body: dict) -> bool:
        try:
            self.client.call(path, body)
        except (OSError, ValueError) as e:
            self.status.set_label(str(e))
            return False
        self.status.set_label("")
        return True

    def save_list(self, gestures: list) -> bool:
        return self.send("/api/save", {"version": self.state["version"], "gestures": gestures})

    def on_start(self, _button):
        result = subprocess.run(
            ["systemd-run", "--user", "--unit=gesture-control", "--collect",
             "-p", "Restart=on-failure", f"-pWorkingDirectory={GESTURE_DIR}",
             str(GESTURE_DIR / ".venv" / "bin" / "python"), "main.py"],
            capture_output=True, text=True, check=False)
        if result.returncode:
            self.toast(result.stderr.strip() or "Couldn’t start gesture control")
        else:
            self.toast("Starting gesture control…")

    def on_mode(self, row, _param, key):
        self.send("/api/mode", {key: row.get_active()})

    # ------------------------------------------------------------ list ------

    def draw_list(self):
        self.listbox.remove_all()
        for gesture in self.state["gestures"] or []:
            box = Gtk.Box(spacing=8, margin_top=6, margin_bottom=6,
                          margin_start=8, margin_end=8)
            names = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
            for text, style in ((gesture["name"], "heading"),
                                (describe(gesture["pose"]), "caption")):
                names.append(Gtk.Label(label=text, xalign=0, css_classes=[style],
                                       ellipsize=Pango.EllipsizeMode.END,
                                       max_width_chars=16))
            switch = Gtk.Switch(active=gesture.get("enabled", True), valign=Gtk.Align.CENTER,
                                tooltip_text="Use this gesture")
            switch.connect("notify::active", self.on_enable, gesture["id"])
            box.append(names)
            box.append(switch)
            row = Gtk.ListBoxRow(child=box)
            row.gesture = gesture
            self.listbox.append(row)

    def on_enable(self, switch, _param, gesture_id):
        ok = self.save_list([{**g, "enabled": switch.get_active()} if g["id"] == gesture_id else g
                             for g in self.state["gestures"]])
        if not ok:
            self.shown = ""  # redraw from what is really saved

    # ------------------------------------------------------------ editor ----

    def edit(self, gesture: dict | None):
        if not self.state:
            return
        self.stop_recording()
        self.editing = gesture["id"] if gesture else f"g{int(time.time() * 1000):x}"
        pose = gesture["pose"] if gesture else {"type": "recorded"}
        action = gesture["action"] if gesture else {"type": "keys", "keys": ""}

        self.name.set_text(gesture["name"] if gesture else "")
        self.pose.set_selected([k for k, _ in POSES].index(pose["type"]))
        self.pinch.set_selected(FINGERS[1:].index(pose.get("finger", "index")))
        for finger, tick in self.fingers.items():
            tick.set_active(finger in pose.get("up", []))
        self.recording = ({"samples": pose["samples"], "headings": pose.get("headings")}
                          if pose.get("samples") else None)
        self.limit.set_value(pose.get("limit", 0.25))
        self.direction.set_active(pose.get("keep_direction", False))

        apps = self.state["apps"]
        ids = [i for _, i in apps]
        self.app_ids = ids
        self.app.set_model(Gtk.StringList.new([n for n, _ in apps]))
        kind, argv = action["type"], action.get("argv", [])
        if kind == "command" and len(argv) == 2 and argv[0] == "gtk-launch" and argv[1] in ids:
            kind = "app"
            self.app.set_selected(ids.index(argv[1]))
        elif kind == "command" and len(argv) == 2 and argv[0] == "xdg-open":
            kind = "url"
        self.action.set_selected([k for k, _ in ACTIONS].index(kind))
        self.keys.set_text(action.get("keys", ""))
        self.url.set_text(argv[1] if kind == "url" else "")
        self.command.set_text(shlex.join(argv) if kind == "command" else "")
        self.hold.set_value(gesture["hold_ms"] if gesture else 300)
        self.cooldown.set_value(gesture["cooldown_ms"] if gesture else 2000)

        self.delete.set_visible(gesture is not None)
        self.editor.set_visible(True)
        self.actions.set_visible(True)
        self.status.set_label("")
        self.show_fields()
        self.name.grab_focus()

    def close_editor(self):
        self.stop_recording()
        self.editing = None
        self.editor.set_visible(False)
        self.actions.set_visible(False)

    def show_fields(self):
        pose = POSES[self.pose.get_selected()][0]
        action = ACTIONS[self.action.get_selected()][0]
        self.pinch_row.set_visible(pose == "pinch")
        self.fingers_row.set_visible(pose == "fingers")
        for widget in (self.record_row, self.limit_row, self.direction):
            widget.set_visible(pose == "recorded")
        for widget, kind in ((self.keys, "keys"), (self.app_row, "app"),
                             (self.url, "url"), (self.command, "command")):
            widget.set_visible(action == kind)
        self.record_row.set_subtitle("Recorded" if self.recording else "Not recorded yet")

    def read_form(self) -> dict:
        kind = POSES[self.pose.get_selected()][0]
        if kind == "pinch":
            pose = {"type": kind, "finger": FINGERS[1:][self.pinch.get_selected()]}
        elif kind == "fingers":
            pose = {"type": kind, "up": [f for f, t in self.fingers.items() if t.get_active()]}
            if not pose["up"]:
                raise ValueError("Tick at least one finger.")
        else:
            if not self.recording:
                raise ValueError("Record your hand shape first.")
            pose = {"type": kind, "samples": self.recording["samples"],
                    "headings": self.recording["headings"],
                    "limit": round(self.limit.get_value(), 2),
                    "keep_direction": self.direction.get_active()}

        kind = ACTIONS[self.action.get_selected()][0]
        if kind == "keys":
            keys = self.keys.get_text().strip()
            if not keys:
                raise ValueError("Enter the keys to press.")
            action = {"type": "keys", "keys": keys}
        elif kind == "app":
            index = self.app.get_selected()
            if index >= len(self.app_ids):
                raise ValueError("Choose an app.")
            action = {"type": "command", "argv": ["gtk-launch", self.app_ids[index]]}
        elif kind == "url":
            url = self.url.get_text().strip()
            if not re.match(r"https?://", url, re.IGNORECASE):
                raise ValueError("The address must start with https:// or http://")
            action = {"type": "command", "argv": ["xdg-open", url]}
        else:
            action = {"type": "command", "line": self.command.get_text()}
        self.hold.update()
        self.cooldown.update()
        return {"id": self.editing, "name": self.name.get_text().strip(), "enabled": True,
                "pose": pose, "hold_ms": int(self.hold.get_value()),
                "cooldown_ms": int(self.cooldown.get_value()), "action": action}

    def on_save(self, _button):
        try:
            gesture = self.read_form()
        except ValueError as e:
            self.status.set_label(str(e))
            return
        gestures = self.state["gestures"] or []
        old = next((g for g in gestures if g["id"] == gesture["id"]), None)
        if old:
            gesture["enabled"] = old.get("enabled", True)
            gestures = [gesture if g is old else g for g in gestures]
        else:
            gestures = [*gestures, gesture]
        if self.save_list(gestures):
            self.close_editor()
            self.toast(f"Saved {gesture['name']}")

    def on_delete(self, _button):
        if self.save_list([g for g in self.state["gestures"] if g["id"] != self.editing]):
            self.close_editor()
            self.toast("Gesture deleted. Undo brings it back.")

    # ------------------------------------------------------------ record ----

    def on_record(self, _button):
        self.take = int(time.time() * 1000)
        if self.send("/api/record", {"id": self.editing, "take": self.take}):
            self.waiting = True
            self.record.set_sensitive(False)

    def stop_recording(self):
        if self.waiting:
            self.waiting = False
            self.record.set_sensitive(True)
            self.send("/api/record", {"cancel": True})

    def follow_recording(self, state: dict):
        current, result = state.get("recording"), state.get("result")
        if current:
            self.record_row.set_subtitle(
                f"Get ready… {current['countdown']}" if current.get("countdown")
                else "Recording. Move your hand slightly.")
        elif result and result["take"] == self.take:
            self.waiting = False
            self.record.set_sensitive(True)
            if "error" not in result:
                self.recording = {"samples": result["samples"], "headings": result["headings"]}
                if result["similar"]:
                    self.status.set_label(f"This looks like {', '.join(result['similar'])}. "
                                          "Your new shape would take priority.")
            else:
                self.status.set_label(result["error"])
            self.show_fields()

    # ------------------------------------------------------------ keys ------

    def on_capture(self, _button):
        self.capturing = True
        self.capture.set_label("Press now…")
        self.capture.grab_focus()

    def on_key(self, _controller, keyval, keycode, state):
        if not self.capturing:
            return False
        if (Gdk.keyval_name(keyval) or "").startswith(MODIFIER_KEYS):
            return True
        # The key without Shift applied, so shift+1 is not saved as "exclam".
        found, plain, *_ = self.get_display().translate_key(keycode, Gdk.ModifierType(0), 0)
        name = Gdk.keyval_name(plain if found else keyval)
        held = [(Gdk.ModifierType.CONTROL_MASK, "ctrl"), (Gdk.ModifierType.SHIFT_MASK, "shift"),
                (Gdk.ModifierType.ALT_MASK, "alt"), (Gdk.ModifierType.SUPER_MASK, "super")]
        self.keys.set_text("+".join([n for mask, n in held if state & mask] + [name]))
        self.capturing = False
        self.capture.set_label("Press them")
        return True
