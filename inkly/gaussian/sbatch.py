"""Deterministic Gaussian SBATCH generation from a verified Slurm cluster profile.

A cluster profile says where and how one cluster runs Gaussian: the partition,
the module, the license group (if the site has one), the scratch location and
the CPU and memory policy. ``gaussian_target()`` validates those settings into a
``GaussianTarget``; ``generate_sbatch()`` writes the script from it. Nothing in
here is specific to one cluster.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
import re
import shlex

from inkly.gaussian.job_spec import GaussianJobSpec


_SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")
_SAFE_SCRATCH = re.compile(r"/[A-Za-z0-9_/-]+/\{user\}")
# Slurm account and QOS names: no path separators, spaces or shell characters.
_SLURM_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

# The only CPU and memory policies the generated runtime implements.
_CPU_HINT = "nomultithread"
_CPU_SELECTION = "one logical CPU per unique physical core from the allocated cpuset"
_CPU_LAUNCH = "g16 -c=<selected_cpu_ids>"


_GROUP_CHECK = r"""if ! id -nG | tr ' ' '\n' | grep -Fxq -- "$GAUSSIAN_GROUP"; then
    echo "Gaussian access group is required" >&2
    exit 1
fi

"""

_RUNTIME = r"""if [[ ! -f "$INPUT_FILE" ]]; then
    echo "Gaussian input file not found: $INPUT_FILE" >&2
    exit 1
fi

__GROUP_CHECK__module load "$GAUSSIAN_MODULE"
export OMP_NUM_THREADS=1
if ! command -v g16 >/dev/null 2>&1; then
    echo "Gaussian executable g16 is not available" >&2
    exit 1
fi

REAL_USER="$(id -un)"
if [[ ! "$REAL_USER" =~ ^[A-Za-z0-9_-]+$ ]]; then
    echo "Unsafe cluster username" >&2
    exit 1
fi

SCRATCH_ROOT="__SCRATCH_ROOT__"
mkdir -p -- "$SCRATCH_ROOT"
JOB_SCRATCH="$(mktemp -d "$SCRATCH_ROOT/inkly_XXXXXXXX")"
cleanup() {
    if [[ -n "${JOB_SCRATCH:-}" && -d "$JOB_SCRATCH" ]]; then
        rm -rf -- "$JOB_SCRATCH"
    fi
}
trap cleanup EXIT
export GAUSS_SCRDIR="$JOB_SCRATCH"
RUNTIME_INPUT="$JOB_SCRATCH/gaussian_input.com"

# Select one *allowed* logical CPU from each distinct physical core.
CPU_IDS="$(python3 - "$REQUESTED_CPUS" <<'PY_CPUS'
import os
from pathlib import Path
import sys

requested = int(sys.argv[1])
try:
    allocated = sorted(os.sched_getaffinity(0))
    if not allocated:
        raise RuntimeError("No CPUs in current affinity set")
    physical_cores = set()
    selected = []
    for cpu in allocated:
        topology = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology")
        package = (topology / "physical_package_id").read_text().strip()
        core = (topology / "core_id").read_text().strip()
        core_key = (package, core)
        if core_key not in physical_cores:
            physical_cores.add(core_key)
            selected.append(cpu)
        if len(selected) == requested:
            break
    if len(selected) != requested:
        raise RuntimeError("Insufficient allocated physical cores")
    print(",".join(map(str, selected)))
except (OSError, ValueError, RuntimeError) as exc:
    sys.exit(f"Cannot select Gaussian CPUs: {exc}")
PY_CPUS
)"

# Read the original input and write a separate runtime copy.
# Update resource directives in each Link1 section, not just the first.
python3 - "$INPUT_FILE" "$RUNTIME_INPUT" "$GAUSSIAN_MEM_MB" "$REQUESTED_CPUS" "${TENSOR_OUTPUT:-0}" <<'PY_INPUT'
from pathlib import Path
import re
import sys

source = Path(sys.argv[1])
target = Path(sys.argv[2])
memory_mb = int(sys.argv[3])
cpus = int(sys.argv[4])
tensor_output = len(sys.argv) > 5 and sys.argv[5] == "1"

resource_directive = re.compile(r"^\s*%(?:mem|nproc|nprocshared)\s*=", re.I)
unsupported_directive = re.compile(
    r"^\s*%(?:cpu|lindaworkers|nproclinda)\s*=", re.I
)


