"""Tests for deterministic, standalone Gaussian scripts on any Slurm cluster."""

import copy
from pathlib import Path
import subprocess
import sys

import pytest

from inkly.gaussian.job_spec import GaussianJobSpec
from inkly.gaussian.sbatch import gaussian_target, generate_sbatch

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


ROOT = Path(__file__).resolve().parents[1]


def load_profile(path):
    with path.open("rb") as handle:
        return tomllib.load(handle)


@pytest.fixture
def profile():
    return load_profile(ROOT / "inkly/cluster_profiles/cuttlefish.toml")


@pytest.fixture
def other_profile():
    return load_profile(ROOT / "tests/fixtures/cluster_profiles/example-hpc.toml")


def sample_script(profile):
    return generate_sbatch(GaussianJobSpec("job.com", 4, 8192), profile)


def test_verified_cuttlefish_resources(profile):
    script = sample_script(profile)
    assert "#SBATCH --partition=general" in script
    assert "#SBATCH --nodes=1" in script
    assert "#SBATCH --ntasks=1" in script
    assert "#SBATCH --cpus-per-task=4" in script
    assert "#SBATCH --mem=8192M" in script
    assert "#SBATCH --hint=nomultithread" in script
    assert "GAUSSIAN_MODULE=gaussian/avx2/g16_rev_c02" in script
    assert 'SCRATCH_ROOT="/scratch/gaussian/${REAL_USER}"' in script
    assert "GAUSSIAN_MEM_MB=6144" in script
    assert "export OMP_NUM_THREADS=1" in script
    assert 'g16 -c="$CPU_IDS" < "$RUNTIME_INPUT"' in script


def test_cpu_ids_are_dynamic_and_from_allocated_core_set(profile):
    script = sample_script(profile)
    assert "os.sched_getaffinity(0)" in script
    assert "physical_package_id" in script
    assert "core_id" in script
    assert "Insufficient allocated physical cores" in script
    assert 'g16 -c="60,61"' not in script


def test_original_is_read_only_and_temp_copy_is_used(profile):
    script = sample_script(profile)
    assert 'JOB_SCRATCH="$(mktemp -d ' in script
    assert "source.read_text(" in script
    assert "target.write_text(" in script
    assert "source.write_text(" not in script
    assert "trap cleanup EXIT" in script


def test_script_syntax(profile, tmp_path):
    path = tmp_path / "job.sbatch"
    path.write_text(sample_script(profile))
    result = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_small_slurm_memory_fails(profile):
    with pytest.raises(ValueError, match="too small"):
        generate_sbatch(GaussianJobSpec("job.com", 4, 1), profile)


@pytest.mark.parametrize(
    "key,value",
    [
        ("scheduler", "pbs"),
        ("schema_version", 2),
        ("name", ""),
        ("name", None),
    ],
)
def test_untrusted_profile_fails(profile, key, value):
    changed = copy.deepcopy(profile)
    changed[key] = value
    with pytest.raises(ValueError):
        sample_script(changed)


@pytest.mark.parametrize(
    "key,value",
    [
        ("verified_partition", "general\n#SBATCH --mem=99999M"),
        ("cpu_hint", "multithread"),
        ("cpu_launch", "g16 -c=60,61"),
        ("auto_memory_fraction", 1.0),
        ("memory_rounding", "up"),
    ],
)
def test_bad_slurm_policy_fails(profile, key, value):
    changed = copy.deepcopy(profile)
    changed["software"]["gaussian"]["slurm"][key] = value
    with pytest.raises(ValueError):
        sample_script(changed)


@pytest.mark.parametrize(
    "key,value",
    [
        ("scratch_template", "/tmp/../bad/{user}"),
        ("advertised_default_module", "gaussian; rm -rf /"),
        ("runtime_verified", False),
    ],
)
def test_bad_gaussian_configuration_fails(profile, key, value):
    changed = copy.deepcopy(profile)
    changed["software"]["gaussian"][key] = value
    with pytest.raises(ValueError):
        sample_script(changed)


def test_cuttlefish_target(profile):
    target = gaussian_target(profile)
    assert target.cluster == "Cuttlefish"
    assert target.partition == "general"
    assert target.module == "gaussian/avx2/g16_rev_c02"
    assert target.access_group == "gaussian"
    assert target.scratch_template == "/scratch/gaussian/{user}"
    assert str(target.memory_fraction) == "0.75"


def test_other_cluster_generates_its_own_settings(other_profile, tmp_path):
    script = sample_script(other_profile)
    assert "#SBATCH --partition=compute" in script
    assert "GAUSSIAN_MODULE=gaussian/16-C.02" in script
    assert 'SCRATCH_ROOT="/scratch/users/${REAL_USER}"' in script
    # 70% of 8192 MiB, rounded down.
    assert "GAUSSIAN_MEM_MB=5734" in script
    assert "Cuttlefish" not in script and "general" not in script
    path = tmp_path / "job.sbatch"
    path.write_text(script)
    result = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_no_license_group_means_no_group_check(other_profile):
    script = sample_script(other_profile)
    assert gaussian_target(other_profile).access_group is None
    assert "GAUSSIAN_GROUP" not in script
    assert "id -nG" not in script
    assert 'echo "Gaussian input file not found: $INPUT_FILE" >&2' in script
    assert 'module load "$GAUSSIAN_MODULE"' in script


