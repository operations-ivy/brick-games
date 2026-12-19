import json
import sqlite3
import threading
import urllib.error
import urllib.request
from datetime import date, timedelta
from http.server import ThreadingHTTPServer

import pytest

from prometheus_client import REGISTRY

from brick_games import playlists, saves, saves_web

GAMES = {
    "a" * 16: {"id": "a" * 16, "system": "snes", "title": "Super Metroid", "files": ["snes/Super Metroid.smc"]},
    "b" * 16: {"id": "b" * 16, "system": "snes", "title": "Chrono Trigger", "files": ["snes/Chrono Trigger.smc"]},
    "c" * 16: {"id": "c" * 16, "system": "psx", "title": "Vagrant Story", "files": ["psx/Vagrant Story.chd"],
               "discs": 1},
}
METROID, CHRONO, VAGRANT = GAMES


@pytest.fixture
def store(tmp_path):
    shelf = playlists.Store(tmp_path)
    yield shelf
    shelf.close()


def system_of(game_id):
    return GAMES.get(game_id, {}).get("system")


def system_list(store, name, system, *games):
    playlist = store.create(name, playlists.SYSTEM, system)
    return store.edit_games(playlist["id"], games, [], system_of)


def test_two_playlists_of_one_system_flatten_into_one_dictionary_each_game_once(store):
    rpgs = system_list(store, "SNES RPGs", "snes", CHRONO)
    favourites = system_list(store, "SNES favourites", "snes", CHRONO, METROID)
    psx = system_list(store, "PS1", "psx", VAGRANT)
    inner = store.create("Inner", playlists.MIX)
    store.edit_children(inner["id"], [rpgs["id"], psx["id"]], [])
    trip = store.create("Road trip", playlists.MIX)
    store.edit_children(trip["id"], [inner["id"], favourites["id"]], [])

    flat = store.flatten(trip["id"], GAMES)
    assert list(flat["systems"]) == ["psx", "snes"]
    assert list(flat["systems"]["snes"]) == [CHRONO, METROID]  # by title
    assert flat["systems"]["snes"][CHRONO]["from"] == ["SNES favourites", "SNES RPGs"]
    assert flat["systems"]["psx"][VAGRANT] == {"title": "Vagrant Story", "files": ["psx/Vagrant Story.chd"],
                                               "discs": 1, "from": ["PS1"]}
    assert flat["games"] == 3 and flat["playlists"] == 5 and flat["missing"] == []


def test_a_mix_inside_another_by_two_paths_is_counted_once(store):
    snes = system_list(store, "SNES", "snes", METROID)
    inner = store.create("Inner", playlists.MIX)
    store.edit_children(inner["id"], [snes["id"]], [])
    outer = store.create("Outer", playlists.MIX)
    store.edit_children(outer["id"], [inner["id"], snes["id"]], [])
    flat = store.flatten(outer["id"], GAMES)
    assert flat["systems"]["snes"][METROID]["from"] == ["SNES"] and flat["playlists"] == 3


def test_a_mix_never_ends_up_inside_itself(store):
    top, middle, bottom = (store.create(name, playlists.MIX) for name in ("Top", "Middle", "Bottom"))
    store.edit_children(top["id"], [middle["id"]], [])
    store.edit_children(middle["id"], [bottom["id"]], [])
    with pytest.raises(playlists.Refused, match="inside itself"):
        store.edit_children(bottom["id"], [top["id"]], [])
    with pytest.raises(playlists.Refused, match="inside itself"):
        store.edit_children(top["id"], [top["id"]], [])
    # the refused edit left nothing behind, not even part of a batch
    other = store.create("Other", playlists.MIX)
    with pytest.raises(playlists.Refused):
        store.edit_children(bottom["id"], [other["id"], top["id"]], [])
    assert store.get(bottom["id"])["children"] == []


def test_games_must_be_the_playlists_system_and_in_the_catalog(store):
    snes = store.create("SNES", playlists.SYSTEM, "snes")
    with pytest.raises(playlists.Invalid, match="psx game"):
        store.edit_games(snes["id"], [VAGRANT], [], system_of)
    with pytest.raises(playlists.Invalid, match="catalog"):
        store.edit_games(snes["id"], ["f" * 16], [], system_of)
    mix = store.create("Mix", playlists.MIX)
    with pytest.raises(playlists.Invalid, match="holds playlists"):
        store.edit_games(mix["id"], [METROID], [], system_of)
    with pytest.raises(playlists.Invalid, match="holds games"):
        store.edit_children(snes["id"], [mix["id"]], [])


def test_names_are_unique_ignoring_case_and_spacing(store):
    store.create("SNES RPGs", playlists.SYSTEM, "snes")
    with pytest.raises(playlists.Refused, match="already called"):
        store.create("  snes   rpgs ", playlists.MIX)
    with pytest.raises(playlists.Invalid, match="needs a name"):
        store.create("   ", playlists.MIX)
    with pytest.raises(playlists.Invalid, match="needs its system"):
        store.create("No system", playlists.SYSTEM)


def test_a_playlist_in_a_mix_isnt_deleted_until_its_taken_out(store):
    snes = system_list(store, "SNES", "snes", METROID)
    mix = store.create("Mix", playlists.MIX)
    store.edit_children(mix["id"], [snes["id"]], [])
    with pytest.raises(playlists.Refused, match="still in Mix"):
        store.delete(snes["id"])
    store.edit_children(mix["id"], [], [snes["id"]])
    store.delete(snes["id"])
    store.delete(mix["id"])
    assert store.all() == []
    with pytest.raises(LookupError):
        store.get(snes["id"])


