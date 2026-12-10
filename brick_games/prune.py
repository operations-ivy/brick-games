"""Clean up after games whose ROMs are gone (brick-games#35).

The scan drops a deleted ROM's game from the catalog, but its library folder
(art, manual, guide), its media.json entry and what was made from them on the
data volume stayed for good: the sports cut of 2026-12-08 left 103 folders and
405 files to remove by hand. Each scan now counts, per game in media.json, the
nights in a row it wasn't found, and after NIGHTS removes:

    LIBRARY/<system>/media/<folder>/          its art, manual and guide
    LIBRARY/<system>/media.json               its entry
    DATA/media/<system>/Named_*/<id>.avif     the page's art
    DATA/media/<system>/manuals/<id>.pdf      a manual as 0.6 kept it
    DATA/manual-cache/<system>/<id>.pdf       the web app's copy of its manual
    DATA/strategy/<id>.{md,json,none}         its walkthrough

Saves (LIBRARY/<system>/saves/) are never touched. A game that's found again
before then starts over at zero. The guards, so a missing drive or a broken
scan never deletes the library:

- only a game whose ROM files are gone: the first night it's missing, its
  files are taken from the last catalog; while any of them is still on the
  drive (an arcade set FinalBurn Neo's list stopped naming, Darwin 4078 on
  2026-12-09), or when the catalog never had it, it's kept;

- a system that scans empty counts nothing (the drive away; FinalBurn Neo's
  list unreachable leaves the arcade empty);
- when many of a system's games vanish in one night (BULK_MIN and more than
  BULK_SHARE of it), they wait BULK_NIGHTS instead, and every night says so:
  a deliberate cut is cleaned up a week later, and a code change that gave
  every game a new id is noticed before anything goes.

The counts live in DATA/prune.json.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import brick_observe

from . import library

log = brick_observe.get_logger(__name__)
STATE_FILE = "prune.json"
NIGHTS = 3
BULK_NIGHTS = 7
BULK_MIN = 10
BULK_SHARE = 0.25
STRATEGY_SUFFIXES = (".md", ".json", ".none")
RESULTS = ("pruned", "waiting", "held", "kept")


class Pruner:
    """One scan's pruning, system by system. results: games pruned, waiting
    (missing, not yet for long enough), held (in a system that scanned empty)
    and kept (their ROM files still there, or never known)."""

    def __init__(self, root: Path, data: Path, lib: Path, art_format: str) -> None:
        self.root, self.data, self.lib, self.art_format = root, data, lib, art_format
        self.path = data / STATE_FILE
        self.missing = self._load()  # system -> game id -> {"nights": n, "bulk": bool, "files": [...] | None}
        self.files = self._last_catalog()  # game id -> its files, as the last scan listed them
        self.results = dict.fromkeys(RESULTS, 0)
        self.pruned: dict[str, int] = {}  # system -> games pruned this scan

    def _load(self) -> dict[str, dict[str, dict]]:
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        except ValueError as e:  # corrupt: the counts start over, which only delays a removal
            log.warning("prune counts unreadable; starting over", file=str(self.path), error=str(e))
            return {}

    def _last_catalog(self) -> dict[str, list[str]]:
        try:
            games = json.loads((self.data / "catalog.json").read_text())["games"]
        except (OSError, ValueError, KeyError, TypeError):  # none yet, or unreadable: nothing is known
            return {}
        return {g["id"]: g["files"] for g in games if "id" in g and "files" in g}

    def system(self, folders: library.Folders, found: set[str]) -> None:
        """Count this night's missing games of one system and remove the ones
        missing long enough. Call before folders.save(), which records the
        removed entries."""
        system = folders.base.name
        known = set(folders.index)
        missing = known - found
        counts = self.missing.setdefault(system, {})
        for game_id in counts.keys() - missing:  # back, or already gone from media.json
            del counts[game_id]
        if not found:
            if missing:
                log.warning("system scanned empty; nothing pruned", system=system, games=len(missing))
            self.results["held"] += len(missing)
            return
        new = missing - counts.keys()
        bulk = len(new) >= BULK_MIN and len(new) > BULK_SHARE * len(known)
        waiting_bulk = sum(1 for c in counts.values() if c["bulk"]) + (len(new) if bulk else 0)
        if waiting_bulk:
            log.warning("many games vanished at once; removed only after a week", system=system,
                        games=waiting_bulk, nights=BULK_NIGHTS)
        for game_id in sorted(missing):
            count = counts.setdefault(game_id, {"nights": 0, "bulk": bulk, "files": self.files.get(game_id)})
            files = count["files"]
            if not files or any((self.root / f).exists() for f in files):
                self.results["kept"] += 1  # its ROM is still there, or we can't tell: never removed
                continue
            count["nights"] += 1
            if count["nights"] < (BULK_NIGHTS if count["bulk"] else NIGHTS):
                self.results["waiting"] += 1
                continue
            self._remove(folders, system, game_id)
            del counts[game_id]
            self.results["pruned"] += 1
            self.pruned[system] = self.pruned.get(system, 0) + 1

    def _remove(self, folders: library.Folders, system: str, game_id: str) -> None:
        name = folders.forget(game_id)
        folder = folders.base / "media" / name
        if folder.is_dir():
            shutil.rmtree(folder)
        media = self.data / "media" / system
        derived = [
            *(media / kind / f"{game_id}.{self.art_format}" for kind in library.ART_FILES),
            media / "manuals" / f"{game_id}.pdf",
            self.data / "manual-cache" / system / f"{game_id}.pdf",
            *(self.data / "strategy" / f"{game_id}{suffix}" for suffix in STRATEGY_SUFFIXES),
        ]
        for path in derived:
            path.unlink(missing_ok=True)
        log.info("game pruned", system=system, game=game_id, folder=name)

    def save(self) -> None:
        """Write the counts (whole, then renamed in)."""
        counts = {system: games for system, games in self.missing.items() if games}
        tmp = self.path.with_name(f".{STATE_FILE}.part")
        tmp.write_text(json.dumps(counts, indent=1, sort_keys=True))
        tmp.replace(self.path)
