#!/bin/bash -l
#SBATCH --job-name=gaussian_mol_01
#SBATCH --partition=general
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=16
#SBATCH --mem=65536M
#SBATCH --hint=nomultithread
#SBATCH --time=24:00:00

set -euo pipefail
umask 077
INPUT_FILE=mol_01.gjf
REQUESTED_CPUS=16
GAUSSIAN_MEM_MB=49152
GAUSSIAN_MODULE=gaussian/avx2/g16_rev_c02
GAUSSIAN_GROUP=gaussian

printf '%s  %s\n' 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef "$INPUT_FILE" | sha256sum -c - >/dev/null
set -o noclobber
exec 3> mol_01.log
TENSOR_OUTPUT=1
if [[ ! -f "$INPUT_FILE" ]]; then
    echo "Gaussian input file not found: $INPUT_FILE" >&2
    exit 1
fi

if ! id -nG | tr ' ' '\n' | grep -Fxq -- "$GAUSSIAN_GROUP"; then
    echo "Gaussian access group is required" >&2
    exit 1
fi

module load "$GAUSSIAN_MODULE"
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

SCRATCH_ROOT="/scratch/gaussian/${REAL_USER}"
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
