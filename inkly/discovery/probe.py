"""Read-only discovery of a Slurm cluster, for ``ink cluster probe``.

The probe builds two records:

- **cluster facts**: what the cluster offers (Slurm version and settings,
  partitions and their rules, node types, modules, programs, storage
  conventions). These name no person, so they can be shared later.
- **your access**: your accounts, QOS and limits, groups, which partitions you
  may use, and your storage paths. This record is never shared.

Every Slurm command comes from the fixed allowlist in ``inkly.slurm_readonly``;
every shell command from the fixed scripts in ``inkly.discovery.environment``.
A command that is missing, refused or slow is recorded as unavailable, never
guessed around.
"""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import re
import shutil
import socket
from datetime import datetime, timezone

from inkly import slurm_readonly
from inkly.discovery import environment, parsers


SCHEMA_VERSION = 2

SLURM_QUERIES = (
    "slurm_version",
    "cluster_config",
    "partition_rules",
    "partition_resources",
    "node_types",
)
ACCESS_QUERIES = (
    "my_associations",
    "my_default_account",
    "my_shares",
    "qos_limits",
)
# Programs whose module Inkly inspects with 'module show'.
INSPECTED_PROGRAMS = ("gaussian", "orca")
OTHER_SCHEDULERS = (("qstat", "PBS or Torque"), ("bsub", "LSF"))


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _identity() -> tuple[str, str]:
    entry = pwd.getpwuid(os.getuid())
    return entry.pw_name, entry.pw_dir


def cluster_slug(config: dict, hostname: str) -> str:
    """A file-safe cluster name: Slurm's ClusterName, else from the host name."""
    name = config.get("ClusterName", "").strip().lower()
    if not name:
        labels = hostname.lower().split(".")
        first = re.sub(r"\d+$", "", labels[0])
        generic = ("", "login", "head", "master", "submit", "frontend", "hpc")
        name = labels[1] if first in generic and len(labels) > 1 else first
    name = re.sub(r"[^a-z0-9._-]+", "-", name).strip("-.")
    return name or "cluster"


def dry_run_commands() -> list[str]:
    """Every command a probe may run, as people would type it."""
    shown = [
        slurm_readonly.build_command(name)[1] for name in SLURM_QUERIES + ACCESS_QUERIES
    ]
    shown += [
        command
        for name, command in environment.SHOWN.items()
        if name not in environment.INTERPRETER_SCRIPTS
    ]
    return shown


def _merge_partitions(rules, resources_text, types) -> list[dict]:
    """Partition rules from scontrol, with node types from sinfo."""
    by_name = {rule["name"]: dict(rule) for rule in rules}
    if not by_name:
        # scontrol was unavailable: fall back to sinfo's partition summary.
        for line in (resources_text or "").splitlines():
            fields = line.split("|")
            if len(fields) != 9 or not fields[0]:
                continue
            name = fields[0].rstrip("*")
            by_name.setdefault(
                name,
                {
                    "name": name,
                    "default": fields[0].endswith("*"),
                    "state": fields[1].upper() or None,
                    "max_time": fields[6],
                    "max_time_minutes": parsers.minutes(fields[6]),
                    "default_time": fields[7],
                    "default_time_minutes": parsers.minutes(fields[7]),
                    "allow_accounts": [],
                    "allow_groups": [],
                    "allow_qos": [],
                    "deny_accounts": [],
                    "deny_qos": [],
                    "rules_known": False,
                },
            )
    for name, partition in by_name.items():
        partition.setdefault("rules_known", True)
        partition["node_types"] = types["partitions"].get(name, [])
        gpus = {}
        for node_type in partition["node_types"]:
            for item in node_type["gres"]:
                if item["name"] == "gpu":
                    key = item["type"] or "gpu"
                    gpus[key] = max(gpus.get(key, 0), item["count"])
        partition["gpus_per_node"] = gpus
    if types["default"] and types["default"] in by_name:
        for name, partition in by_name.items():
            partition["default"] = partition.get("default") or name == types["default"]
    return sorted(by_name.values(), key=lambda partition: partition["name"])


def fingerprint(slurm_version, partitions, modulepath, home) -> str:
    """Changes when the Slurm version, partitions or system module tree change."""
    system_paths = sorted(
        path
        for path in modulepath
        if not (home and path.startswith(home.rstrip("/") + "/"))
    )
    shape = {
        "slurm": slurm_version,
        "partitions": [
            [
                partition["name"],
                partition.get("max_time_minutes"),
                sorted(
                    [
                        node_type["nodes"],
                        node_type["cpus"],
                        node_type["memory_mib"],
                        json.dumps(node_type["gres"], sort_keys=True),
                    ]
                    for node_type in partition.get("node_types", [])
                ),
            ]
            for partition in partitions
        ],
        "modulepath": system_paths,
    }
    blob = json.dumps(shape, sort_keys=True, default=str).encode()
    return hashlib.sha256(blob).hexdigest()[:16]


