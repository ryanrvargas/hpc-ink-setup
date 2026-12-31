"""Read-only checks outside Slurm: modules, program installs, groups, storage.

``module`` is a shell function, so module queries run a fixed script in a login
shell. The only value ever passed in is a module name that discovery itself
found, checked against a strict pattern and given as a positional argument,
never pasted into the script. Nothing here writes anywhere.
"""

from __future__ import annotations

import grp
import os
import re
import shutil
import stat as stat_module
import subprocess
import tempfile
from dataclasses import dataclass
from types import MappingProxyType

from inkly.discovery import parsers


SHELL_TIMEOUT_SECONDS = 60
MAX_SHELL_OUTPUT_BYTES = 32 * 1024 * 1024
BEGIN = "__INKLY_BEGIN__"
END = "__INKLY_END__"
MODULE_ARGUMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+/-]{0,199}")


def _between_markers(body: str) -> str:
    return f'printf "%s\\n" {BEGIN}; {body}; printf "\\n%s\\n" {END}'


# The only shell scripts discovery runs. "$1" is a validated module name.
SCRIPTS = MappingProxyType(
    {
        "module_environment": _between_markers(
            'printf "%s\\n" "${LMOD_VERSION:-}" "${MODULES_VERSION:-}" '
            '"${MODULEPATH:-}"'
        ),
        "lmod_spider_json": _between_markers(
            '[ -x "${LMOD_DIR:-}/spider" ] && '
            '"$LMOD_DIR/spider" -o jsonSoftwarePage "$MODULEPATH" 2>/dev/null'
        ),
        "module_spider": _between_markers("module -t spider 2>&1"),
        "module_avail": _between_markers("module -t avail 2>&1"),
        "module_show": _between_markers('module show "$1" 2>&1'),
        # Searches by one word, for the optional interpreter (Lmod, then Tcl).
        "module_search_lmod": _between_markers('module -t spider "$1" 2>&1'),
        "module_search_tcl": _between_markers('module -t avail "$1" 2>&1'),
    }
)
# Scripts only the optional interpreter runs (a probe never does).
INTERPRETER_SCRIPTS = frozenset({"module_search_lmod", "module_search_tcl"})
# Scripts that take one validated word as "$1"; all others take none.
ARGUMENT_SCRIPTS = frozenset({"module_show", "module_search_lmod", "module_search_tcl"})
# What people see for each script in a dry run.
SHOWN = MappingProxyType(
    {
        "module_environment": "bash -lc 'echo $LMOD_VERSION $MODULES_VERSION $MODULEPATH'",
        "lmod_spider_json": (
            "bash -lc '$LMOD_DIR/spider -o jsonSoftwarePage $MODULEPATH'"
        ),
        "module_spider": "bash -lc 'module -t spider'",
        "module_avail": "bash -lc 'module -t avail'",
        "module_show": "bash -lc 'module show <module>'",
        "module_search_lmod": "bash -lc 'module -t spider <word>'",
        "module_search_tcl": "bash -lc 'module -t avail <word>'",
    }
)


@dataclass(frozen=True)
class ShellResult:
    script: str
    status: str  # "ok", "missing", "failed" or "timeout"
    output: str = ""
    shown_command: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def run_login_shell(name: str, argument: str | None = None) -> ShellResult:
    """Run one fixed script in a login shell and return what it printed."""
    if name not in SCRIPTS:
        raise ValueError(f"{name!r} is not an allowed discovery script")
    if (argument is None) != (name not in ARGUMENT_SCRIPTS):
        raise ValueError(
            f"{name} takes {'a module' if argument is None else 'no'} name"
        )
    if argument is not None and not MODULE_ARGUMENT.fullmatch(argument):
        raise ValueError("Unexpected module name")
    shown = (
        SHOWN[name]
        .replace("<module>", argument or "")
        .replace("<word>", argument or "")
    )
    bash = shutil.which("bash")
    if bash is None:
        return ShellResult(name, "missing", shown_command=shown)
    argv = [bash, "-lc", SCRIPTS[name], "inkly-probe"]
    if argument is not None:
        argv.append(argument)
    with tempfile.TemporaryFile() as captured:
        try:
            subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=captured,
                stderr=subprocess.DEVNULL,
                timeout=SHELL_TIMEOUT_SECONDS,
                check=False,
                shell=False,
            )
        except subprocess.TimeoutExpired:
            return ShellResult(name, "timeout", shown_command=shown)
        except OSError:
            return ShellResult(name, "failed", shown_command=shown)
        captured.seek(0)
        data = captured.read(MAX_SHELL_OUTPUT_BYTES)
    text = data.decode("utf-8", errors="replace")
    # Login files may print banners; keep only what the script printed.
    start = text.find(BEGIN + "\n")
    end = text.rfind("\n" + END)
    if start < 0 or end < start:
        return ShellResult(name, "failed", shown_command=shown)
    return ShellResult(name, "ok", text[start + len(BEGIN) + 1 : end], shown)


