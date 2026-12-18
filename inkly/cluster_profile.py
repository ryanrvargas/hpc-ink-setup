from __future__ import annotations

import fnmatch
import os
from pathlib import Path
import socket
import stat

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


PROFILE_DIR = Path(__file__).resolve().parent / "cluster_profiles"


def user_profile_dir() -> Path:
    """Where a person keeps profiles for clusters that Inkly does not ship."""
    return Path.home() / ".inkly" / "cluster_profiles"


def _load_profile(path: Path) -> dict:
    """Load one trusted cluster profile from TOML."""
    with path.open("rb") as handle:
        profile = tomllib.load(handle)

    profile["_profile_path"] = str(path)
    return profile


def _owned_and_private(path: Path) -> bool:
    """Only the current user may have written a profile they rely on."""
    try:
        info = path.stat()
    except OSError:
        return False
    return info.st_uid == os.getuid() and not info.st_mode & (
        stat.S_IWGRP | stat.S_IWOTH
    )


def _match_hostname(paths, hostname: str) -> dict | None:
    for path in paths:
        try:
            profile = _load_profile(path)
        except (OSError, ValueError):
            continue

        patterns = profile.get("host_patterns", [])
        if not isinstance(patterns, list):
            continue

        if any(
            fnmatch.fnmatch(hostname, str(pattern).casefold()) for pattern in patterns
        ):
            return profile

    return None


def _user_profiles() -> list[Path]:
    directory = user_profile_dir()
    if not directory.is_dir() or not _owned_and_private(directory):
        return []
    return [
        path
        for path in sorted(directory.glob("*.toml"))
        if path.is_file() and not path.is_symlink() and _owned_and_private(path)
    ]


def resolve_cluster_profile() -> dict | None:
    """
    Find the trusted profile for the current cluster.

    Resolution order:
    1. INKLY_CLUSTER_PROFILE - explicit file path
    2. INKLY_CLUSTER_PROFILE_NAME - bundled profile name, then the user's own
    3. automatic hostname matching against bundled profiles' host_patterns
    4. automatic hostname matching against the user's own profiles in
       ~/.inkly/cluster_profiles/, for clusters Inkly does not ship

    Bundled profiles are reviewed, so they win for the clusters they cover.
    The user's own profiles are read only if the user owns them and neither
    they nor their directory can be written by group or others.
    """
    explicit_path = os.environ.get("INKLY_CLUSTER_PROFILE", "").strip()
    if explicit_path:
        path = Path(explicit_path).expanduser()
        if path.is_file():
            return _load_profile(path)
        return None

    explicit_name = os.environ.get("INKLY_CLUSTER_PROFILE_NAME", "").strip()
    if explicit_name:
        path = PROFILE_DIR / f"{explicit_name}.toml"
        if path.is_file():
            return _load_profile(path)
        for path in _user_profiles():
            if path.stem == explicit_name:
                return _load_profile(path)
        return None

    hostname = socket.gethostname().casefold()

    bundled = _match_hostname(sorted(PROFILE_DIR.glob("*.toml")), hostname)
    if bundled is not None:
        return bundled
    return _match_hostname(_user_profiles(), hostname)
