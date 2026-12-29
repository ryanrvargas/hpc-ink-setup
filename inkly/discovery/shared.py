"""A shared folder where one person's cluster check saves the next person time.

Listing a cluster's modules is the slow part of a probe (a minute or more on a
large module tree). It is also the same for everyone on the cluster. So after a
full probe, Inkly can leave the module list in a folder every user can read, and
the next person with the same cluster fingerprint skips that step.

What is shared, and nothing else: the cluster name, the fingerprint, the Slurm
version, the module system and its search path, and the list of module names
with the site's default marks. No accounts, QOS, groups, job history, user
names or home paths are written. The people who read it work out everything
else themselves (programs, install folders, license groups, paths), so a file
someone else wrote can only change which module names are listed, never what
you are allowed to do.

The folder is ``/scratch/inkly-public/<cluster>/`` (the root can be changed
with ``INKLY_SHARED_CLUSTER_ROOT``). It is created open to all users with the
sticky bit, like ``/tmp``: anyone can add a file, and only a file's owner can
replace or delete it. Each person writes one file, named from their numeric
user ID. A file's owner is visible to anyone who lists the folder.

Readers are careful (see ``read_trusted``): regular files only, never through a
link, a size limit, only the newest few, only the same cluster and fingerprint,
every name checked, and a disagreement between files means "run your own check".
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from datetime import datetime, timezone

from inkly.discovery import environment


DEFAULT_ROOT = "/scratch/inkly-public"
ROOT_VARIABLE = "INKLY_SHARED_CLUSTER_ROOT"
KIND = "inkly-cluster-modules"
SCHEMA_VERSION = 1
MAX_FILES = 20
MAX_FILE_BYTES = 1024 * 1024
MAX_NAMES = 20000
FILE_NAME = re.compile(r"u-[0-9a-f]{12}\.json")
SLUG = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
MODULE_SYSTEMS = ("lmod", "environment-modules")
# Only these may appear in a shared file; anything else is dropped on reading.
MODULE_KEYS = ("system", "version", "listed_with", "modulepath", "names", "defaults")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def shared_root(environ=None) -> str:
    environ = os.environ if environ is None else environ
    root = environ.get(ROOT_VARIABLE) or DEFAULT_ROOT
    return root.rstrip("/") or "/"


def file_name(uid: int) -> str:
    """One file per person, named from their numeric user ID."""
    return "u-" + hashlib.sha256(f"inkly:{uid}".encode()).hexdigest()[:12] + ".json"


def payload(facts: dict, now=_now) -> dict | None:
    """What may be shared from a probe's cluster facts, or None if nothing may."""
    modules = facts.get("modules") or {}
    version = (facts.get("scheduler") or {}).get("version")
    if (
        not facts.get("fingerprint")
        or not SLUG.fullmatch(facts.get("cluster") or "")
        or modules.get("system") not in MODULE_SYSTEMS
        or not modules.get("names")
        or not version
    ):
        return None
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": KIND,
        "cluster": facts["cluster"],
        "fingerprint": facts["fingerprint"],
        "slurm_version": str(version),
        "shared_at": now(),
        "modules": {key: modules.get(key) for key in MODULE_KEYS},
    }


# --- Writing ----------------------------------------------------------------------


def _open_directory(path: str):
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def _make_open_directory(path: str, mkdir=os.mkdir, chmod=os.chmod) -> str | None:
    """Create ``path`` as an open sticky directory if missing; return a problem or None."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        try:
            mkdir(path, 0o1777)
            chmod(path, 0o1777)  # the umask may have removed bits
        except OSError as exc:
            return f"could not create {path} ({exc.strerror or exc})"
        return None
    except OSError as exc:
        return f"could not look at {path} ({exc.strerror or exc})"
    if not stat.S_ISDIR(info.st_mode):
        return f"{path} is not a folder"
    if info.st_mode & stat.S_IWOTH and not info.st_mode & stat.S_ISVTX:
        return f"{path} is open to everyone without the sticky bit, so Inkly will not write there"
    return None


def publish(
    facts: dict,
    *,
    root: str | None = None,
    uid: int | None = None,
    create: bool = True,
    now=_now,
    dry_run: bool = False,
) -> dict:
    """Leave this cluster's module list for others. Never raises for a refusal."""
    data = payload(facts, now)
    if data is None:
        return {"status": "nothing", "reason": "there is no module list to share"}
    root = root or shared_root()
    uid = os.getuid() if uid is None else uid
    folder = f"{root}/{data['cluster']}"
    target = f"{folder}/{file_name(uid)}"
    if dry_run:
        return {"status": "dry_run", "path": target, "payload": data}
    existing = _read_file(target)
    if (
        existing
        and existing.get("fingerprint") == data["fingerprint"]
        and existing.get("modules") == data["modules"]
    ):
        return {"status": "current", "path": target}
    for path in (root, folder):
        if not create and not os.path.isdir(path):
            return {"status": "missing", "reason": f"{path} does not exist"}
        problem = _make_open_directory(path)
        if problem:
            return {"status": "refused", "reason": problem}
    text = json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n"
    try:
        descriptor, temporary = tempfile.mkstemp(dir=folder, prefix=".inkly-")
    except OSError as exc:
        return {
            "status": "refused",
            "reason": f"cannot write in {folder} ({exc.strerror or exc})",
        }
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(temporary, 0o644)
        os.replace(temporary, target)
    except OSError as exc:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        return {
            "status": "refused",
            "reason": f"cannot write {target} ({exc.strerror or exc})",
        }
    return {"status": "published", "path": target}