def _usable(partition, accounts, qos, groups, association_partitions) -> dict:
    """Whether this person may submit to the partition, and why not."""
    if partition.get("root_only"):
        return {"usable": "no", "reason": "only root may use it"}
    if not partition.get("rules_known", True):
        return {"usable": "unknown", "reason": "partition rules were unavailable"}
    reasons, unknown = [], []

    def check(allowed, denied, mine, what):
        allowed_all = not allowed or any(name.upper() == "ALL" for name in allowed)
        if allowed_all and not denied:
            return
        if not mine:
            unknown.append(f"your {what} are unknown")
            return
        usable = set(mine) if allowed_all else set(mine) & set(allowed)
        usable -= set(denied)
        if not usable:
            reasons.append(f"none of your {what} is allowed")

    check(
        partition.get("allow_accounts", []),
        partition.get("deny_accounts", []),
        accounts,
        "accounts",
    )
    check(partition.get("allow_groups", []), [], groups, "groups")
    check(partition.get("allow_qos", []), partition.get("deny_qos", []), qos, "QOS")
    if association_partitions and partition["name"] not in association_partitions:
        reasons.append("your accounts are limited to other partitions")
    if reasons:
        return {"usable": "no", "reason": "; ".join(reasons)}
    if unknown:
        return {"usable": "unknown", "reason": "; ".join(unknown)}
    note = None if partition.get("state") in (None, "UP") else "partition is not up"
    return {"usable": "yes", "reason": note}


