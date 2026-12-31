"""Where ORCA is on this cluster: your own copy, or a module discovery found.

ORCA's license is personal, so some sites ask each researcher to install it
themselves. ``ink cluster orca /full/path/orca`` remembers such a copy in
``~/.inkly/programs/orca.json``; it is used before any module.
"""

from __future__ import annotations

import os
from pathlib import Path
import stat

from inkly.core.storage import private_directory
from inkly.discovery import store
from inkly.orca.sbatch import OrcaInstall


NOT_FOUND = (
    "ORCA was not found on this cluster. If you installed it yourself, run "
    "`ink cluster orca /full/path/to/orca` on the HPC (add --module for the "
    "OpenMPI it needs). If it is a module, run `ink cluster probe` first"
)


def programs_dir() -> Path:
    return Path.home() / ".inkly" / "programs"


def check(executable: str, modules=()) -> OrcaInstall:
    """Validate a personal copy: the real program, runnable, not others' to edit."""
    path = os.path.realpath(os.path.expanduser(executable))
    if os.path.isdir(path):
        path = os.path.join(path, "orca")
    install = OrcaInstall(tuple(modules), path)
    folder = os.path.dirname(path)
    if not os.path.isfile(path) or not os.access(path, os.X_OK):
        raise ValueError(f"No runnable orca is at {path}")
    if not os.access(os.path.join(folder, "orca_2mkl"), os.X_OK):
        raise ValueError(
            f"{path} is not the ORCA quantum chemistry program (orca_2mkl is not "
            "beside it)"
        )
    for name in (path, folder):
        if os.stat(name).st_mode & stat.S_IWOTH:
            raise ValueError(f"Anyone on the cluster can change {name}; fix that first")
    return install


def remember(install: OrcaInstall) -> Path:
    return store._write(
        private_directory(programs_dir()),
        "orca.json",
        {
            "schema_version": 1,
            "executable": install.executable,
            "modules": list(install.modules),
        },
    )


def forget() -> bool:
    try:
        (programs_dir() / "orca.json").unlink()
    except FileNotFoundError:
        return False
    return True


def personal() -> OrcaInstall | None:
    directory = programs_dir()
    data = store._read(directory / "orca.json") if directory.is_dir() else None
    if not data or not isinstance(data.get("executable"), str):
        return None
    modules = data.get("modules")
    return OrcaInstall(
        tuple(modules) if isinstance(modules, list) else (), data["executable"]
    )


def find(facts: dict | None) -> OrcaInstall:
    """Your own copy if you named one, else the module discovery found."""
    own = personal()
    if own is not None:
        return own
    found = ((facts or {}).get("programs") or {}).get("orca") or {}
    if not found.get("default"):
        raise ValueError(NOT_FOUND)
    needs = [name for name in found.get("needs") or [] if name != found["default"]]
    return OrcaInstall((*needs, found["default"]))
