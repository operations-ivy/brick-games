#!/usr/bin/env python3
"""Load a handheld's playlist onto it, over adb (brick-games#43).

    playlist_sync.py --device rg476h               # what it would do (a dry run)
    playlist_sync.py --device rg476h --apply       # do it

The device's playlist (assigned on the page, `/api/playlists/devices`) is the
whole set of games it should hold: the user, 2026-12-19, "that should be the
ONLY games on the handheld. movies and tv stay". So a load copies the
playlist's games the device lacks, from the games share mounted on the
laptop (/mnt/brick/games/roms), and deletes the games it holds that aren't
listed. Standard library only, like saves_agent.py, whose name matching and
adb it shares.

What it touches: only files directly in the device's ROM folders
(saves.yaml's `rom_root` and `rom_folders`, one folder per system), and of
those only game files (the system's extensions). It is a strict mirror (the
user, 2026-12-20): a game file the catalog doesn't know (a sports game the
catalog leaves out, a homebrew, an arcade set it doesn't list) is deleted
too, except the BIOS and device sets other games need (`protected`: Neo
Geo's `neogeo.zip`, PGM's `pgm.zip`, ...), which are kept and listed.
Subfolders are never entered (DOSBox Pure's saves are in one),
and nothing outside the ROM folders is touched: not the saves, the states,
the BIOS folder, the movies or the TV.

One copy per game: the catalog folds regions, revisions and formats into one
game, and a device wants one of them (`choose`). A game already on the device
counts, whichever copy it holds. Disc games bring their tracks (a .cue's or
.gdi's files) and every disc of the chosen copy.

Dry run by default. With --apply it deletes first (to make room), checks the
copies fit, then copies each game to `.<name>.part` and renames it into
place, so a copy cut short never passes for a game. Every run, dry or not,
reports to the saves service: the page shows it, and its metrics count what
moved (`games_playlist_device_*`).

Run the saves agent first (rg476h-autosync does): a game's save lives apart
from its ROM, so nothing is lost, but the device's newest save is then safe
on the server too.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from collections.abc import Callable
from pathlib import Path, PurePosixPath

try:
    from . import saves_agent
except ImportError:  # run as a script: brick_games/ is on the path
    import saves_agent

SHARE = Path("/mnt/brick/games/roms")
SLACK = 512 << 20  # bytes left free on the card
BATCH = 50  # files per `rm` on the device
TRIES = 3  # per copy: the share is on Wi-Fi, a read can drop mid-file

# Choosing one copy of a game: tags in No-Intro, GoodTools and Redump names.
DISC = re.compile(r"\s*\((?:disc|cd)\s*([0-9]+|[ivx]+)\)", re.I)
BAD = re.compile(r"\[(?:b|h|t|o|f|p)[0-9]*\]|\((?:hack|beta|proto|prototype|demo|sample|pirate|unl)\b[^)]*\)", re.I)
VERIFIED = "[!]"
REGIONS = [  # best first; a name with no region tag ranks just before Japan
    re.compile(r"\((?:usa|u|us|world|w|ntsc-u|usa, europe|ju|ue)\)|\[ntsc-u\]", re.I),
    re.compile(r"\((?:europe|e|eu|pal|uk)\)", re.I),
]
JAPAN = re.compile(r"\((?:japan|j|jp)\)", re.I)
REVISION = re.compile(r"\((?:rev\s*([0-9a-z]+)|v([0-9.]+))\)", re.I)
ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6}
# FinalBurn Neo's BIOS and device sets: games of other names load them, so a
# strict mirror keeps them though no playlist names them
DEVICE_SETS = frozenset({
    "neogeo", "neocd", "neocdz", "pgm", "isgsm", "skns", "decocass", "cchip", "nmk004", "ym2608", "ym2413",
    "namcoc69", "namcoc70", "namcoc75", "bubsys", "midssio", "qsound", "stvbios", "hng64", "fdsbios",
    "coleco", "msx", "spectrum", "spec128", "ngp", "channelf", "sg1000",
})
TRACKS = (".cue", ".gdi")  # a disc's sheet: the track files it names come with it


@dataclass
class Copy:
    game: str
    title: str
    system: str
    files: list[tuple[Path, str, int]]  # (on the share, on the device, bytes)

    @property
    def size(self) -> int:
        return sum(size for _, _, size in self.files)


@dataclass
class Delete:
    game: str
    title: str
    system: str
    paths: list[str]
    size: int


@dataclass
class Plan:
    copies: list[Copy] = field(default_factory=list)
    deletes: list[Delete] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)  # BIOS and device sets, tied to no game: kept
    no_folder: dict[str, int] = field(default_factory=dict)  # system -> the playlist's games with nowhere to go
    no_source: list[str] = field(default_factory=list)  # games whose files aren't on the share
    present: int = 0  # the playlist's games already on the device
    listed: int = 0  # the playlist's games, in all

    @property
    def need(self) -> int:
        return sum(copy.size for copy in self.copies)

    @property
    def freed(self) -> int:
        return sum(delete.size for delete in self.deletes)


# Choosing one copy


def rank(name: str, exts: list[str]) -> tuple:
    """Lower is better: sound dumps, then verified, region, format, newest revision."""
    lowered = name.lower()
    region = next((index for index, pattern in enumerate(REGIONS) if pattern.search(name)),
                  3 if JAPAN.search(name) else 2)
    suffix = PurePosixPath(lowered).suffix.lstrip(".")
    fmt = exts.index(suffix) if suffix in exts else len(exts)
    revision = REVISION.search(name)
    revision_key = (revision.group(1) or revision.group(2) or "") if revision else ""
    # a tie on everything: the plainer name (no extra tags) first
    return (bool(BAD.search(name)), VERIFIED not in name, region, fmt,
            _negate(revision_key), name.count("(") + name.count("["), lowered)


def _negate(text: str) -> tuple:
    """Sorts revisions newest first: "B" before "A", "1.1" before "1.0"."""
    return tuple(-ord(character) for character in text) + (0,)


def choose(game: dict, exts: list[str]) -> list[str]:
    """The catalog files of the one copy a device gets: an arcade game's
    parent set; otherwise the best-ranked copy, with every disc it has."""
    files = _unique_names(game["files"])
    if game.get("set"):
        parent = [path for path in files if PurePosixPath(path).stem == game["set"]]
        if parent:
            return parent[:1]
    if game["system"] in ("arcade", "neogeo"):  # before the scan named the parent: its name is the shortest
        return [min(files, key=lambda path: (len(PurePosixPath(path).stem), path))]
    copies: dict[str, list[str]] = {}
    for path in files:
        name = PurePosixPath(path).name
        copies.setdefault(DISC.sub("", name), []).append(path)
    best = min(copies, key=lambda name: min(rank(PurePosixPath(path).name, exts) for path in copies[name]))
    return sorted(copies[best], key=_disc_number)


def _unique_names(files: list[str]) -> list[str]:
    """One path per file name: the share has some ROMs twice (snes/A/x.smc and snes/x.smc)."""
    seen: dict[str, str] = {}
    for path in sorted(files, key=lambda path: (path.count("/"), path)):
        seen.setdefault(PurePosixPath(path).name, path)
    return sorted(seen.values())


def _disc_number(path: str) -> tuple:
    match = DISC.search(PurePosixPath(path).name)
    if not match:
        return (0, path)
    number = match.group(1).lower()
    return (int(number) if number.isdigit() else ROMAN.get(number, 99), path)


def track_names(sheet: str, text: str) -> list[str]:
    """The files a .cue or .gdi names, relative to it."""
    if sheet.lower().endswith(".cue"):
        matches = re.findall(r'^[ \t]*FILE[ \t]+(?:"([^"]+)"|([^"\s]+))', text, re.M | re.I)
    else:  # .gdi: a count, then "<n> <lba> <type> <size> <file> <offset>", the file maybe quoted
        # [ \t], never \s: \s crosses lines, and the count line would join the first track's
        matches = re.findall(r'^[ \t]*\d+[ \t]+\d+[ \t]+\d+[ \t]+\d+[ \t]+(?:"([^"]+)"|(\S+))', text, re.M)
    names = [quoted or bare for quoted, bare in matches]
    return [name.replace("\\", "/") for name in dict.fromkeys(names)]


# Planning


def plan(flat: dict, catalog: dict, games: saves_agent.Games, folders: dict[str, str],
         device: dict[str, list[tuple[str, int]]], share: Path) -> Plan:
    """What a load does. flat: the playlist flattened; folders: system -> its
    ROM folder on the device; device: system -> the files directly in it."""
    exts = {system["id"]: [ext.lower() for ext in system.get("exts", [])] for system in catalog.get("systems", [])}
    by_id = {game["id"]: game for game in catalog["games"]}
    wanted = {game_id: system for system, entries in flat["systems"].items() for game_id in entries}
    result = Plan(listed=len(wanted))
    held: dict[str, tuple[str, list[tuple[str, int]]]] = {}  # game id -> its system, its files on the device
    strays: list[Delete] = []  # game files tied to no game: deleted, unless a playlist game's copy is one
    for system, files in sorted(device.items()):
        to_delete: dict[str, Delete] = {}
        for path, size in files:
            name = posixpath.basename(path)
            if name.startswith("."):
                continue  # a copy cut short (.<name>.part), or the system's own
            if PurePosixPath(name).suffix.lower().lstrip(".") not in exts.get(system, []):
                continue  # not a game file: a .bin track is the .cue's, saves, pictures
            game_id = games.match(saves_agent.stem_of(name), system)
            if game_id is None and protected(name):
                result.unknown.append(path)
            elif game_id is None:  # no game the catalog knows: a strict mirror takes it off too
                strays.append(Delete(game="", title=name, system=system, paths=[path], size=size))
            elif game_id in wanted:
                held.setdefault(game_id, (system, []))[1].append((path, size))
            else:
                game = by_id[game_id]
                entry = to_delete.setdefault(game_id, Delete(game_id, game["title"], system, [], 0))
                entry.paths.append(path)
                entry.size += size
        result.deletes += to_delete.values()
    claimed: set[str] = set()  # device files a playlist game is, by the name its copy would have
    names_on_device = {system: {posixpath.basename(path) for path, _ in files} for system, files in device.items()}
    for game_id, system in sorted(wanted.items(), key=lambda item: (item[1], by_id.get(item[0], {}).get("title", ""))):
        if game_id in held:
            result.present += 1
            continue
        if system not in folders:
            result.no_folder[system] = result.no_folder.get(system, 0) + 1
            continue
        game = by_id.get(game_id)
        files = _sources(game, exts.get(system, []), share, folders[system]) if game else None
        if not files:
            result.no_source.append(f"{game['title'] if game else game_id} ({system})")
            continue
        if all(posixpath.basename(dest) in names_on_device.get(system, set()) for _, dest, _ in files):
            result.present += 1  # there under the share's name, if not one the catalog knows it by
            claimed.update(dest for _, dest, _ in files)
            continue
        result.copies.append(Copy(game_id, game["title"], system, files))
    result.deletes += [stray for stray in strays if stray.paths[0] not in claimed]
    for game_id, (system, files) in held.items():  # a strict mirror holds each game once
        if len(files) > 1 and game_id in by_id:
            extras = extra_copies(by_id[game_id], files, exts.get(system, []))
            if extras:
                result.deletes.append(Delete(game_id, f"{by_id[game_id]['title']} (another copy)", system,
                                             [path for path, _ in extras], sum(size for _, size in extras)))
    result.deletes.sort(key=lambda entry: (entry.system, entry.title.lower()))
    return result


def extra_copies(game: dict, files: list[tuple[str, int]], exts: list[str]) -> list[tuple[str, int]]:
    """A playlist game's files on the device beyond one copy (every disc of
    it): the copy a load would bring stays (without it, the best-ranked),
    and so does any copy only its name tells from that one (NES Tetris:
    BPS, Nintendo and Tengen are three games the catalog folds)."""
    copies: dict[str, list[tuple[str, int]]] = {}
    for path, size in files:
        copies.setdefault(DISC.sub("", posixpath.basename(path)), []).append((path, size))
    if len(copies) < 2:
        return []
    def merit(name: str) -> tuple:  # rank without its last field, the name itself
        return min(rank(posixpath.basename(path), exts)[:-1] for path, _ in copies[name])

    chosen = {PurePosixPath(rel).name for rel in choose(game, exts)}
    loaded = [name for name, items in copies.items() if any(posixpath.basename(path) in chosen for path, _ in items)]
    best = merit(loaded[0]) if loaded else min(merit(name) for name in copies)
    keep = {name for name in copies if merit(name) == best} | set(loaded)
    if loaded and game["system"] in ("arcade", "neogeo"):
        keep = set(loaded)  # sets are short codes, so names tie: the parent set is the game, clones go
    return [item for name, items in copies.items() if name not in keep for item in items]


def protected(name: str) -> bool:
    """A BIOS or device set: kept whatever the playlist says."""
    stem = PurePosixPath(name).stem.lower()
    # startswith: a second copy is "neogeo (2).zip"
    return stem in DEVICE_SETS or "bios" in stem or stem.startswith("neogeo")


def _sources(game: dict, exts: list[str], share: Path, folder: str) -> list[tuple[Path, str, int]] | None:
    """The chosen copy's files on the share, with their tracks, and where each goes."""
    out: list[tuple[Path, str, int]] = []
    for rel in choose(game, exts):
        source = share / rel
        if not source.is_file():
            return None
        out.append((source, posixpath.join(folder, source.name), source.stat().st_size))
        if source.suffix.lower() in TRACKS:
            for track in track_names(source.name, source.read_text(errors="replace")):
                track_source = source.parent / track
                if not track_source.is_file():
                    return None  # a sheet without its tracks won't play
                out.append((track_source, posixpath.join(folder, track), track_source.stat().st_size))
    return out


