"""File helpers shared by rule modules."""

import os
import pathlib
import subprocess  # ruff: ignore[S404]


def is_executable(charm_dir: pathlib.Path, relative: str) -> bool:
    """Return whether ``relative`` is executable.

    Inside a git repository the mode git has recorded (``100755``) is what
    ends up in the packed charm, and is unaffected by ``core.fileMode=false``
    or a filesystem without permission bits. Otherwise use the filesystem.
    """
    try:
        result = subprocess.run(  # ruff: ignore[S603]
            ["git", "ls-files", "-s", "--", relative],  # ruff: ignore[S607]
            cwd=charm_dir,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        result = None
    if result is not None and result.returncode == 0 and result.stdout.strip():
        mode = result.stdout.split()[0]
        # A symlink (120000) runs if its target does, which git doesn't
        # record, so that falls through to the filesystem.
        if mode != "120000":
            return mode == "100755"
    return os.access(charm_dir / relative, os.X_OK)
