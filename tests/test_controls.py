"""The Batocera controls guide (controls.yaml): every button, emulator and answer in it is a real one."""

import json
import re

import pytest
import yaml

from brick_games.web import CONTROLS_FILE, controls_entity

GUIDE = yaml.safe_load(CONTROLS_FILE.read_text())
ACTIONS = [action for section in GUIDE["sections"] for action in section["actions"]]
NAMES = [action["do"] for action in ACTIONS]


@pytest.mark.parametrize("action", ACTIONS, ids=NAMES)
def test_an_action_says_what_to_press(action):
    assert set(action) <= {"do", "press", "steps", "only", "instead", "note", "words"}
    assert ("press" in action) != ("steps" in action)


@pytest.mark.parametrize("action", ACTIONS, ids=NAMES)
def test_an_action_that_not_every_emulator_has_says_what_to_do_instead(action):
    assert ("only" in action) == ("instead" in action)
    assert set(action.get("only", [])) <= set(GUIDE["emulators"])


def test_every_button_named_is_on_the_controller():
    named = set(re.findall(r"\[([A-Z0-9]+)\]", json.dumps(GUIDE["sections"])))
    assert named <= set(GUIDE["buttons"])


def test_each_action_is_listed_once():
    assert len(NAMES) == len(set(NAMES))


@pytest.mark.parametrize("section", GUIDE["sections"], ids=lambda section: section["title"])
def test_a_section_for_some_emulators_names_real_ones(section):
    assert set(section.get("emulators", [])) <= set(GUIDE["emulators"])


def test_the_page_gets_the_same_guide():
    assert json.loads(controls_entity().body) == GUIDE
