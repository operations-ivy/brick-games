"""The saves service (`python -m brick_games saves`): the referee and the API
the agents and the page use, behind games.brick.nozdormu.cloud/api/saves.

    GET  /api/saves                     every game with saves: its current version,
                                        each device's, and whether there's a conflict;
                                        `states`: the same for state slot 10 (with its core)
    GET  /api/saves/config?device=      that device's save folders (saves.yaml)
    GET  /api/saves/agent.py            the agent (saves_agent.py), for brick9000's timer
    GET  /api/saves/<game>              a game's state: versions, devices, conflict, log,
                                        and `about`: what's in each version (save_decode)
    GET  /api/saves/<game>/<sha>        one version's bytes
    POST /api/saves/<game>/upload?device=&name=&mtime=&parent=
                                        a device's save (the body): stored by its hash,
                                        then an "uploaded" event; answers the new state
    POST /api/saves/<game>/keep         {"sha": ...}: the user's pick in a conflict
    POST /api/saves/seen?device=        an agent's run finished (its last-sync time)
    GET  /health /metrics

Playlists (playlists.py), behind games.brick.nozdormu.cloud/api/playlists:

    GET  /api/playlists                 every playlist: its games' or playlists' ids, the mixes it's in
    POST /api/playlists                 {"name", "kind": "system", "system"} or {"name", "kind": "mix"}
    GET  /api/playlists/<id>            one playlist
    GET  /api/playlists/<id>/flat       it flattened: {"systems": {system: {game_id: {...}}}, "missing"}
    POST /api/playlists/<id>/games      {"add": [game ids], "remove": [...]}: a system playlist's games
    POST /api/playlists/<id>/children   {"add": [playlist ids], "remove": [...]}: a mix's playlists
    POST /api/playlists/<id>/rename     {"name"}
    POST /api/playlists/<id>/delete     refused (409) while a mix or a device holds it

Handhelds (brick-games#43; saves.yaml's devices with `rom_folders`):

    GET  /api/playlists/devices                    each one's playlist and last load
    POST /api/playlists/devices/<device>           {"playlist": <id> or null}: what it should hold
    GET  /api/playlists/devices/<device>/loads     its loads and dry runs, newest first
    POST /api/playlists/devices/<device>/loads     a load's report, from playlist_sync.py

Each of a game's calls takes `track=slot10` for its state slot 10 (an upload
also `core=`, the core that made it); without it, the in-game save.

LAN only, like the page. Games come from the catalog the scan writes (DATA,
read-only); saves live in the library (LIBRARY, read-write; saves.py), and
so do the playlists (LIBRARY/playlists, SQLite).
"""

from __future__ import annotations

import functools
import json
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import brick_observe
import yaml
from brick_observe import metrics as observe_metrics
from prometheus_client import Counter, Gauge, Histogram

from . import playlists, save_decode, saves

log = brick_observe.get_logger(__name__)
CONFIG_FILE = Path(__file__).with_name("saves.yaml")
AGENT_FILE = Path(__file__).with_name("saves_agent.py")
PLAYLIST = re.compile(r"^/api/playlists/(?P<id>[0-9]{1,9})(?:/(?P<what>flat|games|children|rename|delete))?$")
DEVICE = re.compile(r"^/api/playlists/devices/(?P<device>[a-z0-9_-]{1,40})(?:/(?P<what>loads))?$")
LOAD_RESULTS = ("ok", "partial", "failed")  # a load's outcome: all done, some files failed, stopped
LOAD_COUNTS = ("copied", "deleted", "failed", "unknown", "bytes_copied", "bytes_deleted",
               "games_listed", "games_on_device", "games_missing")
