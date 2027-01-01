"""Verse Panel: shows the StarDeck plugin's keys for Star Citizen on a tablet.

Unofficial and independent. Adapted from `deckview` in Cloud Imperium Games' sc-stardeck-plugin,
under the Star Citizen Developer Terms and Licence. Changed: rewritten in Python, a tablet page over
USB or the home network, pairing by code, saved settings, and live game data by default.

This script plays the Stream Deck app for the StarDeck plugin. The plugin alone talks to the game,
on this PC. The script passes it the key presses that a person makes on the tablet, and passes the
plugin's key pictures back. It needs Python 3.9 or later and nothing else.

What it starts:   the StarDeck plugin (sc-streamdeck.exe) and, for USB, Google's adb.exe.
What it reads:    the plugin's folder, its own saved settings, and the names of running programs
                  (to notice when Star Citizen closes). It never opens the game or its memory.
What it writes:   settings.json, key-edits.json and paired.json, next to this file.
What it opens:    port 8420, for this PC only, unless it is started with --wifi.
"""

import argparse
import asyncio
import base64
import collections
import hashlib
import hmac
import ipaddress
import json
import os
import pathlib
import queue
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import zipfile

HOME = pathlib.Path(__file__).resolve().parent
BUNDLE_NAME = "com.cloudimperiumgames.stardeck.sdPlugin"
GAME_PROGRAMS = ("starcitizen.exe", "starcitizendev.exe")
COOKIE = "verse_panel"
LOG_LINES = 300
REDRAW_SECONDS = 0.15
SILENCE_SECONDS = 15
MAX_WAITING = 1000
WIFI_HELP_SECONDS = 90


# --- printing ---------------------------------------------------------------------------------

_lines = queue.Queue()


def say(line):
    """Prints without ever waiting for the window. On Windows, selecting text in the window blocks
    whoever prints next, which would otherwise stop the deck."""
    _lines.put(line)


def _print_lines():
    while True:
        print(_lines.get(), flush=True)
        _lines.task_done()


def stop(message):
    """Keeps the window open so that the message can be read."""
    _lines.join()
    print(message)
    try:
        input("Press Enter to close.")
    except EOFError:
        pass
    sys.exit(1)


# --- WebSocket --------------------------------------------------------------------------------


class Closed(Exception):
    """The other side closed the connection or broke the protocol."""


class WebSocket:
    """The server side of one WebSocket connection (RFC 6455), text messages only."""

    TEXT, CLOSE, PING, PONG = 1, 8, 9, 10

    def __init__(self, reader, writer, largest):
        self.reader, self.writer, self.largest = reader, writer, largest

    @staticmethod
    def accept_key(key):
        digest = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        return base64.b64encode(digest).decode()

    async def accept(self, headers):
        key = headers.get("sec-websocket-key")
        if not key or headers.get("sec-websocket-version") != "13":
            raise Closed("not a WebSocket request")
        self.writer.write(
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {self.accept_key(key)}\r\n\r\n".encode()
        )
        await self.writer.drain()

    def _frame(self, kind, payload):
        size = len(payload)
        if size < 126:
            head = struct.pack("!BB", 0x80 | kind, size)
        elif size < 65536:
            head = struct.pack("!BBH", 0x80 | kind, 126, size)
        else:
            head = struct.pack("!BBQ", 0x80 | kind, 127, size)
        self.writer.write(head + payload)

    def send_soon(self, text):
        """Queues a message; use where the other side is known to keep up."""
        if not self.writer.is_closing():
            self._frame(self.TEXT, text.encode())

    async def send(self, text):
        self._frame(self.TEXT, text.encode())
        await self.writer.drain()

    async def receive(self):
        """The next text message. Raises Closed at the end."""
        parts, total = [], 0
        while True:
            first, second = await self.reader.readexactly(2)
            final, kind, size = first & 0x80, first & 0x0F, second & 0x7F
            if first & 0x70 or not second & 0x80:
                raise Closed("bad frame")
            if size == 126:
                (size,) = struct.unpack("!H", await self.reader.readexactly(2))
            elif size == 127:
                (size,) = struct.unpack("!Q", await self.reader.readexactly(8))
            total += size
            if total > self.largest:
                raise Closed("message too long")
            mask = await self.reader.readexactly(4)
            payload = unmask(await self.reader.readexactly(size), mask)
            if kind == self.CLOSE:
                raise Closed("closed")
            if kind == self.PING:
                self._frame(self.PONG, payload)
                total -= size
            elif kind == self.PONG:
                total -= size
            else:
                parts.append(payload)
                if final:
                    return b"".join(parts).decode("utf-8", "replace")

    def close(self):
        self.writer.close()