def test_a_game_gone_from_the_catalog_is_listed_as_missing_and_not_loaded(store):
    snes = system_list(store, "SNES", "snes", METROID, CHRONO)
    catalog = {key: game for key, game in GAMES.items() if key != CHRONO}
    flat = store.flatten(snes["id"], catalog)
    assert list(flat["systems"]["snes"]) == [METROID]
    assert flat["missing"] == [{"id": CHRONO, "system": "snes", "from": ["SNES"]}]


def test_playlists_persist_across_a_restart(tmp_path):
    first = playlists.Store(tmp_path)
    system_list(first, "SNES", "snes", METROID)
    first.close()
    again = playlists.Store(tmp_path)
    assert [(playlist["name"], playlist["games"]) for playlist in again.all()] == [("SNES", [METROID])]
    again.close()


def test_one_snapshot_a_day_and_only_the_newest_kept(store, monkeypatch):
    system_list(store, "SNES", "snes", METROID)
    monkeypatch.setattr(playlists, "SNAPSHOTS", 3)
    start = date(2026, 12, 1)
    for offset in range(5):
        assert store.snapshot(start + timedelta(days=offset)) is not None
    assert store.snapshot(start + timedelta(days=4)) is None  # today's is there
    kept = sorted(path.name for path in (store.folder / "snapshots").iterdir())
    assert kept == ["playlists-2026-12-03.db", "playlists-2026-12-04.db", "playlists-2026-12-05.db"]
    # a snapshot is a whole database with the playlists in it
    snapshot = sqlite3.connect(store.folder / "snapshots" / kept[-1])
    assert snapshot.execute("SELECT name FROM playlist").fetchall() == [("SNES",)]
    snapshot.close()


# Over HTTP, through the saves service


@pytest.fixture
def base(tmp_path):
    data, library = tmp_path / "data", tmp_path / "library"
    data.mkdir()
    library.mkdir()
    (data / "catalog.json").write_text(json.dumps({"games": list(GAMES.values()), "systems": []}))
    service = saves_web.Service(data, library, saves.MemoryLog())
    service.start()
    handler = type("PlaylistsHandler", (saves_web.Handler,), {"service": service})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()
    service.stop.set()
    service.playlists.close()


def call(base, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    with urllib.request.urlopen(urllib.request.Request(base + path, data=data)) as answer:
        return json.loads(answer.read())


def status(base, path, body):
    with pytest.raises(urllib.error.HTTPError) as error:
        call(base, path, body)
    return error.value.code


def test_the_api_builds_and_flattens_a_mix(base):
    snes = call(base, "/api/playlists", {"name": "SNES", "kind": "system", "system": "snes"})
    call(base, f"/api/playlists/{snes['id']}/games", {"add": [METROID, CHRONO]})
    mix = call(base, "/api/playlists", {"name": "Trip", "kind": "mix"})
    call(base, f"/api/playlists/{mix['id']}/children", {"add": [snes["id"]]})
    call(base, f"/api/playlists/{mix['id']}/rename", {"name": "Road trip"})

    listed = call(base, "/api/playlists")["playlists"]
    assert [(playlist["name"], playlist["parents"]) for playlist in listed] == [("Road trip", []), ("SNES", [mix["id"]])]
    flat = call(base, f"/api/playlists/{mix['id']}/flat")
    assert set(flat["systems"]["snes"]) == {METROID, CHRONO}

    assert status(base, f"/api/playlists/{snes['id']}/delete", {}) == 409
    assert status(base, f"/api/playlists/{mix['id']}/children", {"add": [mix["id"]]}) == 409
    assert status(base, f"/api/playlists/{snes['id']}/games", {"add": [VAGRANT]}) == 400
    assert status(base, "/api/playlists", {"name": "Nope", "kind": "system", "system": "n64"}) == 400
    assert status(base, f"/api/playlists/{snes['id']}/games", {"add": "not a list"}) == 400
    assert status(base, f"/api/playlists/{mix['id']}/children", {"add": [True]}) == 400
    assert status(base, "/api/playlists/999/flat", None) == 404
    assert call(base, f"/api/playlists/{mix['id']}/delete", {}) == {"deleted": mix["id"]}


def sample(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0


def test_every_edit_flatten_and_snapshot_is_counted(base):
    before_ok = sample("games_playlist_edits_total", action="create", result="ok")
    before_refused = sample("games_playlist_edits_total", action="delete", result="refused")
    before_added = sample("games_playlist_items_total", what="games", change="add")
    before_flattens = sample("games_playlist_flatten_seconds_count")
    before_found = sample("games_playlist_flattened_games_total", result="found")

    snes = call(base, "/api/playlists", {"name": "SNES", "kind": "system", "system": "snes"})
    call(base, f"/api/playlists/{snes['id']}/games", {"add": [METROID, CHRONO]})
    mix = call(base, "/api/playlists", {"name": "Mix", "kind": "mix"})
    call(base, f"/api/playlists/{mix['id']}/children", {"add": [snes["id"]]})
    assert status(base, f"/api/playlists/{snes['id']}/delete", {}) == 409
    call(base, f"/api/playlists/{mix['id']}/flat")

    assert sample("games_playlist_edits_total", action="create", result="ok") == before_ok + 2
    assert sample("games_playlist_edits_total", action="delete", result="refused") == before_refused + 1
    assert sample("games_playlist_items_total", what="games", change="add") == before_added + 2
    assert sample("games_playlist_flatten_seconds_count") == before_flattens + 1
    assert sample("games_playlist_flattened_games_total", result="found") == before_found + 2
    assert sample("games_playlists", kind="mix") == 1 and sample("games_playlist_games") == 2
    assert sample("games_playlist_links") == 1 and sample("games_playlist_db_bytes") > 0
    with urllib.request.urlopen(base + "/metrics") as answer:
        assert b"games_playlist_snapshots_total" in answer.read()
