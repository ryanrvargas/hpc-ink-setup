"""Deterministic ORCA SBATCH generation for one node of a Slurm cluster.

ORCA starts its own MPI processes, so the script asks Slurm for one task per
process and starts ``orca`` once, by its full path: a parallel run started any
other way can't find ORCA's parallel programs.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import shlex

from inkly.gaussian.sbatch import scratch_template_is_safe

INPUT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.inp")
RUN_NAME = "orca_run.input"
_MODULE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+/-]{0,199}")
_PATH = re.compile(r"/[A-Za-z0-9._+/-]+/orca")
_SLURM_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SHA = re.compile(r"[0-9a-f]{64}")

_RUNTIME = r"""
set +u
for name in "${ORCA_MODULES[@]}"; do
    module load "$name"
done
set -u
__EXECUTABLE__
if [[ -z "$ORCA_EXE" || ! -x "$ORCA_EXE" ]]; then
    echo "ORCA was not found" >&2
    exit 1
fi
ORCA_EXE="$(readlink -f -- "$ORCA_EXE")"
ORCA_DIR="$(dirname -- "$ORCA_EXE")"
# Linux desktops have an unrelated screen reader that is also called orca.
if [[ ! -x "$ORCA_DIR/orca_2mkl" ]]; then
    echo "$ORCA_EXE is not the ORCA quantum chemistry program" >&2
    exit 1
fi
__LIBRARIES__if (( ORCA_PROCS > 1 )) && ! command -v mpirun >/dev/null 2>&1; then
    echo "Parallel ORCA needs OpenMPI, and no mpirun was found" >&2
    exit 1
fi
export OMP_NUM_THREADS=1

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
cp -- "$RUN_FILE" "$JOB_SCRATCH/$INPUT_FILE"

echo "Starting ORCA with $ORCA_PROCS processes"
status=0
(cd "$JOB_SCRATCH" && "$ORCA_EXE" "$INPUT_FILE") >&3 || status=$?

# Keep the files a follow-up calculation needs beside the output, on the HPC.
for result in "$STEM.gbw" "$STEM.xyz" "$STEM.hess" "${STEM}_trj.xyz"; do
    if [[ -f "$JOB_SCRATCH/$result" && ! -e "$JOB_DIR/$result" ]]; then
        cp -- "$JOB_SCRATCH/$result" "$JOB_DIR/$result"
    fi
done
if ! grep -Fq "ORCA TERMINATED NORMALLY" "$JOB_DIR/$STEM.out"; then
    echo "ORCA did not finish normally (exit $status); see $STEM.out" >&2
    exit 1
fi
exit "$status"
"""


@dataclass(frozen=True)
class OrcaInstall:
    """How to reach ORCA: modules to load, and a path when it is your own copy."""

    modules: tuple[str, ...] = ()
    executable: str | None = None

    def __post_init__(self):
        if not self.modules and not self.executable:
            raise ValueError("ORCA needs a module or a path")
        if any(
            not isinstance(name, str) or not _MODULE.fullmatch(name)
            for name in self.modules
        ):
            raise ValueError("Unsafe ORCA module name")
        if self.executable is not None and (
            not _PATH.fullmatch(self.executable) or ".." in self.executable.split("/")
        ):
            raise ValueError("The ORCA path must be a full path ending in /orca")

    @property
    def label(self) -> str:
        """What a person sees, and what a remembered run is tied to."""
        return self.executable or self.modules[-1]


def _slurm_name(value, name):
    if value is not None and (
        not isinstance(value, str) or not _SLURM_NAME.fullmatch(value)
    ):
        raise ValueError(f"Unsafe Slurm {name}")
    return value


def generate_sbatch(
    name: str,
    install: OrcaInstall,
    *,
    processes: int,
    memory_mib: int,
    hours: int,
    partition: str,
    scratch_template: str,
    input_sha256: str,
    run_sha256: str,
    account: str | None = None,
    qos: str | None = None,
) -> str:
    """The job script for one prepared ORCA input."""
    if not isinstance(name, str) or not INPUT_NAME.fullmatch(name):
        raise ValueError("The input must be a safe .inp filename")
    stem = name.rsplit(".", 1)[0]
    if re.match(r"slurm-\d", stem):
        raise ValueError("Rename the input: slurm-… is what Slurm calls its own log")
    for value, what in ((processes, "processes"), (memory_mib, "memory")):
        if type(value) is not int or value < 1:
            raise ValueError(f"ORCA {what} must be a positive whole number")
    if type(hours) is not int or not 1 <= hours <= 336:
        raise ValueError("hours must be an integer from 1 to 336")
    if not scratch_template_is_safe(scratch_template):
        raise ValueError("Unsafe or missing scratch folder")
    if not _SHA.fullmatch(input_sha256) or not _SHA.fullmatch(run_sha256):
        raise ValueError("Input checksums are required")
    if _slurm_name(partition, "partition") is None:
        raise ValueError("A partition is required")

    lines = [
        "#!/bin/bash -l",
        f"#SBATCH --job-name=orca_{stem}",
        f"#SBATCH --partition={partition}",
    ]
    if _slurm_name(account, "account"):
        lines.append(f"#SBATCH --account={account}")
    if _slurm_name(qos, "QOS"):
        lines.append(f"#SBATCH --qos={qos}")
    modules = " ".join(shlex.quote(module) for module in install.modules)
    lines += [
        "#SBATCH --nodes=1",
        f"#SBATCH --ntasks={processes}",
        "#SBATCH --cpus-per-task=1",
        f"#SBATCH --mem={memory_mib}M",
        "#SBATCH --hint=nomultithread",
        f"#SBATCH --time={hours}:00:00",
        "",
        "set -euo pipefail",
        "umask 077",
        'JOB_DIR="$PWD"',
        f"INPUT_FILE={shlex.quote(name)}",
        f"STEM={shlex.quote(stem)}",
        f"RUN_FILE={RUN_NAME}",
        f"ORCA_PROCS={processes}",
        f"ORCA_MODULES=({modules})",
        f"printf '%s  %s\\n' {input_sha256} \"$INPUT_FILE\" | sha256sum -c - >/dev/null",
        f"printf '%s  %s\\n' {run_sha256} \"$RUN_FILE\" | sha256sum -c - >/dev/null",
        "set -o noclobber",
        f"exec 3> {shlex.quote(stem + '.out')}",
    ]
    if install.executable:
        executable = f"ORCA_EXE={shlex.quote(install.executable)}"
        libraries = (
            'export PATH="$ORCA_DIR:$PATH"\n'
            'export LD_LIBRARY_PATH="$ORCA_DIR/lib:$ORCA_DIR:${LD_LIBRARY_PATH:-}"\n'
        )
    else:
        executable = 'ORCA_EXE="$(command -v orca || true)"'
        libraries = ""
    return "\n".join(lines) + _RUNTIME.replace("__EXECUTABLE__", executable).replace(
        "__LIBRARIES__", libraries
    ).replace("__SCRATCH_ROOT__", scratch_template.replace("{user}", "${REAL_USER}"))
