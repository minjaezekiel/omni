"""Entry point for the self-contained `omni` and `opm` binaries.

A module of its own rather than `-m omnilang.cli`, because a frozen
bundle has no `-m`: PyInstaller needs one script to start from.

**One executable, two names.** `opm` is a separate *command* from `omni`
(ADR #69) but not a separate 130 MB bundle: the installer symlinks `opm`
to the same executable and the name it was invoked under picks the
entry point, the way busybox and git's builtins do. A second
PyInstaller EXE would duplicate the LLVM payload for a tool that never
compiles anything.
"""

import multiprocessing
import sys
from pathlib import Path

from omnilang.cli import main
from omnilang.opm import main as opm_main

if __name__ == "__main__":
    # Required in a frozen bundle on any platform that spawns rather
    # than forks, or a subprocess re-runs the whole CLI. Omni does not
    # use multiprocessing itself; a dependency might.
    multiprocessing.freeze_support()
    # The Windows installer's private way in; see windows_path.py.
    # Before the name dispatch, because the installer always invokes the
    # executable by its own name.
    if sys.argv[1:2] == ["--installer-path"]:
        from omnilang.windows_path import main as edit_path

        sys.exit(edit_path(sys.argv[2:]))
    invoked = Path(sys.argv[0]).name
    sys.exit(opm_main() if invoked.startswith("opm") else main())
