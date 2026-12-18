"""Turn the output of read-only cluster commands into plain data.

Every function here is pure: it takes text and returns lists and dicts. Bad or
unexpected lines are skipped rather than guessed at, so a parser never invents
a fact. Times are kept as Slurm wrote them and also converted to minutes;
memory is in MiB, with None for unlimited.
"""

from __future__ import annotations

import json
import re


UNLIMITED = {"UNLIMITED", "INFINITE", "NONE", "N/A", "(NULL)", ""}

_VERSION = re.compile(r"(\d+\.\d+(?:\.\d+)?)")
_MEMORY = re.compile(r"(\d+)([KMGT]?)")
_MODULE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+/-]*")
# Markers module tools print after a name: (default), (D), (L), <aL> and so on.
_MODULE_MARKERS = re.compile(r"(\([^)]*\)|<[^>]*>)+$")


def slurm_version(text: str) -> str | None:
    """'slurm 23.02.7' -> '23.02.7'."""
    match = _VERSION.search(text or "")
    return match.group(1) if match else None


def minutes(value: str | None) -> int | None:
    """Slurm time ('7-00:00:00', '1:00:00', '30', 'UNLIMITED') -> minutes."""
    if value is None or value.strip().upper() in UNLIMITED:
        return None
    text = value.strip()
    days = 0
    if "-" in text:
        day_text, _, text = text.partition("-")
        if not day_text.isdigit():
            return None
        days = int(day_text)
    parts = text.split(":")
    if not all(part.isdigit() for part in parts) or not 1 <= len(parts) <= 3:
        return None
    numbers = [int(part) for part in parts]
    if len(numbers) == 3:
        hours, mins, seconds = numbers
    elif len(numbers) == 2:
        # "minutes:seconds" without days, "hours:minutes" with days.
        if days:
            hours, mins, seconds = numbers[0], numbers[1], 0
        else:
            hours, mins, seconds = 0, numbers[0], numbers[1]
    else:
        hours, mins, seconds = (numbers[0], 0, 0) if days else (0, numbers[0], 0)
    return days * 1440 + hours * 60 + mins + (1 if seconds else 0)


def memory_mib(value: str | None) -> int | None:
    """'4000', '192000+', '4G', 'UNLIMITED' -> MiB (None when unlimited)."""
    if value is None:
        return None
    text = value.strip().rstrip("+").upper()
    if text in UNLIMITED:
        return None
    match = _MEMORY.fullmatch(text)
    if not match:
        return None
    number, unit = int(match.group(1)), match.group(2)
    factor = {"K": 1 / 1024, "": 1, "M": 1, "G": 1024, "T": 1024 * 1024}[unit]
    result = int(number * factor)
    return result or None


def _names(value: str | None) -> list[str]:
    if value is None or value.strip().upper() in UNLIMITED:
        return []
    return [name for name in value.split(",") if name]


def _count(value: str | None) -> int | None:
    if value is None:
        return None
    text = value.strip().rstrip("+")
    return int(text) if text.isdigit() else None


# --- scontrol show config ------------------------------------------------

CONFIG_KEYS = (
    "ClusterName",
    "SLURM_VERSION",
    "AccountingStorageEnforce",
    "DefMemPerCPU",
    "DefMemPerNode",
    "MaxMemPerCPU",
    "MaxMemPerNode",
    "DefCpuPerGPU",
    "DefMemPerGPU",
    "EnforcePartLimits",
    "GresTypes",
    "JobSubmitPlugins",
    "MaxArraySize",
    "PrivateData",
    "SelectType",
    "SelectTypeParameters",
    "TaskPlugin",
)


def cluster_config(text: str) -> dict:
    """The settings Inkly uses from 'scontrol show config'."""
    found = {}
    for line in (text or "").splitlines():
        key, equals, value = line.partition("=")
        key = key.strip()
        if not equals or key not in CONFIG_KEYS or key in found:
            continue
        found[key] = value.strip()
    return found


# --- scontrol --oneliner show partition -----------------------------------


def _tokens(line: str) -> dict:
    values = {}
    for token in line.split():
        key, equals, value = token.partition("=")
        if equals and key and key not in values:
            values[key] = value
    return values


