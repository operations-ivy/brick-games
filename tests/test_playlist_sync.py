import json
import posixpath
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from prometheus_client import REGISTRY

from brick_games import playlist_sync, saves, saves_agent, saves_web

ROOT = "/sd/ROMs"
FOLDERS = {"snes": f"{ROOT}/SNES", "psx": f"{ROOT}/PS1", "neogeo": f"{ROOT}/NeoGeo"}
SYSTEMS = [{"id": "snes", "exts": ["smc", "sfc"]}, {"id": "psx", "exts": ["chd", "cue", "pbp"]},
           {"id": "neogeo", "exts": ["zip"]}, {"id": "gba", "exts": ["gba"]}]
METROID = {"id": "a" * 16, "system": "snes", "title": "Super Metroid",
           "files": ["snes/S/Super Metroid (JU) [!].smc", "snes/Super Metroid (E).smc", "snes/S/Super Metroid.smc"]}
CHRONO = {"id": "b" * 16, "system": "snes", "title": "Chrono Trigger", "files": ["snes/Chrono Trigger (U) [!].smc"]}
MARIO = {"id": "c" * 16, "system": "snes", "title": "Super Mario World", "files": ["snes/Super Mario World (U) [!].smc"]}
FF7 = {"id": "d" * 16, "system": "psx", "title": "Final Fantasy VII",
       "files": ["psx/Final Fantasy VII (USA) (Disc 1).chd", "psx/Final Fantasy VII (USA) (Disc 2).chd"]}
SOTN = {"id": "e" * 16, "system": "psx", "title": "Castlevania - Symphony of the Night",
        "files": ["psx/Castlevania - Symphony of the Night.cue"]}
BASEBALL = {"id": "f" * 16, "system": "neogeo", "title": "2020 Super Baseball", "set": "2020bb",
            "files": ["neogeo/roms/2020bba.zip", "neogeo/roms/2020bb.zip"]}
ZELDA = {"id": "1" * 16, "system": "gba", "title": "Zelda - The Minish Cap", "files": ["gba/Minish Cap (USA).gba"]}
CATALOG = {"systems": SYSTEMS, "games": [METROID, CHRONO, MARIO, FF7, SOTN, BASEBALL, ZELDA]}


def flat_of(*games):
    systems: dict[str, dict] = {}
    for game in games:
        systems.setdefault(game["system"], {})[game["id"]] = {"title": game["title"]}
    return {"systems": systems, "missing": []}


@pytest.fixture
def share(tmp_path):
    root = tmp_path / "roms"
    for game in CATALOG["games"]:
        for rel in game["files"]:
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(rel.encode() * 10)
    (root / "psx" / "Castlevania - Symphony of the Night.cue").write_text(
        'FILE "Castlevania - Symphony of the Night (Track 1).bin" BINARY\n  TRACK 01 MODE2/2352\n'
        'FILE "Castlevania - Symphony of the Night (Track 2).bin" BINARY\n  TRACK 02 AUDIO\n')
    for track in (1, 2):
        (root / "psx" / f"Castlevania - Symphony of the Night (Track {track}).bin").write_bytes(b"track" * 100)
    return root


class FakeDevice(playlist_sync.Device):
    """A card in memory: path -> bytes."""

    def __init__(self, files: dict[str, bytes] | None = None, free: int = 64 << 30, fail: str = "") -> None:
        self.card = dict(files or {})
        self.space = free
        self.fail = fail  # a file name whose copy fails
        self.log: list[str] = []

    def files(self, folder):
        return [(path, len(data)) for path, data in sorted(self.card.items()) if posixpath.dirname(path) == folder]

    def read_text(self, path):
        return self.card[path].decode()

    def free(self, folder):
        return self.space

    def push(self, source, dest):
        if posixpath.basename(dest) == self.fail:
            raise OSError("the share dropped")
        self.log.append(f"push {posixpath.basename(dest)}")
        self.card[dest] = Path(source).read_bytes()

    def remove(self, paths):
        self.log.append(f"rm {len(paths)}")
        for path in paths:
            self.card.pop(path, None)


