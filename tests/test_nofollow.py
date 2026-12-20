"""Writes into folders a cloned repo controls must not follow a planted symlink."""
import os

import pytest

from belfryscad.docsgen.filehashes import FileHashes
from belfryscad.scad_literals import save_presets


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="no O_NOFOLLOW")
@pytest.mark.parametrize("write", [
    lambda p: save_presets(str(p), {"a": {"x": 1}}),
    lambda p: FileHashes(str(p)).save(),
])
def test_a_symlink_in_place_of_the_output_is_refused(tmp_path, write):
    victim = tmp_path / "victim"
    victim.write_text("keep")
    link = tmp_path / "out"
    link.symlink_to(victim)
    with pytest.raises(OSError):
        write(link)
    assert victim.read_text() == "keep"


def test_a_plain_file_is_still_written(tmp_path):
    p = tmp_path / "m.json"
    save_presets(str(p), {"a": {"x": 1}})
    assert '"x": "1"' in p.read_text() or '"x": 1' in p.read_text()
