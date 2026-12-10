"""prune.py: a game whose ROM is gone is cleaned up after NIGHTS, never in a scan gone wrong."""

from __future__ import annotations

import json

import pytest

from brick_games import library, prune

ALL = {f"{n:02d}" for n in range(20)}  # the fixture's games


@pytest.fixture
def shelf(tmp_path):
    """A system with games 00..19 recorded in media.json, each with a folder,
    its AVIFs, a manual in both caches and a walkthrough; and one save."""
    data, lib, roms = tmp_path / "data", tmp_path / "lib", tmp_path / "roms"
    folders = library.Folders(lib, "nes")
    games = []
    for n in range(20):
        game_id = f"{n:02d}"
        rom = roms / "nes" / f"Game {game_id}.nes"
        rom.parent.mkdir(parents=True, exist_ok=True)
        rom.write_bytes(b"rom")
        games.append({"id": game_id, "system": "nes", "files": [f"nes/Game {game_id}.nes"]})
        folder = folders.folder(game_id, f"Game {game_id}")
        folder.mkdir(parents=True)
        (folder / "box.png").write_bytes(b"png")
        for kind in library.ART_FILES:
            avif = data / "media" / "nes" / kind / f"{game_id}.avif"
            avif.parent.mkdir(parents=True, exist_ok=True)
            avif.write_bytes(b"avif")
        for path in (data / "media" / "nes" / "manuals" / f"{game_id}.pdf",
                     data / "manual-cache" / "nes" / f"{game_id}.pdf",
                     data / "strategy" / f"{game_id}.md", data / "strategy" / f"{game_id}.json"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
    folders.save()
    (data / "catalog.json").write_text(json.dumps({"games": games}))
    save = lib / "nes" / "saves" / "Game 00" / "game.srm"
    save.parent.mkdir(parents=True)
    save.write_bytes(b"save")
    return data, lib, roms


def delete_roms(roms, ids) -> None:
    for game_id in ids:
        (roms / "nes" / f"Game {game_id}.nes").unlink()


def night(data, lib, found: set[str]) -> prune.Pruner:
    """One scan of the system that found these games."""
    pruner = prune.Pruner(data.parent / "roms", data, lib, "avif")
    folders = library.Folders(lib, "nes")
    pruner.system(folders, found)
    folders.save()
    pruner.save()
    return pruner



def leftovers(data, lib, game_id: str) -> list[str]:
    paths = [p for p in (*data.rglob(f"{game_id}.*"), lib / "nes" / "media" / f"Game {game_id}") if p.exists()]
    return sorted(str(p.relative_to(data.parent)) for p in paths)


def test_a_game_gone_three_nights_is_cleaned_up_and_its_save_stays(shelf):
    data, lib, roms = shelf
    delete_roms(roms, ["00"])
    for expected in ("waiting", "waiting", "pruned"):
        pruner = night(data, lib, ALL - {"00"})
        assert pruner.results[expected] == 1
    assert "00" not in library.read_index(lib, "nes")
    assert leftovers(data, lib, "00") == []
    assert (lib / "nes" / "saves" / "Game 00" / "game.srm").read_bytes() == b"save"
    assert pruner.pruned == {"nes": 1}
    assert leftovers(data, lib, "01")  # the others untouched
    assert json.loads((data / prune.STATE_FILE).read_text()) == {}


def test_a_game_back_before_then_starts_over(shelf):
    data, lib, roms = shelf
    delete_roms(roms, ["00"])
    night(data, lib, ALL - {"00"})
    night(data, lib, ALL - {"00"})
    night(data, lib, ALL)  # back
    for _ in range(2):
        assert night(data, lib, ALL - {"00"}).results["pruned"] == 0
    assert "00" in library.read_index(lib, "nes")


def test_a_system_that_scans_empty_removes_and_counts_nothing(shelf):
    data, lib, roms = shelf
    for _ in range(10):
        pruner = night(data, lib, set())
        assert pruner.results == {"pruned": 0, "waiting": 0, "held": 20, "kept": 0}
    assert len(library.read_index(lib, "nes")) == 20


def test_many_vanishing_at_once_wait_a_week(shelf):
    data, lib, roms = shelf
    cut = {f"{n:02d}" for n in range(10)}  # half the system in one night
    delete_roms(roms, cut)
    for n in range(1, prune.BULK_NIGHTS):
        assert night(data, lib, ALL - cut).results == {"pruned": 0, "waiting": 10, "held": 0, "kept": 0}
    assert night(data, lib, ALL - cut).results["pruned"] == 10
    assert set(library.read_index(lib, "nes")) == ALL - cut


def test_a_freed_title_can_be_taken_again(shelf):
    data, lib, roms = shelf
    delete_roms(roms, ["00"])
    for _ in range(prune.NIGHTS):
        night(data, lib, ALL - {"00"})
    folders = library.Folders(lib, "nes")
    assert folders.folder("new0000000000000", "Game 00").name == "Game 00"


def test_a_game_whose_rom_is_still_there_is_kept(shelf):
    # Darwin 4078 (2026-12-09): darwin.zip on the drive, but FinalBurn Neo's
    # list stopped naming it, so the scan stopped listing it.
    data, lib, roms = shelf
    for _ in range(prune.BULK_NIGHTS + 1):
        assert night(data, lib, ALL - {"00"}).results == {"pruned": 0, "waiting": 0, "held": 0, "kept": 1}
    assert "00" in library.read_index(lib, "nes")


def test_a_game_the_last_catalog_never_listed_is_kept(shelf):
    data, lib, roms = shelf
    (data / "catalog.json").write_text(json.dumps({"games": []}))
    delete_roms(roms, ["00"])
    for _ in range(prune.BULK_NIGHTS + 1):
        assert night(data, lib, ALL - {"00"}).results["kept"] == 1
    assert "00" in library.read_index(lib, "nes")