def planned(device, share, *games):
    on_device = {system: device.files(folder) for system, folder in FOLDERS.items()}
    return playlist_sync.plan(flat_of(*games), CATALOG, saves_agent.Games(CATALOG), FOLDERS, on_device, share)


@pytest.mark.parametrize("game,chosen", [
    (METROID, ["snes/S/Super Metroid (JU) [!].smc"]),  # verified first
    ({**METROID, "files": ["snes/X (E).smc", "snes/X (U).smc", "snes/X (J).smc"]}, ["snes/X (U).smc"]),
    ({**METROID, "files": ["snes/X (U) [b1].smc", "snes/X (E).smc"]}, ["snes/X (E).smc"]),  # never a bad dump
    ({**METROID, "files": ["snes/A/X.smc", "snes/X.smc"]}, ["snes/X.smc"]),  # one path per file name
    (FF7, FF7["files"]),  # every disc
    ({**FF7, "files": ["psx/MGS (USA) (Disc 1).chd", "psx/MGS (USA) (Disc 1) (Rev 1).chd"]},
     ["psx/MGS (USA) (Disc 1) (Rev 1).chd"]),
    (BASEBALL, ["neogeo/roms/2020bb.zip"]),  # the parent set
    ({**BASEBALL, "set": None}, ["neogeo/roms/2020bb.zip"]),  # before the scan named it: the shortest
])
def test_one_copy_of_each_game(game, chosen):
    exts = next(system["exts"] for system in SYSTEMS if system["id"] == game["system"])
    assert playlist_sync.choose(game, exts) == chosen


@pytest.mark.parametrize(("name", "kept"), [
    ("neogeo.zip", True), ("neogeo (2).zip", True), ("uni-bios.zip", True), ("PGM.zip", True),
    ("skns.zip", True), ("gg-bios.zip", True), ("2020bb.zip", False), ("NBA Jam.smc", False),
])
def test_protected(name, kept):
    assert playlist_sync.protected(name) is kept


def test_track_names():
    cue = 'FILE "a (Track 1).bin" BINARY\nFILE b.bin BINARY\nFILE "a (Track 1).bin" BINARY\n'
    assert playlist_sync.track_names("x.cue", cue) == ["a (Track 1).bin", "b.bin"]
    gdi = '3\n1 0 4 2352 track01.bin 0\n2 600 0 2352 "track 02.raw" 0\n3 45000 4 2352 track03.bin 0\n'
    assert playlist_sync.track_names("x.gdi", gdi) == ["track01.bin", "track 02.raw", "track03.bin"]


def test_the_plan_keeps_the_playlist_and_the_bios_and_deletes_the_rest(share):
    device = FakeDevice({
        f"{ROOT}/SNES/Super Metroid (U).sfc": b"m",  # the playlist's, under another name: kept
        f"{ROOT}/SNES/Super Mario World.smc": b"x" * 10,  # not in it: deleted
        f"{ROOT}/SNES/Super Mario World.srm": b"save",  # a save beside it: not a game file
        f"{ROOT}/SNES/.Chrono Trigger (U) [!].smc.part": b"half",  # a copy cut short: ignored
        f"{ROOT}/NeoGeo/neogeo.zip": b"bios",  # the BIOS: no game, kept
        f"{ROOT}/NeoGeo/uni-bios 1.3.zip": b"bios",  # another BIOS: kept
        f"{ROOT}/SNES/NBA Jam.smc": b"z" * 3,  # no game the catalog knows: a strict mirror deletes it
        f"{ROOT}/NeoGeo/2020bb.zip": b"y" * 5,  # a system the playlist leaves out: deleted
        f"{ROOT}/SNES/saves/Super Mario World.smc": b"deeper",  # a subfolder: never looked in
    })
    the_plan = planned(device, share, METROID, CHRONO, FF7, ZELDA)
    assert the_plan.present == 1 and the_plan.listed == 4
    assert [copy.title for copy in the_plan.copies] == ["Final Fantasy VII", "Chrono Trigger"]
    assert [dest for copy in the_plan.copies for _, dest, _ in copy.files] == [
        f"{ROOT}/PS1/Final Fantasy VII (USA) (Disc 1).chd", f"{ROOT}/PS1/Final Fantasy VII (USA) (Disc 2).chd",
        f"{ROOT}/SNES/Chrono Trigger (U) [!].smc"]
    assert [(entry.title, entry.paths, entry.size) for entry in the_plan.deletes] == [
        ("2020 Super Baseball", [f"{ROOT}/NeoGeo/2020bb.zip"], 5),
        ("NBA Jam.smc", [f"{ROOT}/SNES/NBA Jam.smc"], 3),
        ("Super Mario World", [f"{ROOT}/SNES/Super Mario World.smc"], 10)]
    assert sorted(the_plan.unknown) == [f"{ROOT}/NeoGeo/neogeo.zip", f"{ROOT}/NeoGeo/uni-bios 1.3.zip"]
    assert the_plan.no_folder == {"gba": 1}  # no GBA folder on this device