def update_section(lines):
    header = True
    output = [f"%mem={memory_mb}MB\n", f"%nprocshared={cpus}\n"]
    has_route = False
    for line in lines:
        if header and line.lstrip().startswith("#"):
            header = False
            has_route = True
        if header and unsupported_directive.match(line):
            raise ValueError("Unsupported Gaussian CPU/Linda directive")
        if header and tensor_output and re.match(r"^\s*%rwf\s*=", line, re.I):
            rwf_name = Path(line.split("=", 1)[1].strip()).name
            output.append(f"%rwf={target.parent / rwf_name}\n")
            continue
        if header and resource_directive.match(line):
            continue
        output.append(line)
    if not has_route:
        raise ValueError("Gaussian input section has no route line")
    return output


try:
    input_lines = source.read_text(encoding="utf-8").splitlines(keepends=True)
    updated = []
    section = []
    for line in input_lines:
        if line.strip().lower() == "--link1--":
            updated.extend(update_section(section))
            updated.append("--Link1--\n")
            section = []
        else:
            section.append(line)
    updated.extend(update_section(section))
    target.write_text("".join(updated), encoding="utf-8")
except (OSError, UnicodeError, ValueError) as exc:
    sys.exit(f"Cannot prepare Gaussian runtime input: {exc}")
PY_INPUT

echo "Starting Gaussian with $REQUESTED_CPUS physical cores"
if [[ "${TENSOR_OUTPUT:-0}" == 1 ]]; then
    g16 -c="$CPU_IDS" < "$RUNTIME_INPUT" >&3
else
    g16 -c="$CPU_IDS" < "$RUNTIME_INPUT"
