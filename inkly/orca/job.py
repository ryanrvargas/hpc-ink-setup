"""Turn one ORCA input into a script, the input to run and a resource summary."""

from __future__ import annotations

from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import hashlib

from inkly.discovery.profile import _scratch_template
from inkly.discovery.selection import choose_settings
from inkly.orca import install as orca_install
from inkly.orca import orca_input
from inkly.orca.sbatch import INPUT_NAME, RUN_NAME, generate_sbatch

# ORCA can pass %maxcore for a while, so Slurm gets a third more than it.
MEMORY_FRACTION = Decimal("0.75")
MAX_PROCESSES = 1024
NORMAL = b"ORCA TERMINATED NORMALLY"
ERRORS = (b"ORCA finished by error termination", b"aborting the run")


def resources(asked: orca_input.OrcaRequest, request: dict) -> dict:
    """CPUs and memory for Slurm, from the input or the person's own choice."""
    cpus, memory = request.get("cpus"), request.get("memory_mib")
    if cpus is None:
        if asked.processes is None:
            raise ValueError(
                "The steps of this ORCA input use different process counts; "
                "specify --cpus"
            )
        cpus = asked.processes
    elif asked.grouped and cpus != asked.processes:
        raise ValueError(
            "This ORCA input divides its processes into groups (nprocs_group); "
            "change the CPUs in the input itself"
        )
    if type(cpus) is not int or not 1 <= cpus <= MAX_PROCESSES:
        raise ValueError(f"CPUs must be a whole number from 1 to {MAX_PROCESSES}")
    if memory is None:
        if asked.maxcore_mb is None:
            raise ValueError(
                "The steps of this ORCA input use different %maxcore values; "
                "specify --memory-mib"
            )
        maxcore = asked.maxcore_mb
        memory = int(
            (Decimal(maxcore * cpus) / MEMORY_FRACTION).to_integral_value(
                rounding=ROUND_CEILING
            )
        )
    else:
        if type(memory) is not int or memory < 1:
            raise ValueError("Memory must be a positive whole number of MiB")
        maxcore = int(
            (Decimal(memory) * MEMORY_FRACTION / cpus).to_integral_value(
                rounding=ROUND_FLOOR
            )
        )
        if maxcore < 1:
            raise ValueError("Slurm memory too small for ORCA")
    return {
        "cpus": cpus,
        "cpus_source": "explicit override"
        if request.get("cpus") is not None
        else "ORCA input",
        "slurm_memory_mib": memory,
        # The name every Desktop version reads for the program's own memory.
        "gaussian_memory_mb": maxcore * cpus,
        "maxcore_mb": maxcore,
        "memory_source": "explicit Slurm override"
        if request.get("memory_mib") is not None
        else "ORCA input plus cluster headroom",
        "exported_cpus": [asked.processes] * asked.steps,
        "exported_memory_mb": [asked.maxcore_mb] * asked.steps,
        "hours": request.get("hours", 1),
    }


def _place(profile, facts, access, summary):
    """Partition, account, QOS and scratch folder for this job."""
    if profile is not None:
        settings = (profile.get("software") or {}).get("gaussian") or {}
        partition = (settings.get("slurm") or {}).get("verified_partition")
        scratch = settings.get("scratch_template")
        if not partition or not scratch:
            raise ValueError(
                f"The {profile.get('name')} profile does not say where jobs run"
            )
        return {
            "partition": partition,
            "account": None,
            "qos": None,
            "usable": "yes",
        }, scratch
    if not ((facts or {}).get("scheduler") or {}).get("supported") or not access:
        raise ValueError(
            "Inkly has not checked this cluster yet. Run `ink cluster probe` on "
            "the HPC first"
        )
    if type(summary["hours"]) is not int:
        raise ValueError("hours must be an integer from 1 to 336")
    scratch = _scratch_template({}, access)
    if scratch is None:
        raise ValueError(
            "Inkly could not find a scratch folder for you on this cluster"
        )
    return choose_settings(
        facts,
        access,
        cpus=summary["cpus"],
        memory_mib=summary["slurm_memory_mib"],
        hours=summary["hours"],
    ), scratch


def build(request, data, profile, facts, access, load_recipes):
    """Everything ``prepare`` stores for an ORCA input. Writes nothing."""
    asked = orca_input.read(data)
    summary = resources(asked, request)
    install = orca_install.find(facts)
    placement, scratch = _place(profile, facts, access, summary)
    run_input = orca_input.with_resources(data, summary["cpus"], summary["maxcore_mb"])
    run_digest = hashlib.sha256(run_input).hexdigest()
    script = generate_sbatch(
        request["name"],
        install,
        processes=summary["cpus"],
        memory_mib=summary["slurm_memory_mib"],
        hours=summary["hours"],
        partition=placement["partition"],
        account=placement["account"],
        qos=placement["qos"],
        scratch_template=scratch,
        input_sha256=hashlib.sha256(data).hexdigest(),
        run_sha256=run_digest,
    )
    cluster = (facts or {}).get("cluster") or str(profile["name"]).lower()
    record = load_recipes(cluster)["programs"].get("orca") or {}
    ran = (
        record.get("level") in ("ran", "reviewed")
        and record.get("module") == install.label
    )
    return {
        "script": script,
        "run_input": run_input,
        "receipt": {
            "program": "orca",
            "stages": asked.steps,
            "resources": summary,
            "run_sha256": run_digest,
            "first_run": not ran,
            "cluster_basis": {
                "source": "discovered",
                "cluster": cluster,
                "checked": (facts or {}).get("probed_at"),
                "partition": placement["partition"],
                "account": placement["account"],
                "qos": placement["qos"],
                "module": install.label,
                "module_is_cluster_default": True,
                "partition_rules_known": placement["usable"] == "yes",
            },
        },
    }


def finished(output: bytes) -> bool:
    """Whether an output file is from a run that ended normally."""
    return NORMAL in output and not any(error in output for error in ERRORS)


__all__ = ["INPUT_NAME", "RUN_NAME", "build", "finished", "resources"]