def probe(
    run_query=slurm_readonly.run,
    run_shell=environment.run_login_shell,
    *,
    identity=None,
    hostname=None,
    environ=None,
    which=shutil.which,
    stat=os.stat,
    groups=None,
    storage=environment.storage,
    now=_now,
    shared=None,
) -> tuple[dict, dict]:
    """Run every read-only check and return (cluster facts, your access).

    ``shared`` is an optional function ``(cluster, fingerprint)`` that returns
    a trusted shared module list (see ``inkly.discovery.shared``). When it
    matches, the slow module listing is skipped; everything else, including
    each program's install folder and license group, is still checked here.
    """
    user, home = identity or _identity()
    hostname = hostname or socket.getfqdn()
    unavailable, commands = [], []
    # Checks about the cluster and checks about you are reported separately.
    report = {"unavailable": unavailable}

    def query(name):
        try:
            result = run_query(name)
        except slurm_readonly.SlurmQueryRefused as exc:
            report["unavailable"].append({"check": name, "reason": str(exc)})
            return None
        commands.append(result.shown_command)
        if not result.ok:
            reason = slurm_readonly.unavailable_reason(result)
            program = slurm_readonly.QUERIES[name][0]
            if result.status == "failed" and program in ("scontrol", "sacctmgr"):
                reason = (
                    f"`{program}` failed; the site may not let users see this, "
                    "or the scheduler is unreachable right now"
                )
            report["unavailable"].append({"check": name, "reason": reason})
            return None
        return result.output

    checked_at = now()
    version_text = query("slurm_version")
    version = parsers.slurm_version(version_text) if version_text else None
    if version is None:
        others = [label for program, label in OTHER_SCHEDULERS if which(program)]
        facts = {
            "schema_version": SCHEMA_VERSION,
            "cluster": cluster_slug({}, hostname),
            "probed_at": checked_at,
            "scheduler": {
                "type": "unsupported" if others else None,
                "detected": others,
                "supported": False,
            },
            "unavailable": unavailable,
            "commands": commands,
        }
        return facts, {"schema_version": SCHEMA_VERSION, "checked_at": checked_at}

    config = parsers.cluster_config(query("cluster_config") or "")
    cluster = cluster_slug(config, hostname)
    rules = parsers.partition_rules(query("partition_rules") or "")
    resources_text = query("partition_resources")
    types = parsers.node_types(query("node_types") or "")
    partitions = _merge_partitions(rules, resources_text, types)

    module_info = environment.module_environment(run_shell)
    fingerprint_value = fingerprint(
        version, partitions, module_info.get("modulepath", []), home
    )
    reused = None
    if shared is not None and module_info["system"]:
        found = shared(cluster, fingerprint_value)
        if found and found.get("status") == "match":
            reused = found
    if reused:
        modules = {
            **reused["modules"],
            "modulepath": module_info["modulepath"],
            "listed_with": "shared",
            "commands": list(module_info["commands"]),
        }
    else:
        modules = environment.discover_modules(run_shell, module_info)
    commands += modules.pop("commands")
    if modules["system"] is None:
        unavailable.append({"check": "modules", "reason": "no module system was found"})
    programs = environment.find_programs(modules["names"], modules["defaults"])
    for program in INSPECTED_PROGRAMS:
        if program not in programs:
            continue
        shown = environment.inspect_module(programs[program]["default"], run_shell)
        commands.append(shown["command"])
        if not shown["ok"]:
            if reused:
                # A shared list that names a module this cluster cannot show is
                # not trusted: start over with a full check of your own.
                return probe(
                    run_query,
                    run_shell,
                    identity=identity,
                    hostname=hostname,
                    environ=environ,
                    which=which,
                    stat=stat,
                    groups=groups,
                    storage=storage,
                    now=now,
                    shared=None,
                )
            unavailable.append(
                {"check": f"module show ({program})", "reason": "module show failed"}
            )
            continue
        programs[program]["needs"] = shown["needs"]
        if program == "gaussian":
            install = environment.gaussian_install(shown, stat=stat)
            if install:
                if install["scratch"]:
                    install["scratch"] = environment.template(
                        install["scratch"], user, home
                    )
                programs[program].update(install)

    my_groups = sorted(groups) if groups is not None else environment.user_groups()
    places = storage(user, home, environ, groups=my_groups)
    modulepath = [
        environment.template(path, user, home) for path in modules.get("modulepath", [])
    ]
    facts = {
        "schema_version": SCHEMA_VERSION,
        "cluster": cluster,
        "probed_at": checked_at,
        "fingerprint": fingerprint_value,
        "scheduler": {
            "type": "slurm",
            "version": version,
            "supported": True,
            "settings": {
                key: value for key, value in config.items() if key != "ClusterName"
            },
            "default_mem_per_cpu_mib": parsers.memory_mib(config.get("DefMemPerCPU")),
        },
        "partitions": partitions,
        "modules": {
            "system": modules["system"],
            "version": modules.get("version"),
            "listed_with": modules.get("listed_with"),
            "modulepath": [
                path for path in modulepath if not path.startswith("{home}")
            ],
            "count": len(modules["names"]),
            "names": modules["names"],
            "defaults": modules["defaults"],
        },
        "programs": programs,
        "storage_conventions": sorted(
            {
                place["template"]
                for place in places
                # A project's folder names your group, so it stays with your access.
                if place["exists"] and place["source"] != "project folder"
            }
        ),
        "level": "observed",
        "unavailable": unavailable,
        "commands": commands,
    }
    if reused:
        facts["shared"] = {"used": True, "files": reused.get("files", 1)}

    # Your access: never shared.
    report["unavailable"] = access_unavailable = []
    associations = parsers.associations(query("my_associations") or "", cluster)
    accounts = sorted({row["account"] for row in associations})
    accounts_from = "sacctmgr" if accounts else None
    if not accounts:
        accounts = parsers.share_accounts(query("my_shares") or "")
        accounts_from = "sshare" if accounts else None
    default = parsers.default_account(query("my_default_account") or "")
    my_qos = sorted({name for row in associations for name in row["qos"]})
    all_limits = parsers.qos_limits(query("qos_limits") or "")
    restricted = {row["partition"] for row in associations}
    association_partitions = (
        set() if not associations or None in restricted else restricted
    )
    usable = {
        partition["name"]: _usable(
            partition, accounts, my_qos, my_groups, association_partitions
        )
        for partition in partitions
    }
    # Keep only the groups that matter here: the ones a partition is limited to
    # and the Gaussian license group. The rest of the person's groups (courses,
    # campus services) are not needed and are not saved.
    needed_groups = {
        name
        for partition in partitions
        for name in partition.get("allow_groups", [])
        if name.upper() != "ALL"
    }
    needed_groups |= {
        program["license_group"]
        for program in programs.values()
        if program.get("license_group")
    }
    access = {
        "schema_version": SCHEMA_VERSION,
        "cluster": cluster,
        "checked_at": checked_at,
        "fingerprint": facts["fingerprint"],
        "accounts": accounts,
        "accounts_from": accounts_from,
        "default_account": default,
        "associations": associations,
        "qos": my_qos,
        "qos_limits": {name: all_limits[name] for name in my_qos if name in all_limits},
        "groups": [name for name in my_groups if name in needed_groups],
        "partitions": usable,
        "storage": places,
        "unavailable": access_unavailable,
    }
    gaussian = programs.get("gaussian", {})
    if gaussian.get("license_group"):
        access["gaussian_license"] = gaussian["license_group"] in my_groups
    return facts, access
