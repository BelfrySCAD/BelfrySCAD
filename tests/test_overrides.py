"""The evaluator's "was overwritten" warning is dropped for appended lines
only, however the evaluator spells the temp file's path."""
import os

import pytest

from belfryscad import overrides, scad_temp


@pytest.fixture
def temp():
    path = overrides.write_temp("a = 1;\n", "a = 2;\n")
    yield path
    overrides.forget(path)
    scad_temp.remove(path)


@pytest.mark.parametrize("spell", [
    lambda p: p,                                    # absolute (evaluator < 1.64)
    os.path.basename,                               # relative to the main file
    lambda p: os.path.join("..", "dir", os.path.basename(p)),  # relative to the working dir
])
def test_an_appended_overwrite_is_dropped(temp, spell):
    msg = f'WARNING: "a" was assigned on line 1 but was overwritten in file {spell(temp)}, line 3'
    assert overrides.is_override_warning(msg)


def test_a_reassignment_in_the_script_still_warns(temp):
    msg = f'WARNING: "a" was assigned on line 1 but was overwritten in file {os.path.basename(temp)}, line 2'
    assert not overrides.is_override_warning(msg)