MAX_PLAYLIST_EDIT = 2**20  # bytes of JSON: a system's every game id is well under this
SNAPSHOT_EVERY = 3600  # seconds between checks for the day's playlists snapshot
GAME = re.compile(r"^/api/saves/(?P<game>[0-9a-f]{16})(?:/(?P<what>upload|keep|[0-9a-f]{64}))?$")
MAX_SAVE = 8 * 2**20  # bytes: the biggest battery saves and cards are well under this
MAX_STATE = 32 * 2**20  # a state is the core's whole machine: PlayStation and N64 ones run to megabytes
EVENTS = Counter("games_saves_events_total", "Save events, by type and the referee's outcome", ["type", "outcome"])
CONFLICTS = Gauge("games_saves_conflicts", "Games whose saves wait for the user's pick")
GAMES = Gauge("games_saves_games", "Games with at least one synced save")
PLAYLISTS = Gauge("games_playlists", "Playlists, by kind (system or mix)", ["kind"])
PLAYLIST_GAMES = Gauge("games_playlist_games", "Games held by system playlists, counted once per playlist")
PLAYLIST_LINKS = Gauge("games_playlist_links", "Playlists held by mixes, counted once per mix")
PLAYLIST_DB = Gauge("games_playlist_db_bytes", "The playlists database's size")
PLAYLIST_EDITS = Counter("games_playlist_edits_total", "Playlist edits, by action and result "
                         "(ok, invalid, refused, missing)", ["action", "result"])
PLAYLIST_ITEMS = Counter("games_playlist_items_total", "Games and playlists asked to be added to or removed "
                         "from playlists, in edits that went through", ["what", "change"])
PLAYLIST_FLATTENS = Histogram("games_playlist_flatten_seconds", "How long flattening a playlist takes")
PLAYLIST_FLAT_GAMES = Counter("games_playlist_flattened_games_total", "Games in flattened playlists, by whether "
                              "the catalog still has them", ["result"])
PLAYLIST_SNAPSHOTS = Counter("games_playlist_snapshots_total", "Daily playlist snapshot checks, by result "
                             "(made, exists, error)", ["result"])
PLAYLIST_LAST_SNAPSHOT = Gauge("games_playlist_last_snapshot_timestamp_seconds", "When the newest playlist "
                               "snapshot was written")
DEVICE_ASSIGNED = Gauge("games_playlist_device_assigned", "Whether a handheld has a playlist to hold", ["device"])
DEVICE_LOADS = Counter("games_playlist_device_loads_total", "Playlist loads onto a handheld, by mode "
                       "(apply, dry_run) and result (ok, partial, failed)", ["device", "mode", "result"])
DEVICE_FILES = Counter("games_playlist_device_files_total", "Files a load copied, deleted or failed on",
                       ["device", "action"])
DEVICE_BYTES = Counter("games_playlist_device_bytes_total", "Bytes a load copied or deleted", ["device", "action"])
DEVICE_LAST_LOAD = Gauge("games_playlist_device_last_load_timestamp_seconds", "When a playlist was last "
                         "loaded onto a handheld (not dry runs)", ["device"])
DEVICE_GAMES = Gauge("games_playlist_device_games", "After the last load: the playlist's games (listed), "
                     "those on the device, and those that aren't (missing)", ["device", "state"])
DEVICE_UNKNOWN = Gauge("games_playlist_device_unknown_files", "Files in a handheld's ROM folders the last "
                       "load couldn't tie to a game, and so kept", ["device"])
PLAYLIST_SNAPSHOT_BYTES = Gauge("games_playlist_snapshot_bytes", "The newest playlist snapshot's size")
LAST_SYNC = Gauge("games_saves_last_sync_timestamp_seconds", "When each device's agent last finished", ["device"])


UNKNOWN = {"blank": False, "summary": ""}


@functools.lru_cache(maxsize=1024)  # a version never changes: its file is named by its hash
def _is_plain_int(value: object) -> bool:
    return type(value) is int  # bool is an int subclass; reject it as an id or count


def _describe(system: str, title: str, path: Path) -> dict:
    return save_decode.describe({"system": system, "title": title}, path.read_bytes())