def partition_rules(text: str) -> list[dict]:
    """One dict per partition from 'scontrol --oneliner show partition'."""
    partitions = []
    for line in (text or "").splitlines():
        values = _tokens(line)
        name = values.get("PartitionName")
        if not name:
            continue
        partitions.append(
            {
                "name": name,
                "default": values.get("Default", "").upper() == "YES",
                "state": values.get("State", "").upper() or None,
                "hidden": values.get("Hidden", "").upper() == "YES",
                "root_only": values.get("RootOnly", "").upper() == "YES",
                "allow_accounts": _names(values.get("AllowAccounts", "ALL")),
                "allow_groups": _names(values.get("AllowGroups", "ALL")),
                "allow_qos": _names(values.get("AllowQos", "ALL")),
                "deny_accounts": _names(values.get("DenyAccounts")),
                "deny_qos": _names(values.get("DenyQos")),
                "max_time": values.get("MaxTime"),
                "max_time_minutes": minutes(values.get("MaxTime")),
                "default_time": values.get("DefaultTime"),
                "default_time_minutes": minutes(values.get("DefaultTime")),
                "max_nodes": _count(values.get("MaxNodes")),
                "max_cpus_per_node": _count(values.get("MaxCPUsPerNode")),
                "def_mem_per_cpu_mib": memory_mib(values.get("DefMemPerCPU")),
                "def_mem_per_node_mib": memory_mib(values.get("DefMemPerNode")),
                "max_mem_per_cpu_mib": memory_mib(values.get("MaxMemPerCPU")),
                "max_mem_per_node_mib": memory_mib(values.get("MaxMemPerNode")),
                "partition_qos": None
                if values.get("QoS", "N/A").upper() in UNLIMITED
                else values.get("QoS"),
                "total_nodes": _count(values.get("TotalNodes")),
                "total_cpus": _count(values.get("TotalCPUs")),
            }
        )
    return partitions


def _allowed_all(names: list[str]) -> bool:
    return not names or any(name.upper() == "ALL" for name in names)


# --- sinfo node types ------------------------------------------------------


def _split_outside_parentheses(text: str) -> list[str]:
    parts, depth, current = [], 0, []
    for character in text:
        if character == "(":
            depth += 1
        elif character == ")":
            depth = max(0, depth - 1)
        if character == "," and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(character)
    parts.append("".join(current))
    return [part for part in parts if part]


def gres(text: str | None) -> list[dict]:
    """'gpu:a100:4(S:0-1),shard:8' -> [{'name': 'gpu', 'type': 'a100', 'count': 4}, ...]."""
    if text is None or text.strip().upper() in UNLIMITED:
        return []
    items = []
    for part in _split_outside_parentheses(text.strip()):
        part = re.sub(r"\(.*\)$", "", part)
        fields = part.split(":")
        if not fields[0]:
            continue
        count = int(fields[-1]) if len(fields) > 1 and fields[-1].isdigit() else 1
        kind = fields[1] if len(fields) == 3 else None
        items.append({"name": fields[0], "type": kind, "count": count})
    return items


def node_types(text: str) -> dict:
    """Group sinfo's '%P|%D|%c|%m|%G|%f|%X|%Y|%Z|%d' lines by partition.

    Returns {"default": name or None, "partitions": {name: [node type, ...]}};
    identical node types (sinfo splits them by state) are added together.
    """
    default = None
    grouped: dict[str, dict[tuple, dict]] = {}
    for line in (text or "").splitlines():
        fields = line.split("|")
        if len(fields) != 10:
            continue
        name = fields[0].strip()
        if name.endswith("*"):
            name = name[:-1]
            default = name
        nodes = _count(fields[1])
        if not name or nodes is None:
            continue
        node_type = {
            "cpus": _count(fields[2]),
            "memory_mib": memory_mib(fields[3]),
            "gres": gres(fields[4]),
            "features": sorted(_names(fields[5])),
            "sockets": _count(fields[6]),
            "cores_per_socket": _count(fields[7]),
            "threads_per_core": _count(fields[8]),
            "tmp_disk_mib": memory_mib(fields[9]),
        }
        key = json.dumps(node_type, sort_keys=True)
        types = grouped.setdefault(name, {})
        if key in types:
            types[key]["nodes"] += nodes
        else:
            types[key] = {"nodes": nodes, **node_type}
    return {
        "default": default,
        "partitions": {name: list(types.values()) for name, types in grouped.items()},
    }


# --- sacctmgr and sshare ----------------------------------------------------


def associations(text: str, cluster: str | None = None) -> list[dict]:
    """The user's associations from sacctmgr -nP (Cluster,Account,User,...)."""
    rows = []
    for line in (text or "").splitlines():
        fields = line.split("|")
        if len(fields) != 10 or not fields[1]:
            continue
        if cluster and fields[0] and fields[0].lower() != cluster.lower():
            continue
        rows.append(
            {
                "account": fields[1],
                "partition": fields[3] or None,
                "qos": _names(fields[4]),
                "default_qos": fields[5] or None,
                "max_wall": fields[6] or None,
                "max_wall_minutes": minutes(fields[6]) if fields[6] else None,
                "max_jobs": _count(fields[7]),
                "max_submit": _count(fields[8]),
                "max_tres": fields[9] or None,
            }
        )
    return rows