def unmask(payload, mask):
    size = len(payload)
    repeated = (mask * (size // 4 + 1))[:size]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(repeated, "big")).to_bytes(size, "big")


GONE = (Closed, OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError)


# --- StarDeck profiles --------------------------------------------------------------------------

# Model -> columns, rows, dials, the Stream Deck app's device type.
DECKS = {
    "20GBA9901": (5, 3, 0, 0),
    "20GAT9901": (8, 4, 0, 2),
    "20GBD9901": (4, 2, 4, 7),
    "GRETSCH": (3, 4, 4, 12),
    "UI Stream Deck": (3, 4, 0, 11),
    "20GBX9901": (9, 4, 6, 13),
    "20GAI9901": (3, 2, 0, 1),
    "20GBJ9901": (4, 2, 0, 9),
    "VSD/WiFi": (5, 3, 0, 3),
}


def dial_grid(model):
    """Columns of the dial grid above the keys; 0 draws the dials as one strip below them."""
    return 2 if model == "GRETSCH" else 0


def slot_key(controller, column, row, grid):
    """A dial's key is its index; a button's is its column and row."""
    return f"e:{row * grid + column}" if controller == "Encoder" else f"k:{column},{row}"


def parse_slot_key(key, grid):
    kind, _, place = key.partition(":")
    try:
        if kind == "e":
            index = int(place)
            return ("Encoder", index % grid, index // grid) if grid else ("Encoder", index, 0)
        if kind == "k":
            column, row = place.split(",")
            return "Keypad", int(column), int(row)
    except ValueError:
        pass
    return None


def page_uuid(folder):
    """A page's folder is its UUID, either plain or in Elgato's 27-character spelling."""
    digits = "0123456789ABCDEFGHIJKLMNOPQRSTVW"
    if len(folder) == 36:
        text = folder.replace("-", "")
    elif len(folder) == 27 and folder.endswith("Z") and all(c in digits for c in folder[:26]):
        value = 0
        for character in folder[:25]:
            value = value << 5 | digits.index(character)
        text = f"{value << 3 | digits.index(folder[25]) >> 2:032x}"
    else:
        return None
    text = text.lower()
    if len(text) != 32 or any(c not in "0123456789abcdef" for c in text):
        return None
    return "-".join((text[:8], text[8:12], text[12:16], text[16:20], text[20:]))


def page_actions(manifest):
    actions = []
    for controller in manifest.get("Controllers") or []:
        for place, action in (controller.get("Actions") or {}).items():
            try:
                column, row = (int(number) for number in place.split(",")[:2])
            except ValueError:
                continue
            settings = action.get("Settings")
            actions.append({
                "controller": controller.get("Type") or "Keypad",
                "column": column,
                "row": row,
                "uuid": action.get("UUID") or "",
                "name": action.get("Name") or "",
                "settings": settings if isinstance(settings, dict) else {},
                "states": action.get("States") or [],
            })
    return actions


def load_profile(path):
    """Reads one .streamDeckProfile: which action sits where, with its settings and pictures."""
    with zipfile.ZipFile(path) as archive:
        entries = {i.filename: archive.read(i) for i in archive.infolist() if not i.is_dir()}
    top_name = next(name for name in entries if name.endswith(".sdProfile/manifest.json"))
    top = json.loads(entries[top_name].decode("utf-8-sig"))
    folder = top_name[: -len("manifest.json")] + "Profiles/"
    files = {name[len(folder):]: data for name, data in entries.items() if name.startswith(folder)}
    page_map = {}
    for name, data in files.items():
        page_folder, _, rest = name.partition("/")
        page_id = page_uuid(page_folder)
        if rest != "manifest.json" or not page_id:
            continue
        manifest = json.loads(data.decode("utf-8-sig"))
        page_map[page_id] = {
            "folder": page_folder,
            "name": manifest.get("Name") or "",
            "actions": page_actions(manifest),
        }
    name = top.get("Name") or ""
    return {
        "name": name[len("profiles/"):] if name.startswith("profiles/") else name,
        "model": top["Device"]["Model"],
        "pages": [p.lower() for p in top["Pages"]["Pages"] if p.lower() in page_map],
        "page_map": page_map,
        "files": files,
    }


def load_profiles(bundle):
    profiles = []
    for path in sorted((bundle / "profiles").glob("*.streamDeckProfile")):
        try:
            profiles.append(load_profile(path))
        except (OSError, ValueError, KeyError, StopIteration, zipfile.BadZipFile) as error:
            say(f"Skipping {path.name}: {error!r}")
    return profiles


# --- the Stream Deck app's part -------------------------------------------------------------------


def asset_url(image):
    return image if image.startswith("data:") else "/bundle/" + image.lstrip("/")


def read_json(path):
    try:
        value = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


class Viewer:
    """One open page. The plugin can redraw a key many times a second; the page gets the newest
    picture of each key at a steady pace that a tablet's processor can keep up with."""

    def __init__(self, websocket):
        self.websocket = websocket
        self.waiting = []
        self.redraw = set()


class Host:
    def __init__(self, options, profiles, start):
        self.options = options
        self.bundle = options.bundle
        self.manifest = json.loads((self.bundle / "manifest.json").read_text("utf-8-sig"))
        self.actions = {action["UUID"]: action for action in self.manifest["Actions"]}
        self.profiles = profiles
        self.view = {"profile": start, "page": profiles[start]["pages"][0], "parents": []}
        self.slots = {}
        self.next_context = 0
        self.settings_path = HOME / "settings.json"
        self.edits_path = HOME / "key-edits.json"
        self.settings = read_json(self.settings_path)
        self.edits = read_json(self.edits_path)
        if options.demo:
            self.settings["demo_mode"] = "data"
        self.log = collections.deque(maxlen=LOG_LINES)
        self.viewers = set()
        self.inspectors = {}
        self.plugin = None
        self.plugin_status = "stopped"
        self.plugin_process = None
        self.device = None
        self.game_running = False
        self.game_closings = 0
        self.tablets = 0
        self.apply_edits()
        self.appear()

    # Messages out.

    def send_plugin(self, message):
        if self.plugin:
            self.plugin.send_soon(json.dumps(message))

    def broadcast(self, message):
        text = json.dumps(message)
        for viewer in self.viewers:
            if message["t"] == "snapshot":
                viewer.redraw.clear()
            viewer.waiting.append(text)

    def redraw(self, key):
        for viewer in self.viewers:
            viewer.redraw.add(key)

    def push_log(self, line):
        self.log.append(line)
        self.broadcast({"t": "log", "line": line})

    def send_inspector(self, context, message):
        if context in self.inspectors:
            self.inspectors[context].send_soon(json.dumps(message))

    # The deck.

    @property
    def profile(self):
        return self.profiles[self.view["profile"]]

    @property
    def grid(self):
        return dial_grid(self.profile["model"])

    def deck(self):
        model = self.profile["model"]
        columns, rows, dials, kind = DECKS.get(model, (8, 4, 0, 0))
        number = 0xCBF29CE484222325
        for byte in model.encode():
            number = (number ^ byte) * 0x100000001B3 % (1 << 128)
        return {"id": f"{number:032x}", "model": model, "columns": columns, "rows": rows, "dials": dials, "type": kind}

    def device_info(self):
        deck = self.deck()
        return {
            "name": f"Verse Panel {deck['model']}",
            "size": {"columns": deck["columns"], "rows": deck["rows"]},
            "type": deck["type"],
        }

    def registration_info(self):
        return {
            "application": {"platform": "windows", "version": "6.9.0", "language": "en"},
            "plugin": {
                "uuid": self.manifest.get("UUID") or "com.cloudimperiumgames.stardeck",
                "version": self.manifest.get("Version"),
            },
            "devicePixelRatio": 2,
            "colors": {},
            "devices": [{"id": self.deck()["id"], **self.device_info()}],
        }

    def appear(self):
        self.slots = {}
        page = self.profile["page_map"].get(self.view["page"])
        for action in page["actions"] if page else []:
            key = slot_key(action["controller"], action["column"], action["row"], self.grid)
            self.add_slot(key, action)

    def add_slot(self, key, action):
        self.next_context += 1
        self.slots[key] = {
            "context": f"{self.next_context:032X}",
            "action": action,
            "state": 0,
            "images": {},
            "titles": {},
            "feedback": {},
            "layout": None,
        }
        self.slot_event("willAppear", key)

    def slot_event(self, event, key, **extra):
        """Sends an event about one key to the plugin, if the key is the plugin's."""
        slot = self.slots.get(key)
        if slot and slot["action"]["uuid"] in self.actions:
            self.send_plugin(self.action_event(event, slot, extra))

    def action_event(self, event, slot, extra=None):
        action = slot["action"]
        return {
            "event": event,
            "action": action["uuid"],
            "context": slot["context"],
            "device": self.deck()["id"],
            "payload": {
                "settings": action["settings"],
                "coordinates": {"column": action["column"], "row": action["row"]},
                "controller": action["controller"],
                "state": slot["state"],
                "isInMultiAction": False,
                **(extra or {}),
            },
        }

    def show(self, profile, page, parents):
        for key in self.slots:
            self.slot_event("willDisappear", key)
        self.view = {"profile": profile, "page": page, "parents": parents}
        self.connect_device()
        self.appear()
        self.broadcast(self.snapshot())

    def connect_device(self):
        device = self.deck()["id"]
        if self.device == device:
            return
        if self.device:
            self.send_plugin({"event": "deviceDidDisconnect", "device": self.device})
        self.send_plugin({"event": "deviceDidConnect", "device": device, "deviceInfo": self.device_info()})
        self.device = device

    def key_of(self, context):
        return next((key for key, slot in self.slots.items() if slot["context"] == context), None)

    def slot_json(self, key):
        slot = self.slots[key]
        action = slot["action"]
        known = self.actions.get(action["uuid"])
        page = self.profile["page_map"].get(self.view["page"]) or {"folder": ""}
        state = slot["state"]

        def state_of(states):
            return states[state] if state < len(states) else {}

        placed = state_of(action["states"])
        shipped = state_of((known or {}).get("States") or [])
        if state in slot["images"]:
            image = asset_url(slot["images"][state])
        elif placed.get("Image"):
            image = f"/profile/{self.view['profile']}/{page['folder']}/{placed['Image']}"
        else:
            image = asset_url(shipped["Image"]) if "Image" in shipped else None
        encoder = (known or {}).get("Encoder") or {}
        layout = slot["layout"] or encoder.get("layout") or "$X1"
        title = slot["titles"].get(state, placed.get("Title"))
        return {
            "key": key,
            "context": slot["context"],
            "uuid": action["uuid"],
            "name": (known or {}).get("Name") or action["name"],
            "plugin": known is not None,
            "controller": action["controller"],
            "column": action["column"],
            "row": action["row"],
            "settings": action["settings"],
            "state": state,
            "image": image,
            "title": title if placed.get("ShowTitle", shipped.get("ShowTitle", True)) else None,
            "feedback": slot["feedback"],
            "layout": layout if layout.startswith("$") else asset_url(layout),
            "icon": asset_url(encoder["Icon"]) if "Icon" in encoder else None,
        }

    def game_json(self):
        return {"running": self.game_running, "closings": self.game_closings}

    def snapshot(self):
        page = self.profile["page_map"].get(self.view["page"]) or {}
        return {
            "t": "snapshot",
            "profiles": [
                {
                    "name": profile["name"],
                    "model": profile["model"],
                    "pages": [{"id": p, "name": profile["page_map"][p]["name"]} for p in profile["pages"]],
                }
                for profile in self.profiles
            ],
            "view": {
                "profile": self.view["profile"],
                "page": self.view["page"],
                "folder": len(self.view["parents"]),
                "pageName": page.get("name"),
            },
            "deck": {**self.deck(), "dialGrid": self.grid},
            "actions": [
                {"uuid": a["UUID"], "name": a.get("Name"), "controllers": a.get("Controllers") or ["Keypad"]}
                for a in self.manifest["Actions"]
            ],
            "slots": [self.slot_json(key) for key in self.slots],
            "globals": self.settings,
            "demo": self.options.demo,
            "game": self.game_json(),
            "plugin": self.plugin_status,
            "pluginPath": str(self.options.plugin),
            "info": self.registration_info(),
            "log": list(self.log),
        }

    # Saved settings and key edits.

    def save(self, path, value):
        try:
            path.write_text(json.dumps(value, indent=2), "utf-8")
        except OSError as error:
            self.push_log(f"[verse-panel] cannot save {path}: {error}")

    def settings_changed(self, tell_plugin):
        """Demo mode is not saved: it belongs to how this script was started."""
        self.save(self.settings_path, {k: v for k, v in self.settings.items() if k != "demo_mode"})
        event = {"event": "didReceiveGlobalSettings", "payload": {"settings": self.settings}}
        if tell_plugin:
            self.send_plugin(event)
        for context in self.inspectors:
            self.send_inspector(context, event)
        self.broadcast({"t": "globals", "globals": self.settings})

    def change_key(self, key, settings, from_plugin=False, from_inspector=False):
        slot = self.slots.get(key)
        if not slot or not isinstance(settings, dict):
            return
        slot["action"]["settings"] = settings
        self.record(key, {"uuid": slot["action"]["uuid"], "settings": settings})
        if not from_plugin:
            self.slot_event("didReceiveSettings", key)
        if not from_inspector:
            self.send_inspector(slot["context"], self.action_event("didReceiveSettings", slot))
        self.redraw(key)

    def record(self, key, edit):
        pages = self.edits.setdefault(self.profile["name"], {})
        pages.setdefault(self.view["page"], {})[key] = edit
        self.save(self.edits_path, self.edits)

    def apply_edits(self):
        for profile in self.profiles:
            for page_id, edits in (self.edits.get(profile["name"]) or {}).items():
                page = profile["page_map"].get(page_id)
                for key, edit in edits.items() if page else ():
                    self.place(page, key, edit, dial_grid(profile["model"]))

    @staticmethod
    def place(page, key, edit, grid):
        """Puts an edited action on a page in place of what was there; no edit leaves it empty."""
        place = parse_slot_key(key, grid)
        if not place:
            return None
        page["actions"] = [a for a in page["actions"] if (a["controller"], a["column"], a["row"]) != place]
        if not edit or not edit.get("uuid"):
            return None
        action = {
            "controller": place[0], "column": place[1], "row": place[2],
            "uuid": edit["uuid"], "name": "", "settings": edit.get("settings") or {}, "states": [],
        }
        page["actions"].append(action)
        return action

    def assign(self, key, uuid):
        page = self.profile["page_map"].get(self.view["page"])
        if not page or not parse_slot_key(key, self.grid):
            return
        self.slot_event("willDisappear", key)
        self.slots.pop(key, None)
        edit = {"uuid": uuid, "settings": {}} if uuid else None
        action = self.place(page, key, edit, self.grid)
        if action:
            self.add_slot(key, action)
        self.record(key, edit)
        self.broadcast(self.snapshot())

    def reset_edits(self):
        self.edits = {}
        self.save(self.edits_path, self.edits)
        self.profiles = load_profiles(self.bundle)
        self.show(**self.view)
        self.push_log("[verse-panel] edits cleared; profiles are as the plugin ships them")

    # Messages in.

    def on_plugin(self, message):
        event = message.get("event")
        payload = message.get("payload") or {}
        key = self.key_of(message.get("context"))
        slot = self.slots.get(key)
        if event == "registerPlugin":
            self.plugin_status = "running"
            self.broadcast({"t": "plugin", "status": self.plugin_status})
            self.device = None
            self.connect_device()
            for each in self.slots:
                self.slot_event("willAppear", each)
            if self.game_running:
                self.tell_plugin_about_game()
        elif event == "logMessage":
            self.push_log(payload.get("message") or "")
        elif event == "openUrl":
            self.push_log(f"[verse-panel] the plugin asked to open {payload.get('url')}")
        elif event == "getGlobalSettings":
            self.send_plugin({"event": "didReceiveGlobalSettings", "payload": {"settings": self.settings}})
        elif event == "setGlobalSettings":
            self.settings = payload
            self.settings_changed(tell_plugin=False)
        elif event == "switchToProfile":
            self.switch_profile(payload)
        elif event == "sendToPropertyInspector":
            self.send_inspector(message.get("context"), message)
        elif not slot:
            return
        elif event in ("setImage", "setTitle"):
            field = event[3:].lower()
            values = slot[field + "s"]
            state = payload.get("state")
            state = slot["state"] if state is None else state
            value = payload.get(field)
            if value or (value == "" and field == "title"):
                values[state] = value
            else:
                values.pop(state, None)
            self.redraw(key)
        elif event == "setState":
            slot["state"] = payload.get("state") or 0
            self.redraw(key)
        elif event == "setFeedback":
            slot["feedback"].update(payload)
            self.redraw(key)
        elif event == "setFeedbackLayout":
            slot["layout"] = payload.get("layout")
            slot["feedback"] = {}
            self.redraw(key)
        elif event in ("showOk", "showAlert"):
            self.broadcast({"t": "flash", "key": key, "kind": "ok" if event == "showOk" else "alert"})
        elif event == "setSettings":
            self.change_key(key, payload, from_plugin=True)
        elif event == "getSettings":
            self.slot_event("didReceiveSettings", key)

    def switch_profile(self, payload):
        wanted = payload.get("profile") or ""
        wanted = wanted[len("profiles/"):] if wanted.startswith("profiles/") else wanted
        number = payload.get("page") or 0
        self.push_log(f"[verse-panel] the plugin switched to `{wanted}`, page {number}")
        for index, profile in enumerate(self.profiles):
            if profile["name"] == wanted and profile["pages"]:
                pages = profile["pages"]
                self.show(index, pages[number] if number < len(pages) else pages[0], [])
                return

    def tell_plugin_about_game(self):
        event = "applicationDidLaunch" if self.game_running else "applicationDidTerminate"
        self.send_plugin({"event": event, "payload": {"application": "StarCitizen.exe"}})

    def on_game(self, running):
        self.game_running = running
        self.game_closings += not running
        say("Star Citizen started." if running else "Star Citizen closed.")
        self.tell_plugin_about_game()
        self.broadcast({"t": "game", "game": self.game_json()})

    def on_viewer(self, message):
        kind, key = message.get("t"), message.get("key")
        slot = self.slots.get(key)
        down = message.get("down") is True
        if kind == "key" and slot:
            if slot["action"]["uuid"] in self.actions:
                self.slot_event("keyDown" if down else "keyUp", key)
            elif down:
                self.navigate(slot["action"])
        elif kind == "dial":
            self.slot_event("dialDown" if down else "dialUp", key)
        elif kind == "rotate":
            self.slot_event("dialRotate", key, ticks=int(message.get("ticks") or 0), pressed=message.get("pressed") is True)
        elif kind == "tap":
            place = [int(message.get("x", 100)), int(message.get("y", 50))]
            self.slot_event("touchTap", key, tapPos=place, hold=message.get("hold") is True)
        elif kind == "view":
            index = message.get("profile")
            if isinstance(index, int) and 0 <= index < len(self.profiles):
                profile = self.profiles[index]
                page = message.get("page")
                self.show(index, page if page in profile["page_map"] else profile["pages"][0], [])
        elif kind == "settings":
            self.change_key(key, message.get("settings"))
        elif kind == "assign":
            self.assign(key or "", message.get("uuid") or "")
        elif kind == "globals" and isinstance(message.get("globals"), dict):
            self.settings.update(message["globals"])
            self.settings_changed(tell_plugin=True)
        elif kind == "restart":
            self.restart_plugin()
        elif kind == "reset":
            self.reset_edits()

    def navigate(self, action):
        """The Stream Deck app's own page keys."""
        pages, page = self.profile["pages"], self.view["page"]
        parents = list(self.view["parents"])
        uuid = action["uuid"]
        if uuid in ("com.elgato.streamdeck.page.next", "com.elgato.streamdeck.page.previous"):
            if page not in pages:
                return
            step = 1 if uuid.endswith("next") else -1
            page = pages[(pages.index(page) + step) % len(pages)]
        elif uuid == "com.elgato.streamdeck.profile.openchild":
            child = str(action["settings"].get("ProfileUUID") or "").lower()
            if child not in self.profile["page_map"]:
                return
            parents.append(page)
            page = child
        elif uuid == "com.elgato.streamdeck.profile.backtoparent" and parents:
            page = parents.pop()
        else:
            return
        self.show(self.view["profile"], page, parents)

    def on_inspector(self, context, message):
        """The settings pane of the key editor."""
        event = message.get("event")
        payload = message.get("payload") or {}
        key = self.key_of(context)
        slot = self.slots.get(key)
        if event == "setSettings":
            self.change_key(key, payload, from_inspector=True)
        elif event == "getSettings" and slot:
            self.send_inspector(context, self.action_event("didReceiveSettings", slot))
        elif event == "getGlobalSettings":
            self.send_inspector(context, {"event": "didReceiveGlobalSettings", "payload": {"settings": self.settings}})
        elif event == "setGlobalSettings":
            self.settings = payload
            self.settings_changed(tell_plugin=True)
        elif event == "sendToPlugin" and slot:
            self.send_plugin({
                "event": "sendToPlugin", "action": slot["action"]["uuid"], "context": context, "payload": payload,
            })
        elif event == "logMessage":
            self.push_log(f"[inspector] {payload.get('message')}")

    def inspector_event(self, event, context):
        slot = self.slots.get(self.key_of(context))
        if slot:
            self.send_plugin({
                "event": event, "action": slot["action"]["uuid"], "context": context, "device": self.deck()["id"],
            })

    # The plugin's program.

    def restart_plugin(self):
        if self.plugin_process and self.plugin_process.returncode is None:
            self.plugin_process.kill()

    async def keep_plugin(self):
        while True:
            self.plugin_status = "starting"
            self.broadcast({"t": "plugin", "status": self.plugin_status})
            why = await self.run_plugin()
            self.plugin = None
            self.plugin_status = f"stopped: {why}"
            self.broadcast({"t": "plugin", "status": self.plugin_status})
            say(f"The plugin stopped: {why}. Starting it again in 3 seconds.")
            self.push_log(f"[verse-panel] {why}")
            await asyncio.sleep(3)
            for slot in self.slots.values():
                slot.update(state=0, images={}, titles={}, feedback={}, layout=None)
            self.broadcast(self.snapshot())

    async def run_plugin(self):
        """Starts the plugin, which connects back to this script. Returns why it ended."""
        connected = asyncio.get_running_loop().create_future()

        async def on_connect(reader, writer):
            if connected.done():
                writer.close()
                return
            try:
                _, _, headers = await read_request(reader)
                websocket = WebSocket(reader, writer, 32 << 20)
                await websocket.accept(headers)
            except GONE:
                writer.close()
                return
            if not connected.done():
                connected.set_result(websocket)

        server = await asyncio.start_server(on_connect, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            process = await asyncio.create_subprocess_exec(
                str(self.options.plugin),
                "-port", str(port),
                "-pluginUUID", "VERSEPANELPLUGIN",
                "-registerEvent", "registerPlugin",
                "-info", json.dumps(self.registration_info()),
                cwd=str(self.bundle),
                env={**os.environ, "SC_STREAMDECK_PLUGIN_DIR": str(self.bundle), "SC_STREAMDECK_LOG": self.options.log},
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError as error:
            server.close()
            return f"cannot start {self.options.plugin}: {error}"
        self.plugin_process = process
        ended = asyncio.ensure_future(process.wait())
        try:
            await asyncio.wait({connected, ended}, timeout=15, return_when=asyncio.FIRST_COMPLETED)
            if not connected.done():
                return f"it exited ({process.returncode})" if ended.done() else "it never connected"
            self.plugin = connected.result()
            self.push_log("[verse-panel] plugin connected")
            reading = asyncio.ensure_future(self.read_plugin(self.plugin))
            await asyncio.wait({reading, ended}, return_when=asyncio.FIRST_COMPLETED)
            reading.cancel()
            return "it exited" if ended.done() else "it closed its connection"
        finally:
            server.close()
            if self.plugin:
                self.plugin.close()
            if process.returncode is None:
                process.kill()
            await ended

    async def read_plugin(self, websocket):
        while True:
            try:
                text = await websocket.receive()
            except GONE:
                return
            try:
                self.on_plugin(json.loads(text))
            except (ValueError, TypeError, AttributeError, KeyError) as error:
                self.push_log(f"[verse-panel] could not use a message from the plugin: {error!r}")


# --- the pages -------------------------------------------------------------------------------------


async def read_request(reader):
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
    first, *rest = head.decode("latin-1").split("\r\n")
    words = first.split(" ")
    if len(words) != 3:
        raise Closed("bad request")
    headers = {}
    for line in rest:
        name, colon, value = line.partition(":")
        if colon:
            headers[name.strip().lower()] = value.strip()
    return words[0], urllib.parse.unquote(words[1].split("?")[0]), headers


TYPES = {
    "png": "image/png", "svg": "image/svg+xml", "gif": "image/gif", "jpg": "image/jpeg",
    "jpeg": "image/jpeg", "json": "application/json", "html": "text/html; charset=utf-8",
    "js": "text/javascript", "css": "text/css",
}
STATUS = {
    200: "OK", 204: "No Content", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
    404: "Not Found", 429: "Too Many Requests",
}


def is_home(address):
    """Home network addresses only."""
    ip = ipaddress.ip_address(address.split("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if ip.version == 4:
        homes = ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16")
    else:
        homes = ("::1/128", "fc00::/7", "fe80::/10")
    return any(ip in ipaddress.ip_network(home) for home in homes)


def is_trusted(headers):
    """A web page elsewhere can aim a browser at this PC. Its requests carry its own Origin, or its
    own domain name as Host; this page's carry an address, `localhost` or a plain computer name."""
    host = headers.get("host")
    if not host:
        return False
    name = host.rpartition(":")[0] or host
    try:
        ipaddress.ip_address(name.strip("[]"))
    except ValueError:
        if "." in name and not name.endswith(".local"):
            return False
    return headers.get("origin", f"http://{host}") == f"http://{host}"


def is_inside(path):
    """The path is joined onto a folder, so it must stay a plain relative path on every system."""
    return bool(path) and not any(c in path for c in "\\:\0") and all(
        part not in ("", ".", "..") for part in path.split("/")
    )


class Pairing:
    """A tablet on Wi-Fi types the code shown in this window once, and gets a cookie."""

    def __init__(self, path):
        self.code = f"{secrets.randbelow(1_000_000):06}"
        self.wrong, self.paused_until = 0, 0
        try:
            self.token = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            self.token = None
        if not isinstance(self.token, str) or len(self.token) != 64:
            self.token = secrets.token_hex(32)
            try:
                path.write_text(json.dumps(self.token), "utf-8")
            except OSError as error:
                say(f"Cannot save {path}: {error}. The tablet must be paired again next time.")

    def redeem(self, code):
        if time.monotonic() < self.paused_until:
            return 429
        if hmac.compare_digest(code.encode(), self.code.encode()):
            self.wrong = 0
            return 204
        self.wrong += 1
        if self.wrong >= 5:
            self.wrong, self.paused_until = 0, time.monotonic() + 60
        return 401

    def knows(self, headers):
        for pair in headers.get("cookie", "").split(";"):
            name, _, value = pair.strip().partition("=")
            if name == COOKIE and hmac.compare_digest(value.encode(), self.token.encode()):
                return True
        return False


class Site:
    def __init__(self, host, pairing):
        self.host, self.pairing = host, pairing
        self.reached = False  # whether a device has asked for a page over Wi-Fi

    @staticmethod
    def page(name):
        """Read each time, so that a change to a page shows when it is reloaded."""
        return (HOME / "pages" / f"{name}.html").read_bytes()

    async def serve(self, reader, writer):
        try:
            await self.answer(reader, writer)
            await writer.drain()
        except (*GONE, asyncio.TimeoutError, ValueError):
            pass
        finally:
            writer.close()

    @staticmethod
    def reply(writer, status, body=b"", kind="text/plain", extra=""):
        writer.write(
            f"HTTP/1.1 {status} {STATUS[status]}\r\nContent-Type: {kind}\r\nContent-Length: {len(body)}\r\n"
            f"Cache-Control: no-store\r\nConnection: close\r\n{extra}\r\n".encode() + body
        )

    async def answer(self, reader, writer):
        method, path, headers = await read_request(reader)
        caller = writer.get_extra_info("peername")[0]
        on_this_pc = ipaddress.ip_address(caller.split("%")[0]).is_loopback
        if not is_home(caller) or not is_trusted(headers):
            return self.reply(writer, 403, b"Only devices on your home network can open this page.")
        if not on_this_pc and not self.reached:
            self.reached = True
            paired = self.pairing.knows(headers)
            say("A device reached this PC over Wi-Fi." + ("" if paired else f" Pairing code: {self.pairing.code}"))
        if method == "POST" and path == "/pair":
            return await self.pair(reader, writer, headers)
        if method != "GET":
            return self.reply(writer, 400)
        if not on_this_pc and not self.pairing.knows(headers):
            if path == "/":
                return self.reply(writer, 200, self.page("pair"), TYPES["html"])
            return self.reply(writer, 401)
        if headers.get("upgrade", "").lower() == "websocket":
            if path == "/ws":
                return await self.viewer(reader, writer, headers, on_this_pc)
            if path == "/" and on_this_pc:
                return await self.inspector(reader, writer, headers)
            return self.reply(writer, 403)
        if path == "/":
            return self.reply(writer, 200, self.page("tablet"), TYPES["html"])
        if path == "/edit":
            if on_this_pc:
                return self.reply(writer, 200, self.page("editor"), TYPES["html"])
            return self.reply(writer, 403, b"Open the editor on the gaming PC.")
        body, name = self.find_file(path)
        if body is None:
            return self.reply(writer, 404)
        return self.reply(writer, 200, body, TYPES.get(name.rpartition(".")[2], "application/octet-stream"))

    async def pair(self, reader, writer, headers):
        size = int(headers.get("content-length", "0"))
        if not 0 < size <= 64:
            return self.reply(writer, 400)
        code = (await asyncio.wait_for(reader.readexactly(size), 10)).decode("utf-8", "replace")
        status = self.pairing.redeem(code.strip())
        cookie = ""
        if status == 204:
            say("A tablet was paired.")
            cookie = (
                f"Set-Cookie: {COOKIE}={self.pairing.token}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Strict\r\n"
            )
        return self.reply(writer, status, extra=cookie)

    def find_file(self, path):
        _, area, rest = (path + "//").split("/", 2)
        rest = rest.rstrip("/")
        if area == "profile":
            index, _, name = rest.partition("/")
            if index.isdecimal() and int(index) < len(self.host.profiles):
                return self.host.profiles[int(index)]["files"].get(name), name
        elif area == "bundle" and is_inside(rest):
            for ending in ("", ".png", ".svg", ".gif", ".jpg", "@2x.png"):
                try:
                    return (self.host.bundle / (rest + ending)).read_bytes(), rest + ending
                except OSError:
                    continue
        return None, ""

    async def inspector(self, reader, writer, headers):
        websocket = WebSocket(reader, writer, 4 << 20)
        await websocket.accept(headers)
        context = None
        try:
            while True:
                message = json.loads(await websocket.receive())
                if message.get("event") == "registerPropertyInspector":
                    context = message.get("uuid")
                    self.host.inspectors[context] = websocket
                    self.host.inspector_event("propertyInspectorDidAppear", context)
                elif context:
                    self.host.on_inspector(context, message)
        finally:
            if self.host.inspectors.get(context) is websocket:
                del self.host.inspectors[context]
                self.host.inspector_event("propertyInspectorDidDisappear", context)

    async def viewer(self, reader, writer, headers, on_this_pc):
        websocket = WebSocket(reader, writer, 1 << 20)
        await websocket.accept(headers)
        viewer = Viewer(websocket)
        self.host.viewers.add(viewer)
        viewer.waiting.append(json.dumps(self.host.snapshot()))
        sending = asyncio.ensure_future(self.send_updates(viewer))
        # Keys and dials that are down, so that a tablet that drops off cannot leave one held.
        held = {}
        # The tablet page says so itself: over USB it reaches this PC from this PC's own address.
        is_tablet = False
        try:
            while True:
                # The page sends a beat every 5 seconds; silence means the tablet is gone.
                message = json.loads(await asyncio.wait_for(websocket.receive(), SILENCE_SECONDS))
                kind = message.get("t")
                if kind == "tablet" and not is_tablet:
                    is_tablet = True
                    self.host.tablets += 1
                    browser = "".join(c for c in str(message.get("browser")) if c.isprintable())[:200]
                    say(f"The page is open on the tablet. ({browser})")
                # A tablet may press and turn, and change pages. Editing is for the PC only.
                if not on_this_pc and kind not in ("key", "rotate", "dial", "tap", "view"):
                    continue
                if kind in ("key", "dial"):
                    held.pop((kind, message.get("key")), None)
                    if message.get("down") is True:
                        held[kind, message.get("key")] = message
                self.host.on_viewer(message)
        finally:
            sending.cancel()
            self.host.viewers.discard(viewer)
            for message in held.values():
                self.host.on_viewer({**message, "down": False})
            if is_tablet:
                self.host.tablets -= 1
                if not self.host.tablets:
                    say("The page on the tablet closed or lost its link.")

    async def send_updates(self, viewer):
        try:
            while len(viewer.waiting) < MAX_WAITING:
                waiting, viewer.waiting = viewer.waiting, []
                redraw, viewer.redraw = viewer.redraw, set()
                for text in waiting:
                    await viewer.websocket.send(text)
                for key in redraw:
                    if key in self.host.slots:
                        await viewer.websocket.send(json.dumps({"t": "slot", "slot": self.host.slot_json(key)}))
                await asyncio.sleep(REDRAW_SECONDS)
        except OSError:
            pass
        # Too slow to keep up, or gone: close, so that the page reconnects and gets a fresh picture.
        viewer.websocket.close()


# --- the USB link ------------------------------------------------------------------------------------


async def run_adb(adb, *arguments):
    """Runs one adb command on the one device on USB. Returns None, or what went wrong."""
    try:
        process = await asyncio.create_subprocess_exec(
            str(adb), "-d", *arguments,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
    except OSError as error:
        return str(error)
    try:
        _, errors = await asyncio.wait_for(process.communicate(), 20)
    except asyncio.TimeoutError:
        if process.returncode is None:
            process.kill()
        return "adb did not answer"
    return None if process.returncode == 0 else errors.decode("utf-8", "replace") or "adb failed"


async def keep_usb(adb, port, host, wifi):
    """Google's adb makes `localhost` on the tablet lead to this PC over the cable. This sets the
    link up again each time the tablet is plugged in, and opens the page if it is not open."""
    said = None
    while True:
        error = await run_adb(adb, "reverse", f"tcp:{port}", f"tcp:{port}")
        if error is None:
            now = "Tablet linked over USB."
        elif "unauthorized" in error:
            now = "Tablet found. On its screen, allow USB debugging for this PC."
        elif "more than one" in error:
            now = "More than one Android device is on USB. Unplug the others."
        else:
            now = "Waiting for the tablet on USB."
        new, said = now != said, now
        # On Wi-Fi the cable is optional, so its absence is not worth a line.
        if new and not (wifi and now == "Waiting for the tablet on USB."):
            say(now)
        if error is None and new:
            # An open page reconnects by itself within this time.
            await asyncio.sleep(10)
            # Fully Kiosk Browser loads the page itself; a second browser would cover it.
            if not host.tablets and await run_adb(adb, "shell", "pm", "path", "de.ozerov.fully"):
                page = f"http://localhost:{port}/"
                await run_adb(adb, "shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", page)
        else:
            await asyncio.sleep(4)


# --- noticing the game -----------------------------------------------------------------------------------


def program_names():
    """The file names of all running programs, from the system's own list. Opens no program."""
    if sys.platform != "win32":
        return [path.read_text().strip() for path in pathlib.Path("/proc").glob("[0-9]*/comm") if path.exists()]
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [
            ("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("process", wintypes.DWORD),
            ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
            ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
            ("name", wintypes.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    for step in (kernel.Process32FirstW, kernel.Process32NextW):
        step.argtypes = (wintypes.HANDLE, ctypes.POINTER(Entry))
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot in (None, wintypes.HANDLE(-1).value):
        raise OSError("no list of programs")
    try:
        entry = Entry(size=ctypes.sizeof(Entry))
        names = []
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            names.append(entry.name)
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
        return names
    finally:
        kernel.CloseHandle(snapshot)


async def watch_game(host):
    loop = asyncio.get_running_loop()
    while True:
        try:
            names = await loop.run_in_executor(None, program_names)
        except (OSError, ImportError):
            say("Cannot read the list of running programs, so there will be no unplug reminder.")
            return
        running = any(name.lower() in GAME_PROGRAMS for name in names)
        if running != host.game_running:
            host.on_game(running)
        await asyncio.sleep(5)


# --- start ---------------------------------------------------------------------------------------------------


def home_addresses():
    """This PC's addresses on home networks, the likeliest first. A VPN or a virtual machine program
    can add others, so there may be several."""
    found = []
    # Asks the system which address it would use. Connecting a UDP socket sends nothing.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
            found.append(probe.getsockname()[0])
        except OSError:
            pass
    try:
        found += socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    return [a for a in dict.fromkeys(found) if is_home(a) and not a.startswith(("127.", "169.254."))]


def show_wifi(addresses, port, code):
    if not addresses:
        say("  Wi-Fi: this PC is not on a home network. Connect it to your router, then start this again.\n")
        return
    say("  ON THE TABLET, on the same home network as this PC:")
    say(f"    1. Open Chrome and go to   http://{addresses[0]}:{port}")
    if addresses[1:]:
        say("       If that does not open:  " + "  or  ".join(f"http://{a}:{port}" for a in addresses[1:]))
    say(f"    2. If it asks for a code:  {code}\n")
    say("  If Windows asks about Python and networks, allow it on private networks.\n")


async def help_wifi(site):
    """A blocked connection never arrives, so all this can notice is that nobody came."""
    await asyncio.sleep(WIFI_HELP_SECONDS)
    if not site.reached:
        say(
            "No tablet has reached this PC over Wi-Fi yet. If the page does not open on the tablet:\n"
            "  - Put the tablet on the same network as this PC, not a guest network.\n"
            "  - In Windows Settings > Network & internet, open this PC's connection and choose Private network.\n"
            "  - In Windows Security > Firewall & network protection > Allow an app through firewall,\n"
            "    choose Change settings and tick the Python entry and its Private box. The program is:\n"
            f"    {sys.executable}"
        )


def read_options():
    parser = argparse.ArgumentParser(prog="verse_panel.py", description="Shows StarDeck keys on a tablet.")
    parser.add_argument("--demo", action="store_true", help="show made-up data; nothing is sent to the game")
    parser.add_argument("--wifi", action="store_true", help="also allow the home network, with a pairing code")
    parser.add_argument("--port", type=int, default=8420)
    parser.add_argument("--profile", default="StarDeck Plus XL")
    parser.add_argument("--bundle", type=pathlib.Path, default=HOME / BUNDLE_NAME, help="the plugin's folder")
    parser.add_argument("--plugin", type=pathlib.Path, help="the plugin's program")
    parser.add_argument("--adb", type=pathlib.Path)
    parser.add_argument("--log", default="info", choices=("debug", "info", "warn"))
    options = parser.parse_args()
    ending = ".exe" if sys.platform == "win32" else ""
    options.plugin = options.plugin or options.bundle / f"sc-streamdeck{ending}"
    if not options.adb:
        adb = HOME / "platform-tools" / f"adb{ending}"
        options.adb = adb if adb.is_file() else None
    return options


async def main(options):
    if not (options.bundle / "manifest.json").is_file():
        stop(f"The plugin folder is missing: {options.bundle}\nExtract the whole zip file, then start again from there.")
    if not options.plugin.is_file():
        stop(
            f"The StarDeck program is missing: {options.plugin}\n"
            "If Microsoft Defender removed it, leave it there and say so in the project chat."
        )
    profiles = [profile for profile in load_profiles(options.bundle) if profile["pages"]]
    names = [profile["name"] for profile in profiles]
    if options.profile not in names:
        stop(f'There is no profile "{options.profile}". Choose one of: {", ".join(names)}')
    host = Host(options, profiles, names.index(options.profile))
    pairing = Pairing(HOME / "paired.json")
    site = Site(host, pairing)
    try:
        server = await asyncio.start_server(site.serve, "0.0.0.0" if options.wifi else "127.0.0.1", options.port)
    except OSError as error:
        stop(f"Cannot use port {options.port}: {error}\nVerse Panel may already be running, perhaps as the demo.")

    say("Verse Panel (unofficial). Leave this window open while you play.\n")
    addresses = home_addresses() if options.wifi else []
    if options.wifi:
        show_wifi(addresses, options.port, pairing.code)
    elif options.adb:
        say(f"  USB: plug the tablet in. The page opens at http://localhost:{options.port}")
    else:
        say("  USB needs Google's platform-tools folder next to this script. See READ ME FIRST.txt.")
    say(f"  To change keys, on this PC open http://localhost:{options.port}/edit\n")
    say("Showing DEMO data. Key presses are not sent to the game.\n" if options.demo else "Showing LIVE game data.\n")

    jobs = [host.keep_plugin(), watch_game(host), server.serve_forever()]
    if options.adb:
        jobs.append(keep_usb(options.adb, options.port, host, options.wifi))
    if addresses:
        jobs.append(help_wifi(site))
    try:
        await asyncio.gather(*jobs)
    finally:
        host.restart_plugin()


if __name__ == "__main__":
    if sys.version_info < (3, 9):
        stop("Verse Panel needs Python 3.9 or later.")
    threading.Thread(target=_print_lines, daemon=True).start()
    try:
        asyncio.run(main(read_options()))
    except KeyboardInterrupt:
        pass