# The device


class Device:
    """A handheld's ROM folders, over adb."""

    def __init__(self, serial: str) -> None:
        self.serial = serial
        self.adb = saves_agent.Adb(serial)

    def run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(["adb", "-s", self.serial, *args], capture_output=True, text=True, check=check,
                              timeout=3600)

    def files(self, folder: str) -> list[tuple[str, int]]:
        """The files directly in a folder (none if it isn't there)."""
        return [(path, size) for path, size, _ in self.adb.list(folder, recursive=False)]

    def read_text(self, path: str) -> str:
        return self.adb.read(path).decode(errors="replace")

    def free(self, folder: str) -> int:
        out = self.run("shell", f"df -k {shlex.quote(folder)} | tail -1").stdout.split()
        return int(out[3]) * 1024

    def push(self, source: Path, dest: str) -> None:
        """Copies a file to `.<name>.part`, checks its size, then renames it into place."""
        folder, name = posixpath.split(dest)
        part = posixpath.join(folder, f".{name}.part")
        self.run("shell", f"mkdir -p {shlex.quote(folder)}")
        error = "no output"
        for _attempt in range(TRIES):
            done = self.run("push", str(source), part, check=False)
            if not done.returncode:
                break
            lines = (done.stderr.strip() or done.stdout.strip()).splitlines()
            error = lines[-1] if lines else "no output"
        else:
            self.remove([part])
            raise OSError(f"couldn't copy {source.name}: {error}")
        size = self.run("shell", f"stat -c %s {shlex.quote(part)}").stdout.strip()
        if size != str(source.stat().st_size):
            self.remove([part])
            raise OSError(f"{source.name}: {size} bytes arrived of {source.stat().st_size}")
        self.run("shell", f"mv {shlex.quote(part)} {shlex.quote(dest)}")

    def remove(self, paths: list[str]) -> None:
        for start in range(0, len(paths), BATCH):
            self.run("shell", "rm -f " + " ".join(shlex.quote(path) for path in paths[start:start + BATCH]))