def default_account(text: str) -> str | None:
    """'alice|chem-lab' -> 'chem-lab'."""
    for line in (text or "").splitlines():
        fields = line.split("|")
        if len(fields) == 2 and fields[1]:
            return fields[1]
    return None


def share_accounts(text: str) -> list[str]:
    """Accounts from 'sshare --parsable2 --Users --format=Account,User'."""
    accounts = []
    for line in (text or "").splitlines():
        fields = line.split("|")
        account = fields[0].strip() if fields else ""
        if account and account.lower() != "root" and account not in accounts:
            accounts.append(account)
    return accounts


def qos_limits(text: str) -> dict:
    """{qos name: limits} from sacctmgr -nP Name,MaxWall,MaxTRESPU,MaxJobsPU,MaxSubmitPU."""
    limits = {}
    for line in (text or "").splitlines():
        fields = line.split("|")
        if len(fields) != 5 or not fields[0]:
            continue
        limits[fields[0]] = {
            "max_wall": fields[1] or None,
            "max_wall_minutes": minutes(fields[1]) if fields[1] else None,
            "max_tres_per_user": fields[2] or None,
            "max_jobs_per_user": _count(fields[3]),
            "max_submit_per_user": _count(fields[4]),
        }
    return limits


# --- Module systems ------------------------------------------------------------


def _clean_module(name: str) -> str | None:
    name = _MODULE_MARKERS.sub("", name.strip())
    if not name or name.endswith("/") or not _MODULE_NAME.fullmatch(name):
        return None
    return name


def module_names_terse(text: str) -> tuple[list[str], list[str]]:
    """Names and defaults from 'module -t avail' or 'module -t spider'."""
    names, defaults = [], []
    for line in (text or "").splitlines():
        raw = line.strip()
        if not raw or raw.endswith(":"):
            continue
        name = _clean_module(raw)
        if name is None:
            continue
        if name not in names:
            names.append(name)
        if "(default)" in raw or "(D)" in raw:
            defaults.append(name)
    return sorted(names), sorted(defaults)


def module_names_spider_json(text: str) -> tuple[list[str], list[str]]:
    """Names and defaults from Lmod's 'spider -o jsonSoftwarePage'."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return [], []
    packages = list(data.values()) if isinstance(data, dict) else data
    if not isinstance(packages, list):
        return [], []
    names, defaults = set(), set()
    for package in packages:
        if not isinstance(package, dict):
            continue
        base = package.get("package")
        default_name = package.get("defaultVersionName")
        for version in package.get("versions") or []:
            if not isinstance(version, dict):
                continue
            full = version.get("full")
            if not full and base and version.get("versionName"):
                full = f"{base}/{version['versionName']}"
            name = _clean_module(full or "")
            if name is None:
                continue
            names.add(name)
            if version.get("markedDefault") or (
                default_name and version.get("versionName") == default_name
            ):
                defaults.add(name)
    return sorted(names), sorted(defaults)


_LUA_CALL = re.compile(
    r"^\s*(setenv|pushenv|prepend_path|append_path|depends_on|load|prereq|"
    r"always_load|try_load)\s*\((.*)\)\s*$"
)
_TCL_CALL = re.compile(r"^\s*(setenv|prepend-path|append-path|prereq|module)\s+(.*)$")


def module_show(text: str) -> dict:
    """Environment, PATH entries and dependencies from 'module show NAME'."""
    environment, paths, needs = {}, [], []
    for line in (text or "").splitlines():
        lua = _LUA_CALL.match(line)
        if lua:
            call, args = lua.group(1), re.findall(r'"([^"]*)"', lua.group(2))
        else:
            tcl = _TCL_CALL.match(line)
            if not tcl:
                continue
            call, args = tcl.group(1), tcl.group(2).split()
            call = call.replace("-", "_")
            if call == "module":
                if len(args) < 2 or args[0] not in ("load", "add"):
                    continue
                call, args = "load", args[1:]
        if call in ("setenv", "pushenv") and len(args) >= 2:
            environment.setdefault(args[0], args[1])
        elif call in ("prepend_path", "append_path") and len(args) >= 2:
            if args[0] == "PATH":
                paths.extend(part for part in args[1].split(":") if part)
        elif call in ("depends_on", "load", "prereq", "always_load", "try_load"):
            for arg in args:
                name = _clean_module(arg)
                if name and name not in needs:
                    needs.append(name)
    return {"environment": environment, "paths": paths, "needs": needs}
