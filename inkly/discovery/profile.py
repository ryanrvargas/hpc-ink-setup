"""A Gaussian cluster profile built from what discovery found.

For a cluster Inkly has no profile for, ``discovered_profile`` turns the saved
probe result into the same profile shape the generator reads. Nothing here is
trusted beyond what the probe observed: until a Gaussian job has really run
with this module, the profile is marked as a first run, and the person
confirms that job before it is submitted.
"""

from __future__ import annotations

from inkly.gaussian.sbatch import scratch_template_is_safe


class NoDiscoveredProfile(ValueError):
    """Discovery can't support Gaussian here; the message says what to do."""


def _is_gaussian_16(gaussian: dict) -> bool:
    """The generated script launches g16, so the module has to provide it."""
    install = (gaussian.get("install_dir") or "").rstrip("/").rsplit("/", 1)[-1]
    return install == "g16" or "g16" in gaussian["default"].lower()


def _scratch_template(gaussian: dict, access: dict):
    if scratch_template_is_safe(gaussian.get("scratch")):
        return gaussian["scratch"]
    # Folders that are there come before ones the job would have to make.
    places = sorted(
        access.get("storage") or [], key=lambda item: not item.get("exists")
    )
    for place in places:
        template = place.get("template")
        usable = place.get("exists") and place.get("writable")
        if (usable or place.get("creatable")) and scratch_template_is_safe(template):
            return template
    return None


def discovered_profile(facts, access, recipes=None) -> dict:
    """Build a schema 1 profile for Gaussian from a probe result."""
    scheduler = (facts or {}).get("scheduler") or {}
    if not scheduler.get("supported") or not access:
        raise NoDiscoveredProfile(
            "Inkly has not checked this cluster yet. Run `ink cluster probe` "
            "on the HPC first."
        )
    gaussian = (facts.get("programs") or {}).get("gaussian")
    if not gaussian or not gaussian.get("default"):
        raise NoDiscoveredProfile(
            "No Gaussian module was found on this cluster. If it is installed "
            "under another name, add a profile (see docs/CLUSTER_PROFILES.md)."
        )
    if not _is_gaussian_16(gaussian):
        raise NoDiscoveredProfile(
            f"The Gaussian found here ({gaussian['default']}) is not Gaussian 16. "
            "Inkly's job script runs g16 only."
        )
    group = gaussian.get("license_group")
    if group and not access.get("gaussian_license"):
        raise NoDiscoveredProfile(
            f"Gaussian here is limited to the Unix group {group}, and your "
            "account is not in it. Ask the cluster's administrators for access."
        )
    scratch = _scratch_template(gaussian, access)
    if scratch is None:
        raise NoDiscoveredProfile(
            "Inkly could not find a scratch folder for you on this cluster. Add "
            "a profile with one (see docs/CLUSTER_PROFILES.md)."
        )
    partitions = facts.get("partitions") or []
    if not partitions:
        raise NoDiscoveredProfile("No Slurm partitions were found on this cluster.")
    default = next((item for item in partitions if item.get("default")), partitions[0])

    module = gaussian["default"]
    record = ((recipes or {}).get("programs") or {}).get("gaussian") or {}
    ran = record.get("level") in ("ran", "reviewed") and record.get("module") == module
    settings = {
        "installed": True,
        # False when the cluster names no default module and Inkly picked one.
        "module_is_cluster_default": bool(gaussian.get("default_marked")),
        "runtime_verified": ran,
        "first_run_canary": not ran,
        "advertised_default_module": module,
        "scratch_template": scratch,
        "slurm": {
            # The partition is chosen per job; this one is only a default.
            "verified_partition": default["name"],
            "cpu_hint": "nomultithread",
            "cpu_selection": (
                "one logical CPU per unique physical core from the allocated cpuset"
            ),
            "cpu_launch": "g16 -c=<selected_cpu_ids>",
            "auto_memory_fraction": 0.75,
            "memory_rounding": "down",
        },
    }
    if group:
        settings["access_group"] = group
    return {
        "schema_version": 1,
        "name": facts["cluster"],
        "scheduler": "slurm",
        "host_patterns": [],
        "discovered": True,
        "verified_on": facts.get("probed_at"),
        "software": {"gaussian": settings},
    }