fi
"""


def scratch_template_is_safe(value) -> bool:
    """Whether a scratch location like /scratch/{user} is acceptable."""
    return isinstance(value, str) and bool(_SAFE_SCRATCH.fullmatch(value))


def _profile_dict(value, name):
    if not isinstance(value, dict):
        raise ValueError(f"Missing or invalid {name} configuration")
    return value


def _safe_name(value, name):
    if not isinstance(value, str) or not _SAFE_NAME.fullmatch(value):
        raise ValueError(f"Unsafe or missing {name}")
    return value


def _slurm_name(value, name):
    if value is None:
        return None
    if not isinstance(value, str) or not _SLURM_NAME.fullmatch(value):
        raise ValueError(f"Unsafe Slurm {name}")
    return value


@dataclass(frozen=True)
class GaussianTarget:
    """Validated settings for running Gaussian on one Slurm cluster."""

    cluster: str
    partition: str
    module: str
    # None when the site does not restrict Gaussian to a Unix group.
    access_group: str | None
    scratch_template: str
    memory_fraction: Decimal
    # False for the first job on a cluster Inkly discovered but has not yet run
    # Gaussian on; the person confirms that job before it is submitted.
    verified: bool = True


def gaussian_target(profile: dict) -> GaussianTarget:
    """Validate a cluster profile's Gaussian settings, for any Slurm cluster.

    Refuses profiles for other schedulers, Gaussian setups that have not been
    verified to run, unsafe names or paths, and CPU or memory policies that the
    generated runtime does not implement.
    """
    if not isinstance(profile, dict):
        raise ValueError("A verified Slurm cluster profile is required")
    cluster = profile.get("name")
    if (
        profile.get("schema_version") != 1
        or profile.get("scheduler") != "slurm"
        or not isinstance(cluster, str)
        or not cluster.strip()
    ):
        raise ValueError("A verified Slurm cluster profile is required")

    software = _profile_dict(profile.get("software"), "software")
    gaussian = _profile_dict(software.get("gaussian"), "Gaussian")
    slurm = _profile_dict(gaussian.get("slurm"), "Gaussian Slurm")
    verified = gaussian.get("runtime_verified") is True
    if gaussian.get("installed") is not True or not (
        verified or gaussian.get("first_run_canary") is True
    ):
        raise ValueError("Gaussian runtime must be verified before generating jobs")

    partition = _safe_name(slurm.get("verified_partition"), "partition")
    module = _safe_name(gaussian.get("advertised_default_module"), "module")
    group = gaussian.get("access_group")
    if group is not None:
        group = _safe_name(group, "access group")
    scratch = gaussian.get("scratch_template")
    if not isinstance(scratch, str) or not _SAFE_SCRATCH.fullmatch(scratch):
        raise ValueError("Unsafe or missing Gaussian scratch template")
    if slurm.get("cpu_hint") != _CPU_HINT:
        raise ValueError("Unsupported CPU hint")
    if slurm.get("cpu_selection") != _CPU_SELECTION:
        raise ValueError("Unsupported CPU selection policy")
    if slurm.get("cpu_launch") != _CPU_LAUNCH:
        raise ValueError("Unsupported Gaussian CPU launch policy")
    if slurm.get("memory_rounding") != "down":
        raise ValueError("Unsupported memory rounding")

    try:
        fraction = Decimal(str(slurm["auto_memory_fraction"]))
    except (KeyError, TypeError, InvalidOperation) as exc:
        raise ValueError("Invalid Gaussian memory fraction") from exc
    if not fraction.is_finite() or not Decimal("0") < fraction <= Decimal("0.75"):
        raise ValueError("Gaussian memory fraction must be in (0, 0.75]")

    return GaussianTarget(
        cluster=cluster,
        partition=partition,
        module=module,
        access_group=group,
        scratch_template=scratch,
        memory_fraction=fraction,
        verified=verified,
    )


def generate_sbatch(
    spec: GaussianJobSpec,
    profile: dict,
    *,
    tensor_output: bool = False,
    input_sha256: str | None = None,
    hours: int = 1,
    account: str | None = None,
    qos: str | None = None,
    partition: str | None = None,
) -> str:
    """Generate a standalone, single-node Gaussian SBATCH script.

    ``account`` and ``qos`` belong to the person submitting, not to the
    cluster, so they are passed in rather than read from the profile. Without
    them Slurm uses the person's defaults. ``partition`` replaces the
    profile's partition, for clusters where it is chosen per job.
    """
    if not isinstance(spec, GaussianJobSpec):
        raise TypeError("spec must be a GaussianJobSpec")
    target = gaussian_target(profile)
    account = _slurm_name(account, "account")
    qos = _slurm_name(qos, "QOS")
    partition = _slurm_name(partition, "partition") or target.partition

    # Gaussian MB is conservatively treated as decimal MB, below Slurm MiB.
    memory_mb = int(
        (Decimal(spec.slurm_memory_mib) * target.memory_fraction).to_integral_value(
            rounding=ROUND_FLOOR
        )
    )
    if memory_mb < 1:
        raise ValueError("Slurm memory too small for Gaussian")

    if tensor_output:
        if type(hours) is not int or not 1 <= hours <= 336:
            raise ValueError("hours must be an integer from 1 to 336")
        if not isinstance(input_sha256, str) or not re.fullmatch(
            r"[0-9a-f]{64}", input_sha256
        ):
            raise ValueError("TENSOR input SHA-256 is required")

    job_name = spec.input_file.rsplit(".", 1)[0]
    header = [
        "#!/bin/bash -l",
        f"#SBATCH --job-name=gaussian_{job_name}",
        f"#SBATCH --partition={partition}",
    ]
    if account:
        header.append(f"#SBATCH --account={account}")
    if qos:
        header.append(f"#SBATCH --qos={qos}")
    header += [
        "#SBATCH --nodes=1",
        "#SBATCH --ntasks=1",
        f"#SBATCH --cpus-per-task={spec.cpus}",
        f"#SBATCH --mem={spec.slurm_memory_mib}M",
        f"#SBATCH --hint={_CPU_HINT}",
    ]
    if tensor_output:
        header.append(f"#SBATCH --time={hours}:00:00")

    body = [
        "",
        "set -euo pipefail",
        "umask 077",
        f"INPUT_FILE={shlex.quote(spec.input_file)}",
        f"REQUESTED_CPUS={spec.cpus}",
        f"GAUSSIAN_MEM_MB={memory_mb}",
        f"GAUSSIAN_MODULE={shlex.quote(target.module)}",
    ]
    if target.access_group is not None:
        body.append(f"GAUSSIAN_GROUP={shlex.quote(target.access_group)}")
    body.append("")

    runtime = _RUNTIME.replace(
        "__GROUP_CHECK__", _GROUP_CHECK if target.access_group is not None else ""
    ).replace(
        "__SCRATCH_ROOT__", target.scratch_template.replace("{user}", "${REAL_USER}")
    )
    lines = header + body
    if not tensor_output:
        return "\n".join(lines) + runtime
    lines.extend(
        [
            f"printf '%s  %s\\n' {input_sha256} \"$INPUT_FILE\" | sha256sum -c - >/dev/null",
            "set -o noclobber",
            f"exec 3> {shlex.quote(job_name + '.log')}",
            "TENSOR_OUTPUT=1",
        ]
    )
    return "\n".join(lines) + "\n" + runtime
