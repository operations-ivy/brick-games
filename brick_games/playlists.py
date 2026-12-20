"""Playlists of games for the handhelds (the user, 2026-12-19), kept in SQLite
in the library: LIBRARY/playlists/playlists.db.

Two kinds:

- a **system playlist** holds games of one system, by their catalog id;
- a **mix** holds other playlists: system playlists (any number of the same
  system) and other mixes, nested as deep as wanted, never itself.

`flatten` resolves any playlist to a dictionary of dictionaries,
`{system: {game_id: {...}}}`: each game once, however many of the playlists
under it hold it, with `from` naming those playlists.

The library is copied nightly to bricktop's ssd1 (`extra-cold-copy`, 02:15),
and a copy of a database taken mid-write can be torn, so `snapshot` writes a
consistent copy each day (`VACUUM INTO`) beside it, `snapshots/`, keeping
SNAPSHOTS of them. The cold copy then always holds whole ones.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path

FOLDER = "playlists"
DB_FILE = "playlists.db"
SNAPSHOTS = 30
SYSTEM, MIX = "system", "mix"
MAX_NAME = 80
LOADS_KEPT = 50  # per device: the history of loads the page shows

SCHEMA = """
CREATE TABLE IF NOT EXISTS playlist (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    kind TEXT NOT NULL CHECK (kind IN ('system', 'mix')),
    system TEXT,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    CHECK ((kind = 'system') = (system IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS playlist_game (
    playlist INTEGER NOT NULL REFERENCES playlist(id) ON DELETE CASCADE,
    game TEXT NOT NULL,
    added REAL NOT NULL,
    PRIMARY KEY (playlist, game)
);
CREATE TABLE IF NOT EXISTS playlist_child (
    parent INTEGER NOT NULL REFERENCES playlist(id) ON DELETE CASCADE,
    child INTEGER NOT NULL REFERENCES playlist(id),
    added REAL NOT NULL,
    PRIMARY KEY (parent, child),
    CHECK (parent != child)
);
CREATE INDEX IF NOT EXISTS playlist_child_by_child ON playlist_child (child);
-- Which playlist each handheld holds (brick-games#43): its games are the only
-- games on the device once it's loaded (playlist_sync.py).
CREATE TABLE IF NOT EXISTS device_playlist (
    device TEXT PRIMARY KEY,
    playlist INTEGER NOT NULL REFERENCES playlist(id),
    assigned REAL NOT NULL
);
-- What each load (or dry run) did, as the tool reported it.
CREATE TABLE IF NOT EXISTS device_load (
    id INTEGER PRIMARY KEY,
    device TEXT NOT NULL,
    playlist INTEGER,
    at REAL NOT NULL,
    applied INTEGER NOT NULL,
    result TEXT NOT NULL,
    report TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS device_load_by_device ON device_load (device, at);
"""

# Every playlist under one (itself included). UNION, not UNION ALL: a playlist
# reached twice is walked once, so the walk ends even on a loop.
UNDER = """
WITH RECURSIVE under(id) AS (
    SELECT :root
    UNION
    SELECT playlist_child.child FROM playlist_child JOIN under ON playlist_child.parent = under.id
)
"""


class Refused(ValueError):
    """An edit the playlists can't take as they stand (a loop, a name taken,
    a playlist still in a mix): answered 409 with its message."""


class Invalid(ValueError):
    """A request that's wrong in itself (no name, a game of another system):
    answered 400 with its message."""


class Store:
    """The playlists' database. One connection, shared by the service's request
    threads behind a lock: edits are a few a week, reads are small."""

    def __init__(self, library: Path) -> None:
        self.folder = library / FOLDER
        self.folder.mkdir(parents=True, exist_ok=True)
        self.path = self.folder / DB_FILE
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # Reading

    def all(self) -> list[dict]:
        """Every playlist, with its own games' and children's ids and the mixes
        it's in, by name."""
        with self._lock:
            rows = self._db.execute("SELECT * FROM playlist ORDER BY name").fetchall()
            games = self._group("SELECT playlist, game FROM playlist_game ORDER BY added, game")
            children = self._group("SELECT parent, child FROM playlist_child ORDER BY added")
            parents = self._group("SELECT child, parent FROM playlist_child ORDER BY parent")
        return [_entry(row, games.get(row["id"], []), children.get(row["id"], []), parents.get(row["id"], []))
                for row in rows]

    def get(self, playlist_id: int) -> dict:
        with self._lock:
            row = self._row(playlist_id)
            games = self._column("SELECT game FROM playlist_game WHERE playlist = ? ORDER BY added, game", playlist_id)
            children = self._column("SELECT child FROM playlist_child WHERE parent = ? ORDER BY added", playlist_id)
            parents = self._column("SELECT parent FROM playlist_child WHERE child = ? ORDER BY parent", playlist_id)
        return _entry(row, games, children, parents)

    def flatten(self, playlist_id: int, games: dict[str, dict]) -> dict:
        """The playlist as `{system: {game_id: {...}}}`, each game once, with
        the playlists it came from. `games` is the catalog by id: a game it no
        longer has (its ROMs pruned) is listed under `missing`, not loaded."""
        with self._lock:
            self._row(playlist_id)
            rows = self._db.execute(
                UNDER + """SELECT playlist.name, playlist.system, playlist_game.game
                           FROM under JOIN playlist ON playlist.id = under.id
                           JOIN playlist_game ON playlist_game.playlist = playlist.id
                           ORDER BY playlist.name, playlist_game.added""",
                {"root": playlist_id}).fetchall()
            playlist_count = self._db.execute(UNDER + "SELECT count(*) FROM under",
                                              {"root": playlist_id}).fetchone()[0]
        systems: dict[str, dict[str, dict]] = {}
        missing: dict[str, dict] = {}
        for name, system, game_id in rows:
            game = games.get(game_id)
            if game is None:
                missing.setdefault(game_id, {"id": game_id, "system": system, "from": []})["from"].append(name)
                continue
            entry = systems.setdefault(system, {}).setdefault(game_id, {
                "title": game["title"], "files": game.get("files", []), "discs": game.get("discs", 1), "from": []})
            if name not in entry["from"]:
                entry["from"].append(name)
        ordered = {system: dict(sorted(entries.items(), key=lambda item: item[1]["title"].lower()))
                   for system, entries in sorted(systems.items())}
        return {"id": playlist_id, "systems": ordered, "missing": list(missing.values()),
                "games": sum(len(entries) for entries in ordered.values()), "playlists": playlist_count}

    # Editing

    def create(self, name: str, kind: str, system: str | None = None) -> dict:
        name = _name(name)
        if kind == SYSTEM and not system:
            raise Invalid("a system playlist needs its system")
        if kind == MIX:
            system = None
        elif kind != SYSTEM:
            raise Invalid(f"kind is {SYSTEM} or {MIX}")
        now = time.time()
        with self._lock:
            try:
                cursor = self._db.execute(
                    "INSERT INTO playlist (name, kind, system, created, updated) VALUES (?, ?, ?, ?, ?)",
                    (name, kind, system, now, now))
            except sqlite3.IntegrityError:
                raise Refused(f"a playlist is already called {name!r}") from None
        return self.get(cursor.lastrowid)

    def rename(self, playlist_id: int, name: str) -> dict:
        name = _name(name)
        with self._lock:
            self._row(playlist_id)
            try:
                self._db.execute("UPDATE playlist SET name = ?, updated = ? WHERE id = ?",
                                 (name, time.time(), playlist_id))
            except sqlite3.IntegrityError:
                raise Refused(f"a playlist is already called {name!r}") from None
        return self.get(playlist_id)

    def delete(self, playlist_id: int) -> None:
        """Refused while a mix holds it: taking it out of a mix is the user's
        call, never a side effect."""
        with self._lock:
            self._row(playlist_id)
            mixes = self._column(
                """SELECT playlist.name FROM playlist_child JOIN playlist ON playlist.id = playlist_child.parent
                   WHERE playlist_child.child = ? ORDER BY playlist.name""", playlist_id)
            if mixes:
                raise Refused(f"still in {', '.join(mixes)}: take it out of those first")
            devices = self._column("SELECT device FROM device_playlist WHERE playlist = ? ORDER BY device", playlist_id)
            if devices:
                raise Refused(f"{', '.join(devices)} holds it: give the device another playlist first")
            self._db.execute("DELETE FROM playlist WHERE id = ?", (playlist_id,))

    def edit_games(self, playlist_id: int, add: Iterable[str], remove: Iterable[str],
                   system_of: Callable[[str], str | None]) -> dict:
        """Adds and removes games of a system playlist. `system_of` gives a
        game's system from the catalog (None: not in it)."""
        add, remove = list(add), list(remove)
        with self._lock:
            row = self._row(playlist_id)
            if row["kind"] != SYSTEM:
                raise Invalid("a mix holds playlists, not games")
            for game_id in add:
                found = system_of(game_id)
                if found is None:
                    raise Invalid(f"no game {game_id} in the catalog")
                if found != row["system"]:
                    raise Invalid(f"game {game_id} is a {found} game; this playlist is {row['system']}")
            now = time.time()
            with self._transaction():
                self._db.executemany("INSERT OR IGNORE INTO playlist_game (playlist, game, added) VALUES (?, ?, ?)",
                                     [(playlist_id, game_id, now) for game_id in add])
                self._db.executemany("DELETE FROM playlist_game WHERE playlist = ? AND game = ?",
                                     [(playlist_id, game_id) for game_id in remove])
                self._touch(playlist_id, now)
        return self.get(playlist_id)

    def edit_children(self, playlist_id: int, add: Iterable[int], remove: Iterable[int]) -> dict:
        """Adds and removes a mix's playlists, refusing any that would put the
        mix inside itself."""
        add, remove = list(add), list(remove)
        with self._lock:
            row = self._row(playlist_id)
            if row["kind"] != MIX:
                raise Invalid("a system playlist holds games; make a mix to hold playlists")
            now = time.time()
            with self._transaction():
                for child in add:
                    self._row(child)
                    if self._reaches(child, playlist_id):
                        raise Refused(f"{self._name_of(child)!r} holds {row['name']!r}: "
                                      "adding it would put the mix inside itself")
                    self._db.execute("INSERT OR IGNORE INTO playlist_child (parent, child, added) VALUES (?, ?, ?)",
                                     (playlist_id, child, now))
                self._db.executemany("DELETE FROM playlist_child WHERE parent = ? AND child = ?",
                                     [(playlist_id, child) for child in remove])
                self._touch(playlist_id, now)
        return self.get(playlist_id)

    # Handhelds (brick-games#43)

    def devices(self) -> dict[str, dict]:
        """device -> its playlist (id and when it was assigned) and its last load."""
        with self._lock:
            assigned = {row["device"]: {"playlist": row["playlist"], "assigned": row["assigned"]}
                        for row in self._db.execute("SELECT * FROM device_playlist")}
            loads = {row["device"]: _load(row) for row in self._db.execute(
                """SELECT * FROM device_load WHERE id IN (SELECT max(id) FROM device_load GROUP BY device)""")}
        return {device: {"playlist": None, "assigned": None, **assigned.get(device, {}), "last_load": loads.get(device)}
                for device in sorted(assigned.keys() | loads.keys())}

    def assign(self, device: str, playlist_id: int | None) -> None:
        """Gives a device a playlist (None: none). Nothing on the device
        changes until the playlist is loaded onto it."""
        with self._lock:
            if playlist_id is None:
                self._db.execute("DELETE FROM device_playlist WHERE device = ?", (device,))
                return
            self._row(playlist_id)
            self._db.execute(
                """INSERT INTO device_playlist (device, playlist, assigned) VALUES (?, ?, ?)
                   ON CONFLICT (device) DO UPDATE SET playlist = excluded.playlist, assigned = excluded.assigned""",
                (device, playlist_id, time.time()))

    def record_load(self, device: str, playlist_id: int | None, applied: bool, result: str, report: dict) -> dict:
        """Keeps what a load (or a dry run) did; LOADS_KEPT per device."""
        now = time.time()
        with self._lock, self._transaction():
            self._db.execute(
                "INSERT INTO device_load (device, playlist, at, applied, result, report) VALUES (?, ?, ?, ?, ?, ?)",
                (device, playlist_id, now, int(applied), result, json.dumps(report)))
            self._db.execute(
                """DELETE FROM device_load WHERE device = ? AND id NOT IN
                   (SELECT id FROM device_load WHERE device = ? ORDER BY id DESC LIMIT ?)""",
                (device, device, LOADS_KEPT))
        return {"device": device, "playlist": playlist_id, "at": now, "applied": applied, "result": result}

    def loads(self, device: str) -> list[dict]:
        with self._lock:
            return [_load(row) for row in self._db.execute(
                "SELECT * FROM device_load WHERE device = ? ORDER BY id DESC", (device,))]

    # The nightly copy

    def snapshot(self, today: date | None = None) -> Path | None:
        """Today's consistent copy, if there isn't one yet; keeps the newest
        SNAPSHOTS. Returns the new copy's path, or None."""
        folder = self.folder / "snapshots"
        folder.mkdir(exist_ok=True)
        target = folder / f"playlists-{(today or date.today()).isoformat()}.db"
        if target.exists():
            return None
        partial = target.with_suffix(".db.part")
        partial.unlink(missing_ok=True)
        with self._lock:
            self._db.execute("VACUUM INTO ?", (str(partial),))
        partial.rename(target)
        for old in sorted(folder.glob("playlists-*.db"))[:-SNAPSHOTS]:
            old.unlink()
        return target

    def newest_snapshot(self) -> Path | None:
        return max((self.folder / "snapshots").glob("playlists-*.db"), default=None)

    # Inside the lock

    def _row(self, playlist_id: int) -> sqlite3.Row:
        row = self._db.execute("SELECT * FROM playlist WHERE id = ?", (playlist_id,)).fetchone()
        if row is None:
            raise LookupError(f"no playlist {playlist_id}")
        return row

    def _name_of(self, playlist_id: int) -> str:
        return self._row(playlist_id)["name"]

    def _reaches(self, start: int, target: int) -> bool:
        """Whether `target` is `start` or anywhere under it."""
        return self._db.execute(UNDER + "SELECT 1 FROM under WHERE id = :target",
                                {"root": start, "target": target}).fetchone() is not None

    def _column(self, sql: str, *params: object) -> list:
        """The first column of every row a query gives."""
        return [row[0] for row in self._db.execute(sql, params)]

    def _group(self, sql: str) -> dict[int, list]:
        out: dict[int, list] = {}
        for key, value in self._db.execute(sql):
            out.setdefault(key, []).append(value)
        return out

    def _touch(self, playlist_id: int, now: float) -> None:
        self._db.execute("UPDATE playlist SET updated = ? WHERE id = ?", (now, playlist_id))

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        """BEGIN ... COMMIT, or ROLLBACK on an exception: with isolation_level=None
        sqlite3 leaves transactions to us."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")


def _name(name: object) -> str:
    if not isinstance(name, str) or not (name := " ".join(name.split())):
        raise Invalid("a playlist needs a name")
    if len(name) > MAX_NAME:
        raise Invalid(f"a name of at most {MAX_NAME} characters")
    return name


def _entry(row: sqlite3.Row, games: list[str], children: list[int], parents: list[int]) -> dict:
    return {"id": row["id"], "name": row["name"], "kind": row["kind"], "system": row["system"],
            "created": row["created"], "updated": row["updated"],
            "games": games, "children": children, "parents": parents}


def _load(row: sqlite3.Row) -> dict:
    return {"playlist": row["playlist"], "at": row["at"], "applied": bool(row["applied"]),
            "result": row["result"], "report": json.loads(row["report"])}
