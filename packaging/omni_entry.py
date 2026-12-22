"""Entry point for the self-contained `omni` binary.

A module of its own rather than `-m omnilang.cli`, because a frozen
bundle has no `-m`: PyInstaller needs one script to start from.
"""

import multiprocessing
import sys

from omnilang.cli import main

if __name__ == "__main__":
    # Required in a frozen bundle on any platform that spawns rather
    # than forks, or a subprocess re-runs the whole CLI. Omni does not
    # use multiprocessing itself; a dependency might.
    multiprocessing.freeze_support()
    # The Windows installer's private way in; see windows_path.py.
    if sys.argv[1:2] == ["--installer-path"]:
        from omnilang.windows_path import main as edit_path

        sys.exit(edit_path(sys.argv[2:]))
    sys.exit(main())