def test_license_group_check_is_kept_when_configured(profile):
    script = sample_script(profile)
    assert "GAUSSIAN_GROUP=gaussian" in script
    assert script.index("id -nG") < script.index('module load "$GAUSSIAN_MODULE"')


def test_empty_license_group_fails(other_profile):
    other_profile["software"]["gaussian"]["access_group"] = ""
    with pytest.raises(ValueError, match="access group"):
        sample_script(other_profile)


def test_account_and_qos_follow_the_partition(other_profile):
    script = generate_sbatch(
        GaussianJobSpec("job.com", 4, 8192),
        other_profile,
        tensor_output=True,
        input_sha256="0" * 64,
        hours=12,
        account="chem-lab",
        qos="normal_2",
    )
    header = [line for line in script.splitlines() if line.startswith("#SBATCH")]
    assert header[:4] == [
        "#SBATCH --job-name=gaussian_job",
        "#SBATCH --partition=compute",
        "#SBATCH --account=chem-lab",
        "#SBATCH --qos=normal_2",
    ]
    assert header[-1] == "#SBATCH --time=12:00:00"


def test_without_account_or_qos_slurm_defaults_apply(profile):
    script = sample_script(profile)
    assert "--account" not in script
    assert "--qos" not in script


@pytest.mark.parametrize(
    "key,value",
    [
        ("account", "lab;rm -rf ~"),
        ("account", "a/b"),
        ("account", ""),
        ("qos", " normal"),
        ("qos", "normal\n#SBATCH --mem=1"),
        ("qos", 5),
    ],
)
def test_unsafe_account_or_qos_fails(profile, key, value):
    with pytest.raises(ValueError, match="Unsafe Slurm"):
        generate_sbatch(GaussianJobSpec("job.com", 4, 8192), profile, **{key: value})


def prepare_runtime(script, source, target):
    program = script.split("<<'PY_INPUT'\n", 1)[1].split("\nPY_INPUT", 1)[0]
    return subprocess.run(
        [sys.executable, "-c", program, str(source), str(target), "6144", "4"],
        capture_output=True,
        text=True,
    )


def test_link1_resources_are_rewritten_only_in_runtime_copy(profile, tmp_path):
    original = (
        "%mem=30000MB\n%nprocshared=20\n%chk=keep.chk\n#p hf/sto-3g\n\n"
        "Job 1\n\n0 1\nH 0 0 0\n\n"
        "--Link1--\n"
        "%Mem=20000MB\n%NProcShared=12\n#p hf/sto-3g\n\n"
        "Job 2\n\n0 1\nH 0 0 0\n\n"
    )
    source = tmp_path / "job.com"
    target = tmp_path / "runtime.com"
    source.write_text(original)
    result = prepare_runtime(sample_script(profile), source, target)
    assert result.returncode == 0, result.stderr
    data = target.read_text()
    assert data.count("%mem=6144MB") == 2
    assert data.count("%nprocshared=4") == 2
    assert "30000MB" not in data and "20000MB" not in data
    assert "%chk=keep.chk" in data
    assert "#p hf/sto-3g" in data
    assert source.read_text() == original


def test_unsupported_cpu_directive_fails_closed(profile, tmp_path):
    source = tmp_path / "job.com"
    target = tmp_path / "runtime.com"
    source.write_text("%cpu=60-63\n#p hf/sto-3g\n\nT\n\n0 1\nH 0 0 0\n")
    result = prepare_runtime(sample_script(profile), source, target)
    assert result.returncode != 0
    assert not target.exists()


def test_empty_section_fails_closed(profile, tmp_path):
    source = tmp_path / "job.com"
    target = tmp_path / "runtime.com"
    source.write_text("%mem=2000MB\n")
    result = prepare_runtime(sample_script(profile), source, target)
    assert result.returncode != 0
    assert not target.exists()


def test_an_unverified_runtime_is_refused_unless_it_is_a_marked_first_run(profile):
    unverified = copy.deepcopy(profile)
    unverified["software"]["gaussian"]["runtime_verified"] = False
    with pytest.raises(ValueError, match="must be verified"):
        gaussian_target(unverified)
    unverified["software"]["gaussian"]["first_run_canary"] = True
    target = gaussian_target(unverified)
    assert target.verified is False
    assert gaussian_target(profile).verified is True
    # A first run changes nothing in the script itself.
    verified_script = sample_script(profile)
    assert sample_script(unverified) == verified_script
    # The marker alone, without an installed Gaussian, is not enough.
    unverified["software"]["gaussian"]["installed"] = False
    with pytest.raises(ValueError, match="must be verified"):
        gaussian_target(unverified)


def test_the_partition_can_be_set_per_job_and_is_checked(profile):
    spec = GaussianJobSpec("job.com", 4, 8192)
    assert "#SBATCH --partition=general\n" in generate_sbatch(spec, profile)
    script = generate_sbatch(spec, profile, partition="short")
    assert "#SBATCH --partition=short\n" in script
    assert "--partition=general" not in script
    for bad in ("short;rm", "a b", "../x", "-x"):
        with pytest.raises(ValueError, match="Unsafe Slurm partition"):
            generate_sbatch(spec, profile, partition=bad)
