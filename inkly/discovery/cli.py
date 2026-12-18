"""``ink cluster probe`` and ``ink cluster show``."""

from __future__ import annotations

import argparse
import json
import sys

from inkly.discovery import probe as probe_module
from inkly.discovery import store


# Plain names for checks in "Could not check".
CHECK_LABELS = {
    "slurm_version": "Slurm version",
    "cluster_config": "cluster settings",
    "partition_rules": "partition rules (who may use each partition)",
    "partition_resources": "partition summary",
    "node_types": "node types",
    "my_associations": "your accounts and QOS",
    "my_default_account": "your default account",
    "my_shares": "your accounts (sshare)",
    "qos_limits": "QOS limits",
}


def _memory(mib) -> str:
    if mib is None:
        return "?"
    return f"{mib / 1024:.0f} GiB" if mib >= 1024 else f"{mib} MiB"


def _node_types(partition) -> str:
    parts = []
    for node_type in partition.get("node_types", []):
        text = f"{node_type['nodes']} x {node_type['cpus'] or '?'} CPUs, "
        text += _memory(node_type["memory_mib"])
        gpus = [item for item in node_type["gres"] if item["name"] == "gpu"]
        for gpu in gpus:
            text += f", {gpu['count']} {gpu['type'] or 'GPU'}"
        parts.append(text)
    return "; ".join(parts) or "node types unknown"


def _caps(partition) -> str:
    """Limits on one job's share of a node, when the partition sets any."""
    parts = []
    if partition.get("max_cpus_per_node"):
        parts.append(f"{partition['max_cpus_per_node']} CPUs")
    if partition.get("max_mem_per_node_mib"):
        parts.append(_memory(partition["max_mem_per_node_mib"]))
    return f"; at most {' and '.join(parts)} per node" if parts else ""


def summary(facts: dict, access: dict, saved=None) -> str:
    """Plain-language summary of a probe for the terminal."""
    lines = []
    scheduler = facts.get("scheduler", {})
    if not scheduler.get("supported"):
        detected = ", ".join(scheduler.get("detected") or [])
        lines.append(
            "Slurm was not found here."
            + (
                f" This looks like {detected}, which Inkly does not support yet."
                if detected
                else ""
            )
        )
        return "\n".join(lines)

    lines.append(f"Cluster: {facts['cluster']} (Slurm {scheduler.get('version')})")
    lines.append(
        f"Checked: {facts.get('probed_at')}  fingerprint {facts.get('fingerprint')}"
    )
    lines.append("")
    lines.append("Partitions (can you use it?)")
    usable = access.get("partitions", {})
    for partition in facts.get("partitions", []):
        verdict = usable.get(partition["name"], {})
        answer = verdict.get("usable", "unknown")
        reason = f": {verdict['reason']}" if verdict.get("reason") else ""
        default = " (default)" if partition.get("default") else ""
        limit = partition.get("max_time") or "?"
        lines.append(
            f"  {partition['name']}{default}  max {limit}  {_node_types(partition)}"
            f"{_caps(partition)}  -> {answer}{reason}"
        )

    lines.append("")
    accounts = ", ".join(access.get("accounts") or []) or "unknown"
    default = access.get("default_account")
    lines.append(
        f"Your accounts: {accounts}" + (f" (default {default})" if default else "")
    )
    limits = access.get("qos_limits", {})
    if access.get("qos"):
        described = []
        for name in access["qos"]:
            limit = limits.get(name, {})
            extra = [
                f"max {limit['max_wall']}" if limit.get("max_wall") else "",
                f"{limit['max_jobs_per_user']} jobs"
                if limit.get("max_jobs_per_user")
                else "",
            ]
            extra = ", ".join(part for part in extra if part)
            described.append(f"{name} ({extra})" if extra else name)
        lines.append("Your QOS: " + "; ".join(described))

    modules = facts.get("modules", {})
    if modules.get("system"):
        lines.append(
            f"Modules: {modules['system']} {modules.get('version') or ''}".rstrip()
            + f", {modules.get('count', 0)} modules"
        )
    for name, program in sorted(facts.get("programs", {}).items()):
        if name not in probe_module.INSPECTED_PROGRAMS:
            continue
        text = f"  {name}: {program['default']}"
        if len(program["modules"]) > 1:
            text += f" ({len(program['modules'])} versions)"
        if program.get("needs"):
            text += f", needs {', '.join(program['needs'])}"
        if program.get("license_group"):
            member = access.get("gaussian_license")
            text += f", license group {program['license_group']}"
            text += " (you are a member)" if member else " (you are NOT a member)"
        if program.get("scratch"):
            text += f", scratch {program['scratch']}"
        lines.append(text)
    if modules.get("system"):
        for name in probe_module.INSPECTED_PROGRAMS:
            if name not in facts.get("programs", {}):
                lines.append(f"  {name}: not found")
    others = sorted(
        name
        for name in facts.get("programs", {})
        if name not in probe_module.INSPECTED_PROGRAMS
    )
    if others:
        lines.append("  also found: " + ", ".join(others))

    places = [place for place in access.get("storage", []) if place["exists"]]
    if places:
        lines.append(
            "Storage: "
            + "; ".join(
                f"{place['source']} {place['path']}"
                + (" (writable)" if place["writable"] else " (read-only)")
                for place in places
            )
        )

    gaps = facts.get("unavailable", []) + access.get("unavailable", [])
    if gaps:
        lines.append("")
        lines.append("Could not check:")
        lines += [
            f"  {CHECK_LABELS.get(gap['check'], gap['check'])}: {gap['reason']}"
            for gap in gaps
        ]
    if saved:
        lines.append("")
        lines.append(f"Saved: {saved[0]} (cluster facts)")
        lines.append(f"       {saved[1]} (your access, private)")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="ink cluster",
        description="Read-only discovery of the cluster Inkly runs on.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("probe", help="check the cluster and save the result")
    run.add_argument(
        "--dry-run", action="store_true", help="list the commands without running them"
    )
    run.add_argument("--json", action="store_true", help="print the result as JSON")
    show = commands.add_parser("show", help="show the last saved result")
    show.add_argument("--json", action="store_true", help="print the result as JSON")
    arguments = parser.parse_args(argv)

    if arguments.command == "probe" and arguments.dry_run:
        print("A probe runs only these read-only commands:")
        for command in probe_module.dry_run_commands():
            print(f"  {command}")
        return 0

    if arguments.command == "probe":
        facts, access = probe_module.probe()
        saved = None
        if facts.get("scheduler", {}).get("supported"):
            saved = store.save(facts, access)
    else:
        facts, access = store.load()
        saved = None
        if facts is None:
            print(
                "No saved cluster check for this host. Run: ink cluster probe",
                file=sys.stderr,
            )
            return 1
        access = access or {}

    if arguments.json:
        print(
            json.dumps({"cluster": facts, "access": access}, indent=2, sort_keys=True)
        )
    else:
        print(summary(facts, access, saved))
    return 0 if facts.get("scheduler", {}).get("supported") else 1