def module_environment(run_shell=run_login_shell) -> dict:
    """Which module system this is and its search path: one quick check."""
    result = run_shell("module_environment")
    info = {"commands": [result.shown_command], "system": None}
    if not result.ok:
        return info
    lines = (result.output.splitlines() + ["", "", ""])[:3]
    lmod_version, modules_version, modulepath = (line.strip() for line in lines)
    if lmod_version:
        info.update(system="lmod", version=lmod_version)
    elif modules_version:
        info.update(system="environment-modules", version=modules_version)
    else:
        return info
    info["modulepath"] = [entry for entry in modulepath.split(":") if entry]
    return info


def discover_modules(run_shell=run_login_shell, found=None) -> dict:
    """Which module system the cluster uses, and every module it offers.

    ``found`` is the result of ``module_environment`` when the caller has it.
    """
    info = found or module_environment(run_shell)
    commands = list(info["commands"])
    if not info["system"]:
        return {"system": None, "names": [], "defaults": [], "commands": commands}
    system, version = info["system"], info["version"]
    if system == "lmod":
        attempts = ("lmod_spider_json", "module_spider", "module_avail")
    else:
        attempts = ("module_avail",)

    names, defaults, source = [], [], None
    for script in attempts:
        listed = run_shell(script)
        commands.append(listed.shown_command)
        if not listed.ok:
            continue
        if script == "lmod_spider_json":
            names, defaults = parsers.module_names_spider_json(listed.output)
        else:
            names, defaults = parsers.module_names_terse(listed.output)
        if names:
            source = script
            break
    return {
        "system": system,
        "version": version,
        "modulepath": info["modulepath"],
        "names": names,
        "defaults": defaults,
        "listed_with": source,
        "commands": commands,
    }


# A program's modules: the first part of the module name, case ignored.
PROGRAMS = MappingProxyType(
    {
        "gaussian": r"gaussian|g16|g09",
        "orca": r"orca",
        "xtb": r"xtb",
        "crest": r"crest",
        "gromacs": r"gromacs",
        "amber": r"amber|ambertools",
        "lammps": r"lammps",
        "cp2k": r"cp2k",
        "qchem": r"q-?chem",
        "nwchem": r"nwchem",
        "psi4": r"psi4",
        "vasp": r"vasp",
        "openmpi": r"openmpi|open-mpi",
    }
)


def _natural(name: str):
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name)]


def find_programs(names: list[str], defaults: list[str]) -> dict:
    """{program: {"modules": [...], "default": name}} for known programs."""
    found = {}
    for program, pattern in PROGRAMS.items():
        matcher = re.compile(rf"(?:{pattern})(?:[-_.+]?[A-Za-z0-9]*)?", re.I)
        modules = [name for name in names if matcher.fullmatch(name.split("/", 1)[0])]
        if not modules:
            continue
        marked = [name for name in modules if name in defaults]
        found[program] = {
            "modules": modules,
            # Without a site default, the highest version is only a guess.
            "default": marked[0] if marked else sorted(modules, key=_natural)[-1],
            "default_marked": bool(marked),
        }
    return found