def with_tracks(device: Device, paths: list[str]) -> list[str]:
    """A deleted .cue or .gdi takes its track files along."""
    out = list(paths)
    for path in paths:
        if path.lower().endswith(TRACKS):
            folder = posixpath.dirname(path)
            try:
                tracks = track_names(path, device.read_text(path))
            except subprocess.CalledProcessError:
                continue
            out += [posixpath.join(folder, track) for track in tracks]
    return list(dict.fromkeys(out))


# A run


def apply(device: Device, the_plan: Plan, free: int, done: dict[str, list[str]], moved: dict[str, int],
          say: Callable[[str], None]) -> str:
    """Deletes, then copies; one game's failure doesn't stop the rest. Tallies
    into done and moved as it goes, so a run cut short still reports what it did."""
    for entry in the_plan.deletes:
        paths = with_tracks(device, entry.paths)
        device.remove(paths)
        moved["deleted"] += len(paths)
        moved["bytes_deleted"] += entry.size
        done["deleted_games"].append(f"{entry.title} ({entry.system})")
        say(f"  deleted {entry.title} ({entry.system})")
    room = free + the_plan.freed - SLACK
    if the_plan.need > room:
        message = f"the copies need {_gib(the_plan.need)}, the card has {_gib(max(room, 0))} to spare"
        done["failures"].append(message)
        say(f"  stopped: {message}")
        return "failed"
    for copy in the_plan.copies:
        copied: list[str] = []
        try:
            for source, dest, size in copy.files:
                device.push(source, dest)
                copied.append(dest)
                moved["copied"] += 1
                moved["bytes_copied"] += size
        except (OSError, subprocess.SubprocessError) as error:
            device.remove(copied)  # half a game is no game: take back its other discs or tracks
            moved["failed"] += 1
            done["failures"].append(f"{copy.title} ({copy.system}): {error}")
            say(f"  FAILED {copy.title} ({copy.system}): {error}")
            continue
        done["copied_games"].append(f"{copy.title} ({copy.system})")
        say(f"  copied {copy.title} ({copy.system}), {_gib(copy.size)}")
    return "partial" if done["failures"] else "ok"


