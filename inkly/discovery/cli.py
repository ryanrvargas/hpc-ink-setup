"""``ink cluster probe`` and ``ink cluster show``."""

from __future__ import annotations

import argparse
import json
import sys

from inkly.discovery import interpret
from inkly.discovery import probe as probe_module
from inkly.discovery import shared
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
            + (
                " (list taken from the shared folder)"
                if modules.get("listed_with") == "shared"
                else ""
            )
        )
    for name, program in sorted(facts.get("programs", {}).items()):
        if name not in probe_module.INSPECTED_PROGRAMS:
            continue
        text = f"  {name}: {program['default']}"
        if program.get("source") == "interpreter":
            text += " (suggested by the model; you confirmed it)"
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

    places = [
        place
        for place in access.get("storage", [])
        if place["exists"] or place.get("creatable")
    ]
    if places:
        lines.append(
            "Storage: "
            + "; ".join(
                f"{place['source']} {place['path']}"
                + (
                    " (writable)"
                    if place["writable"]
                    else " (the job makes it)"
                    if place.get("creatable")
                    else " (read-only)"
                )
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


def _load_backend():
    """The configured language model, or None when there is none."""
    from pathlib import Path

    from inkly.config import TomlParser
    from inkly.llm.backend import LLMBackend

    try:
        config = TomlParser(Path.home() / ".inkly" / "config.toml").load()
    except Exception:
        return None
    return LLMBackend(config), config.llm.model


def _ask_yes(question: str) -> bool:
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _interpret(arguments) -> int:
    """``ink cluster interpret``: model-assisted gap filling, always checked."""
    if arguments.dry_run:
        print(
            "The model never runs anything. Inkly may run only these read-only lookups:"
        )
        for command in interpret.dry_run_text():
            print(f"  {command}")
        print("It only looks up modules the cluster lists, or one search word.")
        return 0
    facts, _access = store.load()
    if facts is None or not facts.get("scheduler", {}).get("supported"):
        print(
            "No saved cluster check for this host. Run: ink cluster probe",
            file=sys.stderr,
        )
        return 1
    open_questions = interpret.find_unknowns(facts)
    if not open_questions:
        print("The cluster check left nothing open, so there is nothing to ask.")
        return 0
    loaded = _load_backend()
    if loaded is None:
        print(
            "No language model is set up for Inkly here, so these questions stay open:",
            file=sys.stderr,
        )
        for field in open_questions:
            print(f"  {interpret.QUESTIONS[field]}", file=sys.stderr)
        return 1
    backend, model = loaded
    # Cut to the model's own prompt limit so nothing is dropped from the end.
    limit = backend.max_prompt_length()
    result = interpret.run(
        facts,
        lambda prompt: backend.generate(prompt, stream=False),
        max_prompt=limit,
    )
    if arguments.json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result["status"] in ("ok", "nothing_to_ask") else 1
    if result["status"] not in ("ok", "nothing_to_ask"):
        detail = {
            "model_failed": "the model could not be reached",
            "unreadable_reply": "the model's reply could not be read",
            "no_answer": "the model gave no answer",
        }.get(result["status"], result["status"])
        print(f"Nothing was changed: {detail}.", file=sys.stderr)
        return 1
    lookups = len(result["lookups"])
    print(f"Open questions: {len(open_questions)}. Lookups run: {lookups}.")
    for item in result["rejected"]:
        print(f"Rejected ({item['reason']}): {item['field']} = {item['value']!r}")
    if not result["accepted"]:
        print("No answer passed Inkly's checks, so nothing was changed.")
        return 0
    confirmed = []
    interactive = sys.stdin.isatty()
    for item in result["accepted"]:
        print()
        print(f"{interpret.QUESTIONS[item['field']]}")
        print(f"  Suggested: {item['value']}")
        print(f"  Evidence:  {item['evidence']}")
        print(f"  Inkly checked: {item['note']}")
        if interactive and _ask_yes("Use this answer?"):
            confirmed.append(item)
    if not confirmed:
        if not interactive:
            print("\nRun this in a terminal to confirm answers; nothing was saved.")
        return 0
    path = store.save_interpretation(
        facts["cluster"], interpret.saved_record(result, confirmed, model)
    )
    print(f"\nSaved {len(confirmed)} answer(s) to {path}.")
    print("Inkly treats them as suggestions until a job runs with them.")
    return 0


def _sync(arguments) -> int:
    """``ink cluster sync``: the shared folder first, a full check if needed."""
    root = shared.shared_root()
    if arguments.dry_run:
        print("Reads only these commands (same as `ink cluster probe --dry-run`):")
        for command in probe_module.dry_run_commands():
            print(f"  {command}")
        print(f"\nReads the shared folder {root}/<cluster>/ (regular files only).")
        if arguments.no_share:
            print("Writes nothing to it (--no-share).")
        else:
            print(
                f"After a full check it writes one file there, {root}/<cluster>/"
                "u-<id>.json, holding only:"
            )
            print("  the cluster name, its fingerprint, the Slurm version,")
            print("  the module system and search path, and the module names.")
            print(
                "It holds no accounts, QOS, groups, job history, user names or home paths."
            )
            print(
                "Folders it creates, if missing: mode 1777 (open, sticky, like /tmp)."
            )
        return 0
    facts, access = probe_module.probe(shared=shared.read_trusted)
    if not facts.get("scheduler", {}).get("supported"):
        print(summary(facts, access))
        return 1
    used = facts.pop("shared", None)
    saved = store.save(facts, access)
    outcome = None
    if used:
        say = (
            f"Used the module list from the shared folder ({used['files']} file(s)); "
            "skipped the module listing."
        )
    else:
        say = "No usable shared list, so the full check ran."
        if not arguments.no_share:
            outcome = shared.publish(facts, root=root)
    if arguments.json:
        print(
            json.dumps(
                {
                    "cluster": facts,
                    "access": access,
                    "shared": outcome,
                    "used": bool(used),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(summary(facts, access, saved))
    print()
    print(say)
    if outcome:
        text = {
            "published": f"Left the module list in {outcome.get('path')} for others.",
            "current": f"Your file there is already up to date ({outcome.get('path')}).",
            "missing": f"Not shared: {outcome.get('reason')}.",
            "refused": f"Not shared: {outcome.get('reason')}.",
            "nothing": f"Not shared: {outcome.get('reason')}.",
        }[outcome["status"]]
        print(text)
    return 0


def _orca(arguments) -> int:
    from inkly.orca import install

    try:
        if arguments.forget:
            print(
                "Forgot your own copy of ORCA; it was not deleted."
                if install.forget()
                else "No copy of your own was saved."
            )
            return 0
        if arguments.path:
            chosen = install.check(arguments.path, arguments.module)
            install.remember(chosen)
            print("Saved. ORCA jobs will use this copy.")
        else:
            chosen = install.find(store.load()[0])
    except (OSError, ValueError) as error:
        print(f"{error}.", file=sys.stderr)
        return 1
    print(f"  ORCA: {chosen.executable or 'from the module below'}")
    if chosen.modules:
        print(f"  modules: {', '.join(chosen.modules)}")
    return 0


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
    ask = commands.add_parser(
        "interpret",
        help="optional: let the language model fill gaps the probe left open",
    )
    ask.add_argument(
        "--dry-run", action="store_true", help="list what it may run, without a model"
    )
    ask.add_argument("--json", action="store_true", help="print the result as JSON")
    sync = commands.add_parser(
        "sync",
        help="reuse the module list others left in the shared folder, else check and share",
    )
    sync.add_argument(
        "--dry-run", action="store_true", help="list what it reads and writes, and stop"
    )
    sync.add_argument(
        "--no-share", action="store_true", help="never write to the shared folder"
    )
    sync.add_argument("--json", action="store_true", help="print the result as JSON")
    orca = commands.add_parser(
        "orca", help="use your own copy of ORCA, or show which one Inkly would use"
    )
    orca.add_argument("path", nargs="?", help="full path to orca or its folder")
    orca.add_argument(
        "--module",
        action="append",
        default=[],
        help="a module it needs, such as OpenMPI (may be repeated)",
    )
    orca.add_argument(
        "--forget", action="store_true", help="go back to the cluster's module"
    )
    arguments = parser.parse_args(argv)

    if arguments.command == "orca":
        return _orca(arguments)
    if arguments.command == "sync":
        return _sync(arguments)
    if arguments.command == "interpret":
        return _interpret(arguments)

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