def inspect_module(name: str, run_shell=run_login_shell) -> dict:
    """What 'module show' says a module sets, adds to PATH and needs."""
    result = run_shell("module_show", name)
    shown = parsers.module_show(result.output) if result.ok else {}
    return {"module": name, "ok": result.ok, "command": result.shown_command, **shown}


def _group_name(gid: int) -> str | None:
    try:
        return grp.getgrgid(gid).gr_name
    except KeyError:
        return None


def gaussian_install(shown: dict, stat=os.stat) -> dict | None:
    """Where the Gaussian module points, and which group may use it.

    An install folder that others cannot enter is limited to its group, so
    that group is the license group.
    """
    environment = shown.get("environment", {})
    candidates = []
    root = environment.get("g16root") or environment.get("g09root")
    if root:
        candidates += [os.path.join(root, "g16"), os.path.join(root, "g09"), root]
    for key in ("GAUSS_EXEDIR",):
        if environment.get(key):
            candidates += environment[key].split(":")
    candidates += [
        path for path in shown.get("paths", []) if re.search(r"g(16|09)", path)
    ]
    for path in dict.fromkeys(candidates):
        try:
            info = stat(path)
        except OSError:
            continue
        if not stat_module.S_ISDIR(info.st_mode):
            continue
        others_can_use = bool(info.st_mode & 0o001)
        group = _group_name(info.st_gid)
        return {
            "install_dir": path,
            "group": group,
            "others_can_use": others_can_use,
            "license_group": None if others_can_use else group,
            "scratch": environment.get("GAUSS_SCRDIR"),
        }
    return None


def user_groups() -> list[str]:
    ids = set(os.getgroups()) | {os.getgid()}
    return sorted(name for name in map(_group_name, ids) if name)


STORAGE_VARIABLES = ("SCRATCH", "WORK", "PROJECT", "TMPDIR")
STORAGE_PATTERNS = (
    "/scratch/{user}",
    "/scratch/users/{user}",
    "/work/{user}",
    "/lscratch",
    "/tmp",
)
# Sites that keep scratch by project: a folder for the Unix group, then yours.
GROUP_STORAGE_PATTERNS = (
    "/share/{group}/{user}",
    "/scratch/{group}/{user}",
    "/work/{group}/{user}",
    "/ocean/projects/{group}/{user}",
)


def template(path: str, user: str, home: str) -> str:
    """Replace the person's home and name in a path with {home} and {user}."""
    if home and (path == home or path.startswith(home.rstrip("/") + "/")):
        path = "{home}" + path[len(home.rstrip("/")) :]
    return re.sub(
        rf"(?<![A-Za-z0-9_.-]){re.escape(user)}(?![A-Za-z0-9_.-])", "{user}", path
    )


def storage(
    user: str,
    home: str,
    environ=None,
    isdir=os.path.isdir,
    access=os.access,
    groups=(),
) -> list[dict]:
    """Storage places this person can see, from variables and common paths.

    With ``groups``, also a folder of theirs inside a project's scratch. Some
    sites expect people to make that folder themselves; ``creatable`` then says
    that it is missing but the job may make it.
    """
    environ = os.environ if environ is None else environ
    places = []
    seen = set()
    for variable in STORAGE_VARIABLES:
        path = environ.get(variable)
        if path and path.startswith("/") and path not in seen:
            seen.add(path)
            places.append({"source": f"${variable}", "path": path})
    for pattern in STORAGE_PATTERNS:
        path = pattern.replace("{user}", user)
        if path not in seen:
            seen.add(path)
            places.append({"source": "common path", "path": path})
    for group in groups:
        for pattern in GROUP_STORAGE_PATTERNS:
            path = pattern.replace("{group}", group).replace("{user}", user)
            if path not in seen and isdir(os.path.dirname(path)):
                seen.add(path)
                places.append({"source": "project folder", "path": path})
    for place in places:
        path = place["path"]
        place["template"] = template(path, user, home)
        place["exists"] = isdir(path)
        place["writable"] = place["exists"] and access(path, os.W_OK | os.X_OK)
        if place["source"] == "project folder" and not place["exists"]:
            place["creatable"] = access(os.path.dirname(path), os.W_OK | os.X_OK)
    return places
