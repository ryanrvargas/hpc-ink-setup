"""Where probe results live: private files in ~/.inkly/cluster/.

``<cluster>.json`` holds the cluster facts and ``<cluster>.user.json`` your
access. Both are written atomically, readable only by you, in a folder only
you can use. ``hosts.json`` remembers which cluster each login host belongs to,
so ``ink cluster show`` can find the right files without probing again.
"""

from __future__ import annotations

import json
import os
import re
import socket
import tempfile
from pathlib import Path

from inkly.core.storage import private_directory, private_open


SLUG = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
MAX_FILE_BYTES = 16 * 1024 * 1024


def cluster_dir() -> Path:
    return Path.home() / ".inkly" / "cluster"


def _write(directory: Path, name: str, data: dict) -> Path:
    path = directory / name
    descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=f".{name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return path


def _read(path: Path) -> dict | None:
    try:
        descriptor = private_open(path, os.O_RDONLY)
    except (FileNotFoundError, PermissionError):
        return None
    with os.fdopen(descriptor, "rb") as handle:
        data = handle.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        return None
    try:
        value = json.loads(data)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def save(facts: dict, access: dict, hostname: str | None = None) -> tuple[Path, Path]:
    """Save both records and remember this host's cluster; return their paths."""
    slug = facts.get("cluster", "")
    if not SLUG.fullmatch(slug):
        raise ValueError("Unexpected cluster name")
    directory = private_directory(cluster_dir())
    facts_path = _write(directory, f"{slug}.json", facts)
    access_path = _write(directory, f"{slug}.user.json", access)
    hosts = _read(directory / "hosts.json") or {}
    hosts[(hostname or socket.getfqdn()).lower()] = slug
    _write(directory, "hosts.json", hosts)
    return facts_path, access_path


def load(slug: str | None = None, hostname: str | None = None):
    """(facts, access) for a cluster: by name, by this host, or the only one."""
    directory = cluster_dir()
    if not directory.is_dir():
        return None, None
    if slug is None:
        hosts = _read(directory / "hosts.json") or {}
        slug = hosts.get((hostname or socket.getfqdn()).lower())
    if slug is None:
        saved = sorted(
            path.name[: -len(".json")]
            for path in directory.glob("*.json")
            if not path.name.endswith(
                (".user.json", ".recipes.json", ".interpreted.json")
            )
            and path.name != "hosts.json"
        )
        if len(saved) != 1:
            return None, None
        slug = saved[0]
    if not SLUG.fullmatch(slug):
        return None, None
    facts = _read(directory / f"{slug}.json")
    if facts is not None:
        # Imported here: it needs Unix-only modules, and Desktop on Windows
        # imports this file without ever reading a saved cluster check.
        from inkly.discovery import interpret

        # Answers the person confirmed fill gaps the probe left; they apply only
        # to the cluster state they were checked against.
        facts = interpret.apply_answers(facts, load_interpretation(slug))
    access = _read(directory / f"{slug}.user.json")
    gaussian = ((facts or {}).get("programs") or {}).get("gaussian") or {}
    if (
        access is not None
        and gaussian.get("source") == "interpreter"
        and gaussian.get("license_group")
        and "gaussian_license" not in access
    ):
        # The model named the license group after the probe ran; whether you
        # belong to it was worked out when you confirmed the answer.
        saved = (load_interpretation(slug) or {}).get("answers") or {}
        details = (saved.get("gaussian_license_group") or {}).get("details") or {}
        access = dict(access, gaussian_license=details.get("member") is True)
    return facts, access


def load_recipes(slug: str) -> dict:
    """What has actually run on this cluster: ``{"programs": {name: record}}``."""
    if not SLUG.fullmatch(slug):
        return {"programs": {}}
    directory = cluster_dir()
    data = _read(directory / f"{slug}.recipes.json") if directory.is_dir() else None
    programs = (data or {}).get("programs")
    return {"programs": programs if isinstance(programs, dict) else {}}


def record_run(slug: str, program: str, module: str, when: str) -> Path:
    """Remember that ``program`` ran correctly here with this module."""
    if not SLUG.fullmatch(slug) or not SLUG.fullmatch(program):
        raise ValueError("Unexpected cluster or program name")
    recipes = load_recipes(slug)
    recipes["programs"][program] = {"module": module, "level": "ran", "ran_at": when}
    recipes["schema_version"] = 1
    return _write(private_directory(cluster_dir()), f"{slug}.recipes.json", recipes)


def load_interpretation(slug: str) -> dict | None:
    """The answers the person confirmed from the interpreter, if any."""
    if not SLUG.fullmatch(slug):
        return None
    directory = cluster_dir()
    return _read(directory / f"{slug}.interpreted.json") if directory.is_dir() else None


def save_interpretation(slug: str, record: dict) -> Path:
    """Keep confirmed interpreter answers (private, like the probe files)."""
    if not SLUG.fullmatch(slug):
        raise ValueError("Unexpected cluster name")
    return _write(private_directory(cluster_dir()), f"{slug}.interpreted.json", record)