def _gib(size: int) -> str:
    return f"{size / 2**30:.1f} GiB" if size >= 2**30 else f"{size / 2**20:.0f} MiB"


def summary(the_plan: Plan) -> list[str]:
    lines = [f"{the_plan.listed} games in the playlist; {the_plan.present} already on the device",
             f"copy {len(the_plan.copies)} games ({_gib(the_plan.need)})",
             f"delete {len(the_plan.deletes)} games or files not in the playlist ({_gib(the_plan.freed)})"]
    lines += [f"  - {entry.title} ({entry.system})" for entry in the_plan.deletes[:40]]
    if len(the_plan.deletes) > 40:
        lines.append(f"  ... and {len(the_plan.deletes) - 40} more")
    if the_plan.no_folder:
        lines.append("no ROM folder on the device for: "
                     + ", ".join(f"{system} ({count} games)" for system, count in sorted(the_plan.no_folder.items())))
    if the_plan.no_source:
        lines.append(f"not on the share: {', '.join(the_plan.no_source[:10])}")
    if the_plan.unknown:
        lines.append(f"kept, BIOS and device sets ({len(the_plan.unknown)}): "
                     + ", ".join(posixpath.basename(path) for path in the_plan.unknown[:10]))
    return lines


def report(the_plan: Plan, playlist: int | None, applied: bool, result: str,
           done: dict[str, list[str]], moved: dict[str, int]) -> dict:
    on_device = the_plan.present + len(done["copied_games"])
    if not applied:  # what it would do
        done = {"copied_games": [f"{copy.title} ({copy.system})" for copy in the_plan.copies],
                "deleted_games": [f"{entry.title} ({entry.system})" for entry in the_plan.deletes], "failures": []}
    return {
        "playlist": playlist, "applied": applied, "result": result,
        "counts": {**moved, "unknown": len(the_plan.unknown), "games_listed": the_plan.listed,
                   "games_on_device": on_device if applied else the_plan.present,
                   "games_missing": the_plan.listed - (on_device if applied else the_plan.present)},
        "copied_games": done["copied_games"], "deleted_games": done["deleted_games"], "failures": done["failures"],
        "unknown_files": the_plan.unknown[:200],
    }


