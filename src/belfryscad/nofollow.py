"""``open(path, "w", opener=nofollow)``: write a file but never through a
symlink at ``path``.

Docs builds and preset saves write fixed names into folders that may come from
a cloned repo, and git checks out symlinks. Without this, a ``TOC.md`` link to
``~/.bashrc`` gets overwritten with text the repo chose. A symlinked leaf now
fails with ELOOP. Windows has no O_NOFOLLOW; git there checks symlinks out as
plain files unless the user enabled them.
"""
import os


def nofollow(path, flags):
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o666)