def test_a_strict_mirror_keeps_one_copy_of_a_game_with_all_its_discs(share):
    device = FakeDevice({
        f"{ROOT}/SNES/Super Metroid (U).sfc": b"m",  # USA: the best-ranked copy here, kept
        f"{ROOT}/SNES/Super Metroid (E).smc": b"e" * 4,  # the same game again: deleted
        f"{ROOT}/PS1/Final Fantasy VII (USA) (Disc 1).chd": b"1",  # one copy, two discs: both kept
        f"{ROOT}/PS1/Final Fantasy VII (USA) (Disc 2).chd": b"2",
    })
    the_plan = planned(device, share, METROID, FF7)
    assert the_plan.present == 2 and the_plan.copies == []
    assert [(entry.title, entry.paths, entry.size) for entry in the_plan.deletes] == [
        ("Super Metroid (another copy)", [f"{ROOT}/SNES/Super Metroid (E).smc"], 4)]


def test_an_arcade_game_keeps_only_its_parent_set():
    files = [(f"{ROOT}/NeoGeo/2020bb.zip", 1), (f"{ROOT}/NeoGeo/2020bba.zip", 1)]
    assert playlist_sync.extra_copies(BASEBALL, files, ["zip"]) == [(f"{ROOT}/NeoGeo/2020bba.zip", 1)]


def test_copies_tied_but_for_their_names_all_stay():
    tetris = {"id": "3" * 16, "system": "nes", "title": "Tetris",
              "files": ["nes/Tetris (BPS).nes", "nes/Tetris (Nintendo).nes", "nes/Tetris (Tengen).nes"]}
    on_device = [(f"{ROOT}/NES/Tetris (Nintendo).nes", 1), (f"{ROOT}/NES/Tetris (Tengen).nes", 1),
                 (f"{ROOT}/NES/Tetris (Nintendo) [b1].nes", 1)]
    assert playlist_sync.extra_copies(tetris, on_device, ["nes"]) == [(f"{ROOT}/NES/Tetris (Nintendo) [b1].nes", 1)]
    with_bps = [(f"{ROOT}/NES/Tetris (BPS).nes", 1), *on_device]  # the copy a load picks: the others tie it
    assert playlist_sync.extra_copies(tetris, with_bps, ["nes"]) == [(f"{ROOT}/NES/Tetris (Nintendo) [b1].nes", 1)]