# --- Reading ----------------------------------------------------------------------


def _read_file(path: str):
    """A shared file's JSON, if it is a small regular file; never follows a link."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
            return None
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(data) > MAX_FILE_BYTES:
        return None
    try:
        value = json.loads(data)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def clean_modules(raw) -> dict | None:
    """The module list from a shared file, with every value checked, or None."""
    if not isinstance(raw, dict) or raw.get("system") not in MODULE_SYSTEMS:
        return None
    names, defaults = raw.get("names"), raw.get("defaults")
    if not isinstance(names, list) or not 0 < len(names) <= MAX_NAMES:
        return None
    if not isinstance(defaults, list) or len(defaults) > MAX_NAMES:
        return None
    for name in names + defaults:
        if not isinstance(name, str) or not environment.MODULE_ARGUMENT.fullmatch(name):
            return None
    modulepath = raw.get("modulepath")
    if not isinstance(modulepath, list) or len(modulepath) > 200:
        return None
    for entry in modulepath:
        if (
            not isinstance(entry, str)
            or not entry.startswith("/")
            or ".." in entry.split("/")
        ):
            return None
        if len(entry) > 1000 or "\n" in entry or "{home}" in entry:
            return None
    known = set(names)
    version, listed_with = raw.get("version"), raw.get("listed_with")
    for text in (version, listed_with):
        if text is not None and (not isinstance(text, str) or len(text) > 200):
            return None
    return {
        "system": raw["system"],
        "version": version,
        "listed_with": listed_with,
        "modulepath": list(modulepath),
        "names": list(dict.fromkeys(names)),
        "defaults": [name for name in dict.fromkeys(defaults) if name in known],
    }


def read_trusted(
    cluster: str,
    fingerprint: str,
    *,
    root: str | None = None,
    max_files: int = MAX_FILES,
) -> dict:
    """The shared module list for this cluster and fingerprint, if it can be trusted.

    ``status`` is ``match`` (with ``modules``), ``none`` (nothing usable here),
    ``disagree`` (files with this fingerprint list different modules) or
    ``unreadable`` (the folder cannot be read). Only ``match`` may be used.
    """
    if not SLUG.fullmatch(cluster or ""):
        return {"status": "none", "files": 0}
    folder = f"{root or shared_root()}/{cluster}"
    try:
        directory = _open_directory(folder)
    except FileNotFoundError:
        return {"status": "none", "files": 0}
    except OSError:
        return {"status": "unreadable", "files": 0}
    try:
        entries = []
        for name in os.listdir(directory):
            if not FILE_NAME.fullmatch(name):
                continue
            try:
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                entries.append((info.st_mtime, name))
    except OSError:
        return {"status": "unreadable", "files": 0}
    finally:
        os.close(directory)
    entries.sort(reverse=True)
    found = []
    for _mtime, name in entries[:max_files]:
        raw = _read_file(f"{folder}/{name}")
        if (
            not raw
            or raw.get("kind") != KIND
            or raw.get("schema_version") != SCHEMA_VERSION
            or raw.get("cluster") != cluster
            or raw.get("fingerprint") != fingerprint
        ):
            continue
        modules = clean_modules(raw.get("modules"))
        if modules is not None:
            found.append((name, modules))
    if not found:
        return {"status": "none", "files": 0}
    first = json.dumps(found[0][1], sort_keys=True)
    if any(
        json.dumps(modules, sort_keys=True) != first for _name, modules in found[1:]
    ):
        return {"status": "disagree", "files": len(found)}
    return {"status": "match", "modules": found[0][1], "files": len(found)}
