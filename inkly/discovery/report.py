"""What Inkly Desktop shows about the cluster: the saved probe, or a fresh one.

Read-only. A fresh probe runs the same fixed read-only commands as
``ink cluster probe`` and saves the result the same way.
"""

from __future__ import annotations

from inkly.cluster_profile import resolve_cluster_profile
from inkly.discovery import probe as probe_module
from inkly.discovery import store
from inkly.discovery.cli import summary


def _programs(facts, recipes, profile):
    """One entry per program Inkly looked for, with how far it is trusted."""
    ran = (recipes or {}).get("programs", {})
    result = []
    for name in sorted(facts.get("programs", {})):
        if name not in probe_module.INSPECTED_PROGRAMS:
            continue
        entry = {"name": name, "module": facts["programs"][name].get("default")}
        recipe = ran.get(name)
        software = ((profile or {}).get("software") or {}).get(name) or {}
        if recipe and recipe.get("module") == entry["module"]:
            entry["level"] = recipe.get("level", "ran")
        elif software.get("runtime_verified") is True:
            entry["level"] = "reviewed"
        elif facts["programs"][name].get("level") == "proposed":
            entry["level"] = "proposed"
        else:
            entry["level"] = "observed"
        result.append(entry)
    return result


def cluster_report(fresh: bool = False, *, run_probe=probe_module.probe) -> dict:
    """The saved cluster check, after running a new one first if ``fresh``."""
    profile = resolve_cluster_profile()
    reviewed = profile.get("name") if profile else None
    if fresh:
        facts, access = run_probe()
        if facts.get("scheduler", {}).get("supported"):
            store.save(facts, access)
    else:
        facts, access = store.load()
        access = access or {}
    if facts is None:
        return {
            "found": False,
            "profile": reviewed,
            "summary": "Inkly has not checked this cluster yet.",
        }
    supported = facts.get("scheduler", {}).get("supported") is True
    recipes = store.load_recipes(facts["cluster"]) if supported else {}
    return {
        "found": supported,
        "cluster": facts.get("cluster"),
        "checked": facts.get("probed_at"),
        "profile": reviewed,
        "summary": summary(facts, access),
        "programs": _programs(facts, recipes, profile) if supported else [],
    }