def about(system: str, title: str, path: Path) -> dict:
    """What's in one version (save_decode). Shared by every caller: read only.
    A file that isn't there (yet) is never cached."""
    try:
        return _describe(system, title, path)
    except OSError:
        return UNKNOWN


class Catalog:
    """The scan's catalog.json, by game id, re-read when it changes."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._key: tuple[int, int] | None = None
        self._games: dict[str, dict] = {}
        self._lock = threading.Lock()

    def games(self) -> dict[str, dict]:
        with self._lock:
            try:
                st = self.path.stat()
            except FileNotFoundError:  # no scan yet: no games
                return self._games
            if (st.st_ino, st.st_mtime_ns) != self._key:
                self._games = {g["id"]: g for g in json.loads(self.path.read_text())["games"]}
                self._key = (st.st_ino, st.st_mtime_ns)
            return self._games


class Service:
    """The referee, the store and the devices' settings, shared by the
    request threads. last_sync is written one key at a time (atomic in
    CPython), so it needs no lock."""

    def __init__(self, data: Path, lib: Path, events: saves.EventLog) -> None:
        self.catalog = Catalog(data / "catalog.json")
        self.store = saves.Store(lib)
        self.events = events
        self.referee = saves.Referee(self.store, self.catalog.games)
        self.config = yaml.safe_load(CONFIG_FILE.read_text())["devices"]
        self.playlists = playlists.Store(lib)
        self.stop = threading.Event()
        self.last_sync: dict[str, float] = {}

    def start(self) -> None:
        def handle(event: dict) -> None:
            EVENTS.labels(event["type"], self.referee.handle(event)).inc()
            self.gauges()

        threading.Thread(target=self.events.run, args=(handle, self.stop), daemon=True, name="referee").start()
        threading.Thread(target=self.snapshots, daemon=True, name="playlist-snapshots").start()
        self.gauges()
        self.playlist_gauges()

    def snapshots(self) -> None:
        """The playlists' daily consistent copy, for the nightly cold copy
        (playlists.py). A failure is logged and tried again next hour."""
        while not self.stop.is_set():
            try:
                made = self.playlists.snapshot()
            except Exception as error:  # noqa: BLE001 - a snapshot never stops the service
                PLAYLIST_SNAPSHOTS.labels("error").inc()
                log.warning("playlists snapshot failed", error=repr(error), exc_info=True)
            else:
                PLAYLIST_SNAPSHOTS.labels("made" if made else "exists").inc()
                if made:
                    log.info("playlists snapshot", path=str(made))
                if newest := self.playlists.newest_snapshot():
                    stat = newest.stat()
                    PLAYLIST_LAST_SNAPSHOT.set(stat.st_mtime)
                    PLAYLIST_SNAPSHOT_BYTES.set(stat.st_size)
            self.stop.wait(SNAPSHOT_EVERY)

    def playlist_gauges(self) -> None:
        every = self.playlists.all()
        kinds = [playlist["kind"] for playlist in every]
        for kind in (playlists.SYSTEM, playlists.MIX):
            PLAYLISTS.labels(kind).set(kinds.count(kind))
        PLAYLIST_GAMES.set(sum(len(playlist["games"]) for playlist in every))
        PLAYLIST_LINKS.set(sum(len(playlist["children"]) for playlist in every))
        PLAYLIST_DB.set(self.playlists.path.stat().st_size)
        devices = self.playlists.devices()
        for device in self.handhelds():
            DEVICE_ASSIGNED.labels(device).set(1 if devices.get(device, {}).get("playlist") else 0)

    def handhelds(self) -> dict[str, dict]:
        """The devices a playlist can be loaded onto: saves.yaml's with ROM folders."""
        return {device: cfg for device, cfg in self.config.items() if cfg.get("rom_folders")}

    def record_load(self, device: str, report: dict) -> dict:
        """A load's report, kept and counted. A dry run changes no counters
        but the loads': nothing moved."""
        mode = "apply" if report["applied"] else "dry_run"
        DEVICE_LOADS.labels(device, mode, report["result"]).inc()
        counts = report["counts"]
        if report["applied"]:
            for action in ("copied", "deleted", "failed"):
                DEVICE_FILES.labels(device, action).inc(counts[action])
            DEVICE_BYTES.labels(device, "copied").inc(counts["bytes_copied"])
            DEVICE_BYTES.labels(device, "deleted").inc(counts["bytes_deleted"])
            DEVICE_LAST_LOAD.labels(device).set(time.time())
            for state in ("listed", "on_device", "missing"):
                DEVICE_GAMES.labels(device, state).set(counts[f"games_{state}"])
            DEVICE_UNKNOWN.labels(device).set(counts["unknown"])
        log.info("playlist load", device=device, mode=mode, result=report["result"], **counts)
        return self.playlists.record_load(device, report["playlist"], report["applied"], report["result"], report)

    def flatten(self, playlist_id: int) -> dict:
        with PLAYLIST_FLATTENS.time():
            flat = self.playlists.flatten(playlist_id, self.catalog.games())
        PLAYLIST_FLAT_GAMES.labels("found").inc(flat["games"])
        PLAYLIST_FLAT_GAMES.labels("missing").inc(len(flat["missing"]))
        return flat

    def gauges(self) -> None:
        states = self.store.states()
        GAMES.set(len(states))
        CONFLICTS.set(sum(1 for s in states + self.store.states(saves.SLOT10) if s["conflict"]))

    def state(self, game: dict, track: str = saves.SAVE) -> dict:
        """A game's state, with what's in each version."""
        state = self.store.load(game, track)
        if track == saves.SLOT10:  # a core's snapshot: nothing to read in it but which core
            state["about"] = {sha: {"blank": False, "summary": f"state, {v.get('core') or 'core unknown'}"}
                              for sha, v in state["versions"].items()}
        else:
            state["about"] = {sha: about(game["system"], game["title"], self.store.blob_path(game, sha))
                              for sha in state["versions"]}
        return state

    def emit(self, game: dict, event: dict, track: str = saves.SAVE) -> dict:
        event |= {"id": uuid.uuid4().hex, "game": game["id"], "at": time.time()}
        if track != saves.SAVE:
            event["track"] = track
        self.events.produce(game["id"], event)
        self.referee.wait(event["id"])
        return self.state(game, track)