def sync(server: saves_agent.Server, device: Device, name: str, share: Path, apply_it: bool,
         say: Callable[[str], None] = print) -> int:
    config = server.json("GET", "/api/saves/config", query={"device": name})
    root, folders = config.get("rom_root"), config.get("rom_folders") or {}
    if not root or not folders:
        raise SystemExit(f"saves.yaml gives {name} no rom_root and rom_folders: nothing to load into")
    held = server.json("GET", "/api/playlists/devices")["devices"].get(name) or {}
    playlist = held.get("playlist")
    if playlist is None:
        raise SystemExit(f"{name} has no playlist: pick one on the page (PLAYLISTS > a playlist > LOAD ON)")
    if not share.is_dir() or not any(share.iterdir()):
        raise SystemExit(f"the games share isn't mounted at {share}")
    catalog = server.json("GET", "/api/catalog")
    flat = server.json("GET", f"/api/playlists/{playlist}/flat")
    paths = {system: posixpath.join(root, folder) for system, folder in folders.items()}
    on_device = {system: device.files(path) for system, path in paths.items()}
    the_plan = plan(flat, catalog, saves_agent.Games(catalog), paths, on_device, share)
    say(f"{name}: playlist {playlist}" + ("" if apply_it else " (dry run: nothing changes; --apply to load)"))
    for line in summary(the_plan):
        say(line)
    done: dict[str, list[str]] = {"copied_games": [], "deleted_games": [], "failures": []}
    moved = {"copied": 0, "deleted": 0, "failed": 0, "bytes_copied": 0, "bytes_deleted": 0}
    if not apply_it:
        server.json("POST", f"/api/playlists/devices/{name}/loads",
                    json.dumps(report(the_plan, playlist, False, "ok", done, moved)).encode())
        return 0
    result = "failed"
    try:
        result = apply(device, the_plan, device.free(root), done, moved, say)
    except BaseException as error:  # also Ctrl-C / SystemExit: record it; the finally still reports
        done["failures"].append(f"stopped: {type(error).__name__}: {error}")
        raise
    finally:
        server.json("POST", f"/api/playlists/devices/{name}/loads",
                    json.dumps(report(the_plan, playlist, True, result, done, moved)).encode())
    say(f"{result}: copied {moved['copied']} files ({_gib(moved['bytes_copied'])}), "
        f"deleted {moved['deleted']} ({_gib(moved['bytes_deleted'])}), {moved['failed']} games failed")
    if moved["deleted"]:  # Daijisho's sync adds games but keeps the ones gone (the RG476H, 2026-12-20)
        say("deleted games stay in Daijisho's lists until Settings > Library > Clear all disjointed items")
    return 0 if result == "ok" else 1


def attached() -> str:
    """The one device adb sees, for a run without --adb."""
    lines = subprocess.run(["adb", "devices"], capture_output=True, text=True, check=True).stdout.splitlines()[1:]
    serials = [line.split()[0] for line in lines if line.strip().endswith("device")]
    if len(serials) != 1:
        raise SystemExit(f"adb sees {len(serials)} devices: name one with --adb")
    return serials[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--device", required=True, help="the device's name in saves.yaml, e.g. rg476h")
    parser.add_argument("--adb", default=os.environ.get("ANDROID_SERIAL"), help="its adb serial")
    parser.add_argument("--apply", action="store_true", help="load it (without: a dry run)")
    parser.add_argument("--server", default=saves_agent.SERVER)
    parser.add_argument("--share", type=Path, default=SHARE, help="the games share's roms folder")
    args = parser.parse_args(argv)
    device = Device(args.adb or attached())
    return sync(saves_agent.Server(args.server), device, args.device, args.share, args.apply)


if __name__ == "__main__":
    sys.exit(main())