def test_a_playlist_game_whose_name_two_games_share_is_never_a_stray(share):
    # the RG476H's backfire.zip (2026-12-20): "backfire" is two arcade games' name, so the
    # match is None; the file is where the game's copy would go, so it's the game's, kept
    named = {**METROID, "files": ["snes/S/Super Metroid.smc"]}
    # another game titled the same, so the name "Super Metroid" matches two games
    shadow = {"id": "2" * 16, "system": "snes", "title": "Super Metroid", "files": ["snes/Other.smc"]}
    catalog = {**CATALOG, "games": [named if game is METROID else game for game in CATALOG["games"]] + [shadow]}
    games = saves_agent.Games(catalog)
    (share / "snes/Other.smc").write_bytes(b"o")
    device = FakeDevice({f"{ROOT}/SNES/Super Metroid.smc": b"m"})
    on_device = {system: device.files(folder) for system, folder in FOLDERS.items()}
    the_plan = playlist_sync.plan(flat_of(named), catalog, games, FOLDERS, on_device, share)
    assert games.match("Super Metroid", "snes") is None
    assert the_plan.deletes == [] and the_plan.copies == [] and the_plan.present == 1


def test_a_load_deletes_first_takes_tracks_along_and_copies_a_sheet_with_its_tracks(share):
    device = FakeDevice({
        f"{ROOT}/PS1/Old Game.cue": b'FILE "Old Game (Track 1).bin" BINARY\n',
        f"{ROOT}/PS1/Old Game (Track 1).bin": b"t" * 50,
    })
    catalog_old = {"id": "9" * 16, "system": "psx", "title": "Old Game", "files": ["psx/Old Game.cue"]}
    CATALOG["games"].append(catalog_old)
    try:
        the_plan = planned(device, share, SOTN)
        done = {"copied_games": [], "deleted_games": [], "failures": []}
        moved = dict.fromkeys(("copied", "deleted", "failed", "bytes_copied", "bytes_deleted"), 0)
        assert playlist_sync.apply(device, the_plan, device.space, done, moved, lambda line: None) == "ok"
    finally:
        CATALOG["games"].remove(catalog_old)
    assert device.log[0] == "rm 2"  # the old .cue and its track, before any copy
    assert sorted(posixpath.basename(path) for path in device.card) == [
        "Castlevania - Symphony of the Night (Track 1).bin", "Castlevania - Symphony of the Night (Track 2).bin",
        "Castlevania - Symphony of the Night.cue"]
    assert moved["copied"] == 3 and moved["deleted"] == 2 and done["copied_games"] == [
        "Castlevania - Symphony of the Night (psx)"]


def test_nothing_is_copied_when_it_wont_fit(share):
    device = FakeDevice(free=playlist_sync.SLACK)  # only the slack: no room at all
    the_plan = planned(device, share, CHRONO)
    done = {"copied_games": [], "deleted_games": [], "failures": []}
    moved = dict.fromkeys(("copied", "deleted", "failed", "bytes_copied", "bytes_deleted"), 0)
    assert playlist_sync.apply(device, the_plan, device.space, done, moved, lambda line: None) == "failed"
    assert device.card == {} and "need" in done["failures"][0]


def test_a_failed_disc_takes_back_the_games_other_discs(share):
    device = FakeDevice(fail="Final Fantasy VII (USA) (Disc 2).chd")
    the_plan = planned(device, share, FF7, CHRONO)
    done = {"copied_games": [], "deleted_games": [], "failures": []}
    moved = dict.fromkeys(("copied", "deleted", "failed", "bytes_copied", "bytes_deleted"), 0)
    assert playlist_sync.apply(device, the_plan, device.space, done, moved, lambda line: None) == "partial"
    assert sorted(posixpath.basename(path) for path in device.card) == ["Chrono Trigger (U) [!].smc"]
    assert moved["failed"] == 1 and done["copied_games"] == ["Chrono Trigger (snes)"]


# A whole run, through the saves service