class BadRequest(ValueError):
    """A request the service can't take: answered 400 with its message."""


class Handler(BaseHTTPRequestHandler):
    service: Service
    protocol_version = "HTTP/1.1"
    timeout = 60

    def log_message(self, *args: object) -> None:
        pass  # requests are counted in /metrics and logged by what they do, not one line each

    def _send(self, status: int, body: bytes, kind: str = "application/json",
              headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj: object) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False).encode())

    def _request(self) -> tuple[str, dict[str, str]]:
        url = urlsplit(self.path)
        return url.path, {k: v[0] for k, v in parse_qs(url.query).items()}

    def _game(self, game_id: str) -> dict:
        game = self.service.catalog.games().get(game_id)
        if game is None:
            raise LookupError("no such game in the catalog")
        return game

    def _device(self, q: dict[str, str]) -> str:
        device = q.get("device", "")
        if device not in self.service.config:
            raise LookupError("unknown device")
        return device

    def _body(self, limit: int = MAX_SAVE) -> bytes:
        """The request's body, refused before it's read when it's over limit."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise BadRequest("a bad Content-Length") from None
        if not 0 <= length <= limit:
            raise BadRequest(f"a body of 0 to {limit} bytes")
        return self.rfile.read(length)

    @staticmethod
    def _track(q: dict[str, str]) -> str:
        track = q.get("track") or saves.SAVE
        if track not in saves.TRACK_FILES:
            raise BadRequest(f"track is {' or '.join(saves.TRACK_FILES)}")
        return track

    def do_GET(self) -> None:
        path, q = self._request()
        self._dispatch(lambda: self._get(path, q))

    def do_POST(self) -> None:
        path, q = self._request()
        self._dispatch(lambda: self._post(path, q))

    def _dispatch(self, route) -> None:
        try:
            route()
        except (BadRequest, playlists.Invalid) as error:
            self._json(400, {"error": str(error)})
        except playlists.Refused as error:
            self._json(409, {"error": str(error)})
        except LookupError as error:
            self._json(404, {"error": str(error).strip("'")})

    def _get(self, path: str, q: dict[str, str]) -> None:
        if path in ("/health", "/ready"):
            self._send(200, b"ok", "text/plain")
        elif path == "/metrics":
            body, kind = observe_metrics.exposition()
            self._send(200, body, kind)
        elif path == "/api/saves":
            self._json(200, self._summary())
        elif path == "/api/playlists":
            self._json(200, {"playlists": self.service.playlists.all()})
        elif path == "/api/playlists/devices":
            self._json(200, {"devices": self._handhelds()})
        elif (route := DEVICE.match(path)) and route["what"] == "loads":
            self._json(200, {"loads": self.service.playlists.loads(self._handheld(route["device"]))})
        elif (route := PLAYLIST.match(path)) and route["what"] in (None, "flat"):
            self._json(200, self._playlist_get(route))
        elif path == "/api/saves/config":
            self._json(200, self.service.config[self._device(q)])
        elif path == "/api/saves/agent.py":
            self._send(200, AGENT_FILE.read_bytes(), "text/x-python; charset=utf-8")
        elif (m := GAME.match(path)) and m["what"] is None:
            self._json(200, self.service.state(self._game(m["game"]), self._track(q)))
        elif m and len(m["what"]) == 64:
            self._blob(self._game(m["game"]), m["what"], self._track(q))
        else:
            raise LookupError("not found")

    def _summary(self) -> dict:
        def entry(s: dict) -> dict:
            head = s["versions"].get(s["head"] or "", {})
            return {"game": s["game"], "system": s["system"], "title": s["title"], "head": s["head"],
                    "conflict": bool(s["conflict"]), "core": head.get("core"),
                    "devices": {d: v["sha"] == s["head"] for d, v in s["devices"].items()}}

        # states apart from games: an agent from before slot 10 must never take a state for a save
        return {"games": [entry(s) for s in self.service.store.states()],
                "states": [entry(s) for s in self.service.store.states(saves.SLOT10)],
                "last_sync": self.service.last_sync,
                "devices": {k: v["name"] for k, v in self.service.config.items()}}

    def _blob(self, game: dict, sha: str, track: str) -> None:
        path = self.service.store.blob_path(game, sha, track)
        if not path.is_file():
            raise LookupError("no such version")
        names = self.service.store.load(game, track)["versions"].get(sha, {}).get("names", {})
        name = next(iter(names.values()), path.name)
        self._send(200, path.read_bytes(), "application/octet-stream",
                   {"Content-Disposition": f'attachment; filename="{name}"'})

    def _post(self, path: str, q: dict[str, str]) -> None:
        if path == "/api/playlists" or path.startswith("/api/playlists/"):
            self._json(200, self._counted_playlist_post(path))
            return
        body = self._body(MAX_STATE if self._track(q) == saves.SLOT10 else MAX_SAVE)
        if path == "/api/saves/seen":
            device = self._device(q)
            self.service.last_sync[device] = time.time()
            LAST_SYNC.labels(device).set(self.service.last_sync[device])
            self._json(200, {"ok": True})
            return
        m = GAME.match(path)
        if not m or m["what"] not in ("upload", "keep"):
            raise LookupError("not found")
        game, track = self._game(m["game"]), self._track(q)
        if m["what"] == "keep":
            self._json(200, self._keep(game, track, body))
        else:
            self._json(200, self._upload(game, track, self._device(q), body, q))

    @staticmethod
    def _edit(body: bytes) -> dict:
        try:
            edit = json.loads(body or b"{}")
        except ValueError:
            raise BadRequest("send JSON") from None
        if not isinstance(edit, dict):
            raise BadRequest("send a JSON object")
        return edit

    @staticmethod
    def _game_ids(edit: dict, key: str) -> list[str]:
        ids = edit.get(key, [])
        if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
            raise BadRequest(f"{key} is a list of game ids")
        return ids

    @staticmethod
    def _playlist_ids(edit: dict, key: str) -> list[int]:
        ids = edit.get(key, [])
        # bool is an int to isinstance: true isn't playlist 1
        if not isinstance(ids, list) or not all(_is_plain_int(item) for item in ids):
            raise BadRequest(f"{key} is a list of playlist ids")
        return ids

    def _handheld(self, device: str) -> str:
        if device not in self.service.handhelds():
            raise LookupError("no such handheld: saves.yaml's devices with rom_folders")
        return device

    def _handhelds(self) -> dict[str, dict]:
        held = self.service.playlists.devices()
        empty = {"playlist": None, "assigned": None, "last_load": None}
        return {device: {"name": cfg["name"], **held.get(device, empty)}
                for device, cfg in self.service.handhelds().items()}

    @staticmethod
    def _load_report(edit: dict) -> dict:
        """A load's report, checked: playlist_sync.py's summary and the lists
        of what it did (kept for the page)."""
        counts = edit.get("counts")
        if not isinstance(counts, dict) or not all(
                _is_plain_int(counts.get(name)) and counts[name] >= 0 for name in LOAD_COUNTS):
            raise BadRequest(f"counts needs {', '.join(LOAD_COUNTS)}: whole numbers")
        if edit.get("result") not in LOAD_RESULTS or not isinstance(edit.get("applied"), bool):
            raise BadRequest(f"result is {' or '.join(LOAD_RESULTS)}, applied true or false")
        playlist = edit.get("playlist")
        if playlist is not None and not _is_plain_int(playlist):
            raise BadRequest("playlist is a playlist id or null")
        lists = {name: edit.get(name, []) for name in ("copied_games", "deleted_games", "failures", "unknown_files")}
        if not all(isinstance(items, list) and all(isinstance(item, str) for item in items) for items in lists.values()):
            raise BadRequest("copied_games, deleted_games, failures and unknown_files are lists of text")
        return {"playlist": playlist, "applied": edit["applied"], "result": edit["result"],
                "counts": {name: counts[name] for name in LOAD_COUNTS}, **lists}

    def _playlist_get(self, route: re.Match) -> dict:
        playlist_id = int(route["id"])
        if route["what"] == "flat":
            return self.service.flatten(playlist_id)
        return self.service.playlists.get(playlist_id)

    @staticmethod
    def _outcome(error: Exception) -> str:
        """An edit's result for games_playlist_edits_total."""
        if isinstance(error, playlists.Refused):
            return "refused"
        return "missing" if isinstance(error, LookupError) else "invalid"

    def _counted_playlist_post(self, path: str) -> dict:
        """A playlist edit, counted by action and result (games_playlist_edits_total)."""
        route = PLAYLIST.match(path)
        if device_route := DEVICE.match(path):
            action = "load" if device_route["what"] else "assign"
        else:
            action = "create" if path == "/api/playlists" else (route and route["what"]) or "unknown"
        try:
            edit = self._edit(self._body(MAX_PLAYLIST_EDIT))
            answer = self._playlist_post(path, route, edit)
        except (BadRequest, playlists.Invalid, playlists.Refused, LookupError) as error:
            PLAYLIST_EDITS.labels(action, self._outcome(error)).inc()
            raise
        PLAYLIST_EDITS.labels(action, "ok").inc()
        if action in ("games", "children"):
            for change in ("add", "remove"):
                PLAYLIST_ITEMS.labels(action, change).inc(len(edit.get(change, [])))
        self.service.playlist_gauges()
        log.info("playlist edited", action=action, playlist=answer.get("id", answer.get("deleted")))
        return answer

    def _playlist_post(self, path: str, route: re.Match | None, edit: dict) -> dict:
        store = self.service.playlists
        if path == "/api/playlists":
            system = edit.get("system")
            if edit.get("kind") == playlists.SYSTEM and system not in self._systems():
                raise BadRequest("no such system in the catalog")
            return store.create(edit.get("name"), edit.get("kind"), system)
        if device_route := DEVICE.match(path):
            handheld = self._handheld(device_route["device"])
            if device_route["what"] == "loads":
                return self.service.record_load(handheld, self._load_report(edit))
            if "playlist" not in edit or (edit["playlist"] is not None and not _is_plain_int(edit["playlist"])):
                raise BadRequest('send {"playlist": <id>} or {"playlist": null}')
            store.assign(handheld, edit["playlist"])
            return self._handhelds()[handheld]
        if not route or route["what"] in (None, "flat"):
            raise LookupError("not found")
        playlist_id = int(route["id"])
        match route["what"]:
            case "rename":
                return store.rename(playlist_id, edit.get("name"))
            case "delete":
                store.delete(playlist_id)
                return {"deleted": playlist_id}
            case "games":
                games = self.service.catalog.games()
                return store.edit_games(playlist_id, self._game_ids(edit, "add"), self._game_ids(edit, "remove"),
                                        lambda game_id: games.get(game_id, {}).get("system"))
            case _:
                return store.edit_children(playlist_id, self._playlist_ids(edit, "add"),
                                           self._playlist_ids(edit, "remove"))

    def _systems(self) -> set[str]:
        return {game["system"] for game in self.service.catalog.games().values()}

    def _keep(self, game: dict, track: str, body: bytes) -> dict:
        try:
            sha = json.loads(body)["sha"]
        except (ValueError, KeyError, TypeError):
            raise BadRequest('send {"sha": "<the version to keep>"}') from None
        if sha not in self.service.store.load(game, track)["versions"]:
            raise LookupError("no such version")
        return self.service.emit(game, {"type": "kept", "sha": sha}, track)

    def _upload(self, game: dict, track: str, device: str, body: bytes, q: dict[str, str]) -> dict:
        if not body:
            raise BadRequest("an empty save")
        event = {"type": "uploaded", "device": device, "name": q.get("name", ""), "size": len(body)}
        if track == saves.SLOT10:
            if not q.get("core"):
                raise BadRequest("a state needs core=: the core that made it")
            event["core"] = q["core"]
        else:
            if saves.kind_of(game["system"]) == "ps1" and len(body) != saves.PS1_CARD:
                raise BadRequest(f"a PlayStation card is {saves.PS1_CARD} bytes, this is {len(body)}")
            # nothing saved in it (an emulator's fresh file): never over a real save (#32)
            event["blank"] = bool(save_decode.describe(game, body)["blank"])
            head = self.service.store.load(game)["head"]
            if head:  # whether the current one is blank, for versions stored before the flag
                current = self.service.store.blob_path(game, head)
                event["head_blank"] = about(game["system"], game["title"], current)["blank"]
        try:
            event["mtime"] = float(q["mtime"]) if q.get("mtime") else None
        except ValueError:
            raise BadRequest("mtime is seconds since 1970") from None
        event |= {"sha": self.service.store.put_blob(game, body, track), "parent": q.get("parent") or None}
        return self.service.emit(game, event, track)


def serve(data: Path, lib: Path, port: int, kafka: str | None) -> None:
    events: saves.EventLog = saves.KafkaLog(kafka) if kafka else saves.MemoryLog()
    service = Service(data, lib, events)
    service.start()
    class SavesHandler(Handler):
        pass

    SavesHandler.service = service
    log.info("serving saves", port=port, library=str(lib), kafka=kafka or "in memory")
    ThreadingHTTPServer(("", port), SavesHandler).serve_forever()

