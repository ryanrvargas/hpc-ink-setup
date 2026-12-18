"""Cuttlefish scripts must not change while the generator becomes portable.

The files in tests/fixtures/gaussian_sbatch/ were written by the generator as it
was before it accepted other clusters. Each case here must reproduce its file
byte for byte from the bundled Cuttlefish profile.
"""

from pathlib import Path

import pytest

from inkly.gaussian.job_spec import GaussianJobSpec
from inkly.gaussian.sbatch import generate_sbatch

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/gaussian_sbatch"
DIGEST = "0123456789abcdef" * 4

# (fixture name, input file, CPUs, Slurm memory MiB, TENSOR output, hours)
CASES = [
    ("plain-1cpu", "job.com", 1, 1024, False, None),
    ("plain-4cpu", "job.com", 4, 8192, False, None),
    ("plain-16cpu-gjf", "mol_01.gjf", 16, 65536, False, None),
    ("plain-odd-memory", "a.b-c_1.com", 8, 32001, False, None),
    ("tensor-1h", "job.com", 4, 8192, True, 1),
    ("tensor-24h", "mol_01.gjf", 16, 65536, True, 24),
    ("tensor-336h", "a.b-c_1.com", 2, 3000, True, 336),
]


@pytest.fixture(scope="module")
def cuttlefish():
    with (ROOT / "inkly/cluster_profiles/cuttlefish.toml").open("rb") as handle:
        return tomllib.load(handle)


def render(profile, input_file, cpus, memory, tensor, hours):
    spec = GaussianJobSpec(input_file, cpus, memory)
    if not tensor:
        return generate_sbatch(spec, profile)
    return generate_sbatch(
        spec, profile, tensor_output=True, input_sha256=DIGEST, hours=hours
    )


@pytest.mark.parametrize("case", CASES, ids=[case[0] for case in CASES])
def test_cuttlefish_script_is_unchanged(cuttlefish, case):
    name, *arguments = case
    expected = (FIXTURES / f"cuttlefish-{name}.sbatch").read_text(encoding="utf-8")
    assert render(cuttlefish, *arguments) == expected


def test_every_fixture_has_a_case():
    named = {f"cuttlefish-{case[0]}.sbatch" for case in CASES}
    assert {path.name for path in FIXTURES.glob("*.sbatch")} == named
