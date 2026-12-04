"""Middle Manager control plane.

A lightweight, local framework for directing autonomous software work across one
or more Git repositories. The commit history and merged pull requests are the
record of its state.
"""

import os as _os

__version__ = "0.0.0"

# Replace refs (`git replace`) are shared by every worktree of a clone, so one made in
# any worker's worktree would change what mm's own git calls read: the diff a review
# shows, the parents and tree the merge proof checks. Git reads objects as they are
# when this is set, for mm and every process it starts.
_os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"