@pytest.fixture
def service(tmp_path, monkeypatch):
    data, library = tmp_path / "data", tmp_path / "library"
    data.mkdir()
    library.mkdir()
    (data / "catalog.json").write_text(json.dumps(CATALOG))
    saves_service = saves_web.Service(data, library, saves.MemoryLog())
    saves_service.config = {"rg476h": {"name": "RG476H", "roots": [], "rom_root": ROOT,
                                       "rom_folders": {"snes": "SNES", "psx": "PS1", "neogeo": "NeoGeo"}},
                            "brick9000": {"name": "brick9000", "roots": []}}
    saves_service.start()
    handler = type("SyncHandler", (saves_web.Handler,), {"service": saves_service})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    real = saves_agent.Server.json

    def json_(self, method, path, body=None, query=None):  # the page's catalog, served here
        return CATALOG if path == "/api/catalog" else real(self, method, path, body, query)

    monkeypatch.setattr(saves_agent.Server, "json", json_)
    yield saves_agent.Server(f"http://127.0.0.1:{server.server_address[1]}")
    server.shutdown()
    server.server_close()
    saves_service.stop.set()
    saves_service.playlists.close()


def post(api, path, body):
    return api.json("POST", path, json.dumps(body).encode())


def test_a_run_dry_then_applied_reports_and_counts_what_moved(service, share):
    snes = post(service, "/api/playlists", {"name": "SNES", "kind": "system", "system": "snes"})
    post(service, f"/api/playlists/{snes['id']}/games", {"add": [CHRONO["id"]]})
    devices = service.json("GET", "/api/playlists/devices")["devices"]
    assert list(devices) == ["rg476h"] and devices["rg476h"]["playlist"] is None  # brick9000 has no ROM folders
    with pytest.raises(SystemExit, match="no playlist"):
        playlist_sync.sync(service, FakeDevice(), "rg476h", share, False, say=lambda line: None)
    post(service, "/api/playlists/devices/rg476h", {"playlist": snes["id"]})

    device = FakeDevice({f"{ROOT}/SNES/Super Mario World (U) [!].smc": b"x" * 7})
    before = REGISTRY.get_sample_value("games_playlist_device_files_total",
                                       {"device": "rg476h", "action": "copied"}) or 0
    assert playlist_sync.sync(service, device, "rg476h", share, False, say=lambda line: None) == 0
    assert list(device.card) == [f"{ROOT}/SNES/Super Mario World (U) [!].smc"]  # a dry run changes nothing
    assert playlist_sync.sync(service, device, "rg476h", share, True, say=lambda line: None) == 0
    assert list(device.card) == [f"{ROOT}/SNES/Chrono Trigger (U) [!].smc"]

    loads = service.json("GET", "/api/playlists/devices/rg476h/loads")["loads"]
    assert [(load["applied"], load["result"]) for load in loads] == [(True, "ok"), (False, "ok")]
    assert loads[0]["report"]["counts"]["copied"] == 1 and loads[0]["report"]["deleted_games"] == [
        "Super Mario World (snes)"]
    assert REGISTRY.get_sample_value("games_playlist_device_files_total",
                                     {"device": "rg476h", "action": "copied"}) == before + 1
    assert REGISTRY.get_sample_value("games_playlist_device_games", {"device": "rg476h", "state": "on_device"}) == 1
    # a playlist a device holds isn't deleted from under it
    with pytest.raises(urllib.error.HTTPError) as refused:
        post(service, f"/api/playlists/{snes['id']}/delete", {})
    assert refused.value.code == 409


@pytest.mark.parametrize("body", [
    {"playlist": None, "applied": True, "result": "ok", "counts": {}},
    {"playlist": None, "applied": "yes", "result": "ok",
     "counts": dict.fromkeys(saves_web.LOAD_COUNTS, 0)},
    {"playlist": None, "applied": True, "result": "fine", "counts": dict.fromkeys(saves_web.LOAD_COUNTS, 0)},
    {"playlist": None, "applied": True, "result": "ok", "counts": dict.fromkeys(saves_web.LOAD_COUNTS, -1)},
])
def test_a_bad_report_is_refused(service, body):
    with pytest.raises(urllib.error.HTTPError) as refused:
        post(service, "/api/playlists/devices/rg476h/loads", body)
    assert refused.value.code == 400


def test_only_handhelds_take_a_playlist(service):
    with pytest.raises(urllib.error.HTTPError) as refused:
        post(service, "/api/playlists/devices/brick9000", {"playlist": None})
    assert refused.value.code == 404
